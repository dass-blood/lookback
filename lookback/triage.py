"""Keeps the database current: finds new upstream issues, drafts advisories,
follows upstream state and measures new releases. Used by scripts/triage.py."""

import argparse
import datetime
import hashlib
import json
import platform
import re
import shutil
import sys
import tarfile
import tempfile
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PureWindowsPath

from . import cli, db, github, verify
from .cli import FOUND, OK, Failure
from .source import Source

REPO = db.UPSTREAM.removeprefix("https://github.com/")
LABELS = ("miscompile", "data-loss", "regression")
# Searches find too much, so classify() has the last word on what they return.
QUERIES = {
    "miscompile": (
        "label:miscompile",
        'label:bug miscompile OR miscompiles OR miscompiled OR "wrong result" OR "wrong value" in:title',
    ),
    "data-loss": ("label:data-loss", 'label:bug "data loss" OR "loses data" OR "lost data" in:title'),
    "sim": ("label:bug sim OR SimFs OR SimNet OR SimDisk OR SimPoll OR MemFs in:title",),
    "regression": ("label:regression", "label:bug regression OR since in:title"),
}
# The severity to start from. README.md says what the levels mean.
SEVERITY = {"miscompile": "high", "data-loss": "high", "sim": "medium", "regression": "medium"}

TAG = re.compile(r"\[([^\]]+)\]\s*")
SIMULATOR = re.compile(r"\bSim(?:Fs|Net|Disk|Poll|Clock)\b|\bMemFs\b")
WRONG = re.compile(r"\bmiscompil|\bwrong (?:result|value)s?\b", re.I)
LOST = re.compile(r"\bdata loss\b|\blos(?:es|ing|t) (?:\w+ )?data\b", re.I)
BROKE = re.compile(r"\bsince v?\d+\.\d+\.\d+|\bdev\W* regression\b|\bregression (?:on|in|since)\b", re.I)

PLATFORMS = {
    "macos": r"mac ?os|darwin", "windows": "windows", "arm64": "arm64|aarch64",
    "wasm32": "wasm(?:32)?", "android": "android",
}
ANY_PLATFORM = "|".join(PLATFORMS.values())
ONLY = re.compile(rf"\bonly (?:on|affects|happens on) (?:{ANY_PLATFORM})\b|\b(?:{ANY_PLATFORM})[- ]only\b", re.I)
# The platform of the matrix. aarch64-linux is not it.
MEASURED = re.compile(r"\bx86[-_]64\b|\bx64\b|(?<![-\w])linux\b(?![-/ ](?:arm64|aarch64))", re.I)

CONTROL_CHARACTERS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\ud800-\udfff]")
FENCE = re.compile(r"^[ \t]*(`{3,}|~{3,})[ \t]*([^\s`]*)[^\n`]*\n(.*?)(?:^[ \t]*\1[`~]*[ \t]*$|\Z)", re.M | re.S)
HEADING = re.compile(r"\s*#+\s+(.+)")
LABEL = re.compile(r"\s*\*\*([^*]+)\*\*(?::?\s*$)?")
# Parts of an issue that say how it was run, not what is wrong.
SETUP = re.compile(r"(?:tool|version|platform|environment|command)\b", re.I)
MANIFEST_BLOCK = re.compile(r"(?:\s|//[^\n]*\n)*(?:Package|Workspace|Lock)\s*\{")
NAMESPACE = re.compile(r"^[ \t]*namespace[ \t]+[\w.]+[ \t]*;?[ \t]*(?://[^\n]*)?\n?", re.M)
TEST = re.compile(r'^([ \t]*test\s+")((?:\\.|[^"\\\n])*)"', re.M)


def clean(text):
    return CONTROL_CHARACTERS.sub("", text or "")


# reading an issue

def classify(issue):
    """The class an issue most likely belongs to, or None."""
    title, labels = issue["title"], label_names(issue)
    tag = TAG.match(title)
    tag = tag[1].lower() if tag else ""
    if "documentation" in labels:
        return None
    if tag in ("sim", "std.sim", "std/sim"):
        return "sim"
    for label in LABELS:
        if label in labels:
            return label
    # The compiler refusing a test that uses MemFs is not about MemFs.
    if SIMULATOR.search(title) and tag != "compiler":
        return "sim"
    if LOST.search(title):
        return "data-loss"
    if WRONG.search(title) and tag in ("compiler", "codegen", "language"):
        return "miscompile"
    return "regression" if BROKE.search(title) else None


