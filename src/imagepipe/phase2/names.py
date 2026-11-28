"""File-name and library-folder templates (decided 29 Nov 2026).

File names (phase 2, before digiKam): the template must start with {id}, so every name is unique
and a missing value can simply drop out. Default "{id}" -> IP01JDX4K9M2Q7R3T5V8.jpg.

    {id}        the pipeline ID
    {date}      2015-06-14          {time}   153012
    {year}      2015   {month} 06   {day}    14
    {original}  the photo's first name (before triage or PhotoPrism), without its extension
    {camera}    camera model
    {place}     place name from the photo's GPS (offline lookup)

Library folders (used when photos move into the library): tokens {year}, {month}, {day};
a photo with no date goes to "undated". Default "{year}/{year}-{month}".

Values are cleaned for file names (letters, digits and hyphens; spaces become hyphens). A token
with no value is dropped together with the separator in front of it.
"""

from __future__ import annotations

import re
import unicodedata

FILE_TOKENS = ("id", "date", "time", "year", "month", "day", "original", "camera", "place")
FOLDER_TOKENS = ("year", "month", "day")
DEFAULT_FILE = "{id}"
DEFAULT_FOLDERS = "{year}/{year}-{month}"
UNDATED = "undated"
TOKEN_RE = re.compile(r"\{([a-z]+)\}")
SEPARATORS = "-_. "
MAX_STEM = 180


def _check(template: str, allowed: tuple[str, ...], what: str) -> None:
    if not template or not template.strip():
        raise ValueError(f"The {what} template is empty")
    unknown = [t for t in TOKEN_RE.findall(template) if t not in allowed]
    if unknown:
        raise ValueError(f"Unknown token(s) in the {what} template: {', '.join('{' + t + '}' for t in unknown)} "
                         f"(allowed: {', '.join('{' + t + '}' for t in allowed)})")
    stray = TOKEN_RE.sub("", template)
    if "{" in stray or "}" in stray:
        raise ValueError(f"Unmatched {{ or }} in the {what} template")


def check_file_template(template: str) -> None:
    _check(template, FILE_TOKENS, "file name")
    if not template.startswith("{id}"):
        raise ValueError("The file name template must start with {id} (every name stays unique)")
    if "/" in template or "\\" in template:
        raise ValueError("The file name template can't contain / or \\ (folders are set separately)")
    if re.search(r"[^A-Za-z0-9{}\-_. ]", TOKEN_RE.sub("", template)):
        raise ValueError("Between tokens, the file name template may only use letters, digits, - _ . and spaces")


def check_folder_template(template: str) -> None:
    _check(template, FOLDER_TOKENS, "library folder")
    if template.startswith("/") or ".." in template.split("/"):
        raise ValueError("The library folder template must be a relative path without '..'")
    if re.search(r"[^A-Za-z0-9{}\-_. /]", TOKEN_RE.sub("", template)):
        raise ValueError("The library folder template may only use letters, digits, - _ . / and spaces")


def clean(value) -> str:
    """A value made safe for a file name: letters (accents kept), digits and hyphens."""
    text = unicodedata.normalize("NFC", str(value or "")).strip()
    text = text.replace("&", " and ")
    text = re.sub(r"[^\w]+", "-", text, flags=re.UNICODE).replace("_", "-")
    return re.sub(r"-{2,}", "-", text).strip("-")


def date_parts(date_taken: str | None) -> dict:
    """From the manifest's 'YYYY:MM:DD HH:MM:SS' (or with dashes)."""
    m = re.match(r"^(\d{4})[:-](\d{2})[:-](\d{2})(?:[ T](\d{2}):(\d{2}):(\d{2}))?", str(date_taken or ""))
    if not m or m.group(1) == "0000":
        return {}
    y, mo, d, hh, mm, ss = m.groups()
    out = {"year": y, "month": mo, "day": d, "date": f"{y}-{mo}-{d}"}
    if hh is not None:
        out["time"] = f"{hh}{mm}{ss}"
    return out


def _render(template: str, values: dict) -> str:
    # each token takes the separator text before it; a token with no value drops that separator too
    out, pos = [], 0
    for m in TOKEN_RE.finditer(template):
        lead = template[pos:m.start()]
        value = values.get(m.group(1)) or ""
        if value:
            out.append(lead + value)
        elif lead.strip(SEPARATORS):  # literal text (not just separators) is kept
            out.append(lead.rstrip(SEPARATORS) if out else lead)
        pos = m.end()
    out.append(template[pos:])
    text = "".join(out)
    text = re.sub(r"([-_. ])\1+", r"\1", text)
    return text.strip(SEPARATORS)


def file_stem(template: str, pid: str, date_taken: str | None = None, original: str | None = None,
              camera: str | None = None, place: str | None = None) -> str:
    """The new file name without its extension."""
    values = {k: v for k, v in date_parts(date_taken).items()}
    values.update(id=pid, original=clean(original), camera=clean(camera), place=clean(place))
    values = {k: (clean(v) if k not in ("id",) else v) for k, v in values.items()}
    stem = _render(template, values)
    if not stem.startswith(pid):
        stem = pid
    return stem[:MAX_STEM].rstrip(SEPARATORS)


def folder(template: str, date_taken: str | None) -> str:
    """The library folder (relative) for a photo; photos with no date go to 'undated'."""
    parts = date_parts(date_taken)
    if not parts:
        return UNDATED
    return TOKEN_RE.sub(lambda m: parts.get(m.group(1), ""), template).strip("/")


SAMPLE = {"pid": "IP01JDX4K9M2Q7R3T5V8", "date_taken": "2015:06:14 15:30:12", "original": "IMG_0042.JPG",
          "camera": "iPhone 6", "place": "Taupo NZ"}


def example_file(template: str) -> str:
    return file_stem(template, SAMPLE["pid"], SAMPLE["date_taken"], "IMG_0042", SAMPLE["camera"],
                     SAMPLE["place"]) + ".jpg"
