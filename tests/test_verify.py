"""Tests for `lookback verify`.

The Live class needs a real toolchain. It takes the binaries in LOOKBACK_BLOOD
(separated like PATH), or `blood` from PATH. LOOKBACK_OFFLINE=1 skips the repros
that download packages.
"""

import os
import shutil
import unittest
from unittest import mock

from lookback import db, verify
from tests.helpers import TempCase, lookback, lookback_json

BINARIES = [b for b in os.environ.get("LOOKBACK_BLOOD", "").split(os.pathsep) if b] or (
    ["blood"] if shutil.which("blood") else [])


def choice(name, stop="Complete", detail="", refusal=""):
    seen = None if refusal else {"stop": stop, "ran": 1, "detail": detail}
    return {"name": f"repro.{name}", "cases": 1, "refusal": refusal, "observation": seen}


class Judge(unittest.TestCase):
    def judge(self, *choices, advisory="LB-00917"):
        found = {a.id: a for a in db.load()}[advisory]
        return verify.judge(found, list(choices))

    def test_passing(self):
        self.assertEqual(self.judge(choice("control: a"), choice("bug: b")), ("ok", "tests pass"))

    def test_failing(self):
        detail = "blood failure: assert failed in repro:repro.x (repro.blood:7)\n1 != 0\n"
        got = self.judge(choice("control: a"), choice("bug: b", "Failed", detail))
        self.assertEqual(got, ("affected", "repro.blood:7 assert failed, 1 != 0"))

    def test_failing_control_decides_nothing(self):
        got = self.judge(choice("bug: b", "Failed", "assert failed"), choice("control: a", "Failed"))
        self.assertEqual(got[0], "untestable")

    def test_refusals(self):
        fixed = choice("bug: b", refusal="[access] rejected live_view: no")
        self.assertEqual(self.judge(fixed), ("ok", "refused, live_view"))
        other = choice("bug: b", refusal="[check] rejected unbound_name: no")
        self.assertEqual(self.judge(other), ("untestable", "refused, unbound_name"))
        wrong = choice("bug: b", refusal="[access] unsupported budget (repro:x)")
        self.assertEqual(self.judge(wrong, advisory="LB-09133"), ("affected", "refused, budget"))

    def test_traps(self):
        trap = choice("trap bounds_check: b", "Failed", "blood trap: bounds_check in x")
        self.assertEqual(self.judge(trap), ("ok", "traps, bounds_check"))
        self.assertEqual(self.judge(choice("trap bounds_check: b"))[0], "affected")
        other = choice("trap bounds_check: b", "Failed", "blood trap: integer_overflow in x")
        self.assertEqual(self.judge(other)[0], "untestable")

    def test_no_bug_test_ran(self):
        self.assertEqual(self.judge(choice("control: a"))[0], "untestable")


class FakeBlood(TempCase):
    """A stand-in for blood, to test what verify does with the results."""

    def blood(self, version, passing):
        report = {"choices": [choice("control: a"), choice("bug: b", "Complete" if passing else "Failed", "assert failed")]}
        return self.write_blood(f"blood-{version}", version, report)

    def test_update_then_mismatch(self):
        matrix = self.dir / "matrix.json"
        args = ("verify", "--only", "LB-00917", "--matrix", matrix)
        bad, good = self.blood("1.0.0", False), self.blood("1.0.1", True)
        code, got = lookback_json(*args, "--blood", bad, "--blood", good)
        self.assertEqual((code, matrix.exists()), (0, False))
        self.assertEqual([r["results"][0]["verdict"] for r in got["reports"]], ["new", "new"])
        lookback(*args, "--blood", good, "--blood", bad, "--update")
        saved = db.Matrix.load(matrix)
        self.assertEqual([saved.status("LB-00917", v) for v in ("1.0.0", "1.0.1")], ["affected", "fixed"])
        self.assertEqual(lookback(*args, "--blood", bad, "--blood", good)[0], 0)
        code, out, _ = lookback(*args, "--blood", self.blood("1.0.1", False))
        self.assertEqual(code, 1)
        self.assertIn("(recorded: fixed)", out)
        self.assertIn("not the binary the matrix was recorded with", out)

    def test_update_keeps_to_one_platform(self):
        matrix = self.dir / "matrix.json"
        recorded = db.Matrix()
        recorded.record("1.0.0", {"platform": "plan9-mips"}, {"LB-00917": ("ok", "e")})
        recorded.save(matrix)
        before = matrix.read_bytes()
        args = ("verify", "--only", "LB-00917", "--matrix", matrix, "--blood", self.blood("1.0.1", True))
        code, _, err = lookback(*args, "--update")
        self.assertEqual(code, 2)
        self.assertIn("measured on plan9-mips", err)
        self.assertEqual(matrix.read_bytes(), before)
        self.assertEqual(lookback(*args)[0], 0)

    def test_repros_do_not_share_a_store(self):
        with mock.patch.dict(os.environ, {"BLOOD_DB": "x", "BLOOD_STD_STORE": "x", "BLOOD_CC": "cc"}):
            env = verify._environment()
        self.assertEqual(("BLOOD_DB" in env, "BLOOD_STD_STORE" in env, env["BLOOD_CC"]), (False, False, "cc"))

    def test_errors(self):
        self.assertEqual(lookback("verify", "--blood", self.dir / "none")[0], 2)
        self.assertEqual(lookback("verify", "--only", "LB-1")[0], 2)
        not_blood = self.program("other", "#!/bin/sh\necho hello\n", "@echo hello\n")
        self.assertIn("--version printed", lookback("verify", "--blood", not_blood)[2])
        self.assertEqual(lookback("verify", "--blood", not_blood, "--jobs", "0")[0], 2)
        with mock.patch("subprocess.Popen", side_effect=OSError(8, "Exec format error")):
            code, _, err = lookback("verify", "--blood", not_blood)
        self.assertEqual(code, 2)
        self.assertRegex(err, r"^lookback: cannot run .*: Exec format error\n$")


@unittest.skipUnless(BINARIES, "no blood on PATH and LOOKBACK_BLOOD is not set")
class Live(unittest.TestCase):
    def test_matrix_matches_reality(self):
        args = [x for b in BINARIES for x in ("--blood", b)]
        if os.environ.get("LOOKBACK_OFFLINE") == "1":
            args.append("--offline")
        code, got = lookback_json("verify", *args)
        for report in got["reports"]:
            with self.subTest(blood=report["version"]):
                self.assertIn(report["version"], db.Matrix.load().releases)
                self.assertEqual([r for r in report["results"] if r["verdict"] != "match"], [])
                self.assertEqual(len(report["results"]) + len(got["skipped"]), len(db.load()))
        self.assertEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
