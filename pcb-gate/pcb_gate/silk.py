"""Silkscreen DFM checks ported from JLCDFM (pcb-fab-gate #25).

KiCad DRC checks silk against pads (`silk_over_copper`) and the board edge
(`silk_edge_clearance`), but nothing in KiCad or this gate checked the three
silkscreen items JLCDFM reports that a board can fail on:

Silk over a hole fails the gate (JLCDFM grades it "Danger"). Thin silk and
small text are printed as warnings and kept in the JSON report (JLCDFM grades
them "Warning"; JLC prints 0.12 mm stock-footprint silk). `FAILING_CODES`
holds the split.

1. **Silk line width.** Every silk stroke (lines, arcs, outlines, text stroke
   thickness) must be at least `min_silk_line_width_mm`. The field was required
   in `pcb-capability.yml` but never enforced: mh2-wifi-module v1.1.0 passed the
   gate with 43 silk strokes at 0.12 mm against its own 0.15 mm minimum.
2. **Silk text height.** Every visible silk text must be at least
   `min_silk_text_height_mm` tall. Also required, also never enforced.
3. **Silk to hole.** No silk within `silk_to_hole_mm` of any drilled hole: vias
   (measured to the via's copper disc, which is what JLCDFM measures), plated and
   non-plated pad holes, and slots. Silk over a via is the JLCDFM "Danger" item
   mh2-wifi-module v1.1.0 hit three times; this check finds the same three.
   `silk_to_hole_mm` is optional: without it the check fails only silk that
   touches a hole (0 mm) and says so in the report.

Reads raw geometry only, like `overlap` and `via-in-pad` (`sexp.py` + shapely).
Text is tested as its box (KiCad stroke font: about 0.8 x size per character,
justification, rotation and multi-line applied), so a text box may be slightly
larger than the inked strokes; a hit names the text so a person can see it.
Hidden text is not printed and is skipped. A built-in canary adds one thin silk
line across a hole to a throwaway copy and must see both failures.
"""
from __future__ import annotations

import copy
import math
from dataclasses import dataclass

from shapely.affinity import rotate as shapely_rotate
from shapely.affinity import translate as shapely_translate
from shapely.geometry import LineString, Point, box

from . import capability as capability_mod
from . import sexp
from .layers import _pad_local_outline, _place_pad_outline, footprint_reference
from .polarity import _filled, _layer, _silk_side, _stroke_width, _transform, _xy, item_geometry
from .project import ProjectFiles
from .report import Report

WIDTH_CODE = "silk_line_width"
TEXT_HEIGHT_CODE = "silk_text_height"
HOLE_CODE = "silk_to_hole"

# JLCDFM grades silk over a hole "Danger" and thin silk or small text "Warning".
# The gate fails the first and prints the second (Tennis, 2026-12-16).
FAILING_CODES = frozenset({HOLE_CODE})

# Stroke-font advance per character as a fraction of the glyph width (KiCad
# newstroke capitals and digits run 0.7-0.9 x size); line pitch per KiCad's
# default 1.62 x height interline spacing.
_CHAR_ADVANCE = 0.8
_LINE_PITCH = 1.62
_EPSILON_MM = 1e-6


@dataclass
class SilkShape:
    label: str
    side: str
    width: float  # stroke width, or text thickness
    geom: object  # world geometry, stroke included
    text: str | None = None
    height: float | None = None
    filled: bool = False


@dataclass
class Hole:
    label: str
    geom: object


def _hidden(node: sexp.Node) -> bool:
    hide = sexp.child(node, "hide")
    if hide is not None and (len(hide) < 2 or str(hide[1]) == "yes"):
        return True
    if any(x == "hide" for x in node if isinstance(x, str)):
        return True
    effects = sexp.child(node, "effects")
    if effects is not None:
        if any(x == "hide" for x in effects if isinstance(x, str)):
            return True
        inner = sexp.child(effects, "hide")
        if inner is not None and (len(inner) < 2 or str(inner[1]) == "yes"):
            return True
    return False


