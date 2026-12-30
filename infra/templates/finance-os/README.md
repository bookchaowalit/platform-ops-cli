# Finance OS: standard templates for finance, accounting and administration

Made-up data only: this repository is public. Real books, registers and the owner's facts live in the private knowledge
store. Tax content was summarised by AI from the linked official pages on 2026-12-31. It is not advice, and no accountant
has checked it yet. The program files no tax, pays nothing and changes no ledger or registry row.

| Need | Where |
|---|---|
| Chart of accounts, and what each business type adds | `chart.yaml`, `business-types.yaml` |
| Which account an income or cost line belongs to | `classification.yaml` |
| Rates, tax point, withholding, asset lives, retention and due dates of a country, each with its source | `countries/<code>.yaml` |
| Blank documents, Thai and English (generated from `documents.yaml`) | `documents/` |
| Registers: receivables, payables, subscriptions, assets, stock, contracts, documents, bank statement, budget | `registers/` |
| Ten made-up companies, one for each business type, with the figures expected by hand | `scenarios/` |
| Their management packs (generated) | `examples/` |
| A backup written by the shop ERP's own code from made-up data | `scenarios/erp-backup.json` |

```bash
F="python3 infra/scripts/cli/finance-os-cli.py"
$F check                       # data, examples, and rates that end soon
$F demo                        # the ten companies
$F calendar TH --facts legal_form=sole,vat_registered=false
$F document quotation --lang th
$F erp backup.json             # the shop ERP as double entry
$F status                      # the owner's page (private; --publish writes it to the knowledge store)
```

## How the parts connect

* Shop ERP -> `erp`: papers, counter sales, stock moves and withholding certificates become double entry. It has no supplier
  bills or bank lines, so the command lists what a person must add.
* Finance books (`finance_books_sync.py`) -> `status`: figures, control sums and repeated costs, unchanged.
* Finance registry (cells) -> `status`: list calls only. A cell that is down is shown as not read, never as empty.
* `status --publish` writes STATUS.md and due-dates.csv under `projects/money/finance/operating-system/` and nothing else.

## Keeping it right

* A rate has the days it is valid. After its end the program refuses to calculate and `check` says ENDED: read the law, add a row.
* `checked: search` marks a fact seen only in search results. Open its page before anyone relies on it.
* Public holidays are not in the data. A due date near one needs a second look.
* Not computed: personal allowances, state, local and social taxes other than German trade tax, group and transfer rules, payroll rates.
* A new country is one YAML file; a new business type is one entry and one scenario with figures by hand.
