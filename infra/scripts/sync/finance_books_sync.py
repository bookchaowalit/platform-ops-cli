#!/usr/bin/env python3
"""Finance books: read the evidence, build the double-entry journal, write statements and the tax pack.

    python3 finance_books_sync.py                      # collect, build, print the checks (writes local files only)
    python3 finance_books_sync.py --evidence FILE      # build again from saved evidence, no network but the config
    python3 finance_books_sync.py --publish            # also write the documents to the knowledge store
    python3 finance_books_sync.py --config FILE        # a local books.yaml instead of the stored one

Read-only against every source: the CRM ledger (revenue), Gmail (platform payouts and vendor receipts,
through the income watcher's parsers). It moves no money, files nothing and changes no ledger row; what
the books show wrong is fixed at the source. The private config (businesses, cost centres, vendors, the
owner's decisions) is ``projects/money/finance/books/books.yaml`` in the knowledge store; the example is
``infra/templates/finance-books/books.example.yaml``. Local output (owner-only) goes to
``~/.local/state/finance-books/<year>/``. Exit 1 when a reconciliation check fails, 0 otherwise:
exceptions are listed, they do not fail the run.
"""

from __future__ import annotations

import argparse
import copy
import datetime as dt
import json
import os
import re
import sys
import tempfile
import urllib.error
from collections import Counter
from pathlib import Path
from typing import Any, Mapping

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "utils")]

import finance_books as fb  # noqa: E402
import finance_books_report as report  # noqa: E402
import income_mail_sync as income  # noqa: E402

STORE_DIR = "projects/money/finance/books"
STATE_DIR = Path(os.environ.get("FINANCE_BOOKS_STATE") or Path.home() / ".local" / "state" / "finance-books")
SYMBOLS = {"$": "USD", "US$": "USD", "฿": "THB", "€": "EUR", "£": "GBP"}
NUMBER = income.AMOUNT  # 1,234.50, 12,50 and 1.234,56; income.money() decides which mark is the decimal one
MAX_MESSAGES = 5000
# An order can be paid long before it is approved: mails this far before the year link its payment to its credit.
LOOKBACK_DAYS = 200
REFUND = re.compile(r"\brefund(?:ed)?\s+(?:total|amount|receipt)|\btotal refund|\bcredit note\b"
                    r"|\b(?:was|been|is) refunded|\byour refund\b(?! (?:options?|polic|rights?))", re.IGNORECASE)
# Tried in order; the first one found is the amount charged (never a list price or a subtotal).
AMOUNT_PATTERNS = (
    r"Amount paid\s*:?\s*(?P<minus>[-−]\s?)?(?P<symbol>US\$|\$|฿|€|£)\s?" + NUMBER,
    r"Invoice amount\s*:?\s*" + NUMBER + r"\s*(?P<code>[A-Z]{3})",
    r"(?<!Sub )(?<!Tax )(?<!VAT )(?<!GST )(?<!Discount )(?<!Shipping )\bTotal\s*:?\s*(?P<symbol>US\$|\$|฿|€|£)\s?" + NUMBER,
    r"(?<!SUB )(?<!TAX )(?<!VAT )(?<!GST )\bTOTAL\s*(?P<code>THB|USD)\s*" + NUMBER,
    r"ยอดรวม\s*:?\s*(?P<symbol>฿)\s?" + NUMBER,
    r"\bAmount\s*:\s*(?P<symbol>US\$|\$|฿|€|£)\s?" + NUMBER,
    r"\bPrice\s*:\s*" + NUMBER + r"\s*(?P<code>[A-Z]{3})",
)
EXCHANGE = re.compile(r"Amount you should receive\s*:?\s*" + NUMBER + r"\s*(?P<code>[A-Z]{3})", re.IGNORECASE)


