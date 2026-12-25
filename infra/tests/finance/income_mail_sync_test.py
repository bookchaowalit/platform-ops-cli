#!/usr/bin/env python3
"""Offline tests: income_mail_sync parses payment mails, builds orders and plans ledger writes.

Every buyer, amount, order code and mail text here is made up (this repository is public).
"""
from __future__ import annotations

import atexit
import base64
import contextlib
import datetime as dt
import io
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "infra/scripts/sync"), str(ROOT / "infra/scripts/utils")]
import income_mail_sync as ims  # noqa: E402

# Never touch the owner's real decision log or exceptions file from a test run.
_SANDBOX = tempfile.mkdtemp(prefix="income-watch-test-")
atexit.register(shutil.rmtree, _SANDBOX, True)
os.environ["INCOME_WATCH_DECISIONS"] = str(Path(_SANDBOX) / "state" / "decisions.jsonl")
os.environ["INCOME_WATCH_EXCEPTIONS"] = str(Path(_SANDBOX) / "no-exceptions.yaml")

TODAY = dt.date(2030, 3, 31)
SOURCE = {s["platform"]: s for s in ims.SOURCES}


def mail(platform: str, subject: str, text: str, day: str, mail_id: str = "m") -> ims.Mail:
    return ims.Mail(mail_id, platform, dt.date.fromisoformat(day), subject, text)


def parse(platform: str, subject: str, text: str, day: str = "2030-03-01", mail_id: str = "m"):
    return ims.parse_mail(mail(platform, subject, text, day, mail_id), SOURCE[platform])


# Made-up Fastwork mails (same shape as the real ones, invented names and numbers).
def fw_paid(buyer: str, amount: str, work: str, day: str, mail_id: str):
    return parse("fastwork", f'ยินดีด้วยคุณ Test Person! ผู้ว่าจ้าง "{buyer}" ได้ชำระเงินแล้ว',
                 f"ผู้ว่าจ้าง \"{buyer}\" ได้ชำระเงินแล้ว รายละเอียดดังนี้:\nงาน: {work}\nยอดชำระ: {amount} บาท\n", day, mail_id)


def fw_approved(ref: str, buyer: str, net: str, day: str, mail_id: str):
    return parse("fastwork", f"ผู้จ้างอนุมัติงานแล้ว({ref}) กรุณาให้เรตติ้งและรีวิวกับคุณ {buyer} ด้วยค่ะ",
                 f"{buyer} ได้อนุมัติงานของคุณ แล้ว\nทางระบบได้ทำการโอนเงินจำนวน {net} บาท ( หลังหักค่าธรรมเนียม)",
                 day, mail_id)


def fw_payout(amount: str, day: str, mail_id: str):
    return parse("fastwork", "แจ้งโอนเงินเข้าบัญชีธนาคารของท่านเรียบร้อยแล้ว",
                 f"Fastwork ได้ดำเนินการโอนเงินเข้าบัญชีธนาคารของท่าน\nจำนวนเงิน: {amount} บาท (หลังหักค่าธรรมเนียม)",
                 day, mail_id)


class ParseTest(unittest.TestCase):
    def test_fastwork_mails(self):
        paid = fw_paid("buyer-alpha", "1,234.50", "ทำ SEO ตัวอย่าง", "2030-03-01", "p1")
        self.assertEqual((paid.stage, paid.amount, paid.buyer, paid.currency), ("paid", 1234.5, "buyer-alpha", "THB"))
        self.assertEqual(paid.work, "ทำ SEO ตัวอย่าง")
        approved = fw_approved("TESTAB12", "buyer-alpha", "1,100.00", "2030-03-05", "a1")
        self.assertEqual((approved.stage, approved.ref, approved.amount, approved.net), ("approved", "TESTAB12", 1100.0, True))
        self.assertEqual(approved.buyer, "buyer-alpha")
        payout = fw_payout("1,089.00", "2030-03-08", "o1")
        self.assertEqual((payout.stage, payout.amount), ("payout", 1089.0))
        ordered = parse("fastwork", "คุณได้รับออเดอร์ใหม่ (TESTCD34)",
                        'ผู้ว่าจ้าง buyer-beta สนใจงาน "เว็บไซต์หน้าเดียว ตัวอย่าง" ของคุณ')
        self.assertEqual((ordered.stage, ordered.ref, ordered.buyer), ("ordered", "TESTCD34", "buyer-beta"))

    def test_expense_mail_and_gaps(self):
        self.assertIsNone(parse("fastwork", "ฟรีแลนซ์ CleanerX(TESTEF56) ได้ส่งงานให้คุณเพื่ออนุมัติ", "x"))
        self.assertEqual(parse("fastwork", "ข่าวใหม่จาก Fastwork", "x"), "unparsed")
        # A paid mail without an amount is a gap, never a zero.
        self.assertEqual(parse("fastwork", 'ผู้ว่าจ้าง "buyer-alpha" ได้ชำระเงินแล้ว', "งาน: x"), "unparsed")

    def test_upwork_mails(self):
        offer = parse("upwork", "You got a job offer, Test!",
                      "Offer details\nClient\nClient Q. (Example Co)\nContract title\nExample Funnel Audit\n"
                      'Estimated budget\n$80.00\nMilestone 1\n"Step one" - $80.00 - Due Mar 9, 2030')
        self.assertEqual((offer.stage, offer.work, offer.amount), ("ordered", "Example Funnel Audit", 80.0))
        self.assertEqual(offer.milestones, {"Step one": 80.0})
        approved = parse("upwork", 'The milestone "Step one" of contract "Example Funnel Audit" has been approved',
                         "Contract action taken by Client Q.\non contract #12345678: https://example.invalid/workroom/12345678")
        self.assertEqual((approved.stage, approved.ref, approved.amount), ("approved", "12345678", None))
        priced = parse("upwork", 'The milestone "Step two ($40 / 1 day)" of contract "Example Funnel Audit" has been approved',
                       "on contract #12345678")
        self.assertEqual(priced.amount, 40.0)
        payout = parse("upwork", "Your payment has been processed", "Amount paid\n$71.01 USD\nAmount you should receive")
        self.assertEqual((payout.stage, payout.amount, payout.currency), ("payout", 71.01, "USD"))
        self.assertIsNone(parse("upwork", "We’ve initiated withdrawal of your Upwork balance", "x"))
        self.assertIsNone(parse("upwork", "An unknown device or browser has been used to access your account", "x"))

    def test_etsy_and_payoneer(self):
        sale = parse("etsy", "You made a sale on Etsy", "Order number: #9990001\nItem: Example planner\nOrder total: USD $12.50")
        self.assertEqual((sale.stage, sale.ref, sale.amount, sale.currency), ("sale", "9990001", 12.5, "USD"))
        statement = parse("etsy", "Your Etsy statement for February 2030 is ready", "")
        self.assertEqual(statement.stage, "statement")
        paid = parse("payoneer", "You've received a payment", "You received $25.00 from Example Market")
        self.assertEqual((paid.stage, paid.amount), ("payout", 25.0))
        self.assertIsNone(parse("payoneer", "Your Payoneer Account Password Has Been Changed", "x"))

    def test_message_text_strips_html(self):
        body = "<html><head><style>p{color:red}</style></head><body><p>ยอดชำระ: 10.00 บาท</p><td>x</td></body></html>"
        message = {"id": "m1", "internalDate": str(int(dt.datetime(2030, 3, 1, 20, tzinfo=dt.timezone.utc).timestamp() * 1000)),
                   "payload": {"mimeType": "text/html", "headers": [{"name": "Subject", "value": "s"}],
                               "body": {"data": base64.urlsafe_b64encode(body.encode()).decode().rstrip("=")}}}
        parsed = ims.mail_from_api(message, "fastwork")
        self.assertEqual(parsed.date, dt.date(2030, 3, 2))  # 20:00 UTC is the next day in Bangkok
        self.assertIn("ยอดชำระ: 10.00 บาท", parsed.text)
        self.assertNotIn("color", parsed.text)


def fastwork_cycle():
    """Two monthly cycles of one buyer, one one-off job and a batched payout (all made up)."""
    return [
        fw_paid("buyer-alpha", "1,000.00", "ทำ SEO ตัวอย่าง", "2030-01-05", "p1"),
        fw_approved("TESTAA11", "buyer-alpha", "900.00", "2030-02-01", "a1"),
        fw_paid("buyer-alpha", "980.00", "ทำ SEO ตัวอย่าง", "2030-02-04", "p2"),
        fw_paid("buyer-gamma", "500.00", "เว็บไซต์หน้าเดียว ตัวอย่าง", "2030-02-10", "p3"),
        fw_approved("TESTBB22", "buyer-gamma", "450.00", "2030-02-20", "a2"),
        fw_approved("TESTCC33", "buyer-alpha", "880.00", "2030-03-02", "a3"),
        fw_payout("1,350.00", "2030-02-25", "o1"),  # covers TESTAA11 + TESTBB22 less a 0% fee
        fw_paid("buyer-delta", "300.00", "ทำ SEO ตัวอย่าง", "2030-03-28", "p4"),
    ]


class OrdersTest(unittest.TestCase):
    def test_payments_link_to_later_approvals_by_buyer(self):
        orders, unmatched, dropped = ims.build_orders(fastwork_cycle(), TODAY)
        by_ref = {o.ref: o for o in orders if o.ref}
        self.assertEqual((by_ref["TESTAA11"].gross, by_ref["TESTAA11"].net), (1000.0, 900.0))
        self.assertEqual(by_ref["TESTCC33"].gross, 980.0)  # the second payment goes to the second approval
        self.assertEqual(by_ref["TESTBB22"].gross, 500.0)
        self.assertEqual(by_ref["TESTAA11"].stage, "payout")
        self.assertEqual(by_ref["TESTBB22"].stage, "payout")
        self.assertEqual(by_ref["TESTCC33"].stage, "approved")
        self.assertEqual(unmatched, [])
        self.assertEqual(dropped, 0)
        alone = [o for o in orders if o.ref is None]
        self.assertEqual([(o.buyer, o.stage) for o in alone], [("buyer-delta", "paid")])

    def test_old_inquiries_are_dropped(self):
        old = parse("fastwork", "คุณได้รับออเดอร์ใหม่ (TESTZZ99)", 'ผู้ว่าจ้าง buyer-z สนใจงาน "x"', "2030-01-01")
        new = parse("fastwork", "คุณได้รับออเดอร์ใหม่ (TESTYY88)", 'ผู้ว่าจ้าง buyer-y สนใจงาน "x"', "2030-03-25")
        orders, _unmatched, dropped = ims.build_orders([old, new], TODAY)
        self.assertEqual([o.ref for o in orders], ["TESTYY88"])
        self.assertEqual(dropped, 1)

    def test_upwork_milestones_and_cancelled_contract(self):
        events = [
            parse("upwork", "You got a job offer, Test!", 'Client\nClient Q.\nContract title\nExample Funnel Audit\n'
                  'Estimated budget\n$80.00\n"Step one" - $80.00 - Due', "2030-01-10", "u1"),
            parse("upwork", "Your contract has started",
                  "contract for Example Funnel Audit: https://example.invalid/workroom/12345678/overview", "2030-01-11", "u2"),
            parse("upwork", 'The milestone "Step one" of contract "Example Funnel Audit" has been approved',
                  "on contract #12345678", "2030-01-20", "u3"),
            parse("upwork", 'The milestone "Step two" of contract "Example Funnel Audit" has been approved',
                  "on contract #12345678", "2030-02-01", "u4"),
            parse("upwork", "Your payment has been processed", "Amount paid\n$71.01 USD", "2030-01-25", "u5"),
            parse("upwork", "Your payment has been processed", "Amount paid\n$71.01 USD", "2030-02-05", "u6"),
            parse("upwork", "Example Ltd hired you for: Example Admin Help",
                  "https://example.invalid/workroom/87654321/overview", "2030-01-02", "u7"),
            parse("upwork", "Your contract has ended", "Your contract for Example Admin Help: "
                  "https://example.invalid/workroom/87654321/overview ended.\nAmount Paid\n$0.00\nAmount Agreed\n$50.00",
                  "2030-01-09", "u8"),
        ]
        orders, unmatched, dropped = ims.build_orders(events, TODAY)
        self.assertEqual(dropped, 1)  # the contract that ended unpaid
        self.assertEqual(unmatched, [])
        by_name = {o.events[-1].milestone if o.events[-1].stage == "approved" else
                   next(e.milestone for e in o.events if e.stage == "approved"): o for o in orders}
        self.assertEqual(sorted(by_name), ["Step one", "Step two"])
        self.assertTrue(all(o.id.startswith("12345678-") for o in orders))
        self.assertEqual(by_name["Step one"].gross, 80.0)  # the price came from the offer
        self.assertIsNone(by_name["Step two"].gross)
        self.assertEqual(by_name["Step one"].stage, "payout")
        self.assertEqual(by_name["Step two"].stage, "payout")  # one payout settles one unpriced milestone
        # A window that no longer holds the first milestone keeps the second one's id (no renumbering).
        later, _u, _d = ims.build_orders([e for e in events if e.mail_id in ("u4", "u6")], TODAY)
        self.assertEqual([o.id for o in later], [by_name["Step two"].id])


def ledger_row(row_id, key, amount, day, currency="THB", received=True, **extra):
    return {"id": row_id, "idempotency_key": key, "amount": amount, "currency": currency, "revenue_date": day,
            "received": received, "entry_type": "revenue", "source_name": extra.get("source_name", "Example"),
            "description": extra.get("description", "")}


