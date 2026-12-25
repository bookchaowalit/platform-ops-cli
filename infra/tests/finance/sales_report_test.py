#!/usr/bin/env python3
"""Offline tests: sales_report counts enquiries, deals, quotes and money without naming a buyer.

Every buyer, order code and amount here is made up (this repository is public).
"""
from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "infra/scripts/sync"), str(ROOT / "infra/scripts/utils")]
import crm_ledger  # noqa: E402
import income_mail_sync as ims  # noqa: E402
import sales_report as sr  # noqa: E402

TODAY = dt.date(2030, 3, 31)
SINCE = dt.date(2030, 1, 1)
BOT, SEO = "Business AI Chatbot & Automation", "ทำ SEO และวิเคราะห์ข้อมูล Website"


def ordered(day: str, ref: str, buyer: str | None, work: str = BOT, mail: str = "1") -> ims.Event:
    return ims.Event("fastwork", "ordered", dt.date.fromisoformat(day), None, "THB", ref=ref, buyer=buyer, work=work,
                     mail_id=mail)


def paid(day: str, buyer: str, work: str = BOT, amount: float = 1234.0, mail: str = "2") -> ims.Event:
    return ims.Event("fastwork", "paid", dt.date.fromisoformat(day), amount, "THB", buyer=buyer, work=work, mail_id=mail)


def deal(number: int, stage: str, **extra: object) -> dict[str, object]:
    return {"id": number, "stage": stage, "currency": "THB", "deal_value": 1000.0, "probability": 10,
            "service_type": "SEO-1", "next_action": "x", "next_action_date": "2030-04-02"} | extra


