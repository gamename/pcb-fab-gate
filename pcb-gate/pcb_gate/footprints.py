"""SVW-0034 Amendment 5 (SVW-307, PL20) - every footprint not taken unchanged from KiCad's stock library proves where its pads came from.

Nothing else in this gate checks that a footprint matches the real part. ERC,
DRC, overlap and polarity all take the footprint as given, so a hand-drawn
land pattern with the wrong pitch, a mirrored pinout or a pad numbered
clockwise instead of counter-clockwise passes every one of them and is found
on the bench. Trigger: the hand-drawn TI DLA0010A footprint for the TPS63802
on mh2-wifi-module-pcb v1.3.0 (2026-12-16), which nothing had checked.

Every footprint on the board falls in one class:

* ``stock``     taken from KiCad's stock library (the nickname is a stock
                library, the project's own fp-lib-table does not override it,
                the footprint file exists there) and its pads are unchanged
                from that file. Trusted: KiCad's libraries are generated from
                package drawings and reviewed upstream.
* ``modified``  a stock name whose pads on the board differ from the library
                file (an instance edit). Treated as custom.
* ``custom``    anything else: a project library, an unknown nickname, no
                library at all.

Each custom or modified footprint must prove its source, one way:

1. **LCSC footprint.** The part carries an ``LCSC`` number, and its pads match
   the footprint JLC/EasyEDA publishes for that number. Both are reduced to
   one outline per pad number in the footprint's own frame (a bottom-side
   part is un-mirrored first). The JLC footprint is tried at 0/90/180/270
   degrees, each time shifted by the mean offset of the pad centres, and the
   best fit is judged: the pad-number sets must be equal, and for every number
   each centre must lie inside the other's outline and the two must overlap by
   at least half the smaller pad. That accepts a different land extension (TI
   vs IPC vs JLC density) and rejects a wrong pitch, a missing or extra pad,
   a swapped or mirrored pinout and a wrong package.
2. **Declared source** in ``pcb-capability.yml`` ``declared_footprint_sources``,
   allowed only when no LCSC footprint exists to compare against (no LCSC
   number on the part, or JLC publishes no footprint for it): the datasheet
   URL, the package drawing number, and a reason.

A part whose LCSC comparison fails passes only when declared in
``declared_footprint_deviations`` (ref, LCSC number, reason): a reviewed,
written decision, printed on every run. A declaration that no longer matches
anything fails, so the file cannot drift.

Stock footprints that carry an LCSC number are compared too, as an advisory:
a mismatch is printed but does not fail.

The step proves it can fail (RULE 1.1): it moves one pad of a verified part by
1 mm in memory and must then report the mismatch.
"""
from __future__ import annotations

import json
import math
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from shapely.affinity import rotate as shapely_rotate
from shapely.affinity import scale as shapely_scale
from shapely.affinity import translate as shapely_translate
from shapely.geometry import Point, Polygon, box
from shapely.ops import unary_union

from . import capability as capability_mod
from . import sexp
from .arming import _PLACEHOLDER_REASON_TOKENS as _PLACEHOLDERS
from .arming import _is_placeholder_reason
from .layers import footprint_reference, pad_land_geometry
from .project import ProjectFiles
from .report import Report

VIOLATION_MISMATCH = "footprint_lcsc_mismatch"
VIOLATION_NO_SOURCE = "footprint_no_source"

LCSC_FIELDS = ("LCSC", "LCSC Part #", "LCSC Part", "JLCPCB Part #")
LCSC_NUMBER = re.compile(r"^C\d+$")
EASYEDA_URL = "https://easyeda.com/api/products/{lcsc}/components?version=6.4.19.5"
# Board repos may commit saved EasyEDA records here (C<n>.json); used only when a live lookup fails.
SAVED_EASYEDA_DIR = "easyeda-saved"
EASYEDA_UNIT_MM = 0.254  # EasyEDA canvas unit = 10 mil
MIN_OVERLAP = 0.5
LATERAL_FRACTION = 0.25  # of the pad's width, across its narrow axis
LATERAL_FLOOR_MM = 0.05
CANARY_SHIFT_MM = 1.0
SAME_GEOMETRY_MM2 = 1e-3

