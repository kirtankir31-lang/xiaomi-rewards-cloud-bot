"""Independent weekly earning-pace feedback controller and live claim safety helpers (Layer 2).

Replaces discrete point-tier DP allocations and multi-account fleet optimization
with per-account feedback pacing driven strictly by each account's own verified
wallet balance, verified earning history, and Layer 1 fixed-rotation schedule.

Shared 8th-day fleet review cycle runs in Asia/Kolkata (IST):
    Days 1..7 -> complete seven-day observation window
    Day 8     -> review all nine accounts once, apply conservative +/-1 cadence step,
                 queue one consolidated ``NINE-ACCOUNT WEEKLY PACE REVIEW`` report,
                 and open Day 8 as Day 1 of the next 7-day observation window.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from html import escape as html_escape
from typing import Any, Callable

import fixed_rotation
import mi_points_ledger
import streak_memory

PLANNER_VERSION = 4
WEEKLY_CYCLE_DAYS = 7
MIN_CLAIMS_PER_WEEK = 1
MAX_CLAIMS_PER_WEEK = 7
INITIAL_CLAIMS_PER_WEEK = 7
DEFAULT_CLAIMS_PER_WEEK = INITIAL_CLAIMS_PER_WEEK
PACE_OBSERVATION_WINDOW_DAYS = WEEKLY_CYCLE_DAYS
STALE_BALANCE_MAX_DAYS = 7
AHEAD_RATE_MULTIPLIER = 1.15

PACE_STATUSES = (
    "TARGET_REACHED",
    "AHEAD",
    "ON_TRACK",
    "BEHIND",
    "AT_RISK",
    "UNMEASURED",
    "STALE_DATA",
    "BLOCKED",
)

# Evenly spaced day offsets inside a 7-day cycle (0..6) per weekly claim cadence.
# Slow cadences (<7) spread rest days so streaks pause naturally without risking
# an unplanned consecutive Day 6 -> Day 7 commitment; live Xiaomi status checks
# still inspect real streak state before acting.
_CADENCE_OFFSETS: dict[int, tuple[int, ...]] = {
    1: (3,),
    2: (1, 5),
    3: (0, 3, 6),
    4: (0, 2, 4, 6),
    5: (0, 1, 3, 4, 6),
    6: (0, 1, 2, 4, 5, 6),
    7: (0, 1, 2, 3, 4, 5, 6),
}


@dataclass(frozen=True)
class AccountDayPlan:
    claim_today: bool
    reason: str
    target_claims_per_week: int
    streak_safe: bool = True


def _parse_iso_date(value: Any) -> date | None:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if not isinstance(value, str) or len(value.strip()) < 10:
        return None
    try:
        return date.fromisoformat(value.strip()[:10])
    except ValueError:
        return None


def validate_claims_per_week(claims_per_week: int) -> int:
    """Validate that weekly claim cadence is an integer from 1 through 7."""
    if type(claims_per_week) is not int or not (
        MIN_CLAIMS_PER_WEEK <= claims_per_week <= MAX_CLAIMS_PER_WEEK
    ):
        raise ValueError(
            f"claims_per_week must be an integer in {MIN_CLAIMS_PER_WEEK}..{MAX_CLAIMS_PER_WEEK}, "
            f"got {claims_per_week!r}"
        )
    return claims_per_week


def cadence_offsets_for_week(claims_per_week: int) -> tuple[int, ...]:
    """Return deterministic day offsets inside a 7-day cycle for ``claims_per_week``."""
    return _CADENCE_OFFSETS[validate_claims_per_week(claims_per_week)]


def scheduled_claim_dates_for_period(
    period_start: date,
    claims_per_week: int,
    *,
    period_days: int = WEEKLY_CYCLE_DAYS,
) -> list[str]:
    """Return sorted ISO claim dates inside ``[period_start .. period_start + period_days - 1]``."""
    if not isinstance(period_start, date):
        raise ValueError(f"period_start must be a date, got {period_start!r}")
    if type(period_days) is not int or period_days < 1:
        raise ValueError(f"period_days must be >= 1, got {period_days!r}")
    offsets = cadence_offsets_for_week(claims_per_week)
    return [
        (period_start + timedelta(days=offset)).isoformat()
        for offset in offsets
        if offset < period_days
    ]


def plan_account_day(
    *,
    today: date,
    streak: int,
    has_signed_today: bool,
    target_claims_per_week: int = DEFAULT_CLAIMS_PER_WEEK,
    balance: int = 0,
    target: int = fixed_rotation.TARGET_POINTS,
    period_start: date | None = None,
    planned_claim_today: bool | None = None,
) -> AccountDayPlan:
    """Evaluate today's check-in safety and weekly-cadence decision without invented credit assumptions."""
    cadence = validate_claims_per_week(target_claims_per_week)
    if has_signed_today:
        return AccountDayPlan(False, "XIAOMI_ALREADY_SIGNED_TODAY", cadence)
    if streak == 6:
        return AccountDayPlan(True, "PROTECT_SEVENTH_DAY_BONUS", cadence)

    if planned_claim_today is None:
        if cadence == MAX_CLAIMS_PER_WEEK:
            planned_claim_today = True
        elif period_start is not None:
            day_offset = (today - period_start).days % WEEKLY_CYCLE_DAYS
            planned_claim_today = day_offset in cadence_offsets_for_week(cadence)
        else:
            planned_claim_today = False

    if cadence < MAX_CLAIMS_PER_WEEK and not planned_claim_today:
        reason = (
            "PLANNED_SLOW_PACE_PAUSE" if streak == 5 else "WAIT_FOR_WEEKLY_PACE_CADENCE"
        )
        return AccountDayPlan(False, reason, cadence)

    if streak == 5:
        if cadence == MAX_CLAIMS_PER_WEEK:
            return AccountDayPlan(True, "SIXTH_DAY_CLAIM_COMMIT_TO_SEVENTH_DAY", cadence)
        return AccountDayPlan(
            False, "BREAK_STREAK_BEFORE_UNPLANNED_SEVENTH_DAY_BONUS", cadence
        )

    if balance >= target and cadence == MAX_CLAIMS_PER_WEEK:
        return AccountDayPlan(True, "MAINTAIN_DAILY_FIRE_STREAK_AT_OR_ABOVE_TARGET", cadence)

    if cadence == MAX_CLAIMS_PER_WEEK:
        return AccountDayPlan(True, "WEEKLY_PACE_DAILY_CLAIM", cadence)
    return AccountDayPlan(True, "FOLLOW_WEEKLY_PACE_CADENCE", cadence)


