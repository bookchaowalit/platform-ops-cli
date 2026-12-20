#!/usr/bin/env python3
"""Income watcher: payment mails (Fastwork, Upwork, Etsy, Payoneer) against the CRM ledger.

Stripe reaches the ledger through hooks-worker; every other platform used to be booked by hand
from Gmail. This script reads the payment mails read-only, turns each into an event (platform,
stage, amount, currency, date, order ref, buyer handle), groups the events into orders, gives
each order its current stage and age, flags what is stuck, and matches the orders to ledger rows.

    python3 income_mail_sync.py                       # dry run: print the plan (default)
    python3 income_mail_sync.py --since 2026-01-01    # a longer look back
    python3 income_mail_sync.py --json                # machine output
    python3 income_mail_sync.py --apply               # write the safe actions (new rows, received)
    python3 income_mail_sync.py --apply --fix-amounts # also amount corrections (see below)
    python3 income_mail_sync.py --publish             # write opportunities/planning/INCOME-STATUS.md
    python3 income_mail_sync.py --alert               # one alert a day, only for news

Mail stages: ordered (an order or offer exists), paid (the buyer paid, gross), approved (the work
was approved, net), payout (money sent to the bank, often batched), sale (a shop sale),
statement (a monthly bill), ended (a contract closed). New platforms are rows in SOURCES.

Ledger rules: dry run is the default. ``--apply`` writes only safe actions: a new revenue row for
a clearly parsed paid order that matches no row (key ``<platform>-mail-v1:<ref>``) and
``received=true`` once the order is approved or paid out. An amount that differs from the mail
is only reported unless ``--fix-amounts`` is given. The CRM API takes only ``entry_type
revenue`` rows with an amount >= 0 (refund, dispute and dispute_fee rows come from the Stripe
webhook alone), so an increase goes in as an extra revenue row that names the row it adjusts,
and a decrease is reported as blocked until the CRM has an adjustment entry type: it is never
written as a fake refund.

Gmail is read with the owner's Google login (``_env.get_google_creds``; Infisical ``/google``);
nothing is labelled, moved or sent. The published summary holds amounts, work type, a short
order ref and the stage, never buyer names or e-mail addresses.
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "utils"))

BANGKOK = ZoneInfo("Asia/Bangkok")
GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"
STATUS_PATH = "opportunities/planning/INCOME-STATUS.md"
STATE_FILE = Path(os.environ.get("INCOME_WATCH_STATE")
                  or Path.home() / ".local" / "state" / "income-watch" / "state.json")
# The notifications cell behind the edge gateway (the hub's agent hooks post to the same place).
NOTIFICATIONS_FALLBACK = "https://gateway.bookchaowalit.com/v1/notifications"
# The dispatcher sends only known kinds; platform_check goes out as its own Telegram message.
NOTIFICATION_TYPE = os.environ.get("INCOME_WATCH_NOTIFICATION_TYPE") or "platform_check"
NOTIFICATIONS_AUTOMATION = "owner-cli"

STAGE_ORDER = {"ordered": 0, "statement": 0, "paid": 1, "sale": 1, "approved": 2, "payout": 3,
               "ended": 4, "cancelled": 4}
PAID_STUCK_DAYS = 14      # paid but not approved
PAYOUT_STUCK_DAYS = 10    # approved but no payout
INQUIRY_DAYS = 14         # an order with no payment is shown this long, then treated as a dead inquiry
CONTEXT_DAYS = 45         # mails read before --since only to link orders (a payment before an approval)
AMOUNT_TOLERANCE = 0.05   # fuzzy ledger match: amount within 5%
NEAR_DAYS = 10            # fuzzy ledger match: date within 10 days
FAR_DAYS = 31             # second fuzzy pass: one billing cycle (monthly rows booked on the 1st)
DIFF_MIN = 1.0            # an amount difference below this is rounding
RATE_RETRIES = 5          # Gmail rate-limit retries per message

# 9,823.00 · 1234.50 · 12,50 (decimal comma) · 1.234,56; money() decides which mark is the decimal one.
AMOUNT_RE = r"\d{1,3}(?:[,.]\d{3})+(?:[.,]\d{1,2})?(?!\d)|\d+(?:[.,]\d{1,2})?(?!\d)"
AMOUNT = r"(?P<amount>" + AMOUNT_RE + ")"

# ---------------------------------------------------------------------------------------------
# Source rules: one row per platform. A rule matches the subject, then reads named groups
# (amount, buyer, work, ref, milestone, currency) from the subject and the body. The first rule
# that matches wins; stage "ignore" drops a known non-money mail. Anything left is a parser gap.
# ---------------------------------------------------------------------------------------------
SOURCES: list[dict[str, Any]] = [
    {
        "platform": "fastwork", "label": "Fastwork", "currency": "THB",
        "query": "from:hello@fastwork.co",
        "rules": [
            {"stage": "ignore", "subject": r"ฟรีแลนซ์\s.*ได้ส่งงานให้คุณ",
             "why": "the owner hired a freelancer here (an expense, not income)"},
            {"stage": "paid", "subject": r'ผู้ว่าจ้าง\s*"(?P<buyer>[^"]+)"\s*ได้ชำระเงินแล้ว',
             "body": [r"ยอดชำระ\s*:?\s*" + AMOUNT + r"\s*บาท", r"งาน\s*:\s*(?P<work>[^\n]+)"],
             "need": ["amount", "buyer"]},
            {"stage": "approved",
             "subject": r"อนุมัติงานแล้ว\s*\(\s*(?P<ref>[A-Z0-9]{5,12})\s*\)(?:.*?กับคุณ\s*(?P<buyer>.+?)\s*ด้วยค่ะ)?",
             "body": [r"โอนเงินจำนวน\s*" + AMOUNT + r"\s*บาท", r"(?P<buyer>\S[^\n]*?)\s+ได้อนุมัติงาน"],
             "net": True, "need": ["ref"]},
            {"stage": "payout", "subject": r"แจ้งโอนเงินเข้าบัญชีธนาคาร",
             "body": [r"จำนวนเงิน\s*:?\s*" + AMOUNT + r"\s*บาท"], "net": True, "need": ["amount"]},
            {"stage": "ordered", "subject": r"ได้รับออเดอร์ใหม่\s*\(\s*(?P<ref>[A-Z0-9]{5,12})\s*\)",
             "body": [r"ผู้ว่าจ้าง\s+(?P<buyer>.+?)\s+สนใจงาน", r'สนใจงาน\s*"(?P<work>[^"]+)"'],
             "need": ["ref"]},
        ],
    },
    {
        "platform": "upwork", "label": "Upwork", "currency": "USD",
        "query": "from:donotreply@upwork.com",
        "rules": [
            {"stage": "ignore",
             "subject": r"unknown device|Invitation to (?:Interview|Apply)|profile picture|phishing|requested changes"
                        r"|milestones? for .* (?:has|have) been updated|assigned you a milestone|feedback",
             "why": "account, invitation or contract chatter without money"},
            {"stage": "ignore", "subject": r"initiated withdrawal",
             "why": "the 'payment has been processed' mail carries the same payout"},
            {"stage": "ordered", "subject": r"You got a job offer",
             "body": [r"Client\s*\n\s*(?P<buyer>[^\n]+)", r"Contract title\s*\n\s*(?P<work>[^\n]+)",
                      r"Estimated budget\s*\n?\s*\$" + AMOUNT],
             "need": ["work"], "milestones": True},
            {"stage": "ordered", "subject": r"^(?P<buyer>.+?) hired you for:\s*(?P<work>.+)$",
             "body": [r"workroom/(?P<ref>\d{5,12})"], "need": ["work"]},
            {"stage": "ordered", "subject": r"Your contract has started",
             "body": [r"contract for (?P<work>.+?):\s*\S*workroom/(?P<ref>\d{5,12})"], "need": ["work"]},
            {"stage": "approved",
             "subject": r'milestone "(?P<milestone>.+)" of contract "(?P<work>.+)" has been approved',
             "body": [r"contract #(?P<ref>\d{5,12})", r"Contract action taken by (?P<buyer>[^\n]+)"],
             "need": ["work"]},
            {"stage": "ended", "subject": r"Your contract has ended",
             "body": [r"contract for (?P<work>.+?):\s*\S*workroom/(?P<ref>\d{5,12})",
                      r"Amount Paid\s*\n?\s*\$" + AMOUNT], "need": ["work"]},
            {"stage": "payout", "subject": r"payment has been processed",
             "body": [r"Amount paid\s*\n?\s*\$" + AMOUNT], "net": True, "need": ["amount"]},
        ],
    },
    {
        # No sale mail reached the inbox up to 2026-12: these rules follow Etsy's usual wording and
        # are tested on made-up mails only. Account notices come from other Etsy addresses.
        "platform": "etsy", "label": "Etsy", "currency": "USD",
        "query": "from:(transaction@etsy.com OR billing@etsy.com OR mail@etsy.com OR payments@etsy.com)",
        "rules": [
            {"stage": "ignore", "subject": r"Etsy Payments|verify|verification|sign in",
             "why": "account notices"},
            {"stage": "sale", "subject": r"(?:You made a sale|You've made a sale|Congratulations on your (?:Etsy )?sale)",
             "body": [r"Order (?:number|#)\s*:?\s*#?(?P<ref>\d{6,})",
                      r"Order total\s*:?\s*(?P<currency>[A-Z]{3})?\s*(?:US)?\$?\s*" + AMOUNT,
                      r"Item\s*:?\s*(?P<work>[^\n]+)"],
             "need": ["ref"]},
            {"stage": "statement", "subject": r"Your Etsy statement for (?P<work>.+?) is ready", "body": []},
            {"stage": "payout", "subject": r"(?:deposit|funds are on the way)",
             "body": [r"(?:deposit(?:ed)?|amount)\s*(?:of)?\s*:?\s*(?P<currency>[A-Z]{3})?\s*\$?\s*" + AMOUNT],
             "net": True, "need": ["amount"]},
        ],
    },
    {
        "platform": "payoneer", "label": "Payoneer", "currency": "USD",
        "query": "from:payoneer.com",
        "rules": [
            {"stage": "ignore",
             "subject": r"password|two-step|verification|approved your information|connected successfully"
                        r"|provide information|sign in|log in|security",
             "why": "account notices"},
            {"stage": "payout",
             "subject": r"(?:you(?:'ve| have) (?:been paid|received)|payment received|withdrawal)",
             "body": [r"(?P<currency>[A-Z]{3})?\s*\$\s*" + AMOUNT, AMOUNT + r"\s*(?P<currency>[A-Z]{3})"],
             "net": True, "need": ["amount"]},
        ],
    },
]

# Work titles mapped to a short type for the published summary and the ledger source_type.
WORK_TYPES: list[tuple[str, str, str]] = [
    (r"SEO", "SEO รายเดือน", "subscription"),
    (r"Vibe Coding|สอนสร้างเว็บ", "คอร์สสร้างเว็บด้วย AI", "service"),
    (r"Chatbot|n8n|Automation", "AI chatbot / automation", "service"),
    (r"เว็บไซต์หน้าเดียว|one[- ]page|landing", "เว็บหน้าเดียว", "service"),
    (r"Shopify", "Shopify funnel", "service"),
]
PLATFORM_DEFAULT_TYPE = {"etsy": ("สินค้าดิจิทัล", "product")}


def work_type(platform: str, work: str | None) -> tuple[str, str]:
    for pattern, label, source_type in WORK_TYPES:
        if work and re.search(pattern, work, re.IGNORECASE):
            return label, source_type
    return PLATFORM_DEFAULT_TYPE.get(platform, ("งานอื่น", "service"))


# ---------------------------------------------------------------------------------------------
# Mail and events
# ---------------------------------------------------------------------------------------------
@dataclass
class Mail:
    id: str
    platform: str
    date: dt.date
    subject: str
    text: str


@dataclass
class Event:
    platform: str
    stage: str
    date: dt.date
    amount: float | None
    currency: str
    ref: str | None = None
    buyer: str | None = None
    work: str | None = None
    milestone: str | None = None
    net: bool = False
    mail_id: str = ""
    milestones: dict[str, float] = field(default_factory=dict)
    ambiguous: bool = False  # a payout that fits more than one set of orders


def money(value: str | None) -> float | None:
    """A number from mail text: the last ',' or '.' followed by 1-2 digits is the decimal mark."""
    if not value:
        return None
    text = value.strip()
    decimal = re.search(r"[.,](\d{1,2})$", text)
    whole = text[: decimal.start()] if decimal else text
    whole = re.sub(r"[.,]", "", whole)
    try:
        return round(float(whole + ("." + decimal.group(1) if decimal else "")), 2)
    except ValueError:
        return None


def html_to_text(raw: str) -> str:
    text = re.sub(r"(?is)<(style|script|head)\b.*?</\1\s*>", " ", raw)
    text = re.sub(r"(?i)<br\s*/?>|</(?:p|tr|div|h[1-6]|li|td|table)\s*>", "\n", text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t ​]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n", text).strip()


def _parts(payload: dict[str, Any], out: list[tuple[str, str]]) -> None:
    data = (payload.get("body") or {}).get("data")
    mime = payload.get("mimeType") or ""
    if data and mime in ("text/plain", "text/html"):
        out.append((mime, base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace")))
    for part in payload.get("parts") or []:
        _parts(part, out)


def message_text(message: dict[str, Any]) -> str:
    """The readable text of a Gmail API message (plain part first; tags stripped either way)."""
    parts: list[tuple[str, str]] = []
    _parts(message.get("payload") or {}, parts)
    plain = [body for mime, body in parts if mime == "text/plain"]
    chosen = plain[0] if plain else (parts[0][1] if parts else "")
    return html_to_text(chosen)


def mail_from_api(message: dict[str, Any], platform: str) -> Mail:
    headers = {h["name"].lower(): h["value"] for h in (message.get("payload") or {}).get("headers") or []}
    stamp = int(message.get("internalDate") or 0) / 1000
    date = dt.datetime.fromtimestamp(stamp, BANGKOK).date()
    return Mail(message["id"], platform, date, headers.get("subject", ""), message_text(message))


def parse_mail(mail: Mail, source: dict[str, Any]) -> Event | str | None:
    """An Event, None for a known non-money mail, or "unparsed" for a parser gap."""
    for rule in source["rules"]:
        subject = re.search(rule["subject"], mail.subject, re.IGNORECASE)
        if not subject:
            continue
        if rule["stage"] == "ignore":
            return None
        found: dict[str, str] = {k: v.strip() for k, v in subject.groupdict().items() if v}
        for pattern in rule.get("body", []):
            match = re.search(pattern, mail.text, re.IGNORECASE)
            if match:
                for key, value in match.groupdict().items():
                    if value and key not in found:
                        found[key] = value.strip()
        amount = money(found.get("amount"))
        if any((amount if key == "amount" else found.get(key)) is None for key in rule.get("need", [])):
            return "unparsed"
        event = Event(platform=source["platform"], stage=rule["stage"], date=mail.date, amount=amount,
                      currency=(found.get("currency") or source["currency"]).upper()[:3],
                      ref=found.get("ref"), buyer=found.get("buyer"), work=found.get("work"),
                      milestone=found.get("milestone"), net=bool(rule.get("net")), mail_id=mail.id)
        if rule.get("milestones"):
            event.milestones = {name.strip(): money(value) or 0.0 for name, value in re.findall(
                r'"([^"\n]+)"\s*-\s*\$\s*(' + AMOUNT_RE + ")", mail.text)}
        if event.stage == "approved" and event.amount is None and event.milestone:
            dollars = re.search(r"\$\s*" + AMOUNT, event.milestone)  # "Phase 1 ($150 / 2 days)"
            event.amount = money(dollars.group("amount")) if dollars else None
        return event
    return "unparsed"


# ---------------------------------------------------------------------------------------------
# Orders
# ---------------------------------------------------------------------------------------------
@dataclass
class Order:
    platform: str
    id: str
    currency: str
    ref: str | None = None
    buyer: str | None = None
    work: str | None = None
    gross: float | None = None
    net: float | None = None
    stages: dict[str, dt.date] = field(default_factory=dict)
    events: list[Event] = field(default_factory=list)
    payout_id: str | None = None
    amount_guessed: bool = False  # the amount came from an offer mail, not the approval itself
    ambiguous: bool = False
    row_claimed: int | None = None  # its own ledger key is taken by another order of this run
    plausible_rows: set[int] = field(default_factory=set)  # ledger rows that could be this order's

    def add(self, event: Event) -> None:
        self.events.append(event)
        self.ref = self.ref or event.ref
        self.buyer = self.buyer or event.buyer
        self.work = self.work or event.work
        if event.stage in ("paid", "sale") and event.amount is not None:
            self.gross = event.amount
        if event.stage == "approved" and event.amount is not None:
            if event.net:
                self.net = event.amount
            elif self.gross is None:
                self.gross = event.amount
        if event.stage == "ended" and event.amount == 0 and "approved" not in self.stages:
            self.stages["cancelled"] = event.date
        elif event.stage not in self.stages or event.date > self.stages[event.stage]:
            self.stages[event.stage] = event.date

    @property
    def stage(self) -> str:
        return max(self.stages, key=lambda s: (STAGE_ORDER.get(s, 0), self.stages[s])) if self.stages else "ordered"

    @property
    def last_date(self) -> dt.date:
        return max(self.stages.values())

    @property
    def revenue_date(self) -> dt.date | None:
        for stage in ("paid", "sale", "approved"):
            if stage in self.stages:
                return self.stages[stage]
        return None

    @property
    def has_money(self) -> bool:
        return any(s in self.stages for s in ("paid", "sale", "approved"))

    @property
    def uid(self) -> str:
        """The order's id qualified by its platform (ids of two platforms can be equal)."""
        return f"{self.platform}:{self.id}"

    def short_ref(self) -> str:
        if self.ref:
            return self.ref[-12:]
        return "#" + hashlib.sha256(self.id.encode()).hexdigest()[:6]


