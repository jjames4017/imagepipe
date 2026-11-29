"""Building new file names: <ID>_<date>_<smartname>.<ext>

Date, first found of:
  1. embedded metadata (EXIF, video, PDF, Office)
  2. a sidecar or metadata file (Google Takeout JSON, XMP sidecar)
  3. a date in the file name, then the folder names (deepest first)
  4. the file's modified time

Smartname: a place name from GPS (if any), then either a title from the file's
metadata, or the meaningful folder names plus the file name if it is
descriptive (not a camera name like IMG_1234). If none of those exist, the
original file name (without extension).
"""

from __future__ import annotations

import contextlib
import io
import re
import sys
import unicodedata
from datetime import datetime
from zoneinfo import ZoneInfo

MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
MONTHS.update({"january": 1, "february": 2, "march": 3, "april": 4, "june": 6, "july": 7, "august": 8,
               "september": 9, "sept": 9, "october": 10, "november": 11, "december": 12})

_MONTH_ALT = "|".join(sorted(MONTHS, key=len, reverse=True))

GENERIC_FOLDERS = {
    "dcim", "camera", "camera roll", "camera uploads", "photos", "photo", "pictures", "picture", "images", "image",
    "img", "imgs", "pics", "pic", "new folder", "untitled folder", "folder", "backup", "backups", "misc", "other",
    "others", "unsorted", "sorted", "temp", "tmp", "download", "downloads", "desktop", "documents", "my documents",
    "my pictures", "my photos", "file cabinet", "export", "exports", "import", "imports", "takeout",
    "google photos", "icloud photos", "whatsapp images", "whatsapp video", "whatsapp", "sent", "private", "media",
    "phone", "iphone", "android", "screenshots", "originals", "original", "edited", "files", "data", "stuff",
    "archive", "archives", "old", "new", "copy", "copies", "upload", "uploads", "shared", "users", "user", "home",
    "videos", "video", "movies", "music", "scans", "scanned", "photos2", "all photos", "photo library",
    "photos library", "masters", "previews", "thumbnails", "thumbs", "resources", "batch", "batches",
}
_GENERIC_FOLDER_RE = re.compile(
    r"^(\d{3}[a-z_]{5}|\d{3}_\d{4}|\d{3}apple|\d{3}cano[n]?|\d{3}msdcf|batch[\s_-]*\d+|part[\s_-]*\d+|"
    r"disk[\s_-]*\d+|cd[\s_-]*\d+|dvd[\s_-]*\d+|vol(ume)?[\s_-]*\d+|[0-9a-f]{8,}|[\d\s._-]+|"
    r"photos from \d{4}|photos? \d{4})$",
    re.I,
)
_CAMERA_NAME_RE = re.compile(
    r"^(img|image|dsc|dscn|dscf|dsci|pxl|mvimg|vid|video|mov|p|pic|pict|picture|photo|sam|gopr|gp|gh\d|dji|wp|"
    r"scan|screenshot|screen shot|screen recording|whatsapp image|whatsapp video|signal|sdc|cimg|imag|hpim|"
    r"pano|burst|cover|edited|copy|file|document|doc|untitled|new|thumb|_mg|mg|mvi|mah|sny|kif|clip|rec)"
    r"[\s_\-.()]*([\d\s_\-.()]|wa|edited|copy|pro|hdr|e)*$",
    re.I,
)
_UUIDISH_RE = re.compile(r"^[0-9a-f]{8}(-?[0-9a-f]{4}){3}-?[0-9a-f]{12}$|^[0-9a-f\-_]{16,}$", re.I)


# ---------------------------------------------------------------- dates
def _valid(y: int, m: int = 1, d: int = 1) -> bool:
    if not (1900 <= y <= datetime.now().year + 1 and 1 <= m <= 12 and 1 <= d <= 31):
        return False
    try:
        datetime(y, m, d)
        return True
    except ValueError:
        return False


