"""Deterministic weekly Xiaomi claim pacing with streak-bonus protection.

The module deliberately contains pure planning logic. It never connects to Xiaomi
or clicks anything; claim.py remains the only component allowed to perform a
verified check-in.
"""
from __future__ import annotations

import math
from datetime import date, timedelta
from typing import Any

DAILY_POINTS = 10
SEVENTH_DAY_BONUS = 100
BONUS_DAY_TOTAL = DAILY_POINTS + SEVENTH_DAY_BONUS
MAX_STREAK_DAYS = 7
MIN_WEEKLY_POINTS = 10
SLOWEST_MAX_WEEKLY_POINTS = 60
FASTEST_WEEKLY_POINTS = 170
HIGH_SPEED_INCREMENT = FASTEST_WEEKLY_POINTS - SLOWEST_MAX_WEEKLY_POINTS
PACE_BUFFER_RATIO = 1.03
HISTORY_LIMIT = 70

# Claim days within an ISO week (Monday=0). Lower tiers deliberately insert
# gaps so a slow plan does not blindly build a seven-day streak.
WEEKLY_PATTERNS: dict[int, tuple[int, ...]] = {
    10: (3,),
    20: (1, 5),
    30: (0, 3, 6),
    40: (0, 2, 4, 6),
    50: (0, 1, 3, 5, 6),
    60: (0, 1, 2, 4, 5, 6),
    170: (0, 1, 2, 3, 4, 5, 6),
}


def parse_day(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10]) if value else None
    except (TypeError, ValueError):
        return None


def week_start(day: date) -> date:
    return day - timedelta(days=day.weekday())


def inclusive_required_rate(
    balance: int | None, target: int, today: date, deadline: date,
    buffer_ratio: float = PACE_BUFFER_RATIO,
) -> tuple[float, float, int]:
    """Return (raw rate, buffered rate, remaining days) through inclusive deadline."""
    try:
        points = max(0, int(balance or 0))
    except (TypeError, ValueError):
        points = 0
    remaining = max(0, int(target) - points)
    days_left = max(1, (deadline - today).days + 1)
    raw = remaining * 7.0 / days_left
    return round(raw, 1), round(raw * max(1.0, float(buffer_ratio)), 1), days_left


def _slow_tier(required_rate: float) -> int:
    rounded = int(math.ceil(max(float(MIN_WEEKLY_POINTS), required_rate) / 10.0) * 10)
    return min(SLOWEST_MAX_WEEKLY_POINTS, max(MIN_WEEKLY_POINTS, rounded))


def choose_weekly_tier(
    buffered_required_rate: float,
    high_speed_credit: float = 0.0,
    *,
    force_initial_max: bool = False,
) -> tuple[int, float, str]:
    """Choose a supported tier; use 60/170 alternation for needs between them.

    For a requirement above 60, the credit accumulator schedules enough 170
    weeks to offset 60-point weeks. It avoids pretending that 60 points/week
    can meet a 70-160 point requirement.
    """
    required = max(0.0, float(buffered_required_rate))
    credit = max(0.0, float(high_speed_credit))

    if required <= SLOWEST_MAX_WEEKLY_POINTS:
        tier = _slow_tier(required)
        # Earlier high-speed debt is cancelled once the current balance and
        # deadline no longer require it; do not carry obsolete urgency into
        # a later earning cycle.
        return tier, 0.0, f"minimum safe slow tier ({tier}/week); obsolete pace reserve cleared"

    if force_initial_max or required >= 150.0:
        return FASTEST_WEEKLY_POINTS, 0.0, "urgent deadline: maximum streak pace"

    credit += required - SLOWEST_MAX_WEEKLY_POINTS
    if credit >= HIGH_SPEED_INCREMENT:
        credit -= HIGH_SPEED_INCREMENT
        return FASTEST_WEEKLY_POINTS, round(credit, 1), "pace reserve requires a maximum-speed week"

    return SLOWEST_MAX_WEEKLY_POINTS, round(credit, 1), "pace reserve permits a deliberate slower week"


