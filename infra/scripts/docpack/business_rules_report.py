#!/usr/bin/env python3
"""Build the cross-repository business rules index for BA and SA.

Each system keeps its own rules in the DOCPACK file with `doc_type: business-rules-data`
(normally `DOCPACK/11-business-rules-data.md`), and its own code. This tool only gathers them:

- a rule is a table row whose first cell is `BR-<number>`; its index ID is `<docpack prefix>-BR-<number>`,
  so BR-01 of two systems never collide;
- the section "โค้ดและการทดสอบของกฎ" maps each rule to `path::symbol` references (code, then tests), and every
  reference is checked against the same commit. A reference proves that the code or test exists, not that it passes.

Reads committed files only (default: origin's default branch), never a clone's working tree. Writes
`business-rules.json` for agents and `index.html` for people, owner-only: they gather private repositories.

usage: python3 business_rules_report.py [--root <dir>] [--out <dir>] [--ref owner/repo=<git ref>] [--check]
"""
from __future__ import annotations

import argparse
import ast
import datetime as dt
import html
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath
from urllib.parse import quote

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from as_is_to_be_report import DEFAULT_ROOT, clean_git_env, find_repos, repo_name  # noqa: E402
from _env import PROJECT_ROOT, REGISTRY_DIR  # noqa: E402  (as_is_to_be_report puts utils on the path)

DEFAULT_OUT = PROJECT_ROOT / "data" / "generated" / "business-rules"
DOC_TYPE = "business-rules-data"
TRACE_HEADING = "โค้ดและการทดสอบของกฎ"
RULE_ID = re.compile(r"BR-\d+")
REFERENCE = re.compile(r"`([^`]+?)::([^`]+)`")
FRONT_MATTER = re.compile(r"\A---\n(.*?)\n---\n", re.S)
FENCED = re.compile(r"^(```|~~~).*?^\1", re.M | re.S)
APPROVED = {"approved", "accepted", "อนุมัติ", "อนุมัติแล้ว"}
# PyYAML also lets plain errors out of its constructors: 2026-02-30 (ValueError), !!int "" (IndexError), !!bool x (KeyError)
YAML_ERRORS = (yaml.YAMLError, ValueError, LookupError, TypeError, AttributeError, RecursionError)
NO_DEFAULT_BRANCH = "has commits, but origin's default branch is not known here (git fetch; git remote set-head origin -a)"
STATES = {"ok": "มีโค้ดและการทดสอบ", "no_test": "ยังไม่มีการทดสอบ", "no_code": "ยังไม่ผูกกับโค้ด", "broken": "จุดอ้างอิงเสีย"}


def git(repo: Path, *args: str) -> str | None:
    """stdout of a git command, or None when it fails (missing ref, path or repository)."""
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, timeout=60,
                          env=clean_git_env(), check=False)
    return done.stdout.decode("utf-8", errors="replace") if done.returncode == 0 else None


def default_commit(repo: Path, ref: str | None) -> str | None:
    for name in [ref] if ref else ["origin/HEAD", "origin/main", "origin/master"]:
        commit = git(repo, "rev-parse", "--verify", "--quiet", f"{name}^{{commit}}")
        if commit:
            return commit.strip()
    return None


def rule_documents(repo: Path, commit: str) -> list[str]:
    found = git(repo, "grep", "-lE", f"^doc_type: *['\"]?{DOC_TYPE}['\"]? *$", commit, "--", "*.md") or ""
    paths = [line.split(":", 1)[1] for line in found.splitlines()]
    return sorted(p for p in paths if "DOCPACK" in PurePosixPath(p).parts[:-1] and declares_rules(git(repo, "show", f"{commit}:{p}") or ""))


def declares_rules(text: str) -> bool:
    """The type counts only in the front matter: an example inside another document is not a rules document."""
    head = FRONT_MATTER.match(text)
    return bool(head and re.search(rf"^doc_type: *['\"]?{DOC_TYPE}['\"]? *$", head.group(1), re.M))


