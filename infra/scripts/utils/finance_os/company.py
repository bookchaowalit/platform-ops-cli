"""Posting rules: what each kind of business event does to the books, for one company in one country.

A company is a mapping (see ``infra/templates/finance-os/scenarios``) with its facts and a dated list of events. The
rules below are the only place that decides debit and credit, so a new system connects by producing events.
"""

from __future__ import annotations

import copy
import datetime as dt
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Mapping

from . import assets as fixed
from . import tax
from .chart import business_types, chart_for, load_chart
from .duedates import period_ends
from .inventory import Stock
from .ledger import Journal, Line, balance_sheet, cash_flow, close_year, day, income_statement, verify
from .money import ZERO, dec, money

ASSET_ACCOUNTS = {"computer": "1510", "vehicle": "1520", "building": "1530", "leasehold": "1540", "land": "1550",
                  "intangible": "1560", "equipment": "1500"}
REGISTERS = ("sales", "purchases", "fixed_assets", "spread", "vat_lines", "vat_returns", "withheld", "settled_to", "self_due", "prepaid")
SERVICE_ACCOUNTS = {"4000", "4020", "4040", "4060"}


@dataclass
class Bill:
    """An invoice sent (AR) or received (AP). ``open`` and the VAT still waiting are in the books' currency."""
    doc: str
    party: str
    date: dt.date
    due: dt.date
    net: Decimal
    vat: Decimal
    open: Decimal
    vat_waiting: Decimal = ZERO
    unit: str = ""
    currency: str = ""
    open_foreign: Decimal = ZERO
    net_waiting: Decimal = ZERO  # the net of the lines whose VAT waits for the payment
    before_vat: Decimal = ZERO  # services sold before we registered: a payment after that day is taxed
    rate: Decimal = Decimal(1)
    self_assessed: list[dict[str, Any]] = field(default_factory=list)  # VAT that we owe once we pay a supplier abroad

    @property
    def gross(self) -> Decimal:
        return self.net + self.vat

    def release(self, share: Decimal, cut: Any) -> tuple[Decimal, Decimal]:
        """The VAT, and the net it is on, that a payment of this share of what is open makes due."""
        vat = self.vat_waiting if share == 1 else cut(self.vat_waiting * share)
        net = self.net_waiting if share == 1 else cut(self.net_waiting * share)
        self.vat_waiting, self.net_waiting = self.vat_waiting - vat, self.net_waiting - net
        return vat, net


