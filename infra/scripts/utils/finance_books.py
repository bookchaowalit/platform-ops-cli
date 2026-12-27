#!/usr/bin/env python3
"""Double-entry books built from evidence: pure functions, no network, no files.

``build(evidence, config)`` turns what the systems of record say (CRM ledger rows, platform orders and
payouts read from mail, vendor receipts) into a journal in which every entry names its source: a ledger
row, a mail id or a config entry. Nothing is estimated here. What the evidence does not explain goes to
the suspense account and to ``exceptions``; it is never guessed or dropped.

Rules
- One currency per entry. THB and USD never mix: a conversion is two entries that meet in 1290.
- Revenue is the CRM ledger, row by row (corrections signed), on the row's own date. A row the ledger
  has not marked received (the buyer paid the platform, the work is not approved) is a customer deposit.
- An order open at the end of a year is a deposit there and becomes revenue in the year the platform
  credits it, so every order is revenue in exactly one year.
- Commission is gross minus the amount the platform credited. A credit above gross is platform discount
  support (4110), not negative cost.
- A payout must equal the credited orders it covers minus the platform's published payout fee, else the
  difference is suspense and an exception.
- Money in a payment wallet (Payoneer) is listed for the owner and not carried into the next year: state what is
  there with an entry in the config.
- Vendor receipts count as cost only when the config says ``business``; ``review`` ones are listed.
- 1100 holds business money that reached the bank account. It is not the bank balance: that needs a
  statement.

Account codes follow finance-ledger-core (Thai SME chart); codes it does not have are marked ``added``.
"""

from __future__ import annotations

import datetime as dt
import re
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from statistics import median
from typing import Any, Iterable, Mapping

ZERO = Decimal("0")
CENT = Decimal("0.01")

# code: (name, Thai name, type). Types: asset, liability, equity, income, expense.
CHART: dict[str, tuple[str, str, str]] = {
    "1000": ("Cash", "เงินสด", "asset"),
    "1100": ("Bank", "เงินธุรกิจที่เข้าธนาคารแล้ว", "asset"),
    "1200": ("Accounts receivable", "ลูกหนี้การค้า", "asset"),
    "1210": ("Fastwork clearing", "เงินที่ Fastwork ถืออยู่", "asset"),  # added
    "1220": ("Upwork clearing", "เงินที่ Upwork ถืออยู่", "asset"),  # added
    "1230": ("Stripe clearing", "เงินที่ Stripe ถืออยู่", "asset"),  # added
    "1240": ("Other platform clearing", "เงินที่แพลตฟอร์มอื่นถืออยู่", "asset"),  # added
    "1290": ("Currency exchange clearing", "บัญชีพักแลกเงิน", "asset"),  # added
    "1300": ("Withholding tax receivable", "ภาษีถูกหัก ณ ที่จ่าย", "asset"),
    "1400": ("Input VAT", "ภาษีซื้อ", "asset"),
    "1500": ("Equipment", "อุปกรณ์", "asset"),
    "1590": ("Accumulated depreciation", "ค่าเสื่อมราคาสะสม", "asset"),
    "2000": ("Accounts payable", "เจ้าหนี้การค้า", "liability"),
    "2100": ("Output VAT", "ภาษีขาย", "liability"),
    "2200": ("Withholding tax payable", "ภาษีหัก ณ ที่จ่ายค้างนำส่ง", "liability"),
    "2300": ("Loans", "เงินกู้", "liability"),
    "2400": ("Customer deposits", "เงินลูกค้าที่งานยังไม่อนุมัติ", "liability"),  # added
    "2900": ("Suspense", "รายการที่ยังอธิบายไม่ได้", "liability"),  # added
    "3000": ("Owner's capital", "ทุนเจ้าของ", "equity"),
    "3010": ("Costs paid by the owner", "ค่าใช้จ่ายที่เจ้าของจ่ายจากบัตรหรือกระเป๋าตัวเอง", "equity"),  # added
    "3100": ("Retained earnings", "กำไรสะสม", "equity"),
    "3200": ("Drawings", "เงินที่เจ้าของถอน", "equity"),
    "3900": ("Opening balances", "ยอดยกมาจากปีก่อน", "equity"),  # added
    "4000": ("Service revenue", "รายได้ค่าบริการ", "income"),
    "4100": ("Other income", "รายได้อื่น", "income"),
    "4110": ("Platform discount support", "ส่วนลดที่แพลตฟอร์มออกให้", "income"),  # added
    "5000": ("Cost of services", "ต้นทุนบริการ", "expense"),
    "5100": ("Salaries", "เงินเดือน", "expense"),
    "5200": ("Rent", "ค่าเช่า", "expense"),
    "5300": ("Software and subscriptions", "ซอฟต์แวร์และค่าสมาชิก", "expense"),
    "5310": ("Cloud hosting and domains", "คลาวด์และโดเมน", "expense"),  # added
    "5320": ("AI services", "บริการ AI", "expense"),  # added
    "5400": ("Fees and commissions", "ค่าธรรมเนียม", "expense"),
    "5410": ("Platform commission", "ค่าคอมมิชชันแพลตฟอร์ม", "expense"),  # added
    "5420": ("Payout and payment fees", "ค่าโอนและค่ารับชำระเงิน", "expense"),  # added
    "5900": ("Other expenses", "ค่าใช้จ่ายอื่น", "expense"),
}
CLEARING = {"fastwork": "1210", "upwork": "1220", "stripe": "1230"}
OTHER_CLEARING = "1240"
WALLETS = ("payoneer",)  # its mails repeat money another platform sent, before it reaches a bank: listed, never posted
MONEY_STAGES = ("paid", "sale", "approved")
TOLERANCE = Decimal("0.05")
DIRECT_COSTS = ("5000", "5410", "5420")
CASH_ACCOUNTS = ("1000", "1100")
UNASSIGNED = "unassigned"
SHARED = "shared"
TREATMENTS = ("business", "review", "personal", "excluded")


def dec(value: Any) -> Decimal:
    return Decimal(str(value if value not in (None, "") else 0)).quantize(CENT, ROUND_HALF_UP)


def day(value: Any) -> dt.date | None:
    if isinstance(value, dt.date):
        return value
    return dt.date.fromisoformat(str(value)[:10]) if value else None