def required_weekly_rate(
    remaining_points: int | None,
    start_date: date,
    horizon_date: date,
) -> tuple[float | None, int]:
    """Compute inclusive weekly earning pace needed from ``start_date`` through ``horizon_date``.

    Clamps remaining days at zero and returns ``(None, 0)`` when overdue with
    positive remaining points, avoiding division by zero or negative rates.
    """
    raw_days = (horizon_date - start_date).days + 1
    days_remaining = max(0, raw_days)
    if remaining_points is None:
        return None, days_remaining
    needed = max(0, int(remaining_points))
    if needed == 0:
        return 0.0, days_remaining
    if days_remaining <= 0:
        return None, 0
    return round(needed * 7.0 / days_remaining, 1), days_remaining


def count_verified_claim_days(
    account_state: dict[str, Any],
    start_date: date,
    end_date: date,
) -> int:
    """Count distinct verified claim calendar dates in ``[start_date .. end_date]`` for one account."""
    if end_date < start_date or not isinstance(account_state, dict):
        return 0
    start_iso = start_date.isoformat()
    end_iso = end_date.isoformat()
    claimed: set[str] = set()

    signed_dates = account_state.get("xiaomi_signed_dates")
    if isinstance(signed_dates, list):
        for value in signed_dates:
            day_str = str(value)[:10]
            if start_iso <= day_str <= end_iso:
                claimed.add(day_str)

    streak_mem = account_state.get(streak_memory.STREAK_MEMORY_KEY)
    if isinstance(streak_mem, dict) and not streak_mem.get("conflict_active"):
        daily_records = streak_mem.get("daily_records")
        if isinstance(daily_records, dict):
            for day_iso, rec in daily_records.items():
                if (
                    isinstance(day_iso, str)
                    and start_iso <= day_iso <= end_iso
                    and isinstance(rec, dict)
                    and rec.get("status") == "claimed"
                ):
                    claimed.add(day_iso)

    return len(claimed)


def verified_earned_points_in_window(
    account_state: dict[str, Any],
    start_date: date,
    end_date: date,
) -> int | None:
    """Return fully validated Daily Fire credits in an inclusive date window.

    Missing or corrupt ledgers return None; a valid window with no verified
    credited events returns zero. Redemptions, expiries and adjustments are
    excluded by the ledger's event validator.
    """
    return mi_points_ledger.verified_daily_fire_points_in_window(
        account_state, start_date, end_date
    )


def ensure_weekly_pace_review(state: dict[str, Any], today: date) -> dict[str, Any]:
    """Initialize or normalize top-level ``weekly_pace_review`` anchored in Asia/Kolkata."""
    if not isinstance(state, dict):
        raise ValueError("state must be a dict")
    review = state.get("weekly_pace_review")
    if not isinstance(review, dict):
        review = {}
        state["weekly_pace_review"] = review

    period_start = _parse_iso_date(review.get("period_start_date"))
    if period_start is None:
        period_start = today
    expected_next = period_start + timedelta(days=WEEKLY_CYCLE_DAYS)
    next_review = _parse_iso_date(review.get("next_review_date"))
    if next_review is None or next_review != expected_next:
        next_review = expected_next

    review["cycle_version"] = 1
    review["cycle_days"] = WEEKLY_CYCLE_DAYS
    review["timezone"] = "Asia/Kolkata"
    review["period_start_date"] = period_start.isoformat()
    review["next_review_date"] = next_review.isoformat()
    review.setdefault("last_reviewed_on", None)
    review.setdefault("last_completed_period_id", None)
    review.setdefault("last_completed_period_start", None)
    review.setdefault("last_completed_period_end", None)
    review.setdefault("last_notification_period_id", None)
    review.setdefault("last_notification_sent_at", None)
    review.setdefault("missed_review_catchup", False)
    if not isinstance(review.get("period_history"), list):
        review["period_history"] = []
    if review.get("pending_notification") is not None and not isinstance(
        review.get("pending_notification"), dict
    ):
        review["pending_notification"] = None
    return review


