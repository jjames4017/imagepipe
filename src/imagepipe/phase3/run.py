"""Phase 3: stage 5 (classify), stage 6 (similar duplicates) and RAW working copies, one batch at a time,
for batches phase 2 has finished. PhotoPrism batches (pp-) first, as in phase 2.

Stage 5 - is it a photo? File clues (screenshot names, exact screen sizes, no camera), the image model's
scores (SigLIP 2 on imagepipe-ml), OCR words for documents, and Ollama for the images the model is unsure
about. Screenshots -> excluded/06-screenshot, memes and graphics -> excluded/07-meme-graphic, documents ->
sorted/documents, can't tell -> sorted/quarantine/uncertain. A sure call (>= classify_auto) is applied
automatically; anything else goes to the Review tab. Photos carrying your work (named faces, albums,
keywords, captions, a rating) are never moved automatically - they go to review.

Stage 6 - similar duplicates, against every earlier photo: candidates by the image model's fingerprint, then
confirmed with perceptual hashes in all 8 rotations/mirrors. At or above auto_similarity on both, the
weaker copy is merged into the better one and moved to excluded/08-size-dup; from review_similarity it goes
to review. Crops (one image inside another, found by feature matching) always go to review. Burst shots are
never duplicates of each other. A small photo with no bigger match goes to excluded/09-small-no-match and
is checked again against every later batch (a bigger match moves it to 08-size-dup).

RAW working copies - the camera JPEG of a RAW+JPEG pair, else the full-size preview inside the RAW, else a
darktable render; it gets its own ID, linked to the RAW, which goes to sorted/raw-processed.

A dry run moves nothing: every decision is listed, marked automatic or review, in the report and on the
Review tab (read-only there).
"""

from __future__ import annotations

import csv
import json
import shutil
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from imagepipe import ids, notify
from imagepipe.detect import RAW_EXT, extension
from imagepipe.fspath import to_db
from imagepipe.phase2 import meta
from imagepipe.phase2.run import Phase2, Phase2Error, say
from imagepipe.phase3 import features as ft
from imagepipe.phase3.config import Phase3Config
from imagepipe.progress import Progress

STAGE = "phase3"
P3_SCHEMA = """
CREATE TABLE IF NOT EXISTS p3_batches (
    name     TEXT PRIMARY KEY,
    status   TEXT,          -- done
    dry_at   TEXT,
    done_at  TEXT
);
CREATE TABLE IF NOT EXISTS p3_files (
    file_id   INTEGER PRIMARY KEY,
    emb       BLOB,          -- image model fingerprint, float16
    hashes    TEXT,          -- JSON: 8 dHash values (as hex), one per rotation/mirror
    scores    TEXT,          -- JSON: % per class
    cls       TEXT,          -- photo | screenshot | meme | document | uncertain
    cls_conf  REAL,
    cls_how   TEXT,          -- what decided it
    ocr_words INTEGER,
    album     REAL,          -- image model's album-page / collage score (0-100)
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS reviews (
    id         INTEGER PRIMARY KEY,
    kind       TEXT NOT NULL,   -- classify | duplicate | crop | small | album
    file_id    INTEGER NOT NULL,
    other_id   INTEGER,         -- duplicate/crop: the copy that would be kept
    proposal   TEXT NOT NULL,   -- where the file would go, e.g. 06-screenshot, 08-size-dup
    detail     TEXT,            -- JSON: scores and reasons
    auto       INTEGER NOT NULL DEFAULT 0,  -- 1 = would be done automatically (dry run)
    dry        INTEGER NOT NULL DEFAULT 0,  -- 1 = from a dry run (read-only)
    status     TEXT NOT NULL,   -- pending | accepted | rejected | dry
    batch      TEXT,
    created_at TEXT,
    decided_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_reviews_status ON reviews (status, dry);
CREATE INDEX IF NOT EXISTS idx_reviews_file ON reviews (file_id);
"""
DEST = {"screenshot": "06-screenshot", "meme": "07-meme-graphic"}
# what you can choose for each kind of review card (0.9.6: choices are saved, then processed per batch)
CHOICES = {"classify": ("accept", "reject", "corrupt"), "small": ("accept", "reject", "corrupt"),
           "duplicate": ("accept", "swap", "reject", "corrupt", "group"),
           "crop": ("accept", "swap", "reject", "corrupt", "group"),
           "album": ("scansplitter", "document", "ignore", "corrupt"),
           "pdf": ("scansplitter", "document", "ignore", "corrupt")}  # 0.9.10 (#125): PDF whose project went early
DONE_STATUS = {"accept": "accepted", "swap": "swapped", "reject": "rejected", "document": "document",
               "ignore": "ignored", "scansplitter": "splitting", "corrupt": "corrupt", "group": "grouped"}
KEEP_ONLY = ("reject", "ignore")  # choices that move nothing


def endpoint_key(proposal: str | None) -> str:
    from imagepipe import endpoints

    return endpoints.proposal_key(proposal or "")


def choice_valid(cfg, rv, choice: str) -> bool:
    """Is `choice` allowed for this card? 'move:<endpoint>' on "Not a photo?" cards: an endpoint in the Move to
    list (Settings > Endpoints), or the one ImagePipe proposed (#119)."""
    if choice.startswith("move:"):
        if rv["kind"] != "classify":
            return False
        from imagepipe import endpoints

        key = choice[5:]
        return key in {e.key for e in endpoints.move_list(cfg)} or key == endpoints.proposal_key(rv["proposal"] or "")
    return choice in CHOICES.get(rv["kind"], ())


DUP_DEFAULT = "excluded/08-size-dup"


def move_to_valid(cfg, db, rv_rows, key: str | None) -> bool:
    """Where a duplicate/crop/group card sends the photos it moves (#123): 08-size-dup (the default), or any endpoint
    in the Move to list (Settings > Endpoints) except the photos' own category (that would keep them)."""
    if not key or key == DUP_DEFAULT:
        return True
    from imagepipe import endpoints

    if key not in {e.key for e in endpoints.move_list(cfg)}:
        return False
    for rv in rv_rows:
        for fid in (rv["file_id"], rv["other_id"]):
            f = db.execute("SELECT category FROM files WHERE id=?", (fid,)).fetchone() if fid else None
            if f is not None and key == f"sorted/{f[0] or 'images'}":
                return False
    return True


class ServiceGone(Exception):
    """Ollama or imagepipe-ml stayed down longer than phase3.service_wait_minutes (#115): the run stops cleanly."""


class Stale(ValueError):
    """The card's choice can't be done any more (a photo it needs was moved meanwhile): the card is closed (#111)."""


def p3_schema(db) -> None:
    from imagepipe.manifest import ensure_choice_columns

    db.executescript(P3_SCHEMA)
    ensure_choice_columns(db)
    have = {r[1] for r in db.execute("PRAGMA table_info(reviews)")}
    for col in ("note", "group_keep", "date_pick", "move_to"):  # 0.9.7: why a card was closed (#111); a group's
        # kept photos (#108); 0.9.8: the date/location to use when copies disagree, {"date": file id, "gps": file id}
        # (#116); 0.9.10: where the photos a duplicate/crop/group card moves go (#123, None = 08-size-dup)
        if col not in have:
            db.execute(f"ALTER TABLE reviews ADD COLUMN {col} TEXT")
    if "rules" not in have:  # 0.9.10 (#124): the rules version that made the card
        db.execute("ALTER TABLE reviews ADD COLUMN rules INTEGER")
BURST_SECONDS = 5
PAGE_HOLDS_PHOTO = 0.7  # a crop covering less than this share of the bigger image: a photo on a page scan (#103)
CROP_CHECKS = 3  # most similar 'same scene, different hash' candidates checked for a crop, per photo


def paper_page(r) -> bool:
    """A scan of a whole sheet of paper: A4 or Letter proportions, 2,400 px or more on the short edge (A4 at 300 dpi
    is 2480x3508). Used only to tell a photo lying on a page scan from a crop of a photo (#103)."""
    w, h = r["width"] or 0, r["height"] or 0
    lo, hi = min(w, h), max(w, h)
    return lo >= 2400 and any(abs(hi / lo - x) <= 0.03 for x in (1.414, 1.294))


