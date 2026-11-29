"""What phase 3 measures about an image: a small copy for the image model, perceptual hashes in all 8
orientations, the image model's fingerprint and class scores (imagepipe-ml), OCR words, crop matching, and
Ollama for the images the model is unsure about."""

from __future__ import annotations

import base64
import io
import json
import re
import shutil
import subprocess
import urllib.error
import urllib.request
import warnings

from PIL import Image, ImageOps

THUMB = 384          # the small copy sent to the image model
OCR_EDGE = 1600      # OCR reads a copy this big
TIMEOUT = 300

# (class, prompt) - SigLIP is asked how well each prompt fits; the classes' shares add up
LABELS = [
    ("photo", "a photograph of people, places, animals or things"),
    ("photo", "a scanned old printed photograph"),
    ("photo", "a page of a photo album with photographs and handwritten captions"),
    ("screenshot", "a screenshot of a phone or computer screen"),
    ("meme", "a meme: a picture with large caption text over it"),
    ("meme", "a graphic design, logo, illustration, cartoon or clip art"),
    ("document", "a scanned document, letter, form, receipt or page of text"),
    ("document", "an identity card, passport or driver licence"),
]
CLASSES = ("photo", "screenshot", "meme", "document")

# common phone/computer screen sizes (either way round)
SCREEN_SIZES = {(w, h) for a, b in [
    (750, 1334), (828, 1792), (1080, 1920), (1080, 2340), (1080, 2400), (1125, 2436), (1170, 2532),
    (1179, 2556), (1242, 2208), (1242, 2688), (1284, 2778), (1290, 2796), (1440, 2560), (1440, 3200),
    (640, 1136), (1366, 768), (1280, 720), (1280, 800), (1440, 900), (1600, 900), (1680, 1050), (1920, 1080),
    (1920, 1200), (2560, 1440), (2560, 1600), (2880, 1800), (3840, 2160), (2048, 1536), (1536, 2048),
    (2224, 1668), (2388, 1668), (2732, 2048)] for (w, h) in ((a, b), (b, a))}
SCREENSHOT_NAME = re.compile(r"(screen ?shot|screen_shot|screenshot|captura|bildschirmfoto|schermata|scrnli)", re.I)


def load(path: str, edge: int = THUMB) -> Image.Image:
    """The image turned upright (EXIF orientation) and shrunk so its long edge is at most `edge`."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        im = Image.open(path)
        try:
            im.draft("RGB", (edge * 2, edge * 2))  # JPEG: decode at a smaller scale - much faster
        except Exception:  # noqa: BLE001 - not a JPEG
            pass
        im = ImageOps.exif_transpose(im)
        im = im.convert("RGB")
        im.thumbnail((edge, edge))
        return im


def jpeg_b64(im: Image.Image) -> str:
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=90)
    return base64.b64encode(buf.getvalue()).decode("ascii")


ORIENTATIONS = (
    lambda i: i, lambda i: i.transpose(Image.Transpose.ROTATE_90), lambda i: i.transpose(Image.Transpose.ROTATE_180),
    lambda i: i.transpose(Image.Transpose.ROTATE_270), lambda i: i.transpose(Image.Transpose.FLIP_LEFT_RIGHT),
    lambda i: i.transpose(Image.Transpose.FLIP_TOP_BOTTOM), lambda i: i.transpose(Image.Transpose.TRANSPOSE),
    lambda i: i.transpose(Image.Transpose.TRANSVERSE),
)


def dhash(im: Image.Image) -> int:
    """64-bit difference hash: survives resizing and re-compression."""
    g = im.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
    px = list(g.tobytes())
    bits = 0
    for row in range(8):
        for col in range(8):
            bits = (bits << 1) | (1 if px[row * 9 + col] > px[row * 9 + col + 1] else 0)
    return bits


def hashes8(im: Image.Image) -> list[int]:
    """The hash of the image in each of its 8 rotations/mirrors (index 0 = as it is)."""
    return [dhash(f(im)) for f in ORIENTATIONS]


def hash_similarity(a: list[int], b: list[int]) -> float:
    """% similarity: b as it is, compared with a in its best-matching orientation."""
    best = min(bin(x ^ b[0]).count("1") for x in a)
    return 100.0 * (64 - best) / 64


def ocr_words(path: str) -> int:
    """Words (2+ letters/digits) Tesseract reads on the image; 0 if Tesseract isn't there."""
    if not shutil.which("tesseract"):
        return 0
    im = load(path, OCR_EDGE).convert("L")
    buf = io.BytesIO()
    im.save(buf, "PNG")
    try:
        out = subprocess.run(["tesseract", "stdin", "stdout", "--psm", "3"], input=buf.getvalue(),
                             capture_output=True, timeout=120).stdout.decode("utf-8", "replace")
    except (subprocess.TimeoutExpired, OSError):
        return 0
    return sum(1 for w in re.findall(r"[^\W_]{2,}", out))


