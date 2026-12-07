#!/usr/bin/env python3
"""Owner-operated CLI for recording Mi Points cancellation restorations and expiry events.

Operates on ``data/multi_account_state.json`` with dry-run by default and explicit ``--apply``
for atomic disk replacement with timestamped backup and SHA-256 optimistic concurrency guard:

1. ``cancellation``: records an owner-verified Xiaomi order cancellation restoration via
   ``mi_points_ledger.record_redemption_cancellation()``, shrinking net redeemed capacity
   without ever creating new gross calendar-year earned credits.
2. ``expiry``: records an owner-verified Xiaomi point expiry event via
   ``mi_points_ledger.record_point_expiry_event()``, never creating earned credits, never
   reopening redemption capacity, and never inferring expiry merely from estimated dates.
"""
from __future__ import annotations

import argparse
import copy
from datetime import date, datetime
import json
from pathlib import Path
import sys
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import mi_points_ledger
from scripts._state_file_safety import (
    IST,
    atomic_write_json_with_backup,
    load_verified_state_file,
    require_fresh_wallet_snapshot,
)


def _validate_lot_confirmation_flags(
    point_lots: list[dict[str, Any]] | None,
    confirm_point_lots_reconciled: bool,
) -> None:
    if point_lots is not None and not confirm_point_lots_reconciled:
        raise ValueError(
            "Remaining point lots were supplied without --confirm-point-lots-reconciled. "
            "Verify Xiaomi's credit/expiry records before confirming reconciled lots."
        )
    if confirm_point_lots_reconciled and point_lots is None:
        raise ValueError("--confirm-point-lots-reconciled requires --point-lots-json.")


def _stage_account_for_event(
    state_file: Path,
    *,
    account_id: int,
    event_day: date,
    today_ist: date,
    balance_after: int,
    action_description: str,
) -> tuple[dict[str, Any], dict[str, Any], str]:
    if account_id not in range(1, 10):
        raise ValueError("account_id must be between 1 and 9.")
    if event_day > today_ist:
        raise ValueError("Event date cannot be in the future.")

    original_state, expected_sha256 = load_verified_state_file(state_file)
    key = str(account_id)
    if key not in original_state["accounts"] or not isinstance(original_state["accounts"][key], dict):
        raise ValueError(f"Account {account_id} does not exist in manager state.")

    staged_state = copy.deepcopy(original_state)
    staged_account = staged_state["accounts"][key]
    require_fresh_wallet_snapshot(
        staged_account,
        expected_balance_after=balance_after,
        today_ist=today_ist,
        action_description=action_description,
        after_flag_name="--balance-after",
    )
    return staged_state, staged_account, expected_sha256


def record_cancellation_in_state_file(
    state_file: Path,
    *,
    account_id: int,
    cancelled_on: str | date,
    original_transaction_id: str,
    cancellation_id: str,
    restored_points: int,
    balance_before: int,
    balance_after: int,
    source: str,
    cancelled_at: str | None = None,
    verified_post_cancellation_lots: list[dict[str, Any]] | None = None,
    confirm_point_lots_reconciled: bool = False,
    as_of_date: date | None = None,
    apply: bool = False,
    _before_replace_hook: Callable[[Path], None] | None = None,
) -> dict[str, Any]:
    """Validate and optionally apply one owner-verified redemption cancellation."""
    if not isinstance(cancellation_id, str) or not cancellation_id.strip():
        raise ValueError("--cancellation-id must be a non-empty unique identifier.")
    today_ist = as_of_date or datetime.now(IST).date()
    cancel_day = mi_points_ledger._parse_date(cancelled_on)
    _validate_lot_confirmation_flags(verified_post_cancellation_lots, confirm_point_lots_reconciled)

    staged_state, staged_account, expected_sha256 = _stage_account_for_event(
        state_file,
        account_id=account_id,
        event_day=cancel_day,
        today_ist=today_ist,
        balance_after=balance_after,
        action_description="confirming the Xiaomi cancellation restoration",
    )

    recorded = mi_points_ledger.record_redemption_cancellation(
        staged_account,
        cancelled_on=cancel_day,
        original_transaction_id=original_transaction_id,
        restored_points=restored_points,
        balance_before=balance_before,
        balance_after=balance_after,
        source=source,
        cancellation_id=cancellation_id,
        cancelled_at=cancelled_at,
        verified_post_cancellation_lots=verified_post_cancellation_lots,
    )

    backup_path: str | None = None
    if apply and recorded["recorded"]:
        backup_path = atomic_write_json_with_backup(
            state_file,
            staged_state,
            expected_sha256=expected_sha256,
            backup_tag="pre-cancellation",
            _before_replace_hook=_before_replace_hook,
        )

    ledger = staged_account[mi_points_ledger.LEDGER_KEY]
    cycle_info, _ = mi_points_ledger._verified_year_cycle_movements(
        ledger, year=today_ist.year, through_date=today_ist
    )
    return {
        "event_type": "cancellation",
        "account_id": account_id,
        "recorded": recorded["recorded"],
        "reason": recorded.get("reason"),
        "cancellation": recorded["cancellation"],
        "point_lots_reconciled": bool(ledger.get("point_lots_reconciled")),
        "verified_net_redeemed_points": (
            cycle_info["net_redeemed_points"] if cycle_info is not None else None
        ),
        "remaining_points_to_5000": max(0, 5000 - balance_after),
        "_applied": bool(apply and recorded["recorded"]),
        "_apply_requested": bool(apply),
        "_backup_path": backup_path,
    }


