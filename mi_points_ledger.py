"""Conservative per-account Mi Points annual-credit and expiry observation ledger.

This module records only observed balance deltas from verified Daily Fire claims.
It deliberately does not infer purchase credits, manual claims, redemption order,
or expiry from a balance snapshot. Unknown movements force reconciliation and
keep the annual-cap budget closed.
"""
from __future__ import annotations

import copy
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import hmac
import math
from pathlib import Path
import re
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    _IST = ZoneInfo("Asia/Kolkata")
except ZoneInfoNotFoundError:
    _IST = timezone(timedelta(hours=5, minutes=30))

LEDGER_KEY = "mi_points_ledger"
LEDGER_SCHEMA_VERSION = 1
ANNUAL_ACCUMULATION_CAP = 5000
MAX_DAILY_FIRE_CREDIT = 110
_EVIDENCE_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
VALID_SAME_DAY_ORDERS = ("after_daily_credit", "before_daily_credit")
VERIFIED_CLAIM_RESULTS = {
    "DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
    "DAILY_CLAIM_UI_CONFIRMED",
}


def _parse_aware_datetime(
    value: str | datetime, *, expected_date: date | None = None
) -> datetime:
    """Parse a timezone-aware ISO datetime, optionally asserting its IST date."""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise ValueError("Timestamps must be non-empty ISO datetimes.")
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        parsed = datetime.fromisoformat(raw)
    else:
        raise ValueError("Timestamps must be timezone-aware ISO datetimes.")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("Timestamps must include a timezone offset.")
    if expected_date is not None and parsed.astimezone(_IST).date() != expected_date:
        raise ValueError("Timestamp date in Asia/Kolkata must match the transaction date.")
    return parsed


def _parse_date(value: str | date) -> date:
    """Parse a strict ISO calendar date without silently truncating bad input."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = str(value).strip()
    if len(raw) != 10:
        raise ValueError("Dates must use the YYYY-MM-DD ISO format.")
    return date.fromisoformat(raw)


def _one_year_anniversary(value: date) -> date:
    """Estimate month-end expiry using Xiaomi India's published FAQ example.

    The FAQ says points earned on 5 March 2025 expire on 31 March 2026.
    This is an estimate only; an exact expiry displayed in the account wins.
    """
    expiry_month = date(value.year + 1, value.month, 1)
    next_month = (
        date(expiry_month.year + 1, 1, 1)
        if expiry_month.month == 12
        else date(expiry_month.year, expiry_month.month + 1, 1)
    )
    from datetime import timedelta
    return next_month - timedelta(days=1)

def _add_reason(year_state: dict[str, Any], reason: str) -> None:
    reasons = year_state.setdefault("reconciliation_reasons", [])
    if not isinstance(reasons, list):
        reasons = []
        year_state["reconciliation_reasons"] = reasons
    if reason not in reasons:
        reasons.append(reason)


def _balance_history_value(account_state: dict[str, Any], observed_on: date) -> int | None:
    """Find an exact saved wallet snapshot for a legacy adjustment's observation date."""
    for key in ("balance_history", "points_history"):
        history = account_state.get(key)
        if not isinstance(history, list):
            continue
        for item in reversed(history):
            if not isinstance(item, dict):
                continue
            try:
                item_day = _parse_date(item.get("date"))
            except (TypeError, ValueError):
                continue
            points = item.get("points")
            if item_day == observed_on and type(points) is int and 0 <= points <= 5000:
                return points
    return None


def _initialize_pending_balance_reconciliation(
    account_state: dict[str, Any], ledger: dict[str, Any]
) -> None:
    """Migrate legacy unknown adjustments into a pending three-day settlement window."""
    if "pending_balance_reconciliation" in ledger:
        return

    adjustments = ledger.get("balance_adjustments")
    if not isinstance(adjustments, list):
        ledger["pending_balance_reconciliation"] = {
            "status": "invalid",
            "reason": "Balance-adjustment history is malformed.",
            "adjustment_ids": [],
            "validation_event_ids": [],
        }
        return

    legacy_rows: list[tuple[int, dict[str, Any], date]] = []
    for index, item in enumerate(adjustments):
        if (
            not isinstance(item, dict)
            or item.get("attribution", "unknown") != "unknown"
            or item.get("settlement_status") == "BALANCE_RECONCILED"
        ):
            continue
        try:
            adjusted_on = _parse_date(item.get("observed_on"))
            delta = item.get("delta_points")
        except (TypeError, ValueError):
            continue
        if type(delta) is not int or delta == 0:
            continue
        adjustment_id = item.get("adjustment_id")
        if not isinstance(adjustment_id, str) or not adjustment_id:
            adjustment_id = f"balance-adjustment:legacy:{adjusted_on.isoformat()}:{index + 1}"
            item["adjustment_id"] = adjustment_id
        item["settlement_status"] = "PENDING"
        legacy_rows.append((index, item, adjusted_on))

    if not legacy_rows:
        ledger["pending_balance_reconciliation"] = None
        return

    latest_index, latest_row, latest_day = max(
        legacy_rows, key=lambda row: (row[2], row[0])
    )
    latest_balance = latest_row.get("balance_after_observation")
    if type(latest_balance) is not int:
        latest_balance = _balance_history_value(account_state, latest_day)

    ledger["pending_balance_reconciliation"] = {
        "reconciliation_id": f"balance-reconciliation:legacy:{latest_day.isoformat()}:{latest_index + 1}",
        "status": "pending",
        "started_on": min(row[2] for row in legacy_rows).isoformat(),
        "last_adjustment_on": latest_day.isoformat(),
        "adjustment_ids": [row[1]["adjustment_id"] for row in legacy_rows],
        "balance_after_observation": latest_balance,
        "validation_event_ids": [],
        "validation_count": 0,
        "last_validation_date": None,
        "settled_on": None,
        "settlement_basis": None,
        "migration": "legacy_balance_adjustments_with_saved_wallet_history",
    }
    ledger["balance_movement_reconciled"] = False

    # Unknown positive movements are charged immediately as provisional annual
    # credits. Their balance settlement is tracked separately and must not close
    # the annual claim budget by itself.
    for year_state in ledger.get("calendar_years", {}).values():
        if not isinstance(year_state, dict):
            continue
        reasons = year_state.get("reconciliation_reasons")
        if isinstance(reasons, list) and "unattributed_positive_balance_movement" in reasons:
            reasons[:] = [
                reason for reason in reasons
                if reason != "unattributed_positive_balance_movement"
            ]
            year_state["reconciliation_required"] = bool(reasons)


def _annual_unattributed_credit_points(
    ledger: dict[str, Any],
    *,
    year: int,
    after_date: date,
    through_date: date,
    baseline_included_adjustment_ids: set[str] | None = None,
) -> int | None:
    """Count positive unknown movements immediately against annual cap headroom, pending or settled."""
    adjustments = ledger.get("balance_adjustments")
    if not isinstance(adjustments, list):
        return None
    seen_ids: set[str] = set()
    included = baseline_included_adjustment_ids or set()
    total = 0
    for item in adjustments:
        if not isinstance(item, dict):
            return None
        try:
            observed_on = _parse_date(item.get("observed_on"))
            delta = item.get("delta_points")
        except (TypeError, ValueError):
            return None
        adjustment_id = item.get("adjustment_id")
        if type(delta) is not int or delta == 0:
            return None
        if (
            delta <= 0
            or item.get("attribution", "unknown") != "unknown"
            or observed_on.year != year
            or observed_on > through_date
        ):
            continue
        if (
            type(adjustment_id) is not str
            or not adjustment_id
            or adjustment_id in seen_ids
        ):
            return None
        seen_ids.add(adjustment_id)
        # Pending unknown credits are charged now, before settlement, so the
        # Daily Fire claims needed to validate them are not deadlocked.
        if observed_on > after_date or (
            observed_on == after_date and adjustment_id not in included
        ):
            total += delta
    return total


def _annual_event_points(
    ledger: dict[str, Any],
    *,
    year: int,
    after_date: date,
    through_date: date,
    baseline_included_event_ids: set[str] | None = None,
) -> int | None:
    """Validate the complete event stream and total one year's post-baseline credits.

    Returning None is intentionally fail-closed: corrupt, duplicate, or
    hand-edited event rows must never create more annual-cap headroom.
    """
    events = ledger.get("events")
    if not isinstance(events, list):
        return None

    seen: set[str] = set()
    total = 0
    for item in events:
        if type(item) is not dict:
            return None
        try:
            credited_on = _parse_date(item.get("credited_on"))
            points = item.get("points")
            before_points = item.get("before_points")
            after_points = item.get("after_points")
            event_id = item.get("event_id")
            result_name = item.get("result")
            calendar_year = item.get("calendar_year")
            observed_delta = item.get("observed_balance_delta")
        except (TypeError, ValueError):
            return None

        expected_id = f"daily-fire:{credited_on.isoformat()}"
        if (
            type(event_id) is not str
            or event_id != expected_id
            or event_id in seen
            or type(points) is not int
            or points not in (10, 110)
            or type(before_points) is not int
            or type(after_points) is not int
            or not 0 <= before_points <= 5000
            or not 0 <= after_points <= 5000
            or after_points - before_points != points
            or type(observed_delta) is not int
            or observed_delta != points
            or type(calendar_year) is not int
            or calendar_year != credited_on.year
            or result_name not in VERIFIED_CLAIM_RESULTS
        ):
            return None

        seen.add(event_id)
        included_ids = baseline_included_event_ids or set()
        if (
            credited_on.year == year
            and credited_on <= through_date
            and (
                credited_on > after_date
                or (credited_on == after_date and event_id not in included_ids)
            )
        ):
            total += points

    return total



def ensure_account_ledger(
    account_state: dict[str, Any], today: str | date
) -> dict[str, Any]:
    """Create the ledger without pretending that pre-tracking lots are known."""
    observed_on = _parse_date(today)
    ledger = account_state.get(LEDGER_KEY)
    if not isinstance(ledger, dict) or ledger.get("schema_version") != LEDGER_SCHEMA_VERSION:
        ledger = {
            "schema_version": LEDGER_SCHEMA_VERSION,
            "tracking_started_on": observed_on.isoformat(),
            "opening_balance_points": (
                account_state.get("last_known_points")
                if type(account_state.get("last_known_points")) is int
                and 0 <= account_state.get("last_known_points") <= ANNUAL_ACCUMULATION_CAP
                else None
            ),
            "opening_balance_observed_on": observed_on.isoformat(),
            "events": [],
            "uncredited_checkins": [],
            "balance_adjustments": [],
            "pending_balance_reconciliation": None,
            "balance_movement_reconciled": False,
            "balance_reconciliation_history": [],
            "redemptions": [],
            "cancellations": [],
            "expirations": [],
            "calendar_years": {},
            "point_lots_reconciled": False,
            "point_lot_reconciliation_reason": (
                "Opening balance contains pre-tracking points with unknown credit dates."
            ),
        }
        account_state[LEDGER_KEY] = ledger

    events = ledger.get("events")
    events_invalid = not isinstance(events, list)
    if events_invalid:
        # Preserve fail-closed state even though the malformed value is replaced.
        ledger["events"] = []

    uncredited = ledger.get("uncredited_checkins")
    if uncredited is None:
        ledger["uncredited_checkins"] = []
    elif not isinstance(uncredited, list):
        ledger["uncredited_checkins"] = []
        # A malformed observation log is not allowed to create credited points.
        # Mark the annual record for review without blocking daily check-in actions.
        years_for_review = ledger.get("calendar_years")
        if isinstance(years_for_review, dict):
            review_state = years_for_review.get(str(observed_on.year))
            if isinstance(review_state, dict):
                review_state["reconciliation_required"] = True
                _add_reason(review_state, "uncredited_checkin_history_invalid")

    adjustments = ledger.get("balance_adjustments")
    adjustments_invalid = not isinstance(adjustments, list)
    if adjustments_invalid:
        ledger["balance_adjustments"] = []

    redemptions = ledger.get("redemptions")
    redemptions_invalid = False
    if redemptions is None:
        ledger["redemptions"] = []
    elif not isinstance(redemptions, list):
        ledger["redemptions"] = []
        redemptions_invalid = True

    cancellations = ledger.get("cancellations")
    cancellations_invalid = False
    if cancellations is None:
        ledger["cancellations"] = []
    elif not isinstance(cancellations, list):
        ledger["cancellations"] = []
        cancellations_invalid = True

    expirations = ledger.get("expirations")
    expirations_invalid = False
    if expirations is None:
        ledger["expirations"] = []
    elif not isinstance(expirations, list):
        ledger["expirations"] = []
        expirations_invalid = True

    years = ledger.get("calendar_years")
    years_invalid = not isinstance(years, dict)
    if years_invalid:
        ledger["calendar_years"] = {}

    year_key = str(observed_on.year)
    year_state = ledger["calendar_years"].get(year_key)
    if not isinstance(year_state, dict):
        year_state = {
            "baseline_credited_points": None,
            "baseline_verified": False,
            "baseline_verified_on": None,
            "baseline_source": None,
            "reconciled_through_date": None,
            "reconciliation_required": True,
            "reconciliation_reasons": ["historical_calendar_year_baseline_missing"],
        }
        ledger["calendar_years"][year_key] = year_state

    if events_invalid:
        year_state["reconciliation_required"] = True
        _add_reason(year_state, "event_history_invalid_or_missing")
    if redemptions_invalid:
        year_state["reconciliation_required"] = True
        _add_reason(year_state, "redemption_history_invalid")
    if cancellations_invalid:
        year_state["reconciliation_required"] = True
        _add_reason(year_state, "cancellation_history_invalid")
    if expirations_invalid:
        year_state["reconciliation_required"] = True
        _add_reason(year_state, "expiration_history_invalid")
    if (
        adjustments_invalid
        or years_invalid
        or redemptions_invalid
        or cancellations_invalid
        or expirations_invalid
    ):
        ledger["point_lots_reconciled"] = False
        ledger["point_lot_reconciliation_reason"] = (
            "Ledger adjustment or calendar-year history is malformed; reconcile from Xiaomi records."
        )

    _initialize_pending_balance_reconciliation(account_state, ledger)
    return ledger


