import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from lookback import cli

REPO = Path(__file__).resolve().parent.parent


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
        path.write_text(text)
        return path
