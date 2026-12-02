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
import threading
import urllib.error
import urllib.request
import warnings
from collections import OrderedDict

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
# Scored alongside LABELS (SigLIP scores each label on its own, so these don't change the class scores): a photo
# whose best album score reaches phase3.album_score is asked of Ollama even if a camera took it.
ALBUM_LABELS = [
    "a scanned page holding several separate photographs",
    "a collage of several different photos",
    "a photo album page with several photo prints on it",
]

# common phone/computer screen sizes (either way round)
SCREEN_SIZES = {(w, h) for a, b in [
    (750, 1334), (828, 1792), (1080, 1920), (1080, 2340), (1080, 2400), (1125, 2436), (1170, 2532),
    (1179, 2556), (1242, 2208), (1242, 2688), (1284, 2778), (1290, 2796), (1440, 2560), (1440, 3200),
    (640, 1136), (1366, 768), (1280, 720), (1280, 800), (1440, 900), (1600, 900), (1680, 1050), (1920, 1080),
    (1920, 1200), (2560, 1440), (2560, 1600), (2880, 1800), (3840, 2160), (2048, 1536), (1536, 2048),
    (2224, 1668), (2388, 1668), (2732, 2048)] for (w, h) in ((a, b), (b, a))}
# Scanners write their make/model into EXIF just like cameras; they aren't evidence of a real photo (#96).
SCANNER = re.compile(
    r"scan|perfection|expression \d|epson (gt|ds|es|ff|v\d)|\bgt-\d|canoscan|lide|scanjet|scansnap|fi-\d|"
    r"plustek|opticfilm|opticbook|microtek|avision|visioneer|brother (ads|mfc|dcp)|\bmfc-|\bdcp-|"
    r"officejet|deskjet|envy|laserjet|pixma|imageclass|imagerunner|workforce|ecotank|xerox|kodak (i|s)\d|"
    r"doxie|fujitsu fi|panasonic kv|reflecta|pacific image|wolverine|kodak scanza|magicscan|film ?scanner|"
    # printer-scanners and photo-lab scanners seen in the library (30 Nov): Epson WorkForce/Stylus Office,
    # HP PSC, Canon PIXMA (MP/MG/MX/TS) and imageFORMULA (DR-), Lexmark, Noritsu and Fuji Frontier minilabs
    r"\bwf-\d|stylus office|\btx\d{3}|\bpsc ?\d|\b(mp|mg|mx|ts)\d{3}|\bdr-\d|lexmark|noritsu|"
    r"fuji photo film.*\bsp-\d|\bqss-\d",
    re.I)


def is_scanner(make: str | None, model: str | None) -> bool:
    text = f"{make or ''} {model or ''}".strip()
    return bool(text) and SCANNER.search(text) is not None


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
        try:
            im = ImageOps.exif_transpose(im)
        except Exception:  # noqa: BLE001 - damaged EXIF (#113): use the picture as stored
            im.load()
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


_ORB_CACHE: "OrderedDict[str, tuple]" = OrderedDict()
_ORB_LOCK = threading.Lock()
ORB_CACHE_SIZE = 3000  # images whose feature points are kept (a few hundred KB each)


def orb_features(path: str) -> tuple:
    """(points as an array, descriptors, (height, width)) of the 1024-px image, worked out once per image and
    remembered - a photo is often in many crop checks."""
    with _ORB_LOCK:
        hit = _ORB_CACHE.get(path)
        if hit is not None:
            _ORB_CACHE.move_to_end(path)
            return hit
    import cv2
    import numpy as np

    g = np.array(load(path, 1024).convert("L"))
    kps, des = cv2.ORB_create(2000).detectAndCompute(g, None)
    out = (np.float32([k.pt for k in kps]) if kps else np.zeros((0, 2), np.float32), des, g.shape[:2])
    with _ORB_LOCK:
        _ORB_CACHE[path] = out
        while len(_ORB_CACHE) > ORB_CACHE_SIZE:
            _ORB_CACHE.popitem(last=False)
    return out


def crop_match(small_path: str, big_path: str) -> float:
    """How well one image fits inside the other (0-100), by feature matching (OpenCV ORB + homography)."""
    return crop_relation(small_path, big_path)[0]


