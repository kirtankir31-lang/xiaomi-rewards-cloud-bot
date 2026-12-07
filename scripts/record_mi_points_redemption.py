#!/usr/bin/env python3
"""Owner-operated redemption recording utility for one Xiaomi account.

Records an actual owner-verified partial or full Mi Points redemption in
``data/multi_account_state.json`` without inventing transactions or fabricating
earned credits. A verified redemption reopens same-calendar-year earning
capacity up to the remaining space below the 5,000-point wallet ceiling while
preserving immutable cumulative calendar-year gross credit history.

Safety guarantees:
- Dry-run by default; requires explicit ``--apply`` to modify disk.
- Requires a fresh saved wallet snapshot matching ``--balance-after`` on the
  current Asia/Kolkata date (run a read-only diagnostic first after redeeming).
- Validates every transaction parameter and optional remaining point-lot JSON
  against an isolated copy before touching the state file.
- Creates a timestamped backup and writes the updated JSON atomically.
"""
from __future__ import annotations

import argparse
import copy
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import mi_points_ledger


try:
    IST = ZoneInfo("Asia/Kolkata")
except ZoneInfoNotFoundError:
    # India has no daylight-saving changes; fixed offset is a safe Windows fallback.
    IST = timezone(timedelta(hours=5, minutes=30))


