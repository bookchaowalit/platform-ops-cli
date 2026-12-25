#!/usr/bin/env python3
"""Offline tests: finance_books builds a balanced, sourced journal and never guesses.

Every client, amount, order code and mail text here is made up (this repository is public).
"""
from __future__ import annotations

import copy
import datetime as dt
import json
import os
import stat
import sys
import tempfile
import unittest
import urllib.error
from decimal import Decimal
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "infra/scripts/sync"), str(ROOT / "infra/scripts/utils")]
import finance_books as fb  # noqa: E402
import finance_books_report as report  # noqa: E402
import finance_books_sync as sync  # noqa: E402
import income_mail_sync as ims  # noqa: E402

D = Decimal
CONFIG = {
    "businesses": [{"id": "alpha", "name": "อัลฟา", "streams": ["alpha-stream"], "products": ["alpha-product"]},
                   {"id": "beta", "name": "เบตา"}],
    "cost_centres": [{"id": "alpha", "business": "alpha"}, {"id": "beta", "business": "beta"}, {"id": "tools"}],
    "business_rules": [{"match": "^alpha", "business": "alpha"}, {"match": "^beta", "business": "beta"}],
    "payout_fees": {"fastwork": {"rate": 0.01, "cap": 50, "from": "2030-02-01"}},
    "management_rates": {"USD": {"rate": 30, "source": "made-up"}},
    "vendors": [{"id": "cloud", "name": "Cloud", "query": "from:cloud.example", "account": "5310", "cost_centre": "tools",
                 "treatment": "business"},
                {"id": "maybe", "query": "from:maybe.example", "treatment": "review"}],
    "excluded_mails": [{"mail": "r-copy", "reason": "same bill"}],
}


def row(row_id: int, amount: float, day: str, name: str = "alpha work", **more) -> dict:
    return {"id": row_id, "source_name": name, "description": "", "notes": "", "client_id": 1, "amount": amount,
            "currency": "THB", "revenue_date": day, "received": 1, "adjusts_revenue_id": None, **more}


def order(uid: str, net, payout, ledger_row, paid: str, approved: str | None = None, **more) -> dict:
    stages = {"paid": paid, **({"approved": approved} if approved else {})}
    return {"uid": f"fastwork:{uid}", "ref": uid, "platform": "fastwork", "work": "alpha work", "gross": None, "net": net,
            "currency": "THB", "stages": stages, "payout_id": payout, "approved_mail": f"a-{uid}" if approved else None,
            "ledger_row": ledger_row, **more}


def evidence(**more) -> dict:
    data = {
        "year": 2030, "as_of": "2030-04-20",
        "ledger": [row(1, 1000, "2030-01-05"), row(2, -100, "2030-01-05", adjusts_revenue_id=1),
                   row(3, 2000, "2030-02-05", "beta work", client_id=2), row(4, 500, "2030-04-10", received=0),
                   row(5, 100, "2030-03-01", "beta work", currency="USD", client_id=3)],
        "orders": [order("A1", 800, "p1", 1, "2030-01-05", "2030-01-20"),
                   order("B1", 1700, "p2", 3, "2030-02-05", "2030-02-20"),
                   order("A2", None, None, 4, "2030-04-10"),
                   order("U1", None, "p3", 5, "2030-03-01", platform="upwork", currency="USD"),
                   order("OLD", 300, "p1", None, "2029-12-20", "2029-12-28")],
        "payouts": [{"mail_id": "p1", "platform": "fastwork", "date": "2030-01-25", "amount": 1100, "currency": "THB"},
                    {"mail_id": "p2", "platform": "fastwork", "date": "2030-02-25", "amount": 1683, "currency": "THB"},
                    {"mail_id": "p3", "platform": "upwork", "date": "2030-03-10", "amount": 90, "currency": "USD"}],
        "exchanges": [{"mail_id": "p3", "to_amount": "2790.00", "to_currency": "THB"}],
        "receipts": [{"mail_id": "r1", "date": "2030-03-02", "vendor": "cloud", "amount": "12.50", "currency": "USD"},
                     {"mail_id": "r-copy", "date": "2030-03-02", "vendor": "cloud", "amount": "12.50", "currency": "USD"},
                     {"mail_id": "r2", "date": "2030-03-03", "vendor": "maybe", "amount": "9", "currency": "USD"}],
    }
    data.update(more)
    return data


def kinds(books: fb.Books) -> list[str]:
    return sorted(x["kind"] for x in books.exceptions)


