#!/usr/bin/env python3
"""Characterization test of the owner CLI (infra/cli.ts): stdout, stderr and exit code for each command.

The CLI loads its stores from the mcp-aggregator checkout (SOLO_MCP_ROOT). Here that checkout is a small stub
written into a temp folder, so every command runs offline and deterministically; each stub logs the call it got
(``[stub] ...``), which pins what the CLI passes to the stores. ``go`` and ``bash`` are left off PATH, so the
sync and portfolio-progress shell-outs fail the same way every time. The record was made with the command chain
as ``switch (command)``, before it became a table of handlers. Everything is made up (this repository is public).
Re-record only on purpose: ``GOLDEN_RECORD=1 python3 infra/tests/quality/owner_cli_characterization_test.py``.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
TSX = ROOT / "infra/node_modules/.bin/tsx"
FIXTURE = Path(__file__).with_name("owner_cli_characterization.json")

STUBS = {
    "task-state": """
export const taskStatusSchema = {
  safeParse: (v: string) => ['todo', 'in_progress', 'done', 'blocked', 'cancelled'].includes(v)
    ? { success: true, data: v } : { success: false },
};
export async function updateTask(_store: unknown, id: number, fields: Record<string, unknown>) {
  console.log('[stub] updateTask', id, JSON.stringify(fields));
  return Object.keys(fields).length ? 'updated' : 'empty';
}
""",
    "task-store": """
export const compareValues = (a: any, b: any) => (a < b ? -1 : a > b ? 1 : 0);
export const legacyTaskRow = (t: any) => t;
const TASKS = [
  { id: 1, title: 'Write docs', status: 'todo', priority: 2, project: 'alpha', created_at: '2030-01-01', sync_status: 'local' },
  { id: 2, title: 'Fix bug', status: 'in_progress', priority: 1, project: 'beta', created_at: '2030-01-02', sync_status: 'dirty',
    due_date: '2030-02-01', parent_task_id: 1 },
  { id: 3, title: 'Employer item', status: 'done', priority: 1, project: 'alpha', created_at: '2030-01-03', sync_status: 'synced',
    external_source: 'leantime', external_id: 'L-9' },
  { id: 4, title: 'Odd item', status: 'weird', priority: 4, created_at: '2030-01-04', sync_status: 'other',
    external_source: 'other', external_id: 'X-1' },
];
export function openTaskStore(name: string, opts: unknown) {
  console.log('[stub] openTaskStore', name, JSON.stringify(opts));
  if (process.env.STUB_FAIL_TASKS) throw new Error('stub: task store down');
  return {
    get: async (id: number) => TASKS.find((t) => t.id === id) ?? null,
    create: async (fields: unknown, opts: unknown) => { console.log('[stub] create', JSON.stringify(fields), JSON.stringify(opts)); return 77; },
    list: async () => TASKS,
    roleSuggestions: async (q: unknown) => { console.log('[stub] roleSuggestions', JSON.stringify(q));
      return [{ task: 1, role_id: 'r1' }, { task: 1, role_id: 'r2' }, { task: 2, role_id: 'r3' }]; },
  };
}
""",
    "habits-store": """
const HABITS = [
  { id: 1, name: 'Read', category: 'learning', current_streak: 3, best_streak: 9, priority: 2, target_duration_minutes: 30, preferred_time: 'morning' },
  { id: 2, name: 'Run', category: 'health', current_streak: 0, best_streak: 2, priority: 1 },
  { id: 3, name: 'Write', category: 'work', current_streak: 5, best_streak: 5, priority: 2 },
];
export function openHabitsStore(name: string, opts: unknown) {
  console.log('[stub] openHabitsStore', name, JSON.stringify(opts));
  return {
    habits: async (q: unknown) => { console.log('[stub] habits', JSON.stringify(q)); return [...HABITS]; },
    habit: async (id: number) => HABITS.find((h) => h.id === id) ?? null,
    habitLogs: async (q: any) => { console.log('[stub] habitLogs', JSON.stringify({ ...q, from: '<D>', to: '<D>' })); return [{ habit_id: 1 }, { habit_id: 3 }]; },
    logHabit: async (id: number, date: string, fields: unknown) => { console.log('[stub] logHabit', id, date, JSON.stringify(fields)); },
  };
}
""",
    "cell-store": """
