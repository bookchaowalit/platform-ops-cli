"""Bank statement against the books: matched, waiting on either side, and the sum that proves nothing is missing."""

from __future__ import annotations

from typing import Any, Iterable, Mapping

from .ledger import Journal, day
from .money import ZERO, money


def book_lines(journal: Journal, account: str, start: Any, end: Any) -> list[dict[str, Any]]:
    rows = []
    for entry in journal.entries:
        if day(start) <= entry.date <= day(end):
            amount = sum((x.debit - x.credit for x in entry.lines if x.account == account), ZERO)
            if amount:
                rows.append({"id": entry.id, "date": entry.date, "amount": amount, "text": entry.memo, "ref": entry.source})
    return rows


def reconcile(book: Iterable[Mapping[str, Any]], bank: Iterable[Mapping[str, Any]], *, book_opening: Any, book_closing: Any,
              bank_opening: Any, bank_closing: Any, currency: str, days: int = 5) -> dict[str, Any]:
    """Match one to one: first the same amount and reference, then the same amount within ``days``.

    Two book lines that fit one bank line equally well are not guessed: both wait for a person.
    """
    book = [{**b, "date": day(b["date"]), "amount": money(b["amount"], currency)} for b in book]
    bank = [{**b, "date": day(b["date"]), "amount": money(b["amount"], currency)} for b in bank]
    matched, unsure = [], []
    free = list(range(len(book)))
    waiting = []
    for line in bank:
        ref = str(line.get("ref") or "").strip().lower()
        same = [i for i in free if ref and str(book[i].get("ref") or "").strip().lower() == ref
                and book[i]["amount"] == line["amount"]]
        if len(same) == 1:
            free.remove(same[0])
            matched.append((book[same[0]], line, "reference"))
        else:
            waiting.append(line)
    left = []
    for line in waiting:
        near = [i for i in free if book[i]["amount"] == line["amount"] and abs((book[i]["date"] - line["date"]).days) <= days]
        rivals = [x for x in waiting if x is not line and x["amount"] == line["amount"]
                  and any(abs((book[i]["date"] - x["date"]).days) <= days for i in near)]
        if len(near) == 1 and not rivals:
            free.remove(near[0])
            matched.append((book[near[0]], line, "amount and date"))
        elif near:
            unsure.append({"bank": line, "book": [book[i]["id"] for i in near]})
            left.append(line)
        else:
            left.append(line)
    in_books = [book[i] for i in free]
    book_open, book_close = money(book_opening, currency), money(book_closing, currency)
    bank_open, bank_close = money(bank_opening, currency), money(bank_closing, currency)
    sums = {
        "statement adds up": bank_open + sum((b["amount"] for b in bank), ZERO) - bank_close,
        "books add up": book_open + sum((b["amount"] for b in book), ZERO) - book_close,
        # book + what only the bank has - what only the books have = bank
        "explained": book_close - book_open + sum((b["amount"] for b in left), ZERO)
        - sum((b["amount"] for b in in_books), ZERO) - (bank_close - bank_open),
        "opening balances": bank_open - book_open,
    }
    clean = not left and not in_books and not any(sums.values())
    return {"matched": matched, "only_bank": left, "only_books": in_books, "unsure": unsure, "sums": sums,
            "status": "matched" if clean else "open"}
