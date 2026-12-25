#!/usr/bin/env python3
"""The books as documents: a summary in Thai, a tax pack for the accountant, and CSV/JSON for checking.

Pure functions over ``finance_books.Books``; every figure is computed there. A figure in another
currency is shown on its own. The one combined view in THB uses the rate the config names, says so, and
is never stored in the journal.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import json
from collections import defaultdict
from decimal import Decimal
from typing import Any, Mapping

import finance_books as fb

ZERO = fb.ZERO
KIND_TH = {
    "unbooked_income": "เงินเข้าแล้ว แต่ไม่มีในบัญชีรายได้",
    "ledger_not_received": "แพลตฟอร์มจ่ายแล้ว แต่บัญชีรายได้ยังค้างรับ",
    "fee_unknown": "รับเงินแล้ว แต่ไม่พบยอดหลังหักค่าธรรมเนียม",
    "payout_difference": "ยอดโอนไม่ตรงกับงานที่รวมอยู่",
    "unmatched_payout": "มียอดโอนที่ไม่รู้ว่ามาจากงานไหน",
    "unassigned_business": "ยังไม่รู้ว่าเป็นรายได้ของธุรกิจไหน",
    "unbooked_order": "ลูกค้าจ่ายแล้ว แต่ไม่มีในบัญชีรายได้",
    "gross_difference": "ราคาในอีเมลไม่ตรงกับบัญชีรายได้",
    "contested_match": "งานนี้ตรงกับบัญชีรายได้ได้มากกว่าหนึ่งแถว",
    "old_correction": "แก้ยอดของปีก่อน แต่ไม่พบงานที่อ้างถึง",
    "unread_mail": "มีอีเมลจากแพลตฟอร์มที่อ่านไม่ออก",
    "wallet_mail": "มีเงินเคลื่อนไหวใน Payoneer ยังไม่ลงบัญชี ต้องดูเอง",
    "unknown_vendor": "มีใบเสร็จของผู้ขายที่ไม่อยู่ในการตั้งค่าแล้ว",
    "no_platform_mail": "มีในบัญชีรายได้ แต่ไม่พบอีเมลจากแพลตฟอร์ม",
    "receipt_without_amount": "มีใบเสร็จ แต่อ่านยอดที่จ่ายจากอีเมลไม่ได้",
}
CHECK_TH = {
    "crm_ledger": "บัญชีรายได้ = รายได้ + เงินที่งานยังไม่อนุมัติ",
    "bank_receipts": "ผลรวมยอดโอนตามอีเมล = เงินเข้าธนาคารในสมุดบัญชี",
    "platform_clearing": "เงินค้างที่แพลตฟอร์ม = งานที่ยังไม่ได้รับเงิน",
    "balance_sheet": "สินทรัพย์ = หนี้สิน + ส่วนของเจ้าของ",
}


def money(value: Any, currency: str = "THB") -> str:
    value = fb.dec(value)
    text = f"{abs(value):,.2f}"
    text = text[:-3] if text.endswith(".00") else text
    sign = "-" if value < 0 else ""
    return f"{sign}{text} บาท" if currency == "THB" else f"{sign}{text} {currency}"


def table(head: list[str], rows: list[list[Any]], right: int = 1) -> list[str]:
    """A Markdown table; columns from ``right`` on are right-aligned."""
    marks = ["---" if i < right else "---:" for i in range(len(head))]
    return ["| " + " | ".join(head) + " |", "|" + "|".join(marks) + "|",
            *("| " + " | ".join(str(c).replace("|", "/") for c in row) + " |" for row in rows), ""]


def names(config: Mapping[str, Any]) -> dict[str, str]:
    out = {str(b["id"]): str(b.get("name") or b["id"]) for b in config.get("businesses") or []}
    return {**out, fb.SHARED: "ส่วนกลาง (ใช้ร่วมกัน)", fb.UNASSIGNED: "ยังไม่ระบุธุรกิจ"}


def combined(books: fb.Books, config: Mapping[str, Any], business: str | None = None) -> dict[str, Decimal] | None:
    """Income statement totals in THB at the config's management rate; None when a rate is missing."""
    rates = {k: Decimal(str(v["rate"])) for k, v in (config.get("management_rates") or {}).items()}
    out: dict[str, Decimal] = defaultdict(lambda: ZERO)
    for currency in fb.currencies(books):
        if currency != "THB" and currency not in rates:
            return None
        rate = Decimal(1) if currency == "THB" else rates[currency]
        statement = fb.income_statement(books, currency, business=business)
        for key in ("income", "direct_costs", "gross_profit", "overhead", "profit"):
            out[key] += fb.dec(statement[key] * rate)
    return dict(out)


