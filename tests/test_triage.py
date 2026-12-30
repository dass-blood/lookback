"""Tests for scripts/triage.py. GitHub is a small server in this process."""

import hashlib
import http.server
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import threading
import tomllib
import unittest
import urllib.parse
from unittest import mock

from lookback import db, github, triage, verify
from tests.helpers import REPO, WINDOWS, TempCase, fake_blood, run, script
from tests.test_verify import choice

BODY = """**Version**
`blood 0.0.25`

**Minimal reproduction**

`package.blood`:

```blood
// the manifest
Package { name: "x" }
```

```blood
namespace x;

fn add(n: u64) -> u64 { n + 1 }

test "control_adds" { assert add(1) == 2 }
test "adds to the maximum" { assert add(3) == 5 }
```

**Expected vs actual**
The sum is \\"wrong\\" for 3.
"""


def issue(number, title="[compiler] A sum is wrong", labels=("bug", "miscompile"), body=BODY, state="open", **more):
    return {
        "number": number, "title": title, "labels": [{"name": name} for name in labels], "body": body,
        "state": state, "state_reason": "completed" if state == "closed" else None,
        "created_at": "2026-12-28T10:00:00Z", "html_url": f"https://github.com/anomalyco/blood/issues/{number}", **more,
    }


def mention(number, body, merged="2026-12-28T10:00:00Z", repo="anomalyco/blood"):
    return {"event": "cross-referenced", "source": {"issue": {
        "number": number, "body": body, "repository_url": f"https://api.github.com/repos/{repo}",
        "pull_request": {"merged_at": merged}}}}


def fenced(code, language="blood"):
    return f"```{language}\n{code}\n```\n"


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        self.server.seen.append((url.path, dict(urllib.parse.parse_qsl(url.query)), self.headers))
        answer = self.server.answers.get(self.path, self.server.answers.get(url.path))
        status, headers, body = answer if isinstance(answer, tuple) else (200 if answer is not None else 404, {}, answer)
        body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


class TriageCase(TempCase):
    """Answers for paths of the API go into self.answers, and self.dir is the database."""

    def setUp(self):
        super().setUp()
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.answers, self.server.seen = {}, []
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.host = f"http://127.0.0.1:{self.server.server_port}"
        for patch in (mock.patch.object(github, "API", self.host + "/api"),
                      mock.patch.dict(os.environ, {"GITHUB_TOKEN": "secret"})):
            patch.start()
            self.addCleanup(patch.stop)

    def answer(self, path, data):
        self.server.answers[f"/api/repos/anomalyco/blood/{path}"] = data

    def results(self, *issues):
        self.server.answers["/api/search/issues"] = {"incomplete_results": False, "items": list(issues)}

    def queries(self):
        return [query["q"] for path, query, _ in self.server.seen if path == "/api/search/issues"]

    def advisory(self, name):
        shutil.copytree(db.ROOT / name, self.dir / name)
        return self.dir / name / "advisory.toml"

    def triage(self, command, *args):
        return run(triage.main, command, "--root", self.dir, *args)

    def triage_json(self, *args):
        code, out, err = self.triage(*args, "--json")
        self.assertTrue(out, err)
        data = json.loads(out)
        self.assertEqual(data["schema"], 1)
        return code, data


class Classify(unittest.TestCase):
    def assert_class(self, cls, title, *labels):
        self.assertEqual(triage.classify(issue(1, title, labels)), cls, title)

    def test_labels(self):
        for label in ("miscompile", "data-loss", "regression"):
            self.assert_class(label, "[pkg] x", "bug", label)

    def test_simulator(self):
        self.assert_class("sim", "[sim] a", "bug")
        self.assert_class("sim", "[std.sim] a", "bug", "data-loss")
        self.assert_class("sim", "[std] `MemFs` and `SimFs` disagree", "bug")
        self.assert_class(None, "[compiler] A test with `MemFs` is refused", "bug")
        self.assert_class(None, "[docs] No topic for `std.sim`", "bug", "documentation")

    def test_titles(self):
        self.assert_class("miscompile", "[compiler] `a + b` gives the wrong value", "bug")
        self.assert_class(None, "[zsh] The wrong values are offered", "bug")
        self.assert_class("data-loss", "[log] A rename loses the data", "bug")
        self.assert_class("regression", "[compiler] Since 0.0.24, x is refused", "bug")
        self.assert_class("regression", "[compiler] `dev` regression: x", "bug")
        self.assert_class(None, "[bench] The regression gate does nothing", "bug")
        self.assert_class(None, "[http] Two tests fail since #217", "bug")


