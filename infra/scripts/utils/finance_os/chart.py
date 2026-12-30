"""The standard chart of accounts, the overlay of each business type and the rules that classify a line."""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping

DATA = Path(__file__).resolve().parents[3] / "templates" / "finance-os"
NORMAL = {"asset": "debit", "expense": "debit", "liability": "credit", "equity": "credit", "income": "credit"}
FIRST_DIGIT = {"1": "asset", "2": "liability", "3": "equity", "4": "income", "5": "expense"}
SECTIONS = {
    "asset": ("current", "non-current"),
    "liability": ("current", "non-current"),
    "equity": ("equity",),
    "income": ("revenue", "other-income"),
    "expense": ("direct", "operating", "finance", "tax"),
}
DEDUCTIBLE = ("yes", "limited", "no", "ask")
SUSPENSE = "2900"


@dataclass(frozen=True)
class Account:
    code: str
    name: str
    name_th: str
    type: str
    section: str
    contra: bool = False
    deductible: str = "yes"

    @property
    def normal(self) -> str:
        side = NORMAL[self.type]
        return ("credit" if side == "debit" else "debit") if self.contra else side


def load_yaml(name: str | Path) -> Any:
    import yaml  # noqa: PLC0415 - callers that pass their own data do not need it

    path = Path(name)
    return yaml.safe_load((path if path.is_absolute() else DATA / path).read_text(encoding="utf-8"))


def parse_chart(data: Mapping[str, Any]) -> dict[str, Account]:
    chart: dict[str, Account] = {}
    for code, row in data["accounts"].items():
        code = str(code)
        account = Account(code, row["name"], row["th"], row["type"], row["section"], bool(row.get("contra")),
                          str(row.get("deductible", "yes")))
        if FIRST_DIGIT.get(code[0]) != account.type or not (len(code) == 4 and code.isdigit()):
            raise ValueError(f"account {code}: the code does not fit type {account.type}")
        if account.section not in SECTIONS[account.type] or account.deductible not in DEDUCTIBLE:
            raise ValueError(f"account {code}: bad section or deductible value")
        chart[code] = account
    return chart


@lru_cache(maxsize=1)
def load_chart() -> dict[str, Account]:
    return parse_chart(load_yaml("chart.yaml"))


@lru_cache(maxsize=1)
def business_types() -> dict[str, Any]:
    return load_yaml("business-types.yaml")


def chart_for(kind: str) -> dict[str, Account]:
    """The accounts a business of this type starts with: the common ones and its own."""
    chart, data = load_chart(), business_types()
    if kind not in data["types"]:
        raise ValueError(f"unknown business type {kind}; known: {', '.join(sorted(data['types']))}")
    codes = {str(c) for c in data["common_accounts"]} | {str(c) for c in data["types"][kind]["accounts"]}
    missing = sorted(codes - set(chart))
    if missing:
        raise ValueError(f"business type {kind}: accounts not in the chart: {', '.join(missing)}")
    return {code: chart[code] for code in sorted(codes)}


def classify(text: str, direction: str, rules: list[Mapping[str, Any]] | None = None) -> dict[str, Any]:
    """The account for a line of text. No match goes to suspense and to a person: a guess would hide a mistake."""
    rules = rules if rules is not None else load_yaml("classification.yaml")["rules"]
    for rule in rules:
        if rule["direction"] == direction and re.search(rule["match"], text, re.IGNORECASE):
            return {"account": str(rule["account"]), "rule": rule["id"], "review": bool(rule.get("review")),
                    "why": rule.get("why", "")}
    return {"account": SUSPENSE, "rule": None, "review": True, "why": "no rule matches"}
