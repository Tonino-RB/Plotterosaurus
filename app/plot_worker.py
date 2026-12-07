import contextlib
import hashlib
import json
import logging
import math
import shutil
import subprocess
import sys
import threading
import time
import uuid
from collections import OrderedDict
from pathlib import Path

from axidrawinternal import dripfeed, motion, serial_utils
from plotink import ebb_motion, ebb_serial
from pyaxidraw import axidraw

from . import axis_skew, camera, config, ink_cache, notify, optimize_queue, state, svg_complexity, svg_utils, workload

log = logging.getLogger(__name__)

# dripfeed.feed_sm is where AxiDraw dispatches each shattered motion segment
# and advances ad.pen.phys.xpos/ypos to that segment's endpoint. Emitting the
# draw-stream position right here, once per real segment, gives the live
# preview the exact polyline AxiDraw computed — sampling on a timer instead
# (as this used to) skips segment endpoints once the plot moves fast enough
# for segments to complete between polls, which flattens curves into
# straight-edged "triangles" on the live stream.
#
# Suppressed while _jog_carriage is moving: that helper seeds pen.phys to a
# fake bed-corner position before every move (see its own docstring), which
# is not a real pen position and must never reach emit_position — the
# on-card pen cursor and the draw-stream overlay would otherwise jump to it.
_suppress_position_emit = threading.local()
# The (skew_deg, true_axis, paper_width_mm, paper_height_mm, absorb_scale) the
# currently running stage's geometry was corrected with — set by _run_stage.
# Read here so the live draw-stream keeps showing the pristine, uncorrected
# path even though the driver is actually plotting axis_skew-corrected
# geometry: the position read from the driver is run back through the
# inverse of the same transform before it reaches the on-screen overlay.
# None outside of a real hardware stage.
_current_skew: tuple[float, str, float, float, float] | None = None

# The one uniform scale "absorb" mode applies for the whole of the current
# run (see _absorb_scale_for_run). 1.0 in "clip" mode, at zero skew, and
# whenever the correction costs the design nothing — which is most of the
# time. Held for the run rather than recomputed per stage on purpose: a
# scale sized to each stage's own ink would size each layer differently and
# pull a multi-layer drawing apart.
_run_absorb_scale: float = 1.0
# Whether this run's stages are cut at the paper edge before the skew
# correction (see _crop_to_paper). Held for the run like _run_absorb_scale.
_run_crop_to_paper: bool = False

if hasattr(dripfeed, "feed_sm"):
    _orig_feed_sm = dripfeed.feed_sm

    def _feed_sm_and_emit_position(ad_ref, move, drip_logger):
        _orig_feed_sm(ad_ref, move, drip_logger)
        if getattr(_suppress_position_emit, "active", False):
            return
        x_in = ad_ref.pen.phys.xpos
        y_in = ad_ref.pen.phys.ypos
        if x_in is not None and y_in is not None:
            x_mm, y_mm = x_in * 25.4, y_in * 25.4
            skew = _current_skew
            if skew is not None and skew[0]:
                x_mm, y_mm = axis_skew.inverse_skew_point(x_mm, y_mm, *skew)
            state.emit_position(x_mm, y_mm, ad_ref.pen.phys.z_up is False)

    dripfeed.feed_sm = _feed_sm_and_emit_position
else:
    # A vendored axidrawinternal release that renamed/removed feed_sm must not
    # take the whole service down at import — this only costs live position
    # updates (the pen cursor, the draw-stream overlay), not plotting itself.
    log.error("plot_worker: axidrawinternal.dripfeed.feed_sm not found — "
             "live pen-position updates (pen cursor, draw stream) are disabled")

STOPPED_COMPLETED = 0
STOPPED_PROGRAMMATIC_PAUSE = 1
STOPPED_BUTTON_PAUSE = 102
STOPPED_SOFTWARE_PAUSE = 103
_PAUSED_CODES = {STOPPED_PROGRAMMATIC_PAUSE, STOPPED_BUTTON_PAUSE, STOPPED_SOFTWARE_PAUSE}

_STOPPED_MESSAGES = {
    101: "Could not connect to the plotter. Check that it is powered on and plugged in.",
    104: "Lost connection to the plotter during the plot.",
}


_STOPPED_CODES = {101: "plot_connect_failed", 104: "plot_connection_lost"}


def _format_stopped(code: int) -> str:
    return _STOPPED_MESSAGES.get(code, f"plot stopped unexpectedly (code {code})")


def _stopped_code(code: int) -> tuple[str, dict | None]:
    """The translation key and arguments for _format_stopped's sentence."""
    key = _STOPPED_CODES.get(code)
    if key is not None:
        return key, None
    return "plot_stopped_unexpectedly", {"code": code}


def _fail(job_id: str, message: str, code: str,
          params: dict | None = None, **fields) -> None:
    """Fail a job with a message the card can render in the user's language.

    The English sentence is stored too and is what the logs and any older
    client see; the browser prefers the key when it recognizes it (see
    jobErrorText in static/app.js). Keys live under `joberror.` in
    static/i18n — a new one has to be added to all ten catalogs, which
    tests/test_i18n.py enforces.
    """
    state.update_job(job_id, status="failed", error=message,
                     error_code=code, error_params=params, **fields)
    # The notification that matters most: a plot that dies unattended told
    # nobody at all before this. Sent with the English sentence rather than
    # the key — a push service has no catalog to resolve it against.
    if config.WEBHOOK_ON_JOB_FAILED:
        notify.fire("job_failed", state.get_job(job_id),
                    error=message, error_code=code)


# Shared control state for the worker thread -------------------------------

_current_ad: axidraw.AxiDraw | None = None
_preview_proc: subprocess.Popen | None = None
_cancel_flag = threading.Event()           # cancel the active job
_continue_event = threading.Event()        # continue: pen change within a job, or next job
_calibrate_event = threading.Event()       # set alongside _continue_event to request a calibration plot from the awaiting_pen_change pause
_calibration_filename: str | None = None   # set alongside _calibrate_event to request a calibration/ library file instead of the job's own calibration layers
_worker_thread: threading.Thread | None = None
_worker_lock = threading.Lock()

# Pending live speed/pen-height changes, applied from the worker thread at the
# next pause_check() checkpoint (see _LiveAdjustAxiDraw) — the only hook
# plot_run() calls repeatedly on the worker thread while a stage is in
# progress, and the one safe place to touch the serial port without racing
# the worker thread's own writes.
_live_settings_lock = threading.Lock()
_pending_live_settings: dict | None = None

# Coalesces background estimated_total_seconds recomputes triggered by live
# speed/acceleration changes (see set_live_plot_settings /
# _recompute_live_estimate) — each request bumps the token, so a superseded
# recompute notices before (or after) running its slow preview subprocess and
# drops its result instead of overwriting a newer one.
_live_estimate_lock = threading.Lock()
_live_estimate_token = 0

_poll_thread: threading.Thread | None = None
_stop_polling = threading.Event()
_BUTTON_POLL_INTERVAL_S = 0.3

_position_thread: threading.Thread | None = None
_stop_position = threading.Event()
_POSITION_POLL_INTERVAL_S = 0.1

_preview_cache: "OrderedDict[str, dict]" = OrderedDict()
_PREVIEW_CACHE_MAX = 20
# Preview is CPU-heavy (pyaxidraw simulation). The plot worker AND the plan
# queue both call _run_preview; this lock guarantees only one preview
# subprocess at a time so they don't fight over cores on the Pi.
_preview_lock = threading.Lock()

# How much resident memory one preview subprocess may take before it is killed.
#
# The estimate is the single most expensive thing this program does: pyaxidraw
# plans every stroke in pure Python, and on a drawing dense enough it will ask
# for more memory than the board has. There is no cheap property of an SVG that
# predicts this -- a 17,110-subpath hatched drawing measured 113MB and 11.5s,
# while a 10,786-subpath fragment of a generative one measured 810MB and 144s --
# so it is not a thing to guess at from the document. It is a thing to watch.
#
# Watching works because the preview is a subprocess: it can be killed on its
# own, and killing it costs an estimate rather than the machine. The plot path
# runs the same preview before it touches any hardware, so this bound protects
# the plot too -- which matters, because _run_stage runs pyaxidraw *in-process*
# and an OOM there would take the server down mid-stroke with the pen on paper.
#
# 1000MB leaves room on a 3.7GB board for the browser, the camera and whatever
# else the user is running, and every drawing measured that a person actually
# wanted to plot came in far below it.
PREVIEW_RSS_LIMIT_MB = 1000


# Resolved once, at module level, so a test can point the watchdog at a
# stand-in that grows on demand instead of spending ninety seconds growing a
# real preview past a gigabyte.
_PREVIEW_RUNNER = Path(__file__).parent / "preview_runner.py"


class DrawingTooComplex(RuntimeError):
    """The preview was killed for exceeding PREVIEW_RSS_LIMIT_MB.

    Distinct from a preview that merely failed: this one says the machine
    cannot measure this drawing, which is also the answer to whether it can
    plot it. Raised out of _run_preview so no caller can mistake it for an
    ordinary "no estimate available" and carry on to the plotter.
    """

    def __init__(self, peak_mb: float) -> None:
        super().__init__(f"preview exceeded {PREVIEW_RSS_LIMIT_MB}MB (peaked at {peak_mb:.0f}MB)")
        self.peak_mb = peak_mb


def _proc_rss_mb(pid: int) -> float:
    """Resident size of ``pid`` in MB, or 0 if it has already gone."""
    try:
        with open(f"/proc/{pid}/status") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024
    except (OSError, ValueError):
        pass
    return 0.0

_UPLOAD_DIR_LAZY: Path | None = None


def _uploads() -> Path:
    global _UPLOAD_DIR_LAZY
    if _UPLOAD_DIR_LAZY is None:
        from .main import UPLOAD_DIR
        _UPLOAD_DIR_LAZY = UPLOAD_DIR
    return _UPLOAD_DIR_LAZY


# Preview cache ------------------------------------------------------------

def _stage_preview_cache_key(svg_path: Path, stage: dict, job: dict,
                             include_orphans: bool, controls: dict | None = None) -> str:
    """Cache key for one stage's own preview (see compute_preview).

    Scoped to just this stage — its own layer_indices and its own resolved
    job-control values (its overrides, see _stage_overrides, falling back to
    the job's current ones for anything it doesn't set) — rather than the
    whole job, so a pen/override edit on one layer only misses cache for the
    stage(s) that layer belongs to; every other stage's cached figure is
    reused as-is. include_orphans is part of the key because it depends on
    stage position (only the first stage carries drawable content that
    belongs to no layer — see _build_stages / svg_utils.filter_to_layers),
    so a reorder that changes which stage is first invalidates correctly.

    ``controls`` is the stage's resolved job-control values when the caller
    has already worked them out (see _stage_controls); otherwise the stage's
    own overrides over the job's values.
    """
    if controls is None:
        controls = {k: stage.get(k, job.get(k)) for k in _JOB_CONTROL_KEYS}
    h = hashlib.sha1()
    try:
        h.update(svg_path.read_bytes())
    except Exception:
        h.update(str(svg_path).encode())
    payload = {
        "layers": sorted(stage["layer_indices"]),
        "orphans": include_orphans,
        "paper_w": job["paper_width_mm"],
        "paper_h": job["paper_height_mm"],
        "mt": job["margin_top_mm"],
        "mr": job["margin_right_mm"],
        "mb": job["margin_bottom_mm"],
        "ml": job["margin_left_mm"],
        "fit": job["fit_content"],
        "ts": job.get("transform_scale", 1.0),
        "tr": job.get("transform_rotation_deg", 0.0),
        "tx": job.get("transform_offset_x_mm", 0.0),
        "ty": job.get("transform_offset_y_mm", 0.0),
        "mx": job.get("transform_mirror_x", False),
        "my": job.get("transform_mirror_y", False),
        "order": job.get("line_order", "off"),
        "band": job.get("line_order_band_mm", 20.0),
        "model": config.PLOTTER_MODEL,
        # The active machine is an input to the estimate, not just to the
        # plot: the bed is what the simulation clips against (see
        # _run_preview), and auto-rotate changes the geometry
        # transform_to_paper hands it. A cache hit skips both, so without
        # these two a machine switch would serve an estimate computed for the
        # previous machine.
        "bed": list(machine_bounds_mm()),
        "rot": config.MACHINE_AUTO_ROTATE,
        "controls": {k: controls.get(k) for k in _JOB_CONTROL_KEYS},
    }
    h.update(json.dumps(payload, sort_keys=True).encode())
    return h.hexdigest()


def _preview_cache_get(key: str) -> dict | None:
    if key in _preview_cache:
        _preview_cache.move_to_end(key)
        return dict(_preview_cache[key])
    return None


def _preview_cache_put(key: str, value: dict) -> None:
    _preview_cache[key] = dict(value)
    _preview_cache.move_to_end(key)
    while len(_preview_cache) > _PREVIEW_CACHE_MAX:
        _preview_cache.popitem(last=False)


# Background polling -------------------------------------------------------

def _position_poll_loop() -> None:
    # Draw-stream position is emitted directly from dripfeed.feed_sm (see
    # _feed_sm_and_emit_position above) now, not sampled here. This loop just
    # watches for the pen lifting so a pending pause-at-pen-up can fire.
    while not _stop_position.is_set():
        ad = _current_ad
        if ad is not None and hasattr(ad, "pen") and hasattr(ad.pen, "phys"):
            try:
                if ad.pen.phys.z_up is True and state.pause_at_pen_up_pending():
                    state.set_pause_at_pen_up_pending(False)
                    try:
                        ad.transmit_pause_request()
                    except Exception:
                        log.exception("pen-lift pause request failed")
            except Exception:
                pass
        _stop_position.wait(_POSITION_POLL_INTERVAL_S)


def _start_position_poll() -> None:
    global _position_thread
    _stop_position.clear()
    _position_thread = threading.Thread(target=_position_poll_loop, daemon=True)
    _position_thread.start()


def _stop_position_poll() -> None:
    global _position_thread
    _stop_position.set()
    t = _position_thread
    if t is not None and t.is_alive() and threading.current_thread() is not t:
        t.join(timeout=1.0)
    _position_thread = None
    state.set_pause_at_pen_up_pending(False)


# Pen-change pauses (awaiting_pen_change) are deliberately excluded: they
# only resume via the UI/API Continue action, never the physical button, so
# the user has a chance to calibrate / jog the pen / nudge the origin first.
_BUTTON_ACTIVE_STATUSES = ("paused",)


def _button_poll_loop(job_id: str) -> None:
    port = None
    pressed_status: str | None = None
    try:
        port = ebb_serial.openPort()
        if port is None:
            return
        try:
            ebb_motion.QueryPRGButton(port, verbose=False)
        except Exception:
            return
        while not _stop_polling.is_set():
            job = state.get_job(job_id)
            if job is None or job["status"] not in _BUTTON_ACTIVE_STATUSES:
                return
            try:
                response = ebb_motion.QueryPRGButton(port, verbose=False)
            except Exception:
                break
            if response and str(response).strip().startswith("1"):
                pressed_status = job["status"]
                break
            _stop_polling.wait(_BUTTON_POLL_INTERVAL_S)
    finally:
        if port is not None:
            try:
                ebb_serial.closePort(port)
            except Exception:
                pass

    if pressed_status is None:
        return
    job = state.get_job(job_id)
    if job is None or job["status"] != pressed_status:
        return
    if pressed_status == "paused":
        threading.Thread(target=_safe_resume, daemon=True).start()


def _safe_resume() -> None:
    try:
        resume_active()
    except Exception:
        log.exception("auto-resume via button press failed")


def _start_button_poll(job_id: str) -> None:
    global _poll_thread
    _stop_polling.clear()
    _poll_thread = threading.Thread(target=_button_poll_loop, args=(job_id,), daemon=True)
    _poll_thread.start()


def _stop_button_poll() -> None:
    global _poll_thread
    _stop_polling.set()
    t = _poll_thread
    if t is not None and t.is_alive() and threading.current_thread() is not t:
        t.join(timeout=2.0)
    _poll_thread = None


# pyaxidraw wrappers -------------------------------------------------------

# Maps PLOTTER_MODEL to the ad.params attribute pair the driver reads for
# real travel bounds (see AxiDraw.update_options()). Models not listed (1, 8,
# and anything unrecognized) fall back to x/y_travel_default. Only used to
# find the slot _apply_bed_size overwrites with the active machine's bed —
# which is also why the model number itself has no effect on a plot: whichever
# slot it selects is the one that gets replaced.
_MODEL_TRAVEL_PARAMS = {
    2: ("x_travel_V3A3", "y_travel_V3A3"),
    3: ("x_travel_V3XLX", "y_travel_V3XLX"),
    4: ("x_travel_MiniKit", "y_travel_MiniKit"),
    5: ("x_travel_SEA1", "y_travel_SEA1"),
    6: ("x_travel_SEA2", "y_travel_SEA2"),
    7: ("x_travel_V3B6", "y_travel_V3B6"),
}


def machine_bounds_mm() -> tuple[float, float]:
    """The working area the carriage can actually reach, in mm: the active
    machine profile's bed, taken at face value.

    The profile is believed in both directions, including past the travel of
    whichever AxiDraw model happens to be configured. Every stock AxiDraw is
    landscape — the long axis is X — so measuring a machine against the model
    table amputates any build of a different shape: a portrait machine gets
    cut off at the model's short axis, and everything past it is dropped at
    plot time with nothing but the paper-too-big warning to explain why. The
    profile describes the user's own machine, so an over-stated bed lets the
    carriage be driven into its end stops; that number is theirs to get right,
    and no table can second-guess it.

    This is the single answer every bounds question has to use: the driver's
    clip limits (_apply_bed_size), the jog/nudge guards, and the card's
    paper-too-big warning.
    """
    machine = config.active_machine()
    return machine["width_mm"], machine["height_mm"]


def _carriage_on_bed_mm() -> tuple[float, float]:
    """Where the carriage stands in real bed coordinates, in motor space.

    Both position values are measured from the declared origin, which is also
    the bed's own zero (see set_origin), so placing the carriage on the bed is
    just the idle Move offset plus any pen-change nudge standing on top of it.

    Both are true/physical mm (see _jog_carriage), so on a skewed machine the
    position the driver actually reaches isn't their raw sum — run it through
    the same correction _jog_carriage applies, or the answer describes a place
    the driver was never asked for.
    """
    manual_x, manual_y = state.manual_origin_offset()
    nudge_x, nudge_y = state.origin_nudge()
    machine = config.active_machine()
    return axis_skew.skew_delta(
        manual_x + nudge_x, manual_y + nudge_y,
        machine["skew_deg"], machine.get("skew_true_axis", "x"))


def _bed_travel_params() -> tuple[str, str, float, float]:
    """The two driver params that carry travel bounds for the configured
    model, plus the active machine's bed in inches — everything needed to
    clip an AxiDraw to the real machine.

    Split out of _apply_bed_size because the preview subprocess needs the
    same figures but can't import this module (it runs as a bare script, with
    no package context). Resolving the model mapping here keeps
    _MODEL_TRAVEL_PARAMS as the single place that knows it.
    """
    x_attr, y_attr = _MODEL_TRAVEL_PARAMS.get(
        config.PLOTTER_MODEL, ("x_travel_default", "y_travel_default"))
    bed_x_mm, bed_y_mm = machine_bounds_mm()
    return x_attr, y_attr, bed_x_mm / 25.4, bed_y_mm / 25.4