def crop_relation(small_path: str, big_path: str) -> tuple[float, float | None]:
    """(match 0-100, scene ratio). The scene ratio is how much of the big image's scene the small one covers:
    under 1 - the small one is cut from the big one (the big one shows more); over 1 - the small one shows more
    of the scene than the big one (the big one is the crop, just with more pixels); None - not known."""
    try:
        import cv2
        import numpy as np
    except ImportError:
        return 0.0, None
    pa, da, sa = orb_features(small_path)
    pb, db, sb = orb_features(big_path)
    if da is None or db is None or len(pa) < 20 or len(pb) < 20:
        return 0.0, None
    matches = cv2.BFMatcher(cv2.NORM_HAMMING).knnMatch(da, db, k=2)
    good = [m for m, *rest in matches if rest and m.distance < 0.75 * rest[0].distance]
    if len(good) < 15:
        return 0.0, None
    src = np.float32([pa[m.queryIdx] for m in good]).reshape(-1, 1, 2)
    dst = np.float32([pb[m.trainIdx] for m in good]).reshape(-1, 1, 2)
    hmat, mask = cv2.findHomography(src, dst, cv2.RANSAC, 5.0)
    if mask is None or hmat is None:
        return 0.0, None
    inliers = int(mask.sum())
    score = round(100.0 * min(1.0, inliers / max(40, min(len(pa), len(pb)) * 0.25)), 1)
    h, w = sa
    corners = np.float32([[0, 0], [w, 0], [w, h], [0, h]]).reshape(-1, 1, 2)
    try:
        quad = cv2.perspectiveTransform(corners, hmat)
        area = abs(float(cv2.contourArea(quad)))
    except cv2.error:
        return score, None
    big_area = float(sb[0] * sb[1])
    return score, (round(area / big_area, 3) if big_area else None)


# -- album pages (#93) ---------------------------------------------------------------------------------
PAGE_RATIOS = (1.414, 1.294, 1.25, 1.333)  # A-series, US Letter, 8x10, 4:3 flatbed beds
ALBUM_MIN_EDGE = 2400                     # page scans are big; a small picture of a page isn't checked


def page_shaped(width: int | None, height: int | None) -> bool:
    if not width or not height:
        return False
    long_, short = max(width, height), min(width, height)
    return long_ >= ALBUM_MIN_EDGE and any(abs(long_ / short - r) <= 0.04 for r in PAGE_RATIOS)


def photo_regions(path: str) -> int:
    """How many separate photos a page scan holds (2 or more = an album page that needs splitting).
    The page colour comes from the scan's largest light area (not its border, which prints may run off). Each area
    that stands out from it counts once if it is a rectangle, like a print; an area made of straight-edged blocks
    in an L, T or stepped shape is prints touching each other and counts as at least two."""
    try:
        import cv2
        import numpy as np
    except ImportError:
        return 0
    im = np.array(load(path, 1024).convert("L"))
    h, w = im.shape[:2]
    page = float(w * h)
    light = float(np.percentile(im, 92))
    if light < 170:  # no light paper showing (a dark lid, a photo filling the bed): don't guess
        return 0
    bg = float(np.median(im[im >= light - 15]))
    if (im >= bg - 25).mean() < 0.08:  # hardly any empty paper
        return 0
    blur = cv2.GaussianBlur(im, (5, 5), 0)
    mask = (blur < bg - 25).astype(np.uint8) * 255
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((7, 7), np.uint8))  # small: keeps the gaps between prints
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    n = 0
    for c in contours:
        x, y, cw, ch = cv2.boundingRect(c)
        box = float(cw * ch)
        if box < 0.03 * page:
            continue
        fill = cv2.contourArea(c) / box
        if fill >= 0.85:  # one rectangle: a print (or one document)
            n += 1
        elif box >= 0.10 * page and fill >= 0.35 and _blocky(c, cv2, np):
            n += 2  # prints touching: an L/T/stepped outline made of straight, square edges
    return n


def _blocky(c, cv2, np) -> bool:
    """An outline of 6-12 corners whose edges all run (nearly) level or upright - several prints side by side,
    not one photo with a bite out of it."""
    approx = cv2.approxPolyDP(c, 0.012 * cv2.arcLength(c, True), True).reshape(-1, 2)
    if not 6 <= len(approx) <= 12:
        return False
    for a, b in zip(approx, np.roll(approx, -1, axis=0)):
        dx, dy = abs(float(b[0] - a[0])), abs(float(b[1] - a[1]))
        if min(dx, dy) > 0.12 * max(dx, dy, 1.0):  # more than ~7 degrees off level/upright
            return False
    return True