def _remaining_week_dates(today: date, days: tuple[int, ...]) -> list[str]:
    start = week_start(today)
    dates = [
        (start + timedelta(days=offset)).isoformat()
        for offset in days
        if start + timedelta(days=offset) >= today
    ]
    if not dates:
        dates = [today.isoformat()]
    return dates


def make_weekly_plan(
    account_state: dict[str, Any],
    today: date,
    deadline: date,
    target_points: int = 5000,
    *,
    force_rebuild: bool = False,
) -> dict[str, Any]:
    """Create one stable plan per ISO week and refresh only for emergency changes."""
    start = week_start(today)
    previous = account_state.get("adaptive_week_plan")
    if not isinstance(previous, dict):
        previous = {}

    try:
        balance = max(0, int(account_state.get("last_known_points") or 0))
    except (TypeError, ValueError):
        balance = 0

    raw_rate, buffered_rate, days_left = inclusive_required_rate(
        balance, target_points, today, deadline
    )

    previous_start = parse_day(previous.get("week_start"))
    previous_deadline = parse_day(previous.get("deadline"))
    current_tier = int(previous.get("tier", 0) or 0)
    controller = account_state.get("adaptive_pacing_controller")
    if not isinstance(controller, dict):
        controller = {}
    last_reward_event_at_replan = parse_day(
        previous.get("last_reward_event_date_at_replan")
    )
    reward_history = account_state.get("claim_reward_history", [])
    new_bonus_dates = []
    if isinstance(reward_history, list):
        for item in reward_history:
            if not isinstance(item, dict):
                continue
            reward_day = parse_day(item.get("date"))
            try:
                earned = int(item.get("earned_points", 0) or 0)
            except (TypeError, ValueError):
                continue
            if (
                reward_day is not None
                and reward_day < today
                and earned >= 100
                and (last_reward_event_at_replan is None or reward_day > last_reward_event_at_replan)
            ):
                new_bonus_dates.append(reward_day)
    seventh_day_bonus_replan = max(new_bonus_dates).isoformat() if new_bonus_dates else None
    try:
        last_planned_balance = int(previous.get("balance_at_last_replan", balance))
    except (TypeError, ValueError):
        last_planned_balance = balance
    material_balance_drop = balance <= last_planned_balance - 100
    fell_below_target = last_planned_balance >= target_points and balance < target_points
    emergency = (
        current_tier in WEEKLY_PATTERNS
        and current_tier < FASTEST_WEEKLY_POINTS
        and (
            buffered_rate >= 150.0
            or (days_left <= 21 and balance < target_points)
            or (material_balance_drop and balance < target_points)
        )
    )
    reached_target_midweek = balance >= target_points and current_tier not in (0, MIN_WEEKLY_POINTS)

    # Keep the week's allocation stable across the three daily retry runs.
    # Replan only on a new ISO week, material deadline change, explicit reset,
    # or an urgent move to maximum speed.
    reusable = (
        not force_rebuild
        and previous_start == start
        and previous_deadline == deadline
        and current_tier in WEEKLY_PATTERNS
        and not emergency
        and not fell_below_target
        and not reached_target_midweek
        and not seventh_day_bonus_replan
    )
    if reusable:
        plan = dict(previous)
        plan["raw_required_points_per_week"] = raw_rate
        plan["buffered_required_points_per_week"] = buffered_rate
        plan["shortfall_points_per_week"] = round(
            max(0.0, buffered_rate - FASTEST_WEEKLY_POINTS), 1
        )
        plan["capacity_status"] = (
            "MAXIMUM_INSUFFICIENT" if buffered_rate > FASTEST_WEEKLY_POINTS
            else "AT_MAXIMUM" if current_tier == FASTEST_WEEKLY_POINTS
            else "BUFFERED_PACE_FEASIBLE"
        )
        plan["balance_at_last_replan"] = balance
        account_state["adaptive_week_plan"] = plan
        return plan

    controller = dict(controller)
    credit = float(controller.get("high_speed_credit", 0.0) or 0.0)

    # New accounts without a saved Xiaomi streak must first be claimed today;
    # the manager's live diagnostic then captures the real streak before it
    # schedules any deliberate pause.
    has_snapshot = bool(account_state.get("xiaomi_streak_history"))
    force_initial_max = (
        not has_snapshot
        and buffered_rate > SLOWEST_MAX_WEEKLY_POINTS
        and days_left <= 300
    )
    if balance >= target_points:
        tier, next_credit, reason = MIN_WEEKLY_POINTS, 0.0, "target balance already held; maintenance claim"
    else:
        tier, next_credit, reason = choose_weekly_tier(
            buffered_rate, credit, force_initial_max=force_initial_max
        )

    if emergency:
        tier = FASTEST_WEEKLY_POINTS
        next_credit = 0.0
        reason = "emergency acceleration: projected deadline risk"

    claim_dates = _remaining_week_dates(today, WEEKLY_PATTERNS[tier])
    valid_reward_dates = [
        parse_day(item.get("date"))
        for item in reward_history
        if isinstance(item, dict) and parse_day(item.get("date")) is not None
    ] if isinstance(reward_history, list) else []
    latest_reward_event_day = max(valid_reward_dates, default=None)
    plan = {
        "week_start": start.isoformat(),
        "deadline": deadline.isoformat(),
        "tier": tier,
        "planned_claim_days": len(WEEKLY_PATTERNS[tier]),
        "planned_claim_dates": claim_dates,
        "raw_required_points_per_week": raw_rate,
        "buffered_required_points_per_week": buffered_rate,
        "high_speed_credit_after_plan": round(next_credit, 1),
        "balance_at_last_replan": balance,
        "created_on": today.isoformat(),
        "last_reward_event_date_at_replan": (
            latest_reward_event_day.isoformat() if latest_reward_event_day else None
        ),
        "reason": (
            f"{reason}; recalculated after seventh-day reward on {seventh_day_bonus_replan}"
            if seventh_day_bonus_replan else reason
        ),
        "capacity_status": (
            "MAXIMUM_INSUFFICIENT" if buffered_rate > FASTEST_WEEKLY_POINTS
            else "AT_MAXIMUM" if tier == FASTEST_WEEKLY_POINTS
            else "BUFFERED_PACE_FEASIBLE"
        ),
        "shortfall_points_per_week": round(max(0.0, buffered_rate - FASTEST_WEEKLY_POINTS), 1),
        "version": 1,
    }
    controller = dict(controller)
    controller["high_speed_credit"] = round(next_credit, 1)
    controller["last_plan_week_start"] = start.isoformat()
    controller["last_plan_tier"] = tier
    account_state["adaptive_pacing_controller"] = controller
    account_state["adaptive_week_plan"] = plan
    return plan


