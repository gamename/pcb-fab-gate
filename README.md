# pcb-fab-gate

The reusable KiCad PCB fabrication gate for every SVW / GNI / Helios board
repo, callable from any GitHub org at a version tag. Enforces
[`SVW_PCB_DESIGN_AND_FAB_GATE.md`](https://github.com/svw-platform/svw-governance/blob/main/specs/SVW_PCB_DESIGN_AND_FAB_GATE.md)
(SVW-0034), the portfolio-wide PCB design and fab-gate policy.

**A board goes to fab only as the `fab-*` artifact of a green run of this
gate.** Never hand-exported Gerbers.

Origin: this gate's checker design (`pcb-gate/`) was authored under GNI-0283.
It lived in `gamename-infrastructure/gni-governance` until
[SVW-0036](https://github.com/svw-platform/svw-governance/blob/main/briefs/2026-07-26-SVW0036-pcb-fab-gate-all-boards.md)
moved it here — a private repo's reusable workflow cannot be called from a
different GitHub org, and four of the eight board repos live outside
`gamename-infrastructure`. This repo is public and callable from anywhere so
one gate covers every org.

## What the gate checks

`kicad-cli pcb drc` on its own only checks a fraction of what SVW-0034
requires: it doesn't evaluate rule areas / keepouts at all, and nothing
confirms its own rule configuration is actually armed (a zeroed netclass
clearance or a mis-scoped custom rule produces a clean report
indistinguishable from a genuinely clean board). This gate closes those gaps.

Steps run in this order, all before export, all failing the job on
violation:

| Step | Implements | What it does |
|---|---|---|
| **Arm** (`pcb-gate arm`) | RULE 1.2 / GATE 2 | Reads the project's `.kicad_pro` and asserts every netclass clearance/track width is non-zero, the board's rule floors are set, `pcb-capability.yml` exists and is fresh (≤180 days), any DRC exclusion present is declared in `pcb-capability.yml`, and — as of SVW-0038 — **no DRC or ERC check anywhere in the project has severity `ignore` unless explicitly declared** in `pcb-capability.yml`'s `declared_severity_downgrades` with a written reason. This closed-world form replaced an enumerated allowlist (SVW-0037 Defect 3: a check absent from an enumerated list is never asserted, and fails open the moment KiCad adds a new one). |
| **Canary** (`pcb-gate canary`) | GATE 1 | Injects one known defect at a time into a throwaway copy of the board (a same-layer short, a below-minimum track width, a deleted connection, a via inside the configured keepout rule area, a same-net via inside a solderable land, an extra via in a declared pad, a footprint deleted so the board no longer matches the schematic, a falsified `.kicad_dru` assertion, a moved connectivity-lock node, an undeclared `ignore` severity) and confirms the relevant checker reports it. If a canary comes back clean, the gate itself is broken — exits non-zero naming which one. |
| **ERC** (`kicad-cli sch erc`) | GATE 4 / RULE 8.3 | Schematic electrical rules, `--severity-all`, adjudicated from the JSON report (SVW-0043): any violation not marked excluded fails; an excluded entry passes here but is printed loudly, and **Arm fails any ERC exclusion not declared in `pcb-capability.yml` `declared_exclusions`** — the exclusion-with-reason is the committed decision, the raw `--exit-code-violations` flag (which counted excluded entries) is not used. |
| **DRC** (`kicad-cli pcb drc`) | GATE 4 | Board design rules: `--severity-all --exit-code-violations --all-track-errors --schematic-parity --refill-zones`. All three of GATE 4's required checks (violations, unconnected items, schematic parity), at full reporting completeness, against freshly-filled zones — a script that reads only violations is reporting on a fraction of the board (SVW-0037 Defect 1).As of SVW-0043 the exit status comes from JSON adjudication (violations + unconnected + parity, excluded entries pass-but-print; Arm validates the declarations), not `--exit-code-violations`. |
| **Netlist** (`pcb-gate netlist`) | GATE 15 / §16 (SVW-0038) | Every other connectivity check above is point-in-time — none of them compare this commit's connectivity to the last reviewed one, so a net swap (e.g. a pin moved from `UART_TX` to `UART_RX`) passes all of them. This step regenerates `connectivity.lock.json` from `kicad-cli sch export netlist` and fails on any difference the commit doesn't already contain, with a readable diff (nets/nodes/components added, removed, or moved). A missing lock file is a blocking failure, not a skip. |
| **Keepout** (`pcb-gate keepout`) | GATE 6 | `kicad-cli` does not enforce rule areas from the CLI at all. This checker parses the caller-configured rule area(s) (`keepout_zone_name`, default `ANT_KEEPOUT`; comma-separated list accepted) directly and tests every track, via, pad, and **filled zone pour** on every copper layer for intersection — the filled-pour case is the actual "copper poured into the antenna clearance" failure and the reason this check exists. A board that declares `rf_board: true` and has no matching rule area **fails** (`missing_keepout_on_rf_board`) rather than skipping — SVW-0037 Defect 2: a hard-coded name match meant a real board's non-default keepout zone skipped silently, and the skip printed identically to a pass. Refills zones in a throwaway copy first (`kicad-cli pcb drc --refill-zones`) so stale committed fills don't hide a live intrusion; if `kicad-cli` is unavailable it falls back to the committed fill and says so loudly (a GATE 12 human-review item). |
| **Overlap** (`pcb-gate overlap`) | GATE 5 / RULE 8.1 | Independent same-layer clearance check. Uses this package's own hand-rolled `.kicad_pcb` parser (`sexp.py`) and `shapely` — no `pcbnew`, no `kiutils`, nothing from KiCad's DRC engine — so a regression in the project's own rule configuration can't silently re-hide a short. Pad shapes are exact for circle/oval/rect/**roundrect** (SVW-0044 — a proper rounded rectangle via `box(...).buffer(radius, join_style="round")`, `radius = roundrect_rratio * min(sx, sy)` per KiCad's own definition; fixed after mansio-pcb's spin-2 board showed 24 false `overlap_clearance` hits against 0805/SOD-323 pads, KiCad's default roundrect shape for both footprint families, and spin-1 showed the same class with 9). **trapezoid/custom pads still use a conservative bounding-rectangle stand-in** — that remaining gap is the expected source of any first-run disagreement with KiCad DRC (net-ties, non-roundrect pad shapes), root-caused in writing per RULE 8.1, never suppressed. Pad transforms use KiCad's y-down rotation convention (SVW-0043; the y-up form evaluated every rotated footprint's pads at mirrored phantom positions). |
| **Via-in-pad** (`pcb-gate via-in-pad`) | RULE 10.2 (SVW-0082) | A same-net via inside a pad is legal copper, so ERC, DRC and Overlap all pass it while solder wicks down the barrel and off the joint. This checker fails any via whose drill or annulus overlaps a solderable land on a layer they share, naming ref, pad, net and coordinates. A land is any non-NPTH pad with outer copper and a mask opening on the same side. An intentional via, such as an exposed-pad thermal via, passes only when declared per pad in `pcb-capability.yml` `declared_vias_in_pads`; there is no automatic exemption. |
| **Polarity** (`pcb-gate polarity`) | PL19 / SVW-0034 Amendment 4 (SVW-239) | A part placed or soldered backwards passes every copper check. This step fails any polarized part with no silkscreen marker by its marked pad, outside the part body, on its own side: a pin-1 **dot** for ICs/FETs (`U`, `IC`, `Q`, ...), a cathode mark for diodes/LEDs, a `+` or dot by a polarized cap's + pad (`CP_`/tantalum/electrolytic footprints), a pin-1 mark for connectors, and also a `+` or dot by the non-ground pin of a two-pin power connector. A mark counts only if every vertex is nearer the marked pad than any other pad (so the stock SOT-23 triangle between pins 1 and 2 does not) and it is not wholly inside the Fab-outline body box. Non-polarized parts of a polarized class (a reversible USB-C receptacle) are declared in `pcb-capability.yml` `declared_polarity_exemptions` with a reason. A built-in canary strips one passing part's silk and must see it fail. The step also writes the **polarity sheet** PDF (board pages with each marked pad in red, plus a part/pin/net table), attached to every release as `<Board>-Polarity-<tag>.pdf`. |
| **Silk** (`pcb-gate silk`) | JLCDFM silkscreen items (#25) | KiCad DRC checks silk against exposed pads and the board edge, but not against holes, and nothing enforced `pcb-capability.yml`'s own silk minimums. This step **fails** any silk (lines, arcs, outlines, filled shapes, visible text boxes) over a drilled hole or a via's copper ring, or closer than the optional `silk_to_hole_mm` (JLCDFM grades this "Danger"; mh2-wifi-module v1.1.0 hit it three times after a green gate run, and this step finds the same three). Silk strokes or text thickness below `min_silk_line_width_mm` and text below `min_silk_text_height_mm` are printed as **warnings** and kept in `silk.json` (JLCDFM "Warning"; JLC prints KiCad's stock 0.12 mm silk). Text is tested as its box (about 0.8 × size per character, justification, rotation and line breaks applied). A built-in canary adds a half-width silk line across a hole and must see both findings. |
| **Footprints** (`pcb-gate footprints`) | PL20 / SVW-0034 Amendment 5 (SVW-307) | Nothing else checks that a footprint matches the real part: a hand-drawn land pattern with the wrong pitch or a mirrored pinout passes every copper check. Every footprint not taken **unchanged** from KiCad's stock library (a project library, an unknown nickname, or a stock footprint whose pads were edited on the board, found by comparing pads with the library file in the container) must prove its source: (1) its pads match the **JLC/EasyEDA footprint for the part's `LCSC` number**, fetched live from easyeda.com and fitted at 0/90/180/270° plus the best shift (same pad numbers; per pad, each centre inside the other pad, ≥50% overlap, and ≤¼ pad width off across the pad, so a wrong pitch fails while a different toe length passes); or (2) only when JLC publishes no footprint (or the part has no LCSC number), a `declared_footprint_sources` entry in `pcb-capability.yml` (footprint, datasheet URL, drawing number, reason). A reviewed mismatch passes only as a `declared_footprint_deviations` entry (ref, lcsc, reason), printed every run; stale declarations fail. Stock footprints with an LCSC number are compared as an **advisory** (printed, not failing). A fetch failure is a blocking skip. Built-in canary moves one pad of a verified part 1 mm and must see it fail. Known limit: a two-pad part whose pins are swapped is indistinguishable from the same part turned 180°; polarity markers and the JLC preview cover that case. |
| **Placement** (`pcb-gate placement`) | SVW-0034 Amendment 6 (svw-governance#357) | `footprints` fits the JLC footprint after the *best shift*, so a JLC library footprint whose **origin** is not ours passes there, yet JLC puts that origin at our CPL position and places the part off its pads (mh2-door-pcb spin 3 reorder, Q14/Q15 JSM2050 C2874710, 0.8 mm off, found in the preview after payment). For every JLC-placed part, JLC's footprint is laid over ours **with the origins together, no shift** (rotation picked by pad numbers), and every shared pad number must be ≥50% covered; pad numbers only one side has (merged drain tabs, mounting tabs) are not judged. A failure prints the distance and the **corrected CPL Mid X / Mid Y** (best copper overlap). `--bom <order BOM>` takes part numbers from the BOM being ordered, so a part changed at order time is checked too. No JLC footprint fails unless the footprint is in `declared_footprint_sources`. Reviewed exceptions: `declared_placement_offsets` (ref, lcsc, reason); stale ones fail. Canary: a passing part shifted 0.85 mm must fail. |
| **Stock** (`pcb-gate stock`) | SVW-0034 Amendment 6 (svw-governance#357) | Every LCSC number on the board (or `--bom`) is looked up by **exact number** in JLC's own parts search (the endpoint jlcpcb.com uses; no key, undocumented) and needs `stockCount` ≥ designators × `--boards` (default 10). Not found = may no longer be orderable = fail. Hand-entered or saved stock never counts. A part held in our JLC parts account (pre-ordered) needs a dated `declared_stock_exceptions` entry (lcsc, until, reason); expired or unused entries fail. Network failure after 4 tries is a blocking skip, never a pass. |
| **Board renders** (`kicad-cli pcb render`) | MH2-969 | Not a check, never fails the gate. Every run renders the board with all parts mounted (top, bottom, top isometric, bottom isometric PNGs) and uploads them as their own artifact `board-render-<Board>`; a release attaches them as `<tag>-render-<view>.png`. A part with no 3D model shows only its pads. |
| **CPL / BOM** (`pcb-gate cpl`) | SVW-0070 | Runs after the Gerber/drill export and before upload. Generates the JLCPCB assembly outputs (see below) and **fails the gate** unless (1) the BOM designator set equals the CPL designator set, (2) every CPL row (position, side, rotation) matches an **independent re-derivation** from the `.kicad_pcb` — a pure parse that shares no code with `kicad-cli pcb export pos` — within 0.01 mm / 0.1°, and (3) a built-in canary proves both comparisons can fail: a footprint moved 1 mm and a BOM row dropped, each in a throwaway copy, must each be detected (RULE 1.1). |

### JLCDFM coverage

JLCDFM (JLCPCB's DFM tool) has no API and runs only in a logged-in browser, so CI can't run it. Its checks are ported here instead, and one manual JLCDFM upload stays at order time as the final look (`pcb-prefab-review`). JLC doesn't publish JLCDFM's item list; the map below is built from JLCDFM reports on our boards and JLC's [capability sheet](https://jlcpcb.com/capabilities/pcb-capabilities).

| JLCDFM item | Where the gate checks it |
|---|---|
| Trace width, trace/pad spacing | DRC (`track_width`, `clearance`, floors armed by Arm) + Overlap |
| Annular ring, drill size, hole to hole | DRC (`annular_width`, `hole_size`, `hole_to_hole`) |
| Hole to copper, copper to board edge | DRC (`hole_clearance`, `copper_edge_clearance`) |
| Via in pad | Via-in-pad |
| Silk over pad, silk to board edge | DRC (`silk_over_copper`, `silk_edge_clearance`) |
| Silk to hole / silk over via | **Silk** (fails) |
| Silk line width, silk text height | **Silk** (warns) |
| Courtyard / part overlap | DRC (`courtyards_overlap`) |
| Bottom-side part rotation in the CPL | CPL per-side rotation overrides + JLC placement preview |
| Slot width (plated slots) | Not yet checked |
| Solder mask dam width | Not yet checked beyond DRC `solder_mask_bridge` |
| Part to board edge (assembly) | Not yet checked |
| Acid traps, copper slivers, necking | Manual review register (SVW-0034) |

### JLCPCB assembly outputs (SVW-0070)

For a fabricator-assembled board the order package is Gerber/drill zip + assembly BOM + CPL. On a gated push to the default branch the release carries, next to the zip, `<Board>-JlcCpl-<tag>.csv` and `<Board>-JlcBom-<tag>.csv` (plus `cpl-report.json`). No new required inputs; existing callers get them automatically. The existing DigiKey purchasing CSV is unchanged.

| Output / input | Detail |
|---|---|
| **CPL** `<Board>-JlcCpl-<tag>.csv` | `Designator,Mid X,Mid Y,Layer,Rotation` (`Layer` = `Top`/`Bottom`), from `kicad-cli pcb export pos --format csv --units mm --side both --exclude-dnp [--smd-only]`. Footprints with KiCad's *exclude from position files* attribute are omitted (kicad-cli honours it); footprints flagged *exclude from BOM* are omitted too, since JLCPCB rejects a CPL row with no BOM line. `Mid Y` is KiCad's y-**up** value (a footprint at y=110 in the `.kicad_pcb` is `Mid Y=-110`). |
| `cpl_include_tht` (workflow input, default `false`) | Default is SMD only (`--smd-only`); `true` includes through-hole footprints in both the CPL and the BOM. |
| **BOM** `<Board>-JlcBom-<tag>.csv` | `Comment,Designator,Footprint,LCSC Part #`, grouped by Value + Footprint + LCSC, designators comma-separated in one quoted cell, DNP excluded, same THT/SMD scope as the CPL. |
| `LCSC` symbol field (optional) | Add a field named exactly `LCSC` to a schematic symbol (e.g. `C25804`) and it lands in `LCSC Part #`. Rows without it are emitted with the cell blank; both files still release, and the release notes say "N of M assembly lines have no LCSC number" (a note, not a failure). |
| `pcb_gate/jlc_rotation_overrides.csv` | Columns `footprint_regex,side,degrees_offset,note`; `side` is `top` or `bottom` (a row without it is `top`), because JLC's correction for a mirrored bottom-side part differs from the top (#26). Applied to `Rotation` (wrapped to [0,360)) for parts on that side only; `re.search` against the footprint name without library prefix (anchor with `^…$` for an exact match); first match for the part's side wins. The gate **fails** a bottom-side assembled part whose package has a top row but no bottom row. **Empty by default and never filled from memory** — a row is added, via a gate PR, only when an actual JLCPCB placement preview shows a wrong orientation (see `pcb-prefab-review`). |

**One origin.** Gerbers, drill and CPL are all exported at the absolute board origin. Verified on KiCad 10.0.6 (SVW-0070): `kicad-cli` defaults all three to the absolute origin and ignores the board's `useauxorigin` plot setting; only an explicit flag (`--use-drill-file-origin` for Gerbers/pos, `--drill-origin plot` for drill) shifts any of them. The gate passes no origin flag to Gerbers or `pos` and `--drill-origin absolute` to drill, so a board with an aux/drill origin set still exports all three consistently.

**Bottom-side parts.** `kicad-cli pos` reports bottom-side footprints with their stored angle and un-negated X; the gate passes that through unchanged unless a `side=bottom` override row matches. Whether JLCPCB expects a different rotation for a given bottom-side package is exactly what the overrides file and the pre-order preview comparison are for.

### `connectivity.lock.json`

Generated, never hand-edited (RULE 16.1) — `pcb-gate netlist --project-dir <dir> --write`
regenerates it, review the diff, and commit it as part of the same change that altered
connectivity. Sourced from `kicad-cli sch export netlist --format kicadsexpr` (pinned;
switching formats is a deliberate, reviewed churn commit, never silent), reduced to
content that describes the design rather than the file — UUIDs, net codes, timestamps,
tool-version strings, and sheet/file paths are all dropped:

```json
{
  "schema": 1,
  "nets": [
    { "name": "GND", "nodes": ["C1.1", "C2.2", "U1.10", "U1.15"] }
  ],
  "components": [
    { "ref": "C1", "value": "100nF", "footprint": "Capacitor_SMD:C_0402_1005Metric",
      "mpn": "CL05B104KO5NNNC", "dnp": false }
  ]
}
```

Nets are sorted by name; nodes within a net and components by refdes are sorted
numeric-aware (`U1.2` before `U1.10`, `C2` before `C10`). `dnp` is read directly from
the schematic's symbol instances — KiCad's netlist exporter doesn't carry it in any
format. It ships inside the `fab-*` release package alongside the Gerbers (RULE 16.6),
so the connectivity that was verified is recoverable from the release itself.

**A skip is not a pass.** Every report distinguishes a benign skip (correctly
not applicable — e.g. a non-RF board with no keepout zone) from a *blocking*
skip (a check that couldn't run at all — e.g. a schematic that failed to
load for the parity canary). A report with zero checks performed prints
`INCONCLUSIVE` and exits non-zero, never `PASS` — a check that examined
nothing is not the same thing as a check that passed (SVW-0037 Defect 2/3).

Every `pcb-capability.yml` field and value is validated against the fab's
**current, dated** capability sheet (RULE 4.1) — assumed or copied numbers
are not capability.

Export (Gerbers + drill) and the GitHub Release only happen if every step
above passed (`if: success()`), on a push to the caller's default branch.
The release attaches every check's JSON report plus a DigiKey-importable BOM
CSV when the schematic has Manufacturer/MPN fields populated.

## Caller snippet

Add `.github/workflows/fab-gate.yml` to the board repo:

```yaml
name: Fab Gate

on:
  pull_request:
    paths: ["**/*.kicad_*"]
  push:
    branches: [main]
    paths: ["**/*.kicad_*"]

jobs:
  fab-gate:
    uses: gamename/pcb-fab-gate/.github/workflows/gate.yml@v1.2.0
    permissions:
      contents: write
    with:
      project_dir: hardware/YourBoardName
      id_prefix: SVW   # or GNI, HEL, BB, C2DS — matches this repo's governance tag
      keepout_zone_name: ANT_KEEPOUT   # comma-separated if your board names it something else, or has more than one
      rf_board: false                 # true fails (not skips) the gate when no matching keepout zone is found
```

**Optional hardware semver (`version_file`, `release_name`).** Set both to name
releases `<release_name>-vMAJOR.MINOR.PATCH` instead of `fab-<prefix>-NNNN-<sha>`.
The gate fails unless the file holds plain semver and the silkscreen prints the
same `vMAJOR.MINOR.PATCH` in board text, and a PR that changes `project_dir`
under an already released version fails until the file is bumped. Boards that
set neither keep the old name. Add the version file to the caller's `paths`.

**Releases are automatic (SVW-239).** Every merge to `main` that changes `pcb-gate/` or `gate.yml` is tagged
`vMAJOR.MINOR.PATCH` and released by `.github/workflows/release.yml`: `[ID-n] feat(...)` squash titles bump the
minor, `type!:` the major, anything else the patch. The same run moves `v1`. Never tag by hand; a missed release
is re-run with the workflow's "Run workflow" button.

**Tag policy — `v1` is a moving pointer, not a version.** It always points
at the latest `v1.x.y` release so existing callers keep getting non-breaking
fixes without a PR. That is exactly the property SVW-0037 exists to warn
about: a caller pinned to `@v1` gets a **behaviorally different** gate the
moment `v1` is retagged, with no commit in the caller's own repo to explain
why (this happened five times during the SVW-0036 rollout). **A caller that
wants reproducible gate behaviour pins a specific tag (`@v1.1.0`) or a
commit SHA, never `@v1` or `@main`.** `@main` remains categorically
forbidden regardless — cross-org callers cannot see this repo's commit
history, so a moving `main` would change every caller's gate with no tag at
all to even retag from.

`contents: write` is required even though the caller only reads its own
board files — reusable-workflow permissions are capped by the caller's
grant, and a caller stuck on `contents: read` will pass the gate and then
403 on the release job.

Each caller also needs a `pcb-capability.yml` in `project_dir`, written from
the fab's own current published capability sheet with a real retrieval date:

```yaml
fab: JLCPCB
retrieved: 2026-07-26          # date the capability sheet was read
source: https://...            # the page the numbers came from
stackup: JLC04161H-7628        # the code being ordered
constraints:
  min_track_width_mm: 0.127
  min_clearance_mm: 0.127
  min_annular_ring_mm: 0.13
  min_drill_mm: 0.2
  min_silk_line_width_mm: 0.153
  min_silk_text_height_mm: 1.0
  edge_clearance_mm: 0.3
declared_exclusions:           # optional; empty/omit if none — covers BOTH board drc_exclusions and schematic erc_exclusions (SVW-0043)
  - rule: unconnected_items
    reason: carrier-board DevKit GPIOs intentionally unconnected
declared_severity_downgrades:  # optional; empty/omit if none (SVW-0038 RULE 1.2)
  - check: footprint_type_mismatch
    severity: ignore
    reason: DevKit carrier footprints intentionally mismatched; see docs/<board>-notes.md
declared_vias_in_pads:         # optional; empty/omit if none (SVW-0082 RULE 10.2)
  - ref: U2
    pad: "17"                  # quoted: pad numbers are strings
    vias: 1                    # exact count, not a ceiling
    reason: exposed-pad ground via per the datasheet; plugged at the fab
```

Every DRC or ERC check whose severity is `ignore` must appear here with a real reason,
or `pcb-gate arm` fails (`undeclared_ignored_severity`) — a closed-world assertion, not
an enumerated list, so a check KiCad adds next release is covered the day it ships. A
placeholder reason (`TBD`, empty, etc.) fails just as loudly
(`placeholder_severity_downgrade_reason`) — the declaration is the review.

`declared_vias_in_pads` is the only way a via may sit in a solderable land, and
`pcb-gate via-in-pad` holds it to exactly what it says: more vias than `vias`
fail, fewer fail as stale (`stale_via_in_pad_declaration`), and a via on a
different net from the pad fails even when declared. Nothing is exempt by pad
size, name or net. RULE 10.2 still applies to a declared via: plug or tent it,
and record the treatment with the assembler (RULE 10.1).

## Running locally before pushing

```bash
pip install ./pcb-gate
pcb-gate arm --project-dir hardware/YourBoardName
pcb-gate canary --project-dir hardware/YourBoardName \
  --keepout-zone-name ANT_KEEPOUT     # needs kicad-cli on PATH
pcb-gate netlist --project-dir hardware/YourBoardName --write   # needs kicad-cli; regenerate + review + commit
pcb-gate netlist --project-dir hardware/YourBoardName           # verify only, no --write
pcb-gate keepout --project-dir hardware/YourBoardName \
  --keepout-zone-name ANT_KEEPOUT --rf-board
pcb-gate overlap --project-dir hardware/YourBoardName
pcb-gate via-in-pad --project-dir hardware/YourBoardName
pcb-gate cpl --project-dir hardware/YourBoardName --out-dir jlc   # needs kicad-cli; add --cpl-include-tht for THT
```

`--keepout-zone-name` accepts a comma-separated list and defaults to
`ANT_KEEPOUT`; pass whatever your board's rule area(s) are actually named.
`--rf-board` (accepted by `keepout` only) turns "no matching rule area
found" from a skip into a failure — set it for any board that is actually
RF.

Each subcommand prints what it checked and exits non-zero on any violation.
`canary`, `netlist`, and the zone-refill path in `keepout` shell out to
`kicad-cli`; run them inside the `kicad/kicad:10.0` container (or with KiCad
10 installed locally) to get the same result CI does.

## Development

```bash
pip install -e "./pcb-gate[test]"
cd pcb-gate && pytest
```

Tests use small synthetic `.kicad_pcb`/`.kicad_pro` fixtures (see
`pcb-gate/tests/conftest.py`), not real boards, and don't require
`kicad-cli` — tests that do skip gracefully when it's absent.

## What this repo is (and isn't)

This repo is a KiCad DRC harness: the `pcb-gate` Python package and the
reusable workflow. No board files, no schematics, no product information,
no credentials — publishing it leaks nothing.
