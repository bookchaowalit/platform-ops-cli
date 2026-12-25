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
from decimal import Decimal
from pathlib import Path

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


class NeverGuess(unittest.TestCase):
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
                ("Price : 249 THB", ("249", "THB")), ("Your receipt is attached", None)):
            self.assertEqual(sync.receipt_amount(text), expected, text)
        self.assertEqual(sync.exchange_of("Amount you should receive: 2,790.00 THB"), ("2790.00", "THB"))

    def test_receipts_are_read_once_and_only_inside_the_year(self) -> None:
        class Gmail:
            def search(self, query, limit):
                return ["m1", "m2"]

            def message(self, message_id):
                day = {"m1": dt.datetime(2030, 3, 2, 5), "m2": dt.datetime(2029, 12, 30, 5)}[message_id]
                stamp = int(day.replace(tzinfo=dt.timezone.utc).timestamp() * 1000)
                import base64
                body = base64.urlsafe_b64encode(b"Amount paid $5.00").decode()
                return {"id": message_id, "internalDate": str(stamp), "payload": {
                    "mimeType": "text/plain", "headers": [{"name": "Subject", "value": "Your receipt"}], "body": {"data": body}}}

        rows = sync.read_receipts(Gmail(), CONFIG["vendors"], dt.date(2030, 1, 1), dt.date(2030, 12, 31), 10)
        self.assertEqual(rows, [{"mail_id": "m1", "date": "2030-03-02", "vendor": "cloud", "amount": "5.00", "currency": "USD"}])

    def test_order_rows_carry_the_matched_ledger_row(self) -> None:
        made = ims.Order(platform="fastwork", id="Z1", currency="THB")
        made.gross, made.net, made.stages = 100.0, 80.0, {"paid": dt.date(2030, 1, 2)}
        rows = sync.order_rows([made], {made.uid: ({"id": 7}, "key")})
        self.assertEqual((rows[0]["ledger_row"], rows[0]["net"]), (7, 80.0))

    def test_local_files_are_private(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "a" / "b.md"
            sync.write_private(path, "x")
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)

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
