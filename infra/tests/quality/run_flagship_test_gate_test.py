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

    def run_job_target(self, env: dict[str, str], broken_python: bool = False):
        with tempfile.TemporaryDirectory() as tmp:
            target = self.job_target()
            clone = Path(tmp) / target["path"]
            (clone / "tests").mkdir(parents=True)
            if broken_python:
                (clone / ".venv" / "bin").mkdir(parents=True)
                (clone / ".venv" / "bin" / "python").write_text("not executable")
            clean = {k: v for k, v in os.environ.items() if k not in target["refuse_env"]}
            with patch.object(self.mod, "REPO_ROOT", Path(tmp)), patch.dict(os.environ, clean | env, clear=True), \
                    patch.object(self.mod, "run_command") as run:
                result = self.mod.execute_target(target, ".")
            run.assert_not_called()
            return result

    def test_job_scraper_never_runs_with_live_sending_armed(self) -> None:
        for name in ("BOOK_JOB_LIVE_SEND_ENABLED", "BOOK_JOB_SEND_UNLOCK"):
            result = self.run_job_target({name: "0"})
            self.assertEqual((result.status, result.reason), ("fail", f"must be unset: {name}"))

    def test_missing_test_environment_names_the_setup_command(self) -> None:
        for broken in (False, True):
            result = self.run_job_target({}, broken_python=broken)
            self.assertEqual(result.status, "fail")
            self.assertIn("uv sync --frozen", result.reason)

    def test_setup_command_is_named_without_any_python(self) -> None:
        with patch.object(self.mod.shutil, "which", return_value=None):
            result = self.run_job_target({})
        self.assertEqual(result.status, "fail")
        self.assertIn("uv sync --frozen", result.reason)

    def test_old_dotenv_is_refused_even_with_asserts_stripped(self) -> None:
        check = self.job_target()["setup_check"]
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "pytest.py").write_text("")
            info = Path(tmp) / "python_dotenv-0.dist-info"
            info.mkdir()
            for version, accepted in (("1.1.0", False), ("1.2.0", True)):
                (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: python-dotenv\nVersion: {version}\n")
                for optimize in ("", "1"):
                    with self.subTest(version=version, optimize=optimize), \
                            patch.dict(os.environ, {"PYTHONPATH": tmp, "PYTHONOPTIMIZE": optimize}):
                        self.assertEqual(self.mod.setup_ready(sys.executable, check), accepted)

    def test_job_scraper_env_file_is_not_loaded(self) -> None:
        self.assertEqual(self.job_target()["env"]["PYTHON_DOTENV_DISABLED"], "1")

    def test_setup_check_rejects_an_environment_that_fails_it(self) -> None:
        self.assertTrue(self.mod.setup_ready(sys.executable, "import sys"))
        self.assertFalse(self.mod.setup_ready(sys.executable, "assert False"))

    def test_caller_settings_do_not_reach_the_job_scraper_suite(self) -> None:
        names = self.job_target()["unset_env"]
        self.assertIn("PYTEST_ADDOPTS", names)
        code = f"import os, sys; sys.exit(any(n in os.environ for n in {names!r}))"
        with patch.dict(os.environ, {n: "x" for n in names}):
            result = self.mod.run_command([sys.executable, "-c", code], Path.cwd(), 30, unset_env=names)
        self.assertEqual(result.status, "pass")

    def test_list_mode_exits_zero(self) -> None:
        code = self.mod.main(["--list"])
        self.assertEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
