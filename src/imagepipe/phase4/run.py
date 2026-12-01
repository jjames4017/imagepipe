"""Phase 4 (#130): stage 7 dates and stage 8 location, batch by batch after phase 3.

    imagepipe phase4 run [--batch B | --count N | --all] [--dry-run]
    imagepipe phase4 geotest [--count 200]

A batch is done once phase 3 has finished it. Stage 7 runs over the whole batch first (so its photos' dates are
settled), then stage 8. A dry run writes nothing and only reports what would happen. Disagreements and image-based
guesses go to the Conflicts tab (date, gps and place cards); nothing there is written until you choose.
"""

from __future__ import annotations

import csv
import json
import random
import re
from datetime import datetime, timezone
from pathlib import Path

from imagepipe.phase2 import conflicts as cf
from imagepipe.phase2 import meta
from imagepipe.phase2.run import Phase2
from imagepipe.phase4 import dates as dt
from imagepipe.phase4 import locate as lc
from imagepipe.phase4.config import Phase4Config
from imagepipe.progress import Progress

P4_SCHEMA = """
CREATE TABLE IF NOT EXISTS p4_batches (
    name     TEXT PRIMARY KEY,
    status   TEXT,          -- done
    dry_at   TEXT,
    done_at  TEXT
);
CREATE TABLE IF NOT EXISTS p4_files (
    file_id   INTEGER PRIMARY KEY,
    dates     TEXT,         -- what stage 7 did
    location  TEXT,         -- what stage 8 did
    done_at   TEXT
);
CREATE INDEX IF NOT EXISTS idx_files_model_date ON files (camera_model, date_taken);
"""
GUESS_SOURCES = ("folder", "album", "caption")


def say(msg: str) -> None:
    print(msg, flush=True)


def p4_schema(db) -> None:
    db.executescript(P4_SCHEMA)


def _keyword_tags(words: list[str], raw: bool) -> dict:
    if not words:
        return {}
    tags = {"XMP-dc:Subject-": list(words), "XMP-dc:Subject+": list(words)}
    if not raw:
        tags.update({"IPTC:Keywords-": list(words), "IPTC:Keywords+": list(words)})
    return tags


