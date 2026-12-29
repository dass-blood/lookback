import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from lookback import cli

REPO = Path(__file__).resolve().parent.parent
WINDOWS = os.name == "nt"


def script(name):
    """The command for a script of this repository. Windows doesn't read the #! line."""
    return [sys.executable, REPO / name] if WINDOWS else [REPO / name]


def fake_blood(version, report):
    """A stand-in for blood as a shell script, with a fixed answer to `blood test`."""
    return ("#!/bin/sh\n"
            f'if [ "$1" = --version ]; then echo "blood {version} (test)"; exit; fi\n'
            f"cat <<'EOF'\n{json.dumps(report)}\nEOF\n")


def run(main, *args):
    """Runs a CLI in this process: (exit code, stdout, stderr)."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = main([str(a) for a in args])
        except SystemExit as e:
            code = e.code
    return code, out.getvalue(), err.getvalue()


def lookback(*args):
    return run(cli.main, *args)


def lookback_json(*args):
    code, out, err = lookback(*args, "--json")
    return code, json.loads(out) if out else None


class TempCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="lookback-test-")
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)

    def write(self, name, text):
        path = self.dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
        return path

    def program(self, name, sh, cmd):
        """Writes an executable, as a shell script or as a batch file."""
        path = self.write(f"{name}.cmd", cmd) if WINDOWS else self.write(name, sh)
        path.chmod(0o755)
        return path

    def write_blood(self, name, version, report):
        answer = json.dumps(report)
        if WINDOWS:
            self.write(f"{name}.json", answer)
        # The answer is in the comment too, so that another answer is another binary.
        return self.program(name, fake_blood(version, report), (
            f"@rem {answer}\n"
            f'@if "%~1"=="--version" (echo blood {version} ^(test^)) else (type "%~dpn0.json")\n'))
