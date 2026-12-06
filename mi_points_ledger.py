"""Conservative per-account Mi Points annual-credit and expiry observation ledger.

This module records only observed balance deltas from verified Daily Fire claims.
It deliberately does not infer purchase credits, manual claims, redemption order,
or expiry from a balance snapshot. Unknown movements force reconciliation and
keep the annual-cap budget closed.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

LEDGER_KEY = "mi_points_ledger"
LEDGER_SCHEMA_VERSION = 1
ANNUAL_ACCUMULATION_CAP = 5000
MAX_DAILY_FIRE_CREDIT = 110
VERIFIED_CLAIM_RESULTS = {
    "DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
    "DAILY_CLAIM_UI_CONFIRMED",
}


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
    if adjustments_invalid or years_invalid:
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
) -> dict[str, Any]:
    """Record credit only when live streak evidence and wallet delta agree."""
    day = _parse_date(credited_on)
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
