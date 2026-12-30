"""Stock at cost: first in first out, or moving average. LIFO is left out: IFRS and the Thai standards do not allow it."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from .money import ZERO, dec, money


@dataclass
class Stock:
    method: str = "average"
    currency: str = "THB"
    layers: dict[str, list[list[Decimal]]] = field(default_factory=dict)  # item -> [quantity, value], oldest first

    def __post_init__(self) -> None:
        if self.method not in ("fifo", "average"):
            raise ValueError("the stock method must be fifo or average")

    def quantity(self, item: str) -> Decimal:
        return sum((q for q, _ in self.layers.get(item, [])), ZERO)

    def value(self, item: str | None = None) -> Decimal:
        items = [item] if item else list(self.layers)
        return sum((v for i in items for _, v in self.layers.get(i, [])), ZERO)

    def receive(self, item: str, quantity: Any, value: Any) -> None:
        quantity, value = dec(quantity), money(value, self.currency)
        if quantity <= 0 or value < 0:
            raise ValueError(f"{item}: a receipt needs a positive quantity and a cost")
        layers = self.layers.setdefault(item, [])
        if self.method == "average" and layers:
            layers[0][0] += quantity
            layers[0][1] += value
        else:
            layers.append([quantity, value])

    def issue(self, item: str, quantity: Any) -> Decimal:
        """Cost of what leaves. Selling what is not there is an error to look at, never a negative stock."""
        left, cost = dec(quantity), ZERO
        if left <= 0:
            raise ValueError(f"{item}: the quantity must be positive")
        if left > self.quantity(item):
            raise ValueError(f"{item}: {left} leaves but only {self.quantity(item)} is in stock")
        layers = self.layers[item]
        while left:
            have, value = layers[0]
            take = min(have, left)
            part = value if take == have else money(value * take / have, self.currency)
            cost += part
            left -= take
            if take == have:
                layers.pop(0)
            else:
                layers[0] = [have - take, value - part]
        return cost

    def count(self, item: str, counted: Any) -> Decimal:
        """Cost of a shortage found in a count. A surplus is refused: find the missing receipt first."""
        short = self.quantity(item) - dec(counted)
        if short < 0:
            raise ValueError(f"{item}: counted more than the books have; find the missing receipt")
        return self.issue(item, short) if short else ZERO

    def write_down(self, item: str, net_realisable: Any) -> Decimal:
        """Lower of cost and net realisable value, given for one unit."""
        quantity, value = self.quantity(item), self.value(item)
        target = money(quantity * dec(net_realisable), self.currency)
        if not quantity or target >= value:
            return ZERO
        self.layers[item] = [[quantity, target]]
        return value - target