# a time straight after a YYYYMMDD-style date: _164338, _06_43_31, -06-43, T10:10:10, 101010123 (ms)
_TIME_AFTER = r"(?:[-_. T]?([01]\d|2[0-3])[-_.:]?([0-5]\d)(?:[-_.:]?([0-5]\d))?(?:\d{1,3})?(?!\d))"


# Dates cameras show when their clock was never set (#25): 1 January of these years,
# at around midnight or noon (or with no time at all).
DEFAULT_CLOCK_YEARS = {1970, 1980, 2000, 2001, 2002, 2003, 2004, 2005, 2006, 2007, 2008, 2009, 2010}
DEFAULT_CLOCK_HOURS = {"00", "01", "12"}


def is_default_clock(meta_date: str | None) -> bool:
    """True for an EXIF-style date that is probably a camera's unset clock, e.g. 2006-01-01 12:00:22."""
    if not meta_date or len(meta_date) < 10 or meta_date[4:10] != "-01-01":
        return False
    try:
        year = int(meta_date[:4])
    except ValueError:
        return False
    hour = meta_date[11:13]
    return year in DEFAULT_CLOCK_YEARS and (not hour or hour in DEFAULT_CLOCK_HOURS)


def far_apart(date: str, exif_day: str) -> bool:
    """True if `date` (YYYY, YYYY-MM or YYYY-MM-DD...) is more than a year from `exif_day` (YYYY-MM-DD)."""
    from datetime import date as _d, timedelta

    try:
        e = _d.fromisoformat(exif_day[:10])
        y = int(date[:4])
        if len(date) >= 10:
            start = end = _d.fromisoformat(date[:10])
        elif len(date) >= 7:
            m = int(date[5:7])
            start = _d(y, m, 1)
            end = (_d(y + (m == 12), m % 12 + 1, 1)) - timedelta(days=1)
        else:
            start, end = _d(y, 1, 1), _d(y, 12, 31)
    except ValueError:
        return False
    year = timedelta(days=365)
    return e < start - year or e > end + year


def name_date_of(meta_date: str | None) -> str | None:
    """'2016-05-15 06:43:31' -> '2016-05-15_064331' (no time if 00:00:00 or none)."""
    if not meta_date:
        return None
    date = meta_date[:10]
    tm = meta_date[11:19]
    if re.fullmatch(r"\d{2}:\d{2}:\d{2}", tm) and tm != "00:00:00":
        return f"{date}_{tm.replace(':', '')}"
    return date


def time_after_date(text: str) -> str | None:
    """HHMMSS (or HHMM) right after the first YYYYMMDD-style date in text, if any.

    Separated (06_43_31, 06-43) or one run of exactly 4, 6 or 9 digits (2359, 164338,
    101010123 with milliseconds); any other digit run is a counter, not a time.
    """
    d = re.search(r"(?<!\d)(?:19|20)\d{2}[-_. ]?\d{2}[-_. ]?\d{2}", text)
    if not d:
        return None
    rest = text[d.end():]
    m = re.match(r"[-_. T]?(\d{2})[-_.:](\d{2})(?:[-_.:](\d{2}))?(?!\d)", rest)
    if m:
        hh, mm, ss = m.group(1), m.group(2), m.group(3) or ""
    else:
        m = re.match(r"[-_. T]?(\d{4}|\d{6}|\d{9})(?!\d)", rest)
        if not m:
            return None
        hh, mm, ss = m.group(1)[:2], m.group(1)[2:4], m.group(1)[4:6]
    if not (int(hh) < 24 and int(mm) < 60 and (not ss or int(ss) < 60)):
        return None
    if int(hh + mm + (ss or "0")) == 0:
        return None
    return hh + mm + ss


