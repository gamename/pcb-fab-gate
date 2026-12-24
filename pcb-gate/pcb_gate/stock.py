"""SVW-0034 Amendment 6 (svw-governance#357) - JLC can supply every line of the order, today.

Trigger: mh2-door-pcb spin 3 reorder (2026-12-23). Q14/Q15 HSBB50N02
(C22359232) had no JLC stock and its pre-order was refused, found only at the
order screen. JLC's search had stopped finding it on Dec 17; a hand-entered
stock figure in the board repo kept the old check passing.

For every LCSC number on the order BOM (``--bom``) or, without one, on the
board, the step asks JLC's own parts search for that exact number and needs
``stockCount`` >= designators x ``--boards``. Hand-entered or saved stock
never counts. A part that is held some other way (pre-ordered into our JLC
parts account, which JLC's public stock does not show) is declared in
``pcb-capability.yml`` ``declared_stock_exceptions`` with a date it expires;
an expired or unused declaration fails.

JLC's search endpoint is the one its website uses: undocumented, no key, may
change. A network failure after retries is a blocking skip, never a pass.
"""
from __future__ import annotations

import datetime
import json
import time
import urllib.error
import urllib.request
from collections import defaultdict

from . import capability as capability_mod
from . import sexp
from .arming import _is_placeholder_reason
from .cpl import in_assembly_scope, pcb_footprints
from .footprints import LCSC_FIELDS, LCSC_NUMBER, _natural, _property
from .layers import footprint_reference
from .placement import read_bom
from .project import ProjectFiles
from .report import Report

SEARCH_URL = "https://jlcpcb.com/api/overseas-pcb-order/v1/shoppingCart/smtGood/selectSmtComponentList"
VIOLATION_SHORT = "stock_short"
VIOLATION_NOT_FOUND = "stock_not_found"
BACKOFF_S = (2, 5, 10, 20)


class StockError(RuntimeError):
    pass


class JlcStock:
    def __init__(self, retries: int = 4):
        self.retries = retries
        self._memo: dict[str, dict | None] = {}

    def _search(self, keyword: str) -> list[dict]:
        body = json.dumps({"keyword": keyword, "currentPage": 1, "pageSize": 50}).encode()
        req = urllib.request.Request(
            SEARCH_URL, data=body, method="POST",
            headers={"Content-Type": "application/json", "User-Agent": "pcb-fab-gate", "Accept": "application/json"},
        )
        last = None
        for attempt in range(self.retries):
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                info = ((data.get("data") or {}).get("componentPageInfo") or {})
                return info.get("list") or []
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
                last = exc
                if attempt + 1 < self.retries:
                    time.sleep(BACKOFF_S[min(attempt, len(BACKOFF_S) - 1)])
        raise StockError(f"JLC parts search failed for {keyword!r}: {last}")

    def part(self, lcsc: str, name: str = "") -> dict | None:
        """JLC's record for exactly this LCSC number, or None when its search does not find it."""
        if lcsc in self._memo:
            return self._memo[lcsc]
        found = None
        for keyword in [lcsc] + ([name] if name else []):
            found = next((p for p in self._search(keyword) if str(p.get("componentCode", "")).upper() == lcsc), None)
            if found:
                break
        self._memo[lcsc] = found
        return found


def run(
    files: ProjectFiles,
    source: JlcStock | None = None,
    bom: str | None = None,
    boards: int = 10,
    include_tht: bool = False,
    today: datetime.date | None = None,
) -> Report:
    report = Report(tool="pcb-gate stock", project=files.base_name)
    try:
        cap = capability_mod.load(files.capability_file)
    except capability_mod.CapabilityError as exc:
        report.fail("missing_capability_file", str(exc))
        return report
    source = source or JlcStock()
    today = today or datetime.date.today()

    exceptions: dict[str, tuple[datetime.date, str]] = {}
    for e in cap.declared_stock_exceptions:
        try:
            until = datetime.date.fromisoformat(e.until.strip())
        except ValueError:
            report.fail("bad_stock_exception", f"declared_stock_exceptions {e.lcsc}: until {e.until!r} is not YYYY-MM-DD")
            continue
        if not LCSC_NUMBER.match(e.lcsc.strip().upper()) or _is_placeholder_reason(e.reason):
            report.fail("bad_stock_exception", f"declared_stock_exceptions entry needs an LCSC number and a real reason: {e!r}")
            continue
        if until < today:
            report.fail("expired_stock_exception", f"declared_stock_exceptions {e.lcsc} expired {until} - re-check and re-date it, or remove it")
            continue
        exceptions[e.lcsc.strip().upper()] = (until, e.reason.strip())

    root = sexp.parse_file(files.pcb_file)
    scope = {fp["ref"] for fp in pcb_footprints(root) if in_assembly_scope(fp, include_tht)}
    order = read_bom(bom) if bom else None
    names: dict[str, str] = {}
    lines: dict[str, list[str]] = defaultdict(list)
    for fp in sexp.children(root, "footprint"):
        ref = footprint_reference(fp)
        if ref not in scope:
            continue
        lcsc = order.get(ref, "") if order is not None else _property(fp, LCSC_FIELDS).upper()
        if order is not None and ref not in order:
            continue
        if not lcsc:
            continue
        if not LCSC_NUMBER.match(lcsc):
            report.fail("bad_lcsc_number", f"{ref}: {lcsc!r} is not an LCSC number (C<digits>)")
            continue
        lines[lcsc].append(ref)
        names.setdefault(lcsc, _property(fp, ("Value",)))

    report.check(f"{len(lines)} BOM line(s) for {boards} board(s){' from the order BOM ' + bom if bom else ''}")
    used = set()
    for lcsc in sorted(lines, key=_natural):
        refs = sorted(lines[lcsc], key=_natural)
        need = len(refs) * boards
        where = f"{lcsc} ({', '.join(refs)})"
        try:
            part = source.part(lcsc, names.get(lcsc, ""))
        except StockError as exc:
            report.skip(f"{where}: {exc}", blocking=True)
            continue
        have = int(part.get("stockCount") or 0) if part else 0
        if part and have >= need:
            report.check(f"{where}: JLC stock {have} >= {need}")
            continue
        exc = exceptions.get(lcsc)
        if exc is not None:
            used.add(lcsc)
            report.check(f"{where}: JLC stock {have} < {need}, DECLARED until {exc[0]}: {exc[1]!r}")
            print(f"[{report.tool}] DECLARED: {where}: stock {have} < {need} ({exc[1]})")
            continue
        if part is None:
            report.fail(VIOLATION_NOT_FOUND, f"{where}: JLC's parts search does not find {lcsc} - it may no longer be orderable")
        else:
            report.fail(VIOLATION_SHORT, f"{where}: JLC stock {have}, need {need} for {boards} board(s)")

    for lcsc in sorted(set(exceptions) - used, key=_natural):
        report.fail("stale_stock_exception", f"declared_stock_exceptions names {lcsc}, which is not short here")
    return report
