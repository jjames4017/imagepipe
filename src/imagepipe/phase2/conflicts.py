"""The conflict review (#57): date/time (including time zone) and GPS values that disagree.

A conflict is raised when two sources for the same photo disagree: two copies of the same
picture (pixel-identical duplicates), or the photo and its Google Takeout .json. Nothing is
written for that field until you pick a value in the Conflicts tab; the photo waits as
pending and the run carries on with the others.

Similar conflicts share a signature: the same field, the same kinds of source and (for
dates) the same difference, e.g. "camera time vs Takeout time, 10 hours apart". "Apply this
choice to all similar conflicts" picks the same kind of source in every one of them.

GPS recommendations come from photos taken by the same camera within an hour; they are
only ever a suggestion. (An image-based estimate arrives with stage 8, GeoCLIP.)
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta

from imagepipe.phase2 import meta

NEIGHBOUR_WINDOW = timedelta(hours=1)
NEIGHBOUR_KM = 1.0


# -- comparing ---------------------------------------------------------------------------
def date_delta_minutes(a: dict, b: dict) -> int | None:
    """Minutes between two date candidates as written (local vs UTC counts as a difference)."""
    da, db = meta.to_utc(a["date"], a.get("offset")), meta.to_utc(b["date"], b.get("offset"))
    if da is None or db is None:
        return None
    return round((da.replace(tzinfo=None) - db.replace(tzinfo=None)).total_seconds() / 60)


def dates_agree(a: dict, b: dict) -> bool:
    delta = date_delta_minutes(a, b)
    return delta is not None and abs(delta) < 1


def gps_agree(a: tuple, b: tuple, metres: float = 50) -> bool:
    return km(a, b) * 1000 <= metres


def km(a: tuple, b: tuple) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 6371.0 * 2 * math.asin(min(1.0, math.sqrt(h)))


def _tz_like(minutes: int) -> bool:
    return minutes != 0 and abs(minutes) <= 14 * 60 and minutes % 15 == 0


# -- making ---------------------------------------------------------------------------------
def date_conflict(cands: list[dict]) -> tuple[str, dict]:
    """(signature, recommendation) for disagreeing date candidates.

    Each candidate: {key, source, date, offset, file_id}.
    """
    first, second = cands[0], cands[1]
    delta = date_delta_minutes(first, second)
    label = meta.fmt_offset(delta) if delta is not None and _tz_like(delta) else "other"
    signature = "date|" + "|".join(sorted(c["key"] for c in cands)) + "|" + label
    # Same moment, one in local time and one in UTC: keep the local time, add the time zone
    local = [c for c in cands if not c.get("offset")]
    zoned = [c for c in cands if c.get("offset")]
    if len(cands) == 2 and len(local) == 1 and len(zoned) == 1:
        d = date_delta_minutes(local[0], zoned[0])
        if d is not None and _tz_like(d):
            off_min = d + _offset_minutes(zoned[0]["offset"])
            if abs(off_min) <= 14 * 60:
                return signature, {"key": "recommended", "date": local[0]["date"], "offset": meta.fmt_offset(off_min),
                                   "why": f"The same moment: {local[0]['source']} in local time, {zoned[0]['source']} "
                                          f"in UTC{zoned[0]['offset']}. Keeps the local time and adds the time zone "
                                          f"(UTC{meta.fmt_offset(off_min)})."}
    camera = next((c for c in cands if c["key"].startswith("exif")), None)
    if camera:
        return signature, {**camera, "key": camera["key"],
                           "why": "The camera's own date (EXIF DateTimeOriginal) of the kept copy"}
    earliest = min(cands, key=lambda c: meta.to_utc(c["date"], c.get("offset")).replace(tzinfo=None))
    return signature, {**earliest, "why": "The earliest of the dates"}


def _offset_minutes(offset: str | None) -> int:
    if not offset:
        return 0
    sign = 1 if offset[0] == "+" else -1
    return sign * (int(offset[1:3]) * 60 + int(offset[4:6]))


def gps_conflict(db, cands: list[dict], model: str | None, date: str | None,
                 exclude_ids: set[int]) -> tuple[str, dict | None]:
    """(signature, recommendation or None) for disagreeing GPS candidates ({key, source, lat, lon})."""
    signature = "gps|" + "|".join(sorted(c["key"] for c in cands))
    when = meta.to_utc(date, None) if date else None
    if not (model and when):
        return signature, None
    lo, hi = when - NEIGHBOUR_WINDOW, when + NEIGHBOUR_WINDOW
    rows = db.execute(
        "SELECT id, gps_lat, gps_lon, date_taken FROM files WHERE camera_model=? AND gps_lat IS NOT NULL "
        "AND date_taken BETWEEN ? AND ? AND status != 'excluded'",
        (model, lo.strftime("%Y:%m:%d %H:%M:%S"), hi.strftime("%Y:%m:%d %H:%M:%S"))).fetchall()
    points = [(r["gps_lat"], r["gps_lon"]) for r in rows if r["id"] not in exclude_ids]
    if not points:
        return signature, None
    best, support = None, -1
    for c in cands:
        n = sum(1 for p in points if km(p, (c["lat"], c["lon"])) <= NEIGHBOUR_KM)
        if n > support:
            best, support = c, n
    if support <= 0:
        return signature, None
    conf = round(100 * support / len(points))
    return signature, {**best, "confidence": conf,
                       "why": f"{support} of {len(points)} photo(s) from the same camera within an hour were taken "
                              f"within {NEIGHBOUR_KM:g} km of this location"}


def add(m, file_id: int, field: str, signature: str, cands: list[dict], rec: dict | None) -> int:
    cur = m.db.execute(
        "INSERT INTO conflicts (file_id, field, signature, candidates, recommended, status, created_at) "
        "VALUES (?, ?, ?, ?, ?, 'pending', ?)",
        (file_id, field, signature, json.dumps(cands), json.dumps(rec) if rec else None, m.now()))
    return cur.lastrowid


# -- one merge card per photo (#132) ------------------------------------------------------------------
# A merge (duplicates, Review tab cards) compares the kept photo ("exif-kept"/"gps-kept") with its copies. Every copy
# merged later goes onto the photo's waiting merge card instead of a new card for the same photo.
KEPT_KEY = {"date": "exif-kept", "gps": "gps-kept"}


def _same(field: str, a: dict, b: dict) -> bool:
    if field == "date":
        return dates_agree(a, b)
    return gps_agree((float(a["lat"]), float(a["lon"])), (float(b["lat"]), float(b["lon"])))


def _exact(field: str, a: dict, b: dict) -> bool:
    if field == "date":
        return a.get("date") == b.get("date") and (a.get("offset") or None) == (b.get("offset") or None)
    return abs(float(a["lat"]) - float(b["lat"])) < 1e-9 and abs(float(a["lon"]) - float(b["lon"])) < 1e-9


def combine(field: str, lists: list[list[dict]]) -> list[dict]:
    """The kept photo's value first, then every copy whose value differs from all before it, numbered copy 1, 2..."""
    kept_key = KEPT_KEY[field]
    flat = [c for cands in lists for c in cands]
    out = [next(c for c in flat if c["key"] == kept_key)]
    for c in flat:
        if c["key"] != kept_key and not any(_same(field, c, o) for o in out):
            n = len(out)
            out.append({**c, "key": f"{'exif' if field == 'date' else 'gps'}-copy{n}",
                        "source": f"copy {n} (EXIF)" if field == "date" else f"copy {n}"})
    return out


