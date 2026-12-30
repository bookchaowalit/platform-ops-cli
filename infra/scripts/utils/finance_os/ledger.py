"""Double-entry journal with an audit trail: balanced entries, locked periods, corrections only by reversal."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Any, Iterable, Mapping

from .chart import Account
from .money import ZERO, money

GENESIS = "0" * 64
CASH = ("1000", "1100")


def day(value: Any) -> dt.date:
    if isinstance(value, dt.datetime):
        return value.date()
    return value if isinstance(value, dt.date) else dt.date.fromisoformat(str(value)[:10])


@dataclass(frozen=True)
class Line:
    account: str
    debit: Decimal = ZERO
    credit: Decimal = ZERO
    unit: str = ""  # line of business, for profit by business
    party: str = ""  # customer or supplier, for receivables and payables


@dataclass(frozen=True)
class Entry:
    id: str
    date: dt.date
    memo: str
    source: str
    lines: tuple[Line, ...]
    maker: str = "system"
    reverses: str = ""
    previous: str = GENESIS
    hash: str = ""

    def digest(self) -> str:
        lines = [[x.account, str(x.debit), str(x.credit), x.unit, x.party] for x in self.lines]
        body = [self.id, self.date.isoformat(), self.memo, self.source, self.maker, self.reverses, self.previous, lines]
        return hashlib.sha256(json.dumps(body, ensure_ascii=False).encode()).hexdigest()


@dataclass
class Journal:
    chart: Mapping[str, Account]
    currency: str
    entries: list[Entry] = field(default_factory=list)
    locked_until: dt.date | None = None

    def post(self, entry_id: str, date: Any, memo: str, source: str, lines: Iterable[Line], *, maker: str = "system",
             reverses: str = "") -> Entry | None:
        date = day(date)
        kept = tuple(x for x in lines if x.debit or x.credit)
        if not kept:
            return None
        if not source:
            raise ValueError(f"{entry_id}: an entry needs a source document")
        if any(e.id == entry_id for e in self.entries):
            raise ValueError(f"{entry_id}: posted twice")
        if self.locked_until and date <= self.locked_until:
            raise ValueError(f"{entry_id}: {date} is in a closed period (closed to {self.locked_until})")
        for line in kept:
            if line.account not in self.chart:
                raise ValueError(f"{entry_id}: account {line.account} is not in this chart")
            if line.debit < 0 or line.credit < 0 or (line.debit and line.credit):
                raise ValueError(f"{entry_id}: a line is one positive debit or credit")
            if money(line.debit + line.credit, self.currency) != line.debit + line.credit:
                raise ValueError(f"{entry_id}: more decimals than {self.currency} has")
        debit, credit = sum(x.debit for x in kept), sum(x.credit for x in kept)
        if debit != credit:
            raise ValueError(f"{entry_id}: debits {debit} and credits {credit} differ")
        previous = self.entries[-1].hash if self.entries else GENESIS
        entry = Entry(entry_id, date, memo, source, kept, maker, reverses, previous)
        entry = replace(entry, hash=entry.digest())
        self.entries.append(entry)
        return entry

    def reverse(self, entry_id: str, date: Any, reason: str, *, maker: str = "system") -> Entry | None:
        """The only way to correct a posted entry: the opposite entry, which says why."""
        old = next((e for e in self.entries if e.id == entry_id), None)
        if old is None or any(e.reverses == entry_id for e in self.entries):
            raise ValueError(f"{entry_id}: not found, or already reversed")
        if not reason:
            raise ValueError(f"{entry_id}: a reversal needs a reason")
        flipped = [replace(x, debit=x.credit, credit=x.debit) for x in old.lines]
        return self.post(f"{entry_id}/reversal", date, reason, old.source, flipped, maker=maker, reverses=entry_id)

    def lock(self, until: Any) -> None:
        until = day(until)
        if self.locked_until and until < self.locked_until:
            raise ValueError("a closed period is not opened again; post a reversal in the open one")
        self.locked_until = until

    def balance(self, account: str, *, start: Any = None, end: Any = None, unit: str | None = None,
                party: str | None = None) -> Decimal:
        """Signed to the normal side of the account."""
        total = ZERO
        for entry in self.entries:
            if (start and entry.date < day(start)) or (end and entry.date > day(end)):
                continue
            for line in entry.lines:
                if line.account == account and unit in (None, line.unit) and party in (None, line.party):
                    total += line.debit - line.credit
        return total if self.chart[account].normal == "debit" else -total

    def trial_balance(self, end: Any = None) -> list[tuple[Account, Decimal, Decimal]]:
        net: dict[str, Decimal] = defaultdict(lambda: ZERO)
        for entry in self.entries:
            if not end or entry.date <= day(end):
                for line in entry.lines:
                    net[line.account] += line.debit - line.credit
        return [(self.chart[c], max(v, ZERO), max(-v, ZERO)) for c, v in sorted(net.items()) if v]

    def units(self) -> list[str]:
        return sorted({x.unit for e in self.entries for x in e.lines if self.chart[x.account].type in ("income", "expense")})


def verify(entries: Iterable[Entry]) -> list[str]:
    """What an auditor asks first: was an entry changed, removed or slipped in after it was posted?

    A cut at the very end leaves the chain whole, so keep the last hash and the count somewhere else (the close report
    prints both)."""
    problems, previous = [], GENESIS
    for entry in entries:
        if entry.previous != previous:
            problems.append(f"{entry.id}: the entry before it was removed, moved or changed")
        if entry.digest() != entry.hash:
            problems.append(f"{entry.id}: changed after posting")
        previous = entry.hash
    return problems


def _closing(entry: Entry) -> bool:
    return entry.id.startswith("close-")


def income_statement(journal: Journal, start: Any, end: Any, unit: str | None = None) -> dict[str, Any]:
    """The year-end closing entry is left out, so a closed year still shows its profit."""
    live = Journal(journal.chart, journal.currency, [e for e in journal.entries if not _closing(e)])
    rows: list[tuple[Account, Decimal]] = []
    sums: dict[str, Decimal] = defaultdict(lambda: ZERO)
    for code, account in journal.chart.items():
        if account.type in ("income", "expense"):
            amount = live.balance(code, start=start, end=end, unit=unit)
            if amount:
                signed = -amount if account.contra else amount
                rows.append((account, signed))
                sums[account.section] += signed
    gross = sums["revenue"] - sums["direct"]
    operating = gross - sums["operating"]
    before_tax = operating + sums["other-income"] - sums["finance"]
    return {"lines": rows, "revenue": sums["revenue"], "direct": sums["direct"], "gross": gross,
            "operating_costs": sums["operating"], "operating": operating, "other_income": sums["other-income"],
            "finance": sums["finance"], "before_tax": before_tax, "tax": sums["tax"], "net": before_tax - sums["tax"]}


def balance_sheet(journal: Journal, end: Any) -> dict[str, Any]:
    """Profit not yet moved to retained earnings is shown on its own line."""
    totals = {"asset": ZERO, "liability": ZERO, "equity": ZERO}
    rows, unclosed = [], ZERO
    for account, debit, credit in journal.trial_balance(end):
        if account.type in totals:
            amount = debit - credit if account.type == "asset" else credit - debit
            rows.append((account, amount))
            totals[account.type] += amount
        else:
            unclosed += credit - debit
    return {"lines": rows, "assets": totals["asset"], "liabilities": totals["liability"], "equity": totals["equity"],
            "unclosed_profit": unclosed,
            "difference": totals["asset"] - totals["liability"] - totals["equity"] - unclosed}


# The gain or loss on something sold belongs with the money the sale brought in.
SALE_OF_ASSET = ("4130", "5720")


def cash_flow(journal: Journal, start: Any, end: Any) -> dict[str, Decimal]:
    """Direct method: every movement of cash is named by the other side of its entry."""
    start, end = day(start), day(end)
    out = {"operating": ZERO, "investing": ZERO, "financing": ZERO}
    for entry in journal.entries:
        if not start <= entry.date <= end or not any(x.account in CASH for x in entry.lines):
            continue
        for line in entry.lines:
            if line.account in CASH:
                continue
            account = journal.chart[line.account]
            kind = "operating"
            if (account.type == "asset" and account.section == "non-current") or line.account in SALE_OF_ASSET:
                kind = "investing"
            elif account.type == "equity" or line.account == "2300":
                kind = "financing"
            out[kind] += line.credit - line.debit
    held = [c for c in CASH if c in journal.chart]
    out["opening"] = sum((journal.balance(c, end=start - dt.timedelta(days=1)) for c in held), ZERO)
    out["closing"] = sum((journal.balance(c, end=end) for c in held), ZERO)
    out["difference"] = out["closing"] - out["opening"] - out["operating"] - out["investing"] - out["financing"]
    return out


def close_year(journal: Journal, end: Any, retained: str = "3100") -> Entry | None:
    """Move the profit to retained earnings and close the year."""
    end = day(end)
    lines, profit = [], ZERO
    for account, debit, credit in journal.trial_balance(end):
        if account.type in ("income", "expense"):
            lines.append(Line(account.code, credit, debit))
            profit += credit - debit
    lines.append(Line(retained, max(-profit, ZERO), max(profit, ZERO)))
    entry = journal.post(f"close-{end.isoformat()}", end, f"Close the year to {end}", "year-end close", lines)
    journal.lock(end)
    return entry
