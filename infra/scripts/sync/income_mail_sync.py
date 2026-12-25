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
    python3 income_mail_sync.py --revenue-report      # also the Revenue Tracker page from the ledger
    python3 income_mail_sync.py --apply --adjust 12 --to 9500 --reason "..."  # one owner-confirmed correction

Mail stages: ordered (an order or offer exists), paid (the buyer paid, gross), approved (the work
was approved, net), payout (money sent to the bank, often batched), sale (a shop sale),
statement (a monthly bill), ended (a contract closed). New platforms are rows in SOURCES.

Ledger rules: dry run is the default. ``--apply`` writes only safe actions: a new revenue row for
a clearly parsed paid order that matches no row (key ``<platform>-mail-v1:<ref>``) and
``received=true`` once the order is approved or paid out. An amount that differs from the mail
is only reported unless ``--fix-amounts`` is given. A correction, up or down, is a signed entry on
``POST /ledger/adjustments`` against the ROOT revenue row (never a top-up or adjustment row); the
answer's ``adjusted.net_amount`` must equal the target, else the decision is ``failed``. 404/409
answers are refused with their code; 503, 5xx, a timeout or a lost connection are refused as
"ledger not ready / unknown result" with no second write of any kind. Right before each POST the
row and its adjustments are read again and the delta is target minus that fresh net (nothing when
it is already there). Keys start with ``adj:``; old top-up rows still count as corrections, but a
row that has any is refused ("row has legacy top-up rows; correct them first") because the API net
does not include them.
Automatic amount fixes stay report-only (check_amount) when several orders map to one row or when
the newest correction on the row is an owner ``--adjust``. Nothing is ever written as a fake refund. Known limit: one writer at a time. The server does not
take an expected net, so a correction someone else posts between that fresh read and the POST
is not seen; run one income watcher (and no hand edits of the same row) at a time.
``--adjust ROW --to TARGET --reason TEXT`` (with ``--apply``) sets one row's net to an absolute
amount (delta = target minus the fresh net, nothing when already there, so a re-run after an
unknown result never applies twice) with one owner-confirmed adjustment of
any row and nothing else.

Every planned action, written or not, becomes a decision record (rule that fired, outcome,
evidence ids, policy version ``POLICY_VERSION``) appended to the owner-only JSONL
``~/.local/state/income-watch/decisions.jsonl``; an identical decision is written once a day.
Known exceptions live in the owner's ``~/.config/income-watch/exceptions.yaml`` (example:
``infra/templates/income-watch/exceptions.example.yaml``): ``ignore`` drops an order or ledger
row from the review lists; ``not_revenue_this_year`` (ledger ``row`` ids only, so it holds after
the mails age out of the window) also leaves the row out of that year's totals. A missing or
broken file is a warning, never a failed run.

``--revenue-report`` renders the Revenue Tracker (``REVENUE_PATH``) from the whole ledger: yearly
totals per currency (adjustments and refunds signed), received or not, THB per month and work
type, the USD rows, and what still needs a look from this run's findings. ``--publish`` writes it
to the knowledge store too. It names work types and amounts, never buyers.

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
from decimal import ROUND_HALF_UP, Decimal
from email.utils import parseaddr
from pathlib import Path
from typing import Any, Callable, Iterable
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "utils"))

BANGKOK = ZoneInfo("Asia/Bangkok")
GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"
STATUS_PATH = "opportunities/planning/INCOME-STATUS.md"
REVENUE_PATH = "projects/money/finance/book-finance/reports/REVENUE.md"
STATE_FILE = Path(os.environ.get("INCOME_WATCH_STATE")
                  or Path.home() / ".local" / "state" / "income-watch" / "state.json")
# Bump when a write rule, a reason or an outcome changes meaning: the decision ids change with it.
POLICY_VERSION = "income-policy-v1"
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
        # fastwork.co is closing and sellers move to fastwork.com, whose sender address is not known yet:
        # the whole new domain is searched, and what no rule reads is reported as unread.
        "query": "from:(hello@fastwork.co OR fastwork.com)",
        "senders": ("hello@fastwork.co", "fastwork.com"),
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
    sender: str = ""  # the bare address of the From header, lower case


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
    sender = parseaddr(headers.get("from", ""))[1].lower()
    return Mail(message["id"], platform, date, headers.get("subject", ""), message_text(message), sender)


def from_source(mail: Mail, source: dict[str, Any]) -> bool:
    """Whether the sender is one the source names: a full address, or a domain with its subdomains.

    Gmail matches ``from:`` on words, so a lookalike (fastwork.com.example.org) can come back too."""
    allowed = source.get("senders")
    if not allowed:
        return True
    domain = mail.sender.rpartition("@")[2]
    return any(mail.sender == name if "@" in name else domain == name or domain.endswith("." + name)
               for name in allowed)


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
    # A ledger row that several orders map to (two Upwork milestones with the same name share an id)
    # is never corrected automatically: each would pull it to its own amount, run after run.
    per_row: dict[int, int] = {}
    for order in orders:
        shared_hit = matched.get(order.uid) if order.has_money else None
        if shared_hit:
            per_row[int(shared_hit[0]["id"])] = per_row.get(int(shared_hit[0]["id"]), 0) + 1
    by_id = {int(r["id"]): r for r in rows or []}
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
        root = root_row(row, by_id)
        booked = effective_amount(root, rows or [])
        if order.gross is not None and abs(booked - order.gross) >= DIFF_MIN:
            diff = round(order.gross - booked, 2)
            # Corrected only on this tool's own key for the order; any other match is shown for review.
            # Always on the root revenue row: the adjustment API takes no top-up or adjustment row.
            kind = "fix_amount" if own_row(order, row) else "check_amount"
            if kind == "fix_amount" and per_row.get(int(row["id"]), 0) > 1:
                kind, how = "check_amount", "shared row (several orders map to it)"
            elif kind == "fix_amount" and latest_is_owner_adjustment(root, rows or []):
                kind, how = "check_amount", "owner --adjust is the latest correction"
            actions.append({"action": kind, "order": order.uid, "platform": order.platform,
                            "row": int(root["id"]), "ledger": booked, "mail": order.gross,
                            "diff": diff, "currency": order.currency, "how": how,
                            "writable": True, "revenue_date": order.revenue_date.isoformat(),
                            "seq": correction_count(root, rows or []) + 1,
                            "row_key": root.get("idempotency_key")})
    return actions


TOPUP_KEY = re.compile(r"^[a-z]+-mail-v1:fix:(\d+)(?::\d+)?(?::to-[0-9.]+)?$")


def source_row_id(row: dict[str, Any]) -> int | None:
    """The revenue row a correction belongs to: ``adjusts_revenue_id`` of an adjustment (or refund),
    or the row named in this tool's top-up key; None for a row that corrects nothing."""
    if (row.get("entry_type") or "revenue") != "revenue":
        try:
            return int(row.get("adjusts_revenue_id") or 0) or None
        except (TypeError, ValueError):
            return None
    found = TOPUP_KEY.match(str(row.get("idempotency_key") or ""))
    return int(found.group(1)) if found else None


def _corrects(other: dict[str, Any], row_id: int) -> bool:
    """True when ``other`` is an adjustment or a top-up of row ``row_id`` (refunds are not corrections)."""
    if (other.get("entry_type") or "revenue") not in ("revenue", "adjustment"):
        return False
    return source_row_id(other) == int(row_id)


MAX_CHAIN = 10  # corrections of corrections followed this deep at most (a cycle stops sooner)


def root_row(row: dict[str, Any], by_id: dict[int, dict[str, Any]]) -> dict[str, Any]:
    """The revenue row at the start of a correction chain (an adjustment of a top-up of a row ends at
    that row). A missing source or a cycle stops at the last row reached."""
    current, seen = row, {int(row["id"])}
    for _depth in range(MAX_CHAIN):
        source = source_row_id(current)
        if source is None or source in seen or source not in by_id:
            break
        seen.add(source)
        current = by_id[source]
    return current


