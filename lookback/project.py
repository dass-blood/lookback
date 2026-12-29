"""Finds a Blood project, the release it pins and the packages it uses."""

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from .source import Source

MANIFESTS = ("workspace.blood", "package.blood")
SKIP_DIRS = {".git", ".blood", "node_modules", "target"}
MAX_SOURCE_BYTES = 2_000_000


@dataclass
class Project:
    root: Path
    version: str | None = None
    version_from: str | None = None
    packages: dict = field(default_factory=dict)  # name -> release tag in the lock, or None


def _code(path):
    """File contents without comments. Strings stay, since that is where the values are."""
    text = path.read_text(encoding="utf-8", errors="replace")
    return re.sub(r'("(?:\\.|[^"\\])*")|//[^\n]*', lambda m: m[1] or "", text)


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
            for name in re.findall(r'\bDep\s*\{\s*name\s*:\s*"([^"]+)"', _code(path)):
                project.packages.setdefault(name, None)
    lock = root / "package.lock"
    if lock.is_file():
        tags = set()
        for entry in _code(lock).split("LockedDep")[1:]:
            name = re.search(r'\bname\s*:\s*"([^"]+)"', entry)
            tag = re.search(r'\bref\s*:\s*"refs/tags/v(\d+\.\d+\.\d+)"', entry)
            official = re.search(r'\burl\s*:\s*"https://github\.com/anomalyco/blood(\.git)?"', entry)
            if name and official:
                project.packages[name[1]] = tag[1] if tag else None
                if tag:
                    tags.add(tag[1])
        if not project.version and len(tags) == 1:
            project.version, project.version_from = tags.pop(), "package.lock"
    return project


def _walk(root):
    for folder, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        for name in sorted(files):
            if name.endswith(".blood"):
                yield Path(folder, name)


def read_sources(root):
    root = Path(root)
    base = root if root.is_dir() else root.parent
    sources = []
    for path in _walk(root) if root.is_dir() else [root]:
        if path.name not in MANIFESTS and path.stat().st_size <= MAX_SOURCE_BYTES:
            sources.append(Source(path.relative_to(base).as_posix(), path.read_text(encoding="utf-8", errors="replace")))
    return sources
