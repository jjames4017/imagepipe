"""Phase 3: classify, similar duplicates, review, with fake imagepipe-ml and Ollama servers."""

from __future__ import annotations

import base64
import io
import json
import math
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from imagepipe.manifest import Manifest
from imagepipe.phase2.run import run_phase2
from imagepipe.phase3 import features as ft
from imagepipe.phase3.run import decide, list_reviews, run_phase3
from imagepipe.tools import MLTool, OllamaTool, ToolsConfig
from tests.test_phase2 import exif_set, make_cfg

needs_exiftool = pytest.mark.skipif(shutil.which("exiftool") is None, reason="exiftool not installed")

# the fake image model reads the colour of a marker square in the top-left corner
MARK = {(255, 0, 0): "screenshot", (0, 0, 255): "document", (0, 255, 0): "meme"}


def fake_vec(im: Image.Image) -> list[float]:
    g = np.asarray(im.convert("L").resize((16, 16)), dtype=np.float32).ravel()
    g -= g.mean()
    return (g / (np.linalg.norm(g) or 1)).tolist()


class FakeServers:
    def __init__(self, ollama_answer=None):
        self.calls = {"embed": 0, "ollama": 0}
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def send(self, obj, code=200):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == "/health":
                    return self.send({"ok": True, "model": "fake-siglip", "device": "cuda",
                                      "gpu": {"name": "Fake GPU", "total_mb": 16000, "free_mb": 12000}, "dim": 256})
                self.send({}, 404)

            def do_POST(self):
                data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path == "/embed":
                    fake.calls["embed"] += 1
                    embs, logits = [], []
                    for b in data["images"]:
                        im = Image.open(io.BytesIO(base64.b64decode(b))).convert("RGB")
                        px = im.getpixel((2, 2))
                        kind = next((v for k, v in MARK.items() if all(abs(a - c) < 60 for a, c in zip(px, k))),
                                    "photo")
                        embs.append(fake_vec(im))
                        logits.append([8.0 if c == kind else 0.0 for c, _t in ft.LABELS])
                    return self.send({"embeddings": embs, "logits": logits})
                if self.path == "/api/generate":
                    fake.calls["ollama"] += 1
                    return self.send({"response": json.dumps(ollama_answer or {"category": "photo",
                                                                                "confidence": "high", "why": "x"})})
                self.send({}, 404)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()


def picture(seed: int, size=(1200, 900), mark=None) -> Image.Image:
    rng = np.random.default_rng(seed)
    small = rng.integers(0, 255, (12, 16, 3), dtype=np.uint8)
    im = Image.fromarray(small).resize(size, Image.Resampling.BICUBIC)
    if mark:
        side = max(size) // 8
        im.paste(Image.new("RGB", (side, side), mark), (0, 0))
    return im


def save(im: Image.Image, path: Path, date="2015:06:14 10:00:00", model="Cam") -> None:
    exif = Image.Exif()
    if model:
        exif[0x0110] = model
    exif.get_ifd(0x8769)[0x9003] = date
    path.parent.mkdir(parents=True, exist_ok=True)
    im.save(path, "JPEG", quality=92, exif=exif.tobytes())


def setup(tmp_path, monkeypatch, ollama=None):
    cfg, stack = make_cfg(tmp_path, monkeypatch)
    fake = FakeServers(ollama)
    cfg.tools = ToolsConfig(ml=MLTool(url=fake.url), ollama=OllamaTool(url=fake.url, model="fake-vl") if ollama
                            else OllamaTool())
    return cfg, stack, fake


def test_features_unit():
    a = picture(1)
    b = a.resize((600, 450))
    assert ft.hash_similarity(ft.hashes8(a), ft.hashes8(b)) >= 97
    assert ft.hash_similarity(ft.hashes8(a), ft.hashes8(b.transpose(Image.Transpose.ROTATE_90))) >= 97  # rotated
    assert ft.hash_similarity(ft.hashes8(a), ft.hashes8(picture(2))) < 80
    s = ft.class_scores([8.0 if c == "screenshot" else 0.0 for c, _t in ft.LABELS])
    assert max(s, key=s.get) == "screenshot" and math.isclose(sum(s.values()), 100.0)


