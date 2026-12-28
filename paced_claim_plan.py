"""Today's claim decision from the weekly pace plan - one rule, two callers.

The browser child and the plain-HTTP claim must never disagree about whether
today is a claim day. Until 2026-12-28 they did: the browser honoured the plan
(6 days one week, 7 the next, a planned pause when the cadence allows it) and
the HTTPS claim ignored it and simply claimed every enabled account every day.
The plan then read 6/7 in the Telegram report while the wallet was earning 7/7.

The decision lives here rather than in ``multi_account_manager`` so the HTTPS
path can use it without importing the browser, Playwright, or Pillow. The body
is a verbatim move of ``multi_account_manager.adaptive_daily_claim_decision``;
that function now delegates here, so there is exactly one implementation.

Nothing in this module touches the network, the clock, or the state file.
"""

from __future__ import annotations

import os
from datetime import date, timedelta
from typing import Any

import adaptive_streak_planner as adaptive_planner
import streak_memory

DEFAULT_TARGET_POINTS = 5000


def state_date(value: Any) -> date | None:
    """Parse the date part of a stored ISO label, or None when it is unusable."""
    try:
        return date.fromisoformat(str(value)[:10]) if value else None
    except (TypeError, ValueError):
        return None


def account_state_int(account_state: dict[str, Any], key: str) -> int | None:
    """Return a stored integer exactly, never a coerced string."""
    value = account_state.get(key)
    return value if type(value) is int else None


def target_points_from_env() -> int:
    """The owner's annual target, overridable per run the way the manager does it."""
    try:
        value = int(str(os.getenv("TARGET_POINTS", DEFAULT_TARGET_POINTS)).strip())
    except (TypeError, ValueError):
        return DEFAULT_TARGET_POINTS
    return value if value > 0 else DEFAULT_TARGET_POINTS


def should_force_seventh_day_claim(account_state: dict[str, Any], today: date) -> bool:
    """Return true only when the last verified Xiaomi observation proves day seven is due.

    A same-day API observation of streak 6 + hasSignedToday false is direct
    evidence. A previous-day observation of streak 6 + hasSignedToday true
    means today's next consecutive claim is day seven. Older/ambiguous data
    is never guessed; a read-only diagnostic refreshes it first.
    """
    observed_on = state_date(
        account_state.get("xiaomi_streak_observed_at")
        or account_state.get("xiaomi_streak_observed_date")
    )
    signed = account_state.get("xiaomi_has_signed_today")
    if observed_on == today:
        try:
            streak = int(account_state.get("xiaomi_streak_days"))
        except (TypeError, ValueError):
            return False
        return streak == 6 and signed is False

    commitment = state_date(account_state.get("xiaomi_seventh_day_commitment_date"))
    if commitment == today:
        try:
            streak = int(account_state.get("xiaomi_streak_days"))
        except (TypeError, ValueError):
            streak = None
        if streak == 6:
            return True

    if observed_on == today - timedelta(days=1):
        try:
            streak = int(account_state.get("xiaomi_streak_days"))
        except (TypeError, ValueError):
            streak = None
        if streak == 6 and signed is True:
            return True

    effective = streak_memory.resolve_effective_streak_state(account_state, today)
    return bool(
        effective.get("source") == "reconstructed_history"
        and effective.get("status") == "KNOWN"
        and effective.get("streak_days") == 6
        and effective.get("signed_today") is None
    )