def has_commits(repo: Path) -> bool:
    return bool((git(repo, "for-each-ref", "--count=1") or "").strip() or git(repo, "rev-parse", "--verify", "--quiet", "HEAD"))


def committed_file(path: Path) -> str | None:
    """A registry file as last committed (HEAD) when its folder is in a git repository, so an
    uncommitted edit cannot change the report; the file itself only outside git."""
    folder = next((p for p in path.parents if p.is_dir()), None)  # a deleted folder is still read from HEAD
    top = git(folder, "rev-parse", "--show-toplevel") if folder else None
    if top is None:
        return path.read_text(encoding="utf-8") if path.is_file() else None
    # only the folder is resolved: the file's own name is kept, so a symlink in its place is not followed
    try:
        relative = (folder.resolve().relative_to(Path(top.strip()).resolve()) / path.relative_to(folder)).as_posix()
    except ValueError:
        return None
    return git(Path(top.strip()), "show", f"HEAD:{relative}")


def tables(text: str) -> list[tuple[str, list[str], list[list[str]]]]:
    """Every pipe table as (level-2 heading above it, header cells, rows)."""
    found: list[tuple[str, list[str], list[list[str]]]] = []
    heading, block = "", []

    def close() -> None:
        if len(block) >= 2 and all(re.fullmatch(r":?-+:?", c) for c in block[1]):
            found.append((heading, block[0], block[2:]))
        block.clear()

    for line in FENCED.sub("", text).splitlines():
        if line.lstrip().startswith("|"):
            row = re.sub(r"(?<!\\)\|\s*$", "", line.strip()[1:])
            block.append([c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", row)])
            continue
        close()
        if line.startswith("## "):
            heading = line[3:].strip()
    close()
    return found


COMMENT = re.compile(r"\s*(?:#|//|/\*|\*|<!--)")
TEST_CALL = re.compile(r"\b(?:it|test|describe|context|specify)(?:\.\w+)*")
EACH_ROWS = re.compile(r"\s*(?:<[^()`;]*>\s*)?(?=[(`])")  # after .each: perhaps a TypeScript type, then the rows


def definition(symbol: str) -> re.Pattern[str]:
    return re.compile(rf"\b(?:def|class|function|const|let|var|type|interface)\s+{re.escape(symbol)}(?![\w$])")


def scoped_definition(lines: list[str], parts: list[str]) -> int | None:
    """Line (1-based) of the last part, each part defined in the indented block of the part before it."""
    start, end, indent, found = 0, len(lines), -1, None
    for part in parts:
        pattern = definition(part)
        found = next((n for n in range(start, end) if pattern.search(lines[n])
                      and len(lines[n]) - len(lines[n].lstrip()) > indent), None)
        if found is None:
            return None
        indent = len(lines[found]) - len(lines[found].lstrip())
        start = found + 1
        end = next((n for n in range(start, end) if lines[n].strip()
                    and len(lines[n]) - len(lines[n].lstrip()) <= indent), end)
    return None if found is None else found + 1


PY_DEFS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def python_definition(text: str, parts: list[str]) -> int | None | bool:
    """Line of the last part in Python source, each part a direct member of the one before; False when
    the file does not parse (the caller then falls back to the indentation search)."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return False
    nodes = [n for n in ast.walk(tree) if isinstance(n, PY_DEFS) and n.name == parts[0]]
    for part in parts[1:]:
        nodes = [c for n in nodes for c in getattr(n, "body", []) if isinstance(c, PY_DEFS) and c.name == part]
    return min((n.lineno for n in nodes), default=None)


# Strings (and JavaScript regular expressions) are matched first, so "https://x" is not cut as a comment.
QUOTED = r'"(?:\\[\s\S]|[^"\\\n])*"|' + r"'(?:\\[\s\S]|[^'\\\n])*'"
JS_REGEX = r"(?:=>|\breturn\b|[=(,:;!&|?{}\[])\s*/(?![/*])(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\\[\n])+/"
C_COMMENTS = re.compile(rf"{QUOTED}|`(?:\\[\s\S]|[^`\\])*`|(?P<comment>//[^\n]*|/\*[\s\S]*?\*/|<!--[\s\S]*?-->)|{JS_REGEX}")
HASH_COMMENTS = re.compile(rf"(\"\"\"|''')[\s\S]*?\1|{QUOTED}|(?P<comment>(?<![\w$\\{{])#[^\n]*)")
DASH_COMMENTS = re.compile(rf"{QUOTED}|(?P<comment>--[^\n]*|/\*[\s\S]*?\*/)")
COMMENTS = {**dict.fromkeys((".py", ".sh", ".bash", ".rb", ".yml", ".yaml", ".toml"), HASH_COMMENTS), ".sql": DASH_COMMENTS}


def without_comments(text: str, path: str, *, strings: bool = True) -> str:
    """Comments removed, whole-line or trailing (and the text of strings, with strings=False); newlines are
    kept so line numbers stay those of the file."""
    def keep(match: re.Match[str]) -> str:
        found = match.group()
        if match["comment"] is None:
            return found if strings or found[0] not in "\"'`" else '""' + "\n" * found.count("\n")
        before = text[match.start() - 1:match.start()]
        # a space keeps the words of `a/**/as` apart; none after a space or line start, so indentation stays
        return "\n" * found.count("\n") or (" " if before.strip() else "")

    return COMMENTS.get(PurePosixPath(path).suffix.lower(), C_COMMENTS).sub(keep, text)


def string_spans(text: str, path: str) -> list[tuple[int, int]]:
    """Where the strings (and regular expressions) of a file are: what is written there is text, not code."""
    return [m.span() for m in COMMENTS.get(PurePosixPath(path).suffix.lower(), C_COMMENTS).finditer(text) if m["comment"] is None]


def test_call(body: str, quoted: list[tuple[int, int]], title: str) -> int | None:
    """Where it('title') starts, or it.each(rows)('title') and it.each`rows`('title')."""
    ends = dict(quoted)
    named = re.compile(rf"\s*\(\s*([\"'`]){re.escape(title)}\1")
    for call in TEST_CALL.finditer(body):
        if any(start < call.start() < end for start, end in quoted):
            continue
        at = call.end()
        if call.group().endswith(".each"):
            rows = EACH_ROWS.match(body, at)
            if rows is None:
                continue
            at, depth = rows.end(), 0
            while at < len(body):  # over the rows: one template, or everything up to the bracket that closes them
                depth += {"(": 1, ")": -1}.get(body[at], 0)
                at = ends.get(at, at + 1)
                if depth == 0:
                    break
        if named.match(body, at):
            return call.start()
    return None


def reference(repo: Path, commit: str, path: str, symbol: str, *, test: bool, cache: dict[str, str | None]) -> dict:
    """One `path::symbol`; ok when that commit has the file and the file defines the symbol (or, for a test,
    calls it(...)/test(...) with that title). Text in a comment or a string does not count."""
    if path not in cache:
        cache[path] = git(repo, "show", f"{commit}:{path}")
    text = cache[path]
    line = None
    if text is not None and symbol.strip():
        python = path.endswith(".py")
        code, lines = (["" if COMMENT.match(body) else body for body in without_comments(text, path, strings=keep).splitlines()]
                       for keep in (False, True))
        parts = symbol.split("::")  # pytest style Class::method: each part is defined inside the one before
        if all(re.fullmatch(r"[A-Za-z_$][\w$]*", p) for p in parts):
            found = python_definition(text, parts) if python else False
            line = scoped_definition(code, parts) if found is False else found
        if line is None and test:  # a test title, quoted in it(...) / test(...), which may break the line
            body = "\n".join(lines)
            start = test_call(body, string_spans(body, path), symbol)
            line = None if start is None else body[:start].count("\n") + 1
    return {"path": path, "symbol": symbol, "line": line, "ok": line is not None}


def first_line(error: Exception) -> str:
    return (str(error) or type(error).__name__).splitlines()[0]


def parse_document(repo: Path, commit: str, path: str, text: str) -> dict:
    match = FRONT_MATTER.match(text)
    problems: list[str] = []
    try:
        meta = yaml.safe_load(match.group(1)) if match else {}
    except YAML_ERRORS as error:
        meta = {}
        problems.append(f"อ่านข้อมูลหัวเอกสารไม่ได้ ({first_line(error)})")
    meta = meta if isinstance(meta, dict) else {}
    folder = PurePosixPath(path).parent
    try:
        pack = yaml.safe_load(git(repo, "show", f"{commit}:{folder}/docpack.yaml") or "") or {}
    except YAML_ERRORS as error:
        pack = {}
        problems.append(f"อ่าน docpack.yaml ไม่ได้ ({first_line(error)})")
    pack = pack if isinstance(pack, dict) else {}
    prefix = str(pack.get("prefix") or "").strip()
    if not prefix:
        problems.append("ไม่มี prefix ใน docpack.yaml จึงสร้างรหัสกลางไม่ได้")
    rules: dict[str, dict] = {}
    repeated: set[str] = set()
    traces: dict[str, tuple[str, str]] = {}
    for heading, header, rows in tables(text):
        for row in rows:
            if not RULE_ID.fullmatch(row[0]):
                continue
            if len(row) != len(header):
                problems.append(f"{row[0]}: จำนวนช่องในตารางไม่ตรงกับหัวตาราง")
                continue
            if heading == TRACE_HEADING:
                if row[0] in traces:
                    problems.append(f"{row[0]}: มีแถวโค้ดและการทดสอบซ้ำ")
                traces[row[0]] = (row[1], row[2]) if len(row) > 2 else (row[1] if len(row) > 1 else "", "")
            elif row[0] in rules:
                repeated.add(row[0])
                problems.append(f"{row[0]}: รหัสกฎซ้ำในเอกสารเดียวกัน")
            else:
                rules[row[0]] = {
                    "id": f"{prefix}-{row[0]}" if prefix else row[0],
                    "local_id": row[0],
                    "condition": row[1] if len(row) > 1 else "",
                    "outcome": [{"label": h, "text": c} for h, c in zip(header[2:], row[2:], strict=True) if c],
                }
    problems += [f"{name}: มีแถวโค้ดและการทดสอบ แต่ไม่มีกฎนี้" for name in traces if name not in rules]
    if not rules:
        problems.append("ไม่พบตารางกฎ (แถวที่ขึ้นต้นด้วย BR-<เลข>)")
    cache: dict[str, str | None] = {}
    for name, rule in rules.items():
        code, tests = traces.get(name, ("", ""))
        for field, cell, is_test in (("code", code, False), ("tests", tests, True)):
            rule[field] = [reference(repo, commit, p, s, test=is_test, cache=cache) for p, s in REFERENCE.findall(cell)]
            rule[f"{field}_note"] = "" if rule[field] else cell.strip(" —-")
        everything = rule["code"] + rule["tests"]
        rule["state"] = ("broken" if any(not r["ok"] for r in everything) else "no_code" if not rule["code"]
                         else "no_test" if not rule["tests"] else "ok")
    status = str(meta.get("status") or "ไม่ระบุ")
    return {
        "prefix": prefix, "title": str(pack.get("brand") or meta.get("title") or repo.name), "doc": path,
        "version": str(meta.get("version") or ""), "date": str(meta.get("date") or meta.get("updated") or ""),
        "status": status, "approved": status.strip().lower() in APPROVED,
        "rules": list(rules.values()), "repeated": sorted(repeated), "problems": problems,
    }


def expected_packs(registry: Path | None) -> list[str]:
    """Pack folders whose registry tier requires a business rules document, relative to the clone root."""
    text = committed_file(registry / "registries" / "docpack-coverage.yaml") if registry else None
    data = yaml.safe_load(text) if text else None
    if not isinstance(data, dict):
        return []
    need = {tier for tier, types in data.get("tiers", {}).items() if DOC_TYPE in types}
    discovery = data.get("repo_discovery") or {}
    packs = [f"{path}/DOCPACK" for path, tier in (discovery.get("tier_overrides") or {}).items() if tier in need]
    for system in data.get("systems") or []:
        for root in discovery.get("roots") or []:
            if system.get("tier") in need and str(system.get("pack", "")).startswith(root + "/"):
                packs.append(system["pack"][len(root) + 1:])
    return sorted(set(packs))


def collect(root: Path, refs: dict[str, str], expected: list[str], today: dt.date) -> dict:
    systems, covered, seen, unreadable = [], set(), set(), []
    unused = set(refs)
    for repo in find_repos(root):
        name = repo_name(repo, root)
        if name.lower() in seen:
            continue
        seen.add(name.lower())
        unused.discard(name)
        commit = default_commit(repo, refs.get(name))
        if commit is None:
            if name in refs:
                raise ValueError(f"--ref {name}: no commit {refs[name]!r}")
            if has_commits(repo):  # an empty clone has nothing to read; this one does
                unreadable.append(name)
            continue
        for path in rule_documents(repo, commit):
            record = parse_document(repo, commit, path, git(repo, "show", f"{commit}:{path}") or "")
            systems.append({"repo": name, "commit": commit, "ref": refs.get(name) or "default branch", **record})
            covered.add((repo.relative_to(root) / PurePosixPath(path).parent).as_posix())
    if unused:
        raise ValueError(f"--ref: no such clone: {', '.join(sorted(unused))}")
    owners: dict[str, list[dict]] = {}
    for system in systems:
        if system["prefix"]:
            owners.setdefault(system["prefix"], []).append(system)
    for prefix, sharing in owners.items():
        if len(sharing) > 1:
            for system in sharing:
                system["problems"].append(f"prefix {prefix} ใช้ซ้ำกันหลายระบบ รหัสกลางจึงซ้ำ")
    systems.sort(key=lambda s: (s["title"].lower(), s["doc"]))
    rules = [r for s in systems for r in s["rules"]]
    return {
        "schema_version": "solo-empire.business-rules-index.v1", "generated_on": today.isoformat(),
        "totals": {"systems": len(systems), "rules": len(rules),
                   **{state: sum(r["state"] == state for r in rules) for state in STATES}},
        "systems": systems, "missing": [pack for pack in expected if pack not in covered], "unreadable": sorted(unreadable),
    }


def e(value: object) -> str:
    return html.escape(str(value or ""), quote=True)


def rich(value: str) -> str:
    return re.sub(r"`([^`]+)`", r"<code>\1</code>", e(value))


def link(system: dict, ref: dict) -> str:
    label = f'<span class="sym">{e(ref["symbol"])}</span><span class="path">{e(ref["path"])}</span>'
    if not ref["ok"]:
        return f'<li class="bad">{label}<b>หาไม่พบ</b></li>'
    url = f'https://github.com/{system["repo"]}/blob/{system["commit"]}/{quote(ref["path"])}#L{ref["line"]}'
    return f'<li><a href="{e(url)}" target="_blank" rel="noopener">{label}</a></li>'


def render_rule(system: dict, rule: dict) -> str:
    def refs(field: str) -> str:
        items = "".join(link(system, r) for r in rule[field])
        return f"<ul>{items}</ul>" if items else f'<p class="none">{rich(rule[field + "_note"]) or "ยังไม่ได้ระบุ"}</p>'

    outcome = "".join(f'<p><small>{e(o["label"])}</small>{rich(o["text"])}</p>' for o in rule["outcome"])
    return f"""<article class="rule" id="{e(rule["id"])}" data-state="{rule["state"]}">
<div class="id"><a href="#{e(rule["id"])}">{e(rule["id"])}</a><span class="state {rule["state"]}">{STATES[rule["state"]]}</span></div>
<div class="body"><h3>{rich(rule["condition"])}</h3>{outcome}
<details><summary>โค้ด {len(rule["code"])} จุด · การทดสอบ {len(rule["tests"])} จุด</summary><div class="refs"><section><h4>โค้ด</h4>{refs("code")}</section><section><h4>การทดสอบ</h4>{refs("tests")}</section></div></details>
</div></article>"""


CSS = """
:root{--bg:#f5f7f6;--panel:#fff;--fg:#18231f;--muted:#5a6963;--line:#d6deda;--accent:#0b6b57;--ok:#1f7048;--warn:#8a5a00;--bad:#b3362d;
--sans:"IBM Plex Sans Thai","Noto Sans Thai",system-ui,sans-serif;--mono:"IBM Plex Mono",ui-monospace,monospace}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){--bg:#101614;--panel:#182120;--fg:#e4ece8;--muted:#9baaa4;--line:#2b3835;--accent:#5fc4a9;--ok:#62c08d;--warn:#e0a93a;--bad:#ee7d73;color-scheme:dark}}
:root[data-theme="dark"]{--bg:#101614;--panel:#182120;--fg:#e4ece8;--muted:#9baaa4;--line:#2b3835;--accent:#5fc4a9;--ok:#62c08d;--warn:#e0a93a;--bad:#ee7d73;color-scheme:dark}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:400 16px/1.65 var(--sans)}
.wrap{max-width:1040px;margin:0 auto;padding:32px max(16px,env(safe-area-inset-right,0px)) 72px max(16px,env(safe-area-inset-left,0px))}
h1{font-size:1.75rem;line-height:1.3;margin:0 0 6px;text-wrap:balance}h2{font-size:1.25rem;margin:0}h3{font-size:1rem;font-weight:600;margin:0}h4{font-size:.85rem;margin:0 0 4px;color:var(--muted)}
p{margin:0}.lede{color:var(--muted);max-width:68ch}a{color:var(--accent)}code,.id,.sym,.path{font-family:var(--mono);font-size:.86em}
.tools{position:sticky;top:0;z-index:1;background:var(--bg);padding:16px 0 12px;margin-top:16px;display:flex;flex-wrap:wrap;gap:10px;border-bottom:1px solid var(--line)}
input,select{font:inherit;color:inherit;background:var(--panel);border:1px solid var(--muted);border-radius:8px;min-height:44px;padding:6px 12px}
input{flex:1 1 240px;min-width:0}select{flex:0 1 auto;max-width:100%}:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
#count{flex-basis:100%;color:var(--muted);font-size:.9rem}
.sys{margin-top:32px}.sys>header{display:flex;flex-wrap:wrap;gap:2px 14px;align-items:baseline;margin-bottom:10px}.sys>header p{color:var(--muted);font-size:.9rem}
.problems{color:var(--bad);margin:0 0 10px;padding-left:20px}
.rules{background:var(--panel);border:1px solid var(--line);border-radius:10px}
.rule{display:grid;grid-template-columns:190px minmax(0,1fr);gap:6px 20px;padding:16px 18px;scroll-margin-top:150px}.rule+.rule{border-top:1px solid var(--line)}
.rule:target{box-shadow:inset 0 0 0 2px var(--accent);border-radius:8px}
.id{display:flex;flex-direction:column;align-items:flex-start;gap:4px}.id a{font-weight:500;text-decoration:none;padding:2px 0}.state{font:500 .82rem/1.5 var(--sans);color:var(--ok)}
.no_test,.no_code{color:var(--warn)}.broken,.bad b{color:var(--bad)}
.body p{margin-top:4px;overflow-wrap:anywhere}.body small{color:var(--muted);font-size:.82rem;margin-right:8px}
summary{cursor:pointer;color:var(--accent);font-size:.9rem;min-height:44px;display:flex;align-items:center;width:fit-content}
.refs{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,280px),1fr));gap:14px}.refs ul{list-style:none;margin:0;padding:0}.refs li{padding:4px 0;overflow-wrap:anywhere}
.refs a{text-decoration:none;display:block}.refs a:hover .sym{text-decoration:underline}.sym,.path{display:block}.path{color:var(--muted);font-size:.78em}.none{color:var(--muted);font-size:.9rem}
.missing{margin-top:36px}.missing ul{padding-left:20px;color:var(--muted);overflow-wrap:anywhere}[hidden]{display:none!important}
@media (max-width:640px){.rule{grid-template-columns:1fr;padding:14px}.id{flex-direction:row;flex-wrap:wrap;gap:4px 12px;align-items:baseline}.tools select{flex:1 1 140px}.rule{scroll-margin-top:210px}}
"""

SCRIPT = """
(function(){var q=document.getElementById('q'),sys=document.getElementById('system'),st=document.getElementById('state'),
rules=[].slice.call(document.querySelectorAll('.rule')),groups=[].slice.call(document.querySelectorAll('.sys')),count=document.getElementById('count');
function run(){var words=q.value.toLowerCase().split(/\\s+/).filter(Boolean),n=0;
groups.forEach(function(g){var any=false;[].forEach.call(g.querySelectorAll('.rule'),function(r){
var text=(g.dataset.name+' '+r.textContent).toLowerCase(),show=(!sys.value||g.dataset.system===sys.value)&&(!st.value||r.dataset.state===st.value)&&words.every(function(w){return text.indexOf(w)>=0});
r.hidden=!show;if(show){any=true;n++}});g.hidden=!any&&!!(words.length||sys.value||st.value)});
count.textContent=n?'แสดง '+n+' จาก '+rules.length+' ข้อ':'ไม่พบกฎที่ตรงกับคำค้น ลองใช้คำสั้นลงหรือเปลี่ยนตัวกรอง'}
[q,sys,st].forEach(function(x){x.addEventListener('input',run)});run()})();
"""


def render_html(report: dict) -> str:
    t = report["totals"]
    groups, options = [], []
    for index, s in enumerate(report["systems"]):
        problems = "".join(f"<li>{e(p)}</li>" for p in s["problems"])
        options.append(f'<option value="{index}">{e(s["title"])}</option>')
        doc = f'https://github.com/{s["repo"]}/blob/{s["commit"]}/{quote(s["doc"])}'
        groups.append(f"""<section class="sys" data-system="{index}" data-name="{e(s["title"])} {e(s["repo"])}">