const DATA: Record<string, any[]> = {
  skills: [
    { id: 1, name: 'Python', progress_percent: 85, status: 'proficient', level: 'advanced', category_id: 1, priority: 2 },
    { id: 2, name: 'Go', progress_percent: 30, status: 'learning', level: 'beginner', category_id: 2, priority: 1 },
    { id: 3, name: 'Rust', progress_percent: 0, status: 'not_started', level: 'beginner', category_id: 2, priority: 1 },
  ],
  'skill-categories': [{ id: 1, slug: 'ai-ml', name: 'AI' }, { id: 2, slug: 'systems', name: 'Systems' }],
  goals: [
    { id: 1, title: 'Ship it', type: 'quarter', category: 'work', status: 'active', progress_percent: 42, priority: 2, due_date: '2030-01-01' },
    { id: 2, title: 'Rest', type: 'year', category: 'life', status: 'planning', progress_percent: 5, priority: 1 },
    { id: 3, title: 'Old', type: 'year', category: 'work', status: 'done', progress_percent: 100, priority: 3 },
  ],
  projects: [
    { id: 1, name: 'Alpha', category: 'app', status: 'active', progress_percent: 60, priority: 1, description: 'x'.repeat(80) },
    { id: 2, name: 'Beta', category: 'tool', status: 'paused', progress_percent: 10, priority: 2 },
  ],
  'project-repos': [{ project_id: 1 }, { project_id: 1 }, { project_id: 2 }],
};
export function openCellStore(cell: string, name: string, opts: unknown) {
  console.log('[stub] openCellStore', cell, name, JSON.stringify(opts));
  return {
    list: async (table: string, filters: Record<string, any> = {}) => {
      console.log('[stub] list', table, JSON.stringify(filters));
      return (DATA[table] ?? []).filter((row) => Object.entries(filters).every(([k, v]) => Array.isArray(v) ? v.includes(row[k]) : row[k] === v));
    },
    get: async (table: string, id: number) => (DATA[table] ?? []).find((r) => r.id === id) ?? null,
    update: async (table: string, id: number, fields: unknown) => { console.log('[stub] update', table, id, JSON.stringify(fields)); },
    create: async (table: string, fields: any) => { console.log('[stub] create', table, JSON.stringify({ ...fields, logged_at: '<T>' })); },
  };
}
""",
    "crm-ledger": """
export async function ledgerSection(fn: (l: any) => Promise<any>) {
  if (process.env.STUB_LEDGER_DOWN) return { available: false, reason: 'stub ledger down' };
  const data = await fn({ revenue: async (q: unknown) => { console.log('[stub] ledger.revenue', JSON.stringify(q)); return {
    rows: [
      { revenue_date: '2030-01-05', currency: 'THB', amount: 50000, source_type: 'service', source_name: 'Client A' },
      { revenue_date: '2030-01-06', currency: 'USD', amount: 120.5, source_type: 'product' },
    ], totals: { THB: 50000, USD: 120.5 } }; } });
  return { available: true, data };
}
export function openCrmLedger() {
  return { addRevenue: async (fields: unknown) => {
    console.log('[stub] addRevenue', JSON.stringify(fields));
    if (process.env.STUB_LEDGER_DOWN) throw new Error('stub ledger down');
    return { outcome: 'created' };
  } };
}
export const totalThb = (totals: Record<string, number>) => totals.THB + (totals.USD ?? 0) * 30;
""",
    "portfolio-reads": """
export const skillStats = (rows: any[]) => ({ total: rows.length,
  avg_progress: rows.length ? rows.reduce((s, r) => s + r.progress_percent, 0) / rows.length : 0, total_hours: 12.4 });
export const withCategory = (rows: any[], cats: any[]) => rows.map((r) => {
  const c = cats.find((x) => x.id === r.category_id);
  return { ...r, category_name: c?.name, category_slug: c?.slug };
});
export function sortRows(rows: any[], ...specs: string[][]) {
  return [...rows].sort((a, b) => {
    for (const [field, dir] of specs) {
      const x = a[field] ?? Infinity, y = b[field] ?? Infinity;
      if (x !== y) return (x < y ? -1 : 1) * (dir === 'desc' ? -1 : 1);
    }
    return 0;
  });
}
""",
    "delivery-context": """
