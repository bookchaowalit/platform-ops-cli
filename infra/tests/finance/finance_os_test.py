#!/usr/bin/env python3
"""Finance OS: the made-up companies against figures worked out by hand, each country's tax, and what must be refused."""

from __future__ import annotations

import contextlib
import copy
import datetime as dt
import importlib.util
import io
import json
import sys
import tempfile
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path

INFRA = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(INFRA / "scripts" / "utils"), str(INFRA / "scripts" / "sync")]

import finance_books  # noqa: E402
from finance_os import assets, chart, connect, documents, duedates, ledger, planning, reconcile, registers, status, tax  # noqa: E402

SPEC = importlib.util.spec_from_file_location("finance_os_cli", INFRA / "scripts" / "cli" / "finance-os-cli.py")
cli = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cli)
TODAY = dt.date(2026, 12, 31)


def refused(run, words: str) -> None:
    try:
        run()
    except ValueError as error:
        assert words in str(error), f"expected {words!r} in {error}"
        return
    raise AssertionError(f"not refused: {words}")


def test_chart() -> None:
    accounts = chart.load_chart()
    for code, (name, _, kind) in finance_books.CHART.items():
        assert code in accounts, f"the real books use {code}; the standard chart must have it"
        assert accounts[code].type == kind, f"{code} {name}: type changed"
    kinds = chart.business_types()["types"]
    used = {chart.load_yaml(p)["company"]["business_type"] for p in cli.scenarios().values()}
    assert used == set(kinds), f"business types with no made-up company: {set(kinds) - used}"
    tried = {chart.load_yaml(p)["company"]["country"] for p in cli.scenarios().values()}
    assert tried == set(tax.countries())
    assert "1470" in chart.chart_for("retail-ecommerce") and "1470" not in chart.chart_for("agency")
    refused(lambda: chart.chart_for("bank"), "unknown business type")
    bad = {"accounts": {"5999": {"name": "x", "th": "x", "type": "asset", "section": "current"}}}
    refused(lambda: chart.parse_chart(bad), "does not fit type")


def test_classification() -> None:
    cases = [("Claude Pro subscription", "out", "5320"), ("ค่าเช่าสำนักงาน", "out", "5200"), ("เงินประกันห้องเช่า", "out", "1600"),
             ("Railway hosting", "out", "5310"), ("เจ้าของถอนใช้ส่วนตัว", "out", "3200"), ("ค่าปรับ สรรพากร", "out", "5810"),
             ("Loan repayment principal", "out", "2300"), ("มัดจำงานเว็บ", "in", "2400"), ("รับเงินกู้", "in", "2300"),
             ("เจ้าของโอนเข้า", "in", "3000"), ("SEO service October", "in", "4000"), ("Annual plan", "in", "4020")]
    for text, direction, account in cases:
        assert chart.classify(text, direction)["account"] == account, (text, chart.classify(text, direction))
    unknown = chart.classify("zzz", "out")
    assert unknown["account"] == "2900" and unknown["review"], "a line nobody knows goes to suspense and to a person"
    assert chart.classify("MacBook Air", "out")["review"], "an asset or a cost: a person decides"


def test_companies() -> None:
    for name, path in cli.scenarios().items():
        built, result, scenario, problems = cli.run_scenario(path)
        assert not problems, problems
        assert len(result["checks"]) >= 9, name
        end = result["end"]
        built.close(end)
        sheet = ledger.balance_sheet(built.journal, end)
        assert not sheet["difference"] and not sheet["unclosed_profit"], f"{name}: the profit moves to retained earnings"
        assert ledger.income_statement(built.journal, result["start"], end)["before_tax"] == D(str(scenario["expected"]["before_tax"])), "a closed year still shows its profit"
        refused(lambda: built.on_capital({"kind": "capital", "id": "late", "amount": 1}, end), "closed period")
        assert not ledger.verify(built.journal.entries)


def test_a_wrong_figure_is_caught() -> None:
    scenario = chart.load_yaml(cli.scenarios()["th-online-shop"])
    built, result = cli.company.build(scenario)
    built.sales["TI-001"].open += 1
    built.stock.receive("A", 1, 100)
    failed = {c["name"] for c in built.checks(result["start"], result["end"]) if c["difference"]}
    assert failed == {"receivables = open invoices", "stock ledger 1470 = stock cards"}


def test_audit_trail() -> None:
    journal = ledger.Journal(chart.load_chart(), "THB")
    line = ledger.Line
    for number in (1, 2, 3):
        journal.post(f"e{number}", f"2026-01-0{number}", "sale", f"INV-{number}", [line("1100", debit=D(100)), line("4000", credit=D(100))])
    assert not ledger.verify(journal.entries)
    changed = [journal.entries[0], replace(journal.entries[1], memo="other"), journal.entries[2]]
    assert ledger.verify(changed) == ["e2: changed after posting"]
    assert ledger.verify([journal.entries[0], journal.entries[2]]) == ["e3: the entry before it was removed, moved or changed"]
    journal.reverse("e2", "2026-02-01", "wrong customer", maker="book")
    assert journal.balance("4000") == 200 and journal.entries[-1].reverses == "e2"
    refused(lambda: journal.reverse("e2", "2026-02-01", "again"), "already reversed")
    refused(lambda: journal.post("e9", "2026-02-01", "x", "x", [line("1100", debit=D(1))]), "differ")
    refused(lambda: journal.post("e9", "2026-02-01", "x", "", [line("1100", debit=D(1)), line("4000", credit=D(1))]), "source document")
    refused(lambda: journal.post("e1", "2026-02-01", "x", "x", [line("1100", debit=D(1)), line("4000", credit=D(1))]), "posted twice")
    refused(lambda: journal.post("e9", "2026-02-01", "x", "x", [line("1100", debit=D("0.001")), line("4000", credit=D("0.001"))]), "more decimals")
    refused(lambda: journal.post("e9", "2026-02-01", "x", "x", [line("9999", debit=D(1)), line("4000", credit=D(1))]), "not in this chart")
    journal.lock("2026-02-28")
    refused(lambda: journal.lock("2026-01-31"), "not opened again")


