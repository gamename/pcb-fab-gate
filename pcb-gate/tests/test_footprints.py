"""SVW-0034 Amendment 5: footprint provenance (custom footprints vs the LCSC/JLC footprint).

JLC footprints here are synthetic records in the EasyEDA components-API shape
(PAD~shape~x~y~w~h~layer~net~number~holeR~points~rotation~...), built from
made-up geometry, not copied from EasyEDA's library.
"""
import json

import pytest
from shapely.geometry import box

from pcb_gate import footprints, sexp
from tests.conftest import pad

U = footprints.EASYEDA_UNIT_MM
OX, OY = 4000.0, 3000.0

# A made-up 6-pin part: pins 1-3 down the left (x=-1.0), 4-6 up the right (x=+1.0), 0.65 mm pitch.
SIX = {
    "1": (-1.0, -0.65), "2": (-1.0, 0.0), "3": (-1.0, 0.65),
    "4": (1.0, 0.65), "5": (1.0, 0.0), "6": (1.0, -0.65),
}
PAD_W, PAD_H = 0.6, 0.35


def _ee_pad(num, x, y, w=PAD_W, h=PAD_H, layer=1):
    cx, cy = OX + x / U, OY + y / U
    hw, hh = w / 2 / U, h / 2 / U
    pts = f"{cx - hw} {cy - hh} {cx + hw} {cy - hh} {cx + hw} {cy + hh} {cx - hw} {cy + hh}"
    return f"PAD~RECT~{cx}~{cy}~{w / U}~{h / U}~{layer}~~{num}~0~{pts}~0~gge{num}~0~~Y~0~0~0.2~{cx},{cy}"


def _ee_component(pads: dict, rotate90=False):
    shapes = []
    for num, (x, y) in pads.items():
        if rotate90:  # the same footprint drawn turned 90 degrees
            shapes.append(_ee_pad(num, -y, x, w=PAD_H, h=PAD_W))
        else:
            shapes.append(_ee_pad(num, x, y))
    return {"success": True, "result": {"packageDetail": {"dataStr": {"head": {"x": OX, "y": OY}, "shape": shapes}}}}


def _cache(tmp_path, records: dict):
    cache = tmp_path / "ee-cache"
    cache.mkdir(exist_ok=True)
    for lcsc, rec in records.items():
        (cache / f"{lcsc}.json").write_text(json.dumps(rec), encoding="utf-8")
    return footprints.EasyEdaSource(cache_dir=cache, offline=True)


def _kicad_pads(pads: dict, dx=0.0, dy=0.0, layer="F.Cu", mirror_y=False):
    out = []
    for i, (num, (x, y)) in enumerate(pads.items()):
        out.append(pad(num, "smd", "rect", (x + dx, -y + dy if mirror_y else y + dy), (PAD_W, PAD_H), "", f"u{i}",
                       layers=(layer,)))
    return out


def _fp(ref, lib_id, pads, lcsc=None, at=(100, 100), angle=None, side="F", attrs=()):
    at_node = ["at", str(at[0]), str(at[1])] + ([str(angle)] if angle is not None else [])
    node = ["footprint", sexp.qstr(lib_id), ["layer", sexp.qstr(f"{side}.Cu")], at_node,
            ["property", sexp.qstr("Reference"), sexp.qstr(ref)]]
    if lcsc:
        node.append(["property", sexp.qstr("LCSC"), sexp.qstr(lcsc)])
    if attrs:
        node.append(["attr", *attrs])
    return node + pads


@pytest.fixture
def stock(tmp_path):
    """A one-footprint stand-in for KiCad's stock library."""
    root = tmp_path / "stock"
    lib = root / "Package_Test.pretty"
    lib.mkdir(parents=True)
    mod = ["footprint", sexp.qstr("SIX"), *_kicad_pads(SIX)]
    sexp.dump_file(lib / "SIX.kicad_mod", mod)
    return root