class Reading(unittest.TestCase):
    def test_snippets_leave_out_manifests_and_other_languages(self):
        self.assertEqual(len(triage.snippets(BODY)), 1)
        self.assertTrue(triage.snippets(BODY)[0].startswith("namespace x;\n"))
        self.assertEqual(triage.snippets(fenced("blood test", "sh") + fenced("fn f()", "text")), [])
        self.assertEqual(triage.snippets(None), [])

    def test_snippets_without_a_language(self):
        self.assertEqual(triage.snippets(fenced("namespace a", "")), ["namespace a\n"])
        self.assertEqual(triage.snippets(fenced("error: x", "")), [])

    def test_fences(self):
        self.assertEqual(triage.snippets("~~~blood\nfn a() {}\n~~~\n"), ["fn a() {}\n"])
        self.assertEqual(triage.snippets('````blood\nlet a = "\n```\n"\n````\n'), ['let a = "\n```\n"\n'])
        self.assertEqual(triage.snippets("```blood\r\nfn a() {}\r\n```\r\n"), ["fn a() {}\n"])
        self.assertEqual(triage.snippets("```blood\nfn never_closed() {}"), ["fn never_closed() {}\n"])

    def test_many_comments_before_a_manifest(self):
        self.assertEqual(len(triage.snippets(fenced("// " * 5000 + "\n" + "\n" * 5000 + "fn a() {}"))), 1)

    def assert_only_on(self, names, title, body=""):
        self.assertEqual(triage.only_on(issue(1, title, body=body)), names, (title, body))

    def test_platforms(self):
        self.assert_only_on(["windows"], "[std] Windows: `Fs.write` drops attributes")
        self.assert_only_on(["wasm32"], "[compiler] wasm32: `f16` is not rounded")
        self.assert_only_on(["arm64"], "[compiler] aarch64-linux: structs are misaligned")
        self.assert_only_on(["macos"], "[compiler] x", "It happens only on macOS.")
        self.assert_only_on(["macos", "arm64"], "[compiler] macOS arm64: x")

    def test_platforms_that_say_nothing(self):
        self.assert_only_on([], "[sim] x", "**Platform**\nmacOS 26 arm64\n")
        self.assert_only_on([], "[compiler] 3.5x slower on x86-64 and 2x on wasm32")
        self.assert_only_on([], "[std] Linux and macOS: x")
        self.assert_only_on([], "[std] x", "Counters open only on macOS and Linux.")
        self.assert_only_on([], "[std] x", fenced("// only on Windows"))

    def test_summary(self):
        self.assertEqual(triage.summary(BODY), 'The sum is \\"wrong\\" for 3.')
        self.assertEqual(triage.summary("> [!NOTE]\n> Copied from chat.\n\n### Summary\n\nIt\nfails.\n\nMore."), "It fails.")
        self.assertEqual(triage.summary("In `SimNet`:\n\n- a datagram is lost"), "- a datagram is lost")
        self.assertEqual(triage.summary("**Version:** 0.0.25\n\nIt fails."), "It fails.")
        self.assertEqual(triage.summary("**Version**\n\n0.0.25\n\n**Actual**\n\nIt fails."), "It fails.")
        self.assertEqual(triage.summary("### Environment\n\nLinux\n\n### What happens\n\n**Always** fails."), "**Always** fails.")
        self.assertEqual(triage.summary(None), "")
        self.assertLessEqual(len(triage.summary("word " * 200)), 404)


class Scan(TriageCase):
    def test_leaves_out_what_is_known(self):
        self.advisory("LB-00917")
        self.triage("ignore", 5454, "passes")
        self.results(issue(917), issue(5454), issue(7), issue(8, "[docs] A typo", ["bug"]))
        code, got = self.triage_json("scan")
        self.assertEqual(code, 0)
        self.assertEqual([c["issue"] for c in got["candidates"]], [7])
        self.assertEqual((got["total"], got["skipped"]), (1, {"tracked": 1, "triaged": 1}))
        self.assertEqual(got["candidates"][0], {
            "issue": 7, "title": "[compiler] A sum is wrong", "class": "miscompile",
            "url": "https://github.com/anomalyco/blood/issues/7", "state": "open", "state_reason": None,
            "created": "2026-12-28", "labels": ["bug", "miscompile"], "snippets": 1, "platforms": []})

    def test_order(self):
        self.results(
            issue(1, "[compiler] Windows: x"), issue(2, state_reason="not_planned"), issue(3, body="no code"),
            issue(4, labels=["regression", "perf"]), issue(5), issue(6), issue(7, labels=["miscompile", "P1"]),
            issue(8, labels=["miscompile", "P0"]))
        _, got = self.triage_json("scan", "--limit", 7)
        self.assertEqual([c["issue"] for c in got["candidates"]], [8, 7, 6, 5, 4, 3, 2])
        self.assertEqual(got["total"], 8)

    def test_queries(self):
        self.results(issue(1), issue(2, "[sim] x", ["bug"]))
        _, got = self.triage_json("scan", "--class", "sim", "--state", "open", "--since", "2026-12-01")
        self.assertEqual([c["issue"] for c in got["candidates"]], [2])
        query, = self.queries()
        self.assertTrue(query.startswith("repo:anomalyco/blood is:issue label:bug sim OR SimFs"), query)
        self.assertTrue(query.endswith(" state:open created:>=2026-12-01"), query)

    def test_text(self):
        self.results(issue(7, "[compiler] wasm32: \x1b[31mx", body=""), issue(8, state="closed", state_reason="duplicate"))
        code, out, _ = self.triage("scan", "--limit", 1)
        self.assertEqual(code, 0)
        self.assertIn("2 candidates in anomalyco/blood (0 already tracked, 0 ignored)", out)
        self.assertIn("#8  miscompile  closed (duplicate)", out)
        self.assertIn("1 more, see --limit", out)
        _, out, _ = self.triage("scan")
        self.assertIn("probably only on wasm32\n  Blood snippets: none", out)
        self.assertNotIn("\x1b", out)

    def test_scan_is_the_default(self):
        self.results()
        for args in ([], ["--limit", "3"], ["--repo", "someone/fork"]):
            code, out, _ = run(triage.main, *args)
            self.assertEqual(code, 0)
            self.assertIn("0 candidates", out)
        self.assertIn("repo:someone/fork ", self.queries()[-1])


