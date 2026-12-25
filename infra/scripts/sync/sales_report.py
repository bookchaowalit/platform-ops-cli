#!/usr/bin/env python3
"""Sales report: enquiries, deals, quotes and money on one page.

The income watcher (income_mail_sync.py) follows money that arrived and drops an enquiry nobody paid for
after 14 days, so lost enquiries were never counted. This report keeps them. It joins three sources:

* Fastwork mails (read-only): every "new order" mail is an enquiry, a later payment by the same buyer is a win;
* the income CRM: open deals by stage and service, overdue next actions, won and lost deals, lost reasons, quotes;
* the CRM revenue ledger: money booked per kind of work.

    python3 sales_report.py                      # print the report (default: this calendar year)
    python3 sales_report.py --since 2026-01-01   # another start
    python3 sales_report.py --json               # machine output
    python3 sales_report.py --publish            # write opportunities/planning/SALES-REPORT.md

Rules
* Read-only on Gmail, the CRM and the ledger; ``--publish`` writes one knowledge store page and nothing else.
* The page names order codes, deal ids and service kinds, never buyers or companies.
* A buyer counts once per period, whatever number of enquiries they sent. A buyer who had already paid
  before the period's first enquiry is a returning buyer and stays out of the new-buyer rate.
* An unpaid enquiry younger than ``OPEN_DAYS`` is still open, not lost.
* Why an enquiry was lost is not in the mails. The CRM holds it: when a deal closes as lost, log an activity
  whose outcome starts with ``lost:<reason>`` (reasons: ``LOST_REASONS``). A lost deal without one is
  counted as "not recorded", never guessed.
* A rate is shown with its counts; under ``SMALL_SAMPLE`` it is marked as too small to judge.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from statistics import median
from typing import Any, Iterable

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1] / "utils")]
import income_mail_sync as ims  # noqa: E402

REPORT_PATH = "opportunities/planning/SALES-REPORT.md"
OPEN_DAYS = 30       # an unpaid enquiry is still worth an answer this long
STAGE_CAP = 100      # the CRM hands over at most this many deals per stage
SMALL_SAMPLE = 30    # fewer cases than this: show the counts, do not judge the rate
OPEN_STAGES = ("lead", "contacted", "discovery", "proposal", "negotiation")
STAGE_TH = {"lead": "ลีด", "contacted": "ติดต่อแล้ว", "discovery": "คุยความต้องการ", "proposal": "ส่งข้อเสนอแล้ว",
            "negotiation": "ต่อรอง"}
LOST_REASONS = {"price": "ราคา", "no-reply": "เงียบหาย", "timing": "ยังไม่ใช่เวลา", "competitor": "เลือกเจ้าอื่น",
                "scope": "งานไม่ตรงกับที่รับ", "slow": "เราตอบช้า", "trust": "ยังไม่มั่นใจในผลงาน",
                "duplicate": "ซ้ำ", "not-fit": "คัดออกเอง"}
NOT_A_LOSS = ("duplicate", "not-fit")  # closed by us before any offer: kept out of the win rate
LOST_RE = re.compile(r"^\s*lost:\s*([a-z-]+)", re.IGNORECASE)
QUOTE_TH = {"draft": "ร่าง", "sent": "ส่งแล้ว", "accepted": "ลูกค้ารับ", "declined": "ลูกค้าไม่รับ", "withdrawn": "ถอน"}


@dataclass
class Buyer:
    """One buyer's path in the period; ``key`` never leaves this module."""

    key: str
    first: dt.date
    refs: list[tuple[dt.date, str, str]] = field(default_factory=list)  # (date, order code, kind of work)
    paid: list[tuple[dt.date, str]] = field(default_factory=list)
    returning: bool = False

    @property
    def kind(self) -> str:
        """The kind of work first asked for."""
        return self.refs[0][2]

    @property
    def won(self) -> bool:
        return bool(self.paid)


def buyers_from(events: Iterable[ims.Event], since: dt.date) -> list[Buyer]:
    """Buyers who enquired on or after ``since``, each with the payments that followed."""
    ordered = sorted((e for e in events if e.platform == "fastwork"), key=lambda e: (e.date, e.mail_id))
    payments: dict[str, list[tuple[dt.date, str]]] = defaultdict(list)
    for event in ordered:
        if event.stage == "paid" and event.buyer:
            payments[ims.slug(event.buyer)].append((event.date, ims.work_type("fastwork", event.work)[0]))
    found: dict[str, Buyer] = {}
    for event in ordered:
        if event.stage != "ordered" or event.date < since:
            continue
        # An enquiry whose buyer could not be read stands for itself.
        key = ims.slug(event.buyer) if event.buyer else f"ref:{event.ref}"
        buyer = found.setdefault(key, Buyer(key, event.date))
        buyer.refs.append((event.date, event.ref or "?", ims.work_type("fastwork", event.work)[0]))
    for buyer in found.values():
        history = payments.get(buyer.key, [])
        buyer.returning = any(day < buyer.first for day, _ in history)
        buyer.paid = [(day, kind) for day, kind in history if day >= buyer.first]
    return sorted(found.values(), key=lambda b: b.first)


