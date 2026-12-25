#!/usr/bin/env python3
"""Regression tests for the business rules index (made-up systems in temporary git repositories)."""

from __future__ import annotations

import datetime as dt
import shutil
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

    def test_check_fails_when_a_required_document_is_missing(self) -> None:
        self.repo("shop", DOC.replace("`src/a.py::gone`", "—"))
        original = report.REGISTRY_DIR
        self.addCleanup(setattr, report, "REGISTRY_DIR", original)
        report.REGISTRY_DIR = None  # not the machine's own registry
        out = self.root / "out"
        self.assertEqual(report.main(["--root", str(self.root), "--out", str(out), "--check"]), 0)
        registry = self.root / "registry"
        (registry / "registries").mkdir(parents=True)
        (registry / "registries" / "docpack-coverage.yaml").write_text(
            "tiers: {core: [business-rules-data]}\nrepo_discovery: {tier_overrides: {acme/bank: core}}\n", encoding="utf-8")
        report.REGISTRY_DIR = registry
        self.assertEqual(report.main(["--root", str(self.root), "--out", str(out), "--check"]), 1)

    def test_registry_is_read_as_committed(self) -> None:
        registry = self.root / "registry"
        source = registry / "registries" / "docpack-coverage.yaml"
        source.parent.mkdir(parents=True)
        source.write_text("tiers: {core: [business-rules-data]}\nrepo_discovery: {tier_overrides: {acme/bank: core}}\n",
                          encoding="utf-8")
        self.git(registry, "init", "-q")
        self.commit(registry)
        source.write_text(source.read_text(encoding="utf-8").replace("acme/bank", "acme/other"), encoding="utf-8")
        (registry / "registries" / "new.yaml").write_text("x: 1\n", encoding="utf-8")
        self.assertEqual(report.expected_packs(registry), ["acme/bank/DOCPACK"])
        self.assertIsNone(report.committed_file(registry / "registries" / "new.yaml"))
        outside = self.root / "outside.yaml"
        outside.write_text("tiers: {}\n", encoding="utf-8")
        source.unlink()
        source.symlink_to(outside)  # a symlink not committed is not followed
        self.assertEqual(report.expected_packs(registry), ["acme/bank/DOCPACK"])
        shutil.rmtree(registry / "registries")  # deleted but not committed: still the committed file
        self.assertEqual(report.expected_packs(registry), ["acme/bank/DOCPACK"])

    def test_references_need_a_real_definition_or_test_call(self) -> None:
        repo = self.repo("shop")
        (repo / "src/b.py").write_text("# def hidden():\nsome = 'def nope'\nclass Box:\n    def open(self): ...\n"
                                       "class Other:\n    def shut(self): ...\nclass Wide(\n    Box,\n):\n    def lid(self): ...\n",
                                       encoding="utf-8")
        (repo / "tests/b.test.ts").write_text("// it('old', () => {})\nit('refund', () => {})\nconst x = 'replays twice'\n"
                                              "test(\n  'split call',\n  () => {})\n/*\nit('closed', () => {})\n*/\n",
                                              encoding="utf-8")
        self.commit(repo)
        commit = report.default_commit(repo, "HEAD")
        assert commit is not None

        def ok(path: str, symbol: str, test: bool) -> bool:
            return report.reference(repo, commit, path, symbol, test=test, cache={})["ok"]

        self.assertFalse(ok("tests/a.test.ts", "", True))
        self.assertFalse(ok("src/b.py", "hidden", False))
        self.assertTrue(ok("src/b.py", "Box::open", True))
        self.assertFalse(ok("src/b.py", "Box::shut", True))
        self.assertTrue(ok("src/b.py", "Wide::lid", True))
        self.assertFalse(ok("tests/b.test.ts", "closed", True))
        self.assertEqual(report.reference(repo, commit, "tests/b.test.ts", "split call", test=True, cache={})["line"], 4)
        self.assertTrue(ok("tests/b.test.ts", "refund", True))
        self.assertFalse(ok("tests/b.test.ts", "old", True))
        self.assertFalse(ok("tests/b.test.ts", "replays twice", True))

    def test_a_title_after_each_is_a_test(self) -> None:
        repo = self.repo("shop")
        (repo / "tests/e.test.ts").write_text(
            "it.each(pages)('app/%s is guarded', () => {})\nit.each([\n  [1, f(2)],\n])('adds %i', () => {})\n"
            "describe.skip.each`\na | b\n`('table $a', () => {})\nit.each(rows)('other', () => {})\nrun('not a test')\n"
            "// it.each(x)('old', () => {})\nconst s = \"it.each(x)('quoted', f)\"\nit.each(z)('last', () => { g()('inner') })\n"
            "it.each([['test.example.com )']])('accepts %s', () => {})\n"
            "it.each<[string, Array<number>]>(rows)('typed %s', () => {})\nconst p = it.each;\n('no call').trim()\n", encoding="utf-8")
        self.commit(repo)
        commit = report.default_commit(repo, "HEAD")
        assert commit is not None

        def line(symbol: str) -> int | None:
            return report.reference(repo, commit, "tests/e.test.ts", symbol, test=True, cache={})["line"]

        self.assertEqual([line(s) for s in ("app/%s is guarded", "adds %i", "table $a", "other", "last", "accepts %s", "typed %s")], [1, 2, 5, 8, 12, 13, 14])
        self.assertEqual([line(s) for s in ("is guarded", "not a test", "old", "quoted", "inner", "no call")], [None] * 6)

    def test_trailing_comments_do_not_count_and_strings_are_not_comments(self) -> None:
        repo = self.repo("shop")
        (repo / "tests/c.test.ts").write_text(
            "const x = 1; // it('gone', () => {})\nconst y = 2 // function lost() {}\n"
            "const u = 'https://a.b'; it('after url', () => {})\nconst r = /[\"'`]\\/\\//; it('after regex', () => {})\n"
            "const g = 'src/**'; it('GET //x', () => {}) /* it('boxed', f) */\nconst h = `/*`; function kept() {}\n", encoding="utf-8")
        (repo / "run.sh").write_text("true # function gone\nx=\"# y\"; echo \\# z; function kept() { :; }\n", encoding="utf-8")
        (repo / "a.sql").write_text("select 1; -- function gone\n", encoding="utf-8")
        self.commit(repo)
        commit = report.default_commit(repo, "HEAD")
        assert commit is not None

        def line(path: str, symbol: str) -> int | None:
            return report.reference(repo, commit, path, symbol, test=True, cache={})["line"]

        for path, symbol in (("tests/c.test.ts", "gone"), ("tests/c.test.ts", "lost"), ("tests/c.test.ts", "boxed"),
                             ("run.sh", "gone"), ("a.sql", "gone")):
            self.assertIsNone(line(path, symbol), (path, symbol))
        self.assertEqual([line("tests/c.test.ts", s) for s in ("after url", "after regex", "GET //x", "kept")], [3, 4, 5, 6])
        self.assertEqual(line("run.sh", "kept"), 2)

    def test_code_written_inside_a_string_is_not_code(self) -> None:
        repo = self.repo("shop")
        (repo / "src/d.ts").write_text("const example = \"function refund() {}\"\nconst more = `\nclass Ghost {}\n`\n"
                                       "export function real() {}\n", encoding="utf-8")
        (repo / "tests/d.test.ts").write_text("const s = \"it('quoted', f)\"\nconst t = `\nit('in a template', f)\n`\n"
                                              "it('real one', () => {})\nit(`real two`, () => {})\n", encoding="utf-8")
        self.commit(repo)
        commit = report.default_commit(repo, "HEAD")
        assert commit is not None

        def line(path: str, symbol: str) -> int | None:
            return report.reference(repo, commit, path, symbol, test=True, cache={})["line"]

        self.assertEqual([line("src/d.ts", s) for s in ("refund", "Ghost", "real")], [None, None, 5])
        self.assertEqual([line("tests/d.test.ts", s) for s in ("quoted", "in a template", "real one", "real two")], [None, None, 5, 6])

    def test_an_example_in_another_document_is_not_a_rules_document(self) -> None:
        repo = self.repo("shop")
        (repo / "DOCPACK/guide.md").write_text(f"---\ntitle: Guide\n---\n# How to\n\n```\n{DOC}```\n", encoding="utf-8")
        self.commit(repo)
        self.git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.assertEqual([s["doc"] for s in self.collect()["systems"]], ["DOCPACK/11-business-rules-data.md"])

    def test_a_clone_whose_default_branch_is_unknown_is_reported(self) -> None:
        repo = self.repo("shop", DOC.replace("`src/a.py::gone`", "—"))
        self.git(repo, "update-ref", "-d", "refs/remotes/origin/main")
        empty = self.root / "acme" / "empty"
        empty.mkdir()
        self.git(empty, "init", "-q")
        found = self.collect()
        self.assertEqual(found["unreadable"], ["acme/shop"])
        self.assertIn("acme/shop", report.render_html(found))
        original = report.REGISTRY_DIR
        self.addCleanup(setattr, report, "REGISTRY_DIR", original)
        report.REGISTRY_DIR = None
        self.assertEqual(report.main(["--root", str(self.root), "--out", str(self.root / "out"), "--check"]), 1)

    def test_an_impossible_date_does_not_stop_the_index(self) -> None:
        self.repo("shop", DOC.replace("2026-01-02", "2026-02-30"))
        system = self.collect()["systems"][0]
        self.assertEqual((len(system["rules"]), len(system["problems"])), (3, 1))


if __name__ == "__main__":
    unittest.main()
