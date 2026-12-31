// Every piece of components/ui.css, shells/workspace.css and patterns/document.css, as the catalog shows it.
// One entry = one page. `states` are the examples (name, HTML); `use` and `not` say when; `a11y` what to keep.
// Figures and names are made up.

const icon = (/** @type {string} */ d) => `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${d}"/></svg>`;
/** @type {Record<string, string>} */
export const ICONS = {
  home: icon("M3 11l9-8 9 8M5 9.5V21h14V9.5"), list: icon("M8 6h13M8 12h13M8 18h13M3 6h.01M3 12h.01M3 18h.01"),
  box: icon("M21 8l-9-5-9 5v8l9 5 9-5zM3 8l9 5 9-5M12 13v8"), people: icon("M16 20a4 4 0 0 0-8 0M12 12a4 4 0 1 0 0-8 4 4 0 0 0 0 8"),
  gear: icon("M4 7h10M18 7h2M4 17h2M10 17h10M16 5v4M8 15v4"), plus: icon("M12 5v14M5 12h14"),
};

const NAV = [["ภาพรวม", "home"], ["รายการขาย", "list"], ["สินค้า", "box"], ["ลูกค้า", "people"], ["ตั้งค่า", "gear"]];
const links = (here = 0) => NAV.map(([label, i], n) => `<li><a href="#${i}"${n === here ? ' aria-current="page"' : ""}>${ICONS[i]}${label}</a></li>`).join("");

