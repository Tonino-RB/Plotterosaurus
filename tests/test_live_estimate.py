"""The time estimate is retriggered by a mid-plot speed change.

Changing Draw speed halfway through a plot makes the on-record estimate wrong
immediately: every segment still to be drawn now takes a different time. The
card's figure and the sticky progress bar both read from the job, so neither
self-corrects — something has to recompute.

`set_live_plot_settings` does, via `_schedule_live_estimate_recompute`. These
tests pin that every knob triggers it. Pen height included: the driver times
each lift and lower from the distance between the two heights, and leaving
them out of the simulation once overstated a 45,000-lift drawing by 30%.

The existing coverage in test_pen_tuning.py stubs the scheduler out to isolate
what it is testing, which left the trigger itself unasserted — hence this file.
"""
import pytest

from app import plot_worker, state


@pytest.fixture
def plotting_job(monkeypatch):
    """A job in the one state set_live_plot_settings accepts."""
    job = state.add_job({
        "svg_id": "s", "filename": "j.svg",
        "layer_selections": [{"index": 0, "label": "a", "selected": True}],
        "paper_width_mm": 210.0, "paper_height_mm": 297.0,
        "speed_pendown": 25, "speed_penup": 75, "acceleration": 75,
        "pen_pos_up": 60, "pen_pos_down": 30,
    })
    state.update_job(job["job_id"], status="plotting")
    state.set_active(job["job_id"])
    monkeypatch.setattr(plot_worker, "_current_ad", object())
    plot_worker._pending_live_settings = None
    try:
        yield job["job_id"]
    finally:
        plot_worker._pending_live_settings = None
        state.set_active(None)
        state.remove_job(job["job_id"])


@pytest.fixture
def recomputes(monkeypatch):
    """Collects the job ids a recompute was scheduled for."""
    seen = []
    monkeypatch.setattr(plot_worker, "_schedule_live_estimate_recompute",
                        lambda job_id: seen.append(job_id))
    return seen


# Every knob preview_runner.py consumes, so every knob that can move the
# estimate. Mirrors the tuple in set_live_plot_settings.
TIMING_KNOBS = [
    ("pen_pos_up", 70),
    ("pen_pos_down", 35),
    ("speed_pendown", 40),
    ("speed_penup", 90),
    ("acceleration", 50),
    ("acceleration_penup", 20),
    ("cornering", 45),
    ("pen_rate_lower", 80),
    ("pen_rate_raise", 40),
    ("pen_delay_down", -150),
    ("pen_delay_up", 25),
]


@pytest.mark.parametrize("knob,value", TIMING_KNOBS)
def test_a_timing_knob_retriggers_the_estimate(plotting_job, recomputes, knob, value):
    plot_worker.set_live_plot_settings(**{knob: value})
    assert recomputes == [plotting_job], f"{knob} did not retrigger the estimate"
    assert state.get_job(plotting_job)[knob] == value


def test_a_no_op_call_retriggers_nothing(plotting_job, recomputes):
    """All-None is a legal request and must not cost a preview subprocess."""
    plot_worker.set_live_plot_settings()
    assert recomputes == []
    assert plot_worker._pending_live_settings is None


def test_one_recompute_per_request(plotting_job, recomputes):
    """Several knobs in one request are one estimate, not one per knob."""
    plot_worker.set_live_plot_settings(speed_pendown=40, speed_penup=90,
                                       acceleration=50)
    assert recomputes == [plotting_job]


def test_no_recompute_when_the_job_is_not_plotting(plotting_job, recomputes):
    """At a pen-change pause the edit is only saved for the next stage —
    nothing is moving, so nothing is re-estimated."""
    state.update_job(plotting_job, status="awaiting_pen_change")
    plot_worker.set_live_plot_settings(speed_pendown=40)
    assert recomputes == []


def test_a_pace_edited_while_paused_is_re_estimated_when_the_pen_moves_again(
        plotting_job, recomputes):
    """Nothing to measure at the pause itself, but the remaining time is wrong
    from then on — so the recompute waits for the next stage (or the resume)."""
    state.update_job(plotting_job, status="paused")
    plot_worker.set_live_plot_settings(speed_pendown=40)
    assert recomputes == []
    plot_worker._reestimate_if_edited_while_paused(plotting_job)
    assert recomputes == [plotting_job]
    plot_worker._reestimate_if_edited_while_paused(plotting_job)
    assert recomputes == [plotting_job]
