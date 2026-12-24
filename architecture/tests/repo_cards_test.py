#!/usr/bin/env python3
"""Tests of the knowledge-base card generator, on a made-up hub and repositories."""

from __future__ import annotations

import ast
import contextlib
import importlib.util
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "repo_cards.py"
spec = importlib.util.spec_from_file_location("repo_cards", SCRIPT)
assert spec and spec.loader
rc = importlib.util.module_from_spec(spec)
sys.modules["repo_cards"] = rc
spec.loader.exec_module(rc)

# A made-up value with the shape the generator withholds, built at run time.
SHAPED = "_".join(["ghp", "A" * 36])


def tables(sql: str) -> dict:
    found: dict = {}
    rc.read_sql(sql, "m.sql", found)
    return found


class Sql(unittest.TestCase):
    def test_create_alter_drop(self) -> None:
        found = tables("""
            CREATE TABLE app.orders (id uuid PRIMARY KEY, total numeric(19,4) NOT NULL CHECK (total >= 0), -- money, exact
              customer_id uuid REFERENCES app.customers(id), old text, UNIQUE (customer_id, total));
            CREATE TABLE gone (id int);
            ALTER TABLE app.orders ADD COLUMN note text, DROP COLUMN old;
            ALTER TABLE app.orders RENAME COLUMN note TO remark;
            DROP TABLE IF EXISTS gone;""")
        self.assertEqual(list(found), ["orders"])
        self.assertEqual([c[0] for c in found["orders"].columns], ["id", "total", "customer_id", "remark"])
        self.assertEqual(found["orders"].columns[1][1], "numeric(19,4)")
        self.assertEqual(found["orders"].refs, [("customer_id", "customers")])
        self.assertEqual(found["orders"].primary, ["id"])
        self.assertIn("total >= 0", rc.table_rules(found)[0])

    def test_like_copies_columns(self) -> None:
        found = tables("CREATE TABLE a (id int, x text); CREATE TABLE b (LIKE a INCLUDING DEFAULTS);")
        self.assertEqual([c[0] for c in found["b"].columns], ["id", "x"])


class Routes(unittest.TestCase):
    def test_fastapi(self) -> None:
        source = 'router = APIRouter(prefix="/v1")\n@router.get("/items")\ndef items(): ...\n@app.post("/hook")\ndef hook(): ...\n'
        self.assertEqual({r[:2] for r in rc.python_routes(ast.parse(source), "a.py")}, {("GET", "/v1/items"), ("POST", "/hook")})

    def test_hand_written_server(self) -> None:
        source = (
            'def handle(method, path):\n'
            '    if method == "GET" and path == "/ready": pass\n'
            '    if path in ("/health", "/healthz"): pass\n'
            'class H:\n'
            '    def do_POST(self):\n'
            '        if self.path.startswith("/api/events/"): pass\n'
            '        if file_path == "/v1/not-a-route": pass\n'
        )
        self.assertEqual({r[:2] for r in rc.compared_paths(ast.parse(source), "s.py")},
                         {("GET", "/ready"), ("ANY", "/health"), ("ANY", "/healthz"), ("POST", "/api/events/…")})

    def test_scripts(self) -> None:
        self.assertEqual(rc.script_routes("export async function GET() {}", "src/app/(shop)/api/items/[id]/route.ts")[0][:2], ("GET", "/api/items/[id]"))
        self.assertEqual(rc.script_routes("app.post('/v1/pay', h)", "src/index.ts")[0][:2], ("POST", "/v1/pay"))
        self.assertEqual(rc.script_routes('mux.HandleFunc("GET /healthz", h)', "main.go")[0][:2], ("GET", "/healthz"))


class Text(unittest.TestCase):
    def test_cell(self) -> None:
        self.assertEqual(rc.cell("a | b <x> `c<d`"), "a \\| b &lt;x> `c<d`")
        self.assertEqual(rc.code("x < y"), "x < y")
        self.assertIn("withheld", rc.cell(f"use {SHAPED}"))

    def test_cell_rules(self) -> None:
        found = rc.cell_rules({"resources": {"goal": {"fields": {
            "status": {"values": ["open", "done"], "required": True}, "share": {"min": 0, "max": 1}, "score": {"min": 1}}}}})
        self.assertEqual(found, ["- `goal.status` (required): one of open, done", "- `goal.share`: at least 0 and at most 1", "- `goal.score`: at least 1"])


class EndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.hub, self.out = Path(tmp.name) / "hub", Path(tmp.name) / "docs"
        registry = self.hub / "repository-catalog"
        (registry / "registries").mkdir(parents=True)
        (registry / "roadmaps").mkdir()
        (registry / "registries/online-systems.yaml").write_text("""systems:
  - {id: shop, name: Shop, status: online, url: "https://shop.acme-demo.net", runbook: docs/none.md, repo: {name: acme/shop, path: r/shop}}
  - {id: site, name: Site, status: online, url: "https://site.acme-demo.net", repo: {name: acme/site, path: r/site}}
""")
        (registry / "registries/shared-platform.yaml").write_text("systems: {}\n")
        (registry / "roadmaps/a.yaml").write_text("""repos:
  - {full_name: acme/shop, local_path: r/shop, purpose: Contract-only scaffold, lifecycle: active}
  - {full_name: acme/site, local_path: r/site, purpose: Web site, lifecycle: active}
  - {full_name: acme/lost, local_path: r/lost, purpose: Never cloned, lifecycle: active}
""")
        self.repo("shop", {
            "README.md": "# Shop\n\nTakes orders from the site and keeps them in one database.\n",
            "api.py": "import os\nK = os.environ['SHOP_REGION']\n@app.get('/v1/orders')\ndef f(): ...\n",
            "m/001.sql": "CREATE TABLE orders (id int PRIMARY KEY);",
            ".env.example": f"SHOP_REGION={SHAPED}\n",
        })
        self.repo("site", {"README.md": "# Site\n", "a.ts": "fetch('https://shop.acme-demo.net/v1/orders')\n"})

    def repo(self, name: str, files: dict[str, str]) -> None:
        root = self.hub / "r" / name
        for rel, text in files.items():
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text(text)
        subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
        self.commit(root)

    def commit(self, root: Path) -> None:
        subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false",
                        "commit", "-q", "--allow-empty", "--no-verify", "-m", "x"], check=True)

    def run_cards(self, *extra: str) -> tuple[int, str]:
        said = io.StringIO()
        with contextlib.redirect_stdout(said):
            code = rc.main(["--hub", str(self.hub), "--out", str(self.out), *extra])
        return code, said.getvalue()

    def test_pages(self) -> None:
        code, said = self.run_cards()
        self.assertEqual(code, 0)
        self.assertIn("1 repositories without a clone", said)
        kb = self.out / "docs/kb"
        card = (kb / "repos/shop.md").read_text()
        for part in ("Takes orders from the site", "`/v1/orders`", "`SHOP_REGION`", "Called by: [site](site.md)", "../data/shop.md"):
            self.assertIn(part, card)
        self.assertIn("[shop](repos/shop.md)", (kb / "SYSTEMS.md").read_text())
        self.assertIn("`acme/lost`", (kb / "REPOSITORIES.md").read_text())
        drift = (kb / "DRIFT.md").read_text()
        self.assertIn('purpose says "Contract-only"', drift)
        self.assertIn("`docs/none.md`", drift)
        for page in kb.rglob("*.md"):
            self.assertNotIn(SHAPED, page.read_text(), page.name)

    def test_check_and_stale_pages(self) -> None:
        self.assertEqual(self.run_cards("--check")[0], 1)
        self.assertFalse((self.out / "docs/kb").exists())
        self.run_cards()
        self.assertEqual(self.run_cards("--check")[0], 0)
        shop = self.hub / "r/shop"
        self.commit(shop)  # a new commit id alone changes nothing
        self.assertEqual(self.run_cards("--check")[0], 0)
        (shop / "api.py").write_text("@app.get('/v2/orders')\ndef f(): ...\n")
        self.assertEqual(self.run_cards("--check")[0], 0, "uncommitted work must not reach a card")
        self.commit(shop)
        self.assertEqual(self.run_cards("--check")[0], 1)
        extra = self.out / "docs/kb/repos/removed.md"
        extra.write_text("old")
        self.run_cards()
        self.assertFalse(extra.exists())


if __name__ == "__main__":
    unittest.main()