class LedgerTest(unittest.TestCase):
    def setUp(self):
        self.orders, _u, _d = ims.build_orders(fastwork_cycle(), TODAY)
        self.by_ref = {o.ref or o.buyer: o for o in self.orders}

    def test_match_passes(self):
        rows = [
            ledger_row(1, "fastwork-v1:buyeralpha:2030-01-05", 1000.0, "2030-01-05"),   # exact legacy key
            ledger_row(2, "recovery-example:2030-02", 1000.0, "2030-02-01", received=False),  # fuzzy, same cycle
            ledger_row(3, "manual-example", 500.0, "2030-02-12", currency="USD"),         # other currency
            ledger_row(4, "upwork-example", 500.0, "2030-02-12", description="Upwork job"),  # other platform
        ]
        matched = ims.match_ledger(self.orders, rows)
        self.assertEqual(matched[self.by_ref["TESTAA11"].uid][1], "key")
        self.assertEqual(matched[self.by_ref["TESTCC33"].uid][0]["id"], 2)
        self.assertNotIn(self.by_ref["TESTBB22"].uid, matched)

    def test_plan_and_apply(self):
        rows = [ledger_row(1, "fastwork-v1:buyeralpha:2030-01-05", 1010.0, "2030-01-05"),
                ledger_row(2, "recovery-example:2030-02", 1000.0, "2030-02-01", received=False),
                ledger_row(5, "manual-gamma", 480.0, "2030-02-12", received=True,
                           description="Fastwork buyer buyer-gamma")]
        matched = ims.match_ledger(self.orders, rows)
        actions = ims.plan_actions(self.orders, matched, dt.date(2030, 1, 1), rows)
        kinds = sorted((a["action"], a.get("row")) for a in actions)
        self.assertIn(("check_received", 2), kinds)  # a date/amount-only match is never written
        self.assertNotIn("mark_received", [k for k, _ in kinds])
        # Old-style key, sure match or near match: none is this tool's own key, so nothing is corrected.
        self.assertEqual(sorted(r for k, r in kinds if k == "check_amount"), [1, 2, 5])
        self.assertNotIn("fix_amount", [k for k, _ in kinds])
        adds = [a["fields"] for a in actions if a["action"] == "add"]
        self.assertEqual([a["idempotency_key"] for a in adds],
                         [f"fastwork-mail-v1:buyerdelta-2030-03-28-{ims._digest('p4', 6)}"])
        self.assertEqual((adds[0]["amount"], adds[0]["received"], adds[0]["source_type"]), (300.0, False, "subscription"))
        self.assertNotIn("{", adds[0]["notes"])  # the API rejects JSON-looking notes

        ledger = FakeLedger()
        done = ims.apply_actions(ledger, actions, fix_amounts=False)
        self.assertEqual([c[0] for c in ledger.calls], ["add"])
        self.assertEqual(len(done), 1)

        ledger = FakeLedger()
        ims.apply_actions(ledger, actions, fix_amounts=True)
        self.assertEqual([c[0] for c in ledger.calls], ["add"])
        self.assertFalse(any(c[1].get("amount", 0) < 0 for c in ledger.calls if c[0] == "add"))

    def test_received_only_on_a_sure_match(self):
        rows = [ledger_row(1, "fastwork-v1:buyeralpha:2030-01-05", 1000.0, "2030-01-05"),
                ledger_row(2, "manual-2030-02", 990.0, "2030-02-03", received=False,
                           description="Fastwork buyer buyer-alpha - SEO"),
                ledger_row(3, "manual-gamma", 500.0, "2030-02-10", received=False, description="Fastwork job")]
        matched = ims.match_ledger(self.orders, rows)
        actions = {a.get("row"): a["action"] for a in ims.plan_actions(self.orders, matched, dt.date(2030, 1, 1), rows)
                   if a["action"] in ("mark_received", "check_received")}
        self.assertEqual(actions, {2: "check_received", 3: "check_received"})  # neither is this tool's own key

    def test_needs_owner_when_gross_is_unknown(self):
        events = [fw_approved("TESTDD44", "buyer-eps", "640.00", "2030-03-10", "a9")]
        orders, _u, _d = ims.build_orders(events, TODAY)
        actions = ims.plan_actions(orders, {}, dt.date(2030, 1, 1))
        self.assertEqual([a["action"] for a in actions], ["needs_owner"])

    def test_stuck(self):
        stuck = ims.stuck_list(self.orders, {}, dt.date(2030, 4, 30))
        reasons = {(s["reason"]) for s in stuck}
        self.assertEqual(reasons, {"approved_no_payout", "paid_not_approved"})


class ReviewFixesTest(unittest.TestCase):
    def test_amount_formats(self):
        self.assertEqual([ims.money(v) for v in ("9,823.00", "1234.50", "12,50", "1.234,56", "1,234", "150")],
                         [9823.0, 1234.5, 12.5, 1234.56, 1234.0, 150.0])
        offer = parse("upwork", "You got a job offer, Test!", 'Contract title\nExample Build\n'
                      '"Big step" - $1234.50 - Due Mar 9\n"Small step" - $1,000.25 - Due')
        self.assertEqual(offer.milestones, {"Big step": 1234.5, "Small step": 1000.25})
        priced = parse("upwork", 'The milestone "Phase ($1234.50)" of contract "Example Build" has been approved', "")
        self.assertEqual(priced.amount, 1234.5)
        sale = parse("etsy", "You made a sale on Etsy", "Order number: #9990002\nOrder total: EUR 12,50")
        self.assertEqual((sale.amount, sale.currency), (12.5, "EUR"))

    def test_buyer_slugs_and_keys_never_collide(self):
        self.assertEqual(ims.slug("Buyer Alpha"), "buyeralpha")
        thai_a, thai_b = ims.slug("ผู้ซื้อหนึ่ง"), ims.slug("ผู้ซื้อสอง")
        self.assertNotEqual(thai_a, thai_b)
        self.assertNotIn("unknown", thai_a + thai_b)
        events = [fw_paid("buyer-alpha", "100.00", "งานตัวอย่าง", "2030-03-20", "x1"),
                  fw_paid("buyer-alpha", "100.00", "งานตัวอย่าง", "2030-03-20", "x2")]
        orders, _u, _d = ims.build_orders(events, TODAY)
        self.assertEqual(len({o.id for o in orders}), 2)
        self.assertEqual(len({ims.order_key(o) for o in orders}), 2)

    def test_out_of_order_approvals_pair_by_amount(self):
        events = [fw_paid("buyer-alpha", "1,000.00", "งานตัวอย่าง", "2030-03-01", "q1"),
                  fw_paid("buyer-alpha", "5,000.00", "งานตัวอย่าง", "2030-03-03", "q2"),
                  fw_approved("TESTQQ22", "buyer-alpha", "4,500.00", "2030-03-10", "q3"),  # the second job first
                  fw_approved("TESTQQ11", "buyer-alpha", "900.00", "2030-03-20", "q4")]
        orders, _u, _d = ims.build_orders(events, TODAY)
        by_ref = {o.ref: o for o in orders}
        self.assertEqual(by_ref["TESTQQ22"].gross, 5000.0)
        self.assertEqual(by_ref["TESTQQ11"].gross, 1000.0)

    def test_ambiguous_pairing_stays_apart(self):
        events = [fw_paid("buyer-alpha", "1,000.00", "งานตัวอย่าง", "2030-03-01", "r1"),
                  fw_paid("buyer-alpha", "1,050.00", "งานตัวอย่าง", "2030-03-02", "r2"),
                  fw_approved("TESTRR11", "buyer-alpha", "950.00", "2030-03-10", "r3")]
        orders, _u, _d = ims.build_orders(events, TODAY)
        approval = next(o for o in orders if o.ref == "TESTRR11")
        self.assertIsNone(approval.gross)
        self.assertTrue(approval.ambiguous)
        report = ims.build_report(orders, {}, [], [], [], [], {}, dt.date(2030, 3, 1), TODAY, None, 0)
        self.assertIn("ต้องให้เจ้าของดู", ims.render_text(report))

    def test_deleted_mail_is_skipped(self):
        gmail = FakeGmail({"fastwork": [
            ('ผู้ว่าจ้าง "buyer-alpha" ได้ชำระเงินแล้ว', "งาน: x\nยอดชำระ: 100.00 บาท", "2030-03-20"),
            ('ผู้ว่าจ้าง "buyer-beta" ได้ชำระเงินแล้ว', "งาน: x\nยอดชำระ: 200.00 บาท", "2030-03-21")]})
        gmail.gone = {"fastwork:0"}
        events, _gaps, counts = ims.read_events(gmail, dt.date(2030, 3, 1), None, 100)
        self.assertEqual([e.buyer for e in events], ["buyer-beta"])
        self.assertEqual(counts["skipped_gone"], 1)


class ReviewRoundTwoTest(unittest.TestCase):
    def test_etsy_payout_settles_sales(self):
        sale = parse("etsy", "You made a sale on Etsy", "Order number: #9990003\nOrder total: USD $20.00", "2030-03-02", "e1")
        payout = parse("etsy", "Your Etsy deposit is on its way", "Deposit amount: USD $17.40", "2030-03-09", "e2")
        orders, unmatched, _d = ims.build_orders([sale, payout], TODAY)
        self.assertEqual(unmatched, [])
        self.assertEqual(orders[0].stage, "payout")
        row = ledger_row(7, "etsy-mail-v1:9990003", 20.0, "2030-03-02", currency="USD", received=False)
        actions = ims.plan_actions(orders, ims.match_ledger(orders, [row]), dt.date(2030, 3, 1))
        self.assertEqual([(a["action"], a["row"]) for a in actions], [("mark_received", 7)])

    def test_old_key_row_goes_to_one_order(self):
        events = [fw_paid("buyer-alpha", "100.00", "งานตัวอย่าง", "2030-03-20", "k1"),
                  fw_paid("buyer-alpha", "250.00", "งานตัวอย่าง", "2030-03-20", "k2")]
        orders, _u, _d = ims.build_orders(events, TODAY)
        row = ledger_row(8, "fastwork-v1:buyeralpha:2030-03-20", 250.0, "2030-03-20")
        matched = ims.match_ledger(orders, [row])
        self.assertEqual([o.gross for o in orders if o.uid in matched], [250.0])
        actions = ims.plan_actions(orders, matched, dt.date(2030, 3, 1), [row])
        # The row is the 250 order's (closest amount); 100 is more than 20% away, so it does not block.
        self.assertEqual([(a["action"], a["fields"]["amount"]) for a in actions], [("add", 100.0)])
        self.assertEqual(actions[0]["fields"]["idempotency_key"], ims.order_key(next(o for o in orders if o.gross == 100)))

    def test_claimed_row_leaves_the_fuzzy_pool(self):
        events = [fw_paid("buyer-alpha", "100.00", "งานตัวอย่าง", "2030-03-20", "c1"),
                  fw_paid("buyer-beta", "100.00", "งานตัวอย่าง", "2030-03-21", "c2")]
        orders, _u, _d = ims.build_orders(events, TODAY)
        alpha = next(o for o in orders if o.buyer == "buyer-alpha")
        rows = [ledger_row(9, ims.order_key(alpha), 100.0, "2030-03-20")]
        matched = ims.match_ledger(orders, rows)
        self.assertEqual({o.buyer: matched[o.uid][1] for o in orders if o.uid in matched}, {"buyer-alpha": "key"})

    def test_payment_before_window_still_marks_received(self):
        events = [fw_paid("buyer-alpha", "1,000.00", "งานตัวอย่าง", "2030-01-20", "w1"),
                  fw_approved("TESTWW11", "buyer-alpha", "900.00", "2030-03-05", "w2")]
        orders, _u, _d = ims.build_orders(events, TODAY)
        rows = [ledger_row(10, "fastwork-v1:buyeralpha:2030-01-20", 1200.0, "2030-01-20", received=False)]
        actions = ims.plan_actions(orders, ims.match_ledger(orders, rows), dt.date(2030, 3, 1))
        self.assertEqual([(a["action"], a["row"]) for a in actions], [("check_received", 10)])  # old key: report only

    def test_amount_fix_needs_a_sure_match(self):
        orders, _u, _d = ims.build_orders([fw_paid("buyer-alpha", "1,000.00", "งานตัวอย่าง", "2030-03-20", "f1")],
                                          TODAY)
        rows = [ledger_row(11, "manual-row", 1030.0, "2030-03-19")]  # fuzzy: no platform, no buyer
        actions = ims.plan_actions(orders, ims.match_ledger(orders, rows), dt.date(2030, 3, 1))
        self.assertEqual([a["action"] for a in actions], ["check_amount"])
        ledger = FakeLedger()
        self.assertEqual(ims.apply_actions(ledger, actions, fix_amounts=True), [])
        self.assertEqual(ledger.calls, [])

    def test_gmail_dates_cut_on_bangkok_days(self):
        gmail = FakeGmail({"fastwork": [
            ('ผู้ว่าจ้าง "buyer-alpha" ได้ชำระเงินแล้ว', "งาน: x\nยอดชำระ: 100.00 บาท", "2030-03-20T23:30:00+07:00"),
            ('ผู้ว่าจ้าง "buyer-beta" ได้ชำระเงินแล้ว', "งาน: x\nยอดชำระ: 200.00 บาท", "2030-03-20T18:30:00+00:00"),
        ]})
        events, _gaps, _counts = ims.read_events(gmail, dt.date(2030, 3, 1), dt.date(2030, 3, 20), 100)
        self.assertEqual([e.buyer for e in events], ["buyer-alpha"])  # 18:30 UTC is already 21 March in Bangkok
        query = next(q for q in gmail.queries if q.startswith("from:(hello@fastwork.co OR fastwork.com)"))
        self.assertIn("after:2030/01/14", query)
        self.assertIn("before:2030/03/22", query)


class ReviewRoundThreeTest(unittest.TestCase):
    def test_currency_must_match(self):
        sale = parse("etsy", "You made a sale on Etsy", "Order number: #9990004\nOrder total: USD $20.00", "2030-03-02", "e3")
        payout = parse("etsy", "Your Etsy deposit is on its way", "Deposit amount: EUR 17,40", "2030-03-09", "e4")
        orders, unmatched, _d = ims.build_orders([sale, payout], TODAY)
        self.assertEqual(orders[0].stage, "sale")
        self.assertEqual([e.currency for e in unmatched], ["EUR"])
        rows = [ledger_row(12, "manual-shop", 20.0, "2030-03-02", currency="EUR")]
        self.assertEqual(ims.match_ledger(orders, rows), {})
        actions = ims.plan_actions(orders, {}, dt.date(2030, 3, 1), rows)
        self.assertEqual([a["action"] for a in actions], ["add"])  # the EUR row is no candidate

    def test_no_add_when_a_row_may_already_hold_it(self):
        events = [fw_paid("buyer-alpha", "100.00", "งานตัวอย่าง", "2030-03-20", "n1"),
                  fw_paid("buyer-alpha", "250.00", "งานตัวอย่าง", "2030-03-20", "n2")]
        orders, _u, _d = ims.build_orders(events, TODAY)
        rows = [ledger_row(13, "fastwork-v1:buyeralpha:2030-03-20", 250.0, "2030-03-20"),
                ledger_row(14, "manual-alpha-extra", 100.0, "2030-03-21", description="Fastwork buyer-alpha extra")]
        matched = ims.match_ledger(orders, rows)
        loser = next(o for o in orders if o.gross == 100.0)
        self.assertNotIn(loser.uid, matched)
        actions = ims.plan_actions(orders, matched, dt.date(2030, 3, 1), rows)
        # Row 14 names this buyer, same amount, a day apart: rule (b) blocks the add.
        self.assertEqual([(a["action"], a["rows"]) for a in actions], [("check_add", [14])])
        report = ims.build_report(orders, matched, actions, [], [], [], {}, dt.date(2030, 3, 1), TODAY, None, 0)
        self.assertIn("ไม่เพิ่มอัตโนมัติ", ims.render_text(report))
        self.assertEqual(ims.apply_actions(FakeLedger(), actions, fix_amounts=True), [])

    def test_rows_naming_a_buyer_go_to_that_buyer(self):
        events = [fw_paid("buyer-alpha", "100.00", "งานตัวอย่าง", "2030-03-15", "b1"),
                  fw_paid("buyer-beta", "100.00", "งานตัวอย่าง", "2030-03-10", "b2")]
        orders, _u, _d = ims.build_orders(events, TODAY)
        rows = [ledger_row(15, "manual-1", 100.0, "2030-03-10", description="Fastwork buyer-alpha job")]
        matched = ims.match_ledger(orders, rows)
        owner = {o.buyer: matched[o.uid][0]["id"] for o in orders if o.uid in matched}
        self.assertEqual(owner, {"buyer-alpha": 15})  # beta's closer date does not steal it
        actions = ims.plan_actions(orders, matched, dt.date(2030, 3, 1), rows)
        # Beta cannot take alpha's row, and a row naming another buyer never blocks beta's add.
        self.assertEqual([a["action"] for a in actions], ["add"])

    def test_equal_candidates_are_reported_not_written(self):
        events = [fw_paid("buyer-alpha", "100.00", "งานตัวอย่าง", "2030-03-10", "t1"),
                  fw_approved("TESTTT11", "buyer-alpha", "90.00", "2030-03-12", "t2"),
                  fw_paid("buyer-beta", "100.00", "งานตัวอย่าง", "2030-03-11", "t3"),
                  fw_approved("TESTTT22", "buyer-beta", "90.00", "2030-03-13", "t4")]
        orders, _u, _d = ims.build_orders(events, TODAY)
        rows = [ledger_row(16, "manual-2", 100.0, "2030-03-10", received=False, description="Fastwork job")]
        matched = ims.match_ledger(orders, rows)
        self.assertEqual([how for _row, how in matched.values()], ["fuzzy (contested)"])
        actions = ims.plan_actions(orders, matched, dt.date(2030, 3, 1))
        self.assertEqual(sorted(a["action"] for a in actions), ["check_add", "check_received"])

    def test_names_compare_whole(self):
        events = [fw_paid("ann", "100.00", "งานตัวอย่าง", "2030-03-10", "s1"),
                  fw_approved("TESTSS11", "ann", "90.00", "2030-03-12", "s2")]
        orders, _u, _d = ims.build_orders(events, TODAY)
        rows = [ledger_row(17, "manual-3", 100.0, "2030-03-10", received=False, description="Fastwork buyer joann")]
        matched = ims.match_ledger(orders, rows)
        self.assertFalse(ims.confident_match(orders[0], *matched[orders[0].uid]))
        self.assertEqual([a["action"] for a in ims.plan_actions(orders, matched, dt.date(2030, 3, 1))],
                         ["check_received"])
        named = ledger_row(18, "manual-4", 100.0, "2030-03-10", description="Fastwork buyer ann")
        self.assertTrue(ims.confident_match(orders[0], named, "fuzzy"))