def refresh_estimated_point_lot_inventory(
    account_state: dict[str, Any], *, as_of: str | date
) -> dict[str, Any]:
    """Rebuild estimated expiry lots from dated wallet movements.

    Daily consecutive wallet snapshots give an observed credit date. Gaps are
    allocated only when verified Daily Fire events or dated balance adjustments
    explain the movement; any unexplained remainder stays in an undated legacy
    bucket instead of receiving an invented expiry date.
    """
    if not isinstance(account_state, dict):
        return {"status": "ACCOUNT_STATE_INVALID"}
    day = _parse_date(as_of)
    ledger = ensure_account_ledger(account_state, day)
    if ledger.get("point_lots_reconciled") is True:
        return {
            "status": "OWNER_RECONCILED",
            "inventory_complete": True,
            "lots": copy.deepcopy(ledger.get("verified_point_lots", [])),
            "untracked_legacy_points": 0,
        }

    snapshots: dict[date, tuple[int, int]] = {}
    # balance_history is the primary wallet record; points_history fills dates
    # absent from it. A daily snapshot is never counted twice.
    for priority, key in ((1, "points_history"), (2, "balance_history")):
        history = account_state.get(key)
        if not isinstance(history, list):
            continue
        for item in history:
            if not isinstance(item, dict):
                continue
            try:
                snapshot_day = _parse_date(item.get("date"))
            except (TypeError, ValueError):
                continue
            points = item.get("points")
            if snapshot_day > day or type(points) is not int or not 0 <= points <= ANNUAL_ACCUMULATION_CAP:
                continue
            current = snapshots.get(snapshot_day)
            if current is None or priority >= current[1]:
                snapshots[snapshot_day] = (points, priority)

    current_balance = account_state.get("last_known_points")
    if type(current_balance) is not int or not 0 <= current_balance <= ANNUAL_ACCUMULATION_CAP:
        current_balance = None

    lots: list[dict[str, Any]] = []
    untracked = 0
    legacy_since: str | None = None
    errors: list[str] = []

    def add_lot(credited_on: date, points: int, source: str, basis: str) -> None:
        if points <= 0:
            return
        lots.append({
            "lot_id": f"estimated:{credited_on.isoformat()}:{len(lots) + 1}",
            "credited_on": credited_on.isoformat(),
            "remaining_points": int(points),
            "estimated_expires_on": _one_year_anniversary(credited_on).isoformat(),
            "expiry_date_is_estimate": True,
            "expiry_basis": "xiaomi_india_faq_12_month_validity_month_end",
            "credit_date_basis": basis,
            "source": source,
        })

    def reduce_inventory(points: int, observed_on: date) -> None:
        nonlocal untracked
        remaining = int(points)
        if remaining <= 0:
            return
        # An undated opening balance is treated as the oldest inventory and
        # consumed first. Known lots are then reduced by earliest estimated expiry.
        take = min(untracked, remaining)
        untracked -= take
        remaining -= take
        for lot in sorted(
            lots,
            key=lambda item: (item["estimated_expires_on"], item["credited_on"], item["lot_id"]),
        ):
            if remaining <= 0:
                break
            available = int(lot["remaining_points"])
            used = min(available, remaining)
            lot["remaining_points"] = available - used
            remaining -= used
        lots[:] = [item for item in lots if item["remaining_points"] > 0]
        if remaining:
            errors.append(
                f"Observed decrease on {observed_on.isoformat()} exceeds the reconstructed inventory by {remaining} points."
            )

    def dated_movements(start: date, end: date, *, include_start: bool = False) -> list[tuple[date, int, str, str]]:
        rows: list[tuple[date, int, str, str]] = []
        for event in ledger.get("events", []) if isinstance(ledger.get("events"), list) else []:
            if not isinstance(event, dict):
                continue
            try:
                event_day = _parse_date(event.get("credited_on"))
            except (TypeError, ValueError):
                continue
            in_range = start <= event_day <= end if include_start else start < event_day <= end
            points = event.get("points")
            if (
                in_range
                and type(points) is int
                and points in (10, 110)
                and event.get("event_id") == f"daily-fire:{event_day.isoformat()}"
                and event.get("result") in VERIFIED_CLAIM_RESULTS
            ):
                rows.append((
                    event_day, points,
                    "verified_daily_fire_event",
                    "verified_daily_fire_credit_date",
                ))
        for adjustment in ledger.get("balance_adjustments", []) if isinstance(ledger.get("balance_adjustments"), list) else []:
            if not isinstance(adjustment, dict):
                continue
            try:
                adjustment_day = _parse_date(adjustment.get("observed_on"))
            except (TypeError, ValueError):
                continue
            in_range = start <= adjustment_day <= end if include_start else start < adjustment_day <= end
            points = adjustment.get("delta_points")
            if in_range and type(points) is int and points > 0:
                rows.append((
                    adjustment_day, points,
                    "unattributed_balance_movement",
                    "balance_movement_observation_date_estimate",
                ))
        return sorted(rows, key=lambda row: (row[0], row[2]))

    # Carry yesterday's reconstructed inventory forward before replaying only
    # newer snapshots. This preserves dated lots after the rolling 35-day history
    # window drops their original wallet observations.
    carried_forward = False
    previous_inventory = ledger.get("estimated_point_lot_inventory")
    if isinstance(previous_inventory, dict) and previous_inventory.get("inventory_balance_matches_current") is True:
        try:
            prior_day = _parse_date(previous_inventory.get("as_of"))
            prior_balance = previous_inventory.get("current_wallet_balance")
            prior_legacy = previous_inventory.get("untracked_legacy_points")
            prior_lots = previous_inventory.get("lots")
            if (
                prior_day < day
                and type(prior_balance) is int
                and type(prior_legacy) is int
                and prior_legacy >= 0
                and isinstance(prior_lots, list)
                and all(
                    isinstance(item, dict)
                    and type(item.get("remaining_points")) is int
                    and item["remaining_points"] > 0
                    for item in prior_lots
                )
            ):
                lots = copy.deepcopy(prior_lots)
                untracked = prior_legacy
                legacy_since = previous_inventory.get("untracked_legacy_since")
                snapshots = {
                    snapshot_day: value
                    for snapshot_day, value in snapshots.items()
                    if snapshot_day > prior_day
                }
                snapshots[prior_day] = (prior_balance, 3)
                carried_forward = True
        except (TypeError, ValueError):
            carried_forward = False

    ordered = sorted(snapshots.items(), key=lambda pair: pair[0])
    if ordered:
        first_day, (first_balance, _) = ordered[0]
        if not carried_forward:
            untracked = first_balance
            legacy_since = first_day.isoformat() if first_balance else None
        previous_day = first_day
        previous_balance = first_balance

        for snapshot_day, (snapshot_balance, _) in ordered[1:]:
            delta = snapshot_balance - previous_balance
            gap_days = (snapshot_day - previous_day).days
            if delta > 0:
                if gap_days == 1:
                    add_lot(
                        snapshot_day, delta,
                        "daily_wallet_balance_increase",
                        "consecutive_daily_wallet_snapshots",
                    )
                else:
                    evidence = dated_movements(previous_day, snapshot_day)
                    identified = sum(row[1] for row in evidence)
                    if identified <= delta:
                        for credit_day, points, source, basis in evidence:
                            add_lot(credit_day, points, source, basis)
                        residual = delta - identified
                        if residual:
                            untracked += residual
                            if legacy_since is None:
                                legacy_since = (previous_day + timedelta(days=1)).isoformat()
                    else:
                        untracked += delta
                        errors.append(
                            f"Dated ledger credits exceed the wallet increase between {previous_day.isoformat()} and {snapshot_day.isoformat()}."
                        )
            elif delta < 0:
                reduce_inventory(-delta, snapshot_day)
            previous_day = snapshot_day
            previous_balance = snapshot_balance

        if current_balance is not None and current_balance != previous_balance:
            delta = current_balance - previous_balance
            gap_days = (day - previous_day).days
            if delta > 0:
                if gap_days == 1:
                    add_lot(
                        day, delta,
                        "daily_wallet_balance_increase",
                        "consecutive_daily_wallet_snapshots",
                    )
                elif gap_days > 1:
                    evidence = dated_movements(previous_day, day)
                    identified = sum(row[1] for row in evidence)
                    if identified <= delta:
                        for credit_day, points, source, basis in evidence:
                            add_lot(credit_day, points, source, basis)
                        residual = delta - identified
                        if residual:
                            untracked += residual
                            if legacy_since is None:
                                legacy_since = (previous_day + timedelta(days=1)).isoformat()
                    else:
                        untracked += delta
                        errors.append("Dated ledger credits exceed the wallet increase after the latest saved snapshot.")
                else:
                    # A same-day balance change without an exact dated credit row
                    # is retained as undated rather than assigned a fabricated date.
                    untracked += delta
                    if legacy_since is None:
                        legacy_since = day.isoformat()
            elif delta < 0:
                reduce_inventory(-delta, day)
    else:
        opening = ledger.get("opening_balance_points")
        try:
            opening_day = _parse_date(ledger.get("opening_balance_observed_on") or ledger.get("tracking_started_on"))
        except (TypeError, ValueError):
            opening_day = day
        if type(opening) is int and 0 <= opening <= ANNUAL_ACCUMULATION_CAP:
            untracked = opening
            legacy_since = opening_day.isoformat() if opening else None
            if current_balance is not None:
                delta = current_balance - opening
                if delta > 0:
                    evidence = dated_movements(opening_day, day, include_start=True)
                    identified = sum(row[1] for row in evidence)
                    if identified <= delta:
                        for credit_day, points, source, basis in evidence:
                            add_lot(credit_day, points, source, basis)
                        residual = delta - identified
                        if residual:
                            untracked += residual
                            if legacy_since is None:
                                legacy_since = day.isoformat()
                    else:
                        untracked = current_balance
                        errors.append("Dated ledger credits exceed the wallet increase from the opening snapshot.")
                elif delta < 0:
                    reduce_inventory(-delta, day)
        else:
            untracked = current_balance if current_balance is not None else 0
            legacy_since = ledger.get("tracking_started_on") if untracked else None

    reconstructed_balance = untracked + sum(int(item["remaining_points"]) for item in lots)
    target_balance = current_balance
    matches = target_balance is not None and reconstructed_balance == target_balance and not errors
    complete = matches and untracked == 0
    status = (
        "ESTIMATED_COMPLETE"
        if complete
        else "LEGACY_BALANCE_DATE_UNTRACEABLE"
        if matches and untracked > 0
        else "BALANCE_HISTORY_INCOMPLETE"
    )
    inventory = {
        "schema_version": 1,
        "as_of": day.isoformat(),
        "status": status,
        "basis": "daily_wallet_balance_history_plus_dated_verified_ledger_movements",
        "lots": lots,
        "known_credit_points": sum(int(item["remaining_points"]) for item in lots),
        "untracked_legacy_points": untracked,
        "untracked_legacy_since": legacy_since,
        "reconstructed_balance": reconstructed_balance,
        "current_wallet_balance": target_balance,
        "inventory_balance_matches_current": matches,
        "inventory_complete": complete,
        "errors": errors,
    }
    ledger["estimated_point_lot_inventory"] = inventory
    if not complete:
        if status == "LEGACY_BALANCE_DATE_UNTRACEABLE":
            ledger["point_lot_reconciliation_reason"] = (
                f"Automatic expiry dates are tracked for {inventory['known_credit_points']} dated points; "
                f"{untracked} opening/gap points remain without an earning date (since {legacy_since})."
            )
        else:
            ledger["point_lot_reconciliation_reason"] = (
                "Automatic expiry inventory could not fully match the current wallet; review the saved balance history."
            )
    return copy.deepcopy(inventory)



def record_uncredited_daily_fire_observation(
    account_state: dict[str, Any],
    *,
    credited_on: str | date,
    before_points: int,
    after_points: int,
    expected_credit_points: int | None,
) -> dict[str, Any]:
    """Record a completed check-in whose wallet showed no net point increase.

    This is an observation, not a points-credit event. It must never increase
    annual credited totals or point lots. A same-day duplicate is idempotent.
    """
    day = _parse_date(credited_on)
    if (
        type(before_points) is not int
        or type(after_points) is not int
        or not 0 <= before_points <= 5000
        or not 0 <= after_points <= 5000
        or before_points != after_points
    ):
        raise ValueError("An uncredited check-in observation requires an unchanged valid wallet balance.")
    if expected_credit_points is not None and (
        type(expected_credit_points) is not int
        or expected_credit_points not in (10, 110)
    ):
        raise ValueError("Expected Daily Fire reward must be 10, 110, or unknown.")

    ledger = ensure_account_ledger(account_state, day)
    observations = ledger.setdefault("uncredited_checkins", [])
    if not isinstance(observations, list):
        raise ValueError("Uncredited check-in history is invalid; reconcile it before recording.")
    event_id = f"daily-fire-no-credit:{day.isoformat()}"
    entry = {
        "event_id": event_id,
        "observed_on": day.isoformat(),
        "expected_credit_points": expected_credit_points,
        "before_points": before_points,
        "after_points": after_points,
        "observed_balance_delta": 0,
        "status": "CHECK_IN_CONFIRMED_NO_NET_CREDIT",
    }
    existing = next(
        (
            item for item in observations
            if isinstance(item, dict) and item.get("event_id") == event_id
        ),
        None,
    )
    if existing is not None:
        if existing != entry:
            year_state = ledger["calendar_years"][str(day.year)]
            year_state["reconciliation_required"] = True
            _add_reason(year_state, "conflicting_uncredited_checkin_observation")
            return {"recorded": False, "reason": "duplicate_or_conflicting_observation"}
        return {"recorded": False, "reason": "duplicate_observation", "event": existing}

    observations.append(entry)
    return {"recorded": True, "event": entry}


def record_verified_daily_fire_credit(
    account_state: dict[str, Any],
    *,
    credited_on: str | date,
    before_points: int,
    after_points: int,
    result_name: str,
    expected_credit_points: int | None,
    credited_at: str | datetime | None = None,
    observed_at: str | datetime | None = None,
) -> dict[str, Any]:
    """Record credit only when live streak evidence and wallet delta agree."""
    day = _parse_date(credited_on)
    parsed_credited_at = (
        _parse_aware_datetime(credited_at, expected_date=day).isoformat()
        if credited_at is not None else None
    )
    parsed_observed_at = (
        _parse_aware_datetime(observed_at, expected_date=day).isoformat()
        if observed_at is not None else None
    )
    ledger = ensure_account_ledger(account_state, day)
    delta = int(after_points) - int(before_points)
    year_state = ledger["calendar_years"][str(day.year)]

    event_id = f"daily-fire:{day.isoformat()}"
    existing = next(
        (
            item for item in ledger["events"]
            if isinstance(item, dict) and item.get("event_id") == event_id
        ),
        None,
    )
    if existing is not None:
        same = (
            existing.get("points") == expected_credit_points
            and existing.get("observed_balance_delta") == delta
            and existing.get("before_points") == int(before_points)
            and existing.get("after_points") == int(after_points)
        )
        if not same:
            year_state["reconciliation_required"] = True
            reasons = year_state.setdefault("reconciliation_reasons", [])
            if "conflicting_daily_fire_credit_observation" not in reasons:
                reasons.append("conflicting_daily_fire_credit_observation")
        return {"recorded": False, "reason": "duplicate_or_conflicting_event"}

    if result_name not in VERIFIED_CLAIM_RESULTS:
        reason = "claim_result_not_independently_verified"
    elif type(expected_credit_points) is not int or expected_credit_points not in (10, 110):
        reason = "expected_daily_fire_credit_unknown_from_live_streak"
    elif delta != expected_credit_points:
        reason = "wallet_delta_did_not_match_expected_daily_fire_credit"
    else:
        reason = None

    if reason is not None:
        year_state["reconciliation_required"] = True
        reasons = year_state.setdefault("reconciliation_reasons", [])
        if reason not in reasons:
            reasons.append(reason)
        return {"recorded": False, "reason": reason, "observed_delta": delta}

    event = {
        "event_id": event_id,
        "credited_on": day.isoformat(),
        "calendar_year": day.year,
        "points": expected_credit_points,
        "observed_balance_delta": delta,
        "source": "verified_daily_fire_claim_window_balance_delta_and_live_streak",
        "result": result_name,
        "before_points": int(before_points),
        "after_points": int(after_points),
        "estimated_expires_on": _one_year_anniversary(day).isoformat(),
        "expiry_date_is_estimate": True,
        "expiry_basis": "India terms say one year from credit; confirm exact UI expiry",
    }
    if parsed_credited_at is not None:
        event["credited_at"] = parsed_credited_at
    if parsed_observed_at is not None:
        event["observed_at"] = parsed_observed_at
    ledger["events"].append(event)

    # Keep the persisted wallet snapshot synchronized with a verified post-claim
    # balance. The manager may already have observed this value; direct ledger
    # callers and recovery tools must not leave a stale pre-claim snapshot.
    wallet_snapshot = account_state.get("last_known_points")
    if wallet_snapshot is None or wallet_snapshot in (
        int(before_points), int(after_points)
    ):
        account_state["last_known_points"] = int(after_points)
    else:
        ledger["point_lots_reconciled"] = False
        ledger["point_lot_reconciliation_reason"] = (
            "Verified credit event did not match the persisted wallet snapshot."
        )

    if ledger.get("point_lots_reconciled") is True:
        lots = ledger.get("verified_point_lots", [])
        try:
            known_lot_balance = sum(int(item.get("remaining_points", 0)) for item in lots)
        except (AttributeError, TypeError, ValueError):
            known_lot_balance = -1
        if known_lot_balance == int(before_points):
            lots.append({
                "credited_on": day.isoformat(),
                "remaining_points": delta,
                "estimated_expires_on": event["estimated_expires_on"],
                "expiry_date_is_estimate": True,
                "source": "verified_daily_fire_claim_window_balance_delta_and_live_streak",
            })
            ledger["verified_point_lots"] = lots
        else:
            ledger["point_lots_reconciled"] = False
            ledger["point_lot_reconciliation_reason"] = (
                "Verified point lots did not match the pre-claim wallet balance."
            )
    refresh_estimated_point_lot_inventory(account_state, as_of=day)
    return {"recorded": True, "event": event}