def _run(project_factory, items, source, stock, **cap):
    files = project_factory(items=items, capability_overrides=cap)
    return footprints.run(files, source=source, stock=str(stock))


def _codes(report):
    return [v.code for v in report.violations]


def test_custom_footprint_matching_lcsc_passes(project_factory, tmp_path, stock):
    src = _cache(tmp_path, {"C1001": _ee_component(SIX)})
    report = _run(project_factory, [_fp("U1", "myLib:SIX_hand", _kicad_pads(SIX, dx=0.1), "C1001")], src, stock)
    assert report.ok, report.violations
    assert any("matches the JLC footprint C1001" in c for c in report.checked)
    assert any("canary" in c and "is reported" in c for c in report.checked)


def test_jlc_footprint_drawn_rotated_still_matches(project_factory, tmp_path, stock):
    src = _cache(tmp_path, {"C1001": _ee_component(SIX, rotate90=True)})
    report = _run(project_factory, [_fp("U1", "myLib:SIX_hand", _kicad_pads(SIX), "C1001", angle=90)], src, stock)
    assert report.ok, report.violations


def test_mirrored_pinout_fails(project_factory, tmp_path, stock):
    # Pins numbered clockwise instead of counter-clockwise: same copper, wrong pinout.
    mirrored = {n: (-x, y) for n, (x, y) in SIX.items()}
    src = _cache(tmp_path, {"C1001": _ee_component(SIX)})
    report = _run(project_factory, [_fp("U1", "myLib:SIX_hand", _kicad_pads(mirrored), "C1001")], src, stock)
    assert footprints.VIOLATION_MISMATCH in _codes(report)


def test_wrong_pitch_fails(project_factory, tmp_path, stock):
    wide = {n: (x, y * 0.5 / 0.65) for n, (x, y) in SIX.items()}
    src = _cache(tmp_path, {"C1001": _ee_component(SIX)})
    report = _run(project_factory, [_fp("U1", "myLib:SIX_hand", _kicad_pads(wide), "C1001")], src, stock)
    assert footprints.VIOLATION_MISMATCH in _codes(report)


def test_missing_pad_fails(project_factory, tmp_path, stock):
    five = {n: p for n, p in SIX.items() if n != "6"}
    src = _cache(tmp_path, {"C1001": _ee_component(SIX)})
    report = _run(project_factory, [_fp("U1", "myLib:SIX_hand", _kicad_pads(five), "C1001")], src, stock)
    assert footprints.VIOLATION_MISMATCH in _codes(report)
    assert "6 on the JLC footprint are missing" in report.violations[0].message


def test_bottom_side_part_is_unmirrored(project_factory, tmp_path, stock):
    # KiCad stores a flipped footprint's pads with y mirrored in the footprint frame.
    src = _cache(tmp_path, {"C1001": _ee_component(SIX)})
    fp = _fp("U1", "myLib:SIX_hand", _kicad_pads(SIX, layer="B.Cu", mirror_y=True), "C1001", side="B", angle=180)
    report = _run(project_factory, [fp], src, stock)
    assert report.ok, report.violations


def test_custom_without_lcsc_needs_declared_source(project_factory, tmp_path, stock):
    src = _cache(tmp_path, {})
    report = _run(project_factory, [_fp("U1", "myLib:SIX_hand", _kicad_pads(SIX))], src, stock)
    assert footprints.VIOLATION_NO_SOURCE in _codes(report)


def test_declared_source_passes_when_no_lcsc_footprint(project_factory, tmp_path, stock):
    src = _cache(tmp_path, {"C1002": {"success": False, "code": 404, "result": None}})
    report = _run(
        project_factory, [_fp("P1", "myLib:SIX_hand", _kicad_pads(SIX), "C1002")], src, stock,
        declared_footprint_sources=[{
            "footprint": "myLib:SIX_hand", "datasheet": "https://example.invalid/six.pdf",
            "drawing": "SIX-001 rev B", "reason": "maker's drawing, JLC publishes no footprint for this part",
        }],
    )
    assert report.ok, report.violations