def rate(part: int, whole: int) -> dict[str, Any]:
    return {"part": part, "whole": whole, "rate": round(part / whole, 4) if whole else None,
            "small_sample": whole < SMALL_SAMPLE}


def funnel(buyers: list[Buyer], today: dt.date) -> dict[str, Any]:
    fresh = [b for b in buyers if not b.returning]

    def settled(buyer: Buyer) -> bool:
        return buyer.won or (today - buyer.refs[-1][0]).days > OPEN_DAYS

    def won_of(group: list[Buyer]) -> dict[str, Any]:
        done = [b for b in group if settled(b)]
        return rate(sum(b.won for b in done), len(done))

    kinds: dict[str, dict[str, Any]] = {}
    for kind in sorted({b.kind for b in fresh}):
        mine = [b for b in fresh if b.kind == kind]
        kinds[kind] = {"enquiries": sum(len(b.refs) for b in mine), "buyers": len(mine),
                       "won_any": sum(b.won for b in mine),
                       "won_same_kind": sum(any(k == kind for _, k in b.paid) for b in mine),
                       "win_rate": won_of(mine)}
    waits = [(b.paid[0][0] - b.first).days for b in fresh if b.won]
    waiting = [{"date": b.refs[-1][0].isoformat(), "ref": b.refs[-1][1], "kind": b.refs[-1][2],
                "days": (today - b.refs[-1][0]).days} for b in fresh if not settled(b)]
    return {"enquiries": sum(len(b.refs) for b in buyers), "buyers": len(buyers), "new_buyers": len(fresh),
            "won": sum(b.won for b in fresh), "win_rate": won_of(fresh),
            "unpaid_closed": sum(settled(b) and not b.won for b in fresh),
            "median_days_to_pay": median(waits) if waits else None,
            "kinds": kinds, "waiting": sorted(waiting, key=lambda w: w["days"])}


def lost_reason(activities: Iterable[dict[str, Any]]) -> str | None:
    """The newest ``lost:<reason>`` outcome of a deal; None when missing or not a known reason."""
    found = [(str(a.get("activity_date") or a.get("created_at") or ""), match.group(1).lower())
             for a in activities if (match := LOST_RE.match(str(a.get("outcome") or "")))]
    reason = max(found)[1] if found else None
    return reason if reason in LOST_REASONS else None


def as_day(value: Any) -> dt.date | None:
    try:
        return dt.date.fromisoformat(str(value or "")[:10])
    except ValueError:
        return None


def pipeline(deals: list[dict[str, Any]], today: dt.date, reasons: dict[int, str | None]) -> dict[str, Any]:
    open_deals = [d for d in deals if d.get("stage") in OPEN_STAGES]
    won = [d for d in deals if d.get("stage") == "closed_won"]
    closed_lost = [d for d in deals if d.get("stage") == "closed_lost"]
    lost = [d for d in closed_lost if reasons.get(d["id"]) not in NOT_A_LOSS]
    value: dict[str, float] = defaultdict(float)
    weighted: dict[str, float] = defaultdict(float)
    for deal in open_deals:
        amount, currency = float(deal.get("deal_value") or 0), deal.get("currency") or "THB"
        value[currency] += amount
        weighted[currency] += amount * float(deal.get("probability") or 0) / 100
    won_thb = [float(d["deal_value"]) for d in won if d.get("deal_value") and (d.get("currency") or "THB") == "THB"]
    return {
        "open": len(open_deals),
        "full_stages": [s for s, n in Counter(d.get("stage") for d in deals).items() if n >= STAGE_CAP],
        "stages": {s: n for s in OPEN_STAGES if (n := sum(d["stage"] == s for d in open_deals))},
        "services": dict(Counter(d.get("service_type") or "ไม่ระบุ" for d in open_deals).most_common()),
        "sources": dict(Counter(d.get("source") or "ไม่ระบุ" for d in open_deals).most_common()),
        "value": dict(value), "weighted": {k: round(v, 2) for k, v in weighted.items()},
        "never_contacted": sum(not d.get("last_contact_date") for d in open_deals),
        "overdue": [d["id"] for d in open_deals if (day := as_day(d.get("next_action_date"))) and day < today],
        "no_next_step": [d["id"] for d in open_deals if not d.get("next_action")],
        "won": len(won), "lost": len(lost), "win_rate": rate(len(won), len(won) + len(lost)),
        "average_won_thb": round(sum(won_thb) / len(won_thb), 2) if won_thb else None,
        "lost_reasons": dict(Counter(reasons.get(d["id"]) or "not-recorded" for d in closed_lost).most_common()),
    }


