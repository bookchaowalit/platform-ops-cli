#!/usr/bin/env python3
"""Exercise portfolio source selection and report modes without live task access."""
from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
import os
from http.client import IncompleteRead
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from urllib.error import URLError

import yaml

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "infra/scripts/workflows"))
import portfolio_domain_loop as portfolio  # noqa: E402
import _env  # noqa: E402


class PortfolioSnapshotTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.checkout = base / "checkout"
        self.version = base / "versions" / "one"
        self.snapshot = base / "knowledge-base"
        self.output = base / "output"
        self.config = base / "workflow.yaml"
        self.resources = base / "resources.json"
        self.config.write_text(yaml.safe_dump({
            "version": 2,
            "capability_packs": {
                "knowledge": {"name": "Read docs", "workflow_id": "review",
                              "objective": "Review evidence", "evidence": ["README.md"]},
            },
            "group_defaults": {"rnd": ["knowledge"]},
            "domain_overrides": {},
        }), encoding="utf-8")
        self.resources.write_text(json.dumps({
            "version": 1,
            "awesome_sources": [{
                "id": "fixture", "name": "Fixture directory", "url": "https://example.org",
                "focus": "documentation", "categories": ["docs"], "source_type": "list",
            }],
            "resources": [{
                "id": "fixture-tool", "name": "Fixture tool", "provider": "Fixture",
                "category": "docs", "use_cases": ["review"],
                "access_model": "self-hosted-oss", "requires_account": False,
                "official_url": "https://example.org/tool", "access_url": "https://example.org/tool/use",
                "free_notes": "Fixture", "limits": "Fixture", "source_ids": ["fixture"], "tags": ["docs"],
            }],
        }), encoding="utf-8")
        self.populate(self.version, "first", "second", "planned")
        self.pulled_at = time.time()
        self.set_stamp(self.pulled_at)
        self.snapshot.symlink_to(self.version, target_is_directory=True)
        self.task_store = Mock()
        self.task_store.list.return_value = [{
            "id": 41, "title": "Review the fixture docs", "description": "Check the source.",
            "project": "first", "status": "todo", "priority": 2, "due_date": None,
            "updated_at": "2026-12-03T00:00:00Z", "parent_task_id": None,
        }]
        self.open_store = Mock(return_value=self.task_store)

    @staticmethod
    def populate(root: Path, *slugs: str) -> None:
        entries = []
        for slug in slugs:
            reference = f"projects/product/rnd/{slug}"
            entries.append({
                "slug": slug, "name": slug.title(), "bu": "product", "group": "rnd",
                "path": reference, "status": "planned" if slug == "planned" else "active",
            })
            folder = root / reference
            folder.mkdir(parents=True)
            (folder / "README.md").write_text("# Fixture workspace\n", encoding="utf-8")
        (root / "projects/workspaces.yaml").write_text(
            yaml.safe_dump({"version": 1, "workspaces": entries}), encoding="utf-8",
        )

    def set_stamp(self, timestamp: float, *, space: str = "knowledge-base") -> None:
        (self.version / ".snapshot.json").write_text(
            json.dumps({"space": space, "pulled_at": timestamp}), encoding="utf-8",
        )

    def call(self, *arguments: str, explicit_root: str = ""):
        argv = [
            "portfolio_domain_loop.py", "--config", str(self.config),
            "--free-resource-registry", str(self.resources), "--json", *arguments,
        ]
        local_root = Path(explicit_root) if explicit_root else self.checkout
        environment = {"SOLO_KNOWLEDGE_ROOT": explicit_root, "SOLO_KNOWLEDGE_SNAPSHOT": str(self.snapshot)}
        with patch.dict(os.environ, environment), patch.object(_env, "KNOWLEDGE_ROOT", local_root):
            # The same selection _env makes at import time for KNOWLEDGE_DOCS_ROOT.
            docs_root = _env.knowledge_docs_root()
        with patch.dict(os.environ, environment), patch.object(sys, "argv", argv), patch.object(
            portfolio, "KNOWLEDGE_ROOT", local_root,
        ), patch.object(portfolio, "KNOWLEDGE_DOCS_ROOT", docs_root), patch.object(
            portfolio, "open_task_store", self.open_store,
        ), redirect_stdout(io.StringIO()) as output:
            code = portfolio.main()
        return code, json.loads(output.getvalue())

    def test_list_uses_pinned_snapshot_and_filters_out_planned_workspaces(self) -> None:
        code, payload = self.call("--list")
        self.assertEqual(code, 0, payload)
        self.assertEqual([entry["slug"] for entry in payload["domains"]], ["first", "second"])
        self.assertEqual(payload["workspace_catalog"]["kind"], "snapshot")
        self.assertEqual(payload["workspace_catalog"]["pulled_at"], self.pulled_at)
        self.assertFalse(payload["workspace_catalog"]["stale"])
        self.assertNotIn(str(self.version), json.dumps(payload))
        self.open_store.assert_not_called()

    def test_all_reads_one_task_list_and_inspects_snapshot_without_git(self) -> None:
        with patch.object(portfolio, "_run_git_status") as git:
            code, payload = self.call("--all")
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["summary"]["domain_count"], 2)
        self.assertEqual(payload["summary"]["candidate_count"], 1)
        self.assertEqual([domain["workspace_state"] for domain in payload["domains"]], ["snapshot", "snapshot"])
        self.task_store.list.assert_called_once_with(include_archived=True)
        git.assert_not_called()

    def test_single_snapshot_domain_exposes_logical_context_and_a_read_only_reference(self) -> None:
        code, payload = self.call("--domain", "first")
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["workspace"]["state"], "snapshot")
        self.assertTrue(payload["workspace"]["readme"])
        self.assertEqual(payload["candidates"][0]["target"]["kind"], "workspace_reference")
        self.assertIn("projects/product/rnd/first/README.md", payload["candidates"][0]["context_files"])
        self.assertNotIn(str(self.version), json.dumps(payload))

    def test_missing_task_configuration_still_reports_workspace_evidence(self) -> None:
        self.open_store.side_effect = RuntimeError("sensitive fixture configuration detail")
        code, payload = self.call("--domain", "first")
        self.assertEqual(code, 1)
        self.assertEqual(payload["status"], "partial")
        self.assertEqual(payload["task_data_error"], "Tasks cell read unavailable")
        self.assertEqual(payload["workspace"]["state"], "snapshot")
        self.assertIn("projects/product/rnd/first/README.md", payload["workspace"]["context_files"])
        self.assertIsNone(payload["summary"]["open_task_count"])
        self.assertIsNone(payload["summary"]["runnable_task_count"])
        self.assertIsNone(payload["summary"]["blocked_task_count"])
        self.assertEqual(payload["candidates"], [])
        self.assertNotIn("sensitive fixture configuration detail", json.dumps(payload))

    def test_transport_failure_keeps_all_workspace_states_and_no_task_totals(self) -> None:
        detail = "sensitive fixture backend address"
        failures = (URLError(detail), IncompleteRead(detail.encode(), 20))
        for failure in failures:
            with self.subTest(failure=type(failure).__name__):
                self.task_store.list.reset_mock(side_effect=True)
                self.task_store.list.side_effect = failure
                code, payload = self.call("--all")
                self.assertEqual(code, 1)
                self.assertEqual(payload["status"], "partial")
                self.assertEqual(payload["task_data_error"], "Tasks cell read unavailable")
                self.assertEqual(payload["summary"]["domain_count"], 2)
                self.assertIsNone(payload["summary"]["blocked_task_count"])
                self.assertEqual([domain["workspace_state"] for domain in payload["domains"]], ["snapshot", "snapshot"])
                self.assertTrue(all(domain["blocked_task_count"] is None for domain in payload["domains"]))
                self.assertNotIn(detail, json.dumps(payload))
                self.task_store.list.assert_called_once()

    def test_task_read_failure_prevents_checkout_handoff_and_direct_ticket_write(self) -> None:
        self.populate(self.checkout, "owner")
        self.open_store.side_effect = RuntimeError("sensitive fixture credential detail")
        code, partial = self.call("--domain", "owner", explicit_root=str(self.checkout))
        self.assertEqual(code, 1)
        self.assertEqual(partial["status"], "partial")
        with self.assertRaisesRegex(ValueError, "Tasks cell read unavailable"):
            portfolio.queue_execution(partial, self.output)
        for args in (("--domain", "owner", "--queue-execution"), ("--all",)):
            with self.subTest(args=args):
                code, payload = self.call(
                    *args, "--write", "--output-dir", str(self.output), explicit_root=str(self.checkout),
                )
                self.assertEqual(code, 1, payload)
                self.assertEqual(payload["status"], "error")
                self.assertEqual(payload["error"], "Tasks cell read unavailable")
                self.assertFalse(self.output.exists())

    def test_snapshot_permissions_do_not_allow_handoff_or_execution_writes(self) -> None:
        for explicit in ("", str(self.version)):
            with self.subTest(explicit=bool(explicit)):
                code, payload = self.call(
                    "--domain", "first", "--write", "--queue-execution", "--output-dir", str(self.output),
                    explicit_root=explicit,
                )
                self.assertEqual(code, 1, payload)
                self.assertIn("owner checkout", payload["error"])
                self.assertFalse(self.output.exists())
        self.open_store.assert_not_called()

    def test_explicit_missing_root_is_reported_without_silent_fallback(self) -> None:
        code, payload = self.call("--list", explicit_root=str(self.checkout))
        self.assertEqual(code, 1, payload)
        self.assertIn("SOLO_KNOWLEDGE_ROOT", payload["error"])
        self.open_store.assert_not_called()

    def test_stale_snapshot_is_marked_and_wrong_space_is_rejected(self) -> None:
        self.set_stamp(time.time() - 25 * 3600)
        code, payload = self.call("--list")
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["workspace_catalog"]["stale"])
        self.set_stamp(self.pulled_at, space="architecture-docs")
        code, payload = self.call("--list")
        self.assertEqual(code, 1, payload)
        self.assertIn("snapshot", payload["error"])

    def test_explicit_checkout_replaces_snapshot_and_uses_its_own_git_root(self) -> None:
        self.populate(self.checkout, "checkout-domain")
        (self.checkout / ".git").mkdir()
        with patch.object(portfolio, "_run_git_status", return_value=("clean", [], None)) as git:
            code, payload = self.call("--domain", "checkout-domain", explicit_root=str(self.checkout))
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["workspace_catalog"]["kind"], "checkout")
        self.assertEqual(payload["workspace"]["state"], "clean")
        git.assert_called_once_with(self.checkout, "projects/product/rnd/checkout-domain")


if __name__ == "__main__":
    unittest.main()