def _require_fresh_wallet_snapshot(
    account: dict[str, Any],
    *,
    expected_balance_after: int,
    today_ist: date,
) -> None:
    saved_points = account.get("last_known_points")
    if type(saved_points) is not int or saved_points != expected_balance_after:
        raise ValueError(
            "Saved wallet balance does not match --balance-after; run a fresh "
            "read-only diagnostic first after completing the Xiaomi redemption."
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
            "Saved wallet balance was not observed on the current India date; "
            "run a fresh read-only diagnostic before recording a redemption."
        )


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _atomic_write_json_with_backup(
    state_file: Path,
    state: dict[str, Any],
    *,
    expected_sha256: str,
    _before_replace_hook: Callable[[Path], None] | None = None,
) -> str:
    if _file_sha256(state_file) != expected_sha256:
        raise RuntimeError(
            "State file changed concurrently since it was read; aborting without overwriting."
        )
    stamp = datetime.now(IST).strftime("%Y%m%dT%H%M%S%f")
    backup = state_file.with_name(f"{state_file.name}.pre-redemption.{stamp}.bak")
    shutil.copy2(state_file, backup)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{state_file.name}.",
        suffix=".tmp",
        dir=str(state_file.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(state, indent=2, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        if _before_replace_hook is not None:
            _before_replace_hook(state_file)
        if _file_sha256(state_file) != expected_sha256:
            raise RuntimeError(
                "State file changed concurrently since it was read; aborting without overwriting."
            )
        os.replace(tmp_path, state_file)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        if backup.exists():
            backup.unlink(missing_ok=True)
        raise
    return str(backup)


def record_redemption_in_state_file(
    state_file: Path,
    *,
    account_id: int,
    redeemed_on: str | date,
    redeemed_points: int,
    balance_before: int,
    balance_after: int,
    source: str,
    order_reference: str | None = None,
    eligible_items: list[dict[str, Any]] | None = None,
    excluded_items: list[dict[str, Any]] | None = None,
    displayed_max_redeemable_points: int | None = None,
    checkout_evidence_reference: str | None = None,
    checkout_evidence_sha256: str | None = None,
    checkout_evidence_file: Path | None = None,
    transaction_id: str | None = None,
    redeemed_at: str | None = None,
    same_day_order: str | None = None,
    verified_post_redemption_lots: list[dict[str, Any]] | None = None,
    confirm_point_lots_reconciled: bool = False,
    as_of_date: date | None = None,
    apply: bool = False,
    _before_replace_hook: Callable[[Path], None] | None = None,
) -> dict[str, Any]:
    """Validate and optionally apply one owner-verified redemption to manager state."""
    if account_id not in range(1, 10):
        raise ValueError("account_id must be between 1 and 9")
    today_ist = as_of_date or datetime.now(IST).date()
    redemption_day = mi_points_ledger._parse_date(redeemed_on)
    if redemption_day > today_ist:
        raise ValueError("redeemed_on cannot be in the future.")

    if verified_post_redemption_lots is not None and not confirm_point_lots_reconciled:
        raise ValueError(
            "Remaining point lots were supplied without --confirm-point-lots-reconciled. "
            "Check Xiaomi's credit/expiry records before confirming reconciled lots."
        )
    if confirm_point_lots_reconciled and verified_post_redemption_lots is None:
        raise ValueError(
            "--confirm-point-lots-reconciled requires --point-lots-json."
        )

    if not state_file.is_file():
        raise FileNotFoundError(f"Manager state file not found: {state_file}")

    original_bytes = state_file.read_bytes()
    expected_sha256 = hashlib.sha256(original_bytes).hexdigest()
    original_state = json.loads(original_bytes.decode("utf-8"))
    if not isinstance(original_state, dict) or not isinstance(original_state.get("accounts"), dict):
        raise ValueError("Manager state has no valid accounts object")

    key = str(account_id)
    if key not in original_state["accounts"] or not isinstance(original_state["accounts"][key], dict):
        raise ValueError(f"Account {account_id} does not exist in manager state")

    staged_state = copy.deepcopy(original_state)
    staged_account = staged_state["accounts"][key]
    _require_fresh_wallet_snapshot(
        staged_account,
        expected_balance_after=balance_after,
        today_ist=today_ist,
    )

    resolved_evidence_sha256 = checkout_evidence_sha256
    if apply and checkout_evidence_file is None:
        raise ValueError(
            "Persistent --apply requires --checkout-evidence-file pointing to an existing readable "
            "checkout screenshot or receipt; a manual SHA-256 digest cannot substitute for the file."
        )
    if checkout_evidence_file is not None:
        evidence_path = Path(checkout_evidence_file)
        if not evidence_path.is_file():
            raise ValueError(
                f"Checkout evidence file not found: {evidence_path}"
            )
        try:
            evidence_bytes = evidence_path.read_bytes()
        except OSError as exc:
            raise ValueError(
                f"Checkout evidence file is not readable: {evidence_path} ({exc})"
            ) from exc
        if not evidence_bytes:
            raise ValueError(f"Checkout evidence file is empty: {evidence_path}")
        computed_evidence_sha256 = hashlib.sha256(evidence_bytes).hexdigest()
        if resolved_evidence_sha256 is not None:
            if not isinstance(resolved_evidence_sha256, str) or (
                resolved_evidence_sha256.strip().lower() != computed_evidence_sha256
            ):
                raise ValueError(
                    "Checkout evidence file SHA-256 does not match --checkout-evidence-sha256; "
                    "evidence may have been altered."
                )
        resolved_evidence_sha256 = computed_evidence_sha256

    recorded = mi_points_ledger.record_redemption_transaction(
        staged_account,
        redeemed_on=redemption_day,
        redeemed_points=redeemed_points,
        balance_before=balance_before,
        balance_after=balance_after,
        source=source,
        order_reference=order_reference,
        eligible_items=eligible_items,
        excluded_items=excluded_items,
        displayed_max_redeemable_points=displayed_max_redeemable_points,
        checkout_evidence_reference=checkout_evidence_reference,
        checkout_evidence_sha256=resolved_evidence_sha256,
        transaction_id=transaction_id,
        redeemed_at=redeemed_at,
        same_day_order=same_day_order,
        verified_post_redemption_lots=verified_post_redemption_lots,
    )

    backup_path: str | None = None
    if apply:
        backup_path = _atomic_write_json_with_backup(
            state_file,
            staged_state,
            expected_sha256=expected_sha256,
            _before_replace_hook=_before_replace_hook,
        )

    ledger = staged_account[mi_points_ledger.LEDGER_KEY]
    return {
        "account_id": account_id,
        "recorded": recorded["recorded"],
        "reason": recorded.get("reason"),
        "redemption": recorded["redemption"],
        "point_lots_reconciled": bool(ledger.get("point_lots_reconciled")),
        "remaining_points_to_5000": max(0, 5000 - balance_after),
        "_applied": bool(apply),
        "_backup_path": backup_path,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-file", type=Path, default=Path("data/multi_account_state.json"))
    parser.add_argument("--account-id", type=int, required=True, choices=range(1, 10))
    parser.add_argument("--redeemed-on", required=True, help="ISO redemption date YYYY-MM-DD (<= today IST)")
    parser.add_argument("--redeemed-points", type=int, required=True, help="Positive integer points redeemed")
    parser.add_argument("--balance-before", type=int, required=True, help="Wallet balance immediately before redemption")
    parser.add_argument(
        "--balance-after",
        type=int,
        required=True,
        help="Wallet balance immediately after redemption; must match fresh saved state.",
    )
    parser.add_argument("--source", required=True, help="Owner reference to the checked Xiaomi redemption record")
    parser.add_argument(
        "--order-reference",
        required=True,
        help="Xiaomi order reference/ID displayed on checkout or order history.",
    )
    parser.add_argument(
        "--eligible-items-json",
        type=Path,
        required=True,
        help="JSON array of eligible Xiaomi product line items and values ([{\"name\": ..., \"value\": ...}]).",
    )
    parser.add_argument(
        "--excluded-items-json",
        type=Path,
        default=None,
        help="JSON array of excluded checkout items and values ([{\"name\": ..., \"value\": ..., \"reason\": ...}]).",
    )
    parser.add_argument(
        "--no-excluded-items",
        action="store_true",
        help="Explicitly confirm that zero excluded products were present in checkout when omitting --excluded-items-json.",
    )
    parser.add_argument(
        "--displayed-max-redeemable-points",
        type=int,
        required=True,
        help="Exact maximum redeemable Mi Points limit displayed by Xiaomi checkout.",
    )
    parser.add_argument(
        "--checkout-evidence-reference",
        required=True,
        help="Non-sensitive reference label for the retained private Xiaomi checkout screenshot or receipt.",
    )
    parser.add_argument(
        "--checkout-evidence-file",
        type=Path,
        default=None,
        help="Local path to the private Xiaomi checkout screenshot/receipt file (required with --apply; SHA-256 is computed from the file).",
    )
    parser.add_argument(
        "--checkout-evidence-sha256",
        default=None,
        help="64-character hex SHA-256 digest of the Xiaomi checkout screenshot/receipt (for dry run, or cross-checked against --checkout-evidence-file).",
    )
    parser.add_argument("--transaction-id", default=None, help="Optional unique Xiaomi redemption transaction ID")
    parser.add_argument(
        "--redeemed-at",
        default=None,
        help="Optional timezone-aware ISO datetime (e.g. 2027-08-07T14:30:00+05:30) for same-day credit ordering",
    )
    parser.add_argument(
        "--same-day-order",
        choices=mi_points_ledger.VALID_SAME_DAY_ORDERS,
        default=None,
        help="Explicit ordering relative to any Daily Fire credit on --redeemed-on",
    )
    parser.add_argument(
        "--point-lots-json",
        type=Path,
        default=None,
        help="Optional JSON array of verified post-redemption remaining point lots summing to --balance-after",
    )
    parser.add_argument(
        "--confirm-point-lots-reconciled",
        action="store_true",
        help="Required when supplying --point-lots-json to mark post-redemption point lots reconciled.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write the validated redemption transaction atomically with backup. Default is dry run.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        eligible_items = json.loads(args.eligible_items_json.read_text(encoding="utf-8"))
        if args.excluded_items_json is not None and args.no_excluded_items:
            raise ValueError("Supply either --excluded-items-json or --no-excluded-items, not both.")
        if args.excluded_items_json is not None:
            excluded_items = json.loads(args.excluded_items_json.read_text(encoding="utf-8"))
        elif args.no_excluded_items:
            excluded_items = []
        else:
            raise ValueError(
                "Missing excluded-items checkout evidence: supply --excluded-items-json or --no-excluded-items."
            )
        if args.apply and args.checkout_evidence_file is None:
            raise ValueError(
                "Persistent --apply requires --checkout-evidence-file pointing to an existing readable "
                "checkout screenshot or receipt; a manual SHA-256 digest cannot substitute for the file."
            )
        if args.checkout_evidence_file is None and not args.checkout_evidence_sha256:
            raise ValueError(
                "Missing checkout evidence file integrity proof: supply --checkout-evidence-file or --checkout-evidence-sha256."
            )
        lots = (
            json.loads(args.point_lots_json.read_text(encoding="utf-8"))
            if args.point_lots_json is not None
            else None
        )
        result = record_redemption_in_state_file(
            args.state_file,
            account_id=args.account_id,
            redeemed_on=args.redeemed_on,
            redeemed_points=args.redeemed_points,
            balance_before=args.balance_before,
            balance_after=args.balance_after,
            source=args.source,
            order_reference=args.order_reference,
            eligible_items=eligible_items,
            excluded_items=excluded_items,
            displayed_max_redeemable_points=args.displayed_max_redeemable_points,
            checkout_evidence_reference=args.checkout_evidence_reference,
            checkout_evidence_sha256=args.checkout_evidence_sha256,
            checkout_evidence_file=args.checkout_evidence_file,
            transaction_id=args.transaction_id,
            redeemed_at=args.redeemed_at,
            same_day_order=args.same_day_order,
            verified_post_redemption_lots=lots,
            confirm_point_lots_reconciled=args.confirm_point_lots_reconciled,
            apply=args.apply,
        )
    except Exception as exc:
        parser.error(f"{type(exc).__name__}: {exc}")

    redemption = result["redemption"]
    if result["_applied"]:
        status_word = "APPLIED" if result["recorded"] else f"UNCHANGED ({result['reason']})"
        print(
            f"{status_word} account {result['account_id']}: redeemed {redemption['redeemed_points']}/"
            f"{redemption['displayed_max_redeemable_points']} pts "
            f"({redemption['balance_before']} -> {redemption['balance_after']}) on {redemption['redeemed_on']}; "
            f"order={redemption['order_reference']}; eligible_total={redemption['eligible_total_value']}; "
            f"excluded_count={len(redemption['excluded_items'])}; "
            f"evidence_sha256={redemption['checkout_evidence_sha256'][:12]}...; "
            f"point_lots_reconciled={result['point_lots_reconciled']}; tx={redemption['transaction_id']}."
        )
        print(f"Pre-redemption backup: {result['_backup_path']}")
    else:
        print(
            f"DRY RUN VALIDATED account {result['account_id']}: would record {redemption['redeemed_points']}/"
            f"{redemption['displayed_max_redeemable_points']} pts "
            f"({redemption['balance_before']} -> {redemption['balance_after']}) on {redemption['redeemed_on']}; "
            f"order={redemption['order_reference']}; eligible_total={redemption['eligible_total_value']}; "
            f"excluded_count={len(redemption['excluded_items'])}; "
            f"evidence_sha256={redemption['checkout_evidence_sha256'][:12]}...; "
            f"remaining_gap_to_5000={result['remaining_points_to_5000']}; "
            f"point_lots_reconciled={result['point_lots_reconciled']}."
        )
        print("No state file was changed. Review the values, then rerun with --apply to save.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