def label_names(issue):
    return [label["name"] for label in issue["labels"]]


def snippets(body):
    """The fenced Blood code in an issue, without package manifests."""
    found = []
    for _, language, code in FENCE.findall(clean(body)):
        blood = language.lower() == "blood" or not language and re.search(r'^\s*(?:namespace \w|test ")', code, re.M)
        if blood and code.strip() and not MANIFEST_BLOCK.match(code):
            found.append(code.strip("\n") + "\n")
    return found


def only_on(issue):
    """The platforms an issue seems limited to. The one the reporter used doesn't count."""
    prose = FENCE.sub("", clean(issue["body"]))
    lines = [issue["title"], *(line for line in re.split(r"\n|(?<=[.!?])\s", prose) if ONLY.search(line))]
    lines = [line for line in lines if not MEASURED.search(line)]
    return [name for name, words in PLATFORMS.items()
            if any(re.search(rf"\b(?:{words})\b", line, re.I) for line in lines)]


def summary(body):
    """The first paragraph that describes the bug."""
    section = ""
    for part in re.split(r"\n\s*\n", FENCE.sub("\n\n", clean(body))):
        lines = []
        for line in part.splitlines():
            heading = HEADING.match(line)
            if heading:
                section = heading[1]
            elif not re.match(r"\s*(?:>|<!--)", line):
                lines.append(line)
        label = LABEL.match(lines[0]) if lines else None
        if label and label.end() == len(lines[0]):
            del lines[0]
        if label and not lines:
            section = label[1]
        text = " ".join(" ".join(lines).split())
        if text and not text.endswith(":") and not SETUP.match(label[1] if label else section):
            return text if len(text) <= 400 else text[:400].rsplit(" ", 1)[0] + " ..."
    return ""


def find_fix(api, number):
    """The merged pull request that says it closes the issue, or None."""
    closes = re.compile(
        rf"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?):?\s+"
        rf"(?:#|{re.escape(api.repo)}#|https://github\.com/{re.escape(api.repo)}/issues/){number}\b", re.I)
    fixes = []
    for event in api.pages(f"issues/{number}/timeline"):
        source = (event.get("source") or {}).get("issue") or {}
        merged = (source.get("pull_request") or {}).get("merged_at")
        # Projects that use Blood mention its issues too.
        here = source.get("repository_url", "").lower().endswith(f"/repos/{api.repo}".lower())
        if merged and here and closes.search(source.get("body") or ""):
            fixes.append((merged, source["number"]))
    return max(fixes)[1] if fixes else None


# the database

def tracked(root):
    return {int(p.name[3:]) for p in root.glob("LB-*") if p.name[3:].isdigit()}


def load_triaged(root):
    try:
        data = json.loads((root / "triaged.json").read_text(encoding="utf-8"))
        return {entry["issue"]: entry for entry in data["issues"]}
    except FileNotFoundError:
        return {}
    except (ValueError, KeyError, TypeError) as e:
        raise Failure(f"{root / 'triaged.json'}: {type(e).__name__}, {e}") from None


def save_triaged(root, entries):
    data = {"issues": [entries[n] for n in sorted(entries)], "schema": 1}
    text = json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    (root / "triaged.json").write_text(text, encoding="utf-8", newline="\n")


def _connect(args):
    return github.GitHub(args.repo, github.find_token())


# scan

def _rank(row):
    """Issues that can be reduced and measured on Linux come first."""
    labels = row["labels"]
    return (bool(row["platforms"]), row["state_reason"] in ("not_planned", "duplicate"),
            not row["snippets"], "perf" in labels,
            0 if "P0" in labels else 1 if "P1" in labels else 2, -row["issue"])