class Journal(unittest.TestCase):
    def setUp(self) -> None:
        self.books = fb.build(evidence(), CONFIG)

    def test_clean_evidence_reconciles_with_no_exceptions(self) -> None:
        self.assertEqual(kinds(self.books), [])
        self.assertTrue(all(c["difference"] == 0 for c in fb.reconcile(self.books)), fb.reconcile(self.books))
        self.assertTrue(all(p["matched"] for p in self.books.payouts))
        for entry in self.books.entries:
            self.assertTrue(entry.source)
            self.assertEqual(sum(x.debit for x in entry.lines), sum(x.credit for x in entry.lines))

    def test_profit_per_business(self) -> None:
        alpha = fb.income_statement(self.books, "THB", business="alpha")
        self.assertEqual((alpha["income"], alpha["direct_costs"]), (D("900"), D("100")))  # 1,000 - 100 corrected, 800 credited
        beta = fb.income_statement(self.books, "THB", business="beta")
        self.assertEqual((beta["income"], beta["direct_costs"]), (D("2000"), D("317")))  # commission 300 + payout fee 17
        whole = fb.income_statement(self.books, "THB")
        self.assertEqual(whole["profit"], alpha["profit"] + beta["profit"])

    def test_currencies_never_mix(self) -> None:
        usd = fb.income_statement(self.books, "USD")
        self.assertEqual((usd["income"], usd["direct_costs"], usd["overhead"]), (D("100"), D("10"), D("12.50")))
        self.assertEqual(fb.balances(self.books, "USD")["1290"], D("90"))
        self.assertEqual(fb.balances(self.books, "THB")["1290"], D("-2790"))
        self.assertEqual(report.combined(self.books, CONFIG)["income"], D("2900") + D("100") * 30)

    def test_money_not_received_is_a_deposit_not_revenue(self) -> None:
        self.assertEqual(-fb.balances(self.books, "THB")["2400"], D("500"))
        self.assertEqual([(h["ref"], h["gross"], h["days"]) for h in self.books.held], [("A2", D("500"), 10)])

    def test_last_year_order_is_an_opening_balance(self) -> None:
        self.assertEqual(-fb.balances(self.books, "THB")["3900"], D("300"))

    def test_receipts_need_a_decision_to_be_costs(self) -> None:
        self.assertEqual([r["mail_id"] for r in self.books.review], ["r2"])
        self.assertEqual([r["mail_id"] for r in self.books.excluded], ["r-copy"])

    def test_credit_above_price_is_platform_support(self) -> None:
        data = evidence()
        data["orders"][0]["net"] = 950
        data["payouts"][0]["amount"] = 1250
        books = fb.build(data, CONFIG)
        self.assertEqual(-fb.balances(books, "THB")["4110"], D("50"))
        self.assertTrue(all(c["difference"] == 0 for c in fb.reconcile(books)))