def _font(node: sexp.Node) -> tuple[float, float, float]:
    """(height, width, thickness) of a text's font; KiCad's defaults when absent."""
    effects = sexp.child(node, "effects")
    font = sexp.child(effects, "font") if effects is not None else None
    height = width = 1.0
    thickness = 0.15
    if font is not None:
        size = sexp.child(font, "size")
        if size is not None and len(size) > 2:
            height, width = sexp.as_float(size[1]), sexp.as_float(size[2])
        thick = sexp.child(font, "thickness")
        if thick is not None and len(thick) > 1:
            thickness = sexp.as_float(thick[1])
        else:
            thickness = height * 0.15  # KiCad's default stroke for a font with no thickness
    return height, width, thickness


def _justify(node: sexp.Node) -> set[str]:
    effects = sexp.child(node, "effects")
    just = sexp.child(effects, "justify") if effects is not None else None
    return {str(x) for x in just[1:] if isinstance(x, str)} if just is not None else set()


def text_box(node: sexp.Node, text: str, fp_pose: tuple[float, float, float] | None):
    """World-space box of one text's ink, stroke included."""
    at = sexp.child(node, "at")
    tx, ty = sexp.as_float(at[1]), sexp.as_float(at[2])
    angle = sexp.as_float(at[3]) if len(at) > 3 else 0.0
    height, width, thickness = _font(node)
    lines = text.split("\n") or [""]
    w = max(len(line) for line in lines) * width * _CHAR_ADVANCE
    h = height + (len(lines) - 1) * height * _LINE_PITCH
    just = _justify(node)
    left = "left" in just
    right = "right" in just
    if "mirror" in just:
        left, right = right, left
    x0 = 0.0 if left else -w if right else -w / 2
    # y-down: "top" hangs the text below its anchor, "bottom" stands it above.
    y0 = 0.0 if "top" in just else -h if "bottom" in just else -h / 2
    local = box(x0, y0, x0 + w, y0 + h).buffer(thickness / 2, join_style="mitre")
    if fp_pose is None:
        local = shapely_rotate(local, -angle, origin=(0, 0))
        return shapely_translate(local, tx, ty)
    # Footprint text: offset rotates with the footprint, stored angle is absolute (as for pads).
    return _place_pad_outline(local, fp_pose, (tx, ty, angle))


def _text_value(node: sexp.Node) -> str | None:
    tag = sexp.tag(node)
    if tag == "property":
        return str(node[2]) if len(node) > 2 else None
    if tag == "fp_text":
        return str(node[2]) if len(node) > 2 else None
    if tag == "gr_text":
        return str(node[1]) if len(node) > 1 else None
    return None


def _resolve(text: str, ref: str, value: str) -> str:
    return text.replace("${REFERENCE}", ref).replace("${VALUE}", value)


def _shape(node: sexp.Node, label: str, side: str, transform, fp_pose, ref: str, value: str) -> SilkShape | None:
    tag = sexp.tag(node) or ""
    if tag in ("property", "fp_text", "gr_text"):
        if _hidden(node) or sexp.child(node, "at") is None:
            return None
        raw = _text_value(node)
        if raw is None:
            return None
        text = _resolve(raw, ref, value)
        if not text.strip():
            return None
        height, _width, thickness = _font(node)
        return SilkShape(f"{label} text {text!r}", side, thickness, text_box(node, text, fp_pose), text, height)
    parsed = item_geometry(node, transform)
    if parsed is None or parsed[0] == "text":
        return None
    kind = parsed[0]
    return SilkShape(f"{label} {kind}", side, _stroke_width(node), parsed[1], filled=_filled(node))