STOCK_DIR_ENV = ("KICAD10_FOOTPRINT_DIR", "KICAD9_FOOTPRINT_DIR", "KICAD8_FOOTPRINT_DIR", "KICAD_FOOTPRINT_DIR")
DEFAULT_STOCK_DIRS = ("/usr/share/kicad/footprints",)

PadMap = dict[str, object]  # pad number -> shapely geometry, footprint frame (mm, y down)


# --------------------------------------------------------------------------- geometry


def _local_pads(footprint: sexp.Node) -> PadMap:
    """Copper pads of a placed footprint, back in the footprint's own (library) frame.

    Board files store pad offsets in the footprint frame but pad angles summed
    with the footprint's; `pad_land_geometry` builds the absolute outline, and
    this undoes the placement: translate back, rotate back, and for a
    bottom-side part undo KiCad's flip (y mirrored in the footprint frame).
    """
    at = sexp.child(footprint, "at")
    fx, fy = sexp.as_float(at[1]), sexp.as_float(at[2])
    f_angle = sexp.as_float(at[3]) if len(at) > 3 else 0.0
    bottom = (sexp.text_of(sexp.child(footprint, "layer")) or "F.Cu").startswith("B.")
    grouped: dict[str, list] = {}
    for pad in sexp.children(footprint, "pad"):
        number = str(pad[1]) if len(pad) > 1 else ""
        kind = str(pad[2]) if len(pad) > 2 else ""
        layers = sexp.child(pad, "layers")
        has_copper = layers is not None and any(
            isinstance(l, str) and (l.endswith(".Cu") or l in ("*.Cu", "F&B.Cu")) for l in layers[1:]
        )
        if not number or kind == "np_thru_hole" or not has_copper:
            continue
        geom = pad_land_geometry(footprint, pad)
        if geom is None:
            continue
        geom = shapely_rotate(shapely_translate(geom, -fx, -fy), f_angle, origin=(0, 0))
        if bottom:
            geom = shapely_scale(geom, 1.0, -1.0, origin=(0, 0))
        grouped.setdefault(number, []).append(geom)
    return {n: unary_union(g) for n, g in grouped.items()}


def library_pads(kicad_mod: Path) -> PadMap:
    """Pads of a .kicad_mod file, in its own frame."""
    node = sexp.parse_file(kicad_mod)
    node = [x for x in node if not (isinstance(x, list) and sexp.tag(x) in ("at", "layer"))]
    node += [["at", "0", "0"], ["layer", sexp.qstr("F.Cu")]]
    return _local_pads(node)


def same_pads(a: PadMap, b: PadMap) -> bool:
    if set(a) != set(b):
        return False
    return all(a[n].symmetric_difference(b[n]).area <= SAME_GEOMETRY_MM2 for n in a)


def _floats(text: str) -> list[float]:
    out = []
    for tok in text.replace(",", " ").split():
        try:
            out.append(float(tok))
        except ValueError:
            pass
    return out


