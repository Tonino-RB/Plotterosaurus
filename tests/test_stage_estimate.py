"""compute_preview: one preview pass per plot stage, summed, each cached
independently (see app/plot_worker.py's _stage_preview_cache_key).

Before this, the whole job was measured as one combined document at one
speed — so a per-layer pen override (this session's whole point) had no way
to move the estimate, and re-planning after any edit re-ran the full
simulation. These pin the two things that changed: the per-stage sum, and
that editing one layer's override only re-simulates that layer's stage.
"""
import json

import pytest

from app import plot_worker


@pytest.fixture
def fake_preview(monkeypatch):
    """Stand in for the preview subprocess: records every invocation and
    returns a fixed, easily-summed estimate, so a test can assert on how many
    times (and with what stage geometry) the simulation actually ran."""
    calls = []

    class FakeProc:
        returncode = 0

        def communicate(self):
            return json.dumps({"estimated_total_seconds": 10.0,
                               "distance_pendown_m": 1.0,
                               "distance_total_m": 2.0, "pen_lifts": 1}), ""

        def poll(self):
            return 0

    def fake_popen(args, **kwargs):
        calls.append(args)
        return FakeProc()

    monkeypatch.setattr(plot_worker.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(plot_worker, "machine_bounds_mm", lambda: (297.0, 420.0))
    monkeypatch.setattr(plot_worker.svg_utils, "filter_to_layers", lambda *a, **k: None)
    monkeypatch.setattr(plot_worker.svg_utils, "transform_to_paper", lambda *a, **k: None)
    plot_worker._preview_cache.clear()
    return calls


def _job(svg_id, **overrides_on_layer_1):
    layer1 = {"index": 1, "label": "b", "selected": True}
    layer1.update(overrides_on_layer_1)
    return {
        "job_id": "j", "svg_id": svg_id,
        "paper_width_mm": 210.0, "paper_height_mm": 297.0,
        "margin_top_mm": 0.0, "margin_right_mm": 0.0,
        "margin_bottom_mm": 0.0, "margin_left_mm": 0.0,
        "fit_content": False,
        "speed_pendown": 25, "speed_penup": 75, "acceleration": 75,
        "acceleration_penup": 75, "cornering": 10, "pen_pos_up": 60,
        "pen_pos_down": 30, "pen_rate_lower": 50, "pen_rate_raise": 75,
        "pen_delay_down": 0, "pen_delay_up": 0,
        "pause_between_layers": True,
        "layer_selections": [
            {"index": 0, "label": "a", "selected": True},
            layer1,
        ],
    }


def test_sums_one_pass_per_stage(fake_preview, tmp_path):
    job = _job("s1")
    svg_path = tmp_path / "s1.svg"
    svg_path.write_text("<svg></svg>")

    estimate = plot_worker.compute_preview(job, svg_path)

    assert estimate["estimated_total_seconds"] == 20.0
    assert estimate["distance_pendown_m"] == 2.0
    assert estimate["pen_lifts"] == 2
    assert len(fake_preview) == 2  # one stage per layer


def test_a_second_call_is_a_pure_cache_hit(fake_preview, tmp_path):
    job = _job("s2")
    svg_path = tmp_path / "s2.svg"
    svg_path.write_text("<svg></svg>")

    plot_worker.compute_preview(job, svg_path)
    assert len(fake_preview) == 2
    plot_worker.compute_preview(job, svg_path)
    assert len(fake_preview) == 2, "nothing changed — both stages should hit cache"


def test_overriding_one_layer_only_recomputes_that_layers_stage(fake_preview, tmp_path):
    """The whole point of per-stage caching: a pen picked for layer 1 must
    not force layer 0's already-correct estimate to be re-simulated too."""
    svg_path = tmp_path / "s3.svg"
    svg_path.write_text("<svg></svg>")

    plot_worker.compute_preview(_job("s3"), svg_path)
    assert len(fake_preview) == 2
    fake_preview.clear()

    overridden = _job("s3", speed_pendown=5, speed_penup=5, acceleration=5,
                      acceleration_penup=5, cornering=5, pen_pos_up=5, pen_pos_down=5,
                      pen_rate_lower=5, pen_rate_raise=5, pen_delay_down=5, pen_delay_up=5)
    estimate = plot_worker.compute_preview(overridden, svg_path)

    assert len(fake_preview) == 1, "only layer 1's stage should have missed cache"
    assert estimate["estimated_total_seconds"] == 20.0  # layer 0 reused, layer 1 recomputed