def collect_silk(root: sexp.Node) -> list[SilkShape]:
    shapes: list[SilkShape] = []
    for node in root:
        if not isinstance(node, list) or not (sexp.tag(node) or "").startswith("gr_"):
            continue
        side = _silk_side(_layer(node))
        if side is None:
            continue
        where = _xy(node, "at") or _xy(node, "start") or _xy(node, "center")
        label = f"board {side}.SilkS" + (f" at ({where[0]:g}, {where[1]:g})" if where else "")
        shape = _shape(node, label, side, lambda x, y: (x, y), None, "", "")
        if shape:
            shapes.append(shape)

    for footprint in sexp.children(root, "footprint"):
        ref = footprint_reference(footprint)
        value = next(
            (str(p[2]) for p in sexp.children(footprint, "property") if len(p) > 2 and p[1] == "Value"), ""
        )
        at = sexp.child(footprint, "at")
        fp_pose = (
            sexp.as_float(at[1]),
            sexp.as_float(at[2]),
            sexp.as_float(at[3]) if len(at) > 3 else 0.0,
        )
        transform = _transform(footprint)
        for node in footprint:
            if not isinstance(node, list):
                continue
            side = _silk_side(_layer(node))
            if side is None:
                continue
            shape = _shape(node, f"{ref} {side}.SilkS", side, transform, fp_pose, ref, value)
            if shape:
                shapes.append(shape)
    return shapes


def _drill_outline(drill: sexp.Node) -> tuple[object, tuple[float, float]] | None:
    """(local hole outline, local offset) from a pad's (drill ...) node."""
    nums = [x for x in drill[1:] if isinstance(x, str) and x != "oval"]
    if not nums:
        return None
    dx = sexp.as_float(nums[0])
    dy = sexp.as_float(nums[1]) if "oval" in drill[1:] and len(nums) > 1 else dx
    if dx <= 0:
        return None
    offset = sexp.child(drill, "offset")
    off = (sexp.as_float(offset[1]), sexp.as_float(offset[2])) if offset is not None else (0.0, 0.0)
    return _pad_local_outline("oval", dx, dy), off


def collect_holes(root: sexp.Node, report: Report | None = None) -> list[Hole]:
    holes: list[Hole] = []
    for via in sexp.children(root, "via"):
        at, drill = sexp.child(via, "at"), sexp.child(via, "drill")
        if at is None or drill is None:
            if report is not None:
                report.skip("via with no position or drill could not be read", blocking=True)
            continue
        x, y = sexp.as_float(at[1]), sexp.as_float(at[2])
        d = sexp.as_float(drill[1])
        # A via is measured to its copper disc, not its drill: silk on a tented via's ring is
        # what JLCDFM reports as silk-to-hole 0 mm (mh2-wifi-module v1.1.0, three hits, all
        # within the ring and none over the drill itself). KiCad's silk_over_copper skips it
        # because the ring is under mask.
        sizes = [sexp.as_float(n[1]) for n in sexp.find_all(via, "size") if len(n) > 1]
        size = max(sizes + [d])
        holes.append(
            Hole(f"via at ({x:g}, {y:g}) size {size:g} drill {d:g}", Point(x, y).buffer(size / 2, quad_segs=16))
        )

    for footprint in sexp.children(root, "footprint"):
        ref = footprint_reference(footprint)
        fp_at = sexp.child(footprint, "at")
        fp_pose = (
            sexp.as_float(fp_at[1]),
            sexp.as_float(fp_at[2]),
            sexp.as_float(fp_at[3]) if len(fp_at) > 3 else 0.0,
        )
        for pad in sexp.children(footprint, "pad"):
            drill = sexp.child(pad, "drill")
            if drill is None:
                continue
            outline = _drill_outline(drill)
            pad_at = sexp.child(pad, "at")
            if outline is None or pad_at is None:
                continue
            local, (ox, oy) = outline
            p_angle = sexp.as_float(pad_at[3]) if len(pad_at) > 3 else 0.0
            # The drill offset is in the pad's own frame.
            th = math.radians(p_angle)
            px = sexp.as_float(pad_at[1]) + ox * math.cos(th) + oy * math.sin(th)
            py = sexp.as_float(pad_at[2]) - ox * math.sin(th) + oy * math.cos(th)
            kind = "NPTH" if len(pad) > 2 and pad[2] == "np_thru_hole" else "hole"
            number = str(pad[1]) if len(pad) > 1 else "?"
            holes.append(Hole(f"{ref}.{number} {kind}", _place_pad_outline(local, fp_pose, (px, py, p_angle))))
    return holes


