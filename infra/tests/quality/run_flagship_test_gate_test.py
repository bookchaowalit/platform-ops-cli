#!/usr/bin/env python3
"""Tests for the Tier A flagship nested test gate."""

from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

INFRA_ROOT = Path(__file__).resolve().parents[2]
MODULE_PATH = INFRA_ROOT / "scripts" / "quality" / "run_flagship_test_gate.py"
TARGETS = INFRA_ROOT / "scripts" / "quality" / "flagship_test_targets.yaml"


def load_module():
    spec = importlib.util.spec_from_file_location("run_flagship_test_gate", MODULE_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class FlagshipTestGateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = load_module()

    def test_targets_file_loads_and_has_tier_a_suites(self) -> None:
        data = self.mod.load_targets(TARGETS)
        ids = {t["id"] for t in data["targets"]}
        self.assertIn("bookreading-frontend", ids)
        self.assertIn("booktrading-backend", ids)
        self.assertIn("portfolio-frontend-data-products", ids)
        self.assertIn("localcrm-backend", ids)
        job = next(t for t in data["targets"] if t["id"] == "book-job-scraping")
        self.assertEqual((job["kind"], job["required"]), ("python", True))
        runnable = [t for t in data["targets"] if t.get("kind") in {"npm", "go", "python"}]
        self.assertGreaterEqual(len(runnable), 5)

    def job_target(self) -> dict:
        return next(t for t in self.mod.load_targets(TARGETS)["targets"] if t["id"] == "book-job-scraping")

    def run_job_target(self, env: dict[str, str]):
        with tempfile.TemporaryDirectory() as tmp:
            target = self.job_target()
            (Path(tmp) / target["path"] / "tests").mkdir(parents=True)
            with patch.object(self.mod, "REPO_ROOT", Path(tmp)), patch.dict(os.environ, env), \
                    patch.object(self.mod, "run_command") as run:
                result = self.mod.execute_target(target, ".")
            run.assert_not_called()
            return result

    def test_job_scraper_never_runs_with_live_sending_armed(self) -> None:
        for name in ("BOOK_JOB_LIVE_SEND_ENABLED", "BOOK_JOB_SEND_UNLOCK"):
            result = self.run_job_target({name: "0"})
            self.assertEqual((result.status, result.reason), ("fail", f"must be unset: {name}"))

    def test_missing_test_environment_names_the_setup_command(self) -> None:
        result = self.run_job_target({})
        self.assertEqual(result.status, "fail")
        self.assertIn("uv sync --frozen", result.reason)

    def test_list_mode_exits_zero(self) -> None:
        code = self.mod.main(["--list"])
        self.assertEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