def date_in_text(text: str, day_first: bool = True) -> str | None:
    """Find a date in a file or folder name. Returns YYYY-MM-DD, YYYY-MM or YYYY."""
    t = text
    # YYYYMMDDHHMMSS in one run (e.g. DVR_..._20121124004613_...)
    for m in re.finditer(r"(?<!\d)((?:19|20)\d{2})(\d{2})(\d{2})(?:[01]\d|2[0-3])[0-5]\d[0-5]\d(?!\d)", t):
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if _valid(y, mo, d):
            return f"{y:04d}-{mo:02d}-{d:02d}"
    # YYYY-MM-DD, YYYY_MM_DD, YYYY.MM.DD, YYYYMMDD (e.g. IMG_20140712_101010, PXL_20210101...)
    for m in re.finditer(r"(?<!\d)((?:19|20)\d{2})[-_. ]?(\d{2})[-_. ]?(\d{2})(?!\d)", t):
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if _valid(y, mo, d):
            return f"{y:04d}-{mo:02d}-{d:02d}"
    # DD-MM-YYYY (day first, as used in Australia) or MM-DD-YYYY
    for m in re.finditer(r"(?<!\d)(\d{1,2})[-_. /](\d{1,2})[-_. /]((?:19|20)\d{2})(?!\d)", t):
        a, b, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        d, mo = (a, b) if day_first else (b, a)
        if not _valid(y, mo, d):
            d, mo = mo, d
        if _valid(y, mo, d):
            return f"{y:04d}-{mo:02d}-{d:02d}"
    # Month name + year: "July 2014", "Jul-2014", "2014 July"
    low = t.lower()
    for m in re.finditer(r"(?<![a-z])([a-z]{3,9})[\s_.-]*((?:19|20)\d{2})(?!\d)", low):
        if m.group(1) in MONTHS and _valid(int(m.group(2)), MONTHS[m.group(1)]):
            return f"{int(m.group(2)):04d}-{MONTHS[m.group(1)]:02d}"
    for m in re.finditer(r"(?<!\d)((?:19|20)\d{2})[\s_.-]*([a-z]{3,9})(?![a-z])", low):
        if m.group(2) in MONTHS and _valid(int(m.group(1)), MONTHS[m.group(2)]):
            return f"{int(m.group(1)):04d}-{MONTHS[m.group(2)]:02d}"
    # a month name joined to the letters before it: "WTBDMay2009" (#39)
    for m in re.finditer(r"(" + _MONTH_ALT + r")[\s_.-]?((?:19|20)\d{2})(?!\d)", low):
        if _valid(int(m.group(2)), MONTHS[m.group(1)]):
            return f"{int(m.group(2)):04d}-{MONTHS[m.group(1)]:02d}"
    # YYYY-MM
    for m in re.finditer(r"(?<!\d)((?:19|20)\d{2})[-_.](\d{2})(?!\d)", t):
        if _valid(int(m.group(1)), int(m.group(2))):
            return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}"
    # A year on its own
    for m in re.finditer(r"(?<![\d])((?:19|20)\d{2})(?![\d])", t):
        if _valid(int(m.group(1))):
            return f"{int(m.group(1)):04d}"
    return None


def _folder_years(folders: list[str]) -> set[int]:
    years = set()
    for f in folders:
        years.update(int(y) for y in re.findall(r"(?<!\d)((?:19|20)\d{2})(?!\d)", f))
    return years


def ddmmyy_in(stem: str, folders: list[str], day_first: bool = True) -> tuple[str, str] | None:
    """(YYYY-MM-DD, the 6 digits) for a DDMMYY number in a file name (#29).

    Only when it is a valid date whose year is within one year of a year in the
    folder names: on their own, 6-digit numbers are as likely to be counters.
    """
    years = _folder_years(folders)
    if not years:
        return None
    for m in re.finditer(r"(?<!\d)(\d{2})(\d{2})(\d{2})(?!\d)", stem):
        a, b, yy = int(m.group(1)), int(m.group(2)), int(m.group(3))
        d, mo = (a, b) if day_first else (b, a)
        y = 2000 + yy if 2000 + yy <= datetime.now().year + 1 else 1900 + yy
        if _valid(y, mo, d) and any(abs(y - fy) <= 1 for fy in years):
            return f"{y:04d}-{mo:02d}-{d:02d}", m.group(0)
    return None