def has_human_work(md: dict) -> bool:
    """Named faces, keywords/albums, captions, a title or a rating - work someone did on this photo."""
    regions = md.get("regions") or {}
    named = any(r.get("Name") for r in (regions.get("RegionList") or []) if isinstance(r, dict))
    return bool(named or md.get("keywords") or md.get("captions") or md.get("title") or (md.get("rating") or 0) > 0)


class Phase3(Phase2):
    def __init__(self, cfg, dry_run: bool = False):
        super().__init__(cfg)
        self.p3: Phase3Config = cfg.phase3 or Phase3Config()
        self.dry = dry_run
        p3_schema(self.m.db)
        have = {r[1] for r in self.m.db.execute("PRAGMA table_info(files)")}
        if "derived_from" not in have:  # a RAW working copy points at its RAW
            self.m.db.execute("ALTER TABLE files ADD COLUMN derived_from INTEGER")
        if "album" not in {r[1] for r in self.m.db.execute("PRAGMA table_info(p3_files)")}:
            self.m.db.execute("ALTER TABLE p3_files ADD COLUMN album REAL")  # photos scored before 0.9.5 re-scored
        self.m.db.commit()
        tools = cfg.tools
        self.ml = ft.ML(tools.ml.url if tools else "")
        self.ollama = (tools.ollama.url, tools.ollama.model) if tools and tools.ollama.url and \
            tools.ollama.model and self.p3.use_ollama else None
        self.rows_out: list = []
        self.album_ids: set[int] = set()  # album pages found in this run (#93)
        self.pool_ids: list[int] = []
        self.pool = None

    # -- checks -------------------------------------------------------------------------------
    def gpu_check(self) -> None:
        h = self.ml.health()
        gpu = h.get("gpu")
        if gpu is None:
            say("imagepipe-ml has no GPU - it runs on the CPU, which is slow.")
            return
        say(f"imagepipe-ml: {h.get('model')} on {gpu['name']}, {gpu['free_mb']:,} of {gpu['total_mb']:,} MB free")
        if gpu["free_mb"] < self.p3.min_free_gpu_mb:
            raise Phase2Error(f"Only {gpu['free_mb']:,} MB of GPU memory is free; phase 3 needs at least "
                              f"{self.p3.min_free_gpu_mb:,} MB (Settings > Phase 3). Check what else is using the "
                              "GPU (nvidia-smi on the host) and try again.")

    # -- Ollama / imagepipe-ml going away mid-run (#115) ----------------------------------------
    WAIT_STEP = 60  # seconds between tries while waiting

    def service_up(self, what: str) -> bool:
        if what == "Ollama":
            return ft.ollama_up(self.ollama[0])
        try:
            self.ml.health()
            return True
        except ft.MLError:
            return False

    def wait_for(self, what: str) -> None:
        """Wait (trying every minute) until `what` answers again; ServiceGone after phase3.service_wait_minutes."""
        if self.service_up(what):
            return
        limit = self.p3.service_wait_minutes
        say(f"{what} isn't answering - waiting up to {limit} min, trying every minute (batch {self.batch})")
        notify.send(self.cfg.notify, "error", f"ImagePipe phase 3 waiting for {what}",
                    f"{what} stopped answering during batch {self.batch}. Waiting up to {limit} min.", "warning")
        start = time.monotonic()
        while True:
            time.sleep(self.WAIT_STEP)
            waited = (time.monotonic() - start) / 60
            if self.service_up(what):
                say(f"{what} is back after {waited:.0f} min - carrying on")
                notify.send(self.cfg.notify, "error", f"ImagePipe phase 3 carrying on",
                            f"{what} answered again after {waited:.0f} min (batch {self.batch}).", "info")
                self.stats[f"waited-for-{what}"] += 1
                return
            if waited >= limit:
                raise ServiceGone(f"{what} didn't answer for {limit} min - stopped. Everything done so far is kept; "
                                  "the next run carries on with the same batch.")
            say(f"  still waiting for {what}: {waited:.0f} of {limit} min")

    def with_service(self, what: str, fn):
        """fn() - and if `what` is down, wait for it and try again."""
        while True:
            try:
                return fn()
            except ft.MLDown:
                self.wait_for(what)

    # -- which batches ----------------------------------------------------------------------
    def waiting_batches(self) -> list[str]:
        return [r[0] for r in self.m.db.execute(
            "SELECT b.name FROM batches b LEFT JOIN p3_batches p ON p.name=b.name WHERE b.status='processed' AND "
            "COALESCE(p.status, '') != 'done' ORDER BY b.name NOT LIKE 'pp-%', b.month IS NULL, b.name")]

    # -- features ------------------------------------------------------------------------------
    def features(self, rows: list) -> None:
        """Fingerprint, hashes and class scores for photos that don't have them yet."""
        todo = [r for r in rows if not self.m.db.execute(
            "SELECT 1 FROM p3_files WHERE file_id=? AND emb IS NOT NULL AND album IS NOT NULL", (r["id"],)).fetchone()]
        if not todo:
            return
        import numpy as np

        def prep(r):
            try:
                im = ft.load(r["current_path"])
                return r, ft.jpeg_b64(im), ft.hashes8(im), None
            except Exception as exc:  # noqa: BLE001 - recorded, the run carries on
                return r, None, None, f"{type(exc).__name__}: {exc}"

        with ThreadPoolExecutor(self.p3.workers) as pool, \
                Progress(f"Stage 5/6 image model {self.batch}", total=len(todo)) as prog:
            for start in range(0, len(todo), self.p3.ml_batch):
                chunk = list(pool.map(prep, todo[start:start + self.p3.ml_batch]))
                ok = [c for c in chunk if c[1] is not None]
                for r, _b, _h, err in chunk:
                    if err:
                        self.m.event(self.run_id, r["id"], STAGE, "unreadable", err)
                        self.stats["unreadable"] += 1
                if ok:
                    embs, logits = self.with_service("imagepipe-ml", lambda: self.ml.embed([c[1] for c in ok]))
                    for (r, _b, hs, _e), emb, lg in zip(ok, embs, logits):
                        self.m.db.execute(
                            "INSERT INTO p3_files (file_id, emb, hashes, scores, album, updated_at) "
                            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(file_id) DO UPDATE SET emb=excluded.emb, "
                            "hashes=excluded.hashes, scores=excluded.scores, album=excluded.album, "
                            "updated_at=excluded.updated_at",
                            (r["id"], np.asarray(emb, dtype=np.float16).tobytes(), json.dumps([f"{h:016x}" for h in hs]),
                             json.dumps(ft.class_scores(lg)), round(ft.album_score(lg), 3), self.m.now()))
                self.m.db.commit()
                prog.update(len(chunk), extra=chunk[-1][0]["current_path"].rsplit("/", 1)[-1])

    def p3row(self, file_id: int):
        return self.m.db.execute("SELECT * FROM p3_files WHERE file_id=?", (file_id,)).fetchone()

    # -- stage 5 ---------------------------------------------------------------------------------
    def classify(self, r, md: dict) -> dict:
        """{cls, conf, how, action: keep|auto|review, dest}"""
        p = self.p3row(r["id"])
        scores = json.loads(p["scores"]) if p and p["scores"] else {"photo": 100.0}
        cls = max(scores, key=scores.get)
        conf = scores[cls]
        how = ["image model"]
        name = Path(self.original_path(r["id"]) or r["current_path"]).name
        w, h = r["width"] or 0, r["height"] or 0
        make, model = md.get("make") or r["camera_make"], md.get("model") or r["camera_model"]
        scanner = ft.is_scanner(make, model)
        camera = bool((make or model or "").strip()) and not scanner  # a scanner isn't a camera (#96)
        named = bool(ft.SCREENSHOT_NAME.search(name))
        if named:
            cls, conf = "screenshot", max(conf if cls == "screenshot" else 0.0, 95.0)
            how.append("name says screenshot")
        elif (w, h) in ft.SCREEN_SIZES and not camera and extension(name) in ("png", "jpg", "jpeg", "heic", "webp"):
            if cls in ("screenshot", "photo"):
                cls, conf = "screenshot", max(scores.get("screenshot", 0.0) + 30.0, conf if cls == "screenshot" else 0)
                conf = min(conf, 97.0)
                how.append(f"exact screen size {w}x{h}, no camera")
        asked = False
        decided_by_ollama = False
        if camera and cls in ("screenshot", "meme") and not named:
            # a photo with camera EXIF is only a screenshot/meme if Ollama agrees (#114)
            how.append("has camera EXIF")
            ans = self.ask_ollama_class(r, how) if self.ollama else None
            asked = self.ollama is not None
            if ans and ans["category"] in ("screenshot", "meme") and ans["confidence"] != "low":
                cls, conf, decided_by_ollama = ans["category"], {"high": 92.0, "medium": 75.0}[ans["confidence"]], True
            else:
                how.append("kept as a photo: " + ("Ollama doesn't agree" if ans else "no Ollama to confirm"))
                cls, conf = "photo", 0.0
                self.stats["camera-kept-as-photo"] += 1
        elif cls != "photo" and camera:
            conf *= 0.7
            how.append("has camera EXIF")
        elif scanner and cls != "photo":
            how.append(f"scanned ({' '.join(x for x in (make, model) if x)})")
        words = None
        if cls == "document" or (cls == "meme" and conf < self.p3.classify_auto):
            words = ft.ocr_words(r["current_path"])
            if cls == "document":
                if words >= self.p3.ocr_words:  # enough text: at least the automatic threshold (#95)
                    conf = min(99.0, max(conf + 15.0, float(self.p3.classify_auto)))
                    how.append(f"{words} words read")
                elif words < 5:
                    conf *= 0.6
                    how.append(f"only {words} words read")
        if cls != "photo" and conf < self.p3.classify_review and self.ollama and not asked:
            ans = self.ask_ollama_class(r, how)
            if ans and ans["category"] and ans["confidence"] != "low":
                cls = ans["category"]
                conf = {"high": 92.0, "medium": 75.0}[ans["confidence"]]
                decided_by_ollama = True
        if cls == "photo":
            action, dest = "keep", None
        elif conf < self.p3.classify_review and not decided_by_ollama:
            cls, action, dest = "uncertain", "review", "quarantine/uncertain"
        else:
            dest = "documents" if cls == "document" else DEST[cls]
            action = "auto" if conf >= self.p3.classify_auto else "review"
            if action == "auto" and has_human_work(md):
                action = "review"
                how.append("has your work (faces/albums/keywords/captions/rating) - review only")
        self.m.db.execute("UPDATE p3_files SET cls=?, cls_conf=?, cls_how=?, ocr_words=? WHERE file_id=?",
                          (cls, round(conf, 1), "; ".join(how), words, r["id"]))
        return {"cls": cls, "conf": round(conf, 1), "how": "; ".join(how), "action": action, "dest": dest,
                "scores": {k: round(v, 1) for k, v in scores.items()}}

    def ask_ollama_class(self, r, how: list) -> dict | None:
        """Ollama's call on one image (waits for Ollama if it is down); None (noted in `how`) if it can't answer."""
        try:
            im = ft.load(r["current_path"], 768)
            ans = self.with_service("Ollama", lambda: ft.ask_ollama(self.ollama[0], self.ollama[1], im))
        except ft.MLError as exc:
            how.append(f"Ollama couldn't answer: {exc}")
            return None
        how.append(f"Ollama: {ans['category'] or '?'} ({ans['confidence']}) {ans['why']}".strip())
        self.stats["asked-ollama"] += 1
        return ans

    def dest_dir(self, dest: str) -> tuple[Path, str]:
        if dest == "documents":
            return self.tc.bucket_dir("documents"), "05-document"
        if dest == "quarantine/uncertain":
            return self.tc.bucket_dir("quarantine/uncertain"), "13-uncertain"
        return self.excluded / dest, dest

    # -- stage 6 ---------------------------------------------------------------------------------
    def load_pool(self, batch: str, done_batches: list[str]) -> None:
        """Fingerprints of the photos this batch is compared with: kept photos of finished batches (and of
        batches earlier in this run), plus small photos waiting in 09-small-no-match."""
        import numpy as np

        names = list(done_batches)
        q = ("SELECT f.id, p.emb FROM files f JOIN p3_files p ON p.file_id=f.id WHERE p.emb IS NOT NULL AND "
             "f.batch != ? AND ((f.status IN ('processed', 'pending-conflict') AND "
             f"f.batch IN (SELECT name FROM p3_batches WHERE status='done'{' OR name IN (' + ','.join('?' * len(names)) + ')' if names else ''})) "
             "OR (f.status='excluded' AND f.excluded_reason LIKE '09-small-no-match%'))")
        rows = self.m.db.execute(q, (batch, *names)).fetchall()
        self.pool_ids = [r[0] for r in rows]
        self.pool = np.frombuffer(b"".join(r[1] for r in rows), dtype=np.float16).reshape(len(rows), -1) \
            if rows else None

    def candidates(self, emb, floor: float) -> list[tuple[int, float]]:
        import numpy as np

        if self.pool is None or not len(self.pool_ids):
            return []
        out = []
        q = emb.astype(np.float32)
        for start in range(0, len(self.pool_ids), 20000):
            sims = self.pool[start:start + 20000].astype(np.float32) @ q
            for i in np.nonzero(sims >= floor)[0]:
                out.append((self.pool_ids[start + int(i)], float(sims[i]) * 100.0))
        return sorted(out, key=lambda x: -x[1])

    def album_check(self, r, md: dict) -> dict | None:
        """Is this a page holding several photos (an album page)? Looked at when there's no camera in the EXIF
        (scans - scanners count as no camera) or the image model's album score reaches phase3.album_score.
        Ollama decides when it answers; the shape check (prints on paper, seams) only when it can't.
        None if it isn't one, isn't looked at, or you said it isn't."""
        make, model = md.get("make") or r["camera_make"], md.get("model") or r["camera_model"]
        camera = bool((make or model or "").strip()) and not ft.is_scanner(make, model)
        p3 = self.p3row(r["id"])
        score = float(p3["album"] or 0.0) if p3 is not None and p3["album"] is not None else 0.0
        if camera and score < self.p3.album_score:
            return None
        if self.m.db.execute("SELECT 1 FROM flags WHERE file_id=? AND flag='not-album-page'", (r["id"],)).fetchone():
            return None
        found = {"camera": f"{make or ''} {model or ''}".strip() if camera else "", "album_score": round(score, 2)}
        if self.ollama:
            try:
                im = ft.load(r["current_path"], 1024)
                ans = self.with_service("Ollama", lambda: ft.ask_ollama_album(self.ollama[0], self.ollama[1], im))
                found.update(ollama=ans["photos"], ollama_why=ans["why"])
                self.stats["asked-ollama-album"] += 1
            except ft.MLError as exc:
                found["ollama_error"] = str(exc)[:120]
        shape = ft.album_count(r["current_path"])
        found["shape"] = shape
        n = found["ollama"] if "ollama" in found else shape  # Ollama decides; shape only without it
        found["decided_by"] = "Ollama" if "ollama" in found else "shape check (Ollama not available)"
        return found | {"regions": n} if n >= 2 else None

    def _album(self, file_id: int) -> bool:
        return file_id in self.album_ids or self.m.db.execute(
            "SELECT 1 FROM flags WHERE file_id=? AND flag='album-page'", (file_id,)).fetchone() is not None

    def burst_pair(self, a, b) -> bool:
        if not (a["camera_model"] and a["camera_model"] == b["camera_model"] and a["date_taken"] and b["date_taken"]):
            return False
        ta, tb = meta.to_utc(a["date_taken"], None), meta.to_utc(b["date_taken"], None)
        return ta is not None and tb is not None and abs((ta - tb).total_seconds()) <= BURST_SECONDS

    def similar(self, r, batch_kept: list) -> dict | None:
        """The best duplicate/crop match for r, or None: {other, sim, hash, emb, kind, action}"""
        import numpy as np

        p = self.p3row(r["id"])
        if p is None or p["emb"] is None:
            return None
        emb = np.frombuffer(p["emb"], dtype=np.float16)
        hs = [int(x, 16) for x in json.loads(p["hashes"])]
        floor = self.p3.review_similarity / 100.0
        cands = self.candidates(emb, floor)
        for oid in batch_kept:  # earlier photos of this batch
            op = self.p3row(oid)
            if op is not None and op["emb"] is not None:
                s = float(np.frombuffer(op["emb"], dtype=np.float16).astype(np.float32) @ emb.astype(np.float32)) * 100
                if s >= floor * 100:
                    cands.append((oid, s))
        best = None
        crop_todo = []
        for oid, esim in sorted(cands, key=lambda x: -x[1])[:10]:
            o = self.row(oid)
            if self.m.db.execute("SELECT 1 FROM not_same WHERE a_id=? AND b_id=?",
                                 tuple(sorted((r["id"], oid)))).fetchone():
                continue  # you said these are different photos (#116)
            if o is None or self._album(oid) or self.burst_pair(r, o) or (o["status"] == "excluded" and
                                                      not (o["excluded_reason"] or "").startswith("09-small")):
                continue  # gone meanwhile (moved earlier in this run)
            op = self.p3row(oid)
            ohs = [int(x, 16) for x in json.loads(op["hashes"])]
            hsim = ft.hash_similarity(ohs, hs)
            if hsim >= self.p3.review_similarity:
                auto = hsim >= self.p3.auto_similarity and esim >= self.p3.auto_similarity
                m = {"other": o, "emb": round(esim, 1), "hash": round(hsim, 1), "kind": "duplicate",
                     "sim": round(min(esim, hsim), 1), "action": "auto" if auto else "review"}
                if best is None or (m["kind"], m["sim"]) > (best["kind"], best["sim"]):
                    best = m
            elif len(crop_todo) < CROP_CHECKS:  # same scene by the model, not by the hash: maybe a crop
                crop_todo.append((o, esim, hsim))
        if best is not None and best["kind"] == "duplicate" or not crop_todo:
            return best  # a duplicate beats any crop: no feature matching needed

        def check(item):
            o, esim, hsim = item
            small, big = (r, o) if (r["width"] or 0) * (r["height"] or 0) <= (o["width"] or 0) * (o["height"] or 0) \
                else (o, r)
            return item, small, big, ft.crop_relation(small["current_path"], big["current_path"])

        self.stats["crop-checks"] += len(crop_todo)
        if len(crop_todo) == 1:
            results = [check(crop_todo[0])]
        else:
            with ThreadPoolExecutor(max_workers=max(1, min(self.p3.workers, len(crop_todo)))) as pool:
                results = list(pool.map(check, crop_todo))
        for (o, esim, hsim), small, big, (cm, scene) in results:
            if cm < 50:
                continue
            m = {"other": o, "emb": round(esim, 1), "hash": round(hsim, 1), "crop": cm, "kind": "crop",
                 "sim": round(esim, 1), "action": "review"}
            # which one shows more of the scene (#94): the keeper for a crop, whatever its pixel count
            if scene is not None and scene < 0.95:
                m["shows_more"] = big["id"]
            elif scene is not None and scene > 1.05:
                m["shows_more"] = small["id"]
            if scene is not None:
                m["scene"] = scene
            if best is None or (m["kind"], m["sim"]) > (best["kind"], best["sim"]):  # 'duplicate' > 'crop'
                best = m
        return best

    # -- RAW working copies ------------------------------------------------------------------------
    def raw_working_copy(self, r, batch_rows: list) -> str:
        """Returns what was done (for the report)."""
        orig = Path(self.first_name(r) or self.original_path(r["id"]) or r["current_path"])

        def key(row, name):  # same folder (under its category) and the same name before any renaming
            return (str(Path(row["rel_path"] or "").parent), Path(name).stem.lower())

        pair = None
        for o in batch_rows:
            if o["id"] == r["id"] or extension(o["current_path"]) not in ("jpg", "jpeg"):
                continue
            oname = self.first_name(o) or self.original_path(o["id"]) or o["current_path"]
            if key(o, oname) == key(r, orig.name) and (not (o["date_taken"] and r["date_taken"]) or
                                                       o["date_taken"][:16] == r["date_taken"][:16]):
                pair = o
                break
        raw_dir = self.tc.bucket_dir("raw-processed")
        if pair is not None:
            if not self.dry:
                self.exclude(r, "15-raw", "RAW+JPEG pair: the camera JPEG is the working copy",
                             keeper_id=pair["pipeline_id"], dest_dir=raw_dir)
            self.stats["raw-paired"] += 1
            return f"RAW+JPEG pair: working copy {pair['pipeline_id']}"
        tmp = Path(tempfile.mkdtemp(prefix="ip-raw-"))
        try:
            src = None
            for tag in ("JpgFromRaw", "PreviewImage", "OtherImage"):
                out = tmp / f"{tag}.jpg"
                with open(out, "wb") as fh:
                    subprocess.run(["exiftool", "-b", f"-{tag}", r["current_path"]], stdout=fh,
                                   stderr=subprocess.DEVNULL, timeout=120)
                if out.stat().st_size > 10000:
                    try:
                        from PIL import Image

                        with Image.open(out) as im:
                            pw, ph = im.size
                        rw, rh = r["width"] or 0, r["height"] or 0
                        if rw and rh and pw * ph >= 0.9 * rw * rh:
                            src, how = out, f"full-size preview ({tag})"
                            break
                    except Exception:  # noqa: BLE001 - not a usable preview
                        pass
            if src is None and shutil.which("darktable-cli"):
                out = tmp / "render.jpg"
                subprocess.run(["darktable-cli", r["current_path"], str(out), "--core", "--conf",
                                "plugins/imageio/format/jpeg/quality=95"], capture_output=True, timeout=600)
                if out.exists() and out.stat().st_size > 10000:
                    src, how = out, "darktable render"
            if src is None:
                self.flag(r["id"], "raw-no-working-copy", "no camera JPEG, no full-size preview, no darktable")
                return "no working copy possible (left in place, flagged)"
            if self.dry:
                self.stats["raw-would-copy"] += 1
                return f"would make a working copy from the {how}"
            pid = ids.new_id()
            dest = Path(r["current_path"]).with_name(f"{pid}.jpg")
            from PIL import Image

            with Image.open(src) as im:
                im.convert("RGB").save(dest, "JPEG", quality=95)
            subprocess.run(["exiftool", "-q", "-m", "-overwrite_original", "-TagsFromFile", r["current_path"],
                            "-all:all", "-Orientation=", f"-XMP-dc:Identifier={pid}",
                            f"-XMP-xmpMM:PreservedFileName={orig.name}", str(dest)], capture_output=True, timeout=120)
            with Image.open(dest) as im:
                w, h = im.size
            cols = {k: r[k] for k in r.keys() if k not in ("id",)}
            cols.update(pipeline_id=pid, id_source="new", current_path=to_db(str(dest)), ext="jpg", kind="image",
                        size=dest.stat().st_size, width=w, height=h, sha256=meta.sha256_file(dest),
                        sha256_written=None, status="processed", stage="written", derived_from=r["id"],
                        rel_path=to_db(str(Path(r["rel_path"]).with_name(f"{pid}.jpg"))) if r["rel_path"] else None,
                        created_at=self.m.now(), updated_at=self.m.now())
            cols = {k: v for k, v in cols.items() if k in {c[1] for c in self.m.db.execute("PRAGMA table_info(files)")}}
            self.m.db.execute(f"INSERT INTO files ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                              tuple(cols.values()))
            self.exclude(self.row(r["id"]), "15-raw", f"working copy made ({how})", keeper_id=pid, dest_dir=raw_dir)
            self.stats["raw-working-copies"] += 1
            return f"working copy {pid} from the {how}"
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    # -- doing it ---------------------------------------------------------------------------------
    def review(self, kind: str, r, proposal: str, detail: dict, auto: bool, other=None) -> None:
        from imagepipe.phase3.recheck import review_rules

        if kind in ("duplicate", "crop") and other is not None and not self.dry and self.m.db.execute(
                "SELECT 1 FROM reviews WHERE status='pending' AND kind IN ('duplicate', 'crop') AND "
                "((file_id=? AND other_id=?) OR (file_id=? AND other_id=?))",
                (r["id"], other["id"], other["id"], r["id"])).fetchone():
            return  # one card per photo pair (#129): this pair already waits on a card

        self.m.db.execute("INSERT INTO reviews (kind, file_id, other_id, proposal, detail, auto, dry, status, batch, "
                          "created_at, rules) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                          (kind, r["id"], other["id"] if other is not None else None, proposal, json.dumps(detail),
                           1 if auto else 0, 1 if self.dry else 0, "dry" if self.dry else "pending", self.batch,
                           self.m.now(), review_rules(kind)))
        if not self.dry:
            self.flag(r["id"], "review", f"{kind}: {proposal}")

    def keeper_of(self, a, b) -> tuple:
        ma = meta.read_meta(self.tools.r, a["current_path"])
        mb = meta.read_meta(self.tools.r, b["current_path"])
        return ((a, ma), (b, mb)) if self.score(a, ma) >= self.score(b, mb) else ((b, mb), (a, ma))

    def apply_duplicate(self, keep, kmd, lose, lmd, sim: float, reason: str = "08-size-dup",
                        move_to: str | None = None) -> str:
        """Merge `lose` into `keep` and move it to 08-size-dup - or to the endpoint picked on the card (#123), where
        its metadata is still merged into the kept photo. Returns where it went."""
        self._merge_into(keep, kmd, [(lose, lmd)])
        if move_to and move_to != DUP_DEFAULT:
            from imagepipe import endpoints

            d, why = endpoints.path_of(self.cfg, move_to)
            self.m.db.execute("DELETE FROM flags WHERE file_id=? AND flag='album-page'", (lose["id"],))
            self.exclude(self.row(lose["id"]), why, f"similar to {keep['pipeline_id']} ({sim:.1f}%), moved to "
                         f"{move_to} on the Review tab", keeper_id=keep["pipeline_id"], dest_dir=d, similarity=sim)
            return move_to
        self.exclude(self.row(lose["id"]), reason, f"similar to {keep['pipeline_id']} ({sim:.1f}%)",
                     keeper_id=keep["pipeline_id"], similarity=sim)
        self.add_copy(keep["id"], self.original_path(lose["id"]) or lose["current_path"], "duplicate", lose["id"])
        return reason

    def batch_run(self, batch: str, done_batches: list[str], report_rows: list) -> None:
        self.batch = batch
        rows = self.m.db.execute("SELECT * FROM files WHERE batch=? AND status IN ('processed', 'pending-conflict') "
                                 "ORDER BY id", (batch,)).fetchall()
        say(f"Batch {batch}: {len(rows):,} photos")
        # RAW working copies first: the copy (a JPEG) then goes through stages 5 and 6 like any photo
        raws = [r for r in rows if extension(r["current_path"]) in RAW_EXT and r["derived_from"] is None]
        for r in raws:
            try:
                what = self.raw_working_copy(r, rows)
            except Exception as exc:  # noqa: BLE001 - one bad RAW never stops a run (#113)
                what = f"error: {type(exc).__name__}: {exc}"[:300]
                self.stats["error"] += 1
            report_rows.append([batch, r["pipeline_id"], r["current_path"], "raw", what, "auto", ""])
        if raws and not self.dry:
            self.m.db.commit()
            rows = self.m.db.execute("SELECT * FROM files WHERE batch=? AND status IN ('processed', "
                                     "'pending-conflict') ORDER BY id", (batch,)).fetchall()
        # biggest first: a smaller copy then finds its bigger original already checked
        rows = sorted((r for r in rows if extension(r["current_path"]) not in RAW_EXT),
                      key=lambda r: (-(r["width"] or 0) * (r["height"] or 0), r["id"]))
        self.features(rows)
        self.load_pool(batch, done_batches)
        kept: list[int] = []
        # photos already on a waiting review card (a batch run again after a stop): not decided twice (#117);
        # True = part of a duplicate/crop card, so still a match for the rest of the batch
        waiting: dict[int, bool] = {}
        for c in self.m.db.execute("SELECT file_id, other_id, kind FROM reviews WHERE status='pending' AND dry=0"):
            for fid in (c[0], c[1]):
                if fid:
                    waiting[fid] = waiting.get(fid, False) or c[2] in ("duplicate", "crop")
        with Progress(f"Stage 5/6 decisions {batch}", total=len(rows)) as prog:
            for r in rows:
                prog.update(extra=Path(r["current_path"]).name)
                r = self.row(r["id"])
                if r["status"] not in ("processed", "pending-conflict"):
                    continue  # already moved (the loser of an earlier pair in this batch)
                if r["id"] in waiting:  # already has a card waiting from an earlier run of this batch (#117)
                    self.stats["already-waiting-review"] += 1
                    if waiting[r["id"]]:
                        kept.append(r["id"])
                    continue
                try:
                    self.decide(r, batch, kept, report_rows)
                except ServiceGone:
                    raise
                except Exception as exc:  # noqa: BLE001 - one bad photo never stops a run (#113)
                    err = f"{type(exc).__name__}: {exc}"[:300]
                    self.stats["error"] += 1
                    self.m.event(self.run_id, r["id"], STAGE, "error", err)
                    report_rows.append([batch, r["pipeline_id"], r["current_path"], "error", "", "error", err])
                    say(f"  {Path(r['current_path']).name}: {err} - left as it is, carrying on")
                if len(kept) % 200 == 0:
                    self.m.db.commit()
        self.m.db.commit()

    def decide(self, r, batch: str, kept: list, report_rows: list) -> None:
        """Stages 5 and 6 for one photo."""
        md = meta.read_meta(self.tools.r, r["current_path"])
        c = self.classify(r, md)
        if c["action"] != "keep":
            detail = {"class": c["cls"], "confidence": c["conf"], "how": c["how"], "scores": c["scores"]}
            report_rows.append([batch, r["pipeline_id"], r["current_path"], f"classify: {c['cls']}",
                                c["dest"], c["action"], json.dumps(detail)])
            if self.dry:
                self.review("classify", r, c["dest"], detail, c["action"] == "auto")
                self.stats[f"would-{c['action']}:{c['dest']}"] += 1
                return
            if c["action"] == "auto":
                d, reason = self.dest_dir(c["dest"])
                self.exclude(r, reason, f"{c['cls']} ({c['conf']}%): {c['how']}"[:300], dest_dir=d)
                return
            self.review("classify", r, c["dest"], detail, False)
            self.stats[f"review:{c['dest']}"] += 1
            return  # waiting for review: not used as a duplicate keeper meanwhile
        album = self.album_check(r, md)
        if album:  # several photos on one scan: not a duplicate of anything (#93)
            regions = album["regions"]
            detail = album | {"size": f"{r['width']}x{r['height']}"}
            report_rows.append([batch, r["pipeline_id"], r["current_path"], "album page",
                                "needs splitting", "review", json.dumps(detail)])
            self.album_ids.add(r["id"])
            if not self.dry:
                self.flag(r["id"], "album-page", f"{regions} photos on one scan")
            self.review("album", r, "needs splitting", detail, False)
            self.stats[f"{'would-' if self.dry else ''}review:album-page"] += 1
            return
        m = self.similar(r, kept)
        if m is not None:
            o = m["other"]
            (keep, kmd), (lose, lmd) = self.keeper_of(r, o)
            why = "the better copy (size, format, metadata)"
            if m.get("shows_more") is not None and m["shows_more"] != keep["id"]:
                (keep, kmd), (lose, lmd) = (lose, lmd), (keep, kmd)
            if m.get("shows_more") is not None:
                why = "shows more of the scene"
            # a photo that covers only a small part of the other image sits on a page scan: keep the photo,
            # not the mostly-empty page (#103 - by how much it covers, not by the page's shape)
            scene = m.get("scene")
            small, big = sorted((r, o), key=lambda x: (x["width"] or 0) * (x["height"] or 0))
            if m["kind"] == "crop" and scene is not None and scene < PAGE_HOLDS_PHOTO and paper_page(big):
                if keep["id"] != small["id"]:
                    (keep, kmd), (lose, lmd) = (lose, lmd), (keep, kmd)
                why = "the photo itself, not a page scan holding it"
            if o["status"] == "excluded":  # a small photo waiting in 09: the bigger one wins
                (keep, kmd), (lose, lmd) = ((r, md), (o, meta.read_meta(self.tools.r, o["current_path"])))
                why = "the bigger copy"
            agree, held = meta_agree(kmd, lmd)
            if m["action"] == "auto" and not agree:  # confirm the duplicate first when they disagree (#116)
                m = dict(m, action="review", held=held)
                self.stats["auto-held:dates-differ"] += 1
            when = {str(x["id"]): {"date": md_.get("date"), "offset": md_.get("offset"), "gps": md_.get("gps")}
                    for x, md_ in ((keep, kmd), (lose, lmd))}
            detail = {k: v for k, v in m.items() if k != "other"} | {"when": when} | {
                "keep": keep["pipeline_id"], "keep_size": f"{keep['width']}x{keep['height']}",
                "lose_size": f"{lose['width']}x{lose['height']}", "why_keep": why,
                "fewer_pixels": (keep["width"] or 0) * (keep["height"] or 0)
                < (lose["width"] or 0) * (lose["height"] or 0)}
            report_rows.append([batch, lose["pipeline_id"], lose["current_path"], m["kind"], "08-size-dup",
                                m["action"], json.dumps(detail)])
            if self.dry:
                self.review(m["kind"], lose, "08-size-dup", detail, m["action"] == "auto", other=keep)
                self.stats[f"would-{m['action']}:{m['kind']}"] += 1
                kept.append(r["id"])
                return
            if m["action"] == "auto":
                self.apply_duplicate(keep, kmd, lose, lmd, m["sim"])
                if keep["id"] == r["id"]:
                    kept.append(r["id"])
                return
            self.review(m["kind"], lose, "08-size-dup", detail, False, other=keep)
            self.stats[f"review:{m['kind']}"] += 1
            kept.append(r["id"])
            return
        # small, with no bigger match
        long_edge = max(r["width"] or 0, r["height"] or 0)
        if long_edge and long_edge < self.p2.low_res_pixels:
            human = has_human_work(md)
            action = "review" if human else "auto"
            detail = {"long_edge": long_edge, "human_work": human}
            report_rows.append([batch, r["pipeline_id"], r["current_path"], "small, no bigger match",
                                "09-small-no-match", action, json.dumps(detail)])
            if self.dry:
                self.review("small", r, "09-small-no-match", detail, action == "auto")
                self.stats[f"would-{action}:09-small-no-match"] += 1
            elif action == "auto":
                self.exclude(r, "09-small-no-match", f"long edge {long_edge}px, no bigger match yet")
            else:
                self.review("small", r, "09-small-no-match", detail, False)
            return
        kept.append(r["id"])
        self.stats["kept"] += 1

    def run(self, batch: str | None = None, count: int | None = 1) -> dict:
        if not (self.p2 and self.p2.enabled):
            raise Phase2Error("Phase 3 needs phase 2 switched on (Settings > Phase 2).")
        self.gpu_check()
        if self.ollama:
            say(f"Unsure images are asked of Ollama ({self.ollama[1]} at {self.ollama[0]}).")
        else:
            say("Ollama isn't set up: unsure images go to review as 'uncertain'.")
        self.run_id = self.m.start_run("phase3-dry" if self.dry else "phase3", batch)
        if self.dry:  # a new dry run replaces the last one's list
            self.m.db.execute("DELETE FROM reviews WHERE dry=1")
            self.m.db.commit()
        status, done = "finished", []
        out_dir = self.cfg.reports_dir / "phase3" / f"phase3{'-dry' if self.dry else ''}-{datetime.now(self.cfg.tz):%Y%m%d-%H%M%S}"
        out_dir.mkdir(parents=True, exist_ok=True)
        report = out_dir / ("decisions-dry-run.csv" if self.dry else "decisions.csv")
        rows_out: list = []
        eta = None
        try:
            waiting = [batch] if batch else self.waiting_batches()
            if count is not None:
                waiting = waiting[:count]
            if not waiting:
                say("No batch waiting for phase 3 (phase 2 finishes batches first).")
            from imagepipe.jobeta import JobETA

            sizes = {b: self.m.db.execute("SELECT COUNT(*) FROM files WHERE batch=? AND status IN ('processed', "
                                          "'pending-conflict')", (b,)).fetchone()[0] for b in waiting}
            eta = JobETA(self.m, "phase3-dry" if self.dry else "phase3", "phase 3", [(b, sizes[b]) for b in waiting]) \
                if waiting else None
            for n, b in enumerate(waiting, 1):
                say(f"=== Phase 3 batch {n} of {len(waiting)}{' (dry run - nothing moves)' if self.dry else ''} ===")
                self.batch = b
                self.wait_for("imagepipe-ml")  # both answering before each batch (#115)
                if self.ollama:
                    self.wait_for("Ollama")
                self.batch_run(b, done, rows_out)
                done.append(b)
                if self.dry:
                    self.m.db.execute("INSERT INTO p3_batches (name, dry_at) VALUES (?, ?) ON CONFLICT(name) DO "
                                      "UPDATE SET dry_at=excluded.dry_at", (b, self.m.now()))
                else:
                    self.m.db.execute("INSERT INTO p3_batches (name, status, done_at) VALUES (?, 'done', ?) "
                                      "ON CONFLICT(name) DO UPDATE SET status='done', done_at=excluded.done_at",
                                      (b, self.m.now()))
                    from imagepipe.phase3.decisions import merge_shared

                    merge_shared(self.m.db, self.m.now())  # one card per photo (#129)
                self.m.db.commit()
                eta.batch_done(sizes[b], b)
        except KeyboardInterrupt:
            status = "interrupted"
            say("Stopped. Everything decided so far is kept; the next run carries on with the same batch.")
        except ServiceGone as exc:
            status = "stopped"
            say(str(exc))
        finally:
            if eta is not None:
                eta.close()
            self.m.db.commit()
            with open(report, "w", newline="", encoding="utf-8") as fh:
                w = csv.writer(fh)
                w.writerow(["batch", "pipeline_id", "file", "decision", "goes to",
                            "would be" if self.dry else "done as", "detail"])
                w.writerows(rows_out)
            (out_dir / "summary.md").write_text(
                f"# Phase 3{' - dry run, nothing moved' if self.dry else ''}\n\nStatus: {status}\n\n"
                f"Batches: {', '.join(done) or 'none'}\n\n| What | Count |\n|---|---:|\n" +
                "".join(f"| {k} | {v:,} |\n" for k, v in sorted(self.stats.items())), encoding="utf-8")
            self.m.finish_run(self.run_id, status, dict(self.stats))
            say(f"Report: {report}")
        return {"status": status, "batches": done, "stats": dict(self.stats), "report": str(report)}