def slug(value: str | None) -> str:
    """A key-safe buyer handle. ASCII handles stay readable (and match the hand-made ledger keys);
    a handle with other letters (Thai) keeps its ASCII part plus a hash of the whole name, so two
    different buyers never share a slug."""
    name = re.sub(r"\s+", " ", (value or "").strip()).lower()
    base = re.sub(r"[^a-z0-9]+", "", name)
    if not name:
        return "unknown"
    if re.fullmatch(r"[\x20-\x7e]+", name) and base:
        return base
    return (base + "-" if base else "") + _digest(name, 8)


def _digest(value: str, size: int = 8) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:size]


def _norm(value: str | None) -> str:
    return re.sub(r"\s+", " ", (value or "").strip().lower())


def build_orders(events: list[Event], today: dt.date) -> tuple[list[Order], list[Event], int]:
    """(orders, payouts left unmatched, dead inquiries dropped)."""
    orders: list[Order] = []
    unmatched: list[Event] = []
    dropped = 0
    for platform in sorted({e.platform for e in events}):
        mine = sorted((e for e in events if e.platform == platform), key=lambda e: (e.date, e.mail_id))
        builder = _build_upwork if platform == "upwork" else _build_paid_then_approved
        built, dead = builder(mine, today)
        dropped += dead
        unmatched += _match_payouts(built, [e for e in mine if e.stage == "payout"])
        orders += built
    return orders, unmatched, dropped