class FunnelTest(unittest.TestCase):
    def report(self, *events: ims.Event) -> dict:
        return sr.funnel(sr.buyers_from(events, SINCE), TODAY)

    def test_a_payment_after_the_enquiry_is_a_win(self) -> None:
        f = self.report(ordered("2030-01-05", "AAAAA111", "buyer-one"), paid("2030-01-08", "buyer-one"),
                        ordered("2030-01-06", "AAAAA222", "buyer-two"))
        self.assertEqual((f["new_buyers"], f["won"], f["unpaid_closed"]), (2, 1, 1))
        self.assertEqual(f["win_rate"], {"part": 1, "whole": 2, "rate": 0.5, "small_sample": True})
        self.assertEqual(f["median_days_to_pay"], 3)

    def test_one_buyer_with_two_enquiries_counts_once(self) -> None:
        f = self.report(ordered("2030-01-05", "AAAAA111", "Buyer One"), ordered("2030-02-05", "AAAAA222", "buyer one"))
        self.assertEqual((f["enquiries"], f["buyers"]), (2, 1))

    def test_unreadable_buyers_are_not_merged(self) -> None:
        f = self.report(ordered("2030-01-05", "AAAAA111", None), ordered("2030-01-06", "AAAAA222", None))
        self.assertEqual(f["buyers"], 2)

    def test_a_recent_unpaid_enquiry_is_open_not_lost(self) -> None:
        f = self.report(ordered("2030-03-20", "AAAAA111", "buyer-one"))
        self.assertEqual((f["unpaid_closed"], f["win_rate"]["rate"]), (0, None))
        self.assertEqual(f["waiting"], [{"date": "2030-03-20", "ref": "AAAAA111", "kind": "AI chatbot / automation",
                                         "days": 11}])

    def test_the_last_open_day_still_counts_as_open(self) -> None:
        day = (TODAY - dt.timedelta(days=sr.OPEN_DAYS)).isoformat()
        self.assertEqual(len(self.report(ordered(day, "AAAAA111", "buyer-one"))["waiting"]), 1)

    def test_a_returning_buyer_stays_out_of_the_new_buyer_rate(self) -> None:
        f = self.report(paid("2029-12-20", "buyer-one"), ordered("2030-01-05", "AAAAA111", "buyer-one"),
                        paid("2030-01-06", "buyer-one"))
        self.assertEqual((f["buyers"], f["new_buyers"], f["won"]), (1, 0, 0))

    def test_names_that_differ_by_a_space_are_two_buyers(self) -> None:
        f = self.report(ordered("2030-03-20", "AAAAA111", "Studio One"), ordered("2030-03-20", "BBBBB222", "StudioOne"),
                        paid("2030-03-21", "studioone"))
        self.assertEqual((f["buyers"], f["won"], [w["ref"] for w in f["waiting"]]), (2, 1, ["AAAAA111"]))

    def test_a_returning_buyer_still_waits_for_an_answer(self) -> None:
        f = self.report(paid("2029-12-10", "buyer-one"), ordered("2030-03-20", "AAAAA111", "buyer-one"))
        self.assertEqual((f["new_buyers"], [w["ref"] for w in f["waiting"]]), (0, ["AAAAA111"]))
        again = self.report(ordered("2030-01-05", "AAAAA111", "buyer-one"), paid("2030-01-06", "buyer-one"),
                            ordered("2030-03-20", "BBBBB222", "buyer-one"))
        self.assertEqual((again["won"], [w["ref"] for w in again["waiting"]]), (1, ["BBBBB222"]))
        older = self.report(ordered("2030-03-10", "AAAAA111", "buyer-one", work="SEO Monthly Service"),
                            ordered("2030-03-20", "BBBBB222", "buyer-one"),
                            paid("2030-03-21", "buyer-one", work="SEO Monthly Service"))
        self.assertEqual([w["ref"] for w in older["waiting"]], ["BBBBB222"])

    def test_an_approved_order_without_its_payment_mail_was_bought(self) -> None:
        approved = ims.Event("fastwork", "approved", dt.date(2030, 1, 9), None, "THB", ref="AAAAA111", mail_id="3")
        f = self.report(ordered("2030-01-05", "AAAAA111", "buyer-one"), approved)
        self.assertEqual((f["won"], f["unpaid_closed"], f["waiting"], f["median_days_to_pay"]), (1, 0, [], None))
        both = self.report(ordered("2030-01-05", "AAAAA111", "buyer-one"), approved,
                           paid("2030-01-06", "buyer-one", work="SEO Monthly Service"))
        self.assertEqual([k["won_same_kind"] for k in both["kinds"].values()], [1])
        before = ims.Event("fastwork", "approved", dt.date(2029, 12, 9), None, "THB", ref="ZZZZZ999", buyer="buyer-one")
        self.assertEqual(self.report(before, ordered("2030-01-05", "AAAAA111", "buyer-one"), approved)["new_buyers"], 0)

    def test_which_later_mail_settles_an_enquiry(self) -> None:
        enquiry = ordered("2030-03-20", "BBBBB222", "buyer-one", work="Chatbot build")
        approved = ims.Event("fastwork", "approved", dt.date(2030, 3, 22), None, "THB", ref="BBBBB222", mail_id="3")
        other = ims.Event("fastwork", "approved", dt.date(2030, 3, 22), None, "THB", ref="AAAAA111", mail_id="3")
        for later, waits in ((paid("2030-03-21", "buyer-one", work="n8n audit"), ["BBBBB222"]), (other, ["BBBBB222"]),
                             (paid("2030-03-21", "buyer-one", work="chatbot  build"), []), (approved, []),
                             (ims.Event("fastwork", "paid", dt.date(2030, 3, 21), 1.0, "THB", buyer="buyer-one", mail_id="2"), [])):
            with self.subTest(later.stage, work=later.work):
                self.assertEqual([w["ref"] for w in self.report(enquiry, later)["waiting"]], waits)

    def test_two_unknown_kinds_of_work_are_not_the_same_work(self) -> None:
        f = self.report(ordered("2030-01-05", "AAAAA111", "buyer-one", work="made-up review"),
                        paid("2030-01-06", "buyer-one", work="made-up drawing"))
        self.assertEqual((f["won"], f["kinds"][sr.OTHER_WORK]["won_same_kind"]), (1, 0))

    def test_mails_of_one_day_are_told_apart_by_their_order(self) -> None:
        after = self.report(ordered("2030-01-05", "AAAAA111", "buyer-one", mail="1"), paid("2030-01-05", "buyer-one", mail="2"))
        before = self.report(ordered("2030-01-05", "AAAAA111", "buyer-one", mail="2"), paid("2030-01-05", "buyer-one", mail="1"))
        self.assertEqual((after["won"], before["won"], before["new_buyers"]), (1, 0, 0))

    def test_buying_another_kind_of_work_is_shown_apart(self) -> None:
        f = self.report(ordered("2030-01-05", "AAAAA111", "buyer-one", BOT), paid("2030-01-08", "buyer-one", SEO))
        kind = f["kinds"]["AI chatbot / automation"]
        self.assertEqual((kind["won_any"], kind["won_same_kind"]), (1, 0))

    def test_an_enquiry_before_the_period_is_left_out(self) -> None:
        self.assertEqual(self.report(ordered("2029-12-31", "AAAAA111", "buyer-one"))["enquiries"], 0)


