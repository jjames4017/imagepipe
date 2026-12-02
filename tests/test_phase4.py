"""Phase 4 (#130): stage 7 dates, stage 8 location, the GeoCLIP pieces."""

import json
from datetime import datetime
from pathlib import Path

import pytest

from imagepipe.manifest import Manifest
from imagepipe.phase2 import conflicts as cf
from imagepipe.phase4 import dates as dt
from imagepipe.phase4 import locate as lc
from tests.test_phase3 import exif_set, needs_exiftool, picture, run_phase2, save, setup

NOW = datetime(2026, 12, 2, 6, 0, 0)


def info(**kw):
    base = {"hand": False, "exif": None, "create": None, "takeout": None, "xmp": None, "name": "", "folders": [],
            "albums": [], "captions": [], "scan": False, "digital": True}
    base.update(kw)
    return base


def test_dates_in_the_agreed_order():
    d = dt.decide(info(exif="2015:06:14 10:00:00", takeout="2015:06:14 00:00:00"), NOW)
    assert (d["date"], d["source"], d["guess"]) == ("2015:06:14 10:00:00", "exif", False)
    d = dt.decide(info(takeout="2014:01:02 03:04:05", xmp="2013:01:01 10:00:00"), NOW)
    assert d["source"] == "takeout"
    d = dt.decide(info(xmp="2013:05:01 10:00:00", name="IMG_20120304_101112.jpg"), NOW)
    assert d["source"] == "xmp"                                           # XMP sidecar above the file name
    d = dt.decide(info(name="IMG_20120304_101112.jpg"), NOW)
    assert (d["date"], d["source"]) == ("2012:03:04 10:11:12", "filename")
    d = dt.decide(info(folders=["Holidays", "2009", "Bali"]), NOW)
    assert (d["date"], d["source"], d["guess"]) == ("2009:01:01 00:00:00", "folder", True)
    d = dt.decide(info(), NOW)
    assert d["date"] is None                                               # never the modified time


def test_clearly_wrong_dates_are_removed():
    d = dt.decide(info(exif="2031:01:01 10:00:00", name="IMG_20190101_101010.jpg"), NOW)
    assert (d["date"], d["source"]) == ("2019:01:01 10:10:10", "filename") and "future" in d["notes"][0]
    d = dt.decide(info(exif="1985:06:01 10:00:00"), NOW)                   # digital camera before 1990
    assert d["date"] is None and d["remove_exif"]
    d = dt.decide(info(exif="2006:01:01 12:00:22"), NOW)                   # unset camera clock
    assert d["date"] is None and d["remove_exif"]
    d = dt.decide(info(exif="2015:06:14 10:00:00", create="2040:01:01 00:00:00"), NOW)
    assert d["remove_create"] and d["date"] == "2015:06:14 10:00:00"      # future create date: gone, nothing new
    d = dt.decide(info(exif="2015:06:14 10:00:00", name="IMG_20150620_101010.jpg"), NOW)
    assert d["conflict"] and d["date"] == "2015:06:14 10:00:00"            # > 1 day apart: Conflicts tab


def test_scans_ignore_the_scan_date():
    d = dt.decide(info(exif="2021:03:05 10:00:00", name="Scan_20210305.jpg", scan=True,
                       captions=["Album 3 1987"]), NOW)
    assert (d["date"], d["source"], d["guess"]) == ("1987:01:01 00:00:00", "caption", True) and d["remove_exif"]
    d = dt.decide(info(exif="2021:03:05 10:00:00", scan=True), NOW)
    assert d["date"] is None and d["remove_exif"]                         # undated rather than the scan date
    d = dt.decide(info(exif="1983:01:01 00:00:00", scan=True), NOW)       # #138: set on purpose - kept, a guess
    assert (d["date"], d["source"], d["guess"], d["remove_exif"]) == ("1983:01:01 00:00:00", "scan-year", True, False)
    d = dt.decide(info(exif="1983:01:01 00:00:00", scan=True, folders=["1979 Rotorua"]), NOW)
    assert (d["date"], d["source"]) == ("1979:01:01 00:00:00", "folder")   # a folder year wins over it
    d = dt.decide(info(exif="1975:03:05 10:00:00", digital=True, hand=True), NOW)
    assert d["source"] == "hand"


def test_location_from_neighbours():
    before = (-27.4700, 153.0200, "2015:06:14 09:00:00", 1)
    after = (-27.4800, 153.0300, "2015:06:14 11:00:00", 2)
    res = lc.from_neighbours("2015:06:14 10:00:00", before, after, 5)
    assert res["auto"] == pytest.approx((-27.475, 153.025))
    far = (-28.0, 153.4, "2015:06:14 11:00:00", 3)
    res = lc.from_neighbours("2015:06:14 10:00:00", before, far, 5)
    assert "review" in res and len(res["review"]) == 2 and res["rec"]["key"] in ("before", "after")
    res = lc.from_neighbours("2015:06:14 10:00:00", None, after, 5)
    assert res["review"][0]["key"] == "after" and res["review"][0]["keywords"] == ["location/estimated"]
    c = lc.place_candidate("geoclip", "GeoCLIP", "Rotorua NZ", 71.6)
    assert c["keywords"] == ["Places/Rotorua NZ", "location/possible", "location/confidence-72"]