@dataclass
class Company:
    facts: Mapping[str, Any]
    country: Mapping[str, Any]
    journal: Journal = None  # type: ignore[assignment]
    stock: Stock = None  # type: ignore[assignment]
    sales: dict[str, Bill] = field(default_factory=dict)
    purchases: dict[str, Bill] = field(default_factory=dict)
    fixed_assets: dict[str, dict[str, Any]] = field(default_factory=dict)
    spread: list[dict[str, Any]] = field(default_factory=list)  # income or cost that belongs to several months
    vat_lines: list[dict[str, Any]] = field(default_factory=list)  # from the documents, to check the ledger against
    vat_returns: list[dict[str, Any]] = field(default_factory=list)
    withheld: list[dict[str, Any]] = field(default_factory=list)
    settled_to: dt.date | None = None
    prepaid: list[dict[str, Any]] = field(default_factory=list)  # income tax paid during the year (PND.51)
    self_due: list[dict[str, Any]] = field(default_factory=list)  # PP.36 owed: vat, and whether we may claim it once paid

    def __post_init__(self) -> None:
        kind = self.facts["business_type"]
        chart = chart_for(kind)
        self.currency = self.facts.get("currency") or self.country["currency"]
        self.type = business_types()["types"][kind]
        self.revenue = str(self.type["revenue_account"])
        self.journal = self.journal or Journal(chart, self.currency)
        method = self.facts.get("stock_method") or self.type["stock"]
        self.stock = self.stock or Stock("average" if method == "none" else method, self.currency)
        self.items = {k: str(v.get("account", "1470")) for k, v in (self.facts.get("items") or {}).items()}

    # ---- helpers
    def m(self, value: Any) -> Decimal:
        return money(value, self.currency)

    def registered(self, date: dt.date) -> bool:
        since = self.facts.get("vat_registered")
        return bool(since) and (since is True or day(since) <= date)

    def _rate(self, line: Mapping[str, Any], date: dt.date) -> Decimal:
        return tax.vat_rate(self.country, date, line.get("vat", self.facts.get("default_vat", "standard")))

    def _on_payment(self, account: str) -> bool:
        """A service whose VAT falls due only when it is paid (Thailand)."""
        return account in SERVICE_ACCOUNTS and self.country["vat"].get("service_tax_point") == "payment"

    def _vat_line(self, side: str, date: dt.date, doc: str, net: Decimal, vat: Decimal) -> None:
        self.vat_lines.append({"side": side, "date": date, "doc": doc, "net": net, "vat": vat})

    def _money_account(self, event: Mapping[str, Any]) -> str:
        return {"bank": "1100", "cash": "1000", "platform": "1240", "owner": "3010"}[event.get("by", "bank")]

    def post(self, event: Mapping[str, Any], date: dt.date, lines: list[Line], memo: str = "") -> None:
        doc = str(event.get("doc") or event.get("id") or "")
        base = f"{event['kind']}:{doc or date.isoformat()}"
        entry_id, n = base, 1
        while any(e.id == entry_id for e in self.journal.entries):
            n += 1
            entry_id = f"{base}#{n}"
        self.journal.post(entry_id, date, memo or event.get("memo") or event["kind"], event.get("source") or doc or "simulated",
                          lines, maker=str(event.get("maker", "system")))

    def run(self, events: list[Mapping[str, Any]], until: Any) -> "Company":
        until = day(until)
        for event in sorted(events, key=lambda e: day(e["date"])):  # stable: same day keeps the written order
            date = day(event["date"])
            if date > until:
                break
            handler = getattr(self, f"on_{event['kind']}", None)
            if handler is None:
                raise ValueError(f"unknown event kind {event['kind']!r}")
            kept = self._state()
            try:
                if self.registered(date):  # a VAT period closes before anything of the next one is posted
                    self.settle_vat(date - dt.timedelta(days=1))
                handler(event, date)
            except Exception:  # a refused event leaves nothing behind, in the ledger or in a register
                self._restore(kept)
                raise
        return self

    def _state(self) -> dict[str, Any]:
        out = {name: copy.deepcopy(getattr(self, name)) for name in REGISTERS}
        return {**out, "stock": copy.deepcopy(vars(self.stock)), "entries": len(self.journal.entries)}

    def _restore(self, kept: dict[str, Any]) -> None:
        for name in REGISTERS:
            setattr(self, name, kept[name])
        vars(self.stock).update(kept["stock"])
        del self.journal.entries[kept["entries"]:]

    # ---- money of the owner and the bank
    def on_capital(self, e: Mapping[str, Any], date: dt.date) -> None:
        amount = self.m(e["amount"])
        self.post(e, date, [Line("1100", debit=amount), Line("3000", credit=amount)], "Owner puts money in")

    def on_drawing(self, e: Mapping[str, Any], date: dt.date) -> None:
        amount = self.m(e["amount"])
        account = "3210" if self.facts.get("legal_form") == "company" else "3200"
        self.post(e, date, [Line(account, debit=amount), Line("1100", credit=amount)], "Owner takes money out")

    def on_loan(self, e: Mapping[str, Any], date: dt.date) -> None:
        amount = self.m(e["amount"])
        self.post(e, date, [Line("1100", debit=amount), Line("2300", credit=amount)], "Loan received")

    def on_loan_payment(self, e: Mapping[str, Any], date: dt.date) -> None:
        principal, interest = self.m(e.get("principal")), self.m(e.get("interest"))
        self.post(e, date, [Line("2300", debit=principal), Line("5700", debit=interest),
                            Line("1100", credit=principal + interest)], "Loan payment")

    # ---- selling
    def on_deposit(self, e: Mapping[str, Any], date: dt.date) -> None:
        """Money before the work. Tax on it is due at once where a payment is a tax point."""
        net, vat = self.m(e["net"]), ZERO
        if self.registered(date) and e.get("vat", "standard") != "outside":
            vat = self.m(net * self._rate(e, date))
            self._vat_line("output", date, e["doc"], net, vat)
        self.post(e, date, [Line(self._money_account(e), debit=net + vat), Line("2400", credit=net, party=e["party"]),
                            Line("2100", credit=vat)], "Customer deposit")

    def on_sale(self, e: Mapping[str, Any], date: dt.date) -> None:
        """An invoice. Lines: net (or qty and price), account, item, vat, period [from, to] for income over time."""
        doc, unit = str(e["doc"]), str(e.get("unit", ""))
        if doc in self.sales:
            raise ValueError(f"{doc}: this number is already used")
        foreign, rate = e.get("currency", self.currency), dec(e.get("rate", 1))
        if foreign != self.currency and not e.get("rate"):
            raise ValueError(f"{doc}: a {foreign} invoice needs the exchange rate of its day")
        lines, taxes, net_all, early = [], {}, ZERO, ZERO
        for row in e["lines"]:
            amount = dec(row["net"]) if "net" in row else dec(row.get("qty", 1)) * dec(row["price"])
            kind = row.get("vat", "standard")
            if kind not in ("outside", "exempt", "zero") and kind not in self.country["vat"]["rates"]:  # also before we register
                raise ValueError(f"{doc}: no VAT rate {kind!r}")
            kind = kind if self.registered(date) else "outside"
            row_rate = self._rate({**row, "vat": kind}, date)
            net = self.m(amount * rate)
            if e.get("prices_include_vat") and row_rate:
                net, _, _ = tax.take_vat(net, row_rate, self.currency)
            account = str(row.get("account", self.revenue))
            if kind == "outside" and not self.registered(date) and row.get("vat", "standard") == "standard" and self._on_payment(account):
                early += net
            taxes.setdefault((row_rate, self._on_payment(account)), []).append((net, self.m(amount * rate)))
            net_all += net
            if row.get("period"):
                self.spread.append({"from": day(row["period"][0]), "to": day(row["period"][1]), "amount": net, "done": ZERO,
                                    "hold": "2410", "account": account, "unit": unit, "doc": doc})
                account = "2410"
            lines.append(Line(account, credit=net, unit=unit))
            if row.get("item"):
                self._cost_of_sale(row, unit, lines)
        used = self.m(e.get("deposit_net"))
        now, later, net_later = ZERO, ZERO, ZERO
        for (row_rate, waits), amounts in taxes.items():
            base = sum((n for n, _ in amounts), ZERO) - (used if len(taxes) == 1 else ZERO)
            if e.get("prices_include_vat") and row_rate and not used:
                vat = sum((g for _, g in amounts), ZERO) - base
            else:
                vat = self.m(base * row_rate)
            later, now = (later + vat, now) if waits else (later, now + vat)
            if waits:
                net_later += base if row_rate else ZERO
            else:
                self._vat_line("output", date, doc, base, vat)
        if used and len(taxes) > 1:
            raise ValueError(f"{doc}: a deposit on an invoice with several tax rates needs its own lines")
        gross = net_all - used + now + later
        bill = Bill(doc, e["party"], date, day(e.get("due", date)), net_all - used, now + later, gross, later, unit, foreign,
                    money(gross / rate, foreign) if foreign != self.currency else ZERO, net_later, early, rate)
        self.sales[doc] = bill
        self.post(e, date, [Line("1200", debit=gross, party=bill.party), Line("2400", debit=used, party=bill.party), *lines,
                            Line("2100", credit=now), Line("2110", credit=later)], f"Sale to {bill.party}")
        if e.get("paid"):
            self.on_receipt({"kind": "receipt", "doc": doc, "by": e["paid"], "withholding": e.get("withholding"),
                             "fee": e.get("fee"), "rate": rate}, date)

    def _cost_of_sale(self, row: Mapping[str, Any], unit: str, lines: list[Line]) -> None:
        cost = self.stock.issue(row["item"], row.get("qty", 1))
        lines += [Line("5010", debit=cost, unit=unit), Line(self.items.get(row["item"], "1470"), credit=cost)]

    def on_receipt(self, e: Mapping[str, Any], date: dt.date) -> None:
        """A customer pays all or part of an invoice. ``withholding`` is tax the customer kept back and certifies."""
        bill = self.sales[str(e["doc"])]
        self._registered_since(date, bill)
        if bill.currency != self.currency:
            return self._foreign_receipt(e, date, bill)
        amount = self.m(e.get("amount", bill.open))
        if amount > bill.open or amount <= 0:
            raise ValueError(f"{bill.doc}: {amount} paid but {bill.open} is open")
        base = self.m(bill.net * amount / bill.gross) if bill.gross else ZERO
        kept = tax.withholding(self.country, e["withholding"], base, date, self.currency) if e.get("withholding") else ZERO
        if kept:
            self.withheld.append({"side": "by customer", "date": date, "doc": bill.doc, "party": bill.party, "base": base, "tax": kept})
        fee, share = self.m(e.get("fee")), amount / bill.open
        ready, on = bill.release(share, self.m)
        if ready:
            self._vat_line("output", date, bill.doc, on, ready)
        self.post(e, date, [Line(self._money_account(e), debit=amount - kept - fee), Line("1300", debit=kept, party=bill.party),
                            Line("5410" if e.get("by") == "platform" else "5420", debit=fee, unit=bill.unit),
                            Line("1200", credit=amount, party=bill.party),
                            Line("2110", debit=ready), Line("2100", credit=ready)], f"Received from {bill.party}")
        bill.open -= amount

    def _registered_since(self, date: dt.date, bill: Bill) -> None:
        """A service sold before we registered and paid after it is taxed on the payment. Whether the price holds that VAT, and
        what the withholding is on, depends on the contract: a person decides, and nothing is guessed."""
        if bill.before_vat and self.registered(date):
            raise ValueError(f"{bill.doc}: sold before the VAT registration and paid after it, so VAT is due on the payment: ask the accountant, "
                             "then enter it as a new invoice in place of this one")

    def _foreign_receipt(self, e: Mapping[str, Any], date: dt.date, bill: Bill) -> None:
        paid = money(e.get("amount", bill.open_foreign), bill.currency)
        if paid > bill.open_foreign or paid <= 0:
            raise ValueError(f"{bill.doc}: {paid} {bill.currency} paid but {bill.open_foreign} is open")
        rate, share = dec(e["rate"]), paid / bill.open_foreign
        got, fee = self.m(paid * rate), self.m(e.get("fee"))
        settled = bill.open if share == 1 else self.m(bill.open * share)
        base = self.m(got * bill.net / bill.gross)
        kept = tax.withholding(self.country, e["withholding"], base, date, self.currency) if e.get("withholding") else ZERO
        if kept:
            self.withheld.append({"side": "by customer", "date": date, "doc": bill.doc, "party": bill.party, "base": base, "tax": kept})
        ready, on = bill.release(share, self.m)
        owed = self.m(ready * rate / bill.rate)  # the tax point is the payment, so its rate counts
        if owed:
            self._vat_line("output", date, bill.doc, self.m(on * rate / bill.rate), owed)
        gap = got - settled - (owed - ready)
        self.post(e, date, [Line(self._money_account(e), debit=got - kept - fee), Line("1300", debit=kept, party=bill.party), Line("5420", debit=fee, unit=bill.unit),
                            Line("5710", debit=max(-gap, ZERO)), Line("4120", credit=max(gap, ZERO)),
                            Line("1200", credit=settled, party=bill.party),
                            Line("2110", debit=ready), Line("2100", credit=owed)], f"Received from {bill.party}")
        bill.open -= settled
        bill.open_foreign -= paid

    def on_credit_note(self, e: Mapping[str, Any], date: dt.date) -> None:
        """Lowers an unpaid invoice (returned goods, a wrong price). ``net`` is the amount taken off."""
        bill = self.sales[str(e["for"])]
        net = self.m(e["net"])
        vat = self.m(bill.vat * net / bill.net) if bill.net else ZERO
        if net + vat > bill.open:
            raise ValueError(f"{e['doc']}: more than what is open on {bill.doc}; pay the customer back instead")
        waits = min(vat, bill.vat_waiting)
        if bill.open_foreign:
            bill.open_foreign -= money(bill.open_foreign * (net + vat) / bill.open, bill.currency)
        if bill.vat_waiting:
            bill.net_waiting -= self.m(bill.net_waiting * waits / bill.vat_waiting)
        bill.before_vat -= min(net, bill.before_vat)
        if vat - waits:
            self._vat_line("output", date, e["doc"], -net, waits - vat)
        lines = [Line("4090", debit=net, unit=bill.unit), Line("2100", debit=vat - waits), Line("2110", debit=waits),
                 Line("1200", credit=net + vat, party=bill.party)]
        if e.get("item"):  # the goods come back at what they cost
            back = self.m(e["cost"])
            self.stock.receive(e["item"], e["qty"], back)
            lines += [Line(self.items.get(e["item"], "1470"), debit=back), Line("5010", credit=back, unit=bill.unit)]
        self.post(e, date, lines, f"Credit note for {bill.doc}")
        bill.net, bill.vat = bill.net - net, bill.vat - vat
        bill.open -= net + vat
        bill.vat_waiting -= waits

    def on_bad_debt(self, e: Mapping[str, Any], date: dt.date) -> None:
        bill = self.sales[str(e["doc"])]
        amount = bill.open
        self.post(e, date, [Line("5600", debit=amount - bill.vat_waiting, unit=bill.unit), Line("2110", debit=bill.vat_waiting),
                            Line("1200", credit=amount, party=bill.party)], f"Written off: {bill.doc}")
        bill.open = bill.vat_waiting = ZERO

    def on_payout(self, e: Mapping[str, Any], date: dt.date) -> None:
        """A platform sends what it holds. ``amount`` reaches the bank; the fee is on top."""
        amount, fee = self.m(e["amount"]), self.m(e.get("fee"))
        self.post(e, date, [Line("1100", debit=amount), Line("5420", debit=fee), Line("1240", credit=amount + fee)], "Platform payout")

    # ---- buying
    def on_purchase(self, e: Mapping[str, Any], date: dt.date) -> None:
        """A supplier's bill. Lines: net, account (or item and qty), vat; ``foreign_service`` is taxed by the buyer."""
        doc, unit = str(e["doc"]), str(e.get("unit", ""))
        if doc in self.purchases:
            raise ValueError(f"{doc}: this bill is already in the books")
        claims = self.registered(date) and bool(self.country["vat"].get("input_credit", True))
        self_assess = bool(e.get("foreign_service")) and self._self_assesses(date)
        at_payment = self_assess and self.country["vat"].get("service_tax_point") == "payment"
        lines, vat_all, own, net_all, waiting, net_waiting, later = [], ZERO, ZERO, ZERO, ZERO, ZERO, []
        for row in e["lines"]:
            net = self.m(row["net"])
            charged = ZERO if e.get("foreign_service") else self.m(net * self._rate({"vat": row.get("vat", "outside")}, date))
            reverse = self.m(net * self._rate({"vat": "standard"}, date)) if self_assess and not at_payment else ZERO  # else at the rate of the payment day
            if at_payment and row.get("item"):
                raise ValueError(f"{doc}: goods from abroad are taxed at the border, not as a foreign service")
            if at_payment:
                later.append({"account": str(row["account"]), "unit": unit, "net": net, "blocked": bool(row.get("blocked"))})
            lost = ZERO if claims and not row.get("blocked") else charged + reverse
            account = self.items.get(row["item"], "1470") if row.get("item") else str(row["account"])
            cost = net + lost
            if row.get("item"):
                self.stock.receive(row["item"], row["qty"], cost)
            if row.get("period"):
                self.spread.append({"from": day(row["period"][0]), "to": day(row["period"][1]), "amount": cost, "done": ZERO,
                                    "hold": "1420", "account": account, "unit": unit, "doc": doc})
                account = "1420"
            lines.append(Line(account, debit=cost, unit=unit if account[0] == "5" else ""))
            if not lost and charged:
                if row.get("service") and self.country["vat"].get("service_tax_point") == "payment":
                    waiting, net_waiting = waiting + charged, net_waiting + net
                else:
                    self._vat_line("input", date, doc, net, charged)
                    lines.append(Line("1400", debit=charged))
            if reverse:
                own += reverse
                if not lost:
                    self._vat_line("input", date, doc, net, reverse)
                    lines.append(Line("1400", debit=reverse))
            net_all += net
            vat_all += charged
        if own:
            self._vat_line("output", date, doc, net_all, own)
            lines.append(Line("2100", credit=own))
        gross = net_all + vat_all
        by_owner = e.get("paid") == "owner"
        bill = Bill(doc, e["party"], date, day(e.get("due", date)), net_all, vat_all, gross, waiting, unit, net_waiting=net_waiting, self_assessed=later)
        self.purchases[doc] = bill
        self.post(e, date, [*lines, Line("1410", debit=waiting), Line("2000", credit=gross, party=bill.party)], f"Bill from {bill.party}")
        if e.get("paid"):
            self.on_payment({"kind": "payment", "doc": doc, "by": "owner" if by_owner else e["paid"],
                             "withholding": e.get("withholding")}, date)

    def _self_assesses(self, date: dt.date) -> bool:
        who = self.country["vat"].get("reverse_charge_services", "none")
        return who == "all" or (who == "registered" and self.registered(date))

    def on_payment(self, e: Mapping[str, Any], date: dt.date) -> None:
        """We pay a supplier, and keep back the tax that the law makes the payer keep."""
        bill = self.purchases[str(e["doc"])]
        amount = self.m(e.get("amount", bill.open))
        if amount > bill.open or amount <= 0:
            raise ValueError(f"{bill.doc}: paying {amount} but {bill.open} is open")
        base = self.m(bill.net * amount / bill.gross) if bill.gross else ZERO
        kept = tax.withholding(self.country, e["withholding"], base, date, self.currency) if e.get("withholding") else ZERO
        if kept:
            self.withheld.append({"side": "by us", "date": date, "doc": bill.doc, "party": bill.party, "base": base, "tax": kept})
        ready, on = bill.release(amount / bill.open, self.m)
        if ready:
            self._vat_line("input", date, bill.doc, on, ready)
        own = []
        for row in bill.self_assessed:
            net = row["net"] if amount == bill.open else self.m(row["net"] * amount / bill.open)
            row["net"] -= net
            part = self.m(net * self._rate({"vat": "standard"}, date))  # the law of the day we pay
            claim = self.registered(date) and not row["blocked"]
            self.self_due.append({"date": date, "doc": bill.doc, "vat": part, "claim": claim})
            own += [Line("1410", debit=part) if claim else Line(row["account"], debit=part, unit=row["unit"] if row["account"][0] == "5" else ""),
                    Line("2130", credit=part)]
        self.post(e, date, [*own, Line("2000", debit=amount, party=bill.party), Line("2200", credit=kept, party=bill.party),
                            Line(self._money_account(e), credit=amount - kept),
                            Line("1400", debit=ready), Line("1410", credit=ready)], f"Paid {bill.party}")
        bill.open -= amount

    def on_self_assessed_vat_paid(self, e: Mapping[str, Any], date: dt.date) -> None:
        """Thailand, form PP.36: pay the VAT on a foreign service; the receipt is what lets a registered buyer claim it."""
        named = [row["vat"] for row in self.self_due if row["doc"] == str(e.get("for", "")) and row["date"] <= date]
        if e.get("for") and not named and (e.get("amount") is None or str(e["for"]) not in self.purchases):
            raise ValueError(f"{e['for']}: no PP.36 is due on this bill")
        amount = self.m(e["amount"]) if e.get("amount") is not None else sum(named, ZERO) if named else self.journal.balance("2130", end=date)
        if named and amount > sum(named, ZERO):
            raise ValueError(f"{e['for']}: {amount} is more than the {sum(named, ZERO)} due on this bill; leave out for to pay several bills")
        lines = [Line("2130", debit=amount), Line("1100", credit=amount)]
        claim, left = ZERO, amount
        # Only the bill that the event names (``for``), or the oldest first; blocked VAT was a cost and stays one.
        for row in [r for r in self.self_due if not e.get("for") or r["doc"] == str(e["for"])]:
            part = min(row["vat"], left)
            row["vat"], left = row["vat"] - part, left - part
            claim += part if row["claim"] else ZERO
        self.self_due = [row for row in self.self_due if row["vat"]]
        if claim:
            lines += [Line("1400", debit=claim), Line("1410", credit=claim)]
            self._vat_line("input", date, str(e.get("doc", "self-assessed VAT")), ZERO, claim)
        self.post(e, date, lines, "Self-assessed VAT paid")

    # ---- people
    def on_payroll(self, e: Mapping[str, Any], date: dt.date) -> None:
        gross, own = self.m(e["gross"]), self.m(e.get("employee_social_security"))
        kept, employer = self.m(e.get("tax")), self.m(e.get("employer_social_security"))
        account = "5020" if e.get("direct") else "5100"
        self.post(e, date, [Line(account, debit=gross, unit=str(e.get("unit", ""))), Line("5110", debit=employer),
                            Line("2210", credit=own + kept + employer), Line("1100", credit=gross - own - kept)], "Payroll")

    def on_remit(self, e: Mapping[str, Any], date: dt.date) -> None:
        """Pay the state what is held for it: withholding (2200), payroll (2210), VAT (2120) or income tax (2220)."""
        account = {"withholding": "2200", "payroll": "2210", "vat": "2120", "income-tax": "2220",
                   "income-tax-prepaid": "2220"}[e["what"]]
        amount = self.journal.balance(account, end=date) if e.get("amount") is None else self.m(e["amount"])
        ahead = sum((x["amount"] for x in self.prepaid if not x.get("used") and x["date"] <= date), ZERO)  # for a year whose tax is not booked yet
        if e["what"] == "income-tax" and amount > self.journal.balance(account, end=date) + ahead:
            raise ValueError("income-tax: more than the tax that is booked; a payment during the year is income-tax-prepaid")
        if amount < 0:
            raise ValueError(f"{e['what']}: nothing to pay, the state owes {-amount}")
        self.post(e, date, [Line(account, debit=amount), Line("1100", credit=amount)], f"Paid to the state: {e['what']}")
        if e["what"] == "income-tax-prepaid":
            self.prepaid.append({"date": date, "amount": amount})

    # ---- things
    def on_asset(self, e: Mapping[str, Any], date: dt.date) -> None:
        """Buy something that lasts. The VAT that cannot be claimed is part of its cost."""
        net = self.m(e["net"])
        vat = self.m(net * self._rate({"vat": e.get("vat", "outside")}, date))
        claims = self.registered(date) and self.country["vat"].get("input_credit", True) and not e.get("blocked")
        cost = net if claims else net + vat
        rule = {**(self.country["assets"]["classes"].get(e["class"]) or {}), **(e.get("depreciation") or {})}
        account = ASSET_ACCOUNTS[e["class"]]
        self.fixed_assets[e["id"]] = {"id": e["id"], "class": e["class"], "account": account, "cost": cost,
                                      "start": day(e.get("ready", date)), "posted": ZERO, **rule}
        if claims and vat:
            self._vat_line("input", date, e["id"], net, vat)
        self.post(e, date, [Line(account, debit=cost), Line("1400", debit=vat if claims else ZERO),
                            Line(self._money_account(e), credit=net + vat)], f"Bought {e['id']}")

    def on_dispose(self, e: Mapping[str, Any], date: dt.date) -> None:
        asset = self.fixed_assets[e["id"]]
        asset["disposed"] = date
        self._depreciate(asset, self._year_end(date), date)
        proceeds = self.m(e.get("net"))
        vat = self.m(proceeds * self._rate({"vat": e.get("vat", "standard")}, date)) if self.registered(date) else ZERO
        if vat:
            self._vat_line("output", date, e["id"], proceeds, vat)
        gain = fixed.disposal(asset["cost"], asset["posted"], proceeds)
        self.post(e, date, [Line("1100", debit=proceeds + vat), Line("1590", debit=asset["posted"]),
                            Line("5720", debit=max(-gain, ZERO)), Line("4130", credit=max(gain, ZERO)),
                            Line(asset["account"], credit=asset["cost"]), Line("2100", credit=vat)], f"Sold {e['id']}")
        asset["gone"] = True

    def on_produce(self, e: Mapping[str, Any], date: dt.date) -> None:
        """Materials, labour and overhead become finished goods at full cost."""
        lines, cost = [], ZERO
        for item, quantity in e["materials"].items():
            part = self.stock.issue(item, quantity)
            lines.append(Line(self.items.get(item, "1450"), credit=part))
            cost += part
        labour, overhead = self.m(e.get("labour")), self.m(e.get("overhead"))
        cost += labour + overhead
        self.stock.receive(e["item"], e["qty"], cost)
        self.post(e, date, [Line(self.items.get(e["item"], "1470"), debit=cost), *lines, Line("5020", credit=labour),
                            Line("5030", credit=overhead)], f"Made {e['qty']} {e['item']}")

    def on_consume(self, e: Mapping[str, Any], date: dt.date) -> None:
        """Ingredients used in the period (restaurant): out of stock and into the cost of sales."""
        for item, quantity in e["items"].items():
            cost = self.stock.issue(item, quantity)
            self.post({**e, "doc": f"{e['doc']}/{item}"}, date, [Line("5010", debit=cost, unit=str(e.get("unit", ""))),
                      Line(self.items.get(item, "1470"), credit=cost)], f"Used {item}")

    def on_stock_count(self, e: Mapping[str, Any], date: dt.date) -> None:
        for item, counted in e["counted"].items():
            cost = self.stock.count(item, counted)
            self.post({**e, "doc": f"{e['doc']}/{item}"}, date, [Line("5050", debit=cost),
                      Line(self.items.get(item, "1470"), credit=cost)], f"Count: {item} short")

    def on_write_down(self, e: Mapping[str, Any], date: dt.date) -> None:
        cost = self.stock.write_down(e["item"], e["net_realisable"])
        self.post(e, date, [Line("5050", debit=cost), Line(self.items.get(e["item"], "1470"), credit=cost)], f"Lower value of {e['item']}")

    def on_accrual(self, e: Mapping[str, Any], date: dt.date) -> None:
        amount = self.m(e["amount"])
        self.post(e, date, [Line(str(e["account"]), debit=amount, unit=str(e.get("unit", ""))), Line("2050", credit=amount)], "Cost of the period, no bill yet")

    def on_adjust(self, e: Mapping[str, Any], date: dt.date) -> None:
        """A journal entry written by a person; it must say why."""
        if not e.get("memo"):
            raise ValueError(f"{e.get('doc')}: a manual entry needs a memo")
        self.post(e, date, [Line(str(x["account"]), self.m(x.get("debit")), self.m(x.get("credit")), str(x.get("unit", "")))
                            for x in e["lines"]])

    # ---- period end
    def _year_end(self, date: dt.date) -> dt.date:
        ends = period_ends("year", date, date + dt.timedelta(days=370), self.facts.get("year_end", "12-31"))
        return ends[0]

    def _depreciate(self, asset: dict[str, Any], year_end: dt.date, date: dt.date) -> None:
        if asset.get("gone") or asset["start"] > year_end:
            return
        rows = fixed.depreciation({**asset, "cost_limit": None}, year_end, self.currency)
        charge = sum((r["charge"] for r in rows), ZERO) - asset["posted"]
        self.post({"kind": "depreciation", "id": f"{asset['id']}-{year_end}"}, date,
                  [Line("5500", debit=charge), Line("1590", credit=charge)], f"Depreciation of {asset['id']}")
        asset["posted"] += charge

    def _spread_to(self, end: dt.date) -> None:
        """Move the part that belongs to the days up to ``end`` out of deferred income and prepaid cost."""
        for row in self.spread:
            days = (row["to"] - row["from"]).days + 1
            passed = min(max((end - row["from"]).days + 1, 0), days)
            earned = row["amount"] if passed == days else self.m(row["amount"] * passed / days)
            move = earned - row["done"]
            if not move:
                continue
            income = row["hold"] == "2410"
            side = [Line(row["hold"], debit=move), Line(row["account"], credit=move, unit=row["unit"])] if income else \
                   [Line(row["account"], debit=move, unit=row["unit"]), Line(row["hold"], credit=move)]
            self.post({"kind": "spread", "id": f"{row['doc']}-{end}"}, end, side, f"Part of {row['doc']} that belongs to the time up to {end}")
            row["done"] = earned

    def settle_vat(self, until: dt.date) -> None:
        """Close each VAT period: output less input. A credit is carried to the next period."""
        size = self.facts.get("vat_period") or self.country["vat"].get("period", "month")
        start = min((e.date for e in self.journal.entries), default=until)
        # A return is a calendar month or quarter; the tax office may give other quarters. Only a yearly one follows the year.
        year_end = self.facts.get("year_end", "12-31") if size == "year" else str(self.facts.get("vat_quarter_end", "12-31"))
        for end in period_ends(size, start, until, year_end):
            if self.settled_to and end <= self.settled_to:
                continue
            output, claimed = self.journal.balance("2100", end=end), self.journal.balance("1400", end=end)
            rows = [v for v in self.vat_lines if v["date"] <= end and (not self.settled_to or v["date"] > self.settled_to)]
            brought = self.journal.balance("2120", end=end)
            self.post({"kind": "vat-return", "id": end.isoformat()}, end,
                      [Line("2100", debit=output) if output >= 0 else Line("2100", credit=-output),
                       Line("1400", credit=claimed) if claimed >= 0 else Line("1400", debit=-claimed),
                       Line("2120", credit=max(output - claimed, ZERO), debit=max(claimed - output, ZERO))], f"VAT to {end}")
            self.vat_returns.append({
                "period_end": end, "output": output, "input": claimed, "net": output - claimed, "brought": brought,
                "sales": sum((v["net"] for v in rows if v["side"] == "output"), ZERO),
                "documents_output": sum((v["vat"] for v in rows if v["side"] == "output"), ZERO),
                "documents_input": sum((v["vat"] for v in rows if v["side"] == "input"), ZERO)})
            self.settled_to = end

    def period_end(self, end: Any, *, closing_rates: Mapping[str, Any] | None = None) -> "Company":
        """Everything a year end needs before the reports: time, wear, exchange rates, VAT, income tax."""
        end = day(end)
        self._spread_to(end)
        for asset in self.fixed_assets.values():
            self._depreciate(asset, end, end)
        for bill in self.sales.values():
            if bill.open_foreign:
                rate = (closing_rates or {}).get(bill.currency)
                if rate is None:
                    raise ValueError(f"{bill.doc}: needs the {bill.currency} closing rate")
                gap = self.m(bill.open_foreign * dec(rate)) - bill.open
                self.post({"kind": "revalue", "id": f"{bill.doc}-{end}"}, end,
                          [Line("1200", debit=max(gap, ZERO), credit=max(-gap, ZERO), party=bill.party),
                           Line("5710", debit=max(-gap, ZERO)), Line("4120", credit=max(gap, ZERO))], f"{bill.doc} at the closing rate")
                bill.open += gap
        if self.registered(end):
            self.settle_vat(end)
        return self

    def tax_estimate(self, start: Any, end: Any) -> dict[str, Any]:
        """Accounting profit, what the tax law adds back, and the company tax on the rest. An estimate for the accountant."""
        result = income_statement(self.journal, start, end)
        added = [(a, v) for a, v in result["lines"] if a.type == "expense" and a.deductible == "no" and a.code != "5800"]
        over = sum((self._over_tax_limit(a, day(start), day(end)) for a in self.fixed_assets.values()), ZERO)
        if over:
            added.append((self.journal.chart["5500"], over))
        ask = [(a, v) for a, v in result["lines"] if a.type == "expense" and a.deductible in ("limited", "ask")]
        taxable = result["before_tax"] + sum((v for _, v in added), ZERO)
        company = self.facts.get("legal_form") == "company"
        amount = tax.company_tax(self.country, taxable, end, small=self.facts.get("small_company"),
                                 local_multiplier=self.facts.get("local_multiplier")) if company else None
        credit = self.journal.balance("1300", end=end)
        prepaid = sum((x["amount"] for x in self.prepaid if day(start) <= x["date"] <= day(end)), ZERO)
        return {"profit": result["before_tax"], "added_back": added, "to_check": ask, "taxable": taxable, "tax": amount,
                "withheld": credit, "prepaid": prepaid, "to_pay": None if amount is None else amount - credit - prepaid}

    def _over_tax_limit(self, asset: Mapping[str, Any], start: dt.date, end: dt.date) -> Decimal:
        """Depreciation of the year on the part of the cost that the tax law does not count (a car in Thailand)."""
        limit = dec(asset.get("tax_cost_limit"))
        if not limit or asset["cost"] <= limit or asset["start"] > end or (asset.get("disposed") or end) < start:
            return ZERO
        books, law = (sum((r["charge"] for r in fixed.depreciation({**asset, "cost_limit": top, "residual": min(dec(asset.get("residual")), top or asset["cost"])}, end, self.currency) if r["year_end"] == end), ZERO)
                      for top in (None, limit))
        return books - law

    def book_income_tax(self, start: Any, end: Any) -> dict[str, Any]:
        """Accrue the estimate of a company. A person's income tax is private and never goes into the business books."""
        estimate = self.tax_estimate(start, end)
        for row in self.prepaid:
            row["used"] = row.get("used") or row["date"] <= day(end)
        if estimate["tax"]:
            credit = min(estimate["withheld"], estimate["tax"])
            self.post({"kind": "income-tax", "id": str(day(end))}, day(end),
                      [Line("5800", debit=estimate["tax"]), Line("1300", credit=credit), Line("2220", credit=estimate["tax"] - credit)],
                      "Income tax, estimate")
        return estimate

    def close(self, end: Any) -> None:
        close_year(self.journal, end)

    # ---- control
    def checks(self, start: Any, end: Any) -> list[dict[str, Any]]:
        """Each control sum and its difference; anything but zero stops the close."""
        out = []

        def add(name: str, first: Decimal, second: Decimal) -> None:
            out.append({"name": name, "books": first, "other": second, "difference": first - second})

        journal, end = self.journal, day(end)
        tb = journal.trial_balance(end)
        add("trial balance: debit = credit", sum((d for _, d, _ in tb), ZERO), sum((c for _, _, c in tb), ZERO))
        add("assets = liabilities + equity", balance_sheet(journal, end)["difference"], ZERO)
        add("cash flow explains the cash", cash_flow(journal, start, end)["difference"], ZERO)
        add("receivables = open invoices", journal.balance("1200", end=end), sum((b.open for b in self.sales.values()), ZERO))
        add("payables = open bills", journal.balance("2000", end=end), sum((b.open for b in self.purchases.values()), ZERO))
        for account in sorted(set(self.items.values()) | {"1470"}):
            if account in journal.chart:
                value = sum((self.stock.value(i) for i in self.stock.layers if self.items.get(i, "1470") == account), ZERO)
                add(f"stock ledger {account} = stock cards", journal.balance(account, end=end), value)
        cost = sum((a["cost"] - a["posted"] for a in self.fixed_assets.values() if not a.get("gone")), ZERO)
        book = sum((journal.balance(a, end=end) for a in set(ASSET_ACCOUNTS.values()) if a in journal.chart), ZERO) - journal.balance("1590", end=end)
        add("fixed assets = asset register", book, cost)
        for row in self.vat_returns:
            add(f"VAT out {row['period_end']} = documents", row["output"], row["documents_output"])
            add(f"VAT in {row['period_end']} = documents", row["input"], row["documents_input"])
        if self.country.get("withholding"):
            add("tax withheld by us = register", sum((x.credit for e in journal.entries for x in e.lines if x.account == "2200"), ZERO),
                sum((w["tax"] for w in self.withheld if w["side"] == "by us"), ZERO))
        waiting = sum((r["amount"] - r["done"] for r in self.spread if r["hold"] == "2410"), ZERO)
        if "2410" in journal.chart:
            add("deferred revenue = contracts still running", journal.balance("2410", end=end), waiting)
        add("nothing left in suspense", journal.balance("2900", end=end), ZERO)
        add("audit trail unbroken", Decimal(len(verify(journal.entries))), ZERO)
        return out


def build(scenario: Mapping[str, Any]) -> tuple[Company, dict[str, Any]]:
    """Run a simulated company to its year end; returns it and the figures the reports use."""
    facts = scenario["company"]
    company = Company(facts, tax.profile(facts["country"]))
    start, end = day(scenario["year"][0]), day(scenario["year"][1])
    company.run(scenario["events"], end)
    company.period_end(end, closing_rates=scenario.get("closing_rates"))
    estimate = company.book_income_tax(start, end) if facts.get("legal_form") == "company" else company.tax_estimate(start, end)
    return company, {"start": start, "end": end, "estimate": estimate, "checks": company.checks(start, end)}


def full_chart_company(facts: Mapping[str, Any], country: Mapping[str, Any]) -> Company:
    """A company that may use every account: for data that comes from another system."""
    company = Company(facts, country)
    company.journal = Journal(load_chart(), company.currency)
    return company