def _build_paid_then_approved(events: list[Event], today: dt.date) -> tuple[list[Order], int]:
    """Fastwork-style: the paid mail has no order code, the approval names it; link by buyer, oldest first."""
    by_ref: dict[str, Order] = {}
    loose: list[Order] = []
    for event in events:
        if event.stage == "payout":
            continue
        if event.stage in ("paid", "sale") and not event.ref:
            # The payment mail is the order's identity: two payments of one buyer on one day stay two.
            order = Order(event.platform, f"{slug(event.buyer)}-{event.date.isoformat()}-{_digest(event.mail_id, 6)}",
                          event.currency)
            order.add(event)
            loose.append(order)
            continue
        if event.stage == "statement":
            order = Order(event.platform, f"statement-{event.date.isoformat()}", event.currency)
            order.add(event)
            loose.append(order)
            continue
        key = event.ref or f"{slug(event.buyer)}-{event.date.isoformat()}"
        order = by_ref.get(key)
        if order is None:
            order = by_ref[key] = Order(event.platform, key, event.currency)
        order.add(event)
    # An approval takes the earlier open payment of the same buyer that fits it (see _pick_payment).
    for order in sorted(by_ref.values(), key=lambda o: o.stages.get("approved", dt.date.max)):
        if "approved" not in order.stages or "paid" in order.stages:
            continue
        paid = _pick_payment(order, loose)
        if paid is None:
            continue
        for event in paid.events:
            order.add(event)
        loose.remove(paid)
    # A payment still alone takes its code from that buyer's latest unused order mail of the last 30 days.
    for paid in loose:
        if "paid" not in paid.stages:
            continue
        candidates = [o for o in by_ref.values() if set(o.stages) == {"ordered"} and slug(o.buyer) == slug(paid.buyer)
                      and dt.timedelta(0) <= paid.stages["paid"] - o.stages["ordered"] <= dt.timedelta(days=30)]
        if candidates:
            target = max(candidates, key=lambda o: o.stages["ordered"])
            for event in target.events:
                paid.add(event)
            del by_ref[target.id]
    orders = loose + list(by_ref.values())
    kept = [o for o in orders if o.has_money or o.stage == "statement"
            or (today - o.last_date).days <= INQUIRY_DAYS]
    return kept, len(orders) - len(kept)


FEE_RATIO = (0.75, 1.05)  # net/gross seen on Fastwork (fees, coupons); outside it a payment is another order


def _pick_payment(order: Order, loose: list[Order]) -> Order | None:
    """The open payment an approval settles, or None when none fits or the choice is ambiguous.

    Candidates: same buyer, paid on or before the approval (and on or after the order mail with
    the same code, when there is one), net/gross within FEE_RATIO. Several candidates with the
    same gross are interchangeable for the ledger, so the oldest is taken; different amounts
    that all fit are ambiguous and stay apart (reported as such).
    """
    approved = order.stages["approved"]
    ordered = order.stages.get("ordered")
    candidates = [p for p in loose if p.platform == order.platform and "paid" in p.stages and p.ref is None
                  and slug(p.buyer) == slug(order.buyer) and p.stages["paid"] <= approved
                  and (ordered is None or p.stages["paid"] >= ordered)]
    if order.net is not None:
        candidates = [p for p in candidates if p.gross
                      and FEE_RATIO[0] <= order.net / p.gross <= FEE_RATIO[1]]
    if not candidates:
        return None
    if len({p.gross for p in candidates}) > 1:
        order.ambiguous = True
        for p in candidates:
            p.ambiguous = True
        return None
    return min(candidates, key=lambda p: p.stages["paid"])


def _build_upwork(events: list[Event], today: dt.date) -> tuple[list[Order], int]:
    """Upwork: one order per approved milestone; offers and contract mails attach by contract title."""
    title_refs: dict[str, set[str]] = {}
    for event in events:
        if event.ref and event.work:
            title_refs.setdefault(_norm(event.work), set()).add(event.ref)
    # A title shared by several contracts cannot tie an offer (no contract number) to one of them.
    shared = {title for title, refs in title_refs.items() if len(refs) > 1}
    title_ref = {title: next(iter(refs)) for title, refs in title_refs.items() if title not in shared}
    contracts: dict[str, list[Event]] = {}
    for event in events:
        if event.stage == "payout":
            continue
        key = event.ref or title_ref.get(_norm(event.work)) or f"title-{slug(event.work)}"
        event.ref = event.ref or (key if not key.startswith("title-") else None)
        contracts.setdefault(key, []).append(event)
    orders: list[Order] = []
    dropped = 0
    for key, items in contracts.items():
        offered = {name: amount for e in items for name, amount in e.milestones.items()}
        setup = [e for e in items if e.stage in ("ordered", "ended")]
        approvals = [e for e in items if e.stage == "approved"]
        for number, approval in enumerate(approvals, start=1):
            guessed = False
            if approval.amount is None and approval.milestone:
                approval.amount = offered.get(approval.milestone.strip())
                guessed = approval.amount is not None
            # The milestone's own name keys it, so a window that starts after an older milestone
            # cannot renumber it (no name: the approval mail itself, which never changes).
            stable = _digest(_norm(approval.milestone) if approval.milestone else "mail:" + approval.mail_id, 6)
            order = Order("upwork", f"{key}-{stable}", approval.currency)
            for event in (setup if number == 1 else []):
                if event.stage != "ended":
                    order.add(event)
            order.add(approval)
            order.ref = f"{key}-{stable}" if not key.startswith("title-") else None
            order.amount_guessed = guessed
            if approval.amount is None and _norm(approval.work) in shared:
                order.ambiguous = True  # its offer cannot be told apart: amount unknown, reported
            orders.append(order)
        if not approvals:
            order = Order("upwork", key, setup[0].currency if setup else "USD")
            for event in setup:
                order.add(event)
            if "cancelled" in order.stages or (today - order.last_date).days > INQUIRY_DAYS * 4:
                dropped += 1
                continue
            orders.append(order)
    return orders, dropped


