"""The advisory database: advisories/<id>/advisory.toml plus advisories/matrix.json."""

import json
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

_PACKAGE = Path(__file__).resolve().parent
# A wheel has the database inside the package, a checkout has it next to the package.
ROOT = _PACKAGE / "advisories"
if not ROOT.is_dir():
    ROOT = _PACKAGE.parent / "advisories"
MATRIX = ROOT / "matrix.json"

CLASSES = ("miscompile", "data-loss", "sim", "regression")
SEVERITIES = ("low", "medium", "high", "critical")
STATUSES = ("affected", "fixed", "unaffected", "untestable")
UPSTREAM = "https://github.com/anomalyco/blood"
VERSION = re.compile(r"\d+\.\d+\.\d+", re.ASCII)

REQUIRED = {
    "id": str, "title": str, "class": str, "severity": str, "issue": int,
    "upstream_state": str, "summary": str, "workaround": str, "repro": dict,
}
OPTIONAL = {"fix_pr": int, "package": str, "detector": bool}
REPRO_KEYS = {"network": bool, "closed_stdout": bool, "fixed_refusals": list, "affected_refusals": list}


class DatabaseError(Exception):
    pass


@dataclass(frozen=True)
class Advisory:
    id: str
    title: str
    cls: str
    severity: str
    issue: int
    upstream_state: str
    summary: str
    workaround: str
    directory: Path
    fix_pr: int | None = None
    package: str | None = None
    detector: bool = False
    network: bool = False
    closed_stdout: bool = False
    fixed_refusals: tuple = field(default=())
    affected_refusals: tuple = field(default=())

    @property
    def url(self):
        return f"{UPSTREAM}/issues/{self.issue}"

    @property
    def repro(self):
        return self.directory / "repro.blood"

    def manifest(self, version):
        """The package.blood for a release, or None if the repro has no manifest of its own.

        package-X.Y.Z.blood replaces it from that release on, for when the format changes.
        """
        chosen = [(version_key(since), path) for since, path in _manifests(self.directory).items()
                  if version_key(since) <= version_key(version)]
        if chosen:
            return max(chosen)[1]
        path = self.directory / "package.blood"
        return path if path.is_file() else None

    def as_json(self):
        return {
            "id": self.id, "title": self.title, "class": self.cls,
            "severity": self.severity, "url": self.url,
            "upstream_state": self.upstream_state, "fix_pr": self.fix_pr,
            "package": self.package, "summary": self.summary,
            "workaround": self.workaround,
        }


def _manifests(folder):
    """{release: path} of every package-X.Y.Z.blood in an advisory."""
    return {p.name[len("package-"):-len(".blood")]: p for p in folder.glob("package-*.blood")}


def _parse(path):
    try:
        with open(path, "rb") as f:
            raw = tomllib.load(f)
    except ValueError as e:
        raise DatabaseError(f"{path}: {e}") from None
    problems = []
    for key, kind in REQUIRED.items():
        if type(raw.get(key)) is not kind:
            problems.append(f"{key} must be a {kind.__name__}")
    for key, value in raw.items():
        if key not in REQUIRED and type(value) is not OPTIONAL.get(key):
            problems.append(f"unexpected or mistyped key {key}")
    repro = raw.get("repro", {})
    if isinstance(repro, dict):
        for key, value in repro.items():
            if type(value) is not REPRO_KEYS.get(key):
                problems.append(f"unexpected or mistyped key repro.{key}")
    if raw.get("class") not in CLASSES:
        problems.append(f"class must be one of {', '.join(CLASSES)}")
    if raw.get("severity") not in SEVERITIES:
        problems.append(f"severity must be one of {', '.join(SEVERITIES)}")
    if raw.get("upstream_state") not in ("open", "closed"):
        problems.append("upstream_state must be open or closed")
    if raw.get("id") != path.parent.name:
        problems.append("id must match the directory name")
    if type(raw.get("issue")) is int and raw.get("id") != f"LB-{raw['issue']:05d}":
        problems.append("id must be LB- and the issue number in five digits")
    if not (path.parent / "repro.blood").is_file():
        problems.append("repro.blood is missing")
    manifests = _manifests(path.parent)
    for since, manifest in sorted(manifests.items()):
        if not VERSION.fullmatch(since):
            problems.append(f"{manifest.name} does not name a release")
    if manifests and not (path.parent / "package.blood").is_file():
        problems.append("package.blood is missing")
    if problems:
        raise DatabaseError(f"{path}: " + "; ".join(problems))
    return Advisory(
        id=raw["id"], title=raw["title"], cls=raw["class"], severity=raw["severity"],
        issue=raw["issue"], upstream_state=raw["upstream_state"],
        summary=raw["summary"], workaround=raw["workaround"], directory=path.parent,
        fix_pr=raw.get("fix_pr"), package=raw.get("package"),
        detector=raw.get("detector", False), network=repro.get("network", False),
        closed_stdout=repro.get("closed_stdout", False),
        fixed_refusals=tuple(repro.get("fixed_refusals", ())),
        affected_refusals=tuple(repro.get("affected_refusals", ())),
    )