class Scaffold(TriageCase):
    def draft(self, data, *args):
        self.answer(f"issues/{data['number']}", data)
        code, out, err = self.triage("scaffold", data["number"], *args)
        self.assertEqual(code, 0, err)
        return self.dir / f"LB-{data['number']:05d}", out

    def test_files(self):
        folder, out = self.draft(issue(7))
        a = db._parse(folder / "advisory.toml")
        self.assertEqual((a.id, a.title, a.cls, a.severity, a.issue, a.upstream_state),
                         ("LB-00007", "A sum is wrong", "miscompile", "high", 7, "open"))
        self.assertEqual(a.summary, 'The sum is \\"wrong\\" for 3.')
        self.assertEqual((a.fix_pr, a.package, a.network), (None, None, False))
        text = a.repro.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("namespace repro\n"))
        self.assertEqual(text.count("namespace"), 1)
        self.assertIn('test "control: adds" {', text)
        self.assertIn('test "bug: adds to the maximum" {', text)
        self.assertNotIn("Package", text)
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["advisory.toml", "repro.blood"])
        self.assertIn("lookback verify --only LB-00007", out)

    def test_text_that_needs_escaping(self):
        title = '[std] A \\ and a "quote"\x7f\x00 and \U0001f980 and\ttabs'
        folder, _ = self.draft(issue(7, title, body="C:\\temp \u2028 \ud800'''\"\"\""))
        raw = tomllib.loads((folder / "advisory.toml").read_text(encoding="utf-8"))
        self.assertEqual(raw["title"], 'A \\ and a "quote" and \U0001f980 and tabs')
        self.assertEqual(raw["summary"], "C:\\temp '''\"\"\"")

    def test_without_code_nothing_can_be_measured_by_accident(self):
        for number, body in ((7, "no code"), (8, fenced("pub fn main() {}"))):
            text = (self.draft(issue(number, body=body))[0] / "repro.blood").read_text(encoding="utf-8")
            self.assertIn('test "control: TODO" { assert false }', text)
            self.assertIn('test "bug: TODO" { assert false }', text)

    def test_missing_control(self):
        text = (self.draft(issue(7, body=fenced('test "x" { assert false }')))[0] / "repro.blood").read_text(encoding="utf-8")
        self.assertIn('test "bug: x"', text)
        self.assertIn('test "control: TODO" { assert true }', text)

    def test_fix(self):
        self.answer("issues/7/timeline", [
            {"event": "labeled"}, mention(1, "Refs #7"), mention(2, "Fixes #71"), mention(3, "Fixes #7", merged=None),
            mention(4, "Fixes #7", repo="someone/app"), mention(6, "closes: anomalyco/blood#7", "2026-12-28T12:00:00Z"),
            mention(5, "Resolves https://github.com/anomalyco/blood/issues/7")])
        folder, _ = self.draft(issue(7, state="closed"))
        a = db._parse(folder / "advisory.toml")
        self.assertEqual((a.upstream_state, a.fix_pr), ("closed", 6))

    def test_refusal_code(self):
        body = "It says `[own] rejected view_escapes: no`, twice: `[own] rejected view_escapes: no`"
        folder, _ = self.draft(issue(7, labels=["regression"], body=body))
        self.assertEqual(db._parse(folder / "advisory.toml").affected_refusals, ("view_escapes",))

    def test_package_with_a_known_manifest(self):
        self.advisory("LB-05233")
        self.answer("contents/pkg", [{"name": name, "type": "dir"} for name in ("diff", "text", "sql")])
        code = 'test "x" {\n    let text = "a"\n    assert diff.lines(text.trim(), std.sql.x) == 1 // sql.x\n}'
        folder, _ = self.draft(issue(7, body=fenced(code)))
        a = db._parse(folder / "advisory.toml")
        self.assertEqual((a.package, a.network), ("diff", True))
        self.assertEqual((folder / "package.blood").read_text(encoding="utf-8"), (self.dir / "LB-05233/package.blood").read_text(encoding="utf-8"))

    def test_every_manifest_of_a_package_is_copied(self):
        self.advisory("LB-07622")
        self.answer("contents/pkg", [{"name": "sql", "type": "dir"}])
        folder, out = self.draft(issue(7, body=fenced("fn f() { sql.migrate() }")))
        names = ["package-0.0.27.blood", "package.blood"]
        self.assertEqual(sorted(p.name for p in folder.glob("package*")), names)
        for name in names:
            self.assertEqual((folder / name).read_bytes(), (self.dir / "LB-07622" / name).read_bytes())
        # Without packages, neither stays behind.
        self.draft(issue(7), "--force")
        self.assertEqual(list(folder.glob("package*")), [])

    def test_other_packages(self):
        self.answer("contents/pkg", [{"name": name, "type": "dir"} for name in ("csv", "toml")])
        folder, _ = self.draft(issue(7, "[toml] x", body=fenced("fn f() { csv.a(); toml.b() }")))
        self.assertEqual(db._parse(folder / "advisory.toml").package, "toml")
        self.assertEqual(sorted(p.name for p in folder.glob("package*")), ["package.blood"])
        self.assertIn('Dep { name: "toml", source: .Blood }\n        Dep { name: "csv", source: .Blood }',
                      (folder / "package.blood").read_text(encoding="utf-8"))

    def test_existing_advisory(self):
        path = self.advisory("LB-00917")
        before = path.read_text(encoding="utf-8")
        self.answer("issues/917", issue(917))
        code, _, err = self.triage("scaffold", 917)
        self.assertEqual(code, 2)
        self.assertIn("--force", err)
        self.assertEqual(path.read_text(encoding="utf-8"), before)
        (path.parent / "package.blood").write_text("old")
        self.assertEqual(self.triage("scaffold", 917, "--force")[0], 0)
        self.assertEqual(db._parse(path).title, "A sum is wrong")
        self.assertFalse((path.parent / "package.blood").exists())

    def test_dry_run(self):
        folder, out = self.draft(issue(7), "--dry-run")
        self.assertFalse(folder.exists())
        self.assertIn('id = "LB-00007"', out)
        self.assertIn("namespace repro", out)

    def test_run_with_blood(self):
        report = {"choices": [choice("control: a"), choice("bug: b", "Failed", "blood trap: bounds_check in x")]}
        blood = self.write_blood("tools/blood", "0.0.99", report)
        _, out = self.draft(issue(7), "--blood", blood)
        self.assertIn("Blood 0.0.99: affected, trap, bounds_check", out)

    def test_dry_run_runs_nothing(self):
        blood = self.write_blood("tools/blood", "0.0.99", {"choices": []})
        self.answer("issues/7", issue(7))
        with mock.patch.object(verify.subprocess, "Popen", side_effect=AssertionError("started a program")):
            code, out, err = self.triage("scaffold", 7, "--dry-run", "--blood", blood)
            self.assertEqual((code, out), (2, ""))
            self.assertIn("--dry-run runs nothing", err)
            self.assertEqual(self.triage("scaffold", 7, "--dry-run")[0], 0)
        self.assertFalse((self.dir / "LB-00007").exists())

    def test_errors(self):
        self.answer("issues/7", issue(7, pull_request={}))
        self.answer("issues/8", issue(8, "[docs] x", ["bug"]))
        for args, message in (((7,), "is a pull request"), ((8,), "Pass --class"), ((9,), "not found"),
                              ((8, "--class", "sim", "--blood", self.dir / "none"), "no such program")):
            code, _, err = self.triage("scaffold", *args)
            self.assertEqual(code, 2)
            self.assertIn(message, err)
        self.assertEqual(list(self.dir.iterdir()), [])
        self.assertEqual(self.triage("scaffold", 8, "--class", "sim")[0], 0)

    def test_ignored_issue(self):
        self.triage("ignore", 7, "only on ZFS")
        self.answer("issues/7", issue(7))
        self.assertIn("#7 is ignored: only on ZFS", self.triage("scaffold", 7)[2])

    def test_no_draft_is_in_the_database(self):
        for a in db.load():
            for path in a.directory.iterdir():
                self.assertNotIn("TODO", path.read_text(encoding="utf-8"), path)


