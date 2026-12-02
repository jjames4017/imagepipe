"""The ImagePipe web UI: `imagepipe serve`.

A small built-in web server (Python standard library only). It edits the
config file and runs the same commands as the command line - each job runs as
a separate `imagepipe` process, so a job behaves exactly as it does in a
terminal. One job at a time. LAN use only: there is no login.
"""

from __future__ import annotations

import collections
import json
import logging
import mimetypes
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

import yaml

from imagepipe import __version__
from imagepipe.config import ConfigError, load_config
from imagepipe.progress import FINAL_MARK, parse_line
from imagepipe.triage.config import FILESTACK_ENV
from imagepipe.web.schema import SCHEMA

log = logging.getLogger("imagepipe.web")

# Commands the UI may run: id -> (label, argv builder from options)
JOBS = {
    "catalogue": "Catalogue a source",
    "report": "Rebuild catalogue reports",
    "export-csv": "Export catalogue CSV",
    "notify-test": "Send a test notification",
    "triage-scan": "Triage: scan",
    "triage-plan": "Triage: plan (dry run)",
    "triage-apply": "Triage: apply (moves files)",
    "triage-export-csv": "Triage: export CSV",
    "triage-check-pdfs": "Triage: check PDFs",
    "triage-dedupe-dry": "Triage: find duplicates (dry run)",
    "triage-dedupe": "Triage: remove duplicates",
    "triage-reprocess-dry": "Triage: reprocess PDF project (dry run)",
    "triage-reprocess": "Triage: reprocess PDF project",
    "ppexport-dry": "PhotoPrism export (dry run)",
    "ppexport": "PhotoPrism export (copies files)",
    "phase3-dry": "Phase 3 (dry run)",
    "phase3-run": "Phase 3 (moves files)",
    "phase4-dry": "Phase 4 dates and location (dry run)",
    "phase4-run": "Phase 4 dates and location (writes into the photos)",
    "phase4-geotest": "Phase 4: GeoCLIP test",
    "process-reviews": "Review: process batch",
    "process-conflicts": "Conflicts: process batch",
    "album-fetch": "Fetch split photos (album pages)",
    "recheck-reviews-dry": "Review tab: re-check cards made under older rules (dry run)",
    "recheck-reviews": "Review tab: re-check cards made under older rules",
    "recheck-conflicts-dry": "Conflicts tab: re-check cards made under older rules (dry run)",
    "recheck-conflicts": "Conflicts tab: re-check cards made under older rules",
    "ss-fix-boxes-dry": "ScanSplitter: move ImagePipe's boxes onto their photos (dry run)",
    "ss-fix-boxes": "ScanSplitter: move ImagePipe's boxes onto their photos",
    "album-faces-dry": "Album photos: place named faces again (dry run)",
    "album-faces": "Album photos: place named faces again",
    "ss-cleanup-dry": "ScanSplitter: delete finished ImagePipe projects (dry run)",
    "ss-cleanup": "ScanSplitter: delete finished ImagePipe projects",
    "phase2-find": "Phase 2: find photos and make batches",
    "phase2-run": "Phase 2: run batches (stages 1, 2, 4)",
    "phase2-ready-check": "Phase 2: ready check",
    "phase2-recheck-dry": "Phase 2: recheck pixel duplicates (dry run)",
    "phase2-recheck": "Phase 2: recheck pixel duplicates (moves files)",
    "phase2-tidy-names-dry": "Tidy excluded file names (dry run)",
    "phase2-tidy-names": "Tidy excluded file names (renames files)",
}