class YearEnd(unittest.TestCase):
    """An order paid in December and approved in January is revenue once, in the year it was credited."""
    LEDGER = [row(1, 1000, "2030-12-10")]
    PAYOUT = {"mail_id": "p1", "platform": "fastwork", "date": "2031-01-12", "amount": 792, "currency": "THB"}

    def old_year(self) -> fb.Books:
        return fb.build({"year": 2030, "as_of": "2030-12-31", "closed": True, "ledger": self.LEDGER,
                         "orders": [order("A1", None, None, 1, "2030-12-10")]}, CONFIG)

    def new_year(self, **more) -> fb.Books:
        return fb.build({"year": 2031, "as_of": "2031-01-20", "ledger": self.LEDGER, "payouts": [self.PAYOUT],
                         "orders": [order("A1", 800, "p1", 1, "2030-12-10", "2031-01-05")], **more}, CONFIG)

    def test_revenue_falls_in_exactly_one_year(self) -> None:
        old, new = self.old_year(), self.new_year()
        self.assertEqual(fb.income_statement(old, "THB")["income"], D("0"))
        self.assertEqual([h["gross"] for h in old.held], [D("1000")])
        statement = fb.income_statement(new, "THB")
        self.assertEqual((statement["income"], statement["direct_costs"]), (D("1000"), D("208")))
        self.assertEqual(fb.income_statement(new, "THB", month="2031-01")["income"], D("1000"))
        for books in (old, new):
            self.assertEqual(kinds(books), [])
            self.assertTrue(all(c["difference"] == 0 for c in fb.reconcile(books)), fb.reconcile(books))

    def test_still_open_in_the_new_year_is_still_a_deposit(self) -> None:
        ledger = [{**self.LEDGER[0], "received": 0}]
        books = self.new_year(ledger=ledger, payouts=[], orders=[order("A1", None, None, 1, "2030-12-10")])
        self.assertEqual(-fb.balances(books, "THB")["2400"], D("1000"))
        self.assertTrue(all(c["difference"] == 0 for c in fb.reconcile(books)))

    def test_credited_last_year_paid_out_this_year_is_an_opening_balance(self) -> None:
        books = self.new_year(orders=[order("A1", 800, "p1", 1, "2030-12-10", "2030-12-20")])
        self.assertEqual(fb.income_statement(books, "THB")["income"], D("0"))
        self.assertEqual(-fb.balances(books, "THB")["3900"], D("800"))
        self.assertEqual(kinds(books), [])

    def test_january_forecast_uses_last_year(self) -> None:
        books = self.new_year(ledger=[], orders=[], payouts=[])
        self.assertIsNone(fb.forecast(books)["share_low"])
        books.history = fb.build(evidence(), CONFIG)
        self.assertIsNotNone(fb.forecast(books)["share_low"])
        self.assertEqual(sync.years_to_build(None, dt.date(2031, 1, 20)), [2030, 2031])
        self.assertEqual(sync.years_to_build(None, dt.date(2031, 5, 1)), [2031])


    def test_order_with_no_paid_mail_is_revenue_once(self) -> None:
        """Upwork names no credit and sends no paid mail: approved in December, paid out in January."""
        ledger = [row(1, 100, "2030-12-10", currency="USD")]
        stages = {"platform": "upwork", "currency": "USD", "stages": {"approved": "2030-12-10"}}
        old = fb.build({"year": 2030, "as_of": "2030-12-31", "closed": True, "ledger": ledger,
                        "orders": [order("U1", None, None, 1, "", **stages)]}, CONFIG)
        new = self.new_year(ledger=ledger, orders=[order("U1", None, "p1", 1, "", **stages)],
                            payouts=[{**self.PAYOUT, "platform": "upwork", "amount": 90, "currency": "USD"}])
        self.assertEqual([fb.income_statement(b, "USD")["income"] for b in (old, new)], [D("0"), D("100")])
        for books in (old, new):
            self.assertTrue(all(c["difference"] == 0 for c in fb.reconcile(books)), fb.reconcile(books))

    def test_a_repeated_sale_matched_to_last_years_row_is_reported(self) -> None:
        books = self.new_year(payouts=[{**self.PAYOUT, "platform": "upwork"}],
                              orders=[order("U2", None, "p1", 1, "", platform="upwork", stages={"approved": "2031-01-08"})])
        self.assertEqual(kinds(books), ["unbooked_income"])
        self.assertNotIn("3900", fb.balances(books, "THB"))

    def test_correction_of_a_sale_credited_last_year(self) -> None:
        ledger = [*self.LEDGER, row(2, -100, "2031-01-08", adjusts_revenue_id=1)]
        books = self.new_year(ledger=ledger, payouts=[{**self.PAYOUT, "amount": 891}],
                              orders=[order("A1", 900, "p1", 1, "2030-12-10", "2030-12-20")])
        accounts = fb.income_statement(books, "THB")["accounts"]
        self.assertEqual((accounts["4000"], accounts["5410"]), (D("-100"), D("-100")))  # price and commission, no support
        self.assertNotIn("4110", accounts)
        self.assertEqual(kinds(books), [])
        self.assertTrue(all(c["difference"] == 0 for c in fb.reconcile(books)), fb.reconcile(books))
        books = self.new_year(ledger=[row(1, 1000, "2030-12-10", "alpha fastwork"), ledger[1]], payouts=[], orders=[])
        self.assertEqual(kinds(books), ["old_correction"])

    def test_correction_of_a_price_the_mail_already_named(self) -> None:
        """Ledger 1,000, mail 900, credited 810: last year took 90 commission, so the correction changes no commission."""
        ledger = [*self.LEDGER, row(2, -100, "2031-01-08", adjusts_revenue_id=1)]
        priced = order("A1", 810, None, 1, "2030-12-10", "2030-12-20", gross=900)
        old = fb.build({"year": 2030, "as_of": "2030-12-31", "closed": True, "ledger": ledger, "orders": [priced]}, CONFIG)
        new = self.new_year(ledger=ledger, payouts=[], orders=[priced])
        self.assertEqual(kinds(old), ["gross_difference"])
        self.assertEqual(old.settled[0]["fee"], D("90"))
        self.assertIn("90 บาท (ราคายังไม่ตรงกัน 100 บาท)", report.render_tax_pack(old, CONFIG))
        self.assertEqual(kinds(new), [])
        self.assertNotIn("5410", fb.balances(new, "THB"))
        self.assertEqual(fb.income_statement(new, "THB")["income"], D("-100"))
        self.assertIn("แพลตฟอร์มยังไม่โอน", report.render_tax_pack(new, CONFIG))

    def test_credit_of_last_year_not_paid_out_yet_is_an_opening_balance(self) -> None:
        books = self.new_year(payouts=[], orders=[order("A1", 900, None, 1, "2030-12-10", "2030-12-28")])
        self.assertEqual(fb.balances(books, "THB")["1210"], D("900"))
        self.assertTrue(all(c["difference"] == 0 for c in fb.reconcile(books)), fb.reconcile(books))
        gone = order("A0", 500, "p0", None, "2030-11-10", "2030-11-20")
        gone["stages"]["payout"] = "2030-11-25"
        self.assertEqual(self.new_year(ledger=[], payouts=[], orders=[gone]).entries, [])

    def test_paid_last_year_with_no_ledger_row_is_not_last_years_income(self) -> None:
        books = self.new_year(ledger=[], orders=[order("A1", 800, "p1", None, "2030-12-20", "2031-01-05")])
        self.assertEqual(kinds(books), ["unbooked_income"])
        self.assertNotIn("3900", fb.balances(books, "THB"))


