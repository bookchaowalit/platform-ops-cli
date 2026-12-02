#!/usr/bin/env python3
"""_env.architecture_root(): env -> store snapshot -> checkout (architecture-docs SPEC-001 phase 3)."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "utils"))
import _env  # noqa: E402


class ArchitectureSnapshotRootTest(unittest.TestCase):
    def setUp(self) -> None:
        self.base = Path(tempfile.mkdtemp())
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


class KnowledgeDocumentsRootTest(unittest.TestCase):
    def test_readers_pin_snapshot_version_without_selecting_it_for_local_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            checkout = root / "archived-checkout"
            version = root / "snapshot-version"
            version.mkdir()
            (version / ".snapshot.json").write_text("{}", encoding="utf-8")
            link = root / "snapshot"
            link.symlink_to(version, target_is_directory=True)

            with patch.dict(os.environ, {"SOLO_KNOWLEDGE_SNAPSHOT": str(link)}), \
                    patch.object(_env, "KNOWLEDGE_ROOT", checkout), \
                    patch.object(_env, "KNOWLEDGE_DOCS_ROOT", version):
                os.environ.pop("SOLO_KNOWLEDGE_ROOT", None)
                self.assertEqual(_env.knowledge_docs_root(), version)
                path = "projects/workspaces.yaml"
                self.assertEqual(_env.repo_file(path, knowledge_root=version), version / path)
                self.assertEqual(_env.repo_rel(version / path), path)
                self.assertEqual(_env.repo_file("diary/entries"), checkout / "diary/entries")

                os.environ["SOLO_KNOWLEDGE_ROOT"] = str(checkout)
                self.assertEqual(_env.knowledge_docs_root(), checkout)

    def test_readers_fall_back_to_checkout_without_a_snapshot_stamp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            checkout = root / "checkout"
            with patch.dict(os.environ, {"SOLO_KNOWLEDGE_SNAPSHOT": str(root)}), \
                    patch.object(_env, "KNOWLEDGE_ROOT", checkout):
                os.environ.pop("SOLO_KNOWLEDGE_ROOT", None)
                self.assertEqual(_env.knowledge_docs_root(), checkout)


class BookDevRootTest(unittest.TestCase):
    def test_linked_worktree_uses_the_main_clones_siblings(self) -> None:
        github = Path("/local/repositories/github")
        with patch.dict(os.environ), patch.object(_env, "PROJECT_ROOT", Path("/local/worktrees/ops-review")), \
                patch.object(_env, "SIBLINGS_PARENT", github / "owner/public"):
            os.environ.pop("SOLO_BOOK_DEV_GITHUB_ROOT", None)
            self.assertEqual(_env.book_dev_github_root(), github)


if __name__ == "__main__":
    unittest.main()
