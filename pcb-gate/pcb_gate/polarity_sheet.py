"""The polarity sheet PDF that ships with every release (SVW-0034 Amendment 4).

One page per board side that carries polarized parts, drawn from the
.kicad_pcb itself: board outline, every pad in grey, silkscreen in black, and
each polarized part's marked pad (pin 1, cathode or +) filled red with its
ref. Then a table: ref, value, footprint, side, class, the marked pad and the
net on every pin, and the marker the check found. Checking an assembler's
placement preview is then a matter of matching markers against one page.

Bottom-side pages are drawn as seen from the bottom (mirrored left-right), the
way the assembler's preview and a person holding the board show it.
"""
from __future__ import annotations

import math
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.backends.backend_pdf import PdfPages  # noqa: E402
from matplotlib.patches import PathPatch  # noqa: E402
from matplotlib.path import Path as MplPath  # noqa: E402
from shapely.geometry import LineString  # noqa: E402
from shapely.ops import unary_union  # noqa: E402

from . import sexp  # noqa: E402
from .layers import pad_land_geometry  # noqa: E402
from .polarity import Part, collect, item_geometry, _identity, _layer  # noqa: E402

_PAGE = (11.69, 8.27)  # A4 landscape, inches
_ROWS_PER_PAGE = 24


def _outline(root: sexp.Node) -> list:
    shapes = []
    for node in root:
        if isinstance(node, list) and (sexp.tag(node) or "").startswith("gr_") and _layer(node) == "Edge.Cuts":
            parsed = item_geometry(node, _identity)
            if parsed is not None:
                shapes.append(parsed[1])
    return shapes


def _draw(ax, geom, **style) -> None:
    if geom is None or geom.is_empty:
        return
    if hasattr(geom, "geoms"):
        for g in geom.geoms:
            _draw(ax, g, **style)
        return
    if geom.geom_type == "Polygon":
        # A stroked circle or rect is a ring: draw it with its hole, never as a filled disc.
        rings = [geom.exterior, *geom.interiors]
        verts, codes = [], []
        for ring in rings:
            coords = list(ring.coords)
            verts += coords
            codes += [MplPath.MOVETO] + [MplPath.LINETO] * (len(coords) - 2) + [MplPath.CLOSEPOLY]
        ax.add_patch(PathPatch(MplPath(verts, codes), facecolor=style.get("color", "black"), edgecolor="none"))
    elif isinstance(geom, LineString) or geom.geom_type in ("LineString", "LinearRing"):
        xs, ys = geom.xy
        ax.plot(xs, ys, color=style.get("edgecolor", style.get("color", "black")), linewidth=0.6)


def _all_pads(root: sexp.Node, side: str) -> list:
    """Every land on this side's outer copper, any part, so the page shows the whole board, not just the marked parts."""
    copper = f"{side}.Cu"
    lands = []
    for footprint in sexp.children(root, "footprint"):
        for pad in sexp.children(footprint, "pad"):
            layers = sexp.child(pad, "layers")
            names = [str(x) for x in layers[1:]] if layers is not None else []
            if copper in names or "*.Cu" in names or "F&B.Cu" in names:
                geom = pad_land_geometry(footprint, pad)
                if geom is not None:
                    lands.append(geom)
    return lands


def _side_page(pdf, title: str, side: str, root, parts: list[Part], silk, outline) -> None:
    fig, ax = plt.subplots(figsize=_PAGE)
    for shape in outline:
        _draw(ax, shape.boundary if shape.geom_type == "Polygon" else shape, edgecolor="#555555")
    for geom in _all_pads(root, side):
        _draw(ax, geom, color="#c8c8c8", linewidth=0)
    for item in silk[side]:
        if item.kind == "text":
            x, y = item.geom.centroid.coords[0]
            ax.text(x, y, item.text, fontsize=8, ha="center", va="center", color="#000000", weight="bold")
        else:
            _draw(ax, item.geom, color="#000000", edgecolor="#000000", linewidth=0)
    for part in (p for p in parts if p.side == side):
        pad = part.marked_pad
        if pad and pad in part.pads:
            _draw(ax, part.pads[pad], color="#e00000", linewidth=0)
            cx, cy = part.pads[pad].centroid.coords[0]
            colour = "#e00000" if part.ok else "#ff00ff"
            ax.annotate(part.ref, (cx, cy), xytext=(4, 4), textcoords="offset points", fontsize=7,
                        color=colour, weight="bold")
        if part.plus_pad and part.plus_pad != pad and part.plus_pad in part.pads:
            _draw(ax, part.pads[part.plus_pad], color="#0060ff", linewidth=0)
    ax.set_aspect("equal")
    if outline:
        x0, y0, x1, y1 = unary_union(outline).bounds
        ax.set_xlim(x0 - 2, x1 + 2)
        ax.set_ylim(y0 - 2, y1 + 2)
    ax.invert_yaxis()  # KiCad is y-down
    if side == "B":
        ax.invert_xaxis()
    ax.set_title(title, fontsize=11)
    ax.set_xlabel("red = marked pad (pin 1 / cathode / +), blue = + pin of a power connector; mm", fontsize=8)
    ax.tick_params(labelsize=6)
    pdf.savefig(fig)
    plt.close(fig)


def _table_pages(pdf, title: str, parts: list[Part]) -> None:
    rows = []
    for part in sorted(parts, key=lambda p: (p.side, p.ref)):
        nets = ", ".join(f"{k}={v or '-'}" for k, v in sorted(part.nets.items(), key=lambda kv: kv[0]))
        if part.exempt_reason is not None:
            marker = f"EXEMPT: {part.exempt_reason}"
        elif part.missing:
            marker = "MISSING: " + "; ".join(part.missing)
        else:
            marker = "; ".join(part.found)
        rows.append([
            part.ref, part.value[:16], part.footprint[:26], "top" if part.side == "F" else "bottom",
            part.klass, part.marked_pad or "-", nets[:64], marker[:52],
        ])
    header = ["Ref", "Value", "Footprint", "Side", "Class", "Marked pad", "Pin = net", "Marker"]
    pages = max(1, math.ceil(len(rows) / _ROWS_PER_PAGE))
    for page in range(pages):
        chunk = rows[page * _ROWS_PER_PAGE:(page + 1) * _ROWS_PER_PAGE] or [["-"] * len(header)]
        fig, ax = plt.subplots(figsize=_PAGE)
        ax.axis("off")
        table = ax.table(cellText=chunk, colLabels=header, loc="upper center", cellLoc="left",
                         colWidths=[0.04, 0.09, 0.15, 0.05, 0.06, 0.05, 0.32, 0.26])
        table.auto_set_font_size(False)
        table.set_fontsize(6.5)
        table.scale(1, 1.6)
        ax.set_title(f"{title} - polarized parts ({page + 1}/{pages})", fontsize=11)
        pdf.savefig(fig)
        plt.close(fig)


def write_sheet(path: Path, board: str, root: sexp.Node, parts: list[Part]) -> None:
    _, silk, _ = collect(root)
    outline = _outline(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with PdfPages(path) as pdf:
        for side, name in (("F", "top"), ("B", "bottom, seen from below")):
            if any(p.side == side for p in parts):
                _side_page(pdf, f"{board} polarity - {name}", side, root, parts, silk, outline)
        _table_pages(pdf, board, parts)