def run_phase3(cfg, dry_run: bool = False, batch: str | None = None, count: int | None = 1) -> dict:
    p = Phase3(cfg, dry_run)
    try:
        return p.run(batch, count)
    finally:
        p.close()


# -- the Review tab ---------------------------------------------------------------------------------
def review_where(which: str, batch: str = "", undecided: bool = False) -> tuple[str, list]:
    where = ["status='pending'" if which == "pending" else "dry=1" if which == "dry" else
             "status NOT IN ('pending', 'dry')"]
    params: list = []
    if batch:
        where.append("batch=?")
        params.append(batch)
    if undecided and which == "pending":
        where.append("choice IS NULL")
    return " AND ".join(where), params


GROUP_MIN = 3  # duplicate/crop cards linking this many photos or more are shown as one group card (#108)
FIRST_KINDS = ("classify", "album")  # decided before a duplicate/crop card on the same photo is shown (#129)


def hidden_cards(db) -> set[int]:
    """Duplicate/crop cards waiting behind a Not a photo? or Album page? card on one of their photos (#129, option
    a): shown once that card is processed - or closed by then if the photo was moved or split."""
    rows = db.execute("SELECT r.id FROM reviews r WHERE r.status='pending' AND r.kind IN ('duplicate', 'crop') AND "
                      "EXISTS (SELECT 1 FROM reviews o WHERE o.status='pending' AND o.kind IN ('classify', 'album') "
                      "AND o.file_id IN (r.file_id, r.other_id))").fetchall()
    return {r[0] for r in rows}