@dataclass(frozen=True)
class Line:
    account: str
    debit: Decimal = ZERO
    credit: Decimal = ZERO
    business: str = SHARED
    cost_centre: str = SHARED


@dataclass
class Entry:
    id: str
    date: dt.date
    currency: str
    memo: str
    source: str
    lines: list[Line]

    def __post_init__(self) -> None:
        if not self.source:
            raise ValueError(f"{self.id}: an entry needs a source")
        for line in self.lines:
            if line.account not in CHART:
                raise ValueError(f"{self.id}: unknown account {line.account}")
            if line.debit < 0 or line.credit < 0 or (line.debit and line.credit):
                raise ValueError(f"{self.id}: a line is one positive debit or credit")
        if sum(x.debit for x in self.lines) != sum(x.credit for x in self.lines):
            raise ValueError(f"{self.id}: debits and credits differ")


@dataclass
class Books:
    year: int
    as_of: dt.date
    entries: list[Entry] = field(default_factory=list)
    exceptions: list[dict[str, Any]] = field(default_factory=list)
    settled: list[dict[str, Any]] = field(default_factory=list)   # one per credited order
    held: list[dict[str, Any]] = field(default_factory=list)      # paid by the buyer, not credited yet
    payouts: list[dict[str, Any]] = field(default_factory=list)   # one per bank payout
    review: list[dict[str, Any]] = field(default_factory=list)    # receipts waiting for the owner
    excluded: list[dict[str, Any]] = field(default_factory=list)
    sales: list[dict[str, Any]] = field(default_factory=list)     # one per ledger sale of this year, corrections in
    in_transit: list[dict[str, Any]] = field(default_factory=list)  # with the platform and not in ``held``
    revenue_check: dict[str, dict[str, Decimal]] = field(default_factory=dict)
    history: "Books | None" = None  # last year's books, so that January still has a run rate and a forecast

    def post(self, entry_id: str, date: dt.date, currency: str, memo: str, source: str, lines: Iterable[Line]) -> None:
        kept = [x for x in lines if x.debit or x.credit]
        if not kept:
            return
        if any(e.id == entry_id for e in self.entries):
            raise ValueError(f"{entry_id}: posted twice")
        self.entries.append(Entry(entry_id, date, currency, memo, source, kept))

    def flag(self, kind: str, ref: str, detail: str, amount: Any = None, currency: str | None = None) -> None:
        self.exceptions.append({"kind": kind, "ref": ref, "detail": detail,
                                "amount": None if amount is None else str(dec(amount)), "currency": currency})


def signed(account: str, amount: Decimal, business: str, centre: str, *, debit: bool) -> Line:
    """A line for a signed amount: a negative one lands on the other side."""
    side = debit if amount >= 0 else not debit
    return Line(account, abs(amount) if side else ZERO, ZERO if side else abs(amount), business, centre)


# ---------------------------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------------------------
def check_config(config: Mapping[str, Any]) -> list[str]:
    """Problems that would make the books wrong; an empty list means usable."""
    problems = []
    businesses = [str(b.get("id")) for b in config.get("businesses") or []]
    if not businesses or len(set(businesses)) != len(businesses):
        problems.append("businesses: needs unique ids")
    centres = {str(c.get("id")): c for c in config.get("cost_centres") or []}
    for centre_id, centre in centres.items():
        if centre.get("business") and centre["business"] not in businesses:
            problems.append(f"cost centre {centre_id}: unknown business {centre['business']}")
    for rule in config.get("business_rules") or []:
        if rule.get("business") not in businesses:
            problems.append(f"business rule {rule.get('match')!r}: unknown business {rule.get('business')}")
        try:
            re.compile(str(rule.get("match") or ""))
        except re.error:
            problems.append(f"business rule {rule.get('match')!r}: bad pattern")
    for vendor in config.get("vendors") or []:
        name = vendor.get("id")
        if vendor.get("treatment") not in TREATMENTS:
            problems.append(f"vendor {name}: treatment must be one of {', '.join(TREATMENTS)}")
        if vendor.get("treatment") == "business" and CHART.get(str(vendor.get("account")), ("", "", ""))[2] != "expense":
            problems.append(f"vendor {name}: needs an expense account")
        if vendor.get("cost_centre") and vendor["cost_centre"] not in centres:
            problems.append(f"vendor {name}: unknown cost centre {vendor['cost_centre']}")
    return problems


def check_links(config: Mapping[str, Any], *, streams: set[str] | None = None, products: set[str] | None = None,
                offers: set[str] | None = None) -> list[str]:
    """Business links that point at nothing in the income stream, product or offer registry (None = not checked)."""
    problems = []
    for business in config.get("businesses") or []:
        for key, known in (("streams", streams), ("products", products), ("offers", offers)):
            for value in business.get(key) or []:
                if known is not None and value not in known:
                    problems.append(f"business {business['id']}: {key} {value!r} is not in its registry")
    return problems


def business_of(text: str, config: Mapping[str, Any]) -> str:
    for rule in config.get("business_rules") or []:
        if re.search(str(rule["match"]), text, re.IGNORECASE):
            return str(rule["business"])
    return UNASSIGNED


def centre_for(business: str, config: Mapping[str, Any]) -> str:
    for centre in config.get("cost_centres") or []:
        if centre.get("business") == business:
            return str(centre["id"])
    return SHARED


# ---------------------------------------------------------------------------------------------
# Journal
# ---------------------------------------------------------------------------------------------
def _root(row: Mapping[str, Any], by_id: Mapping[int, Mapping[str, Any]]) -> Mapping[str, Any]:
    seen = set()
    while row.get("adjusts_revenue_id") and row["adjusts_revenue_id"] in by_id and row["id"] not in seen:
        seen.add(row["id"])
        row = by_id[row["adjusts_revenue_id"]]
    return row


def _row_text(root: Mapping[str, Any]) -> str:
    return f"{root.get('source_name') or ''} {root.get('description') or ''} {root.get('notes') or ''}"


