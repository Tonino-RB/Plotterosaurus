"""Where a plot is clipped on a skewed machine.

Three rules, from the A3 calibration sheet whose skew-corrected corner mark was
silently dropped even though the paper sat at (6, 6) to leave room for it:

- what the skew correction pushes past the paper is still drawn (the bed has
  room for it, behind the carriage's own zero included);
- what the design itself puts past the paper is cut at the paper;
- a plot that would leave the bed is refused before it starts.
"""
import math
from pathlib import Path

import pytest
from lxml import etree

from app import axis_skew, config, line_order, plot_worker, state, svg_utils

SKEW_DEG = 0.402
TAN = math.tan(math.radians(SKEW_DEG))
# The A3 calibration file from the report, as a fixture: calibration/ is
# gitignored, so the user's own copy is not there on a fresh clone. Kept out of
# fixtures/ itself, whose every file is a placement golden case.
CAL = Path(__file__).parent / "fixtures" / "calibration" / "a3-corner-ticks.svg"
A3_JOB = {"paper_width_mm": 297.0, "paper_height_mm": 420.0}


@pytest.fixture
def skewed_bed(monkeypatch):
    """The A3 machine from the report: 320 x 510 bed, carriage at (6, 6)."""
    machine = {"id": "m", "name": "m", "width_mm": 320.0, "height_mm": 510.0,
               "auto_rotate": "portrait", "skew_deg": SKEW_DEG,
               "skew_true_axis": "x", "skew_mode": "clip"}
    monkeypatch.setattr(config, "active_machine", lambda: machine)
    monkeypatch.setattr(plot_worker, "_carriage_on_bed_mm", lambda: (6.0, 6.0))
    return machine


# --- motor_bounds -----------------------------------------------------------

@pytest.mark.parametrize("true_axis", ["x", "y"])
@pytest.mark.parametrize("scale", [1.0, 0.98])
def test_motor_bounds_is_the_box_of_the_matrix_applied_to_the_corners(true_axis, scale):
    a, b, c, d, e, f = axis_skew._coefficients(1.3, true_axis, 297, 420, scale)
    box = (10.0, 20.0, 250.0, 400.0)
    xs = [a * x + c * y + e for x in (box[0], box[2]) for y in (box[1], box[3])]
    ys = [b * x + d * y + f for x in (box[0], box[2]) for y in (box[1], box[3])]
    assert axis_skew.motor_bounds(box, 1.3, true_axis, 297, 420, scale) == pytest.approx(
        (min(xs), min(ys), max(xs), max(ys)))


def test_the_a3_calibration_corner_lands_behind_the_drivers_zero():
    """Why the corner went missing: the correction commands it at negative x,
    which the driver's zero (the carriage, at paper origin) cut away."""
    left, _, _, _ = axis_skew.motor_bounds((0.5, 0.5, 296.5, 419.5), SKEW_DEG, "x", 297, 420)
    assert left == pytest.approx(0.5 - 419.5 * TAN)
    assert left < 0


# --- the bed check ----------------------------------------------------------

def test_skew_overflow_into_the_room_left_around_the_paper_is_allowed(skewed_bed):
    assert plot_worker._skew_off_bed_mm(A3_JOB, (0.5, 0.5, 296.5, 419.5), 1.0) is None


def test_skew_overflow_past_the_bed_is_refused_with_the_move_that_fixes_it(
        skewed_bed, monkeypatch):
    monkeypatch.setattr(plot_worker, "_carriage_on_bed_mm", lambda: (0.0, 0.0))
    dx, dy = plot_worker._skew_off_bed_mm(A3_JOB, (0.5, 0.5, 296.5, 419.5), 1.0)
    assert dx == pytest.approx(419.5 * TAN - 0.5)
    assert dy == 0.0


def test_the_far_edge_of_the_bed_counts_too(skewed_bed, monkeypatch):
    monkeypatch.setattr(plot_worker, "_carriage_on_bed_mm", lambda: (30.0, 6.0))
    dx, _ = plot_worker._skew_off_bed_mm(A3_JOB, (0.5, 0.5, 296.5, 419.5), 1.0)
    assert dx == pytest.approx(320.0 - (296.5 - 0.5 * TAN + 30.0))


def test_design_overhang_past_the_paper_is_cut_not_refused(skewed_bed):
    """Ink the design itself runs 100 mm past the paper is clipped at the
    paper, so it can't be what pushes the plot off the bed."""
    assert plot_worker._skew_off_bed_mm(A3_JOB, (-100.0, 0.5, 400.0, 419.5), 1.0) is None


