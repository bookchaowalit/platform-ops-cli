"""What other systems hold, turned into the shapes of this package. Everything here reads; nothing writes back.

* ``erp_books``: the backup file of the shop ERP (format ``yaekchin-backup`` version 4) as a journal with its registers.
* ``books_summary``: the JSON of the finance books (``finance-books.v1``).
* ``read_cells``: the finance registry (cells), list calls only. A cell that does not answer is reported as not read.
"""

from __future__ import annotations

import datetime as dt
import re
from decimal import Decimal
from typing import Any, Callable, Mapping

from . import tax
from .chart import load_chart
from .ledger import Journal, Line, balance_sheet, day, verify
from .money import ZERO, dec, money

SATANG = Decimal(100)
BANGKOK = dt.timezone(dt.timedelta(hours=7))
PAID_INTO = {"cash": "1000", "promptpay": "1100", "other": "1240"}
CERT_ACCOUNT = {"service": "5000", "professional": "5340", "rent": "5200", "transport": "5040", "ads": "5330"}
# cell -> resource. Only ``list`` is ever called on them.
CELLS = {"tax": "tax-items", "subscriptions": "subscriptions", "liabilities": "liabilities", "budgets": "budget-plans",
         "reconciliations": "reconciliations", "business-assets": "assets", "cash-flow": "cashflow-plans", "transactions": "transactions"}


def _round(value: Decimal) -> Decimal:
    """Whole satang, half away from zero like the ERP."""
    return money(value, "JPY")


def erp_totals(doc: Mapping[str, Any]) -> dict[str, Decimal]:
    """The sums of a document by the ERP's own rule, in baht: 7% on the sum after the discount."""
    subtotal = sum((_round(dec(x["qty"]) * dec(x["price"]) / 1000) for x in doc["lines"]), ZERO)
    net = subtotal - dec(doc["discount"])
    mode = doc["vatMode"]
    vat = _round(net * 7 / 100) if mode == "exclusive" else _round(net * 7 / 107) if mode == "inclusive" else ZERO
    before = net - vat if mode == "inclusive" else net
    kept = _round(before * dec(doc.get("whtBp")) / 10000)
    return {"net": before / SATANG, "vat": vat / SATANG, "total": (before + vat) / SATANG, "withheld": kept / SATANG}


def _revenue(doc: Mapping[str, Any], net: Decimal) -> list[Line]:
    """Goods (a product of the stock) and services on their own accounts; the discount is shared by value."""
    parts = {"4010": ZERO, "4000": ZERO}
    for line in doc["lines"]:
        parts["4010" if line.get("productId") else "4000"] += _round(dec(line["qty"]) * dec(line["price"]) / 1000)
    whole = sum(parts.values(), ZERO)
    goods = money(net * parts["4010"] / whole) if whole else ZERO
    return [Line("4010", credit=goods), Line("4000", credit=net - goods)]


def _waiting_vat(invoice: Mapping[str, Any]) -> Decimal:
    """The VAT of an invoice that falls due with the payment: its services, unless it is a tax invoice already."""
    if invoice["taxInvoice"]:
        return ZERO
    sums = erp_totals(invoice)
    goods = _revenue(invoice, sums["net"])[0].credit
    return sums["vat"] - (money(sums["vat"] * goods / sums["net"]) if sums["net"] else ZERO)


def _local_day(moment: str) -> dt.date:
    return dt.datetime.fromisoformat(moment.replace("Z", "+00:00")).astimezone(BANGKOK).date()