class WriteRulesTest(unittest.TestCase):
    """Round 4: matching shapes the report only; writes follow four plain rules."""

    def sale(self, ref, amount, day, mail_id):
        return parse("etsy", "You made a sale on Etsy", f"Order number: #{ref}\nOrder total: USD ${amount}", day, mail_id)

    def test_rule1_add_only_without_any_candidate_row(self):
        orders, _u, _d = ims.build_orders([self.sale("9990010", "20.00", "2030-03-10", "w1")], TODAY)
        since = dt.date(2030, 3, 1)
        self.assertEqual([a["action"] for a in ims.plan_actions(orders, {}, since, [])], ["add"])
        self.assertEqual([a["action"] for a in ims.plan_actions(orders, {}, since, None)], ["check_add"])

        def plan(row):
            return [(a["action"], a.get("rows")) for a in
                    ims.plan_actions(orders, ims.match_ledger(orders, [row]), since, [row])]

        # (c) a recovery-style row (no buyer, no platform key): 10% and 20 days.
        # 21.5 is 7.5% away: no report match (5%), but close enough to block (10%).
        self.assertEqual(plan(ledger_row(20, "recovery-x:2030-03", 21.5, "2030-03-25", currency="USD")),
                         [("check_add", [20])])
        self.assertEqual(plan(ledger_row(21, "recovery-x:2030-04", 21.5, "2030-04-05", currency="USD"))[0][0], "add")
        self.assertEqual(plan(ledger_row(22, "recovery-x:2030-03b", 25.0, "2030-03-12", currency="USD"))[0][0], "add")
        # (c) holds whatever platform an unnamed row names (Etsy money booked as Payoneer, too).
        self.assertEqual(plan(ledger_row(23, "etsy-v1:shop:2030-03-10", 21.5, "2030-03-10", currency="USD")),
                         [("check_add", [23])])
        self.assertEqual(plan(ledger_row(25, "payoneer-in-1", 21.5, "2030-03-12", currency="USD",
                                         description="Payoneer transfer")), [("check_add", [25])])
        # Another currency never blocks.
        self.assertEqual(plan(ledger_row(24, "manual-d", 20.0, "2030-03-10", currency="THB"))[0][0], "add")

    def test_rule1_named_rows(self):
        events = [fw_paid("buyer-alpha", "1,000.00", "งานตัวอย่าง", "2030-03-10", "y1"),
                  fw_paid("buyer-beta", "500.00", "งานตัวอย่าง", "2030-03-10", "y2")]
        orders, _u, _d = ims.build_orders(events, TODAY)
        alpha = next(o for o in orders if o.buyer == "buyer-alpha")
        since = dt.date(2030, 3, 1)

        def plan(row):
            return {a["order"]: a["action"] for a in
                    ims.plan_actions(orders, ims.match_ledger(orders, [row]), since, [row])}[alpha.uid]

        # (b) this buyer: within 20% and 31 days blocks; further away it does not.
        self.assertEqual(plan(ledger_row(30, "manual-1", 1150.0, "2030-04-05", description="Fastwork buyer-alpha")),
                         "check_add")
        self.assertEqual(plan(ledger_row(31, "manual-2", 1000.0, "2030-04-15", description="Fastwork buyer-alpha")),
                         "add")
        self.assertEqual(plan(ledger_row(32, "manual-3", 1300.0, "2030-03-10", description="Fastwork buyer-alpha")),
                         "add")
        # A row naming a different buyer never blocks, even with the same amount and date.
        self.assertEqual(plan(ledger_row(33, "manual-4", 1000.0, "2030-03-10", description="Fastwork buyer-beta")),
                         "add")

    def test_rule1_ref_blocks_at_any_date(self):
        orders, _u, _d = ims.build_orders([self.sale("9990014", "20.00", "2030-03-10", "w6")], TODAY)
        row = ledger_row(34, "manual-g", 500.0, "2027-01-01", currency="USD", description="Etsy order 9990014")
        actions = ims.plan_actions(orders, ims.match_ledger(orders, [row]), dt.date(2030, 3, 1), [row])
        self.assertEqual([(a["action"], a["rows"]) for a in actions], [("check_add", [34])])

    def test_rule1_same_ref_with_a_different_amount_is_reported(self):
        orders, _u, _d = ims.build_orders([self.sale("9990011", "20.00", "2030-03-10", "w2")], TODAY)
        row = ledger_row(25, "manual-f", 30.0, "2030-03-10", currency="USD", description="Etsy order 9990011")
        matched = ims.match_ledger(orders, [row])
        self.assertEqual(matched, {})  # 50% apart: not a match for the report either
        self.assertEqual([a["action"] for a in ims.plan_actions(orders, matched, dt.date(2030, 3, 1), [row])],
                         ["check_add"])

    def test_rule2_and_rule4_write_only_on_own_key(self):
        events = [fw_paid("buyer-alpha", "1,000.00", "งานตัวอย่าง", "2030-03-02", "v1"),
                  fw_approved("TESTVV11", "buyer-alpha", "900.00", "2030-03-09", "v2")]
        orders, _u, _d = ims.build_orders(events, TODAY)
        since = dt.date(2030, 3, 1)
        own = ledger_row(26, ims.order_key(orders[0]), 990.0, "2030-03-02", received=False)
        actions = ims.plan_actions(orders, ims.match_ledger(orders, [own]), since, [own])
        self.assertEqual(sorted(a["action"] for a in actions), ["fix_amount", "mark_received"])
        old = ledger_row(27, "fastwork-v1:buyeralpha:2030-03-02", 990.0, "2030-03-02", received=False)
        actions = ims.plan_actions(orders, ims.match_ledger(orders, [old]), since, [old])
        self.assertEqual(sorted(a["action"] for a in actions), ["check_amount", "check_received"])
        ledger = FakeLedger()
        self.assertEqual(ims.apply_actions(ledger, actions, fix_amounts=True), [])
        self.assertEqual(ledger.calls, [])

    def test_rule3_payout_fitting_several_orders_settles_none(self):
        events = [self.sale("9990012", "20.00", "2030-03-02", "w3"), self.sale("9990013", "20.00", "2030-03-03", "w4"),
                  parse("etsy", "Your Etsy deposit is on its way", "Deposit amount: USD $17.40", "2030-03-09", "w5")]
        orders, unmatched, _d = ims.build_orders(events, TODAY)
        self.assertEqual([o.stage for o in orders], ["sale", "sale"])
        self.assertEqual([(e.amount, e.ambiguous) for e in unmatched], [(17.4, True)])
        report = ims.build_report(orders, {}, [], [], [], unmatched, {}, dt.date(2030, 3, 1), TODAY, None, 0)
        self.assertIn("เข้าได้กับหลายออเดอร์", ims.render_text(report))


class BookTest(unittest.TestCase):
    MAILS = {"fastwork": [('ผู้ว่าจ้าง "buyer-alpha" ได้ชำระเงินแล้ว', "งาน: ทำ SEO ตัวอย่าง\nยอดชำระ: 1,000.00 บาท",
                           "2030-03-27")]}

    def test_book_adds_one_check_add_order_once(self):
        ledger = StoringLedger([ledger_row(40, "recovery-x:2030-03", 1080.0, "2030-03-25")])  # blocks the add
        args = ["--today", TODAY.isoformat(), "--since", "2030-03-01"]
        report, _text = ims.run(ims.parse_args(args), gmail=FakeGmail(self.MAILS), ledger=ledger)
        check = [a for a in report["actions"] if a["action"] == "check_add"]
        self.assertEqual(len(check), 1)
        order_id = check[0]["order"]
        report, _text = ims.run(ims.parse_args(args + ["--apply", "--book", order_id]),
                                gmail=FakeGmail(self.MAILS), ledger=ledger)
        added = [c for c in ledger.calls if c[0] == "add"]
        self.assertEqual(len(added), 1)
        self.assertTrue(added[0][1]["idempotency_key"].startswith("fastwork-mail-v1:buyeralpha-2030-03-27-"))
        self.assertIn("created", report["applied"][0])
        # A second run is a no-op: the order now has its own row.
        report, _text = ims.run(ims.parse_args(args + ["--apply", "--book", order_id]),
                                gmail=FakeGmail(self.MAILS), ledger=ledger)
        self.assertEqual(len([c for c in ledger.calls if c[0] == "add"]), 1)
        self.assertIn("refused", report["applied"][0])

    def test_book_refuses_other_orders_and_needs_apply(self):
        ledger = StoringLedger([])
        report, _text = ims.run(ims.parse_args(["--today", TODAY.isoformat(), "--since", "2030-03-01",
                                                "--apply", "--book", "no-such-order"]),
                                gmail=FakeGmail(self.MAILS), ledger=ledger)
        self.assertIn("refused", report["applied"][0])
        self.assertEqual([c for c in ledger.calls if c[0] == "add"], [])
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            ims.parse_args(["--book", "x"])


class ReviewRoundFiveTest(unittest.TestCase):
    def test_whole_ledger_is_read(self):
        mails = {"fastwork": [('ผู้ว่าจ้าง "buyer-alpha" ได้ชำระเงินแล้ว', "งาน: x\nยอดชำระ: 100.00 บาท", "2030-03-27")]}
        old = ledger_row(50, "manual-old", 100.0, "2029-01-01", description="Fastwork code TESTOLD1")
        ledger = WindowLedger([old])
        args = ims.parse_args(["--today", TODAY.isoformat(), "--since", "2030-03-01"])
        ims.run(args, gmail=FakeGmail(mails), ledger=ledger)
        self.assertEqual([c for c in ledger.calls if c[0] == "read"], [("read", {})])  # no since filter
        # An own-key row booked long ago (wrong date) is still seen: the order is not added twice.
        orders, _u, _d = ims.build_orders(
            [fw_paid("buyer-alpha", "100.00", "x", "2030-03-27", "fastwork:0")], TODAY)
        own = ledger_row(51, ims.order_key(orders[0]), 100.0, "2029-06-01")
        ledger = WindowLedger([own])
        report, _text = ims.run(args, gmail=FakeGmail(mails), ledger=ledger)
        self.assertEqual([a["action"] for a in report["actions"]], [])
        self.assertEqual(report["orders"][0]["ledger_row"], 51)

    def test_book_ids_are_platform_qualified(self):
        a = ims.Order("fastwork", "same-id", "THB")
        b = ims.Order("etsy", "same-id", "USD")
        for order, day in ((a, "2030-03-10"), (b, "2030-03-11")):
            order.add(ims.Event(order.platform, "paid" if order is a else "sale", dt.date.fromisoformat(day),
                                10.0, order.currency, mail_id=f"z-{order.platform}"))
        actions = [{"action": "check_add", "order": a.uid}, {"action": "check_add", "order": b.uid}]
        ledger = StoringLedger([])
        self.assertIn("several orders", ims.book_order(ledger, [a, b], actions, "same-id"))
        self.assertIn("created", ims.book_order(ledger, [a, b], actions, "etsy:same-id"))
        self.assertEqual([c[1]["currency"] for c in ledger.calls if c[0] == "add"], ["USD"])

    def test_shared_upwork_title_leaves_amount_unknown(self):
        def up(subject, text, day, mail_id):
            return parse("upwork", subject, text, day, mail_id)
        events = [
            up("You got a job offer, Test!", 'Client\nClient Q.\nContract title\nSame Title\n"Step one" - $80.00 - Due',
               "2030-01-10", "s1"),
            up("Your contract has started", "contract for Same Title: https://example.invalid/workroom/11111111/x",
               "2030-01-11", "s2"),
            up("Your contract has started", "contract for Same Title: https://example.invalid/workroom/22222222/x",
               "2030-01-12", "s3"),
            up('The milestone "Step one" of contract "Same Title" has been approved', "on contract #11111111",
               "2030-03-05", "s4"),
        ]
        orders, _u, _d = ims.build_orders(events, TODAY)
        milestone = next(o for o in orders if "approved" in o.stages)
        self.assertIsNone(milestone.gross)
        self.assertTrue(milestone.ambiguous)
        actions = ims.plan_actions(orders, {}, dt.date(2030, 3, 1), [])
        self.assertEqual([a["action"] for a in actions if a["order"] == milestone.uid], ["needs_owner"])


class ReviewRoundSixTest(unittest.TestCase):
    def test_empty_book_id_is_refused(self):
        for value in ("", "  "):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                ims.parse_args(["--apply", "--book", value])

    def test_offer_priced_upwork_milestone_is_never_added(self):
        events = [
            parse("upwork", "You got a job offer, Test!", 'Client\nClient Q.\nContract title\nExample Funnel Audit\n'
                  'Estimated budget\n$150.00\n"Step one" - $150.00 - Due', "2030-01-10", "u1"),
            parse("upwork", 'The milestone "Step one" of contract "Example Funnel Audit" has been approved',
                  "on contract #12345678", "2030-01-20", "u3"),
        ]
        orders, _unmatched, _dropped = ims.build_orders(events, TODAY)
        self.assertEqual(len(orders), 1)
        self.assertTrue(orders[0].amount_guessed)
        actions = ims.plan_actions(orders, {}, dt.date(2030, 1, 1), rows=[])
        self.assertEqual([a["action"] for a in actions], ["needs_owner"])


