"""Stage 7 - dates (#130). Decides each photo's date from what it carries, in the agreed order.

Sources, first good one wins:
  1. set by hand (a date picked on the Conflicts tab, PhotoPrism manual dates already written into EXIF)
  2. camera EXIF date taken
  3. Google Takeout JSON "photo taken" time
  4. XMP sidecar date
  5. a full date in the photo's first file name (phone/app names: IMG_20190101_123456, IMG-20190101-WA0001 ...)
  6. folder / album name / caption - year or month (a guess: tagged date/possible)
The file's modified time is never used: no date ('undated') is better than a wrong one.

Scans (a scanner as the 'camera', and photos split from album pages): a scanner date from `scan_dates_from` (1995)
on is the scan date, not the photo's - EXIF, file name and sidecar dates are ignored. Order for scans (#138): folder /
album / caption year, then a scanner date from before 1995 (set on purpose - kept as a guess), else undated.

Clearly wrong dates are removed and the next source used: a date in the future (future create dates are removed
too, with nothing put in their place); before `digital_since` (1990) on a photo from a digital camera; a camera's
default clock (1 Jan 1970/1980/2000-2010 at midnight, 1 am or noon). A camera date and a phone-style file-name date
more than a day apart go to the Conflicts tab instead.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from imagepipe.triage.naming import date_from_path, date_in_text, is_default_clock

ORDER = ("exif", "takeout", "xmp", "filename")
LABEL = {"scan-year": "date set on the scan", "hand": "set by hand", "exif": "camera EXIF", "takeout": "Google Takeout", "xmp": "XMP sidecar",
         "filename": "file name", "folder": "folder name", "album": "album name", "caption": "caption"}


def parse(value: str | None) -> datetime | None:
    if not value:
        return None
    v = str(value).strip().replace("-", ":").replace("T", " ")
    for fmt, n in (("%Y:%m:%d %H:%M:%S", 19), ("%Y:%m:%d %H:%M", 16), ("%Y:%m:%d", 10)):
        try:
            return datetime.strptime(v[:n], fmt)
        except ValueError:
            continue
    return None


def to_exif(found: str) -> str:
    """'2014-07-12_101010' / '2014-07-12' / '2014-07' / '2014' -> 'YYYY:MM:DD HH:MM:SS'."""
    date, _, tm = found.partition("_")
    parts = date.split("-")
    y = parts[0]
    m = parts[1] if len(parts) > 1 else "01"
    d = parts[2] if len(parts) > 2 else "01"
    tm = (tm + "000000")[:6] if tm else "000000"
    return f"{y}:{m}:{d} {tm[:2]}:{tm[2:4]}:{tm[4:6]}"


def wrong(value: str, now: datetime, digital: bool, since: int, clock: bool = True) -> str | None:
    """Why a date can't be right, or None. clock=False: don't test for a camera's default clock (a guessed year
    is written as 1 January, midnight)."""
    d = parse(value)
    if d is None:
        return "not a date"
    if d > now + timedelta(days=1):
        return "in the future"
    if digital and d.year < since:
        return f"before {since} on a digital camera"
    if clock and is_default_clock(f"{d:%Y-%m-%d %H:%M:%S}"):
        return "a camera's unset (default) clock"
    return None


def decide(info: dict, now: datetime, since: int = 1990, scan_from: int = 1995) -> dict:
    """info: {hand, exif, create, takeout, xmp, name, folders, albums, captions, scan, digital}.
    Returns {date, source, guess, remove_exif, remove_create, conflict, notes}."""
    out = {"date": None, "source": None, "guess": False, "remove_exif": False, "remove_create": False,
           "conflict": None, "notes": []}
    digital = bool(info.get("digital")) and not info.get("scan")
    create = info.get("create")
    if create and (parse(create) or now) > now + timedelta(days=1):
        out["remove_create"] = True
        out["notes"].append(f"create date {create} is in the future - removed")
    if info.get("hand") and info.get("exif") and not wrong(info["exif"], now, False, since):
        out.update(date=info["exif"], source="hand")
        return out
    cands: dict[str, str] = {}
    if not info.get("scan"):
        for k in ("exif", "takeout", "xmp"):
            if info.get(k):
                cands[k] = info[k]
        name = info.get("name") or ""
        found = date_from_path(name, []) if name else None
        if found and found[1] == "filename" and len(found[0]) >= 10:
            cands["filename"] = to_exif(found[0])
    scan_year = None
    if info.get("scan") and info.get("exif"):
        sd = parse(info["exif"])
        if sd and sd.year < scan_from and not wrong(info["exif"], now, False, since, clock=False):
            scan_year = info["exif"]  # set on purpose (no scanner wrote that year): a guess (#138)
        else:
            out["notes"].append(f"scan: the scanner's date {info['exif']} is the scan date - not used")
    good = {}
    for k in ORDER:
        if k in cands:
            why = wrong(cands[k], now, digital, since)
            if why:
                out["notes"].append(f"{LABEL[k]} date {cands[k]} is {why} - removed" if k == "exif"
                                    else f"{LABEL[k]} date {cands[k]} is {why} - not used")
            else:
                good[k] = cands[k]
    if "exif" in good and "filename" in good:
        a, b = parse(good["exif"]), parse(good["filename"])
        if a and b and abs(a - b) > timedelta(days=1):
            out["conflict"] = [{"key": "exif", "source": LABEL["exif"], "date": good["exif"]},
                               {"key": "filename", "source": LABEL["filename"], "date": good["filename"]}]
            out.update(date=good["exif"], source="exif")
            out["notes"].append("camera and file-name dates are more than a day apart - on the Conflicts tab")
            return out
    for k in ORDER:
        if k in good:
            out.update(date=good[k], source=k)
            break
    if out["date"] is None:
        guess = None
        found = date_from_path("", info.get("folders") or [])
        if found and found[1] == "folder":
            guess = (found[0], "folder")
        for k in ("albums", "captions"):
            if guess:
                break
            for text in info.get(k) or []:
                g = date_in_text(str(text))
                if g:
                    guess = (g, "album" if k == "albums" else "caption")
                    break
        if guess and not wrong(to_exif(guess[0]), now, False, since, clock=False):
            out.update(date=to_exif(guess[0]), source=guess[1], guess=True)
            out["notes"].append(f"date guessed from the {LABEL[guess[1]]} ({guess[0]})")
        elif scan_year:
            out.update(date=scan_year, source="scan-year", guess=True)
            out["notes"].append(f"scan: {scan_year} was set on the scan (before {scan_from}) - kept as a guess")
    exif = info.get("exif")
    if exif and out["date"] != exif and (info.get("scan") or "exif" not in good):
        out["remove_exif"] = True
    return out
