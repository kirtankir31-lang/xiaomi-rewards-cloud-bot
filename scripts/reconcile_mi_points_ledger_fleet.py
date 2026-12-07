#!/usr/bin/env python3
"""Atomically reconcile owner-verified Mi Points ledgers for multiple accounts.

Input JSON format:
{
  "reconciliations": [
    {
      "account_id": 2,
      "year": 2026,
      "credited_points_through_date": 180,
      "reconciled_through": "2026-12-06",
      "source": "Xiaomi account transaction history checked on 2026-12-07",
      "current_balance_points": 700,
      "verified_point_lots": [
        {
          "credited_on": "2026-11-28",
          "remaining_points": 700,
          "expires_on": "2027-11-30",
          "source": "Xiaomi points/expiry history"
        }
      ]
    }
  ]
}

Every value must come from the relevant Xiaomi account records. The annual
baseline is the total points credited during that calendar year through the
completed-day cutoff; it is NOT the wallet balance. Point lots must represent
the complete remaining wallet inventory and sum exactly to the current wallet.
The command validates all entries in memory before making any write. It is a
dry run unless --apply is supplied, and apply creates one backup and writes
the reconciled fleet state atomically.
"""
from __future__ import annotations

import argparse
import copy
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import tempfile
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import mi_points_ledger


try:
    IST = ZoneInfo("Asia/Kolkata")
except ZoneInfoNotFoundError:
    # India has no daylight-saving changes; fixed offset is a safe fallback.
    IST = timezone(timedelta(hours=5, minutes=30))


MAX_WALLET_POINTS = 5000


RECONCILIATION_FIELDS = {
    "account_id",
    "year",
    "credited_points_through_date",
    "reconciled_through",
    "source",
    "current_balance_points",
    "verified_point_lots",
}


def _fresh_saved_wallet(account: dict[str, Any], *, today_ist: date, account_id: int) -> int:
    """Require an exact current saved wallet and same-India-day observation."""
    balance = account.get("last_known_points")
    if type(balance) is not int or not 0 <= balance <= MAX_WALLET_POINTS:
        raise ValueError(
            f"Account {account_id}: saved wallet balance is missing or outside 0–5,000."
        )

    observed_raw = account.get("points_updated_utc")
    if not isinstance(observed_raw, str) or not observed_raw.strip():
        raise ValueError(
            f"Account {account_id}: wallet observation timestamp is missing; "
            "run a fresh read-only diagnostic."
        )
    try:
        observed_at = datetime.fromisoformat(
            observed_raw.strip().replace("Z", "+00:00")
        )
    except ValueError as exc:
        raise ValueError(
            f"Account {account_id}: saved wallet observation timestamp is invalid."
        ) from exc
    if observed_at.tzinfo is None:
        observed_at = observed_at.replace(tzinfo=timezone.utc)
    if observed_at.astimezone(IST).date() != today_ist:
        raise ValueError(
            f"Account {account_id}: saved wallet was not observed on {today_ist}; "
            "run a fresh read-only diagnostic before reconciling."
        )
    return balance


