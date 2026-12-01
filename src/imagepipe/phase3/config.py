"""Settings for phase 3 (stages 5 and 6, RAW working copies): the `phase3` section."""

from __future__ import annotations

from dataclasses import dataclass, fields

from imagepipe.config import ConfigError


@dataclass
class Phase3Config:
    auto_similarity: float = 97.0     # % - a duplicate is moved automatically at or above this (both checks)
    review_similarity: float = 90.0   # % - from here up to auto_similarity it goes to the Review tab
    classify_auto: float = 90.0       # % - a screenshot/meme/document call this sure is applied automatically
    classify_review: float = 60.0     # % - below this the image model is unsure: Ollama is asked
    ocr_words: int = 20               # words read on an image that support a 'document' call
    min_free_gpu_mb: int = 3000       # phase 3 won't start with less free GPU memory than this
    ml_batch: int = 32                # images per call to imagepipe-ml
    workers: int = 6                  # threads preparing images
    use_ollama: bool = True           # ask Ollama about unsure images (if it is set up)
    album_score: float = 0.05         # camera photos with this album/collage score (0-100) or more get the album question
    service_wait_minutes: int = 60    # Ollama / imagepipe-ml down: wait and retry this long before stopping (#115)
    ollama_box_shrink_mm: float = 3.0  # Ollama's photo boxes made this much smaller on every side (#127)


def parse_phase3(data) -> Phase3Config:
    if data is None:
        return Phase3Config()
    if not isinstance(data, dict):
        raise ConfigError("'phase3' must be a mapping")
    known = {f.name for f in fields(Phase3Config)}
    unknown = {str(k) for k in data} - known
    if unknown:
        raise ConfigError(f"Unknown key(s) in 'phase3': {', '.join(sorted(unknown))}")
    d = Phase3Config()
    try:
        cfg = Phase3Config(
            auto_similarity=float(data.get("auto_similarity", d.auto_similarity)),
            review_similarity=float(data.get("review_similarity", d.review_similarity)),
            classify_auto=float(data.get("classify_auto", d.classify_auto)),
            classify_review=float(data.get("classify_review", d.classify_review)),
            ocr_words=int(data.get("ocr_words", d.ocr_words)),
            min_free_gpu_mb=int(data.get("min_free_gpu_mb", d.min_free_gpu_mb)),
            ml_batch=int(data.get("ml_batch", d.ml_batch)),
            workers=int(data.get("workers", d.workers)),
            use_ollama=bool(data.get("use_ollama", d.use_ollama)),
            album_score=float(data.get("album_score", d.album_score)),
            service_wait_minutes=int(data.get("service_wait_minutes", d.service_wait_minutes)),
            ollama_box_shrink_mm=float(data.get("ollama_box_shrink_mm", d.ollama_box_shrink_mm)),
        )
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"phase3: {exc}") from exc
    if not 50 <= cfg.review_similarity <= cfg.auto_similarity <= 100:
        raise ConfigError("phase3: need 50 <= review_similarity <= auto_similarity <= 100")
    if not 0 <= cfg.classify_review <= cfg.classify_auto <= 100:
        raise ConfigError("phase3: need 0 <= classify_review <= classify_auto <= 100")
    if not 0 <= cfg.ollama_box_shrink_mm <= 50:
        raise ConfigError("phase3: ollama_box_shrink_mm must be 0-50")
    if not 0 <= cfg.album_score <= 100:
        raise ConfigError("phase3: album_score must be 0-100")
    if cfg.ml_batch < 1 or cfg.workers < 1 or cfg.min_free_gpu_mb < 0 or cfg.ocr_words < 0:
        raise ConfigError("phase3: ml_batch and workers must be at least 1; the others can't be negative")
    return cfg
