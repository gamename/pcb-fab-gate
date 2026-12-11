"""SVW-0034 Amendment 4 (SVW-239, PL19) - every polarized part shows its polarity on silkscreen.

Nothing else in this gate looks at silkscreen meaning: a part placed backwards
by the assembler, or soldered backwards on the bench, passes ERC, DRC and every
geometry check, because the copper is right and only the orientation is wrong.
Tennis's standing rule (2026-12-11): every polarized part carries a visible
marker that names its polarity, outside the part body, so it still shows once
the part is placed and in the assembler's placement preview.

Classes, decided from the reference prefix and footprint name (never from a
hand-kept list, so a new board is covered with no setup):

* ``ic``        U, IC, Q, ...: a pin-1 dot (silk circle or filled polygon) by pin 1.
* ``diode``     D, LED: a cathode marker (bar, dot or triangle) by the cathode,
                pad 1 in KiCad's diode/LED footprints, or pad "K" when present.
* ``cap``       C on a polarized footprint (CP_*, tantalum, electrolytic): a "+"
                (silk text, or two crossing silk strokes) or a dot by the + pad.
* ``connector`` J, P, CN, BT, BAT with 2+ pads: a pin-1 marker by pin 1, and for a
                two-pin power connector (one ground pin) a "+" or dot by the
                non-ground pin.

A marker is a silk item on the part's own side (in the footprint or on the
board) whose every vertex is nearer the marked pad than any other pad of the
part, within ``MAX_MARKER_DISTANCE_MM`` of it, and not wholly inside the part
body (the Fab outline's bounding box, or the pads' hull when there is none).

A part that is not polarized despite its class (a reversible USB-C receptacle,
a module with no pads) is declared per ref in ``pcb-capability.yml``
``declared_polarity_exemptions`` with a written reason. There is no automatic
exemption.

``--sheet`` writes the release's polarity sheet: one PDF page per board side
with every polarized part's marked pad highlighted, then a table of each part,
its class, the marked pad and the net on every pin.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from pathlib import Path

from shapely.geometry import LineString, Point, Polygon, box
from shapely.ops import unary_union

from . import capability as capability_mod
from . import sexp
from .arming import _is_placeholder_reason
from .layers import footprint_reference, pad_land_geometry, read_xy_points
from .project import ProjectFiles
from .report import Report

VIOLATION_CODE = "missing_polarity_marker"
MAX_MARKER_DISTANCE_MM = 1.5
# A vertex must be at least this much nearer the marked pad than any other pad.
_NEARER_MARGIN_MM = 0.05
# A marker may touch the body outline; it must not sit wholly inside it.
_BODY_INSET_MM = 0.05
_PLUS_STROKE_MAX_MM = 2.5

IC_PREFIXES = ("U", "IC", "Q", "VR", "REG")
DIODE_PREFIXES = ("D", "LED", "CR", "ZD")
CONNECTOR_PREFIXES = ("J", "P", "CN", "BT", "BAT", "X")
POLARIZED_CAP_FOOTPRINT = re.compile(r"CP_|Tantal|Elec|Polar|Supercap|EDLC", re.IGNORECASE)
GROUND_NET = re.compile(r"(^|[/_])(GND|VSS|AGND|DGND|PGND|BAT-|VBAT-|V-)$|^-", re.IGNORECASE)

_SILK_KINDS = ("line", "rect", "poly", "circle", "arc", "text")


@dataclass
class SilkItem:
    kind: str
    geom: object
    text: str = ""
    owner: str | None = None  # footprint ref, or None for a board-level item

    @property
    def is_dot(self) -> bool:
        return self.kind in ("circle", "poly") or (self.kind == "rect" and self.geom.area > 0)

    @property
    def is_plus_text(self) -> bool:
        return self.kind == "text" and self.text.strip() in ("+", "(+)")


@dataclass
class Part:
    ref: str
    value: str
    footprint: str
    side: str  # "F" or "B"
    klass: str
    pads: dict[str, object]
    nets: dict[str, str]
    body: object
    marked_pad: str | None = None
    plus_pad: str | None = None
    found: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    exempt_reason: str | None = None

    @property
    def ok(self) -> bool:
        return self.exempt_reason is not None or not self.missing


def _prefix(ref: str) -> str:
    match = re.match(r"[A-Za-z]+", ref)
    return match.group(0).upper() if match else ""


def classify(ref: str, footprint_name: str, pad_count: int) -> str | None:
    prefix = _prefix(ref)
    if prefix == "C" or prefix == "CP":
        return "cap" if prefix == "CP" or POLARIZED_CAP_FOOTPRINT.search(footprint_name) else None
    if pad_count < 2:
        return None
    if prefix in DIODE_PREFIXES:
        return "diode"
    if prefix in IC_PREFIXES:
        return "ic"
    if prefix in CONNECTOR_PREFIXES:
        return "connector"
    return None


def _transform(footprint: sexp.Node):
    at = sexp.child(footprint, "at")
    fx, fy = sexp.as_float(at[1]), sexp.as_float(at[2])
    th = math.radians(sexp.as_float(at[3]) if len(at) > 3 else 0.0)
    cos, sin = math.cos(th), math.sin(th)
    # KiCad y-down rotation, same convention as layers._place_pad_outline.
    return lambda x, y: (fx + x * cos + y * sin, fy - x * sin + y * cos)


def _identity(x: float, y: float) -> tuple[float, float]:
    return (x, y)


def _xy(node: sexp.Node, name: str) -> tuple[float, float] | None:
    found = sexp.child(node, name)
    if found is None or len(found) < 3:
        return None
    return sexp.as_float(found[1]), sexp.as_float(found[2])


def _layer(node: sexp.Node) -> str:
    found = sexp.child(node, "layer")
    return str(found[1]) if found is not None and len(found) > 1 else ""


def _stroke_width(node: sexp.Node) -> float:
    stroke = sexp.child(node, "stroke")
    width = sexp.child(stroke, "width") if stroke is not None else sexp.child(node, "width")
    return sexp.as_float(width[1]) if width is not None and len(width) > 1 else 0.1


def _filled(node: sexp.Node) -> bool:
    fill = sexp.child(node, "fill")
    return fill is not None and len(fill) > 1 and str(fill[1]) in ("yes", "solid")


def item_geometry(node: sexp.Node, transform) -> tuple[str, object, str] | None:
    """(kind, world geometry, text) for one silk graphic, or None if it isn't one we read."""
    tag = sexp.tag(node) or ""
    kind = tag.split("_", 1)[-1]
    if kind not in _SILK_KINDS:
        return None
    width = _stroke_width(node)
    text = ""
    if kind == "line":
        start, end = _xy(node, "start"), _xy(node, "end")
        if start is None or end is None:
            return None
        geom = LineString([transform(*start), transform(*end)])
    elif kind == "rect":
        start, end = _xy(node, "start"), _xy(node, "end")
        if start is None or end is None:
            return None
        (x0, y0), (x1, y1) = start, end
        poly = Polygon([transform(x0, y0), transform(x1, y0), transform(x1, y1), transform(x0, y1)])
        geom = poly if _filled(node) else poly.exterior
    elif kind == "poly":
        pts = sexp.child(node, "pts")
        coords = [transform(*p) for p in read_xy_points(pts)] if pts is not None else []
        if len(coords) < 3:
            return None
        geom = Polygon(coords)
        if not geom.is_valid:
            geom = geom.buffer(0)
    elif kind == "circle":
        center, end = _xy(node, "center"), _xy(node, "end")
        if center is None or end is None:
            return None
        disc = Point(transform(*center)).buffer(math.dist(center, end), quad_segs=8)
        geom = disc if _filled(node) else disc.exterior
    elif kind == "arc":
        start, mid, end = _xy(node, "start"), _xy(node, "mid"), _xy(node, "end")
        if start is None or mid is None or end is None:
            return None
        geom = LineString([transform(*start), transform(*mid), transform(*end)])
    else:  # text
        if tag == "fp_text" and (len(node) < 2 or node[1] != "user"):
            return None
        text = str(node[2]) if tag == "fp_text" and len(node) > 2 else str(node[1]) if len(node) > 1 else ""
        at = _xy(node, "at")
        if at is None or text.startswith("${"):
            return None
        size = 1.0
        font = list(sexp.find_all(node, "size"))
        if font:
            size = sexp.as_float(font[0][1])
        geom = Point(transform(*at)).buffer(size * max(len(text), 1) / 2, quad_segs=4)
        return (kind, geom, text)
    return (kind, geom.buffer(width / 2, quad_segs=4) if width > 0 else geom, text)