def is_eighth_day_review_due(review_state: dict[str, Any], today: date) -> bool:
    """Return True iff the active 7-day cycle has reached its 8th+ day and today is unreviewed."""
    next_review = _parse_iso_date(review_state.get("next_review_date"))
    if next_review is None:
        return False
    last_reviewed = _parse_iso_date(review_state.get("last_reviewed_on"))
    if last_reviewed == today:
        return False
    return today >= next_review


def _account_weekly_cadence_value(account_state: dict[str, Any]) -> int:
    wp = account_state.get("weekly_pace")
    if isinstance(wp, dict):
        raw = wp.get("target_claims_per_week")
        if type(raw) is int and MIN_CLAIMS_PER_WEEK <= raw <= MAX_CLAIMS_PER_WEEK:
            return raw
    return DEFAULT_CLAIMS_PER_WEEK


def _conservative_cadence_step(current: int, status: str) -> tuple[int, int, str, bool]:
    """Adjust weekly claim cadence conservatively while keeping daily activity at >=5,000.

    - ``TARGET_REACHED`` preserves daily activity (steps +1 up to 7, or holds 7).
    - Only verified below-target ``AHEAD`` (latest 7-day earnings exceed the required pace) steps -1.
    - ``BEHIND`` / ``AT_RISK`` step +1 up to 7, or explicitly report maximum cadence when already at 7.
    """
    if status == "TARGET_REACHED":
        if current < MAX_CLAIMS_PER_WEEK:
            new_val = min(MAX_CLAIMS_PER_WEEK, current + 1)
            rule = f"TARGET_REACHED: restore daily activity (+1 toward {MAX_CLAIMS_PER_WEEK} claims/week)"
        else:
            new_val = MAX_CLAIMS_PER_WEEK
            rule = f"TARGET_REACHED: preserve {MAX_CLAIMS_PER_WEEK} claims/week daily activity at or above target"
        return new_val, new_val - current, rule, False
    if status in {"BEHIND", "AT_RISK"}:
        if current >= MAX_CLAIMS_PER_WEEK:
            return (
                MAX_CLAIMS_PER_WEEK,
                0,
                f"{status}: already at maximum {MAX_CLAIMS_PER_WEEK} claims/week; cannot accelerate cadence further",
                True,
            )
        new_val = min(MAX_CLAIMS_PER_WEEK, current + 1)
        rule = f"{status}: step +1 claim/week up to {MAX_CLAIMS_PER_WEEK}"
        return new_val, new_val - current, rule, False
    if status == "AHEAD":
        new_val = max(MIN_CLAIMS_PER_WEEK, current - 1)
        rule = f"AHEAD: step -1 claim/week down to {MIN_CLAIMS_PER_WEEK} (verified 7-day pace surplus)"
        return new_val, new_val - current, rule, False
    return current, 0, f"{status}: hold {current} claims/week unchanged", False


def _resolve_account_target_window(
    account_id: int,
    today: date,
    latest_balance: int | None,
    target_points: int,
) -> dict[str, Any]:
    """Identify the active or upcoming Layer 1 responsibility window for one account.

    If this account holds ``PRIMARY`` or ``BACKUP`` in the current calendar
    month and has not yet reached ``target_points`` even after Day 14, keep the
    missed slot marked overdue rather than erasing it.
    """
    resp = fixed_rotation.next_responsibility_month(
        account_id, today, target_points=target_points
    )
    current_role = resp.get("current_month_role")
    target_met = latest_balance is not None and latest_balance >= target_points
    if current_role in {"PRIMARY", "BACKUP"} and not target_met:
        current_assignment = fixed_rotation.get_monthly_assignment(
            today.year, today.month, target_points=target_points
        )
        aim_date = date.fromisoformat(current_assignment["aim_date"])
        window_end = date.fromisoformat(current_assignment["window_end"])
        return {
            "responsibility_month": current_assignment["month"],
            "responsibility_role": current_role,
            "aim_date": aim_date,
            "window_end": window_end,
            "overdue_past_aim": today > aim_date,
            "overdue_past_deadline": today > window_end,
            "next_primary_month": resp["next_primary_month"],
            "next_backup_month": resp["next_backup_month"],
        }

    aim_date = date.fromisoformat(resp["aim_date"])
    window_end = date.fromisoformat(resp["window_end"])
    return {
        "responsibility_month": resp["responsibility_month"],
        "responsibility_role": resp["responsibility_role"],
        "aim_date": aim_date,
        "window_end": window_end,
        "overdue_past_aim": today > aim_date and not target_met,
        "overdue_past_deadline": today > window_end and not target_met,
        "next_primary_month": resp["next_primary_month"],
        "next_backup_month": resp["next_backup_month"],
    }