def seam_pieces(path: str) -> int:
    """How many prints a page scan splits into along straight seams - full-length lines where one print stops and the
    next begins (prints edge to edge, or stacked in a line). Looked for inside the area that isn't empty paper."""
    try:
        import numpy as np
    except ImportError:
        return 1
    im = np.array(load(path, 1024).convert("L")).astype(np.int16)
    h, w = im.shape[:2]
    light = float(np.percentile(im, 92))
    y0, y1, x0, x1 = 0, h, 0, w
    if light >= 170:  # empty paper showing: look only where the prints are
        bg = float(np.median(im[im >= light - 15]))
        ys, xs = np.nonzero(im < bg - 25)
        if len(ys) > 0.03 * h * w:
            y0, y1, x0, x1 = int(np.percentile(ys, 0.5)), int(np.percentile(ys, 99.5)) + 1, \
                int(np.percentile(xs, 0.5)), int(np.percentile(xs, 99.5)) + 1
    box = im[y0:y1, x0:x1]
    bh, bw = box.shape[:2]
    if bh < 100 or bw < 100:
        return 1

    def seams(a, length):  # positions along axis 1 where the image changes sharply on most of the length
        diff = np.abs(a[:, 2:] - a[:, :-2]) > 30
        frac = diff.mean(axis=0)
        frac = np.maximum(frac, np.concatenate([frac[1:], [0]]))  # a seam can wobble by a pixel
        found = []
        size = a.shape[1]
        for x in np.argsort(-frac):
            if frac[x] < 0.3:
                break
            if not 0.2 * size <= x <= 0.8 * size or any(abs(x - f) < 0.15 * size for f in found):
                continue
            near = np.concatenate([frac[max(0, x - 40):max(0, x - 4)], frac[x + 5:x + 41]])
            # a seam stands out from its neighbourhood: inside a photo, nearby columns change about as often
            if frac[x] >= 0.8 or (len(near) and frac[x] >= 3.0 * float(np.median(near)) + 0.1):
                found.append(int(x))
        return len(found)

    v = seams(box, bh)
    hz = seams(box.T.copy(), bw)
    return (v + 1) * (hz + 1)


def album_count(path: str) -> int:
    """Photos on a page scan by its shape: separate prints on light paper, touching prints (L/T outlines) and prints
    split by straight seams - the highest count."""
    return max(photo_regions(path), seam_pieces(path))


ALBUM_PROMPT = (
    "Look at this scanned image. Is it ONE single photograph, or a page (album page, collage, contact sheet) holding "
    "SEVERAL separate photographs? Count the separate photographs; prints may touch each other, be rotated, or fill "
    "the page. Answer only with JSON: {\"photos\": <number of separate photographs>, \"why\": \"<a few words>\"}")


def ask_ollama_album(url: str, model: str, im: Image.Image) -> dict:
    """{photos, why} - how many separate photographs a vision model on Ollama sees in a page scan."""
    res = _post(f"{url.rstrip('/')}/api/generate", {
        "model": model, "prompt": ALBUM_PROMPT, "images": [jpeg_b64(im)], "stream": False, "format": "json",
        "options": {"temperature": 0}}, timeout=600)
    try:
        ans = json.loads(res.get("response") or "{}")
        n = int(ans.get("photos") or 0)
    except (ValueError, TypeError):
        ans, n = {}, 0
    return {"photos": max(0, n), "why": str(ans.get("why", ""))[:200]}


BOXES_PROMPT = (
    "This is a scan of a photo album page. Find every separate photograph (photo print) on it, including prints that "
    "touch each other or run off the edge of the page. Ignore the page background, captions and stickers. Answer in "
    "JSON only: {\"photos\": [{\"bbox_2d\": [x1, y1, x2, y2]}, ...]} with coordinates from 0 to 1000 relative to "
    "the image width and height.")