class Sync(TriageCase):
    def setUp(self):
        super().setUp()
        self.open, self.closed = self.advisory("LB-00917"), self.advisory("LB-05942")
        self.answer("issues/917", issue(917))
        self.answer("issues/5942", issue(5942, state="closed"))

    def close(self):
        self.answer("issues/917", issue(917, state="closed"))
        self.answer("issues/917/timeline", [mention(1120, "Closes #917")])

    def test_no_drift(self):
        code, got = self.triage_json("sync")
        self.assertEqual((code, got["checked"], got["drift"], got["missing"]), (0, 2, [], []))

    def test_report(self):
        self.close()
        before = self.open.read_text(encoding="utf-8")
        code, got = self.triage_json("sync")
        self.assertEqual((code, got["written"]), (1, False))
        self.assertEqual(got["drift"], [{"id": "LB-00917", "url": "https://github.com/anomalyco/blood/issues/917", "changes": {
            "upstream_state": {"from": "open", "to": "closed"}, "fix_pr": {"from": None, "to": 1120}}}])
        self.assertEqual(self.open.read_text(encoding="utf-8"), before)
        self.assertIn("  fix_pr: none -> 1120\n", self.triage("sync")[1])

    def test_write(self):
        self.close()
        self.open.write_text("# a comment\n" + self.open.read_text(encoding="utf-8").replace('= "open"', '=  "open" # for now'))
        before, other = self.open.read_text(encoding="utf-8"), self.closed.read_text(encoding="utf-8")
        code, out, _ = self.triage("sync", "--write")
        self.assertEqual(code, 0)
        self.assertIn("1 updated", out)
        self.assertEqual(self.open.read_text(encoding="utf-8"), before.replace(
            '=  "open" # for now\n', '=  "closed" # for now\nfix_pr = 1120\n'))
        self.assertEqual(self.closed.read_text(encoding="utf-8"), other)
        self.assertEqual(self.triage_json("sync")[1]["drift"], [])

    def test_reopened(self):
        self.answer("issues/5942", issue(5942))
        self.triage("sync", "--write")
        a = db._parse(self.closed)
        self.assertEqual((a.upstream_state, a.fix_pr), ("open", 6029))

    def test_every_real_advisory_can_be_edited(self):
        for a in db.load():
            text = (a.directory / "advisory.toml").read_text(encoding="utf-8")
            state = "open" if a.upstream_state == "closed" else "closed"
            changes = {"upstream_state": (a.upstream_state, state)} | ({} if a.fix_pr else {"fix_pr": (None, 1)})
            want = tomllib.loads(text) | {"upstream_state": state, "fix_pr": a.fix_pr or 1}
            self.assertEqual(tomllib.loads(triage._edit(text, changes)), want, a.id)

    def test_deleted_issue(self):
        self.answer("issues/917", None)
        code, got = self.triage_json("sync")
        self.assertEqual((code, got["missing"]), (1, ["LB-00917"]))


