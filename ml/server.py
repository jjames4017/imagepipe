"""imagepipe-ml: the GPU helper for ImagePipe phase 3.

A small HTTP service (no web framework) that ImagePipe calls with batches of small JPEG images:

    GET  /health   -> {"ok", "model", "device", "gpu": {name, total_mb, free_mb}|null, "dim"}
    POST /embed    {"images": [base64 JPEG...], "labels": ["a photo", ...]?}
                   -> {"embeddings": [[float...]...] (L2-normalised), "logits": [[float...]...]?}
    POST /geo/gallery {"name": "own", "points": [[lat, lon]...]}  -> {"ok": true, "points": n}   (0.10.1)
                   a named list of places GeoCLIP may answer with (e.g. only places in your own photos)
    POST /geo      {"images": [base64 JPEG...], "gallery": "own"?}   (GeoCLIP, phase 4 - 0.10.0)
                   -> {"guesses": [{"lat", "lon", "confidence", "top": [[lat, lon, prob]...]}...]}
                   confidence (0-100) = GeoCLIP's probability share of its top 50 guesses lying within
                   GEO_KM (200) km of its best guess: how sure it is of the area, not of the exact spot.

`logits` (image x label) are SigLIP's similarity logits for the labels (scaled and biased the way the model
was trained); ImagePipe turns them into a classification. Text embeddings for a set of labels are cached.

The model is a SigLIP 2 checkpoint from Hugging Face (MODEL, default google/siglip2-so400m-patch16-384),
downloaded on first start into HF_HOME (mount a volume there so it is kept).
"""

from __future__ import annotations

import base64
import io
import json
import logging
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

log = logging.getLogger("imagepipe-ml")
MAX_BODY = 512 * 1024 * 1024
MAX_IMAGES = 256


