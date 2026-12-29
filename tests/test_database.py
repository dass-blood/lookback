import re
import shutil
import unittest

from lookback import db, detect
from tests.helpers import TempCase


class Database(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.advisories = db.load()
        cls.matrix = db.Matrix.load()

    def test_every_folder_is_an_advisory(self):
        folders = sorted(p.name for p in db.ROOT.iterdir() if p.is_dir())
        self.assertEqual([a.id for a in self.advisories], folders)

    def test_every_class_is_covered(self):
        self.assertEqual({a.cls for a in self.advisories}, set(db.CLASSES))

    def test_matrix_covers_every_advisory_on_every_release(self):
        self.assertEqual(set(self.matrix.data["results"]), {a.id for a in self.advisories})
        for a in self.advisories:
            row = self.matrix.data["results"][a.id]
            self.assertEqual(sorted(row, key=db.version_key), self.matrix.releases, a.id)
            for version, entry in row.items():
                self.assertIn(entry["status"], db.STATUSES)
                self.assertTrue(entry["evidence"], (a.id, version))

    def test_every_release_records_the_binary(self):
        for version, info in self.matrix.data["releases"].items():
            self.assertTrue(info["banner"].startswith(f"blood {version} "))
            self.assertRegex(info["binary_sha256"], r"^[0-9a-f]{64}$")
            self.assertRegex(info["measured"], r"^\d{4}-\d\d-\d\d$")

    def test_every_advisory_was_seen_misbehaving(self):
        for a in self.advisories:
            seen = {self.matrix.status(a.id, v) for v in self.matrix.releases}
            self.assertIn("affected", seen, a.id)

    def test_labels_follow_from_the_order_of_releases(self):
        for a in self.advisories:
            affected = False
            for v in self.matrix.releases:
                status = self.matrix.status(a.id, v)
                affected = affected or status == "affected"
                self.assertNotEqual(status, "unaffected" if affected else "fixed", (a.id, v))

    def test_regressions_started_after_a_good_release(self):
        for a in self.advisories:
            if a.cls == "regression":
                measured = [s for s in (self.matrix.status(a.id, v) for v in self.matrix.releases)
                            if s != "untestable"]
                self.assertEqual(measured[0], "unaffected", a.id)

    def test_repros_have_a_control_and_a_bug_test(self):
        for a in self.advisories:
            text = a.repro.read_text(encoding="utf-8")
            self.assertTrue(text.startswith("namespace repro\n"), a.id)
            if a.closed_stdout:
                self.assertIn("pub fn main()", text)
                continue
            names = re.findall(r'^test "([^"]*)"', text, re.M)
            self.assertTrue(any(n.startswith("control: ") for n in names), a.id)
            self.assertTrue(any(re.match(r"bug: |trap \w+: ", n) for n in names), a.id)
            for n in names:
                self.assertRegex(n, r"^(control: |bug: |trap \w+: )", a.id)

    def test_package_repros_bring_their_manifest(self):
        for a in self.advisories:
            self.assertEqual(bool(a.package), (a.directory / "package.blood").is_file(), a.id)
            self.assertEqual(bool(a.package), a.network, a.id)

    def test_detector_flag_matches_the_code(self):
        self.assertEqual({a.id for a in self.advisories if a.detector}, set(detect.DETECTORS))


class Validation(TempCase):
    def copy(self, edit):
        folder = self.dir / "LB-00917"
        shutil.copytree(db.ROOT / "LB-00917", folder)
        path = folder / "advisory.toml"
        path.write_text(edit(path.read_text(encoding="utf-8")))
        return self.dir

    def assert_refused(self, edit, message):
        with self.assertRaisesRegex(db.DatabaseError, message):
            db.load(self.copy(edit))

    def test_unedited_copy_loads(self):
        self.assertEqual(db.load(self.copy(lambda t: t))[0].issue, 917)

    def test_bad_severity(self):
        self.assert_refused(lambda t: t.replace('"critical"', '"huge"'), "severity must be")

    def test_unknown_key(self):
        self.assert_refused(lambda t: "colour = 1\n" + t, "colour")

    def test_missing_key(self):
        self.assert_refused(lambda t: t.replace("workaround", "summary2"), "workaround must be")

    def test_broken_toml(self):
        self.assert_refused(lambda t: t + "<<<<<<< HEAD\n", r"advisory\.toml: ")

    def test_wrong_issue_for_id(self):
        self.assert_refused(lambda t: t.replace("issue = 917", "issue = 918"), "issue number")

    def test_empty_database(self):
        with self.assertRaisesRegex(db.DatabaseError, "no advisories"):
            db.load(self.dir)


class MatrixFile(TempCase):
    def test_broken_json(self):
        with self.assertRaisesRegex(db.DatabaseError, r"matrix\.json: "):
            db.Matrix.load(self.write("matrix.json", "{"))


class MatrixLabels(unittest.TestCase):
    def test_versions_sort_as_numbers(self):
        self.assertLess(db.version_key("0.0.9"), db.version_key("0.0.10"))
        with self.assertRaises(ValueError):
            db.version_key("0.0")

    def test_labels_do_not_depend_on_recording_order(self):
        m = db.Matrix()
        for version, outcome in (("0.0.10", "ok"), ("0.0.8", "ok"), ("0.0.9", "affected"), ("0.0.11", "untestable")):
            m.record(version, {}, {"X": (outcome, "e")})
        got = [m.status("X", v) for v in m.releases]
        self.assertEqual(got, ["unaffected", "affected", "fixed", "untestable"])
        self.assertEqual(m.fixed_in("X", "0.0.9"), "0.0.10")
        self.assertIsNone(m.fixed_in("X", "0.0.11"))


if __name__ == "__main__":
    unittest.main()
