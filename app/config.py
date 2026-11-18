"""Runtime configuration.

Loads from a JSON file on disk (writable by the service user) and falls back
to the PLOTTER_MODEL environment variable and hardcoded defaults. Edits from
the UI persist to the JSON file.

Settings are described once in the ``_SETTINGS`` table; load / snapshot /
update derive everything from it. Adding a new setting is a one-line change.
External callers keep accessing values as module-level uppercase attributes
(e.g. ``config.PLOTTER_MODEL``) — the table writes them via ``globals()``.
"""
import json
import logging
import math
import os
import re
import secrets
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = BASE_DIR / "config.json"
VERSION_PATH = BASE_DIR / "VERSION"
# User-maintained library of standalone calibration-test SVGs (pen-pressure
# grids, alignment marks, etc.), run from an awaiting_pen_change pause. Not
# tied to any particular job.
CALIBRATION_DIR = BASE_DIR / "calibration"
CALIBRATION_DIR.mkdir(parents=True, exist_ok=True)

# Wall-clock cap on one expert-mode vpype run (app/svg_optimize.py
# run_custom_pipeline). Raw user-typed commands aren't otherwise bounded, and
# a stuck subprocess would hold the single heavy-work slot (app/workload.py)
# indefinitely. Not user-configurable — there's no UI need for it.
OPTIMIZE_EXPERT_TIMEOUT_S = 180


def _read_version() -> str:
    try:
        return VERSION_PATH.read_text().strip() or "unknown"
    except OSError:
        return "unknown"


APP_VERSION: str = _read_version()


_HEX_COLOR_RE = re.compile(r"^#[0-9a-f]{6}$")


def _valid_saved_pen_colors(v: Any) -> bool:
    """A JSON-array string of at most 24 ``#rrggbb`` colours. Stored as text so
    it fits the scalar ``_Setting`` table (the ``machines`` list is the only
    structured setting, and it is special-cased). main normalises the array
    before it gets here; this guards a hand-edited config.json."""
    if not isinstance(v, str):
        return False
    try:
        items = json.loads(v)
    except ValueError:
        return False
    return (isinstance(items, list) and len(items) <= 24
            and all(isinstance(c, str) and _HEX_COLOR_RE.match(c) for c in items))


@dataclass(frozen=True)
class _Setting:
    name: str                                # snake_case key in config.json
    type: type                               # int, bool, float, or str
    default: Any
    validate: Callable[[Any], bool] | None = None  # returns True if value is acceptable


