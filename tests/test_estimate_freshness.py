"""The estimate measures the plot that will run, and is redone when that changes.

An audit against plots that actually ran found the estimate 14% and 30% long.
The whole gap was pen height: the driver times every lift and lower from the
distance between the two heights, and the simulation never got them, so it
timed every pen at the driver's 60/30. With them, the same two jobs came out
3% short and 0.1% long.

The rest of this file is about staying right as things change:

  - a stage that doesn't override a knob runs at whatever an earlier stage left
    on the job (_run_staged_loop_impl's seeding), so it is simulated that way;
  - a live edit on a layer that has a pen is measured, instead of being
    overridden by that very pen when the stages are rebuilt from the layers;
  - each stage's own time is kept, for the layer panel and a mid-run update;
  - the progress bar re-bases on what finished stages really took;
  - a figure saved by an older estimate is re-planned at startup;
  - a change of machine, bed, auto-rotate or plotter model re-plans every
    ready job, rather than leaving it on the card until Plot is pressed.
"""
import json
import time

import pytest

from app import config, main, plan_queue, plot_worker, state

TestClient = pytest.importorskip(
    "starlette.testclient", reason="httpx not installed"
).TestClient


# The pen heights reach the simulation -----------------------------------------

# Twelve separate strokes: twelve lifts, so the servo's time is visible.
_DOTTED = ('<svg xmlns="http://www.w3.org/2000/svg" width="100mm" height="60mm" '
           'viewBox="0 0 100 60">' + "".join(
               f'<path d="M{10 + 6 * i} 10 L{10 + 6 * i} 12" stroke="#000" fill="none"/>'
               for i in range(12)) + "</svg>")


def test_the_real_simulation_times_the_servo_by_the_pen_heights(tmp_path, monkeypatch):
    """Through the real runner and the real driver, so a driver update that
    stopped reading them would show up here."""
    monkeypatch.setattr(plot_worker, "machine_bounds_mm", lambda: (297.0, 420.0))
    svg = tmp_path / "dotted.svg"
    svg.write_text(_DOTTED)
    job = {"paper_width_mm": 100.0, "paper_height_mm": 60.0, "speed_pendown": 25,
           "speed_penup": 75, "acceleration": 75}

    wide = plot_worker._run_preview(svg, {**job, "pen_pos_up": 60, "pen_pos_down": 30})
    narrow = plot_worker._run_preview(svg, {**job, "pen_pos_up": 45, "pen_pos_down": 34})

    assert wide["pen_lifts"] == narrow["pen_lifts"] >= 12
    assert narrow["distance_total_m"] == pytest.approx(wide["distance_total_m"])
    # 30 points of travel against 11: well over a second across twelve lifts.
    assert wide["estimated_total_seconds"] - narrow["estimated_total_seconds"] > 1.0


# Each stage at what it will really run at --------------------------------------

def test_a_later_stage_runs_at_what_an_earlier_one_left():
    job = {"speed_pendown": 25, "pen_pos_up": 60}
    stages = [{"layer_indices": [0], "speed_pendown": 10},
              {"layer_indices": [1]},
              {"layer_indices": [2], "pen_pos_up": 45}]
    assert plot_worker._stage_controls(job, stages) == [
        {"speed_pendown": 10, "pen_pos_up": 60},
        {"speed_pendown": 10, "pen_pos_up": 60},
        {"speed_pendown": 10, "pen_pos_up": 45},
    ]


def test_a_stage_already_on_the_machine_runs_at_the_jobs_values():
    """Its own overrides were seeded when it started; the job record now holds
    them plus whatever was edited live since."""
    job = {"speed_pendown": 40}
    stages = [{"layer_indices": [0], "speed_pendown": 10},
              {"layer_indices": [1]}]
    assert plot_worker._stage_controls(job, stages, first_entered=True) == [
        {"speed_pendown": 40}, {"speed_pendown": 40}]


