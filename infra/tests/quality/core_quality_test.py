#!/usr/bin/env python3
"""Verify the cross-repository quality report and fail-closed result handling."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "quality"))
import core_quality as gate  # noqa: E402
import core_quality_suites as suites  # noqa: E402


class CoreQualityTest(unittest.TestCase):
    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        self.source = self.repo / "source.py"
        self.source.write_text("revision = 1\n", encoding="utf-8")
        self.git("add", "source.py")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "test fixture")

    def git(self, *arguments: str) -> str:
        return subprocess.check_output(["git", *arguments], cwd=self.repo, text=True).strip()

    def run_gate(self, *args: str, mutate=None, available=True) -> tuple[int, dict]:
        report = self.root / "result.json"
        repos = {"solo-ops": gate.Repository("fixture", "SOLO_OPS_ROOT")}
        roots = {"solo-ops": self.repo if available else self.root / "missing"}

        def assess(*_args, **_kwargs):
            if mutate:
                mutate()
            return [{"check": "test", "command": ["python", "test"], "status": "passed"}]

        with patch.object(gate, "REPOSITORIES", repos), patch.object(gate, "repository_roots", return_value=roots), \
                patch.object(gate, "run_suite", side_effect=assess), contextlib.redirect_stdout(io.StringIO()):
            code = gate.main(["--output", str(report), *args])
        return code, json.loads(report.read_text(encoding="utf-8"))

    def test_full_gate_requires_unchanged_revision_and_never_authorizes_release(self) -> None:
        code, report = self.run_gate()
        self.assertEqual(code, 0, report)
        self.assertTrue(report["full_core_gate"])
        self.assertFalse(report["release_ready"])
        target = report["targets"]["solo-ops"]
        self.assertEqual(target["before"], target["after"])
        self.assertEqual(target["before"]["head"], self.git("rev-parse", "HEAD"))

    def test_same_dirty_flag_does_not_hide_a_source_change(self) -> None:
        self.source.write_text("revision = 2\n", encoding="utf-8")
        code, report = self.run_gate(mutate=lambda: self.source.write_text("revision = 3\n", encoding="utf-8"))
        target = report["targets"]["solo-ops"]
        self.assertNotEqual(code, 0, report)
        self.assertTrue(target["before"]["dirty"] and target["after"]["dirty"])
        self.assertNotEqual(target["before"]["fingerprint"], target["after"]["fingerprint"])
        self.assertIn("checkout_changed", target["blockers"])
        self.assertFalse(report["full_core_gate"])

    def test_subset_missing_checkout_and_clean_requirement_are_reported(self) -> None:
        code, report = self.run_gate("--only", "solo-ops")
        self.assertEqual(code, 0, report)
        self.assertEqual(report["scope"], "core-subset")
        self.assertFalse(report["full_core_gate"])

        code, report = self.run_gate(available=False)
        self.assertNotEqual(code, 0)
        self.assertIn("checkout_unavailable", report["targets"]["solo-ops"]["blockers"])

        self.source.write_text("revision = 2\n", encoding="utf-8")
        code, report = self.run_gate("--require-clean")
        self.assertNotEqual(code, 0)
        self.assertIn("dirty_checkout", report["targets"]["solo-ops"]["blockers"])

    def test_environment_drops_credentials_and_ambient_test_filters(self) -> None:
        with patch.dict(os.environ, {
            "GH_TOKEN": "synthetic-token", "DATABASE_URL": "synthetic-url", "PYTEST_ADDOPTS": "-k one",
            "NODE_OPTIONS": "--require ./some-module",
        }):
            env = suites.offline_environment(self.root, {"solo-ops": self.repo})
        self.assertTrue(all(key not in env for key in ("GH_TOKEN", "DATABASE_URL", "PYTEST_ADDOPTS", "NODE_OPTIONS")))
        self.assertEqual(env["SOLO_OPS_ROOT"], str(self.repo))

    def test_python_suite_must_import_the_selected_checkout(self) -> None:
        env = suites.offline_environment(self.root, {})
        local = suites.check_python_source("source", "source", self.repo, Path(sys.executable), env, 5)
        outside = suites.check_python_source("foreign", "json", self.repo, Path(sys.executable), env, 5)
        self.assertEqual(local["status"], "passed")
        self.assertEqual(outside["error"], "python_checkout_mismatch")

    def test_pytest_never_accepts_dependency_skips_or_deselection(self) -> None:
        xml = self.root / "pytest.xml"
        xml.write_text(
            '<testsuites><testsuite><testcase classname="tests.test_cell" name="test_ready"/>'
            '<testcase classname="tests.test_cell" name="test_optional"><skipped message="dependency missing"/></testcase>'
            '</testsuite></testsuites>', encoding="utf-8",
        )
        report = suites.pytest_result(xml, "1 passed, 1 skipped, 2 deselected")
        self.assertEqual(report["passed"], 1)
        self.assertEqual(report["skipped_cases"], ["tests.test_cell.test_optional"])
        self.assertEqual(report["deselected"], 2)
        self.assertFalse(suites.full_pytest_pass(report))

    def test_cellkit_requires_the_same_function_to_pass_before_accepting_a_fixture_skip(self) -> None:
        kit = self.root / "kit.xml"
        finance = self.root / "finance.xml"
        kit.write_text(
            '<testsuites><testsuite>'
            '<testcase classname="tests.kit.test_contract" name="test_money[widget]">'
            '<properties><property name="cellkit.test_function" value="cellkit.contract.test_money"/>'
            '<property name="cellkit.not_applicable" value="money_field"/></properties>'
            '<skipped type="pytest.skip" message="fixture capability unavailable"/></testcase>'
            '<testcase classname="tests.kit.test_contract" name="test_money[part]">'
            '<properties><property name="cellkit.test_function" value="cellkit.contract.test_money"/></properties>'
            '<skipped type="pytest.skip" message="fixture capability unavailable"/></testcase>'
            '<testcase classname="tests.kit.test_contract" name="test_currency[widget]">'
            '<properties><property name="cellkit.test_function" value="cellkit.contract.test_currency"/>'
            '<property name="cellkit.not_applicable" value="currency_field"/></properties>'
            '<skipped type="pytest.skip" message="fixture capability unavailable"/></testcase>'
            '<testcase classname="tests.kit.test_contract" name="test_unrelated"/>'
            '</testsuite></testsuites>', encoding="utf-8",
        )
        finance.write_text(
            '<testsuites><testsuite><testcase classname="tests.finance.test_contract" name="test_money[account]">'
            '<properties><property name="cellkit.test_function" value="cellkit.contract.test_money"/></properties>'
            '</testcase></testsuite></testsuites>', encoding="utf-8",
        )
        kit_result = suites.pytest_result(kit, "", fixture_evidence=True)
        finance_result = suites.pytest_result(finance, "", fixture_evidence=True)
        checks = [
            suites.result_check("kit", ["pytest"], kit_result, False, 0),
            suites.result_check("finance", ["pytest"], finance_result, True, 0),
        ]
        suites.classify_cellkit_applicability(checks)
        self.assertEqual(checks[0]["status"], "failed")
        self.assertEqual(checks[0]["skipped_cases"], [
            "tests.kit.test_contract.test_money[part]", "tests.kit.test_contract.test_currency[widget]",
        ])
        self.assertEqual(checks[0]["not_applicable_cases"], [{
            "case": "tests.kit.test_contract.test_money[widget]",
            "test_function": "cellkit.contract.test_money",
            "fixture_requirement": "money_field",
            "covered_by": {"check": "finance", "case": "tests.finance.test_contract.test_money[account]"},
        }])
        self.assertNotIn("executed_functions", checks[1])

    def test_cellkit_cannot_use_a_failed_or_deselected_suite_as_a_witness(self) -> None:
        case = "tests.kit.test_contract.test_money[widget]"
        function = "cellkit.contract.test_money"
        for code, deselected in ((1, 0), (0, 1)):
            with self.subTest(code=code, deselected=deselected):
                source = {
                    "passed": 1, "failed_cases": [], "skipped_cases": [case], "deselected": 0,
                    "fixture_skips": {case: {"test_function": function, "fixture_requirement": "money_field"}},
                }
                witness = {
                    "passed": 1, "failed_cases": [], "skipped_cases": [], "deselected": deselected,
                    "executed_functions": {function: "tests.finance.test_contract.test_money[account]"},
                }
                checks = [
                    suites.result_check("kit", ["pytest"], source, False, 0),
                    suites.result_check("finance", ["pytest"], witness, False, code),
                ]
                suites.classify_cellkit_applicability(checks)
                self.assertEqual(checks[0]["skipped_cases"], [case])
                self.assertEqual(checks[0]["status"], "failed")

    def test_owner_web_missing_release_script_is_a_blocker(self) -> None:
        (self.repo / "package.json").write_text('{"scripts":{"test":"vitest run"}}', encoding="utf-8")
        result = suites.run_suite("solo-web", self.repo, {}, self.root, 1)
        self.assertEqual(result[0]["status"], "failed")
        self.assertEqual(result[0]["error"], "release_command_missing")

    def test_web_gate_requires_evidence_of_every_release_phase(self) -> None:
        (self.repo / "package.json").write_text('{"scripts":{"check:release":"node gate.js"}}', encoding="utf-8")
        partial = json.dumps({"status": "passed", "phases": {"typecheck": "passed"}})
        with patch.object(suites, "run_command", return_value=("ok", partial, 0)):
            result = suites.run_suite("solo-web", self.repo, {}, self.root, 1)
        self.assertEqual(result[0]["status"], "failed")
        self.assertFalse(result[0]["phases_passed"]["browser"])

    def test_node_test_summary_rejects_skips_and_missing_evidence(self) -> None:
        report, passed = suites.node_tap_result(
            "ok 1 - ordinary test\nok 2 - dependent test # SKIP missing checkout\n"
            "# tests 2\n# pass 1\n# fail 0\n# cancelled 0\n# skipped 1\n# todo 0\n"
        )
        self.assertFalse(passed)
        self.assertEqual(report["skipped_cases"], ["dependent test"])
        with self.assertRaises(ValueError):
            suites.node_tap_result("OK")

    @unittest.skipUnless(os.name == "posix", "requires POSIX process groups")
    def test_command_timeout_stops_children(self) -> None:
        marker = self.root / "child-survived"
        child = f"import time; from pathlib import Path; time.sleep(2); Path({str(marker)!r}).touch()"
        parent = f"import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', {child!r}]); time.sleep(10)"
        state, _, exit_code = suites.run_command([sys.executable, "-c", parent], self.repo, {}, 1)
        self.assertEqual((state, exit_code), ("timeout", 124))
        time.sleep(1.1)
        self.assertFalse(marker.exists())


if __name__ == "__main__":
    unittest.main()