_SETTINGS: list[_Setting] = [
    _Setting("plotter_model", int, int(os.environ.get("PLOTTER_MODEL", "2")),
             lambda v: 1 <= v <= 8),
    _Setting("pause_between_layers_default", bool, True),
    # Default for a new job's "don't pause between consecutive layers that use
    # the same pen colour and width" checkbox (nested under pause-between-layers).
    _Setting("skip_same_pen_pause_default", bool, False),
    # How a newly created job derives its layer rows / plot stages from the SVG:
    # "layer" (Inkscape layers, the default), "group" (children of the root
    # group), or "pen" (one stage per stroke width + colour). Only seeds new
    # jobs — each job card can switch mode while it's being prepared.
    _Setting("layer_mode_default", str, "layer",
             lambda v: v in ("layer", "group", "pen")),
    _Setting("delete_on_complete_default", bool, False),
    # Default for a new job's "disable motors on completion" checkbox — kill
    # torque to the XY steppers once a plot finishes back at the origin so they
    # don't sit warm holding position. Set in Settings → Job Options.
    _Setting("disable_motors_on_complete_default", bool, False),
    # Default for a new job's "park at the far corner on completion" checkbox
    # — walk the carriage to the bed corner opposite the origin (less
    # plot_worker.PARK_MARGIN_MM) once a plot finishes, out of the way of the
    # sheet. Runs before the motors are disabled, if that is on too.
    _Setting("park_on_complete_default", bool, False),
    _Setting("speed_pendown_default", int, 25, lambda v: 1 <= v <= 110),
    _Setting("speed_penup_default", int, 75, lambda v: 1 <= v <= 110),
    _Setting("acceleration_default", int, 75, lambda v: 1 <= v <= 100),
    # Pen-up acceleration, split out from the shared `acceleration` factor:
    # pyaxidraw's one `accel` option scales the pen-down and pen-up rates
    # together, so this drives ad.params.accel_rate_pu directly (see
    # plot_worker._run_stage). Defaults to acceleration_default so an existing
    # config that only set `acceleration` plots identically.
    _Setting("acceleration_penup_default", int, 75, lambda v: 1 <= v <= 100),
    # Cornering speed factor (pyaxidraw ad.params.cornering, raw pass-through).
    # Higher = the planner rounds a sharp corner more, so the pen keeps more
    # speed through the junction and dwells less — less ink pooling at corners.
    _Setting("cornering_default", int, 10, lambda v: 1 <= v <= 100),
    # User-defined envelope for every pen-height control (Settings sliders, each
    # job's pen up/down, the pen-change-pause test moves, the public
    # /queue/pen-height API). Was hard-coded 29–85 everywhere; main.py clamps
    # against these and rejects a save where min >= max. The 29/85 defaults keep
    # existing configs plotting identically.
    _Setting("pen_pos_min", int, 29, lambda v: 0 <= v <= 100),
    _Setting("pen_pos_max", int, 85, lambda v: 0 <= v <= 100),
    _Setting("pen_pos_up_default", int, 60, lambda v: 0 <= v <= 100),
    _Setting("pen_pos_down_default", int, 30, lambda v: 0 <= v <= 100),
    # Servo raise/lower speed (ad.options.pen_rate_raise / pen_rate_lower). A
    # faster lower rate spends less time with the nib planted before the first
    # stroke move — smaller starting dot.
    _Setting("pen_rate_lower_default", int, 50, lambda v: 1 <= v <= 100),
    _Setting("pen_rate_raise_default", int, 75, lambda v: 1 <= v <= 100),
    # Extra dwell (ms) after the pen finishes lowering / raising, before motion
    # resumes (ad.options.pen_delay_down / pen_delay_up). Negative overlaps the
    # move with the servo travel — a negative pen_delay_down trims the starting
    # dot.
    _Setting("pen_delay_down_default", int, 0, lambda v: -500 <= v <= 500),
    _Setting("pen_delay_up_default", int, 0, lambda v: -500 <= v <= 500),
    _Setting("optimize_svg_default", bool, True),
    _Setting("optimize_svg_tolerance_default_mm", float, 0.10,
             lambda v: 0.01 <= v <= 10.0),
    _Setting("optimize_svg_linemerge_default", bool, True),
    _Setting("optimize_svg_linesimplify_default", bool, True),
    _Setting("optimize_svg_linesort_default", bool, True),
    _Setting("optimize_svg_reloop_default", bool, True),
    # Default drawing order for a new job (see app/line_order.py): "off" keeps
    # the file's own order. The band depth only matters for a direction.
    _Setting("line_order_default", str, "off",
             lambda v: v in ("off", "nearest", "top_bottom", "bottom_top",
                             "left_right", "right_left")),
    _Setting("line_order_band_mm_default", float, 20.0, lambda v: 1.0 <= v <= 500.0),
    # Expert-mode raw vpype command boxes: remembers the last text typed into
    # each box (any job), so a newly created job starts pre-filled with it.
    _Setting("optimize_expert_1_cmd_default", str, ""),
    _Setting("optimize_expert_2_cmd_default", str, ""),
    _Setting("optimize_expert_3_cmd_default", str, ""),
    # User-curated palette for the layer-colour popover (static/app.js) — a
    # JSON-array string of #rrggbb. main._settings_payload hands the UI a real
    # array; PATCH /settings normalises one back to text.
    _Setting("saved_pen_colors", str, "[]", _valid_saved_pen_colors),
    # "auto" derives the unit from the browser's locale (app.js
    # effectiveDisplayUnit). It is a stored value rather than None because
    # update() below ignores a None — so with None as the sentinel there was
    # no way to choose automatic again once a unit had been picked. An older
    # config.json holding null still reads as automatic, since anything that
    # is not one of the three units falls through to the locale.
    _Setting("display_unit", str, "auto",
             lambda v: v in ("auto", "mm", "cm", "in")),
    # How the six rate knobs (drawing/travel speed + acceleration, pen
    # lower/raise rate) are shown and entered. "axidraw" keeps the pyaxidraw
    # factors (1–110 %% speed, 1–100 %% accel/servo-sweep) unchanged; "universal"
    # is a display/entry transform to mm/s, mm/s² and ms (see app/rate_units.py).
    # Stored values are always the AxiDraw factor either way, so plot_worker and
    # config.json never change and a universal-mode value still drives any EBB.
    _Setting("units_mode", str, "axidraw",
             lambda v: v in ("axidraw", "universal")),
    # Last update the user chose to skip. The update banner stays hidden while
    # this equals the latest remote version; a newer release re-shows it.
    _Setting("skipped_version", str, None),
    # The machine itself lives in MACHINES/ACTIVE_MACHINE_ID below, not here —
    # its shape is a list of records rather than a scalar. plotter_model stays
    # only because pyaxidraw wants a model number; see _MACHINE_PRESETS.
    # Outgoing webhook fired on plot events (see app/notify.py).
    _Setting("webhook_url", str, None),
    _Setting("webhook_on_layer_complete", bool, False),
    _Setting("webhook_on_job_complete", bool, False),
    # The two that are worth waking a phone for, so they default on — the
    # webhook does nothing at all until a URL is set, so this turns nothing on
    # by itself. layer_complete stays off: it fires at every stage boundary,
    # including same-pen ones where nothing is asked of you.
    _Setting("webhook_on_pen_change", bool, True),
    _Setting("webhook_on_job_failed", bool, True),
    # "raw" posts the JSON shape below unchanged, for anything already parsing
    # it. "ntfy" posts the message as the body with ntfy's X-Title / X-Tags /
    # X-Priority headers, which is what turns an event into a readable phone
    # notification rather than a wall of JSON.
    _Setting("webhook_format", str, "raw", lambda v: v in ("raw", "ntfy")),
    # Plot recording via a Camera Module 3 + MediaMTX (see app/camera.py).
    # Opt-in: only present when install.sh was run with ENABLE_CAMERA=1 (mirrors
    # how plotter_model reads PLOTTER_MODEL), since most installs have no camera.
    _Setting("camera_enabled", bool, os.environ.get("ENABLE_CAMERA") == "1"),
    _Setting("camera_resolution_width", int, 1920, lambda v: v > 0),
    _Setting("camera_resolution_height", int, 1080, lambda v: v > 0),
    _Setting("camera_fps", int, 30, lambda v: 1 <= v <= 120),
    _Setting("camera_bitrate", int, 5_000_000, lambda v: v > 0),
    _Setting("camera_af_mode", str, "continuous",
             lambda v: v in ("auto", "manual", "continuous")),
    # Manual-focus lens position; only used while camera_af_mode == "manual".
    # MediaMTX's rpiCameraLensPosition: focus distance (m) = 1 / value, 0 = infinity.
    _Setting("camera_lens_position", float, 0.0, lambda v: 0.0 <= v <= 32.0),
    # How aggressively autofocus hunts for focus; "fast" reacts quicker at
    # the cost of more visible lens motion/settling.
    _Setting("camera_af_speed", str, "normal", lambda v: v in ("normal", "fast")),
    # Image tuning, passed straight through to MediaMTX's rpiCamera source
    # (same value ranges/semantics as the underlying libcamera controls).
    _Setting("camera_brightness", float, 0.0, lambda v: -1.0 <= v <= 1.0),
    _Setting("camera_contrast", float, 1.0, lambda v: 0.0 <= v <= 16.0),
    _Setting("camera_saturation", float, 1.0, lambda v: 0.0 <= v <= 16.0),
    _Setting("camera_sharpness", float, 1.0, lambda v: 0.0 <= v <= 16.0),
    # Exposure compensation, in EV stops.
    _Setting("camera_ev", float, 0.0, lambda v: -10.0 <= v <= 10.0),
    # Which AGC exposure profile to bias toward; "short" favors a faster
    # shutter (less motion blur) over a longer one, even while auto-exposing.
    _Setting("camera_exposure_mode", str, "normal",
             lambda v: v in ("normal", "short", "long", "custom")),
    # Fixed shutter speed in microseconds; 0 means auto (governed by
    # camera_exposure_mode above). A short fixed value freezes motion instead
    # of letting auto-exposure pick a slower shutter that smears/wobbles it.
    _Setting("camera_shutter_us", int, 0, lambda v: v >= 0),
    # Mains-flicker mitigation for AC-powered lighting, mapped to a raw
    # rpiCameraFlickerPeriod microsecond value in app/camera.py. "off"
    # preserves prior behavior (no correction).
    _Setting("camera_flicker_mode", str, "off",
             lambda v: v in ("off", "50hz", "60hz")),
    _Setting("camera_awb_mode", str, "auto",
             lambda v: v in ("auto", "incandescent", "tungsten", "fluorescent",
                             "indoor", "daylight", "cloudy")),
    # Fixed analogue gain (the "ISO" knob); 0 means auto.
    _Setting("camera_gain", float, 0.0, lambda v: v >= 0.0),
    _Setting("camera_denoise", str, "off",
             lambda v: v in ("off", "cdn_off", "cdn_fast", "cdn_hq")),
    _Setting("camera_hflip", bool, False),
    _Setting("camera_vflip", bool, False),
    _Setting("camera_output_folder", str, "recordings"),
    # rclone remote:path target for a post-recording `rclone copy`. Empty/None
    # disables cloud sync — Plotterosaurus never stores cloud credentials itself.
    _Setting("camera_rclone_target", str, None),
    # Delete the local recording once `rclone copy` above confirms success.
    # Ignored if camera_rclone_target is unset (nothing to confirm against).
    _Setting("camera_rclone_delete_local", bool, False),
    # Cap on the total size of the local recordings folder, in GB. Enforced
    # after each finished recording (app/upload_queue.py enforce_retention),
    # oldest first; 0 keeps everything, which is what the folder did
    # unconditionally before — and a five-hour realtime capture is ~7GB, so a
    # few plots were enough to fill the card. A cap rather than a "keep the
    # last N" count because what runs out is bytes: one long realtime capture
    # and fifty timelapses are the same number and nothing like the same
    # amount of disk.
    _Setting("camera_retention_gb", float, 10.0, lambda v: v >= 0.0),
    _Setting("camera_recording_mode_default", str, "realtime",
             lambda v: v in ("realtime", "timelapse", "sped_up")),
    _Setting("camera_timelapse_interval_s_default", float, 5.0, lambda v: v > 0),
    _Setting("camera_speed_multiplier_default", float, 4.0, lambda v: v > 1.0),
    _Setting("record_plot_default", bool, False),
    # Live "draw progress" page for an OBS Browser Source (see app/main.py's
    # /draw-stream routes). Opt-in the same way camera_enabled is: only present
    # when install.sh was run with ENABLE_DRAW_STREAM=1.
    _Setting("draw_stream_enabled", bool, os.environ.get("ENABLE_DRAW_STREAM") == "1"),
    # Fallback stroke width (px) for content with no resolvable SVG
    # stroke-width (e.g. fill-only shapes) — the normal case reads width and
    # color straight off the SVG (see static/draw-stream.js resolveLayerColor
    # / resolveLayerWidth), scaled to canvas px via the same mm-per-px factor
    # used for pen position, so line weight always matches the real plot.
    _Setting("draw_stream_stroke_width_px", int, 4, lambda v: 1 <= v <= 40),
    _Setting("draw_stream_background", str, "black", lambda v: v in ("black", "white")),
    # The canvas is always sized to the active job's own paper aspect ratio
    # (no separate ratio setting) — this just caps how many pixels its longer
    # edge renders at, for sharper lines on larger paper sizes.
    _Setting("draw_stream_max_resolution_px", int, 2560, lambda v: 480 <= v <= 4096),
]

