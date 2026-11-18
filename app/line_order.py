"""Decide the order the pen draws a placed drawing's lines in.

Run on the output of ``svg_utils.transform_to_paper``, so "top" means the top of
the page: rotation, mirroring, scale, offset and auto-rotate have all already
happened. Optimize SVG's ``linesort`` cannot do this — it runs on the document
before placement, where a mirror or a quarter turn would make any direction it
chose the wrong one, and where it does not yet know where the artwork sits
relative to the pen.

A drawing is first split into chunks: groups of lines with clear paper between
them. A chunk is finished before the pen leaves it, because crossing white space
and coming back is the travel worth avoiding and it also looks wrong.

A direction and short travel pull against each other, so a direction is a sweep
with some slack, at both scales. The next chunk is the nearest of those starting
within one band of the first chunk still undrawn. Inside a chunk, a line belongs
to the band its leading edge falls in, bands are drawn strictly in turn, and
within a band the pen takes the nearest line next, reversing a line when that is
shorter. A narrow band is close to a strict sweep; a wide one travels less.
Without a direction ("nearest") it is all one band.

Layers are never mixed. Each is sorted on its own and keeps its place in the
document, because layer order is the user's pen order.

Lines are flattened on the way through (vpype's ``read``), the same thing Optimize
SVG does to a drawing, so the result has no transforms left in it and every
layer's own transform is removed along with the wrapper's.

Run as ``python -m app.line_order src dst mode band_mm [crop]`` — see
``plot_worker._apply_line_order``. A full vpype read of a large drawing takes
long enough on a Pi that it has to stay killable.
"""
import io
import os
import sys
from copy import deepcopy
from pathlib import Path

from lxml import etree
import numpy as np
from scipy import ndimage
import vpype as vp

from . import svg_utils

MODES = ("off", "nearest", "top_bottom", "bottom_top", "left_right", "right_left")

_MM = vp.convert_length("1mm")
_QUANTIZATION = vp.convert_length("0.1mm")  # vpype read's own default
# Lines one grid cell apart always share a chunk and lines two cells apart never
# do. On a real 23,000-line drawing the chunks were the same from 3 to 8 mm.
_CHUNK_CELL_MM = 5.0
_CHUNK_MAX_CELLS = 2000  # per axis: a stray far-off point must not exhaust a Pi


def _leading_edge(line: np.ndarray, mode: str) -> float:
    """How far along the sweep this line first appears; lower is drawn earlier."""
    if mode == "top_bottom":
        return float(line.imag.min())
    if mode == "bottom_top":
        return float((-line.imag).min())
    if mode == "left_right":
        return float(line.real.min())
    return float((-line.real).min())  # right_left


