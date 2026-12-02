"""Phase 4 (#130): stage 7 dates and stage 8 location, batch by batch after phase 3.

    imagepipe phase4 run [--batch B | --count N | --all] [--dry-run]
    imagepipe phase4 geotest [--count 200]

A batch is done once phase 3 has finished it. Stage 7 runs over the whole batch first (so its photos' dates are
settled), then stage 8. A dry run writes nothing and only reports what would happen. Disagreements and image-based
guesses go to the Conflicts tab (date, gps and place cards); nothing there is written until you choose.
"""

from __future__ import annotations

import csv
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
GUESS_SOURCES = ("folder", "album", "caption", "scan-year")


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
        self.own = None          # your own photos' look-alike index (#137)
        self.limited = False     # GeoCLIP limited to your places is ready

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
        if self.p4.own_photos or (self.ml and self.geo_ok):
            self.build_own()

    def build_own(self) -> None:
        """Your own photos with a place: the look-alike index, and GeoCLIP's limited gallery (#137)."""
        from imagepipe.phase3 import features as ft
        from imagepipe.phase4.places import OwnPhotos, towns

        tables = {r[0] for r in self.m.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "p3_files" not in tables:
            return
        say("Loading your photos with a place (look-alike index) ...")
        own = OwnPhotos(self.m.db)
        say(f"  {len(own):,} photos with a place")
        if self.p4.own_photos and len(own):
            self.own = own
        if self.ml and self.geo_ok:
            pts = own.points() + towns()
            try:
                n = self.ml.set_gallery("own", pts)
                self.limited = n > 0
                say(f"  GeoCLIP limited to {n:,} places (yours + NZ/AU towns)")
            except ft.MLError as exc:
                say(f"  GeoCLIP gallery not set ({exc}) - no GeoCLIP second opinion this run")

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
        d = dt.decide(info, now, self.p4.digital_since, self.p4.scan_dates_from)
        raw = meta.is_raw(f["current_path"])
        tags: dict = {}
        did = []
        if d["date"] and d["source"] != "hand" and d["date"] != info.get("exif"):
            tags.update(meta.date_tags(d["date"], md.get("offset") if d["source"] == "exif" else None, raw))
            if d["guess"]:
                tags.update(_keyword_tags(["date/possible"], raw))
            did.append(f"date {d['date']} from the {dt.LABEL[d['source']]}")
        elif d["guess"] and d["date"]:  # e.g. a year set on a scan, kept as it is: marked a guess (#138)
            tags.update(_keyword_tags(["date/possible"], raw))
            did.append(f"date {d['date']} kept as a guess ({dt.LABEL[d['source']]})")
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
        """Your own look-alike photos first, GeoCLIP limited to your places as a second opinion, Ollama when both
        are unsure (#137). A card only at guess_confidence (60 %) or more; written as a place keyword, never GPS."""
        from imagepipe.phase3 import features as ft

        if self._is_scan(f) and not self.p4.geoclip_scans:
            self.bump(key + "no-location")
            return ["scan - no place guess (Settings > Phase 4)"]
        if not self.own and not self.limited and not self.ollama:
            self.bump(key + "no-location")
            return ["no location found"]
        im = b64 = None
        if self.ml or self.ollama:
            try:
                im = ft.load(f["current_path"])
                b64 = ft.jpeg_b64(im)
            except Exception as exc:  # noqa: BLE001
                self.bump(key + "no-location")
                return [f"picture not readable: {type(exc).__name__}"]
        thr = self.p4.guess_confidence
        cands: list[dict] = []
        try:
            if self.ml and b64 and not lc.outdoor(self.ml.scores([b64], lc.SCENE_LABELS)[0]):
                self.bump(key + "no-location")
                return ["indoors / close-up - no place guess"]
            own = geo = None
            if self.own:
                emb = self.m.db.execute("SELECT emb FROM p3_files WHERE file_id=?", (f["id"],)).fetchone()
                own = self.own.guess(emb[0] if emb else None, {f["id"]})
            if self.limited and b64:
                geo = self.ml.geo([b64], gallery="own")[0]
            if own and geo and lc.km((own["lat"], own["lon"]), (geo["lat"], geo["lon"])) <= 25:
                conf = min(100.0, max(own["confidence"], geo["confidence"]) + 10)
                if conf >= thr:
                    cands.append(self._cand("both", "your look-alike photos and GeoCLIP agree", own, conf))
            else:
                if own and own["confidence"] >= thr:
                    cands.append(self._cand("own", f"your look-alike photos ({own['n']} of 10 there)", own,
                                            own["confidence"]))
                if geo and geo["confidence"] >= thr:
                    cands.append(self._cand("geoclip", "GeoCLIP, limited to your places", geo, geo["confidence"]))
            if not cands and self.ollama and im is not None:
                o = lc.ask_ollama_place(self.ollama[0], self.ollama[1], im)
                if o["place"] and o["confidence"] >= thr:
                    cands.append(lc.place_candidate("ollama", f"Ollama ({o['clue'] or 'a clue in the picture'})",
                                                    o["place"], o["confidence"]))
        except ft.MLError as exc:
            self.bump("guess-errors")
            return [f"place guess failed: {exc}"[:200]]
        cands = [c for c in cands if c.get("place")]
        if not cands:
            self.bump(key + "no-location")
            return [f"no place guess at {thr:g} % or more"]
        rec = max(cands, key=lambda c: c["confidence"])
        self.bump(key + "place-to-review")
        if not self.dry:
            cf.add(self.m, f["id"], "place", "place|" + "|".join(c["key"] for c in cands), cands + [lc.NONE_CAND],
                   {**rec, "why": "a guess - written as a place keyword, not GPS"
                    + ("; the guessers disagree" if len(cands) > 1 else "")})
        return ["place guess to review: " + "; ".join(c["note"] for c in cands)]

    def _cand(self, key: str, source: str, g: dict, conf: float) -> dict:
        place = self.geocoder().places([(g["lat"], g["lon"])])[0]
        c = lc.place_candidate(key, source, place, conf) if place else {"key": key}
        c.update(lat=round(g["lat"], 5), lon=round(g["lon"], 5))
        return c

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
          "holiday", "holidays", "family", "party", "photos", "album", "scans", "scan", "pictures", "images", "camera",
          "summer", "winter", "spring", "autumn", "trip", "hall", "house", "farm", "garden", "river", "lake", "mount",
          "city", "ball", "bear", "research", "court", "gold", "card", "work", "birthday", "friends", "kids", "baby",
          "camping", "backup", "documents", "desktop", "misc", "other", "new", "old", "photo", "batch", "drive",
          "station", "bridge", "point", "bay", "island", "valley", "hill", "hills", "creek", "springs", "harbour",
          "port", "fern", "rose", "grace", "victoria", "queen", "king", "prince", "union", "mission", "esk", "ohau"}