def _row_effect(row_id: int, rows: Mapping[int, Mapping[str, Any]], config: Mapping[str, Any]) -> tuple[str, Decimal]:
    """What a ledger row decides for the order matched to it: the business and the price, corrections in."""
    root = _root(rows[row_id], rows)
    total = sum((dec(r["amount"]) for r in rows.values() if _root(r, rows)["id"] == root["id"]), ZERO)
    return business_of(_row_text(root), config), total


def _payout_fee(rules: Mapping[str, Any], total: Decimal, date: dt.date) -> Decimal:
    if not rules or date < day(rules["from"]):
        return ZERO
    return min(dec(total * Decimal(str(rules["rate"]))), dec(rules["cap"]))


def _payout_shares(group: list[Mapping[str, Any]], amount: Decimal, sold: Mapping[int, Mapping[str, Any]]
                   ) -> dict[str, Decimal]:
    """What a payout paid for each order whose own credit no mail names: the rest of it, by the price the
    ledger has, else the one in the mail."""
    named = sum((dec(o["net"]) for o in group if o.get("net") is not None), ZERO)
    open_orders = [o for o in group if o.get("net") is None]
    rest = amount - named
    booked = [sold.get(int(o["ledger_row"] or 0), {}).get("gross", ZERO) for o in open_orders]
    prices = [b if b > 0 else dec(o.get("gross")) for b, o in zip(booked, open_orders)]  # a sale refunded later is 0
    if not open_orders or rest <= 0 or (len(open_orders) > 1 and not all(prices)):
        return {}
    out, left = {}, rest
    for index, order in enumerate(open_orders):
        last = index == len(open_orders) - 1
        out[order["uid"]] = left if last else dec(rest * prices[index] / sum(prices))
        left -= out[order["uid"]]
    return out


def _settled_on(order: Mapping[str, Any], payouts: Mapping[str, Mapping[str, Any]]) -> dt.date | None:
    """The day the platform credited an order: its approval when the mail names the credit, else its payout."""
    stages = order.get("stages") or {}
    if order.get("net") is not None and stages.get("approved"):
        return day(stages["approved"])
    return day((payouts.get(order.get("payout_id")) or {}).get("date")) or day(stages.get("payout"))


@dataclass
class _Run:
    """What the steps of ``build`` share: the books being made and the evidence, indexed once."""
    books: Books
    evidence: Mapping[str, Any]
    config: Mapping[str, Any]
    first: dt.date
    rows: dict[int, Mapping[str, Any]]
    orders: list[Mapping[str, Any]]
    order_of_row: dict[int, Mapping[str, Any]]
    payouts: dict[str, Mapping[str, Any]]
    row_info: dict[int, dict[str, Any]] = field(default_factory=dict)  # per ledger sale: price, business, clearing
    corrected: set[str] = field(default_factory=set)
    by_payout: dict[str, list[Mapping[str, Any]]] = field(default_factory=lambda: defaultdict(list))
    credited: dict[str, tuple[Decimal, str, str, str]] = field(default_factory=dict)  # uid -> amount, business, centre, clearing

    def inside(self, value: dt.date | None) -> bool:
        return value is not None and self.first <= value <= self.books.as_of and value.year == self.books.year


@dataclass
class _Sale:
    """One ledger row of this year (or last year's, carried in), with what the books need to post it."""
    row_id: int
    row: Mapping[str, Any]
    root: Mapping[str, Any]
    order: Mapping[str, Any] | None
    settled: dt.date | None
    date: dt.date
    past: bool
    carried: bool
    business: str
    centre: str
    currency: str
    platform: str | None
    clearing: str
    amount: Decimal
    received: bool


def _carried_in(run: _Run, date: dt.date, order: Mapping[str, Any] | None,
                settled: dt.date | None, past: bool) -> bool:
    """Paid last year and not credited before this one: it comes in as a deposit. A mail of last year must show
    the money, else last year's books had no order to hold back and counted the row as revenue."""
    stages = (order or {}).get("stages") or {}
    return bool(past and any(stages.get(s) and day(stages[s]) < run.first for s in MONEY_STAGES)
                and date <= run.books.as_of and (settled is None or settled >= run.first))


def _read_sale(run: _Run, row_id: int, row: Mapping[str, Any]) -> _Sale | None:
    """The ledger row as a sale of this year, or None when the year's books do not hold it."""
    date = day(row["revenue_date"])
    root = _root(row, run.rows)
    order = run.order_of_row.get(int(root["id"]))
    settled = _settled_on(order, run.payouts) if order else None
    past = day(root["revenue_date"]) < run.first
    carried = _carried_in(run, date, order, settled, past)
    if not carried and not run.inside(date):
        return None
    date = max(date, run.first)
    text = _row_text(root)
    business = business_of(text, run.config)
    currency = str(row.get("currency") or "THB")
    platform = (order or {}).get("platform") or next((p for p in CLEARING if p in text.lower()), None)
    # The ledger says what is received today. In a closed year an order credited later was still open.
    received = bool(root.get("received")) and not (run.evidence.get("closed") and order and settled is None)
    return _Sale(row_id, row, root, order, settled, date, past, carried, business, centre_for(business, run.config),
                 currency, platform, CLEARING.get(platform, OTHER_CLEARING) if platform else "1200",
                 dec(row["amount"]), received)


def _post_earlier_year_correction(run: _Run, sale: _Sale) -> None:
    """The sale and its commission are in last year's books, so what the platform credited does not change:
    a corrected price corrects the commission. With no order to show that, it waits in suspense.
    When the buyer's mail named the price, last year's commission was already right and the wrong price
    sat in last year's suspense: the correction clears that, through the opening balance."""
    order, books = sale.order, run.books
    priced = bool(order and order.get("gross") is not None and not order.get("gross_guessed"))
    other = "3900" if priced else "5410" if order else "2900"
    if priced and order["uid"] not in run.corrected:
        run.corrected.add(order["uid"])
        gap = dec(order["gross"]) - _row_effect(sale.row_id, run.rows, run.config)[1]
        if abs(gap) > TOLERANCE:
            books.flag("gross_difference", order["uid"], f"mail says {dec(order['gross'])}, the corrected ledger differs",
                       gap, sale.currency)
    if not order:
        books.flag("old_correction", f"ledger:{sale.row_id}", "corrects a sale of an earlier year, no order found",
                   sale.amount, sale.currency)
    books.post(f"sale:{sale.row_id}", sale.date, sale.currency, "correction of an earlier year", f"crm-ledger:{sale.row_id}",
               [signed(other, sale.amount, sale.business, sale.centre, debit=True),
                signed("4000", sale.amount, sale.business, sale.centre, debit=False)])