def _bands(lines: list[np.ndarray], mode: str, band_mm: float) -> list[list[np.ndarray]]:
    """``lines`` split into the bands they are drawn in, first band first."""
    if mode == "nearest":
        return [lines]
    edges = [_leading_edge(line, mode) for line in lines]
    first = min(edges)
    bands: dict[int, list[np.ndarray]] = {}
    for line, edge in zip(lines, edges):
        bands.setdefault(int((edge - first) // band_mm), []).append(line)
    return [bands[k] for k in sorted(bands)]


def _chunks(lines: list[np.ndarray]) -> list[list[np.ndarray]]:
    """``lines`` grouped by which connected patch of a coarse grid they ink. Each
    segment is sampled no further apart than a cell, so a line never splits."""
    points = np.concatenate(lines)
    owner = np.repeat(np.arange(len(lines)), [len(line) for line in lines])
    same_line = owner[:-1] == owner[1:]
    a, b, seg_owner = points[:-1][same_line], points[1:][same_line], owner[:-1][same_line]

    extent = max(np.ptp(points.real), np.ptp(points.imag))
    cell = max(_CHUNK_CELL_MM, extent / _CHUNK_MAX_CELLS)
    samples = np.ceil(np.abs(b - a) / cell).astype(int) + 1
    seg = np.repeat(np.arange(len(a)), samples)
    along = np.arange(samples.sum()) - (np.cumsum(samples) - samples)[seg]
    sampled = a[seg] + (b - a)[seg] * (along / np.maximum(samples[seg] - 1, 1))

    col = ((sampled.real - points.real.min()) / cell).astype(int)
    row = ((sampled.imag - points.imag.min()) / cell).astype(int)
    inked = np.zeros((row.max() + 1, col.max() + 1), bool)
    inked[row, col] = True
    labels, _ = ndimage.label(inked, structure=np.ones((3, 3)))

    label_of_line = np.zeros(len(lines), int)
    label_of_line[seg_owner[seg]] = labels[row, col]
    chunks: dict[int, list[np.ndarray]] = {}
    for line, label in zip(lines, label_of_line.tolist()):
        chunks.setdefault(label, []).append(line)
    return list(chunks.values())


def _order_chunk(lines: list[np.ndarray], mode: str, band_mm: float,
                 pen: complex) -> list[np.ndarray]:
    ordered: list[np.ndarray] = []
    for band in _bands(lines, mode, band_mm):
        index = vp.LineIndex(band, reverse=True)
        while len(index) > 0:
            idx, reverse = index.find_nearest(pen)
            line = index.pop(idx)
            if reverse:
                line = line[::-1]
            ordered.append(line)
            pen = line[-1]
    return ordered


def order_lines(lines: list[np.ndarray], mode: str, band_mm: float,
                start: complex = 0j) -> list[np.ndarray]:
    """``lines`` (complex polylines, in mm) in drawing order for a pen at ``start``."""
    if not lines:
        return []
    remaining = []
    for chunk in _chunks(lines):
        edge = 0.0 if mode == "nearest" else min(_leading_edge(line, mode) for line in chunk)
        ends = np.array([end for line in chunk for end in (line[0], line[-1])])
        remaining.append((edge, chunk, ends))

    ordered: list[np.ndarray] = []
    pen = start
    while remaining:
        reach = min(edge for edge, _, _ in remaining) + band_mm
        nearest = min((i for i, item in enumerate(remaining) if item[0] <= reach),
                      key=lambda i: np.abs(remaining[i][2] - pen).min())
        _, chunk, _ = remaining.pop(nearest)
        ordered += _order_chunk(chunk, mode, band_mm, pen)
        pen = ordered[-1][-1]
    return ordered


def _path_data(line: np.ndarray) -> str:
    points = " L".join(f"{p.real:.4f},{p.imag:.4f}" for p in line)
    return f"M{points}"


def _read_lines(root, wrapper, drawing: list, crop: bool = False) -> list[np.ndarray]:
    """The polylines ``drawing`` puts on the page, in mm, read through a document
    holding only it and the wrapper's transform. A ``<use>`` may point into a part
    of the document not being read, so when there are any the rest comes along as
    ``<defs>``, available but not drawn. ``crop`` cuts them at the page edge."""
    doc = etree.Element(root.tag, root.attrib, nsmap=root.nsmap)
    group = etree.SubElement(doc, wrapper.tag, wrapper.attrib)
    held = etree.SubElement(group, f"{{{svg_utils.SVG_NS}}}defs")
    has_use = root.find(f".//{{{svg_utils.SVG_NS}}}use") is not None
    for child in wrapper:
        if child in drawing:
            group.append(deepcopy(child))
        elif child.tag not in svg_utils._DRAWABLE_TAGS:
            group.append(deepcopy(child))
        elif has_use:
            held.append(deepcopy(child))
    text = etree.tostring(doc, encoding="unicode")
    # No crop unless asked: ordering decides order, not what gets drawn. The
    # crop is for a skewed machine, where the driver cannot cut at the page
    # (see plot_worker._apply_line_order).
    collection, _, _ = vp.read_svg(io.StringIO(text), _QUANTIZATION, crop=crop)
    return [line / _MM for line in collection if len(line) > 1]


def _fill(group, lines: list[np.ndarray]) -> None:
    for line in lines:
        etree.SubElement(group, f"{{{svg_utils.SVG_NS}}}path").set("d", _path_data(line))


def order_placed_svg(src: Path, dst: Path, mode: str, band_mm: float,
                     crop: bool = False) -> None:
    """Write ``dst``: ``src`` — a ``transform_to_paper`` output — with each layer's
    lines flattened and re-ordered. Anything outside a layer is sorted as one
    group, at the place the first of it stood. ``crop`` also cuts every line at
    the page edge; with ``mode`` "off" that is all that happens, in read order."""
    root = etree.parse(str(src)).getroot()
    wrapper = root[0]
    drawn = [el for el in wrapper if el.tag in svg_utils._DRAWABLE_TAGS]
    orphans = [el for el in drawn if not svg_utils._is_layer(el)]
    parts = []
    for el in drawn:
        if svg_utils._is_layer(el):
            parts.append([el])
        elif el is orphans[0]:
            parts.append(orphans)

    # All read before anything changes, since a <use> can point into any of it.
    pen = 0j
    ordered: list[list[np.ndarray]] = []
    for part in parts:
        lines = _read_lines(root, wrapper, part, crop)
        ordered.append(lines if mode == "off" else order_lines(lines, mode, band_mm, pen))
        if ordered[-1]:
            pen = ordered[-1][-1][-1]

    for part, lines in zip(parts, ordered):
        if svg_utils._is_layer(part[0]):
            for child in list(part[0]):
                part[0].remove(child)
            part[0].attrib.pop("transform", None)
            _fill(part[0], lines)
        else:
            group = etree.Element(f"{{{svg_utils.SVG_NS}}}g")
            wrapper.insert(wrapper.index(part[0]), group)
            _fill(group, lines)
            for el in part:
                wrapper.remove(el)
    wrapper.attrib.pop("transform", None)

    tmp = dst.with_name(f".{dst.stem}.partial{dst.suffix}")
    etree.ElementTree(root).write(str(tmp), xml_declaration=True, encoding="utf-8")
    os.replace(tmp, dst)


if __name__ == "__main__":
    order_placed_svg(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], float(sys.argv[4]),
                     crop=sys.argv[5:] == ["crop"])