# Static API key for /api/v1/* routes — kept outside the schema because it
# auto-generates when missing rather than falling back to a hardcoded default.
API_KEY: str = ""


# Machine profiles ---------------------------------------------------------
#
# A machine is a name and a bed, and that really is all of it. pyaxidraw's
# `model` option selects nothing but travel bounds (axidraw.py
# update_options) — step resolution, servo timing and speeds are all
# model-independent — and plot_worker._apply_bed_size already overwrites
# those bounds with the profile's own size. So the bed fully describes the
# machine here, and a custom build is expressible exactly as precisely as a
# stock AxiDraw: no model has to be picked to stand in for it.
#
# Seeds for a fresh install, taken from the stock AxiDraw travel figures in
# axidrawinternal.axidraw_conf (x/y_travel_*, inches -> mm), in model-number
# order so a pre-profiles config.json can map its plotter_model onto one.
# They're a starting point only — every entry is renameable, resizable and
# removable from Settings.
_MACHINE_PRESETS: list[dict] = [
    {"name": "AxiDraw V2 / V3 / SE A4", "width_mm": 300.0, "height_mm": 217.9},
    {"name": "AxiDraw SE A3 / iDraw H SE A3", "width_mm": 430.0, "height_mm": 296.9},
    {"name": "AxiDraw V3 XLX", "width_mm": 594.9, "height_mm": 217.9},
    {"name": "AxiDraw MiniKit", "width_mm": 160.0, "height_mm": 101.6},
    {"name": "AxiDraw SE A1", "width_mm": 864.1, "height_mm": 594.1},
    {"name": "AxiDraw SE A2", "width_mm": 594.1, "height_mm": 432.1},
    {"name": "AxiDraw V3 B6", "width_mm": 190.0, "height_mm": 140.0},
    {"name": "AxiDraw V3 Wide", "width_mm": 300.0, "height_mm": 217.9},
]