def _post_sale(run: _Run, sale: _Sale) -> None:
    """The entries of one ledger row: the sale, or the deposit of last year and its approval this year."""
    books, amount = run.books, sale.amount
    business, centre, clearing, source = sale.business, sale.centre, sale.clearing, f"crm-ledger:{sale.row_id}"
    if sale.carried:
        books.post(f"carry:{sale.row_id}", sale.date, sale.currency, "paid by the buyer last year, not approved then",
                   source, [signed(clearing, amount, business, centre, debit=True),
                            signed("2400", amount, business, centre, debit=False)])
        if sale.received:
            books.post(f"sale:{sale.row_id}", max(sale.settled or sale.date, sale.date), sale.currency, "approved this year",
                       source, [signed("2400", amount, business, centre, debit=True),
                                signed("4000", amount, business, centre, debit=False)])
    else:
        books.post(f"sale:{sale.row_id}", sale.date, sale.currency, "revenue correction" if sale.row is not sale.root else
                   "sale" if sale.received else "paid by the buyer, not approved", source,
                   [signed(clearing, amount, business, centre, debit=True),
                    signed("4000" if sale.received else "2400", amount, business, centre, debit=False)])


def _post_revenue_row(run: _Run, totals: dict[str, dict[str, Decimal]], row_id: int, row: Mapping[str, Any]) -> None:
    sale = _read_sale(run, row_id, row)
    if sale is None:
        return
    if sale.business == UNASSIGNED:
        run.books.flag("unassigned_business", f"ledger:{row_id}", "no business rule matches this ledger row",
                       sale.amount, sale.currency)
    totals[sale.currency]["ledger"] += sale.amount
    totals[sale.currency]["revenue" if sale.received else "deposits"] += sale.amount
    if sale.past and not sale.carried and sale.received and sale.platform:
        _post_earlier_year_correction(run, sale)
        return
    root = sale.root
    info = run.row_info.setdefault(int(root["id"]), {
        "row": int(root["id"]), "gross": ZERO, "business": sale.business, "centre": sale.centre,
        "clearing": sale.clearing, "currency": sale.currency, "received": sale.received,
        "client_id": root.get("client_id"), "date": day(root["revenue_date"])})
    info["gross"] += sale.amount
    _post_sale(run, sale)


def _post_revenue(run: _Run) -> None:
    """Step 1. Revenue, one entry per ledger row."""
    totals: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(lambda: ZERO))
    for row_id, row in sorted(run.rows.items()):
        _post_revenue_row(run, totals, row_id, row)
    run.books.revenue_check = {c: dict(v) for c, v in totals.items()}
    run.books.sales = [info for _, info in sorted(run.row_info.items())]
    for gap in run.evidence.get("parser_gaps") or []:
        run.books.flag("unread_mail", f"{gap.get('platform')} {gap.get('date')}", "a platform mail the parser cannot read")


def _ledger_gross(run: _Run, order: Mapping[str, Any], info: dict[str, Any] | None) -> Decimal | None:
    """The price in the buyer's payment mail against the ledger; an amount taken from an offer proves nothing."""
    gross = info["gross"] if info else None
    if info and order.get("gross") is not None and not order.get("gross_guessed"):
        gross = dec(order["gross"])
        if abs(gross - info["gross"]) > TOLERANCE:
            run.books.flag("gross_difference", order["uid"], f"mail says {gross}, ledger says {info['gross']}",
                           gross - info["gross"], info["currency"])
        else:
            gross = info["gross"]
    return gross


def _flag_contested_match(run: _Run, order: Mapping[str, Any], info: dict[str, Any] | None, gross: Decimal | None) -> None:
    """Several ledger rows fit: worth a look only when another choice would change a business or an amount."""
    rows, config = run.rows, run.config
    rivals = {_row_effect(int(r), rows, config) for r in order.get("rivals") or [] if int(r) in rows}
    if info and gross == info["gross"] and order.get("gross") is not None and not order.get("gross_guessed"):
        rivals = {r for r in rivals if abs(r[1] - gross) <= TOLERANCE}  # the mail's own price rules the others out
    if info and len(rivals | {_row_effect(int(order["ledger_row"]), rows, config)}) > 1:
        run.books.flag("contested_match", order["uid"], f"more than one ledger row fits, taken: {order['ledger_row']}",
                       info["gross"], info["currency"])


def _note_uncredited_order(run: _Run, order: Mapping[str, Any], info: dict[str, Any] | None, paid_out: dt.date | None) -> None:
    """An order no mail says was credited: held by the platform, in transit, or paid by the buyer with no ledger row."""
    books, stages = run.books, order.get("stages") or {}
    if info and not info["received"]:
        books.held.append({"uid": order["uid"], "ref": order.get("ref"), "platform": order["platform"],
                           "row": order["ledger_row"], "business": info["business"], "paid": day(stages.get("paid")),
                           "gross": info["gross"], "currency": info["currency"], "client_id": info["client_id"],
                           "days": (books.as_of - (day(stages.get("paid")) or info["date"])).days})
    elif info:
        books.flag("fee_unknown", order["uid"], "received in the ledger, but no mail says what was credited",
                   info["gross"], info["currency"])
        books.in_transit.append({"uid": order["uid"], "amount": info["gross"], "currency": info["currency"]})
    elif not order.get("ledger_row") and not (paid_out and paid_out < run.first):
        seen = min((day(stages[s]) for s in MONEY_STAGES if stages.get(s)), default=None)
        if seen is None or seen > books.as_of:
            return
        amount, currency = order.get("gross"), str(order["currency"])
        books.flag("unbooked_order", order["uid"], "paid by the buyer, no ledger row", amount, currency)
        if amount is not None:
            business = business_of(str(order.get("work") or ""), run.config)
            centre = centre_for(business, run.config)
            mail = order.get("money_mail") or order.get("approved_mail")
            books.post(f"unbooked:{order['uid']}", max(seen, run.first), currency, "paid by the buyer, no ledger row",
                       f"mail:{mail}" if mail else f"order:{order['uid']}",
                       [Line(CLEARING.get(order["platform"], OTHER_CLEARING), dec(amount), ZERO, business, centre),
                        Line("2900", ZERO, dec(amount), business, centre)])
            books.in_transit.append({"uid": order["uid"], "amount": dec(amount), "currency": currency})


