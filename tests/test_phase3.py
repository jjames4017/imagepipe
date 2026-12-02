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
ALBUM_MARK = (200, 40, 200)  # a picture whose corner pixel is this colour scores high on the album labels
MARK = {(255, 0, 0): "screenshot", (0, 0, 255): "document", (0, 255, 0): "meme"}


def fake_vec(im: Image.Image) -> list[float]:
    g = np.asarray(im.convert("L").resize((16, 16)), dtype=np.float32).ravel()
    g -= g.mean()
    return (g / (np.linalg.norm(g) or 1)).tolist()


class FakeServers:
    def __init__(self, ollama_answer=None, album_photos=None):
        self.calls = {"embed": 0, "ollama": 0, "album": 0}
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
                                      "gpu": {"name": "Fake GPU", "total_mb": 16000, "free_mb": 12000}, "dim": 256,
                                      "geo": True})
                if self.path == "/api/tags":
                    return self.send({"models": [{"name": "fake-vl"}]})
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
                        album = 6.0 if all(abs(a - c) < 40 for a, c in zip(px, ALBUM_MARK)) else -12.0
                        logits.append([8.0 if c == kind else 0.0 for c, _t in ft.LABELS] +
                                      [album] * len(ft.ALBUM_LABELS))
                    return self.send({"embeddings": embs, "logits": logits})
                if self.path == "/geo/gallery":  # GeoCLIP limited to your places (#137)
                    fake.calls["gallery"] = len(data.get("points") or [])
                    return self.send({"ok": True, "points": len(data.get("points") or [])})
                if self.path == "/geo":  # GeoCLIP (phase 4): somewhere near Rotorua, NZ
                    fake.calls["geo"] = fake.calls.get("geo", 0) + 1
                    return self.send({"guesses": [{"lat": -38.137, "lon": 176.251, "confidence": 72.0, "top": []}
                                                  for _ in data["images"]]})
                if self.path == "/api/generate" and "bbox_2d" in data.get("prompt", ""):  # photo boxes (#109)
                    fake.calls["boxes"] = fake.calls.get("boxes", 0) + 1
                    return self.send({"response": json.dumps({"photos": [
                        {"bbox_2d": [0, 0, 480, 480]}, {"bbox_2d": [520, 0, 1000, 480]},
                        {"bbox_2d": [0, 520, 480, 1000]}]})})
                if self.path == "/api/generate" and "SEVERAL separate photographs" in data.get("prompt", ""):
                    fake.calls["album"] += 1
                    return self.send({"response": json.dumps({"photos": album_photos or 1, "why": "fake"})})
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


def setup(tmp_path, monkeypatch, ollama=None, album_photos=None):
    cfg, stack = make_cfg(tmp_path, monkeypatch)
    fake = FakeServers(ollama, album_photos)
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
        save(picture(9, size=(480, 360)), img / "small.jpg", date="2015:01:31 23:00:00")
        save(picture(9), img / "big.jpg", date="2015:02:01 01:00:00")   # a later batch; 2 h apart = a time-zone fix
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

    class Geo:  # GeoCLIP stand-in (phase 4)
        available = True

        def guess(self, images, gallery=None):
            return [{"lat": 1.0, "lon": 2.0, "confidence": 55.0 if not gallery else 66.0, "top": []} for _ in images]

        def set_gallery(self, name, points):
            return len(points)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), mod.make_handler(Stub(), Geo()))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        ml = ft.ML(f"http://127.0.0.1:{srv.server_address[1]}")
        assert ml.health()["model"] == "stub" and ml.health()["geo"] is True
        embs, logits = ml.embed([ft.jpeg_b64(picture(1, size=(64, 48)))])
        assert embs == [[1.0, 0.0, 0.0]] and len(logits[0]) == len(ft.LABELS) + len(ft.ALBUM_LABELS)
        assert ml.geo([ft.jpeg_b64(picture(1, size=(64, 48)))]) == [{"lat": 1.0, "lon": 2.0, "confidence": 55.0,
                                                                      "top": []}]
        assert mod._km((0, 0), (0, 1)) == pytest.approx(111.2, abs=0.2)
        assert ml.set_gallery("own", [[1, 2], [3, 4]]) == 2
        assert ml.geo([ft.jpeg_b64(picture(1, size=(64, 48)))], gallery="own")[0]["confidence"] == 66.0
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


def test_scanner_is_not_a_camera():
    assert ft.is_scanner("EPSON", "Perfection V600")
    assert ft.is_scanner("Hewlett-Packard", "HP Scanjet G4050")
    assert ft.is_scanner("Canon", "CanoScan LiDE 300")
    assert ft.is_scanner("NIKON", "LS-5000 COOLSCAN V ED")
    assert not ft.is_scanner("Canon", "Canon EOS 5D Mark II")
    assert not ft.is_scanner("Apple", "iPhone 12")
    assert not ft.is_scanner(None, None)


@needs_exiftool
def test_documents_with_words_are_sure_and_scanners_arent_cameras(tmp_path, monkeypatch):
    cfg, stack, fake = setup(tmp_path, monkeypatch)
    def words(path):  # the form is 1200 wide, the scan 1300
        with Image.open(path) as im:
            return 50 if im.width == 1200 else 8

    monkeypatch.setattr(ft, "ocr_words", words)
    try:
        img = stack / "sorted" / "images" / "s"
        save(picture(21, mark=(0, 0, 255)), img / "form.jpg", model="Canon EOS 5D")      # camera EXIF, 50 words
        save(picture(22, size=(1300, 975), mark=(0, 0, 255)), img / "scan.jpg", model="Perfection V600")
        run_phase2(cfg)
        run_phase3(cfg, dry_run=True)
        items = {Path(i["file"]["current_path"]).stem: i for i in list_reviews(cfg, "dry")["items"]}
        form = next(i for i in items.values() if "50 words" in i["detail"]["how"])
        assert form["auto"] and form["detail"]["confidence"] >= 90                         # #95
        scan = next(i for i in items.values() if "scanned" in i["detail"]["how"])
        assert "has camera EXIF" not in scan["detail"]["how"]                               # #96
    finally:
        fake.close()


def detailed(seed: int, size=(1600, 1200)) -> Image.Image:
    """Lots of edges and corners, so feature matching has something to hold on to."""
    from PIL import ImageDraw

    rng = np.random.default_rng(seed)
    im = Image.new("RGB", size, (128, 128, 128))
    d = ImageDraw.Draw(im)
    for _ in range(600):
        x, y = int(rng.integers(0, size[0])), int(rng.integers(0, size[1]))
        w, h = int(rng.integers(10, 90)), int(rng.integers(10, 90))
        d.rectangle([x, y, x + w, y + h], fill=tuple(int(v) for v in rng.integers(0, 255, 3)))
    return im


def test_crop_relation_says_which_shows_more(tmp_path):
    full = detailed(31)
    full.save(tmp_path / "full.jpg", quality=95)
    full.crop((400, 300, 1200, 900)).save(tmp_path / "cut.jpg", quality=95)                      # 800x600 cut out
    full.crop((400, 300, 1200, 900)).resize((2400, 1800)).save(tmp_path / "cut-big.jpg", quality=95)
    cm, scene = ft.crop_relation(str(tmp_path / "cut.jpg"), str(tmp_path / "full.jpg"))
    assert cm >= 50 and scene is not None and scene < 0.95                       # the big one shows more
    full.resize((1200, 900)).save(tmp_path / "full-small.jpg", quality=95)
    cm, scene = ft.crop_relation(str(tmp_path / "full-small.jpg"), str(tmp_path / "cut-big.jpg"))
    assert cm >= 50 and scene is not None and scene > 1.05                       # the small one shows more