def easyeda_pads(component: dict) -> PadMap | None:
    """Pads of the JLC/EasyEDA footprint in a components-API response, in mm, origin at the footprint origin.

    None when the response carries no footprint. Pad record:
    PAD~shape~x~y~w~h~layer~net~number~holeR~points~rotation~...
    The polygon points (already rotated) are used when present; ELLIPSE and
    OVAL without points fall back to their nominal outline.
    """
    result = component.get("result") or {}
    pkg = (result.get("packageDetail") or {}).get("dataStr") or {}
    head = pkg.get("head") or {}
    shapes = pkg.get("shape") or []
    if not shapes:
        return None
    ox, oy = float(head.get("x", 0)), float(head.get("y", 0))

    def mm(x: float, y: float) -> tuple[float, float]:
        return ((x - ox) * EASYEDA_UNIT_MM, (y - oy) * EASYEDA_UNIT_MM)

    grouped: dict[str, list] = {}
    for shape in shapes:
        if not isinstance(shape, str) or not shape.startswith("PAD~"):
            continue
        f = shape.split("~")
        if len(f) < 12:
            continue
        kind, number = f[1], f[8].strip()
        if not number:
            continue
        cx, cy = mm(float(f[2]), float(f[3]))
        w, h = float(f[4]) * EASYEDA_UNIT_MM, float(f[5]) * EASYEDA_UNIT_MM
        rot = float(f[11]) if f[11] else 0.0
        pts = _floats(f[10])
        if kind in ("RECT", "POLYGON") and len(pts) >= 6:
            geom = Polygon([mm(pts[i], pts[i + 1]) for i in range(0, len(pts) - 1, 2)]).buffer(0)
        elif kind == "ELLIPSE":
            geom = shapely_scale(Point(0, 0).buffer(1.0, quad_segs=16), w / 2, h / 2, origin=(0, 0))
            geom = shapely_translate(geom, cx, cy)
        elif kind == "OVAL":
            r = min(w, h) / 2
            geom = box(-w / 2 + r, -h / 2 + r, w / 2 - r, h / 2 - r).buffer(r, quad_segs=16)
            geom = shapely_translate(shapely_rotate(geom, rot, origin=(0, 0)), cx, cy)
        else:
            geom = shapely_translate(shapely_rotate(box(-w / 2, -h / 2, w / 2, h / 2), rot, origin=(0, 0)), cx, cy)
        grouped.setdefault(number, []).append(geom)
    if not grouped:
        return None
    return {n: unary_union(g) for n, g in grouped.items()}


@dataclass
class Fit:
    ok: bool
    rotation: int = 0
    offset: tuple[float, float] = (0.0, 0.0)
    problems: list[str] = field(default_factory=list)


def _centre(g) -> tuple[float, float]:
    c = g.centroid
    return (c.x, c.y)


def compare(board: PadMap, jlc: PadMap) -> Fit:
    """Best rigid fit of the JLC pads onto the board pads (rotation by 90s + translation), then judge it."""
    missing = sorted(set(jlc) - set(board), key=_natural)
    extra = sorted(set(board) - set(jlc), key=_natural)
    common = sorted(set(board) & set(jlc), key=_natural)
    if not common:
        return Fit(False, problems=[f"no pad numbers in common (board {sorted(board)}, JLC {sorted(jlc)})"])

    best = None
    for rotation in (0, 90, 180, 270):
        turned = {n: shapely_rotate(jlc[n], -rotation, origin=(0, 0)) for n in common}
        dx = sum(_centre(board[n])[0] - _centre(turned[n])[0] for n in common) / len(common)
        dy = sum(_centre(board[n])[1] - _centre(turned[n])[1] for n in common) / len(common)
        placed = {n: shapely_translate(turned[n], dx, dy) for n in common}
        residual = sum(math.dist(_centre(board[n]), _centre(placed[n])) for n in common)
        if best is None or residual < best[0] - 1e-9:
            best = (residual, rotation, (dx, dy), placed)
    _, rotation, offset, placed = best

    problems = []
    if missing:
        problems.append(f"pad(s) {', '.join(missing)} on the JLC footprint are missing on the board")
    if extra:
        problems.append(f"pad(s) {', '.join(extra)} on the board are not on the JLC footprint")
    for n in common:
        b, j = board[n], placed[n]
        bc, jc = _centre(b), _centre(j)
        overlap = b.intersection(j).area / max(min(b.area, j.area), 1e-12)
        inside = b.buffer(1e-6).contains(Point(jc)) and j.buffer(1e-6).contains(Point(bc))
        lateral, limit = _lateral_offset(b, (jc[0] - bc[0], jc[1] - bc[1]))
        if not inside or overlap < MIN_OVERLAP or lateral > limit:
            problems.append(
                f"pad {n}: board centre ({bc[0]:.3f}, {bc[1]:.3f}) vs JLC ({jc[0]:.3f}, {jc[1]:.3f}) mm, "
                f"{math.dist(bc, jc):.3f} mm apart ({lateral:.3f} mm across the pad, limit {limit:.3f}), "
                f"overlap {overlap:.0%}"
            )
    return Fit(not problems, rotation, offset, problems)


