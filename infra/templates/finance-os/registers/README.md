# Registers

One CSV for each register. Copy the header, keep one row for each thing. The rows here are made up.
Dates are YYYY-MM-DD and amounts are plain numbers. Keep real ones in a private place, never in this repository.

| File | One row is | Read by |
|---|---|---|
| `receivables.csv`, `payables.csv` | an invoice sent, a bill received | `registers.aging` |
| `subscriptions.csv` | a service paid again and again (interval: weekly, monthly, quarterly, yearly, one_time, usage) | `registers.subscription_costs` |
| `assets.csv` | a thing that lasts | `assets.depreciation` |
| `stock-movements.csv` | goods in, out, or counted | `inventory.Stock` |
| `contracts.csv` | an agreement (status: draft, active, ended) | `registers.check_contracts` |
| `documents.csv` | a paper or file that must be kept | `registers.check_documents` |
| `bank-statement.csv` | a line of the bank statement | `reconcile.reconcile` |
| `budget.csv` | the plan of an account for a month | `planning.budget_check` |

`python3 infra/scripts/cli/finance-os-cli.py register <file.csv> --today YYYY-MM-DD` reads one and says what needs attention.