class NeverGuess(unittest.TestCase):
    def assert_reconciles(self, books: fb.Books) -> None:
        self.assertTrue(all(c["difference"] == 0 for c in fb.reconcile(books)), fb.reconcile(books))

    def test_paid_order_with_no_ledger_row_is_reported_before_it_is_approved(self) -> None:
        data = evidence()
        data["orders"].append(order("NEW", None, None, None, "2030-04-12", gross=1000))
        books = fb.build(data, CONFIG)
        self.assertEqual(kinds(books), ["unbooked_order"])
        self.assertEqual(-fb.balances(books, "THB")["2900"], D("1000"))
        self.assert_reconciles(books)

    def test_credit_with_no_ledger_row_and_no_payout_still_reconciles(self) -> None:
        data = evidence()
        data["orders"].append(order("NEW", 900, None, None, "2030-04-12", "2030-04-15"))
        books = fb.build(data, CONFIG)
        self.assertEqual(kinds(books), ["unbooked_income"])
        self.assert_reconciles(books)

    def test_wallet_mails_are_listed_and_never_posted(self) -> None:
        data = evidence()
        before = fb.balances(fb.build(data, CONFIG), "USD")
        for mail_id in ("w1", "w2"):
            data["payouts"].append({"mail_id": mail_id, "platform": "payoneer", "date": "2030-04-01", "amount": 90, "currency": "USD"})
        books = fb.build(data, CONFIG)
        self.assertEqual(kinds(books), ["wallet_mail", "wallet_mail"])
        self.assertEqual(fb.balances(books, "USD"), before)

    def test_payout_to_a_wallet_is_not_bank_money(self) -> None:
        data = evidence(exchanges=[])
        data["payouts"][2]["to_wallet"] = True
        books = fb.build(data, CONFIG)
        self.assertEqual(kinds(books), ["wallet_mail"])
        self.assertEqual((fb.balances(books, "USD").get("1100", D(0)), fb.balances(books, "USD")["1240"]), (D(0), D("90")))
        self.assert_reconciles(books)

    def test_a_payout_of_two_orders_is_split_by_price(self) -> None:
        data = evidence()
        data["ledger"].append(row(6, 200, "2030-03-02", "alpha work", currency="USD"))
        data["orders"][3]["gross"] = 100
        data["orders"].append(order("U2", None, "p3", 6, "2030-03-02", platform="upwork", currency="USD", gross=200))
        data["payouts"][2]["amount"] = 270
        books = fb.build(data, CONFIG)
        self.assertEqual(kinds(books), [])
        self.assertEqual({s["row"]: s["net"] for s in books.settled if s["currency"] == "USD"}, {5: D("90"), 6: D("180")})
        data["orders"][3]["gross"], data["orders"][3]["gross_guessed"] = 150, True  # an offer; the ledger has the price
        books = fb.build(data, CONFIG)
        self.assertEqual({s["row"]: s["net"] for s in books.settled if s["currency"] == "USD"}, {5: D("90"), 6: D("180")})
        self.assertEqual(fb.balances(books, "USD")["1220"], D("0"))
        self.assert_reconciles(books)

    def test_a_sale_refunded_later_keeps_its_share_of_the_payout(self) -> None:
        group = [order("U1", None, "p3", 5, "", gross=100), order("U2", None, "p3", 6, "", gross=200)]
        sold = {5: {"gross": D("0")}, 6: {"gross": D("200")}}
        self.assertEqual(list(fb._payout_shares(group, D("270"), sold).values()), [D("90"), D("180")])

    def test_platform_sale_with_no_mail_is_reported_and_does_not_block_the_rest(self) -> None:
        data = evidence()
        data["ledger"].append(row(6, 100, "2030-04-01", "alpha Stripe charge", currency="USD"))
        books = fb.build(data, CONFIG)
        self.assertEqual(kinds(books), ["no_platform_mail"])
        self.assert_reconciles(books)
        entry = {"id": "x", "date": "2030-04-03", "currency": "USD", "memo": "stripe payout", "source": "statement:1", "lines": [
            {"account": "1100", "debit": 100}, {"account": "1230", "credit": 100}]}
        books = fb.build(data, {**CONFIG, "entries": [entry]})
        self.assertEqual(kinds(books), [])
        self.assert_reconciles(books)

    def test_receipt_of_a_vendor_no_longer_in_the_config(self) -> None:
        books = fb.build(evidence(), {**CONFIG, "vendors": CONFIG["vendors"][1:]})
        self.assertEqual((kinds(books), len(books.excluded)), (["unknown_vendor"], 1))

    def test_unread_platform_mail_is_reported(self) -> None:
        gaps = [{"platform": "fastwork", "date": "2030-04-02", "subject": "made up"}]
        self.assertEqual(kinds(fb.build(evidence(parser_gaps=gaps), CONFIG)), ["unread_mail"])

    def test_a_cent_of_rounding_does_not_stop_the_build(self) -> None:
        data = evidence()
        data["payouts"][0]["amount"] = 1100.01  # no payout fee yet in January
        books = fb.build(data, CONFIG)
        self.assertEqual(kinds(books), [])
        self.assert_reconciles(books)

    def test_mail_price_that_differs_from_the_ledger_is_reported(self) -> None:
        data = evidence()
        data["orders"][1]["gross"] = 2040  # the ledger has 2,000, the platform credited 1,700
        books = fb.build(data, CONFIG)
        self.assertEqual(kinds(books), ["gross_difference"])
        self.assertEqual(fb.income_statement(books, "THB", business="beta")["accounts"]["5410"], D("340"))
        self.assertEqual(-fb.balances(books, "THB")["2900"], D("40"))
        self.assert_reconciles(books)
        data["orders"][1]["gross_guessed"] = True
        self.assertEqual(kinds(fb.build(data, CONFIG)), [])

    def test_contested_match_is_reported(self) -> None:
        data = evidence()
        data["orders"][1]["rivals"] = [3, 1]  # row 1 is another business
        self.assertEqual(kinds(fb.build(data, CONFIG)), ["contested_match"])
        data["orders"][1]["gross"] = 2000  # the mail names the price of row 3, and row 1 is 900
        self.assertEqual(kinds(fb.build(data, CONFIG)), [])
        data["ledger"].append(row(6, 2000, "2030-02-06", "beta work", received=0))
        data["orders"][1]["rivals"] = [3, 6]  # same business and price: either choice gives the same books
        self.assertNotIn("contested_match", kinds(fb.build(data, CONFIG)))

    def test_payout_that_skips_the_known_fee_is_not_matched(self) -> None:
        data = evidence()
        data["payouts"][1]["amount"] = 1700
        books = fb.build(data, CONFIG)
        self.assertEqual(kinds(books), ["payout_difference"])
        self.assertFalse(next(p for p in books.payouts if p["mail_id"] == "p2")["matched"])

    def test_income_without_a_ledger_row_goes_to_suspense(self) -> None:
        data = evidence()
        data["ledger"] = [r for r in data["ledger"] if r["id"] != 3]
        data["orders"][1]["ledger_row"] = None
        books = fb.build(data, CONFIG)
        self.assertEqual(kinds(books), ["unbooked_income"])
        self.assertEqual(-fb.balances(books, "THB")["2900"], D("1700"))
        self.assertEqual(fb.income_statement(books, "THB", business="beta")["income"], D("0"))

    def test_payout_that_does_not_add_up_is_reported(self) -> None:
        data = evidence()
        data["payouts"][1]["amount"] = 1500
        books = fb.build(data, CONFIG)
        self.assertEqual(kinds(books), ["payout_difference"])
        self.assertEqual(fb.balances(books, "THB")["2900"], D("200"))
        self.assertFalse(next(p for p in books.payouts if p["mail_id"] == "p2")["matched"])

    def test_payout_with_no_order_is_reported(self) -> None:
        data = evidence()
        data["payouts"].append({"mail_id": "p9", "platform": "fastwork", "date": "2030-04-01", "amount": 70, "currency": "THB"})
        self.assertEqual(kinds(fb.build(data, CONFIG)), ["unmatched_payout"])

    def test_unknown_work_and_unreadable_receipt_are_reported(self) -> None:
        data = evidence()
        data["ledger"].append(row(6, 40, "2030-04-01", "gamma"))
        data["receipts"].append({"mail_id": "r3", "date": "2030-04-02", "vendor": "cloud", "amount": None, "currency": None})
        self.assertEqual(kinds(fb.build(data, CONFIG)), ["receipt_without_amount", "unassigned_business"])

    def test_ledger_still_open_after_the_platform_paid(self) -> None:
        data = evidence()
        data["ledger"][2]["received"] = 0
        self.assertEqual(kinds(fb.build(data, CONFIG)), ["ledger_not_received"])

    def test_entries_must_balance_name_a_source_and_a_known_account(self) -> None:
        day = dt.date(2030, 1, 1)
        for source, lines in (("", [fb.Line("1100", debit=D(1)), fb.Line("4000", credit=D(1))]),
                              ("x", [fb.Line("1100", debit=D(2)), fb.Line("4000", credit=D(1))]),
                              ("x", [fb.Line("9999", debit=D(1)), fb.Line("4000", credit=D(1))])):
            with self.assertRaises(ValueError):
                fb.Entry("e", day, "THB", "", source, lines)

    def test_bad_config_stops_the_build(self) -> None:
        config = copy.deepcopy(CONFIG)
        config["vendors"][0]["account"] = "4000"
        config["business_rules"][0]["business"] = "nope"
        self.assertEqual(len(fb.check_config(config)), 2)
        with self.assertRaises(ValueError):
            fb.build(evidence(), config)

    def test_links_must_exist_in_their_registry(self) -> None:
        self.assertEqual(fb.check_links(CONFIG, streams={"alpha-stream"}, products={"alpha-product"}), [])
        self.assertEqual(len(fb.check_links(CONFIG, streams=set())), 1)