def adaptive_daily_claim_decision(
    account_state: dict[str, Any],
    today: date,
    target_points: int | None = None,
) -> tuple[bool, str, int | None]:
    """Return today's scheduled click decision `(claim_today, reason, claims_per_week)`."""
    if not isinstance(account_state, dict):
        account_state = {}

    if account_state.get("streak_reconciliation_status") == "NEEDS_REVIEW":
        return False, "STREAK_RECONCILIATION_NEEDS_REVIEW_HOLD", None

    target = target_points if type(target_points) is int and target_points > 0 else target_points_from_env()
    try:
        current_balance = max(0, int(account_state.get("last_known_points") or 0))
    except (TypeError, ValueError):
        current_balance = 0

    observed_on = state_date(account_state.get("xiaomi_streak_observed_at"))
    if observed_on == today and account_state.get("xiaomi_has_signed_today") is True:
        return False, "XIAOMI_ALREADY_SIGNED_TODAY", None

    live_says_unsigned_today = (
        observed_on == today
        and account_state.get("xiaomi_streak_source") == "rewardcenter_api"
        and account_state.get("xiaomi_has_signed_today") is False
    )
    if not live_says_unsigned_today and streak_memory.is_day_claimed(account_state, today):
        return False, "XIAOMI_ALREADY_SIGNED_TODAY", None

    if should_force_seventh_day_claim(account_state, today):
        return True, "PROTECT_SEVENTH_DAY_BONUS", adaptive_planner.MAX_CLAIMS_PER_WEEK

    effective_streak = streak_memory.resolve_effective_streak_state(account_state, today)
    if observed_on != today and effective_streak.get("status") == "CONFLICT":
        return False, "STREAK_HISTORY_CONFLICT_HOLD", None

    wp = account_state.get("weekly_pace")
    wp = wp if isinstance(wp, dict) else {}
    cadence = wp.get("target_claims_per_week")
    if type(cadence) is not int or not (
        adaptive_planner.MIN_CLAIMS_PER_WEEK <= cadence <= adaptive_planner.MAX_CLAIMS_PER_WEEK
    ):
        cadence = adaptive_planner.DEFAULT_CLAIMS_PER_WEEK

    if current_balance >= target and cadence == adaptive_planner.MAX_CLAIMS_PER_WEEK:
        return True, "MAINTAIN_DAILY_FIRE_STREAK_AT_OR_ABOVE_TARGET", cadence

    period_start = state_date(wp.get("period_start_date")) or today
    period_end = period_start + timedelta(days=adaptive_planner.WEEKLY_CYCLE_DAYS - 1)
    planned_dates = wp.get("planned_claim_dates")
    if not isinstance(planned_dates, list) or not planned_dates:
        planned_dates = adaptive_planner.scheduled_claim_dates_for_period(
            period_start, cadence, period_days=adaptive_planner.WEEKLY_CYCLE_DAYS
        )

    actual_count = adaptive_planner.count_verified_claim_days(
        account_state, period_start, period_end
    )
    needed = max(0, cadence - actual_count)
    if cadence < adaptive_planner.MAX_CLAIMS_PER_WEEK and needed == 0:
        return False, "WEEKLY_PACE_CADENCE_SATISFIED", cadence

    today_key = today.isoformat()
    future_planned = [str(value) for value in planned_dates if str(value) >= today_key]
    scheduled_today = (
        cadence == adaptive_planner.MAX_CLAIMS_PER_WEEK
        or today_key in future_planned
        or len(future_planned) < needed
    )

    observed_streak = account_state_int(account_state, "xiaomi_streak_days")
    streak_observation_date = state_date(
        account_state.get("xiaomi_streak_observed_at")
        or account_state.get("xiaomi_streak_observed_date")
    )
    streak_is_fresh = (
        streak_observation_date == today
        or streak_observation_date == today - timedelta(days=1)
    )
    streak_five_is_continuous = (
        streak_is_fresh
        and observed_streak == 5
        and (
            (
                streak_observation_date == today
                and account_state.get("xiaomi_has_signed_today") is False
            )
            or (
                streak_observation_date == today - timedelta(days=1)
                and account_state.get("xiaomi_has_signed_today") is True
            )
        )
    )
    if (
        streak_observation_date != today
        and effective_streak.get("source") == "reconstructed_history"
        and effective_streak.get("status") == "KNOWN"
    ):
        reconstructed_days = effective_streak.get("streak_days")
        if reconstructed_days == 5 and effective_streak.get("signed_today") is None:
            streak_five_is_continuous = True
        elif type(reconstructed_days) is int and reconstructed_days < 5:
            streak_five_is_continuous = False

    if scheduled_today:
        if streak_five_is_continuous and cadence < adaptive_planner.MAX_CLAIMS_PER_WEEK:
            return False, "BREAK_STREAK_BEFORE_UNPLANNED_SEVENTH_DAY_BONUS", cadence
        if streak_five_is_continuous:
            return True, "SIXTH_DAY_CLAIM_COMMIT_TO_SEVENTH_DAY", cadence
        if current_balance >= target and cadence == adaptive_planner.MAX_CLAIMS_PER_WEEK:
            return True, "MAINTAIN_DAILY_FIRE_STREAK_AT_OR_ABOVE_TARGET", cadence
        if cadence == adaptive_planner.MAX_CLAIMS_PER_WEEK:
            return True, "WEEKLY_PACE_DAILY_CLAIM", cadence
        return True, "FOLLOW_WEEKLY_PACE_CADENCE", cadence

    reason = "PLANNED_SLOW_PACE_PAUSE" if streak_five_is_continuous else "WAIT_FOR_WEEKLY_PACE_CADENCE"
    return False, reason, cadence
