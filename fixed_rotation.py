"""Deterministic fixed monthly rotation calendar (Layer 1).

Single source of truth for the Xiaomi nine-account monthly rotation starting
June 2027 (2027-06) and continuing in strict cyclical order indefinitely:

    KIRTAN (A2) -> PANAK (A1) -> MAYUR (A3) -> DEV (A4) -> MAHENDRA (A5) ->
    HIRAL (A6) -> VIMAL (A7) -> VIKAS (A8) -> DHAVAL (A9) -> repeat

Monthly primary and backup roles are purely calendar-driven and never change due
to balances, earning forecasts, or optimization heuristics.
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Callable

ROTATION_START_YEAR = 2027
ROTATION_START_MONTH = 6
ROTATION_START_KEY = "2027-06"

CORE_ACCOUNT_IDS = (2, 1, 3, 4, 5, 6, 7, 8, 9)
ROTATION_ACCOUNT_IDS = CORE_ACCOUNT_IDS
ACCOUNT_IDS = CORE_ACCOUNT_IDS
ACCOUNT_DISPLAY_NAMES = {
    2: "KIRTAN",
    1: "PANAK",
    3: "MAYUR",
    4: "DEV",
    5: "MAHENDRA",
    6: "HIRAL",
    7: "VIMAL",
    8: "VIKAS",
    9: "DHAVAL",
}

TARGET_POINTS = 5000
TARGET_AIM_DAY = 7
TARGET_WINDOW_DAYS = 14


def account_display_name(account_id: int, prefix: str = "Account") -> str:
    """Return the visible account label while keeping numeric IDs stable."""
    return ACCOUNT_DISPLAY_NAMES.get(account_id, f"{prefix} {account_id}")


def add_months(first_day: date, months: int) -> date:
    """Add ``months`` calendar months and return the first day of that month."""
    month_index = first_day.year * 12 + (first_day.month - 1) + int(months)
    year, month0 = divmod(month_index, 12)
    return date(year, month0 + 1, 1)


def _validate_year_month(year: int, month: int) -> None:
    if type(year) is not int or year < 1:
        raise ValueError(f"year must be a positive integer, got {year!r}")
    if type(month) is not int or not 1 <= month <= 12:
        raise ValueError(f"month must be an integer between 1 and 12, got {month!r}")


def get_monthly_assignment(
    year: int,
    month: int,
    *,
    target_points: int = TARGET_POINTS,
) -> dict[str, Any]:
    """Return the fixed Layer 1 monthly role assignment for any ``(year, month)``.

    Months strictly prior to June 2027 return ``status="NOT_STARTED"`` with
    ``None`` primary/backup IDs. Months from ``2027-06`` onward compute roles
    directly modulo 9, supporting 2027..2127 and indefinitely beyond.
    """
    _validate_year_month(year, month)
    if type(target_points) is not int or target_points <= 0:
        raise ValueError(f"target_points must be a positive integer, got {target_points!r}")

    month_start = date(year, month, 1)
    month_key = month_start.strftime("%Y-%m")
    aim_date = month_start + timedelta(days=TARGET_AIM_DAY - 1)
    window_end = month_start + timedelta(days=TARGET_WINDOW_DAYS - 1)

    if (year, month) < (ROTATION_START_YEAR, ROTATION_START_MONTH):
        return {
            "status": "NOT_STARTED",
            "rotation_started": False,
            "rotation_start": ROTATION_START_KEY,
            "month": month_key,
            "year": year,
            "month_number": month,
            "offset_from_start": None,
            "rotation_index": None,
            "primary_account_id": None,
            "primary_label": None,
            "backup_account_id": None,
            "backup_label": None,
            "target_points": target_points,
            "aim_day": TARGET_AIM_DAY,
            "window_days": TARGET_WINDOW_DAYS,
            "aim_date": aim_date.isoformat(),
            "window_start": month_start.isoformat(),
            "window_end": window_end.isoformat(),
        }

    offset = (year - ROTATION_START_YEAR) * 12 + (month - ROTATION_START_MONTH)
    count = len(ROTATION_ACCOUNT_IDS)
    primary_index = offset % count
    backup_index = (primary_index + 1) % count
    primary_id = ROTATION_ACCOUNT_IDS[primary_index]
    backup_id = ROTATION_ACCOUNT_IDS[backup_index]

    return {
        "status": "ASSIGNED",
        "rotation_started": True,
        "rotation_start": ROTATION_START_KEY,
        "month": month_key,
        "year": year,
        "month_number": month,
        "offset_from_start": offset,
        "rotation_index": primary_index,
        "primary_account_id": primary_id,
        "primary_label": account_display_name(primary_id),
        "backup_account_id": backup_id,
        "backup_label": account_display_name(backup_id),
        "target_points": target_points,
        "aim_day": TARGET_AIM_DAY,
        "window_days": TARGET_WINDOW_DAYS,
        "aim_date": aim_date.isoformat(),
        "window_start": month_start.isoformat(),
        "window_end": window_end.isoformat(),
    }


def next_responsibility_month(
    account_id: int,
    as_of_date: date,
    *,
    target_points: int = TARGET_POINTS,
) -> dict[str, Any]:
    """Return an account's own current and upcoming Layer 1 monthly responsibilities.

    An account's upcoming responsibility month is the earliest month (whose
    day-14 window has not yet closed, starting no earlier than 2027-06) in
    which it holds ``PRIMARY`` or ``BACKUP``.
    """
    if account_id not in ROTATION_ACCOUNT_IDS:
        raise ValueError(f"Unknown rotation account_id: {account_id!r}")
    if not isinstance(as_of_date, date):
        raise ValueError(f"as_of_date must be a date, got {as_of_date!r}")

    current_assignment = get_monthly_assignment(
        as_of_date.year, as_of_date.month, target_points=target_points
    )
    current_role: str | None = None
    if current_assignment["rotation_started"]:
        if current_assignment["primary_account_id"] == account_id:
            current_role = "PRIMARY"
        elif current_assignment["backup_account_id"] == account_id:
            current_role = "BACKUP"

    start_anchor = date(ROTATION_START_YEAR, ROTATION_START_MONTH, 1)
    as_of_month = date(as_of_date.year, as_of_date.month, 1)
    if as_of_month < start_anchor:
        search_start = start_anchor
    elif as_of_date.day <= TARGET_WINDOW_DAYS:
        search_start = as_of_month
    else:
        search_start = add_months(as_of_month, 1)

    next_primary: dict[str, Any] | None = None
    next_backup: dict[str, Any] | None = None
    next_overall: dict[str, Any] | None = None
    next_role: str | None = None

    cycle_span = len(ROTATION_ACCOUNT_IDS)
    for step in range(cycle_span + 1):
        candidate_month = add_months(search_start, step)
        assignment = get_monthly_assignment(
            candidate_month.year, candidate_month.month, target_points=target_points
        )
        if assignment["primary_account_id"] == account_id and next_primary is None:
            next_primary = assignment
            if next_overall is None:
                next_overall = assignment
                next_role = "PRIMARY"
        if assignment["backup_account_id"] == account_id and next_backup is None:
            next_backup = assignment
            if next_overall is None:
                next_overall = assignment
                next_role = "BACKUP"
        if next_primary is not None and next_backup is not None:
            break

    assert next_overall is not None and next_primary is not None and next_backup is not None
    return {
        "account_id": account_id,
        "label": account_display_name(account_id),
        "as_of_date": as_of_date.isoformat(),
        "current_month": current_assignment["month"],
        "current_month_role": current_role,
        "current_window_open": as_of_date.day <= TARGET_WINDOW_DAYS,
        "responsibility_month": next_overall["month"],
        "responsibility_role": next_role,
        "aim_date": next_overall["aim_date"],
        "window_start": next_overall["window_start"],
        "window_end": next_overall["window_end"],
        "next_primary_month": next_primary["month"],
        "next_primary_aim_date": next_primary["aim_date"],
        "next_primary_window_end": next_primary["window_end"],
        "next_backup_month": next_backup["month"],
        "next_backup_aim_date": next_backup["aim_date"],
        "next_backup_window_end": next_backup["window_end"],
    }


def _assess_role_member(
    account_id: int,
    role: str,
    state: dict[str, Any],
    assignment: dict[str, Any],
    today: date,
    *,
    account_operational_fn: Callable[[int, dict[str, Any]], tuple[bool, list[str]]],
    account_verification_fn: Callable[[int, dict[str, Any]], tuple[bool, str]] | None = None,
    account_balance_fact_fn: Callable[[dict[str, Any], date], tuple[int | None, date | None, bool, bool]] | None = None,
    target_points: int,
) -> dict[str, Any]:
    """Assess one member's operational usability, session verification, and verified actual balance independently."""
    accounts = state.get("accounts", {}) if isinstance(state, dict) else {}
    account_state = accounts.get(str(account_id), {})
    if not isinstance(account_state, dict):
        account_state = {}

    usable, blockers = account_operational_fn(account_id, state)
    if account_verification_fn is not None:
        session_verified, session_status = account_verification_fn(account_id, state)
    else:
        session_verified = bool(
            usable and account_state.get("session_health") == "healthy"
        )
        session_status = "VERIFIED" if session_verified else (blockers[0] if blockers else "UNVERIFIED")

    if account_balance_fact_fn is not None:
        balance, observed_on, balance_is_fresh, unattributed_decrease = account_balance_fact_fn(
            account_state, today
        )
    else:
        raw_points = account_state.get("last_known_points")
        balance = raw_points if type(raw_points) is int and raw_points >= 0 else None
        observed_on = None
        raw_ts = account_state.get("points_updated_utc")
        if isinstance(raw_ts, str) and len(raw_ts.strip()) >= 10:
            try:
                observed_on = date.fromisoformat(raw_ts.strip()[:10])
            except ValueError:
                observed_on = None
        age = (today - observed_on).days if observed_on is not None else None
        balance_is_fresh = balance is not None and age is not None and -1 <= age <= 7
        unattributed_decrease = False

    verified_actual_balance = (
        balance if (balance is not None and balance_is_fresh and not unattributed_decrease) else None
    )
    remaining = max(0, target_points - balance) if balance is not None else None
    verified_target_ready = (
        verified_actual_balance is not None and verified_actual_balance >= target_points
    )
    target_reached = verified_target_ready

    aim_date = date.fromisoformat(assignment["aim_date"])
    window_end = date.fromisoformat(assignment["window_end"])
    overdue_past_aim = today > aim_date and not target_reached
    overdue_past_deadline = today > window_end and not target_reached

    return {
        "account_id": account_id,
        "label": account_display_name(account_id),
        "role": role,
        "operationally_usable": bool(usable),
        "operational_blockers": list(blockers),
        "session_verified": bool(session_verified),
        "session_verification_status": session_status,
        "observed_balance": balance,
        "verified_actual_balance": verified_actual_balance,
        "balance_observed_on": observed_on.isoformat() if observed_on else None,
        "balance_is_fresh": bool(balance_is_fresh),
        "unattributed_decrease": bool(unattributed_decrease),
        "remaining_points": remaining,
        "verified_target_ready": verified_target_ready,
        "target_reached": target_reached,
        "overdue_past_aim": overdue_past_aim,
        "overdue_past_deadline": overdue_past_deadline,
        "target_status": (
            "TARGET_REACHED"
            if target_reached
            else "OVERDUE_RECOVERY"
            if overdue_past_deadline
            else "PAST_AIM_RECOVERING"
            if overdue_past_aim
            else "IN_PROGRESS"
        ),
    }