def latest_streak_snapshot(account_state: dict[str, Any]) -> dict[str, Any] | None:
    history = account_state.get("xiaomi_streak_history", [])
    if not isinstance(history, list) or not history:
        return None
    valid = [item for item in history if isinstance(item, dict) and parse_day(item.get("date"))]
    if not valid:
        return None
    valid.sort(key=lambda item: str(item.get("date")))
    return valid[-1]


def is_seventh_day_bonus_due(account_state: dict[str, Any], today: date) -> bool:
    """True only when Xiaomi's observed state proves today's seventh claim is due."""
    snapshot = latest_streak_snapshot(account_state)
    if not snapshot:
        return False
    observed = parse_day(snapshot.get("date"))
    try:
        streak = int(snapshot.get("streak"))
    except (TypeError, ValueError):
        return False
    signed = snapshot.get("has_signed_today")
    if observed == today and signed is False and streak == 6:
        return True
    if observed == today - timedelta(days=1) and signed is True and streak == 6:
        return True
    return False


def weekly_reward_points(account_state: dict[str, Any], today: date) -> int:
    start = week_start(today)
    history = account_state.get("claim_reward_history", [])
    if not isinstance(history, list):
        return 0
    total = 0
    for item in history:
        if not isinstance(item, dict):
            continue
        day = parse_day(item.get("date"))
        if day is None or not start <= day <= today:
            continue
        try:
            total += max(0, int(item.get("earned_points", 0)))
        except (TypeError, ValueError):
            continue
    return total


