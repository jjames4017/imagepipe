"""File-name / library-folder templates and configurable ID prefixes."""

from __future__ import annotations

import pytest

from imagepipe import ids
from imagepipe.phase2 import names


def test_file_templates():
    pid = "IP01JDX4K9M2Q7R3T5V8"
    assert names.file_stem("{id}", pid, "2015:06:14 15:30:12") == pid
    assert names.file_stem("{id}_{date}_{time}", pid, "2015:06:14 15:30:12") == f"{pid}_2015-06-14_153012"
    # missing values drop out with their separator
    assert names.file_stem("{id}_{date}_{place}", pid, None, place=None) == pid
    assert names.file_stem("{id}_{place}_{date}", pid, "2015:06:14", place="Taupo NZ") == f"{pid}_Taupo-NZ_2015-06-14"
    assert names.file_stem("{id}-{original}", pid, original="Ray & Steph wedding (2)") == f"{pid}-Ray-and-Steph-wedding-2"
    assert names.file_stem("{id}_{camera}", pid, camera="Canon EOS 5D Mark II") == f"{pid}_Canon-EOS-5D-Mark-II"
    assert names.example_file("{id}_{date}") == "IP01JDX4K9M2Q7R3T5V8_2015-06-14.jpg"


@pytest.mark.parametrize("bad, why", [("{date}_{id}", "start with {id}"), ("{id}_{nope}", "Unknown token"),
                                      ("{id}/{date}", "can't contain"), ("{id}_{date", "Unmatched")])
def test_file_template_checks(bad, why):
    with pytest.raises(ValueError, match=why):
        names.check_file_template(bad)


def test_folders():
    assert names.folder("{year}/{year}-{month}", "2015:06:14 15:30:12") == "2015/2015-06"
    assert names.folder("{year}/{year}-{month}", None) == "undated"
    assert names.folder("{year}/{year}-{month}", "0000:00:00 00:00:00") == "undated"
    with pytest.raises(ValueError):
        names.check_folder_template("/{year}")
    with pytest.raises(ValueError):
        names.check_folder_template("{year}/{place}")


def test_id_prefix():
    try:
        ids.configure("JJ", ["AB"])
        new = ids.new_id()
        assert new.startswith("JJ") and ids.is_id(new) and len(new) == 18
        assert ids.is_id("IP01JDX4K9M2Q7R3T5V8"[:18]) and ids.is_id("AB" + "0" * 16)
        assert ids.id_from_name(f"{new}_x.jpg") == new and ids.id_from_name(f"{new}.jpg") == new
        assert not ids.is_id("ZZ" + "0" * 16)
        with pytest.raises(ValueError):
            ids.configure("ip")
    finally:
        ids.configure()
