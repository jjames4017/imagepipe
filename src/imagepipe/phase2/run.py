"""Phase 2 run: stage 1 (month batches), stage 2 (ID check + fingerprint, then the ID written into
the file), stage 4 (exact duplicates), Google Takeout dates/GPS and the per-batch checks.

One batch per run:

1. Find   - every photo in <filestack>/imagepipe/intake/photoprism/ (the PhotoPrism export)
            and in the categories whose pipeline is imagepipe (sorted/images, sorted/raw):
            date taken (EXIF, else Google Takeout), recorded in the manifest. The PhotoPrism
            photos get their own batches (pp-...), and those are all taken first.
2. Batch  - one batch per calendar month by date taken, split above `batch_size`;
            undated photos in batches of `batch_size`.
3. Stage 1 - the oldest waiting batch moves to <filestack>/imagepipe/processing/<batch>/,
            with the .json/.xmp/.aae files that belong to each photo.
4. Stage 2a - ID check (`<ID>_` name prefix or XMP-dc:Identifier; a known ID on a
            different file is a re-entry), SHA-256, pixel hash (a full decode: a photo
            that doesn't decode goes to excluded/10-corrupt), wrong extensions corrected,
            orientation tag and low-resolution flags.
5. Stage 4 - byte-identical copies: one is kept, the rest go to excluded/01-exact-dup.
            Pixel-identical copies with different metadata: non-conflicting metadata is
            merged into the kept copy (captions joined; keywords and faces merged; highest
            rating; camera, title and orientation from the kept copy), conflicting dates
            and GPS go to the Conflicts tab, the others go to excluded/02-pixel-dup.
6. Stage 2b - the ID (and Takeout dates/GPS where the photo has none) is written into each
            kept file: into a copy first, which must open and read the ID back, then swapped
            in. RAW files get a sidecar <name>.<ext>.xmp instead. The file is renamed
            <ID>.<ext> (first name kept in XMP-xmpMM:PreservedFileName). A Takeout value that disagrees with the photo is a conflict.
7. Checks - burst sequences flagged.

Stopping (Stop button or Ctrl+C) keeps everything done; the next run carries on with the
same batch. Nothing is deleted: every file taken out goes to sorted/excluded/<reason>/ and
a row in <reports_dir>/excluded.csv.
"""

from __future__ import annotations

import csv
import json
import logging
import os
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from imagepipe import ids
from imagepipe.detect import EXT_KIND, IMAGE_EXT, RAW_EXT, SIDECAR_EXT, VIDEO_EXT, extension
from imagepipe.fspath import to_db
from imagepipe.manifest import Manifest
from imagepipe.phase2 import conflicts as cf
from imagepipe.phase2 import meta, names
from imagepipe.progress import Progress
from imagepipe.triage.apply import MoveError, free_name, transfer

log = logging.getLogger("imagepipe")
STAGE = "phase2"
MULTI_FRAME_EXT = {"gif", "png", "apng", "webp", "tif", "tiff"}  # can hold more than one frame (#91)
FORMAT_RANK = {"tif": 4, "tiff": 4, "png": 4, "heic": 3, "heif": 3, "avif": 3, "jpg": 2, "jpeg": 2}
EXCLUDED_COLUMNS = ("pipeline_id", "original_path", "excluded_path", "reason", "keeper_pipeline_id", "similarity",
                    "width", "height", "size", "timestamp")
TRAVELLING_EXT = {"json"} | SIDECAR_EXT  # files that travel with their photo
PP_SOURCE = "intake/photoprism"        # the PhotoPrism export; its batches go first
PP_PREFIX = "pp-"
PIPE_SOURCES = "(source LIKE 'sorted/%' OR source LIKE 'intake/%')"


def live_clip(p: Path) -> bool:
    """A Live Photo clip: a video next to a photo of the same name (it travels with the photo)."""
    if extension(p.name) not in VIDEO_EXT:
        return False
    stem = p.stem.lower()
    return any(extension(o.name) in IMAGE_EXT | RAW_EXT and o.stem.lower() == stem
               for o in p.parent.iterdir() if o != p)


class Phase2Error(Exception):
    pass


def say(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)
    log.info(msg)


MERGE_SCHEMA = """
CREATE TABLE IF NOT EXISTS merges (       -- what each merged copy added to its keeper (0.9.8, #116: to undo it)
    id         INTEGER PRIMARY KEY,
    keeper_id  INTEGER NOT NULL,
    loser_id   INTEGER NOT NULL,
    added      TEXT,                      -- JSON: keywords, captions, faces (names), rating_before
    created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_merges_pair ON merges (keeper_id, loser_id);
CREATE TABLE IF NOT EXISTS not_same (     -- pairs you said are different photos: never matched again (#116)
    a_id       INTEGER NOT NULL,
    b_id       INTEGER NOT NULL,
    created_at TEXT,
    PRIMARY KEY (a_id, b_id)
);
"""


def excluded_name(pid: str, name: str) -> str:
    """<ID>_<name> in an excluded folder; just <ID>.<ext> when the name already is the ID (#110)."""
    rest = strip_id(name)
    if Path(rest).stem.upper() == pid.upper():
        return f"{pid}{Path(rest).suffix}"
    return f"{pid}_{rest}"


def double_id_name(pid: str, name: str) -> str | None:
    """The tidy name for an excluded file named <ID>_<ID>.<ext> before 0.9.7 (#110), or None."""
    stem, ext = Path(name).stem, Path(name).suffix
    if pid and stem.upper() == f"{pid}_{pid}".upper():
        return f"{pid}{ext}"
    return None


def strip_id(name: str) -> str:
    found = ids.id_from_name(name)
    if found and name.startswith(found + "_"):
        return name[len(found) + 1:]
    return name


