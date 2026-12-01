"""Put right what 0.9.7-0.9.10 got wrong about ScanSplitter boxes (#127).

ScanSplitter places a box by its centre (x, y = centre_x, centre_y). ImagePipe sent Ollama's boxes with x/y as
the top-left corner, so every box sat up and to the left of its photo by half its own size; and it read boxes as
top-left when moving named faces from an album page onto its split photos.

Fix boxes (`imagepipe scansplitter-fix-boxes [--dry-run]`): on pages of ImagePipe's projects that are NOT approved
yet, every box ImagePipe sent (id 'ip<n>') is moved by half its size onto its photo and made smaller on every side
by Settings > Phase 3 > Shrink Ollama's photo boxes (mm). The box then gets an 'ipc' id, so running it again never
moves it twice. Approved pages are left as they are (you checked them).

Re-place faces (`imagepipe phase3 replace-album-faces [--dry-run]`): for every album page already split, the named
faces are worked out again from the page and its boxes in ScanSplitter, read the right way, and written into its
split photos wherever they are now. Only the faces ImagePipe placed before are replaced; any other face regions in
a photo stay. The boxes in ScanSplitter aren't changed.
"""

from __future__ import annotations

import csv
import json
from datetime import datetime
from io import BytesIO
from pathlib import Path

from imagepipe.progress import Progress
from imagepipe.scansplitter import ScanSplitter, ScanSplitterDown, ScanSplitterError, fix_old_box, px_per_mm

APPROVED = ("approved", "auto_approved")


def say(msg: str) -> None:
    print(msg, flush=True)


def _report(cfg, name: str, header: list[str], rows: list) -> Path:
    out_dir = cfg.reports_dir / "scansplitter"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{name}-{datetime.now(cfg.tz):%Y%m%d-%H%M%S}.csv"
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(header)
        w.writerows(rows)
    return path


# -- fix boxes -------------------------------------------------------------------------------------------
def run_fix_boxes(cfg, dry_run: bool = False) -> dict:
    from imagepipe.phase3.albums import image_scale, shrink_mm
    from imagepipe.sscleanup import Cleanup
    from imagepipe.triage.pdfcheck import page_widths_mm

    c = Cleanup(cfg, dry_run)
    stats: dict[str, int] = {}
    rows: list = []
    status = "finished"

    def bump(k: str, n: int = 1) -> None:
        stats[k] = stats.get(k, 0) + n

    try:
        projects = c.projects()
        if not projects:
            say("No ImagePipe projects in ScanSplitter to look at.")
            return {"status": "finished", "stats": {}}
        if not c.ss.health():
            say("ScanSplitter isn't answering - nothing was changed.")
            return {"status": "finished", "stats": {"scansplitter-down": 1}}
        mm = shrink_mm(cfg)
        # where each scan came from: album page file, or (PDF, page number)
        album_src = {r["scan_id"]: r["file_id"] for r in c.p.m.db.execute(
            "SELECT scan_id, file_id FROM album_splits WHERE scan_id IS NOT NULL")}
        pdf_src: dict[str, tuple[str, int]] = {}
        for r in c.tdb.db.execute("SELECT path, final_path, ss_scans FROM pdf_checks WHERE ss_scans IS NOT NULL"):
            for s in json.loads(r["ss_scans"] or "[]"):
                if s.get("sid"):
                    pdf_src[s["sid"]] = (r["final_path"] or r["path"], int(s.get("page") or 0))
        widths: dict[str, dict[int, float]] = {}
        say(f"{'Dry run: ' if dry_run else ''}moving ImagePipe's boxes onto their photos (and {mm:g} mm smaller) on "
            f"pages not approved yet, in {len(projects):,} project(s)" + (" (nothing will change)" if dry_run else ""))
        with Progress("ScanSplitter projects", total=len(projects), unit="projects") as prog:
            for proj in projects.values():
                prog.set_extra(proj["id"])
                try:
                    live = c.ss.project(proj["id"])
                except ScanSplitterDown:
                    raise
                except ScanSplitterError as exc:
                    rows.append([proj["id"], "", "", "", "skipped", str(exc)[:200]])
                    bump("projects-not-read")
                    prog.update()
                    continue
                name = live.get("name") or proj["id"]
                for scan in live.get("scans") or []:
                    boxes = scan.get("boxes") or []
                    fixed = [fix_old_box(b) for b in boxes]
                    if not any(fixed):
                        continue
                    sid = scan["id"]
                    if scan.get("status") in APPROVED:
                        rows.append([proj["id"], name, sid, sum(1 for f in fixed if f), "left", "approved - left as "
                                     "it is"])
                        bump("approved-pages-left")
                        continue
                    if sid in album_src:
                        f = c.p.row(album_src[sid])
                        dpi, src_w = image_scale(f["current_path"]) if f is not None else (None, None)
                        ppm = px_per_mm(scan, dpi, src_w)
                    elif sid in pdf_src:
                        pdf, page = pdf_src[sid]
                        if pdf not in widths:
                            widths[pdf] = page_widths_mm(Path(pdf)) if Path(pdf).is_file() else {}
                        ppm = px_per_mm(scan, page_width_mm=widths[pdf].get(page))
                    else:
                        ppm = px_per_mm(scan)
                    new = [fix_old_box(b, mm * ppm) or b for b in boxes]
                    n = sum(1 for f in fixed if f)
                    if not dry_run:
                        c.ss.set_boxes(proj["id"], sid, new, scan.get("revision"))
                    rows.append([proj["id"], name, sid, n, "would be fixed" if dry_run else "fixed",
                                 f"{n} box(es) moved onto their photos, {mm:g} mm smaller"])
                    bump("pages-would-be-fixed" if dry_run else "pages-fixed")
                    bump("boxes", n)
                prog.update()
    except ScanSplitterDown as exc:
        say(f"ScanSplitter stopped answering: {exc} - run it again later (pages done so far stay done)")
        status = "stopped"
    except KeyboardInterrupt:
        status = "interrupted"
        say("Stopped. Pages done so far stay done; running it again carries on.")
    finally:
        c.close()
        if rows:
            say(f"Report: {_report(cfg, 'fix-boxes' + ('-dry' if dry_run else ''), ['project', 'name', 'scan', 'boxes', 'result', 'why'], rows)}")
    say("Fix boxes: " + (", ".join(f"{v:,} {k}" for k, v in sorted(stats.items())) or "nothing to fix"))
    return {"status": status, "stats": stats}