# Platforms whose mails have no approval step: a sale is ready to be paid out (Etsy).
NO_APPROVAL = {s["platform"] for s in SOURCES if not any(r["stage"] == "approved" for r in s["rules"])}
SALE_FEES = (0.80, 1.0)  # payout/gross of a shop sale (listing, transaction and payment fees)


def _settled_on(order: Order) -> dt.date | None:
    """The date an order became ready for a payout, or None."""
    if "approved" in order.stages:
        return order.stages["approved"]
    if order.platform in NO_APPROVAL and "sale" in order.stages:
        return order.stages["sale"]
    return None


def _payout_range(order: Order) -> tuple[float, float]:
    """(lowest, highest) amount this order can add to a payout."""
    if order.net is not None:
        return order.net * 0.97, order.net * 1.005
    if "approved" in order.stages:  # Upwork: gross less its 10% fee
        return (order.gross or 0) * 0.9 * 0.97, (order.gross or 0) * 0.9 * 1.005
    return (order.gross or 0) * SALE_FEES[0], (order.gross or 0) * SALE_FEES[1]


def _match_payouts(orders: list[Order], payouts: list[Event]) -> list[Event]:
    """Give each payout the settled orders it covers, only when exactly one choice fits.

    The choices are each single order whose amount range fits the payout and the oldest orders
    taken together (payouts are batched). When more than one choice fits, or several orders
    with no amount wait, the payout settles nothing and is reported as ambiguous.
    """
    unmatched: list[Event] = []
    for payout in sorted(payouts, key=lambda e: e.date):
        pending = sorted((o for o in orders if o.payout_id is None and o.currency == payout.currency
                          and _settled_on(o) is not None and _settled_on(o) <= payout.date), key=_settled_on)
        if not pending or payout.amount is None:
            unmatched.append(payout)
            continue
        options: list[list[Order]] = []
        unknown = [o for o in pending if o.net is None and o.gross is None]
        if unknown:
            if len(pending) == 1:
                options.append(pending[:1])  # the amount is not in the mails: the only waiting order
            else:
                options += [[o] for o in pending]  # cannot tell which: ambiguous
        else:
            for order in pending:
                low, high = _payout_range(order)
                if low - 1 <= payout.amount <= high + 1:
                    options.append([order])
            low = high = 0.0
            for index, order in enumerate(pending):
                order_low, order_high = _payout_range(order)
                low, high = low + order_low, high + order_high
                if index and low - 1 <= payout.amount <= high + 1:
                    options.append(pending[: index + 1])
                    break
                if low > payout.amount * 1.05:
                    break
        if len(options) != 1:
            payout.ambiguous = len(options) > 1
            unmatched.append(payout)
            continue
        for order in options[0]:
            order.payout_id = payout.mail_id or payout.date.isoformat()
            order.add(payout)
    return unmatched

# ---------------------------------------------------------------------------------------------
# Ledger matching and the plan
# ---------------------------------------------------------------------------------------------
KNOWN_PLATFORMS = ("fastwork", "upwork", "etsy", "payoneer", "stripe")


def order_key(order: Order) -> str:
    """The ledger idempotency key of a row this script creates.

    A Fastwork paid mail carries no order code (the code arrives later with the approval), so a
    paid order is keyed by buyer, payment date and a hash of that payment mail's id: it never
    changes, and two payments of one buyer on one day get two keys.
    """
    if "paid" in order.stages and order.platform == "fastwork":
        paid_mail = next(e.mail_id for e in order.events if e.stage == "paid")
        return f"fastwork-mail-v1:{slug(order.buyer)}-{order.stages['paid'].isoformat()}-{_digest(paid_mail, 6)}"
    return f"{order.platform}-mail-v1:{order.ref or order.id}"


def legacy_keys(order: Order) -> set[str]:
    keys = {order_key(order)}
    if order.platform == "fastwork" and "paid" in order.stages:
        keys.add(f"fastwork-v1:{slug(order.buyer)}:{order.stages['paid'].isoformat()}")
    return keys


def _row_text(row: dict[str, Any]) -> str:
    return " ".join(str(row.get(k) or "") for k in ("idempotency_key", "source_name", "description"))


def row_handles(row: dict[str, Any]) -> set[str]:
    """Whole names a row mentions, as slugs: each word and each run of up to 5 words.

    Words split on spaces and ``: | , ; ( ) /`` (a hyphen stays inside a handle), so "buyer-alpha",
    "Example Forge Studio" and the ``buyeralpha`` part of a key all become comparable
    slugs. Names are compared by equality only, never as substrings (Ann is not Joann).
    """
    words = [w for w in re.split(r"[\s:|,;()/]+", _row_text(row)) if w and w != "-"]
    handles = set()
    for i in range(len(words)):
        for j in range(i + 1, min(i + 5, len(words)) + 1):
            handles.add(slug(" ".join(words[i:j])))
    return handles - {"unknown"}


def row_platform(row: dict[str, Any]) -> str | None:
    words = set(re.split(r"[^a-z0-9]+", _row_text(row).lower()))
    return next((platform for platform in KNOWN_PLATFORMS if platform in words), None)


def _order_names(order: Order) -> set[str]:
    names = {slug(order.buyer)} if order.buyer else set()
    if order.platform == "upwork" and order.ref:
        names.add(order.ref.split("-")[0].lower())  # the contract id
    return names - {"unknown"}


def _fits(order: Order, row: dict[str, Any], buyers: set[str]) -> tuple[int, int, float] | None:
    """The fuzzy score of an order/row pair, or None when the row cannot be this order's."""
    if (row.get("currency") or "THB").upper() != order.currency:
        return None
    if row_platform(row) not in (None, order.platform):
        return None
    named = row_handles(row) & buyers
    if named and not (named & _order_names(order)):
        return None  # the row names another buyer
    days = abs((dt.date.fromisoformat(str(row["revenue_date"])[:10]) - order.revenue_date).days)
    amount = order.gross if order.gross is not None else order.net
    if amount is None:
        return (3, days, 0.0) if days <= NEAR_DAYS else None
    gap = abs(float(row.get("amount") or 0) - amount) / max(amount, 1.0)
    if gap > AMOUNT_TOLERANCE:
        return None
    if days <= NEAR_DAYS:
        return (1, days, gap)
    if days <= FAR_DAYS:
        return (2, days, gap)
    return None


HOW = {1: "fuzzy", 2: "fuzzy (same cycle)", 3: "date only (amount unknown)"}


def match_ledger(orders: list[Order], rows: list[dict[str, Any]]) -> dict[str, tuple[dict[str, Any], str]]:
    """order id -> (ledger row, how): exact key, then fuzzy (5% and 10 days, then 31 days), one to one.

    A row whose text names a buyer of this run can only go to that buyer. When a row had another
    candidate order at the same level, or an order another candidate row at the same level, the
    pair is marked "contested": it is shown for review, never written. Every order also records
    its plausible rows (``plausible_rows``, for the report; adds are gated by add_blockers).
    """
    revenue_rows = [r for r in rows if (r.get("entry_type") or "revenue") == "revenue"]
    money_orders = [o for o in orders if o.has_money]
    buyers = {name for o in orders for name in _order_names(o)}
    matched: dict[str, tuple[dict[str, Any], str]] = {}
    claimed: set[int] = set()
    # Exact keys first. An old hand-made key (fastwork-v1:<buyer>:<date>) can fit several orders of
    # one buyer on one day: the row goes to the one whose amount is closest, never to two orders.
    for row in revenue_rows:
        key = str(row.get("idempotency_key"))
        owners = [o for o in money_orders if key in legacy_keys(o)]
        for order in owners:
            order.plausible_rows.add(int(row["id"]))
        owners = [o for o in owners if o.uid not in matched
                  and (row.get("currency") or "THB").upper() == o.currency]
        if not owners:
            continue
        ledger_amount = float(row.get("amount") or 0)
        best = min(owners, key=lambda o: (abs((o.gross if o.gross is not None else o.net or 0) - ledger_amount),
                                          o.revenue_date))
        matched[best.uid] = (row, "key")
        claimed.add(int(row["id"]))
        for other in owners:
            if other is not best:
                other.row_claimed = int(row["id"])
    pairs: list[tuple[tuple[int, int, float], str, int]] = []
    for order in money_orders:
        for row in revenue_rows:
            score = _fits(order, row, buyers)
            if score is None:
                continue
            order.plausible_rows.add(int(row["id"]))
            if order.uid not in matched and order.row_claimed is None and int(row["id"]) not in claimed:
                pairs.append((score, order.uid, int(row["id"])))
    by_id = {int(r["id"]): r for r in revenue_rows}
    used = set(claimed)
    for score, order_id, row_id in sorted(pairs):
        if order_id in matched or row_id in used:
            continue
        rivals = [s for s, o, r in pairs if s[0] == score[0] and (o, r) != (order_id, row_id)
                  and (r == row_id or o == order_id)]
        how = HOW[score[0]] + (" (contested)" if rivals else "")
        matched[order_id] = (by_id[row_id], how)
        used.add(row_id)
    return matched


