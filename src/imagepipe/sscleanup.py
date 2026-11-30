"""Delete finished ImagePipe projects from ScanSplitter, and send pages again when a project went early (#125).

ImagePipe makes ScanSplitter projects for album pages (phase 3, one per batch) and for photo PDFs (triage: Check
PDFs). A project is finished - and deleted when Settings > External tools > ScanSplitter > Delete finished ImagePipe
projects is on - only when:

1. every page in the project is approved in ScanSplitter,
2. every page has been fetched back into ImagePipe (album pages: split or no-photos, with a fetch time; PDFs: done,
   every page exported),
3. no page is in error, and
4. the wait (delete_after_days, default 30) has passed since the last fetch - so pages approved again and PDF
   Reprocess still work.

Any check failing keeps the project. Only the ScanSplitter project is deleted: photos and ImagePipe's records stay.

A project deleted in ScanSplitter during the wait isn't an error: the wait just ends. A project deleted before it
finished: its album pages and PDFs not fetched yet go back to the Review tab with a note, to send to ScanSplitter
again (into a new project), or mark as a document, ignore or corrupt.
"""

from __future__ import annotations

import csv
import json
from datetime import datetime, timedelta
from pathlib import Path

from imagepipe.progress import Progress
from imagepipe.scansplitter import ScanSplitter, ScanSplitterDown, ScanSplitterError

SS_SCHEMA = """
CREATE TABLE IF NOT EXISTS ss_projects (     -- ImagePipe's ScanSplitter projects that are gone (#125)
    project    TEXT PRIMARY KEY,
    kind       TEXT,            -- album | pdf
    name       TEXT,
    how        TEXT,            -- deleted (finished, by ImagePipe) | gone (deleted in ScanSplitter)
    note       TEXT,
    deleted_at TEXT
);
"""
FETCHED = ("split", "no-photos")
APPROVED = ("approved", "auto_approved")
PDF_BATCH = "pdfs"


def say(msg: str) -> None:
    print(msg, flush=True)


def ensure(db) -> None:
    db.executescript(SS_SCHEMA)


def gone_projects(db) -> set[str]:
    ensure(db)
    return {r[0] for r in db.execute("SELECT project FROM ss_projects")}


def _parse(ts) -> datetime | None:
    from imagepipe.triage.pdfcheck import parse_time

    return parse_time(ts)


def _is_404(exc: Exception) -> bool:
    return "HTTP 404" in str(exc)


# -- pages back to the Review tab ---------------------------------------------------------------------
def album_back_to_review(p, row, why: str) -> bool:
    """An album page sent to a ScanSplitter project that was deleted before the page was fetched: the page gets its
    old status back and a new Album page? card on the Review tab (send again, document, ignore, corrupt).
    p: a Phase2/Phase3 (manifest + update/flag). Returns True when a card was made."""
    from imagepipe.phase3.recheck import review_rules
    from imagepipe.phase3.run import p3_schema

    p3_schema(p.m.db)
    page = p.row(row["file_id"])
    p.m.db.execute("UPDATE album_splits SET status='deleted-early', note=? WHERE id=?", (why[:300], row["id"]))
    if page is None or page["status"] == "excluded":
        p.m.db.commit()
        return False
    if page["status"] == "splitting":
        p.update(page["id"], status=row["prev_status"] or "processed")
    if p.m.db.execute("SELECT 1 FROM reviews WHERE file_id=? AND kind='album' AND status='pending'",
                      (page["id"],)).fetchone():
        p.m.db.commit()
        return False
    old = p.m.db.execute("SELECT detail, batch FROM reviews WHERE id=?", (row["review_id"],)).fetchone() \
        if row["review_id"] else None
    detail = json.loads(old["detail"] or "{}") if old else {}
    detail["resend"] = why
    p.m.db.execute("INSERT INTO reviews (kind, file_id, other_id, proposal, detail, auto, dry, status, batch, "
                   "created_at, note, rules) VALUES ('album', ?, NULL, 'needs splitting', ?, 0, 0, 'pending', ?, ?, ?, ?)",
                   (page["id"], json.dumps(detail), (old["batch"] if old else None) or row["batch"] or page["batch"],
                    p.m.now(), why[:300], review_rules("album")))
    p.flag(page["id"], "review", "album: ScanSplitter project deleted before it finished")
    p.m.event(getattr(p, "run_id", None), page["id"], "albums", "back-to-review", why[:300])
    p.m.db.commit()
    return True


