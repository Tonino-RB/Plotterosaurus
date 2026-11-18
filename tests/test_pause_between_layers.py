"""What the pause between layers is allowed to change.

Pausing to swap a pen is where a multi-pen plot is won or lost. Four things
are offered there — nudge the origin, plot a calibration mark, adjust pen
height, raise/lower the pen — and each one touches the machine while a job is
half-drawn on the paper. The question these tests answer is not "does the
button work" but "what does it leave behind", because the answer has to be:

    the remaining layers of this job   — yes, that is the point
    the job record on disk            — only pen height, deliberately
    the next job                      — nothing, ever

An origin nudge that outlived its run would silently offset the following
plot, and because an AxiDraw has no home switches nothing would ever correct
it: each run would inherit the sum of every nudge before it. The one thing
that may cross into the next job is a nudge the hardware refused to walk back,
and only as a manual jog — visible in the readout and caught by the pre-flight
check, which is the opposite of silent.
"""
import pytest

from app import plot_worker, state


@pytest.fixture
def paused_job(monkeypatch):
    """An active job sitting at a pen-change pause, with the hardware stubbed.

    A real SVG on disk, deliberately: `nudge_origin` refuses a delta that would
    push the artwork off the bed, so it measures the document. Stubbing that
    out would skip the guard these tests are partly about.
    """
    from app import main

    (main.UPLOAD_DIR / "s.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" xmlns:inkscape='
        '"http://www.inkscape.org/namespaces/inkscape" width="210mm" '
        'height="297mm" viewBox="0 0 210 297">'
        '<g inkscape:groupmode="layer" inkscape:label="a">'
        '<path d="M20,20 L80,80" fill="none" stroke="#000"/></g>'
        '<g inkscape:groupmode="layer" inkscape:label="b">'
        '<path d="M30,120 L90,180" fill="none" stroke="#000"/></g></svg>')
    job = state.add_job({
        "svg_id": "s", "filename": "j.svg",
        "layer_selections": [{"index": 0, "label": "a", "selected": True},
                             {"index": 1, "label": "b", "selected": True}],
        "paper_width_mm": 210.0, "paper_height_mm": 297.0,
        "margin_top_mm": 0.0, "margin_right_mm": 0.0,
        "margin_bottom_mm": 0.0, "margin_left_mm": 0.0,
        "fit_content": False, "transform_scale": 1.0,
        "transform_rotation_deg": 0.0,
        "transform_offset_x_mm": 0.0, "transform_offset_y_mm": 0.0,
        "speed_pendown": 25, "speed_penup": 75, "acceleration": 75,
        "pen_pos_up": 60, "pen_pos_down": 30, "optimize_svg": False,
    })
    state.update_job(job["job_id"], status="plotting")
    state.update_job(job["job_id"], status="awaiting_pen_change")
    state.set_active(job["job_id"])
    # Never touch a serial port from a test.
    monkeypatch.setattr(plot_worker, "_jog_carriage", lambda dx, dy: None)
    # Both are process-global session state, and the nudge is measured
    # against the other (see nudge_origin's guards) — so they have to be
    # zeroed on the way in as well as out, or a test inherits whatever the
    # previous one left behind.
    state.set_origin_nudge(0.0, 0.0)
    state.set_manual_origin_offset(0.0, 0.0)
    yield state.get_job(job["job_id"])
    state.set_origin_nudge(0.0, 0.0)
    state.set_manual_origin_offset(0.0, 0.0)
    state.set_active(None)
    state.remove_job(job["job_id"])


# The origin nudge -----------------------------------------------------------

def test_a_nudge_moves_the_remaining_stages_not_the_saved_job(paused_job):
    """The nudge compensates for paper that drifted mid-run. It belongs to the
    run, so it must not be written back onto the job — a replot tomorrow is a
    fresh sheet and starts from the job's own offset again."""
    # Negative deltas put the page corner above/left of the declared origin,
    # which the API makes the caller confirm rather than refuse — see
    # manual_jog for why that is the user's call.
    plot_worker.nudge_origin(1.5, -2.0, confirm_below_origin=True)

    assert state.origin_nudge() == (1.5, -2.0)
    saved = state.get_job(paused_job["job_id"])
    assert saved["transform_offset_x_mm"] == 0.0
    assert saved["transform_offset_y_mm"] == 0.0