@needs_exiftool
def test_dry_run_then_real_run_and_review(tmp_path, monkeypatch):
    cfg, stack, fake = setup(tmp_path, monkeypatch)
    try:
        img = stack / "sorted" / "images" / "s"
        save(picture(1), img / "beach.jpg")
        save(picture(1).resize((600, 450)), img / "beach small.jpg", date="2015:06:14 11:00:00", model="")
        save(picture(3, mark=(255, 0, 0)), img / "chat.jpg", model="")                 # screenshot, sure
        save(picture(4, mark=(255, 0, 0)), img / "tagged.jpg", model="")               # screenshot, but has keywords
        exif_set(img / "tagged.jpg", "-XMP-dc:Subject=Holidays")
        save(picture(5, size=(400, 300)), img / "tiny.jpg")                           # small, nothing bigger
        save(picture(6), img / "unique.jpg")
        assert run_phase2(cfg)["status"] == "finished"

        dry = run_phase3(cfg, dry_run=True)
        assert dry["status"] == "finished" and dry["batches"] == ["2015-06"]
        assert len(list((stack / "imagepipe" / "processing").rglob("*.jpg"))) == 6          # nothing moved
        items = list_reviews(cfg, "dry")["items"]
        by = {(i["kind"], i["auto"]) for i in items}
        assert ("duplicate", True) in by and ("small", True) in by
        assert ("classify", True) in by and ("classify", False) in by                       # tagged one: review only
        assert all(i["dry"] for i in items)

        real = run_phase3(cfg)
        s = real["stats"]
        assert s["excluded:08-size-dup"] == 1 and s["excluded:06-screenshot"] == 1
        assert s["excluded:09-small-no-match"] == 1 and s["review:06-screenshot"] == 1
        assert len(list((stack / "sorted" / "excluded" / "08-size-dup").iterdir())) == 1
        pend = list_reviews(cfg, "pending")["items"]
        assert [i["kind"] for i in pend] == ["classify"]
        assert decide(cfg, pend[0]["id"], "accept")["ok"]
        assert len(list((stack / "sorted" / "excluded" / "06-screenshot").iterdir())) == 2
        assert list_reviews(cfg, "pending")["total"] == 0
        # nothing left for phase 3
        assert run_phase3(cfg)["batches"] == []
        m = Manifest(cfg.manifest, cfg.tz)
        keep = m.db.execute("SELECT * FROM files WHERE status='processed' AND width=1200 AND "
                            "keeper_pipeline_id IS NULL ORDER BY id LIMIT 1").fetchone()
        m.close()
        assert keep is not None
    finally:
        fake.close()


@needs_exiftool
def test_small_photo_later_gets_a_bigger_copy(tmp_path, monkeypatch):
    cfg, stack, fake = setup(tmp_path, monkeypatch)
    try:
        img = stack / "sorted" / "images" / "s"
        save(picture(9, size=(480, 360)), img / "small.jpg", date="2015:01:01 10:00:00")
        save(picture(9), img / "big.jpg", date="2015:03:01 10:00:00")                  # a later batch
        run_phase2(cfg)
        run_phase2(cfg)
        first = run_phase3(cfg)
        assert first["stats"].get("excluded:09-small-no-match") == 1
        second = run_phase3(cfg)
        assert second["stats"].get("excluded:08-size-dup") == 1                           # moved from 09 to 08
        assert not list((stack / "sorted" / "excluded" / "09-small-no-match").glob("*.jpg"))
    finally:
        fake.close()


