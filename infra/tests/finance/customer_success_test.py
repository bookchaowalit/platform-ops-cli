#!/usr/bin/env python3
"""Offline tests: customer_success reads the register, ledger and tickets, and scores customers.

Every customer, amount and message here is made up (this repository is public).
"""
from __future__ import annotations

import atexit
import contextlib
import datetime as dt
import io
import json
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "infra/scripts/sync"), str(ROOT / "infra/scripts/utils")]
import customer_success as cs  # noqa: E402

NOW = dt.datetime(2030, 3, 6, 12, 0, tzinfo=cs.BANGKOK)  # a Wednesday
TODAY = NOW.date()
cs.STATE_FILE = Path(tempfile.mkdtemp(prefix="customer-success-")) / "state.json"  # never the real one
atexit.register(shutil.rmtree, cs.STATE_FILE.parent, ignore_errors=True)
EXAMPLE = ROOT / "infra/templates/customer-success/customer-register.example.yaml"


def register(*customers: str) -> dict:
    return cs.load_register("schema: customer-register.v1\ncustomers:\n" + "\n".join(customers))


SHOP = "- {id: demo-shop, crm_client: 101, status: active, cycle_months: 1, product: seo-monthly, line: freelance-seo}"
LEARNER = "- {id: demo-learner, match: [buyer learner], status: past, line: training}"


def row(number: int, day: str, amount: float, **extra) -> dict:
    return {"id": number, "revenue_date": day, "amount": amount, "currency": "THB", "entry_type": "revenue",
            "client_id": None, "idempotency_key": "", "description": "", "received": 1, **extra}


def task(number: int, tags: list[str], created: str, **extra) -> dict:
    return {"id": number, "external_id": f"SUP-20300304-{number:03d}", "tags": tags, "created_at": created, "status": "todo",
            "priority": 4, "notes": "", "started_at": None, "completed_at": None, **extra}


class Register(unittest.TestCase):
    def test_example_file_loads(self):
        data = cs.load_register(EXAMPLE.read_text(encoding="utf-8"))
        self.assertEqual([c["id"] for c in data["customers"]], ["demo-shop", "demo-learner"])
        self.assertIn(dt.date(2030, 1, 1), data["holidays"])

    def test_mistakes_stop_the_run(self):
        for bad in ("- {id: demo, status: actve}", "- {id: Demo Shop, status: active}", "- {id: demo, status: active, offr: sent}",
                    "- {id: demo, status: active, term_end: soon}", "- {id: demo, status: active, match: [ab]}",
                    "- {id: demo, status: active, ratings: [{date: 2030-01-01, stars: 9}]}",
                    "- {id: demo, status: active}\n- {id: demo, status: past}"):
            with self.subTest(bad), self.assertRaises(cs.RegisterError):
                register(bad)
        for bad in ("customers: []", "schema: customer-register.v1\ncustomers: []",
                    "schema: customer-register.v1\ncustomer:\n- {id: demo, status: active}"):
            with self.subTest(bad), self.assertRaises(cs.RegisterError):
                cs.load_register(bad)

    def test_an_id_of_digits_stays_text(self):
        self.assertEqual(register("- {id: 1234, status: active}")["customers"][0]["id"], "1234")


