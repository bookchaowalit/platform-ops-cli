"""Run one Python test script and record the checks it actually executes."""

from __future__ import annotations

import ast
import json
import sys
import tokenize
import unittest
from pathlib import Path
from types import ModuleType

RECORD_ASSERTION = "__ops_test_assertion__"


class CountAssertions(ast.NodeTransformer):
    """Record only reached assertions, without changing their conditions."""

    def visit_Assert(self, node: ast.Assert) -> list[ast.stmt]:
        record = ast.Expr(ast.Call(ast.Name(RECORD_ASSERTION, ast.Load()), [], []))
        return [ast.copy_location(record, node), node]


def execute(path: Path, report: Path, arguments: list[str]) -> None:
    evidence = {
        "assertions": 0,
        "unittest_runs": 0,
        "unittest_cases": 0,
        "unittest_failed": False,
        "skipped_cases": [],
    }
    run_tests = unittest.TextTestRunner.run

    def assertion_executed() -> None:
        evidence["assertions"] += 1

    def collect_results(runner, suite):
        result = run_tests(runner, suite)
        evidence["unittest_runs"] += 1
        evidence["unittest_cases"] += result.testsRun
        evidence["unittest_failed"] |= not result.wasSuccessful()
        evidence["skipped_cases"].extend(getattr(test, "test_case", test).id() for test, _ in result.skipped)
        return result

    unittest.TextTestRunner.run = collect_results
    sys.argv = [str(path), *arguments]
    sys.path[0] = str(path.parent)
    script = ModuleType("__main__")
    script.__file__ = str(path)
    script.__dict__[RECORD_ASSERTION] = assertion_executed
    sys.modules["__main__"] = script
    try:
        with tokenize.open(path) as source:
            tree = ast.parse(source.read(), filename=str(path))
        tree = ast.fix_missing_locations(CountAssertions().visit(tree))
        exec(compile(tree, str(path), "exec", optimize=0), script.__dict__)
    finally:
        report.write_text(json.dumps(evidence), encoding="ascii")


if __name__ == "__main__":
    execute(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3:])
