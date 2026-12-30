import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from lookback import db, project
from tests.helpers import REPO, WINDOWS, TempCase, lookback, lookback_json, script

LOCK = """Lock {
  deps: [
    LockedDep {
      name: "diff"
      url: "https://github.com/anomalyco/blood.git"
      ref: "refs/tags/v%s"
      path: "pkg/diff"
    }
  ]
}
"""


def find_bash():
    """On Windows a plain `bash` can be the one of WSL. Runners use the one of Git."""
    if WINDOWS:
        return Path(shutil.which("git")).parents[1] / "bin/bash.exe"
    return "bash"


def ids(rows):
    return {r["id"] for r in rows}


class Check(TempCase):
    def pin(self, version, extra=""):
        self.write("package.blood", f'Package {{ name: "app", toolchain: "{version}"{extra} }}\n')

    def test_reads_the_pin(self):
        self.pin("0.0.25")
        code, got = lookback_json("check", self.dir)
        self.assertEqual((code, got["version"], got["version_from"]), (0, "0.0.25", "package.blood"))
        self.assertIn("LB-00917", ids(got["advisories"]))
        self.assertNotIn("LB-04410", ids(got["advisories"]))

    def test_workspace_pin_wins_from_a_member_folder(self):
        self.write("workspace.blood", 'Workspace {\n  members: ["app"]\n  // toolchain: "0.0.19"\n  toolchain: "0.0.24"\n}\n')
        self.write("app/package.blood", 'Package { name: "app" }\n')
        _, got = lookback_json("check", self.dir / "app")
        self.assertEqual((got["version"], got["version_from"]), ("0.0.24", "workspace.blood"))

    def test_lock_is_used_without_a_pin(self):
        self.write("package.blood", 'Package { name: "app", deps: [Dep { name: "diff", source: .Blood }] }\n')
        self.write("package.lock", LOCK % "0.0.23")
        _, got = lookback_json("check", self.dir)
        self.assertEqual((got["version"], got["version_from"]), ("0.0.23", "package.lock"))
        self.assertIn("LB-05233", ids(got["advisories"]))

    def test_package_advisory_follows_the_locked_release(self):
        self.pin("0.0.25", ', deps: [Dep { name: "diff", source: .Blood }]')
        self.assertNotIn("LB-05233", ids(lookback_json("check", self.dir)[1]["advisories"]))
        self.write("package.lock", LOCK % "0.0.23")
        row = [a for a in lookback_json("check", self.dir)[1]["advisories"] if a["id"] == "LB-05233"]
        self.assertEqual(row[0]["measured_on"], "0.0.23")

    def test_unmeasured_package_release(self):
        self.pin("0.0.23", ', deps: [Dep { name: "diff", source: .Blood }]')
        self.write("package.lock", LOCK % "0.0.99")
        code, got = lookback_json("check", self.dir)
        self.assertEqual((code, got["unmeasured_packages"]), (0, {"diff": "0.0.99"}))
        row = [a for a in got["advisories"] if a["id"] == "LB-05233"][0]
        self.assertEqual(row["measured_on"], "0.0.23")
        self.assertIn("locked to 0.0.99", row["note"])
        self.assertIn("No measurements for `diff` 0.0.99", lookback("check", self.dir)[1])
        code, _, err = lookback("check", self.dir, "--fail-on", "critical", "--hits-only")
        self.assertEqual(code, 2)
        self.assertIn("`diff` 0.0.99", err)
        self.assertEqual(lookback("check", self.dir, "--fail-on", "critical", "--hits-only", "--ignore", "LB-05233")[0], 0)

    def test_locked_package_without_a_release(self):
        # sql.migrate loses data on 0.0.25 and earlier, and nothing in the lock says which one this is.
        self.pin("0.0.26", ', deps: [Dep { name: "sql", source: .Blood }]')
        for ref, want in (('ref: "refs/heads/dev"', "refs/heads/dev"), ('commit: "635fdfc3"', "635fdfc3"),
                          ('ref: "refs/tags/v0.0.27-rc1"', "refs/tags/v0.0.27-rc1"), ("", None)):
            self.write("package.lock", (LOCK % "x").replace('"diff"', '"sql"').replace('ref: "refs/tags/vx"', ref))
            code, got = lookback_json("check", self.dir)
            self.assertEqual((code, got["unresolved_packages"], got["unmeasured_packages"]), (0, {"sql": want}, {}))
            self.assertIn("Cannot tell the release of `sql` from package.lock", lookback("check", self.dir)[1])
            code, out, err = lookback("check", self.dir, "--fail-on", "critical", "--hits-only")
            self.assertEqual((code, out), (2, ""))
            self.assertIn(f"cannot tell the release of `sql` ({want or 'an unknown commit'})", err)
            args = ("check", self.dir, "--fail-on", "critical", "--hits-only", "--ignore", "LB-07622")
            self.assertEqual(lookback(*args)[0], 0)
        self.pin("0.0.25", ', deps: [Dep { name: "sql", source: .Blood }]')
        row = [a for a in lookback_json("check", self.dir)[1]["advisories"] if a["id"] == "LB-07622"][0]
        self.assertIn("locked to an unknown commit, which is not a release", row["note"])

    def test_locked_package_with_the_commit_of_a_release(self):
        self.pin("0.0.26", ', deps: [Dep { name: "sql.sqlite", source: .Blood }]')
        dep = '  LockedDep {\n    name: "%s"\n    url: "https://github.com/anomalyco/blood"\n%s    commit: "%s"\n  }\n'
        tag = '    ref: "refs/tags/v0.0.25"\n'
        self.write("package.lock", "Lock {\n" + dep % ("sql", "", "abc") + dep % ("sql.sqlite", tag, "abc") + "}\n")
        got = project.load(self.dir)
        self.assertEqual((got.packages["sql"], got.unresolved), ("0.0.25", {}))
        self.assertIn("LB-07622", ids(lookback_json("check", self.dir)[1]["advisories"]))
        self.write("package.lock", "Lock {\n" + dep % ("sql", "", "def") + dep % ("sql.sqlite", tag, "abc") + "}\n")
        self.assertEqual(project.load(self.dir).unresolved, {"sql": "def"})

    def test_unmeasured_compiler_with_a_measured_package(self):
        self.pin("0.0.99", ', deps: [Dep { name: "sql", source: .Blood }]')
        self.write("package.lock", (LOCK % "0.0.25").replace('"diff"', '"sql"'))
        _, got = lookback_json("check", self.dir)
        self.assertEqual((got["measured"], ids(got["advisories"])), (False, {"LB-07622"}))
        code, out, _ = lookback("check", self.dir)
        self.assertEqual(code, 0)
        self.assertIn("No measurements for this release.", out)
        self.assertIn("1 advisories apply to locked packages, 0 with a matching pattern", out)
        self.assertIn("LB-07622  critical", out)
        self.assertIn("measured on the locked package release, 0.0.25", out)
        self.write("package.lock", (LOCK % "0.0.98").replace('"diff"', '"sql"'))
        out = lookback("check", self.dir)[1]
        self.assertIn("No measurements for `sql` 0.0.98 from package.lock.\n", out)
        self.assertNotIn("instead", out)

    def without(self, version, *advisory_ids):
        """The matrix with some results taken out."""
        matrix = db.Matrix.load()
        for advisory_id in advisory_ids:
            del matrix.data["results"][advisory_id][version]
        patch = mock.patch.object(db.Matrix, "load", lambda path=None: matrix)
        patch.start()
        self.addCleanup(patch.stop)

    def test_release_with_missing_results(self):
        self.without("0.0.25", "LB-00917", "LB-07622")
        self.pin("0.0.25")
        code, got = lookback_json("check", self.dir)
        # The project doesn't use sql.
        self.assertEqual((code, got["missing"]), (0, ["LB-00917"]))
        self.assertIn("Not measured: LB-00917 on 0.0.25", lookback("check", self.dir)[1])
        for args in ((), ("--hits-only",)):
            code, out, err = lookback("check", self.dir, "--fail-on", "critical", *args)
            self.assertEqual((code, out), (2, ""))
            self.assertIn("not measured: LB-00917 on 0.0.25", err)
        args = ("check", self.dir, "--fail-on", "critical", "--hits-only", "--ignore", "LB-00917")
        self.assertEqual(lookback(*args)[0], 0)
        self.pin("0.0.26", ', deps: [Dep { name: "sql", source: .Blood }]')
        self.write("package.lock", (LOCK % "0.0.25").replace('"diff"', '"sql"'))
        self.assertEqual(lookback_json("check", self.dir)[1]["missing"], ["LB-07622"])
        self.assertIn("LB-07622 on 0.0.25", lookback("check", self.dir, "--fail-on", "critical", "--hits-only")[2])

    def test_dependency_fields_in_any_order(self):
        for dep in ('source: .Blood, name: "diff"', 'source: .Git { url: "}", tag: "v1" }, name: "diff"',
                    'caps: [.Clock]\n name : "diff"'):
            self.pin("0.0.23", f', deps: [Dep {{ {dep} }}, Dep {{ name: "csv" }}]')
            self.assertEqual(set(project.load(self.dir).packages), {"diff", "csv"}, dep)
        self.pin("0.0.23", ', grants: [Grant { name: "diff" }], deps: [Dep { source: .X { name: "diff" } }]')
        self.assertEqual(project.load(self.dir).packages, {})

    def test_package_advisory_needs_the_package(self):
        self.pin("0.0.23")
        self.assertNotIn("LB-05233", ids(lookback_json("check", self.dir)[1]["advisories"]))

    def test_version_flag_without_a_project(self):
        code, got = lookback_json("check", self.dir, "--version", "v0.0.23")
        self.assertEqual((code, got["version"]), (0, "0.0.23"))
        note = [a["note"] for a in got["advisories"] if a["id"] == "LB-05233"]
        self.assertIn("diff", note[0])

    def test_hints(self):
        self.pin("0.0.25")
        self.write("src/app.blood", "namespace app\nfn f() { g(v, h(mut v)) }\n")
        code, got = lookback_json("check", self.dir)
        first = got["advisories"][0]
        self.assertEqual(first["id"], "LB-00917")
        self.assertEqual((first["hints"][0]["path"], first["hints"][0]["line"]), ("src/app.blood", 2))
        _, out, _ = lookback("check", self.dir)
        self.assertIn("hint: src/app.blood:2:", out)
        self.assertIn("They can be wrong", out)

    def test_fail_on(self):
        self.pin("0.0.25")
        self.assertEqual(lookback("check", self.dir)[0], 0)
        self.assertEqual(lookback("check", self.dir, "--fail-on", "critical")[0], 1)
        self.assertEqual(lookback("check", self.dir, "--fail-on", "high", "--hits-only")[0], 0)
        self.write("app.blood", "fn f() { g(v, h(mut v)) }\n")
        self.assertEqual(lookback("check", self.dir, "--fail-on", "high", "--hits-only")[0], 1)
        self.assertEqual(
            lookback("check", self.dir, "--fail-on", "high", "--hits-only", "--ignore", "LB-00917")[0], 0)

    def test_unmeasured_release(self):
        self.pin("0.0.99")
        code, out, _ = lookback("check", self.dir)
        self.assertEqual(code, 0)
        self.assertIn("No measurements", out)
        self.assertFalse(lookback_json("check", self.dir)[1]["measured"])
        code, _, err = lookback("check", self.dir, "--fail-on", "critical")
        self.assertEqual(code, 2)
        self.assertIn("no measurements for Blood 0.0.99", err)

    def test_errors(self):
        self.assertEqual(lookback("check", self.dir / "missing")[0], 2)
        self.write("package.blood", 'Package { name: "app" }\n')
        code, _, err = lookback("check", self.dir)
        self.assertEqual(code, 2)
        self.assertIn("does not pin a toolchain", err)
        self.assertEqual(lookback("check", self.dir, "--version", "latest")[0], 2)
        self.assertEqual(lookback("check", self.dir, "--version", "0.0.25", "--ignore", "LB-1")[0], 2)
        for count in ("0", "-1", "x"):
            self.assertEqual(lookback("check", self.dir, "--version", "0.0.25", f"--max-hints={count}")[0], 2)

    def test_ignored_advisory_is_not_listed_as_untestable(self):
        args = ("check", self.dir, "--version", "0.0.19")
        self.assertEqual(lookback_json(*args)[1]["untestable"], ["LB-11251"])
        self.assertEqual(lookback_json(*args, "--ignore", "LB-11251")[1]["untestable"], [])

    @unittest.skipIf(WINDOWS, "needs symbolic links and named pipes")
    def test_only_files_are_scanned(self):
        self.pin("0.0.25")
        (self.dir / "gone.blood").symlink_to("nowhere")
        pipe = self.dir / "pipe.blood"
        os.mkfifo(pipe)
        with mock.patch.object(Path, "read_text", side_effect=AssertionError("read a pipe")):
            self.assertEqual(project.read_sources(pipe), [])
        self.write("app.blood", "fn f() {}")
        self.assertEqual([s.path for s in project.read_sources(self.dir)], ["app.blood"])

    def test_unreadable_file(self):
        self.pin("0.0.25")
        with mock.patch.object(project, "read_sources", side_effect=PermissionError(13, "Permission denied", "a.blood")):
            code, _, err = lookback("check", self.dir)
        self.assertEqual(code, 2)
        self.assertRegex(err, r"^lookback: .*Permission denied: 'a\.blood'\n$")

    def test_store_and_dependencies_are_not_scanned(self):
        self.pin("0.0.25")
        self.write(".blood/x.blood", "g(v, h(mut v))")
        self.write("node_modules/x.blood", "g(v, h(mut v))")
        self.assertEqual(project.read_sources(self.dir), [])