_AUTO_ROTATE_VALUES = ("off", "portrait", "landscape")
_MACHINE_NAME_MAX = 60
# Axis-skew angle, in degrees, clamped to a range that still describes a
# machine worth plotting on. A gantry out of square by more than this has a
# mechanical fault to fix rather than a number to compensate for.
MACHINE_SKEW_DEG_MAX = 5.0

MACHINES: list[dict] = []
ACTIVE_MACHINE_ID: str = ""

# Mirrors of the active profile. Everything that asks about the machine —
# plot_worker's bounds and auto-rotate, the settings payload the UI reads —
# went on reading these plain scalars when profiles arrived, so introducing
# them changed no call sites. MACHINE_CUSTOM_ENABLED is now always true: a
# profile always states its own bed, so there is no longer a "no custom bed
# configured" case for the auto-rotate gate to fall through to.
MACHINE_CUSTOM_ENABLED: bool = True
MACHINE_WIDTH_MM: float = _MACHINE_PRESETS[1]["width_mm"]
MACHINE_HEIGHT_MM: float = _MACHINE_PRESETS[1]["height_mm"]
MACHINE_AUTO_ROTATE: str = "off"
# How far this machine's two axes are out of square, measured with the
# calculator in Settings, and which of the two axes is the trustworthy one
# the other is corrected relative to. Applied to plot geometry in
# plot_worker/axis_skew once skew_deg is non-zero.
MACHINE_SKEW_DEG: float = 0.0
MACHINE_SKEW_TRUE_AXIS: str = "x"
# How the plot worker reacts when correcting skew_deg would push ink past
# the page edge: "clip" leaves geometry at its declared size and accepts
# the natural clip; "absorb" scales it down uniformly, just enough and only
# when the measured ink really would overflow. See app.axis_skew.absorb_scale.
MACHINE_SKEW_MODE: str = "clip"


