#!/usr/bin/env python3
"""Run the offline Ops test scripts and report full, partial or failed verification."""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

INFRA = Path(__file__).resolve().parents[1]
TESTS = INFRA / "tests"
SCRIPT_RUNNER = TESTS / "support" / "script_evidence.py"
SKIP = re.compile(r"^\s*SKIP\s*:", re.IGNORECASE | re.MULTILINE)
COMPLETION = re.compile(r"^\s*(?:[✅✓]\s+\S|OK:|PASS\b)|\b(?:passed|OK)[!.]?\s*$", re.IGNORECASE | re.MULTILINE)
RESULTS = re.compile(r"^Results: ([1-9]\d*) passed, 0 failed\s*$", re.MULTILINE)
RESULTS_FRACTION = re.compile(r"^(?:Results: ([1-9]\d*)/\1 passed|\s*Passed: ([1-9]\d*)/\2)\s*$", re.MULTILINE)


@dataclass
class ScriptResult:
    path: str
    status: str
    exit_code: int
    assertions: int = 0
    unittest_cases: int = 0
    skipped_cases: list[str] = field(default_factory=list)
    script_skips: int = 0
    detail: str = ""

    def public_result(self) -> dict:
        return {
            "path": self.path,
            "status": self.status,
            "exit_code": self.exit_code,
            "assertions": self.assertions,
            "unittest_cases": self.unittest_cases,
            "skipped_cases": self.skipped_cases,
            "script_skips": self.script_skips,
        }


def stop_on_timeout(process: subprocess.Popen) -> None:
    try:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()
    except ProcessLookupError:
        pass
    try:
        process.communicate(timeout=3)
    except subprocess.TimeoutExpired:
        # A process outside the initial group may still hold a pipe open.
        pass


def classify(path: str, code: int, output: str, evidence: dict) -> ScriptResult:
    skipped_cases = evidence.get("skipped_cases", [])
    script_skips = len(SKIP.findall(output))
    result = ScriptResult(
        path, "passed", code, assertions=evidence.get("assertions", 0),
        unittest_cases=evidence.get("unittest_cases", 0), skipped_cases=skipped_cases, script_skips=script_skips,
    )

    empty_unittest = evidence.get("unittest_runs") and not result.unittest_cases
    checked_assertions = result.assertions > 0 and any(pattern.search(output) for pattern in (COMPLETION, RESULTS, RESULTS_FRACTION))
    if (code != 0 and not (code == 5 and empty_unittest)) or evidence.get("unittest_failed"):
        result.status = "failed"
        result.detail = output.strip()[-800:]
    elif skipped_cases or script_skips:
        result.status = "skipped"
        result.detail = f"{len(skipped_cases)} unittest case(s) and {script_skips} script skip marker(s)"
    elif empty_unittest or (not result.unittest_cases and not checked_assertions):
        result.status = "empty"
        result.detail = "no executed tests with completion evidence"
    return result


def run(path: Path, timeout: int) -> ScriptResult:
    relative = path.relative_to(INFRA.parent).as_posix()
    env = {
        **os.environ,
        "EMPIRE_CLIENT_CONFIG": "/nonexistent/empire-platform/client.env",
        "SOLO_EMPIRE_TASKS_BACKEND": "",
        "EMPIRE_TASKS_API": "",
        # Tests use fixtures for the knowledge store.
        "SOLO_DIARY_STORE": "off",
        "EMPIRE_KNOWLEDGE_API": "",
        "PYTHONUTF8": "1",
    }
    env.pop("PYTHONOPTIMIZE", None)
    with tempfile.TemporaryDirectory(prefix="ops-test-") as tmp:
        report = Path(tmp) / "evidence.json"
        with subprocess.Popen(
            [sys.executable, str(SCRIPT_RUNNER), str(path), str(report)], cwd=INFRA.parent, env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace",
            start_new_session=os.name == "posix",
        ) as process:
            try:
                stdout, stderr = process.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                stop_on_timeout(process)
                return ScriptResult(relative, "timeout", 124, detail=f"timed out after {timeout}s")
        try:
            evidence = json.loads(report.read_text(encoding="ascii"))
        except (OSError, ValueError):
            evidence = {}
        return classify(relative, process.returncode, stdout + "\n" + stderr, evidence)


def positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=positive_int, default=4)
    parser.add_argument("--timeout", type=positive_int, default=180)
    parser.add_argument("--only", help="run scripts with paths containing this string")
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--strict", action="store_true", help="require full discovery and no skips")
    parser.add_argument("--json", action="store_true", help="print a machine-readable report without test output")
    args = parser.parse_args()
    if args.strict and args.list:
        parser.error("--strict requires execution and cannot be combined with --list")
    discovered = sorted(TESTS.rglob("*_test.py"))
    selected = [path for path in discovered if args.only is None or args.only in path.as_posix()]
    if args.list:
        paths = [path.relative_to(INFRA.parent).as_posix() for path in selected]
        if args.json:
            print(json.dumps({"status": "listed", "scripts": paths}))
        else:
            print("\n".join(paths))
        return 0

    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        results = list(pool.map(lambda path: run(path, args.timeout), selected))
    passed = sum(result.status == "passed" for result in results)
    skipped = sum(result.status == "skipped" for result in results)
    failed = len(results) - passed - skipped
    partial = args.only is not None or skipped > 0
    status = "failed" if failed or not results else "partial" if partial else "passed"

    if args.json:
        print(json.dumps({
            "status": status,
            "strict": args.strict,
            "discovered": len(discovered),
            "selected": len(results),
            "passed": passed,
            "failed": failed,
            "skipped": skipped,
            "scripts": [result.public_result() for result in results],
        }))
    else:
        for result in results:
            print(f"{result.status.upper():7} {result.path}")
            if result.detail:
                print("    " + result.detail.replace("\n", "\n    "))
        print(f"\n{status.upper()}  {passed}/{len(selected)} test scripts passed, {skipped} skipped, {failed} failed")
        if not results:
            print("No matching test scripts found.")
        if args.strict and partial:
            print("Strict verification requires the complete suite with zero skips.")

    return int(status == "failed" or args.strict and status != "passed")


if __name__ == "__main__":
    raise SystemExit(main())
