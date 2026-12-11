from pcb_gate import polarity, sexp
from tests.conftest import pad

SILK_F = "F.SilkS"


def _fp(ref, lib, pads, items=(), at=(100, 100), angle=None, side="F"):
    at_node = ["at", str(at[0]), str(at[1])] + ([str(angle)] if angle is not None else [])
    return [
        "footprint", sexp.qstr(lib), ["layer", sexp.qstr(f"{side}.Cu")], at_node,
        ["property", sexp.qstr("Reference"), sexp.qstr(ref)],
        ["property", sexp.qstr("Value"), sexp.qstr("val")],
        *pads, *items,
    ]


def _pads(nets=("/A", "/B"), pitch=2.0, layer="F.Cu"):
    # Two pads on the x axis: pad 1 at x=-pitch/2, pad 2 at x=+pitch/2.
    return [
        pad(str(i + 1), "smd", "rect", (-pitch / 2 + i * pitch, 0), (1, 1), net, f"p{i}", layers=(layer,))
        for i, net in enumerate(nets)
    ]


def _ic_pads():
    # SOT-23-like: pins 1, 2 on the left, 3 on the right.
    return [
        pad("1", "smd", "rect", (-1, 0.95), (0.6, 0.6), "/G", "p1"),
        pad("2", "smd", "rect", (-1, -0.95), (0.6, 0.6), "/S", "p2"),
        pad("3", "smd", "rect", (1, 0), (0.6, 0.6), "/D", "p3"),
    ]


def _dot(x, y, layer=SILK_F, r=0.2):
    return ["fp_circle", ["center", str(x), str(y)], ["end", str(x + r), str(y)],
            ["stroke", ["width", "0.1"]], ["fill", "yes"], ["layer", sexp.qstr(layer)]]


def _line(a, b, layer=SILK_F):
    return ["fp_line", ["start", str(a[0]), str(a[1])], ["end", str(b[0]), str(b[1])],
            ["stroke", ["width", "0.15"]], ["layer", sexp.qstr(layer)]]


def _plus_text(x, y, layer=SILK_F):
    return ["fp_text", "user", sexp.qstr("+"), ["at", str(x), str(y)], ["layer", sexp.qstr(layer)],
            ["effects", ["font", ["size", "0.8", "0.8"]]]]


def _fab_box(x0, y0, x1, y1, side="F"):
    return ["fp_rect", ["start", str(x0), str(y0)], ["end", str(x1), str(y1)],
            ["stroke", ["width", "0.1"]], ["layer", sexp.qstr(f"{side}.Fab")]]


def _codes(report):
    return [v.code for v in report.violations]


def test_missing_capability_file_fails(project_factory):
    report = polarity.run(project_factory(with_capability=False, items=[]))
    assert "missing_capability_file" in _codes(report)


def test_ic_with_pin1_dot_outside_body_passes(project_factory):
    fp = _fp("Q1", "Package_TO_SOT_SMD:SOT-23", _ic_pads(), [_fab_box(-0.7, -1.5, 0.7, 1.5), _dot(-1.8, 1.4)])
    report = polarity.run(project_factory(items=[fp]))
    assert report.ok, report.violations


def test_ic_without_marker_fails_naming_ref_and_pad(project_factory):
    fp = _fp("Q1", "Package_TO_SOT_SMD:SOT-23", _ic_pads(), [_fab_box(-0.7, -1.5, 0.7, 1.5)])
    report = polarity.run(project_factory(items=[fp]))
    assert _codes(report) == [polarity.VIOLATION_CODE]
    assert "Q1" in report.violations[0].message and "pad 1" in report.violations[0].message


def test_dot_hidden_under_the_body_fails(project_factory):
    fp = _fp("U1", "Lib:SOIC", _ic_pads(), [_fab_box(-1.5, -1.5, 1.5, 1.5), _dot(-0.6, 0.6)])
    assert not polarity.run(project_factory(items=[fp])).ok


def test_dot_between_pins_1_and_2_is_not_a_pin1_marker(project_factory):
    fp = _fp("U1", "Lib:SOT", _ic_pads(), [_fab_box(-0.7, -1.5, 0.7, 1.5), _dot(-1.8, 0.0)])
    assert not polarity.run(project_factory(items=[fp])).ok


def test_ic_outline_line_alone_does_not_count_as_a_dot(project_factory):
    fp = _fp("U1", "Lib:SOT", _ic_pads(), [_fab_box(-0.7, -1.5, 0.7, 1.5), _line((-1.6, 1.4), (-1.0, 1.4))])
    assert not polarity.run(project_factory(items=[fp])).ok


def test_diode_cathode_bar_passes(project_factory):
    fp = _fp("D1", "Diode_SMD:D_SOD-123", _pads(), [_fab_box(-0.8, -0.6, 0.8, 0.6), _line((-1.7, -0.7), (-1.7, 0.7))])
    assert polarity.run(project_factory(items=[fp])).ok