class Money(unittest.TestCase):
    def test_rows_go_to_the_right_customer_with_corrections(self):
        customers = register(SHOP, LEARNER)["customers"]
        rows = [row(1, "2030-02-01", 1000, client_id=101), row(2, "2030-02-02", 500, description="Fastwork BUYER Learner - course"),
                row(3, "2030-02-03", 70), row(4, "2030-02-01", -100, entry_type="adjustment", adjusts_revenue_id=1, client_id=101)]
        paid, orphans = cs.assign_payments(customers, rows)
        self.assertEqual([p["amount"] for p in paid["demo-shop"]], [900])
        self.assertEqual([p["id"] for p in paid["demo-learner"]], [2])
        self.assertEqual(orphans, [3])

    def test_a_row_two_customers_match_stays_unassigned(self):
        customers = register("- {id: one-shop, match: [shop], status: past}", "- {id: two-shop, match: [big shop], status: past}")["customers"]
        self.assertEqual(cs.assign_payments(customers, [row(1, "2030-02-01", 5, description="big shop")]), ({}, [1]))

    def test_refunds_and_disputes_count_against_the_payment(self):
        customers = register(SHOP)["customers"]
        rows = [row(1, "2030-02-01", 1000, client_id=101), row(2, "2030-02-02", -100, entry_type="adjustment", adjusts_revenue_id=1),
                row(3, "2030-02-03", -200, entry_type="refund", adjusts_revenue_id=2),  # a chain: refund of the corrected row
                row(4, "2030-02-04", 500, client_id=101), row(5, "2030-02-05", -500, entry_type="dispute", adjusts_revenue_id=4),
                row(6, "2030-02-05", -9, entry_type="refund")]
        paid, orphans = cs.assign_payments(customers, rows)
        self.assertEqual([(p["id"], p["amount"]) for p in paid["demo-shop"]], [(1, 700), (4, 0)])
        self.assertEqual(orphans, [6])

    def test_a_chargeback_with_its_fee_is_a_loss_and_no_purchase(self):
        rows = [row(1, "2030-02-01", 1000, client_id=101), row(2, "2030-02-05", -1000, entry_type="dispute", adjusts_revenue_id=1),
                row(3, "2030-02-05", -15, entry_type="dispute_fee", adjusts_revenue_id=1)]
        got = cs.build_report(register(SHOP), rows, [], NOW)["metrics"]
        self.assertEqual((got["income"], got["mrr"], got["buyers"]), (-15, 0, 0))

    def test_a_loss_elsewhere_never_lifts_a_share_over_the_whole(self):
        rows = [row(1, "2030-03-01", 100, client_id=101), row(2, "2030-02-01", 100, description="buyer learner"),
                row(3, "2030-02-05", -115, entry_type="dispute", adjusts_revenue_id=2)]
        got = cs.build_report(register(SHOP, LEARNER), rows, [], NOW)["metrics"]
        self.assertEqual((got["income"], got["recurring_share"], got["top_share"]), (85, 1, 1))

    def test_an_old_top_up_belongs_to_its_payment(self):
        rows = [row(1, "2030-03-01", 1000, client_id=101), row(2, "2030-03-02", 200, client_id=101, idempotency_key="fastwork-mail-v1:fix:1")]
        report = cs.build_report(register(SHOP), rows, [], NOW)
        self.assertEqual((report["metrics"]["mrr"], report["metrics"]["repeat"], report["lines"][0]["renewal"]),
                         (1200, 0, dt.date(2030, 4, 1)))

    def test_one_time_fees_alone_say_nothing_about_a_monthly_customer(self):
        shop = register("- {id: demo-shop, status: active, cycle_months: 1, one_off: [1, 2]}")["customers"][0]
        paid = [{"id": n, "date": TODAY, "amount": 5} for n in (1, 2)]
        self.assertIsNone(cs.health(shop, paid, [], TODAY)["parts"]["payment"])

    def test_a_row_of_another_crm_client_is_never_matched_by_text(self):
        customers = register("- {id: one-shop, match: [demo shop], status: past}")["customers"]
        self.assertEqual(cs.assign_payments(customers, [row(1, "2030-02-01", 5, client_id=202, description="demo shop")]), ({}, [1]))

    def test_a_one_time_fee_is_not_recurring(self):
        data = register("- {id: demo-shop, crm_client: 101, status: active, cycle_months: 1, one_off: [2]}")
        rows = [row(1, "2030-02-10", 1000, client_id=101), row(2, "2030-03-01", 5000, client_id=101)]
        report = cs.build_report(data, rows, [], NOW)
        self.assertEqual((report["metrics"]["mrr"], report["metrics"]["income"]), (1000, 6000))
        self.assertEqual(report["lines"][0]["renewal"], dt.date(2030, 3, 10))

    def test_renewal_is_the_term_or_one_cycle_after_the_last_payment(self):
        shop = register(SHOP)["customers"][0]
        paid = [{"id": 1, "date": dt.date(2030, 1, 31), "amount": 1}]
        self.assertEqual(cs.next_renewal(shop, paid), dt.date(2030, 2, 28))
        self.assertEqual(cs.next_renewal(shop | {"term_end": dt.date(2030, 6, 30)}, paid), dt.date(2030, 6, 30))
        self.assertIsNone(cs.next_renewal(shop | {"status": "past"}, paid))
        self.assertEqual(cs.add_months(dt.date(2030, 12, 15), 1), dt.date(2031, 1, 15))