class Phase2:
    def __init__(self, cfg):
        if cfg.triage is None:
            raise Phase2Error("Phase 2 needs the triage section (it uses the filestack and categories)")
        self.cfg, self.tc, self.p2 = cfg, cfg.triage, cfg.phase2
        self.m = Manifest(cfg.manifest, cfg.tz)
        self.tools = meta.Tools()
        self.run_id = None
        self._geo = None  # place names for the {place} token, loaded when first needed
        self.stats: dict[str, int] = defaultdict(int)
        self.processing = self.tc.imagepipe_dir / "processing"
        self.excluded = self.tc.sorted_dir / "excluded"
        self.excluded_csv = cfg.reports_dir / "excluded.csv"
        self.m.db.executescript(MERGE_SCHEMA)
        have = {r[1] for r in self.m.db.execute("PRAGMA table_info(files)")}
        if "derived_from" not in have:  # a working copy (RAW -> JPEG, BMP -> PNG) points at its original
            self.m.db.execute("ALTER TABLE files ADD COLUMN derived_from INTEGER")
            self.m.db.commit()

    def close(self):
        self.tools.close()
        self.m.close()

    # -- small helpers -------------------------------------------------------------------
    def row(self, file_id: int):
        return self.m.db.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()

    def update(self, file_id: int, **cols) -> None:
        cols["updated_at"] = self.m.now()
        sets = ", ".join(f"{k}=?" for k in cols)
        self.m.db.execute(f"UPDATE files SET {sets} WHERE id=?", (*cols.values(), file_id))

    def flag(self, file_id: int, flag: str, detail: str) -> None:
        self.m.db.execute("INSERT OR REPLACE INTO flags (file_id, flag, detail, created_at) VALUES (?, ?, ?, ?)",
                          (file_id, flag, detail, self.m.now()))
        self.stats[f"flag:{flag}"] += 1

    def add_copy(self, file_id: int, original: str, role: str, dup_file_id: int | None = None) -> None:
        self.m.db.execute("INSERT OR IGNORE INTO copies (file_id, original_path, role, dup_file_id, created_at) "
                          "VALUES (?, ?, ?, ?, ?)", (file_id, to_db(original), role, dup_file_id, self.m.now()))

    def new_name(self, r, pid: str, path: Path, md: dict, first_name: str | None, updates: dict) -> str:
        tpl = self.p2.file_name
        place = None
        if "{place}" in tpl:
            lat = updates.get("gps_lat", r["gps_lat"])
            lon = updates.get("gps_lon", r["gps_lon"])
            if (lat is None or lon is None) and md.get("gps"):
                lat, lon = md["gps"]
            if lat is not None and lon is not None:
                if self._geo is None:
                    from imagepipe.triage.naming import Geocoder
                    self._geo = Geocoder(True)
                place = (self._geo.places([(float(lat), float(lon))]) or [None])[0]
        stem = names.file_stem(tpl, pid, updates.get("date_taken") or md.get("date") or r["date_taken"],
                               Path(first_name).stem if first_name else None, r["camera_model"], place)
        return stem + path.suffix

    def first_name(self, r) -> str | None:
        """The photo's name before anything renamed it: before triage (from the triage database), else as it
        arrived in phase 2 (the PhotoPrism export keeps PhotoPrism's names)."""
        pid = r["pipeline_id"]
        if pid and self.tc.database.exists():
            try:
                tdb = sqlite3.connect(f"file:{self.tc.database}?mode=ro", uri=True)
                try:
                    hit = tdb.execute("SELECT rel_path FROM files WHERE triage_id=? LIMIT 1", (pid,)).fetchone()
                finally:
                    tdb.close()
                if hit and hit[0]:
                    return os.path.basename(hit[0])
            except sqlite3.Error:
                pass
        orig = self.original_path(r["id"])
        return os.path.basename(orig) if orig else None

    def original_path(self, file_id: int) -> str | None:
        r = self.m.db.execute("SELECT original_path FROM copies WHERE file_id=? AND role='original' LIMIT 1",
                              (file_id,)).fetchone()
        return r[0] if r else None

    def fetch_album_photos(self) -> None:
        """Album pages approved in ScanSplitter: their photos into sorted/images before photos are looked for."""
        from imagepipe.phase3 import albums

        try:
            if albums.live_count(self.m.db, self.m):
                albums.fetch_waiting(self)
        except Exception as exc:  # noqa: BLE001 - never stops phase 2; the Fetch split photos job shows more
            say(f"Album pages in ScanSplitter not fetched: {exc}")

    # -- 1. find ------------------------------------------------------------------------
    def roots(self) -> list[tuple[str, str, Path]]:
        """(category, source, folder) to look in: the PhotoPrism export first."""
        out = [("photoprism", PP_SOURCE, self.tc.imagepipe_dir / "intake" / "photoprism")]
        out += [(cat, f"sorted/{cat}", self.tc.bucket_dir(cat)) for cat in self.tc.categories_for("imagepipe")]
        return out

    def find(self) -> None:
        with Progress("Looking for photos", unit="files") as look:  # shows straight away, while folders are walked
            todo, where = self._walk(look)
        say(f"Photos to read in {', '.join(where) or 'nothing (no folders yet)'}: {len(todo):,}")
        self._read_found(todo)

    def _walk(self, look) -> tuple[list, list]:
        todo = []
        where = []
        for cat, source, root in self.roots():
            if not root.is_dir():
                continue
            where.append(source)
            known = {r["rel_path"]: r for r in self.m.db.execute(
                "SELECT id, rel_path, size, mtime, status FROM files WHERE source=?", (source,))}
            seen = set()
            for dirpath, dirs, files in os.walk(root):
                dirs.sort()
                for name in sorted(files):
                    if extension(name) in TRAVELLING_EXT or name.startswith((".ipw-", ".ipc-")):
                        continue
                    p = Path(dirpath) / name
                    if source == PP_SOURCE and live_clip(p):
                        continue
                    rel = to_db(str(p.relative_to(root)))
                    look.update(extra=f"{source}/{rel}")
                    seen.add(rel)
                    st = p.stat()
                    old = known.get(rel)
                    if old is not None and old["status"] not in ("waiting", "missing"):
                        continue  # moved on already; a new file at the same path would be odd - left alone
                    if old is not None and (old["size"], old["mtime"]) == (st.st_size, st.st_mtime) \
                            and old["status"] == "waiting":
                        continue
                    todo.append((cat, source, root, p, rel, st, old))
            for rel, r in known.items():
                if r["status"] == "waiting" and rel not in seen:
                    self.update(r["id"], status="missing")
        self.m.db.commit()
        return todo, where

    def _read_found(self, todo: list) -> None:
        if not todo:
            return
        with Progress("Find photos", total=len(todo), total_bytes=sum(t[5].st_size for t in todo)) as prog:
            for n, (cat, source, root, p, rel, st, old) in enumerate(todo, 1):
                prog.set_extra(rel)
                md = meta.read_meta(self.tools.r, p)
                tj = meta.find_takeout_json(p)
                take = meta.read_takeout(tj) if tj else None
                date, date_source = md.get("date"), "exif" if md.get("date") else None
                if not date and take and take.get("date"):
                    date, date_source = take["date"], "takeout"
                gps = md.get("gps")
                ext = extension(p.name)
                cols = dict(
                    top_folder=rel.split("/", 1)[0] if "/" in rel else "", size=st.st_size, mtime=st.st_mtime,
                    ext=ext, kind=EXT_KIND.get(ext, "unknown"), date_taken=date, date_source=date_source,
                    undated=0 if date else 1, gps_lat=gps[0] if gps else None, gps_lon=gps[1] if gps else None,
                    orientation=md.get("orientation"), width=md.get("width"), height=md.get("height"),
                    camera_make=md.get("make"), camera_model=md.get("model"), category=cat,
                    takeout_json=to_db(str(tj)) if tj else None, takeout=json.dumps(take) if take else None,
                    current_path=to_db(str(p)), status="waiting", stage="found", last_seen_run=self.run_id,
                    updated_at=self.m.now())
                if old is None:
                    cols.update(source=source, rel_path=rel, first_seen_run=self.run_id, catalogued_at=self.m.now())
                    names = ", ".join(cols)
                    self.m.db.execute(f"INSERT INTO files ({names}) VALUES ({', '.join('?' * len(cols))})",
                                      tuple(cols.values()))
                else:
                    self.update(old["id"], **cols)
                self.stats["found"] += 1
                prog.update(1, st.st_size)
                if n % 200 == 0:
                    self.m.db.commit()
        self.m.db.commit()

    # -- 2. batches ---------------------------------------------------------------------
    def assign_batches(self) -> None:
        rows = self.m.db.execute("SELECT id, date_taken, undated, source FROM files WHERE status='waiting' "
                                 f"AND batch IS NULL AND {PIPE_SOURCES} ORDER BY date_taken, id").fetchall()
        if not rows:
            return
        groups: dict[tuple[str, str | None], list] = defaultdict(list)
        for r in rows:
            month = r["date_taken"][:7].replace(":", "-") if r["date_taken"] else None
            groups[(PP_PREFIX if r["source"] == PP_SOURCE else "", month)].append(r["id"])
        size = self.p2.batch_size
        made = 0
        for (prefix, month), idlist in sorted(groups.items(),
                                              key=lambda kv: (kv[0][0] != PP_PREFIX, kv[0][1] is None, kv[0][1] or "")):
            chunks = [idlist[i:i + size] for i in range(0, len(idlist), size)]
            for chunk in chunks:
                name = self._next_batch_name(month, len(chunks), prefix)
                self.m.db.execute("INSERT INTO batches (name, month, status, files, created_at, updated_at) "
                                  "VALUES (?, ?, 'planned', ?, ?, ?)", (name, month, len(chunk), self.m.now(),
                                                                       self.m.now()))
                self.m.db.executemany("UPDATE files SET batch=? WHERE id=?", [(name, i) for i in chunk])
                made += 1
        self.m.db.commit()
        say(f"New batches: {made:,} ({len(rows):,} photos)")

    def _next_batch_name(self, month: str | None, parts: int, prefix: str = "") -> str:
        mine = "name LIKE 'pp-%'" if prefix == PP_PREFIX else "name NOT LIKE 'pp-%'"
        if month is None:
            n = self.m.db.execute(f"SELECT COUNT(*) FROM batches WHERE month IS NULL AND {mine}").fetchone()[0]
            return f"{prefix}undated-{n + 1:03d}"
        existing = [r[0] for r in self.m.db.execute(f"SELECT name FROM batches WHERE month=? AND {mine}", (month,))]
        if not existing and parts == 1:
            return f"{prefix}{month}"
        return f"{prefix}{month}-{len(existing) + 1}"

    def pick(self, name: str | None) -> str | None:
        if name:
            r = self.m.db.execute("SELECT status FROM batches WHERE name=?", (name,)).fetchone()
            if r is None:
                raise Phase2Error(f"No batch named '{name}'")
            if r[0] == "processed":
                raise Phase2Error(f"Batch '{name}' is already processed")
            return name
        r = self.m.db.execute("SELECT name FROM batches WHERE status='processing' ORDER BY name LIMIT 1").fetchone()
        if r:
            return r[0]
        r = self.m.db.execute("SELECT name FROM batches WHERE status='planned' "
                              "ORDER BY name NOT LIKE 'pp-%', month IS NULL, name LIMIT 1").fetchone()
        return r[0] if r else None

    # -- 3. stage 1: into processing/<batch> ----------------------------------------------
    def travelling(self, photo: Path, takeout_json: str | None, clips: bool = False) -> list[Path]:
        out = []
        if clips:  # Live Photo clips from the PhotoPrism export
            stem = photo.stem.lower()
            out += sorted(o for o in photo.parent.iterdir()
                          if o != photo and o.stem.lower() == stem and extension(o.name) in VIDEO_EXT)
        if takeout_json and Path(takeout_json).is_file():
            out.append(Path(takeout_json))
        for cand in (photo.with_name(photo.name + ".xmp"), photo.with_suffix(".xmp"), photo.with_suffix(".XMP"),
                     photo.with_suffix(".aae"), photo.with_suffix(".AAE")):
            if cand.is_file() and cand not in out and cand != photo:
                out.append(cand)
        return out

    def stage1(self, batch: str) -> None:
        rows = self.m.db.execute("SELECT * FROM files WHERE batch=? AND status='waiting'", (batch,)).fetchall()
        self.m.db.execute("UPDATE batches SET status='processing', updated_at=? WHERE name=?", (self.m.now(), batch))
        self.m.db.commit()
        if not rows:
            return
        with Progress(f"Stage 1 {batch}", total=len(rows), total_bytes=sum(r["size"] or 0 for r in rows)) as prog:
            for r in rows:
                src = Path(r["current_path"])
                prog.set_extra(r["rel_path"])
                if not src.is_file():
                    self.update(r["id"], status="missing")
                    prog.update()
                    continue
                dest_dir = self.processing / batch / r["category"] / Path(r["rel_path"]).parent
                dest_dir.mkdir(parents=True, exist_ok=True)
                try:
                    tj_new = None
                    for side in self.travelling(src, r["takeout_json"], clips=r["source"] == PP_SOURCE):
                        sdest = free_name(dest_dir / side.name)
                        transfer(str(side), sdest, None, self.tc.verify)
                        if r["takeout_json"] and Path(r["takeout_json"]) == side:
                            tj_new = to_db(str(sdest))
                    dest = free_name(dest_dir / src.name)
                    transfer(str(src), dest, None, self.tc.verify)
                except (MoveError, OSError) as exc:
                    self.update(r["id"], status="error", stage="stage1")
                    self.m.event(self.run_id, r["id"], STAGE, "move-failed", str(exc))
                    self.stats["errors"] += 1
                    prog.update()
                    continue
                self.add_copy(r["id"], str(src), "original")
                self.update(r["id"], current_path=to_db(str(dest)), status="processing", stage="moved",
                            takeout_json=tj_new or r["takeout_json"])
                self.m.event(self.run_id, r["id"], STAGE, "stage1", f"{src} -> {dest}")
                self.stats["stage1-moved"] += 1
                prog.update(1, r["size"] or 0)
        self.m.db.commit()

    # -- excluding ------------------------------------------------------------------------
    def exclude(self, r, reason: str, detail: str, keeper_id: str | None = None, dest_dir: Path | None = None,
                similarity: float | None = None) -> None:
        src = Path(r["current_path"])
        pid = r["pipeline_id"] or ids.new_id()
        dest_dir = dest_dir or self.excluded / reason
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = free_name(dest_dir / excluded_name(pid, src.name))
        transfer(str(src), dest, None, self.tc.verify)
        side = meta.sidecar_for(src)  # a RAW's .xmp sidecar goes with it
        if side.is_file():
            transfer(str(side), meta.sidecar_for(dest), None, self.tc.verify)
        self.update(r["id"], status="excluded", excluded_reason=f"{reason}: {detail}", current_path=to_db(str(dest)),
                    keeper_pipeline_id=keeper_id, pipeline_id=pid)
        self.m.event(self.run_id, r["id"], STAGE, f"excluded-{reason}", detail)
        self.stats[f"excluded:{reason}"] += 1
        new = not self.excluded_csv.exists() or self.excluded_csv.stat().st_size == 0
        self.excluded_csv.parent.mkdir(parents=True, exist_ok=True)
        with open(self.excluded_csv, "a", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=EXCLUDED_COLUMNS)
            if new:
                w.writeheader()
            w.writerow({"pipeline_id": pid, "original_path": self.original_path(r["id"]) or r["current_path"],
                        "excluded_path": str(dest), "reason": f"{reason} ({detail})",
                        "keeper_pipeline_id": keeper_id or "",
                        "similarity": f"{similarity:.1f}" if similarity is not None else "", "width": r["width"] or "",
                        "height": r["height"] or "", "size": r["size"] or "", "timestamp": self.m.now()})

    # -- 4. stage 2a: ID check + fingerprint ------------------------------------------------
    def stage2a(self, batch: str) -> None:
        rows = self.m.db.execute("SELECT * FROM files WHERE batch=? AND status='processing' AND stage='moved'",
                                 (batch,)).fetchall()
        if not rows:
            return
        with Progress(f"Stage 2 ID + fingerprint {batch}", total=len(rows),
                      total_bytes=sum(r["size"] or 0 for r in rows)) as prog:
            for r in rows:
                prog.set_extra(os.path.basename(r["current_path"]))
                try:
                    self._fingerprint(r)
                except (MoveError, OSError) as exc:
                    self.update(r["id"], status="error")
                    self.m.event(self.run_id, r["id"], STAGE, "stage2-error", str(exc))
                    self.stats["errors"] += 1
                prog.update(1, r["size"] or 0)
                self.m.db.commit()

    def _fingerprint(self, r) -> None:
        path = Path(r["current_path"])
        md = meta.read_meta(self.tools.r, path)
        sha = meta.sha256_file(path)
        phash, err = meta.pixel_hash(path)
        if err:  # full decode check failed
            self.update(r["id"], sha256=sha)
            self.exclude(self.row(r["id"]), "10-corrupt", f"doesn't decode: {err}")
            return
        found = ids.id_from_name(path.name)
        id_source = "name" if found else None
        if not found and ids.is_id(md.get("identifier")):
            found, id_source = md["identifier"], "metadata"
        pid = found
        if found:
            other = self.m.db.execute("SELECT id, sha256, sha256_written, status FROM files WHERE pipeline_id=? "
                                      "AND id != ?", (found, r["id"])).fetchone()
            if other is not None:  # re-entry: this ID already belongs to a photo
                pid = ids.new_id()
                self.update(r["id"], pipeline_id=pid, id_source="new", sha256=sha, pixel_hash=phash)
                if sha in (other["sha256"], other["sha256_written"]):
                    self.exclude(self.row(r["id"]), "01-exact-dup", "re-entry", keeper_id=found)
                    self.add_copy(other["id"], self.original_path(r["id"]) or str(path), "duplicate", r["id"])
                    return
                self.update(r["id"], status="held", keeper_pipeline_id=found, stage="fingerprinted")
                self.flag(r["id"], "reentry-changed", f"carries the ID of {found} but the file has changed - held "
                                                      "for the similar-duplicates check (stage 6)")
                return
        else:
            pid, id_source = ids.new_id(), "new"
        # wrong extension: corrected now (a PNG called .jpg becomes .png)
        fixed = meta.true_extension(path)
        if fixed:
            new = free_name(path.with_name(f"{path.stem}.{fixed}"))
            os.rename(path, new)
            self.m.event(self.run_id, r["id"], STAGE, "extension-corrected", f"{path.name} -> {new.name}")
            self.stats["extension-corrected"] += 1
            path = new
        cols = dict(pipeline_id=pid, id_source=id_source, sha256=sha, pixel_hash=phash, stage="fingerprinted",
                    current_path=to_db(str(path)), ext=extension(path.name))
        width, height = md.get("width"), md.get("height")
        if phash:
            try:
                from PIL import Image

                with Image.open(path) as im:
                    width, height = im.size
            except Exception:  # noqa: BLE001
                pass
        cols.update(width=width, height=height)
        self.update(r["id"], **cols)
        o = md.get("orientation")
        if o is not None and o not in range(1, 9):
            self.flag(r["id"], "orientation", f"orientation tag {o!r} isn't a valid value (1-8); whether the photo "
                                              "looks the right way up is checked with A-Eye (stage 9)")
        try:
            long_edge = max(int(width or 0), int(height or 0))
        except (TypeError, ValueError):
            long_edge = 0
        if long_edge and long_edge < self.p2.low_res_pixels:
            self.flag(r["id"], "low-res", f"{width}x{height} (long edge under {self.p2.low_res_pixels}px); whether a "
                                          "bigger copy exists is checked by the similar-duplicates stage (6)")

    # -- 5. stage 4: exact duplicates -------------------------------------------------------
    def score(self, r, md: dict) -> tuple:
        try:
            pixels = int(r["width"] or 0) * int(r["height"] or 0)
        except (TypeError, ValueError):
            pixels = 0
        return (pixels, FORMAT_RANK.get((r["ext"] or "").lower(), 1), md.get("tag_count", 0), r["size"] or 0,
                1 if md.get("regions") else 0, -r["id"])

    def stage4(self, batch: str) -> None:
        rows = self.m.db.execute("SELECT * FROM files WHERE batch=? AND status='processing' AND stage='fingerprinted'",
                                 (batch,)).fetchall()
        if not rows:
            return
        with Progress(f"Stage 4 exact duplicates {batch}", total=len(rows)) as prog:
            by_sha = defaultdict(list)
            for r in rows:
                by_sha[r["sha256"]].append(r)
            for sha, group in by_sha.items():
                earlier = self.earlier_copy(sha, batch)
                if earlier is None and len(group) == 1:
                    prog.update()  # checked: no copy
                    continue
                if earlier is not None:
                    keeper, losers = earlier, group
                else:
                    scored = sorted(group, key=lambda x: self.score(x, meta.read_meta(self.tools.r, x["current_path"])),
                                    reverse=True)
                    keeper, losers = scored[0], scored[1:]
                for lose in losers:
                    self._takeout_to_keeper(keeper, lose)
                    try:
                        self.exclude(self.row(lose["id"]), "01-exact-dup", "byte-identical",
                                     keeper_id=keeper["pipeline_id"])
                        self.add_copy(keeper["id"], self.original_path(lose["id"]) or lose["current_path"],
                                      "duplicate", lose["id"])
                    except (MoveError, OSError) as exc:
                        self.m.event(self.run_id, lose["id"], STAGE, "exclude-failed", str(exc))
                        self.stats["errors"] += 1
                prog.update(len(group))
                self.m.db.commit()
            # pixel-identical, different bytes
            left = self.m.db.execute("SELECT * FROM files WHERE batch=? AND status='processing' AND "
                                     "stage='fingerprinted' AND pixel_hash IS NOT NULL", (batch,)).fetchall()
            by_px = defaultdict(list)
            for r in left:
                by_px[r["pixel_hash"]].append(r)
            for px, group in by_px.items():
                earlier = self.m.db.execute(
                    "SELECT * FROM files WHERE pixel_hash=? AND pipeline_id IS NOT NULL AND (batch IS NULL OR batch != ?) "
                    "AND status NOT IN ('excluded', 'missing', 'waiting', 'error', 'held') ORDER BY id LIMIT 1",
                    (px, batch)).fetchone()
                if earlier is None and len(group) == 1:
                    continue
                mds = {r["id"]: meta.read_meta(self.tools.r, r["current_path"]) for r in group}
                if earlier is not None:
                    keeper, losers = earlier, group
                    mds[earlier["id"]] = meta.read_meta(self.tools.r, earlier["current_path"]) \
                        if earlier["current_path"] and Path(earlier["current_path"]).is_file() else {}
                else:
                    scored = sorted(group, key=lambda x: self.score(x, mds[x["id"]]), reverse=True)
                    keeper, losers = scored[0], scored[1:]
                self._merge_into(keeper, mds[keeper["id"]], [(lo, mds[lo["id"]]) for lo in losers])
                for lose in losers:
                    self._takeout_to_keeper(keeper, lose)
                    try:
                        self.exclude(self.row(lose["id"]), "02-pixel-dup", "same pixels, different metadata",
                                     keeper_id=keeper["pipeline_id"])
                        self.add_copy(keeper["id"], self.original_path(lose["id"]) or lose["current_path"],
                                      "duplicate", lose["id"])
                    except (MoveError, OSError) as exc:
                        self.m.event(self.run_id, lose["id"], STAGE, "exclude-failed", str(exc))
                        self.stats["errors"] += 1
                self.m.db.commit()  # (photos were counted once already, in the byte-identical pass)
            self.m.db.execute("UPDATE files SET stage='deduped' WHERE batch=? AND status='processing' AND "
                              "stage='fingerprinted'", (batch,))
            self.m.db.commit()

    def earlier_copy(self, sha: str, batch: str):
        """The first earlier kept photo with these bytes (as found, or as written). Two lookups, each on its own
        index: one query with sha256=? OR sha256_written=? made SQLite scan the whole table for every photo."""
        best = None
        for col in ("sha256", "sha256_written"):
            r = self.m.db.execute(
                f"SELECT * FROM files WHERE {col}=? AND pipeline_id IS NOT NULL AND (batch IS NULL OR batch != ?) "
                "AND status NOT IN ('excluded', 'missing', 'waiting', 'error', 'held') ORDER BY id LIMIT 1",
                (sha, batch)).fetchone()
            if r is not None and (best is None or r["id"] < best["id"]):
                best = r
        return best

    def _takeout_to_keeper(self, keeper, lose) -> None:
        if lose["takeout"] and not self.row(keeper["id"])["takeout"]:
            self.update(keeper["id"], takeout=lose["takeout"], takeout_json=lose["takeout_json"])

    def _merge_into(self, keeper, kmd: dict, losers: list) -> None:
        """Merge the losers' metadata into the keeper: what doesn't conflict is written now."""
        k = self.row(keeper["id"])
        tags: dict = {}
        captions = list(kmd.get("captions") or [])
        keywords = list(kmd.get("keywords") or [])
        rating = kmd.get("rating")
        regions = kmd.get("regions")
        new_regions = None
        date_cands = [{"key": "exif-kept", "source": "kept copy (EXIF)", "date": kmd["date"], "offset": kmd.get("offset"),
                       "file_id": k["id"]}] if kmd.get("date") else []
        gps_cands = [{"key": "gps-kept", "source": "kept copy", "lat": kmd["gps"][0], "lon": kmd["gps"][1],
                      "file_id": k["id"]}] if kmd.get("gps") else []
        for n, (lo, md) in enumerate(losers, 1):
            added = {"keywords": [], "captions": [], "faces": [], "rating_before": None}
            for c in md.get("captions") or []:
                if c not in captions:
                    captions.append(c)
                    added["captions"].append(c)
            for kw in md.get("keywords") or []:
                if kw not in keywords:
                    keywords.append(kw)
                    added["keywords"].append(kw)
            if md.get("rating") is not None and (rating is None or md["rating"] > rating):
                added["rating_before"] = {"value": rating}
                rating = md["rating"]
            before = new_regions or regions
            merged = meta.merge_regions(before, md.get("regions"))
            if merged:
                old_keys = {(r.get("Name"), json.dumps(r.get("Area"), sort_keys=True))
                            for r in ((before or {}).get("RegionList") or [])}
                added["faces"] = [r for r in merged["RegionList"]
                                  if (r.get("Name"), json.dumps(r.get("Area"), sort_keys=True)) not in old_keys]
                new_regions = merged
            self.m.db.execute("INSERT INTO merges (keeper_id, loser_id, added, created_at) VALUES (?, ?, ?, ?)",
                              (k["id"], lo["id"], json.dumps(added), self.m.now()))
            if md.get("date"):
                c = {"key": f"exif-copy{n}", "source": f"copy {n} (EXIF)", "date": md["date"], "offset": md.get("offset"),
                     "file_id": lo["id"]}
                if not any(cf.dates_agree(c, d) for d in date_cands):
                    date_cands.append(c)
            if md.get("gps"):
                c = {"key": f"gps-copy{n}", "source": f"copy {n}", "lat": md["gps"][0], "lon": md["gps"][1],
                     "file_id": lo["id"]}
                if not any(cf.gps_agree((c["lat"], c["lon"]), (d["lat"], d["lon"])) for d in gps_cands):
                    gps_cands.append(c)
        raw = meta.is_raw(k["current_path"] or "")
        if captions != list(kmd.get("captions") or []):
            tags["XMP-dc:Description"] = " | ".join(captions)
        if keywords != list(kmd.get("keywords") or []):
            tags["XMP-dc:Subject"] = keywords
        if rating is not None and rating != kmd.get("rating"):
            tags["XMP:Rating"] = rating
        if len(date_cands) == 1 and not kmd.get("date"):
            c = date_cands[0]
            tags.update(meta.date_tags(c["date"], c.get("offset"), raw))
            self.update(k["id"], date_taken=c["date"], date_source="duplicate", undated=0)
        if len(gps_cands) == 1 and not kmd.get("gps"):
            c = gps_cands[0]
            tags.update(meta.gps_tags(c["lat"], c["lon"], raw))
            self.update(k["id"], gps_lat=c["lat"], gps_lon=c["lon"])
        if (tags or new_regions) and k["current_path"] and Path(k["current_path"]).is_file():
            ok, msg = meta.safe_write(self.tools, Path(k["current_path"]), tags, regions_json=new_regions)
            if ok:
                self.update(k["id"], sha256_written=meta.sha256_file(k["current_path"]))
            self.m.event(self.run_id, k["id"], STAGE, "merged" if ok else "merge-failed",
                         json.dumps({"tags": sorted(tags), "faces": bool(new_regions), "result": msg}))
            self.stats["merged" if ok else "merge-failed"] += 1
        # one merge card per photo (#132): a later copy goes onto the photo's waiting card
        self.merge_conflicts = []
        if len(date_cands) > 1:
            self.merge_conflicts.append(cf.add_merge(self.m, k["id"], "date", date_cands))
            self.stats["conflicts:date"] += 1
        if len(gps_cands) > 1:
            self.merge_conflicts.append(cf.add_merge(
                self.m, k["id"], "gps", gps_cands,
                lambda cs: cf.gps_conflict(self.m.db, cs, k["camera_model"], k["date_taken"],
                                           {c["file_id"] for c in cs})))
            self.stats["conflicts:gps"] += 1
        if len(date_cands) > 1 or len(gps_cands) > 1:
            if k["status"] == "processed":  # an earlier keeper, already through stage 2
                self.update(k["id"], status="pending-conflict")

    # -- 6. stage 2b: write the ID ------------------------------------------------------------
    def stage2b(self, batch: str) -> None:
        rows = self.m.db.execute("SELECT * FROM files WHERE batch=? AND status='processing' AND stage='deduped'",
                                 (batch,)).fetchall()
        if not rows:
            return
        with Progress(f"Stage 2 write ID {batch}", total=len(rows), total_bytes=sum(r["size"] or 0 for r in rows)) as prog:
            for r in rows:
                prog.set_extra(os.path.basename(r["current_path"]))
                try:
                    self._write_id(r)
                except (MoveError, OSError) as exc:
                    self.update(r["id"], status="error")
                    self.m.event(self.run_id, r["id"], STAGE, "write-error", str(exc))
                    self.stats["errors"] += 1
                prog.update(1, r["size"] or 0)
                self.m.db.commit()

    def _has_conflict(self, file_id: int, field: str) -> bool:
        return self.m.db.execute("SELECT 1 FROM conflicts WHERE file_id=? AND field=?", (file_id, field)).fetchone() \
            is not None

    def in_sidecar(self, file_id: int, path) -> bool:
        """The ID lives in <name>.xmp beside the file: always for RAW, and for photos set to use a sidecar."""
        return meta.is_raw(path) or self.m.db.execute(
            "SELECT 1 FROM flags WHERE file_id=? AND flag='id-in-sidecar'", (file_id,)).fetchone() is not None

    def _write_id(self, r, sidecar: bool = False) -> tuple[bool, str]:
        path = Path(r["current_path"])
        pid = r["pipeline_id"]
        sidecar = sidecar or self.in_sidecar(r["id"], path)
        raw = meta.is_raw(path) or sidecar
        md = meta.read_meta(self.tools.r, path)
        tags: dict = {"XMP-dc:Identifier": pid}
        first_name = self.first_name(r)
        if first_name and first_name != f"{pid}{path.suffix}":
            tags["XMP-xmpMM:PreservedFileName"] = first_name
        take = json.loads(r["takeout"]) if r["takeout"] else None
        updates: dict = {}
        if take:
            tdate = take.get("date")
            if tdate:
                tcand = {"key": "takeout", "source": "Google Takeout .json (UTC)", "date": tdate, "offset": "+00:00",
                         "file_id": r["id"]}
                if not md.get("date"):
                    tags.update(meta.date_tags(tdate, "+00:00", raw))
                    updates.update(date_taken=tdate, date_source="takeout", undated=0)
                else:
                    fcand = {"key": "exif", "source": "the photo (EXIF)", "date": md["date"], "offset": md.get("offset"),
                             "file_id": r["id"]}
                    if not cf.dates_agree(fcand, tcand) and not self._has_conflict(r["id"], "date"):
                        sig, rec = cf.date_conflict([fcand, tcand])
                        cf.add(self.m, r["id"], "date", sig, [fcand, tcand], rec)
                        self.stats["conflicts:date"] += 1
            tgps = take.get("gps")
            if tgps:
                if not md.get("gps"):
                    tags.update(meta.gps_tags(tgps[0], tgps[1], raw))
                    updates.update(gps_lat=tgps[0], gps_lon=tgps[1])
                elif not cf.gps_agree(tuple(md["gps"]), tuple(tgps)) and not self._has_conflict(r["id"], "gps"):
                    cands = [{"key": "gps-photo", "source": "the photo", "lat": md["gps"][0], "lon": md["gps"][1],
                              "file_id": r["id"]},
                             {"key": "takeout", "source": "Google Takeout .json", "lat": tgps[0], "lon": tgps[1],
                              "file_id": r["id"]}]
                    sig, rec = cf.gps_conflict(self.m.db, cands, r["camera_model"], md.get("date") or r["date_taken"],
                                               {r["id"]})
                    cf.add(self.m, r["id"], "gps", sig, cands, rec)
                    self.stats["conflicts:gps"] += 1
        ok, msg = meta.safe_write(self.tools, path, tags, ident=pid, sidecar=sidecar)
        if not ok:
            self.update(r["id"], status="error", **updates)
            self.m.event(self.run_id, r["id"], STAGE, "write-failed", msg)
            self.stats["write-failed"] += 1
            cf.add_write(self.m, r["id"], str(path), extension(path.name), msg)  # on the Conflicts tab
            return False, msg
        if sidecar and not meta.is_raw(path):
            self.flag(r["id"], "id-in-sidecar", meta.sidecar_for(path).name)
        self.stats["ids-written"] += 1
        # the file name template (default {id}); a RAW's sidecar and a Live Photo clip are renamed with it
        wanted = self.new_name(r, pid, path, md, first_name, updates)
        if path.name != wanted:
            new = free_name(path.with_name(wanted))
            os.rename(path, new)
            if raw and meta.sidecar_for(path).is_file():
                os.rename(meta.sidecar_for(path), meta.sidecar_for(new))
            if r["source"] == PP_SOURCE:  # a Live Photo clip keeps its photo's name
                for clip in self.travelling(path, None, clips=True):
                    if extension(clip.name) in VIDEO_EXT:
                        os.rename(clip, clip.with_name(Path(new.name).stem + clip.suffix))
            path = new
        pending = self.m.db.execute("SELECT COUNT(*) FROM conflicts WHERE file_id=? AND status='pending' AND "
                                    "field != 'write'", (r["id"],)).fetchone()[0]
        self.update(r["id"], current_path=to_db(str(path)), stage="written", sha256_written=meta.sha256_file(path),
                    status="pending-conflict" if pending else "processed", **updates)
        self.m.event(self.run_id, r["id"], STAGE, "id-written", msg)
        return True, msg

    # -- write failures (Conflicts tab) ---------------------------------------------------------
    def split_merge(self, keeper_id: int, loser_id: int) -> str:
        """'Not the same photo' (#116): the merged copy comes back from 08-size-dup as a photo of its own, what it
        added to the keeper is taken off again (merges made from 0.9.8 on, which are recorded), and the pair is
        never matched again. Returns what was done."""
        k, lo = self.row(keeper_id), self.row(loser_id)
        if k is None or lo is None:
            raise ValueError("photo not in the manifest")
        notes = []
        if lo["status"] == "excluded" and (lo["excluded_reason"] or "").startswith("08-size-dup"):
            src = Path(lo["current_path"])
            dest_dir = self.processing / (lo["batch"] or "returned") / (lo["category"] or "images") / \
                Path(lo["rel_path"] or "x").parent
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest = free_name(dest_dir / f"{lo['pipeline_id']}{src.suffix}")
            transfer(str(src), dest, None, self.tc.verify)
            side = meta.sidecar_for(src)
            if side.is_file():
                transfer(str(side), meta.sidecar_for(dest), None, self.tc.verify)
            self.update(lo["id"], status="processed", excluded_reason=None, keeper_pipeline_id=None,
                        current_path=to_db(str(dest)))
            self.m.db.execute("DELETE FROM copies WHERE file_id=? AND dup_file_id=?", (k["id"], lo["id"]))
            self._drop_excluded_csv(lo["pipeline_id"], str(src))
            self.m.event(self.run_id, lo["id"], STAGE, "returned", f"not the same photo as {k['pipeline_id']}")
            notes.append(f"{lo['pipeline_id']} back as a photo of its own")
        rows = self.m.db.execute("SELECT id, added FROM merges WHERE keeper_id=? AND loser_id=?",
                                 (k["id"], lo["id"])).fetchall()
        if rows and k["current_path"] and Path(k["current_path"]).is_file():
            kmd = meta.read_meta(self.tools.r, k["current_path"])
            keywords, captions = list(kmd.get("keywords") or []), list(kmd.get("captions") or [])
            regions, rating = kmd.get("regions"), kmd.get("rating")
            tags: dict = {}
            new_regions = None
            for row in rows:
                added = json.loads(row["added"] or "{}")
                keywords = [x for x in keywords if x not in added.get("keywords", [])]
                captions = [x for x in captions if x not in added.get("captions", [])]
                gone = {(f.get("Name"), json.dumps(f.get("Area"), sort_keys=True)) for f in added.get("faces", [])}
                if gone and regions and regions.get("RegionList"):
                    regions = dict(regions, RegionList=[f for f in regions["RegionList"]
                                                        if (f.get("Name"), json.dumps(f.get("Area"), sort_keys=True))
                                                        not in gone])
                    new_regions = regions
                if added.get("rating_before") is not None:
                    rating = added["rating_before"].get("value")
            if keywords != list(kmd.get("keywords") or []):
                tags["XMP-dc:Subject"] = keywords
            if captions != list(kmd.get("captions") or []):
                tags["XMP-dc:Description"] = " | ".join(captions)
            if rating != kmd.get("rating"):
                tags["XMP:Rating"] = rating if rating is not None else ""
            if tags or new_regions:
                ok, msg = meta.safe_write(self.tools, Path(k["current_path"]), tags, regions_json=new_regions)
                if ok:
                    self.update(k["id"], sha256_written=meta.sha256_file(k["current_path"]))
                    notes.append(f"what it had added was taken off {k['pipeline_id']}")
                else:
                    notes.append(f"couldn't take its metadata off {k['pipeline_id']}: {msg[:120]}")
            self.m.db.execute("DELETE FROM merges WHERE keeper_id=? AND loser_id=?", (k["id"], lo["id"]))
        elif not rows:
            notes.append(f"merged before 0.9.8 (not recorded): metadata it added to {k['pipeline_id']} left there")
        a, b = sorted((k["id"], lo["id"]))
        self.m.db.execute("INSERT OR IGNORE INTO not_same (a_id, b_id, created_at) VALUES (?, ?, ?)", (a, b, self.m.now()))
        self.m.event(self.run_id, k["id"], STAGE, "not-same", f"{lo['pipeline_id']}: " + "; ".join(notes))
        return "; ".join(notes)

    def _drop_excluded_csv(self, pid: str, path: str) -> None:
        if not self.excluded_csv.is_file():
            return
        with open(self.excluded_csv, newline="", encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh))
        keep = [r for r in rows if not (r.get("pipeline_id") == pid and r.get("excluded_path") == path)]
        if len(keep) == len(rows):
            return
        tmp = self.excluded_csv.with_name(self.excluded_csv.name + ".tmp")
        with open(tmp, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=EXCLUDED_COLUMNS, extrasaction="ignore")
            w.writeheader()
            w.writerows(keep)
        os.replace(tmp, self.excluded_csv)

    def not_same_conflict(self, conflict_id: int) -> dict:
        """The Conflicts tab's 'Not the same photo - keep both': every copy in the conflict that was merged into this
        photo as a similar duplicate comes back; the photo's conflicts about those copies close."""
        c = self.m.db.execute("SELECT * FROM conflicts WHERE id=?", (conflict_id,)).fetchone()
        if c is None or c["status"] != "pending":
            raise ValueError("That conflict isn't waiting any more")
        others = {x.get("file_id") for x in json.loads(c["candidates"])} - {c["file_id"], None}
        others = [o for o in others if (self.row(o) or {"excluded_reason": ""})["excluded_reason"]
                  and (self.row(o)["excluded_reason"] or "").startswith("08-size-dup")]
        if not others:
            raise ValueError("no copy in this conflict was merged as a similar photo")
        msgs = [self.split_merge(c["file_id"], o) for o in others]
        for cc in self.m.db.execute("SELECT * FROM conflicts WHERE file_id=? AND status='pending'", (c["file_id"],)):
            ids_ = {x.get("file_id") for x in json.loads(cc["candidates"])}
            if ids_ & set(others):
                self.m.db.execute("UPDATE conflicts SET status='resolved', chosen=?, resolved_at=? WHERE id=?",
                                  (json.dumps({"key": "notsame"}), self.m.now(), cc["id"]))
        f = self.row(c["file_id"])
        left = self.m.db.execute("SELECT COUNT(*) FROM conflicts WHERE file_id=? AND status='pending'",
                                 (f["id"],)).fetchone()[0]
        if left == 0 and f["status"] == "pending-conflict":
            self.update(f["id"], status="processed")
        self.m.db.commit()
        return {"resolved": 1, "failed": [], "message": "; ".join(msgs)}

    def tidy_excluded_names(self, dry_run: bool = False) -> dict:
        """Rename excluded files named <ID>_<ID>.<ext> (before 0.9.7) to <ID>.<ext> (#110): the file, its .xmp
        sidecar, the manifest and excluded.csv. In place, in the same folder."""
        rows = [r for r in self.m.db.execute("SELECT id, pipeline_id, current_path FROM files WHERE status='excluded' "
                                             "AND current_path IS NOT NULL").fetchall()
                if double_id_name(r["pipeline_id"] or "", Path(r["current_path"]).name)]
        say(f"Excluded files with the ID twice in the name: {len(rows):,}" + (" (dry run - nothing renamed)"
                                                                               if dry_run else ""))
        out_dir = self.cfg.reports_dir / "phase2"
        out_dir.mkdir(parents=True, exist_ok=True)
        report = out_dir / f"tidy-excluded-names{'-dry' if dry_run else ''}-{datetime.now(self.cfg.tz):%Y%m%d-%H%M%S}.csv"
        renamed: dict[str, str] = {}
        missing = 0
        with open(report, "w", newline="", encoding="utf-8") as fh, \
                Progress("Tidy excluded names", total=len(rows)) as prog:
            w = csv.writer(fh)
            w.writerow(["pipeline_id", "from", "to", "result"])
            for r in rows:
                src = Path(r["current_path"])
                prog.update(extra=src.name)
                if not src.is_file():
                    w.writerow([r["pipeline_id"], src, "", "missing - left alone"])
                    missing += 1
                    continue
                dest = free_name(src.with_name(double_id_name(r["pipeline_id"], src.name)))
                if dry_run:
                    w.writerow([r["pipeline_id"], src, dest, "would rename"])
                    continue
                os.rename(src, dest)
                side = meta.sidecar_for(src)
                if side.is_file():
                    os.rename(side, meta.sidecar_for(dest))
                self.update(r["id"], current_path=to_db(str(dest)))
                self.m.event(None, r["id"], STAGE, "excluded-renamed", f"{src.name} -> {dest.name}")
                self.m.db.commit()
                renamed[str(src)] = str(dest)
                w.writerow([r["pipeline_id"], src, dest, "renamed"])
        if renamed and self.excluded_csv.is_file():
            with open(self.excluded_csv, newline="", encoding="utf-8") as fh:
                old = list(csv.DictReader(fh))
            for row in old:
                row["excluded_path"] = renamed.get(row.get("excluded_path") or "", row.get("excluded_path"))
            tmp = self.excluded_csv.with_name(self.excluded_csv.name + ".tmp")
            with open(tmp, "w", newline="", encoding="utf-8") as fh:
                w = csv.DictWriter(fh, fieldnames=EXCLUDED_COLUMNS, extrasaction="ignore")
                w.writeheader()
                w.writerows(old)
            os.replace(tmp, self.excluded_csv)
        say(f"{'Would rename' if dry_run else 'Renamed'}: {len(rows) - missing:,}; missing on disk: {missing:,}")
        say(f"Report: {report}")
        return {"found": len(rows), "renamed": len(renamed), "missing": missing, "report": str(report)}

    def resolve_write(self, conflict_id: int, choice: str, apply_similar: bool = False) -> dict:
        """Act on a 'write' conflict: exclude, corrupt, png, sidecar or retry (and the similar ones too)."""
        first = self.m.db.execute("SELECT * FROM conflicts WHERE id=?", (conflict_id,)).fetchone()
        if first is None:
            raise ValueError(f"No conflict {conflict_id}")
        if first["field"] != "write":
            raise ValueError("That isn't a write failure")
        if first["status"] != "pending":
            raise ValueError("That conflict has already been resolved")
        if choice not in ("exclude", "corrupt", "png", "sidecar", "retry"):
            raise ValueError(f"'{choice}' isn't one of the options")
        todo = [first]
        if apply_similar:
            todo += self.m.db.execute("SELECT * FROM conflicts WHERE status='pending' AND signature=? AND id != ? "
                                      "ORDER BY id", (first["signature"], first["id"])).fetchall()
        resolved, failed, skipped = 0, [], 0
        for c in todo:
            opts = {o["key"]: o for o in json.loads(c["candidates"])}
            if choice not in opts:  # e.g. PNG for an animated GIF
                skipped += 1
                continue
            r = self.row(c["file_id"])
            try:
                ok, msg = self._do_write_choice(r, choice)
            except (MoveError, OSError, ValueError) as exc:
                ok, msg = False, f"{type(exc).__name__}: {exc}"
            if not ok:
                failed.append({"id": c["id"], "path": r["current_path"], "why": msg})
                self.m.db.commit()
                continue
            self.m.db.execute("UPDATE conflicts SET status='resolved', chosen=?, resolved_at=? WHERE id=?",
                              (json.dumps({"key": choice, "source": opts[choice]["source"], "note": msg}),
                               self.m.now(), c["id"]))
            self.m.event(None, r["id"], "conflicts", f"resolved-write-{choice}", msg)
            self.m.db.commit()
            resolved += 1
        return {"ok": not failed, "resolved": resolved, "failed": failed, "skipped": skipped}

    def _do_write_choice(self, r, choice: str) -> tuple[bool, str]:
        if r["status"] != "error":
            return False, f"the photo is no longer waiting (status {r['status']})"
        if not r["current_path"] or not Path(r["current_path"]).is_file():
            return False, "the file isn't where the manifest says"
        if choice == "exclude":
            self.exclude(r, cf.WRITE_EXCLUDED, "ID couldn't be written")
            return True, f"moved to excluded/{cf.WRITE_EXCLUDED}"
        if choice == "corrupt":
            self.exclude(r, "10-corrupt", "ID couldn't be written")
            return True, "moved to excluded/10-corrupt"
        if choice == "retry":
            return self._write_id(r)
        if choice == "sidecar":
            return self._write_id(r, sidecar=True)
        return self._to_png(r)

    def _to_png(self, r) -> tuple[bool, str]:
        """Lossless PNG copy that carries on with the photo's ID; the original goes to the excluded folder."""
        from PIL import Image

        src = Path(r["current_path"])
        dest = free_name(src.with_suffix(".png"))
        with Image.open(src) as im:
            if (getattr(im, "n_frames", 1) or 1) > 1:
                return False, "it has more than one frame - PNG would keep only the first"
            im.load()
            keep = {k: im.info[k] for k in ("icc_profile", "exif", "dpi") if k in im.info}
            im.save(dest, "PNG", **keep)
            before = im.convert("RGBA").tobytes()
        with Image.open(dest) as back:
            if back.convert("RGBA").tobytes() != before:
                dest.unlink()
                return False, "the PNG's pixels differ from the original - not used"
        pid = r["pipeline_id"]
        # the PNG keeps the photo's ID; the original gets a new one and is excluded pointing at the PNG
        self.update(r["id"], pipeline_id=ids.new_id())
        cols = {k: r[k] for k in r.keys() if k != "id"}
        w, h = Image.open(dest).size
        cols.update(pipeline_id=pid, current_path=to_db(str(dest)), ext="png", kind="image", size=dest.stat().st_size,
                    width=w, height=h, sha256=meta.sha256_file(dest), sha256_written=None, status="processing",
                    stage="deduped", derived_from=r["id"], updated_at=self.m.now(),
                    rel_path=to_db(str(Path(r["rel_path"]).with_suffix(".png"))) + f"#png-{r['id']}")
        have = {c[1] for c in self.m.db.execute("PRAGMA table_info(files)")}
        cols = {k: v for k, v in cols.items() if k in have}
        cur = self.m.db.execute(f"INSERT INTO files ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                                tuple(cols.values()))
        new_id = cur.lastrowid
        self.exclude(self.row(r["id"]), cf.WRITE_EXCLUDED, "converted to PNG", keeper_id=pid)
        self.m.db.execute("UPDATE copies SET file_id=? WHERE file_id=?", (new_id, r["id"]))  # its history moves too
        ok, msg = self._write_id(self.row(new_id))
        return ok, (f"converted to PNG ({dest.name}); " + msg) if ok else msg

    # -- 7. checks ------------------------------------------------------------------------
    def burst_check(self, batch: str) -> None:
        # only photos with a camera model and a real time count: scans and downloads usually have no camera, and
        # a time of exactly 00:00:00 is almost always a guessed date (e.g. from the file name), not a shot time
        rows = [r for r in self.m.db.execute(
            "SELECT id, camera_model, date_taken FROM files WHERE batch=? AND "
            "status IN ('processed', 'pending-conflict') AND date_taken IS NOT NULL "
            "AND COALESCE(TRIM(camera_model), '') != '' ORDER BY camera_model, date_taken, id", (batch,)).fetchall()
            if not str(r["date_taken"])[11:19] == "00:00:00"]
        run: list = []

        def flush():
            if len(run) >= self.p2.burst_min:
                start = run[0]["date_taken"]
                for x in run:
                    self.flag(x["id"], "burst", f"one of {len(run)} photos from {run[0]['camera_model'] or 'one camera'} "
                                                f"starting {start}; the best one is picked by A-Eye's quality score "
                                                "(stage 9) - nothing is removed now")

        prev = None
        for r in rows:
            t = meta.to_utc(r["date_taken"], None)
            if prev is not None and r["camera_model"] == prev[0] and t is not None and prev[1] is not None \
                    and (t - prev[1]).total_seconds() <= self.p2.burst_gap_seconds:
                run.append(r)
            else:
                flush()
                run = [r]
            prev = (r["camera_model"], t)
        flush()
        self.m.db.commit()

    def finish_batch(self, batch: str) -> bool:
        left = self.m.db.execute("SELECT COUNT(*) FROM files WHERE batch=? AND status='processing'",
                                 (batch,)).fetchone()[0]
        if left == 0:
            self.m.db.execute("UPDATE batches SET status='processed', updated_at=? WHERE name=?",
                              (self.m.now(), batch))
            self.m.db.commit()
        return left == 0

    # -- recheck pixel duplicates of multi-frame files (#91) ------------------------------------
    def recheck_pixel_dups(self, dry_run: bool = False) -> dict:
        """Pixel duplicates used to be matched on the first frame only. Re-hash every 02-pixel-dup copy (and its
        keeper) where either is an animated or multi-page file; copies that no longer match go back to where they
        came from, to be found again by the next phase 2 run. Kept multi-frame files get their fingerprint
        refreshed so later matches use every frame."""
        roots = {source: folder for _cat, source, folder in self.roots()}
        multi = MULTI_FRAME_EXT
        rows = self.m.db.execute(
            "SELECT l.*, k.id AS kid, k.current_path AS kpath, k.ext AS kext FROM files l "
            "LEFT JOIN files k ON k.pipeline_id = l.keeper_pipeline_id "
            "WHERE l.status='excluded' AND l.excluded_reason LIKE '02-pixel-dup%'").fetchall()
        rows = [r for r in rows if (r["ext"] or "") in multi or (r["kext"] or "") in multi]
        kept = self.m.db.execute(
            "SELECT id, current_path, pixel_hash FROM files WHERE pixel_hash IS NOT NULL AND "
            "status NOT IN ('excluded', 'missing', 'waiting') AND ext IN (%s)" % ",".join("?" * len(multi)),
            tuple(sorted(multi))).fetchall()
        out_dir = self.cfg.reports_dir / "phase2"
        out_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(self.cfg.tz).strftime("%Y%m%d-%H%M%S")
        csv_path = out_dir / f"recheck-pixel-dups{'-dry-run' if dry_run else ''}-{stamp}.csv"
        stats = defaultdict(int)
        hashes: dict[int, str | None] = {}

        def new_hash(file_id, path):
            if file_id not in hashes:
                hashes[file_id] = meta.pixel_hash(path)[0] if path and Path(path).is_file() else None
            return hashes[file_id]

        say(f"{'Dry run - nothing moves. ' if dry_run else ''}Pixel duplicates to recheck (animated or multi-page): "
            f"{len(rows):,}; kept multi-frame files to refresh: {len(kept):,}")
        with open(csv_path, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["pipeline_id", "result", "excluded_path", "back_to", "keeper_pipeline_id", "keeper_path"])
            with Progress("Recheck pixel duplicates", total=len(rows)) as prog:
                for r in rows:
                    prog.set_extra(os.path.basename(r["current_path"] or ""))
                    lh, kh = new_hash(r["id"], r["current_path"]), new_hash(r["kid"], r["kpath"])
                    if lh is None or kh is None:
                        stats["could-not-read"] += 1
                        w.writerow([r["pipeline_id"], "could not read", r["current_path"], "",
                                    r["keeper_pipeline_id"], r["kpath"]])
                    elif lh == kh:
                        stats["still-duplicate"] += 1
                        if not dry_run:
                            self.update(r["id"], pixel_hash=lh)
                    else:
                        root = roots.get(r["source"])
                        dest = free_name(Path(root) / r["rel_path"]) if root else None
                        stats["moved-back"] += 1
                        w.writerow([r["pipeline_id"], "moved back" if not dry_run else "would move back",
                                    r["current_path"], str(dest or ""), r["keeper_pipeline_id"], r["kpath"]])
                        if not dry_run and dest is not None:
                            self._move_back(r, dest, lh)
                    prog.update()
            with Progress("Refresh fingerprints", total=len(kept)) as prog:
                for r in kept:
                    prog.set_extra(os.path.basename(r["current_path"] or ""))
                    h = new_hash(r["id"], r["current_path"])
                    if h and h != r["pixel_hash"]:
                        stats["fingerprints-refreshed"] += 1
                        if not dry_run:
                            self.update(r["id"], pixel_hash=h)
                    prog.update()
        self.m.db.commit()
        say("Result: " + (", ".join(f"{v:,} {k}" for k, v in sorted(stats.items())) or "nothing to do"))
        if stats["moved-back"] and not dry_run:
            say("The photos moved back are found again by the next phase 2 run (Run batch) and get a new batch. "
                "Metadata merged into the keeper earlier stays there.")
        say(f"Report: {csv_path}")
        return {"status": "finished", "stats": dict(stats), "report": str(csv_path)}

    def _move_back(self, r, dest: Path, new_hash: str) -> None:
        src = Path(r["current_path"])
        dest.parent.mkdir(parents=True, exist_ok=True)
        transfer(str(src), dest, None, self.tc.verify)
        side = meta.sidecar_for(src)
        if side.is_file():
            transfer(str(side), meta.sidecar_for(dest), None, self.tc.verify)
        rel = to_db(str(dest.relative_to(Path({s: f for _c, s, f in self.roots()}[r["source"]]))))
        self.update(r["id"], status="missing", stage=None, batch=None, excluded_reason=None,
                    keeper_pipeline_id=None, current_path=to_db(str(dest)), rel_path=rel, pixel_hash=new_hash)
        self.m.db.execute("DELETE FROM copies WHERE dup_file_id=? AND role='duplicate'", (r["id"],))
        self.m.event(self.run_id, r["id"], STAGE, "moved-back-pixel-dup", "frames differ from the keeper (#91)")

    def report(self, batch: str | None, status: str) -> Path:
        out = self.cfg.reports_dir / "phase2"
        out.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(self.cfg.tz).strftime("%Y%m%d-%H%M%S")
        path = out / f"phase2-{batch or 'none'}-{stamp}.md"
        lines = [f"# Phase 2 run: batch {batch or '(none)'}", "", f"Status: {status}", ""]
        lines += ["| What | Count |", "|---|---:|"] + [f"| {k} | {v:,} |" for k, v in sorted(self.stats.items())]
        if batch:
            lines += ["", "## Files in this batch by status", "", "| Status | Files |", "|---|---:|"]
            for st, n in self.m.db.execute("SELECT status, COUNT(*) FROM files WHERE batch=? GROUP BY status", (batch,)):
                lines.append(f"| {st} | {n:,} |")
            flags = self.m.db.execute("SELECT fl.flag, COUNT(*) FROM flags fl JOIN files f ON f.id=fl.file_id "
                                      "WHERE f.batch=? GROUP BY fl.flag", (batch,)).fetchall()
            if flags:
                lines += ["", "## Flags", "", "| Flag | Files |", "|---|---:|"] + [f"| {a} | {b:,} |" for a, b in flags]
        lines += ["", "Waiting for later stages: the orientation visual check and the best photo of a burst (A-Eye, "
                  "stage 9), whether a low-resolution photo has a bigger copy (stage 6), image-based GPS estimates "
                  "(stage 8)."]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    # -- the run ----------------------------------------------------------------------------
    def run(self, batch: str | None = None, find_only: bool = False, find: bool = True) -> dict:
        if not self.p2.enabled:
            raise Phase2Error("Phase 2 is switched off (phase2.enabled: false). It stays off until the PhotoPrism "
                              "export exists; switch it on in Settings > Phase 2 when you are ready.")
        self.run_id = self.m.start_run("phase2", batch)
        status, chosen = "finished", None
        try:
            seeded = cf.seed_write(self.m)  # write failures from before 0.9.1 go on the Conflicts tab once
            if seeded:
                say(f"Write failures put on the Conflicts tab: {seeded:,}")
            if find:  # running many batches: the folders are walked once, before the first
                self.fetch_album_photos()
                self.find()
            self.assign_batches()
            if not find_only:
                chosen = self.pick(batch)
                if chosen is None:
                    say("No batch waiting.")
                else:
                    say(f"Batch: {chosen}")
                    self.stage1(chosen)
                    self.stage2a(chosen)
                    self.stage4(chosen)
                    self.stage2b(chosen)
                    self.burst_check(chosen)
                    done = self.finish_batch(chosen)
                    say(f"Batch {chosen} {'processed' if done else 'not finished (see errors)'}.")
        except KeyboardInterrupt:
            status = "interrupted"
            say("Stopped. Everything done so far is kept; the next run carries on with the same batch.")
        finally:
            self.m.db.commit()
            path = self.report(chosen, status)
            self.m.finish_run(self.run_id, status, dict(self.stats))
            say(f"Report: {path}")
        return {"status": status, "batch": chosen, "stats": dict(self.stats), "report": str(path)}


def run_phase2(cfg, batch: str | None = None, find_only: bool = False, find: bool = True) -> dict:
    p = Phase2(cfg)
    try:
        return p.run(batch, find_only, find)
    finally:
        p.close()


def resolve_write(cfg, conflict_id: int, choice: str, apply_similar: bool = False) -> dict:
    p = Phase2(cfg)
    try:
        return p.resolve_write(conflict_id, choice, apply_similar)
    finally:
        p.close()


def tidy_excluded_names(cfg, dry_run: bool = False) -> dict:
    p = Phase2(cfg)
    try:
        return p.tidy_excluded_names(dry_run)
    finally:
        p.close()


def recheck_pixel_dups(cfg, dry_run: bool = False) -> dict:
    p = Phase2(cfg)
    try:
        return p.recheck_pixel_dups(dry_run)
    finally:
        p.close()


def run_batches(cfg, count: int | None) -> dict:
    """Run batches one after another: `count` of them, or all waiting (None). Stops when none is left,
    when a batch doesn't finish (it would be picked again), or on Stop."""
    totals: dict[str, int] = {}
    done: list[str] = []

    def waiting() -> int:
        m = Manifest(cfg.manifest, cfg.tz)
        try:
            return m.db.execute("SELECT COUNT(*) FROM batches WHERE status IN ('planned', 'processing')").fetchone()[0]
        finally:
            m.close()

    status, last = "finished", None
    n = 0
    from imagepipe.jobeta import JobETA

    em = Manifest(cfg.manifest, cfg.tz)
    planned = em.db.execute("SELECT name, files FROM batches WHERE status IN ('planned', 'processing') ORDER BY "
                            "status != 'processing', name NOT LIKE 'pp-%', month IS NULL, name").fetchall()
    planned = [(r[0], r[1] or 0) for r in (planned if count is None else planned[:count])]
    sizes = dict(planned)
    eta = JobETA(em, "phase2", "phase 2", planned, " waiting (plus any new photos found first)")
    try:
        while count is None or n < count:
            left = waiting()
            if n and not left:  # all done: no extra header, no empty report (#90)
                break
            n += 1
            if count is None:
                say(f"=== Batch {n} of {len(done) + left} waiting ===")
            else:
                say(f"=== Batch {n} of {count} ===")
            res = run_phase2(cfg, find=(n == 1))
            for k, v in res["stats"].items():
                totals[k] = totals.get(k, 0) + v
            if res["status"] != "finished":
                status = res["status"]
                break
            if res["batch"] is None:
                break
            if res["batch"] == last:
                say(f"Batch {last} didn't finish twice in a row - stopping here (see its report).")
                status = "stopped"
                break
            last = res["batch"]
            m = Manifest(cfg.manifest, cfg.tz)
            try:
                st = m.db.execute("SELECT status FROM batches WHERE name=?", (last,)).fetchone()
            finally:
                m.close()
            if st and st[0] != "processed":
                say(f"Batch {last} didn't finish (see its report) - stopping here.")
                status = "stopped"
                break
            done.append(last)
            eta.batch_done(sizes.get(last) or res["stats"].get("moved", 0), last)
    except KeyboardInterrupt:
        status = "interrupted"
        say("Stopped between batches. Everything done so far is kept.")
    finally:
        eta.close()
        em.close()
    say(f"Batches processed: {len(done)}" + (f" ({done[0]} to {done[-1]})" if done else ""))
    return {"status": status, "batches": done, "stats": totals}


def status_text(cfg) -> str:
    m = Manifest(cfg.manifest, cfg.tz)
    try:
        lines = [f"Phase 2 {'ON' if cfg.phase2 and cfg.phase2.enabled else 'OFF (phase2.enabled: false)'}"]
        rows = m.db.execute("SELECT status, COUNT(*), COALESCE(SUM(files), 0) FROM batches GROUP BY status").fetchall()
        lines.append("Batches: " + (", ".join(f"{n:,} {s} ({f:,} photos)" for s, n, f in rows) or "none yet"))
        rows = m.db.execute(f"SELECT status, COUNT(*) FROM files WHERE {PIPE_SOURCES} GROUP BY status").fetchall()
        lines.append("Photos: " + (", ".join(f"{n:,} {s}" for s, n in rows) or "none yet"))
        rows = m.db.execute("SELECT field, COUNT(*) FROM conflicts WHERE status='pending' GROUP BY field").fetchall()
        lines.append("Conflicts waiting: " + (", ".join(f"{n:,} {f}" for f, n in rows) or "none"))
        return "\n".join(lines)
    finally:
        m.close()
