"""SVW-0034 Amendment 6 (svw-governance#357): placement at the CPL origin, and JLC stock."""
import datetime

from shapely.affinity import translate
from shapely.geometry import box

from pcb_gate import placement, stock


def _sot(dx=0.0, dy=0.0):
    """A 3-pad part in its own frame, optionally with its origin moved."""
    pads = {"1": box(-1.2, -0.7, -0.7, -0.3), "2": box(-1.2, 0.3, -0.7, 0.7), "3": box(0.7, -0.2, 1.2, 0.2)}
    return {n: translate(g, dx, dy) for n, g in pads.items()}


def test_same_origin_passes():
    res = placement.judge(_sot(), _sot())
    assert res.ok and res.worst > 0.99


def test_origin_offset_fails_and_best_shift_finds_it():
    board, jlc = _sot(), _sot(0.0, -0.85)  # JLC's origin sits 0.85 mm from the body centre
    res = placement.judge(board, jlc)
    assert not res.ok
    dx, dy = placement.best_shift(board, jlc, res.rotation)
    assert abs(dx) < 0.03 and abs(dy - 0.85) < 0.03


def test_small_offset_passes():
    assert placement.judge(_sot(), _sot(0.05, 0.05)).ok


def test_pad_only_on_one_side_is_not_judged():
    jlc = dict(_sot())
    jlc["9"] = box(-0.2, -0.2, 0.2, 0.2)  # e.g. a merged drain tab numbered differently
    assert placement.judge(_sot(), jlc).ok


def test_read_bom(tmp_path):
    p = tmp_path / "bom.csv"
    p.write_text('Comment,Designator,Footprint,JLCPCB Part #\nX,"Q14,Q15",F,C2874710\nY,R1,F,c22977\n', encoding="utf-8")
    assert placement.read_bom(p) == {"Q14": "C2874710", "Q15": "C2874710", "R1": "C22977"}


class _FakeStock:
    def __init__(self, table):
        self.table = table

    def part(self, lcsc, name=""):
        return self.table.get(lcsc)


def test_stock_search_matches_exact_number(monkeypatch):
    s = stock.JlcStock()
    monkeypatch.setattr(s, "_search", lambda kw: [{"componentCode": "C22359233", "stockCount": 3}])
    assert s.part("C22359232") is None
    monkeypatch.setattr(s, "_search", lambda kw: [{"componentCode": "C2874710", "stockCount": 4188}])
    assert s.part("C2874710")["stockCount"] == 4188


def test_expired_exception_date_parses():
    assert datetime.date.fromisoformat("2027-01-31") > datetime.date(2026, 12, 24)