def _post_credit_on_ledger_sale(run: _Run, order: Mapping[str, Any], info: dict[str, Any], gross: Decimal, net: Decimal,
                                settled_on: dt.date, source: str, clearing: str) -> None:
    """The platform credited an order the ledger has: commission (or support above the price) against the clearing."""
    books, currency = run.books, str(order["currency"])
    business, centre = info["business"], info["centre"]
    fee, short = gross - net, gross - info["gross"]  # short: the part of the price the ledger does not have
    if not info["received"]:
        books.flag("ledger_not_received", order["uid"], "credited by the platform, still open in the ledger",
                   net, currency)
    kind, memo = (("commission", "platform commission") if fee >= 0 else
                  ("support", "credited above what the buyer paid"))
    books.post(f"{kind}:{order['uid']}", max(settled_on, run.first), currency, memo, source,
               [signed("5410" if fee >= 0 else "4110", fee, business, centre, debit=True),
                signed(clearing, fee - short, business, centre, debit=False),
                signed("2900", short, business, centre, debit=False)])
    books.settled.append({"uid": order["uid"], "row": order["ledger_row"], "business": business, "date": settled_on,
                          "paid": info["date"], "gross": info["gross"], "net": net, "fee": fee, "unexplained": -short,
                          "currency": currency, "received": info["received"],
                          "client_id": info["client_id"], "payout_id": order.get("payout_id")})


def _post_credit_without_ledger_sale(run: _Run, order: Mapping[str, Any], openings: Mapping[str, Any], net: Decimal,
                                     settled_on: dt.date, source: str, clearing: str) -> tuple[str, str]:
    """The platform credited an order no ledger row explains: an opening balance, or suspense. Returns business, centre."""
    books, currency = run.books, str(order["currency"])
    business = business_of(str(order.get("work") or ""), run.config)
    centre = centre_for(business, run.config)
    opening = openings.get(str(order.get("ref"))) or openings.get(str(order["uid"]))
    # A ledger row of last year on an order first seen this year is another sale of the same name: no opening.
    if opening or settled_on < run.first:
        books.post(f"opening:{order['uid']}", run.first, currency, "earned in an earlier year, still with the platform",
                   str((opening or {}).get("source") or source),
                   [Line(clearing, debit=net, business=business, cost_centre=centre),
                    Line("3900", credit=net, business=business, cost_centre=centre)])
    else:
        books.flag("unbooked_income", order["uid"], "money credited by the platform with no ledger row", net, currency)
        books.post(f"unbooked:{order['uid']}", settled_on, currency, "credited, no ledger row", source,
                   [Line(clearing, debit=net, business=business, cost_centre=centre),
                    Line("2900", credit=net, business=business, cost_centre=centre)])
    return business, centre


def _credit_order(run: _Run, order: Mapping[str, Any], share: Mapping[str, Decimal], openings: Mapping[str, Any]) -> None:
    """What the platform credited for one order."""
    books, payouts = run.books, run.payouts
    stages = order.get("stages") or {}
    info = run.row_info.get(int(order["ledger_row"])) if order.get("ledger_row") else None
    payout = payouts.get(order.get("payout_id"))
    net = order["net"] if order.get("net") is not None else share.get(order["uid"])
    settled_on = _settled_on(order, payouts)
    paid_out = day((payout or {}).get("date")) or day(stages.get("payout"))
    gross = _ledger_gross(run, order, info)
    _flag_contested_match(run, order, info, gross)
    if net is None or settled_on is None:
        _note_uncredited_order(run, order, info, paid_out)
        return
    if settled_on > books.as_of or (settled_on < run.first and paid_out and paid_out < run.first):
        return
    net = dec(net)
    clearing = CLEARING.get(order["platform"], OTHER_CLEARING)
    source = f"mail:{order.get('approved_mail') or order.get('payout_id')}"
    if info:
        _post_credit_on_ledger_sale(run, order, info, gross, net, settled_on, source, clearing)
        business, centre = info["business"], info["centre"]
    else:
        business, centre = _post_credit_without_ledger_sale(run, order, openings, net, settled_on, source, clearing)
    run.credited[order["uid"]] = (net, business, centre, clearing)


def _post_orders(run: _Run) -> None:
    """Step 2. What the platform credited per order: commission, or an opening balance, or something unbooked."""
    for order in run.orders:
        if order.get("payout_id"):
            run.by_payout[order["payout_id"]].append(order)
    share = {uid: value for mail_id, group in run.by_payout.items() if mail_id in run.payouts
             for uid, value in _payout_shares(group, dec(run.payouts[mail_id]["amount"]), run.row_info).items()}
    openings = {str(o["order"]): o for o in run.config.get("opening_orders") or []}
    for order in sorted(run.orders, key=lambda o: str(o["uid"])):
        _credit_order(run, order, share, openings)


def _payout_lines(run: _Run, payout: Mapping[str, Any], covered: list[tuple[Decimal, str, str, str]], target: str,
                  date: dt.date) -> tuple[list[Line], Decimal, bool]:
    """The lines of a payout: the money in, the clearing account out per order, the fee checked against the rule.
    Returns the lines, the fee and whether the orders and the fee explain the payout."""
    books = run.books
    amount, currency = dec(payout["amount"]), str(payout["currency"])
    clearing = CLEARING.get(payout["platform"], OTHER_CLEARING)
    lines = [Line(target, debit=amount)]
    if not covered:
        books.flag("unmatched_payout", f"mail:{payout['mail_id']}", "a payout no order explains", amount, currency)
        lines.append(Line("2900", credit=amount))
        return lines, ZERO, False
    total = sum((c[0] for c in covered), ZERO)
    expected = _payout_fee((run.config.get("payout_fees") or {}).get(payout["platform"]) or {}, total, date)
    gap = total - amount
    clean = abs(gap - expected) <= TOLERANCE
    fee = ZERO
    if clean:
        fee = gap  # a cent below zero is rounding, and lands on the credit side
    else:
        books.flag("payout_difference", f"mail:{payout['mail_id']}",
                   f"orders {total}, paid out {amount}, expected fee {expected}", gap, currency)
        lines.append(signed("2900", gap, SHARED, SHARED, debit=True))
    left = fee
    for index, (net, business, centre, _) in enumerate(covered):
        part = left if index == len(covered) - 1 else dec(fee * net / total) if total else ZERO
        left -= part
        lines.append(signed("5420", part, business, centre, debit=True))
        lines.append(Line(clearing, credit=net, business=business, cost_centre=centre))
    return lines, fee, clean