def evaluate_monthly_slot_execution(
    year: int,
    month: int,
    state: dict[str, Any],
    today: date,
    *,
    account_operational_fn: Callable[[int, dict[str, Any]], tuple[bool, list[str]]],
    account_verification_fn: Callable[[int, dict[str, Any]], tuple[bool, str]] | None = None,
    account_balance_fact_fn: Callable[[dict[str, Any], date], tuple[int | None, date | None, bool, bool]] | None = None,
    target_points: int = TARGET_POINTS,
) -> dict[str, Any]:
    """Resolve runtime slot status strictly from fixed assignment + operational health + verified balance readiness.

    The calendar assignment never swaps due to balance, pace, or forecast.
    Only genuine operational blockers on the primary may activate the
    designated backup for that month, without touching any other account.
    """
    assignment = get_monthly_assignment(year, month, target_points=target_points)
    if not assignment["rotation_started"]:
        first_assignment = get_monthly_assignment(
            ROTATION_START_YEAR, ROTATION_START_MONTH, target_points=target_points
        )
        return {
            **assignment,
            "slot_status": "NOT_STARTED",
            "slot_execution_readiness": "NOT_STARTED",
            "active_account_id": None,
            "active_label": None,
            "active_role": None,
            "active_has_verified_target_balance": False,
            "backup_activated": False,
            "backup_activation_reason": None,
            "backup_has_verified_target_balance": False,
            "blocked_reason": None,
            "primary_assessment": None,
            "backup_assessment": None,
            "next_scheduled_assignment": first_assignment,
        }

    primary_id = int(assignment["primary_account_id"])
    backup_id = int(assignment["backup_account_id"])
    primary_assessment = _assess_role_member(
        primary_id,
        "PRIMARY",
        state,
        assignment,
        today,
        account_operational_fn=account_operational_fn,
        account_verification_fn=account_verification_fn,
        account_balance_fact_fn=account_balance_fact_fn,
        target_points=target_points,
    )
    backup_assessment = _assess_role_member(
        backup_id,
        "BACKUP",
        state,
        assignment,
        today,
        account_operational_fn=account_operational_fn,
        account_verification_fn=account_verification_fn,
        account_balance_fact_fn=account_balance_fact_fn,
        target_points=target_points,
    )

    if primary_assessment["operationally_usable"]:
        slot_status = "PRIMARY_ACTIVE"
        active_id: int | None = primary_id
        active_role: str | None = "PRIMARY"
        backup_activated = False
        backup_reason: list[str] | None = None
        blocked_reason: str | None = None
        active_ready = bool(
            primary_assessment["session_verified"] and primary_assessment["verified_target_ready"]
        )
        exec_readiness = (
            "PRIMARY_VERIFIED_READY"
            if active_ready
            else "PRIMARY_OPERATIONAL_BUILDING_OR_UNVERIFIED"
        )
    elif backup_assessment["operationally_usable"]:
        slot_status = "BACKUP_ACTIVATED"
        active_id = backup_id
        active_role = "BACKUP"
        backup_activated = True
        backup_reason = list(primary_assessment["operational_blockers"])
        blocked_reason = None
        active_ready = bool(
            backup_assessment["session_verified"] and backup_assessment["verified_target_ready"]
        )
        exec_readiness = (
            "BACKUP_VERIFIED_TARGET_READY"
            if active_ready
            else "BACKUP_OPERATIONAL_BELOW_TARGET"
        )
    else:
        slot_status = "BLOCKED"
        active_id = None
        active_role = None
        backup_activated = False
        backup_reason = None
        blocked_reason = "PRIMARY_AND_BACKUP_OPERATIONALLY_BLOCKED"
        active_ready = False
        exec_readiness = "BLOCKED"

    return {
        **assignment,
        "slot_status": slot_status,
        "slot_execution_readiness": exec_readiness,
        "active_account_id": active_id,
        "active_label": account_display_name(active_id) if active_id is not None else None,
        "active_role": active_role,
        "active_has_verified_target_balance": active_ready,
        "backup_activated": backup_activated,
        "backup_activation_reason": backup_reason,
        "backup_has_verified_target_balance": bool(
            backup_assessment["session_verified"] and backup_assessment["verified_target_ready"]
        ),
        "blocked_reason": blocked_reason,
        "primary_assessment": primary_assessment,
        "backup_assessment": backup_assessment,
    }


def build_rotation_schedule_summary(
    state: dict[str, Any],
    today: date,
    *,
    account_operational_fn: Callable[[int, dict[str, Any]], tuple[bool, list[str]]],
    account_verification_fn: Callable[[int, dict[str, Any]], tuple[bool, str]] | None = None,
    account_balance_fact_fn: Callable[[dict[str, Any], date], tuple[int | None, date | None, bool, bool]] | None = None,
    target_points: int = TARGET_POINTS,
    months_ahead: int = 12,
) -> list[dict[str, Any]]:
    """Build deterministic fixed-rotation schedule entries for the next ``months_ahead`` months."""
    start_month = max(
        date(ROTATION_START_YEAR, ROTATION_START_MONTH, 1),
        date(today.year, today.month, 1),
    )
    entries: list[dict[str, Any]] = []
    for step in range(max(1, int(months_ahead))):
        slot_month = add_months(start_month, step)
        entries.append(
            evaluate_monthly_slot_execution(
                slot_month.year,
                slot_month.month,
                state,
                today,
                account_operational_fn=account_operational_fn,
                account_verification_fn=account_verification_fn,
                account_balance_fact_fn=account_balance_fact_fn,
                target_points=target_points,
            )
        )
    return entries