def meta_agree(a: dict, b: dict) -> tuple[bool, str]:
    """Do two copies agree on when and where (#116)? Same to the minute, one without a value, or a time-zone-like
    difference (whole quarter-hours up to 14 h) count as agreeing; locations within 50 m."""
    from imagepipe.phase2 import conflicts as cf

    why = []
    if a.get("date") and b.get("date"):
        da, db = meta.to_utc(a["date"], a.get("offset")), meta.to_utc(b["date"], b.get("offset"))
        if da is not None and db is not None:
            secs = abs((da.replace(tzinfo=None) - db.replace(tzinfo=None)).total_seconds())
            tz_like = secs % 900 == 0 and 0 < secs <= 14 * 3600  # exactly whole quarter-hours: a time-zone fix
            if secs >= 2 and not tz_like:
                why.append(f"dates taken differ by {secs / 60:,.1f} min")
    if a.get("gps") and b.get("gps") and not cf.gps_agree(tuple(a["gps"]), tuple(b["gps"])):
        why.append(f"locations differ by {cf.km(tuple(a['gps']), tuple(b['gps'])):,.2f} km")
    return (not why), "; ".join(why)


def link_groups(rows) -> list[list]:
    """Duplicate/crop cards joined by shared photos: lists of cards, each list linking GROUP_MIN photos or more."""
    parent: dict[int, int] = {}

    def find(x):
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    dup = [r for r in rows if r["kind"] in ("duplicate", "crop") and r["other_id"]]
    for r in dup:
        parent[find(r["file_id"])] = find(r["other_id"])
    by_root: dict[int, list] = {}
    for r in dup:
        by_root.setdefault(find(r["file_id"]), []).append(r)
    out = []
    for cards in by_root.values():
        photos = {c["file_id"] for c in cards} | {c["other_id"] for c in cards}
        if len(photos) >= GROUP_MIN:
            out.append(sorted(cards, key=lambda c: c["id"]))
    return out


