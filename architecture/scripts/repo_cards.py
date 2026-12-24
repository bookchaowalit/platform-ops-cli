#!/usr/bin/env python3
"""Generate the knowledge-base cards: what each repository is, exposes, stores, enforces and calls.

Every fact is read from the committed default branch of the clone (``git archive origin/HEAD``) or from the
hub registry, never from an existing document, so a card cannot repeat a stale page. Output, under
``docs/kb/`` of the architecture documents:

    SYSTEMS.md            one line per registered system -> its repository card
    REPOSITORIES.md       one line per repository (purpose, lifecycle, card)
    DEPENDENCIES.md       who calls whom, with the evidence for each edge
    DRIFT.md              registry and README claims the code contradicts
    repos/<name>.md       onboarding, commands, API, integrations, business rules, documents
    data/<name>.md        data dictionary (columns, constraints) and entity relationships

    repo_cards.py --hub <hub checkout> --out <architecture-docs copy>            # write
    repo_cards.py --hub <hub checkout> --out <architecture-docs copy> --check    # exit 1 when stale

Extraction is static. A route or table built at run time in a way the patterns below do not know is missing
from a card, so an empty section says "none found", not "none". Only names of environment variables are
read, never values. Missing clones are reported and keep a registry-only line.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import warnings
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

CODE = {".py", ".ts", ".tsx", ".js", ".mjs", ".jsx", ".go", ".sh"}
SKIP_PARTS = {
    "node_modules", "build", "dist", "vendor", "tests", "test", "__tests__", "e2e", "fixtures", "examples",
    ".next", "coverage", "testdata", "mocks", "__mocks__", "spike", "spikes", "archive", "legacy",
}
TEST_NAME = re.compile(r"(^test_|_test\.|\.test\.|\.spec\.|conftest\.py$|\.d\.ts$|\.min\.js$)")
HTTP = ("get", "post", "put", "patch", "delete")
MAX_FILE = 1_500_000
MAX_ROUTES = 150
OWNED_ENV = re.compile(r"^(EMPIRE|SOLO|BOOK|PLATFORM)_[A-Z0-9_]*(API|URL|ORIGIN|BASE|HOST)$|_API_URL$|_API_BASE$")
ENV_NOISE = {"PATH", "HOME", "NODE_ENV", "CI", "PORT", "TZ", "USER", "TMPDIR", "LANG", "PWD", "SHELL", "HOST"}
HOST_NOISE = re.compile(
    r"(^|\.)(example\.(com|org|net)|localhost|w3\.org|schema\.org|json-schema\.org|github\.com|githubusercontent\.com"
    r"|npmjs\.org|nextjs\.org|vercel\.com|pypi\.org|opensource\.org|creativecommons\.org|test|invalid|local|internal)$"
)
SECRETISH = re.compile(r"(eyJ[A-Za-z0-9_-]{8,}\.|-----BEGIN|gh[pousr]_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9]{16,}|://[^/\s:@]+:[^@\s]+@)")


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False)
    return done.stdout.strip() if done.returncode == 0 else ""


def cell(text: Any, limit: int = 160) -> str:
    """One Markdown table cell: single line, pipes escaped, credential-shaped text dropped."""
    out = re.sub(r"\s+", " ", str(text if text is not None else "")).strip()
    if SECRETISH.search(out):
        return "(withheld: looks like a credential)"
    if len(out) > limit:
        out = out[: limit - 1].rstrip() + "…"
    # "<" would open an HTML tag in running text, but shows literally inside a code span
    spans = re.split(r"(`[^`]*`)", out.replace("|", "\\|"))
    return "".join(p if p.startswith("`") else p.replace("<", "&lt;") for p in spans) or "—"


def code(text: Any, limit: int = 160) -> str:
    """The inside of a code span."""
    return cell(text, limit).replace("&lt;", "<").replace("`", "'")


# --------------------------------------------------------------------------- facts


@dataclass
class Table:
    name: str
    source: str
    columns: list[tuple[str, str, str]] = field(default_factory=list)  # name, type, rules
    constraints: list[str] = field(default_factory=list)
    refs: list[tuple[str, str]] = field(default_factory=list)  # column(s), target table
    primary: list[str] = field(default_factory=list)


@dataclass
class Facts:
    full_name: str
    commit: str = ""
    branch: str = ""
    files: list[str] = field(default_factory=list)
    summary: str = ""
    readme: str = ""
    commands: list[tuple[str, str]] = field(default_factory=list)
    runtimes: list[str] = field(default_factory=list)
    routes: list[tuple[str, str, str]] = field(default_factory=list)
    cell_spec: dict[str, Any] = field(default_factory=dict)
    tables: dict[str, Table] = field(default_factory=dict)
    env: dict[str, str] = field(default_factory=dict)
    hosts: dict[str, str] = field(default_factory=dict)
    schedules: list[tuple[str, str]] = field(default_factory=list)
    packages: set[str] = field(default_factory=set)
    deploys: list[str] = field(default_factory=list)


def usable(path: str) -> bool:
    parts = Path(path).parts
    return not (set(parts[:-1]) & SKIP_PARTS) and not TEST_NAME.search(parts[-1])


def snapshot(repo: Path, target: Path) -> tuple[str, str]:
    """Extract the committed default branch into target. Returns (branch, commit)."""
    ref = git(repo, "rev-parse", "--abbrev-ref", "origin/HEAD") or "HEAD"
    commit = git(repo, "rev-parse", ref)
    if not commit:
        return "", ""
    raw = subprocess.run(["git", "-C", str(repo), "archive", commit], capture_output=True, check=True).stdout
    with tarfile.open(fileobj=BytesIO(raw)) as tar:
        for member in tar.getmembers():
            if member.isfile():  # links can point outside the snapshot; their targets are read in place
                tar.extract(member, target, filter="data")
    return ref.removeprefix("origin/"), commit


# --------------------------------------------------------------------------- SQL


def split_top(body: str) -> list[str]:
    """Split a CREATE TABLE body at top-level commas, respecting parentheses and quotes."""
    out, depth, quote, start = [], 0, "", 0
    for i, ch in enumerate(body):
        if quote:
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            out.append(body[start:i])
            start = i + 1
    out.append(body[start:])
    return [re.sub(r"\s+", " ", part).strip() for part in out if part.strip()]


def balanced(text: str, start: int) -> int:
    """Index just after the parenthesis group that opens at start, or -1."""
    depth, quote = 0, ""
    for i in range(start, len(text)):
        ch = text[i]
        if quote:
            if ch == quote:
                quote = ""
        elif ch == "'":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i + 1
    return -1


NAME = r'(?:[\w{}"`]+\.)?["`]?[\w{}]+["`]?'
CREATE = re.compile(rf"CREATE\s+(?:UNLOGGED\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?({NAME})\s*\(", re.I)
ALTER = re.compile(rf"ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?({NAME})\s+([^;]+);", re.I)
DROP = re.compile(rf"DROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?({NAME})", re.I)
REFERENCES = re.compile(rf"REFERENCES\s+({NAME})", re.I)
TABLE_LEVEL = re.compile(r"^(CONSTRAINT|PRIMARY\s+KEY|FOREIGN\s+KEY|UNIQUE|CHECK|EXCLUDE|LIKE)\b", re.I)
COLUMN_RULE = re.compile(r"\b(NOT\s+NULL|NULL|DEFAULT|CHECK|PRIMARY\s+KEY|UNIQUE|REFERENCES|GENERATED|CONSTRAINT|COLLATE)\b", re.I)


def clean(name: str) -> str:
    return re.sub(r'["`]', "", name).split(".")[-1].lower()


def add_column(table: Table, part: str) -> None:
    match = re.match(r'["`]?(\w+)["`]?\s+(.+)$', part)
    if not match:
        return
    name, rest = match.group(1).lower(), match.group(2)
    rule = COLUMN_RULE.search(rest)
    kind = rest[: rule.start()].strip() if rule else rest.strip()
    rules = rest[rule.start():].strip() if rule else ""
    table.columns = [c for c in table.columns if c[0] != name]
    table.columns.append((name, kind, rules))
    if re.search(r"PRIMARY\s+KEY", rules, re.I):
        table.primary.append(name)
    for target in REFERENCES.findall(rules):
        table.refs.append((name, clean(target)))


def add_part(table: Table, part: str) -> None:
    if not TABLE_LEVEL.match(part):
        add_column(table, part)
        return
    table.constraints.append(part)
    keys = re.search(r"PRIMARY\s+KEY\s*\(([^)]*)\)", part, re.I)
    if keys:
        table.primary = [clean(k.strip()) for k in keys.group(1).split(",")]
    foreign = re.search(r"FOREIGN\s+KEY\s*\(([^)]*)\)", part, re.I)
    target = REFERENCES.search(part)
    if foreign and target:
        table.refs.append((foreign.group(1).replace('"', "").strip(), clean(target.group(1))))


def read_sql(text: str, source: str, tables: dict[str, Table]) -> None:
    """Apply CREATE, ALTER and DROP TABLE in the order they appear."""
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.S)
    text = re.sub(r"--[^\n]*", " ", text)
    events: list[tuple[int, str, re.Match[str]]] = []
    for kind, pattern in (("create", CREATE), ("alter", ALTER), ("drop", DROP)):
        events += [(m.start(), kind, m) for m in pattern.finditer(text)]
    for _, kind, match in sorted(events, key=lambda e: e[0]):
        name = clean(match.group(1))
        if not name or "{" in name:
            continue
        if kind == "drop":
            tables.pop(name, None)
        elif kind == "create":
            end = balanced(text, match.end() - 1)
            if end < 0:
                continue
            parts = split_top(text[match.end(): end - 1])
            if name in tables and tables[name].columns:
                continue  # IF NOT EXISTS repeated by a later migration
            table = Table(name, source)
            for part in parts:
                if (like := re.match(rf"LIKE\s+({NAME})", part, re.I)) and clean(like.group(1)) in tables:
                    table.columns += tables[clean(like.group(1))].columns
                    continue
                add_part(table, part)
            if table.columns:
                tables[name] = table
        elif name in tables:
            alter(tables, tables[name], match.group(2))


def alter(tables: dict[str, Table], table: Table, body: str) -> None:
    for action in split_top(body):
        if m := re.match(r"ADD\s+COLUMN\s+(?:IF\s+NOT\s+EXISTS\s+)?(.+)$", action, re.I):
            add_column(table, m.group(1))
        elif m := re.match(r'DROP\s+COLUMN\s+(?:IF\s+EXISTS\s+)?"?(\w+)', action, re.I):
            gone = m.group(1).lower()
            table.columns = [c for c in table.columns if c[0] != gone]
            table.refs = [r for r in table.refs if r[0] != gone]
        elif m := re.match(r'RENAME\s+(?:COLUMN\s+)?"?(\w+)"?\s+TO\s+"?(\w+)', action, re.I):
            old, new = m.group(1).lower(), m.group(2).lower()
            if old == "to":
                continue
            table.columns = [(new if c[0] == old else c[0], c[1], c[2]) for c in table.columns]
        elif m := re.match(r'RENAME\s+TO\s+"?(\w+)', action, re.I):
            tables[m.group(1).lower()] = tables.pop(table.name, table)
            table.name = m.group(1).lower()
        elif m := re.match(r"DROP\s+CONSTRAINT\s+(?:IF\s+EXISTS\s+)?\"?(\w+)", action, re.I):
            table.constraints = [c for c in table.constraints if not re.match(rf'CONSTRAINT\s+"?{m.group(1)}\b', c, re.I)]
        elif m := re.match(r"ADD\s+(CONSTRAINT\s+.+|PRIMARY\s+KEY.+|FOREIGN\s+KEY.+|UNIQUE.+|CHECK.+)$", action, re.I):
            add_part(table, m.group(1))


def alembic(tree: ast.AST, source: str, tables: dict[str, Table]) -> None:
    """op.create_table("name", sa.Column("x", sa.Text(), nullable=False), ...)"""
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        if node.func.attr != "create_table" or not node.args or not isinstance(node.args[0], ast.Constant):
            continue
        name = str(node.args[0].value).lower()
        table = Table(name, source)
        for arg in node.args[1:]:
            if not (isinstance(arg, ast.Call) and isinstance(arg.func, ast.Attribute)):
                continue
            if arg.func.attr == "Column" and arg.args and isinstance(arg.args[0], ast.Constant):
                kind = ast.unparse(arg.args[1]) if len(arg.args) > 1 else ""
                rules = [f"{k.arg}={ast.unparse(k.value)}" for k in arg.keywords if k.arg]
                column = str(arg.args[0].value)
                table.columns.append((column, re.sub(r"\b(sa|postgresql)\.", "", kind), ", ".join(rules)))
                if "primary_key=True" in rules:
                    table.primary.append(column)
                for target in re.findall(r"ForeignKey\('([\w.]+)\.\w+'", ast.unparse(arg)):
                    table.refs.append((column, target.split(".")[-1]))
            elif arg.func.attr.endswith("Constraint"):
                table.constraints.append(re.sub(r"\bsa\.", "", ast.unparse(arg)))
        if table.columns and name not in tables:
            tables[name] = table


# --------------------------------------------------------------------------- routes


def literal(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(str(v.value) if isinstance(v, ast.Constant) else "{…}" for v in node.values)
    return None


def python_routes(tree: ast.AST, source: str) -> list[tuple[str, str, str]]:
    prefixes: dict[str, str] = {}
    constants: dict[str, str] = {}
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            value = literal(node.value)
            if value and value.startswith("/"):
                constants[node.targets[0].id] = value
            if isinstance(node.value, ast.Call) and ast.unparse(node.value.func).endswith("APIRouter"):
                prefix = next((literal(k.value) for k in node.value.keywords if k.arg == "prefix"), "")
                prefixes[node.targets[0].id] = prefix or ""
    out += compared_paths(tree, source)
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.args):
            continue
        verb = node.func.attr
        owner = ast.unparse(node.func.value)
        if verb not in HTTP and verb not in {"add_api_route", "api_route"}:
            continue
        if not re.search(r"(app|router|api|routes?)$", owner, re.I):
            continue
        first = node.args[0]
        path = literal(first) or (constants.get(first.id) if isinstance(first, ast.Name) else None)
        if path is None or not (path.startswith("/") or path == ""):
            continue
        methods = [verb.upper()]
        if verb not in HTTP:
            listed = next((k.value for k in node.keywords if k.arg == "methods"), None)
            methods = [str(literal(e)) for e in listed.elts] if isinstance(listed, (ast.List, ast.Tuple)) else ["GET"]
        for method in methods:
            out.append((method, prefixes.get(owner, "") + path, f"{source}:{node.lineno}"))
    return out


SERVED = re.compile(r"^/(api|v\d+|health|healthz|ready|readyz|livez|metrics|mcp|webhooks?|hooks?|internal|events|jobs|store)(/|$)")


def compared_paths(tree: ast.AST, source: str) -> list[tuple[str, str, str]]:
    """Routes of a hand-written server: ``method == "GET" and path == "/ready"`` or ``def do_GET``."""
    out: list[tuple[str, str, str]] = []

    def strings(node: ast.AST) -> list[str]:
        items = node.elts if isinstance(node, (ast.Tuple, ast.List, ast.Set)) else [node]
        return [v for v in map(literal, items) if v and SERVED.match(v)]

    def visit(node: ast.AST, verb: str) -> None:
        if isinstance(node, ast.FunctionDef) and node.name.startswith("do_"):
            verb = node.name[3:]
        if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And):
            for part in node.values:
                if isinstance(part, ast.Compare) and re.search(r"(method|command)$", ast.unparse(part.left)):
                    named = literal(part.comparators[0])
                    if named and named.lower() in HTTP and isinstance(part.ops[0], ast.Eq):
                        verb = named
        if isinstance(node, ast.Compare) and re.search(r"\bpath\b", ast.unparse(node.left)) and isinstance(node.ops[0], (ast.Eq, ast.In)):
            out.extend((verb, p, f"{source}:{node.lineno}") for p in strings(node.comparators[0]))
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "startswith" and node.args
              and re.search(r"\bpath$", ast.unparse(node.func.value))):
            out.extend((verb, p.rstrip("/") + "/…", f"{source}:{node.lineno}") for p in strings(node.args[0]))
        for child in ast.iter_child_nodes(node):
            visit(child, verb)

    visit(tree, "ANY")
    return out


JS_ROUTE = re.compile(r"\b(\w*(?:app|router|api|server|routes?))\.(get|post|put|patch|delete)\(\s*[`'\"](/[^`'\"\s]*)[`'\"]", re.I)
JS_PATH = re.compile(r"(?:pathname|path|url\.pathname)\s*===?\s*[`'\"](/[^`'\"\s]*)[`'\"]")
GO_ROUTE = re.compile(r"\.(?:HandleFunc|Handle|Get|Post|Put|Patch|Delete|GET|POST|PUT|PATCH|DELETE)\(\s*\"(?:(GET|POST|PUT|PATCH|DELETE)\s+)?(/[^\"]*)\"")
NEXT_ROUTE = re.compile(r"(?:^|/)app/(.*?)/?route\.(?:ts|js)$")
NEXT_METHOD = re.compile(r"export\s+(?:async\s+)?(?:function|const)\s+(GET|POST|PUT|PATCH|DELETE)\b")


def script_routes(text: str, source: str) -> list[tuple[str, str, str]]:
    def line(pos: int) -> int:
        return text.count("\n", 0, pos) + 1

    if match := NEXT_ROUTE.search(source):
        path = "/" + "/".join(p for p in match.group(1).split("/") if p and not re.match(r"^\(.*\)$", p))
        return [(m.group(1), path, f"{source}:{line(m.start())}") for m in NEXT_METHOD.finditer(text)]
    out = [(m.group(2).upper(), m.group(3), f"{source}:{line(m.start())}") for m in JS_ROUTE.finditer(text)]
    if source.endswith(".go"):
        for m in GO_ROUTE.finditer(text):
            verb = m.group(1) or re.match(r"\.(\w+)", m.group(0)).group(1).upper()  # type: ignore[union-attr]
            out.append((verb if verb.lower() in HTTP else "ANY", m.group(2), f"{source}:{line(m.start())}"))
    elif not source.endswith((".tsx", ".jsx")):
        out += [("ANY", m.group(1), f"{source}:{line(m.start())}") for m in JS_PATH.finditer(text)]
    return out


# --------------------------------------------------------------------------- one repository

ENV_USE = re.compile(
    r"(?:environ(?:\.get)?[\[(]\s*|getenv\(\s*|Getenv\(\s*)[\"']([A-Z][A-Z0-9_]{2,})[\"']"
    r"|process\.env\.([A-Z][A-Z0-9_]{2,})|process\.env\[[\"']([A-Z][A-Z0-9_]{2,})[\"']\]|\benv\.([A-Z][A-Z0-9_]{2,})\b"
)
URL = re.compile(r"https?://([a-z0-9](?:[a-z0-9.-]*[a-z0-9])?\.[a-z]{2,})", re.I)


def first_paragraph(text: str) -> str:
    text = re.sub(r"\A---\n.*?\n---\n", "", text, flags=re.S)
    text = re.sub(r"<!--.*?-->", "", text, flags=re.S)
    for block in re.split(r"\n\s*\n", text):
        block = block.strip()
        if not block or re.match(r"^(#|!\[|\[!\[|```|\||<|---|- |\* |> \[!)", block):
            continue
        block = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", block.lstrip("> "))
        return re.sub(r"[*`_]{1,2}(\S(?:.*?\S)?)[*`_]{1,2}", r"\1", block)
    return ""


def read_commands(root: Path, facts: Facts) -> None:
    for name in ("Taskfile.yml", "Taskfile.yaml"):
        if (root / name).is_file():
            try:
                tasks = (yaml.safe_load((root / name).read_text()) or {}).get("tasks") or {}
            except yaml.YAMLError:
                tasks = {}
            for key, spec in tasks.items():
                facts.commands.append((f"task {key}", (spec or {}).get("desc", "") if isinstance(spec, dict) else ""))
    for package in sorted(root.glob("**/package.json")):
        rel = package.relative_to(root)
        if not usable(str(rel)) or len(rel.parts) > 4:
            continue
        try:
            data = json.loads(package.read_text())
        except ValueError:
            continue
        where = "" if len(rel.parts) == 1 else f" --prefix {rel.parent}"
        for key in ("dev", "build", "test", "lint", "typecheck", "check", "db:migrate", "deploy"):
            if key in (data.get("scripts") or {}):
                facts.commands.append((f"npm{where} run {key}", data["scripts"][key]))
        deps = {**(data.get("dependencies") or {}), **(data.get("devDependencies") or {})}
        facts.packages |= set(deps)
        for lib in ("next", "hono", "express", "react", "react-native", "expo", "vite", "astro", "three", "fastify", "drizzle-orm", "prisma"):
            if lib in deps:
                facts.runtimes.append(f"{lib} {str(deps[lib]).lstrip('^~')}")
    for project in sorted(root.glob("**/pyproject.toml")):
        rel = project.relative_to(root)
        if not usable(str(rel)) or len(rel.parts) > 4:
            continue
        try:
            data = tomllib.loads(project.read_text())
        except tomllib.TOMLDecodeError:
            continue
        meta = data.get("project") or {}
        if meta.get("requires-python"):
            facts.runtimes.append(f"python {meta['requires-python']}")
        if len(rel.parts) == 1 and meta.get("description"):
            facts.summary = facts.summary or meta["description"]
        for key, target in (meta.get("scripts") or {}).items():
            facts.commands.append((key, f"entry point {target}"))
        for dep in meta.get("dependencies") or []:
            pin = re.match(r"([\w-]+)[^@]*(?:@.*?/v([\d.]+)/)?", dep)
            if pin and pin.group(1).lower() in {"fastapi", "platform-cellkit", "sqlalchemy", "django", "flask", "starlette", "alembic"}:
                facts.runtimes.append(pin.group(1) + (f" {pin.group(2)}" if pin.group(2) else ""))
            for owned in re.findall(r"github\.com/(bookchaowalit[\w-]*/[\w.-]+?)(?:\.git|/|@|$)", dep):
                facts.packages.add(owned)
    if (root / "go.mod").is_file() or list(root.glob("*/go.mod")):
        facts.runtimes.append("go")


def read_deploy(root: Path, facts: Facts) -> None:
    for path in facts.files:
        name = path.rsplit("/", 1)[-1]
        if path.startswith(".github/workflows/"):
            text = (root / path).read_text(errors="replace")
            for cron in re.findall(r"cron:\s*['\"]([^'\"]+)['\"]", text):
                facts.schedules.append((cron, path))
            on = "pull_request" if "pull_request" in text else ""
            if re.search(r"railway up|vercel .*--prod|wrangler deploy", text):
                facts.deploys.append(f"`{path}` deploys")
            elif on:
                facts.deploys.append(f"`{path}` checks pull requests")
        elif name in {"wrangler.toml", "wrangler.jsonc", "vercel.json", "railway.json", "railway.toml", "Dockerfile", "docker-compose.yml",
                      "render.yaml", "fly.toml"} or path == ".railway/railway.ts":
            if usable(path):
                facts.deploys.append(f"`{path}`")
                text = (root / path).read_text(errors="replace")
                for cron in re.findall(r"[\"']((?:[\d*/,-]+\s+){4}[\d*/,A-Z-]+)[\"']", text):
                    facts.schedules.append((cron, path))


def read_repo(full_name: str, repo: Path) -> Facts:
    facts = Facts(full_name)
    with tempfile.TemporaryDirectory(prefix="repo-card-") as tmp:
        root = Path(tmp)
        facts.branch, facts.commit = snapshot(repo, root)
        if not facts.commit:
            return facts
        facts.files = sorted(git(repo, "ls-tree", "-r", "--name-only", facts.commit).splitlines())
        facts.files = [f for f in facts.files if (root / f).is_file() and not (root / f).is_symlink()]
        if (root / "README.md").is_file():
            facts.readme = (root / "README.md").read_text(errors="replace")
            facts.summary = first_paragraph(facts.readme)
        read_commands(root, facts)
        read_deploy(root, facts)
        if (root / "cell.yaml").is_file():
            facts.cell_spec = yaml.safe_load((root / "cell.yaml").read_text()) or {}
        postgres = any(f.endswith(".sql") and "postgres" in f and usable(f) for f in facts.files)
        for path in facts.files:
            if postgres and "sqlite" in path:
                continue  # the schema of the retired SQLite copy, kept for imports
            if path.endswith(".sql") and usable(path) and "rollback" not in path and "down" not in Path(path).stem.split("."):
                read_sql((root / path).read_text(errors="replace"), path, facts.tables)
        for path in facts.files:
            suffix = Path(path).suffix
            if not usable(path):
                continue
            if re.search(r"\.env\.(example|sample|template)$", path):
                for key in re.findall(r"^\s*#?\s*([A-Z][A-Z0-9_]{2,})=", (root / path).read_text(errors="replace"), re.M):
                    facts.env.setdefault(key, path)
                continue
            if suffix not in CODE or (root / path).stat().st_size > MAX_FILE:
                continue
            text = (root / path).read_text(errors="replace")
            for match in ENV_USE.finditer(text):
                key = next(g for g in match.groups() if g)
                if key not in ENV_NOISE:
                    facts.env.setdefault(key, path)
            for host in URL.findall(text):
                if not HOST_NOISE.search(host.lower()):
                    facts.hosts.setdefault(host.lower(), path)
            if suffix == ".py":
                try:
                    tree = ast.parse(text)
                except SyntaxError:
                    continue
                facts.routes += python_routes(tree, path)
                alembic(tree, path, facts.tables)
                for node in ast.walk(tree):
                    value = literal(node)
                    if value and "CREATE TABLE" in value.upper():
                        read_sql(value.replace("{…}.", ""), path, facts.tables)
            elif suffix != ".sh":
                facts.routes += script_routes(text, path)
                if "CREATE TABLE" in text:
                    for chunk in re.findall(r"`([^`]*CREATE TABLE[^`]*)`", text, re.S):
                        read_sql(chunk, path, facts.tables)
    seen: set[tuple[str, str]] = set()
    unique = []
    for method, path, source in facts.routes:
        if (method, path) not in seen and not (method == "ANY" and any(p == path for _, p in seen)):
            seen.add((method, path))
            unique.append((method, path, source))
    facts.routes = sorted(unique, key=lambda r: (r[1], r[0]))
    return facts


# --------------------------------------------------------------------------- registry


@dataclass
class Hub:
    root: Path
    systems: list[dict[str, Any]]
    roadmap: dict[str, dict[str, Any]]
    shared: dict[str, dict[str, Any]]

    def clone(self, full_name: str, rel: str = "") -> Path | None:
        rel = rel or str((self.roadmap.get(full_name) or {}).get("local_path") or "")
        path = self.root / rel if rel else None
        return path if path and (path / ".git").exists() else None


def load_hub(root: Path, registry: Path) -> Hub:
    reg = registry / "registries"

    def read(path: Path) -> dict[str, Any]:
        return yaml.safe_load(path.read_text()) or {}

    roadmap: dict[str, dict[str, Any]] = {}
    for path in sorted((registry / "roadmaps").glob("*.yaml")):
        for row in read(path).get("repos") or []:
            roadmap[row["full_name"]] = row
    return Hub(root, read(reg / "online-systems.yaml")["systems"], roadmap, read(reg / "shared-platform.yaml").get("systems") or {})


def slug(full_name: str) -> str:
    return full_name.split("/", 1)[1]


def system_url(row: dict[str, Any]) -> str:
    return str(row.get("url") or "").rstrip("/")


# --------------------------------------------------------------------------- rendering


def head(title: str, description: str, tags: list[str], related: list[str]) -> list[str]:
    return ["---", f"title: {json.dumps(title, ensure_ascii=False)}", "status: generated",
            f"tags: [{', '.join(tags)}]", f"description: {json.dumps(cell(description, 200), ensure_ascii=False)}",
            f"related: [{', '.join(related)}]", "---", "",
            "<!-- Generated by platform-ops-cli:architecture/scripts/repo_cards.py. Do not edit: change the code or the registry. -->", ""]


def cell_resources(spec: dict[str, Any]) -> list[tuple[str, str, str, dict[str, Any]]]:
    out = []
    for name, raw in (spec.get("resources") or {}).items():
        out.append((name, raw.get("plural", name + "s"), raw.get("table", name.replace("-", "_") + "s"), raw))
    return out


def cell_rules(spec: dict[str, Any]) -> list[str]:
    rules = []
    for name, _, _, raw in cell_resources(spec):
        for key, info in (raw.get("fields") or {}).items():
            facts = []
            if info.get("values"):
                facts.append("one of " + ", ".join(map(str, info["values"])))
            if info.get("min") is not None or info.get("max") is not None:
                bounds = (("at least", info.get("min")), ("at most", info.get("max")))
                facts.append(" and ".join(f"{word} {value}" for word, value in bounds if value is not None))
            if info.get("pattern"):
                facts.append(f"matches `{info['pattern']}`")
            if info.get("unique"):
                facts.append("unique")
            if info.get("references"):
                refused = f", refused when its status is {', '.join(info['refuse_status'])}" if info.get("refuse_status") else ""
                facts.append(f"must exist in cell `{info['references']}`{refused}")
            if info.get("to"):
                facts.append(f"points at `{info['to']}` (deleting a referenced row answers 409)")
            if facts:
                rules.append(f"- `{name}.{key}`{' (required)' if info.get('required') else ''}: {cell('; '.join(facts), 400)}")
        for keys in raw.get("unique") or []:
            rules.append(f"- `{name}`: unique together ({', '.join(keys)})")
        for pair in raw.get("ranges") or []:
            rules.append(f"- `{name}`: `{pair[0]}` <= `{pair[1]}` when both are set (API check)")
    return rules


def table_rules(tables: dict[str, Table]) -> list[str]:
    rules = []
    for table in sorted(tables.values(), key=lambda t: t.name):
        for name, _, text in table.columns:
            if m := re.search(r"\bCHECK\s*(\(.*)$", text, re.I):
                end = balanced(m.group(1), 0)
                rules.append(f"- `{table.name}.{name}`: `{code(m.group(1)[1: end - 1] if end > 0 else m.group(1), 220)}`")
        for text in table.constraints:
            if re.search(r"\b(CHECK|UNIQUE|EXCLUDE)\b", text, re.I):
                rules.append(f"- `{table.name}`: `{code(text, 260)}`")
    return rules


DOC_GROUPS = (
    ("Runbook", re.compile(r"(runbook|rollback|incident)", re.I)),
    ("Decision", re.compile(r"(^|/)(adr|decisions?)[-/]|ADR-\d+", re.I)),
    ("Spec", re.compile(r"^specs/.*spec\.md$")),
    ("Document pack", re.compile(r"^(DOCPACK|docpack)/\d.*\.md$")),
    ("API contract", re.compile(r"(^API\.md$|openapi|^contracts?/)", re.I)),
    ("Entry", re.compile(r"^(README|AGENTS|PRODUCT|DESIGN|REVIEW|CONTRIBUTING)\.md$")),
)


def documents(files: list[str]) -> list[str]:
    grouped: dict[str, list[str]] = defaultdict(list)
    for path in files:
        if not path.endswith((".md", ".json", ".yaml", ".yml")) or not usable(path):
            continue
        for label, pattern in DOC_GROUPS:
            if pattern.search(path) and (path.endswith(".md") or label == "API contract"):
                grouped[label].append(path)
                break
    lines = []
    for label, _ in reversed(DOC_GROUPS):
        found = grouped.get(label) or []
        if found:
            more = f" (+{len(found) - 12} more)" if len(found) > 12 else ""
            lines.append(f"- {label}: " + ", ".join(f"`{p}`" for p in found[:12]) + more)
    return lines


def render_card(facts: Facts, hub: Hub, edges: list[tuple[str, str, str]]) -> str:
    name = slug(facts.full_name)
    road = hub.roadmap.get(facts.full_name) or {}
    rows = [s for s in hub.systems if isinstance(s.get("repo"), dict) and s["repo"].get("name") == facts.full_name]
    purpose = (facts.summary if rows and len(facts.summary) > 40 else "") or road.get("purpose") or facts.summary or "No purpose recorded."
    out = head(name, str(purpose), ["kb", "repository-card", "generated"], ["../README.md", "../SYSTEMS.md"])
    out += [f"# {name}", "", cell(purpose, 600), "",
            f"- Repository: `{facts.full_name}` ({road.get('visibility', 'visibility not recorded')}), branch `{facts.branch}`, read at `{facts.commit[:10]}`",
            f"- Clone (from the hub root): `{road.get('local_path') or (rows[0]['repo'].get('path') if rows else 'not in the clone plan')}`",
            f"- Lifecycle: {road.get('lifecycle', 'not recorded')}, tier {road.get('tier', 'not recorded')}"]
    if facts.runtimes:
        out.append("- Stack: " + ", ".join(dict.fromkeys(facts.runtimes)))
    if rows:
        out += ["", "## Runs as", "", "| system | status | host | address | health | data | sign-in | backup |", "|---|---|---|---|---|---|---|---|"]
        for row in rows:
            host, data, extra = row.get("host") or {}, row.get("data") or {}, hub.shared.get(row["id"]) or {}
            place = "/".join(str(v) for v in (host.get("provider"), host.get("project"), host.get("mode")) if v)
            store = ":".join(str(v) for v in (data.get("provider"), data.get("project")) if v) if isinstance(data, dict) else str(data)
            out.append("| " + " | ".join(cell(v, 200) for v in (
                row["id"], row.get("status"), place, system_url(row), row.get("health"), store,
                (extra.get("security") or {}).get("auth"), (extra.get("backup") or {}).get("status"))) + " |")
        for row in rows:
            if row.get("notes"):
                out.append(f"\nRegistry note on `{row['id']}`: {cell(row['notes'], 500)}")
            if row.get("runbook"):
                out.append(f"\nRunbook of `{row['id']}`: `{row['runbook']}`")
    out += ["", "## Work on it", ""]
    entry = [f for f in ("AGENTS.md", "README.md") if f in facts.files]
    out.append(f"Read first: {', '.join(f'`{f}`' for f in entry) or 'no AGENTS.md or README.md'}.")
    if facts.commands:
        out += ["", "| command | what it runs |", "|---|---|"] + [f"| `{code(c, 90)}` | {cell(d, 120)} |" for c, d in facts.commands[:24]]
        if len(facts.commands) > 24:
            out.append(f"\n{len(facts.commands) - 24} more commands are in the repository.")
    if facts.deploys:
        out += ["", "Build and deploy files: " + ", ".join(dict.fromkeys(facts.deploys)) + "."]
    if facts.schedules:
        out += ["", "Schedules (UTC): " + "; ".join(f"`{c}` ({p})" for c, p in dict.fromkeys(facts.schedules)) + "."]
    out += ["", "## API", ""]
    resources = cell_resources(facts.cell_spec)
    if resources:
        out += [f"Cell `{facts.cell_spec.get('cell')}`: each resource has the [standard cell routes](../API-CONVENTIONS.md#standard-cell-routes) "
                "under `/v1/<plural>`; permissions are `<cell>.<resource>:read|write|delete`.", "",
                "| resource | plural | table | filters |", "|---|---|---|---|"]
        out += [f"| {n} | `{p}` | `{t}` | {', '.join(raw.get('filters') or []) or '—'} |" for n, p, t, raw in resources]
        out.append("")
    if facts.routes:
        out += ["Routes declared in code:" if not resources else "Extra routes declared in code:", "", "| method | path | declared in |", "|---|---|---|"]
        out += [f"| {m} | `{code(p, 120)}` | `{s}` |" for m, p, s in facts.routes[:MAX_ROUTES]]
        if len(facts.routes) > MAX_ROUTES:
            out.append(f"\n{len(facts.routes) - MAX_ROUTES} more routes are in the code.")
    elif not resources:
        out.append("No HTTP route found by static reading.")
    out += ["", "## Data", ""]
    if facts.tables:
        listed = sorted(facts.tables)
        out.append(f"{len(listed)} tables, columns and relationships in the [data dictionary](../data/{name}.md): "
                   + ", ".join(f"`{t}`" for t in listed[:60]) + (" …" if len(listed) > 60 else "") + ".")
    else:
        out.append("No table definition found in this repository.")
    rules = cell_rules(facts.cell_spec) or table_rules(facts.tables)
    out += ["", "## Business rules the code enforces", ""]
    out += rules[:60] or ["None found in declarations; read the services and tests."]
    if len(rules) > 60:
        out.append(f"\n{len(rules) - 60} more rules are in the [data dictionary](../data/{name}.md).")
    out += ["", "## Integrations", ""]
    calls = [e for e in edges if e[0] == facts.full_name]
    called = [e for e in edges if e[1] == facts.full_name]
    out.append("- Calls: " + (", ".join(f"[{slug(t)}]({slug(t)}.md)" for t in dict.fromkeys(e[1] for e in calls)) or "no owned service found"))
    out.append("- Called by: " + (", ".join(f"[{slug(t)}]({slug(t)}.md)" for t in dict.fromkeys(e[0] for e in called)) or "no owned caller found"))
    outside = sorted(h for h in facts.hosts if not h.endswith("bookchaowalit.com") and not re.search(r"\.(up\.railway\.app|workers\.dev|vercel\.app)$", h))
    if outside:
        out.append("- Outside hosts named in code: " + ", ".join(f"`{h}`" for h in outside[:40]) + (f" (+{len(outside) - 40} more)" if len(outside) > 40 else ""))
    if facts.env:
        names = sorted(facts.env)
        out.append(f"- Settings read ({len(names)} names, values are in Infisical or the host): " + ", ".join(f"`{n}`" for n in names[:60])
                   + (f" (+{len(names) - 60} more)" if len(names) > 60 else ""))
    docs = documents(facts.files)
    out += ["", "## Documents in the repository", ""] + (docs or ["None besides code."])
    return "\n".join(out) + "\n"


def render_data(facts: Facts) -> str:
    name = slug(facts.full_name)
    out = head(f"{name} data dictionary", f"Tables, columns, constraints and relationships of {facts.full_name}, read from its migrations.",
               ["kb", "data-dictionary", "erd", "generated"], [f"../repos/{name}.md"])
    out += [f"# {name}: data dictionary", "", f"Read from the migrations of `{facts.full_name}` at `{facts.commit[:10]}`; the live database was not queried.", ""]
    links = sorted({(t.name, target, re.sub(r"\bworkspace_id\s*,\s*|\s*,\s*workspace_id\b", "", column)) for t in facts.tables.values() for column, target in t.refs})
    if links:
        out += ["## Entity relationships", "", "```mermaid", "erDiagram"]
        out += [f'    {b} ||--o{{ {a} : "{re.sub(r"[^\w ,]", "", c)}"' for a, b, c in links] + ["```", ""]
    else:
        out += ["No foreign key is declared between these tables.", ""]
    if resources := cell_resources(facts.cell_spec):
        outside = [(n, k, i["references"]) for n, _, _, raw in resources for k, i in (raw.get("fields") or {}).items() if i.get("references")]
        if outside:
            out += ["References to other cells (checked on write, no database foreign key):", ""]
            out += [f"- `{n}.{k}` -> `{ref}`" for n, k, ref in outside] + [""]
    for table in sorted(facts.tables.values(), key=lambda t: t.name):
        out += [f"## {table.name}", "", f"Source `{table.source}`" + (f"; key ({', '.join(dict.fromkeys(table.primary))})" if table.primary else "") + ".", "",
                "| column | type | rules |", "|---|---|---|"]
        out += [f"| `{c}` | {cell(k, 80)} | {cell(r, 260)} |" for c, k, r in table.columns]
        extra = [c for c in table.constraints if not re.match(r"PRIMARY\s+KEY", c, re.I)]
        if extra:
            out += [""] + [f"- `{code(c, 320)}`" for c in extra]
        out.append("")
    return "\n".join(out).rstrip() + "\n"


def find_edges(all_facts: dict[str, Facts], hub: Hub) -> list[tuple[str, str, str]]:
    """(caller, callee, evidence): a registered host in code, an owned package, or a named service setting."""
    hosts: dict[str, str] = {}
    settings: dict[str, str] = {}
    for row in hub.systems:
        repo = row.get("repo")
        if not isinstance(repo, dict) or not repo.get("name"):
            continue
        host = urlsplit(system_url(row)).hostname
        if host:
            hosts[host.lower()] = repo["name"]
        settings[f"EMPIRE_{row['id'].upper().replace('-', '_')}_API"] = repo["name"]
    names = {slug(n): n for n in all_facts}
    edges: dict[tuple[str, str], str] = {}
    for full_name, facts in all_facts.items():
        for host, source in sorted(facts.hosts.items()):
            if host in hosts and hosts[host] != full_name:
                edges.setdefault((full_name, hosts[host]), f"host `{host}` in `{source}`")
        for key, source in sorted(facts.env.items()):
            if key in settings and settings[key] != full_name:
                edges.setdefault((full_name, settings[key]), f"setting `{key}` in `{source}`")
        for package in sorted(facts.packages):
            owned = package if package in all_facts else names.get(package.split("/")[-1]) if package.startswith("@bookchaowalit") else None
            if owned and owned != full_name:
                edges.setdefault((full_name, owned), "pinned package")
    return sorted((a, b, why) for (a, b), why in edges.items())


def render_edges(edges: list[tuple[str, str, str]], hub: Hub) -> str:
    out = head("Dependency map", "Which owned repository calls or pins which, with the evidence for each edge.", ["kb", "dependencies", "generated"],
               ["README.md", "SYSTEMS.md"])
    out += ["# Dependency map", "", "An edge means the caller's code names the other system's address or setting, or pins its package. It does not prove "
            "traffic. A call whose address exists only in the host's settings under another name is missing.", ""]
    inbound: dict[str, set[str]] = defaultdict(set)
    for a, b, _ in edges:
        inbound[b].add(a)
    out += ["## Most depended on", "", "| repository | callers |", "|---|---|"]
    out += [f"| [{slug(n)}](repos/{slug(n)}.md) | {len(c)} |" for n, c in sorted(inbound.items(), key=lambda i: (-len(i[1]), i[0]))[:15]]
    out += ["", "## Every edge", "", "| caller | uses | evidence |", "|---|---|---|"]
    out += [f"| [{slug(a)}](repos/{slug(a)}.md) | [{slug(b)}](repos/{slug(b)}.md) | {cell(w, 200)} |" for a, b, w in edges]
    declared = [(i, r["consumers"]) for i, r in sorted(hub.shared.items()) if isinstance(r, dict) and r.get("consumers")]
    if declared:
        out += ["", "## Consumers recorded in the registry", "", "| system | consumers |", "|---|---|"]
        out += [f"| {i} | {cell(', '.join(map(str, c)) if isinstance(c, list) else c, 300)} |" for i, c in declared]
    return "\n".join(out) + "\n"


def render_systems(hub: Hub, carded: set[str]) -> str:
    out = head("Systems", "Every registered system: status, host, address and the card of its repository.", ["kb", "systems", "inventory", "generated"], ["README.md"])
    counts: dict[str, int] = defaultdict(int)
    for row in hub.systems:
        counts[str(row.get("status"))] += 1
    out += ["# Systems", "", f"{len(hub.systems)} systems in the hub registry (`online-systems.yaml`): " + ", ".join(f"{n} {s}" for s, n in sorted(counts.items())) + ".", "",
            "Status is what the registry records. For live health run `python3 infra/scripts/platform/systems_status.py` in the hub.", "",
            "| id | what | status | host | address | card |", "|---|---|---|---|---|---|"]
    for row in sorted(hub.systems, key=lambda r: r["id"]):
        repo = row.get("repo") if isinstance(row.get("repo"), dict) else {}
        name = (repo or {}).get("name") or ""
        card = f"[{slug(name)}](repos/{slug(name)}.md)" if name in carded else cell(name)
        out.append(f"| {row['id']} | {cell(row.get('name'), 70)} | {cell(row.get('status'))} | {cell((row.get('host') or {}).get('provider'))} | {cell(system_url(row), 90)} | {card} |")
    return "\n".join(out) + "\n"


UNBUILT = re.compile(r"contract[- ]only|local scaffold|scaffold only|not (?:yet )?(?:deployed|implemented)|no production|implemented-local", re.I)


def find_drift(all_facts: dict[str, Facts], hub: Hub, docs: Path) -> list[tuple[str, str, str]]:
    """(where, what the text says, what the code or registry shows): contradictions a machine can see."""
    out = []
    for row in hub.systems:
        name = (row.get("repo") or {}).get("name") if isinstance(row.get("repo"), dict) else None
        facts, road = all_facts.get(name or ""), hub.roadmap.get(name or "") or {}
        ident, status = row["id"], row.get("status")
        if status == "online" and name and not road:
            out.append((f"registry `{ident}`", f"no roadmap row for `{name}`", "the system is online"))
        if status == "online" and (said := UNBUILT.search(str(road.get("purpose") or ""))):
            out.append((f"roadmap row `{name}`", f"purpose says \"{said.group(0)}\"", f"system `{ident}` is online"))
        if status == "archived" and road.get("lifecycle") == "active":
            out.append((f"roadmap row `{name}`", "lifecycle is active", f"system `{ident}` is archived"))
        if facts and status == "online" and (said := UNBUILT.search(facts.readme[:2500])):
            out.append((f"`{name}` README.md", f"says \"{said.group(0)}\"", f"system `{ident}` is online"))
        runbook = str(row.get("runbook") or "")
        if runbook.startswith(("docs/", "operations/", "systems/")) and not (docs / runbook).is_file():
            out.append((f"registry `{ident}`", f"runbook `{runbook}`", "no such document"))
    return sorted(set(out))


def render_drift(drift: list[tuple[str, str, str]]) -> str:
    out = head("Contradictions found by the generator", "Places where the registry or a README disagrees with the code or the registered status.",
               ["kb", "drift", "generated"], ["README.md", "CONTRADICTIONS.md"])
    out += ["# Contradictions found by the generator", "", "Trust the right-hand column. Fix the text at its source; the row disappears on the next run. "
            "Contradictions found by hand are in [CONTRADICTIONS.md](CONTRADICTIONS.md).", ""]
    out += ["| where | what it says | what is true |", "|---|---|---|"] if drift else ["None."]
    out += [f"| {cell(a, 120)} | {cell(b, 160)} | {cell(c, 160)} |" for a, b, c in drift]
    return "\n".join(out) + "\n"


def render_repositories(hub: Hub, carded: set[str], missing: list[str]) -> str:
    out = head("Repositories", "Every registered repository in one line, grouped by owner.", ["kb", "repositories", "inventory", "generated"], ["README.md"])
    out += ["# Repositories", "", f"{len(hub.roadmap)} repositories in the hub roadmaps, {len(carded)} with a card. Search this page; do not load it whole.", ""]
    groups: dict[str, list[str]] = defaultdict(list)
    for name in set(hub.roadmap) | carded:
        groups[name.split("/")[0]].append(name)
    for owner in sorted(groups):
        out += [f"## {owner}", "", "| repository | lifecycle | purpose |", "|---|---|---|"]
        for name in sorted(groups[owner]):
            row = hub.roadmap.get(name) or {}
            label = f"[{slug(name)}](repos/{slug(name)}.md)" if name in carded else slug(name)
            out.append(f"| {label} | {cell(row.get('lifecycle'))} | {cell(row.get('purpose'), 130)} |")
        out.append("")
    if missing:
        out += ["## No clone found", "", ", ".join(f"`{m}`" for m in missing), ""]
    return "\n".join(out).rstrip() + "\n"


# --------------------------------------------------------------------------- main


def fetch(clones: list[Path]) -> list[str]:
    """Update the remote refs of every clone, a few at a time. Returns the ones that could not be updated."""
    def one(path: Path) -> str:
        try:
            done = subprocess.run(["git", "-C", str(path), "fetch", "--quiet", "origin"], capture_output=True, check=False,
                                  timeout=180, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
        except subprocess.TimeoutExpired:
            return path.name
        return "" if done.returncode == 0 else path.name

    with ThreadPoolExecutor(max_workers=8) as pool:
        return [name for name in pool.map(one, clones) if name]


def build(hub: Hub, docs: Path, update: bool = False) -> tuple[dict[str, str], list[str]]:
    paths: dict[str, str] = {}
    for name, row in hub.roadmap.items():
        paths[name] = str(row.get("local_path") or "")
    for system in hub.systems:
        repo = system.get("repo")
        if isinstance(repo, dict) and repo.get("name"):
            paths[repo["name"]] = paths.get(repo["name"]) or str(repo.get("path") or "")
    if update:
        behind = fetch([c for c in (hub.clone(n, p) for n, p in sorted(paths.items())) if c])
        if behind:
            print(f"WARN: not updated, read as last fetched: {', '.join(behind)}", file=sys.stderr)
    all_facts: dict[str, Facts] = {}
    missing = []
    for name in sorted(paths):
        clone = hub.clone(name, paths[name])
        facts = read_repo(name, clone) if clone else None
        if facts and facts.commit:
            all_facts[name] = facts
        else:
            missing.append(name)
    slugs: dict[str, str] = {}
    for name in all_facts:
        if slug(name) in slugs:
            raise SystemExit(f"repo_cards: {name} and {slugs[slug(name)]} would share one card")
        slugs[slug(name)] = name
    edges = find_edges(all_facts, hub)
    pages = {
        "SYSTEMS.md": render_systems(hub, set(all_facts)),
        "REPOSITORIES.md": render_repositories(hub, set(all_facts), missing),
        "DEPENDENCIES.md": render_edges(edges, hub),
        "DRIFT.md": render_drift(find_drift(all_facts, hub, docs)),
    }
    for name, facts in all_facts.items():
        pages[f"repos/{slug(name)}.md"] = render_card(facts, hub, edges)
        if facts.tables:
            pages[f"data/{slug(name)}.md"] = render_data(facts)
    return pages, missing


COMMIT_LINE = re.compile(r"(read|at) (at )?`[0-9a-f]{10}`")


def same(old: str, new: str) -> bool:
    """Equal apart from the commit id, so a commit that changes no fact rewrites nothing."""
    return COMMIT_LINE.sub("", old) == COMMIT_LINE.sub("", new)


def apply(pages: dict[str, str], out: Path, check: bool) -> tuple[list[str], list[str]]:
    changed = []
    for rel, text in sorted(pages.items()):
        target = out / rel
        if target.is_file() and same(target.read_text(), text):
            continue
        changed.append(rel)
        if not check:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
    gone = [str(p.relative_to(out)) for folder in ("repos", "data") for p in sorted((out / folder).glob("*.md")) if str(p.relative_to(out)) not in pages]
    if not check:
        for rel in gone:
            (out / rel).unlink()
    return changed, gone


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--hub", type=Path, default=Path(os.environ.get("SOLO_HUB_ROOT") or Path.home() / "code/bookchaowalit-empire"),
                        help="hub checkout that holds the clones")
    parser.add_argument("--registry", type=Path, help="repository-catalog folder (default: the hub's; point it at the hub's main copy)")
    parser.add_argument("--out", type=Path, required=True, help="architecture-docs working copy")
    parser.add_argument("--fetch", action="store_true", help="git fetch every clone first")
    parser.add_argument("--check", action="store_true", help="write nothing; exit 1 when a card is stale")
    args = parser.parse_args(argv)
    warnings.simplefilter("ignore", SyntaxWarning)  # from the repositories' own code
    registry = args.registry or args.hub / "repository-catalog"
    if not (registry / "registries" / "online-systems.yaml").is_file():
        print(f"repo_cards: no registry at {registry}", file=sys.stderr)
        return 2
    pages, missing = build(load_hub(args.hub, registry), args.out, args.fetch)
    out = args.out / "docs" / "kb"
    changed, gone = apply(pages, out, args.check)
    print(f"{len(pages)} pages, {len(changed)} changed, {len(gone)} removed, {len(missing)} repositories without a clone")
    for rel in (changed + gone)[:20]:
        print(f"  {rel}")
    return 1 if args.check and (changed or gone) else 0


if __name__ == "__main__":
    sys.exit(main())