OWN_KEY = re.compile(r"^[a-z]+-mail-v1:")
BUYER_BLOCK = (0.20, 31)               # (b) a row naming this buyer: amount within 20%, date within 31 days
ANON_BLOCK = (0.10, 20)                # (c) a row naming no buyer of the run: 10%, 20 days, any platform


def own_row(order: Order, row: dict[str, Any]) -> bool:
    """True when the row is one this tool created for this very order (its own exact key)."""
    key = str(row.get("idempotency_key") or "")
    return bool(OWN_KEY.match(key)) and key == order_key(order)


def same_order_key(order: Order, key: str) -> bool:
    """True when ``key`` is this tool's own key for this order under any naming: its exact key, or
    one for the same platform ending in the same stable order digest (an Upwork order first keyed by
    its title and later by its contract number keeps the milestone digest)."""
    if not OWN_KEY.match(key) or not key.startswith(f"{order.platform}-mail-v1:"):
        return False
    own = order_key(order)
    if key == own:
        return True
    tail = own.rsplit("-", 1)[-1]
    return len(tail) >= 6 and key.rsplit("-", 1)[-1] == tail


def add_blockers(order: Order, rows: list[dict[str, Any]], buyers: set[str] | None = None) -> list[int]:
    """Ledger rows that might already hold this order; an add is written only when there is none.

    A row blocks when (a) it names the order code (whole token, any date); (b) it names this
    buyer, the amount is within 20% and the date within 31 days; or (c) it names no buyer of the
    run, same currency, amount within 10% and date within 20 days, whatever platform it names (money
    often arrives through another rail). A row that names a different buyer never blocks. ``buyers`` are the buyer
    names of the whole run (default: this order's own).
    """
    own = _order_names(order)
    buyers = (buyers or set()) | own
    ref = slug(order.ref) if order.ref else None
    amount = order.gross if order.gross is not None else order.net
    blockers = []
    for row in rows:
        if (row.get("entry_type") or "revenue") != "revenue":
            continue
        if same_order_key(order, str(row.get("idempotency_key") or "")):
            blockers.append(int(row["id"]))  # (d) this tool already booked it, maybe under an older name
            continue
        handles = row_handles(row)
        named = handles & buyers
        if named and not (named & own):
            continue  # another buyer's row
        if ref and ref != "unknown" and ref in handles:
            blockers.append(int(row["id"]))
            continue
        if (row.get("currency") or "THB").upper() != order.currency or amount is None:
            continue
        days = abs((dt.date.fromisoformat(str(row["revenue_date"])[:10]) - order.revenue_date).days)
        gap = abs(float(row.get("amount") or 0) - amount) / max(amount, 1.0)
        if named:
            if gap <= BUYER_BLOCK[0] and days <= BUYER_BLOCK[1]:
                blockers.append(int(row["id"]))
        elif gap <= ANON_BLOCK[0] and days <= ANON_BLOCK[1]:
            # Whatever platform the text names: money often lands through another rail (Etsy via Payoneer).
            blockers.append(int(row["id"]))
    return blockers


def add_fields(order: Order) -> dict[str, Any]:
    """The ledger row this tool writes for an order (its own key)."""
    label, source_type = work_type(order.platform, order.work)
    return {
        "source_type": source_type,
        "source_name": (order.work or label)[:300],
        "amount": order.gross,
        "currency": order.currency,
        "revenue_date": order.revenue_date.isoformat(),
        "description": f"{SOURCE_LABEL[order.platform]} order {order.short_ref()} - {label}",
        "notes": (f"Booked by income_mail_sync from the {order.platform} mails; gross amount; "
                  f"stage {order.stage} on {order.last_date.isoformat()}"),
        "received": order.stage in ("approved", "payout"),
        "idempotency_key": order_key(order),
    }