@needs_exiftool
def test_keep_the_other_one_instead(tmp_path, monkeypatch):
    cfg, stack, fake = setup(tmp_path, monkeypatch)
    cfg.phase3.auto_similarity = 101.0          # every duplicate goes to review
    try:
        img = stack / "sorted" / "images" / "s"
        save(picture(41), img / "big.jpg")
        save(picture(41).resize((900, 675)), img / "smaller.jpg", date="2015:06:14 12:00:00")
        run_phase2(cfg)
        run_phase3(cfg)
        pend = list_reviews(cfg, "pending")["items"]
        assert [i["kind"] for i in pend] == ["duplicate"]
        it = pend[0]
        assert it["other"]["width"] == 1200                                     # proposal: keep the bigger one
        out = decide(cfg, it["id"], "swap")
        assert out["ok"] and "kept" in out["message"]
        m = Manifest(cfg.manifest, cfg.tz)
        big = m.db.execute("SELECT * FROM files WHERE id=?", (it["other"]["id"],)).fetchone()
        small = m.db.execute("SELECT * FROM files WHERE id=?", (it["file"]["id"],)).fetchone()
        m.close()
        assert big["status"] == "excluded" and big["keeper_pipeline_id"] == small["pipeline_id"]
        assert small["status"] in ("processed", "pending-conflict")   # the dates differ: a conflict
        assert list_reviews(cfg, "done")["items"][0]["status"] == "swapped"
    finally:
        fake.close()


def album_page(seed: int) -> Image.Image:
    page = Image.new("RGB", (2480, 3508), (246, 245, 240))
    for n, (x, y) in enumerate([(160, 220), (1300, 220), (160, 1900), (1300, 1900)]):
        page.paste(picture(seed * 10 + n, size=(1000, 1300)), (x, y))
    return page


@pytest.fixture
def fake_scansplitter():
    from tests.test_pdfcheck import FakeSS

    class Plan(dict):  # every uploaded page: two photos found, no checks
        def __missing__(self, key):
            return [([(1000, 1300), (1000, 1300)], [])]

    FakeSS.projects, FakeSS.jobs, FakeSS.plan = {}, {}, Plan()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), FakeSS)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}", FakeSS
    httpd.shutdown()


@needs_exiftool
def test_album_pages_staged_choices_and_scansplitter(tmp_path, monkeypatch, fake_scansplitter):
    """Album pages: ScanSplitter / Document / Ignore are only chosen; Process batch refuses until every card has
    a choice, then sends the ScanSplitter pages (one project per batch) and fetches their photos with the page's
    metadata; the page goes to excluded/album-page-split."""
    from imagepipe.phase3 import decisions
    from imagepipe.tools import ScanSplitterTool

    url, ss = fake_scansplitter
    cfg, stack, fake = setup(tmp_path, monkeypatch)
    cfg.tools.scansplitter = ScanSplitterTool(url=url)
    try:
        img = stack / "sorted" / "images" / "albums"
        save(album_page(5), img / "page1.jpg", model="Perfection V600")
        exif_set(img / "page1.jpg", "-XMP-dc:Subject=Grandma", "-XMP-dc:Description=Album 3, page 1")
        save(album_page(6), img / "page2.jpg", model="Perfection V600", date="2015:06:14 10:05:00")
        save(album_page(7), img / "page3.jpg", model="Perfection V600", date="2015:06:14 10:06:00")
        run_phase2(cfg)
        dry = run_phase3(cfg, dry_run=True)
        assert dry["stats"].get("would-review:album-page") == 3
        run_phase3(cfg)
        pend = list_reviews(cfg, "pending")["items"]
        assert [i["kind"] for i in pend] == ["album"] * 3
        by_name = {}
        m = Manifest(cfg.manifest, cfg.tz)
        for it in pend:
            by_name[m.db.execute("SELECT rel_path FROM files WHERE id=?", (it["file"]["id"],)).fetchone()[0]
                    .rsplit("/", 1)[-1]] = it
        m.close()
        p1, p2, p3 = by_name["page1.jpg"], by_name["page2.jpg"], by_name["page3.jpg"]
        with pytest.raises(ValueError, match="isn't a choice"):
            decisions.save(cfg, "reviews", [{"id": p1["id"], "choice": "accept"}])
        decisions.save(cfg, "reviews", [{"id": p1["id"], "choice": "scansplitter"}, {"id": p2["id"], "choice": "ignore"}])
        st = decisions.status(cfg, "reviews", p1["batch"])
        assert (st["total"], st["decided"], st["undecided_pages"]) == (3, 2, [1])
        assert list_reviews(cfg, "pending", undecided=True)["total"] == 1
        with pytest.raises(decisions.NotReady, match="1 of 3"):
            decisions.process(cfg, "reviews", p1["batch"])
        assert len(list((stack / "imagepipe" / "processing").rglob("*.jpg"))) == 3      # nothing moved
        decisions.save(cfg, "reviews", [{"id": p3["id"], "choice": "document"}])
        res = decisions.process(cfg, "reviews", p1["batch"])
        assert (res["done"], res["failed"]) == (3, 0)
        # one project for the batch, the page approved automatically and its two photos fetched
        assert len(ss.projects) == 1 and next(iter(ss.projects.values()))["name"].endswith(p1["batch"])
        photos = sorted((stack / "sorted" / "images" / "album-pages").rglob("*.jpg"))
        assert len(photos) == 2 and all(f.name.startswith("album-IP") for f in photos)
        from imagepipe.exiftool import ExifTool

        et = ExifTool(read=True)
        tags = et.read(str(photos[0]), ("-XMP-dc:Subject", "-XMP-dc:Description", "-XMP-dc:Source",
                                        "-XMP-dc:Identifier", "-XMP-xmpMM:PreservedFileName", "-Model"))
        et.close()
        assert tags.get("Subject") in ("Grandma", ["Grandma"]) and tags.get("Description") == "Album 3, page 1"
        assert tags.get("Source") == p1["file"]["pipeline_id"] and not tags.get("Identifier")
        assert tags.get("PreservedFileName") == "page1.jpg" and tags.get("Model") == "Perfection V600"
        assert len(list((stack / "sorted" / "excluded" / "album-page-split").iterdir())) == 1
        assert len(list((stack / "sorted" / "documents").rglob("*.jpg"))) == 1
        m = Manifest(cfg.manifest, cfg.tz)
        flags = {r[0] for r in m.db.execute("SELECT flag FROM flags WHERE file_id=?", (p2["file"]["id"],))}
        page1 = m.db.execute("SELECT status, excluded_reason FROM files WHERE id=?", (p1["file"]["id"],)).fetchone()
        split = m.db.execute("SELECT status, photos FROM album_splits").fetchone()
        m.close()
        assert "not-album-page" in flags and "album-page" not in flags
        assert page1[0] == "excluded" and page1[1].startswith("album-page-split")
        assert split[0] == "split" and len(json.loads(split[1])) == 2
        assert {i["status"] for i in list_reviews(cfg, "done")["items"]} == {"split", "ignored", "document"}
        # the photos are picked up as new photos by the next phase 2 run
        run_phase2(cfg)
        m = Manifest(cfg.manifest, cfg.tz)
        n = m.db.execute("SELECT COUNT(*) FROM files WHERE rel_path LIKE 'album-pages/%'").fetchone()[0]
        m.close()
        assert n == 2
    finally:
        fake.close()


@needs_exiftool
def test_album_page_waits_for_approval_and_no_photos_stays_a_photo(tmp_path, monkeypatch, fake_scansplitter):
    from imagepipe.phase3 import albums, decisions
    from imagepipe.tools import ScanSplitterTool

    url, ss = fake_scansplitter
    cfg, stack, fake = setup(tmp_path, monkeypatch)
    cfg.tools.scansplitter = ScanSplitterTool(url=url, approval="review")
    try:
        img = stack / "sorted" / "images" / "albums"
        save(album_page(8), img / "page1.jpg", model="Perfection V600")
        run_phase2(cfg)
        run_phase3(cfg)
        it = list_reviews(cfg, "pending")["items"][0]
        decisions.save(cfg, "reviews", [{"id": it["id"], "choice": "scansplitter"}])
        assert decisions.process(cfg, "reviews")["done"] == 1
        assert albums.run_fetch(cfg).get("pages-waiting") == 1            # you haven't approved it yet
        m = Manifest(cfg.manifest, cfg.tz)
        assert m.db.execute("SELECT status FROM files WHERE id=?", (it["file"]["id"],)).fetchone()[0] == "splitting"
        m.close()
        proj = next(iter(ss.projects.values()))
        proj["scans"][0].update(status="approved", boxes=[])                # approved with every photo taken out
        assert albums.run_fetch(cfg).get("pages-no-photos") == 1
        m = Manifest(cfg.manifest, cfg.tz)
        st = m.db.execute("SELECT status FROM files WHERE id=?", (it["file"]["id"],)).fetchone()[0]
        flag = m.db.execute("SELECT 1 FROM flags WHERE file_id=? AND flag='not-album-page'",
                            (it["file"]["id"],)).fetchone()
        m.close()
        assert st in ("processed", "pending-conflict") and flag
    finally:
        fake.close()