def chain_ids(row: dict[str, Any], by_id: dict[int, dict[str, Any]]) -> list[int]:
    """The ids from ``row`` up its correction chain to the root (same guard as root_row). A row is
    out of a year when any id here is excluded, so an excluded row takes its descendants with it."""
    ids, current = [int(row["id"])], row
    for _depth in range(MAX_CHAIN):
        source = source_row_id(current)
        if source is None or source in ids or source not in by_id:
            break
        ids.append(source)
        current = by_id[source]
    return ids


def _corrections_of(row: dict[str, Any], rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Adjustments and top-ups whose chain ends at ``row`` (refunds and disputes are not corrections)."""
    by_id = {int(r["id"]): r for r in rows}
    by_id.setdefault(int(row["id"]), row)
    return [other for other in rows if str(other.get("id")) != str(row["id"])
            and (other.get("entry_type") or "revenue") in ("revenue", "adjustment")
            and source_row_id(other) is not None and int(root_row(other, by_id)["id"]) == int(row["id"])]


def _points_at(other: dict[str, Any], row_id: int, by_id: dict[int, dict[str, Any]]) -> bool:
    """True when ``other``'s adjusts_revenue_id chain (not a top-up key) reaches ``row_id``."""
    seen: set[int] = set()
    current = other
    for _depth in range(MAX_CHAIN):
        try:
            source = int(current.get("adjusts_revenue_id") or 0)
        except (TypeError, ValueError):
            return False
        if not source or source in seen:
            return False
        if source == int(row_id):
            return True
        seen.add(source)
        if source not in by_id:
            return False
        current = by_id[source]
    return False


def _api_net_rows(row: dict[str, Any], rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_id = {int(r["id"]): r for r in rows}
    return [o for o in rows if str(o.get("id")) != str(row["id"]) and _points_at(o, int(row["id"]), by_id)]


def ledger_net(row: dict[str, Any], rows: list[dict[str, Any]]) -> float:
    """The root row's net as the adjustment API computes it (``adjusted.net_amount`` and its
    below-zero check): its amount plus EVERY row whose adjusts_revenue_id chain leads to it,
    adjustments, refunds, disputes and dispute fees, signed as stored. Old top-up revenue rows
    (linked by key only) are separate rows there."""
    return round(float(row.get("amount") or 0) + sum(float(o.get("amount") or 0) for o in _api_net_rows(row, rows)), 2)


LEGACY_TOP_UPS = "row has legacy top-up rows; correct them first"


def legacy_top_ups(row: dict[str, Any], rows: list[dict[str, Any]]) -> list[int]:
    """Ids of old top-up revenue rows (``<platform>-mail-v1:fix:...`` keys) whose chain ends at ``row``."""
    by_id = {int(r["id"]): r for r in rows}
    return [int(o["id"]) for o in rows if str(o.get("id")) != str(row["id"])
            and (o.get("entry_type") or "revenue") == "revenue" and TOPUP_KEY.match(str(o.get("idempotency_key") or ""))
            and int(root_row(o, by_id)["id"]) == int(row["id"])]


def adjustment_count(row: dict[str, Any], rows: list[dict[str, Any]]) -> int:
    """Adjustment entries already on the root (the sequence of owner correction keys)."""
    return sum(1 for o in _api_net_rows(row, rows) if o.get("entry_type") == "adjustment")


def correction_count(row: dict[str, Any], rows: list[dict[str, Any]]) -> int:
    return len(_corrections_of(row, rows))


def correction_key(platform: str, row_id: int, seq: int, target: float) -> str:
    """The adjustment key of the ``seq``-th automatic correction of a root row to ``target`` (crm-api
    wants ``adj:`` keys, at most 200 characters). The sequence keeps a path such as 1,000 -> 1,200 ->
    1,100 -> 1,200 from reusing an old key; a retry is caught before any write because the freshly read
    row already equals the target. Older keys (``<platform>-mail-v1:fix|adjust:...``) are still read
    as corrections."""
    return f"adj:{platform}-mail-v1:{int(row_id)}:{int(seq)}:to-{float(target):.2f}"[:200]


def effective_amount(row: dict[str, Any], rows: list[dict[str, Any]]) -> float:
    """A revenue row's amount with its corrections (adjustments and top-ups) added."""
    total = float(row.get("amount") or 0) + sum(float(o.get("amount") or 0) for o in _corrections_of(row, rows))
    return round(total, 2)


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
# Known exceptions (the owner's private file)
# ---------------------------------------------------------------------------------------------
EXCEPTION_ACTIONS = ("ignore", "not_revenue_this_year")


def exceptions_path() -> Path:
    return Path(os.environ.get("INCOME_WATCH_EXCEPTIONS")
                or Path.home() / ".config" / "income-watch" / "exceptions.yaml")


def _exception_problem(item: Any) -> str | None:
    if not isinstance(item, dict):
        return "not a mapping"
    if any(not isinstance(key, str) for key in item):
        return "every field name must be text"
    if ("order" in item) == ("row" in item):
        return "needs exactly one of 'order' or 'row'"
    if "order" in item and (isinstance(item["order"], bool) or not isinstance(item["order"], (str, int))
                            or not str(item["order"]).strip()):
        return "'order' is empty"
    if "row" in item and (isinstance(item["row"], bool) or not isinstance(item["row"], int) or item["row"] <= 0):
        return "'row' must be a positive ledger row id"
    if item.get("action") not in EXCEPTION_ACTIONS:
        return "'action' must be one of " + ", ".join(EXCEPTION_ACTIONS)
    if not isinstance(item.get("reason"), str) or not item["reason"].strip():
        return "'reason' is missing"
    year = item.get("year")
    if year is not None and (isinstance(year, bool) or not isinstance(year, int) or not 2000 <= year <= 2100):
        return "'year' must be a year such as 2026"
    unknown = set(item) - {"order", "row", "action", "reason", "year"}
    if unknown:
        return "unknown field(s) " + ", ".join(sorted(unknown))
    return None


def load_exceptions(path: Path | None = None) -> tuple[list[dict[str, Any]], list[str]]:
    """(valid entries, warnings). A missing file is no exceptions; a broken one is a warning, never an error."""
    path = path or exceptions_path()
    try:
        if not path.is_file():
            return [], []
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return [], [f"exceptions file cannot be read ({type(exc).__name__}); ignored"]
    try:
        import yaml  # noqa: PLC0415 - only when the owner keeps a file
    except ImportError:
        return [], ["exceptions file needs PyYAML (python3-yaml); ignored"]
    try:
        data = yaml.safe_load(raw)
    except Exception:  # noqa: BLE001 - YAMLError, or ValueError for an unquoted impossible date (2030-02-30)
        return [], ["exceptions file is not valid YAML; ignored"]
    if data is None:
        return [], []
    items = data.get("exceptions") if isinstance(data, dict) else data
    if not isinstance(items, list):
        return [], ["exceptions file: expected a list under 'exceptions'; ignored"]
    entries: list[dict[str, Any]] = []
    warnings: list[str] = []
    for number, item in enumerate(items, start=1):
        try:
            problem = _exception_problem(item)
            if problem is None:
                entry = {"action": item["action"], "reason": item["reason"].strip()}
                if "order" in item:
                    entry["order"] = str(item["order"]).strip()
                else:
                    entry["row"] = int(item["row"])
                if item.get("year") is not None:
                    entry["year"] = int(item["year"])
        except Exception:  # noqa: BLE001 - any odd value is one skipped entry, never a failed run
            problem = "cannot be read"
        if problem:
            warnings.append(f"exceptions file entry {number}: {problem}; skipped")
            continue
        if "order" in entry and entry["action"] == "not_revenue_this_year":
            warnings.append(f"exceptions file entry {number}: not_revenue_this_year needs the ledger 'row'; "
                            "an order only silences the review lists (kept as ignore)")
            entry["action"] = "ignore"
        entries.append(entry)
    return entries, warnings


def _order_tokens(order: Order) -> set[str]:
    return {t.lower() for t in (order.uid, order.id, order.ref or "", order.short_ref()) if t}


def exception_for(entries: list[dict[str, Any]], order: Order | None, row_ids: Iterable[int | None]
                  ) -> dict[str, Any] | None:
    """The first entry that names this order (uid, id, code or short ref) or one of these ledger rows."""
    rows = {int(r) for r in row_ids if r is not None}
    for entry in entries:
        if "order" in entry and order is not None and entry["order"].lower() in _order_tokens(order):
            return entry
        if "row" in entry and entry["row"] in rows:
            return entry
    return None


def apply_exceptions(entries: list[dict[str, Any]], orders: list[Order], matched: dict[str, Any],
                     actions: list[dict[str, Any]]
                     ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """(kept actions, excepted actions, order uid -> entry). An excepted action carries its entry
    under ``exception``; it is neither listed for review nor written."""
    by_uid = {o.uid: o for o in orders}
    per_order: dict[str, dict[str, Any]] = {}
    for order in orders:
        hit = matched.get(order.uid)
        entry = exception_for(entries, order, [int(hit[0]["id"])] if hit else [])
        if entry:
            per_order[order.uid] = entry
    kept: list[dict[str, Any]] = []
    excepted: list[dict[str, Any]] = []
    for action in actions:
        entry = per_order.get(action["order"]) or exception_for(entries, by_uid.get(action["order"]),
                                                                [action.get("row")])
        if entry:
            action["exception"] = entry
            excepted.append(action)
        else:
            kept.append(action)
    return kept, excepted, per_order


def excluded_from_year(entry: dict[str, Any] | None, year: int | None) -> bool:
    """True when an exception keeps something out of ``year``'s totals."""
    return bool(entry and entry["action"] == "not_revenue_this_year" and year is not None
                and entry.get("year", year) == year)


# ---------------------------------------------------------------------------------------------
# Decision log (private JSONL)
# ---------------------------------------------------------------------------------------------
WRITE_ACTIONS = ("add", "mark_received", "fix_amount")
NEEDS_OWNER_WHY_TH = {"the amount comes only from an offer mail": "ยอดมาจากอีเมลข้อเสนองานเท่านั้น",
                      "no ledger row and the gross amount is not in the mails": "ไม่มีแถวในสมุดและอีเมลไม่บอกยอดก่อนหัก"}


def decisions_path() -> Path:
    return Path(os.environ.get("INCOME_WATCH_DECISIONS")
                or Path.home() / ".local" / "state" / "income-watch" / "decisions.jsonl")


def decision_id(order_uid: str, action: str, extra: str = "") -> str:
    """Stable for one order, action and policy version (``extra`` separates one-off owner writes)."""
    return hashlib.sha256(f"{POLICY_VERSION}|{order_uid}|{action}|{extra}".encode("utf-8")).hexdigest()[:16]


def action_reason(action: dict[str, Any]) -> str:
    """The rule that fired, in words (no buyer names, no mail text)."""
    kind = action["action"]
    if kind == "add":
        return "add: no blocking row (a)(b)(c)(d)"
    if kind == "check_add":
        return "check_add: ledger rows may already hold it " + str(action.get("rows", []))
    if kind == "mark_received":
        return "mark_received: own key, order approved or paid out"
    if kind == "check_received":
        return f"check_received: {action.get('how')} match, not the tool's own key"
    if kind == "fix_amount":
        return "fix_amount: own key, mail amount differs (" + ("increase" if action["diff"] > 0 else "decrease") + ")"
    if kind == "check_amount":
        how = action.get("how") or ""
        return ("check_amount: older key, not the tool's own" if how == "key"
                else f"check_amount: {how} match only")
    if kind == "needs_owner":
        return f"needs_owner: {action.get('why')}"
    return kind


def _evidence(order: Order | None, rows: Iterable[Any]) -> dict[str, list[Any]]:
    mails = sorted({e.mail_id for e in order.events if e.mail_id}) if order else []
    return {"mails": mails, "rows": sorted({int(r) for r in rows if r is not None})}


def decision_record(*, order_uid: str, platform: str, action: str, outcome: str, reason: str, ref: str | None,
                    now: dt.datetime, mode: str, evidence: dict[str, list[Any]], risk: str, extra: str = "",
                    key: str | None = None) -> dict[str, Any]:
    return {"key": key, "decision_id": decision_id(order_uid, action, extra), "time": now.isoformat(timespec="seconds"),
            "day": now.date().isoformat(), "order": order_uid, "ref": ref, "platform": platform, "action": action,
            "outcome": outcome, "reason": reason, "evidence": evidence, "policy_version": POLICY_VERSION,
            "risk": risk, "mode": mode}


def build_decisions(actions: list[dict[str, Any]], orders: list[Order], matched: dict[str, Any], *,
                    mode: str, now: dt.datetime) -> list[dict[str, Any]]:
    """One record per planned action: written / failed (written, result not the target) / refused (by
    the ledger) / report_only / skipped."""
    by_uid = {o.uid: o for o in orders}
    records = []
    for action in actions:
        kind = action["action"]
        order = by_uid.get(action["order"])
        hit = matched.get(action["order"])
        reason = action_reason(action)
        if action.get("exception"):
            entry = action["exception"]
            outcome = "skipped"
            reason = f"known exception ({entry['action']}): {entry['reason'][:160]} / {reason}"
        elif action.get("outcome"):
            outcome = action["outcome"]
            reason += f"; {action['result']}" if action.get("result") else ""
        elif kind in WRITE_ACTIONS:
            outcome = "skipped"
            reason += "; dry run" if mode == "dry-run" else "; not part of this run"
        else:
            outcome = "report_only"
        records.append(decision_record(
            order_uid=action["order"], platform=action["platform"], action=kind, outcome=outcome, reason=reason,
            ref=order.short_ref() if order else None, now=now, mode=mode,
            evidence=_evidence(order, [action.get("row"), *(action.get("rows") or []),
                                       int(hit[0]["id"]) if hit else None]),
            risk="low" if kind in WRITE_ACTIONS else "needs_owner", key=action.get("key")))
    return records


def _read_log(path: Path) -> list[dict[str, Any]]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return []
    out = []
    for line in lines:
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            out.append(item)
    return out


def append_decisions(records: list[dict[str, Any]], path: Path | None = None) -> int:
    """Append to the owner-only JSONL (dir 0700, file 0600). A decision with the same id and outcome
    already logged that day is not written again. Returns the number of lines written."""
    path = path or decisions_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)  # nosemgrep: insecure-file-permissions -- owner-only dir (stricter than 0o644)
    seen = {(r.get("decision_id"), r.get("outcome"), r.get("day")) for r in _read_log(path)}
    fresh = []
    for record in records:
        key = (record["decision_id"], record["outcome"], record["day"])
        if key not in seen:
            seen.add(key)
            fresh.append(record)
    descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
        for record in fresh:
            handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
    os.chmod(path, 0o600)
    return len(fresh)


def log_decisions(records: list[dict[str, Any]], path: Path | None = None) -> dict[str, Any]:
    """Log the run's decisions and return the summary for the reports (counts of this run, last writes)."""
    path = path or decisions_path()
    summary: dict[str, Any] = {"counts": {}, "logged": 0, "last_writes": []}
    for record in records:
        summary["counts"][record["outcome"]] = summary["counts"].get(record["outcome"], 0) + 1
    try:
        summary["logged"] = append_decisions(records, path)
        history = _read_log(path)
    except OSError as exc:
        summary["error"] = f"decision log not written ({type(exc).__name__})"
        history = records
    writes = [r for r in history if r.get("outcome") == "written"]
    summary["last_writes"] = [{k: r.get(k) for k in ("time", "platform", "action", "ref")} for r in writes[-5:]][::-1]
    return summary


OUTCOME_TH = {"written": "เขียนแล้ว", "failed": "เขียนแล้วแต่ผลไม่ตรง", "refused": "ถูกปฏิเสธ", "report_only": "รายงานอย่างเดียว", "skipped": "ข้าม"}
ACTION_TH = {"add": "เพิ่มแถว", "mark_received": "ทำเครื่องหมายได้รับเงิน", "fix_amount": "แก้ยอด",
             "book": "ลงออเดอร์ที่เจ้าของยืนยัน", "adjust": "ปรับยอดตามที่เจ้าของยืนยัน"}


def render_decisions(summary: dict[str, Any]) -> list[str]:
    """The public 'latest decisions' section: counts and the last writes (platform, action, short ref)."""
    counts = summary.get("counts") or {}
    lines = ["", "## การตัดสินใจล่าสุด",
             "รอบนี้: " + (" · ".join(f"{OUTCOME_TH[k]} {counts[k]}" for k in OUTCOME_TH if k in counts) or "ไม่มี")]
    if summary.get("error"):
        lines.append(f"- บันทึกการตัดสินใจไม่สำเร็จ: {summary['error']}")
    lines.append("เขียนลงสมุดล่าสุด:")
    for item in summary.get("last_writes") or []:
        lines.append(f"- {str(item.get('time') or '')[:16].replace('T', ' ')} "
                     f"{SOURCE_LABEL.get(item.get('platform'), item.get('platform'))} "
                     f"{ACTION_TH.get(item.get('action'), item.get('action'))} {item.get('ref') or ''}".rstrip())
    if not summary.get("last_writes"):
        lines.append("- ยังไม่มี")
    return lines


# ---------------------------------------------------------------------------------------------
# Revenue Tracker (from the ledger)
# ---------------------------------------------------------------------------------------------
REVENUE_FRONTMATTER = ["title: Revenue Tracker", "aliases: [Revenue, Income Tracking, รายได้]",
                       "tags: [dashboard, revenue, income, tracking, financial]",
                       "description: รายได้จริงจากทุกช่องทาง สรุปจากบัญชีรายได้ (crm-income ledger)"]


def row_work_type(row: dict[str, Any]) -> str:
    text = f"{row.get('source_name') or ''} {row.get('description') or ''}"
    return work_type(row_platform(row) or "", text)[0]


def signed_amount(row: dict[str, Any]) -> float:
    """The amount as the ledger stores it. crm-api keeps refund, dispute and dispute_fee rows signed
    (SUM(amount) matches Stripe's cash, so a won dispute's reinstatement is positive): never re-signed."""
    return float(row.get("amount") or 0)


def revenue_summary(rows: list[dict[str, Any]], year: int, excluded: set[int] | None = None) -> dict[str, Any]:
    """Totals of one year from every ledger row. Every correction (adjustment, refund naming its row,
    this tool's top-up row) belongs to its source row: same month, year, work type, received status
    and exclusion. Rows in ``excluded`` are left out with their corrections."""
    excluded = excluded or set()
    by_id = {int(r["id"]): r for r in rows}
    out: dict[str, Any] = {"year": year, "totals": {}, "received": {}, "pending": {}, "months": {}, "types": {},
                           "foreign": [], "pending_rows": [], "rows": 0, "corrections": 0, "excluded": 0,
                           "not_reconciled": 0}
    pending: dict[int, dict[str, Any]] = {}

    def add(bucket: dict[Any, int], key: Any, cents: int) -> None:
        bucket[key] = bucket.get(key, 0) + cents
    for row in sorted(rows, key=lambda r: (str(r.get("revenue_date")), int(r["id"]))):
        base = root_row(row, by_id)
        corrective = base is not row
        day = dt.date.fromisoformat(str(base.get("revenue_date") or row.get("revenue_date"))[:10])
        if day.year != year:
            continue
        if excluded & set(chain_ids(row, by_id)):  # the row, any ancestor or the root is excluded
            out["excluded"] += 1
            continue
        amount = signed_amount(row)
        cents = int((Decimal(str(row.get("amount") or 0)) * 100).to_integral_value(ROUND_HALF_UP))
        currency = (row.get("currency") or base.get("currency") or "THB").upper()
        label = row_work_type(base)
        received = bool(base.get("received"))
        out["rows"] += 1
        out["corrections"] += corrective or (row.get("entry_type") or "revenue") != "revenue"
        add(out["totals"], currency, cents)  # exact cents; turned into amounts once, at the end
        add(out["received" if received else "pending"], currency, cents)
        if not received:
            item = pending.setdefault(int(base["id"]), {"row": int(base["id"]), "date": day.isoformat(),
                                                        "type": label, "amount": 0, "currency": currency})
            item["amount"] += cents
        if not row.get("cash_reconciled"):
            out["not_reconciled"] += 1
        if currency == "THB":
            add(out["months"].setdefault(day.strftime("%Y-%m"), {}), label, cents)
            add(out["types"], label, cents)
        else:
            out["foreign"].append({"row": int(row["id"]), "date": day.isoformat(), "type": label, "amount": amount,
                                   "currency": currency, "received": received,
                                   "entry_type": row.get("entry_type") or "revenue"})
    def money_of(bucket: dict[Any, int]) -> dict[Any, float]:
        return {k: float(Decimal(v) / 100) for k, v in bucket.items()}

    for name in ("totals", "received", "pending", "types"):
        out[name] = money_of(out[name])
    out["months"] = {month: money_of(values) for month, values in sorted(out["months"].items())}
    for item in pending.values():
        item["amount"] = float(Decimal(item["amount"]) / 100)
    out["pending_rows"] = sorted(pending.values(), key=lambda r: (r["date"], r["row"]))
    return out


def _num(value: float) -> str:
    return f"{value:,.0f}" if float(value).is_integer() else f"{value:,.2f}"


def _money_total(totals: dict[str, float]) -> str:
    if not totals:
        return "0"
    parts = [f"**{totals['THB']:,.2f} บาท**"] if "THB" in totals else []
    parts += [f"**{_num(v)} {k}**" for k, v in sorted(totals.items()) if k != "THB"]
    return " + ".join(parts)


FRONTMATTER_KEYS = ("title", "aliases", "tags", "created", "updated", "description")
REVENUE_DESCRIPTION = "description: รายได้จริงจากทุกช่องทาง สรุปจากบัญชีรายได้ (crm-income ledger)"


def frontmatter_lines(current: bytes | str | None, today: dt.date) -> list[str]:
    """Fixed frontmatter (title, aliases, tags, description are constants); only ``created`` is taken
    from the current page, and only when it is a real date. Nothing else typed there is republished."""
    text = current.decode("utf-8", "replace") if isinstance(current, bytes) else (current or "")
    match = re.match(r"---\n(.*?)\n---\n", text, re.DOTALL)
    created = today.isoformat()
    for line in (match.group(1).splitlines() if match else []):
        found = re.fullmatch(r"created:\s*['\"]?(\d{4}-\d{2}-\d{2})['\"]?\s*", line)
        if found:
            try:
                created = dt.date.fromisoformat(found.group(1)).isoformat()
            except ValueError:
                pass
            break
    return ["---", *REVENUE_FRONTMATTER[:3], f"created: {created}", f"updated: {today.isoformat()}",
            REVENUE_DESCRIPTION, "---"]


def buyer_names(orders: list[Order]) -> set[str]:
    """Every buyer handle of the run (as written and as a slug) for the scrub of published text."""
    names: set[str] = set()
    for order in orders:
        for event in order.events:
            for value in (order.buyer, event.buyer):
                if value and value.strip():
                    names.add(re.sub(r"\s+", " ", value.strip()))
                    names.add(slug(value))
    # Only names with a letter: a handle such as "500" would otherwise eat amounts.
    return {n for n in names if len(n) >= 3 and n != "unknown" and any(c.isalpha() for c in n)}


def scrub_names(text: str, names: Iterable[str]) -> str:
    """Replace any buyer handle left in a published text: names with at least one letter only, as whole
    words (no Latin letter or digit next to them), never inside a number such as 1,500.00."""
    for name in sorted(names, key=len, reverse=True):
        if not any(c.isalpha() for c in name):
            continue
        pattern = (r"(?<![A-Za-z0-9])(?<![0-9][.,])" + re.escape(name) + r"(?![A-Za-z0-9])(?![.,][0-9])")
        text = re.sub(pattern, "[ลูกค้า]", text, flags=re.IGNORECASE)
    return text


def review_lines(report: dict[str, Any], orders: list[Order], summary: dict[str, Any]) -> list[str]:
    """'Still to check' from this run's findings: amounts, owner questions, possible missing rows."""
    by_uid = {o.uid: o for o in orders}

    def name(action: dict[str, Any]) -> str:
        order = by_uid.get(action["order"])
        kind = work_type(order.platform, order.work)[0] if order else ""
        label = SOURCE_LABEL.get(action["platform"], action["platform"])
        return f"{label} {order.short_ref() if order else ''} {kind}".strip()

    lines: list[str] = []
    if report.get("ledger_error"):
        lines.append(f"- สมุดรายได้อ่านไม่ได้รอบนี้ ({report['ledger_error']}): ยังเทียบกับอีเมลไม่ได้")
    for a in report.get("actions") or []:
        if a["action"] in ("check_amount", "fix_amount"):
            lines.append(f"- ยอดในสมุดไม่ตรงกับอีเมล: {name(a)} แถว {a['row']} สมุด {fmt(a['ledger'], a['currency'])} "
                         f"อีเมล {fmt(a['mail'], a['currency'])} (ต่าง {a['diff']:+,.2f})"
                         + (" · จับคู่แบบใกล้เคียง ตรวจก่อน" if a["action"] == "check_amount"
                            else " · แถวของเครื่องมือเอง แก้ได้ด้วย --apply --fix-amounts"))
        elif a["action"] == "needs_owner":
            lines.append(f"- ต้องให้เจ้าของดู: {name(a)} — {NEEDS_OWNER_WHY_TH.get(a.get('why'), a.get('why'))}")
        elif a["action"] == "check_add":
            lines.append(f"- อาจยังไม่ได้ลงสมุด: {name(a)} {fmt(a['amount'], a['currency'])} "
                         f"(แถวที่อาจเป็นออเดอร์นี้: {', '.join(str(r) for r in a['rows']) or '-'})")
        elif a["action"] == "check_received":
            lines.append(f"- แถว {a['row']} ยังไม่ได้ทำเครื่องหมายว่าได้รับเงิน แต่อีเมลบอกว่าอนุมัติหรือโอนแล้ว ({name(a)})")
        elif a["action"] == "add":
            lines.append(f"- ยังไม่ได้ลงสมุด: {name(a)} {fmt(a['fields']['amount'], a['fields']['currency'])} "
                         f"วันที่ {a['fields']['revenue_date']} (ลงได้ด้วย --apply)")
    for row in summary["pending_rows"]:
        lines.append(f"- ยังค้างรับ: แถว {row['row']} {row['date']} {row['type']} {fmt(row['amount'], row['currency'])}")
    if report.get("unmatched_payouts"):
        lines.append(f"- เงินโอนเข้าบัญชีที่จับคู่ออเดอร์ไม่ได้: {len(report['unmatched_payouts'])} รายการ (ดู INCOME-STATUS)")
    if summary["excluded"]:
        lines.append(f"- ไม่นับในปี {summary['year']} ตามข้อยกเว้นของเจ้าของ: {summary['excluded']} แถว")
    if report.get("exceptions"):
        lines.append(f"- ข้อยกเว้นที่เจ้าของกำหนด ข้ามจากรายการตรวจ: {report['exceptions']} รายการ")
    lines.append(f"- ค่าธรรมเนียมและเงินเข้าธนาคารยังไม่ได้กระทบยอดทีละรายการ: {summary['not_reconciled']} "
                 f"จาก {summary['rows']} แถว (`cash_reconciled` = false)")
    return lines


def render_revenue(summary: dict[str, Any], report: dict[str, Any], orders: list[Order], today: dt.date,
                   current: bytes | None) -> str:
    """The Revenue Tracker page (work types and amounts only, never buyers)."""
    year = summary["year"]
    types = sorted(summary["types"], key=lambda t: (-summary["types"][t], t))
    lines = [*frontmatter_lines(current, today), "", f"# Revenue Tracker — รายได้จริง ปี {year}", "",
             f"> แหล่งข้อมูล: บัญชีรายได้ `crm-income` (crm-api, `/api/v1/crm/ledger/revenue`) ณ {today.isoformat()}",
             "> ตัวเลขเป็นยอดที่ลูกค้าจ่าย (gross) ก่อนหักค่าธรรมเนียมแพลตฟอร์ม ไม่ใช่เงินเข้าบัญชีธนาคาร "
             "แถวปรับยอดและคืนเงินนับตามเครื่องหมาย ในเดือนของแถวที่มันแก้",
             "> หน้านี้สร้างจากบัญชีโดย `income_mail_sync.py --revenue-report` ถ้าจะแก้ตัวเลข "
             "ให้แก้ที่บัญชีแล้วสร้างหน้านี้ใหม่", "", "## สรุป", "",
             f"- รวมทั้งปี: {_money_total(summary['totals'])}",
             f"- ได้รับแล้ว: {_money_total(summary['received'])} · ยังค้างรับ: {_money_total(summary['pending'])}"]
    if types:
        lines.append("- ตามประเภทงาน (บาท): " + ", ".join(f"{t} {_num(summary['types'][t])}" for t in types))
    if summary["corrections"]:
        lines.append(f"- แถวปรับยอดหรือคืนเงินที่นับแล้ว: {summary['corrections']}")
    lines += ["", "## รายเดือน (THB, gross)", ""]
    if summary["months"]:
        lines.append("| เดือน | " + " | ".join(types) + " | รวม |")
        lines.append("|---|" + "---:|" * (len(types) + 1))
        for month, values in summary["months"].items():
            cells = [_num(values[t]) if t in values else "-" for t in types]
            lines.append(f"| {month} | " + " | ".join(cells) + f" | **{_num(float(sum(Decimal(str(v)) for v in values.values())))}** |")
        lines.append("| **รวม** | " + " | ".join(f"**{_num(summary['types'][t])}**" for t in types)
                     + f" | **{_num(summary['totals'].get('THB', 0.0))}** |")
    else:
        lines.append("- ยังไม่มีแถวเงินบาทในปีนี้")
    if summary["foreign"]:
        lines += ["", "## แถวสกุลเงินอื่น", "", "| วันที่ | แถว | งาน | ยอด | ได้รับแล้ว |", "|---|---:|---|---:|---|"]
        for row in summary["foreign"]:
            lines.append(f"| {row['date']} | {row['row']} | {row['type']} | {_num(row['amount'])} {row['currency']} | "
                         f"{'ใช่' if row['received'] else 'ยัง'} |")
    lines += ["", "## ที่ยังต้องตรวจ (pending verification)", "", *review_lines(report, orders, summary)]
    return "\n".join(lines) + "\n"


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


def split_twins(read: list[tuple[Event, Mail]], source: dict[str, Any]) -> tuple[list[Event], list[Mail]]:
    """The events to use, and the mails a person must look at.

    While a platform moves, its old and new domain may both send the same news. A mail from a later name
    in ``senders`` that says what one from the first name said, at most a day apart, is not used: with the
    same order code it is a copy; without a code it may also be a second equal payment, so it is reported.
    """
    first = (source.get("senders") or ("",))[0]

    def news(event: Event) -> tuple[Any, ...]:
        return (event.stage, event.amount, event.currency, event.ref, event.buyer, event.work)

    old: dict[tuple[Any, ...], list[dt.date]] = {}
    for event, mail in read:
        if mail.sender == first:
            old.setdefault(news(event), []).append(event.date)
    kept: list[Event] = []
    twins: list[Mail] = []
    for event, mail in read:
        if not first or mail.sender == first or not any(
                abs((event.date - day).days) <= 1 for day in old.get(news(event), [])):
            kept.append(event)
        elif not event.ref:
            twins.append(mail)
    return kept, twins


def read_events(gmail: Gmail, since: dt.date, until: dt.date | None, limit: int, *,
                sources: Iterable[dict[str, Any]] | None = None
                ) -> tuple[list[Event], list[dict[str, Any]], dict[str, int]]:
    events: list[Event] = []
    gaps: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    start = since - dt.timedelta(days=CONTEXT_DAYS)
    for source in SOURCES if sources is None else sources:
        # Gmail cuts after:/before: on Pacific dates; ask one day wider and cut on the Bangkok date below.
        query = f"{source['query']} after:{start - dt.timedelta(days=1):%Y/%m/%d}"
        if until:
            query += f" before:{until + dt.timedelta(days=2):%Y/%m/%d}"
        ids = gmail.search(query, limit)
        counts[source["platform"]] = len(ids)
        read: list[tuple[Event, Mail]] = []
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
            if not from_source(mail, source):
                continue
            if mail.date < start or (until and mail.date > until):
                continue
            parsed = parse_mail(mail, source)
            if isinstance(parsed, Event):
                read.append((parsed, mail))
            elif parsed == "unparsed" and mail.date >= since:
                gaps.append({"platform": source["platform"], "date": mail.date.isoformat(), "subject": mail.subject})
        kept, twins = split_twins(read, source)
        events += kept
        gaps += [{"platform": source["platform"], "date": m.date.isoformat(), "subject": m.subject}
                 for m in twins if m.date >= since]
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
                 dropped: int, not_revenue: set[str] | None = None) -> dict[str, Any]:
    """The machine report. ``not_revenue``: order uids the owner keeps out of their year's totals."""
    shown = [o for o in orders if o.last_date >= since]
    stuck_ids = {s["order"]: s for s in stuck}
    months: dict[str, dict[str, float]] = {}
    for order in shown:
        if order.uid in (not_revenue or set()):
            continue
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
                   else "แก้ได้ด้วย --apply --fix-amounts (เพิ่มแถวส่วนต่าง)" if a["diff"] > 0
                   else "แก้ได้ด้วย --apply --fix-amounts (แถวปรับยอดลด ถ้าสมุดรองรับแล้ว)")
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
    if report.get("exceptions"):
        lines += ["", f"ข้อยกเว้นที่เจ้าของกำหนด: ข้ามไป {report['exceptions']} รายการ"]
    if report.get("decisions"):
        lines += render_decisions(report["decisions"])
    if applied is not None:
        lines += ["", "## เขียนลงสมุดแล้ว"] + ([f"- {a}" for a in applied] or ["- ไม่มี"])
    lines += ["", "_สร้างโดย platform-ops-cli `infra/scripts/sync/income_mail_sync.py`; ~ = จับคู่แบบใกล้เคียง "
              "(ยอดต่างไม่เกิน 5%, วันที่ใกล้กัน)_"]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------------------------