class Phase4(Phase2):
    def __init__(self, cfg, dry_run: bool = False):
        super().__init__(cfg)
        self.p4: Phase4Config = cfg.phase4 or Phase4Config()
        self.dry = dry_run
        p4_schema(self.m.db)
        self.m.db.commit()
        self.stats: dict[str, int] = {}
        self.ml = None
        self.geo_ok = False
        self.ollama = None
        self._geocoder = None

    def bump(self, k: str, n: int = 1) -> None:
        self.stats[k] = self.stats.get(k, 0) + n

    # -- services ---------------------------------------------------------------------------------
    def services(self) -> None:
        from imagepipe.phase3 import features as ft
        from imagepipe.phase3.albums import ollama_of

        t = self.cfg.tools
        if self.p4.geoclip and t and t.ml and t.ml.url:
            try:
                self.ml = ft.ML(t.ml.url)
                h = self.ml.health()
                self.geo_ok = bool(h.get("geo"))
                if not self.geo_ok:
                    say("imagepipe-ml has no GeoCLIP (update the imagepipe-ml image) - no place guesses this run.")
            except ft.MLError as exc:
                say(f"imagepipe-ml isn't answering ({exc}) - no place guesses this run.")
                self.ml = None
        if self.p4.use_ollama:
            self.ollama = ollama_of(self.cfg)

    def geocoder(self):
        if self._geocoder is None:
            from imagepipe.triage.naming import Geocoder

            self._geocoder = Geocoder()
        return self._geocoder

    # -- what a photo carries ------------------------------------------------------------------------
    def folders_of(self, fid: int) -> list[str]:
        r = self.m.db.execute("SELECT original_path FROM copies WHERE file_id=? AND role='original' ORDER BY id "
                              "LIMIT 1", (fid,)).fetchone()
        if not r:
            return []
        parts = list(Path(r[0]).parent.parts)
        for i in range(len(parts) - 1, 0, -1):
            if parts[i] in ("images", "raw") and parts[i - 1] == "sorted":
                return parts[i + 1:]
            if parts[i] == "photoprism" and parts[i - 1] == "intake":
                return parts[i + 1:]
        return parts[-4:]

    def info(self, f) -> tuple[dict, dict]:
        from imagepipe.phase3.features import is_scanner

        path = f["current_path"]
        md = meta.read_meta(self.tools.r, path)
        extra = self.tools.r.read(str(path), ("-XMP-xmpMM:PreservedFileName", "-XMP-dc:Source")) or {}
        take = None
        tj = meta.find_takeout_json(Path(path))
        if tj:
            t = meta.read_takeout(tj)
            if t and t.get("date"):
                u = datetime.strptime(t["date"], "%Y:%m:%d %H:%M:%S").replace(tzinfo=timezone.utc)
                take = u.astimezone(self.cfg.tz).strftime("%Y:%m:%d %H:%M:%S")
        xmp = None
        for sc in (meta.sidecar_for(path), Path(path).with_suffix(".xmp")):
            if sc.exists() and sc != Path(path):
                xmp = meta.parse_exif_date(self.tools.r.read(str(sc), ("-XMP-exif:DateTimeOriginal",)).get(
                    "DateTimeOriginal"))
                if xmp:
                    break
        source = str(extra.get("Source") or "")
        scan = is_scanner(md.get("make"), md.get("model")) or "album-pages" in Path(path).parts or \
            bool(re.fullmatch(r"[A-Z]{1,4}[0-9A-HJKMNP-TV-Z]{16}", source))
        albums = [k.split("|", 1)[1] if "|" in k else k.split("/", 1)[1] for k in md.get("keywords") or []
                  if k.startswith(("Albums|", "Albums/"))]
        info = {"hand": f["date_source"] == "review", "exif": md.get("date"), "create": md.get("create_date"),
                "takeout": take, "xmp": xmp, "name": str(extra.get("PreservedFileName") or ""),
                "folders": self.folders_of(f["id"]), "albums": albums, "captions": md.get("captions") or [],
                "scan": scan, "digital": bool(md.get("make") or md.get("model"))}
        return info, md

    # -- stage 7 -----------------------------------------------------------------------------------
    def stage7(self, f, now: datetime) -> list[str]:
        info, md = self.info(f)
        d = dt.decide(info, now, self.p4.digital_since)
        raw = meta.is_raw(f["current_path"])
        tags: dict = {}
        did = []
        if d["date"] and d["source"] != "hand" and d["date"] != info.get("exif"):
            tags.update(meta.date_tags(d["date"], md.get("offset") if d["source"] == "exif" else None, raw))
            if d["guess"]:
                tags.update(_keyword_tags(["date/possible"], raw))
            did.append(f"date {d['date']} from the {dt.LABEL[d['source']]}")
        elif d["remove_exif"]:
            tags.update({"XMP-exif:DateTimeOriginal": ""} if raw else {
                "EXIF:DateTimeOriginal": "", "XMP-exif:DateTimeOriginal": "", "EXIF:OffsetTimeOriginal": "",
                "EXIF:SubSecTimeOriginal": ""})
            did.append("date removed - undated")
        if d["remove_create"]:
            tags.update({"XMP-xmp:CreateDate": ""} if raw else {"EXIF:CreateDate": "", "XMP-xmp:CreateDate": ""})
            did.append("future create date removed")
        did += d["notes"]
        key = "would-" if self.dry else ""
        if d["conflict"]:
            self.bump(key + "date-conflicts")
            if not self.dry and not self.m.db.execute("SELECT 1 FROM conflicts WHERE file_id=? AND field='date' AND "
                                                      "status='pending'", (f["id"],)).fetchone():
                cf.add(self.m, f["id"], "date", "date|exif|filename", d["conflict"],
                       {**d["conflict"][0], "why": "the camera's own date (the file name may be when it was saved "
                                                   "or sent)", "confidence": 60})
        if tags:
            self.bump(key + ("dates-guessed" if d["guess"] else "dates-written" if d["date"] else "dates-removed"))
            if d["remove_create"]:
                self.bump(key + "create-dates-removed")
            if not self.dry:
                ok, msg = meta.safe_write(self.tools, Path(f["current_path"]), tags, ident=f["pipeline_id"])
                if not ok:
                    self.bump("write-failed")
                    return [f"couldn't write: {msg}"]
                try:
                    self.m.db.execute("UPDATE files SET sha256_written=? WHERE id=?",
                                      (meta.sha256_file(f["current_path"]), f["id"]))
                except OSError:
                    pass
        elif d["date"]:
            self.bump(key + "dates-kept")
        else:
            self.bump(key + "undated")
        if not self.dry:
            if d["date"]:
                self.update(f["id"], date_taken=d["date"], date_source=d["source"], undated=0)
            elif d["remove_exif"] or not f["date_taken"]:
                self.update(f["id"], date_taken=None, date_source=None, undated=1)
        return did

    # -- stage 8 -----------------------------------------------------------------------------------
    def stage8(self, f) -> list[str]:
        key = "would-" if self.dry else ""
        f = self.row(f["id"])
        if f["gps_lat"] is not None:
            self.bump(key + "gps-kept")
            return ["has GPS - kept"]
        md = meta.read_meta(self.tools.r, f["current_path"])
        if md.get("gps"):
            if not self.dry:
                self.update(f["id"], gps_lat=md["gps"][0], gps_lon=md["gps"][1])
            self.bump(key + "gps-kept")
            return ["has GPS - kept"]
        pending = self.m.db.execute("SELECT 1 FROM conflicts WHERE file_id=? AND field IN ('gps', 'place') AND "
                                    "status='pending'", (f["id"],)).fetchone()
        if pending:
            return ["a location card is already waiting"]
        raw = meta.is_raw(f["current_path"])
        if f["date_source"] not in GUESS_SOURCES:
            before, after = lc.neighbours(self.m.db, f["id"], f["camera_model"], f["date_taken"],
                                          self.p4.neighbour_hours)
            res = lc.from_neighbours(f["date_taken"], before, after, self.p4.neighbour_km) if (before or after) else {}
            if "auto" in res:
                lat, lon = res["auto"]
                self.bump(key + "gps-from-neighbours")
                if not self.dry:
                    tags = {**meta.gps_tags(lat, lon, raw), **_keyword_tags(["location/estimated"], raw)}
                    ok, msg = meta.safe_write(self.tools, Path(f["current_path"]), tags, ident=f["pipeline_id"])
                    if not ok:
                        self.bump("write-failed")
                        return [f"couldn't write: {msg}"]
                    self.update(f["id"], gps_lat=lat, gps_lon=lon)
                return [f"GPS {lat:.5f}, {lon:.5f} - {res['why']}"]
            if "review" in res:
                self.bump(key + "gps-to-review")
                if not self.dry:
                    cf.add(self.m, f["id"], "gps", "gps|neighbours|" + "|".join(c["key"] for c in res["review"]),
                           res["review"] + [lc.NONE_CAND], {**res["rec"], "why": res["why"], "confidence": 50})
                return [f"location to review - {res['why']}"]
        return self.guess_place(f, key)

    def guess_place(self, f, key: str) -> list[str]:
        from imagepipe.phase3 import features as ft

        info_scan = self._is_scan(f)
        if info_scan and not self.p4.geoclip_scans:
            self.bump(key + "no-location")
            return ["scan - no place guess (Settings > Phase 4)"]
        if not (self.ml and self.geo_ok) and not self.ollama:
            self.bump(key + "no-location")
            return ["no location found"]
        try:
            im = ft.load(f["current_path"])
        except Exception as exc:  # noqa: BLE001
            self.bump(key + "no-location")
            return [f"picture not readable: {type(exc).__name__}"]
        b64 = ft.jpeg_b64(im)
        cand = None
        try:
            if self.ml and self.geo_ok:
                if not lc.outdoor(self.ml.scores([b64], lc.SCENE_LABELS)[0]):
                    self.bump(key + "no-location")
                    return ["indoors / close-up - no place guess"]
                g = self.ml.geo([b64])[0]
                place = self.geocoder().places([(g["lat"], g["lon"])])[0]
                if place and g["confidence"] >= self.p4.guess_confidence:
                    cand = lc.place_candidate("geoclip", "GeoCLIP (from the picture)", place, g["confidence"])
            if cand is None and self.ollama:
                o = lc.ask_ollama_place(self.ollama[0], self.ollama[1], im)
                if o["place"] and o["confidence"] >= self.p4.guess_confidence:
                    cand = lc.place_candidate("ollama", f"Ollama ({o['clue'] or 'a clue in the picture'})",
                                              o["place"], o["confidence"])
        except ft.MLError as exc:
            self.bump("guess-errors")
            return [f"place guess failed: {exc}"[:200]]
        if cand is None:
            self.bump(key + "no-location")
            return [f"no place guess at {self.p4.guess_confidence:g} % or more"]
        self.bump(key + "place-to-review")
        if not self.dry:
            cf.add(self.m, f["id"], "place", f"place|{cand['key']}", [cand, lc.NONE_CAND],
                   {**cand, "why": "a guess from the picture - written as a place keyword, not GPS"})
        return [f"place guess to review: {cand['note']}"]

    def _is_scan(self, f) -> bool:
        from imagepipe.phase3.features import is_scanner

        return is_scanner(f["camera_make"], f["camera_model"]) or "album-pages" in Path(f["current_path"]).parts

    # -- batches -----------------------------------------------------------------------------------
    def todo(self, batch: str | None, count: int | None) -> list[str]:
        if batch:
            return [batch]
        rows = self.m.db.execute(
            "SELECT name FROM p3_batches WHERE status='done' AND name NOT IN "
            "(SELECT name FROM p4_batches WHERE status='done') ORDER BY name").fetchall()
        names = [r[0] for r in rows]
        return names if count is None else names[:count]

    def photos(self, batch: str) -> list:
        return self.m.db.execute(
            "SELECT * FROM files WHERE batch=? AND status IN ('processed', 'pending-conflict') AND current_path IS "
            "NOT NULL AND id NOT IN (SELECT file_id FROM p4_files WHERE done_at IS NOT NULL) ORDER BY id",
            (batch,)).fetchall()

    def run(self, batch: str | None = None, count: int | None = 1) -> dict:
        tables = {r[0] for r in self.m.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "p3_batches" not in tables:
            say("Phase 3 hasn't finished any batch yet - nothing for phase 4.")
            return {"status": "finished", "batches": [], "stats": {}}
        names = self.todo(batch, count)
        if not names:
            say("No batches waiting for phase 4 (phase 3 has to finish a batch first).")
            return {"status": "finished", "batches": [], "stats": {}}
        work = {b: self.photos(b) for b in names}
        total = sum(len(v) for v in work.values())
        say(f"{'Dry run - nothing is written. ' if self.dry else ''}Phase 4: {len(names):,} batch(es), {total:,} "
            f"photos ({names[0]} to {names[-1]})")
        self.services()
        self.run_id = None if self.dry else self.m.start_run("phase4", names[0])
        out_dir = self.cfg.reports_dir / "phase4"
        out_dir.mkdir(parents=True, exist_ok=True)
        report = out_dir / f"phase4{'-dry' if self.dry else ''}-{datetime.now(self.cfg.tz):%Y%m%d-%H%M%S}.csv"
        rows: list = []
        status = "finished"
        done: list[str] = []
        now = datetime.now()
        try:
            with Progress("Phase 4 (dates, then location)", total=total * 2, unit="steps") as prog:
                for b in names:
                    photos = work[b]
                    for f in photos:
                        prog.update(extra=f"{b} dates: {Path(f['current_path']).name}")
                        try:
                            did = self.stage7(f, now)
                        except (OSError, ValueError) as exc:
                            did = [f"error: {type(exc).__name__}: {exc}"[:200]]
                            self.bump("errors")
                        rows.append([b, f["pipeline_id"], f["current_path"], "dates", "; ".join(did)])
                        if not self.dry:
                            self.m.db.execute("INSERT INTO p4_files (file_id, dates) VALUES (?, ?) ON CONFLICT"
                                              "(file_id) DO UPDATE SET dates=excluded.dates", (f["id"], "; ".join(did)))
                            self.m.db.commit()
                    for f in photos:
                        prog.update(extra=f"{b} location: {Path(f['current_path']).name}")
                        try:
                            did = self.stage8(f)
                        except (OSError, ValueError) as exc:
                            did = [f"error: {type(exc).__name__}: {exc}"[:200]]
                            self.bump("errors")
                        rows.append([b, f["pipeline_id"], f["current_path"], "location", "; ".join(did)])
                        if not self.dry:
                            self.m.db.execute("UPDATE p4_files SET location=?, done_at=? WHERE file_id=?",
                                              ("; ".join(did), self.m.now(), f["id"]))
                            self.m.db.commit()
                    if self.dry:
                        self.m.db.execute("INSERT INTO p4_batches (name, dry_at) VALUES (?, ?) ON CONFLICT(name) DO "
                                          "UPDATE SET dry_at=excluded.dry_at", (b, self.m.now()))
                    else:
                        self.m.db.execute("INSERT INTO p4_batches (name, status, done_at) VALUES (?, 'done', ?) ON "
                                          "CONFLICT(name) DO UPDATE SET status='done', done_at=excluded.done_at",
                                          (b, self.m.now()))
                    self.m.db.commit()
                    done.append(b)
        except KeyboardInterrupt:
            status = "interrupted"
            say("Stopped. Photos done so far stay done; the next run carries on.")
        finally:
            with open(report, "w", newline="", encoding="utf-8") as fh:
                w = csv.writer(fh)
                w.writerow(["batch", "pipeline_id", "file", "stage", "result"])
                w.writerows(rows)
            say(f"Report: {report}")
            if self.run_id:
                self.m.finish_run(self.run_id, status, self.stats)
        say("Phase 4: " + (", ".join(f"{v:,} {k}" for k, v in sorted(self.stats.items())) or "nothing to do"))
        return {"status": status, "batches": done, "stats": dict(self.stats), "report": str(report)}


def run_phase4(cfg, dry_run: bool = False, batch: str | None = None, count: int | None = 1) -> dict:
    p = Phase4(cfg, dry_run)
    try:
        return p.run(batch, count)
    finally:
        p.close()


# -- the GeoCLIP test (#130) ---------------------------------------------------------------------------
BANDS = ((0, 20), (20, 40), (40, 60), (60, 80), (80, 101))


def gazetteer() -> dict[str, list[tuple[float, float, str]]]:
    """Place name (lower case) -> [(lat, lon, country code)] from reverse_geocoder's GeoNames cities."""
    import os

    import reverse_geocoder

    out: dict[str, list] = {}
    with open(os.path.join(os.path.dirname(reverse_geocoder.__file__), "rg_cities1000.csv"), encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            n = (r.get("name") or "").strip().lower()
            if len(n) >= 4:
                out.setdefault(n, []).append((float(r["lat"]), float(r["lon"]), r["cc"]))
    return out


COMMON = {"home", "park", "beach", "school", "church", "north", "south", "east", "west", "christmas", "wedding",
          "holiday", "family", "party", "photos", "album", "scans", "scan", "pictures", "images", "camera", "summer",
          "winter", "spring", "autumn", "trip", "hall", "house", "farm", "garden", "river", "lake", "mount", "city"}


def known_place(texts: list[str], gaz: dict) -> tuple[float, float, str, str] | None:
    """(lat, lon, cc, name) for one unambiguous place named in these texts (1-3 word names)."""
    found = {}
    for t in texts:
        words = re.findall(r"[A-Za-z][A-Za-z'-]+", t or "")
        for n in (3, 2, 1):
            for i in range(len(words) - n + 1):
                name = " ".join(words[i:i + n]).lower()
                if name in COMMON or name not in gaz:
                    continue
                spots = gaz[name]
                if len({s[2] for s in spots}) == 1 and all(
                        meta_km(spots[0][:2], s[:2]) <= 50 for s in spots):
                    found[name] = spots[0]
    if len(found) != 1:
        return None
    name, s = next(iter(found.items()))
    return s[0], s[1], s[2], name


def meta_km(a, b) -> float:
    return cf.km(a, b)


def run_geotest(cfg, count: int = 200) -> dict:
    """How well GeoCLIP places scans (whose place is known from a keyword, caption, album or folder name) compared
    with camera photos that have real GPS: hits within 25 km / 200 km / the same country per confidence band."""
    from imagepipe.phase3 import features as ft

    p = Phase4(cfg)
    try:
        t = cfg.tools
        p.ml = ft.ML(t.ml.url if t and t.ml else "")
        if not p.ml.health().get("geo"):
            say("imagepipe-ml has no GeoCLIP yet - update the imagepipe-ml image first.")
            return {"status": "finished", "results": {}}
        say("Loading place names (offline) ...")
        gaz = gazetteer()
        rows = p.m.db.execute("SELECT * FROM files WHERE status IN ('processed', 'pending-conflict') AND "
                              "current_path IS NOT NULL").fetchall()
        rnd = random.Random(130)
        rows = list(rows)
        rnd.shuffle(rows)
        gps, scans = [], []
        with Progress("Finding test photos", total=len(rows), unit="photos") as prog:
            for f in rows:
                prog.update()
                if len(gps) >= count and len(scans) >= count:
                    break
                if not Path(f["current_path"]).is_file():
                    continue
                if p._is_scan(f):
                    if len(scans) >= count:
                        continue
                    md = meta.read_meta(p.tools.r, f["current_path"])
                    kp = known_place((md.get("keywords") or []) + (md.get("captions") or []) +
                                     [md.get("title") or ""] + p.folders_of(f["id"]), gaz)
                    if kp:
                        scans.append((f, kp))
                elif f["gps_lat"] is not None and f["camera_model"] and len(gps) < count:
                    gps.append((f, (f["gps_lat"], f["gps_lon"], None, "GPS")))
        say(f"Test photos: {len(scans):,} scans with a known place, {len(gps):,} camera photos with GPS")
        geo = p.geocoder()
        out_rows, table = [], {}
        with Progress("GeoCLIP guesses", total=len(scans) + len(gps), unit="photos") as prog:
            for group, items in (("scans", scans), ("gps", gps)):
                for f, truth in items:
                    prog.update(extra=Path(f["current_path"]).name)
                    try:
                        g = p.ml.geo([ft.jpeg_b64(ft.load(f["current_path"]))])[0]
                    except Exception as exc:  # noqa: BLE001
                        out_rows.append([group, f["pipeline_id"], "", "", "", "", "", f"error: {exc}"[:200]])
                        continue
                    t_cc = truth[2] or (geo.places([(truth[0], truth[1])])[0] or " ").split()[-1]
                    g_cc = (geo.places([(g["lat"], g["lon"])])[0] or " ").split()[-1]
                    dist = cf.km((truth[0], truth[1]), (g["lat"], g["lon"]))
                    band = next(b for b in BANDS if b[0] <= g["confidence"] < b[1])
                    cell = table.setdefault((group, band), [0, 0, 0, 0])
                    cell[0] += 1
                    cell[1] += dist <= 25
                    cell[2] += dist <= 200
                    cell[3] += t_cc == g_cc
                    out_rows.append([group, f["pipeline_id"], truth[3], f"{truth[0]:.4f},{truth[1]:.4f}",
                                     f"{g['lat']:.4f},{g['lon']:.4f}", g["confidence"], round(dist, 1),
                                     "same country" if t_cc == g_cc else f"{t_cc} vs {g_cc}"])
        out_dir = cfg.reports_dir / "phase4"
        out_dir.mkdir(parents=True, exist_ok=True)
        stamp = f"{datetime.now(cfg.tz):%Y%m%d-%H%M%S}"
        with open(out_dir / f"geotest-{stamp}.csv", "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["group", "pipeline_id", "known place", "truth", "guess", "confidence", "km", "country"])
            w.writerows(out_rows)
        lines = ["| group | confidence | photos | within 25 km | within 200 km | same country |", "|---|---|---|---|---|---|"]
        for group in ("scans", "gps"):
            for b in BANDS:
                c = table.get((group, b))
                if c:
                    pc = lambda n: f"{n} ({100 * n / c[0]:.0f} %)"  # noqa: E731
                    lines.append(f"| {group} | {b[0]}-{min(b[1], 100)} % | {c[0]} | {pc(c[1])} | {pc(c[2])} | "
                                 f"{pc(c[3])} |")
        md_path = out_dir / f"geotest-{stamp}.md"
        md_path.write_text("# GeoCLIP test\n\n" + "\n".join(lines) + "\n", encoding="utf-8")
        say("\n".join(lines))
        say(f"Report: {md_path}")
        return {"status": "finished", "results": {f"{k[0]} {k[1][0]}-{k[1][1]}": v for k, v in table.items()},
                "report": str(md_path)}
    finally:
        p.close()
