"""Schema and loader for `pcb-capability.yml` (SVW-0034 GATE 2 / RULE 4.1).

One of these lives beside every board's .kicad_pro, written from the fab's
*current* published capability sheet with a real retrieval date. See the
GNI-0283 brief for the canonical example.
"""
from __future__ import annotations

import datetime
from dataclasses import dataclass, field
from pathlib import Path

import yaml

MAX_CAPABILITY_AGE_DAYS = 180

REQUIRED_TOP_FIELDS = ("fab", "retrieved", "source", "stackup", "constraints")

REQUIRED_CONSTRAINT_FIELDS = (
    "min_track_width_mm",
    "min_clearance_mm",
    "min_annular_ring_mm",
    "min_drill_mm",
    "min_silk_line_width_mm",
    "min_silk_text_height_mm",
    "edge_clearance_mm",
)


class CapabilityError(ValueError):
    pass


@dataclass(frozen=True)
class DeclaredExclusion:
    rule: str
    reason: str


@dataclass(frozen=True)
class DeclaredSeverityDowngrade:
    """SVW-0038 RULE 1.2: a reviewed, written exception to the closed-world 'no ignore' assertion.

    `check` is the DRC or ERC rule-severity key (e.g. "footprint_type_mismatch",
    "footprint_filter") - the two severity dicts (board.design_settings.rule_severities
    for DRC, erc.rule_severities for ERC) are keyed independently, but in practice their
    key names don't collide, so a single flat `declared_severity_downgrades` list (no
    drc/erc split) matches the brief's YAML example and keeps the capability file simple.
    """

    check: str
    severity: str
    reason: str


@dataclass(frozen=True)
class DeclaredViaInPad:
    """RULE 10.2 (SVW-0082): a reviewed via inside one solderable pad, e.g. an exposed-pad thermal via.

    `pad` is a string because pad numbers are ("17", "A1"), and YAML reads a bare
    17 as an integer. `vias` is exact - see viainpad.py.
    """

    ref: str
    pad: str
    vias: int
    reason: str


@dataclass(frozen=True)
class DeclaredPolarityExemption:
    """SVW-0034 Amendment 4: a part the polarity check would class as polarized that is not (e.g. USB-C)."""

    ref: str
    reason: str


@dataclass(frozen=True)
class DeclaredFootprintSource:
    """SVW-0034 Amendment 5: where a custom footprint with no LCSC footprint to compare against came from."""

    footprint: str  # library id as on the board, e.g. "mh2wifi:TI_DLA0010A_VSON-HR-10"
    datasheet: str
    drawing: str
    reason: str


@dataclass(frozen=True)
class DeclaredFootprintDeviation:
    """SVW-0034 Amendment 5: a reviewed difference between a part's footprint and its LCSC (JLC) footprint."""

    ref: str
    lcsc: str
    reason: str


@dataclass(frozen=True)
class DeclaredPlacementOffset:
    """SVW-0034 Amendment 6: a reviewed part whose JLC footprint origin is not on ours (JLC corrects it at review)."""

    ref: str
    lcsc: str
    reason: str


@dataclass(frozen=True)
class DeclaredStockException:
    """SVW-0034 Amendment 6: a part JLC's public stock does not cover, held some other way (pre-ordered into our
    JLC parts account). Dated: it stops counting after `until`."""

    lcsc: str
    until: str  # YYYY-MM-DD
    reason: str


@dataclass(frozen=True)
class Capability:
    fab: str
    retrieved: datetime.date
    source: str
    stackup: str
    constraints: dict[str, float]
    declared_exclusions: tuple[DeclaredExclusion, ...] = field(default_factory=tuple)
    declared_severity_downgrades: tuple[DeclaredSeverityDowngrade, ...] = field(default_factory=tuple)
    declared_vias_in_pads: tuple[DeclaredViaInPad, ...] = field(default_factory=tuple)
    declared_polarity_exemptions: tuple[DeclaredPolarityExemption, ...] = field(default_factory=tuple)
    declared_footprint_sources: tuple[DeclaredFootprintSource, ...] = field(default_factory=tuple)
    declared_footprint_deviations: tuple[DeclaredFootprintDeviation, ...] = field(default_factory=tuple)
    declared_placement_offsets: tuple[DeclaredPlacementOffset, ...] = field(default_factory=tuple)
    declared_stock_exceptions: tuple[DeclaredStockException, ...] = field(default_factory=tuple)

    def age_days(self, today: datetime.date) -> int:
        return (today - self.retrieved).days

    def declared_exclusion_rules(self) -> set[str]:
        return {e.rule for e in self.declared_exclusions}

    def declared_severity_downgrades_by_check(self) -> dict[str, DeclaredSeverityDowngrade]:
        return {d.check: d for d in self.declared_severity_downgrades}


