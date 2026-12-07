"""Conservative per-account Mi Points annual-credit and expiry observation ledger.

This module records only observed balance deltas from verified Daily Fire claims.
It deliberately does not infer purchase credits, manual claims, redemption order,
or expiry from a balance snapshot. Unknown movements force reconciliation and
keep the annual-cap budget closed.
"""
from __future__ import annotations

import copy
from datetime import date, datetime, timedelta, timezone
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
            "events": [],
            "uncredited_checkins": [],
            "balance_adjustments": [],
            "redemptions": [],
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
    if adjustments_invalid or years_invalid or redemptions_invalid:
        ledger["point_lots_reconciled"] = False
        ledger["point_lot_reconciliation_reason"] = (
            "Ledger adjustment or calendar-year history is malformed; reconcile from Xiaomi records."
        )

    return ledger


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
    return {"recorded": True, "event": event}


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
) -> None:
    """Keep unknown balance movements visible and require manual reconciliation."""
    delta = int(delta_points)
    if delta == 0:
        return
    day = _parse_date(observed_on)
    ledger = ensure_account_ledger(account_state, day)
    ledger["balance_adjustments"].append({
        "observed_on": day.isoformat(),
        "delta_points": delta,
        "reason": str(reason)[:160],
        "attribution": "unknown",
    })
    ledger["point_lots_reconciled"] = False
    ledger["point_lot_reconciliation_reason"] = (
        "Unattributed balance movement changed the remaining point-lot inventory."
    )

    year_state = ledger["calendar_years"][str(day.year)]
    if delta > 0:
        year_state["reconciliation_required"] = True
        year_state.setdefault("reconciliation_reasons", []).append(
            "unattributed_positive_balance_movement"
        )
    else:
        ledger["point_lots_reconciled"] = False
        ledger["point_lot_reconciliation_reason"] = (
            "Balance decreased; redemption, expiry, and adjustment cannot be distinguished."
        )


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
    if year < 2000 or not 0 <= value <= ANNUAL_ACCUMULATION_CAP:
        raise ValueError("Annual baseline must be between 0 and 5,000 points.")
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
            or not 0 <= previous_baseline_raw <= ANNUAL_ACCUMULATION_CAP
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
        minimum_baseline = previous_baseline + newly_observed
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
        minimum_baseline = observed_events_total

    if value < minimum_baseline:
        raise ValueError(
            "Annual baseline cannot be lower than previously reconciled credits plus verified Daily Fire events through the new date."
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
            if day < adjusted_on <= lots_as_of and delta > 0:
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
    ledger["calendar_years"][str(year)].update({
        "baseline_credited_points": value,
        "baseline_included_event_ids": included_event_ids,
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
    """Project only reconciled point lots that remain valid beyond the requested date."""
    day = _parse_date(as_of)
    ledger = account_state.get(LEDGER_KEY)
    if not isinstance(ledger, dict) or ledger.get("point_lots_reconciled") is not True:
        return {"verified": False, "status": "POINT_LOTS_UNRECONCILED"}

    lots = ledger.get("verified_point_lots")
    current_balance = account_state.get("last_known_points")
    if not isinstance(lots, list) or type(current_balance) is not int:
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
        "status": "VERIFIED_LOT_PROJECTION",
        "as_of": day.isoformat(),
        "projected_valid_points": valid_points,
        "points_expired_by_date": expiring_points,
        "estimate_based_lot_count": estimated_lot_count,
        "exact_expiry_lot_count": exact_lot_count,
        "expiry_confidence": (
            "MIXED_EXACT_AND_ESTIMATED"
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

    year_state = ledger.get("calendar_years", {}).get(str(day.year))
    if not isinstance(year_state, dict) or year_state.get("baseline_verified") is not True:
        return {"allowed": False, "status": "ANNUAL_BASELINE_UNVERIFIED"}

    if year_state.get("reconciliation_required", True):
        return {"allowed": False, "status": "ANNUAL_CREDIT_RECONCILIATION_REQUIRED"}

    if ledger.get("point_lots_reconciled") is not True:
        return {"allowed": False, "status": "POINT_LOTS_UNRECONCILED"}

    lots = ledger.get("verified_point_lots")
    if not isinstance(lots, list):
        return {"allowed": False, "status": "POINT_LOTS_UNRECONCILED"}
    try:
        current_balance = account_state.get("last_known_points")
        if type(current_balance) is not int or not 0 <= current_balance <= 5000:
            return {"allowed": False, "status": "WALLET_BALANCE_OUT_OF_RANGE"}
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
    if lot_balance != current_balance:
        return {"allowed": False, "status": "POINT_LOTS_UNRECONCILED"}
    if expired_lots:
        return {
            "allowed": False,
            "status": "POINT_LOT_EXPIRY_RECONCILIATION_REQUIRED",
            "expired_lot_count": len(expired_lots),
            "expired_lot_points": sum(int(item["remaining_points"]) for item in expired_lots),
        }

    baseline = year_state.get("baseline_credited_points")
    if type(baseline) is not int or not 0 <= baseline <= ANNUAL_ACCUMULATION_CAP:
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

    # A future-dated event in the current calendar year is an integrity error,
    # not a credit that can safely be ignored for today's budget.
    for event in ledger.get("events", []):
        if _parse_date(event.get("credited_on")).year == day.year:
            if _parse_date(event.get("credited_on")) > day:
                return {"allowed": False, "status": "ANNUAL_EVENT_LEDGER_INVALID"}

    used = baseline + tracked
    if used > ANNUAL_ACCUMULATION_CAP:
        return {
            "allowed": False,
            "status": "ANNUAL_CAP_ALREADY_EXCEEDED",
            "calendar_year": day.year,
            "total_accounted_for": used,
            "remaining_annual_headroom": ANNUAL_ACCUMULATION_CAP - used,
        }
    remaining = ANNUAL_ACCUMULATION_CAP - used
    needed = required_credit_points
    allowed = remaining >= needed
    return {
        "allowed": allowed,
        "status": "CAP_HEADROOM_AVAILABLE" if allowed else "ANNUAL_CAP_HEADROOM_INSUFFICIENT",
        "calendar_year": day.year,
        "baseline_credited_points": baseline,
        "tracked_credited_points": tracked,
        "total_accounted_for": used,
        "remaining_annual_headroom": remaining,
        "required_credit_points": needed,
    }


def record_redemption_transaction(
    account_state: dict[str, Any],
    *,
    redeemed_on: str | date,
    redeemed_points: int,
    balance_before: int,
    balance_after: int,
    source: str,
    transaction_id: str | None = None,
    redeemed_at: str | datetime | None = None,
    same_day_order: str | None = None,
    verified_post_redemption_lots: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Record an owner-verified partial or full redemption atomically.

    Every input and supplied point lot is fully validated before mutating
    ``account_state``. On any validation error or conflicting duplicate ID, the
    original ``account_state`` remains completely unchanged.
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
        if not isinstance(verified_post_redemption_lots, list):
            raise ValueError("verified_post_redemption_lots must be a list.")
        normalized_lots = []
        for item in verified_post_redemption_lots:
            if not isinstance(item, dict):
                raise ValueError("Each point lot must be an object.")
            credited_on = _parse_date(item.get("credited_on"))
            raw_remaining = item.get("remaining_points")
            if type(raw_remaining) is not int or raw_remaining <= 0:
                raise ValueError(
                    "Post-redemption point lots require positive integer remaining_points."
                )
            if credited_on > day:
                raise ValueError(
                    "Post-redemption point lot credited_on cannot be after redeemed_on."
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
            if expiry_date <= day:
                raise ValueError("Post-redemption point lots must not already be expired.")
            normalized_lots.append({
                "credited_on": credited_on.isoformat(),
                "remaining_points": raw_remaining,
                "estimated_expires_on": expiry_date.isoformat(),
                "expiry_date_is_estimate": expiry_is_estimate,
                "source": str(item.get("source") or source_text)[:240],
            })
        if sum(item["remaining_points"] for item in normalized_lots) != balance_after:
            raise ValueError(
                "Remaining post-redemption point lots must sum exactly to balance_after."
            )

    entry: dict[str, Any] = {
        "transaction_id": tx_id,
        "redeemed_on": day.isoformat(),
        "redeemed_points": redeemed_points,
        "balance_before": balance_before,
        "balance_after": balance_after,
        "source": source_text[:240],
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
        if type(item) is not dict:
            return None
        try:
            redeemed_on = _parse_date(item.get("redeemed_on"))
            redeemed_points = item.get("redeemed_points")
            balance_before = item.get("balance_before")
            balance_after = item.get("balance_after")
        except (TypeError, ValueError):
            return None
        if (
            type(redeemed_points) is not int
            or redeemed_points <= 0
            or type(balance_before) is not int
            or type(balance_after) is not int
            or balance_before - balance_after != redeemed_points
            or balance_after < 0
        ):
            return None
        if cutoff is not None and redeemed_on > cutoff:
            continue
        valid_redemptions.append((redeemed_on, idx, item))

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

    return {
        "transaction_id": latest.get("transaction_id"),
        "redeemed_on": latest_date.isoformat(),
        "redeemed_points": int(latest["redeemed_points"]),
        "balance_before": balance_before,
        "balance_after": balance_after,
        "source": latest.get("source"),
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
                if type(item) is not dict:
                    return True
                try:
                    rd_date = _parse_date(item.get("redeemed_on"))
                except (TypeError, ValueError):
                    return True
                rd_pts = item.get("redeemed_points")
                b_before = item.get("balance_before")
                b_after = item.get("balance_after")
                tx_id = item.get("transaction_id")
                if (
                    type(rd_pts) is not int
                    or rd_pts <= 0
                    or type(b_before) is not int
                    or type(b_after) is not int
                    or b_before - b_after != rd_pts
                    or b_after < 0
                ):
                    return True
                if cutoff is not None and rd_date > cutoff:
                    continue
                valid_redemptions.append(item)
                if isinstance(tx_id, str) and tx_id.strip():
                    valid_by_id[tx_id.strip()] = item

    # Each negative balance_adjustment must match one distinct recorded redemption.
    consumed_ids: set[int] = set()
    if isinstance(ledger, dict):
        adjustments = ledger.get("balance_adjustments", [])
        if not isinstance(adjustments, list):
            return True
        # First validate explicitly attributed items and reserve their redemptions 1-to-1.
        for item in adjustments:
            if not isinstance(item, dict):
                return True
            delta = item.get("delta_points")
            if type(delta) is not int or delta >= 0:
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

        for item in adjustments:
            if not isinstance(item, dict):
                return True
            delta = item.get("delta_points")
            if type(delta) is not int or delta >= 0:
                continue
            try:
                obs_on = _parse_date(item.get("observed_on"))
            except (TypeError, ValueError):
                return True
            if cutoff is not None and obs_on > cutoff:
                continue
            if item.get("attribution") == "redemption":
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
    if isinstance(last_decrease, dict):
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