def cmd_scan(args):
    api = _connect(args)
    classes = args.cls or db.CLASSES
    extra = f" state:{args.state}" if args.state != "all" else ""
    extra += f" created:>={args.since}" if args.since else ""
    found = {}
    for query in dict.fromkeys(q for cls in classes for q in QUERIES[cls]):
        found.update((issue["number"], issue) for issue in api.search(query + extra))
    known, triaged = tracked(args.root), load_triaged(args.root)
    rows, skipped = [], {"tracked": 0, "triaged": 0}
    for number, issue in found.items():
        cls = classify(issue)
        if cls not in classes:
            continue
        if number in known or number in triaged:
            skipped["tracked" if number in known else "triaged"] += 1
            continue
        rows.append({
            "issue": number, "title": clean(issue["title"]), "class": cls, "url": issue["html_url"],
            "state": issue["state"], "state_reason": issue["state_reason"],
            "created": issue["created_at"][:10], "labels": label_names(issue),
            "snippets": len(snippets(issue["body"])), "platforms": only_on(issue),
        })
    rows.sort(key=_rank)
    shown = rows[:args.limit]
    if args.json:
        cli._emit({"repo": args.repo, "total": len(rows), "skipped": skipped, "candidates": shown})
        return OK
    print(f"{len(rows)} candidates in {args.repo} "
          f"({skipped['tracked']} already tracked, {skipped['triaged']} ignored)")
    for r in shown:
        state = r["state"] + (f" ({r['state_reason'].replace('_', ' ')})"
                              if r["state_reason"] in ("not_planned", "duplicate") else "")
        print(f"\n#{r['issue']}  {r['class']}  {state}  {r['title']}")
        print(f"  {r['url']} ({r['created']}; {', '.join(r['labels'])})")
        if r["platforms"]:
            print(f"  probably only on {', '.join(r['platforms'])}")
        print(f"  Blood snippets: {r['snippets'] or 'none'}")
    if len(rows) > len(shown):
        print(f"\n{len(rows) - len(shown)} more, see --limit")
    return OK


# scaffold

def packages_used(code, names):
    """The packages among `names` that the code calls into, in order of use."""
    src = Source("repro.blood", code)
    used, local = [], set()
    for i, token in enumerate(src.tokens):
        if token.kind != "name" or src.text(i - 1) == ".":
            continue
        if src.text(i + 1) == "." and src.is_name(i + 2):
            used.append(token.text)
        else:
            # `let text = ..` or `text: str`, so `text.len()` is not the package.
            local.add(token.text)
    return [name for name in dict.fromkeys(used) if name in names and name not in local]


def _find_packages(api, code, title):
    roots = {name for name, dot in re.findall(r"\b([a-z]\w*)(\.)", code)} - {"std"}
    if not roots:
        return []
    names = {entry["name"] for entry in api.get("contents/pkg") if entry["type"] == "dir"}
    found = packages_used(code, names)
    tag = TAG.match(title)
    # The advisory names one package. The one in the title is the better guess.
    return sorted(found, key=lambda name: not tag or name != tag[1].split(".")[0])


def _manifests(packages, advisories):
    """{file name: text} of the manifests for a repro that uses these packages."""
    for a in advisories:
        if [a.package] == packages:
            return {p.name: p.read_text(encoding="utf-8") for p in sorted(a.directory.glob("package*.blood"))}
    deps = "".join(f'        Dep {{ name: "{name}", source: .Blood }}\n' for name in packages)
    return {"package.blood": f'Package {{\n    name: "repro"\n    deps: [\n{deps}    ]\n}}\n'}


def _name_test(match):
    head, name = match.groups()
    if not re.match(r"control: |bug: |trap \w+: ", name):
        said = re.match(r"(control|ctrl|bug)(?![^\W_])[\W_]*", name, re.I)
        kind = "control" if said and said[1].lower() != "bug" else "bug"
        name = f"{kind}: {name[said.end():] or name if said else name}"
    return f'{head}{name}"'


def make_repro(url, code):
    code = TEST.sub(_name_test, NAMESPACE.sub("", code or "", count=1)).strip("\n")
    names = [m[2] for m in TEST.finditer(code)]
    parts = ["namespace repro", f"// TODO: reduce. Copied from {url}" if code else f"// TODO: write a repro for {url}"]
    if code:
        parts.append(code)
    bug = any(not name.startswith("control: ") for name in names)
    if not any(name.startswith("control: ") for name in names):
        # Without a real test for the bug, a failing control keeps the result "untestable".
        parts.append("// TODO: the closest code that works on every release.\n"
                     f'test "control: TODO" {{ assert {"true" if bug else "false"} }}')
    if not bug:
        parts.append('// TODO: passes when the bug is gone.\ntest "bug: TODO" { assert false }')
    return "\n\n".join(parts) + "\n"


