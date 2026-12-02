#!/usr/bin/env python3
"""Exercise a rotating knowledge snapshot with only synthetic documents."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
UTILS = ROOT / "infra" / "scripts" / "utils"
LEARNING_SYNC = ROOT / "infra" / "scripts" / "learning" / "learning_sync.py"
WORKSPACE = "projects/fixture/learning/book-fixture"
SOURCE = "learning/fixture/source.md"
CANDIDATE = "learning/qa-inbox/candidates/fixture-question.md"


class KnowledgeSnapshotPathsTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.scratch = Path(temporary.name).resolve()
        self.first = self.scratch / "versions" / "first"
        self.second = self.scratch / "versions" / "second"
        for generation in (self.first, self.second):
            (generation / WORKSPACE).mkdir(parents=True)
            (generation / "projects" / "workspaces.yaml").write_text(
                "version: 1\nworkspaces:\n"
                "  - slug: book-fixture\n    name: Fixture\n    bu: fixture\n"
                "    group: learning\n    path: projects/fixture/learning/book-fixture\n    status: active\n"
                "  - slug: book-dev\n    name: Book Dev\n    bu: product\n"
                "    group: engineering\n    path: projects/product/engineering/book-dev\n    status: active\n",
                encoding="utf-8",
            )
            (generation / SOURCE).parent.mkdir(parents=True)
            (generation / SOURCE).write_text(f"Evidence from {generation.name}\n", encoding="utf-8")
            (generation / SOURCE).with_name("README.md").write_text("# Fixture track\n", encoding="utf-8")
        self.snapshot = self.scratch / "knowledge-base"
        self.snapshot.symlink_to(self.first, target_is_directory=True)
        self.book_dev = self.scratch / "book-dev"
        (self.book_dev / "github").mkdir(parents=True)
        self.env = {
            **os.environ,
            "SOLO_KNOWLEDGE_ROOT": str(self.snapshot),
            "SOLO_BOOK_DEV_GITHUB_ROOT": str(self.book_dev / "github"),
            "SOLO_ARCHITECTURE_SNAPSHOT": str(self.scratch / "no-architecture-snapshot"),
            "PYTHONPATH": str(UTILS),
        }

    def run_python(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, *args], cwd=ROOT, env=self.env, capture_output=True,
            text=True, check=False, timeout=15,
        )

    def capture(self, source: str = SOURCE) -> subprocess.CompletedProcess[str]:
        return self.run_python(
            str(LEARNING_SYNC), "--capture", "--track", "fixture", "--source", source,
            "--question", "What evidence is required?", "--answer", "A reviewed fixture.",
            "--slug", "fixture-question",
        )

    def test_process_keeps_one_generation_and_the_next_process_sees_the_swap(self) -> None:
        rotate = """
from pathlib import Path
import sys
from _env import KNOWLEDGE_ROOT, repo_file, repo_rel
from workspace_paths import workspace_path
alias, next_generation, source = sys.argv[1:]
alias = Path(alias)
print(KNOWLEDGE_ROOT)
print(workspace_path("book-fixture"))
assert repo_rel(alias / source) == source
replacement = alias.with_name("next-link")
replacement.symlink_to(next_generation, target_is_directory=True)
replacement.replace(alias)
try:
    repo_rel(alias / source)
except ValueError:
    pass
else:
    raise AssertionError("a retargeted alias was accepted in the previous generation")