def test_nudges_accumulate_within_one_pause(paused_job):
    """Two taps of the same arrow are two millimetres, not one."""
    plot_worker.nudge_origin(1.0, 0.0)
    plot_worker.nudge_origin(0.5, 0.25)
    assert state.origin_nudge() == (1.5, 0.25)


def test_the_nudge_is_walked_back_and_cleared_when_the_run_ends(paused_job, monkeypatch):
    """The carriage physically returns, and the stored value goes with it.

    Clearing without moving would drift the next run by exactly the nudge;
    moving without clearing would double-count it. Both halves matter.
    """
    walked = []
    monkeypatch.setattr(plot_worker, "_jog_carriage",
                        lambda dx, dy: walked.append((dx, dy)))
    plot_worker.nudge_origin(3.0, 1.0)

    plot_worker._undo_origin_nudge()

    assert walked[-1] == (-3.0, -1.0), "the carriage was not walked back"
    assert state.origin_nudge() == (0.0, 0.0)


def test_a_nudge_that_cannot_be_walked_back_becomes_a_manual_jog(paused_job, monkeypatch):
    """The undo runs from a finally block after an outcome that must not be
    replaced by a homing error, so a serial failure here cannot raise — and it
    cannot leave the nudge stored either, or the next run inherits it.

    What it must not do is drop the number. The carriage really is still
    standing where the nudge put it, so the drift happens either way; clearing
    the count only hides it. It moves to the manual jog instead — the
    displacement the readout shows, the pre-flight check measures, and Return
    to origin can walk back.
    """
    plot_worker.nudge_origin(2.0, 2.0)        # stored while the jog still works

    def boom(dx, dy):
        raise RuntimeError("serial port went away")

    monkeypatch.setattr(plot_worker, "_jog_carriage", boom)
    plot_worker._undo_origin_nudge()          # must not raise
    assert state.origin_nudge() == (0.0, 0.0)
    assert state.manual_origin_offset() == (2.0, 2.0)


def test_the_bed_guard_measures_from_where_the_carriage_really_is(paused_job):
    """A nudge that is trivially small can still be the one that hits the rail.

    The carriage stands at the idle jog that nothing has walked back, measured
    from the declared origin (set_origin, which is bed zero), and the nudge is
    added on top of that. Measuring the nudge on its own against the full bed
    lets a machine already parked near its far end stop accept a move straight
    into it.
    """
    bed_w_mm, _ = plot_worker.machine_bounds_mm()
    # Jogged to 2mm shy of the rail, and nothing has walked it back.
    state.set_manual_origin_offset(bed_w_mm - 2.0, 0.0)

    # 3mm is nothing against a bed this wide; from where the carriage actually
    # stands it is 1mm past the end stop.
    with pytest.raises(RuntimeError, match="machine bed edge"):
        plot_worker.nudge_origin(3.0, 0.0)
    assert state.origin_nudge() == (0.0, 0.0)     # refused outright, nothing stored


def test_nudging_is_refused_when_no_job_is_paused():
    """Outside a pause there is no half-drawn sheet to correct against, and
    the manual jog is the tool instead."""
    state.set_active(None)
    with pytest.raises(RuntimeError, match="pen-change pause"):
        plot_worker.nudge_origin(1.0, 1.0)


# Pen height -----------------------------------------------------------------

def test_pen_height_changed_at_a_pause_belongs_to_that_job(paused_job, monkeypatch):
    """Unlike the nudge, this one *is* saved — the height that worked for this
    pen on this paper should still be there on a replot. What it must not do
    is escape to another job."""
    other = state.add_job({
        "svg_id": "s2", "filename": "other.svg",
        "layer_selections": [{"index": 0, "label": "a", "selected": True}],
        "paper_width_mm": 210.0, "paper_height_mm": 297.0,
        "margin_top_mm": 0.0, "margin_right_mm": 0.0,
        "margin_bottom_mm": 0.0, "margin_left_mm": 0.0,
        "fit_content": False, "transform_scale": 1.0,
        "transform_rotation_deg": 0.0,
        "transform_offset_x_mm": 0.0, "transform_offset_y_mm": 0.0,
        "speed_pendown": 25, "speed_penup": 75, "acceleration": 75,
        "pen_pos_up": 60, "pen_pos_down": 30, "optimize_svg": False,
    })
    try:
        # Stub the interactive AxiDraw: the state write is what is under test.
        class FakeAd:
            options = type("o", (), {})()
            params = type("p", (), {})()

            def interactive(self): pass
            def connect(self): return True
            def penup(self): pass
            def pendown(self): pass
            def disconnect(self): pass

        monkeypatch.setattr(plot_worker.axidraw, "AxiDraw", FakeAd)
        plot_worker.set_live_pen_heights(pen_pos_up=55, pen_pos_down=22, test="down")

        assert state.get_job(paused_job["job_id"])["pen_pos_down"] == 22
        assert state.get_job(other["job_id"])["pen_pos_down"] == 30
    finally:
        state.remove_job(other["job_id"])