def _merge_card(db, file_id: int, field: str):
    rows = db.execute("SELECT * FROM conflicts WHERE file_id=? AND field=? AND status='pending' ORDER BY id",
                      (file_id, field)).fetchall()
    return [r for r in rows if any(c["key"] == KEPT_KEY[field] for c in json.loads(r["candidates"]))]


def _rank(db, field: str, cands: list[dict]) -> tuple[str, dict | None]:
    if field == "date":
        return date_conflict(cands)
    f = db.execute("SELECT camera_model, date_taken FROM files WHERE id=?", (cands[0]["file_id"],)).fetchone()
    return gps_conflict(db, cands, f["camera_model"] if f else None, f["date_taken"] if f else None,
                        {c["file_id"] for c in cands})


def _remap(card, choice: str | None, cands: list[dict], rec: dict | None) -> str | None:
    """The same choice on the new candidate list (keys are renumbered), or None when it no longer exists."""
    if not choice:
        return None
    if choice == "notsame":
        return choice
    value = _pick(card, choice)
    if value is None:
        return None
    field = card["field"]
    for c in cands:  # the candidate with that value (so Recommended and the same copy count as one choice)
        if _exact(field, value, c) and c.get("file_id") == value.get("file_id"):
            return c["key"]
    key = next((c["key"] for c in cands if _exact(field, value, c)), None)
    if key is None and choice == "recommended" and rec and _exact(field, value, rec):
        return "recommended"  # e.g. a time-zone fix: not one of the copies' values
    return key