def _apply_bed_size(ad: axidraw.AxiDraw) -> None:
    """Make machine_bounds_mm() a real travel-bounds limit: override the
    driver's own per-model params.x_travel_*/y_travel_* (read by
    AxiDraw.update_options() to build self.bounds, which clips out-of-bounds
    pen-down moves).

    The whole bed, measured from wherever the carriage is standing — which is
    what the carriage-moving callers (_jog_carriage) want, since each one
    re-seeds the driver's position trackers itself before moving.
    _apply_plot_bounds is the version for a plot.
    """
    x_attr, y_attr, bed_x_in, bed_y_in = _bed_travel_params()
    setattr(ad.params, x_attr, bed_x_in)
    setattr(ad.params, y_attr, bed_y_in)


def _apply_plot_bounds(ad: axidraw.AxiDraw) -> None:
    """Bound a *plot* by the travel remaining in front of the carriage, so the
    driver's clipping lands on the real bed edge.

    connect() seeds the driver's position trackers at (0, 0), which is also its
    bounds minimum, so left at the full bed the driver believes it has a whole
    bed of travel starting from wherever the carriage happens to stand — with an
    outstanding jog of 50 mm it would drive 50 mm past the real far rail without
    noticing. Subtracting the carriage's own position is what closes that gap.

    A backstop, not the front line: the jog/nudge far-edge guards refuse a
    position past the bed outright, and _run_job's pre-flight fails a job whose
    leftover jog would push ink off the bed (see _delta_correction_mm). This is
    what still clips a plot cleanly at the rail if one slips through both.

    Clamped at both ends. Zero is the floor: a carriage parked outside the bed
    leaves nothing to plot into, and a negative travel bound would turn the
    driver's own bounds arithmetic into nonsense instead of clipping
    everything. The full bed is the ceiling: a position that comes out negative
    means the carriage is believed to sit behind the machine's own corner,
    which is a broken assumption about the origin rather than real travel to
    hand out, and granting extra reach on the strength of it is the one
    direction this must never round.
    """
    x_attr, y_attr, bed_x_in, bed_y_in = _bed_travel_params()
    motor_x, motor_y = _carriage_on_bed_mm()
    setattr(ad.params, x_attr, max(0.0, bed_x_in - max(0.0, motor_x) / 25.4))
    setattr(ad.params, y_attr, max(0.0, bed_y_in - max(0.0, motor_y) / 25.4))


def _apply_skew_bounds(ad: "_LiveAdjustAxiDraw") -> None:
    """On a skewed machine, clip a plot at the bed rather than at the paper.

    The correction shears the drawing in motor space, so a design that fills
    the paper is commanded a few mm past its edge — past the far edge on one
    side, behind the driver's zero on the other. That is room the user leaves
    on purpose (paper_origin), and it is still bed, so the driver is given all
    of it: no cut at the page size, and a bounds minimum reaching back to the
    bed's own edge behind the carriage. What the design itself puts past the
    paper was already cut away before the correction (_run_crop_to_paper), so
    the page-edge cut has nothing left to do.

    At zero skew nothing changes: the driver cuts at the page, and its zero is
    the minimum, exactly as before. clip_to_page is written either way, since
    ad.params is the driver's config *module*, shared by every instance — left
    alone, one skewed plot would switch the page cut off for all later ones.
    """
    ad.params.clip_to_page = not _skew_active()
    if not _skew_active():
        return
    motor_x, motor_y = _carriage_on_bed_mm()
    ad.plotoro_bounds_min = (-max(0.0, motor_x) / 25.4, -max(0.0, motor_y) / 25.4)


# pyaxidraw's single `accel` option scales the pen-down (params.accel_rate) and
# pen-up (params.accel_rate_pu) acceleration rates together, so a separate
# pen-up acceleration has to drive accel_rate_pu directly. Writing
# _ACCEL_RATE_PU_BASE * accel_penup / accel makes the effective pen-up
# acceleration (accel_rate_pu * accel / 100, per axidrawinternal/motion.py)
# come out at _ACCEL_RATE_PU_BASE * accel_penup / 100 — independent of the
# pen-down value, and identical to stock when accel_penup == accel. The base is
# pyaxidraw's own default (axidraw_conf.py: accel_rate_pu = 60.0).
_ACCEL_RATE_PU_BASE = 60.0


def _accel_rate_pu(accel: int, accel_penup: int) -> float:
    return _ACCEL_RATE_PU_BASE * accel_penup / max(1, accel)


# Every job-control field a layer can override — via the legacy 3-field API
# override (ApiLayer.speed_pendown/penup/acceleration) or a full 10-field
# override materialized by picking a Pen from the layer panel's dropdown
# (static/app.js applyPenToLayer, config.PENS). _build_stages bakes only the
# keys a layer actually overrides onto its stage (never a job fallback — see
# _run_staged_loop_impl for why); _run_stage/_run_preview read every one of
# these straight off the job record, which is seeded from the entering
# stage's own overrides exactly once, at the start of that stage.
_JOB_CONTROL_KEYS = ("speed_pendown", "speed_penup", "acceleration",
                     "acceleration_penup", "cornering", "pen_pos_up", "pen_pos_down",
                     "pen_rate_lower", "pen_rate_raise", "pen_delay_down", "pen_delay_up")


def _stage_overrides(sel: dict) -> dict:
    """One layer's own job-control overrides, present only for the keys it
    actually sets. No job fallback: a stage dict only ever needs to carry a
    *delta* from the job's current values, not a fully-resolved copy of them
    — see _run_staged_loop_impl."""
    return {k: sel[k] for k in _JOB_CONTROL_KEYS if k in sel}


class _LiveAdjustAxiDraw(axidraw.AxiDraw):
    """AxiDraw subclass that applies pending live speed/pen-height changes at
    the same per-segment checkpoint the driver already uses for pause
    handling — see _apply_pending_live_settings."""

    # Travel behind the carriage, in inches, as a negative bounds minimum. The
    # driver's own minimum is wherever the carriage stood when it connected;
    # see _apply_skew_bounds for when that is not the bed's edge.
    plotoro_bounds_min: tuple[float, float] | None = None

    def pause_check(self):
        _apply_pending_live_settings(self)
        return super().pause_check()

    def update_options(self):
        super().update_options()
        if self.plotoro_bounds_min is not None:
            self.bounds[0] = [self.plotoro_bounds_min[0] - 1e-9,
                              self.plotoro_bounds_min[1] - 1e-9]

    def plot_polyline(self, vertex_list):
        """The stock method, truncating at the bounds minimum instead of the
        literal 0 it hard-codes — the one place the driver ignores
        self.bounds[0]. Only taken when that minimum was moved; otherwise the
        stock method runs untouched. tests/test_skew_bounds.py drives a real
        plot through it, so a driver update that changes this shows up there.
        """
        if self.plotoro_bounds_min is None:
            return super().plot_polyline(vertex_list)
        if self.plot_status.stopped or not vertex_list or len(vertex_list) < 2:
            return
        self.pen.pen_raise(self)
        for vertex in vertex_list:
            vertex[0] = min(max(vertex[0], self.bounds[0][0]), self.bounds[1][0])
            vertex[1] = min(max(vertex[1], self.bounds[0][1]), self.bounds[1][1])
        self.go_to_position(vertex_list[0][0], vertex_list[0][1])
        the_trajectory = motion.trajectory(self, vertex_list)
        dripfeed.feed(self, the_trajectory[0])


def _apply_pending_live_settings(ad: axidraw.AxiDraw) -> None:
    global _pending_live_settings
    with _live_settings_lock:
        pending = _pending_live_settings
        _pending_live_settings = None
    if not pending:
        return
    speed_changed = False
    if "speed_pendown" in pending:
        ad.options.speed_pendown = pending["speed_pendown"]
        speed_changed = True
    if "speed_penup" in pending:
        ad.options.speed_penup = pending["speed_penup"]
        speed_changed = True
    if "acceleration" in pending:
        ad.options.accel = pending["acceleration"]  # read fresh per segment already
    if speed_changed:
        try:
            ad.enable_motors()
        except Exception:
            log.exception("live settings: enable_motors failed")
    pen_changed = False
    if "pen_pos_up" in pending:
        ad.options.pen_pos_up = pending["pen_pos_up"]
        pen_changed = True
    if "pen_pos_down" in pending:
        ad.options.pen_pos_down = pending["pen_pos_down"]
        pen_changed = True
    if "pen_rate_lower" in pending:
        ad.options.pen_rate_lower = pending["pen_rate_lower"]
        pen_changed = True
    if "pen_rate_raise" in pending:
        ad.options.pen_rate_raise = pending["pen_rate_raise"]
        pen_changed = True
    if pen_changed:
        try:
            ad.pen.servo_init(ad)
        except Exception:
            log.exception("live settings: servo_init failed")
    if "pen_delay_down" in pending:
        ad.options.pen_delay_down = pending["pen_delay_down"]
    if "pen_delay_up" in pending:
        ad.options.pen_delay_up = pending["pen_delay_up"]
    # cornering and accel_rate_pu are ad.params. pyaxidraw plans each path's
    # trajectory just before feeding it (plot_polyline -> motion.trajectory,
    # compute_segment for pen-up travel) and reads both fresh each time, so
    # like the speeds they bite from the next path.
    if "cornering" in pending:
        ad.params.cornering = pending["cornering"]
    if "acceleration_penup" in pending or "acceleration" in pending:
        if "acceleration_penup" in pending:
            ad.plotoro_accel_penup = pending["acceleration_penup"]
        ad.params.accel_rate_pu = _accel_rate_pu(
            ad.options.accel, getattr(ad, "plotoro_accel_penup", ad.options.accel))


def _run_stage(current_svg: Path, mode: str, job: dict) -> tuple[int, str]:
    global _current_ad, _current_skew
    ad = _LiveAdjustAxiDraw()
    try:
        ad.plot_setup(str(current_svg))
        ad.options.mode = mode
        ad.options.model = config.PLOTTER_MODEL
        # pyaxidraw has its own independent auto-rotate (on by default, rotates
        # 90 deg CCW whenever the doc is taller than wide) layered on top of
        # whatever orientation transform_to_paper() already baked into the SVG
        # — left enabled, it silently re-rotates an already-correctly-oriented
        # portrait plot, so the preview (which only knows about our own
        # rotation) and the physical plot disagree. We always hand pyaxidraw a
        # document that's already in its final orientation, so disable this.
        ad.options.no_rotate = True
        _apply_plot_bounds(ad)
        _apply_skew_bounds(ad)
        skew_machine = config.active_machine()
        _current_skew = (skew_machine["skew_deg"], skew_machine.get("skew_true_axis", "x"),
                         job["paper_width_mm"], job["paper_height_mm"], _run_absorb_scale)
        # Every job-control field (_JOB_CONTROL_KEYS) is read straight off the
        # job record: _run_staged_loop_impl seeds it, once, from the entering
        # stage's own overrides (if any) before calling this, so job already
        # holds the resolved values for whichever stage is running — and for
        # a stage-less call like the calibration side-plot, job's own values
        # are exactly what should apply.
        ad.options.speed_pendown = job["speed_pendown"]
        ad.options.speed_penup = job["speed_penup"]
        accel = job["acceleration"]
        ad.options.accel = accel
        ad.options.pen_pos_up = job.get("pen_pos_up", config.PEN_POS_UP_DEFAULT)
        ad.options.pen_pos_down = job.get("pen_pos_down", config.PEN_POS_DOWN_DEFAULT)
        # Corner / pen-timing knobs (see config.py). cornering and accel_rate_pu
        # are ad.params like the travel bounds above; pen_rate_* / pen_delay_*
        # are ad.options. A job record from before these fields existed falls
        # back to the current global default — a stock plot is unchanged.
        # acceleration_penup falls back to the job's own acceleration so an old
        # job's pen-up ramps stay exactly as they were.
        accel_penup = job.get("acceleration_penup", accel)
        ad.plotoro_accel_penup = accel_penup
        ad.params.accel_rate_pu = _accel_rate_pu(accel, accel_penup)
        ad.params.cornering = job.get("cornering", config.CORNERING_DEFAULT)
        ad.options.pen_rate_lower = job.get("pen_rate_lower", config.PEN_RATE_LOWER_DEFAULT)
        ad.options.pen_rate_raise = job.get("pen_rate_raise", config.PEN_RATE_RAISE_DEFAULT)
        ad.options.pen_delay_down = job.get("pen_delay_down", config.PEN_DELAY_DOWN_DEFAULT)
        ad.options.pen_delay_up = job.get("pen_delay_up", config.PEN_DELAY_UP_DEFAULT)
        _current_ad = ad
        _start_position_poll()
        output_svg = ad.plot_run(output=True)
        return ad.plot_status.stopped, output_svg
    finally:
        _stop_position_poll()
        # plot_run returns once the last moves are *sent*; the EBB is still
        # working through its queue — typically the pen-up travel home. Wait
        # it out on this session, so whatever comes next (the pause's raise to
        # the default height, a park, the motors cut) starts with the carriage
        # where it ended up, not partway back. Best effort; a no-op on
        # firmware older than 2.6.2.
        try:
            serial_utils.exhaust_queue(ad)
        except Exception:
            pass
        try:
            ad.disconnect()
        except Exception:
            pass
        _current_ad = None
        _current_skew = None


def _run_preview(preview_svg_path: Path, job: dict,
                 cancel_event: threading.Event | None = None) -> dict | None:
    global _preview_proc
    runner = _PREVIEW_RUNNER
    x_attr, y_attr, bed_x_in, bed_y_in = _bed_travel_params()
    # Measure the whole drawing, even the part that will not fit.
    #
    # The driver clips pen-down moves to the travel bounds, and clipped moves
    # are simply absent from its totals. Handing it the real bed therefore made
    # the estimate describe the clip rather than the artwork: a 1313x928mm
    # drawing on a 297x420mm bed came back as "0 metres, 0 seconds, 0 pen
    # lifts" for what is really 152 metres and close to three hours. A figure
    # of zero for a drawing full of ink reads as a broken app, and it hid the
    # thing actually worth knowing.
    #
    # So the envelope is widened to hold the page when the page is larger. Note
    # what this does *not* change: whenever the artwork fits the machine — the
    # normal case — max(bed, page) is the bed, and the estimate is identical to
    # before. It only diverges when the plot was going to be clipped anyway,
    # and there the honest number is the one describing the work. That the plot
    # will be cut short is real and separate, and is what the machine-bounds
    # warning on the card is for.
    bed_x_in = max(bed_x_in, job["paper_width_mm"] / 25.4)
    bed_y_in = max(bed_y_in, job["paper_height_mm"] / 25.4)
    # Everything else mirrors _run_stage exactly: the estimate is only
    # meaningful if it measures the same plot at the same speeds and the same
    # orientation (see no_rotate in the runner).
    options = {
        "model": config.PLOTTER_MODEL,
        "speed_pendown": job["speed_pendown"],
        "speed_penup": job["speed_penup"],
        "acceleration": job["acceleration"],
        # pen-timing knobs shift pen-lift time; accel_rate_pu shifts pen-up
        # travel time. cornering barely moves the estimate but is passed for
        # exactness. Old job records fall back the same way _run_stage does.
        "accel_rate_pu": _accel_rate_pu(job["acceleration"],
                                        job.get("acceleration_penup", job["acceleration"])),
        "cornering": job.get("cornering", config.CORNERING_DEFAULT),
        "pen_rate_lower": job.get("pen_rate_lower", config.PEN_RATE_LOWER_DEFAULT),
        "pen_rate_raise": job.get("pen_rate_raise", config.PEN_RATE_RAISE_DEFAULT),
        "pen_delay_down": job.get("pen_delay_down", config.PEN_DELAY_DOWN_DEFAULT),
        "pen_delay_up": job.get("pen_delay_up", config.PEN_DELAY_UP_DEFAULT),
        # The servo's travel time is computed from the distance between the two
        # heights, and it is spent on every lift and every lower. Left at the
        # driver's 60/30 while a pen ran at 45/34, it overstated a 45,000-lift
        # drawing by 30% — two hours on a six-hour plot.
        "pen_pos_up": job.get("pen_pos_up", config.PEN_POS_UP_DEFAULT),
        "pen_pos_down": job.get("pen_pos_down", config.PEN_POS_DOWN_DEFAULT),
        "travel_params": [x_attr, y_attr],
        "travel_in": [bed_x_in, bed_y_in],
    }
    args = [sys.executable, str(runner), str(preview_svg_path), json.dumps(options)]
    with _preview_lock:
        proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        _preview_proc = proc
        # One watcher for both jobs. It already had to poll for cancellation, so
        # reading VmRSS on the same tick costs a file read every 200ms and gives
        # the memory bound somewhere to live -- see PREVIEW_RSS_LIMIT_MB for why
        # the bound is measured rather than predicted from the document.
        too_heavy = threading.Event()
        peak_mb = 0.0

        def _watch() -> None:
            nonlocal peak_mb
            while True:
                if proc.poll() is not None:
                    return
                rss = _proc_rss_mb(proc.pid)
                if rss > peak_mb:
                    peak_mb = rss
                if rss > PREVIEW_RSS_LIMIT_MB:
                    too_heavy.set()
                    log.warning("preview: killing subprocess at %.0fMB (limit %dMB)",
                                rss, PREVIEW_RSS_LIMIT_MB)
                    try:
                        proc.kill()  # kill, not terminate: it is why we are here
                    except Exception:
                        pass
                    return
                if cancel_event is not None and cancel_event.is_set():
                    if proc.poll() is None:
                        try:
                            proc.terminate()
                        except Exception:
                            pass
                    return
                time.sleep(0.2)

        watcher = threading.Thread(target=_watch, daemon=True)
        watcher.start()
        try:
            stdout, stderr = proc.communicate()
        finally:
            _preview_proc = None

    if too_heavy.is_set():
        raise DrawingTooComplex(peak_mb)

    if proc.returncode != 0:
        log.warning("preview subprocess exited rc=%s: %s", proc.returncode, stderr.strip())
        return None
    for line in reversed(stdout.strip().split("\n")):
        line = line.strip()
        if not line:
            continue
        try:
            return json.loads(line)
        except json.JSONDecodeError:
            continue
    return None


