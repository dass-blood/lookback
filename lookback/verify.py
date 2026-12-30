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
from contextlib import suppress
from pathlib import Path

TIMEOUT = 180
GRACE = 5  # for a killed process to let go of its pipes
MANIFEST = 'Package { name: "repro" }\n'
CODE = re.compile(r"\]\s+(?:rejected|unsupported)\s+([a-z_]+)")
LINE = re.compile(r"\(repro\.blood:(\d+)\)")
TRAP = re.compile(r"blood trap: ([a-z0-9_]+)")


# What blood and the programs it builds get to see of our environment. Repros can be
# code from an issue, so tokens and everything else stay out.
PASSED = {
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "TERM", "NO_COLOR", "TZ", "LANG", "LANGUAGE", "TMPDIR", "TMP", "TEMP",
    "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_RUNTIME_DIR",
    # Finding libraries, compilers and SDKs
    "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH", "DEVELOPER_DIR", "SDKROOT", "INCLUDE", "LIB", "LIBPATH",
    "BLOOD_CC", "BLOOD_LLVM_BIN", "BLOOD_LIBLLVM", "BLOOD_LLVM_DLL", "BLOOD_WASM_LD", "BLOOD_GIT",
    # Downloading packages and keeping them
    "SSL_CERT_FILE", "SSL_CERT_DIR", "NIX_SSL_CERT_FILE", "CURL_CA_BUNDLE", "GIT_SSL_CAINFO", "GIT_SSL_CAPATH",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "BLOOD_CACHE_DIR", "BLOOD_PKG_CACHE", "BLOOD_CACHE_MAX_GB", "BLOOD_OFFLINE", "BLOOD_JOBS", "BLOOD_THREADS",
    # Windows starts and builds nothing without these
    "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "USERNAME",
    "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432",
    "COMMONPROGRAMFILES", "COMMONPROGRAMFILES(X86)", "OS", "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS",
}


class VerifyError(Exception):
    pass


def _environment():
    env = {}
    for name, value in os.environ.items():
        known = name.upper() in PASSED or name.startswith("LC_")
        # A proxy URL can have a password in it.
        if known and not (name.upper().endswith("_PROXY") and "@" in value):
            env[name] = value
    # Run the binary we were given, whatever a manifest nearby pins.
    env["BLOOD_TOOLCHAIN"] = "local"
    env["BLOOD_NO_VERDICT_CACHE"] = "1"
    return env


def _kill(process):
    """Stops a process and everything it started."""
    # Either can fail when the process is already gone. Then there is nothing left to do.
    if os.name == "nt":
        with suppress(OSError, subprocess.TimeoutExpired):
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)], capture_output=True, timeout=GRACE)
    else:
        # macOS answers EPERM for a process that ended and was not waited for yet.
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)
    with suppress(OSError):
        process.kill()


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
        try:
            process.communicate(timeout=GRACE)
        except subprocess.TimeoutExpired:
            # Something it started left the group and still holds the pipes. On Windows,
            # closing them would wait for the threads that read them.
            if os.name != "nt":
                process.stdout.close()
                process.stderr.close()
        return None, "", ""
    return process.returncode, out, err


def _folder():
    # A process that got away can still write here. That must not end the whole run.
    return tempfile.TemporaryDirectory(prefix="lookback-", ignore_cleanup_errors=True)


def find_blood(path=None):
    found = shutil.which(path or "blood")
    if not found:
        raise VerifyError(f"cannot run {path or 'blood'}: no such program")
    return str(Path(found).resolve())


def release_info(blood):
    with _folder() as cwd:
        code, out, err = _run([blood, "--version"], cwd)
    # Not `\b`, since 0.0.27-dev is not 0.0.27.
    match = re.match(r"blood (\d+\.\d+\.\d+)(?!\S)", out or "", re.ASCII)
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


