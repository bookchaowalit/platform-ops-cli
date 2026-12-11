"""Local test commands and evidence readers for the owning core repositories."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import tempfile
from pathlib import Path
from xml.etree import ElementTree

ROOT_VARIABLES = {
    "solo-ops": "SOLO_OPS_ROOT",
    "solo-mcp": "SOLO_MCP_ROOT",
    "empire-platform": "SOLO_PLATFORM_ROOT",
    "solo-cell-kit": "SOLO_CELL_KIT_ROOT",
    "solo-web": "SOLO_WEB_ROOT",
}
WEB_PHASES = {"typecheck", "unit", "auth-parity", "build", "browser"}


def offline_environment(scratch: Path, roots: dict[str, Path]) -> dict[str, str]:
    allowed = (
        "PATH", "LANG", "LC_ALL", "TZ", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT",
        "LD_LIBRARY_PATH", "EMPIRE_PG_BIN", "SERVICE_AUTH_PYTHON", "PLAYWRIGHT_BROWSERS_PATH",
        "SOLO_PLATFORM_PYTHON", "SOLO_CELL_KIT_PYTHON", "SOLO_BOOK_DEV_GITHUB_ROOT",
        "SOLO_REGISTRY_DIR", "SOLO_SKILLS_ROOT", "SOLO_INTEGRATIONS_ROOT",
    )
    env = {key: os.environ[key] for key in allowed if key in os.environ}
    home = scratch / "home"
    home.mkdir(exist_ok=True)
    env.update({
        "HOME": str(home),
        "USERPROFILE": str(home),
        "XDG_CONFIG_HOME": str(home),
        "XDG_CACHE_HOME": str(home / "cache"),
        # Keep PostgreSQL socket paths within the OS limit.
        "TMPDIR": tempfile.gettempdir(),
        "PYTHONNOUSERSITE": "1",
        "PYTHONUTF8": "1",
        "EMPIRE_CLIENT_CONFIG": str(scratch / "unconfigured-client.env"),
        "SOLO_DIARY_STORE": "off",
        "SECRETS_PROVIDER": "env",
        "SECRETS_FALLBACK_ENV": "false",
        "npm_config_offline": "true",
        "npm_config_update_notifier": "false",
        "NEXT_TELEMETRY_DISABLED": "1",
        "GIT_AUTHOR_NAME": "Quality fixture",
        "GIT_AUTHOR_EMAIL": "quality@example.invalid",
        "GIT_COMMITTER_NAME": "Quality fixture",
        "GIT_COMMITTER_EMAIL": "quality@example.invalid",
    })
    for target, root in roots.items():
        env[ROOT_VARIABLES[target]] = str(root)
    for variable, space in (("SOLO_ARCHITECTURE_ROOT", "architecture-docs"), ("SOLO_KNOWLEDGE_ROOT", "knowledge-base")):
        override = os.environ.get(variable)
        snapshot = Path.home() / ".cache" / "solo-empire" / space
        if override or (snapshot / ".snapshot.json").is_file():
            env[variable] = str((Path(override).expanduser() if override else snapshot).resolve())
    env.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(Path.home() / ".cache" / "ms-playwright"))
    return env


def run_command(
    command: list[str], cwd: Path, env: dict[str, str], timeout: int,
) -> tuple[str, str, int | None]:
    """Return outcome and temporary stdout for structured evidence readers."""
    try:
        # nosemgrep: python.lang.compatibility.python36.python36-compatibility-Popen1, python.lang.compatibility.python36.python36-compatibility-Popen2 -- runs on Python 3.12; the Python 3.6 encoding/errors compatibility check does not apply
        child = subprocess.Popen(
            command, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
            start_new_session=os.name == "posix",
        )
    except OSError:
        return "command_unavailable", "", None
    with child:
        try:
            stdout, _ = child.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                if os.name == "posix":
                    os.killpg(child.pid, signal.SIGKILL)
                else:
                    child.kill()
            except ProcessLookupError:
                pass
            try:
                child.communicate(timeout=3)
            except subprocess.TimeoutExpired:
                pass
            return "timeout", "", 124
    return ("ok" if child.returncode == 0 else "command_failed"), stdout, child.returncode


def failed_check(name: str, invocation: list[str], error: str, code: int | None = None) -> dict:
    return {"check": name, "command": invocation, "status": "failed", "error": error, "exit_code": code}


def result_check(name: str, invocation: list[str], summary: dict, full_pass: bool, code: int) -> dict:
    if full_pass and code == 0:
        return {"check": name, "command": invocation, "status": "passed", "exit_code": code, **summary}
    return {**failed_check(name, invocation, "incomplete_or_failed_tests", code), **summary}


def case_property(case: ElementTree.Element, name: str, pattern: str) -> str | None:
    values = [prop.get("value") for prop in case.findall("properties/property") if prop.get("name") == name]
    if len(values) == 1 and values[0] and re.fullmatch(pattern, values[0]):
        return values[0]
    return None


def pytest_result(report: Path, stdout: str, *, fixture_evidence: bool = False) -> dict:
    # nosemgrep: python.lang.security.use-defused-xml-parse.use-defused-xml-parse -- pytest's own --junitxml report in this run's private TemporaryDirectory, not external input
    tree = ElementTree.parse(report)
    passed = 0
    failed = []
    skipped = []
    executed_functions = {}
    fixture_skips = {}
    for case in tree.iter("testcase"):
        name = f"{case.get('classname', '')}.{case.get('name', '')}"
        skip = case.find("skipped")
        function = None
        if fixture_evidence:
            function = case_property(case, "cellkit.test_function", r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+")
        if skip is not None:
            skipped.append(name)
            if function and skip.get("type") == "pytest.skip":
                requirement = case_property(case, "cellkit.not_applicable", r"[a-z][a-z0-9_]*")
                if requirement:
                    fixture_skips[name] = {"test_function": function, "fixture_requirement": requirement}
        elif case.find("failure") is not None or case.find("error") is not None:
            failed.append(name)
        else:
            passed += 1
            if function:
                executed_functions.setdefault(function, name)
    deselected = re.findall(r"\b([1-9]\d*) deselected\b", stdout)
    summary = {"passed": passed, "failed_cases": failed, "skipped_cases": skipped, "deselected": max(map(int, deselected), default=0)}
    if fixture_evidence:
        summary.update(executed_functions=executed_functions, fixture_skips=fixture_skips)
    return summary


def full_pytest_pass(summary: dict) -> bool:
    return bool(summary["passed"] and not (summary["failed_cases"] or summary["skipped_cases"] or summary["deselected"]))


def run_pytest(
    name: str, path: Path, python: Path, arguments: list[str], env: dict[str, str], scratch: Path, timeout: int,
    *, fixture_evidence: bool = False,
) -> dict:
    report = scratch / f"{name}.xml"
    metadata_format = ["-o", "junit_family=xunit1"] if fixture_evidence else []
    args = ["-m", "pytest", "-o", "addopts=", *metadata_format, "--color=no", "-q", *arguments]
    display = ["python", *args, "--junitxml=<temporary>"]
    outcome, stdout, code = run_command([str(python), *args, f"--junitxml={report}"], path, env, timeout)
    if outcome in {"timeout", "command_unavailable"}:
        return failed_check(name, display, outcome, code)
    try:
        result = pytest_result(report, stdout, fixture_evidence=fixture_evidence)
    except (OSError, ElementTree.ParseError):
        return failed_check(name, display, "pytest_evidence_missing" if outcome == "ok" else outcome, code)
    return result_check(name, display, result, full_pytest_pass(result), code)


def classify_cellkit_applicability(checks: list[dict]) -> None:
    """Confirm each capability omission with an executed case of the same implementation."""
    witnesses = {}
    for check in checks:
        functions = check.pop("executed_functions", {})
        if check.get("exit_code") == 0 and not (check.get("failed_cases") or check.get("deselected")):
            for function, case in functions.items():
                witnesses.setdefault(function, {"check": check["check"], "case": case})

    for check in checks:
        candidates = check.pop("fixture_skips", {})
        unresolved = []
        inapplicable = []
        for case in check.get("skipped_cases", []):
            candidate = candidates.get(case)
            covered_by = witnesses.get(candidate["test_function"]) if candidate else None
            if covered_by and covered_by != {"check": check["check"], "case": case}:
                inapplicable.append({"case": case, **candidate, "covered_by": covered_by})
            else:
                unresolved.append(case)
        if "skipped_cases" not in check:
            continue
        check["skipped_cases"] = unresolved
        check["not_applicable_cases"] = inapplicable
        if (check.get("error") == "incomplete_or_failed_tests" and check["exit_code"] == 0
                and full_pytest_pass(check)):
            check["status"] = "passed"
            del check["error"]


def script_summary(data: dict) -> dict:
    scripts = data["scripts"]
    if (
        not data["strict"] or data["selected"] != data["discovered"] or len(scripts) != data["selected"]
        or len({script["path"] for script in scripts}) != len(scripts)
    ):
        raise ValueError("not a complete strict script run")
    return {
        "passed": sum(script["status"] == "passed" for script in scripts),
        "failed_cases": [script["path"] for script in scripts if script["status"] not in {"passed", "skipped"}],
        "skipped_cases": [
            case
            for script in scripts if script["status"] == "skipped"
            for case in (script["skipped_cases"] or [script["path"]])
        ],
    }


def run_ops(path: Path, env: dict[str, str], timeout: int) -> list[dict]:
    command = ["python3", "infra/tests/run_all.py", "--strict", "--json"]
    outcome, stdout, code = run_command(command, path, env, timeout)
    try:
        data = json.loads(stdout)
        summary = script_summary(data)
    except (ValueError, TypeError, KeyError):
        return [failed_check("ops-offline", command, "script_evidence_missing" if outcome == "ok" else outcome, code)]
    passed = data["status"] == "passed" and bool(summary["passed"]) and not (summary["failed_cases"] or summary["skipped_cases"])
    return [result_check("ops-offline", command, summary, passed, code)]


def node_tap_result(stdout: str) -> tuple[dict, bool]:
    metrics = dict(re.findall(r"^# (tests|pass|fail|cancelled|skipped|todo) (\d+)\s*$", stdout, flags=re.MULTILINE))
    expected = {"tests", "pass", "fail", "cancelled", "skipped", "todo"}
    if expected != metrics.keys():
        raise ValueError("Node test summary missing")
    counts = {key: int(value) for key, value in metrics.items()}
    skipped = re.findall(r"^\s*ok \d+ - (.+?)\s+# SKIP(?:\s+.*)?$", stdout, flags=re.MULTILINE)
    summary = {
        "passed": counts["pass"],
        "failed": counts["fail"] + counts["cancelled"],
        "skipped": counts["skipped"],
        "skipped_cases": skipped,
        "todo": counts["todo"],
    }
    return summary, counts["tests"] == counts["pass"] > 0 and not (summary["failed"] or summary["skipped"] or summary["todo"])


def run_mcp(path: Path, env: dict[str, str], timeout: int) -> list[dict]:
    typecheck = ["npm", "run", "typecheck"]
    outcome, _, code = run_command(typecheck, path, env, timeout)
    first = result_check("mcp-typecheck", typecheck, {}, True, code) if outcome == "ok" else failed_check("mcp-typecheck", typecheck, outcome, code)
    command = ["npm", "test"]
    outcome, stdout, code = run_command(command, path, {**env, "NODE_OPTIONS": "--test-reporter=tap"}, timeout)
    try:
        summary, passed = node_tap_result(stdout)
    except ValueError:
        return [first, failed_check("mcp-contracts", command, "node_test_evidence_missing" if outcome == "ok" else outcome, code)]
    return [first, result_check("mcp-contracts", command, summary, passed, code)]


def run_web(path: Path, env: dict[str, str], timeout: int) -> list[dict]:
    command = ["npm", "run", "--silent", "check:release", "--", "--json"]
    try:
        scripts = json.loads((path / "package.json").read_text(encoding="utf-8"))["scripts"]
    except (OSError, ValueError, KeyError, TypeError):
        return [failed_check("web-release", command, "owner_package_unreadable")]
    if not isinstance(scripts, dict):
        return [failed_check("web-release", command, "owner_package_unreadable")]
    if "check:release" not in scripts:
        return [failed_check("web-release", command, "release_command_missing")]
    outcome, stdout, code = run_command(command, path, env, timeout)
    try:
        data = json.loads(stdout)
        phases = data["phases"]
        if not isinstance(phases, dict):
            raise ValueError("release phases must be a mapping")
        summary = {phase: phases.get(phase) == "passed" for phase in sorted(WEB_PHASES)}
        passed = data["status"] == "passed" and all(summary.values())
    except (ValueError, TypeError, KeyError):
        return [failed_check("web-release", command, "web_release_evidence_missing" if outcome == "ok" else outcome, code)]
    return [result_check("web-release", command, {"phases_passed": summary}, passed, code)]


def check_python_source(
    name: str, module: str, path: Path, python: Path, env: dict[str, str], timeout: int,
) -> dict:
    probe = (
        "import importlib.util, pathlib, sys; "
        "spec = importlib.util.find_spec(sys.argv[1]); "
        "sys.exit(0 if spec and spec.origin and pathlib.Path(spec.origin).resolve()"
        ".is_relative_to(pathlib.Path(sys.argv[2])) else 1)"
    )
    display = ["python", "-c", probe, module, "<checkout>"]
    outcome, _, code = run_command([str(python), "-c", probe, module, str(path)], path, env, timeout)
    if outcome == "ok":
        return result_check(name, display, {}, True, code)
    error = "python_checkout_mismatch" if outcome == "command_failed" else outcome
    return failed_check(name, display, error, code)


def run_suite(target: str, path: Path, env: dict[str, str], scratch: Path, timeout: int) -> list[dict]:
    if target == "solo-ops":
        return run_ops(path, env, timeout)
    if target == "solo-mcp":
        return run_mcp(path, env, timeout)
    if target == "solo-web":
        return run_web(path, env, timeout)
    if target == "empire-platform":
        python = Path(env.get("SOLO_PLATFORM_PYTHON", str(path / ".venv/bin/python")))
        source = check_python_source("platform-source", "empire_platform", path, python, env, timeout)
        if source["status"] != "passed":
            return [source]
        return [source, run_pytest("platform-pytest", path, python, ["tests"], env, scratch, timeout)]

    python = Path(env.get("SOLO_CELL_KIT_PYTHON", str(path / ".venv/bin/python")))
    source = check_python_source("cellkit-source", "cellkit", path, python, env, timeout)
    if source["status"] != "passed":
        return [source]
    results = [run_pytest("cellkit-generated", path, python, ["tests/kit"], env, scratch, timeout, fixture_evidence=True)]
    for fixture in ("finance-accounts", "finance-transactions"):
        fixture_env = {**env, "CELLKIT_ROOT": f"tests/fixtures/{fixture}"}
        results.append(run_pytest(
            f"cellkit-{fixture}", path, python, ["tests/finance"], fixture_env, scratch, timeout, fixture_evidence=True,
        ))
    classify_cellkit_applicability(results)
    return [source, *results]