def unfiled_credit_gaps(account_state: dict[str, Any]) -> list[dict[str, Any]]:
    """Points that appeared between two verified claims and were never filed.

    Each verified Daily Fire event records the wallet it saw before and after.
    The next event's `before_points` should equal this event's `after_points`; a
    positive difference is points that arrived between the two runs, outside any
    claim window, so no window ever saw them.

    Returned newest first, minus any gap an existing balance adjustment already
    accounts for on that date.
    """
    ledger = account_state.get(LEDGER_KEY) if isinstance(account_state, dict) else None
    if not isinstance(ledger, dict):
        return []
    daily: list[dict[str, Any]] = []
    for event in ledger.get("events") or []:
        if isinstance(event, dict) and str(event.get("event_id") or "").startswith("daily-fire:"):
            daily.append(event)
    if len(daily) < 2:
        return []
    daily.sort(key=lambda item: str(item.get("credited_on")))

    recorded: dict[tuple[str, int], int] = {}
    for item in ledger.get("balance_adjustments") or []:
        if not isinstance(item, dict):
            continue
        key = (str(item.get("observed_on")), int(item.get("delta_points") or 0))
        recorded[key] = recorded.get(key, 0) + 1

    gaps: list[dict[str, Any]] = []
    for older, newer in zip(daily, daily[1:]):
        try:
            gap = int(newer.get("before_points")) - int(older.get("after_points"))
        except (TypeError, ValueError):
            continue
        if gap <= 0:
            # A drop is a redemption or an expiry; both have their own recorders.
            continue
        day = str(newer.get("credited_on"))
        key = (day, gap)
        if recorded.get(key):
            recorded[key] -= 1
            continue
        gaps.append({"observed_on": day, "gap": gap, "balance_after_observation": int(newer.get("before_points"))})
    gaps.reverse()
    return gaps


def record_unfiled_credit_gap(account_state: dict[str, Any]) -> dict[str, Any]:
    """File the newest unfiled gap, one per run.

    Written on 2027-01-02. KIRTAN's seventh-day bonus posted in two parts: the
    00:07 run filed the 110 it could see, and the remaining 50 arrived before the
    next claim. Every check in this module compares the balance before and after
    a single run, so those 50 were never seen by any window; they drifted into
    the undated bucket where their expiry date can never be known.

    One gap per run, newest first, so the ledger is not rewritten wholesale on
    the first day this runs and a backlog cannot flood the reconciliation queue.
    Filing an unattributed movement is the honest record: the amount and the day
    are known, the source is not, and this module does not invent one.
    """
    gaps = unfiled_credit_gaps(account_state)
    if not gaps:
        return {"recorded": False, "reason": "NO_UNFILED_CREDIT"}
    gap = gaps[0]
    day = _parse_date(gap["observed_on"])
    record_unattributed_balance_change(
        account_state,
        observed_on=day,
        delta_points=int(gap["gap"]),
        reason="Points appeared between two verified Daily Fire claims",
        balance_after_observation=int(gap["balance_after_observation"]),
    )
    return {"recorded": True, **gap}


def mark_year_reconciliation_required(
    account_state: dict[str, Any],
    *,
    observed_on: str | date,
    reason: str,
) -> None:
    """Flag a missing or ambiguous credit observation without inventing an amount."""
    day = _parse_date(observed_on)
    ledger = ensure_account_ledger(account_state, day)
    year_state = ledger["calendar_years"][str(day.year)]
    year_state["reconciliation_required"] = True
    reasons = year_state.setdefault("reconciliation_reasons", [])
    reason_text = str(reason)[:200]
    if reason_text not in reasons:
        reasons.append(reason_text)


def record_unattributed_balance_change(
    account_state: dict[str, Any],
    *,
    observed_on: str | date,
    delta_points: int,
    reason: str,
    balance_after_observation: int | None = None,
) -> None:
    """Record an unknown movement and start/reset its two-claim settlement window."""
    delta = int(delta_points)
    if delta == 0:
        return
    day = _parse_date(observed_on)
    if balance_after_observation is not None and (
        type(balance_after_observation) is not int
        or not 0 <= balance_after_observation <= 5000
    ):
        raise ValueError("balance_after_observation must be an integer wallet balance from 0 to 5,000.")

    ledger = ensure_account_ledger(account_state, day)
    adjustments = ledger.setdefault("balance_adjustments", [])
    adjustment_id = f"balance-adjustment:{day.isoformat()}:{len(adjustments) + 1}"
    adjustment = {
        "adjustment_id": adjustment_id,
        "observed_on": day.isoformat(),
        "delta_points": delta,
        "reason": str(reason)[:160],
        "attribution": "unknown",
        "balance_after_observation": balance_after_observation,
        "settlement_status": "PENDING",
    }
    adjustments.append(adjustment)

    pending = ledger.get("pending_balance_reconciliation")
    if not isinstance(pending, dict) or pending.get("status") == "settled":
        if isinstance(pending, dict):
            history = ledger.setdefault("balance_reconciliation_history", [])
            if isinstance(history, list):
                history.append(copy.deepcopy(pending))
        pending = {
            "reconciliation_id": f"balance-reconciliation:{day.isoformat()}:{len(ledger.get('balance_reconciliation_history', [])) + 1}",
            "status": "pending",
            "started_on": day.isoformat(),
            "adjustment_ids": [],
            "validation_event_ids": [],
            "validation_count": 0,
        }

    ids = pending.get("adjustment_ids")
    if not isinstance(ids, list):
        ids = []
    ids.append(adjustment_id)
    pending.update({
        "status": "pending",
        "last_adjustment_on": day.isoformat(),
        "adjustment_ids": ids,
        "balance_after_observation": balance_after_observation,
        "validation_event_ids": [],
        "validation_count": 0,
        "last_validation_date": None,
        "settled_on": None,
        "settlement_basis": None,
    })
    ledger["pending_balance_reconciliation"] = pending
    ledger["balance_movement_reconciled"] = False
    ledger["point_lots_reconciled"] = False
    ledger["point_lot_reconciliation_reason"] = (
        "Balance movement is awaiting two subsequent consecutive verified Daily Fire credit observations; "
        "its source and exact expiry remain unknown."
    )

    # Positive unknown movements are charged provisionally by the annual
    # credit budget; their balance-validation window is tracked independently.
    # Negative movements never create earning headroom.
    refresh_estimated_point_lot_inventory(account_state, as_of=day)


def reconcile_pending_balance_movement(
    account_state: dict[str, Any],
) -> dict[str, Any]:
    """Settle unknown movements after two consecutive, balance-contiguous verified claim days.

    Settlement explains the wallet movement only. Positive unknown adjustments are
    conservatively counted against annual credit capacity; unknown sources and exact
    expiry dates are not invented, so point-lot reconciliation remains separate.
    """
    ledger = account_state.get(LEDGER_KEY)
    if not isinstance(ledger, dict):
        return {"settled": False, "reason": "LEDGER_NOT_INITIALIZED"}
    pending = ledger.get("pending_balance_reconciliation")
    if not isinstance(pending, dict):
        return {"settled": False, "reason": "NO_PENDING_BALANCE_RECONCILIATION"}
    if pending.get("status") == "settled":
        return {
            "settled": True,
            "status": "BALANCE_MOVEMENT_SETTLED",
            "settled_on": pending.get("settled_on"),
            "validation_event_ids": list(pending.get("validation_event_ids") or []),
        }
    if pending.get("status") != "pending":
        return {"settled": False, "reason": "BALANCE_RECONCILIATION_STATE_INVALID"}

    baseline_balance = pending.get("balance_after_observation")
    if type(baseline_balance) is not int or not 0 <= baseline_balance <= 5000:
        pending["last_validation_error"] = "Missing exact wallet snapshot after the latest unexplained movement."
        return {"settled": False, "reason": "BALANCE_SNAPSHOT_FOR_SETTLEMENT_MISSING"}

    try:
        last_adjustment_on = _parse_date(pending.get("last_adjustment_on"))
    except (TypeError, ValueError):
        pending["last_validation_error"] = "Invalid last-adjustment date."
        return {"settled": False, "reason": "BALANCE_RECONCILIATION_STATE_INVALID"}

    events = ledger.get("events")
    if not isinstance(events, list):
        return {"settled": False, "reason": "DAILY_FIRE_EVENT_HISTORY_INVALID"}

    candidates: list[tuple[date, dict[str, Any]]] = []
    for event in events:
        if not isinstance(event, dict):
            continue
        try:
            event_day = _parse_date(event.get("credited_on"))
        except (TypeError, ValueError):
            continue
        if event_day > last_adjustment_on:
            candidates.append((event_day, event))
    candidates.sort(key=lambda item: item[0])

    expected_balance = baseline_balance
    validation_event_ids: list[str] = []
    last_validation_day: date | None = None
    last_validation_balance: int | None = None
    for event_day, event in candidates:
        event_id = event.get("event_id")
        before_points = event.get("before_points")
        after_points = event.get("after_points")
        points = event.get("points")
        if (
            type(event_id) is not str
            or event_id != f"daily-fire:{event_day.isoformat()}"
            or type(points) is not int
            or points not in (10, 110)
            or type(before_points) is not int
            or type(after_points) is not int
            or after_points - before_points != points
            or event.get("observed_balance_delta") != points
            or event.get("result") not in VERIFIED_CLAIM_RESULTS
            or event.get("calendar_year") != event_day.year
        ):
            continue

        if before_points != expected_balance:
            validation_event_ids = []
            last_validation_day = None
            last_validation_balance = None
            pending["last_validation_error"] = (
                f"Verified claim started at {before_points}, but the prior observed balance was {expected_balance}."
            )
            break

        if (
            last_validation_day is not None
            and event_day != last_validation_day + timedelta(days=1)
        ):
            # A missed/non-verified day breaks the two-day confirmation streak.
            validation_event_ids = []

        validation_event_ids.append(event_id)
        expected_balance = after_points
        last_validation_day = event_day
        last_validation_balance = after_points
        if len(validation_event_ids) >= 2:
            pending.update({
                "status": "settled",
                "validation_event_ids": validation_event_ids,
                "validation_count": 2,
                "last_validation_date": event_day.isoformat(),
                "balance_after_last_validation": after_points,
                "settled_on": event_day.isoformat(),
                "settlement_basis": (
                    "two_consecutive_verified_daily_fire_credit_events_with_contiguous_wallet_balances"
                ),
            })
            adjustment_ids = set(
                item for item in pending.get("adjustment_ids", []) if isinstance(item, str)
            )
            for adjustment in ledger.get("balance_adjustments", []):
                if (
                    isinstance(adjustment, dict)
                    and adjustment.get("adjustment_id") in adjustment_ids
                ):
                    adjustment["settlement_status"] = "BALANCE_RECONCILED"
                    adjustment["settled_on"] = event_day.isoformat()
                    adjustment["settlement_validation_event_ids"] = list(validation_event_ids)
                    if type(adjustment.get("delta_points")) is int and adjustment["delta_points"] < 0:
                        last_drop = account_state.get("last_balance_decrease")
                        try:
                            drop_day = _parse_date(str(last_drop.get("detected_at", ""))[:10]) if isinstance(last_drop, dict) else None
                        except (TypeError, ValueError):
                            drop_day = None
                        if (
                            isinstance(last_drop, dict)
                            and drop_day == _parse_date(adjustment.get("observed_on"))
                            and last_drop.get("decrease_points") == -adjustment["delta_points"]
                        ):
                            # The decrease is now balance-accounted, but is not
                            # upgraded to a verified redemption or expiry.
                            last_drop["balance_movement_reconciled"] = True
            ledger["balance_movement_reconciled"] = True
            refresh_estimated_point_lot_inventory(
                account_state, as_of=event_day
            )
            ledger["point_lots_reconciled"] = False
            ledger["point_lot_reconciliation_reason"] = (
                "Balance movements are settled; exact point-lot source and expiry inventory remain unverified."
            )
            for year_key, year_state in ledger.get("calendar_years", {}).items():
                if not isinstance(year_state, dict):
                    continue
                try:
                    adjustment_year = int(year_key)
                except (TypeError, ValueError):
                    continue
                unresolved_positive = False
                for item in ledger.get("balance_adjustments", []):
                    if not isinstance(item, dict) or type(item.get("delta_points")) is not int:
                        continue
                    try:
                        item_year = _parse_date(item.get("observed_on")).year
                    except (TypeError, ValueError):
                        unresolved_positive = True
                        break
                    if (
                        item_year == adjustment_year
                        and item["delta_points"] > 0
                        and item.get("attribution", "unknown") == "unknown"
                        and item.get("settlement_status") != "BALANCE_RECONCILED"
                    ):
                        unresolved_positive = True
                        break
                reasons = year_state.get("reconciliation_reasons")
                if not unresolved_positive and isinstance(reasons, list):
                    year_state["reconciliation_reasons"] = [
                        reason for reason in reasons
                        if reason != "unattributed_positive_balance_movement"
                    ]
                    year_state["reconciliation_required"] = bool(
                        year_state["reconciliation_reasons"]
                    )
            return {
                "settled": True,
                "status": "BALANCE_MOVEMENT_SETTLED",
                "settled_on": event_day.isoformat(),
                "validation_event_ids": list(validation_event_ids),
                "adjustment_ids": sorted(adjustment_ids),
            }

    pending["validation_event_ids"] = validation_event_ids[-1:]
    pending["validation_count"] = len(validation_event_ids[-1:])
    pending["last_validation_date"] = (
        last_validation_day.isoformat() if last_validation_day else None
    )
    pending["balance_after_last_validation"] = last_validation_balance
    return {
        "settled": False,
        "status": "BALANCE_RECONCILIATION_PENDING",
        "validation_count": pending["validation_count"],
        "required_validation_count": 2,
    }


