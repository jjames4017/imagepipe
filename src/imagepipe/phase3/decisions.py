"""Saved choices on the Review and Conflicts tabs, and processing them a batch at a time (0.9.6).

Clicking a choice on a card only records it (reviews.choice / conflicts.choice); Previous, Next and the page
picker save the page's choices. Nothing is moved or written until "Process batch": that refuses while any card in
the batch has no choice, or while two cards would do opposite things to one photo (moved by two cards, or moved by
one and kept by another), and lists them. Then it runs as a job: conflicts in the order shown (dates and locations
written, write failures acted on), or review cards (classify, small, duplicates and crops, album pages as documents
or ignored), with album pages for ScanSplitter sent last. A card that can't be done keeps its choice and stays
waiting; the report lists it.
"""

from __future__ import annotations

import csv
import json
from datetime import datetime
from pathlib import Path

from imagepipe.manifest import Manifest, ensure_choice_columns
from imagepipe.phase2 import conflicts as cf
from imagepipe.phase3.run import (
    CHOICES,
    Stale,
    apply_review,
    choice_valid,
    close_review,
    last_conflict,
    settle_merge,
    group_photos,
    group_recommended,
    link_groups,
    move_to_valid,
    p3_schema,
    record_not_same,
    review_actor,
    review_items,
)
from imagepipe.progress import Progress
from imagepipe.triage.apply import MoveError

SCOPES = ("reviews", "conflicts")
ALBUM_LAST = {"scansplitter": 2, "document": 1, "ignore": 1}


def say(msg: str) -> None:
    print(msg, flush=True)


def _open(cfg) -> Manifest:
    m = Manifest(cfg.manifest, cfg.tz)
    p3_schema(m.db)
    ensure_choice_columns(m.db)
    return m


def _check_scope(scope: str) -> None:
    if scope not in SCOPES:
        raise ValueError("scope must be reviews or conflicts")


# -- saving -----------------------------------------------------------------------------------------
def save(cfg, scope: str, items: list[dict]) -> dict:
    """items: [{id, choice ('' clears it), similar (conflicts: the same choice on every similar one)}], or for a
    review group card (#108): {group: [card ids], keep: [photo file ids] (empty clears it)}. Duplicate/crop and
    group cards also take move_to: where the photos they move go (#123; empty = 08-size-dup)."""
    _check_scope(scope)
    m = _open(cfg)
    saved = similar = 0
    try:
        now = m.now()
        for it in items:
            pick = {k: int(it[f"{k}_from"]) for k in ("date", "gps") if it.get(f"{k}_from")} or None
            if scope == "reviews" and it.get("group"):
                saved += _save_group(cfg, m, [int(x) for x in it["group"]], [int(x) for x in it.get("keep") or []],
                                     now, pick, str(it.get("move_to") or "") or None)
                continue
            rid, choice = int(it.get("id") or 0), str(it.get("choice") or "")
            if scope == "reviews":
                rv = m.db.execute("SELECT * FROM reviews WHERE id=?", (rid,)).fetchone()
                if rv is None or rv["status"] != "pending":
                    continue
                if choice == "group" or (choice and not choice_valid(cfg, rv, choice)):
                    raise ValueError(f"'{choice}' isn't a choice for a {rv['kind']} card")
                move_to = str(it.get("move_to") or "") or None
                if move_to and (rv["kind"] not in ("duplicate", "crop") or not move_to_valid(cfg, m.db, [rv], move_to)):
                    raise ValueError(f"'{move_to}' isn't a place card {rid} can move photos to")
                m.db.execute("UPDATE reviews SET choice=?, choice_at=?, group_keep=NULL, date_pick=?, move_to=? "
                             "WHERE id=?", (choice or None, now, json.dumps(pick) if pick else None, move_to, rid))
                saved += 1
                continue
            c = m.db.execute("SELECT * FROM conflicts WHERE id=?", (rid,)).fetchone()
            if c is None or c["status"] != "pending":
                continue
            if choice and not cf.choice_ok(c, choice, m.db):
                raise ValueError(f"'{choice}' isn't one of conflict {rid}'s options")
            m.db.execute("UPDATE conflicts SET choice=?, choice_at=? WHERE id=?", (choice or None, now, rid))
            saved += 1
            if it.get("similar") and choice:
                for o in m.db.execute("SELECT * FROM conflicts WHERE status='pending' AND signature=? AND id != ?",
                                      (c["signature"], rid)).fetchall():
                    if choice != "notsame" and cf.choice_ok(o, choice, m.db):
                        m.db.execute("UPDATE conflicts SET choice=?, choice_at=? WHERE id=?", (choice, now, o["id"]))
                        similar += 1
        m.db.commit()
        return {"ok": True, "saved": saved, "similar": similar}
    finally:
        m.close()