def _post_payout(run: _Run, payout: Mapping[str, Any], exchanges: Mapping[str, Mapping[str, Any]]) -> None:
    books = run.books
    date = day(payout["date"])
    if not run.inside(date):
        return
    amount, currency = dec(payout["amount"]), str(payout["currency"])
    group = run.by_payout.get(payout["mail_id"], [])
    covered = [run.credited[o["uid"]] for o in group if o["uid"] in run.credited]
    total = sum((c[0] for c in covered), ZERO)
    exchange = exchanges.get(payout["mail_id"])
    source = f"mail:{payout['mail_id']}"
    if payout["platform"] in WALLETS:
        books.flag("wallet_mail", source, "money moved in a payment wallet, not posted", amount, currency)
        return
    in_wallet = bool(payout.get("to_wallet"))
    if in_wallet:
        books.flag("wallet_mail", source, "paid out to a payment wallet, not to the bank", amount, currency)
        books.in_transit.append({"uid": source, "amount": amount, "currency": currency})
    target = OTHER_CLEARING if in_wallet else "1290" if exchange else "1100"
    lines, fee, clean = _payout_lines(run, payout, covered, target, date)
    books.post(f"payout:{payout['mail_id']}", date, currency, "platform payout", source, lines)
    if exchange and not in_wallet:
        got = dec(exchange["to_amount"])
        books.post(f"exchange:{payout['mail_id']}", date, str(exchange["to_currency"]), "received after conversion",
                   source, [Line("1100", debit=got), Line("1290", credit=got)])
    books.payouts.append({"mail_id": payout["mail_id"], "platform": payout["platform"], "date": date, "amount": amount,
                          "currency": currency, "orders": [o["uid"] for o in group],
                          "credited": total, "fee": fee, "bank_amount": ZERO if in_wallet else dec(exchange["to_amount"]) if exchange else amount,
                          "bank_currency": str(exchange["to_currency"]) if exchange else currency,
                          "matched": clean})


def _post_payouts(run: _Run) -> None:
    """Step 3. Payouts: the clearing account against the bank, fee checked against the published rule."""
    books = run.books
    exchanges = {x["mail_id"]: x for x in run.evidence.get("exchanges") or []}
    for payout in sorted(run.payouts.values(), key=lambda p: (str(p["date"]), p["mail_id"])):
        _post_payout(run, payout, exchanges)
    sent = {p["mail_id"] for p in books.payouts}
    payout_of = {o["uid"]: o.get("payout_id") for o in run.orders}
    currency_of = {o["uid"]: str(o["currency"]) for o in run.orders}
    books.in_transit += [{"uid": uid, "amount": item[0], "currency": currency_of[uid]} for uid, item in run.credited.items()
                         if payout_of[uid] not in sent]


def _post_receipt(run: _Run, receipt: Mapping[str, Any], vendors: Mapping[str, Mapping[str, Any]],
                  skip: Mapping[str, Mapping[str, Any]]) -> None:
    books = run.books
    date = day(receipt["date"])
    if not run.inside(date):
        return
    if receipt["mail_id"] in skip:
        books.excluded.append({**receipt, "reason": skip[receipt["mail_id"]].get("reason")})
        return
    vendor = vendors.get(str(receipt["vendor"]))
    if vendor is None:
        books.flag("unknown_vendor", f"mail:{receipt['mail_id']}", f"{receipt['vendor']}: not in the config",
                   receipt.get("amount"), receipt.get("currency"))
        return
    if receipt.get("amount") is None:
        books.flag("receipt_without_amount", f"mail:{receipt['mail_id']}", f"{vendor['id']}: no amount in the mail")
        return
    amount, currency = dec(receipt["amount"]), str(receipt["currency"])
    if amount < 0:
        books.flag("receipt_without_amount", f"mail:{receipt['mail_id']}", f"{vendor['id']}: a negative amount", amount, currency)
        return
    if not amount:
        return
    if vendor["treatment"] != "business":
        if vendor["treatment"] == "review":
            books.review.append({**receipt, "amount": amount})
        return
    centre = str(vendor.get("cost_centre") or SHARED)
    business = next((str(c.get("business") or SHARED) for c in run.config.get("cost_centres") or [] if c["id"] == centre), SHARED)
    books.post(f"cost:{receipt['mail_id']}", date, currency, str(vendor.get("name") or vendor["id"]),
               f"mail:{receipt['mail_id']}",
               [Line(str(vendor["account"]), debit=amount, business=business, cost_centre=centre),
                Line("3010", credit=amount, business=business, cost_centre=centre)])


def _post_receipts(run: _Run) -> None:
    """Step 4. Vendor receipts."""
    vendors = {str(v["id"]): v for v in run.config.get("vendors") or []}
    skip = {str(x["mail"]): x for x in run.config.get("excluded_mails") or []}
    for receipt in sorted(run.evidence.get("receipts") or [], key=lambda r: (str(r["date"]), r["mail_id"])):
        _post_receipt(run, receipt, vendors, skip)


def _post_manual_entries(run: _Run) -> None:
    """Step 5. Entries the owner's config states with a source of their own."""
    for item in run.config.get("entries") or []:
        if run.inside(day(item["date"])):
            run.books.post(f"manual:{item['id']}", day(item["date"]), str(item["currency"]), str(item["memo"]), str(item["source"]),
                           [Line(str(x["account"]), dec(x.get("debit")), dec(x.get("credit")), str(x.get("business") or SHARED),
                                 str(x.get("cost_centre") or SHARED)) for x in item["lines"]])