def evaluate(shapes: list[SilkShape], holes: list[Hole], cap: capability_mod.Capability) -> list[tuple[str, str]]:
    """Every (code, message) finding."""
    min_width = cap.constraints["min_silk_line_width_mm"]
    min_height = cap.constraints["min_silk_text_height_mm"]
    clearance = cap.constraints.get("silk_to_hole_mm", 0.0)
    findings: list[tuple[str, str]] = []
    for shape in shapes:
        # A filled shape's ink is its area, not its outline stroke (a 0.6 mm polarity dot drawn with a 0.1 mm edge).
        if shape.width < min_width - _EPSILON_MM and not shape.filled:
            what = "stroke thickness" if shape.text is not None else "line width"
            findings.append(
                (WIDTH_CODE, f"{shape.label}: {what} {shape.width:g} mm < min_silk_line_width_mm {min_width:g} mm")
            )
        if shape.height is not None and shape.height < min_height - _EPSILON_MM:
            findings.append(
                (TEXT_HEIGHT_CODE, f"{shape.label}: height {shape.height:g} mm < min_silk_text_height_mm {min_height:g} mm")
            )
    for shape in shapes:
        for hole in holes:
            gap = shape.geom.distance(hole.geom)
            touching = gap <= _EPSILON_MM
            if touching or gap < clearance - _EPSILON_MM:
                where = "over" if touching else f"{gap:.3f} mm from"
                findings.append(
                    (HOLE_CODE, f"{shape.label} is {where} {hole.label} (silk_to_hole_mm {clearance:g})")
                )
    return findings


def _canary(root: sexp.Node, holes: list[Hole], cap: capability_mod.Capability, report: Report) -> None:
    """Add one under-width silk line across a hole (or anywhere, on a hole-less board) and require both hits."""
    min_width = cap.constraints["min_silk_line_width_mm"]
    if holes:
        cx, cy = holes[0].geom.centroid.x, holes[0].geom.centroid.y
    else:
        cx, cy = 0.0, 0.0
    trial = copy.deepcopy(root)
    trial.append(
        [
            "gr_line",
            ["start", str(cx - 1), str(cy)],
            ["end", str(cx + 1), str(cy)],
            ["stroke", ["width", str(min_width / 2)], ["type", "solid"]],
            ["layer", sexp.QStr("F.SilkS")],
        ]
    )
    codes = {code for code, _ in evaluate(collect_silk(trial), collect_holes(trial), cap)}
    want = {WIDTH_CODE} | ({HOLE_CODE} if holes else set())
    missed = want - codes
    if missed:
        report.fail(
            "silk_canary_inert",
            f"canary silk line ({min_width / 2:g} mm wide across {holes[0].label if holes else '(0, 0)'}) "
            f"was not reported as {', '.join(sorted(missed))} - the silk check cannot fail",
        )
    else:
        where = f"across {holes[0].label}" if holes else "(board has no holes)"
        report.check(f"canary: an injected {min_width / 2:g} mm silk line {where} is caught ({', '.join(sorted(want))})")


def run(files: ProjectFiles) -> Report:
    report = Report(tool="pcb-gate silk", project=files.base_name)
    try:
        cap = capability_mod.load(files.capability_file)
    except capability_mod.CapabilityError as exc:
        report.fail("missing_capability_file", str(exc))
        return report

    root = sexp.parse_file(files.pcb_file)
    shapes = collect_silk(root)
    holes = collect_holes(root, report)
    clearance = cap.constraints.get("silk_to_hole_mm")
    texts = sum(1 for s in shapes if s.text is not None)
    report.check(
        f"{len(shapes) - texts} silk stroke(s) and {texts} visible silk text(s) against "
        f"min_silk_line_width_mm {cap.constraints['min_silk_line_width_mm']:g}, "
        f"min_silk_text_height_mm {cap.constraints['min_silk_text_height_mm']:g}"
    )
    if clearance is None:
        report.check(
            f"silk vs {len(holes)} drilled hole(s): no silk_to_hole_mm in pcb-capability.yml, "
            "so only silk touching a hole fails (0 mm)"
        )
    else:
        report.check(f"silk vs {len(holes)} drilled hole(s) at silk_to_hole_mm {clearance:g}")

    for code, message in evaluate(shapes, holes, cap):
        if code in FAILING_CODES:
            report.fail(code, message)
        else:
            report.warn(code, message)
    _canary(root, holes, cap, report)
    return report
