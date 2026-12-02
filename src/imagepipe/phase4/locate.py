"""Stage 8 - location (#130). Photos without GPS get a location where one can be worked out; existing GPS is never
overwritten.

* Time neighbours (applied automatically): the same camera has a GPS photo before AND after within `neighbour_hours`
  (2 h), and those two are within `neighbour_km` (5 km) of each other -> the photo gets GPS between them (by time),
  tagged location/estimated.
* Review (Conflicts tab): only one neighbour within 2 h, or neighbours more than 5 km apart; or a GeoCLIP / Ollama
  guess at `guess_confidence` (60 %) or more. Below that nothing is written.
* Image-based guesses are written - once you accept them - as a place keyword (Places/<place>) plus location/possible
  and location/confidence-<n>, never as GPS coordinates.
* GeoCLIP runs only on photos with no GPS that time neighbours couldn't place, not on photos the image model calls
  indoor / close-up, and not on scans or album-split photos unless phase4.geoclip_scans is on. Ollama is the
  tie-breaker when GeoCLIP is unsure.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta

from imagepipe.phase2.conflicts import km  # noqa: F401 - also used by phase4.run as lc.km
from imagepipe.phase4.dates import parse

SCENE_LABELS = ["an outdoor photograph of a place, street, building or landscape",
                "an indoor photograph inside a room or building",
                "a close-up photograph of a person, face, animal or object"]

PLACE_PROMPT = (
    "Where was this photograph taken? Look only for real clues: landmarks, signs, writing, number plates, "
    "distinctive buildings, landscape or vegetation. Answer in JSON only: {\"place\": \"town or region\", "
    "\"country\": \"country\", \"confidence\": 0-100, \"clue\": \"what you saw\"}. If there is no real clue, give "
    "confidence 0.")


def _fmt(d: datetime) -> str:
    return d.strftime("%Y:%m:%d %H:%M:%S")


def neighbours(db, fid: int, model: str | None, date: str | None, hours: float) -> tuple:
    """(before, after): the nearest same-camera photos with GPS within `hours` - each (lat, lon, date, id) or None."""
    when = parse(date)
    if not model or when is None:
        return None, None
    lo, hi = _fmt(when - timedelta(hours=hours)), _fmt(when + timedelta(hours=hours))
    base = ("SELECT id, gps_lat, gps_lon, date_taken FROM files WHERE camera_model=? AND gps_lat IS NOT NULL AND "
            "status != 'excluded' AND id != ? AND COALESCE(date_source, '') NOT IN ('guess', 'folder', 'album', "
            "'caption', 'scan-year') AND ")
    b = db.execute(base + "date_taken >= ? AND date_taken <= ? ORDER BY date_taken DESC LIMIT 1",
                   (model, fid, lo, date)).fetchone()
    a = db.execute(base + "date_taken > ? AND date_taken <= ? ORDER BY date_taken ASC LIMIT 1",
                   (model, fid, date, hi)).fetchone()
    pack = (lambda r: (float(r["gps_lat"]), float(r["gps_lon"]), r["date_taken"], r["id"]) if r else None)
    return pack(b), pack(a)


def from_neighbours(date: str, before, after, max_km: float) -> dict:
    """{"auto": (lat, lon)} | {"review": [candidates], "rec": candidate} | {} for nothing."""
    when = parse(date)

    def cand(key, n, word):
        mins = abs((parse(n[2]) - when).total_seconds()) / 60 if parse(n[2]) and when else 0
        return {"key": key, "source": f"same camera, {mins:.0f} min {word}", "lat": n[0], "lon": n[1],
                "keywords": ["location/estimated"], "minutes": round(mins)}

    if before and after:
        apart = km(before[:2], after[:2])
        if apart <= max_km:
            tb, ta = parse(before[2]), parse(after[2])
            span = (ta - tb).total_seconds() if tb and ta else 0
            f = ((when - tb).total_seconds() / span) if span > 0 and when else 0.5
            return {"auto": (before[0] + (after[0] - before[0]) * f, before[1] + (after[1] - before[1]) * f),
                    "why": f"between same-camera photos {apart:.1f} km apart"}
        cands = [cand("before", before, "before"), cand("after", after, "after")]
        return {"review": cands, "rec": min(cands, key=lambda c: c["minutes"]),
                "why": f"the photos before and after are {apart:.1f} km apart"}
    one = before or after
    if one:
        c = cand("before" if before else "after", one, "before" if before else "after")
        return {"review": [c], "rec": c, "why": "only one same-camera photo with a location within the time window"}
    return {}


NONE_CAND = {"key": "none", "source": "nothing", "note": "leave it without a location", "none": True}


def place_candidate(key: str, source: str, place: str, confidence: float) -> dict:
    conf = int(round(confidence))
    return {"key": key, "source": source, "place": place, "confidence": conf,
            "note": f"Places/{place} ({conf} %)",
            "keywords": [f"Places/{place}", "location/possible", f"location/confidence-{conf}"]}


def ask_ollama_place(url: str, model: str, im) -> dict:
    """{place, country, confidence, clue} from a vision model on Ollama (tie-breaker)."""
    from imagepipe.phase3.features import _post, jpeg_b64

    res = _post(f"{url.rstrip('/')}/api/generate", {
        "model": model, "prompt": PLACE_PROMPT, "images": [jpeg_b64(im)], "stream": False, "format": "json",
        "options": {"temperature": 0}}, timeout=600)
    try:
        ans = json.loads(res.get("response") or "{}")
        conf = float(ans.get("confidence") or 0)
    except (ValueError, TypeError):
        ans, conf = {}, 0.0
    place = ", ".join(x for x in (str(ans.get("place") or "").strip(), str(ans.get("country") or "").strip()) if x)
    return {"place": re.sub(r"[|/]", "-", place)[:80], "confidence": max(0.0, min(100.0, conf)),
            "clue": str(ans.get("clue") or "")[:200]}


def outdoor(logits: list[float]) -> bool:
    """The image model thinks it's an outdoor scene (not indoors, not a close-up)."""
    return bool(logits) and logits[0] >= max(logits[1:] or [float("-inf")])