def record_expiry_in_state_file(
    state_file: Path,
    *,
    account_id: int,
    expired_on: str | date,
    expiry_id: str,
    expired_points: int,
    balance_before: int,
    balance_after: int,
    source: str,
    expiry_evidence_basis: str = "exact_xiaomi_record",
    verified_post_expiry_lots: list[dict[str, Any]] | None = None,
    confirm_point_lots_reconciled: bool = False,
    as_of_date: date | None = None,
    apply: bool = False,
    _before_replace_hook: Callable[[Path], None] | None = None,
) -> dict[str, Any]:
    """Validate and optionally apply one owner-verified Mi Points expiry event."""
    if not isinstance(expiry_id, str) or not expiry_id.strip():
        raise ValueError("--expiry-id must be a non-empty unique identifier.")
    today_ist = as_of_date or datetime.now(IST).date()
    expiry_day = mi_points_ledger._parse_date(expired_on)
    _validate_lot_confirmation_flags(verified_post_expiry_lots, confirm_point_lots_reconciled)

    staged_state, staged_account, expected_sha256 = _stage_account_for_event(
        state_file,
        account_id=account_id,
        event_day=expiry_day,
        today_ist=today_ist,
        balance_after=balance_after,
        action_description="confirming the Xiaomi point expiry event",
    )

    recorded = mi_points_ledger.record_point_expiry_event(
        staged_account,
        expired_on=expiry_day,
        expired_points=expired_points,
        balance_before=balance_before,
        balance_after=balance_after,
        source=source,
        expiry_id=expiry_id,
        expiry_evidence_basis=expiry_evidence_basis,
        verified_post_expiry_lots=verified_post_expiry_lots,
    )

    backup_path: str | None = None
    if apply and recorded["recorded"]:
        backup_path = atomic_write_json_with_backup(
            state_file,
            staged_state,
            expected_sha256=expected_sha256,
            backup_tag="pre-expiry",
            _before_replace_hook=_before_replace_hook,
        )

    ledger = staged_account[mi_points_ledger.LEDGER_KEY]
    lots = ledger.get("verified_point_lots") or []
    exact_lots = sum(1 for item in lots if isinstance(item, dict) and item.get("expiry_date_is_estimate") is False)
    estimated_lots = sum(1 for item in lots if isinstance(item, dict) and item.get("expiry_date_is_estimate") is True)
    return {
        "event_type": "expiry",
        "account_id": account_id,
        "recorded": recorded["recorded"],
        "reason": recorded.get("reason"),
        "expiry": recorded["expiry"],
        "point_lots_reconciled": bool(ledger.get("point_lots_reconciled")),
        "exact_expiry_lot_count": exact_lots,
        "estimated_expiry_lot_count": estimated_lots,
        "remaining_points_to_5000": max(0, 5000 - balance_after),
        "_applied": bool(apply and recorded["recorded"]),
        "_apply_requested": bool(apply),
        "_backup_path": backup_path,
    }


