"""Pen families (config.PENS): one family per pen model carries every setting,
its variants differ only in colour. A layer's pen_id names a variant, and
config.pen_by_id flattens it back into the one record the worker reads.

Exercises the pure normalizers, never config.update() — config.CONFIG_PATH is
the live config.json and nothing sandboxes it."""
import pytest

from app import config

SETTINGS = {
    "stroke_width_mm": 0.5, "origin_offset_x_mm": 0.2, "origin_offset_y_mm": -0.1,
    "speed_pendown": 25, "speed_penup": 75, "acceleration": 75,
    "acceleration_penup": 75, "cornering": 10, "pen_pos_up": 60,
    "pen_pos_down": 30, "pen_rate_lower": 50, "pen_rate_raise": 75,
    "pen_delay_down": 0, "pen_delay_up": 0,
}


def _family(raw, used=None):
    return config._normalize_pen_family(raw, set() if used is None else used)


def test_a_legacy_flat_pen_becomes_a_family_of_one_keeping_its_id_and_colour():
    fam = _family({**SETTINGS, "id": "old", "name": "Micron 05", "color": "#FF0000"})
    assert fam["name"] == "Micron 05" and "color" not in fam
    assert fam["id"] != "old"
    assert fam["variants"] == [{"id": "old", "name": "", "color": "#ff0000", "favorite": False}]


def test_a_null_variants_field_counts_as_legacy():
    # PATCH /settings model_dump()s every PenProfile field, so an old client's
    # flat pen arrives with variants: None rather than without the key.
    fam = _family({**SETTINGS, "id": "old", "name": "M", "color": "#00ff00", "variants": None})
    assert [v["id"] for v in fam["variants"]] == ["old"]
    assert fam["variants"][0]["color"] == "#00ff00"


def test_a_family_without_variants_gets_one_blank_colour():
    fam = _family({**SETTINGS, "name": "M", "variants": []})
    assert len(fam["variants"]) == 1
    assert fam["variants"][0]["color"] is None and fam["variants"][0]["name"] == ""


def test_variant_ids_win_a_collision_with_the_family_id():
    fam = _family({**SETTINGS, "id": "x", "name": "M", "variants": [{"id": "x"}]})
    assert fam["variants"][0]["id"] == "x"
    assert fam["id"] != "x"


def test_ids_are_unique_across_families_and_variants():
    used = set()
    a = _family({**SETTINGS, "id": "a", "name": "A", "variants": [{"id": "v"}]}, used)
    b = _family({**SETTINGS, "id": "a", "name": "B", "variants": [{"id": "v"}, {"id": "v"}]}, used)
    ids = [a["id"], b["id"], *(v["id"] for v in a["variants"] + b["variants"])]
    assert len(set(ids)) == len(ids) == 5


def test_a_rejected_family_releases_its_variant_ids():
    used = set()
    assert _family({"name": "", "variants": [{"id": "v"}]}, used) is None
    assert used == set()


def test_variant_name_is_optional_and_favourite_is_a_bool():
    v = config._normalize_variant({"name": "  Red  ", "favorite": 1}, set())
    assert v["name"] == "Red" and v["favorite"] is True
    assert config._normalize_variant({}, set())["favorite"] is False


@pytest.fixture
def library(monkeypatch):
    fam = _family({**SETTINGS, "id": "f", "name": "Micron 05", "variants": [
        {"id": "blk", "name": "Black", "color": "#000000"},
        {"id": "plain", "name": ""}]})
    monkeypatch.setattr(config, "PENS", [fam])


def test_pen_by_id_flattens_family_settings_onto_the_variant(library):
    pen = config.pen_by_id("blk")
    assert pen["id"] == "blk" and pen["family_id"] == "f"
    assert pen["name"] == "Micron 05 · Black"
    assert pen["color"] == "#000000"
    assert pen["stroke_width_mm"] == 0.5 and pen["speed_pendown"] == 25
    assert "variants" not in pen


def test_an_unnamed_variant_shows_as_the_family_name(library):
    assert config.pen_by_id("plain")["name"] == "Micron 05"


def test_pen_by_id_does_not_resolve_a_family_id(library):
    assert config.pen_by_id("f") is None
    assert config.pen_by_id(None) is None
    assert config.pen_by_id("nope") is None