class Ignore(TriageCase):
    def test_sorted_and_replaced(self):
        for number, reason in (("#30", "c"), (4, "b"), (30, "  d\n é ")):
            self.assertEqual(self.triage("ignore", number, reason)[0], 0)
        text = (self.dir / "triaged.json").read_text(encoding="utf-8")
        data = json.loads(text)
        self.assertEqual([(e["issue"], e["reason"]) for e in data["issues"]], [(4, "b"), (30, "d é")])
        self.assertRegex(data["issues"][0]["date"], r"^\d{4}-\d\d-\d\d$")
        self.assertIn("é", text)
        self.assertTrue(text.endswith("}\n"))
        self.assertEqual(self.triage_json("ignore", "--list")[1]["issues"], data["issues"])
        self.assertIn("#4  ", self.triage("ignore", "--list")[1])

    def test_errors(self):
        self.advisory("LB-00917")
        for args in ((), (4,), (4, " "), (917, "x"), ("x", "y"), (0, "y"), ("--list", 4)):
            self.assertEqual(self.triage("ignore", *args)[0], 2, args)
        self.assertFalse((self.dir / "triaged.json").exists())
        self.write("triaged.json", "[]")
        self.assertIn("triaged.json", self.triage("ignore", "--list")[2])

    def test_the_real_list(self):
        entries = triage.load_triaged(db.ROOT)
        self.assertIn(5454, entries)
        self.assertEqual(set(entries) & triage.tracked(db.ROOT), set())
        for entry in entries.values():
            self.assertEqual(set(entry), {"issue", "reason", "date"})


def pack(*members):
    """A .tar.gz of (name, text) or TarInfo."""
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as tar:
        for member in members:
            if isinstance(member, tarfile.TarInfo):
                tar.addfile(member)
                continue
            info = tarfile.TarInfo(member[0])
            info.size, info.mode = len(member[1].encode()), 0o755
            tar.addfile(info, io.BytesIO(member[1].encode()))
    return data.getvalue()