def receipt_amount(text: str, patterns: tuple[str, ...] = AMOUNT_PATTERNS) -> tuple[str, str] | None:
    """(amount, currency) of a receipt mail, or None: an amount that cannot be read is reported, not guessed."""
    text = re.sub(r"(?<=\d)[\u00a0\u2009\u202f](?=\d{3}(?!\d))", "", text)  # 1 234,56 grouped with a no-break space
    flat = re.sub(r"\s+", " ", text)
    if REFUND.search(flat):
        return None
    for pattern in patterns:
        found = re.search(pattern, flat)
        if found:
            groups = found.groupdict()
            currency = groups.get("code") or SYMBOLS.get(groups.get("symbol") or "")
            if re.fullmatch(r"\d{1,3}", groups["amount"]) and re.match(r" \d{3}(?!\d)", flat[found.end("amount"):]):
                return None  # "1 234": one number or two, the mail does not say
            if groups.get("minus"):
                # "Total $25.00 Amount paid -$25.00" is a bill that was paid; without that total it may be a refund.
                bill = re.search(r"\bTotal\s*:?\s*" + re.escape(groups["symbol"]) + r"\s?" + re.escape(groups["amount"])
                                 + r"(?![\d.,]*\d)", flat)
                if not bill:
                    return None
            if currency:
                return plain(groups["amount"]), currency
    return None


def plain(amount: str) -> str:
    return f"{income.money(amount):.2f}"


def exchange_of(text: str) -> tuple[str, str] | None:
    found = EXCHANGE.search(re.sub(r"\s+", " ", text))
    return (plain(found["amount"]), found["code"].upper()) if found else None


def whole(found: int, limit: int, what: str) -> None:
    """Stop when a search may have been cut: books that miss the oldest mails still look right."""
    if found >= limit:
        raise SystemExit(f"finance-books: {what} has {limit} mails or more; run again with a higher --max-messages")


def read_receipts(gmail: Any, vendors: list[Mapping[str, Any]], since: dt.date, until: dt.date, limit: int
                  ) -> list[dict[str, Any]]:
    """One row per receipt mail of the vendors in the config; a mail counts for the first vendor that claims it."""
    out: dict[str, dict[str, Any]] = {}
    for vendor in vendors:
        query = f"({vendor['query']}) after:{since - dt.timedelta(days=1):%Y/%m/%d} before:{until + dt.timedelta(days=2):%Y/%m/%d}"
        found = gmail.search(query, limit)
        whole(len(found), limit, f"vendor {vendor['id']}")
        for message_id in found:
            if message_id in out:
                continue
            try:
                mail = income.mail_from_api(gmail.message(message_id), str(vendor["id"]))
            except urllib.error.HTTPError as exc:
                if exc.code != 404:
                    raise
                exc.close()
                continue
            if not since <= mail.date <= until or not re.search(str(vendor.get("subject") or ""), mail.subject, re.IGNORECASE):
                continue
            amount = None if re.search(r"\brefund", mail.subject, re.IGNORECASE) else receipt_amount(mail.text)
            out[message_id] = {"mail_id": message_id, "date": mail.date.isoformat(), "vendor": str(vendor["id"]),
                               "amount": amount[0] if amount else None, "currency": amount[1] if amount else None}
    return sorted(out.values(), key=lambda r: (r["date"], r["mail_id"]))


def distinct(orders: list[income.Order]) -> list[income.Order]:
    """Give orders that share an id (an Upwork milestone name used twice) one each.

    Their shared ledger key cannot tell them apart either, so it goes too: the ledger row is then matched by date
    and amount, and a match that could be another row is flagged."""
    count = Counter(order.uid for order in orders)
    for number, order in enumerate(orders):
        if count[order.uid] > 1:
            own = next((e.mail_id for e in order.events if e.stage == "approved" and e.mail_id), "") or str(number)
            order.id += f"-{own}"
            order.ref = f"{order.ref}-{own}" if order.ref else None
    return orders


def near(events: list[income.Event], start: dt.date, until: dt.date) -> list[income.Event]:
    """The events from ``start`` on, and older ones only of orders still open then.

    Older orders that were already credited stay out: their payouts are matched by amount, and a pile of old
    orders makes a payout fit more than one choice."""
    keep: set[str] = set()
    for order in income.build_orders(copy.deepcopy(events), until)[0]:
        # Upwork names no credit: its money can wait there for months, so only a payout closes the order. One with
        # no price either cannot be told from an old payout that was not matched, and would block the new ones.
        paid_out = order.net is None and (order.gross is not None or "payout" in order.stages)
        closing = ("payout",) if paid_out else ("approved", "payout")
        done = [order.stages[s] for s in closing if s in order.stages]
        if order.has_money and (not done or min(done) >= start):
            keep |= {e.mail_id for e in order.events}
    return [e for e in events if e.date >= start or e.mail_id in keep]