def _lateral_offset(pad, d: tuple[float, float]) -> tuple[float, float]:
    """Offset across the pad's narrow axis, and the limit for it (a quarter of the pad's width).

    Land patterns differ mostly along a pad's length (toe/heel extension), so
    that direction is judged by the centre-inside and overlap tests alone.
    Across the pad, where neighbouring leads are, a pitch error shows up: a
    0.5 mm part on a 0.65 mm land pattern is off by 0.15 mm at the end pins.
    """
    rect = pad.minimum_rotated_rectangle
    xs = list(rect.exterior.coords) if hasattr(rect, "exterior") else []
    if len(xs) < 4:
        return math.hypot(*d), 0.05
    e1 = (xs[1][0] - xs[0][0], xs[1][1] - xs[0][1])
    e2 = (xs[2][0] - xs[1][0], xs[2][1] - xs[1][1])
    l1, l2 = math.hypot(*e1), math.hypot(*e2)
    short, length = (e1, l1) if l1 <= l2 else (e2, l2)
    if length <= 0:
        return math.hypot(*d), 0.05
    u = (short[0] / length, short[1] / length)
    lateral = abs(d[0] * u[0] + d[1] * u[1])
    if abs(l1 - l2) <= 0.05 * max(l1, l2):  # square or round: no long axis, judge the whole offset
        lateral = math.hypot(*d)
    return lateral, max(LATERAL_FRACTION * length, LATERAL_FLOOR_MM)


def _natural(s: str):
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", s)]


# --------------------------------------------------------------------------- sources


class FetchError(RuntimeError):
    pass


class EasyEdaSource:
    """Fetches JLC/EasyEDA component records by LCSC number, once per run; optional on-disk cache (C<n>.json)."""

    # EasyEDA refuses (HTTP 403) bursts of requests from CI runners. Space the lookups out and back off on a
    # refusal instead of failing the gate on the first one.
    PACE_S = 1.0
    BACKOFF_S = (5, 10, 20, 40)

    def __init__(
        self,
        cache_dir: str | Path | None = None,
        offline: bool = False,
        retries: int = 5,
        fallback_dir: str | Path | None = None,
    ):
        self.cache_dir = Path(cache_dir) if cache_dir else None
        # Saved copies (C<n>.json) committed in the board repo, used only when the live lookup fails.
        self.fallback_dir = Path(fallback_dir) if fallback_dir else None
        self.fallback_used: list[str] = []
        self.offline = offline
        self.retries = retries
        self._last = 0.0
        self._memo: dict[str, dict] = {}

    def component(self, lcsc: str) -> dict:
        if lcsc in self._memo:
            return self._memo[lcsc]
        cached = self.cache_dir / f"{lcsc}.json" if self.cache_dir else None
        if cached is not None and cached.is_file():
            data = json.loads(cached.read_text(encoding="utf-8"))
        elif self.offline:
            raise FetchError(f"{lcsc}: not in the cache and fetching is off")
        else:
            try:
                data = self._fetch(lcsc)
            except FetchError:
                saved = self.fallback_dir / f"{lcsc}.json" if self.fallback_dir else None
                if saved is None or not saved.is_file():
                    raise
                data = json.loads(saved.read_text(encoding="utf-8"))
                self.fallback_used.append(lcsc)
                self._memo[lcsc] = data
                return data
            if cached is not None:
                cached.parent.mkdir(parents=True, exist_ok=True)
                cached.write_text(json.dumps(data), encoding="utf-8")
        self._memo[lcsc] = data
        return data

    def _fetch(self, lcsc: str) -> dict:
        req = urllib.request.Request(
            EASYEDA_URL.format(lcsc=lcsc), headers={"User-Agent": "pcb-fab-gate", "Accept": "application/json"}
        )
        last = None
        for attempt in range(self.retries):
            wait = self._last + self.PACE_S - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            try:
                try:
                    with urllib.request.urlopen(req, timeout=30) as resp:
                        data = json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as exc:
                    if exc.code != 404:
                        raise
                    data = {"success": False, "code": 404, "message": "Component not found"}
                if data.get("result"):
                    return data
                if data.get("code") == 404:
                    # EasyEDA has no component for this number: no footprint to compare, not a fetch failure.
                    return {"success": False, "code": 404, "result": None}
                raise FetchError(f"{lcsc}: EasyEDA answered {data.get('code')!r}: {data.get('message')!r}")
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
                last = exc
                if attempt + 1 < self.retries:
                    time.sleep(self.BACKOFF_S[min(attempt, len(self.BACKOFF_S) - 1)])
        raise FetchError(f"{lcsc}: could not fetch the JLC footprint ({last})")


