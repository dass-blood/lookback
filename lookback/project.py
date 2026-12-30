"""Finds a Blood project, the release it pins and the packages it uses."""

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from .source import Source

MANIFESTS = ("workspace.blood", "package.blood")
SKIP_DIRS = {".git", ".blood", "node_modules", "target"}
MAX_SOURCE_BYTES = 2_000_000
OFFICIAL = re.compile(r"https://github\.com/anomalyco/blood(?:\.git)?")


@dataclass
class Project:
    root: Path
    version: str | None = None
    version_from: str | None = None
    packages: dict = field(default_factory=dict)  # name -> release tag in the lock, or None
    unresolved: dict = field(default_factory=dict)  # official package in the lock without a release -> ref or commit


def _code(path):
    """File contents without comments. Strings stay, since that is where the values are."""
    text = path.read_text(encoding="utf-8", errors="replace")
    return re.sub(r'("(?:\\.|[^"\\])*")|//[^\n]*', lambda m: m[1] or "", text)


def _dep_names(code):
    """The name of every `Dep { .. }`, wherever it stands among the fields."""
    token = re.compile(r'\bname\s*:\s*"([^"]+)"|"(?:\\.|[^"\\])*"|[{}]')
    for dep in re.finditer(r"\bDep\s*\{", code):
        depth = 1
        for m in token.finditer(code, dep.end()):
            depth += {"{": 1, "}": -1}.get(m[0], 0)
            if depth == 0:
                break
            if m[1] and depth == 1:
                yield m[1]


def find_root(start):
    """The nearest workspace.blood at or above `start`, else the nearest package.blood."""
    start = Path(start).resolve()
    if start.is_file():
        start = start.parent
    folders = [start, *start.parents]
    for name in MANIFESTS:
        for folder in folders:
            if (folder / name).is_file():
                return folder
    return None


def load(root):
    project = Project(root)
    for name in MANIFESTS:
        manifest = root / name
        if manifest.is_file() and not project.version:
            pin = re.search(r'\btoolchain\s*:\s*"v?(\d+\.\d+\.\d+)"', _code(manifest))
            if pin:
                project.version, project.version_from = pin[1], name
    for path in _walk(root):
        if path.name == "package.blood":
            for name in _dep_names(_code(path)):
                project.packages.setdefault(name, None)
    lock = root / "package.lock"
    if lock.is_file():
        tags, commits, untagged = set(), {}, {}
        for entry in _code(lock).split("LockedDep")[1:]:
            fields = dict(reversed(re.findall(r'\b(name|url|ref|commit)\s*:\s*"([^"]+)"', entry)))
            if "name" not in fields or not OFFICIAL.fullmatch(fields.get("url", "")):
                continue
            name, ref, commit = fields["name"], fields.get("ref"), fields.get("commit")
            tag = re.fullmatch(r"refs/tags/v(\d+\.\d+\.\d+)", ref or "")
            if tag:
                project.packages[name] = tag[1]
                tags.add(tag[1])
                commits[commit] = tag[1]
            else:
                untagged[name] = ref, commit
        for name, (ref, commit) in untagged.items():
            # Dependencies of dependencies have only a commit, often the one of a tag next to them.
            project.packages[name] = commits.get(commit) if commit else None
            if not project.packages[name]:
                project.unresolved[name] = ref or commit
        if not project.version and len(tags) == 1:
            project.version, project.version_from = tags.pop(), "package.lock"
    return project


def _walk(root):
    for folder, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        for name in sorted(files):
            path = Path(folder, name)
            # Not a dangling link, and not a pipe that would block the read.
            if name.endswith(".blood") and path.is_file():
                yield path


def read_sources(root):
    root = Path(root)
    if root.is_dir():
        base, paths = root, _walk(root)
    elif root.is_file():
        base, paths = root.parent, [root]
    else:
        return []
    sources = []
    for path in paths:
        if path.name not in MANIFESTS and path.stat().st_size <= MAX_SOURCE_BYTES:
            sources.append(Source(path.relative_to(base).as_posix(), path.read_text(encoding="utf-8", errors="replace")))
    return sources