def group_photos(cards) -> list[int]:
    seen: list[int] = []
    for c in cards:
        for fid in (c["other_id"], c["file_id"]):
            if fid not in seen:
                seen.append(fid)
    return seen


def group_recommended(db, cards) -> int:
    """The photo ImagePipe would keep for a group: one that no card would move (each card's 'kept' copy is its
    recommendation), the biggest of those; else the biggest photo."""
    photos = group_photos(cards)
    moved = {c["file_id"] for c in cards}
    sinks = [f for f in photos if f not in moved] or photos

    def pixels(fid):
        r = db.execute("SELECT width, height FROM files WHERE id=?", (fid,)).fetchone()
        return (r[0] or 0) * (r[1] or 0) if r else 0

    return max(sinks, key=lambda f: (pixels(f), -photos.index(f)))


def review_items(db, which: str = "pending", batch: str = "", undecided: bool = False) -> list[dict]:
    """The Review tab's list in order: one entry per card, except duplicate/crop cards linking 3 or more photos,
    which are one group entry where the first of them stands (#108). undecided: only entries still to choose."""
    where, params = review_where(which, batch)
    rows = db.execute(f"SELECT * FROM reviews WHERE {where} ORDER BY kind, id", params).fetchall()
    if which == "pending":
        rows = [r for r in rows if r["id"] not in hidden_cards(db)]
    groups = link_groups(rows) if which == "pending" else []
    first = {g[0]["id"]: g for g in groups}
    member = {c["id"] for g in groups for c in g}
    items = []
    for r in rows:
        if r["id"] in first:
            items.append({"type": "group", "rows": first[r["id"]]})
        elif r["id"] not in member:
            items.append({"type": "card", "rows": [r]})
    if undecided and which == "pending":
        items = [it for it in items if any(not c["choice"] for c in it["rows"])]
    return items