def _add_shared_args(subparser: argparse.ArgumentParser) -> None:
    subparser.add_argument("--state-file", type=Path, default=Path("data/multi_account_state.json"))
    subparser.add_argument("--account-id", type=int, required=True, choices=range(1, 10))
    subparser.add_argument("--balance-before", type=int, required=True, help="Wallet balance immediately before event")
    subparser.add_argument(
        "--balance-after",
        type=int,
        required=True,
        help="Wallet balance immediately after event; must match fresh saved state.",
    )
    subparser.add_argument("--source", required=True, help="Owner-verifiable Xiaomi cancellation/expiry reference")
    subparser.add_argument(
        "--point-lots-json",
        type=Path,
        default=None,
        help="Optional JSON array of verified remaining point lots summing to --balance-after",
    )
    subparser.add_argument(
        "--confirm-point-lots-reconciled",
        action="store_true",
        help="Required when supplying --point-lots-json to mark remaining point lots reconciled.",
    )
    subparser.add_argument(
        "--apply",
        action="store_true",
        help="Write the validated event atomically with backup. Default is dry run.",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="event_type", required=True)

    cancel = subparsers.add_parser(
        "cancellation",
        help="Record an owner-verified Xiaomi redemption cancellation restoration.",
    )
    _add_shared_args(cancel)
    cancel.add_argument("--cancelled-on", required=True, help="ISO cancellation date YYYY-MM-DD (<= today IST)")
    cancel.add_argument(
        "--cancelled-at",
        default=None,
        help="Optional timezone-aware ISO datetime (e.g. 2027-08-08T14:30:00+05:30)",
    )
    cancel.add_argument("--original-transaction-id", required=True, help="Original redemption transaction_id")
    cancel.add_argument("--cancellation-id", required=True, help="Unique Xiaomi cancellation/restoration ID")
    cancel.add_argument("--restored-points", type=int, required=True, help="Positive integer points restored")

    expiry = subparsers.add_parser(
        "expiry",
        help="Record an owner-verified Xiaomi point expiry event (never inferred from estimates alone).",
    )
    _add_shared_args(expiry)
    expiry.add_argument("--expired-on", required=True, help="ISO expiry date YYYY-MM-DD (<= today IST)")
    expiry.add_argument("--expiry-id", required=True, help="Unique Xiaomi expiry event ID")
    expiry.add_argument("--expired-points", type=int, required=True, help="Positive integer points expired")
    expiry.add_argument(
        "--expiry-evidence-basis",
        required=True,
        choices=("exact_xiaomi_record", "estimated_date_elapsed"),
        help="Must be 'exact_xiaomi_record' confirmed in Xiaomi history; estimated expiry elapse is rejected.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        lots = (
            json.loads(args.point_lots_json.read_text(encoding="utf-8"))
            if args.point_lots_json is not None
            else None
        )
        if args.event_type == "cancellation":
            result = record_cancellation_in_state_file(
                args.state_file,
                account_id=args.account_id,
                cancelled_on=args.cancelled_on,
                original_transaction_id=args.original_transaction_id,
                cancellation_id=args.cancellation_id,
                restored_points=args.restored_points,
                balance_before=args.balance_before,
                balance_after=args.balance_after,
                source=args.source,
                cancelled_at=args.cancelled_at,
                verified_post_cancellation_lots=lots,
                confirm_point_lots_reconciled=args.confirm_point_lots_reconciled,
                apply=args.apply,
            )
            row = result["cancellation"]
            if result["_applied"]:
                print(
                    f"APPLIED cancellation account {result['account_id']}: restored {row['restored_points']} pts "
                    f"({row['balance_before']} -> {row['balance_after']}) on {row['cancelled_on']}; "
                    f"orig_tx={row['original_transaction_id']}; cancellation_id={row['cancellation_id']}; "
                    f"net_redeemed_points={result['verified_net_redeemed_points']}; "
                    f"point_lots_reconciled={result['point_lots_reconciled']}."
                )
                print(f"Pre-cancellation backup: {result['_backup_path']}")
            elif result["_apply_requested"] and not result["recorded"]:
                print(
                    f"UNCHANGED ({result['reason']}) account {result['account_id']}: "
                    f"cancellation_id={row['cancellation_id']} already recorded identically."
                )
            else:
                mode_note = (
                    f"duplicate_idempotent ({result['reason']})" if not result["recorded"] else "would record cancellation"
                )
                print(
                    f"DRY RUN VALIDATED account {result['account_id']}: {mode_note} {row['restored_points']} pts "
                    f"({row['balance_before']} -> {row['balance_after']}) on {row['cancelled_on']}; "
                    f"orig_tx={row['original_transaction_id']}; cancellation_id={row['cancellation_id']}; "
                    f"net_redeemed_points={result['verified_net_redeemed_points']}; "
                    f"point_lots_reconciled={result['point_lots_reconciled']}."
                )
                print("No state file was changed. Review the values, then rerun with --apply to save.")
        else:
            result = record_expiry_in_state_file(
                args.state_file,
                account_id=args.account_id,
                expired_on=args.expired_on,
                expiry_id=args.expiry_id,
                expired_points=args.expired_points,
                balance_before=args.balance_before,
                balance_after=args.balance_after,
                source=args.source,
                expiry_evidence_basis=args.expiry_evidence_basis,
                verified_post_expiry_lots=lots,
                confirm_point_lots_reconciled=args.confirm_point_lots_reconciled,
                apply=args.apply,
            )
            row = result["expiry"]
            if result["_applied"]:
                print(
                    f"APPLIED expiry account {result['account_id']}: expired {row['expired_points']} pts "
                    f"({row['balance_before']} -> {row['balance_after']}) on {row['expired_on']}; "
                    f"expiry_id={row['expiry_id']}; basis={row.get('expiry_evidence_basis')}; "
                    f"point_lots_reconciled={result['point_lots_reconciled']}."
                )
                print(f"Pre-expiry backup: {result['_backup_path']}")
            elif result["_apply_requested"] and not result["recorded"]:
                print(
                    f"UNCHANGED ({result['reason']}) account {result['account_id']}: "
                    f"expiry_id={row['expiry_id']} already recorded identically."
                )
            else:
                mode_note = (
                    f"duplicate_idempotent ({result['reason']})" if not result["recorded"] else "would record expiry"
                )
                print(
                    f"DRY RUN VALIDATED account {result['account_id']}: {mode_note} {row['expired_points']} pts "
                    f"({row['balance_before']} -> {row['balance_after']}) on {row['expired_on']}; "
                    f"expiry_id={row['expiry_id']}; basis={row.get('expiry_evidence_basis')}; "
                    f"point_lots_reconciled={result['point_lots_reconciled']}."
                )
                print("No state file was changed. Review the values, then rerun with --apply to save.")
    except Exception as exc:
        parser.error(f"{type(exc).__name__}: {exc}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