def _load_vias_in_pads(capability_file: Path, entries: list[dict]) -> tuple[DeclaredViaInPad, ...]:
    declared = []
    for entry in entries:
        missing = [k for k in ("ref", "pad", "vias", "reason") if k not in entry]
        if missing:
            raise CapabilityError(
                f"{capability_file}: declared_vias_in_pads entry {entry!r} missing: {', '.join(missing)}"
            )
        if not isinstance(entry["vias"], int) or isinstance(entry["vias"], bool) or entry["vias"] < 1:
            raise CapabilityError(
                f"{capability_file}: declared_vias_in_pads 'vias' must be a positive integer, got {entry['vias']!r}"
            )
        declared.append(
            DeclaredViaInPad(
                ref=str(entry["ref"]), pad=str(entry["pad"]), vias=entry["vias"], reason=str(entry["reason"])
            )
        )
    return tuple(declared)


def _load_polarity_exemptions(capability_file: Path, entries: list[dict]) -> tuple[DeclaredPolarityExemption, ...]:
    declared = []
    for entry in entries:
        missing = [k for k in ("ref", "reason") if k not in entry]
        if missing:
            raise CapabilityError(
                f"{capability_file}: declared_polarity_exemptions entry {entry!r} missing: {', '.join(missing)}"
            )
        declared.append(DeclaredPolarityExemption(ref=str(entry["ref"]), reason=str(entry["reason"])))
    return tuple(declared)


def _load_entries(capability_file: Path, key: str, entries: list[dict], fields: tuple[str, ...], cls):
    declared = []
    for entry in entries:
        missing = [k for k in fields if not isinstance(entry, dict) or k not in entry]
        if missing:
            raise CapabilityError(f"{capability_file}: {key} entry {entry!r} missing: {', '.join(missing)}")
        declared.append(cls(**{k: str(entry[k]) for k in fields}))
    return tuple(declared)


def load(capability_file: Path) -> Capability:
    if not capability_file.is_file():
        raise CapabilityError(
            f"required file not found: {capability_file} "
            "(SVW-0034 GATE 2 / RULE 4.1 - every board needs a dated capability sheet)"
        )

    with open(capability_file, encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}

    missing_top = [k for k in REQUIRED_TOP_FIELDS if k not in raw]
    if missing_top:
        raise CapabilityError(
            f"{capability_file}: missing required field(s): {', '.join(missing_top)}"
        )

    constraints = raw["constraints"] or {}
    missing_constraints = [k for k in REQUIRED_CONSTRAINT_FIELDS if k not in constraints]
    if missing_constraints:
        raise CapabilityError(
            f"{capability_file}: constraints missing required field(s): "
            f"{', '.join(missing_constraints)}"
        )

    retrieved_raw = raw["retrieved"]
    if isinstance(retrieved_raw, datetime.date):
        retrieved = retrieved_raw
    else:
        try:
            retrieved = datetime.date.fromisoformat(str(retrieved_raw))
        except ValueError as exc:
            raise CapabilityError(
                f"{capability_file}: 'retrieved' must be an ISO date (YYYY-MM-DD), got {retrieved_raw!r}"
            ) from exc

    exclusions_raw = raw.get("declared_exclusions") or []
    exclusions = tuple(
        DeclaredExclusion(rule=e["rule"], reason=e["reason"]) for e in exclusions_raw
    )

    downgrades_raw = raw.get("declared_severity_downgrades") or []
    downgrades = tuple(
        DeclaredSeverityDowngrade(check=d["check"], severity=d.get("severity", "ignore"), reason=d["reason"])
        for d in downgrades_raw
    )

    return Capability(
        fab=str(raw["fab"]),
        retrieved=retrieved,
        source=str(raw["source"]),
        stackup=str(raw["stackup"]),
        constraints={k: float(v) for k, v in constraints.items()},
        declared_exclusions=exclusions,
        declared_severity_downgrades=downgrades,
        declared_vias_in_pads=_load_vias_in_pads(capability_file, raw.get("declared_vias_in_pads") or []),
        declared_polarity_exemptions=_load_polarity_exemptions(
            capability_file, raw.get("declared_polarity_exemptions") or []
        ),
        declared_footprint_sources=_load_entries(
            capability_file, "declared_footprint_sources", raw.get("declared_footprint_sources") or [],
            ("footprint", "datasheet", "drawing", "reason"), DeclaredFootprintSource,
        ),
        declared_footprint_deviations=_load_entries(
            capability_file, "declared_footprint_deviations", raw.get("declared_footprint_deviations") or [],
            ("ref", "lcsc", "reason"), DeclaredFootprintDeviation,
        ),
        declared_placement_offsets=_load_entries(
            capability_file, "declared_placement_offsets", raw.get("declared_placement_offsets") or [],
            ("ref", "lcsc", "reason"), DeclaredPlacementOffset,
        ),
        declared_stock_exceptions=_load_entries(
            capability_file, "declared_stock_exceptions", raw.get("declared_stock_exceptions") or [],
            ("lcsc", "until", "reason"), DeclaredStockException,
        ),
    )