def _file(db, fid):
    r = db.execute("SELECT id, pipeline_id, current_path, width, height, status, category FROM files WHERE id=?",
                   (fid,)).fetchone() if fid else None
    return dict(r) if r else None


def list_reviews(cfg, which: str = "pending", limit: int = 200, offset: int = 0, batch: str = "",
                 undecided: bool = False) -> dict:
    from imagepipe.manifest import Manifest

    m = Manifest(cfg.manifest, cfg.tz)
    try:
        p3_schema(m.db)
        items = review_items(m.db, which, batch, undecided)
        out = []
        for it in items[offset:offset + limit]:
            if it["type"] == "group":
                cards = it["rows"]
                keeps = {c["group_keep"] for c in cards if c["choice"] == "group"}
                chosen = json.loads(keeps.pop()) if len(keeps) == 1 and all(c["choice"] == "group" for c in cards) \
                    else None
                out.append({"type": "group", "id": cards[0]["id"], "kind": "group", "batch": cards[0]["batch"],
                            "note": next((c["note"] for c in cards if c["note"]), None),
                            "status": "pending", "dry": False, "cards": [c["id"] for c in cards],
                            "kinds": sorted({c["kind"] for c in cards}),
                            "photos": [_file(m.db, f) for f in group_photos(cards)],
                            "recommended": group_recommended(m.db, cards), "keep": chosen,
                            "date_pick": json.loads(cards[0]["date_pick"] or "null"),
                            "move_to": cards[0]["move_to"],
                            "details": [{"card": c["id"], "move": c["file_id"], "keep": c["other_id"],
                                         "kind": c["kind"], **json.loads(c["detail"] or "{}")} for c in cards]})
                continue
            rv = it["rows"][0]
            out.append({"type": "card", "id": rv["id"], "kind": rv["kind"], "proposal": rv["proposal"],
                        "proposal_key": endpoint_key(rv["proposal"]) if rv["kind"] == "classify" else None,
                        "auto": bool(rv["auto"]), "dry": bool(rv["dry"]), "status": rv["status"], "batch": rv["batch"],
                        "choice": rv["choice"], "decided_at": rv["decided_at"], "note": rv["note"],
                        "date_pick": json.loads(rv["date_pick"] or "null"), "move_to": rv["move_to"],
                        "detail": json.loads(rv["detail"] or "{}"),
                        "file": _file(m.db, rv["file_id"]), "other": _file(m.db, rv["other_id"])})
        from imagepipe import endpoints

        move = [{"key": e.key, "label": e.label} for e in endpoints.move_list(cfg)] if cfg.triage is not None else []
        from imagepipe.phase3.recheck import outdated_count

        return {"total": len(items), "items": out, "move_list": move, "outdated": outdated_count(m.db, "reviews")}
    finally:
        m.close()