def load(root=ROOT):
    found = [_parse(p) for p in sorted(Path(root).glob("*/advisory.toml"))]
    if not found:
        raise DatabaseError(f"no advisories in {root}")
    return found


def version_key(version):
    if not VERSION.fullmatch(version):
        raise ValueError(f"not a release version: {version}")
    return tuple(int(n) for n in version.split("."))


class Matrix:
    """What each repro did on each release it was run against."""

    def __init__(self, data=None):
        self.data = data or {"schema": 1, "releases": {}, "results": {}}

    @classmethod
    def load(cls, path=MATRIX):
        try:
            return cls(json.loads(Path(path).read_text(encoding="utf-8")))
        except FileNotFoundError:
            return cls()
        except ValueError as e:
            raise DatabaseError(f"{path}: {e}") from None

    def save(self, path=MATRIX):
        text = json.dumps(self.data, indent=2, sort_keys=True) + "\n"
        Path(path).write_text(text, encoding="utf-8", newline="\n")

    @property
    def releases(self):
        return sorted(self.data["releases"], key=version_key)

    def status(self, advisory_id, version):
        entry = self.data["results"].get(advisory_id, {}).get(version)
        return entry["status"] if entry else None

    def entry(self, advisory_id, version):
        return self.data["results"].get(advisory_id, {}).get(version)

    def fixed_in(self, advisory_id, version):
        """The first measured release after `version` where the bug is gone."""
        for other in self.releases:
            if version_key(other) > version_key(version):
                if self.status(advisory_id, other) in ("fixed", "unaffected"):
                    return other
        return None

    def missing(self, advisory_ids, version):
        """The advisories that have no result on `version`."""
        return [i for i in advisory_ids if self.entry(i, version) is None]

    def newly_untestable(self, version, outcomes):
        """The advisories that gave no answer on `version` although they did there or on the release before."""
        lost = []
        for advisory_id, (outcome, _) in outcomes.items():
            row = self.data["results"].get(advisory_id, {})
            earlier = [v for v in row if version_key(v) <= version_key(version)]
            if outcome == "untestable" and earlier:
                if row[max(earlier, key=version_key)]["status"] != "untestable":
                    lost.append(advisory_id)
        return sorted(lost)

    def left_from_another_binary(self, version, release, advisory_ids):
        """The results on `version` that come from another binary and that `advisory_ids` doesn't replace."""
        recorded = self.data["releases"].get(version)
        if not recorded or recorded.get("binary_sha256") == release.get("binary_sha256"):
            return []
        return sorted(i for i, row in self.data["results"].items() if version in row and i not in advisory_ids)

    def record(self, version, release, outcomes):
        if not outcomes:
            raise DatabaseError(f"no results to record for Blood {version}")
        left = self.left_from_another_binary(version, release, outcomes)
        if left:
            raise DatabaseError(f"Blood {version}: {', '.join(left)} would keep results from another binary")
        self.data["releases"][version] = release
        for advisory_id, (outcome, evidence) in outcomes.items():
            row = self.data["results"].setdefault(advisory_id, {})
            row[version] = {"status": outcome, "evidence": evidence}
        self._relabel()

    def _relabel(self):
        # A repro that behaves is "fixed" after an affected release and
        # "unaffected" before the first one.
        for row in self.data["results"].values():
            seen = False
            for version in sorted(row, key=version_key):
                if row[version]["status"] == "affected":
                    seen = True
                elif row[version]["status"] != "untestable":
                    row[version]["status"] = "fixed" if seen else "unaffected"