def _silk_side(layer: str) -> str | None:
    if layer in ("F.SilkS", "F.Silkscreen"):
        return "F"
    if layer in ("B.SilkS", "B.Silkscreen"):
        return "B"
    return None


def _property(footprint: sexp.Node, name: str) -> str:
    for prop in sexp.children(footprint, "property"):
        if len(prop) > 2 and prop[1] == name:
            return str(prop[2])
    return ""


def _fab_body(footprint: sexp.Node, side: str, transform, pads: dict[str, object]):
    shapes = []
    for node in footprint:
        if isinstance(node, list) and _layer(node) in (f"{side}.Fab",):
            parsed = item_geometry(node, transform)
            if parsed is not None and parsed[0] != "text":
                shapes.append(parsed[1])
    if shapes:
        return box(*unary_union(shapes).bounds)
    return unary_union(list(pads.values())).convex_hull if pads else None


def collect(root: sexp.Node) -> tuple[list[Part], dict[str, list[SilkItem]], list[str]]:
    """Every polarized part, every silk item per side, and refs skipped for having no pads."""
    silk: dict[str, list[SilkItem]] = {"F": [], "B": []}
    parts: list[Part] = []
    no_pads: list[str] = []

    for node in root:
        if isinstance(node, list) and (sexp.tag(node) or "").startswith("gr_"):
            side = _silk_side(_layer(node))
            parsed = item_geometry(node, _identity) if side else None
            if parsed:
                silk[side].append(SilkItem(*parsed))

    for footprint in sexp.children(root, "footprint"):
        ref = footprint_reference(footprint)
        fp_name = str(footprint[1]) if len(footprint) > 1 else ""
        side = (_layer(footprint) or "F.Cu")[0]
        transform = _transform(footprint)
        for node in footprint:
            if not isinstance(node, list):
                continue
            item_side = _silk_side(_layer(node))
            parsed = item_geometry(node, transform) if item_side else None
            if parsed:
                silk[item_side].append(SilkItem(*parsed, owner=ref))

        pads: dict[str, object] = {}
        nets: dict[str, str] = {}
        for pad in sexp.children(footprint, "pad"):
            number = str(pad[1]) if len(pad) > 1 else ""
            if not number or (len(pad) > 2 and pad[2] == "np_thru_hole"):
                continue
            geom = pad_land_geometry(footprint, pad)
            if geom is None:
                continue
            pads[number] = unary_union([pads[number], geom]) if number in pads else geom
            net = sexp.child(pad, "net")
            nets.setdefault(number, str(net[-1]) if net is not None and len(net) > 1 else "")

        numbered = {k for k in pads if k.upper() not in ("MP", "SH", "EP")} or set(pads)
        klass = classify(ref, fp_name, len(numbered))
        if klass is None:
            if _prefix(ref) in IC_PREFIXES + CONNECTOR_PREFIXES and not pads:
                no_pads.append(ref)
            continue
        parts.append(
            Part(
                ref=ref,
                value=_property(footprint, "Value"),
                footprint=fp_name.split(":")[-1],
                side=side,
                klass=klass,
                pads=pads,
                nets=nets,
                body=_fab_body(footprint, side, transform, pads),
            )
        )
    return parts, silk, no_pads