def weekly_claimed_days(account_state: dict[str, Any], today: date) -> set[str]:
    start = week_start(today)
    history = account_state.get("xiaomi_streak_history", [])
    claimed: set[str] = set()
    if isinstance(history, list):
        for item in history:
            if not isinstance(item, dict):
                continue
            day = parse_day(item.get("date"))
            if day is not None and start <= day <= today and item.get("has_signed_today") is True:
                claimed.add(day.isoformat())
    return claimed


def daily_claim_decision(
    account_state: dict[str, Any], today: date, plan: dict[str, Any]
) -> dict[str, Any]:
    """Choose claim/monitor for today, always protecting a verified seventh-day bonus."""
    snapshot = latest_streak_snapshot(account_state)
    observed = parse_day(snapshot.get("date")) if snapshot else None
    if snapshot and observed == today and snapshot.get("has_signed_today") is True:
        return {
            "action": "monitor",
            "reason": "Xiaomi already confirms today's check-in",
            "bonus_protected": False,
        }

    if is_seventh_day_bonus_due(account_state, today):
        return {
            "action": "claim",
            "reason": "SEVENTH_DAY_BONUS_PROTECTED: complete the six-day streak for +110 today",
            "bonus_protected": True,
        }

    # Unknown or stale streak data is never used to justify a deliberate pause.
    # Run a safe claim/inspection; the live claim gate still refuses uncertain DOM.
    if snapshot is None:
        return {
            "action": "claim",
            "reason": "initial streak observation missing; claim rather than risk losing a bonus",
            "bonus_protected": False,
        }
    if observed is None or observed < today - timedelta(days=1):
        return {
            "action": "claim",
            "reason": "streak observation is stale; resume safely until Xiaomi status is refreshed",
            "bonus_protected": False,
        }

    earned = weekly_reward_points(account_state, today)
    try:
        tier = int(plan.get("tier", MIN_WEEKLY_POINTS))
    except (TypeError, ValueError):
        tier = MIN_WEEKLY_POINTS
    tier = tier if tier in WEEKLY_PATTERNS else MIN_WEEKLY_POINTS

    if tier < FASTEST_WEEKLY_POINTS and earned >= tier:
        return {
            "action": "monitor",
            "reason": f"weekly target reached ({earned}/{tier}); conserve claims after bonus checks",
            "bonus_protected": False,
        }

    planned_dates = plan.get("planned_claim_dates", [])
    if isinstance(planned_dates, list) and today.isoformat() in planned_dates:
        return {
            "action": "claim",
            "reason": f"weekly pace plan: {tier} points/week",
            "bonus_protected": False,
        }

    claimed_days = weekly_claimed_days(account_state, today)
    if not claimed_days and today >= week_start(today) + timedelta(days=5):
        return {
            "action": "claim",
            "reason": "weekly minimum safeguard: ensure at least one successful claim this week",
            "bonus_protected": False,
        }

    # Catch up any missed planned days at the end of the week without allowing
    # a deliberate pause to override an imminent seventh-day bonus.
    remaining_dates = [
        parse_day(value) for value in planned_dates
        if parse_day(value) is not None and parse_day(value) >= today
    ]
    if not remaining_dates and earned < tier and today >= week_start(today) + timedelta(days=5):
        return {
            "action": "claim",
            "reason": "weekly pace catch-up after a missed scheduled day",
            "bonus_protected": False,
        }

    return {
        "action": "monitor",
        "reason": f"planned rest day; weekly target {tier}, earned {earned}",
        "bonus_protected": False,
    }