def make_advisory(issue, cls, fix, package):
    def quote(text):
        # Without control characters, a JSON string is also a TOML string.
        return json.dumps(" ".join(clean(text).split()), ensure_ascii=False)
    number = issue["number"]
    lines = [
        f'id = "LB-{number:05d}"',
        f"title = {quote(TAG.sub('', issue['title'], count=1))}",
        f'class = "{cls}"',
        f'severity = "{SEVERITY[cls]}"',
        f"issue = {number}",
        f'upstream_state = "{issue["state"]}"',
    ]
    if fix:
        lines.append(f"fix_pr = {fix}")
    if package:
        lines.append(f'package = "{package}"')
    lines += [
        f"summary = {quote(summary(issue['body']) or 'TODO')}",
        'workaround = "TODO"',
        "",
        "[repro]",
    ]
    if package:
        lines.append("network = true")
    # For a wrong refusal, the diagnostic in the issue is what the repro should get.
    codes = verify.CODE.findall(issue["body"] or "") if cls == "regression" else []
    lines += ["fixed_refusals = []", f"affected_refusals = {json.dumps(list(dict.fromkeys(codes)))}"]
    return "\n".join(lines) + "\n"


def cmd_scaffold(args):
    if args.dry_run and args.blood:
        raise Failure("--dry-run runs nothing. Read the draft, then leave out --dry-run to use --blood.")
    folder = args.root / f"LB-{args.issue:05d}"
    if folder.exists() and not (args.force or args.dry_run):
        raise Failure(f"{folder} exists. Pass --force to overwrite it.")
    blood = verify.find_blood(args.blood) if args.blood else None
    api = _connect(args)
    issue = api.get(f"issues/{args.issue}")
    if "pull_request" in issue:
        raise Failure(f"#{args.issue} is a pull request")
    if issue["number"] != args.issue:
        raise Failure(f"#{args.issue} was moved to {issue['html_url']}")
    ignored = load_triaged(args.root).get(args.issue)
    if ignored:
        print(f"triage: note: #{args.issue} is ignored: {ignored['reason']}", file=sys.stderr)
    cls = args.cls or classify(issue)
    if not cls:
        raise Failure(f"cannot tell the class of #{args.issue}. Pass --class.")
    code = (snippets(issue["body"]) or [""])[0]
    packages = _find_packages(api, code, issue["title"])
    fix = find_fix(api, args.issue) if issue["state"] == "closed" else None
    files = {
        "advisory.toml": make_advisory(issue, cls, fix, packages[0] if packages else None),
        "repro.blood": make_repro(issue["html_url"], code),
    }
    if packages:
        files |= _manifests(packages, db.load(args.root) if tracked(args.root) else [])

    with tempfile.TemporaryDirectory(prefix="lookback-") as temp:
        draft = Path(temp, folder.name)
        draft.mkdir()
        for name, text in files.items():
            (draft / name).write_text(text, encoding="utf-8", newline="\n")
        advisory = db._parse(draft / "advisory.toml")
        if args.dry_run:
            for name, text in files.items():
                print(f"--- {folder / name}\n{text}")
        else:
            shutil.copytree(draft, folder, dirs_exist_ok=True)
            for old in folder.glob("package*.blood"):
                if old.name not in files:
                    old.unlink()
            for name in files:
                print(f"wrote {folder / name}")
        if blood:
            version, _ = verify.release_info(blood)
            outcome, evidence = verify.run_repro(advisory, blood, version)
            print(f"Blood {version}: {outcome}, {evidence}")
    if not args.dry_run:
        print(f"Next: edit the TODOs, then `lookback verify --only {folder.name} --update` with each release.")
    return OK


# sync

def _edit(text, changes):
    """Changes top-level fields of an advisory.toml and leaves the rest as it is."""
    if "upstream_state" in changes:
        text = re.sub(r'^(upstream_state\s*=\s*)"[^"]*"', rf'\1"{changes["upstream_state"][1]}"', text, count=1, flags=re.M)
    if "fix_pr" in changes:
        text = re.sub(r"^(upstream_state\s*=[^\n]*\n)", rf'\1fix_pr = {changes["fix_pr"][1]}\n', text, count=1, flags=re.M)
    return text