def _save_group(cfg, m, card_ids: list[int], keep: list[int], now: str, pick: dict | None = None,
                move_to: str | None = None) -> int:
    cards = [m.db.execute("SELECT * FROM reviews WHERE id=?", (i,)).fetchone() for i in card_ids]
    cards = [c for c in cards if c is not None and c["status"] == "pending"]
    if not cards:
        return 0
    if any(c["kind"] not in ("duplicate", "crop") for c in cards):
        raise ValueError("only duplicate and crop cards make a group")
    photos = group_photos(cards)
    if keep and not set(keep) <= set(photos):
        raise ValueError("a kept photo isn't in that group")
    if not move_to_valid(cfg, m.db, cards, move_to):
        raise ValueError(f"'{move_to}' isn't a place this group can move photos to")
    for c in cards:
        m.db.execute("UPDATE reviews SET choice=?, choice_at=?, group_keep=?, date_pick=?, move_to=? WHERE id=?",
                     ("group" if keep else None, now, json.dumps(keep) if keep else None,
                      json.dumps(pick) if pick else None, move_to, c["id"]))
    return len(cards)


# -- where things stand -------------------------------------------------------------------------------
def _rows(db, scope: str, batch: str = "", field: str = "") -> list:
    """Pending cards in the order the tab shows them (without duplicate/crop cards waiting behind another, #129)."""
    if scope == "reviews":
        from imagepipe.phase3.run import hidden_cards

        where, params = "status='pending'", []
        if batch:
            where += " AND batch=?"
            params.append(batch)
        hide = hidden_cards(db)
        return [r for r in db.execute(f"SELECT * FROM reviews WHERE {where} ORDER BY kind, id", params).fetchall()
                if r["id"] not in hide]
    w, params = cf.listing_where(db, "pending", field, batch)
    return db.execute(f"SELECT c.*, f.batch AS batch FROM conflicts c JOIN files f ON f.id = c.file_id WHERE {w} "
                      "ORDER BY c.signature, c.id", params).fetchall()


