"""Tests for `lookback verify`.

The Live class needs a real toolchain. It takes the binaries in LOOKBACK_BLOOD
(separated like PATH), or `blood` from PATH. LOOKBACK_OFFLINE=1 skips the repros
that download packages.
"""

import json
import os
import shutil
import subprocess
import sys
import time
import unittest
from unittest import mock

from lookback import db, verify
from tests.helpers import WINDOWS, TempCase, lookback, lookback_json

BINARIES = [b for b in os.environ.get("LOOKBACK_BLOOD", "").split(os.pathsep) if b] or (
    ["blood"] if shutil.which("blood") else [])


def choice(name, stop="Complete", detail="", refusal=""):
    seen = None if refusal else {"stop": stop, "ran": 1, "detail": detail}
    return {"name": f"repro.{name}", "cases": 1, "refusal": refusal, "observation": seen}


CONTROL = choice("control: a")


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
        self.assertEqual(self.judge(CONTROL, fixed), ("ok", "refused, live_view"))
        other = choice("bug: b", refusal="[check] rejected unbound_name: no")
        self.assertEqual(self.judge(CONTROL, other), ("untestable", "refused, unbound_name"))
        wrong = choice("bug: b", refusal="[access] unsupported budget (repro:x)")
        self.assertEqual(self.judge(CONTROL, wrong, advisory="LB-09133"), ("affected", "refused, budget"))

    def test_traps(self):
        trap = choice("trap bounds_check: b", "Failed", "blood trap: bounds_check in x")
        self.assertEqual(self.judge(CONTROL, trap), ("ok", "traps, bounds_check"))
        self.assertEqual(self.judge(CONTROL, choice("trap bounds_check: b"))[0], "affected")
        other = choice("trap bounds_check: b", "Failed", "blood trap: integer_overflow in x")
        self.assertEqual(self.judge(CONTROL, other)[0], "untestable")

    def test_no_bug_test_ran(self):
        self.assertEqual(self.judge(choice("control: a"))[0], "untestable")

    def test_no_control_ran(self):
        for seen in (choice("bug: b"), choice("bug: b", "Failed", "assert failed")):
            self.assertEqual(self.judge(seen), ("untestable", "no control ran"))

    def test_nothing_ran_is_no_pass(self):
        empty = {"cases": 0, "observation": {"stop": "Complete", "ran": 0}}
        self.assertEqual(self.judge({**CONTROL, **empty}, choice("bug: b"))[0], "untestable")
        self.assertEqual(self.judge(CONTROL, {**choice("bug: b"), **empty}), ("untestable", "ran 0 of 0 cases"))
        partly = {**choice("bug: b"), "cases": 3}
        self.assertEqual(self.judge(CONTROL, partly), ("untestable", "ran 1 of 3 cases"))


class Report(unittest.TestCase):
    def test_good(self):
        refused = {"name": "repro.bug: b", "cases": 0, "refusal": "[check] rejected x: no", "observation": None}
        choices = [CONTROL, refused, choice("bug: c", "Failed", "assert failed")]
        self.assertEqual(verify._choices(json.dumps({"choices": choices})), choices)

    def assert_bad(self, text, message):
        with self.assertRaisesRegex(verify.VerifyError, message):
            verify._choices(text)

    def test_no_report(self):
        for text in ("", "null", "[]", "1", "{}", "{", '{"choices": []}', '{"choices": null}'):
            self.assert_bad(text, "gave no report")
        self.assert_bad('{"choices": {"a": 1}}', "no list of tests")

    def test_broken_tests(self):
        good = choice("bug: b")
        seen = good["observation"]
        for change, message in (
                ({"name": None}, "no name"), ({"refusal": 1}, "unknown refusal"),
                ({"observation": None}, "did not run"), ({"observation": []}, "did not run"),
                ({"observation": {**seen, "stop": None}}, "did not run"),
                ({"cases": None}, "number of cases"), ({"cases": "1"}, "number of cases"), ({"cases": True}, "number of cases"),
                ({"observation": {**seen, "ran": None}}, "number of cases"),
                ({"observation": {**seen, "ran": 1.0}}, "number of cases"),
                ({"observation": {**seen, "detail": 1}}, "unknown detail")):
            with self.subTest(change=change):
                self.assert_bad(json.dumps({"choices": [CONTROL, {**good, **change}]}), message)
        for key in ("cases", "observation"):
            self.assert_bad(json.dumps({"choices": [{k: v for k, v in good.items() if k != key}]}), "bad report")
        self.assert_bad('{"choices": [1]}', "no name")