def build_argv(job: str, opts: dict) -> list[str]:
    src = str(opts.get("source") or "").strip()
    if job == "catalogue":
        argv = ["catalogue"] + (["--source", src] if src else [])
        return argv + (["--retry-errors"] if opts.get("retry_errors") else [])
    if job in ("report", "export-csv"):
        return [job] + (["--source", src] if src else [])
    if job == "notify-test":
        return ["notify-test"]
    if job == "triage-scan":
        reread = str(opts.get("reread") or "").strip()
        flag = {"problems": ["--reread-problems"], "all": ["--reread-all"]}.get(reread, [])
        if reread == "ext":
            from imagepipe.triage.scan import parse_exts

            exts = parse_exts(str(opts.get("reread_ext") or ""))
            if not exts:
                raise ValueError("Type the file types to re-read, e.g. eml")
            flag = ["--reread-ext", ",".join(exts)]
        return ["triage", "scan"] + (["--source", src] if src else []) + flag
    if job == "triage-plan":
        return ["triage", "plan"]
    if job == "triage-apply":
        limit = str(opts.get("limit") or "").strip()
        if limit and not limit.isdigit():
            raise ValueError("Limit must be a whole number")
        return ["triage", "apply"] + (["--limit", limit] if limit else [])
    if job == "triage-export-csv":
        return ["triage", "export-csv"]
    if job in ("triage-reprocess-dry", "triage-reprocess"):
        project = str(opts.get("project") or "").strip()
        if not project or not all(c.isalnum() or c in "-_" for c in project):
            raise ValueError("Choose a ScanSplitter project first")
        return ["triage", "reprocess-pdfs", "--project", project] + (["--dry-run"] if job.endswith("-dry") else [])
    if job == "triage-dedupe-dry":
        return ["triage", "dedupe", "--dry-run"]
    if job == "triage-dedupe":
        return ["triage", "dedupe"]
    if job == "triage-check-pdfs":
        limit = str(opts.get("limit") or "").strip()
        if limit and not (limit.isdigit() and int(limit) > 0):
            raise ValueError("Limit must be a whole number above 0")
        return ["triage", "check-pdfs"] + (["--limit", limit] if limit else [])
    if job in ("ppexport-dry", "ppexport"):
        limit = str(opts.get("limit") or "").strip()
        if limit and not (limit.isdigit() and int(limit) > 0):
            raise ValueError("Limit must be a whole number above 0")
        return ["photoprism-export"] + (["--dry-run"] if job == "ppexport-dry" else []) + \
            (["--limit", limit] if limit else [])
    if job in ("phase4-geotest",):
        return ["phase4", "geotest"]
    if job in ("phase3-dry", "phase3-run", "phase4-dry", "phase4-run"):
        ph = job.split("-")[0]
        argv = [ph, "run"] + (["--dry-run"] if job.endswith("-dry") else [])
        batch = str(opts.get("batch") or "").strip()
        if batch:
            if not all(c.isalnum() or c == "-" for c in batch):
                raise ValueError("A batch name has only letters, digits and hyphens")
            return argv + ["--batch", batch]
        count = str(opts.get("count") or "").strip().lower()
        if count == "all":
            return argv + ["--all"]
        if count and not (count.isdigit() and int(count) > 0):
            raise ValueError("Number of batches must be a whole number above 0, or 'all'")
        return argv + (["--count", count] if count else [])
    if job in ("process-reviews", "process-conflicts"):
        argv = ["phase3", "process", "--scope", job.split("-", 1)[1]]
        batch = str(opts.get("batch") or "").strip()
        if batch:
            if not all(c.isalnum() or c == "-" for c in batch):
                raise ValueError("A batch name has only letters, digits and hyphens")
            argv += ["--batch", batch]
        field = str(opts.get("field") or "").strip()
        if field:
            if field not in ("date", "gps", "write"):
                raise ValueError("Unknown conflict kind")
            argv += ["--field", field]
        return argv
    if job == "album-fetch":
        return ["phase3", "fetch-albums"]
    if job in ("recheck-reviews-dry", "recheck-reviews", "recheck-conflicts-dry", "recheck-conflicts"):
        return ["phase3", "recheck", "--scope", job.split("-")[1]] + (["--dry-run"] if job.endswith("-dry") else [])
    if job in ("ss-fix-boxes-dry", "ss-fix-boxes"):
        return ["scansplitter-fix-boxes"] + (["--dry-run"] if job.endswith("-dry") else [])
    if job in ("album-faces-dry", "album-faces"):
        return ["phase3", "replace-album-faces"] + (["--dry-run"] if job.endswith("-dry") else [])
    if job in ("ss-cleanup-dry", "ss-cleanup"):
        return ["scansplitter-cleanup"] + (["--dry-run"] if job.endswith("-dry") else [])
    if job in ("phase2-tidy-names-dry", "phase2-tidy-names"):
        return ["phase2", "tidy-excluded-names"] + (["--dry-run"] if job.endswith("-dry") else [])
    if job in ("phase2-recheck-dry", "phase2-recheck"):
        return ["phase2", "recheck-pixel-dups"] + (["--dry-run"] if job == "phase2-recheck-dry" else [])
    if job == "phase2-run":
        count = str(opts.get("count") or "").strip().lower()
        if count == "all":
            return ["phase2", "run", "--all"]
        if count and count != "1":
            if not (count.isdigit() and int(count) > 0):
                raise ValueError("Number of batches must be a whole number above 0, or 'all'")
            return ["phase2", "run", "--count", count]
    batch = str(opts.get("batch") or "").strip()
    if batch and not all(c.isalnum() or c == "-" for c in batch):
        raise ValueError("A batch name has only letters, digits and hyphens, e.g. 2015-06 or undated-001")
    if job == "phase2-find":
        return ["phase2", "run", "--find-only"]
    if job == "phase2-run":
        return ["phase2", "run"] + (["--batch", batch] if batch else [])
    if job == "phase2-ready-check":
        return ["phase2", "ready-check"] + (["--batch", batch] if batch else [])
    raise ValueError(f"Unknown job '{job}'")



REPORT_SUFFIXES = (".md", ".csv", ".log", ".txt")
IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png")  # working copies from `imagepipe layered render`

ACTIVE = ("running", "paused", "stopping")  # a job in any of these blocks starting another

