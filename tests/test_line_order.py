"""Line order: a direction on the page, decided after placement.

The placed-file tests read the path data back in document order, because that
order is what the pen does. They go through the real
``transform_to_paper`` so "top of the page" is what placement says it is.
"""
import random
import threading
import time
from pathlib import Path

from lxml import etree
import numpy as np
import pytest

from app import line_order, plot_worker, svg_utils

KW = {"margin_top_mm": 0, "margin_right_mm": 0, "margin_bottom_mm": 0, "margin_left_mm": 0}


def _h_line(x: float, y: float, length: float = 5.0) -> np.ndarray:
    return np.array([complex(x, y), complex(x + length, y)])


def _shuffled_grid() -> list[np.ndarray]:
    lines = [_h_line(x * 10.0, y * 10.0) for x in range(10) for y in range(10)]
    random.Random(7).shuffle(lines)
    return lines


def _pen_up(lines: list[np.ndarray]) -> float:
    pen, total = 0j, 0.0
    for line in lines:
        total += abs(line[0] - pen)
        pen = line[-1]
    return total


def _block(x: float, y: float, width: float = 20.0, height: float = 20.0) -> list[np.ndarray]:
    """Tightly packed rows: one chunk, whatever the sweep."""
    return [_h_line(x, y + row, width) for row in range(int(height) + 1)]