def date_from_path(filename: str, folders: list[str], day_first: bool = True) -> tuple[str, str] | None:
    """(date, source) from the file name, then folders deepest first.

    A year folder with a month folder below it (2014/07) is combined.
    """
    stem = filename.rsplit(".", 1)[0] if "." in filename.lstrip(".") else filename
    found = date_in_text(stem, day_first)
    if not found or len(found) < 10:
        short = ddmmyy_in(stem, folders, day_first)
        if short:
            return short[0], "filename"
    if found:
        tm = time_after_date(stem) if len(found) == 10 else None
        if tm and re.sub(r"\D", "", found) in re.sub(r"\D", "", stem):
            found = f"{found}_{tm}"
        return found, "filename"
    for i in range(len(folders) - 1, -1, -1):
        found = date_in_text(folders[i], day_first)
        if found:
            if len(found) == 4 and i + 1 < len(folders):
                mm = re.fullmatch(r"(\d{1,2})(?:[\s_.-].*)?", folders[i + 1])
                month = int(mm.group(1)) if mm else MONTHS.get(folders[i + 1].strip().lower()[:9])
                if month and 1 <= month <= 12:
                    found = f"{found}-{month:02d}"
            return found, "folder"
    return None


def date_from_mtime(mtime: float, tz: ZoneInfo) -> str:
    try:
        return datetime.fromtimestamp(mtime, tz).strftime("%Y-%m-%d")
    except (OverflowError, OSError, ValueError):
        return "0000-00-00"


# ---------------------------------------------------------------- smartname
def clean_part(text: str) -> str:
    """Letters (accents and macrons kept), digits and hyphens only; & becomes "and".

    Everything else - brackets, commas, apostrophes, @, dots ... - is removed, and
    runs of spaces/underscores/removed characters become a single hyphen.
    """
    text = unicodedata.normalize("NFC", text)
    text = text.replace("&", " and ")
    text = re.sub(r"['\u2018\u2019\u02bc`\u00b4]", "", text)  # apostrophes join the word: you're -> youre
    text = "".join(ch if (ch.isalnum() or ch == "-") else " " for ch in text)
    text = re.sub(r"[\s-]+", "-", text.strip())
    return text.strip("-")


def cut_at_hyphen(text: str, limit: int) -> str:
    """Shorten to at most `limit` characters, cutting at a hyphen rather than mid-word."""
    if len(text) <= limit:
        return text
    if text[limit] == "-":
        return text[:limit].rstrip("-")
    cut = text[:limit]
    head = cut.rsplit("-", 1)[0] if "-" in cut else cut  # one long word: no choice but to cut it
    return head.rstrip("-") or cut


def _same_date(token: str, used: str) -> bool:
    """Does the date written in `token` agree with the date used for the name, as far as both go?"""
    d = date_in_text(token)
    if not d:
        return True  # not really a date we can compare: treat as matching (strip it, as before)
    u = used[:10]
    n = min(len(d), len(u))
    return d[:n] == u[:n]