class ReviewRoundSevenTest(unittest.TestCase):
    def test_renamed_upwork_key_blocks_add_and_book(self):
        events = [
            parse("upwork", 'The milestone "Step one" of contract "Example Funnel Audit" has been approved',
                  "Amount $90.00 on contract #12345678", "2030-01-20", "u3"),
        ]
        orders, _u, _d = ims.build_orders(events, TODAY)
        order = orders[0]
        own = ims.order_key(order)
        tail = own.rsplit("-", 1)[-1]
        old = ledger_row(7, f"upwork-mail-v1:title-example-funnel-audit-{tail}", 90.0, "2025-01-01", currency="USD")
        self.assertTrue(ims.same_order_key(order, old["idempotency_key"]))
        self.assertIn(7, ims.add_blockers(order, [old]))
        other = ledger_row(8, "upwork-mail-v1:title-example-funnel-audit-zzzzzz", 90.0, "2025-01-01", currency="USD")
        self.assertFalse(ims.same_order_key(order, other["idempotency_key"]))


class ReviewRoundEightTest(unittest.TestCase):
    def test_book_refuses_when_a_row_names_the_order_code(self):
        events = [
            parse("upwork", 'The milestone "Step one" of contract "Example Funnel Audit" has been approved',
                  "Amount $90.00 on contract #12345678", "2030-01-20", "u3"),
        ]
        orders, _u, _d = ims.build_orders(events, TODAY)
        order = orders[0]
        code = ims.slug(order.ref)
        row = ledger_row(5, "manual-entry", 50.0, "2030-01-20", currency="USD", description=f"Upwork {code} part")
        ledger = StoringLedger([row])
        actions = [{"action": "check_add", "order": order.uid, "platform": "upwork"}]
        outcome = ims.book_order(ledger, orders, actions, order.uid)
        self.assertIn("refused", outcome)
        self.assertEqual([c for c in ledger.calls if c[0] == "add"], [])


class WindowLedger:
    """A fake ledger that honours since/until like the API (made-up rows only)."""

    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def revenue_all(self, **kwargs):
        self.calls.append(("read", kwargs))
        since = kwargs.get("since")
        return [r for r in self.rows if not since or str(r["revenue_date"]) >= since], {}

    def add_revenue(self, fields):
        self.calls.append(("add", fields))
        return "created", {"id": 999}

    def update_revenue(self, row_id, fields):
        self.calls.append(("update", row_id, fields))
        return {"id": row_id}


class StoringLedger:
    """A fake ledger that keeps what is added (made-up rows only)."""

    def __init__(self, rows):
        self.rows = list(rows)
        self.calls = []

    def revenue_all(self, **kwargs):
        self.calls.append(("read", kwargs))
        return list(self.rows), {}

    def add_revenue(self, fields):
        self.calls.append(("add", fields))
        for row in self.rows:
            if row["idempotency_key"] == fields["idempotency_key"]:
                return "existing", row
        row = dict(fields, id=100 + len(self.rows), entry_type="revenue")
        self.rows.append(row)
        return "created", row

    def update_revenue(self, row_id, fields):
        self.calls.append(("update", row_id, fields))
        return {"id": row_id}


class FakeLedger:
    def __init__(self, rows=None):
        self.calls = []
        self.rows = rows or []

    def revenue_all(self, **kwargs):
        self.calls.append(("read", kwargs))
        return self.rows, {}

    def add_revenue(self, fields):
        self.calls.append(("add", fields))
        return "created", {"id": 100 + len(self.calls)}

    def update_revenue(self, row_id, fields):
        self.calls.append(("update", row_id, fields))
        return {"id": row_id}


class FakeGmail:
    """Serves made-up messages per platform query."""

    def __init__(self, mails):
        self.mails = mails  # platform -> list of (subject, text, day)
        self.queries = []

    def search(self, query, limit):
        self.queries.append(query)
        platform = next(s["platform"] for s in ims.SOURCES if query.startswith(s["query"]))
        return [f"{platform}:{i}" for i in range(len(self.mails.get(platform, [])))]

    gone: set = set()

    def message(self, message_id):
        if message_id in self.gone:
            raise urllib.error.HTTPError(message_id, 404, "gone", None, io.BytesIO(b""))
        platform, index = message_id.split(":")
        subject, text, day, *sender = self.mails[platform][int(index)]
        sender = sender[0] if sender else "Fastwork <hello@fastwork.co>"
        when = day if "T" in day else day + "T12:00:00+07:00"
        stamp = int(dt.datetime.fromisoformat(when).timestamp() * 1000)
        return {"id": message_id, "internalDate": str(stamp),
                "payload": {"mimeType": "text/plain", "headers": [{"name": "Subject", "value": subject},
                                                                  {"name": "From", "value": sender}],
                            "body": {"data": base64.urlsafe_b64encode(text.encode()).decode()}}}


class FakeStore:
    def __init__(self, conflicts=0):
        self.conflicts = conflicts
        self.docs = {}

    def get(self, path):
        return self.docs.get(path)

    def put(self, path, content, *, if_version):
        from knowledge_store import StoreConflict
        if self.conflicts:
            self.conflicts -= 1
            self.docs[path] = (b"other", 1)
            raise StoreConflict()
        current = self.docs.get(path, (b"", 0))[1]
        assert if_version == current, (if_version, current)
        self.docs[path] = (content, current + 1)
        return current + 1


class RunTest(unittest.TestCase):
    MAILS = {"fastwork": [
        ('ยินดีด้วยคุณ Test Person! ผู้ว่าจ้าง "buyer-alpha" ได้ชำระเงินแล้ว', "งาน: ทำ SEO ตัวอย่าง\nยอดชำระ: 1,000.00 บาท",
         "2030-03-27"),
        ("ข่าวใหม่จาก Fastwork", "x", "2030-03-21"),
    ]}

    def args(self, *extra):
        return ims.parse_args(["--today", TODAY.isoformat(), "--since", "2030-03-01", *extra])

    def test_dry_run_writes_nothing(self):
        ledger = FakeLedger()
        gmail = FakeGmail(self.MAILS)
        report, text = ims.run(self.args(), gmail=gmail, ledger=ledger)
        self.assertEqual([c[0] for c in ledger.calls], ["read"])
        self.assertEqual(report["mode"], "dry-run")
        self.assertEqual([a["action"] for a in report["actions"]], ["add"])
        self.assertEqual(len(report["parser_gaps"]), 1)
        self.assertIn("เพิ่มแถวใหม่", text)
        self.assertTrue(all("after:2030/01/14" in q for q in gmail.queries))  # 45 days of context, 1 day margin

    def test_apply_publish_alert(self):
        ledger = FakeLedger()
        store = FakeStore(conflicts=1)
        queued = []
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state.json"
            original = ims.STATE_FILE
            ims.STATE_FILE = state
            try:
                report, _text = ims.run(self.args("--apply", "--publish", "--alert"), gmail=FakeGmail(self.MAILS),
                                        ledger=ledger, store=store, queue=lambda f: (queued.append(f), ("created", f))[1])
                published = store.docs[ims.STATUS_PATH][0].decode()
                self.assertNotIn("buyer-alpha", published)  # no buyer handles in the shared summary
                self.assertNotIn("buyeralpha", published)
                self.assertIn("SEO รายเดือน", published)
                self.assertEqual(len(queued), 1)
                self.assertEqual(queued[0]["dedupe_key"], f"income-watch:{TODAY.isoformat()}")
                self.assertNotIn("buyer-alpha", queued[0]["message"])
                # The same news the next day sends nothing; a second run the same day neither.
                again = ims.send_alert(report, TODAY, state_file=state, queue=lambda f: self.fail("sent twice"))
                self.assertEqual(again, "nothing new")
                self.assertEqual(json.loads(state.read_text())["last_alert"], TODAY.isoformat())
            finally:
                ims.STATE_FILE = original
        self.assertEqual([c[0] for c in ledger.calls], ["read", "add"])

    def test_fix_amounts_needs_apply(self):
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            ims.parse_args(["--fix-amounts"])

    def test_gmail_rate_limit_is_retried(self):
        calls = []

        def request(url, headers=None):
            calls.append(url)
            if len(calls) < 3:
                raise urllib.error.HTTPError(url, 403, "rate", None, io.BytesIO(b""))
            return {"id": "x"}

        gmail = ims.Gmail(request=request, token="test-token")
        gmail.sleep = lambda _s: None
        self.assertEqual(gmail.message("x"), {"id": "x"})
        self.assertEqual(len(calls), 3)


class TimerTest(unittest.TestCase):
    def test_units(self):
        folder = ROOT / "infra/templates/income-watch"
        service = (folder / "income-mail-sync.service").read_text(encoding="utf-8")
        timer = (folder / "income-mail-sync.timer").read_text(encoding="utf-8")
        exec_line = next(line for line in service.splitlines() if line.startswith("ExecStart="))
        self.assertIn('income_mail_sync.py" --publish --alert --revenue-report', exec_line)
        self.assertNotIn("--apply", exec_line)  # the timer reports and alerts; writes are explicit runs
        self.assertNotIn("--fix-amounts", exec_line)
        self.assertIn("Type=oneshot", service)
        self.assertIn("OnCalendar=*-*-* 08:43:00 Asia/Bangkok", timer)
        self.assertIn("Persistent=true", timer)



class AdjustingLedger(StoringLedger):
    """A fake ledger with POST /ledger/adjustments (sales-crm PR #56 shape), or one that answers an
    error status and code (503 ledger_schema_missing until the migration runs)."""

    CODES = {503: "ledger_schema_missing", 404: "adjusts_revenue_not_found", 409: "adjustment_below_zero",
             400: "invalid_field"}

    def __init__(self, rows, status=None, code=None, net_skew=0.0):
        super().__init__(rows)
        self.status = status
        self.code = code
        self.net_skew = net_skew

    def add_adjustment(self, row_id, amount, reason, key, **extra):
        self.calls.append(("adjust", row_id, amount, key, extra))
        if self.status:
            import crm_ledger
            raise crm_ledger.LedgerError(self.status, self.code or self.CODES.get(self.status, "error"))
        assert key.startswith("adj:") and len(key) <= 200, key
        target = next(r for r in self.rows if r["id"] == row_id)
        assert (target.get("entry_type") or "revenue") == "revenue" and not ims.source_row_id(target), \
            "adjustments target root revenue rows only"
        row = dict(extra, id=100 + len(self.rows), entry_type="adjustment", adjusts_revenue_id=row_id,
                   amount=amount, idempotency_key=key, reason=reason)
        self.rows.append(row)
        # Like crm-api: every row pointing at the target (adjustment, refund, dispute, fee), signed as stored.
        by_id = {r["id"]: r for r in self.rows}
        net = float(target["amount"]) + sum(float(r["amount"]) for r in self.rows if ims._points_at(r, row_id, by_id))
        return "created", row, {"id": row_id, "net_amount": round(net + self.net_skew, 2)}


def log_lines():
    path = Path(os.environ["INCOME_WATCH_DECISIONS"])
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


class DecisionLogTest(unittest.TestCase):
    MAILS = RunTest.MAILS

    def setUp(self):
        Path(os.environ["INCOME_WATCH_DECISIONS"]).unlink(missing_ok=True)

    def args(self, *extra):
        return ims.parse_args(["--today", TODAY.isoformat(), "--since", "2030-03-01", *extra])

    def test_decision_ids_are_stable(self):
        first = ims.decision_id("fastwork:TESTAB12", "add")
        self.assertEqual(first, ims.decision_id("fastwork:TESTAB12", "add"))
        self.assertEqual(len(first), 16)
        self.assertNotEqual(first, ims.decision_id("fastwork:TESTAB12", "check_add"))
        self.assertNotEqual(first, ims.decision_id("upwork:TESTAB12", "add"))
        original = ims.POLICY_VERSION
        ims.POLICY_VERSION = "income-policy-test"
        try:
            self.assertNotEqual(first, ims.decision_id("fastwork:TESTAB12", "add"))
        finally:
            ims.POLICY_VERSION = original

    def test_runs_log_each_decision_once_a_day(self):
        report, _text = ims.run(self.args(), gmail=FakeGmail(self.MAILS), ledger=FakeLedger())
        self.assertEqual(report["decisions"]["counts"], {"skipped": 1})
        records = log_lines()
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual((record["action"], record["outcome"], record["risk"], record["policy_version"]),
                         ("add", "skipped", "low", ims.POLICY_VERSION))
        self.assertIn("add: no blocking row", record["reason"])
        self.assertIn("dry run", record["reason"])
        self.assertEqual(record["evidence"], {"mails": ["fastwork:0"], "rows": []})
        self.assertEqual(record["day"], TODAY.isoformat())
        path = Path(os.environ["INCOME_WATCH_DECISIONS"])
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        # The same run again the same day adds nothing; the write is a new outcome and is logged.
        report, _text = ims.run(self.args(), gmail=FakeGmail(self.MAILS), ledger=FakeLedger())
        self.assertEqual(report["decisions"]["logged"], 0)
        store = FakeStore()
        report, _text = ims.run(self.args("--apply", "--publish"), gmail=FakeGmail(self.MAILS), ledger=FakeLedger(),
                                store=store)
        self.assertEqual(report["decisions"]["counts"], {"written": 1})
        self.assertEqual([r["outcome"] for r in log_lines()], ["skipped", "written"])
        self.assertEqual(log_lines()[0]["decision_id"], log_lines()[1]["decision_id"])
        published = store.docs[ims.STATUS_PATH][0].decode()
        self.assertIn("## การตัดสินใจล่าสุด", published)
        self.assertIn("เขียนแล้ว 1", published)
        self.assertIn("Fastwork เพิ่มแถว #", published)
        self.assertNotIn("buyer", published)

    def test_report_only_and_needs_owner_risk(self):
        actions = [{"action": "check_amount", "order": "fastwork:x", "platform": "fastwork", "row": 3, "how": "fuzzy",
                    "diff": -5.0},
                   {"action": "needs_owner", "order": "upwork:y", "platform": "upwork",
                    "why": "the amount comes only from an offer mail"}]
        now = dt.datetime(2030, 3, 31, 9, 0, tzinfo=ims.BANGKOK)
        records = ims.build_decisions(actions, [], {}, mode="dry-run", now=now)
        self.assertEqual([(r["outcome"], r["risk"]) for r in records],
                         [("report_only", "needs_owner"), ("report_only", "needs_owner")])
        self.assertEqual(records[0]["reason"], "check_amount: fuzzy match only")
        self.assertEqual(records[0]["evidence"]["rows"], [3])

    def test_unwritable_log_never_fails_the_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "file"
            blocker.write_text("x")
            summary = ims.log_decisions([], blocker / "decisions.jsonl")
        self.assertIn("error", summary)


