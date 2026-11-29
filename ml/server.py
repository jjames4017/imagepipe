"""imagepipe-ml: the GPU helper for ImagePipe phase 3.

A small HTTP service (no web framework) that ImagePipe calls with batches of small JPEG images:

    GET  /health   -> {"ok", "model", "device", "gpu": {name, total_mb, free_mb}|null, "dim"}
    POST /embed    {"images": [base64 JPEG...], "labels": ["a photo", ...]?}
                   -> {"embeddings": [[float...]...] (L2-normalised), "logits": [[float...]...]?}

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


def decode(images_b64: list) -> list:
    from PIL import Image

    out = []
    for b in images_b64:
        im = Image.open(io.BytesIO(base64.b64decode(b)))
        out.append(im.convert("RGB"))
    return out


def make_handler(backend):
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
                                  "gpu": backend.gpu(), "dim": backend.dim})
            self.send({"error": "not found"}, 404)

        def do_POST(self):
            if self.path != "/embed":
                return self.send({"error": "not found"}, 404)
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0 or n > MAX_BODY:
                return self.send({"error": "body missing or too large"}, 413)
            try:
                req = json.loads(self.rfile.read(n))
                imgs = req.get("images") or []
                if not isinstance(imgs, list) or not imgs or len(imgs) > MAX_IMAGES:
                    return self.send({"error": f"send 1 to {MAX_IMAGES} images"}, 400)
                labels = req.get("labels") or None
                emb, logits = backend.embed(decode(imgs), labels)
            except Exception as exc:  # noqa: BLE001 - reported to the caller
                log.exception("embed failed")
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
    srv = ThreadingHTTPServer(("0.0.0.0", port), make_handler(backend))
    log.info("imagepipe-ml listening on :%d (%s, %s)", port, backend.name, backend.device)
    srv.serve_forever()


if __name__ == "__main__":
    main()
