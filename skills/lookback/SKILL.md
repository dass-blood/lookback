---
name: lookback
description: List the known Blood compiler bugs that affect a release, and compare two releases. Use when choosing or bumping the Blood version a project pins, when Blood code compiles but gives a wrong result or is refused for no clear reason, or when adding that check to CI.
---

# lookback

Known bugs in Blood releases, each with a repro that was run on every release, and a CLI that reports which ones apply to a project's pinned version. `check`, `diff`, `list` and the GitHub Action need Python 3.11+ only (no Blood compiler). `verify` runs Blood binaries.

## Install

`lookback` is not on PyPI (the package named `lookback` on PyPI is unrelated). Run or install from GitHub:

```sh
uvx --from git+https://github.com/dass-blood/lookback lookback check
pip install git+https://github.com/dass-blood/lookback
```

Or run `bin/lookback` from a git clone, or unpack a self-contained release archive from `https://github.com/dass-blood/lookback/releases`.

## Checking a project and comparing releases

```sh
lookback check --json > lb.json              # add --version X.Y.Z if the project has no pin
lookback diff 0.0.25 0.0.26                  # fixes, introduced regressions, still affected
lookback list --class miscompile             # full measured matrix (miscompile | data-loss | sim | regression)
```

`lookback check --help` lists all flags. `--version X.Y.Z` overrides the compiler pin while still discovering the project's locked packages and scanning its `.blood` files.

### Interpreting `check` output

Exit codes: `0` when `--fail-on` is not set or nothing matched the threshold, `1` when `--fail-on` matched, `2` on error (missing pin without `--version`, unknown `--ignore` ID, or an unmeasured compiler or relevant locked package when `--fail-on` is set).

Report-only exit `0` does **not** mean the project is clean. Always inspect `measured`, `unmeasured_packages` and the advisory rows:

```sh
jq '{version, measured, unmeasured_packages}' lb.json
jq '.advisories[] | select((.hints | length > 0) or ((.severity | IN("critical", "high")) and (.has_detector | not)))
    | {id, severity, summary, workaround, fixed_in, hints}' lb.json
```

1. If `measured` is `false`, the database has no measurements for that release (so `advisories` is empty, not clean).
2. For each advisory with `hints`, inspect the cited file and line to confirm it matches `summary` (hints are token-level heuristics, not type-checked proofs).
3. For critical or high advisories with `has_detector: false`, check the codebase manually against `summary` (only a subset of advisories have detectors; package bugs such as `LB-07622` do not).
4. Apply the listed `workaround`, or run `lookback diff OLD NEW` and read the `Introduced` section before upgrading.

### CI and GitHub Action

Every measured release currently has at least one critical advisory, so bare `--fail-on critical` fails on every release.

- Recommended gate: `--fail-on high` with `--ignore LB-XXXXX` for each reviewed ID.
- `--hits-only` restricts threshold failures to advisories with source hints, which silently skips every advisory that has no detector (including critical data-loss bugs without patterns). Use it only when you are deliberately gating on pattern hits alone.

```yaml
- uses: actions/checkout@v7
  with:
    persist-credentials: false
- uses: dass-blood/lookback@v0.1.0
  id: blood
  with:
    fail-on: high
    ignore: LB-00917 LB-05452
```

Other Action inputs: `path` (default `.`), `version`, `hits-only` (`false`). Outputs: `version`, `measured`, `advisory-count`, `match-count`, `failing-ids` (published on exit `0` and `1`; exit `2` fails without outputs). The action tag pins the advisory snapshot.

## Version resolution and scanning

- Searches upward for `workspace.blood`, then `package.blood`, reads `toolchain:`, and falls back to a single distinct official `anomalyco/blood` release tag in `package.lock`.
- Package advisories (such as `sql` or `diff`) appear only when the project depends on that package, matched against its locked version.
- Source scanning skips manifests, `.git`, `.blood`, `node_modules`, `target` and files over 2 MB. `--max-hints` (default 5) limits text output only; JSON includes every hint.

## Maintaining advisories

In a writable checkout of `dass-blood/lookback`, run `bin/lookback verify --blood /path/to/blood --update` (using `bin/lookback`, not an installed console script, so it updates the checkout's `advisories/matrix.json`). `--jobs` defaults to half the available CPUs (1 to 6); `--offline` skips the two network repros. See `CONTRIBUTING.md` for adding advisories and using `scripts/triage.py`.

## Limits

- Measurements cover official `linux-x86_64` binaries under `blood test` (`-O0`, except `LB-05243`). Bugs specific to macOS, Windows, arm64, wasm32 or `--release` are not measured.
- A release with no listed advisories is not a release with no bugs; the database covers upstream issues that reduce to a self-contained repro.
- `verify --update` refuses to mix host platforms into the Linux x86_64 matrix.