def test_the_height_test_tries_the_upcoming_pen(paused_job, monkeypatch):
    """At the pause the job record still holds the pen just finished; the next
    pen's own height is only seeded onto it when its stage starts. Testing a
    height there means testing the next pen's, so the untouched one comes from
    the upcoming stage, and the edited one from the slider."""
    stages = [{"layer_indices": [0], "labels": ["a"], "status": "done"},
              {"layer_indices": [1], "labels": ["b"], "status": "pending",
               "pen_pos_up": 80, "pen_pos_down": 15}]
    state.update_job(paused_job["job_id"], stages=stages, current_stage_index=1)
    used = []

    class FakeAd:
        def __init__(self):
            self.options = type("o", (), {})()

        def interactive(self): pass
        def connect(self): return True
        def penup(self): pass
        def pendown(self):
            used.append((self.options.pen_pos_up, self.options.pen_pos_down))
        def disconnect(self): pass

    monkeypatch.setattr(plot_worker.axidraw, "AxiDraw", FakeAd)
    plot_worker.set_live_pen_heights(pen_pos_up=None, pen_pos_down=20, test="down")
    assert used == [(80, 20)]


def test_the_pause_brings_the_pen_to_the_default_height(paused_job, monkeypatch):
    """The stage just drawn leaves the pen at its own up height. Every pen is
    swapped at the Settings default instead, so they are all fitted alike —
    the next pen's height only applies once it starts drawing."""
    import threading
    from app import config
    monkeypatch.setattr(config, "PEN_POS_UP_DEFAULT", 61)
    stages = [{"layer_indices": [0], "labels": ["a"], "status": "pending",
               "pen_pos_up": 85},
              {"layer_indices": [1], "labels": ["b"], "status": "pending"}]
    job_id = paused_job["job_id"]
    state.update_job(job_id, stages=stages, current_stage_index=0,
                     pause_between_layers=True)
    for name in ("filter_to_layers", "transform_to_paper"):
        monkeypatch.setattr(plot_worker.svg_utils, name, lambda *a, **k: None)
    monkeypatch.setattr(plot_worker, "_apply_line_order", lambda *a, **k: None)
    monkeypatch.setattr(plot_worker.axis_skew, "apply_axis_skew", lambda *a, **k: None)
    monkeypatch.setattr(plot_worker, "_run_stage",
                        lambda svg, mode, job: (plot_worker.STOPPED_COMPLETED, ""))
    raised = []

    class FakeAd:
        def __init__(self):
            self.options = type("o", (), {})()
            self.pen = type("p", (), {"phys": type("ph", (), {})()})()

        def interactive(self): pass
        def connect(self): return True
        def penup(self):
            raised.append((self.options.pen_pos_up,
                           state.get_job(job_id)["status"]))
        def disconnect(self): pass

    monkeypatch.setattr(plot_worker.axidraw, "AxiDraw", FakeAd)
    plot_worker._continue_event.clear()
    run = threading.Thread(target=plot_worker._run_staged_loop_impl,
                           args=(job_id, plot_worker.Path("unused.svg"), "plot"))
    run.start()
    try:
        for _ in range(100):
            if raised:
                break
            run.join(0.05)
        assert raised == [(61, "awaiting_pen_change")]
    finally:
        plot_worker._continue_event.set()
        run.join(5)
    assert not run.is_alive()


# What the pause cannot reach ------------------------------------------------

