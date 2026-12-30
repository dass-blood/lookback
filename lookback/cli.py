import argparse
import datetime
import json
import os
import sys
from pathlib import Path

from . import __version__, db, detect, project, verify

OK, FOUND, ERROR = 0, 1, 2
INTERRUPTED = 130


class Failure(Exception):
    pass


def _emit(data):
    print(json.dumps({"schema": 1, **data}, indent=2))


def _tag(advisory):
    return f"{advisory.id}  {advisory.severity:<8}  {advisory.cls}"


def positive(text):
    if not text.isascii() or not text.isdigit() or int(text) == 0:
        raise argparse.ArgumentTypeError(f"not a positive number: {text}")
    return int(text)


def _measured(matrix, version):
    try:
        db.version_key(version)
    except ValueError as e:
        raise Failure(str(e)) from None
    return version in matrix.data["releases"]


def _require_measured(matrix, version):
    if not _measured(matrix, version):
        raise Failure(f"no measurements for Blood {version} (have {', '.join(matrix.releases)}). "
                      "Run `lookback verify --update` with that release first.")


# check

def _concerning(advisories, matrix, version, found):
    """(advisory, release that counts, note) for every advisory about something the project uses."""
    for a in advisories:
        release, note = version, None
        if a.package:
            if found and a.package not in found.packages:
                continue
            locked = found.packages.get(a.package) if found else None
            if locked and locked in matrix.data["releases"]:
                release = locked
            elif locked:
                note = f"`{a.package}` is locked to {locked}, which has no measurements"
            elif found and a.package in found.unresolved:
                note = f"`{a.package}` is locked to {_pin(found.unresolved[a.package])}, which is not a release"
            if not found:
                note = f"applies if you use the `{a.package}` package"
        yield a, release, note


def _pin(ref):
    return ref or "an unknown commit"


def cmd_check(args, advisories, matrix):
    if args.path and not Path(args.path).exists():
        raise Failure(f"{args.path}: no such file or directory")
    root = project.find_root(args.path or ".")
    found = project.load(root) if root else None
    version = args.version or (found.version if found else None)
    origin = "--version" if args.version else (found.version_from if found else None)
    if not version:
        where = f"{root} does not pin a toolchain" if root else "no workspace.blood or package.blood found"
        raise Failure(f"{where}. Pass --version X.Y.Z.")
    known = _measured(matrix, version)
    if not known and args.fail_on:
        _require_measured(matrix, version)

    unknown_ids = set(args.ignore) - {a.id for a in advisories}
    if unknown_ids:
        raise Failure(f"--ignore: no such advisory: {', '.join(sorted(unknown_ids))}")
    advisories = [a for a in advisories if a.id not in args.ignore]
    # The compiler's release stands in for these, which is a guess.
    names = sorted({a.package for a in advisories if a.package}) if found else []
    guessed = {name: found.packages[name] for name in names
               if found.packages.get(name) and found.packages[name] not in matrix.data["releases"]}
    unresolved = {name: found.unresolved[name] for name in names if name in found.unresolved}
    if guessed and args.fail_on:
        raise Failure("no measurements for " + ", ".join(f"`{name}` {v}" for name, v in guessed.items())
                      + " in package.lock. Lock a measured release, or --ignore the advisories of the package.")
    if unresolved and args.fail_on:
        raise Failure("cannot tell the release of " + ", ".join(f"`{name}` ({_pin(v)})" for name, v in unresolved.items())
                      + " in package.lock. Lock a measured release, or --ignore the advisories of the package.")
    concerning = list(_concerning(advisories, matrix, version, found))
    # A release can be in the matrix with results for some advisories only.
    missing = {a.id: release for a, release, _ in concerning
               if release in matrix.data["releases"] and matrix.missing([a.id], release)}
    if missing and args.fail_on:
        raise Failure("not measured: " + _on_releases(missing)
                      + ". Run `lookback verify --update` with that release, or --ignore them.")
    untestable = {a.id: release for a, release, _ in concerning if matrix.status(a.id, release) == "untestable"}
    rows = [row for row in concerning if matrix.status(row[0].id, row[1]) == "affected"]
    scan = args.path or root
    sources = project.read_sources(scan) if scan and rows else []
    rows = [(a, release, note, detect.run(a.id, sources)) for a, release, note in rows]
    rows.sort(key=lambda r: (not r[3], -db.SEVERITIES.index(r[0].severity), r[0].issue))

    failing = []
    if args.fail_on:
        floor = db.SEVERITIES.index(args.fail_on)
        failing = [a.id for a, _, _, hits in rows
                   if db.SEVERITIES.index(a.severity) >= floor and (hits or not args.hits_only)]

    if args.json:
        _emit({
            "version": version, "version_from": origin, "measured": known,
            "files_scanned": len(sources),
            "advisories": [
                {**a.as_json(), "measured_on": release, "note": note,
                 "evidence": matrix.entry(a.id, release)["evidence"],
                 "fixed_in": matrix.fixed_in(a.id, release),
                 "has_detector": a.detector,
                 "hints": [vars(h) for h in hits]}
                for a, release, note, hits in rows
            ],
            "untestable": list(untestable), "missing": sorted(missing), "unmeasured_packages": guessed,
            "unresolved_packages": unresolved, "failing": failing,
        })
        return FOUND if failing else OK

    print(f"Blood {version} (from {origin})")
    if not known:
        print(f"No measurements for this release. Measured: {', '.join(matrix.releases)}.")
    if known or rows:
        print(f"{len(rows)} advisories apply{'' if known else ' to locked packages'}, "
              f"{sum(bool(r[3]) for r in rows)} with a matching pattern in {len(sources)} files.")
    for a, release, note, hits in rows:
        print(f"\n{_tag(a)}  {a.title}")
        print(f"  {a.url} ({_upstream(a, matrix.fixed_in(a.id, release))})")
        if release != version:
            print(f"  measured on the locked package release, {release}")
        if note:
            print(f"  {note}")
        print(f"  workaround: {a.workaround}")
        for h in hits[:args.max_hints]:
            print(f"  hint: {h.path}:{h.line}: {h.note}")
        if len(hits) > args.max_hints:
            print(f"  hint: {len(hits) - args.max_hints} more")
    if any(r[3] for r in rows):
        print("\nHints come from token patterns. They can be wrong, and no hint does not mean safe.")
    instead = f" Used the results of {version} instead." if known else ""
    for name, locked in guessed.items():
        print(f"\nNo measurements for `{name}` {locked} from package.lock.{instead}")
    for name, ref in unresolved.items():
        print(f"\nCannot tell the release of `{name}` from package.lock, it is locked to {_pin(ref)}.{instead}")
    if missing:
        print(f"\nNot measured: {_on_releases(missing)}")
    if untestable:
        print(f"\nCould not be measured: {_on_releases(untestable)}")
    if failing:
        print(f"\nfailing (--fail-on {args.fail_on}): {', '.join(failing)}")
    return FOUND if failing else OK