def record_streak_observation(
    account_state: dict[str, Any],
    today: date,
    has_signed_today: bool | None,
    streak: int | None,
    source: str | None,
) -> None:
    if has_signed_today is None or streak is None or not 0 <= int(streak) <= MAX_STREAK_DAYS:
        return
    history = account_state.setdefault("xiaomi_streak_history", [])
    if not isinstance(history, list):
        history = []
    item = {
        "date": today.isoformat(),
        "has_signed_today": bool(has_signed_today),
        "streak": int(streak),
        "source": source or "unknown",
    }
    existing_index = next(
        (index for index, value in enumerate(history)
         if isinstance(value, dict) and value.get("date") == today.isoformat()),
        None,
    )
    if existing_index is None:
        history.append(item)
    else:
        previous = history[existing_index]
        # Never replace positive same-day completion evidence with a stale
        # "not signed" response from a queued retry.
        if previous.get("has_signed_today") is True and not item["has_signed_today"]:
            item["has_signed_today"] = True
            item["streak"] = max(int(previous.get("streak", 0) or 0), item["streak"])
            item["source"] = previous.get("source", item["source"])
        history[existing_index] = item
    history.sort(key=lambda value: str(value.get("date", "")) if isinstance(value, dict) else "")
    history = history[-HISTORY_LIMIT:]
    account_state["xiaomi_streak_history"] = history
    saved_today = next(
        (value for value in history
         if isinstance(value, dict) and value.get("date") == today.isoformat()),
        item,
    )
    account_state["xiaomi_has_signed_today"] = bool(saved_today.get("has_signed_today"))
    account_state["xiaomi_streak"] = int(saved_today.get("streak", streak))
    account_state["xiaomi_streak_observed_on"] = today.isoformat()
    account_state["xiaomi_streak_source"] = saved_today.get("source", source or "unknown")


def record_claim_reward(
    account_state: dict[str, Any],
    today: date,
    has_signed_today: bool | None,
    streak: int | None,
    *,
    actual_balance_delta: int | None = None,
    streak_before_click: int | None = None,
) -> int | None:
    """Record once per day; prefer wallet delta and infer +110 from seventh day evidence."""
    if has_signed_today is not True:
        return None
    history = account_state.setdefault("claim_reward_history", [])
    if not isinstance(history, list):
        history = []
    existing = next(
        (item for item in history
         if isinstance(item, dict) and item.get("date") == today.isoformat()),
        None,
    )
    if existing:
        return int(existing.get("earned_points", 0) or 0)

    reward = None
    prior = latest_streak_snapshot(account_state)
    prior_day = parse_day(prior.get("date")) if prior else None
    prior_streak = None
    if prior:
        try:
            prior_streak = int(prior.get("streak"))
        except (TypeError, ValueError):
            pass

    # A verified sixth-day-to-seventh-day transition outranks an early/stale
    # wallet refresh: Xiaomi's +100 bonus may post a little after the +10 daily.
    bonus_evidence = (
        streak_before_click == 6
        or streak == 7
        or (
            prior_day == today - timedelta(days=1)
            and prior and prior.get("has_signed_today") is True
            and prior_streak == 6
        )
    )
    if bonus_evidence:
        reward = BONUS_DAY_TOTAL
    elif actual_balance_delta is not None and 100 <= int(actual_balance_delta) <= 120:
        reward = int(actual_balance_delta)
    elif actual_balance_delta is not None and 5 <= int(actual_balance_delta) <= 20:
        reward = int(actual_balance_delta)
    else:
        reward = DAILY_POINTS

    history.append({
        "date": today.isoformat(),
        "earned_points": reward,
        "streak": streak,
        "source": "wallet_delta" if actual_balance_delta is not None else "streak_model",
    })
    history.sort(key=lambda value: str(value.get("date", "")) if isinstance(value, dict) else "")
    account_state["claim_reward_history"] = history[-HISTORY_LIMIT:]
    return reward


def build_rolling_month_calendar(
    first_month: date,
    account_order: list[int] | tuple[int, ...],
    months: int = 120,
    target_day: int = 7,
    window_days: int = 14,
) -> list[dict[str, Any]]:
    """Generate a long-range view; scheduling remains algorithmic beyond this horizon."""
    if not account_order:
        return []
    rows: list[dict[str, Any]] = []
    for offset in range(max(1, int(months))):
        month_index = first_month.year * 12 + first_month.month - 1 + offset
        year, month_zero = divmod(month_index, 12)
        month = date(year, month_zero + 1, 1)
        target = date(month.year, month.month, min(max(1, target_day), 28))
        rows.append({
            "month": month.strftime("%Y-%m"),
            "account_id": int(account_order[offset % len(account_order)]),
            "target_day": target.isoformat(),
            "window_start": month.isoformat(),
            "window_end": (month + timedelta(days=max(1, window_days) - 1)).isoformat(),
        })
    return rows