def _validate_and_normalize_supplied_lots(
    raw_lots: Any,
    *,
    as_of_day: date,
    expected_balance: int,
    source_text: str,
    lot_label: str,
    require_balance_sum_message: str,
) -> list[dict[str, Any]]:
    """Validate and normalize a supplied point-lot inventory against its wallet balance."""
    if not isinstance(raw_lots, list):
        raise ValueError(f"{lot_label} must be a list.")
    normalized_lots: list[dict[str, Any]] = []
    for item in raw_lots:
        if not isinstance(item, dict):
            raise ValueError("Each point lot must be an object.")
        credited_on = _parse_date(item.get("credited_on"))
        raw_remaining = item.get("remaining_points")
        if type(raw_remaining) is not int or raw_remaining <= 0:
            raise ValueError(
                f"{lot_label} require positive integer remaining_points."
            )
        if credited_on > as_of_day:
            raise ValueError(
                f"{lot_label} credit date cannot be after {as_of_day.isoformat()}."
            )
        supplied_expiry = item.get("expires_on") or item.get("estimated_expires_on")
        if supplied_expiry and item.get("expiry_date_is_estimate") is not True:
            expiry_date = _parse_date(supplied_expiry)
            expiry_is_estimate = False
        else:
            expiry_date = (
                _parse_date(supplied_expiry)
                if supplied_expiry
                else _one_year_anniversary(credited_on)
            )
            expiry_is_estimate = True
        if expiry_date < credited_on:
            raise ValueError("A point lot expiry date cannot precede its credit date.")
        if expiry_date <= as_of_day:
            raise ValueError("Remaining point lots must not already be expired.")
        normalized_lots.append({
            "credited_on": credited_on.isoformat(),
            "remaining_points": raw_remaining,
            "estimated_expires_on": expiry_date.isoformat(),
            "expiry_date_is_estimate": expiry_is_estimate,
            "source": str(item.get("source") or source_text)[:240],
        })
    if sum(item["remaining_points"] for item in normalized_lots) != expected_balance:
        raise ValueError(require_balance_sum_message)
    return normalized_lots


def _normalize_checkout_items(
    raw_items: Any,
    *,
    require_non_empty: bool,
    require_positive_value: bool,
    item_label: str,
    default_reason: str | None = None,
) -> tuple[list[dict[str, Any]], int | float]:
    """Validate Xiaomi checkout product line items without applying any rounding formula."""
    if not isinstance(raw_items, list):
        raise ValueError(f"{item_label} must be a list of product line-item objects.")
    if require_non_empty and not raw_items:
        raise ValueError(
            f"{item_label} must contain at least one verified product line item."
        )
    normalized: list[dict[str, Any]] = []
    exact_total = Decimal("0")
    for raw_item in raw_items:
        if type(raw_item) is not dict:
            raise ValueError(f"Each entry in {item_label} must be an object.")
        raw_name = raw_item.get("name")
        if raw_name is None:
            raw_name = raw_item.get("product")
        if raw_name is None:
            raw_name = raw_item.get("title")
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise ValueError(f"Each entry in {item_label} requires a non-empty product name.")
        name_text = raw_name.strip()[:160]

        raw_value = raw_item.get("value")
        for key in ("eligible_value", "amount", "price"):
            if raw_value is None:
                raw_value = raw_item.get(key)
        if (
            type(raw_value) not in (int, float)
            or isinstance(raw_value, bool)
            or not math.isfinite(raw_value)
        ):
            raise ValueError(f"Each entry in {item_label} requires a finite numeric value.")
        if require_positive_value and raw_value <= 0:
            raise ValueError(f"Each entry in {item_label} must have a positive value.")
        if not require_positive_value and raw_value < 0:
            raise ValueError(f"Each entry in {item_label} cannot have a negative value.")

        item_dec = Decimal(str(raw_value))
        exact_total += item_dec
        clean_value: int | float = (
            int(raw_value) if isinstance(raw_value, int) else float(raw_value)
        )
        normalized_item: dict[str, Any] = {
            "name": name_text,
            "value": clean_value,
        }
        qty = raw_item.get("quantity")
        if qty is not None:
            if type(qty) is not int or qty <= 0:
                raise ValueError(f"Optional quantity in {item_label} must be a positive integer.")
            normalized_item["quantity"] = qty
        for opt_key in ("sku", "category"):
            opt_val = raw_item.get(opt_key)
            if opt_val is not None:
                if not isinstance(opt_val, str) or not opt_val.strip():
                    raise ValueError(f"Optional {opt_key} in {item_label} must be a non-empty string.")
                normalized_item[opt_key] = opt_val.strip()[:80]
        if default_reason is not None:
            raw_reason = raw_item.get("reason")
            if raw_reason is None:
                raw_reason = raw_item.get("exclusion_reason")
            if raw_reason is None:
                normalized_item["reason"] = default_reason
            elif not isinstance(raw_reason, str) or not raw_reason.strip():
                raise ValueError(f"Excluded item reason in {item_label} cannot be blank when supplied.")
            else:
                normalized_item["reason"] = raw_reason.strip()[:200]
        normalized.append(normalized_item)

    total_value: int | float = (
        int(exact_total) if exact_total == exact_total.to_integral_value() else float(exact_total)
    )
    return normalized, total_value


def _validate_checkout_redemption_evidence(
    *,
    redeemed_points: int,
    order_reference: Any,
    eligible_items: Any,
    excluded_items: Any,
    displayed_max_redeemable_points: Any,
    checkout_evidence_reference: Any,
    checkout_evidence_sha256: Any,
) -> dict[str, Any]:
    """Validate required Xiaomi checkout evidence and enforce the displayed max points limit."""
    if not isinstance(order_reference, str) or not order_reference.strip():
        raise ValueError(
            "Xiaomi order_reference is required as checkout evidence for redemption recording."
        )
    order_ref = order_reference.strip()
    if len(order_ref) > 120:
        raise ValueError("order_reference must be 120 characters or fewer.")

    if not isinstance(checkout_evidence_reference, str) or not checkout_evidence_reference.strip():
        raise ValueError(
            "checkout_evidence_reference is required to trace the Xiaomi checkout screenshot or receipt."
        )
    evidence_ref = checkout_evidence_reference.strip()
    if len(evidence_ref) > 240:
        raise ValueError("checkout_evidence_reference must be 240 characters or fewer.")
    if "data:" in evidence_ref.lower() and "base64" in evidence_ref.lower():
        raise ValueError(
            "checkout_evidence_reference must not embed inline base64 screenshot payloads."
        )

    if (
        not isinstance(checkout_evidence_sha256, str)
        or not _EVIDENCE_SHA256_RE.fullmatch(checkout_evidence_sha256.strip())
    ):
        raise ValueError(
            "checkout_evidence_sha256 must be a valid 64-character hexadecimal SHA-256 digest."
        )
    evidence_sha256 = checkout_evidence_sha256.strip().lower()

    if type(displayed_max_redeemable_points) is not int or displayed_max_redeemable_points < 0:
        raise ValueError(
            "displayed_max_redeemable_points must be a non-negative integer from Xiaomi checkout."
        )
    if redeemed_points > displayed_max_redeemable_points:
        raise ValueError(
            f"redeemed_points ({redeemed_points}) exceeds Xiaomi checkout's "
            f"displayed_max_redeemable_points ({displayed_max_redeemable_points})."
        )

    normalized_eligible, eligible_total = _normalize_checkout_items(
        eligible_items,
        require_non_empty=True,
        require_positive_value=True,
        item_label="eligible_items",
    )
    normalized_excluded, excluded_total = _normalize_checkout_items(
        excluded_items,
        require_non_empty=False,
        require_positive_value=False,
        item_label="excluded_items",
        default_reason="Excluded at Xiaomi checkout",
    )
    return {
        "order_reference": order_ref,
        "eligible_items": normalized_eligible,
        "eligible_total_value": eligible_total,
        "excluded_items": normalized_excluded,
        "excluded_total_value": excluded_total,
        "displayed_max_redeemable_points": displayed_max_redeemable_points,
        "checkout_evidence_reference": evidence_ref,
        "checkout_evidence_sha256": evidence_sha256,
    }


def verify_redemption_checkout_evidence_file(
    redemption: dict[str, Any], evidence_file: str | Path
) -> bool:
    """Verify whether a local Xiaomi checkout screenshot/receipt matches the recorded SHA-256."""
    if not isinstance(redemption, dict):
        return False
    expected = redemption.get("checkout_evidence_sha256")
    if not isinstance(expected, str) or not _EVIDENCE_SHA256_RE.fullmatch(expected.strip()):
        return False
    path = Path(evidence_file)
    if not path.is_file():
        return False
    actual = hashlib.sha256(path.read_bytes()).hexdigest()
    return hmac.compare_digest(actual.lower(), expected.strip().lower())


def _validate_stored_redemption_entry(item: Any) -> tuple[date, dict[str, Any]] | None:
    """Validate one persisted redemption row including Xiaomi checkout evidence."""
    if type(item) is not dict:
        return None
    tx_id = item.get("transaction_id")
    rd_pts = item.get("redeemed_points")
    b_before = item.get("balance_before")
    b_after = item.get("balance_after")
    src = item.get("source")
    try:
        rd_day = _parse_date(item.get("redeemed_on"))
    except (TypeError, ValueError):
        return None
    if (
        type(tx_id) is not str
        or not tx_id.strip()
        or type(rd_pts) is not int
        or rd_pts <= 0
        or type(b_before) is not int
        or type(b_after) is not int
        or b_before > ANNUAL_ACCUMULATION_CAP
        or b_after < 0
        or b_before - b_after != rd_pts
        or type(src) is not str
        or not src.strip()
    ):
        return None
    try:
        _validate_checkout_redemption_evidence(
            redeemed_points=rd_pts,
            order_reference=item.get("order_reference"),
            eligible_items=item.get("eligible_items"),
            excluded_items=item.get("excluded_items"),
            displayed_max_redeemable_points=item.get("displayed_max_redeemable_points"),
            checkout_evidence_reference=item.get("checkout_evidence_reference"),
            checkout_evidence_sha256=item.get("checkout_evidence_sha256"),
        )
    except ValueError:
        return None
    return rd_day, item


def _verified_year_cycle_movements(
    ledger: dict[str, Any],
    *,
    year: int,
    through_date: date,
) -> tuple[dict[str, Any] | None, str | None]:
    """Validate redemptions, cancellation restorations, and expiry rows for a year."""
    redemptions_raw = ledger.get("redemptions", [])
    if not isinstance(redemptions_raw, list):
        return None, "REDEMPTION_LEDGER_INVALID"
    redemptions_by_id: dict[str, tuple[date, dict[str, Any]]] = {}
    for item in redemptions_raw:
        validated = _validate_stored_redemption_entry(item)
        if validated is None:
            return None, "REDEMPTION_LEDGER_INVALID"
        rd_day, valid_item = validated
        tx_key = str(valid_item["transaction_id"]).strip()
        if tx_key in redemptions_by_id:
            return None, "REDEMPTION_LEDGER_INVALID"
        redemptions_by_id[tx_key] = (rd_day, valid_item)

    cancellations_raw = ledger.get("cancellations", [])
    if cancellations_raw is None:
        cancellations_raw = []
    if not isinstance(cancellations_raw, list):
        return None, "CANCELLATION_LEDGER_INVALID"
    seen_cancel_ids: set[str] = set()
    cancelled_per_tx: dict[str, int] = {}
    cancelled_for_year_redemptions = 0
    same_year_restored_points = 0
    for item in cancellations_raw:
        if type(item) is not dict:
            return None, "CANCELLATION_LEDGER_INVALID"
        c_id = item.get("cancellation_id")
        orig_id = item.get("original_transaction_id")
        restored = item.get("restored_points")
        b_before = item.get("balance_before")
        b_after = item.get("balance_after")
        src = item.get("source")
        try:
            c_day = _parse_date(item.get("cancelled_on"))
        except (TypeError, ValueError):
            return None, "CANCELLATION_LEDGER_INVALID"
        if (
            type(c_id) is not str
            or not c_id.strip()
            or c_id.strip() in seen_cancel_ids
            or type(orig_id) is not str
            or not orig_id.strip()
            or orig_id.strip() not in redemptions_by_id
            or type(restored) is not int
            or restored <= 0
            or type(b_before) is not int
            or type(b_after) is not int
            or not 0 <= b_before <= ANNUAL_ACCUMULATION_CAP
            or not 0 <= b_after <= ANNUAL_ACCUMULATION_CAP
            or b_after - b_before != restored
            or type(src) is not str
            or not src.strip()
        ):
            return None, "CANCELLATION_LEDGER_INVALID"
        orig_day, orig_row = redemptions_by_id[orig_id.strip()]
        if c_day < orig_day:
            return None, "CANCELLATION_LEDGER_INVALID"
        total_for_tx = cancelled_per_tx.get(orig_id.strip(), 0) + restored
        if total_for_tx > int(orig_row["redeemed_points"]):
            return None, "CANCELLATION_LEDGER_INVALID"
        seen_cancel_ids.add(c_id.strip())
        cancelled_per_tx[orig_id.strip()] = total_for_tx
        if orig_day.year == year and orig_day <= through_date and c_day <= through_date:
            cancelled_for_year_redemptions += restored
        if c_day.year == year and c_day <= through_date:
            same_year_restored_points += restored

    expirations_raw = ledger.get("expirations", [])
    if expirations_raw is None:
        expirations_raw = []
    if not isinstance(expirations_raw, list):
        return None, "EXPIRATION_LEDGER_INVALID"
    seen_exp_ids: set[str] = set()
    expired_year_points = 0
    for item in expirations_raw:
        if type(item) is not dict:
            return None, "EXPIRATION_LEDGER_INVALID"
        e_id = item.get("expiry_id")
        e_pts = item.get("expired_points")
        b_before = item.get("balance_before")
        b_after = item.get("balance_after")
        src = item.get("source")
        try:
            e_day = _parse_date(item.get("expired_on"))
        except (TypeError, ValueError):
            return None, "EXPIRATION_LEDGER_INVALID"
        if (
            type(e_id) is not str
            or not e_id.strip()
            or e_id.strip() in seen_exp_ids
            or type(e_pts) is not int
            or e_pts <= 0
            or type(b_before) is not int
            or type(b_after) is not int
            or not 0 <= b_before <= ANNUAL_ACCUMULATION_CAP
            or not 0 <= b_after <= ANNUAL_ACCUMULATION_CAP
            or b_before - b_after != e_pts
            or type(src) is not str
            or not src.strip()
        ):
            return None, "EXPIRATION_LEDGER_INVALID"
        if item.get("expiry_evidence_basis") != "exact_xiaomi_record":
            return None, "EXPIRATION_EVIDENCE_RECONCILIATION_REQUIRED"
        seen_exp_ids.add(e_id.strip())
        if e_day.year == year and e_day <= through_date:
            expired_year_points += e_pts

    gross_redeemed_points = sum(
        int(row["redeemed_points"])
        for rd_day, row in redemptions_by_id.values()
        if rd_day.year == year and rd_day <= through_date
    )
    net_redeemed_points = max(0, gross_redeemed_points - cancelled_for_year_redemptions)
    return {
        "gross_redeemed_points": gross_redeemed_points,
        "cancelled_points": cancelled_for_year_redemptions,
        "net_redeemed_points": net_redeemed_points,
        "expired_points": expired_year_points,
        "same_year_cancellation_restored_points": same_year_restored_points,
        "cancelled_per_transaction": cancelled_per_tx,
    }, None