def reconcile_fleet_state_file(
    state_file: Path,
    *,
    reconciliations: list[dict[str, Any]],
    confirm_point_lots_reconciled: bool,
    as_of_date: date | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    """Validate a set of owner-supplied records, then optionally write once."""
    if confirm_point_lots_reconciled is not True:
        raise ValueError(
            "Explicit confirmation is required that every supplied account's "
            "remaining point lots and expiry dates were checked against Xiaomi records."
        )
    if not isinstance(reconciliations, list) or not reconciliations:
        raise ValueError("reconciliations must be a non-empty JSON array.")
    if not state_file.is_file():
        raise FileNotFoundError(f"Manager state file not found: {state_file}")

    today_ist = as_of_date or datetime.now(IST).date()
    try:
        parsed_state = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Unable to read valid manager state JSON: {exc}") from exc
    if not isinstance(parsed_state, dict) or not isinstance(parsed_state.get("accounts"), dict):
        raise ValueError("Manager state has no valid accounts object.")

    # Work on a deep copy: even a late validation failure must leave the loaded
    # state and the on-disk file unchanged.
    working_state = copy.deepcopy(parsed_state)
    seen_accounts: set[int] = set()
    results: list[dict[str, Any]] = []

    for index, record in enumerate(reconciliations, start=1):
        if not isinstance(record, dict):
            raise ValueError(f"Entry {index}: each reconciliation must be a JSON object.")
        if set(record) != RECONCILIATION_FIELDS:
            missing = sorted(RECONCILIATION_FIELDS - set(record))
            extra = sorted(set(record) - RECONCILIATION_FIELDS)
            raise ValueError(
                f"Entry {index}: schema mismatch; missing={missing}, extra={extra}."
            )

        account_id = record["account_id"]
        year = record["year"]
        credited = record["credited_points_through_date"]
        current_balance = record["current_balance_points"]
        if type(account_id) is not int or account_id not in range(1, 10):
            raise ValueError(f"Entry {index}: account_id must be an integer from 1 to 9.")
        if account_id in seen_accounts:
            raise ValueError(f"Account {account_id}: duplicate reconciliation entry.")
        seen_accounts.add(account_id)
        if type(year) is not int or year < 2000:
            raise ValueError(f"Account {account_id}: year must be a valid integer year.")
        if type(credited) is not int or not 0 <= credited <= mi_points_ledger.ANNUAL_ACCUMULATION_CAP:
            raise ValueError(
                f"Account {account_id}: credited_points_through_date must be between 0 and 5,000."
            )
        if type(current_balance) is not int or not 0 <= current_balance <= mi_points_ledger.MAX_WALLET_BALANCE:
            raise ValueError(
                f"Account {account_id}: current_balance_points must be between 0 and 5,000."
            )
        if not isinstance(record["source"], str) or not record["source"].strip():
            raise ValueError(f"Account {account_id}: a non-empty source is required.")
        if not isinstance(record["verified_point_lots"], list):
            raise ValueError(f"Account {account_id}: verified_point_lots must be an array.")

        try:
            through_date = date.fromisoformat(record["reconciled_through"])
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"Account {account_id}: reconciled_through must use YYYY-MM-DD."
            ) from exc
        if through_date.year != year:
            raise ValueError(
                f"Account {account_id}: reconciled_through must belong to year {year}."
            )
        if through_date >= today_ist:
            raise ValueError(
                f"Account {account_id}: reconcile only through a completed previous "
                f"India date; today is {today_ist}."
            )

        key = str(account_id)
        account = working_state["accounts"].get(key)
        if not isinstance(account, dict):
            raise ValueError(f"Account {account_id}: account is missing from manager state.")

        saved_balance = _fresh_saved_wallet(
            account, today_ist=today_ist, account_id=account_id
        )
        if saved_balance != current_balance:
            raise ValueError(
                f"Account {account_id}: supplied wallet {current_balance} does not match "
                f"fresh saved balance {saved_balance}."
            )

        try:
            mi_points_ledger.ensure_account_ledger(account, through_date)
            mi_points_ledger.reconcile_calendar_year(
                account,
                year=year,
                credited_points_before_tracking=credited,
                reconciled_through=through_date,
                source=record["source"],
                current_balance_points=current_balance,
                verified_point_lots=record["verified_point_lots"],
                point_lots_as_of=today_ist,
            )
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Account {account_id}: {exc}") from exc

        year_state = account["mi_points_ledger"]["calendar_years"][str(year)]
        results.append({
            "account_id": account_id,
            "year": year,
            "current_balance_points": current_balance,
            "credited_points_through_date": year_state["baseline_credited_points"],
            "reconciled_through": year_state["reconciled_through_date"],
            "verified_point_lot_count": len(
                account["mi_points_ledger"].get("verified_point_lots", [])
            ),
            "point_lots_reconciled": account["mi_points_ledger"]["point_lots_reconciled"],
            "baseline_verified": year_state["baseline_verified"],
        })

    backup_path: str | None = None
    if apply:
        stamp = datetime.now(IST).strftime("%Y%m%dT%H%M%S%f")
        backup = state_file.with_name(
            f"{state_file.name}.pre-fleet-reconcile.{stamp}.bak"
        )
        temporary_path: Path | None = None
        try:
            shutil.copy2(state_file, backup)
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=state_file.parent,
                prefix=f".{state_file.name}.",
                suffix=".tmp",
                delete=False,
            ) as temporary:
                temporary.write(
                    json.dumps(working_state, indent=2, ensure_ascii=False) + "\n"
                )
                temporary.flush()
                os.fsync(temporary.fileno())
                temporary_path = Path(temporary.name)
            os.replace(temporary_path, state_file)
            backup_path = str(backup)
        except Exception:
            if temporary_path is not None:
                try:
                    temporary_path.unlink(missing_ok=True)
                except OSError:
                    pass
            raise

    return {
        "applied": bool(apply),
        "as_of_date": today_ist.isoformat(),
        "account_count": len(results),
        "accounts": results,
        "backup_path": backup_path,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--state-file",
        type=Path,
        default=Path("data/multi_account_state.json"),
    )
    parser.add_argument(
        "--reconciliation-json",
        type=Path,
        required=True,
        help="JSON file containing a top-level reconciliations array for one or more accounts.",
    )
    parser.add_argument(
        "--confirm-point-lots-reconciled",
        action="store_true",
        help="Confirm all included remaining point lots and expiry dates were checked against Xiaomi records.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write only after all entries validate. Without this flag, run a dry-run.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        payload = json.loads(args.reconciliation_json.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or set(payload) != {"reconciliations"}:
            raise ValueError("Input JSON must contain exactly one top-level 'reconciliations' array.")
        result = reconcile_fleet_state_file(
            args.state_file,
            reconciliations=payload["reconciliations"],
            confirm_point_lots_reconciled=args.confirm_point_lots_reconciled,
            apply=args.apply,
        )
    except Exception as exc:
        parser.error(f"{type(exc).__name__}: {exc}")

    mode = "APPLIED" if result["applied"] else "DRY RUN VALIDATED"
    print(f"{mode}: {result['account_count']} account(s), wallet inventory date {result['as_of_date']}.")
    for item in result["accounts"]:
        print(
            f"Account {item['account_id']} / {item['year']}: "
            f"baseline={item['credited_points_through_date']}, "
            f"wallet={item['current_balance_points']}, "
            f"lots={item['verified_point_lot_count']}, "
            f"through={item['reconciled_through']}."
        )
    if result["applied"]:
        print(f"Single pre-reconciliation backup: {result['backup_path']}")
    else:
        print("No state file was changed. Review every account, then rerun with --apply to save.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