def test_face_regions_follow_their_photo():
    from imagepipe.phase3.albums import Albums

    def jpg(w, h):
        buf = io.BytesIO()
        Image.new("RGB", (w, h)).save(buf, "JPEG")
        return buf.getvalue()

    a = Albums.__new__(Albums)
    scan = {"width": 2000, "height": 1000, "boxes": [{"x": 500, "y": 500, "width": 1000, "height": 1000},   # centres
                                                    {"x": 1500, "y": 500, "width": 1000, "height": 1000}]}
    md = {"orientation": 1, "regions": {"RegionList": [
        {"Name": "Ann", "Type": "Face", "Area": {"X": 0.75, "Y": 0.5, "W": 0.05, "H": 0.1, "Unit": "normalized"}}]}}
    photos = [("a_1.jpg", jpg(500, 500)), ("a_2.jpg", jpg(500, 500))]
    faces, notes = a.face_plan(md, scan, photos)
    assert faces[0] is None and notes == []
    area = faces[1]["RegionList"][0]["Area"]
    assert (area["X"], area["Y"], area["W"], area["H"]) == (0.5, 0.5, 0.1, 0.1)
    assert faces[1]["AppliedToDimensions"] == {"W": 500, "H": 500, "Unit": "pixel"}
    turned = [("a_1.jpg", jpg(500, 500)), ("a_2.jpg", jpg(500, 250))]   # not the shape of its box: turned/cut
    faces, notes = a.face_plan(md, scan, turned)
    assert faces is None and "left out" in notes[0]
    faces, notes = a.face_plan(dict(md, orientation=6), scan, photos)
    assert faces is None and "rotated" in notes[0]


def test_album_page_with_touching_prints_off_the_edge(tmp_path):
    """Prints touching each other and running off the page edge (seen 30 Nov, pp-1999-01) - still an album page;
    a single document in a corner, or one photo with a white sky, isn't."""
    page = Image.new("RGB", (2480, 3508), (248, 248, 246))
    page.paste(picture(61, size=(1240, 1754)), (0, 0))
    page.paste(picture(62, size=(1200, 1754)), (1240, 0))
    page.paste(picture(63, size=(1240, 1754)), (0, 1754))
    page.save(tmp_path / "l.jpg", quality=92)
    assert ft.photo_regions(str(tmp_path / "l.jpg")) >= 2
    doc = Image.new("RGB", (2480, 3508), (250, 250, 250))
    doc.paste(Image.new("RGB", (850, 1250), (200, 170, 130)), (0, 0))
    doc.save(tmp_path / "doc.jpg", quality=92)
    assert ft.photo_regions(str(tmp_path / "doc.jpg")) == 1
    one = Image.new("RGB", (2480, 3508), (248, 248, 246))
    photo = picture(64, size=(1800, 1300))
    photo.paste(Image.new("RGB", (1800, 300), (236, 236, 236)), (0, 0))   # white sky along its top
    one.paste(photo, (200, 200))
    one.save(tmp_path / "one.jpg", quality=92)
    assert ft.photo_regions(str(tmp_path / "one.jpg")) < 2
    picture(65, size=(2480, 3508)).save(tmp_path / "full.jpg", quality=92)
    assert ft.photo_regions(str(tmp_path / "full.jpg")) < 2


def test_seams_find_prints_edge_to_edge_and_stacked(tmp_path):
    """Seen 30 Nov: four prints filling an A4 page, and two prints stacked on the left of a page."""
    grid = Image.new("RGB", (2480, 3508), (248, 248, 246))
    for n, (x, y) in enumerate([(0, 0), (1240, 0), (0, 1754), (1240, 1754)]):
        grid.paste(picture(70 + n, size=(1240, 1754)), (x, y))
    grid.save(tmp_path / "grid.jpg", quality=92)
    assert ft.album_count(str(tmp_path / "grid.jpg")) >= 2
    stack = Image.new("RGB", (2480, 3508), (248, 248, 246))
    stack.paste(picture(80, size=(1200, 1700)), (0, 0))
    stack.paste(picture(81, size=(1200, 1700)), (0, 1700))
    stack.save(tmp_path / "stack.jpg", quality=92)
    assert ft.album_count(str(tmp_path / "stack.jpg")) >= 2
    single = Image.new("RGB", (2480, 3508), (248, 248, 246))
    single.paste(picture(82, size=(2000, 1500)), (200, 200))
    single.save(tmp_path / "single.jpg", quality=92)
    assert ft.album_count(str(tmp_path / "single.jpg")) < 2


def test_orb_features_remembered(tmp_path):
    detailed(90).save(tmp_path / "x.jpg", quality=92)
    assert ft.orb_features(str(tmp_path / "x.jpg")) is ft.orb_features(str(tmp_path / "x.jpg"))


@needs_exiftool
def test_ollama_alone_can_call_an_album_page(tmp_path, monkeypatch):
    """Either check finding 2+ photos is enough: here the shape check sees one picture, Ollama sees three."""
    cfg, stack, fake = setup(tmp_path, monkeypatch, ollama={"category": "photo", "confidence": "high", "why": "x"},
                             album_photos=3)
    try:
        img = stack / "sorted" / "images" / "a"
        page = Image.new("RGB", (2480, 3508), (248, 248, 246))
        page.paste(picture(91, size=(2000, 1500)), (200, 200))
        save(page, img / "page.jpg", model="Perfection V600")
        save(picture(92), img / "normal.jpg")                       # not page-shaped: Ollama isn't asked about it
        run_phase2(cfg)
        res = run_phase3(cfg, dry_run=True)
        assert fake.calls["album"] == 1 and res["stats"]["would-review:album-page"] == 1
        it = next(i for i in list_reviews(cfg, "dry")["items"] if i["kind"] == "album")
        assert it["detail"]["ollama"] == 3 and it["detail"]["shape"] < 2 and it["detail"]["regions"] == 3
    finally:
        fake.close()


def test_more_scanners_recognised():
    """Printer-scanners and photo-lab scanners found in the library on 30 Nov."""
    for make, model in [("SEIKO EPSON CORP.", "WF-3820 Series"), ("SEIKO EPSON CORP.", "Stylus Office TX600FW"),
                        ("HP", "HP psc1400"), ("Canon", "MP280 series"), ("Canon", "Canon MG2200 series"),
                        ("Copyright CANON ELECTRONICS INC.", "Canon DR-7580 TWAIN"), ("", "Lexmark 3400 Series"),
                        ("NORITSU KOKI", "QSS-29_31"), ("FUJI PHOTO FILM CO., LTD.", "SP-3000")]:
        assert ft.is_scanner(make, model), (make, model)
    for make, model in [("HP", "Photosmart M407"), ("Canon", "Canon EOS R10"), ("Xiaomi", "Mi 9T Pro"),
                        ("Canon", "Canon PowerShot SX60 HS"), ("SONY", "DSC-T70")]:
        assert not ft.is_scanner(make, model), (make, model)


@needs_exiftool
def test_who_gets_the_album_question_and_ollama_decides(tmp_path, monkeypatch):
    """Scans (no camera / a scanner) and camera photos with a high album score are asked; Ollama's answer decides,
    even over the shape check."""
    cfg, stack, fake = setup(tmp_path, monkeypatch, ollama={"category": "photo", "confidence": "high", "why": "x"},
                             album_photos=1)
    try:
        img = stack / "sorted" / "images" / "q"
        save(picture(101), img / "camera.jpg", model="Canon EOS 40D")                     # camera, low score: not asked
        save(picture(102, mark=ALBUM_MARK), img / "phone.jpg", model="Mi 9T Pro")          # camera, high score: asked
        grid = Image.new("RGB", (2480, 3508), (248, 248, 246))
        for n, (x, y) in enumerate([(0, 0), (1240, 0), (0, 1754), (1240, 1754)]):
            grid.paste(picture(110 + n, size=(1240, 1754)), (x, y))
        save(grid, img / "scan.jpg", model="WF-3820 Series")                              # scanner: asked
        run_phase2(cfg)
        res = run_phase3(cfg, dry_run=True)
        assert fake.calls["album"] == 2, fake.calls
        assert not res["stats"].get("would-review:album-page")        # Ollama said 1 for both: not album pages
    finally:
        fake.close()


