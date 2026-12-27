#!/usr/bin/env node
// Builds the component catalog into catalog/dist: one static page per piece, the foundations and the domains.
//   node catalog/build.mjs
// ?domain=<id> shows a page in a domain's colours and ?theme=dark in the dark set; the switcher in the
// header does the same. The pages use the reference files as they are, so the catalog cannot drift from them.
import { cp, mkdir, readFile, rm, writeFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { PAGES, PIECES } from "./pieces.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const FLOOR = path.dirname(HERE);
const DIST = path.join(HERE, "dist");
const STYLES = ["tokens.css", "components/ui.css", "shells/workspace.css", "patterns/document.css"];

/** @type {Record<string, string>} */
const ENTITY = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" };
// The input is this folder's own examples, shown as code.
const esc = (/** @type {string} */ s) => s.replace(/[&<>"]/g, (c) => ENTITY[c]);
const read = (/** @type {string} */ f) => readFile(path.join(FLOOR, f), "utf8");
/** The declarations of the first plain `:root { … }` block of a preset. */
const rootBlock = (/** @type {string} */ css) => /^:root \{\n([\s\S]*?)\n\}/m.exec(css)?.[1] ?? "";
// The version in a file's stamp line.
const version = (/** @type {string} */ css) => /^\/\* design-floor \S+ (\S+)/.exec(css)?.[1] ?? "?";

const { domains } = JSON.parse(await readFile(path.join(HERE, "domains.json"), "utf8"));

await rm(DIST, { recursive: true, force: true });
await mkdir(path.join(DIST, "fonts"), { recursive: true });

const versions = [];
let css = '@layer base, components;\n@font-face { font-family: "Noto Sans Thai"; font-weight: 100 900; src: url("fonts/noto.woff2") format("woff2"); }\n@font-face { font-family: "Noto Serif Thai"; font-weight: 100 900; src: url("fonts/noto-serif.woff2") format("woff2"); }\n';
for (const file of STYLES) {
  const text = await read(file);
  versions.push([file, version(text)]);
  css += `@layer ${file === "tokens.css" ? "base" : "components"} {\n${text}\n}\n`;
}
for (const d of domains) {
  const preset = d.preset ? rootBlock(await read(d.preset)) : "";
  const lines = (/** @type {boolean} */ colour) => Object.entries(d.tokens).filter(([k]) => k.startsWith("--color-") === colour).map(([k, v]) => `  ${k}: ${v};`).join("\n");
  const own = lines(true), face = lines(false);
  // The dark set is shared here (an app writes its own), the face is the domain's in both.
  if (face) css += `:root[data-domain="${d.id}"] {\n${face}\n}\n`;
  if (preset || own) css += `:root[data-domain="${d.id}"]:not([data-theme="dark"]) {\n${preset}\n${own}\n}\n`;
}
css += await readFile(path.join(HERE, "catalog.css"), "utf8");
await writeFile(path.join(DIST, "catalog.css"), css);
for (const f of ["aliases/shells.css", "shells/app.css", "shells/reader.css", "shells/dashboard.css", "presets/book-brand.css", "presets/saas.css"]) versions.push([f, version(await read(f))]);
await cp(path.join(HERE, "fonts", "NotoSansThai-Variable.woff2"), path.join(DIST, "fonts", "noto.woff2"));
await cp(path.join(HERE, "fonts", "NotoSerifThai-Variable.woff2"), path.join(DIST, "fonts", "noto-serif.woff2"));

// Runs before the first paint, so a page opened in a theme never flashes another one.
await writeFile(path.join(DIST, "theme.js"), `(() => {
  const q = new URLSearchParams(location.search), root = document.documentElement;
  if (q.get("domain")) root.dataset.domain = q.get("domain");
  root.dataset.theme = q.get("theme") === "dark" ? "dark" : "light";
  addEventListener("DOMContentLoaded", () => {
    const domain = document.querySelector("#domain"), dark = document.querySelector("#dark");
    if (domain) domain.value = root.dataset.domain || "base";
    if (dark) dark.checked = root.dataset.theme === "dark";
    const go = () => { const n = new URLSearchParams(); if (domain.value !== "base") n.set("domain", domain.value); if (dark.checked) n.set("theme", "dark"); location.search = n; };
    domain?.addEventListener("change", go); dark?.addEventListener("change", go);
    for (const a of document.querySelectorAll("a[data-keep]")) a.search = location.search;
    for (const b of document.querySelectorAll("[data-open]")) b.addEventListener("click", () => document.getElementById(b.dataset.open).showModal());
  });
})();
`);

const head = (/** @type {string} */ title) => `<!doctype html>
<html lang="th">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>${title} · แคตตาล็อกดีไซน์กลาง</title><meta name="robots" content="noindex">
<script src="theme.js"></script><link rel="stylesheet" href="catalog.css">
</head>
<body>
<a class="skip-link" href="#main-content">ข้ามไปเนื้อหา</a>
`;
const PLACES = [["index.html", "เริ่มต้น"], ["foundations.html", "สี ตัวอักษร ระยะ"], ["domains.html", "โลกของแต่ละธุรกิจ"], ["shells.html", "โครงแอป"]];
const groups = [...new Set(PIECES.map((p) => p.group))];

const page = (/** @type {string} */ file, /** @type {string} */ title, /** @type {string} */ body) => {
  const item = (/** @type {string} */ href, /** @type {string} */ label) => `<li><a data-keep href="${href}"${href === file ? ' aria-current="page"' : ""}>${label}</a></li>`;
  return `${head(title)}<div class="ws"><div class="ws-side">
<header class="ws-top"><a class="ws-brand" data-keep href="index.html">ดีไซน์กลาง</a></header>
<nav class="ws-nav" aria-label="แคตตาล็อก"><details><summary>เมนู</summary><ul>${PLACES.map(([h, l]) => item(h, l)).join("")}${groups.map((g) => `<li><h2>${g}</h2><ul>${PIECES.filter((p) => p.group === g).map((p) => item(`${p.id}.html`, p.name)).join("")}</ul></li>`).join("")}</ul></details></nav>
</div><div class="ws-page"><form class="cat-switch" aria-label="เปลี่ยนโลกที่แสดง"><label for="domain">ดูในโลกของ</label><select class="input" id="domain">${domains.map((/** @type {any} */ d) => `<option value="${d.id}">${d.name}</option>`).join("")}</select><label class="pick"><input type="checkbox" id="dark">โหมดมืด (ใช้สีกลาง)</label></form>
<main id="main-content" tabindex="-1">${body}</main></div></div>
</body></html>
`;
};
const top = (/** @type {string} */ h1, /** @type {string} */ lede) => `<div class="page-head"><div><h1>${h1}</h1><p>${lede}</p></div></div>`;
const list = (/** @type {string[]} */ items) => `<ul class="cat-list">${items.map((i) => `<li>${i}</li>`).join("")}</ul>`;

/** The table roles Safari needs once a phone shows the rows as blocks (see data-stack in components/ui.css). @param {string} html */
const roles = (html) => html.replaceAll("<table class=\"data\" data-stack>", '<table class="data" data-stack role="table">').replace(/<(thead|tbody)>/g, '<$1 role="rowgroup">').replaceAll("<tr>", '<tr role="row">')
  .replaceAll('<th scope="col"', '<th scope="col" role="columnheader"').replaceAll('<th scope="row"', '<th scope="row" role="rowheader"').replace(/<td\b/g, '<td role="cell"');

for (const p of PIECES) {
  const states = p.states.map(([name, html], i) => `<section class="cat-state" aria-labelledby="s${i}"><h2 id="s${i}">${name}</h2><div class="cat-stage">${html}</div><details class="cat-code"><summary>ดูโค้ด</summary><pre tabindex="0" lang="en"><code>${esc(html)}</code></pre></details></section>`).join("\n");
  const rules = `<dl class="cat-rules"><div><dt>ใช้เมื่อ</dt><dd>${esc(p.use)}</dd></div>${p.not ? `<div><dt>ไม่ใช้เมื่อ</dt><dd>${esc(p.not)}</dd></div>` : ""}<div><dt>ให้ทุกคนใช้ได้</dt><dd>${esc(p.a11y)}</dd></div></dl>`;
  await writeFile(path.join(DIST, `${p.id}.html`), page(`${p.id}.html`, p.name, `${top(p.name, p.group)}${rules}${states}`));
}
for (const [file, title, body] of PAGES) await writeFile(path.join(DIST, file), `${head(title)}${body}\n</body></html>\n`);

const files = roles(`<table class="data" data-stack><caption>ไฟล์กลางและรุ่นล่าสุด</caption><thead><tr><th scope="col">ไฟล์</th><th scope="col">รุ่น</th></tr></thead><tbody>${versions.map(([f, v]) => `<tr><th scope="row" lang="en">${f}</th><td data-label="รุ่น">${v}</td></tr>`).join("")}</tbody></table>`);
await writeFile(path.join(DIST, "index.html"), page("index.html", "เริ่มต้น", `${top("ดีไซน์กลาง", "ทุกแอปใช้ง่ายแบบเดียวกัน แต่ไม่จำเป็นต้องหน้าตาเหมือนกัน")}
<div class="stack">
<section><h2>สามชั้น</h2>${list(["<strong>กฎคุณภาพ</strong> ทุกแอปต้องผ่าน: อ่านออก กดถูก ใช้คีย์บอร์ดได้ ใช้บนมือถือได้ ภาษาไทยไม่ถูกตัด", "<strong>ของกลาง</strong> ชื่อค่าสี ชิ้นส่วน โครงแอป และแบบเอกสาร ก๊อปไปใช้ทั้งไฟล์ ห้ามแก้ในแอป", "<strong>โลกของแอป</strong> สี ตัวอักษร ถ้อยคำ และหน้าแรก เป็นของแอปนั้น จดไว้ใน DESIGN.md"])}</section>
<section><h2>เหมือนกันทุกแอป</h2>${list(["หนึ่งหน้ามีชื่อหน้าเดียวและปุ่มหลักปุ่มเดียว", "คำเดียวกันแปลว่าอย่างเดียวกันทุกที่ ชื่อเมนู ชื่อหน้า และชื่อแท็บตรงกัน", "ย้อนกลับได้ดีกว่าถามก่อน ถามเฉพาะเรื่องที่เอากลับมาไม่ได้", "ข้อผิดพลาดบอกว่าเกิดอะไร และทำอะไรต่อ", "หน้าว่างให้ก้าวแรก", "ข้อมูลตัวอย่างเขียนบอกว่าเป็นตัวอย่าง"])}</section>
<section><h2>หยิบไปใช้</h2>${list(["เว็บใหม่เริ่มจาก web-starter ซึ่งมีไฟล์กลางครบแล้ว", "เว็บเดิมก๊อปไฟล์จาก design-floor/ ทั้งไฟล์ แล้วลบกฎซ้ำของแอปออก", "ค่าที่อยากให้ต่างใส่ใน app-theme.css"])}</section>
${files}</div>`));

const COLORS = [["--color-bg", "พื้นหน้า"], ["--color-surface", "พื้นกล่อง"], ["--color-fg", "ตัวอักษร"], ["--color-fg-muted", "ตัวอักษรรอง"], ["--color-accent", "สิ่งที่กดได้"], ["--color-accent-fg", "ตัวอักษรบนสีกด"], ["--color-border", "เส้นแบ่ง"], ["--color-control-border", "ขอบช่องกรอก"], ["--color-focus", "วงโฟกัส"], ["--color-success", "สำเร็จ"], ["--color-warning", "ต้องระวัง"], ["--color-danger", "ผิดพลาด"]];
await writeFile(path.join(DIST, "foundations.html"), page("foundations.html", "สี ตัวอักษร ระยะ", `${top("สี ตัวอักษร ระยะ", "ชื่อเหมือนกันทุกแอป ค่าเป็นของแต่ละแอป")}
<div class="stack">
<section><h2>สีตามหน้าที่</h2><ul class="cat-swatches">${COLORS.map(([v, n]) => `<li><span style="background:var(${v})"></span><strong>${n}</strong><code lang="en">${v}</code></li>`).join("")}</ul></section>
<section><h2>ขนาดตัวอักษร</h2><div class="cat-type">${["5xl", "4xl", "3xl", "2xl", "xl", "lg", "base", "sm", "xs"].map((s) => `<p style="font-size:var(--text-${s});line-height:var(--leading-thai${/xl$/.test(s) && s !== "xl" ? "-heading" : ""})">ผู้ใหญ่บ้านกินน้ำปลา <code lang="en">${s}</code></p>`).join("")}</div></section>
<section><h2>ระยะ</h2><ul class="cat-space">${[1, 2, 3, 4, 6, 8, 12, 16].map((n) => `<li><span style="width:var(--space-${n})"></span><code lang="en">--space-${n}</code></li>`).join("")}</ul></section>
<section><h2>มุมและเงา</h2><ul class="cat-shapes"><li style="border-radius:var(--radius-sm)">เล็ก</li><li style="border-radius:var(--radius-md)">กลาง</li><li style="border-radius:var(--radius-lg)">ใหญ่</li><li style="box-shadow:var(--shadow-sm)">เงาบาง</li><li style="box-shadow:var(--shadow-md)">เงากลาง</li><li style="box-shadow:var(--shadow-lg)">เงาลอย</li></ul></section>
</div>`));

await writeFile(path.join(DIST, "domains.html"), page("domains.html", "โลกของแต่ละธุรกิจ", `${top("โลกของแต่ละธุรกิจ", "อะไรที่ต่างกันได้ และอะไรที่ธุรกิจนั้นต้องรักษาไว้")}
<div class="stack">${domains.map((/** @type {any} */ d) => `<section class="card" aria-labelledby="d-${d.id}"><div class="card-head"><h2 id="d-${d.id}">${d.name}</h2><a class="btn btn-secondary btn-sm" href="card.html?domain=${d.id}">ดูตัวอย่าง<span class="visually-hidden"> ${d.name}</span></a></div><p>${d.world}</p><dl class="cat-rules"><div><dt>โครง</dt><dd>${d.shell}</dd></div><div><dt>รักษาไว้</dt><dd>${list(d.keeps)}</dd></div><div><dt>ไฟล์กลาง</dt><dd><code lang="en">${d.patterns.join(", ")}</code></dd></div></dl></section>`).join("")}</div>`));

const SHELLS = [
  ["Workspace", "shells/workspace.css", "แอปที่เข้าสู่ระบบแล้วทำงาน", "เมนูข้างบนจอใหญ่ แถบล่างหรือปุ่มเมนูบนมือถือ"],
  ["App", "shells/app.css", "แอปรายการ: งาน โน้ต นิสัย เป้าหมาย", "รายการของรายการอยู่ซ้าย หนึ่งรายการอยู่กลาง เพิ่มจากบนสุด"],
  ["Reader", "shells/reader.css", "บทความ บันทึก คลังความรู้ หน้ารายการสินค้า", "แถบบนมีลิงก์ไม่กี่อัน หน้าอ่านกว้างไม่เกิน 68 ตัวอักษร"],
  ["Dashboard", "shells/dashboard.css", "หน้าตัวเลขและเครื่องคิดเลข", "ช่วงเวลาหนึ่งชุด ตัวเลขไม่เกินสี่ กราฟหลักหนึ่งรูปที่เปลี่ยนเป็นตารางได้"],
];
await writeFile(path.join(DIST, "shells.html"), page("shells.html", "โครงแอป", `${top("โครงแอป", "เลือกจากสิ่งที่คนมาทำ ไม่ใช่จากหน้าตา")}
<div class="stack">${roles(`<table class="data" data-stack><thead><tr><th scope="col">โครง</th><th scope="col">ใช้กับ</th><th scope="col">หน้าตา</th><th scope="col">ไฟล์</th></tr></thead><tbody>${SHELLS.map(([n, f, u, l]) => `<tr><th scope="row" lang="en">${n}</th><td data-label="ใช้กับ">${u}</td><td data-label="หน้าตา">${l}</td><td data-label="ไฟล์"><code lang="en">${f}</code></td></tr>`).join("")}</tbody></table>`)}
<section><h2>ลำดับเมนู</h2>${list(["ภาพรวมก่อน", "งานประจำวัน ตามลำดับที่เกิดจริง", "คนและข้อมูลหลัก", "ตั้งค่าและออกจากระบบท้ายสุด"])}</section></div>`));

console.log(`catalog: ${PIECES.length} pieces, ${PAGES.length + 4} pages, ${domains.length} domains → ${path.relative(process.cwd(), DIST)}`);
