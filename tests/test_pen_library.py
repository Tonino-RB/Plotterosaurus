"""The layer panel's pen dropdown: picking a Pen from Settings materializes
its stroke width (onto layer_styles) and its full job-control preset (onto
the layer_selections entry, see PEN_OVERRIDE_KEYS) — a one-time copy, not a
live reference (see plan: "once it's loaded it applies"). Clearing the
dropdown removes just the materialized override, leaving stroke width alone.

Run through the real app.js source via quickjs, same pattern as
test_layer_order.py — these are the plain-JS functions the layer panel's
change handler calls (static/app.js renderLayers), not a DOM/browser test.
"""
import json
from pathlib import Path

import pytest

STATIC = Path(__file__).parent.parent / "static"

quickjs = pytest.importorskip(
    "quickjs", reason="quickjs not installed — pip install -r requirements-dev.txt")

from .test_static_js import _extract_function  # noqa: E402


def _extract_const(source: str, name: str) -> str:
    start = source.index(f"const {name} = ")
    end = source.index(";\n", start)
    return source[start:end + 1]


PEN = {
    "id": "p1", "name": "Micron 05", "stroke_width_mm": 0.35,
    "speed_pendown": 12, "speed_penup": 60, "acceleration": 40,
    "acceleration_penup": 45, "cornering": 20, "pen_pos_up": 55,
    "pen_pos_down": 25, "pen_rate_lower": 30, "pen_rate_raise": 65,
    "pen_delay_down": 10, "pen_delay_up": -10,
}
# A "family" pen: same job-control values, no width — see
# config._normalize_pen / PenProfile.stroke_width_mm.
PEN_FAMILY = {**PEN, "id": "p2", "name": "Micron (family)", "stroke_width_mm": None}

# The library holds families; a layer's pen_id names one of their colours
# (see static/app.js penById). Each fixture pen is a family of one colour,
# plus a named, coloured one for the variant tests.
RED = {"id": "p1red", "name": "Red", "color": "#cc0000", "favorite": False}


def _family(pen, fid, *extra):
    settings = {k: v for k, v in pen.items() if k != "id"}
    return {**settings, "id": fid,
            "variants": [{"id": pen["id"], "name": "", "color": None, "favorite": False}, *extra]}


FAMILIES = [_family(PEN, "f1", RED), _family(PEN_FAMILY, "f2")]

HARNESS = """
let patched = null;
const appSettings = { pens: FAMILIES };
const serverState = { queue: [ { job_id: "j",
  layer_selections: [ { index: 0, label: "outline", selected: true } ],
  layer_styles: LAYER_STYLES } ] };
function renderLayers(card, job) {}
function queueCardUpdate(card, updates) { patched = { ...(patched || {}), ...updates }; }
function syncFirstLayerPenToJobControls(card, job) {}
let recolored = null;
function recolorLayerSwatch(card, index, color) { recolored = color; }
const card = { dataset: { id: "j" } };
"""


def _ctx(layer_styles=None):
    source = (STATIC / "app.js").read_text()
    ctx = quickjs.Context()
    ctx.eval(HARNESS.replace("FAMILIES", json.dumps(FAMILIES))
             .replace("LAYER_STYLES", json.dumps(layer_styles or []))
             + "\n" + _extract_const(source, "PEN_OVERRIDE_KEYS")
             + "\n" + _extract_function(source, "penVariantName")
             + "\n" + _extract_function(source, "flatPen")
             + "\n" + _extract_function(source, "penById")
             + "\n" + _extract_function(source, "upsertLayerStyle")
             + "\n" + _extract_function(source, "applyPenToLayer"))
    return ctx


def _job_layer(ctx):
    return json.loads(ctx.eval(
        "JSON.stringify(serverState.queue[0].layer_selections[0])"))


def _job_style(ctx):
    styles = json.loads(ctx.eval(
        "JSON.stringify(serverState.queue[0].layer_styles)"))
    return next((s for s in styles if s["index"] == 0), None)