def test_clashing_choices_are_listed():
    import sqlite3

    from imagepipe.phase3.decisions import clashes

    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, pipeline_id TEXT)")
    db.executemany("INSERT INTO files VALUES (?, ?)", [(1, "IPA"), (2, "IPB"), (3, "IPC")])
    dup = {"id": 10, "kind": "duplicate", "file_id": 1, "other_id": 2, "choice": "accept"}   # moves 1, keeps 2
    cls = {"id": 11, "kind": "classify", "file_id": 2, "other_id": None, "choice": "accept"}  # moves 2
    ok = {"id": 12, "kind": "classify", "file_id": 3, "other_id": None, "choice": "reject"}
    out = clashes(db, [dup, cls, ok])
    assert out == [{"file_id": 2, "pipeline_id": "IPB", "cards": [10, 11], "pages": [None, None],
                    "why": "moved by one card and kept as the better copy by another"}]
    assert clashes(db, [dup, dict(cls, choice="reject"), ok]) == []
    swap = {"id": 13, "kind": "crop", "file_id": 3, "other_id": 1, "choice": "swap"}          # moves 1 too
    assert clashes(db, [dup, swap])[0]["why"] == "moved by more than one card"


def test_safety_net_only_for_a_photo_on_a_paper_page():
    """#103: a crop covering under 70% of a page scan keeps the photo - only when the bigger one is a sheet of
    paper (A4/Letter, 2,400 px short edge); a camera photo and its crop keep the usual rule."""
    from imagepipe.phase3.run import paper_page

    assert paper_page({"width": 2480, "height": 3508}) and paper_page({"width": 7014, "height": 4960})
    assert paper_page({"width": 2550, "height": 3300})                 # Letter at 300 dpi
    assert not paper_page({"width": 4032, "height": 3024})             # a phone photo
    assert not paper_page({"width": 1240, "height": 1754})             # A4 shape, too small for a page scan


def _add_review(m, kind, file_id, other_id=None, proposal="08-size-dup", batch="2015-06", detail=None):
    from imagepipe.phase3.run import p3_schema

    p3_schema(m.db)
    cur = m.db.execute("INSERT INTO reviews (kind, file_id, other_id, proposal, detail, auto, dry, status, batch, "
                       "created_at) VALUES (?, ?, ?, ?, ?, 0, 0, 'pending', ?, ?)",
                       (kind, file_id, other_id, proposal, json.dumps(detail or {"sim": 95.0}), batch, m.now()))
    m.db.commit()
    return cur.lastrowid


@needs_exiftool
def test_group_card_corrupt_and_closing_stale_cards(tmp_path, monkeypatch):
    """#108 three linked photos are one group card; #106 Corrupt; #111 cards with nothing left to do close;
    #110 excluded names without a double ID."""
    from imagepipe.phase3 import decisions

    cfg, stack, fake = setup(tmp_path, monkeypatch)
    try:
        img = stack / "sorted" / "images" / "g"
        for n in range(6):
            save(picture(40 + n), img / f"p{n}.jpg", date=f"2015:06:14 1{n}:00:00")
        run_phase2(cfg)
        m = Manifest(cfg.manifest, cfg.tz)
        ids = [r[0] for r in m.db.execute("SELECT id FROM files WHERE status='processed' ORDER BY rel_path")]
        f0, f1, f2, f3, f4, f5 = ids
        a = _add_review(m, "duplicate", f0, f1)            # f0 -> f1
        b = _add_review(m, "crop", f1, f2)                 # f1 -> f2: with a, a group of 3 photos
        c = _add_review(m, "classify", f3, proposal="06-screenshot")
        e = _add_review(m, "duplicate", f4, f5)                          # a pair: stays an ordinary card
        m.close()
        listing = list_reviews(cfg, "pending")
        kinds = [(i["type"], i["kind"]) for i in listing["items"]]
        assert ("group", "group") in kinds and listing["total"] == 3      # group + c + e
        grp = next(i for i in listing["items"] if i["type"] == "group")
        assert sorted(grp["cards"]) == sorted([a, b]) and len(grp["photos"]) == 3 and grp["recommended"] == f2
        with pytest.raises(ValueError, match="kept photo"):
            decisions.save(cfg, "reviews", [{"group": grp["cards"], "keep": [f3]}])
        decisions.save(cfg, "reviews", [{"group": grp["cards"], "keep": [f2]},
                                        {"id": c, "choice": "corrupt"}, {"id": e, "choice": "swap"}])
        st = decisions.status(cfg, "reviews", "2015-06")
        assert (st["total"], st["undecided"], st["clashes"]) == (3, 0, [])    # the group isn't a clash with itself
        # a card whose keeper is gone before processing can never be done: closed with the reason
        m = Manifest(cfg.manifest, cfg.tz)
        m.db.execute("UPDATE files SET status='excluded' WHERE id=?", (f4,))
        m.db.commit()
        m.close()
        res = decisions.process(cfg, "reviews", "2015-06")
        assert res["failed"] == 0 and res["closed"] == 1
        m = Manifest(cfg.manifest, cfg.tz)
        st = {r[0]: (r[1], r[2]) for r in m.db.execute("SELECT id, status, note FROM reviews")}
        files = {r[0]: (r[1], r[2], r[3]) for r in m.db.execute("SELECT id, status, excluded_reason, current_path FROM files")}
        m.close()
        assert st[a][0] == st[b][0] == "grouped" and st[c][0] == "corrupt"
        assert st[e][0] == "closed" and "already moved" in st[e][1]
        assert files[f0][1].startswith("08-size-dup") and files[f1][1].startswith("08-size-dup")
        assert files[f2][0] in ("processed", "pending-conflict") and files[f3][1].startswith("10-corrupt")
        name = Path(files[f3][2]).name                                     # #110: <ID>.jpg, not <ID>_<ID>.jpg
        assert name.count("IP") == 1 and name.endswith(".jpg")
    finally:
        fake.close()


@needs_exiftool
def test_tidy_excluded_names(tmp_path, monkeypatch):
    from imagepipe.phase2.run import EXCLUDED_COLUMNS, tidy_excluded_names

    cfg, stack, fake = setup(tmp_path, monkeypatch)
    try:
        img = stack / "sorted" / "images" / "t"
        save(picture(70), img / "a.jpg")
        run_phase2(cfg)
        m = Manifest(cfg.manifest, cfg.tz)
        fid, pid, path = m.db.execute("SELECT id, pipeline_id, current_path FROM files WHERE status='processed'").fetchone()
        dest = stack / "sorted" / "excluded" / "08-size-dup" / f"{pid}_{pid}.jpg"
        dest.parent.mkdir(parents=True, exist_ok=True)
        Path(path).rename(dest)
        m.db.execute("UPDATE files SET status='excluded', current_path=? WHERE id=?", (str(dest), fid))
        m.db.commit()
        m.close()
        csvf = cfg.reports_dir / "excluded.csv"
        with open(csvf, "w", newline="") as fh:
            import csv as _csv

            w = _csv.DictWriter(fh, fieldnames=EXCLUDED_COLUMNS)
            w.writeheader()
            w.writerow({"pipeline_id": pid, "excluded_path": str(dest), "reason": "08-size-dup"})
        dry = tidy_excluded_names(cfg, dry_run=True)
        assert dry["found"] == 1 and dest.exists()
        real = tidy_excluded_names(cfg)
        assert real["renamed"] == 1 and not dest.exists() and dest.with_name(f"{pid}.jpg").exists()
        assert f"{pid}.jpg" in csvf.read_text() and f"{pid}_{pid}" not in csvf.read_text()
        m = Manifest(cfg.manifest, cfg.tz)
        assert m.db.execute("SELECT current_path FROM files WHERE id=?", (fid,)).fetchone()[0].endswith(f"/{pid}.jpg")
        m.close()
    finally:
        fake.close()