def assess_account_weekly_pace(
    *,
    account_id: int,
    account_state: dict[str, Any],
    state: dict[str, Any],
    today: date,
    period_start: date,
    obs_end: date,
    target_points: int,
    account_operational_fn: Callable[[int, dict[str, Any]], tuple[bool, list[str]]],
    account_balance_date_fn: Callable[[dict[str, Any]], date | None],
    account_rate_fn: Callable[[dict[str, Any], date], float | None],
    unattributed_drop_fn: Callable[[dict[str, Any], date], bool],
) -> dict[str, Any]:
    """Classify pace from this account's latest seven-day verified credit total.

    account_rate_fn remains in the signature for backwards-compatible callers;
    this controller intentionally does not use its legacy rolling-rate output.
    """
    label = fixed_rotation.account_display_name(account_id)
    operational_ok, operational_blockers = account_operational_fn(account_id, state)

    raw_balance = account_state.get("last_known_points")
    latest_balance = (
        raw_balance if type(raw_balance) is int and raw_balance >= 0 else None
    )
    observed_on = account_balance_date_fn(account_state)
    age_days = (today - observed_on).days if observed_on is not None else None
    stale_snapshot = (
        latest_balance is not None
        and (observed_on is None or age_days is None or age_days > STALE_BALANCE_MAX_DAYS or age_days < -1)
    )
    unattributed_drop = unattributed_drop_fn(account_state, today)

    window_info = _resolve_account_target_window(
        account_id, today, latest_balance, target_points
    )
    aim_date: date = window_info["aim_date"]
    window_end: date = window_info["window_end"]
    remaining_points = (
        max(0, target_points - latest_balance) if latest_balance is not None else None
    )
    req_aim, days_to_aim = required_weekly_rate(remaining_points, today, aim_date)
    req_deadline, days_to_deadline = required_weekly_rate(
        remaining_points, today, window_end
    )

    period_claim_days = count_verified_claim_days(account_state, period_start, obs_end)
    period_earned_points = verified_earned_points_in_window(
        account_state, period_start, obs_end
    )

    # Pace decisions use the most recent seven completed calendar days only.
    # Keep account_rate_fn in the public signature for older call sites, but do
    # not let the legacy 28-35-day estimator influence this weekly controller.
    pace_window_end = today - timedelta(days=1)
    pace_window_start = pace_window_end - timedelta(
        days=PACE_OBSERVATION_WINDOW_DAYS - 1
    )
    pace_window_earned_points = verified_earned_points_in_window(
        account_state, pace_window_start, pace_window_end
    )
    observed_rate = (
        float(pace_window_earned_points)
        if pace_window_earned_points is not None
        else None
    )

    current_cadence = _account_weekly_cadence_value(account_state)

    if not operational_ok:
        status = "BLOCKED"
        status_reason = (
            f"Operational blocker(s): {', '.join(operational_blockers)}."
        )
    elif stale_snapshot or unattributed_drop:
        status = "STALE_DATA"
        if unattributed_drop:
            status_reason = "Unreconciled balance decrease requires reconciliation."
        else:
            status_reason = (
                "Wallet balance snapshot has no recent verified observation date."
            )
    elif remaining_points is not None and remaining_points == 0:
        status = "TARGET_REACHED"
        status_reason = f"Verified wallet {latest_balance:,} meets {target_points:,} target."
    elif latest_balance is None or observed_rate is None:
        status = "UNMEASURED"
        if latest_balance is None:
            status_reason = "No verified wallet balance recorded yet."
        else:
            status_reason = (
                "Requires a valid verified Daily Fire credit ledger for the "
                "latest seven-day pace window before classifying pace."
            )
    elif window_info["overdue_past_deadline"] or req_deadline is None or observed_rate < req_deadline:
        status = "AT_RISK"
        if window_info["overdue_past_deadline"]:
            status_reason = (
                f"Missed Day-14 window ({window_end.isoformat()}) with "
                f"{remaining_points:,} pts remaining; in recovery."
            )
        else:
            status_reason = (
                f"Observed pace {observed_rate:.1f}/wk is below Day-14 deadline pace "
                f"{req_deadline:.1f}/wk."
            )
    elif window_info["overdue_past_aim"] or req_aim is None or observed_rate < req_aim:
        status = "BEHIND"
        if window_info["overdue_past_aim"]:
            status_reason = (
                f"Past Day-7 aim ({aim_date.isoformat()}) while still within Day-14 "
                f"window ({remaining_points:,} pts left; deadline pace {req_deadline:.1f}/wk)."
            )
        else:
            status_reason = (
                f"Observed pace {observed_rate:.1f}/wk trails Day-7 aim pace "
                f"{req_aim:.1f}/wk (still covers Day-14 pace {req_deadline:.1f}/wk)."
            )
    elif observed_rate >= round(req_aim * AHEAD_RATE_MULTIPLIER, 1):
        status = "AHEAD"
        status_reason = (
            f"Observed pace {observed_rate:.1f}/wk comfortably exceeds Day-7 aim pace "
            f"{req_aim:.1f}/wk."
        )
    else:
        status = "ON_TRACK"
        status_reason = (
            f"Observed pace {observed_rate:.1f}/wk meets Day-7 aim pace {req_aim:.1f}/wk."
        )

    recommended_cadence, cadence_delta, adjustment_rule, at_maximum_cadence = (
        _conservative_cadence_step(current_cadence, status)
    )

    return {
        "account_id": account_id,
        "label": label,
        "status": status,
        "status_reason": status_reason,
        "operational_usable": operational_ok,
        "operational_blockers": operational_blockers,
        "latest_balance": latest_balance,
        "balance_observed_on": observed_on.isoformat() if observed_on else None,
        "stale_snapshot": stale_snapshot,
        "unattributed_decrease": unattributed_drop,
        "target_points": target_points,
        "remaining_points": remaining_points,
        "responsibility_month": window_info["responsibility_month"],
        "responsibility_role": window_info["responsibility_role"],
        "aim_date": aim_date.isoformat(),
        "window_end": window_end.isoformat(),
        "overdue_past_aim": window_info["overdue_past_aim"],
        "overdue_past_deadline": window_info["overdue_past_deadline"],
        "next_primary_month": window_info["next_primary_month"],
        "next_backup_month": window_info["next_backup_month"],
        "days_to_aim": days_to_aim,
        "days_to_window_end": days_to_deadline,
        "required_weekly_rate_to_aim": req_aim,
        "required_weekly_rate_to_deadline": req_deadline,
        "observed_weekly_rate_points": observed_rate,
        "period_start_date": period_start.isoformat(),
        "period_end_date": obs_end.isoformat(),
        "period_claim_days": period_claim_days,
        "period_verified_earned_points": period_earned_points,
        "pace_window_start_date": pace_window_start.isoformat(),
        "pace_window_end_date": pace_window_end.isoformat(),
        "pace_window_verified_earned_points": pace_window_earned_points,
        "current_claims_per_week": current_cadence,
        "recommended_claims_per_week": recommended_cadence,
        "cadence_adjustment": cadence_delta,
        "adjustment_rule": adjustment_rule,
        "at_maximum_cadence": at_maximum_cadence,
    }