class ExceptionsTest(unittest.TestCase):
    def write(self, text):
        handle = tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False, encoding="utf-8")
        handle.write(text)
        handle.close()
        self.addCleanup(os.unlink, handle.name)
        return Path(handle.name)

    def test_missing_broken_and_valid_files(self):
        self.assertEqual(ims.load_exceptions(Path(_SANDBOX) / "nothing.yaml"), ([], []))
        entries, warnings = ims.load_exceptions(self.write("exceptions: [unclosed"))
        self.assertEqual(entries, [])
        self.assertEqual(len(warnings), 1)
        entries, warnings = ims.load_exceptions(self.write("exceptions: 5"))
        self.assertEqual((entries, len(warnings)), ([], 1))
        entries, warnings = ims.load_exceptions(self.write(
            "exceptions:\n"
            "  - {row: 9000, action: not_revenue_this_year, year: 2030, reason: paid last year}\n"
            "  - {row: 9001, action: ignore, reason: checked by hand}\n"
            "  - {row: 9002, action: delete, reason: x}\n"
            "  - {order: x, row: 1, action: ignore, reason: x}\n"
            "  - {row: 9003, action: ignore}\n"))
        self.assertEqual(entries, [
            {"action": "not_revenue_this_year", "reason": "paid last year", "row": 9000, "year": 2030},
            {"action": "ignore", "reason": "checked by hand", "row": 9001}])
        self.assertEqual(len(warnings), 3)
        self.assertTrue(all("skipped" in w for w in warnings))

    def test_example_template_is_valid(self):
        entries, warnings = ims.load_exceptions(ROOT / "infra/templates/income-watch/exceptions.example.yaml")
        self.assertEqual(warnings, [])
        self.assertEqual(len(entries), 2)

    def test_ignore_drops_the_finding_and_records_a_known_exception(self):
        Path(os.environ["INCOME_WATCH_DECISIONS"]).unlink(missing_ok=True)
        ledger = StoringLedger([ledger_row(40, "recovery-x:2030-03", 1080.0, "2030-03-25")])  # blocks the add
        args = ["--today", TODAY.isoformat(), "--since", "2030-03-01"]
        report, _text = ims.run(ims.parse_args(args), gmail=FakeGmail(BookTest.MAILS), ledger=ledger)
        self.assertEqual([a["action"] for a in report["actions"]], ["check_add"])
        order_id = report["actions"][0]["order"]
        path = self.write(f"exceptions:\n  - order: '{order_id}'\n    action: ignore\n    reason: known case\n")
        report, text = ims.run(ims.parse_args(args + ["--exceptions", str(path)]), gmail=FakeGmail(BookTest.MAILS),
                               ledger=ledger)
        self.assertEqual(report["actions"], [])
        self.assertEqual(report["exceptions"], 1)
        self.assertIn("ข้อยกเว้นที่เจ้าของกำหนด", text)
        last = log_lines()[-1]
        self.assertEqual((last["action"], last["outcome"]), ("check_add", "skipped"))
        self.assertIn("known exception (ignore): known case", last["reason"])
        # A broken file is a warning, never a failed run.
        report, _text = ims.run(ims.parse_args(args + ["--exceptions", str(self.write("- [x"))]),
                                gmail=FakeGmail(BookTest.MAILS), ledger=ledger)
        self.assertEqual([a["action"] for a in report["actions"]], ["check_add"])
        self.assertEqual(len(report["warnings"]), 1)

    def test_not_revenue_this_year_leaves_the_totals(self):
        events = [fw_paid("buyer-alpha", "1,000.00", "ทำ SEO ตัวอย่าง", "2030-03-02", "x1"),
                  fw_approved("TESTXX11", "buyer-alpha", "900.00", "2030-03-09", "x2")]
        orders, _u, _d = ims.build_orders(events, TODAY)
        row = ledger_row(7, "manual-seo", 1000.0, "2030-03-02", description="Fastwork SEO")
        matched = ims.match_ledger(orders, [row])
        entries = [{"row": 7, "action": "not_revenue_this_year", "reason": "x"}]
        _kept, excepted, per_order = ims.apply_exceptions(entries, orders, matched, [])
        self.assertEqual((excepted, list(per_order)), ([], [orders[0].uid]))
        self.assertTrue(ims.excluded_from_year(per_order[orders[0].uid], 2030))
        self.assertFalse(ims.excluded_from_year({"action": "ignore"}, 2030))
        self.assertFalse(ims.excluded_from_year(dict(entries[0], year=2029), 2030))
        report = ims.build_report(orders, matched, [], [], [], [], {}, dt.date(2030, 3, 1), TODAY, None, 0,
                                  not_revenue={orders[0].uid})
        self.assertEqual(report["months"], {})
        summary = ims.revenue_summary([row], 2030, excluded={7})
        self.assertEqual((summary["totals"], summary["excluded"]), ({}, 1))


def revenue_rows():
    """Made-up ledger rows: revenue, a signed adjustment, a refund, a USD row and another year."""
    return [
        ledger_row(1, "k1", 1000.0, "2030-01-05", source_name="ทำ SEO ตัวอย่าง", description="Fastwork order - SEO"),
        ledger_row(2, "k2", 500.0, "2030-02-10", received=False, source_name="เว็บไซต์หน้าเดียว ตัวอย่าง"),
        dict(ledger_row(3, "k3", -100.0, "2030-03-20"), entry_type="adjustment", adjusts_revenue_id=1),
        dict(ledger_row(4, "k4", -50.0, "2030-03-21"), entry_type="refund", adjusts_revenue_id=2),  # stored signed
        ledger_row(5, "k5", 150.0, "2030-02-01", currency="USD", source_name="Shopify funnel example"),
        ledger_row(6, "k6", 999.0, "2029-12-30", source_name="ทำ SEO ตัวอย่าง"),
    ]


class RevenueReportTest(unittest.TestCase):
    CURRENT = ("---\ntitle: Revenue Tracker\naliases: [Revenue]\ntags: [dashboard]\ncreated: 2030-01-06\n"
               "updated: 2030-02-01\ndescription: example\n---\n\n# old body\n").encode()

    def test_totals_with_an_adjustment_and_a_refund(self):
        summary = ims.revenue_summary(revenue_rows(), 2030)
        self.assertEqual(summary["totals"], {"THB": 1350.0, "USD": 150.0})
        # The refund of row 2 follows row 2 (not received yet): pending 500 - 50.
        self.assertEqual(summary["received"], {"THB": 900.0, "USD": 150.0})
        self.assertEqual(summary["pending"], {"THB": 450.0})
        self.assertEqual([(r["row"], r["amount"]) for r in summary["pending_rows"]], [(2, 450.0)])
        # A correction counts in the month and work type of the row it corrects.
        self.assertEqual(summary["months"], {"2030-01": {"SEO รายเดือน": 900.0}, "2030-02": {"เว็บหน้าเดียว": 450.0}})
        self.assertEqual(summary["corrections"], 2)
        self.assertEqual([(r["row"], r["amount"], r["currency"]) for r in summary["foreign"]], [(5, 150.0, "USD")])
        self.assertEqual(summary["not_reconciled"], 5)
        self.assertEqual(ims.revenue_summary(revenue_rows(), 2029)["totals"], {"THB": 999.0})

    def test_page_keeps_the_frontmatter_and_names_no_buyer(self):
        summary = ims.revenue_summary(revenue_rows(), 2030)
        report = {"actions": [{"action": "check_amount", "order": "fastwork:x", "platform": "fastwork", "row": 1,
                               "ledger": 900.0, "mail": 950.0, "diff": 50.0, "currency": "THB", "how": "fuzzy"},
                              {"action": "needs_owner", "order": "upwork:y", "platform": "upwork",
                               "why": "the amount comes only from an offer mail"}],
                  "ledger_error": None, "unmatched_payouts": [], "exceptions": 0}
        page = ims.render_revenue(summary, report, [], TODAY, self.CURRENT)
        head = page.split("---\n")[1]
        self.assertIn("\n".join(ims.REVENUE_FRONTMATTER[:3]) + "\ncreated: 2030-01-06\n"
                      f"updated: {TODAY.isoformat()}\n{ims.REVENUE_DESCRIPTION}", head)
        self.assertNotIn("aliases: [Revenue]\n", head)  # aliases and tags are constants, never copied
        self.assertNotIn("description: example", head)  # the description is always the generated text
        self.assertIn("# Revenue Tracker — รายได้จริง ปี 2030", page)
        self.assertIn("รวมทั้งปี: **1,350.00 บาท** + **150 USD**", page)
        self.assertIn("| 2030-01 | 900 | - | **900** |", page)
        self.assertIn("| 2030-02-01 | 5 | Shopify funnel | 150 USD | ใช่ |", page)
        self.assertIn("ยอดในสมุดไม่ตรงกับอีเมล: Fastwork แถว 1", page)
        self.assertIn("ยอดมาจากอีเมลข้อเสนองานเท่านั้น", page)
        self.assertIn("ยังค้างรับ: แถว 2", page)
        self.assertIn("5 จาก 5 แถว", page)
        self.assertNotIn("old body", page)
        default = ims.render_revenue(summary, report, [], TODAY, None)
        self.assertTrue(default.startswith("---\ntitle: Revenue Tracker\n"))

    def test_run_publishes_both_pages(self):
        store = FakeStore()
        store.docs[ims.REVENUE_PATH] = (self.CURRENT, 3)
        ledger = StoringLedger(revenue_rows())
        report, text = ims.run(ims.parse_args(["--today", TODAY.isoformat(), "--since", "2030-03-01",
                                               "--revenue-report", "--publish", "--revenue-year", "2030"]),
                               gmail=FakeGmail(RunTest.MAILS), ledger=ledger, store=store)
        self.assertEqual(report["revenue_published"], "version 4")
        page = store.docs[ims.REVENUE_PATH][0].decode()
        self.assertIn("created: 2030-01-06", page)
        self.assertIn("ยังไม่ได้ลงสมุด: Fastwork #", page)  # this run's add, shown with its short ref
        self.assertNotIn("buyer", page)
        self.assertIn("# Revenue Tracker", text)
        self.assertNotIn("add", [c[0] for c in ledger.calls])
        # A dry run without --publish reads the page but writes nothing.
        store = FakeStore()
        report, _text = ims.run(ims.parse_args(["--today", TODAY.isoformat(), "--revenue-report"]),
                                gmail=FakeGmail(RunTest.MAILS), ledger=StoringLedger(revenue_rows()), store=store)
        self.assertEqual(store.docs, {})
        self.assertEqual(report["revenue"]["year"], 2030)


class AdjustmentTest(unittest.TestCase):
    def setUp(self):
        Path(os.environ["INCOME_WATCH_DECISIONS"]).unlink(missing_ok=True)

    def test_adjust_arguments(self):
        for argv in (["--adjust", "12", "--to", "500", "--reason", "x"],           # needs --apply
                     ["--apply", "--adjust", "12", "--to", "500"],                  # needs --reason
                     ["--apply", "--adjust", "12", "--reason", "x"],                # needs --to
                     ["--apply", "--adjust", "12", "-500", "--reason", "x"],        # the delta form is gone
                     ["--apply", "--adjust", "12", "--to", "-1", "--reason", "x"],  # below zero
                     ["--apply", "--adjust", "x", "--to", "5", "--reason", "x"],    # not a row id
                     ["--apply", "--adjust", "12", "--to", "5", "--reason", "x", "--book", "a:b"],
                     ["--reason", "x"], ["--to", "5"]):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                ims.parse_args(argv)
        args = ims.parse_args(["--apply", "--adjust", "12", "--to", "499.5", "--reason", "made-up correction"])
        self.assertEqual((args.adjust, args.to), (12, 499.5))

    def adjust(self, ledger, row="1", target="800"):
        args = ims.parse_args(["--today", TODAY.isoformat(), "--apply", "--adjust", row, "--to", target,
                               "--reason", "made-up correction"])
        return ims.run(args, gmail=FakeGmail({}), ledger=ledger)

    def test_adjust_writes_one_signed_correction(self):
        ledger = AdjustingLedger(revenue_rows())
        report, text = self.adjust(ledger)
        self.assertEqual(report["adjust"]["outcome"], "written")
        call = [c for c in ledger.calls if c[0] == "adjust"]
        self.assertEqual(len(call), 1)
        self.assertEqual(call[0][1:3], (1, -100.0))
        self.assertTrue(call[0][3].startswith("adj:owner-adjust-v1:1:2:to-800.00:"))  # row 1 nets 900 (a -100 adjustment)
        self.assertEqual((call[0][4]["currency"], call[0][4]["revenue_date"]), ("THB", "2030-01-05"))
        self.assertNotIn("add", [c[0] for c in ledger.calls])
        record = log_lines()[-1]
        self.assertEqual((record["action"], record["outcome"], record["risk"], record["evidence"]["rows"]),
                         ("adjust", "written", "needs_owner", [1]))
        self.assertIn("written", text)

    def test_adjust_on_a_missing_row_is_refused(self):
        ledger = AdjustingLedger(revenue_rows())
        report, _text = self.adjust(ledger, row="77")
        self.assertEqual((report["adjust"]["outcome"], report["adjust"]["detail"]), ("refused", "no such ledger row"))
        self.assertEqual([c for c in ledger.calls if c[0] == "adjust"], [])

    def test_503_means_not_supported_yet(self):
        report, _text = self.adjust(AdjustingLedger(revenue_rows(), status=503))
        self.assertEqual(report["adjust"]["outcome"], "refused")
        self.assertIn(ims.ADJUSTMENT_UNKNOWN, report["adjust"]["detail"])
        self.assertEqual(log_lines()[-1]["outcome"], "refused")
        # A ledger client without the method at all is reported the same way.
        self.assertEqual(ims.write_adjustment(FakeLedger(), 1, -5.0, "r", "k")[0], "refused")

    def own_decrease(self, status=None):
        events = [fw_paid("buyer-alpha", "1,000.00", "งานตัวอย่าง", "2030-03-02", "v1"),
                  fw_approved("TESTVV11", "buyer-alpha", "900.00", "2030-03-09", "v2")]
        orders, _u, _d = ims.build_orders(events, TODAY)
        own = ledger_row(26, ims.order_key(orders[0]), 1100.0, "2030-03-02", received=False)
        ledger = AdjustingLedger([own], status=status)
        actions = ims.plan_actions(orders, ims.match_ledger(orders, ledger.rows), dt.date(2030, 3, 1), ledger.rows)
        return orders, ledger, actions

    def test_fix_amount_decrease_uses_an_adjustment(self):
        orders, ledger, actions = self.own_decrease()
        fix = next(a for a in actions if a["action"] == "fix_amount")
        self.assertEqual((fix["diff"], fix["writable"]), (-100.0, True))
        done = ims.apply_actions(ledger, actions, fix_amounts=False)
        self.assertEqual([c[0] for c in ledger.calls], ["update"])  # only the received mark
        self.assertEqual(fix["outcome"], "skipped")
        ims.apply_actions(ledger, actions, fix_amounts=True)
        adjust = [c for c in ledger.calls if c[0] == "adjust"]
        self.assertEqual([(c[1], c[2], c[3]) for c in adjust], [(26, -100.0, "adj:fastwork-mail-v1:26:1:to-1000.00")])
        self.assertEqual(fix["outcome"], "written")
        self.assertTrue(done)
        # The correction counts: the next plan sees 1,000 and asks nothing more.
        again = ims.plan_actions(orders, ims.match_ledger(orders, ledger.rows), dt.date(2030, 3, 1), ledger.rows)
        self.assertNotIn("fix_amount", [a["action"] for a in again])

    def test_fix_amount_decrease_4xx_is_reported_and_the_run_goes_on(self):
        _orders, ledger, actions = self.own_decrease(status=503)
        done = ims.apply_actions(ledger, actions, fix_amounts=True)
        fix = next(a for a in actions if a["action"] == "fix_amount")
        self.assertEqual(fix["outcome"], "refused")
        self.assertIn(ims.ADJUSTMENT_UNKNOWN, fix["result"])
        self.assertIn("update", [c[0] for c in ledger.calls])  # the other action still ran
        self.assertTrue(any(ims.ADJUSTMENT_UNKNOWN in line for line in done))

    def test_client_posts_the_adjustment_shape(self):
        import crm_ledger
        client = crm_ledger.CrmLedger("https://ledger.example.invalid", "x" * 20)
        sent = []
        client._call = lambda method, path, body=None, params=None: (sent.append((method, path, body)) or
                                                                     {"outcome": "created", "revenue": {"id": 9},
                                                                      "adjusted": {"id": 4, "net_amount": 87.65}})
        self.assertEqual(client.add_adjustment(4, -12.345, " made-up\n<b>note</b>\x07 ", "adj:key-1", currency="THB",
                                               source_type="ignored"),
                         ("created", {"id": 9}, {"id": 4, "net_amount": 87.65}))
        self.assertEqual(sent, [("POST", "/adjustments", {"currency": "THB", "amount": -12.35, "adjusts_revenue_id": 4,
                                                           "idempotency_key": "adj:key-1", "reason": "made-up bnote/b"})])
        self.assertEqual(len(crm_ledger.plain_reason("x" * 2000)), 1000)
        for bad in ((4, 0, "r", "adj:k"), (0, 5, "r", "adj:k"), (4, 5, " ", "adj:k"), (4, 5, "r", "adj:" + "k" * 197),
                    (4, 5, "r", "fastwork-mail-v1:adjust:4:1:to-5.00")):  # crm-api wants adj: keys
            with self.assertRaises(ValueError):
                client.add_adjustment(*bad)