def _list_loose_sales(run: _Run) -> None:
    """Step 6. Ledger sales of a platform that no mail shows. What the owner's entries do not explain is listed."""
    books = run.books
    loose = [info for info in books.sales if info["row"] not in run.order_of_row and info["clearing"] != "1200"]
    stated: dict[tuple[str, str], Decimal] = defaultdict(lambda: ZERO)
    for entry in books.entries:
        if entry.id.startswith("manual:"):
            for line in entry.lines:
                if line.account in (*CLEARING.values(), OTHER_CLEARING):
                    stated[(line.account, entry.currency)] += line.debit - line.credit
    books.in_transit += [{"uid": f"entries:{account}", "amount": value, "currency": currency}
                         for (account, currency), value in sorted(stated.items()) if value]
    for info in loose:
        books.in_transit.append({"uid": f"ledger:{info['row']}", "amount": info["gross"], "currency": info["currency"]})
        same = sum((x["gross"] for x in loose if (x["clearing"], x["currency"]) == (info["clearing"], info["currency"])), ZERO)
        if same + stated[(info["clearing"], info["currency"])]:
            books.flag("no_platform_mail", f"ledger:{info['row']}", "in the ledger, but no platform mail shows it",
                       info["gross"], info["currency"])


def build(evidence: Mapping[str, Any], config: Mapping[str, Any]) -> Books:
    problems = check_config(config)
    if problems:
        raise ValueError("; ".join(problems))
    books = Books(int(evidence["year"]), day(evidence["as_of"]))
    rows = {int(r["id"]): r for r in evidence.get("ledger") or []}
    orders = list(evidence.get("orders") or [])
    run = _Run(books, evidence, config, dt.date(books.year, 1, 1), rows, orders,
               {int(o["ledger_row"]): o for o in orders if o.get("ledger_row")},
               {p["mail_id"]: p for p in evidence.get("payouts") or []})
    _post_revenue(run)
    _post_orders(run)
    _post_payouts(run)
    _post_receipts(run)
    _post_manual_entries(run)
    _list_loose_sales(run)
    books.entries.sort(key=lambda e: (e.date, e.id))
    return books


# ---------------------------------------------------------------------------------------------
# Statements
# ---------------------------------------------------------------------------------------------
def currencies(books: Books) -> list[str]:
    return sorted({e.currency for e in books.entries}, key=lambda c: (c != "THB", c))


def balances(books: Books, currency: str, *, until: dt.date | None = None) -> dict[str, Decimal]:
    """Debit minus credit per account."""
    out: dict[str, Decimal] = defaultdict(lambda: ZERO)
    for entry in books.entries:
        if entry.currency == currency and (until is None or entry.date <= until):
            for line in entry.lines:
                out[line.account] += line.debit - line.credit
    return {code: out[code] for code in sorted(out)}


def income_statement(books: Books, currency: str, *, business: str | None = None, month: str | None = None
                     ) -> dict[str, Any]:
    accounts: dict[str, Decimal] = defaultdict(lambda: ZERO)
    for entry in books.entries:
        if entry.currency != currency or (month and entry.date.isoformat()[:7] != month):
            continue
        for line in entry.lines:
            kind = CHART[line.account][2]
            if kind in ("income", "expense") and (business is None or line.business == business):
                accounts[line.account] += (line.credit - line.debit) if kind == "income" else (line.debit - line.credit)
    income = sum((v for k, v in accounts.items() if CHART[k][2] == "income"), ZERO)
    direct = sum((v for k, v in accounts.items() if k in DIRECT_COSTS), ZERO)
    overhead = sum((v for k, v in accounts.items() if CHART[k][2] == "expense" and k not in DIRECT_COSTS), ZERO)
    return {"income": income, "direct_costs": direct, "gross_profit": income - direct, "overhead": overhead,
            "profit": income - direct - overhead, "accounts": dict(sorted(accounts.items()))}


def balance_sheet(books: Books, currency: str) -> dict[str, Any]:
    out: dict[str, Any] = {"asset": {}, "liability": {}, "equity": {}}
    profit = ZERO
    for code, value in balances(books, currency).items():
        kind = CHART[code][2]
        if kind == "asset":
            out["asset"][code] = value
        elif kind in ("liability", "equity"):
            out[kind][code] = -value
        else:
            profit -= value
    out["profit"] = profit
    out["assets"] = sum(out["asset"].values(), ZERO)
    out["liabilities"] = sum(out["liability"].values(), ZERO)
    out["equity_total"] = sum(out["equity"].values(), ZERO) + profit
    out["balanced"] = out["assets"] == out["liabilities"] + out["equity_total"]
    return out


def cash_flow(books: Books, currency: str) -> dict[str, dict[str, Decimal]]:
    """Per month: business money into the bank, and business costs the owner paid outside it."""
    out: dict[str, dict[str, Decimal]] = defaultdict(lambda: {"bank_in": ZERO, "bank_out": ZERO, "owner_paid": ZERO})
    for entry in books.entries:
        if entry.currency != currency:
            continue
        month = out[entry.date.isoformat()[:7]]
        moved = sum((x.debit - x.credit for x in entry.lines if x.account in CASH_ACCOUNTS), ZERO)
        month["bank_in" if moved > 0 else "bank_out"] += abs(moved)  # bank to cash box is no movement
        for line in entry.lines:
            if line.account == "3010":
                month["owner_paid"] += line.credit - line.debit
    return dict(sorted(out.items()))