@pytest.mark.parametrize("mode, axis, sign", [
    ("top_bottom", "imag", 1), ("bottom_top", "imag", -1),
    ("left_right", "real", 1), ("right_left", "real", -1),
])
def test_inside_a_chunk_bands_are_drawn_strictly_in_sweep_order(mode, axis, sign):
    lines = [_h_line(x * 4.0, y * 3.0, 3.0) for x in range(10) for y in range(10)]
    random.Random(7).shuffle(lines)
    assert len(line_order._chunks(lines)) == 1
    out = line_order.order_lines(lines, mode, band_mm=5.0)
    edges = [sign * getattr(line, axis) for line in out]
    first = min(e.min() for e in edges)
    bands = [int((e.min() - first) // 5.0) for e in edges]
    assert bands == sorted(bands)
    assert len(set(bands)) > 1


def test_white_space_separates_chunks_and_a_line_is_never_split():
    left, right = _block(0, 0), _block(60, 0)
    long_line = np.array([0 + 0j, 0 + 100j])  # one straight segment, many cells long
    chunks = line_order._chunks(left + right + [long_line])
    assert sorted(len(c) for c in chunks) == [21, 22]


def test_a_chunk_is_finished_before_the_pen_leaves_it():
    """Two tall chunks side by side: a sweep in bands would zigzag across the gap."""
    left, right = _block(0, 0, height=100), _block(60, 0, height=100)
    lines = left + right
    random.Random(1).shuffle(lines)
    out = line_order.order_lines(lines, "top_bottom", band_mm=10.0)
    sides = [line.real.min() >= 60 for line in out]
    assert sum(a != b for a, b in zip(sides, sides[1:])) == 1
    assert not sides[0], "the pen starts at the origin, nearer the left chunk"


def test_chunks_follow_the_direction_beyond_one_band():
    """The nearest chunk to the pen must wait when it is further down the page."""
    top, middle, bottom = _block(100, 0), _block(100, 50), _block(0, 100)
    out = line_order.order_lines(bottom + top + middle, "top_bottom", band_mm=10.0,
                                 start=complex(0, 120))
    tops = [min(line.imag.min() for line in out[i:i + 21]) for i in (0, 21, 42)]
    assert tops == [0, 50, 100]


def test_within_one_band_the_nearest_chunk_goes_first():
    near, far = _block(0, 5), _block(100, 0)
    out = line_order.order_lines(far + near, "top_bottom", band_mm=10.0)
    assert out[0].real.min() == 0, "starts 5mm lower, but right by the pen"


def test_a_far_off_point_does_not_blow_up_the_grid(monkeypatch):
    monkeypatch.setattr(line_order, "_CHUNK_MAX_CELLS", 100)
    chunks = line_order._chunks([_h_line(0, 0), _h_line(1e7, 1e7)])
    assert len(chunks) == 2


def test_a_sweep_still_travels_far_less_than_the_files_order():
    lines = _shuffled_grid()
    assert _pen_up(line_order.order_lines(lines, "top_bottom", 20.0)) < _pen_up(lines) / 4


def test_a_wider_band_trades_strictness_for_travel():
    lines = [_h_line(x * 10.0, y * 1.0, 8.0) for x in range(10) for y in range(10)]
    random.Random(3).shuffle(lines)
    narrow = _pen_up(line_order.order_lines(lines, "top_bottom", 1.0))
    wide = _pen_up(line_order.order_lines(lines, "top_bottom", 10.0))
    assert wide < narrow


def test_nearest_starts_from_the_pen_and_reverses_a_line_when_shorter():
    far, near = _h_line(100.0, 0.0), _h_line(0.0, 0.0, 5.0)[::-1]
    out = line_order.order_lines([far, near], "nearest", 20.0, start=0j)
    assert out[0][0] == 0j, "reversed so the pen starts at the end it is already on"
    assert out[1][0] == complex(100, 0)


def test_no_lines_is_not_an_error():
    assert line_order.order_lines([], "top_bottom", 20.0) == []


# A 100x60mm page: three short lines, written bottom row first, so a sort is
# visible, plus a second layer the first must not mix with.
SVG = """<svg xmlns="http://www.w3.org/2000/svg"
 xmlns:inkscape="http://www.inkscape.org/namespaces/inkscape"
 width="100mm" height="60mm" viewBox="0 0 100 60">
 <g inkscape:groupmode="layer" inkscape:label="first" id="a" transform="translate(0,5)">
  <path d="M10,45 L20,45"/>
  <path d="M10,5 L20,5"/>
  <path d="M10,25 L20,25"/>
 </g>
 <g inkscape:groupmode="layer" inkscape:label="second" id="b">
  <path d="M60,1 L70,1"/>
 </g>
 <defs><path id="unused" d="M0,0 L1,1"/></defs>
</svg>"""


def _place(tmp_path: Path, **transform) -> Path:
    src = tmp_path / "doc.svg"
    src.write_text(SVG)
    placed = tmp_path / "placed.svg"
    svg_utils.transform_to_paper(src, placed, 100.0, 60.0, 0, 0, 0, 0, False, **transform)
    return placed


def _layers_lines(path: Path) -> list[list[np.ndarray]]:
    """Each layer's lines in document order — straight from the d attributes,
    which is what the driver draws, not through vpype's own re-reading."""
    root = etree.parse(str(path)).getroot()
    out = []
    for layer in root[0]:
        if not svg_utils._is_layer(layer):
            continue
        lines = []
        for p in layer:
            pts = [complex(*map(float, chunk.split(",")))
                   for chunk in p.get("d")[1:].split(" L")]
            lines.append(np.array(pts))
        out.append(lines)
    return out


def _ordered(tmp_path: Path, mode: str = "top_bottom", band: float = 1.0, **transform):
    placed = _place(tmp_path, **transform)
    dst = tmp_path / "ordered.svg"
    line_order.order_placed_svg(placed, dst, mode, band)
    return dst


def test_top_to_bottom_follows_the_page_and_keeps_each_layer_whole(tmp_path):
    first, second = _layers_lines(_ordered(tmp_path))
    # The layer's own translate(0,5) landed in the coordinates, once.
    assert [round(line[0].imag) for line in first] == [10, 30, 50]
    assert [round(line[0].imag) for line in second] == [1]


def test_mirror_is_taken_into_account(tmp_path):
    first, _ = _layers_lines(_ordered(tmp_path, transform_mirror_y=True))
    ys = [line[0].imag for line in first]
    assert ys == sorted(ys), "still top to bottom on the page"
    # Mirroring about the page centre puts the document's lowest line on top.
    assert round(ys[0]) == 10 and round(ys[-1]) == 50


def test_rotation_is_taken_into_account(tmp_path):
    first, _ = _layers_lines(_ordered(tmp_path, mode="left_right",
                                      transform_rotation_deg=90.0))
    xs = [line.real.min() for line in first]
    assert xs == sorted(xs)
    assert max(xs) - min(xs) > 10, "a turned drawing spreads these rows across x"


def test_the_order_does_not_move_a_single_line(tmp_path):
    """Same ink, same place, whichever way round each line is now drawn."""
    placed = _place(tmp_path, transform_rotation_deg=30.0, transform_mirror_x=True,
                    transform_offset_x_mm=4.0, transform_scale=0.8)
    dst = tmp_path / "ordered.svg"
    line_order.order_placed_svg(placed, dst, "nearest", 1.0)
    root = etree.parse(str(placed)).getroot()
    before = line_order._read_lines(root, root[0], list(root[0]))
    after = [line for layer in _layers_lines(dst) for line in layer]

    def ends(lines):
        return sorted(tuple(sorted([(round(line[i].real, 2), round(line[i].imag, 2))
                                    for i in (0, -1)]))
                      for line in lines)

    assert len(before) == 4
    assert ends(before) == ends(after)


def test_a_use_pointing_into_another_layer_still_draws(tmp_path):
    """Sorting reads one layer at a time; that must not lose what it refers to."""
    src = tmp_path / "doc.svg"
    src.write_text("""<svg xmlns="http://www.w3.org/2000/svg"
     xmlns:xlink="http://www.w3.org/1999/xlink"
     xmlns:inkscape="http://www.inkscape.org/namespaces/inkscape"
     width="100mm" height="60mm" viewBox="0 0 100 60">
     <g inkscape:groupmode="layer" inkscape:label="first" id="a">
      <use xlink:href="#shape" y="20"/>
     </g>
     <g inkscape:groupmode="layer" inkscape:label="second" id="b">
      <path id="shape" d="M10,5 L20,5"/>
     </g>
    </svg>""")
    placed = tmp_path / "placed.svg"
    svg_utils.transform_to_paper(src, placed, 100.0, 60.0, 0, 0, 0, 0, False)
    dst = tmp_path / "ordered.svg"
    line_order.order_placed_svg(placed, dst, "top_bottom", 1.0)
    first, second = _layers_lines(dst)
    assert [round(line[0].imag) for line in first] == [25]
    assert [round(line[0].imag) for line in second] == [5], "and draws once in its own layer"


def test_layer_order_labels_and_wrapper_survive_for_the_driver(tmp_path):
    root = etree.parse(str(_ordered(tmp_path))).getroot()
    assert len(root) == 1, "same nesting the driver sees for an unsorted plot"
    assert root[0].get("transform") is None, "flattened, or the placement applies twice"
    layers = [el for el in root[0] if svg_utils._is_layer(el)]
    assert [g.get(svg_utils.LABEL_ATTR) for g in layers] == ["first", "second"]
    assert all(g.get("transform") is None for g in layers)
    assert root.get("viewBox") == "0 0 100.0 60.0"


def test_content_outside_any_layer_is_ordered_and_kept_once(tmp_path):
    src = tmp_path / "doc.svg"
    src.write_text('<svg xmlns="http://www.w3.org/2000/svg" width="50mm" height="50mm" '
                   'viewBox="0 0 50 50"><path d="M1,40 L9,40"/><path d="M1,10 L9,10"/>'
                   '</svg>')
    placed = tmp_path / "placed.svg"
    svg_utils.transform_to_paper(src, placed, 50.0, 50.0, 0, 0, 0, 0, False)
    dst = tmp_path / "ordered.svg"
    line_order.order_placed_svg(placed, dst, "top_bottom", 1.0)
    paths = etree.parse(str(dst)).getroot()[0][0]
    assert [p.get("d").split(",")[1].split(" ")[0] for p in paths] == ["10.0000", "40.0000"]


def test_a_layer_with_nothing_to_draw_stays_in_place(tmp_path):
    src = tmp_path / "doc.svg"
    src.write_text(SVG.replace('<path d="M60,1 L70,1"/>', "<text>hi</text>"))
    placed = tmp_path / "placed.svg"
    svg_utils.transform_to_paper(src, placed, 100.0, 60.0, 0, 0, 0, 0, False)
    dst = tmp_path / "ordered.svg"
    line_order.order_placed_svg(placed, dst, "top_bottom", 1.0)
    assert [len(lines) for lines in _layers_lines(dst)] == [3, 0]


# plot_worker's half: subprocess, cache, off-switch ---------------------------

def test_concurrent_styled_builds_all_get_the_styled_file(tmp_path, monkeypatch):
    """A plan and a preview building one file at once used to share a temp name,
    so the loser's rename failed and it silently used the unstyled drawing."""
    monkeypatch.setattr(plot_worker, "_uploads", lambda: tmp_path)
    base = tmp_path / "doc.opt.svg"
    base.write_text(SVG)
    out = tmp_path / "doc.styled.svg"
    results, start = [], threading.Barrier(8)
    real = svg_utils.apply_layer_styles

    def slow(src, dst, styles):
        real(src, dst, styles)
        time.sleep(0.05)  # every builder is holding its temp file at the same time

    monkeypatch.setattr(svg_utils, "apply_layer_styles", slow)

    def build():
        start.wait()
        results.append(plot_worker._build_styled_svg({"svg_id": "doc"}, base, [{"layer": 0}]))

    threads = [threading.Thread(target=build) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results == [out] * 8
    assert not list(tmp_path.glob(".*partial*"))


def _job(mode="top_bottom", band=1.0, job_id="j1"):
    return {"svg_id": "doc", "job_id": job_id, "line_order": mode, "line_order_band_mm": band}


def test_off_leaves_the_placed_file_exactly_as_it_was(tmp_path):
    placed = _place(tmp_path)
    before = placed.read_bytes()
    plot_worker._apply_line_order(placed, _job(mode="off"), "0")
    assert placed.read_bytes() == before


def test_the_plot_reuses_what_the_plan_computed(tmp_path, monkeypatch):
    placed = _place(tmp_path)
    source_bytes = placed.read_bytes()
    plot_worker._apply_line_order(placed, _job(), "0")
    ordered_bytes = placed.read_bytes()
    assert ordered_bytes != source_bytes

    def boom(*a, **k):
        raise AssertionError("ran the sort again")

    monkeypatch.setattr(plot_worker.subprocess, "Popen", boom)
    placed.write_bytes(source_bytes)
    plot_worker._apply_line_order(placed, _job(), "0")
    assert placed.read_bytes() == ordered_bytes


def test_a_changed_placement_is_sorted_again_and_replaces_the_old_file(tmp_path):
    plot_worker._apply_line_order(_place(tmp_path), _job(), "0")
    first = list(tmp_path.glob("doc.j1.order0.*.svg"))
    plot_worker._apply_line_order(_place(tmp_path, transform_mirror_y=True), _job(), "0")
    second = list(tmp_path.glob("doc.j1.order0.*.svg"))
    assert len(first) == len(second) == 1
    assert first != second


def test_a_cancel_kills_the_sort(tmp_path):
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(RuntimeError):
        plot_worker._apply_line_order(_place(tmp_path), _job(), "0", cancel)
    assert not list(tmp_path.glob("doc.j1.order0.*.svg"))


def test_a_sort_that_fails_raises(tmp_path):
    bad = tmp_path / "doc.bad.svg"
    bad.write_text("not an svg")
    with pytest.raises(RuntimeError):
        plot_worker._apply_line_order(bad, _job(), "0")


def test_the_estimate_is_keyed_on_the_order(tmp_path):
    stage = {"layer_indices": [0]}
    svg = tmp_path / "doc.svg"
    svg.write_text(SVG)
    job = {"svg_id": "doc", "paper_width_mm": 100.0, "paper_height_mm": 60.0,
           "fit_content": False, **KW}
    keys = {
        plot_worker._stage_preview_cache_key(svg, stage, {**job, **extra}, True)
        for extra in ({}, {"line_order": "top_bottom"},
                      {"line_order": "top_bottom", "line_order_band_mm": 5.0})
    }
    assert len(keys) == 3


def test_the_job_api_takes_validates_and_clamps_it(client, job_from_svg, tmp_path):
    src = tmp_path / "doc.svg"
    src.write_text(SVG)
    job = job_from_svg(src)
    res = client.patch(f"/jobs/{job['job_id']}",
                       json={"line_order": "bottom_top", "line_order_band_mm": 9000})
    assert res.status_code == 200
    assert res.json()["line_order"] == "bottom_top"
    assert res.json()["line_order_band_mm"] == 500.0
    assert client.patch(f"/jobs/{job['job_id']}",
                        json={"line_order": "sideways"}).status_code == 422
    res = client.patch(f"/jobs/{job['job_id']}", json={"line_order": None})
    assert res.json()["line_order"] == "bottom_top", "an explicit null changes nothing"


def test_two_jobs_from_one_drawing_keep_their_own_sort(tmp_path):
    """A library drawing queued twice, placed two ways: each job's cached
    order survives the other being worked out."""
    plot_worker._apply_line_order(_place(tmp_path), _job(job_id="a"), "0")
    plot_worker._apply_line_order(_place(tmp_path, transform_mirror_y=True), _job(job_id="b"), "0")
    assert len(list(tmp_path.glob("doc.a.order0.*.svg"))) == 1
    assert len(list(tmp_path.glob("doc.b.order0.*.svg"))) == 1


def test_a_new_api_job_takes_the_settings_default(client, monkeypatch):
    """Monkeypatched rather than PATCHed: /settings writes the live config.json."""
    from app import config, state
    monkeypatch.setattr(config, "LINE_ORDER_DEFAULT", "left_right")
    monkeypatch.setattr(config, "LINE_ORDER_BAND_MM_DEFAULT", 35.0)
    res = client.post("/api/v1/jobs", files={"file": ("d.svg", SVG, "image/svg+xml")},
                      headers={"X-API-Key": config.API_KEY})
    assert res.status_code == 200, res.text
    job = res.json()
    try:
        assert (job["line_order"], job["line_order_band_mm"]) == ("left_right", 35.0)
        assert client.get("/settings").json()["line_order_default"] == "left_right"
    finally:
        state.remove_job(job["job_id"])