def add_merge(m, file_id: int, field: str, cands: list[dict], rank=None) -> int:
    """A merge's date/location disagreement: added to the photo's waiting merge card, or a new card when none waits.
    rank(cands) -> (signature, recommendation); default date_conflict/gps_conflict. Returns the card id."""
    rank = rank or (lambda cs: _rank(m.db, field, cs))
    waiting = _merge_card(m.db, file_id, field)
    if not waiting:
        sig, rec = rank(cands)
        return add(m, file_id, field, sig, cands, rec)
    card = waiting[0]
    old = json.loads(card["candidates"])
    new = combine(field, [old, cands])
    if len(new) == len(old):
        return card["id"]  # nothing new: the card already shows these values
    sig, rec = rank(new)
    choice = _remap(card, card["choice"], new, rec)
    m.db.execute("UPDATE conflicts SET candidates=?, signature=?, recommended=?, choice=? WHERE id=?",
                 (json.dumps(new), sig, json.dumps(rec) if rec else None, choice, card["id"]))
    return card["id"]


def merge_waiting_cards(m) -> dict:
    """Older runs left several merge cards for one photo (#132): they become one card per photo and field.
    Choices that agree are kept; differing ones are cleared to choose again. The others are closed as 'merged'."""
    stats = {"merged": 0, "cleared": 0}
    groups = m.db.execute("SELECT file_id, field FROM conflicts WHERE status='pending' AND field IN ('date', 'gps') "
                          "GROUP BY file_id, field HAVING COUNT(*) > 1").fetchall()
    for g in groups:
        cards = _merge_card(m.db, g["file_id"], g["field"])
        if len(cards) < 2:
            continue
        field, base = g["field"], cards[0]
        new = combine(field, [json.loads(c["candidates"]) for c in cards])
        sig, rec = _rank(m.db, field, new)
        picks = {_remap(c, c["choice"], new, rec) if c["choice"] else None for c in cards} - {None}
        lost = any(c["choice"] and _remap(c, c["choice"], new, rec) is None for c in cards)
        choice = picks.pop() if len(picks) == 1 and not lost else None
        if choice is None and any(c["choice"] for c in cards):
            stats["cleared"] += 1
        m.db.execute("UPDATE conflicts SET candidates=?, signature=?, recommended=?, choice=? WHERE id=?",
                     (json.dumps(new), sig, json.dumps(rec) if rec else None, choice, base["id"]))
        for c in cards[1:]:
            m.db.execute("UPDATE conflicts SET status='merged', chosen=?, resolved_at=? WHERE id=?",
                         (json.dumps({"merged_into": base["id"]}), m.now(), c["id"]))
            stats["merged"] += 1
    m.db.commit()
    return stats


# -- write failures (a photo whose ID couldn't be written) -----------------------------------------
WRITE_EXCLUDED = "17-write-failed"
PNG_FROM = {"bmp", "tif", "tiff", "gif"}