class Children(TempCase):
    """What happens to the processes that verify starts."""

    def python(self, code, timeout=30):
        with mock.patch.object(verify, "TIMEOUT", timeout), mock.patch.object(verify, "GRACE", 0.5):
            return verify._run([sys.executable, "-c", code], self.dir)

    def test_secrets_stay_out(self):
        secrets = {name: "hunter2" for name in (
            "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "ACTIONS_RUNTIME_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
            "AWS_SECRET_ACCESS_KEY", "NPM_TOKEN", "SSH_AUTH_SOCK", "GIT_ASKPASS", "GITHUB_ENV", "GITHUB_PATH", "DATABASE_URL")}
        with mock.patch.dict(os.environ, {**secrets, "HTTPS_PROXY": "http://me:hunter2@proxy", "LC_ALL": "C"}):
            code, out, err = self.python("import json, os; print(json.dumps(dict(os.environ)))")
        self.assertEqual(code, 0, err)
        self.assertNotIn("hunter2", out)
        env = json.loads(out)
        self.assertEqual(env["PATH"], os.environ["PATH"])
        self.assertEqual((env["LC_ALL"], env["BLOOD_TOOLCHAIN"]), ("C", "local"))

    def test_a_proxy_without_a_password_is_kept(self):
        with mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://proxy:3128"}):
            self.assertEqual(verify._environment()["HTTPS_PROXY"], "http://proxy:3128")

    def test_timeout(self):
        self.assertEqual(self.python("import time; time.sleep(60)", timeout=0.5), (None, "", ""))

    @unittest.skipIf(WINDOWS, "needs sessions")
    def test_a_process_that_got_away_does_not_block(self):
        code = ("import subprocess, sys; p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(8)'], "
                "start_new_session=True)")
        started = time.monotonic()
        self.assertEqual(self.python(code, timeout=1), (None, "", ""))
        self.assertLess(time.monotonic() - started, 6)

    def test_kill_a_process_that_is_gone(self):
        process = subprocess.Popen([sys.executable, "-c", ""])
        process.wait()
        verify._kill(process)

    def test_kill_when_the_system_refuses(self):
        for error in (ProcessLookupError(), PermissionError()):
            process = mock.Mock(pid=1)
            process.kill.side_effect = error
            with mock.patch.object(os, "killpg", create=True, side_effect=error) as killpg, \
                    mock.patch.object(verify.signal, "SIGKILL", 9, create=True), mock.patch.object(os, "name", "posix"):
                verify._kill(process)
            killpg.assert_called_once_with(1, 9)
            process.kill.assert_called_once_with()

    def test_kill_when_taskkill_fails(self):
        for error in (FileNotFoundError(), subprocess.TimeoutExpired("taskkill", 1)):
            process = mock.Mock(pid=1)
            with mock.patch.object(verify.subprocess, "run", side_effect=error) as run, mock.patch.object(os, "name", "nt"):
                verify._kill(process)
            self.assertIn("timeout", run.call_args.kwargs)
            process.kill.assert_called_once_with()