def status(cfg, scope: str, batch: str = "", field: str = "", page_size: int = 25) -> dict:
    """Where a batch (or every batch) stands: entries decided, pages with entries still to choose, clashes."""
    _check_scope(scope)
    m = _open(cfg)
    page_size = max(1, int(page_size))
    try:
        if scope == "reviews":
            items = review_items(m.db, "pending", batch)
            done = [all(c["choice"] for c in it["rows"]) for it in items]
            page_of = {c["id"]: i // page_size + 1 for i, it in enumerate(items) for c in it["rows"]}
            rows = [c for it in items for c in it["rows"]]
            per: dict[str, list[int]] = {}
            for it in review_items(m.db, "pending"):
                b = per.setdefault(it["rows"][0]["batch"] or "", [0, 0])
                b[0] += 1
                b[1] += 1 if all(c["choice"] for c in it["rows"]) else 0
            found = clashes(m.db, rows, page_of)
        else:
            rows = _rows(m.db, scope, batch, field)
            done = [bool(r["choice"]) for r in rows]
            per = {}
            for r in _rows(m.db, scope, "", field):
                b = per.setdefault(r["batch"] or "", [0, 0])
                b[0] += 1
                b[1] += 1 if r["choice"] else 0
            found = []
        undecided_pages = sorted({i // page_size + 1 for i, d in enumerate(done) if not d})
        return {"total": len(done), "decided": sum(done), "undecided": len(done) - sum(done),
                "pages": (len(done) + page_size - 1) // page_size, "undecided_pages": undecided_pages[:500],
                "clashes": found, "batches": [{"name": k, "total": v[0], "decided": v[1]} for k, v in sorted(per.items())]}
    finally:
        m.close()


def effects(rv, choice: str) -> tuple[set, set]:
    """(photos the choice moves, photos it keeps as the better copy)"""
    k = rv["kind"]
    if k == "pdf":  # a PDF card (#125): not a photo in the manifest
        return set(), set()
    if choice.startswith("move:"):
        return {rv["file_id"]}, set()
    if choice == "corrupt":
        return {rv["file_id"]}, set()
    if choice == "group":  # a group card: what it keeps and moves among this card's two photos (#108)
        keep = set(json.loads(rv["group_keep"] or "[]"))
        both = {rv["file_id"], rv["other_id"]}
        return both - keep, both & keep
    if choice == "accept" and k in ("classify", "small"):
        return {rv["file_id"]}, set()
    if choice == "accept" and k in ("duplicate", "crop"):
        return {rv["file_id"]}, {rv["other_id"]}
    if choice == "swap":
        return {rv["other_id"]}, {rv["file_id"]}
    if k == "album" and choice in ("document", "scansplitter"):
        return {rv["file_id"]}, set()
    return set(), set()


CHOICE_WORDS = {"accept": "move image 1", "swap": "keep image 1", "reject": "keep both", "corrupt": "corrupt",
                "group": "group"}


def _said(rv) -> str:
    c = rv["choice"] or ""
    if c == "group":
        return f"card {rv['id']}: keep {', '.join(map(str, json.loads(rv['group_keep'] or '[]')))}"
    return f"card {rv['id']}: {CHOICE_WORDS.get(c, c)} ({rv['file_id']} / {rv['other_id']})"


def _uf(pairs):
    parent: dict = {}

    def find(x):
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    for a, b in pairs:
        parent[find(a)] = find(b)
    return find


def merge_shared(db, now: str) -> dict:
    """One card per photo (#129): waiting duplicate/crop cards that share a photo become one card. The same pair on
    several cards -> one pair card (the others closed as merged); 3+ photos -> one group card (all in the first
    card's batch). Choices that agree are kept; choices that clash are cleared with a note showing them all."""
    rows = db.execute("SELECT * FROM reviews WHERE status='pending' AND kind IN ('duplicate', 'crop') "
                      "AND other_id IS NOT NULL ORDER BY id").fetchall()
    find = _uf([(r["file_id"], r["other_id"]) for r in rows])
    comps: dict = {}
    for r in rows:
        comps.setdefault(find(r["file_id"]), []).append(r)
    stats = {"merged": 0, "cleared": 0}
    for cards in comps.values():
        if len(cards) < 2:
            continue
        lead = cards[0]
        photos = {c["file_id"] for c in cards} | {c["other_id"] for c in cards}
        chosen = [c for c in cards if c["choice"]]
        eff = {(frozenset(effects(c, c["choice"])[0]), frozenset(effects(c, c["choice"])[1]), c["move_to"] or "")
               for c in chosen if c["choice"] != "group"}
        grp = {c["group_keep"] for c in chosen if c["choice"] == "group"}
        moved = set().union(*(e[0] for e in eff)) if eff else set()
        kept = set().union(*(e[1] for e in eff)) if eff else set()
        clash = bool(moved & kept) or len(grp) > 1 or (grp and eff)
        if len(photos) == 2:
            if len(eff) > 1:
                clash = True
            choice = lead["choice"]
            if not clash and eff and not choice:
                mv, kp, to = next(iter(eff))
                choice = next((c for c in ("accept", "swap", "reject", "corrupt")
                               if (frozenset(effects(lead, c)[0]), frozenset(effects(lead, c)[1])) == (mv, kp)), None)
                db.execute("UPDATE reviews SET choice=?, choice_at=?, move_to=? WHERE id=?",
                           (choice, now, to or None, lead["id"]))
            for c in cards[1:]:
                db.execute("UPDATE reviews SET status='merged', note=? WHERE id=?",
                           (f"same pair as card {lead['id']} - one card per photo", c["id"]))
                stats["merged"] += 1
            if clash:
                db.execute("UPDATE reviews SET choice=NULL, group_keep=NULL, note=? WHERE id=?",
                           (("Earlier choices clashed - choose again: " + "; ".join(_said(c) for c in chosen))[:500],
                            lead["id"]))
                stats["cleared"] += 1
        else:
            for c in cards[1:]:
                if c["batch"] != lead["batch"]:
                    db.execute("UPDATE reviews SET batch=? WHERE id=?", (lead["batch"], c["id"]))
            if clash:
                note = ("Earlier choices clashed - choose again: " + "; ".join(_said(c) for c in chosen))[:500]
                db.execute(f"UPDATE reviews SET choice=NULL, group_keep=NULL, note=? WHERE id IN "
                           f"({','.join('?' * len(cards))})", [note] + [c["id"] for c in cards])
                stats["cleared"] += 1
            stats["merged"] += 0
    db.commit()
    return stats


def close_orphans(p) -> int:
    """Duplicate/crop cards whose photo was moved, split or excluded by another card are closed (#129)."""
    n = 0
    for rv in p.m.db.execute("SELECT * FROM reviews WHERE status='pending' AND kind IN ('duplicate', 'crop')"):
        for fid in (rv["file_id"], rv["other_id"]):
            f = p.row(fid) if fid else None
            if f is None or f["status"] in ("excluded", "splitting"):
                from imagepipe.phase3.run import close_review

                close_review(p, rv, None, note=f"photo {f['pipeline_id'] if f else fid} was moved or split by "
                             "another card - nothing left to choose", status="closed")
                n += 1
                break
    p.m.db.commit()
    return n


def clashes(db, rows: list, page_of: dict | None = None) -> list[dict]:
    """Cards whose choices can't all be done: a photo moved by two cards, or moved by one and kept by another.
    A group card counts once, whichever of its cards name the photo. page_of: card id -> page (#9: links)."""
    leader = {c["id"]: g[0]["id"] for g in link_groups([r for r in rows if r["choice"] == "group"]) for c in g}
    moves: dict[int, set[int]] = {}
    keeps: dict[int, set[int]] = {}
    for r in rows:
        if not r["choice"]:
            continue
        who = leader.get(r["id"], r["id"])
        mv, kp = effects(r, r["choice"])
        for f in mv:
            moves.setdefault(f, set()).add(who)
        for f in kp:
            keeps.setdefault(f, set()).add(who)
    out = []
    for f, ids in moves.items():
        if len(ids) > 1 or keeps.get(f, set()) - ids:
            pid = db.execute("SELECT pipeline_id FROM files WHERE id=?", (f,)).fetchone()
            cards = sorted(ids | keeps.get(f, set()))
            out.append({"file_id": f, "pipeline_id": pid[0] if pid else None, "cards": cards,
                        "pages": [(page_of or {}).get(c) for c in cards],
                        "why": "moved by more than one card" if len(ids) > 1 else
                        "moved by one card and kept as the better copy by another"})
    return out


# -- processing ---------------------------------------------------------------------------------------
class NotReady(ValueError):
    pass


def process(cfg, scope: str, batch: str = "", field: str = "") -> dict:
    _check_scope(scope)
    m = _open(cfg)
    try:
        if scope == "reviews":
            merge_shared(m.db, m.now())
        else:
            cf.merge_waiting_cards(m)  # one merge card per photo (#132)
    finally:
        m.close()
    st = status(cfg, scope, batch, field)
    what = f"batch {batch}" if batch else "every batch"
    if not st["total"]:
        say(f"Nothing waiting on the {scope.capitalize()} tab for {what}.")
        return {"status": "finished", "done": 0, "failed": 0, "report": None}
    if st["undecided"]:
        raise NotReady(f"{st['undecided']:,} of {st['total']:,} card(s) for {what} have no choice yet - on page(s) "
                       f"{', '.join(map(str, st['undecided_pages'][:40]))}. Nothing was done.")
    put_back = 0
    if st["clashes"]:  # safety net (#129): the rest is done; clashing cards come back for a new choice
        m = _open(cfg)
        try:
            ids = sorted({i for c in st["clashes"] for i in c["cards"]})
            for c in st["clashes"]:
                note = (f"These choices clashed ({c['why']}) on {c['pipeline_id'] or c['file_id']} - cards "
                        f"{', '.join(map(str, c['cards']))}: choose again")[:500]
                m.db.execute(f"UPDATE reviews SET choice=NULL, group_keep=NULL, note=? WHERE id IN "
                             f"({','.join('?' * len(c['cards']))})", [note] + list(c["cards"]))
            m.db.commit()
            put_back = len(ids)
        finally:
            m.close()
        say(f"{put_back:,} card(s) with clashing choices were put back on the Review tab to choose again "
            "(see their notes); everything else carries on.")
    out_dir = cfg.reports_dir / "decisions"
    out_dir.mkdir(parents=True, exist_ok=True)
    report = out_dir / f"process-{scope}-{batch or 'all'}-{datetime.now(cfg.tz):%Y%m%d-%H%M%S}.csv"
    rows_out: list = []
    say(f"Processing {st['total']:,} {scope} for {what}")
    status_ = "finished"
    try:
        if scope == "conflicts":
            _process_conflicts(cfg, batch, field, rows_out)
        else:
            _process_reviews(cfg, batch, rows_out)
    except KeyboardInterrupt:
        status_ = "interrupted"
        say("Stopped. What was done is kept; the rest keep their choices for the next Process batch.")
    finally:
        with open(report, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["card", "kind", "batch", "pipeline_id", "file", "choice", "result", "message"])
            w.writerows(rows_out)
        say(f"Report: {report}")
    done = sum(1 for r in rows_out if r[6] == "done")
    failed = sum(1 for r in rows_out if r[6] == "failed")
    closed = sum(1 for r in rows_out if r[6] == "closed")
    say(f"Done: {done:,}" + (f", closed with nothing left to do: {closed:,}" if closed else "") +
        f", couldn't be done: {failed:,}" + (" (they keep their choice - see the report)" if failed else "") +
        (f", put back to choose again: {put_back:,}" if put_back else ""))
    return {"status": status_, "done": done, "failed": failed, "closed": closed, "put_back": put_back,
            "report": str(report)}


def _process_conflicts(cfg, batch: str, field: str, rows_out: list) -> None:
    from imagepipe.phase2.run import Phase2

    p = Phase2(cfg)
    try:
        todo = _rows(p.m.db, "conflicts", batch, field)
        with Progress(f"Conflicts {batch or 'all batches'}", total=len(todo)) as prog:
            for c in todo:
                f = p.row(c["file_id"])
                prog.update(extra=Path(f["current_path"] or "").name if f else str(c["id"]))
                now = p.m.db.execute("SELECT status FROM conflicts WHERE id=?", (c["id"],)).fetchone()
                if now is None or now[0] != "pending":  # settled by an earlier choice (e.g. not the same photo)
                    rows_out.append([c["id"], c["field"], c["batch"], f["pipeline_id"] if f else "",
                                     f["current_path"] if f else "", c["choice"], "closed",
                                     "settled by an earlier choice in this run"])
                    continue
                try:
                    if c["choice"] == "notsame":  # not the same photo: the merged copy comes back (#116)
                        res = p.not_same_conflict(c["id"])
                    elif c["field"] == "write":
                        res = p.resolve_write(c["id"], c["choice"], False)
                    else:
                        res = cf.resolve(p.m, p.tools, c["id"], c["choice"], False)
                    ok = res["resolved"] == 1
                    msg = res.get("message") or "; ".join(x["why"] for x in res["failed"]) or \
                        ("done" if ok else "option not available")
                except (ValueError, OSError) as exc:
                    ok, msg = False, str(exc)
                rows_out.append([c["id"], c["field"], c["batch"], f["pipeline_id"] if f else "",
                                 f["current_path"] if f else "", c["choice"], "done" if ok else "failed", msg[:300]])
    finally:
        p.close()


def _apply_group(p, cards) -> str:
    """A group card (#108): every photo not kept is merged into the kept one ImagePipe recommends (or the first kept
    one) and moved to 08-size-dup, or to the place picked on the card (#123). Photos kept together are recorded as
    different photos, never matched again (Keep all: every one of them)."""
    from imagepipe.phase2 import meta

    photos = group_photos(cards)
    kept = [f for f in json.loads(cards[0]["group_keep"] or "[]") if f in photos]
    if not kept:
        raise ValueError("a group card needs at least one photo kept")
    rec = group_recommended(p.m.db, cards)
    target = rec if rec in kept else kept[0]
    if p.row(target) is None or p.row(target)["status"] == "excluded":
        raise Stale("the photo to keep was already moved by another card")
    moved, skipped, went = [], 0, "08-size-dup"
    for fid in photos:
        if fid in kept:
            continue
        lose = p.row(fid)
        if lose is None or lose["status"] == "excluded":
            skipped += 1
            continue
        keep = p.row(target)
        sim = max((float(json.loads(c["detail"] or "{}").get("sim") or 0) for c in cards
                   if fid in (c["file_id"], c["other_id"])), default=0.0)
        before = last_conflict(p)
        went = p.apply_duplicate(keep, meta.read_meta(p.tools.r, keep["current_path"]), lose,
                                 meta.read_meta(p.tools.r, lose["current_path"]), sim, move_to=cards[0]["move_to"])
        settle_merge(p, target, before, json.loads(cards[0]["date_pick"] or "null"))
        moved.append(lose["pipeline_id"])
    live = [f for f in kept if p.row(f) is not None and p.row(f)["status"] != "excluded"]
    if len(live) > 1:
        record_not_same(p, live)
    if not moved and not skipped:
        msg = f"kept all {len(kept)} - recorded as different photos, never matched again"
    else:
        msg = (f"kept {', '.join(p.row(f)['pipeline_id'] for f in kept)}; {len(moved)} merged into "
               f"{p.row(target)['pipeline_id']} and moved to {went}") + \
            (f"; {skipped} already moved by another card" if skipped else "")
    for c in cards:
        close_review(p, c, "group", note=msg[:300])
    return msg


def _process_reviews(cfg, batch: str, rows_out: list) -> None:
    from imagepipe.phase3.albums import Albums
    from imagepipe.scansplitter import ScanSplitterDown

    p = review_actor(cfg)
    p.run_id = p.m.start_run("review-process", batch or None)

    def out(rv, f, choice, result, msg):
        rows_out.append([rv["id"], rv["kind"], rv["batch"], f["pipeline_id"] if f else "",
                         f["current_path"] if f else "", choice, result, str(msg)[:300]])

    try:
        rows = [r for r in _rows(p.m.db, "reviews", batch) if r["choice"]]
        groups = link_groups([r for r in rows if r["choice"] == "group"])
        in_group = {c["id"] for g in groups for c in g}
        todo = sorted((r for r in rows if r["id"] not in in_group),
                      key=lambda r: (ALBUM_LAST.get(r["choice"], 0) if r["kind"] == "album" else 0, r["kind"], r["id"]))
        to_send = [r for r in todo if r["choice"] == "scansplitter" and r["kind"] != "pdf"]
        pdf_send = [r for r in todo if r["choice"] == "scansplitter" and r["kind"] == "pdf"]
        todo = [r for r in todo if r["choice"] != "scansplitter"]
        with Progress(f"Review choices {batch or 'all batches'}", total=len(todo) + len(groups)) as prog:
            for g in groups:
                f = p.row(g[0]["file_id"])
                prog.update(extra=f"group of {len(group_photos(g))} photos")
                try:
                    msg, result = _apply_group(p, g), "done"
                    p.m.db.commit()
                except Stale as exc:
                    p.m.db.rollback()
                    for c in g:
                        close_review(p, c, None, note=str(exc), status="closed")
                    p.m.db.commit()
                    msg, result = f"closed - {exc}", "closed"
                except (ValueError, OSError, MoveError) as exc:
                    p.m.db.rollback()
                    msg, result = str(exc), "failed"
                for c in g:
                    out(c, p.row(c["file_id"]), "group", result, msg)
            for rv in todo:
                f = p.row(rv["file_id"])
                prog.update(extra=Path(f["current_path"] or "").name if f else str(rv["id"]))
                try:
                    msg, result = apply_review(p, rv, rv["choice"]), "done"
                    p.m.db.commit()
                except Stale as exc:  # can never be done now: closed with the reason (#111)
                    p.m.db.rollback()
                    close_review(p, rv, None, note=str(exc), status="closed")
                    p.m.db.commit()
                    msg, result = f"closed - {exc}", "closed"
                except (ValueError, OSError, MoveError) as exc:
                    p.m.db.rollback()
                    msg, result = str(exc), "failed"
                out(rv, f, rv["choice"], result, msg)
        if to_send:
            say(f"Sending {len(to_send):,} album page(s) to ScanSplitter")
            a = Albums(p)
            ready = []
            for rv in to_send:
                f = p.row(rv["file_id"])
                if f is None or f["status"] == "excluded":
                    close_review(p, rv, None, note="the page was already moved", status="closed")
                    p.m.db.commit()
                    out(rv, f, "scansplitter", "closed", "closed - the page was already moved")
                else:
                    ready.append((rv, f))
            results: list = []
            with Progress("Album pages to ScanSplitter", total=len(ready), unit="pages") as sprog:  # (#8)
                try:
                    a.send(ready, sprog, results)
                except ScanSplitterDown as exc:
                    sent = {r for r, _ok, _m in results}
                    for rv, f in ready:
                        if rv["id"] not in sent:
                            out(rv, f, "scansplitter", "failed", exc)
            by_id = {rv["id"]: (rv, f) for rv, f in ready}
            for rid, ok, msg in results:
                rv, f = by_id[rid]
                if ok:
                    close_review(p, rv, "scansplitter")
                    p.m.db.commit()
                out(rv, f, "scansplitter", "done" if ok else "failed", msg)
            if any(ok for _r, ok, _m in results):  # pages approved automatically: their photos now
                try:
                    with Progress("Fetching split photos", total=len(results), unit="pages") as fprog:
                        a.fetch(fprog)
                except ScanSplitterDown as exc:
                    say(f"Split photos not fetched yet: {exc} (Run tab > Fetch split photos later)")
        if pdf_send:
            _resend_pdfs(cfg, p, pdf_send, out)
        gone = close_orphans(p)
        if gone:
            say(f"{gone:,} duplicate/crop card(s) closed: their photo was moved or split by another card")
        p.m.finish_run(p.run_id, "finished", {})
    finally:
        p.close()


def _resend_pdfs(cfg, p, cards, out) -> None:
    """PDF cards chosen for ScanSplitter (#125): checked and sent again into a new project."""
    from imagepipe.scansplitter import ScanSplitterDown
    from imagepipe.triage.pdfcheck import PdfChecker

    say(f"Sending {len(cards):,} PDF(s) to ScanSplitter again")
    by_pdf = {json.loads(c["detail"] or "{}").get("pdf_check"): c for c in cards}
    c = PdfChecker(cfg)
    results: list = []
    try:
        with Progress("PDFs to ScanSplitter", total=len(by_pdf), unit="PDFs") as prog:
            c.resend([k for k in by_pdf if k is not None], prog, results)
    except ScanSplitterDown as exc:
        done = {k for k, _o, _m in results}
        for k, rv in by_pdf.items():
            if k not in done:
                out(rv, None, "scansplitter", "failed", exc)
    finally:
        c.db.close()
    for k, ok, msg in results:
        rv = by_pdf[k]
        if ok:
            close_review(p, rv, "scansplitter")
            p.m.db.commit()
        out(rv, None, "scansplitter", "done" if ok else "failed", msg)
