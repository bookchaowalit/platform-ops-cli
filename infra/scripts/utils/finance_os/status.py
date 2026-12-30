"""The owner's status page over the real books and registers. It states what was read, and says so when something was not."""

from __future__ import annotations

import csv
import datetime as dt
import io
from typing import Any, Mapping

from . import connect, duedates, registers, tax
from .ledger import day
from .money import show
from .report import percent, table

READ = {"opened": "เปิดอ่านแล้ว", "search": "เห็นในผลค้นหา"}


def rows_of(text: str) -> list[dict[str, Any]]:
    """CSV rows; true and false become booleans, an empty cell becomes None."""
    words, rows = {"": None, "true": True, "false": False}, []
    for number, row in enumerate(csv.DictReader(io.StringIO(text.lstrip("\ufeff"))), 2):
        if None in row:
            raise ValueError(f"line {number} has more cells than the heading: put a text with a comma in quotes")
        rows.append({k: words.get(v, v) for k, v in row.items()})
    return rows


LOOK_BACK = 120  # days: a duty that has passed with nothing on file must stay in sight


def due_rows(country: Mapping[str, Any], profile: Mapping[str, Any], today: Any, until: Any) -> list[dict[str, Any]]:
    """The due dates with what the owner has confirmed (``done`` in the profile: id, period_end, evidence)."""
    done = {(d["id"], str(d["period_end"])): d for d in profile.get("done") or []}
    rows = []
    for row in duedates.build(country, profile["facts"], day(today) - dt.timedelta(days=LOOK_BACK), until, today=today):
        proof = done.get((row["id"], str(row["period_end"])))
        rows.append({**row, "status": proof.get("status", "done") if proof else "open", "evidence": (proof or {}).get("evidence", "")})
    return rows


def due_csv(rows: list[Mapping[str, Any]]) -> str:
    out = io.StringIO()
    heads = ["due", "legal_due", "id", "title", "th", "period_end", "applies", "status", "evidence", "event", "checked", "source", "note"]
    writer = csv.DictWriter(out, heads, extrasaction="ignore", lineterminator="\n")
    writer.writeheader()
    writer.writerows({k: "" if v is None else v for k, v in row.items()} for row in rows)
    return out.getvalue()