/** @type {{ id: string, name: string, group: string, use: string, not?: string, a11y: string, states: [string, string][] }[]} */
export const PIECES = [
  {
    id: "button", name: "ปุ่ม", group: "การกระทำ",
    use: "ให้คนลงมือทำ หนึ่งหน้ามีปุ่มหลัก (btn-primary) ปุ่มเดียว คำบนปุ่มเป็นคำกริยาที่บอกผล เช่น “บันทึกใบเสร็จ”",
    not: "อย่าใช้ปุ่มพาไปหน้าอื่นในเนื้อความ ใช้ลิงก์ (link) และอย่าใช้คำว่า “ตกลง” ลอยๆ",
    a11y: "สูงอย่างน้อย 44 px ทุกขนาด ปุ่มที่มีแต่รูปต้องมี aria-label ระหว่างบันทึกใส่ aria-busy=\"true\" เปลี่ยนคำบนปุ่ม และให้โค้ดไม่รับการกดซ้ำ เพราะปุ่ม Enter ยังกดได้",
    states: [
      ["ความสำคัญ", `<div class="actions"><button class="btn btn-primary">บันทึกใบเสร็จ</button><button class="btn btn-secondary">ดูตัวอย่าง</button><button class="btn btn-quiet">ยกเลิก</button><button class="btn btn-danger">ลบใบเสร็จ</button></div>`],
      ["ใช้ไม่ได้ กำลังทำงาน", `<div class="actions"><button class="btn btn-primary" disabled>บันทึกใบเสร็จ</button><button class="btn btn-primary" aria-busy="true">กำลังบันทึก</button><button class="btn btn-secondary" disabled>ดูตัวอย่าง</button></div>`],
      ["เล็ก มีรูป มีแต่รูป", `<div class="actions"><button class="btn btn-secondary btn-sm">แก้ไข</button><button class="btn btn-primary">${ICONS.plus}เพิ่มสินค้า</button><button class="btn btn-secondary btn-icon" aria-label="เพิ่มสินค้า">${ICONS.plus}</button></div>`],
      ["เต็มความกว้าง", `<button class="btn btn-primary btn-block">ชำระเงิน 1,250.00 บาท</button>`],
    ],
  },
  {
    id: "link", name: "ลิงก์และทางข้าม", group: "การกระทำ",
    use: "link พาไปหน้าอื่นจากเนื้อความ skip-link เป็นสิ่งแรกในทุกหน้า ให้คนใช้คีย์บอร์ดข้ามเมนูได้",
    a11y: "ลิงก์ในเนื้อความต้องมีเส้นใต้ ไม่ใช่ต่างแค่สี คำบนลิงก์บอกปลายทาง ไม่ใช้ “คลิกที่นี่”",
    states: [["ในเนื้อความ", `<p>ยังไม่เคยใช้มาก่อน อ่าน<a class="link" href="#guide">วิธีเริ่มขายใน 5 นาที</a> ได้เลย</p>`]],
  },
  {
    id: "field", name: "ช่องกรอก", group: "ฟอร์ม",
    use: "ข้อมูลหนึ่งอย่างต่อหนึ่งช่อง ป้ายอยู่เหนือช่องเสมอ คำแนะนำอยู่ใต้ช่องก่อนเกิดข้อผิดพลาด",
    not: "อย่าใช้ข้อความจางในช่อง (placeholder) แทนป้าย เพราะหายไปทันทีที่พิมพ์",
    a11y: "ผูกคำแนะนำและข้อผิดพลาดด้วย aria-describedby ช่องที่ผิดใส่ aria-invalid=\"true\" ข้อความบอกทั้งปัญหาและวิธีแก้",
    states: [
      ["ปกติ พร้อมคำแนะนำ", `<div class="form"><div class="field"><label for="f1">ชื่อร้าน</label><input class="input" id="f1" value="ร้านกาแฟหน้าบ้าน" aria-describedby="f1h"><span class="field-hint" id="f1h">ชื่อนี้จะอยู่บนใบเสร็จ</span></div></div>`],
      ["กรอกผิด", `<div class="form"><div class="field"><label for="f2">เลขประจำตัวผู้เสียภาษี</label><input class="input" id="f2" value="12345" inputmode="numeric" aria-invalid="true" aria-describedby="f2e"><span class="field-error" id="f2e">ต้องมี 13 หลัก ตอนนี้มี 5 หลัก</span></div></div>`],
      ["ใช้ไม่ได้ อ่านอย่างเดียว", `<div class="form"><div class="field"><label for="f3">อีเมล</label><input class="input" id="f3" value="shop@example.com" disabled></div><div class="field"><label for="f4">เลขที่เอกสาร</label><input class="input" id="f4" value="RC-0042" readonly></div></div>`],
      ["เลือก และข้อความยาว", `<div class="form"><div class="field"><label for="f5">หมวดรายจ่าย</label><select class="input" id="f5"><option>วัตถุดิบ</option><option>ค่าเช่า</option></select></div><div class="field"><label for="f6">หมายเหตุ</label><textarea class="input" id="f6" placeholder="เช่น ส่งของก่อนเที่ยง"></textarea></div></div>`],
    ],
  },
  {
    id: "choice", name: "ตัวเลือก", group: "ฟอร์ม",
    use: "pick คือช่องติ๊กหรือวงกลมพร้อมป้าย switch เปิดปิดแล้วมีผลทันที segmented เปลี่ยนมุมมอง 2–4 แบบ",
    not: "ถ้าต้องกดบันทึกก่อนถึงมีผล ใช้ช่องติ๊ก ไม่ใช้ switch ถ้ามีเกิน 4 ตัวเลือก ใช้ช่องเลือก (select)",
    a11y: "ทั้งแถวกดได้ ตัวเลือกที่เป็นชุดเดียวกันอยู่ใน fieldset ที่มี legend ปุ่มใน segmented ใช้ aria-pressed",
    states: [
      ["ช่องติ๊ก", `<label class="pick"><input type="checkbox" checked>ออกใบกำกับภาษี</label><label class="pick"><input type="checkbox">ส่งอีเมลให้ลูกค้า</label>`],
      ["เลือกหนึ่งอย่าง", `<fieldset class="field"><legend>รับเงินทาง</legend><label class="pick"><input type="radio" name="pay" checked>พร้อมเพย์</label><label class="pick"><input type="radio" name="pay">เงินสด</label></fieldset>`],
      ["เปิดปิด", `<label class="pick"><input type="checkbox" role="switch" class="switch" checked>เตือนเมื่อของใกล้หมด</label><label class="pick"><input type="checkbox" role="switch" class="switch">สรุปยอดทุกเย็น</label>`],
      ["เปลี่ยนมุมมอง", `<div class="segmented" role="group" aria-label="ช่วงเวลา"><button aria-pressed="false">วันนี้</button><button aria-pressed="true">7 วัน</button><button aria-pressed="false">30 วัน</button></div>`],
    ],
  },
  {
    id: "page-head", name: "หัวหน้าและทางเดิน", group: "โครงหน้า",
    use: "ทุกหน้าขึ้นต้นเหมือนกัน: ชื่อหน้า บรรทัดเดียวว่าหน้านี้ทำอะไร และปุ่มหลัก หน้าที่ลึกกว่าสองชั้นมี crumbs แท็บใช้แบ่งเรื่องเดียวกัน",
    a11y: "หนึ่งหน้ามี h1 เดียว ชื่อตรงกับเมนูและชื่อแท็บเบราว์เซอร์ หน้าที่อยู่ใส่ aria-current=\"page\"",
    states: [
      ["หัวหน้า", `<div class="page-head"><div><h1>ใบเสร็จ</h1><p>ออก ส่ง และค้นใบเสร็จย้อนหลัง</p></div><button class="btn btn-primary">${ICONS.plus}ออกใบเสร็จ</button></div>`],
      ["ทางเดิน", `<nav class="crumbs" aria-label="ตำแหน่ง"><ol><li><a href="#a">ใบเสร็จ</a></li><li><a href="#b">ธันวาคม 2569</a></li><li aria-current="page">RC-0042</li></ol></nav>`],
      ["แท็บ", `<nav class="tabs" aria-label="รายละเอียดลูกค้า"><a class="tab" href="#1" aria-current="page">ประวัติซื้อ</a><a class="tab" href="#2">ข้อมูลติดต่อ</a><a class="tab" href="#3">โน้ต</a></nav>`],
      ["เปลี่ยนหน้า", `<nav class="pager" aria-label="หน้าของรายการ"><a class="btn btn-secondary" href="#p">ก่อนหน้า</a><span>หน้า 2 จาก 8</span><a class="btn btn-secondary" href="#n">ถัดไป</a></nav>`],
    ],
  },
  {
    id: "card", name: "กล่องและตัวเลขสรุป", group: "ข้อมูล",
    use: "card รวมของที่เป็นเรื่องเดียวกัน stats คือตัวเลข 2–4 ตัวที่คนเปิดหน้านี้มาดู",
    not: "อย่าซ้อนกล่องในกล่อง และอย่าใส่ตัวเลขที่ไม่มีใครตัดสินใจจากมัน",
    a11y: "ตัวเลขสรุปเป็น <dl> ชื่อมาก่อนตัวเลข คำอธิบายบอกว่าเทียบกับอะไร",
    states: [
      ["กล่อง", `<section class="card"><div class="card-head"><h3>ที่อยู่จัดส่ง</h3><button class="btn btn-quiet btn-sm">แก้ไข</button></div><p>99/1 ถนนตัวอย่าง แขวงตัวอย่าง กรุงเทพฯ 10000</p></section>`],
      ["ตัวเลขสรุป", `<dl class="stats"><div class="stat"><dt>ยอดขายวันนี้</dt><dd>12,480.00</dd><dd>มากกว่าเมื่อวาน 1,200 บาท</dd></div><div class="stat"><dt>จำนวนบิล</dt><dd>38</dd><dd>เฉลี่ยบิลละ 328 บาท</dd></div><div class="stat"><dt>ค้างรับ</dt><dd>4,500.00</dd><dd>3 ใบ เกินกำหนด 1 ใบ</dd></div></dl>`],
    ],
  },
  {
    id: "table", name: "ตาราง", group: "ข้อมูล",
    use: "เทียบหลายรายการที่มีช่องเหมือนกัน ตัวเลขชิดขวาด้วย num ถ้าไม่เกิน 5 ช่องใช้ data-stack ให้กลายเป็นบล็อกบนมือถือ",
    not: "ถ้าแต่ละแถวมีแค่ชื่อกับคำอธิบาย ใช้รายการ (rows)",
    a11y: "ช่องแรกของแถวเป็น <th scope=\"row\"> ตารางที่ใช้ data-stack ต้องใส่ role ของตารางเองครบทุกช่อง เพราะ Safari ลืมว่าเป็นตารางเมื่อจัดหน้าใหม่ ตารางกว้างอยู่ใน data-scroll ที่มีชื่อและเลื่อนด้วยคีย์บอร์ดได้ (tabindex=\"0\")",
    states: [
      ["เป็นบล็อกบนมือถือ", `<table class="data" data-stack role="table"><caption>บิลล่าสุด</caption><thead role="rowgroup"><tr role="row"><th scope="col" role="columnheader">เลขที่</th><th scope="col" role="columnheader">ลูกค้า</th><th scope="col" role="columnheader">สถานะ</th><th scope="col" role="columnheader" class="num">ยอด (บาท)</th></tr></thead><tbody role="rowgroup"><tr role="row"><th scope="row" role="rowheader">RC-0042</th><td role="cell" data-label="ลูกค้า">คุณสมมติ ใจดี</td><td role="cell" data-label="สถานะ"><span class="badge" data-tone="ok">จ่ายแล้ว</span></td><td role="cell" class="num" data-label="ยอด (บาท)">1,250.00</td></tr><tr role="row"><th scope="row" role="rowheader">RC-0041</th><td role="cell" data-label="ลูกค้า">ร้านตัวอย่างพาณิชย์</td><td role="cell" data-label="สถานะ"><span class="badge" data-tone="warn">รอจ่าย</span></td><td role="cell" class="num" data-label="ยอด (บาท)">860.00</td></tr></tbody><tfoot role="rowgroup"><tr role="row"><th scope="row" role="rowheader" colspan="3">รวม</th><td role="cell" class="num">2,110.00</td></tr></tfoot></table>`],
      ["กว้าง เลื่อนในกล่อง", `<div class="data-scroll" role="region" aria-label="ยอดรายเดือน" tabindex="0"><table class="data"><thead><tr><th scope="col">เดือน</th>${["ม.ค.", "ก.พ.", "มี.ค.", "เม.ย.", "พ.ค.", "มิ.ย.", "ก.ค.", "ส.ค."].map((m) => `<th scope="col" class="num">${m}</th>`).join("")}</tr></thead><tbody><tr><th scope="row">รายรับ</th>${[41, 38, 52, 47, 60, 58, 63, 66].map((n) => `<td class="num">${n},000.00</td>`).join("")}</tr></tbody></table></div>`],
    ],
  },
  {
    id: "rows", name: "รายการ", group: "ข้อมูล",
    use: "รายการที่กดเข้าไปดูต่อ กดได้ทั้งแถว",
    a11y: "ชื่อรายการเป็นลิงก์จริง (row-link) ปุ่มอื่นในแถวต้องมี position: relative และ z-index เพื่อให้กดได้",
    states: [["รายการ", `<ul class="rows"><li><div><a class="row-link" href="#1">ค่าน้ำแข็งและนม</a><p class="row-note">27 ธ.ค. 2569 · วัตถุดิบ</p></div><span class="num">430.00</span></li><li><div><a class="row-link" href="#2">ค่าไฟเดือนธันวาคม</a><p class="row-note">25 ธ.ค. 2569 · สาธารณูปโภค</p></div><span class="num">2,190.50</span></li></ul>`]],
  },
  {
    id: "status", name: "ป้ายสถานะและประกาศ", group: "สถานะ",
    use: "badge บอกสถานะของหนึ่งรายการ notice บอกเรื่องของทั้งหน้า พร้อมสิ่งที่ทำต่อได้ meter บอกว่าไปถึงไหนแล้ว",
    not: "อย่าใช้สีแดงกับเรื่องที่ไม่เสียหาย และอย่าใช้สีอย่างเดียวบอกความหมาย",
    a11y: "ข่าวทั่วไป role=\"status\" เรื่องที่ทำต่อไม่ได้ role=\"alert\" แถบความคืบหน้ามี aria-valuenow และชื่อ",
    states: [
      ["ป้าย", `<div class="actions"><span class="badge">ร่าง</span><span class="badge" data-tone="info">กำลังส่ง</span><span class="badge" data-tone="ok">จ่ายแล้ว</span><span class="badge" data-tone="warn">ใกล้ครบกำหนด</span><span class="badge" data-tone="bad">เกินกำหนด</span></div>`],
      ["ประกาศ", `<div class="stack"><div class="notice" data-tone="info" role="status"><p>ร้านตัวอย่าง ตัวเลขทั้งหมดสมมติ</p><a class="btn btn-secondary btn-sm" href="#open">เปิดร้านของฉัน</a></div><div class="notice" data-tone="ok" role="status"><p>บันทึกใบเสร็จ RC-0042 แล้ว</p></div><div class="notice" data-tone="warn" role="status"><p>ยังไม่ได้สำรองข้อมูล 9 วัน</p><button class="btn btn-secondary btn-sm">สำรองตอนนี้</button></div><div class="notice" data-tone="bad" role="alert"><p>บันทึกไม่ได้ เพราะอินเทอร์เน็ตหลุด ข้อมูลที่กรอกยังอยู่</p><button class="btn btn-secondary btn-sm">ลองอีกครั้ง</button></div></div>`],
      ["ความคืบหน้า", `<div class="stack"><div class="meter" role="progressbar" aria-valuenow="64" aria-label="งบวัตถุดิบที่ใช้ไป"><span style="width:64%"></span></div><div class="meter" data-tone="bad" role="progressbar" aria-valuenow="100" aria-label="งบโฆษณาที่ใช้ไป"><span style="width:100%"></span></div></div>`],
    ],
  },
  {
    id: "empty", name: "ว่างและกำลังโหลด", group: "สถานะ",
    use: "หน้าที่ยังไม่มีข้อมูลบอกว่าจะมีอะไร และให้ก้าวแรก ระหว่างโหลดแสดงโครงของสิ่งที่กำลังมา",
    not: "อย่าขึ้นแค่ “ไม่มีข้อมูล” ถ้าค้นแล้วไม่เจอ บอกคำที่ค้น และให้ปุ่มล้างคำค้น",
    a11y: "กล่องที่กำลังโหลดมี aria-busy=\"true\" และข้อความสำหรับโปรแกรมอ่านจอ",
    states: [
      ["ยังไม่มีข้อมูล", `<div class="empty"><h3>ยังไม่มีสินค้า</h3><p>เพิ่มสินค้าชิ้นแรก แล้วหน้านี้จะบอกจำนวนคงเหลือและเตือนเมื่อใกล้หมด</p><button class="btn btn-primary">เพิ่มสินค้า</button></div>`],
      ["ค้นไม่เจอ", `<div class="empty"><h3>ไม่เจอ “ชาเขียวมัทฉะ”</h3><p>ลองคำที่สั้นลง หรือดูสินค้าทั้งหมด</p><button class="btn btn-secondary">ล้างคำค้น</button></div>`],
      ["กำลังโหลด", `<div class="card stack" aria-busy="true"><span class="visually-hidden" role="status">กำลังโหลดรายการ</span><span class="skeleton" style="width:40%"></span><span class="skeleton"></span><span class="skeleton" style="width:75%"></span></div>`],
    ],
  },
  {
    id: "overlay", name: "กล่องถาม เมนู และข้อความสั้น", group: "ลอยเหนือหน้า",
    use: "dialog ใช้ก่อนทำสิ่งที่ย้อนไม่ได้ menu เก็บคำสั่งรองของหนึ่งรายการ toast บอกผลและให้ย้อนกลับ",
    not: "ถ้าย้อนกลับได้ ให้ทำเลยแล้วแสดงปุ่มย้อน ไม่ต้องถามก่อน อย่าใส่ฟอร์มยาวในกล่องถาม",
    a11y: "ใช้ <dialog> ของเบราว์เซอร์ เปิดด้วย showModal() ปุ่มแรกเป็นปุ่มที่ปลอดภัย ข้อความสั้นอยู่ใน role=\"status\"",
    states: [
      ["กล่องถาม (กดเพื่อเปิด)", `<button class="btn btn-danger" data-open="dlg">ลบลูกค้า</button><dialog class="dialog" id="dlg" aria-labelledby="dlgt"><h2 id="dlgt">ลบ “คุณสมมติ ใจดี”?</h2><p>ประวัติซื้อ 12 รายการจะหายไปด้วย และเอากลับมาไม่ได้</p><form method="dialog" class="actions"><button class="btn btn-secondary">เก็บไว้</button><button class="btn btn-danger">ลบลูกค้า</button></form></dialog>`],
      ["หน้าตากล่องถาม", `<div class="dialog" style="margin:0"><h2>ลบ “คุณสมมติ ใจดี”?</h2><p>ประวัติซื้อ 12 รายการจะหายไปด้วย และเอากลับมาไม่ได้</p><div class="actions"><button class="btn btn-secondary">เก็บไว้</button><button class="btn btn-danger">ลบลูกค้า</button></div></div>`],
      ["เมนู", `<div style="min-height:13rem"><details class="menu" data-align="start" open><summary class="btn btn-secondary">จัดการบิล</summary><ul><li><button>พิมพ์</button></li><li><button>ทำสำเนา</button></li><li><button>ยกเลิกบิล</button></li></ul></details></div>`],
      ["ข้อความสั้น", `<div class="toast" role="status" style="position:static;margin:0"><span>ลบ “ค่าน้ำแข็ง” แล้ว</span><button class="btn btn-sm">เอากลับมา</button></div>`],
    ],
  },
  {
    id: "document", name: "เอกสารและใบเสร็จ", group: "เฉพาะงาน",
    use: "ทุกอย่างที่พิมพ์หรือส่งเป็นไฟล์: ใบแจ้งหนี้ ใบเสร็จ หนังสือรับรอง ใช้ร่วมกันในแอปเงิน ขายหน้าร้าน และนิติบุคคล",
    not: "อย่าใช้สีของแอปในเอกสาร กระดาษเป็นขาวดำเสมอแม้แอปอยู่ในโหมดมืด",
    a11y: "ตารางมีหัวตารางจริง ยอดรวมอยู่ใน <dl> สิ่งที่ไม่ควรพิมพ์ใส่ no-print สิ่งที่อยู่บนกระดาษเท่านั้นใส่ print-only",
    states: [
      ["A4", `<article class="paper"><div class="paper-head"><div><h2>ร้านกาแฟหน้าบ้าน</h2><p>99/1 ถนนตัวอย่าง กรุงเทพฯ 10000</p></div><div><h2>ใบเสร็จรับเงิน</h2><p>เลขที่ RC-0042<br>27 ธันวาคม 2569</p></div></div><table><thead><tr><th scope="col">รายการ</th><th scope="col" class="num">จำนวน</th><th scope="col" class="num">รวม (บาท)</th></tr></thead><tbody><tr><td>กาแฟดริป</td><td class="num">2</td><td class="num">180.00</td></tr><tr><td>เค้กส้ม</td><td class="num">1</td><td class="num">95.00</td></tr></tbody></table><dl class="paper-total"><dt>รวม</dt><dd>275.00</dd><dt data-sum>ยอดสุทธิ (บาท)</dt><dd data-sum>275.00</dd></dl><div class="paper-sign"><span>ผู้รับเงิน</span></div></article>`],
      ["ใบเสร็จม้วน", `<article class="receipt"><strong>ร้านกาแฟหน้าบ้าน</strong><hr><div class="line"><span>กาแฟดริป × 2</span><span>180.00</span></div><div class="line"><span>เค้กส้ม × 1</span><span>95.00</span></div><hr><div class="line"><strong>รวม</strong><strong>275.00</strong></div></article>`],
    ],
  },
  {
    id: "workspace", name: "โครงแอปหลังบ้าน", group: "โครงหน้า",
    use: "แอปที่ต้องเข้าสู่ระบบ เมนูข้างบนจอใหญ่ แถบล่างบนมือถือเมื่อมีไม่เกิน 6 ที่ (data-menu=\"bar\") เรียงภาพรวมก่อน งานประจำวันตามลำดับที่เกิด คน แล้วตั้งค่าท้ายสุด",
    not: "อย่ามีเมนูสองชุดที่เรียงไม่เหมือนกัน เกิน 7 ที่ให้จัดกลุ่ม",
    a11y: "หน้าที่อยู่มีทั้งสี ตัวหนา และแถบ เนื้อหาไม่ถูกแถบล่างบัง (scroll-padding-bottom)",
    states: [["ดูแบบเต็มจอ", `<p><a class="btn btn-secondary" href="workspace-bar.html">แถบล่างบนมือถือ</a> <a class="btn btn-secondary" href="workspace-menu.html">เมนูจัดกลุ่ม</a></p>`]],
  },
];