@needs_exiftool
def test_album_page_boxes_from_ollama(tmp_path, monkeypatch, fake_scansplitter):
    """#109: Ollama's boxes replace ScanSplitter's and the page waits for approval in ScanSplitter."""
    from imagepipe.phase3 import albums, decisions
    from imagepipe.tools import OllamaTool, ScanSplitterTool

    url, ss = fake_scansplitter
    cfg, stack, fake = setup(tmp_path, monkeypatch)
    cfg.tools.scansplitter = ScanSplitterTool(url=url)
    try:
        save(album_page(9), stack / "sorted" / "images" / "albums" / "page.jpg", model="Perfection V600")
        run_phase2(cfg)
        run_phase3(cfg)
        cfg.tools.ollama = OllamaTool(url=fake.url, model="fake-vl")
        it = list_reviews(cfg, "pending")["items"][0]
        decisions.save(cfg, "reviews", [{"id": it["id"], "choice": "scansplitter"}])
        assert decisions.process(cfg, "reviews")["done"] == 1
        scan = next(iter(ss.projects.values()))["scans"][0]
        assert len(scan["boxes"]) == 3 and scan["status"] != "approved" and fake.calls["boxes"] == 1
        b = scan["boxes"][1]   # 1000x1000 fake scan; Ollama said 520-1000 x 0-480: placed by its centre (#127),
        assert (b["x"], b["y"], b["id"]) == (760, 240, "ipc2")   # 3 mm smaller on every side
        assert 240 <= b["width"] < 480 and b["width"] == b["height"]
        m = Manifest(cfg.manifest, cfg.tz)
        row = m.db.execute("SELECT ollama_photos, ss_photos, note FROM album_splits").fetchone()
        m.close()
        assert row[0] == 3 and row[1] == 2 and "boxes set by Ollama" in row[2]
        scan["status"] = "approved"
        assert albums.run_fetch(cfg).get("photos-written") == 3
    finally:
        fake.close()


def test_whole_job_estimate(tmp_path, capsys, monkeypatch):
    from zoneinfo import ZoneInfo

    from imagepipe import jobeta

    m = Manifest(tmp_path / "m.db", ZoneInfo("Australia/Brisbane"))
    e = jobeta.JobETA(m, "phase3", "phase 3", [("a", 100), ("b", 50)])
    assert "No earlier phase 3 run" in capsys.readouterr().out
    e.start = jobeta.time.monotonic() - 100
    e.batch_done(100, "a")
    e.batch_done(50, "b")
    e.close()                                   # 150 photos in 100 s -> 1.5 photos/s remembered
    jobeta.JobETA(m, "phase3", "phase 3", [("c", 300), ("d", 150)])
    out = capsys.readouterr().out
    assert "450 photos" in out and "1.50 photos/s" in out and "about 5 min" in out
    m.close()


@needs_exiftool
def test_camera_photo_is_not_a_screenshot_unless_ollama_agrees(tmp_path, monkeypatch):
    """#114"""
    cfg, stack, fake = setup(tmp_path, monkeypatch, ollama={"category": "photo", "confidence": "high", "why": "x"})
    try:
        img = stack / "sorted" / "images" / "c"
        save(picture(81, mark=(255, 0, 0)), img / "screen-ish.jpg", model="Canon EOS 5D")   # model says screenshot
        save(picture(82, mark=(255, 0, 0)), img / "chat.jpg", model="")                     # a real screenshot
        run_phase2(cfg)
        res = run_phase3(cfg)
        assert res["stats"]["camera-kept-as-photo"] == 1 and res["stats"]["excluded:06-screenshot"] == 1
        assert fake.calls["ollama"] == 1                                    # asked about the camera photo only
    finally:
        fake.close()


@needs_exiftool
def test_bad_photo_doesnt_stop_the_run_and_rerun_makes_no_second_cards(tmp_path, monkeypatch):
    """#113 one photo failing is recorded and the run carries on; #117 a batch run again after a stop doesn't
    make second cards; damaged EXIF: the picture is used as stored."""
    from imagepipe.phase3 import run as p3run
    from PIL import ImageOps

    cfg, stack, fake = setup(tmp_path, monkeypatch)
    try:
        img = stack / "sorted" / "images" / "b"
        save(picture(91), img / "ok.jpg")
        save(picture(92), img / "bad.jpg", date="2015:06:14 11:00:00")
        save(picture(93, mark=(255, 0, 0)), img / "tagged.jpg", model="")
        exif_set(img / "tagged.jpg", "-XMP-dc:Subject=Holidays")            # a screenshot with your work: review
        run_phase2(cfg)
        real = p3run.Phase3.classify

        def classify(self, r, md):
            if Path(self.original_path(r["id"]) or "").name == "bad.jpg":
                raise TypeError("bad operand type for abs(): 'str'")
            return real(self, r, md)

        monkeypatch.setattr(p3run.Phase3, "classify", classify)
        res = run_phase3(cfg)
        assert res["status"] == "finished" and res["stats"]["error"] == 1 and res["stats"]["kept"] == 1
        assert res["stats"]["review:06-screenshot"] == 1
        m = Manifest(cfg.manifest, cfg.tz)
        m.db.execute("DELETE FROM p3_batches")                               # as if the batch had stopped
        m.db.commit()
        m.close()
        again = run_phase3(cfg)
        assert again["stats"]["already-waiting-review"] == 1 and "review:06-screenshot" not in again["stats"]
        assert list_reviews(cfg, "pending")["total"] == 1
        monkeypatch.setattr(ImageOps, "exif_transpose", lambda im: (_ for _ in ()).throw(TypeError("bad EXIF")))
        assert max(ft.load(str(next(stack.rglob("*.jpg"))), 64).size) <= 64     # used as stored
    finally:
        fake.close()


@needs_exiftool
def test_ollama_down_waits_then_stops_cleanly(tmp_path, monkeypatch):
    """#115"""
    from imagepipe.phase3 import run as p3run
    from imagepipe.tools import OllamaTool

    cfg, stack, fake = setup(tmp_path, monkeypatch)
    cfg.tools.ollama = OllamaTool(url="http://127.0.0.1:9", model="fake-vl")   # nothing listens there
    cfg.phase3.service_wait_minutes = 0
    monkeypatch.setattr(p3run.Phase3, "WAIT_STEP", 0)
    try:
        save(picture(95), stack / "sorted" / "images" / "o" / "a.jpg")
        run_phase2(cfg)
        res = run_phase3(cfg)
        assert res["status"] == "stopped" and res["batches"] == [] and Path(res["report"]).exists()
    finally:
        fake.close()


@needs_exiftool
def test_dates_differ_confirm_first_and_not_the_same_photo(tmp_path, monkeypatch):
    """#116: copies that disagree on the date aren't merged automatically - the card carries both dates and the
    date picked is used; an older merge can be undone from its conflict card ('not the same photo')."""
    from imagepipe.phase2 import meta
    from imagepipe.phase3 import decisions
    from imagepipe.phase3.run import review_actor

    cfg, stack, fake = setup(tmp_path, monkeypatch)
    try:
        img = stack / "sorted" / "images" / "d"
        save(picture(101), img / "a.jpg", date="2008:08:30 19:21:51")
        save(picture(101).resize((1100, 825)), img / "b.jpg", date="2008:08:30 19:07:12")   # same scene, 14.7 min
        save(picture(102), img / "c.jpg", date="2008:08:30 20:00:00")
        save(picture(103), img / "d.jpg", date="2008:08:30 20:30:00")
        exif_set(img / "d.jpg", "-XMP-dc:Subject=Fireworks")
        run_phase2(cfg)
        res = run_phase3(cfg)
        assert res["stats"]["auto-held:dates-differ"] == 1 and "excluded:08-size-dup" not in res["stats"]
        card = next(i for i in list_reviews(cfg, "pending")["items"] if i["kind"] in ("duplicate", "crop"))
        assert card["detail"]["held"].startswith("dates taken differ") and len(card["detail"]["when"]) == 2
        decisions.save(cfg, "reviews", [{"id": card["id"], "choice": "accept", "date_from": card["file"]["id"]}])
        assert decisions.process(cfg, "reviews")["done"] == 1
        m = Manifest(cfg.manifest, cfg.tz)
        assert m.db.execute("SELECT COUNT(*) FROM conflicts WHERE status='pending'").fetchone()[0] == 0
        kept = m.db.execute("SELECT date_taken FROM files WHERE id=?", (card["other"]["id"],)).fetchone()[0]
        assert "19:07:12" in kept                                           # the picked copy's date
        ids = {Path(r[1]).name: r[0] for r in m.db.execute("SELECT id, original_path FROM copies WHERE role='original'")}
        m.close()
        # an older-style merge: c merged into d by hand, raising a date conflict - then "not the same photo"
        p = review_actor(cfg)
        c_row = next(p.row(i) for n, i in ids.items() if n == "c.jpg")
        d_row = next(p.row(i) for n, i in ids.items() if n == "d.jpg")
        exif_set(Path(c_row["current_path"]), "-XMP-dc:Subject=Party")
        p.apply_duplicate(d_row, meta.read_meta(p.tools.r, d_row["current_path"]), c_row,
                          meta.read_meta(p.tools.r, c_row["current_path"]), 95.0)
        p.m.db.commit()
        p.close()
        conf = next(r for r in decisions_listing(cfg) if r["notsame"])
        decisions.save(cfg, "conflicts", [{"id": conf["id"], "choice": "notsame"}])
        assert decisions.process(cfg, "conflicts")["done"] == 1
        m = Manifest(cfg.manifest, cfg.tz)
        c_now = m.db.execute("SELECT status FROM files WHERE id=?", (c_row["id"],)).fetchone()[0]
        pair = m.db.execute("SELECT 1 FROM not_same").fetchone()
        d_path = m.db.execute("SELECT current_path FROM files WHERE id=?", (d_row["id"],)).fetchone()[0]
        m.close()
        assert c_now == "processed" and pair
        from imagepipe.exiftool import ExifTool

        et = ExifTool(read=True)
        subj = et.read(d_path, ("-XMP-dc:Subject",)).get("Subject")
        et.close()
        assert subj in ("Fireworks", ["Fireworks"])                         # "Party" taken off again
    finally:
        fake.close()


