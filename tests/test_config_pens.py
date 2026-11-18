"""config._normalize_pen: validation and clamping for one entry in the pen
library (config.PENS) — a named stroke-width + job-control preset with an
optional colour. Exercises the pure normalizer directly rather than config.update(),
since config.CONFIG_PATH is the repo's real config.json and is never
sandboxed for tests (see test_config_machine_skew.py, which this mirrors).
"""
from app import config


def _pen(**overrides):
    raw = {
        "name": "Micron 05", "stroke_width_mm": 0.3,
        "speed_pendown": 25, "speed_penup": 75, "acceleration": 75,
        "acceleration_penup": 75, "cornering": 10, "pen_pos_up": 60,
        "pen_pos_down": 30, "pen_rate_lower": 50, "pen_rate_raise": 75,
        "pen_delay_down": 0, "pen_delay_up": 0,
    }
    raw.update(overrides)
    return config._normalize_pen(raw, set())


def test_a_well_formed_pen_normalizes_and_gets_an_id():
    pen = _pen()
    assert pen["name"] == "Micron 05"
    assert pen["stroke_width_mm"] == 0.3
    assert pen["speed_pendown"] == 25
    assert isinstance(pen["id"], str) and pen["id"]


def test_a_blank_or_missing_name_is_rejected():
    assert _pen(name="") is None
    assert _pen(name="   ") is None
    assert config._normalize_pen({"stroke_width_mm": 0.3}, set()) is None


def test_name_is_truncated_at_the_max_length():
    long_name = "x" * 100
    assert _pen(name=long_name)["name"] == long_name[:config._PEN_NAME_MAX]


def test_a_non_positive_stroke_width_is_rejected():
    assert _pen(stroke_width_mm=0) is None
    assert _pen(stroke_width_mm=-1) is None
    assert _pen(stroke_width_mm="not a number") is None


def test_a_missing_stroke_width_is_accepted_as_a_pen_family():
    """Width is the one optional field: leaving it unset lets one preset
    (same speed/accel/etc) cover a whole family of nib widths — see
    static/app.js applyPenToLayer, which then leaves a layer's own width
    alone rather than overwriting it with the pen's."""
    assert _pen(stroke_width_mm=None)["stroke_width_mm"] is None
    assert _pen(stroke_width_mm="")["stroke_width_mm"] is None
    assert config._normalize_pen(
        {k: v for k, v in _RAW.items() if k != "stroke_width_mm"}, set(),
    )["stroke_width_mm"] is None


def test_every_job_control_field_clamps_to_its_declared_range():
    pen = _pen(speed_pendown=999, acceleration=-5, pen_delay_down=-9999,
               pen_delay_up=9999)
    assert pen["speed_pendown"] == 110
    assert pen["acceleration"] == 1
    assert pen["pen_delay_down"] == -500
    assert pen["pen_delay_up"] == 500


def test_a_missing_job_control_field_rejects_the_whole_pen():
    """Unlike a machine's skew fields (which fall back to a default so a
    bad measurement doesn't cost the whole profile), a pen's job-control
    fields are the entire point of the record — nothing sensible to fall
    back to, so a missing one invalidates the pen instead of silently
    plotting at some other value."""
    assert _pen(cornering=None) is None


def test_ids_are_assigned_uniquely_and_existing_ids_are_kept():
    used = set()
    a = config._normalize_pen({**_RAW, "id": "keep-me"}, used)
    assert a["id"] == "keep-me"
    b = config._normalize_pen({**_RAW, "id": "keep-me"}, used)
    assert b["id"] != "keep-me"  # collision — a fresh id is minted instead


_RAW = {
    "name": "Micron 05", "stroke_width_mm": 0.3,
    "speed_pendown": 25, "speed_penup": 75, "acceleration": 75,
    "acceleration_penup": 75, "cornering": 10, "pen_pos_up": 60,
    "pen_pos_down": 30, "pen_rate_lower": 50, "pen_rate_raise": 75,
    "pen_delay_down": 0, "pen_delay_up": 0,
}


def test_colour_is_optional_and_normalized_to_lowercase_hex():
    def colour(c):
        return config._normalize_variant({"color": c}, set())["color"]
    assert colour(None) is None
    assert colour("#1A2B3C") == "#1a2b3c"
    # unreadable means "no colour", not a rejected variant
    for bad in ("", "red", "#123", "#12345678"):
        assert colour(bad) is None
