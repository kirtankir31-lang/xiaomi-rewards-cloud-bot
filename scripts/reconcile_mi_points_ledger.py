#!/usr/bin/env python3
"""Owner-confirmed reconciliation utility for one Xiaomi account's Mi Points ledger.

The supplied annual baseline must be total points credited during the selected
calendar year through the reconciliation date (not the current wallet balance).
The point-lots JSON must list each remaining credit lot as {credited_on, remaining_points}; optional expires_on can supply the exact date displayed by Xiaomi.
The lot amounts must sum exactly to the current Xiaomi wallet balance. Use this only
after checking Xiaomi's transaction/expiry records for that account.
"""
from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta, timezone
import json
import os
import shutil
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import mi_points_ledger


try:
    IST = ZoneInfo("Asia/Kolkata")
except ZoneInfoNotFoundError:
    # India has no daylight-saving changes; fixed offset is a safe Windows fallback.
    IST = timezone(timedelta(hours=5, minutes=30))


def reconcile_state_file(
    state_file: Path,
    *,
    account_id: int,
    year: int,
    credited_points_through_date: int,
    reconciled_through: str,
    source: str,
    current_balance_points: int,
    verified_point_lots: list[dict[str, Any]],
    confirm_point_lots_reconciled: bool,
    as_of_date: date | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    if account_id not in range(1, 10):
        raise ValueError("account_id must be between 1 and 9")
    if not confirm_point_lots_reconciled:
        raise ValueError(
            "Point lots are not marked reconciled. Inspect Xiaomi's expiry/credit records "
            "and pass the explicit confirmation only when they are reconciled."
        )
    today_ist = as_of_date or datetime.now(IST).date()
    through_date = date.fromisoformat(reconciled_through)
    if through_date >= today_ist:
        raise ValueError(
            "Reconcile only through a completed previous day. A date-only baseline "
            "cannot safely order credits that may still arrive later today."
        )
    if not state_file.is_file():
        raise FileNotFoundError(f"Manager state file not found: {state_file}")

    state = json.loads(state_file.read_text(encoding="utf-8"))
    if not isinstance(state, dict) or not isinstance(state.get("accounts"), dict):
        raise ValueError("Manager state has no valid accounts object")
    key = str(account_id)
    if key not in state["accounts"] or not isinstance(state["accounts"][key], dict):
        raise ValueError(f"Account {account_id} does not exist in manager state")

    account = state["accounts"][key]
    if int(account.get("last_known_points", -1)) != int(current_balance_points):
        raise ValueError(
            "Current wallet balance differs from saved manager state; run a fresh "
            "read-only diagnostic before reconciling."
        )
    observed_raw = account.get("points_updated_utc")
    if not isinstance(observed_raw, str) or not observed_raw.strip():
        raise ValueError(
            "Saved wallet balance has no observation timestamp; run a fresh read-only diagnostic first."
        )
    try:
        observed_at = datetime.fromisoformat(observed_raw.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(
            "Saved wallet observation timestamp is invalid; run a fresh read-only diagnostic first."
        ) from exc
    if observed_at.tzinfo is None:
        observed_at = observed_at.replace(tzinfo=timezone.utc)
    if observed_at.astimezone(IST).date() != today_ist:
        raise ValueError(
            "Saved wallet balance was not observed on the current India date; run a fresh read-only diagnostic before reconciling."
        )
    mi_points_ledger.ensure_account_ledger(account, reconciled_through)
    mi_points_ledger.reconcile_calendar_year(
        account,
        year=year,
        credited_points_before_tracking=credited_points_through_date,
        reconciled_through=reconciled_through,
        source=source,
        current_balance_points=current_balance_points,
        verified_point_lots=verified_point_lots,
        point_lots_as_of=today_ist,
    )

    backup_path: str | None = None
    if apply:
        stamp = datetime.now(IST).strftime("%Y%m%dT%H%M%S%f")
        backup = state_file.with_name(
            f"{state_file.name}.pre-reconcile.{stamp}.bak"
        )
        shutil.copy2(state_file, backup)
        temporary = state_file.with_suffix(state_file.suffix + ".tmp")
        temporary.write_text(
            json.dumps(state, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, state_file)
        backup_path = str(backup)

    result = dict(account["mi_points_ledger"]["calendar_years"][str(year)])
    result["_applied"] = bool(apply)
    result["_backup_path"] = backup_path
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-file", type=Path, default=Path("data/multi_account_state.json"))
    parser.add_argument("--account-id", type=int, required=True, choices=range(1, 10))
    parser.add_argument("--year", type=int, required=True)
    parser.add_argument(
        "--credited-points-through-date",
        type=int,
        required=True,
        help="Total points credited in this calendar year through --reconciled-through; NOT the current wallet balance.",
    )
    parser.add_argument("--reconciled-through", required=True, help="Completed prior-day ISO date, e.g. yesterday")
    parser.add_argument("--current-balance", type=int, required=True, help="Fresh Xiaomi wallet balance; must match saved state.")
    parser.add_argument("--point-lots-json", type=Path, required=True, help="JSON array with credited_on, remaining_points, and optional exact expires_on for every current point lot.")
    parser.add_argument("--source", required=True, help="Short description of the Xiaomi records checked")
    parser.add_argument(
        "--confirm-point-lots-reconciled",
        action="store_true",
        help="Required confirmation that remaining credit lots and expiry dates were checked.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write the validated reconciliation. Without this flag the command performs a dry run only.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        result = reconcile_state_file(
            args.state_file,
            account_id=args.account_id,
            year=args.year,
            credited_points_through_date=args.credited_points_through_date,
            reconciled_through=args.reconciled_through,
            source=args.source,
            current_balance_points=args.current_balance,
            verified_point_lots=json.loads(args.point_lots_json.read_text(encoding="utf-8")),
            confirm_point_lots_reconciled=args.confirm_point_lots_reconciled,
            apply=args.apply,
        )
    except Exception as exc:
        parser.error(f"{type(exc).__name__}: {exc}")
    if result["_applied"]:
        print(
            f"APPLIED account {args.account_id}: {args.year} annual baseline saved as "
            f"{result['baseline_credited_points']} points through "
            f"{result['reconciled_through_date']}; source={result['baseline_source']}."
        )
        print(f"Pre-reconciliation backup: {result['_backup_path']}")
    else:
        print(
            f"DRY RUN VALIDATED account {args.account_id}: {args.year} baseline would be "
            f"{result['baseline_credited_points']} points through {result['reconciled_through_date']}."
        )
        print("No state file was changed. Review the values, then rerun the same command with --apply to save.")
    print(
        "The ledger release budget remains subject to Xiaomi's policy clarification "
        "and the global adaptive-claims release switch."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