def write_cause(ext: str, msg: str) -> tuple[str, str]:
    """(key, words) for why a write failed - photos with the same file type and key are 'similar'."""
    low = (msg or "").lower()
    if "didn't read back" in low:
        return "readback", "the ID didn't read back from the written copy"
    if "doesn't open" in low:
        return "noopen", "the written copy doesn't open"
    if ext == "bmp":
        return "format", "BMP files can't hold metadata"
    if low.startswith("exiftool") or "weren't updated" in low:
        return "exiftool", "exiftool couldn't write into it"
    return "other", (msg or "unknown")[:80]


def write_options(path: str | None, ext: str) -> list[dict]:
    opts = [{"key": "exclude", "source": "Exclude", "note": f"move it to sorted/excluded/{WRITE_EXCLUDED}"},
            {"key": "corrupt", "source": "Mark corrupt", "note": "move it to sorted/excluded/10-corrupt"}]
    if ext in PNG_FROM and path and meta.frame_count(path) == 1:
        opts.append({"key": "png", "source": "Convert to PNG and continue",
                     "note": "lossless, same pixels; the original goes to the excluded folder"})
    opts += [{"key": "sidecar", "source": "Use an .xmp sidecar and continue",
              "note": "the file stays as it is, with its ID in <name>.xmp beside it"},
             {"key": "retry", "source": "Retry", "note": "write the ID again (after a fix)"}]
    return opts


def add_write(m, file_id: int, path: str | None, ext: str, msg: str) -> int | None:
    """A 'write' conflict for a photo whose ID couldn't be written, unless one is already waiting."""
    if m.db.execute("SELECT 1 FROM conflicts WHERE file_id=? AND field='write' AND status='pending'",
                    (file_id,)).fetchone():
        return None
    key, words = write_cause(ext, msg)
    return add(m, file_id, "write", f"write|{ext}|{key}", write_options(path, ext),
               {"why": words, "message": (msg or "")[:300], "info": True})


def seed_write(m) -> int:
    """Put every photo still in 'error' after a failed ID write on the Conflicts tab (once; skips those there)."""
    rows = m.db.execute(
        "SELECT f.id, f.current_path, f.ext, (SELECT detail FROM events e WHERE e.file_id=f.id AND "
        "e.action='write-failed' ORDER BY e.id DESC LIMIT 1) AS msg FROM files f WHERE f.status='error' AND "
        "EXISTS (SELECT 1 FROM events e WHERE e.file_id=f.id AND e.action='write-failed') AND NOT EXISTS "
        "(SELECT 1 FROM conflicts c WHERE c.file_id=f.id AND c.field='write' AND c.status='pending')").fetchall()
    n = 0
    for r in rows:
        if add_write(m, r["id"], r["current_path"], (r["ext"] or "").lower(), r["msg"] or ""):
            n += 1
    m.db.commit()
    return n


# -- reading ----------------------------------------------------------------------------------
def listing_where(db, status: str = "pending", field: str = "", batch: str = "",
                  undecided: bool = False) -> tuple[str, list]:
    where, params = ["c.status=?"], [status]
    if field:
        where.append("c.field=?")
        params.append(field)
    if batch:
        where.append("f.batch=?")
        params.append(batch)
    if undecided and status == "pending" and has_choice(db):
        where.append("c.choice IS NULL")
    return " AND ".join(where), params


def has_choice(db) -> bool:
    return "choice" in {r[1] for r in db.execute("PRAGMA table_info(conflicts)")}