class JobRunner:
    """Runs one imagepipe command at a time and keeps its output."""

    def __init__(self, config_path: Path, log_dir_fn):
        self.config_path = config_path
        self.log_dir_fn = log_dir_fn
        self.lock = threading.Lock()
        self.job: dict | None = None
        self.history: collections.deque = collections.deque(maxlen=25)
        self.proc: subprocess.Popen | None = None
        self.seq = 0

    def snapshot(self, since: int = 0) -> dict:
        with self.lock:
            job = self.job
            if job is None:
                return {"job": None, "history": list(self.history)}
            lines = job["lines"][since:] if since <= len(job["lines"]) else []
            if STARTING in job["progress"]:
                secs = int(time.monotonic() - job["t0"])
                job["progress"][STARTING] = (f"[{STARTING}] | {job['label']} | elapsed {secs // 3600:02d}:"
                                             f"{secs % 3600 // 60:02d}:{secs % 60:02d} | waiting for the first progress")
            return {
                "job": {k: job[k] for k in ("id", "kind", "label", "argv", "status", "started", "finished",
                                            "returncode")}
                | {"progress": list(job["progress"].values()),
                   "progress_rows": [r for r in map(parse_line, job["progress"].values()) if r],
                   "lines": lines, "line_count": len(job["lines"])},
                "history": list(self.history),
            }

    def start(self, kind: str, opts: dict) -> dict:
        argv = build_argv(kind, opts)
        with self.lock:
            if self.job is not None and self.job["status"] in ACTIVE:
                raise RuntimeError("A job is already running. Wait for it or stop it first.")
            self.seq += 1
            job_id = f"{datetime.now():%Y%m%d-%H%M%S}-{self.seq}"
            env = dict(os.environ, PYTHONUNBUFFERED="1", IMAGEPIPE_PROGRESS_INTERVAL="1", IMAGEPIPE_WEB_JOB="1")
            cmd = [sys.executable, "-m", "imagepipe", "-c", str(self.config_path), *argv]
            # its own process group, so pause/resume reach the job's worker processes and exiftool too
            self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env,
                                         start_new_session=True)
            self.job = {"id": job_id, "kind": kind, "label": JOBS.get(kind, kind), "argv": argv,
                        "status": "running", "started": datetime.now().isoformat(timespec="seconds"),
                        "finished": None, "returncode": None, "lines": [],
                        "progress": collections.OrderedDict(), "t0": time.monotonic()}
            # something to show the moment the button is clicked, until the job's own progress starts
            self.job["progress"][STARTING] = ""
        threading.Thread(target=self._pump, args=(self.proc, self.job), daemon=True).start()
        return {"id": job_id}

    def stop(self) -> None:
        with self.lock:
            if self.proc is not None and self.job and self.job["status"] in ("running", "paused"):
                self.proc.send_signal(signal.SIGINT)  # the same as Ctrl+C: stops cleanly, keeps what is done
                if self.job["status"] == "paused":
                    self._signal_group(signal.SIGCONT)  # a paused job must run again to stop cleanly
                    self.job["lines"].append(f"--- resumed to stop at {datetime.now():%H:%M:%S} ---")
                self.job["status"] = "stopping"

    def _signal_group(self, sig) -> None:
        try:
            os.killpg(os.getpgid(self.proc.pid), sig)
        except ProcessLookupError:
            pass

    def pause(self) -> None:
        """Freeze the job (and its workers) where it is. Nothing is lost; resume carries on."""
        with self.lock:
            if self.proc is None or not self.job or self.job["status"] != "running":
                raise RuntimeError("No running job to pause.")
            self._signal_group(signal.SIGSTOP)
            self.job["status"] = "paused"
            self.job["lines"].append(f"--- paused at {datetime.now():%H:%M:%S} ---")

    def resume(self) -> None:
        with self.lock:
            if self.proc is None or not self.job or self.job["status"] != "paused":
                raise RuntimeError("No paused job to resume.")
            self._signal_group(signal.SIGCONT)
            self.job["status"] = "running"
            self.job["lines"].append(f"--- resumed at {datetime.now():%H:%M:%S} ---")

    def _pump(self, proc: subprocess.Popen, job: dict) -> None:
        buf = b""
        while True:
            chunk = proc.stdout.read1(65536) if hasattr(proc.stdout, "read1") else proc.stdout.read(4096)
            if not chunk:
                break
            buf += chunk
            while True:
                cut = min((i for i in (buf.find(b"\n"), buf.find(b"\r")) if i != -1), default=-1)
                if cut == -1:
                    break
                line, buf = buf[:cut], buf[cut + 1:]
                # strip only spaces/tabs/CR: str.rstrip() would also remove FINAL_MARK (\x1e counts as space)
                self._line(job, line.decode("utf-8", "replace").replace("\x1b[2K", "").rstrip(" \t\r"))
        if buf:
            self._line(job, buf.decode("utf-8", "replace").rstrip(" \t\r"))
        rc = proc.wait()
        with self.lock:
            # the last value of each progress bar goes into the log
            job["progress"].pop(STARTING, None)
            job["lines"].extend(v for k, v in job["progress"].items() if k not in job.get("logged", set()))
            job["returncode"] = rc
            job["status"] = {0: "finished", 130: "interrupted"}.get(rc, "failed")
            job["finished"] = datetime.now().isoformat(timespec="seconds")
            self.history.appendleft({k: job[k] for k in ("id", "label", "argv", "status", "started", "finished",
                                                         "returncode")})
            lines = list(job["lines"])
        try:
            log_dir = self.log_dir_fn()
            log_dir.mkdir(parents=True, exist_ok=True)
            (log_dir / f"ui-job-{job['id']}.log").write_text(
                f"$ imagepipe {' '.join(job['argv'])}\n" + "\n".join(lines) + "\n", encoding="utf-8")
        except Exception:
            pass

    def _line(self, job: dict, line: str) -> None:
        if not line:
            return
        with self.lock:
            final = line.endswith(FINAL_MARK)
            line = line.rstrip(FINAL_MARK)
            if line.startswith("[") and "]" in line:
                label = line[1:line.index("]")]
                prog = job["progress"]
                prog.pop(STARTING, None)
                logged = job.setdefault("logged", set())
                if label not in prog and prog:
                    # a new progress bar: the earlier ones are finished - keep their last line in the log
                    job["lines"].extend(v for k, v in prog.items() if k not in logged)
                    prog.clear()
                    logged.clear()
                prog[label] = line
                if final:  # a finished bar goes into the log now, so later lines come after it (it stays shown)
                    job["lines"].append(line)
                    logged.add(label)
            else:
                job["lines"].append(line)
                if len(job["lines"]) > 5000:
                    del job["lines"][:1000]


STARTING = "Starting"


