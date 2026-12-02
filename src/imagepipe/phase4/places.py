"""Place guesses taught by your own photos (#137).

* Your own photos (the main guesser): phase 3 stored an image fingerprint (SigLIP) for every photo. For a photo
  without GPS, the most similar-looking photos in the library that DO have GPS (camera GPS, or a place you accepted)
  are found; when several of the closest matches lie in one place, that place is suggested. It can only suggest places
  you've been.
* It learns as you go: a place card you accept becomes a known example (that photo's fingerprint + the place); a
  place you reject is remembered as wrong for look-alike scenes and isn't suggested for them again.
* GeoCLIP limited to your places (second opinion): GeoCLIP may only answer with the places of your own GPS photos
  plus NZ/AU towns - it still judges from the picture.

Confidence for your own photos = how many of the 10 closest look-alikes agree on the place (within 25 km), lowered
when even the closest one isn't very alike.
"""

from __future__ import annotations

import csv
import os

from imagepipe.phase2.conflicts import km

EXAMPLES_SCHEMA = """
CREATE TABLE IF NOT EXISTS p4_place_examples (   -- places you accepted or rejected on place cards (#137)
    id        INTEGER PRIMARY KEY,
    file_id   INTEGER NOT NULL,
    lat       REAL,
    lon       REAL,
    place     TEXT,
    accepted  INTEGER NOT NULL,   -- 1 accepted, 0 rejected
    created_at TEXT
);
"""
TOP = 10            # look-alikes considered
AGREE_KM = 25.0     # look-alikes this close count as the same place
ALIKE = 0.75        # cosine similarity from which the closest look-alike counts as 'very alike'
REJECT_ALIKE = 0.9  # a rejected place is never suggested again for a scene this alike, within AGREE_KM
SKIP_DATES = ("guess", "folder", "album", "caption", "scan-year")


def ensure(db) -> None:
    db.executescript(EXAMPLES_SCHEMA)


def record_choice(m, file_id: int, chosen: dict, candidates: list[dict]) -> None:
    """Called when a place card is decided: accepted places become examples, rejected ones are remembered."""
    ensure(m.db)
    if chosen.get("none"):
        for c in candidates:
            if c.get("lat") is not None:
                m.db.execute("INSERT INTO p4_place_examples (file_id, lat, lon, place, accepted, created_at) VALUES "
                             "(?, ?, ?, ?, 0, ?)", (file_id, c["lat"], c["lon"], c.get("place"), m.now()))
    elif chosen.get("lat") is not None:
        m.db.execute("INSERT INTO p4_place_examples (file_id, lat, lon, place, accepted, created_at) VALUES "
                     "(?, ?, ?, ?, 1, ?)", (file_id, chosen["lat"], chosen["lon"], chosen.get("place"), m.now()))


class OwnPhotos:
    """The look-alike index: fingerprints of photos with a known place."""

    def __init__(self, db):
        import numpy as np

        self.np = np
        ensure(db)
        rows = db.execute(
            "SELECT f.id, f.gps_lat, f.gps_lon, f.date_taken, f.camera_model, p.emb FROM files f JOIN p3_files p ON "
            "p.file_id=f.id WHERE f.gps_lat IS NOT NULL AND f.status != 'excluded' AND p.emb IS NOT NULL").fetchall()
        ex = db.execute("SELECT e.file_id, e.lat, e.lon, e.accepted, p.emb, f.date_taken, f.camera_model FROM "
                        "p4_place_examples e JOIN p3_files p ON p.file_id=e.file_id LEFT JOIN files f ON f.id=e.file_id "
                        "WHERE p.emb IS NOT NULL").fetchall()
        good = [(r[0], r[1], r[2], r[3], r[4], r[5]) for r in rows] + \
            [(r[0], r[1], r[2], r[5], r[6], r[4]) for r in ex if r[3] == 1]
        bad = [(r[1], r[2], r[4]) for r in ex if r[3] == 0]
        self.ids = np.array([g[0] for g in good], dtype=np.int64)
        self.ll = np.array([[g[1], g[2]] for g in good], dtype=np.float64).reshape(-1, 2)
        self.dates = [g[3] or "" for g in good]
        self.cams = [g[4] or "" for g in good]
        self.M = self._mat([g[5] for g in good])
        self.bad_ll = [(b[0], b[1]) for b in bad]
        self.B = self._mat([b[2] for b in bad])

    def _mat(self, blobs):
        np = self.np
        if not blobs:
            return np.zeros((0, 1), dtype=np.float32)
        M = np.frombuffer(b"".join(blobs), dtype=np.float16).reshape(len(blobs), -1).astype(np.float32)
        n = np.linalg.norm(M, axis=1, keepdims=True)
        n[n == 0] = 1
        return M / n

    def __len__(self) -> int:
        return len(self.ids)

    def points(self, step: float = 0.01) -> list[list[float]]:
        """Distinct places (rounded to ~1 km) of the photos in the index - for GeoCLIP's limited gallery."""
        seen = {(round(a / step) * step, round(b / step) * step) for a, b in self.ll.tolist()}
        return [[round(a, 4), round(b, 4)] for a, b in sorted(seen)]

    def guess(self, emb_blob: bytes, exclude_ids: set | None = None, skip=None) -> dict | None:
        """{lat, lon, confidence, alike, n} - or None. skip(i) -> True leaves index row i out (e.g. the same day)."""
        np = self.np
        if not len(self) or not emb_blob:
            return None
        e = np.frombuffer(emb_blob, dtype=np.float16).astype(np.float32)
        if e.shape[0] != self.M.shape[1]:
            return None
        e /= (np.linalg.norm(e) or 1.0)
        sims = self.M @ e
        order = np.argsort(-sims)
        top = []
        for i in order:
            if exclude_ids and int(self.ids[i]) in exclude_ids:
                continue
            if skip and skip(int(i)):
                continue
            top.append(int(i))
            if len(top) >= TOP:
                break
        if not top:
            return None
        best_cluster, best_score = None, -1.0
        for i in top:
            members = [j for j in top if km(self.ll[i], self.ll[j]) <= AGREE_KM]
            score = float(sum(sims[j] for j in members))
            if score > best_score:
                best_cluster, best_score = members, score
        lat = float(np.median([self.ll[j][0] for j in best_cluster]))
        lon = float(np.median([self.ll[j][1] for j in best_cluster]))
        alike = float(sims[top[0]])
        conf = 100.0 * len(best_cluster) / len(top) * min(1.0, max(0.0, alike) / ALIKE)
        if len(self.bad_ll):
            bs = self.B @ e
            for k in np.nonzero(bs >= REJECT_ALIKE)[0]:
                if km(self.bad_ll[int(k)], (lat, lon)) <= AGREE_KM:
                    return None  # you said this place is wrong for a scene like this
        return {"lat": lat, "lon": lon, "confidence": round(conf, 1), "alike": round(alike, 3),
                "n": len(best_cluster)}


def towns(countries=("NZ", "AU")) -> list[list[float]]:
    """GeoNames towns in these countries (from reverse_geocoder's offline data)."""
    import reverse_geocoder

    out = []
    with open(os.path.join(os.path.dirname(reverse_geocoder.__file__), "rg_cities1000.csv"), encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            if r.get("cc") in countries:
                out.append([round(float(r["lat"]), 4), round(float(r["lon"]), 4)])
    return out