def reconcile_calendar_year(
    account_state: dict[str, Any],
    *,
    year: int,
    credited_points_before_tracking: int,
    reconciled_through: str | date,
    source: str,
    current_balance_points: int,
    verified_point_lots: list[dict[str, Any]],
    point_lots_as_of: str | date | None = None,
) -> None:
    """Apply an owner-verified annual baseline; this is never inferred by the bot."""
    value = int(credited_points_before_tracking)
    if year < 2000 or value < 0:
        raise ValueError("Annual baseline must be a non-negative integer for year >= 2000.")
    source_text = str(source).strip()
    if not source_text:
        raise ValueError("A reconciliation source/record reference is required.")

    day = _parse_date(reconciled_through)
    if day.year != year:
        raise ValueError("Reconciliation date must belong to the selected calendar year.")
    lots_as_of = _parse_date(point_lots_as_of or day)
    if lots_as_of < day:
        raise ValueError("Point-lot inventory date cannot precede the annual reconciliation cutoff.")

    current_balance = int(current_balance_points)
    if not 0 <= current_balance <= 5000:
        raise ValueError("Current wallet balance must be between 0 and the 5,000-point cap.")
    if int(account_state.get("last_known_points", -1)) != current_balance:
        raise ValueError(
            "The supplied current balance does not match saved manager state. "
            "Run a fresh read-only diagnostic first."
        )
    if not isinstance(verified_point_lots, list):
        raise ValueError("verified_point_lots must be a list.")

    ledger = ensure_account_ledger(account_state, day)
    cycle_movements, movement_err = _verified_year_cycle_movements(
        ledger, year=year, through_date=day
    )
    if movement_err or cycle_movements is None:
        raise ValueError(
            "Redemption, cancellation, or expiry ledger history is invalid; repair it before reconciling."
        )
    max_allowed_baseline = ANNUAL_ACCUMULATION_CAP + int(
        cycle_movements["net_redeemed_points"]
    )
    if value > max_allowed_baseline:
        raise ValueError(
            "Annual baseline cannot exceed 5,000 plus verified net redeemed points in this calendar year."
        )

    pending_balance = ledger.get("pending_balance_reconciliation")
    if isinstance(pending_balance, dict) and pending_balance.get("status") != "settled":
        raise ValueError(
            "Balance movement reconciliation is still pending; complete its two verified follow-up claim observations first."
        )

    year_state = ledger["calendar_years"][str(year)]
    existing_baseline_verified = year_state.get("baseline_verified") is True
    previous_baseline = 0
    if existing_baseline_verified:
        previous_through_raw = year_state.get("reconciled_through_date")
        previous_baseline_raw = year_state.get("baseline_credited_points")
        try:
            previous_through = _parse_date(previous_through_raw)
        except (TypeError, ValueError):
            raise ValueError(
                "Existing annual baseline has an invalid reconciliation date; inspect and repair the ledger."
            )
        if (
            previous_through.year != year
            or type(previous_baseline_raw) is not int
            or not 0 <= previous_baseline_raw <= max_allowed_baseline
        ):
            raise ValueError("Existing annual baseline is invalid; inspect and repair the ledger.")
        if day < previous_through:
            raise ValueError(
                "Annual reconciliation cannot move its through-date backwards."
            )
        previous_baseline = previous_baseline_raw
        prior_ids = year_state.get("baseline_included_event_ids")
        if (
            isinstance(prior_ids, list)
            and all(type(item) is str for item in prior_ids)
            and len(prior_ids) == len(set(prior_ids))
        ):
            prior_included_ids = set(prior_ids)
        else:
            # Legacy baselines have no same-day cutoff snapshot. Count every
            # verified event on the old cutoff date again rather than risk
            # silently omitting a claim made later that same day.
            prior_included_ids = set()
        newly_observed = _annual_event_points(
            ledger,
            year=year,
            after_date=previous_through,
            through_date=day,
            baseline_included_event_ids=prior_included_ids,
        )
        if newly_observed is None:
            raise ValueError(
                "Daily Fire event history is invalid; reconcile the source history before setting the annual baseline."
            )
        prior_adjustment_ids_raw = year_state.get("baseline_included_adjustment_ids")
        prior_adjustment_ids = (
            set(prior_adjustment_ids_raw)
            if isinstance(prior_adjustment_ids_raw, list)
            and all(type(item) is str for item in prior_adjustment_ids_raw)
            and len(prior_adjustment_ids_raw) == len(set(prior_adjustment_ids_raw))
            else set()
        )
        newly_observed_adjustments = _annual_unattributed_credit_points(
            ledger,
            year=year,
            after_date=previous_through,
            through_date=day,
            baseline_included_adjustment_ids=prior_adjustment_ids,
        )
        if newly_observed_adjustments is None:
            raise ValueError(
                "Unattributed positive balance adjustments must be settled before updating the annual baseline."
            )
        minimum_baseline = previous_baseline + newly_observed + newly_observed_adjustments
    else:
        observed_events_total = _annual_event_points(
            ledger,
            year=year,
            after_date=date(year, 1, 1) - timedelta(days=1),
            through_date=day,
            baseline_included_event_ids=set(),
        )
        if observed_events_total is None:
            raise ValueError(
                "Daily Fire event history is invalid; reconcile the source history before setting the annual baseline."
            )
        observed_adjustments_total = _annual_unattributed_credit_points(
            ledger,
            year=year,
            after_date=date(year, 1, 1) - timedelta(days=1),
            through_date=day,
            baseline_included_adjustment_ids=set(),
        )
        if observed_adjustments_total is None:
            raise ValueError(
                "Unattributed positive balance adjustments must be settled before setting the annual baseline."
            )
        minimum_baseline = observed_events_total + observed_adjustments_total

    if value < minimum_baseline:
        raise ValueError(
            "Annual baseline cannot be lower than previously reconciled verified Daily Fire credits plus settled positive balance adjustments through the new date."
        )

    normalized_lots: list[dict[str, Any]] = []
    for item in verified_point_lots:
        if not isinstance(item, dict):
            raise ValueError("Each point lot must be an object.")
        credited_on = _parse_date(item.get("credited_on"))
        remaining = int(item.get("remaining_points", -1))
        if credited_on > lots_as_of or remaining <= 0:
            raise ValueError(
                "Point lots need a valid credit date on or before the wallet-inventory observation date and a positive remaining balance."
            )
        supplied_expiry = item.get("expires_on")
        if supplied_expiry:
            expiry_date = _parse_date(supplied_expiry)
            if expiry_date < credited_on:
                raise ValueError("A point lot expiry date cannot precede its credit date.")
            if expiry_date <= lots_as_of:
                raise ValueError(
                    "A remaining point lot cannot already be expired or expire on the wallet-inventory observation date. "
                    "Check the exact Xiaomi expiry date and current wallet history."
                )
            expiry_is_estimate = False
        else:
            expiry_date = _one_year_anniversary(credited_on)
            expiry_is_estimate = True
            if expiry_date <= lots_as_of:
                raise ValueError(
                    "The estimated point-lot expiry is on or before the wallet-inventory observation date. "
                    "Supply the exact later expiry shown by Xiaomi only if the account confirms the points are still valid."
                )
        normalized_lots.append({
            "credited_on": credited_on.isoformat(),
            "remaining_points": remaining,
            "estimated_expires_on": expiry_date.isoformat(),
            "expiry_date_is_estimate": expiry_is_estimate,
            "source": str(item.get("source") or source_text)[:240],
        })
    if sum(item["remaining_points"] for item in normalized_lots) != current_balance:
        raise ValueError(
            "Remaining point-lot amounts must add up exactly to the current wallet balance."
        )

    if lots_as_of > day:
        # The annual baseline intentionally stops at a completed day, while
        # the wallet/lot snapshot is taken today. Current-day lots are safe to
        # accept only when their remaining amount is covered by already
        # verified Daily Fire events; unknown purchase/manual credits must
        # wait until they can be included in a completed-day baseline.
        adjustments = ledger.get("balance_adjustments", [])
        if not isinstance(adjustments, list):
            raise ValueError(
                "Balance-adjustment history is invalid; reconcile after reviewing the full Xiaomi history."
            )
        for adjustment in adjustments:
            if type(adjustment) is not dict:
                raise ValueError(
                    "Balance-adjustment history is invalid; reconcile after reviewing the full Xiaomi history."
                )
            try:
                adjusted_on = _parse_date(adjustment.get("observed_on"))
                delta = adjustment.get("delta_points")
            except (TypeError, ValueError):
                raise ValueError(
                    "Balance-adjustment history is invalid; reconcile after reviewing the full Xiaomi history."
                )
            if type(delta) is not int:
                raise ValueError(
                    "Balance-adjustment history is invalid; reconcile after reviewing the full Xiaomi history."
                )
            if (
                day < adjusted_on <= lots_as_of
                and delta > 0
                and adjustment.get("attribution", "unknown") == "unknown"
            ):
                raise ValueError(
                    "An unattributed positive balance movement occurred after the annual cutoff. "
                    "Reconcile through that completed day or record its verified credit before reconciling."
                )

        tracked_after_cutoff = 0
        for event_year in range(day.year, lots_as_of.year + 1):
            event_points = _annual_event_points(
                ledger,
                year=event_year,
                after_date=day,
                through_date=lots_as_of,
                baseline_included_event_ids=set(),
            )
            if event_points is None:
                raise ValueError(
                    "Daily Fire event history after the annual cutoff is invalid; reconcile the source history first."
                )
            tracked_after_cutoff += event_points

        remaining_lots_after_cutoff = sum(
            item["remaining_points"]
            for item in normalized_lots
            if _parse_date(item["credited_on"]) > day
        )
        if remaining_lots_after_cutoff > tracked_after_cutoff:
            raise ValueError(
                "The current wallet contains point lots credited after the annual cutoff "
                "that are not covered by verified Daily Fire events. Reconcile through a completed day "
                "or record the additional credit from Xiaomi's transaction history first."
            )

    included_event_ids = sorted(
        item["event_id"]
        for item in ledger["events"]
        if _parse_date(item["credited_on"]).year == year
        and _parse_date(item["credited_on"]) <= day
    )
    included_adjustment_ids = sorted(
        item["adjustment_id"]
        for item in ledger.get("balance_adjustments", [])
        if isinstance(item, dict)
        and type(item.get("adjustment_id")) is str
        and _parse_date(item.get("observed_on")).year == year
        and _parse_date(item.get("observed_on")) <= day
    )
    ledger["calendar_years"][str(year)].update({
        "baseline_credited_points": value,
        "baseline_included_event_ids": included_event_ids,
        "baseline_included_adjustment_ids": included_adjustment_ids,
        "baseline_verified": True,
        "baseline_verified_on": day.isoformat(),
        "baseline_source": source_text[:240],
        "reconciled_through_date": day.isoformat(),
        "reconciliation_required": False,
        "reconciliation_reasons": [],
    })
    ledger["verified_point_lots"] = normalized_lots
    ledger["point_lots_reconciled"] = True
    ledger["point_lot_reconciliation_reason"] = None


def projected_valid_point_balance(
    account_state: dict[str, Any], *, as_of: str | date
) -> dict[str, Any]:
    """Project owner-reconciled lots or a complete estimated daily-history inventory."""
    day = _parse_date(as_of)
    ledger = account_state.get(LEDGER_KEY)
    if not isinstance(ledger, dict):
        return {"verified": False, "status": "POINT_LOTS_UNRECONCILED"}

    current_balance = account_state.get("last_known_points")
    if type(current_balance) is not int:
        return {"verified": False, "status": "POINT_LOTS_INVALID"}

    estimated_inventory = False
    if ledger.get("point_lots_reconciled") is True:
        lots = ledger.get("verified_point_lots")
    else:
        inventory = ledger.get("estimated_point_lot_inventory")
        if not isinstance(inventory, dict) or inventory.get("inventory_balance_matches_current") is not True:
            return {"verified": False, "status": "POINT_LOTS_UNRECONCILED"}
        lots = inventory.get("lots")
        estimated_inventory = True
        if inventory.get("inventory_complete") is not True:
            try:
                known_valid = 0
                known_expired = 0
                for item in lots if isinstance(lots, list) else []:
                    expiry = _parse_date(item.get("estimated_expires_on"))
                    points = int(item.get("remaining_points", 0))
                    if expiry > day:
                        known_valid += points
                    else:
                        known_expired += points
            except (AttributeError, TypeError, ValueError):
                return {"verified": False, "status": "POINT_LOTS_INVALID"}
            return {
                "verified": False,
                "status": "LEGACY_POINT_BALANCE_EXPIRY_DATE_UNVERIFIED",
                "as_of": day.isoformat(),
                "known_valid_points": known_valid,
                "known_expired_points": known_expired,
                "untracked_legacy_points": int(inventory.get("untracked_legacy_points") or 0),
                "expiry_confidence": "PARTIAL_ESTIMATED",
            }

    if not isinstance(lots, list):
        return {"verified": False, "status": "POINT_LOTS_INVALID"}

    try:
        if any(
            not isinstance(item, dict)
            or type(item.get("remaining_points")) is not int
            or item["remaining_points"] <= 0
            for item in lots
        ):
            return {"verified": False, "status": "POINT_LOTS_INVALID"}
        if sum(item["remaining_points"] for item in lots) != current_balance:
            return {"verified": False, "status": "POINT_LOTS_UNRECONCILED"}

        valid_points = 0
        expiring_points = 0
        estimated_lot_count = 0
        exact_lot_count = 0
        for item in lots:
            expiry = _parse_date(item.get("estimated_expires_on"))
            credited = _parse_date(item.get("credited_on"))
            if expiry < credited:
                return {"verified": False, "status": "POINT_LOTS_INVALID"}
            if item.get("expiry_date_is_estimate") is True:
                estimated_lot_count += 1
            else:
                exact_lot_count += 1
            if expiry > day:
                valid_points += item["remaining_points"]
            else:
                expiring_points += item["remaining_points"]
    except (AttributeError, KeyError, TypeError, ValueError):
        return {"verified": False, "status": "POINT_LOTS_INVALID"}

    return {
        "verified": True,
        "status": (
            "ESTIMATED_HISTORY_LOT_PROJECTION"
            if estimated_inventory else "VERIFIED_LOT_PROJECTION"
        ),
        "as_of": day.isoformat(),
        "projected_valid_points": valid_points,
        "points_expired_by_date": expiring_points,
        "estimate_based_lot_count": estimated_lot_count,
        "exact_expiry_lot_count": exact_lot_count,
        "expiry_confidence": (
            "ESTIMATED"
            if estimated_inventory
            else "MIXED_EXACT_AND_ESTIMATED"
            if estimated_lot_count and exact_lot_count
            else "ESTIMATED" if estimated_lot_count
            else "EXACT_OWNER_RECONCILED"
        ),
    }