def crop_match(small_path: str, big_path: str) -> float:
    """How well one image fits inside the other (0-100), by feature matching (OpenCV ORB + homography)."""
    try:
        import cv2
        import numpy as np
    except ImportError:
        return 0.0
    a = np.array(load(small_path, 1024).convert("L"))
    b = np.array(load(big_path, 1024).convert("L"))
    orb = cv2.ORB_create(2000)
    ka, da = orb.detectAndCompute(a, None)
    kb, db = orb.detectAndCompute(b, None)
    if da is None or db is None or len(ka) < 20 or len(kb) < 20:
        return 0.0
    matches = cv2.BFMatcher(cv2.NORM_HAMMING).knnMatch(da, db, k=2)
    good = [m for m, *rest in matches if rest and m.distance < 0.75 * rest[0].distance]
    if len(good) < 15:
        return 0.0
    src = np.float32([ka[m.queryIdx].pt for m in good]).reshape(-1, 1, 2)
    dst = np.float32([kb[m.trainIdx].pt for m in good]).reshape(-1, 1, 2)
    _h, mask = cv2.findHomography(src, dst, cv2.RANSAC, 5.0)
    if mask is None:
        return 0.0
    inliers = int(mask.sum())
    return round(100.0 * min(1.0, inliers / max(40, min(len(ka), len(kb)) * 0.25)), 1)


# -- imagepipe-ml -------------------------------------------------------------------------------
class MLError(Exception):
    pass


def _post(url: str, body: dict, timeout: int = TIMEOUT):
    req = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as exc:
        raise MLError(f"{url}: HTTP {exc.code} {exc.read(300)!r}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise MLError(f"can't reach {url}: {exc}") from exc


class ML:
    def __init__(self, url: str):
        if not url:
            raise MLError("imagepipe-ml isn't set up (Settings > External tools > imagepipe-ml)")
        self.url = url.rstrip("/")

    def health(self) -> dict:
        try:
            with urllib.request.urlopen(f"{self.url}/health", timeout=30) as r:
                return json.loads(r.read())
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            raise MLError(f"can't reach imagepipe-ml at {self.url}: {exc}") from exc

    def embed(self, images_b64: list[str]) -> tuple[list, list]:
        res = _post(f"{self.url}/embed", {"images": images_b64, "labels": [t for _c, t in LABELS]})
        return res["embeddings"], res.get("logits") or [[0.0] * len(LABELS)] * len(images_b64)


def class_scores(logits: list[float]) -> dict[str, float]:
    """The image model's logits for LABELS -> % per class (softmax, shares added per class)."""
    import math

    m = max(logits)
    exps = [math.exp(x - m) for x in logits]
    total = sum(exps) or 1.0
    out = dict.fromkeys(CLASSES, 0.0)
    for (cls, _t), e in zip(LABELS, exps):
        out[cls] += 100.0 * e / total
    return out


# -- Ollama --------------------------------------------------------------------------------------
OLLAMA_PROMPT = (
    "You sort a family photo library. Look at this image and answer with JSON only: "
    '{"category": one of "photo", "screenshot", "meme", "document", "confidence": one of "high", "medium", "low", '
    '"why": a few words}. '
    "photo = a real photograph, including scans of old printed photos and photo-album pages with handwritten "
    "captions. screenshot = a capture of a phone or computer screen. meme = a meme, graphic, logo, illustration or "
    "cartoon. document = a letter, form, receipt, page of text, ID card or passport."
)


def ask_ollama(url: str, model: str, im: Image.Image) -> dict:
    """{category, confidence, why} from a vision model on Ollama."""
    res = _post(f"{url.rstrip('/')}/api/generate", {
        "model": model, "prompt": OLLAMA_PROMPT, "images": [jpeg_b64(im)], "stream": False, "format": "json",
        "options": {"temperature": 0}}, timeout=600)
    try:
        ans = json.loads(res.get("response") or "{}")
    except ValueError:
        ans = {}
    cat = str(ans.get("category", "")).lower().strip()
    conf = str(ans.get("confidence", "")).lower().strip()
    return {"category": cat if cat in CLASSES else "", "confidence": conf if conf in ("high", "medium", "low") else "low",
            "why": str(ans.get("why", ""))[:200]}