def quote_counts(quotes: list[dict[str, Any]]) -> dict[str, Any]:
    status = Counter(str(q.get("status") or "draft") for q in quotes)
    return {"total": len(quotes), "status": dict(status),
            "accept_rate": rate(status["accepted"], status["accepted"] + status["declined"])}


def money(rows: list[dict[str, Any]], since: dt.date) -> list[dict[str, Any]]:
    """Booked money per kind of work and currency since ``since`` (corrections and refunds signed)."""
    kinds: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        day = as_day(row.get("revenue_date"))
        if day is None or day < since:
            continue
        key = (ims.row_work_type(row), row.get("currency") or "THB")
        item = kinds.setdefault(key, {"kind": key[0], "currency": key[1], "sales": 0, "amount": 0.0})
        item["amount"] = round(item["amount"] + ims.signed_amount(row), 2)
        item["sales"] += (row.get("entry_type") or "revenue") == "revenue"
    for item in kinds.values():
        item["average"] = round(item["amount"] / item["sales"], 2) if item["sales"] else None
    return sorted(kinds.values(), key=lambda k: (k["currency"] != "THB", -k["amount"]))


# ---------------------------------------------------------------------------------------------
# The page
# ---------------------------------------------------------------------------------------------
def rate_text(value: dict[str, Any]) -> str:
    if value["rate"] is None:
        return "ยังไม่มีข้อมูล"
    note = " (ตัวอย่างน้อย)" if value["small_sample"] else ""
    return f"{value['rate'] * 100:.0f}% ({value['part']}/{value['whole']}){note}"


def amounts_text(values: dict[str, float]) -> str:
    return " + ".join(f"{v:,.0f} {'บาท' if k == 'THB' else k}"
                      for k, v in sorted(values.items(), key=lambda kv: (kv[0] != "THB", kv[0]))) or "0 บาท"


def counts_text(values: dict[str, int], labels: dict[str, str] | None = None) -> str:
    return " · ".join(f"{(labels or {}).get(k, k)} {n}" for k, n in values.items()) or "ไม่มี"


def render(report: dict[str, Any]) -> str:
    f, p, q = report["funnel"], report["pipeline"], report["quotes"]
    overdue = f" (ดีล {', '.join('#' + str(i) for i in p['overdue'][:15])})" if p["overdue"] else ""
    out = ["# รายงานการขาย", "",
           f"ช่วง {report['since']} ถึง {report['today']} · สร้างโดย `sales_report.py` อย่าแก้มือ · "
           "หน้านี้ไม่มีชื่อลูกค้า", "", "## คนทักบน Fastwork กลายเป็นเงินแค่ไหน", "",
           f"- ทักหรือกดสั่ง {f['enquiries']} ครั้ง จาก {f['buyers']} ราย เป็นรายใหม่ {f['new_buyers']} ราย",
           f"- รายใหม่ที่จ่ายเงิน {f['won']} ราย · อัตราปิด {rate_text(f['win_rate'])}",
           f"- เกิน {OPEN_DAYS} วันแล้วไม่จ่าย {f['unpaid_closed']} ราย อีเมลไม่บอกเหตุผล"]
    if f["median_days_to_pay"] is not None:
        out.append(f"- คนที่ซื้อ จ่ายหลังทักครั้งแรก {f['median_days_to_pay']:g} วัน (ค่ากลาง)")
    out += ["", "| งานที่ทักถามครั้งแรก | ทัก (ครั้ง) | คน | ซื้ออะไรก็ได้ | ซื้องานที่ถาม | อัตราปิด |",
            "|---|---:|---:|---:|---:|---|"]
    out += [f"| {kind} | {k['enquiries']} | {k['buyers']} | {k['won_any']} | {k['won_same_kind']} "
            f"| {rate_text(k['win_rate'])} |"
            for kind, k in sorted(f["kinds"].items(), key=lambda item: -item[1]["buyers"])]
    out += ["", f"### ยังตอบทัน (ไม่เกิน {OPEN_DAYS} วัน ยังไม่จ่าย)", ""]
    out += [f"- {w['ref']} · {w['kind']} · ทักเมื่อ {w['date']} ({w['days']} วันก่อน)" for w in f["waiting"]] or ["- ไม่มี"]
    out += ["", "## ดีลใน CRM", "",
            f"- เปิดอยู่ {p['open']} ดีล มูลค่า {amounts_text(p['value'])} · คิดตามโอกาสปิด {amounts_text(p['weighted'])}",
            f"- ขั้น: {counts_text(p['stages'], STAGE_TH)}",
            f"- บริการ: {counts_text(p['services'])}",
            f"- ที่มา: {counts_text(p['sources'])}",
            f"- ยังไม่เคยติดต่อ {p['never_contacted']} · เลยวันนัดทำต่อ {len(p['overdue'])}{overdue}"
            f" · ไม่มีขั้นต่อไป {len(p['no_next_step'])}",
            f"- ปิดได้ {p['won']} · ไม่ได้งาน {p['lost']} · อัตราปิด {rate_text(p['win_rate'])}"]
    if p["full_stages"]:
        out.append(f"- ขั้นที่มีตั้งแต่ {STAGE_CAP} ดีล อ่านได้ไม่ครบ: {', '.join(p['full_stages'])}")
    if p["average_won_thb"] is not None:
        out.append(f"- ดีลที่ปิดได้เฉลี่ย {p['average_won_thb']:,.0f} บาท")
    if p["lost_reasons"]:
        out.append(f"- เหตุผลที่ปิดโดยไม่ได้งาน: {counts_text(p['lost_reasons'], LOST_REASONS | {'not-recorded': 'ไม่ได้จดไว้'})}")
    out += ["", "## ใบเสนอราคา", "", f"- ทั้งหมด {q['total']} ใบ: {counts_text(q['status'], QUOTE_TH)}",
            f"- ลูกค้ารับ {rate_text(q['accept_rate'])}", "", "## เงินที่ลงบัญชีแล้ว", "",
            "| งาน | จำนวนครั้ง | รวม | เฉลี่ยต่อครั้ง |", "|---|---:|---:|---:|"]
    for k in report["money"]:
        unit = "บาท" if k["currency"] == "THB" else k["currency"]
        average = f"{k['average']:,.0f} {unit}" if k["average"] is not None else "-"
        out.append(f"| {k['kind']} | {k['sales']} | {k['amount']:,.0f} {unit} | {average} |")
    out += ["", "## จดเหตุผลเมื่อไม่ได้งาน", "",
            "บันทึกกิจกรรมในดีล ให้ช่อง outcome ขึ้นต้นด้วย `lost:` ตามด้วยรหัส เช่น `lost:price`", ""]
    out += [f"- `{code}` {label}" for code, label in LOST_REASONS.items()]
    return "\n".join(out) + "\n"