class Releases(TriageCase):
    def setUp(self):
        super().setUp()
        self.advisory("LB-00917")
        self.matrix = db.Matrix()
        self.record("0.0.24")
        machine = mock.patch.multiple(triage.platform, system=lambda: "Linux", machine=lambda: "x86_64")
        machine.start()
        self.addCleanup(machine.stop)

    def record(self, version):
        self.matrix.record(version, {"banner": "", "binary_sha256": "", "measured": "", "platform": "linux-x86_64"},
                           {"LB-00917": ("affected", "e")})
        self.matrix.save(self.dir / "matrix.json")

    def release(self, version, archive=None, digest=None, sums=None, **more):
        """`sums` is the text of SHA256SUMS.txt, or False for a release without one."""
        name = f"blood-{version}-linux-x86_64.tar.gz"
        self.server.answers[f"/files/{name}"] = archive
        assets = [{"name": f"blood-{version}-linux-arm64.tar.gz"}]
        if sums is not False:
            sums = sums or f"{'1' * 64}  blood-{version}-linux-arm64.tar.gz\n{hashlib.sha256(archive or b'').hexdigest()}  {name}\n"
            self.server.answers[f"/files/{version}/SHA256SUMS.txt"] = sums.encode()
            assets.append({"name": "SHA256SUMS.txt", "browser_download_url": f"{self.host}/files/{version}/SHA256SUMS.txt"})
        if archive is not None:
            assets.append({"name": name, "browser_download_url": f"{self.host}/files/{name}",
                           "size": len(archive), "digest": digest})
        return {"tag_name": f"v{version}", "draft": False, "prerelease": False,
                "published_at": "2026-12-28T19:13:20Z", "assets": assets, **more}

    def test_list(self):
        self.answer("releases", [
            self.release("0.0.26", b"x"), self.release("0.0.25"), self.release("0.0.24"),
            self.release("0.0.27", draft=True), self.release("0.0.28", prerelease=True), self.release("nightly")])
        code, got = self.triage_json("releases")
        self.assertEqual((code, got["measured"]), (0, ["0.0.24"]))
        self.assertEqual([(r["version"], r["published"], r["measured"], r["missing"]) for r in got["pending"]],
                         [("0.0.25", "2026-12-28", False, ["LB-00917"]), ("0.0.26", "2026-12-28", False, ["LB-00917"])])
        self.assertIsNone(got["pending"][0]["asset"])
        self.assertEqual(got["pending"][1]["asset"]["size"], 1)
        _, out, _ = self.triage("releases")
        self.assertIn("Blood 0.0.25  2026-12-28  not measured\n  no linux-x86_64 archive", out)
        self.assertIn("To measure: 2. In the matrix: 1.", out)

    def test_new_advisory_makes_old_releases_pending(self):
        self.advisory("LB-05233")
        self.answer("releases", [self.release("0.0.24")])
        self.assertEqual(self.triage_json("releases")[1]["pending"][0]["missing"], ["LB-05233"])
        self.assertIn("1 advisories not measured", self.triage("releases")[1])
        self.assertEqual(self.triage_json("releases", "--offline")[1]["pending"], [])
        self.assertEqual(self.triage_json("releases", "--only", "LB-00917")[1]["pending"], [])

    def blood(self, version, passing=False):
        seen = "Complete" if passing else "Failed"
        return pack(("blood", fake_blood(version, {"choices": [
            choice("control: a"), choice("bug: b", seen, "assert failed")]})), ("std-store/x", "x"))

    @unittest.skipIf(WINDOWS, "--measure is for Linux")
    def test_measure(self):
        self.answer("releases", [self.release("0.0.25", self.blood("0.0.25", True)), self.release("0.0.26")])
        before = (self.dir / "matrix.json").read_text(encoding="utf-8")
        temp = self.dir / "temp"
        temp.mkdir()
        with mock.patch("tempfile.tempdir", str(temp)):
            code, got = self.triage_json("releases", "--measure")
            self.assertEqual((code, got["updated"]), (0, False))
            self.assertEqual([(r["version"], r["results"][0]["outcome"]) for r in got["reports"]], [("0.0.25", "ok")])
            self.assertEqual((self.dir / "matrix.json").read_text(encoding="utf-8"), before)
            code, out, err = self.triage("releases", "--measure", "--update", "--jobs", 1)
        self.assertEqual(code, 0)
        self.assertIn("Blood 0.0.26 has no linux-x86_64 archive", err)
        saved = db.Matrix.load(self.dir / "matrix.json")
        self.assertEqual([saved.status("LB-00917", v) for v in ("0.0.24", "0.0.25")], ["affected", "fixed"])
        self.assertEqual(list(temp.iterdir()), [])
        self.assertIn("nothing to measure", self.triage("releases", "--measure")[1])

    @unittest.skipIf(WINDOWS, "--measure is for Linux")
    def test_offline_reports_what_it_skips(self):
        self.advisory("LB-05233")
        self.answer("releases", [self.release("0.0.25", self.blood("0.0.25"))])
        _, got = self.triage_json("releases", "--measure", "--offline")
        self.assertEqual([r["id"] for r in got["reports"][0]["results"]], ["LB-00917"])
        self.assertEqual(got["skipped"], ["LB-05233"])

    def test_wrong_digest(self):
        archive = self.blood("0.0.25")
        self.answer("releases", [self.release("0.0.25", archive, "sha256:" + "0" * 64)])
        code, _, err = self.triage("releases", "--measure", "--update")
        self.assertEqual(code, 2)
        self.assertIn("GitHub says sha256:000", err)
        self.assertEqual(db.Matrix.load(self.dir / "matrix.json").releases, ["0.0.24"])

    def refuse_to_measure(self, message, *releases):
        """Measuring fails with the message before anything that was downloaded runs."""
        self.answer("releases", list(releases))
        with mock.patch.object(verify.subprocess, "Popen", side_effect=AssertionError("started a program")):
            code, _, err = self.triage("releases", "--measure", "--update")
        self.assertEqual(code, 2)
        self.assertIn(message, err)
        self.assertEqual(db.Matrix.load(self.dir / "matrix.json").releases, ["0.0.24"])

    def test_checksums_are_required(self):
        archive = self.blood("0.0.25")
        # GitHub's own digest does not stand in for the file.
        digest = "sha256:" + hashlib.sha256(archive).hexdigest()
        name = "blood-0.0.25-linux-x86_64.tar.gz"
        self.refuse_to_measure("has no SHA256SUMS.txt", self.release("0.0.25", archive, digest, sums=False))
        self.refuse_to_measure("SHA256SUMS.txt says sha256:000", self.release("0.0.25", archive, sums=f"{'0' * 64}  {name}\n"))
        for sums in ("\n", f"{digest[7:]}  other-{name}\n", f"{digest[7:]}  {name}.sig\n", f"{digest[7:20]}  {name}\n",
                     f"{digest[7:]}  {name}\n{'0' * 64}  {name}\n"):
            self.refuse_to_measure(f"no checksum for {name}", self.release("0.0.25", archive, sums=sums))
        good, bad = self.release("0.0.25", archive), self.release("0.0.26", self.blood("0.0.26"), sums=False)
        self.refuse_to_measure("Blood 0.0.26 has no SHA256SUMS.txt", good, bad)

    @unittest.skipIf(WINDOWS, "--measure is for Linux")
    def test_the_archive_has_to_be_the_release(self):
        for inside in ("0.0.26", "0.0.25-dev"):
            self.answer("releases", [self.release("0.0.25", self.blood(inside))])
            code, _, err = self.triage("releases", "--measure", "--update")
            self.assertEqual(code, 2)
            self.assertIn(f"blood {inside}" if "dev" in inside else "this is Blood 0.0.26, not 0.0.25", err)
        self.assertEqual(db.Matrix.load(self.dir / "matrix.json").releases, ["0.0.24"])

    @unittest.skipIf(WINDOWS, "--measure is for Linux")
    def test_newly_untestable(self):
        broken = pack(("blood", fake_blood("0.0.25", {"choices": [choice("control: a", "Failed"), choice("bug: b")]})))
        self.answer("releases", [self.release("0.0.25", broken)])
        code, got = self.triage_json("releases", "--measure")
        self.assertEqual((code, got["newly_untestable"]), (1, {"0.0.25": ["LB-00917"]}))
        self.assertIn("newly untestable on Blood 0.0.25: LB-00917", self.triage("releases", "--measure")[1])

    @unittest.skipIf(WINDOWS, "--measure is for Linux")
    def test_downloaded_programs_get_no_token(self):
        report = json.dumps({"choices": [choice("control: a"), choice("bug: b")]})
        spy = pack(("blood", f"#!/bin/sh\nenv >> '{self.dir}/seen'\n"
                             f'if [ "$1" = --version ]; then echo "blood 0.0.25 (test)"; else echo \'{report}\'; fi\n'))
        self.answer("releases", [self.release("0.0.25", spy)])
        self.assertEqual(self.triage("releases", "--measure")[0], 0)
        seen = (self.dir / "seen").read_text(encoding="utf-8")
        self.assertIn("BLOOD_TOOLCHAIN=local", seen)
        self.assertNotIn("GITHUB_TOKEN", seen)
        self.assertNotIn("secret", seen)

    def test_errors(self):
        self.answer("releases", [])
        for args in (("--update",), ("--jobs", 2), ("--only", "LB-1")):
            self.assertEqual(self.triage("releases", *args)[0], 2, args)
        with mock.patch.object(triage.platform, "machine", lambda: "arm64"):
            self.assertIn("x86_64", self.triage("releases", "--measure")[2])

    def test_unsafe_archives(self):
        def special(name, kind, target=""):
            info = tarfile.TarInfo(name)
            info.type, info.linkname = kind, target
            return info
        blood = ("blood", "x")
        for n, members in enumerate((
                [blood, ("../escaped", "x")], [blood, ("std/../../escaped", "x")], [blood, (f"{self.dir}/escaped", "x")],
                [blood, ("C:/escaped", "x")], [blood, ("std\\..\\..\\escaped", "x")],
                [special("std", tarfile.SYMTYPE, ".."), blood], [special("std", tarfile.LNKTYPE, "/etc/passwd"), blood],
                [special("std", tarfile.FIFOTYPE), blood])):
            target = self.dir / f"out{n}"
            target.mkdir()
            archive = self.dir / "blood.tar.gz"
            archive.write_bytes(pack(*members))
            with self.assertRaisesRegex(triage.Failure, "refusing to unpack"):
                triage.extract(archive, target)
            self.assertEqual(list(target.iterdir()), [])
        self.assertFalse((self.dir / "escaped").exists())

    def test_broken_archives(self):
        archive = self.dir / "blood.tar.gz"
        good = pack(("blood", os.urandom(5000).hex()))
        for n, (data, message) in enumerate((
                (b"not a tar", "cannot unpack"), (good[:2000], "cannot unpack"), (pack(("README", "x")), "no blood"))):
            archive.write_bytes(data)
            with self.assertRaisesRegex(triage.Failure, message):
                triage.extract(archive, self.dir / f"out{n}")

    def test_extract(self):
        archive = self.dir / "blood.tar.gz"
        archive.write_bytes(self.blood("0.0.25"))
        blood = triage.extract(archive, self.dir / "out")
        self.assertTrue(os.access(blood, os.X_OK))
        self.assertTrue((self.dir / "out/std-store/x").is_file())