@pytest.fixture
def paced_preview(monkeypatch):
    """A stand-in simulation whose time is 1000 / speed_pendown, so a test can
    read off which speed each stage was measured at."""
    calls = []

    def fake_popen(args, **kwargs):
        options = json.loads(args[3])
        calls.append(options)

        class FakeProc:
            returncode = 0

            def communicate(self):
                return json.dumps({
                    "estimated_total_seconds": 1000.0 / options["speed_pendown"],
                    "distance_pendown_m": 1.0, "distance_total_m": 2.0,
                    "pen_lifts": 3}), ""

            def poll(self):
                return 0
        return FakeProc()

    monkeypatch.setattr(plot_worker.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(plot_worker, "machine_bounds_mm", lambda: (297.0, 420.0))
    monkeypatch.setattr(plot_worker.svg_utils, "filter_to_layers", lambda *a, **k: None)
    monkeypatch.setattr(plot_worker.svg_utils, "transform_to_paper", lambda *a, **k: None)
    monkeypatch.setattr(plot_worker.workload, "deprioritize", lambda: None)
    plot_worker._preview_cache.clear()
    yield calls
    plot_worker._preview_cache.clear()


_JOB = {
    "paper_width_mm": 210.0, "paper_height_mm": 297.0,
    "margin_top_mm": 0.0, "margin_right_mm": 0.0,
    "margin_bottom_mm": 0.0, "margin_left_mm": 0.0, "fit_content": False,
    "speed_pendown": 25, "speed_penup": 75, "acceleration": 75,
    "pause_between_layers": True,
}


def test_each_stages_time_is_kept_and_the_seeding_is_simulated(paced_preview, tmp_path):
    svg = tmp_path / "doc.svg"
    svg.write_text("<svg/>")
    job = {**_JOB, "job_id": "j", "svg_id": "doc", "layer_selections": [
        {"index": 0, "label": "a", "selected": True, "speed_pendown": 10},
        {"index": 1, "label": "b", "selected": True},
    ]}

    estimate = plot_worker.compute_preview(job, svg)

    # Layer 1 has no pen of its own: it runs at the 10 layer 0 left behind.
    assert estimate["stage_estimates"] == [
        {"layer_indices": [0], "seconds": 100.0},
        {"layer_indices": [1], "seconds": 100.0},
    ]
    assert estimate["estimated_total_seconds"] == 200.0
    # And the fast path at Plot finds the same figures in the cache.
    assert plot_worker._cached_preview(job, svg, plot_worker._build_stages(job, svg)) == estimate


# A live edit during the run ----------------------------------------------------

@pytest.fixture
def running_job(paced_preview, tmp_path, monkeypatch):
    """Halfway through the first of two stages, both drawn with a pen at 10,
    each planned at 100s — and the Draw speed just raised live to 20."""
    svg = tmp_path / "doc.svg"
    svg.write_text("<svg/>")
    monkeypatch.setattr(plot_worker, "_effective_svg_path", lambda job: svg)
    layers = [{"index": 0, "label": "a", "selected": True, "speed_pendown": 10},
              {"index": 1, "label": "b", "selected": True, "speed_pendown": 10}]
    job = state.add_job({**_JOB, "svg_id": "doc", "filename": "doc.svg",
                         "layer_selections": layers, "speed_pendown": 20})
    started = time.time()
    state.update_job(job["job_id"], status="plotting",
                     stages=[{"layer_indices": [0], "speed_pendown": 10, "status": "current"},
                             {"layer_indices": [1], "speed_pendown": 10, "status": "pending"}],
                     current_stage_index=0,
                     stage_estimates=[{"layer_indices": [0], "seconds": 100.0},
                                      {"layer_indices": [1], "seconds": 100.0}],
                     estimated_total_seconds=200.0, progress_total_seconds=200.0,
                     run_elapsed_seconds=50.0, plotting_started_at=started)
    try:
        yield job["job_id"]
    finally:
        state.remove_job(job["job_id"])


def test_a_live_edit_is_measured_even_on_a_layer_with_a_pen(running_job):
    plot_worker._recompute_live_estimate(running_job, plot_worker._live_estimate_token)
    job = state.get_job(running_job)

    # The stage on the machine at the new 20: 50s. The next one seeds its
    # pen's 10 again when it starts: still 100s.
    assert [e["seconds"] for e in job["stage_estimates"]] == [50.0, 100.0]
    assert job["estimated_total_seconds"] == 150.0
    # Half of stage 0 was left, at the new pace 25s, then stage 1's 100s.
    assert job["progress_total_seconds"] == pytest.approx(50.0 + 25.0 + 100.0, abs=0.5)


def test_a_superseded_recompute_changes_nothing(running_job):
    plot_worker._recompute_live_estimate(running_job, plot_worker._live_estimate_token - 1)
    assert state.get_job(running_job)["estimated_total_seconds"] == 200.0


# The progress bar at a stage boundary ------------------------------------------

def test_a_fresh_stage_rebases_the_bar_on_what_the_stages_behind_took():
    job = {"run_elapsed_seconds": 130.0, "stages": [{}, {}, {}],
           "stage_estimates": [{"seconds": 100.0}, {"seconds": 100.0}, {"seconds": 50.0}]}
    assert plot_worker._progress_total_at_stage(job, 1) == 280.0


def test_no_rebase_without_stage_times_that_line_up():
    job = {"run_elapsed_seconds": 130.0, "stages": [{}, {}], "stage_estimates": None}
    assert plot_worker._progress_total_at_stage(job, 1) is None


# Startup ----------------------------------------------------------------------

def test_an_estimate_from_an_older_version_is_replanned_at_startup(monkeypatch):
    jobs = [
        {"job_id": "old", "status": "ready", "plan_status": "ready",
         "estimated_total_seconds": 42.0},
        {"job_id": "current", "status": "ready", "plan_status": "ready",
         "estimated_total_seconds": 42.0,
         "estimate_version": plot_worker.ESTIMATE_VERSION},
    ]
    monkeypatch.setattr(plan_queue.state, "snapshot", lambda: {"queue": jobs})
    cleared, enqueued = [], []
    monkeypatch.setattr(plan_queue, "_clear_estimate", cleared.append)
    monkeypatch.setattr(plan_queue, "enqueue", lambda job: enqueued.append(job["job_id"]))

    plan_queue.bootstrap_from_state()

    assert enqueued == ["old"]
    assert cleared == ["old"]


def test_a_fresh_estimate_carries_the_current_version():
    fields = plot_worker._estimate_fields({"estimated_total_seconds": 10.0})
    assert fields["estimate_version"] == plot_worker.ESTIMATE_VERSION


# Settings ---------------------------------------------------------------------

@pytest.fixture
def settings_client(tmp_path, monkeypatch):
    """config.json is not sandboxed by conftest, and patch_settings writes it."""
    monkeypatch.setattr(config, "CONFIG_PATH", tmp_path / "config.json")
    a = {**config.active_machine(), "id": "a", "width_mm": 300.0, "height_mm": 420.0}
    b = {**a, "id": "b", "width_mm": 600.0, "height_mm": 420.0}
    for name in ("MACHINES", "ACTIVE_MACHINE_ID", "MACHINE_WIDTH_MM", "MACHINE_HEIGHT_MM",
                 "MACHINE_AUTO_ROTATE", "MACHINE_SKEW_DEG", "MACHINE_SKEW_TRUE_AXIS",
                 "MACHINE_SKEW_MODE", "PLOTTER_MODEL"):
        monkeypatch.setattr(config, name, getattr(config, name))
    config.MACHINES = [a, b]
    config.ACTIVE_MACHINE_ID = "a"
    config._sync_active_machine()
    replans = []
    monkeypatch.setattr(plan_queue, "replan_all", lambda: replans.append(True))
    return TestClient(main.app), replans


def test_switching_machine_replans_the_ready_jobs(settings_client):
    client, replans = settings_client
    assert client.patch("/settings", json={"active_machine_id": "b"}).status_code == 200
    assert replans == [True]


def test_changing_the_plotter_model_replans_the_ready_jobs(settings_client):
    client, replans = settings_client
    new_model = 3 if config.PLOTTER_MODEL != 3 else 2
    assert client.patch("/settings", json={"plotter_model": new_model}).status_code == 200
    assert replans == [True]


def test_a_setting_the_estimate_does_not_read_replans_nothing(settings_client):
    client, replans = settings_client
    assert client.patch("/settings", json={"display_unit": "cm"}).status_code == 200
    assert replans == []


def test_replanning_skips_what_cannot_or_need_not_be_replanned(monkeypatch):
    jobs = [
        {"job_id": "r", "status": "ready", "plan_status": "ready"},
        {"job_id": "heavy", "status": "ready", "plan_status": "too_complex"},
        {"job_id": "broke", "status": "ready", "plan_status": "failed"},
        {"job_id": "busy", "status": "plotting", "plan_status": "ready"},
    ]
    monkeypatch.setattr(plan_queue.state, "snapshot", lambda: {"queue": jobs})
    monkeypatch.setattr(plan_queue, "_clear_estimate", lambda job_id: None)
    monkeypatch.setattr(plan_queue, "cancel", lambda job_id: None)
    enqueued = []
    monkeypatch.setattr(plan_queue, "enqueue", lambda job: enqueued.append(job["job_id"]))

    plan_queue.replan_all()

    assert enqueued == ["r"]