@needs_exiftool
def test_unsure_goes_to_ollama(tmp_path, monkeypatch):
    cfg, stack, fake = setup(tmp_path, monkeypatch, ollama={"category": "document", "confidence": "high", "why": "a letter"})
    cfg.phase3.classify_review = 100.0         # make the image model "unsure" about everything not a photo
    cfg.phase3.classify_auto = 100.0
    try:
        img = stack / "sorted" / "images" / "s"
        save(picture(11, mark=(0, 255, 0)), img / "thing.jpg", model="")
        run_phase2(cfg)
        res = run_phase3(cfg, dry_run=True)
        assert fake.calls["ollama"] == 1 and res["stats"]["asked-ollama"] == 1
        item = list_reviews(cfg, "dry")["items"][0]
        assert item["proposal"] == "documents" and "Ollama: document" in item["detail"]["how"]
    finally:
        fake.close()


def test_gpu_check_refuses_when_full(tmp_path, monkeypatch):
    from imagepipe.phase2.run import Phase2Error

    cfg, stack, fake = setup(tmp_path, monkeypatch)
    cfg.phase3.min_free_gpu_mb = 20000
    try:
        with pytest.raises(Phase2Error, match="GPU memory"):
            run_phase3(cfg, dry_run=True)
    finally:
        fake.close()


def test_ml_server_handler():
    """The imagepipe-ml HTTP handler with a stub model."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("mlserver", Path(__file__).parents[1] / "ml" / "server.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    class Stub:
        name, device, dim = "stub", "cpu", 3

        def gpu(self):
            return None

        def embed(self, images, labels):
            return [[1.0, 0.0, 0.0] for _ in images], [[0.5] * len(labels) for _ in images] if labels else None

    srv = ThreadingHTTPServer(("127.0.0.1", 0), mod.make_handler(Stub()))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        ml = ft.ML(f"http://127.0.0.1:{srv.server_address[1]}")
        assert ml.health()["model"] == "stub"
        embs, logits = ml.embed([ft.jpeg_b64(picture(1, size=(64, 48)))])
        assert embs == [[1.0, 0.0, 0.0]] and len(logits[0]) == len(ft.LABELS)
    finally:
        srv.shutdown()


def test_ml_vector_unwraps_new_transformers_output():
    """Newer transformers return BaseModelOutputWithPooling from get_*_features; the tensor is pooler_output."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("mlserver", Path(__file__).parents[1] / "ml" / "server.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    class Tensor:
        def norm(self, **kw):
            return 1

    class Output:
        def __init__(self, t):
            self.pooler_output = t

    t = Tensor()
    assert mod.SiglipBackend.vector(t) is t  # older transformers: the tensor itself
    assert mod.SiglipBackend.vector(Output(t)) is t  # newer: wrapped
    with pytest.raises(TypeError):
        mod.SiglipBackend.vector(object())


@needs_exiftool
def test_raw_pair_and_raw_without_preview(tmp_path, monkeypatch):
    cfg, stack, fake = setup(tmp_path, monkeypatch)
    try:
        raw = stack / "sorted" / "raw" / "trip"
        raw.mkdir(parents=True)
        buf = io.BytesIO()
        Image.new("RGB", (64, 48), (9, 9, 9)).save(buf, "TIFF")
        (raw / "IMG_2.dng").write_bytes(buf.getvalue())          # pairs with IMG_2.jpg
        buf3 = io.BytesIO()
        Image.new("RGB", (64, 48), (90, 9, 9)).save(buf3, "TIFF")
        (raw / "IMG_3.dng").write_bytes(buf3.getvalue())         # no JPEG, no usable preview
        save(picture(21), stack / "sorted" / "images" / "trip" / "IMG_2.jpg", date="2015:06:14 10:00:00")
        for f in ("IMG_2.dng", "IMG_3.dng"):
            exif_set(raw / f, "-DateTimeOriginal=2015:06:14 10:00:00")
        run_phase2(cfg)
        res = run_phase3(cfg)
        assert res["stats"]["raw-paired"] == 1
        assert res["stats"]["flag:raw-no-working-copy"] == 1
        moved = list((stack / "sorted" / "raw-processed").glob("*.dng"))
        assert len(moved) == 1 and moved[0].with_name(moved[0].name + ".xmp").exists()   # its sidecar went too
    finally:
        fake.close()
