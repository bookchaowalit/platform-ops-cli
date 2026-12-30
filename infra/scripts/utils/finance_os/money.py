"""Exact money: Decimal only, rounded half up to the places the currency has."""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from typing import Any

ZERO = Decimal(0)
PLACES = {"JPY": 0, "KRW": 0, "VND": 0, "KWD": 3, "BHD": 3}


def quantum(currency: str) -> Decimal:
    return Decimal(1).scaleb(-PLACES.get(currency, 2))


def dec(value: Any) -> Decimal:
    if isinstance(value, float):
        value = repr(value)
    return Decimal(str(value if value not in (None, "") else 0).replace(",", ""))


def money(value: Any, currency: str = "THB") -> Decimal:
    return dec(value).quantize(quantum(currency), ROUND_HALF_UP)


def show(value: Any, currency: str = "THB") -> str:
    return f"{money(value, currency):,}"