class Tickets(unittest.TestCase):
    def test_business_hours_skip_nights_weekends_and_holidays(self):
        friday = dt.datetime(2030, 3, 1, 17, 0, tzinfo=cs.BANGKOK)
        monday = dt.datetime(2030, 3, 4, 11, 0, tzinfo=cs.BANGKOK)
        self.assertEqual(cs.business_hours(friday, monday), 2)
        self.assertEqual(cs.business_hours(friday, monday, {dt.date(2030, 3, 4)}), 1)
        self.assertEqual(cs.business_hours(monday, friday), 0)

    def test_sla_met_broken_and_not_judged_yet(self):
        # 03:00Z = 10:00 in Bangkok, Monday 4 March 2030.
        met = task(1, ["type:defect"], "2030-03-04T03:00:00Z", priority=2, status="done", started_at="2030-03-04T05:00:00Z",
                   completed_at="2030-03-06T04:00:00Z", notes="2030-03-04T16:00+07:00 resolved: fixed")
        got = cs.parse_ticket(met, NOW)
        self.assertTrue(got["first_ok"] and got["fix_ok"])
        late = cs.parse_ticket(met | {"started_at": "2030-03-04T09:00:00Z"}, NOW)
        self.assertFalse(late["first_ok"])
        silent = cs.parse_ticket(task(2, ["type:billing"], "2030-03-04T03:00:00Z", priority=1), NOW)
        self.assertEqual((silent["first_ok"], silent["fix_ok"]), (False, False))
        fresh = cs.parse_ticket(task(3, ["type:question"], "2030-03-06T04:30:00Z"), NOW)
        self.assertEqual((fresh["first_ok"], fresh["fix_ok"]), (None, None))

    def test_the_clock_starts_when_the_customer_wrote(self):
        t = task(1, ["type:defect"], "2030-03-06T04:00:00Z", priority=2, started_at="2030-03-06T04:05:00Z",
                 notes="2030-03-04T10:00+07:00 received via chat")
        self.assertFalse(cs.parse_ticket(t, NOW)["first_ok"])

    def test_dry_runs_spam_and_cancelled_do_not_count(self):
        for extra in ({"tags": ["dry-run"]}, {"tags": ["spam"]}, {"tags": [], "status": "cancelled"},
                      {"archived_at": "2030-03-05T00:00:00Z"}):
            self.assertIsNone(cs.parse_ticket(task(1, [], "2030-03-04T03:00:00Z") | extra, NOW))

    def test_feedback_needs_a_decision_after_two_customers_or_a_complaint(self):
        def voice(n, kind, who, theme, *more):
            return cs.parse_ticket(task(n, [f"type:{kind}", f"cust:{who}", "product:seo-monthly", f"theme:{theme}", *more],
                                        "2030-02-04T03:00:00Z"), NOW)
        groups = {g["theme"]: g for g in cs.feedback_groups([
            voice(1, "feature-request", "a", "csv"), voice(2, "feedback", "b", "csv"),
            voice(3, "feature-request", "a", "dark"), voice(4, "feature-request", "a", "dark"),
            voice(5, "complaint", "c", "keywords"), voice(6, "complaint", "c", "price", "roadmap:42")], TODAY)}
        self.assertEqual({k: g["needs_decision"] for k, g in groups.items()},
                         {"csv": True, "dark": False, "keywords": True, "price": False})
        self.assertTrue(groups["csv"]["late"])
        self.assertEqual(groups["price"]["decisions"], ["42"])


    def test_one_customer_under_two_names_counts_once(self):
        customers = register(SHOP)["customers"]
        said = [cs.parse_ticket(task(n, ["type:feedback", f"cust:{who}", "theme:csv"], "2030-02-04T03:00:00Z"), NOW)
                for n, who in ((1, "demo-shop"), (2, "crm-income:101"))]
        self.assertEqual(cs.feedback_groups(said, TODAY, customers)[0]["customers"], 1)

    def test_closing_without_an_answer_on_record_is_not_an_answer_in_time(self):
        quick = cs.parse_ticket(task(1, [], "2030-03-05T04:00:00Z", priority=1, status="done", completed_at="2030-03-05T05:00:00Z"), NOW)
        self.assertEqual((quick["first_ok"], quick["unanswered"]), (None, True))
        slow = cs.parse_ticket(task(2, [], "2030-03-04T04:00:00Z", priority=1, status="done", completed_at="2030-03-05T05:00:00Z"), NOW)
        self.assertIs(slow["first_ok"], False)


