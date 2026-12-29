#!/usr/bin/env python3
"""Builds a release archive that brings its own Python, and tests it.

  scripts/bundle.py build linux-x86_64     # writes dist/lookback-X.Y.Z-linux-x86_64.tar.gz
  scripts/bundle.py test dist/lookback-X.Y.Z-linux-x86_64.tar.gz

An archive has the layout of a checkout plus python/, and bin/lookback starts
that Python. The build needs uv, which downloads it. The test has to run on the
platform the archive is for.
"""

import argparse
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from lookback import __version__  # noqa: E402

PYTHON = "3.13"
TARGETS = {
    "linux-x86_64": "linux-x86_64-gnu",
    "linux-arm64": "linux-aarch64-gnu",
    "macos-x86_64": "macos-x86_64-none",
    "macos-arm64": "macos-aarch64-none",
    "windows-x86_64": "windows-x86_64-none",
    "windows-arm64": "windows-aarch64-none",
}
# Parts of Python that a command line tool has no use for. lib/ is also Lib/ on Windows,
# so a pattern for one must not match a module in the other.
UNUSED = ("include", "share", "tcl", "libs", "Scripts", "DLLs/tcl*", "DLLs/tk*", "DLLs/_tkinter*", "DLLs/_test*",
          "lib/pkgconfig", "lib/tcl[0-9]*", "lib/tk[0-9]*", "lib/itcl[0-9]*", "lib/thread[0-9]*", "lib/libtcl*", "lib/libtk*",
          "{lib}/test", "{lib}/idlelib", "{lib}/tkinter", "{lib}/turtledemo", "{lib}/ensurepip",
          "{lib}/site-packages/*", "{lib}/config-*", "{lib}/lib-dynload/_tkinter*", "{lib}/lib-dynload/_test*",
          "bin/pip*", "bin/idle*", "bin/pydoc*", "bin/*-config")

SH = """\
#!/bin/sh
self=$0
while [ -L "$self" ]; do
    link=$(readlink "$self")
    case $link in
        /*) self=$link ;;
        *) self=$(dirname "$self")/$link ;;
    esac
done
root=$(CDPATH='' cd -- "$(dirname "$self")/.." && pwd -P) || exit 2
exec "$root/python/bin/python3" -I -B "$root/bin/lookback.py" "$@"
"""
CMD = '@"%~dp0..\\python\\python.exe" -I -B "%~dp0lookback.py" %*\r\n'


def write(path, text, mode=0o644):
    path.write_text(text, encoding="utf-8", newline="")
    path.chmod(mode)


def add_python(target, folder):
    with tempfile.TemporaryDirectory(prefix="lookback-") as temp:
        subprocess.run(["uv", "python", "install", "--no-config", "--no-bin", "--install-dir", temp,
                        f"cpython-{PYTHON}-{TARGETS[target]}"], check=True)
        # Not the link uv leaves next to it, which is named after the minor version.
        found = list(Path(temp).glob(f"cpython-{PYTHON}.*"))
        if len(found) != 1:
            sys.exit(f"bundle: expected one Python, got {[p.name for p in found]}")
        shutil.copytree(found[0], folder, symlinks=True)
    lib = "Lib" if target.startswith("windows") else f"lib/python{PYTHON}"
    for pattern in UNUSED:
        for path in folder.glob(pattern.format(lib=lib)):
            shutil.rmtree(path) if path.is_dir() and not path.is_symlink() else path.unlink()


def build(target, out):
    windows = target.startswith("windows")
    name = f"lookback-{__version__}-{target}"
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="lookback-") as temp:
        root = Path(temp, name)
        skip = shutil.ignore_patterns("__pycache__", ".blood")
        shutil.copytree(REPO / "lookback", root / "lookback", ignore=skip)
        shutil.copytree(REPO / "advisories", root / "advisories", ignore=skip)
        for file in ("README.md", "LICENSE"):
            shutil.copy(REPO / file, root)
        (root / "bin").mkdir()
        shutil.copy(REPO / "bin/lookback", root / "bin/lookback.py")
        if windows:
            write(root / "bin/lookback.cmd", CMD)
        else:
            write(root / "bin/lookback", SH, 0o755)
        add_python(target, root / "python")
        return Path(shutil.make_archive(str(out.resolve() / name), "zip" if windows else "gztar", temp, name))


def test(archive):
    """Runs the unpacked archive the way a user would, without another Python on PATH."""
    with tempfile.TemporaryDirectory(prefix="lookback test ") as temp:
        temp = Path(temp).resolve()
        if archive.suffix == ".zip":
            with zipfile.ZipFile(archive) as z:
                z.extractall(temp)
        else:
            with tarfile.open(archive) as tar:
                tar.extractall(temp, filter="tar")
        root = temp / archive.name.removesuffix(".zip").removesuffix(".tar.gz")
        for file in ("README.md", "LICENSE", "advisories/matrix.json"):
            if not (root / file).is_file():
                sys.exit(f"bundle: {file} is missing")
        elsewhere = temp / "elsewhere"
        elsewhere.mkdir()
        if os.name == "nt":
            command, env = root / "bin/lookback.cmd", {**os.environ, "PATH": os.environ["SYSTEMROOT"] + "\\System32"}
        else:
            # Through a link, since that is how it gets onto PATH.
            command, env = temp / "lookback", {"PATH": "/usr/bin:/bin"}
            command.symlink_to(root / "bin/lookback")
        for args, code, want in (
                (["--version"], 0, f"lookback {__version__}"),
                (["list"], 0, "LB-00917"),
                (["check", "--version", "0.0.25"], 0, "Blood 0.0.25 (from --version)"),
                (["check", "--version", "0.0.25", "--fail-on", "critical"], 1, "failing"),
                (["diff", "0.0.23", "0.0.24"], 0, "Introduced:")):
            done = subprocess.run([command, *args], cwd=elsewhere, env=env, capture_output=True, text=True)
            if done.returncode != code or want not in done.stdout:
                sys.exit(f"bundle: lookback {' '.join(args)} exited with {done.returncode}\n{done.stdout}{done.stderr}")
            print(f"ok: lookback {' '.join(args)}")


def main():
    p = argparse.ArgumentParser(prog="bundle")
    sub = p.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build", help="write an archive")
    b.add_argument("target", choices=TARGETS)
    b.add_argument("--out", type=Path, default=REPO / "dist")
    t = sub.add_parser("test", help="unpack an archive and run it")
    t.add_argument("archive", type=Path)
    args = p.parse_args()
    if args.command == "build":
        archive = build(args.target, args.out)
        print(f"{archive} ({archive.stat().st_size / 1e6:.1f} MB)")
    else:
        test(args.archive)


if __name__ == "__main__":
    main()