def annual_claim_budget(
    account_state: dict[str, Any],
    *,
    today: str | date,
    required_credit_points: int = MAX_DAILY_FIRE_CREDIT,
) -> dict[str, Any]:
    """Allow a claim only with a verified yearly baseline and enough cap headroom."""
    day = _parse_date(today)
    if type(required_credit_points) is not int or not 1 <= required_credit_points <= ANNUAL_ACCUMULATION_CAP:
        return {"allowed": False, "status": "INVALID_REQUIRED_CREDIT_POINTS"}
    ledger = account_state.get(LEDGER_KEY)
    if not isinstance(ledger, dict):
        return {"allowed": False, "status": "LEDGER_NOT_INITIALIZED"}
    ledger = ensure_account_ledger(account_state, day)

    # A pending unexplained movement is counted provisionally in
    # _annual_unattributed_credit_points below. Do not block the verified
    # Daily Fire claims needed to complete its two-day settlement window.

    year_state = ledger.get("calendar_years", {}).get(str(day.year))
    if not isinstance(year_state, dict) or year_state.get("baseline_verified") is not True:
        return {"allowed": False, "status": "ANNUAL_BASELINE_UNVERIFIED"}

    if year_state.get("reconciliation_required", True):
        return {"allowed": False, "status": "ANNUAL_CREDIT_RECONCILIATION_REQUIRED"}

    current_balance = account_state.get("last_known_points")
    if type(current_balance) is not int or not 0 <= current_balance <= 5000:
        return {"allowed": False, "status": "WALLET_BALANCE_OUT_OF_RANGE"}

    # Annual earning capacity is independent of legacy dates, but every dated
    # lot is still checked for a known expiry before more credits are authorized.
    estimated_inventory = ledger.get("estimated_point_lot_inventory")
    if ledger.get("point_lots_reconciled") is True:
        lots = ledger.get("verified_point_lots")
    elif isinstance(estimated_inventory, dict) and estimated_inventory.get("inventory_balance_matches_current") is True:
        lots = estimated_inventory.get("lots")
    else:
        lots = None
    if lots is not None:
        if not isinstance(lots, list):
            return {"allowed": False, "status": "POINT_LOTS_INVALID"}
        try:
            if any(
                type(item) is not dict
                or type(item.get("remaining_points")) is not int
                or item.get("remaining_points") <= 0
                for item in lots
            ):
                return {"allowed": False, "status": "POINT_LOTS_INVALID"}
            for item in lots:
                credited_on = _parse_date(item.get("credited_on"))
                expires_on = _parse_date(item.get("estimated_expires_on"))
                if credited_on > day or expires_on < credited_on:
                    return {"allowed": False, "status": "POINT_LOTS_INVALID"}
            lot_balance = sum(item["remaining_points"] for item in lots)
            expired_lots = [
                item for item in lots
                if _parse_date(item.get("estimated_expires_on")) <= day
            ]
        except (AttributeError, TypeError, ValueError):
            return {"allowed": False, "status": "POINT_LOTS_INVALID"}
        inventory_is_complete = (
            ledger.get("point_lots_reconciled") is True
            or (
                isinstance(estimated_inventory, dict)
                and estimated_inventory.get("inventory_complete") is True
            )
        )
        if inventory_is_complete and lot_balance != current_balance:
            return {"allowed": False, "status": "POINT_LOTS_UNRECONCILED"}
        if expired_lots:
            return {
                "allowed": False,
                "status": "POINT_LOT_EXPIRY_RECONCILIATION_REQUIRED",
                "expired_lot_count": len(expired_lots),
                "expired_lot_points": sum(int(item["remaining_points"]) for item in expired_lots),
            }

    cycle_movements, movement_err = _verified_year_cycle_movements(
        ledger, year=day.year, through_date=day
    )
    if movement_err or cycle_movements is None:
        return {"allowed": False, "status": movement_err or "REDEMPTION_LEDGER_INVALID"}

    net_redeemed_year = int(cycle_movements["net_redeemed_points"])
    effective_year_allowance = ANNUAL_ACCUMULATION_CAP + net_redeemed_year

    baseline = year_state.get("baseline_credited_points")
    if type(baseline) is not int or not 0 <= baseline <= effective_year_allowance:
        return {"allowed": False, "status": "ANNUAL_BASELINE_INVALID"}

    try:
        through = _parse_date(year_state.get("reconciled_through_date"))
    except (TypeError, ValueError):
        return {"allowed": False, "status": "ANNUAL_BASELINE_INVALID"}
    if through.year != day.year or through > day:
        return {"allowed": False, "status": "ANNUAL_BASELINE_INVALID"}

    included_ids_raw = year_state.get("baseline_included_event_ids")
    if (
        not isinstance(included_ids_raw, list)
        or any(type(item) is not str for item in included_ids_raw)
        or len(included_ids_raw) != len(set(included_ids_raw))
    ):
        return {"allowed": False, "status": "ANNUAL_BASELINE_EVENT_SNAPSHOT_MISSING"}

    tracked = _annual_event_points(
        ledger,
        year=day.year,
        after_date=through,
        through_date=day,
        baseline_included_event_ids=set(included_ids_raw),
    )
    if tracked is None:
        return {"allowed": False, "status": "ANNUAL_EVENT_LEDGER_INVALID"}

    included_adjustment_ids_raw = year_state.get("baseline_included_adjustment_ids", [])
    if (
        not isinstance(included_adjustment_ids_raw, list)
        or any(type(item) is not str for item in included_adjustment_ids_raw)
        or len(included_adjustment_ids_raw) != len(set(included_adjustment_ids_raw))
    ):
        return {"allowed": False, "status": "ANNUAL_BASELINE_ADJUSTMENT_SNAPSHOT_INVALID"}
    tracked_adjustments = _annual_unattributed_credit_points(
        ledger,
        year=day.year,
        after_date=through,
        through_date=day,
        baseline_included_adjustment_ids=set(included_adjustment_ids_raw),
    )
    if tracked_adjustments is None:
        return {"allowed": False, "status": "ANNUAL_CREDIT_RECONCILIATION_REQUIRED"}

    # A future-dated event in the current calendar year is an integrity error,
    # not a credit that can safely be ignored for today's budget.
    for event in ledger.get("events", []):
        if _parse_date(event.get("credited_on")).year == day.year:
            if _parse_date(event.get("credited_on")) > day:
                return {"allowed": False, "status": "ANNUAL_EVENT_LEDGER_INVALID"}

    # Historical gross verified calendar-year credits stay immutable for audit;
    # owner-verified redemptions reopen same-year earning allowance up to the
    # remaining wallet space below 5,000 points.
    used = baseline + tracked + tracked_adjustments
    allowance_headroom = effective_year_allowance - used
    remaining_wallet_capacity = max(0, ANNUAL_ACCUMULATION_CAP - current_balance)
    redemption = latest_redemption_summary(account_state, today=day)
    credits_after_redemption = (
        0
        if redemption is None
        else redemption.get("verified_credits_after_redemption")
    )

    if allowance_headroom < 0:
        return {
            "allowed": False,
            "status": "ANNUAL_CAP_ALREADY_EXCEEDED",
            "calendar_year": day.year,
            "baseline_credited_points": baseline,
            "tracked_credited_points": tracked,
            "tracked_unattributed_positive_adjustments": tracked_adjustments,
            "total_accounted_for": used,
            "gross_calendar_year_credits": used,
            "verified_redeemed_points": cycle_movements["gross_redeemed_points"],
            "verified_cancelled_points": cycle_movements["cancelled_points"],
            "verified_net_redeemed_points": net_redeemed_year,
            "effective_year_allowance": effective_year_allowance,
            "allowance_headroom": allowance_headroom,
            "current_balance_points": current_balance,
            "remaining_wallet_capacity": remaining_wallet_capacity,
            "verified_credits_after_redemption": credits_after_redemption,
            "verified_expired_points": cycle_movements["expired_points"],
            "remaining_annual_headroom": allowance_headroom,
            "redemption_cycle_reopened": net_redeemed_year > 0,
        }
    remaining = min(allowance_headroom, remaining_wallet_capacity)
    needed = required_credit_points
    allowed = remaining >= needed
    return {
        "allowed": allowed,
        "status": "CAP_HEADROOM_AVAILABLE" if allowed else "ANNUAL_CAP_HEADROOM_INSUFFICIENT",
        "calendar_year": day.year,
        "baseline_credited_points": baseline,
        "tracked_credited_points": tracked,
        "tracked_unattributed_positive_adjustments": tracked_adjustments,
        "total_accounted_for": used,
        "gross_calendar_year_credits": used,
        "verified_redeemed_points": cycle_movements["gross_redeemed_points"],
        "verified_cancelled_points": cycle_movements["cancelled_points"],
        "verified_net_redeemed_points": net_redeemed_year,
        "effective_year_allowance": effective_year_allowance,
        "allowance_headroom": allowance_headroom,
        "current_balance_points": current_balance,
        "remaining_wallet_capacity": remaining_wallet_capacity,
        "verified_credits_after_redemption": credits_after_redemption,
        "verified_expired_points": cycle_movements["expired_points"],
        "remaining_annual_headroom": remaining,
        "required_credit_points": needed,
        "redemption_cycle_reopened": net_redeemed_year > 0,
    }