def monthly_costs(books: fb.Books, config: Mapping[str, Any]) -> Decimal | None:
    """Expected monthly overhead in THB: the budget line where one is set, else the three-month average."""
    rates = {"THB": Decimal(1), **{k: Decimal(str(v["rate"])) for k, v in (config.get("management_rates") or {}).items()}}
    expected = fb.cost_run_rate(books)
    for line in (config.get("budget") or {}).get("lines") or []:
        expected[(str(line["account"]), str(line["currency"]))] = fb.dec(line["monthly"])
    if any(currency not in rates for _, currency in expected):
        return None
    return sum((fb.dec(value * rates[currency]) for (_, currency), value in expected.items()), ZERO)


def _front(title: str, description: str, today: dt.date) -> list[str]:
    return ["---", f"title: {title}", f"description: {description}", f"updated: {today.isoformat()}", "status: current",
            "tags: [finance, books]", "---", "", f"# {title}", "",
            "> สร้างจากหลักฐานด้วย `finance_books_sync.py` อย่าแก้หน้านี้ด้วยมือ "
            "แก้ที่ `books.yaml` หรือที่ระบบต้นทางแล้วสร้างใหม่", ""]


def render_summary(books: fb.Books, config: Mapping[str, Any]) -> str:
    label = names(config)
    out = _front(f"บัญชีธุรกิจ {books.year}", "งบ ลูกหนี้ เจ้าหนี้ กระทบยอด และประมาณการ ย้อนรอยได้ถึงหลักฐาน", books.as_of)
    total = combined(books, config)
    rates = config.get("management_rates") or {}
    out += [f"ข้อมูลถึงวันที่ {books.as_of.isoformat()}", ""]
    if total:
        used = ", ".join(f"1 {k} = {v['rate']} บาท ({v['source']})" for k, v in rates.items())
        out += ["## ภาพรวม (รวมทุกสกุลเป็นบาท)", "",
                f"อัตราที่ใช้เพื่อดูภาพรวมเท่านั้น ไม่ได้ลงในสมุดบัญชี: {used}", ""]
        out += table(["รายการ", "บาท"], [["รายได้", money(total["income"])],
                                         ["หัก ค่าธรรมเนียมแพลตฟอร์มและค่าโอน", money(total["direct_costs"])],
                                         ["หัก ค่าใช้จ่ายดำเนินงาน", money(total["overhead"])],
                                         ["**กำไรก่อนภาษี**", f"**{money(total['profit'])}**"]])
        out += ["ยังไม่รวมค่าแรงของเจ้าของ และไม่รวมใบเสร็จที่รอเจ้าของยืนยัน", ""]

    out += ["## กำไรขาดทุนแยกธุรกิจ", ""]
    for currency in fb.currencies(books):
        rows = []
        used_by = sorted({x.business for e in books.entries if e.currency == currency for x in e.lines
                          if fb.CHART[x.account][2] in ("income", "expense")}, key=lambda b: (b == fb.SHARED, b))
        for business in used_by:
            s = fb.income_statement(books, currency, business=business)
            rows.append([label.get(business, business), *(money(s[k], currency) for k in
                                                          ("income", "direct_costs", "gross_profit", "overhead", "profit"))])
        s = fb.income_statement(books, currency)
        rows.append(["**รวม**", *(f"**{money(s[k], currency)}**" for k in
                                  ("income", "direct_costs", "gross_profit", "overhead", "profit"))])
        out += [f"### {currency}", ""] + table(["ธุรกิจ", "รายได้", "ต้นทุนตรง", "กำไรขั้นต้น", "ค่าใช้จ่าย", "กำไร"], rows)

    out += ["## กำไรขาดทุนรายเดือน", ""]
    for currency in fb.currencies(books):
        rows = []
        for month in sorted({e.date.isoformat()[:7] for e in books.entries if e.currency == currency}):
            s = fb.income_statement(books, currency, month=month)
            rows.append([month, *(money(s[k], currency) for k in ("income", "direct_costs", "overhead", "profit"))])
        out += [f"### {currency}", ""] + table(["เดือน", "รายได้", "ต้นทุนตรง", "ค่าใช้จ่าย", "กำไร"], rows)

    out += ["## งบฐานะการเงิน", "", "ไม่ใช่ยอดเงินในธนาคาร: นับเฉพาะเงินธุรกิจที่มีหลักฐานว่าเข้าบัญชี "
            "ยังไม่มี statement และยอดยกมา บัญชีพักแลกเงินฝั่งบาทกับฝั่งเงินต่างประเทศเป็นรายการเดียวกันคนละสกุล ไม่ใช่เงินค้าง", ""]
    for currency in fb.currencies(books):
        sheet = fb.balance_sheet(books, currency)
        rows = [[f"{c} {fb.CHART[c][1]}", money(v, currency)] for c, v in sheet["asset"].items() if v]
        rows.append(["**รวมสินทรัพย์**", f"**{money(sheet['assets'], currency)}**"])
        rows += [[f"{c} {fb.CHART[c][1]}", money(v, currency)] for k in ("liability", "equity") for c, v in sheet[k].items() if v]
        rows += [["กำไรปีนี้", money(sheet["profit"], currency)],
                 ["**รวมหนี้สินและส่วนของเจ้าของ**", f"**{money(sheet['liabilities'] + sheet['equity_total'], currency)}**"]]
        out += [f"### {currency}", ""] + table(["บัญชี", "ยอด"], rows)

    out += ["## กระแสเงินสดที่เกิดขึ้นจริง", ""]
    for currency in fb.currencies(books):
        rows = [[m, *(money(v[k], currency) for k in ("bank_in", "bank_out", "owner_paid"))]
                for m, v in fb.cash_flow(books, currency).items() if any(v.values())]
        if rows:
            out += [f"### {currency}", ""] + table(["เดือน", "เข้าธนาคาร", "ออกจากธนาคาร", "เจ้าของจ่ายแทนธุรกิจ"], rows)

    out += ["## เงินรอรับ (AR)", ""]
    if books.held:
        out += table(["งาน", "ธุรกิจ", "ลูกค้าจ่ายเมื่อ", "รอมาแล้ว", "ยอดก่อนหักค่าธรรมเนียม"],
                     [[h["ref"] or h["uid"].split("-")[-1], label.get(h["business"], h["business"]), h["paid"],
                       f"{h['days']} วัน", money(h["gross"], h["currency"])] for h in books.held], right=3)
        out += ["ลูกค้าจ่ายให้แพลตฟอร์มแล้ว เงินจะปล่อยเมื่อลูกค้าอนุมัติงาน จึงยังไม่นับเป็นรายได้", ""]
    else:
        out += ["ไม่มี", ""]
    out += ["## เงินค้างจ่าย (AP)", ""]
    owed = [c for c in fb.currencies(books) if fb.balances(books, c).get("2000")]
    out += [f"- {money(-fb.balances(books, c)['2000'], c)}" for c in owed] or ["ไม่พบบิลค้างจ่ายในหลักฐานที่มี"]
    if books.excluded:
        out += ["", "บิลที่ไม่รับเข้าบัญชี:", ""]
        out += [f"- {x['date']} {money(x['amount'], x['currency']) if x.get('amount') else 'ไม่มียอด'}: {x['reason']}"
                for x in books.excluded]

    out += ["", "## กระทบยอด", ""]
    out += table(["รายการตรวจ", "สกุล", "ฝั่งแรก", "ฝั่งที่สอง", "ต่างกัน"],
                 [[CHECK_TH[r["name"]], r["currency"], money(r["left"], r["currency"]), money(r["right"], r["currency"]),
                   "ตรง" if not r["difference"] else money(r["difference"], r["currency"])] for r in fb.reconcile(books)], right=2)
    good = sum(1 for p in books.payouts if p["matched"])
    out += [f"ยอดโอนเข้าธนาคาร {len(books.payouts)} ครั้ง จับคู่กับงานได้ครบ {good} ครั้ง", ""]

    out += ["## สิ่งที่ต้องดู", ""]
    same: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for item in books.exceptions:
        same[(item["kind"], item["detail"])].append(item)
    out += [f"- {KIND_TH.get(kind, kind)} ({detail}): "
            + ", ".join(f"`{x['ref']}`" + (f" {money(x['amount'], x['currency'])}" if x["amount"] else "") for x in items)
            for (kind, detail), items in same.items()] or ["ไม่มีรายการที่อธิบายไม่ได้"]
    out += [f"- {q}" for q in config.get("open_questions") or []]
    if books.review:
        out += ["", "### ใบเสร็จที่รอเจ้าของยืนยันว่าเป็นค่าใช้จ่ายธุรกิจหรือไม่", ""]
        sums: dict[tuple[str, str], list[Any]] = defaultdict(lambda: [0, ZERO])
        for item in books.review:
            sums[(item["vendor"], item["currency"])][0] += 1
            sums[(item["vendor"], item["currency"])][1] += item["amount"]
        out += table(["ผู้ขาย", "ใบ", "รวม"], [[v, n, money(t, c)] for (v, c), (n, t) in sorted(sums.items())])

    out += ["", "## ประมาณการกระแสเงินสด 6 เดือน", ""]
    f = fb.forecast(books)
    out += ["ช่องแรกคือเงินที่ลูกค้าจ่ายแล้วแต่แพลตฟอร์มยังถืออยู่ ช่องหลังเป็นข้อสมมติว่าลูกค้าที่จ่ายครบ 3 เดือนล่าสุด"
            "จะจ่ายต่อในยอดกลางของ 3 งานล่าสุด ไม่ใช่เงินที่ตกลงกันแล้ว ค่าใช้จ่ายใช้ยอดในงบประมาณ ถ้าไม่ได้ตั้งไว้ใช้ค่าเฉลี่ย"
            " 3 เดือนล่าสุด ไม่รวมค่าครองชีพและภาษี", ""]
    spend = monthly_costs(books, config)
    out += table(["เดือน", "จ่ายแล้วรอปล่อย (ต่ำ-สูง)", "ถ้าลูกค้าประจำจ่ายต่อ", "ค่าใช้จ่าย", "คงเหลือถ้าลูกค้าไม่ต่อ",
                  "คงเหลือถ้าลูกค้าต่อ"],
                 [[m["month"], f"{money(m['held_low'])} - {money(m['held_high'])}" if m["held_high"] else "-",
                   money(m["repeat"]) if m["repeat"] else "-", money(spend) if spend is not None else "ไม่มีอัตราแลกเปลี่ยน",
                   money(m["held_low"] - spend) if spend is not None else "-",
                   money(m["held_low"] + m["repeat"] - spend) if spend is not None else "-"] for m in f["months"]])

    out += ["## งบประมาณค่าใช้จ่าย", ""]
    plan = config.get("budget") or {}
    limits = {(str(x["account"]), str(x["currency"])): x for x in plan.get("lines") or []}
    rate = fb.cost_run_rate(books)
    this_month = books.as_of.isoformat()[:7]
    rows = []
    for account, currency in sorted({*limits, *rate}):
        actual = fb.income_statement(books, currency, month=this_month)["accounts"].get(account, ZERO)
        limit = limits.get((account, currency))
        rows.append([f"{account} {fb.CHART[account][1]}", money(rate.get((account, currency), ZERO), currency),
                     money(actual, currency), money(limit["monthly"], currency) if limit else "ยังไม่ตั้ง",
                     (limit or {}).get("basis") or "-"])
    out += table(["หมวด", "เฉลี่ย 3 เดือนล่าสุด", f"เดือนนี้ ({this_month})", "เพดานต่อเดือน", "ที่มาของเพดาน"], rows)
    if limits:
        out += [f"สถานะเพดาน: {'เจ้าของอนุมัติแล้ว' if plan.get('status') == 'approved' else 'ร่าง รอเจ้าของอนุมัติ'}", ""]

    out += ["## ธุรกิจ สินค้า และช่องทางรายได้", ""]
    out += table(["ธุรกิจ", "สายรายได้", "สินค้า", "ข้อเสนอ", "รหัส INC"],
                 [[b.get("name") or b["id"], *(", ".join(map(str, b.get(k) or [])) or "-" for k in
                                               ("streams", "products", "offers", "income_codes"))]
                  for b in config.get("businesses") or []], right=9)
    return "\n".join(out).rstrip() + "\n"


