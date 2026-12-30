#!/usr/bin/env python3
"""Build the application catalog for BA and SA: every application, its modules, flows and details.

One page answers "how many modules and flows does each application have, and what are they". Each
application is read at one of three levels, and the page always says which:

- `read`: `DOCPACK/flows.yaml` in the repository, written by reading the code. Its code and test
  references are checked, and screens or Next.js routes that no flow claims are listed.
- `cell`: `cell.yaml` of a platform-cellkit service. The kit gives every resource the same operations, so
  modules (resources), flows and field rules follow from the declaration.
- `scan`: only what a scan finds (screens, API operations, schedules, tables, the process diagram).
  Modules and flows of these applications are not counted: a path is not a flow.

Reads committed files only (default: origin's default branch). Writes `app-catalog.json` for agents and
`index.html` for people, owner-only: they gather private repositories.

usage: python3 app_catalog.py [--root <dir>] [--out <dir>] [--ref owner/repo=<git ref>] [--check]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
from collections import Counter
from pathlib import Path, PurePosixPath

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import business_rules_report as rules_report  # noqa: E402
from _env import PROJECT_ROOT, REGISTRY_DIR  # noqa: E402  (business_rules_report puts utils on the path)
from as_is_to_be_report import DEFAULT_ROOT, DOC, find_repos, repo_name  # noqa: E402
from inline_fonts import inline_fonts  # noqa: E402

DEFAULT_OUT = PROJECT_ROOT / "data" / "generated" / "app-catalog"
TEMPLATE = Path(__file__).with_name("app_catalog.html")
FLOWS_DOC = "app-flows"
SKIP = re.compile(r"(^|/)(node_modules|tests?|__tests__|e2e|fixtures?|examples?|build|dist|vendor|archive|worktrees|\.venv)/"
                  r"|(^|/)test_[^/]*$|_test\.py$|\.(test|spec|stories)\.[jt]sx?$")
SCREEN = re.compile(r"(?:^|/)app/(?:(.*)/)?page\.(?:tsx|jsx|ts|js|mdx)$")
PAGES_DIR = re.compile(r"(?:^|/)(?:src/)?pages/(?!api/)(.+)\.(?:tsx|jsx|astro|vue)$")
NEXT_ROUTE = re.compile(r"(?:^|/)app/(?:(.*)/)?route\.(?:ts|js)$")
METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")
# one name; `export { a as GET }`; `export const { GET, post: POST } = handlers`
NEXT_EXPORT = re.compile(r"\bexport\s+(?:async\s+)?(?:function|const|let|var)\s+(\w+)|\bexport\s*\{([^}]*)\}"
                         r"|\bexport\s+(?:const|let|var)\s*\{((?:[^{}]|\{[^{}]*\})*)\}")
PY_ROUTE = re.compile(r"@([\w.]+)\.(get|post|put|patch|delete)\(\s*(?:path\s*=\s*)?f?([\"'])(.*?)\3")
PY_PREFIX = re.compile(r"(\w+)\s*(?::\s*APIRouter\s*)?=\s*APIRouter\([^)]*?prefix\s*=\s*[\"']([^\"']+)[\"']", re.S)
PY_IMPORT = re.compile(r"^from\s+([\w.]+)\s+import\s+(\([^)]*\)|[^\n#]+)", re.M)
JS_ROUTE = re.compile(r"\b(?:app|router|api)\.(get|post|put|patch|delete)\(\s*[\"'`](/[^\"'`]*)")
WORKER_PATH = re.compile(r"pathname\s*===?\s*[\"'](/[^\"']*)[\"']|pathname\.startsWith\(\s*[\"'](/[^\"']*)[\"']")
TABLE = re.compile(r"create\s+table\s+(?:if\s+not\s+exists\s+)?([\w.\"]+)\s*\(", re.I)
CRON_YAML = re.compile(r"^\s*-\s*cron:\s*[\"']?([^\"'#\n]+)", re.M)
CRON_TOML = re.compile(r"^\s*\"?crons\"?\s*[=:]\s*\[([^\]]*)\]", re.M)
CRON_RAILWAY = re.compile(r"cronSchedule\"?\s*[:=]\s*[\"'`]([^\"'`]+)")
MERMAID = re.compile(r"```mermaid\s*\n(.*?)```", re.S)
NODE = re.compile(r"[\[({]+\"([^\"]+)\"[\])}]+")
FLOW_LISTS = ("steps", "exceptions", "details", "rules", "data", "screens", "api", "code", "tests")
TYPE_NAMES = {"text": "ข้อความ", "int": "จำนวนเต็ม", "bigint": "เลขอ้างอิง", "real": "ตัวเลข", "money": "จำนวนเงิน ทศนิยม 4 ตำแหน่ง",
              "decimal": "ตัวเลขละเอียด ทศนิยม 10 ตำแหน่ง", "currency": "สกุลเงิน 3 ตัวอักษร", "bool": "ใช่/ไม่ใช่", "date": "วันที่",
              "timestamp": "วันเวลา", "json": "ข้อมูลโครงสร้าง (JSON)", "enum": "เลือกจากรายการ", "ref": "อ้างรายการ"}


class Tree:
    """The committed files of one repository at one commit; text is read in a single git process."""

    def __init__(self, repo: Path, commit: str) -> None:
        self.repo, self.commit = repo, commit
        listed = rules_report.git(repo, "ls-tree", "-r", "-z", "--name-only", commit) or ""
        self.paths = [p for p in listed.split("\0") if p]
        self.cache: dict[str, str | None] = {}

    def text(self, path: str) -> str:
        if path not in self.cache:
            self.cache[path] = rules_report.git(self.repo, "show", f"{self.commit}:{path}")
        return self.cache[path] or ""

    def matching(self, pattern: str, *globs: str) -> list[str]:
        """Files that contain an extended regular expression, without reading every file."""
        found = rules_report.git(self.repo, "grep", "-lEi", pattern, self.commit, "--", *globs) or ""
        return [p for p in (line.split(":", 1)[1] for line in found.splitlines()) if not SKIP.search(p)]


def route_path(folder: str | None) -> str:
    """The URL of a Next.js app folder: route groups and slots are not part of it."""
    parts = [p for p in (folder or "").split("/") if p and not re.fullmatch(r"\(.*\)|@.*", p)]
    return "/" + "/".join(re.sub(r"^\[+(?:\.\.\.)?(.+?)\]+$", r"{\1}", p) for p in parts)


def more_names(rest: str) -> list[str]:
    """Names of the later variables of `export const GET = a, POST = b`; `rest` starts after the first name."""
    names, depth, last = [], 0, ""
    for place, char in enumerate(rest):
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
            if depth < 0:
                break
        elif depth == 0 and (char == ";" or (char == "\n" and last not in ("", ",", "=") and not re.match(r"\s*[,.=:?|&(]", rest[place:]))):
            break
        elif depth == 0 and char == "," and (found := re.match(r"\s*(\w+)\s*(?::[^=;]*)?=(?![=>])", rest[place + 1:])):
            names.append(found.group(1))
        if not char.isspace():
            last = char
    return names


def next_operations(tree: Tree, path: str) -> list[str]:
    match = NEXT_ROUTE.search(path)
    names: list[str] = []
    code = rules_report.without_comments(tree.text(path), path, strings=False)
    for found in NEXT_EXPORT.finditer(code):
        direct, listed, unpacked = (part or "" for part in found.groups())
        if re.match(r"export\s+(?:const|let|var)\b", found.group()):
            names += more_names(code[found.end():])
        unpacked = re.sub(r"=[^,{}]*(?:\{[^{}]*\}[^,{}]*)?", "", unpacked)  # default values are not exported
        names += [direct, *(re.split(r"\sas\s", item)[-1].strip() for item in listed.split(",")),
                  *re.findall(r"(\w+)\s*(?=[,}]|$)", unpacked)]  # a name before ":" is a key, not an export
    return [f"{m} {route_path(match.group(1) if match else '')}" for m in dict.fromkeys(names) if m in METHODS]


def imported_prefixes(tree: Tree, path: str, text: str) -> dict[str, str]:
    """Prefixes of routers this file takes from another file of the repository (`from app.api import router`)."""
    prefixes: dict[str, str] = {}
    for module, names in PY_IMPORT.findall(text):
        file = module.replace(".", "/") + ".py"
        source = next((q for q in tree.paths if module.strip(".") and not module.startswith(".")
                       and (q == file or q.endswith("/" + file))), None)
        if not source or source == path:
            continue
        declared = dict(PY_PREFIX.findall(tree.text(source)))
        for item in names.strip("()").split(","):
            name, _, alias = item.strip().partition(" as ")
            if name in declared:
                prefixes[alias.strip() or name] = declared[name]
    return prefixes


def scan(tree: Tree) -> dict:
    """Screens, API operations, schedules and tables, each with the file that declares it."""
    files = [p for p in tree.paths if not SKIP.search(p)]
    screens, api = [], []
    for path in files:
        if match := SCREEN.search(path):
            screens.append({"name": route_path(match.group(1)), "path": path})
        elif (match := PAGES_DIR.search(path)) and not PurePosixPath(path).name.startswith("_"):
            screens.append({"name": "/" + re.sub(r"(^|/)index$", "", match.group(1)), "path": path})
        elif NEXT_ROUTE.search(path):
            api += [{"name": name, "path": path} for name in next_operations(tree, path)]
    for path in tree.matching(r"@[a-z_.]+\.(get|post|put|patch|delete)\(", "*.py"):
        text = tree.text(path)
        prefixes = {**imported_prefixes(tree, path, text), **dict(PY_PREFIX.findall(text))}
        api += [{"name": f"{verb.upper()} {prefixes.get(owner, '')}{route}", "path": path}
                for owner, verb, _q, route in PY_ROUTE.findall(text)
                if route.startswith("/") or (not route and owner in prefixes)]
    for path in tree.matching(r"(app|router|api)\.(get|post|put|patch|delete)\(|pathname", "*.ts", "*.js"):
        if path.endswith(".d.ts") or NEXT_ROUTE.search(path):
            continue
        text = tree.text(path)
        api += [{"name": f"{verb.upper()} {route}", "path": path} for verb, route in JS_ROUTE.findall(text)]
        if re.search(r"(^|/)(worker|index)\.[jt]s$", path):
            api += [{"name": exact or f"{start}…", "path": path} for exact, start in WORKER_PATH.findall(text)]
    jobs = []
    for path in files:
        name = PurePosixPath(path).name
        if path.startswith(".github/workflows/"):
            jobs += [{"name": name, "schedule": f"{c.strip()} (UTC)", "path": path} for c in CRON_YAML.findall(tree.text(path))]
        elif name in ("wrangler.toml", "wrangler.jsonc", "wrangler.json"):
            for block in CRON_TOML.findall(tree.text(path)):
                jobs += [{"name": name, "schedule": f"{c} (UTC)", "path": path} for c in re.findall(r"[\"']([^\"']+)[\"']", block)]
        elif name in ("railway.ts", "railway.toml", "railway.json"):
            jobs += [{"name": path, "schedule": f"{c} (UTC)", "path": path} for c in CRON_RAILWAY.findall(tree.text(path))]
    tables: dict[str, str] = {}
    for path in tree.matching(r"create +table", "*.sql", "*.py", "*.ts"):
        for name in TABLE.findall(tree.text(path)):
            tables.setdefault(name.replace('"', ""), path)
    # by file, not by address: parallel routes (`@slot/page.tsx`) and two apps of one repository share addresses
    return {"screens": unique(screens, "path"), "api": unique(api, "path"), "jobs": unique(jobs, "schedule"),
            "tables": [{"name": n, "path": p} for n, p in sorted(tables.items())]}


def unique(items: list[dict], *more: str) -> list[dict]:
    found = {tuple(i[k] for k in ("name", *more)): i for i in reversed(items)}
    return sorted(found.values(), key=lambda i: (re.sub(r"^[A-Z]+ ", "", i["name"]), i["name"], i["path"]))


def plain(text: str) -> str:
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", re.sub(r"[`*]", "", text))
    return re.sub(r"\s+", " ", re.sub(r"<br\s*/?>", " ", text)).strip()


def first_paragraph(markdown: str) -> str:
    """The first prose paragraph after the title: not a badge, table, list, quote mark or metadata line."""
    body = re.sub(r"<!--.*?-->|\A---\n.*?\n---\n", "", rules_report.FENCED.sub("", markdown), flags=re.S)
    for block in re.split(r"\n\s*\n", body):
        text = block.strip().lstrip("> ")
        if text and not re.match(r"#|\||[-*] |!\[|\[!|<|Last reviewed|\d+\. ", text):
            return plain(text)[:600]
    return ""


def diagram_steps(tree: Tree) -> list[str]:
    """Boxes of the As-Is diagram (the first one), in the order the document names them."""
    match = MERMAID.search(tree.text(DOC.as_posix()))
    return list(dict.fromkeys(plain(label) for label in NODE.findall(match.group(1)))) if match else []


# --- platform-cellkit services -------------------------------------------------------------------


def field_line(name: str, raw: dict) -> str:
    kind = raw.get("type")
    notes = [f"อ้างรายการ {raw.get('to')}" if kind == "ref" else TYPE_NAMES.get(str(kind), str(kind))]
    if raw.get("required"):
        notes.append("ต้องกรอก")
    if raw.get("values"):
        notes.append("ค่าที่ใช้ได้ " + ", ".join(map(str, raw["values"])))
    if raw.get("default") is not None:
        notes.append(f"ค่าเริ่มต้น {raw['default'] if raw['default'] != '' else 'ว่าง'}")
    for key, label in (("min", "ต่ำสุด"), ("max", "สูงสุด"), ("max_length", "ยาวไม่เกิน"), ("pattern", "รูปแบบ")):
        if raw.get(key) is not None:
            notes.append(f"{label} {raw[key]}" + (" ตัวอักษร" if key == "max_length" else ""))
    if raw.get("unique"):
        notes.append("ห้ามซ้ำ")
    if raw.get("references"):
        notes.append(f"ต้องมีอยู่จริงใน {raw['references']}")
    if raw.get("refuse_status"):
        notes.append("ปฏิเสธรายการที่สถานะ " + ", ".join(map(str, raw["refuse_status"])))
    return f"{name}: " + "; ".join(notes)


def cell_modules(cell: dict, kit: tuple[int, ...], scripts: str) -> list[dict]:
    """Modules and flows that platform-cellkit builds from cell.yaml (its src/cellkit/app.py, publisher.py, relay.py)."""
    modules, number = [], 0

    def flow(**data: object) -> dict:
        nonlocal number
        number += 1
        base: dict = {key: [] for key in FLOW_LISTS}
        return {**base, "id": f"FL-{number:03d}", "status": "ใช้งานในโค้ด", **data}

    who = "คนหรือระบบที่มี token"
    schema = str(cell["cell"]).replace("-", "_")
    shared = ["ไม่มี token หรือ token ใช้ไม่ได้ → 401 unauthenticated", "ไม่มีสิทธิ์ → 403 deny",
              "ระบบตรวจสิทธิ์กลางไม่ตอบ → 503 authorization_unavailable"]
    for name, raw in cell["resources"].items():
        raw = raw or {}
        fields = raw.get("fields") or {}
        plural = raw.get("plural") or f"{name}s"
        table = f"{schema}.{raw.get('table') or plural.replace('-', '_')}"
        base, right = f"/v1/{plural}", f"{cell['cell']}.{name}"
        money = [n for n, f in fields.items() if f.get("type") == "money"]
        ranges = [f"{a} ต้องไม่มาหลัง {b}" for a, b in raw.get("ranges") or []]
        together = ["ห้ามซ้ำกันทั้งชุด: " + " + ".join(group) for group in raw.get("unique") or []]
        outside = [n for n, f in fields.items() if f.get("references")]
        graph = raw.get("graph")
        sends = [f"ส่งเหตุการณ์ออกไปเฉพาะช่อง {', '.join(graph) or 'รหัสและเวอร์ชัน'}"] if graph is not None else ["ไม่ส่งเหตุการณ์ออกไประบบอื่น"]
        bad = ["ค่าผิดกติกาของช่องข้อมูล → 422 invalid_value"]
        if ranges:
            bad.append("ช่วงวันที่หรือค่ากลับด้าน → 422 invalid_value")
        if outside:
            bad += [f"รายการที่อ้าง ({', '.join(outside)}) ไม่มีจริง → 422 reference_not_found", "ตรวจรายการที่อ้างไม่ได้ → 503 references_unavailable"]
        clash = ["ข้อมูลซ้ำกับที่ห้ามซ้ำ → 409 conflict"]
        flows = [
            flow(name=f"ดูและค้นหารายการ {name}", actor=who, trigger=f"เรียก GET {base}",
                 steps=["ตรวจ token และสิทธิ์อ่าน", "กรองตามเงื่อนไขที่ส่งมา", "เรียงลำดับและแบ่งหน้า", "ส่งรายการเฉพาะ workspace ของผู้เรียก"],
                 result="ได้รายการ หรือจำนวนแยกตามกลุ่ม", api=[f"GET {base}", f"GET {base}/stats"], data=[f"{table} (อ่าน)"],
                 exceptions=[*shared, "ตัวกรองที่ไม่รู้จัก → 422 unknown_filter"],
                 details=[f"สิทธิ์ที่ใช้: {right}:read", "กรองได้ด้วย: " + (", ".join(raw.get("filters") or []) or "รหัสและเวลาแก้ไข"),
                          "ได้ครั้งละ 100 รายการเป็นค่าเริ่มต้น สูงสุด 1,000", f"เรียงตาม {raw.get('order') or 'id'}"]),
            flow(name=f"เปิดดู {name} หนึ่งรายการ", actor=who, trigger=f"เรียก GET {base}/{{id}}",
                 steps=["ตรวจ token และสิทธิ์อ่าน", "หารายการใน workspace ของผู้เรียก", "ส่งข้อมูลทุกช่องพร้อมเลขเวอร์ชัน"],
                 result="ได้ข้อมูลหนึ่งรายการ", api=[f"GET {base}/{{id}}", f"GET {base}/legacy/{{id}}"], data=[f"{table} (อ่าน)"],
                 exceptions=[*shared[::2], "ไม่พบ หรือไม่มีสิทธิ์อ่าน → 404 not_found"],
                 details=[f"สิทธิ์ที่ใช้: {right}:read", "หาด้วยรหัสของระบบเดิมได้ผ่านทาง /legacy/"]),
            flow(name=f"เพิ่ม {name}", actor=who, trigger=f"เรียก POST {base}",
                 steps=["ตรวจรูปแบบข้อมูลทุกช่อง", "ตรวจ token และสิทธิ์เขียน", *(["ตรวจว่ารายการที่อ้างในระบบอื่นมีอยู่จริง"] if outside else []),
                        "บันทึกรายการพร้อมบันทึกการทำงาน (audit)", *(["วางเหตุการณ์รอส่งในธุรกรรมเดียวกัน"] if graph is not None else [])],
                 result="มีรายการใหม่ (201)", api=[f"POST {base}"], data=[f"{table} (เขียน)"],
                 exceptions=[*shared, *bad, *clash],
                 details=[f"สิทธิ์ที่ใช้: {right}:write", *(field_line(n, f) for n, f in fields.items()), *ranges, *together,
                          "ส่งซ้ำด้วย Idempotency-Key เดิมไม่เกิดรายการซ้ำ", *sends]),
            flow(name=f"แก้ไข {name}", actor=who, trigger=f"เรียก PATCH {base}/{{id}}",
                 steps=["ตรวจรูปแบบข้อมูลที่ส่งมา", "ตรวจ token และสิทธิ์เขียน", "ล็อกรายการและเทียบเลขเวอร์ชัน", "บันทึกเฉพาะช่องที่เปลี่ยนจริง",
                        "เพิ่มเลขเวอร์ชันและบันทึก audit"],
                 result="รายการเปลี่ยนและเลขเวอร์ชันเพิ่มขึ้น 1 ถ้าไม่มีอะไรเปลี่ยน เลขเวอร์ชันคงเดิม", api=[f"PATCH {base}/{{id}}"], data=[f"{table} (เขียน)"],
                 exceptions=[*shared, "ไม่พบรายการ → 404 not_found", "มีคนแก้ไปก่อน (เวอร์ชันไม่ตรง) → 409 version_conflict", *bad, *clash,
                             *([f"แก้จำนวนเงิน ({', '.join(money)}) โดยไม่บอกเวอร์ชัน → 428 version_required"] if money else [])],
                 details=[f"สิทธิ์ที่ใช้: {right}:write", *ranges, *together, *sends]),
            flow(name=f"ลบ {name}", actor=who, trigger=f"เรียก DELETE {base}/{{id}}",
                 steps=["ตรวจ token และสิทธิ์ลบ", "เทียบเวอร์ชันถ้าผู้เรียกส่งมา", "ตรวจว่าไม่มีรายการอื่นอ้างอยู่", "ลบและบันทึก audit"],
                 result="รายการหายไป (204)",
                 api=[f"DELETE {base}/{{id}}", *([f"GET {base}/{{id}}/delete-preflight"] if kit >= (2, 0) else [])], data=[f"{table} (ลบ)"],
                 exceptions=[*shared, "ไม่พบรายการ → 404 not_found", "มีรายการอื่นอ้างอยู่ → 409 has_dependents", "ข้อมูลเปลี่ยนหลังยืนยัน → 409 version_conflict"],
                 details=[f"สิทธิ์ที่ใช้: {right}:delete", *sends]),
            flow(name=f"ล้าง {name} ทั้ง workspace", actor=who, trigger=f"เรียก POST {base}/erase",
                 steps=["ตรวจ token และสิทธิ์ลบ", "ตรวจว่าผู้เรียกยืนยันด้วยรหัส workspace ของตัวเอง", "ลบทีละชุด ข้ามรายการที่ยังมีตัวอื่นอ้าง", "บอกจำนวนที่ลบและที่เหลือ"],
                 result="ลบได้หนึ่งชุด เรียกซ้ำจนเหลือ 0", api=[f"POST {base}/erase"], data=[f"{table} (ลบ)"],
                 exceptions=[*shared, "รหัส workspace ที่ยืนยันไม่ตรง → 422 invalid_value"],
                 details=[f"สิทธิ์ที่ใช้: {right}:delete", "ชุดละ 200 รายการเป็นค่าเริ่มต้น เลือกได้ 1 ถึง 500"]),
            flow(name=f"นำเข้า {name} จากระบบเดิม", actor="ผู้ดูแลที่มีสิทธิ์ admin", trigger=f"เรียก POST {base} พร้อม legacy_id",
                 steps=["ตรวจรูปแบบข้อมูล", "ตรวจสิทธิ์เขียนและสิทธิ์ admin", "บันทึกโดยใช้รหัสเดิมจากระบบเก่า", "บันทึก audit"],
                 result="รายการเก่าเข้ามาโดยรหัสไม่เปลี่ยน", api=[f"POST {base}"], data=[f"{table} (เขียน)"],
                 exceptions=[*shared, "นำเข้ารหัสเดิมซ้ำ → 409 conflict", "ส่งเวลาสร้างย้อนหลังโดยไม่มี legacy_id → 422 invalid_value"],
                 details=[f"สิทธิ์ที่ใช้: {right}:write และ {right}:admin", "กำหนดเวลาสร้างและเวลาแก้ไขย้อนหลังได้"]),
        ]
        modules.append({"id": f"M{len(modules) + 1:02d}", "name": name, "purpose": f"เก็บและดูแลข้อมูล {name} ({len(fields)} ช่อง)", "flows": flows})
    events = []
    if any((r or {}).get("graph") is not None for r in cell["resources"].values()) and "run_publish" in scripts:
        events.append(flow(name="ส่งเหตุการณ์ไปกราฟกลาง", actor="ระบบ", trigger="หลังบันทึกข้อมูล และรอบเก็บตกของคำสั่ง publish",
                           steps=["หาเหตุการณ์ที่ยังไม่ได้ส่งและถึงเวลาส่ง", "ส่งทีละรายการตามลำดับเวลา", "ทำเครื่องหมายว่าส่งแล้ว"],
                           result="กราฟกลางรู้ว่าข้อมูลเปลี่ยน", exceptions=["ส่งไม่สำเร็จ → รอแล้วลองใหม่ ห่างขึ้นเรื่อย ๆ สูงสุด 10 นาที"],
                           details=["ครั้งละไม่เกิน 100 เหตุการณ์", "ส่งซ้ำได้ ปลายทางตัดรายการซ้ำเอง"], data=[f"{schema}.outbox (อ่าน/เขียน)"]))
    if "cellkit.relay" in scripts:
        events.append(flow(name="ส่งเหตุการณ์ไป Kafka", actor="ระบบ", trigger="หลังบันทึกข้อมูล และงานตั้งเวลา relay",
                           steps=["หาเหตุการณ์ที่ยังไม่ได้ส่ง", "ส่งเข้า finance.events.v1", "ทำเครื่องหมายว่าส่งแล้ว"],
                           result="ระบบอื่นที่ฟังอยู่ได้รับการเปลี่ยนแปลง", exceptions=["ส่งไม่สำเร็จ → รอแล้วลองใหม่ ห่างขึ้นจนถึง 64 นาที"],
                           details=["ส่งเฉพาะช่องที่อนุญาต ไม่ส่งยอดเงินหรือบันทึกที่ไม่ได้ระบุ", "ครั้งละไม่เกิน 100 เหตุการณ์"], data=[f"{schema}.outbox (อ่าน/เขียน)"]))
    if events:
        modules.append({"id": f"M{len(modules) + 1:02d}", "name": "ส่งเหตุการณ์ให้ระบบอื่น", "purpose": "บอกระบบอื่นเมื่อข้อมูลในแอปนี้เปลี่ยน", "flows": events})
    return modules


# --- DOCPACK/flows.yaml --------------------------------------------------------------------------


def as_list(value: object) -> list:
    return value if isinstance(value, list) else [] if value in (None, "") else [value]


def pack_rules(path: str, documents: list[dict]) -> dict[str, str | None]:
    """Index ID of each rule in the DOCPACK that holds `path`, by local ID; None when the ID names more than one rule."""
    used = Counter(r["id"] for d in documents for r in d["rules"])
    known: dict[str, str | None] = {}
    for rule in (r for d in own_documents(path, documents) for r in d["rules"]):
        known[rule["local_id"]] = rule["id"] if rule["local_id"] not in known and used[rule["id"]] == 1 else None
    return known | {local: None for d in own_documents(path, documents) for local in d["repeated"]}


def own_documents(path: str, documents: list[dict]) -> list[dict]:
    return [d for d in documents if PurePosixPath(d["doc"]).parent == PurePosixPath(path).parent]


def read_modules(tree: Tree, path: str, known_rules: dict[str, str | None], problems: list[str]) -> tuple[list[dict], dict]:
    """Modules of a flows file, and the file itself ({} when it cannot be used)."""
    try:
        document = yaml.safe_load(tree.text(path))
    except rules_report.YAML_ERRORS as error:
        problems.append(f"{path}: อ่านไฟล์ไม่ได้ ({rules_report.first_line(error)})")
        return [], {}
    if not isinstance(document, dict) or document.get("doc_type") != FLOWS_DOC or not isinstance(document.get("modules"), list):
        problems.append(f"{path}: ต้องมี doc_type: {FLOWS_DOC} และ modules")
        return [], {}
    modules, seen = [], set()
    for number, module in enumerate(document["modules"], 1):
        if not isinstance(module, dict):
            problems.append(f"{path}: module ลำดับที่ {number} ว่างหรือผิดรูปแบบ")
            continue
        flows = []
        for raw in as_list(module.get("flows")):
            if not isinstance(raw, dict):
                problems.append(f"{path}: module ลำดับที่ {number} มี flow ที่ว่างหรือผิดรูปแบบ")
                continue
            flow = {key: [str(v) for v in as_list(raw.get(key))] for key in FLOW_LISTS}
            flow |= {key: str(raw.get(key) or "") for key in ("id", "name", "actor", "trigger", "result", "status")}
            if not flow["id"] or flow["id"] in seen:
                problems.append(f"{flow['id'] or flow['name']}: รหัส flow ว่างหรือซ้ำ")
            seen.add(flow["id"])
            for key in ("name", "actor", "steps", "result"):
                if not flow[key]:
                    problems.append(f"{flow['id']}: ไม่มี {key}")
            for key in ("code", "tests"):
                checked = []
                for item in flow[key]:
                    file, _, symbol = item.partition("::")
                    ref = rules_report.reference(tree.repo, tree.commit, file, symbol, test=key == "tests", cache=tree.cache)
                    if not ref["ok"]:
                        problems.append(f"{flow['id']}: หาไม่พบ {item}")
                    checked.append(ref)
                flow[key] = checked
            problems += [f"{flow['id']}: ไม่มีหน้าจอ {s}" for s in flow["screens"] if s not in tree.paths]
            problems += [f"{flow['id']}: ไม่มีกฎ {r}" for r in flow["rules"] if r not in known_rules]
            problems += [f"{flow['id']}: รหัสกฎ {r} ซ้ำกันหลายกฎ" for r in flow["rules"] if known_rules.get(r, r) is None]
            flow["rule_ids"] = [known_rules[r] for r in flow["rules"] if known_rules.get(r)]  # only these are shown in full
            flow["rules"] = [known_rules.get(r) or r for r in flow["rules"]]
            flows.append(flow)
        modules.append({key: str(module.get(key) or "") for key in ("id", "name", "purpose")} | {"flows": flows})
    return modules, document


def normal(operation: str) -> str:
    """Compare operations without the names of their variables."""
    return re.sub(r"\{[^}]*\}", "{}", operation.strip()).rstrip("/")


def unclaimed(tree: Tree, found: dict, modules: list[dict], document: dict) -> dict[str, list[str]]:
    """Screens and Next.js operations that neither a flow nor `not_flows` names: the count is not complete until empty."""
    excused = {str(item.get("path")) for item in as_list(document.get("not_flows")) if isinstance(item, dict)}
    flows = [f for m in modules for f in m["flows"]]
    screens = {s for f in flows for s in f["screens"]} | excused
    operations = {normal(a) for f in flows for a in f["api"]} | {normal(e) for e in excused}
    return {"screens": [s["path"] for s in found["screens"] if s["path"] not in screens and s["name"] not in excused],
            "api": [a["name"] for a in found["api"] if NEXT_ROUTE.search(a["path"]) and a["path"] not in excused
                    and normal(a["name"]) not in operations]}


# --- one application ------------------------------------------------------------------------------


def registry_rows(registry: Path | None, name: str, key: str) -> list[dict]:
    text = rules_report.committed_file(registry / "registries" / name) if registry else None
    data = yaml.safe_load(text) if text else {}
    data = data if isinstance(data, dict) else {}
    return [row for row in data.get(key) or [] if isinstance(row, dict)]


def application(tree: Tree, name: str, ref: str, documents: list[dict], systems: list[dict], jobs: list[dict]) -> dict:
    problems: list[str] = []
    found = scan(tree)
    known = [j["schedule"] for j in found["jobs"]]
    found["jobs"] += [{"name": j["id"], "schedule": f"{j.get('schedule')}", "path": "", "what": str(j.get("what") or "")}
                      for j in jobs if str(j.get("source") or "").split(" ")[0] == name and j.get("schedule") not in known]
    level, modules, left, document = "scan", [], {"screens": [], "api": []}, {}
    flow_docs = [p for p in tree.paths if re.search(r"(^|/)DOCPACK/flows\.yaml$", p)]
    cell_file = "cell.yaml" if "cell.yaml" in tree.paths else None
    if flow_docs:
        modules, document = read_modules(tree, flow_docs[0], pack_rules(flow_docs[0], documents), problems)
        problems += [f"{p}: อ่านเฉพาะไฟล์แรก" for p in flow_docs[1:]]
        if document:  # also with no modules yet: then every screen and route is unclaimed
            level, left = "read", unclaimed(tree, found, modules, document)
            seen = {normal(a["name"]) for a in found["api"]}  # a hand-written router is not seen by the scan
            found["api"] = unique(found["api"] + [{"name": a, "path": ""} for m in modules for f in m["flows"] for a in f["api"]
                                                  if normal(a) not in seen], "path")
    elif cell_file:
        pin = re.search(r"platform-cellkit/releases/download/v([\d.]+)", tree.text("pyproject.toml"))
        try:
            cell = yaml.safe_load(tree.text(cell_file))
            if isinstance(cell, dict) and cell.get("cell") and isinstance(cell.get("resources"), dict) and pin:
                modules = cell_modules(cell, tuple(int(x) for x in pin.group(1).strip(".").split(".")), tree.text("pyproject.toml"))
                level = "cell"
        except rules_report.YAML_ERRORS as error:  # one bad declaration must not stop the catalog
            problems.append(f"{cell_file}: อ่านไฟล์ไม่ได้ ({rules_report.first_line(error)})")
        if level == "cell":
            left["api"] = [a["name"] for a in found["api"]]  # custom routes, beside the ones the kit makes
            custom = set(left["api"])
            found["api"] = unique(found["api"] + [{"name": a, "path": cell_file} for m in modules for f in m["flows"] for a in f["api"]
                                                  if a not in custom], "path")
    packs = own_documents(flow_docs[0], documents) if document else documents
    pack = next((d for d in packs if d["prefix"]), None)
    prefix = pack["prefix"] if pack else str(document.get("prefix") or "") or name.split("/")[1]
    for module in modules:
        for flow in module["flows"]:
            flow["id"] = f"{prefix}-{flow['id']}"
    texts = [first_paragraph(tree.text(p)) for p in (DOC.as_posix(), "README.md") if p in tree.paths]
    mine = [s for s in systems if (s.get("repo") or {}).get("name") == name]
    return {
        "repo": name, "name": pack["title"] if pack else name.split("/")[1], "commit": tree.commit, "ref": ref, "level": level,
        "purpose": next((t for t in texts if t), ""), "systems": [{"name": str(s.get("name")), "status": str(s.get("status"))} for s in mine],
        "modules": modules, "rules": [r for d in documents for r in d["rules"]], "diagram": diagram_steps(tree), **found, "unclaimed": left, "problems": problems,
        "status": str(document.get("status") or ""), "open_questions": [str(q) for q in as_list(document.get("open_questions"))],
    }


def collect(root: Path, refs: dict[str, str], registry: Path | None, today: dt.date) -> dict:
    systems, jobs = registry_rows(registry, "online-systems.yaml", "systems"), registry_rows(registry, "scheduled-jobs.yaml", "jobs")
    documents: dict[str, list[dict]] = {}
    gathered = rules_report.collect(root, refs, [], today)
    for record in gathered["systems"]:
        documents.setdefault(record["repo"], []).append(record)
    apps, seen = [], set()
    for repo in find_repos(root):
        name = repo_name(repo, root)
        commit = None if name.lower() in seen else rules_report.default_commit(repo, refs.get(name))
        seen.add(name.lower())
        if commit is None:
            continue
        apps.append(application(Tree(repo, commit), name, refs.get(name) or "default branch", documents.get(name, []), systems, jobs))
    order = {"read": 0, "cell": 1, "scan": 2}
    apps.sort(key=lambda a: (order[a["level"]], a["name"].lower()))
    flows = [f for a in apps for m in a["modules"] for f in m["flows"]]
    return {
        "schema_version": "solo-empire.app-catalog.v1", "generated_on": today.isoformat(),
        "totals": {"apps": len(apps), **{level: sum(a["level"] == level for a in apps) for level in order},
                   "modules": sum(len(a["modules"]) for a in apps), "flows": len(flows), "rules": sum(len(a["rules"]) for a in apps),
                   **{key: sum(len(a[key]) for a in apps) for key in ("screens", "api", "jobs")}},
        "apps": apps, "unreadable": gathered["unreadable"],
    }


def render_html(report: dict) -> str:
    # "<" never appears in the script block, so text from a repository cannot close it.
    data = json.dumps(report, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    return TEMPLATE.read_text(encoding="utf-8").replace("/*FONTS*/", inline_fonts()).replace("__DATA__", data)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the application catalog (applications, modules, flows, details).")
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--ref", action="append", default=[], metavar="OWNER/REPO=REF",
                        help="read one repository at another git ref, such as an open branch")
    parser.add_argument("--check", action="store_true", help="exit 1 on a document problem or an unclaimed screen or route")
    args = parser.parse_args(argv)
    if args.root is None or not args.root.is_dir():
        parser.error(f"root not found: {args.root} (set SOLO_BOOK_DEV_GITHUB_ROOT or --root)")
    if any("=" not in item for item in args.ref):
        parser.error("--ref needs OWNER/REPO=REF")
    try:
        report = collect(args.root.resolve(), dict(item.split("=", 1) for item in args.ref), REGISTRY_DIR, dt.date.today())
    except ValueError as error:
        parser.error(str(error))
    args.out.mkdir(parents=True, exist_ok=True)
    rules_report.write_private(args.out, "app-catalog.json", json.dumps(report, ensure_ascii=False, indent=1) + "\n")
    rules_report.write_private(args.out, "index.html", render_html(report))
    print(" ".join(f"{k}={v}" for k, v in report["totals"].items()), "->", args.out)
    bad = len(report["unreadable"])
    for name in report["unreadable"]:
        print(f"  {name}: {rules_report.NO_DEFAULT_BRANCH}")
    for app in report["apps"]:
        left = app["unclaimed"]["screens"] + app["unclaimed"]["api"] if app["level"] == "read" else []
        bad += len(app["problems"]) + len(left)
        for line in app["problems"] + [f"no flow for {item}" for item in left]:
            print(f"  {app['repo']}: {line}")
    return 1 if args.check and bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
