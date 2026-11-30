"""Every place a file can end up - the "endpoints" (0.9.9, #119).

ImagePipe is meant to grow into a pipeline for every kind of file, so destinations are not hard-coded per tab:
this module lists them all - every sorted category (built-in and your own, each with whatever pipeline it feeds),
every excluded folder and every quarantine folder - and which of them appear in the Review tab's **Move to** list
(Settings > Endpoints, `endpoints.move_list`). A category added later is listed automatically, unticked.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from imagepipe.triage.config import QUARANTINE_REASONS

# excluded folders, with what they are for
EXCLUDED = {
    "01-exact-dup": "byte-identical copy", "02-pixel-dup": "same pixels", "06-screenshot": "screenshot",
    "07-meme-graphic": "meme or graphic", "08-size-dup": "similar duplicate", "09-small-no-match": "small, no match",
    "10-corrupt": "corrupt", "12-blurry-accidental": "blurry or accidental", "14-sidecars": "merged sidecar",
    "17-write-failed": "ID couldn't be written", "18-junk": "junk - removed on purpose",
    "album-page-split": "album page split", "album-reprocessed": "album page re-exported",
    "pdf-source": "PDF split into photos", "pdf-reprocessed": "PDF page re-exported",
    "triage-duplicate": "triage duplicate",
}
QUARANTINE = tuple(QUARANTINE_REASONS) + ("pdf-uncertain", "uncertain", "unsupported")
# off by default (decided 1 Dec 2026): only make sense when a particular job does them
NOT_LISTED = {
    "excluded/01-exact-dup", "excluded/02-pixel-dup", "excluded/08-size-dup", "excluded/09-small-no-match",
    "excluded/12-blurry-accidental", "excluded/14-sidecars", "excluded/17-write-failed",
    "excluded/album-page-split", "excluded/album-reprocessed", "excluded/pdf-source", "excluded/pdf-reprocessed",
    "excluded/triage-duplicate", "quarantine/unsupported",
    "sorted/fonts", "sorted/software", "sorted/disk-images", "sorted/other-known",
}
# the built-in categories ticked by default; a category you add later starts unticked
DEFAULT_CATEGORIES_ON = ("images", "raw", "specials", "video", "audio", "documents", "ebooks", "email", "code",
                         "web-pages")


@dataclass(frozen=True)
class Endpoint:
    key: str           # sorted/<category> | excluded/<folder> | quarantine/<folder>
    label: str
    kind: str          # sorted | excluded | quarantine

    @property
    def name(self) -> str:
        return self.key.split("/", 1)[1]


def all_endpoints(cfg) -> list[Endpoint]:
    out = []
    cats = list((cfg.triage.categories if cfg.triage is not None else {}) or {})
    for c in cats:
        pipe = (cfg.triage.categories[c] or {}).get("pipeline") or "none"
        out.append(Endpoint(f"sorted/{c}", f"{c}" + (f" ({pipe} pipeline)" if pipe != "none" else ""), "sorted"))
    for f, what in EXCLUDED.items():
        out.append(Endpoint(f"excluded/{f}", f"excluded: {f} - {what}", "excluded"))
    for q in QUARANTINE:
        out.append(Endpoint(f"quarantine/{q}", f"quarantine: {q}", "quarantine"))
    return out


def default_move_list(cfg) -> list[str]:
    out = []
    for e in all_endpoints(cfg):
        if e.key in NOT_LISTED:
            continue
        if e.kind == "sorted" and e.name not in DEFAULT_CATEGORIES_ON:
            continue
        out.append(e.key)
    return out


def move_list(cfg) -> list[Endpoint]:
    """The endpoints shown in the Review tab's Move to list, in a fixed order (sorted, excluded, quarantine)."""
    chosen = cfg.endpoints_move_list if getattr(cfg, "endpoints_move_list", None) is not None else \
        default_move_list(cfg)
    return [e for e in all_endpoints(cfg) if e.key in set(chosen)]


def path_of(cfg, key: str) -> tuple[Path, str]:
    """(folder, excluded reason recorded in the manifest) for an endpoint key."""
    kind, name = key.split("/", 1)
    tc = cfg.triage
    if kind == "sorted":
        if name not in (tc.categories or {}):
            raise ValueError(f"no category '{name}'")
        return tc.bucket_dir(name), f"moved-to-{name}" if name != "documents" else "05-document"
    if kind == "excluded":
        if name not in EXCLUDED:
            raise ValueError(f"no excluded folder '{name}'")
        return tc.sorted_dir / "excluded" / name, name
    if kind == "quarantine":
        if name not in QUARANTINE:
            raise ValueError(f"no quarantine folder '{name}'")
        return tc.bucket_dir(f"quarantine/{name}"), "13-uncertain" if name == "uncertain" else f"quarantine-{name}"
    raise ValueError(f"unknown endpoint '{key}'")


def proposal_key(proposal: str) -> str:
    """The endpoint for a phase 3 classify proposal (06-screenshot, documents, quarantine/uncertain ...)."""
    if proposal == "documents":
        return "sorted/documents"
    if proposal.startswith("quarantine/"):
        return proposal
    return f"excluded/{proposal}"
