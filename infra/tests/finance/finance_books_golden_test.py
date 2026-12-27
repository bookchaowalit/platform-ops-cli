#!/usr/bin/env python3
"""Golden test: finance_books.build gives the same books for 700 generated scenarios.

Every figure, name and date is made up by a seeded generator (this repository is public). Each scenario is
serialised in full (entries, lines, exceptions and every list, in order, with the exact decimal text) and hashed;
the hashes were recorded from the code before ``build`` was split into steps. A scenario where ``build`` raises
is recorded by the exception type and message. Re-record only on purpose:
``GOLDEN_RECORD=1 python3 infra/tests/finance/finance_books_golden_test.py``.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import random
import sys
import unittest
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "infra/scripts/utils")]
import finance_books as fb  # noqa: E402

FIXTURE = Path(__file__).with_name("finance_books_golden.json")
SCENARIOS = 700
PLATFORMS = ["fastwork", "fastwork", "upwork", "stripe", "other", "payoneer"]
NAMES = ["alpha work", "beta work", "alpha fastwork", "beta upwork", "gamma stuff", "stripe alpha", "zzz"]


def _date(rng: random.Random, lo: str = "2029-11-20", hi: str = "2031-01-10") -> str:
    a, b = dt.date.fromisoformat(lo), dt.date.fromisoformat(hi)
    return (a + dt.timedelta(days=rng.randrange((b - a).days + 1))).isoformat()


def make_config(rng: random.Random) -> dict:
    config: dict = {
        "businesses": [{"id": "alpha"}, {"id": "beta"}],
        "cost_centres": [{"id": "alpha", "business": "alpha"}, {"id": "beta", "business": "beta"}, {"id": "tools"}],
        "business_rules": [{"match": "^alpha", "business": "alpha"}, {"match": "^beta", "business": "beta"},
                           {"match": "stripe", "business": "beta"}],
        "vendors": [{"id": "cloud", "name": "Cloud", "account": "5310", "cost_centre": "tools", "treatment": "business"},
                    {"id": "ai", "account": "5320", "treatment": "business"},
                    {"id": "maybe", "treatment": "review"}, {"id": "mine", "treatment": "personal"}],
        "excluded_mails": [{"mail": "r1", "reason": "same bill"}, {"mail": "r4"}],
    }
    if rng.random() < 0.7:
        config["payout_fees"] = {"fastwork": {"rate": rng.choice([0.01, 0.02, "0.015"]), "cap": rng.choice([20, 50, "30.5"]),
                                              "from": rng.choice(["2030-01-01", "2030-03-01", "2030-06-01"])}}
    if rng.random() < 0.5:
        config["opening_orders"] = [{"order": rng.choice(["R0", "R1", "fastwork:U2"]), "source": rng.choice(["note-1", None])}]
    if rng.random() < 0.5:
        lines = [{"account": "1210", "debit": 100}, {"account": "3000", "credit": 100, "business": "alpha"}]
        config["entries"] = [{"id": "m1", "date": _date(rng, "2030-01-01", "2030-12-31"), "currency": rng.choice(["THB", "USD"]),
                              "memo": "made up", "source": "owner:made-up", "lines": lines}]
        if rng.random() < 0.3:
            config["entries"].append({"id": "m2", "date": _date(rng, "2030-01-01", "2030-12-31"), "currency": "THB",
                                      "memo": "made up", "source": "owner:made-up",
                                      "lines": [{"account": "1240", "debit": "40.5", "cost_centre": "tools"},
                                                {"account": "4100", "credit": "40.5"}]})
    return config


def make_evidence(rng: random.Random) -> dict:
    year = rng.choice([2030, 2030, 2030, 2031])
    as_of = rng.choice([_date(rng, f"{year}-02-01", f"{year}-12-31"), f"{year}-12-31", f"{year}-04-20"])
    data: dict = {"year": year, "as_of": as_of}
    if rng.random() < 0.25:
        data["closed"] = True
    rows = []
    for i in range(1, rng.randrange(2, 13)):
        rows.append({"id": i, "source_name": rng.choice(NAMES), "description": rng.choice(["", "fastwork", "x"]),
                     "notes": rng.choice(["", "", "upwork job", None]), "client_id": rng.randrange(1, 4),
                     "amount": rng.choice([100, 250, 500, 1000, 1200.5, 2000, "333.335", -50, -100, 0, 90, None]),
                     "currency": rng.choice(["THB", "THB", "THB", "USD", None]),
                     "revenue_date": _date(rng, f"{year - 1}-11-20", f"{year}-12-31"),
                     "received": rng.choice([1, 1, 0]),
                     "adjusts_revenue_id": None})
        if i > 1 and rng.random() < 0.25:
            rows[-1]["adjusts_revenue_id"] = rng.randrange(1, i + 1)
    data["ledger"] = rows
    # Payouts first, so that orders can name one.
    payouts = []
    for j in range(1, rng.randrange(1, 5)):
        payouts.append({"mail_id": f"p{j}", "platform": rng.choice(PLATFORMS),
                        "date": _date(rng, f"{year - 1}-12-01", f"{year}-12-31"),
                        "amount": 0, "currency": rng.choice(["THB", "THB", "USD"]),
                        **({"to_wallet": True} if rng.random() < 0.15 else {})})
    orders = []
    for k in range(rng.randrange(0, 11)):
        stages = {}
        for stage in ("paid", "sale", "approved", "payout"):
            if rng.random() < (0.9 if stage == "paid" else 0.4):
                stages[stage] = _date(rng, f"{year - 1}-11-25", f"{year}-12-31")
        rival_ids = [rng.randrange(1, len(rows) + 1) for _ in range(rng.randrange(0, 3))] if rows else []
        orders.append({"uid": f"{rng.choice(PLATFORMS[:4])}:O{k}", "ref": rng.choice([f"O{k}", "R0", "R1", "U2", None]),
                       "platform": rng.choice(PLATFORMS), "work": rng.choice(NAMES + [None, ""]),
                       "gross": rng.choice([None, None, 1000, 500, 2000, 100, "250.50"]),
                       "gross_guessed": rng.random() < 0.2,
                       "net": rng.choice([None, 800, 950, 400, 1700, 90, "199.99", 0]),
                       "currency": rng.choice(["THB", "THB", "USD"]), "stages": stages,
                       "payout_id": rng.choice([None] + [p["mail_id"] for p in payouts] * 2 + ["p99"]),
                       "approved_mail": rng.choice([None, f"a{k}"]), "money_mail": rng.choice([None, f"m{k}"]),
                       "ledger_row": rng.choice([None] + list(range(1, len(rows) + 1)) * 2) if rows else None,
                       "rivals": rival_ids})
    for p in payouts:
        covered = [o for o in orders if o["payout_id"] == p["mail_id"] and o["net"] is not None]
        total = sum((Decimal(str(o["net"])) for o in covered), Decimal(0))
        mode = rng.random()
        if covered and mode < 0.5:
            p["amount"] = str(total - Decimal(str(rng.choice([0, 0, 0, 10, 17, 30]))))
        elif mode < 0.8:
            p["amount"] = rng.choice([1000, 90, 2500, "123.45", 800])
        else:
            p["amount"] = str(total + Decimal("0.01"))
    data["payouts"] = payouts
    data["orders"] = orders
    data["exchanges"] = [{"mail_id": p["mail_id"], "to_amount": rng.choice(["2790.00", "100", 3000]),
                          "to_currency": rng.choice(["THB", "THB", "USD"])}
                         for p in payouts if rng.random() < 0.3]
    receipts = []
    for r in range(rng.randrange(0, 7)):
        receipts.append({"mail_id": rng.choice([f"r{r}", f"r{r}", "r1"]),
                         "date": _date(rng, f"{year - 1}-12-15", f"{year}-12-31"),
                         "vendor": rng.choice(["cloud", "cloud", "ai", "maybe", "mine", "nobody"]),
                         "amount": rng.choice([None, "12.50", 9, -3, 0, "0.00", 4000]),
                         "currency": rng.choice(["USD", "THB"])})
    data["receipts"] = receipts
    if rng.random() < 0.2:
        data["parser_gaps"] = [{"platform": "fastwork", "date": "2030-02-01"}, {}]
    return data


def dump(books: fb.Books) -> str:
    """Everything build produced, in order, with exact decimal text; dict keys and their order are kept."""
    def conv(value):
        if isinstance(value, fb.Books):
            return {k: conv(v) for k, v in vars(value).items() if k != "history"}
        if isinstance(value, (fb.Entry, fb.Line)):
            return {k: conv(v) for k, v in vars(value).items()}
        if isinstance(value, dict):
            return [[conv(k), conv(v)] for k, v in value.items()]
        if isinstance(value, (list, tuple)):
            return [conv(v) for v in value]
        if isinstance(value, Decimal):
            return f"D:{value!s}"
        if isinstance(value, dt.date):
            return f"d:{value.isoformat()}"
        return value
    return json.dumps(conv(books), ensure_ascii=False)


def outcome(seed: int) -> str:
    rng = random.Random(seed)
    config, data = make_config(rng), make_evidence(rng)
    try:
        return dump(fb.build(data, config))
    except Exception as err:  # the failure is part of the behaviour to keep
        return f"raised {type(err).__name__}: {err}"


def digest(seed: int) -> str:
    return hashlib.sha256(outcome(seed).encode()).hexdigest()[:24]


class Golden(unittest.TestCase):
    def test_build_output_matches_the_recorded_books(self) -> None:
        got = [digest(seed) for seed in range(SCENARIOS)]
        if os.environ.get("GOLDEN_RECORD") == "1":
            FIXTURE.write_text(json.dumps(got, indent=0) + "\n")
            self.skipTest("recorded")
        want = json.loads(FIXTURE.read_text())
        self.assertEqual(len(want), SCENARIOS)
        bad = [seed for seed, (a, b) in enumerate(zip(got, want)) if a != b]
        self.assertEqual(bad, [], f"scenarios whose books changed: {bad[:10]}")

    def test_scenarios_reach_the_branches_that_matter(self) -> None:
        raised = sum(outcome(seed).startswith("raised") for seed in range(SCENARIOS))
        self.assertLess(raised, SCENARIOS * 0.25, "too many scenarios fail before they test anything")


if __name__ == "__main__":
    unittest.main()