def _apply_line_order(placed: Path, job: dict, stage_id: str,
                      cancel_event: threading.Event | None = None,
                      crop: bool = False, serialize: bool = True) -> None:
    """Re-order ``placed`` — a transform_to_paper output — in place, per the job's
    line_order (see app/line_order.py). Raises if the sort failed or was killed.

    The result is kept under a name carrying a hash of the placed file, so the plot
    reuses what the plan queue already worked out instead of spending another vpype
    read on it: the two render byte-identical files for the same job. Only the newest
    is kept per job and stage, or every placement drag would leave one behind. They
    go with the drawing, under the ``{svg_id}.*`` cleanup.

    Shares _preview_proc with _run_preview, and watches cancel_event the same way,
    so a cancel during planning kills whichever of the two is running.

    ``crop`` also cuts every line at the paper edge in the same vpype read —
    see _run_crop_to_paper — and runs even with line order off.

    ``serialize=False`` is for the plot worker's own stages: it skips the
    preview lock, which the plan queue holds for minutes at a time estimating
    other ready jobs, so a stage never waits on someone else's estimate before
    the pen can move. Such a sort is killed through cancel_event alone.
    """
    global _preview_proc
    mode = job.get("line_order", "off")
    if mode == "off" and not crop:
        return
    band_mm = job.get("line_order_band_mm", 20.0)
    h = hashlib.sha1(placed.read_bytes())
    h.update(f"{mode}|{band_mm}|{crop}".encode())
    # Per job, not per drawing: two jobs made from one library drawing are
    # placed differently, and keeping only the newest file per drawing had
    # each one evicting the other's sort.
    prefix = f"{job['svg_id']}.{job.get('job_id', '')}.order{stage_id}{'c' if crop else ''}."
    ordered = placed.with_name(f"{prefix}{h.hexdigest()[:16]}.svg")
    if not ordered.exists():
        args = [sys.executable, "-m", "app.line_order",
                str(placed), str(ordered), mode, str(band_mm)] + (["crop"] if crop else [])
        with (_preview_lock if serialize else contextlib.nullcontext()):
            proc = subprocess.Popen(args, cwd=Path(__file__).parent.parent,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            if serialize:
                _preview_proc = proc
            try:
                while True:
                    try:
                        _, stderr = proc.communicate(timeout=0.2)
                        break
                    except subprocess.TimeoutExpired:
                        if cancel_event is not None and cancel_event.is_set():
                            proc.terminate()
            finally:
                if serialize:
                    _preview_proc = None
        if proc.returncode != 0:
            raise RuntimeError(f"line order failed: {stderr.strip()[-500:]}")
        for old in placed.parent.glob(f"{prefix}*.svg"):
            if old != ordered:
                old.unlink(missing_ok=True)
    shutil.copyfile(ordered, placed)


_ESTIMATE_TOTAL_KEYS = ("estimated_total_seconds", "distance_pendown_m",
                       "distance_total_m", "pen_lifts")


def _stage_controls(job: dict, stages: list[dict], first_entered: bool = False) -> list[dict]:
    """The job-control values each stage will actually run at, in order.

    Mirrors _run_staged_loop_impl's seeding: a stage entered fresh writes its
    own overrides onto the job record, and nothing takes them off again — so a
    later stage that doesn't override a key runs at whatever an earlier stage
    left there, not at the job's original value. Estimating each stage against
    the untouched job measured a different plot than the one that ran.

    ``first_entered`` is for a run already under way: the first stage given is
    the one on the machine, whose overrides were seeded when it started and
    may since have been edited live — the job's values are what it runs at.
    """
    current = {k: job[k] for k in _JOB_CONTROL_KEYS if k in job}
    out = []
    for n, stage in enumerate(stages):
        if not (first_entered and n == 0):
            current = {**current, **_stage_overrides(stage)}
        out.append(current)
    return out


def _sum_stage_estimates(stages: list[dict], estimates: list[dict]) -> dict:
    """The job's estimate from its stages' own: the totals, plus each stage's
    time — which is what the layer panel, the progress bar's layer marks and a
    mid-run re-estimate need, and which no share of the total can stand in for
    (a stippled layer is mostly pen lifts, not distance)."""
    totals = {k: sum(e.get(k) or 0 for e in estimates) for k in _ESTIMATE_TOTAL_KEYS}
    totals["stage_estimates"] = [
        {"layer_indices": list(s["layer_indices"]),
         "seconds": e.get("estimated_total_seconds") or 0.0}
        for s, e in zip(stages, estimates)]
    return totals


def _compute_stage_preview(job: dict, svg_path: Path, stage: dict, include_orphans: bool,
                           controls: dict,
                           cancel_event: threading.Event | None = None) -> dict | None:
    """One stage's own preview: filter+transform just its layers, run the
    preview subprocess at its resolved job-control values (``controls``, see
    _stage_controls), and cache the result under _stage_preview_cache_key.
    See compute_preview."""
    cache_key = _stage_preview_cache_key(svg_path, stage, job, include_orphans, controls)
    cached = _preview_cache_get(cache_key)
    if cached is not None:
        return cached

    if cancel_event is not None and cancel_event.is_set():
        return None

    stage_id = "-".join(str(i) for i in stage["layer_indices"])
    filtered = svg_path.with_name(f"{job['svg_id']}.plan{stage_id}.filt.svg")
    preview_svg = svg_path.with_name(f"{job['svg_id']}.plan{stage_id}.svg")
    try:
        svg_utils.filter_to_layers(svg_path, stage["layer_indices"], filtered,
                                   include_orphans=include_orphans)
        svg_utils.transform_to_paper(
            filtered, preview_svg,
            job["paper_width_mm"], job["paper_height_mm"],
            job["margin_top_mm"], job["margin_right_mm"],
            job["margin_bottom_mm"], job["margin_left_mm"],
            job["fit_content"],
            transform_scale=job.get("transform_scale", 1.0),
            transform_rotation_deg=job.get("transform_rotation_deg", 0.0),
            transform_offset_x_mm=job.get("transform_offset_x_mm", 0.0),
            transform_offset_y_mm=job.get("transform_offset_y_mm", 0.0),
            transform_mirror_x=job.get("transform_mirror_x", False),
            transform_mirror_y=job.get("transform_mirror_y", False),
            machine_auto_rotate=config.MACHINE_AUTO_ROTATE,
        )
        _apply_line_order(preview_svg, job, stage_id, cancel_event)
    except Exception:
        if cancel_event is not None and cancel_event.is_set():
            return None
        log.exception("compute_preview: filter/transform failed for job %s stage %s",
                      job.get("job_id"), stage_id)
        return None

    # Exactly what _run_stage reads off the job record for this stage at plot
    # time (see _stage_controls).
    effective = {**job, **controls}
    estimate = _run_preview(preview_svg, effective, cancel_event=cancel_event)
    if estimate:
        _preview_cache_put(cache_key, estimate)
    return estimate


def _cached_preview(job: dict, svg_path: Path, stages: list[dict]) -> dict | None:
    """Sum each stage's cached estimate, or None if any stage isn't cached
    yet. A pure cache-hit check — never renders or runs the preview
    subprocess — used by _run_job's fast path to tell whether the plan queue
    already finished planning this job."""
    estimates = []
    for idx, (stage, controls) in enumerate(zip(stages, _stage_controls(job, stages))):
        cached = _preview_cache_get(
            _stage_preview_cache_key(svg_path, stage, job, idx == 0, controls))
        if cached is None:
            return None
        estimates.append(cached)
    return _sum_stage_estimates(stages, estimates)


def compute_preview(job: dict, svg_path: Path,
                    cancel_event: threading.Event | None = None,
                    from_stage: int | None = None) -> dict | None:
    """Sum one preview pass per plot stage (see _build_stages) into a single
    estimate for ``job``. Returns None on failure/cancel.

    Each stage is cached independently (_stage_preview_cache_key), scoped to
    that stage's own layers and resolved job-control values — so editing one
    layer's pen/override only misses cache for the stage(s) that layer
    belongs to, and every other stage's already-computed figure is reused as
    the plan queue works through the job. Serialized (across stages, and
    across concurrent callers) via _preview_lock inside _run_preview, so the
    plan queue and the plot worker never race two preview subprocesses.

    Running one pass per stage — rather than one pass over every selected
    layer combined, which this replaces — also means each stage's own
    `plot_run` measures its own travel out from the origin and back, exactly
    like a real pause-between-layers run does (_run_staged_loop_impl): no
    "N round trips" bias to document here, unlike the single-document
    estimate this used to be.

    ``from_stage`` re-estimates a run already under way: the run's own stages
    from that index on, the first of them at the job's current (possibly
    live-edited) values — see _stage_controls. The totals then cover only
    those stages.
    """
    if from_stage is None:
        stages = _build_stages(job, svg_path)
        controls = _stage_controls(job, stages)
        first = 0
    else:
        stages = (job.get("stages") or [])[from_stage:]
        controls = _stage_controls(job, stages, first_entered=True)
        first = from_stage
    if not stages:
        return None
    estimates = []
    for n, (stage, ctl) in enumerate(zip(stages, controls)):
        if cancel_event is not None and cancel_event.is_set():
            return None
        estimate = _compute_stage_preview(job, svg_path, stage, (first + n) == 0, ctl,
                                          cancel_event=cancel_event)
        if estimate is None:
            return None
        estimates.append(estimate)
    return _sum_stage_estimates(stages, estimates)


def _manual_pen_heights() -> tuple[int, int]:
    """Pen up/down height (0-100) for a manual command — Pen Up/Down, motors,
    a jog: always the Settings default, idle or at a pen-change pause alike.
    That is the height a pen is fitted at; the job's (or its pen's) own height
    only takes over once the plot draws. The one exception is the pause's
    pen-height test (set_live_pen_heights), which exists to try the job's."""
    return config.PEN_POS_UP_DEFAULT, config.PEN_POS_DOWN_DEFAULT


def manual_pen(raise_pen: bool) -> None:
    """Raise or lower the pen outside of a plot, via the AxiDraw Python
    interactive API (no SVG / plot_run involved). Refuses while a real plot
    is actively driving the pen (_current_ad set) since only one process can
    hold the serial port."""
    if _current_ad is not None:
        raise RuntimeError("Plotter busy")
    ad = axidraw.AxiDraw()
    ad.interactive()
    ad.options.model = config.PLOTTER_MODEL
    ad.options.pen_pos_up, ad.options.pen_pos_down = _manual_pen_heights()
    if not ad.connect():
        raise RuntimeError("Could not connect to the plotter. Check that it is powered on and plugged in.")
    try:
        # Always send the command, even when the driver believes the pen is
        # already there. The EBB powers the lift servo down after ~60s idle
        # (servo_timeout), so a pen left up through a long pen change droops
        # under gravity while the board still reports it as raised. connect()
        # trusts that report (find_pen_state reads EBBLV + QueryPenUp), and
        # pen_raise/pen_lower then skip a move they think is redundant --
        # leaving the button dead in exactly the case where the pen has fallen
        # and the user is pressing it because of that. Nothing can read the
        # servo's true position, so drop the assumed one instead: None is what
        # both pen_raise and pen_lower read as "state unknown, go move it".
        ad.pen.phys.z_up = None
        ad.penup() if raise_pen else ad.pendown()
    finally:
        ad.disconnect()


def mark_pen() -> None:
    """Lower the pen once and raise it again: a dot where the tip stands, so
    at a pen-change pause the next pen can be checked against the mark the
    previous one left on the paper origin. Same conditions and heights as
    manual_pen, of which it is two calls."""
    manual_pen(raise_pen=False)
    manual_pen(raise_pen=True)


def _raise_pen_to_default() -> None:
    """At a pen-change pause, bring the pen to the default up height — the
    stage just finished left it at its own pen's — so every pen is swapped
    and fitted at the same height. Best effort: the pause stands either way."""
    try:
        manual_pen(raise_pen=True)
    except Exception:
        log.exception("could not raise the pen to the default height at the pause")


def manual_motors(enable: bool) -> None:
    """Enable or disable the XY stepper motors outside of a plot. Disabling
    lets the carriage be moved by hand (e.g. to home it manually or clear a
    jam); connect() re-enables motors as a side effect, so raise the pen
    first and only then explicitly disable, mirroring the AxiDraw driver's
    own "align" mode. Refuses while a real plot is actively driving the pen,
    same as manual_pen."""
    if _current_ad is not None:
        raise RuntimeError("Plotter busy")
    ad = axidraw.AxiDraw()
    ad.interactive()
    ad.options.model = config.PLOTTER_MODEL
    ad.options.pen_pos_up, ad.options.pen_pos_down = _manual_pen_heights()
    if not ad.connect():
        raise RuntimeError("Could not connect to the plotter. Check that it is powered on and plugged in.")
    try:
        if not enable:
            ad.penup()
            ebb_motion.sendDisableMotors(ad.plot_status.port, False)
    finally:
        ad.disconnect()


def _disable_motors_after_completion(job_id: str) -> None:
    """Cut torque to the XY steppers once a plot has finished and walked itself
    back to the origin, so they don't sit warm holding position (the job's
    disable_motors_on_complete option). Best-effort: the plot is already done,
    so a failure here is logged, never allowed to flip the job to `failed`.
    Called from _run_staged_loop's finally, after the run and any origin-nudge
    walk-back have released the serial port (_current_ad is None)."""
    try:
        manual_motors(enable=False)
    except Exception:
        log.exception("could not disable motors after job %s completed", job_id)


# Public control API -------------------------------------------------------

def _clear_side_action_state() -> None:
    """Drop every latched request for a side action from the pen-change pause.

    Each of these is set from an API/UI call alongside _continue_event and read
    back inside the pause loop, so one that is never consumed — a Calibrate that
    raced a cancel, leaving the worker already past the pause — stays set for the
    life of the process. The next job's plain Continue would then silently run a
    calibration plot nobody asked for. Cleared both when a run starts and when
    one ends, so neither a stale set nor a mid-run crash can carry a request
    across a job boundary.
    """
    global _calibration_filename
    _calibrate_event.clear()
    _calibration_filename = None


def start_plot() -> None:
    """Kick off the worker on one job if it isn't already running."""
    with _worker_lock:
        if _worker_thread is not None and _worker_thread.is_alive():
            return
        _cancel_flag.clear()
        _continue_event.clear()
        _clear_side_action_state()
        t = threading.Thread(target=_run_loop, daemon=True)
        globals()["_worker_thread"] = t
        t.start()


def pause_active() -> None:
    state.set_pause_at_pen_up_pending(False)
    if _current_ad is not None:
        _current_ad.transmit_pause_request()


def pause_at_pen_lift_active() -> None:
    """Soft pause: defer until the next pen lift, so the pen doesn't stop
    mid-stroke (which can leave a dot with pump-action pens). If the pen is
    already up when called, pauses immediately."""
    ad = _current_ad
    if ad is None:
        raise RuntimeError("No active plot")
    z_up = None
    try:
        z_up = getattr(ad.pen.phys, "z_up", None)
    except Exception:
        z_up = None
    if z_up is True:
        ad.transmit_pause_request()
        return
    state.set_pause_at_pen_up_pending(True)


def resume_active() -> None:
    job = state.active_job()
    if job is None or job["status"] != "paused":
        raise RuntimeError("No paused job to resume")

    # Live scenario: worker thread is blocked in the mid-stage pause-wait loop.
    # Flip status to plotting and it unblocks.
    if _worker_thread is not None and _worker_thread.is_alive():
        if not job.get("resume_path"):
            raise RuntimeError("No resume data")
        _stop_button_poll()
        state.update_job(job["job_id"], status="plotting", plotting_started_at=time.time())
        return

    # Post-restart scenario: no worker thread exists. Start a run — its
    # paused-first dispatch picks up this job and routes it to _resume_job,
    # which skips re-planning and jumps into the staged loop.
    start_plot()


REDRAW_MAX_MM = 2000  # fat-finger guard; the real ceiling is the start of the current stage


def redraw_recent(distance_mm: float) -> dict:
    """From a pause, rewind the resume point by ``distance_mm`` of pen-down
    travel and let the plot carry on — so the last stretch of drawing is traced
    again (a skipped line, a pen that ran dry) and the plot still finishes.

    Only valid while the job is ``paused`` with a resume SVG on disk (the state
    a Pause click or the EBB button leaves it in). The resume SVG is rewritten
    before the plot is un-paused: the worker only re-reads it once status flips
    back to plotting.
    """
    job = state.active_job()
    if job is None or job["status"] != "paused" or not job.get("resume_path"):
        raise RuntimeError("No paused job to redraw")
    removed_mm = svg_utils.rewind_resume_distance(Path(job["resume_path"]), distance_mm)
    # We're about to re-trace ground the run already banked, so the wall-clock
    # progress bar would read past 100%. Stretch its denominator by the same
    # share of the estimate the redraw covers.
    dp_mm = (job.get("distance_pendown_m") or 0.0) * 1000
    est = job.get("estimated_total_seconds")
    if dp_mm > 0 and est:
        extra = est * removed_mm / dp_mm
        state.update_job(job["job_id"],
                         progress_total_seconds=(job.get("progress_total_seconds") or 0.0) + extra)
    resume_active()
    return {"requested_mm": distance_mm, "rewound_mm": round(removed_mm, 1)}


def continue_next() -> None:
    """Continue past a pen-change pause, on to the job's next stage.

    The only kind of continue there is: a run ends with its own job, so there
    is no between-jobs pause left to accept.
    """
    job = state.active_job()
    if job and job["status"] == "awaiting_pen_change":
        _continue_event.set()
        return
    raise RuntimeError("Nothing to continue")


def _job_ink_bounds(job: dict, svg_path: Path
                    ) -> tuple[float, float, float, float] | None:
    """Where the *actual drawn geometry* of the job's selected layers lands on
    the page, in mm: (left, top, right, bottom), or None when nothing
    drawable is selected.

    The upload path already primed ink_cache for this file (see main.py), so
    this is normally a dict lookup rather than a vpype parse.

    On a cold cache it waits for ink_cache's worker rather than parsing the
    document here (see rect_for_blocking): the caller needs a real answer, but
    isn't entitled to run a minute of vpype at normal priority beside a moving
    pen. Raises if the measurement failed — an unreadable document is not the
    same answer as an empty one, and the caller treats "no ink" as "nothing to
    fit".

    Deliberately the *un-optimized* source SVG: optimize_svg only simplifies
    paths, never the extent they cover, so the two agree on everything that
    matters here and the cache is shared with the placement measurements.
    """
    layer_indices = [s["index"] for s in job["layer_selections"] if s.get("selected", True)]
    measured, cached_rect = ink_cache.rect_for_blocking(svg_path, layer_indices)
    if not measured:
        raise RuntimeError(f"Could not measure the drawing's ink ({svg_path.name})")
    return svg_utils.ink_bounds_mm(
        svg_path, layer_indices,
        job["paper_width_mm"], job["paper_height_mm"],
        job["margin_top_mm"], job["margin_right_mm"],
        job["margin_bottom_mm"], job["margin_left_mm"],
        job["fit_content"],
        transform_scale=job.get("transform_scale", 1.0),
        transform_rotation_deg=job.get("transform_rotation_deg", 0.0),
        transform_offset_x_mm=job.get("transform_offset_x_mm", 0.0),
        transform_offset_y_mm=job.get("transform_offset_y_mm", 0.0),
        transform_mirror_x=job.get("transform_mirror_x", False),
        transform_mirror_y=job.get("transform_mirror_y", False),
        machine_auto_rotate=config.MACHINE_AUTO_ROTATE,
        rect=cached_rect, rect_known=True,
    )


def _absorb_scale_for_run(job: dict) -> float:
    """The uniform scale "absorb" mode applies to everything this run plots.

    Computed once, from every selected layer's ink together, and then reused
    by each stage and by the calibration side-plots — see _run_absorb_scale
    for why it must not be recomputed per stage. 1.0 (nothing applied at all)
    unless the machine is in "absorb" mode with a real skew angle *and* the
    correction would genuinely push that ink off the page.

    Never raises: a machine that can't be measured falls back to plotting at
    the declared size, which is what "clip" mode does anyway, rather than
    failing a job over a fitting nicety.
    """
    machine = config.active_machine()
    if machine.get("skew_mode", "clip") != "absorb" or not machine["skew_deg"]:
        return 1.0
    try:
        ink_bounds = _job_ink_bounds(job, _uploads() / f"{job['svg_id']}.svg")
    except Exception:
        log.exception("absorb: could not measure ink for job %s; plotting at declared size",
                      job["job_id"])
        return 1.0
    return axis_skew.absorb_scale(
        machine["skew_deg"], machine.get("skew_true_axis", "x"), ink_bounds,
        job["paper_width_mm"], job["paper_height_mm"])


def _skew_active() -> bool:
    return abs(config.active_machine()["skew_deg"]) >= 1e-9


def _overhangs_paper(ink: tuple[float, float, float, float] | None, job: dict) -> bool:
    """Does this page-space ink reach past the paper? On a skewed machine that
    part has to be cut away before the correction, since the driver no longer
    cuts at the page edge there (see _run_stage)."""
    if ink is None:
        return False
    left, top, right, bottom = ink
    return (left < -1e-6 or top < -1e-6 or right > job["paper_width_mm"] + 1e-6
            or bottom > job["paper_height_mm"] + 1e-6)


def _crop_to_paper(job: dict, ink: tuple[float, float, float, float] | None) -> bool:
    return _skew_active() and _overhangs_paper(ink, job)


def _skew_off_bed_mm(job: dict, ink: tuple[float, float, float, float] | None,
                     scale: float) -> tuple[float, float] | None:
    """How far the plot would run off the bed, as the (dx, dy) that would bring
    it back on, or None when it all lands on the bed.

    The ink is cut at the paper first — anything the design itself puts past
    the paper is clipped, never plotted — then put through the skew
    correction (and absorb's ``scale``) and placed from where the carriage
    stands. What the correction alone pushes past the paper is still on the
    bed and gets drawn; only what would leave the bed is refused. Measured
    from the ink's bounding box, so it can be a little cautious for a design
    with no ink in a corner — by at most ink height x tan(skew).
    """
    if ink is None:
        return None
    pw, ph = job["paper_width_mm"], job["paper_height_mm"]
    left, top = max(0.0, ink[0]), max(0.0, ink[1])
    right, bottom = min(pw, ink[2]), min(ph, ink[3])
    if left > right or top > bottom:
        return None  # nothing left on the paper to draw
    machine = config.active_machine()
    m_left, m_top, m_right, m_bottom = axis_skew.motor_bounds(
        (left, top, right, bottom), machine["skew_deg"],
        machine.get("skew_true_axis", "x"), pw, ph, scale)
    carriage_x, carriage_y = _carriage_on_bed_mm()
    bed_w, bed_h = machine_bounds_mm()

    def axis(lo: float, hi: float, bed: float) -> float:
        if lo < -0.01:
            return -lo
        if hi > bed + 0.01:
            return bed - hi
        return 0.0

    dx = axis(m_left + carriage_x, m_right + carriage_x, bed_w)
    dy = axis(m_top + carriage_y, m_bottom + carriage_y, bed_h)
    return None if dx == 0.0 and dy == 0.0 else (dx, dy)


def _calibration_file_ink(job: dict, src: Path) -> tuple[float, float, float, float] | None:
    """Where a calibration-library file lands on the job's page — placed the
    way _run_calibration_file_phase places it. The files are a few marks, so
    measuring one fresh is cheap."""
    indices = [layer["index"] for layer in svg_utils.parse_layers(src)["layers"]]
    return svg_utils.ink_bounds_mm(
        src, indices,
        job["paper_width_mm"], job["paper_height_mm"],
        job["margin_top_mm"], job["margin_right_mm"],
        job["margin_bottom_mm"], job["margin_left_mm"],
        True,
        transform_scale=job.get("transform_scale", 1.0),
        transform_rotation_deg=job.get("transform_rotation_deg", 0.0),
        transform_offset_x_mm=job.get("transform_offset_x_mm", 0.0),
        transform_offset_y_mm=job.get("transform_offset_y_mm", 0.0),
        transform_mirror_x=job.get("transform_mirror_x", False),
        transform_mirror_y=job.get("transform_mirror_y", False),
        machine_auto_rotate="portrait",
    )


def _calibration_layers_ink(job: dict) -> tuple[float, float, float, float] | None:
    cal = [{"index": s["index"]} for s in (job.get("layer_selections") or [])
           if s.get("type") == "calibration"]
    return _job_ink_bounds({**job, "layer_selections": cal},
                           _uploads() / f"{job['svg_id']}.svg")


def _refuse_side_plot_off_bed(job: dict, ink) -> None:
    """A calibration side-plot that would leave the bed is refused before it
    starts, the same rule a job's own plot follows."""
    off = _skew_off_bed_mm(job, ink, _run_absorb_scale)
    if off is not None:
        raise RuntimeError(
            "This calibration plot would run off the bed — move it by "
            f"({off[0]:+.1f}, {off[1]:+.1f}) mm. Nothing was plotted.")


def _crop_to_paper_for_run(job: dict) -> bool:
    """Whether this run's stages need cutting at the paper (see _crop_to_paper),
    from every selected layer's ink together. Never raises: ink that can't be
    measured on a skewed machine is cut anyway — slower, never wrong."""
    if not _skew_active():
        return False
    try:
        return _crop_to_paper(job, _job_ink_bounds(job, _uploads() / f"{job['svg_id']}.svg"))
    except Exception:
        log.exception("could not measure ink for job %s; cutting at the paper",
                      job["job_id"])
        return True


def _delta_correction_mm(job: dict, svg_path: Path,
                         dx_mm: float, dy_mm: float) -> tuple[float, float] | None:
    """How far a delta on top of the job's own placement (a manual jog and/or
    an origin nudge) needs to move, on top of what it already is, so it's no
    *worse* than the job's own placement alone (delta = 0). Returns
    (correction_dx, correction_dy) — add these to the current delta — or
    None if the delta isn't making things worse than the design's own
    baseline already was.

    The bound is the *bed*, not the page. Running off the paper but still on
    the bed is a crop pyaxidraw has always handled and the preview already
    shows — a deliberate choice, never blocked here. Only a delta that pushes
    the artwork's ink *further* past the bed's own edge than the baseline
    already was is worth stopping for, since the delta itself is invisible in
    the preview (a manual jog moves the physical carriage; an origin nudge is
    dialed in blind between layers) — the user has no way to see it coming.
    Comparing against the baseline's own overflow (rather than demanding a
    perfect fit) is what keeps an already-overhanging design from being blocked
    by a zero, or even a corrective, delta.

    The ink is measured on the page (see svg_utils.ink_bounds_mm), which lands
    on the bed at the declared origin — and that is the bed's own zero (see
    set_origin), so page coordinates are already bed coordinates here. Uses the
    *un-optimized* source SVG: optimize_svg only simplifies paths, it never
    changes the actual drawn extent in any way that would matter here."""
    ink_bounds = _job_ink_bounds(job, svg_path)
    if ink_bounds is None:
        return None  # nothing drawable selected — nothing to protect
    base_left, base_top, base_right, base_bottom = ink_bounds
    bed_w_mm, bed_h_mm = machine_bounds_mm()

    def axis_correction(base_min: float, base_max: float, bed_max: float, delta: float) -> float:
        base_neg = max(0.0, -base_min)
        base_pos = max(0.0, base_max - bed_max)
        cur_neg = max(0.0, -(base_min + delta))
        cur_pos = max(0.0, (base_max + delta) - bed_max)
        if cur_neg > base_neg + 1e-6:
            return (-base_min - base_neg) - delta
        if cur_pos > base_pos + 1e-6:
            return (bed_max + base_pos - base_max) - delta
        return 0.0

    corr_x = axis_correction(base_left, base_right, bed_w_mm, dx_mm)
    corr_y = axis_correction(base_top, base_bottom, bed_h_mm, dy_mm)
    if corr_x == 0.0 and corr_y == 0.0:
        return None
    return corr_x, corr_y


def _move_fits_bed(dx_mm: float, dy_mm: float) -> bool:
    """Is this single move short enough for the driver to carry out in full?

    Not a question about where the carriage is. _jog_carriage re-seeds the
    driver's position tracker at the far end of the travel before every move,
    so the whole bed length is always available in the direction of travel and
    absolute position never reaches the driver at all — which is what lets a
    jog run below the app's own zero even though the driver's bounds start
    there.

    What does not fit is a move longer than the bed itself. ad.move() clips
    the motion at the bounds but still records the *unclipped* target as the
    new position, so the app would go on believing a displacement the carriage
    never made — leaving the readout, the bed warning, the plot's own clip
    bounds and Return to Origin all measuring from a place the pen is not. Nothing else bounded
    this: the far-edge guards below are absolute, and below the origin there
    was only a confirmation, so any distance at all could be entered there.

    Measured on the motor-space delta _jog_carriage will actually send (see
    axis_skew.skew_delta), not the true/physical one this function is called
    with — on a skewed machine those differ, and it's the motor-space one
    the driver clips against.
    """
    machine = config.active_machine()
    motor_dx, motor_dy = axis_skew.skew_delta(
        dx_mm, dy_mm, machine["skew_deg"], machine.get("skew_true_axis", "x"))
    bed_w_mm, bed_h_mm = machine_bounds_mm()
    return abs(motor_dx) <= bed_w_mm and abs(motor_dy) <= bed_h_mm


def _claim_idle_machine() -> None:
    """Refuse unless the machine is idle — and, held under _worker_lock, keep
    it that way for the length of the caller's hardware operation.

    Checking state alone left a window: start_plot returns as soon as the
    worker thread is spawned, and the thread only publishes a status once it
    has already picked a job up, so a jog starting in between would have the
    serial port open when the plot tried to claim it. start_plot takes this
    same lock before spawning, so holding it across the move closes that.
    """
    t = _worker_thread
    if (t is not None and t.is_alive()) or state.snapshot()["status"] != "idle":
        raise RuntimeError("Manual jog only available while idle")
    if _current_ad is not None:
        raise RuntimeError("Plotter busy")


def _jog_carriage(dx_mm: float, dy_mm: float) -> None:
    """Physically move the carriage by true/physical (dx_mm, dy_mm), pen up,
    relative to wherever it currently is.

    On a machine with a nonzero axis-skew angle, the raw motor command that
    lands the pen (dx_mm, dy_mm) away isn't (dx_mm, dy_mm) itself — the two
    axes aren't perfectly perpendicular, so a move with any component along
    the "wrong" axis physically drifts along the other one too. Plotted
    artwork already gets this correction (axis_skew.apply_axis_skew); every
    caller here (nudge_origin, _undo_origin_nudge, manual_jog,
    manual_jog_home) needs the same correction, or each jog/nudge silently
    lands slightly off, drifting the carriage's true position away from what
    the app's own (uncorrected) bookkeeping believes — bit by bit, until the
    carriage runs into a real end stop the bookkeeping never saw coming.

    connect() resets the driver's position trackers to (0, 0) — which is also
    its software travel-bounds *minimum* — and ad.move() clips any move whose
    target falls outside those bounds while still recording the unclipped
    target as the new position. Seeding from the bounds minimum therefore makes
    every negative move a silent no-op; seeding from the centre (what this used
    to do) silently truncates anything longer than half the bed while the app
    goes on reporting the full distance in the jog readout and the preview
    overlay.

    So park each axis at the end of the bounds the move travels *away* from
    — using the corrected motor-space direction, since that's what's actually
    commanded — that leaves the entire bed length available, and since the
    guards already keep the accumulated offset inside the bed, nothing can be
    clipped. `pen.turtle` (the target/bounds tracker) and `pen.phys` (what the
    actual hardware move is computed from) are separate and must be seeded
    together, or the carriage jumps to the seeded point instead of moving
    relative to where it really is.
    """
    machine = config.active_machine()
    motor_dx, motor_dy = axis_skew.skew_delta(
        dx_mm, dy_mm, machine["skew_deg"], machine.get("skew_true_axis", "x"))
    ad = axidraw.AxiDraw()
    ad.interactive()
    ad.options.model = config.PLOTTER_MODEL
    ad.options.units = 2  # millimeters
    ad.options.pen_pos_up, ad.options.pen_pos_down = _manual_pen_heights()
    _apply_bed_size(ad)
    if not ad.connect():
        raise RuntimeError("Could not connect to the plotter. Check that it is powered on and plugged in.")
    _suppress_position_emit.active = True
    try:
        ad.pen.turtle.xpos = ad.pen.phys.xpos = (
            ad.bounds[0][0] if motor_dx >= 0 else ad.bounds[1][0])
        ad.pen.turtle.ypos = ad.pen.phys.ypos = (
            ad.bounds[0][1] if motor_dy >= 0 else ad.bounds[1][1])
        ad.move(motor_dx, motor_dy)
    finally:
        _suppress_position_emit.active = False
        # A disconnect() failure here does not mean the move above failed —
        # it already happened. Swallowed the same way _run_stage's teardown
        # does, so callers (nudge_origin/_undo_origin_nudge/manual_jog) only
        # ever see an exception from this function when the carriage really
        # didn't move, and don't mistake a clean teardown failure for one.
        try:
            ad.disconnect()
        except Exception:
            pass


# Held across every change to the run's origin nudge: read, guard, move,
# record. Two nudges let through together both read the same starting value,
# both move the carriage, and only one is recorded — two quick clicks moved it
# 0.2 mm and stored 0.1, and the walk-back at the end of the run then left the
# carriage off by the difference. FastAPI runs these routes in a thread pool,
# so nothing else serializes them.
_nudge_lock = threading.Lock()


def nudge_origin(dx_mm: float, dy_mm: float, confirm_below_origin: bool = False) -> None:
    """One nudge at a time — see _nudge_lock and _nudge_origin."""
    with _nudge_lock:
        _nudge_origin(dx_mm, dy_mm, confirm_below_origin)


def _nudge_origin(dx_mm: float, dy_mm: float, confirm_below_origin: bool) -> None:
    """Shift the origin of the remaining (not-yet-plotted) stages by a small
    delta, to compensate for paper drift between layers during a pen-change
    pause. Belongs to this run only: never written back to the job record,
    and walked back off the carriage when the run ends (see
    _undo_origin_nudge).

    Physically jogs the carriage by the same delta (pen-up, relative), the
    same way manual_pen/manual_motors do — this *is* the correction, not just
    a preview of it: an AxiDraw has no home switches, so pyaxidraw treats
    wherever the carriage is sitting when a stage's plot connects as that
    plot's own zero (see _jog_carriage). Leaving the carriage here is what
    makes every remaining stage land shifted by this delta; _run_staged_loop
    and _run_calibration_phase render their absolute coordinates from the
    job's own offset alone, deliberately not adding the nudge again on top.

    Rejected outright — nothing is moved or stored — if the resulting delta
    would push the carriage past the machine bed's far edge, or the artwork's
    ink past the bed edge (further than the design's own placement already
    does). A single nudge longer than the bed is refused alongside it, for the
    different reason in _move_fits_bed. A delta that lands *above/left of* the
    origin needs confirm_below_origin (see manual_jog for why that one is a
    confirmation rather than a refusal)."""
    job = state.active_job()
    if job is None or job["status"] != "awaiting_pen_change":
        raise RuntimeError("Origin nudge only available at a pen-change pause")
    if _current_ad is not None:
        raise RuntimeError("Plotter busy")
    x, y = state.origin_nudge()
    new_x, new_y = x + dx_mm, y + dy_mm
    # The delta the run actually plots at is the idle manual jog plus this
    # nudge (nothing re-homes the carriage between them), so both guards below
    # have to see both — checking the nudge alone lets two individually-fine
    # deltas add up to one that runs off the bed, or into the rail.
    manual_x, manual_y = state.manual_origin_offset()

    # Overshoot on the far side runs the carriage into its own end stops, so
    # the carriage has to stay inside the bed's travel envelope. Measured in
    # real bed coordinates — the declared origin is the bed's own zero (see
    # set_origin) and the manual jog is still physically applied — so the two
    # add up to where the carriage would actually stand. A single nudge longer
    # than the bed is refused alongside it, for the different reason in
    # _move_fits_bed.
    #
    # manual/nudge are both true/physical mm (see _jog_carriage), so on a
    # skewed machine the real motor-space position they add up to isn't their
    # raw sum — run that sum through the same correction _jog_carriage would
    # apply before comparing it to the bed, or a string of individually-fine
    # nudges could drift the real carriage past an end stop this guard never
    # sees, because it was checking a position the driver was never asked for.
    skew_machine = config.active_machine()
    motor_x, motor_y = axis_skew.skew_delta(
        manual_x + new_x, manual_y + new_y,
        skew_machine["skew_deg"], skew_machine.get("skew_true_axis", "x"))
    bed_w_mm, bed_h_mm = machine_bounds_mm()
    if (motor_x > bed_w_mm or motor_y > bed_h_mm
            or not _move_fits_bed(dx_mm, dy_mm)):
        raise RuntimeError("Nudge rejected: would move past the machine bed edge.")
    # Measured from the declared origin plus the manual jog still standing on
    # top of it, not from this run's own starting point — "above or left of the
    # origin" is a statement about the paper, and the bed guard directly above
    # already reasons in that same absolute frame. Testing the nudge alone let
    # an outstanding leftward jog swallow the prompt, confirming nothing while
    # the pen sat off the sheet.
    if ((manual_x + new_x < 0 or manual_y + new_y < 0)
            and not confirm_below_origin):
        raise RuntimeError("Nudge would go above or left of the origin")

    svg_path = _uploads() / f"{job['svg_id']}.svg"
    correction = _delta_correction_mm(job, svg_path, manual_x + new_x, manual_y + new_y)
    if correction is not None:
        cx, cy = correction
        raise RuntimeError(
            f"Nudge rejected: would push the artwork off the bed. Nudge back by "
            f"({cx:+.1f}, {cy:+.1f}) mm to bring it back onto the bed."
        )
    # Move first, record second: a nudge the plotter refused (it is off, or
    # unplugged) must not leave a stored offset behind for the walk-back at
    # the end of the run to act on. See manual_jog for the same ordering.
    _jog_carriage(dx_mm, dy_mm)
    state.set_origin_nudge(new_x, new_y)


def _undo_origin_nudge() -> None:
    """Walk the carriage back by whatever this run's pen-change pauses nudged
    it, and clear the stored nudge.

    A nudge aligns the pen that's in the holder *now* against paper that has
    drifted mid-run (see nudge_origin) — it belongs to this run, not to the
    machine. Leaving the carriage where the last nudge put it would quietly
    hand the next run a different physical origin than this one started from,
    since nothing re-homes an AxiDraw between jobs, and each run would inherit
    the sum of every nudge before it. Clearing the stored value without
    actually moving would cause the same drift while also hiding it from the
    readout.

    The manual jog (see manual_jog) is deliberately left alone: that one is
    the user's aim at the paper and is meant to outlive a run.

    Failures are logged, not raised — the run is over and the caller is a
    finally block tidying up after an outcome (completed / cancelled / failed)
    that must not be replaced by a homing error. A failed walk-back is handed
    to the manual jog instead of dropped: the carriage is still standing where
    the nudge put it, so the displacement is real whether or not anything
    records it, and the manual jog is the session-level "how far the carriage
    is from the declared origin" that the readout shows, that _run_job's
    pre-flight check measures, and that manual_jog_home can walk back.
    Clearing it outright would leave exactly the same physical drift with
    nothing left pointing at it."""
    with _nudge_lock:
        x, y = state.origin_nudge()
        if x or y:
            try:
                _jog_carriage(-x, -y)
            except Exception:
                log.exception("could not walk the origin nudge back to the run's origin")
                manual_x, manual_y = state.manual_origin_offset()
                state.set_manual_origin_offset(manual_x + x, manual_y + y)
                # The pen offset the run left standing is folded in with it.
                state.set_carriage_pen_offset(*_run_pen_offset)
        state.set_origin_nudge(0.0, 0.0)


def _drop_carriage_pen_offset() -> None:
    """At the end of a run, walk off any pen offset the carriage still stands
    on (the one Check paper origin put it on, which the run walked back to),
    so the next job starts from the plain paper origin like after ⇱ — the
    offset belongs to the pen that was checked, and the next job may start
    with another. Logged, not raised, like _undo_origin_nudge: the carriage
    then still stands on it, and the record says so."""
    ox, oy = state.carriage_pen_offset()
    if not (ox or oy):
        return
    try:
        # Back toward the spot ⇱ / the user's aim had it on before the check,
        # so landing above/left of the origin was already accepted there.
        _guarded_jog(-ox, -oy, True)
    except Exception:
        log.exception("could not walk the carriage off the checked pen's offset")
        return
    state.set_carriage_pen_offset(0.0, 0.0)


def manual_jog(dx_mm: float, dy_mm: float, confirm_below_origin: bool = False) -> None:
    """Physically move the pen carriage by a small relative amount (pen-up),
    for aligning it to the paper before a plot starts. Idle-only — unlike
    nudge_origin, which corrects an active job's remaining stages mid-plot,
    this has no job to apply to; it just walks the carriage and accumulates
    the net displacement in session state so manual_jog_home knows how far
    to walk back.

    Rejected outright — nothing is moved or stored — if it would run the
    carriage past the machine bed's far edge, or that is simply longer than
    the bed and so could not be carried out in full (see _move_fits_bed).
    Landing *above/left of* the origin is allowed, but only with
    confirm_below_origin: it puts the page's top-left corner off the paper the
    plot was aimed at, and the bed's own near edge is only an assumption
    anyway (the AxiDraw has no home switches, so "0" is wherever the carriage
    happened to sit at startup, not a place the machine knows) — so it's the
    user's call to make, not ours to refuse.

    Deliberately doesn't also check the next ready job's artwork bounds the
    way nudge_origin does: this is a free physical-alignment tool (walking
    the pen to a mark on the actual paper), and most designs are plotted
    edge-to-edge, leaving zero slack for *any* jog — checking content bounds
    here would make the tool unusable for exactly the common case it exists
    for. _run_job's pre-flight check is the real backstop: it catches a
    leftover jog that's actually a problem right before a plot starts,
    with a precise correction and a one-click fix in the UI."""
    with _worker_lock:
        _claim_idle_machine()
        _guarded_jog(dx_mm, dy_mm, confirm_below_origin)


def _guarded_jog(dx_mm: float, dy_mm: float, confirm_below_origin: bool) -> None:
    """manual_jog's guards, move and bookkeeping, without its idle claim — so
    the worker thread can park the carriage at the end of its own run (see
    _park_after_completion), when the claim would refuse it for being alive."""
    x, y = state.manual_origin_offset()
    new_x, new_y = x + dx_mm, y + dy_mm

    # The offset is measured from the declared origin, which is also the
    # bed's own zero (see set_origin), so it is already a bed coordinate.
    # Past the far edge the carriage hits its own end stops, so it's a
    # hard refusal, as is a move too long for the driver to execute in
    # full (see _move_fits_bed). The offset is true/physical mm, so on a
    # skewed machine the real motor-space position is it run through the
    # same correction _jog_carriage applies — see the same note in
    # nudge_origin.
    skew_machine = config.active_machine()
    motor_x, motor_y = axis_skew.skew_delta(
        new_x, new_y,
        skew_machine["skew_deg"], skew_machine.get("skew_true_axis", "x"))
    bed_w_mm, bed_h_mm = machine_bounds_mm()
    if (motor_x > bed_w_mm or motor_y > bed_h_mm
            or not _move_fits_bed(dx_mm, dy_mm)):
        raise RuntimeError("Jog rejected: would move past the machine bed edge.")
    if (new_x < 0 or new_y < 0) and not confirm_below_origin:
        raise RuntimeError("Jog would go above or left of the origin")

    # Move first, record second. The offset is what the readout shows,
    # what the pre-flight check measures and what Return to Origin walks
    # back, so recording a move the plotter refused (powered off, cable
    # pulled — _jog_carriage raises) would point all three at a place the
    # carriage never went, and Return to Origin would then drive it that
    # far away from the real origin. manual_jog_home has always been this
    # way round; these two were not.
    _jog_carriage(dx_mm, dy_mm)
    state.set_manual_origin_offset(new_x, new_y)


def set_origin() -> None:
    """Declare wherever the carriage currently sits to be both the page's
    top-left corner and the bed's own zero. Nothing moves: the accumulated
    manual jog is simply dropped, so from here on the readout, the preview
    overlay, the bed guards and _run_job's pre-flight check all measure from
    this spot — a plot started now puts the design's own (0, 0) right under
    the pen instead of treating the jog as a shift away from the page corner.

    One frame, not two: the declared origin *is* bed zero. An earlier version
    kept a separate origin_base — the declared origin's own position on the
    bed — so the guards could measure true travel from the machine's corner,
    but nothing ever reset it: every press folded the standing jog in and the
    sum grew for the life of the session, while the Move readout went back to
    0/0. The bed guards (which added it) tightened press by press until jogs
    and plots were refused for a displacement the UI showed as zero, and the
    ⇱ button and the preview overlay (which didn't add it) walked further off
    on each cycle. Declaring this spot to be zero is what the UI already
    assumes and what the button says it does. The cost is that the far-edge
    guards now measure travel from here rather than from the machine's real
    corner, so an origin declared mid-bed over-estimates the travel left — the
    same assumption the app already makes at startup, an AxiDraw having no
    home switches to tell it otherwise.

    Idle-only for the same reason manual_jog is: mid-run the physical origin
    is already baked into the plot that's underway, and moving the page corner
    out from under it would desynchronise the remaining stages. Touches no
    hardware, so unlike manual_jog it has nothing to guard against — the
    carriage is where it already was, and the offset it leaves behind (zero)
    is trivially inside the bed."""
    with _worker_lock:
        _claim_idle_machine()
        state.set_manual_origin_offset(0.0, 0.0)
        state.set_carriage_pen_offset(0.0, 0.0)


def jog_to_paper_origin() -> None:
    """Walk the carriage to the active machine's configured paper origin in one
    press — where the sheet's top-left corner sits on the bed (config
    paper_origin_x_mm / _y_mm). It gives the machine slack to absorb a skew
    correction or origin nudge without running off the near edge, so it is
    deliberately a spot away from (0, 0), not the declared origin: this does
    *not* call set_origin.

    Names an absolute position measured from the declared origin, not a
    distance, so the move is the difference between it and the offset already
    accumulated — a second press is a no-op rather than a walk twice as far.
    Composed out of manual_jog so the guards (idle-only, bed edge) and the
    skew correction (_jog_carriage) are identical to the buttons either side of
    it. paper_origin is kept non-negative (see config), so manual_jog's
    below-origin confirmation, which this has no way to ask for, is unreachable
    from here.

    The position is measured from the declared origin, and set_origin moves
    that (it declares a new bed zero) — so declaring the origin on the sheet's
    own corner and then pressing this walks a fresh paper_origin away from it.
    The two controls are alternative ways to aim at the same corner, not a
    sequence.

    A pen's origin offset is not added here: the run applies it itself when
    that pen's stage starts (see _apply_stage_pen_offset), so the carriage
    waits on the paper origin and nothing is counted twice. Any pen offset the
    carriage stood on (see jog_to_pen_paper_origin) is gone with the move."""
    machine = config.active_machine()
    with _worker_lock:
        _claim_idle_machine()
        x, y = state.manual_origin_offset()
        _guarded_jog(machine.get("paper_origin_x_mm", 0.0) - x,
                     machine.get("paper_origin_y_mm", 0.0) - y, False)
        state.set_carriage_pen_offset(0.0, 0.0)


def jog_to_pen_paper_origin(confirm_below_origin: bool = False) -> None:
    """Walk the carriage to where the next plot's first pen has its tip on
    the paper origin: the machine's paper origin plus that pen's origin
    offset — the spot the run would move it to anyway as the first layer
    starts. It lets the user check the tip really is over the sheet's corner,
    and fine-tune from there if not.

    Absolute, like ⇱: a second press moves nothing. The offset it stands on is
    recorded (state.carriage_pen_offset), and a run starts from that rather
    than from none, so _apply_stage_pen_offset moves the carriage only by the
    difference to the first pen — nothing at all when it is this same pen —
    and the offset is never applied twice. A fine-tune afterwards is a plain
    relative jog: it corrects the aim and keeps the recorded offset."""
    job = state.next_ready_job()
    if job is None:
        raise RuntimeError("No ready job to check the paper origin for")
    svg_path = _uploads() / f"{job['svg_id']}.svg"
    # Only the first stage's layers are needed, and they do not depend on the
    # same-pen tagging, which would parse the document for nothing.
    first = _build_stages({**job, "skip_same_pen_pause": False}, svg_path)[0]
    ox, oy = _stage_pen_offset(job, first)
    machine = config.active_machine()
    with _worker_lock:
        _claim_idle_machine()
        x, y = state.manual_origin_offset()
        _guarded_jog(machine.get("paper_origin_x_mm", 0.0) + ox - x,
                     machine.get("paper_origin_y_mm", 0.0) + oy - y,
                     confirm_below_origin)
        state.set_carriage_pen_offset(ox, oy)


def _pen_offset(pen_id: str | None) -> tuple[float, float] | None:
    """The signed origin offset a library pen carries (config.PENS
    origin_offset_x_mm / _y_mm), or None when the pen is unknown or has none."""
    pen = config.pen_by_id(pen_id)
    if pen is None:
        return None
    x, y = pen.get("origin_offset_x_mm"), pen.get("origin_offset_y_mm")
    return None if x is None or y is None else (x, y)


def _stage_pen_offset(job: dict, stage: dict) -> tuple[float, float]:
    """The origin offset of the pen that draws `stage`: shared by every layer
    in it, or (0, 0) when its layers have no pen offset or disagree (a
    combined stage is one plot_run, so it can only stand in one place)."""
    pen_by_layer = {s.get("index"): s.get("pen_id")
                    for s in job.get("layer_selections") or []}
    offsets = {_pen_offset(pen_by_layer.get(i)) for i in stage.get("layer_indices") or []}
    offset = offsets.pop() if len(offsets) == 1 else None
    return offset or (0.0, 0.0)


# The pen offset the carriage currently stands shifted by in this run (see
# _apply_stage_pen_offset). Seeded at the start of a run from the offset the
# idle carriage already stands on (state.carriage_pen_offset), reset at its end.
_run_pen_offset: tuple[float, float] = (0.0, 0.0)


def _apply_stage_pen_offset(job: dict, stage: dict) -> None:
    """Shift the carriage so this stage's pen tip, not its carriage, lands on
    the paper origin. The paper corner itself never moves: the carriage is
    moved by the difference between this pen's offset and whatever offset the
    previous stage left standing, and the move is added to the run's origin
    nudge, so the same bed guards see it and _undo_origin_nudge walks it back
    when the run ends. Like a nudge, it is never baked into the geometry —
    pyaxidraw takes the carriage's spot as the stage's zero."""
    global _run_pen_offset
    tx, ty = _stage_pen_offset(job, stage)
    # The standing offset is read under the lock too: the pause's Pen changed
    # button (apply_next_pen_offset) and the stage start can both get here,
    # and each must see the other's move or the carriage moves twice.
    with _nudge_lock:
        dx, dy = round(tx - _run_pen_offset[0], 3), round(ty - _run_pen_offset[1], 3)
        if dx == 0 and dy == 0:
            return
        _jog_carriage(dx, dy)
        nx, ny = state.origin_nudge()
        # Rounded like the offsets themselves, so pens that cancel out leave an
        # exact zero for _undo_origin_nudge rather than float dust it would jog.
        state.set_origin_nudge(round(nx + dx, 3), round(ny + dy, 3))
        _run_pen_offset = (tx, ty)


def apply_next_pen_offset() -> None:
    """At a pen-change pause, once the new pen is in: move the carriage from
    the finished pen's paper origin (where the stage left it) to the next
    pen's, so the new tip can be lowered onto the mark the old one made and
    the two compared — the origin nudge then corrects any gap. The stage
    start finds the offset already applied and does not move again."""
    job = state.active_job()
    if job is None or job["status"] != "awaiting_pen_change":
        raise RuntimeError("Origin nudge only available at a pen-change pause")
    if _current_ad is not None:
        raise RuntimeError("Plotter busy")
    _apply_stage_pen_offset(job, job["stages"][job["current_stage_index"]])


# How far short of the bed's far corner the park position stops, so the
# carriage never runs into its own end stops there.
PARK_MARGIN_MM = 10.0


def _park_target() -> tuple[float, float]:
    """The bed corner opposite the origin, PARK_MARGIN_MM in from both edges,
    measured from the declared origin like every other carriage position."""
    bed_w_mm, bed_h_mm = machine_bounds_mm()
    return (max(0.0, bed_w_mm - PARK_MARGIN_MM),
            max(0.0, bed_h_mm - PARK_MARGIN_MM))


# How close to the park corner still counts as parked: a carriage nudged a
# fraction of a millimetre from it with the fine-tune window is still there.
PARK_TOLERANCE_MM = 1.0


def carriage_parked() -> bool:
    """Is the carriage standing at the park corner (see _park_target)? From
    there the next plot would start at the far end of the bed, so Plot asks
    first (see parked_start_needs_asking)."""
    x, y = state.manual_origin_offset()
    tx, ty = _park_target()
    return abs(x - tx) <= PARK_TOLERANCE_MM and abs(y - ty) <= PARK_TOLERANCE_MM


def parked_start_needs_asking() -> bool:
    """Would Plot start a job right now from the park corner? Only then is
    there anything to ask: a run already in progress makes start_plot a
    no-op, and with nothing to plot it does nothing either."""
    if _worker_thread is not None and _worker_thread.is_alive():
        return False
    if state.next_paused_job() is None and state.next_ready_job() is None:
        return False
    return carriage_parked()


def jog_to_park() -> None:
    """Walk the carriage to the far corner of the bed (see _park_target), out
    of the way of the sheet. An absolute spot, like jog_to_paper_origin, and
    composed out of manual_jog for the same guards. It leaves the manual jog
    pointing at the corner, so the next plot would start there — the ⇱ or ⌂
    button brings it back first, and _run_job's pre-flight refuses a plot
    whose ink the corner would push off the bed."""
    tx, ty = _park_target()
    with _worker_lock:
        _claim_idle_machine()
        x, y = state.manual_origin_offset()
        _guarded_jog(tx - x, ty - y, False)
        state.set_carriage_pen_offset(0.0, 0.0)


def _park_after_completion(job_id: str) -> None:
    """The job's park_on_complete option: jog_to_park from the worker thread
    itself, once the plot is done. Best-effort like
    _disable_motors_after_completion — a failure is logged, and since the move
    is recorded only once it happened, a refused park leaves the bookkeeping
    pointing where the carriage really is."""
    try:
        tx, ty = _park_target()
        with _worker_lock:
            x, y = state.manual_origin_offset()
            _guarded_jog(tx - x, ty - y, False)
            state.set_carriage_pen_offset(0.0, 0.0)
    except Exception:
        log.exception("could not park the carriage after job %s completed", job_id)


def manual_jog_home() -> None:
    """Physically walk the pen carriage back to the origin — undoing the net
    displacement accumulated by manual_jog, which is measured from wherever
    set_origin last declared the origin to be (and so, bed zero).
    Idle-only, same as manual_jog."""
    with _worker_lock:
        _claim_idle_machine()
        x, y = state.manual_origin_offset()
        if x == 0.0 and y == 0.0:
            return
        _jog_carriage(-x, -y)
        state.set_manual_origin_offset(0.0, 0.0)
        state.set_carriage_pen_offset(0.0, 0.0)


def set_live_pen_heights(pen_pos_up: int | None, pen_pos_down: int | None,
                         test: str) -> None:
    """Live-adjust pen up/down height during a pen-change pause: persists the
    new height(s) onto the active job and immediately moves the pen so the
    user can see/feel the result, mirroring the camera settings' live-preview
    behaviour. Refuses while a real plot is actively driving the pen, same as
    manual_pen/manual_motors."""
    job = state.active_job()
    if job is None or job["status"] != "awaiting_pen_change":
        raise RuntimeError("Pen height can only be live-adjusted at a pen-change pause")
    if _current_ad is not None:
        raise RuntimeError("Plotter busy")
    updates = {}
    if pen_pos_up is not None:
        updates["pen_pos_up"] = pen_pos_up
    if pen_pos_down is not None:
        updates["pen_pos_down"] = pen_pos_down
    if updates:
        _persist_paused_edit(job, updates)

    ad = axidraw.AxiDraw()
    ad.interactive()
    ad.options.model = config.PLOTTER_MODEL
    # The upcoming stage's heights: its pen's own override where it has one
    # (seeded onto the job only once the stage starts), else the job's.
    job = state.active_job()
    upcoming = {**job, **_stage_overrides(job["stages"][job["current_stage_index"]])} \
        if job["current_stage_index"] < len(job["stages"]) else job
    ad.options.pen_pos_up = upcoming.get("pen_pos_up", config.PEN_POS_UP_DEFAULT)
    ad.options.pen_pos_down = upcoming.get("pen_pos_down", config.PEN_POS_DOWN_DEFAULT)
    if not ad.connect():
        raise RuntimeError("Could not connect to the plotter. Check that it is powered on and plugged in.")
    try:
        ad.pendown() if test == "down" else ad.penup()
    finally:
        ad.disconnect()


def set_live_plot_settings(speed_pendown: int | None = None, speed_penup: int | None = None,
                           acceleration: int | None = None, acceleration_penup: int | None = None,
                           cornering: int | None = None, pen_pos_up: int | None = None,
                           pen_pos_down: int | None = None, pen_rate_lower: int | None = None,
                           pen_rate_raise: int | None = None, pen_delay_down: int | None = None,
                           pen_delay_up: int | None = None) -> None:
    """Live-adjust any of the eleven job-control knobs while a run is on the
    machine. Plotting, it is applied at the next pause_check() checkpoint and
    bites from the next path — see _LiveAdjustAxiDraw. Persists onto the job
    so the UI reflects it and later stages default to it (a later layer's own
    pen override still takes precedence when that layer starts).

    Paused (mid-stage or at a pen change) there is no driver to push to: the
    value is only persisted, and the resumed or next stage picks it up — see
    _persist_paused_edit."""
    job = state.active_job()
    if job is None:
        raise RuntimeError("Plotter is not actively plotting")
    paused = job["status"] in ("paused", "awaiting_pen_change")
    if not paused and (job["status"] != "plotting" or _current_ad is None):
        raise RuntimeError("Plotter is not actively plotting")
    updates = {}
    for key, val in (("speed_pendown", speed_pendown), ("speed_penup", speed_penup),
                     ("acceleration", acceleration), ("acceleration_penup", acceleration_penup),
                     ("cornering", cornering), ("pen_pos_up", pen_pos_up),
                     ("pen_pos_down", pen_pos_down), ("pen_rate_lower", pen_rate_lower),
                     ("pen_rate_raise", pen_rate_raise), ("pen_delay_down", pen_delay_down),
                     ("pen_delay_up", pen_delay_up)):
        if val is not None:
            updates[key] = val
    if not updates:
        return
    if paused:
        _persist_paused_edit(job, updates)
        # Nothing is moving, so there is no pace to re-measure yet — but the
        # remaining time is now wrong. Re-estimate once the pen moves again.
        if any(k in updates for k in _ESTIMATE_KEYS):
            _reestimate_on_resume.add(job["job_id"])
        return
    global _pending_live_settings
    with _live_settings_lock:
        _pending_live_settings = {**(_pending_live_settings or {}), **updates}
    state.update_job(job["job_id"], **updates)

    if any(k in updates for k in _ESTIMATE_KEYS):
        _schedule_live_estimate_recompute(job["job_id"])


# The knobs that move the time estimate: every one of them. Pen height too —
# the driver times each lift and lower from the distance between the heights.
_ESTIMATE_KEYS = _JOB_CONTROL_KEYS
# Jobs whose pace was edited while paused, re-estimated as their next stage (or
# the resumed one) starts — see _reestimate_if_edited_while_paused.
_reestimate_on_resume: set[str] = set()


def _reestimate_if_edited_while_paused(job_id: str) -> None:
    if job_id in _reestimate_on_resume:
        _reestimate_on_resume.discard(job_id)
        _schedule_live_estimate_recompute(job_id)


def _persist_paused_edit(job: dict, updates: dict) -> None:
    """Save a knob edit made while the run is paused.

    Mid-stage ("paused") the job record is enough: a res_plot resume never
    reseeds it. At a pen change the upcoming stage is about to seed its own
    pen's overrides onto the job (_run_staged_loop_impl), which would silently
    undo an edit made for exactly that stage — so the edit is written onto the
    stage too. current_stage_index already points at the upcoming stage."""
    fields = dict(updates)
    if job["status"] == "awaiting_pen_change":
        i = job["current_stage_index"]
        stages = [dict(s) for s in job["stages"]]
        if i < len(stages):
            stages[i] = {**stages[i], **updates}
            fields["stages"] = stages
    state.update_job(job["job_id"], **fields)


def _schedule_live_estimate_recompute(job_id: str) -> None:
    """Kick off a background re-estimate after a live change to any knob that
    moves the estimate (_ESTIMATE_KEYS)."""
    global _live_estimate_token
    with _live_estimate_lock:
        _live_estimate_token += 1
        token = _live_estimate_token
    threading.Thread(target=_recompute_live_estimate, args=(job_id, token), daemon=True).start()


def run_elapsed_seconds(job: dict) -> float:
    """How long this run has actually been plotting: every span already banked
    by _bank_run_time, plus the one currently in progress. plotting_started_at
    on its own only measures the current stage — it's reset at every stage
    boundary and on every resume."""
    banked = job.get("run_elapsed_seconds") or 0.0
    started = job.get("plotting_started_at")
    if started and job.get("status") == "plotting":
        banked += max(0.0, time.time() - started)
    return banked


def _bank_run_time(job_id: str) -> None:
    """Close the current plotting span and fold it into run_elapsed_seconds.
    Called whenever a stage stops driving the pen, for any reason."""
    job = state.get_job(job_id)
    if job is None or not job.get("plotting_started_at"):
        return
    state.update_job(job_id,
                     run_elapsed_seconds=run_elapsed_seconds(job),
                     plotting_started_at=None)


# Bumped whenever the estimate starts measuring something it didn't before, so
# a figure saved on a ready job by an older version is re-planned at startup
# (plan_queue.bootstrap_from_state) instead of surviving the upgrade. 2: pen
# heights and the stage-to-stage seeding reach the simulation.
ESTIMATE_VERSION = 2


def _estimate_fields(estimate: dict) -> dict:
    """The estimate columns to write onto a job.

    ``progress_total_seconds`` starts as a copy of the estimate. It is the
    progress bar's denominator, and is re-based as the run goes on (at each
    stage, and by _recompute_live_estimate) to time already spent plus the
    time still to come, while ``estimated_total_seconds`` stays a plain "how
    long this job takes" figure for the card.
    """
    return {**estimate, "progress_total_seconds": estimate["estimated_total_seconds"],
            "estimate_version": ESTIMATE_VERSION}


def _progress_total_at_stage(job: dict, index: int) -> float | None:
    """Time already spent plotting plus the estimate of every stage from
    ``index`` on — the progress bar's denominator as a stage starts fresh.

    Re-based at each stage, so the stages behind take what they really took
    and the bar stops carrying their error forward. None when the job's stage
    estimates don't line up with its stages (a run started before they were
    recorded), and the denominator is then left as it was.
    """
    per_stage = job.get("stage_estimates") or []
    if len(per_stage) != len(job.get("stages") or []):
        return None
    return (job.get("run_elapsed_seconds") or 0.0) + sum(
        e["seconds"] for e in per_stage[index:])


def _recompute_live_estimate(job_id: str, token: int) -> None:
    """Re-estimate a running job after one of its knobs changed, so the card's
    estimate and the sticky progress bar (see startSharedElapsed in app.js)
    both reflect the new pace — without disturbing the elapsed clock.

    Measured on the run's own stages, not rebuilt from the layers: a layer's
    pen override would otherwise win over the very edit being measured, and
    the run is what is on the machine. The stage being drawn is re-simulated
    at the job's current values; the ones after it at what they will run at
    once each seeds its own overrides (_stage_controls). Stages already drawn
    keep the time they took.

    How much of the current stage is left is read off the progress bar as it
    stood: its remaining time, less what the later stages were expected to
    take, over what this one was expected to take. That share of the stage
    is what the new pace applies to.

    Coalesced via _live_estimate_token: a superseded request (an even newer
    live-setting change landed) drops its result rather than clobbering one
    that's more current, checked both before the slow preview subprocess
    runs and after.
    """
    # This recompute is secondary to the plot actually running — see
    # app/workload.py for why that also protects what lands on paper.
    workload.deprioritize()

    job = state.get_job(job_id)
    if job is None:
        return
    old_total = job.get("progress_total_seconds") or job.get("estimated_total_seconds")
    started_at = job.get("plotting_started_at")
    stages = job.get("stages") or []
    old_per_stage = job.get("stage_estimates") or []
    i = job.get("current_stage_index", 0)
    if not old_total or not started_at or i >= len(stages) \
            or len(old_per_stage) != len(stages):
        return
    elapsed_at_trigger = run_elapsed_seconds(job)

    with _live_estimate_lock:
        if token != _live_estimate_token:
            return

    svg_path = _effective_svg_path(job)
    try:
        with workload.heavy("live-estimate"):
            estimate = compute_preview(job, svg_path, from_stage=i)
    except DrawingTooComplex:
        # Only ever refines a number on screen. A plot is physically running,
        # so the estimate simply stays as it was.
        log.warning("live-estimate: job %s too complex to re-estimate", job_id)
        return

    with _live_estimate_lock:
        if token != _live_estimate_token:
            return
    if not estimate:
        return

    job = state.get_job(job_id)
    if job is None or job.get("status") != "plotting" or job.get("plotting_started_at") != started_at:
        return  # job finished, paused, or moved on while we were computing

    new_per_stage = estimate["stage_estimates"]
    later_old = sum(e["seconds"] for e in old_per_stage[i + 1:])
    current_old = old_per_stage[i]["seconds"]
    left_before = max(0.0, old_total - elapsed_at_trigger) - later_old
    share_left = min(1.0, max(0.0, left_before / current_old)) if current_old > 0 else 0.0
    remaining = share_left * new_per_stage[0]["seconds"] + sum(
        e["seconds"] for e in new_per_stage[1:])
    per_stage = old_per_stage[:i] + new_per_stage
    # Distance and pen lifts don't depend on any knob, so they stay as planned.
    state.update_job(job_id,
                     estimated_total_seconds=sum(e["seconds"] for e in per_stage),
                     stage_estimates=per_stage,
                     progress_total_seconds=elapsed_at_trigger + remaining)


def trigger_calibration() -> None:
    """Run a one-shot plot of every layer with type='calibration', then return
    to the awaiting_pen_change pause. Only valid while the active job is
    paused at a pen change AND has at least one calibration layer."""
    job = state.active_job()
    if job is None or job["status"] != "awaiting_pen_change":
        raise RuntimeError("Calibration plot only available at a pen-change pause")
    has_cal = any(s.get("type") == "calibration"
                  for s in (job.get("layer_selections") or []))
    if not has_cal:
        raise RuntimeError("This job has no calibration layers")
    _refuse_side_plot_off_bed(job, _calibration_layers_ink(job))
    # Set _calibrate_event first; the wait loop checks it after waking on
    # _continue_event, so order matters.
    _calibrate_event.set()
    _continue_event.set()


def list_calibration_files() -> list[str]:
    """Filenames (not paths) of standalone calibration SVGs in config.CALIBRATION_DIR,
    sorted for a stable UI listing."""
    try:
        return sorted(p.name for p in config.CALIBRATION_DIR.glob("*.svg") if p.is_file())
    except OSError:
        return []


def trigger_calibration_file(filename: str) -> None:
    """Run a one-shot plot of a standalone SVG from the calibration/ library,
    then return to the awaiting_pen_change pause. Same mechanics as
    trigger_calibration(), but for a file that isn't part of the job."""
    job = state.active_job()
    if job is None or job["status"] != "awaiting_pen_change":
        raise RuntimeError("Calibration plot only available at a pen-change pause")
    # Reject path separators outright rather than silently stripping them —
    # a stripped name could collide with an unrelated file.
    if filename != Path(filename).name:
        raise RuntimeError("Invalid calibration filename")
    if not (config.CALIBRATION_DIR / filename).is_file():
        raise RuntimeError("Calibration file not found")
    _refuse_side_plot_off_bed(job, _calibration_file_ink(job, config.CALIBRATION_DIR / filename))
    global _calibration_filename
    _calibration_filename = filename
    _calibrate_event.set()
    _continue_event.set()


def cancel_active() -> None:
    job = state.active_job()
    if job is None:
        raise RuntimeError("No active job")

    # Post-restart: no worker thread to signal. Flip to cancelled directly;
    # the pen is wherever the user left it — they'll need to home manually.
    if _worker_thread is None or not _worker_thread.is_alive():
        state.update_job(job["job_id"], status="cancelled", resume_path=None)
        state.set_active(None)
        return

    st = job["status"]
    if st == "plotting":
        _cancel_flag.set()
        pause_active()
    elif st == "plotting_calibration":
        # Same shape as plotting: stop the AxiDraw mid-stroke; the calibration
        # phase sees _cancel_flag and homes via res_home before bailing.
        _cancel_flag.set()
        pause_active()
    elif st == "planning":
        _cancel_flag.set()
        if _preview_proc is not None:
            try:
                _preview_proc.terminate()
            except Exception:
                pass
    elif st in ("awaiting_optimize", "optimizing"):
        # The plot worker is sitting in optimize_queue.request_for_job's
        # poll loop — flipping the cancel flag is enough; it will yank the
        # task out of the queue (or kill the inflight subprocess if it's ours)
        # without disturbing unrelated upload-time optimizations.
        _cancel_flag.set()
    elif st == "ready":
        # The plan-cache fast path skips the `planning` status, so a job can be
        # active and still reading as `ready` for the moment it takes to
        # optimize/plan. _run_job checks the flag before it touches hardware.
        _cancel_flag.set()
    elif st == "awaiting_pen_change":
        _cancel_flag.set()
        _continue_event.set()
    elif st == "paused":
        _stop_button_poll()
        _cancel_flag.set()
        # The pause-wait loop polls the job's status (not _cancel_flag), so
        # flipping to 'homing' is what actually unblocks it. The loop then
        # runs res_home with the saved resume_path and marks the job cancelled.
        state.update_job(job["job_id"], status="homing")
    else:
        raise RuntimeError(f"Cannot cancel job in status '{st}'")


def shutdown_gracefully(timeout_s: float = 30.0) -> None:
    job = state.active_job()
    if job and job["status"] in ("plotting", "homing") and _current_ad is not None:
        log.info("graceful shutdown: pausing active job %s", job["job_id"])
        try:
            _current_ad.transmit_pause_request()
        except Exception:
            log.exception("graceful shutdown: transmit_pause_request failed")
    _stop_button_poll()
    _stop_position_poll()
    t = _worker_thread
    if t is not None and t.is_alive():
        t.join(timeout=timeout_s)
        if t.is_alive():
            log.warning("graceful shutdown: worker thread did not exit within %ss", timeout_s)


# Plot run -----------------------------------------------------------------

def _run_loop() -> None:
    """Plot one job, then stop.

    A paused job takes priority: one interrupted mid-run by a service restart
    has a half-drawn sheet still on the bed and has to be finished before
    anything fresh starts on top of it. Otherwise the topmost `ready` job is
    the one Plot meant (see state.next_ready_job) — the list is an ordering,
    not a batch to work through.

    The thread ends with that job. Nothing advances to the next one on its
    own, so the paper can be changed with the machine genuinely idle — which
    is also what makes the manual jog and Set origin available again between
    jobs, rather than locked out by a run that is still nominally in progress.
    """
    try:
        if _cancel_flag.is_set():
            _cancel_flag.clear()
            return
        paused = state.next_paused_job()
        job = paused if paused is not None else state.next_ready_job()
        if job is None:
            return
        state.set_active(job["job_id"])
        try:
            if paused is not None:
                _resume_job(job["job_id"])
            else:
                _run_job(job["job_id"])
        finally:
            state.set_active(None)
            _cancel_flag.clear()
    except Exception:
        log.exception("plot run crashed")
    finally:
        _stop_button_poll()


def _optimize_cache_key(job: dict) -> str:
    """Snapshot of the inputs that govern the .opt.svg contents.

    Stored on the job after a successful run so we re-optimize only when the
    user changes a setting that would actually change the output. Delegated to
    the queue's own key rather than mirrored, so the two cannot drift — a job
    with Optimize SVG off gets the all-off key its copy-through .opt.svg was
    actually written under (see optimize_queue.settings_from_job), instead of
    one describing simplification that never ran.
    """
    return optimize_queue.settings_key(optimize_queue.settings_from_job(job))


def _effective_svg_path(job: dict) -> Path:
    """The SVG path to feed to filter_to_layers / transform_to_paper.

    Beginner mode: if optimization is enabled and the cached .opt.svg is on
    disk, that's the one downstream uses. Otherwise we fall back to the raw
    upload.

    Expert mode: the .opt.svg (if any) was produced explicitly by the user
    via POST /jobs/{id}/optimize-expert/execute, independent of optimize_svg
    — serve it whenever it exists. It wins over the grid: switching a job to
    Expert only greys the Grid section out, so the card goes on PATCHing
    grid_enabled from the still-checked box while the queue (which no-ops for
    expert mode) stops refreshing the tiled file. Reading it here would serve a
    grid nothing can rebuild and ignore the file Execute just wrote.

    Grid: when the "Grid" module is on and the tiled {svg_id}.grid.svg is
    current, that supersedes the optimized file — it is already the optimized
    geometry, tiled. Current, not merely present: the file outlives the settings
    that built it, and serving a stale arrangement means the preview, the export
    and the plot all disagree with the UI. Until a rebuild lands we fall through
    to the un-tiled file.

    Layer styles: whichever of the above resolves, a job carrying
    ``layer_styles`` gets a {svg_id}.styled.svg rendered on top of it (see
    _build_styled_svg) — the per-layer pen colour / stroke width the layer panel
    set. This is the tail step so it composes with every other derivative and
    with an Expert-mode ``color`` / ``penwidth`` command.
    """
    src = _uploads() / f"{job['svg_id']}.svg"
    opt_path = src.with_name(f"{job['svg_id']}.opt.svg")
    if job.get("optimize_mode", "beginner") == "expert":
        base = opt_path if opt_path.exists() else src
    elif job.get("grid_enabled") and optimize_queue.grid_is_current(job):
        base = src.with_name(f"{job['svg_id']}.grid.svg")
    elif not job.get("optimize_svg"):
        base = src
    else:
        base = opt_path if opt_path.exists() else src
    styles = job.get("layer_styles")
    return _build_styled_svg(job, base, styles) if styles else base


# svg_id -> the (base, base mtime, styles) the on-disk {svg_id}.styled.svg was
# last built from. One entry per svg_id, not an LRU: every build writes the same
# path, so caching several keys against it would hand back a file whose contents
# belong to a different key (e.g. red -> blue -> red would reuse the blue file).
_styled_built: dict[str, tuple] = {}


def _build_styled_svg(job: dict, base: Path, styles: list) -> Path:
    """``{svg_id}.styled.svg`` — ``base`` with the job's per-layer pen colour /
    stroke width applied (svg_utils.apply_layer_styles). Rewritten only when the
    base file's mtime or the styles change, and best-effort: any failure logs
    and falls back to ``base`` so a bad override can never wedge the preview or
    a plot."""
    svg_id = job["svg_id"]
    out = _uploads() / f"{svg_id}.styled.svg"
    try:
        stamp = base.stat().st_mtime_ns
    except OSError:
        return base
    key = (str(base), stamp, json.dumps(styles, sort_keys=True, default=str))
    if _styled_built.get(svg_id) == key and out.exists():
        return out
    try:
        # Atomic: a preview fetch may read {svg_id}.styled.svg at any moment.
        # Unique per build: a plan and a preview can get here for one file at once.
        tmp = out.with_name(f".{out.stem}.{uuid.uuid4().hex}.partial.svg")
        try:
            svg_utils.apply_layer_styles(base, tmp, styles)
            tmp.replace(out)
        finally:
            tmp.unlink(missing_ok=True)
    except Exception:
        log.warning("layer styles failed for job %s; using unstyled file",
                    job.get("job_id"), exc_info=True)
        _styled_built.pop(svg_id, None)
        return base
    _styled_built[svg_id] = key
    return out


def _run_optimize_phase(job_id: str, src_path: Path, stages: list) -> Path | None:
    """Run vpype on ``src_path`` when the job is in beginner mode with
    ``optimize_svg`` enabled.

    Return the SVG path the rest of the pipeline should use:
      - the cached/freshly-produced ``.opt.svg`` when optimization ran,
      - ``src_path`` unchanged when optimization is disabled or the job is in
        expert mode — expert mode's .opt.svg (if any) was already produced by
        an explicit Execute click and is never re-run at plot time,
      - ``None`` when optimization failed or the user cancelled — the caller
        should return immediately, the job has already been marked
        ``failed`` / ``cancelled``.

    Optimization is delegated to ``optimize_queue`` so we share the single
    vpype worker with upload-time pre-optimizations. While we wait our turn
    the job sits in ``awaiting_optimize``; once our task is picked up the
    queue calls back and we flip to ``optimizing``.
    """
    job = state.get_job(job_id)
    if job is None or job.get("optimize_mode", "beginner") != "beginner" \
            or not (job.get("optimize_svg") or job.get("grid_enabled")):
        return _effective_svg_path(job) if job is not None else src_path

    opt_path = src_path.with_name(f"{job['svg_id']}.opt.svg")
    cache_key = _optimize_cache_key(job)
    # A grid job always goes through the queue (which no-ops instantly via its
    # own fast path when both the .opt.svg and .grid.svg are fresh), so the
    # tiled file is rebuilt whenever a grid setting changed.
    if opt_path.exists() and job.get("optimized_with_key") == cache_key \
            and not job.get("grid_enabled"):
        # Through _effective_svg_path, not opt_path directly, so a job with
        # layer_styles still gets its {svg_id}.styled.svg built on top.
        return _effective_svg_path(job)

    state.update_job(job_id,
                     status="awaiting_optimize",
                     started_at=time.time(),
                     plotting_started_at=None,
                     error=None, error_code=None, error_params=None,
                     stages=stages,
                     current_stage_index=0)

    def _on_running() -> None:
        # Same-status updates are fine (the queue's fast-path can race us into
        # 'awaiting_optimize'), but a real transition flips us to optimizing.
        state.update_job(job_id, status="optimizing")

    settings = optimize_queue.settings_from_job(job)
    ok, err = optimize_queue.request_for_job(
        job["svg_id"], settings, _on_running, _cancel_flag,
    )

    if not ok:
        if err == "cancelled" or _cancel_flag.is_set():
            _cancel_flag.clear()
            try:
                opt_path.unlink(missing_ok=True)
            except OSError:
                pass
            state.update_job(job_id, status="cancelled")
            return None
        _fail(job_id, f"Optimization failed: {err or 'unknown error'}",
              "optimize_failed", {"message": err or "unknown error"})
        return None

    state.update_job(job_id, optimized_with_key=cache_key)
    # Re-resolve: with grid on this is now {svg_id}.grid.svg.
    return _effective_svg_path(state.get_job(job_id) or job)


def _run_calibration_phase(job_id: str, svg_path: Path) -> None:
    """Plot every type='calibration' layer of the job, regardless of the
    `selected` flag. Runs as a self-contained side plot from inside the
    awaiting_pen_change pause: no resume tracking, no stage advancement.

    Honours _cancel_flag — if the user hits cancel during the calibration
    plot, the AxiDraw is paused, we home with res_home, and return. The
    caller (the pause-wait loop in _run_staged_loop) then sees _cancel_flag
    and finalises the main job as cancelled.
    """
    job = state.get_job(job_id)
    if job is None:
        return
    cal_indices = [
        s["index"] for s in (job.get("layer_selections") or [])
        if s.get("type") == "calibration"
    ]
    if not cal_indices:
        return  # endpoint should have rejected — defensive

    state.update_job(job_id,
                     status="plotting_calibration",
                     plotting_started_at=time.time())

    filt = svg_path.with_name(f"{job['svg_id']}.cal.filt.svg")
    cal_svg = svg_path.with_name(f"{job['svg_id']}.cal.svg")

    output_svg = ""
    stopped = STOPPED_COMPLETED
    try:
        # A calibration side-plot is not part of the deliverable, so it must
        # not drag along the document's un-layered content.
        svg_utils.filter_to_layers(svg_path, cal_indices, filt, include_orphans=False)
        # Any pending origin nudge is already realized physically: nudge_origin
        # jogged the carriage there, and pyaxidraw treats wherever it's
        # sitting when this plot connects as its own zero (it has no home
        # switches to know otherwise — see _jog_carriage). Adding the nudge
        # into the transform here too would apply it a second time on top of
        # the jog that already moved the carriage.
        svg_utils.transform_to_paper(
            filt, cal_svg,
            job["paper_width_mm"], job["paper_height_mm"],
            job["margin_top_mm"], job["margin_right_mm"],
            job["margin_bottom_mm"], job["margin_left_mm"],
            job["fit_content"],
            transform_scale=job.get("transform_scale", 1.0),
            transform_rotation_deg=job.get("transform_rotation_deg", 0.0),
            transform_offset_x_mm=job.get("transform_offset_x_mm", 0.0),
            transform_offset_y_mm=job.get("transform_offset_y_mm", 0.0),
            transform_mirror_x=job.get("transform_mirror_x", False),
            transform_mirror_y=job.get("transform_mirror_y", False),
            machine_auto_rotate=config.MACHINE_AUTO_ROTATE,
        )
        if _crop_to_paper(job, _calibration_layers_ink(job)):
            _apply_line_order(cal_svg, {**job, "line_order": "off"}, "cal", crop=True)
        # The run's own absorb scale, not one measured from the calibration
        # marks: they exist to be read against the artwork they accompany, so
        # they have to sit in the same frame it does.
        cal_machine = config.active_machine()
        axis_skew.apply_axis_skew(
            cal_svg, cal_machine["skew_deg"], cal_machine.get("skew_true_axis", "x"),
            job["paper_width_mm"], job["paper_height_mm"], _run_absorb_scale)
        stopped, output_svg = _run_stage(cal_svg, "plot", job)
    except IndexError:
        log.warning("plotink IndexError during calibration plot")
        return
    except Exception:
        log.exception("calibration plot setup failed")
        return

    if stopped in _PAUSED_CODES and _cancel_flag.is_set():
        # User cancelled mid-calibration. Home from where we stopped, then
        # leave _cancel_flag set so the caller cancels the main job.
        resume_path = svg_path.with_name(f"{job['svg_id']}.cal.resume.svg")
        try:
            resume_path.write_text(output_svg, encoding="utf-8")
            _run_stage(resume_path, "res_home", job)
        except Exception:
            log.exception("calibration cancel: res_home failed")
        try:
            resume_path.unlink(missing_ok=True)
        except OSError:
            pass
        return

    if stopped != STOPPED_COMPLETED:
        # Treat anything other than success/cancel as an unhelpful warning —
        # the user is right there, can re-run calibration or continue.
        log.warning("calibration plot ended with stopped=%s", stopped)


def _run_calibration_file_phase(job_id: str, filename: str) -> None:
    """Plot a standalone SVG from the calibration/ library, transformed onto
    the job's current paper/margins/origin-nudge. Same self-contained side-plot
    shape as _run_calibration_phase, for a file that isn't part of the job."""
    job = state.get_job(job_id)
    if job is None:
        return
    src = config.CALIBRATION_DIR / filename
    if not src.is_file():
        log.warning("calibration file vanished: %s", filename)
        return

    state.update_job(job_id, status="plotting_calibration", plotting_started_at=time.time())

    scratch = _uploads() / f"_calfile_{job['svg_id']}.svg"
    output_svg = ""
    stopped = STOPPED_COMPLETED
    try:
        # A pending origin nudge is already realized physically by the
        # carriage jog in nudge_origin — see the matching note in
        # _run_calibration_phase — so it isn't added into the transform here.
        svg_utils.transform_to_paper(
            src, scratch,
            job["paper_width_mm"], job["paper_height_mm"],
            job["margin_top_mm"], job["margin_right_mm"],
            job["margin_bottom_mm"], job["margin_left_mm"],
            # The calibration file's own page size rarely matches the job's
            # configured paper exactly, so always fit it to the actual sheet
            # rather than trusting the job's fit_content preference (which is
            # about the job's own artwork, not this diagnostic overlay).
            fit_content=True,
            transform_scale=job.get("transform_scale", 1.0),
            transform_rotation_deg=job.get("transform_rotation_deg", 0.0),
            transform_offset_x_mm=job.get("transform_offset_x_mm", 0.0),
            transform_offset_y_mm=job.get("transform_offset_y_mm", 0.0),
            transform_mirror_x=job.get("transform_mirror_x", False),
            transform_mirror_y=job.get("transform_mirror_y", False),
            # Reconcile the calibration file's orientation to the job's paper
            # regardless of the machine-wide auto-rotate setting: any value
            # other than "off" makes _auto_rotation_deg rotate mismatched
            # content 90° to match the page, which is what keeps all four
            # corner marks on a landscape-drawn file lined up with a
            # portrait-configured (or vice versa) paper. Using config.MACHINE_
            # AUTO_ROTATE here left this unreconciled whenever that setting
            # was "off" (the default), which is why only the one corner that
            # happened to already be in-bounds ever plotted.
            machine_auto_rotate="portrait",
        )
        if _crop_to_paper(job, _calibration_file_ink(job, src)):
            _apply_line_order(scratch, {**job, "line_order": "off"}, "calfile", crop=True)
        # Same frame as the artwork — see _run_calibration_phase.
        calfile_machine = config.active_machine()
        axis_skew.apply_axis_skew(
            scratch, calfile_machine["skew_deg"],
            calfile_machine.get("skew_true_axis", "x"),
            job["paper_width_mm"], job["paper_height_mm"], _run_absorb_scale)
        stopped, output_svg = _run_stage(scratch, "plot", job)
    except IndexError:
        log.warning("plotink IndexError during calibration-file plot")
        return
    except Exception:
        log.exception("calibration-file plot setup failed")
        return
    finally:
        scratch.unlink(missing_ok=True)

    if stopped in _PAUSED_CODES and _cancel_flag.is_set():
        resume_path = _uploads() / f"_calfile_{job['svg_id']}.resume.svg"
        try:
            resume_path.write_text(output_svg, encoding="utf-8")
            _run_stage(resume_path, "res_home", job)
        except Exception:
            log.exception("calibration-file cancel: res_home failed")
        finally:
            resume_path.unlink(missing_ok=True)
        return

    if stopped != STOPPED_COMPLETED:
        log.warning("calibration-file plot ended with stopped=%s", stopped)


def _resume_job(job_id: str) -> None:
    """Resume a job left in 'paused' by a service restart.

    Skips the planning/re-staging block of _run_job: the job's stages list and
    current_stage_index are already on disk. If a resume_path is set we
    continue from that partial SVG via res_plot; otherwise we're at a clean
    stage boundary (an awaiting_pen_change checkpoint) and the next stage is
    re-rendered fresh.
    """
    job = state.get_job(job_id)
    if job is None:
        return
    svg_path = _effective_svg_path(job)
    first_mode = "res_plot" if job.get("resume_path") else "plot"
    _run_staged_loop(job_id, svg_path, first_mode=first_mode)


def _same_tool(prev: dict, nxt: dict) -> bool:
    """Whether two stages are drawn with the same physical pen, for the
    "don't pause between same-pen layers" option. Strict: both stages must
    carry a resolved ``(colour, width)`` pair (see svg_utils.layer_pens) and
    the pairs must be equal, and both must name the same library pen (or
    neither one) — a different pen setup means a different pen in the holder.
    An unresolved pen on either side keeps the pause."""
    pen = prev.get("pen")
    return (pen is not None and pen == nxt.get("pen")
            and prev.get("pen_id") == nxt.get("pen_id"))


def _stage_pen_label(job: dict, stage: dict | None) -> str | None:
    """How to name the pen a stage wants, for a notification.

    Prefers the name the user gave it in the pen library, which is what they
    actually reach for ("Uni Posca 0.5 terracotta"). Falls back to the
    resolved (colour, width) pair when no pen is assigned, and to None when
    the stage's layers disagree — a multi-layer stage only has one pen if
    every layer names the same one. Mirrors stagePenName() in static/app.js;
    both answer the same question and must not drift apart.
    """
    if not stage:
        return None
    by_index = {s.get("index"): s.get("pen_name")
                for s in (job.get("layer_selections") or [])}
    names = [by_index.get(i) for i in (stage.get("layer_indices") or [])]
    if names and all(names) and len(set(names)) == 1:
        return names[0]
    pen = stage.get("pen")
    if pen and len(pen) == 2:
        colour, width = pen
        return f"{width} mm {colour}" if colour and width else None
    return None


def _build_stages(job: dict, svg_path: Path) -> list[dict]:
    """Split a job's selected layers into plot stages: one stage per layer
    when pause_between_layers is on (or any layer carries a job-control
    override — see _stage_overrides, which forces per-layer staging so the
    override can actually take effect), else one combined stage. Entries
    with `selected: false` represent layers the user has toggled off in the
    UI but whose metadata (name/type) is still worth preserving — skipped
    here when planning the plot.

    Also tags each per-layer stage with the (colour, width) "pen" that draws
    it, for the skip_same_pen_pause gate ("don't pause between consecutive
    layers using the same pen colour and width") — read from the
    un-optimized source (vpype flattens colour/width away) and overlaid with
    the layer panel's per-layer colour/width overrides (job["layer_styles"]),
    plus the library "pen_id" assigned to it, if any.

    Shared by _run_job (the real staged loop) and compute_preview (the
    background time/distance estimate), so both agree on exactly where a
    plot's stage boundaries fall.
    """
    selections = [s for s in job["layer_selections"] if s.get("selected", True)]
    pause_between = job.get("pause_between_layers", True)

    # A per-layer job-control override only takes effect if its layer is
    # plotted as its own stage (one plot_run = one set of values), so any
    # override forces per-layer staging even when pause_between_layers is off.
    has_override = any(any(k in s for k in _JOB_CONTROL_KEYS) for s in selections)
    if len(selections) > 1 and (pause_between or has_override):
        stages = [{
            "layer_indices": [s["index"]],
            "labels": [s["label"]],
            "status": "pending",
            **_stage_overrides(s),
        } for s in selections]
    else:
        # One combined stage. Values can't vary within a single plot_run, so
        # only a lone selected layer can still carry its own override.
        overrides = _stage_overrides(selections[0]) if len(selections) == 1 else {}
        stages = [{
            "layer_indices": [s["index"] for s in selections],
            "labels": [s["label"] for s in selections],
            "status": "pending",
            **overrides,
        }]

    if job.get("skip_same_pen_pause") and pause_between and len(stages) > 1:
        try:
            pens = svg_utils.layer_pens(svg_path)
        except Exception:
            log.warning("layer_pens failed for job %s; keeping every pause",
                        job.get("job_id"), exc_info=True)
            pens = {}
        pens = svg_utils.layer_pens_with_styles(pens, job.get("layer_styles"))
        pen_ids = {s["index"]: s.get("pen_id") for s in selections}
        for st in stages:
            if len(st["layer_indices"]) == 1:
                idx = st["layer_indices"][0]
                st["pen"] = pens.get(idx)
                st["pen_id"] = pen_ids.get(idx)

    return stages


def _run_job(job_id: str) -> None:
    """Optimize (optional) + plan + plot one job, possibly across multiple
    stages with pen-change pauses between."""
    job = state.get_job(job_id)
    if job is None:
        return

    svg_path = _uploads() / f"{job['svg_id']}.svg"
    stages = _build_stages(job, svg_path)

    # Pre-flight check: refuse to touch hardware if a leftover manual jog
    # (see manual_jog) pushes the artwork's ink off the *bed*. AxiDraw has no
    # hardware home switches, so wherever the carriage physically sits when a
    # plot starts becomes its new logical (0, 0) — an un-homed manual jog is
    # a real, invisible-in-preview physical origin shift, unlike the job's
    # own offset/scale/rotation/fit-to-page, which the preview already shows.
    # Running past the *paper* edge but still on the bed is a deliberate crop,
    # not blocked here (see _delta_correction_mm); _apply_plot_bounds is the
    # backstop that still clips a plot at the rail if one gets this far.
    #
    # The check needs the drawing's measured ink, and on a cold ink cache —
    # right after a restart, which is also when a half-plotted sheet is most
    # likely still on the bed — that means waiting for a full vpype read of
    # the document. Say so first: the job still reads `ready` here, so
    # without this the card sits silent for up to a minute with nothing to
    # explain it, in a UI that names every other stage it is blocked on.
    # plan_status is restored either way; the run's own planning phase below
    # sets it properly from there.
    manual_x, manual_y = state.manual_origin_offset()
    prior_plan_status = job.get("plan_status")
    state.update_job(job_id, plan_status="measuring")
    try:
        correction = _delta_correction_mm(job, svg_path, manual_x, manual_y)
    finally:
        state.update_job(job_id, plan_status=prior_plan_status)
    if correction is not None:
        cx, cy = correction
        _fail(job_id,
              f"A leftover manual jog puts the artwork off the bed. "
              f"Nudge back by ({cx:+.1f}, {cy:+.1f}) mm to bring it "
              "onto the bed, then plot again.",
              "manual_jog_off_bed", {"dx": f"{cx:+.1f}", "dy": f"{cy:+.1f}"},
              jog_hint_dx_mm=cx, jog_hint_dy_mm=cy)
        return

    # The same question asked of what will actually be commanded: the ink cut
    # at the paper, through the skew correction, from where the carriage
    # stands. Past the paper is fine — that is the correction drawing into the
    # room left around the sheet — but past the bed the driver would clip it,
    # so refuse instead of plotting a drawing with a piece missing.
    off_bed = _skew_off_bed_mm(job, _job_ink_bounds(job, svg_path),
                               _absorb_scale_for_run(job))
    if off_bed is not None:
        dx, dy = off_bed
        _fail(job_id,
              "The drawing would run off the bed (skew correction included). "
              f"Move it by ({dx:+.1f}, {dy:+.1f}) mm, then plot again. "
              "Nothing was sent to the plotter.",
              "ink_off_bed", {"dx": f"{dx:+.1f}", "dy": f"{dy:+.1f}"})
        return

    optimized = _run_optimize_phase(job_id, svg_path, stages)
    if optimized is None:
        return  # phase already marked the job as cancelled/failed
    svg_path = optimized

    # --- Planning (preview) -------------------------------------------------
    # Fast path: if the plan queue already populated _preview_cache for every
    # stage (and the job's estimate fields), don't flip to "planning" — go
    # straight from optimizing/queued to plotting via _run_staged_loop.
    # Avoids a stale estimate flicker and a one-frame "Planning" pill in the UI.
    cached_estimate = _cached_preview(job, svg_path, stages)

    if cached_estimate is not None:
        state.update_job(job_id,
                         stages=stages,
                         current_stage_index=0,
                         started_at=time.time(),
                         plotting_started_at=None,
                         run_elapsed_seconds=0.0,
                         resume_path=None,
                         error=None, error_code=None, error_params=None,
                         plan_status="ready",
                         **_estimate_fields(cached_estimate))
    else:
        state.update_job(job_id,
                         stages=stages,
                         current_stage_index=0,
                         status="planning",
                         started_at=time.time(),
                         plotting_started_at=None,
                         run_elapsed_seconds=0.0,
                         resume_path=None,
                         error=None, error_code=None, error_params=None,
                         estimated_total_seconds=None,
                         progress_total_seconds=None,
                         distance_pendown_m=None,
                         distance_total_m=None,
                         pen_lifts=None,
                         stage_estimates=None)

        # Already known to be unmeasurable: refuse without spending another
        # minute and another gigabyte rediscovering it. plan_status is reset to
        # "pending" whenever the job is edited (plan_queue.enqueue), including
        # when optimization settings change the effective document, so this
        # cannot latch on a drawing the user has since simplified.
        if job.get("plan_status") == "too_complex":
            log.warning("plot: job %s refused, previously measured too complex", job_id)
            svg_complexity.request(svg_path)
            _fail(job_id,
                  "This drawing is too complex for this machine to plan. "
                  "Nothing was sent to the plotter. See the card for which "
                  "vpype setting would bring it into range.",
                  "too_complex", resume_path=None)
            return

        try:
            estimate = compute_preview(job, svg_path)
        except DrawingTooComplex as exc:
            # This is the one refusal that has to happen here rather than
            # downstream. _run_stage hands the document to pyaxidraw
            # *in-process*, so a drawing that cannot be measured inside a
            # killable subprocess cannot be planned inside the server either —
            # and there it would take the whole service down mid-stroke, with
            # the pen still on the paper. Nothing has been sent to the plotter
            # at this point, and nothing will be.
            log.warning("plot: job %s too complex to plan: %s", job_id, exc)
            svg_complexity.request(svg_path)
            _fail(job_id,
                  "This drawing is too complex for this machine to plan. "
                  "Nothing was sent to the plotter. See the card for which "
                  "vpype setting would bring it into range.",
                  "too_complex", resume_path=None,
                  plan_status="too_complex", plan_error=str(exc))
            return

        if _cancel_flag.is_set():
            state.update_job(job_id, status="cancelled")
            return

        if estimate:
            state.update_job(job_id, plan_status="ready", **_estimate_fields(estimate))

    # A cancel that landed during the optimize/plan phases while the job was
    # still showing as `queued` (the plan-cache fast path never flips it to
    # `planning`) has nothing else to act on — catch it before touching hardware.
    if _cancel_flag.is_set():
        _cancel_flag.clear()
        state.update_job(job_id, status="cancelled")
        return

    # --- Stages -------------------------------------------------------------
    _run_staged_loop(job_id, svg_path, first_mode="plot")


def _run_staged_loop(job_id: str, svg_path: Path, first_mode: str) -> None:
    # Start a plot recording at the genuine beginning of a fresh run only
    # (not a res_plot resume, and not a mid-job stage past the first). A
    # camera problem should never block a plot, so failures here are logged,
    # not raised.
    job = state.get_job(job_id)
    if (job and job.get("record_plot") and first_mode == "plot"
            and job.get("current_stage_index", 0) == 0):
        try:
            camera.start_recording(
                job_id, mode=job.get("record_mode"),
                timelapse_interval_s=job.get("record_timelapse_interval_s"),
                speed_multiplier=job.get("record_speed_multiplier"),
            )
        except RuntimeError:
            log.warning("camera: could not start recording for job %s", job_id, exc_info=True)

    # Resolve "absorb" mode's shrink once, here, before any stage renders:
    # every stage of this run and every calibration side-plot inside it has to
    # be scaled by the same number or the layers stop registering with each
    # other. Cleared at the end of the run, so nothing outside one leaks it.
    global _run_absorb_scale, _run_crop_to_paper, _run_pen_offset
    # The carriage may already stand on a pen's offset (see
    # jog_to_pen_paper_origin): the first stage moves only the difference.
    _run_pen_offset = state.carriage_pen_offset()
    _run_absorb_scale = _absorb_scale_for_run(job) if job else 1.0
    _run_crop_to_paper = _crop_to_paper_for_run(job) if job else False
    want_motor_disable = bool(job and job.get("disable_motors_on_complete"))
    want_park = bool(job and job.get("park_on_complete"))

    # Origin nudge is session-only: whatever the pen-change pauses in this run
    # accumulated is undone as soon as the run ends (completed/cancelled/
    # failed) so the next run starts from the job's own saved offset again.
    try:
        _run_staged_loop_impl(job_id, svg_path, first_mode)
    finally:
        _run_absorb_scale = 1.0
        _run_crop_to_paper = False
        _undo_origin_nudge()
        _run_pen_offset = (0.0, 0.0)
        _drop_carriage_pen_offset()
        _reestimate_on_resume.discard(job_id)
        _clear_side_action_state()
        if camera.is_recording_job(job_id):
            camera.stop_recording()
        # Last things, after the nudge walk-back above has done any moving of
        # its own, and only if the job actually finished (not on cancel/
        # failure): park the carriage at the far corner, then cut motor torque
        # there — that order, so the motors are not cut before the park move.
        # The job record is gone by now when delete_on_complete also fired —
        # that only happens on the completed path, so a missing job means
        # completed.
        if want_park or want_motor_disable:
            done = state.get_job(job_id)
            if done is None or done.get("status") == "completed":
                if want_park:
                    _park_after_completion(job_id)
                if want_motor_disable:
                    _disable_motors_after_completion(job_id)


def _run_staged_loop_impl(job_id: str, svg_path: Path, first_mode: str) -> None:
    mode = first_mode
    while True:
        job = state.get_job(job_id)
        if job is None:
            return
        i = job["current_stage_index"]
        if i >= len(job["stages"]):
            state.update_job(job_id, status="completed", resume_path=None)
            # A finished job sinks to the bottom of the pile, so the queue's
            # top is always the next thing to plot.
            state.move_job_to_end(job_id)
            return

        stage = job["stages"][i]
        # This stage's own job-control overrides (if any), seeded onto the
        # job record below exactly once — when the stage is entered fresh,
        # never on a res_plot resume of a stage already in progress, so a
        # live edit made during a physical mid-stage pause survives the
        # resume instead of being reseeded back to the layer's pen values.
        stage_overrides: dict = {}

        if mode == "res_plot":
            current_svg = Path(job["resume_path"])
        else:
            # Rendering happens before any hardware is touched, and a bad
            # document (an unparseable viewBox, a truncated file) raises here.
            # Unhandled, that exception unwinds all the way to _run_loop,
            # which logs and returns — leaving the job sitting in its
            # pre-plot status with an empty error field and no worker thread
            # left to move it, so every later Plot click just repeats the
            # crash. Fail the job instead: the user gets a reason, and the
            # queue survives to run the next one.
            try:
                filtered = svg_path.with_name(f"{job['svg_id']}.s{i}.filt.svg")
                # Drawable content that belongs to no layer has no stage of its
                # own, and every stage re-renders from the same source — so it
                # goes in the first stage only, or it gets drawn once per stage,
                # over itself, while the preview shows it once.
                svg_utils.filter_to_layers(svg_path, stage["layer_indices"], filtered,
                                           include_orphans=(i == 0))
                current_svg = svg_path.with_name(f"{job['svg_id']}.s{i}.svg")
                # A fine origin nudge dialed in at a pen-change pause (see
                # nudge_origin) is already realized physically — the carriage
                # sits wherever the jog left it, and pyaxidraw treats that as
                # its own zero for this stage's plot (no home switches to know
                # otherwise). Baking the nudge into this transform too would
                # apply it a second time on top of the jog that already moved
                # the carriage.
                svg_utils.transform_to_paper(
                    filtered, current_svg,
                    job["paper_width_mm"], job["paper_height_mm"],
                    job["margin_top_mm"], job["margin_right_mm"],
                    job["margin_bottom_mm"], job["margin_left_mm"],
                    job["fit_content"],
                    transform_scale=job.get("transform_scale", 1.0),
                    transform_rotation_deg=job.get("transform_rotation_deg", 0.0),
                    transform_offset_x_mm=job.get("transform_offset_x_mm", 0.0),
                    transform_offset_y_mm=job.get("transform_offset_y_mm", 0.0),
                    transform_mirror_x=job.get("transform_mirror_x", False),
                    transform_mirror_y=job.get("transform_mirror_y", False),
                    machine_auto_rotate=config.MACHINE_AUTO_ROTATE,
                )
                # On the page as placed, not as the skew correction commands it:
                # that shear is the machine's defect, not where the ink lands.
                # It can take a while on a Pi, and the job still reads as
                # ready / at a pen change meanwhile, so say what it is doing;
                # _cancel_flag kills it (see the cancel check below).
                sorting = job.get("line_order", "off") != "off" or _run_crop_to_paper
                prior_plan_status = job.get("plan_status")
                if sorting:
                    state.update_job(job_id, plan_status="preparing")
                try:
                    _apply_line_order(current_svg, job,
                                      "-".join(str(n) for n in stage["layer_indices"]),
                                      cancel_event=_cancel_flag, crop=_run_crop_to_paper,
                                      serialize=False)
                finally:
                    if sorting:
                        state.update_job(job_id, plan_status=prior_plan_status)
                stage_machine = config.active_machine()
                axis_skew.apply_axis_skew(
                    current_svg, stage_machine["skew_deg"],
                    stage_machine.get("skew_true_axis", "x"),
                    job["paper_width_mm"], job["paper_height_mm"], _run_absorb_scale)
            except Exception:
                # A Cancel that landed during the sort killed its subprocess; that
                # is the user's cancel, not a bad document.
                if _cancel_flag.is_set():
                    _cancel_flag.clear()
                    state.update_job(job_id, status="cancelled", resume_path=None)
                    return
                log.exception("could not render stage %s of job %s", i, job_id)
                _fail(job_id,
                      "Could not prepare this layer for plotting — the SVG "
                      "may be malformed. Nothing was sent to the plotter.",
                      "layer_prepare_failed", resume_path=None)
                return
            # A Cancel pressed while the stage was being prepared — after
            # Continue, or on the plan-cache path where the job still reads
            # "ready" — only set the flag: nothing between here and the plot
            # looks at it again, so without this the whole stage was drawn.
            # Nothing has moved yet, so there is nothing to home.
            if _cancel_flag.is_set():
                _cancel_flag.clear()
                state.update_job(job_id, status="cancelled", resume_path=None)
                return
            # Re-read before seeding: the render can take a while, and a knob
            # edited at the pause meanwhile was written onto this stage (see
            # _persist_paused_edit) — the snapshot from the top of the loop
            # would seed the pen's old values over it.
            job = state.get_job(job_id)
            if job is None:
                return
            stage = job["stages"][i]
            stage_overrides = _stage_overrides(stage)
            try:
                _apply_stage_pen_offset(job, stage)
            except Exception:
                log.exception("could not apply the pen offset for stage %s of job %s", i, job_id)
                _fail(job_id,
                      "Could not move the carriage by this pen's origin offset. "
                      "Check the plotter is on and connected.",
                      "pen_offset_failed", resume_path=None)
                return

        # Flag this stage as current on the job's stages list. Also seeds
        # stage_overrides (see above) onto the job's own job-control fields —
        # the "load once" half of loads-once-then-live-editable: _run_stage
        # reads those fields straight off job, and nothing touches them again
        # until the next stage's own seeding, so a live edit made via
        # /queue/live-settings during this stage sticks until then.
        new_stages = [dict(s) for s in job["stages"]]
        new_stages[i] = dict(new_stages[i], status="current")
        # A stage entered fresh re-bases the progress bar on the time the
        # stages behind really took (see _progress_total_at_stage). Not on a
        # resume: the stage is part-drawn, and the bar already accounts for it.
        rebase = {}
        if mode != "res_plot":
            total = _progress_total_at_stage(job, i)
            if total is not None:
                rebase["progress_total_seconds"] = total
        job = state.update_job(job_id,
                               stages=new_stages,
                               status="plotting",
                               plotting_started_at=time.time(),
                               **rebase,
                               **stage_overrides)
        if job is None:
            return  # job was deleted out from under this run
        _reestimate_if_edited_while_paused(job_id)

        try:
            stopped, output_svg = _run_stage(current_svg, mode, job)
        except IndexError:
            log.warning("plotink IndexError; treating as plotter-not-ready")
            _fail(job_id,
                  "Plotter not ready. Wait a moment after power-on and try again.",
                  "plotter_not_ready")
            return
        # The pen has stopped moving for this stage, whatever the outcome —
        # close the span so the progress bar keeps counting the run rather
        # than restarting at the next stage boundary.
        _bank_run_time(job_id)

        if stopped in _PAUSED_CODES:
            resume_path = svg_path.with_name(f"{job['svg_id']}.s{i}.resume.svg")
            try:
                resume_path.write_text(output_svg, encoding="utf-8")
            except OSError:
                # The plotter has already physically stopped at this point —
                # if we can't save resume progress (e.g. disk full), the job
                # must still leave 'plotting' or it's stuck there forever with
                # no worker thread left to move it (every future pause/cancel
                # click 409s on an invalid transition until a service restart).
                log.exception("failed to write resume SVG for job %s", job_id)
                _cancel_flag.clear()
                _stop_button_poll()
                _fail(job_id,
                      "Could not save plot progress (disk full or write "
                      "error). The plotter has stopped physically; home it "
                      "manually before starting another job.",
                      "progress_write_failed", resume_path=None)
                return
            if _cancel_flag.is_set():
                _cancel_flag.clear()
                state.update_job(job_id, status="homing", resume_path=str(resume_path))
                try:
                    _run_stage(resume_path, "res_home", job)
                except Exception:
                    log.exception("res_home failed")
                state.update_job(job_id, status="cancelled", resume_path=None)
                return
            state.update_job(job_id, status="paused", resume_path=str(resume_path))
            _start_button_poll(job_id)
            if camera.is_recording_job(job_id):
                camera.pause_recording()
            # Wait for either resume or cancel via /resume or /cancel
            # We poll the status: when it flips to plotting, continue the loop.
            # When it flips to homing/cancelled, exit.
            while True:
                current = state.get_job(job_id)
                if current is None:
                    return
                st = current["status"]
                if st == "plotting":
                    _stop_button_poll()
                    if camera.is_recording_job(job_id):
                        camera.resume_recording()
                    mode = "res_plot"
                    break
                if st in ("cancelled", "homing"):
                    _stop_button_poll()
                    if st == "cancelled":
                        return
                    # homing
                    try:
                        _run_stage(Path(current["resume_path"]), "res_home", job)
                    except Exception:
                        log.exception("res_home failed")
                    state.update_job(job_id, status="cancelled", resume_path=None)
                    return
                time.sleep(0.1)
            continue

        if stopped != STOPPED_COMPLETED:
            code, params = _stopped_code(stopped)
            _fail(job_id, _format_stopped(stopped), code, params)
            return

        # Stage complete
        new_stages = [dict(s) for s in state.get_job(job_id)["stages"]]
        new_stages[i] = dict(new_stages[i], status="done")
        next_i = i + 1
        state.update_job(job_id, stages=new_stages, current_stage_index=next_i, resume_path=None)
        if config.WEBHOOK_ON_LAYER_COMPLETE:
            notify.fire("layer_complete", job,
                        stage_label=", ".join(new_stages[i].get("labels", [])),
                        stage_index=i, stage_count=len(new_stages))

        if next_i < len(new_stages):
            # "Don't pause between same-pen layers": if the finished stage and
            # the next one are drawn with the same pen (same colour + width,
            # same library pen), there is nothing to swap — roll straight on.
            skip_pause = (job.get("skip_same_pen_pause")
                          and _same_tool(new_stages[i], new_stages[next_i]))
            if (job.get("pause_between_layers", True) and len(new_stages) > 1
                    and not skip_pause):
                # Manual-only pause: no button polling here (see
                # _BUTTON_ACTIVE_STATUSES) — only /queue/continue (UI/API)
                # resumes it, giving the user a chance to calibrate, jog the
                # pen, and nudge the origin first.
                state.update_job(job_id, status="awaiting_pen_change")
                _raise_pen_to_default()
                # Fired here and not beside layer_complete above: this is the
                # only point that knows a human is actually needed. By now
                # pause_between_layers and skip_same_pen_pause have both been
                # evaluated, so there is no notification for a boundary that
                # rolls straight on, and none for the last layer.
                if config.WEBHOOK_ON_PEN_CHANGE:
                    notify.fire("pen_change", job,
                                next_pen=_stage_pen_label(job, new_stages[next_i]),
                                stage_index=next_i, stage_count=len(new_stages))
                if camera.is_recording_job(job_id):
                    camera.pause_recording()
                while True:
                    _continue_event.wait()
                    _continue_event.clear()
                    if _cancel_flag.is_set():
                        _cancel_flag.clear()
                        state.update_job(job_id, status="cancelled")
                        return
                    if _calibrate_event.is_set():
                        _calibrate_event.clear()
                        global _calibration_filename
                        filename, _calibration_filename = _calibration_filename, None
                        # The calibration is drawn with the pen just fitted,
                        # so it stands on that pen's offset; the stage then
                        # finds it already applied and does not move again.
                        try:
                            _apply_stage_pen_offset(job, new_stages[next_i])
                        except Exception:
                            log.exception("could not apply the pen offset before calibrating")
                        if filename:
                            _run_calibration_file_phase(job_id, filename)
                        else:
                            _run_calibration_phase(job_id, svg_path)
                        if _cancel_flag.is_set():
                            _cancel_flag.clear()
                            state.update_job(job_id, status="cancelled",
                                             resume_path=None)
                            return
                        # Back to the pause point; loop and wait for the next
                        # continue / calibrate / cancel. Recording (if this
                        # job owns it) stays paused throughout — the
                        # calibration side-plot isn't part of the deliverable.
                        state.update_job(job_id, status="awaiting_pen_change")
                        _raise_pen_to_default()
                        continue
                    # Plain continue → break out and run the next stage.
                    if camera.is_recording_job(job_id):
                        camera.resume_recording()
                    break
            mode = "plot"
            continue
        # No more stages
        state.update_job(job_id, status="completed", resume_path=None)
        delete_after = job.get("delete_on_complete", False)
        if not delete_after:
            # A finished job sinks to the bottom of the pile — skipped when
            # it is about to be deleted anyway.
            state.move_job_to_end(job_id)
        if config.WEBHOOK_ON_JOB_COMPLETE:
            notify.fire("job_complete", job)
        if delete_after:
            from .main import delete_svg_files
            svg_id = job.get("svg_id")
            state.remove_job(job_id)
            delete_svg_files(svg_id)
        return


# Cancel-aware cancel from the 'homing' status:
# We piggyback on the _cancel_flag path above. If user clicks cancel while
# paused, the cancel branch inside the pause-wait converts the paused job to
# homing, runs res_home, then cancelled. The worker never blocks uninterruptibly.