def order_rows(orders: list[income.Order], matched: Mapping[str, tuple[dict[str, Any], str]]) -> list[dict[str, Any]]:
    out = []
    for order in orders:
        if not order.has_money:
            continue
        row = matched.get(order.uid) or matched.get(order.id)
        approved = [e.mail_id for e in order.events if e.stage == "approved" and e.mail_id]
        paid = [e.mail_id for e in order.events if e.stage in ("paid", "sale") and e.mail_id]
        out.append({"uid": order.uid, "platform": order.platform, "ref": order.short_ref(), "work": order.work,
                    "gross": order.gross, "net": order.net, "currency": order.currency,
                    "stages": {k: v.isoformat() for k, v in order.stages.items()}, "payout_id": order.payout_id,
                    "approved_mail": approved[-1] if approved else None, "money_mail": paid[-1] if paid else None,
                    "gross_guessed": order.amount_guessed, "rivals": sorted(order.plausible_rows) if row and "contested" in row[1] else [],
                    "ledger_row": int(row[0]["id"]) if row else None})
    return out


def collect(gmail: Any, ledger: Any, config: Mapping[str, Any], year: int, today: dt.date, limit: int = MAX_MESSAGES
            ) -> dict[str, Any]:
    since, until = dt.date(year, 1, 1), min(today, dt.date(year, 12, 31))
    events, gaps, counts = income.read_events(gmail, since - dt.timedelta(days=LOOKBACK_DAYS), until, limit)
    gaps = [g for g in gaps if g["date"] >= since.isoformat()]
    events = near(events, since - dt.timedelta(days=income.CONTEXT_DAYS), until)
    for source in income.SOURCES:
        whole(counts.get(source["platform"], 0), limit, source["platform"])
    orders = distinct(income.build_orders(events, until)[0])
    rows, _ = ledger.revenue_all()
    matched = income.match_ledger(orders, rows)
    payouts, exchanges, to_wallet = [], [], set()
    for event in events:
        if event.stage != "payout" or event.amount is None or not since <= event.date <= until:
            continue
        payouts.append(event)
        if event.currency != "THB" and event.platform not in fb.WALLETS:
            try:
                text = income.message_text(gmail.message(event.mail_id))
            except urllib.error.HTTPError as exc:
                if exc.code != 404:
                    raise
                exc.close()
                payouts.pop()  # deleted since the search: the same as a mail that was never there
                continue
            found = exchange_of(text)
            if re.search(r"(?:method|sent to|paid to)\s*:?\s*payoneer" if found else "payoneer", text, re.IGNORECASE):
                to_wallet.add(event.mail_id)
                found = None
            if found:
                exchanges.append({"mail_id": event.mail_id, "to_amount": found[0], "to_currency": found[1]})
    keep = ("id", "source_name", "description", "notes", "client_id", "amount", "currency", "revenue_date", "received",
            "adjusts_revenue_id")
    return {"schema": "finance-books-evidence.v1", "year": year, "as_of": until.isoformat(), "closed": until < today,
            "mails": counts,
            "parser_gaps": gaps, "ledger": [{k: r.get(k) for k in keep} for r in rows], "orders": order_rows(orders, matched),
            "payouts": [{"mail_id": e.mail_id, "platform": e.platform, "date": e.date.isoformat(), "amount": e.amount,
                         "currency": e.currency, "to_wallet": e.mail_id in to_wallet} for e in payouts],
            "exchanges": exchanges, "receipts": read_receipts(gmail, list(config.get("vendors") or []), since, until, limit)}


def registry_ids(path: Path) -> set[str]:
    """Every ``id`` in a registry file (YAML or JSON), at any depth."""
    import yaml  # noqa: PLC0415
    found: set[str] = set()
    todo = [yaml.safe_load(path.read_text(encoding="utf-8"))]
    while todo:
        item = todo.pop()
        if isinstance(item, dict):
            if isinstance(item.get("id"), str):
                found.add(item["id"])
            todo += list(item.values())
        elif isinstance(item, list):
            todo += item
    return found