@unittest.skipIf(WINDOWS or not shutil.which("sha256sum"), "for the Linux runners")
class DownloadScripts(TempCase):
    """.github/fetch-blood.sh and check-blood.sh, with a gh that takes files from a folder."""

    def setUp(self):
        super().setUp()
        self.program("bin/gh", f"#!/bin/sh\ncp '{self.dir}'/release/* .\n", "")
        self.env = {"PATH": f"{self.dir}/bin:{os.environ['PATH']}", "GH_TOKEN": "secret"}

    def call(self, name, version):
        return subprocess.run([REPO / ".github" / name, version, self.dir / "out"], env=self.env, capture_output=True, text=True)

    def publish(self, blood, digest=None):
        name = "blood-0.0.25-linux-x86_64.tar.gz"
        archive = pack(("blood", blood))
        self.write("release/SHA256SUMS.txt", f"{digest or hashlib.sha256(archive).hexdigest()}  {name}\n")
        (self.dir / "release" / name).write_bytes(archive)

    def test_download_runs_nothing(self):
        self.publish(f"#!/bin/sh\ntouch '{self.dir}/ran'\necho 'blood 0.0.25 (test)'\n")
        done = self.call("fetch-blood.sh", "0.0.25")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue((self.dir / "out/blood").is_file())
        self.assertFalse((self.dir / "ran").exists())

    def test_wrong_checksum(self):
        self.publish("x", "0" * 64)
        self.assertNotEqual(self.call("fetch-blood.sh", "0.0.25").returncode, 0)
        self.assertFalse((self.dir / "out/blood").exists())

    def test_banner(self):
        for banner, version, code in (("blood 0.0.25 (test)", "0.0.25", 0), ("blood 0.0.25", "0.0.25", 0),
                                      ("blood 0.0.25 (test)", "0.0.2", 1), ("blood 0.0.25-dev (test)", "0.0.25", 1),
                                      ("blood 0.0.26 (test)", "0.0.25", 1), ("", "0.0.25", 1)):
            self.program("out/blood", f"#!/bin/sh\necho '{banner}'\n", "")
            self.assertEqual(self.call("check-blood.sh", version).returncode, code, banner)

    def test_no_step_with_a_token_runs_blood(self):
        for path in (REPO / ".github/workflows").glob("*.yml"):
            for step in re.split(r"\n      - ", path.read_text(encoding="utf-8")):
                if "github.token" in step:
                    self.assertNotRegex(step, r"check-blood|lookback verify|blood/blood", path.name)