def test_polarized_cap_needs_plus_not_just_a_line(project_factory):
    line_only = _fp("C1", "Capacitor_Tantalum_SMD:CP_EIA-3528", _pads(), [_line((-1.7, -0.7), (-1.7, 0.7))])
    assert not polarity.run(project_factory(items=[line_only])).ok


def test_polarized_cap_with_plus_text_passes(project_factory):
    fp = _fp("C1", "Capacitor_Tantalum_SMD:CP_EIA-3528", _pads(), [_plus_text(-2.2, 0)])
    assert polarity.run(project_factory(items=[fp])).ok


def test_polarized_cap_with_plus_drawn_as_two_strokes_passes(project_factory):
    plus = [_line((-2.5, 0), (-1.7, 0)), _line((-2.1, -0.4), (-2.1, 0.4))]
    fp = _fp("C1", "Capacitor_SMD:CP_Elec_5x5.4", _pads(), plus)
    assert polarity.run(project_factory(items=[fp])).ok


def test_ceramic_cap_is_not_checked(project_factory):
    fp = _fp("C1", "Capacitor_SMD:C_0805_2012Metric", _pads())
    report = polarity.run(project_factory(items=[fp]))
    assert report.ok and "0 polarized part(s)" in report.checked[0]


def test_power_connector_needs_plus_by_the_non_ground_pin(project_factory):
    pads = _pads(nets=("/GND", "/BAT+"))  # + is pad 2 here
    pin1_only = _fp("J1", "Connector_JST:JST_PH_1x02", pads, [_line((-1.7, -0.7), (-1.7, 0.7))])
    report = polarity.run(project_factory(items=[pin1_only]))
    assert _codes(report) == [polarity.VIOLATION_CODE]
    assert "+ pin by pad 2" in report.violations[0].message


def test_power_connector_with_pin1_mark_and_plus_passes(project_factory):
    pads = _pads(nets=("/BAT+", "GND"))
    fp = _fp("J1", "Connector_JST:JST_PH_1x02", pads, [_plus_text(-2.2, 0)])
    assert polarity.run(project_factory(items=[fp])).ok


def test_board_level_plus_text_counts(project_factory):
    pads = _pads(nets=("/BAT+", "GND"))
    fp = _fp("J1", "Connector_JST:JST_PH_1x02", pads)
    text = ["gr_text", sexp.qstr("+"), ["at", "97.8", "100"], ["layer", sexp.qstr(SILK_F)],
            ["effects", ["font", ["size", "0.8", "0.8"]]]]
    assert polarity.run(project_factory(items=[fp, text])).ok


def test_marker_on_the_other_side_does_not_count(project_factory):
    fp = _fp("D1", "Diode_SMD:D_SOD-123", _pads(), [_line((-1.7, -0.7), (-1.7, 0.7), layer="B.SilkS")])
    assert not polarity.run(project_factory(items=[fp])).ok


def test_rotated_part_marker_is_found_at_its_real_position(project_factory):
    fp = _fp("Q1", "Lib:SOT-23", _ic_pads(), [_fab_box(-0.7, -1.5, 0.7, 1.5), _dot(-1.8, 1.4)], angle=90)
    assert polarity.run(project_factory(items=[fp])).ok


def test_declared_exemption_passes_with_reason(project_factory):
    usb = _fp("J2", "Connector_USB:USB_C", _pads())
    reason = "USB-C receptacle is reversible and keyed; no orientation to mark"
    files = project_factory(items=[usb], capability_overrides={
        "declared_polarity_exemptions": [{"ref": "J2", "reason": reason}]})
    assert polarity.run(files).ok


def test_placeholder_or_stale_exemption_fails(project_factory):
    usb = _fp("J2", "Connector_USB:USB_C", _pads())
    files = project_factory(items=[usb], capability_overrides={
        "declared_polarity_exemptions": [{"ref": "J2", "reason": "TBD"}, {"ref": "J9", "reason": "a real reason here"}]})
    codes = _codes(polarity.run(files))
    assert "placeholder_polarity_exemption_reason" in codes
    assert "stale_polarity_exemption" in codes


def test_canary_proves_the_check_can_fail(project_factory):
    fp = _fp("Q1", "Lib:SOT-23", _ic_pads(), [_fab_box(-0.7, -1.5, 0.7, 1.5), _dot(-1.8, 1.4)])
    report = polarity.run(project_factory(items=[fp]))
    assert any(c.startswith("canary: Q1") for c in report.checked)


def test_module_with_no_pads_is_a_benign_skip(project_factory):
    report = polarity.run(project_factory(items=[_fp("U1", "Lib:module", [])]))
    assert report.skipped and not report.skipped_blocking


def test_sheet_is_written(project_factory, tmp_path):
    fp = _fp("Q1", "Lib:SOT-23", _ic_pads(), [_fab_box(-0.7, -1.5, 0.7, 1.5), _dot(-1.8, 1.4)])
    out = tmp_path / "sheet.pdf"
    report = polarity.run(project_factory(items=[fp]), sheet=str(out))
    assert report.ok and out.read_bytes().startswith(b"%PDF")