def _normalize_machine(raw: Any, used_ids: set[str]) -> dict | None:
    """Coerce one incoming machine record into storable shape, or None if it
    can't be salvaged. Ids are made unique here rather than trusted, since
    they come from the client and a collision would make two profiles
    indistinguishable to every lookup."""
    if not isinstance(raw, dict):
        return None
    name = str(raw.get("name") or "").strip()
    if not name:
        return None
    try:
        width = float(raw.get("width_mm"))
        height = float(raw.get("height_mm"))
    except (TypeError, ValueError):
        return None
    if not (width > 0 and height > 0):
        return None
    auto_rotate = raw.get("auto_rotate")
    if auto_rotate not in _AUTO_ROTATE_VALUES:
        auto_rotate = "off"
    # Unlike the bed, a bad skew value is clamped rather than fatal: it's a
    # measurement on top of an otherwise usable machine, so a nonsense number
    # is worth ignoring, not worth discarding the whole profile over.
    try:
        skew_deg = float(raw.get("skew_deg") or 0.0)
    except (TypeError, ValueError):
        skew_deg = 0.0
    skew_deg = max(-MACHINE_SKEW_DEG_MAX, min(MACHINE_SKEW_DEG_MAX, skew_deg))
    # Which axis the skew angle above is measured relative to. Like skew_deg,
    # a bad value is coerced to the default rather than discarding the
    # profile over it.
    skew_true_axis = raw.get("skew_true_axis")
    if skew_true_axis not in ("x", "y"):
        skew_true_axis = "x"
    # Which behavior a nonzero skew_deg triggers at plot time. Like
    # skew_true_axis, a bad value is coerced to the default rather than
    # discarding the profile over it.
    skew_mode = raw.get("skew_mode")
    if skew_mode not in ("clip", "absorb"):
        skew_mode = "clip"
    # Where the sheet's top-left corner sits on the bed, measured from the
    # machine's own corner. A deliberately non-zero offset gives the carriage
    # room to absorb a skew correction or origin nudge without running off the
    # near edge. Non-negative and coerced rather than fatal, same as skew_deg.
    try:
        paper_origin_x = max(0.0, float(raw.get("paper_origin_x_mm") or 0.0))
        paper_origin_y = max(0.0, float(raw.get("paper_origin_y_mm") or 0.0))
    except (TypeError, ValueError):
        paper_origin_x = paper_origin_y = 0.0
    machine_id = str(raw.get("id") or "").strip()
    while not machine_id or machine_id in used_ids:
        machine_id = secrets.token_hex(4)
    used_ids.add(machine_id)
    return {"id": machine_id, "name": name[:_MACHINE_NAME_MAX],
            "width_mm": width, "height_mm": height, "auto_rotate": auto_rotate,
            "skew_deg": skew_deg, "skew_true_axis": skew_true_axis,
            "skew_mode": skew_mode,
            "paper_origin_x_mm": paper_origin_x, "paper_origin_y_mm": paper_origin_y}


def _seed_machines(data: dict) -> tuple[list[dict], str]:
    """Build the profile list for a config.json written before profiles
    existed: the stock presets, plus the user's own bed as a real profile if
    they had the custom-bed checkbox on. Their selected plotter_model picks
    which preset starts out active, so an install that never touched the
    custom bed keeps exactly the machine it had."""
    machines = [{"id": f"m{i + 1}", "auto_rotate": "off", "skew_deg": 0.0,
                 "skew_true_axis": "x", "skew_mode": "clip",
                 "paper_origin_x_mm": 0.0, "paper_origin_y_mm": 0.0, **preset}
                for i, preset in enumerate(_MACHINE_PRESETS)]
    try:
        index = int(data.get("plotter_model")) - 1
    except (TypeError, ValueError):
        index = 1
    if not 0 <= index < len(machines):
        index = 1
    active_id = machines[index]["id"]

    if data.get("machine_custom_enabled"):
        # Auto-rotate only ever applied while the custom bed was on, so an
        # install with the checkbox off carries no orientation policy over.
        custom = _normalize_machine({
            "id": "m0",
            "name": "My machine",
            "width_mm": data.get("machine_width_mm"),
            "height_mm": data.get("machine_height_mm"),
            "auto_rotate": data.get("machine_auto_rotate"),
        }, {m["id"] for m in machines})
        if custom is not None:
            machines.insert(0, custom)
            active_id = custom["id"]
    return machines, active_id


def active_machine() -> dict:
    """The profile every bounds question resolves against. MACHINES is never
    empty (see _load_machines), so this always answers."""
    for machine in MACHINES:
        if machine["id"] == ACTIVE_MACHINE_ID:
            return machine
    return MACHINES[0]