class CodexRoundOneTest(unittest.TestCase):
    """Review fixes: fresh ledger after writes, frontmatter allow-list and scrub, odd YAML, isolated steps."""

    def setUp(self):
        Path(os.environ["INCOME_WATCH_DECISIONS"]).unlink(missing_ok=True)

    def args(self, *extra):
        return ims.parse_args(["--today", TODAY.isoformat(), "--since", "2030-03-01", "--revenue-year", "2030", *extra])

    def test_revenue_page_reads_the_ledger_again_after_a_write(self):
        ledger = StoringLedger(revenue_rows())
        report, _text = ims.run(self.args("--apply", "--revenue-report"), gmail=FakeGmail(RunTest.MAILS), ledger=ledger)
        self.assertEqual([c[0] for c in ledger.calls], ["read", "add", "read"])
        self.assertEqual(report["revenue"]["totals"]["THB"], 2350.0)  # 1,350 before + the 1,000 row just added
        ledger = StoringLedger(revenue_rows())
        report, _text = ims.run(self.args("--revenue-report"), gmail=FakeGmail(RunTest.MAILS), ledger=ledger)
        self.assertEqual([c[0] for c in ledger.calls], ["read"])  # nothing written: no second read
        self.assertEqual(report["revenue"]["totals"]["THB"], 1350.0)

    def test_frontmatter_allow_list_and_name_scrub(self):
        current = ("---\ntitle: Revenue Tracker buyer-alpha\naliases: [Revenue]\ntags: [x]\ncreated: 2030-01-06\n"
                   "updated: 2030-02-01\ndescription: notes on buyer-alpha\nowner: buyer-alpha\nextra: |\n"
                   "  buyer-alpha again\n---\n\n# old\n").encode()
        lines = ims.frontmatter_lines(current, TODAY)
        self.assertEqual([line.split(":")[0] for line in lines[1:-1]], list(ims.FRONTMATTER_KEYS))
        self.assertNotIn("notes on", "\n".join(lines))
        self.assertNotIn("again", "\n".join(lines))
        store = FakeStore()
        store.docs[ims.REVENUE_PATH] = (current, 1)
        report, _text = ims.run(self.args("--revenue-report", "--publish"), gmail=FakeGmail(RunTest.MAILS),
                                ledger=StoringLedger(revenue_rows()), store=store)
        for path in (ims.REVENUE_PATH, ims.STATUS_PATH):
            published = store.docs[path][0].decode()
            self.assertNotIn("buyer-alpha", published.lower())
            self.assertNotIn("buyeralpha", published.lower())
        self.assertIn("title: Revenue Tracker\n", store.docs[ims.REVENUE_PATH][0].decode())
        # ASCII handles are replaced as whole words only.
        self.assertEqual(ims.scrub_names("Ann paid; Joann too; ANN", {"ann"}), "[ลูกค้า] paid; Joann too; [ลูกค้า]")
        self.assertEqual(ims.scrub_names("ลูกค้าทดสอบสมมุติ จ่ายแล้ว", {"ทดสอบสมมุติ"}), "ลูกค้า[ลูกค้า] จ่ายแล้ว")

    def test_odd_yaml_keys_and_values_are_skipped_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "exceptions.yaml"
            for text, kept, warned in (
                    ("42: x\n", 0, 1),
                    ("exceptions:\n  - {42: x}\n  - {row: 1, action: ignore, reason: 5}\n"
                     "  - {order: [a], action: ignore, reason: x}\n  - {order: true, action: ignore, reason: x}\n"
                     "  - {row: 2, action: [ignore], reason: x}\n  - {row: 3, action: ignore, reason: ok, 7: y}\n"
                     "  - {row: 4, action: ignore, reason: fine}\n", 1, 6),
                    ("exceptions:\n  - 42\n  - [1, 2]\n", 0, 2)):
                path.write_text(text, encoding="utf-8")
                entries, warnings = ims.load_exceptions(path)
                self.assertEqual((len(entries), len(warnings)), (kept, warned), text)

    def test_a_failed_step_does_not_stop_the_others(self):
        class FailingRevenueStore(FakeStore):
            def put(self, path, content, *, if_version):
                if path == ims.REVENUE_PATH:
                    raise OSError("made-up outage")
                return super().put(path, content, if_version=if_version)

        store = FailingRevenueStore()
        queued = []
        with tempfile.TemporaryDirectory() as tmp:
            original = ims.STATE_FILE
            ims.STATE_FILE = Path(tmp) / "state.json"
            try:
                report, text = ims.run(self.args("--revenue-report", "--publish", "--alert"),
                                       gmail=FakeGmail(RunTest.MAILS), ledger=StoringLedger(revenue_rows()),
                                       store=store, queue=lambda f: (queued.append(f), ("created", f))[1])
            finally:
                ims.STATE_FILE = original
        self.assertEqual(report["failures"], [{"step": "publish_revenue", "error": "OSError"}])
        self.assertIn(ims.STATUS_PATH, store.docs)  # the status page still went out
        self.assertEqual(len(queued), 1)            # and the alert
        self.assertIn("failed: publish_revenue (OSError)", text)
        failed = [r for r in log_lines() if r["action"] == "publish_revenue"]
        self.assertEqual([(r["outcome"], r["risk"]) for r in failed], [("refused", "needs_owner")])
        original_run = ims.run
        ims.run = lambda args: (report, text)
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(ims.main(["--today", TODAY.isoformat()]), 1)
        finally:
            ims.run = original_run



