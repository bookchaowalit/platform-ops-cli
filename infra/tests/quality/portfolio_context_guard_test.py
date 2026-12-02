#!/usr/bin/env python3
"""Static portfolio context checks exercise declarations without opening cells."""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "infra" / "scripts" / "utils"))
import portfolio_context_guard as guard  # noqa: E402


class PortfolioContextGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.context_registry = Path(scratch.name) / "contexts.yaml"
        self.role_registry = Path(scratch.name) / "roles.yaml"
        self.context = {"slug": "declared", "name": "Declared", "context_type": "personal"}
        self.role = {"id": "reader", "name": "Reader", "category": "personal", "contexts": ["derived"]}
        self.write_registries([self.context], [self.role])

    def write_registries(self, contexts: list[dict], roles: list[dict]) -> None:
        self.context_registry.write_text(yaml.safe_dump({"explicit_contexts": contexts}), encoding="utf-8")
        self.role_registry.write_text(yaml.safe_dump({"roles": roles}), encoding="utf-8")

    def run_guard(self, *arguments: str, knowledge_missing: bool = False):
        with (
            patch.dict(os.environ, {"SOLO_EMPIRE_CI": "1"}),
            patch.object(sys, "argv", ["portfolio_context_guard.py", *arguments]),
            patch.object(guard, "CONTEXT_REGISTRY", self.context_registry),
            patch.object(guard, "PERSONAL_ROLE_REGISTRY", self.role_registry),
            patch.object(guard, "skip_without_architecture"),
            patch.object(guard, "knowledge_checkout_missing", return_value=knowledge_missing),
            redirect_stdout(io.StringIO()) as output,
        ):
            status = guard.main()
        return status, output.getvalue()

    def test_static_mode_checks_declarations_without_opening_clients(self) -> None:
        with (
            patch.object(guard, "open_cell_store", side_effect=AssertionError("unexpected cell access")),
            patch.object(guard, "open_task_store", side_effect=AssertionError("unexpected task access")),
            patch.object(guard, "seed", side_effect=AssertionError("unexpected seed")),
        ):
            status, output = self.run_guard()
        self.assertEqual(status, 0, output)
        self.assertIn("1 explicit contexts and 1 personal roles", output)
        self.assertIn("SKIP: live", output)

    def test_duplicate_identifiers_and_malformed_references_fail_offline(self) -> None:
        for contexts, roles, message in (
            ([self.context, self.context], [self.role], "duplicate slug"),
            ([self.context], [self.role, self.role], "duplicate id"),
            ([self.context], [{**self.role, "contexts": "derived"}], "contexts must be a list"),
            ([{"slug": "declared"}], [self.role], "name must be a non-empty string"),
        ):
            with self.subTest(message=message):
                self.write_registries(contexts, roles)
                with patch.object(guard, "open_cell_store", side_effect=AssertionError("unexpected cell access")):
                    status, output = self.run_guard()
                self.assertEqual(status, 1, output)
                self.assertIn(message, output)

    def test_live_and_report_flags_require_live_data_even_in_ci(self) -> None:
        for flag in ("--live", "--report"):
            with self.subTest(flag=flag), patch.object(
                guard, "open_cell_store", side_effect=guard.ClientConfigError("simulated missing live config")
            ) as store:
                status, output = self.run_guard(flag)
                self.assertEqual(status, 1)
                self.assertIn("simulated missing live config", output)
                self.assertNotIn("SKIP: live", output)
                store.assert_called_once_with("goals", guard.AUTOMATION)

    def test_explicit_live_check_requires_knowledge_source(self) -> None:
        with patch.object(guard, "open_cell_store", side_effect=AssertionError("unexpected cell access")):
            status, output = self.run_guard("--live", knowledge_missing=True)
        self.assertEqual(status, 1)
        self.assertIn("require a knowledge root", output)

    def test_docs_gate_forces_static_settings_for_all_included_guards(self) -> None:
        if shutil.which("task") is None:
            self.skipTest("Go Task is required for the Taskfile integration check")
        docs_task = yaml.safe_load((ROOT / "Taskfile.yml").read_text(encoding="utf-8"))["tasks"]["docs:check"]
        guard_names = (
            "rnd:check", "evidence:check", "step:check", "role-tasks:check",
            "portfolio:contexts:check", "evaluation:check", "engagements:review:strict", "contracts:check",
        )
        tasks = {"docs:check": docs_task}
        for name in guard_names:
            tasks[name] = {"cmds": [
                'test "$SOLO_EMPIRE_CI" = 1',
                'test "$EMPIRE_CLIENT_CONFIG" = /nonexistent/empire-platform/client.env',
                f"echo static: {name}",
            ]}
        path = self.context_registry.parent / "Taskfile.yml"
        path.write_text(yaml.safe_dump({"version": "3", "tasks": tasks}), encoding="utf-8")
        env = {**os.environ, "SOLO_EMPIRE_CI": "0", "EMPIRE_CLIENT_CONFIG": "/nonexistent/inherited.env"}
        result = subprocess.run(
            ["task", "--dir", str(path.parent), "docs:check"],
            env=env, capture_output=True, text=True, timeout=15, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [f"static: {name}" for name in guard_names])


if __name__ == "__main__":
    unittest.main()