def _sync_active_machine() -> None:
    global ACTIVE_MACHINE_ID, MACHINE_WIDTH_MM, MACHINE_HEIGHT_MM, MACHINE_AUTO_ROTATE
    global MACHINE_SKEW_DEG, MACHINE_SKEW_TRUE_AXIS, MACHINE_SKEW_MODE
    machine = active_machine()
    ACTIVE_MACHINE_ID = machine["id"]
    MACHINE_WIDTH_MM = machine["width_mm"]
    MACHINE_HEIGHT_MM = machine["height_mm"]
    MACHINE_AUTO_ROTATE = machine["auto_rotate"]
    MACHINE_SKEW_DEG = machine["skew_deg"]
    MACHINE_SKEW_TRUE_AXIS = machine.get("skew_true_axis", "x")
    MACHINE_SKEW_MODE = machine.get("skew_mode", "clip")


def _load_machines(data: dict) -> None:
    global MACHINES, ACTIVE_MACHINE_ID
    raw = data.get("machines")
    machines: list[dict] = []
    if isinstance(raw, list):
        used_ids: set[str] = set()
        for item in raw:
            machine = _normalize_machine(item, used_ids)
            if machine is not None:
                machines.append(machine)
    if machines:
        MACHINES = machines
        ACTIVE_MACHINE_ID = str(data.get("active_machine_id") or "")
    else:
        # No usable list — either a config.json from before profiles, or one
        # whose every entry was corrupt. Either way, rebuild rather than leave
        # the app with no machine to measure against.
        MACHINES, ACTIVE_MACHINE_ID = _seed_machines(data)
    _sync_active_machine()


def _update_machines(machines: Any, active_id: Any) -> None:
    """Apply a settings edit. A list that normalizes to nothing is ignored
    outright: an empty machine list has no meaningful bed, and silently
    accepting one would leave every bounds check with nothing to answer."""
    global MACHINES, ACTIVE_MACHINE_ID
    if machines is not None:
        normalized: list[dict] = []
        used_ids: set[str] = set()
        for item in machines if isinstance(machines, list) else []:
            machine = _normalize_machine(item, used_ids)
            if machine is not None:
                normalized.append(machine)
        if not normalized:
            log.warning("config: ignoring a machine list with no usable entries")
        else:
            MACHINES = normalized
    if active_id is not None:
        ACTIVE_MACHINE_ID = str(active_id)
    _sync_active_machine()


# Pens ----------------------------------------------------------------------
#
# A named, reusable preset of everything about how a physical pen plots —
# stroke width plus the same job-control knobs as the six-plus-cornering rate
# sliders — deliberately carrying no colour. Structurally a sibling of
# MACHINES (named records, CRUD'd from Settings, no fixed count), but with no
# "active" one: a pen is referenced per layer (job.layer_selections[i].pen_id),
# never selected globally the way a machine is.
_PEN_NAME_MAX = 60
# (lo, hi) for every job-control field a pen carries — the same fields and
# ranges as main.py's _CLAMP_RANGES / the job card's Parameters/Advanced
# sliders. pen_pos_up/down are stored in this same raw 0-100 range; clamping
# them against the user's configured PEN_POS_MIN/MAX happens where a pen's
# values get copied onto a layer, same as a job's own pen_pos_up/down already
# only gets clamped to that envelope at the point of use.
_PEN_FIELD_RANGES: dict[str, tuple[float, float]] = {
    "speed_pendown": (1, 110),
    "speed_penup": (1, 110),
    "acceleration": (1, 100),
    "acceleration_penup": (1, 100),
    "cornering": (1, 100),
    "pen_pos_up": (0, 100),
    "pen_pos_down": (0, 100),
    "pen_rate_lower": (1, 100),
    "pen_rate_raise": (1, 100),
    "pen_delay_down": (-500, 500),
    "pen_delay_up": (-500, 500),
}

PENS: list[dict] = []


def _normalize_pen(raw: Any, used_ids: set[str]) -> dict | None:
    """Coerce the settings a pen family shares (everything but colour, see
    _normalize_pen_family) into storable shape, or None if they can't be
    salvaged. Ids are made unique here rather than trusted, since
    they come from the client and a collision would make two pens
    indistinguishable to every lookup (mirrors _normalize_machine)."""
    if not isinstance(raw, dict):
        return None
    name = str(raw.get("name") or "").strip()
    if not name:
        return None
    # Width is the one optional field: leaving it unset lets one pen cover a
    # whole family (same speed/accel/etc, different nibs) — a layer this pen
    # is applied to just keeps whatever width it already has (see
    # static/app.js applyPenToLayer) instead of being forced to one. A
    # *provided* width still has to be a real positive number, same as ever.
    raw_width = raw.get("stroke_width_mm")
    if raw_width is None or raw_width == "":
        stroke_width_mm = None
    else:
        try:
            stroke_width_mm = float(raw_width)
        except (TypeError, ValueError):
            return None
        if not (stroke_width_mm > 0):
            return None
    out: dict[str, Any] = {"name": name[:_PEN_NAME_MAX], "stroke_width_mm": stroke_width_mm}
    # Optional origin offset for this pen: a signed correction (mm) added to
    # the machine's paper origin, for a pen whose body puts its tip slightly
    # off from where the carriage expects it. The paper origin itself never
    # moves; only the carriage shifts so this pen's tip lands on it. A pair or
    # nothing — one axis alone names no correction — so a missing, blank or
    # unreadable half drops both.
    try:
        ox = float(raw.get("origin_offset_x_mm"))
        oy = float(raw.get("origin_offset_y_mm"))
    except (TypeError, ValueError):
        ox = oy = None
    if ox is None or not (math.isfinite(ox) and math.isfinite(oy)):
        ox = oy = None
    out["origin_offset_x_mm"] = ox
    out["origin_offset_y_mm"] = oy
    for key, (lo, hi) in _PEN_FIELD_RANGES.items():
        try:
            v = int(raw.get(key))
        except (TypeError, ValueError):
            return None
        out[key] = max(int(lo), min(int(hi), v))
    pen_id = str(raw.get("id") or "").strip()
    while not pen_id or pen_id in used_ids:
        pen_id = secrets.token_hex(4)
    used_ids.add(pen_id)
    out["id"] = pen_id
    return out