def _drift(api, advisory):
    """{field: (recorded, upstream)}, or None if the issue is gone."""
    try:
        issue = api.get(f"issues/{advisory.issue}")
    except github.NotFound:
        return None
    changes = {}
    if issue["state"] != advisory.upstream_state:
        changes["upstream_state"] = advisory.upstream_state, issue["state"]
    if issue["state"] == "closed" and not advisory.fix_pr:
        fix = find_fix(api, advisory.issue)
        if fix:
            changes["fix_pr"] = None, fix
    return changes


def cmd_sync(args):
    advisories = db.load(args.root)
    api = _connect(args)
    with ThreadPoolExecutor(max_workers=6) as pool:
        drift = list(zip(advisories, pool.map(lambda a: _drift(api, a), advisories)))
    changed = [(a, changes) for a, changes in drift if changes]
    missing = [a.id for a, changes in drift if changes is None]
    if args.write:
        for a, changes in changed:
            path = a.directory / "advisory.toml"
            text = _edit(path.read_text(encoding="utf-8"), changes)
            path.write_text(text, encoding="utf-8", newline="\n")
            db._parse(path)
    if args.json:
        cli._emit({"repo": args.repo, "checked": len(advisories), "missing": missing, "written": args.write,
                   "drift": [{"id": a.id, "url": a.url, "changes": {
                       field: {"from": old, "to": new} for field, (old, new) in changes.items()}}
                       for a, changes in changed]})
    else:
        for a, changes in changed:
            print(f"{a.id}  {a.title}")
            for name, (old, new) in changes.items():
                print(f"  {name}: {old or 'none'} -> {new}")
        for name in missing:
            print(f"{name}  the issue is gone")
        done = "updated" if args.write else "changed upstream"
        print(f"{len(advisories)} advisories checked, {len(changed)} {done}")
    return FOUND if missing or changed and not args.write else OK


# ignore

def cmd_ignore(args):
    entries = load_triaged(args.root)
    if args.list:
        if args.issue:
            raise Failure("--list takes no issue")
        if args.json:
            cli._emit({"issues": [entries[n] for n in sorted(entries)]})
        else:
            for n in sorted(entries):
                print(f"#{n}  {entries[n]['date']}  {entries[n]['reason']}")
        return OK
    reason = " ".join(clean(args.reason).split())
    if not args.issue or not reason:
        raise Failure("ignore needs an issue and a reason, or --list")
    if args.issue in tracked(args.root):
        raise Failure(f"#{args.issue} has an advisory, LB-{args.issue:05d}")
    entry = {"issue": args.issue, "reason": reason, "date": datetime.date.today().isoformat()}
    entries[args.issue] = entry
    save_triaged(args.root, entries)
    if args.json:
        cli._emit({"issues": [entry]})
    else:
        print(f"#{args.issue} ignored: {reason}")
    return OK


# releases

def pending_releases(releases, advisories, matrix):
    """Official releases that have no result for some advisory, oldest first."""
    rows = []
    for release in releases:
        version = release["tag_name"].removeprefix("v")
        if release["draft"] or release["prerelease"] or not re.fullmatch(r"\d+\.\d+\.\d+", version):
            continue
        missing = [a.id for a in advisories if matrix.status(a.id, version) is None]
        if not missing:
            continue
        name = f"blood-{version}-linux-x86_64.tar.gz"
        assets = {a["name"]: a for a in release["assets"]}
        asset, checksums = assets.get(name), assets.get("SHA256SUMS.txt")
        rows.append({
            "version": version, "published": release["published_at"][:10],
            "measured": version in matrix.data["releases"], "missing": missing,
            "asset": asset and {"url": asset["browser_download_url"], "size": asset["size"],
                                "digest": asset.get("digest")},
            "checksums": checksums and checksums["browser_download_url"],
        })
    return sorted(rows, key=lambda r: db.version_key(r["version"]))


