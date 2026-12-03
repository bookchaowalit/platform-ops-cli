#!/usr/bin/env python3
"""_env.architecture_root(): env -> store snapshot -> checkout (architecture-docs SPEC-001 phase 3)."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "utils"))
import _env  # noqa: E402


class ArchitectureSnapshotRootTest(unittest.TestCase):
    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.base = Path(scratch.name)
        version = self.base / "arch.versions" / "v1"
        version.mkdir(parents=True)
        (version / ".snapshot.json").write_text("{}", encoding="utf-8")
        self.version = version
        self.link = self.base / "arch"
        self.link.symlink_to(version, target_is_directory=True)

    def test_the_snapshot_wins_over_a_frozen_checkout(self) -> None:
        missing = self.base / "no-checkout"
        with patch.object(_env, "sibling_repo_root", return_value=missing), \
                patch.dict(os.environ, {"SOLO_ARCHITECTURE_SNAPSHOT": str(self.link)}):
            os.environ.pop("SOLO_ARCHITECTURE_ROOT", None)
            self.assertEqual(_env.architecture_root(), self.version.resolve())
        checkout = self.base / "checkout"
        checkout.mkdir()
        with patch.object(_env, "sibling_repo_root", return_value=checkout), \
                patch.dict(os.environ, {"SOLO_ARCHITECTURE_SNAPSHOT": str(self.link)}):
            os.environ.pop("SOLO_ARCHITECTURE_ROOT", None)
            self.assertEqual(_env.architecture_root(), self.version.resolve())
        with patch.object(_env, "sibling_repo_root", return_value=checkout), \
                patch.dict(os.environ, {"SOLO_ARCHITECTURE_SNAPSHOT": str(self.base / "none")}):
            os.environ.pop("SOLO_ARCHITECTURE_ROOT", None)
            self.assertEqual(_env.architecture_root(), checkout)  # no snapshot: the fallback

    def test_explicit_root_wins(self) -> None:
        with patch.dict(os.environ, {"SOLO_ARCHITECTURE_ROOT": str(self.base / "explicit"),
                                     "SOLO_ARCHITECTURE_SNAPSHOT": str(self.link)}):
            self.assertEqual(_env.architecture_root(), self.base / "explicit")

    def test_explicit_working_copy_preserves_its_alias(self) -> None:
        working_copy = self.base / "working-copy"
        working_copy.mkdir()
        alias = self.base / "working-alias"
        alias.symlink_to(working_copy, target_is_directory=True)
        self.assertEqual(_env.architecture_root({"SOLO_ARCHITECTURE_ROOT": str(alias)}), alias)

    def test_rnd_contract_and_tracker_stay_in_the_same_explicit_snapshot(self) -> None:
        second = self.version.with_name("v2")
        second.mkdir()
        (second / ".snapshot.json").write_text("{}", encoding="utf-8")
        for generation, label in ((self.version, "first"), (second, "second")):
            docs = generation / "systems" / "research-and-development"
            docs.mkdir(parents=True)
            (docs / "rnd-lifecycle.yaml").write_text(label, encoding="utf-8")
            (docs / "initiatives.csv").write_text(label, encoding="utf-8")

        script = """
import sys
from pathlib import Path
from rnd_pipeline_guard import CONTRACT_PATH, TRACKER_PATH
print(CONTRACT_PATH.read_text())
if len(sys.argv) > 1:
    alias, second = map(Path, sys.argv[1:])
    replacement = alias.with_name("next-architecture")
    replacement.symlink_to(second, target_is_directory=True)
    replacement.replace(alias)
print(TRACKER_PATH.read_text())
"""
        env = {
            **os.environ,
            "SOLO_ARCHITECTURE_ROOT": str(self.link),
            "PYTHONPATH": str(Path(_env.__file__).parent),
        }
        running = subprocess.run(
            [sys.executable, "-c", script, str(self.link), str(second)],
            env=env, text=True, capture_output=True, check=False, timeout=15,
        )
        self.assertEqual(running.returncode, 0, running.stderr)
        self.assertEqual(running.stdout.splitlines(), ["first", "first"])
        next_run = subprocess.run(
            [sys.executable, "-c", script],
            env=env, text=True, capture_output=True, check=False, timeout=15,
        )
        self.assertEqual(next_run.returncode, 0, next_run.stderr)
        self.assertEqual(next_run.stdout.splitlines(), ["second", "second"])


if __name__ == "__main__":
    unittest.main()
