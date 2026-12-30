"""Run the bundled Lookback CLI and report the results to GitHub Actions."""

import json
import os
import subprocess
import sys
from pathlib import Path

CLI = Path(__file__).resolve().parents[1] / "bin" / "lookback"


def outputs(report):
    rows = report["advisories"]
    return {
        "version": report["version"],
        "measured": json.dumps(report["measured"]),
        "advisory-count": len(rows),
        "match-count": sum(bool(row["hints"]) for row in rows),
        "failing-ids": json.dumps(report["failing"]),
    }


def log(text):
    # A path or input can contain newlines and runner commands.
    print(str(text).replace("\r", r"\r").replace("\n", r"\n").replace("##[", "# #[").replace("::", ": :"))


def publish(report):
    values, rows = outputs(report), report["advisories"]
    if output := os.getenv("GITHUB_OUTPUT"):
        with open(output, "a", encoding="utf-8") as file:
            for key, value in values.items():
                print(f"{key}={value}", file=file)

    # Keep project-controlled paths and source text out of Markdown.
    lines = [f"### Lookback · Blood {report['version']}", ""]
    if not report["measured"] and rows:
        lines.append(f"This release has no measurements. {len(rows)} advisories apply to locked packages.")
    elif not report["measured"]:
        lines.append("This release has no measurements. No conclusions can be drawn.")
    else:
        lines.append(f"{values['advisory-count']} applicable advisories, {values['match-count']} with source hints "
                     f"across {report['files_scanned']} files.")
    if report["unmeasured_packages"]:
        lines.append("Some locked packages have no measurements. Their results use the compiler version.")
    if report["unresolved_packages"]:
        lines.append("The release of some locked packages is unknown. Their results use the compiler version.")
    if report["missing"]:
        lines.append("Not measured on this release: " + ", ".join(report["missing"]))
    if report["untestable"]:
        lines.append("Unmeasurable advisories: " + ", ".join(report["untestable"]))
    if report["failing"]:
        lines.append("**Threshold reached:** " + ", ".join(report["failing"]))
    for line in lines:
        log(line)
    if report["advisories"]:
        lines.extend(["", "| Advisory | Severity | Source hints |", "| --- | --- | ---: |"])
        for row in report["advisories"]:
            lines.append(f"| [{row['id']}]({row['url']}) {row['title']} | {row['severity']} | {len(row['hints'])} |")
        lines.extend(["", "Source hints are heuristic. Review the step log for locations and workarounds."])
    if summary := os.getenv("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as file:
            print("\n".join(lines), file=file)
    for row in report["advisories"]:
        log(f"{row['id']}  {row['severity']}  {row['title']}  {row['url']}")
        log(f"  workaround: {row['workaround']}")
        for hint in row["hints"][:5]:
            log(f"  hint: {hint['path']}:{hint['line']}: {hint['note']}")
        if len(row["hints"]) > 5:
            log(f"  {len(row['hints']) - 5} more hints")


def main():
    hits = os.environ["LOOKBACK_HITS_ONLY"].lower()
    if hits not in {"true", "false"}:
        print("lookback: hits-only must be true or false", file=sys.stderr)
        return 2
    args = [sys.executable, "-I", "-X", "utf8", str(CLI), "check", "--json"]
    if version := os.environ["LOOKBACK_VERSION"]:
        args.append("--version=" + version)
    if severity := os.environ["LOOKBACK_FAIL_ON"]:
        args.append("--fail-on=" + severity)
    if hits == "true":
        args.append("--hits-only")
    args.extend("--ignore=" + item for item in os.environ["LOOKBACK_IGNORE"].split())
    args.extend(["--", os.environ["LOOKBACK_PATH"] or "."])
    result = subprocess.run(args, capture_output=True, encoding="utf-8")
    if result.stderr:
        log(result.stderr.strip())
    if result.returncode not in (0, 1) or not result.stdout:
        return 2
    publish(json.loads(result.stdout))
    return result.returncode


if __name__ == "__main__":
    sys.exit(main())