def _normalize_variant(raw: Any, used_ids: set[str]) -> dict | None:
    """One colour of a pen family: the same pen body and settings, only the
    ink differs. The name may be blank (a family with a single, unnamed
    colour shows as just the family's name)."""
    if not isinstance(raw, dict):
        return None
    # Optional ink colour: applying the pen paints its layers this colour
    # (static/app.js applyPenToLayer), which the layer's own colour picker can
    # still override afterwards. Unset or unreadable means "leave each
    # layer's colour alone".
    raw_color = str(raw.get("color") or "").strip().lower()
    out: dict[str, Any] = {
        "name": str(raw.get("name") or "").strip()[:_PEN_NAME_MAX],
        "color": raw_color if re.fullmatch(r"#[0-9a-f]{6}", raw_color) else None,
        "favorite": bool(raw.get("favorite")),
    }
    vid = str(raw.get("id") or "").strip()
    while not vid or vid in used_ids:
        vid = secrets.token_hex(4)
    used_ids.add(vid)
    out["id"] = vid
    return out


def _normalize_pen_family(raw: Any, used_ids: set[str]) -> dict | None:
    """One entry of config.PENS: a pen family ("Sakura Micron 05") carrying
    every setting (see _normalize_pen), with one or more colour variants. A
    layer's pen_id names a variant; family and variant ids share one id space
    so a lookup can never be ambiguous.

    A record without "variants" is a pen from before families existed (or an
    export of one): it becomes a family of one, and its id and colour pass to
    that variant so every layer that already picked it still resolves."""
    if not isinstance(raw, dict):
        return None
    if raw.get("variants") is None:
        raw = {**{k: v for k, v in raw.items() if k not in ("id", "color")},
               "variants": [{"id": raw.get("id"), "color": raw.get("color")}]}
    variants_raw = raw.get("variants")
    if not isinstance(variants_raw, list):
        variants_raw = []
    # Reserve the variant ids first: they are what jobs reference, so a
    # family id must never be the one that takes a variant's id away.
    variants = [v for v in (_normalize_variant(item, used_ids) for item in variants_raw)
                if v is not None]
    family = _normalize_pen(raw, used_ids)
    if family is None:
        for v in variants:
            used_ids.discard(v["id"])
        return None
    family["variants"] = variants or [_normalize_variant({}, used_ids)]
    return family


def pen_by_id(pen_id: str | None) -> dict | None:
    """The pen a layer's pen_id names, as one flat record: its family's
    settings plus the variant's id, colour and display name. None when no
    variant has that id."""
    if not pen_id:
        return None
    for family in PENS:
        for v in family.get("variants") or []:
            if v.get("id") == pen_id:
                name = family["name"] + (f" · {v['name']}" if v.get("name") else "")
                flat = {k: val for k, val in family.items() if k not in ("variants", "id")}
                return {**flat, "id": v["id"], "family_id": family["id"],
                        "name": name, "color": v.get("color")}
    return None


def _load_pens(data: dict) -> None:
    global PENS
    raw = data.get("pens")
    pens: list[dict] = []
    if isinstance(raw, list):
        used_ids: set[str] = set()
        for item in raw:
            pen = _normalize_pen_family(_migrate_pen_origin(item), used_ids)
            if pen is not None:
                pens.append(pen)
    PENS = pens


def _migrate_pen_origin(raw: Any) -> Any:
    """A config.json written before pens carried an offset stored an absolute
    paper_origin_x_mm / _y_mm (the spot ⇱ jogged to). Re-express it as the
    offset from the active machine's paper origin, so the same pen still lands
    in the same place. Runs on load only, after _load_machines."""
    if not isinstance(raw, dict) or "origin_offset_x_mm" in raw:
        return raw
    try:
        x = float(raw.get("paper_origin_x_mm"))
        y = float(raw.get("paper_origin_y_mm"))
    except (TypeError, ValueError):
        return raw
    machine = active_machine()
    return {**raw,
            "origin_offset_x_mm": round(x - machine.get("paper_origin_x_mm", 0.0), 3),
            "origin_offset_y_mm": round(y - machine.get("paper_origin_y_mm", 0.0), 3)}


