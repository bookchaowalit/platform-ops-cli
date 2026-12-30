"""Tax sums from a country profile. They prepare figures for a person or an accountant: nothing here files or pays."""

from __future__ import annotations

from decimal import ROUND_FLOOR, Decimal
from typing import Any, Mapping

from .chart import DATA, load_yaml
from .ledger import day
from .money import ZERO, dec, money


def countries() -> list[str]:
    return sorted(p.stem for p in (DATA / "countries").glob("*.yaml"))


def profile(country: str) -> dict[str, Any]:
    if country not in countries():
        raise ValueError(f"no country profile {country}; there are {', '.join(countries())}")
    return load_yaml(f"countries/{country}.yaml")


def on_date(rows: list[Mapping[str, Any]], date: Any, what: str) -> Mapping[str, Any]:
    """The row in force that day. No row is an error: an old rate must never be used past its end without a check."""
    date = day(date)
    for row in rows:
        if (not row.get("from") or day(row["from"]) <= date) and (not row.get("until") or date <= day(row["until"])):
            return row
    raise ValueError(f"{what}: no value for {date}; check the law and add a row")


def vat_rate(country: Mapping[str, Any], date: Any, kind: str = "standard") -> Decimal:
    if kind in ("zero", "exempt", "outside"):
        return ZERO
    rows = (country.get("vat") or {}).get("rates", {}).get(kind)
    if not rows:
        raise ValueError(f"{country['country']}: no VAT rate {kind!r}")
    return dec(on_date(rows, date, f"{country['country']} VAT {kind}")["rate"])


def add_vat(net: Any, rate: Any, currency: str) -> tuple[Decimal, Decimal, Decimal]:
    """(net, VAT, gross) of a price that does not include VAT."""
    net = money(net, currency)
    vat = money(net * dec(rate), currency)
    return net, vat, net + vat


def take_vat(gross: Any, rate: Any, currency: str) -> tuple[Decimal, Decimal, Decimal]:
    """(net, VAT, gross) of a price that includes VAT."""
    gross, rate = money(gross, currency), dec(rate)
    vat = money(gross * rate / (1 + rate), currency)
    return gross - vat, vat, gross


def withholding(country: Mapping[str, Any], kind: str, net: Any, date: Any, currency: str) -> Decimal:
    """Tax the payer keeps back, always on the amount before VAT."""
    rules = country.get("withholding") or {}
    if kind not in rules:
        raise ValueError(f"{country['country']}: no withholding rule {kind!r}")
    rule = on_date(rules[kind], date, f"{country['country']} withholding {kind}")
    net = dec(net)
    return ZERO if net < dec(rule.get("minimum")) else money(net * dec(rule["rate"]), currency)


def progressive(bands: list[Mapping[str, Any]], income: Any, currency: str) -> Decimal:
    """bands: [{upto, rate}], lowest first; the last one has no upto."""
    income, tax, floor = max(dec(income), ZERO), ZERO, ZERO
    for band in bands:
        top = dec(band["upto"]) if band.get("upto") is not None else income
        if income > floor:
            tax += (min(income, max(top, floor)) - floor) * dec(band["rate"])
        floor = max(top, floor)
    return money(tax, currency)


def company_tax(country: Mapping[str, Any], profit: Any, date: Any, *, small: bool | None = None,
                local_multiplier: Any = None) -> Decimal:
    """Income tax of a company on a taxable profit, before credits. A loss is no tax."""
    currency, profit = country["currency"], max(dec(profit), ZERO)
    rule = on_date(country["income_tax"]["company"], date, f"{country['country']} company tax")
    taxable = profit
    floor = ZERO
    for step in rule.get("exempt", []):  # Singapore: a part of the first profit is free
        top = dec(step["upto"])
        taxable -= max(min(profit, top) - floor, ZERO) * dec(step["share"])
        floor = top
    relief = rule.get("marginal_relief")
    if small is None and rule.get("small_bands"):
        raise ValueError(f"{country['country']}: say small_company true or false: {rule['small_when']}")
    if small and rule.get("small_bands"):
        tax = progressive(rule["small_bands"], taxable, currency)
    elif relief and taxable <= dec(relief["lower"]):  # United Kingdom: the small rate
        tax = money(taxable * dec(relief["small_rate"]), currency)
    elif relief:  # then the main rate less a relief that shrinks to nothing at the upper limit
        less = max(dec(relief["upper"]) - taxable, ZERO) * dec(relief["fraction"])
        tax = money(taxable * dec(rule["rate"]) - less, currency)
    else:
        tax = money(taxable * dec(rule["rate"]), currency)
    tax += money(tax * dec(rule.get("surcharge")), currency)
    if rule.get("local"):
        if local_multiplier is None:
            raise ValueError(f"{country['country']}: the local tax needs local_multiplier (4.10 for a town at 410%)")
        tax += money(profit * dec(rule["local"]["base_rate"]) * dec(local_multiplier), currency)
    return tax


def personal_tax(country: Mapping[str, Any], taxable: Any, date: Any, *, gross: Any = None) -> Decimal:
    """Income tax of a person on taxable income, for a check of an estimate. Allowances are the person's own."""
    rule = on_date(country["income_tax"]["person"], date, f"{country['country']} personal tax")
    taxable, currency = max(dec(taxable), ZERO), country["currency"]
    if rule.get("income_limit") and taxable > dec(rule["income_limit"]):
        raise ValueError(f"{country['country']}: above {rule['income_limit']} the free amount shrinks; not computed here")
    if rule.get("zones"):  # Germany: a formula for each zone, whole euros
        taxable = taxable.to_integral_value(ROUND_FLOOR)
        zone = next(z for z in rule["zones"] if z.get("upto") is None or taxable <= dec(z["upto"]))
        if zone.get("tax") == "none":
            return money(0, currency)
        if zone.get("rate"):
            tax = taxable * dec(zone["rate"]) - dec(zone["less"])
        else:
            part = (taxable - dec(zone["from"])) / 10000
            tax = (dec(zone["a"]) * part + dec(zone["b"])) * part + dec(zone["c"])
        return money(tax.to_integral_value(ROUND_FLOOR), currency)
    tax = progressive(rule["bands"], taxable, currency)
    least = rule.get("minimum")
    if least and gross is not None and dec(gross) >= dec(least["gross_from"]):  # Thailand: 0.5% of the gross income
        floor = money(dec(gross) * dec(least["share"]), currency)
        if floor > dec(least["waived_upto"]):
            tax = max(tax, floor)
    return tax


def registration_watch(country: Mapping[str, Any], turnover: Any, date: Any) -> dict[str, Any] | None:
    """How near the turnover is to the point where VAT registration is a duty."""
    rows = (country.get("vat") or {}).get("threshold")
    if not rows:
        return None
    row = on_date(rows, date, f"{country['country']} VAT threshold")
    limit, turnover = dec(row["amount"]), dec(turnover)
    share = turnover / limit
    state = "over" if turnover > limit else "near" if share >= Decimal("0.7") else "below"
    return {"limit": limit, "turnover": turnover, "share": share, "state": state, "period": row["period"], "source": row["source"]}
