"""SVW-0034 Amendment 6 (svw-governance#357) - JLC places every part on our pads.

`footprints` (Amendment 5) proves a footprint has the right pad *pattern*: it
fits the JLC/EasyEDA footprint after shifting it by the best offset, so an
origin that sits somewhere else passes. JLC does not shift anything. It puts
the origin of *its* library footprint at the CPL position, which is our
footprint's origin. When the two origins differ, every part of that line is
placed off its pads, and nothing in the gate saw it.

Trigger: mh2-door-pcb spin 3 reorder W2026122408061088 (2026-12-23). Q14/Q15
were changed at the order screen to JSM2050 (C2874710), whose JLC footprint
origin is 0.85 mm from the body centre. JLC's preview showed pins 1-4 fully
off their pads; it was found after payment.

The check, per assembled part with an LCSC number:

1. Take the part number from the order BOM when one is given (``--bom``),
   else from the board's LCSC field. The order BOM is what JLC builds, so an
   edit made there is checked too.
2. Fetch JLC's footprint for that number (EasyEDA components API, saved
   copies in ``easyeda-saved/`` or ``--easyeda-cache``), origin at its own
   origin.
3. Pick the rotation (0/90/180/270) that best matches the pad numbers, then
   lay the JLC pads over ours with the two origins on top of each other, no
   shift. That is where JLC will put them.
4. Every pad number the two share must be covered by at least
   ``MIN_PLACED_OVERLAP`` of the smaller pad. Pad numbers only one side has
   (merged drain tabs, connector mounting tabs) are not judged.

A failure prints how far JLC's origin is from ours and the corrected CPL
position (Mid X / Mid Y) that puts the part on its pads. A reviewed exception
is declared in ``pcb-capability.yml`` ``declared_placement_offsets`` (ref,
lcsc, reason), printed on every run; a stale declaration fails.

A part with no JLC footprint fails unless its footprint is declared in
``declared_footprint_sources`` (JLC publishes none, so JLC places it from
our CPL and its own engineer's judgement: check it in the preview).

The step proves it can fail (RULE 1.1): it shifts one passing part's JLC
footprint by ``CANARY_SHIFT_MM`` in memory and must then see it fail.

Not checked here: rotation against JLC's own convention (the CPL step's
rotation overrides and the placement preview cover that) and stock (``stock``).
"""
from __future__ import annotations

import csv
import math
from dataclasses import dataclass
from pathlib import Path

from shapely.affinity import rotate as shapely_rotate
from shapely.affinity import scale as shapely_scale
from shapely.affinity import translate as shapely_translate
from shapely.ops import unary_union

from . import capability as capability_mod
from . import sexp
from .arming import _is_placeholder_reason
from .cpl import in_assembly_scope, pcb_footprints
from .footprints import (
    LCSC_NUMBER,
    SAVED_EASYEDA_DIR,
    EasyEdaSource,
    FetchError,
    PadMap,
    _centre,
    _local_pads,
    _natural,
    _property,
    LCSC_FIELDS,
    easyeda_pads,
)
from .layers import footprint_reference
from .project import ProjectFiles
from .report import Report

VIOLATION_OFF_PADS = "placement_off_pads"
VIOLATION_NO_JLC_FOOTPRINT = "placement_no_jlc_footprint"
MIN_PLACED_OVERLAP = 0.5
CANARY_SHIFT_MM = 0.85
BOM_DESIGNATOR = ("Designator",)
BOM_LCSC = ("LCSC Part #", "JLCPCB Part #", "LCSC", "LCSC Part")


@dataclass
class Placed:
    ok: bool
    rotation: int
    shift: tuple[float, float]  # JLC origin -> where it should be, footprint frame (mm)
    worst: float  # smallest per-pad overlap
    problems: list[str]


def read_bom(path: str | Path) -> dict[str, str]:
    """Designator -> LCSC number from a JLC assembly BOM (csv)."""
    out: dict[str, str] = {}
    with open(path, newline="", encoding="utf-8-sig") as fh:
        for row in csv.DictReader(fh):
            refs = next((row[k] for k in BOM_DESIGNATOR if row.get(k)), "")
            lcsc = next((row[k].strip().upper() for k in BOM_LCSC if row.get(k) and row[k].strip()), "")
            for ref in refs.replace(";", ",").split(","):
                ref = ref.strip()
                if ref:
                    out[ref] = lcsc
    return out


def _best_rotation(board: PadMap, jlc: PadMap) -> int:
    common = [n for n in board if n in jlc]
    best = None
    for rotation in (0, 90, 180, 270):
        turned = {n: shapely_rotate(jlc[n], -rotation, origin=(0, 0)) for n in common}
        dx = sum(_centre(board[n])[0] - _centre(turned[n])[0] for n in common) / max(len(common), 1)
        dy = sum(_centre(board[n])[1] - _centre(turned[n])[1] for n in common) / max(len(common), 1)
        residual = sum(
            math.dist(_centre(board[n]), (_centre(turned[n])[0] + dx, _centre(turned[n])[1] + dy)) for n in common
        )
        if best is None or residual < best[0] - 1e-9:
            best = (residual, rotation)
    return best[1] if best else 0