def extract(archive, folder):
    """Unpacks a release into an empty folder and returns the path of its blood."""
    try:
        with tarfile.open(archive, "r:gz") as tar:
            for member in tar:
                # Splits at both slashes and knows drive letters.
                path = PureWindowsPath(member.name)
                if path.anchor or ".." in path.parts or not (member.isfile() or member.isdir()):
                    raise Failure(f"{Path(archive).name}: refusing to unpack {member.name!r}")
            # Python 3.11 has this filter only since 3.11.4.
            tar.extraction_filter = getattr(tarfile, "data_filter", lambda member, _: member)
            tar.extractall(folder)
    except (tarfile.TarError, zlib.error, EOFError, OSError) as e:
        raise Failure(f"{Path(archive).name}: cannot unpack, {e}") from None
    blood = Path(folder, "blood")
    if not blood.is_file():
        raise Failure(f"{Path(archive).name}: no blood in it")
    return blood


def _published_digest(api, row, folder):
    """The SHA-256 that the release's own SHA256SUMS.txt has for the archive."""
    if not row["checksums"]:
        raise Failure(f"Blood {row['version']} has no SHA256SUMS.txt, so its archive cannot be checked")
    path = folder / "SHA256SUMS.txt"
    api.download(row["checksums"], path)
    name = f"blood-{row['version']}-linux-x86_64.tar.gz"
    found = re.findall(rf"^([0-9a-f]{{64}}) [ *]{re.escape(name)}\r?$", path.read_text(encoding="utf-8", errors="replace"), re.M)
    path.unlink()
    if len(set(found)) != 1:
        raise Failure(f"{row['checksums']}: no checksum for {name}")
    return found[0]


def _fetch(api, row, folder):
    want = _published_digest(api, row, folder)
    archive = folder / f"blood-{row['version']}.tar.gz"
    print(f"downloading {row['asset']['url']} ({row['asset']['size'] / 1e6:.0f} MB)", file=sys.stderr)
    api.download(row["asset"]["url"], archive)
    with open(archive, "rb") as f:
        digest = hashlib.file_digest(f, "sha256").hexdigest()
    if digest != want:
        raise Failure(f"{row['asset']['url']}: the download has sha256:{digest}, SHA256SUMS.txt says sha256:{want}")
    if row["asset"]["digest"] and row["asset"]["digest"] != f"sha256:{digest}":
        raise Failure(f"{row['asset']['url']}: the download has sha256:{digest}, GitHub says {row['asset']['digest']}")
    target = folder / row["version"]
    target.mkdir()
    blood = extract(archive, target)
    archive.unlink()
    return blood


def cmd_releases(args):
    if (args.update or args.jobs) and not args.measure:
        raise Failure("--update and --jobs need --measure")
    advisories = db.load(args.root)
    unknown = set(args.only) - {a.id for a in advisories}
    if unknown:
        raise Failure(f"--only: no such advisory: {', '.join(sorted(unknown))}")
    chosen = [a for a in advisories if not args.only or a.id in args.only]
    skipped = {a.id for a in chosen if args.offline and a.network}
    path = args.root / "matrix.json"
    matrix = db.Matrix.load(path)
    api = _connect(args)
    rows = pending_releases(api.pages("releases"), [a for a in chosen if a.id not in skipped], matrix)

    if not args.measure:
        if args.json:
            cli._emit({"repo": args.repo, "measured": matrix.releases, "pending": rows})
            return OK
        for r in rows:
            what = f"{len(r['missing'])} advisories not measured" if r["measured"] else "not measured"
            print(f"Blood {r['version']}  {r['published']}  {what}")
            print(f"  {r['asset']['url'] if r['asset'] else 'no linux-x86_64 archive'}")
        print(f"To measure: {len(rows)}. In the matrix: {len(matrix.releases)}.")
        return OK

    if (platform.system(), platform.machine()) != ("Linux", "x86_64"):
        raise Failure("--measure needs Linux on x86_64, like the rest of the matrix")
    for r in rows:
        if not r["asset"]:
            print(f"triage: note: Blood {r['version']} has no linux-x86_64 archive", file=sys.stderr)
    rows = [r for r in rows if r["asset"]]
    if not rows:
        if args.json:
            cli._emit({"reports": [], "skipped": sorted(skipped), "mismatches": 0, "updated": False})
        else:
            print("nothing to measure")
        return OK
    wanted = skipped.union(*(r["missing"] for r in rows))
    with tempfile.TemporaryDirectory(prefix="lookback-") as temp:
        command = ["verify", "--matrix", str(path)]
        # Nothing that was downloaded runs before all downloads are done and checked.
        for r, blood in [(r, _fetch(api, r, Path(temp))) for r in rows]:
            version, _ = verify.release_info(blood)
            if version != r["version"]:
                raise Failure(f"{r['asset']['url']}: this is Blood {version}, not {r['version']}")
            command += ["--blood", str(blood)]
        for a in chosen:
            if a.id in wanted:
                command += ["--only", a.id]
        command += ["--jobs", str(args.jobs)] if args.jobs else []
        command += [flag for flag, on in (
            ("--offline", args.offline), ("--update", args.update), ("--json", args.json)) if on]
        return cli.cmd_verify(cli._parser().parse_args(command), advisories, matrix)