def listing(db, status: str = "pending", field: str = "", limit: int = 50, offset: int = 0, batch: str = "",
            undecided: bool = False) -> dict:
    w, params = listing_where(db, status, field, batch, undecided)
    total = db.execute(f"SELECT COUNT(*) FROM conflicts c JOIN files f ON f.id = c.file_id WHERE {w}",
                       params).fetchone()[0]
    rows = db.execute(
        f"SELECT c.*, f.pipeline_id, f.current_path, f.batch, f.status AS file_status FROM conflicts c "
        f"JOIN files f ON f.id = c.file_id WHERE {w} ORDER BY c.signature, c.id LIMIT ? OFFSET ?",
        (*params, limit, offset)).fetchall()
    sigs = {r["signature"]: r["n"] for r in db.execute(
        "SELECT signature, COUNT(*) AS n FROM conflicts WHERE status='pending' GROUP BY signature")}
    out = []
    for r in rows:
        d = dict(r)
        d["candidates"] = json.loads(d["candidates"])
        d["recommended"] = json.loads(d["recommended"]) if d["recommended"] else None
        d["chosen"] = json.loads(d["chosen"]) if d["chosen"] else None
        d.setdefault("choice", None)
        d["notsame"] = bool(merged_similar(db, r)) if d["status"] == "pending" else False
        d["similar"] = sigs.get(d["signature"], 1) - (1 if d["status"] == "pending" else 0)
        out.append(d)
    counts = {r[0]: r[1] for r in db.execute("SELECT field, COUNT(*) FROM conflicts WHERE status='pending' "
                                             "GROUP BY field")}
    return {"rows": out, "total": total, "pending": counts}


def merged_similar(db, conflict) -> list[int]:
    """Copies in a date/location conflict that were merged into the photo as similar duplicates (in 08-size-dup):
    the ones 'Not the same photo - keep both' would bring back (#116)."""
    if conflict["field"] not in ("date", "gps"):
        return []
    out = []
    for x in json.loads(conflict["candidates"]):
        fid = x.get("file_id")
        if fid and fid != conflict["file_id"]:
            r = db.execute("SELECT status, excluded_reason FROM files WHERE id=?", (fid,)).fetchone()
            if r and r[0] == "excluded" and (r[1] or "").startswith("08-size-dup"):
                out.append(fid)
    return out


def choice_ok(conflict, choice: str, db=None) -> bool:
    """Is `choice` one of this conflict's options? (date/gps: a value, 'recommended', or 'notsame' when a copy was
    merged as a similar duplicate; write: an option key)"""
    if choice == "notsame":
        return db is not None and bool(merged_similar(db, conflict))
    if conflict["field"] == "write":
        return choice in {o["key"] for o in json.loads(conflict["candidates"])}
    return _pick(conflict, choice) is not None


# -- resolving ----------------------------------------------------------------------------------
def _pick(conflict, choice: str) -> dict | None:
    if choice == "recommended":
        return json.loads(conflict["recommended"]) if conflict["recommended"] else None
    for c in json.loads(conflict["candidates"]):
        if c["key"] == choice:
            return c
    return None


