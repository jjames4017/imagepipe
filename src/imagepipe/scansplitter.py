"""A small client for ScanSplitter's Projects API (0.8+), used by the triage PDF check.

Only these calls are used: create a project, upload a PDF or an image into it (one scan per
page, photo detection runs on each), read the project, read a scan's page image, set a scan's
photo boxes, approve a scan, export one scan (a background job whose zip is downloaded), delete
a scan or a project. ScanSplitter's own Deliver is never used.
"""

from __future__ import annotations

import io
import json
import re
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from pathlib import Path

TIMEOUT = 120
MAX_UPLOAD_BYTES = 200 * 1024 * 1024  # ScanSplitter's limits per file
MAX_PDF_PAGES = 200


class ScanSplitterError(Exception):
    pass


class ScanSplitterDown(ScanSplitterError):
    """ScanSplitter can't be reached at all: the run stops rather than failing every file."""


class ScanSplitter:
    def __init__(self, url: str, timeout: int = TIMEOUT):
        if not url:
            raise ScanSplitterError("No ScanSplitter address set (Settings > External tools > ScanSplitter)")
        self.url = url.rstrip("/")
        self.timeout = timeout

    # -- plumbing ----------------------------------------------------------------
    def _call(self, method: str, path: str, body: dict | None = None, data: bytes | None = None,
              headers: dict | None = None, raw: bool = False):
        hdrs = {"Accept": "application/json", **(headers or {})}
        if body is not None:
            data = json.dumps(body).encode()
            hdrs["Content-Type"] = "application/json"
        req = urllib.request.Request(self.url + path, data=data, method=method, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                payload = resp.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read(2000).decode("utf-8", "replace")
            raise ScanSplitterError(f"{method} {path}: HTTP {exc.code} {detail}") from exc
        except urllib.error.URLError as exc:
            raise ScanSplitterDown(f"can't reach ScanSplitter at {self.url}: {exc.reason}") from exc
        if raw:
            return payload
        return json.loads(payload) if payload else {}

    # -- API ---------------------------------------------------------------------
    def health(self) -> bool:
        try:
            return self._call("GET", "/api/health").get("status") == "ok"
        except ScanSplitterError:
            return False

    def create_project(self, name: str) -> str:
        return self._call("POST", "/api/projects", {"name": name})["id"]

    def project(self, pid: str) -> dict:
        return self._call("GET", f"/api/projects/{pid}")

    def update_settings(self, pid: str, settings: dict) -> dict:
        return self._call("PATCH", f"/api/projects/{pid}", {"settings": settings})

    def delete_project(self, pid: str) -> None:
        self._call("DELETE", f"/api/projects/{pid}")

    def add_pdf(self, pid: str, path: Path) -> list[dict]:
        """Upload one PDF; ScanSplitter makes one scan per page and starts detection."""
        return self.add_file(pid, path, "application/pdf")

    def add_image(self, pid: str, path: Path) -> list[dict]:
        """Upload one scanned image (an album page); ScanSplitter makes one scan and starts detection."""
        ext = Path(path).suffix.lower().lstrip(".")
        ctype = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "tif": "image/tiff",
                 "tiff": "image/tiff", "webp": "image/webp", "bmp": "image/bmp"}.get(ext, "application/octet-stream")
        return self.add_file(pid, path, ctype)

    def add_file(self, pid: str, path: Path, content_type: str) -> list[dict]:
        boundary = uuid.uuid4().hex
        name = Path(path).name.replace('"', "_")
        body = io.BytesIO()
        body.write(f"--{boundary}\r\nContent-Disposition: form-data; name=\"files\"; filename=\"{name}\"\r\n"
                   f"Content-Type: {content_type}\r\n\r\n".encode("utf-8", "replace"))
        body.write(Path(path).read_bytes())
        body.write(f"\r\n--{boundary}--\r\n".encode())
        res = self._call("POST", f"/api/projects/{pid}/scans?detect=true", data=body.getvalue(),
                         headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        return res.get("scans", [])

    def detect_pending(self, pid: str) -> None:
        self._call("POST", f"/api/projects/{pid}/detect-pending")

    def scan_image(self, pid: str, sid: str) -> bytes:
        """The scan's page image as ScanSplitter holds it (its boxes are in this image's pixels)."""
        return self._call("GET", f"/api/projects/{pid}/scans/{sid}/image", raw=True, headers={"Accept": "*/*"})

    def set_boxes(self, pid: str, sid: str, boxes: list[dict], revision=None) -> dict:
        """Replace a scan's photo boxes (#109). revision: the scan's revision as read, if it has one."""
        body: dict = {"boxes": boxes}
        if revision is not None:
            body["revision"] = revision
        return self._call("PATCH", f"/api/projects/{pid}/scans/{sid}", body)

    def approve(self, pid: str, sid: str) -> dict:
        return self._call("PATCH", f"/api/projects/{pid}/scans/{sid}", {"status": "approved"})

    def delete_scan(self, pid: str, sid: str) -> None:
        self._call("DELETE", f"/api/projects/{pid}/scans/{sid}")

    def export_scan(self, pid: str, sid: str, wait: float = 1800, tick=None) -> list[tuple[str, bytes]]:
        """Crop one scan's photos. Returns [(name, bytes)] for each photo in the export zip."""
        job = self._call("POST", f"/api/projects/{pid}/scans/{sid}/export", {})["job_id"]
        self.wait_job(job, wait, tick)
        data = self._call("GET", f"/api/jobs/{job}/download", raw=True, headers={"Accept": "*/*"})
        out = []
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            for info in zf.infolist():
                if info.is_dir() or info.filename.startswith("masters/") or "manifest" in info.filename:
                    continue
                out.append((Path(info.filename).name, zf.read(info)))
        return out

    def wait_job(self, job_id: str, wait: float = 1800, tick=None) -> dict:
        end = time.monotonic() + wait
        while True:
            job = self._call("GET", f"/api/jobs/{job_id}")
            if job.get("status") == "succeeded":
                return job
            if job.get("status") in ("failed", "cancelled"):
                raise ScanSplitterError(f"ScanSplitter job {job_id} {job['status']}: {job.get('error') or ''}")
            if time.monotonic() > end:
                raise ScanSplitterError(f"ScanSplitter job {job_id} didn't finish within {wait:.0f} s")
            if tick:
                tick(f"ScanSplitter: {job.get('stage') or job.get('status')} {job.get('progress') or 0}%")
            time.sleep(1)

    def wait_detection(self, pid: str, sids: list[str], wait: float = 3600, tick=None) -> dict[str, dict]:
        """Wait until every scan in sids has been through detection. Returns {sid: scan}."""
        end = time.monotonic() + wait
        nudged = 0.0
        while True:
            scans = {s["id"]: s for s in self.project(pid).get("scans", []) if s["id"] in sids}
            waiting = [s for s in scans.values()
                       if s.get("status") == "detecting" or (s.get("detected_count") is None and s.get("status") == "pending")]
            if not waiting:
                return scans
            if time.monotonic() > end:
                raise ScanSplitterError(f"photo detection didn't finish within {wait:.0f} s")
            # uploads only queue a few detections at once; ask for the rest
            if any(s.get("status") == "pending" for s in waiting) and time.monotonic() - nudged > 10:
                try:
                    self.detect_pending(pid)
                except ScanSplitterError:
                    pass
                nudged = time.monotonic()
            if tick:
                tick(f"ScanSplitter: detecting photos, {len(scans) - len(waiting)}/{len(scans)} pages done")
            time.sleep(1)


def box_area(box: dict) -> float:
    return max(0.0, float(box.get("width", 0))) * max(0.0, float(box.get("height", 0)))


A4_SHORT_MM = 210.0


def shrink(width: float, height: float, margin: float) -> tuple[float, float]:
    """A box made `margin` px smaller on every side - never below half its size (#127)."""
    return max(width - 2 * margin, width / 2), max(height - 2 * margin, height / 2)


def px_per_mm(scan: dict, dpi: float | None = None, src_width: float | None = None,
              page_width_mm: float | None = None) -> float:
    """Pixels per millimetre on a ScanSplitter scan (#127): from the page's real width (PDFs), else from the source
    file's DPI and width, else assuming the page's short side is A4 width (210 mm)."""
    w, h = float(scan.get("width") or 0), float(scan.get("height") or 0)
    if w and page_width_mm:
        return w / page_width_mm
    if w and dpi and src_width:
        return dpi / 25.4 * (w / src_width)
    return min(w, h) / A4_SHORT_MM if w and h else 0.0


def boxes_from(norm: list[list[float]], scan: dict, template: dict | None = None, margin: float = 0.0) -> list[dict]:
    """ScanSplitter boxes (in the scan's pixels) from 0-1000 boxes. ScanSplitter places a box by its CENTRE
    (x, y = centre_x, centre_y; #127). Each box is made `margin` px smaller on every side (Ollama boxes tend to take
    in the white border; never below half size). Keys a box ScanSplitter made has beyond the position (angle and the
    like) are copied from `template` with their neutral values. Ids 'ipc<n>' mark centre-placed boxes."""
    w, h = float(scan.get("width") or 0), float(scan.get("height") or 0)
    extra = {}
    for k, v in (template or {}).items():
        if k in ("id", "x", "y", "width", "height"):
            continue
        extra[k] = 0 if isinstance(v, (int, float)) and not isinstance(v, bool) else v
    out = []
    for n, (x1, y1, x2, y2) in enumerate(norm, 1):
        bw, bh = shrink((x2 - x1) / 1000 * w, (y2 - y1) / 1000 * h, margin)
        out.append({**extra, "id": f"ipc{n}", "x": round((x1 + x2) / 2000 * w, 2), "y": round((y1 + y2) / 2000 * h, 2),
                    "width": round(bw, 2), "height": round(bh, 2)})
    return out


OLD_IP_BOX = re.compile(r"^ip\d+$")


def fix_old_box(box: dict, margin: float = 0.0) -> dict | None:
    """A box ImagePipe 0.9.7-0.9.10 sent (id 'ip<n>', x/y meant as its top-left but read by ScanSplitter as its
    centre): moved by half its size so it sits on the photo, made `margin` px smaller on every side, and given an
    'ipc' id so it is never moved twice. Other boxes: None (left alone)."""
    if not OLD_IP_BOX.match(str(box.get("id", ""))):
        return None
    bw, bh = float(box.get("width") or 0), float(box.get("height") or 0)
    nw, nh = shrink(bw, bh, margin)
    return {**box, "id": "ipc" + str(box["id"])[2:], "x": round(float(box.get("x") or 0) + bw / 2, 2),
            "y": round(float(box.get("y") or 0) + bh / 2, 2), "width": round(nw, 2), "height": round(nh, 2)}


def box_rect(box: dict) -> tuple[float, float, float, float]:
    """(left, top, width, height) of a ScanSplitter box on the page - its x/y are the centre (#127). A box turned by
    about 90 degrees has its width and height swapped on the page."""
    w, h = float(box.get("width") or 0), float(box.get("height") or 0)
    ang = abs(float(box.get("angle") or box.get("rotation") or 0)) % 180
    if 45 < ang < 135:
        w, h = h, w
    return float(box.get("x") or 0) - w / 2, float(box.get("y") or 0) - h / 2, w, h


def coverage(scan: dict) -> float:
    """Share of the page (0-1) covered by the scan's photo boxes (overlaps not subtracted, capped at 1)."""
    page = float(scan.get("width") or 0) * float(scan.get("height") or 0)
    if page <= 0:
        return 0.0
    return min(1.0, sum(box_area(b) for b in scan.get("boxes") or []) / page)
