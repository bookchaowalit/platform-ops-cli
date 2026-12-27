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

    def test_alter_column(self) -> None:
        tables: dict = {}
        rc.read_sql("""CREATE TABLE b.plans (id int PRIMARY KEY, owner_scope text NOT NULL DEFAULT 'x' CHECK (owner_scope IN ('x', 'y')),
              amount double precision, parent int REFERENCES b.plans (id), CHECK (length(owner_scope) > 0));
            ALTER TABLE b.plans RENAME COLUMN owner_scope TO scope;
            DO $$ DECLARE c text; BEGIN FOR c IN SELECT conname FROM pg_constraint WHERE conrelid = 'b.plans'::regclass AND contype = 'c'
              AND conkey = ARRAY[(SELECT attnum FROM pg_attribute WHERE attrelid = 'b.plans'::regclass AND attname = 'scope')]
              LOOP EXECUTE format('ALTER TABLE b.plans DROP CONSTRAINT %I', c); END LOOP; END $$;
            ALTER TABLE b.plans ALTER COLUMN scope SET DEFAULT '', ALTER COLUMN amount TYPE numeric(19,4) USING amount::numeric(19,4),
              ALTER COLUMN amount SET NOT NULL;""", "1.sql", tables)
        self.assertEqual(tables["plans"].columns[1:3], [("scope", "text", "NOT NULL DEFAULT ''"), ("amount", "numeric(19,4)", "NOT NULL")])
        self.assertEqual(tables["plans"].constraints, ["CHECK (length(scope) > 0)"])
        self.assertIn('plans |o..o{ plans : "parent"', rc.render_data(rc.Facts("a/b", tables=tables)))

    def test_quoted_names_and_relations(self) -> None:
        tables: dict = {}
        rc.read_sql("""CREATE TABLE "User" ("userId" text PRIMARY KEY);
            CREATE TABLE "Card" (id int PRIMARY KEY, "userId" text NOT NULL, Owner text UNIQUE REFERENCES "User" ("userId"),
              other text REFERENCES "User", FOREIGN KEY ("userId") REFERENCES "User" ("userId"));
            CREATE UNIQUE INDEX one ON "Card" ("userId"); CREATE UNIQUE INDEX some ON "Card" (other) WHERE id > 1;""", "1.sql", tables)
        self.assertEqual(sorted(tables), ["Card", "User"])
        page = rc.render_data(rc.Facts("a/b", tables=tables))
        for line in ('User ||..o| Card : "userId"', 'User |o..o| Card : "owner"', 'User |o..o{ Card : "other"'):
            self.assertIn(line, page)

    def test_embedded_sql_waits_for_its_table(self) -> None:
        tables: dict = {}
        rc.read_embedded([("ALTER TABLE pay ADD COLUMN refunded bigint; CREATE TABLE refund (id int);", "a.py"),
                          ("CREATE TABLE pay (id int, kind text CHECK (kind IN ('a')));", "m.py"),
                          ("ALTER TABLE pay DROP CONSTRAINT pay_kind_check;", "z.py"),
                          ("ALTER TABLE elsewhere ADD COLUMN x int; CREATE TABLE lone (id int);", "z.py")], tables)
        self.assertEqual([c[0] for c in tables["pay"].columns], ["id", "kind", "refunded"])
        self.assertEqual(tables["pay"].columns[1], ("kind", "text", ""))
        self.assertEqual(sorted(tables), ["lone", "pay", "refund"])
        both: dict = {}
        rc.read_embedded([("CREATE TABLE u (n INTEGER);", "a.py"), ("CREATE TABLE u (n BIGINT);", "a.py")], both)
        self.assertEqual(both["u"].columns, [("n", "BIGINT", "")])

    def test_next_handler_reexport(self) -> None:
        found = rc.script_routes("export { login as GET, POST } from '@/lib/auth';", "app/api/login/route.ts")
        self.assertEqual([r[:2] for r in found], [("GET", "/api/login"), ("POST", "/api/login")])

    def test_computed_columns_are_flagged(self) -> None:
        tables: dict = {}
        rc.read_sql("CREATE TABLE a ({…}, run_id text NOT NULL, PRIMARY KEY (week)); CREATE TABLE b (id int);", "w.py", tables)
        self.assertEqual([tables["a"].partial, tables["b"].partial], [True, False])
        page = rc.render_data(rc.Facts("a/b", tables=tables))
        self.assertEqual(page.count("**Incomplete:**"), 1)

    def test_alembic_changes(self) -> None:
        tables: dict = {}
        for text in ("""
def upgrade():
    op.create_table("projects", sa.Column("id", sa.Uuid(), nullable=False), sa.PrimaryKeyConstraint("id"))
    op.create_table("assets", sa.Column("id", sa.Uuid()), sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("old", sa.Text()), sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"))
def downgrade():
    op.drop_table("assets")
""", """
def upgrade():
    op.add_column("projects", sa.Column("quality", sa.String(20), nullable=True))
    op.alter_column("projects", "quality", nullable=False, type_=sa.Text())
    op.drop_column("assets", "old")
    op.create_index("one", "assets", ["project_id"], unique=True)
"""):
            rc.alembic(rc.ast.parse(text), "v.py", tables)
        self.assertEqual(tables["projects"].columns, [("id", "Uuid()", "nullable=False"), ("quality", "Text()", "nullable=False")])
        self.assertEqual([c[0] for c in tables["assets"].columns], ["id", "project_id"])
        self.assertIn('projects ||..o| assets : "project_id"', rc.render_data(rc.Facts("a/b", tables=tables)))

    def test_empty_path_and_go_groups(self) -> None:
        tree = rc.ast.parse('router = APIRouter(prefix="/competitors")\n@router.get("")\ndef a(): ...')
        self.assertEqual([r[:2] for r in rc.python_routes(tree, "a.py")], [("GET", "/competitors")])
        go = """v1 := engine.Group("/api/v1")
            auth := v1.Group("/auth")
            engine.GET("/health", h)
            auth.POST("/login", h)
            open := v1.Group("")
            open.GET("", list)
            mux.HandleFunc("POST /plain", h)"""
        self.assertEqual([r[:2] for r in rc.script_routes(go, "r.go")],
                         [("GET", "/health"), ("POST", "/api/v1/auth/login"), ("GET", "/api/v1"), ("POST", "/plain")])

    def test_embedded_changes_keep_their_order(self) -> None:
        tables: dict = {}
        rc.read_embedded([("CREATE TABLE m (v INTEGER);", "a.py"), ("ALTER TABLE m ALTER COLUMN v TYPE BIGINT;", "a.py"),
                          ("ALTER TABLE m ALTER COLUMN v TYPE numeric(19,4);", "a.py")], tables)
        self.assertEqual(tables["m"].columns[0][1], "numeric(19,4)")

    def test_quoted_ddl_schemas_and_rename(self) -> None:
        tables: dict = {}
        rc.read_sql("""CREATE TABLE sales.events (id int PRIMARY KEY); CREATE TABLE audit.events (note text);
            CREATE TABLE child (e int REFERENCES sales.events (id));
            INSERT INTO log VALUES ('ran ALTER TABLE child ADD COLUMN phantom text;');
            ALTER TABLE audit.events ADD COLUMN at date; ALTER TABLE sales.events RENAME TO facts;""", "1.sql", tables)
        self.assertEqual({n: [c[0] for c in v.columns] for n, v in tables.items()}, {"facts": ["id"], "audit.events": ["note", "at"], "child": ["e"]})
        self.assertEqual(tables["child"].refs, [("e", "facts")])

    def test_alembic_batch_and_constants(self) -> None:
        tables: dict = {}
        rc.alembic(rc.ast.parse("""
NEW = "people"
def upgrade():
    op.create_table("users", sa.Column("id", sa.Integer()), sa.Column("old", sa.Text()))
    with op.batch_alter_table("users") as batch_op:
        batch_op.add_column(sa.Column("locked_until", sa.DateTime()))
        batch_op.drop_column("old")
        batch_op.create_unique_constraint("u", ["locked_until"])
    op.rename_table("users", NEW)
    op.rename_table("people", pick())
"""), "3.py", tables)
        self.assertEqual([c[0] for c in tables["people"].columns], ["id", "locked_until"])
        self.assertTrue(tables["people"].one_at_most("locked_until"))

    def test_handwritten_page_is_not_overwritten(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "docs/kb"
            (out / "repos").mkdir(parents=True)
            (out / "repos/a.md").write_text("by hand")
            with self.assertRaises(SystemExit):
                rc.apply({"repos/a.md": rc.MARKER}, out, False)

    def test_setting_names_a_system(self) -> None:
        systems = {"crm": "o/sales-crm", "identity": "o/platform-identity", "platform-data": "o/platform-data", "finance-api": "o/finance-api"}
        for key, want in {"EMPIRE_CRM_LEDGER_API": "o/sales-crm", "IDENTITY_SHADOW_URL": "o/platform-identity", "DATA_API_URL": "o/platform-data",
                          "FINANCE_API_URL": "o/finance-api", "CRM_DATABASE_URL": "", "COMMUNICATION_PUBLIC_URL": "", "DATABASE_URL": ""}.items():
            self.assertEqual(rc.named_system(key, systems), want, key)
        for path, no in {"scripts/a.mjs": True, "public/sw.js": True, "src/worker.ts": False, "api/media/http.ts": False}.items():
            self.assertEqual(bool(rc.NOT_SERVED.search(path)), no, path)

    def test_comments_targets_and_dropped_keys(self) -> None:
        tables: dict = {}
        rc.read_sql("""CREATE TABLE sales.events (id int PRIMARY KEY); CREATE TABLE audit.events (id int PRIMARY KEY);
            CREATE TABLE t (label text DEFAULT 'a--b', id int); -- it's a comment
            CREATE TABLE c (a int REFERENCES audit.events (id), b int, d int, CONSTRAINT fk_b FOREIGN KEY (b) REFERENCES sales.events (id));
            CREATE UNIQUE INDEX one ON c (a); ALTER TABLE c RENAME COLUMN a TO z; ALTER TABLE c DROP CONSTRAINT fk_b;""", "1.sql", tables)
        self.assertEqual([c[0] for c in tables["t"].columns], ["label", "id"])
        self.assertEqual(tables["c"].refs, [("z", "audit.events")])
        self.assertTrue(tables["c"].one_at_most("z"))

    def test_revisions_follow_their_chain(self) -> None:
        second = rc.ast.parse('revision = "b"\ndown_revision: str = "a"')
        first = rc.ast.parse('revision = "a"\ndown_revision = None')
        self.assertEqual([p for _, p in rc.revision_order([(second, "0.py"), (first, "1.py")])], ["1.py", "0.py"])

    def test_framework_comparisons_are_not_routes(self) -> None:
        tree = rc.ast.parse('app = FastAPI()\nif request.url.path.startswith("/v1/service/"): pass')
        self.assertEqual(rc.compared_paths(tree, "a.py"), [])

    def test_retired_sqlite_schema_is_left_out(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dump = Path(tmp) / "infra/database/schema.sql"
            dump.parent.mkdir(parents=True)
            dump.write_text("-- Solo Empire Database Schema\n")
            self.assertEqual(rc.retired_schema(Path(tmp)), "infra/database/")
            dump.write_text("-- mine\n")
            self.assertEqual(rc.retired_schema(Path(tmp)), "")

    def test_routes_registered_per_kind_are_written_out(self) -> None:
        source = """HABIT = Kind(name="habit")
def create_app():
    def register(kind, plural):
        @app.get(f"/v1/{plural}/{{record_id}}")
        def one(): ...
        @app.get(f"/v1/{kind.name}-logs")
        def logs(): ...
    register(HABIT, "habits")
    register(OTHER, plural="routines")
"""
        self.assertEqual([p for _, p, _ in rc.python_routes(rc.ast.parse(source), "a.py")],
                         ["/v1/habits/{record_id}", "/v1/habit-logs", "/v1/routines/{record_id}", "/v1/{…}-logs"])

    def test_long_text_is_cut_between_words_and_sentences(self) -> None:
        self.assertEqual(rc.cell("Deploys are railway up", 16), "Deploys are…")
        cut = rc.note("Runs on Railway. " * 200)
        self.assertIn("Runs on Railway. (Longer:", cut)
        self.assertEqual(rc.note("Short. Whole."), "Short. Whole.")

    def test_two_factories_keep_their_own_arguments(self) -> None:
        source = """def public():
    def register(plural):
        @app.get(f"/v1/{plural}")
        def one(): ...
    register("a")
def admin():
    def register(plural):
        @app.get(f"/admin/{plural}")
        def one(): ...
    register("b")
"""
        self.assertEqual([p for _, p, _ in rc.python_routes(rc.ast.parse(source), "a.py")], ["/v1/a", "/admin/b"])
        self.assertEqual(rc.mounts(rc.ast.parse('app.include_router(orders.router, prefix="/v1")\napp.include_router(orders.router, prefix="/v2")')),
                         {"orders": ["/v1", "/v2"]})

    def test_schema_twin_after_rename_and_dropped_primary_key(self) -> None:
        tables: dict = {}
        rc.read_sql("""CREATE TABLE sales.events (id int PRIMARY KEY); CREATE TABLE audit.events (id int);
            ALTER TABLE sales.events RENAME TO orders; ALTER TABLE audit.events ADD COLUMN seen date;
            ALTER TABLE orders DROP CONSTRAINT orders_pkey;""", "1.sql", tables)
        self.assertEqual([c[0] for c in tables["audit.events"].columns], ["id", "seen"])
        self.assertEqual((tables["orders"].primary, tables["orders"].columns[0][2]), ([], ""))

    def test_method_beside_a_compared_path(self) -> None:
        source = """if (pathname === '/healthz' && request.method === 'GET') return ok();
  if (pathname === '/stripe') {
    if (request.method !== 'POST') return reject(405);
  }
  if (pathname === '/any') return x();
"""
        self.assertEqual([r[:2] for r in rc.script_routes(source, "src/worker.ts")], [("GET", "/healthz"), ("POST", "/stripe"), ("ANY", "/any")])

    def test_dropped_keys_columns_and_copied_tables(self) -> None:
        tables: dict = {}
        rc.read_sql("""CREATE TABLE sales.orders (id int PRIMARY KEY, code text UNIQUE); CREATE TABLE audit.events (id int);
            ALTER TABLE audit.events RENAME TO orders;
            CREATE TABLE twin (LIKE orders INCLUDING DEFAULTS);
            CREATE TABLE pair (a int, b int, PRIMARY KEY (a, b), CHECK (b > 0)); ALTER TABLE pair ADD COLUMN c text DEFAULT 'x;y', DROP COLUMN b""", "1.sql", tables)
        self.assertEqual(([c[0] for c in tables["orders"].columns], [c[0] for c in tables["audit.orders"].columns]), (["id", "code"], ["id"]))
        self.assertEqual([c[2] for c in tables["twin"].columns], ["NOT NULL", ""])
        self.assertEqual(([c[0] for c in tables["pair"].columns], tables["pair"].primary, tables["pair"].constraints), (["a", "c"], [], []))

    def test_alembic_drops_constraints(self) -> None:
        tables: dict = {}
        rc.alembic(rc.ast.parse("""
def upgrade():
    op.create_table("a", sa.Column("id", sa.Integer(), primary_key=True))
    op.create_table("b", sa.Column("a_id", sa.Integer()), sa.Column("k", sa.Integer()), sa.UniqueConstraint("k", name="uq_k"))
    op.create_foreign_key("fk_ab", "b", "a", ["a_id"], ["id"])
    op.drop_constraint("fk_ab", "b", type_="foreignkey")
    with op.batch_alter_table("b") as batch:
        batch.drop_constraint("uq_k", type_="unique")
"""), "1.py", tables)
        self.assertEqual((tables["b"].refs, tables["b"].unique, tables["b"].constraints), ([], [], []))

    def test_adding_a_known_column_changes_nothing(self) -> None:
        tables: dict = {}
        rc.read_sql("CREATE TABLE j (m text NOT NULL); ALTER TABLE j ADD COLUMN IF NOT EXISTS m text; ALTER TABLE j ADD COLUMN IF NOT EXISTS {…} text", "a", tables)
        self.assertEqual(tables["j"].columns, [("m", "text", "NOT NULL")])

    def test_dropped_unique_index_allows_many(self) -> None:
        tables: dict = {}
        rc.read_sql("CREATE TABLE a (b int); CREATE UNIQUE INDEX one_b ON a (b); DROP INDEX IF EXISTS one_b;", "1.sql", tables)
        self.assertFalse(tables["a"].one_at_most("b"))

    def test_repository_list_shows_a_stopped_system(self) -> None:
        hub = rc.Hub(root=Path("."), systems=[{"id": "x", "status": "archived", "repo": {"name": "acme/x"}}],
                     roadmap={"acme/x": {"purpose": "P", "lifecycle": "active"}}, shared={})
        self.assertIn("| x | active | archived | P |", rc.render_repositories(hub, set(), []))

    def test_worker_that_refuses_every_other_path(self) -> None:
        source = """const route = url.pathname === '/' ? '' : url.pathname;
  if (url.pathname !== '/mcp') return jsonError(404, 'not_found');
  if (request.method !== 'POST') return jsonError(405, 'no');
"""
        self.assertEqual([r[:2] for r in rc.script_routes(source, "src/worker.ts")], [("POST", "/mcp")])

    def test_router_mounted_in_its_own_file(self) -> None:
        source = 'router = APIRouter()\n@router.get("/items")\ndef items(): ...\napp.include_router(router, prefix="/api")\n'
        self.assertEqual([r[:2] for r in rc.python_routes(rc.ast.parse(source), "main.py")], [("GET", "/api/items")])

    def test_sql_inside_a_revision_keeps_its_place(self) -> None:
        tables: dict = {}
        rc.alembic(rc.ast.parse("""
def upgrade():
    op.execute("CREATE TABLE a (id int PRIMARY KEY)")
    op.add_column("a", sa.Column("b", sa.Integer()))
"""), "1.py", tables)
        self.assertEqual([c[0] for c in tables["a"].columns], ["id", "b"])

    def test_cascade_plain_like_and_unique_index(self) -> None:
        tables: dict = {}
        rc.read_sql("""CREATE TABLE a (id int PRIMARY KEY); CREATE TABLE b (a int REFERENCES a, n int DEFAULT 1 CHECK (n > 0));
            CREATE TABLE c (LIKE b); DROP TABLE a CASCADE; CREATE UNIQUE INDEX u ON b (n);""", "1.sql", tables)
        self.assertEqual(tables["b"].refs, [])
        self.assertEqual([c[2] for c in tables["c"].columns], ["", ""])
        self.assertIn("UNIQUE INDEX (n)", rc.render_data(rc.Facts("o/x", tables=tables)))

    def test_helpers_of_a_revision_are_written_out(self) -> None:
        tables: dict = {}
        rc.alembic(rc.ast.parse("""
def _pk():
    return sa.Column("id", sa.UUID(), primary_key=True)
def _ts(name="created_at"):
    return sa.Column(name, sa.DateTime())
def _child(table, *cols, checks):
    op.create_table(table, _pk(), *cols, _ts(), sa.ForeignKeyConstraint(["p"], ["projects.id"], name=f"fk_{table}"), *checks)
def upgrade():
    op.create_table("projects", _pk(), _ts(), _ts("updated_at"))
    _child("costs", sa.Column("p", sa.UUID()), checks=(sa.CheckConstraint("p > 0"),))
"""), "1.py", tables)
        self.assertEqual([c[0] for c in tables["projects"].columns], ["id", "created_at", "updated_at"])
        self.assertEqual(([c[0] for c in tables["costs"].columns], tables["costs"].refs), (["id", "p", "created_at"], [("p", "projects")]))
        self.assertEqual(len(tables["costs"].constraints), 2)

    def test_two_services_with_a_table_of_one_name(self) -> None:
        tables: dict = {}
        rc.read_sql("CREATE TABLE projects (id int PRIMARY KEY, name text);", "services/video/a.sql", tables)
        rc.read_sql("CREATE TABLE projects (project_id int PRIMARY KEY, name text); CREATE TABLE files (p int REFERENCES projects(project_id));",
                    "services/hub/b.sql", tables)
        rc.read_sql("CREATE TABLE projects (id int PRIMARY KEY, name text, extra int);", "services/copy/c.sql", tables)
        self.assertEqual(sorted(tables), ["copy.projects", "files", "hub.projects", "projects"])
        self.assertEqual(tables["files"].refs, [("p", "hub.projects")])

    def test_second_service_changes_its_own_table(self) -> None:
        tables: dict = {}
        rc.read_sql("CREATE TABLE projects (id int PRIMARY KEY, name text);", "services/video/a.sql", tables)
        rc.alembic(rc.ast.parse("""
def upgrade():
    op.create_table("projects", sa.Column("project_id", sa.Integer(), primary_key=True))
    op.add_column("projects", sa.Column("extra", sa.Text()))
    op.create_index("one", "projects", ["extra"], unique=True)
    op.drop_index("one", table_name="projects")
"""), "services/hub/versions/1.py", tables)
        self.assertEqual([c[0] for c in tables["hub.projects"].columns], ["project_id", "extra"])
        self.assertEqual((len(tables["projects"].columns), tables["hub.projects"].unique), (2, []))

    def test_add_without_column_and_copied_keys(self) -> None:
        tables: dict = {}
        rc.read_sql("""CREATE TABLE a (x int, y int, PRIMARY KEY (x), UNIQUE (y)); CREATE TABLE b (LIKE a INCLUDING ALL);
            ALTER TABLE a ADD z date; ALTER TABLE a ADD CHECK (x > 0);""", "1.sql", tables)
        self.assertEqual([c[0] for c in tables["a"].columns], ["x", "y", "z"])
        self.assertEqual((tables["b"].primary, tables["b"].one_at_most("y")), (["x"], True))

    def test_rules_show_as_written(self) -> None:
        tables: dict = {}
        rc.read_sql(r"CREATE TABLE a (k text CHECK (k ~ '^a\.(b|c)$'), n text, CHECK (n ~ 'x|y'));", "1.sql", tables)
        page = rc.render_data(rc.Facts("o/x", tables=tables))
        self.assertIn(r"| `k` | text | `CHECK (k ~ '^a\.(b\|c)$')` |", page)
        self.assertIn("| `n` | text | — |", page)
        self.assertIn("- `CHECK (n ~ 'x|y')`", page)

    def test_only_the_pages_own_commit_is_ignored(self) -> None:
        self.assertTrue(rc.same("branch `main`, read at `aaaaaaaaaa`", "branch `main`, read at `bbbbbbbbbb`"))
        self.assertFalse(rc.same("check out at `aaaaaaaaaa`", "check out at `bbbbbbbbbb`"))

    def test_assigned_secrets_are_dropped(self) -> None:
        for text in ("PASSWORD=hunter-two npm start", "DB_PASSWORD='hunter-two' run", "tool --token hunter-two", "tool --api-key=hunter-two"):
            self.assertNotIn("hunter-two", rc.code(text), text)
        self.assertEqual(rc.code("behind a device-token API"), "behind a device-token API")
        self.assertEqual(rc.code("npm run build --secret-scan --verbose"), "npm run build --secret-scan --verbose")

    def test_same_table_name_in_a_second_schema(self) -> None:
        tables: dict = {}
        rc.read_sql("CREATE TABLE a (id int); CREATE TABLE audit.a (id int, who text); ALTER TABLE audit.a ADD COLUMN x int;", "1.sql", tables)
        self.assertEqual({k: len(t.columns) for k, t in tables.items()}, {"a": 1, "audit.a": 3})
        tables = {}
        rc.alembic(rc.ast.parse("""
def upgrade():
    op.create_table("a", sa.Column("id", sa.Integer()))
    op.create_table("a", sa.Column("id", sa.Integer()), sa.Column("who", sa.Text()), schema="audit")
    op.add_column("a", sa.Column("x", sa.Text()), schema="audit")
"""), "1.py", tables)
        self.assertEqual({k: len(t.columns) for k, t in tables.items()}, {"a": 1, "audit.a": 3})

    def test_a_path_that_is_refused_is_no_route(self) -> None:
        source = """def do_GET(self):
    if not path.startswith("/api/") or path == "/api/":
        return self.send(404)
    if path == "/healthz":
        return self.send(200)
"""
        self.assertEqual([r[:2] for r in rc.python_routes(rc.ast.parse(source), "server.py")], [("GET", "/healthz")])

    def test_router_mounted_inside_a_mounted_router(self) -> None:
        shop = rc.mounts(rc.ast.parse('from app import orders\nrouter = APIRouter(prefix="/shop")\nrouter.include_router(orders.router)\n'))
        self.assertEqual(shop, {"app.orders": ["/shop"]})
        included = {"orders": [("shop", "/shop")], "shop": [("main", "/v1"), ("main", "/v2")], "loop": [("loop", "/x")]}
        self.assertEqual(rc.places("orders", included), ["/v1/shop", "/v2/shop"])
        self.assertEqual(rc.places("loop", included), ["/x"])

    def test_second_unique_index_and_renamed_key(self) -> None:
        tables: dict = {}
        rc.read_sql("""CREATE TABLE p (id int PRIMARY KEY); CREATE TABLE c (id int REFERENCES p(id)); CREATE UNIQUE INDEX u1 ON c (id);
            CREATE UNIQUE INDEX u2 ON c (id); DROP INDEX u1; ALTER TABLE c RENAME COLUMN id TO parent_id;""", "1.sql", tables)
        self.assertTrue(tables["c"].one_at_most("parent_id"))
        self.assertEqual(tables["c"].columns, [("parent_id", "int", "REFERENCES p(id)")])

    def test_same_columns_in_two_named_schemas(self) -> None:
        tables: dict = {}
        rc.read_sql("CREATE TABLE public.e (id int); CREATE TABLE audit.e (id int);", "1.sql", tables)
        self.assertEqual(sorted(tables), ["audit.e", "e"])

    def test_addresses_behind_the_gateway(self) -> None:
        facts = rc.Facts("o/x")
        rc.read_addresses('A = "https://gateway.example-empire.com/v1/health"\nB = "https://gateway.example-empire.com/v1/life-time"', "wrangler.toml", facts)
        self.assertEqual(facts.through, {"health": "wrangler.toml", "life-time": "wrangler.toml"})
        self.assertIn("gateway.example-empire.com", facts.hosts)

    def test_nested_routers_in_one_file_and_requests_going_out(self) -> None:
        source = """outer = APIRouter(prefix="/outer")
child_router = APIRouter(prefix="/child")
@child_router.get("/item")
def item():
    return upstream_api.get("/search")
outer.include_router(child_router)
app.include_router(outer, prefix="/api")
"""
        self.assertEqual([r[:2] for r in rc.python_routes(rc.ast.parse(source), "main.py")], [("GET", "/api/outer/child/item")])

    def test_index_dropped_after_its_column_was_renamed(self) -> None:
        tables: dict = {}
        rc.read_sql("""CREATE TABLE a (x int); CREATE UNIQUE INDEX u ON a (x); ALTER TABLE a RENAME COLUMN x TO y; DROP INDEX u;
            CREATE TABLE audit.a (x int);""", "1.sql", tables)
        self.assertEqual((tables["a"].unique, sorted(tables)), ([], ["a", "audit.a"]))

    def test_alembic_rename_keeps_the_key_unique(self) -> None:
        tables: dict = {}
        rc.alembic(rc.ast.parse("""
def upgrade():
    op.create_table("a", sa.Column("x", sa.Integer()), sa.UniqueConstraint("x"))
    op.alter_column("a", "x", new_column_name="y")
"""), "1.py", tables)
        self.assertTrue(tables["a"].one_at_most("y"))

    def test_a_guard_that_excludes_a_method(self) -> None:
        source = """if (pathname === '/healthz' && request.method !== 'POST') { return ok(); }
if (pathname === '/send') {
  if (request.method !== 'POST') return refuse();
}
"""
        self.assertEqual([r[:2] for r in rc.script_routes(source, "worker.js")], [("ANY", "/healthz"), ("POST", "/send")])

    def test_one_table_name_in_two_schemas(self) -> None:
        tables: dict = {}
        rc.read_sql("""CREATE TABLE audit.events (at date); CREATE TABLE events (id int);
            CREATE TABLE copy (LIKE audit.events); ALTER TABLE audit.events ADD COLUMN who text;""", "1.sql", tables)
        self.assertEqual({n: [c[0] for c in t.columns] for n, t in tables.items()},
                         {"audit.events": ["at", "who"], "events": ["id"], "copy": ["at"]})

    def test_a_cascaded_drop_takes_the_reference_out_of_the_dictionary(self) -> None:
        tables: dict = {}
        rc.read_sql("""CREATE TABLE a (id int); CREATE TABLE b (a_id int NOT NULL REFERENCES a(id) ON DELETE CASCADE, c int);
            DROP TABLE a CASCADE;""", "1.sql", tables)
        self.assertEqual((tables["b"].columns[0][2], tables["b"].refs), ("NOT NULL", []))

    def test_alembic_checks_are_rules(self) -> None:
        tables: dict = {}
        rc.alembic(rc.ast.parse("""
def upgrade():
    op.create_table("a", sa.Column("p", sa.Integer(), sa.CheckConstraint("p < 9")), sa.CheckConstraint("p > 0", name="positive"))
"""), "1.py", tables)
        rules = " ".join(rc.table_rules(tables))
        self.assertTrue("p < 9" in rules and "p > 0" in rules)

    def test_summary_goes_on_in_a_list(self) -> None:
        self.assertEqual(rc.first_paragraph("# X\n\nIt sends a message for\n\n- a payment, and\n- a failed\n  intake.\n\nMore."),
                         "It sends a message for a payment, and a failed intake.")

    def test_a_router_mounted_two_levels_up_and_a_request_going_out(self) -> None:
        source = """from .items import router as items_router
outer = APIRouter(prefix="/outer")
outer.include_router(items_router, prefix="/child")
app.include_router(outer, prefix="/api")
"""
        self.assertEqual(rc.mounts(rc.ast.parse(source)), {"items": ["/api/outer/child"]})
        self.assertEqual([r[:2] for r in rc.script_routes("const p = await backendApi.get('/v1/people', o)\nrouter.get('/v1/x', h)", "a.ts")], [("GET", "/v1/x")])

    def test_array_default_and_dropped_inline_unique(self) -> None:
        self.assertEqual(rc.split_top("a text[] DEFAULT ARRAY['r', 'e'], b int"), ["a text[] DEFAULT ARRAY['r', 'e']", "b int"])
        tables: dict = {}
        rc.alembic(rc.ast.parse("""
def upgrade():
    op.create_table("a", sa.Column("x", sa.Integer(), unique=True))
    op.drop_constraint("a_x_key", "a", type_="unique")
"""), "1.py", tables)
        self.assertEqual((tables["a"].columns[0][2], tables["a"].unique), ("", []))

    def test_a_call_to_a_switched_off_system_is_marked(self) -> None:
        def row(ident: str, status: str) -> dict:
            return {"id": ident, "status": status, "repo": {"name": f"o/{ident}"}}
        hub = rc.Hub(Path("/"), [row("caller", "online"), row("alive", "online"), row("gone", "archived")], {}, {})
        facts = {n: rc.Facts(n) for n in ("o/caller", "o/alive", "o/gone")}
        facts["o/caller"].through = {"alive": "w.toml", "gone": "w.toml"}
        edges = rc.find_edges(facts, hub)
        self.assertEqual([(b, why.startswith(rc.OLD)) for _, b, why in edges], [("o/alive", False), ("o/gone", True)])
        self.assertIn(("`o/caller` `w.toml`", "names gone", "archived: nothing answers there"), rc.find_drift(facts, hub, Path("/"), edges))

    def test_the_next_branch_does_not_lend_its_method(self) -> None:
        source = """if (url.pathname === '/health') return ok();
if (request.method === 'POST' && url.pathname === '/send') return send();
"""
        self.assertEqual([r[:2] for r in rc.script_routes(source, "worker.js")], [("ANY", "/health"), ("POST", "/send")])

    def test_dropping_an_inline_rule_by_its_own_name(self) -> None:
        tables: dict = {}
        rc.read_sql("""CREATE TABLE a (id int); CREATE TABLE b (a_id int CONSTRAINT mine REFERENCES a(id) ON DELETE CASCADE NOT NULL,
            n int CONSTRAINT positive CHECK (n > 0) DEFAULT 1);
            ALTER TABLE b DROP CONSTRAINT mine; ALTER TABLE b DROP CONSTRAINT positive;""", "1.sql", tables)
        self.assertEqual(([c[2] for c in tables["b"].columns], tables["b"].refs), (["NOT NULL", "DEFAULT 1"], []))

    def test_two_routers_with_the_same_file_name(self) -> None:
        source = """from api.v1.router import router as first
from api.v2 import router as second
app.include_router(first, prefix="/v1")
app.include_router(second, prefix="/v2")
"""
        included = {name: [("api.main", p) for p in prefixes] for name, prefixes in rc.mounts(rc.ast.parse(source)).items()}
        self.assertEqual(rc.places(rc.module_of("api/v1/router.py"), included), ["/v1"])
        self.assertEqual(rc.places(rc.module_of("api/v2/__init__.py"), included), ["/v2"])

    def test_same_index_name_in_two_schemas_and_an_assigned_request(self) -> None:
        tables: dict = {}
        rc.read_sql("""CREATE TABLE a (x int); CREATE TABLE audit.b (y int); CREATE UNIQUE INDEX same ON a (x);
            CREATE UNIQUE INDEX same ON audit.b (y); DROP INDEX audit.same;""", "1.sql", tables)
        self.assertTrue(tables["a"].one_at_most("x"))
        self.assertEqual(rc.script_routes("const user = upstreamApi.get('/api/users', o)", "a.ts"), [])
        named = rc.mounts(rc.ast.parse("from one.api.router import router as a\napp.include_router(a, prefix='/one')"))
        self.assertEqual(rc.places("src.two.api.router", {n: [("main", p) for p in ps] for n, ps in named.items()}), [""])

    def test_public_table_after_one_of_another_schema(self) -> None:
        tables: dict = {}
        rc.read_sql("""CREATE TABLE audit.events (at date); CREATE TABLE public.events (id int, CHECK (id > 0));
            ALTER TABLE events ADD COLUMN who text; CREATE TABLE copy (LIKE events INCLUDING ALL);""", "1.sql", tables)
        self.assertEqual({n: [c[0] for c in t.columns] for n, t in tables.items()},
                         {"audit.events": ["at"], "events": ["id", "who"], "copy": ["id", "who"]})
        self.assertIn("CHECK (id > 0)", tables["copy"].constraints)

    def test_imported_module_named_router(self) -> None:
        self.assertEqual(rc.mounts(rc.ast.parse("from api.v2 import router\napp.include_router(router.router, prefix='/v2')")), {"api.v2.router": ["/v2"]})

    def test_part_of_the_key_is_an_identifying_relation(self) -> None:
        tables: dict = {}
        rc.read_sql("CREATE TABLE a (id int PRIMARY KEY); CREATE TABLE b (a_id int REFERENCES a (id), n int, PRIMARY KEY (a_id, n));", "1.sql", tables)
        self.assertIn('a ||--o{ b : "a_id"', rc.render_data(rc.Facts("a/b", tables=tables)))

    def test_the_test_command_takes_a_python_the_package_accepts(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / ".github/workflows").mkdir(parents=True)
            (root / "tests").mkdir()
            (root / "tests/test_x.py").write_text("")
            (root / "uv.lock").write_text("")
            (root / "pyproject.toml").write_text('[project]\nname = "x"\nrequires-python = ">=3.12"\n')
            (root / ".github/workflows/ci.yml").write_text('python-version: "3.11"\npython-version: "3.12"\n')
            facts = rc.Facts("o/x")
            rc.read_commands(root, facts)
        self.assertIn("--python 3.12", str(facts.commands))
        self.assertNotIn("3.11", str(facts.commands))

    def test_a_changed_dictionary_renews_the_commit_on_its_card(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder)
            card = rc.MARKER + "\n- Repository: x, read at `%s`\n"
            rc.apply({"repos/x.md": card % ("a" * 10), "data/x.md": rc.MARKER + " int"}, out, False)
            self.assertEqual(rc.apply({"repos/x.md": card % ("b" * 10), "data/x.md": rc.MARKER + " int"}, out, False)[0], [])
            self.assertEqual(rc.apply({"repos/x.md": card % ("b" * 10), "data/x.md": rc.MARKER + " text"}, out, False)[0], ["data/x.md", "repos/x.md"])

    def test_not_post_before_the_path(self) -> None:
        self.assertEqual([r[:2] for r in rc.script_routes('if (request.method !== "POST" && url.pathname === "/health") return ok()', "a.ts")], [("ANY", "/health")])
        self.assertEqual([r[:2] for r in rc.script_routes("""if (path === '/healthz') {
            if (method !== 'GET' && method !== 'HEAD') return no();
        }\n""", "a.ts")], [("GET", "/healthz")])

    def test_batches_and_public_after_another_schema(self) -> None:
        tables: dict = {}
        rc.alembic(rc.ast.parse("""def upgrade():
    op.create_table("events", sa.Column("a", sa.Text()), schema="audit")
    op.create_table("events", sa.Column("p", sa.Text()))
    with op.batch_alter_table("events", schema="audit") as b:
        b.add_column(sa.Column("batched", sa.Text()))
"""), "v.py", tables)
        self.assertEqual({n: [c[0] for c in t.columns] for n, t in tables.items()}, {"audit.events": ["a", "batched"], "events": ["p"]})

    def test_the_same_table_in_two_services(self) -> None:
        tables: dict = {}
        for service in "ab":
            rc.read_sql("CREATE TABLE jobs (id int PRIMARY KEY, n int);", f"services/{service}/1.sql", tables)
        rc.read_sql("ALTER TABLE jobs ADD COLUMN extra int;", "services/b/2.sql", tables)
        self.assertEqual({n: len(t.columns) for n, t in tables.items()}, {"jobs": 2, "b.jobs": 3})

    def test_a_renamed_key_is_followed_by_its_references(self) -> None:
        tables: dict = {}
        rc.read_sql("""CREATE TABLE parent (id int PRIMARY KEY); CREATE TABLE child (p int REFERENCES parent(id), id int);
            ALTER TABLE parent RENAME COLUMN id TO pk;""", "1.sql", tables)
        self.assertEqual(tables["child"].columns, [("p", "int", "REFERENCES parent(pk)"), ("id", "int", "")])

    def test_a_router_under_another_name(self) -> None:
        self.assertEqual(rc.mounts(rc.ast.parse("from routes.items import api as items_api\napp.include_router(items_api, prefix='/v1')")), {"routes.items": ["/v1"]})

    def test_a_route_in_a_trailing_comment(self) -> None:
        self.assertEqual([r[1] for r in rc.script_routes("app.get('/a//b', h); // app.get('/gone', h)\nx = 'http://y'; app.get('/c', h)", "a.ts")], ["/a//b", "/c"])

    def test_a_link_inside_code_is_no_link(self) -> None:
        spec = importlib.util.spec_from_file_location("link_check_guard", SCRIPT.with_name("link_check_guard.py"))
        guard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(guard)
        with tempfile.TemporaryDirectory() as folder:
            page = Path(folder) / "p.md"
            page.write_text("- `word ~ '[A-Z]([a-z])+'` and [`x`](x.md), [y](y.md)\n\\` [z](z.md) \\`\n")
            self.assertEqual([link[2] for link in guard.extract_links(page)], ["x.md", "y.md", "z.md"])

    def test_one_drop_of_several_tables(self) -> None:
        tables: dict = {}
        rc.read_sql("""CREATE TABLE x (id int PRIMARY KEY); CREATE TABLE y (id int PRIMARY KEY); CREATE TABLE z (y int REFERENCES y(id));
            DROP TABLE IF EXISTS x, y CASCADE;""", "1.sql", tables)
        self.assertEqual((list(tables), tables["z"].refs, tables["z"].columns), (["z"], [], [("y", "int", "")]))

    def test_an_index_of_another_service_stays(self) -> None:
        tables: dict = {}
        for service in "ab":
            rc.read_sql(f"CREATE TABLE t{service} (n int); CREATE UNIQUE INDEX one ON t{service} (n);", f"services/{service}/1.sql", tables)
        rc.read_sql("DROP INDEX one;", "services/b/2.sql", tables)
        self.assertEqual((len(tables["ta"].unique), len(tables["tb"].unique)), (1, 0))

    def test_a_password_after_a_user_name_is_dropped(self) -> None:
        for flag in ("-u ", "--user=", "--user '", "-u"):
            self.assertNotIn("hunter", rc.cell(f"curl {flag}" + "me" + ":hunter' https://x.test"))
        for quote in "\"'":
            self.assertEqual(rc.plain(f"curl -u {quote}me" + f":hunter two{quote} https://x.test/a"), f"curl -u {quote}me" + f":…{quote} https://x.test/a")
        self.assertEqual(rc.plain("curl -u me" + ":hunter https://x.test/a"), "curl -u me" + ":… https://x.test/a")
        self.assertEqual(rc.plain("sort -u a.txt"), "sort -u a.txt")

    def test_a_renamed_table_is_followed_in_the_rules(self) -> None:
        tables: dict = {}
        rc.read_sql("CREATE TABLE a (id int PRIMARY KEY); CREATE TABLE b (a int REFERENCES a(id)); ALTER TABLE a RENAME TO c;", "1.sql", tables)
        self.assertEqual((tables["b"].columns, tables["b"].refs), ([("a", "int", "REFERENCES c(id)")], [("a", "c")]))

    def test_required_text_and_its_length_are_rules(self) -> None:
        spec = {"resources": {"goal": {"fields": {"title": {"type": "text", "required": True, "max_length": 500}, "day": {"type": "date", "required": True}, "note": {"type": "text"}}}}}
        self.assertEqual(rc.cell_rules(spec), ["- `goal.title` (required): at most 500 characters", "- `goal.day` (required)"])

    def test_no_rule_is_left_out(self) -> None:
        table = rc.Table("t", "1.sql", columns=[("id", "int", "")], constraints=[f"CHECK (n{i} > 0)" for i in range(90)])
        spec = {"resources": {"t": {"fields": {"title": {"type": "text", "required": True}}}}}
        page = rc.render_card(rc.Facts("o/x", tables={"t": table}, cell_spec=spec), rc.Hub(Path("."), [], {}, {}), [])
        self.assertEqual((page.count("CHECK (n"), page.count("`t.title` (required)"), page.count("more rules")), (90, 1, 0))
        month = rc.Table("m", "1.sql", columns=[("at", "text", "CHECK (at ~ '(0[1-9]|1[0-2])')")])
        self.assertIn("`at ~ '(0[1-9]|1[0-2])'`", rc.table_rules({"m": month})[0])
        for check, loose in (("w IN ('A', NULL)", True), ("w IN ('A', 'NULL')", False), ("w IS NULL OR w IN ('A')", False)):
            table = rc.Table("m", "1.sql", columns=[("w", "text", f"CHECK ({check})")])
            self.assertEqual("does not limit" in rc.table_rules({"m": table})[0], loose, check)

    def test_every_path_under_a_prefix(self) -> None:
        self.assertEqual([r[:2] for r in rc.script_routes("if (url.pathname.startsWith('/heartbeat/')) return handleHeartbeat(request);\nif (url.pathname.startsWith('/x/')) skip();\n", "a.ts")],
                         [("ANY", "/heartbeat/…")])

    def test_methods_named_by_a_constant(self) -> None:
        code = "M = ['POST']\napp = FastAPI()\n@app.api_route('/v1/a', methods=M)\ndef a(): ...\n@app.api_route('/v1/b', methods=other.M)\ndef b(): ..."
        self.assertEqual([r[:2] for r in rc.python_routes(rc.ast.parse(code), "a.py")], [("POST", "/v1/a"), ("ANY", "/v1/b")])

    def test_summary_keeps_setting_names(self) -> None:
        self.assertEqual(rc.first_paragraph("Set `SOLO_DOCS_ROOT` for the _whole_ **tool**."), "Set SOLO_DOCS_ROOT for the whole tool.")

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
            "pyproject.toml": "[project]\nname = 'shop'\n[project.optional-dependencies]\ndev = ['pytest']\n[tool.pytest.ini_options]\n",
            "uv.lock": "",
            ".github/workflows/ci.yml": "jobs:\n  api:\n    with:\n      python-version: \"3.12\"\n",
            "cell.yaml": "cell: shop\nresources:\n  order: {plural: orders, table: orders}\n",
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
        for part in ("Takes orders from the site", "`/v1/orders`", "`SHOP_REGION`", "Used or named by: [site](site.md)", "../data/shop.md"):
            self.assertIn(part, card)
        self.assertIn("[shop](repos/shop.md)", (kb / "SYSTEMS.md").read_text())
        self.assertIn("`acme/lost`", (kb / "REPOSITORIES.md").read_text())
        drift = (kb / "DRIFT.md").read_text()
        self.assertIn('purpose says "Contract-only"', drift)
        self.assertIn("`docs/none.md`", drift)
        for page in kb.rglob("*.md"):
            self.assertNotIn(SHAPED, page.read_text(), page.name)

    def test_card_names_tests_gateway_and_open_findings(self) -> None:
        register = self.out / "docs/kb/CONTRADICTIONS.md"
        register.parent.mkdir(parents=True)
        register.write_text("## Open\n\n| `shop` | x |\n\n## Corrected\n\n| `site` | y |\n")
        self.run_cards()
        shop, site = ((self.out / f"docs/kb/repos/{n}.md").read_text() for n in ("shop", "site"))
        self.assertIn("`uv run --python 3.12 --extra dev pytest -q`", shop)
        self.assertIn("gateway.bookchaowalit.com/v1/shop/v1/orders", shop)
        self.assertIn("CONTRADICTIONS.md#open", shop)
        self.assertNotIn("CONTRADICTIONS.md#open", site)

    def test_heading_glued_to_text(self) -> None:
        self.assertEqual(rc.first_paragraph("# Shop\nSells tea.\n\nMore."), "Sells tea.")
        self.assertEqual(rc.first_paragraph("# Shop\n\n## Use\n\nSells tea."), "Sells tea.")

    def test_mounted_router_prefix_and_commented_route(self) -> None:
        self.repo("mix", {
            "README.md": "# Mix\n",
            "main.py": "from routes import orders\nfrom routes.items import router as items_router\n"
                       "app.include_router(orders.router, prefix='/v1')\napp.include_router(items_router, prefix='/v2')\n",
            "routes/orders.py": "@router.get('/orders')\ndef f(): ...\n",
            "routes/items.py": "@router.get('/items')\ndef f(): ...\n",
            "server.js": "// app.get('/old', f)\n/*\napp.get('/older', f)\n*/\napp.get('/api/*', f)\napp.get('/new', f)\n",
        })
        facts = rc.read_repo("acme/mix", self.hub / "r/mix")
        self.assertEqual({p for _, p, _ in facts.routes}, {"/v1/orders", "/v2/items", "/api/*", "/new"})

    def test_literals_from_code_are_not_copied(self) -> None:
        name, value = "_".join(("SHOP", "KEY")), "x" * 40
        self.assertEqual(rc.cell("=".join((name, value)) + " npm start"), name + "=… npm start")
        self.assertEqual(rc.cell("node /home/someone/a.js"), "node ~/a.js")
        self.assertNotIn(value, rc.defaults(f"NOT NULL DEFAULT '{value}'"))
        self.assertEqual(rc.defaults("DEFAULT 'open' CHECK (a IN ('open'))"), "DEFAULT 'open' CHECK (a IN ('open'))")

    def test_a_handwritten_page_in_another_encoding_is_no_card(self) -> None:
        page = self.out / "docs/kb/repos/lost.md"
        page.parent.mkdir(parents=True)
        page.write_bytes("caf\xe9".encode("cp1252"))
        self.assertFalse(rc.kept_card(page, "acme/lost"))

    def test_only_own_pages_are_removed(self) -> None:
        self.run_cards()
        folder = self.out / "docs/kb/repos"
        (folder / "handwritten.md").write_text("mine")
        (folder / "lost.md").write_text(f"{rc.MARKER}\n- Repository: `other/lost` (public)\n")
        self.run_cards()
        self.assertNotIn("(repos/lost.md)", (folder.parent / "REPOSITORIES.md").read_text())  # another owner's card
        (folder / "lost.md").write_text(f"{rc.MARKER}\n- Repository: `acme/lost` (public)\n")  # its clone is missing, not its repository
        self.run_cards()
        self.assertTrue((folder / "handwritten.md").exists())
        self.assertTrue((folder / "lost.md").exists())
        listed = (folder.parent / "REPOSITORIES.md").read_text()
        self.assertIn("[lost](repos/lost.md)", listed)  # a page that stays keeps its link
        self.assertIn("3 with a card", listed)
        self.assertIn("## No clone found", listed)
        roadmap = self.hub / "repository-catalog/roadmaps/a.yaml"
        roadmap.write_text(roadmap.read_text() + "  - {full_name: other/shop, local_path: r/other-shop, purpose: Same name, lifecycle: active}\n")
        (folder / "shop.md").write_text(f"{rc.MARKER}\n- Repository: `other/shop` (public)\n")
        self.run_cards()  # acme/shop takes the page over, so other/shop has none
        self.assertEqual((folder.parent / "REPOSITORIES.md").read_text().count("(repos/shop.md)"), 1)
        (folder / "shop.md").unlink()
        (folder / "shop.md").symlink_to(folder / "handwritten.md")
        with self.assertRaises(SystemExit):
            self.run_cards()
        self.assertEqual((folder / "handwritten.md").read_text(), "mine")

    def test_work_branch_is_not_read(self) -> None:
        shop = self.hub / "r/shop"
        subprocess.run(["git", "-C", str(shop), "remote", "add", "origin", str(self.out)], check=True)
        self.assertEqual(rc.read_repo("acme/shop", shop).commit, "")

    def test_repository_name_cannot_leave_the_folder(self) -> None:
        for name in ("acme/../../x", "acme/a/b", "acme/.."):
            with self.assertRaises(SystemExit):
                rc.slug(name)

    def test_wrong_hub_writes_nothing(self) -> None:
        rows = "".join(f"  - {{full_name: acme/gone{i}, local_path: r/gone{i}, purpose: x, lifecycle: active}}\n" for i in range(12))
        (self.hub / "repository-catalog/roadmaps/b.yaml").write_text("repos:\n" + rows)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.run_cards()[0], 2)
        self.assertFalse((self.out / "docs/kb").exists())

    def test_archived_drift(self) -> None:
        def drift(purpose: str) -> list:
            row = {"id": "old", "status": "archived", "repo": {"name": "acme/old"}}
            hub = rc.Hub(root=self.hub, systems=[row], roadmap={"acme/old": {"purpose": purpose, "lifecycle": "active"}}, shared={})
            return rc.find_drift({}, hub, self.out)
        self.assertEqual(drift("Archived 2026-10-13: old shop"), [])
        self.assertEqual(len(drift("Old shop")), 1)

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
        extra.write_text(rc.MARKER)
        self.run_cards()
        self.assertFalse(extra.exists())


if __name__ == "__main__":
    unittest.main()