def pdf_back_to_review(cfg, tdb, row, why: str) -> bool:
    """A photo PDF whose ScanSplitter project was deleted before every page was fetched: a PDF card on the Review tab
    (send again, document, ignore, corrupt). Pages already fetched keep their photos. tdb: the TriageDB."""
    from imagepipe.manifest import Manifest
    from imagepipe.phase3.recheck import review_rules
    from imagepipe.phase3.run import p3_schema

    scans = json.loads(row["ss_scans"] or "[]")
    pdf = row["final_path"] or row["path"]
    tdb.db.execute("UPDATE pdf_checks SET state='review', note=?, updated_at=? WHERE id=?",
                   (why[:500], tdb.now(), row["id"]))
    tdb.db.commit()
    m = Manifest(cfg.manifest, cfg.tz)
    try:
        p3_schema(m.db)
        if m.db.execute("SELECT 1 FROM reviews WHERE kind='pdf' AND status='pending' AND "
                        "json_extract(detail, '$.pdf_check')=?", (row["id"],)).fetchone():
            return False
        detail = {"pdf_check": row["id"], "path": pdf, "pages": row["pages"],
                  "fetched": sum(1 for s in scans if s.get("exported")), "sent": len(scans), "resend": why}
        m.db.execute("INSERT INTO reviews (kind, file_id, other_id, proposal, detail, auto, dry, status, batch, "
                     "created_at, note, rules) VALUES ('pdf', 0, NULL, 'needs splitting', ?, 0, 0, 'pending', ?, ?, ?, ?)",
                     (json.dumps(detail), PDF_BATCH, m.now(), why[:300], review_rules("pdf")))
        m.db.commit()
        return True
    finally:
        m.close()


