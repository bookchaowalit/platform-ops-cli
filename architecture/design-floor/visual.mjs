#!/usr/bin/env node
// Visual regression: photographs an app's routes and says where they changed.
//
//   node visual.mjs --config design-floor.json --baseline visual-baseline            compare with saved pictures
//   node visual.mjs --config design-floor.json --baseline visual-baseline --update   save the pictures as they are now
//   node visual.mjs --config design-floor.json --against https://app.example.com     compare with another running copy
//
// Routes and the target come from the app's design-floor.json. Options: --widths 390,1440  --routes /a,/b
// --out DIR (new, before and diff pictures, report.json)  --mask "css selector"  --max-pixels 0
//
// Exit 0: nothing changed. 1: something changed (look at the pictures; --update accepts them). 2: it could not run.
// The clock, time zone, language, motion and caret are fixed, so two runs of the same page give the same picture.
import { mkdir, readFile, readdir, rm, writeFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { parseArgs } from "node:util";
import { chromium } from "playwright";
import { loadConfig, startTarget } from "./check.mjs";

/** @typedef {{ x: number, y: number, width: number, height: number }} Region */
/** @typedef {{ name: string, status: "same" | "changed" | "new" | "missing" | "failed", pixels?: number, regions?: Region[], detail?: string }} Row */

const HEIGHT = 900;
const NOW = "2026-01-15T03:00:00Z"; // 10:00 in Bangkok
// Fonts drawn the same on every Linux machine: no hinting, no sub-pixel colour.
export const LAUNCH = { args: ["--font-render-hinting=none", "--disable-lcd-text", "--force-color-profile=srgb"] };

/** "/th/a?x=1" at 390 → "th-a-x-1.390.png" @param {string} route @param {number} width */
export function pictureName(route, width) {
  const slug = route.replace(/[^\p{L}\p{N}]+/gu, "-").replace(/^-|-$/g, "") || "home";
  return `${slug}.${width}.png`;
}

/**
 * In the page: compares two PNGs pixel by pixel (colour distance as the eye weighs it, YIQ) and groups
 * what changed into boxes. A faint shimmer on the edge of a letter is below the threshold, but a faint change
 * that fills an area (a white panel gone light grey) counts: then most pixels of a 16 px cell differ.
 * @param {{ before: string, after: string }} arg
 */
async function diffInPage({ before, after }) {
  const load = async (/** @type {string} */ b64) => createImageBitmap(await (await fetch(`data:image/png;base64,${b64}`)).blob());
  const [a, b] = await Promise.all([load(before), load(after)]);
  const w = Math.max(a.width, b.width), h = Math.max(a.height, b.height);
  const pixels = (/** @type {ImageBitmap} */ img) => {
    const ctx = /** @type {OffscreenCanvasRenderingContext2D} */ (new OffscreenCanvas(w, h).getContext("2d", { willReadFrequently: true }));
    ctx.drawImage(img, 0, 0);
    return ctx.getImageData(0, 0, w, h).data;
  };
  const p = pixels(a), q = pixels(b);
  const canvas = new OffscreenCanvas(w, h);
  const ctx = /** @type {OffscreenCanvasRenderingContext2D} */ (canvas.getContext("2d"));
  const out = ctx.createImageData(w, h);
  const CELL = 16, cols = Math.ceil(w / CELL), cells = new Set();
  const faint = new Uint16Array(cols * Math.ceil(h / CELL));
  const clear = new Uint16Array(faint.length);
  for (let i = 0; i < p.length; i += 4) {
    const r = p[i] - q[i], g = p[i + 1] - q[i + 1], bl = p[i + 2] - q[i + 2];
    const y = 0.299 * r + 0.587 * g + 0.114 * bl, u = 0.596 * r - 0.274 * g - 0.322 * bl, v = 0.211 * r - 0.523 * g + 0.312 * bl;
    const far = 0.5053 * y * y + 0.299 * u * u + 0.1957 * v * v, hit = p[i + 3] !== q[i + 3] || far > 35215 * 0.01;
    const n = i / 4, cell = Math.floor(Math.floor(n / w) / CELL) * cols + Math.floor((n % w) / CELL);
    if (far > 1) faint[cell]++;
    const grey = 255 - (255 - (q[i] + q[i + 1] + q[i + 2]) / 3) * 0.25;
    out.data.set(hit ? [220, 20, 60, 255] : [grey, grey, grey, 255], i);
    if (hit) { clear[cell]++; cells.add(cell); }
  }
  faint.forEach((count, cell) => {
    // A cell on the right or bottom edge is smaller.
    const size = Math.min(CELL, w - (cell % cols) * CELL) * Math.min(CELL, h - Math.floor(cell / cols) * CELL);
    if (count < 0.8 * size) return;
    cells.add(cell); clear[cell] = count;
  });
  const changed = clear.reduce((sum, n) => sum + n, 0);
  ctx.putImageData(out, 0, 0);
  // Join touching cells into regions, so a report says "one box here", not a thousand pixels.
  const regions = [];
  while (cells.size) {
    const first = /** @type {number} */ (cells.values().next().value);
    const queue = [first];
    cells.delete(first);
    let x0 = Infinity, y0 = Infinity, x1 = 0, y1 = 0;
    while (queue.length) {
      const c = /** @type {number} */ (queue.pop()), cx = c % cols, cy = Math.floor(c / cols);
      x0 = Math.min(x0, cx); y0 = Math.min(y0, cy); x1 = Math.max(x1, cx); y1 = Math.max(y1, cy);
      for (let dy = -1; dy <= 1; dy++) for (let dx = -1; dx <= 1; dx++) {
        const nx = cx + dx, n = (cy + dy) * cols + nx;
        if (nx >= 0 && nx < cols && cells.delete(n)) queue.push(n);
      }
    }
    regions.push({ x: x0 * CELL, y: y0 * CELL, width: (x1 - x0 + 1) * CELL, height: (y1 - y0 + 1) * CELL });
  }
  ctx.strokeStyle = "#dc143c"; ctx.lineWidth = 2;
  for (const r of regions) ctx.strokeRect(r.x, r.y, r.width, r.height);
  const bytes = new Uint8Array(await (await canvas.convertToBlob({ type: "image/png" })).arrayBuffer());
  let bin = "";
  for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return { pixels: changed, regions, png: btoa(bin) };
}

/**
 * @param {import("playwright").Browser} browser @param {string} base @param {string} route @param {number} width @param {string} mask
 * @param {number | null} status
 */
async function photograph(browser, base, route, width, mask, status) {
  const context = await browser.newContext({ viewport: { width, height: HEIGHT }, reducedMotion: "reduce", locale: "th-TH", timezoneId: "Asia/Bangkok", serviceWorkers: "block" });
  try {
    const page = await context.newPage();
    await page.clock.setFixedTime(NOW);
    const answer = await page.goto(new URL(route, base).href, { waitUntil: "load", timeout: 45_000 });
    const code = answer?.status() ?? 0;
    if (status ? code !== status : code >= 400) throw new Error(`${route} answered ${code}`);
    // Late pictures load when they come near the screen: walk down once, then back up.
    await page.evaluate(async () => {
      await document.fonts.ready;
      for (let y = 0, n = 0; y < document.documentElement.scrollHeight && n < 60; y += innerHeight, n++) { scrollTo(0, y); await new Promise((r) => setTimeout(r, 60)); }
      scrollTo(0, 0);
      await Promise.race([Promise.all([...document.images].map((i) => i.decode().catch(() => {}))), new Promise((r) => setTimeout(r, 5000))]);
    });
    await page.waitForLoadState("networkidle", { timeout: 5000 }).catch(() => {});
    return await page.screenshot({ fullPage: true, animations: "disabled", caret: "hide", scale: "css", mask: mask ? [page.locator(mask)] : [] });
  } finally {
    await context.close();
  }
}

/**
 * @param {{ config: string, baseline?: string, against?: string, update?: boolean, widths?: number[], routes?: string[], out?: string, mask?: string, maxPixels?: number }} opts
 * @returns {Promise<Row[]>}
 */
export async function runVisual(opts) {
  const cfg = await loadConfig(opts.config);
  const { baseline, against, update = false, widths = [390, 1440], out, mask = "", maxPixels = 0 } = opts;
  if (!baseline === !against) throw new Error("give one of --baseline DIR or --against URL");
  if (update && !baseline) throw new Error("--update needs --baseline");
  const routes = opts.routes ? opts.routes.map((r) => cfg.routes.find((c) => c.path === r) ?? { path: r, status: null }) : cfg.routes;
  const wanted = routes.flatMap((r) => widths.map((width) => ({ ...r, width, name: pictureName(r.path, width) })));
  const twice = wanted.find((a, i) => wanted.findIndex((b) => b.name === a.name) !== i);
  if (twice) throw new Error(`two routes would share the picture ${twice.name}`);
  if (update && baseline) await mkdir(baseline, { recursive: true });
  if (out) await mkdir(out, { recursive: true });

  /** @type {Row[]} */
  const rows = [];
  /** @type {Map<string, Buffer>} */
  const taken = new Map();
  const target = await startTarget(cfg);
  /** @type {import("playwright").Browser | undefined} */
  let browser;
  try {
    const opened = (browser = await chromium.launch(LAUNCH));
    const compare = await opened.newPage();
    const jobs = wanted.entries();
    // Two runs of a page agree only when it gets the processor to itself for a moment: four at a time is safe.
    await Promise.all(Array.from({ length: 4 }, async () => {
      for (const [i, { path: route, status, width, name }] of jobs) {
        try {
          const after = await photograph(opened, target.url, route, width, mask, status);
          if (update) { taken.set(name, after); rows[i] = { name, status: "same" }; continue; }
          const before = against ? await photograph(opened, against, route, width, mask, status)
            : await readFile(path.join(/** @type {string} */ (baseline), name)).catch(() => null);
          if (!before) { rows[i] = { name, status: "new" }; if (out) await writeFile(path.join(out, name), after); continue; }
          if (before.equals(after)) { rows[i] = { name, status: "same", pixels: 0 }; continue; }
          const d = await compare.evaluate(diffInPage, { before: before.toString("base64"), after: after.toString("base64") });
          rows[i] = { name, status: d.pixels > maxPixels ? "changed" : "same", pixels: d.pixels, regions: d.regions };
          if (out && d.pixels > maxPixels) {
            await writeFile(path.join(out, name), after);
            await writeFile(path.join(out, name.replace(/png$/, "before.png")), before);
            await writeFile(path.join(out, name.replace(/png$/, "diff.png")), Buffer.from(d.png, "base64"));
          }
        } catch (e) {
          rows[i] = { name, status: "failed", detail: e instanceof Error ? e.message.split("\n")[0] : String(e) };
        }
      }
    }));
  } finally {
    await browser?.close();
    await target.stop();
  }
  // All of them or none: a baseline half old and half new would lie about both.
  if (update && baseline && !rows.some((r) => r.status === "failed")) for (const [name, picture] of taken) await writeFile(path.join(baseline, name), picture);
  // A picture nobody takes any more: the page went away, so the baseline must say so too.
  // With --update it is deleted, but only once every new picture is safe.
  if (baseline && !opts.routes && !(update && rows.some((r) => r.status === "failed"))) {
    const known = new Set(wanted.map((w) => w.name));
    for (const f of await readdir(baseline).catch(() => /** @type {string[]} */ ([]))) {
      if (known.has(f) || !widths.some((w) => f.endsWith(`.${w}.png`))) continue;
      if (update) await rm(path.join(baseline, f)); else rows.push({ name: f, status: "missing" });
    }
  }
  if (out) await writeFile(path.join(out, "report.json"), JSON.stringify(rows, null, 2) + "\n");
  return rows;
}

async function main() {
  const { values: v } = parseArgs({ options: {
    config: { type: "string", default: "design-floor.json" }, baseline: { type: "string" }, against: { type: "string" }, update: { type: "boolean", default: false },
    widths: { type: "string" }, routes: { type: "string" }, out: { type: "string" }, mask: { type: "string" }, "max-pixels": { type: "string", default: "0" },
  } });
  const widths = v.widths?.split(",").map(Number);
  if (widths?.some((n) => !Number.isInteger(n) || n < 200)) throw new Error("--widths takes numbers such as 390,1440");
  const maxPixels = Number(v["max-pixels"] || NaN);
  if (!Number.isInteger(maxPixels) || maxPixels < 0) throw new Error("--max-pixels takes a whole number, 0 or more");
  const rows = await runVisual({ config: v.config, baseline: v.baseline, against: v.against, update: v.update, widths, routes: v.routes?.split(","), out: v.out, mask: v.mask, maxPixels });
  const bad = rows.filter((r) => r.status !== "same");
  for (const r of bad) {
    console.log(`${r.status.padEnd(8)} ${r.name}${r.pixels ? `  ${r.pixels} pixels` : ""}${r.detail ? `  ${r.detail}` : ""}`);
    for (const b of r.regions?.slice(0, 5) ?? []) console.log(`           ${b.width}×${b.height} at ${b.x},${b.y}`);
  }
  if (v.update && bad.some((r) => r.status === "failed")) console.log(`nothing saved: ${v.baseline} stays as it was`);
  else console.log(v.update ? `saved ${rows.length - bad.length} picture(s) in ${v.baseline}` : `${rows.length} picture(s): ${rows.length - bad.length} same, ${bad.length} to look at`);
  return bad.some((r) => r.status === "failed") ? 2 : bad.length && !v.update ? 1 : 0;
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main().then((code) => { process.exitCode = code; }, (e) => { console.error(e.message); process.exitCode = 2; });
}