class Scores(unittest.TestCase):
    def shop(self, **extra):
        return register(SHOP)["customers"][0] | extra

    def test_no_data_is_never_a_good_score(self):
        got = cs.health(self.shop(), [], [], TODAY)
        self.assertEqual((got["score"], got["band"], got["coverage"]), (None, "unknown", 0))
        paid = [{"id": 1, "date": dt.date(2030, 3, 1), "amount": 1}]
        self.assertEqual(cs.health(self.shop(), paid, [], TODAY)["band"], "unknown")  # 30% known only

    def test_an_old_matter_says_nothing_about_support_now(self):
        old = cs.parse_ticket(task(1, ["type:feedback", "history"], "2030-03-04T03:00:00Z", status="done"), NOW)
        self.assertIsNone(cs.health(self.shop(), [], [old], TODAY)["parts"]["support"])

    def test_healthy_and_unhealthy(self):
        paid = [{"id": 1, "date": dt.date(2030, 3, 1), "amount": 1}]
        good = self.shop(ratings=[{"date": TODAY, "stars": 5.0}], results={"trend": "up", "as_of": TODAY, "note": ""},
                         last_contact=TODAY)
        self.assertEqual(cs.health(good, paid, [], TODAY)["band"], "green")
        bad = self.shop(ratings=[{"date": TODAY, "stars": 2.0}], results={"trend": "down", "as_of": TODAY, "note": ""},
                        last_contact=dt.date(2030, 1, 1))
        self.assertEqual(cs.health(bad, [{"id": 1, "date": dt.date(2030, 1, 1), "amount": 1}], [], TODAY)["band"], "red")

    def test_an_old_results_note_is_no_data(self):
        old = self.shop(results={"trend": "down", "as_of": dt.date(2030, 1, 1), "note": ""})
        self.assertIn("results", cs.health(old, [], [], TODAY)["missing"])
        self.assertEqual(cs.churn(old, [], [], None, TODAY), ("low", []))

    def test_churn_adds_up_and_says_why(self):
        c = self.shop(results={"trend": "down", "as_of": TODAY, "note": "rank 1 to 8"}, risks=[{"severity": "high", "note": "one site"}])
        level, why = cs.churn(c, [], [], TODAY + dt.timedelta(days=5), TODAY)
        self.assertEqual(level, "high")
        self.assertEqual(len(why), 3)
        self.assertEqual(cs.churn(self.shop(offer="sent"), [], [], TODAY + dt.timedelta(days=5), TODAY)[0], "low")
        self.assertEqual(cs.churn(self.shop(), [], [], TODAY - dt.timedelta(days=9), TODAY)[0], "medium")


class Store:
    def __init__(self, text: str | None):
        self.docs = {} if text is None else {cs.REGISTER_PATH: (text.encode(), 1)}

    def get(self, path):
        return self.docs.get(path)

    def put(self, path, content, *, if_version):
        self.docs[path] = (content, if_version + 1)
        return if_version + 1


class Ledger:
    def __init__(self, rows):
        self.rows = rows

    def revenue_all(self):
        if self.rows is None:
            raise OSError("down")
        return self.rows, {}


class Tasks:
    def __init__(self, items=()):
        self.items, self.written = list(items), []

    def list(self, **filters):
        assert filters == {"project": "support", "include_archived": True}
        return self.items

    def upsert_external(self, source, external_id, fields):
        self.written.append((source, external_id, fields))
        return "created", 7

    def find_external(self, source, external_id):
        return next((w for w in self.written if w[:2] == (source, external_id)), None)

    def complete(self, number):
        self.written.append(("complete", number))


