#!/usr/bin/env python3
"""Offline checks for the deterministic learning sync workflow."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
from siblings import KNOWLEDGE_ROOT, exit_unless_exists  # noqa: E402
exit_unless_exists(KNOWLEDGE_ROOT / "learning", "knowledge-base checkout (SOLO_KNOWLEDGE_ROOT)")
RUNNER = ROOT / "infra" / "scripts" / "learning" / "learning_sync.py"
def run(*args: str, knowledge_root: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = None if knowledge_root is None else {**os.environ, "SOLO_KNOWLEDGE_ROOT": str(knowledge_root)}
    return subprocess.run(
        [sys.executable, str(RUNNER), *args],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


def main() -> int:
    check = run("--check")
    if check.returncode != 0 or "Result: OK" not in check.stdout:
        print("FAIL: learning sync check did not pass")
        print(check.stdout)
        print(check.stderr)
        return 1

    proposal = run("--propose", "--json")
    if proposal.returncode != 0:
        print("FAIL: learning sync proposal exited non-zero")
        print(proposal.stdout)
        print(proposal.stderr)
        return 1
    try:
        report = json.loads(proposal.stdout)
    except json.JSONDecodeError as exc:
        print(f"FAIL: learning sync proposal was not JSON: {exc}")
        return 1
    required_tracks = {"ai-agents", "business-systems", "platform-engineering", "psychology", "systems-networking"}
    if not required_tracks.issubset(set(report.get("tracks", []))):
        print("FAIL: learning sync report is missing expected tracks")
        return 1
    if not report.get("quiz_files"):
        print("FAIL: learning sync report found no quiz files")
        return 1

    secret = run(
        "--capture",
        "--track",
        "business-systems",
        "--source",
        "learning/business-systems/erpnext-business-logic-path.md",
        "--question",
        "What is the password=should-not-be-stored?",
        "--answer",
        "Reject this candidate",
    )
    if secret.returncode == 0 or "secret-shaped" not in secret.stderr:
        print("FAIL: learning sync did not reject secret-shaped candidate content")
        print(secret.stdout)
        print(secret.stderr)
        return 1

    with tempfile.TemporaryDirectory(prefix="learning-sync-test-") as temporary:
        temporary_root = Path(temporary)
        fake_track = temporary_root / "learning" / "business-systems"
        fake_track.mkdir(parents=True)
        (fake_track / "README.md").write_text("# test track\n", encoding="utf-8")
        (fake_track / "source.md").write_text("Delivery evidence fixture.\n", encoding="utf-8")
        capture = run(
            "--capture", "--track", "business-systems",
            "--source", "learning/business-systems/source.md",
            "--question", "Which evidence gate comes before invoicing?",
            "--answer", "Delivery acceptance or the agreed milestone must pass first.",
            "--conversation-ref", "conversation-summary:test", "--tags", "business-rules,review",
            "--slug", "invoice-evidence", knowledge_root=temporary_root,
        )
        if capture.returncode != 0:
            print("FAIL: learning sync capture did not create a candidate")
            print(capture.stderr)
            return 1
        promote = run(
            "--promote", "learning/qa-inbox/candidates/invoice-evidence.md",
            knowledge_root=temporary_root,
        )
        if promote.returncode != 0:
            print("FAIL: learning sync promote did not create a canonical note")
            print(promote.stderr)
            return 1
        if not (fake_track / "qa" / "invoice-evidence.md").is_file():
            print("FAIL: promoted canonical learning note is missing")
            return 1

    print("OK: learning sync workflow checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