def _update_pens(pens: Any) -> None:
    """Apply a settings edit. Unlike machines, an empty pen list is a normal,
    valid state (no machine bounds ever depends on one existing), so it's
    accepted as-is rather than ignored."""
    global PENS
    if pens is None:
        return
    normalized: list[dict] = []
    used_ids: set[str] = set()
    for item in pens if isinstance(pens, list) else []:
        pen = _normalize_pen_family(item, used_ids)
        if pen is not None:
            normalized.append(pen)
    PENS = normalized


def _coerce(s: _Setting, raw: Any) -> Any | None:
    """Cast raw to the setting's declared type and run its validator. Returns
    None if the value is missing or invalid (caller decides what to do)."""
    if raw is None:
        return None
    try:
        if s.type is bool:
            v: Any = bool(raw)
        elif s.type is int:
            v = int(raw)
        elif s.type is float:
            v = float(raw)
        else:
            v = raw  # str
    except (TypeError, ValueError):
        log.warning("config: invalid %s in %s", s.name, CONFIG_PATH)
        return None
    if s.validate is not None and not s.validate(v):
        return None
    return v


def _set(s: _Setting, value: Any) -> None:
    globals()[s.name.upper()] = value


# Initialize module-level attributes from defaults so static imports see
# valid values before _load_from_disk runs.
for _s in _SETTINGS:
    _set(_s, _s.default)


def _load_from_disk() -> None:
    global API_KEY
    data: dict = {}
    if CONFIG_PATH.exists():
        try:
            data = json.loads(CONFIG_PATH.read_text())
        except Exception:
            log.exception("config: could not parse %s; using defaults", CONFIG_PATH)
            data = {}

    for s in _SETTINGS:
        if s.name not in data:
            continue
        raw = data[s.name]
        if raw is None:
            # Honour explicit null only for settings whose default is None
            # (currently just display_unit).
            if s.default is None:
                _set(s, None)
            continue
        v = _coerce(s, raw)
        if v is not None:
            _set(s, v)

    _load_machines(data)
    _load_pens(data)

    api = data.get("api_key")
    if isinstance(api, str) and api.strip():
        API_KEY = api.strip()
    else:
        API_KEY = secrets.token_urlsafe(24)
        _save_to_disk()


# Serializes _save_to_disk. Settings are written from request handlers, which
# FastAPI runs on a thread pool, so two of them can land here at once — and
# without this they would race on the one .tmp path below: whichever renames
# first leaves the other's os.replace with nothing to rename. Same reasoning
# as state._persist, which this mirrors.
_save_lock = threading.Lock()


def _save_to_disk() -> None:
    """Persist to config.json, atomically.

    Written to a sibling tmp file and renamed, so an interrupted write can't
    leave a half-file behind. A plotter is a machine people switch off at the
    wall, and a truncated config.json does not fail loudly: _load_from_disk
    catches the parse error and falls back to defaults, which silently loses
    every setting *and* rotates API_KEY out from under any configured client.
    os.replace is atomic within a filesystem, so a reader sees either the old
    file or the new one.
    """
    with _save_lock:
        tmp = CONFIG_PATH.with_suffix(".json.tmp")
        try:
            tmp.write_text(json.dumps(snapshot(), indent=2) + "\n")
            os.replace(tmp, CONFIG_PATH)
        except Exception:
            log.exception("config: failed to save %s", CONFIG_PATH)
            # Nested: this is the handler for a save that already failed, and
            # whatever broke the write can break the cleanup too. Letting that
            # escape would turn a logged failure into a raised one, at every
            # call site that only ever expected the former.
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                log.exception("config: could not remove %s", tmp)


def snapshot() -> dict:
    """What gets persisted to config.json. The MACHINE_* mirrors are left out
    on purpose — the active profile is where that lives, and writing both
    would make config.json disagree with itself the moment one was edited by
    hand. main._settings_payload adds them back for the UI."""
    out: dict = {"api_key": API_KEY}
    for s in _SETTINGS:
        out[s.name] = globals()[s.name.upper()]
    out["machines"] = [dict(m) for m in MACHINES]
    out["active_machine_id"] = ACTIVE_MACHINE_ID
    out["pens"] = [dict(p) for p in PENS]
    return out


def update(**kwargs) -> None:
    for s in _SETTINGS:
        if s.name not in kwargs:
            continue
        v = _coerce(s, kwargs[s.name])
        if v is not None:
            _set(s, v)
    if "machines" in kwargs or "active_machine_id" in kwargs:
        _update_machines(kwargs.get("machines"), kwargs.get("active_machine_id"))
    if "pens" in kwargs:
        _update_pens(kwargs.get("pens"))
    _save_to_disk()


_load_from_disk()