/** One example of a piece, by its place. @param {string} id @param {number} n */
const example = (id, n) => PIECES.find((p) => p.id === id)?.states[n][1] ?? "";
const body = `<div class="page-head"><div><h1>ภาพรวม</h1><p>วันนี้ถึงตอนนี้</p></div><button class="btn btn-primary">${ICONS.plus}ออกใบเสร็จ</button></div><div class="stack">${example("card", 1)}${example("table", 0)}</div>`;
const group = (/** @type {string} */ name, /** @type {string[]} */ items) => `<li><h2>${name}</h2><ul>${items.map((label, i) => `<li><a href="#${name}${i}">${label}</a></li>`).join("")}</ul></li>`;

/** Whole-page examples: [file, title, body HTML]. */
export const PAGES = [
  ["workspace-bar.html", "โครงแอป: แถบล่าง", `<div class="ws" data-menu="bar"><div class="ws-side"><header class="ws-top"><a class="ws-brand" href="#app">สมุดร้าน</a><span class="ws-place">ร้านกาแฟหน้าบ้าน</span></header><nav class="ws-nav" aria-label="เมนูแอป"><ul>${links()}</ul></nav><div class="ws-me"><span>คุณตัวอย่าง</span> <a class="link" href="index.html">กลับไปแคตตาล็อก</a></div></div><div class="ws-page"><p class="ws-banner">ร้านตัวอย่าง ตัวเลขทั้งหมดสมมติ</p><main id="main-content" tabindex="-1">${body}</main></div></div>`],
  ["workspace-menu.html", "โครงแอป: เมนูจัดกลุ่ม", `<div class="ws"><div class="ws-side"><header class="ws-top"><a class="ws-brand" href="#app">งานนิติบุคคล</a><span class="ws-place">อาคารตัวอย่าง</span></header><nav class="ws-nav" aria-label="เมนูแอป"><details><summary>เมนู</summary><ul><li><a href="#home" aria-current="page">ภาพรวม</a></li>${group("งานประจำวัน", ["แจ้งซ่อม", "พัสดุ", "ผู้มาติดต่อ"])}${group("การเงิน", ["ออกบิล", "รับชำระ", "ค้างชำระ"])}${group("ข้อมูลหลัก", ["ห้องและเจ้าของ", "ทีมงาน", "ตั้งค่า"])}</ul></details></nav><div class="ws-me"><span>คุณตัวอย่าง</span> <a class="link" href="index.html">กลับไปแคตตาล็อก</a></div></div><div class="ws-page"><main id="main-content" tabindex="-1">${body}</main></div></div>`],
];
