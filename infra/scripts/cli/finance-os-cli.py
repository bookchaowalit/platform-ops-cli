#!/usr/bin/env python3
"""Finance, accounting and administration: standard chart, documents, due dates, registers and made-up examples.

    finance-os-cli.py check [--today D]                 # data files, templates, examples and rates that end soon
    finance-os-cli.py demo [th-freelance ...] [--out D] # run the made-up companies and write their management packs
    finance-os-cli.py chart [business-type]             # the accounts a business starts with
    finance-os-cli.py classify "text" --direction out   # which account a line belongs to
    finance-os-cli.py calendar TH --facts legal_form=sole,vat_registered=false [--from D --until D]
    finance-os-cli.py document invoice [--lang en] [--data FILE --country TH]
    finance-os-cli.py register contracts.csv --today D  # what a register needs
    finance-os-cli.py erp BACKUP.json [--until D]       # the shop ERP's backup as double entry (reads the file only)
    finance-os-cli.py status [--publish]                # the owner's page from the real books and registers

It files no tax, pays nothing and changes no ledger, book or registry row. ``status --publish`` writes its own two
documents (STATUS.md, due-dates.csv) to the private knowledge store and nothing else.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
from pathlib import Path
from typing import Any

UTILS = Path(__file__).resolve().parents[1] / "utils"
sys.path[:0] = [str(UTILS), str(UTILS.parent / "sync")]

from finance_os import assets, chart, company, connect, documents, duedates, ledger, registers, report, status, tax  # noqa: E402
from finance_os.money import dec, show  # noqa: E402

STORE_DIR = "projects/money/finance/operating-system"
BOOKS_DIR = "projects/money/finance/books"
READER = "reporting-reader"
GATEWAY = "https://gateway.bookchaowalit.com"
BANGKOK = dt.timezone(dt.timedelta(hours=7))
EXPECTED = ("revenue", "before_tax", "tax", "cash", "receivable", "payable", "vat_payable")


def scenarios() -> dict[str, Path]:
    return {p.stem: p for p in sorted((chart.DATA / "scenarios").glob("*.yaml"))}


def run_scenario(path: Path) -> tuple[company.Company, dict[str, Any], dict[str, Any], list[str]]:
    """Build one made-up company and compare it with the figures worked out by hand."""
    scenario = chart.load_yaml(path)
    built, result = company.build(scenario)
    journal = built.journal
    pl = ledger.income_statement(journal, result["start"], result["end"])
    got = {"revenue": pl["revenue"], "before_tax": pl["before_tax"], "tax": result["estimate"]["tax"],
           "cash": ledger.cash_flow(journal, result["start"], result["end"])["closing"],
           "receivable": journal.balance("1200"), "payable": journal.balance("2000"), "vat_payable": journal.balance("2120")}
    problems = []
    for name in EXPECTED:
        want = scenario["expected"][name]
        if (want is None) != (got[name] is None) or (want is not None and got[name] != dec(want)):
            problems.append(f"{path.stem}: {name} is {got[name]}, by hand {want}")
    problems += [f"{path.stem}: {c['name']} is off by {c['difference']}" for c in result["checks"] if c["difference"]]
    return built, result, scenario, problems


def generated() -> dict[Path, str]:
    """The files in the repository that this program writes: the blank documents and the example packs."""
    out = {}
    for kind in chart.load_yaml("documents/documents.yaml")["types"]:
        for language in ("th", "en"):
            out[chart.DATA / "documents" / f"{kind}.{language}.md"] = documents.render(kind, language)
    for name, path in scenarios().items():
        built, result, scenario, _ = run_scenario(path)
        out[chart.DATA / "examples" / f"{name}.md"] = report.pack(built, result, scenario)
    return out


def rate_groups(country: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    groups = {f"VAT {k}": rows for k, rows in country["vat"]["rates"].items()}
    groups.update({f"withholding {k}": rows for k, rows in (country["withholding"] or {}).items()})
    groups.update({f"income tax {k}": rows for k, rows in country["income_tax"].items()})
    return groups


def country_problems(code: str, today: dt.date) -> tuple[list[str], list[str]]:
    errors, warnings = [], []
    country, near = tax.profile(code), today + dt.timedelta(days=120)

    def sourced(name: str, row: dict[str, Any]) -> None:
        if not str(row.get("source", "")).startswith("https://"):
            errors.append(f"{code} {name}: no source")

    for name, rows in rate_groups(country).items():
        for row in rows:
            sourced(name, row)
        ends = [ledger.day(r["until"]) for r in rows if r.get("until")]
        if len(ends) == len(rows) and max(ends) < today:
            warnings.append(f"{code} {name}: ENDED on {max(ends)}, a later date is refused; read the law again")
        elif len(ends) == len(rows) and max(ends) < near:
            warnings.append(f"{code} {name}: ends on {max(ends)}")
    ids = [item["id"] for item in country["calendar"]]
    if len(set(ids)) != len(ids):
        errors.append(f"{code}: two due dates have the same id")
    for item in country["calendar"]:
        sourced(item["id"], item)
        online = (item.get("online") or {}).get("until")
        if online and today <= ledger.day(online) < near:
            warnings.append(f"{code} {item['id']}: the later online day ends on {online}")
    if today - ledger.day(country["read_on"]) > dt.timedelta(days=370):
        warnings.append(f"{code}: read more than a year ago ({country['read_on']})")
    return errors, warnings


def data_problems(today: dt.date) -> tuple[list[str], list[str]]:
    """(errors, warnings) in the data files."""
    errors, warnings = [], []
    for kind, row in chart.business_types()["types"].items():
        try:
            if str(row["revenue_account"]) not in chart.chart_for(kind):
                errors.append(f"{kind}: its revenue account is not in its chart")
        except ValueError as error:
            errors.append(str(error))
    rules, accounts = chart.load_yaml("classification.yaml")["rules"], chart.load_chart()
    errors += [f"rule {r['id']}: account {r['account']} is not in the chart" for r in rules if str(r["account"]) not in accounts]
    if len({r["id"] for r in rules}) != len(rules):
        errors.append("two classification rules have the same id")
    for code in tax.countries():
        bad, watch = country_problems(code, today)
        errors += bad
        warnings += watch
    return errors, warnings


def command_check(args: argparse.Namespace) -> int:
    errors, warnings = data_problems(args.today)
    names = scenarios()
    for path in names.values():
        errors += run_scenario(path)[3]
    files = generated()
    if args.write:
        for path, text in files.items():
            path.parent.mkdir(exist_ok=True)
            path.write_text(text, encoding="utf-8")
    errors += [f"{p.name}: out of date; run check --write" for p, text in files.items()
               if not p.exists() or p.read_text(encoding="utf-8") != text]
    for line in warnings:
        print(f"  watch {line}")
    for line in errors:
        print(f"  FAIL {line}")
    print(f"finance-os: {len(chart.load_chart())} accounts, {len(chart.business_types()['types'])} business types, "
          f"{len(tax.countries())} countries, {len(names)} made-up companies, {len(files)} generated files: {'FAIL' if errors else 'pass'}")
    return 1 if errors else 0


def command_demo(args: argparse.Namespace) -> int:
    known, failed = scenarios(), 0
    for name in args.names or known:
        if name not in known:
            raise ValueError(f"no company {name}; there are {', '.join(known)}")
        built, result, scenario, problems = run_scenario(known[name])
        failed += bool(problems)
        print(f"{'FAIL' if problems else 'ok  '} {name}: {built.type['name']}, {built.country['name']}, {len(built.journal.entries)} entries, "
              f"{len(result['checks'])} control sums, {len(EXPECTED)} figures by hand")
        for line in problems:
            print(f"       {line}")
        if args.out:
            args.out.mkdir(parents=True, exist_ok=True)
            (args.out / f"{name}.md").write_text(report.pack(built, result, scenario), encoding="utf-8")
    return 1 if failed else 0


def command_chart(args: argparse.Namespace) -> int:
    for account in (chart.chart_for(args.kind) if args.kind else chart.load_chart()).values():
        print(f"{account.code}  {account.type:<9} {account.section:<12} {account.name} / {account.name_th}")
    if not args.kind:
        print("business types: " + ", ".join(chart.business_types()["types"]))
    return 0


def command_classify(args: argparse.Namespace) -> int:
    found = chart.classify(args.text, args.direction)
    account = chart.load_chart()[found["account"]]
    print(f"{account.code} {account.name} / {account.name_th}" + (" (a person must look)" if found["review"] else "")
          + (f": {found['why']}" if found["why"] else ""))
    return 0


def parse_facts(text: str) -> dict[str, Any]:
    words = {"true": True, "false": False, "yes": True, "no": False}
    pairs = (part.partition("=") for part in text.split(",") if part)
    return {k.strip(): words.get(v.strip().lower(), v.strip()) for k, _, v in pairs}


def command_calendar(args: argparse.Namespace) -> int:
    start = args.start or args.today
    rows = duedates.build(tax.profile(args.country), parse_facts(args.facts), start, args.until or start + dt.timedelta(days=366))
    if args.csv:
        print(status.due_csv(rows), end="")
        return 0
    for row in rows:
        print(f"{row['due'] or 'when it happens'}  {row['title']}  ({row['event'] or 'period to ' + str(row['period_end'])})"
              + ("" if row["applies"] == "yes" else "  [does it apply? confirm]")
              + ("" if row["checked"] == "opened" else "  [source seen in search only]"))
    print("public holidays are not in the data: look again at a day near one")
    return 0


def command_document(args: argparse.Namespace) -> int:
    kinds = chart.load_yaml("documents/documents.yaml")["types"]
    if args.kind not in kinds:
        raise ValueError(f"no document {args.kind}; there are {', '.join(kinds)}")
    data = json.loads(args.data.read_text(encoding="utf-8")) if args.data else None
    print(documents.render(args.kind, args.lang, data, args.country), end="")
    return 0


def print_findings(items: list[dict[str, Any]]) -> None:
    for item in items:
        print(item["id"], item["kind"], item["detail"], item["date"] or "")
    print(f"{len(items)} to look at")


def command_register(args: argparse.Namespace) -> int:
    rows, name = status.rows_of(args.file.read_text(encoding="utf-8")), args.file.stem
    if name in ("receivables", "payables"):
        for currency in sorted({r["currency"] for r in rows}):
            aged = registers.aging([r for r in rows if r["currency"] == currency], args.today)
            print(currency, ", ".join(f"{k} {show(v, currency)}" for k, v in aged["totals"].items()))
    elif name == "subscriptions":
        cost = registers.subscription_costs(rows, args.today)
        print("a month:", ", ".join(f"{show(v, c)} {c}" for c, v in cost["month"].items()))
        print("renewing soon:", ", ".join(f"{r['name']} {r['renews']}" for r in cost["renewing"]) or "none")
    elif name == "contracts":
        print_findings(registers.check_contracts(rows, args.today))
    elif name == "documents":
        print_findings(registers.check_documents(rows, args.today, tax.profile(args.country)["retention_years"],
                                                 tax.profile(args.country).get("retention_by_kind")))
    elif name == "assets":
        for row in rows:
            schedule = assets.depreciation(row, dt.date(args.today.year, 12, 31))
            print(row["id"], f"{schedule[-1]['charge']} in {schedule[-1]['year_end'].year}, {schedule[-1]['closing']} left" if schedule else "not in use yet")
    else:
        raise ValueError(f"no reader for {name}; see infra/templates/finance-os/registers/README.md")
    return 0


def command_erp(args: argparse.Namespace) -> int:
    found = connect.erp_books(json.loads(args.file.read_text(encoding="utf-8")), args.until)
    for account, debit, credit in found["journal"].trial_balance():
        print(f"{account.code}  {show(debit) if debit else '':>14}  {show(credit) if credit else '':>14}  {account.name_th}")
    for check in found["checks"]:
        print(f"{'FAIL' if check['difference'] else 'ok  '} {check['name']}")
    for line in found["to_do"]:
        print(f"to do: {line}")
    return 1 if any(c["difference"] for c in found["checks"]) else 0


def open_registry(cell: str) -> Any:
    """A client for one finance cell: at its own address when one is set, else through our gateway."""
    from cell_store import api_key, cell_api_url, open_cell_store  # noqa: PLC0415
    from task_store import ClientConfigError  # noqa: PLC0415
    try:
        cell_api_url(cell)
    except ClientConfigError:
        os.environ.setdefault(api_key(cell), f"{GATEWAY}/v1/{cell}")
    return open_cell_store(cell, READER)


def command_status(args: argparse.Namespace) -> int:
    import yaml  # noqa: PLC0415
    from finance_books_sync import write_private  # noqa: PLC0415
    store = None
    if args.publish or not args.folder:
        from knowledge_store import open_store  # noqa: PLC0415
        store = open_store(diary=False)
        if store is None:
            raise ValueError("the knowledge store is not configured")

    def read(path: str) -> str | None:
        if args.folder:
            file = args.folder / path
            return file.read_text(encoding="utf-8") if file.is_file() else None
        found = store.get(path)
        return found[0].decode() if found else None

    raw = read(f"{STORE_DIR}/profile.yaml")
    if raw is None:
        raise ValueError(f"put {STORE_DIR}/profile.yaml in the store (example: infra/templates/finance-os/profile.example.yaml)")
    profile = yaml.safe_load(raw)
    # In January the books of the new year may not be there yet; the page then says how old the last ones are.
    texts = (read(f"{BOOKS_DIR}/{year}/books-{year}.json") for year in (args.today.year, args.today.year - 1))
    books = next((json.loads(text) for text in texts if text), None)
    if books is None:
        raise ValueError("no finance books found; run finance_books_sync.py first")
    cells = None
    if not args.no_cells:
        cells = connect.read_cells(open_registry)
    country = status.tax_profile(profile)
    due = status.due_rows(country, profile, args.today, args.today + dt.timedelta(days=366))
    csvs = {}
    for name in ("contracts", "documents"):
        try:
            csvs[name] = status.rows_of(read(f"{STORE_DIR}/{name}.csv") or "")
        except ValueError as error:
            raise ValueError(f"{name}.csv: {error}") from None
    pages = {"STATUS.md": status.page(books, profile, country, args.today, cells=cells, due=due, **csvs), "due-dates.csv": status.due_csv(due)}
    out = args.out or Path.home() / ".local" / "state" / "finance-os"
    for name, text in pages.items():
        write_private(out / name, text)
    unread = [name for name, got in (cells or {}).items() if got["rows"] is None]
    print(f"finance-os status: {len(due)} due dates, books to {books['as_of']}, registries not read: {', '.join(unread) or 'none'} -> {out}")
    if args.publish:
        written = []
        for name, text in pages.items():
            path = f"{STORE_DIR}/{name}"
            current = store.get(path)
            if not current or current[0] != text.encode():
                store.put(path, text.encode(), if_version=current[1] if current else 0)
                written.append(name)
        print("  published: " + (", ".join(written) or "nothing changed"))
    return 1 if any(dec(c["difference"]) for c in books["reconciliation"]) else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    date = dt.date.fromisoformat

    def command(name: str, run: Any) -> argparse.ArgumentParser:
        sub = commands.add_parser(name)
        sub.set_defaults(run=run)
        sub.add_argument("--today", type=date, default=dt.datetime.now(BANGKOK).date())
        return sub

    command("check", command_check).add_argument("--write", action="store_true", help="write the blank documents and example packs again")
    sub = command("demo", command_demo)
    sub.add_argument("names", nargs="*")
    sub.add_argument("--out", type=Path)
    command("chart", command_chart).add_argument("kind", nargs="?")
    sub = command("classify", command_classify)
    sub.add_argument("text")
    sub.add_argument("--direction", choices=("in", "out"), required=True)
    sub = command("calendar", command_calendar)
    sub.add_argument("country")
    sub.add_argument("--facts", default="")
    sub.add_argument("--from", dest="start", type=date)
    sub.add_argument("--until", type=date)
    sub.add_argument("--csv", action="store_true")
    sub = command("document", command_document)
    sub.add_argument("kind", help="invoice, receipt, quotation, ... (infra/templates/finance-os/documents/documents.yaml)")
    sub.add_argument("--lang", choices=("th", "en"), default="th")
    sub.add_argument("--country", default="TH")
    sub.add_argument("--data", type=Path)
    sub = command("register", command_register)
    sub.add_argument("file", type=Path)
    sub.add_argument("--country", default="TH")
    sub = command("erp", command_erp)
    sub.add_argument("file", type=Path)
    sub.add_argument("--until", type=date)
    sub = command("status", command_status)
    sub.add_argument("--folder", type=Path, help="read a copy of the knowledge store here and not the store")
    sub.add_argument("--no-cells", action="store_true", help="leave the finance registry out")
    sub.add_argument("--out", type=Path)
    sub.add_argument("--publish", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.run(args)
    except ValueError as error:
        print(f"finance-os: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