def _first_pad(pads: dict[str, object], *names: str) -> str | None:
    for name in names:
        if name in pads:
            return name
    return None


def _plus_pad(part: Part) -> str | None:
    """The positive pad of a polarized cap or two-pin power connector, else None."""
    if part.klass == "cap":
        return _first_pad(part.pads, "1", "+", "A")
    if part.klass == "connector":
        signal = [k for k in part.pads if k.upper() not in ("MP", "SH", "EP")]
        if len(signal) == 2:
            grounds = [k for k in signal if GROUND_NET.search(part.nets.get(k, ""))]
            if len(grounds) == 1:
                return next(k for k in signal if k not in grounds)
    return None


def _is_marker_for(item: SilkItem, part: Part, pad: str) -> bool:
    if item.owner not in (None, part.ref):
        return False
    target = part.pads[pad]
    others = [g for k, g in part.pads.items() if k != pad]
    if item.geom.distance(target) > MAX_MARKER_DISTANCE_MM:
        return False
    if part.body is not None and part.body.buffer(-_BODY_INSET_MM).contains(item.geom):
        return False
    geom = item.geom
    coords = list(geom.exterior.coords) if hasattr(geom, "exterior") else list(geom.coords)
    for x, y in coords or [geom.centroid.coords[0]]:
        vertex = Point(x, y)
        nearest_other = min((vertex.distance(g) for g in others), default=math.inf)
        if vertex.distance(target) + _NEARER_MARGIN_MM >= nearest_other:
            return False
    return True