def erp_books(backup: Mapping[str, Any], until: Any = None) -> dict[str, Any]:
    """The shop's papers, counter sales, stock moves and withholding certificates as double entry.

    The ERP does not hold supplier bills or bank lines. Goods received therefore stand as accrued cost (2050) until the
    bill is entered, a paid invoice is taken as paid into the bank, and ``to_do`` lists what a person must complete.
    """
    if backup.get("format") != "yaekchin-backup" or backup.get("version") != 4:
        raise ValueError("not a yaekchin backup of version 4; open and save it again in the ERP")
    data = backup["data"]
    journal = Journal(load_chart(), "THB")
    until = day(until) if until else dt.date.max
    docs = {d["id"]: d for d in data["docs"]}
    events: list[tuple[dt.date, str, str, str, list[Line], str]] = []  # date, id, memo, source, lines, reverses
    open_invoices: dict[str, dict[str, Any]] = {}
    settled: set[str] = set()
    vat_docs, withheld, to_do = ZERO, [], []

    def add(date: Any, key: str, memo: str, source: str, lines: list[Line], reverses: str = "") -> None:
        events.append((day(date), key, memo, source, lines, reverses))

    for doc in data["docs"]:
        if doc["status"] == "draft" or doc["type"] == "quotation":
            continue
        source = docs.get(doc.get("sourceId") or "")
        sums, number, party = erp_totals(doc), doc["number"], doc["buyer"]["name"]
        gone = _local_day(doc["updatedAt"]) if doc["status"] == "void" else None
        live = day(doc["date"]) <= until and not (gone and gone <= until)
        if doc.get("posId"):  # a tax invoice for a counter sale: the money and the VAT are already in that sale
            continue
        if doc["type"] == "invoice" or not (source and source["type"] == "invoice"):
            waits = _waiting_vat(doc) if doc["type"] == "invoice" else ZERO
            if doc["type"] == "invoice":
                first = [Line("1200", debit=sums["total"], party=party)]
            else:
                first = [Line("1100", debit=sums["total"] - sums["withheld"]), Line("1300", debit=sums["withheld"], party=party)]
            add(doc["date"], f"erp:{number}", f"{doc['type']} to {party}", number,
                [*first, *_revenue(doc, sums["net"]), Line("2110", credit=waits), Line("2100", credit=sums["vat"] - waits)])
            if live:
                vat_docs += sums["vat"] - waits
            if live and doc["type"] == "invoice":
                open_invoices[doc["id"]] = {"doc": number, "party": party, "due": doc["dueDate"] or doc["date"], "open": sums["total"]}
        else:
            moved = _waiting_vat(source)
            add(doc["date"], f"erp:{number}", f"receipt from {party}", number,
                [Line("1100", debit=sums["total"] - sums["withheld"]), Line("1300", debit=sums["withheld"], party=party),
                 Line("1200", credit=sums["total"], party=party), Line("2110", debit=moved), Line("2100", credit=moved)])
            if live:
                vat_docs += moved
                settled.add(source["id"])
        if live and sums["withheld"] and doc["type"] == "receipt":
            withheld.append({"side": "by customer", "date": day(doc["date"]), "doc": number, "party": party, "tax": sums["withheld"]})
        if gone:
            add(gone, f"erp:{number}/void", doc.get("voidReason") or "void", number, [], f"erp:{number}")
    for invoice_id in settled:
        open_invoices.pop(invoice_id, None)

    for sale in data["posSales"]:
        sums = erp_totals({**sale, "whtBp": 0})
        add(sale["date"], f"erp:{sale['id']}", "counter sale", sale["id"],
            [Line(PAID_INTO[sale["pay"]], debit=sums["total"]), *_revenue(sale, sums["net"]), Line("2100", credit=sums["vat"])])
        gone = _local_day(sale["voidedAt"]) if sale["status"] == "void" else None
        if gone:  # the money may go back another way than it came
            add(gone, f"erp:{sale['id']}/void", sale["voidReason"], sale["id"],
                [Line(PAID_INTO[sale["refund"]], credit=sums["total"]),
                 *(Line(x.account, debit=x.credit) for x in _revenue(sale, sums["net"])), Line("2100", debit=sums["vat"])])
        if day(sale["date"]) <= until and not (gone and gone <= until):
            vat_docs += sums["vat"]

    received = ZERO
    for move in data["moves"]:
        value = dec(move["value"]) / SATANG
        other = {"in": "2050", "sale": "5010", "sale-void": "5010", "out": "5050", "count": "5050"}.get(move["kind"])
        if other is None:
            raise ValueError(f"unknown stock move {move['kind']!r}")
        if move["kind"] == "in" and day(move["date"]) <= until:
            received += value
        add(move["date"], f"erp:move:{move['id']}", f"stock {move['kind']}", move.get("note") or f"stock {move['id'][:8]}",
            [Line("1470", debit=max(value, ZERO), credit=max(-value, ZERO)), Line(other, debit=max(-value, ZERO), credit=max(value, ZERO))])

    certified = ZERO
    for cert in data["certs"]:
        lines, kept, base = [], ZERO, ZERO
        for row in cert["lines"]:
            amount, taken = dec(row["amount"]) / SATANG, _round(dec(row["amount"]) * dec(row["rateBp"]) / 10000) / SATANG
            lines.append(Line(CERT_ACCOUNT.get(row["kind"], "5900"), debit=amount))
            kept, base = kept + taken, base + amount
        gone = _local_day(cert["updatedAt"]) if cert["status"] == "void" else None
        add(cert["date"], f"erp:{cert['number']}", f"paid {cert['payee']['name']}", cert["number"],
            [*lines, Line("2200", credit=kept, party=cert["payee"]["name"]), Line("1100", credit=base - kept)])
        if gone:
            add(gone, f"erp:{cert['number']}/void", cert.get("voidReason") or "void", cert["number"], [], f"erp:{cert['number']}")
        if day(cert["date"]) <= until and not (gone and gone <= until):
            certified += kept
            withheld.append({"side": "by us", "date": day(cert["date"]), "doc": cert["number"], "party": cert["payee"]["name"], "tax": kept})

    for date, key, memo, source, lines, reverses in sorted(events, key=lambda e: (e[0], bool(e[5]), e[1])):
        if date > until:
            continue
        if reverses:
            journal.reverse(reverses, date, memo)
        else:
            journal.post(key, date, memo, source, lines)

    if received:
        to_do.append(f"goods received for {received:,} baht have no supplier bill in the ERP: enter the bills (account 2050)")
    if any(c["status"] == "issued" for c in data["certs"]):
        to_do.append("a certificate gives the cost before VAT only: add the input VAT from the supplier's tax invoice")
    to_do += [f"number missing: {n}" for n in number_gaps(
        [d["number"] for d in data["docs"] if d["number"] and day(d["date"]) <= until] + [s["id"] for s in data["posSales"] if day(s["date"]) <= until]
        + [c["number"] for c in data["certs"] if day(c["date"]) <= until])]
    stock = sum((dec(b["value"]) for b in data["balances"]), ZERO) / SATANG
    moved = sum((dec(m["value"]) for m in data["moves"] if day(m["date"]) <= until), ZERO) / SATANG
    checks = [
        ("books balance", balance_sheet(journal, until)["difference"], ZERO),
        ("receivables = open invoices", journal.balance("1200"), sum((r["open"] for r in open_invoices.values()), ZERO)),
        ("output VAT = documents", journal.balance("2100"), vat_docs),
        ("stock account = stock moves", journal.balance("1470"), moved),
        ("tax withheld by us = certificates", journal.balance("2200"), certified),
        ("audit trail unbroken", Decimal(len(verify(journal.entries))), ZERO),
    ]
    if until == dt.date.max:
        checks.append(("stock account = balances in the ERP", journal.balance("1470"), stock))
    return {"journal": journal, "receivables": list(open_invoices.values()), "withheld": withheld, "to_do": to_do,
            "checks": [{"name": n, "books": a, "other": b, "difference": a - b} for n, a, b in checks]}