class PipelineTest(unittest.TestCase):
    def test_open_value_overdue_and_missing_next_step(self) -> None:
        p = sr.pipeline([deal(1, "lead", next_action_date="2030-03-30"), deal(2, "proposal", probability=50),
                         deal(3, "lead", next_action=None, next_action_date=None, currency="USD", deal_value=100)],
                        TODAY, {})
        self.assertEqual((p["value"], p["weighted"]), ({"THB": 2000.0, "USD": 100.0}, {"THB": 600.0, "USD": 10.0}))
        self.assertEqual((p["overdue"], p["no_next_step"], p["stages"]), ([1], [3], {"lead": 2, "proposal": 1}))

    def test_our_own_rejections_do_not_lower_the_win_rate(self) -> None:
        deals = [deal(1, "closed_won", deal_value=6000), deal(2, "closed_lost"), deal(3, "closed_lost"), deal(4, "closed_lost")]
        p = sr.pipeline(deals, TODAY, {2: "price", 3: "not-fit", 4: None})
        self.assertEqual((p["won"], p["lost"], p["win_rate"]["rate"], p["average_won_thb"]), (1, 2, 0.3333, 6000.0))
        self.assertEqual(p["lost_reasons"], {"price": 1, "not-fit": 1, "not-recorded": 1})

    def test_only_deals_closed_in_the_period_count(self) -> None:
        deals = [deal(1, "lead", updated_at="2029-01-01"), deal(2, "closed_won", actual_close_date="2029-12-31"),
                 deal(3, "closed_lost", actual_close_date="2030-01-01"), deal(4, "closed_lost", updated_at="2030-02-01 10:00:00")]
        self.assertEqual([d["id"] for d in sr.in_period(deals, SINCE)], [1, 3, 4])

    def test_a_code_shaped_name_shows_its_line_only(self) -> None:
        self.assertEqual((sr.service_name("WEB-MADEUP-SHOP"), sr.service_name("WEB-1"), sr.service_name(None)),
                         (sr.line_of_code("WEB-1"), "WEB-1", sr.OTHER_LINE))

    def test_what_the_sources_hold_beyond_the_period_is_used(self) -> None:
        class Crm:
            def deals(self): return [deal(n, "closed_won", actual_close_date="2020-01-01") for n in range(sr.STAGE_CAP)]
            def quotes(self): return []
            def deal_activities(self, _): return []
            def revenue_all(self, since=None):
                rows = [{"id": 1, "source_name": "SEO Monthly Service", "amount": 1000, "revenue_date": "2029-12-01"},
                        {"id": 2, "source_name": "Refund", "amount": -400, "revenue_date": "2030-01-03",
                         "entry_type": "refund", "adjusts_revenue_id": 1}]
                return [r for r in rows if not since or r["revenue_date"] >= since], {}
        with mock.patch.object(sr.ims, "read_events", return_value=([], [], {})):
            report = sr.collect(Crm(), None, SINCE, TODAY)
        self.assertEqual((report["pipeline"]["won"], report["pipeline"]["full_stages"]), (0, ["closed_won"]))
        self.assertEqual([(m["kind"], m["sales"], m["amount"]) for m in report["money"]], [("SEO รายเดือน", 0, -400.0)])

    def test_free_text_fields_never_reach_the_page(self) -> None:
        p = sr.pipeline([deal(1, "lead", source="Referral from Somchai Madeup", service_type="Madeup Shop website"),
                         deal(2, "lead", source="store-check", service_type="SEO-1")], TODAY, {})
        self.assertEqual((p["sources"], p["services"]), ({sr.OTHER_LINE: 1, "store-check": 1}, {sr.OTHER_LINE: 1, "SEO-1": 1}))

    def test_the_newest_known_reason_wins(self) -> None:
        log = [{"activity_date": "2030-01-02", "outcome": "lost:price too high"},
               {"activity_date": "2030-01-03", "outcome": "LOST: timing"}, {"activity_date": "2030-01-04", "outcome": None}]
        self.assertEqual(sr.lost_reason(log), "timing")
        self.assertIsNone(sr.lost_reason([{"outcome": "lost:because"}]))
        same_day = [{"id": 2, "activity_date": "2030-01-02", "outcome": "lost:duplicate"},
                    {"id": 1, "activity_date": "2030-01-02", "outcome": "lost:price"}]
        self.assertEqual(sr.lost_reason(same_day), "duplicate")
        self.assertIsNone(sr.lost_reason([{"outcome": "we lost:price"}]))