class App:
    def __init__(self, config_path: Path):
        self.config_path = Path(config_path)
        self.runner = JobRunner(self.config_path, self._log_dir)

    # -- config ----------------------------------------------------------------
    def cfg(self):
        return load_config(self.config_path)

    def _log_dir(self) -> Path:
        try:
            return self.cfg().log_dir
        except Exception:
            return Path(tempfile.gettempdir())

    def raw_config(self) -> str:
        return self.config_path.read_text(encoding="utf-8") if self.config_path.is_file() else ""

    def schema(self) -> list:
        """The settings form, with the Endpoints choices filled from the categories and folders (#119)."""
        import copy

        from imagepipe import endpoints

        out = copy.deepcopy(SCHEMA)
        try:
            cfg = self.cfg()
        except Exception:  # noqa: BLE001 - a config that doesn't load: the form still opens
            return out
        if cfg.triage is None:
            return out
        for sec in out:
            if sec["section"] == "endpoints":
                f = sec["fields"][0]
                f["choices"] = [e.key for e in endpoints.all_endpoints(cfg)]
                f["default"] = endpoints.default_move_list(cfg)
        return out

    def save_config_text(self, text: str) -> dict:
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            return {"ok": False, "error": f"Not valid YAML: {exc}"}
        if not isinstance(data, dict):
            return {"ok": False, "error": "The config must be a mapping"}
        old_prefix = str(self.config_data().get("id_prefix") or "IP").strip()
        new_prefix = str(data.get("id_prefix") or "IP").strip()
        if new_prefix != old_prefix:  # the old prefix stays recognised
            earlier = [p for p in (data.get("id_prefixes_earlier") or []) if isinstance(p, str)]
            if old_prefix not in earlier and old_prefix != "IP":
                earlier.append(old_prefix)
                data["id_prefixes_earlier"] = earlier
                text = "# Saved by the ImagePipe web UI. The previous file is kept as a .bak copy.\n" + \
                    yaml.safe_dump(data, sort_keys=False, allow_unicode=True, default_flow_style=False)
        folder = self.config_path.parent
        if not os.access(folder, os.W_OK):
            return {"ok": False, "error": f"The config folder {folder} is read-only. Mount it read-write to save."}
        fd, tmp = tempfile.mkstemp(prefix=".imagepipe-", suffix=".yml", dir=folder)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
            try:
                load_config(tmp)
            except ConfigError as exc:
                return {"ok": False, "error": str(exc)}
            backup = None
            if self.config_path.exists():
                backup = folder / f"{self.config_path.name}.bak-{datetime.now():%Y%m%d-%H%M%S}"
                backup.write_bytes(self.config_path.read_bytes())
            os.replace(tmp, self.config_path)
            tmp = None
            return {"ok": True, "backup": str(backup) if backup else None}
        finally:
            if tmp and os.path.exists(tmp):
                os.unlink(tmp)

    def save_config_data(self, data: dict) -> dict:
        # The old triage folders (before 0.4) aren't in the form but `triage relocate` needs them
        old = (self.config_data().get("triage") or {}) if isinstance(data.get("triage"), dict) else {}
        for key in ("destinations", "work_dir"):
            if key in old and key not in data["triage"]:
                data["triage"][key] = old[key]
        text = "# Saved by the ImagePipe web UI. The previous file is kept as a .bak copy.\n"
        text += yaml.safe_dump(data, sort_keys=False, allow_unicode=True, default_flow_style=False)
        return self.save_config_text(text)

    def config_data(self) -> dict:
        try:
            data = yaml.safe_load(self.raw_config()) or {}
            return data if isinstance(data, dict) else {}
        except yaml.YAMLError:
            return {}

    # -- info ------------------------------------------------------------------
    def meta(self) -> dict:
        out = {"version": __version__, "config_path": str(self.config_path),
               "config_writable": os.access(self.config_path.parent, os.W_OK), "jobs": JOBS,
               "sources": [], "triage_sources": [], "config_error": None, "planned": None,
               "env": {FILESTACK_ENV: os.environ.get(FILESTACK_ENV, "")}}
        try:
            cfg = self.cfg()
            out["sources"] = [s.name for s in cfg.sources]
            out["phase2_enabled"] = bool(cfg.phase2 and cfg.phase2.enabled)
            out["conflicts_pending"] = self.conflicts_pending()
            if cfg.triage:
                out["triage_sources"] = [s.name for s in cfg.triage.sources]
                db = self._triage_db()
                if db is not None:
                    with db:
                        row = db.execute("SELECT COUNT(*), COALESCE(SUM(size), 0) FROM files WHERE status='planned'"
                                         ).fetchone()
                        out["planned"] = {"files": row[0], "bytes": row[1]}
        except ConfigError as exc:
            out["config_error"] = str(exc)
        return out

    # -- phase 2: conflicts ------------------------------------------------------
    def _manifest_ro(self) -> sqlite3.Connection | None:
        cfg = self.cfg()
        if not cfg.manifest.is_file():
            return None
        db = sqlite3.connect(f"file:{cfg.manifest}?mode=ro", uri=True, timeout=30)
        db.row_factory = sqlite3.Row
        return db

    def _seed_write_failures(self) -> None:
        """Photos left in 'error' by a failed ID write (before 0.9.1) go on the Conflicts tab, once per start."""
        if getattr(self, "_write_seeded", False):
            return
        self._write_seeded = True
        cfg = self.cfg()
        if not cfg.manifest.is_file():
            return
        from imagepipe.manifest import Manifest
        from imagepipe.phase2 import conflicts as cf

        try:
            m = Manifest(cfg.manifest, cfg.tz)
            try:
                cf.seed_write(m)
            finally:
                m.close()
        except Exception:  # noqa: BLE001 - a manifest without phase 2 tables yet, or busy: try at the next start
            log.debug("write-failure seeding skipped", exc_info=True)

    def conflicts_pending(self) -> int:
        self._seed_write_failures()
        try:
            db = self._manifest_ro()
            if db is None:
                return 0
            with db:
                return db.execute("SELECT COUNT(*) FROM conflicts WHERE status='pending'").fetchone()[0]
        except sqlite3.Error:  # no conflicts table yet (manifest from before 0.5)
            return 0

    def conflicts(self, q: dict) -> dict:
        from imagepipe.phase2 import conflicts as cf

        try:
            db = self._manifest_ro()
            if db is None:
                return {"rows": [], "total": 0, "pending": {}}
            with db:
                from imagepipe.phase3.recheck import outdated_count

                res = cf.listing(db, q.get("status") or "pending", q.get("field") or "",
                                 min(int(q.get("limit") or 25), 200), int(q.get("offset") or 0),
                                 q.get("batch") or "", q.get("undecided") in ("1", "true"))
                res["outdated"] = outdated_count(db, "conflicts")
                return res
        except sqlite3.OperationalError:
            return {"rows": [], "total": 0, "pending": {}}

    def resolve_conflict(self, body: dict) -> dict:
        from imagepipe.manifest import Manifest
        from imagepipe.phase2 import conflicts as cf
        from imagepipe.phase2.meta import Tools

        cfg = self.cfg()
        cid, choice, similar = int(body.get("id")), str(body.get("choice") or ""), bool(body.get("apply_similar"))
        m = Manifest(cfg.manifest, cfg.tz)
        try:
            row = m.db.execute("SELECT field FROM conflicts WHERE id=?", (cid,)).fetchone()
        finally:
            m.close()
        if row is not None and row[0] == "write":  # a photo whose ID couldn't be written: phase 2 acts on it
            from imagepipe.phase2.run import resolve_write

            job = self.runner.job
            if job is not None and job["status"] in ACTIVE:
                raise RuntimeError("A job is running. Wait for it to finish (or stop it) before moving files.")
            return resolve_write(cfg, cid, choice, similar)
        m = Manifest(cfg.manifest, cfg.tz)
        tools = Tools()
        try:
            return cf.resolve(m, tools, cid, choice, similar)
        finally:
            tools.close()
            m.close()

    def pdf_thumb(self, card_id: int, size: int = 360) -> bytes | None:
        """The first page of a PDF waiting on the Review tab (#125), as a small JPEG."""
        import io
        import json as _json

        from PIL import Image

        db = self._manifest_ro()
        if db is None:
            return None
        with db:
            try:
                r = db.execute("SELECT detail FROM reviews WHERE id=? AND kind='pdf'", (card_id,)).fetchone()
            except sqlite3.Error:
                return None
        path = (_json.loads(r[0] or "{}").get("path") if r else None) or ""
        if not path or not os.path.isfile(path):
            return None
        try:
            res = subprocess.run(["pdftoppm", "-f", "1", "-l", "1", "-jpeg", "-scale-to", str(size), path],
                                 capture_output=True, timeout=120)
            if not res.stdout:
                return None
            with Image.open(io.BytesIO(res.stdout)) as im:
                buf = io.BytesIO()
                im.convert("RGB").save(buf, "JPEG", quality=80)
                return buf.getvalue()
        except (OSError, subprocess.SubprocessError, Exception):  # noqa: BLE001
            return None

    def thumb(self, file_id: int, size: int = 360) -> bytes | None:
        """A small JPEG of a manifest file (Conflicts and Review tabs; size 1080 for the enlarged view)."""
        import io

        from PIL import Image

        from imagepipe import metadata  # noqa: F401 - HEIF support
        from imagepipe.phase2.meta import is_raw

        db = self._manifest_ro()
        if db is None:
            return None
        with db:
            r = db.execute("SELECT current_path FROM files WHERE id=?", (file_id,)).fetchone()
        if r is None or not r[0] or not os.path.isfile(r[0]):
            return None
        src = r[0]
        if is_raw(src):  # the JPEG preview inside the RAW
            res = subprocess.run(["exiftool", "-b", "-PreviewImage", src], capture_output=True, timeout=60)
            if not res.stdout:
                res = subprocess.run(["exiftool", "-b", "-JpgFromRaw", src], capture_output=True, timeout=60)
            if not res.stdout:
                return None
            src = io.BytesIO(res.stdout)
        try:
            with Image.open(src) as im:
                im.thumbnail((size, size))
                buf = io.BytesIO()
                im.convert("RGB").save(buf, "JPEG", quality=80)
                return buf.getvalue()
        except Exception:  # noqa: BLE001
            return None

    def status_text(self) -> str:
        parts = []
        for argv in (["status"], ["triage", "status"], ["phase2", "status"]):
            try:
                res = subprocess.run([sys.executable, "-m", "imagepipe", "-c", str(self.config_path), *argv],
                                     capture_output=True, text=True, timeout=120)
                parts.append((res.stdout + res.stderr).strip())
            except subprocess.TimeoutExpired:
                parts.append(f"({' '.join(argv)} took too long)")
        return "\n\n".join(p for p in parts if p)

    def pipeline_files(self, q: str, offset: int = 0, limit: int = 50) -> dict:
        """Files inside ImagePipe's flow (#136) - by pipeline ID, current or first name, or part of a path. Read-only:
        where each is now, its stage, what it waits on."""
        q = (q or "").strip()
        if not q:
            return {"rows": [], "total": 0}
        db = self._manifest_ro()
        if db is None:
            return {"rows": [], "total": 0}
        with db:
            have = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            like = f"%{q}%"
            where = ("(f.pipeline_id = ? OR f.current_path LIKE ? OR f.rel_path LIKE ? OR EXISTS (SELECT 1 FROM copies c "
                     "WHERE c.file_id=f.id AND c.original_path LIKE ?))")
            params = [q.upper().rsplit(".", 1)[0], like, like, like]
            total = db.execute(f"SELECT COUNT(*) FROM files f WHERE {where}", params).fetchone()[0]
            rows = db.execute(f"SELECT f.* FROM files f WHERE {where} ORDER BY f.id LIMIT ? OFFSET ?",
                              params + [max(1, min(limit, 200)), max(0, offset)]).fetchall()
            out = []
            for f in rows:
                keys = f.keys()
                orig = db.execute("SELECT original_path FROM copies WHERE file_id=? ORDER BY id LIMIT 1",
                                  (f["id"],)).fetchone()
                stage = f["status"] or ""
                if stage == "excluded":
                    stage = f"excluded ({f['excluded_reason'] or '?'})" if "excluded_reason" in keys else "excluded"
                elif f["batch"]:
                    done = ["phase 2"]
                    for t, label in (("p3_batches", "phase 3"), ("p4_batches", "phase 4")):
                        if t in have and db.execute(f"SELECT 1 FROM {t} WHERE name=? AND status='done'",
                                                    (f["batch"],)).fetchone():
                            done.append(label)
                    stage = f"{stage} - batch {f['batch']}, done: {', '.join(done)}"
                waits = []
                if "reviews" in have:
                    k = db.execute("SELECT COUNT(*) FROM reviews WHERE status='pending' AND (file_id=? OR other_id=?)",
                                   (f["id"], f["id"])).fetchone()[0]
                    if k:
                        waits.append(f"{k} Review card(s)")
                if "conflicts" in have:
                    k = db.execute("SELECT COUNT(*) FROM conflicts WHERE status='pending' AND file_id=?",
                                   (f["id"],)).fetchone()[0]
                    if k:
                        waits.append(f"{k} Conflicts card(s)")
                path = f["current_path"] or ""
                out.append({"id": f["id"], "pipeline_id": f["pipeline_id"], "name": os.path.basename(path),
                            "path": path, "stage": stage, "waits": ", ".join(waits),
                            "original": orig[0] if orig else "", "size": f["size"] if "size" in keys else None,
                            "date": f["date_taken"] if "date_taken" in keys else None})
            return {"rows": out, "total": total}

    def ready(self) -> dict:
        """What each Run tab step has waiting (#139): {step: text}. Read-only; never fails the page."""
        out: dict[str, str] = {}

        def n(v) -> str:
            return f"{int(v or 0):,}"

        def tables(db) -> set:
            return {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}

        try:
            tdb = self._triage_db()
        except (ConfigError, sqlite3.Error):
            tdb = None
        if tdb is not None:
            with tdb:
                try:
                    st = dict(tdb.execute("SELECT status, COUNT(*) FROM files WHERE status IN ('catalogued', "
                                          "'planned', 'changed', 'error') GROUP BY status").fetchall())
                    pdf = 0
                    if "pdf_checks" in tables(tdb):
                        pdf = tdb.execute("SELECT COUNT(*) FROM pdf_checks WHERE state IN ('waiting-review', "
                                          "'checking')").fetchone()[0]
                    out["triage"] = (f"Ready: {n(st.get('catalogued'))} files to plan, {n(st.get('planned'))} "
                                     f"planned to move" + (f", {n(st.get('changed'))} changed" if st.get("changed")
                                                           else "") +
                                     (f", {n(st.get('error'))} in error" if st.get("error") else "") +
                                     (f"; {n(pdf)} photo PDFs waiting in ScanSplitter" if pdf else ""))
                except sqlite3.Error:
                    pass
        try:
            db = self._manifest_ro()
        except (ConfigError, sqlite3.Error):
            db = None
        if db is None:
            return out
        with db:
            try:
                have = tables(db)
                w = db.execute("SELECT COUNT(*) FROM files WHERE status='waiting'").fetchone()[0]
                planned = db.execute("SELECT COUNT(*), COALESCE(SUM(files), 0) FROM batches WHERE status IN "
                                     "('planned', 'processing')").fetchone()
                out["phase2"] = f"Ready: {n(w)} photos found and waiting" + (
                    f" ({n(planned[0])} batches planned)" if planned[0] else "")
                if "p3_batches" in have:
                    r3 = db.execute(
                        "SELECT COUNT(*), COALESCE(SUM(b.files), 0) FROM batches b LEFT JOIN p3_batches p ON "
                        "p.name=b.name WHERE b.status='processed' AND COALESCE(p.status, '') != 'done'").fetchone()
                else:
                    r3 = db.execute("SELECT COUNT(*), COALESCE(SUM(files), 0) FROM batches WHERE status='processed'"
                                    ).fetchone()
                extra3 = []
                if "reviews" in have:
                    extra3.append(f"{n(db.execute("SELECT COUNT(*) FROM reviews WHERE status='pending'").fetchone()[0])}"
                                  " Review cards waiting")
                if "album_splits" in have:
                    a = db.execute("SELECT COUNT(*) FROM album_splits WHERE status='sent'").fetchone()[0]
                    if a:
                        extra3.append(f"{n(a)} album pages waiting in ScanSplitter")
                out["phase3"] = f"Ready: {n(r3[0])} batches, {n(r3[1])} photos" + (
                    "; " + ", ".join(extra3) if extra3 else "")
                if "p3_batches" in have:
                    done4 = "p4_batches" in have
                    r4 = db.execute(
                        "SELECT COUNT(*), COALESCE(SUM((SELECT COUNT(*) FROM files f WHERE f.batch=p.name AND "
                        "f.status IN ('processed', 'pending-conflict'))), 0) FROM p3_batches p " +
                        ("LEFT JOIN p4_batches q ON q.name=p.name WHERE p.status='done' AND COALESCE(q.status, '') "
                         "!= 'done'" if done4 else "WHERE p.status='done'")).fetchone()
                    c = db.execute("SELECT COUNT(*) FROM conflicts WHERE status='pending'").fetchone()[0] \
                        if "conflicts" in have else 0
                    out["phase4"] = f"Ready: {n(r4[0])} batches, {n(r4[1])} photos" + (
                        f"; {n(c)} Conflicts cards waiting" if c else "")
            except sqlite3.Error:
                pass
        return out

    def _triage_db(self) -> sqlite3.Connection | None:
        cfg = self.cfg()
        if not cfg.triage or not cfg.triage.database.is_file():
            return None
        db = sqlite3.connect(f"file:{cfg.triage.database}?mode=ro", uri=True, timeout=30)
        db.row_factory = sqlite3.Row
        return db

    def plan_rows(self, q: dict) -> dict:
        db = self._triage_db()
        if db is None:
            return {"rows": [], "total": 0, "facets": []}
        where, params = ["f.status='planned'"], []
        if q.get("bucket"):
            where.append("f.bucket=?")
            params.append(q["bucket"])
        if q.get("rule"):
            where.append("f.rule=?")
            params.append(q["rule"])
        if q.get("q"):
            where.append("(f.origin LIKE ? OR f.dest_path LIKE ?)")
            params += [f"%{q['q']}%"] * 2
        w = " AND ".join(where)
        limit, offset = min(int(q.get("limit") or 200), 1000), int(q.get("offset") or 0)
        with db:
            total = db.execute(f"SELECT COUNT(*) FROM files f WHERE {w}", params).fetchone()[0]
            rows = db.execute(f"""
                SELECT f.triage_id, f.origin, f.kind, f.size, f.bucket, f.rule, f.name_date, f.date_source,
                       f.smartname, f.smartname_source, f.dest_path, p.triage_id AS companion_of
                FROM files f LEFT JOIN files p ON p.id = f.companion_of
                WHERE {w} ORDER BY f.source, f.logical_path LIMIT ? OFFSET ?""", (*params, limit, offset)).fetchall()
            facets = db.execute("SELECT bucket, rule, COUNT(*) AS n FROM files WHERE status='planned' "
                                "GROUP BY bucket, rule ORDER BY bucket, n DESC").fetchall()
        return {"rows": [dict(r) for r in rows], "total": total, "facets": [dict(r) for r in facets]}

    def action_rows(self, q: dict) -> dict:
        db = self._triage_db()
        if db is None:
            return {"rows": [], "total": 0, "kinds": []}
        where, params = ["1=1"], []
        if q.get("action"):
            where.append("action=?")
            params.append(q["action"])
        if q.get("q"):
            where.append("(from_path LIKE ? OR to_path LIKE ? OR triage_id LIKE ? OR detail LIKE ?)")
            params += [f"%{q['q']}%"] * 4
        w = " AND ".join(where)
        limit, offset = min(int(q.get("limit") or 200), 1000), int(q.get("offset") or 0)
        with db:
            total = db.execute(f"SELECT COUNT(*) FROM actions WHERE {w}", params).fetchone()[0]
            rows = db.execute(f"SELECT ts, triage_id, action, from_path, to_path, rule, detail FROM actions "
                              f"WHERE {w} ORDER BY id DESC LIMIT ? OFFSET ?", (*params, limit, offset)).fetchall()
            kinds = [r[0] for r in db.execute("SELECT DISTINCT action FROM actions ORDER BY action")]
        return {"rows": [dict(r) for r in rows], "total": total, "kinds": kinds}

    def report_roots(self) -> list[Path]:
        cfg = self.cfg()
        roots = [cfg.reports_dir, cfg.log_dir]
        if cfg.triage:
            roots += [cfg.triage.reports_dir, cfg.triage.log_dir]
        out = []
        for r in roots:
            if r not in out:
                out.append(r)
        return out

    def reports(self, limit: int | None = 300) -> list[dict]:
        files = []
        for root in self.report_roots():
            if not root.is_dir():
                continue
            for p in root.rglob("*"):
                if p.is_file() and p.suffix.lower() in REPORT_SUFFIXES + IMAGE_SUFFIXES:
                    st = p.stat()
                    files.append({"path": str(p), "name": str(p.relative_to(root)), "root": str(root),
                                  "size": st.st_size, "mtime": st.st_mtime,
                                  "protected": p.name in self.PROTECTED_NAMES,
                                  "image": p.suffix.lower() in IMAGE_SUFFIXES})
        files.sort(key=lambda f: f["mtime"], reverse=True)
        return files if limit is None else files[:limit]

    PROTECTED_NAMES = {"actions.csv"}  # the audit trail; never deleted from the Reports tab

    def delete_reports(self, paths: list[str] | None = None, everything: bool = False) -> dict:
        """Delete listed logs/reports - the given ones, or all of them. Returns counts."""
        job = self.runner.job
        if job is not None and job["status"] in ACTIVE:
            raise RuntimeError("A job is running. Wait for it to finish before deleting logs.")
        if everything:
            targets = [f["path"] for f in self.reports(limit=None)]
        else:
            targets = list(paths or [])
        deleted, skipped, freed = 0, [], 0
        for path in targets:
            p = self.allowed_file(path)
            if p is None:
                skipped.append({"path": path, "why": "not a log or report"})
                continue
            if p.name in self.PROTECTED_NAMES:
                skipped.append({"path": str(p), "why": "audit trail - kept"})
                continue
            size = p.stat().st_size
            p.unlink()
            deleted += 1
            freed += size
        # remove folders left empty (e.g. plan-<time>/), never the roots themselves
        for root in self.report_roots():
            if not root.is_dir():
                continue
            for d in sorted((x for x in root.rglob("*") if x.is_dir()), key=lambda x: len(x.parts), reverse=True):
                try:
                    d.rmdir()
                except OSError:
                    pass
        return {"ok": True, "deleted": deleted, "freed": freed, "skipped": skipped}

    def allowed_file(self, path: str) -> Path | None:
        p = Path(os.path.realpath(path))
        for root in self.report_roots():
            r = os.path.realpath(root)
            if str(p).startswith(r + os.sep) and p.is_file():
                return p
        return None