class SiglipBackend:
    """The real model (torch + transformers)."""

    def __init__(self, name: str):
        import torch
        from transformers import AutoModel, AutoProcessor

        self.torch = torch
        self.name = name
        self.device = "cuda" if torch.cuda.is_available() else "cpu"
        dtype = torch.float16 if self.device == "cuda" else torch.float32
        log.info("loading %s on %s", name, self.device)
        self.model = AutoModel.from_pretrained(name, torch_dtype=dtype).to(self.device).eval()
        self.processor = AutoProcessor.from_pretrained(name)
        self.dtype = dtype
        self.text_cache: dict[tuple, object] = {}
        self.lock = threading.Lock()

    @staticmethod
    def vector(out):
        """The feature tensor from get_image_features / get_text_features. Older transformers return the tensor;
        newer ones return a BaseModelOutputWithPooling whose pooler_output is that same tensor."""
        if hasattr(out, "norm"):
            return out
        pooled = getattr(out, "pooler_output", None)
        if pooled is None:
            raise TypeError(f"no feature vector in {type(out).__name__}")
        return pooled

    def gpu(self) -> dict | None:
        if self.device != "cuda":
            return None
        free, total = self.torch.cuda.mem_get_info()
        return {"name": self.torch.cuda.get_device_name(0), "total_mb": total // 2**20, "free_mb": free // 2**20}

    def _text(self, labels: tuple):
        if labels not in self.text_cache:
            t = self.processor(text=list(labels), padding="max_length", max_length=64, return_tensors="pt")
            with self.torch.no_grad():
                emb = self.vector(self.model.get_text_features(**{k: v.to(self.device) for k, v in t.items()}))
            self.text_cache[labels] = emb / emb.norm(dim=-1, keepdim=True)
        return self.text_cache[labels]

    def embed(self, images: list, labels: list | None) -> tuple[list, list | None]:
        torch = self.torch
        with self.lock, torch.no_grad():
            inputs = self.processor(images=images, return_tensors="pt")
            pv = inputs["pixel_values"].to(self.device, self.dtype)
            extra = {k: v.to(self.device) for k, v in inputs.items() if k != "pixel_values"}
            emb = self.vector(self.model.get_image_features(pixel_values=pv, **extra))
            emb = emb / emb.norm(dim=-1, keepdim=True)
            logits = None
            if labels:
                txt = self._text(tuple(labels))
                scale = self.model.logit_scale.exp()
                bias = self.model.logit_bias
                logits = (emb @ txt.T * scale + bias).float().cpu().tolist()
            return emb.float().cpu().tolist(), logits

    @property
    def dim(self) -> int | None:
        cfg = getattr(self.model.config, "vision_config", None)
        return getattr(cfg, "hidden_size", None)


GEO_KM = 200.0


def _km(a, b) -> float:
    import math

    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 2 * 6371.0 * math.asin(min(1.0, math.sqrt(h)))


class GeoBackend:
    """GeoCLIP (pip package geoclip), loaded on first use: where a photo was probably taken."""

    def __init__(self, device: str):
        self.device = device
        self.model = None
        self.lock = threading.Lock()
        self.error = None
        self.galleries: dict = {}

    def set_gallery(self, name: str, points: list) -> int:
        import torch

        with self.lock:
            model = self._load()
            dev = model.logit_scale.device
            self.galleries[name] = torch.tensor([[float(a), float(b)] for a, b in points], dtype=torch.float32,
                                                device=dev)
            return len(points)

    @property
    def available(self) -> bool:
        try:
            import importlib.util

            return importlib.util.find_spec("geoclip") is not None
        except Exception:  # noqa: BLE001
            return False

    def _load(self):
        if self.model is None:
            from geoclip import GeoCLIP

            m = GeoCLIP()
            try:
                m.to(self.device)
            except Exception:  # noqa: BLE001 - CPU only
                pass
            m.eval()
            self.model = m
        return self.model

    def guess(self, images: list, gallery: str | None = None) -> list[dict]:
        import tempfile

        out = []
        with self.lock:
            model = self._load()
            default = model.gps_gallery
            if gallery:
                if gallery not in self.galleries:
                    raise ValueError(f"no gallery '{gallery}' - send it to /geo/gallery first")
                model.gps_gallery = self.galleries[gallery]
            try:
                for im in images:
                    with tempfile.NamedTemporaryFile(suffix=".jpg") as tmp:
                        im.save(tmp.name, "JPEG", quality=92)
                        gps, prob = model.predict(tmp.name, top_k=min(50, len(model.gps_gallery)))
                    top = [[float(g[0]), float(g[1]), float(p)] for g, p in zip(gps.tolist(), prob.tolist())]
                    best = top[0]
                    total = sum(t[2] for t in top) or 1.0
                    near = sum(t[2] for t in top if _km(best, t) <= GEO_KM)
                    out.append({"lat": best[0], "lon": best[1], "confidence": round(100.0 * near / total, 1),
                                "top": top[:10]})
            finally:
                model.gps_gallery = default
        return out


def decode(images_b64: list) -> list:
    from PIL import Image

    out = []
    for b in images_b64:
        im = Image.open(io.BytesIO(base64.b64decode(b)))
        out.append(im.convert("RGB"))
    return out


def make_handler(backend, geo=None):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            log.debug(fmt, *args)

        def send(self, obj, code=200):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path.rstrip("/") in ("/health", ""):
                return self.send({"ok": True, "model": backend.name, "device": backend.device,
                                  "gpu": backend.gpu(), "dim": backend.dim,
                                  "geo": bool(geo is not None and geo.available)})
            self.send({"error": "not found"}, 404)

        def do_POST(self):
            if self.path not in ("/embed", "/geo", "/geo/gallery"):
                return self.send({"error": "not found"}, 404)
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0 or n > MAX_BODY:
                return self.send({"error": "body missing or too large"}, 413)
            try:
                req = json.loads(self.rfile.read(n))
                if self.path == "/geo/gallery":
                    if geo is None or not geo.available:
                        return self.send({"error": "GeoCLIP isn't installed in this imagepipe-ml"}, 501)
                    return self.send({"ok": True, "points": geo.set_gallery(str(req.get("name") or "own"),
                                                                            req.get("points") or [])})
                imgs = req.get("images") or []
                if not isinstance(imgs, list) or not imgs or len(imgs) > MAX_IMAGES:
                    return self.send({"error": f"send 1 to {MAX_IMAGES} images"}, 400)
                if self.path.startswith("/geo"):
                    if geo is None or not geo.available:
                        return self.send({"error": "GeoCLIP isn't installed in this imagepipe-ml"}, 501)
                    return self.send({"guesses": geo.guess(decode(imgs), req.get("gallery") or None)})
                labels = req.get("labels") or None
                emb, logits = backend.embed(decode(imgs), labels)
            except Exception as exc:  # noqa: BLE001 - reported to the caller
                log.exception("%s failed", self.path)
                return self.send({"error": f"{type(exc).__name__}: {exc}"}, 500)
            out = {"embeddings": emb}
            if logits is not None:
                out["logits"] = logits
            self.send(out)

    return Handler


def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(message)s")
    backend = SiglipBackend(os.environ.get("MODEL", "google/siglip2-so400m-patch16-384"))
    port = int(os.environ.get("PORT", "8030"))
    srv = ThreadingHTTPServer(("0.0.0.0", port), make_handler(backend, GeoBackend(backend.device)))
    log.info("imagepipe-ml listening on :%d (%s, %s)", port, backend.name, backend.device)
    srv.serve_forever()


if __name__ == "__main__":
    main()
