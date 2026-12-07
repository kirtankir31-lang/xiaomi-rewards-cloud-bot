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