def add_months(date: dt.date, months: int) -> dt.date:
    index = date.year * 12 + date.month - 1 + months
    return dt.date(index // 12, index % 12 + 1, 1)


def _with_history(books: Books, name: str) -> list[Any]:
    return [*(getattr(books.history, name) if books.history else []), *getattr(books, name)]


def cost_run_rate(books: Books, months: int = 3) -> dict[tuple[str, str], Decimal]:
    """Average monthly overhead per (account, currency) over the last ``months`` calendar months, this one included."""
    start = add_months(books.as_of, 1 - months)
    out: dict[tuple[str, str], Decimal] = defaultdict(lambda: ZERO)
    for entry in _with_history(books, "entries"):
        if entry.date >= start:
            for line in entry.lines:
                if CHART[line.account][2] == "expense" and line.account not in DIRECT_COSTS:
                    out[(line.account, entry.currency)] += line.debit - line.credit
    return {key: dec(value / months) for key, value in sorted(out.items())}


def forecast(books: Books, months: int = 6, currency: str = "THB") -> dict[str, Any]:
    """Money expected into the bank, from evidence only.

    ``held`` is already paid by buyers and waits at the platform; its range uses the lowest and highest share
    of gross that reached the bank in the last six settled orders. ``repeat`` assumes a client who paid in
    each of the last three months keeps paying at the median of what reached the bank for the last three
    settled orders. The first is money that exists, the second is an assumption and is kept apart.
    """
    done = [s for s in sorted(_with_history(books, "settled"), key=lambda s: s["date"]) if s["currency"] == currency and s["gross"] > 0]
    fees = {p["mail_id"]: (p["fee"] / p["credited"] if p["credited"] else ZERO)
            for p in _with_history(books, "payouts")}
    bank = [(s, s["net"] * (1 - fees.get(s["payout_id"], ZERO))) for s in done]
    shares = [min(amount / s["gross"], Decimal(1)) for s, amount in bank[-6:]]
    lags = [(s["date"] - s["paid"]).days for s, _ in bank[-6:]]
    lag = int(median(lags)) + 4 if lags else 30
    held = []
    for item in books.held:
        if item["currency"] == currency and shares:
            due = max((item["paid"] or books.as_of) + dt.timedelta(days=lag), books.as_of)
            held.append({"uid": item["uid"], "gross": item["gross"], "low": dec(item["gross"] * min(shares)),
                         "high": dec(item["gross"] * max(shares)), "month": due.isoformat()[:7]})
    recent = {add_months(books.as_of, -k).isoformat()[:7] for k in range(3)}
    paid_months: dict[Any, set[str]] = defaultdict(set)
    for item in [*done, *books.held]:
        if item["client_id"] is not None and item["paid"]:
            paid_months[item["client_id"]].add(item["paid"].isoformat()[:7])
    repeat = ZERO
    for client, seen in paid_months.items():
        amounts = [amount for s, amount in bank if s["client_id"] == client][-3:]
        if recent <= seen and amounts:
            repeat += dec(median(amounts))
    lines = []
    for k in range(1, months + 1):
        month = add_months(books.as_of, k).isoformat()[:7]
        waiting = [h for h in held if h["month"] == month or (k == 1 and h["month"] < month)]
        lines.append({"month": month, "held_low": sum((h["low"] for h in waiting), ZERO),
                      "held_high": sum((h["high"] for h in waiting), ZERO),
                      "repeat": repeat if k >= 2 else ZERO})
    return {"months": lines, "held": held, "repeat_per_month": repeat, "lag_days": lag,
            "share_low": min(shares, default=None), "share_high": max(shares, default=None)}


def reconcile(books: Books) -> list[dict[str, Any]]:
    """The checks a reader can repeat: each compares two independent sums."""
    out = []
    for currency in currencies(books):
        check = books.revenue_check.get(currency, {})
        revenue = income_statement(books, currency)["accounts"].get("4000", ZERO)
        deposits = -balances(books, currency).get("2400", ZERO)
        ledger = check.get("ledger", ZERO)
        out.append({"name": "crm_ledger", "currency": currency, "left": ledger, "right": revenue + deposits,
                    "difference": ledger - revenue - deposits})
        paid = sum((p["bank_amount"] for p in books.payouts if p["bank_currency"] == currency), ZERO)
        manual = sum((x.debit - x.credit for e in books.entries if e.currency == currency and e.id.startswith("manual:")
                      for x in e.lines if x.account == "1100"), ZERO)
        bank = balances(books, currency).get("1100", ZERO)
        out.append({"name": "bank_receipts", "currency": currency, "left": paid + manual, "right": bank,
                    "difference": paid + manual - bank})
        sheet = balance_sheet(books, currency)
        out.append({"name": "balance_sheet", "currency": currency, "left": sheet["assets"],
                    "right": sheet["liabilities"] + sheet["equity_total"],
                    "difference": sheet["assets"] - sheet["liabilities"] - sheet["equity_total"]})
        waiting = sum((v for k, v in balances(books, currency).items() if k in (*CLEARING.values(), OTHER_CLEARING)), ZERO)
        held = sum((h["gross"] for h in books.held if h["currency"] == currency), ZERO)
        transit = sum((t["amount"] for t in books.in_transit if t["currency"] == currency), ZERO)
        out.append({"name": "platform_clearing", "currency": currency, "left": waiting, "right": held + transit,
                    "difference": waiting - held - transit})
    return out


def cell_rows(books: Books) -> list[dict[str, Any]]:
    """Monthly cost rows for the transactions cell (scope solo_empire).

    Revenue is left out on purpose: the owner-cash page takes it from the CRM ledger and only costs from the cell.
    """
    grouped: dict[tuple[str, str, str], dict[str, Any]] = {}
    for entry in books.entries:
        if entry.id.startswith("manual:"):
            continue  # already in the cells, or stated by the owner
        for line in entry.lines:
            if CHART[line.account][2] != "expense":
                continue
            key = (entry.date.isoformat()[:7], line.account, entry.currency)
            row = grouped.setdefault(key, {"amount": ZERO, "sources": [], "date": entry.date})
            row["amount"] += line.debit - line.credit
            row["date"] = max(row["date"], entry.date)
            if entry.source not in row["sources"]:
                row["sources"].append(entry.source)
    out = []
    for (month, account, currency), row in sorted(grouped.items()):
        out.append({"transaction_date": row["date"].isoformat(), "amount": float(row["amount"]), "currency": currency,
                    "transaction_type": "fee" if account in DIRECT_COSTS else "expense", "scope": "solo_empire",
                    "category": CHART[account][0].lower().replace(" ", "_"), "source": "finance-books",
                    "description": f"{CHART[account][0]} {month} ({len(row['sources'])} documents)",
                    "metadata": {"key": f"finance-books:{month}:{account}:{currency}", "account": account,
                                 "documents": row["sources"]}})
    return out
