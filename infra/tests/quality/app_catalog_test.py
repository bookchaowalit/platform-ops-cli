#!/usr/bin/env python3
"""Regression tests for the application catalog (made-up applications in temporary git repositories)."""

from __future__ import annotations

import datetime as dt
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "scripts" / "docpack"))

import app_catalog as catalog  # noqa: E402

FLOWS = """doc_type: app-flows
status: draft
modules:
  - id: M01
    name: Orders
    purpose: Take orders
    flows:
      - id: FL-001
        name: Place an order
        actor: Customer
        trigger: Order button
        steps: [check the cart, save]
        result: An order exists
        rules: [BR-01]
        screens: ["app/(shop)/order/page.tsx"]
        api: ["POST /api/orders/{orderId}"]
        code: ["lib/order.ts::placeOrder"]
        tests: ["tests/order.test.ts::places an order"]
not_flows: [{path: GET /api/health, why: health check}]
"""
RULES = """---
doc_type: business-rules-data
---
| ID | When | Then |
|---|---|---|
| BR-01 | empty cart | refuse |
"""
WEB = {
    "DOCPACK/flows.yaml": FLOWS, "DOCPACK/11-business-rules-data.md": RULES, "DOCPACK/docpack.yaml": "prefix: SHOP\nbrand: Shop\n",
    "README.md": "# Shop\n\n[![ci](x)](y)\n\nSells **things** to people.\n",
    "docs/diagrams/01-business-process.md": '# P\n\nThe shop.\n\n```mermaid\nflowchart TD\n A["Cart"] -->|"pay"| B{"Paid?"}\n```\n',
    "app/(shop)/order/page.tsx": "export default 1\n", "app/api/orders/[id]/route.ts": "export async function POST() {}\n",
    "app/api/health/route.ts": "export const GET = 1\n", "lib/order.ts": "export function placeOrder() {}\n",
    "tests/order.test.ts": "it('places an order', () => {})\n",
    ".github/workflows/nightly.yml": "on:\n  schedule:\n    - cron: '5 1 * * *'\n",
}
CELL = {
    "cell.yaml": """cell: stock-items
resources:
  item:
    graph: [status]
    filters: [status]
    fields:
      name: {type: text, required: true, max_length: 50}
      status: {type: enum, values: [new, sold], default: new}
      price: {type: money, min: 0}
      shop_id: {type: bigint, references: shops.shop}
""",
    "pyproject.toml": 'x = "https://github.com/acme/platform-cellkit/releases/download/v2.0.2/k.whl"\nitems-publish = "cellkit.server:run_publish"\n',
}