def _strip_dates(text: str, used: str | None = None) -> str:
    """Remove dates (and a time right after them) from a name.

    With `used` (the date the new name carries), only dates that agree with it are
    removed; a different date is part of what the file is about and stays (#47):
    "Thelma Reynolds 1984" dated 2015-09-16 keeps 1984.
    """
    def drop(m: re.Match) -> str:
        return " " if used is None or _same_date(m.group(0), used) else m.group(0)

    month = "(?:" + _MONTH_ALT + ")"
    t = re.sub(r"(?<!\d)(?:19|20)\d{2}[-_. ]?\d{2}[-_. ]?\d{2}" + _TIME_AFTER + "?(?!\\d)", drop, text)
    t = re.sub(r"(?<!\d)\d{1,2}[-_. /]\d{1,2}[-_. /](?:19|20)\d{2}(?!\d)", drop, t)
    t = re.sub(rf"(?i)(?<![a-z]){month}[\s_.-]*(?:19|20)\d{{2}}(?!\d)", drop, t)
    t = re.sub(rf"(?i)(?<!\d)(?:19|20)\d{{2}}[\s_.-]*{month}(?![a-z])", drop, t)
    t = re.sub(r"(?<!\d)(?:19|20)\d{2}(?:[-_.]\d{2})?(?!\d)", drop, t)
    def lone_month_goes(w: str) -> bool:
        m = MONTHS.get(w.strip().lower())
        if m is None:
            return False
        return used is None or (len(used) >= 7 and used[5:7] == f"{m:02d}")

    words = [w for w in re.split(r"(\s+)", t) if not lone_month_goes(w)]
    t = re.sub(r"\s+", " ", "".join(words)).strip(" -_.,()[]")
    # joining words left at either end once dates are gone: "2001 & 2002 papers" -> "papers" (#28)
    edge = r"(?:and|&|to|til|till|until|-|\u2013|\u2014)"
    t = re.sub(rf"^(?:{edge}(?:[\s_]+|$))+", "", t, flags=re.I)
    t = re.sub(rf"(?:(?:^|[\s_]+){edge})+$", "", t, flags=re.I)
    return t.strip(" -_.,()[]")


def meaningful_folder(name: str, used: str | None = None) -> str | None:
    base = name.strip()
    if not base or base.lower() in GENERIC_FOLDERS or _GENERIC_FOLDER_RE.match(base):
        return None
    base = _strip_dates(base, used)
    if not base or base.lower() in GENERIC_FOLDERS or _GENERIC_FOLDER_RE.match(base):
        return None
    if not re.search(r"[^\W\d_]{2}", base):
        return None
    return base


_HEX_ID_RE = re.compile(
    r"(?<![0-9A-Za-z])(?:[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}|[0-9A-Fa-f]{16,})"
    r"(?![0-9A-Za-z])")


def drop_hex_ids(text: str) -> str:
    """Remove UUIDs and runs of 16+ hex characters: they say nothing to a person (#38)."""
    return _HEX_ID_RE.sub(" ", text)


def descriptive_filename(stem: str, keep_dates: bool = False, used: str | None = None) -> str | None:
    s = stem.strip()
    if not s or _CAMERA_NAME_RE.match(s) or _UUIDISH_RE.match(s):
        return None
    if not keep_dates:
        s = _strip_dates(s, used)
    s = re.sub(r"^(img|dsc|pxl|vid|scan|screenshot|whatsapp image)[\s_-]*", "", s, flags=re.I)
    s = re.sub(r"[\s_-]*(\(\d+\)|copy|edited|-e)$", "", s, flags=re.I)
    if not s or _CAMERA_NAME_RE.match(s) or not re.search(r"[^\W\d_]{3}", s):
        return None
    return s


def smartname(place: str | None, title: str | None, folders: list[str], stem: str,
              max_len: int = 80, keep_dates: bool = False, used_date: str | None = None) -> tuple[str, str]:
    """(smartname, source). Source names what it was built from, e.g. 'gps+folder'.

    keep_dates keeps years in the file name part (ebook titles: "Red Inferno 1945").
    """
    pieces: list[tuple[str, str]] = []
    if place:
        pieces.append((place, "gps"))
    if title:
        pieces.append((title, "metadata"))
    else:
        # #49: folder names lose every date (export/batch dates like "inbox - 20-2-2022"); only the file
        # name keeps a date that differs from the one used ("Thelma Reynolds 1984")
        found = [f for f in (meaningful_folder(x) for x in folders) if f]
        if found:
            pieces.append(("-".join(found[-2:]), "folder"))
        desc = descriptive_filename(stem, keep_dates, used_date)
        if desc:
            pieces.append((desc, "filename"))
    if not pieces:
        pieces = [(stem, "original-name")]
    parts, seen = [], set()
    for text, _src in pieces:
        c = clean_part(drop_hex_ids(text))
        if c and c.lower() not in seen:
            parts.append(c)
            seen.add(c.lower())
    name = drop_repeats("-".join(parts)) or clean_part(stem) or "file"
    name = cut_at_hyphen(name, max_len)
    return name, "+".join(src for _t, src in pieces)