def page(body: str, current: bytes | None, today: dt.date) -> str:
    created = re.search(rb"^created: (\d{4}-\d\d-\d\d)", current or b"", re.MULTILINE)
    return "\n".join(["---", "title: รายงานการขาย", "status: active", "tags: [sales, report, generated]",
                      f"created: {created.group(1).decode() if created else today.isoformat()}",
                      f"updated: {today.isoformat()}",
                      "description: คนทัก ดีล ใบเสนอราคา และเงินจริงในหน้าเดียว สร้างจาก Fastwork, CRM และบัญชีรายได้",
                      "---", "", body])


def collect(crm: Any, gmail: Any, since: dt.date, today: dt.date, limit: int = 1500) -> dict[str, Any]:
    fastwork = [s for s in ims.SOURCES if s["platform"] == "fastwork"]
    events, gaps, _ = ims.read_events(gmail, since, None, limit, sources=fastwork)
    deals = crm.deals()
    reasons = {d["id"]: lost_reason(crm.deal_activities(d["id"])) for d in deals if d.get("stage") == "closed_lost"}
    rows, _ = crm.revenue_all(since=since.isoformat())
    return {"since": since.isoformat(), "today": today.isoformat(), "unread_mails": len(gaps),
            "funnel": funnel(buyers_from(events, since), today), "pipeline": pipeline(deals, today, reasons),
            "quotes": quote_counts(crm.quotes()), "money": money(rows, since)}


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("--since", type=dt.date.fromisoformat, help="first day (default: 1 January of this year)")
    parser.add_argument("--json", action="store_true", help="machine output")
    parser.add_argument("--publish", action="store_true", help=f"write {REPORT_PATH} to the knowledge store")
    args = parser.parse_args(list(argv) if argv is not None else None)
    today = dt.datetime.now(ims.BANGKOK).date()
    since = args.since or today.replace(month=1, day=1)

    from crm_ledger import open_crm_ledger  # noqa: PLC0415 - credentials only when really reading
    report = collect(open_crm_ledger(), ims.Gmail(), since, today)
    body = render(report)
    print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else body)
    if args.publish:
        from knowledge_store import open_store  # noqa: PLC0415
        store = open_store()
        if store is None:
            print("sales-report: the knowledge store is not configured", file=sys.stderr)
            return 2
        found = store.get(REPORT_PATH)
        version = store.put(REPORT_PATH, page(body, found[0] if found else None, today).encode("utf-8"),
                            if_version=found[1] if found else 0)
        print(f"sales-report: published {REPORT_PATH} v{version}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