def render_tax_pack(books: fb.Books, config: Mapping[str, Any]) -> str:
    label = names(config)
    tax = config.get("tax") or {}
    out = _front(f"ชุดข้อมูลภาษี {books.year} สำหรับผู้เชี่ยวชาญ", "ข้อเท็จจริงและเอกสาร ไม่ใช่คำแนะนำภาษี และยังไม่ได้ยื่น", books.as_of)
    out += ["ไฟล์นี้รวบรวมข้อเท็จจริงให้ผู้ทำบัญชีหรือผู้เชี่ยวชาญภาษีตรวจ ไม่มีการตัดสินประเภทเงินได้ "
            "ไม่มีการคำนวณภาษี และไม่มีการยื่นแบบ", "", "## 1. รายได้ธุรกิจ", ""]
    for currency in fb.currencies(books):
        rows = []
        settled = [x for x in sorted(books.settled, key=lambda s: s["paid"]) if x["currency"] == currency and x["received"]]
        for item in settled:
            payout = next((p for p in books.payouts if p["mail_id"] == item["payout_id"]), None)
            rows.append([f"crm-ledger:{item['row']}", item["paid"], payout["date"] if payout and payout["bank_amount"] else "ยังไม่เข้าธนาคาร",
                         label.get(item["business"], item["business"]), money(item["gross"], currency),
                         money(item["fee"], currency) + (f" (ราคายังไม่ตรงกัน {money(item['unexplained'], currency)})"
                                                         if item["unexplained"] else ""), money(item["net"], currency)])
        # Every sale of the ledger is income, also one no platform mail settles (paid directly, or the mail is missing).
        known = {x["row"] for x in settled}
        direct = [x for x in books.sales if x["currency"] == currency and x["received"] and x["row"] not in known]
        rows += [[f"crm-ledger:{x['row']}", x["date"], "ไม่มีอีเมลยืนยัน", label.get(x["business"], x["business"]),
                  money(x["gross"], currency), "ไม่ทราบ", "ไม่ทราบ"] for x in direct]
        income = {k: v for k, v in fb.income_statement(books, currency)["accounts"].items() if fb.CHART[k][2] == "income"}
        gross = sum((x["gross"] for x in (*settled, *direct)), ZERO)
        older = income.get("4000", ZERO) - gross
        if older:
            rows.append(["แก้ยอดขายของปีก่อน", "", "", "", money(older, currency), "", ""])
        if rows:
            fees = sum((x["fee"] for x in settled), ZERO)
            net = sum((x["net"] for x in settled), ZERO)
            rows.append(["**รวม**", "", "", "", f"**{money(gross + older, currency)}**", f"**{money(fees, currency)}**",
                         f"**{money(net, currency)}**"])
            out += [f"### {currency}", ""]
            out += table(["หลักฐาน", "ลูกค้าจ่าย", "เข้าธนาคาร", "ธุรกิจ", "ยอดเต็ม", "ค่าธรรมเนียม", "สุทธิ"], rows, right=4)
        if any(k != "4000" for k in income):
            out += ["รายได้ทั้งหมดในสมุดบัญชี: " + " + ".join(f"{fb.CHART[k][1]} {money(v, currency)}" for k, v in income.items())
                    + f" = {money(sum(income.values(), ZERO), currency)}", ""]
    crossing = [e for e in books.entries if e.id.startswith("opening:")]
    out += ["## 2. รายการคาบปี (เลือกปีภาษีต้องให้ผู้เชี่ยวชาญตัดสิน)", ""]
    waiting = {x["uid"] for x in books.in_transit}
    out += [f"- ลูกค้าจ่ายปีก่อน " + ("และแพลตฟอร์มยังไม่โอน" if e.id.split(":", 1)[1] in waiting else
                                     f"แต่เงินเข้าธนาคารปี {books.year}")
            + f": {money(e.lines[0].debit, e.currency)} (`{e.id}`, {e.source})" for e in crossing]
    out += [f"- ลูกค้าจ่ายปี {books.year} แต่แพลตฟอร์มยังไม่ปล่อยเงิน: {money(h['gross'], h['currency'])} (crm-ledger:{h['row']})"
            for h in books.held]
    unclear = [x for x in books.settled if not x["received"]]
    out += [f"- แพลตฟอร์มปล่อยเงินแล้ว แต่บัญชีรายได้ยังไม่ยืนยันว่ารับ จึงไม่อยู่ในข้อ 1: {money(x['gross'], x['currency'])} "
            f"(crm-ledger:{x['row']})" for x in unclear]
    if not crossing and not books.held and not unclear:
        out += ["ไม่มี"]
    out += ["", "## 3. ยอดเงินเข้าธนาคารตามอีเมลแจ้งโอน", ""]
    rows = [[p["date"], p["platform"], money(p["amount"], p["currency"]), money(p["bank_amount"], p["bank_currency"]),
             f"mail:{p['mail_id']}"] for p in books.payouts]
    out += table(["วันที่", "แพลตฟอร์ม", "ยอดโอน", "เข้าบัญชี", "หลักฐาน"], rows, right=2)
    paid: dict[str, Decimal] = defaultdict(lambda: ZERO)
    for p in books.payouts:
        paid[p["bank_currency"]] += p["bank_amount"]
    out += ["รวมเข้าบัญชี: " + ", ".join(money(v, c) for c, v in sorted(paid.items())), "",
            "## 4. ค่าใช้จ่ายที่มีใบเสร็จ", ""]
    for currency in fb.currencies(books):
        accounts = {k: v for k, v in fb.income_statement(books, currency)["accounts"].items() if fb.CHART[k][2] == "expense"}
        if accounts:
            out += [f"### {currency}", ""] + table(["หมวด", "รวม"], [[f"{k} {fb.CHART[k][1]}", money(v, currency)]
                                                                 for k, v in accounts.items()])
    out += ["รายใบอยู่ใน `journal` (แถวที่ขึ้นต้น `cost:`) พร้อมรหัสอีเมลต้นทาง", ""]
    out += ["## 5. เทียบยอดขายกับเกณฑ์จดทะเบียนภาษีมูลค่าเพิ่ม", ""]
    total = combined(books, config)
    limit = Decimal(str(tax.get("vat_threshold_thb") or 1_800_000))
    if total:
        out += [f"รายได้รวมปีนี้ประมาณ {money(total['income'])} จากเกณฑ์ {money(limit)} ต่อปี "
                f"({total['income'] / limit * 100:.1f}%)", ""]
    for title, key in (("## 6. รายได้นอกธุรกิจที่ต้องยื่นรวม (เจ้าของต้องให้เอกสาร)", "outside_income"),
                       ("## 7. เอกสารที่ยังขาด", "missing_documents"), ("## 8. คำถามสำหรับผู้เชี่ยวชาญ", "expert_questions")):
        out += [title, ""] + ([f"- {x}" for x in tax.get(key) or []] or ["ไม่มี"]) + [""]
    return "\n".join(out).rstrip() + "\n"


