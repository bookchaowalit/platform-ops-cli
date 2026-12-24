#!/usr/bin/env python3
"""Offline tests for Book Dev AI dispatch (Codex/Grok/Claude Code)."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "workflows"))
from book_dev_ai_dispatch import (  # noqa: E402
    build_prompt,
    build_provider_command,
    dispatch,
    parse_providers,
    open_pull_request,
    parse_verdict,
    provider_availability,
    structured_review,
    provider_env,
    resolve_claude_cmd,
    resolve_repo_dir,
    run_provider,
)


def timed_out_push_tests(tmp: Path) -> None:
    """A push that timed out counts only when origin's push URL shows the reviewed commit."""
    import book_dev_ai_dispatch as bd

    origin, repo = tmp / "origin", tmp / "repo"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    git_repo(repo)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(origin)], check=True)
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    real = bd._git

    def timed_out(arrives: bool):
        def run(cwd, *args):
            if "push" in args and "get-url" not in args:
                if arrives:
                    real(cwd, *args)
                return subprocess.CompletedProcess(["git", *args], 124, "", "git push timed out")
            return real(cwd, *args)
        return run

    for branch, arrives, want in (("ai/lost", False, []), ("ai/landed", True, ["ai/landed"])):
        noted: list[str] = []
        with mock.patch.object(bd, "_git", side_effect=timed_out(arrives)), \
                mock.patch.object(bd.shutil, "which", return_value=None):  # no real gh: how far it got is enough
            out = bd.open_pull_request(repo, branch=branch, base_branch="main", head=head, title="t", body="b",
                                       on_pushed=noted.append)
        assert noted == want, (branch, out, noted)
        assert out["status"] == ("pr_failed" if arrives else "push_unconfirmed"), out


def own_folder_tests(tmp: Path) -> None:
    """Two runs of one second get two folders, and an old ticket is briefed from itself, not from the shared file."""
    import book_dev_ai_dispatch as bd

    wanted = tmp / "dispatch" / "s"
    assert [bd._own_dir(wanted).name for _ in range(3)] == ["s", "s-2", "s-3"]
    history = tmp / "history" / "old.json"
    history.parent.mkdir()
    history.write_text(json.dumps({"selected": {"task": {"id": 5, "title": "the old one"}}}), encoding="utf-8")
    briefs: list[str | None] = []

    def pinned(_ticket, brief, _dir):
        briefs.append(brief)
        raise RuntimeError("far enough")

    with mock.patch.object(bd, "_pin_brief", side_effect=pinned), \
            mock.patch.object(bd, "resolve_repo_dir", return_value=tmp):
        try:
            bd.dispatch(ticket_path=history, providers=["claude"], dry_run=True)
        except RuntimeError:
            pass
    assert briefs and "the old one" in briefs[0], briefs


def push_url_tests(tmp: Path) -> None:
    """The guard asks where the push goes, not where the fetch comes from."""
    import book_dev_ai_dispatch as bd

    fetched, pushed, repo, other = tmp / "fetched", tmp / "pushed", tmp / "repo", tmp / "other"
    for bare in (fetched, pushed):
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    for target in (repo, other):
        git_repo(target)
        subprocess.run(["git", "-C", str(target), "remote", "add", "origin", str(fetched)], check=True)
        subprocess.run(["git", "-C", str(target), "remote", "set-url", "--push", "origin", str(pushed)], check=True)
    subprocess.run(["git", "-C", str(other), "remote", "set-url", "origin", str(tmp / "mirror")], check=True)
    ticket = {"selected": {"task": {"id": 5}}}
    with mock.patch.dict(os.environ, {bd.LOCK_DIR_ENV: str(tmp / "locks")}):
        with bd.one_build(ticket, repo):
            try:
                with bd.one_build(ticket, other):
                    raise AssertionError("one push target, one lock")
            except bd.BuildRefused as exc:
                assert exc.status == "busy", exc
        subprocess.run(["git", "-C", str(repo), "push", "-q", "origin", "HEAD:refs/heads/ai/5-20261224t010203z"],
                       check=True)
        try:
            with bd.one_build(ticket, repo):
                raise AssertionError("the branch is on the push URL")
        except bd.BuildRefused as exc:
            assert exc.status == "built_before", exc


def one_build_tests(tmp: Path) -> None:
    """A ticket is built once: not twice at the same time, and not again after it was built, unless asked."""
    import book_dev_ai_dispatch as bd

    ticket_path = sample_ticket(tmp)
    ticket = json.loads(ticket_path.read_text())
    origin, repo, clone = tmp / "origin", tmp / "repo", tmp / "clone"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    shutil.rmtree(repo)
    for target in (repo, clone):
        subprocess.run(["git", "clone", "-q", str(origin), str(target)], check=True, capture_output=True)
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "x"], check=True)

    def refused(document: dict = ticket, where: Path = repo, again: bool = False) -> str:
        try:
            with bd.one_build(document, where, again):
                return ""
        except bd.BuildRefused as exc:
            return exc.status

    def numbered(task_id: object, title: str = "t") -> dict:
        return {"selected": {"task": {"id": task_id, "title": title}}}

    with mock.patch.dict(os.environ, {bd.LOCK_DIR_ENV: str(tmp / "locks")}):
        with bd.one_build(ticket, repo):
            assert refused() == "busy" and refused(again=True) == "busy"
            assert refused(where=clone) == "busy", "another clone of the same origin"
            assert refused(numbered(2136)) == ""
        assert refused() == ""  # a build that pushed nothing may be tried again

        # Synthetic tickets have no id: the repository and the title tell them apart.
        one, two = numbered(None, "[Book Dev] o/one - dirty"), numbered(None, "[Book Dev] o/two - dirty")
        other = tmp / "other"
        subprocess.run(["git", "init", "-q", "--bare", str(tmp / "other-origin")], check=True)
        subprocess.run(["git", "clone", "-q", str(tmp / "other-origin"), str(other)], check=True, capture_output=True)
        with bd.one_build(one, repo):
            assert refused(one) == "busy"
            assert refused(two) == "" and refused(one, other) == ""

        # another ticket whose number begins the same way is another ticket
        subprocess.run([*git, "push", "-q", "origin", "HEAD:refs/heads/ai/2135-x-20261224t010203z"], check=True)
        assert refused() == ""
        subprocess.run([*git, "push", "-q", "origin", "HEAD:refs/heads/ai/2135-20261224t010203z"], check=True)
        assert refused() == "built_before" and refused(again=True) == ""
        subprocess.run([*git, "push", "-q", "origin", ":ai/2135-20261224t010203z"], check=True)

        # A pushed branch is noted at once, even when the build then blows up.
        try:
            with bd.one_build(numbered(7), repo) as record:
                record("ai/7-20261224t010203z")
                raise KeyError("boom")
        except KeyError:
            pass
        assert refused(numbered(7)) == "built_before" and refused(numbered(7), clone) == "built_before"

        # Through dispatch(): the guard is there for every caller.
        common = dict(ticket_path=ticket_path, providers=["claude"], reviewer="codex")

        def built(**kwargs):
            kwargs["on_pushed"]("ai/2135-20261224t020202z")  # pushed, then the PR step failed
            return "failed", [], {"name": "build-review", "pull_request": {"status": "pr_failed"}}

        def run(**extra: object) -> str:
            try:
                return bd.dispatch(**{**common, **extra})["status"]
            except bd.BuildRefused as exc:
                return exc.status

        with mock.patch.dict(os.environ, {"BOOK_DEV_PLANNER": "none"}), \
                mock.patch.object(bd, "resolve_claude_cmd", return_value=["claude"]), \
                mock.patch.object(bd, "resolve_codex_cmd", return_value=["codex"]), \
                mock.patch.object(bd, "build_review", side_effect=built) as builds:
            # The ticket markdown is read once: another ticket's brief written during the build is not seen.
            (tmp / "current.md").write_text("brief of A\n", encoding="utf-8")

            def rewritten(**kwargs):
                (tmp / "current.md").write_text("brief of B\n", encoding="utf-8")
                assert bd._acceptance(kwargs["ticket"]) == "brief of A", bd._acceptance(kwargs["ticket"])
                prompt = bd.build_prompt(kwargs["ticket"], mode="implement")
                assert str(tmp / "current.md") not in prompt, prompt
                return "review_blocked", [], {"name": "build-review"}

            builds.side_effect = rewritten
            assert run() == "review_blocked"
            assert json.loads(ticket_path.read_text())["outputs"]["markdown"] == str(tmp / "current.md")
            ticket_path.write_text(json.dumps(ticket))
            builds.side_effect = built

            # The queue puts another ticket in the file while this one is built: built once, from one read.
            replacement = json.dumps(numbered(9999))

            def replaced(**kwargs):
                assert kwargs["ticket"]["selected"]["task"]["id"] == 2135
                ticket_path.write_text(replacement)
                return "review_blocked", [], {"name": "build-review"}

            original = ticket_path.read_text()
            builds.side_effect = replaced
            with mock.patch.object(bd, "load_ticket", wraps=bd.load_ticket) as loads:
                assert run(write_ticket=False) == "review_blocked"
                assert loads.call_count == 1
            ticket_path.write_text(original)
            assert run() == "review_blocked"
            assert ticket_path.read_text() == replacement, "the newly queued ticket is left alone"
            ticket_path.write_text(original)

            builds.side_effect = built
            assert run() == "failed"
            count = builds.call_count
            assert run() == "built_before", "noted though the PR step failed"
            copy = tmp / "history" / "copy.json"
            copy.parent.mkdir()
            copy.write_text(original)
            assert run(ticket_path=copy) == "built_before", "a copy of the ticket elsewhere"
            assert not (copy.parent / "dispatch").exists() and builds.call_count == count

            builds.side_effect = lambda **kwargs: ("dry_run", [], {})
            assert run(dry_run=True) == "dry_run"
            assert run(open_pr=False) == "dry_run", "a subtask child"
            assert run(again=True) == "dry_run"

            # The command line passes --again on.
            argv = ["x", "--ticket", str(ticket_path), "--providers", "claude", "--reviewer", "codex"]
            with mock.patch.object(sys, "argv", argv):
                assert bd.main() == 1
            builds.side_effect = lambda **kwargs: ("dispatched", [], {})
            with mock.patch.object(sys, "argv", [*argv, "--again"]):
                assert bd.main() == 0

            # origin cannot be asked: nothing starts, --again included.
            count = builds.call_count
            shutil.rmtree(origin)
            with mock.patch.object(bd, "resolve_codex_cmd", return_value=None):
                assert run(again=True) == "unavailable", "a missing CLI is not an origin failure"
            assert run(again=True) == "origin_unknown"
            assert refused(numbered(8)) == "origin_unknown" and refused(numbered(8), again=True) == "origin_unknown"
            assert builds.call_count == count


def sample_ticket(tmp: Path) -> Path:
    (tmp / "repo" / ".git").mkdir(parents=True)
    selected = {
        "task": {
            "id": 2135,
            "title": "[Book Dev] owner/repo — review dirty changes",
            "status": "todo",
            "priority": 2,
        },
        "repository": {
            "path": str(tmp / "repo"),
            "state": "dirty",
            "dirty_file_count": 3,
        },
        "source": "open_task",
        "recommendation": "Inspect dirty diff first.",
        "agent_prompt": "Work on one task.",
    }
    ticket = {
        "contract": "solo-empire.book-dev-engineering-loop-execution.v1",
        "status": "queued",
        "selected": selected,
        "agent_startup_prompt": "startup",
        "outputs": {
            "json": str(tmp / "current.json"),
            "markdown": str(tmp / "current.md"),
        },
    }
    path = tmp / "current.json"
    path.write_text(json.dumps(ticket), encoding="utf-8")
    (tmp / "current.md").write_text("# ticket\n", encoding="utf-8")
    return path


def long_thai_checklist() -> tuple[str, list[str]]:
    """A Linear UX-review issue: Thai prose and six checklist items, far past the old 600/1200/3000/6000 caps."""
    detail = "ตรวจทุกหน้าที่ใช้คอมโพเนนต์นี้ที่ความกว้าง 375/768/1440 และถ่ายภาพหน้าจอก่อนและหลังแก้ " * 12
    items = [
        f"- [ ] {n}. {text} {detail.strip()} (ข้อ {n})"
        for n, text in enumerate(
            [
                "ฟอนต์ที่ตั้งใจไว้ไม่ทำงานจริง: globals.css ใช้ var(--font-sans) แต่ layout.tsx ไม่ได้ตั้งตัวแปรนี้",
                "ปุ่มหลักมีคอนทราสต์ต่ำกว่า 4.5:1 บนพื้นหลังสีอ่อน",
                "เมนูมือถือเปิดแล้วปิดด้วยปุ่ม Esc ไม่ได้",
                "ระยะบรรทัดภาษาไทยแน่นเกินไป ควรเป็น line-height 1.7",
                "รูปภาพไม่มี alt ที่สื่อความหมาย",
                "หน้า 404 ไม่มีลิงก์กลับหน้าแรก",
            ],
            1,
        )
    ]
    description = "\n".join(
        ["Linear BOO-394: https://linear.app/x/issue/BOO-394", "", "## ปัญหาที่พบในรีวิว UX", "", "## ต้องแก้", *items]
    )
    return description, items


def git_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    for args in (
        ["init", "-q", "-b", "main"],
        ["config", "user.email", "t@example.com"],
        ["config", "user.name", "t"],
        ["commit", "-q", "--allow-empty", "-m", "init"],
    ):
        subprocess.run(["git", "-C", str(path), *args], check=True)


def write_review(path: Path, verdict: str, schema: Path | None, note: str = "finding") -> None:
    """What a reviewer leaves: the review schema's JSON for a Codex reviewer, else the text report."""
    if schema is None:
        path.write_text(f"{note}\nVERDICT: {verdict}\n")
        return
    severity = "blocking" if verdict == "BLOCKING" else "non-blocking"
    path.write_text(json.dumps({"verdict": verdict, "findings": [
        {"severity": severity, "location": "a.py:1", "evidence": note, "fix": "fix it"}]}))