# ---------------------------------------------------------------- HTTP
def make_handler(app: App):
    static = resources.files("imagepipe.web") / "static"

    class Handler(BaseHTTPRequestHandler):
        server_version = f"ImagePipe/{__version__}"

        def log_message(self, fmt, *args):  # keep the container log quiet
            pass

        def _json(self, obj, status=HTTPStatus.OK):
            body = json.dumps(obj, default=str).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            if n > 10 << 20:
                raise ValueError("request too large")
            return json.loads(self.rfile.read(n) or b"{}")

        def _error(self, exc: Exception, status=HTTPStatus.BAD_REQUEST):
            self._json({"ok": False, "error": str(exc)}, status)

        def do_GET(self):
            url = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            try:
                if url.path in ("/", "/index.html"):
                    body = (static / "index.html").read_bytes()
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif url.path == "/api/meta":
                    self._json(app.meta())
                elif url.path == "/api/schema":
                    self._json(app.schema())
                elif url.path == "/api/config":
                    self._json({"data": app.config_data(), "raw": app.raw_config()})
                elif url.path == "/api/job":
                    self._json(app.runner.snapshot(int(q.get("since") or 0)))
                elif url.path == "/api/pipeline-files":
                    self._json(app.pipeline_files(q.get("q") or "", int(q.get("offset") or 0),
                                                  int(q.get("limit") or 50)))
                elif url.path == "/api/ready":
                    self._json(app.ready())
                elif url.path == "/api/status":
                    self._json({"text": app.status_text()})
                elif url.path == "/api/plan":
                    self._json(app.plan_rows(q))
                elif url.path == "/api/actions":
                    self._json(app.action_rows(q))
                elif url.path == "/api/reports":
                    self._json(app.reports())
                elif url.path == "/api/files":
                    from imagepipe.triage import manual

                    cfg = app.cfg()
                    if cfg.triage is None:
                        return self._json({"error": "No triage section in the config"}, HTTPStatus.BAD_REQUEST)
                    if q.get("destinations"):
                        return self._json({"destinations": manual.destinations(cfg.triage)})
                    self._json(manual.search(cfg, q.get("q") or "", q.get("dest") or "",
                                             min(int(q.get("limit") or 100), 500), int(q.get("offset") or 0)))
                elif url.path == "/api/pdf-projects":
                    from imagepipe.triage.pdfcheck import projects

                    self._json({"projects": projects(app.cfg())})
                elif url.path == "/api/conflicts":
                    self._json(app.conflicts(q))
                elif url.path == "/api/reviews":
                    from imagepipe.phase3.run import list_reviews

                    self._json(list_reviews(app.cfg(), q.get("which") or "pending",
                                            min(int(q.get("limit") or 100), 500), int(q.get("offset") or 0),
                                            q.get("batch") or "", q.get("undecided") in ("1", "true")))
                elif url.path == "/api/decisions/status":
                    from imagepipe.phase3.decisions import status

                    self._json(status(app.cfg(), q.get("scope") or "", q.get("batch") or "", q.get("field") or "",
                                      int(q.get("page_size") or 25)))
                elif url.path == "/api/thumb":
                    size = {"1080": 1080, "2048": 2048}.get(q.get("size") or "", 360)
                    body = app.pdf_thumb(int(q.get("card") or 0), size) if q.get("card") else \
                        app.thumb(int(q.get("file_id") or 0), size)
                    if body is None:
                        return self._json({"error": "no picture"}, HTTPStatus.NOT_FOUND)
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "max-age=300")
                    self.end_headers()
                    self.wfile.write(body)
                elif url.path == "/api/file":
                    p = app.allowed_file(q.get("path", ""))
                    if p is None:
                        return self._json({"error": "not found"}, HTTPStatus.NOT_FOUND)
                    body = p.read_bytes()
                    self.send_response(HTTPStatus.OK)
                    ctype = "text/plain; charset=utf-8"
                    if p.suffix.lower() in IMAGE_SUFFIXES:  # renders: shown in the browser (#53)
                        ctype = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
                    if q.get("download"):
                        ctype = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
                        ascii_name = p.name.encode("ascii", "replace").decode().replace('"', "_")
                        self.send_header("Content-Disposition", f'attachment; filename="{ascii_name}"; '
                                                                f"filename*=UTF-8''{quote(p.name)}")
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self._json({"error": "not found"}, HTTPStatus.NOT_FOUND)
            except ConfigError as exc:
                self._error(exc)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as exc:
                self._error(exc, HTTPStatus.INTERNAL_SERVER_ERROR)

        def do_POST(self):
            url = urlparse(self.path)
            try:
                body = self._body()
                if url.path == "/api/job/start":
                    self._json({"ok": True, **app.runner.start(body.get("kind", ""), body.get("options") or {})})
                elif url.path == "/api/job/stop":
                    app.runner.stop()
                    self._json({"ok": True})
                elif url.path == "/api/job/pause":
                    app.runner.pause()
                    self._json({"ok": True})
                elif url.path == "/api/job/resume":
                    app.runner.resume()
                    self._json({"ok": True})
                elif url.path == "/api/config":
                    self._json(app.save_config_data(body.get("data") or {}))
                elif url.path == "/api/config/raw":
                    self._json(app.save_config_text(body.get("text") or ""))
                elif url.path == "/api/tools/test":
                    from imagepipe.tools import check

                    self._json(check(str(body.get("tool") or ""), body.get("values") or {}))
                elif url.path == "/api/files/move":
                    from imagepipe.triage import manual

                    job = app.runner.job
                    if job is not None and job["status"] in ACTIVE:
                        raise RuntimeError("A job is running. Wait for it to finish (or stop it) before moving files.")
                    self._json(manual.move_files(app.cfg(), [int(i) for i in body.get("ids") or []],
                                                 str(body.get("dest") or "")))
                elif url.path == "/api/decisions/save":
                    from imagepipe.phase3.decisions import save

                    self._json(save(app.cfg(), str(body.get("scope") or ""), list(body.get("items") or [])))
                elif url.path == "/api/reports/delete":
                    self._json(app.delete_reports(body.get("paths") or [], everything=bool(body.get("all"))))
                else:
                    self._json({"error": "not found"}, HTTPStatus.NOT_FOUND)
            except (RuntimeError, ValueError) as exc:
                self._error(exc)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as exc:
                self._error(exc, HTTPStatus.INTERNAL_SERVER_ERROR)

    return Handler


