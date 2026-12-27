// Tests for visual.mjs (what counts as a change) and for the shared files the catalog shows.
import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdir, mkdtemp, readFile, readdir, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { pictureName, runVisual } from "../visual.mjs";
import { PIECES } from "../catalog/pieces.mjs";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");

/** A two-page site in a new folder. @param {string} home */
async function site(home) {
  const dir = await mkdtemp(path.join(tmpdir(), "visual-"));
  await mkdir(path.join(dir, "out"));
  const page = (/** @type {string} */ body) => `<!doctype html><html lang="en"><title>t</title><style>body{margin:0;font:16px sans-serif}</style>${body}`;
  await writeFile(path.join(dir, "out", "index.html"), page(home));
  await writeFile(path.join(dir, "out", "b.html"), page("<p>second</p>"));
  await writeFile(path.join(dir, "design-floor.json"), JSON.stringify({ target: { static: "out" }, routes: ["/", "/b.html"] }));
  return { dir, page, run: (/** @type {object} */ o = {}) => runVisual({ config: path.join(dir, "design-floor.json"), baseline: path.join(dir, "base"), ...o }) };
}
const status = (/** @type {import("../visual.mjs").Row[]} */ rows) => Object.fromEntries(rows.map((r) => [r.name, r.status]));

test("visual: the same page is the same picture, a moved box is a change with its place", async () => {
  const s = await site('<div style="width:100px;height:50px;background:#1f5fbf"></div>');
  await s.run({ update: true });
  assert.deepEqual(status(await s.run()), { "home.390.png": "same", "home.1440.png": "same", "b-html.390.png": "same", "b-html.1440.png": "same" });

  await writeFile(path.join(s.dir, "out", "index.html"), s.page('<div style="width:100px;height:50px;margin-top:200px;background:#1f5fbf"></div>'));
  const rows = await s.run({ out: path.join(s.dir, "diff") });
  assert.equal(status(rows)["home.390.png"], "changed");
  assert.equal(status(rows)["b-html.390.png"], "same");
  const boxes = rows.find((r) => r.name === "home.390.png")?.regions ?? [];
  assert.deepEqual(boxes.map((b) => b.y).sort((a, b) => a - b), [0, 192]);
  const kept = await readdir(path.join(s.dir, "diff"));
  for (const f of ["home.390.png", "home.390.before.png", "home.390.diff.png", "report.json"]) assert.ok(kept.includes(f), f);
  assert.ok(!kept.includes("b-html.390.png"));
});

test("visual: clocks and endless animation do not make a change", async () => {
  const s = await site('<p id="t"></p><div style="width:20px;height:20px;background:red;animation:m 1s linear infinite"></div><style>@keyframes m{to{transform:translateX(200px)}}</style><script>t.textContent=new Date().toISOString()+" "+Date.now()</script>');
  await s.run({ update: true });
  assert.ok((await s.run()).every((r) => r.status === "same"));
});

test("visual: a new route, a removed one and a broken one are each named", async () => {
  const s = await site("<p>hello</p>");
  await s.run({ update: true });
  await writeFile(path.join(s.dir, "design-floor.json"), JSON.stringify({ target: { static: "out" }, routes: ["/", "/c.html"] }));
  let rows = status(await s.run({ widths: [390] }));
  assert.equal(rows["c-html.390.png"], "failed");
  assert.equal(rows["b-html.390.png"], "missing");
  await writeFile(path.join(s.dir, "out", "c.html"), s.page("<p>third</p>"));
  rows = status(await s.run({ widths: [390] }));
  assert.equal(rows["c-html.390.png"], "new");
});

test("visual: refuses both or neither of baseline and against, and two routes with one picture", async () => {
  const s = await site("<p>x</p>");
  await assert.rejects(s.run({ baseline: undefined }), /one of/);
  await assert.rejects(s.run({ against: "http://127.0.0.1:1" }), /one of/);
  await assert.rejects(s.run({ routes: ["/a-b", "/a/b"] }), /share the picture/);
  assert.equal(pictureName("/th/บทความ?page=2", 390), "th-บทความ-page-2.390.png");
  await rm(s.dir, { recursive: true });
});

test("catalog: every class the shared files define is shown on some page", async () => {
  const shown = JSON.stringify(PIECES) + (await readFile(path.join(ROOT, "catalog/build.mjs"), "utf8")) + (await readFile(path.join(ROOT, "catalog/pieces.mjs"), "utf8"));
  const missing = [];
  for (const file of ["components/ui.css", "shells/workspace.css", "patterns/document.css"]) {
    const css = (await readFile(path.join(ROOT, file), "utf8")).replace(/\/\*[\s\S]*?\*\//g, "").replace(/url\([^)]*\)/g, "");
    for (const c of new Set([...css.matchAll(/\.([a-z][a-z0-9-]*)/g)].map((m) => m[1]))) {
      if (!new RegExp(`[\\s"'\`.\\\\]${c}[\\s"'\`\\\\.]`).test(shown)) missing.push(`${file} .${c}`);
    }
  }
  assert.deepEqual(missing, []);
});

test("shared files use only colours that come from tokens, except paper and shadows", async () => {
  for (const file of ["components/ui.css", "shells/workspace.css"]) {
    const css = (await readFile(path.join(ROOT, file), "utf8")).replace(/\/\*[\s\S]*?\*\//g, "");
    assert.deepEqual(css.match(/#[0-9a-f]{3,8}\b/gi) ?? [], [], file);
    const tokens = await readFile(path.join(ROOT, "tokens.css"), "utf8");
    const unknown = [...new Set([...css.matchAll(/var\((--[a-z0-9-]+)/g)].map((m) => m[1]))].filter((v) => v !== "--tone" && !tokens.includes(`${v}:`));
    assert.deepEqual(unknown, [], file);
  }
});