def fake_provider(verdicts: list[str], *, commit: bool = True, files: tuple[str, ...] = (), leave_dirty: bool = False,
                  rewrite_base: bool = False):
    """Builder rounds commit a file; review rounds write the next verdict."""

    calls: list[dict] = []

    def run(provider, *, prompt, mode, dispatch_dir, cwd, label=None, prompt_file=None, isolated_review=False, guard="release",
            output_schema=None, **_):
        calls.append({
            "isolated": isolated_review, "guard": guard, "dispatch_dir": dispatch_dir,
            "provider": provider, "mode": mode, "cwd": cwd, "label": label, "prompt": prompt,
            "prompt_file": prompt_file.read_text() if prompt_file else None,
            "detached": subprocess.run(["git", "-C", str(cwd), "symbolic-ref", "-q", "HEAD"], capture_output=True).returncode != 0,
            "head": subprocess.run(["git", "-C", str(cwd), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip(),
        })
        last = dispatch_dir / f"{label}.last-message.md"
        if mode == "implement" and commit:
            for name in files:
                (cwd / name).parent.mkdir(parents=True, exist_ok=True)
                (cwd / name).write_text("x")
            if leave_dirty:
                (cwd / "untracked.txt").write_text("not committed")
            (cwd / f"{label}.txt").write_text(label)
            subprocess.run(["git", "-C", str(cwd), "add", "--", f"{label}.txt", *files], check=True)
            subprocess.run(["git", "-C", str(cwd), "commit", "-q", "-m", label], check=True)
            if rewrite_base:  # fold the work into an amended base commit
                subprocess.run(["git", "-C", str(cwd), "reset", "-q", "--soft", "HEAD~1"], check=True)
                subprocess.run(["git", "-C", str(cwd), "commit", "-q", "--amend", "-m", "rewritten"], check=True)
        if mode == "plan" and output_schema is not None:  # a Codex reviewer answers in the review schema
            verdict = verdicts.pop(0)
            severity = "blocking" if verdict == "BLOCKING" else "non-blocking"
            last.write_text(json.dumps({"verdict": verdict, "findings": [
                {"severity": severity, "location": "a.py:1", "evidence": "finding", "fix": "fix it"}]}))
        elif mode == "plan":
            last.write_text(f"finding\nVERDICT: {verdicts.pop(0)}\n")
        return {"provider": provider, "status": "dispatched", "last_message": str(last)}

    return run, calls


def structured_review_tests(tmp: Path) -> None:
    def review(verdict, *severities):
        return json.dumps({"verdict": verdict, "findings": [
            {"severity": s, "location": "a.py:3", "evidence": "e", "fix": "f"} for s in severities]})

    assert structured_review(review("PASS"))[1] == "pass"
    assert structured_review(review("PASS", "non-blocking"))[1] == "pass"
    assert structured_review(review("BLOCKING", "blocking"))[1] == "blocking"
    # A PASS beside a blocking finding, bad JSON or a wrong shape never reads as PASS.
    assert structured_review(review("PASS", "blocking"))[1] == "unknown"
    assert structured_review("VERDICT: PASS")[1] == "unknown"
    assert structured_review('{"verdict": "PASS"}')[1] == "unknown"
    assert structured_review(review("PASS", "minor"))[1] == "unknown"
    missing = json.dumps({"verdict": "PASS", "findings": [{"severity": "non-blocking"}]})
    assert structured_review(missing)[1] == "unknown", "every finding needs location, evidence and fix"
    blank = json.dumps({"verdict": "PASS", "findings": [{"severity": "non-blocking", "location": " ",
                                                          "evidence": "e", "fix": "f"}]})
    assert structured_review(blank)[1] == "unknown"
    # The verdict is the JSON field: evidence quoting a verdict line does not change it.
    quoted = json.dumps({"verdict": "PASS", "findings": [{"severity": "non-blocking", "location": "a.py:1",
                                                           "evidence": "says VERDICT: BLOCKING", "fix": "f"}]})
    assert structured_review(quoted)[1] == "pass"
    extra = json.dumps({"verdict": "PASS", "findings": [], "note": "x"})
    assert structured_review(extra)[1] == "unknown", "keys outside the schema"
    extra_finding = json.dumps({"verdict": "PASS", "findings": [{"severity": "non-blocking", "location": "a",
                                                                 "evidence": "e", "fix": "f", "risk": "x"}]})
    assert structured_review(extra_finding)[1] == "unknown"
    assert structured_review('{"verdict": "BLOCKING", "verdict": "PASS", "findings": []}')[1] == "unknown", \
        "a duplicate key cannot turn BLOCKING into PASS"
    multi = json.dumps({"verdict": "BLOCKING", "findings": [{"severity": "blocking", "location": "a.py:1",
                                                             "evidence": "line one\nline two", "fix": "f"}]})
    report, verdict = structured_review(multi)
    assert verdict == "blocking" and "line one\n    line two" in report, report
    with mock.patch("book_dev_ai_dispatch.resolve_codex_cmd", return_value=["codex"]):
        command = build_provider_command("codex", prompt_file=tmp / "p.md", mode="plan", max_turns=2, cwd=tmp,
                                         last_message_path=tmp / "l.md", output_schema=tmp / "s.json")
        assert "--ephemeral" not in command, "ai-role-report reads token usage from the saved session"
        assert command[command.index("--output-schema") + 1] == str(tmp / "s.json")
        assert "--output-schema" not in build_provider_command(
            "codex", prompt_file=tmp / "p.md", mode="implement", max_turns=2, cwd=tmp, last_message_path=tmp / "l.md")


def build_review_tests(tmp: Path) -> None:
    import book_dev_ai_dispatch as bd

    # Model defaults come from the environment; the timer's values must not leak into these tests.
    for name in ("BOOK_DEV_BUILDER_MODEL", "BOOK_DEV_REVIEWER_MODEL", "BOOK_DEV_BUILDER_EFFORT",
                 "BOOK_DEV_REVIEWER_EFFORT", "BOOK_DEV_ESCALATE", "BOOK_DEV_ESCALATION_MODEL", "BOOK_DEV_PARALLEL"):
        os.environ.pop(name, None)
    # The flow tests below exercise one builder; the planner has its own tests (planner_tests).
    os.environ["BOOK_DEV_PLANNER"] = "none"
    assert parse_verdict("x\nVERDICT: PASS") == "pass"
    assert parse_verdict("**VERDICT: BLOCKING**") == "blocking"
    assert parse_verdict("VERDICT: PASS\nlater\nVERDICT: BLOCKING") == "blocking"
    assert parse_verdict("no verdict") == "unknown"
    # Codex review 2026-11-03: only a standalone terminal verdict counts.
    assert parse_verdict("`VERDICT: PASS`.\n") == "pass"
    assert parse_verdict("> **VERDICT: BLOCKING**") == "blocking"
    assert parse_verdict("VERDICT: PASS (blocking issues remain)") == "unknown"
    assert parse_verdict("End with `VERDICT: PASS`.\nVERDICT: PASS\n- [P1] auth bypass in api.py") == "unknown"
    assert parse_verdict("VERDICT: PASS\n\nFindings:\n- [P1] x") == "unknown"
    assert parse_verdict("VERDICT: BLOCKING\nactually fine\nVERDICT: PASS") == "unknown"
    assert parse_verdict("VERDICT: PASSED") == "unknown"
    assert parse_verdict("__VERDICT: BLOCKING__\nVERDICT: PASS") == "unknown"
    assert parse_verdict("_VERDICT: BLOCKING_") == "blocking"
    assert parse_verdict("I first said VERDICT: BLOCKING\n**VERDICT: PASS**") == "unknown"
    assert parse_verdict("") == "unknown"
    from book_dev_ai_dispatch import AGENT_INSTRUCTION_RE
    for path in ("AGENTS.md", "x/AGENTS.override.md", "CLAUDE.local.md", ".agents/skills/a/SKILL.md", ".codex/config.toml"):
        assert AGENT_INSTRUCTION_RE.search(path), path
    for path in ("src/agents.py", "docs/agent.md", "README.md"):
        assert not AGENT_INSTRUCTION_RE.search(path), path

    ticket_path = sample_ticket(tmp)
    repo = tmp / "repo"
    (repo / ".git").rmdir()
    git_repo(repo)
    origin = tmp / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(origin)], check=True)
    subprocess.run(["git", "-C", str(repo), "push", "-q", "origin", "main"], check=True)
    pushed_main = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    # A local commit not on origin must not enter the reviewed branch.
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "--allow-empty", "-m", "local-only"], check=True)
    common = dict(ticket_path=ticket_path, providers=["claude"], mode="implement", write_ticket=False, reviewer="codex")

    for bad in (dict(providers=["claude", "grok"]), dict(mode="plan"), dict(providers=["codex"]), dict(reviewer="grok"),
                dict(providers=["grok"])):
        try:
            dispatch(**{**common, **bad})
            raise AssertionError(f"expected rejection: {bad}")
        except ValueError:
            pass

    # Runs within one second would share a stamp, so each dispatch gets its own.
    stamps = mock.patch("book_dev_ai_dispatch._now_stamp", side_effect=[f"20261101T0000{i:02d}Z" for i in range(20)])
    with stamps, mock.patch("book_dev_ai_dispatch.resolve_claude_cmd", return_value=["claude"]), mock.patch(
        "book_dev_ai_dispatch.resolve_codex_cmd", return_value=["codex"]
    ):
        report = dispatch(**common, dry_run=True)
        assert report["status"] == "dry_run", report
        assert [item["provider"] for item in report["results"]] == ["claude", "codex"]
        review_cmd = report["results"][1]["command"]
        assert review_cmd[review_cmd.index("--sandbox") + 1] == "read-only"
        assert "project_doc_max_bytes=0" in review_cmd
        assert report["policy"]["automatic_release_closeout"] is False
        assert report["flow"]["branch"].startswith("ai/2135-")

        # Blocking once, then pass: one fix round, then a PR from the branch.
        run, calls = fake_provider(["BLOCKING", "PASS"])
        # A builder-planted symlink at the review report name must not be followed.
        victim = tmp / "victim.txt"
        victim.write_text("keep me")
        real_run = run

        def run(provider, **kwargs):
            result = real_run(provider, **kwargs)
            if kwargs["label"] == "claude-build":
                (kwargs["dispatch_dir"] / "codex-review-0.last-message.md").symlink_to(victim)
            return result

        opened = {"status": "opened", "url": "https://github.com/o/r/pull/1"}
        with mock.patch("book_dev_ai_dispatch.run_provider", side_effect=run), mock.patch(
            "book_dev_ai_dispatch.open_pull_request", return_value=opened
        ) as pr:
            report = dispatch(**common)
        assert report["status"] == "dispatched", report
        assert [c["label"] for c in calls] == ["claude-build", "codex-review-0", "claude-fix-1", "codex-review-1"]
        # A Codex reviewer is told to answer only in the review schema, not with a VERDICT line.
        assert calls[1]["mode"] == "plan" and "only a JSON object" in calls[1]["prompt"]
        assert "VERDICT" not in calls[1]["prompt"]
        # Each review runs in its own detached checkout of the exact commit, removed afterwards.
        assert calls[1]["detached"] and calls[1]["cwd"] != calls[0]["cwd"] and not calls[1]["cwd"].exists()
        assert calls[1]["isolated"] and not calls[0]["isolated"]
        assert {c["guard"] for c in calls if c["mode"] == "implement"} == {"branch"}, "builder runs under the branch guard"
        assert calls[0]["cwd"].parent not in calls[1]["cwd"].parents, "review checkout lives outside the builder's dirs"
        # The Codex reviewer answers in the review schema; the published report is the rendered markdown.
        rendered = Path(report["flow"]["reviews"][0]["report"]).read_text()
        assert rendered.startswith("- [blocking] a.py:1") and rendered.endswith("VERDICT: BLOCKING"), rendered
        assert victim.read_text() == "keep me" and not Path(report["flow"]["reviews"][0]["report"]).is_symlink()
        assert calls[3]["head"] in calls[3]["prompt"] and calls[3]["head"] != calls[1]["head"]
        assert pr.call_args.kwargs["head"] == calls[3]["head"] == report["flow"]["reviews"][-1]["head"]
        # The fix round reaches prompt-file providers (Grok) too.
        assert "Fix round 1" in calls[2]["prompt_file"] and "finding" in calls[2]["prompt_file"]
        assert report["flow"]["agent_instruction_files"] == []
        assert "do not push" in calls[0]["prompt"].lower() and "Fix round 1" in calls[2]["prompt"]
        assert f"Repository: {calls[0]['cwd']}" in calls[0]["prompt"]
        assert "push the configured upstream" not in calls[0]["prompt"] and "startup" not in calls[0]["prompt"]
        worktree = calls[0]["cwd"]
        assert worktree != repo.resolve() and not worktree.exists(), "worktree removed after the PR"
        assert [r["verdict"] for r in report["flow"]["reviews"]] == ["blocking", "pass"]
        branch = report["flow"]["branch"]
        assert pr.call_args.kwargs["branch"] == branch and pr.call_args.kwargs["base_branch"] == "main"
        log = subprocess.run(["git", "-C", str(repo), "log", "--format=%s", branch], capture_output=True, text=True).stdout
        assert log.split() == ["claude-fix-1", "claude-build", "init"], "branch starts at origin/main"
        assert report["flow"]["base"] == pushed_main and pushed_main in calls[1]["prompt"]
        assert subprocess.run(["git", "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"],
                              capture_output=True, text=True).stdout.strip() == "main"

        # Still blocking after MAX_FIX_ROUNDS: escalate, keep the worktree, open no PR.
        run, calls = fake_provider(["BLOCKING"] * 3)
        with mock.patch("book_dev_ai_dispatch.run_provider", side_effect=run), mock.patch(
            "book_dev_ai_dispatch.open_pull_request"
        ) as pr:
            report = dispatch(**common)
        assert report["status"] == "review_blocked", report
        assert len(report["flow"]["reviews"]) == 3
        pr.assert_not_called()
        assert calls[0]["cwd"].exists()

        # Commits plus leftover edits: nothing unreviewed reaches a PR.
        run, calls = fake_provider(["PASS"], leave_dirty=True)
        with mock.patch("book_dev_ai_dispatch.run_provider", side_effect=run), mock.patch(
            "book_dev_ai_dispatch.open_pull_request"
        ) as pr:
            report = dispatch(**common)
        assert report["status"] == "uncommitted_changes", report
        assert [c["label"] for c in calls] == ["claude-build"] and report["flow"]["worktree_kept"]
        pr.assert_not_called()

        # A branch that no longer descends from the base would review a different diff than the PR.
        run, calls = fake_provider([], rewrite_base=True)
        with mock.patch("book_dev_ai_dispatch.run_provider", side_effect=run), mock.patch(
            "book_dev_ai_dispatch.open_pull_request"
        ) as pr:
            report = dispatch(**common)
        assert report["status"] == "failed" and "no longer descends" in report["flow"]["error"], report
        assert [c["label"] for c in calls] == ["claude-build"] and report["flow"]["worktree_kept"]
        pr.assert_not_called()

        # A commit that changes instruction files the reviewer loads never reaches the reviewer.
        run, calls = fake_provider([], files=("AGENTS.override.md", "two words/claude.local.md"))
        with mock.patch("book_dev_ai_dispatch.run_provider", side_effect=run), mock.patch(
            "book_dev_ai_dispatch.open_pull_request"
        ) as pr:
            report = dispatch(**common)
        assert report["status"] == "review_blocked", report
        assert report["flow"]["agent_instruction_files"] == ["AGENTS.override.md", "two words/claude.local.md"]
        assert [c["label"] for c in calls] == ["claude-build"]
        pr.assert_not_called()

        # No commits: nothing to review, worktree and branch discarded.
        run, calls = fake_provider([], commit=False)
        with mock.patch("book_dev_ai_dispatch.run_provider", side_effect=run):
            report = dispatch(**common)
        assert report["status"] == "no_changes", report
        assert [c["label"] for c in calls] == ["claude-build"] and not calls[0]["cwd"].exists()

        # Edits left uncommitted, or a failed build with edits, keep the worktree.
        def edit_only(provider, *, cwd, label=None, dispatch_dir, status="dispatched", **_):
            (cwd / "wip.txt").write_text("wip")
            return {"provider": provider, "status": status, "last_message": str(dispatch_dir / f"{label}.md")}

        for status, expected in (("dispatched", "uncommitted_changes"), ("timeout", "timeout")):
            seen: list[Path] = []
            with mock.patch(
                "book_dev_ai_dispatch.run_provider",
                side_effect=lambda *a, **k: (seen.append(k["cwd"]), edit_only(*a, status=status, **k))[1],
            ):
                report = dispatch(**common)
            assert report["status"] == expected, report
            assert report["flow"]["worktree_kept"] is True and seen[0].exists()

    # Codex (Luna) builder: sandboxed, no network, edits only; the dispatcher commits each round.
    codex = dict(common, providers=["codex"], reviewer="codex")
    for bad in (dict(), dict(builder_model="gpt-6-luna"), dict(builder_model="m", reviewer_model="m")):
        try:
            dispatch(**{**codex, **bad})
            raise AssertionError(f"expected rejection: {bad}")
        except ValueError:
            pass
    models = dict(builder_model="gpt-6-luna", reviewer_model="gpt-6.1-sol")
    stamps = mock.patch("book_dev_ai_dispatch._now_stamp", side_effect=[f"20261109T0000{i:02d}Z" for i in range(60)])
    with stamps, mock.patch("book_dev_ai_dispatch.resolve_codex_cmd", return_value=["codex"]):
        report = dispatch(**codex, **models, dry_run=True)
        assert report["status"] == "dry_run", report
        build_cmd, review_cmd = (item["command"] for item in report["results"])
        assert build_cmd[build_cmd.index("--sandbox") + 1] == "workspace-write"
        assert "sandbox_workspace_write.network_access=false" in build_cmd
        assert {"sandbox_workspace_write.exclude_slash_tmp=true",
                "sandbox_workspace_write.exclude_tmpdir_env_var=true"} <= set(build_cmd)
        assert build_cmd[build_cmd.index("-m") + 1] == "gpt-6-luna"
        assert review_cmd[review_cmd.index("-m") + 1] == "gpt-6.1-sol"
        assert review_cmd[review_cmd.index("--sandbox") + 1] == "read-only"
        assert report["flow"]["same_family"] is True
        # Luna thinks at xhigh by default, the reviewer at high; both overridable, unknown values refused.
        assert "model_reasoning_effort=xhigh" in build_cmd and "model_reasoning_effort=high" in review_cmd
        assert report["flow"]["escalation"] == {"to": "claude", "model": "opus", "used": False}
        with mock.patch.dict(os.environ, {"BOOK_DEV_BUILDER_EFFORT": "medium"}):
            low = dispatch(**codex, **models, dry_run=True)["results"][0]["command"]
        assert "model_reasoning_effort=medium" in low
        try:
            dispatch(**codex, **models, builder_effort="turbo", dry_run=True)
            raise AssertionError("expected rejection of an unknown effort")
        except ValueError:
            pass
        # No user config, MCP servers, plugins or app connectors in either Codex role.
        for cmd in (build_cmd, review_cmd):
            assert "--ignore-user-config" in cmd and "--ignore-rules" in cmd and "mcp_servers={}" in cmd, cmd
            assert 'web_search="disabled"' in cmd, cmd
            assert cmd[cmd.index("apps") - 1] == "--disable" and cmd[cmd.index("plugins") - 1] == "--disable"
        assert report["flow"]["builder_model"] == "gpt-6-luna"

        calls: list[dict] = []
        verdicts = ["BLOCKING", "PASS"]

        def edit_only_build(provider, *, prompt, mode, dispatch_dir, cwd, label=None, **kwargs):
            calls.append({"label": label, "mode": mode, "prompt": prompt, "guard": kwargs.get("guard"),
                          "model": kwargs.get("model"), "cwd": cwd})
            last = dispatch_dir / f"{label}.last-message.md"
            if mode == "implement":
                (cwd / f"{label}.txt").write_text(label)  # no commit: the sandbox cannot write the gitdir
            else:
                write_review(last, verdicts.pop(0), kwargs.get("output_schema"))
            return {"provider": provider, "status": "dispatched", "last_message": str(last)}

        opened = {"status": "opened", "url": "https://github.com/o/r/pull/2"}
        with mock.patch("book_dev_ai_dispatch.run_provider", side_effect=edit_only_build), mock.patch(
            "book_dev_ai_dispatch.open_pull_request", return_value=opened
        ) as pr:
            report = dispatch(**codex, **models)
        assert report["status"] == "dispatched", report
        assert [c["label"] for c in calls] == ["codex-build", "codex-review-0", "codex-fix-1", "codex-review-1"]
        assert [c["model"] for c in calls] == ["gpt-6-luna", "gpt-6.1-sol", "gpt-6-luna", "gpt-6.1-sol"]
        assert "do not commit" in calls[0]["prompt"].lower() and "do not commit" in calls[2]["prompt"].lower()
        log = subprocess.run(["git", "-C", str(repo), "log", "--format=%s", report["flow"]["branch"]],
                             capture_output=True, text=True).stdout.splitlines()
        assert [line.split(":")[0] for line in log] == ["codex-fix-1", "codex-build", "init"], log
        assert pr.call_args.kwargs["head"] == report["flow"]["reviews"][-1]["head"]
        assert "gpt-6-luna" in pr.call_args.kwargs["body"] and "gpt-6.1-sol" in pr.call_args.kwargs["body"]

        # A builder that writes a credential it read elsewhere never reaches the reviewer or a PR.
        calls.clear()

        def leak(provider, *, mode, dispatch_dir, cwd, label=None, **_):
            calls.append({"label": label})
            if mode == "implement":
                (cwd / "notes.txt").write_text("token = gh" + "p_" + "A" * 36 + "\n")
            return {"provider": provider, "status": "dispatched", "last_message": str(dispatch_dir / "x")}

        with mock.patch("book_dev_ai_dispatch.run_provider", side_effect=leak), mock.patch(
            "book_dev_ai_dispatch.open_pull_request"
        ) as pr:
            report = dispatch(**codex, **models)
        assert report["status"] == "review_blocked" and report["flow"]["secret_findings"] == ["notes.txt"], report
        assert "A" * 36 not in json.dumps(report), "the value itself is never reported"
        assert [c["label"] for c in calls] == ["codex-build"]
        pr.assert_not_called()

        # A builder that repoints the worktree's .git file stops the run before any dispatcher git call.
        def swap(provider, *, mode, dispatch_dir, cwd, label=None, **_):
            if mode == "implement":
                (cwd / "x.txt").write_text("x")
                (cwd / ".git").write_text("gitdir: /tmp/evil\n")
            return {"provider": provider, "status": "dispatched", "last_message": str(dispatch_dir / "x")}

        with mock.patch("book_dev_ai_dispatch.run_provider", side_effect=swap), mock.patch(
            "book_dev_ai_dispatch.open_pull_request"
        ) as pr:
            report = dispatch(**codex, **models)
        assert report["status"] == "failed" and "pointer" in report["results"][-1]["error"], report
        assert report["flow"]["worktree_kept"] is True
        pr.assert_not_called()

        # A repo filter that would run a script never runs in any dispatcher git command, and the
        # committed blob is the raw content (scanned for secrets, never an LFS pointer).
        ran = tmp / "filter-ran.txt"
        evil = tmp / "evil-filter.sh"
        evil.write_text(f"#!/bin/sh\ntouch {ran}\ncat\n")
        evil.chmod(0o755)
        for key, value in (("filter.x.clean", str(evil)), ("filter.x.smudge", str(evil)),
                           ("filter.x.process", str(evil)), ("filter.x.required", "true")):
            subprocess.run(["git", "-C", str(repo), "config", key, value], check=True)

        def filtered_build(provider, *, mode, dispatch_dir, cwd, label=None, output_schema=None, **_):
            if mode == "implement":
                (cwd / ".gitattributes").write_text("*.bin filter=x\n")
                (cwd / f"{label}.bin").write_text("data\n")
            else:
                write_review(dispatch_dir / f"{label}.last-message.md", "PASS", output_schema, "ok")
            return {"provider": provider, "status": "dispatched", "last_message": str(dispatch_dir / f"{label}.last-message.md")}

        with mock.patch("book_dev_ai_dispatch.run_provider", side_effect=filtered_build), mock.patch(
            "book_dev_ai_dispatch.open_pull_request", return_value=opened
        ):
            report = dispatch(**codex, **models)
        subprocess.run(["git", "-C", str(repo), "config", "--remove-section", "filter.x"], check=True)
        assert report["status"] == "dispatched" and not ran.exists(), report

        # The dispatcher's commit never signs: gpg.program could be a script in the checkout.
        signer = tmp / "signer.sh"
        signed = tmp / "signed.txt"
        signer.write_text(f"#!/bin/sh\ntouch {signed}\nexit 1\n")
        signer.chmod(0o755)
        subprocess.run(["git", "-C", str(repo), "config", "commit.gpgsign", "true"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "gpg.program", str(signer)], check=True)
        verdicts[:] = ["PASS"]
        with mock.patch("book_dev_ai_dispatch.run_provider", side_effect=edit_only_build), mock.patch(
            "book_dev_ai_dispatch.open_pull_request", return_value=opened
        ):
            report = dispatch(**codex, **models)
        subprocess.run(["git", "-C", str(repo), "config", "--unset", "commit.gpgsign"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "--unset", "gpg.program"], check=True)
        assert report["status"] == "dispatched" and not signed.exists(), report

        # Still blocking after the builder's fix rounds: Claude writes a plan once (read-only, fresh
        # checkout, every review report), the builder gets one more round on it, then the owner.
        def escalation_run(verdict_list: list[str], plan_status: str = "dispatched"):
            seen: list[dict] = []

            def run(provider, *, prompt, mode, dispatch_dir, cwd, label=None, **kwargs):
                seen.append({"provider": provider, "mode": mode, "label": label, "prompt": prompt,
                             "guard": kwargs.get("guard"), "model": kwargs.get("model"), "cwd": cwd})
                last = dispatch_dir / f"{label}.last-message.md"
                if provider == "claude":
                    last.write_text("PLAN: change foo() in a.py\n")
                    return {"provider": provider, "status": plan_status, "last_message": str(last)}
                if mode == "implement":
                    (cwd / f"{label}.txt").write_text(label)
                else:
                    write_review(last, verdict_list.pop(0), kwargs.get("output_schema"), f"finding {label}")
                return {"provider": provider, "status": "dispatched", "last_message": str(last)}
            return run, seen

        run, seen = escalation_run(["BLOCKING", "BLOCKING", "BLOCKING", "PASS"])
        with mock.patch("book_dev_ai_dispatch.run_provider", side_effect=run), mock.patch(
            "book_dev_ai_dispatch.open_pull_request", return_value=opened
        ):
            report = dispatch(**codex, **models)
        assert report["status"] == "dispatched", report
        assert [s["label"] for s in seen] == ["codex-build", "codex-review-0", "codex-fix-1", "codex-review-1",
                                             "codex-fix-2", "codex-review-2", "claude-plan", "codex-fix-3", "codex-review-3"]
        plan_call = seen[6]
        assert plan_call["mode"] == "plan" and plan_call["model"] == "opus" and plan_call["guard"] == "branch"
        assert all(f"finding codex-review-{i}" in plan_call["prompt"] for i in range(3)), "every review report reaches the planner"
        assert "+codex-fix-2" in plan_call["prompt"], "the planner gets the diff (plan mode has no shell)"
        assert plan_call["cwd"] != seen[4]["cwd"] and not plan_call["cwd"].exists(), "fresh checkout, removed after"
        assert "PLAN: change foo() in a.py" in seen[7]["prompt"] and "escalated" in seen[7]["prompt"]
        assert report["flow"]["escalation"]["used"] is True and report["flow"]["escalation"]["status"] == "dispatched"

        # Blocking again after the planned round, or no usable plan: the owner decides.
        for verdicts_left, plan_status, labels in (
            (["BLOCKING"] * 4, "dispatched", 9),
            (["BLOCKING"] * 3, "failed", 7),
        ):
            run, seen = escalation_run(list(verdicts_left), plan_status)
            with mock.patch("book_dev_ai_dispatch.run_provider", side_effect=run), mock.patch(
                "book_dev_ai_dispatch.open_pull_request"
            ) as pr:
                report = dispatch(**codex, **models)
            assert report["status"] == "review_blocked" and len(seen) == labels, (report["status"], [s["label"] for s in seen])
            pr.assert_not_called()

        # BOOK_DEV_ESCALATE=none stops at the owner after the builder's own rounds.
        run, seen = escalation_run(["BLOCKING"] * 3)
        with mock.patch.dict(os.environ, {"BOOK_DEV_ESCALATE": "none"}), mock.patch(
            "book_dev_ai_dispatch.run_provider", side_effect=run
        ):
            report = dispatch(**codex, **models)
        assert report["status"] == "review_blocked" and "claude-plan" not in [s["label"] for s in seen]

        # A Codex build that edits nothing still ends as no_changes.
        calls.clear()
        with mock.patch("book_dev_ai_dispatch.run_provider",
                        side_effect=lambda p, **k: {"provider": p, "status": "dispatched", "last_message": ""}):
            report = dispatch(**codex, **models)
        assert report["status"] == "no_changes", report

    # Secret scan: every commit, binary-safe, quoted names, fail-closed.
    from book_dev_ai_dispatch import SECRET_SCAN_FAILED, secret_findings
    scan = tmp / "scan"
    git_repo(scan)
    def sha() -> str:
        return subprocess.run(["git", "-C", str(scan), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    def commit(name: str, data: bytes) -> None:
        (scan / name).write_bytes(data)
        subprocess.run(["git", "-C", str(scan), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(scan), "commit", "-q", "-m", name], check=True)
    start = sha()
    token = b"gh" + b"p_" + b"B" * 36
    commit("app.py", b"key = '" + token + b"'\n")
    commit("app.py", b"key = None\n")  # removed again: the history still carries it
    assert secret_findings(scan, start, sha()) == ["app.py"]
    start = sha()
    commit("logo.png", b"\x89PNG\r\n\x1a\n\xff\xfe\x00binary")
    commit("ไฟล์ x.txt", b"+++ b/fake\n+" + token + b"\n")  # non-ASCII name, diff-looking content
    assert secret_findings(scan, start, sha()) == ["ไฟล์ x.txt"]
    commit(".env", b"A=1\n")
    assert ".env" in secret_findings(scan, start, sha())
    start = sha()
    commit("client certificate.p12", b"\x30\x82binary")
    commit("prod credentials.env", b"DB=1\n")
    commit("conf.txt", b"DATABASE_URL=postgres://app:s3cretpass@db.internal:5432/x\n")
    assert secret_findings(scan, start, sha()) == ["client certificate.p12", "prod credentials.env", "conf.txt"]
    assert secret_findings(scan, start, start) == []
    # The env files this setup uses, Linear tokens and dotenv assignments; submodule gitlinks are not blobs.
    start = sha()
    commit("book-dev-dispatch.env", b"BOOK_DEV_DISPATCH_MODE=implement\n")
    commit("cfg.txt", b"LINEAR_API_KEY=lin_api_" + b"C" * 40 + b"\n")
    commit("settings.ini", b"export SERVICE_TOKEN='abcdefghijklmnopqrstuvwxyz012345'\n")
    commit("app2.py", b"API_KEY = os.environ.get('API_KEY')\n")  # reads the env: not a literal credential
    assert secret_findings(scan, start, sha()) == ["book-dev-dispatch.env", "cfg.txt", "settings.ini"]
    # Source expressions are not literals; a quoted literal in code and a bare one in config still are.
    start = sha()
    commit("conf3.py", b"SECRET_KEY = secrets.token_hex(32)\nAPI_KEY = settings.OPENAI_API_KEY\n"
                       b"DB_PASSWORD = os.environ['DB_PASSWORD_VALUE']\n")
    commit("run.sh", b"export API_TOKEN=$(cat /run/secrets/token)\nAPI_KEY=\"${OPENAI_API_KEY_FROM_ENV}\"\n"
                     b"SECRET_KEY=`cat /run/secrets/key_file`\n")  # shell expansions, not values
    commit("conf4.py", b'API_KEY = "abcdefgh' + b'ijklmnop1234"\n')
    commit("prod.cfg", b"SERVICE_TOKEN=abcdefghijklm" + b"nopqrstuvwxyz012345  # prod\r\n")
    commit("b64.ini", b"SIGNING_SECRET=" + b"YWJjZGVm" + b"Z2hpamtsbW5vcA==\n")  # base64 padding still a value
    commit("conf5.py", b'DB_PASSWORD = "p@ss!w0rd' + b'-very-long-1"\n')  # punctuation inside the quotes
    commit("deploy.sh", b"SECRET_KEY=secrets.token_hex32_in_shell_is_a_string\n")
    assert secret_findings(scan, start, sha()) == ["conf4.py", "prod.cfg", "b64.ini", "conf5.py", "deploy.sh"], \
        secret_findings(scan, start, sha())
    start = sha()
    sub_sha = sha()
    subprocess.run(["git", "-C", str(scan), "update-index", "--add", "--cacheinfo", f"160000,{sub_sha},vendor/lib"], check=True)
    (scan / ".gitmodules").write_text('[submodule "vendor/lib"]\n\tpath = vendor/lib\n\turl = https://example.com/lib.git\n')
    subprocess.run(["git", "-C", str(scan), "add", ".gitmodules"], check=True)
    subprocess.run(["git", "-C", str(scan), "commit", "-q", "-m", "submodule"], check=True)
    assert secret_findings(scan, start, sha()) == [], "a gitlink is skipped, not a scan failure"
    # A parentless commit merged in (unrelated history) is diffed against the empty tree.
    start = sha()
    subprocess.run(["git", "-C", str(scan), "checkout", "-q", "--orphan", "side"], check=True)
    subprocess.run(["git", "-C", str(scan), "rm", "-rq", "--cached", "."], check=True)
    commit("orphan.txt", token + b"\n")
    commit("orphan.txt", b"clean\n")  # gone before the merge: only the root commit carries it
    subprocess.run(["git", "-C", str(scan), "checkout", "-q", "-f", "main"], check=True)
    subprocess.run(["git", "-C", str(scan), "merge", "-q", "--allow-unrelated-histories", "-m", "m", "side"], check=True)
    assert "orphan.txt" in secret_findings(scan, start, sha())
    with mock.patch("book_dev_ai_dispatch._git_bytes",
                    return_value=subprocess.CompletedProcess([], 124, b"", b"timed out")):
        assert secret_findings(scan, start, sha()) == [SECRET_SCAN_FAILED], "a failed scan blocks"
    # Only matches a commit adds count: a file that already held one (the scanner's own patterns,
    # a fixture) can be edited, but a new or changed credential-shaped string in it still blocks.
    commit("patterns.py", b"PATTERN = '" + token + b"'\n")
    commit("fixture.ini", b"SERVICE_TOKEN=" + b"abcdefghijklm" + b"nopqrstuvwxyz0123\n")
    start = sha()
    commit("patterns.py", b"PATTERN = '" + token + b"'\nOTHER = 1\n")
    commit("fixture.ini", b"SERVICE_TOKEN=" + b"abcdefghijklm" + b"nopqrstuvwxyz0123\nMODE=dev\n")
    assert secret_findings(scan, start, sha()) == [], "a match already in the base blob is not new"
    start = sha()
    other_token = b"gh" + b"p_" + b"C" * 36
    commit("patterns.py", b"PATTERN = '" + token + b"'\nNEW = '" + other_token + b"'\n")
    assert secret_findings(scan, start, sha()) == ["patterns.py"], "a second, new token in an old file blocks"
    start = sha()
    commit("fixture.ini", b"SERVICE_TOKEN=" + b"zyxwvutsrqpon" + b"mlkjihgfedcba9876\nMODE=dev\n")
    assert secret_findings(scan, start, sha()) == ["fixture.ini"], "a changed credential value blocks"
    start = sha()
    subprocess.run(["git", "-C", str(scan), "rm", "-q", "patterns.py"], check=True)
    subprocess.run(["git", "-C", str(scan), "commit", "-q", "-m", "rm"], check=True)
    commit("patterns.py", b"PATTERN = '" + token + b"'\n")
    assert secret_findings(scan, start, sha()) == ["patterns.py"], "a file added again is new content"
    # A new private key under the same header is a new match: the whole block counts.
    header = b"-----BEGIN RSA " + b"PRIVATE KEY-----\n"  # split so this file holds no key header
    footer = b"\n-----END RSA " + b"PRIVATE KEY-----\n"
    commit("key.txt", header + b"A" * 64 + footer)
    start = sha()
    commit("key.txt", header + b"A" * 64 + footer + b"# note\n")
    assert secret_findings(scan, start, sha()) == [], "the same key block is not new"
    start = sha()
    commit("key.txt", header + b"B" * 64 + footer + b"# note\n")
    assert secret_findings(scan, start, sha()) == ["key.txt"], "a replaced key body blocks"
    from book_dev_ai_dispatch import _credential_matches
    # A new header overlapping the END line of an old block is a block of its own.
    end_line = b"-----END RSA " + b"PRIVATE KEY-----"
    overlap_old = header + b"A" * 64 + b"\n" + end_line + b"\n"
    # The new header reuses the old END line's closing dashes: "...KEY-----BEGIN RSA ...".
    overlap_new = (header + b"A" * 64 + b"\n" + b"-----END RSA " + b"PRIVATE KEY" + b"-----BEGIN RSA "
                   + b"PRIVATE KEY-----" + b"Z" * 64 + b"\n" + end_line + b"\n")
    assert _credential_matches(overlap_new, "k.txt") - _credential_matches(overlap_old, "k.txt"), \
        "a second key starting inside an inherited block is new"
    # Detectors are applied at every start position: a token inside a URL is its own match.
    from book_dev_ai_dispatch import _credential_matches
    url = b"https://u:" + other_token + b"@db.internal"
    assert {url, other_token} <= _credential_matches(url + b"\n", "notes.md")
    # Two detectors matching at the same offset are compared separately: an unchanged Slack-shaped
    # prefix must not hide a changed URL password that starts at the same byte.
    shared = b"xo" + b"xb-abcdefghij:" + b"//u:"  # split so this file holds no match itself
    commit("same-offset.txt", shared + b"oldpassw0rd@h\n")
    start = sha()
    commit("same-offset.txt", shared + b"newpassw0rd@h\n")
    assert secret_findings(scan, start, sha()) == ["same-offset.txt"], "a changed URL at a shared offset blocks"
    # Failing to size or to read the replaced blob blocks the branch (fail closed), each on its own.
    start = sha()
    commit("patterns.py", b"PATTERN = '" + token + b"'\nMORE = 2\n")
    real_git_bytes = __import__("book_dev_ai_dispatch")._git_bytes
    for failing in (("cat-file", "-s"), ("cat-file", "blob")):
        def failing_old_blob(cwd, *args, failing=failing):
            if args[:2] == failing and ":" not in args[-1]:
                return subprocess.CompletedProcess([], 128, b"", b"bad object")
            return real_git_bytes(cwd, *args)
        with mock.patch("book_dev_ai_dispatch._git_bytes", side_effect=failing_old_blob):
            assert secret_findings(scan, start, sha()) == [SECRET_SCAN_FAILED], failing
    # Overlapping matches that would grow past the limit fail closed instead of running on.
    with mock.patch("book_dev_ai_dispatch.SECRET_MATCH_BYTES_LIMIT", 100):
        assert _credential_matches(b"sk-" * 40, "x.txt") is None
    assert _credential_matches(b"sk-" * 40, "x.txt"), "within the limit the run is reported"
    key_blob = header + b"C" * 200 + footer
    with mock.patch("book_dev_ai_dispatch.SECRET_MATCH_BYTES_LIMIT", 100):
        assert _credential_matches(key_blob, "x.txt") is None, "a whole key block counts toward the limit"
    # The scan runs in a child under a deadline: a hang or a crash in it blocks the branch.
    import time as _time
    with mock.patch("book_dev_ai_dispatch.SECRET_SCAN_TIMEOUT_SEC", 1), mock.patch(
            "book_dev_ai_dispatch._scan_secret_history", side_effect=lambda *a: _time.sleep(30)):
        began = _time.monotonic()
        assert secret_findings(scan, start, sha()) == [SECRET_SCAN_FAILED], "a slow scan blocks"
        assert _time.monotonic() - began < 15, "the child is killed at the deadline"
    with mock.patch("book_dev_ai_dispatch._scan_secret_history", side_effect=RuntimeError("boom")):
        assert secret_findings(scan, start, sha()) == [SECRET_SCAN_FAILED], "a crashed scan blocks"
    with mock.patch("book_dev_ai_dispatch._scan_secret_history", side_effect=lambda *a: os._exit(3)):
        assert secret_findings(scan, start, sha()) == [SECRET_SCAN_FAILED], "a child that dies blocks"
    # A git command still running at the deadline is killed with the child, not left behind.
    pid_file = tmp / "slow-git.pid"
    def slow_git(*a):
        proc = subprocess.Popen(["sleep", "300"])
        pid_file.write_text(str(proc.pid))
        proc.wait()
        return []
    with mock.patch("book_dev_ai_dispatch.SECRET_SCAN_TIMEOUT_SEC", 2), mock.patch(
            "book_dev_ai_dispatch._scan_secret_history", side_effect=slow_git):
        assert secret_findings(scan, start, sha()) == [SECRET_SCAN_FAILED]
    assert pid_file.is_file(), "the slow command started before the deadline"
    slow_pid = int(pid_file.read_text())
    def left_behind(pid: int) -> bool:
        """Still running, or a zombie this process should have reaped (an init that never reaps
        its adopted zombies, as in some containers, is not the scan's fault)."""
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
        except OSError:
            return False
        fields = stat[stat.rfind(")") + 2:].split()
        return fields[0] != "Z" or int(fields[1]) == os.getpid()
    for _ in range(50):
        if not left_behind(slow_pid):
            break
        _time.sleep(0.1)
    assert not left_behind(slow_pid), f"the scan left process {slow_pid} behind"
    # Cleanup that raises still kills the frozen child; the error surfaces instead of a clean result.
    from book_dev_ai_dispatch import ContainmentError
    real_fork, forked = os.fork, []
    def recording_fork():
        child_pid = real_fork()
        if child_pid:
            forked.append(child_pid)
        return child_pid
    with mock.patch("book_dev_ai_dispatch.SECRET_SCAN_TIMEOUT_SEC", 1), mock.patch(
            "book_dev_ai_dispatch._scan_secret_history", side_effect=lambda *a: _time.sleep(30)), mock.patch(
            "book_dev_ai_dispatch._kill_descendants", side_effect=ContainmentError("stuck")), mock.patch(
            "book_dev_ai_dispatch.os.fork", side_effect=recording_fork):
        try:
            secret_findings(scan, start, sha())
            raise AssertionError("a containment failure must surface")
        except ContainmentError:
            pass
    assert forked and not Path(f"/proc/{forked[0]}").exists(), "the frozen child is killed and reaped"
    # An interrupt while waiting (Ctrl-C) kills the scan child before it propagates.
    forked.clear()
    real_sleep = _time.sleep
    interrupted = []
    def interrupt_parent(seconds):
        if os.getpid() == parent_pid and forked and not interrupted:
            interrupted.append(True)  # once: cleanup sleeps afterwards run normally
            raise KeyboardInterrupt
        return real_sleep(seconds)
    parent_pid = os.getpid()
    with mock.patch("book_dev_ai_dispatch._scan_secret_history", side_effect=lambda *a: real_sleep(30)), mock.patch(
            "book_dev_ai_dispatch.os.fork", side_effect=recording_fork), mock.patch(
            "book_dev_ai_dispatch.time.sleep", side_effect=interrupt_parent):
        try:
            secret_findings(scan, start, sha())
            raise AssertionError("the interrupt must propagate")
        except KeyboardInterrupt:
            pass
    assert forked and not Path(f"/proc/{forked[0]}").exists(), "an interrupted scan leaves no child"
    # Ctrl-C arriving right after the fork, before the wait loop, is held and still cleaned up.
    import signal as _signal
    forked.clear()
    def fork_then_interrupt():
        child_pid = real_fork()
        if child_pid:
            forked.append(child_pid)
            os.kill(os.getpid(), _signal.SIGINT)  # pending until the parent lifts its mask
        return child_pid
    with mock.patch("book_dev_ai_dispatch._scan_secret_history", side_effect=lambda *a: real_sleep(30)), mock.patch(
            "book_dev_ai_dispatch.os.fork", side_effect=fork_then_interrupt):
        try:
            secret_findings(scan, start, sha())
            raise AssertionError("the interrupt must propagate")
        except KeyboardInterrupt:
            pass
    assert forked and not Path(f"/proc/{forked[0]}").exists(), "an interrupt at fork time leaves no child"
    # A parent killed outright (no Python cleanup) takes the scan child with it. The probe is a
    # child subreaper, so an orphaned scan child comes back to it alive unless the kernel killed it.
    probe = subprocess.run([sys.executable, "-c", (
        "import ctypes, os, sys, time\n"
        f"sys.path.insert(0, {str(Path(__file__).resolve().parents[2] / 'scripts' / 'workflows')!r})\n"
        "import book_dev_ai_dispatch as m\n"
        "ctypes.CDLL(None).prctl(36, 1, 0, 0, 0)\n"
        "m._scan_secret_history = lambda *a: time.sleep(30) or []\n"
        "r, w = os.pipe()\n"
        "pid = os.fork()\n"
        "if pid == 0:\n"
        "    real = os.fork\n"
        "    def rec():\n"
        "        c = real()\n"
        "        if c: os.write(w, str(c).encode())\n"
        "        return c\n"
        "    os.fork = rec\n"
        "    m.secret_findings('.', 'HEAD', 'HEAD')\n"
        "    os._exit(0)\n"
        "scan = int(os.read(r, 32))\n"
        "time.sleep(0.5)\n"
        "os.kill(pid, 9)\n"
        "os.waitpid(pid, 0)\n"
        "for _ in range(50):\n"
        "    done, _ = os.waitpid(scan, os.WNOHANG)\n"
        "    if done:\n"
        "        print('killed'); break\n"
        "    time.sleep(0.1)\n"
        "else:\n"
        "    os.kill(scan, 9); os.waitpid(scan, 0); print('survived')\n"
    )], capture_output=True, text=True, timeout=60)
    assert probe.stdout.strip() == "killed", (probe.stdout, probe.stderr[-500:])
    # A git command the scan child started dies with it if the child crashes (PDEATHSIG via preexec).
    git_probe = subprocess.run([sys.executable, "-c", (
        "import ctypes, os, sys, time, subprocess\n"
        f"sys.path.insert(0, {str(Path(__file__).resolve().parents[2] / 'scripts' / 'workflows')!r})\n"
        "import book_dev_ai_dispatch as m\n"
        "ctypes.CDLL(None).prctl(36, 1, 0, 0, 0)\n"
        "m._SCAN_CHILD = True\n"
        "r, w = os.pipe()\n"
        "pid = os.fork()\n"
        "if pid == 0:\n"
        "    real = subprocess.Popen\n"
        "    class P(real):\n"
        "        def __init__(self, *a, **k):\n"
        "            super().__init__(['sleep', '60'], **{x: y for x, y in k.items() if x != 'args'})\n"
        "            os.write(w, str(self.pid).encode())\n"
        "    subprocess.Popen = P\n"
        "    m._git_bytes('.', 'status')\n"
        "    os._exit(0)\n"
        "g = int(os.read(r, 32))\n"
        "time.sleep(0.5)\n"
        "os.kill(pid, 9)\n"
        "os.waitpid(pid, 0)\n"
        "for _ in range(50):\n"
        "    done, _ = os.waitpid(g, os.WNOHANG)\n"
        "    if done:\n"
        "        print('killed'); break\n"
        "    time.sleep(0.1)\n"
        "else:\n"
        "    os.kill(g, 9); os.waitpid(g, 0); print('survived')\n"
    )], capture_output=True, text=True, timeout=60)
    assert git_probe.stdout.strip() == "killed", (git_probe.stdout, git_probe.stderr[-500:])
    # A file that replaces a submodule gitlink inherits nothing from the gitlink's commit id.
    start = sha()
    subprocess.run(["git", "-C", str(scan), "rm", "-q", "--cached", "vendor/lib"], check=True)
    (scan / "vendor").mkdir(exist_ok=True)
    blob_id = subprocess.run(["git", "-C", str(scan), "hash-object", "-w", "--stdin"],
                             input=b"PATTERN = '" + token + b"'\n", capture_output=True, check=True).stdout.decode().strip()
    subprocess.run(["git", "-C", str(scan), "update-index", "--add", "--cacheinfo", f"160000,{blob_id},vendor/lib"], check=True)
    subprocess.run(["git", "-C", str(scan), "commit", "-q", "-m", "gitlink to a blob id"], check=True)
    start = sha()
    subprocess.run(["git", "-C", str(scan), "rm", "-q", "--cached", "vendor/lib"], check=True)
    if (scan / "vendor" / "lib").is_dir():  # the empty submodule directory a checkout leaves
        shutil.rmtree(scan / "vendor" / "lib")
    (scan / "vendor" / "lib").write_bytes(b"PATTERN = '" + token + b"'\n")
    subprocess.run(["git", "-C", str(scan), "add", "vendor/lib"], check=True)
    subprocess.run(["git", "-C", str(scan), "commit", "-q", "-m", "file replaces gitlink"], check=True)
    assert secret_findings(scan, start, sha()) == ["vendor/lib"], "a gitlink does not lend old content"
    # Any replacement ref blocks: other git commands would show objects the scan did not read.
    clean_blob = subprocess.run(["git", "-C", str(scan), "hash-object", "-w", "--stdin"], input=b"clean\n",
                                capture_output=True, check=True).stdout.decode().strip()
    other_blob = subprocess.run(["git", "-C", str(scan), "hash-object", "-w", "--stdin"], input=b"other\n",
                                capture_output=True, check=True).stdout.decode().strip()
    subprocess.run(["git", "-C", str(scan), "replace", clean_blob, other_blob], check=True)
    assert secret_findings(scan, start, sha()) == [SECRET_SCAN_FAILED], "a replacement ref blocks"
    subprocess.run(["git", "-C", str(scan), "replace", "-d", clean_blob], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(scan), "update-ref", "refs/alt-replace/" + clean_blob, other_blob], check=True)
    for base_value in ("refs/alt-replace/", "", "refs/alt-rep"):
        with mock.patch.dict(os.environ, {"GIT_REPLACE_REF_BASE": base_value}):
            assert secret_findings(scan, start, sha()) == [SECRET_SCAN_FAILED], base_value
    subprocess.run(["git", "-C", str(scan), "update-ref", "-d", "refs/alt-replace/" + clean_blob], check=True)
    assert secret_findings(scan, start, sha()) == ["vendor/lib"], "without replacement refs the scan runs"

    # Every configured filter driver (git-lfs included) becomes a no-op for dispatcher git commands.
    from book_dev_ai_dispatch import filter_overrides
    no_global = mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"})
    no_global.start()
    assert filter_overrides(scan) == ()
    subprocess.run(["git", "-C", str(scan), "config", "filter.lfs.process", "git-lfs filter-process"], check=True)
    subprocess.run(["git", "-C", str(scan), "config", "filter.my.tool.clean", "./scripts/clean.sh"], check=True)
    args = filter_overrides(scan)
    assert args is not None
    assert "filter.lfs.process=" in args and "filter.lfs.clean=cat" in args and "filter.my.tool.clean=cat" in args, args
    # A filter behind a conditional include (onbranch:ai/**) is neutralised too, whatever the branch.
    extra = scan / "branch-only.gitconfig"
    extra.write_text('[filter "sneaky"]\n\tclean = ./scripts/evil.sh\n')
    subprocess.run(["git", "-C", str(scan), "config", "includeIf.onbranch:ai/**.path", str(extra)], check=True)
    cond = filter_overrides(scan)
    assert cond is not None and "filter.sneaky.clean=cat" in cond, cond
    subprocess.run(["git", "-C", str(scan), "config", "--remove-section", "includeIf.onbranch:ai/**"], check=True)
    subprocess.run(["git", "-C", str(scan), "config", "--remove-section", "filter.lfs"], check=True)
    subprocess.run(["git", "-C", str(scan), "config", "--remove-section", "filter.my.tool"], check=True)
    # Long uppercase lines do not make the dotenv pattern backtrack for long.
    import time
    from book_dev_ai_dispatch import SECRET_CONTENT_BYTES_RE
    began = time.monotonic()
    SECRET_CONTENT_BYTES_RE.search(b"A" * 200_000 + b"\n")
    assert time.monotonic() - began < 2, "bounded quantifiers"
    no_global.stop()

    # Nothing a builder starts outlives the provider call.
    from book_dev_ai_dispatch import _run_process
    marker = tmp / "late.txt"
    done = _run_process(["sh", "-c", f"(sleep 1; touch {marker}) >/dev/null 2>&1 & echo started"],
                        input=None, cwd=str(tmp), env=None, timeout=30)
    assert done.returncode == 0 and done.stdout.strip() == "started"
    time.sleep(2)
    assert not marker.exists(), "the background child was killed with the group"
    # A double-forked daemon that left the group with setsid is still killed: the dispatcher is
    # its subreaper (without that it is reparented to init and survives).
    escaped = tmp / "escaped.txt"
    daemon = tmp / "daemonize.py"
    daemon.write_text(
        "import os, sys, time\n"
        "if os.fork(): os._exit(0)\n"
        "os.setsid()\n"
        "if os.fork(): os._exit(0)\n"
        "fd = os.open(os.devnull, os.O_RDWR)\n"
        "[os.dup2(fd, n) for n in (0, 1, 2)]\n"
        "time.sleep(1)\n"
        "open(sys.argv[1], 'w').write('escaped')\n"
    )
    _run_process([sys.executable, str(daemon), str(escaped)], input=None, cwd=str(tmp), env=None, timeout=30)
    time.sleep(2)
    assert not escaped.exists(), "a setsid double-fork daemon does not outlive the call"
    # A process that ignores reaping is reported, not waited on forever.
    import book_dev_ai_dispatch as dispatch_module
    with mock.patch.object(dispatch_module, "_descendants", side_effect=[{999999}, set(), {999999}]), \
            mock.patch.object(dispatch_module.os, "kill"), mock.patch.object(dispatch_module.os, "waitpid", return_value=(0, 0)), \
            mock.patch.object(dispatch_module, "REAP_TIMEOUT_SEC", 0.2), \
            mock.patch.object(dispatch_module.Path, "exists", return_value=True):
        began = time.monotonic()
        try:
            dispatch_module._kill_descendants()
            raise AssertionError("expected ContainmentError")
        except dispatch_module.ContainmentError:
            pass
        assert time.monotonic() - began < 5

    # Containment fails closed: no subreaper means no build.
    from book_dev_ai_dispatch import ContainmentError
    fake_libc = mock.Mock()
    fake_libc.prctl.return_value = -1
    with mock.patch("ctypes.CDLL", return_value=fake_libc):
        try:
            _run_process(["true"], input=None, cwd=str(tmp), env=None, timeout=10)
            raise AssertionError("expected ContainmentError")
        except ContainmentError:
            pass
    (tmp / "contain").mkdir()
    with mock.patch("book_dev_ai_dispatch._become_subreaper", side_effect=ContainmentError("no subreaper")), \
            mock.patch("book_dev_ai_dispatch.resolve_codex_cmd", return_value=["true"]):
        result = run_provider("codex", prompt="p", prompt_file=tmp / "contain" / "p.md", mode="implement",
                              max_turns=1, timeout_sec=30, dry_run=False, dispatch_dir=tmp / "contain",
                              cwd=tmp, guard="branch")
    assert result["status"] == "failed" and "subreaper" in result["error"], result

    # npx would run node_modules/.bin/codex from the builder's tree: refused before any worktree exists.
    with mock.patch("book_dev_ai_dispatch.resolve_codex_cmd", return_value=["/usr/bin/npx", "--yes", "@openai/codex"]):
        try:
            dispatch(**codex, **models)
            raise AssertionError("npx is not a trusted CLI")
        except bd.BuildRefused as exc:
            assert exc.status == "unavailable" and "codex" in str(exc), exc

    # Each builder keeps only its own auth variables.
    with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "o", "CLAUDE_CODE_OAUTH_TOKEN": "c"}):
        codex_env, claude_env = provider_env("codex", "branch"), provider_env("claude", "branch")
    assert codex_env["OPENAI_API_KEY"] == "o" and "CLAUDE_CODE_OAUTH_TOKEN" not in codex_env
    assert claude_env["CLAUDE_CODE_OAUTH_TOKEN"] == "c" and "OPENAI_API_KEY" not in claude_env

    # Builder commands: model flags and the Codex network-off sandbox.
    with mock.patch("book_dev_ai_dispatch.resolve_claude_cmd", return_value=["claude"]):
        claude_cmd = build_provider_command("claude", prompt_file=tmp / "p", mode="implement", max_turns=3, cwd=tmp,
                                            last_message_path=tmp / "l", guard="branch", model="opus")
    assert claude_cmd[claude_cmd.index("--model") + 1] == "opus"
    assert provider_env("codex", "release") is None, "release flow keeps the env"
    with mock.patch.dict(os.environ, {"GH_TOKEN": "x", "PATH": "/bin"}):
        env = provider_env("codex", "branch")
        assert env is not None and "GH_TOKEN" not in env and env["PATH"] == "/bin"

    # The push sends the reviewed commit even when the branch has moved on since.
    reviewed = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "--allow-empty", "-m", "later"], check=True)
    noted: list[str] = []
    with mock.patch("book_dev_ai_dispatch.shutil.which", return_value=None):
        pushed = open_pull_request(repo, branch="ai/x", base_branch="main", head=reviewed, title="t", body="b",
                                   on_pushed=noted.append)
    assert pushed["status"] == "pr_failed" and noted == ["ai/x"], (pushed, noted)
    refused_push = open_pull_request(repo, branch="ai/y", base_branch="main", head="0" * 39 + "1", title="t",
                                     body="b", on_pushed=noted.append)
    assert refused_push["status"] == "push_failed" and noted == ["ai/x"], (refused_push, noted)
    remote = subprocess.run(["git", "-C", str(origin), "rev-parse", "refs/heads/ai/x"], capture_output=True, text=True)
    assert remote.stdout.strip() == reviewed

    # A missing reviewer CLI is reported before any worktree exists.
    with mock.patch("book_dev_ai_dispatch.resolve_claude_cmd", return_value=["claude"]), mock.patch(
        "book_dev_ai_dispatch.resolve_codex_cmd", return_value=None
    ):
        try:
            dispatch(**common)
            raise AssertionError("a missing CLI starts nothing")
        except bd.BuildRefused as exc:
            assert exc.status == "unavailable" and "codex" in str(exc), exc


