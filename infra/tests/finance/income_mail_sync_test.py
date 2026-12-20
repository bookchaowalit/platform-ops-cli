#!/usr/bin/env python3
"""Offline tests: income_mail_sync parses payment mails, builds orders and plans ledger writes.

Every buyer, amount, order code and mail text here is made up (this repository is public).
"""
from __future__ import annotations

import base64
import contextlib
import datetime as dt
import io
import json
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "infra/scripts/sync"), str(ROOT / "infra/scripts/utils")]
import income_mail_sync as ims  # noqa: E402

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
        query = next(q for q in gmail.queries if q.startswith("from:hello@fastwork.co"))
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
        subject, text, day = self.mails[platform][int(index)]
        when = day if "T" in day else day + "T12:00:00+07:00"
        stamp = int(dt.datetime.fromisoformat(when).timestamp() * 1000)
        return {"id": message_id, "internalDate": str(stamp),
                "payload": {"mimeType": "text/plain", "headers": [{"name": "Subject", "value": subject}],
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
        self.assertIn('income_mail_sync.py" --publish --alert', exec_line)
        self.assertNotIn("--apply", exec_line)  # the timer reports and alerts; writes are explicit runs
        self.assertNotIn("--fix-amounts", exec_line)
        self.assertIn("Type=oneshot", service)
        self.assertIn("OnCalendar=*-*-* 08:43:00 Asia/Bangkok", timer)
        self.assertIn("Persistent=true", timer)


if __name__ == "__main__":
    unittest.main()