class Diff(unittest.TestCase):
    def test_23_to_24(self):
        code, got = lookback_json("diff", "0.0.23", "0.0.24")
        self.assertEqual(code, 0)
        self.assertEqual(ids(got["fixes"]), {"LB-05233", "LB-05243", "LB-05942", "LB-05944"})
        self.assertEqual(ids(got["introduces"]), {"LB-08021", "LB-08305", "LB-08418", "LB-09133"})
        self.assertIn("LB-00917", ids(got["remains"]))

    def test_groups_agree_with_the_matrix(self):
        matrix = db.Matrix.load()
        for old in matrix.releases:
            for new in matrix.releases:
                _, got = lookback_json("diff", old, new)
                for a in db.load():
                    before = matrix.status(a.id, old) == "affected"
                    after = matrix.status(a.id, new) == "affected"
                    want = {(True, False): "fixes", (True, True): "remains", (False, True): "introduces"}.get((before, after))
                    if "untestable" in (matrix.status(a.id, old), matrix.status(a.id, new)):
                        want = "unknown"
                    found = [g for g in ("fixes", "remains", "introduces", "unknown") if a.id in ids(got[g])]
                    self.assertEqual(found, [want] if want else [], (a.id, old, new))

    def test_text(self):
        _, out, _ = lookback("diff", "v0.0.24", "v0.0.25")
        self.assertIn("Fixed: 1\n  LB-08021", out)
        self.assertIn("Introduced: 0", out)

    def test_unmeasured_release(self):
        code, _, err = lookback("diff", "0.0.25", "0.0.99")
        self.assertEqual(code, 2)
        self.assertIn("0.0.99", err)