def record_redemption_transaction(
    account_state: dict[str, Any],
    *,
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
    transaction_id: str | None = None,
    redeemed_at: str | datetime | None = None,
    same_day_order: str | None = None,
    verified_post_redemption_lots: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Record an owner-verified partial or full redemption atomically.

    Requires Xiaomi checkout evidence (order reference, eligible product line
    items and values, excluded items, and Xiaomi's displayed maximum redeemable
    points) and rejects transactions exceeding the displayed checkout limit.
    Every input and supplied point lot is fully validated before mutating
    ``account_state``. On any validation error or conflicting duplicate ID, the
    original ``account_state`` remains completely unchanged and cumulative gross
    earned credits are never modified.
    """
    if not isinstance(account_state, dict):
        raise ValueError("account_state must be a dictionary.")

    day = _parse_date(redeemed_on)
    if type(redeemed_points) is not int or redeemed_points <= 0:
        raise ValueError("redeemed_points must be a positive integer.")
    if (
        type(balance_before) is not int
        or balance_before < redeemed_points
        or balance_before > ANNUAL_ACCUMULATION_CAP
    ):
        raise ValueError(
            "balance_before must be an integer between redeemed_points and 5,000."
        )
    if (
        type(balance_after) is not int
        or balance_after != balance_before - redeemed_points
        or not 0 <= balance_after <= ANNUAL_ACCUMULATION_CAP
    ):
        raise ValueError(
            "balance_after must equal balance_before - redeemed_points within 0..5,000."
        )
    if not isinstance(source, str) or not source.strip():
        raise ValueError("A redemption verification source is required.")
    source_text = source.strip()

    checkout_evidence = _validate_checkout_redemption_evidence(
        redeemed_points=redeemed_points,
        order_reference=order_reference,
        eligible_items=eligible_items,
        excluded_items=excluded_items,
        displayed_max_redeemable_points=displayed_max_redeemable_points,
        checkout_evidence_reference=checkout_evidence_reference,
        checkout_evidence_sha256=checkout_evidence_sha256,
    )

    if transaction_id is not None:
        if not isinstance(transaction_id, str) or not transaction_id.strip():
            raise ValueError("transaction_id must be a non-empty string when provided.")
        tx_id = transaction_id.strip()
    else:
        tx_id = f"redemption:{day.isoformat()}:{redeemed_points}:{balance_before}->{balance_after}"

    parsed_redeemed_at = (
        _parse_aware_datetime(redeemed_at, expected_date=day).isoformat()
        if redeemed_at is not None else None
    )
    if same_day_order is not None:
        if not isinstance(same_day_order, str) or same_day_order not in VALID_SAME_DAY_ORDERS:
            raise ValueError(
                f"same_day_order must be one of {VALID_SAME_DAY_ORDERS} when provided."
            )

    normalized_lots: list[dict[str, Any]] | None = None
    if verified_post_redemption_lots is not None:
        normalized_lots = _validate_and_normalize_supplied_lots(
            verified_post_redemption_lots,
            as_of_day=day,
            expected_balance=balance_after,
            source_text=source_text,
            lot_label="Post-redemption point lots",
            require_balance_sum_message=(
                "Remaining post-redemption point lots must sum exactly to balance_after."
            ),
        )

    entry: dict[str, Any] = {
        "transaction_id": tx_id,
        "redeemed_on": day.isoformat(),
        "redeemed_points": redeemed_points,
        "balance_before": balance_before,
        "balance_after": balance_after,
        "source": source_text[:240],
        **checkout_evidence,
    }
    if parsed_redeemed_at is not None:
        entry["redeemed_at"] = parsed_redeemed_at
    if same_day_order is not None:
        entry["same_day_order"] = same_day_order

    # Work on an isolated copy until every invariant and wallet check succeeds.
    staged = copy.deepcopy(account_state)
    ledger = ensure_account_ledger(staged, day)
    redemptions = ledger.setdefault("redemptions", [])

    existing = next(
        (
            item for item in redemptions
            if isinstance(item, dict) and item.get("transaction_id") == tx_id
        ),
        None,
    )
    if existing is not None:
        if existing == entry:
            return {"recorded": False, "reason": "duplicate_redemption", "redemption": copy.deepcopy(existing)}
        raise ValueError(
            f"Conflicting redemption transaction ID {tx_id!r} already exists; "
            "original account state was left unchanged."
        )
    conflicting_order = next(
        (
            item for item in redemptions
            if isinstance(item, dict)
            and item.get("order_reference") == checkout_evidence["order_reference"]
        ),
        None,
    )
    if conflicting_order is not None:
        raise ValueError(
            f"Conflicting redemption for order_reference {checkout_evidence['order_reference']!r} "
            "already exists; original account state was left unchanged."
        )

    wallet_snapshot = staged.get("last_known_points")
    if wallet_snapshot is not None and (
        type(wallet_snapshot) is not int or wallet_snapshot not in (balance_before, balance_after)
    ):
        raise ValueError(
            "Saved wallet snapshot does not match redemption balance_before or balance_after."
        )

    redemptions.append(entry)
    staged["last_known_points"] = balance_after

    if balance_after < ANNUAL_ACCUMULATION_CAP:
        staged["ready_cycle_open"] = False
        staged["spend_seen_since_ready"] = True

    if normalized_lots is not None:
        ledger["verified_point_lots"] = normalized_lots
        ledger["point_lots_reconciled"] = True
        ledger["point_lot_reconciliation_reason"] = None
    else:
        ledger["point_lots_reconciled"] = False
        ledger["point_lot_reconciliation_reason"] = (
            "Redemption recorded; reconcile remaining point lots from Xiaomi records."
        )

    # Link at most one matching unattributed negative adjustment or wallet drop
    # observed on or after redeemed_on (supports delayed recording on day D+1).
    adjustments = ledger.get("balance_adjustments")
    if isinstance(adjustments, list):
        candidates: list[tuple[date, int, dict[str, Any]]] = []
        for idx, item in enumerate(adjustments):
            if not isinstance(item, dict):
                continue
            if item.get("attribution", "unknown") != "unknown":
                continue
            if item.get("delta_points") != -redeemed_points:
                continue
            try:
                obs_on = _parse_date(item.get("observed_on"))
            except (TypeError, ValueError):
                continue
            if obs_on >= day:
                candidates.append((obs_on, idx, item))
        if candidates:
            candidates.sort(key=lambda row: (row[0], row[1]))
            matched_adj = candidates[0][2]
            matched_adj["attribution"] = "redemption"
            matched_adj["attributed_redemption_id"] = tx_id
            matched_adj["attributed_redeemed_on"] = day.isoformat()

    for drop_key in ("last_balance_decrease", "balance_decrease_pending"):
        drop_obj = staged.get(drop_key)
        if not isinstance(drop_obj, dict) or drop_obj.get("attributed_redemption_id"):
            continue
        if _redemption_matches_decrease(
            entry,
            observed_on=str(drop_obj.get("detected_at", ""))[:10],
            decrease_points=drop_obj.get("decrease_points"),
            from_points=drop_obj.get("from_points"),
            to_points=drop_obj.get("to_points"),
        ):
            drop_obj["attributed_redemption_id"] = tx_id

    account_state.clear()
    account_state.update(staged)
    return {"recorded": True, "redemption": copy.deepcopy(entry)}


def record_redemption_cancellation(
    account_state: dict[str, Any],
    *,
    cancelled_on: str | date,
    original_transaction_id: str,
    restored_points: int,
    balance_before: int,
    balance_after: int,
    source: str,
    cancellation_id: str | None = None,
    cancelled_at: str | datetime | None = None,
    verified_post_cancellation_lots: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Record an owner-verified redemption cancellation restoration atomically.

    Restored points return to the wallet without creating new earned credits and
    reduce net redeemed capacity linked to the original redemption transaction.
    """
    if not isinstance(account_state, dict):
        raise ValueError("account_state must be a dictionary.")
    day = _parse_date(cancelled_on)
    if not isinstance(original_transaction_id, str) or not original_transaction_id.strip():
        raise ValueError("original_transaction_id must be a non-empty string.")
    orig_id = original_transaction_id.strip()
    if type(restored_points) is not int or restored_points <= 0:
        raise ValueError("restored_points must be a positive integer.")
    if (
        type(balance_before) is not int
        or not 0 <= balance_before <= ANNUAL_ACCUMULATION_CAP
    ):
        raise ValueError("balance_before must be an integer within 0..5,000.")
    if (
        type(balance_after) is not int
        or balance_after != balance_before + restored_points
        or not 0 <= balance_after <= ANNUAL_ACCUMULATION_CAP
    ):
        raise ValueError(
            "balance_after must equal balance_before + restored_points within 0..5,000."
        )
    if not isinstance(source, str) or not source.strip():
        raise ValueError("A cancellation verification source is required.")
    source_text = source.strip()

    if cancellation_id is not None:
        if not isinstance(cancellation_id, str) or not cancellation_id.strip():
            raise ValueError("cancellation_id must be a non-empty string when provided.")
        c_id = cancellation_id.strip()
    else:
        c_id = f"cancellation:{day.isoformat()}:{orig_id}:{restored_points}"

    parsed_cancelled_at = (
        _parse_aware_datetime(cancelled_at, expected_date=day).isoformat()
        if cancelled_at is not None else None
    )
    normalized_lots: list[dict[str, Any]] | None = None
    if verified_post_cancellation_lots is not None:
        normalized_lots = _validate_and_normalize_supplied_lots(
            verified_post_cancellation_lots,
            as_of_day=day,
            expected_balance=balance_after,
            source_text=source_text,
            lot_label="Post-cancellation point lots",
            require_balance_sum_message=(
                "Remaining post-cancellation point lots must sum exactly to balance_after."
            ),
        )

    entry: dict[str, Any] = {
        "cancellation_id": c_id,
        "original_transaction_id": orig_id,
        "cancelled_on": day.isoformat(),
        "restored_points": restored_points,
        "balance_before": balance_before,
        "balance_after": balance_after,
        "source": source_text[:240],
    }
    if parsed_cancelled_at is not None:
        entry["cancelled_at"] = parsed_cancelled_at

    staged = copy.deepcopy(account_state)
    ledger = ensure_account_ledger(staged, day)
    cancellations = ledger.setdefault("cancellations", [])

    existing = next(
        (
            item for item in cancellations
            if isinstance(item, dict) and item.get("cancellation_id") == c_id
        ),
        None,
    )
    if existing is not None:
        if existing == entry:
            return {
                "recorded": False,
                "reason": "duplicate_cancellation",
                "cancellation": copy.deepcopy(existing),
            }
        raise ValueError(
            f"Conflicting cancellation ID {c_id!r} already exists; original account state was left unchanged."
        )

    orig_tx = next(
        (
            item for item in ledger.get("redemptions", [])
            if isinstance(item, dict) and item.get("transaction_id") == orig_id
        ),
        None,
    )
    if orig_tx is None:
        raise ValueError(
            f"Original redemption transaction {orig_id!r} was not found."
        )
    if day < _parse_date(orig_tx["redeemed_on"]):
        raise ValueError(
            "Cancellation date cannot precede the original redemption date."
        )
    already_cancelled = sum(
        int(item["restored_points"])
        for item in cancellations
        if isinstance(item, dict) and item.get("original_transaction_id") == orig_id
    )
    if already_cancelled + restored_points > int(orig_tx["redeemed_points"]):
        raise ValueError(
            "Restored cancellation points cannot exceed remaining uncancelled points on the original redemption."
        )

    wallet_snapshot = staged.get("last_known_points")
    if wallet_snapshot is not None and (
        type(wallet_snapshot) is not int or wallet_snapshot not in (balance_before, balance_after)
    ):
        raise ValueError(
            "Saved wallet snapshot does not match cancellation balance_before or balance_after."
        )

    cancellations.append(entry)
    staged["last_known_points"] = balance_after

    if normalized_lots is not None:
        ledger["verified_point_lots"] = normalized_lots
        ledger["point_lots_reconciled"] = True
        ledger["point_lot_reconciliation_reason"] = None
    else:
        ledger["point_lots_reconciled"] = False
        ledger["point_lot_reconciliation_reason"] = (
            "Cancellation restoration recorded; reconcile remaining point lots from Xiaomi records."
        )

    adjustments = ledger.get("balance_adjustments")
    if isinstance(adjustments, list):
        for item in adjustments:
            if (
                isinstance(item, dict)
                and item.get("attribution", "unknown") == "unknown"
                and item.get("delta_points") == restored_points
            ):
                try:
                    obs_on = _parse_date(item.get("observed_on"))
                except (TypeError, ValueError):
                    continue
                if obs_on >= day:
                    item["attribution"] = "cancellation_restoration"
                    item["attributed_cancellation_id"] = c_id
                    break

    account_state.clear()
    account_state.update(staged)
    return {"recorded": True, "cancellation": copy.deepcopy(entry)}


def record_point_expiry_event(
    account_state: dict[str, Any],
    *,
    expired_on: str | date,
    expired_points: int,
    balance_before: int,
    balance_after: int,
    source: str,
    expiry_id: str | None = None,
    expiry_evidence_basis: str | None = None,
    verified_post_expiry_lots: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Record a verified Mi Points expiry event atomically without reopening earning capacity."""
    if not isinstance(account_state, dict):
        raise ValueError("account_state must be a dictionary.")
    day = _parse_date(expired_on)
    if type(expired_points) is not int or expired_points <= 0:
        raise ValueError("expired_points must be a positive integer.")
    if (
        type(balance_before) is not int
        or balance_before < expired_points
        or balance_before > ANNUAL_ACCUMULATION_CAP
    ):
        raise ValueError(
            "balance_before must be an integer between expired_points and 5,000."
        )
    if (
        type(balance_after) is not int
        or balance_after != balance_before - expired_points
        or not 0 <= balance_after <= ANNUAL_ACCUMULATION_CAP
    ):
        raise ValueError(
            "balance_after must equal balance_before - expired_points within 0..5,000."
        )
    if not isinstance(source, str) or not source.strip():
        raise ValueError("An expiry verification source is required.")
    source_text = source.strip()

    if expiry_evidence_basis is None:
        raise ValueError(
            "Exact Xiaomi expiry evidence is required (expiry_evidence_basis='exact_xiaomi_record')."
        )
    if not isinstance(expiry_evidence_basis, str) or not expiry_evidence_basis.strip():
        raise ValueError("expiry_evidence_basis must be a non-empty string.")
    candidate_basis = expiry_evidence_basis.strip()
    if candidate_basis == "estimated_date_elapsed":
        raise ValueError(
            "Cannot infer point expiry merely because an estimated expiry date elapsed; "
            "verify exact expired points in Xiaomi's Mi Points history first."
        )
    if candidate_basis != "exact_xiaomi_record":
        raise ValueError(
            "expiry_evidence_basis must be 'exact_xiaomi_record' for confirmed expiry events."
        )
    normalized_basis = candidate_basis

    if expiry_id is not None:
        if not isinstance(expiry_id, str) or not expiry_id.strip():
            raise ValueError("expiry_id must be a non-empty string when provided.")
        e_id = expiry_id.strip()
    else:
        e_id = f"expiry:{day.isoformat()}:{expired_points}:{balance_before}->{balance_after}"

    normalized_lots: list[dict[str, Any]] | None = None
    if verified_post_expiry_lots is not None:
        normalized_lots = _validate_and_normalize_supplied_lots(
            verified_post_expiry_lots,
            as_of_day=day,
            expected_balance=balance_after,
            source_text=source_text,
            lot_label="Post-expiry point lots",
            require_balance_sum_message=(
                "Remaining post-expiry point lots must sum exactly to balance_after."
            ),
        )

    entry: dict[str, Any] = {
        "expiry_id": e_id,
        "expired_on": day.isoformat(),
        "expired_points": expired_points,
        "balance_before": balance_before,
        "balance_after": balance_after,
        "source": source_text[:240],
        "expiry_evidence_basis": normalized_basis,
    }

    staged = copy.deepcopy(account_state)
    ledger = ensure_account_ledger(staged, day)
    expirations = ledger.setdefault("expirations", [])

    existing = next(
        (
            item for item in expirations
            if isinstance(item, dict) and item.get("expiry_id") == e_id
        ),
        None,
    )
    if existing is not None:
        if existing == entry:
            return {"recorded": False, "reason": "duplicate_expiry", "expiry": copy.deepcopy(existing)}
        raise ValueError(
            f"Conflicting expiry ID {e_id!r} already exists; original account state was left unchanged."
        )

    wallet_snapshot = staged.get("last_known_points")
    if wallet_snapshot is not None and (
        type(wallet_snapshot) is not int or wallet_snapshot not in (balance_before, balance_after)
    ):
        raise ValueError(
            "Saved wallet snapshot does not match expiry balance_before or balance_after."
        )

    expirations.append(entry)
    staged["last_known_points"] = balance_after

    if normalized_lots is not None:
        ledger["verified_point_lots"] = normalized_lots
        ledger["point_lots_reconciled"] = True
        ledger["point_lot_reconciliation_reason"] = None
    else:
        ledger["point_lots_reconciled"] = False
        ledger["point_lot_reconciliation_reason"] = (
            "Expiry event recorded; reconcile remaining point lots from Xiaomi records."
        )

    adjustments = ledger.get("balance_adjustments")
    if isinstance(adjustments, list):
        for item in adjustments:
            if (
                isinstance(item, dict)
                and item.get("attribution", "unknown") == "unknown"
                and item.get("delta_points") == -expired_points
            ):
                try:
                    obs_on = _parse_date(item.get("observed_on"))
                except (TypeError, ValueError):
                    continue
                if obs_on >= day:
                    item["attribution"] = "expiry"
                    item["attributed_expiry_id"] = e_id
                    break

    for drop_key in ("last_balance_decrease", "balance_decrease_pending"):
        drop_obj = staged.get(drop_key)
        if not isinstance(drop_obj, dict) or drop_obj.get("attributed_redemption_id") or drop_obj.get("attributed_expiry_id"):
            continue
        if (
            drop_obj.get("decrease_points") == expired_points
            and (
                drop_obj.get("from_points") is None
                or (
                    drop_obj.get("from_points") == balance_before
                    and drop_obj.get("to_points") == balance_after
                )
            )
        ):
            try:
                obs_date = _parse_date(str(drop_obj.get("detected_at", ""))[:10])
            except (TypeError, ValueError):
                continue
            if obs_date >= day:
                drop_obj["attributed_expiry_id"] = e_id

    account_state.clear()
    account_state.update(staged)
    return {"recorded": True, "expiry": copy.deepcopy(entry)}


def _validated_events(ledger: dict[str, Any]) -> list[tuple[date, dict[str, Any]]] | None:
    events = ledger.get("events")
    if not isinstance(events, list):
        return None
    seen: set[str] = set()
    parsed: list[tuple[date, dict[str, Any]]] = []
    for item in events:
        if type(item) is not dict:
            return None
        try:
            credited_on = _parse_date(item.get("credited_on"))
            points = item.get("points")
            before_points = item.get("before_points")
            after_points = item.get("after_points")
            event_id = item.get("event_id")
            result_name = item.get("result")
            calendar_year = item.get("calendar_year")
            observed_delta = item.get("observed_balance_delta")
        except (TypeError, ValueError):
            return None

        expected_id = f"daily-fire:{credited_on.isoformat()}"
        if (
            type(event_id) is not str
            or event_id != expected_id
            or event_id in seen
            or type(points) is not int
            or points not in (10, 110)
            or type(before_points) is not int
            or type(after_points) is not int
            or not 0 <= before_points <= 5000
            or not 0 <= after_points <= 5000
            or after_points - before_points != points
            or type(observed_delta) is not int
            or observed_delta != points
            or type(calendar_year) is not int
            or calendar_year != credited_on.year
            or result_name not in VERIFIED_CLAIM_RESULTS
        ):
            return None
        seen.add(event_id)
        parsed.append((credited_on, item))
    parsed.sort(key=lambda pair: pair[0])
    return parsed


def verified_daily_fire_points_in_window(
    account_state: dict[str, Any],
    start_date: str | date,
    end_date: str | date,
) -> int | None:
    """Return validated Daily Fire credit points in an inclusive date window.

    A missing or invalid event ledger returns None (unmeasured). A structurally
    valid ledger with no verified credits in the window returns 0. Only events
    passing the complete ledger integrity validator are counted.
    """
    if not isinstance(account_state, dict):
        return None
    try:
        start = _parse_date(start_date)
        end = _parse_date(end_date)
    except (TypeError, ValueError):
        return None
    if end < start:
        return None

    ledger = account_state.get(LEDGER_KEY)
    if not isinstance(ledger, dict):
        return None
    validated = _validated_events(ledger)
    if validated is None:
        return None
    return sum(
        int(event["points"])
        for event_date, event in validated
        if start <= event_date <= end
    )


def latest_redemption_summary(
    account_state: dict[str, Any], *, today: str | date | None = None
) -> dict[str, Any] | None:
    """Return the latest valid recorded redemption and verified post-redemption credits."""
    ledger = account_state.get(LEDGER_KEY)
    if not isinstance(ledger, dict):
        return None
    redemptions = ledger.get("redemptions")
    if not isinstance(redemptions, list) or not redemptions:
        return None
    cutoff = _parse_date(today) if today is not None else None

    valid_redemptions: list[tuple[date, int, dict[str, Any]]] = []
    for idx, item in enumerate(redemptions):
        validated = _validate_stored_redemption_entry(item)
        if validated is None:
            return None
        redeemed_on, valid_item = validated
        if cutoff is not None and redeemed_on > cutoff:
            continue
        valid_redemptions.append((redeemed_on, idx, valid_item))

    if not valid_redemptions:
        return None
    valid_redemptions.sort(key=lambda row: (row[0], row[1]))
    latest_date, _, latest = valid_redemptions[-1]
    balance_before = int(latest["balance_before"])
    balance_after = int(latest["balance_after"])

    credits_after = 0
    same_day_ordering_verified = True
    same_day_ordering_status = "UNAMBIGUOUS"
    validated = _validated_events(ledger)
    if validated is None:
        return None
    for event_date, event in validated:
        if cutoff is not None and event_date > cutoff:
            continue
        if event_date > latest_date:
            credits_after += int(event["points"])
        elif event_date == latest_date:
            ev_before = int(event["before_points"])
            ev_after = int(event["after_points"])
            ev_points = int(event["points"])

            # Explicit timestamp comparison takes precedence when both are present.
            ev_at_raw = event.get("credited_at")
            rd_at_raw = latest.get("redeemed_at")
            same_day_order = latest.get("same_day_order")
            if ev_at_raw is not None and rd_at_raw is not None:
                try:
                    ev_at = _parse_aware_datetime(ev_at_raw, expected_date=latest_date)
                    rd_at = _parse_aware_datetime(rd_at_raw, expected_date=latest_date)
                except ValueError:
                    same_day_ordering_verified = False
                    same_day_ordering_status = "SAME_DAY_CREDIT_ORDER_UNVERIFIED"
                    continue
                if ev_at == rd_at:
                    same_day_ordering_verified = False
                    same_day_ordering_status = "SAME_DAY_CREDIT_ORDER_UNVERIFIED"
                elif ev_at < rd_at:
                    if same_day_order == "before_daily_credit":
                        same_day_ordering_verified = False
                        same_day_ordering_status = "SAME_DAY_CREDIT_ORDER_UNVERIFIED"
                else:
                    # A same-day credit asserted as post-redemption must not contradict
                    # the redemption's wallet before/after evidence (e.g. ev_after ==
                    # balance_before or ev_before != balance_after without prior credit).
                    if (
                        same_day_order == "after_daily_credit"
                        or ev_after == balance_before
                        or ev_before != balance_after
                    ):
                        same_day_ordering_verified = False
                        same_day_ordering_status = "SAME_DAY_CREDIT_ORDER_UNVERIFIED"
                    else:
                        credits_after += ev_points
            elif same_day_order in VALID_SAME_DAY_ORDERS:
                if same_day_order == "after_daily_credit":
                    # Pre-redemption Daily Fire credit happened first; never add to post-redemption credits.
                    pass
                else:
                    if ev_after == balance_before or ev_before != balance_after or ev_after <= balance_after:
                        same_day_ordering_verified = False
                        same_day_ordering_status = "SAME_DAY_CREDIT_ORDER_UNVERIFIED"
                    else:
                        credits_after += ev_points
            elif ev_after == balance_before:
                # Wallet delta landed directly at the pre-redemption balance -> credit occurred first.
                pass
            else:
                # Without reliable same-day ordering evidence, fail closed rather than guessing.
                same_day_ordering_verified = False
                same_day_ordering_status = "SAME_DAY_CREDIT_ORDER_UNVERIFIED"

    cancelled_for_latest = 0
    for item in ledger.get("cancellations", []) if isinstance(ledger.get("cancellations"), list) else []:
        if (
            isinstance(item, dict)
            and item.get("original_transaction_id") == latest.get("transaction_id")
        ):
            if cutoff is not None:
                try:
                    if _parse_date(item.get("cancelled_on")) > cutoff:
                        continue
                except (TypeError, ValueError):
                    continue
            if type(item.get("restored_points")) is int:
                cancelled_for_latest += int(item["restored_points"])

    return {
        "transaction_id": latest.get("transaction_id"),
        "redeemed_on": latest_date.isoformat(),
        "redeemed_points": int(latest["redeemed_points"]),
        "cancelled_points": cancelled_for_latest,
        "net_redeemed_points": max(0, int(latest["redeemed_points"]) - cancelled_for_latest),
        "balance_before": balance_before,
        "balance_after": balance_after,
        "source": latest.get("source"),
        "order_reference": latest.get("order_reference"),
        "displayed_max_redeemable_points": latest.get("displayed_max_redeemable_points"),
        "checkout_evidence_reference": latest.get("checkout_evidence_reference"),
        "checkout_evidence_sha256": latest.get("checkout_evidence_sha256"),
        "eligible_items": copy.deepcopy(latest.get("eligible_items")),
        "eligible_total_value": latest.get("eligible_total_value"),
        "excluded_items": copy.deepcopy(latest.get("excluded_items")),
        "excluded_total_value": latest.get("excluded_total_value"),
        "redeemed_at": latest.get("redeemed_at"),
        "same_day_order": latest.get("same_day_order"),
        "same_day_ordering_verified": same_day_ordering_verified,
        "same_day_ordering_status": same_day_ordering_status,
        "verified_credits_after_redemption": credits_after if same_day_ordering_verified else None,
        "expected_balance_from_redemption": (
            balance_after + credits_after if same_day_ordering_verified else None
        ),
    }


def _redemption_matches_decrease(
    redemption: dict[str, Any],
    *,
    observed_on: str | date,
    decrease_points: Any,
    from_points: Any = None,
    to_points: Any = None,
    require_wallet_endpoints: bool = True,
) -> bool:
    """Return True only when an observed balance decrease matches the redemption exactly."""
    if not isinstance(redemption, dict):
        return False
    try:
        obs_date = _parse_date(observed_on)
        redeemed_date = _parse_date(redemption.get("redeemed_on"))
    except (TypeError, ValueError):
        return False
    if obs_date < redeemed_date:
        return False
    redeemed_pts = redemption.get("redeemed_points")
    b_before = redemption.get("balance_before")
    b_after = redemption.get("balance_after")
    if (
        type(redeemed_pts) is not int
        or type(b_before) is not int
        or type(b_after) is not int
        or type(decrease_points) is not int
        or decrease_points <= 0
        or decrease_points != redeemed_pts
    ):
        return False
    if from_points is not None or to_points is not None:
        return (
            type(from_points) is int
            and type(to_points) is int
            and from_points == b_before
            and to_points == b_after
        )
    return not require_wallet_endpoints


def has_unattributed_decrease_without_redemption(
    account_state: dict[str, Any], *, today: str | date | None = None
) -> bool:
    """True when any negative adjustment or decrease lacks a matching verified redemption."""
    ledger = account_state.get(LEDGER_KEY)
    cutoff = _parse_date(today) if today is not None else None

    valid_redemptions: list[dict[str, Any]] = []
    valid_by_id: dict[str, dict[str, Any]] = {}
    if isinstance(ledger, dict):
        redemptions = ledger.get("redemptions")
        if redemptions is not None and not isinstance(redemptions, list):
            return True
        if isinstance(redemptions, list):
            for item in redemptions:
                validated = _validate_stored_redemption_entry(item)
                if validated is None:
                    return True
                rd_date, valid_item = validated
                if cutoff is not None and rd_date > cutoff:
                    continue
                valid_redemptions.append(valid_item)
                tx_id = valid_item.get("transaction_id")
                if isinstance(tx_id, str) and tx_id.strip():
                    valid_by_id[tx_id.strip()] = valid_item

    valid_expiries_by_id: dict[str, dict[str, Any]] = {}
    if isinstance(ledger, dict):
        expirations = ledger.get("expirations")
        if expirations is not None and not isinstance(expirations, list):
            return True
        if isinstance(expirations, list):
            for item in expirations:
                if type(item) is not dict:
                    return True
                try:
                    exp_date = _parse_date(item.get("expired_on"))
                except (TypeError, ValueError):
                    return True
                exp_pts = item.get("expired_points")
                b_before = item.get("balance_before")
                b_after = item.get("balance_after")
                exp_id = item.get("expiry_id")
                if (
                    type(exp_pts) is not int
                    or exp_pts <= 0
                    or type(b_before) is not int
                    or type(b_after) is not int
                    or b_before - b_after != exp_pts
                    or b_after < 0
                    or item.get("expiry_evidence_basis") != "exact_xiaomi_record"
                ):
                    return True
                if cutoff is not None and exp_date > cutoff:
                    continue
                if isinstance(exp_id, str) and exp_id.strip():
                    valid_expiries_by_id[exp_id.strip()] = item

    # Each negative balance_adjustment must match one distinct recorded redemption or expiry.
    consumed_ids: set[int] = set()
    consumed_expiry_ids: set[int] = set()
    if isinstance(ledger, dict):
        adjustments = ledger.get("balance_adjustments", [])
        if not isinstance(adjustments, list):
            return True
        # First validate explicitly attributed items and reserve their transactions 1-to-1.
        for item in adjustments:
            if not isinstance(item, dict):
                return True
            delta = item.get("delta_points")
            if type(delta) is not int or delta >= 0:
                continue
            if (
                item.get("attribution", "unknown") == "unknown"
                and item.get("settlement_status") == "BALANCE_RECONCILED"
            ):
                continue
            if cutoff is not None:
                try:
                    if _parse_date(item.get("observed_on")) > cutoff:
                        continue
                except (TypeError, ValueError):
                    return True
            if item.get("attribution") == "redemption":
                attr_id = item.get("attributed_redemption_id")
                target = valid_by_id.get(attr_id) if isinstance(attr_id, str) else None
                if (
                    target is None
                    or id(target) in consumed_ids
                    or not _redemption_matches_decrease(
                        target,
                        observed_on=item.get("observed_on"),
                        decrease_points=-delta,
                        require_wallet_endpoints=False,
                    )
                ):
                    return True
                consumed_ids.add(id(target))
            elif item.get("attribution") == "expiry":
                attr_exp_id = item.get("attributed_expiry_id")
                exp_target = valid_expiries_by_id.get(attr_exp_id) if isinstance(attr_exp_id, str) else None
                if (
                    exp_target is None
                    or id(exp_target) in consumed_expiry_ids
                    or exp_target.get("expired_points") != -delta
                ):
                    return True
                try:
                    if _parse_date(item.get("observed_on")) < _parse_date(exp_target.get("expired_on")):
                        return True
                except (TypeError, ValueError):
                    return True
                consumed_expiry_ids.add(id(exp_target))

        for item in adjustments:
            if not isinstance(item, dict):
                return True
            delta = item.get("delta_points")
            if type(delta) is not int or delta >= 0:
                continue
            if (
                item.get("attribution", "unknown") == "unknown"
                and item.get("settlement_status") == "BALANCE_RECONCILED"
            ):
                continue
            try:
                obs_on = _parse_date(item.get("observed_on"))
            except (TypeError, ValueError):
                return True
            if cutoff is not None and obs_on > cutoff:
                continue
            if item.get("attribution") in ("redemption", "expiry"):
                continue
            match = next(
                (
                    r for r in valid_redemptions
                    if id(r) not in consumed_ids
                    and _redemption_matches_decrease(
                        r,
                        observed_on=obs_on,
                        decrease_points=-delta,
                        require_wallet_endpoints=False,
                    )
                ),
                None,
            )
            if match is None:
                return True
            consumed_ids.add(id(match))

    last_decrease = account_state.get("last_balance_decrease")
    if (
        isinstance(last_decrease, dict)
        and last_decrease.get("balance_movement_reconciled") is not True
    ):
        try:
            decrease_points = int(last_decrease.get("decrease_points", 0))
            detected_raw = str(last_decrease.get("detected_at", ""))[:10]
            detected_on = _parse_date(detected_raw) if detected_raw else None
        except (TypeError, ValueError):
            return True
        if decrease_points > 0:
            if detected_on is None:
                return True
            if cutoff is None or detected_on <= cutoff:
                attr_id = last_decrease.get("attributed_redemption_id")
                attr_exp_id = last_decrease.get("attributed_expiry_id")
                if isinstance(attr_id, str) and attr_id in valid_by_id:
                    matched = _redemption_matches_decrease(
                        valid_by_id[attr_id],
                        observed_on=detected_on,
                        decrease_points=decrease_points,
                        from_points=last_decrease.get("from_points"),
                        to_points=last_decrease.get("to_points"),
                        require_wallet_endpoints=True,
                    )
                    if not matched:
                        return True
                elif isinstance(attr_exp_id, str) and attr_exp_id in valid_expiries_by_id:
                    exp_row = valid_expiries_by_id[attr_exp_id]
                    try:
                        exp_date = _parse_date(exp_row.get("expired_on"))
                    except (TypeError, ValueError):
                        return True
                    if (
                        detected_on < exp_date
                        or exp_row.get("expired_points") != decrease_points
                        or last_decrease.get("from_points") != exp_row.get("balance_before")
                        or last_decrease.get("to_points") != exp_row.get("balance_after")
                    ):
                        return True
                else:
                    matched_any = any(
                        _redemption_matches_decrease(
                            r,
                            observed_on=detected_on,
                            decrease_points=decrease_points,
                            from_points=last_decrease.get("from_points"),
                            to_points=last_decrease.get("to_points"),
                            require_wallet_endpoints=True,
                        )
                        for r in valid_redemptions
                    )
                    if not matched_any:
                        return True

    return False


def verified_earning_rate_from_ledger(
    account_state: dict[str, Any],
    *,
    today: str | date,
    min_elapsed_days: int = 28,
    window_days: int = 35,
) -> float | None:
    """Compute net weekly earning pace strictly from verified Daily Fire credit events."""
    ledger = account_state.get(LEDGER_KEY)
    if not isinstance(ledger, dict):
        return None
    validated = _validated_events(ledger)
    if not validated:
        return None
    day = _parse_date(today)
    cutoff = day - timedelta(days=window_days)
    in_window = [
        (event_date, event)
        for event_date, event in validated
        if cutoff <= event_date <= day
    ]
    if len(in_window) < 2:
        return None
    first_date = in_window[0][0]
    last_date = in_window[-1][0]
    elapsed_days = (last_date - first_date).days
    if elapsed_days < min_elapsed_days:
        return None
    net_gain = sum(
        int(event["points"])
        for event_date, event in in_window[1:]
        if event_date > first_date
    )
    if net_gain <= 0:
        return None
    return round(net_gain * 7.0 / elapsed_days, 1)