def judge(board: PadMap, jlc: PadMap, shift_jlc: tuple[float, float] = (0.0, 0.0)) -> Placed:
    """Lay JLC's pads over ours with the origins together (plus an optional test shift) and judge each pad."""
    common = sorted((n for n in board if n in jlc), key=_natural)
    if not common:
        return Placed(False, 0, (0.0, 0.0), 0.0, [f"no pad numbers in common (board {sorted(board)}, JLC {sorted(jlc)})"])
    rotation = _best_rotation(board, jlc)
    placed = {
        n: shapely_translate(shapely_rotate(jlc[n], -rotation, origin=(0, 0)), *shift_jlc) for n in common
    }
    dx = sum(_centre(board[n])[0] - _centre(placed[n])[0] for n in common) / len(common)
    dy = sum(_centre(board[n])[1] - _centre(placed[n])[1] for n in common) / len(common)
    problems, worst = [], 1.0
    for n in common:
        b, j = board[n], placed[n]
        overlap = b.intersection(j).area / max(min(b.area, j.area), 1e-12)
        worst = min(worst, overlap)
        if overlap < MIN_PLACED_OVERLAP:
            problems.append(f"pad {n} {overlap:.0%} on its pad")
    return Placed(not problems, rotation, (dx, dy), worst, problems)


def best_shift(board: PadMap, jlc: PadMap, rotation: int) -> tuple[float, float]:
    """The shift (footprint frame) of JLC's pads that covers our copper best: coarse-to-fine search on copper IoU."""
    b = unary_union(list(board.values()))
    j = unary_union([shapely_rotate(g, -rotation, origin=(0, 0)) for g in jlc.values()])

    def iou(dx: float, dy: float) -> float:
        t = shapely_translate(j, dx, dy)
        return b.intersection(t).area / max(b.union(t).area, 1e-12)

    bx, by, bv = 0.0, 0.0, iou(0.0, 0.0)
    for step, span in ((0.1, 2.0), (0.02, 0.12), (0.005, 0.025)):
        cx, cy, n = bx, by, int(round(span / step))
        for i in range(-n, n + 1):
            for k in range(-n, n + 1):
                v = iou(cx + i * step, cy + k * step)
                if v > bv:
                    bv, bx, by = v, cx + i * step, cy + k * step
    return (round(bx, 3), round(by, 3))


def _unrotate(shift: tuple[float, float], rotation: int) -> tuple[float, float]:
    """A footprint-frame shift expressed in JLC's frame before `judge` rotates it by -rotation."""
    a = math.radians(rotation)
    x, y = shift
    return (x * math.cos(a) - y * math.sin(a), x * math.sin(a) + y * math.cos(a))


def corrected_cpl(fp: sexp.Node, shift: tuple[float, float]) -> tuple[float, float]:
    """CPL Mid X / Mid Y that moves JLC's origin by `shift` (footprint frame) - i.e. onto our pads."""
    at = sexp.child(fp, "at")
    fx, fy = sexp.as_float(at[1]), sexp.as_float(at[2])
    angle = sexp.as_float(at[3]) if len(at) > 3 else 0.0
    sx, sy = shift
    if (sexp.text_of(sexp.child(fp, "layer")) or "").startswith("B."):
        sy = -sy
    a = math.radians(angle)
    # local = rotate(board - f, +angle) (shapely rotates counter-clockwise in a y-down frame as drawn); undo it.
    bx = sx * math.cos(-a) - sy * math.sin(-a)
    by = sx * math.sin(-a) + sy * math.cos(-a)
    return (round(fx + bx, 3), round(-(fy + by), 3))


def _declared(cap, report: Report) -> dict[str, tuple[str, str]]:
    out = {}
    for entry in cap.declared_placement_offsets:
        ref, lcsc, reason = entry.ref.strip(), entry.lcsc.strip().upper(), entry.reason.strip()
        if not ref or not LCSC_NUMBER.match(lcsc) or _is_placeholder_reason(reason):
            report.fail("bad_placement_declaration", f"declared_placement_offsets entry needs ref, lcsc and a real reason: {entry!r}")
            continue
        out[ref] = (lcsc, reason)
    return out


