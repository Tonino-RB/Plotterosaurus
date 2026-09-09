"""_build_stages / _stage_overrides: what a stage carries forward for a
layer's job-control override (speed, accel, cornering, pen height/rate/delay
— see app/plot_worker.py's _JOB_CONTROL_KEYS), materialized either by the
public API's 3-field override or by picking a Pen from the layer panel.

The one invariant everything else in this session's feature depends on: a
stage must carry *only* the keys its layer actually overrides, never a
job-value fallback baked in at plan time. _run_staged_loop_impl seeds a
fresh stage's overrides onto the job record once, at the moment the stage
starts — if _build_stages instead filled in every key from the job's
current values (the old three-field _stage_speeds did exactly that), a live
edit made during an earlier, non-overriding stage would get silently
reverted back to whatever the job's value was at plan time the moment the
next stage began. See plot_worker._JOB_CONTROL_KEYS's own docstring.
"""
from pathlib import Path

from app import plot_worker

DUMMY_SVG = Path("nonexistent.svg")  # only read when skip_same_pen_pause is on


def _job(layer_selections, **job_kwargs):
    return {
        "job_id": "j", "svg_id": "s",
        "layer_selections": layer_selections,
        "pause_between_layers": job_kwargs.pop("pause_between_layers", True),
        "skip_same_pen_pause": False,
        **job_kwargs,
    }


def test_a_stage_with_no_override_carries_none_of_the_job_control_keys():
    """The critical invariant: no job-value fallback baked into the stage at
    plan time, so a later live edit isn't reverted by the next stage."""
    job = _job([
        {"index": 0, "label": "a", "selected": True},
        {"index": 1, "label": "b", "selected": True},
    ], speed_pendown=25, speed_penup=75, acceleration=75)
    stages = plot_worker._build_stages(job, DUMMY_SVG)
    assert len(stages) == 2
    for stage in stages:
        assert not any(k in stage for k in plot_worker._JOB_CONTROL_KEYS)


def test_a_pen_driven_override_is_carried_onto_its_own_stage_only():
    job = _job([
        {"index": 0, "label": "a", "selected": True},
        {"index": 1, "label": "b", "selected": True, "pen_id": "p1",
         "speed_pendown": 12, "cornering": 20},
    ])
    stages = plot_worker._build_stages(job, DUMMY_SVG)
    assert len(stages) == 2
    stage_a, stage_b = stages
    assert stage_a["layer_indices"] == [0]
    assert not any(k in stage_a for k in plot_worker._JOB_CONTROL_KEYS)
    assert stage_b["layer_indices"] == [1]
    assert stage_b["speed_pendown"] == 12
    assert stage_b["cornering"] == 20
    # Only the two keys this layer actually set — nothing else leaked in.
    assert set(stage_b) & set(plot_worker._JOB_CONTROL_KEYS) == {"speed_pendown", "cornering"}


def test_an_override_forces_per_layer_staging_even_with_pause_off():
    """Otherwise the override would be silently dropped: a combined stage
    can only carry one set of values for the whole plot_run."""
    job = _job([
        {"index": 0, "label": "a", "selected": True},
        {"index": 1, "label": "b", "selected": True, "pen_pos_up": 40},
    ], pause_between_layers=False)
    stages = plot_worker._build_stages(job, DUMMY_SVG)
    assert len(stages) == 2
    assert stages[1]["pen_pos_up"] == 40


def test_no_override_and_pause_off_combines_into_one_stage():
    job = _job([
        {"index": 0, "label": "a", "selected": True},
        {"index": 1, "label": "b", "selected": True},
    ], pause_between_layers=False)
    stages = plot_worker._build_stages(job, DUMMY_SVG)
    assert len(stages) == 1
    assert stages[0]["layer_indices"] == [0, 1]
    assert not any(k in stages[0] for k in plot_worker._JOB_CONTROL_KEYS)


def test_a_lone_selected_layer_still_carries_its_own_override():
    job = _job([{"index": 0, "label": "a", "selected": True, "acceleration": 33}])
    stages = plot_worker._build_stages(job, DUMMY_SVG)
    assert len(stages) == 1
    assert stages[0]["acceleration"] == 33