def decisions_listing(cfg):
    from imagepipe.phase2 import conflicts as cf

    m = Manifest(cfg.manifest, cfg.tz)
    try:
        return cf.listing(m.db, "pending", limit=50)["rows"]
    finally:
        m.close()


@needs_exiftool
def test_move_to_any_endpoint_and_ignore(tmp_path, monkeypatch):
    """#119: a "Not a photo?" card can be moved to any endpoint in the Move to list; Ignore keeps it."""
    from imagepipe import endpoints
    from imagepipe.phase3 import decisions

    cfg, stack, fake = setup(tmp_path, monkeypatch)
    try:
        keys = [e.key for e in endpoints.move_list(cfg)]
        assert "sorted/documents" in keys and "excluded/18-junk" in keys and "quarantine/uncertain" in keys
        assert "excluded/08-size-dup" not in keys and "sorted/fonts" not in keys and "quarantine/unsupported" not in keys
        img = stack / "sorted" / "images" / "m"
        for n in range(3):
            save(picture(110 + n, mark=(255, 0, 0)), img / f"s{n}.jpg", model="")
            exif_set(img / f"s{n}.jpg", "-XMP-dc:Subject=Work")                 # your work: review, not automatic
        run_phase2(cfg)
        run_phase3(cfg)
        cards = list_reviews(cfg, "pending")
        assert [i["proposal_key"] for i in cards["items"]] == ["excluded/06-screenshot"] * 3
        assert any(e["key"] == "sorted/documents" for e in cards["move_list"])
        a, b, c = cards["items"]
        with pytest.raises(ValueError):
            decisions.save(cfg, "reviews", [{"id": a["id"], "choice": "move:excluded/08-size-dup"}])
        decisions.save(cfg, "reviews", [{"id": a["id"], "choice": "move:sorted/documents"},
                                        {"id": b["id"], "choice": "move:excluded/18-junk"},
                                        {"id": c["id"], "choice": "reject"}])
        assert decisions.process(cfg, "reviews")["done"] == 3
        assert len(list((stack / "sorted" / "documents").rglob("*.jpg"))) == 1
        assert len(list((stack / "sorted" / "excluded" / "18-junk").glob("*.jpg"))) == 1
        m = Manifest(cfg.manifest, cfg.tz)
        st = m.db.execute("SELECT status FROM files WHERE id=?", (c["file"]["id"],)).fetchone()[0]
        m.close()
        assert st in ("processed", "pending-conflict")
        # Settings > Endpoints decides the list
        cfg.endpoints_move_list = ["sorted/code"]
        assert [e.key for e in endpoints.move_list(cfg)] == ["sorted/code"]
    finally:
        fake.close()


@needs_exiftool
def test_keep_all_and_move_to_on_duplicate_cards(tmp_path, monkeypatch):
    """#123: Keep all on a group and Keep both on a pair record the photos as different; a Move to place on pair
    and group cards sends the moved photos there (still merged into the kept one)."""
    from imagepipe.phase3 import decisions

    cfg, stack, fake = setup(tmp_path, monkeypatch)
    try:
        img = stack / "sorted" / "images" / "g"
        for n in range(10):
            save(picture(60 + n), img / f"p{n}.jpg", date=f"2015:06:14 1{n % 10}:00:00")
        run_phase2(cfg)
        m = Manifest(cfg.manifest, cfg.tz)
        f = [r[0] for r in m.db.execute("SELECT id FROM files WHERE status='processed' ORDER BY rel_path")]
        g1 = [_add_review(m, "duplicate", f[0], f[1]), _add_review(m, "crop", f[1], f[2])]     # group: keep all
        both = _add_review(m, "duplicate", f[3], f[4])                                         # pair: keep both
        junk = _add_review(m, "duplicate", f[5], f[6])                                         # pair: f5 to junk
        g2 = [_add_review(m, "duplicate", f[7], f[8]), _add_review(m, "duplicate", f[8], f[9])]  # group to junk
        m.close()
        with pytest.raises(ValueError, match="isn't a place"):
            decisions.save(cfg, "reviews", [{"id": junk, "choice": "accept", "move_to": "sorted/images"}])
        with pytest.raises(ValueError, match="isn't a place"):
            decisions.save(cfg, "reviews", [{"id": junk, "choice": "accept", "move_to": "excluded/02-pixel-dup"}])
        decisions.save(cfg, "reviews", [{"group": g1, "keep": [f[0], f[1], f[2]]},
                                        {"id": both, "choice": "reject"},
                                        {"id": junk, "choice": "accept", "move_to": "excluded/18-junk"},
                                        {"group": g2, "keep": [f[9]], "move_to": "excluded/18-junk"}])
        items = {i["id"]: i for i in list_reviews(cfg, "pending")["items"]}
        assert items[junk]["move_to"] == "excluded/18-junk" and items[g2[0]]["move_to"] == "excluded/18-junk"
        res = decisions.process(cfg, "reviews", "2015-06")
        assert (res["done"], res["failed"]) == (6, 0)
        m = Manifest(cfg.manifest, cfg.tz)
        st = {r[0]: (r[1], r[2]) for r in m.db.execute("SELECT id, status, excluded_reason FROM files")}
        pairs = {(r[0], r[1]) for r in m.db.execute("SELECT a_id, b_id FROM not_same")}
        notes = {r[0]: r[1] for r in m.db.execute("SELECT id, note FROM reviews")}
        merged = m.db.execute("SELECT COUNT(*) FROM merges").fetchone()[0]
        m.close()
        for i in (0, 1, 2, 3, 4, 6, 9):
            assert st[f[i]][0] in ("processed", "pending-conflict")
        for i in (5, 7, 8):
            assert st[f[i]][0] == "excluded" and st[f[i]][1].startswith("18-junk")
        assert len(list((stack / "sorted" / "excluded" / "18-junk").glob("*.jpg"))) == 3
        assert not (stack / "sorted" / "excluded" / "08-size-dup").exists() or \
            not list((stack / "sorted" / "excluded" / "08-size-dup").glob("*.jpg"))
        expect = {tuple(sorted(x)) for x in ((f[0], f[1]), (f[0], f[2]), (f[1], f[2]), (f[3], f[4]))}
        assert expect <= pairs and len(pairs) == 4
        assert "kept all 3" in notes[g1[0]]
        assert merged >= 0
    finally:
        fake.close()


