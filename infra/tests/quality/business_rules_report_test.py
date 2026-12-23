#!/usr/bin/env python3
"""Regression tests for the business rules index (made-up systems in temporary git repositories)."""

from __future__ import annotations

import datetime as dt
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "scripts" / "docpack"))

import business_rules_report as report  # noqa: E402

DOC = """---
title: Shop rules
doc_type: business-rules-data
version: 0.1
date: 2026-01-02
status: draft
---
# Rules

| ID | เมื่อ | ผล |
|---|---|---|
| BR-01 | same key <b> | replay |
| BR-02 | a \\| b | reject |
| BR-03 | by hand | review |

```
| BR-09 | in a fence | no |
```

## โค้ดและการทดสอบของกฎ

| ID | โค้ด | การทดสอบ |
|---|---|---|
| BR-01 | `src/a.py::intake` | `tests/a.test.ts::replays, once` |
| BR-02 | `src/a.py::gone` | — |
| BR-03 | — ขั้นตอนของคน | — |
"""
TODAY = dt.date(2026, 1, 3)


class BusinessRulesReportTest(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()

    def repo(self, name: str, doc: str = DOC, prefix: str = "SHOP") -> Path:
        repo = self.root / "acme" / name
        files = {"DOCPACK/11-business-rules-data.md": doc, "DOCPACK/docpack.yaml": f'prefix: {prefix}\nbrand: "{name}"\n',
                 "src/a.py": "x = 1\ndef intake():\n    pass\n", "tests/a.test.ts": "it('replays, once', () => {})\n"}
        for path, text in files.items():
            (repo / path).parent.mkdir(parents=True, exist_ok=True)
            (repo / path).write_text(text, encoding="utf-8")
        self.git(repo, "init", "-q")
        self.commit(repo)
        self.git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        return repo

    @staticmethod
    def git(repo: Path, *args: str) -> None:
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                        "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
                       check=True, capture_output=True, env=report.clean_git_env())

    def commit(self, repo: Path) -> None:
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-qm", "x")

    def collect(self, refs: dict[str, str] | None = None, expected: list[str] | None = None) -> dict:
        return report.collect(self.root, refs or {}, expected or [], TODAY)

    def test_rules_get_unique_ids_and_checked_references(self) -> None:
        self.repo("shop")
        rules = self.collect()["systems"][0]["rules"]
        self.assertEqual([(r["id"], r["state"]) for r in rules],
                         [("SHOP-BR-01", "ok"), ("SHOP-BR-02", "broken"), ("SHOP-BR-03", "no_code")])
        self.assertEqual(rules[0]["code"][0]["line"], 2)
        self.assertEqual(rules[1]["condition"], "a | b")
        self.assertEqual(rules[2]["code_note"], "ขั้นตอนของคน")

    def test_reads_the_default_branch_not_the_working_tree(self) -> None:
        repo = self.repo("shop")
        path = repo / "DOCPACK/11-business-rules-data.md"
        path.write_text(DOC.replace("replay |", "changed |"), encoding="utf-8")
        self.commit(repo)
        self.assertEqual(self.collect()["systems"][0]["rules"][0]["outcome"][0]["text"], "replay")
        self.assertEqual(self.collect({"acme/shop": "HEAD"})["systems"][0]["rules"][0]["outcome"][0]["text"], "changed")

    def test_unknown_ref_or_repository_is_an_error(self) -> None:
        self.repo("shop")
        for refs in ({"acme/shop": "nope"}, {"acme/other": "HEAD"}):
            with self.assertRaises(ValueError):
                self.collect(refs)

    def test_a_shared_prefix_is_a_problem_in_both_systems(self) -> None:
        self.repo("one")
        self.repo("two")
        self.assertTrue(all("prefix SHOP" in " ".join(s["problems"]) for s in self.collect()["systems"]))

    def test_duplicate_and_orphan_rows_are_reported(self) -> None:
        self.repo("shop", DOC.replace("| BR-02 | a", "| BR-01 | a"))
        problems = " ".join(self.collect()["systems"][0]["problems"])
        self.assertIn("BR-01: รหัสกฎซ้ำ", problems)
        self.assertIn("BR-02: มีแถวโค้ดและการทดสอบ แต่ไม่มีกฎนี้", problems)

    def test_a_missing_test_is_not_ok(self) -> None:
        self.repo("shop", DOC.replace("`tests/a.test.ts::replays, once`", "—"))
        self.assertEqual(self.collect()["systems"][0]["rules"][0]["state"], "no_test")

    def test_expected_packs_without_a_document_are_listed(self) -> None:
        self.repo("shop")
        self.assertEqual(self.collect(expected=["acme/shop/DOCPACK", "acme/bank/DOCPACK"])["missing"], ["acme/bank/DOCPACK"])

    def test_html_escapes_text_from_documents(self) -> None:
        self.repo("shop")
        page = report.render_html(self.collect())
        self.assertIn("same key &lt;b&gt;", page)
        self.assertNotIn("same key <b>", page)

    def test_check_fails_on_a_broken_reference_and_files_are_owner_only(self) -> None:
        self.repo("shop")
        out = self.root / "out"
        self.assertEqual(report.main(["--root", str(self.root), "--out", str(out), "--check"]), 1)
        self.assertEqual((out / "index.html").stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