class LineTest(unittest.TestCase):
    def test_a_line_joins_enquiries_deals_and_money(self) -> None:
        lines = {n["line"]: n for n in sr.by_line(
            {"SEO รายเดือน": {"buyers": 4, "won_same_kind": 1}, "ไม่รู้จัก": {"buyers": 2, "won_same_kind": 0}},
            [deal(1, "lead", service_type="SEO-2"), deal(2, "closed_won", service_type="seo-monthly-report"),
             deal(3, "closed_lost", service_type="BOT-1"), deal(4, "lead", service_type=None)],
            [{"kind": "SEO รายเดือน", "currency": "THB", "amount": 50.0}])}
        self.assertEqual(list(lines), ["SEO", "แชตบอตและอัตโนมัติ", sr.OTHER_LINE])
        self.assertEqual(lines["SEO"], {"line": "SEO", "enquired": 4, "bought_it": 1, "open": 1, "won": 1, "lost": 0,
                                        "value": {"THB": 1000.0}, "booked": {"THB": 50.0}})
        self.assertEqual((lines[sr.OTHER_LINE]["enquired"], lines[sr.OTHER_LINE]["open"]), (2, 1))

    def test_every_kind_the_ledger_knows_is_reached_by_one_line(self) -> None:
        kinds = [kind for _, _, names in sr.LINES for kind in names]
        codes = [code for _, names, _ in sr.LINES for code in names]
        self.assertEqual((len(kinds), len(codes)), (len(set(kinds)), len(set(codes))))
        self.assertEqual(sr.line_of_kind(ims.work_type("fastwork", SEO)[0]), "SEO")
        self.assertEqual(sr.line_of_kind(ims.work_type("fastwork", BOT)[0]), "แชตบอตและอัตโนมัติ")


