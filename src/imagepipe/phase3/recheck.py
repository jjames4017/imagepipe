"""Re-check waiting Review/Conflicts cards made under older rules (0.9.10, #124).

Every card records the rules version that made it (reviews.rules / conflicts.rules; cards from before 0.9.10 have
none and count as version 1). When an update changes a rule that affects cards, its version below goes up; the
Review or Conflicts tab then shows how many waiting cards were made under older rules, with a Re-check button.

Re-check looks again at each such card that has no choice yet, with today's rules: a card today's rules wouldn't
make is closed (with a note saying why), a card whose proposal changed gets the new proposal, the rest just get
today's version. Cards you have chosen for are never touched. A dry run changes nothing and lists what would happen.
"""

from __future__ import annotations

import csv
import json
from datetime import datetime

from imagepipe.manifest import Manifest, ensure_choice_columns
from imagepipe.progress import Progress

# Rules version per review kind. classify 2 = 0.9.8 (#114): a photo with camera EXIF is a screenshot/meme only when
# Ollama agrees. A kind not listed is at version 1.
REVIEW_RULES = {"classify": 2}
# Rules version per conflict field (none changed yet).
CONFLICT_RULES: dict[str, int] = {}
SCOPES = ("reviews", "conflicts")


def say(msg: str) -> None:
    print(msg, flush=True)


def review_rules(kind: str) -> int:
    return REVIEW_RULES.get(kind, 1)


def ensure_rules_column(db) -> None:
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for t in ("conflicts", "reviews"):
        if t in tables and "rules" not in {r[1] for r in db.execute(f"PRAGMA table_info({t})")}:
            db.execute(f"ALTER TABLE {t} ADD COLUMN rules INTEGER")


def _outdated_where(rules: dict[str, int], col: str, has_rules: bool) -> tuple[str, list]:
    if not rules:
        return "0", []
    ver = "COALESCE(rules, 1)" if has_rules else "1"
    parts, params = [], []
    for k, v in rules.items():
        parts.append(f"({col}=? AND {ver} < ?)")
        params += [k, v]
    return "(" + " OR ".join(parts) + ")", params


def outdated_rows(db, scope: str) -> list:
    """Waiting cards without a choice that were made under older rules (read-only)."""
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    table = "reviews" if scope == "reviews" else "conflicts"
    if table not in tables:
        return []
    cols = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
    if "choice" not in cols:
        return []
    where, params = _outdated_where(REVIEW_RULES if scope == "reviews" else CONFLICT_RULES,
                                    "kind" if scope == "reviews" else "field", "rules" in cols)
    return db.execute(f"SELECT * FROM {table} WHERE status='pending' AND choice IS NULL AND {where} ORDER BY id",
                      params).fetchall()


def outdated_count(db, scope: str) -> int:
    return len(outdated_rows(db, scope))


def run_recheck(cfg, scope: str = "reviews", dry_run: bool = False) -> dict:
    if scope not in SCOPES:
        raise ValueError("scope must be reviews or conflicts")
    m = Manifest(cfg.manifest, cfg.tz)
    try:
        ensure_choice_columns(m.db)
        ensure_rules_column(m.db)
        if scope == "reviews":
            from imagepipe.phase3.run import p3_schema

            p3_schema(m.db)
        rows = outdated_rows(m.db, scope)
    finally:
        m.close()
    what = "Review" if scope == "reviews" else "Conflicts"
    if not rows:
        say(f"No waiting {what} cards were made under older rules - nothing to re-check.")
        return {"status": "finished", "checked": 0}
    say(f"{'Dry run: ' if dry_run else ''}re-checking {len(rows):,} waiting {what} card(s) made under older rules"
        + (" (nothing will change)" if dry_run else ""))
    out_dir = cfg.reports_dir / "recheck"
    out_dir.mkdir(parents=True, exist_ok=True)
    report = out_dir / f"recheck-{scope}{'-dry' if dry_run else ''}-{datetime.now(cfg.tz):%Y%m%d-%H%M%S}.csv"
    out: list = []
    status = "finished"
    try:
        if scope == "reviews":
            _recheck_reviews(cfg, rows, dry_run, out)
        else:
            _recheck_conflicts(cfg, rows, dry_run, out)
    except KeyboardInterrupt:
        status = "interrupted"
        say("Stopped. Cards re-checked so far keep their result; the rest are re-checked next time.")
    finally:
        with open(report, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["card", "kind", "batch", "pipeline_id", "file", "result", "why"])
            w.writerows(out)
        say(f"Report: {report}")
    counts: dict[str, int] = {}
    for r in out:
        counts[r[5]] = counts.get(r[5], 0) + 1
    verb = "would be " if dry_run else ""
    say(", ".join(f"{verb}{k}: {v:,}" for k, v in sorted(counts.items())) or "nothing re-checked")
    return {"status": status, "checked": len(out), "results": counts, "report": str(report)}