def plan_actions(orders: list[Order], matched: dict[str, tuple[dict[str, Any], str]], since: dt.date,
                 rows: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """The plan. Matching only shapes the report; a write needs one of three plain rules:
    add (no ledger row could hold the order, see add_blockers), mark_received and fix_amount
    (the row carries this tool's own exact key for the order). Everything else is check_*.
    ``rows=None`` means the ledger is unknown, so nothing is added."""
    actions: list[dict[str, Any]] = []
    run_buyers = {name for o in orders for name in _order_names(o)}
    for order in orders:
        if not order.has_money:
            continue
        hit = matched.get(order.uid)
        if (order.revenue_date or since) < since:
            # Paid before the window: only a later stage inside the window may update its booked row.
            later = max((order.stages[s] for s in ("approved", "payout") if s in order.stages), default=None)
            if hit and later and later >= since and not hit[0].get("received"):
                row, how = hit
                kind = "mark_received" if own_row(order, row) else "check_received"
                actions.append({"action": kind, "order": order.uid, "platform": order.platform,
                                "row": int(row["id"]), "how": how})
            continue
        if hit is None:
            if order.amount_guessed:
                # An offer mail carries no contract number, so its amount may belong to another
                # contract: never write it, the owner confirms.
                actions.append({"action": "needs_owner", "order": order.uid, "platform": order.platform,
                                "why": "the amount comes only from an offer mail"})
                continue
            if order.gross is None or not ({"paid", "sale"} & set(order.stages) or order.platform == "upwork"):
                actions.append({"action": "needs_owner", "order": order.uid, "platform": order.platform,
                                "why": "no ledger row and the gross amount is not in the mails"})
                continue
            blockers = add_blockers(order, rows or [], run_buyers)
            if blockers or rows is None:
                # A row could already be this order's: report only, never add.
                actions.append({"action": "check_add", "order": order.uid, "platform": order.platform,
                                "rows": blockers, "amount": order.gross, "currency": order.currency})
                continue
            actions.append({"action": "add", "order": order.uid, "platform": order.platform,
                            "fields": add_fields(order)})
            continue
        row, how = hit
        if order.stage in ("approved", "payout") and not row.get("received"):
            # Written only on this tool's own key for the order; any other match is shown for review.
            kind = "mark_received" if own_row(order, row) else "check_received"
            actions.append({"action": kind, "order": order.uid, "platform": order.platform,
                            "row": int(row["id"]), "how": how})
        if order.gross is not None and abs(float(row.get("amount") or 0) - order.gross) >= DIFF_MIN:
            diff = round(order.gross - float(row.get("amount") or 0), 2)
            # Corrected only on this tool's own key for the order; any other match is shown for review.
            kind = "fix_amount" if own_row(order, row) else "check_amount"
            actions.append({"action": kind, "order": order.uid, "platform": order.platform,
                            "row": int(row["id"]), "ledger": float(row.get("amount") or 0), "mail": order.gross,
                            "diff": diff, "currency": order.currency, "how": how,
                            "writable": diff > 0, "revenue_date": order.revenue_date.isoformat(),
                            "row_key": row.get("idempotency_key")})
    return actions


SOURCE_LABEL = {s["platform"]: s["label"] for s in SOURCES}


def confident_match(order: Order, row: dict[str, Any], how: str) -> bool:
    """An exact key, or: the row names this platform and this buyer or contract, and the amount fits."""
    if how == "key":
        return True
    if "contested" in how or row_platform(row) != order.platform:
        return False
    if not (row_handles(row) & _order_names(order)):
        return False
    amount = order.gross if order.gross is not None else order.net
    return amount is not None and abs(float(row.get("amount") or 0) - amount) <= AMOUNT_TOLERANCE * max(amount, 1.0)


def stuck_list(orders: list[Order], matched: dict[str, Any], today: dt.date) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for order in orders:
        stage = order.stage
        if stage == "paid" and (today - order.stages["paid"]).days > PAID_STUCK_DAYS:
            out.append({"order": order.uid, "reason": "paid_not_approved", "days": (today - order.stages["paid"]).days})
        if stage == "approved" and (today - order.stages["approved"]).days > PAYOUT_STUCK_DAYS:
            out.append({"order": order.uid, "reason": "approved_no_payout",
                        "days": (today - order.stages["approved"]).days})
    return out


# ---------------------------------------------------------------------------------------------
# Gmail
# ---------------------------------------------------------------------------------------------
class Gmail:
    def __init__(self, request: Callable[..., Any] | None = None, token: str | None = None) -> None:
        if request is None:
            from _http import api_request  # noqa: PLC0415 - credentials only when really reading
            request = api_request
        if token is None:
            from _env import get_google_creds  # noqa: PLC0415
            from _http import get_access_token  # noqa: PLC0415
            token = get_access_token(*get_google_creds())
        self.request = request
        self.headers = {"Authorization": f"Bearer {token}"}
        self.sleep = time.sleep

    def search(self, query: str, limit: int) -> list[str]:
        ids: list[str] = []
        page = None
        while len(ids) < limit:
            params = {"q": query, "maxResults": min(100, limit - len(ids))} | ({"pageToken": page} if page else {})
            out = self._get(f"{GMAIL}/messages?{urllib.parse.urlencode(params)}")
            ids += [m["id"] for m in out.get("messages") or []]
            page = out.get("nextPageToken")
            if not page:
                break
        return ids

    def message(self, message_id: str) -> dict[str, Any]:
        return self._get(f"{GMAIL}/messages/{urllib.parse.quote(message_id)}?format=full")

    def _get(self, url: str) -> dict[str, Any]:
        for attempt in range(RATE_RETRIES + 1):
            try:
                return self.request(url, headers=self.headers)
            except urllib.error.HTTPError as exc:  # Gmail answers 403/429 when the per-user rate is exceeded
                if exc.code not in (403, 429) or attempt == RATE_RETRIES:
                    raise
                exc.close()
                self.sleep(2 ** (attempt + 1))
        raise AssertionError("unreachable")


def read_events(gmail: Gmail, since: dt.date, until: dt.date | None, limit: int
                ) -> tuple[list[Event], list[dict[str, Any]], dict[str, int]]:
    events: list[Event] = []
    gaps: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    start = since - dt.timedelta(days=CONTEXT_DAYS)
    for source in SOURCES:
        # Gmail cuts after:/before: on Pacific dates; ask one day wider and cut on the Bangkok date below.
        query = f"{source['query']} after:{start - dt.timedelta(days=1):%Y/%m/%d}"
        if until:
            query += f" before:{until + dt.timedelta(days=2):%Y/%m/%d}"
        ids = gmail.search(query, limit)
        counts[source["platform"]] = len(ids)
        for message_id in ids:
            try:
                message = gmail.message(message_id)
            except urllib.error.HTTPError as exc:
                if exc.code != 404:
                    raise
                exc.close()
                counts["skipped_gone"] = counts.get("skipped_gone", 0) + 1  # deleted after the search
                continue
            mail = mail_from_api(message, source["platform"])
            if mail.date < start or (until and mail.date > until):
                continue
            parsed = parse_mail(mail, source)
            if isinstance(parsed, Event):
                events.append(parsed)
            elif parsed == "unparsed" and mail.date >= since:
                gaps.append({"platform": source["platform"], "date": mail.date.isoformat(), "subject": mail.subject})
    return events, gaps, counts


# ---------------------------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------------------------
STAGE_TH = {"ordered": "สั่ง/คุยงาน", "paid": "ลูกค้าจ่ายแล้ว", "sale": "ขายได้", "approved": "อนุมัติงานแล้ว",
            "payout": "โอนเข้าบัญชีแล้ว", "statement": "ใบแจ้งยอด", "ended": "ปิดสัญญา", "cancelled": "ยกเลิก"}
REASON_TH = {"paid_not_approved": "จ่ายแล้วแต่ยังไม่อนุมัติงาน", "approved_no_payout": "อนุมัติแล้วแต่ยังไม่โอนเข้าบัญชี"}


def fmt(amount: float | None, currency: str) -> str:
    if amount is None:
        return "?"
    text = f"{amount:,.2f}".rstrip("0").rstrip(".")
    return f"{text} {'บาท' if currency == 'THB' else currency}"


def build_report(orders: list[Order], matched: dict[str, Any], actions: list[dict[str, Any]],
                 stuck: list[dict[str, Any]], gaps: list[dict[str, Any]], unmatched_payouts: list[Event],
                 counts: dict[str, int], since: dt.date, today: dt.date, ledger_error: str | None,
                 dropped: int) -> dict[str, Any]:
    shown = [o for o in orders if o.last_date >= since]
    stuck_ids = {s["order"]: s for s in stuck}
    months: dict[str, dict[str, float]] = {}
    for order in shown:
        if order.gross is not None and order.revenue_date and order.revenue_date >= since:
            bucket = months.setdefault(order.revenue_date.strftime("%Y-%m"), {})
            bucket[order.currency] = round(bucket.get(order.currency, 0.0) + order.gross, 2)
    return {
        "schema": "income-mail-sync.v1",
        "today": today.isoformat(), "since": since.isoformat(),
        "mails": counts, "ledger_error": ledger_error, "dead_inquiries": dropped,
        "orders": [{
            "id": o.uid, "platform": o.platform, "ref": o.short_ref(), "buyer": o.buyer, "work": o.work,
            "work_type": work_type(o.platform, o.work)[0], "stage": o.stage,
            "stages": {k: v.isoformat() for k, v in sorted(o.stages.items(), key=lambda kv: kv[1])},
            "age_days": (today - o.last_date).days, "gross": o.gross, "net": o.net, "currency": o.currency,
            "ledger_row": int(matched[o.uid][0]["id"]) if o.uid in matched else None,
            "ledger_match": matched[o.uid][1] if o.uid in matched else None,
            "stuck": stuck_ids.get(o.uid, {}).get("reason"),
            "before_window": bool(o.revenue_date and o.revenue_date < since),
            "ambiguous": o.ambiguous,
        } for o in sorted(shown, key=lambda o: (o.platform, o.revenue_date or o.last_date))],
        "actions": actions, "stuck": stuck, "parser_gaps": gaps,
        "unmatched_payouts": [{"platform": e.platform, "date": e.date.isoformat(), "amount": e.amount,
                               "currency": e.currency, "ambiguous": e.ambiguous}
                              for e in unmatched_payouts if e.date >= since],
        "months": dict(sorted(months.items())),
    }


def render_text(report: dict[str, Any], *, public: bool = False, applied: list[str] | None = None) -> str:
    """The Thai summary. ``public`` leaves out buyer handles, full work titles and mail subjects."""
    lines = [f"# สถานะรายได้จากอีเมล ({report['today']})", "",
             f"ช่วงที่ดู: ตั้งแต่ {report['since']} · อีเมลที่อ่าน: "
             + ", ".join(f"{SOURCE_LABEL.get(k, k)} {v}" for k, v in report["mails"].items())]
    if report["ledger_error"]:
        lines.append(f"สมุดรายได้ (CRM ledger) อ่านไม่ได้: {report['ledger_error']} — ยังจับคู่กับสมุดไม่ได้")
    orders_by = {o["id"]: o for o in report["orders"]}
    for platform in [s["platform"] for s in SOURCES]:
        mine = [o for o in report["orders"] if o["platform"] == platform]
        if not mine:
            continue
        stages: dict[str, int] = {}
        for o in mine:
            stages[o["stage"]] = stages.get(o["stage"], 0) + 1
        lines += ["", f"## {SOURCE_LABEL[platform]} ({len(mine)} ออเดอร์)",
                  "ขั้น: " + ", ".join(f"{STAGE_TH.get(k, k)} {v}" for k, v in sorted(stages.items(),
                                                                                    key=lambda kv: STAGE_ORDER.get(kv[0], 0))), ""]
        lines.append("| ออเดอร์ | งาน | ขั้นล่าสุด | ยอด (ก่อนหัก) | สุทธิ | อายุ (วัน) | สมุดรายได้ |")
        lines.append("|---|---|---|---|---|---|---|")
        for o in mine:
            who = "" if public or not o["buyer"] else f" ({o['buyer']})"
            ledger = (f"แถว {o['ledger_row']}" if o["ledger_row"]
                      else "จ่ายก่อนช่วงที่ดู" if o["before_window"]
                      else "-" if o["stage"] in ("ordered", "statement", "ended", "cancelled") else "ยังไม่มี")
            if o["ledger_match"] and o["ledger_match"] != "key":
                ledger += " ~"
            if o["stuck"]:
                ledger += f" · ค้าง: {REASON_TH[o['stuck']]}"
            lines.append(f"| {o['ref']}{who} | {o['work_type']} | {STAGE_TH.get(o['stage'], o['stage'])} "
                         f"{list(o['stages'].values())[-1]} | {fmt(o['gross'], o['currency'])} | "
                         f"{fmt(o['net'], o['currency'])} | {o['age_days']} | {ledger} |")
    lines += ["", "## ค้าง"]
    if report["stuck"]:
        for s in report["stuck"]:
            o = orders_by.get(s["order"])
            if o:
                lines.append(f"- {SOURCE_LABEL[o['platform']]} {o['ref']} {o['work_type']}: {REASON_TH[s['reason']]} "
                             f"{s['days']} วัน ({fmt(o['gross'] or o['net'], o['currency'])})")
    else:
        lines.append("- ไม่มี")
    lines += ["", "## สมุดรายได้: ที่ต้องทำ"]
    names = {"add": "เพิ่มแถวใหม่", "mark_received": "ทำเครื่องหมายว่าได้รับเงินแล้ว",
             "check_received": "ตรวจก่อน: แถวที่จับคู่แบบใกล้เคียงยังไม่ได้ทำเครื่องหมายว่าได้รับเงิน",
             "check_add": "ตรวจก่อน: ยังไม่ได้จับคู่แต่มีแถวที่อาจลงไว้แล้ว (ไม่เพิ่มอัตโนมัติ)",
             "check_amount": "ยอดไม่ตรงกับอีเมล (จับคู่แบบใกล้เคียง ตรวจก่อน ไม่แก้อัตโนมัติ)",
             "fix_amount": "ยอดไม่ตรงกับอีเมล", "needs_owner": "ต้องให้เจ้าของดู"}
    if not report["actions"]:
        lines.append("- ไม่มี (ตรงกับอีเมลทั้งหมด)")
    for a in report["actions"]:
        o = orders_by.get(a["order"], {})
        ref = f"{SOURCE_LABEL[a['platform']]} {o.get('ref', '')} {o.get('work_type', '')}".strip()
        if a["action"] == "add":
            f = a["fields"]
            lines.append(f"- {names['add']}: {ref} {fmt(f['amount'], f['currency'])} วันที่ {f['revenue_date']}"
                         + ("" if public else f" (key {f['idempotency_key']})"))
        elif a["action"] == "check_add":
            lines.append(f"- {names['check_add']}: {ref} {fmt(a['amount'], a['currency'])} "
                         f"(แถวที่อาจเป็นออเดอร์นี้: {', '.join(str(r) for r in a['rows'])})")
        elif a["action"] in ("mark_received", "check_received"):
            lines.append(f"- {names[a['action']]}: {ref} (แถว {a['row']})")
        elif a["action"] in ("fix_amount", "check_amount"):
            how = ("ตรวจว่าเป็นออเดอร์เดียวกันก่อน" if a["action"] == "check_amount"
                   else "แก้ได้ด้วย --apply --fix-amounts (เพิ่มแถวส่วนต่าง)" if a["writable"]
                   else "ลดยอดไม่ได้ทาง API: crm-api ยังไม่มีประเภทแถวปรับยอด")
            lines.append(f"- {names[a['action']]}: {ref} แถว {a['row']} สมุด {fmt(a['ledger'], a['currency'])} "
                         f"อีเมล {fmt(a['mail'], a['currency'])} (ต่าง {a['diff']:+,.2f}) · {how}")
        else:
            lines.append(f"- {names['needs_owner']}: {ref} — ไม่มีแถวในสมุดและอีเมลไม่บอกยอดก่อนหัก")
    ambiguous = [o for o in report["orders"] if o["ambiguous"]]
    if ambiguous:
        lines += ["", "## จับคู่ไม่ได้แน่ชัด (ต้องให้เจ้าของดู)"]
        for o in ambiguous:
            lines.append(f"- {SOURCE_LABEL[o['platform']]} {o['ref']} {o['work_type']} {STAGE_TH.get(o['stage'], o['stage'])} "
                         f"{fmt(o['gross'] if o['gross'] is not None else o['net'], o['currency'])}")
    if report["unmatched_payouts"]:
        lines += ["", "## เงินโอนเข้าบัญชีที่จับคู่ออเดอร์ไม่ได้"]
        for p in report["unmatched_payouts"]:
            lines.append(f"- {SOURCE_LABEL.get(p['platform'], p['platform'])} {p['date']} {fmt(p['amount'], p['currency'])}"
                         + (" (เข้าได้กับหลายออเดอร์ ไม่จับคู่)" if p.get("ambiguous") else ""))
    lines += ["", "## ยอดตามเดือน (ยอดที่ลูกค้าจ่าย ก่อนหักค่าธรรมเนียม)"]
    for month, totals in report["months"].items():
        lines.append(f"- {month}: " + ", ".join(fmt(v, k) for k, v in sorted(totals.items())))
    if report["parser_gaps"]:
        lines += ["", f"## อีเมลที่อ่านไม่ออก ({len(report['parser_gaps'])})"]
        if public:
            per: dict[str, int] = {}
            for g in report["parser_gaps"]:
                per[g["platform"]] = per.get(g["platform"], 0) + 1
            lines.append("- " + ", ".join(f"{SOURCE_LABEL.get(k, k)} {v}" for k, v in per.items()))
        else:
            for g in report["parser_gaps"][:40]:
                lines.append(f"- {SOURCE_LABEL.get(g['platform'], g['platform'])} {g['date']}: {g['subject'][:120]}")
    if applied is not None:
        lines += ["", "## เขียนลงสมุดแล้ว"] + ([f"- {a}" for a in applied] or ["- ไม่มี"])
    lines += ["", "_สร้างโดย platform-ops-cli `infra/scripts/sync/income_mail_sync.py`; ~ = จับคู่แบบใกล้เคียง "
              "(ยอดต่างไม่เกิน 5%, วันที่ใกล้กัน)_"]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------------------------
# Writes: ledger, knowledge store, alert
# ---------------------------------------------------------------------------------------------
def apply_actions(ledger: Any, actions: list[dict[str, Any]], *, fix_amounts: bool) -> list[str]:
    done: list[str] = []
    for a in actions:
        if a["action"] == "add":
            outcome, row = ledger.add_revenue(a["fields"])
            done.append(f"add {a['fields']['idempotency_key']}: {outcome} (row {row.get('id')})")
        elif a["action"] == "mark_received":
            ledger.update_revenue(a["row"], {"received": True})
            done.append(f"received row {a['row']}")
        elif a["action"] == "fix_amount" and fix_amounts:
            if not a["writable"]:
                done.append(f"blocked row {a['row']}: a decrease needs an adjustment entry type in crm-api")
                continue
            outcome, row = ledger.add_revenue({
                "source_type": "other", "source_name": "Amount correction from the platform mails",
                "amount": a["diff"], "currency": a["currency"], "revenue_date": a["revenue_date"],
                "description": f"Correction of revenue row {a['row']}: the mail says {a['mail']}, the row {a['ledger']}",
                "notes": f"Adjusts revenue row {a['row']} (key {a['row_key']}); booked by income_mail_sync",
                "received": True, "idempotency_key": f"{a['platform']}-mail-v1:fix:{a['row']}",
            })
            done.append(f"top-up for row {a['row']}: {outcome} (row {row.get('id')})")
    return done


def book_order(ledger: Any, orders: list[Order], actions: list[dict[str, Any]], order_id: str) -> str:
    """Add the one reported order the owner confirmed (--book), under its own new key, once."""
    found = [o for o in orders if order_id in (o.uid, o.id)]
    if len(found) != 1:
        return (f"book {order_id}: refused, " + ("the id fits several orders; use <platform>:<id>" if found
                                                 else "no such order"))
    order = found[0]
    planned = {a["order"]: a["action"] for a in actions}
    if planned.get(order.uid) not in ("check_add", "add"):
        return f"book {order_id}: refused, not a reported check_add order"
    key = order_key(order)
    rows, _totals = ledger.revenue_all()
    if any(same_order_key(order, str(r.get("idempotency_key") or "")) for r in rows):
        return f"book {order_id}: refused, this order is already booked ({key} or an older key for it)"
    ref = slug(order.ref) if order.ref else None
    if ref and ref != "unknown":
        named = [int(r["id"]) for r in rows if (r.get("entry_type") or "revenue") == "revenue" and ref in row_handles(r)]
        if named:
            return (f"book {order_id}: refused, ledger row(s) {named} already name this order code; "
                    "fix that row instead of adding another")
    outcome, row = ledger.add_revenue(add_fields(order))
    return f"book {key}: {outcome} (row {row.get('id')})"


def publish(store: Any, text: str) -> int:
    from knowledge_store import StoreConflict  # noqa: PLC0415

    for _attempt in range(2):
        current = store.get(STATUS_PATH)
        try:
            return store.put(STATUS_PATH, text.encode("utf-8"), if_version=current[1] if current else 0)
        except StoreConflict:
            continue
    raise RuntimeError("the status document changed twice while it was written")


def alert_items(report: dict[str, Any], today: dt.date) -> dict[str, str]:
    """key -> Thai line, for payments of the last 7 days and every stuck order."""
    items: dict[str, str] = {}
    for o in report["orders"]:
        for stage in ("paid", "sale", "payout"):
            when = o["stages"].get(stage)
            if when and (today - dt.date.fromisoformat(when)).days <= 7:
                amount = o["gross"] if stage != "payout" else (o["net"] or o["gross"])
                items[f"{stage}:{o['id']}"] = (f"{SOURCE_LABEL[o['platform']]} {o['ref']} {o['work_type']}: "
                                              f"{STAGE_TH[stage]} {fmt(amount, o['currency'])} ({when})")
    for s in report["stuck"]:
        o = next((x for x in report["orders"] if x["id"] == s["order"]), None)
        if o:
            items[f"stuck:{s['order']}:{s['reason']}"] = (f"ค้าง {SOURCE_LABEL[o['platform']]} {o['ref']} "
                                                         f"{o['work_type']}: {REASON_TH[s['reason']]} {s['days']} วัน")
    return items


def send_alert(report: dict[str, Any], today: dt.date, *, state_file: Path | None = None,
               queue: Callable[[dict[str, Any]], tuple[str, Any]] | None = None) -> str:
    state_file = state_file or STATE_FILE
    try:
        state = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    notified = set(state.get("notified", []))
    items = alert_items(report, today)
    new = {k: v for k, v in items.items() if k not in notified}
    if not new:
        return "nothing new"
    if state.get("last_alert") == today.isoformat():
        return "already alerted today"
    adds = sum(1 for a in report["actions"] if a["action"] == "add")
    message = "\n".join(["รายได้ใหม่หรือออเดอร์ค้างจากอีเมล:", *[f"• {line}" for line in new.values()],
                         *([f"สมุดรายได้: ยังไม่ได้ลง {adds} ออเดอร์"] if adds else []),
                         f"สรุปเต็ม: knowledge-base {STATUS_PATH}"])
    fields = {"title": "Income watch: รายได้และออเดอร์ค้าง", "message": message[:7900],
              "notification_type": NOTIFICATION_TYPE,
              "severity": "warning" if any(k.startswith("stuck:") for k in new) else "info",
              "channel": "console", "metadata": {"source": "income_mail_sync", "items": len(new)},
              "dedupe_key": f"income-watch:{today.isoformat()}"}
    queue = queue or _queue_notification
    outcome, _entry = queue(fields)
    state_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    state_file.write_text(json.dumps({"notified": sorted(notified | set(items)), "last_alert": today.isoformat()},
                                     indent=1), encoding="utf-8")
    return f"alert {outcome} ({len(new)} items)"


def _queue_notification(fields: dict[str, Any]) -> tuple[str, Any]:
    import notifications_store as ns  # noqa: PLC0415
    from task_store import ClientConfigError, automation_token  # noqa: PLC0415

    try:
        url = ns.notifications_api_url()
    except ClientConfigError:
        url = NOTIFICATIONS_FALLBACK
    store = ns.ApiNotificationsStore(url, automation_token(NOTIFICATIONS_AUTOMATION))
    return store.queue(fields)


# ---------------------------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------------------------
def run(args: argparse.Namespace, *, gmail: Gmail | None = None, ledger: Any = None,
        store: Any = None, queue: Callable[..., Any] | None = None) -> tuple[dict[str, Any], str]:
    today = dt.datetime.now(BANGKOK).date() if args.today is None else dt.date.fromisoformat(args.today)
    since = dt.date.fromisoformat(args.since) if args.since else today - dt.timedelta(days=60)
    until = dt.date.fromisoformat(args.until) if args.until else None
    gmail = gmail or Gmail()
    events, gaps, counts = read_events(gmail, since, until, args.max_messages)
    orders, unmatched_payouts, dropped = build_orders(events, today)
    rows: list[dict[str, Any]] = []
    ledger_error = None
    try:
        if ledger is None:
            import crm_ledger  # noqa: PLC0415
            ledger = crm_ledger.open_crm_ledger()
        # The whole ledger: add blocking and own-key checks must see old rows too; --since limits mails only.
        rows, _totals = ledger.revenue_all()
    except Exception as exc:  # noqa: BLE001 - the mail report is still useful without the ledger
        ledger_error = type(exc).__name__ + (f" {getattr(exc, 'status', '')}" if hasattr(exc, "status") else "")
        ledger = None
    matched = match_ledger(orders, rows) if ledger is not None else {}
    actions = plan_actions(orders, matched, since, rows) if ledger is not None else []
    stuck = stuck_list(orders, matched, today)
    report = build_report(orders, matched, actions, stuck, gaps, unmatched_payouts, counts, since, today,
                          ledger_error, dropped)
    applied = None
    if args.apply and ledger is not None and args.book is not None:
        applied = [book_order(ledger, orders, actions, args.book)]
        report["applied"] = applied
    elif args.apply and ledger is not None:
        applied = apply_actions(ledger, actions, fix_amounts=args.fix_amounts)
        report["applied"] = applied
    report["mode"] = "apply" if args.apply else "dry-run"
    text = render_text(report, applied=applied)
    if args.publish:
        target = store
        if target is None:
            import knowledge_store  # noqa: PLC0415
            target = knowledge_store.open_store(diary=False)
        if target is None:
            report["published"] = "skipped: the knowledge store is not configured"
        else:
            report["published"] = f"version {publish(target, render_text(report, public=True))}"
    if args.alert:
        report["alert"] = send_alert(report, today, queue=queue)
    return report, text


def parse_args(argv: Iterable[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--since", help="first mail date YYYY-MM-DD (default: 60 days ago)")
    parser.add_argument("--until", help="last mail date YYYY-MM-DD")
    parser.add_argument("--today", help=argparse.SUPPRESS)
    parser.add_argument("--apply", action="store_true", help="write the safe ledger actions")
    parser.add_argument("--fix-amounts", action="store_true", help="with --apply: amount corrections too")
    parser.add_argument("--book", metavar="PLATFORM:ORDER_ID",
                        help="with --apply: add only this reported check_add order (its own key), nothing else")
    parser.add_argument("--publish", action="store_true", help=f"write {STATUS_PATH} in the knowledge store")
    parser.add_argument("--alert", action="store_true", help="queue one alert a day when something is new")
    parser.add_argument("--json", action="store_true", help="print JSON instead of the Thai summary")
    parser.add_argument("--max-messages", type=int, default=1000, help="mails read per platform (default 1000)")
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.fix_amounts and not args.apply:
        parser.error("--fix-amounts needs --apply")
    if args.book is not None and not args.book.strip():
        parser.error("--book needs an order id")
    if args.book is not None and not args.apply:
        parser.error("--book needs --apply")
    return args


def main(argv: Iterable[str] | None = None) -> int:
    args = parse_args(argv)
    report, text = run(args)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=1))
    else:
        print(text, end="")
        for key in ("published", "alert"):
            if key in report:
                print(f"{key}: {report[key]}")
    return 1 if report["ledger_error"] and args.apply else 0


if __name__ == "__main__":
    raise SystemExit(main())