# Writes: ledger, knowledge store, alert
# ---------------------------------------------------------------------------------------------
ADJUSTMENT_UNKNOWN = "ledger not ready / unknown result"
ADJUSTMENT_REFUSALS = {
    "adjusts_revenue_not_found": "the row to adjust is not in the ledger",
    "adjustment_target_invalid": "the row to adjust is not a revenue row",
    "adjustment_currency_mismatch": "the currency differs from the row",
    "adjustment_below_zero": "the row would go below zero",
    "idempotency_key_reused": "the key was used before for another correction",
}


def write_adjustment(ledger: Any, row_id: int, amount: float, reason: str, key: str,
                     expected_net: float | None = None, **extra: Any) -> tuple[str, str]:
    """(outcome, detail) of one POST /ledger/adjustments, written once and never retried here.

    written: the ledger took it and ``adjusted.net_amount`` equals ``expected_net`` when given;
    failed: written but the net differs; refused: 404/409/other 4xx with its code, and 503, 5xx,
    a timeout or a lost connection as "ledger not ready / unknown result" (the next run re-reads
    the row before anything else). Never raises for a ledger answer."""
    from crm_ledger import LedgerError  # noqa: PLC0415

    adder = getattr(ledger, "add_adjustment", None)
    if adder is None:
        return "refused", "this ledger client cannot write adjustments"
    try:
        outcome, row, adjusted = adder(row_id, amount, reason, key, **extra)
    except LedgerError as exc:
        if exc.status >= 500:
            return "refused", f"{ADJUSTMENT_UNKNOWN} (HTTP {exc.status} {exc.reason})"
        if exc.status in (404, 409):
            return "refused", f"{ADJUSTMENT_REFUSALS.get(exc.reason, 'the ledger refused it')} (HTTP {exc.status} {exc.reason})"
        return "refused", f"the ledger refused it (HTTP {exc.status} {exc.reason})"
    except (TimeoutError, OSError) as exc:
        return "refused", f"{ADJUSTMENT_UNKNOWN} ({type(exc).__name__})"
    except ValueError as exc:
        return "refused", str(exc)
    detail = f"{outcome} (row {row.get('id')})"
    net = adjusted.get("net_amount")
    if expected_net is not None:
        if net is None or abs(float(net) - expected_net) > 0.005:
            return "failed", f"{detail}, but row {row_id} is now {net}, not the target {expected_net:.2f}"
        detail += f", row {row_id} now {float(net):.2f}"
    return "written", detail