class CodexRoundTwoTest(unittest.TestCase):
    def setUp(self):
        Path(os.environ["INCOME_WATCH_DECISIONS"]).unlink(missing_ok=True)

    def test_frontmatter_is_fixed_except_a_valid_created_date(self):
        old = ("---\ntitle: Tracker of an-old-buyer\naliases: [an-old-buyer]\ntags: [an-old-buyer]\n"
               "created: 2030-01-06\n---\n").encode()
        lines = ims.frontmatter_lines(old, TODAY)
        self.assertNotIn("an-old-buyer", "\n".join(lines))
        self.assertEqual(lines, ["---", "title: Revenue Tracker", "aliases: [Revenue, Income Tracking, รายได้]",
                                 "tags: [dashboard, revenue, income, tracking, financial]", "created: 2030-01-06",
                                 f"updated: {TODAY.isoformat()}", ims.REVENUE_DESCRIPTION, "---"])
        for bad in ("created: 2030-13-45", "created: an-old-buyer", "created: 2030-01-06 an-old-buyer"):
            lines = ims.frontmatter_lines(f"---\n{bad}\n---\n", TODAY)
            self.assertIn(f"created: {TODAY.isoformat()}", lines, bad)

    def test_a_second_decrease_gets_its_own_key_and_a_retry_is_a_no_op(self):
        def plan(mail_amount, ledger):
            events = [fw_paid("buyer-alpha", mail_amount, "งานตัวอย่าง", "2030-03-02", "v1"),
                      fw_approved("TESTVV11", "buyer-alpha", "800.00", "2030-03-09", "v2")]
            orders, _u, _d = ims.build_orders(events, TODAY)
            return ims.plan_actions(orders, ims.match_ledger(orders, ledger.rows), dt.date(2030, 3, 1), ledger.rows)

        events = [fw_paid("buyer-alpha", "1,000.00", "งานตัวอย่าง", "2030-03-02", "v1")]
        orders, _u, _d = ims.build_orders(events, TODAY)
        ledger = AdjustingLedger([ledger_row(26, ims.order_key(orders[0]), 1100.0, "2030-03-02")])
        ims.apply_actions(ledger, plan("1,000.00", ledger), fix_amounts=True)   # 1,100 -> 1,000
        self.assertEqual(plan("1,000.00", ledger), [])                           # the same target again: nothing
        ims.apply_actions(ledger, plan("950.00", ledger), fix_amounts=True)      # a later correction: 1,000 -> 950
        adjust = [(c[2], c[3]) for c in ledger.calls if c[0] == "adjust"]
        self.assertEqual(adjust, [(-100.0, "adj:fastwork-mail-v1:26:1:to-1000.00"),
                                  (-50.0, "adj:fastwork-mail-v1:26:2:to-950.00")])
        self.assertEqual(ims.effective_amount(ledger.rows[0], ledger.rows), 950.0)
        # Top-ups use the same shape and still count as corrections, old key form included.
        self.assertTrue(ims._corrects({"idempotency_key": "fastwork-mail-v1:fix:26:to-1200.00"}, 26))
        self.assertTrue(ims._corrects({"idempotency_key": "fastwork-mail-v1:fix:26"}, 26))
        self.assertFalse(ims._corrects({"idempotency_key": "fastwork-mail-v1:fix:261:to-1.00"}, 26))

    def test_not_revenue_this_year_works_from_rows_without_the_mails(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "exceptions.yaml"
            path.write_text("exceptions:\n"
                            "  - {order: TESTXX11, action: not_revenue_this_year, reason: x}\n"
                            "  - {row: 1, action: not_revenue_this_year, year: 2030, reason: paid last year}\n",
                            encoding="utf-8")
            entries, warnings = ims.load_exceptions(path)
            self.assertEqual([e["action"] for e in entries], ["ignore", "not_revenue_this_year"])
            self.assertEqual(len(warnings), 1)
            self.assertIn("needs the ledger 'row'", warnings[0])
            # No mail of that order in this run's window: row 1 still leaves the 2030 totals.
            report, _text = ims.run(ims.parse_args(["--today", TODAY.isoformat(), "--revenue-report",
                                                    "--revenue-year", "2030", "--exceptions", str(path)]),
                                    gmail=FakeGmail({}), ledger=StoringLedger(revenue_rows()))
        self.assertEqual(report["revenue"]["excluded"], 2)   # row 1 and its adjustment row 3
        self.assertEqual(report["revenue"]["totals"]["THB"], 450.0)



class CodexRoundThreeTest(unittest.TestCase):
    def test_a_path_back_to_an_old_target_gets_a_new_key(self):
        def plan(mail_amount, ledger):
            events = [fw_paid("buyer-alpha", mail_amount, "งานตัวอย่าง", "2030-03-02", "v1")]
            orders, _u, _d = ims.build_orders(events, TODAY)
            return ims.plan_actions(orders, ims.match_ledger(orders, ledger.rows), dt.date(2030, 3, 1), ledger.rows)

        orders, _u, _d = ims.build_orders([fw_paid("buyer-alpha", "1,000.00", "งานตัวอย่าง", "2030-03-02", "v1")], TODAY)
        own = ledger_row(26, ims.order_key(orders[0]), 1000.0, "2030-03-02")
        ledger = AdjustingLedger([own])
        for target in ("1,200.00", "1,100.00", "1,200.00"):
            ims.apply_actions(ledger, plan(target, ledger), fix_amounts=True)
            self.assertEqual(ims.effective_amount(own, ledger.rows), ims.money(target))
            self.assertEqual(plan(target, ledger), [])  # a retry of the same target writes nothing
        keys = [c[1]["idempotency_key"] if c[0] == "add" else c[3] for c in ledger.calls if c[0] in ("add", "adjust")]
        self.assertEqual(keys, ["adj:fastwork-mail-v1:26:1:to-1200.00", "adj:fastwork-mail-v1:26:2:to-1100.00",
                                "adj:fastwork-mail-v1:26:3:to-1200.00"])  # increases use the endpoint too

    def test_top_up_rows_follow_their_source_row(self):
        source = ledger_row(30, "k30", 1000.0, "2030-01-10", received=False, source_name="ทำ SEO ตัวอย่าง")
        top_up = ledger_row(31, "fastwork-mail-v1:fix:30:1:to-1100.00", 100.0, "2030-03-01", received=True,
                            source_name="Amount correction from the platform mails")
        old_top_up = ledger_row(32, "fastwork-mail-v1:fix:30", 10.0, "2030-04-01", source_name="Amount correction")
        summary = ims.revenue_summary([source, top_up, old_top_up], 2030)
        self.assertEqual(summary["months"], {"2030-01": {"SEO รายเดือน": 1110.0}})
        self.assertEqual((summary["received"], summary["pending"]), ({}, {"THB": 1110.0}))
        self.assertEqual([(r["row"], r["amount"]) for r in summary["pending_rows"]], [(30, 1110.0)])
        self.assertEqual(summary["corrections"], 2)
        excluded = ims.revenue_summary([source, top_up, old_top_up], 2030, excluded={30})
        self.assertEqual((excluded["totals"], excluded["excluded"]), ({}, 3))
        self.assertEqual(ims.source_row_id(top_up), 30)
        self.assertIsNone(ims.source_row_id(source))

    def test_impossible_unquoted_dates_are_warnings(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "exceptions.yaml"
            path.write_text("exceptions:\n  - {row: 1, action: ignore, reason: x, year: 2030-02-30}\n", encoding="utf-8")
            self.assertEqual(ims.load_exceptions(path), ([], ["exceptions file is not valid YAML; ignored"]))
            path.write_text("exceptions:\n  - {row: 1, action: ignore, reason: 2030-02-03}\n"
                            "  - {row: 2, action: ignore, reason: ok, year: 2030-02-03}\n"
                            "  - {row: 3, action: ignore, reason: fine}\n", encoding="utf-8")
            entries, warnings = ims.load_exceptions(path)
            self.assertEqual(([e["row"] for e in entries], len(warnings)), ([3], 2))



class CodexRoundFourTest(unittest.TestCase):
    def test_signed_amounts_are_taken_as_stored(self):
        rows = [ledger_row(1, "k1", 1000.0, "2030-01-05", source_name="ทำ SEO ตัวอย่าง"),
                dict(ledger_row(2, "k2", -1000.0, "2030-01-20"), entry_type="dispute", adjusts_revenue_id=1),
                dict(ledger_row(3, "k3", -15.0, "2030-01-20"), entry_type="dispute_fee", adjusts_revenue_id=1),
                dict(ledger_row(4, "k4", 1000.0, "2030-02-10"), entry_type="dispute", adjusts_revenue_id=1),  # won
                dict(ledger_row(5, "k5", -100.0, "2030-02-12"), entry_type="refund", adjusts_revenue_id=1)]
        summary = ims.revenue_summary(rows, 2030)
        self.assertEqual(summary["totals"], {"THB": 885.0})
        self.assertEqual(summary["months"], {"2030-01": {"SEO รายเดือน": 885.0}})
        self.assertEqual(ims.signed_amount(rows[3]), 1000.0)

    def test_corrections_of_corrections_end_at_the_root_row(self):
        root = ledger_row(30, "k30", 1000.0, "2030-01-10", source_name="ทำ SEO ตัวอย่าง")
        top_up = ledger_row(31, "fastwork-mail-v1:fix:30:1:to-1100.00", 100.0, "2030-03-01", source_name="Amount correction")
        adjust = dict(ledger_row(33, "k33", -20.0, "2030-04-02", source_name="x"), entry_type="adjustment",
                      adjusts_revenue_id=31)
        rows = [root, top_up, adjust]
        summary = ims.revenue_summary(rows, 2030)
        self.assertEqual(summary["months"], {"2030-01": {"SEO รายเดือน": 1080.0}})
        self.assertEqual(ims.revenue_summary(rows, 2030, excluded={30})["excluded"], 3)
        self.assertEqual(ims.effective_amount(root, rows), 1080.0)
        self.assertEqual(ims.correction_count(root, rows), 2)
        # A cycle (two adjustments naming each other) stops instead of looping.
        a = dict(ledger_row(40, "k40", 5.0, "2030-05-01"), entry_type="adjustment", adjusts_revenue_id=41)
        b = dict(ledger_row(41, "k41", 6.0, "2030-05-02"), entry_type="adjustment", adjusts_revenue_id=40)
        by_id = {40: a, 41: b}
        self.assertIn(int(ims.root_row(a, by_id)["id"]), (40, 41))
        self.assertEqual(ims.revenue_summary([a, b], 2030)["totals"], {"THB": 11.0})

    def test_scrub_never_touches_numbers(self):
        self.assertEqual(ims.scrub_names("ยอด 1,500.00 บาท และ 500 บาท", {"500", "1,500"}), "ยอด 1,500.00 บาท และ 500 บาท")
        self.assertEqual(ims.scrub_names("1.Ann 2,Ann Ann-x Ann", {"ann"}), "1.Ann 2,Ann [ลูกค้า]-x [ลูกค้า]")
        events = [fw_paid("500", "1,500.00", "ทำ SEO ตัวอย่าง", "2030-03-02", "n1"),
                  fw_paid("buyer-alpha", "500.00", "ทำ SEO ตัวอย่าง", "2030-03-03", "n2")]
        orders, _u, _d = ims.build_orders(events, TODAY)
        self.assertEqual(ims.buyer_names(orders), {"buyer-alpha", "buyeralpha"})



class AdjustmentApiTest(unittest.TestCase):
    """POST /ledger/adjustments answers (sales-crm PR #56), all with made-up rows."""

    def setUp(self):
        Path(os.environ["INCOME_WATCH_DECISIONS"]).unlink(missing_ok=True)

    def test_error_answers_are_clear_refusals(self):
        for status, code, words in ((404, "adjusts_revenue_not_found", "not in the ledger"),
                                    (409, "adjustment_target_invalid", "not a revenue row"),
                                    (409, "adjustment_currency_mismatch", "currency differs"),
                                    (409, "adjustment_below_zero", "below zero"),
                                    (409, "idempotency_key_reused", "key was used before"),
                                    (503, "ledger_schema_missing", ims.ADJUSTMENT_UNKNOWN),
                                    (401, "unauthorized", "refused it")):
            ledger = AdjustingLedger(revenue_rows(), status=status, code=code)
            outcome, detail = ims.write_adjustment(ledger, 1, -5.0, "made-up", "k")
            self.assertEqual(outcome, "refused", code)
            self.assertIn(words, detail)
            self.assertIn(code, detail)

    def test_net_amount_mismatch_is_a_failed_decision(self):
        args = ims.parse_args(["--today", TODAY.isoformat(), "--apply", "--adjust", "1", "--to", "800", "--reason", "made-up"])
        report, _text = ims.run(args, gmail=FakeGmail({}), ledger=AdjustingLedger(revenue_rows(), net_skew=7.0))
        self.assertEqual(report["adjust"]["outcome"], "failed")  # row 1 is 1,000 with a -100 adjustment: target 800
        self.assertIn("not the target 800.00", report["adjust"]["detail"])
        self.assertEqual(log_lines()[-1]["outcome"], "failed")
        ok = AdjustingLedger(revenue_rows())
        report, _text = ims.run(args, gmail=FakeGmail({}), ledger=ok)
        self.assertEqual(report["adjust"]["outcome"], "written")
        self.assertIn("row 1 now 800.00", report["adjust"]["detail"])

    def test_adjust_of_a_correction_row_targets_its_root(self):
        ledger = AdjustingLedger(revenue_rows())  # row 4 is a refund of row 2 (500 - 50 = 450)
        args = ims.parse_args(["--today", TODAY.isoformat(), "--apply", "--adjust", "4", "--to", "470", "--reason", "made-up"])
        report, _text = ims.run(args, gmail=FakeGmail({}), ledger=ledger)
        self.assertEqual([(c[1], c[2]) for c in ledger.calls if c[0] == "adjust"], [(2, 20.0)])
        self.assertEqual(report["adjust"]["outcome"], "written")
        self.assertIn("corrected its root row 2", report["adjust"]["detail"])
        # A root with a legacy top-up row is refused, for the owner command and the tool's own fix.
        rows = revenue_rows() + [ledger_row(50, "fastwork-mail-v1:fix:2:1:to-600.00", 100.0, "2030-02-11")]
        ledger = AdjustingLedger(rows)
        args = ims.parse_args(["--today", TODAY.isoformat(), "--apply", "--adjust", "50", "--to", "470", "--reason", "made-up"])
        report, _text = ims.run(args, gmail=FakeGmail({}), ledger=ledger)
        self.assertEqual((report["adjust"]["outcome"], report["adjust"]["detail"].split(" (")[0]),
                         ("refused", ims.LEGACY_TOP_UPS))
        self.assertEqual(log_lines()[-1]["outcome"], "refused")
        self.assertEqual([c for c in ledger.calls if c[0] == "adjust"], [])
        orders, _u, _d = ims.build_orders([fw_paid("buyer-alpha", "1,000.00", "งานตัวอย่าง", "2030-03-02", "v1")], TODAY)
        own = ledger_row(26, ims.order_key(orders[0]), 1000.0, "2030-03-02")
        top = ledger_row(27, "fastwork-mail-v1:fix:26", 50.0, "2030-03-05")
        ledger = AdjustingLedger([own, top])
        actions = ims.plan_actions(orders, ims.match_ledger(orders, ledger.rows), dt.date(2030, 3, 1), ledger.rows)
        fix = next(a for a in actions if a["action"] == "fix_amount")
        self.assertEqual((fix["row"], fix["diff"]), (26, -50.0))
        ims.apply_actions(ledger, actions, fix_amounts=True)
        self.assertEqual((fix["outcome"], fix["result"]), ("refused", ims.LEGACY_TOP_UPS))
        self.assertEqual([c for c in ledger.calls if c[0] == "adjust"], [])
        self.assertEqual(ims.legacy_top_ups(own, ledger.rows), [27])

    def test_increase_uses_the_endpoint_and_never_falls_back(self):
        orders, _u, _d = ims.build_orders([fw_paid("buyer-alpha", "1,200.00", "งานตัวอย่าง", "2030-03-02", "v1")], TODAY)
        own = ledger_row(26, ims.order_key(orders[0]), 1000.0, "2030-03-02")
        for status in (503, 500, 409):
            ledger = AdjustingLedger([own], status=status)
            actions = ims.plan_actions(orders, ims.match_ledger(orders, ledger.rows), dt.date(2030, 3, 1), ledger.rows)
            ims.apply_actions(ledger, actions, fix_amounts=True)
            self.assertEqual([c[0] for c in ledger.calls if c[0] != "read"], ["adjust"])  # one write, nothing else
            self.assertEqual(actions[0]["outcome"], "refused")
            if status >= 500:
                self.assertIn(ims.ADJUSTMENT_UNKNOWN, actions[0]["result"])


class CodexRoundFiveTest(unittest.TestCase):
    def setUp(self):
        Path(os.environ["INCOME_WATCH_DECISIONS"]).unlink(missing_ok=True)

    def test_keys_start_with_adj_and_stay_short(self):
        key = ims.correction_key("fastwork", 26, 3, 1200)
        self.assertEqual(key, "adj:fastwork-mail-v1:26:3:to-1200.00")
        self.assertLessEqual(len(ims.correction_key("x" * 300, 1, 1, 1)), 200)
        # Older keys still read as corrections.
        self.assertTrue(ims._corrects({"idempotency_key": "fastwork-mail-v1:fix:26:1:to-1200.00"}, 26))

    def test_timeout_is_an_unknown_result_and_the_next_attempt_rereads(self):
        class TimeoutLedger(AdjustingLedger):
            def add_adjustment(self, *args, **kwargs):
                self.calls.append(("adjust",) + args)
                raise TimeoutError()

        args = ims.parse_args(["--today", TODAY.isoformat(), "--apply", "--adjust", "1", "--to", "800", "--reason", "made-up"])
        report, _text = ims.run(args, gmail=FakeGmail({}), ledger=TimeoutLedger(revenue_rows()))
        self.assertEqual(report["adjust"]["outcome"], "refused")
        self.assertIn(ims.ADJUSTMENT_UNKNOWN, report["adjust"]["detail"])
        first = log_lines()[-1]
        self.assertTrue(first["key"].startswith("adj:owner-adjust-v1:1:2:to-800.00:"))
        self.assertTrue(ims.unknown_before(first["key"]))
        # The same correction again: the row is read fresh first, the same key is sent once.
        ledger = AdjustingLedger(revenue_rows())
        report, _text = ims.run(args, gmail=FakeGmail({}), ledger=ledger)
        self.assertEqual(report["adjust"]["outcome"], "written")
        self.assertIn("re-read first", report["adjust"]["detail"])
        self.assertEqual([c[3] for c in ledger.calls if c[0] == "adjust"], [first["key"]])
        self.assertEqual([c[0] for c in ledger.calls][:2], ["read", "read"])  # the run's read, then the fresh one

    def test_delta_comes_from_the_row_read_right_before_the_post(self):
        orders, _u, _d = ims.build_orders([fw_paid("buyer-alpha", "1,000.00", "งานตัวอย่าง", "2030-03-02", "v1")], TODAY)
        own = ledger_row(26, ims.order_key(orders[0]), 1100.0, "2030-03-02")
        ledger = AdjustingLedger([own])
        actions = ims.plan_actions(orders, ims.match_ledger(orders, ledger.rows), dt.date(2030, 3, 1), ledger.rows)
        self.assertEqual(actions[0]["diff"], -100.0)
        # Someone else corrects the row by -30 between the plan and the write: only -70 is sent.
        ledger.rows.append(dict(ledger_row(90, "adj:by-hand", -30.0, "2030-03-10"), entry_type="adjustment",
                                adjusts_revenue_id=26))
        ims.apply_actions(ledger, actions, fix_amounts=True)
        self.assertEqual([(c[1], c[2], c[3]) for c in ledger.calls if c[0] == "adjust"],
                         [(26, -70.0, "adj:fastwork-mail-v1:26:2:to-1000.00")])
        self.assertEqual(actions[0]["outcome"], "written")
        # The row already at the target: nothing is written.
        again = AdjustingLedger([own, dict(ledger_row(91, "adj:other", -100.0, "2030-03-10"), entry_type="adjustment",
                                           adjusts_revenue_id=26)])
        stale = [dict(actions[0], outcome=None, result=None)]
        ims.apply_actions(again, stale, fix_amounts=True)
        self.assertEqual([c for c in again.calls if c[0] == "adjust"], [])
        self.assertEqual(stale[0]["outcome"], "skipped")



class OwnerTargetTest(unittest.TestCase):
    def setUp(self):
        Path(os.environ["INCOME_WATCH_DECISIONS"]).unlink(missing_ok=True)

    def test_timeout_after_a_successful_write_then_retry_ends_at_the_target(self):
        class LostAnswerLedger(AdjustingLedger):
            """Writes the adjustment, then the answer is lost (a timeout after the server committed)."""
            lose = True

            def add_adjustment(self, *args, **kwargs):
                result = super().add_adjustment(*args, **kwargs)
                if self.lose:
                    self.lose = False
                    raise TimeoutError()
                return result

        rows = [ledger_row(1, "k1", 1000.0, "2030-01-05", source_name="ทำ SEO ตัวอย่าง")]
        ledger = LostAnswerLedger(rows)
        args = ims.parse_args(["--today", TODAY.isoformat(), "--apply", "--adjust", "1", "--to", "500",
                               "--reason", "made-up"])
        report, _text = ims.run(args, gmail=FakeGmail({}), ledger=ledger)
        self.assertEqual(report["adjust"]["outcome"], "refused")
        self.assertIn(ims.ADJUSTMENT_UNKNOWN, report["adjust"]["detail"])
        report, _text = ims.run(args, gmail=FakeGmail({}), ledger=ledger)  # the owner runs it again
        self.assertEqual(report["adjust"]["outcome"], "skipped")
        self.assertIn("already applied", report["adjust"]["detail"])  # its own committed adjustment is found
        writes = [c for c in ledger.calls if c[0] == "adjust"]
        self.assertEqual([(c[1], c[2]) for c in writes], [(1, -500.0)])  # one write, never 1,000 -500 -500
        self.assertTrue(writes[0][3].startswith("adj:owner-adjust-v1:1:1:to-500.00:"))
        self.assertEqual(ims.ledger_net(rows[0], ledger.rows), 500.0)
        original_run = ims.run  # a skipped owner correction is not a failure: exit 0
        ims.run = lambda args: (report, "")
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(ims.main(["--today", TODAY.isoformat()]), 0)
        finally:
            ims.run = original_run



class CodexRoundSevenTest(unittest.TestCase):
    def setUp(self):
        Path(os.environ["INCOME_WATCH_DECISIONS"]).unlink(missing_ok=True)

    def test_exclusion_covers_the_whole_chain(self):
        root = ledger_row(30, "k30", 1000.0, "2030-01-10", source_name="ทำ SEO ตัวอย่าง")
        top_up = ledger_row(31, "fastwork-mail-v1:fix:30", 100.0, "2030-03-01", source_name="Amount correction")
        on_top_up = dict(ledger_row(33, "adj:x", -20.0, "2030-04-02"), entry_type="adjustment", adjusts_revenue_id=31)
        deeper = dict(ledger_row(34, "adj:y", -5.0, "2030-04-03"), entry_type="adjustment", adjusts_revenue_id=33)
        rows = [root, top_up, on_top_up, deeper]
        by_id = {int(r["id"]): r for r in rows}
        self.assertEqual(ims.chain_ids(deeper, by_id), [34, 33, 31, 30])
        # Excluding the legacy top-up drops it and every correction below it; the root stays.
        summary = ims.revenue_summary(rows, 2030, excluded={31})
        self.assertEqual((summary["totals"], summary["excluded"]), ({"THB": 1000.0}, 3))
        self.assertEqual(ims.revenue_summary(rows, 2030, excluded={33})["totals"], {"THB": 1100.0})
        self.assertEqual(ims.revenue_summary(rows, 2030, excluded={30})["excluded"], 4)

    def test_page_rereads_after_an_unknown_result(self):
        class TimeoutLedger(AdjustingLedger):
            def add_adjustment(self, *args, **kwargs):
                self.calls.append(("adjust",) + args)
                raise TimeoutError()

        orders, _u, _d = ims.build_orders([fw_paid("buyer-alpha", "1,000.00", "ทำ SEO ตัวอย่าง", "2030-03-27", "fastwork:0")], TODAY)
        own = ledger_row(26, ims.order_key(orders[0]), 1100.0, "2030-03-27")
        ledger = TimeoutLedger(revenue_rows() + [own])
        mails = {"fastwork": [('ผู้ว่าจ้าง "buyer-alpha" ได้ชำระเงินแล้ว', "งาน: ทำ SEO ตัวอย่าง\nยอดชำระ: 1,000.00 บาท",
                               "2030-03-27")]}
        report, _text = ims.run(ims.parse_args(["--today", TODAY.isoformat(), "--since", "2030-03-01", "--apply",
                                                "--fix-amounts", "--revenue-report", "--revenue-year", "2030"]),
                                gmail=FakeGmail(mails), ledger=ledger)
        self.assertEqual([a["outcome"] for a in report["actions"]], ["refused"])
        # The run's read, the fresh read before the POST, then a third read for the page.
        self.assertEqual([c[0] for c in ledger.calls], ["read", "read", "adjust", "read"])



class CodexRoundEightTest(unittest.TestCase):
    def setUp(self):
        Path(os.environ["INCOME_WATCH_DECISIONS"]).unlink(missing_ok=True)

    def owner(self, ledger, target):
        args = ims.parse_args(["--today", TODAY.isoformat(), "--apply", "--adjust", "1", "--to", target,
                               "--reason", "made-up"])
        return ims.run(args, gmail=FakeGmail({}), ledger=ledger)[0]

    def test_net_counts_refunds_and_disputes_like_the_api(self):
        rows = [ledger_row(1, "k1", 1000.0, "2030-01-05", source_name="ทำ SEO ตัวอย่าง"),
                dict(ledger_row(2, "stripe:re:x", -200.0, "2030-01-20"), entry_type="refund", adjusts_revenue_id=1),
                dict(ledger_row(3, "stripe:txn:y:fee", -15.0, "2030-01-21"), entry_type="dispute_fee",
                     adjusts_revenue_id=1),
                dict(ledger_row(4, "adj:z", 15.0, "2030-01-22"), entry_type="adjustment", adjusts_revenue_id=3),
                ]
        self.assertEqual(ims.ledger_net(rows[0], rows), 800.0)
        ledger = AdjustingLedger(rows)
        report = self.owner(ledger, "900")
        self.assertEqual([(c[1], c[2]) for c in ledger.calls if c[0] == "adjust"], [(1, 100.0)])
        self.assertEqual(report["adjust"]["outcome"], "written")  # the post-write net check agrees
        self.assertIn("row 1 now 900.00", report["adjust"]["detail"])

    def test_owner_path_back_to_an_old_target_gets_a_new_key(self):
        ledger = AdjustingLedger([ledger_row(1, "k1", 1000.0, "2030-01-05", source_name="ทำ SEO ตัวอย่าง")])
        for target in ("800", "900", "800"):
            self.assertEqual(self.owner(ledger, target)["adjust"]["outcome"], "written")
        self.assertEqual(self.owner(ledger, "800")["adjust"]["outcome"], "skipped")  # a retry: already there
        writes = [(c[2], c[3].rsplit(":", 1)[0]) for c in ledger.calls if c[0] == "adjust"]
        self.assertEqual(writes, [(-200.0, "adj:owner-adjust-v1:1:1:to-800.00"), (100.0, "adj:owner-adjust-v1:1:2:to-900.00"),
                                  (-100.0, "adj:owner-adjust-v1:1:3:to-800.00")])
        self.assertEqual(ims.ledger_net(ledger.rows[0], ledger.rows), 800.0)



class CodexRoundTenTest(unittest.TestCase):
    def setUp(self):
        Path(os.environ["INCOME_WATCH_DECISIONS"]).unlink(missing_ok=True)

    def test_committed_timeout_then_refund_then_rerun_writes_once(self):
        class LostAnswerLedger(AdjustingLedger):
            lose = True

            def add_adjustment(self, *args, **kwargs):
                result = super().add_adjustment(*args, **kwargs)
                if self.lose:
                    self.lose = False
                    raise TimeoutError()
                return result

        rows = [ledger_row(1, "k1", 1000.0, "2030-01-05", source_name="ทำ SEO ตัวอย่าง")]
        ledger = LostAnswerLedger(rows)
        args = ims.parse_args(["--today", TODAY.isoformat(), "--apply", "--adjust", "1", "--to", "900",
                               "--reason", "made-up"])
        report, _text = ims.run(args, gmail=FakeGmail({}), ledger=ledger)
        self.assertIn(ims.ADJUSTMENT_UNKNOWN, report["adjust"]["detail"])
        ledger.rows.append(dict(ledger_row(60, "stripe:re:x", -200.0, "2030-02-01"), entry_type="refund",
                                adjusts_revenue_id=1))  # a refund lands meanwhile: the net is now 700
        report, _text = ims.run(args, gmail=FakeGmail({}), ledger=ledger)
        self.assertEqual(report["adjust"]["outcome"], "skipped")
        self.assertIn("already applied", report["adjust"]["detail"])
        self.assertEqual(len([c for c in ledger.calls if c[0] == "adjust"]), 1)

    def test_an_uncommitted_unknown_result_is_retried_with_the_same_key(self):
        class DownLedger(AdjustingLedger):
            def add_adjustment(self, *args, **kwargs):
                self.calls.append(("adjust",) + args)
                raise TimeoutError()

        rows = [ledger_row(1, "k1", 1000.0, "2030-01-05", source_name="ทำ SEO ตัวอย่าง")]
        args = ims.parse_args(["--today", TODAY.isoformat(), "--apply", "--adjust", "1", "--to", "900",
                               "--reason", "made-up"])
        ims.run(args, gmail=FakeGmail({}), ledger=DownLedger(rows))
        first = log_lines()[-1]["key"]
        ledger = AdjustingLedger(rows + [ledger_row(2, "k2", 5.0, "2030-01-06")])
        ledger.rows.append(dict(ledger_row(61, "adj:by-hand", -1.0, "2030-01-07"), entry_type="adjustment",
                                adjusts_revenue_id=1))  # the sequence on the row moved on meanwhile
        report, _text = ims.run(args, gmail=FakeGmail({}), ledger=ledger)
        self.assertEqual(report["adjust"]["outcome"], "written")
        self.assertEqual([c[3] for c in ledger.calls if c[0] == "adjust"], [first])  # the same key, once

    def test_totals_add_exact_cents(self):
        rows = [ledger_row(i, f"k{i}", 0.1, "2030-01-05", source_name="ทำ SEO ตัวอย่าง") for i in range(1, 11)]
        rows += [ledger_row(20, "k20", 0.2, "2030-01-06", source_name="ทำ SEO ตัวอย่าง", received=False)]
        summary = ims.revenue_summary(rows, 2030)
        self.assertEqual(summary["totals"], {"THB": 1.2})
        self.assertEqual(summary["received"], {"THB": 1.0})
        self.assertEqual(summary["months"], {"2030-01": {"SEO รายเดือน": 1.2}})
        self.assertEqual(summary["pending_rows"][0]["amount"], 0.2)



class CodexRoundElevenTest(unittest.TestCase):
    def setUp(self):
        Path(os.environ["INCOME_WATCH_DECISIONS"]).unlink(missing_ok=True)

    def test_orders_sharing_one_row_are_never_fixed(self):
        def milestone(amount, mail_id):
            order = ims.Order("upwork", "12345678-abcdef", "USD", ref="12345678-abcdef")
            order.add(ims.Event("upwork", "approved", dt.date(2030, 3, 5), amount, "USD", ref="12345678",
                                work="Example Funnel Audit", milestone="Step one", mail_id=mail_id))
            return order

        orders = [milestone(80.0, "u1"), milestone(120.0, "u2")]  # same milestone name, two amounts
        row = ledger_row(70, ims.order_key(orders[0]), 100.0, "2030-03-05", currency="USD")
        actions = ims.plan_actions(orders, ims.match_ledger(orders, [row]), dt.date(2030, 3, 1), [row])
        amounts = [a for a in actions if a["action"] in ("fix_amount", "check_amount")]
        self.assertEqual([(a["action"], a["how"]) for a in amounts],
                         [("check_amount", "shared row (several orders map to it)")] * 2)
        ledger = AdjustingLedger([row])
        ims.apply_actions(ledger, actions, fix_amounts=True)
        self.assertEqual([c for c in ledger.calls if c[0] == "adjust"], [])

    def test_mail_fixes_never_override_the_latest_owner_adjust(self):
        orders, _u, _d = ims.build_orders([fw_paid("buyer-alpha", "1,000.00", "งานตัวอย่าง", "2030-03-02", "v1")], TODAY)
        own = ledger_row(26, ims.order_key(orders[0]), 1000.0, "2030-03-02")
        owner = dict(ledger_row(27, "adj:owner-adjust-v1:26:1:to-900.00:abcd1234", -100.0, "2030-03-02"),
                     entry_type="adjustment", adjusts_revenue_id=26)
        rows = [own, owner]
        actions = ims.plan_actions(orders, ims.match_ledger(orders, rows), dt.date(2030, 3, 1), rows)
        self.assertEqual([(a["action"], a["how"]) for a in actions], [("check_amount", "owner --adjust is the latest correction")])
        # A later correction by the tool (written before this rule) gives the mails their say again.
        rows.append(dict(ledger_row(28, "adj:fastwork-mail-v1:26:2:to-1000.00", 100.0, "2030-03-03"),
                         entry_type="adjustment", adjusts_revenue_id=26))
        self.assertEqual(ims.plan_actions(orders, ims.match_ledger(orders, rows), dt.date(2030, 3, 1), rows), [])

    def test_same_owner_adjust_after_another_correction_is_written_again(self):
        digest = ims._digest("made-up", 8)
        rows = [ledger_row(1, "k1", 1000.0, "2030-01-05", source_name="ทำ SEO ตัวอย่าง"),
                dict(ledger_row(2, f"adj:owner-adjust-v1:1:1:to-900.00:{digest}", -100.0, "2030-01-06"),
                     entry_type="adjustment", adjusts_revenue_id=1),
                dict(ledger_row(3, "adj:fastwork-mail-v1:1:2:to-1000.00", 100.0, "2030-01-07"),
                     entry_type="adjustment", adjusts_revenue_id=1)]  # the mails moved it back to 1,000
        ledger = AdjustingLedger(rows)
        args = ims.parse_args(["--today", TODAY.isoformat(), "--apply", "--adjust", "1", "--to", "900",
                               "--reason", "made-up"])
        report, _text = ims.run(args, gmail=FakeGmail({}), ledger=ledger)
        self.assertEqual(report["adjust"]["outcome"], "written")
        self.assertEqual([(c[2], c[3]) for c in ledger.calls if c[0] == "adjust"],
                         [(-100.0, f"adj:owner-adjust-v1:1:3:to-900.00:{digest}")])
        self.assertEqual(ims.ledger_net(rows[0], ledger.rows), 900.0)
        # Run again now: the owner's own correction is the newest, so it is already applied.
        report, _text = ims.run(args, gmail=FakeGmail({}), ledger=ledger)
        self.assertEqual(report["adjust"]["outcome"], "skipped")


class NewSenderTest(unittest.TestCase):
    """Fastwork moves from fastwork.co to fastwork.com."""

    PAID = 'ผู้ว่าจ้าง "buyer-alpha" ได้ชำระเงินแล้ว'
    BODY = "งาน: x\nยอดชำระ: 100.00 บาท"
    DAY = "2030-03-10"

    def read(self, *mails):
        return ims.read_events(FakeGmail({"fastwork": list(mails)}), dt.date(2030, 3, 1), None, 100)

    def test_new_domain_is_read(self):
        for sender in ("Fastwork <noreply@fastwork.com>", "pay@mail.fastwork.com", "Hello@Fastwork.com"):
            events, gaps, counts = self.read((self.PAID, self.BODY, self.DAY, sender))
            self.assertEqual(([e.amount for e in events], gaps, counts["fastwork"]), ([100.0], [], 1), sender)

    def test_unknown_wording_is_reported_not_booked(self):
        events, gaps, _counts = self.read(("You got paid", "THB 100", self.DAY, "noreply@fastwork.com"))
        self.assertEqual(events, [])
        self.assertEqual([g["subject"] for g in gaps], ["You got paid"])

    def test_other_senders_are_ignored(self):
        for sender in ("a@fastwork.com.example.org", "a@notfastwork.com", "news@fastwork.co", "",
                       '"noreply@fastwork.com" <a@example.org>', "fastwork.com@example.org"):
            events, gaps, counts = self.read((self.PAID, self.BODY, self.DAY, sender))
            self.assertEqual((events, gaps), ([], []), sender)
            self.assertEqual(counts["fastwork"], 1)  # what the search returned, so a full page still shows

    def test_same_payment_from_both_domains_is_booked_once_and_reported(self):
        old = (self.PAID, self.BODY, self.DAY)
        for day in ("2030-03-09", self.DAY, "2030-03-11"):  # the copy may arrive across midnight
            new = (self.PAID, self.BODY, day, "noreply@fastwork.com")
            for mails in ((old, new), (new, old)):
                events, gaps, _counts = self.read(*mails)
                self.assertEqual((len(events), [g["date"] for g in gaps]), (1, [day]))

    def test_equal_payments_from_one_domain_stay_two(self):
        for sender in ("hello@fastwork.co", "noreply@fastwork.com"):
            paid = (self.PAID, self.BODY, self.DAY, sender)
            events, gaps, _counts = self.read(paid, paid)
            self.assertEqual((len(events), gaps), (2, []), sender)

    def test_copy_with_an_order_code_is_dropped(self):
        old = ("ผู้จ้างอนุมัติงานแล้ว(TESTAB12)", "ทางระบบได้ทำการโอนเงินจำนวน 90.00 บาท", self.DAY)
        events, gaps, _counts = self.read(old, (*old, "noreply@fastwork.com"))
        self.assertEqual((len(events), gaps), (1, []))


if __name__ == "__main__":
    unittest.main()
