#!/usr/bin/env python3
"""CRM ledger token: the owner-cli automation token behind the edge gateway, else the CRM owner token."""

from __future__ import annotations

import importlib.util
import io
import json
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "infra" / "scripts" / "utils"))

import crm_ledger  # noqa: E402
from task_store import ClientConfigError  # noqa: E402

JWT = "eyJhbGciOiJSUzI1NiJ9." + "a" * 900 + "." + "b" * 300  # longer than the old 512-character cap
GATEWAY = "https://gateway.bookchaowalit.com/v1/crm-income"
STATIC = {"EMPIRE_CRM_LEDGER_TOKEN": "static-crm-owner-token-value"}


def test_delivery_cli() -> None:
    path = ROOT / "infra/scripts/cli/ledger-cli.py"
    spec = importlib.util.spec_from_file_location("ledger_cli", path)
    assert spec is not None and spec.loader is not None
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    client = crm_ledger.CrmLedger("http://127.0.0.1", STATIC["EMPIRE_CRM_LEDGER_TOKEN"])
    report = {"status": "pending", "reason": "no_live_activity"}
    with (
        patch.object(cli, "open_crm_ledger", return_value=client),
        patch.object(client, "_call", return_value=report) as call,
        redirect_stdout(io.StringIO()) as output,
    ):
        assert cli.main(["--json", "stripe-delivery"]) == 0
        call.assert_called_once_with("GET", "/stripe-delivery")
        assert json.loads(output.getvalue()) == report
    for error, expected in ((ClientConfigError("synthetic-private-detail"), 3),
                            (crm_ledger.LedgerError(404, "synthetic-private-detail"), 3),
                            (crm_ledger.LedgerError(401, "synthetic-private-detail"), 1)):
        with (
            patch.object(cli, "open_crm_ledger", side_effect=error),
            redirect_stderr(io.StringIO()) as stderr,
        ):
            assert cli.main(["--json", "stripe-delivery"]) == expected
            assert "synthetic-private-detail" not in stderr.getvalue()


def main() -> int:
    original = crm_ledger.automation_token
    try:
        crm_ledger.automation_token = lambda name: JWT if name == "owner-cli" else ""
        assert crm_ledger.ledger_token(STATIC, url=GATEWAY) == JWT
        direct = "https://crm-api-production-19fd.up.railway.app"
        assert crm_ledger.ledger_token(STATIC, url=direct) == STATIC["EMPIRE_CRM_LEDGER_TOKEN"]

        def missing(name):
            raise RuntimeError("no token for automation 'owner-cli'")

        crm_ledger.automation_token = missing
        try:
            crm_ledger.ledger_token({}, url=GATEWAY)
            raise AssertionError("a gateway URL without an owner-cli token must fail")
        except ClientConfigError:
            pass

        crm_ledger.automation_token = lambda name: "bad token with spaces"
        try:
            crm_ledger.ledger_token({}, url=GATEWAY)
            raise AssertionError("a malformed token must be refused")
        except ClientConfigError as exc:
            assert "bad token" not in str(exc)
    finally:
        crm_ledger.automation_token = original
    test_delivery_cli()
    print("✅ crm ledger token and Stripe delivery probe checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
