#!/usr/bin/env python3
"""Offline coverage of pinned archive evidence and R&D CLI policy."""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "utils"))
import _env  # noqa: E402
import rnd_pipeline_guard as guard  # noqa: E402


CHECKOUT = "projects/product/engineering/book-dev/github/example/private/evidence-history"
REPO = "example/evidence-history"
COMMIT = "1" * 40
ROOT_TREE = "2" * 40
SUBTREE = "3" * 40
FIRST_BLOB = "4" * 40
SECOND_BLOB = "5" * 40


class ArchiveEvidenceTests(unittest.TestCase):
    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.github_root = Path(scratch.name) / "github"
        self.checkout = self.github_root / "example/private/evidence-history"
        env = patch.dict(os.environ, {"SOLO_BOOK_DEV_GITHUB_ROOT": str(self.github_root)})
        env.start()
        self.addCleanup(env.stop)
        self.entry = {
            "repository": REPO, "checkout_root": CHECKOUT, "commit": COMMIT,
            "files": [
                {"path": "tests/run file.py", "blob": FIRST_BLOB},
                {"path": "tests/proof.py", "blob": SECOND_BLOB},
            ],
        }
        self.calls: list[str] = []
        self.routes = {
            f"repos/{REPO}": {"full_name": REPO, "archived": True},
            f"repos/{REPO}/git/commits/{COMMIT}": {"sha": COMMIT, "tree": {"sha": ROOT_TREE}},
            f"repos/{REPO}/git/trees/{ROOT_TREE}": {
                "sha": ROOT_TREE, "truncated": False,
                "tree": [{"path": "tests", "mode": "040000", "type": "tree", "sha": SUBTREE}],
            },
            f"repos/{REPO}/git/trees/{SUBTREE}": {
                "sha": SUBTREE, "truncated": False,
                "tree": [
                    {"path": "run file.py", "mode": "100755", "type": "blob", "sha": FIRST_BLOB},
                    {"path": "proof.py", "mode": "100644", "type": "blob", "sha": SECOND_BLOB},
                ],
            },
        }

    def github(self, arguments: list[str], **options: object) -> subprocess.CompletedProcess[str]:
        self.assertEqual(arguments[:6], ["gh", "api", "--hostname", "github.com", "--method", "GET"])
        route = arguments[6]
        self.calls.append(route)
        payload = self.routes[route]
        return subprocess.CompletedProcess(arguments, 0, stdout=json.dumps(payload), stderr="")

    def verify(self, *, verify_archives: bool = True, require_checkouts: bool = True):
        errors: list[str] = []
        warnings: list[str] = []
        verified: list[str] = []
        with patch.object(guard.subprocess, "run", side_effect=self.github):
            references = guard._external_evidence(
                {"external_evidence": [self.entry]}, errors, warnings,
                require_checkouts=require_checkouts, verify_archives=verify_archives,
                verified_archive_files=verified,
            )
        return references, errors, warnings, verified

    def test_checks_both_regular_blobs_with_one_shared_subtree_read(self) -> None:
        references, errors, warnings, verified = self.verify()
        expected = [f"{CHECKOUT}/{item['path']}" for item in self.entry["files"]]
        self.assertEqual(references, set(expected))
        self.assertEqual(verified, expected)
        self.assertEqual(errors + warnings, [])
        self.assertEqual(self.calls, list(self.routes))

    def test_offline_metadata_only_preserves_logical_paths_without_a_book_dev_root(self) -> None:
        with patch.object(_env, "book_dev_github_root", return_value=None), patch.object(
            guard, "book_dev_github_root", return_value=None,
        ):
            references, errors, warnings, verified = self.verify(
                verify_archives=False, require_checkouts=False,
            )
        self.assertEqual(len(references), 2)
        self.assertEqual(errors + verified + self.calls, [])
        self.assertEqual(len(warnings), 2)
        self.assertTrue(all("pinned metadata only" in warning for warning in warnings))

    def test_repo_rename_or_active_repository_is_not_accepted_as_an_archive(self) -> None:
        for identity in (
            {"full_name": "different/evidence-history", "archived": True},
            {"full_name": REPO, "archived": False},
        ):
            with self.subTest(identity=identity):
                self.routes[f"repos/{REPO}"] = identity
                self.calls.clear()
                _, errors, warnings, verified = self.verify()
                self.assertTrue(errors)
                self.assertEqual(warnings + verified, [])
                self.assertEqual(self.calls, [f"repos/{REPO}"])

    def test_rejects_missing_file_wrong_blob_and_symlink(self) -> None:
        subtree = self.routes[f"repos/{REPO}/git/trees/{SUBTREE}"]
        original = subtree["tree"][0]
        for alternative in (
            {"path": "changed.py", "mode": "100644", "type": "blob", "sha": FIRST_BLOB},
            {**original, "sha": SECOND_BLOB},
            {**original, "mode": "120000"},
        ):
            with self.subTest(alternative=alternative):
                subtree["tree"][0] = alternative
                _, errors, warnings, verified = self.verify()
                self.assertEqual(len(errors), 1)
                self.assertIn("tests/run file.py", errors[0])
                self.assertEqual(warnings, [])
                self.assertEqual(verified, [f"{CHECKOUT}/tests/proof.py"])

    def test_rejects_incomplete_tree_or_different_commit(self) -> None:
        subtree = self.routes[f"repos/{REPO}/git/trees/{SUBTREE}"]
        for commit_sha, truncated in ((COMMIT, True), (FIRST_BLOB, False)):
            with self.subTest(commit_sha=commit_sha, truncated=truncated):
                self.routes[f"repos/{REPO}/git/commits/{COMMIT}"]["sha"] = commit_sha
                subtree["truncated"] = truncated
                _, errors, warnings, verified = self.verify()
                self.assertTrue(errors)
                self.assertEqual(warnings + verified, [])

    def test_checkout_binding_and_path_traversal_are_rejected_before_api_calls(self) -> None:
        original = self.entry["files"][0]["path"]
        for checkout, path in (
            (CHECKOUT.replace("/example/", "/wrong/"), original),
            (CHECKOUT, "../unrelated.py"),
            (CHECKOUT, "/unrelated.py"),
        ):
            with self.subTest(checkout=checkout, path=path):
                self.entry["checkout_root"] = checkout
                self.entry["files"][0]["path"] = path
                _, errors, warnings, verified = self.verify()
                self.assertTrue(errors)
                self.assertEqual(warnings + verified + self.calls, [])

    def test_present_git_checkout_uses_local_pinned_provenance(self) -> None:
        (self.checkout / ".git").mkdir(parents=True)
        (self.checkout / "tests").mkdir()
        for item in self.entry["files"]:
            (self.checkout / item["path"]).touch()
        expected = [
            subprocess.CompletedProcess([], 0, stdout=f"100644 blob {item['blob']}\t{item['path']}\0")
            for item in self.entry["files"]
        ]
        errors: list[str] = []
        warnings: list[str] = []
        verified: list[str] = []
        with patch.object(guard.subprocess, "run", side_effect=expected) as run:
            guard._external_evidence(
                {"external_evidence": [self.entry]}, errors, warnings, require_checkouts=True,
                verify_archives=True, verified_archive_files=verified,
            )
        self.assertEqual(errors + warnings + verified, [])
        self.assertEqual([call.args[0][0] for call in run.call_args_list], ["git", "git"])

    def test_unavailable_github_is_a_failure_without_exposing_the_response(self) -> None:
        errors: list[str] = []
        warnings: list[str] = []
        result = subprocess.CompletedProcess([], 1, stdout="", stderr="fixture response details")
        with patch.object(guard.subprocess, "run", return_value=result):
            guard._external_evidence(
                {"external_evidence": [self.entry]}, errors, warnings,
                verify_archives=True, require_checkouts=False,
            )
        self.assertEqual(warnings, [])
        self.assertEqual(len(errors), 1)
        self.assertIn("GitHub metadata unavailable", errors[0])
        self.assertNotIn(result.stderr, errors[0])

    def test_cli_defaults_to_archive_verification_only_outside_portable_ci(self) -> None:
        for ci, extra_arguments, verify_archives in (
            ("0", [], True),
            ("0", ["--require-checkouts"], False),
            ("1", [], False),
            ("1", ["--verify-archives"], True),
        ):
            with self.subTest(ci=ci, args=extra_arguments), patch.dict(os.environ, {"SOLO_EMPIRE_CI": ci}):
                with patch.object(sys, "argv", ["rnd_pipeline_guard.py", "--json", *extra_arguments]):
                    with patch.object(guard, "skip_without_architecture"), patch.object(
                        guard, "report", return_value={"status": "pass"},
                    ) as report, contextlib.redirect_stdout(io.StringIO()):
                        self.assertEqual(guard.main(), 0)
                self.assertEqual(report.call_args.kwargs.get("verify_archives"), verify_archives)


if __name__ == "__main__":
    unittest.main()