def _issue(text):
    number = text.removeprefix("#")
    if not number.isascii() or not number.isdigit() or int(number) == 0:
        raise argparse.ArgumentTypeError(f"not an issue number: {text}")
    return int(number)


def _repo(text):
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", text, re.ASCII):
        raise argparse.ArgumentTypeError(f"not OWNER/NAME: {text}")
    return text


def _date(text):
    try:
        return datetime.date.fromisoformat(text).isoformat()
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a date like 2026-12-28: {text}") from None


def _parser():
    p = argparse.ArgumentParser(prog="triage", description="Keep the lookback database current.",
                                epilog="Without a command it runs scan.")
    sub = p.add_subparsers(dest="command", required=True)
    local = argparse.ArgumentParser(add_help=False)
    local.add_argument("--root", type=Path, default=db.ROOT, help=argparse.SUPPRESS)
    remote = argparse.ArgumentParser(add_help=False, parents=[local])
    remote.add_argument("--repo", type=_repo, default=REPO, metavar="OWNER/NAME", help=f"default: {REPO}")

    s = sub.add_parser("scan", parents=[remote], help="upstream issues that could become advisories")
    s.add_argument("--class", dest="cls", action="append", choices=db.CLASSES, help="repeatable (default: all)")
    s.add_argument("--state", choices=("open", "closed", "all"), default="all")
    s.add_argument("--since", type=_date, metavar="YYYY-MM-DD", help="only issues opened on or after this day")
    s.add_argument("--limit", type=cli.positive, default=20, metavar="N", help="show this many (default 20)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(run=cmd_scan)

    c = sub.add_parser("scaffold", parents=[remote], help="draft an advisory from an issue")
    c.add_argument("issue", type=_issue)
    c.add_argument("--class", dest="cls", choices=db.CLASSES, help="instead of the guess")
    c.add_argument("--force", action="store_true", help="overwrite an existing advisory")
    c.add_argument("--dry-run", action="store_true", help="print the files, write and run nothing")
    c.add_argument("--blood", metavar="PATH", help="run the draft with this binary (runs code from the issue)")
    c.set_defaults(run=cmd_scaffold)

    y = sub.add_parser("sync", parents=[remote], help="compare upstream_state and fix_pr with GitHub")
    y.add_argument("--write", action="store_true", help="update the advisories")
    y.add_argument("--json", action="store_true")
    y.set_defaults(run=cmd_sync)

    i = sub.add_parser("ignore", parents=[local], help="leave an issue out of scan")
    i.add_argument("issue", type=_issue, nargs="?")
    i.add_argument("reason", nargs="?")
    i.add_argument("--list", action="store_true", help="print the ignored issues")
    i.add_argument("--json", action="store_true")
    i.set_defaults(run=cmd_ignore)

    r = sub.add_parser("releases", parents=[remote], help="releases that are not in the matrix")
    r.add_argument("--measure", action="store_true", help="download them and run the repros")
    r.add_argument("--update", action="store_true", help="with --measure, write the results to the matrix")
    r.add_argument("--only", action="append", default=[], metavar="ID", help="look at this advisory, repeatable")
    r.add_argument("--offline", action="store_true", help="leave out repros that download packages")
    r.add_argument("--jobs", type=cli.positive, metavar="N")
    r.add_argument("--json", action="store_true")
    r.set_defaults(run=cmd_releases)
    return p


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0].startswith("-") and argv[0] not in ("-h", "--help"):
        argv = ["scan", *argv]
    cli.tolerate_odd_characters()
    args = _parser().parse_args(argv)
    return cli.guard("triage", lambda: args.run(args), github.GitHubError)
