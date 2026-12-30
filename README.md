![lookback: compare compiler bugs across releases](assets/banner.png)

[![CI](https://github.com/dass-blood/lookback/actions/workflows/ci.yml/badge.svg)](https://github.com/dass-blood/lookback/actions/workflows/ci.yml)
[![Docs](https://img.shields.io/badge/docs-online-F1BB65)](https://dass-blood.github.io/lookback/)
[![Latest release](https://img.shields.io/github/v/release/dass-blood/lookback?display_name=tag)](https://github.com/dass-blood/lookback/releases/latest)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB)](pyproject.toml)
[![Blood 0.0.19-0.0.26](https://img.shields.io/badge/blood-0.0.19--0.0.26-555)](#what-was-measured)

# <img src="assets/icon.png" width="36" height="36" align="absmiddle" alt=""> lookback

Known bugs in [Blood](https://github.com/anomalyco/blood) releases, each with a small program that shows it, and a CLI that tells you which ones apply to the release you pin.

Blood ships a release almost every day, and some of its bugs are silent: the program compiles and returns the wrong value. The issue tracker says when a bug was reported and closed. It doesn't say which releases have it. lookback runs a repro on every release and records what happened.

[Documentation](https://dass-blood.github.io/lookback/) · [Contributing](CONTRIBUTING.md) · [Releases](https://github.com/dass-blood/lookback/releases)

```
$ lookback diff 0.0.25 0.0.26
Blood 0.0.25 -> 0.0.26

Fixed: 6
  LB-07622  critical  data-loss     sql.migrate deletes child rows in a SQLite table rebuild
  LB-05652  high      miscompile    `?` in a closure with an inferred return type raises instead of returning
  LB-06730  high      miscompile    Uppercase field shorthand in a pattern compares with a constant
  LB-07225  medium    regression    A match on an indexed view inside a loop is refused
  LB-08305  medium    regression    A closure called twice in the block of an @inline helper is refused
  LB-09133  medium    regression    A moved Vec edited through a helper and reassigned is refused

Introduced: 2
  LB-11251  medium    regression    A recursive call is refused when another branch inserts into a Vec
  LB-11252  medium    regression    Moving a generic value made by a call into a callback is refused

Still affected: 14
  ...
```

## GitHub Action

Check the Blood version pinned in your project on every pull request with [Lookback for Blood](https://github.com/marketplace/actions/lookback-for-blood) from the GitHub Marketplace. The action uses the database bundled with the tag and needs only Bash and Python 3.11+. It does not install Blood, run project code or require a token.

Save this as `.github/workflows/lookback.yml` to report advisories in the job summary.

```yaml
name: Blood advisory report
on: pull_request
permissions:
  contents: read
jobs:
  lookback:
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@v7
        with:
          persist-credentials: false
      - uses: dass-blood/lookback@v0.1.1
        id: blood
```

| Input | Default | What it does |
| --- | --- | --- |
| `path` | `.` | Check a project directory or source file. |
| `version` | project pin | Override the compiler version, for example `0.0.26`. |
| `fail-on` | report only | Fail at or above `low`, `medium`, `high` or `critical`. |
| `hits-only` | `false` | Limit threshold failures to advisories with source hints. |
| `ignore` | empty | Omit reviewed IDs separated by whitespace. |

To fail on high and critical source matches, replace the last step with this one.

```yaml
      - uses: dass-blood/lookback@v0.1.1
        id: blood
        with:
          fail-on: high
          hits-only: true
```

Source patterns can miss bugs. With a threshold, the check also fails if there is no measurement for the compiler, for a locked package that applies or for one of the advisories. Report-only mode warns about missing measurements. Update the action pin to pick up new advisories.

Use `${{ steps.blood.outputs.version }}` in later steps. The other outputs are `measured` (true or false for the compiler), `advisory-count`, `match-count` (advisories with source hints) and `failing-ids` (a JSON array). See the [action reference](https://dass-blood.github.io/lookback/reference/action/).

## Install

With Python 3.11 or newer. There are no other dependencies.

```sh
pip install blood-lookback                       # install it
uvx --from blood-lookback lookback list          # or run it once
```

On PyPI it is [`blood-lookback`](https://pypi.org/project/blood-lookback/). The package called `lookback` there is something else.

With Homebrew on macOS or Linux, or Scoop on Windows, no Python is needed:

```sh
brew install dass-blood/tap/lookback
```

```powershell
scoop bucket add dass-blood https://github.com/dass-blood/scoop-bucket
scoop install lookback
```

It also runs from a checkout, without installing anything:

```sh
git clone https://github.com/dass-blood/lookback
lookback/bin/lookback list
```

On Windows that is `python lookback\bin\lookback list`.

Without Python, take the archive for your system from the [releases page](https://github.com/dass-blood/lookback/releases). It brings its own Python. Unpack it anywhere and run `bin/lookback`, or `bin\lookback.cmd` on Windows. There are archives for Linux, macOS and Windows, each for x86_64 and arm64, and `SHA256SUMS.txt` has their checksums. The macOS ones are not notarized. If macOS blocks a download from the browser, run `xattr -dr com.apple.quarantine` on the unpacked folder.

lookback is written in Python so that it doesn't depend on the compiler it checks.

For a coding agent, `npx skills add dass-blood/lookback` installs [`skills/lookback/SKILL.md`](skills/lookback/SKILL.md), a one-page reference for the commands, the CI flags and the limits.

## Commands

### check

```sh
lookback check                    # the project in this folder
lookback check path/to/project
lookback check --version 0.0.25   # no project needed
```

The release comes from `toolchain:` in `workspace.blood` or `package.blood`. Without a pin, it comes from the release tag of Blood's own packages in `package.lock`. For each advisory that applies you get the severity, the issue, a workaround, and the release that fixes it if there is one.

Bugs in packages such as `sql` or `diff` are listed only if the project uses the package, and are looked up by the release the lock file has for it. If the lock has a branch or a commit there instead of a release, `check` says so and uses the results of the compiler's release.

`check` also looks for code that resembles the bug, for the advisories that have a pattern:

```
LB-00917  critical  miscompile  A later mut argument changes an earlier argument
  https://github.com/anomalyco/blood/issues/917 (open)
  workaround: Compute the nested call or the earlier argument into a `let` first.
  hint: src/app.blood:2: `v` is passed, then changed by a later argument (harmless if its type is Copy)
```

These are hints. They match tokens and know nothing about types, so they can be wrong, and no hint does not mean the code is safe.

| Option | |
|---|---|
| `--fail-on LEVEL` | exit 1 if an advisory is `low`, `medium`, `high`, `critical` or worse |
| `--hits-only` | with `--fail-on`, count only advisories that have a hint |
| `--ignore ID` | leave an advisory out, repeatable |
| `--max-hints N` | print at most N hints per advisory, 5 by default |
| `--json` | machine-readable output, also for the other commands |

Every measured release has at least one critical advisory, so plain `--fail-on critical` always fails today. In CI, use `--hits-only`, or `--ignore` what you have looked at.

Exit codes: 0 fine, 1 `--fail-on` matched, 2 error. With `--fail-on`, a release that has no measurements is an error, not a pass. So is a release with no result for one of the advisories that apply, and a `sql` or `diff` that is locked to an unmeasured release or to no release at all.

### diff

`lookback diff 0.0.23 0.0.25` shows what an upgrade fixes, what stays broken and what it breaks.

### list

`lookback list` prints the whole matrix. `--class` takes `miscompile`, `data-loss`, `sim` or `regression`.

### verify

```sh
lookback verify                          # blood from PATH
lookback verify --blood ~/blood-0.0.24/blood --blood ~/blood-0.0.25/blood
lookback verify --blood ./new/blood --update
```

Runs every repro and compares the result with the matrix. It exits 1 if they differ. `--update` writes the results, which is how a new release is added. It refuses to mix platforms, so the matrix here only takes results from Linux x86_64. It also refuses to mix binaries: if the file is not the one a release was recorded with, the update has to cover every repro, without `--only` and `--offline`. And it records nothing if no repro gave an answer. A repro that gives no answer any more, although it did on the release before, is reported and makes the exit code 1, with `--update` too.

Repros see only the environment variables that Blood needs, such as `PATH`, `HOME` and the proxy settings, and no tokens. That is not a sandbox.

One release takes about 15 seconds on a 12-thread desktop once Blood's packages are in its cache. `--offline` skips the two repros that download packages.

## What was measured

30 advisories on eight releases, 0.0.19 to 0.0.26, on 2026-12-29. All runs used the official `linux-x86_64` binaries. Their SHA-256 is in [`advisories/matrix.json`](advisories/matrix.json), next to the evidence for each result.

```
                                    19  20  21  22  23  24  25  26
LB-00917  critical  miscompile       X   X   X   X   X   X   X   X  A later mut argument changes an earlier argument
LB-01982  critical  miscompile       X   X   X   X  ok  ok  ok  ok  mut on an if or match argument writes to a copy
LB-02695  medium    sim              X   X   X   X  ok  ok  ok  ok  SimNet drop_one_in cuts holes in TCP streams
LB-04410  critical  miscompile       X   X   X   X  ok  ok  ok  ok  The block after `if x is .A { }` is skipped
LB-05180  high      miscompile       X   X   X   X   X   X   X   X  Comparison operators ignore a custom Eq or Ord on a refined type
LB-05233  high      data-loss        X   X   X   X   X  ok  ok  ok  merge_lines_3way applies an edit made on both sides twice
LB-05243  critical  data-loss        X   X   X   X   X  ok  ok  ok  Prints go into the first opened file when stdout is closed
LB-05418  medium    regression       -   -   -   -   X   X   X   X  An owned generic result through a closure wrapper is refused
LB-05452  critical  miscompile       X   X   X   X   X   X   X   X  `?` skips an enclosing catch in functions that return Result
LB-05652  high      miscompile       X   X   X   X   X   X   X  ok  `?` in a closure with an inferred return type raises instead of returning
LB-05942  high      miscompile       X   X   X   X   X  ok  ok  ok  Inclusive slices compute hi + 1 in the index type
LB-05944  medium    miscompile       X   X   X   X   X  ok  ok  ok  `.len` on an indexed fixed array skips the bounds check
LB-06730  high      miscompile       X   X   X   X   X   X   X  ok  Uppercase field shorthand in a pattern compares with a constant
LB-06929  high      miscompile       X   X   X   X   X   X   X   X  A write through a second name of a value is lost
LB-07225  medium    regression       -   -   -   -   X   X   X  ok  A match on an indexed view inside a loop is refused
LB-07622  critical  data-loss        X   X   X   X   X   X   X  ok  sql.migrate deletes child rows in a SQLite table rebuild
LB-08021  medium    regression       -   -   -   -   -   X  ok  ok  A `?` temporary in a loop is refused when the callee stores it twice
LB-08305  medium    regression       -   -   -   -   -   X   X  ok  A closure called twice in the block of an @inline helper is refused
LB-08418  medium    regression       -   -   -   -   -   X   X   X  Reading a field of `option ?? Default {}` is refused
LB-09078  high      miscompile       X   X   X   X   X   X   X   X  A closure passed to an @inline function can fail through a callback that cannot
LB-09133  medium    regression       -   -   -   -   -   X   X  ok  A moved Vec edited through a helper and reassigned is refused
LB-09449  medium    miscompile       X   X   X   X   X   X   X   X  `assert!(x)` checks the opposite of x
LB-09972  medium    sim              X   X   X   X   X   X   X   X  SimNet recv on a blocking socket fails instead of waiting
LB-09973  medium    sim              X   X   X   X   X   X   X   X  A healed SimNet partition leaves a hole in a TCP stream
LB-09975  medium    sim              X   X   X   X   X   X   X   X  SimNet refuses recv on a bound UDP socket
LB-10058  medium    sim              X   X   X   X   X   X   X   X  SimFs runs out of staging file names after 64 crashes
LB-10059  low       sim              X   X   X   X   X   X   X   X  MemFs and SimFs report Invalid where the host reports EBADF
LB-10790  medium    sim              X   X   X   X   X   X   X   X  SimFs never loses an unsynced copy_file
LB-11251  medium    regression       ?   ?   ?   ?   ?   -   -   X  A recursive call is refused when another branch inserts into a Vec
LB-11252  medium    regression       -   -   -   -   -   -   -   X  Moving a generic value made by a call into a callback is refused

Columns are Blood 0.0.x. X affected, ok fixed, - not affected yet, ? not measurable
```

LB-11251 has no result before 0.0.24. Its repro needs a recursive generic type, and those did not build until then ([#700](https://github.com/anomalyco/blood/issues/700)).

LB-05652 counts as fixed because 0.0.26 refuses the program instead of compiling it to the wrong thing. The issue is still open, since upstream wants the program to be accepted.

What this doesn't cover:

- **Other platforms.** macOS, Windows, arm64 and wasm32 were not run. Several upstream miscompiles exist only there and are not in the database.
- **Release builds.** Repros run with plain `blood test`, which builds with `-O0`. The one exception is LB-05243, a program built with `blood build`. A single run of the first 27 advisories with `--release` on 0.0.25 gave the same results, but the matrix doesn't record it.
- **All bugs.** This is a selection of upstream issues that could be reduced to one file. A release with no advisories would not be a release with no bugs.
- **Upstream state.** Whether an issue is open or closed was copied on 2026-12-29. "Closed upstream, not fixed in a measured release" means the fix is on Blood's `dev` branch and no release has it yet.

An issue that doesn't reproduce is left out. #5454 (`copy_file` on `/proc` writes an empty file) was tried and passed on all seven releases up to 0.0.25 on this machine's kernel, so it isn't listed. Issues left out this way are in [`advisories/triaged.json`](advisories/triaged.json).

Severity is a judgement made here, not upstream's label. Critical and high are silent wrong results and lost data, by how ordinary the code is that triggers them. A missing check, valid code the compiler refuses, and simulator behaviour that differs from the real system are medium or low.

## Adding an advisory

[CONTRIBUTING.md](CONTRIBUTING.md) goes through it step by step. In short:

Each one is a folder, `advisories/LB-<issue number in five digits>/`:

- `advisory.toml` has the title, class, severity, summary and workaround.
- `repro.blood` has tests for the correct behaviour. Names starting with `control: ` must pass on every release and show that the repro itself works there. If one doesn't, the result is `untestable`. Names starting with `bug: ` fail while the bug exists. `trap CODE: ` is for a trap that should happen and doesn't.
- `package.blood` is only needed if the repro uses packages. If a later release needs another one, `package-X.Y.Z.blood` replaces it from X.Y.Z on.

Some bugs are fixed by refusing the program, and some bugs are a wrong refusal. `fixed_refusals` and `affected_refusals` name the diagnostic codes for these. Any other refusal is `untestable`, so a syntax change in a later release doesn't pass for a fix.

Then run `lookback verify --only LB-... --update` with each release and check in the matrix.

### Triage

`scripts/triage.py` helps to keep the database current. It reads GitHub and never writes to it. The token comes from `GITHUB_TOKEN`, `GH_TOKEN` or `gh auth token`. It also works without one, at GitHub's lower rate limit.

```sh
scripts/triage.py scan --since 2026-12-29    # new upstream issues that could become advisories
scripts/triage.py scaffold ISSUE --dry-run   # print a draft, without the flag it is written
scripts/triage.py ignore 5454 "why"          # leave an issue out of scan from now on
scripts/triage.py sync                       # upstream_state and fix_pr that changed, --write updates them
scripts/triage.py releases                   # releases that are not in the matrix
scripts/triage.py releases --measure --update
```

- `scan` goes by labels and titles. It lists issues with Blood code first, and those that seem limited to another platform last. `--class`, `--state` and `--limit` narrow it down.
- `scaffold` fills in what the issue says and copies its first Blood snippet. The class, severity and summary are guesses, and what is left to write is marked `TODO`. `--blood PATH` also runs the draft. That is code from the issue, so read it with `--dry-run` first, which never runs anything.
- `sync` exits 1 if something changed and `--write` was not given.
- `releases --measure` downloads the official `linux-x86_64` archives to a temporary folder, about 150 MB each, checks them against `SHA256SUMS.txt` of the release and runs `lookback verify` with them. After adding an advisory, `--only LB-... --measure --update` measures it on every release.

All of them except `scaffold` take `--json`.

## Tests

```sh
python3 -m unittest
```

One test runs every repro on a real toolchain and compares it with the matrix. It uses `blood` from `PATH`, or the binaries in `LOOKBACK_BLOOD` (separated by colons, or by semicolons on Windows), and is skipped if there is none. `LOOKBACK_OFFLINE=1` skips the package repros.

## License

MIT