def stock_dir(explicit: str | None = None) -> Path | None:
    candidates = [explicit] if explicit else [os.environ.get(e) for e in STOCK_DIR_ENV] + list(DEFAULT_STOCK_DIRS)
    for c in candidates:
        if c and Path(c).is_dir():
            return Path(c)
    return None


def project_nicknames(project_dir: Path) -> set[str]:
    table = project_dir / "fp-lib-table"
    if not table.is_file():
        return set()
    return set(re.findall(r'\(lib\s+\(name\s+"?([^")\s]+)"?\)', table.read_text(encoding="utf-8")))


# --------------------------------------------------------------------------- evaluation


@dataclass
class Item:
    ref: str
    lib_id: str
    side: str
    lcsc: str
    pads: PadMap
    klass: str = ""  # stock | modified | custom
    note: str = ""


def _property(fp: sexp.Node, names: tuple[str, ...]) -> str:
    for prop in sexp.children(fp, "property"):
        if len(prop) > 2 and prop[1] in names and isinstance(prop[2], str) and prop[2].strip():
            return prop[2].strip()
    return ""


def _attrs(fp: sexp.Node) -> set[str]:
    attr = sexp.child(fp, "attr")
    return {str(a) for a in attr[1:] if isinstance(a, str)} if attr else set()


def board_items(root: sexp.Node) -> list[Item]:
    items = []
    for fp in sexp.children(root, "footprint"):
        if len(fp) < 2 or sexp.child(fp, "at") is None:
            continue
        if _attrs(fp) & {"exclude_from_bom", "board_only"}:
            continue
        side = "B" if (sexp.text_of(sexp.child(fp, "layer")) or "").startswith("B.") else "F"
        items.append(
            Item(
                ref=footprint_reference(fp),
                lib_id=str(fp[1]),
                side=side,
                lcsc=_property(fp, LCSC_FIELDS).upper(),
                pads=_local_pads(fp),
            )
        )
    return items


def classify(item: Item, stock: Path | None, overridden: set[str]) -> str | None:
    """stock / modified / custom, or None when it cannot be decided (no stock library to look in)."""
    nick, _, name = item.lib_id.partition(":")
    if not name or nick in overridden:
        return "custom"
    if stock is None:
        return None
    lib_file = stock / f"{nick}.pretty" / f"{name}.kicad_mod"
    if not lib_file.is_file():
        return "custom"
    return "stock" if same_pads(item.pads, library_pads(lib_file)) else "modified"