def _merge_cards_once(config_path: Path) -> None:
    """On start: waiting Review cards that share a photo become one card each (#129). Never stops the web UI."""
    try:
        from imagepipe.config import load_config
        from imagepipe.manifest import Manifest
        from imagepipe.phase3.decisions import merge_shared
        from imagepipe.phase3.run import p3_schema

        cfg = load_config(config_path)
        if not cfg.manifest.exists():
            return
        m = Manifest(cfg.manifest, cfg.tz)
        try:
            tables = {r[0] for r in m.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "conflicts" in tables:
                from imagepipe.manifest import ensure_choice_columns
                from imagepipe.phase2 import conflicts as cf

                ensure_choice_columns(m.db)
                st = cf.merge_waiting_cards(m)
                if st["merged"] or st["cleared"]:
                    print(f"Conflict cards: {st['merged']} merged into the card for the same photo, {st['cleared']} "
                          "card(s) with differing choices cleared to choose again", file=sys.stderr, flush=True)
            if "reviews" in tables:
                p3_schema(m.db)
                st = merge_shared(m.db, m.now())
                if st["merged"] or st["cleared"]:
                    print(f"Review cards: {st['merged']} merged into the card for the same pair, {st['cleared']} "
                          "card(s) with clashing choices cleared to choose again", file=sys.stderr, flush=True)
        finally:
            m.close()
    except Exception as exc:  # noqa: BLE001
        print(f"Review cards not merged on start: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)


def serve(config_path: Path, host: str = "0.0.0.0", port: int = 8020) -> int:
    _merge_cards_once(config_path)
    app = App(config_path)
    httpd = ThreadingHTTPServer((host, port), make_handler(app))
    httpd.daemon_threads = True
    print(f"ImagePipe web UI {__version__} on http://{host}:{port}/ (config: {config_path})", file=sys.stderr,
          flush=True)

    def _term(*_):
        app.runner.stop()
        time.sleep(0.5)
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _term)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0