def test_the_free_jog_tools_stay_idle_only(paused_job):
    """manual_jog / set_origin / jog_home aim the pen at fresh paper before a
    run. Mid-run the physical origin is already baked into the plot underway,
    so moving the page corner out from under it would desynchronise every
    remaining stage. The nudge exists precisely because these are refused."""
    for call in (lambda: plot_worker.manual_jog(1.0, 1.0),
                 plot_worker.set_origin,
                 plot_worker.manual_jog_home):
        with pytest.raises(RuntimeError, match="idle"):
            call()


def test_a_calibration_plot_leaves_the_job_where_it_was(paused_job):
    """Plotting a calibration mark is a side trip. The job has to come back to
    the same pause, at the same stage, or the next layer is skipped or redrawn.
    """
    job_id = paused_job["job_id"]
    before = state.get_job(job_id).get("current_stage_index", 0)

    state.update_job(job_id, status="plotting_calibration")
    state.update_job(job_id, status="awaiting_pen_change")

    after = state.get_job(job_id)
    assert after["status"] == "awaiting_pen_change"
    assert after.get("current_stage_index", 0) == before


# Preparing the next stage ---------------------------------------------------
#
# After Continue the job still reads awaiting_pen_change while the next stage
# is rendered, and with a line order (or a skewed machine's crop) that render
# is a vpype read that takes a while on a Pi.

def _run_last_stage(paused_job, monkeypatch, during_sort):
    """Run the loop from the second (last) stage, as just after a Continue,
    with `during_sort` called while that stage is being prepared. Returns the
    jobs _run_stage was handed."""
    stages = [{"layer_indices": [0], "labels": ["a"], "status": "done"},
              {"layer_indices": [1], "labels": ["b"], "status": "pending",
               "speed_pendown": 40}]
    job_id = paused_job["job_id"]
    state.update_job(job_id, stages=stages, current_stage_index=1,
                     line_order="nearest", plan_status="ready")
    for name in ("filter_to_layers", "transform_to_paper"):
        monkeypatch.setattr(plot_worker.svg_utils, name, lambda *a, **k: None)
    monkeypatch.setattr(plot_worker.axis_skew, "apply_axis_skew", lambda *a, **k: None)
    monkeypatch.setattr(plot_worker, "_apply_line_order",
                        lambda *a, **k: during_sort(job_id, k))
    plotted = []
    monkeypatch.setattr(plot_worker, "_run_stage",
                        lambda svg, mode, job: plotted.append(dict(job))
                        or (plot_worker.STOPPED_COMPLETED, ""))
    plot_worker._cancel_flag.clear()
    try:
        plot_worker._run_staged_loop_impl(job_id, plot_worker.Path("unused.svg"), "plot")
    finally:
        plot_worker._cancel_flag.clear()
    return plotted


def test_a_cancel_while_the_next_stage_is_prepared_plots_nothing(paused_job, monkeypatch):
    def cancel_meanwhile(job_id, kwargs):
        # What cancel_active does at a pen change: the flag, and nothing that
        # stops a stage that has not started yet.
        plot_worker._cancel_flag.set()
    plotted = _run_last_stage(paused_job, monkeypatch, cancel_meanwhile)
    assert plotted == []
    assert state.get_job(paused_job["job_id"])["status"] == "cancelled"


def test_the_plot_sort_is_killable_and_does_not_queue_behind_estimates(paused_job, monkeypatch):
    seen = {}
    _run_last_stage(paused_job, monkeypatch, lambda job_id, kwargs: seen.update(kwargs))
    assert seen["cancel_event"] is plot_worker._cancel_flag
    assert seen["serialize"] is False


def test_the_card_hears_that_the_stage_is_being_prepared(paused_job, monkeypatch):
    during = []
    _run_last_stage(paused_job, monkeypatch,
                    lambda job_id, kwargs: during.append(state.get_job(job_id)["plan_status"]))
    assert during == ["preparing"]
    assert state.get_job(paused_job["job_id"])["plan_status"] == "ready"


def test_a_knob_edited_while_the_stage_is_prepared_is_not_reseeded_away(paused_job, monkeypatch):
    """The stage's pen says 40. An edit to 11 made at the pause after Continue,
    while the stage is still rendering, is the one that draws."""
    plotted = _run_last_stage(
        paused_job, monkeypatch,
        lambda job_id, kwargs: plot_worker.set_live_plot_settings(speed_pendown=11))
    assert [j["speed_pendown"] for j in plotted] == [11]
