"""Runs repros against a real blood binary.

A repro is a package with three kinds of tests, told apart by name:

  control: ...      must pass, or the release cannot be judged
  bug: ...          passes when the bug is absent
  trap CODE: ...    has to stop with that trap when the bug is absent

Some bugs are fixed by refusing the program, and some bugs are a wrong refusal.
`fixed_refusals` and `affected_refusals` in advisory.toml name the diagnostic
codes for both. A refusal with any other code makes the result untestable.

A repro with `closed_stdout` is a program instead. It has to exit with 0 when run
normally, and exits with 3 if the bug shows when it is started with stdout closed.
"""

import hashlib
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

TIMEOUT = 180
MANIFEST = 'Package { name: "repro" }\n'
CODE = re.compile(r"\]\s+(?:rejected|unsupported)\s+([a-z_]+)")
LINE = re.compile(r"\(repro\.blood:(\d+)\)")
TRAP = re.compile(r"blood trap: ([a-z0-9_]+)")


class VerifyError(Exception):
    pass


def _environment():
    env = dict(os.environ)
    env.pop("BLOOD_STD_STORE", None)
    # Every repro is a package called `repro`, so they can't share one store.
    env.pop("BLOOD_DB", None)
    # Run the binary we were given, whatever a manifest nearby pins.
    env["BLOOD_TOOLCHAIN"] = "local"
    env["BLOOD_NO_VERDICT_CACHE"] = "1"
    return env


def _kill(process):
    """Stops a process and everything it started."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)], capture_output=True)
    else:
        os.killpg(process.pid, signal.SIGKILL)


def _run(command, cwd):
    """(exit code or None after a timeout, stdout, stderr)"""
    try:
        process = subprocess.Popen(
            command, cwd=cwd, env=_environment(), encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as e:
        raise VerifyError(f"cannot run {command[0]}: {e.strerror}") from None
    try:
        out, err = process.communicate(timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        _kill(process)
        process.communicate()
        return None, "", ""
    return process.returncode, out, err


def find_blood(path=None):
    found = shutil.which(path or "blood")
    if not found:
        raise VerifyError(f"cannot run {path or 'blood'}: no such program")
    return str(Path(found).resolve())


def release_info(blood):
    with tempfile.TemporaryDirectory(prefix="lookback-") as cwd:
        code, out, err = _run([blood, "--version"], cwd)
    match = re.match(r"blood (\d+\.\d+\.\d+)\b", out or "")
    if code != 0 or not match:
        raise VerifyError(f"{blood} --version printed {(out or err).strip()!r}")
    digest = hashlib.sha256()
    with open(blood, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return match[1], {
        "banner": out.strip(),
        "platform": f"{platform.system()}-{platform.machine()}".lower(),
        "binary_sha256": digest.hexdigest(),
    }


def judge(advisory, choices):
    """Turns the per-test report of `blood test --json` into (outcome, evidence)."""
    bad, unknown, notes, bugs = None, None, [], 0
    for choice in choices:
        name = choice["name"].removeprefix("repro.")
        refusal = choice.get("refusal") or ""
        seen = choice.get("observation") or {}
        passed = seen.get("stop") == "Complete" and seen.get("ran") == choice.get("cases")
        detail = seen.get("detail") or ""
        code = CODE.search(refusal)
        code = code[1] if code else "unknown refusal"
        if name.startswith("control: "):
            if not passed:
                why = f"refused, {code}" if refusal else "failed"
                return "untestable", f"control {why}"
            continue
        bugs += 1
        if refusal:
            if code in advisory.affected_refusals:
                bad = bad or f"refused, {code}"
            elif code in advisory.fixed_refusals:
                notes.append(f"refused, {code}")
            else:
                unknown = unknown or f"refused, {code}"
        elif name.startswith("trap "):
            want, trap = name[5:].split(":")[0], TRAP.search(detail)
            if passed:
                bad = bad or f"no {want} trap"
            elif trap and trap[1] == want:
                notes.append(f"traps, {want}")
            else:
                unknown = unknown or "stopped for another reason"
        elif not passed:
            bad = bad or _failure(detail)
    if bad:
        return "affected", bad
    if unknown or not bugs:
        return "untestable", unknown or "no test ran"
    return "ok", "; ".join(dict.fromkeys(notes)) or "tests pass"


def _failure(detail):
    trap = TRAP.search(detail)
    if trap:
        return f"trap, {trap[1]}"
    if "assert failed" not in detail:
        return "test failed: " + (detail.strip().splitlines() or ["no detail"])[0][:80]
    line = LINE.search(detail)
    where = f"repro.blood:{line[1]} assert failed" if line else "assert failed"
    values = detail.strip().splitlines()[1:]
    return f"{where}, {values[0]}" if len(values) == 1 and len(values[0]) < 80 else where


def run_repro(advisory, blood):
    with tempfile.TemporaryDirectory(prefix="lookback-") as cwd:
        shutil.copy(advisory.repro, cwd)
        manifest = advisory.directory / "package.blood"
        if manifest.is_file():
            shutil.copy(manifest, cwd)
            code, out, err = _run([blood, "pkg", "lock"], cwd)
            if code != 0:
                return "untestable", "blood pkg lock " + ("timed out" if code is None else "failed")
        else:
            Path(cwd, "package.blood").write_text(MANIFEST, encoding="utf-8")
        if advisory.closed_stdout:
            return _run_with_closed_stdout(blood, cwd)
        code, out, err = _run([blood, "test", "--json"], cwd)
        if code is None:
            return "untestable", "timed out"
        try:
            choices = json.loads(out)["choices"]
        except (ValueError, KeyError, TypeError):
            choices = []
        if not choices:
            return "untestable", "blood test gave no report"
        return judge(advisory, choices)


def _run_with_closed_stdout(blood, cwd):
    if os.name == "nt":
        return "untestable", "needs a shell that can close stdout"
    program = os.path.join(cwd, "repro.bin")
    code, _, _ = _run([blood, "build", "repro.main", "-o", program], cwd)
    if code != 0:
        return "untestable", "blood build " + ("timed out" if code is None else "failed")
    code, _, _ = _run([program], cwd)
    if code != 0:
        return "untestable", f"control exits with {code}"
    code, _, _ = _run(["sh", "-c", 'exec "$0" >&-', program], cwd)
    if code == 3:
        return "affected", "output ends up in the data file"
    return ("ok", "data file intact") if code == 0 else ("untestable", f"exits with {code}")


def run_all(advisories, binaries, jobs):
    """Runs every advisory on every binary: {binary: {advisory id: (outcome, evidence)}}."""
    # Package repros take the longest, so they start first.
    work = [(a, b) for a in sorted(advisories, key=lambda a: not a.network) for b in binaries]
    results = {b: {} for b in binaries}
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        for (a, b), got in zip(work, pool.map(lambda job: run_repro(*job), work)):
            results[b][a.id] = got
    return results