def parse_boxes(text: str, size: tuple[int, int]) -> list[list[float]] | None:
    """Boxes (x1, y1, x2, y2 on a 0-1000 scale) from a vision model's answer; None if it can't be read. Coordinates
    given in pixels of the image sent (some models do) are scaled to 0-1000."""
    try:
        boxes = [p.get("bbox_2d") for p in json.loads(text).get("photos", []) if isinstance(p, dict)]
    except (ValueError, AttributeError):
        found = re.findall(r"\[\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)\s*\]", text or "")
        if not found:
            return None
        boxes = [list(m) for m in found]
    try:
        boxes = [[float(v) for v in b] for b in boxes if b and len(b) == 4]
    except (TypeError, ValueError):
        return None
    if boxes and max(max(b) for b in boxes) > 1000:
        w, h = size
        boxes = [[b[0] / w * 1000, b[1] / h * 1000, b[2] / w * 1000, b[3] / h * 1000] for b in boxes]
    out = []
    for x1, y1, x2, y2 in boxes:
        x1, x2 = sorted((max(0.0, min(1000.0, x1)), max(0.0, min(1000.0, x2))))
        y1, y2 = sorted((max(0.0, min(1000.0, y1)), max(0.0, min(1000.0, y2))))
        if (x2 - x1) >= 20 and (y2 - y1) >= 20:  # at least 2% of the page each way
            out.append([x1, y1, x2, y2])
    return out


def ask_ollama_boxes(url: str, model: str, im: Image.Image) -> list[list[float]] | None:
    """Where each photograph on a page scan is (#109): [[x1, y1, x2, y2], ...] on a 0-1000 scale, or None if the
    answer couldn't be read."""
    res = _post(f"{url.rstrip('/')}/api/generate", {
        "model": model, "prompt": BOXES_PROMPT, "images": [jpeg_b64(im)], "stream": False, "format": "json",
        "options": {"temperature": 0}}, timeout=600)
    return parse_boxes(res.get("response") or "", im.size)


# -- imagepipe-ml -------------------------------------------------------------------------------
class MLError(Exception):
    pass


def _post(url: str, body: dict, timeout: int = TIMEOUT):
    req = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as exc:
        if exc.code in (502, 503, 504):
            raise MLDown(f"{url}: HTTP {exc.code} - not answering") from exc
        raise MLError(f"{url}: HTTP {exc.code} {exc.read(300)!r}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise MLDown(f"can't reach {url}: {exc}") from exc


class MLDown(MLError):
    """The service isn't answering at all (stopped, restarting, unreachable) - worth waiting for (#115)."""


def ollama_up(url: str) -> bool:
    try:
        with urllib.request.urlopen(f"{url.rstrip('/')}/api/tags", timeout=20) as r:
            return r.status == 200
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return False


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
            raise MLDown(f"can't reach imagepipe-ml at {self.url}: {exc}") from exc

    def embed(self, images_b64: list[str]) -> tuple[list, list]:
        """(fingerprints, logits) - logits for LABELS followed by ALBUM_LABELS."""
        res = _post(f"{self.url}/embed", {"images": images_b64, "labels": [t for _c, t in LABELS] + ALBUM_LABELS})
        return res["embeddings"], res.get("logits") or [[0.0] * (len(LABELS) + len(ALBUM_LABELS))] * len(images_b64)


    def scores(self, images_b64: list[str], labels: list[str]) -> list[list[float]]:
        """SigLIP logits for these labels (image x label)."""
        res = _post(f"{self.url}/embed", {"images": images_b64, "labels": labels})
        return res.get("logits") or [[0.0] * len(labels)] * len(images_b64)

    def geo(self, images_b64: list[str], gallery: str | None = None) -> list[dict]:
        """GeoCLIP guesses: [{lat, lon, confidence 0-100, top}] (phase 4); gallery: answer only with those places."""
        body = {"images": images_b64}
        if gallery:
            body["gallery"] = gallery
        return _post(f"{self.url}/geo", body)["guesses"]

    def set_gallery(self, name: str, points: list) -> int:
        """The places GeoCLIP may answer with for this gallery name (e.g. your own photos' places, #137)."""
        return int(_post(f"{self.url}/geo/gallery", {"name": name, "points": points}).get("points") or 0)


def album_score(logits: list[float]) -> float:
    """0-100: the best of the ALBUM_LABELS on its own (sigmoid), from the logits embed() returns."""
    import math

    tail = logits[len(LABELS):len(LABELS) + len(ALBUM_LABELS)]
    return max((100.0 / (1.0 + math.exp(-x)) for x in tail), default=0.0)


def class_scores(logits: list[float]) -> dict[str, float]:
    """The image model's logits for LABELS -> % per class (softmax, shares added per class)."""
    import math

    logits = logits[:len(LABELS)]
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