def years_to_build(year: int | None, today: dt.date) -> list[int]:
    """This year; until April last year too, since late payouts and the tax pack still change what it says."""
    return [year] if year else [today.year - 1, today.year] if today.month <= 4 else [today.year]


def write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")  # always a new file, mode 0600
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def load_config(path: Path | None, store: Any) -> dict[str, Any]:
    import yaml  # noqa: PLC0415 - only the command line needs it
    if path:
        raw = path.read_bytes()
    else:
        found = store.get(f"{STORE_DIR}/books.yaml") if store else None
        if not found:
            raise SystemExit(f"finance-books: no config; put {STORE_DIR}/books.yaml in the knowledge store or give --config")
        raw = found[0]
    config = yaml.safe_load(raw)
    problems = fb.check_config(config or {})
    if problems:
        raise SystemExit("finance-books: bad config: " + "; ".join(problems))
    return config


def publish(store: Any, documents: Mapping[str, str], year: int) -> list[str]:
    """Write what changed; a version read just before the write keeps newer edits safe."""
    written = []
    for name, text in documents.items():
        path = f"{STORE_DIR}/{year}/{name}"
        current = store.get(path)
        if current and current[0] == text.encode():
            continue
        store.put(path, text.encode(), if_version=current[1] if current else 0)
        written.append(path)
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--year", type=int)
    parser.add_argument("--config", type=Path, help="a local books.yaml instead of the stored one")
    parser.add_argument("--evidence", type=Path, help="build from this saved evidence file")
    parser.add_argument("--out", type=Path, help=f"output folder, one subfolder a year (default {STATE_DIR})")
    parser.add_argument("--registry", action="append", default=[], metavar="KIND=FILE",
                        help="check the business links against a registry file: streams=, products= or offers=")
    parser.add_argument("--max-messages", type=int, default=MAX_MESSAGES,
                        help=f"most mails read per platform and vendor (default {MAX_MESSAGES}); the run stops when it is reached")
    parser.add_argument("--publish", action="store_true", help="write the documents to the knowledge store")
    args = parser.parse_args(argv)
    today = dt.datetime.now(income.BANGKOK).date()
    store = None
    if args.publish or not args.config:
        from knowledge_store import open_store  # noqa: PLC0415
        store = open_store(diary=False)
        if store is None:
            raise SystemExit("finance-books: the knowledge store is not configured")
    config = load_config(args.config, store)
    registries = dict(item.split("=", 1) for item in args.registry)
    if set(registries) - {"streams", "products", "offers"}:
        parser.error("--registry takes streams=, products= or offers=")
    broken = fb.check_links(config, **{kind: registry_ids(Path(path)) for kind, path in registries.items()})
    if broken:
        raise SystemExit("finance-books: " + "; ".join(broken))
    if args.evidence:
        sources = [json.loads(args.evidence.read_text(encoding="utf-8"))]
    else:
        from crm_ledger import open_crm_ledger  # noqa: PLC0415
        gmail, ledger = income.Gmail(), open_crm_ledger()
        sources = (collect(gmail, ledger, config, year, today, args.max_messages) for year in years_to_build(args.year, today))
    code, last = 0, None
    for evidence in sources:
        books = fb.build(evidence, config)
        books.history = last
        code = max(code, deliver(books, evidence, config, args, store))
        last = books
    return code


def deliver(books: fb.Books, evidence: Mapping[str, Any], config: Mapping[str, Any], args: argparse.Namespace,
            store: Any) -> int:
    out = (args.out or STATE_DIR) / str(books.year)
    if not args.evidence:
        write_private(out / "evidence.json", json.dumps(evidence, ensure_ascii=False, indent=1) + "\n")
    documents = report.render_all(books, config)
    for name, text in documents.items():
        write_private(out / name, text)
    checks = fb.reconcile(books)
    failed = [c for c in checks if c["difference"]]
    print(f"finance-books {books.year}: {len(books.entries)} entries, {len(books.exceptions)} exceptions, "
          f"{len(books.review)} receipts to review, checks {len(checks) - len(failed)}/{len(checks)} -> {out}")
    for item in failed:
        print(f"  FAIL {item['name']} {item['currency']}: off by {item['difference']}")
    if args.publish:
        if failed:
            print("  not published: a check failed")
        else:
            print("  published: " + (", ".join(publish(store, documents, books.year)) or "nothing changed"))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