def drop_repeats(name: str) -> str:
    """A run of words repeated straight after itself appears once (#43):
    Dallas-2-Dallas-2-003 -> Dallas-2-003, Dansey-Dansey-Census -> Dansey-Census.
    Runs of numbers alone are left (Flat-1-1)."""
    words = [w for w in name.split("-") if w]
    changed = True
    while changed:
        changed = False
        for k in range(len(words) // 2, 0, -1):
            for i in range(len(words) - 2 * k + 1):
                run = words[i:i + k]
                if [w.lower() for w in run] == [w.lower() for w in words[i + k:i + 2 * k]] \
                        and any(not w.isdigit() for w in run):
                    del words[i + k:i + 2 * k]
                    changed = True
                    break
            if changed:
                break
    return "-".join(words)


def with_original_name(smart: str, stem: str, max_len: int = 80) -> str:
    """smart + the original file name (cleaned) at the end, for files going to quarantine (#37).

    The original name is never cut; the rest is shortened to make room.
    """
    orig = clean_part(stem)
    if not orig or orig.lower() == smart.lower() or smart.lower().endswith("-" + orig.lower()):
        return smart or orig or "file"
    room = max_len - len(orig) - 1
    head = cut_at_hyphen(smart, room) if room > 0 else ""
    return f"{head}-{orig}" if head else orig


_GOOD_EXT_RE = re.compile(r"^[a-z0-9_]{1,15}$")


def build_name(pid: str, date: str, smart: str, ext: str) -> str:
    if ext and not _GOOD_EXT_RE.match(ext):
        # an odd "extension" (spaces, symbols, e.g. "xls whakapapa") is part of the name, not an extension
        smart = "-".join(p for p in (smart, clean_part(ext)) if p)
        ext = ""
    name = f"{pid}_{date}_{smart}"
    suffix = f".{ext}" if ext else ""
    # keep the whole name well inside the 255-byte limit of most file systems
    while len((name + suffix).encode("utf-8")) > 200 and len(smart) > 1:
        smart = cut_at_hyphen(smart, len(smart) - 1)
        name = f"{pid}_{date}_{smart}"
    return name + suffix


# ---------------------------------------------------------------- places
class Geocoder:
    """Offline GPS -> place name, using the reverse_geocoder package (GeoNames cities)."""

    def __init__(self, enabled: bool = True):
        self.rg = None
        self.loaded = False
        if enabled:
            try:
                import reverse_geocoder

                self.rg = reverse_geocoder
            except Exception:  # pragma: no cover - optional dependency
                self.rg = None

    @property
    def available(self) -> bool:
        return self.rg is not None

    def places(self, coords: list[tuple[float, float]]) -> list[str | None]:
        if not coords or self.rg is None:
            return [None] * len(coords)
        first = not self.loaded
        if first:
            print("Loading place names (offline)...", file=sys.stderr, flush=True)
        # reverse_geocoder prints its own "Loading formatted geocoded file..." on stdout: swallow it
        with contextlib.redirect_stdout(io.StringIO()):
            results = self.rg.search(coords, mode=1, verbose=False)
        if first:
            self.loaded = True
            print("Loading place names (offline)... done", file=sys.stderr, flush=True)
        out = []
        for r in results:
            name = (r.get("name") or "").strip()
            cc = (r.get("cc") or "").strip()
            out.append(f"{name} {cc}".strip() or None)
        return out
