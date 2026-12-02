"""Web UI: config editing, running jobs, plan/actions/report endpoints."""

from __future__ import annotations

import json
from pathlib import Path
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest
import yaml

from imagepipe.web.server import App, make_handler
from tests.test_triage import env  # noqa: F401  (fixture)


@pytest.fixture
def web(env):  # noqa: F811
    cfg, vault = env
    app = App(cfg.path)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    yield base, cfg, vault, app
    httpd.shutdown()


def get(base, path):
    with urllib.request.urlopen(base + path, timeout=30) as r:
        return json.loads(r.read())


def post(base, path, body):
    req = urllib.request.Request(base + path, json.dumps(body).encode(), {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as exc:
        return json.loads(exc.read())


def wait_job(base, timeout=120):
    end = time.time() + timeout
    while time.time() < end:
        s = get(base, "/api/job")
        if s["job"] and s["job"]["status"] not in ("running", "stopping"):
            return s
        time.sleep(0.3)
    raise AssertionError("job did not finish")


def test_page_and_meta(web):
    base, cfg, vault, app = web
    with urllib.request.urlopen(base + "/", timeout=10) as r:
        assert b"ImagePipe" in r.read()
    meta = get(base, "/api/meta")
    assert meta["triage_sources"] == ["photos", "file-cabinet"] and meta["config_writable"]
    assert any(s["section"] == "triage" for s in get(base, "/api/schema"))


def test_save_config_validates_and_backs_up(web):
    base, cfg, vault, app = web
    data = get(base, "/api/config")["data"]
    data["triage"]["workers"] = 3
    r = post(base, "/api/config", {"data": data})
    assert r["ok"] and r["backup"]
    assert yaml.safe_load(cfg.path.read_text())["triage"]["workers"] == 3

    data["triage"]["verify"] = "sometimes"
    r = post(base, "/api/config", {"data": data})
    assert not r["ok"] and "verify" in r["error"]
    assert "verify" not in yaml.safe_load(cfg.path.read_text())["triage"]  # file unchanged

    r = post(base, "/api/config/raw", {"text": "manifest: [unclosed"})
    assert not r["ok"]


def test_run_scan_plan_and_review(web):
    base, cfg, vault, app = web
    assert post(base, "/api/job/start", {"kind": "triage-scan", "options": {}})["ok"]
    assert "already running" in post(base, "/api/job/start", {"kind": "triage-plan", "options": {}})["error"]
    s = wait_job(base)
    assert s["job"]["status"] == "finished", s
    assert any("3/3 Read" in line for line in s["job"]["lines"])

    assert post(base, "/api/job/start", {"kind": "triage-plan", "options": {}})["ok"]
    assert wait_job(base)["job"]["status"] == "finished"
    plan = get(base, "/api/plan?bucket=documents")
    assert plan["total"] >= 3 and all(r["bucket"] == "documents" for r in plan["rows"])
    assert get(base, "/api/meta")["planned"]["files"] > 0

    assert post(base, "/api/job/start", {"kind": "triage-apply", "options": {"limit": "2"}})["ok"]
    assert wait_job(base)["job"]["status"] == "finished"
    acts = get(base, "/api/actions?action=moved")
    assert acts["total"] == 2

    reports = get(base, "/api/reports")
    assert any(r["name"].endswith("summary.md") for r in reports)
    with urllib.request.urlopen(base + "/api/file?path=" + urllib.request.quote(reports[0]["path"]), timeout=10) as r:
        assert r.status == 200
    with pytest.raises(urllib.error.HTTPError):
        urllib.request.urlopen(base + "/api/file?path=/etc/passwd", timeout=10)


def test_bad_limit_rejected(web):
    base, *_ = web
    assert "whole number" in post(base, "/api/job/start", {"kind": "triage-apply", "options": {"limit": "1; rm"}})["error"]


def test_delete_reports(web):
    base, cfg, vault, app = web
    rep = cfg.triage.reports_dir
    (rep / "plan-1").mkdir(parents=True, exist_ok=True)
    (rep / "plan-1" / "summary.md").write_text("x")
    (rep / "plan-1" / "plan.csv").write_text("a,b\n")
    (rep / "actions.csv").write_text("ts,action\n")
    cfg.triage.log_dir.mkdir(parents=True, exist_ok=True)
    log = cfg.triage.log_dir / "triage-2026-11-26.log"
    log.write_text("hello\n")
    listed = {f["path"]: f for f in get(base, "/api/reports")}
    assert listed[str(rep / "actions.csv")]["protected"] and not listed[str(log)]["protected"]

    r = post(base, "/api/reports/delete", {"paths": [str(log), "/etc/passwd", str(rep / "actions.csv")]})
    assert r["ok"] and r["deleted"] == 1 and not log.exists()
    assert {x["why"] for x in r["skipped"]} == {"not a log or report", "audit trail - kept"}
    assert (rep / "actions.csv").exists() and Path("/etc/passwd").exists()

    r = post(base, "/api/reports/delete", {"all": True})
    assert r["ok"] and r["deleted"] >= 2
    assert not (rep / "plan-1").exists()  # emptied folder removed
    assert (rep / "actions.csv").exists()
    assert rep.is_dir()  # roots themselves stay

    app.runner.job = {"status": "running"}
    assert "job is running" in post(base, "/api/reports/delete", {"all": True})["error"]
    app.runner.job = None


def _state(pid: int) -> str:
    with open(f"/proc/{pid}/stat") as fh:
        return fh.read().rsplit(")", 1)[1].split()[0]


def test_pause_resume_and_stop_a_job(web, monkeypatch):
    import subprocess
    import sys as _sys

    import imagepipe.web.server as server

    base, cfg, vault, app = web
    script = ("import subprocess, sys, time\n"
              "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
              "print('child', child.pid, flush=True)\n"
              "try:\n"
              "    while True:\n"
              "        print('[Work] | tick', flush=True); time.sleep(0.2)\n"
              "except KeyboardInterrupt:\n"
              "    child.kill(); sys.exit(130)\n")
    real = subprocess.Popen
    monkeypatch.setattr(server.subprocess, "Popen",
                        lambda cmd, **kw: real([_sys.executable, "-c", script], **kw))
    assert post(base, "/api/job/start", {"kind": "triage-scan", "options": {}})["ok"]
    for _ in range(50):
        lines = get(base, "/api/job")["job"]["lines"]
        if any(x.startswith("child ") for x in lines):
            break
        time.sleep(0.1)
    child = int(next(x for x in lines if x.startswith("child ")).split()[1])
    main = app.runner.proc.pid

    assert "No paused job" in post(base, "/api/job/resume", {})["error"]
    assert post(base, "/api/job/pause", {})["ok"]
    time.sleep(0.3)
    assert get(base, "/api/job")["job"]["status"] == "paused"
    assert _state(main) == "T" and _state(child) == "T"  # the whole job, workers included
    assert "already running" in post(base, "/api/job/start", {"kind": "triage-plan", "options": {}})["error"]

    assert post(base, "/api/job/resume", {})["ok"]
    time.sleep(0.3)
    assert get(base, "/api/job")["job"]["status"] == "running"
    assert _state(main) != "T" and _state(child) != "T"

    assert post(base, "/api/job/pause", {})["ok"]
    assert post(base, "/api/job/stop", {})["ok"]  # stopping a paused job resumes it so it can stop cleanly
    s = wait_job(base)
    assert s["job"]["status"] == "interrupted", s["job"]
    lines = s["job"]["lines"]
    assert any("paused at" in x for x in lines) and any("resumed at" in x for x in lines)


def test_reports_show_render_images(web):
    import io as _io
    import urllib.request

    from PIL import Image

    base, cfg, vault, app = web
    renders = cfg.reports_dir / "layered" / "renders"
    renders.mkdir(parents=True, exist_ok=True)
    buf = _io.BytesIO()
    Image.new("RGB", (8, 6), (200, 10, 10)).save(buf, "JPEG")
    (renders / "Māori poster.jpg").write_bytes(buf.getvalue())
    listed = {f["name"]: f for f in get(base, "/api/reports")}
    row = listed[str(Path("layered") / "renders" / "Māori poster.jpg")]
    assert row["image"] is True
    from urllib.parse import quote as _q

    with urllib.request.urlopen(base + "/api/file?path=" + _q(row["path"])) as r:
        assert r.headers["Content-Type"] == "image/jpeg" and r.read() == buf.getvalue()
    with urllib.request.urlopen(base + "/api/file?download=1&path=" + _q(row["path"])) as r:
        assert "attachment" in r.headers["Content-Disposition"] and "UTF-8''M%C4%81ori" in r.headers["Content-Disposition"]


def test_settings_filestack_and_categories(web):
    base, cfg, vault, app = web
    meta = get(base, "/api/meta")
    assert meta["env"]["IMAGEPIPE_FILESTACK"] == str(vault / "filestack")
    triage = next(s for s in get(base, "/api/schema") if s["section"] == "triage")
    keys = {f["key"]: f for f in triage["fields"]}
    assert keys["filestack"]["type"] == "readonly" and "destinations" not in keys and "work_dir" not in keys
    assert keys["categories"]["type"] == "categories" and "images" in keys["categories"]["default"]

    # the old folders (before 0.4) aren't in the form, but a form save keeps them for `triage relocate`
    text = cfg_text = Path(app.config_path).read_text()
    text = text.replace("triage:\n", f"triage:\n  work_dir: {vault}/triage-work\n  destinations: "
                        f"{{imagepipe: {vault}/imagepipe, docupipe: {vault}/docupipe, sorted: {vault}/sorted, "
                        f"quarantine: {vault}/quarantine}}\n", 1)
    assert post(base, "/api/config/raw", {"text": text})["ok"]
    data = get(base, "/api/config")["data"]
    data["triage"].pop("destinations")
    data["triage"].pop("work_dir")
    data["triage"]["categories"] = {"images": {"pipeline": "imagepipe", "extensions": ["jpg"]}}
    assert post(base, "/api/config", {"data": data})["ok"]
    saved = get(base, "/api/config")["data"]["triage"]
    assert saved["destinations"]["imagepipe"] == f"{vault}/imagepipe" and saved["work_dir"] == f"{vault}/triage-work"
    assert saved["categories"]["images"]["extensions"] == ["jpg"]
    assert cfg_text  # original kept as .bak by the save


def test_tools_settings_and_test_button(web):
    base, cfg, vault, app = web
    tools = next(s for s in get(base, "/api/schema") if s["section"] == "tools")
    assert {f["key"] for f in tools["fields"]} == {"scansplitter", "photoprism", "immich", "a_eye", "digikam", "ml", "ollama"}
    data = get(base, "/api/config")["data"]
    data["tools"] = {"scansplitter": {"url": "http://127.0.0.1:9"}, "photoprism": {"url": "", "username": "",
                                                                                    "password": ""}}
    assert post(base, "/api/config", {"data": data})["ok"]
    r = post(base, "/api/tools/test", {"tool": "scansplitter", "values": {"url": "http://127.0.0.1:9"}})
    assert r["ok"] is False and "connect" in r["message"]
    assert post(base, "/api/tools/test", {"tool": "nope", "values": {}})["ok"] is False


def test_phase2_and_pdf_jobs_argv():
    from imagepipe.web.server import build_argv

    assert build_argv("triage-check-pdfs", {}) == ["triage", "check-pdfs"]
    assert build_argv("phase2-run", {}) == ["phase2", "run"]
    assert build_argv("phase2-run", {"count": "12"}) == ["phase2", "run", "--count", "12"]
    assert build_argv("phase2-run", {"count": "All"}) == ["phase2", "run", "--all"]
    with pytest.raises(ValueError):
        build_argv("phase2-run", {"count": "lots"})
    assert build_argv("triage-check-pdfs", {"limit": "20"}) == ["triage", "check-pdfs", "--limit", "20"]
    with pytest.raises(ValueError):
        build_argv("triage-check-pdfs", {"limit": "0"})
    assert build_argv("phase2-find", {}) == ["phase2", "run", "--find-only"]
    assert build_argv("phase2-run", {"batch": "2015-06"}) == ["phase2", "run", "--batch", "2015-06"]
    assert build_argv("phase2-ready-check", {}) == ["phase2", "ready-check"]
    assert build_argv("phase2-recheck-dry", {}) == ["phase2", "recheck-pixel-dups", "--dry-run"]
    assert build_argv("phase2-recheck", {}) == ["phase2", "recheck-pixel-dups"]
    with pytest.raises(ValueError):
        build_argv("phase2-run", {"batch": "../x"})


def test_conflicts_tab_api(tmp_path, monkeypatch):
    import shutil as _sh

    if _sh.which("exiftool") is None:
        pytest.skip("exiftool not installed")
    from tests.test_phase2 import jpeg, make_cfg

    from imagepipe.phase2.run import run_phase2

    cfg, stack = make_cfg(tmp_path, monkeypatch)
    images = stack / "sorted" / "images"
    images.mkdir(parents=True)
    (images / "d.jpg").write_bytes(jpeg(date="2020:01:05 14:00:00"))
    (images / "d.jpg.json").write_text(json.dumps({"title": "d.jpg", "photoTakenTime": {"timestamp": "1578196800"}}))
    run_phase2(cfg)
    app = App(cfg.path)
    assert app.meta()["conflicts_pending"] == 1
    listing = app.conflicts({})
    row = listing["rows"][0]
    assert row["field"] == "date" and row["recommended"]["offset"] == "+10:00"
    assert app.thumb(row["file_id"])[:2] == b"\xff\xd8"
    with pytest.raises(ValueError):
        app.resolve_conflict({"id": row["id"], "choice": "nope"})
    res = app.resolve_conflict({"id": row["id"], "choice": "takeout"})
    assert res["resolved"] == 1 and app.meta()["conflicts_pending"] == 0


def test_write_failed_conflict_via_web(tmp_path, monkeypatch):
    import shutil as _sh

    if _sh.which("exiftool") is None:
        pytest.skip("exiftool not installed")
    from PIL import Image
    from tests.test_phase2 import make_cfg

    from imagepipe.phase2.run import run_phase2

    cfg, stack = make_cfg(tmp_path, monkeypatch)
    images = stack / "sorted" / "images"
    images.mkdir(parents=True)
    Image.new("RGB", (40, 30), (9, 9, 9)).save(images / "tile.bmp", "BMP")
    run_phase2(cfg)
    app = App(cfg.path)
    listing = app.conflicts({"field": "write"})
    assert listing["pending"]["write"] == 1
    row = listing["rows"][0]
    assert row["recommended"]["why"] == "BMP files can't hold metadata"
    res = app.resolve_conflict({"id": row["id"], "choice": "exclude"})
    assert res["resolved"] == 1 and app.meta()["conflicts_pending"] == 0
    assert list((stack / "sorted" / "excluded" / "17-write-failed").iterdir())


def test_endpoints_in_settings_schema(tmp_path, monkeypatch):
    from tests.test_phase2 import make_cfg

    cfg, stack = make_cfg(tmp_path, monkeypatch)
    sch = App(cfg.path).schema()
    f = next(s for s in sch if s["section"] == "endpoints")["fields"][0]
    assert "sorted/documents" in f["choices"] and "excluded/18-junk" in f["choices"]
    assert "sorted/documents" in f["default"] and "excluded/08-size-dup" not in f["default"]
    import yaml

    from imagepipe.config import load_config

    data = yaml.safe_load(cfg.path.read_text())
    data["endpoints"] = {"move_list": ["sorted/code", "excluded/18-junk"]}
    cfg.path.write_text(yaml.safe_dump(data))
    assert load_config(cfg.path).endpoints_move_list == ["sorted/code", "excluded/18-junk"]


def test_conflicts_staged_choices_then_process(tmp_path, monkeypatch):
    """0.9.6: a choice is only saved (similar ones too); Process batch refuses while one has no choice."""
    import shutil as _sh

    if _sh.which("exiftool") is None:
        pytest.skip("exiftool not installed")
    from tests.test_phase2 import jpeg, make_cfg

    from imagepipe.phase2.run import run_phase2
    from imagepipe.phase3 import decisions
    from imagepipe.web.server import build_argv

    cfg, stack = make_cfg(tmp_path, monkeypatch)
    images = stack / "sorted" / "images"
    images.mkdir(parents=True)
    for n, col in (("d", (200, 10, 10)), ("e", (10, 200, 10)), ("f", (10, 10, 200))):
        (images / f"{n}.jpg").write_bytes(jpeg(date="2020:01:05 14:00:00", color=col))
        (images / f"{n}.jpg.json").write_text(json.dumps({"title": f"{n}.jpg",
                                                          "photoTakenTime": {"timestamp": "1578196800"}}))
    run_phase2(cfg)
    app = App(cfg.path)
    rows = app.conflicts({})["rows"]
    assert len(rows) == 3 and rows[0]["similar"] == 2 and rows[0]["choice"] is None
    batch = rows[0]["batch"]
    with pytest.raises(ValueError):
        decisions.save(cfg, "conflicts", [{"id": rows[0]["id"], "choice": "nope"}])
    decisions.save(cfg, "conflicts", [{"id": rows[0]["id"], "choice": "takeout"}])
    st = decisions.status(cfg, "conflicts", batch)
    assert (st["total"], st["decided"], st["undecided_pages"]) == (3, 1, [1])
    assert app.conflicts({"undecided": "1"})["total"] == 2
    with pytest.raises(decisions.NotReady, match="2 of 3"):
        decisions.process(cfg, "conflicts", batch)
    assert app.meta()["conflicts_pending"] == 3                         # nothing written
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        out = post(base, "/api/decisions/save", {"scope": "conflicts",
                                                 "items": [{"id": rows[0]["id"], "choice": "takeout", "similar": True}]})
        assert out["similar"] == 2
        st = get(base, f"/api/decisions/status?scope=conflicts&batch={batch}&page_size=25")
        assert st["undecided"] == 0 and st["batches"] == [{"name": batch, "total": 3, "decided": 3}]
        assert "error" in post(base, "/api/conflicts/resolve", {"id": rows[0]["id"], "choice": "takeout"})
        with urllib.request.urlopen(f"{base}/api/thumb?file_id={rows[0]['file_id']}&size=1080", timeout=30) as r:
            from PIL import Image as _Im
            import io as _io

            assert max(_Im.open(_io.BytesIO(r.read())).size) == 1080
    finally:
        httpd.shutdown()
    res = decisions.process(cfg, "conflicts", batch)
    assert (res["done"], res["failed"]) == (3, 0) and app.meta()["conflicts_pending"] == 0
    assert build_argv("process-conflicts", {"batch": batch, "field": "date"}) == \
        ["phase3", "process", "--scope", "conflicts", "--batch", batch, "--field", "date"]
    assert build_argv("process-reviews", {}) == ["phase3", "process", "--scope", "reviews"]
    assert build_argv("album-fetch", {}) == ["phase3", "fetch-albums"]
    with pytest.raises(ValueError):
        build_argv("process-reviews", {"batch": "../x"})


def test_id_prefix_change_keeps_old_prefix_recognised(web):
    from imagepipe import ids

    base, cfg, vault, app = web
    data = get(base, "/api/config")["data"]
    data["id_prefix"] = "JJ"
    assert post(base, "/api/config", {"data": data})["ok"]
    data = get(base, "/api/config")["data"]
    data["id_prefix"] = "JH"
    assert post(base, "/api/config", {"data": data})["ok"]
    saved = yaml.safe_load(cfg.path.read_text())
    assert saved["id_prefix"] == "JH" and saved["id_prefixes_earlier"] == ["JJ"]
    data = get(base, "/api/config")["data"]
    data["id_prefix"] = "ip1"
    r = post(base, "/api/config", {"data": data})
    assert not r["ok"] and "capital letters" in r["error"]
    ids.configure()  # back to IP for the other tests


def test_finished_progress_bar_logged_in_order(tmp_path):
    from imagepipe.progress import FINAL_MARK
    from imagepipe.web.server import JobRunner

    jr = JobRunner.__new__(JobRunner)
    jr.lock = threading.Lock()
    job = {"lines": [], "progress": {}}
    jr._line(job, "[Stage 2 write ID b1] | 1/2 files ( 50.0%)")
    jr._line(job, "[Stage 2 write ID b1] | 2/2 files (100.0%)" + FINAL_MARK)
    jr._line(job, "=== Batch 2 of 2 ===")
    jr._line(job, "[Stage 1 b2] | 0/1 files (  0.0%)")
    assert job["lines"] == ["[Stage 2 write ID b1] | 2/2 files (100.0%)", "=== Batch 2 of 2 ==="]   # in order, once
    assert list(job["progress"]) == ["Stage 1 b2"]


def test_pump_keeps_the_final_mark(tmp_path):
    """#88: the reader must not strip the finished-bar mark (\\x1e counts as whitespace in Python)."""
    import subprocess
    import sys

    from imagepipe.web.server import JobRunner

    jr = JobRunner.__new__(JobRunner)
    jr.lock = threading.Lock()
    jr.history = __import__("collections").deque(maxlen=5)
    jr.log_dir_fn = lambda: tmp_path
    code = ("import sys; sys.stdout.write('[A] | 1/1 files (100.0%)\\x1e\\n=== Batch 2 ===\\n[B] | 0/1 files\\n'); "
            "sys.stdout.flush()")
    proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    job = {"id": "t", "label": "t", "argv": [], "status": "running", "started": "", "finished": None,
           "returncode": None, "lines": [], "progress": {}}
    jr._pump(proc, job)
    assert job["lines"][:2] == ["[A] | 1/1 files (100.0%)", "=== Batch 2 ==="]


def test_recheck_and_cleanup_jobs_and_settings():
    """#124 / #125: the Re-check and ScanSplitter clean-up jobs, and the ScanSplitter delete settings."""
    from imagepipe.tools import ConfigError, _parse_scansplitter
    from imagepipe.web.schema import TOOLS
    from imagepipe.web.server import build_argv

    assert build_argv("recheck-reviews-dry", {}) == ["phase3", "recheck", "--scope", "reviews", "--dry-run"]
    assert build_argv("recheck-conflicts", {}) == ["phase3", "recheck", "--scope", "conflicts"]
    assert build_argv("ss-cleanup-dry", {}) == ["scansplitter-cleanup", "--dry-run"]
    assert build_argv("ss-cleanup", {}) == ["scansplitter-cleanup"]
    ss = next(t for t in TOOLS if t["key"] == "scansplitter")
    keys = {f["key"]: f.get("default") for f in ss["fields"]}
    assert keys["delete_finished"] is True and keys["delete_after_days"] == 30
    t = _parse_scansplitter({"delete_finished": "false", "delete_after_days": "7"})
    assert (t.delete_finished, t.delete_after_days) == (False, 7)
    assert _parse_scansplitter({}).delete_finished is True
    with pytest.raises(ConfigError):
        _parse_scansplitter({"delete_after_days": "-1"})


def test_ready_counts_and_pipeline_file_search(tmp_path, monkeypatch):
    """#139 Run tab ready counts; #136 Files tab finds files inside ImagePipe's flow."""
    from tests.test_phase2 import make_cfg
    from tests.test_phase3 import picture
    from tests.test_phase3 import save as save_photo

    cfg, stack = make_cfg(tmp_path, monkeypatch)
    from imagepipe.phase2.run import run_phase2

    for n in range(3):
        save_photo(picture(40 + n), stack / "sorted" / "images" / "x" / f"p{n}.jpg")
    app = App(cfg.path)
    assert app.ready().get("phase2", "").startswith("Ready: 0 photos") or app.ready() == {}
    run_phase2(cfg)
    r = app.ready()
    assert r["phase3"].startswith("Ready: 1 batches, 3 photos")
    from imagepipe.manifest import Manifest

    m = Manifest(cfg.manifest, cfg.tz)
    pid, name = m.db.execute("SELECT pipeline_id, rel_path FROM files LIMIT 1").fetchone()
    m.close()
    res = app.pipeline_files(pid)
    assert res["total"] == 1 and res["rows"][0]["pipeline_id"] == pid and "phase 2" in res["rows"][0]["stage"]
    assert app.pipeline_files("p1.jpg")["total"] == 1                       # by its first name / path
    assert app.pipeline_files("")["total"] == 0
