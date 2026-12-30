"""Business documents as Markdown: a blank form, or a filled one whose sums and required fields are checked.

A filled document is a draft. Issuing a tax document is the business owner's act, so every one says draft until then.
"""

from __future__ import annotations

from typing import Any, Mapping

from . import tax
from .chart import load_yaml
from .money import ZERO, dec, money, show

COLUMNS = {"th": ("รายการ", "จำนวน", "ราคาต่อหน่วย", "ภาษี", "จำนวนเงิน"), "en": ("Description", "Quantity", "Unit price", "Tax", "Amount")}
SUMS = {"th": ("รวมก่อนภาษี", "ภาษี", "รวมทั้งสิ้น"), "en": ("Net total", "Tax", "Total")}
SMALL = {"th": "ฉบับร่างจากแม่แบบ ตรวจกับผู้ทำบัญชีก่อนออกจริง", "en": "Draft from a template. Check with an accountant before it is issued."}


def totals(lines: list[Mapping[str, Any]], country: Mapping[str, Any], date: Any, *, registered: bool, currency: str) -> dict[str, Any]:
    """Net by tax rate, tax on each sum (not on each line), total."""
    by_rate: dict[Any, Any] = {}
    rows = []
    for line in lines:
        rate = tax.vat_rate(country, date, line.get("vat", "standard")) if registered else ZERO
        amount = money(dec(line.get("qty", 1)) * dec(line["price"]) - dec(line.get("discount")), currency)
        by_rate[rate] = by_rate.get(rate, ZERO) + amount
        rows.append({**line, "rate": rate, "amount": amount})
    taxes = {rate: money(net * rate, currency) for rate, net in by_rate.items()}
    net, charged = sum(by_rate.values(), ZERO), sum(taxes.values(), ZERO)
    return {"rows": rows, "net_by_rate": by_rate, "tax_by_rate": taxes, "net": net, "tax": charged, "total": net + charged}


def check(kind: str, data: Mapping[str, Any], country_code: str) -> list[str]:
    types = load_yaml("documents/documents.yaml")["types"]
    if kind not in types:
        return [f"unknown document {kind}; known: {', '.join(types)}"]
    spec = types[kind]
    local = (spec.get("countries") or {}).get(country_code) or {}
    problems = []
    if spec.get("only") and country_code not in spec["only"]:
        problems.append(f"{kind} is only for {', '.join(spec['only'])}")
    if local.get("forbidden"):
        problems.append(f"{kind} in {country_code}: {local['forbidden']}")
    if spec.get("needs_vat") and not data.get("vat_registered"):
        problems.append(f"only a business registered for VAT may issue a {kind}")
    problems += [f"missing: {f}" for f in [*spec["fields"], *(local.get("fields") or [])] if data.get(f) in (None, "")]
    if spec["money"] and not data.get("lines"):
        problems.append("missing: lines")
    return problems


def render(kind: str, language: str = "th", data: Mapping[str, Any] | None = None, country_code: str = "TH") -> str:
    """Without data: the blank form. With data: refused when something the law or the form needs is missing."""
    book = load_yaml("documents/documents.yaml")
    spec = book["types"][kind]
    title = spec[language]
    if data is not None:
        problems = check(kind, data, country_code)
        if problems:
            raise ValueError("; ".join(problems))
        title = ((spec.get("countries") or {}).get(country_code) or {}).get("title", title)
    fields = [*spec["fields"], *(((spec.get("countries") or {}).get(country_code) or {}).get("fields") or [] if data else [])]
    out = [f"# {title}", "", f"> {SMALL[language]}", "", "| | |", "|---|---|"]
    out += [f"| {book['labels'][f][language]} | {_cell(data[f]) if data else '{{' + f + '}}'} |" for f in fields]
    if spec["money"]:
        heads = COLUMNS[language]
        out += ["", "| " + " | ".join(heads) + " |", "|---|---:|---:|---:|---:|"]
        if data:
            country = tax.profile(country_code)
            currency = data.get("currency", country["currency"])
            sums = totals(data["lines"], country, data["date"], registered=bool(data.get("vat_registered")), currency=currency)
            out += [f"| {_cell(r['text'])} | {r.get('qty', 1)} | {show(r['price'], currency)} | {_percent(r['rate'])} | {show(r['amount'], currency)} |"
                    for r in sums["rows"]]
            out += ["", "| | |", "|---|---:|", f"| {SUMS[language][0]} | {show(sums['net'], currency)} {currency} |"]
            if len(sums["net_by_rate"]) > 1:  # each rate shows its own sum (Japan, Germany and the United Kingdom ask for it)
                out += [f"| {SUMS[language][0]} {_percent(rate)} | {show(value, currency)} {currency} |" for rate, value in sums["net_by_rate"].items()]
            out += [f"| {SUMS[language][1]} {_percent(rate)} | {show(value, currency)} {currency} |" for rate, value in sums["tax_by_rate"].items() if rate]
            out.append(f"| **{SUMS[language][2]}** | **{show(sums['total'], currency)} {currency}** |")
        else:
            out += ["| {{text}} | {{qty}} | {{price}} | {{rate}} | {{amount}} |", "", "| | |", "|---|---:|"]
            out += [f"| {name} | {{{{{key}}}}} |" for name, key in zip(SUMS[language], ("net", "tax", "total"))]
    elif kind == "journal-voucher":
        names = {"th": ("บัญชี", "เดบิต", "เครดิต"), "en": ("Account", "Debit", "Credit")}[language]
        rows = data.get("entries", []) if data else [{"account": "{{account}}", "debit": "{{debit}}", "credit": "{{credit}}"}]
        if data and sum((dec(r.get("debit")) for r in rows), ZERO) != sum((dec(r.get("credit")) for r in rows), ZERO):
            raise ValueError("debits and credits differ")
        out += ["", "| " + " | ".join(names) + " |", "|---|---:|---:|"]
        out += [f"| {_cell(r['account'])} | {r.get('debit') or ''} | {r.get('credit') or ''} |" for r in rows]
    elif kind == "delivery-note":
        out += ["", f"| {COLUMNS[language][0]} | {COLUMNS[language][1]} |", "|---|---:|"]
        out += [f"| {_cell(r['text'])} | {r.get('qty', 1)} |" for r in (data or {}).get("lines", [{"text": "{{text}}", "qty": "{{qty}}"}])]
    return "\n".join(out) + "\n"


def _cell(value: Any) -> str:
    return str(value).replace("|", "\\|").replace("\n", "<br>")


def _percent(rate: Any) -> str:
    return f"{(dec(rate) * 100).normalize():f}%"
