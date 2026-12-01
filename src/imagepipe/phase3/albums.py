"""Album pages sent to ScanSplitter from the Review tab (0.9.6).

Send: when a batch's review choices are processed, every album page marked "ScanSplitter" is uploaded into one
ScanSplitter project per phase 3 batch ("ImagePipe album pages <batch>"), with the ScanSplitter settings from
Settings > External tools. With Ollama set up (0.9.7, #109), Ollama is asked where each photo on the page is and
its boxes replace ScanSplitter's (ScanSplitter often sees touching prints as one photo); those pages are never
approved automatically - they wait for you to check in ScanSplitter. Without Ollama, Approval "auto" approves
pages where ScanSplitter found photos and raised no check. The page waits too (status 'splitting').

Fetch (Run tab button, `imagepipe phase3 fetch-albums`, and at the start of every phase 2 run): every approved page
is exported. Its photos go to sorted/images/album-pages/<page ID>/album-<page ID>-<n>.jpg, each carrying the page's
keywords, albums, caption, title, rating, date, location and scanner, the page's ID in XMP-dc:Source and the page's
original name in PreservedFileName (never the page's own ID - each photo gets its own when phase 2 picks it up).
Named faces whose centre falls inside a photo are moved into that photo; when it isn't certain how a photo was
turned, its faces are left out and that is noted. The page then goes to sorted/excluded/album-page-split. A page
approved with no photos stays a photo (and isn't asked about again). A page approved again in ScanSplitter after
it was exported is exported again, as long as phase 2 hasn't taken the earlier photos yet.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

from imagepipe.fspath import to_db
from imagepipe.phase2 import meta
from imagepipe.progress import Progress
from imagepipe.scansplitter import ScanSplitter, ScanSplitterDown, ScanSplitterError
from imagepipe.triage.apply import free_name, transfer

SCHEMA = """
CREATE TABLE IF NOT EXISTS album_projects (
    batch      TEXT PRIMARY KEY,
    project    TEXT NOT NULL,      -- ScanSplitter project id
    name       TEXT,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS album_splits (
    id          INTEGER PRIMARY KEY,
    file_id     INTEGER NOT NULL UNIQUE,   -- the album page
    review_id   INTEGER,
    batch       TEXT,
    project     TEXT,
    scan_id     TEXT,
    status      TEXT NOT NULL,     -- sent | split | no-photos | error
    prev_status TEXT,              -- the page's status before it was sent (put back if it has no photos)
    sent_at     TEXT,
    exported_at TEXT,
    photos      TEXT,              -- JSON list of the photo files written
    note        TEXT
);
"""
SPLIT_COLUMNS = {"ollama_photos": "INTEGER", "ss_photos": "INTEGER"}  # 0.9.7 (#109): photos found by each
SPLIT_REASON = "album-page-split"
COPY_TAGS = ("-XMP-dc:Subject", "-IPTC:Keywords", "-XMP-lr:HierarchicalSubject", "-XMP-digiKam:TagsList",
             "-XMP-dc:Description", "-EXIF:ImageDescription", "-IPTC:Caption-Abstract", "-XMP-dc:Title",
             "-XMP:Rating", "-EXIF:DateTimeOriginal", "-EXIF:OffsetTimeOriginal", "-XMP-exif:DateTimeOriginal",
             "-GPS:all", "-XMP-exif:GPSLatitude", "-XMP-exif:GPSLongitude", "-EXIF:Make", "-EXIF:Model")


# pages still followed in ScanSplitter: sent and not exported yet, or exported in the last 30 days (approved again?)
LIVE = "(status='sent' OR (status='split' AND exported_at >= ?)) AND project NOT IN (SELECT project FROM ss_projects)"


def recent(m) -> str:
    from datetime import timedelta

    return (datetime.now(m.tz) - timedelta(days=30)).isoformat(timespec="seconds")


def live_count(db, m) -> int:
    ensure(db)
    return db.execute(f"SELECT COUNT(*) FROM album_splits WHERE {LIVE}", (recent(m),)).fetchone()[0]


def say(msg: str) -> None:
    print(msg, flush=True)


def ensure(db) -> None:
    from imagepipe.sscleanup import ensure as ss_ensure

    db.executescript(SCHEMA)
    ss_ensure(db)
    have = {r[1] for r in db.execute("PRAGMA table_info(album_splits)")}
    for col, kind in SPLIT_COLUMNS.items():
        if col not in have:
            db.execute(f"ALTER TABLE album_splits ADD COLUMN {col} {kind}")


def ollama_of(cfg) -> tuple[str, str] | None:
    t = cfg.tools
    return (t.ollama.url, t.ollama.model) if t and t.ollama.url and t.ollama.model else None


def shrink_mm(cfg) -> float:
    from imagepipe.phase3.config import Phase3Config

    return (cfg.phase3 or Phase3Config()).ollama_box_shrink_mm


def image_scale(path) -> tuple[float | None, float | None]:
    """(DPI, width in pixels) of an image file - for millimetres on its ScanSplitter scan (#127)."""
    from PIL import Image

    try:
        with Image.open(path) as im:
            dpi = im.info.get("dpi")
            d = float(dpi[0]) if isinstance(dpi, tuple) and dpi and dpi[0] else None
            return (d if d and d >= 50 else None), float(im.size[0])
    except (OSError, ValueError, TypeError):
        return None, None


def ollama_boxes(ss: ScanSplitter, ollama: tuple[str, str] | None, pid: str, sid: str, scan: dict,
                 margin: float = 0.0) -> dict:
    """Ask Ollama where the photos on a scan are and put its boxes on the scan in place of ScanSplitter's (#109),
    each made `margin` px smaller on every side (#127). Returns {asked, applied, ollama, scansplitter, note}.
    Without Ollama set up: asked False, nothing changed."""
    found = len(scan.get("boxes") or [])
    if ollama is None:
        return {"asked": False, "applied": False, "ollama": None, "scansplitter": found, "note": ""}
    from io import BytesIO

    from PIL import Image

    from imagepipe.phase3 import features as ft

    try:
        with Image.open(BytesIO(ss.scan_image(pid, sid))) as im:
            im = im.convert("RGB")
            im.thumbnail((1280, 1280))
            boxes = ft.ask_ollama_boxes(ollama[0], ollama[1], im)
    except (ft.MLError, ScanSplitterError, OSError) as exc:
        if isinstance(exc, ScanSplitterDown):
            raise
        return {"asked": True, "applied": False, "ollama": None, "scansplitter": found,
                "note": f"Ollama boxes not used: {str(exc)[:120]}"}
    if not boxes:
        return {"asked": True, "applied": False, "ollama": 0 if boxes is not None else None, "scansplitter": found,
                "note": "Ollama found no photos - ScanSplitter's boxes kept" if boxes is not None
                else "Ollama's answer couldn't be read - ScanSplitter's boxes kept"}
    from imagepipe.scansplitter import boxes_from

    template = (scan.get("boxes") or [None])[0]
    try:
        ss.set_boxes(pid, sid, boxes_from(boxes, scan, template, margin), scan.get("revision"))
    except ScanSplitterDown:
        raise
    except ScanSplitterError as exc:
        return {"asked": True, "applied": False, "ollama": len(boxes), "scansplitter": found,
                "note": f"ScanSplitter didn't take Ollama's boxes ({str(exc)[:120]}) - its own boxes kept"}
    return {"asked": True, "applied": True, "ollama": len(boxes), "scansplitter": found,
            "note": f"boxes set by Ollama: {len(boxes)} photo(s) (ScanSplitter had found {found})"}


def waiting(db) -> int:
    ensure(db)
    return db.execute("SELECT COUNT(*) FROM album_splits WHERE status='sent'").fetchone()[0]


class Albums:
    """Works through a Phase2 (or Phase3) object `p`: its manifest, exiftool and exclude()."""

    def __init__(self, p):
        self.p = p
        self.m = p.m
        ensure(self.m.db)
        tools = p.cfg.tools
        self.ss_cfg = tools.scansplitter if tools else None
        self.approval = self.ss_cfg.approval if self.ss_cfg else "auto"
        self.ollama = ollama_of(p.cfg)
        self._ss: ScanSplitter | None = None
        self._live: dict[str, dict] = {}
        self.stats: dict[str, int] = {}

    def bump(self, key: str, n: int = 1) -> None:
        self.stats[key] = self.stats.get(key, 0) + n

    def ss(self) -> ScanSplitter:
        if self._ss is None:
            url = self.ss_cfg.url if self.ss_cfg else ""
            self._ss = ScanSplitter(url)
            if not self._ss.health():
                raise ScanSplitterDown(f"ScanSplitter at {url} isn't answering /api/health")
        return self._ss

    # -- send ------------------------------------------------------------------------------------
    def project_for(self, batch: str) -> str:
        row = self.m.db.execute("SELECT project FROM album_projects WHERE batch=?", (batch,)).fetchone()
        if row is not None:
            try:
                self.ss().project(row[0])
                return row[0]
            except ScanSplitterError as exc:
                if "HTTP 404" not in str(exc):
                    raise
        name = f"ImagePipe album pages {batch}"
        pid = self.ss().create_project(name)
        if self.ss_cfg is not None:
            self.ss().update_settings(pid, self.ss_cfg.project_settings())
        self.m.db.execute("INSERT OR REPLACE INTO album_projects (batch, project, name, created_at) VALUES "
                          "(?, ?, ?, ?)", (batch, pid, name, self.m.now()))
        self.m.db.commit()
        say(f"ScanSplitter project: '{name}' ({pid})")
        return pid

    def send(self, items: list, prog=None, out: list | None = None) -> list[tuple[int, bool, str]]:
        """items: [(review row, file row)]. Uploads each page into its batch's project; with Ollama set up, Ollama's
        photo boxes replace ScanSplitter's and the page waits for you to approve it in ScanSplitter (#109).
        Returns [(review id, ok, message)] (also appended to `out` as they come). ScanSplitterDown is raised
        (nothing more is sent)."""
        out = out if out is not None else []
        for rv, f in items:
            batch = rv["batch"] or f["batch"] or "unbatched"
            if prog:
                prog.set_extra(f"ScanSplitter: {Path(f['current_path']).name}")
            try:
                if f["status"] == "excluded" or not f["current_path"] or not Path(f["current_path"]).is_file():
                    raise ValueError("the page isn't where the manifest says")
                pid = self.project_for(batch)
                scans = self.ss().add_image(pid, Path(f["current_path"]))
                if not scans:
                    raise ScanSplitterError("ScanSplitter made no scan from the page")
                sid = scans[0]["id"]
                done = self.ss().wait_detection(pid, [sid], tick=prog.set_extra if prog else None)
                scan = done.get(sid) or {}
                if prog:
                    prog.set_extra(f"Ollama: {Path(f['current_path']).name}")
                from imagepipe.scansplitter import px_per_mm

                dpi, src_w = image_scale(f["current_path"])
                ob = ollama_boxes(self.ss(), self.ollama, pid, sid, scan,
                                  shrink_mm(self.p.cfg) * px_per_mm(scan, dpi, src_w))
                auto = (not ob["asked"]) and self.approval == "auto" and scan.get("boxes") and not scan.get("flags")
                if auto:
                    self.ss().approve(pid, sid)
                note = "; ".join(x for x in (
                    ob["note"] or f"{len(scan.get('boxes') or [])} photo(s) found",
                    "approved automatically" if auto else "waiting for you in ScanSplitter") if x)
                self.m.db.execute(
                    "INSERT OR REPLACE INTO album_splits (file_id, review_id, batch, project, scan_id, status, "
                    "prev_status, sent_at, note, ollama_photos, ss_photos) VALUES (?, ?, ?, ?, ?, 'sent', ?, ?, ?, ?, ?)",
                    (f["id"], rv["id"], batch, pid, sid, f["status"], self.m.now(), note, ob["ollama"],
                     ob["scansplitter"]))
                self.p.update(f["id"], status="splitting")
                self.m.event(self.p.run_id, f["id"], "albums", "sent-to-scansplitter",
                             f"project {pid}, scan {sid}; {note}")
                self.m.db.commit()
                self.bump("pages-sent")
                if ob["applied"]:
                    self.bump("pages-boxed-by-ollama")
                out.append((rv["id"], True, f"sent to ScanSplitter ({note})"))
            except ScanSplitterDown:
                raise
            except (ScanSplitterError, ValueError, OSError) as exc:
                out.append((rv["id"], False, str(exc)[:300]))
            if prog:
                prog.update()
        return out

    # -- fetch -----------------------------------------------------------------------------------
    def live(self, pid: str) -> dict:
        if pid not in self._live:
            self._live[pid] = {s["id"]: s for s in self.ss().project(pid).get("scans", [])}
        return self._live[pid]

    def fetch(self, prog=None) -> dict:
        rows = self.m.db.execute(f"SELECT * FROM album_splits WHERE {LIVE} ORDER BY id", (recent(self.m),)).fetchall()
        for row in rows:
            if prog:
                prog.set_extra(f"page {row['file_id']}")
            try:
                self.fetch_one(row, prog)
            except ScanSplitterDown:
                raise
            except (ScanSplitterError, OSError, ValueError) as exc:
                self.m.db.execute("UPDATE album_splits SET note=? WHERE id=?", (str(exc)[:300], row["id"]))
                self.m.db.commit()
                self.bump("errors")
                say(f"  page {row['file_id']}: {exc}")
            if prog:
                prog.update()
        return dict(self.stats)

    def fetch_one(self, row, prog=None) -> None:
        pid, sid = row["project"], row["scan_id"]
        try:
            live = self.live(pid)
        except ScanSplitterError as exc:
            if "HTTP 404" in str(exc):
                if row["status"] == "sent":  # deleted before it finished: back to the Review tab (#125)
                    from imagepipe.sscleanup import album_back_to_review

                    album_back_to_review(self.p, row, f"ScanSplitter project {pid} was deleted before it finished "
                                                      "- send it again, or choose")
                    self.bump("back-to-review")
                return
            raise
        scan = live.get(sid)
        if row["status"] == "split":  # approved again after it was exported?
            if scan is None or scan.get("status") not in ("approved", "auto_approved"):
                return
            approved, exported = parse_time(scan.get("reviewed_at")), parse_time(row["exported_at"])
            if approved and exported and approved > exported:
                self.reexport(row, scan, prog)
            return
        if self.approval == "project" and not all(s.get("status") in ("approved", "auto_approved")
                                                  for s in live.values()):
            self.bump("pages-waiting")
            return
        if scan is not None and scan.get("status") not in ("approved", "auto_approved"):
            self.bump("pages-waiting")
            return
        page = self.p.row(row["file_id"])
        if scan is None or not scan.get("boxes"):
            self.no_photos(row, page, "deleted in ScanSplitter" if scan is None else "approved with no photos")
            return
        photos = self.ss().export_scan(pid, sid, tick=prog.set_extra if prog else None)
        if not photos:
            self.no_photos(row, page, "ScanSplitter exported no photos")
            return
        written, notes = self.write_photos(page, scan, photos)
        dest = self.p.excluded / SPLIT_REASON
        self.p.exclude(page, SPLIT_REASON, f"{len(written)} photo(s) split out in ScanSplitter", dest_dir=dest)
        self.m.db.execute("UPDATE album_splits SET status='split', exported_at=?, photos=?, note=? WHERE id=?",
                          (self.m.now(), json.dumps(written), "; ".join(notes) or None, row["id"]))
        if row["review_id"]:
            self.m.db.execute("UPDATE reviews SET status='split', decided_at=? WHERE id=?",
                              (self.m.now(), row["review_id"]))
        self.m.event(self.p.run_id, page["id"], "albums", "split", json.dumps(written))
        self.m.db.commit()
        self.bump("pages-split")
        self.bump("photos-written", len(written))

    def no_photos(self, row, page, why: str) -> None:
        """No photos came out: the page stays a photo, with its old status, and isn't asked about again."""
        if page is not None and page["status"] == "splitting":
            self.p.update(page["id"], status=row["prev_status"] or "processed")
        if page is not None:
            self.m.db.execute("DELETE FROM flags WHERE file_id=? AND flag='album-page'", (page["id"],))
            self.p.flag(page["id"], "not-album-page", f"ScanSplitter: {why}")
        self.m.db.execute("UPDATE album_splits SET status='no-photos', exported_at=?, note=? WHERE id=?",
                          (self.m.now(), why, row["id"]))
        if row["review_id"]:
            self.m.db.execute("UPDATE reviews SET status='no-photos', decided_at=? WHERE id=?",
                              (self.m.now(), row["review_id"]))
        self.m.db.commit()
        self.bump("pages-no-photos")

    def reexport(self, row, scan, prog=None) -> None:
        old = json.loads(row["photos"] or "[]")
        if any(not Path(f).is_file() for f in old):
            self.m.db.execute("UPDATE album_splits SET note=? WHERE id=?",
                              ("approved again in ScanSplitter, but phase 2 has already taken the earlier photos - "
                               "fix them in the library", row["id"]))
            self.m.db.commit()
            self.bump("reexport-too-late")
            return
        page = self.p.row(row["file_id"])
        photos = self.ss().export_scan(row["project"], row["scan_id"], tick=prog.set_extra if prog else None)
        aside = self.p.excluded / "album-reprocessed"
        aside.mkdir(parents=True, exist_ok=True)
        for f in old:
            transfer(f, free_name(aside / Path(f).name), None, self.p.tc.verify)
        written, notes = self.write_photos(page, scan, photos) if photos else ([], [])
        self.m.db.execute("UPDATE album_splits SET exported_at=?, photos=?, note=? WHERE id=?",
                          (self.m.now(), json.dumps(written), "; ".join(["exported again"] + notes), row["id"]))
        self.m.db.commit()
        self.bump("pages-reexported")

    # -- the photos ----------------------------------------------------------------------------------
    def write_photos(self, page, scan, photos: list) -> tuple[list[str], list[str]]:
        page_pid = page["pipeline_id"] or f"file{page['id']}"
        out_dir = self.p.tc.bucket_dir("images") / "album-pages" / page_pid
        out_dir.mkdir(parents=True, exist_ok=True)
        src = page["current_path"]
        md = meta.read_meta(self.p.tools.r, src)
        pres = self.p.tools.r.read(str(src), ("-XMP-xmpMM:PreservedFileName",)).get("PreservedFileName")
        preserved = str(pres or "").strip() or Path(self.p.original_path(page["id"]) or src).name
        faces, notes = self.face_plan(md, scan, photos)
        written = []
        for n, (name, data) in enumerate(sorted(photos, key=lambda x: x[0]), 1):
            ext = (Path(name).suffix.lower() or ".jpg").replace(".jpeg", ".jpg")
            dest = free_name(out_dir / f"album-{page_pid}-{n}{ext}")
            with open(dest, "xb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            args = ["-m", "-overwrite_original", "-TagsFromFile", str(src), *COPY_TAGS,
                    f"-XMP-dc:Source={page_pid}", f"-XMP-xmpMM:PreservedFileName={preserved}", str(dest)]
            res = meta._run(self.p.tools.w, args)
            if "1 image files updated" not in res and "1 files updated" not in res:
                notes.append(f"photo {n}: page metadata not copied ({res[:120]})")
            if faces and faces[n - 1]:
                ok, msg = meta._write_regions(self.p.tools.w, dest, faces[n - 1])
                if not ok:
                    notes.append(f"photo {n}: faces not written ({msg[:120]})")
            written.append(to_db(str(dest)))
        return written, notes

    def face_plan(self, md: dict, scan: dict, photos: list) -> tuple[list | None, list[str]]:
        """Face regions per exported photo (in export order), or None. Faces are only moved when it is certain which
        box each photo came from and that it wasn't turned: as many photos as boxes, no rotation on any box, each
        photo the shape of its box, and the page itself not marked as rotated."""
        regions = (md.get("regions") or {}).get("RegionList") or []
        named = [r for r in regions if isinstance(r, dict) and r.get("Name") and isinstance(r.get("Area"), dict)]
        if not named:
            return None, []
        boxes = scan.get("boxes") or []
        W, H = float(scan.get("width") or 0), float(scan.get("height") or 0)
        return face_plan_for(md, boxes, W, H, photos)


def face_plan_for(md: dict, boxes: list, W: float, H: float, photos: list) -> tuple[list | None, list[str]]:
    """See Albums.face_plan. Boxes are ScanSplitter's: x/y the centre (#127)."""
    from imagepipe.scansplitter import box_rect

    regions = (md.get("regions") or {}).get("RegionList") or []
    named = [r for r in regions if isinstance(r, dict) and r.get("Name") and isinstance(r.get("Area"), dict)]
    if not named:
        return None, []
    why = None
    if md.get("orientation") not in (None, 1):
        why = "the page is marked as rotated"
    elif len(boxes) != len(photos) or not W or not H:
        why = "photos and boxes don't line up"
    elif any(float(b.get(k) or 0) for b in boxes for k in ("rotation", "angle", "rotate")):
        why = "a photo was turned"
    sizes = []
    if why is None:
        from io import BytesIO

        from PIL import Image

        for (_n, data), b in zip(sorted(photos, key=lambda x: x[0]), boxes):
            with Image.open(BytesIO(data)) as im:
                sizes.append(im.size)
            bw, bh = float(b.get("width") or 0), float(b.get("height") or 0)
            if not bw or not bh or abs((im.size[0] / im.size[1]) - (bw / bh)) > 0.08 * (bw / bh):
                why = "a photo was turned or cropped differently"
                break
    if why is not None:
        return None, [f"{len(named)} named face(s) left out: {why}"]
    out = []
    for b, (pw, ph) in zip(boxes, sizes):
        bx, by, bw, bh = box_rect(b)
        mine = []
        for r in named:
            a = r["Area"]
            try:
                cx, cy, rw, rh = float(a["X"]) * W, float(a["Y"]) * H, float(a["W"]) * W, float(a["H"]) * H
            except (KeyError, TypeError, ValueError):
                continue
            if bx <= cx <= bx + bw and by <= cy <= by + bh:
                mine.append({**r, "Area": {"X": round((cx - bx) / bw, 6), "Y": round((cy - by) / bh, 6),
                                           "W": round(min(1.0, rw / bw), 6), "H": round(min(1.0, rh / bh), 6),
                                           "Unit": "normalized"}})
        out.append({"AppliedToDimensions": {"W": pw, "H": ph, "Unit": "pixel"}, "RegionList": mine}
                   if mine else None)
    return out, []


def parse_time(value) -> datetime | None:
    if not value:
        return None
    try:
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if t.tzinfo is None:
        from datetime import timezone

        t = t.replace(tzinfo=timezone.utc)
    return t


def fetch_waiting(p, quiet_if_none: bool = True) -> dict:
    """Export every approved album page (and re-export pages approved again). Used by the Fetch split photos job and
    at the start of phase 2 runs. ScanSplitter being down is reported, not raised."""
    a = Albums(p)
    rows = p.m.db.execute(f"SELECT COUNT(*) FROM album_splits WHERE {LIVE}", (recent(p.m),)).fetchone()[0]
    if not rows:
        if not quiet_if_none:
            say("No album pages in ScanSplitter.")
        return {}
    if a.ss_cfg is None or not a.ss_cfg.url:
        say("Album pages are waiting in ScanSplitter, but no ScanSplitter address is set (Settings > External tools).")
        return {}
    try:
        with Progress("Album pages in ScanSplitter", total=rows, unit="pages") as prog:
            stats = a.fetch(prog)
    except ScanSplitterDown as exc:
        say(f"Album pages not fetched: {exc}")
        return {"scansplitter-down": 1}
    if stats:
        say("Album pages: " + ", ".join(f"{v:,} {k}" for k, v in sorted(stats.items())))
    return stats


def run_fetch(cfg) -> dict:
    from imagepipe.phase2.run import Phase2

    p = Phase2(cfg)
    try:
        p.run_id = p.m.start_run("album-fetch", None)
        stats = fetch_waiting(p, quiet_if_none=False)
        p.m.finish_run(p.run_id, "finished", stats)
    finally:
        p.close()
    from imagepipe.sscleanup import after_fetch

    after_fetch(cfg)  # finished ImagePipe projects deleted from ScanSplitter (#125)
    return stats