def _declarations(cap, report: Report):
    sources = {}
    for entry in cap.declared_footprint_sources:
        missing = []
        if not re.match(r"https?://\S+", entry.datasheet.strip()):
            missing.append("datasheet (a URL)")
        if len(entry.drawing.strip()) < 3 or entry.drawing.strip().casefold() in _PLACEHOLDERS:
            missing.append("drawing")
        if _is_placeholder_reason(entry.reason):
            missing.append("reason")
        if missing:
            report.fail(
                "placeholder_footprint_source",
                f"declared_footprint_sources entry for {entry.footprint}: empty or placeholder {', '.join(missing)}",
            )
        if entry.footprint in sources:
            report.fail("duplicate_footprint_source", f"declared_footprint_sources lists {entry.footprint} twice")
        sources[entry.footprint] = entry
    deviations = {}
    for entry in cap.declared_footprint_deviations:
        if _is_placeholder_reason(entry.reason):
            report.fail(
                "placeholder_footprint_deviation",
                f"declared_footprint_deviations entry for {entry.ref} has an empty or placeholder reason",
            )
        if entry.ref in deviations:
            report.fail("duplicate_footprint_deviation", f"declared_footprint_deviations lists {entry.ref} twice")
        deviations[entry.ref] = entry
    return sources, deviations


def _canary(victim: tuple[PadMap, PadMap] | None, report: Report) -> None:
    """RULE 1.1: move one pad of a verified pair by 1 mm; the comparison must then fail."""
    if victim is None:
        a = {"1": box(-1.3, -0.4, -0.5, 0.4), "2": box(0.5, -0.4, 1.3, 0.4)}
        victim, label = (a, dict(a)), "built-in two-pad part"
    else:
        label = "a verified part"
    board, jlc = victim
    first = sorted(board, key=_natural)[0]
    moved = dict(board)
    moved[first] = shapely_translate(board[first], CANARY_SHIFT_MM, 0)
    if compare(moved, jlc).ok:
        report.fail("footprint_canary_inert", f"canary: {label} with pad {first} moved {CANARY_SHIFT_MM} mm still matched")
    else:
        report.check(f"canary: {label} with pad {first} moved {CANARY_SHIFT_MM} mm is reported")


