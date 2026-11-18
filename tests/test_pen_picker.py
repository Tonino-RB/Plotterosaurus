"""The pen picker and the library's import, through the real app.js source via
quickjs (same pattern as test_pen_library.py): search, and reading an export
file back into the draft — the plain-JS parts, not the DOM. (Not ordering:
sortedPenFamilies leans on Intl's numeric collation, which quickjs lacks.)"""
import json
from pathlib import Path

import pytest

STATIC = Path(__file__).parent.parent / "static"

quickjs = pytest.importorskip(
    "quickjs", reason="quickjs not installed — pip install -r requirements-dev.txt")

from .test_static_js import _extract_function  # noqa: E402
from .test_pen_library import PEN, _extract_const  # noqa: E402


def _ctx():
    source = (STATIC / "app.js").read_text()
    ctx = quickjs.Context()
    ctx.eval("\n".join([
        _extract_const(source, "PEN_OVERRIDE_KEYS"),
        _extract_const(source, "PEN_FIELD_RANGES"),
        *(_extract_function(source, name) for name in (
            "penMatchingVariants", "penDraftId", "importPenFamilies")),
    ]))
    return ctx


def _call(ctx, expr, *args):
    ctx.set("ARGS", json.dumps(args))
    return json.loads(ctx.eval(f"JSON.stringify({expr}(...JSON.parse(ARGS)))"))


MICRON = {"name": "Sakura Micron 05", "variants": [
    {"id": "a", "name": "Black"}, {"id": "b", "name": "Red"}, {"id": "c", "name": "Blue"}]}


def test_search_words_can_span_family_and_colour_names():
    ctx = _ctx()
    ids = lambda q: [v["id"] for v in _call(ctx, "penMatchingVariants", MICRON, q)]
    assert ids("") == ["a", "b", "c"]
    assert ids("micron") == ["a", "b", "c"]
    assert ids("MICRON red") == ["b"]
    assert ids("red micron") == ["b"]
    assert ids("posca") == []


def test_an_export_file_imports_its_families_as_they_are():
    ctx = _ctx()
    fam = {**PEN, "id": "f1", "variants": [
        {"id": "v1", "name": "Black", "color": "#000000", "favorite": True}]}
    out = _call(ctx, "importPenFamilies", {"format": "plotterosaurus-pens", "pens": [fam]})
    assert out["skipped"] == 0
    [got] = out["families"]
    assert got["id"] == "f1" and got["name"] == "Micron 05"
    assert got["variants"] == fam["variants"]
    assert got["speed_pendown"] == PEN["speed_pendown"]


def test_an_old_flat_pen_imports_as_a_family_of_one_keeping_its_id_on_the_colour():
    ctx = _ctx()
    out = _call(ctx, "importPenFamilies", [{**PEN, "color": "#FF0000"}])
    [got] = out["families"]
    assert got["id"] != PEN["id"] and "color" not in got
    assert got["variants"] == [{"id": PEN["id"], "name": "", "color": "#ff0000", "favorite": False}]


def test_entries_that_are_not_pens_are_skipped_not_fatal():
    ctx = _ctx()
    no_speed = {k: v for k, v in PEN.items() if k != "speed_pendown"}
    out = _call(ctx, "importPenFamilies", [PEN, {"name": ""}, "junk", no_speed, None])
    assert len(out["families"]) == 1 and out["skipped"] == 4


def test_a_file_without_a_pen_list_is_refused():
    ctx = _ctx()
    assert _call(ctx, "importPenFamilies", {"something": "else"}) is None
    assert _call(ctx, "importPenFamilies", 42) is None


def test_a_bad_colour_imports_as_no_colour():
    ctx = _ctx()
    fam = {**PEN, "variants": [{"id": "v", "color": "red"}]}
    [got] = _call(ctx, "importPenFamilies", [fam])["families"]
    assert got["variants"][0]["color"] is None


def test_imported_values_are_brought_into_range_not_left_to_fail_the_save():
    """Save sends the whole library through PenProfile; one bad number from a
    hand-edited file used to make it refuse every pen."""
    wild = {**PEN, "name": "Wild", "speed_pendown": 500, "pen_pos_up": -3,
            "pen_delay_down": 12.6, "stroke_width_mm": 0, "origin_offset_x_mm": "x",
            "origin_offset_y_mm": 1.5}
    fam = _call(_ctx(), "importPenFamilies", [wild])["families"][0]
    assert (fam["speed_pendown"], fam["pen_pos_up"], fam["pen_delay_down"]) == (110, 0, 13)
    assert fam["stroke_width_mm"] is None
    assert fam["origin_offset_x_mm"] is None and fam["origin_offset_y_mm"] is None


def test_the_ranges_match_the_server():
    from app import config
    source = (STATIC / "app.js").read_text()
    ctx = quickjs.Context()
    ctx.eval(_extract_const(source, "PEN_FIELD_RANGES"))
    assert json.loads(ctx.eval("JSON.stringify(PEN_FIELD_RANGES)")) == {
        k: list(v) for k, v in config._PEN_FIELD_RANGES.items()}