def _plus_strokes(items: list[SilkItem]) -> list[SilkItem]:
    """Pairs of short crossing silk strokes, merged into one item each: a '+' drawn with lines."""
    strokes = [i for i in items if i.kind == "line" and i.geom.length <= _PLUS_STROKE_MAX_MM * 2]
    merged = []
    for a_index, a in enumerate(strokes):
        for b in strokes[a_index + 1:]:
            if a.owner == b.owner and a.geom.intersects(b.geom) and not a.geom.within(b.geom.buffer(0.01)):
                merged.append(SilkItem("plus", a.geom.union(b.geom), "+", a.owner))
    return merged


def judge(part: Part, items: list[SilkItem]) -> None:
    near = lambda pad, pred: [i for i in items if pred(i) and _is_marker_for(i, part, pad)]  # noqa: E731
    any_mark = lambda i: True  # noqa: E731
    dot = lambda i: i.is_dot  # noqa: E731
    plus_or_dot = lambda i: i.is_dot or i.is_plus_text or i.kind == "plus"  # noqa: E731

    if part.klass == "ic":
        part.marked_pad = _first_pad(part.pads, "1", "A1")
        need = [("pin-1 dot", part.marked_pad, dot)]
    elif part.klass == "diode":
        part.marked_pad = _first_pad(part.pads, "K", "1")
        need = [("cathode marker", part.marked_pad, any_mark)]
    elif part.klass == "cap":
        part.marked_pad = part.plus_pad = _plus_pad(part)
        need = [("'+' or dot on the + pad", part.marked_pad, plus_or_dot)]
    else:
        part.marked_pad = _first_pad(part.pads, "1", "A1")
        need = [("pin-1 marker", part.marked_pad, any_mark)]
        part.plus_pad = _plus_pad(part)
        if part.plus_pad is not None:
            need.append(("'+' or dot on the + pin", part.plus_pad, plus_or_dot))

    for label, pad, pred in need:
        if pad is None:
            part.missing.append(f"{label}: no pad 1/K/+ to mark")
            continue
        hits = near(pad, pred)
        if hits:
            part.found.append(f"{label} by pad {pad} ({hits[0].kind})")
        else:
            part.missing.append(f"{label} by pad {pad} (net {part.nets.get(pad, '')!r})")