def page(books: Mapping[str, Any], profile: Mapping[str, Any], country: Mapping[str, Any], today: Any, *,
         cells: Mapping[str, Mapping[str, Any]] | None = None, contracts: list[Mapping[str, Any]] | None = None,
         documents: list[Mapping[str, Any]] | None = None, due: list[Mapping[str, Any]] = ()) -> str:
    today, summary = day(today), connect.books_summary(books, country)
    cells, contracts, documents = cells or {}, contracts or [], documents or []
    age = (today - summary["as_of"]).days
    aged = registers.aging([r for r in summary["receivables"] if r["currency"] == "THB"], today)
    soon = duedates.alerts(due, today, 45)
    late = sum(r["days_left"] < 0 for r in soon)
    recurring = connect.recurring_costs(books)
    flagged = [*registers.check_contracts(contracts, today), *registers.check_documents(documents, today, country["retention_years"], country.get("retention_by_kind"))]

    def cell(name: str) -> str:
        got = cells.get(name)
        if got is None:
            return "ไม่ได้อ่านในรอบนี้"
        return f"อ่านไม่ได้ ({got['error']})" if got["rows"] is None else f"อ่านได้ {len(got['rows'])} รายการ"

    out = ["---", f"title: สถานะระบบบัญชีและงานบริหาร {today}", "visibility: private", "---", "", "# สถานะระบบบัญชีและงานบริหาร", "",
           f"วันที่ {today} สร้างโดย `finance-os-cli.py status` จากสมุดบัญชีถึงวันที่ {summary['as_of']} ({age} วันก่อน) อ่านอย่างเดียว "
           "ไม่แก้ยอด ไม่จ่ายเงิน ไม่ยื่นภาษี. ข้อมูลภาษีสรุปโดย AI ยังไม่ได้ให้ผู้ทำบัญชีตรวจ", ""]
    if age > 8:
        out += [f"⚠ สมุดบัญชีเก่ากว่า 8 วัน ({age} วัน) ดูงาน finance-books ก่อนใช้ตัวเลข", ""]
    failed = len(summary["failed"])
    out += ["## 11 หัวข้อ", ""]
    out += table(["หัวข้อ", "สถานะจริง", "เรื่องที่ต้องดู"], [
        ["ผังบัญชี", f"ใช้ผังมาตรฐาน ประเภทกิจการ {profile['business_type']}", "-"],
        ["แยกรายได้และค่าใช้จ่าย", "แยกตามกฎในสมุดบัญชี", f"ใบเสร็จรอระบุ {summary['to_review']} ใบ"],
        ["ลูกหนี้และเจ้าหนี้", f"เงินที่แพลตฟอร์มถืออยู่ {show(aged['total'])} บาท", f"เจ้าหนี้: {cell('liabilities')}"],
        ["กระแสเงินสด งบ และประมาณการ", "อยู่ในสมุดบัญชี", f"งบ: {profile.get('budget_status', 'ร่าง รอเจ้าของอนุมัติ')}"],
        ["เอกสารธุรกิจ", "มีแม่แบบ ไทย/อังกฤษ", "ใบเสร็จและเอกสารภาษีรอผู้ทำบัญชีตรวจแบบ"],
        ["ค่าสมาชิกและค่าดำเนินงาน", f"จ่ายซ้ำ {len(recurring)} รายการ", f"ทะเบียน: {cell('subscriptions')}"],
        ["สินทรัพย์ สต็อก ค่าเสื่อม", cell("business-assets"), profile.get("assets_note", "ยังไม่มีทะเบียนสินทรัพย์ที่ยืนยัน")],
        ["ภาษีและกำหนดยื่น", f"{len(due)} กำหนดในทะเบียน", f"{len(soon) - late} รายการภายใน 45 วัน. เลยกำหนดแต่ยังไม่มีหลักฐานว่าทำแล้ว {late} รายการ"],
        ["สัญญาและเอกสาร", f"สัญญาที่ยืนยัน {len(contracts)} ฉบับ เอกสาร {len(documents)} รายการ", f"{len(flagged)} เรื่อง"],
        ["กระทบยอดและ audit trail", f"ผ่าน {summary['checks'] - failed} จาก {summary['checks']}",
         f"ข้อยกเว้น {summary['exceptions']} รายการ. ยังไม่มีรายการเดินบัญชีธนาคาร"],
        ["รายงานและกำไรแยกธุรกิจ", f"{len(summary['by_unit'])} กลุ่มมีรายการ", "ดูหน้า BOOKS ของปีนั้น"]], left=3)
    watch = summary["vat_watch"]
    if watch:
        out += ["", f"เกณฑ์จดภาษีมูลค่าเพิ่ม: รายได้รวม {show(summary['income'])} บาท คิดเป็น {percent(watch['share'])} ของ {show(watch['limit'])} บาท"]
    out += ["", "## กำหนดที่ใกล้ถึง (45 วัน) และที่เลยแล้ว", "",
            f"เลขติดลบคือเลยกำหนดแล้วและยังไม่มีหลักฐานในทะเบียน (ย้อนดู {LOOK_BACK} วัน) อาจยื่นไปแล้วก็ได้ ให้เจ้าของยืนยัน", ""]
    out += table(["วันที่", "เหลือ (วัน)", "งาน", "ใช้กับเราไหม", "แหล่ง", "หมายเหตุ"], [
        [r["due"], r["days_left"], r["th"], "ใช่" if r["applies"] == "yes" else "ต้องยืนยัน", READ[r["checked"]], r["note"]]
        for r in soon], left=6) if soon else ["ไม่มี"]
    events = [r for r in due if r["event"]]
    if events:
        out += ["", "งานที่เกิดตามเหตุการณ์: " + "; ".join(f"{r['th']} {r['event']}" for r in events)]
    out += ["", "## กำไรแยกธุรกิจ", ""]
    out += table(["ธุรกิจ", "กำไร"], [[u, ", ".join(f"{show(v)} {c}" for c, v in row.items())] for u, row in summary["by_unit"].items()])
    out += ["", "## ค่าใช้จ่ายที่จ่ายซ้ำ", ""]
    out += table(["รายการ", "หมวด", "จ่ายล่าสุด", "เดือนที่จ่าย", "เฉลี่ยต่อเดือนที่จ่าย"], [
        [r["name"], r["category"], r["last"], r["months"], f"{show(r['average_month'], r['currency'])} {r['currency']}"] for r in recurring], left=3) if recurring else ["ไม่มี"]
    if aged["rows"]:
        out += ["", "## เงินที่ยังไม่เข้าธนาคาร (วันหลังลูกค้าจ่าย)", ""]
        out += table(["แพลตฟอร์ม", *aged["totals"]], [[p, *(show(v) for v in row.values())] for p, row in aged["parties"].items()])
    if flagged:
        out += ["", "## สัญญาและเอกสารที่ต้องดู", ""]
        out += table(["รหัส", "เรื่อง", "รายละเอียด", "วันที่"], [[f["id"], f["kind"], f["detail"], f["date"] or "-"] for f in flagged], left=4)
    out += ["", "## ทะเบียนการเงินที่ต่ออยู่", ""]
    out += table(["ทะเบียน", "ผล"], [[name, cell(name)] for name in connect.CELLS], left=2)
    waiting = profile.get("waiting_owner") or []
    if waiting:
        out += ["", "## รอเจ้าของ", "", *(f"- {w}" for w in waiting)]
    return "\n".join(out) + "\n"


def tax_profile(profile: Mapping[str, Any]) -> dict[str, Any]:
    return tax.profile(profile["country"])