def resolve(m, tools, conflict_id: int, choice: str, apply_similar: bool = False) -> dict:
    """Write the chosen value into the kept file. Returns {resolved, failed: [...]}."""
    first = m.db.execute("SELECT * FROM conflicts WHERE id=?", (conflict_id,)).fetchone()
    if first is None:
        raise ValueError(f"No conflict {conflict_id}")
    if first["status"] != "pending":
        raise ValueError("That conflict has already been resolved")
    if first["field"] == "write":
        raise ValueError("Write failures are resolved by phase 2 (resolve_write)")
    if _pick(first, choice) is None:
        raise ValueError(f"'{choice}' isn't one of this conflict's values")
    todo = [first]
    if apply_similar:
        todo += m.db.execute("SELECT * FROM conflicts WHERE status='pending' AND signature=? AND id != ? ORDER BY id",
                             (first["signature"], first["id"])).fetchall()
    resolved, failed, skipped, notes = 0, [], 0, []
    for c in todo:
        value = _pick(c, choice)
        if value is None:  # e.g. "recommended" where a similar conflict has no recommendation
            skipped += 1
            continue
        f = m.db.execute("SELECT * FROM files WHERE id=?", (c["file_id"],)).fetchone()
        if value.get("none"):
            ok, msg = True, "nothing written"
        elif already_there(tools, f, c["field"], value):  # e.g. Recommended = the kept copy's own date (#133)
            ok, msg = True, "already in the file - nothing written"
        else:
            ok, msg = write_choice(tools, f, c["field"], value)
        if not ok:
            failed.append({"id": c["id"], "path": f["current_path"], "why": msg})
            continue
        try:
            m.db.execute("UPDATE files SET sha256_written=? WHERE id=?", (meta.sha256_file(f["current_path"]), f["id"]))
        except OSError:
            pass
        if c["field"] == "place":  # teach the place guesser (#137)
            from imagepipe.phase4.places import record_choice

            record_choice(m, f["id"], value, json.loads(c["candidates"] or "[]"))
        elif value.get("none"):
            pass
        elif c["field"] == "date":
            m.db.execute("UPDATE files SET date_taken=?, date_source='review', undated=0, updated_at=? WHERE id=?",
                         (value["date"], m.now(), f["id"]))
        else:
            m.db.execute("UPDATE files SET gps_lat=?, gps_lon=?, updated_at=? WHERE id=?",
                         (value["lat"], value["lon"], m.now(), f["id"]))
        m.db.execute("UPDATE conflicts SET status='resolved', chosen=?, resolved_at=? WHERE id=?",
                     (json.dumps(value), m.now(), c["id"]))
        notes.append(msg)
        left = m.db.execute("SELECT COUNT(*) FROM conflicts WHERE file_id=? AND status='pending'",
                            (f["id"],)).fetchone()[0]
        if left == 0 and f["status"] == "pending-conflict":
            m.db.execute("UPDATE files SET status='processed', updated_at=? WHERE id=?", (m.now(), f["id"]))
        m.event(None, f["id"], "conflicts", f"resolved-{c['field']}", json.dumps(value))
        m.db.commit()
        resolved += 1
    out = {"ok": not failed, "resolved": resolved, "failed": failed, "skipped": skipped}
    if len(todo) == 1 and resolved == 1:
        out["message"] = notes[0] if notes[0].startswith(("already", "nothing", "EXIF rebuilt")) else "done"
    return out


def already_there(tools, f, field: str, value: dict) -> bool:
    """Does the file already hold the chosen date/location, with no keywords to add? Then there's nothing to write.
    RAW files are left to write_choice (their values live in the .xmp sidecar)."""
    path = f["current_path"]
    if not path or value.get("keywords") or field not in ("date", "gps") or meta.is_raw(path):
        return False
    try:
        md = meta.read_meta(tools.r, path)
    except (OSError, RuntimeError):
        return False
    if not md:
        return False
    if field == "date":
        return md.get("date") == value.get("date") and (value.get("offset") or None) in (None, md.get("offset"))
    gps = md.get("gps")
    return bool(gps) and abs(gps[0] - float(value["lat"])) < 1e-6 and abs(gps[1] - float(value["lon"])) < 1e-6


def write_choice(tools, f, field: str, value: dict) -> tuple[bool, str]:
    path = f["current_path"]
    if not path:
        return False, "the file has no current path"
    raw = meta.is_raw(path)
    if field == "date":
        tags = meta.date_tags(value["date"], value.get("offset"), raw)
    elif field == "place":  # an image-based guess: a place keyword, never GPS (#130)
        tags = {}
    else:
        tags = meta.gps_tags(float(value["lat"]), float(value["lon"]), raw)
    words = list(value.get("keywords") or [])
    if words:  # location/estimated, Places/<place>, location/possible ... (#130)
        tags.update({"XMP-dc:Subject-": words, "XMP-dc:Subject+": words})
        if not raw:
            tags.update({"IPTC:Keywords-": words, "IPTC:Keywords+": words})
    try:
        return meta.safe_write(tools, path, tags, ident=f["pipeline_id"])
    except OSError as exc:
        return False, f"{type(exc).__name__}: {exc}"


def describe(c: dict) -> str:
    if c.get("note"):
        return c["note"]
    if "date" in c:
        return c["date"] + (c.get("offset") or "")
    return f"{c['lat']:.6f}, {c['lon']:.6f}"


def now_str() -> str:
    return datetime.now().strftime("%Y:%m:%d %H:%M:%S")