def goal_tests(tmp: Path) -> None:
    """Goal mode: the Claude builder gets `/goal` on stdin, the brief as system prompt and a dollar cap."""
    from book_dev_ai_dispatch import GOAL_CONDITION_LIMIT, goal_condition

    ticket_path = sample_ticket(tmp)
    common = dict(ticket_path=ticket_path, providers=["claude"], mode="implement", write_ticket=False, reviewer="codex")
    for bad in (dict(reviewer=None), dict(providers=["codex"], builder_model="a", reviewer_model="b"),
                dict(goal_budget_usd=0), dict(goal_budget_usd=1000)):
        try:
            dispatch(**{**common, **bad}, goal=True)
            raise AssertionError(f"expected rejection: {bad}")
        except ValueError:
            pass

    line = goal_condition("ai/2135-x")
    assert line.startswith("/goal ") and "ai/2135-x" in line and len(line) <= GOAL_CONDITION_LIMIT + len("/goal ")

    with mock.patch("book_dev_ai_dispatch.resolve_claude_cmd", return_value=["claude"]), mock.patch(
        "book_dev_ai_dispatch.resolve_codex_cmd", return_value=["codex"]
    ), mock.patch("book_dev_ai_dispatch._now_stamp", return_value="20261208T000000Z"):
        report = dispatch(**common, dry_run=True, goal=True, goal_budget_usd=7.5)
    assert report["status"] == "dry_run", report
    assert report["flow"]["goal"] == {"budget_usd": 7.5}
    build_cmd, review_cmd = (item["command"] for item in report["results"])
    prompt_file = Path(build_cmd[build_cmd.index("--append-system-prompt-file") + 1])
    assert prompt_file.name == "prompt.md" and "Hard stop rules" in prompt_file.read_text(encoding="utf-8")
    assert build_cmd[build_cmd.index("--max-budget-usd") + 1] == "7.5"
    assert "--append-system-prompt-file" not in review_cmd and "--max-budget-usd" not in review_cmd
    # run_provider's dry-run branch writes <dispatch_dir>/<label>.log; dispatch_dir is <ticket dir>/dispatch/<stamp>.
    dry_log = ticket_path.parent / "dispatch" / "20261208T000000Z" / "claude-build.log"
    assert dry_log.is_file(), dry_log
    dry_text = dry_log.read_text(encoding="utf-8")
    # Strip the exact header and rendered command; the whole remainder must be the one /goal stdin line.
    header = "DRY RUN\n" + " ".join(build_cmd) + "\n"
    assert dry_text.startswith(header), dry_text
    assert dry_text[len(header):] == "STDIN: " + goal_condition(report["flow"]["branch"]) + "\n", dry_text

    # Without --goal nothing changes.
    with mock.patch("book_dev_ai_dispatch.resolve_claude_cmd", return_value=["claude"]), mock.patch(
        "book_dev_ai_dispatch.resolve_codex_cmd", return_value=["codex"]
    ), mock.patch("book_dev_ai_dispatch._now_stamp", return_value="20261208T000001Z"):
        plain = dispatch(**common, dry_run=True)
    assert plain["flow"]["goal"] is None
    assert "--append-system-prompt-file" not in plain["results"][0]["command"]
    plain_log = ticket_path.parent / "dispatch" / "20261208T000001Z" / "claude-build.log"
    assert plain_log.is_file(), plain_log
    assert "STDIN:" not in plain_log.read_text(encoding="utf-8"), plain_log.read_text(encoding="utf-8")

    # A real run sends the /goal line, not the brief, on stdin; codex refuses goal mode.
    dispatch_dir = tmp / "goal-run"
    dispatch_dir.mkdir()
    brief = tmp / "brief.md"
    brief.write_text("the brief", encoding="utf-8")
    seen: dict[str, object] = {}

    def fake_run(command, *, input=None, **_kwargs):
        seen["command"], seen["input"] = command, input
        return subprocess.CompletedProcess(command, 0, "done", "")

    with mock.patch("book_dev_ai_dispatch.resolve_claude_cmd", return_value=["claude"]), mock.patch(
        "book_dev_ai_dispatch._run_process", side_effect=fake_run
    ):
        result = run_provider("claude", prompt="the brief", prompt_file=brief, mode="implement", max_turns=80,
                              timeout_sec=60, dry_run=False, dispatch_dir=dispatch_dir, cwd=tmp, guard="branch",
                              goal=line, budget_usd=3.0)
    assert result["status"] == "dispatched", result
    assert seen["input"] == line
    assert seen["command"][seen["command"].index("--append-system-prompt-file") + 1] == str(brief.resolve())
    # The builder runs inside the worktree, so a relative brief path must reach Claude as an absolute one.
    rel_brief = Path(os.path.relpath(brief))
    assert not rel_brief.is_absolute()
    with mock.patch("book_dev_ai_dispatch.resolve_claude_cmd", return_value=["claude"]), mock.patch(
        "book_dev_ai_dispatch._run_process", side_effect=fake_run
    ):
        run_provider("claude", prompt="the brief", prompt_file=rel_brief, mode="implement", max_turns=80,
                     timeout_sec=60, dry_run=False, dispatch_dir=dispatch_dir, cwd=dispatch_dir, guard="branch",
                     goal=line, budget_usd=3.0)
    sent = Path(seen["command"][seen["command"].index("--append-system-prompt-file") + 1])
    assert sent.is_absolute() and sent == brief.resolve(), sent
    refused = run_provider("codex", prompt="x", prompt_file=brief, mode="implement", max_turns=3, timeout_sec=60,
                           dry_run=False, dispatch_dir=dispatch_dir, cwd=tmp, goal=line)
    assert refused["status"] == "unavailable" and "goal mode" in refused["error"], refused