class Outlook(unittest.TestCase):
    def test_forecast_keeps_paid_money_and_the_assumption_apart(self) -> None:
        books = fb.build(evidence(), CONFIG)
        f = fb.forecast(books)
        self.assertEqual(f["repeat_per_month"], D("0"))  # nobody paid in each of the last three months
        self.assertEqual([h["uid"] for h in f["held"]], ["fastwork:A2"])
        self.assertLess(f["held"][0]["low"], f["held"][0]["high"])
        self.assertEqual(sum(m["held_high"] for m in f["months"]), f["held"][0]["high"])

    def test_costs_use_the_budget_line_then_the_average(self) -> None:
        books = fb.build(evidence(), CONFIG)
        self.assertEqual(report.monthly_costs(books, CONFIG), D("4.17") * 30)  # 12.50 over three months
        config = {**CONFIG, "budget": {"lines": [{"account": "5310", "currency": "USD", "monthly": 20}]}}
        self.assertEqual(report.monthly_costs(books, config), D("600"))

    def test_cell_rows_hold_costs_only(self) -> None:
        rows = fb.cell_rows(fb.build(evidence(), CONFIG))
        self.assertEqual({r["transaction_type"] for r in rows}, {"fee", "expense"})
        self.assertEqual(len({r["metadata"]["key"] for r in rows}), len(rows))
        self.assertTrue(all(r["metadata"]["documents"] for r in rows))