@needs_exiftool
def test_recheck_cards_made_under_older_rules(tmp_path, monkeypatch):
    """#124: cards record their rules version; waiting cards without a choice made under older rules are counted,
    and Re-check (dry run first) closes the ones today's rules wouldn't make."""
    from imagepipe.phase3 import decisions
    from imagepipe.phase3.recheck import outdated_count, run_recheck

    cfg, stack, fake = setup(tmp_path, monkeypatch)
    try:
        img = stack / "sorted" / "images" / "r"
        for n in range(4):
            save(picture(80 + n), img / f"p{n}.jpg", date=f"2015:06:14 1{n}:00:00")  # camera photos
        run_phase2(cfg)
        m = Manifest(cfg.manifest, cfg.tz)
        f = [r[0] for r in m.db.execute("SELECT id FROM files WHERE status='processed' ORDER BY rel_path")]
        old = _add_review(m, "classify", f[0], proposal="06-screenshot")      # made before rules were recorded
        chosen = _add_review(m, "classify", f[1], proposal="06-screenshot")
        dup = _add_review(m, "duplicate", f[2], f[3])
        m.close()
        decisions.save(cfg, "reviews", [{"id": chosen, "choice": "reject"}])
        assert list_reviews(cfg, "pending")["outdated"] == 1                  # only the classify card without a choice
        dry = run_recheck(cfg, "reviews", dry_run=True)
        assert dry["results"] == {"closed": 1}
        m = Manifest(cfg.manifest, cfg.tz)
        assert m.db.execute("SELECT status FROM reviews WHERE id=?", (old,)).fetchone()[0] == "pending"
        m.close()
        real = run_recheck(cfg, "reviews")
        assert real["results"] == {"closed": 1}
        m = Manifest(cfg.manifest, cfg.tz)
        st = {r[0]: (r[1], r[2]) for r in m.db.execute("SELECT id, status, note FROM reviews")}
        assert outdated_count(m.db, "reviews") == 0
        m.close()
        assert st[old][0] == "closed" and "rules v2" in st[old][1]
        assert st[chosen][0] == "pending" and st[dup][0] == "pending"      # chosen / not affected: untouched
        assert run_recheck(cfg, "conflicts")["checked"] == 0
        # cards made now carry today's version
        from imagepipe.phase3.recheck import review_rules

        assert review_rules("classify") == 2 and review_rules("album") == 1
    finally:
        fake.close()


@needs_exiftool
def test_scansplitter_project_deleted_early_then_cleanup(tmp_path, monkeypatch, fake_scansplitter):
    """#125: an album page whose ScanSplitter project was deleted before it was fetched comes back to the Review
    tab and can be sent again; finished projects are deleted after the wait (dry run first)."""
    from imagepipe.phase3 import albums, decisions
    from imagepipe.sscleanup import run_cleanup
    from imagepipe.tools import ScanSplitterTool

    url, ss = fake_scansplitter
    cfg, stack, fake = setup(tmp_path, monkeypatch)
    cfg.tools.scansplitter = ScanSplitterTool(url=url, approval="review", delete_after_days=0)
    try:
        img = stack / "sorted" / "images" / "albums"
        save(album_page(9), img / "page1.jpg", model="Perfection V600")
        run_phase2(cfg)
        run_phase3(cfg)
        it = list_reviews(cfg, "pending")["items"][0]
        decisions.save(cfg, "reviews", [{"id": it["id"], "choice": "scansplitter"}])
        assert decisions.process(cfg, "reviews")["done"] == 1
        ss.projects.clear()                                                   # you deleted it in ScanSplitter
        assert albums.run_fetch(cfg).get("back-to-review") == 1
        back = list_reviews(cfg, "pending")["items"]
        assert len(back) == 1 and back[0]["kind"] == "album" and "deleted before it finished" in back[0]["note"]
        m = Manifest(cfg.manifest, cfg.tz)
        assert m.db.execute("SELECT status FROM files WHERE id=?", (it["file"]["id"],)).fetchone()[0] != "splitting"
        m.close()
        decisions.save(cfg, "reviews", [{"id": back[0]["id"], "choice": "scansplitter"}])   # send it again
        assert decisions.process(cfg, "reviews")["done"] == 1
        assert len(ss.projects) == 1
        pid = next(iter(ss.projects))
        assert run_cleanup(cfg)["stats"] == {"kept": 1}                       # not approved yet
        ss.projects[pid]["scans"][0]["status"] = "approved"
        albums.run_fetch(cfg)                                                 # fetched - and cleaned up after it
        assert pid not in ss.projects
        m = Manifest(cfg.manifest, cfg.tz)
        how = m.db.execute("SELECT how FROM ss_projects WHERE project=?", (pid,)).fetchone()[0]
        m.close()
        assert how == "deleted"
    finally:
        fake.close()


@needs_exiftool
def test_cleanup_waits_and_dry_run_changes_nothing(tmp_path, monkeypatch, fake_scansplitter):
    from imagepipe.phase3 import albums, decisions
    from imagepipe.sscleanup import run_cleanup
    from imagepipe.tools import ScanSplitterTool

    url, ss = fake_scansplitter
    cfg, stack, fake = setup(tmp_path, monkeypatch)
    cfg.tools.scansplitter = ScanSplitterTool(url=url, delete_finished=False)
    try:
        save(album_page(10), stack / "sorted" / "images" / "albums" / "p.jpg", model="Perfection V600")
        run_phase2(cfg)
        run_phase3(cfg)
        it = list_reviews(cfg, "pending")["items"][0]
        decisions.save(cfg, "reviews", [{"id": it["id"], "choice": "scansplitter"}])
        decisions.process(cfg, "reviews")                                     # approved automatically and fetched
        pid = next(iter(ss.projects))
        res = run_cleanup(cfg)
        assert res["stats"] == {"kept": 1}                                    # 30-day wait
        cfg.tools.scansplitter.delete_after_days = 0
        assert run_cleanup(cfg, dry_run=True)["stats"] == {"would-be-deleted": 1} and pid in ss.projects
        assert run_cleanup(cfg)["stats"] == {"kept": 1}                       # the setting is off
        cfg.tools.scansplitter.delete_finished = True
        assert run_cleanup(cfg)["stats"] == {"deleted": 1} and pid not in ss.projects
        assert albums.run_fetch(cfg) == {}                                    # gone: nothing followed any more
    finally:
        fake.close()


def test_scansplitter_boxes_are_placed_by_their_centre():
    """#127: ScanSplitter's x/y is the box centre; Ollama's boxes are shrunk by a margin; old boxes are fixed once."""
    from imagepipe.scansplitter import box_rect, boxes_from, fix_old_box, px_per_mm

    scan = {"width": 2000, "height": 1000}
    b = boxes_from([[100, 200, 500, 800]], scan, {"id": "x", "angle": 12.5, "x": 1}, margin=10)[0]
    assert b == {"angle": 0, "id": "ipc1", "x": 600, "y": 500, "width": 780, "height": 580}
    assert box_rect(b) == (210, 210, 780, 580)
    assert boxes_from([[0, 0, 20, 20]], scan, margin=500)[0]["width"] == 20      # never below half size
    assert box_rect({"x": 500, "y": 500, "width": 200, "height": 100, "angle": 89.99}) == (450, 400, 100, 200)
    old = {"id": "ip3", "x": 100, "y": 50, "width": 400, "height": 200, "angle": 0}
    fixed = fix_old_box(old, margin=20)
    assert fixed == {"id": "ipc3", "x": 300, "y": 150, "width": 360, "height": 160, "angle": 0}
    assert fix_old_box(fixed) is None and fix_old_box({"id": "f5fccb7f", "x": 1}) is None   # once; not ScanSplitter's
    assert px_per_mm(scan, page_width_mm=200) == 10                           # PDF page width
    assert round(px_per_mm(scan, dpi=254, src_width=4000), 3) == 5             # 10 px/mm in the file, scan half size
    assert round(px_per_mm(scan), 3) == round(1000 / 210, 3)                    # A4-wide page