def _on_releases(found):
    """`LB-1, LB-2 on 0.0.25` for {advisory id: release}."""
    return "; ".join(f"{', '.join(i for i, v in found.items() if v == release)} on {release}"
                     for release in sorted(set(found.values()), key=db.version_key))


def _upstream(advisory, fixed_in):
    if fixed_in:
        return f"fixed in {fixed_in}"
    if advisory.upstream_state == "closed":
        return "closed upstream, not fixed in a measured release"
    return "open"


# diff

def cmd_diff(args, advisories, matrix):
    old, new = args.old.removeprefix("v"), args.new.removeprefix("v")
    _require_measured(matrix, old)
    _require_measured(matrix, new)
    groups = {"fixes": [], "remains": [], "introduces": [], "unknown": []}
    for a in advisories:
        before, after = matrix.status(a.id, old), matrix.status(a.id, new)
        if None in (before, after) or "untestable" in (before, after):
            groups["unknown"].append(a)
        elif before == "affected":
            groups["remains" if after == "affected" else "fixes"].append(a)
        elif after == "affected":
            groups["introduces"].append(a)
    if args.json:
        _emit({"from": old, "to": new, **{
            name: [{**a.as_json(), "from_status": matrix.status(a.id, old),
                    "to_status": matrix.status(a.id, new)} for a in found]
            for name, found in groups.items()}})
        return OK
    titles = {
        "fixes": "Fixed", "introduces": "Introduced", "remains": "Still affected",
        "unknown": "Not comparable (not measurable on one side)",
    }
    print(f"Blood {old} -> {new}")
    for name, title in titles.items():
        found = sorted(groups[name], key=lambda a: (-db.SEVERITIES.index(a.severity), a.issue))
        print(f"\n{title}: {len(found)}")
        for a in found:
            extra = ""
            if name == "unknown":
                extra = f" ({old}: {matrix.status(a.id, old)}, {new}: {matrix.status(a.id, new)})"
            print(f"  {_tag(a):<32}  {a.title}{extra}")
    return OK