def test_declared_source_cannot_replace_a_failing_lcsc_comparison(project_factory, tmp_path, stock):
    mirrored = {n: (-x, y) for n, (x, y) in SIX.items()}
    src = _cache(tmp_path, {"C1001": _ee_component(SIX)})
    report = _run(
        project_factory, [_fp("U1", "myLib:SIX_hand", _kicad_pads(mirrored), "C1001")], src, stock,
        declared_footprint_sources=[{
            "footprint": "myLib:SIX_hand", "datasheet": "https://example.invalid/six.pdf",
            "drawing": "SIX-001", "reason": "drawn from the datasheet by hand",
        }],
    )
    assert footprints.VIOLATION_MISMATCH in _codes(report)
    assert "stale_footprint_source" in _codes(report)


def test_placeholder_source_fails(project_factory, tmp_path, stock):
    src = _cache(tmp_path, {})
    report = _run(
        project_factory, [_fp("U1", "myLib:SIX_hand", _kicad_pads(SIX))], src, stock,
        declared_footprint_sources=[{"footprint": "myLib:SIX_hand", "datasheet": "tbd", "drawing": "-", "reason": "todo"}],
    )
    assert "placeholder_footprint_source" in _codes(report)


def test_declared_deviation_passes_and_stale_one_fails(project_factory, tmp_path, stock):
    five = {n: p for n, p in SIX.items() if n != "6"}
    src = _cache(tmp_path, {"C1001": _ee_component(SIX)})
    report = _run(
        project_factory, [_fp("U1", "myLib:SIX_hand", _kicad_pads(five), "C1001")], src, stock,
        declared_footprint_deviations=[
            {"ref": "U1", "lcsc": "C1001", "reason": "pin 6 is a no-connect tab we leave unpadded on purpose"},
            {"ref": "U9", "lcsc": "C1001", "reason": "left over from an earlier spin of the board"},
        ],
    )
    assert _codes(report) == ["stale_footprint_deviation"]
    assert any("DECLARED DEVIATION" in c for c in report.checked)


def test_unchanged_stock_footprint_is_trusted_and_mismatch_is_advisory(project_factory, tmp_path, stock):
    mirrored = {n: (-x, y) for n, (x, y) in SIX.items()}
    src = _cache(tmp_path, {"C1001": _ee_component(mirrored)})
    report = _run(project_factory, [_fp("U1", "Package_Test:SIX", _kicad_pads(SIX), "C1001")], src, stock)
    assert report.ok, report.violations
    assert any(c.startswith("ADVISORY U1") for c in report.checked)


def test_edited_stock_footprint_is_treated_as_custom(project_factory, tmp_path, stock):
    edited = dict(SIX, **{"1": (-1.2, -0.65)})
    src = _cache(tmp_path, {})
    report = _run(project_factory, [_fp("U1", "Package_Test:SIX", _kicad_pads(edited))], src, stock)
    assert footprints.VIOLATION_NO_SOURCE in _codes(report)
    assert "modified footprint" in report.violations[0].message


def test_project_library_shadowing_a_stock_name_is_custom(project_factory, tmp_path, stock):
    src = _cache(tmp_path, {})
    files = project_factory(items=[_fp("U1", "Package_Test:SIX", _kicad_pads(SIX))])
    (files.project_dir / "fp-lib-table").write_text(
        '(fp_lib_table (version 7)\n  (lib (name "Package_Test")(type "KiCad")(uri "${KIPRJMOD}/x.pretty")(options "")(descr ""))\n)\n'
    )
    report = footprints.run(files, source=src, stock=str(stock))
    assert footprints.VIOLATION_NO_SOURCE in _codes(report)