print(repo_rel(repo_file(source)))
print(repo_file(source).read_text().strip())
"""
        current = self.run_python("-c", rotate, str(self.snapshot), str(self.second), SOURCE)
        self.assertEqual(current.returncode, 0, current.stderr)
        self.assertEqual(
            current.stdout.splitlines(),
            [str(self.first), str(self.first / WORKSPACE), SOURCE, "Evidence from first"],
        )
        next_run = self.run_python(
            "-c", "import sys; from _env import repo_file; print(repo_file(sys.argv[1]).read_text().strip())",
            SOURCE,
        )
        self.assertEqual(next_run.returncode, 0, next_run.stderr)
        self.assertEqual(next_run.stdout.strip(), "Evidence from second")

    def test_learning_capture_check_and_promote_share_logical_paths(self) -> None:
        captured = self.capture()
        self.assertEqual(captured.returncode, 0, captured.stderr)
        self.assertTrue((self.first / CANDIDATE).is_file())
        checked = self.run_python(str(LEARNING_SYNC), "--check", "--json")
        self.assertEqual(checked.returncode, 0, checked.stderr)
        report = json.loads(checked.stdout)
        self.assertEqual(report["candidates"], [CANDIDATE])
        self.assertIn(SOURCE, report["new_or_changed_notes"])
        promoted = self.run_python(str(LEARNING_SYNC), "--promote", CANDIDATE)
        self.assertEqual(promoted.returncode, 0, promoted.stderr)
        self.assertIn("learning/fixture/qa/fixture-question.md", promoted.stdout)
        self.assertTrue((self.first / "learning/fixture/qa/fixture-question.md").is_file())

    def test_learning_report_and_capture_keep_sources_inside_learning(self) -> None:
        outside = self.scratch / "outside.md"
        outside.write_text("Outside workspace fixture\n", encoding="utf-8")
        (self.first / "learning/fixture/outside.md").symlink_to(outside)
        checked = self.run_python(str(LEARNING_SYNC), "--check", "--json")
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertEqual(json.loads(checked.stdout)["learning_notes"], 1)
        captured = self.capture("learning/fixture/outside.md")
        self.assertEqual(captured.returncode, 1, captured.stderr)
        self.assertIn("under learning/", captured.stderr)
        self.assertFalse((self.first / CANDIDATE).exists())

    def test_workspace_children_stay_within_the_workspace_but_book_dev_has_its_own_root(self) -> None:
        outside = self.scratch / "outside"
        outside.mkdir()
        (self.first / WORKSPACE / "tools").symlink_to(outside, target_is_directory=True)
        code = """
from workspace_paths import workspace_data_path, workspace_path, workspace_tools_path
print(workspace_path("book-dev"))
for resolve in (
    lambda: workspace_tools_path("book-fixture"),
    lambda: workspace_data_path("book-fixture", "..", "other.txt"),
):
    try:
        resolve()
    except ValueError as error:
        assert "workspace boundary" in str(error)
    else:
        raise AssertionError("resolved outside the workspace boundary")
"""
        result = self.run_python("-c", code)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), str(self.book_dev))

    def test_learning_capture_cannot_write_through_an_outside_candidate_directory(self) -> None:
        outside = self.scratch / "outside"
        outside.mkdir()
        inbox = self.first / "learning/qa-inbox"
        inbox.mkdir()
        (inbox / "candidates").symlink_to(outside, target_is_directory=True)
        result = self.capture()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("candidate must stay under learning/", result.stderr)
        self.assertEqual(list(outside.iterdir()), [])

    def test_learning_check_does_not_read_an_outside_candidate(self) -> None:
        outside = self.scratch / "outside.md"
        outside.write_text("Outside candidate fixture\n", encoding="utf-8")
        candidate = self.first / CANDIDATE
        candidate.parent.mkdir(parents=True)
        candidate.symlink_to(outside)
        result = self.run_python(str(LEARNING_SYNC), "--check")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("candidate must stay under learning/", result.stderr)
        self.assertNotIn(str(outside), result.stderr)

    def test_learning_promotion_cannot_write_outside_the_selected_track(self) -> None:
        outside = self.scratch / "outside"
        outside.mkdir()
        (self.first / "learning/fixture/qa").symlink_to(outside, target_is_directory=True)
        captured = self.capture()
        self.assertEqual(captured.returncode, 0, captured.stderr)
        result = self.run_python(str(LEARNING_SYNC), "--promote", CANDIDATE)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("must stay under the selected learning track", result.stderr)
        self.assertEqual(list(outside.iterdir()), [])

    def test_learning_state_must_stay_under_learning(self) -> None:
        outside = self.scratch / "outside.json"
        outside.write_text('{"source_hashes": {}}\n', encoding="utf-8")
        inbox = self.first / "learning/qa-inbox"
        inbox.mkdir()
        (inbox / "SYNC-STATE.json").symlink_to(outside)
        result = self.run_python(str(LEARNING_SYNC), "--check", "--write-state")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("sync state must stay under learning/", result.stderr)
        self.assertEqual(outside.read_text(encoding="utf-8"), '{"source_hashes": {}}\n')

    def test_registered_workspace_symlink_cannot_leave_projects(self) -> None:
        outside = self.scratch / "outside"
        outside.mkdir()
        leaf = self.first / WORKSPACE
        leaf.rmdir()
        leaf.symlink_to(outside, target_is_directory=True)
        result = self.run_python("-c", "from workspace_paths import workspace_path; workspace_path('book-fixture')")
        self.assertEqual(result.returncode, 1)
        self.assertIn("workspace boundary", result.stderr)


if __name__ == "__main__":
    unittest.main()