def journal_csv(books: fb.Books) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(["entry", "date", "currency", "account", "account_name", "debit", "credit", "business", "cost_centre",
                     "memo", "source"])
    for e in books.entries:
        for x in e.lines:
            writer.writerow([e.id, e.date, e.currency, x.account, fb.CHART[x.account][0], x.debit or "", x.credit or "",
                             x.business, x.cost_centre, e.memo, e.source])
    return out.getvalue()


def trial_balance_csv(books: fb.Books) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(["currency", "account", "name", "name_th", "type", "debit", "credit"])
    for currency in fb.currencies(books):
        for code, value in fb.balances(books, currency).items():
            name, thai, kind = fb.CHART[code]
            writer.writerow([currency, code, name, thai, kind, value if value > 0 else "", -value if value < 0 else ""])
    return out.getvalue()


def books_json(books: fb.Books, config: Mapping[str, Any]) -> str:
    total = combined(books, config)
    data = {
        "schema": "finance-books.v1", "year": books.year, "as_of": books.as_of,
        "statements": {c: {"income_statement": fb.income_statement(books, c), "balance_sheet": fb.balance_sheet(books, c),
                           "cash_flow": fb.cash_flow(books, c),
                           "by_business": {b: fb.income_statement(books, c, business=b) for b in names(config)}}
                       for c in fb.currencies(books)},
        "combined_thb": total, "receivables": books.held, "payouts": books.payouts, "reconciliation": fb.reconcile(books),
        "exceptions": books.exceptions, "review": books.review, "forecast": fb.forecast(books), "cell_rows": fb.cell_rows(books),
        "businesses": config.get("businesses") or [], "cost_centres": config.get("cost_centres") or [],
    }
    return json.dumps(data, ensure_ascii=False, indent=1, default=lambda v: str(v)) + "\n"


def render_all(books: fb.Books, config: Mapping[str, Any]) -> dict[str, str]:
    return {f"BOOKS-{books.year}.md": render_summary(books, config), f"TAX-PACK-{books.year}.md": render_tax_pack(books, config),
            f"journal-{books.year}.csv": journal_csv(books), f"trial-balance-{books.year}.csv": trial_balance_csv(books),
            f"books-{books.year}.json": books_json(books, config)}