# -- the clean-up ---------------------------------------------------------------------------------------
class Cleanup:
    def __init__(self, cfg, dry_run: bool = False):
        from imagepipe.phase2.run import Phase2
        from imagepipe.phase3.albums import ensure as albums_ensure
        from imagepipe.triage import db as tdbm

        self.cfg = cfg
        self.dry = dry_run
        t = cfg.tools.scansplitter if cfg.tools else None
        self.ss_cfg = t
        self.days = t.delete_after_days if t else 30
        self.p = Phase2(cfg)
        self.p.run_id = None
        albums_ensure(self.p.m.db)
        ensure(self.p.m.db)
        self.tdb = tdbm.TriageDB(cfg.triage.database, cfg.tz, cfg.triage.reports_dir / "actions.csv")
        self.ss = ScanSplitter(t.url if t else "")
        self.stats: dict[str, int] = {}

    def bump(self, k: str, n: int = 1) -> None:
        self.stats[k] = self.stats.get(k, 0) + n

    def close(self) -> None:
        self.p.close()
        self.tdb.close()

    def projects(self) -> dict[str, dict]:
        gone = gone_projects(self.p.m.db)
        out: dict[str, dict] = {}
        for r in self.p.m.db.execute("SELECT batch, project, name FROM album_projects"):
            if r["project"] not in gone:
                out.setdefault(r["project"], {"id": r["project"], "kind": "album", "name": r["name"] or ""})
        for r in self.p.m.db.execute("SELECT DISTINCT project FROM album_splits WHERE project IS NOT NULL"):
            if r[0] not in gone:
                out.setdefault(r[0], {"id": r[0], "kind": "album", "name": ""})
        for r in self.tdb.db.execute("SELECT DISTINCT ss_project FROM pdf_checks WHERE ss_project IS NOT NULL"):
            if r[0] not in gone:
                out.setdefault(r[0], {"id": r[0], "kind": "pdf", "name": ""})
        return out

    def album_rows(self, pid: str) -> list:
        return self.p.m.db.execute("SELECT * FROM album_splits WHERE project=? AND status != 'deleted-early'",
                                   (pid,)).fetchall()

    def pdf_rows(self, pid: str) -> list:
        return self.tdb.db.execute("SELECT * FROM pdf_checks WHERE ss_project=? AND state != 'review'",
                                   (pid,)).fetchall()

    def record(self, proj: dict, how: str, note: str) -> None:
        self.p.m.db.execute("INSERT OR REPLACE INTO ss_projects (project, kind, name, how, note, deleted_at) VALUES "
                            "(?, ?, ?, ?, ?, ?)", (proj["id"], proj["kind"], proj["name"], how, note[:300],
                                                   self.p.m.now()))
        self.p.m.db.commit()

    def check(self, proj: dict) -> tuple[str, str]:
        """(result, why) for one project; deletes it / sends its pages back unless this is a dry run."""
        pid = proj["id"]
        albums, pdfs = self.album_rows(pid), self.pdf_rows(pid)
        try:
            live = self.ss.project(pid)
        except ScanSplitterDown:
            raise
        except ScanSplitterError as exc:
            if not _is_404(exc):
                return "kept", f"ScanSplitter: {str(exc)[:160]}"
            return self.gone(proj, albums, pdfs)
        proj["name"] = live.get("name") or proj["name"]
        scans = live.get("scans") or []
        why = []
        waiting = sum(1 for s in scans if s.get("status") not in APPROVED)
        if waiting:
            why.append(f"{waiting} page(s) not approved in ScanSplitter")
        last: list[datetime] = []
        a_unf = [r for r in albums if r["status"] not in FETCHED or not r["exported_at"]]
        a_err = [r for r in albums if r["status"] == "error"]
        last += [t for t in (_parse(r["exported_at"]) for r in albums) if t]
        p_unf, p_err = 0, 0
        for r in pdfs:
            ss_scans = json.loads(r["ss_scans"] or "[]")
            if r["state"] == "error":
                p_err += 1
            elif r["state"] != "done" or any(not s.get("exported") for s in ss_scans):
                p_unf += 1
            last += [t for t in (_parse(s.get("exported_at")) for s in ss_scans) if t]
            if r["state"] == "done" and not any(s.get("exported_at") for s in ss_scans) and _parse(r["updated_at"]):
                last.append(_parse(r["updated_at"]))
        if a_err or p_err:
            why.append(f"{len(a_err) + p_err} page(s)/PDF(s) in error")
        if len(a_unf) - len(a_err) > 0 or p_unf:
            why.append(f"{len(a_unf) - len(a_err) + p_unf} page(s)/PDF(s) not fetched yet")
        if not albums and not pdfs and scans:
            why.append("it holds pages ImagePipe has no record of")
        if last and not why:
            until = max(last) + timedelta(days=self.days)
            if datetime.now(until.tzinfo) < until:
                why.append(f"waiting until {until.astimezone(self.cfg.tz):%Y-%m-%d %H:%M} ({self.days} days after "
                           "the last fetch)")
        if why:
            return "kept", "; ".join(why)
        if not (self.ss_cfg and self.ss_cfg.delete_finished) and not self.dry:
            return "kept", "finished, but Delete finished ImagePipe projects is off"
        if not self.dry:
            self.ss.delete_project(pid)
            self.record(proj, "deleted", "finished: every page approved and fetched")
        return "deleted", f"finished: {len(scans)} page(s), all approved and fetched"

    def gone(self, proj: dict, albums: list, pdfs: list) -> tuple[str, str]:
        """The project was deleted in ScanSplitter: fine once everything was fetched; otherwise the pages not
        fetched go back to the Review tab."""
        why = f"ScanSplitter project {proj['id']} was deleted before it finished - send it again, or choose"
        a_back = [r for r in albums if r["status"] not in FETCHED]
        p_back = [r for r in pdfs if r["state"] != "done"]
        n = len(a_back) + len(p_back)
        if not self.dry:
            for r in a_back:
                album_back_to_review(self.p, r, why)
            for r in p_back:
                pdf_back_to_review(self.cfg, self.tdb, r, why)
            self.record(proj, "gone", f"deleted in ScanSplitter; {n} page(s)/PDF(s) back on the Review tab"
                        if n else "deleted in ScanSplitter after everything was fetched")
        if n:
            self.bump("back-to-review", n)
            return "gone", f"deleted in ScanSplitter before it finished: {len(a_back)} album page(s) and " \
                f"{len(p_back)} PDF(s) {'would go' if self.dry else 'went'} back to the Review tab"
        return "gone", "deleted in ScanSplitter after everything was fetched - nothing to do"

    def run(self, quiet: bool = False) -> dict:
        projects = self.projects()
        if not projects:
            if not quiet:
                say("No ImagePipe projects in ScanSplitter to look at.")
            return {"status": "finished", "stats": {}}
        if not self.ss.health():
            say(f"ScanSplitter isn't answering - projects not checked (nothing was changed).")
            return {"status": "finished", "stats": {"scansplitter-down": 1}}
        say(f"{'Dry run: ' if self.dry else ''}checking {len(projects):,} ImagePipe project(s) in ScanSplitter"
            + (" (nothing will change)" if self.dry else ""))
        out_dir = self.cfg.reports_dir / "scansplitter"
        out_dir.mkdir(parents=True, exist_ok=True)
        report = out_dir / f"cleanup{'-dry' if self.dry else ''}-{datetime.now(self.cfg.tz):%Y%m%d-%H%M%S}.csv"
        rows: list = []
        status = "finished"
        try:
            with Progress("ScanSplitter projects", total=len(projects), unit="projects") as prog:
                for proj in projects.values():
                    prog.set_extra(proj["name"] or proj["id"])
                    try:
                        result, why = self.check(proj)
                    except ScanSplitterDown as exc:
                        say(f"ScanSplitter stopped answering: {exc} - the rest are checked next time")
                        break
                    except (ScanSplitterError, OSError, ValueError) as exc:
                        result, why = "kept", f"{type(exc).__name__}: {exc}"[:300]
                    self.bump(("would-be-" if self.dry and result == "deleted" else "") + result)
                    rows.append([proj["id"], proj["kind"], proj["name"], result, why])
                    prog.update()
        except KeyboardInterrupt:
            status = "interrupted"
            say("Stopped. Projects done so far stay done; the rest are checked next time.")
        finally:
            with open(report, "w", newline="", encoding="utf-8") as fh:
                w = csv.writer(fh)
                w.writerow(["project", "kind", "name", "result", "why"])
                w.writerows(rows)
            say(f"Report: {report}")
        say("ScanSplitter projects: " + (", ".join(f"{v:,} {k}" for k, v in sorted(self.stats.items())) or "none"))
        return {"status": status, "stats": dict(self.stats), "report": str(report)}


def run_cleanup(cfg, dry_run: bool = False, quiet: bool = False) -> dict:
    c = Cleanup(cfg, dry_run)
    try:
        return c.run(quiet)
    finally:
        c.close()


def after_fetch(cfg) -> None:
    """Called after Fetch split photos and Check PDFs: clean up when the setting is on. Never raises."""
    t = cfg.tools.scansplitter if cfg.tools else None
    if not (t and t.url and t.delete_finished) or cfg.triage is None:
        return
    try:
        run_cleanup(cfg, quiet=True)
    except Exception as exc:  # noqa: BLE001 - a clean-up problem never fails the job it follows
        say(f"ScanSplitter clean-up skipped: {type(exc).__name__}: {exc}")
