// Tests for visual.mjs (what counts as a change) and for the shared files the catalog shows.
import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdir, mkdtemp, readFile, readdir, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";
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

test("visual: a faint change of a whole panel is a change, one width leaves the others alone, a failed update keeps the old pictures", async () => {
  const panel = (/** @type {string} */ c) => `<div style="height:300px;background:${c}"></div>`;
  const s = await site(panel("#ffffff"));
  await s.run({ update: true });
  await writeFile(path.join(s.dir, "out", "index.html"), s.page(panel("#f7f7f7")));
  assert.equal(status(await s.run())["home.390.png"], "changed");
  await writeFile(path.join(s.dir, "out", "index.html"), s.page(panel("#ffffff")));
  assert.deepEqual(status(await s.run({ widths: [390] })), { "home.390.png": "same", "b-html.390.png": "same" });
  const kept = await readFile(path.join(s.dir, "base", "home.390.png"));
  // 390 px is 24 cells and 6 px: a faint strip in that last narrow cell counts too.
  await writeFile(path.join(s.dir, "out", "index.html"), s.page('<div style="height:300px;margin-left:384px;background:#f7f7f7"></div>'));
  assert.equal(status(await s.run({ widths: [390] }))["home.390.png"], "changed");
  await rm(path.join(s.dir, "out", "b.html"));
  assert.equal(status(await s.run({ update: true }))["b-html.390.png"], "failed");
  assert.equal((await readdir(path.join(s.dir, "base"))).length, 4);
  assert.ok(kept.equals(await readFile(path.join(s.dir, "base", "home.390.png"))));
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

test("catalog: a table that becomes blocks on a phone keeps its table roles", () => {
  for (const [table] of JSON.stringify(PIECES).replaceAll('\\"', '"').matchAll(/<table class="data" data-stack[\s\S]*?<\/table>/g)) {
    assert.match(table, /^<table class="data" data-stack role="table"/);
    assert.equal((table.match(/<tr\b/g) ?? []).length, (table.match(/<tr role="row"/g) ?? []).length);
    assert.equal((table.match(/<(td|th)\b/g) ?? []).length, (table.match(/<(td|th)[^>]* role="(cell|columnheader|rowheader)"/g) ?? []).length);
  }
});

test("shells: a link and a button in the shared pieces reach 4.5:1 in light and dark", async () => {
  const lum = (/** @type {string} */ hex) => {
    const n = hex.slice(1).replace(/^(.)(.)(.)$/, "$1$1$2$2$3$3");
    const [r, g, b] = [0, 2, 4].map((i) => parseInt(n.slice(i, i + 2), 16) / 255).map((c) => (c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4));
    return 0.2126 * r + 0.7152 * g + 0.0722 * b;
  };
  const ratio = (/** @type {string} */ a, /** @type {string} */ b) => { const [x, y] = [lum(a), lum(b)].sort((m, n) => n - m); return (x + 0.05) / (y + 0.05); };
  const alias = await readFile(path.join(ROOT, "aliases/shells.css"), "utf8");
  for (const [shell, root] of [["app", "as"], ["reader", "rs"], ["dashboard", "ds"]]) {
    const css = await readFile(path.join(ROOT, `shells/${shell}.css`), "utf8");
    const rules = alias.slice(alias.indexOf(`.${root} {`)).split("}")[0];
    const [light, dark] = [css.split("@media (prefers-color-scheme: dark)")[0], css.split("@media (prefers-color-scheme: dark)")[1].split("\n}")[0]];
    for (const [theme, block] of [["light", light], ["dark", dark]]) {
      const value = (/** @type {string} */ token) => {
        const name = new RegExp(`${token}: var\\((--[a-z-]+)\\)`).exec(rules)?.[1];
        const hex = new RegExp(`${name}: (#[0-9a-f]{3,6})`).exec(block) ?? new RegExp(`${name}: (#[0-9a-f]{3,6})`).exec(light);
        assert.ok(hex, `${shell} ${theme} ${token}`);
        return hex[1];
      };
      for (const ground of ["--color-bg", "--color-surface"]) assert.ok(ratio(value("--color-accent"), value(ground)) >= 4.5, `${shell} ${theme} link on ${ground}`);
      assert.ok(ratio(value("--color-accent-fg"), value("--color-accent")) >= 4.5, `${shell} ${theme} button`);
    }
  }
});

test("shells: a shared button keeps its own colour and weight inside each shell", async () => {
  const text = (/** @type {string} */ file) => readFile(path.join(ROOT, file), "utf8");
  const [tokens, alias, ui] = await Promise.all(["tokens.css", "aliases/shells.css", "components/ui.css"].map(text));
  const browser = await chromium.launch();
  try {
    for (const [shell, root] of [["app", "as"], ["reader", "rs"], ["dashboard", "ds"]]) {
      // As aliases/shells.css and components/ui.css tell an app to import them.
      const css = `@layer base { ${tokens} }\n${await text(`shells/${shell}.css`)}\n${alias}\n@layer components { ${ui} }`;
      for (const colorScheme of /** @type {const} */ (["light", "dark"])) {
        const page = await browser.newPage({ colorScheme });
        await page.setContent(`<!doctype html><html lang="en"><title>t</title><style>${css}</style><body><div class="${root}"><button class="btn btn-primary">a</button><button class="btn btn-danger">b</button><button class="btn btn-quiet">c</button><button id="own">d</button><i style="color:var(--color-accent-fg)"></i><i style="color:var(--color-danger)"></i><i style="color:var(--color-accent)"></i></div>`);
        const got = await page.evaluate(() => {
          const color = (/** @type {Element} */ e) => getComputedStyle(e).color;
          const own = /** @type {Element} */ (document.querySelector("#own"));
          return {
            buttons: [...document.querySelectorAll(".btn")].map(color), wanted: [...document.querySelectorAll("i")].map(color),
            weight: getComputedStyle(/** @type {Element} */ (document.querySelector(".btn"))).fontWeight, reset: color(own) === color(/** @type {Element} */ (own.parentElement)),
          };
        });
        assert.deepEqual(got.buttons, got.wanted, `${shell} ${colorScheme}`);
        assert.equal(got.weight, "600", `${shell} ${colorScheme}`);
        assert.ok(got.reset, `${shell} ${colorScheme}: a plain button still takes the text colour`);
        await page.close();
      }
    }
  } finally {
    await browser.close();
  }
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