def review_actor(cfg) -> Phase3:
    """A Phase3 that acts on review cards: no image model, no Ollama."""
    p = Phase3.__new__(Phase3)
    Phase2.__init__(p, cfg)
    p.p3 = cfg.phase3 or Phase3Config()
    p.dry = False
    p.batch = None
    p.album_ids = set()
    p3_schema(p.m.db)
    return p


def apply_review(p: Phase3, rv, action: str) -> str:
    """Do what was chosen for one pending review card (not 'scansplitter' - those go out per batch, see albums -
    and not 'group' - see decisions). Raises ValueError when it can't be done and nothing was changed; Stale when it
    can never be done (the card is closed then, with the reason)."""
    if not choice_valid(p.cfg, rv, action):
        raise ValueError(f"'{action}' isn't a choice for a {rv['kind']} card")
    if action in ("scansplitter", "group"):
        raise ValueError("album pages for ScanSplitter and group cards are done with the batch")
    if rv["status"] != "pending":
        raise ValueError("That review isn't waiting any more")
    if rv["kind"] == "pdf":
        return apply_pdf(p, rv, action)
    f = p.row(rv["file_id"])
    gone = f is None or f["status"] == "excluded"
    if gone and action in KEEP_ONLY:  # nothing to do: another card moved the photo already (#111)
        close_review(p, rv, action, note="nothing to do - the photo was already moved by another card")
        return "nothing to do - the photo was already moved by another card"
    if gone:
        raise Stale("the photo was already moved by another card")
    msg = "kept where it is"
    if action.startswith("move:"):  # Move to [endpoint] (#119)
        from imagepipe import endpoints

        key = action[5:]
        if key == f"sorted/{f['category'] or 'images'}":
            msg = "kept where it is (its own category)"
        else:
            d, reason = endpoints.path_of(p.cfg, key)
            p.m.db.execute("DELETE FROM flags WHERE file_id=? AND flag='album-page'", (f["id"],))
            p.exclude(f, reason, f"moved to {key} on the Review tab", dest_dir=d)
            msg = f"moved to {key}"
        close_review(p, rv, "accept")
        return msg
    if action == "corrupt":  # the whole file is corrupt (#106)
        p.m.db.execute("DELETE FROM flags WHERE file_id=? AND flag='album-page'", (f["id"],))
        p.exclude(f, "10-corrupt", "marked corrupt on the Review tab")
        msg = "moved to 10-corrupt"
    elif action == "accept":
        if rv["kind"] == "classify":
            d, reason = p.dest_dir(rv["proposal"])
            p.exclude(f, reason, "accepted on the Review tab", dest_dir=d)
            msg = f"moved to {rv['proposal']}"
        elif rv["kind"] in ("duplicate", "crop"):
            keep = p.row(rv["other_id"])
            if keep is None or keep["status"] == "excluded":
                raise Stale("the copy that would be kept was already moved by another card")
            det = json.loads(rv["detail"] or "{}")
            before = last_conflict(p)
            went = p.apply_duplicate(keep, meta.read_meta(p.tools.r, keep["current_path"]), f,
                                     meta.read_meta(p.tools.r, f["current_path"]), float(det.get("sim") or 0),
                                     move_to=rv["move_to"])
            settled = settle_merge(p, keep["id"], before, json.loads(rv["date_pick"] or "null"))
            msg = f"merged into {keep['pipeline_id']} and moved to {went}" + \
                (f" ({', '.join(settled)})" if settled else "")
        elif rv["kind"] == "small":
            p.exclude(f, "09-small-no-match", "accepted on the Review tab")
            msg = "moved to 09-small-no-match"
    elif action == "swap":  # duplicates/crops: keep the other copy instead (#94)
        lose = p.row(rv["other_id"])
        if lose is None or lose["status"] == "excluded":
            raise Stale("the other copy was already moved by another card")
        det = json.loads(rv["detail"] or "{}")
        before = last_conflict(p)
        went = p.apply_duplicate(f, meta.read_meta(p.tools.r, f["current_path"]), lose,
                                 meta.read_meta(p.tools.r, lose["current_path"]), float(det.get("sim") or 0),
                                 move_to=rv["move_to"])
        settled = settle_merge(p, f["id"], before, json.loads(rv["date_pick"] or "null"))
        msg = f"kept {f['pipeline_id']}; {lose['pipeline_id']} merged into it and moved to {went}" + \
            (f" ({', '.join(settled)})" if settled else "")
    elif action == "reject" and rv["kind"] in ("duplicate", "crop"):  # Keep both: different photos (#123)
        other = p.row(rv["other_id"])
        if other is not None:
            record_not_same(p, [f["id"], other["id"]])
        msg = "kept both - recorded as different photos, never matched again"
    elif action == "document":  # an album page that is really a document
        p.m.db.execute("DELETE FROM flags WHERE file_id=? AND flag='album-page'", (f["id"],))
        d, reason = p.dest_dir("documents")
        p.exclude(f, reason, "album page marked as a document on the Review tab", dest_dir=d)
        msg = "moved to sorted/documents"
    elif action == "ignore":  # not an album page: stays a photo, never asked again
        p.m.db.execute("DELETE FROM flags WHERE file_id=? AND flag='album-page'", (f["id"],))
        p.flag(f["id"], "not-album-page", "ignored on the Review tab")
        msg = "kept as a photo - not asked about again"
    close_review(p, rv, action)
    return msg


