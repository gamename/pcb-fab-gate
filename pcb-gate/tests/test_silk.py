from pcb_gate import sexp, silk
from tests.conftest import footprint, pad, via


def line(start, end, width, layer="F.SilkS"):
    return [
        "gr_line",
        ["start", str(start[0]), str(start[1])],
        ["end", str(end[0]), str(end[1])],
        ["stroke", ["width", str(width)], ["type", "solid"]],
        ["layer", sexp.qstr(layer)],
    ]


def text(value, at, height=1.0, thickness=0.15, layer="F.SilkS", angle=None, justify=None, hide=False):
    at_node = ["at", str(at[0]), str(at[1])] + ([str(angle)] if angle is not None else [])
    effects = ["effects", ["font", ["size", str(height), str(height)], ["thickness", str(thickness)]]]
    if justify:
        effects.append(["justify", *justify])
    node = ["gr_text", sexp.qstr(value), at_node, ["layer", sexp.qstr(layer)]]
    if hide:
        node.append(["hide", "yes"])
    return node + [effects]


def _codes(report):
    return sorted(v.code for v in report.violations)


def _warn_codes(report):
    return sorted(w.code for w in report.warnings)


def test_clean_board_passes_and_canary_runs(project_factory):
    report = silk.run(project_factory(items=[line((0, 0), (5, 0), 0.153), via((0, 5), 0.6, 0.3, "/A", "v1")]))
    assert report.ok, report.violations
    assert any("canary" in c for c in report.checked)


def test_thin_silk_line_warns_not_fails(project_factory):
    report = silk.run(project_factory(items=[line((0, 0), (5, 0), 0.12)]))
    assert report.ok
    assert _warn_codes(report) == [silk.WIDTH_CODE]
    assert "0.12 mm" in report.warnings[0].message


def test_small_and_thin_text_warn(project_factory):
    report = silk.run(project_factory(items=[text("R1", (0, 0), height=0.8, thickness=0.1)]))
    assert report.ok
    assert _warn_codes(report) == sorted([silk.TEXT_HEIGHT_CODE, silk.WIDTH_CODE])


def test_hidden_text_is_not_checked(project_factory):
    report = silk.run(project_factory(items=[text("R1", (0, 0), height=0.5, hide=True)]))
    assert not report.warnings


def test_silk_over_via_ring_fails(project_factory):
    # Line 0.2 mm above the via centre: clear of the 0.3 drill, on the 0.6 ring.
    report = silk.run(project_factory(items=[line((-2, 0.2), (2, 0.2), 0.153), via((0, 0), 0.6, 0.3, "/A", "v1")]))
    assert _codes(report) == [silk.HOLE_CODE]
    assert "via at (0, 0)" in report.violations[0].message


def test_silk_clear_of_via_passes_without_clearance_field(project_factory):
    report = silk.run(project_factory(items=[line((-2, 0.5), (2, 0.5), 0.153), via((0, 0), 0.6, 0.3, "/A", "v1")]))
    assert report.ok, report.violations


def test_declared_silk_to_hole_clearance_is_enforced(project_factory):
    # Line edge at 0.5 - 0.0765 = 0.4235; ring edge at 0.3: gap ~0.12 < 0.2.
    report = silk.run(
        project_factory(
            items=[line((-2, 0.5), (2, 0.5), 0.153), via((0, 0), 0.6, 0.3, "/A", "v1")],
            capability_overrides={"extra_constraints": {"silk_to_hole_mm": 0.2}},
        )
    )
    assert _codes(report) == [silk.HOLE_CODE]
    assert "mm from via" in report.violations[0].message


def test_text_box_over_pad_hole_fails(project_factory):
    tht = pad("1", "thru_hole", "circle", (0, 0), (1.7, 1.7), "/A", "p1", layers=("*.Cu", "*.Mask"))
    tht.append(["drill", "1.0"])
    report = silk.run(project_factory(items=[footprint("J1", (10, 10), [tht]), text("VBAT", (10, 10.5))]))
    assert _codes(report) == [silk.HOLE_CODE]
    assert "J1.1 hole" in report.violations[0].message


def test_rotated_footprint_slot_is_placed_with_the_footprint(project_factory):
    # A 0.6 x 2.0 slot in a footprint rotated 90 deg runs along x, so silk at y=+0.6 misses it
    # but silk at x=+0.9 (inside the rotated slot's length) hits it.
    # Board files store a pad's angle as absolute (footprint + pad), so the pad carries 90 too.
    slot = pad("SH", "thru_hole", "oval", (0, 0), (1.0, 2.4), "/S", "p2", layers=("*.Cu", "*.Mask"), angle=90)
    slot.append(["drill", "oval", "0.6", "2.0"])
    fp = footprint("J2", (0, 0), [slot], angle=90)
    clear = silk.run(project_factory(name="A", items=[fp, line((-0.2, 0.6), (0.2, 0.6), 0.153)]))
    assert clear.ok, clear.violations
    hit = silk.run(project_factory(name="B", items=[fp, line((0.9, -0.2), (0.9, 0.2), 0.153)]))
    assert _codes(hit) == [silk.HOLE_CODE]


def test_text_box_respects_left_justify(project_factory):
    # Left-justified text grows to +x from its anchor; a via at -1.5 is clear of it.
    items = [text("ABCD", (0, 0), justify=["left"]), via((-1.5, 0), 0.6, 0.3, "/A", "v1")]
    assert silk.run(project_factory(items=items)).ok


def test_multiline_text_is_parsed_as_lines():
    node = sexp.parse('(gr_text "ONE\\nTWO" (at 0 0) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))')[0]
    shapes = silk.collect_silk(["kicad_pcb", node])
    assert shapes[0].text == "ONE\nTWO"
    minx, miny, maxx, maxy = shapes[0].geom.bounds
    assert maxx - minx < 3 * 0.8 + 0.2  # three characters wide, not seven
    assert maxy - miny > 2.0  # two lines tall


def test_filled_dot_with_thin_edge_does_not_warn(project_factory):
    dot = [
        "gr_circle",
        ["center", "0", "0"],
        ["end", "0.3", "0"],
        ["stroke", ["width", "0.1"], ["type", "default"]],
        ["fill", "yes"],
        ["layer", sexp.qstr("F.SilkS")],
    ]
    report = silk.run(project_factory(items=[dot]))
    assert not report.warnings