@needs_exiftool
def test_phase4_run(tmp_path, monkeypatch):
    from imagepipe.phase3.run import p3_schema
    from imagepipe.phase4.config import Phase4Config
    from imagepipe.phase4.run import run_phase4

    cfg, stack, fake = setup(tmp_path, monkeypatch)
    cfg.phase4 = Phase4Config()
    try:
        img = stack / "sorted" / "images" / "Trip 2009"
        save(picture(1), img / "a.jpg", date="2015:06:14 09:00:00")
        save(picture(2), img / "b.jpg", date="2015:06:14 10:00:00")      # between a and c: GPS from them
        save(picture(3), img / "c.jpg", date="2015:06:14 11:00:00")
        save(picture(4), img / "d.jpg", date="2015:06:14 20:00:00")      # nothing near: a place guess
        save(picture(5), img / "IMG_20150614_121314.jpg", date="2031:01:01 10:00:00")   # future: the name's date
        exif_set(img / "a.jpg", "-GPSLatitude=27.47", "-GPSLatitudeRef=S", "-GPSLongitude=153.02",
                 "-GPSLongitudeRef=E")
        exif_set(img / "c.jpg", "-GPSLatitude=27.48", "-GPSLatitudeRef=S", "-GPSLongitude=153.03",
                 "-GPSLongitudeRef=E")
        exif_set(img / "b.jpg", "-EXIF:CreateDate=2040:01:01 00:00:00")
        run_phase2(cfg)
        run_phase2(cfg)                                                     # 2015-06, then 2031-01
        m = Manifest(cfg.manifest, cfg.tz)
        p3_schema(m.db)
        batches = [r[0] for r in m.db.execute("SELECT DISTINCT batch FROM files WHERE status='processed'")]
        for b in batches:
            m.db.execute("INSERT INTO p3_batches (name, status) VALUES (?, 'done')", (b,))
        import numpy as np                       # look-alike fingerprints: d looks like a and c (#137)
        vec = np.ones(8, dtype=np.float16).tobytes()
        for r in m.db.execute("SELECT id, rel_path FROM files").fetchall():
            if r[1].endswith(("a.jpg", "c.jpg", "d.jpg")):
                m.db.execute("INSERT INTO p3_files (file_id, emb) VALUES (?, ?)", (r[0], vec))
        m.db.commit()
        m.close()
        dry = run_phase4(cfg, dry_run=True, count=None)
        assert dry["stats"].get("would-gps-from-neighbours") == 1 and dry["stats"].get("would-place-to-review") >= 1
        res = run_phase4(cfg, count=None)
        assert res["stats"].get("gps-from-neighbours") == 1 and res["stats"].get("create-dates-removed") == 1
        m = Manifest(cfg.manifest, cfg.tz)
        rows = {Path(r["rel_path"]).name: r for r in m.db.execute("SELECT * FROM files")}
        places = m.db.execute("SELECT c.* FROM conflicts c JOIN files f ON f.id=c.file_id WHERE c.field='place' AND "
                              "f.rel_path LIKE '%d.jpg'").fetchall()
        gps_cards = m.db.execute("SELECT COUNT(*) FROM conflicts WHERE field='gps'").fetchone()[0]
        m.close()
        assert rows["b.jpg"]["gps_lat"] == pytest.approx(-27.475, abs=1e-3)
        assert gps_cards == 1                    # the re-dated photo: only a photo before it within 2 h -> review
        e = rows["IMG_20150614_121314.jpg"]
        assert e["date_taken"] == "2015:06:14 12:13:14" and e["date_source"] == "filename"
        from imagepipe.phase2.meta import Tools, read_meta

        tools = Tools()
        try:
            mb = read_meta(tools.r, rows["b.jpg"]["current_path"])
            assert mb["create_date"] is None and "location/estimated" in mb["keywords"]
            cands = {c["key"]: c for c in json.loads(places[0]["candidates"])}
            assert set(cands) == {"own", "geoclip", "none"}                  # they disagree: both shown
            assert "Rotorua" in cands["geoclip"]["place"] and cands["own"]["lat"] == pytest.approx(-27.475, abs=0.01)
            assert fake.calls["gallery"] > 2                                 # GeoCLIP limited to your places
            m = Manifest(cfg.manifest, cfg.tz)
            assert cf.resolve(m, tools, places[0]["id"], "geoclip")["resolved"] == 1
            ex = m.db.execute("SELECT accepted, place FROM p4_place_examples").fetchall()
            m.close()
            assert [tuple(e) for e in ex] == [(1, cands["geoclip"]["place"])]   # it learns from your choice
            md = read_meta(tools.r, rows["d.jpg"]["current_path"])
            assert md["gps"] is None and any(k.startswith("Places/Rotorua") for k in md["keywords"])
            assert "location/possible" in md["keywords"]
        finally:
            tools.close()
        assert run_phase4(cfg, count=None)["batches"] == []                  # done once
    finally:
        fake.close()


