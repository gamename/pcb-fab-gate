"""`pcb-gate <subcommand> --project-dir <dir>` entrypoint.

Every subcommand discovers the project, runs its check, prints what it
checked, writes a JSON report, and exits non-zero on any violation - the
same contract `kicad-cli pcb drc` already follows, so the workflow can treat
all the checks (arm, canary, ERC, DRC, netlist, keepout, overlap, via-in-pad, polarity, silk, footprints, placement, stock, cpl, version) uniformly.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import arming, canary, cpl, footprints, keepout, netlist, overlap, placement, polarity, silk, stock, version, viainpad
from .project import ProjectError, discover
from .report import Report

SUBCOMMANDS = {
    "arm": arming.run,
    "canary": canary.run,
    "keepout": keepout.run,
    "overlap": overlap.run,
    "via-in-pad": viainpad.run,
    "polarity": polarity.run,
    "silk": silk.run,
    "footprints": footprints.run,
    "placement": placement.run,
    "stock": stock.run,
    "netlist": netlist.run,
    "cpl": cpl.run,
    "version": version.run,
}

# Defect 2 (Task 2): both `keepout` and `canary` need to agree on which rule
# area name(s) count as the antenna keepout - `canary` because its keepout
# canary injects into whatever zone `keepout` would check, and a mismatch
# there would make the canary itself silently inert on a non-default name.
KEEPOUT_ZONE_NAME_SUBCOMMANDS = {"keepout", "canary"}
RF_BOARD_SUBCOMMANDS = {"keepout"}
# SVW-0038: `netlist --write` regenerates/refreshes the lock; without it,
# `netlist` verifies the committed lock against a fresh regeneration and
# fails on any difference (RULE 16.1 - the lock is generated, never hand-edited).
WRITE_SUBCOMMANDS = {"netlist"}
# SVW-0070: `cpl` generates the JLCPCB BOM + CPL into --out-dir and checks them.
CPL_SUBCOMMANDS = {"cpl"}
# Optional hardware semver: the version file and the silkscreen must agree.
VERSION_SUBCOMMANDS = {"version"}
# SVW-0034 Amendment 4: `polarity --sheet` also writes the release's polarity sheet PDF.
SHEET_SUBCOMMANDS = {"polarity"}
# SVW-0034 Amendment 5: `footprints` compares custom footprints with the LCSC (JLC/EasyEDA) footprint.
FOOTPRINT_SUBCOMMANDS = {"footprints"}
# SVW-0034 Amendment 6 (svw-governance#357): JLC footprint laid at our CPL origin, and JLC stock, for the order BOM.
ORDER_SUBCOMMANDS = {"placement", "stock"}


def _default_report_path(project_dir: Path, subcommand: str) -> Path:
    return project_dir / f"pcb-gate-{subcommand}.json"


def _parse_zone_names(raw: str) -> list[str]:
    names = [n.strip() for n in raw.split(",") if n.strip()]
    return names or [keepout.KEEPOUT_ZONE_NAME]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pcb-gate")
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    for name in SUBCOMMANDS:
        sub = subparsers.add_parser(name)
        sub.add_argument("--project-dir", required=True)
        sub.add_argument("--report", default=None, help="Where to write the JSON report")
        if name in KEEPOUT_ZONE_NAME_SUBCOMMANDS:
            sub.add_argument(
                "--keepout-zone-name",
                default=keepout.KEEPOUT_ZONE_NAME,
                help="Comma-separated rule-area name(s) checked as the antenna keepout",
            )
        if name in RF_BOARD_SUBCOMMANDS:
            sub.add_argument(
                "--rf-board",
                action="store_true",
                help="Fail (instead of skip) when no matching keepout rule area is found",
            )
        if name in WRITE_SUBCOMMANDS:
            sub.add_argument(
                "--write",
                action="store_true",
                help="Generate/refresh connectivity.lock.json instead of verifying it",
            )

        if name in CPL_SUBCOMMANDS:
            sub.add_argument("--out-dir", default="jlc", help="Directory the BOM, CPL and summary are written to")
            sub.add_argument(
                "--cpl-include-tht",
                action="store_true",
                help="Include through-hole footprints (default: SMD only)",
            )

        if name in VERSION_SUBCOMMANDS:
            sub.add_argument("--version-file", required=True, help="File holding MAJOR.MINOR.PATCH")

        if name in SHEET_SUBCOMMANDS:
            sub.add_argument("--sheet", default=None, help="Write the polarity sheet PDF here")

        if name in FOOTPRINT_SUBCOMMANDS:
            sub.add_argument("--stock-dir", default=None, help="KiCad stock footprint library root (default: $KICAD10_FOOTPRINT_DIR or /usr/share/kicad/footprints)")
            sub.add_argument("--easyeda-cache", default=None, help="Read/write fetched JLC footprints here as C<n>.json")

        if name in ORDER_SUBCOMMANDS:
            sub.add_argument("--bom", default=None, help="The JLC assembly BOM being ordered (part numbers come from it, not the board)")
            sub.add_argument("--cpl-include-tht", action="store_true", help="Include through-hole footprints (default: SMD only)")
            if name == "placement":
                sub.add_argument("--easyeda-cache", default=None, help="Read/write fetched JLC footprints here as C<n>.json")
            if name == "stock":
                sub.add_argument("--boards", type=int, default=10, help="Boards ordered (default 10)")

    args = parser.parse_args(argv)

    try:
        files = discover(args.project_dir)
    except ProjectError as exc:
        print(f"pcb-gate {args.subcommand}: {exc}", file=sys.stderr)
        return 2

    check_fn = SUBCOMMANDS[args.subcommand]
    kwargs = {}
    if args.subcommand in KEEPOUT_ZONE_NAME_SUBCOMMANDS:
        kwargs["keepout_zone_names"] = _parse_zone_names(args.keepout_zone_name)
    if args.subcommand in RF_BOARD_SUBCOMMANDS:
        kwargs["rf_board"] = args.rf_board
    if args.subcommand in WRITE_SUBCOMMANDS:
        kwargs["write"] = args.write

    if args.subcommand in CPL_SUBCOMMANDS:
        kwargs["out_dir"] = args.out_dir
        kwargs["include_tht"] = args.cpl_include_tht

    if args.subcommand in VERSION_SUBCOMMANDS:
        kwargs["version_file"] = args.version_file

    if args.subcommand in SHEET_SUBCOMMANDS:
        kwargs["sheet"] = args.sheet

    if args.subcommand in FOOTPRINT_SUBCOMMANDS:
        kwargs["stock"] = args.stock_dir
        kwargs["easyeda_cache"] = args.easyeda_cache

    if args.subcommand in ORDER_SUBCOMMANDS:
        kwargs["bom"] = args.bom
        kwargs["include_tht"] = args.cpl_include_tht
        if args.subcommand == "placement":
            kwargs["easyeda_cache"] = args.easyeda_cache
        else:
            kwargs["boards"] = args.boards

    report: Report = check_fn(files, **kwargs)

    report_path = Path(args.report) if args.report else _default_report_path(files.project_dir, args.subcommand)
    report.write(report_path)

    return report.summarize()


if __name__ == "__main__":
    sys.exit(main())