def unknown_before(key: str, path: Path | None = None) -> bool:
    """True when the decision log has an earlier attempt with this key whose result is unknown."""
    return any(r.get("key") == key and ADJUSTMENT_UNKNOWN in str(r.get("reason") or "")
               for r in _read_log(path or decisions_path()))


def adjust_to_target(ledger: Any, row_id: int, target_of: Callable[[dict[str, Any], list[dict[str, Any]]], float],
                     key_of: Callable[[dict[str, Any], list[dict[str, Any]], float], str], reason: str,
                     already_done: Callable[[dict[str, Any], list[dict[str, Any]], float], str | None] | None = None,
                     **extra: Any) -> tuple[str, str, str | None]:
    """(outcome, detail, key): re-read the root row and its adjustments right before the POST, take
    delta = target - current net, skip when it is already there, then write once. A row changed by
    someone else meanwhile is never corrected twice; an idempotent retry of the same target carries
    the same key."""
    try:
        rows, _totals = ledger.revenue_all()  # no single-row endpoint: the whole ledger, fresh
    except Exception as exc:  # noqa: BLE001 - not written without a fresh read
        return "refused", f"row {row_id} could not be re-read before the adjustment ({_ledger_error(exc)}); not written", None
    root = next((r for r in rows if int(r["id"]) == int(row_id)), None)
    if root is None:
        return "refused", f"row {row_id} is not in the ledger any more", None
    if legacy_top_ups(root, rows):
        # The revenue page counts them, the adjustment API does not: no correction until they are gone.
        return "refused", LEGACY_TOP_UPS, None
    net = ledger_net(root, rows)
    target = round(target_of(root, rows), 2)
    done = already_done(root, rows, target) if already_done else None
    if done:
        return "skipped", done, None
    delta = round(target - net, 2)
    if abs(delta) < 0.005:
        return "skipped", f"row {row_id} is already {net:.2f} (nothing to write)", None
    key = key_of(root, rows, target)
    note = "; an earlier attempt had an unknown result, the row was re-read first" if unknown_before(key) else ""
    outcome, detail = write_adjustment(ledger, row_id, delta, reason, key, expected_net=target, **extra)
    return outcome, f"{detail} (delta {delta:+.2f} from {net:.2f}){note}", key