def _fmt_rate(value: float | None) -> str:
    return f"{value:.1f}/wk" if value is not None else "n/a"


def format_weekly_pace_review_report(
    review_record: dict[str, Any],
    *,
    current_slot_execution: dict[str, Any] | None = None,
) -> str:
    """Format a clear, phone-readable nine-account Telegram pace review."""
    def safe(value: Any, fallback: str = "Not available") -> str:
        if value is None or value == "":
            return fallback
        return html_escape(str(value), quote=False)

    def display_date(value: Any) -> str:
        parsed = _parse_iso_date(value)
        return parsed.strftime("%d %b %Y") if parsed is not None else safe(value)

    def display_month(value: Any) -> str:
        if value is None or value == "":
            return "Not available"
        try:
            return datetime.strptime(str(value), "%Y-%m").strftime("%B %Y")
        except ValueError:
            return safe(value)

    def display_points(value: Any) -> str:
        if value is None:
            return "Not available"
        if type(value) is int:
            return f"{value:,}"
        return safe(value)

    def display_rate(value: Any) -> str:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return f"{value:,.1f} points/week"
        return "Not available"

    status_style = {
        "TARGET_REACHED": ("🏁", "TARGET REACHED", "Target reached"),
        "AHEAD": ("🔵", "AHEAD", "Ahead"),
        "ON_TRACK": ("🟢", "ON TRACK", "On track"),
        "BEHIND": ("🟠", "BEHIND", "Behind"),
        "AT_RISK": ("🔴", "AT RISK", "At risk"),
        "UNMEASURED": ("⚪", "UNMEASURED", "Unmeasured"),
        "STALE_DATA": ("🟡", "STALE DATA", "Stale data"),
        "BLOCKED": ("⛔", "BLOCKED", "Blocked"),
    }

    accounts = [
        item for item in review_record.get("accounts", []) if isinstance(item, dict)
    ]
    days_observed = review_record.get("days_elapsed", 0)
    day_word = "day" if days_observed == 1 else "days"
    lines = [
        "📊 <b>NINE-ACCOUNT WEEKLY PACE REVIEW</b>",
        (
            f"Observation: {display_date(review_record.get('period_start'))} – "
            f"{display_date(review_record.get('period_end'))} · "
            f"{safe(days_observed)} {day_word} observed · IST"
        ),
        f"Reviewed: {display_date(review_record.get('reviewed_on'))}",
        f"Next review: {display_date(review_record.get('next_review_date'))}",
    ]

    if review_record.get("missed_review_catchup"):
        lines.extend([
            "",
            (
                "⚠️ <b>Catch-up review:</b> Completed "
                f"{display_date(review_record.get('reviewed_on'))}; "
                "scheduled "
                f"{display_date(review_record.get('scheduled_review_date'))}. "
                "No missing periods were fabricated."
            ),
        ])

    if isinstance(current_slot_execution, dict):
        lines.extend(["", "🔄 <b>FIXED ROTATION</b>"])
        if current_slot_execution.get("rotation_started"):
            lines.append(
                f"Active month: {display_month(current_slot_execution.get('month'))}"
            )
            lines.append(
                f"Primary: {safe(current_slot_execution.get('primary_label'))} · "
                f"Backup: {safe(current_slot_execution.get('backup_label'))}"
            )
            lines.append(
                f"Slot status: {safe(current_slot_execution.get('slot_status'))} · "
                f"Active role: {safe(current_slot_execution.get('active_role'))}"
            )
        else:
            next_assignment = current_slot_execution.get("next_scheduled_assignment")
            next_assignment = next_assignment if isinstance(next_assignment, dict) else {}
            lines.append("Status: Not started")
            lines.append(
                f"Begins: {display_month(next_assignment.get('month'))}"
            )
            lines.append(
                f"Primary: {safe(next_assignment.get('primary_label'))} · "
                f"Backup: {safe(next_assignment.get('backup_label'))}"
            )

    status_counts: dict[str, int] = {}
    for item in accounts:
        status = str(item.get("status") or "UNMEASURED").upper()
        status_counts[status] = status_counts.get(status, 0) + 1

    summary_order = (
        "ON_TRACK", "BEHIND", "AHEAD", "AT_RISK", "TARGET_REACHED",
        "UNMEASURED", "STALE_DATA", "BLOCKED",
    )
    summary_parts = []
    for status in summary_order:
        count = status_counts.get(status, 0)
        if count:
            icon, _, summary_label = status_style[status]
            summary_parts.append(f"{icon} {count} {summary_label}")
    for status, count in status_counts.items():
        if status not in status_style and count:
            summary_parts.append(f"⚪ {count} {safe(status.replace('_', ' ').title())}")

    if summary_parts:
        lines.extend([
            "",
            "📌 <b>STATUS SUMMARY</b>",
            " · ".join(summary_parts),
        ])

    lines.extend(["", "━━━━━━━━━━━━━━━━━━━━"])
    target_points = fixed_rotation.TARGET_POINTS
    for index, item in enumerate(accounts):
        status = str(item.get("status") or "UNMEASURED").upper()
        icon, status_label, _ = status_style.get(
            status, ("⚪", status.replace("_", " "), status.replace("_", " ").title())
        )
        status_label = safe(status_label)
        account_label = safe(item.get("label"), "Account")
        account_id = safe(item.get("account_id"))

        old_cadence = item.get(
            "previous_claims_per_week", item.get("current_claims_per_week")
        )
        new_cadence = item.get(
            "applied_claims_per_week", item.get("recommended_claims_per_week")
        )
        if new_cadence is None:
            cadence_text = "Not available"
        elif old_cadence is not None and old_cadence != new_cadence:
            cadence_text = f"{safe(old_cadence)} → {safe(new_cadence)} claims/week"
        else:
            cadence_text = f"{safe(new_cadence)} claims/week"
        if item.get("at_maximum_cadence"):
            cadence_text += " (maximum)"

        earned_value = item.get(
            "pace_window_verified_earned_points",
            item.get("period_verified_earned_points"),
        )
        if isinstance(earned_value, (int, float)) and not isinstance(earned_value, bool):
            earned_text = f"+{earned_value:,} points"
        else:
            earned_text = "Not available"

        claim_days = item.get("period_claim_days")
        claim_days_text = safe(claim_days) if claim_days is not None else "Not available"
        responsibility_month = item.get("responsibility_month")
        responsibility_role = item.get("responsibility_role")
        if responsibility_month and responsibility_role:
            assignment_text = (
                f"{display_month(responsibility_month)} · "
                f"{safe(str(responsibility_role).replace('_', ' ').title())}"
            )
        elif responsibility_month:
            assignment_text = display_month(responsibility_month)
        elif responsibility_role:
            assignment_text = safe(str(responsibility_role).replace("_", " ").title())
        else:
            assignment_text = "Not assigned"

        lines.extend([
            "",
            f"{icon} <b>{account_label} · A{account_id} — {status_label}</b>",
            (
                f"Balance: {display_points(item.get('latest_balance'))} / "
                f"{target_points:,} points · Remaining: "
                f"{display_points(item.get('remaining_points'))} points"
            ),
            (
                f"Verified 7-day earnings: {earned_text} · "
                f"Observed pace: {display_rate(item.get('observed_weekly_rate_points'))}"
            ),
            (
                f"Claim days in period: {claim_days_text} · "
                f"Aim pace: {display_rate(item.get('required_weekly_rate_to_aim'))}"
            ),
            f"Cadence: {cadence_text}",
            f"Assignment: {assignment_text}",
        ])
        if index < len(accounts) - 1:
            lines.append("──────────────")

    return "\n".join(lines)