def test_company_and_personal_tax() -> None:
    def company(code: str, profit: int, **more) -> D:
        return tax.company_tax(tax.profile(code), profit, TODAY, **more)

    assert company("TH", 1_000_000, small=True) == 105_000 and company("TH", 4_000_000, small=True) == 605_000
    assert company("TH", 1_000_000, small=False) == 200_000 and company("TH", -5, small=True) == 0
    assert company("GB", 50_000) == 9_500 and company("GB", 100_000) == 22_750 and company("GB", 250_000) == 62_500
    assert company("SG", 300_000) == 33_575  # the example of partial exemption: 102,500 free
    assert company("JP", 10_000_000, small=True) == 1_664_000 and company("US", 100_000) == 21_000
    assert company("DE", 100_000, local_multiplier="4.10") == 30_175  # 15% + 5.5% of it + 14.35% trade tax
    refused(lambda: company("DE", 100_000), "local_multiplier")
    refused(lambda: tax.company_tax(tax.profile("TH"), 300_000, TODAY), "small_company")

    def person(code: str, income: int, day: dt.date = TODAY, **more) -> D:
        return tax.personal_tax(tax.profile(code), income, day, **more)

    for income, due in ((150_000, 0), (300_000, 7_500), (500_000, 27_500), (750_000, 65_000), (1_000_000, 115_000), (2_000_000, 365_000), (5_000_000, 1_265_000)):
        assert person("TH", income) == due, income
    assert person("TH", 0, gross=1_000_000) == 0, "0.5% is 5,000: waived"
    assert person("TH", 0, gross=1_200_000) == 6_000, "0.5% of the gross when it is more"
    assert person("GB", 50_270) == 7_540 and person("JP", 1_950_000) == 97_500 and person("SG", 80_000) == 3_350
    assert person("DE", 12_348) == 0 and person("DE", 69_878) == 18_213 and person("DE", 100_000) == 30_864
    assert person("US", 50_400) == 5_800 and person("US", 12_800, dt.date(2027, 5, 1)) == 1_280
    refused(lambda: person("GB", 120_000), "free amount shrinks")
    refused(lambda: person("DE", 50_000, dt.date(2027, 6, 1)), "no value for 2027-06-01")


def test_vat() -> None:
    assert tax.add_vat(100, "0.07", "THB") == (100, 7, 107)
    assert tax.take_vat(107, "0.07", "THB") == (100, 7, 107)
    assert tax.take_vat(1100, "0.10", "JPY") == (1000, 100, 1100)
    rate = {"TH": "0.07", "GB": "0.20", "DE": "0.19", "SG": "0.09", "JP": "0.10", "US": "0.0725"}
    for code, value in rate.items():
        assert tax.vat_rate(tax.profile(code), TODAY) == D(value), code
    assert tax.vat_rate(tax.profile("JP"), TODAY, "reduced") == D("0.08")
    refused(lambda: tax.vat_rate(tax.profile("JP"), "2027-04-01", "reduced"), "check the law")
    refused(lambda: tax.vat_rate(tax.profile("TH"), "2027-10-01"), "check the law")
    thai = tax.profile("TH")
    assert tax.registration_watch(thai, 1_800_000, TODAY)["state"] == "near", "the duty starts above the limit"
    assert tax.registration_watch(thai, 1_800_001, TODAY)["state"] == "over"
    assert tax.registration_watch(thai, 900_000, TODAY)["state"] == "below"
    assert tax.withholding(thai, "services", 10_000, TODAY, "THB") == 300
    assert tax.withholding(thai, "services", 999, TODAY, "THB") == 0 and tax.withholding(thai, "rent", 1_000, TODAY, "THB") == 50