# -- re-place faces --------------------------------------------------------------------------------------
def _key(r: dict) -> tuple:
    a = r.get("Area") or {}
    return (r.get("Name"), tuple(round(float(a.get(k) or 0), 4) for k in ("X", "Y", "W", "H")))


def _legacy(boxes: list) -> list:
    """Boxes as 0.9.6-0.9.10 read them (x/y the top-left), for finding the faces placed then."""
    return [{**b, "x": float(b.get("x") or 0) + float(b.get("width") or 0) / 2,
             "y": float(b.get("y") or 0) + float(b.get("height") or 0) / 2, "angle": 0, "rotation": 0}
            if not any(float(b.get(k) or 0) for k in ("angle", "rotation", "rotate")) else b for b in boxes]


def run_replace_faces(cfg, dry_run: bool = False) -> dict:
    from imagepipe.phase2 import meta
    from imagepipe.phase2.run import Phase2
    from imagepipe.phase3.albums import ensure, face_plan_for

    t = cfg.tools.scansplitter if cfg.tools else None
    ss = ScanSplitter(t.url if t else "")
    p = Phase2(cfg)
    ensure(p.m.db)
    stats: dict[str, int] = {}
    rows: list = []
    status = "finished"

    def bump(k: str, n: int = 1) -> None:
        stats[k] = stats.get(k, 0) + n

    def where_now(path: str) -> str | None:
        if Path(path).is_file():
            return path
        r = p.m.db.execute("SELECT f.current_path FROM copies c JOIN files f ON f.id=c.file_id WHERE "
                           "c.original_path=? AND c.role='original' LIMIT 1", (path,)).fetchone()
        return r[0] if r and r[0] and Path(r[0]).is_file() else None

    try:
        pages = p.m.db.execute("SELECT * FROM album_splits WHERE status='split' AND photos IS NOT NULL AND "
                               "photos != '[]' ORDER BY id").fetchall()
        if not pages:
            say("No split album pages yet - nothing to do.")
            return {"status": "finished", "stats": {}}
        say(f"{'Dry run: ' if dry_run else ''}placing named faces again on the photos of {len(pages):,} split album "
            "page(s)" + (" (nothing will change)" if dry_run else ""))
        projects: dict[str, dict] = {}
        with Progress("Album pages", total=len(pages), unit="pages") as prog:
            for row in pages:
                page = p.row(row["file_id"])
                prog.set_extra(Path(page["current_path"]).name if page else str(row["file_id"]))
                prog.update()
                if page is None or not page["current_path"] or not Path(page["current_path"]).is_file():
                    rows.append([row["file_id"], "", "", "skipped", "the page file isn't where the manifest says"])
                    bump("pages-skipped")
                    continue
                md = meta.read_meta(p.tools.r, page["current_path"])
                named = [r for r in ((md.get("regions") or {}).get("RegionList") or [])
                         if isinstance(r, dict) and r.get("Name")]
                if not named:
                    bump("pages-without-named-faces")
                    continue
                try:
                    if row["project"] not in projects:
                        projects[row["project"]] = {s["id"]: s for s in ss.project(row["project"]).get("scans", [])}
                except ScanSplitterDown:
                    raise
                except ScanSplitterError as exc:
                    projects[row["project"]] = {}
                    rows.append([row["file_id"], page["pipeline_id"], "", "skipped",
                                 f"ScanSplitter project not readable: {str(exc)[:120]}"])
                scan = projects[row["project"]].get(row["scan_id"])
                if scan is None:
                    rows.append([row["file_id"], page["pipeline_id"], "", "skipped",
                                 "its ScanSplitter page is gone - faces can't be worked out"])
                    bump("pages-skipped")
                    continue
                files = [where_now(x) for x in json.loads(row["photos"] or "[]")]
                if not all(files):
                    rows.append([row["file_id"], page["pipeline_id"], "", "skipped",
                                 "a split photo can't be found any more"])
                    bump("pages-skipped")
                    continue
                photos = [(f"{n:04d}", Path(f).read_bytes()) for n, f in enumerate(files)]
                W, H = float(scan.get("width") or 0), float(scan.get("height") or 0)
                boxes = scan.get("boxes") or []
                new, notes = face_plan_for(md, boxes, W, H, photos)
                old, _ = face_plan_for(md, _legacy(boxes), W, H, photos)
                for n, f in enumerate(files):
                    want = (new[n] if new else None) or {}
                    was = (old[n] if old else None) or {}
                    cur = meta.read_meta(p.tools.r, f).get("regions") or {}
                    placed = {_key(r) for r in was.get("RegionList") or []}
                    keep = [r for r in cur.get("RegionList") or [] if _key(r) not in placed]
                    add = [r for r in want.get("RegionList") or [] if _key(r) not in {_key(k) for k in keep}]
                    result = keep + add
                    if [_key(r) for r in result] == [_key(r) for r in cur.get("RegionList") or []]:
                        bump("photos-unchanged")
                        continue
                    why = f"{len(add)} face(s) placed, {len(cur.get('RegionList') or []) - len(keep)} old one(s) " \
                          "taken off" + (f" ({'; '.join(notes)})" if notes else "")
                    if not dry_run:
                        if result:
                            dims = want.get("AppliedToDimensions") or cur.get("AppliedToDimensions") or \
                                was.get("AppliedToDimensions")
                            ok, msg = meta._write_regions(p.tools.w, Path(f), {"AppliedToDimensions": dims,
                                                                               "RegionList": result})
                        else:
                            out = meta._run(p.tools.w, ["-m", "-overwrite_original", "-P", "-XMP-mwg-rs:RegionInfo=",
                                                        str(f)])
                            ok, msg = ("1 image files updated" in out or "1 files updated" in out), out[:200]
                        if not ok:
                            rows.append([row["file_id"], page["pipeline_id"], f, "failed", msg])
                            bump("photos-failed")
                            continue
                    rows.append([row["file_id"], page["pipeline_id"], f, "would change" if dry_run else "changed",
                                 why])
                    bump("photos-would-change" if dry_run else "photos-changed")
    except ScanSplitterDown as exc:
        say(f"ScanSplitter stopped answering: {exc} - run it again later")
        status = "stopped"
    except KeyboardInterrupt:
        status = "interrupted"
        say("Stopped. Photos done so far stay done; running it again carries on.")
    finally:
        p.close()
        if rows:
            say(f"Report: {_report(cfg, 'replace-faces' + ('-dry' if dry_run else ''), ['page_file_id', 'page_id', 'photo', 'result', 'why'], rows)}")
    say("Faces: " + (", ".join(f"{v:,} {k}" for k, v in sorted(stats.items())) or "nothing to do"))
    return {"status": status, "stats": stats}
