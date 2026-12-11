#!/usr/bin/env python3
"""docs:check runs every child guard with the static, offline settings."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[3]
GUARDS = (
    "rnd:check", "evidence:check", "step:check", "role-tasks:check",
    "portfolio:contexts:check", "evaluation:check", "engagements:review:strict", "contracts:check",
)


class DocsCheckStaticModeTest(unittest.TestCase):
    def test_docs_gate_passes_static_settings_to_every_child_guard(self) -> None:
        if shutil.which("task") is None:
            self.skipTest("Go Task is required for the Taskfile integration check")
        docs_task = yaml.safe_load((ROOT / "Taskfile.yml").read_text(encoding="utf-8"))["tasks"]["docs:check"]
        tasks = {"docs:check": docs_task}
        for name in GUARDS:
            tasks[name] = {"cmds": [
                'test "$SOLO_EMPIRE_CI" = 1',
                'test "$EMPIRE_CLIENT_CONFIG" = /nonexistent/empire-platform/client.env',
                f"echo static: {name} {{{{.CLI_ARGS}}}}",
            ]}
        with TemporaryDirectory() as scratch:
            path = Path(scratch) / "Taskfile.yml"
            path.write_text(yaml.safe_dump({"version": "3", "tasks": tasks}), encoding="utf-8")
            # Values inherited from the caller must not leak into the child guards.
            env = {**os.environ, "SOLO_EMPIRE_CI": "0", "EMPIRE_CLIENT_CONFIG": "/nonexistent/inherited.env"}
            result = subprocess.run(
                ["task", "--dir", scratch, "docs:check"],
                env=env, capture_output=True, text=True, timeout=30, check=False,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        expected = [f"static: {name}" for name in GUARDS]
        expected[GUARDS.index("portfolio:contexts:check")] += " --static"
        self.assertEqual([line.strip() for line in result.stdout.splitlines()], expected)


if __name__ == "__main__":
    unittest.main()