def run(
    files: ProjectFiles,
    source: EasyEdaSource | None = None,
    bom: str | None = None,
    easyeda_cache: str | None = None,
    include_tht: bool = False,
) -> Report:
    report = Report(tool="pcb-gate placement", project=files.base_name)
    try:
        cap = capability_mod.load(files.capability_file)
    except capability_mod.CapabilityError as exc:
        report.fail("missing_capability_file", str(exc))
        return report
    saved_dir = Path(files.project_dir) / SAVED_EASYEDA_DIR
    source = source or EasyEdaSource(cache_dir=easyeda_cache, fallback_dir=saved_dir if saved_dir.is_dir() else None)
    declared = _declared(cap, report)
    declared_sources = {e.footprint.strip() for e in cap.declared_footprint_sources}

    root = sexp.parse_file(files.pcb_file)
    scope = {fp["ref"] for fp in pcb_footprints(root) if in_assembly_scope(fp, include_tht)}
    order = read_bom(bom) if bom else None
    if order is not None:
        report.check(f"part numbers from the order BOM {bom} ({len(order)} designators)")
        missing = sorted(scope - set(order), key=_natural)
        extra = sorted(set(order) - scope, key=_natural)
        if extra:
            report.fail("bom_unknown_designator", f"order BOM names designator(s) not assembled on this board: {', '.join(extra)}")
        if missing:
            report.check(f"not in the order BOM, so not assembled by JLC: {', '.join(missing)}")
            scope -= set(missing)

    used, victim, checked = set(), None, 0
    for fp in sexp.children(root, "footprint"):
        ref = footprint_reference(fp)
        if ref not in scope:
            continue
        lcsc = (order.get(ref, "") if order is not None else _property(fp, LCSC_FIELDS).upper())
        where = f"{ref} ({lcsc or 'no LCSC'})"
        if not lcsc:
            report.check(f"{where}: no LCSC number, not a JLC-placed part")
            continue
        if not LCSC_NUMBER.match(lcsc):
            report.fail("bad_lcsc_number", f"{where}: {lcsc!r} is not an LCSC number (C<digits>)")
            continue
        board = _local_pads(fp)
        if not board:
            report.check(f"{where}: no copper pads")
            continue
        try:
            jlc = easyeda_pads(source.component(lcsc))
        except FetchError as exc:
            report.skip(f"{where}: {exc}", blocking=True)
            continue
        if jlc is None:
            if str(fp[1]) in declared_sources:
                report.check(f"{where}: JLC publishes no footprint; footprint source declared - check this part in the JLC preview")
            else:
                report.fail(
                    VIOLATION_NO_JLC_FOOTPRINT,
                    f"{where}: JLC publishes no footprint for {lcsc}, so where JLC will place it cannot be checked",
                )
            continue
        checked += 1
        res = judge(board, jlc)
        shift = math.hypot(*res.shift)
        if res.ok:
            victim = victim or (board, jlc, ref)
            report.check(f"{where}: on its pads (worst pad {res.worst:.0%}, origin {shift:.2f} mm apart)")
            continue
        fix = best_shift(board, jlc, res.rotation)
        shift = math.hypot(*fix)
        fixed = judge(board, {n: shapely_translate(g, *_unrotate(fix, res.rotation)) for n, g in jlc.items()})
        new_x, new_y = corrected_cpl(fp, fix)
        detail = (
            f"JLC's origin for {lcsc} is {shift:.2f} mm from ours, so JLC places it off its pads "
            f"({'; '.join(res.problems)}). Corrected CPL: {ref} Mid X {new_x:.3f}, Mid Y {new_y:.3f}"
            + (f" (worst pad {fixed.worst:.0%} there)" if fixed.ok else " (no shift puts every pad on its pad: wrong footprint?)")
        )
        dec = declared.get(ref)
        if dec is not None and dec[0] == lcsc:
            used.add(ref)
            report.check(f"{where}: DECLARED placement offset ({detail}) - reason: {dec[1]!r}")
            print(f"[{report.tool}] DECLARED: {where}: {detail}")
            continue
        report.fail(VIOLATION_OFF_PADS, f"{where}: {detail}")

    for ref in sorted(set(declared) - used, key=_natural):
        report.fail("stale_placement_declaration", f"declared_placement_offsets names {ref}, which is not off its pads here")

    report.check(f"{checked} JLC-placed part(s) laid over their pads")
    _canary(victim, report)
    return report


def _canary(victim, report: Report) -> None:
    if victim is None:
        report.skip("canary not run: no part passed to shift", blocking=False)
        return
    board, jlc, ref = victim
    if judge(board, jlc, shift_jlc=(0.0, CANARY_SHIFT_MM)).ok and judge(board, jlc, shift_jlc=(CANARY_SHIFT_MM, 0.0)).ok:
        report.fail("canary_not_detected", f"canary: {ref} shifted {CANARY_SHIFT_MM} mm still passes - the check cannot fail")
    else:
        report.check(f"canary: {ref} shifted {CANARY_SHIFT_MM} mm is caught")