class AppCatalogTest(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()

    def repo(self, name: str, files: dict[str, str]) -> None:
        repo = self.root / "acme" / name
        for path, text in files.items():
            (repo / path).parent.mkdir(parents=True, exist_ok=True)
            (repo / path).write_text(text, encoding="utf-8")
        for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "x"], ["update-ref", "refs/remotes/origin/main", "HEAD"]):
            subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
                            "-c", "core.hooksPath=/dev/null", *args], check=True, capture_output=True,
                           env=catalog.rules_report.clean_git_env())

    def collect(self) -> dict:
        return catalog.collect(self.root, {}, None, dt.date(2026, 1, 3))

    def app(self, files: dict[str, str]) -> dict:
        self.repo("shop", files)
        return self.collect()["apps"][0]

    def test_a_flows_file_gives_modules_flows_and_checked_references(self) -> None:
        app = self.app(WEB)
        flow = app["modules"][0]["flows"][0]
        self.assertEqual((app["level"], app["name"], flow["id"], app["problems"]), ("read", "Shop", "SHOP-FL-001", []))
        self.assertTrue(all(r["ok"] for r in flow["code"] + flow["tests"]))
        self.assertEqual(app["unclaimed"], {"screens": [], "api": []})

    def test_operations_only_a_flow_names_are_counted_once(self) -> None:
        text = FLOWS.replace('["POST /api/orders/{orderId}"]', '["POST /api/orders/{orderId}", "GET /v1/by-hand"]')
        names = [a["name"] for a in self.app({**WEB, "DOCPACK/flows.yaml": text})["api"]]
        self.assertEqual(names, ["GET /api/health", "POST /api/orders/{id}", "GET /v1/by-hand"])

    def test_screens_and_routes_without_a_flow_are_listed(self) -> None:
        app = self.app({**WEB, "app/refund/page.tsx": "1\n", "app/api/refund/route.ts": "export { POST, DELETE } from './x'\n"})
        self.assertEqual(app["unclaimed"], {"screens": ["app/refund/page.tsx"], "api": ["DELETE /api/refund", "POST /api/refund"]})

    def test_a_root_route_and_head_and_options_are_operations(self) -> None:
        app = self.app({**WEB, "app/route.ts": "export function HEAD() {}\nexport { OPTIONS }\n"})
        self.assertEqual(app["unclaimed"]["api"], ["HEAD /", "OPTIONS /"])

    def test_an_empty_test_symbol_is_not_found(self) -> None:
        text = FLOWS.replace("tests/order.test.ts::places an order", "tests/order.test.ts")
        self.assertIn("หาไม่พบ tests/order.test.ts", " ".join(self.app({**WEB, "DOCPACK/flows.yaml": text})["problems"]))

    def test_not_flows_can_name_a_file(self) -> None:
        text = FLOWS.replace("GET /api/health", "app/api/health/route.ts")
        self.assertEqual(self.app({**WEB, "DOCPACK/flows.yaml": text})["unclaimed"], {"screens": [], "api": []})

    def test_wrong_references_rules_and_ids_are_problems(self) -> None:
        text = FLOWS.replace("::placeOrder", "::gone").replace("BR-01", "BR-09").replace("        steps: [check the cart, save]\n", "")
        problems = " ".join(self.app({**WEB, "DOCPACK/flows.yaml": text})["problems"])
        for part in ("หาไม่พบ lib/order.ts::gone", "ไม่มีกฎ BR-09", "ไม่มี steps"):
            self.assertIn(part, problems)

    def test_a_broken_flows_file_falls_back_to_the_scan(self) -> None:
        app = self.app({**WEB, "DOCPACK/flows.yaml": "a: [\n"})
        self.assertEqual((app["level"], app["modules"], len(app["problems"])), ("scan", [], 1))

    def test_a_flow_only_uses_rules_of_its_own_docpack(self) -> None:
        other = {"apps/bank/DOCPACK/11-business-rules-data.md": RULES.replace("empty cart", "no money") + "| BR-02 | x | y |\n",
                 "apps/bank/DOCPACK/docpack.yaml": "prefix: BANK\nbrand: Bank\n"}
        app = self.app({**WEB, **other})
        self.assertEqual((app["name"], app["problems"], app["modules"][0]["flows"][0]["rules"]), ("Shop", [], ["SHOP-BR-01"]))
        self.assertEqual({r["id"] for r in app["rules"]}, {"SHOP-BR-01", "BANK-BR-01", "BANK-BR-02"})
        self.repo("two", {**WEB, **other, "DOCPACK/flows.yaml": FLOWS.replace("BR-01", "BR-02")})
        self.repo("same", {**WEB, **other, "apps/bank/DOCPACK/docpack.yaml": "prefix: SHOP\n"})
        problems = {a["repo"]: a["problems"] for a in self.collect()["apps"]}
        self.assertEqual(problems["acme/two"], ["FL-001: ไม่มีกฎ BR-02"])
        self.assertEqual(problems["acme/same"], ["FL-001: รหัสกฎ BR-01 ซ้ำกันหลายกฎ"])

    def test_an_empty_module_list_leaves_everything_unclaimed(self) -> None:
        app = self.app({**WEB, "DOCPACK/flows.yaml": "doc_type: app-flows\nmodules: []\n"})
        self.assertEqual(app["level"], "read")
        self.assertEqual(app["unclaimed"], {"screens": ["app/(shop)/order/page.tsx"], "api": ["GET /api/health", "POST /api/orders/{id}"]})

    def test_route_exports_are_read_by_the_name_they_export(self) -> None:
        app = self.app({
            "app/api/a/route.ts": "export const { GET, post: POST } = handlers\n",
            "app/api/b/route.ts": "// export const GET = 1\n/* export function PUT() {} */\nexport { run as PATCH, DELETE as remove } // export { HEAD }\n"})
        self.assertEqual([a["name"] for a in app["api"]], ["GET /api/a", "POST /api/a", "PATCH /api/b"])

    def test_every_variable_of_one_export_counts(self) -> None:
        app = self.app({
            "app/api/a/route.ts": "export const GET = handler, POST = wrap(a, { PUT: 1 }),\n  DELETE: H<A, B> = x\nconst z = 1, HEAD = 2\n",
            "app/api/b/route.ts": "export const { GET } = auth(), PATCH = async (r) => {\n  const a = 1, PUT = 2\n}\nlet q = 1, OPTIONS = 2\n"})
        self.assertEqual({a["name"] for a in app["api"]}, {"GET /api/a", "POST /api/a", "DELETE /api/a", "GET /api/b", "PATCH /api/b"})

    def test_parallel_routes_with_one_address_are_all_listed(self) -> None:
        app = self.app({**WEB, "app/board/page.tsx": "1\n", "app/board/@stats/page.tsx": "1\n"})
        self.assertEqual(sorted(app["unclaimed"]["screens"]), ["app/board/@stats/page.tsx", "app/board/page.tsx"])

    def test_the_same_operation_of_two_apps_counts_twice(self) -> None:
        app = self.app({f"apps/{name}/app/api/health/route.ts": "export function GET() {}\n" for name in ("shop", "admin")})
        self.assertEqual([a["path"] for a in app["api"]], ["apps/admin/app/api/health/route.ts", "apps/shop/app/api/health/route.ts"])

    def test_a_clone_that_cannot_be_read_is_named(self) -> None:
        self.repo("shop", {"main.lua": "x\n"})
        subprocess.run(["git", "-C", str(self.root / "acme/shop"), "update-ref", "-d", "refs/remotes/origin/main"], check=True,
                       env=catalog.rules_report.clean_git_env())
        found = self.collect()
        self.assertEqual((found["apps"], found["unreadable"]), ([], ["acme/shop"]))
        self.assertEqual(catalog.main(["--root", str(self.root), "--out", str(self.root / "out"), "--check"]), 1)

    def test_nested_exports_joined_words_and_strings_in_a_route(self) -> None:
        app = self.app({
            "app/api/a/route.ts": "export const { handlers: { GET, POST: other }, x = f({}), y = HEAD, PUT = z } = auth()\n",
            "app/api/b/route.ts": "export { run/**/as/**/GET }\nconst s = 'export const POST = 1', t = `\nexport function PUT() {}`\n"})
        self.assertEqual([a["name"] for a in app["api"]], ["GET /api/a", "PUT /api/a", "GET /api/b"])

    def test_a_rule_the_flow_cannot_resolve_is_not_shown_as_another_packs_rule(self) -> None:
        app = self.app({**WEB, "DOCPACK/flows.yaml": FLOWS.replace("[BR-01]", "[BR-01, BANK-BR-01]"),
                        "DOCPACK/bank/DOCPACK/11-business-rules-data.md": RULES, "DOCPACK/bank/DOCPACK/docpack.yaml": "prefix: BANK\n"})
        self.assertEqual(app["modules"][0]["flows"][0]["rule_ids"], ["SHOP-BR-01"])
        self.assertEqual(app["problems"], ["FL-001: ไม่มีกฎ BANK-BR-01"])

    def test_malformed_files_are_problems_of_their_own_application(self) -> None:
        self.repo("flows", {**WEB, "DOCPACK/flows.yaml": FLOWS.replace("not_flows", "  - null\n  - {id: M02, name: x, flows: [null]}\nnot_flows")})
        self.repo("syntax", {**CELL, "cell.yaml": "a: [\n"})
        self.repo("shape", {**CELL, "cell.yaml": "cell: x\nresources: {item: {fields: {name: null}}}\n"})
        apps = {a["repo"]: a for a in self.collect()["apps"]}
        self.assertEqual((apps["acme/flows"]["level"], len(apps["acme/flows"]["problems"])), ("read", 2))
        for name in ("acme/syntax", "acme/shape"):
            self.assertEqual((apps[name]["level"], apps[name]["modules"], len(apps[name]["problems"])), ("scan", [], 1))

    def test_yaml_constructor_errors_do_not_stop_the_catalog(self) -> None:
        for number, bad in enumerate(('x: !!int ""\n', "x: !!bool maybe\n", "x: 2026-02-30\n")):
            self.repo(f"flows{number}", {**WEB, "DOCPACK/flows.yaml": bad})
            self.repo(f"cell{number}", {**CELL, "cell.yaml": bad})
            self.repo(f"pack{number}", {**WEB, "DOCPACK/docpack.yaml": bad, "DOCPACK/11-business-rules-data.md": RULES.replace("---\n|", f"{bad}---\n|")})
        apps = {a["repo"]: a for a in self.collect()["apps"]}
        self.assertEqual(len(apps), 9)
        self.assertTrue(all(len(a["problems"]) == 1 for name, a in apps.items() if "pack" not in name))

    def test_a_rule_id_repeated_in_one_document_is_ambiguous(self) -> None:
        app = self.app({**WEB, "DOCPACK/11-business-rules-data.md": RULES + "| BR-01 | other | other |\n"})
        self.assertEqual(app["problems"], ["FL-001: รหัสกฎ BR-01 ซ้ำกันหลายกฎ"])

    def test_the_scan_finds_screens_routes_schedules_and_the_diagram(self) -> None:
        app = self.app({k: v for k, v in WEB.items() if not k.startswith("DOCPACK/")} | {
            "api/app.py": 'router = APIRouter(prefix="/v1")\n@router.get(\n    "/items/{id}")\ndef a(): ...\n@router.post("")\ndef b(): ...\n',
            "db/1.sql": "CREATE TABLE IF NOT EXISTS shop.items (id int);\n", "tests/test_x.py": '@app.get("/not-real")\n'})
        self.assertEqual(app["level"], "scan")
        self.assertEqual([s["name"] for s in app["screens"]], ["/order"])
        self.assertEqual([a["name"] for a in app["api"]], ["GET /api/health", "POST /api/orders/{id}", "POST /v1", "GET /v1/items/{id}"])
        self.assertEqual([j["schedule"] for j in app["jobs"]], ["5 1 * * * (UTC)"])
        self.assertEqual([t["name"] for t in app["tables"]], ["shop.items"])
        self.assertEqual((app["diagram"], app["purpose"]), (["Cart", "Paid?"], "The shop."))

    def test_a_router_taken_from_another_file_keeps_its_prefix(self) -> None:
        app = self.app({
            "app/api.py": 'router = APIRouter(prefix="/v1")\n@router.get("/a")\ndef a(): ...\n',
            "app/more.py": 'from app.api import (\n    DB, router)\n@router.get("/b")\ndef b(): ...\n',
            "app/named.py": 'from app.api import router as shared\n@shared.get("/c")\ndef c(): ...\n',
            "app/own.py": 'from app.api import DB\nrouter = APIRouter()\n@router.get("/d")\ndef d(): ...\n'})
        self.assertEqual({a["name"] for a in app["api"]}, {"GET /v1/a", "GET /v1/b", "GET /v1/c", "GET /d"})

    def test_a_cell_gets_the_flows_its_kit_builds(self) -> None:
        app = self.app(CELL)
        module, events = app["modules"]
        create = module["flows"][2]
        update = module["flows"][3]
        self.assertEqual((app["level"], len(module["flows"]), len(events["flows"])), ("cell", 7, 1))
        self.assertIn("status: เลือกจากรายการ; ค่าที่ใช้ได้ new, sold; ค่าเริ่มต้น new", create["details"])
        self.assertEqual(create["data"], ["stock_items.items (เขียน)"])
        self.assertTrue(any("reference_not_found" in x for x in create["exceptions"]))
        self.assertTrue(any("428 version_required" in x for x in update["exceptions"]))
        self.assertIn("GET /v1/items/{id}/delete-preflight", module["flows"][4]["api"])

    def test_an_older_kit_does_not_get_newer_operations(self) -> None:
        app = self.app({**CELL, "pyproject.toml": CELL["pyproject.toml"].replace("v2.0.2", "v1.0.11")})
        self.assertFalse([a for a in app["api"] if "preflight" in a["name"]])

    def test_a_repository_the_scan_cannot_read_is_still_listed(self) -> None:
        app = self.app({"main.lua": "x\n"})
        self.assertEqual((app["level"], app["screens"], app["api"]), ("scan", [], []))

    def test_repository_text_cannot_close_the_script_block(self) -> None:
        self.repo("shop", {**WEB, "README.md": "# S\n\nx </script><b>y\n", "docs/diagrams/01-business-process.md": "# P\n\nx </script><b>y\n"})
        page = catalog.render_html(self.collect())
        block = re.search(r'type="application/json">(.*?)</script>', page, re.S)
        assert block is not None
        self.assertEqual(json.loads(block.group(1))["apps"][0]["purpose"], "x </script><b>y")

    def test_check_fails_on_an_unclaimed_screen_and_files_are_owner_only(self) -> None:
        self.repo("shop", {**WEB, "app/refund/page.tsx": "1\n"})
        out = self.root / "out"
        self.assertEqual(catalog.main(["--root", str(self.root), "--out", str(out), "--check"]), 1)
        self.assertEqual((out / "index.html").stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