class Client(TriageCase):
    def api(self, token="secret"):
        return github.GitHub("anomalyco/blood", token)

    def test_pages(self):
        first = "/api/repos/anomalyco/blood/things?per_page=100"
        self.server.answers[first] = (200, {"Link": f'<{self.host}{first}&page=2>; rel="next", <x>; rel="last"'}, [1, 2])
        self.server.answers[first + "&page=2"] = (200, {"Link": '<x>; rel="first"'}, [3])
        self.assertEqual(list(self.api().pages("things")), [1, 2, 3])

    def test_token_goes_only_to_the_api(self):
        self.answer("x", (302, {"Location": self.host.replace("127.0.0.1", "localhost") + "/elsewhere"}, {}))
        self.server.answers["/elsewhere"] = {"ok": True}
        self.assertEqual(self.api().get("x"), {"ok": True})
        self.api().download(self.host + "/elsewhere", self.dir / "file")
        self.assertEqual([h.get("Authorization") for _, _, h in self.server.seen], ["Bearer secret", None, None])
        self.assertEqual(self.server.seen[0][2]["User-Agent"], "lookback")
        self.assertEqual(json.loads((self.dir / "file").read_text(encoding="utf-8")), {"ok": True})

    def assert_error(self, answer, message, token="secret"):
        self.answer("x", answer)
        with self.assertRaisesRegex(github.GitHubError, message):
            self.api(token).get("x")

    def test_errors(self):
        spent = {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1798516584"}
        self.assert_error((403, spent, {"message": "no"}), r"rate limit reached until \d\d:\d\d$")
        self.assert_error((403, spent, {"message": "no"}), "Set GITHUB_TOKEN", None)
        self.assert_error((429, {}, {"message": "You have exceeded a secondary rate limit"}), "rate limit reached$")
        self.assert_error((403, {}, {"message": "Forbidden here"}), "HTTP 403, Forbidden here")
        self.assert_error((500, {}, b"<html>"), "HTTP 500, Internal Server Error")
        self.assert_error((401, {}, {}), "refused the token")
        self.assert_error((200, {}, b"<html>"), "unreadable answer")
        self.assert_error(None, "not found")

    def test_no_connection(self):
        self.server.shutdown()
        self.server.server_close()
        code, _, err = self.triage("scan")
        self.assertEqual(code, 2)
        self.assertRegex(err, "^triage: http://.*refused")

    def test_timeout(self):
        with mock.patch("urllib.request.urlopen", side_effect=TimeoutError("timed out")):
            with self.assertRaisesRegex(github.GitHubError, "timed out"):
                self.api().get("x")

    def test_incomplete_search(self):
        self.server.answers["/api/search/issues"] = {"incomplete_results": True, "items": []}
        self.assertIn("before it was complete", self.triage("scan")[2])

    def test_find_token(self):
        gh = self.program("bin/gh", '#!/bin/sh\n[ "$1 $2" = "auth token" ] && echo from-gh\n',
                          '@if "%~1 %~2"=="auth token" echo from-gh\n')
        # Windows starts no process without these.
        system = {name: os.environ[name] for name in ("SYSTEMROOT", "COMSPEC", "PATHEXT") if name in os.environ}
        path = os.pathsep.join([str(gh.parent), *([] if WINDOWS else ["/usr/bin", "/bin"])])
        for env, want in (({"GITHUB_TOKEN": "a", "GH_TOKEN": "b"}, "a"), ({"GITHUB_TOKEN": "", "GH_TOKEN": "b"}, "b"),
                          ({}, "from-gh"), ({"PATH": str(self.dir)}, None)):
            with mock.patch.dict(os.environ, {**system, "PATH": path, **env}, clear=True):
                self.assertEqual(github.find_token(), want, env)
        self.program("bin/gh", "#!/bin/sh\necho not logged in >&2\nexit 1\n", "@echo not logged in>&2\n@exit /b 1\n")
        with mock.patch.dict(os.environ, {**system, "PATH": path}, clear=True):
            self.assertIsNone(github.find_token())


class Arguments(TriageCase):
    def test_refused(self):
        for args in (("scan", "--limit", "0"), ("scan", "--since", "yesterday"), ("scan", "--class", "x"),
                     ("scan", "--state", "merged"), ("scan", "--repo", "blood"), ("scaffold",), ("scaffold", "x"), ("nope",)):
            self.assertEqual(run(triage.main, *args)[0], 2, args)
        self.assertEqual(self.server.seen, [])

    def test_script(self):
        done = subprocess.run([*script("scripts/triage.py"), "ignore", "--list"], capture_output=True, text=True, cwd=self.dir)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("#5454", done.stdout)
        done = subprocess.run([*script("scripts/triage.py"), "--help"], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0)
        self.assertIn("scaffold", done.stdout)


if __name__ == "__main__":
    unittest.main()