def test_phase4_settings_and_jobs():
    from imagepipe.config import ConfigError
    from imagepipe.phase4.config import parse_phase4
    from imagepipe.web.server import build_argv

    c = parse_phase4({"neighbour_hours": "3", "geoclip_scans": "true"})
    assert (c.neighbour_hours, c.neighbour_km, c.geoclip_scans, c.guess_confidence) == (3.0, 5.0, True, 60.0)
    with pytest.raises(ConfigError):
        parse_phase4({"guess_confidence": 120})
    with pytest.raises(ConfigError):
        parse_phase4({"nope": 1})
    assert build_argv("phase4-dry", {"count": "all"}) == ["phase4", "run", "--dry-run", "--all"]
    assert build_argv("phase4-run", {"batch": "2015-06"}) == ["phase4", "run", "--batch", "2015-06"]
    assert build_argv("phase4-geotest", {}) == ["phase4", "geotest"]


def test_known_place_for_the_geoclip_test():
    """#137: only real place sources; NZ/AU towns first; ordinary words never count."""
    from imagepipe.phase4.run import known_place

    gaz = {"rotorua": [(-38.137, 176.251, "NZ")], "wellington": [(-41.28, 174.77, "NZ"), (-32.55, 148.94, "AU")],
           "ball": [(31.41, -92.41, "US")], "research": [(-37.7, 145.18, "AU")], "paris": [(48.85, 2.35, "FR")]}
    assert known_place([("Holiday Rotorua 1978", "folder")], gaz)[3] == "rotorua"
    assert known_place([("Wellington zoo", "album")], gaz) is None           # NZ and AU: not sure
    assert known_place([("Christmas ball", "folder")], gaz) is None          # ordinary words
    assert known_place([("Research papers", "folder")], gaz) is None
    assert known_place([("Paris", "folder")], gaz) is None                   # outside NZ/AU: not from a folder
    assert known_place([("Paris", "places")], gaz)[3] == "paris"             # ... but yes from a Places/ keyword


def test_own_photos_learn_from_choices(tmp_path):
    """#137: look-alikes with a place suggest it; a rejected place isn't suggested again for a look-alike scene."""
    import sqlite3

    import numpy as np

    from imagepipe.phase4.places import OwnPhotos, ensure

    db = sqlite3.connect(tmp_path / "m.db")
    db.executescript("CREATE TABLE files (id INTEGER PRIMARY KEY, gps_lat REAL, gps_lon REAL, date_taken TEXT, "
                     "camera_model TEXT, status TEXT); CREATE TABLE p3_files (file_id INTEGER PRIMARY KEY, emb BLOB);")
    ensure(db)
    v = lambda *x: np.array(x, dtype=np.float16).tobytes()  # noqa: E731
    places = [(-38.68, 176.07), (-38.69, 176.08), (-38.70, 176.06), (-27.47, 153.02)]   # Taupo x3, Brisbane
    embs = [v(1, 0, 0), v(0.95, 0.05, 0), v(0.9, 0.1, 0), v(0, 1, 0)]
    for i, ((la, lo), e) in enumerate(zip(places, embs), 1):
        db.execute("INSERT INTO files VALUES (?, ?, ?, '2015:01:01 10:00:00', 'Cam', 'processed')", (i, la, lo))
        db.execute("INSERT INTO p3_files VALUES (?, ?)", (i, e))
    own = OwnPhotos(db)
    g = own.guess(v(1, 0.02, 0))
    assert g["n"] == 3 and abs(g["lat"] + 38.69) < 0.02 and g["confidence"] >= 60
    assert len(own.points()) == 4
    db.execute("INSERT INTO files VALUES (9, NULL, NULL, NULL, 'Cam', 'processed')")
    db.execute("INSERT INTO p3_files VALUES (9, ?)", (v(1, 0.01, 0),))
    db.execute("INSERT INTO p4_place_examples (file_id, lat, lon, place, accepted) VALUES (9, -38.69, 176.07, "
               "'Taupo NZ', 0)")                                            # you said: not Taupo, for this scene
    assert OwnPhotos(db).guess(v(1, 0.02, 0)) is None
    assert OwnPhotos(db).guess(v(0, 1, 0))["lat"] == pytest.approx(-27.47)  # other scenes still guessed