def test_selecting_a_pen_materializes_stroke_width_and_every_control():
    ctx = _ctx()
    ctx.eval('applyPenToLayer(card, 0, "p1")')
    layer = _job_layer(ctx)
    assert layer["pen_id"] == "p1"
    assert layer["pen_name"] == "Micron 05"
    for key in ("speed_pendown", "speed_penup", "acceleration", "acceleration_penup",
                "cornering", "pen_pos_up", "pen_pos_down", "pen_rate_lower",
                "pen_rate_raise", "pen_delay_down", "pen_delay_up"):
        assert layer[key] == PEN[key], key
    style = _job_style(ctx)
    assert style["stroke_width_mm"] == 0.35


def test_clearing_the_pen_drops_the_override_but_keeps_stroke_width():
    ctx = _ctx()
    ctx.eval('applyPenToLayer(card, 0, "p1")')
    ctx.eval("applyPenToLayer(card, 0, null)")
    layer = _job_layer(ctx)
    assert "pen_id" not in layer
    assert "pen_name" not in layer
    for key in ("speed_pendown", "speed_penup", "acceleration", "acceleration_penup",
                "cornering", "pen_pos_up", "pen_pos_down", "pen_rate_lower",
                "pen_rate_raise", "pen_delay_down", "pen_delay_up"):
        assert key not in layer, key
    # Stroke width was a one-time copy onto layer_styles, independent of the
    # pen reference — clearing the pen must not silently blank the width.
    style = _job_style(ctx)
    assert style["stroke_width_mm"] == 0.35


def test_re_picking_a_pen_overwrites_a_hand_edited_override():
    """A layer with an existing (e.g. API-set) override still gets fully
    replaced by the pen's own values — "once it's loaded it applies"."""
    ctx = _ctx()
    ctx.eval('serverState.queue[0].layer_selections[0].speed_pendown = 99')
    ctx.eval('applyPenToLayer(card, 0, "p1")')
    layer = _job_layer(ctx)
    assert layer["speed_pendown"] == PEN["speed_pendown"]


def test_a_family_pen_with_no_width_leaves_the_layer_unwidened():
    """A pen with stroke_width_mm left blank (one preset covering a family of
    nibs, e.g. Micron 005/01/03/05) must not stamp a width onto the layer —
    every other job-control value still applies."""
    ctx = _ctx()
    ctx.eval('applyPenToLayer(card, 0, "p2")')
    layer = _job_layer(ctx)
    assert layer["pen_id"] == "p2"
    assert layer["speed_pendown"] == PEN_FAMILY["speed_pendown"]
    assert _job_style(ctx) is None  # no layer_styles entry was created


def test_a_family_pen_does_not_disturb_a_width_the_layer_already_has():
    ctx = _ctx(layer_styles=[{"index": 0, "stroke_width_mm": 0.7}])
    ctx.eval('applyPenToLayer(card, 0, "p2")')
    assert _job_style(ctx)["stroke_width_mm"] == 0.7


def test_a_named_colour_applies_its_family_settings_its_colour_and_both_names():
    ctx = _ctx()
    ctx.eval('applyPenToLayer(card, 0, "p1red")')
    layer = _job_layer(ctx)
    assert layer["pen_id"] == "p1red"
    assert layer["pen_name"] == "Micron 05 · Red"
    assert layer["speed_pendown"] == PEN["speed_pendown"]
    style = _job_style(ctx)
    assert style["stroke"] == "#cc0000" and style["stroke_width_mm"] == 0.35
    assert ctx.eval("recolored") == "#cc0000"


def test_a_family_id_is_not_a_pen_a_layer_can_pick():
    ctx = _ctx()
    ctx.eval('applyPenToLayer(card, 0, "f1")')
    assert "pen_id" not in _job_layer(ctx)