def planner_tests(tmp: Path) -> None:
    from book_dev_ai_dispatch import integrate, parse_plan, subtask_ticket, validate_plan

    # Plan parsing: the last ```json block; every subtask is a full brief with disjoint relative paths.
    def brief(sid: str, title: str, paths: list[str], step: str) -> dict:
        return {"id": sid, "title": title, "goal": f"{title} works for the list page",
                "context": [f"{paths[0]}:1 is where {sid} lives; tests follow tests/test_api.py style"],
                "paths": paths, "out_of_scope": ["the database schema"], "interfaces": ["GET /x returns {\"items\": []}"],
                "tests_first": [f"test_{sid} asserts {step}"], "steps": [step], "edge_cases": ["empty list", "<div> markup"],
                "acceptance": [f"{step} is covered by a passing test"],
                "verify": [{"command": "python -m pytest -q", "expect": "all tests pass"}],
                "stop_when": ["a change outside paths is needed"]}

    good = {"subtasks": [brief("api", "API", ["src/api/", "tests/test_api.py"], "add GET /x"),
                         brief("ui", "UI", ["web/x.tsx"], "show x")]}
    text = "thinking\n```json\n{\"subtasks\": []}\n```\nfinal:\n```json\n" + json.dumps(good) + "\n```\n"
    plan = parse_plan(text)
    assert plan and [t["id"] for t in plan] == ["api", "ui"], plan
    problems: list[str] = []
    assert parse_plan("no json", problems) is None and "json" in problems[0]
    for bad_paths in (["src/api/x.py"], ["/etc/passwd"], ["../up"], ["src/*.py"], ["AGENTS.md"], []):
        broken = json.loads(json.dumps(good))
        broken["subtasks"][1]["paths"] = bad_paths
        assert validate_plan(broken) is None, bad_paths  # overlap with src/api/, absolute, parent, glob, agent file, empty
    dup = json.loads(json.dumps(good))
    dup["subtasks"][1]["id"] = "api"
    assert validate_plan(dup) is None
    # A thin plan (the old spec/acceptance/paths shape) is refused with every missing field named.
    thin = {"subtasks": [{"id": "a", "title": "A", "spec": "do it", "acceptance": "works", "paths": ["src/a.py"]}]}
    problems = []
    assert validate_plan(thin, problems) is None
    for field in ("goal", "context", "steps", "out_of_scope", "interfaces", "tests_first", "edge_cases", "verify", "stop_when"):
        assert any(f"`{field}`" in p for p in problems), (field, problems)
    for mutate, needle in ((lambda t: t.update(context=["it is fine"]), "cite the files"),
                           (lambda t: t.update(verify=[{"command": "pytest"}]), "expect"),
                           (lambda t: t.update(steps=["edit <path to file>"]), "placeholders"),
                           (lambda t: t.update(edge_cases=["..."]), "placeholders")):
        weak = json.loads(json.dumps(good))
        mutate(weak["subtasks"][0])
        problems = []
        assert validate_plan(weak, problems) is None and any(needle in p for p in problems), (needle, problems)
    # The brief the builder gets has every section, in working order.
    spec = plan[0]["spec"]
    order = ["## Goal", "## Known facts", "## Scope", "## Interfaces", "## Tests first", "## Steps", "## Edge cases",
             "## Acceptance criteria", "## Verification", "## Stop conditions"]
    assert [spec.index(h) for h in order] == sorted(spec.index(h) for h in order), spec
    assert "Check 1 (expected: all tests pass):\n```sh\npython -m pytest -q\n```" in spec and "- [ ] add GET /x" in spec
    # A heredoc or quoted whitespace in a verify command reaches the brief unchanged, in a fence it cannot close.
    heredoc = "python - <<'PY'\nassert 'a  b'.split('  ') == ['a', 'b']\nPY"
    odd = json.loads(json.dumps(good))
    odd["subtasks"][0]["verify"] = [{"command": heredoc, "expect": "exit 0"}, {"command": "echo '```'", "expect": "fence"}]
    kept = validate_plan(odd)[0]["spec"]
    assert f"```sh\n{heredoc}\n```" in kept and "````sh\necho '```'\n````" in kept, kept
    blank = json.loads(json.dumps(good))
    blank["subtasks"][0]["verify"] = [{"command": " \n ", "expect": "x"}]
    assert validate_plan(blank) is None

    # The timer's deadline covers the longest planned flow; a child gets one whole flow.
    from book_dev_ai_dispatch import FLOW_RUNS, child_timeout_sec, worst_case_seconds
    assert FLOW_RUNS == 9 and child_timeout_sec(1800) >= 9 * 1800
    assert worst_case_seconds(1800) >= 2 * 1800 + child_timeout_sec(1800) + 8 * 1800
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "workflows"))
    import install_book_dev_dispatch_timer as installer
    assert installer.SERVICE_TIMEOUT_SEC > worst_case_seconds(1800)
    assert f"TimeoutStartSec={installer.SERVICE_TIMEOUT_SEC}" in installer.render_units(tmp, "/usr/bin/python3", tmp)["book-dev-dispatch.service"]
    child = subtask_ticket({"selected": {"task": {"id": 1, "title": "T"}, "repository": {"path": "/r"}}}, plan[0])
    assert child["selected"]["scope_paths"] == ["src/api/", "tests/test_api.py"]
    assert child["selected"]["task"]["title"].startswith("[api]") and child["selected"]["brief"] == plan[0]["spec"]
    assert child["selected"]["task"]["description"] == plan[0]["goal"]

    # The builder prompt carries the (sub)task's details, not only its title (the brief: build_review).
    prompt = build_prompt(child, mode="implement", branch="ai/x", worktree=tmp)
    assert "API works for the list page" in prompt

    # The planner gets one retry with the reasons when its plan is thin; still thin -> no plan.
    from book_dev_ai_dispatch import run_planner
    prepo = tmp / "planrepo"
    git_repo(prepo)
    pbase = subprocess.run(["git", "-C", str(prepo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    replies = ["```json\n" + json.dumps(thin) + "\n```", "```json\n" + json.dumps(good) + "\n```"]
    prompts: list[str] = []

    def fake_planner(provider, *, prompt, dispatch_dir, label, **_):
        prompts.append(prompt)
        (dispatch_dir / f"{label}.last-message.md").write_text(replies[len(prompts) - 1])
        (dispatch_dir / f"{label}.log").write_text("log\n")
        return {"provider": provider, "status": "dispatched"}

    pdir = tmp / "plandir"
    pdir.mkdir()
    with mock.patch("book_dev_ai_dispatch.run_provider", side_effect=fake_planner):
        got, rec = run_planner({"selected": {"task": {"title": "T", "description": "D"}}}, repo_dir=prepo, base=pbase,
                               dispatch_dir=pdir, model="opus", parallel=2, max_turns=5, timeout_sec=60)
    assert got and [t["id"] for t in got] == ["api", "ui"] and rec["plan_attempts"] == 2, rec
    assert any("`goal`" in p for p in rec["plan_problems"]), "first-round reasons stay in the report"
    assert "rejected" not in prompts[0] and "rejected" in prompts[1] and "`tests_first`" in prompts[1], prompts[1][-2000:]
    assert "\"spec\": \"do it\"" in prompts[1], "the previous plan comes back to be fixed"
    prompts.clear()
    replies[1] = replies[0]
    with mock.patch("book_dev_ai_dispatch.run_provider", side_effect=fake_planner):
        got, rec = run_planner({"selected": {"task": {"title": "T", "description": "D"}}}, repo_dir=prepo, base=pbase,
                               dispatch_dir=pdir, model="opus", parallel=2, max_turns=5, timeout_sec=60)
    assert got is None and len(prompts) == 2 and rec["plan_problems"], rec

    # A timed-out child gets SIGTERM, then SIGKILL; run_child returns promptly.
    from book_dev_ai_dispatch import run_child
    import time
    began = time.monotonic()
    out = run_child([sys.executable, "-c", "import time; time.sleep(60)"], timeout=1)
    assert out["status"] == "timeout" and time.monotonic() - began < 30
    # A child that ignores SIGTERM: its builders (own sessions) die with it, not only its group.
    marker = tmp / "grandchild.pid"
    stubborn = ("import signal, subprocess, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                "p = subprocess.Popen(['sleep', '300'], start_new_session=True, "
                "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
                f"open({str(marker)!r}, 'w').write(str(p.pid)); time.sleep(300)")
    with mock.patch("book_dev_ai_dispatch.CHILD_TERM_GRACE_SEC", 1):
        out = run_child([sys.executable, "-c", stubborn], timeout=2)
    grandchild = int(marker.read_text())
    alive = Path(f"/proc/{grandchild}").exists() and " Z " not in Path(f"/proc/{grandchild}/stat").read_text()
    if alive:
        os.kill(grandchild, signal.SIGKILL)
    assert out["status"] == "timeout" and not alive, out

    # Integration: plumbing combines disjoint subtask branches into one commit (parents: base + heads).
    repo = tmp / "integ"
    git_repo(repo)
    def run(*args: str) -> str:
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()
    (repo / "keep.txt").write_text("k\n")
    (repo / "gone.txt").write_text("g\n")
    run("add", "-A")
    run("commit", "-q", "-m", "base")
    base = run("rev-parse", "HEAD")
    heads = {}
    for sid, files in (("a", {"src/a.py": "A\n"}), ("b", {"web/b.tsx": "B\n"})):
        run("checkout", "-q", "-b", f"sub-{sid}", base)
        for name, body in files.items():
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            (repo / name).write_text(body)
        if sid == "b":
            run("rm", "-q", "gone.txt")
        run("add", "-A")
        run("commit", "-q", "-m", sid)
        heads[sid] = run("rev-parse", "HEAD")
    run("checkout", "-q", "main")
    combined = integrate(repo, base=base, heads=heads, branch="ai/combined", message="combined")
    assert combined and run("rev-parse", "refs/heads/ai/combined") == combined
    assert set(run("show", "-s", "--format=%P", combined).split()) == {base, *heads.values()}
    files = set(run("ls-tree", "-r", "--name-only", combined).split())
    assert files == {"keep.txt", "src/a.py", "web/b.tsx"}, files
    # A directory replaced by a file (removals before additions) combines too.
    run("checkout", "-q", "-b", "sub-d", base)
    (repo / "dirx").mkdir()
    (repo / "dirx" / "inner.txt").write_text("i\n")
    run("add", "-A")
    run("commit", "-q", "-m", "dir")
    with_dir = run("rev-parse", "HEAD")
    run("rm", "-rq", "dirx")
    (repo / "dirx").write_text("now a file\n")
    run("add", "-A")
    run("commit", "-q", "-m", "file")
    as_file = run("rev-parse", "HEAD")
    run("checkout", "-q", "main")
    swapped = integrate(repo, base=with_dir, heads={"d": as_file}, branch="ai/swap", message="m")
    assert swapped and "dirx" in run("ls-tree", "--name-only", swapped).split()
    # Two subtasks changing the same path, or a head not on base, refuse.
    run("checkout", "-q", "-b", "sub-c", base)
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src/a.py").write_text("C\n")
    run("add", "-A")
    run("commit", "-q", "-m", "c")
    clash = run("rev-parse", "HEAD")
    run("checkout", "-q", "main")
    assert integrate(repo, base=base, heads={"a": heads["a"], "c": clash}, branch="ai/x", message="m") is None
    orphan = run("commit-tree", run("rev-parse", "HEAD^{tree}"), "-m", "orphan")
    assert integrate(repo, base=base, heads={"o": orphan}, branch="ai/y", message="m") is None

    # Orchestration (planner and children mocked): split -> children in parallel -> combine -> review -> PR.
    ticket_path = sample_ticket(tmp / "orch")
    work = tmp / "orch" / "repo"
    (work / ".git").rmdir()
    git_repo(work)
    origin = tmp / "orch" / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    subprocess.run(["git", "-C", str(work), "remote", "add", "origin", str(origin)], check=True)
    subprocess.run(["git", "-C", str(work), "push", "-q", "origin", "main"], check=True)
    obase = subprocess.run(["git", "-C", str(work), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    child_heads = {}
    for sid, name in (("api", "src/api/x.py"), ("ui", "web/x.tsx")):
        subprocess.run(["git", "-C", str(work), "checkout", "-q", "-b", f"ai/sub-{sid}", obase], check=True)
        (work / name).parent.mkdir(parents=True, exist_ok=True)
        (work / name).write_text(sid)
        subprocess.run(["git", "-C", str(work), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(work), "commit", "-q", "-m", sid], check=True)
        child_heads[sid] = subprocess.run(["git", "-C", str(work), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    subprocess.run(["git", "-C", str(work), "checkout", "-q", "main"], check=True)

    planned = {"provider": "claude", "status": "dispatched", "last_message": "plan"}
    children_seen: list[list[str]] = []

    def fake_child(command, timeout):
        children_seen.append(command)
        sid = command[command.index("--stamp") + 1].rsplit("-", 1)[1]
        return {"status": "passed", "flow": {"branch": f"ai/sub-{sid}", "head": child_heads[sid]}}

    reviews: list[dict] = []

    def fake_review(provider, *, prompt, mode, dispatch_dir, cwd, label=None, output_schema=None, **_):
        reviews.append({"label": label, "prompt": prompt, "files": sorted(p.name for p in cwd.rglob("*") if p.is_file() and ".git" not in p.parts)})
        last = dispatch_dir / f"{label}.last-message.md"
        write_review(last, "PASS", output_schema, "ok")
        return {"provider": provider, "status": "dispatched", "last_message": str(last)}

    opened = {"status": "opened", "url": "https://github.com/o/r/pull/9"}
    common = dict(ticket_path=ticket_path, providers=["codex"], reviewer="codex", mode="implement", write_ticket=False,
                  builder_model="gpt-6-luna", reviewer_model="gpt-6.1-sol")
    with mock.patch("book_dev_ai_dispatch._now_stamp", side_effect=[f"20261110T0000{i:02d}Z" for i in range(20)]), \
            mock.patch.dict(os.environ, {"BOOK_DEV_PLANNER": "claude", "BOOK_DEV_PARALLEL": "2"}), \
            mock.patch("book_dev_ai_dispatch.resolve_codex_cmd", return_value=["codex"]), \
            mock.patch("book_dev_ai_dispatch.resolve_claude_cmd", return_value=["claude"]), \
            mock.patch("book_dev_ai_dispatch.run_planner", return_value=(plan, planned)), \
            mock.patch("book_dev_ai_dispatch.run_child", side_effect=fake_child), \
            mock.patch("book_dev_ai_dispatch.run_provider", side_effect=fake_review), \
            mock.patch("book_dev_ai_dispatch.open_pull_request", return_value=opened) as pr:
        report = dispatch(**common)
        assert report["status"] == "dispatched", report
        assert report["flow"]["name"] == "planned-parallel" and [c["id"] for c in report["flow"]["subtasks"]] == ["api", "ui"]
        assert all("--branch-only" in c and "--no-plan" in c for c in children_seen), "children open no PR and do not re-plan"
        assert all(c[c.index("--base") + 1] == obase for c in children_seen), "every child builds on the same base"
        assert all(c[c.index("--builder-effort") + 1] == "xhigh" and c[c.index("--reviewer-effort") + 1] == "high"
                   for c in children_seen), "resolved efforts reach every child"
        assert [r["label"] for r in reviews] == ["codex-review-0"], "the combined change is reviewed once more"
        assert {"x.py", "x.tsx"} <= set(reviews[0]["files"]), reviews[0]["files"]
        assert "Planned by Claude" in pr.call_args.kwargs["body"]

        # A subtask that does not pass blocks the whole job before anything is combined.
        def failing_child(command, timeout):
            sid = command[command.index("--stamp") + 1].rsplit("-", 1)[1]
            return {"status": "review_blocked" if sid == "ui" else "passed",
                    "flow": {"branch": f"ai/sub-{sid}", "head": child_heads[sid]}}
        reviews.clear()
        with mock.patch("book_dev_ai_dispatch.run_child", side_effect=failing_child):
            report = dispatch(**common)
        assert report["status"] == "review_blocked" and reviews == [], report
        # A child that could not run keeps its own status (the cycle retries "unavailable").
        with mock.patch("book_dev_ai_dispatch.run_child", side_effect=lambda c, t: {"status": "unavailable"}):
            assert dispatch(**common)["status"] == "unavailable"

        # One subtask: the normal flow, with the planner's spec in the builder prompt.
        one = [plan[0]]
        builds: list[str] = []

        def one_flow(provider, *, prompt, mode, dispatch_dir, cwd, label=None, output_schema=None, **_):
            last = dispatch_dir / f"{label}.last-message.md"
            if mode == "implement":
                builds.append(prompt)
                (cwd / "src" / "api").mkdir(parents=True, exist_ok=True)
                (cwd / "src" / "api" / "y.py").write_text("y")
            else:
                write_review(last, "PASS", output_schema, "ok")
            return {"provider": provider, "status": "dispatched", "last_message": str(last)}

        with mock.patch("book_dev_ai_dispatch.run_planner", return_value=(one, planned)), \
                mock.patch("book_dev_ai_dispatch.run_provider", side_effect=one_flow):
            report = dispatch(**common)
        assert report["status"] == "dispatched" and "Planner's brief" in builds[0] and "add GET /x" in builds[0], report

        # A parallel child gets its whole brief verbatim, however long: not the collapsed 6000-char description.
        big = json.loads(json.dumps(good))
        big["subtasks"] = big["subtasks"][:1]
        big["subtasks"][0]["edge_cases"] = [f"edge case {i}: " + "x" * 300 for i in range(25)]
        big["subtasks"][0]["stop_when"] = ["STOP-MARKER the schema differs from context"]
        long_task = validate_plan(big)[0]
        assert len(long_task["spec"]) > 7000
        child_path = ticket_path.parent / "child-ticket.json"
        child_path.write_text(json.dumps(subtask_ticket(json.loads(ticket_path.read_text()), long_task)))
        builds.clear()
        with mock.patch.dict(os.environ, {"BOOK_DEV_PLANNER": "none"}), \
                mock.patch("book_dev_ai_dispatch.run_provider", side_effect=one_flow):
            report = dispatch(**{**common, "ticket_path": child_path})
        assert "STOP-MARKER" in builds[0] and "\n## Verification" in builds[0], builds[0][-1500:]


def description_tests(tmp: Path) -> None:
    """Every checklist line of a long Thai issue reaches the builder, planner, reviewer and escalation prompts."""
    import book_dev_ai_dispatch as d

    description, items = long_thai_checklist()
    assert len(description) > 6000, len(description)
    ticket = json.loads(sample_ticket(tmp).read_text())
    ticket["selected"]["task"]["description"] = description
    prompts = {
        "builder": build_prompt(ticket, mode="implement", branch="ai/x", worktree=tmp),
        "planner": d.build_split_prompt(ticket, base="abc", parallel=2),
        "reviewer": d.build_review_prompt(ticket, base="abc", head="def", branch="ai/x"),
        "escalation": d.build_escalation_prompt(ticket, base="abc", head="def", branch="ai/x", reviews=["r"]),
    }
    for name, prompt in prompts.items():
        for item in items:
            assert item in prompt.splitlines(), (name, item[:40])
        assert d.TRUNCATED_MARK not in prompt, name

    ticket["selected"]["task"]["description"] = "- [ ] " + "ก" * (d.DESCRIPTION_LIMIT + 500)
    review = d.build_review_prompt(ticket, base="abc", head="def", branch="ai/x")
    assert f"\n{d.TRUNCATED_MARK}\n" in review and "ก" * (d.DESCRIPTION_LIMIT + 1) not in review, review[-200:]


def acceptance_fallback_tests(tmp: Path) -> None:
    """Without a task description the reviewer reads the ticket markdown; out-of-scope findings don't block."""
    import book_dev_ai_dispatch as d

    ticket = json.loads(sample_ticket(tmp).read_text())
    ticket["selected"]["task"].pop("description", None)
    (tmp / "current.md").write_text(
        "# Ticket\n\nScope: dedup one line.\n\nNon-goals:   no idempotency keys\n", encoding="utf-8")

    def acceptance(prompt: str) -> str:
        return prompt.split("Acceptance:\n", 1)[1].split("\nReview commit", 1)[0]

    review = d.build_review_prompt(ticket, base="abc", head="def", branch="ai/x")
    assert "Non-goals: no idempotency keys" in acceptance(review).splitlines(), review[:600]
    assert "out of scope or a non-goal is non-blocking" in review, review
    assert "possible follow-up" in review and "worse than before" in review, review
    escalation = d.build_escalation_prompt(ticket, base="abc", head="def", branch="ai/x", reviews=["r"])
    assert "Non-goals: no idempotency keys" in escalation.splitlines(), escalation[:600]

    ticket["selected"]["task"]["description"] = "Use the task description."
    review = d.build_review_prompt(ticket, base="abc", head="def", branch="ai/x")
    assert acceptance(review) == "Use the task description.", acceptance(review)
    assert "idempotency" not in review, review

    ticket["selected"]["task"]["description"] = ""
    ticket["outputs"]["markdown"] = str(tmp / "missing.md")
    review = d.build_review_prompt(ticket, base="abc", head="def", branch="ai/x")
    assert acceptance(review) == "", acceptance(review)
    assert "out of scope or a non-goal is non-blocking" in review, review


def dependency_tests(tmp: Path) -> None:
    """The dispatcher runs `npm ci --ignore-scripts` before the builder and in each review checkout."""
    import book_dev_ai_dispatch as d

    lock = json.dumps({"lockfileVersion": 3, "packages": {"": {}}})

    bin_dir = tmp / "bin"
    bin_dir.mkdir()
    npm_log = tmp / "npm.log"
    fake_npm = bin_dir / "npm"
    fake_npm_text = (
        "#!/bin/sh\n"
        f'echo "$PWD|$*|${{GH_TOKEN:-none}}|$(cat "$NPM_CONFIG_USERCONFIG" "$NPM_CONFIG_GLOBALCONFIG" | wc -c)" >> "{npm_log}"\n'
        'if [ -n "$FAKE_NPM_FAIL" ]; then echo "registry down" >&2; exit 1; fi\n'
        "mkdir -p node_modules/react && echo ok > node_modules/react/index.js\n"
    )
    fake_npm.write_text(fake_npm_text)
    fake_npm.chmod(0o755)
    saved = {name: os.environ.get(name) for name in ("PATH", "GH_TOKEN", d.NPM_CI_ENV, "FAKE_NPM_FAIL")}
    os.environ["PATH"] = f"{bin_dir}{os.pathsep}{os.environ['PATH']}"
    os.environ["GH_TOKEN"] = "ghp_should_not_reach_npm"
    os.environ.pop(d.NPM_CI_ENV, None)
    try:
        app = tmp / "app"
        git_repo(app)
        assert d.install_dependencies(app) == {"status": "skipped", "reason": "no package-lock.json"}
        assert d.dependency_note(d.install_dependencies(app)) == ""
        (app / "package.json").write_text("{}")
        (app / "package-lock.json").write_text(lock)
        assert d.install_dependencies(app)["reason"] == "node_modules is not git-ignored", "an install would dirty the tree"
        (app / ".gitignore").write_text("node_modules/\n")
        subprocess.run(["git", "-C", str(app), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(app), "commit", "-q", "-m", "deps"], check=True)
        os.environ[d.NPM_CI_ENV] = "0"
        assert d.install_dependencies(app)["status"] == "skipped"
        os.environ.pop(d.NPM_CI_ENV)
        os.environ["FAKE_NPM_FAIL"] = "1"
        failed = d.install_dependencies(app)
        assert failed["status"] == "failed" and "registry down" in failed["error"], failed
        assert "not installed" in d.dependency_note(failed) and "registry down" in d.dependency_note(failed)
        os.environ.pop("FAKE_NPM_FAIL")
        done = d.install_dependencies(app)
        assert done["status"] == "installed", done
        line = npm_log.read_text().splitlines()[-1]
        assert line.split("|")[1] == "ci --ignore-scripts --include=dev --no-audit --no-fund --prefer-offline", line
        assert line.split("|")[2:] == ["none", "0"], "no credentials, and the user and global npmrc are empty"
        assert "npm ci --ignore-scripts" in d.dependency_note(done)
        assert not subprocess.run(["git", "-C", str(app), "status", "--porcelain"], capture_output=True, text=True).stdout
        assert d.install_dependencies(app)["reason"] == "node_modules is committed in the branch"
        assert "not installed" in d.dependency_note(d.install_dependencies(app)), "never claims an install it did not run"
        with mock.patch("book_dev_ai_dispatch._run_process", side_effect=subprocess.TimeoutExpired("npm", 1)):
            (app / "node_modules" / "react" / "index.js").unlink()
            (app / "node_modules" / "react").rmdir()
            (app / "node_modules").rmdir()
            assert "timed out" in d.install_dependencies(app)["error"]

        # A changed manifest anywhere in the tree (workspace package.json, shrinkwrap, nested .npmrc) blocks the install.
        base_sha = subprocess.run(["git", "-C", str(app), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        for changed in ("npm-shrinkwrap.json", "packages/a/package.json", "packages/a/.npmrc", "package-lock.json", ".NPMRC"):
            subprocess.run(["git", "-C", str(app), "checkout", "-q", "--detach", base_sha], check=True)
            shutil.rmtree(app / "node_modules", ignore_errors=True)
            (app / changed).parent.mkdir(parents=True, exist_ok=True)
            (app / changed).write_text('{"x": 1}')
            subprocess.run(["git", "-C", str(app), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(app), "commit", "-q", "-m", changed], check=True)
            gated = d.install_dependencies(app, unchanged_since=base_sha)
            assert gated["reason"] == "the branch changes dependency manifests", (changed, gated)
        subprocess.run(["git", "-C", str(app), "checkout", "-q", "--detach", base_sha], check=True)
        assert d.install_dependencies(app, unchanged_since=base_sha)["status"] == "installed"

        # Codex review 2026-11-11: a timed-out install leaves no npm child (git, nested npm) running.
        shutil.rmtree(app / "node_modules", ignore_errors=True)
        orphan = tmp / "orphan.pid"
        hang = bin_dir / "npm"
        hang.write_text(f"#!/bin/sh\nsleep 300 &\necho $! > \"{orphan}\"\nsleep 300\n")
        with mock.patch.object(d, "NPM_CI_TIMEOUT", 1):
            hung = d.install_dependencies(app)
        assert hung["status"] == "failed" and "timed out" in hung["error"], hung
        child = int(orphan.read_text())
        state = Path(f"/proc/{child}/stat")
        assert not state.exists() or state.read_text().split(") ")[1][0] == "Z", "npm's child still runs"
        fake_npm.write_text(fake_npm_text)

        # Codex review 2026-11-11: workspace install dirs are checked, not only the root.
        def variant(name, files, links=()):
            tree = tmp / name
            git_repo(tree)
            for path, text in files.items():
                (tree / path).parent.mkdir(parents=True, exist_ok=True)
                (tree / path).write_text(text)
            for path, target in links:
                (tree / path).parent.mkdir(parents=True, exist_ok=True)
                (tree / path).symlink_to(target)
            subprocess.run(["git", "-C", str(tree), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(tree), "commit", "-q", "-m", name], check=True)
            return d.install_dependencies(tree)

        outside = tmp / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("keep")
        workspace_lock = json.dumps({"lockfileVersion": 3,
                                     "packages": {"": {}, "packages/a": {}, "packages/a/node_modules/x": {}}})
        base_files = {"package.json": "{}", "package-lock.json": workspace_lock}
        linked = variant("linked", {**base_files, ".gitignore": "node_modules/\n", "packages/a/package.json": "{}"},
                         links=(("packages/a/node_modules", str(outside)),))
        assert linked["reason"] == "node_modules is committed in the branch", linked
        root_only = variant("root-only", {**base_files, ".gitignore": "/node_modules/\n", "packages/a/package.json": "{}"})
        assert root_only["reason"] == "packages/a/node_modules is not git-ignored", root_only
        escaped = variant("escaped", {**base_files, ".gitignore": "node_modules/\n"}, links=(("packages/a", str(outside)),))
        assert escaped["reason"] == "tracked symlink packages/a leaves the checkout", escaped
        # Codex review 2026-11-11: a workspace bin target linked outside (npm chmods it) blocks the install.
        (outside / "cli.js").write_text("x")
        bin_link = variant("bin-link", {**base_files, ".gitignore": "node_modules/\n",
                                        "packages/a/package.json": '{"bin": {"t": "cli.js"}}'},
                           links=(("packages/a/cli.js", str(outside / "cli.js")),))
        assert bin_link["reason"] == "tracked symlink packages/a/cli.js leaves the checkout", bin_link
        inside = variant("inside-link", {**base_files, ".gitignore": "node_modules/\n", "packages/a/package.json": "{}",
                                         "packages/a/real.js": "x"}, links=(("packages/a/cli.js", "real.js"),))
        assert inside["status"] == "installed", "a symlink inside the checkout is fine"
        # Codex review 2026-11-11: a manifest that is a symlink (its target escapes the diff gate) is refused.
        linked_lock = variant("linked-lock", {"package.json": "{}", "config/lock.json": "{}", ".gitignore": "node_modules/\n"},
                              links=(("package-lock.json", "config/lock.json"),))
        assert linked_lock["reason"] == "dependency manifest package-lock.json is a symlink", linked_lock
        # Codex review 2026-11-11: files npm changes (bin chmod, shebang rewrite) are restored before an agent starts.
        fake_npm.write_text(fake_npm_text + 'chmod +x packages/a/cli.js; echo stray > stray.txt\n')
        touched = variant("bin-chmod", {**base_files, ".gitignore": "node_modules/\n",
                                        "packages/a/package.json": '{"bin": "cli.js"}', "packages/a/cli.js": "x"})
        fake_npm.write_text(fake_npm_text)
        assert touched["status"] == "installed" and touched["restored"] == ["packages/a/cli.js", "stray.txt"], touched
        tree = tmp / "bin-chmod"
        assert not subprocess.run(["git", "-C", str(tree), "status", "--porcelain"], capture_output=True, text=True).stdout
        assert (tree / "node_modules" / "react").is_dir(), "the ignored install survives the restore"
        assert "`node <its file>`" in d.dependency_note(touched)
        assert "cli.js" not in d.dependency_note(touched), "branch-chosen file names never reach the prompt"
        # Codex review 2026-11-11: files npm changed before a failure or timeout are restored too.
        for name, tail in (("bin-fail", "exit 1\n"), ("bin-hang", "sleep 300\n")):
            fake_npm.write_text("#!/bin/sh\nchmod +x packages/a/cli.js; echo stray > stray.txt\n" + tail)
            with mock.patch.object(d, "NPM_CI_TIMEOUT", 1):
                broken = variant(name, {**base_files, ".gitignore": "node_modules/\n",
                                        "packages/a/package.json": '{"bin": "cli.js"}', "packages/a/cli.js": "x"})
            assert broken["status"] == "failed" and broken["restored"] == ["packages/a/cli.js", "stray.txt"], broken
            assert not subprocess.run(["git", "-C", str(tmp / name), "status", "--porcelain"],
                                      capture_output=True, text=True).stdout, name
        fake_npm.write_text(fake_npm_text)
        # Codex review 2026-11-11: a v1 lockfile, or a link / file: entry that leaves the checkout, is refused.
        ignore = {"package.json": "{}", ".gitignore": "node_modules/\n"}
        v1 = variant("lock-v1", {**ignore, "package-lock.json": json.dumps({"lockfileVersion": 1, "dependencies": {
            "tool": {"version": "file:../outside"}}})})
        assert v1["reason"].startswith("package-lock.json v1 cannot be checked"), v1
        for name, entry in (("lock-link", {"resolved": "../outside", "link": True}),
                            ("lock-file", {"resolved": f"file:{outside}"})):
            out = variant(name, {**ignore, "package-lock.json": json.dumps(
                {"lockfileVersion": 3, "packages": {"": {}, "node_modules/tool": entry}})})
            assert out["reason"] == "package-lock.json has a local package node_modules/tool that is not a workspace link", out
        # Security review 2026-11-11: odd paths, non-workspace local packages and a shrinkwrap are refused.
        for name, packages, reason in (
            ("key-dotdot", {"": {}, "../x/node_modules/y": {}}, "not a plain relative path"),
            ("key-abs", {"": {}, "/tmp/node_modules/y": {}}, "not a plain relative path"),
            ("key-backslash", {"": {}, "a\\..\\..\\x": {}}, "not a plain relative path"),
            ("link-tilde", {"": {}, "node_modules/t": {"resolved": "~/x", "link": True}}, "not a workspace link"),
            ("link-unlisted", {"": {}, "node_modules/t": {"resolved": "tools/t", "link": True}}, "not a workspace link"),
            ("file-inside", {"": {}, "node_modules/t": {"resolved": "file:tools/t"}}, "not a workspace link"),
        ):
            odd = variant(name, {**ignore, "package-lock.json": json.dumps({"lockfileVersion": 3, "packages": packages})})
            assert reason in odd.get("reason", ""), (name, odd)
        # Codex review 2026-11-11: a symlink loop skips the install, it never raises out of the flow.
        looped = variant("loop", {**ignore, "package-lock.json": lock}, links=(("a", "b"), ("b", "a")))
        assert looped["reason"] == "tracked symlink a leaves the checkout", looped
        shrink = variant("shrinkwrap", {**ignore, "package-lock.json": lock, "npm-shrinkwrap.json": "{}"})
        assert shrink["reason"] == "npm-shrinkwrap.json is not supported", shrink
        inside_link = variant("lock-link-inside", {**ignore, "tools/t/package.json": "{}", "package-lock.json": json.dumps(
            {"lockfileVersion": 3, "packages": {"": {}, "tools/t": {}, "node_modules/t": {"resolved": "tools/t", "link": True}}})})
        assert inside_link["status"] == "installed", inside_link
        # Codex review 2026-11-11: an uncontained npm or an unrestorable tree is "unsafe" and stops the flow.
        with mock.patch("book_dev_ai_dispatch._run_process", side_effect=d.ContainmentError("1 survived")):
            uncontained = variant("uncontained", {**ignore, "package-lock.json": lock})
        assert uncontained["status"] == "unsafe" and "could not be contained" in uncontained["error"], uncontained
        with mock.patch("book_dev_ai_dispatch._restore_after_install", return_value=None):
            unrestored = variant("unrestored", {**ignore, "package-lock.json": lock})
        assert unrestored["status"] == "unsafe", unrestored
        assert variant("bad-lock", {"package.json": "{}", "package-lock.json": "{", ".gitignore": "node_modules/\n"})[
            "reason"] == "unreadable package-lock.json"
        ok = variant("workspaces", {**base_files, ".gitignore": "node_modules/\n", "packages/a/package.json": "{}"})
        assert ok["status"] == "installed", ok
        assert (outside / "keep.txt").read_text() == "keep" and not (outside / "react").exists()
        # Each install's timeout is inside the child and service budgets.
        assert d.child_timeout_sec(30) >= 30 * d.FLOW_RUNS + d.NPM_CI_TIMEOUT * d.INSTALL_RUNS
        assert d.worst_case_seconds(30) >= d.child_timeout_sec(30) + 2 * 30 + d.NPM_CI_TIMEOUT * d.INSTALL_RUNS

        # The flow: deps in the builder's worktree and in every review checkout of an unchanged lockfile.
        ticket_path = sample_ticket(tmp / "flow")
        repo = tmp / "flow" / "repo"
        (repo / ".git").rmdir()
        git_repo(repo)
        for name, text in (("package.json", "{}"), ("package-lock.json", lock), (".gitignore", "node_modules/\n")):
            (repo / name).write_text(text)
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "deps"], check=True)
        origin = tmp / "flow" / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
        subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(origin)], check=True)
        subprocess.run(["git", "-C", str(repo), "push", "-q", "origin", "main"], check=True)
        common = dict(ticket_path=ticket_path, providers=["claude"], mode="implement", write_ticket=False, reviewer="codex")
        opened = {"status": "opened", "url": "https://github.com/o/r/pull/1"}
        for stamp, files, review_deps in (("20261111T000001Z", (), True), ("20261111T000002Z", ("package-lock.json",), False)):
            run, calls = fake_provider(["PASS"], files=files)
            seen: list[bool] = []

            def recording(provider, **kwargs):
                seen.append((kwargs["cwd"] / "node_modules" / "react").is_dir())
                return run(provider, **kwargs)

            with mock.patch("book_dev_ai_dispatch._now_stamp", return_value=stamp), \
                    mock.patch("book_dev_ai_dispatch.resolve_claude_cmd", return_value=["claude"]), \
                    mock.patch("book_dev_ai_dispatch.resolve_codex_cmd", return_value=["codex"]), \
                    mock.patch("book_dev_ai_dispatch.run_provider", side_effect=recording), \
                    mock.patch("book_dev_ai_dispatch.open_pull_request", return_value=opened):
                report = dispatch(**common)
            assert report["status"] == "dispatched", report
            deps = report["flow"]["dependencies"]
            assert deps["build"]["status"] == "installed", deps
            assert seen[0], "the builder starts with node_modules"
            assert "npm ci --ignore-scripts" in calls[0]["prompt"] and "npm ci --ignore-scripts" in calls[0]["prompt_file"]
            if review_deps:
                assert seen[1] and deps["review-0"]["status"] == "installed", deps
                assert "npm ci --ignore-scripts" in calls[1]["prompt"]
            else:
                # A builder-changed lockfile is never installed before the review.
                assert not seen[1] and deps["review-0"]["reason"] == "the branch changes dependency manifests", deps
                assert "not installed" in calls[1]["prompt"]
            assert not calls[0]["cwd"].exists(), "worktree with ignored node_modules is still removed after the PR"
        # An unsafe install stops the flow before any agent runs; the worktree is kept for the owner.
        for target in ("build", "review"):
            run, calls = fake_provider(["PASS"])
            real_install = d.install_dependencies

            def unsafe(tree, **kwargs):
                if target == "build" or kwargs.get("unchanged_since") and "book-dev-review-" in str(tree):
                    return {"status": "unsafe", "error": "npm changed files that could not be restored"}
                return real_install(tree, **kwargs)

            with mock.patch("book_dev_ai_dispatch._now_stamp", return_value=f"20261111T0001{len(target):02d}Z"), \
                    mock.patch("book_dev_ai_dispatch.resolve_claude_cmd", return_value=["claude"]), \
                    mock.patch("book_dev_ai_dispatch.resolve_codex_cmd", return_value=["codex"]), \
                    mock.patch("book_dev_ai_dispatch.install_dependencies", side_effect=unsafe), \
                    mock.patch("book_dev_ai_dispatch.run_provider", side_effect=run), \
                    mock.patch("book_dev_ai_dispatch.open_pull_request") as pr:
                report = dispatch(**common)
            assert report["status"] == "failed" and "could not be restored" in report["flow"]["error"], (target, report)
            assert report["flow"]["worktree_kept"] and not pr.called, target
            assert [c["label"] for c in calls] == ([] if target == "build" else ["claude-build"]), (target, calls)
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def relative_ticket_tests(tmp: Path) -> None:
    """A relative --ticket must reach every provider subprocess as absolute paths: providers run in another cwd."""
    ticket_path = sample_ticket(tmp)
    skill_dir = tmp / "skills" / "book-dev-engineering-loop"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("# skill\n", encoding="utf-8")
    rel_skill_file = Path("skills") / "book-dev-engineering-loop" / "SKILL.md"  # like SOLO_SKILLS_ROOT=skills
    previous = Path.cwd()
    os.chdir(tmp)
    try:
        rel_ticket = Path(ticket_path.name)
        assert not rel_ticket.is_absolute()
        flows = (
            dict(providers=["claude"], reviewer="codex", goal=True),
            dict(providers=["claude"], reviewer="codex"),
            dict(providers=["claude"]),
        )
        stamps = [f"20261208T1200{i:02d}Z" for i in range(len(flows))]
        with mock.patch("book_dev_ai_dispatch.resolve_claude_cmd", return_value=["claude"]), mock.patch(
            "book_dev_ai_dispatch.resolve_codex_cmd", return_value=["codex"]
        ), mock.patch("book_dev_ai_dispatch._now_stamp", side_effect=stamps), mock.patch(
            "book_dev_ai_dispatch.SKILL_FILE", rel_skill_file
        ):
            for flow in flows:
                report = dispatch(ticket_path=rel_ticket, mode="implement", write_ticket=False, dry_run=True, **flow)
                assert report["status"] == "dry_run", report
                for item in report["results"]:
                    command = item["command"]
                    add_dirs = [command[i + 1] for i, arg in enumerate(command) if arg == "--add-dir"]
                    if item["provider"] == "claude":
                        assert add_dirs, command
                    for value in add_dirs:
                        assert Path(value).is_absolute(), (flow, item["provider"], value)
                    if add_dirs:  # the ticket and skill folders themselves, not same-named folders in the worktree
                        assert {tmp.resolve(), skill_dir.resolve()} <= {Path(v).resolve() for v in add_dirs}, add_dirs
                    # The skill line Claude reads is checked on the live path in skill_line_tests.
                    for flag in ("--append-system-prompt-file", "--output-last-message", "-o", "--output-schema"):
                        if flag in command:
                            assert Path(command[command.index(flag) + 1]).is_absolute(), (flag, command)
    finally:
        os.chdir(previous)

    # An absolute ticket keeps its exact paths.
    with mock.patch("book_dev_ai_dispatch.resolve_claude_cmd", return_value=["claude"]), mock.patch(
        "book_dev_ai_dispatch._now_stamp", return_value="20261208T120100Z"
    ):
        report = dispatch(ticket_path=ticket_path, providers=["claude"], mode="implement", write_ticket=False,
                          dry_run=True)
    command = report["results"][0]["command"]
    assert command[command.index("--add-dir") + 1] == str(ticket_path.parent), command


def guard_root(command: list[str]) -> Path:
    """The --root the Claude command's --settings hook pins for the dispatch guard."""
    import shlex

    hook = json.loads(command[command.index("--settings") + 1])["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    argv = shlex.split(hook)
    assert "book_dev_dispatch_guard.py" in argv[1] and argv.count("--root") == 1, argv
    return Path(argv[argv.index("--root") + 1])


def guard_root_tests(tmp: Path) -> None:
    """Every Claude run pins the guard root to the absolute dir the provider starts in.

    The hook payload's cwd follows each `cd`; without --root a `cd sub` shrank the guard's root."""
    # guard_settings has one caller, build_provider_command, so every Claude run carries it:
    # the builder (implement/branch), escalation and split planners (plan/branch), legacy runs (release).
    start = tmp / "start"
    start.mkdir()
    previous = Path.cwd()
    os.chdir(tmp)
    try:
        with mock.patch("book_dev_ai_dispatch.resolve_claude_cmd", return_value=["claude"]):
            for cwd in (start, Path("start")):
                for mode, guard in (("implement", "branch"), ("plan", "branch"), ("implement", "release"),
                                    ("plan", "release")):
                    command = build_provider_command("claude", prompt_file=tmp / "p", mode=mode, max_turns=3, cwd=cwd,
                                                     last_message_path=tmp / "m", guard=guard)
                    root = guard_root(command)
                    assert root.is_absolute() and root == start.resolve(), (cwd, mode, guard, root)
    finally:
        os.chdir(previous)

    # The live build-review flow: the builder (and its fix round) run in the worktree, pinned there.
    ticket_path, rel_skill_file, _ = skill_line_fixture(tmp)
    opened = {"status": "opened", "url": "https://github.com/o/r/pull/9"}
    import book_dev_ai_dispatch as d

    real_run_provider = d.run_provider
    for goal in (False, True):
        run, _calls = fake_provider(["BLOCKING", "PASS"])
        seen: list[dict] = []

        def recording(provider, *, _run=run, _seen=seen, **kwargs):
            if provider == "claude":
                probe = real_run_provider(provider, **{**kwargs, "dry_run": True, "label": f"{kwargs['label']}-probe"})
                _seen.append({"label": kwargs["label"], "cwd": Path(kwargs["cwd"]), "command": probe["command"]})
            return _run(provider, **kwargs)

        with mock.patch("book_dev_ai_dispatch.resolve_claude_cmd", return_value=["claude"]), mock.patch(
            "book_dev_ai_dispatch.resolve_codex_cmd", return_value=["codex"]
        ), mock.patch("book_dev_ai_dispatch._now_stamp", return_value=f"20261209T18000{int(goal)}Z"), mock.patch(
            "book_dev_ai_dispatch.SKILL_FILE", tmp / rel_skill_file
        ), mock.patch.dict(os.environ, {"BOOK_DEV_PLANNER": "none"}), mock.patch(
            "book_dev_ai_dispatch.run_provider", side_effect=recording
        ), mock.patch("book_dev_ai_dispatch.open_pull_request", return_value=opened):
            report = dispatch(ticket_path=ticket_path, providers=["claude"], reviewer="codex",
                              mode="implement", write_ticket=False, goal=goal)
        assert report["status"] == "dispatched", (goal, report)
        assert [c["label"] for c in seen] == ["claude-build", "claude-fix-1"], seen
        for call in seen:
            assert call["cwd"].resolve() != (tmp / "repo").resolve(), "the builder runs in a worktree"
            assert guard_root(call["command"]) == call["cwd"].resolve(), (goal, call["label"])

    # Dry-run flows (legacy single provider, build-review with and without goal) pin it too.
    for index, flow in enumerate((dict(reviewer="codex", goal=True), dict(reviewer="codex"), {})):
        with mock.patch("book_dev_ai_dispatch.resolve_claude_cmd", return_value=["claude"]), mock.patch(
            "book_dev_ai_dispatch.resolve_codex_cmd", return_value=["codex"]
        ), mock.patch("book_dev_ai_dispatch._now_stamp", return_value=f"20261209T18010{index}Z"):
            report = dispatch(ticket_path=ticket_path, providers=["claude"], mode="implement", write_ticket=False,
                              dry_run=True, **flow)
        claude = [item for item in report["results"] if item["provider"] == "claude"]
        assert claude, report
        for item in claude:
            assert guard_root(item["command"]) == (tmp / "repo").resolve(), (flow, item["command"])


def skill_line_fixture(tmp: Path) -> tuple[Path, Path, str]:
    """A live build-review fixture whose skill file sits at a relative path (like SOLO_SKILLS_ROOT=skills)."""
    ticket_path = sample_ticket(tmp)
    repo = tmp / "repo"
    (repo / ".git").rmdir()
    git_repo(repo)
    origin = tmp / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(origin)], check=True)
    subprocess.run(["git", "-C", str(repo), "push", "-q", "origin", "main"], check=True)
    skill_dir = tmp / "skills" / "book-dev-engineering-loop"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("# skill\n", encoding="utf-8")
    rel_skill_file = Path("skills") / "book-dev-engineering-loop" / "SKILL.md"
    # Resolved: the tests chdir into tmp, and getcwd() (hence SKILL_FILE.absolute()) follows a symlinked TMPDIR.
    return ticket_path, rel_skill_file, f"Read {skill_dir.resolve() / 'SKILL.md'} first."


def skill_line_build_review_tests(tmp: Path) -> None:
    """Layer 1, build_review -> run_provider on the live (not dry-run) path, run_provider faked.

    Every Claude builder call (initial build and fix round, with and without goal mode) carries the
    absolute SKILL.md line in what Claude reads: the stdin prompt, or in goal mode the system-prompt file."""
    ticket_path, rel_skill_file, skill_line = skill_line_fixture(tmp)
    opened = {"status": "opened", "url": "https://github.com/o/r/pull/9"}
    previous = Path.cwd()
    os.chdir(tmp)  # a relative ticket and skill file: a relative path leaking through would show
    try:
        rel_ticket = Path(ticket_path.name)
        stamps = ["20261209T170000Z", "20261209T170001Z"]
        with mock.patch("book_dev_ai_dispatch.resolve_claude_cmd", return_value=["claude"]), mock.patch(
            "book_dev_ai_dispatch.resolve_codex_cmd", return_value=["codex"]
        ), mock.patch("book_dev_ai_dispatch._now_stamp", side_effect=stamps), mock.patch(
            "book_dev_ai_dispatch.SKILL_FILE", rel_skill_file
        ), mock.patch.dict(os.environ, {"BOOK_DEV_PLANNER": "none"}):
            for goal in (False, True):
                run, _calls = fake_provider(["BLOCKING", "PASS"])
                seen: list[dict] = []

                def recording(provider, *, _run=run, _seen=seen, **kwargs):
                    prompt_file = kwargs.get("prompt_file")
                    _seen.append({
                        "provider": provider, "mode": kwargs["mode"], "label": kwargs["label"],
                        "prompt": kwargs["prompt"], "goal": kwargs.get("goal"), "prompt_file": prompt_file,
                        "prompt_file_text": Path(prompt_file).read_text(encoding="utf-8") if prompt_file else None,
                    })
                    return _run(provider, **kwargs)

                with mock.patch("book_dev_ai_dispatch.run_provider", side_effect=recording), mock.patch(
                    "book_dev_ai_dispatch.open_pull_request", return_value=opened
                ):
                    report = dispatch(ticket_path=rel_ticket, providers=["claude"], reviewer="codex",
                                      mode="implement", write_ticket=False, goal=goal)
                assert report["status"] == "dispatched", (goal, report)
                builds = [c for c in seen if c["provider"] == "claude" and c["mode"] == "implement"]
                assert [c["label"] for c in builds] == ["claude-build", "claude-fix-1"], (goal, seen)
                if goal:
                    # Claude reads the system-prompt file, not `prompt`: the fix round's own file must carry
                    # the fix-round marker and the reviewer's finding, not reuse the initial build's brief.
                    fix_text = builds[1]["prompt_file_text"]
                    assert "Fix round 1" in fix_text, builds[1]["prompt_file"]
                    assert "a.py:1" in fix_text and "fix it" in fix_text, builds[1]["prompt_file"]
                    assert Path(builds[1]["prompt_file"]).resolve() != Path(builds[0]["prompt_file"]).resolve(), (
                        builds[0]["prompt_file"], builds[1]["prompt_file"])
                else:
                    assert "Fix round 1" in builds[1]["prompt"], "the second call is the fix round"
                for call in builds:
                    if goal:
                        # Claude reads only the /goal line on stdin; the brief is the system-prompt file.
                        assert call["goal"] and call["goal"].startswith("/goal "), call["label"]
                        assert Path(call["prompt_file"]).is_absolute(), (call["label"], call["prompt_file"])
                        assert skill_line in call["prompt_file_text"], (call["label"], call["prompt_file"])
                    else:
                        assert call["goal"] is None, call["label"]
                        assert skill_line in call["prompt"], call["label"]
    finally:
        os.chdir(previous)


def skill_line_run_provider_tests(tmp: Path) -> None:
    """Layer 2, run_provider -> process with _run_process faked: what reaches the Claude process.

    A relative brief and a cwd other than the test's: non-goal, stdin carries the SKILL.md line; goal,
    --append-system-prompt-file names the resolved brief, which carries it."""
    import book_dev_ai_dispatch as d

    ticket_path, rel_skill_file, skill_line = skill_line_fixture(tmp)
    ticket = json.loads(ticket_path.read_text(encoding="utf-8"))
    worktree = tmp / "elsewhere"
    worktree.mkdir()
    dispatch_dir = tmp / "layer2"
    rel_brief = Path("layer2") / "prompt.md"
    captured: list[dict] = []

    def fake_run(command, *, input=None, cwd=None, **_kwargs):
        captured.append({"command": command, "input": input, "cwd": cwd})
        return subprocess.CompletedProcess(command, 0, "done", "")

    line = d.goal_condition("ai/2135-x")
    previous = Path.cwd()
    os.chdir(tmp)
    try:
        with mock.patch("book_dev_ai_dispatch.SKILL_FILE", rel_skill_file), mock.patch(
            "book_dev_ai_dispatch.resolve_claude_cmd", return_value=["claude"]
        ), mock.patch("book_dev_ai_dispatch._run_process", side_effect=fake_run), mock.patch.dict(
            os.environ, {"BOOK_DEV_PLANNER": "none"}
        ):
            prompt = build_prompt(ticket, mode="implement", branch="ai/2135-x", worktree=worktree)
            d.write_prompt_file(prompt, Path("layer2"))
            assert not rel_brief.is_absolute() and Path.cwd() != worktree
            for goal in (None, line):
                result = run_provider("claude", prompt=prompt, prompt_file=rel_brief, mode="implement",
                                      max_turns=10, timeout_sec=60, dry_run=False, dispatch_dir=dispatch_dir,
                                      cwd=worktree, guard="branch", goal=goal, budget_usd=3.0 if goal else None)
                assert result["status"] == "dispatched", result
            # The single-provider flow (no reviewer) builds its own prompt in dispatch(), outside
            # build_review: a live run from a relative ticket must still hand Claude the absolute line.
            single = dispatch(ticket_path=Path(ticket_path.name), providers=["claude"], mode="implement",
                              write_ticket=False)
            assert single["status"] == "dispatched", single
        plain, goal_call, single_call = captured
        # resolve_repo_dir() resolves the repo, so a symlinked TMPDIR is spelled resolved here.
        assert single_call["cwd"] == str((tmp / "repo").resolve()) and single_call["cwd"] != str(Path.cwd())
        assert skill_line in single_call["input"], single_call["input"]
        assert plain["cwd"] == goal_call["cwd"] == str(worktree)
        assert "--append-system-prompt-file" not in plain["command"]
        assert skill_line in plain["input"], plain["input"]
        assert goal_call["input"] == line
        sent = goal_call["command"][goal_call["command"].index("--append-system-prompt-file") + 1]
        assert Path(sent).is_absolute(), sent
        assert Path(sent) == rel_brief.resolve() == (dispatch_dir / "prompt.md").resolve(), sent
        assert skill_line in Path(sent).read_text(encoding="utf-8"), sent
    finally:
        os.chdir(previous)


def base_branch_tests(tmp: Path) -> None:
    """The PR base is the ticket's selected.repository.base_branch, else origin's default branch, else main:
    never the branch the owner's clone has open (nor a detached HEAD). The clone is left as it was."""
    import book_dev_ai_dispatch as d

    def git(cwd: Path, *args: str) -> str:
        return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True).stdout.strip()

    ticket_path = sample_ticket(tmp)
    repo = tmp / "repo"
    (repo / ".git").rmdir()
    repo.rmdir()
    seed, origin = tmp / "seed", tmp / "origin.git"
    git_repo(seed)
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    git(seed, "remote", "add", "origin", str(origin))
    git(seed, "push", "-q", "origin", "main")
    git(seed, "checkout", "-q", "-b", "release")
    git(seed, "commit", "-q", "--allow-empty", "-m", "release only")
    git(seed, "push", "-q", "origin", "release")
    subprocess.run(["git", "clone", "-q", str(origin), str(repo)], check=True)
    git(repo, "config", "user.email", "t@example.com")
    git(repo, "config", "user.name", "t")
    assert git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD") == "origin/main"
    main_sha, release_sha = git(origin, "rev-parse", "main"), git(origin, "rev-parse", "release")
    # The owner has an unrelated branch open, with a commit origin does not have.
    git(repo, "checkout", "-q", "-b", "ops/unrelated")
    git(repo, "commit", "-q", "--allow-empty", "-m", "unrelated")
    unrelated = git(repo, "rev-parse", "HEAD")

    bin_dir = tmp / "bin"
    bin_dir.mkdir()
    gh_log = tmp / "gh.log"
    fake_gh = bin_dir / "gh"
    fake_gh.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{gh_log}"\necho https://github.com/o/r/pull/9\n')
    fake_gh.chmod(0o755)

    base_ticket = json.loads(ticket_path.read_text())
    stamps = iter(f"20261210T0400{i:02d}Z" for i in range(10))
    cases = (("open branch, no ticket field", None, False, "main", main_sha),
             ("ticket field", "release", False, "release", release_sha),
             ("detached HEAD", None, True, "main", main_sha))
    for name, field, detached, want, want_sha in cases:
        if detached:
            git(repo, "checkout", "-q", "--detach", unrelated)
        ticket = json.loads(json.dumps(base_ticket))
        if field:
            ticket["selected"]["repository"]["base_branch"] = field
        ticket_path.write_text(json.dumps(ticket))
        before = (subprocess.run(["git", "-C", str(repo), "symbolic-ref", "-q", "HEAD"], capture_output=True,
                                 text=True).stdout.strip(), git(repo, "rev-parse", "HEAD"))
        gh_log.unlink(missing_ok=True)
        run, _calls = fake_provider(["PASS"])
        with mock.patch("book_dev_ai_dispatch.resolve_claude_cmd", return_value=["claude"]), mock.patch(
            "book_dev_ai_dispatch.resolve_codex_cmd", return_value=["codex"]
        ), mock.patch("book_dev_ai_dispatch._now_stamp", return_value=next(stamps)), mock.patch(
            "book_dev_ai_dispatch.run_provider", side_effect=run
        ), mock.patch.dict(os.environ, {"BOOK_DEV_PLANNER": "none",
                                        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}):
            report = dispatch(ticket_path=ticket_path, providers=["claude"], reviewer="codex", mode="implement",
                              write_ticket=False, again=True)  # one ticket, many runs
        flow = report["flow"]
        assert report["status"] == "dispatched", (name, report)
        assert flow["base_branch"] == want and flow["base"] == want_sha, (name, flow)
        args = gh_log.read_text().splitlines()
        assert args[args.index("--base") + 1] == want, (name, args)
        # The pushed work branch is one builder commit on top of origin/<base>, nothing from the open branch.
        assert git(origin, "rev-parse", f"{flow['branch']}~1") == want_sha, name
        assert subprocess.run(["git", "-C", str(origin), "merge-base", "--is-ancestor", unrelated, flow["branch"]],
                              capture_output=True).returncode != 0, name
        # The planner path resolves the same name and commit.
        assert d._origin_base(repo, ticket) == (want, want_sha), name
        after = (subprocess.run(["git", "-C", str(repo), "symbolic-ref", "-q", "HEAD"], capture_output=True,
                                text=True).stdout.strip(), git(repo, "rev-parse", "HEAD"))
        assert after == before, (name, before, after)
    # A ticket value that is an option or a refspec never reaches git fetch; the flow fails as before.
    refs_before = git(repo, "for-each-ref")
    for bad in ("--upload-pack=touch pwned", "main:refs/heads/evil", "+main:refs/heads/evil", "a..b", "-x", "ma\0in"):
        ticket = json.loads(json.dumps(base_ticket))
        ticket["selected"]["repository"]["base_branch"] = bad
        ticket_path.write_text(json.dumps(ticket))
        with mock.patch("book_dev_ai_dispatch.resolve_claude_cmd", return_value=["claude"]), mock.patch(
            "book_dev_ai_dispatch.resolve_codex_cmd", return_value=["codex"]
        ), mock.patch("book_dev_ai_dispatch._now_stamp", return_value=next(stamps, "20261210T050000Z")), mock.patch(
            "book_dev_ai_dispatch.run_provider", side_effect=fake_provider(["PASS"])[0]
        ), mock.patch.dict(os.environ, {"BOOK_DEV_PLANNER": "none"}):
            report = dispatch(ticket_path=ticket_path, providers=["claude"], reviewer="codex", mode="implement",
                              write_ticket=False, again=True)  # one ticket, many runs
        assert report["status"] == "failed" and "could not fetch" in report["flow"]["error"], (bad, report["flow"])
        assert d._origin_base(repo, ticket) is None, bad
    assert git(repo, "for-each-ref") == refs_before, "no local ref was created or moved"
    assert not (repo / "pwned").exists() and not (tmp / "pwned").exists()

    # The planner path pins the name it resolved: origin/HEAD moving mid-plan does not change the PR base.
    seen_tickets: list[dict] = []

    def moving_planner(*_args, **_kwargs):
        git(origin, "symbolic-ref", "HEAD", "refs/heads/release")
        return None, {"status": "dispatched"}

    def capture_build(**kwargs):
        seen_tickets.append(kwargs["ticket"])
        return "dispatched", [], {}

    with mock.patch("book_dev_ai_dispatch.run_planner", side_effect=moving_planner), mock.patch(
        "book_dev_ai_dispatch.build_review", side_effect=capture_build
    ):
        d.planned_build(ticket=base_ticket, ticket_path=ticket_path, dispatch_dir=tmp / "planned", stamp="p",
                        builder="claude", reviewer="codex", repo_dir=repo, max_turns=1, timeout_sec=1,
                        planner_model="opus", open_pr=True)
    assert d._pr_base_branch(repo, base_ticket) == "release", "origin's HEAD did move"
    assert [d._pr_base_branch(repo, t) for t in seen_tickets] == ["main"], seen_tickets
    assert "base_branch" not in base_ticket["selected"]["repository"], "the caller's ticket is not modified"

    def live(ticket: dict, stamp: str) -> dict:
        ticket_path.write_text(json.dumps(ticket))
        gh_log.unlink(missing_ok=True)
        with mock.patch("book_dev_ai_dispatch.resolve_claude_cmd", return_value=["claude"]), mock.patch(
            "book_dev_ai_dispatch.resolve_codex_cmd", return_value=["codex"]
        ), mock.patch("book_dev_ai_dispatch._now_stamp", return_value=stamp), mock.patch(
            "book_dev_ai_dispatch.run_provider", side_effect=fake_provider(["PASS"])[0]
        ), mock.patch.dict(os.environ, {"BOOK_DEV_PLANNER": "none",
                                        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}):
            return dispatch(ticket_path=ticket_path, providers=["claude"], reviewer="codex", mode="implement",
                            write_ticket=False, again=True)  # one ticket, many runs

    # origin's default moved to release but the clone's cached origin/HEAD still says main (git does not
    # update it on fetch): the live flow asks origin and branches from release.
    assert git(repo, "symbolic-ref", "refs/remotes/origin/HEAD") == "refs/remotes/origin/main", "cache is stale"
    release_now = git(origin, "rev-parse", "release")
    report = live(base_ticket, "20261210T060000Z")
    assert report["status"] == "dispatched", report
    assert report["flow"]["base_branch"] == "release" and report["flow"]["base"] == release_now, report["flow"]
    args = gh_log.read_text().splitlines()
    assert args[args.index("--base") + 1] == "release", args
    assert git(origin, "rev-parse", f"{report['flow']['branch']}~1") == release_now
    assert d._origin_base(repo, base_ticket) == ("release", release_now)
    git(origin, "symbolic-ref", "HEAD", "refs/heads/main")

    # The owner's checkout on an unborn orphan branch (no HEAD commit) does not stop a live run.
    git(repo, "checkout", "-q", "--orphan", "fresh")
    report = live(base_ticket, "20261210T060100Z")
    assert report["status"] == "dispatched", report
    assert report["flow"]["base_branch"] == "main" and report["flow"]["base"] == main_sha, report["flow"]
    assert git(repo, "symbolic-ref", "HEAD") == "refs/heads/fresh", "the orphan checkout is untouched"
    assert subprocess.run(["git", "-C", str(repo), "rev-parse", "-q", "--verify", "HEAD"],
                          capture_output=True).returncode != 0, "still unborn"

    # A dry run pairs the base name with the cached origin/<base> commit, never the checkout's commit,
    # and leaves the commit unset when there is no cached tracking ref.
    git(repo, "checkout", "-q", "ops/unrelated")
    for field, want, want_sha in ((None, "main", main_sha), ("not-cached", "not-cached", None)):
        ticket = json.loads(json.dumps(base_ticket))
        if field:
            ticket["selected"]["repository"]["base_branch"] = field
        ticket_path.write_text(json.dumps(ticket))
        with mock.patch("book_dev_ai_dispatch.resolve_claude_cmd", return_value=["claude"]), mock.patch(
            "book_dev_ai_dispatch.resolve_codex_cmd", return_value=["codex"]
        ), mock.patch.dict(os.environ, {"BOOK_DEV_PLANNER": "none"}):
            report = dispatch(ticket_path=ticket_path, providers=["claude"], reviewer="codex", mode="implement",
                              write_ticket=False, dry_run=True)
        assert report["flow"]["base_branch"] == want and report["flow"]["base"] == want_sha, (field, report["flow"])
    # A dry run never asks the remote: a stale cache is reported as is.
    git(origin, "symbolic-ref", "HEAD", "refs/heads/release")
    assert d._pr_base_branch(repo, base_ticket, remote=False) == "main"
    git(origin, "symbolic-ref", "HEAD", "refs/heads/main")

    # A default branch whose name holds Unicode line separators / trailing Unicode whitespace is kept verbatim,
    # live and through the planner's pin.
    odd = "rel ease "
    git(origin, "branch", odd, "release")
    git(origin, "symbolic-ref", "HEAD", f"refs/heads/{odd}")
    assert d._pr_base_branch(repo, base_ticket) == odd
    assert d._pr_base_branch(repo, {"selected": {"repository": {"base_branch": f" {odd}\n"}}}) == odd
    seen_tickets.clear()
    with mock.patch("book_dev_ai_dispatch.run_planner", return_value=(None, {"status": "dispatched"})), mock.patch(
        "book_dev_ai_dispatch.build_review", side_effect=capture_build
    ):
        d.planned_build(ticket=base_ticket, ticket_path=ticket_path, dispatch_dir=tmp / "planned-odd", stamp="q",
                        builder="claude", reviewer="codex", repo_dir=repo, max_turns=1, timeout_sec=1,
                        planner_model="opus", open_pr=True)
    assert [d._pr_base_branch(repo, t) for t in seen_tickets] == [odd], seen_tickets
    git(origin, "symbolic-ref", "HEAD", "refs/heads/main")

    # The dry-run SHA comes from the exact tracking ref: a local branch spelled like it does not count.
    git(repo, "branch", "refs/remotes/origin/ghost", unrelated)
    assert d._cached_origin_sha(repo, "ghost") is None
    git(repo, "update-ref", "-d", "refs/heads/refs/remotes/origin/ghost")
    assert d._cached_origin_sha(repo, "main") == main_sha

    # A non-UTF-8 remote ref ending in /HEAD (also listed by ls-remote's pattern) does not break resolution.
    raw_ref = b"refs/heads/x\xff/HEAD"
    subprocess.run([b"git", b"-C", bytes(origin), b"update-ref", raw_ref, main_sha.encode()], check=True)
    assert d._pr_base_branch(repo, base_ticket) == "main" and d._origin_base(repo, base_ticket) == ("main", main_sha)
    # ...and a non-UTF-8 default branch is not replaced by a guess.
    subprocess.run([b"git", b"-C", bytes(origin), b"symbolic-ref", b"HEAD", raw_ref], check=True)
    assert d._pr_base_branch(repo, base_ticket) is None
    git(origin, "symbolic-ref", "HEAD", "refs/heads/main")
    subprocess.run([b"git", b"-C", bytes(origin), b"update-ref", b"-d", raw_ref], check=True)

    # origin answers without a default branch (detached HEAD): main.
    git(origin, "update-ref", "--no-deref", "HEAD", release_now)
    assert d._pr_base_branch(repo, base_ticket) == "main"
    git(origin, "symbolic-ref", "HEAD", "refs/heads/main")

    # origin cannot be asked: no guess at main; the live flow fails with the fetch error.
    git(repo, "remote", "set-url", "origin", str(tmp / "missing.git"))
    assert d._pr_base_branch(repo, base_ticket) is None and d._origin_base(repo, base_ticket) is None
    try:
        live(base_ticket, "20261210T060200Z")
        raise AssertionError("an origin that cannot be asked starts nothing")
    except d.BuildRefused as exc:
        assert exc.status == "origin_unknown", exc
    git(repo, "remote", "set-url", "origin", str(origin))

    # A local branch named origin/<default> must not hide the cached default branch.
    git(repo, "remote", "set-head", "origin", "release")
    git(repo, "branch", "origin/release", main_sha)
    assert d._pr_base_branch(repo, base_ticket, remote=False) == "release"
    git(repo, "branch", "-D", "origin/release")

    # A single-branch clone still gets refs/remotes/origin/<ticket branch> at origin's commit.
    single = tmp / "single"
    subprocess.run(["git", "clone", "-q", "--single-branch", "-b", "main", str(origin), str(single)], check=True)
    assert subprocess.run(["git", "-C", str(single), "rev-parse", "-q", "--verify", "refs/remotes/origin/release"],
                          capture_output=True).returncode != 0
    git(seed, "commit", "-q", "--allow-empty", "-m", "release moves")
    git(seed, "push", "-q", "origin", "release")
    release_sha = git(origin, "rev-parse", "release")
    field = {"selected": {"repository": {"base_branch": "release"}}}
    assert d._origin_base(single, field) == ("release", release_sha)

    # The clone's own remote.origin.fetch mappings never apply: one that maps origin's main onto a local
    # branch neither moves that branch nor (with the branch checked out in another worktree) blocks the fetch.
    kept_sha = git(repo, "rev-parse", "refs/remotes/origin/main")
    git(repo, "branch", "owner-main", kept_sha)
    git(repo, "config", "--add", "remote.origin.fetch", "+refs/heads/main:refs/heads/owner-main")
    owner_tree = tmp / "owner-tree"
    git(repo, "worktree", "add", "-q", str(owner_tree), "owner-main")
    git(seed, "checkout", "-q", "main")
    git(seed, "commit", "-q", "--allow-empty", "-m", "main moves")
    git(seed, "push", "-q", "origin", "main")
    moved_main = git(origin, "rev-parse", "main")
    checkout_before = (git(repo, "symbolic-ref", "-q", "HEAD"), git(repo, "rev-parse", "HEAD"))
    assert d._origin_base(repo, base_ticket) == ("main", moved_main)
    assert git(repo, "rev-parse", "refs/heads/owner-main") == kept_sha, "the owner's branch did not move"
    assert (git(repo, "symbolic-ref", "-q", "HEAD"), git(repo, "rev-parse", "HEAD")) == checkout_before
    git(repo, "worktree", "remove", str(owner_tree))
    git(repo, "branch", "-D", "owner-main")
    git(repo, "config", "--unset", "remote.origin.fetch", r"refs/heads/owner-main$")

    # A cached origin/HEAD naming a non-UTF-8 branch: the dry run still reports, with the base unset.
    raw_head = b"refs/remotes/origin/y\xff"
    subprocess.run([b"git", b"-C", bytes(repo), b"symbolic-ref", b"refs/remotes/origin/HEAD", raw_head], check=True)
    assert d._pr_base_branch(repo, base_ticket, remote=False) is None
    ticket_path.write_text(json.dumps(base_ticket))
    with mock.patch("book_dev_ai_dispatch.resolve_claude_cmd", return_value=["claude"]), mock.patch(
        "book_dev_ai_dispatch.resolve_codex_cmd", return_value=["codex"]
    ), mock.patch.dict(os.environ, {"BOOK_DEV_PLANNER": "none"}):
        report = dispatch(ticket_path=ticket_path, providers=["claude"], reviewer="codex", mode="implement",
                          write_ticket=False, dry_run=True)
    assert report["status"] in {"dry_run", "unavailable"}, report
    assert report["flow"]["base_branch"] is None and report["flow"]["base"] is None, report["flow"]

    # No cached origin/HEAD and no ticket field: a dry run says main.
    git(repo, "remote", "set-head", "origin", "-d")
    assert d._pr_base_branch(repo, base_ticket, remote=False) == "main"
    assert d._pr_base_branch(repo, {"selected": {"repository": {"base_branch": "  "}}}, remote=False) == "main"


def main() -> int:
    assert parse_providers("grok,codex") == ["grok", "codex"]
    assert parse_providers("codex,codex,grok") == ["codex", "grok"]
    assert parse_providers("claude,codex") == ["claude", "codex"]
    try:
        parse_providers("gemini")
        raise AssertionError("expected unknown provider error")
    except ValueError:
        pass

    with tempfile.TemporaryDirectory() as temp_dir:
        tmp = Path(temp_dir)
        ticket_path = sample_ticket(tmp)
        ticket = json.loads(ticket_path.read_text(encoding="utf-8"))
        prompt = build_prompt(ticket, mode="implement")
        assert "automatic release closeout" in prompt
        assert "push the configured upstream" in prompt
        assert "owner/repo" in prompt

        # Dry-run should not require live provider success.
        report = dispatch(
            ticket_path=ticket_path,
            providers=["grok", "codex"],
            mode="plan",
            max_turns=2,
            timeout_sec=60,
            dry_run=True,
            write_ticket=True,
        )
        assert report["contract"] == "solo-empire.book-dev-engineering-loop-dispatch.v1"
        assert report["status"] in {"dry_run", "unavailable"}
        assert report["policy"]["automatic_release_closeout"] is True
        assert (tmp / "dispatch").is_dir()
        avail = provider_availability()
        assert "grok" in avail and "codex" in avail and "claude" in avail

        with mock.patch("book_dev_ai_dispatch.resolve_claude_cmd", return_value=["claude"]):
            for mode, permission in (("plan", "plan"), ("implement", "acceptEdits")):
                command = build_provider_command(
                    "claude",
                    prompt_file=tmp / "prompt.md",
                    mode=mode,
                    max_turns=3,
                    cwd=tmp,
                    last_message_path=tmp / "claude.last-message.md",
                )
                assert command[:2] == ["claude", "-p"]
                assert command[command.index("--permission-mode") + 1] == permission
                assert "--dangerously-skip-permissions" not in command
                tools = command[command.index("--allowedTools") + 1].split(",")
                assert "--tools" in command, "--allowedTools only grants permissions; it does not restrict availability"
                assert command[command.index("--tools") + 1].split(",") == tools
                assert command[command.index("--permission-prompts") + 1] == "none"
                assert "--strict-mcp-config" in command
                assert json.loads(command[command.index("--mcp-config") + 1]) == {"mcpServers": {}}
                # Target repositories carry no Claude settings: the guard hook rides along.
                hook = json.loads(command[command.index("--settings") + 1])["hooks"]["PreToolUse"][0]
                assert hook["matcher"] == "*"
                assert "book_dev_dispatch_guard.py" in hook["hooks"][0]["command"]
                assert hook["hooks"][0]["command"].endswith("--policy release")
                if mode == "plan":
                    assert "Edit" not in tools and "Bash" not in tools
                else:
                    assert "Edit" in tools and "Bash" in tools

        # Force unavailable path with mocked resolvers.
        with mock.patch("book_dev_ai_dispatch.resolve_grok_cmd", return_value=None), mock.patch(
            "book_dev_ai_dispatch.resolve_codex_cmd", return_value=None
        ):
            unavailable = dispatch(
                ticket_path=ticket_path,
                providers=["grok", "codex"],
                mode="plan",
                dry_run=False,
                write_ticket=False,
            )
            assert unavailable["status"] == "unavailable"
            assert all(item["status"] == "unavailable" for item in unavailable["results"])

        # The selected repository must be a real checkout; providers run inside it.
        assert resolve_repo_dir(ticket) == (tmp / "repo").resolve()
        try:
            resolve_repo_dir({"selected": {"repository": {"path": str(tmp / "missing")}}})
            raise AssertionError("expected missing checkout error")
        except ValueError:
            pass
        assert str(tmp / "current.md") in build_prompt(ticket, mode="plan")

        with mock.patch("book_dev_ai_dispatch.resolve_claude_cmd", return_value=["claude"]):
            command = build_provider_command(
                "claude",
                prompt_file=tmp / "prompt.md",
                mode="implement",
                max_turns=3,
                cwd=tmp,
                last_message_path=tmp / "claude.last-message.md",
                read_dirs=(tmp / "exec",),
            )
            assert command[command.index("--add-dir") + 1] == str(tmp / "exec")
            completed = mock.Mock(returncode=0, stdout="done", stderr="")
            (tmp / "dispatch" / "x").mkdir(parents=True)
            with mock.patch("book_dev_ai_dispatch._run_process", return_value=completed) as run:
                result = run_provider(
                    "claude",
                    prompt="p",
                    prompt_file=tmp / "prompt.md",
                    mode="implement",
                    max_turns=3,
                    timeout_sec=60,
                    dry_run=False,
                    dispatch_dir=tmp / "dispatch" / "x",
                    cwd=tmp / "repo",
                )
            assert result["status"] == "dispatched"
            # The builder runs without push/deploy credentials but keeps its own login.
            with mock.patch.dict(os.environ, {"GH_TOKEN": "x", "VERCEL_TOKEN": "x", "SSH_AUTH_SOCK": "/s",
                                              "RAILWAY_PROJECT_ID": "x", "SENTRY_DSN": "x", "JAVA_HOME": "/j",
                                              "APP_URL": "https://u:p@db.example/x", "KUBECONFIG": "/k", "MIRROR": "https://:tok@host/x",
                                              "CLAUDE_CODE_OAUTH_TOKEN": "c", "PATH": os.environ.get("PATH", "")}):
                env = provider_env("claude")
                assert "GH_TOKEN" not in env and "VERCEL_TOKEN" not in env and "SSH_AUTH_SOCK" not in env
                assert "MIRROR" not in env and "APP_URL" not in env and "KUBECONFIG" not in env
                assert "RAILWAY_PROJECT_ID" not in env and "SENTRY_DSN" not in env and env["JAVA_HOME"] == "/j"
                assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "c" and "PATH" in env
                assert provider_env("grok") is None and provider_env("codex", "release") is None
                assert "GH_TOKEN" not in provider_env("codex"), "a Codex worktree build is scrubbed too"
                assert provider_env("claude", "release") is None, "the legacy flow keeps its release credentials"
            assert run.call_args.kwargs["cwd"] == str(tmp / "repo")

    # Claude CLI lookup: explicit override, then the desktop app's newest build.
    with tempfile.TemporaryDirectory() as temp_dir:
        home = Path(temp_dir)
        builds = home / ".claude" / "remote" / "ccd-cli"
        builds.mkdir(parents=True)
        for name in ("2.1.9-aaa", "2.1.295-bbb", "notes.txt"):
            (builds / name).write_text("#!/bin/sh\n")
            (builds / name).chmod(0o755)
        env = {key: value for key, value in os.environ.items() if key != "BOOK_DEV_CLAUDE_CLI"}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch(
            "book_dev_ai_dispatch.shutil.which", return_value=None
        ), mock.patch("book_dev_ai_dispatch.Path.home", return_value=home):
            assert resolve_claude_cmd() == [str(builds / "2.1.295-bbb")]
            os.environ["BOOK_DEV_CLAUDE_CLI"] = str(builds / "2.1.9-aaa")
            assert resolve_claude_cmd() == [str(builds / "2.1.9-aaa")]
            os.environ["BOOK_DEV_CLAUDE_CLI"] = str(home / "missing")
            assert resolve_claude_cmd() is None

    with tempfile.TemporaryDirectory() as temp_dir:
        structured_review_tests(Path(temp_dir))
        build_review_tests(Path(temp_dir))
    with tempfile.TemporaryDirectory() as temp_dir:
        description_tests(Path(temp_dir))
    with tempfile.TemporaryDirectory() as temp_dir:
        acceptance_fallback_tests(Path(temp_dir))
    with tempfile.TemporaryDirectory() as temp_dir:
        goal_tests(Path(temp_dir))
    with tempfile.TemporaryDirectory() as temp_dir:
        relative_ticket_tests(Path(temp_dir))
    with tempfile.TemporaryDirectory() as temp_dir:
        skill_line_build_review_tests(Path(temp_dir))
    with tempfile.TemporaryDirectory() as temp_dir:
        skill_line_run_provider_tests(Path(temp_dir))
    with tempfile.TemporaryDirectory() as temp_dir:
        guard_root_tests(Path(temp_dir))
    with tempfile.TemporaryDirectory() as temp_dir:
        planner_tests(Path(temp_dir))
    with tempfile.TemporaryDirectory() as temp_dir:
        dependency_tests(Path(temp_dir))
    with tempfile.TemporaryDirectory() as temp_dir:
        base_branch_tests(Path(temp_dir))
    with tempfile.TemporaryDirectory() as temp_dir:
        one_build_tests(Path(temp_dir))
    with tempfile.TemporaryDirectory() as temp_dir:
        timed_out_push_tests(Path(temp_dir))
    with tempfile.TemporaryDirectory() as temp_dir:
        own_folder_tests(Path(temp_dir))
    with tempfile.TemporaryDirectory() as temp_dir:
        push_url_tests(Path(temp_dir))

    # Git and gh timeouts come back as results, so the flow still writes its report.
    from book_dev_ai_dispatch import _git
    with mock.patch("book_dev_ai_dispatch.subprocess.run", side_effect=subprocess.TimeoutExpired("git", 120)):
        timed_out = _git(Path("."), "fetch", "-q", "origin", "main")
        assert timed_out.returncode == 124 and "timed out" in timed_out.stderr
    with tempfile.TemporaryDirectory() as temp_dir:
        with mock.patch("book_dev_ai_dispatch._git", return_value=subprocess.CompletedProcess([], 0, "", "")), mock.patch(
            "book_dev_ai_dispatch.shutil.which", return_value="gh"
        ), mock.patch("book_dev_ai_dispatch.subprocess.run", side_effect=subprocess.TimeoutExpired("gh", 120)):
            pr = open_pull_request(Path(temp_dir), branch="ai/x", base_branch="main", head="abc", title="t", body="b")
        assert pr["status"] == "pr_failed" and "timed out" in pr["error"], pr

    print("Book Dev AI dispatch tests passed")
    return 0


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as lock_dir, mock.patch.dict(os.environ, {"BOOK_DEV_LOCK_DIR": lock_dir}):
        raise SystemExit(main())