export class DeliveryContextError extends Error { code = 'stub_delivery_error'; }
export const parseDeliveryCliArgs = (args: string[]) => { if (args[0] === 'bad') throw new DeliveryContextError('bad'); return { args }; };
export async function getDeliveryContext(parsed: any, opts: any) {
  if (parsed.args[0] === 'boom') throw new Error('stub boom');
  return { status: parsed.args[0] === 'partial' ? 'partial' : 'ready', parsed,
    architecture_tools: String(opts.env.SOLO_ARCHITECTURE_TOOLS).replace(process.cwd(), '<CWD>') };
}
""",
}

CASES: list[dict] = [
    {"args": a} for a in [
        [], ["help"], ["frobnicate"], ["constructor"], ["__proto__"], ["--help"], ["Tasks"], ["DASHBOARD"],
        ["review"], ["audit"],
        ["delivery"], ["delivery", "overview", "--json"], ["delivery", "partial"], ["delivery", "bad"], ["delivery", "boom"],
        ["dashboard"], ["health"],
        ["skills"], ["skills", "--category", "ai-ml"], ["skills", "--status", "learning", "--level", "beginner"],
        ["skills", "--category", "nope"], ["skills", "--category"],
        ["progress"], ["progress", "1"], ["progress", "x", "5"], ["progress", "0", "5"], ["progress", "9", "5"],
        ["progress", "1", "95"], ["progress", "2", "60", "--note", "going well"], ["progress", "2", "25", "--hours", "1.5"],
        ["progress", "3", "10", "--note", "n", "--hours", "x"], ["progress", "3", "0"],
        ["goals"], ["goals", "--status", "active", "--category", "work"], ["projects"], ["projects", "--category", "app", "--status", "active"],
        ["revenue"], ["revenue", "list"], ["revenue", "add"], ["revenue", "add", "--amount", "5"],
        ["revenue", "add", "--amount", "50000", "--type", "service", "--date", "2030-01-02"],
        ["revenue", "add", "--amount", "12.5", "--type", "product", "--date", "2030-01-03", "--name", "Client Z",
         "--description", "made up", "--currency", "USD"],
        ["habits"], ["habits", "list"], ["habits", "log"], ["habits", "log", "0"], ["habits", "log", "1"],
        ["habits", "log", "2", "--date", "2030-01-01", "--duration", "30"], ["habits", "log", "99", "--duration", "x"],
        ["tasks"], ["tasks", "list"], ["tasks", "bogus"], ["tasks", "--status", "todo"], ["tasks", "--project", "alpha"],
        ["tasks", "--type", "work"], ["tasks", "--type", "personal", "--status", "in_progress"], ["tasks", "--status", "nothing"],
        ["tasks", "add"], ["tasks", "add", "--title"], ["tasks", "add", "--title", "Plain"],
        ["tasks", "add", "--title", "Full", "--priority", "2", "--project", "alpha", "--due", "2030-03-01",
         "--category", "ops", "--description", "d", "--parent", "1"],
        ["tasks", "add", "--title", "x", "--priority", "abc"], ["tasks", "add", "--title", "x", "--parent", "-1"],
        ["tasks", "add", "--title", "x", "--parent", "1.5"], ["tasks", "add", "--title", "x", "--parent", "abc"],
        ["tasks", "add", "--title", "x", "--parent", "0"], ["tasks", "add", "--title", "x", "--parent", "9"],
        ["tasks", "done"], ["tasks", "done", "0"], ["tasks", "done", "9"], ["tasks", "done", "1"],
        ["tasks", "update"], ["tasks", "update", "x"], ["tasks", "update", "9"], ["tasks", "update", "1"],
        ["tasks", "update", "1", "--status", "done"], ["tasks", "update", "1", "--status", "bogus"],
        ["tasks", "update", "1", "--progress", "150"], ["tasks", "update", "1", "--progress", "-5"],
        ["tasks", "update", "1", "--progress", "abc"], ["tasks", "update", "1", "--progress", "0"],
        ["tasks", "update", "2", "--priority", "5", "--title", "New", "--due", "2030-05-05", "--project", "gamma"],
        ["tasks", "sync"], ["tasks", "push"], ["tasks", "pull"],
        ["tasks", "sync", "--source", "todoist"], ["tasks", "push", "--source", "jira"], ["tasks", "pull", "--source", "notion"],
        ["tasks", "sync", "--source", "leantime"], ["tasks", "push", "--source", "leantime"], ["tasks", "pull", "--source", "leantime"],
    ]
] + [
    {"args": ["tasks"], "env": {"STUB_FAIL_TASKS": "1"}},
    {"args": ["tasks", "sync"], "env": {"STUB_FAIL_TASKS": "1"}},
    {"args": ["revenue"], "env": {"STUB_LEDGER_DOWN": "1"}},
    {"args": ["revenue", "add", "--amount", "5", "--type", "service", "--date", "2030-01-02"], "env": {"STUB_LEDGER_DOWN": "1"}},
    {"args": ["health"], "env": {"STUB_LEDGER_DOWN": "1"}},
    {"args": ["delivery", "overview"], "drop": ["delivery-context"]},
    {"args": ["dashboard"], "drop": ["cell-store"]},
]


def _norm(text: str, subs: list[tuple[str, str]]) -> str:
    for src, dst in subs:
        text = text.replace(src, dst)
    text = re.sub(r"\d{4}-\d{2}-\d{2}(?:T[\d:.]+Z)?", "<DATE>", text)
    text = re.sub(r"(?m)^\s+at .*$\n?", "", text)  # stack frames carry line numbers
    text = re.sub(r"(?<=\.ts):\d+(:\d+)?", "", text)
    return text


def run_all() -> list[dict]:
    tmp = Path(tempfile.mkdtemp(prefix="cli-char-"))
    try:
        mcp = {}
        for variant, drop in (("full", []), ("no-delivery", ["delivery-context"]), ("no-cells", ["cell-store"])):
            root = tmp / f"mcp-{variant}"
            (root / "src").mkdir(parents=True)
            for name, source in STUBS.items():
                if name not in drop:
                    (root / "src" / f"{name}.ts").write_text(source)
            mcp[tuple(drop)] = root
        know = tmp / "knowledge"
        (know / "projects" / "book-health").mkdir(parents=True)
        (know / "projects" / "book-health" / "a.md").write_text("x")
        (know / "knowledge").mkdir()
        (know / "knowledge" / "k.md").write_text("x")
        dev = tmp / "dev"
        for cat, repo in (("one", "alpha"), ("one", "beta"), ("two", "gamma")):
            repo_dir = dev / cat / repo
            repo_dir.mkdir(parents=True)
            subprocess.run(["git", "init", "-q", str(repo_dir)], check=True)
            if repo != "beta":
                (repo_dir / "f.txt").write_text("x")
        bin_dir = tmp / "bin"
        bin_dir.mkdir()
        for tool in ("node", "git"):
            (bin_dir / tool).symlink_to(shutil.which(tool))
        home = tmp / "home"
        home.mkdir()
        base = {k: v for k, v in os.environ.items() if not k.startswith(("SOLO_", "EMPIRE_", "STUB_"))}
        base.update(PATH=str(bin_dir),
                    SOLO_OPS_ROOT=str(ROOT), SOLO_KNOWLEDGE_ROOT=str(know), SOLO_BOOK_DEV_GITHUB_ROOT=str(dev),
                    EMPIRE_CLIENT_CONFIG="/nonexistent/client.env", EMPIRE_TASKS_API="", SOLO_EMPIRE_TASKS_BACKEND="",
                    SOLO_DIARY_STORE="off", EMPIRE_KNOWLEDGE_API="", HOME=str(home), NO_COLOR="1", TZ="UTC", LC_ALL="C.UTF-8", LANG="C.UTF-8",
                    SOLO_ARCHITECTURE_TOOLS="")
        results = []
        for case in CASES:
            env = dict(base, **case.get("env", {}))
            env["SOLO_MCP_ROOT"] = str(mcp[tuple(case.get("drop", []))])
            done = subprocess.run([str(TSX), "infra/cli.ts", *case["args"]], cwd=ROOT, env=env, capture_output=True,
                                  text=True, timeout=120, stdin=subprocess.DEVNULL, check=False)
            subs = [(str(tmp), "<TMP>"), (str(ROOT), "<ROOT>"), (os.path.expanduser("~"), "<HOME>")]
            results.append({"args": case["args"], "env": case.get("env", {}), "drop": case.get("drop", []),
                            "code": done.returncode, "stdout": _norm(done.stdout, subs), "stderr": _norm(done.stderr, subs)})
        return results
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


class OwnerCliCharacterization(unittest.TestCase):
    def test_every_command_keeps_its_output_and_exit_code(self) -> None:
        if not TSX.is_file() or not shutil.which("node") or not shutil.which("git"):
            raise unittest.SkipTest("owner CLI prerequisites (infra/node_modules, node, git) unavailable")
        got = run_all()
        if os.environ.get("GOLDEN_RECORD") == "1":
            FIXTURE.write_text(json.dumps(got, ensure_ascii=False, indent=1) + "\n")
            self.skipTest("recorded")
        want = json.loads(FIXTURE.read_text())
        self.assertEqual(len(got), len(want))
        for new, old in zip(got, want):
            with self.subTest(args=old["args"], env=old["env"], drop=old["drop"]):
                self.assertEqual(new, old)


if __name__ == "__main__":
    unittest.main()