def number_gaps(numbers: list[str]) -> list[str]:
    """Holes in each monthly series. A void paper keeps its number, so a hole is a paper that is gone."""
    series: dict[str, set[int]] = {}
    for number in numbers:
        head, _, tail = number.rpartition("-")
        series.setdefault(head, set()).add(int(tail))
    return [f"{head}-{n:04d}" for head, found in sorted(series.items()) for n in range(min(found), max(found)) if n not in found]


def books_summary(books: Mapping[str, Any], country: Mapping[str, Any]) -> dict[str, Any]:
    """The facts of the finance books that the status page needs. The figures stay as the books say them."""
    if books.get("schema") != "finance-books.v1":
        raise ValueError("not a finance-books.v1 file")
    failed = [c for c in books["reconciliation"] if dec(c["difference"])]
    by_unit: dict[str, dict[str, Decimal]] = {}
    for currency, statement in books["statements"].items():
        for unit, row in statement["by_business"].items():
            if dec(row["income"]) or dec(row["profit"]):
                by_unit.setdefault(unit, {})[currency] = dec(row["profit"])
    combined = books["combined_thb"]  # empty when a cost in another currency has no management rate yet
    income = dec(combined["income"]) if combined else None
    # The books are in baht, so only a limit in baht can be compared with them.
    watch = tax.registration_watch(country, income, books["as_of"]) if combined and country["currency"] == "THB" else None
    return {"as_of": day(books["as_of"]), "checks": len(books["reconciliation"]), "failed": failed,
            "exceptions": len(books["exceptions"]), "to_review": len(books["review"]),
            "income": income,
            "by_unit": by_unit, "balanced": all(s["balance_sheet"]["balanced"] for s in books["statements"].values()),
            "receivables": [{"doc": r["ref"], "party": r["platform"], "due": r["paid"], "open": dec(r["gross"]), "currency": r["currency"]}
                            for r in books["receivables"]],
            "vat_watch": watch}


def read_cells(open_store: Callable[[str], Any], cells: Mapping[str, str] = CELLS) -> dict[str, dict[str, Any]]:
    """The rows of each finance cell, or why it was not read. An empty answer and no answer are never the same."""
    out: dict[str, dict[str, Any]] = {}
    for cell, plural in cells.items():
        try:
            out[cell] = {"rows": list(open_store(cell).list(plural)), "error": ""}
        except Exception as error:  # noqa: BLE001 - one cell that is down must not hide the others
            out[cell] = {"rows": None, "error": f"{type(error).__name__}: {str(error)[:160]}"}
    return out


# The books post one line a month for each kind of cost: "Cloud hosting 2026-03 (2 documents)".
MONTH_TAIL = re.compile(r"\s+\d{4}-\d{2}(\s+\(\d+ documents?\))?$")


def recurring_costs(books: Mapping[str, Any]) -> list[dict[str, Any]]:
    """What is paid in two months or more, from the costs the books already hold: the real side of a subscription list."""
    found: dict[tuple[str, str], dict[str, Any]] = {}
    for row in books["cell_rows"]:
        if row["transaction_type"] != "expense":
            continue
        name, currency = MONTH_TAIL.sub("", row["description"]), row["currency"]
        item = found.setdefault((name, currency), {"name": name, "currency": currency, "category": row["category"], "total": ZERO,
                                                   "months": set(), "last": ""})
        item["total"] += abs(dec(row["amount"]))
        item["months"].add(row["transaction_date"][:7])
        item["last"] = max(item["last"], row["transaction_date"])
    rows = [{**r, "months": len(r["months"]), "average_month": money(r["total"] / len(r["months"]), r["currency"])}
            for r in found.values() if len(r["months"]) >= 2]
    return sorted(rows, key=lambda r: (r["currency"], -r["average_month"]))