# verify

def cmd_verify(args, advisories, matrix):
    known = [a.id for a in advisories]
    if args.only:
        missing = set(args.only) - {a.id for a in advisories}
        if missing:
            raise Failure(f"--only: no such advisory: {', '.join(sorted(missing))}")
        advisories = [a for a in advisories if a.id in args.only]
    skipped = [a.id for a in advisories if args.offline and a.network]
    advisories = [a for a in advisories if a.id not in skipped]
    if args.update and not advisories:
        raise Failure(f"--update: nothing to measure, --offline skips {', '.join(skipped)}")
    binaries = {}
    for path in args.blood or [None]:
        blood = verify.find_blood(path)
        version, info = verify.release_info(blood)
        if version in {v for v, _ in binaries.values()}:
            raise Failure(f"two binaries say they are Blood {version}")
        binaries[blood] = version, info
    if args.update:
        measured_on = {r["platform"] for r in matrix.data["releases"].values()}
        for _, info in binaries.values():
            if measured_on - {info["platform"]}:
                raise Failure(f"--update: the matrix was measured on {', '.join(sorted(measured_on))}, "
                              f"this is {info['platform']}")
        for version, info in binaries.values():
            left = matrix.left_from_another_binary(version, info, {a.id for a in advisories})
            if left:
                raise Failure(f"--update: this is not the binary Blood {version} was recorded with, and "
                              f"{', '.join(left)} would keep the old results. Run it without --only and --offline.")
    results = verify.run_all(advisories, {blood: version for blood, (version, _) in binaries.items()}, args.jobs)
    if args.update:
        for blood, (version, _) in binaries.items():
            if version not in matrix.data["releases"] and all(r[0] == "untestable" for r in results[blood].values()):
                raise Failure(f"--update: no repro gave an answer on Blood {version}, so it was not recorded")

    reports, mismatches, lost = [], 0, {}
    for blood, (version, info) in sorted(binaries.items(), key=lambda b: db.version_key(b[1][0])):
        recorded = matrix.data["releases"].get(version)
        warning = None
        if recorded and recorded["platform"] != info["platform"]:
            warning = f"recorded on {recorded['platform']}, running on {info['platform']}"
        elif recorded and recorded["binary_sha256"] != info["binary_sha256"]:
            warning = "not the binary the matrix was recorded with"
        gone = matrix.newly_untestable(version, results[blood])
        if gone:
            lost[version] = gone
        rows = []
        for a in advisories:
            outcome, evidence = results[blood][a.id]
            before = matrix.status(a.id, version)
            wanted = "ok" if before in ("fixed", "unaffected") else before
            verdict = "new" if before is None else "match" if wanted == outcome else "mismatch"
            mismatches += verdict == "mismatch"
            rows.append({"id": a.id, "outcome": outcome, "evidence": evidence,
                         "recorded": before, "verdict": verdict})
        reports.append({"version": version, "blood": blood, "warning": warning, "results": rows})

    if args.update:
        today = datetime.date.today().isoformat()
        for blood, (version, info) in binaries.items():
            matrix.record(version, {**info, "measured": today}, results[blood])
        matrix.save(args.matrix)
    incomplete = {version: matrix.missing(known, version) for version, _ in binaries.values()} if args.update else {}
    incomplete = {version: found for version, found in incomplete.items() if found}

    if args.json:
        _emit({"reports": reports, "skipped": skipped, "mismatches": mismatches,
               "newly_untestable": lost, "incomplete": incomplete, "updated": args.update})
    else:
        for report in reports:
            rows = report["results"]
            print(f"Blood {report['version']} ({report['blood']})")
            if report["warning"]:
                print(f"  note: {report['warning']}")
            for r in rows:
                gone = r["id"] in lost.get(report["version"], [])
                mark = "!" if gone else {"match": " ", "new": "+", "mismatch": "!"}[r["verdict"]]
                was = f"  (recorded: {r['recorded']})" if r["verdict"] == "mismatch" else ""
                print(f"{mark} {r['id']}  {r['outcome']:<10}  {r['evidence']}{was}")
            counts = {v: sum(r["verdict"] == v for r in rows) for v in ("match", "new", "mismatch")}
            print(f"  {counts['match']} match, {counts['new']} new, {counts['mismatch']} mismatch\n")
        if skipped:
            print(f"skipped (need network): {', '.join(skipped)}")
        if args.update:
            print(f"wrote {args.matrix}")
        for version, found in incomplete.items():
            print(f"Blood {version} still has no result for {', '.join(found)}")
        for version, found in lost.items():
            print(f"newly untestable on Blood {version}: {', '.join(found)}")
    return FOUND if lost or mismatches and not args.update else OK