<header><h2>{e(s["title"])}</h2><p>{e(s["status"])} · v{e(s["version"])} · {e(s["date"])} · <a href="{e(doc)}" target="_blank" rel="noopener">เปิดเอกสารต้นฉบับ</a></p></header>
{f'<ul class="problems">{problems}</ul>' if problems else ''}<div class="rules">{"".join(render_rule(s, r) for r in s["rules"])}</div></section>""")
    states = "".join(f'<option value="{k}">{v} ({t[k]})</option>' for k, v in STATES.items())
    missing = "".join(f"<li>{e(PurePosixPath(p).parent)}</li>" for p in report["missing"])
    unreadable = "".join(f"<li>{e(name)}</li>" for name in report["unreadable"])
    return f"""<!doctype html>
<html lang="th"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>ศูนย์รวมกฎธุรกิจ</title>
<meta name="claude:search" content="ศูนย์รวมกฎธุรกิจสำหรับ BA และ SA (business rules index): ค้นหาและกรองกฎของทุกระบบ ดูเงื่อนไข ผลลัพธ์ โค้ดและการทดสอบที่รองรับแต่ละข้อ เป็นรายการแยกตามระบบ">
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400;500&family=IBM+Plex+Sans+Thai:wght@400;500;600&display=swap">
<style>{CSS}</style></head><body><main class="wrap">
<h1>ศูนย์รวมกฎธุรกิจ</h1>
<p class="lede">{t["rules"]} ข้อจาก {t["systems"]} ระบบ ณ {e(report["generated_on"])} แก้กฎที่เอกสารของแต่ละระบบ แล้วสร้างหน้านี้ใหม่ สถานะบอกว่ามีโค้ดและการทดสอบอยู่จริง ไม่ได้บอกว่าการทดสอบผ่าน</p>
<div class="tools"><input id="q" type="search" placeholder="ค้นหา เช่น consent, จอง, CARD-BR-02" aria-label="ค้นหากฎ">
<select id="system" aria-label="ระบบ"><option value="">ทุกระบบ</option>{"".join(options)}</select>
<select id="state" aria-label="สถานะ"><option value="">ทุกสถานะ</option>{states}</select><p id="count" role="status"></p></div>
{"".join(groups)}
{f'<section class="missing"><h2>ระบบหลักที่ยังไม่มีเอกสารกฎ</h2><ul>{missing}</ul></section>' if missing else ''}
{f'<section class="missing"><h2>repo ที่อ่านไม่ได้ เพราะหา branch หลักของ origin ไม่พบ</h2><ul>{unreadable}</ul></section>' if unreadable else ''}
</main><script>{SCRIPT}</script></body></html>
"""


def write_private(out: Path, name: str, body: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=out, prefix=f".{name}.")  # 0600, swapped in whole
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(body)
        os.replace(tmp, out / name)
    except BaseException:
        os.unlink(tmp)
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the cross-repository business rules index.")
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--ref", action="append", default=[], metavar="OWNER/REPO=REF",
                        help="read one repository at another git ref, such as an open branch")
    parser.add_argument("--check", action="store_true", help="exit 1 on a broken reference or document problem")
    args = parser.parse_args(argv)
    if args.root is None or not args.root.is_dir():
        parser.error(f"root not found: {args.root} (set SOLO_BOOK_DEV_GITHUB_ROOT or --root)")
    if any("=" not in item for item in args.ref):
        parser.error("--ref needs OWNER/REPO=REF")
    try:
        report = collect(args.root.resolve(), dict(item.split("=", 1) for item in args.ref),
                         expected_packs(REGISTRY_DIR), dt.date.today())
    except ValueError as error:
        parser.error(str(error))
    args.out.mkdir(parents=True, exist_ok=True)
    write_private(args.out, "business-rules.json", json.dumps(report, ensure_ascii=False, indent=1) + "\n")
    write_private(args.out, "index.html", render_html(report))
    t = report["totals"]
    print(f"{t['rules']} rules in {t['systems']} systems: {t['ok']} ok, {t['no_test']} without test, "
          f"{t['no_code']} without code, {t['broken']} broken -> {args.out}")
    bad = t["broken"] + sum(len(s["problems"]) for s in report["systems"]) + len(report["missing"]) + len(report["unreadable"])
    for name in report["unreadable"]:
        print(f"  {name}: {NO_DEFAULT_BRANCH}")
    for pack in report["missing"]:
        print(f"  {pack}: no business rules document")
    for system in report["systems"]:
        for problem in system["problems"]:
            print(f"  {system['repo']}: {problem}")
        for rule in system["rules"]:
            for ref in rule["code"] + rule["tests"]:
                if not ref["ok"]:
                    print(f"  {rule['id']}: not found {ref['path']}::{ref['symbol']}")
    return 1 if args.check and bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
