# Contributing

The most useful contribution is a bug in a Blood release that isn't in the database yet. Fixes to the CLI, better source patterns and corrections to existing advisories are welcome too.

If you found a bug and don't want to write the advisory, [open an issue](https://github.com/dass-blood/lookback/issues/new?template=new_advisory.yml) with the code that shows it.

## Setup

You need Python 3.11 or newer, and a `blood` binary to run repros. There is nothing to install.

```sh
git clone https://github.com/dass-blood/lookback
cd lookback
bin/lookback list
python3 -m unittest
```

On Windows, use `python bin\lookback` where this page says `bin/lookback`.

## Adding an advisory

A bug qualifies if:

- it has an issue in [anomalyco/blood](https://github.com/anomalyco/blood/issues). The advisory ID comes from it.
- it's a `miscompile`, `data-loss`, `sim` (the simulator behaves differently from the real system) or `regression` (valid code that an earlier release accepted).
- it shows on `linux-x86_64` in at least one release from 0.0.19 on. The matrix is measured there.

### 1. Create the folder

The name is `LB-` and the issue number in five digits, so issue 917 is `advisories/LB-00917/`. You can write the files by hand or start from a draft:

```sh
scripts/triage.py scaffold 917
```

The draft copies the first Blood snippet of the issue. The class, severity and summary in it are guesses, and it marks what is left to do with `TODO`.

### 2. Write `advisory.toml`

```toml
id = "LB-00917"
title = "A later mut argument changes an earlier argument"
class = "miscompile"
severity = "critical"
issue = 917
upstream_state = "open"
summary = "What goes wrong, and when. One or two sentences."
workaround = "What to write instead."

[repro]
fixed_refusals = ["live_view"]
affected_refusals = []
```

| Key | |
|---|---|
| `title` | what happens, not what should happen |
| `severity` | `critical` and `high` are silent wrong results and lost data, by how ordinary the code is that triggers them. The rest is `medium` or `low` |
| `upstream_state` | `open` or `closed`, as on GitHub |
| `fix_pr` | the pull request that fixed it, if there is one |
| `package` | the Blood package that has the bug, for example `sql`. Leave it out for the compiler and `std` |
| `detector` | `true` if `lookback/detect.py` has a pattern for it |
| `repro.network` | `true` if the repro downloads packages. Needed together with `package` |
| `repro.fixed_refusals` | diagnostic codes that mean the bug was fixed by refusing the program |
| `repro.affected_refusals` | diagnostic codes that are the bug, for code that is refused by mistake |

Unknown keys are an error.

### 3. Write `repro.blood`

Keep it to one file, as small as you can get it.

```blood
namespace repro

fn both(a: Vec<u64>, n: u64) -> u64 { a.len() + n }

test "control: separate statements" { .. }

test "bug: the first argument keeps its value" { .. }
```

- The first line is `namespace repro`.
- `control: ` tests are the closest code that works. They should pass on every release. Where one fails, the result is `untestable`, because then the repro itself doesn't work there.
- `bug: ` tests assert the correct behaviour, so they fail while the bug exists.
- `trap CODE: ` tests are for a trap that should happen and doesn't.

A repro that uses packages also needs a `package.blood`. [LB-05233](advisories/LB-05233) is an example. If a release changed the manifest format, a `package-X.Y.Z.blood` next to it is used from X.Y.Z on, like in [LB-07622](advisories/LB-07622). [LB-05243](advisories/LB-05243) shows `closed_stdout`, for a bug that needs a program instead of tests.

### 4. Run it

Try it on one release:

```sh
bin/lookback verify --only LB-00917 --blood path/to/blood
```

Every line is the outcome and the evidence for it. `ok` means the bug isn't there. If you get `untestable`, the evidence says which control failed or which diagnostic wasn't expected.

Then measure every release and write the matrix. On Linux x86_64 this downloads what is needed, about 150 MB per release:

```sh
scripts/triage.py releases --only LB-00917 --measure --update
```

Or use binaries you already have. Repeat `--blood` for each:

```sh
bin/lookback verify --only LB-00917 --blood ~/blood-0.0.24/blood --blood ~/blood-0.0.25/blood --update
```

If a release was recorded with another binary than yours, `--update` refuses `--only`. Use the official binary, or measure all advisories.

If `verify` says `newly untestable`, the repro worked on the release before and doesn't on this one. Adapt it instead of recording that.

Don't edit `advisories/matrix.json` by hand. If you can't run Linux x86_64, open the pull request without the matrix and say so. The `Tests` checks stay red until it's measured.

### 5. Add a pattern, if one makes sense

`lookback check` can point at code that looks like the bug. The patterns are in `lookback/detect.py` and match tokens, not types. Only add one if it is right most of the time. It needs `detector = true` in the advisory, its line numbers in `LINES` in `tests/test_detect.py`, and a test with code that must not match.

## Tests

```sh
python3 -m unittest                       # everything
python3 -m unittest tests.test_database   # only the advisories and the matrix
uvx ruff check .                          # what CI runs as lint
```

`tests.test_verify` runs every repro if it finds a toolchain, which takes a while. It uses `blood` from `PATH`, or the binaries in `LOOKBACK_BLOOD`, separated by colons (semicolons on Windows). `LOOKBACK_OFFLINE=1` leaves out the repros that download packages.

CI runs the tests on Linux, macOS and Windows, on x86_64 and arm64, and the repros on Linux x86_64 with the newest measured release. Code has to run on Python 3.11 with nothing but the standard library.

## Pull requests

One advisory or one change per pull request. Before you open it:

- [ ] `python3 -m unittest` passes
- [ ] `uvx ruff check .` is clean
- [ ] for an advisory: the matrix has a result for every release, and at least one is `affected`
- [ ] for an advisory: every control passes on every release where the result isn't `untestable`
- [ ] for a change to the output or the options: README.md says the same

If an issue turns out not to reproduce, that's worth recording too: `scripts/triage.py ignore 5454 "why"`.

## Releasing

For maintainers. Set `__version__` in `lookback/__init__.py`, commit, then tag that commit:

```sh
git tag vX.Y.Z
git push origin vX.Y.Z
```

The release workflow refuses a tag that doesn't match `__version__`. It builds the wheel, the sdist and the six archives, tests each archive on its own platform and publishes them. Started by hand on a branch, it does all of that except publishing.