def apply_pdf(p, rv, action: str) -> str:
    """A PDF card (#125) - its ScanSplitter project was deleted before it finished: Document (stays in
    sorted/documents, never checked again), Ignore (left where it is), Corrupt (to quarantine/corrupt). ScanSplitter
    (send again) is done with the batch."""
    from imagepipe.triage.pdfcheck import PdfChecker

    det = json.loads(rv["detail"] or "{}")
    c = PdfChecker(p.cfg)
    try:
        row = c.db.db.execute("SELECT * FROM pdf_checks WHERE id=?", (det.get("pdf_check"),)).fetchone()
        if row is None:
            raise Stale("there's no record of that PDF any more")
        pdf = Path(row["final_path"] or row["path"])
        if not pdf.is_file():
            raise Stale(f"the PDF isn't at {pdf} any more")
        key = Path(row["path"])
        if action == "document":
            c.save(key, verdict="document", state="done", note="marked a document on the Review tab")
            msg = "kept in sorted/documents as a document"
        elif action == "ignore":
            c.save(key, state="done", note="ignored on the Review tab - left where it is")
            msg = "left where it is"
        else:  # corrupt
            documents = c.tc.bucket_dir("documents")
            dest = c.move(pdf, c.tc.bucket_dir("quarantine/corrupt"), "pdf-corrupt", "marked corrupt on the Review tab",
                          flat=not pdf.is_relative_to(documents))
            c.save(key, state="done", final_path=str(dest), note="marked corrupt on the Review tab")
            msg = "moved to quarantine/corrupt"
    finally:
        c.db.close()
    close_review(p, rv, action)
    return msg


def record_not_same(p, ids: list[int]) -> int:
    """Every pair of these photos is a different photo: never matched as duplicates again (#116, #123)."""
    n = 0
    ids = sorted(set(ids))
    for i, a in enumerate(ids):
        for b in ids[i + 1:]:
            n += p.m.db.execute("INSERT OR IGNORE INTO not_same (a_id, b_id, created_at) VALUES (?, ?, ?)",
                                (a, b, p.m.now())).rowcount
    return n


def settle_merge(p, keeper_id: int, before: int, pick: dict | None) -> list[str]:
    """After a merge chosen on the Review tab: the date/location conflicts it just raised are settled at once with the
    copy you picked on the card, else the kept photo's own value - no separate conflict card (#116)."""
    from imagepipe.phase2 import conflicts as cf

    out = []
    touched = list(getattr(p, "merge_conflicts", None) or [])  # a waiting card this merge added to (#132)
    marks = ",".join("?" * len(touched)) or "NULL"
    for c in p.m.db.execute(f"SELECT * FROM conflicts WHERE file_id=? AND status='pending' AND (id > ? OR id IN "
                            f"({marks})) AND field IN ('date', 'gps')", (keeper_id, before, *touched)).fetchall():
        if c["id"] <= before and c["choice"]:
            continue  # an older card with a choice you saved: Process batch on the Conflicts tab does that one
        want = (pick or {}).get(c["field"]) or keeper_id
        cand = next((x for x in json.loads(c["candidates"]) if x.get("file_id") == want), None)
        if cand is None:
            continue
        res = cf.resolve(p.m, p.tools, c["id"], cand["key"], False)
        out.append(f"{c['field']} from {'the picked copy' if want != keeper_id else 'the kept photo'}"
                   if res["resolved"] else f"{c['field']} left as a conflict")
    return out


def last_conflict(p) -> int:
    return p.m.db.execute("SELECT COALESCE(MAX(id), 0) FROM conflicts").fetchone()[0]


def close_review(p, rv, action: str | None, note: str | None = None, status: str | None = None) -> None:
    p.m.db.execute("UPDATE reviews SET status=?, decided_at=?, note=? WHERE id=?",
                   (status or DONE_STATUS[action], p.m.now(), note, rv["id"]))
    if not p.m.db.execute("SELECT 1 FROM reviews WHERE file_id=? AND status='pending'", (rv["file_id"],)).fetchone():
        p.m.db.execute("DELETE FROM flags WHERE file_id=? AND flag='review'", (rv["file_id"],))


def decide(cfg, review_id: int, action: str) -> dict:
    """Do one card's choice straight away (the Review tab saves choices and processes them per batch instead)."""
    p = review_actor(cfg)
    try:
        rv = p.m.db.execute("SELECT * FROM reviews WHERE id=?", (review_id,)).fetchone()
        if rv is None:
            raise ValueError("No such review")
        msg = apply_review(p, rv, action)
        p.m.db.commit()
        return {"ok": True, "message": msg}
    finally:
        p.close()


def status_text(cfg) -> str:
    from imagepipe.manifest import Manifest

    m = Manifest(cfg.manifest, cfg.tz)
    try:
        p3_schema(m.db)
        done = m.db.execute("SELECT COUNT(*) FROM p3_batches WHERE status='done'").fetchone()[0]
        ready = m.db.execute("SELECT COUNT(*) FROM batches WHERE status='processed'").fetchone()[0]
        pend = m.db.execute("SELECT kind, COUNT(*) FROM reviews WHERE status='pending' GROUP BY kind").fetchall()
        return (f"Phase 3: {done:,} of {ready:,} phase 2 batches done\n"
                "Waiting for review: " + (", ".join(f"{n:,} {k}" for k, n in pend) or "none"))
    finally:
        m.close()