def _choices(text):
    """The tests in the output of `blood test --json`. VerifyError if it is not a report as we know it."""
    def need(ok, what):
        if not ok:
            raise VerifyError(f"bad report, {what}")

    def count(value):
        # True is an int too.
        return type(value) is int and value >= 0

    try:
        choices = json.loads(text)["choices"]
    except (ValueError, KeyError, TypeError):
        choices = None
    if not choices:
        raise VerifyError("blood test gave no report")
    need(isinstance(choices, list), "no list of tests")
    for choice in choices:
        need(isinstance(choice, dict) and isinstance(choice.get("name"), str), "a test has no name")
        name = choice["name"].removeprefix("repro.")
        need(isinstance(choice.get("refusal") or "", str), f"unknown refusal of {name!r}")
        if choice.get("refusal"):
            continue
        seen = choice.get("observation")
        need(isinstance(seen, dict) and isinstance(seen.get("stop"), str), f"{name!r} did not run")
        need(count(choice.get("cases")) and count(seen.get("ran")), f"no number of cases for {name!r}")
        need(isinstance(seen.get("detail") or "", str), f"unknown detail of {name!r}")
    return choices


def judge(advisory, choices):
    """Turns the per-test report of `blood test --json` into (outcome, evidence)."""
    bad, unknown, notes, bugs, controls = None, None, [], 0, 0
    for choice in choices:
        name = choice["name"].removeprefix("repro.")
        refusal = choice.get("refusal") or ""
        seen = choice.get("observation") or {}
        # Without a case nothing was tested, so that is no pass.
        passed = seen.get("stop") == "Complete" and seen.get("ran") == choice.get("cases") and bool(seen.get("ran"))
        detail = seen.get("detail") or ""
        code = CODE.search(refusal)
        code = code[1] if code else "unknown refusal"
        if name.startswith("control: "):
            if not passed:
                why = f"refused, {code}" if refusal else "failed"
                return "untestable", f"control {why}"
            controls += 1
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
        elif seen.get("stop") == "Complete" and not passed:
            unknown = unknown or f"ran {seen.get('ran')} of {choice.get('cases')} cases"
        elif not passed:
            bad = bad or _failure(detail)
    if not controls:
        return "untestable", "no control ran"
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


def run_repro(advisory, blood, version):
    with _folder() as cwd:
        shutil.copy(advisory.repro, cwd)
        manifest = advisory.manifest(version)
        if manifest:
            shutil.copy(manifest, Path(cwd, "package.blood"))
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
            choices = _choices(out)
        except VerifyError as e:
            return "untestable", str(e)
        return judge(advisory, choices)


def _run_with_closed_stdout(blood, cwd):
    if os.name == "nt":
        return "untestable", "needs a shell that can close stdout"
    program = os.path.join(cwd, "repro.bin")
    code, _, _ = _run([blood, "build", "repro.main", "-o", program], cwd)
    if code != 0:
        return "untestable", "blood build " + ("timed out" if code is None else "failed")
    if not os.path.isfile(program):
        return "untestable", "blood build made no program"
    code, _, _ = _run([program], cwd)
    if code != 0:
        return "untestable", f"control exits with {code}"
    code, _, _ = _run(["sh", "-c", 'exec "$0" >&-', program], cwd)
    if code == 3:
        return "affected", "output ends up in the data file"
    return ("ok", "data file intact") if code == 0 else ("untestable", f"exits with {code}")


def run_all(advisories, binaries, jobs):
    """Runs every advisory on every binary of {binary: release}: {binary: {advisory id: (outcome, evidence)}}."""
    # Package repros take the longest, so they start first.
    work = [(a, b) for a in sorted(advisories, key=lambda a: not a.network) for b in binaries]
    results = {b: {} for b in binaries}
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        for (a, b), got in zip(work, pool.map(lambda job: run_repro(*job, binaries[job[1]]), work)):
            results[b][a.id] = got
    return results