class MoneyAndPageTest(unittest.TestCase):
    def test_corrections_change_the_sum_not_the_count(self) -> None:
        rows = [{"source_name": "SEO Monthly Service", "amount": 1000, "revenue_date": "2030-01-02", "currency": "THB"},
                {"source_name": "SEO Monthly Service", "amount": -100, "revenue_date": "2030-01-02", "currency": "THB",
                 "entry_type": "adjustment"},
                {"source_name": "SEO Monthly Service", "amount": 5, "revenue_date": "2029-12-31", "currency": "THB"}]
        self.assertEqual(sr.money(rows, SINCE, TODAY), [{"kind": "SEO รายเดือน", "currency": "THB", "sales": 1,
                                                  "amount": 900.0, "average": 900.0}])

    def test_a_correction_belongs_to_the_work_it_corrects(self) -> None:
        rows = [{"id": 1, "source_name": "SEO Monthly Service", "amount": 1000, "revenue_date": "2030-01-02", "currency": "THB"},
                {"id": 2, "source_name": "Refund", "amount": -400, "revenue_date": "2030-01-03", "currency": "THB",
                 "entry_type": "adjustment", "adjusts_revenue_id": 1}]
        self.assertEqual([(k["kind"], k["sales"], k["amount"]) for k in sr.money(rows, SINCE, TODAY)], [("SEO รายเดือน", 1, 600.0)])

    def test_a_code_and_a_name_of_the_same_work_share_a_row(self) -> None:
        rows = [{"id": n, "source_name": name, "amount": 1000, "revenue_date": "2030-01-02"}
                for n, name in enumerate(("SEO-MONTHLY", "SEO Monthly Service"), 1)]
        self.assertEqual([(m["kind"], m["sales"]) for m in sr.money(rows, SINCE, TODAY)], [("SEO รายเดือน", 2)])
        bots = [{"id": n, "source_name": "BOT-1", "description": text, "amount": 1000, "revenue_date": "2030-01-02"}
                for n, text in enumerate(("", "Business AI Chatbot"), 1)]
        self.assertEqual([m["sales"] for m in sr.money(bots, SINCE, TODAY)], [2])

    def test_website_care_is_not_a_one_page_website(self) -> None:
        self.assertEqual((sr.kind_of_code("CARE-1"), sr.kind_of_code("WEB-1"), sr.kind_of_code("PARTNER-8H")),
                         (sr.line_of_code("CARE-1"), "เว็บหน้าเดียว", sr.line_of_code("PARTNER-8H")))

    def test_a_sale_booked_under_its_offer_code_reaches_its_line(self) -> None:
        rows = sr.money([{"id": 1, "source_name": "aisec", "description": "review of n8n workflows",
                          "amount": 12000, "revenue_date": "2030-01-02"}], SINCE, TODAY)
        self.assertEqual([(line["line"], line["booked"]) for line in sr.by_line({}, [], rows)],
                         [(sr.line_of_code("AISEC"), {"THB": 12000.0})])

    def test_a_correction_of_a_correction_and_a_future_row(self) -> None:
        rows = [{"id": 1, "source_name": "SEO Monthly Service", "amount": 1000, "revenue_date": "2029-12-01"},
                {"id": 2, "source_name": "x", "amount": 50, "revenue_date": "2029-12-02",
                 "entry_type": "adjustment", "adjusts_revenue_id": 1},
                {"id": 3, "source_name": "y", "amount": -20, "revenue_date": "2030-01-03",
                 "entry_type": "adjustment", "adjusts_revenue_id": 2},
                {"id": 4, "source_name": "SEO Monthly Service", "amount": 7000, "revenue_date": "2030-04-02"}]
        self.assertEqual([(m["kind"], m["sales"], m["amount"]) for m in sr.money(rows, SINCE, TODAY)],
                         [("SEO รายเดือน", 0, -20.0)])

    def test_a_note_of_the_client_is_not_the_reason_of_the_deal(self) -> None:
        crm = mock.Mock()
        crm.deals.return_value = [deal(1, "closed_lost", actual_close_date="2030-02-01")]
        crm.quotes.return_value, crm.revenue_all.return_value = [], ([], {})
        crm.deal_activities.return_value = [
            {"id": 2, "deal_id": None, "activity_date": "2030-02-02", "outcome": "lost:duplicate"},
            {"id": 1, "deal_id": 1, "activity_date": "2030-02-01", "outcome": "lost:price"}]
        with mock.patch.object(sr.ims, "read_events", return_value=([], [], {})):
            self.assertEqual(sr.collect(crm, None, SINCE, TODAY)["pipeline"]["lost_reasons"], {"price": 1})

    def test_the_page_names_no_buyer_and_no_company(self) -> None:
        crm = mock.Mock()
        crm.deals.return_value = [deal(7, "closed_lost", title="Made-up Shop Ltd", client="Made-up Shop Ltd", actual_close_date="2030-03-01")]
        crm.deal_activities.return_value = [{"deal_id": 7, "outcome": "lost:price"}]
        crm.quotes.return_value = [{"status": "sent", "client_name": "Made-up Shop Ltd", "created_at": "2030-02-01"}]
        crm.revenue_all.return_value = ([], {})
        events = [ordered("2030-03-20", "AAAAA111", "secretbuyer")]
        with mock.patch.object(ims, "read_events", return_value=(events, [], {})) as read:
            report = sr.collect(crm, object(), SINCE, TODAY)
        self.assertEqual([s["platform"] for s in read.call_args.kwargs["sources"]], ["fastwork"])
        for text in (sr.render(report), json.dumps(report, ensure_ascii=False)):
            self.assertNotIn("secretbuyer", text)
            self.assertNotIn("Made-up", text)
        self.assertIn("AAAAA111", sr.render(report))
        self.assertIn("ราคา 1", sr.render(report))

    def test_the_page_keeps_its_created_date(self) -> None:
        self.assertIn("created: 2029-05-06\n", sr.page("x", b"---\ncreated: 2029-05-06\n---\n", TODAY))
        self.assertIn(f"created: {TODAY}\n", sr.page("x", None, TODAY))

    def test_an_empty_report_renders(self) -> None:
        report = {"since": "2030-01-01", "today": "2030-03-31", "mails_cut": False, "quotes_cut": False, "funnel": sr.funnel([], TODAY),
                  "pipeline": sr.pipeline([], TODAY, {}), "quotes": sr.quote_counts([]), "money": [],
                  "lines": sr.by_line({}, [], [])}
        self.assertIn("ยังไม่มีข้อมูล", sr.render(report))

    def test_help_runs_without_credentials(self) -> None:
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as stop:
            sr.main(["--help"])
        self.assertEqual(stop.exception.code, 0)


class CrmReadTest(unittest.TestCase):
    def test_crm_reads_use_the_crm_routes(self) -> None:
        crm = crm_ledger.CrmLedger("https://crm.example.test", "t" * 20)
        asked: list[tuple[str, str]] = []

        def answer(method: str, path: str, body: object = None, params: dict | None = None, *, root: str = "/ledger") -> dict:
            asked.append((method, root + path))
            stage = (params or {}).get("stage")
            return {"deals": [{"id": 1}] if stage == "lead" else [], "activities": [{"outcome": "x"}], "quotes": [{"id": 9}]}

        with mock.patch.object(crm, "_call", side_effect=answer):
            self.assertEqual(crm.deals(), [{"id": 1}])
            self.assertEqual(crm.deal_activities(4), [{"outcome": "x"}])
            self.assertEqual(crm.quotes(), [{"id": 9}])
        self.assertEqual({method for method, _ in asked}, {"GET"})
        self.assertEqual({path for _, path in asked}, {"", "/deals/4", "/quotes"})


if __name__ == "__main__":
    unittest.main()