def evaluate(root: sexp.Node, exemptions: dict[str, str]) -> tuple[list[Part], list[str]]:
    parts, silk, no_pads = collect(root)
    plus = {side: _plus_strokes(items) for side, items in silk.items()}
    for part in parts:
        if part.ref in exemptions:
            part.exempt_reason = exemptions[part.ref]
            continue
        judge(part, silk[part.side] + plus[part.side])
    return parts, no_pads


def _canary(root: sexp.Node, exemptions: dict[str, str], report: Report) -> None:
    """RULE 1.1: strip every silk item from one marked part; the check must then fail it."""
    parts, _ = evaluate(root, exemptions)
    victim = next((p for p in parts if p.exempt_reason is None and p.ok), None)
    if victim is None:
        report.check("canary: no passing polarized part to strip (every part already fails or is exempt)")
        return
    _, silk, _ = collect(root)
    stripped = {side: [i for i in items if i.owner != victim.ref and not (
        i.owner is None and any(i.geom.distance(g) <= MAX_MARKER_DISTANCE_MM for g in victim.pads.values()))]
        for side, items in silk.items()}
    victim.found, victim.missing = [], []
    judge(victim, stripped[victim.side] + _plus_strokes(stripped[victim.side]))
    if victim.missing:
        report.check(f"canary: {victim.ref} with its silk removed is reported ({victim.missing[0]})")
    else:
        report.fail("polarity_canary_inert", f"canary: {victim.ref} with its silk removed still passed")


def _check_declarations(cap, parts: list[Part], report: Report) -> dict[str, str]:
    declared: dict[str, str] = {}
    for entry in cap.declared_polarity_exemptions:
        if entry.ref in declared:
            report.fail("duplicate_polarity_exemption", f"declared_polarity_exemptions lists {entry.ref} twice")
        if _is_placeholder_reason(entry.reason):
            report.fail(
                "placeholder_polarity_exemption_reason",
                f"declared_polarity_exemptions entry for {entry.ref} has an empty or placeholder reason "
                f"({entry.reason!r}) - the declaration is the review",
            )
        declared[entry.ref] = entry.reason
    refs = {p.ref for p in parts}
    for ref in sorted(set(declared) - refs):
        report.fail(
            "stale_polarity_exemption",
            f"declared_polarity_exemptions names {ref}, which is not a polarized part on this board",
        )
    return declared


def run(files: ProjectFiles, sheet: str | None = None) -> Report:
    report = Report(tool="pcb-gate polarity", project=files.base_name)
    try:
        cap = capability_mod.load(files.capability_file)
    except capability_mod.CapabilityError as exc:
        report.fail("missing_capability_file", str(exc))
        return report

    root = sexp.parse_file(files.pcb_file)
    first_pass, _ = evaluate(root, {})
    exemptions = _check_declarations(cap, first_pass, report)
    parts, no_pads = evaluate(root, exemptions)

    for ref in no_pads:
        report.skip(f"{ref}: no pads on this board (nothing to orient)")
    report.check(f"{len(parts)} polarized part(s) found, {len(exemptions)} declared exempt")
    for part in parts:
        if part.exempt_reason is not None:
            report.check(f"{part.ref} ({part.klass}) exempt: {part.exempt_reason!r}")
        elif part.missing:
            for missing in part.missing:
                report.fail(
                    VIOLATION_CODE,
                    f"{part.ref} ({part.klass}, {part.footprint}, {'top' if part.side == 'F' else 'bottom'}): "
                    f"no {missing} on silk, outside the body - add one, or declare the part in "
                    "pcb-capability.yml declared_polarity_exemptions",
                )
        else:
            report.check(f"{part.ref} ({part.klass}): {'; '.join(part.found)}")
    _canary(root, exemptions, report)

    if sheet:
        from .polarity_sheet import write_sheet

        write_sheet(Path(sheet), files.base_name, root, parts)
        report.check(f"polarity sheet written to {sheet}")
    return report