LOCAL = ("NZ", "AU")


def known_place(sources: list[tuple[str, str]], gaz: dict) -> tuple[float, float, str, str] | None:
    """(lat, lon, cc, name) for one unambiguous place named in these (text, kind) sources - kind 'places' (a
    Places/ keyword), 'album' or 'folder'. NZ/AU towns first; elsewhere only from a Places/ keyword; ordinary words
    never count (#137)."""
    found = {}
    for t, kind in sources:
        words = re.findall(r"[A-Za-z][A-Za-z'-]+", t or "")
        for n in (3, 2, 1):
            for i in range(len(words) - n + 1):
                name = " ".join(words[i:i + n]).lower()
                if name in COMMON or name not in gaz:
                    continue
                spots = [s for s in gaz[name] if s[2] in LOCAL] or (gaz[name] if kind == "places" else [])
                if spots and len({s[2] for s in spots}) == 1 and all(
                        meta_km(spots[0][:2], s[:2]) <= 50 for s in spots):
                    found[name] = spots[0]
    if len(found) != 1:
        return None
    name, s = next(iter(found.items()))
    return s[0], s[1], s[2], name


def meta_km(a, b) -> float:
    return cf.km(a, b)


def run_geotest(cfg, count: int = 200) -> dict:
    """How well each place guesser does (#137): plain GeoCLIP, GeoCLIP limited to your places, and your own
    look-alike photos (leaving out photos from the same camera within a day, so it can't just copy the same
    outing) - on scans whose place is known from a Places/ keyword, album or folder name, and on camera photos with
    real GPS. Hits within 25 km / 200 km / the same country per confidence band. Changes nothing."""
    from imagepipe.phase3 import features as ft

    p = Phase4(cfg)
    try:
        t = cfg.tools
        p.ml = ft.ML(t.ml.url if t and t.ml else "")
        p.geo_ok = bool(p.ml.health().get("geo"))
        if not p.geo_ok:
            say("imagepipe-ml has no GeoCLIP - only your-own-photos is tested.")
        p.p4.own_photos = True
        p.build_own()
        say("Loading place names (offline) ...")
        gaz = gazetteer()
        rows = list(p.m.db.execute("SELECT * FROM files WHERE status IN ('processed', 'pending-conflict') AND "
                                   "current_path IS NOT NULL").fetchall())
        random.Random(130).shuffle(rows)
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
                    srcs = [(k.split("|", 1)[-1].split("/", 1)[-1], "places") for k in md.get("keywords") or []
                            if k.startswith(("Places|", "Places/"))]
                    srcs += [(k.split("|", 1)[-1].split("/", 1)[-1], "album") for k in md.get("keywords") or []
                             if k.startswith(("Albums|", "Albums/"))]
                    srcs += [(x, "folder") for x in p.folders_of(f["id"])]
                    kp = known_place(srcs, gaz)
                    if kp:
                        scans.append((f, kp))
                elif f["gps_lat"] is not None and f["camera_model"] and len(gps) < count:
                    gps.append((f, (f["gps_lat"], f["gps_lon"], None, "GPS")))
        say(f"Test photos: {len(scans):,} scans with a known place, {len(gps):,} camera photos with GPS")
        geo = p.geocoder()
        methods = (["plain", "limited"] if p.geo_ok else []) + (["own"] if p.own else [])
        out_rows, table = [], {}
        with Progress("Place guesses", total=(len(scans) + len(gps)) * max(1, len(methods)), unit="guesses") as prog:
            for group, items in (("scans", scans), ("gps", gps)):
                for f, truth in items:
                    t_cc = truth[2] or (geo.places([(truth[0], truth[1])])[0] or " ").split()[-1]
                    b64 = None
                    for meth in methods:
                        prog.update(extra=f"{meth}: {Path(f['current_path']).name}")
                        try:
                            if meth == "own":
                                emb = p.m.db.execute("SELECT emb FROM p3_files WHERE file_id=?", (f["id"],)).fetchone()
                                when = dt.parse(f["date_taken"])
                                cam = f["camera_model"] or ""

                                def skip(i, when=when, cam=cam):
                                    if not when or not cam or p.own.cams[i] != cam:
                                        return False
                                    o = dt.parse(p.own.dates[i])
                                    return bool(o and abs((o - when).total_seconds()) < 86400)
                                g = p.own.guess(emb[0] if emb else None, {f["id"]}, skip)
                            else:
                                b64 = b64 or ft.jpeg_b64(ft.load(f["current_path"]))
                                g = p.ml.geo([b64], gallery="own" if meth == "limited" and p.limited else None)[0]
                        except Exception as exc:  # noqa: BLE001
                            out_rows.append([group, meth, f["pipeline_id"], truth[3], "", "", "", "", f"error: {exc}"[:200]])
                            continue
                        if not g:
                            out_rows.append([group, meth, f["pipeline_id"], truth[3], "", "", "", "", "no guess"])
                            continue
                        g_cc = (geo.places([(g["lat"], g["lon"])])[0] or " ").split()[-1]
                        dist = cf.km((truth[0], truth[1]), (g["lat"], g["lon"]))
                        band = next(b for b in BANDS if b[0] <= g["confidence"] < b[1])
                        cell = table.setdefault((group, meth, band), [0, 0, 0, 0])
                        cell[0] += 1
                        cell[1] += dist <= 25
                        cell[2] += dist <= 200
                        cell[3] += t_cc == g_cc
                        out_rows.append([group, meth, f["pipeline_id"], truth[3], f"{truth[0]:.4f},{truth[1]:.4f}",
                                         f"{g['lat']:.4f},{g['lon']:.4f}", g["confidence"], round(dist, 1),
                                         "same country" if t_cc == g_cc else f"{t_cc} vs {g_cc}"])
        out_dir = cfg.reports_dir / "phase4"
        out_dir.mkdir(parents=True, exist_ok=True)
        stamp = f"{datetime.now(cfg.tz):%Y%m%d-%H%M%S}"
        with open(out_dir / f"geotest-{stamp}.csv", "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["group", "method", "pipeline_id", "known place", "truth", "guess", "confidence", "km",
                        "country"])
            w.writerows(out_rows)
        names = {"plain": "GeoCLIP", "limited": "GeoCLIP (your places)", "own": "your photos"}
        lines = ["| group | guesser | confidence | photos | within 25 km | within 200 km | same country |",
                 "|---|---|---|---|---|---|---|"]
        for group in ("scans", "gps"):
            for meth in methods:
                for b in BANDS:
                    c = table.get((group, meth, b))
                    if c:
                        pc = lambda n, c=c: f"{n} ({100 * n / c[0]:.0f} %)"  # noqa: E731
                        lines.append(f"| {group} | {names[meth]} | {b[0]}-{min(b[1], 100)} % | {c[0]} | {pc(c[1])} | "
                                     f"{pc(c[2])} | {pc(c[3])} |")
        md_path = out_dir / f"geotest-{stamp}.md"
        md_path.write_text("# Place guess test\n\n" + "\n".join(lines) + "\n", encoding="utf-8")
        say("\n".join(lines))
        say(f"Report: {md_path}")
        return {"status": "finished", "results": {f"{k[0]} {k[1]} {k[2][0]}-{k[2][1]}": v for k, v in table.items()},
                "report": str(md_path)}
    finally:
        p.close()
