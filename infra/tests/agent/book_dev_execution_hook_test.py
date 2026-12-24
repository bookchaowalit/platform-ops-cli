#!/usr/bin/env python3
"""Offline contract tests for the Book Dev execution hook."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "workflows"))
import book_dev_ai_dispatch as bd  # noqa: E402
from book_dev_execution_hook import (  # noqa: E402
    build_ticket,
    queue_execution,
    render_execution_markdown,
    select_candidate,
)


def candidate(task_id: int = 2135, dirty: bool = True) -> dict:
    return {
        "task": {
            "id": task_id,
            "title": f"[Book Dev] owner/repo-{task_id} — review dirty changes",
            "description": "bounded",
            "status": "todo",
            "priority": 2,
            "project": "Book Dev / Per-Repository",
            "due_date": None,
            "updated_at": "2026-08-11 00:00:00",
        },
        "repository": {
            "ref": f"owner/repo-{task_id}",
            "path": f"projects/product/engineering/book-dev/github/owner/repo-{task_id}",
            "state": "dirty" if dirty else "clean",
            "dirty": dirty,
            "dirty_file_count": 3 if dirty else 0,
            "branch": "main",
            "upstream": "origin/main",
            "has_upstream": True,
        },
        "repository_ref": f"owner/repo-{task_id}",
        "recommendation": "Inspect the existing dirty diff and map it to this task before making any change.",
        "context_files": ["repository-catalog/portfolio/BOOK-DEV-BACKLOG-BD.md"],
        "verification": ["Capture the exact verification command and its output."],
        "approval_gate": ["No commit without owner approval."],
        "agent_prompt": "Work on exactly one task.",
    }


def report_with(*candidates: dict) -> dict:
    return {
        "contract": "solo-empire.book-dev-engineering-loop.v1",
        "generated_at": "2026-08-11T00:00:00+00:00",
        "summary": {"candidate_count": len(candidates)},
        "candidates": list(candidates),
    }


def one_build_through_hook(root: Path) -> None:
    """The hook calls dispatch() itself: one build per ticket holds there too."""
    origin, repo, execution_dir = root / "origin", root / "repo", root / "execution"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(repo)], check=True, capture_output=True)
    chosen = candidate()
    chosen["repository"]["path"] = str(repo)
    chosen["task"]["description"] = ""  # acceptance then comes from the ticket brief
    report = {"contract": "c", "generated_at": "2026-08-11T00:00:00+00:00", "candidates": [chosen]}

    def built(**kwargs):
        kwargs["on_pushed"]("ai/2135-20261224t010203z")
        return "dispatched", [], {"name": "build-review"}

    def queue() -> dict:
        return queue_execution(latest_json=root / "latest.json", execution_dir=execution_dir, write=True, force=True,
                               dispatch_providers="claude", dispatch_reviewer="codex", report=report)

    def on_disk() -> dict:
        return json.loads((execution_dir / "current.json").read_text(encoding="utf-8"))

    with mock.patch.dict(os.environ, {bd.LOCK_DIR_ENV: str(root / "locks"), "BOOK_DEV_PLANNER": "none"}), \
            mock.patch.object(bd, "resolve_claude_cmd", return_value=["claude"]), \
            mock.patch.object(bd, "resolve_codex_cmd", return_value=["codex"]), \
            mock.patch.object(bd, "build_review", side_effect=built) as builds:
        with bd.one_build(bd.load_ticket(_queued(root, report)), repo):
            busy = queue()
        assert busy["hook"]["status"] == "busy" and busy["hook"]["invoked"] is False, busy["hook"]
        assert busy["status"] == "queued" and builds.call_count == 0

        first = queue()
        assert first["hook"]["status"] == "dispatched" and builds.call_count == 1, first["hook"]
        earlier = on_disk()
        assert earlier["dispatch"]["overall_status"] == "dispatched"
        again = queue()
        assert again["hook"]["status"] == "built_before" and builds.call_count == 1, again["hook"]
        assert again["status"] == "queued" and on_disk() == earlier, "a refused --force keeps the earlier result"
        with mock.patch.object(bd, "resolve_codex_cmd", return_value=None):
            missing = queue()
        assert missing["hook"]["status"] == "unavailable" and missing["hook"]["invoked"] is False, missing["hook"]
        assert on_disk() == earlier

        # Another ticket takes current.json between queueing and dispatch: the queued one is built, the other kept.
        real = bd.dispatch
        other = json.dumps({"selected": {"task": {"id": 1}, "repository": {"path": str(repo)}}})

        def swapped(**kwargs):
            (execution_dir / "current.json").write_text(other, encoding="utf-8")
            (execution_dir / "current.md").write_text("brief of the other ticket\n", encoding="utf-8")
            return real(**kwargs)

        seen: list[str] = []

        def reading(**kwargs):
            seen.append(bd._acceptance(kwargs["ticket"]))
            seen.append(bd.build_prompt(kwargs["ticket"], mode="implement"))
            return built(**kwargs)

        builds.side_effect = reading

        chosen["task"]["id"] = 2200
        with mock.patch.object(bd, "dispatch", side_effect=swapped):
            queue()
        assert builds.call_args.kwargs["ticket"]["selected"]["task"]["id"] == 2200
        assert (execution_dir / "current.json").read_text(encoding="utf-8") == other
        assert "repo-2135" in seen[0] and "other ticket" not in seen[0], seen[0]
        assert str(execution_dir / "current.md") not in seen[1], seen[1]
        builds.side_effect = built

        origin.rename(root / "gone")
        chosen["task"]["id"] = 2300
        unknown = queue()
        assert unknown["status"] == "hook_failed" and "origin could not be asked" in unknown["hook"]["error"]
        assert builds.call_count == 2


def _queued(root: Path, report: dict) -> Path:
    queue_execution(latest_json=root / "latest.json", execution_dir=root / "peek", write=True, force=True, report=report)
    return root / "peek" / "current.json"


def main() -> int:
    first = candidate(2135)
    second = candidate(2158)
    report = report_with(first, second)

    selected = select_candidate(report)
    assert selected is not None
    assert selected["task"]["id"] == 2135

    unresolved = {
        "task": {"id": 1, "title": "x", "status": "todo", "priority": 2},
        "repository": None,
        "recommendation": "resolve",
        "context_files": [],
        "verification": [],
        "approval_gate": [],
        "agent_prompt": "",
    }
    assert select_candidate(report_with(unresolved)) is None

    ticket = build_ticket(report=report, candidate=first, generated_at="2026-08-11T01:00:00+00:00")
    assert ticket["contract"] == "solo-empire.book-dev-engineering-loop-execution.v1"
    assert ticket["status"] == "queued"
    assert ticket["policy"]["automatic_release_closeout"] is True
    assert ticket["policy"]["automatic_merge"] is False
    assert ticket["policy"]["ai_provider_call_default"] is False
    assert ticket["fingerprint"]

    markdown = render_execution_markdown(ticket)
    assert "Book Dev Execution Ticket" in markdown
    assert "scoped commit/push" in markdown

    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        latest = root / "latest.json"
        execution_dir = root / "execution"
        latest.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")

        queued = queue_execution(
            latest_json=latest,
            execution_dir=execution_dir,
            write=True,
            force=True,
        )
        assert queued["status"] == "queued"
        assert (execution_dir / "current.json").is_file()
        assert (execution_dir / "current.md").is_file()
        assert (execution_dir / "state.json").is_file()
        history = list((execution_dir / "history").glob("*.json"))
        assert len(history) == 1

        # Idempotent: same fingerprint stays open.
        again = queue_execution(
            latest_json=latest,
            execution_dir=execution_dir,
            write=True,
            force=False,
        )
        assert again["status"] == "skipped_existing_open"

        # Force replaces the open ticket.
        forced = queue_execution(
            latest_json=latest,
            execution_dir=execution_dir,
            write=True,
            force=True,
        )
        assert forced["status"] == "queued"

        # Hook dry-run without env is not_configured.
        dry = queue_execution(
            latest_json=latest,
            execution_dir=execution_dir,
            write=True,
            force=True,
            invoke_hook=True,
            hook_dry_run=True,
        )
        assert dry["hook"]["status"] in {"not_configured", "dry_run"}

        os.environ["BOOK_DEV_AI_HOOK"] = "echo ticket={ticket} markdown={markdown} task={task_id}"
        try:
            dispatched = queue_execution(
                latest_json=latest,
                execution_dir=execution_dir,
                write=True,
                force=True,
                invoke_hook=True,
                hook_dry_run=False,
            )
            assert dispatched["hook"]["invoked"] is True
            assert dispatched["hook"]["status"] == "dispatched"
            assert dispatched["status"] == "dispatched"
            assert "ticket=" in (dispatched["hook"].get("stdout_tail") or "")
        finally:
            os.environ.pop("BOOK_DEV_AI_HOOK", None)

    with tempfile.TemporaryDirectory() as temp_dir:
        one_build_through_hook(Path(temp_dir))

    print("Book Dev execution hook tests passed")
    return 0


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as lock_dir, mock.patch.dict(os.environ, {"BOOK_DEV_LOCK_DIR": lock_dir}):
        raise SystemExit(main())
