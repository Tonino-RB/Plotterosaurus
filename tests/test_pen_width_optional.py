"""A pen's stroke_width_mm is optional (config.PenProfile / config._normalize_pen)
— left unset, one preset covers a whole family of nib widths, and a layer it's
applied to keeps its own width (see static/app.js applyPenToLayer).

``config.CONFIG_PATH`` is monkeypatched because conftest does not sandbox
config.json and ``patch_settings`` calls ``config.update()`` (see the note in
test_pen_pos_bounds.py / test_saved_pen_colors.py).
"""
import pytest

from app import config, main

TestClient = pytest.importorskip(
    "starlette.testclient", reason="httpx not installed"
).TestClient


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CONFIG_PATH", tmp_path / "config.json")
    return TestClient(main.app)


_JOB_CONTROL = {
    "speed_pendown": 25, "speed_penup": 75, "acceleration": 75,
    "acceleration_penup": 75, "cornering": 10, "pen_pos_up": 60,
    "pen_pos_down": 30, "pen_rate_lower": 50, "pen_rate_raise": 75,
    "pen_delay_down": 0, "pen_delay_up": 0,
}


def test_a_pen_with_no_stroke_width_key_saves_and_reads_back_as_null(client):
    pen = {"name": "Micron (family)", **_JOB_CONTROL}
    r = client.patch("/settings", json={"pens": [pen]})
    assert r.status_code == 200
    saved = r.json()["pens"]
    assert len(saved) == 1
    assert saved[0]["stroke_width_mm"] is None
    assert saved[0]["name"] == "Micron (family)"


def test_an_explicit_null_stroke_width_also_saves_as_null(client):
    pen = {"name": "Micron (family)", "stroke_width_mm": None, **_JOB_CONTROL}
    r = client.patch("/settings", json={"pens": [pen]})
    assert r.status_code == 200
    assert r.json()["pens"][0]["stroke_width_mm"] is None


def test_a_zero_or_negative_stroke_width_is_rejected_by_the_schema(client):
    pen = {"name": "Bad", "stroke_width_mm": 0, **_JOB_CONTROL}
    r = client.patch("/settings", json={"pens": [pen]})
    assert r.status_code == 422


def test_a_normal_positive_stroke_width_still_works(client):
    pen = {"name": "Micron 05", "stroke_width_mm": 0.35, **_JOB_CONTROL}
    r = client.patch("/settings", json={"pens": [pen]})
    assert r.status_code == 200
    assert r.json()["pens"][0]["stroke_width_mm"] == 0.35