def test_no_stock_library_is_a_blocking_skip(project_factory, tmp_path):
    src = _cache(tmp_path, {})
    report = footprints.run(project_factory(items=[_fp("U1", "Package_Test:SIX", _kicad_pads(SIX))]),
                            source=src, stock=str(tmp_path / "nowhere"))
    assert report.skipped_blocking


def test_unreachable_lcsc_source_is_blocking_for_custom(project_factory, tmp_path, stock):
    src = _cache(tmp_path, {})  # offline, empty cache
    report = _run(project_factory, [_fp("U1", "myLib:SIX_hand", _kicad_pads(SIX), "C1001")], src, stock)
    assert report.skipped_blocking and not report.ok


def test_unreachable_lcsc_source_falls_back_to_declared_source(project_factory, tmp_path, stock):
    # EasyEDA refusing the lookup (e.g. HTTP 403 from a CI runner) must not block a part whose footprint is
    # already declared as drawn from the maker's datasheet.
    src = _cache(tmp_path, {})  # offline, empty cache: the lookup fails
    report = _run(
        project_factory, [_fp("P1", "myLib:SIX_hand", _kicad_pads(SIX), "C1002")], src, stock,
        declared_footprint_sources=[{
            "footprint": "myLib:SIX_hand", "datasheet": "https://example.invalid/six.pdf",
            "drawing": "SIX-001 rev B", "reason": "maker's drawing, JLC publishes no footprint for this part",
        }],
    )
    assert report.ok and not report.skipped_blocking, report.violations


def test_parts_outside_the_bom_are_skipped(project_factory, tmp_path, stock):
    src = _cache(tmp_path, {})
    fp = _fp("LOGO1", "myLib:Logo", _kicad_pads(SIX), attrs=("smd", "exclude_from_bom"))
    report = _run(project_factory, [fp], src, stock)
    assert report.ok, report.violations


def test_bad_lcsc_field_fails(project_factory, tmp_path, stock):
    src = _cache(tmp_path, {})
    report = _run(project_factory, [_fp("U1", "Package_Test:SIX", _kicad_pads(SIX), "LCSC-123")], src, stock)
    assert "bad_lcsc_number" in _codes(report)


def test_compare_canary_and_rotation_search():
    a = {"1": box(-1.3, -0.4, -0.5, 0.4), "2": box(0.5, -0.4, 1.3, 0.4)}
    assert footprints.compare(a, a).ok
    swapped = {"1": a["2"], "2": a["1"]}
    fit = footprints.compare(swapped, a)
    assert fit.ok and fit.rotation == 180  # a 2-pin part turned round is the same part, just rotated


def test_easyeda_refusal_is_retried(monkeypatch):
    # EasyEDA answers 403 to bursts from CI runners: back off and retry instead of failing at once.
    import io
    import urllib.error
    calls = []

    def fake_urlopen(req, timeout=30):
        calls.append(req.full_url)
        if len(calls) < 3:
            raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, None)
        return io.BytesIO(json.dumps({"success": True, "result": {"x": 1}}).encode())

    monkeypatch.setattr(footprints.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(footprints.time, "sleep", lambda s: None)
    data = footprints.EasyEdaSource()._fetch("C1")
    assert data["result"] == {"x": 1} and len(calls) == 3


def test_saved_copy_used_when_lookup_fails(monkeypatch, tmp_path):
    saved = tmp_path / "saved"
    saved.mkdir()
    (saved / "C7.json").write_text(json.dumps({"success": True, "result": {"y": 2}}))

    def refuse(self, lcsc):
        raise footprints.FetchError(f"{lcsc}: refused")

    monkeypatch.setattr(footprints.EasyEdaSource, "_fetch", refuse)
    src = footprints.EasyEdaSource(fallback_dir=saved)
    assert src.component("C7")["result"] == {"y": 2} and src.fallback_used == ["C7"]
    with pytest.raises(footprints.FetchError):
        src.component("C8")