# list

def cmd_list(args, advisories, matrix):
    chosen = [a for a in advisories if not args.cls or a.cls == args.cls]
    if args.json:
        _emit({"releases": matrix.releases, "advisories": [
            {**a.as_json(), "status": {v: matrix.status(a.id, v) for v in matrix.releases}}
            for a in chosen]})
        return OK
    marks = {"affected": "X", "fixed": "ok", "unaffected": "-", "untestable": "?", None: ""}
    columns = [v.removeprefix("0.0.") for v in matrix.releases]
    print(f"{'':<34}" + "".join(f"{c:>4}" for c in columns))
    for a in chosen:
        cells = "".join(f"{marks[matrix.status(a.id, v)]:>4}" for v in matrix.releases)
        print(f"{_tag(a):<34}{cells}  {a.title}")
    print("\nColumns are Blood 0.0.x. X affected, ok fixed, - not affected yet, ? not measurable")
    return OK


def _parser():
    p = argparse.ArgumentParser(prog="lookback", description="Known bugs in Blood releases, measured.")
    p.add_argument("-V", "--version", action="version", version=f"lookback {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    c = sub.add_parser("check", help="advisories for the release a project pins")
    c.add_argument("path", nargs="?", help="project folder or file (default: here)")
    c.add_argument("--version", metavar="X.Y.Z", type=lambda v: v.removeprefix("v"),
                   help="use this release instead of the pinned one")
    c.add_argument("--fail-on", choices=db.SEVERITIES, help="exit 1 if an advisory is this severe or worse")
    c.add_argument("--hits-only", action="store_true",
                   help="with --fail-on, count only advisories with a matching pattern")
    c.add_argument("--ignore", action="append", default=[], metavar="ID", help="leave out an advisory")
    c.add_argument("--max-hints", type=positive, default=5, metavar="N", help="hints per advisory (default 5)")
    c.add_argument("--json", action="store_true")
    c.set_defaults(run=cmd_check)

    d = sub.add_parser("diff", help="what changes between two releases")
    d.add_argument("old", metavar="from")
    d.add_argument("new", metavar="to")
    d.add_argument("--json", action="store_true")
    d.set_defaults(run=cmd_diff)

    v = sub.add_parser("verify", help="run the repros against a blood binary")
    v.add_argument("--blood", action="append", metavar="PATH", help="binary to test, repeatable (default: blood on PATH)")
    v.add_argument("--only", action="append", metavar="ID", help="run only this advisory, repeatable")
    v.add_argument("--offline", action="store_true", help="skip repros that download packages")
    v.add_argument("--update", action="store_true", help="write the results to the matrix")
    v.add_argument("--jobs", type=positive, default=max(1, min(6, (os.cpu_count() or 2) // 2)), metavar="N",
                   help="repros to run at the same time (default %(default)s)")
    v.add_argument("--matrix", type=Path, default=db.MATRIX, help=argparse.SUPPRESS)
    v.add_argument("--json", action="store_true")
    v.set_defaults(run=cmd_verify)

    ls = sub.add_parser("list", help="every advisory and its status per release")
    ls.add_argument("--class", dest="cls", choices=db.CLASSES)
    ls.add_argument("--json", action="store_true")
    ls.set_defaults(run=cmd_list)
    return p


def tolerate_odd_characters():
    """Escapes what the terminal cannot show, for example on a Windows code page."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")


def guard(prog, command, *errors):
    """Runs a command and turns what can go wrong into a message and an exit code."""
    try:
        code = command()
        # A closed pipe shows up here instead of when Python exits.
        if sys.stdout:
            sys.stdout.flush()
        return code
    except BrokenPipeError:
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return ERROR
    except KeyboardInterrupt:
        print(f"{prog}: interrupted", file=sys.stderr)
        return INTERRUPTED
    except (Failure, db.DatabaseError, verify.VerifyError, OSError, *errors) as e:
        print(f"{prog}: {e}", file=sys.stderr)
        return ERROR


def main(argv=None):
    tolerate_odd_characters()
    args = _parser().parse_args(argv)
    return guard("lookback", lambda: args.run(
        args, db.load(), db.Matrix.load(getattr(args, "matrix", db.MATRIX))))