class List(unittest.TestCase):
    def test_all(self):
        _, got = lookback_json("list")
        self.assertEqual(ids(got["advisories"]), {a.id for a in db.load()})

    def test_by_class(self):
        for cls in db.CLASSES:
            _, got = lookback_json("list", "--class", cls)
            self.assertTrue(got["advisories"])
            self.assertEqual({a["class"] for a in got["advisories"]}, {cls})

    def test_unknown_class(self):
        self.assertEqual(lookback("list", "--class", "nope")[0], 2)


class Entrypoints(TempCase):
    def test_script(self):
        done = subprocess.run([*script("bin/lookback"), "list"], capture_output=True, text=True, cwd=self.dir)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("LB-00917", done.stdout)

    @unittest.skipIf(WINDOWS, "needs a shell with pipes and >&-")
    def test_closed_output(self):
        tool = script("bin/lookback")[0]
        done = subprocess.run(["sh", "-c", 'exec "$0" list >&-', tool], capture_output=True, text=True)
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        read, write = os.pipe()
        os.close(read)
        done = subprocess.run([tool, "list"], stdout=write, stderr=subprocess.PIPE, text=True)
        os.close(write)
        self.assertEqual((done.returncode, done.stderr), (2, ""))

    def test_interrupt(self):
        with mock.patch.object(db, "load", side_effect=KeyboardInterrupt):
            self.assertEqual(lookback("list"), (130, "", "lookback: interrupted\n"))

    def run_action(self, **inputs):
        """Runs the shell block of action.yml the way a runner would."""
        text = (REPO / "action.yml").read_text(encoding="utf-8")
        shell = text.split("run: |\n", 1)[1]
        given = {"LOOKBACK_PATH": str(self.dir), "LOOKBACK_VERSION": "", "LOOKBACK_FAIL_ON": "",
                 "LOOKBACK_HITS_ONLY": "false", "LOOKBACK_IGNORE": "", **inputs}
        for name in given:
            self.assertIn(name + ":", text)
        env = {**os.environ, "GITHUB_ACTION_PATH": str(REPO), **given,
               "GITHUB_OUTPUT": str(self.dir / "outputs"), "GITHUB_STEP_SUMMARY": str(self.dir / "summary")}
        return subprocess.run([find_bash(), "-e", "-c", shell], env=env, capture_output=True, text=True)

    def test_action(self):
        self.write("package.blood", 'Package { name: "app", toolchain: "0.0.25" }\n')
        self.assertEqual(self.run_action().returncode, 0)
        self.assertEqual(self.run_action(LOOKBACK_FAIL_ON="critical").returncode, 1)
        self.assertEqual(self.run_action(LOOKBACK_FAIL_ON="critical", LOOKBACK_HITS_ONLY="true").returncode, 0)
        self.assertEqual(self.run_action(LOOKBACK_FAIL_ON="critical", LOOKBACK_VERSION="0.0.99").returncode, 2)
        self.assertEqual(
            self.run_action(LOOKBACK_FAIL_ON="critical",
                            LOOKBACK_IGNORE="LB-00917 LB-05452").returncode, 0)

    def test_action_outputs_and_summary(self):
        project = self.dir / "directory with spaces"
        shutil.copytree(REPO / "tests/fixtures/project", project)
        done = self.run_action(LOOKBACK_PATH=str(project), LOOKBACK_FAIL_ON="critical", LOOKBACK_HITS_ONLY="true")
        self.assertEqual(done.returncode, 1, done.stderr)
        outputs = dict(line.split("=", 1) for line in (self.dir / "outputs").read_text().splitlines())
        self.assertEqual(outputs["version"], "0.0.25")
        self.assertEqual(outputs["measured"], "true")
        self.assertGreater(int(outputs["advisory-count"]), 0)
        self.assertEqual(outputs["match-count"], "1")
        self.assertEqual(json.loads(outputs["failing-ids"]), ["LB-00917"])
        self.assertIn("**Threshold reached:** LB-00917", (self.dir / "summary").read_text(encoding="utf-8"))

    def test_action_rejects_bad_inputs(self):
        self.write("package.blood", 'Package { name: "app", toolchain: "0.0.25" }')
        for args in ({"LOOKBACK_HITS_ONLY": "yes"}, {"LOOKBACK_IGNORE": "--help"},
                     {"LOOKBACK_FAIL_ON": "severe"}, {"LOOKBACK_PATH": "--help"}):
            with self.subTest(args=args):
                self.assertEqual(self.run_action(**args).returncode, 2)
        self.assertFalse((self.dir / "outputs").exists())

    def test_action_unmeasured_release(self):
        self.assertEqual(self.run_action(LOOKBACK_VERSION="0.0.99").returncode, 0)
        self.assertIn("measured=false", (self.dir / "outputs").read_text().splitlines())
        self.assertIn("no measurements", (self.dir / "summary").read_text(encoding="utf-8"))

    def test_action_says_what_it_cannot_tell(self):
        self.write("package.blood", 'Package { name: "app", toolchain: "0.0.99", deps: [Dep { name: "sql", source: .Blood }] }')
        self.write("package.lock", (LOCK % "0.0.25").replace('"diff"', '"sql"'))
        self.assertEqual(self.run_action().returncode, 0)
        summary = (self.dir / "summary").read_text(encoding="utf-8")
        self.assertIn("This release has no measurements. 1 advisories apply to locked packages.", summary)
        self.assertIn("LB-07622", summary)
        self.write("package.lock", (LOCK % "x").replace('"diff"', '"sql"'))
        self.assertEqual(self.run_action().returncode, 0)
        self.assertIn("The release of some locked packages is unknown.", (self.dir / "summary").read_text(encoding="utf-8"))
        self.assertEqual(self.run_action(LOOKBACK_FAIL_ON="critical", LOOKBACK_VERSION="0.0.26").returncode, 2)

    def test_json_is_valid_for_every_release(self):
        for version in db.Matrix.load().releases:
            _, out, _ = lookback("check", self.dir, "--version", version, "--json")
            self.assertEqual(json.loads(out)["version"], version)


if __name__ == "__main__":
    unittest.main()