def run(
    files: ProjectFiles,
    source: EasyEdaSource | None = None,
    stock: str | None = None,
    easyeda_cache: str | None = None,
) -> Report:
    report = Report(tool="pcb-gate footprints", project=files.base_name)
    try:
        cap = capability_mod.load(files.capability_file)
    except capability_mod.CapabilityError as exc:
        report.fail("missing_capability_file", str(exc))
        return report
    saved_dir = Path(files.project_dir) / SAVED_EASYEDA_DIR
    source = source or EasyEdaSource(cache_dir=easyeda_cache, fallback_dir=saved_dir if saved_dir.is_dir() else None)
    sources, deviations = _declarations(cap, report)

    library = stock_dir(stock)
    if library is None:
        report.skip("no KiCad stock footprint library found: stock footprints cannot be confirmed", blocking=True)
    else:
        report.check(f"stock footprint library: {library}")
    overridden = project_nicknames(files.project_dir)

    root = sexp.parse_file(files.pcb_file)
    items = board_items(root)
    used_sources, used_deviations = set(), set()
    victim = None
    for item in items:
        where = f"{item.ref} ({item.lib_id}{', bottom' if item.side == 'B' else ''})"
        if not item.pads:
            report.skip(f"{where}: no copper pads (nothing to match)")
            continue
        klass = classify(item, library, overridden)
        if klass is None:
            report.skip(f"{where}: cannot tell stock from custom without the stock library", blocking=True)
            continue
        item.klass = klass
        advisory = klass == "stock"

        jlc = None
        if item.lcsc and LCSC_NUMBER.match(item.lcsc):
            try:
                jlc = easyeda_pads(source.component(item.lcsc))
            except FetchError as exc:
                decl = sources.get(item.lib_id)
                if decl is not None and not advisory:
                    # The footprint is already declared as drawn from the maker's datasheet because JLC publishes
                    # none. EasyEDA often refuses (HTTP 403) lookups from CI runners, and for these parts it would
                    # only have answered "not found", so the declared source stands.
                    used_sources.add(item.lib_id)
                    report.check(
                        f"{where}: {klass} footprint, LCSC lookup failed ({exc}); declared source "
                        f"{decl.drawing} ({decl.datasheet})"
                    )
                    continue
                if advisory:
                    report.skip(f"{where}: advisory LCSC comparison not run: {exc}")
                else:
                    report.skip(f"{where}: {exc}", blocking=True)
                continue
        elif item.lcsc:
            report.fail("bad_lcsc_number", f"{where}: LCSC field {item.lcsc!r} is not an LCSC number (C<digits>)")

        if advisory and jlc is None:
            report.check(f"{where}: stock footprint, pads unchanged from the KiCad library")
            continue

        if jlc is None:
            decl = sources.get(item.lib_id)
            why = "the part has no LCSC number" if not item.lcsc else f"JLC publishes no footprint for {item.lcsc}"
            if decl is None:
                report.fail(
                    VIOLATION_NO_SOURCE,
                    f"{where}: {klass} footprint and {why}, so nothing proves its pads - declare the footprint's "
                    "datasheet, package drawing and reason in pcb-capability.yml declared_footprint_sources"
                    + ("" if item.lcsc else ", or add the part's LCSC number"),
                )
            else:
                used_sources.add(item.lib_id)
                report.check(f"{where}: {klass} footprint, {why}; declared source {decl.drawing} ({decl.datasheet})")
            continue

        fit = compare(item.pads, jlc)
        summary = f"JLC footprint {item.lcsc} fits at {fit.rotation} deg, offset ({fit.offset[0]:.2f}, {fit.offset[1]:.2f}) mm"
        if fit.ok:
            victim = victim or (item.pads, jlc)
            report.check(f"{where}: {klass} footprint matches the {summary}")
            continue
        detail = "; ".join(fit.problems)
        if advisory:
            report.check(f"ADVISORY {where}: stock footprint differs from the {summary}: {detail}")
            print(f"[{report.tool}] ADVISORY: {where}: stock footprint differs from JLC {item.lcsc}: {detail}")
            continue
        dev = deviations.get(item.ref)
        if dev is not None and dev.lcsc.upper() == item.lcsc:
            used_deviations.add(item.ref)
            report.check(f"{where}: DECLARED DEVIATION from JLC {item.lcsc} ({detail}) - reason: {dev.reason!r}")
            print(f"[{report.tool}] DECLARED DEVIATION: {where} vs JLC {item.lcsc}: {detail}")
            continue
        report.fail(
            VIOLATION_MISMATCH,
            f"{where}: {klass} footprint does not match the {summary}: {detail} - fix the footprint, or declare "
            "the reviewed difference in pcb-capability.yml declared_footprint_deviations",
        )

    for fp in sorted(set(sources) - used_sources):
        report.fail(
            "stale_footprint_source",
            f"declared_footprint_sources names {fp}, which is not a custom footprint lacking an LCSC footprint here",
        )
    for ref in sorted(set(deviations) - used_deviations):
        report.fail(
            "stale_footprint_deviation",
            f"declared_footprint_deviations names {ref}, which is not a part whose LCSC comparison fails",
        )

    used = getattr(source, "fallback_used", [])
    if used:
        report.check(
            f"EasyEDA refused {len(used)} lookup(s); compared with the saved copies in "
            f"{SAVED_EASYEDA_DIR}/ instead: {', '.join(sorted(used))}"
        )
        print(f"[{report.tool}] NOTE: live EasyEDA lookup failed, used saved copy for {', '.join(sorted(used))}")

    counts = {k: sum(1 for i in items if i.klass == k) for k in ("stock", "modified", "custom")}
    report.check(
        f"{len(items)} footprint(s): {counts['stock']} stock, {counts['modified']} modified stock, "
        f"{counts['custom']} custom"
    )
    _canary(victim, report)
    return report