class Commands(unittest.TestCase):
    TEXT = EXAMPLE.read_text(encoding="utf-8")
    ROWS = [row(1, "2030-01-05", 1000, client_id=101), row(2, "2030-02-05", 1000, client_id=101),
            row(3, "2029-11-20", 500, description="buyer learner"), row(4, "2030-02-01", 9)]

    def run_main(self, argv, **kw):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cs.main(argv, now=NOW, **kw)
        return code, out.getvalue(), err.getvalue()

    def test_report_publishes_the_page(self):
        store = Store(self.TEXT)
        code, out, _err = self.run_main(["report", "--publish"], store=store, ledger=Ledger(self.ROWS), tasks=Tasks())
        self.assertEqual(code, 0, out)
        page = store.docs[cs.STATUS_PATH][0].decode()
        for text in ("| รายได้ประจำต่อเดือน | 1,000 บาท |", "Demo Shop 80%", "| ลูกค้าที่ซื้อซ้ำ | 1 จาก 2 ราย |", "2030-03-31",
                     "รายรับแถว 4", "Demo Learner", "ตอบครั้งแรกทันเวลา (เป้า 95%) | ยังไม่มีข้อมูล"):
            self.assertIn(text, page)

    def test_a_customer_who_may_leave_is_never_green(self):
        data = register("- {id: demo-shop, crm_client: 101, status: active, cycle_months: 1, term_end: 2030-03-10, "
                        "ratings: [{date: 2030-03-01, stars: 5}], results: {trend: down, as_of: 2030-03-01}, "
                        "risks: [{severity: medium, note: one contact}]}",
                        "- {id: demo-lesson, match: [demo lesson], status: past}")
        report = cs.build_report(data, [row(1, "2030-03-01", 1000, client_id=101)], [], NOW)
        line = report["lines"][0]
        self.assertEqual((line["churn"], line["health"]["band"]), ("high", "yellow"))
        self.assertGreaterEqual(line["health"]["score"], 75)
        won_back = cs.render(report).split("## ลูกค้าเก่าที่ชวนกลับได้")[1].split("##")[0]
        self.assertNotIn("demo-lesson", won_back)  # no follow_up written: not someone to contact

    def test_little_known_is_not_reported_as_low_risk(self):
        report = cs.build_report(register("- {id: demo-shop, crm_client: 101, status: active}"),
                                 [row(1, "2030-03-01", 1000, client_id=101)], [], NOW)
        self.assertEqual(report["lines"][0]["health"]["band"], "unknown")
        line = next(x for x in cs.render(report).splitlines() if x.startswith("| demo-shop"))
        self.assertIn("ยังบอกไม่ได้", line)

    def test_a_source_that_fails_publishes_nothing(self):
        for text, rows in ((self.TEXT, None), (None, self.ROWS), ("schema: other", self.ROWS)):
            store = Store(text)
            code, _out, err = self.run_main(["report", "--publish"], store=store, ledger=Ledger(rows), tasks=Tasks())
            self.assertEqual(code, 2)
            self.assertIn("not written", err)
            self.assertNotIn(cs.STATUS_PATH, store.docs)

    def test_record_is_a_dry_run_until_yes(self):
        tasks = Tasks([{"external_id": "SUP-20300306-004"}])
        argv = ["record", "--type", "complaint", "--customer", "demo-shop", "--channel", "chat", "--title", "Keywords known",
                "--theme", "keyword-overlap", "--received", "2030-03-05T15:00"]
        self.assertEqual(self.run_main(argv, store=Store(self.TEXT), tasks=tasks)[0], 0)
        self.assertEqual(tasks.written, [])
        self.assertEqual(self.run_main([*argv, "--yes"], store=Store(self.TEXT), tasks=tasks)[0], 0)
        source, number, fields = tasks.written[0]
        self.assertEqual((source, number, fields["project"], fields["priority"]), ("support", "SUP-20300306-005", "support", 3))
        self.assertEqual(fields["tags"], ["line:freelance-seo", "type:complaint", "ch:chat", "cust:crm-income:101",
                                          "product:seo-monthly", "theme:keyword-overlap"])
        self.assertEqual(fields["notes"], "2030-03-05T15:00+07:00 received via chat")
        parsed = cs.parse_ticket(task(1, fields["tags"], "2030-03-06T04:00:00Z", notes=fields["notes"]), NOW)
        self.assertEqual(parsed["opened"].isoformat(), "2030-03-05T15:00:00+07:00")

    def test_an_old_matter_is_closed_and_left_out_of_the_sla(self):
        tasks = Tasks()
        self.assertEqual(self.run_main(["record", "--type", "complaint", "--customer", "demo-learner", "--channel", "platform",
                                        "--title", "Old review", "--received", "2029-01-05T15:00", "--theme", "scope",
                                        "--roadmap", "intake-check", "--history", "--yes"], store=Store(self.TEXT), tasks=tasks)[0], 0)
        self.assertEqual(tasks.written[1], ("complete", 7))
        fields = tasks.written[0][2]
        parsed = cs.parse_ticket(task(1, fields["tags"], "2030-03-06T04:00:00Z", notes=fields["notes"], status="done",
                                      completed_at="2030-03-06T04:00:00Z"), NOW)
        self.assertEqual((parsed["first_ok"], parsed["fix_ok"], parsed["roadmap"]), (None, None, "intake-check"))

    def test_record_refuses_an_unknown_customer(self):
        code, _out, err = self.run_main(["record", "--type", "feedback", "--customer", "nobody", "--channel", "chat",
                                         "--title", "x", "--yes"], store=Store(self.TEXT), tasks=Tasks())
        self.assertEqual(code, 2)
        self.assertIn("not in the register", err)

    def test_two_records_at_once_get_two_numbers(self):
        class Shared(Tasks):
            def list(self, **filters):
                found = [{"external_id": w[1]} for w in self.written if w[0] == "support"]
                time.sleep(0.05)  # long enough for the other writer to read the same list without the lock
                return found

        tasks = Shared()
        args = ["record", "--type", "feedback", "--customer", "demo-shop", "--channel", "chat", "--title", "x", "--yes"]
        workers = [threading.Thread(target=cs.main, args=(args,), kwargs={"store": Store(self.TEXT), "tasks": tasks, "now": NOW})
                   for _ in range(3)]
        with contextlib.redirect_stdout(io.StringIO()):
            for w in workers:
                w.start()
            for w in workers:
                w.join()
        self.assertEqual(sorted(w[1] for w in tasks.written), [f"SUP-20300306-00{n}" for n in (1, 2, 3)])

    def test_what_does_not_fit_in_one_alert_is_told_later(self):
        steps = [f"- {{id: demo-{n}, status: active, next_step: {{what: {'x' * 900}, due: 2030-03-01}}}}" for n in range(12)]
        report, sent = cs.build_report(register(*steps), [], [], NOW), []
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder) / "state.json"
            for _day in range(3):
                cs.send_alert(report, state_file=state, queue=lambda f: (sent.append(f["message"]), ("created", {}))[1])
                report["today"] += dt.timedelta(days=1)
        self.assertTrue(all(len(m) <= cs.MESSAGE_LIMIT for m in sent))
        self.assertEqual([sum(f"demo-{n}:" in m for m in sent) for n in range(12)], [1] * 12)

    def test_an_alert_queued_before_a_crash_does_not_hide_a_new_one(self):
        report = cs.build_report(register("- {id: demo, status: active, next_step: {what: call, due: 2030-03-01}}"), [], [], NOW)
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder) / "state.json"
            cs.send_alert(report, state_file=state, queue=lambda _f: ("existing", {}))
            report["today"] += dt.timedelta(days=1)
            self.assertIn("created", cs.send_alert(report, state_file=state, queue=lambda _f: ("created", {})))

    def test_the_owner_is_told_once(self):
        data = cs.load_register(self.TEXT)
        sent = []

        def queue(fields):
            sent.append(fields)
            return "created", {}

        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder) / "state.json"
            late = NOW + dt.timedelta(days=20)
            report = cs.build_report(data, self.ROWS, [], late)
            self.assertIn("renewal:demo-shop:2030-03-31", cs.alert_items(report))
            self.assertIn("created", cs.send_alert(report, state_file=state, queue=queue))
            self.assertEqual(cs.send_alert(report, state_file=state, queue=queue), "nothing new")
            self.assertEqual(len(sent), 1)
            self.assertIn("ยังไม่ได้ส่งอะไรถึงลูกค้า", sent[0]["message"])
            self.assertEqual(json.loads(state.read_text())["last_alert"], late.date().isoformat())


if __name__ == "__main__":
    unittest.main()