def run_weekly_pace_controller(
    state: dict[str, Any],
    today: date,
    *,
    target_points: int,
    account_operational_fn: Callable[[int, dict[str, Any]], tuple[bool, list[str]]],
    account_balance_date_fn: Callable[[dict[str, Any]], date | None],
    account_rate_fn: Callable[[dict[str, Any], date], float | None],
    unattributed_drop_fn: Callable[[dict[str, Any], date], bool],
    current_slot_execution: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Update pace metrics daily; Day-8 decisions use the latest 7 days of verified credits."""
    review_state = ensure_weekly_pace_review(state, today)
    period_start = _parse_iso_date(review_state["period_start_date"]) or today
    scheduled_review = _parse_iso_date(review_state["next_review_date"]) or (
        period_start + timedelta(days=WEEKLY_CYCLE_DAYS)
    )
    due = is_eighth_day_review_due(review_state, today)

    obs_end = (today - timedelta(days=1)) if due else min(today, scheduled_review - timedelta(days=1))
    accounts_root = state.setdefault("accounts", {})
    assessments: list[dict[str, Any]] = []

    for account_id in fixed_rotation.ROTATION_ACCOUNT_IDS:
        acc_state = accounts_root.setdefault(
            str(account_id), {"label": fixed_rotation.account_display_name(account_id)}
        )
        if not isinstance(acc_state, dict):
            acc_state = {"label": fixed_rotation.account_display_name(account_id)}
            accounts_root[str(account_id)] = acc_state

        assessment = assess_account_weekly_pace(
            account_id=account_id,
            account_state=acc_state,
            state=state,
            today=today,
            period_start=period_start,
            obs_end=obs_end,
            target_points=target_points,
            account_operational_fn=account_operational_fn,
            account_balance_date_fn=account_balance_date_fn,
            account_rate_fn=account_rate_fn,
            unattributed_drop_fn=unattributed_drop_fn,
        )
        assessments.append(assessment)

    if not due:
        # Non-review day: update live telemetry without mutating active target_claims_per_week.
        for assessment in assessments:
            account_id = assessment["account_id"]
            acc_state = accounts_root[str(account_id)]
            existing_wp = acc_state.get("weekly_pace")
            existing_wp = existing_wp if isinstance(existing_wp, dict) else {}
            active_cadence = assessment["current_claims_per_week"]
            scheduled_dates = scheduled_claim_dates_for_period(
                period_start, active_cadence, period_days=WEEKLY_CYCLE_DAYS
            )
            acc_state["weekly_pace"] = {
                **existing_wp,
                "controller_version": PLANNER_VERSION,
                "target_claims_per_week": active_cadence,
                "period_start_date": period_start.isoformat(),
                "next_review_date": scheduled_review.isoformat(),
                "planned_claim_dates": scheduled_dates,
                "status": assessment["status"],
                "status_reason": assessment["status_reason"],
                "latest_balance": assessment["latest_balance"],
                "remaining_points": assessment["remaining_points"],
                "observed_weekly_rate_points": assessment["observed_weekly_rate_points"],
                "required_weekly_rate_to_aim": assessment["required_weekly_rate_to_aim"],
                "required_weekly_rate_to_deadline": assessment["required_weekly_rate_to_deadline"],
                "responsibility_month": assessment["responsibility_month"],
                "responsibility_role": assessment["responsibility_role"],
                "aim_date": assessment["aim_date"],
                "window_end": assessment["window_end"],
                "overdue_past_aim": assessment["overdue_past_aim"],
                "overdue_past_deadline": assessment["overdue_past_deadline"],
                "period_claim_days": assessment["period_claim_days"],
                "period_verified_earned_points": assessment["period_verified_earned_points"],
                "pace_window_start_date": assessment["pace_window_start_date"],
                "pace_window_end_date": assessment["pace_window_end_date"],
                "pace_window_verified_earned_points": assessment["pace_window_verified_earned_points"],
                "at_maximum_cadence": assessment["at_maximum_cadence"],
                "updated_on": today.isoformat(),
            }
        return {
            "review_executed": False,
            "period_start_date": review_state["period_start_date"],
            "next_review_date": review_state["next_review_date"],
            "assessments": assessments,
        }

    # Day 8 (or first recovery run after missed Day 8): finalize period, adjust +/-1, advance clock.
    days_elapsed = max(1, (today - period_start).days)
    catchup = days_elapsed > WEEKLY_CYCLE_DAYS
    period_id = f"{period_start.isoformat()}..{obs_end.isoformat()}"
    new_period_start = today
    new_next_review = today + timedelta(days=WEEKLY_CYCLE_DAYS)

    review_accounts_payload: list[dict[str, Any]] = []
    for assessment in assessments:
        account_id = assessment["account_id"]
        acc_state = accounts_root[str(account_id)]
        old_cadence = assessment["current_claims_per_week"]
        new_cadence = assessment["recommended_claims_per_week"]
        delta = assessment["cadence_adjustment"]
        next_dates = scheduled_claim_dates_for_period(
            new_period_start, new_cadence, period_days=WEEKLY_CYCLE_DAYS
        )
        existing_wp = acc_state.get("weekly_pace")
        existing_wp = existing_wp if isinstance(existing_wp, dict) else {}
        acc_state["weekly_pace"] = {
            **existing_wp,
            "controller_version": PLANNER_VERSION,
            "target_claims_per_week": new_cadence,
            "previous_claims_per_week": old_cadence,
            "last_cadence_adjustment": delta,
            "last_adjustment_rule": assessment["adjustment_rule"],
            "at_maximum_cadence": assessment["at_maximum_cadence"],
            "last_reviewed_on": today.isoformat(),
            "last_completed_period_id": period_id,
            "period_start_date": new_period_start.isoformat(),
            "next_review_date": new_next_review.isoformat(),
            "planned_claim_dates": next_dates,
            "status": assessment["status"],
            "status_reason": assessment["status_reason"],
            "latest_balance": assessment["latest_balance"],
            "remaining_points": assessment["remaining_points"],
            "observed_weekly_rate_points": assessment["observed_weekly_rate_points"],
            "required_weekly_rate_to_aim": assessment["required_weekly_rate_to_aim"],
            "required_weekly_rate_to_deadline": assessment["required_weekly_rate_to_deadline"],
            "responsibility_month": assessment["responsibility_month"],
            "responsibility_role": assessment["responsibility_role"],
            "aim_date": assessment["aim_date"],
            "window_end": assessment["window_end"],
            "overdue_past_aim": assessment["overdue_past_aim"],
            "overdue_past_deadline": assessment["overdue_past_deadline"],
            "period_claim_days": assessment["period_claim_days"],
            "period_verified_earned_points": assessment["period_verified_earned_points"],
            "pace_window_start_date": assessment["pace_window_start_date"],
            "pace_window_end_date": assessment["pace_window_end_date"],
            "pace_window_verified_earned_points": assessment["pace_window_verified_earned_points"],
            "updated_on": today.isoformat(),
        }
        review_accounts_payload.append({
            **assessment,
            "previous_claims_per_week": old_cadence,
            "applied_claims_per_week": new_cadence,
        })

    review_record = {
        "period_id": period_id,
        "period_start": period_start.isoformat(),
        "period_end": obs_end.isoformat(),
        "scheduled_review_date": scheduled_review.isoformat(),
        "reviewed_on": today.isoformat(),
        "days_elapsed": days_elapsed,
        "missed_review_catchup": catchup,
        "next_review_date": new_next_review.isoformat(),
        "accounts": review_accounts_payload,
    }
    report_text = format_weekly_pace_review_report(
        review_record, current_slot_execution=current_slot_execution
    )

    review_state["period_start_date"] = new_period_start.isoformat()
    review_state["next_review_date"] = new_next_review.isoformat()
    review_state["last_reviewed_on"] = today.isoformat()
    review_state["last_completed_period_id"] = period_id
    review_state["last_completed_period_start"] = period_start.isoformat()
    review_state["last_completed_period_end"] = obs_end.isoformat()
    review_state["missed_review_catchup"] = catchup

    history = [
        item
        for item in review_state.get("period_history", [])
        if isinstance(item, dict) and item.get("period_id") != period_id
    ]
    history.append({
        "period_id": period_id,
        "reviewed_on": today.isoformat(),
        "days_elapsed": days_elapsed,
        "missed_review_catchup": catchup,
        "statuses": {
            str(item["account_id"]): item["status"]
            for item in review_accounts_payload
        },
        "cadences": {
            str(item["account_id"]): item["applied_claims_per_week"]
            for item in review_accounts_payload
        },
    })
    review_state["period_history"] = history[-52:]

    if review_state.get("last_notification_period_id") != period_id:
        review_state["pending_notification"] = {
            "period_id": period_id,
            "created_on": today.isoformat(),
            "message": report_text,
        }

    return {
        "review_executed": True,
        "period_id": period_id,
        "period_start_date": review_state["period_start_date"],
        "next_review_date": review_state["next_review_date"],
        "missed_review_catchup": catchup,
        "review_record": review_record,
        "report_text": report_text,
        "assessments": review_accounts_payload,
    }


def deliver_weekly_pace_review_notification(
    state: dict[str, Any],
    send_telegram_fn: Callable[[str], bool],
    sent_at_iso: str,
) -> bool:
    """Deliver at most one consolidated eighth-day review Telegram notification per period."""
    review_state = state.get("weekly_pace_review")
    if not isinstance(review_state, dict):
        return False
    pending = review_state.get("pending_notification")
    if not isinstance(pending, dict):
        return False
    period_id = str(pending.get("period_id") or "").strip()
    message = str(pending.get("message") or "").strip()
    if not period_id or not message:
        review_state["pending_notification"] = None
        return False
    if review_state.get("last_notification_period_id") == period_id:
        review_state["pending_notification"] = None
        return False

    if not send_telegram_fn(message[:3900]):
        return False

    review_state["pending_notification"] = None
    review_state["last_notification_period_id"] = period_id
    review_state["last_notification_sent_at"] = sent_at_iso
    return True