OWNER_KEY = re.compile(r"^adj:owner-adjust-v1:(\d+):(?:\d+:)?to-(-?[0-9.]+):([0-9a-f]+)$")


def owner_key_parts(key: str) -> tuple[int, str, str] | None:
    """(root, target, reason digest) of an owner adjustment key, or None."""
    found = OWNER_KEY.match(str(key or ""))
    return (int(found.group(1)), f"{float(found.group(2)):.2f}", found.group(3)) if found else None


def latest_adjustment(root: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The newest adjustment entry (any writer) on this root row."""
    mine = [r for r in rows if r.get("entry_type") == "adjustment" and str(r.get("adjusts_revenue_id")) == str(root["id"])]
    return max(mine, key=lambda r: int(r["id"])) if mine else None


def latest_is_owner_adjustment(root: dict[str, Any], rows: list[dict[str, Any]]) -> bool:
    """True when the newest correction on the root is an owner --adjust: the mails must not override it."""
    latest = latest_adjustment(root, rows)
    return bool(latest and owner_key_parts(latest.get("idempotency_key")))


def owner_already_applied(root: dict[str, Any], rows: list[dict[str, Any]], target: float, digest: str) -> str | None:
    """The NEWEST adjustment on this root (any writer) is the owner's own with this target and reason:
    the correction was already made (a timed-out write that the ledger did commit), even if a refund
    moved the net since. Once any other correction came after it (an automatic fix, a hand
    adjustment), the same --adjust is written again with a fresh sequence key."""
    latest = latest_adjustment(root, rows)
    if not latest or not owner_key_parts(latest.get("idempotency_key")) \
            or owner_key_parts(latest["idempotency_key"])[0] != int(root["id"]):
        return None
    if owner_key_parts(latest["idempotency_key"])[1:] == (f"{target:.2f}", digest):
        return f"already applied: adjustment row {latest['id']} set row {root['id']} to {target:.2f} (nothing to write)"
    return None


def owner_unknown_key(root_id: int, target: float, digest: str, path: Path | None = None) -> str | None:
    """The key of an earlier owner attempt with an unknown result for this exact root, target and reason,
    when it is the latest owner attempt on that root: a re-run sends that same key again."""
    attempts = [r for r in _read_log(path or decisions_path())
                if r.get("action") == "adjust" and owner_key_parts(r.get("key"))
                and owner_key_parts(r["key"])[0] == int(root_id)]
    if not attempts:
        return None
    last = attempts[-1]
    if ADJUSTMENT_UNKNOWN in str(last.get("reason") or "") and owner_key_parts(last["key"])[1:] == (f"{target:.2f}", digest):
        return str(last["key"])
    return None


def apply_actions(ledger: Any, actions: list[dict[str, Any]], *, fix_amounts: bool) -> list[str]:
    """Write the safe actions. Each written, refused, failed or skipped action gets ``outcome`` and ``result``."""
    done: list[str] = []
    for a in actions:
        if a.get("exception"):
            continue  # a known exception: the owner said so, nothing is written
        if a["action"] == "add":
            outcome, row = ledger.add_revenue(a["fields"])
            a["outcome"], a["result"] = "written", f"{outcome} (row {row.get('id')})"
            done.append(f"add {a['fields']['idempotency_key']}: {outcome} (row {row.get('id')})")
        elif a["action"] == "mark_received":
            ledger.update_revenue(a["row"], {"received": True})
            a["outcome"], a["result"] = "written", "received"
            done.append(f"received row {a['row']}")
        elif a["action"] == "fix_amount" and not fix_amounts:
            a["outcome"], a["result"] = "skipped", "needs --fix-amounts"
        elif a["action"] == "fix_amount" and fix_amounts:
            mail, platform = a["mail"], a["platform"]
            # Up or down, one adjustment on the root revenue row; the net target leaves out old
            # top-up revenue rows, which still count towards the mail amount.
            outcome, detail, key = adjust_to_target(
                ledger, a["row"],
                lambda root, rows, mail=mail: mail - (effective_amount(root, rows) - ledger_net(root, rows)),
                lambda root, rows, _target, mail=mail, platform=platform: correction_key(
                    platform, int(root["id"]), correction_count(root, rows) + 1, mail),
                f"The {platform} mails say {mail}, the row {a['ledger']}; booked by income_mail_sync",
                currency=a["currency"], revenue_date=a["revenue_date"],
                description=f"Correction of revenue row {a['row']} from the platform mails")
            a["outcome"], a["result"], a["key"] = outcome, detail, key
            done.append(f"amount fix for row {a['row']}: {outcome} - {detail}")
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


def publish(store: Any, text: str, path: str = STATUS_PATH) -> int:
    from knowledge_store import StoreConflict  # noqa: PLC0415

    for _attempt in range(2):
        current = store.get(path)
        try:
            return store.put(path, text.encode("utf-8"), if_version=current[1] if current else 0)
        except StoreConflict:
            continue
    raise RuntimeError(f"{path} changed twice while it was written")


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
def _open_ledger(ledger: Any) -> Any:
    if ledger is None:
        import crm_ledger  # noqa: PLC0415
        ledger = crm_ledger.open_crm_ledger()
    return ledger


def _ledger_error(exc: Exception) -> str:
    return type(exc).__name__ + (f" {getattr(exc, 'status', '')}" if hasattr(exc, "status") else "")


def run_adjust(args: argparse.Namespace, today: dt.date, now: dt.datetime, ledger: Any = None
               ) -> tuple[dict[str, Any], str]:
    """One owner-confirmed correction to an absolute net (--apply --adjust ROW --to TARGET --reason TEXT),
    logged as a decision. Re-running it after a timeout ends at the target: the delta always comes
    from the fresh net, and a row already at the target is skipped."""
    row_id, target = args.adjust, args.to
    report: dict[str, Any] = {"schema": "income-mail-sync.v1", "today": today.isoformat(), "mode": "apply",
                              "ledger_error": None}
    try:
        ledger = _open_ledger(ledger)
        rows, _totals = ledger.revenue_all()
    except Exception as exc:  # noqa: BLE001 - reported, nothing written
        report["ledger_error"] = _ledger_error(exc)
        rows = None
    asked = next((r for r in rows or [] if int(r["id"]) == row_id), None)
    # The API corrects root revenue rows only: a top-up or adjustment row id resolves to its root.
    row = root_row(asked, {int(r["id"]): r for r in rows or []}) if asked else None
    if row is not None:
        row_id = int(row["id"])
    key = None
    if rows is None:
        outcome, detail = "refused", f"the ledger cannot be read ({report['ledger_error']})"
    elif row is None:
        outcome, detail = "refused", "no such ledger row"
    elif (row.get("entry_type") or "revenue") != "revenue":
        outcome, detail = "refused", "the row is not a revenue row"
    else:
        reason_digest = _digest(args.reason.strip(), 8)
        outcome, detail, key = adjust_to_target(
            ledger, row_id, lambda _root, _rows: target,
            lambda root, fresh, goal: owner_unknown_key(row_id, goal, reason_digest) or (
                f"adj:owner-adjust-v1:{row_id}:{adjustment_count(root, fresh) + 1}:to-{goal:.2f}:{reason_digest}"),
            args.reason, already_done=lambda root, fresh, goal: owner_already_applied(root, fresh, goal, reason_digest),
            currency=(row.get("currency") or "THB").upper(),
            revenue_date=str(row.get("revenue_date"))[:10],
            description=f"Owner-confirmed correction of revenue row {row_id}")
        if asked is not row:
            detail += f" (asked for row {int(asked['id'])}, corrected its root row {row_id})"
    record = decision_record(
        order_uid=f"ledger-row:{row_id}", platform=(row_platform(row) if row else None) or "ledger", action="adjust",
        outcome=outcome, reason=f"adjust: owner-confirmed net {target:.2f} (--adjust --to); {detail}",
        ref=f"row {row_id}", now=now, mode="apply", evidence={"mails": [], "rows": [row_id]}, risk="needs_owner",
        extra=key or "", key=key)
    report["adjust"] = {"row": row_id, "target": target, "outcome": outcome, "detail": detail}
    report["decisions"] = log_decisions([record])
    return report, f"adjust row {row_id} to {target:,.2f}: {outcome} - {detail}\n"


def run(args: argparse.Namespace, *, gmail: Gmail | None = None, ledger: Any = None,
        store: Any = None, queue: Callable[..., Any] | None = None) -> tuple[dict[str, Any], str]:
    today = dt.datetime.now(BANGKOK).date() if args.today is None else dt.date.fromisoformat(args.today)
    clock = dt.datetime.now(BANGKOK)
    now = clock if args.today is None else dt.datetime.combine(today, clock.timetz())
    if args.adjust is not None:
        return run_adjust(args, today, now, ledger)
    since = dt.date.fromisoformat(args.since) if args.since else today - dt.timedelta(days=60)
    until = dt.date.fromisoformat(args.until) if args.until else None
    gmail = gmail or Gmail()
    events, gaps, counts = read_events(gmail, since, until, args.max_messages)
    orders, unmatched_payouts, dropped = build_orders(events, today)
    rows: list[dict[str, Any]] = []
    ledger_error = None
    try:
        ledger = _open_ledger(ledger)
        # The whole ledger: add blocking and own-key checks must see old rows too; --since limits mails only.
        rows, _totals = ledger.revenue_all()
    except Exception as exc:  # noqa: BLE001 - the mail report is still useful without the ledger
        ledger_error = _ledger_error(exc)
        ledger = None
    entries, warnings = load_exceptions(Path(args.exceptions).expanduser() if args.exceptions else None)
    matched = match_ledger(orders, rows) if ledger is not None else {}
    actions = plan_actions(orders, matched, since, rows) if ledger is not None else []
    actions, excepted, per_order = apply_exceptions(entries, orders, matched, actions)
    stuck = [s for s in stuck_list(orders, matched, today) if s["order"] not in per_order]
    not_revenue = {o.uid for o in orders if o.revenue_date
                   and excluded_from_year(per_order.get(o.uid), o.revenue_date.year)}
    report = build_report(orders, matched, actions, stuck, gaps, unmatched_payouts, counts, since, today,
                          ledger_error, dropped, not_revenue=not_revenue)
    report["exceptions"] = len(excepted)
    report["warnings"] = warnings
    applied = None
    extra_decisions: list[dict[str, Any]] = []
    if args.apply and ledger is not None and args.book is not None:
        applied = [book_order(ledger, orders, actions, args.book)]
        report["applied"] = applied
        found = [o for o in orders if args.book in (o.uid, o.id)]
        order = found[0] if len(found) == 1 else None
        extra_decisions.append(decision_record(
            order_uid=order.uid if order else args.book, platform=order.platform if order else "unknown",
            action="book", outcome="refused" if ": refused" in applied[0] else "written",
            reason=f"book: owner-confirmed check_add order (--book); {applied[0].split(': ', 1)[-1]}",
            ref=order.short_ref() if order else None, now=now, mode="apply",
            evidence=_evidence(order, []), risk="needs_owner"))
    elif args.apply and ledger is not None:
        applied = apply_actions(ledger, actions, fix_amounts=args.fix_amounts)
        report["applied"] = applied
    report["mode"] = "apply" if args.apply else "dry-run"
    records = build_decisions(actions + excepted, orders, matched, mode=report["mode"], now=now) + extra_decisions
    report["decisions"] = log_decisions(records)
    # Any attempted write, also one refused with an unknown result (5xx, timeout): read the ledger again.
    wrote = any(r["outcome"] in ("written", "failed", "refused") for r in records)
    text = render_text(report, applied=applied)
    names = buyer_names(orders)
    target = store
    opened = store is not None
    failures: list[dict[str, str]] = []

    def knowledge() -> Any:
        nonlocal target, opened
        if not opened:
            opened = True
            import knowledge_store  # noqa: PLC0415
            target = knowledge_store.open_store(diary=False)
        return target

    def step(name: str, work: Callable[[], Any]) -> Any:
        """One publish or alert step: a failure is recorded and the other steps still run."""
        try:
            return work()
        except Exception as exc:  # noqa: BLE001 - reported, logged as a decision, exit code 1 at the end
            failures.append({"step": name, "error": type(exc).__name__})
            return None

    if args.revenue_report:
        if ledger is None:
            report["revenue"] = "skipped: the ledger cannot be read"
        else:
            def revenue_page() -> str:
                fresh = rows
                if wrote:  # rows written in this run belong on the page: read the whole ledger again
                    fresh, _totals = ledger.revenue_all()
                year = args.revenue_year or today.year
                # Ledger rows only: an order is not in every run's mail window, its row always is.
                excluded = {e["row"] for e in entries if "row" in e and excluded_from_year(e, year)}
                summary = revenue_summary(fresh, year, excluded)
                current = None
                try:
                    page = knowledge().get(REVENUE_PATH) if knowledge() is not None else None
                    current = page[0] if page else None
                except Exception as exc:  # noqa: BLE001 - the page still renders with the default frontmatter
                    warnings.append(f"the current Revenue Tracker could not be read ({type(exc).__name__})")
                report["revenue"] = summary
                return scrub_names(render_revenue(summary, report, orders, today, current), names)

            revenue_text = step("revenue_report", revenue_page)
            if revenue_text is not None:
                text += "\n" + revenue_text
                if args.publish:
                    report["revenue_published"] = step("publish_revenue", lambda: (
                        f"version {publish(knowledge(), revenue_text, REVENUE_PATH)}" if knowledge() is not None
                        else "skipped: the knowledge store is not configured"))
    if args.publish:
        report["published"] = step("publish_status", lambda: (
            f"version {publish(knowledge(), scrub_names(render_text(report, public=True), names))}"
            if knowledge() is not None else "skipped: the knowledge store is not configured"))
    if args.alert:
        report["alert"] = step("alert", lambda: send_alert(report, today, queue=queue))
    if failures:
        report["failures"] = failures
        failed = [decision_record(
            order_uid=f"step:{f['step']}", platform="income-watch", action=f["step"], outcome="refused",
            reason=f"{f['step']}: failed ({f['error']}); the other steps ran", ref=None, now=now,
            mode=report["mode"], evidence={"mails": [], "rows": []}, risk="needs_owner") for f in failures]
        logged = log_decisions(failed)
        for outcome, count in logged["counts"].items():
            report["decisions"]["counts"][outcome] = report["decisions"]["counts"].get(outcome, 0) + count
        text += "\n" + "\n".join(f"failed: {f['step']} ({f['error']})" for f in failures) + "\n"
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
    parser.add_argument("--adjust", metavar="ROW_ID",
                        help="with --apply, --to and --reason: set this ledger row's net (its root revenue row) "
                             "to an absolute amount with one owner-confirmed adjustment, nothing else")
    parser.add_argument("--to", metavar="TARGET", help="the net amount --adjust sets the row to (absolute, >= 0)")
    parser.add_argument("--reason", help="why the --adjust correction is made (stored on the ledger row)")
    parser.add_argument("--publish", action="store_true", help=f"write {STATUS_PATH} in the knowledge store")
    parser.add_argument("--revenue-report", action="store_true",
                        help=f"also render the Revenue Tracker from the ledger (with --publish: {REVENUE_PATH})")
    parser.add_argument("--revenue-year", type=int, help="year of the Revenue Tracker (default: this year)")
    parser.add_argument("--exceptions", metavar="PATH",
                        help="known exceptions file (default: ~/.config/income-watch/exceptions.yaml)")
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
    if (args.reason is not None or args.to is not None) and args.adjust is None:
        parser.error("--reason and --to go with --adjust")
    if args.adjust is not None:
        if not args.apply:
            parser.error("--adjust needs --apply")
        if args.book is not None:
            parser.error("--adjust and --book are separate runs")
        if not (args.reason or "").strip():
            parser.error("--adjust needs --reason")
        if args.to is None:
            parser.error("--adjust needs --to TARGET (the absolute net amount; the delta form is gone)")
        try:
            row_id, target = int(args.adjust), round(float(args.to), 2)
        except ValueError:
            parser.error("--adjust needs a row id and --to an amount, e.g. --adjust 12 --to 9500")
        if row_id <= 0 or target < 0 or target != target or target == float("inf"):
            parser.error("--adjust needs a positive row id and --to an amount of 0 or more")
        args.adjust, args.to = row_id, target
    return args


def main(argv: Iterable[str] | None = None) -> int:
    args = parse_args(argv)
    report, text = run(args)
    for warning in report.get("warnings") or []:
        print(f"warning: {warning}", file=sys.stderr)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=1))
    else:
        print(text, end="")
        for key in ("published", "revenue_published", "alert"):
            if key in report:
                print(f"{key}: {report[key]}")
    if report.get("adjust", {}).get("outcome") in ("refused", "failed") or report.get("failures"):
        return 1
    return 1 if report["ledger_error"] and args.apply else 0


if __name__ == "__main__":
    raise SystemExit(main())