def _recheck_reviews(cfg, rows, dry_run: bool, out: list) -> None:
    from imagepipe.phase2 import meta
    from imagepipe.phase3.run import Phase3, close_review

    p = Phase3(cfg, dry_run=False)
    p.batch = None
    p.run_id = None if dry_run else p.m.start_run("review-recheck", None)
    try:
        with Progress("Re-check cards", total=len(rows), unit="cards") as prog:
            for rv in rows:
                f = p.row(rv["file_id"])
                prog.update(extra=(f["current_path"] or "").rsplit("/", 1)[-1] if f else str(rv["id"]))
                now = p.m.db.execute("SELECT status, choice FROM reviews WHERE id=?", (rv["id"],)).fetchone()
                if now is None or now["status"] != "pending" or now["choice"]:
                    continue  # chosen or closed meanwhile
                ver = review_rules(rv["kind"])
                pid, path = (f["pipeline_id"], f["current_path"]) if f else ("", "")
                if f is None or f["status"] == "excluded":
                    why = "the photo was already moved"
                    if not dry_run:
                        close_review(p, rv, None, note=f"re-checked (rules v{ver}): {why}", status="closed")
                    out.append([rv["id"], rv["kind"], rv["batch"], pid, path, "closed", why])
                elif rv["kind"] == "classify":
                    p.batch = rv["batch"]
                    p.features([f])
                    c = p.classify(f, meta.read_meta(p.tools.r, f["current_path"]))
                    if c["action"] == "keep":
                        why = f"today's rules keep it as a photo: {c['how']}"
                        if dry_run:
                            p.m.db.rollback()
                        else:
                            close_review(p, rv, None, note=f"re-checked (rules v{ver}): {why}"[:300],
                                         status="closed")
                        out.append([rv["id"], rv["kind"], rv["batch"], pid, path, "closed", why[:300]])
                    else:
                        detail = {"class": c["cls"], "confidence": c["conf"], "how": c["how"], "scores": c["scores"]}
                        changed = c["dest"] != rv["proposal"]
                        why = (f"now proposed {c['dest']} (was {rv['proposal']})" if changed else
                               f"still {c['dest']}") + f": {c['how']}"
                        if dry_run:
                            p.m.db.rollback()
                        else:
                            p.m.db.execute("UPDATE reviews SET proposal=?, detail=?, rules=? WHERE id=?",
                                           (c["dest"], json.dumps(detail), ver, rv["id"]))
                        out.append([rv["id"], rv["kind"], rv["batch"], pid, path, "changed" if changed else "stays",
                                    why[:300]])
                else:  # no re-check for this kind: today's version, nothing else changes
                    if not dry_run:
                        p.m.db.execute("UPDATE reviews SET rules=? WHERE id=?", (ver, rv["id"]))
                    out.append([rv["id"], rv["kind"], rv["batch"], pid, path, "stays", "no rule change affects it"])
                if not dry_run:
                    p.m.db.commit()
        if p.run_id:
            p.m.finish_run(p.run_id, "finished", {})
    finally:
        p.close()


def _recheck_conflicts(cfg, rows, dry_run: bool, out: list) -> None:
    m = Manifest(cfg.manifest, cfg.tz)
    try:
        with Progress("Re-check conflicts", total=len(rows), unit="cards") as prog:
            for c in rows:
                prog.update(extra=str(c["id"]))
                if not dry_run:
                    m.db.execute("UPDATE conflicts SET rules=? WHERE id=?", (CONFLICT_RULES.get(c["field"], 1),
                                                                           c["id"]))
                out.append([c["id"], c["field"], "", "", "", "stays", "no rule change affects it"])
            if not dry_run:
                m.db.commit()
    finally:
        m.close()