class FakeBlood(TempCase):
    """A stand-in for blood, to test what verify does with the results."""

    def blood(self, version, passing):
        report = {"choices": [choice("control: a"), choice("bug: b", "Complete" if passing else "Failed", "assert failed")]}
        return self.write_blood(f"blood-{version}", version, report)

    def broken_blood(self, version):
        return self.write_blood(f"blood-{version}", version, {"choices": [choice("control: a", "Failed"), choice("bug: b")]})

    def test_update_that_measures_nothing(self):
        matrix = self.dir / "matrix.json"
        args = ("verify", "--matrix", matrix, "--only", "LB-07622", "--offline", "--blood", self.blood("1.0.0", True))
        code, _, err = lookback(*args, "--update")
        self.assertEqual((code, matrix.exists()), (2, False))
        self.assertIn("--offline skips LB-07622", err)
        self.assertEqual(lookback(*args)[0], 0)

    def test_update_without_any_answer(self):
        matrix = self.dir / "matrix.json"
        code, _, err = lookback("verify", "--matrix", matrix, "--blood", self.broken_blood("1.0.0"), "--update")
        self.assertEqual((code, matrix.exists()), (2, False))
        self.assertIn("no repro gave an answer on Blood 1.0.0", err)

    def test_partial_update_says_what_is_missing(self):
        matrix = self.dir / "matrix.json"
        args = ("verify", "--matrix", matrix, "--only", "LB-00917", "--blood", self.blood("1.0.0", True), "--update")
        code, got = lookback_json(*args)
        self.assertEqual((code, len(got["incomplete"]["1.0.0"])), (0, len(db.load()) - 1))
        self.assertIn("Blood 1.0.0 still has no result for LB-01982", lookback(*args)[1])

    def test_update_with_another_binary_needs_every_repro(self):
        matrix = self.dir / "matrix.json"
        args = ("verify", "--matrix", matrix, "--update")
        self.assertEqual(lookback(*args, "--blood", self.blood("1.0.0", True))[0], 0)
        before = matrix.read_bytes()
        # The same version, but another file.
        other = self.blood("1.0.0", False)
        for partial in (("--only", "LB-00917"), ("--offline",)):
            code, _, err = lookback(*args, "--blood", other, *partial)
            self.assertEqual((code, matrix.read_bytes()), (2, before), partial)
            self.assertIn("not the binary Blood 1.0.0 was recorded with", err)
            self.assertIn("without --only and --offline", err)
        self.assertEqual(lookback(*args, "--blood", other)[0], 0)
        saved = db.Matrix.load(matrix)
        self.assertEqual(saved.data["releases"]["1.0.0"]["binary_sha256"], verify.release_info(str(other))[1]["binary_sha256"])
        # With the recorded binary, a part is fine.
        self.assertEqual(lookback(*args, "--blood", other, "--only", "LB-00917")[0], 0)

    def test_newly_untestable(self):
        matrix = self.dir / "matrix.json"
        args = ("verify", "--matrix", matrix, "--only", "LB-00917", "--only", "LB-01982")
        lookback(*args, "--blood", self.blood("1.0.0", True), "--update")
        recorded = db.Matrix.load(matrix)
        recorded.data["results"]["LB-01982"]["1.0.0"]["status"] = "untestable"
        recorded.save(matrix)
        bad = self.broken_blood("1.0.1")
        code, got = lookback_json(*args, "--blood", bad)
        # LB-01982 gave no answer before either.
        self.assertEqual((code, got["newly_untestable"]), (1, {"1.0.1": ["LB-00917"]}))
        self.assertIn("newly untestable on Blood 1.0.1: LB-00917", lookback(*args, "--blood", bad)[1])
        # A release that is in the matrix, so that it can be updated.
        recorded.record("1.0.1", verify.release_info(str(bad))[1], {"LB-01982": ("ok", "e")})
        recorded.save(matrix)
        code, got = lookback_json(*args, "--blood", bad, "--update")
        self.assertEqual((code, got["updated"], got["newly_untestable"]), (1, True, {"1.0.1": ["LB-00917", "LB-01982"]}))
        self.assertEqual(db.Matrix.load(matrix).status("LB-00917", "1.0.1"), "untestable")
        # Now it is recorded, and no news.
        self.assertEqual(lookback(*args, "--blood", bad)[0], 0)

    def test_manifest_by_release(self):
        a = {a.id: a for a in db.load()}["LB-07622"]
        seen = {}

        def run(command, cwd):
            with open(os.path.join(cwd, "package.blood"), encoding="utf-8") as f:
                seen[command[0]] = f.read()
            return 1, "", ""

        with mock.patch.object(verify, "_run", run):
            for version in ("0.0.19", "0.0.26", "0.0.27", "0.1.0"):
                self.assertEqual(verify.run_repro(a, version, version), ("untestable", "blood pkg lock failed"))
        self.assertEqual(seen["0.0.19"], seen["0.0.26"])
        self.assertEqual(seen["0.0.27"], seen["0.1.0"])
        self.assertNotIn("source: .Blood, caps: [.Clock, .Fs, .Stdio] }]", seen["0.0.26"])
        self.assertIn('Grant { via: ["sql.sqlite", "bsqlite"], source: .Blood, caps: [.Clock, .Fs, .Random, .Stdio] }', seen["0.0.27"])

    def test_a_development_build_is_not_the_release(self):
        with self.assertRaisesRegex(verify.VerifyError, "--version printed"):
            verify.release_info(str(self.blood("1.0.0-dev", True)))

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