class Documents(unittest.TestCase):
    def test_documents_render_and_the_json_is_valid(self) -> None:
        documents = report.render_all(fb.build(evidence(), CONFIG), CONFIG)
        self.assertEqual(json.loads(documents["books-2030.json"])["schema"], "finance-books.v1")
        self.assertIn("2,900 บาท", documents["BOOKS-2030.md"])
        self.assertIn("ยังไม่ได้ยื่น", documents["TAX-PACK-2030.md"])
        self.assertEqual(len(documents["journal-2030.csv"].splitlines()) - 1,
                         sum(len(e.lines) for e in fb.build(evidence(), CONFIG).entries))

    def test_receipt_amounts(self) -> None:
        for text, expected in (
                ("Receipt $200.00 Subtotal $200.00 Unused time -$80.00 Total $120.00 Amount paid $120.00", ("120.00", "USD")),
                ("Invoice amount 0.99 USD Due date", ("0.99", "USD")), ("Subtotal: $9.00 Invoice Total: $9.63", ("9.63", "USD")),
                ("ยอดรวมย่อย: ฿100.00 ภาษี: ฿7.00 ยอดรวม: ฿1,107.00", ("1107.00", "THB")),
                ("Price : 249 THB", ("249.00", "THB")), ("Your receipt is attached", None),
                ("Amount paid €12,50", ("12.50", "EUR")), ("Amount paid €1.234,56", ("1234.56", "EUR")),
                ("Amount paid -$25.00", None), ("Refund Total $5.00 Amount paid -$25.00", None),
                ("Total $25.00 Amount paid -$25.00 Amount due $0.00", ("25.00", "USD")),
                ("Refund Total: $25.00 Amount paid: -$25.00", None), ("Refund Total $25.00", None),
                ("Amount paid €1\u202f234,56", ("1234.56", "EUR")), ("Amount paid €1 234,56", None),
                ("Subtotal: $100.00 Tax Total: $7.00 Invoice Total: $107.00", ("107.00", "USD")),
                ("TAX TOTAL USD 7.00 INVOICE TOTAL USD 107.00", ("107.00", "USD")),
                ("Amount paid: $20.00 Review your refund options", ("20.00", "USD")),
                ("Your refund is on its way. Amount paid: $20.00", None),
                ("Your payment was refunded. Amount paid: $20.00", None),
                ("Amount paid $20.00 123 Main Street", ("20.00", "USD"))):
            self.assertEqual(sync.receipt_amount(text), expected, text)
        self.assertEqual(sync.exchange_of("Amount you should receive: 2,790.00 THB"), ("2790.00", "THB"))

    def test_receipts_are_read_once_and_only_inside_the_year(self) -> None:
        class Gmail:
            subject = "Your receipt"

            def search(self, query, limit):
                return ["m1", "m2"]

            def message(self, message_id):
                day = {"m1": dt.datetime(2030, 3, 2, 5), "m2": dt.datetime(2029, 12, 30, 5)}[message_id]
                stamp = int(day.replace(tzinfo=dt.timezone.utc).timestamp() * 1000)
                import base64
                body = base64.urlsafe_b64encode(b"Amount paid $5.00").decode()
                return {"id": message_id, "internalDate": str(stamp), "payload": {
                    "mimeType": "text/plain", "headers": [{"name": "Subject", "value": self.subject}], "body": {"data": body}}}

        rows = sync.read_receipts(Gmail(), CONFIG["vendors"], dt.date(2030, 1, 1), dt.date(2030, 12, 31), 10)
        self.assertEqual(rows, [{"mail_id": "m1", "date": "2030-03-02", "vendor": "cloud", "amount": "5.00", "currency": "USD"}])
        Gmail.subject = "Refund receipt"
        rows = sync.read_receipts(Gmail(), CONFIG["vendors"], dt.date(2030, 1, 1), dt.date(2030, 12, 31), 10)
        self.assertEqual([r["amount"] for r in rows], [None])

    def test_order_rows_carry_the_matched_ledger_row(self) -> None:
        made = ims.Order(platform="fastwork", id="Z1", currency="THB")
        made.gross, made.net, made.stages = 100.0, 80.0, {"paid": dt.date(2030, 1, 2)}
        rows = sync.order_rows([made], {made.uid: ({"id": 7}, "key")})
        self.assertEqual((rows[0]["ledger_row"], rows[0]["net"]), (7, 80.0))

    def test_repeated_milestone_name_gives_two_orders(self) -> None:
        made = []
        for number in (2, 1):
            item = ims.Order(platform="upwork", id="12345-abc", currency="USD")
            item.add(ims.Event("upwork", "approved", dt.date(2030, number, 2), 100.0, "USD", mail_id=f"m{number}"))
            made.append(item)
        sync.distinct(made)
        self.assertEqual([o.id for o in made], ["12345-abc-m2", "12345-abc-m1"])
        ledger = {"id": 5, "amount": 100, "currency": "USD", "revenue_date": "2030-02-03", "idempotency_key":
                  "upwork-mail-v1:12345-abc", "source_name": "Upwork", "description": ""}
        matched = ims.match_ledger(made, [ledger])
        self.assertEqual([k for k in matched], ["upwork:12345-abc-m2"])  # the closest date, not the oldest order

    def test_payout_mail_that_names_a_wallet(self) -> None:
        bodies = {"bank": "Method: Local Bank Amount you should receive: 2,790.00 THB. Switch to Payoneer", "wallet": "Payment method: Payoneer "
                  "Amount you should receive: 90.00 USD"}
        events = [ims.Event("upwork", "payout", dt.date(2030, 1, 5), 90.0, "USD", net=True, mail_id=k) for k in bodies]

        class Gmail:
            def message(self, message_id):
                return message_id

        class Ledger:
            def revenue_all(self):
                return [], None

        with mock.patch.object(ims, "read_events", lambda *a: (events, [], {})), \
                mock.patch.object(ims, "message_text", bodies.get):
            data = sync.collect(Gmail(), Ledger(), {}, 2030, dt.date(2030, 2, 1))
        self.assertEqual({p["mail_id"]: p["to_wallet"] for p in data["payouts"]}, {"bank": False, "wallet": True})
        self.assertEqual([x["mail_id"] for x in data["exchanges"]], ["bank"])

    def test_only_open_orders_reach_back_further_than_the_context(self) -> None:
        def mail(stage, day, mail_id, amount=None, **more):
            return ims.Event("fastwork", stage, dt.date.fromisoformat(day), amount, "THB", mail_id=mail_id, **more)

        events = [mail("paid", "2029-08-01", "paid-done", 500.0, buyer="Ann"),
                  mail("approved", "2029-08-10", "ok-done", 400.0, ref="DONE01", buyer="Ann", net=True),
                  mail("paid", "2029-10-10", "paid-open", 1000.0, buyer="Bee"),
                  mail("approved", "2030-01-05", "ok-open", 900.0, ref="OPEN01", buyer="Bee", net=True)]
        kept = sync.near(events, dt.date(2029, 11, 17), dt.date(2030, 2, 1))
        self.assertEqual([e.mail_id for e in kept], ["paid-open", "ok-open"])
        waiting = ims.Event("upwork", "approved", dt.date(2029, 9, 5), 100.0, "USD", mail_id="waits", ref="123456", work="x")
        self.assertIn("waits", [e.mail_id for e in sync.near([*events, waiting], dt.date(2029, 11, 17), dt.date(2030, 2, 1))])
        waiting.amount = None
        landed = ims.Event("upwork", "payout", dt.date(2030, 1, 5), 90.0, "USD", net=True, mail_id="landed")
        kept_too = sync.near([*events, waiting, landed], dt.date(2029, 11, 17), dt.date(2030, 2, 1))
        self.assertIn("waits", [e.mail_id for e in kept_too])  # the only order this payout can be for
        self.assertNotIn("waits", [e.mail_id for e in sync.near([*events, waiting], dt.date(2029, 11, 17), dt.date(2030, 2, 1))])
        orders = ims.build_orders(kept, dt.date(2030, 2, 1))[0]
        self.assertEqual([(o.gross, o.net) for o in orders], [(1000.0, 900.0)])

    def test_contested_mark_reaches_the_evidence(self) -> None:
        made = ims.Order(platform="fastwork", id="Z1", currency="THB")
        made.gross, made.stages = 100.0, {"paid": dt.date(2030, 1, 2)}
        made.plausible_rows = {9, 7}
        self.assertEqual(sync.order_rows([made], {made.uid: ({"id": 7}, "amount (contested)")})[0]["rivals"], [7, 9])
        self.assertEqual(sync.order_rows([made], {made.uid: ({"id": 7}, "key")})[0]["rivals"], [])

    def test_a_search_that_may_be_cut_stops_the_run(self) -> None:
        with self.assertRaises(SystemExit):
            sync.whole(10, 10, "fastwork")
        sync.whole(9, 10, "fastwork")

    def test_tax_pack_counts_sales_no_mail_settles(self) -> None:
        data = evidence()
        data["ledger"].append(row(6, 500, "2030-04-01"))
        books = fb.build(data, CONFIG)
        pack = report.render_tax_pack(books, CONFIG)
        self.assertIn("crm-ledger:6", pack)
        self.assertEqual(fb.income_statement(books, "THB")["income"], D("3400"))
        self.assertIn("**3,400 บาท**", pack)

    def test_cash_flow_shows_money_leaving_the_bank(self) -> None:
        entry = {"id": "x", "date": "2030-04-03", "currency": "THB", "memo": "hosting", "source": "statement:1", "lines": [
            {"account": "5310", "debit": 77}, {"account": "1100", "credit": 77}]}
        books = fb.build(evidence(), {**CONFIG, "entries": [entry]})
        self.assertIn("| 2030-04 | 0 บาท | 77 บาท | 0 บาท |", report.render_summary(books, CONFIG))
        entry["lines"][0]["account"] = "1000"  # into the cash box: the money did not leave
        books = fb.build(evidence(), {**CONFIG, "entries": [entry]})
        self.assertNotIn("2030-04", [m for m, v in fb.cash_flow(books, "THB").items() if any(v.values())])

    def test_collect_reaches_back_for_a_payment_mail_and_survives_a_deleted_one(self) -> None:
        asked = {}

        def events(gmail, since, until, limit):
            asked["since"] = since
            return ([ims.Event("upwork", "payout", dt.date(2030, 1, 5), 90.0, "USD", net=True, mail_id="gone")],
                    [{"platform": "fastwork", "date": "2029-12-01"}, {"platform": "fastwork", "date": "2030-01-02"}], {})

        class Gmail:
            def message(self, message_id):
                raise urllib.error.HTTPError("x", 404, "gone", None, None)

        class Ledger:
            def revenue_all(self):
                return [], None

        with mock.patch.object(ims, "read_events", events):
            data = sync.collect(Gmail(), Ledger(), {}, 2030, dt.date(2030, 2, 1))
        self.assertLess(asked["since"], dt.date(2029, 7, 1))
        self.assertEqual((data["payouts"], len(data["parser_gaps"])), ([], 1))

    def test_local_files_are_private(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "a" / "b.md"
            sync.write_private(path, "x")
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            old = path.with_name("b.md.tmp")
            old.write_text("left behind")
            old.chmod(0o644)
            sync.write_private(path, "y")
            self.assertEqual((path.read_text(), stat.S_IMODE(os.stat(path).st_mode)), ("y", 0o600))

    def test_publish_writes_only_changes(self) -> None:
        class Store:
            def __init__(self):
                self.docs = {f"{sync.STORE_DIR}/2030/same.md": (b"same", 4)}
                self.puts = []

            def get(self, path):
                return self.docs.get(path)

            def put(self, path, data, if_version):
                self.puts.append((path, if_version))

        store = Store()
        sync.publish(store, {"same.md": "same", "new.md": "new"}, 2030)
        self.assertEqual(store.puts, [(f"{sync.STORE_DIR}/2030/new.md", 0)])

    def test_example_config_and_timer(self) -> None:
        import yaml
        folder = ROOT / "infra/templates/finance-books"
        example = yaml.safe_load((folder / "books.example.yaml").read_text(encoding="utf-8"))
        self.assertEqual(fb.check_config(example), [])
        service = (folder / "finance-books.service").read_text(encoding="utf-8")
        self.assertIn("finance_books_sync.py", service)
        self.assertIn("UMask=0077", service)
        self.assertIn("Persistent=true", (folder / "finance-books.timer").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