@needs_exiftool
def test_fix_old_boxes_and_place_faces_again(tmp_path, monkeypatch, fake_scansplitter):
    """#127: boxes 0.9.7-0.9.10 sent (top-left meant, centre read) are moved onto their photos on pages not approved
    yet - once; faces placed on split photos with boxes read the wrong way are placed again."""
    from imagepipe.boxfix import _legacy, run_fix_boxes, run_replace_faces
    from imagepipe.phase2 import meta
    from imagepipe.phase3.albums import ensure, face_plan_for
    from imagepipe.tools import ScanSplitterTool

    url, ss = fake_scansplitter
    cfg, stack, fake = setup(tmp_path, monkeypatch)
    cfg.tools.scansplitter = ScanSplitterTool(url=url)
    try:
        page = stack / "sorted" / "images" / "albums" / "page.jpg"
        save(picture(70, size=(2000, 1000)), page, model="Perfection V600")
        run_phase2(cfg)
        m = Manifest(cfg.manifest, cfg.tz)
        fid, cur = m.db.execute("SELECT id, current_path FROM files").fetchone()
        m.close()
        from imagepipe.exiftool import ExifTool

        et, er = ExifTool(read=False), ExifTool()
        if True:
            meta._write_regions(et, Path(cur), {"AppliedToDimensions": {"W": 2000, "H": 1000, "Unit": "pixel"},
                                                "RegionList": [{"Name": "Ann", "Type": "Face", "Area": {
                                                    "X": 0.75, "Y": 0.5, "W": 0.05, "H": 0.1, "Unit": "normalized"}}]})
        old = [{"id": "ip1", "x": 0, "y": 0, "width": 1000, "height": 1000, "angle": 0},
               {"id": "ip2", "x": 1000, "y": 0, "width": 1000, "height": 1000, "angle": 0}]
        ss.projects["p1"] = {"id": "p1", "name": "ImagePipe album pages x", "settings": {}, "scans": [
            {"id": "s1", "width": 2000, "height": 1000, "status": "needs_review", "boxes": [dict(b) for b in old],
             "revision": 1},
            {"id": "s2", "width": 2000, "height": 1000, "status": "approved", "boxes": [dict(b) for b in old],
             "revision": 1}]}
        # the page was split from s2 (approved) - its photos got the face placed the old way
        photos = []
        for n in (1, 2):
            pth = stack / "sorted" / "images" / "album-pages" / f"album-{n}.jpg"
            pth.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (500, 500), (n * 60, 90, 90)).save(pth, "JPEG")
            photos.append(pth)
        centre = [{**b, "x": b["x"] + 500, "y": 500} for b in old]       # s2's boxes as ScanSplitter reads them
        ss.projects["p1"]["scans"][1]["boxes"] = centre
        md = {"orientation": 1, "regions": {"RegionList": [{"Name": "Ann", "Type": "Face", "Area": {
            "X": 0.75, "Y": 0.5, "W": 0.05, "H": 0.1, "Unit": "normalized"}}]}}
        jp = [(f"{i}", p.read_bytes()) for i, p in enumerate(photos)]
        wrong, _ = face_plan_for(md, _legacy(centre), 2000, 1000, jp)
        assert wrong[0] and wrong[1]                       # the old reading put Ann on the edge of both photos
        meta._write_regions(et, photos[0], wrong[0])
        meta._write_regions(et, photos[1], wrong[1])
        m = Manifest(cfg.manifest, cfg.tz)
        ensure(m.db)
        m.db.execute("INSERT INTO album_splits (file_id, batch, project, scan_id, status, exported_at, photos) VALUES "
                     "(?, 'b', 'p1', 's2', 'split', ?, ?)", (fid, m.now(), json.dumps([str(p) for p in photos])))
        m.db.commit()
        m.close()

        assert run_fix_boxes(cfg, dry_run=True)["stats"] == {"approved-pages-left": 1, "boxes": 2,
                                                              "pages-would-be-fixed": 1}
        assert ss.projects["p1"]["scans"][0]["boxes"][0]["id"] == "ip1"
        run_fix_boxes(cfg)
        b1, b2 = ss.projects["p1"]["scans"][0]["boxes"]
        assert (b1["id"], b1["x"], b1["y"], b2["x"]) == ("ipc1", 500, 500, 1500) and b1["width"] < 1000
        assert ss.projects["p1"]["scans"][1]["boxes"] == centre             # approved: left as it is
        assert run_fix_boxes(cfg)["stats"] == {"approved-pages-left": 1}    # never moved twice

        assert run_replace_faces(cfg, dry_run=True)["stats"] == {"photos-would-change": 2}
        assert run_replace_faces(cfg)["stats"] == {"photos-changed": 2}
        r1 = meta.read_meta(er, photos[0]).get("regions")
        r2 = meta.read_meta(er, photos[1]).get("regions")
        assert not (r1 or {}).get("RegionList")
        a = r2["RegionList"][0]
        assert a["Name"] == "Ann" and (round(float(a["Area"]["X"]), 3), round(float(a["Area"]["Y"]), 3)) == (0.5, 0.5)
        assert run_replace_faces(cfg)["stats"] == {"photos-unchanged": 2}
        et.close()
        er.close()
    finally:
        fake.close()



@needs_exiftool
def test_one_card_per_photo(tmp_path, monkeypatch):
    """#129: the same pair on two cards becomes one card (agreeing choices kept, clashing ones cleared with a
    note); a duplicate card waits behind a Not a photo? card on the same photo and closes if that photo moves;
    a clash at Process batch no longer stops the rest."""
    from imagepipe.phase3 import decisions

    cfg, stack, fake = setup(tmp_path, monkeypatch)
    try:
        img = stack / "sorted" / "images" / "o"
        for n in range(8):
            save(picture(90 + n), img / f"p{n}.jpg", date=f"2015:06:14 1{n}:00:00")
        run_phase2(cfg)
        m = Manifest(cfg.manifest, cfg.tz)
        f = [r[0] for r in m.db.execute("SELECT id FROM files WHERE status='processed' ORDER BY rel_path")]
        a1 = _add_review(m, "duplicate", f[0], f[1])
        a2 = _add_review(m, "crop", f[1], f[0])            # same pair, other way round
        b1 = _add_review(m, "duplicate", f[2], f[3])
        b2 = _add_review(m, "duplicate", f[2], f[3])       # same pair again
        hid = _add_review(m, "duplicate", f[4], f[5])
        cls = _add_review(m, "classify", f[4], proposal="06-screenshot")
        m.close()
        decisions.save(cfg, "reviews", [{"id": a1, "choice": "accept"},   # keep f1
                                        {"id": a2, "choice": "accept"},   # keep f0 - clashes with a1
                                        {"id": b2, "choice": "swap"}])    # keep f2 (b1 undecided)
        m = Manifest(cfg.manifest, cfg.tz)
        st = decisions.merge_shared(m.db, m.now())
        rows = {r["id"]: r for r in m.db.execute("SELECT * FROM reviews")}
        m.close()
        assert st == {"merged": 2, "cleared": 1}
        assert rows[a2]["status"] == rows[b2]["status"] == "merged"
        assert rows[a1]["choice"] is None and "clashed" in rows[a1]["note"]
        assert rows[b1]["choice"] == "swap"                                 # agreeing choice carried over
        items = list_reviews(cfg, "pending")["items"]
        assert {i["id"] for i in items} == {a1, b1, cls}                    # hid waits behind the classify card
        decisions.save(cfg, "reviews", [{"id": a1, "choice": "swap"}, {"id": cls, "choice": "accept"}])
        res = decisions.process(cfg, "reviews")
        assert res["failed"] == 0
        m = Manifest(cfg.manifest, cfg.tz)
        assert m.db.execute("SELECT status FROM reviews WHERE id=?", (hid,)).fetchone()[0] == "closed"
        m.close()
        # safety net: a clash between kinds that can share a photo no longer stops the batch
        m = Manifest(cfg.manifest, cfg.tz)
        c1 = _add_review(m, "small", f[6], proposal="09-small-no-match")
        c2 = _add_review(m, "duplicate", f[7], f[6])
        m.close()
        decisions.save(cfg, "reviews", [{"id": c1, "choice": "accept"},      # moves f6
                                        {"id": c2, "choice": "accept"}])     # keeps f6 as the better copy
        res = decisions.process(cfg, "reviews")
        assert res["put_back"] == 2 and res["done"] == 0
        m = Manifest(cfg.manifest, cfg.tz)
        notes = [r[0] for r in m.db.execute("SELECT note FROM reviews WHERE id IN (?, ?) AND status='pending' "
                                             "AND choice IS NULL", (c1, c2))]
        m.close()
        assert len(notes) == 2 and all("clashed" in n for n in notes)
    finally:
        fake.close()
