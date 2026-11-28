"""The `phase2:` section of the config file."""

from __future__ import annotations

from dataclasses import dataclass

from imagepipe.config import ConfigError


@dataclass
class Phase2Config:
    # Off until the PhotoPrism export exists: phase 2 refuses to run while this is false.
    enabled: bool = False
    batch_size: int = 2000          # a month with more photos than this is split; undated go in batches this big
    burst_gap_seconds: int = 2      # photos from one camera this close together are a burst...
    burst_min: int = 3              # ...when there are at least this many in a row
    low_res_pixels: int = 1000      # a photo whose long edge is shorter than this is flagged low resolution
    file_name: str = "{id}"         # phase 2 renames kept photos to this (+ extension); must start with {id}
    library_folders: str = "{year}/{year}-{month}"   # folders in the library (used when photos move there)


KNOWN = set(Phase2Config.__dataclass_fields__)


def parse_phase2(data) -> Phase2Config:
    if data is None:
        return Phase2Config()
    if not isinstance(data, dict):
        raise ConfigError("'phase2' must be a mapping")
    unknown = {str(k) for k in data} - KNOWN
    if unknown:
        raise ConfigError(f"Unknown key(s) in 'phase2': {', '.join(sorted(unknown))}")
    try:
        cfg = Phase2Config(
            enabled=bool(data.get("enabled", False)),
            batch_size=int(data.get("batch_size", 2000)),
            burst_gap_seconds=int(data.get("burst_gap_seconds", 2)),
            burst_min=int(data.get("burst_min", 3)),
            low_res_pixels=int(data.get("low_res_pixels", 1000)),
            file_name=str(data.get("file_name") or "{id}").strip(),
            library_folders=str(data.get("library_folders") or "{year}/{year}-{month}").strip().strip("/"),
        )
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"phase2: {exc}") from exc
    if cfg.batch_size < 10:
        raise ConfigError("phase2.batch_size must be at least 10")
    if cfg.burst_min < 2:
        raise ConfigError("phase2.burst_min must be at least 2")
    if cfg.burst_gap_seconds < 0 or cfg.low_res_pixels < 0:
        raise ConfigError("phase2.burst_gap_seconds and phase2.low_res_pixels can't be negative")
    from imagepipe.phase2 import names

    try:
        names.check_file_template(cfg.file_name)
        names.check_folder_template(cfg.library_folders)
    except ValueError as exc:
        raise ConfigError(f"phase2: {exc}") from exc
    return cfg