def due_days(code: str, facts: dict, start: str, until: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for row in duedates.build(tax.profile(code), facts, start, until):
        out.setdefault(row["id"], []).append(str(row["due"]))
    return out


def test_due_dates() -> None:
    sole = due_days("TH", {"legal_form": "sole", "vat_registered": False, "employer": False, "withholds": False, "buys_foreign_services": True, "files_online": True}, "2026-09-01", "2027-10-31")
    assert sole["th-pnd90"] == ["2027-03-31"], "the online extension covers legal days to 31 January 2027 only"
    assert sole["th-pnd94"] == ["2026-10-08", "2027-09-30"]
    assert sole["th-pp36"][3:6] == ["2026-12-15", "2027-01-15", "2027-02-08"], "7 February 2027 is a Sunday"
    assert "th-pp30" not in sole and "th-pnd50" not in sole and sole["th-vat-registration"] == ["None"]
    firm = due_days("TH", {"legal_form": "company", "vat_registered": "2026-01-01", "employer": True, "withholds": True, "buys_foreign_services": False, "files_online": True}, "2027-01-01", "2027-12-31")
    assert firm["th-pp30"][:2] == ["2027-01-23", "2027-02-15"] and firm["th-pnd1k"] == ["2027-03-01"]
    assert firm["th-pnd50"] == ["2027-05-31"] and firm["th-pnd51"] == ["2027-08-31"], "the 150th day is a Sunday; the half year ends once"
    june = due_days("TH", {"legal_form": "company", "year_end": "06-30", "vat_registered": False, "employer": False, "withholds": False, "buys_foreign_services": False}, "2027-01-01", "2027-12-31")
    assert june["th-pnd51"] == ["2027-03-01"] and june["th-pnd50"] == ["2027-11-29"], june
    british = due_days("GB", {"legal_form": "company", "vat_registered": True}, "2027-01-01", "2027-12-31")
    assert british["gb-vat"] == ["2027-02-07", "2027-05-07", "2027-08-07", "2027-11-07"], "a VAT day does not move over a weekend"
    assert british["gb-corporation-tax"] == ["2027-10-01"] and british["gb-ct600"] == ["2027-12-31"]
    trader = due_days("GB", {"legal_form": "sole", "vat_registered": False, "mtd_income_tax": True}, "2026-07-01", "2027-07-31")
    assert trader["gb-mtd"] == ["2026-08-07", "2026-11-07", "2027-02-07", "2027-05-07"]
    assert trader["gb-self-assessment"] == ["2027-01-31"] and trader["gb-payment-on-account"] == ["2026-07-31", "2027-07-31"]
    german = due_days("DE", {"legal_form": "company", "vat_registered": True, "vat_period": "quarter", "trade_tax": True, "eu_oss": True}, "2027-01-01", "2027-12-31")
    assert german["de-annual"] == ["2027-08-02"] and german["eu-oss"][0] == "2027-01-31"
    assert german["de-trade-prepayment"] == ["2027-02-15", "2027-05-17", "2027-08-16", "2027-11-15"]
    american = due_days("US", {"legal_form": "sole", "vat_registered": True}, "2027-01-01", "2027-12-31")
    assert american["us-estimated-person"] == ["2027-01-15", "2027-04-15", "2027-06-15", "2027-09-15"] and american["us-ca-sales-tax"][0] == "2027-02-01"
    singapore = due_days("SG", {"legal_form": "company", "vat_registered": True}, "2027-01-01", "2027-12-31")
    assert singapore["sg-gst"][0] == "2027-01-31" and singapore["sg-form-c"] == ["2027-11-30"]
    japanese = due_days("JP", {"legal_form": "sole", "vat_registered": True}, "2027-01-01", "2027-12-31")
    assert japanese["jp-income-tax"] == ["2027-03-15"] and japanese["jp-consumption-person"] == ["2027-03-31"]
    asked = {r["id"]: r["applies"] for r in duedates.build(tax.profile("TH"), {"legal_form": "sole"}, "2027-01-01", "2027-02-28")}
    assert asked["th-pp30"] == "ask", "a fact nobody gave must not hide a duty"


def test_due_dates_that_a_review_found() -> None:
    thai = {"legal_form": "company", "employer": False, "withholds": False, "buys_foreign_services": False}
    paper = [r for r in duedates.build(tax.profile("TH"), {**thai, "vat_registered": True}, "2027-01-01", "2027-01-31") if r["id"] == "th-pp30"]
    assert [str(r["due"]) for r in paper] == ["2027-01-15"] and "2027-01-23" in paper[0]["note"], "the paper day unless it files online"
    march = due_days("TH", {**thai, "vat_registered": "2027-03-01"}, "2027-01-01", "2027-05-31")
    assert march["th-pp30"] == ["2027-04-15", "2027-05-17"], "no return for the months before it registered"
    odd = duedates.build(tax.profile("TH"), {**thai, "vat_registered": True, "year_end": "06-15"}, "2027-02-01", "2027-02-28")
    assert [str(r["period_end"]) for r in odd if r["id"] == "th-pp30"] == ["2027-01-31"], "a VAT month is a calendar month"
    june = {"legal_form": "company", "year_end": "06-30", "vat_registered": False}
    assert due_days("US", june, "2025-07-01", "2026-12-31")["us-1120"] == ["2025-09-15", "2026-09-15"]
    assert due_days("US", june, "2027-07-01", "2027-12-31")["us-1120"] == ["2027-10-15"]


def new_company(**facts) -> cli.company.Company:
    base = {"business_type": "freelance-service", "country": "TH", "legal_form": "company", "vat_registered": True}
    return cli.company.Company({**base, **facts}, tax.profile("TH"))


def test_vat_when_the_money_moves() -> None:
    sale = {"kind": "sale", "date": "2026-11-20", "doc": "S1", "party": "p", "currency": "USD", "rate": 35, "lines": [{"net": 1000}]}
    abroad = new_company().run([sale, {"kind": "receipt", "date": "2026-12-05", "doc": "S1", "amount": 535, "rate": 35}], "2026-12-31")
    assert abroad.journal.balance("2110") == 1225 and abroad.journal.balance("2100") == 1225, "half paid, half of the 2,450 is due"
    bill = {"kind": "purchase", "date": "2026-12-01", "doc": "B1", "party": "cloud", "foreign_service": True, "lines": [{"net": 10000, "account": "5310"}]}
    pay, remit = {"kind": "payment", "date": "2027-01-10", "doc": "B1"}, {"kind": "self_assessed_vat_paid", "date": "2027-02-05", "id": "P1"}
    unpaid = new_company().run([bill], "2026-12-31")
    assert unpaid.journal.balance("2130") == 0, "no payment, no PP.36"
    paid = new_company().run([bill, pay], "2027-01-31")
    assert paid.journal.balance("2130") == 700 and paid.journal.balance("1410") == 700 and paid.journal.balance("5310") == 10000
    done = new_company().run([bill, pay, remit], "2027-02-05")
    assert [done.journal.balance(a) for a in ("2130", "1410", "1400")] == [0, 0, 700]
    blocked = {**bill, "lines": [{"net": 10000, "account": "5310", "blocked": True}]}
    lost = new_company().run([blocked, pay, remit], "2027-02-05")
    assert [lost.journal.balance(a) for a in ("2130", "1410", "1400", "5310")] == [0, 0, 0, 10700], "blocked VAT is a cost"
    odd = new_company(year_end="06-15")
    odd.run([{"kind": "sale", "date": d, "doc": d, "party": "p", "paid": "bank", "lines": [{"net": 10000}]} for d in ("2026-11-10", "2026-11-25")], "2026-11-30")
    odd.settle_vat(dt.date(2026, 11, 30))
    assert [(str(r["period_end"]), r["output"]) for r in odd.vat_returns] == [("2026-11-30", 1400)]


def test_vat_corner_cases_from_the_review() -> None:
    sale = {"kind": "sale", "date": "2026-10-20", "doc": "S1", "party": "p", "lines": [{"net": 1070}]}
    paid = {"kind": "receipt", "date": "2026-11-20", "doc": "S1"}
    refused(lambda: new_company(vat_registered="2026-11-01").run([sale, paid], TODAY), "paid after it")
    free = {**sale, "lines": [{"net": 1070, "vat": "exempt"}]}
    assert new_company(vat_registered="2026-11-01").run([free, paid], TODAY).journal.balance("2100") == 0, "an exempt service stays exempt"
    bill = {"kind": "purchase", "party": "cloud", "foreign_service": True, "paid": "bank"}
    events = [{**bill, "date": "2026-09-05", "doc": "B1", "lines": [{"net": 1000, "account": "5310", "blocked": True}]},
              {**bill, "date": "2026-10-05", "doc": "B2", "lines": [{"net": 1000, "account": "5310"}]},
              {"kind": "self_assessed_vat_paid", "date": "2026-10-06", "id": "P", "amount": 70}]
    pooled = new_company().run(events, "2026-10-31")
    assert pooled.journal.balance("1400") == 0 and pooled.journal.balance("1410") == 70, "the blocked bill was the one paid"
    named = new_company().run([*events[:2], {**events[2], "for": "B2"}], "2026-10-31")
    assert named.journal.balance("1400") == 70 and named.journal.balance("1410") == 0, "the remittance names its bill"
    one = new_company().run([*events[:2], {"kind": "self_assessed_vat_paid", "date": "2026-10-06", "id": "P", "for": "B1"}], "2026-10-31")
    assert one.journal.balance("2130") == 70 and one.journal.balance("1400") == 0, "only the bill it names"
    refused(lambda: new_company(vat_registered=False).run([{**sale, "lines": [{"net": 1, "vat": "standrad"}]}], TODAY), "no VAT rate")
    refused(lambda: new_company().run([{"kind": "remit", "date": "2026-08-31", "id": "x", "what": "income-tax", "amount": 1}], TODAY), "income-tax-prepaid")
    wrong = {"kind": "self_assessed_vat_paid", "date": "2026-10-06", "id": "P", "for": "B9", "amount": 70}
    refused(lambda: new_company().run([*events[:2], wrong], "2026-10-31"), "no PP.36 is due")
    refused(lambda: new_company().run([*events[:2], {**wrong, "for": "B1", "amount": 140}], "2026-10-31"), "more than the 70")
    quiet = new_company(vat_registered=False).run([{**sale, "date": "2027-10-01", "lines": [{"net": 100}]}], "2027-10-31")
    assert quiet.journal.balance("4000") == 100, "no VAT to work out, so no rate is needed"
    old = new_company().run([{**bill, "paid": None, "date": "2025-09-30", "doc": "B0", "lines": [{"net": 1000, "account": "5310"}]},
                             {"kind": "payment", "date": "2025-10-01", "doc": "B0"}], "2025-10-31")
    assert old.journal.balance("2130") == 70
    unknown = [{**bill, "paid": None, "date": "2027-09-30", "doc": "B3", "lines": [{"net": 1000, "account": "5310"}]}, {"kind": "payment", "date": "2027-10-01", "doc": "B3"}]
    refused(lambda: new_company().run(unknown, "2027-12-31"), "check the law")
    dollars = {"kind": "sale", "date": "2026-11-20", "doc": "S2", "party": "p", "currency": "USD", "rate": 35, "lines": [{"net": 1000}]}
    settled = new_company().run([dollars, {"kind": "receipt", "date": "2026-12-05", "doc": "S2", "rate": 36, "withholding": "services"}], TODAY)
    got = {a: settled.journal.balance(a) for a in ("1100", "1200", "1300", "2100", "2110", "4120")}
    assert got == {"1100": 38520 - 1080, "1200": 0, "1300": 1080, "2100": 2520, "2110": 0, "4120": 1000}, got
    assert new_company().run([{**dollars, "paid": "bank"}], TODAY).journal.balance("1100") == 37450
    cut = new_company().run([dollars, {"kind": "credit_note", "date": "2026-12-01", "doc": "C1", "for": "S2", "net": 17500}], TODAY)
    cut.period_end(TODAY, closing_rates={"USD": 35})
    assert cut.journal.balance("1200") == 18725 and cut.sales["S2"].open_foreign == 535
    mixed = {"kind": "sale", "date": "2026-11-05", "doc": "S3", "party": "p", "lines": [{"net": 1000, "account": "4010"}, {"net": 1000, "account": "4000"}]}
    shop = cli.company.full_chart_company({"business_type": "retail-ecommerce", "country": "TH", "legal_form": "company", "vat_registered": True}, tax.profile("TH"))
    shop.run([mixed, {"kind": "receipt", "date": "2026-12-05", "doc": "S3"}], TODAY).period_end(TODAY)
    assert [r["sales"] for r in shop.vat_returns] == [1000, 1000] and [r["output"] for r in shop.vat_returns] == [70, 70]


def test_tax_estimate_corner_cases() -> None:
    company = cli.company.full_chart_company({"business_type": "agency", "country": "TH", "legal_form": "company", "small_company": False}, tax.profile("TH"))
    company.run([{"kind": "sale", "date": "2026-01-02", "doc": "S", "party": "p", "paid": "bank", "lines": [{"net": 1_000_000}]},
                 {"kind": "asset", "date": "2026-01-01", "id": "car", "class": "vehicle", "net": 2_000_000},
                 {"kind": "remit", "date": "2026-08-31", "id": "PND51", "what": "income-tax-prepaid", "amount": 25_000}], TODAY)
    company.period_end(TODAY)
    estimate = company.book_income_tax("2026-01-01", TODAY)
    # 1,000,000 less 400,000 in the books; the law counts 200,000 of it, so tax is 20% of 800,000
    assert estimate["taxable"] == 800_000 and estimate["tax"] == 160_000 and estimate["to_pay"] == 135_000
    assert company.journal.balance("2220") == 135_000
    company.run([{"kind": "remit", "date": "2027-05-20", "id": "PND51-27", "what": "income-tax-prepaid", "amount": 40_000},
                 {"kind": "remit", "date": "2027-05-31", "id": "PND50", "what": "income-tax", "amount": 135_000}], "2027-05-31")
    refused(lambda: company.run([{"kind": "remit", "date": "2027-05-10", "id": "more", "what": "income-tax", "amount": 140_000}], "2027-05-31"), "income-tax-prepaid")
    assert company.journal.balance("2220") == -40_000, "last year's tax is paid, this year's is ahead"
    car = company.fixed_assets["car"]
    assert company._over_tax_limit({**car, "disposed": dt.date(2026, 3, 31)}, dt.date(2026, 4, 1), TODAY) == 0
    assert company._over_tax_limit({**car, "residual": 1_100_000}, dt.date(2026, 1, 1), TODAY) == 180_000


def test_periods_and_facts() -> None:
    odd = duedates.period_ends("year", dt.date(2026, 1, 1), dt.date(2026, 12, 31), "03-30")
    assert odd == [dt.date(2026, 3, 30)]
    leap = duedates.period_ends("year", dt.date(2028, 1, 1), dt.date(2028, 12, 31), "02-28")
    assert leap == [dt.date(2028, 2, 29)]
    halves = due_days("TH", {"legal_form": "company", "year_end": "03-30", "vat_registered": False}, "2026-04-01", "2027-03-31")
    assert halves["th-pnd50"] == ["2026-08-27"] and len(halves["th-pnd51"]) == 1, halves
    joined = {"facts": {"legal_form": "company", "vat_registered": "2026-11-15"}}
    assert "th-vat-registration" not in [r["id"] for r in status.due_rows(tax.profile("TH"), joined, TODAY, "2027-03-01")]
    german = {"business_type": "agency", "country": "DE", "legal_form": "company", "vat_registered": True, "year_end": "02-28"}
    for more, ends in (({}, ["2026-03-31"]), ({"vat_period": "month"}, ["2026-02-28", "2026-03-31"])):
        firm = cli.company.Company({**german, **more}, tax.profile("DE"))
        firm.run([{"kind": "sale", "date": "2026-02-05", "doc": "S", "party": "p", "lines": [{"net": 100}]}], "2026-03-31")
        firm.settle_vat(dt.date(2026, 3, 31))
        assert [str(r["period_end"]) for r in firm.vat_returns] == ends


def test_a_refused_event_leaves_nothing() -> None:
    company = new_company()
    company.journal.lock("2026-12-31")
    sale = {"kind": "sale", "doc": "S1", "party": "p", "lines": [{"net": 120}]}
    refused(lambda: company.run([{**sale, "date": "2026-12-31"}], "2027-01-31"), "closed period")
    assert not company.sales and not company.journal.entries and not company.vat_lines
    company.run([{**sale, "date": "2027-01-02"}], "2027-01-31")
    assert company.sales["S1"].open == D("128.40")


def test_sold_asset_in_the_cash_flow() -> None:
    company = new_company(business_type="agency", vat_registered=False)
    company.run([{"kind": "asset", "date": "2026-01-01", "id": "pc", "class": "computer", "net": 300_000},
                 {"kind": "dispose", "date": "2026-12-31", "id": "pc", "net": 300_000}], TODAY)
    flow = ledger.cash_flow(company.journal, "2026-01-01", TODAY)
    assert company.journal.balance("4130") == 100_000 and flow["operating"] == 0 and flow["investing"] == 0 and not flow["difference"]


def test_assets_and_stock() -> None:
    laptop = {"id": "x", "cost": 36_000, "start": "2026-07-01", "life_years": 3}
    rows = assets.depreciation(laptop, "2030-12-31")
    assert [r["charge"] for r in rows][:2] == [D("6049.32"), D("12000.00")] and rows[-1]["closing"] == 0
    assert sum(r["charge"] for r in rows) == 36_000
    car = assets.depreciation({"cost": 1_500_000, "start": "2026-01-01", "rate": "0.20", "cost_limit": 1_000_000}, "2030-12-31")
    assert [r["charge"] for r in car] == [200_000] * 5, "the tax limit of a car in Thailand"
    falling = assets.depreciation({"cost": 1_000, "start": "2026-01-01", "method": "declining", "rate": "0.30"}, "2027-12-31")
    assert [r["charge"] for r in falling] == [300, 210]
    assert assets.depreciation({"cost": 1_200, "start": "2026-10-15", "life_years": 1, "prorate": "month"}, "2026-12-31")[0]["charge"] == 300
    sold = assets.depreciation({**laptop, "disposed": "2026-12-31"}, "2029-12-31")
    assert len(sold) == 1 and assets.disposal(36_000, "6049.32", 25_000) == D("-4950.68")
    refused(lambda: assets.depreciation({"cost": 1, "residual": 2, "start": "2026-01-01", "life_years": 1}, "2026-12-31"), "residual")
    fifo, average = cli.company.Stock("fifo"), cli.company.Stock("average")
    for stock in (fifo, average):
        stock.receive("A", 100, 1_000)
        stock.receive("A", 100, 1_400)
    assert fifo.issue("A", 150) == 1_700 and average.issue("A", 150) == 1_800
    assert fifo.value("A") == 700 and average.value("A") == 600
    refused(lambda: fifo.issue("A", 51), "only 50")
    refused(lambda: fifo.count("A", 60), "missing receipt")
    assert average.write_down("A", 10) == 100 and average.value("A") == 500 and average.write_down("A", 20) == 0
    refused(lambda: cli.company.Stock("lifo"), "fifo or average")


def test_disposal_in_the_books() -> None:
    company = cli.company.Company({"business_type": "agency", "country": "TH", "legal_form": "company", "vat_registered": True}, tax.profile("TH"))
    company.run([{"kind": "capital", "date": "2026-10-01", "amount": 100_000, "id": "c"},
                 {"kind": "asset", "date": "2026-10-01", "id": "pc", "class": "computer", "net": 36_500, "vat": "standard"},
                 {"kind": "dispose", "date": "2026-12-31", "id": "pc", "net": 30_000}], TODAY)
    company.period_end(TODAY)
    checks = [c for c in company.checks("2026-10-01", TODAY) if c["difference"]]
    # 36,500 / 3 x 92 / 365 = 3,066.67 worn off; 33,433.33 left; sold for 30,000
    assert not checks and company.journal.balance("5720") == D("3433.33") and company.journal.balance("1510") == 0


def test_registers() -> None:
    rows = [{"doc": "a", "party": "p", "due": "2026-12-31", "open": 1}, {"doc": "b", "party": "p", "due": "2026-12-01", "open": 2},
            {"doc": "c", "party": "q", "due": "2026-11-30", "open": 4}, {"doc": "d", "party": "q", "due": "2026-01-01", "open": 8}]
    aged = registers.aging(rows, TODAY)
    assert list(aged["totals"].values()) == [1, 2, 4, 0, 8] and aged["total"] == 15 and aged["rows"][0]["doc"] == "d"
    cost = registers.subscription_costs([
        {"name": "a", "billing_interval": "monthly", "amount": 10, "currency": "USD", "next_billing_date": "2026-01-31"},
        {"name": "b", "billing_interval": "yearly", "amount": 60, "currency": "USD", "next_billing_date": "2027-06-01"},
        {"name": "c", "billing_interval": "usage", "average_month": 5, "currency": "USD"},
        {"name": "old", "billing_interval": "monthly", "amount": 99, "currency": "USD", "status": "cancelled"}], TODAY)
    assert cost["month"] == {"USD": 20} and [r["name"] for r in cost["renewing"]] == ["a"]
    assert registers.next_billing("2026-01-31", "monthly", "2027-02-01") == dt.date(2027, 2, 28)
    good = {"id": "1", "title": "t", "party": "p", "type": "service", "start": "2026-01-01", "status": "active", "owner": "o", "document": "d", "signed_on": "2026-01-01"}
    contracts = [good, {**good, "id": "2", "end": "2026-12-01"}, {**good, "id": "3", "end": "2027-02-15", "auto_renew": True, "notice_days": 30},
                 {**good, "id": "4", "signed_on": None}, {**good, "id": "4", "status": "ended"}, {**good, "id": "5", "end": "2027-01-10", "auto_renew": True, "notice_days": 30}]
    assert [(c["id"], c["kind"]) for c in registers.check_contracts(contracts, TODAY)] == [("2", "ended"), ("3", "notice"), ("4", "unsigned"), ("4", "duplicate"), ("5", "renews")]
    papers = [{"id": "1", "kind": "invoice", "date": "2020-05-01", "title": "t", "location": "l"}, {"id": "2", "kind": "invoice", "date": "2020-05-01", "title": "t", "location": "l", "hold": "audit"},
              {"id": "3", "kind": "invoice", "date": "2021-05-01", "title": "t", "location": "l"}, {"id": "4", "kind": "", "date": "2026-05-01", "title": "t", "location": "l"}]
    assert [(p["id"], p["kind"]) for p in registers.check_documents(papers, TODAY, 5)] == [("1", "may-go"), ("2", "hold"), ("4", "missing")]
    german = tax.profile("DE")
    accounts = [{"id": k, "kind": k, "date": "2018-06-01", "title": "t", "location": "l"} for k in ("annual-accounts", "invoice")]
    assert [p["id"] for p in registers.check_documents(accounts, "2027-01-01", german["retention_years"], german["retention_by_kind"])] == ["invoice"]
    short = [{**accounts[0], "retention_years": "5"}]
    assert not registers.check_documents(short, "2027-01-01", german["retention_years"], german["retention_by_kind"]), "never shorter than the law"
    refused(lambda: status.rows_of("id,title\n1,a,b\n"), "line 2")
    assert status.rows_of("\ufeffid,title\n1,a\n") == [{"id": "1", "title": "a"}], "Excel puts a mark in front"


def test_bank_reconciliation() -> None:
    book = [{"id": "1", "date": "2026-12-01", "amount": 100, "ref": "INV-1"}, {"id": "2", "date": "2026-12-03", "amount": 50}, {"id": "3", "date": "2026-12-30", "amount": -20}]
    bank = [{"date": "2026-12-09", "amount": 100, "ref": "inv-1"}, {"date": "2026-12-04", "amount": 50}, {"date": "2026-12-31", "amount": -5, "text": "fee"}]
    found = reconcile.reconcile(book, bank, book_opening=0, book_closing=130, bank_opening=0, bank_closing=145, currency="THB")
    assert len(found["matched"]) == 2 and found["only_bank"][0]["text"] == "fee" and found["only_books"][0]["id"] == "3"
    assert not any(found["sums"].values()) and found["status"] == "open"
    twins = reconcile.reconcile([{"id": "1", "date": "2026-12-01", "amount": 5}, {"id": "2", "date": "2026-12-02", "amount": 5}], [{"date": "2026-12-02", "amount": 5}],
                                book_opening=0, book_closing=10, bank_opening=0, bank_closing=5, currency="THB")
    assert not twins["matched"] and twins["unsure"][0]["book"] == ["1", "2"], "two that fit are not guessed"
    assert reconcile.reconcile(book[:2], bank[:2], book_opening=0, book_closing=150, bank_opening=0, bank_closing=150, currency="THB")["status"] == "matched"
    wrong = reconcile.reconcile(book[:2], bank[:2], book_opening=0, book_closing=150, bank_opening=0, bank_closing=149, currency="THB")
    assert wrong["sums"]["statement adds up"] == 1 and wrong["status"] == "open"


def test_planning() -> None:
    accounts = chart.load_chart()
    rows = {r["account"]: r for r in planning.budget_check({"4000": 100, "5310": 100}, {"4000": 80, "5310": 105, "5320": 1}, accounts, "THB")}
    assert rows["4000"]["bad"] and not rows["5310"]["bad"] and rows["5320"]["bad"] and not rows["5320"]["planned"]
    plan = planning.forecast(100, [{"month": "1", "committed": 10, "likely": 100, "out": 80}, {"month": "2", "committed": 0, "likely": 0, "out": 50}], "THB", reserve=20)
    assert [r["cash"] for r in plan["committed only"]] == [30, -20] and plan["committed only"][1]["low"] and plan["expected"][1]["cash"] == 50
    assert planning.runway(100, 30) == D("3.3") and planning.runway(100, 30, 40) is None
    assert planning.break_even(1_000, 30, 20) == 100 and planning.break_even(1_001, 30, 20) == 101
    refused(lambda: planning.break_even(1, 5, 5), "loses money")


def test_documents() -> None:
    paper = {"vat_registered": True, "number": "TI-1", "date": "2026-12-01", "seller": "ร้านจำลอง", "seller_address": "1 ถนนสมมติ", "seller_tax_id": "0000000000000",
             "buyer": "ลูกค้าจำลอง", "buyer_address": "2 ถนนสมมติ", "lines": [{"text": "งาน | เว็บ", "qty": 3, "price": "33.33"}]}
    text = documents.render("tax-invoice", "th", paper)
    assert "ใบกำกับภาษี" in text and "99.99" in text and "| ภาษี 7% | 7.00 THB |" in text and "106.99" in text and "งาน \\| เว็บ" in text and "{{" not in text
    japan = documents.totals([{"price": 1000, "vat": "reduced"}, {"price": 2000}], tax.profile("JP"), TODAY, registered=True, currency="JPY")
    assert list(japan["net_by_rate"].values()) == [1000, 2000] and list(japan["tax_by_rate"].values()) == [80, 200]
    refused(lambda: documents.render("tax-invoice", "th", {**paper, "vat_registered": False}), "registered for VAT")
    refused(lambda: documents.render("tax-invoice", "th", {**paper, "buyer_address": ""}), "missing: buyer_address")
    refused(lambda: documents.render("tax-invoice", "en", paper, "GB"), "missing: supply_date")
    refused(lambda: documents.render("tax-invoice", "en", paper, "US"), "no federal tax invoice")
    refused(lambda: documents.render("withholding-certificate", "en", {}, "GB"), "only for TH")
    journal = {"number": "JV-1", "date": "2026-12-01", "reason": "x", "reference": "x", "prepared_by": "x", "approved_by": "x", "entries": [{"account": "1100", "debit": 1}]}
    refused(lambda: documents.render("journal-voucher", "en", journal), "differ")
    small = {**paper, "lines": [{"text": "a", "price": 10}], "vat_registered": False, "valid_until": "2027-01-01", "terms": "-"}
    assert "ภาษี 7%" not in documents.render("quotation", "th", small), "a business that is not registered shows no VAT"


def test_erp_backup() -> None:
    """The file was written by the ERP's own code from made-up data; the figures were worked out by hand."""
    backup = json.loads((chart.DATA / "scenarios" / "erp-backup.json").read_text(encoding="utf-8"))
    untouched = copy.deepcopy(backup)
    found = connect.erp_books(backup)
    assert backup == untouched, "the backup is read, never changed"
    assert not [c for c in found["checks"] if c["difference"]]
    got = {a.code: debit - credit for a, debit, credit in found["journal"].trial_balance()}
    want = {"1000": "428", "1100": "8634", "1200": "11770", "1300": "300", "1470": "2310", "2050": "-3300", "2100": "-812", "2110": "-700",
            "2200": "-20", "4000": "-20000", "4010": "-1600", "5010": "880", "5040": "2000", "5050": "110"}
    assert got == {k: D(v) for k, v in want.items()}, got
    assert sorted(r["open"] for r in found["receivables"]) == [1070, 10700] and len(found["withheld"]) == 2
    early = connect.erp_books(backup, "2026-12-09")
    assert not [c for c in early["checks"] if c["difference"]] and early["journal"].balance("1470") == 3300
    later = copy.deepcopy(backup)
    receipt = next(d for d in later["data"]["docs"] if d["number"] == "RC202612-0001")
    receipt.update(status="void", voidReason="wrong", updatedAt="2027-01-05T03:00:00.000Z")
    assert not [c for c in connect.erp_books(later, "2027-01-01")["checks"] if c["difference"]], "still paid on 1 January"
    assert not [c for c in connect.erp_books(later)["checks"] if c["difference"]], "open again after the void"
    both = copy.deepcopy(backup)
    invoice = next(d for d in both["data"]["docs"] if d["type"] == "invoice" and d["status"] == "issued" and not d["taxInvoice"]
                   and not any(x.get("productId") for x in d["lines"]) and not any(r.get("sourceId") == d["id"] for r in both["data"]["docs"]))
    before = connect.erp_books(both)["journal"].balance("2110")
    invoice["lines"] += [{**invoice["lines"][0], "productId": "goods"}]
    mixed = connect.erp_books(both)
    assert mixed["journal"].balance("2110") == before and not [c for c in mixed["checks"][:3] if c["difference"]], "only the service waits"
    new_year = copy.deepcopy(backup)
    sale = new_year["data"]["posSales"][0]
    new_year["data"]["posSales"] += [{**sale, "id": f"PS202701-000{n}", "date": "2027-01-05"} for n in (1, 3)]
    assert not [x for x in connect.erp_books(new_year, "2026-12-31")["to_do"] if "202701" in x]
    lost = copy.deepcopy(backup)
    lost["data"]["posSales"] = [s for s in lost["data"]["posSales"] if not s["id"].endswith("-0002")]
    assert any("-0002" in line for line in connect.erp_books(lost)["to_do"]), "a missing number is reported"
    broken = copy.deepcopy(backup)
    broken["data"]["balances"][0]["value"] += 100
    assert [c["name"] for c in connect.erp_books(broken)["checks"] if c["difference"]] == ["stock account = balances in the ERP"]
    refused(lambda: connect.erp_books({**backup, "version": 3}), "version 4")


BOOKS = {
    "schema": "finance-books.v1", "year": 2026, "as_of": "2026-12-20", "combined_thb": {"income": "1500000", "profit": "900000"},
    "statements": {"THB": {"by_business": {"web": {"income": "10", "profit": "8"}, "none": {"income": "0", "profit": "0"}}, "balance_sheet": {"balanced": True}}},
    "receivables": [{"ref": "x:1", "platform": "x", "paid": "2026-12-01", "gross": "700", "currency": "THB"}],
    "reconciliation": [{"name": "crm", "difference": "0.00"}], "exceptions": [], "review": [{}],
    "cell_rows": [{"transaction_type": "expense", "description": f"Host 2026-{m} (2 documents)", "currency": "USD", "category": "cloud", "amount": 10.1, "transaction_date": f"2026-{m}-05"} for m in ("10", "11")]
    + [{"transaction_type": "expense", "description": "Once", "currency": "USD", "category": "cloud", "amount": 5, "transaction_date": "2026-10-05"}]}


class FakeCell:
    """Only list exists: a call that writes would fail here."""
    def __init__(self, rows): self.rows = rows
    def list(self, plural): return self.rows


def test_registry_and_status() -> None:
    def open_store(cell: str) -> FakeCell:
        if cell == "tax":
            raise RuntimeError("tax API 503: authorization_unavailable")
        return FakeCell([] if cell == "budgets" else [{"id": 1}])

    cells = connect.read_cells(open_store)
    assert cells["tax"]["rows"] is None and "503" in cells["tax"]["error"] and cells["budgets"]["rows"] == [], "down and empty are not the same"
    with tempfile.TemporaryDirectory() as folder:
        root, out = Path(folder) / "store", Path(folder) / "out"
        own, books = root / cli.STORE_DIR, root / cli.BOOKS_DIR / "2026"
        own.mkdir(parents=True)
        books.mkdir(parents=True)
        profile = (chart.DATA / "profile.example.yaml").read_text(encoding="utf-8")
        (own / "profile.yaml").write_text(profile.replace("done: []", "done: [{id: th-pnd90, period_end: 2026-12-31, evidence: receipt}]"), encoding="utf-8")
        (own / "contracts.csv").write_text((chart.DATA / "registers" / "contracts.csv").read_text(encoding="utf-8"), encoding="utf-8")
        (books / "books-2026.json").write_text(json.dumps(BOOKS), encoding="utf-8")
        before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
        with contextlib.redirect_stdout(io.StringIO()):
            code = cli.main(["status", "--folder", str(root), "--out", str(out), "--no-cells", "--today", "2027-01-02"])
        assert code == 0 and before == {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}, "nothing it reads is changed"
        text, dues = (out / "STATUS.md").read_text(encoding="utf-8"), (out / "due-dates.csv").read_text(encoding="utf-8")
        assert "83.3%" in text and "เก่ากว่า 8 วัน" in text and "Host" in text and "Once" not in text and "CT-001" in text
        assert "th-pnd90,Personal income tax PND.90" in dues and ",done,receipt," in dues and (out / "STATUS.md").stat().st_mode & 0o077 == 0
    page = status.page(BOOKS, {"business_type": "agency", "facts": {}}, tax.profile("TH"), TODAY, cells=cells)
    assert "อ่านไม่ได้ (RuntimeError: tax API 503" in page and "| budgets | อ่านได้ 0 รายการ |" in page
    bare = {**BOOKS, "combined_thb": None}
    assert "เกณฑ์จดภาษี" not in status.page(bare, {"business_type": "agency", "facts": {}}, tax.profile("TH"), TODAY)
    assert connect.books_summary(BOOKS, tax.profile("GB"))["vat_watch"] is None, "baht is not compared with pounds"
    late = status.due_rows(tax.profile("TH"), {"facts": {"legal_form": "company", "vat_registered": True}}, "2027-02-16", "2027-03-01")
    assert ("th-pp30", "2027-02-15") in [(r["id"], str(r["due"])) for r in late], "a day that has passed stays in sight"
    refused(lambda: connect.books_summary({"schema": "x"}, tax.profile("TH")), "finance-books.v1")


def test_files_and_command() -> None:
    errors, _ = cli.data_problems(TODAY)
    assert not errors, errors
    _, later = cli.data_problems(dt.date(2027, 10, 1))
    assert any("TH VAT standard: ENDED" in w for w in later), "an old rate is pointed out"
    with contextlib.redirect_stdout(io.StringIO()) as out:
        assert cli.main(["check", "--today", str(TODAY)]) == 0, out.getvalue()
        assert cli.main(["demo", "gb-agency"]) == 0
        for name in ("receivables", "payables", "subscriptions", "contracts", "documents", "assets"):
            assert cli.main(["register", str(chart.DATA / "registers" / f"{name}.csv"), "--today", str(TODAY)]) == 0
    with contextlib.redirect_stderr(io.StringIO()):
        for wrong in (["demo", "nobody"], ["document", "nothing"], ["calendar", "XX"]):
            assert cli.main(wrong) == 2


def main() -> int:
    tests = [value for name, value in globals().items() if name.startswith("test_")]
    for test in tests:
        test()
        print(f"  ok {test.__name__}")
    print(f"finance_os_test: {len(tests)} tests passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