def test_nothing_to_draw_is_never_off_the_bed(skewed_bed):
    assert plot_worker._skew_off_bed_mm(A3_JOB, None, 1.0) is None
    assert plot_worker._skew_off_bed_mm(A3_JOB, (400.0, 0.0, 500.0, 10.0), 1.0) is None


def test_crop_only_when_skewed_and_the_design_overhangs(skewed_bed):
    assert plot_worker._crop_to_paper(A3_JOB, (-1.0, 0.0, 100.0, 100.0))
    assert not plot_worker._crop_to_paper(A3_JOB, (0.5, 0.5, 296.5, 419.5))
    skewed_bed["skew_deg"] = 0.0
    assert not plot_worker._crop_to_paper(A3_JOB, (-1.0, 0.0, 100.0, 100.0))


# --- the driver -------------------------------------------------------------

def _placed_calibration(tmp_path: Path, skew_deg: float) -> Path:
    out = tmp_path / "cal.svg"
    svg_utils.transform_to_paper(CAL, out, 297.0, 420.0, 0, 0, 0, 0, True,
                                 machine_auto_rotate="portrait")
    axis_skew.apply_axis_skew(out, skew_deg, "x", 297.0, 420.0)
    return out


def _preview_pendown_m(svg: Path, with_skew_bounds: bool) -> float:
    ad = plot_worker._LiveAdjustAxiDraw()
    ad.plot_setup(str(svg))
    ad.options.preview = True
    ad.options.no_rotate = True
    ad.options.model = config.PLOTTER_MODEL
    plot_worker._apply_plot_bounds(ad)
    if with_skew_bounds:
        plot_worker._apply_skew_bounds(ad)
    ad.plot_run()
    return ad.plot_status.stats.down_travel_inch * 25.4


def test_the_driver_draws_the_corner_the_correction_moved_behind_its_zero(
        skewed_bed, tmp_path):
    """All four 2.83 mm marks, end to end through pyaxidraw: before, the
    bottom-left one was cut down to nothing — at the bounds minimum and again
    at the 0 plot_polyline hard-codes (see _LiveAdjustAxiDraw.plot_polyline)."""
    svg = _placed_calibration(tmp_path, SKEW_DEG)
    mark = 2.0 * math.hypot(1, 1)
    assert _preview_pendown_m(svg, with_skew_bounds=False) == pytest.approx(3 * mark, abs=0.05)
    assert _preview_pendown_m(svg, with_skew_bounds=True) == pytest.approx(4 * mark, abs=0.05)


def test_at_zero_skew_the_driver_still_cuts_at_the_page(skewed_bed):
    skewed_bed["skew_deg"] = 0.0
    ad = plot_worker._LiveAdjustAxiDraw()
    plot_worker._apply_skew_bounds(ad)
    assert ad.plotoro_bounds_min is None
    assert ad.params.clip_to_page is True


def test_skewed_bounds_reach_back_to_the_bed_edge(skewed_bed):
    ad = plot_worker._LiveAdjustAxiDraw()
    plot_worker._apply_skew_bounds(ad)
    assert ad.params.clip_to_page is False
    assert ad.plotoro_bounds_min == pytest.approx((-6.0 / 25.4, -6.0 / 25.4))


# --- the crop ---------------------------------------------------------------

def test_crop_cuts_a_line_at_the_paper_edge_and_keeps_the_rest(tmp_path):
    src = tmp_path / "over.svg"
    src.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" '
        'xmlns:inkscape="http://www.inkscape.org/namespaces/inkscape" '
        'width="100mm" height="50mm" viewBox="0 0 100 50"><g>'
        '<g inkscape:groupmode="layer" inkscape:label="ink">'
        '<path d="M50,10 L150,10" fill="none" stroke="#000"/>'
        '<path d="M10,40 L20,40" fill="none" stroke="#000"/>'
        '</g></g></svg>')
    dst = tmp_path / "cropped.svg"
    line_order.order_placed_svg(src, dst, "off", 20.0, crop=True)
    xs = [float(v.split(",")[0].lstrip("ML"))
          for p in etree.parse(str(dst)).getroot().iter("{http://www.w3.org/2000/svg}path")
          for v in p.get("d").split(" ")]
    assert max(xs) == pytest.approx(100.0, abs=0.1)
    assert min(xs) == pytest.approx(10.0, abs=0.1)
