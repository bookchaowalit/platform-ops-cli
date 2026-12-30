"""The management pack: one Markdown page with the statements, the registers, the tax estimate and the control sums."""

from __future__ import annotations

from typing import Any, Mapping

from . import duedates, planning, registers, tax
from .company import Company
from .ledger import balance_sheet, cash_flow, income_statement
from .money import dec, show


def percent(value: Any) -> str:
    return "-" if value is None else f"{dec(value) * 100:.1f}%"


def table(heads: list[str], rows: list[list[Any]], left: int = 1) -> list[str]:
    """The first ``left`` columns are text, the others are numbers."""
    return ["| " + " | ".join(heads) + " |", "|" + "---|" * left + "---:|" * (len(heads) - left),
            *("| " + " | ".join(str(c).replace("|", "\\|") for c in row) + " |" for row in rows)]


def actuals(company: Company, start: Any, end: Any) -> dict[str, Any]:
    return {a.code: v for a, v in income_statement(company.journal, start, end)["lines"]}


def pack(company: Company, result: Mapping[str, Any], scenario: Mapping[str, Any]) -> str:
    start, end, cur = result["start"], result["end"], company.currency
    j, facts = company.journal, company.facts

    def m(value: Any) -> str:
        return show(value, cur)

    pl, bs, cf = income_statement(j, start, end), balance_sheet(j, end), cash_flow(j, start, end)
    out = [f"# รายงานผู้บริหาร: {facts['name']}", "",
           f"> ข้อมูลจำลองทั้งหมด กิจการ: {company.type['th']} ประเทศ: {company.country['th']} สกุลเงิน: {cur} รอบ: {start} ถึง {end}. ไม่ใช่คำแนะนำทางภาษี และยังไม่ได้ให้ผู้ทำบัญชีตรวจ", "",
           "## สรุป", ""]
    receivable = registers.aging([{"doc": b.doc, "party": b.party, "due": b.due, "open": b.open} for b in company.sales.values()], end)
    payable = registers.aging([{"doc": b.doc, "party": b.party, "due": b.due, "open": b.open} for b in company.purchases.values()], end)
    bad = [c for c in result["checks"] if c["difference"]]
    out += table(["ตัวเลข", "จำนวน"], [
        ["รายได้", m(pl["revenue"])], ["กำไรขั้นต้น", f"{m(pl['gross'])} ({percent(planning.ratio(pl['gross'], pl['revenue']))})"],
        ["กำไรก่อนภาษี", m(pl["before_tax"])], ["กำไรสุทธิ", m(pl["net"])], ["เงินสดปลายรอบ", m(cf["closing"])],
        ["ลูกหนี้ค้าง", m(receivable["total"])], ["เจ้าหนี้ค้าง", m(payable["total"])],
        ["ตรวจยอด", f"ผ่าน {len(result['checks']) - len(bad)} จาก {len(result['checks'])}"]])
    out += ["", "## งบกำไรขาดทุน", ""]
    out += table(["บัญชี", "จำนวน"], [[f"{a.code} {a.name_th}", m(v)] for a, v in pl["lines"]] + [["**กำไรสุทธิ**", f"**{m(pl['net'])}**"]])
    out += ["", "## งบแสดงฐานะการเงิน", ""]
    out += table(["บัญชี", "จำนวน"], [[f"{a.code} {a.name_th}", m(v)] for a, v in bs["lines"]] + [
        ["กำไรที่ยังไม่ปิดเข้ากำไรสะสม", m(bs["unclosed_profit"])], ["**สินทรัพย์รวม**", f"**{m(bs['assets'])}**"],
        ["**หนี้สินและทุนรวม**", f"**{m(bs['liabilities'] + bs['equity'] + bs['unclosed_profit'])}**"]])
    out += ["", "## กระแสเงินสด", ""]
    out += table(["รายการ", "จำนวน"], [["ยอดยกมา", m(cf["opening"])], ["ดำเนินงาน", m(cf["operating"])], ["ลงทุน", m(cf["investing"])],
                                       ["จัดหาเงิน", m(cf["financing"])], ["ยอดปลายรอบ", m(cf["closing"])]])
    units = j.units()
    if [u for u in units if u]:
        profit = planning.profitability({u: income_statement(j, start, end, unit=u) for u in units})
        out += ["", "## กำไรแยกธุรกิจ", ""]
        out += table(["ธุรกิจ", "รายได้", "กำไรขั้นต้น", "กำไรก่อนค่าใช้จ่ายกลาง", "อัตรา"], [
            [r["unit"], m(r["revenue"]), m(r["gross"]), m(r["contribution"]), percent(r["margin"])] for r in profit["rows"]])
        out += ["", f"ค่าใช้จ่ายกลางที่ไม่ปันส่วน: {m(-profit['shared'])}. ธุรกิจที่ใหญ่ที่สุดคิดเป็น {percent(profit['largest_share'])} ของรายได้"]
    for title, aged in (("ลูกหนี้ตามอายุหนี้", receivable), ("เจ้าหนี้ตามอายุหนี้", payable)):
        out += ["", f"## {title}", ""]
        out += table(["คู่ค้า", *aged["totals"]], [[p, *(m(v) for v in row.values())] for p, row in aged["parties"].items()]
                     + [["**รวม**", *(m(v) for v in aged["totals"].values())]])
    if company.fixed_assets:
        out += ["", "## ทะเบียนสินทรัพย์", ""]
        out += table(["สินทรัพย์", "เริ่มใช้", "ราคาทุน", "ค่าเสื่อมสะสม", "คงเหลือ"], [
            [a["id"] + (" (ขายแล้ว)" if a.get("gone") else ""), a["start"], m(a["cost"]), m(a["posted"]), m(0 if a.get("gone") else a["cost"] - a["posted"])]
            for a in company.fixed_assets.values()], left=2)
    if company.stock.layers:
        out += ["", f"## สินค้าคงเหลือ ({company.stock.method})", ""]
        out += table(["สินค้า", "จำนวน", "มูลค่า"], [[i, f"{company.stock.quantity(i):,}", m(company.stock.value(i))] for i in company.stock.layers])
    if company.vat_returns:
        out += ["", f"## {company.country['vat']['name']}", ""]
        out += table(["งวดถึง", "ขาย", "ภาษีขาย", "ภาษีซื้อ", "สุทธิ"], [
            [r["period_end"], m(r["sales"]), m(r["output"]), m(r["input"]), m(r["net"])] for r in company.vat_returns if r["output"] or r["input"]])
    if company.withheld:
        out += ["", "## ทะเบียนภาษีหัก ณ ที่จ่าย", ""]
        out += table(["วันที่", "เอกสาร", "ใครหัก", "ฐาน", "ภาษี"], [
            [w["date"], w["doc"], {"by us": "เราหัก", "by customer": "ลูกค้าหัก"}[w["side"]], m(w["base"]), m(w["tax"])] for w in company.withheld], left=3)
    estimate = result["estimate"]
    out += ["", "## ประมาณการภาษีเงินได้", ""]
    if estimate["tax"] is None:
        out.append(f"เจ้าของเป็นบุคคลธรรมดา กำไรที่นำไปคิดต่อคือ {m(estimate['taxable'])} ภาษีคิดในแบบส่วนตัว ไม่อยู่ในบัญชีกิจการ")
    else:
        out += table(["รายการ", "จำนวน"], [["กำไรทางบัญชีก่อนภาษี", m(estimate["profit"])],
                     *[[f"บวกกลับ {a.name_th}", m(v)] for a, v in estimate["added_back"]], ["ฐานภาษี", m(estimate["taxable"])],
                     ["ภาษีประมาณการ", m(estimate["tax"])], ["หักภาษีที่ถูกหักไว้แล้ว", m(estimate["withheld"])], ["จ่ายล่วงหน้าแล้ว", m(estimate["prepaid"])], ["คงเหลือต้องจ่าย (ติดลบคือขอคืน)", m(estimate["to_pay"])]])
    if estimate["to_check"]:
        out += ["", "ให้ผู้ทำบัญชีดูเพดานหรือเงื่อนไข: " + ", ".join(f"{a.name_th} {m(v)}" for a, v in estimate["to_check"])]
    watch = tax.registration_watch(company.country, pl["revenue"], end)
    if watch and not facts.get("vat_registered"):
        out += ["", f"เกณฑ์จด {company.country['vat']['name']}: ใช้ไป {percent(watch['share'])} ของ {m(watch['limit'])}"]
    if scenario.get("budget"):
        rows = planning.budget_check(scenario["budget"], actuals(company, start, end), j.chart, cur)
        out += ["", "## งบประมาณเทียบจริง", ""]
        out += table(["บัญชี", "งบ", "จริง", "ต่าง", "สถานะ"], [
            [f"{r['account']} {r['name']}", m(r["budget"]), m(r["actual"]), m(r["gap"]), "ต้องดู" if r["bad"] else "ปกติ"] for r in rows])
    if scenario.get("forecast"):
        plan = planning.forecast(cf["closing"], scenario["forecast"]["months"], cur, reserve=scenario["forecast"].get("reserve", 0))
        out += ["", "## ประมาณการเงินสด", ""]
        names = {"committed only": "เฉพาะที่ตกลงแล้ว", "expected": "คาดไว้ 70%", "all of it": "ได้ทั้งหมด"}
        out += table(["เดือน", *(names.get(c, c) for c in plan)], [
            [row["month"], *(m(rows[i]["cash"]) + (" ⚠" if rows[i]["low"] else "") for rows in plan.values())] for i, row in enumerate(next(iter(plan.values())))])
        out += ["", "⚠ คือต่ำกว่าเงินสำรองที่ตั้งไว้"]
    until = duedates.add_months(end, 12)
    due = duedates.build(company.country, facts, end, until)
    out += ["", "## ปฏิทินภาษีและงานราชการ 12 เดือนข้างหน้า", ""]
    seen: dict[str, int] = {}
    rows = []
    for row in due:
        seen[row["id"]] = seen.get(row["id"], 0) + 1
        if seen[row["id"]] == 1:
            rows.append([row["due"] or row["event"], row["th"], "ใช่" if row["applies"] == "yes" else "ต้องยืนยัน", "เปิดอ่านแล้ว" if row["checked"] == "opened" else "เห็นในผลค้นหา"])
    out += table(["ครั้งต่อไป", "งาน", "ใช้กับกิจการนี้", "แหล่งข้อมูล"], rows, left=4)
    out += ["", "## ตรวจยอด", ""]
    out += table(["รายการตรวจ", "บัญชี", "อีกแหล่ง", "ผล"], [
        [c["name"], m(c["books"]), m(c["other"]), "ผ่าน" if not c["difference"] else f"ต่าง {m(c['difference'])}"] for c in result["checks"]])
    out += ["", f"Audit trail: {len(j.entries)} รายการ รหัสตรวจสอบรายการสุดท้าย `{j.entries[-1].hash[:16]}`"]
    return "\n".join(out) + "\n"
