"""Deterministic discrete-rate controller for Xiaomi daily check-ins.

This module is pure: it performs no browser, network, filesystem, or GitHub
operations. The manager supplies live Xiaomi state and executes its decision.

Planning model:
- A slow weekly tier is a planned number of ordinary +10 check-ins (10..60).
- 170 means a complete seven-day consecutive streak (+70 daily +100 bonus).
- If live Xiaomi state says six consecutive days are already complete and
  today's claim is still available, the seventh claim is mandatory. That
  override wins over the slow schedule and the manager replans afterwards.
- Weekly plans are allocated by dynamic programming, not by inventing rates
  such as 90 or 157. Lower tiers are placed earlier to delay unnecessary
  acceleration while preserving the deadline.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Iterable, Sequence

DAILY_POINTS = 10
SEVENTH_DAY_BONUS = 100
MAX_WEEKLY_POINTS = DAILY_POINTS * 7 + SEVENTH_DAY_BONUS

# The only user-approved planned weekly outcomes.
WEEKLY_POINT_TIERS = (10, 20, 30, 40, 50, 60, 170)
SLOW_WEEKLY_POINT_TIERS = (10, 20, 30, 40, 50, 60)
PLANNER_VERSION = 2


def estimate_xiaomi_points_expiry(credited_on: date) -> date:
    """Estimate Xiaomi India month-end one-year anniversary expiry date.

    Xiaomi India FAQ convention: points earned on 5 March 2025 expire on
    31 March 2026 (last calendar day of the same month in ``credited_on.year + 1``).
    Works identically across leap years (2024-02-29 -> 2025-02-28; 2027-02-28 -> 2028-02-29)
    and 30/31-day months.
    """
    if type(credited_on) is not date:
        if isinstance(credited_on, date):
            credited_on = date(credited_on.year, credited_on.month, credited_on.day)
        else:
            raise TypeError("credited_on must be a datetime.date")
    expiry_month = date(credited_on.year + 1, credited_on.month, 1)
    next_month = (
        date(expiry_month.year + 1, 1, 1)
        if expiry_month.month == 12
        else date(expiry_month.year, expiry_month.month + 1, 1)
    )
    return next_month - timedelta(days=1)

# Full seven-day segment patterns. Every slow tier is distributed to avoid
# an unnecessarily long uninterrupted run within that segment. A live Xiaomi
# streak can still cross a segment boundary; the mandatory day-seven override
# handles that using the current API observation.
_FULL_WEEK_OFFSETS = {
    10: (6,),
    20: (2, 6),
    30: (1, 3, 6),
    40: (0, 2, 4, 6),
    50: (0, 1, 3, 4, 6),
    60: (0, 1, 2, 4, 5, 6),
    170: (0, 1, 2, 3, 4, 5, 6),
}


@dataclass(frozen=True)
class AccountPlan:
    claim_today: bool
    reason: str
    target_weekly_points: int
    required_weekly_points: float
    projected_points_at_deadline: float
    feasible_at_max_speed: bool


@dataclass(frozen=True)
class WeeklyAllocation:
    tiers: tuple[int, ...]
    planned_points: int
    required_points: int
    feasible: bool
    shortfall_points: int


def validate_weekly_tier(points: int) -> int:
    """Reject any planned rate outside the exact seven supported outcomes."""
    if type(points) is not int or points not in WEEKLY_POINT_TIERS:
        raise ValueError(
            f"weekly pace must be one of {WEEKLY_POINT_TIERS}; got {points!r}"
        )
    return points


def recurring_accumulation_requirement(
    post_redemption_balance: int,
    target_points: int = 5000,
) -> dict[str, int | bool]:
    """Compute exact recurring cycle gap from verified balance B using <= T threshold.

    Let T = target_points (default 5,000) and B = post-redemption balance (>= 0):
    R = max(0, T - B). Never resets B to 0 automatically and invents no gap when
    B > T (e.g. 5,200) or B == T (5,000).
    """
    if type(post_redemption_balance) is not int or post_redemption_balance < 0:
        raise ValueError("post_redemption_balance must be a non-negative integer")
    if type(target_points) is not int or target_points <= 0:
        raise ValueError("target_points must be a positive integer")
    required = max(0, target_points - post_redemption_balance)
    return {
        "target_points": target_points,
        "post_redemption_balance": post_redemption_balance,
        "within_recurring_threshold": post_redemption_balance <= target_points,
        "above_target": post_redemption_balance > target_points,
        "required_additional_points": required,
    }


def weekly_points_for_consecutive_claims(days: int) -> int:
    """Reward for 0..7 consecutive daily claims in a fresh streak cycle."""
    if type(days) is not int or not 0 <= days <= 7:
        raise ValueError("days must be an integer from 0 through 7")
    if days == 0:
        return 0
    return DAILY_POINTS * days + (SEVENTH_DAY_BONUS if days == 7 else 0)


def minimum_weekly_points_required(
    balance: int, target: int, days_remaining: int
) -> float:
    """Continuous mathematical break-even requirement before discrete allocation."""
    if days_remaining <= 0:
        return 0.0 if balance >= target else float("inf")
    return max(0, target - balance) * 7.0 / days_remaining


def choose_weekly_tier(required_points: float) -> int:
    """Select the smallest supported weekly tier meeting a scalar requirement."""
    if required_points <= 0:
        return 10
    for tier in WEEKLY_POINT_TIERS:
        if tier >= required_points:
            return tier
    return MAX_WEEKLY_POINTS


def _period_tiers(period_days: int) -> tuple[int, ...]:
    if type(period_days) is not int or not 1 <= period_days <= 7:
        raise ValueError("each planning period must contain 1 through 7 days")
    if period_days == 7:
        return WEEKLY_POINT_TIERS

    # A partial tail follows a full segment whose final day is a claim
    # date. The preceding full week may end with up to three consecutive claims.
    # For a 3-6 day tail, cap claims at period_days-1 so there is always a break
    # before the deadline and an unplanned seventh-day bonus cannot be forced.
    # A one- or two-day tail can fit all claims because the combined trailing
    # streak remains at most five.
    max_claims = period_days
    if 3 <= period_days <= 6:
        max_claims = period_days - 1
    return tuple(10 * count for count in range(1, max_claims + 1))


def allocate_weekly_tiers(
    points_needed: int, period_lengths: Sequence[int]
) -> WeeklyAllocation:
    """Allocate allowed weekly tiers with minimum total overshoot.

    Every period is assigned at least 10 points. The optimizer chooses the
    smallest total at or above the balance gap. For equal totals it chooses
    the lexicographically smallest sequence, putting slower periods earlier
    and faster periods later. This is the just-in-time bias that prevents
    premature 170-point earning while retaining the deadline.

    A partial final period (1..6 days) cannot be assigned 170. Its allowed
    slow tiers are additionally capped to prevent a cross-boundary streak:
    periods of 3..6 days allow at most period_days - 1 claims; 1..2-day tails
    can use all available days because the preceding run is at most three.
    """
    if type(points_needed) is not int or points_needed < 0:
        raise ValueError("points_needed must be a non-negative integer")
    lengths = tuple(period_lengths)
    if not lengths:
        raise ValueError("at least one planning period is required")
    options = tuple(_period_tiers(length) for length in lengths)

    # Map (attainable total, previous tier) -> best (slowest-first)
    # sequence. Adjacent 60-point segments are forbidden: each full-week
    # 60 pattern ends with three claims and begins the next 60 pattern with
    # three claims, creating an unintended six-day streak across the boundary.
    # The live manager would then force a seventh claim and unexpectedly turn
    # that slow pair into a 170-point earning event.
    states: dict[tuple[int, int | None], tuple[int, ...]] = {(0, None): ()}
    for choices in options:
        next_states: dict[tuple[int, int], tuple[int, ...]] = {}
        for (total, previous_tier), sequence in states.items():
            for tier in choices:
                if previous_tier == 60 and tier == 60:
                    continue
                new_total = total + tier
                new_sequence = sequence + (tier,)
                key = (new_total, tier)
                previous = next_states.get(key)
                if previous is None or new_sequence < previous:
                    next_states[key] = new_sequence
        states = next_states

    qualifying = [
        total for (total, _previous_tier) in states
        if total >= points_needed
    ]
    if qualifying:
        best_total = min(qualifying)
        best_sequence = min(
            sequence for (total, _previous_tier), sequence in states.items()
            if total == best_total
        )
        feasible = True
    else:
        best_total = max(total for total, _previous_tier in states)
        best_sequence = min(
            sequence for (total, _previous_tier), sequence in states.items()
            if total == best_total
        )
        feasible = False

    return WeeklyAllocation(
        tiers=best_sequence,
        planned_points=best_total,
        required_points=points_needed,
        feasible=feasible,
        shortfall_points=max(0, points_needed - best_total),
    )


def claim_offsets_for_tier(tier: int, period_days: int) -> tuple[int, ...]:
    """Map a tier to explicit daily dates inside a 1..7-day planning period."""
    validate_weekly_tier(tier)
    if type(period_days) is not int or not 1 <= period_days <= 7:
        raise ValueError("period_days must be an integer from 1 through 7")
    if tier not in _period_tiers(period_days):
        raise ValueError(
            f"{tier} points is not a streak-safe outcome for a {period_days}-day period"
        )
    if tier == 170:
        return _FULL_WEEK_OFFSETS[170]

    claim_count = tier // DAILY_POINTS
    if claim_count > period_days:
        raise ValueError(
            f"{tier} points cannot fit in a {period_days}-day period"
        )
    if period_days == 7:
        return _FULL_WEEK_OFFSETS[tier]
    if period_days == 6 and claim_count == 5:
        # Keep the leading run to two claims. The previous full period can
        # end in a three-claim run, so three leading claims would make six.
        return (0, 1, 3, 4, 5)
    if claim_count == 1:
        return (period_days - 1,)

    # Spread partial-period claims across its available days; the exact
    # integer construction guarantees distinct, ordered offsets.
    offsets = tuple(
        round(index * (period_days - 1) / (claim_count - 1))
        for index in range(claim_count)
    )
    if len(set(offsets)) != claim_count:
        raise AssertionError("claim offsets must be unique")
    return offsets


def build_weekly_calendar(
    *,
    start_date: date,
    deadline: date,
    balance: int,
    target: int,
) -> dict[str, object]:
    """Build persisted-ready daily claim dates and discrete tier segments."""
    if deadline < start_date:
        return {
            "planner_version": PLANNER_VERSION,
            "start_date": start_date.isoformat(),
            "deadline": deadline.isoformat(),
            "required_points": max(0, target - balance),
            "planned_points": 0,
            "feasible": balance >= target,
            "shortfall_points": max(0, target - balance),
            "segments": [],
            "claim_dates": [],
        }

    gap = max(0, int(target) - max(0, int(balance)))
    period_lengths: list[int] = []
    cursor = start_date
    while cursor <= deadline:
        length = min(7, (deadline - cursor).days + 1)
        period_lengths.append(length)
        cursor += timedelta(days=length)

    allocation = allocate_weekly_tiers(gap, period_lengths)
    segments: list[dict[str, object]] = []
    claim_dates: list[str] = []
    cursor = start_date
    for length, tier in zip(period_lengths, allocation.tiers):
        offsets = claim_offsets_for_tier(tier, length)
        period_claim_dates = [
            (cursor + timedelta(days=offset)).isoformat() for offset in offsets
        ]
        end = cursor + timedelta(days=length - 1)
        segments.append({
            "start_date": cursor.isoformat(),
            "end_date": end.isoformat(),
            "period_days": length,
            "tier": tier,
            "planned_claim_dates": period_claim_dates,
            "status": "PLANNED",
        })
        claim_dates.extend(period_claim_dates)
        cursor = end + timedelta(days=1)

    return {
        "planner_version": PLANNER_VERSION,
        "start_date": start_date.isoformat(),
        "deadline": deadline.isoformat(),
        "required_points": gap,
        "planned_points": allocation.planned_points,
        "feasible": allocation.feasible,
        "shortfall_points": allocation.shortfall_points,
        "segments": segments,
        "claim_dates": claim_dates,
        "replanning_policy": (
            "preserve_segment_anchor_after_expected_ordinary_claims;"
            "replan_after_seventh_day_bonus_unexpected_credit_redemption_"
            "target_attainment_streak_guard_hold_or_segment_end"
        ),
    }


def weekly_segment_for_date(
    calendar: dict[str, object], when: date
) -> dict[str, object] | None:
    """Return the segment containing a date, if it exists."""
    segments = calendar.get("segments", [])
    if not isinstance(segments, list):
        return None
    key = when.isoformat()
    for segment in segments:
        if not isinstance(segment, dict):
            continue
        if str(segment.get("start_date", "")) <= key <= str(segment.get("end_date", "")):
            return segment
    return None


def is_claim_scheduled(calendar: dict[str, object], when: date) -> bool:
    """Check whether a generated calendar explicitly plans a claim today."""
    values = calendar.get("claim_dates", [])
    return isinstance(values, list) and when.isoformat() in values


def plan_account_day(
    *,
    today: date,
    balance: int,
    target: int,
    deadline: date,
    streak: int,
    has_signed_today: bool,
    planned_weekly_points: int | None = None,
    planned_claim_today: bool | None = None,
    safety_buffer: float = 1.10,
) -> AccountPlan:
    """Make a single-day decision using live Xiaomi streak state.

    Streak is Xiaomi's validated value before today's claim. If six consecutive
    days are already complete and today's claim is available, day seven is
    mandatory. A planned sixth consecutive claim (streak five) is allowed,
    but by doing so the plan commits to claiming tomorrow. The manager enforces
    that commitment from tomorrow's live streak value.
    """
    if type(streak) is not int or not 0 <= streak <= 7:
        raise ValueError("streak must be an integer from 0 through 7")
    if type(has_signed_today) is not bool:
        raise ValueError("has_signed_today must be a boolean")
    if planned_claim_today is not None and type(planned_claim_today) is not bool:
        raise ValueError("planned_claim_today must be a boolean or None")
    if safety_buffer < 1.0:
        raise ValueError("safety_buffer must be at least 1.0")

    days_remaining = (deadline - today).days + 1
    required = minimum_weekly_points_required(balance, target, days_remaining)
    tier = choose_weekly_tier(required * safety_buffer)
    if planned_weekly_points is not None:
        validate_weekly_tier(planned_weekly_points)
        tier = max(tier, planned_weekly_points)

    projected = balance + (tier * max(0, days_remaining) / 7.0)
    feasible = required <= MAX_WEEKLY_POINTS

    if has_signed_today:
        claim, reason = False, "XIAOMI_ALREADY_SIGNED_TODAY"
    elif streak == 6:
        claim, reason = True, "PROTECT_SEVENTH_DAY_BONUS"
    elif planned_claim_today is not None:
        claim = planned_claim_today
        if claim and streak == 5:
            reason = "SIXTH_DAY_CLAIM_COMMIT_TO_SEVENTH_DAY"
        elif claim:
            reason = "FOLLOW_EXPLICIT_SLOW_PACE_CALENDAR"
        else:
            reason = "PLANNED_SLOW_PACE_PAUSE"
    elif tier == MAX_WEEKLY_POINTS:
        claim, reason = True, "DEADLINE_REQUIRES_MAXIMUM_STREAK"
    else:
        claim, reason = False, "SLOW_PACE_REQUIRES_EXPLICIT_DAILY_CALENDAR"

    return AccountPlan(
        claim_today=claim,
        reason=reason,
        target_weekly_points=tier,
        required_weekly_points=round(required, 1),
        projected_points_at_deadline=round(projected, 1),
        feasible_at_max_speed=feasible,
    )


def validate_fleet_capacity(
    monthly_target: int,
    accounts: Iterable[tuple[int, int]],
    *,
    days_per_month: float = 365.2425 / 12.0,
) -> dict[str, float | bool]:
    """Validate fleet capacity using only supported discrete weekly tiers."""
    if monthly_target < 0 or days_per_month <= 0:
        raise ValueError("invalid monthly target or month length")
    entries = list(accounts)
    if not entries:
        raise ValueError("at least one account is required")
    for _, weekly in entries:
        validate_weekly_tier(weekly)
    fleet_weekly = float(sum(weekly for _, weekly in entries))
    required_weekly = monthly_target * 7.0 / days_per_month
    return {
        "fleet_weekly_points": fleet_weekly,
        "required_weekly_points": round(required_weekly, 1),
        "monthly_capacity_points": round(fleet_weekly * days_per_month / 7.0, 1),
        "sustainable": fleet_weekly >= required_weekly,
    }


def proportional_refill_due_date(
    cycle_anchor_date: date,
    current_balance: int,
    target_points: int,
    full_cycle_days: int,
) -> date:
    """Theoretical benchmark helper; scale days linearly across ``full_cycle_days``.

    Not used to schedule live monthly slots (which are strictly event-driven from
    recorded redemptions and verified account earning history). The caller supplies
    a synthetic ``full_cycle_days`` baseline for theoretical math comparisons.
    """
    if target_points <= 0 or full_cycle_days <= 0:
        raise ValueError("target_points and full_cycle_days must be positive")
    balance = max(0, int(current_balance))
    remaining = max(0, target_points - balance)
    required_days = (
        remaining * full_cycle_days + target_points - 1
    ) // target_points
    return cycle_anchor_date + timedelta(days=required_days)


def validate_fresh_monthly_target_capacity(
    monthly_target: int = 5000,
    fresh_targets_per_year: int = 12,
    account_count: int = 9,
    annual_cap_per_account: int = 5000,
    *,
    wallet_cap_per_account: int = 5000,
    max_weekly_points_per_account: int = 170,
    redemption_reopens_capacity: bool = False,
) -> dict[str, int | bool]:
    """Calculate annual fleet capacity for fresh target cycles.

    When ``redemption_reopens_capacity`` is False, each independently eligible
    account is bounded by a single ``annual_cap_per_account`` ceiling. When
    ``redemption_reopens_capacity`` is True (matching owner-verified Xiaomi Mi
    Points behavior where redeeming points reopens wallet earning space up to
    the 5,000-point wallet cap within the same calendar year), annual capacity
    is bounded by the wallet cap per cycle and each account's sustainable
    weekly earning pace across verified redemption cycles.
    """
    values = (
        monthly_target,
        fresh_targets_per_year,
        account_count,
        annual_cap_per_account,
        wallet_cap_per_account,
        max_weekly_points_per_account,
    )
    if any(type(value) is not int for value in values) or type(redemption_reopens_capacity) is not bool:
        raise ValueError("policy-cap inputs must be integers")
    if monthly_target <= 0 or fresh_targets_per_year <= 0:
        raise ValueError("target and annual target count must be positive")
    if (
        account_count <= 0
        or annual_cap_per_account <= 0
        or wallet_cap_per_account <= 0
        or max_weekly_points_per_account <= 0
    ):
        raise ValueError("account count, caps, and weekly pace must be positive")

    annual_required = monthly_target * fresh_targets_per_year
    target_within_wallet_cap = monthly_target <= wallet_cap_per_account
    if redemption_reopens_capacity:
        per_account_annual_pace = (
            (365 // 7) * max_weekly_points_per_account
            + min(10 * (365 % 7), 110)
        )
        annual_ceiling = (
            account_count * per_account_annual_pace
            if target_within_wallet_cap
            else 0
        )
    else:
        annual_ceiling = account_count * annual_cap_per_account
    max_full_cycles = annual_ceiling // monthly_target if target_within_wallet_cap else 0
    shortfall = max(0, annual_required - annual_ceiling)
    feasible = target_within_wallet_cap and annual_required <= annual_ceiling
    return {
        "annual_required_points": annual_required,
        "annual_cap_ceiling_points": annual_ceiling,
        "maximum_full_target_cycles": max_full_cycles,
        "required_fresh_cycles": fresh_targets_per_year,
        "shortfall_points": shortfall,
        "shortfall_cycles": max(0, fresh_targets_per_year - max_full_cycles),
        "wallet_cap_per_account": wallet_cap_per_account,
        "target_within_wallet_cap": target_within_wallet_cap,
        "redemption_reopens_capacity": redemption_reopens_capacity,
        "mathematically_feasible": feasible,
    }


def steady_state_rotation_allocation(
    target_points: int = 5000,
    cycle_days: int = 274,
) -> dict[str, object]:
    """Theoretical mathematical benchmark for a single synthetic cycle length; not live scheduling."""
    if target_points < 0 or cycle_days <= 0:
        raise ValueError("invalid target or cycle length")
    lengths: list[int] = []
    remaining = cycle_days
    while remaining:
        length = min(7, remaining)
        lengths.append(length)
        remaining -= length
    calendar = build_weekly_calendar(
        start_date=date(2028, 1, 1),
        deadline=date(2028, 1, 1) + timedelta(days=cycle_days - 1),
        balance=0,
        target=target_points,
    )
    return {
        "cycle_days": cycle_days,
        "period_count": len(lengths),
        "weekly_tiers": [
            int(segment["tier"]) for segment in calendar["segments"]
        ],
        "planned_points": calendar["planned_points"],
        "feasible": calendar["feasible"],
        "shortfall_points": calendar["shortfall_points"],
    }


def _first_window_month_for_ready_date(ready_date: date, window_days: int = 14) -> date:
    """Return the first monthly 1st..window_days cycle that contains ready_date."""
    month_start = date(ready_date.year, ready_date.month, 1)
    if ready_date.day <= window_days:
        return month_start
    if month_start.month == 12:
        return date(month_start.year + 1, 1, 1)
    return date(month_start.year, month_start.month + 1, 1)


def _period_lengths_for_range(start_date: date, end_date: date) -> list[int]:
    if end_date < start_date:
        return []
    lengths: list[int] = []
    cursor = start_date
    while cursor <= end_date:
        length = min(7, (end_date - cursor).days + 1)
        lengths.append(length)
        cursor += timedelta(days=length)
    return lengths


def _max_possible_discrete_points(start_date: date, end_date: date) -> int:
    """Compute the true maximum discrete earnable points in [start_date..end_date]."""
    lengths = _period_lengths_for_range(start_date, end_date)
    if not lengths:
        return 0
    unreachable_gap = len(lengths) * MAX_WEEKLY_POINTS + 1
    return allocate_weekly_tiers(unreachable_gap, lengths).planned_points


def _calendar_option_metrics(
    label: str,
    calendar: dict[str, object],
    *,
    start_date: date,
    deadline: date,
) -> dict[str, object]:
    """Summarize one concrete DP calendar for side-by-side practical comparison."""
    segments = calendar.get("segments", [])
    tiers = [int(seg["tier"]) for seg in segments if isinstance(seg, dict)]
    planned_points = int(calendar.get("planned_points", 0))
    required_points = int(calendar.get("required_points", 0))
    claim_dates = calendar.get("claim_dates", [])
    max_possible = _max_possible_discrete_points(start_date, deadline)
    return {
        "option": label,
        "deadline": str(calendar.get("deadline", "")),
        "feasible": bool(calendar.get("feasible")),
        "required_points": required_points,
        "minimum_planned_points": planned_points,
        "planned_points": planned_points,
        "max_possible_points": max_possible,
        "shortfall_points": int(calendar.get("shortfall_points", 0)),
        "overshoot_points": max(0, planned_points - required_points) if calendar.get("feasible") else 0,
        "weekly_tiers": tiers,
        "full_streak_170_weeks": sum(1 for tier in tiers if tier == MAX_WEEKLY_POINTS),
        "claim_days_count": len(claim_dates) if isinstance(claim_dates, list) else 0,
    }


def _find_earliest_feasible_date(
    *,
    start_date: date,
    low_offset: int,
    high_offset: int,
    balance: int,
    target: int,
) -> date:
    """Binary-search the earliest integer day offset in [low_offset..high_offset] where DP closes the gap."""
    best_offset = high_offset
    lo, hi = low_offset, high_offset
    while lo <= hi:
        mid = (lo + hi) // 2
        probe = build_weekly_calendar(
            start_date=start_date,
            deadline=start_date + timedelta(days=mid),
            balance=balance,
            target=target,
        )
        if probe.get("feasible"):
            best_offset = mid
            hi = mid - 1
        else:
            lo = mid + 1
    return start_date + timedelta(days=best_offset)


def calculate_best_achievable_alternative(
    *,
    start_date: date,
    window_end: date,
    balance: int,
    target: int,
    max_horizon_days: int = 400,
    window_days: int = 14,
) -> dict[str, object]:
    """Compute true earliest achievable date, planned vs max credits, and fallback."""
    safe_balance = max(0, int(balance))
    safe_target = max(0, int(target))
    effective_window_end = max(start_date, window_end)
    required_gap = max(0, safe_target - safe_balance)
    window_calendar = build_weekly_calendar(
        start_date=start_date,
        deadline=effective_window_end,
        balance=safe_balance,
        target=safe_target,
    )
    min_planned_points = int(window_calendar.get("planned_points", 0))
    max_possible_points = _max_possible_discrete_points(start_date, effective_window_end)
    shortfall = int(window_calendar.get("shortfall_points", 0))
    planned_projected = safe_balance + min_planned_points
    max_projected = safe_balance + max_possible_points

    if required_gap == 0:
        viable_month = _first_window_month_for_ready_date(start_date, window_days=window_days)
        return {
            "window_achievable": True,
            "target_already_met": True,
            "window_end": effective_window_end.isoformat(),
            "required_points": 0,
            "minimum_planned_points_for_window": min_planned_points,
            "max_earnable_points_by_window": max_possible_points,
            "planned_projected_points_at_window_end": planned_projected,
            "max_projected_points_at_window_end": max_projected,
            "projected_points_at_window_end": safe_balance,
            "shortfall_points": 0,
            "earliest_achievable_date": start_date.isoformat(),
            "earliest_viable_window_month": viable_month.strftime("%Y-%m"),
            "honest_reason": (
                f"Target {safe_target:,} is already met at {start_date.isoformat()} "
                f"({safe_balance:,} pts; minimum maintenance plan adds {min_planned_points} pts, "
                f"maximum possible by {effective_window_end.isoformat()} is {max_possible_points} pts)."
            ),
        }

    if window_calendar.get("feasible"):
        window_span = (effective_window_end - start_date).days
        earliest_in_window = _find_earliest_feasible_date(
            start_date=start_date,
            low_offset=0,
            high_offset=window_span,
            balance=safe_balance,
            target=safe_target,
        )
        viable_month = _first_window_month_for_ready_date(
            earliest_in_window, window_days=window_days
        )
        return {
            "window_achievable": True,
            "target_already_met": False,
            "window_end": effective_window_end.isoformat(),
            "required_points": required_gap,
            "minimum_planned_points_for_window": min_planned_points,
            "max_earnable_points_by_window": max_possible_points,
            "planned_projected_points_at_window_end": planned_projected,
            "max_projected_points_at_window_end": max_projected,
            "projected_points_at_window_end": planned_projected,
            "shortfall_points": 0,
            "earliest_achievable_date": earliest_in_window.isoformat(),
            "earliest_viable_window_month": viable_month.strftime("%Y-%m"),
            "honest_reason": (
                f"Target is achievable by {earliest_in_window.isoformat()} inside the current window "
                f"(gap {required_gap} pts; minimum planned by window end={min_planned_points} pts -> "
                f"{planned_projected:,}, max possible={max_possible_points} pts -> {max_projected:,})."
            ),
        }

    # Find the earliest post-window calendar date where discrete DP closes the gap.
    low = max(1, (effective_window_end - start_date).days + 1)
    high = max(low, int(max_horizon_days))
    max_cal = build_weekly_calendar(
        start_date=start_date,
        deadline=start_date + timedelta(days=high),
        balance=safe_balance,
        target=safe_target,
    )
    if not max_cal.get("feasible"):
        return {
            "window_achievable": False,
            "target_already_met": False,
            "window_end": effective_window_end.isoformat(),
            "required_points": required_gap,
            "minimum_planned_points_for_window": min_planned_points,
            "max_earnable_points_by_window": max_possible_points,
            "planned_projected_points_at_window_end": planned_projected,
            "max_projected_points_at_window_end": max_projected,
            "projected_points_at_window_end": max_projected,
            "shortfall_points": shortfall,
            "earliest_achievable_date": None,
            "earliest_viable_window_month": None,
            "honest_reason": (
                f"Target cannot be met by {effective_window_end.isoformat()} "
                f"(shortfall {shortfall} pts; max projected {max_projected:,}/{safe_target:,}) "
                f"or within the {high}-day horizon."
            ),
        }

    earliest_date = _find_earliest_feasible_date(
        start_date=start_date,
        low_offset=low,
        high_offset=high,
        balance=safe_balance,
        target=safe_target,
    )
    viable_month = _first_window_month_for_ready_date(earliest_date, window_days=window_days)
    return {
        "window_achievable": False,
        "target_already_met": False,
        "window_end": effective_window_end.isoformat(),
        "required_points": required_gap,
        "minimum_planned_points_for_window": min_planned_points,
        "max_earnable_points_by_window": max_possible_points,
        "planned_projected_points_at_window_end": planned_projected,
        "max_projected_points_at_window_end": max_projected,
        "projected_points_at_window_end": max_projected,
        "shortfall_points": shortfall,
        "earliest_achievable_date": earliest_date.isoformat(),
        "earliest_viable_window_month": viable_month.strftime("%Y-%m"),
        "honest_reason": (
            f"Current window ending {effective_window_end.isoformat()} is unachievable even at max discrete pace "
            f"(shortfall {shortfall} pts; max projected {max_projected:,}/{safe_target:,}). "
            f"Best achievable target date is {earliest_date.isoformat()} "
            f"(first viable monthly window {viable_month.strftime('%Y-%m')})."
        ),
    }


def simulate_discrete_first_to_target(
    *,
    start_date: date,
    balance: int,
    target: int = 5000,
    initial_streak: int = 0,
    segments: Sequence[dict[str, object]] | None = None,
    expiring_lots: Sequence[tuple[date, int]] | None = None,
    annual_headroom_by_year: dict[int, int] | None = None,
    observed_weekly_rate: float | None = None,
    wallet_cap: int = 5000,
    max_horizon_days: int = 730,
) -> dict[str, object]:
    """Simulate day-by-day discrete tier & streak progression to reach ``target``.

    Honors segment claim calendars (10/20/30/40/50/60/170), Day-6 seventh-day
    protection, slow-tier Day-5 breaks, optional verified point-lot expiries,
    and optional verified annual cap limits per calendar year.
    """
    safe_balance = max(0, int(balance))
    safe_target = max(0, int(target))
    safe_cap = max(safe_target, int(wallet_cap))
    streak = max(0, min(7, int(initial_streak)))
    horizon = max(1, int(max_horizon_days))

    # Build ordered lot queue: unverified accounts pass expiring_lots=None.
    lots: list[tuple[date, int]] = []
    if expiring_lots is not None:
        lots = sorted((exp_d, max(0, int(amt))) for exp_d, amt in expiring_lots if int(amt) > 0)
        lot_sum = sum(amt for _, amt in lots)
        if lot_sum != safe_balance:
            raise ValueError("expiring_lots must sum exactly to balance")

    headroom: dict[int, int] = (
        {int(y): max(0, int(v)) for y, v in annual_headroom_by_year.items()}
        if annual_headroom_by_year is not None
        else {}
    )
    track_headroom = annual_headroom_by_year is not None

    seg_list: list[tuple[str, str, int, set[str]]] = []
    tier_sequence: list[int] = []
    if segments:
        for seg in segments:
            if not isinstance(seg, dict):
                continue
            s_start = str(seg.get("start_date", ""))[:10]
            s_end = str(seg.get("end_date", ""))[:10]
            try:
                s_tier = int(seg.get("tier", MAX_WEEKLY_POINTS))
            except (TypeError, ValueError):
                s_tier = MAX_WEEKLY_POINTS
            raw_dates = seg.get("planned_claim_dates") or []
            p_dates = {str(d)[:10] for d in raw_dates} if isinstance(raw_dates, Iterable) else set()
            if s_start and s_end:
                seg_list.append((s_start, s_end, s_tier, p_dates))
                tier_sequence.append(s_tier)

    seg_idx = 0
    current_wallet = safe_balance
    points_expired_before_target = 0
    annual_cap_blocked_days = 0
    scheduled_claim_days = 0
    has_ever_met_target = False

    def _expire_on(day: date) -> None:
        nonlocal current_wallet, points_expired_before_target, lots
        if expiring_lots is None:
            return
        kept: list[tuple[date, int]] = []
        for exp_d, amt in lots:
            if exp_d <= day:
                current_wallet = max(0, current_wallet - amt)
                points_expired_before_target += amt
            else:
                kept.append((exp_d, amt))
        lots = kept

    def _add_points(day: date, amt: int) -> None:
        nonlocal current_wallet
        if amt <= 0:
            return
        current_wallet += amt
        if expiring_lots is not None:
            # Shared Xiaomi India month-end one-year expiry convention (exact parity with ledger).
            lots.append((estimate_xiaomi_points_expiry(day), amt))

    for offset in range(horizon + 1):
        day = start_date + timedelta(days=offset)
        _expire_on(day)

        if current_wallet >= safe_target:
            has_ever_met_target = True
            return {
                "achievable": True,
                "ready_date": day.isoformat(),
                "ready_window_month": _first_window_month_for_ready_date(day).strftime("%Y-%m"),
                "days_from_start": offset,
                "projected_balance_at_ready": current_wallet,
                "points_expired_before_target": points_expired_before_target,
                "annual_cap_blocked_days": annual_cap_blocked_days,
                "scheduled_claim_days": scheduled_claim_days,
                "tier_sequence": tier_sequence[:8],
                "blocked_reason": None,
            }

        day_iso = day.isoformat()
        while seg_idx < len(seg_list) and seg_list[seg_idx][1] < day_iso:
            seg_idx += 1

        if seg_idx < len(seg_list) and seg_list[seg_idx][0] <= day_iso <= seg_list[seg_idx][1]:
            _, _, seg_tier, planned = seg_list[seg_idx]
            if streak == 6:
                claim_today = True
            elif streak == 5 and seg_tier < MAX_WEEKLY_POINTS and day_iso in planned:
                claim_today = False
            else:
                claim_today = day_iso in planned
        else:
            claim_today = True

        if not claim_today:
            streak = 0
            continue

        scheduled_claim_days += 1
        if streak == 6:
            award = DAILY_POINTS + SEVENTH_DAY_BONUS
            next_streak = 7
        else:
            award = DAILY_POINTS
            next_streak = 1 if streak == 7 else streak + 1

        credit = award
        if track_headroom and day.year in headroom:
            avail = headroom[day.year]
            if avail <= 0:
                credit = 0
                annual_cap_blocked_days += 1
            else:
                credit = min(award, avail)
                headroom[day.year] = avail - credit

        room = max(0, safe_cap - current_wallet)
        credit = min(credit, room)
        _add_points(day, credit)
        streak = next_streak

        if current_wallet >= safe_target:
            has_ever_met_target = True
            return {
                "achievable": True,
                "ready_date": day.isoformat(),
                "ready_window_month": _first_window_month_for_ready_date(day).strftime("%Y-%m"),
                "days_from_start": offset,
                "projected_balance_at_ready": current_wallet,
                "points_expired_before_target": points_expired_before_target,
                "annual_cap_blocked_days": annual_cap_blocked_days,
                "scheduled_claim_days": scheduled_claim_days,
                "tier_sequence": tier_sequence[:8],
                "blocked_reason": None,
            }

    blocked = "HORIZON_EXCEEDED"
    if not has_ever_met_target:
        if track_headroom and annual_cap_blocked_days > 0:
            blocked = "ANNUAL_CAP_HEADROOM_INSUFFICIENT"
        elif points_expired_before_target > 0:
            blocked = "EXPIRY_LOSS_MAKES_TARGET_INFEASIBLE"
    return {
        "achievable": False,
        "ready_date": None,
        "ready_window_month": None,
        "days_from_start": None,
        "projected_balance_at_ready": current_wallet,
        "points_expired_before_target": points_expired_before_target,
        "annual_cap_blocked_days": annual_cap_blocked_days,
        "scheduled_claim_days": scheduled_claim_days,
        "tier_sequence": tier_sequence[:8],
        "blocked_reason": blocked,
    }


def compare_weekly_pacing_alternatives(
    *,
    start_date: date,
    preferred_deadline: date,
    window_end: date,
    balance: int,
    target: int,
) -> dict[str, object]:
    """Compare practical discrete-tier schedules and explain why one wins."""
    safe_pref = max(start_date, preferred_deadline)
    safe_window = max(start_date, window_end)
    aim_cal = build_weekly_calendar(
        start_date=start_date,
        deadline=safe_pref,
        balance=balance,
        target=target,
    )
    options: list[dict[str, object]] = [
        _calendar_option_metrics(
            "preferred_aim_day", aim_cal, start_date=start_date, deadline=safe_pref
        )
    ]
    chosen_option = "preferred_aim_day"

    recovery_cal: dict[str, object] | None = None
    if safe_window > safe_pref:
        recovery_cal = build_weekly_calendar(
            start_date=start_date,
            deadline=safe_window,
            balance=balance,
            target=target,
        )
        options.append(
            _calendar_option_metrics(
                "full_window_recovery", recovery_cal, start_date=start_date, deadline=safe_window
            )
        )
        if not aim_cal.get("feasible") and recovery_cal.get("feasible"):
            chosen_option = "full_window_recovery"

    best_alternative = calculate_best_achievable_alternative(
        start_date=start_date,
        window_end=safe_window,
        balance=balance,
        target=target,
    )
    if chosen_option == "preferred_aim_day" and aim_cal.get("feasible"):
        aim_summary = options[0]
        if recovery_cal is not None:
            rec_summary = options[1]
            rationale = (
                f"Selected preferred aim-day schedule ({safe_pref.isoformat()}) over extending to window end "
                f"({safe_window.isoformat()}) because aim-day closes the {aim_summary['required_points']}-pt gap "
                f"with {aim_summary['minimum_planned_points']} planned pts "
                f"(max possible {aim_summary['max_possible_points']} pts), "
                f"{aim_summary['full_streak_170_weeks']} 170-pt weeks and {aim_summary['overshoot_points']} overshoot pts "
                f"(vs window-end {rec_summary['full_streak_170_weeks']} 170-pt weeks)."
            )
        else:
            rationale = (
                f"Selected aim-day schedule ({safe_pref.isoformat()}) closing {aim_summary['required_points']} pts "
                f"with planned {aim_summary['minimum_planned_points']} pts ({aim_summary['weekly_tiers']}, "
                f"max possible {aim_summary['max_possible_points']} pts)."
            )
    elif chosen_option == "full_window_recovery" and recovery_cal is not None:
        aim_summary = options[0]
        rec_summary = options[1]
        rationale = (
            f"Preferred aim-day ({safe_pref.isoformat()}) falls short by {aim_summary['shortfall_points']} pts; "
            f"selected full-window recovery ({safe_window.isoformat()}) with {rec_summary['minimum_planned_points']} "
            f"planned pts (max possible {rec_summary['max_possible_points']} pts), "
            f"{rec_summary['full_streak_170_weeks']} 170-pt weeks and {rec_summary['overshoot_points']} overshoot pts."
        )
    else:
        chosen_option = "best_achievable_alternative"
        rationale = str(best_alternative["honest_reason"])

    return {
        "chosen_option": chosen_option,
        "options_evaluated": options,
        "best_achievable_alternative": best_alternative,
        "rationale": rationale,
    }
