#!/usr/bin/env python3
"""Single sequential manager for Xiaomi accounts in the fixed 2,1,3-9 order.

This module deliberately does not import claim.py. Each account runs in a fresh
subprocess with only that account's storage-state secret mapped to the generic
MI_STORAGE_STATE_B64 variable expected by claim.py.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import random
import re
import shutil
import statistics
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, date, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import adaptive_streak_planner as adaptive_planner

import mi_points_ledger

ROOT = Path(__file__).resolve().parent
CLAIM_SCRIPT = ROOT / "claim.py"
STATE_FILE = ROOT / "data" / "multi_account_state.json"
ARTIFACTS_DIR = ROOT / "artifacts"
MANAGER_ARTIFACTS_DIR = ARTIFACTS_DIR / "multi-account"
try:
    IST = ZoneInfo("Asia/Kolkata")
except ZoneInfoNotFoundError:
    # Windows fallback when the optional IANA timezone database is unavailable.
    IST = timezone(timedelta(hours=5, minutes=30), name="IST")
# Preserve the nine-account roster and rotation data for planning/audit.
# Runtime guards keep all Xiaomi browser access paused until a reviewed release.
CORE_ACCOUNT_IDS = (2, 1, 3, 4, 5, 6, 7, 8, 9)
ACCOUNT_IDS = CORE_ACCOUNT_IDS
ROTATION_ACCOUNT_IDS = CORE_ACCOUNT_IDS
PARKED_ACCOUNT_IDS = ()
ACCOUNT_DISPLAY_NAMES = {2: "KIRTAN", 1: "PANAK", 3: "MAYUR", 4: "DEV", 5: "MAHENDRA", 6: "HIRAL", 7: "VIMAL", 8: "VIKAS", 9: "DHAVAL"}


def account_display_name(account_id: int, prefix: str = "Account") -> str:
    """Return the visible name while keeping numeric account IDs stable."""
    return ACCOUNT_DISPLAY_NAMES.get(account_id, f"{prefix} {account_id}")


def env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def adaptive_claims_release_authorized() -> bool:
    """Require explicit owner release AND written Xiaomi permission for automated use."""
    return (
        env_bool("XIAOMI_ADAPTIVE_CLAIMS_RELEASED", False)
        and env_bool("XIAOMI_AUTOMATION_TERMS_CONFIRMED", False)
    )


def account_annual_credit_budget(
    account_state: dict[str, Any],
    today: date,
    required_credit_points: int = mi_points_ledger.MAX_DAILY_FIRE_CREDIT,
) -> dict[str, Any]:
    """Return the annual-cap budget for the exact required points."""
    if required_credit_points > mi_points_ledger.ANNUAL_ACCUMULATION_CAP:
        return {
            "allowed": False,
            "status": "CROSS_YEAR_STREAK_COMMITMENT_UNVERIFIED",
            "required_credit_points": required_credit_points,
        }
    mi_points_ledger.ensure_account_ledger(account_state, today)
    return mi_points_ledger.annual_claim_budget(
        account_state,
        today=today,
        required_credit_points=required_credit_points,
    )


def account_refill_budget_available(
    account_state: dict[str, Any], today: date, target_points: int
) -> bool:
    """A ready balance needs no new credits; a below-target balance needs its full refill gap."""
    try:
        balance = max(0, int(account_state.get("last_known_points") or 0))
    except (TypeError, ValueError):
        balance = 0
    if balance >= target_points:
        return True
    required = max(1, int(target_points) - balance)
    return bool(
        account_annual_credit_budget(
            account_state, today, required_credit_points=required
        ).get("allowed")
    )


def account_projected_balance_at_month_start(
    account_state: dict[str, Any], today: date, target_month: date,
    target_points: int,
) -> dict[str, Any]:
    """Project valid wallet lots across the full 1–14 target window."""
    try:
        current_balance = max(0, int(account_state.get("last_known_points") or 0))
    except (TypeError, ValueError):
        current_balance = 0

    observed_on = points_balance_observed_on(account_state)
    if observed_on != today:
        return {
            "verified": False,
            "status": "BALANCE_SNAPSHOT_STALE",
            "observed_on": observed_on.isoformat() if observed_on else None,
            "projected_valid_points": None,
            "projected_valid_points_at_window_end": None,
            "points_expired_before_window": None,
            "points_expiring_during_window": None,
            "window_projection_verified": False,
        }

    current_month = date(today.year, today.month, 1)
    target_month_start = date(target_month.year, target_month.month, 1)
    target_window_end = target_month_start + timedelta(days=TARGET_WINDOW_DAYS - 1)

    if (
        target_month_start == current_month
        and today <= target_window_end
        and current_balance >= target_points
        and points_balance_observed_on(account_state) == today
    ):
        # The live wallet itself proves the account is ready today. It does not
        # promise the same balance will survive through day 14.
        return {
            "verified": True,
            "status": "LIVE_BALANCE_OBSERVED_IN_ACTIVE_WINDOW",
            "projected_valid_points": current_balance,
            "projected_valid_points_at_window_end": None,
            "points_expired_before_window": 0,
            "points_expiring_during_window": None,
            "expiry_confidence": "LIVE_XIAOMI_BALANCE",
            "projection_date": today.isoformat(),
            "window_end_date": target_window_end.isoformat(),
            "window_projection_verified": False,
        }

    projection_start = max(today, target_month_start)
    start_projection = mi_points_ledger.projected_valid_point_balance(
        account_state, as_of=projection_start
    )
    end_projection = mi_points_ledger.projected_valid_point_balance(
        account_state, as_of=target_window_end
    )
    if not start_projection.get("verified") or not end_projection.get("verified"):
        failed = start_projection if not start_projection.get("verified") else end_projection
        return {
            **failed,
            "verified": False,
            "projected_valid_points": None,
            "projected_valid_points_at_window_end": None,
            "points_expired_before_window": None,
            "points_expiring_during_window": None,
            "projection_date": projection_start.isoformat(),
            "window_end_date": target_window_end.isoformat(),
            "window_projection_verified": False,
        }

    start_balance = max(0, int(start_projection.get("projected_valid_points") or 0))
    end_balance = max(0, int(end_projection.get("projected_valid_points") or 0))
    confidence_values = {
        str(start_projection.get("expiry_confidence") or "UNKNOWN"),
        str(end_projection.get("expiry_confidence") or "UNKNOWN"),
    }
    confidence = (
        "EXACT_OWNER_RECONCILED"
        if confidence_values == {"EXACT_OWNER_RECONCILED"}
        else "ESTIMATED"
        if confidence_values == {"ESTIMATED"}
        else "MIXED_EXACT_AND_ESTIMATED"
        if confidence_values <= {
            "EXACT_OWNER_RECONCILED", "ESTIMATED", "MIXED_EXACT_AND_ESTIMATED"
        }
        else "UNKNOWN"
    )
    return {
        "verified": True,
        "status": "EXPIRY_ADJUSTED_WINDOW_PROJECTION",
        "projected_valid_points": start_balance,
        "projected_valid_points_at_window_end": end_balance,
        "points_expired_before_window": start_projection.get("points_expired_by_date", 0),
        "points_expiring_during_window": max(0, start_balance - end_balance),
        "expiry_confidence": confidence,
        "projection_date": projection_start.isoformat(),
        "window_end_date": target_window_end.isoformat(),
        "window_projection_verified": True,
    }


def diagnostic_preflight_release_allowed(
    account_state: dict[str, Any],
    today: date,
    global_release: bool,
    required_credit_points: int = mi_points_ledger.MAX_DAILY_FIRE_CREDIT,
) -> bool:
    """Only the explicit global release controls whether a fresh diagnostic may lead to a click.

    The annual-credit and point-lot ledgers govern point accounting and forecasts;
    they do not suppress a user-authorized Daily Fire check-in attempt.
    """
    return bool(global_release)


def positive_int_env(name: str, default: int, minimum: int = 1) -> int:
    try:
        value = int(os.getenv(name, str(default)).strip())
        return value if value >= minimum else default
    except (TypeError, ValueError):
        return default


def load_state() -> dict[str, Any]:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    if not STATE_FILE.exists():
        return {"version": 1, "accounts": {}, "monthly_reminders": {}}
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("state root must be an object")
        data.setdefault("version", 1)
        data.setdefault("accounts", {})
        data.setdefault("monthly_reminders", {})
        if not isinstance(data["accounts"], dict):
            data["accounts"] = {}
        if not isinstance(data["monthly_reminders"], dict):
            data["monthly_reminders"] = {}
        return data
    except Exception as exc:
        # Do not overwrite an unreadable state file; fail safely for this run.
        raise RuntimeError(f"Cannot read {STATE_FILE}: {type(exc).__name__}: {exc}") from exc


def save_state(state: dict[str, Any]) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    temp_path = STATE_FILE.with_suffix(".json.tmp")
    temp_path.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    temp_path.replace(STATE_FILE)


def account_configuration(account_id: int) -> tuple[str, bool]:
    secret_name = f"MI_STORAGE_STATE_ACCOUNT{account_id}_B64"
    enabled_name = f"ENABLE_DAILY_CLAIM_ACCOUNT{account_id}"
    storage_state_b64 = os.getenv(secret_name, "").strip()
    # Fail closed: new sessions remain read-only until explicitly enabled.
    enabled = env_bool(enabled_name, False)
    return storage_state_b64, enabled


def parse_diagnostic(path: Path) -> dict[str, str]:
    parsed: dict[str, str] = {}
    if not path.exists():
        return parsed
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            if re.fullmatch(r"[a-zA-Z0-9_]+", key):
                parsed[key] = value.strip()
    except OSError:
        pass
    return parsed


def parse_points(value: str | int | None) -> int | None:
    """Parse a complete non-negative wallet integer, never a number embedded in error text."""
    if type(value) is int:
        return value if value >= 0 else None
    if not isinstance(value, str):
        return None
    text_value = value.strip()
    if not re.fullmatch(r"(?:\d+|\d{1,3}(?:,\d{3})+)", text_value):
        return None
    try:
        return int(text_value.replace(",", ""))
    except ValueError:
        return None


def parse_diagnostic_bool(value: str | None) -> bool | None:
    """Parse only the explicit lowercase/uppercase boolean spellings."""
    if value is None:
        return None
    normalized = value.strip().lower()
    if normalized == "true":
        return True
    if normalized == "false":
        return False
    return None


def parse_diagnostic_int(value: str | None) -> int | None:
    """Parse a complete integer token, not the first number in arbitrary text."""
    if value is None or not re.fullmatch(r"-?\d+", value.strip()):
        return None
    try:
        return int(value.strip())
    except ValueError:
        return None


def file_signature(path: Path) -> tuple[int, int] | None:
    try:
        stat = path.stat()
        return (stat.st_mtime_ns, stat.st_size)
    except OSError:
        return None



PACE_HISTORY_DAYS = 35
CLAIM_PROBATION_REQUIRED_SUCCESS_DAYS = 7
CLAIM_PROBATION_MIN_ELAPSED_DAYS = 7
# Owner decision: do not delay account activation for multi-day probation.
# Keep the historical counters for diagnostics, but never use them as a release gate.
CLAIM_PROBATION_REQUIRED_FOR_ACTIVATION = False
AUTOMATED_CLAIM_RESULTS = {
    "DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
    "DAILY_CLAIM_UI_CONFIRMED",
}
MIN_PACE_OBSERVATION_DAYS = 28
BALANCE_MILESTONE_THRESHOLDS = (4800, 4900, 4990)
TARGET_AIM_DAY = 7
TARGET_WINDOW_DAYS = 14
ROTATION_ANCHOR_MONTH = date(2027, 6, 1)
ROTATION_CYCLE_MONTHS = len(ROTATION_ACCOUNT_IDS)




def _state_date(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10]) if value else None
    except (TypeError, ValueError):
        return None


def points_balance_observed_on(account_state: dict[str, Any]) -> date | None:
    """Return the local India date of a timestamped Xiaomi wallet observation."""
    raw = account_state.get("points_updated_utc")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        observed_at = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if observed_at.tzinfo is None:
        observed_at = observed_at.replace(tzinfo=timezone.utc)
    return observed_at.astimezone(IST).date()


def should_force_seventh_day_claim(account_state: dict[str, Any], today: date) -> bool:
    """Return true only when the last verified Xiaomi observation proves day seven is due.

    A same-day API observation of streak 6 + hasSignedToday false is direct
    evidence. A previous-day observation of streak 6 + hasSignedToday true
    means today's next consecutive claim is day seven. Older/ambiguous data
    is never guessed; a read-only diagnostic refreshes it first.
    """
    try:
        streak = int(account_state.get("xiaomi_streak_days"))
    except (TypeError, ValueError):
        return False
    if streak != 6:
        return False

    commitment = _state_date(account_state.get("xiaomi_seventh_day_commitment_date"))
    if commitment == today:
        return True

    observed_on = _state_date(
        account_state.get("xiaomi_streak_observed_at")
        or account_state.get("xiaomi_streak_observed_date")
    )
    signed = account_state.get("xiaomi_has_signed_today")
    if observed_on == today:
        return signed is False
    if observed_on == today - timedelta(days=1):
        return signed is True
    return False


def fresh_diagnostic_proves_seventh_day_due(
    record: dict[str, Any], today: date
) -> bool:
    """Require today's fresh Xiaomi API observation before same-run override.

    This closes a timing hole: a pacing-wait diagnostic can discover a live
    six-day streak after the initial daily decision was made. The manager must
    re-evaluate and claim in the same workflow run, not wait for a later retry.
    """
    if record.get("result") != "DIAGNOSTIC_ONLY":
        return False
    if record.get("xiaomi_streak_source") != "rewardcenter_api":
        return False
    observed_on = _state_date(record.get("xiaomi_streak_observed_at"))
    return (
        observed_on == today
        and record.get("xiaomi_has_signed_today") is False
        and type(record.get("xiaomi_streak_days")) is int
        and record.get("xiaomi_streak_days") == 6
    )


def fresh_diagnostic_streak_unavailable(
    record: dict[str, Any], today: date
) -> bool:
    """Detect diagnostics that cannot authorize an imminent scheduled slow claim."""
    if record.get("result") != "DIAGNOSTIC_ONLY":
        return False
    observed_on = _state_date(record.get("xiaomi_streak_observed_at"))
    return not (
        record.get("xiaomi_streak_source") == "rewardcenter_api"
        and observed_on == today
        and type(record.get("xiaomi_has_signed_today")) is bool
        and type(record.get("xiaomi_streak_days")) is int
        and 0 <= record.get("xiaomi_streak_days") <= 7
    )


def verified_claim_created_day_six(
    *,
    streak_source: str | None,
    observed_at: str | None,
    streak_days: int | None,
    has_signed_today_before_click: bool | None,
    today: date,
) -> bool:
    """Confirm that today's successful click advanced a live five-day streak."""
    return (
        streak_source == "rewardcenter_api"
        and _state_date(observed_at) == today
        and type(streak_days) is int
        and streak_days == 5
        and has_signed_today_before_click is False
    )


def fresh_diagnostic_claim_decision(
    record: dict[str, Any],
    today: date,
    *,
    scheduled_claim: bool,
    weekly_tier: int | None,
    target_points: int = 5000,
) -> str | None:
    """Authorize a scheduled click from fresh read-only Xiaomi streak evidence.

    A full wallet or a closed annual-credit budget does not cancel the daily
    check-in action. It only means an expected reward may not be credited.
    """
    if record.get("result") != "DIAGNOSTIC_ONLY":
        return None
    balance_verified = False
    for balance_key in ("before_points", "after_points"):
        try:
            observed_balance = int(record.get(balance_key))
        except (TypeError, ValueError):
            continue
        if observed_balance < 0:
            return None
        balance_verified = True
        break
    if not balance_verified:
        return None
    if record.get("xiaomi_streak_source") != "rewardcenter_api":
        return None
    if _state_date(record.get("xiaomi_streak_observed_at")) != today:
        return None
    if type(record.get("xiaomi_has_signed_today")) is not bool:
        return None
    if type(record.get("xiaomi_streak_days")) is not int:
        return None

    if record["xiaomi_has_signed_today"]:
        return None
    streak = record["xiaomi_streak_days"]
    if not 0 <= streak <= 7:
        return None
    if streak == 6:
        return "PROTECT_SEVENTH_DAY_BONUS"
    if not scheduled_claim:
        return None
    if weekly_tier not in adaptive_planner.WEEKLY_POINT_TIERS:
        return None
    if streak == 5 and weekly_tier < adaptive_planner.MAX_WEEKLY_POINTS:
        return "BREAK_STREAK_BEFORE_UNPLANNED_SEVENTH_DAY_BONUS"
    if streak == 5 and weekly_tier == adaptive_planner.MAX_WEEKLY_POINTS:
        return "SIXTH_DAY_CLAIM_COMMIT_TO_SEVENTH_DAY"
    if weekly_tier == adaptive_planner.MAX_WEEKLY_POINTS:
        return "FOLLOW_WEEKLY_TIER_170_CALENDAR"
    return f"FOLLOW_WEEKLY_TIER_{weekly_tier}_CALENDAR"


def account_adaptive_deadline(
    account_id: int, schedule: dict[str, Any], today: date
) -> tuple[date, date, date]:
    """Return (slot aim day, 14th-day window end, active planning deadline)."""
    plan = schedule.get(str(account_id), {}) if isinstance(schedule, dict) else {}
    slot_day = _state_date(plan.get("target_ready_date"))
    window_end = _state_date(plan.get("target_window_end"))
    if slot_day is None:
        target_month = next_rotation_target_month(account_id, today)
        slot_day = date(target_month.year, target_month.month, TARGET_AIM_DAY)
        window_end = target_month + timedelta(days=TARGET_WINDOW_DAYS - 1)
    if window_end is None:
        window_end = date(slot_day.year, slot_day.month, 1) + timedelta(days=TARGET_WINDOW_DAYS - 1)

    if today <= slot_day:
        deadline = slot_day
    elif today <= window_end:
        deadline = window_end
    else:
        target_month = next_rotation_target_month(account_id, today)
        slot_day = date(target_month.year, target_month.month, TARGET_AIM_DAY)
        window_end = target_month + timedelta(days=TARGET_WINDOW_DAYS - 1)
        deadline = slot_day
    return slot_day, window_end, deadline


def ensure_account_adaptive_plan(
    state: dict[str, Any], account_id: int, today: date, target_points: int
) -> dict[str, Any]:
    """Create or retain one account's explicit weekly-tier/daily-date calendar."""
    accounts = state.setdefault("accounts", {})
    account = accounts.setdefault(str(account_id), {})
    schedule = state.get("account_schedule", {})
    slot_day, window_end, preferred_deadline = account_adaptive_deadline(
        account_id, schedule, today
    )

    current_balance = account.get("last_known_points")
    try:
        balance = max(0, int(current_balance)) if current_balance is not None else 0
    except (TypeError, ValueError):
        balance = 0

    current_status_date = _state_date(account.get("xiaomi_streak_observed_at"))
    already_signed_today = (
        current_status_date == today
        and account.get("xiaomi_has_signed_today") is True
    )
    planning_start = today + timedelta(days=1) if already_signed_today else today
    existing = account.get("adaptive_pacing")
    if not isinstance(existing, dict):
        existing = {}

    segment = adaptive_planner.weekly_segment_for_date(
        existing.get("calendar", {}) if isinstance(existing.get("calendar"), dict) else {},
        planning_start,
    )
    baseline = existing.get("starting_balance")
    try:
        baseline_balance = int(baseline)
    except (TypeError, ValueError):
        baseline_balance = balance

    replan_after = _state_date(account.get("adaptive_replan_after"))
    replan_due = replan_after is not None and today >= replan_after
    existing_deadline = _state_date(existing.get("calendar_deadline"))
    plan_valid = (
        existing.get("planner_version") == adaptive_planner.PLANNER_VERSION
        and existing.get("slot_day") == slot_day.isoformat()
        and existing_deadline is not None
        and segment is not None
        and balance >= baseline_balance
        and not replan_due
        and planning_start <= existing_deadline
    )
    if plan_valid:
        return existing

    aim_calendar = adaptive_planner.build_weekly_calendar(
        start_date=planning_start,
        deadline=max(planning_start, preferred_deadline),
        balance=balance,
        target=target_points,
    )
    aim_feasible = bool(aim_calendar.get("feasible"))
    selected_calendar = aim_calendar
    selected_deadline = max(planning_start, preferred_deadline)
    if not aim_feasible and today <= window_end and window_end > preferred_deadline:
        recovery_calendar = adaptive_planner.build_weekly_calendar(
            start_date=planning_start,
            deadline=window_end,
            balance=balance,
            target=target_points,
        )
        if recovery_calendar.get("feasible"):
            selected_calendar = recovery_calendar
            selected_deadline = window_end

    # The hard feasibility flag is based on the complete 1st-14th window,
    # not just the preferred 7th-day aim.
    hard_calendar = adaptive_planner.build_weekly_calendar(
        start_date=planning_start,
        deadline=max(planning_start, window_end),
        balance=balance,
        target=target_points,
    )
    adaptive = {
        "planner_version": adaptive_planner.PLANNER_VERSION,
        "slot_day": slot_day.isoformat(),
        "window_end": window_end.isoformat(),
        "calendar_deadline": selected_deadline.isoformat(),
        "generated_on": today.isoformat(),
        "starting_balance": balance,
        "required_points": max(0, target_points - balance),
        "planned_points": int(selected_calendar.get("planned_points", 0)),
        "aim_day_feasible": aim_feasible,
        "window_feasible": bool(hard_calendar.get("feasible")),
        "window_shortfall_points": int(hard_calendar.get("shortfall_points", 0)),
        "calendar": selected_calendar,
        "forced_seventh_day_overrides": int(existing.get("forced_seventh_day_overrides", 0)),
        "last_replanned_on": today.isoformat(),
    }
    account["adaptive_pacing"] = adaptive
    account.pop("adaptive_replan_after", None)
    return adaptive


def prepare_all_adaptive_plans(
    state: dict[str, Any], today: date, target_points: int
) -> dict[int, dict[str, Any]]:
    """Prepare the same deterministic controller for every account in the fleet."""
    plans: dict[int, dict[str, Any]] = {}
    for account_id in ACCOUNT_IDS:
        plans[account_id] = ensure_account_adaptive_plan(
            state, account_id, today, target_points
        )
    return plans


def account_state_int(account_state: dict[str, Any], key: str) -> int | None:
    value = account_state.get(key)
    return value if type(value) is int else None


def adaptive_daily_claim_decision(
    account_state: dict[str, Any], today: date
) -> tuple[bool, str, int | None]:
    """Return today's scheduled click decision, including post-target streak maintenance."""
    target_points = positive_int_env("TARGET_POINTS", 5000)
    try:
        current_balance = max(0, int(account_state.get("last_known_points") or 0))
    except (TypeError, ValueError):
        current_balance = 0

    observed_on = _state_date(account_state.get("xiaomi_streak_observed_at"))
    if (
        observed_on == today
        and account_state.get("xiaomi_has_signed_today") is True
    ):
        return False, "XIAOMI_ALREADY_SIGNED_TODAY", None

    if should_force_seventh_day_claim(account_state, today):
        return True, "PROTECT_SEVENTH_DAY_BONUS", 170

    if current_balance >= target_points:
        # Continue the Daily Fire streak after the wallet reaches 5,000.
        # The point ledger records only credits that Xiaomi actually adds.
        return True, "MAINTAIN_DAILY_FIRE_STREAK_AT_OR_ABOVE_TARGET", 170

    adaptive = account_state.get("adaptive_pacing", {})
    calendar = adaptive.get("calendar", {}) if isinstance(adaptive, dict) else {}
    segment = adaptive_planner.weekly_segment_for_date(calendar, today)
    if segment is None:
        return False, "NO_CURRENT_WEEKLY_SEGMENT_READ_DIAGNOSTIC", None

    tier = int(segment.get("tier", 10))
    planned_dates = segment.get("planned_claim_dates", [])
    planned_dates = planned_dates if isinstance(planned_dates, list) else []
    start_key = str(segment.get("start_date", ""))
    end_key = str(segment.get("end_date", ""))

    signed_dates = account_state.get("xiaomi_signed_dates", [])
    if not isinstance(signed_dates, list):
        signed_dates = []
    actual_count = sum(
        1 for value in signed_dates
        if start_key <= str(value) <= end_key
    )
    needed = max(0, len(planned_dates) - actual_count)
    if needed == 0:
        return False, f"WEEKLY_TIER_{tier}_ALREADY_SATISFIED", tier

    today_key = today.isoformat()
    future_planned = [
        str(value) for value in planned_dates if str(value) >= today_key
    ]
    scheduled_today = today_key in future_planned
    catch_up_today = len(future_planned) < needed
    observed_streak = account_state_int(account_state, "xiaomi_streak_days")
    streak_observation_date = _state_date(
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
            (streak_observation_date == today
             and account_state.get("xiaomi_has_signed_today") is False)
            or
            (streak_observation_date == today - timedelta(days=1)
             and account_state.get("xiaomi_has_signed_today") is True)
        )
    )

    if scheduled_today or catch_up_today:
        if (
            streak_five_is_continuous
            and tier < adaptive_planner.MAX_WEEKLY_POINTS
        ):
            return False, "BREAK_STREAK_BEFORE_UNPLANNED_SEVENTH_DAY_BONUS", tier
        if streak_five_is_continuous:
            return True, "SIXTH_DAY_CLAIM_COMMIT_TO_SEVENTH_DAY", tier
        return True, f"FOLLOW_WEEKLY_TIER_{tier}_CALENDAR", tier
    return False, f"WAIT_FOR_WEEKLY_TIER_{tier}_DATE", tier


def required_credit_points_for_daily_decision(
    account_state: dict[str, Any],
    today: date,
    decision_reason: str,
    weekly_tier: int | None,
) -> int:
    """Reserve enough annual headroom to finish a 170-point streak segment safely."""
    if decision_reason == "PROTECT_SEVENTH_DAY_BONUS":
        return 110
    if weekly_tier != adaptive_planner.MAX_WEEKLY_POINTS:
        # A fresh live-streak check may force a 110-point seventh-day reward.
        return mi_points_ledger.MAX_DAILY_FIRE_CREDIT

    adaptive = account_state.get("adaptive_pacing", {})
    calendar = adaptive.get("calendar", {}) if isinstance(adaptive, dict) else {}
    segment = adaptive_planner.weekly_segment_for_date(calendar, today)
    if not isinstance(segment, dict):
        return adaptive_planner.MAX_WEEKLY_POINTS
    planned_dates = segment.get("planned_claim_dates", [])
    if not isinstance(planned_dates, list) or not planned_dates:
        return adaptive_planner.MAX_WEEKLY_POINTS

    try:
        parsed_dates = [date.fromisoformat(str(value)) for value in planned_dates]
    except ValueError:
        return adaptive_planner.MAX_WEEKLY_POINTS
    signed_dates = account_state.get("xiaomi_signed_dates", [])
    if not isinstance(signed_dates, list):
        signed_dates = []
    signed = {str(value) for value in signed_dates}
    remaining_dates = [value for value in parsed_dates if value.isoformat() not in signed]
    if not remaining_dates:
        return mi_points_ledger.MAX_DAILY_FIRE_CREDIT

    # A seven-day streak that crosses 31 December depends on two separate
    # annual ledgers. Do not begin it until both years can be verified.
    if any(value.year != today.year for value in remaining_dates):
        return mi_points_ledger.ANNUAL_ACCUMULATION_CAP + 1

    required = len(remaining_dates) * 10
    seventh_day = max(parsed_dates)
    if seventh_day.isoformat() not in signed and seventh_day >= today:
        required += 100
    return max(mi_points_ledger.MAX_DAILY_FIRE_CREDIT, required)


def wallet_reserve_points_for_daily_decision(
    decision_reason: str | None,
    weekly_tier: int | None,
    required_credit_points: int | None,
) -> int | None:
    """Return wallet headroom separately from the annual earning-cap reserve.

    Ordinary paced check-ins need room for +10 only. A live seventh-day reward
    needs +110. A 170-point segment reserves all remaining segment credits,
    including its possible +100 bonus, so day six cannot strand day seven.
    """
    if decision_reason == "PROTECT_SEVENTH_DAY_BONUS":
        return 110
    if type(weekly_tier) is int and weekly_tier == adaptive_planner.MAX_WEEKLY_POINTS:
        if type(required_credit_points) is int and 1 <= required_credit_points <= 5000:
            return required_credit_points
        return None
    if type(weekly_tier) is int and weekly_tier in {10, 20, 30, 40, 50, 60}:
        return 10
    return None


def _empty_claim_probation(fingerprint: str, reason: str | None = None) -> dict[str, Any]:
    data = {
        "session_fingerprint": fingerprint,
        "started_on": None,
        "attempt_days": [],
        "successful_days": [],
        "automated_claim_days": [],
        "failed_days": [],
        "verified_on": None,
    }
    if reason:
        data["reset_reason"] = reason
    return data


def reset_account_claim_probation(account_state: dict[str, Any], reason: str) -> None:
    fingerprint = str(account_state.get("session_fingerprint") or "")
    account_state["claim_probation"] = _empty_claim_probation(fingerprint, reason)
    account_state["points_history"] = []


def initialize_account_claim_probation(state: dict[str, Any]) -> None:
    accounts = state.setdefault("accounts", {})
    for account_id in ACCOUNT_IDS:
        session, _ = account_configuration(account_id)
        if not session:
            continue
        account = accounts.setdefault(str(account_id), {})
        fingerprint = hashlib.sha256(session.encode("utf-8")).hexdigest()
        probation = account.get("claim_probation")
        previous = str(account.get("session_fingerprint") or "")
        if not previous and isinstance(probation, dict):
            previous = str(probation.get("session_fingerprint") or "")
        if previous and previous != fingerprint:
            account["session_fingerprint"] = fingerprint
            reset_account_claim_probation(account, "session_secret_replaced")
            account["session_health"] = "unverified"
            account.pop("last_session_verified_at", None)
        elif not previous and isinstance(probation, dict) and probation.get("started_on"):
            account["session_fingerprint"] = fingerprint
            reset_account_claim_probation(account, "legacy_trial_not_bound_to_session")
            account["session_health"] = "unverified"
            account.pop("last_session_verified_at", None)
        else:
            account["session_fingerprint"] = fingerprint
            if not isinstance(probation, dict):
                account["claim_probation"] = _empty_claim_probation(fingerprint)
            else:
                probation["session_fingerprint"] = fingerprint


def account_signed_today_from_state(account_state: dict[str, Any], today: date) -> bool:
    """Use only same-day persisted Xiaomi/verified-claim evidence to avoid retrying completed accounts."""
    if (
        account_state.get("xiaomi_has_signed_today") is True
        and _state_date(account_state.get("xiaomi_streak_observed_date")) == today
    ):
        return True
    signed_dates = account_state.get("xiaomi_signed_dates", [])
    return isinstance(signed_dates, list) and today.isoformat() in {
        str(value) for value in signed_dates
    }


def should_skip_repeat_account_run(
    *,
    mode: str,
    account_state: dict[str, Any],
    today: date,
    probation_complete: bool,
    needs_reauth: bool = False,
    is_degraded: bool = False,
) -> bool:
    """Skip redundant scheduled retries only after a healthy, fully-probated account signed today."""
    return bool(
        mode == "claim"
        and probation_complete
        and account_signed_today_from_state(account_state, today)
        and not needs_reauth
        and not is_degraded
        and not account_requires_initial_diagnostic(account_state)
    )


def account_claim_probation_progress(
    state: dict[str, Any], account_id: int, today: date
) -> dict[str, Any]:
    account = state.get("accounts", {}).get(str(account_id), {})
    trial = account.get("claim_probation", {})
    if not isinstance(trial, dict):
        trial = {}
    started = _state_date(trial.get("started_on"))
    fingerprint = str(account.get("session_fingerprint") or "")
    if not started or not fingerprint or trial.get("session_fingerprint") != fingerprint:
        return {
            "started_on": started.isoformat() if started else None,
            "elapsed_days": max(0, (today - started).days) if started else 0,
            "successful_days": 0,
            "automated_claim_days": 0,
            "remaining_success_days": 7,
            "complete": False,
        }
    success_raw = trial.get("successful_days", [])
    click_raw = trial.get("automated_claim_days", [])
    if not isinstance(success_raw, list):
        success_raw = []
    if not isinstance(click_raw, list):
        click_raw = []
    successes = {
        d for value in success_raw
        if (d := _state_date(value)) is not None and started <= d <= today
    }
    clicks = {
        d for value in click_raw
        if (d := _state_date(value)) is not None and started <= d <= today
    }
    elapsed = max(0, (today - started).days)
    complete = elapsed >= 7 and len(successes) >= 7 and bool(clicks)
    return {
        "started_on": started.isoformat(),
        "elapsed_days": elapsed,
        "successful_days": len(successes),
        "automated_claim_days": len(clicks),
        "remaining_success_days": max(0, 7 - len(successes)),
        "complete": complete,
    }


def claim_probation_gate_satisfied(
    state: dict[str, Any], account_id: int, today: date
) -> bool:
    """Return whether claim activation may proceed under the current owner policy.

    Historical probation counters remain available for reporting, but the
    multi-day probation is disabled as an activation gate. Initial-session
    diagnostics, login quarantine, and degraded-session guards remain separate.
    """
    return (
        not CLAIM_PROBATION_REQUIRED_FOR_ACTIVATION
        or account_claim_probation_progress(state, account_id, today)["complete"]
    )


def probation_observation_result(record: dict[str, Any]) -> str | None:
    """Translate a verified read-only API observation into a probation success day.

    A diagnostic counts as a successful observation only when Xiaomi's genuine
    reward-center API supplied typed streak state. It never counts as the
    required automated claim; only the existing automated-claim result codes
    can satisfy that separate probation condition.
    """
    result_name = str(record.get("result", "UNKNOWN"))
    if result_name in {
        "DIAGNOSTIC_ONLY",
        "SIXTH_CONSECUTIVE_CLAIM_HELD_FOR_SLOW_PACE",
    }:
        if (
            record.get("xiaomi_streak_source") == "rewardcenter_api"
            and type(record.get("xiaomi_has_signed_today")) is bool
            and type(record.get("xiaomi_streak_days")) is int
            and 0 <= record.get("xiaomi_streak_days") <= 7
        ):
            return "PROBATION_DIAGNOSTIC_SUCCESS"
        return None
    return result_name


def probation_monitoring_required(
    *,
    manager_mode: str,
    configured: bool,
    enabled: bool,
    probation_complete: bool,
    scheduled_claim: bool,
) -> bool:
    """Return true only when an enabled probation policy requires monitoring."""
    return (
        CLAIM_PROBATION_REQUIRED_FOR_ACTIVATION
        and manager_mode == "claim"
        and configured
        and enabled
        and not probation_complete
        and not scheduled_claim
    )


def record_account_claim_probation_result(
    account: dict[str, Any], result_name: str, observed_on: str
) -> None:
    day = _state_date(observed_on)
    if not day:
        return
    fingerprint = str(account.get("session_fingerprint") or "")
    trial = account.get("claim_probation")
    if not isinstance(trial, dict) or trial.get("session_fingerprint") != fingerprint:
        trial = _empty_claim_probation(fingerprint)
        account["claim_probation"] = trial
    started = _state_date(trial.get("started_on"))
    if not started:
        started = day
        trial["started_on"] = day.isoformat()
    if day < started:
        return

    def add_day(field: str) -> None:
        raw = trial.get(field, [])
        if not isinstance(raw, list):
            raw = []
        days = {
            d.isoformat() for value in raw
            if (d := _state_date(value)) is not None and d >= started
        }
        days.add(day.isoformat())
        trial[field] = sorted(days)[-PACE_HISTORY_DAYS:]

    add_day("attempt_days")
    if result_name in SUCCESS_RESULTS or result_name == "PROBATION_DIAGNOSTIC_SUCCESS":
        add_day("successful_days")
        if result_name in AUTOMATED_CLAIM_RESULTS:
            add_day("automated_claim_days")
    elif result_name.startswith("ERROR") or result_name in FAILURE_RESULTS:
        add_day("failed_days")
    trial["last_result"] = result_name
    progress = account_claim_probation_progress({"accounts": {"x": account}}, "x", day)
    if progress["complete"] and not trial.get("verified_on"):
        trial["verified_on"] = day.isoformat()


def record_points_observation(account_state: dict[str, Any], observed_on: str, points: int) -> None:
    """Store one successful claim-mode balance observation per calendar day."""
    history = account_state.setdefault("points_history", [])
    if not isinstance(history, list):
        history = []
        account_state["points_history"] = history
    observation = {"date": observed_on[:10], "points": int(points)}
    history[:] = [
        item for item in history
        if not isinstance(item, dict) or item.get("date") != observation["date"]
    ]
    history.append(observation)
    history.sort(key=lambda item: str(item.get("date", "")))
    account_state["points_history"] = history[-PACE_HISTORY_DAYS:]


def estimate_account_weekly_rate(account_state: dict[str, Any], today: date) -> float | None:
    """Estimate net points/week after at least 28 elapsed days of this account's own history."""
    history = account_state.get("points_history", [])
    if not isinstance(history, list):
        return None
    cutoff = today - timedelta(days=PACE_HISTORY_DAYS)
    valid: list[tuple[date, int]] = []
    for item in history:
        if not isinstance(item, dict):
            continue
        try:
            observed_on = date.fromisoformat(str(item.get("date", ""))[:10])
            points = int(item.get("points"))
        except (TypeError, ValueError):
            continue
        if cutoff <= observed_on <= today:
            valid.append((observed_on, points))
    if len(valid) < 2:
        return None
    valid.sort(key=lambda item: item[0])
    first_date, first_points = valid[0]
    last_date, last_points = valid[-1]
    elapsed_days = (last_date - first_date).days
    net_gain = last_points - first_points
    if elapsed_days < MIN_PACE_OBSERVATION_DAYS or net_gain <= 0:
        return None
    return round(net_gain * 7 / elapsed_days, 1)


def account_planning_rate(
    state: dict[str, Any], account_id: int, today: date, fallback_points_per_week: int
) -> tuple[float, str]:
    """Prefer this account's observed pace, then the core-account median, then fallback."""
    accounts = state.get("accounts", {})
    own_state = accounts.get(str(account_id), {}) if isinstance(accounts, dict) else {}
    own_rate = estimate_account_weekly_rate(own_state, today)
    if own_rate is not None:
        return own_rate, "this account's 35-day history"

    observed_rates: list[float] = []
    if isinstance(accounts, dict):
        for other_id in ROTATION_ACCOUNT_IDS:
            if other_id == account_id:
                continue
            other_state = accounts.get(str(other_id), {})
            rate = estimate_account_weekly_rate(other_state, today)
            if rate is not None:
                observed_rates.append(rate)
    if observed_rates:
        return round(float(statistics.median(observed_rates)), 1), "median of core-account histories"
    return float(fallback_points_per_week), f"planning fallback until 28-day earning history exists ({fallback_points_per_week}/week)"


def minimum_weekly_rate_for_rotation(target_points: int, rotation_size: int) -> float:
    """Break-even net points/week to rebuild target balance before the next turn."""
    months = max(1, int(rotation_size))
    cycle_days = (365.2425 / 12.0) * months
    return round(max(0, int(target_points)) * 7.0 / cycle_days, 1)


def minimum_weekly_rate_for_account_cycle(
    target_points: int, target_day: date, rotation_size: int
) -> float:
    """Exact per-account refill rate through the same-day monthly anniversary.

    add_months intentionally returns the first of a month for slot arithmetic.
    Build the anniversary from that month start, then restore the original
    day-of-month (clamped only when the destination month is shorter).
    """
    months = max(1, int(rotation_size))
    next_month = add_months(date(target_day.year, target_day.month, 1), months)
    following_month = add_months(next_month, 1)
    last_day = (following_month - timedelta(days=1)).day
    next_target_day = date(
        next_month.year, next_month.month, min(target_day.day, last_day)
    )
    cycle_days = (next_target_day - target_day).days
    if cycle_days <= 0:
        return minimum_weekly_rate_for_rotation(target_points, rotation_size)
    return round(max(0, int(target_points)) * 7.0 / cycle_days, 1)


def required_weekly_rate_for_window(
    current_points: int | None,
    target_points: int,
    start_date: date,
    window_end: date,
) -> float | None:
    """Net points/week needed through the inclusive deadline."""
    balance = max(0, int(current_points or 0))
    remaining = max(0, int(target_points) - balance)
    if remaining == 0:
        return 0.0
    available_days = (window_end - start_date).days + 1
    if available_days <= 0:
        return None
    return round(remaining * 7.0 / available_days, 1)


def account_requires_manual_reauth(state: dict[str, Any], account_id: int) -> bool:
    account_state = state.get("accounts", {}).get(str(account_id), {})
    return bool(
        account_state.get("manual_reauth_required")
        or account_state.get("session_health") == "login_required"
    )


def account_requires_initial_diagnostic(account_state: dict[str, Any]) -> bool:
    """Require one successful read-only cloud check before a new/replaced session can click."""
    return (
        account_state.get("session_health") != "healthy"
        or not account_state.get("last_session_verified_at")
    )


def account_is_rotation_eligible(
    account_id: int, state: dict[str, Any]
) -> bool:
    storage, enabled = account_configuration(account_id)
    if not storage or not enabled or account_requires_manual_reauth(state, account_id):
        return False
    account_state = state.get("accounts", {}).get(str(account_id), {})
    if account_state.get("session_health") == "degraded":
        return False
    return True


def account_is_calendar_ready(
    account_id: int, state: dict[str, Any], today: date,
    target_points: int
) -> bool:
    """Report readiness using the same expiry- and cap-aware monthly-slot test."""
    current_month = date(today.year, today.month, 1)
    return account_can_fill_monthly_slot(
        account_id, state, today, current_month, target_points
    )


def account_monthly_slot_eligibility(
    account_id: int, state: dict[str, Any], today: date, target_month: date,
    target_points: int,
) -> tuple[bool, str | None]:
    """Return monthly-slot eligibility plus a precise, user-safe blocker code."""
    if not account_is_rotation_eligible(account_id, state):
        return False, "ACCOUNT_SESSION_OR_CLAIM_CONFIGURATION_INELIGIBLE"
    if (
        CLAIM_PROBATION_REQUIRED_FOR_ACTIVATION
        and not account_claim_probation_progress(state, account_id, today)["complete"]
    ):
        return False, "CLAIM_PROBATION_REQUIRED"

    account = state.get("accounts", {}).get(str(account_id), {})
    try:
        balance = max(0, int(account.get("last_known_points") or 0))
    except (TypeError, ValueError):
        balance = 0
    window_end = target_month + timedelta(days=TARGET_WINDOW_DAYS - 1)
    if window_end < today:
        return False, "MONTHLY_READINESS_WINDOW_EXPIRED"

    # The observed wallet is authoritative. Never let a stale point-lot
    # projection make a below-target wallet appear ready without a verified
    # annual-credit budget for the missing points.
    annual_budget = None
    if target_month.year == today.year and balance < target_points:
        annual_budget = account_annual_credit_budget(
            account, today, required_credit_points=target_points - balance
        )
        if not annual_budget.get("allowed"):
            return False, str(annual_budget.get("status") or "ANNUAL_CREDIT_BUDGET_UNAVAILABLE")

    month_balance = account_projected_balance_at_month_start(
        account, today, target_month, target_points
    )
    if not month_balance.get("verified"):
        return False, str(month_balance.get("status") or "POINT_LOT_PROJECTION_UNVERIFIED")
    projected_start_balance = max(
        0, int(month_balance.get("projected_valid_points") or 0)
    )
    if projected_start_balance >= target_points:
        return True, None
    if not month_balance.get("window_projection_verified"):
        return False, str(
            month_balance.get("status") or "EXPIRY_WINDOW_PROJECTION_UNVERIFIED"
        )
    projected_balance = month_balance.get("projected_valid_points_at_window_end")
    if type(projected_balance) is not int:
        return False, "PROJECTED_WINDOW_BALANCE_UNAVAILABLE"
    projected_balance = max(0, projected_balance)

    # For a slot in the current calendar year, the current annual ledger can
    # authorize or block the claim budget. For a future calendar year, its
    # annual allowance is unknowable today: keep mathematical capacity separate
    # from policy readiness, and let the persisted calendar mark that future
    # slot LEDGER_HOLD until that year's records are reconciled.
    if annual_budget is None and target_month.year == today.year:
        annual_budget = account_annual_credit_budget(
            account, max(today, target_month),
            required_credit_points=max(1, target_points - balance),
        )
        if not annual_budget.get("allowed"):
            return False, str(annual_budget.get("status") or "ANNUAL_CREDIT_BUDGET_UNAVAILABLE")

    # Maximum-tier feasibility is a hard upper bound, not proof that the
    # account's measured earning rate can meet the window.
    estimated_ready, planning_pace, _, measured_rate = _estimated_ready_date(
        state, account_id, today, target_points,
        positive_int_env("POINTS_PER_WEEK", 170),
    )
    expiry_adjusted_days = math.ceil(
        max(0, target_points - projected_balance) * 7
        / max(measured_rate or planning_pace, 1.0)
    )
    expiry_adjusted_ready = today + timedelta(days=expiry_adjusted_days)
    estimated_ready = max(estimated_ready, expiry_adjusted_ready)
    if estimated_ready > window_end:
        return False, "ESTIMATED_READY_AFTER_MONTHLY_WINDOW"
    max_calendar = adaptive_planner.build_weekly_calendar(
        start_date=today,
        deadline=window_end,
        balance=projected_balance,
        target=target_points,
    )
    if not max_calendar.get("feasible"):
        return False, "MAXIMUM_REWARD_CALENDAR_INFEASIBLE"

    # A future-year result is a mathematical forecast only; it is not a claim
    # release. The calendar's separate annual_ledger_status remains authoritative.
    if annual_budget is None:
        return True, None
    planned_credits = max(0, int(max_calendar.get("planned_points", 0)))
    remaining_cap = int(annual_budget.get("remaining_annual_headroom", 0))
    if remaining_cap < max(planned_credits, mi_points_ledger.MAX_DAILY_FIRE_CREDIT):
        return False, "ANNUAL_CREDIT_HEADROOM_INSUFFICIENT"
    return True, None


def account_can_fill_monthly_slot(
    account_id: int, state: dict[str, Any], today: date, target_month: date,
    target_points: int,
) -> bool:
    """Backward-compatible boolean view of the detailed monthly-slot check."""
    eligible, _ = account_monthly_slot_eligibility(
        account_id, state, today, target_month, target_points
    )
    return eligible


def update_account_session_health(
    account_state: dict[str, Any], result_name: str, observed_at: str
) -> None:
    """Quarantine logged-out sessions until a successful read-only check verifies recovery."""
    if result_name == "LOGIN_REQUIRED":
        account_state["session_health"] = "login_required"
        account_state["manual_reauth_required"] = True
        account_state["login_required_since"] = observed_at
        account_state["consecutive_failures"] = 0
        reset_account_claim_probation(account_state, "login_required_fresh_session_required")
        return

    if result_name in SUCCESS_RESULTS or result_name == "DIAGNOSTIC_ONLY":
        account_state["session_health"] = "healthy"
        account_state["manual_reauth_required"] = False
        account_state["login_required_since"] = None
        account_state["consecutive_failures"] = 0
        account_state["last_session_verified_at"] = observed_at
        return

    if result_name == "LIVE_STREAK_STATUS_UNAVAILABLE_HOLD":
        # This is a reward-center API visibility problem, not proof that the
        # authenticated session is unhealthy. Alert and retry without
        # quarantining a valid account after three transient API misses.
        account_state["last_rewardcenter_api_unavailable_at"] = observed_at
        return

    if result_name == "BALANCE_UNAVAILABLE_HOLD":
        # A missing points value is a safe claim hold, not proof that the
        # authenticated session itself has failed.
        account_state["last_points_balance_unavailable_at"] = observed_at
        return

    if result_name in FAILURE_RESULTS or str(result_name).startswith("ERROR"):
        failures = int(account_state.get("consecutive_failures", 0)) + 1
        account_state["consecutive_failures"] = failures
        if failures >= 3:
            account_state["session_health"] = "degraded"


def calculate_activation_date(
    target_date: date, current_points: int | None, target_points: int, points_per_week: float
) -> date:
    """Start only as early as the measured pace requires, aiming for target_date."""
    balance = max(0, int(current_points or 0))
    remaining = max(0, target_points - balance)
    if remaining == 0:
        return target_date
    safe_rate = max(float(points_per_week), 1.0)
    required_days = int((remaining * 7 + safe_rate - 1) // safe_rate)
    return target_date - timedelta(days=required_days)


def first_cycle_pace_dates(
    account_state: dict[str, Any], today: date, target_date: date,
    target_points: int, planning_rate: float,
) -> tuple[date, date]:
    """Return (first future earning day, projection baseline) for a first-cycle slot."""
    if account_state.get("claim_started_on"):
        trial = account_state.get("claim_probation", {})
        successful_days = trial.get("successful_days", []) if isinstance(trial, dict) else []
        # The balance after a successful check-in already includes today's reward.
        # Do not count today again as an available future earning day.
        claimed_today = any(
            (parsed := _state_date(value)) == today
            for value in successful_days
        ) if isinstance(successful_days, list) else False
        pace_start_date = today + timedelta(days=1) if claimed_today else today
        return pace_start_date, today

    try:
        balance = max(0, int(account_state.get("last_known_points") or 0))
    except (TypeError, ValueError):
        balance = 0
    planned_activation = calculate_activation_date(
        target_date, balance, target_points, planning_rate
    )
    pace_start_date = max(today, planned_activation)
    return pace_start_date, pace_start_date


def refresh_pacing_schedule(
    state: dict[str, Any],
    schedule: dict[str, Any],
    today: date,
    target_points: int,
    fallback_points_per_week: int,
) -> None:
    """Recalculate only assigned accounts; preserve started accounts and expose capacity."""
    accounts = state.setdefault("accounts", {})
    assigned_ids = [
        int(key) for key, value in schedule.items()
        if str(key).isdigit() and isinstance(value, dict) and value.get("target_ready_date")
    ]
    rotation_size = max(1, len(assigned_ids))
    for account_id in assigned_ids:
        key = str(account_id)
        account_state = accounts.setdefault(key, {})
        account_state["label"] = account_display_name(account_id)
        plan = schedule[key]
        target_date = date.fromisoformat(plan["target_ready_date"])
        required_rate = minimum_weekly_rate_for_account_cycle(
            target_points, target_date, rotation_size
        )
        pace, pace_source = account_planning_rate(
            state, account_id, today, fallback_points_per_week
        )
        measured_rate = estimate_account_weekly_rate(account_state, today)
        started_on = account_state.get("claim_started_on")
        if started_on:
            activation_date = date.fromisoformat(str(started_on)[:10])
            pace_source = "actual first successful claim date; never paused after start"
        else:
            activation_date = calculate_activation_date(
                target_date,
                account_state.get("last_known_points"),
                target_points,
                pace,
            )
        plan["planned_activation_date"] = activation_date.isoformat()
        plan["planned_activation_month"] = activation_date.strftime("%Y-%m")
        plan["planning_rate_points_per_week"] = pace
        plan["pacing_source"] = pace_source
        plan["measured_weekly_rate_points"] = measured_rate
        plan["minimum_required_weekly_rate_points"] = required_rate
        if measured_rate is None:
            plan["capacity_status"] = "UNVERIFIED"
        elif measured_rate >= required_rate:
            plan["capacity_status"] = "MEASURED_PASS"
        else:
            plan["capacity_status"] = "BELOW_BREAK_EVEN"


def account_waiting_for_pacing(
    account_id: int, state: dict[str, Any], schedule: dict[str, Any], today: date, target_points: int
) -> bool:
    account_state = state.get("accounts", {}).get(str(account_id), {})
    current_points = int(account_state.get("last_known_points") or 0)
    if current_points >= target_points:
        return False
    planned = schedule.get(str(account_id), {}).get("planned_activation_date")
    if not planned:
        return False
    try:
        return today < date.fromisoformat(str(planned)[:10])
    except ValueError:
        return False


def pacing_wait_record(
    account_id: int, state: dict[str, Any], schedule: dict[str, Any], today: date
) -> dict[str, Any]:
    account_state = state.get("accounts", {}).get(str(account_id), {})
    points = account_state.get("last_known_points")
    plan = schedule[str(account_id)]
    return {
        "account_id": account_id,
        "label": account_display_name(account_id),
        "configured": True,
        "enabled": True,
        "mode": "claim",
        "started_utc": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "exit_code": None,
        "result": "SKIPPED_PACING_WAIT",
        "before_points": points,
        "after_points": points,
        "known_points": points,
        "planned_activation_date": plan["planned_activation_date"],
        "target_ready_date": plan["target_ready_date"],
        "planning_rate_points_per_week": plan["planning_rate_points_per_week"],
    }


def copy_run_artifacts(
    account_id: int, timestamp: str, previous_screenshots: set[Path],
    previous_diag_signature: tuple[int, int] | None,
) -> Path | None:
    try:
        MANAGER_ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        # Missing artifact storage must not abort the remaining account sequence.
        print(f"[{account_display_name(account_id)}] Artifact directory warning: {type(exc).__name__}")
        return None

    source_diag = ARTIFACTS_DIR / "diagnostic.txt"
    copied_diag: Path | None = None
    current_diag_signature = file_signature(source_diag)
    if source_diag.exists() and current_diag_signature != previous_diag_signature:
        copied_diag = MANAGER_ARTIFACTS_DIR / f"account-{account_id:02d}-{timestamp}-diagnostic.txt"
        try:
            shutil.copy2(source_diag, copied_diag)
        except OSError as exc:
            # A diagnostic artifact failure must never stop later account runs.
            print(f"[{account_display_name(account_id)}] Diagnostic copy warning: {type(exc).__name__}")
            copied_diag = None

    for screenshot in sorted(ARTIFACTS_DIR.glob("points-center-*.png")):
        if screenshot not in previous_screenshots:
            destination = MANAGER_ARTIFACTS_DIR / f"account-{account_id:02d}-{timestamp}-{screenshot.name}"
            try:
                shutil.copy2(screenshot, destination)
            except OSError as exc:
                print(f"[{account_display_name(account_id)}] Screenshot copy warning: {type(exc).__name__}")
    return copied_diag


def child_environment(
    account_id: int,
    storage_state_b64: str,
    enabled: bool,
    mode: str,
    *,
    allow_sixth_consecutive_claim: bool = False,
    force_seventh_day_claim: bool = False,
    annual_budget_allowed: bool = False,
    expected_balance_points: int | None = None,
    required_credit_points: int | None = None,
    wallet_reserve_points: int | None = None,
) -> dict[str, str]:
    child_env = os.environ.copy()
    # Remove all account-specific credentials from the child process. It receives
    # exactly one account session via the generic variable claim.py already reads.
    for key in list(child_env):
        if key.startswith("MI_STORAGE_STATE_ACCOUNT") or key.startswith("ENABLE_DAILY_CLAIM_ACCOUNT"):
            child_env.pop(key, None)
    child_env["MI_STORAGE_STATE_B64"] = storage_state_b64
    child_env["ENABLE_DAILY_CLAIM"] = "true" if enabled else "false"
    child_env["BOT_MODE"] = mode
    child_env["XIAOMI_ADAPTIVE_CONTROLLER"] = "true"
    child_env["XIAOMI_ACCOUNT_ANNUAL_BUDGET_ALLOWED"] = (
        "true" if annual_budget_allowed else "false"
    )
    child_env["XIAOMI_ACCOUNT_EXPECTED_BALANCE_POINTS"] = (
        str(expected_balance_points)
        if type(expected_balance_points) is int and expected_balance_points >= 0
        else ""
    )
    child_env["XIAOMI_ACCOUNT_REQUIRED_CREDIT_POINTS"] = (
        str(required_credit_points)
        if type(required_credit_points) is int and 1 <= required_credit_points <= 5000
        else ""
    )
    child_env["XIAOMI_ACCOUNT_WALLET_RESERVE_POINTS"] = (
        str(wallet_reserve_points)
        if type(wallet_reserve_points) is int and 1 <= wallet_reserve_points <= 5000
        else ""
    )
    # The manager's required-credit calculation reserves the entire remaining
    # 170-point segment (including a possible +100 seventh-day bonus). The child
    # rechecks the fresh Xiaomi streak against this same reservation.
    child_env["XIAOMI_ACCOUNT_SEVENTH_DAY_COMMITMENT_BUDGET_ALLOWED"] = (
        "true" if (allow_sixth_consecutive_claim or force_seventh_day_claim) else "false"
    )
    child_env["ALLOW_SIXTH_CONSECUTIVE_CLAIM"] = (
        "true" if allow_sixth_consecutive_claim else "false"
    )
    child_env["REQUIRE_LIVE_REWARDCENTER_STATUS_FOR_PACED_CLAIM"] = (
        "false" if allow_sixth_consecutive_claim else "true"
    )
    child_env["FORCE_SEVENTH_DAY_CLAIM"] = (
        "true" if force_seventh_day_claim else "false"
    )
    child_env["ACCOUNT_LABEL"] = account_display_name(account_id, prefix="Xiaomi Account")
    # Telegram is managed centrally so one concise summary and deduplicated
    # issue alerts are sent instead of one noisy message per account.
    child_env["TELEGRAM_BOT_TOKEN"] = ""
    child_env["TELEGRAM_CHAT_ID"] = ""
    child_env.pop("CLAIM_ENABLED", None)
    return child_env


def proportional_recovery_target_date(
    anchor_date: date, current_balance: int, target_points: int,
    full_cycle_months: int = ROTATION_CYCLE_MONTHS,
) -> tuple[date, int]:
    """Scale the next refill date to the real balance gap after a ready-cycle decrease."""
    if target_points <= 0 or full_cycle_months <= 0:
        raise ValueError("target_points and full_cycle_months must be positive")
    next_month = add_months(date(anchor_date.year, anchor_date.month, 1), full_cycle_months)
    month_after = add_months(next_month, 1)
    last_day = (month_after - timedelta(days=1)).day
    anniversary = date(next_month.year, next_month.month, min(anchor_date.day, last_day))
    full_cycle_days = (anniversary - anchor_date).days
    due_date = adaptive_planner.proportional_refill_due_date(
        anchor_date, current_balance, target_points, full_cycle_days
    )
    return due_date, full_cycle_days


def observe_balance_change(
    account_state: dict[str, Any],
    observed_points: int,
    target_points: int,
    observed_at: str,
) -> dict[str, Any]:
    """Track threshold entry and balance decreases independently of claim status."""
    try:
        current = max(0, int(observed_points))
    except (TypeError, ValueError):
        return {}

    previous_raw = account_state.get("last_known_points")
    try:
        previous_points = int(previous_raw) if previous_raw is not None else None
    except (TypeError, ValueError):
        previous_points = None

    events: dict[str, Any] = {}

    balance_decreased = (
        previous_points is not None and current < previous_points
    )

    # The refill clock starts when a below-target balance decrease is actually
    # observed, not when the account originally reached 5,000. Only a new
    # decrease resets that clock; ordinary +10/+110 earning must not move the
    # proportional due date backwards every day.
    if current >= target_points:
        for key in (
            "recovery_anchor_date", "recovery_target_date",
            "recovery_target_month", "recovery_gap_points",
            "recovery_full_cycle_days", "recovery_planning_basis",
        ):
            account_state.pop(key, None)
    else:
        recovery_anchor = _state_date(account_state.get("recovery_anchor_date"))
        ready_balance_decreased = (
            (previous_points is not None and previous_points >= target_points)
            or bool(account_state.get("ready_cycle_open"))
        )
        if recovery_anchor is None and balance_decreased and ready_balance_decreased:
            # Anchor the first observed below-target decrease, not the older
            # date when the account originally crossed 5,000.
            recovery_anchor = date.fromisoformat(observed_at[:10])

        if recovery_anchor is not None:
            full_cycle_days = account_state.get("recovery_full_cycle_days")
            try:
                full_cycle_days = int(full_cycle_days)
            except (TypeError, ValueError):
                full_cycle_days = 0
            if full_cycle_days <= 0:
                _, full_cycle_days = proportional_recovery_target_date(
                    recovery_anchor, current, target_points
                )
            due_date = adaptive_planner.proportional_refill_due_date(
                recovery_anchor, current, target_points, full_cycle_days
            )
            account_state.update({
                "recovery_anchor_date": recovery_anchor.isoformat(),
                "recovery_target_date": due_date.isoformat(),
                "recovery_target_month": due_date.strftime("%Y-%m"),
                "recovery_gap_points": max(0, target_points - current),
                "recovery_full_cycle_days": full_cycle_days,
                "recovery_planning_basis": (
                    "balance_gap_proportional_to_nine_calendar_month_cycle;"
                    "anchor_is_first_observed_decrease_date;decrease_cause_not_inferred"
                ),
            })

    if balance_decreased:
        decrease = previous_points - current
        event = {
            "from_points": previous_points,
            "to_points": current,
            "decrease_points": decrease,
            "detected_at": observed_at,
        }
        account_state["balance_decrease_pending"] = event
        account_state["last_balance_decrease"] = event
        # A lower balance starts a new earning epoch (typically after redemption).
        # Do not calculate refill pace across the previous 5,000+ balance.
        account_state["points_history"] = [{"date": observed_at[:10], "points": current}]
        account_state["points_history_reset_on"] = observed_at[:10]
        if account_state.get("ready_cycle_open"):
            account_state["spend_seen_since_ready"] = True
        events["balance_decrease"] = event
        if current < target_points:
            # Any detected decrease below target starts a fresh warning cycle.
            account_state["balance_milestones_notified"] = []
            account_state["balance_milestone_pending"] = None

    if current >= target_points and not account_state.get("ready_cycle_open", False):
        cycle = int(account_state.get("ready_cycle_number", 0)) + 1
        event = {
            "cycle": cycle,
            "balance": current,
            "detected_at": observed_at,
        }
        account_state["ready_cycle_number"] = cycle
        account_state["ready_cycle_open"] = True
        account_state["ready_cycle_opened_at"] = observed_at
        account_state["spend_seen_since_ready"] = False
        account_state["ready_notification_pending"] = event
        events["ready_milestone"] = event
    elif current < target_points and account_state.get("ready_cycle_open", False):
        account_state["ready_cycle_open"] = False
        account_state["ready_cycle_closed_at"] = observed_at
        account_state["spend_seen_since_ready"] = True

    if current >= target_points and account_state.get("ready_cycle_open", False):
        account_state["ready_balance_last_seen"] = current
        account_state["ready_balance_last_checked_at"] = observed_at

    # Send one escalating near-target warning per earning cycle. If a balance
    # jumps over several thresholds between observations, report only the highest
    # applicable warning; the existing 5,000-point ready alert handles achievement.
    if current >= target_points:
        # The achievement notification supersedes any unsent near-target warning.
        account_state["balance_milestone_pending"] = None
    else:
        notified = account_state.get("balance_milestones_notified", [])
        if not isinstance(notified, list):
            notified = []
        eligible = [
            threshold for threshold in BALANCE_MILESTONE_THRESHOLDS
            if current >= threshold and threshold not in notified
        ]
        if eligible:
            threshold = max(eligible)
            pending = account_state.get("balance_milestone_pending")
            pending_threshold = (
                int(pending.get("threshold", 0)) if isinstance(pending, dict) else 0
            )
            # Upgrade a failed-to-send warning when the balance enters a higher tier.
            if threshold > pending_threshold:
                account_state["balance_milestone_pending"] = {
                    "threshold": threshold,
                    "balance": current,
                    "detected_at": observed_at,
                }

    history = account_state.setdefault("balance_history", [])
    if not isinstance(history, list):
        history = []
        account_state["balance_history"] = history
    observation_date = observed_at[:10]
    history[:] = [
        item for item in history
        if not isinstance(item, dict) or item.get("date") != observation_date
    ]
    history.append({"date": observation_date, "points": current})
    history.sort(key=lambda item: str(item.get("date", "")))
    account_state["balance_history"] = history[-PACE_HISTORY_DAYS:]

    account_state["last_known_points"] = current
    account_state["points_updated_utc"] = datetime.now(timezone.utc).replace(
        microsecond=0
    ).isoformat().replace("+00:00", "Z")
    return events


def successful_claim_requires_adaptive_replan(
    *,
    result_name: str,
    decision_reason: str | None,
    claim_guard_decision: str | None,
    run_points_delta: int | None,
    observed_balance_delta: int | None,
    balance_decreased: bool,
    crossed_ready_threshold: bool,
    seventh_day_committed: bool,
) -> bool:
    """Replan only for deviations, not after each expected ordinary +10 claim.

    Keeping the original seven-day segment anchor prevents repeated daily
    replanning from moving a 20/30/40/50/60 schedule forward and accidentally
    increasing its effective pace. Day-seven bonuses, missing/unexpected
    credits, redemptions, and target attainment do require a fresh plan.
    """
    if balance_decreased or crossed_ready_threshold:
        return True
    if (
        decision_reason == "PROTECT_SEVENTH_DAY_BONUS"
        or claim_guard_decision == "PROTECT_SEVENTH_DAY_BONUS"
    ):
        return True
    if decision_reason == "SIXTH_DAY_CLAIM_COMMIT_TO_SEVENTH_DAY":
        return False
    if seventh_day_committed:
        return False

    if result_name == "DAILY_CLAIM_VERIFIED_POINTS_INCREASED":
        return (
            run_points_delta != 10
            or observed_balance_delta not in (None, 0, 10)
        )
    if result_name == "DAILY_CLAIM_UI_CONFIRMED":
        # Xiaomi confirmed the check-in. If the balance observation is missing,
        # flat, or +10, keep the planned calendar anchor; changing it every day
        # would make a slow weekly tier drift faster. Replan only on an unusual
        # observed net movement (bonus, adjustment, or spending).
        return observed_balance_delta not in (None, 0, 10)
    if result_name in {
        "ALREADY_CLAIMED_NO_ACTION",
        "ALREADY_CLAIMED",
        "CLAIM_ALREADY_DONE",
    }:
        return observed_balance_delta not in (None, 0, 10)
    return False


def run_one_account(
    account_id: int,
    state: dict[str, Any],
    mode: str,
    timeout_seconds: int,
    decision_reason: str | None = None,
    track_probation: bool = False,
    annual_budget_allowed: bool = False,
    required_credit_points: int | None = None,
    wallet_reserve_points: int | None = None,
) -> dict[str, Any]:
    storage_state_b64, enabled = account_configuration(account_id)
    label = account_display_name(account_id)
    account_state = state.get("accounts", {}).get(str(account_id), {})
    if not isinstance(account_state, dict):
        account_state = {}
    record: dict[str, Any] = {
        "account_id": account_id,
        "label": label,
        "configured": bool(storage_state_b64),
        "enabled": enabled,
        "mode": mode,
        "started_utc": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "exit_code": None,
        "result": "SKIPPED",
        "browser_launched": False,
        "before_points": None,
        "after_points": None,
        "known_points": None,
        "expected_balance_points": parse_points(account_state.get("last_known_points")),
        "balance_snapshot_gate": None,
        "decision_reason": decision_reason,
    }

    if not storage_state_b64:
        record["result"] = "SKIPPED_MISSING_SESSION_SECRET"
        print(f"[{label}] Skipped: GitHub secret MI_STORAGE_STATE_ACCOUNT{account_id}_B64 is not configured.")
        return record
    if not enabled and mode == "claim":
        record["result"] = "SKIPPED_CLAIMS_DISABLED"
        print(f"[{label}] Skipped safely: ENABLE_DAILY_CLAIM_ACCOUNT{account_id} is not true.")
        return record

    if not CLAIM_SCRIPT.is_file():
        record["result"] = "ERROR_CLAIM_SCRIPT_MISSING"
        record["exit_code"] = 2
        print(f"[{label}] ERROR: claim.py was not found; no claim was attempted.")
        return record

    ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
    previous_screenshots = set(ARTIFACTS_DIR.glob("points-center-*.png"))
    previous_diag_signature = file_signature(ARTIFACTS_DIR / "diagnostic.txt")
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    allow_sixth_consecutive_claim = bool(
        decision_reason == "DEADLINE_REQUIRES_MAXIMUM_STREAK"
        or decision_reason == "SIXTH_DAY_CLAIM_COMMIT_TO_SEVENTH_DAY"
        or decision_reason == "FOLLOW_WEEKLY_TIER_170_CALENDAR"
        or decision_reason == "MAINTAIN_DAILY_FIRE_STREAK_AT_OR_ABOVE_TARGET"
    )
    force_seventh_day_claim = (
        decision_reason == "PROTECT_SEVENTH_DAY_BONUS"
    )
    run_env = child_environment(
        account_id,
        storage_state_b64,
        enabled,
        mode,
        allow_sixth_consecutive_claim=allow_sixth_consecutive_claim,
        force_seventh_day_claim=force_seventh_day_claim,
        annual_budget_allowed=annual_budget_allowed,
        expected_balance_points=(
            parse_points(account_state.get("last_known_points"))
            if isinstance(account_state, dict) else None
        ),
        required_credit_points=required_credit_points,
        wallet_reserve_points=wallet_reserve_points,
    )
    print(f"[{label}] Starting {mode} run. Claims enabled: {enabled}.")

    try:
        record["browser_launched"] = True
        completed = subprocess.run(
            [sys.executable, str(CLAIM_SCRIPT)],
            cwd=str(ROOT),
            env=run_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds,
            check=False,
        )
        record["exit_code"] = completed.returncode
        # Do not echo raw child output: keep secrets, cookies, and session data out of logs.
        if completed.returncode != 0:
            print(f"[{label}] claim.py exited with code {completed.returncode}.")
        else:
            print(f"[{label}] claim.py completed.")
    except subprocess.TimeoutExpired:
        record["exit_code"] = 124
        record["result"] = "ERROR_ACCOUNT_TIMEOUT"
        print(f"[{label}] ERROR: account run exceeded {timeout_seconds} seconds and was stopped.")
    except Exception as exc:
        record["exit_code"] = 1
        record["result"] = f"ERROR_{type(exc).__name__}"
        print(f"[{label}] ERROR launching claim.py: {type(exc).__name__}.")

    # claim.py reuses artifacts/diagnostic.txt. Copy it immediately, before the
    # next account subprocess can replace it.
    copied_diag = copy_run_artifacts(
        account_id, timestamp, previous_screenshots, previous_diag_signature
    )
    if copied_diag:
        diagnostic = parse_diagnostic(copied_diag)
        record["result"] = diagnostic.get("result", record["result"])
        record["before_points"] = parse_points(diagnostic.get("before_points"))
        record["after_points"] = parse_points(diagnostic.get("after_points"))
        record["xiaomi_has_signed_today"] = parse_diagnostic_bool(
            diagnostic.get("xiaomi_has_signed_today")
        )
        record["xiaomi_streak_days"] = parse_diagnostic_int(
            diagnostic.get("xiaomi_streak_days")
        )
        record["xiaomi_streak_source"] = diagnostic.get("xiaomi_streak_source")
        record["xiaomi_streak_observed_at"] = diagnostic.get(
            "xiaomi_streak_observed_at"
        )
        record["paced_claim_safety_decision"] = diagnostic.get(
            "paced_claim_safety_decision"
        )
        record["balance_snapshot_gate"] = diagnostic.get(
            "balance_snapshot_gate"
        )
        record["expected_daily_fire_credit_points"] = parse_diagnostic_int(
            diagnostic.get("expected_daily_fire_credit_points")
        )
        record["diagnostic_artifact"] = str(copied_diag.relative_to(ROOT)).replace("\\", "/")
    elif record["result"] == "SKIPPED":
        record["result"] = "ERROR_DIAGNOSTIC_NOT_CREATED"

    known_points = record["after_points"]
    if known_points is None:
        known_points = record["before_points"]

    accounts = state.setdefault("accounts", {})
    account_key = str(account_id)
    previous = accounts.setdefault(account_key, {"label": label})
    previous["label"] = label
    previous["last_attempt_utc"] = record["started_utc"]
    previous["last_result"] = record["result"]
    previous["last_exit_code"] = record["exit_code"]
    previous["claims_enabled"] = enabled
    health_observed_at = datetime.now(IST).isoformat(timespec="seconds")

    # Persist only typed fields captured from Xiaomi's real reward-center API.
    api_has_signed = record.get("xiaomi_has_signed_today")
    api_streak = record.get("xiaomi_streak_days")
    api_observed_at = str(record.get("xiaomi_streak_observed_at") or "")
    api_observed_date = _state_date(api_observed_at)
    if (
        record.get("xiaomi_streak_source") == "rewardcenter_api"
        and type(api_has_signed) is bool
        and type(api_streak) is int
        and 0 <= api_streak <= 7
        and api_observed_date is not None
    ):
        previous["xiaomi_has_signed_today"] = api_has_signed
        previous["xiaomi_streak_days"] = api_streak
        previous["xiaomi_streak_observed_at"] = api_observed_at
        previous["xiaomi_streak_source"] = "rewardcenter_api"
        previous["xiaomi_streak_observed_date"] = api_observed_date.isoformat()
        if api_has_signed:
            signed_dates = previous.get("xiaomi_signed_dates", [])
            if not isinstance(signed_dates, list):
                signed_dates = []
            signed_set = {
                str(value) for value in signed_dates
                if _state_date(value) is not None
                and _state_date(value) >= api_observed_date - timedelta(days=400)
            }
            signed_set.add(api_observed_date.isoformat())
            previous["xiaomi_signed_dates"] = sorted(signed_set)[-400:]

    update_account_session_health(previous, str(record["result"]), health_observed_at)
    if record["result"] in {
        "SIXTH_CONSECUTIVE_CLAIM_HELD_FOR_SLOW_PACE",
        "LIVE_STREAK_STATUS_UNAVAILABLE_HOLD",
        "STALE_SEVENTH_DAY_OVERRIDE_CANCELLED",
    }:
        previous["adaptive_replan_after"] = (
            datetime.now(IST).date() + timedelta(days=1)
        ).isoformat()
        previous["last_streak_guard_hold_date"] = datetime.now(IST).date().isoformat()
        if record["result"] == "STALE_SEVENTH_DAY_OVERRIDE_CANCELLED":
            previous.pop("xiaomi_seventh_day_commitment_date", None)
    if track_probation and enabled and str(record["result"]) != "LOGIN_REQUIRED":
        probation_result = probation_observation_result(record)
        if probation_result:
            record_account_claim_probation_result(
                previous, probation_result, datetime.now(IST).date().isoformat()
            )
    prior_balance = previous.get("last_known_points")
    observed_balance_delta = None
    if known_points is not None and prior_balance is not None:
        try:
            observed_balance_delta = int(known_points) - int(prior_balance)
        except (TypeError, ValueError):
            observed_balance_delta = None
    record["observed_balance_delta"] = observed_balance_delta

    run_points_delta = None
    if record.get("before_points") is not None and record.get("after_points") is not None:
        try:
            run_points_delta = int(record["after_points"]) - int(record["before_points"])
        except (TypeError, ValueError):
            run_points_delta = None
    record["run_points_delta"] = run_points_delta

    # Preserve only verified claim-window credit deltas. Other positive or
    # negative balance movements are explicitly unattributed and close the
    # per-account release budget until the owner reconciles the account history.
    ledger_day = datetime.now(IST).date()
    mi_points_ledger.ensure_account_ledger(previous, ledger_day)
    if str(record.get("result")) in mi_points_ledger.VERIFIED_CLAIM_RESULTS:
        if (
            run_points_delta is not None
            and run_points_delta > 0
            and record.get("before_points") is not None
            and record.get("after_points") is not None
        ):
            mi_points_ledger.record_verified_daily_fire_credit(
                previous,
                credited_on=ledger_day,
                before_points=int(record["before_points"]),
                after_points=int(record["after_points"]),
                result_name=str(record["result"]),
                expected_credit_points=record.get("expected_daily_fire_credit_points"),
            )
            if observed_balance_delta is not None and observed_balance_delta != run_points_delta:
                mi_points_ledger.record_unattributed_balance_change(
                    previous,
                    observed_on=ledger_day,
                    delta_points=observed_balance_delta - run_points_delta,
                    reason="Saved-balance change differed from the verified claim-window delta",
                )
        elif (
            str(record.get("result")) == "DAILY_CLAIM_UI_CONFIRMED"
            and run_points_delta == 0
            and record.get("before_points") is not None
            and record.get("after_points") is not None
        ):
            mi_points_ledger.record_uncredited_daily_fire_observation(
                previous,
                credited_on=ledger_day,
                before_points=int(record["before_points"]),
                after_points=int(record["after_points"]),
                expected_credit_points=record.get("expected_daily_fire_credit_points"),
            )
            record["credit_status"] = "NO_NET_CREDIT_OBSERVED"
            previous["last_daily_fire_credit_status"] = "NO_NET_CREDIT_OBSERVED"
        else:
            mi_points_ledger.mark_year_reconciliation_required(
                previous,
                observed_on=ledger_day,
                reason="Automated Daily Fire claim was confirmed but its credited balance delta was unavailable",
            )
    elif observed_balance_delta not in (None, 0):
        mi_points_ledger.record_unattributed_balance_change(
            previous,
            observed_on=ledger_day,
            delta_points=observed_balance_delta,
            reason="Balance changed outside a verified automated Daily Fire credit window",
        )

    if known_points is not None:
        observed_at = datetime.now(IST).isoformat(timespec="seconds")
        balance_events = observe_balance_change(
            previous,
            known_points,
            positive_int_env("TARGET_POINTS", 5000),
            observed_at,
        )
        record.update(balance_events)
        try:
            balance_decreased = (
                prior_balance is not None and int(known_points) < int(prior_balance)
            )
        except (TypeError, ValueError):
            balance_decreased = False
        record["balance_decreased"] = balance_decreased
        if balance_decreased:
            previous["adaptive_replan_after"] = datetime.now(IST).date().isoformat()
    else:
        record["balance_decreased"] = False
    record["known_points"] = previous.get("last_known_points")

    # Successful UI/API verification is enough to prevent a duplicate retry
    # even if the post-click API refresh was unavailable.
    if mode == "claim" and is_success_record(record):
        observed_on_ist = datetime.now(IST).date()
        signed_dates = previous.get("xiaomi_signed_dates", [])
        if not isinstance(signed_dates, list):
            signed_dates = []
        signed_set = {
            str(value) for value in signed_dates if _state_date(value) is not None
        }
        signed_set.add(observed_on_ist.isoformat())
        previous["xiaomi_signed_dates"] = sorted(signed_set)[-400:]
        previous["xiaomi_has_signed_today"] = True
        previous["xiaomi_streak_observed_date"] = observed_on_ist.isoformat()
        previous["xiaomi_streak_observed_at"] = datetime.now(IST).isoformat(timespec="seconds")
        if previous.get("xiaomi_streak_source") != "rewardcenter_api":
            previous["xiaomi_streak_source"] = "verified_claim_result"

        # The live pre-click API observation may reveal a five-day streak
        # even when persisted manager state was stale. If this successful click
        # is day six, commit to day seven regardless of which layer noticed it.
        if verified_claim_created_day_six(
            streak_source=record.get("xiaomi_streak_source"),
            observed_at=api_observed_at,
            streak_days=api_streak,
            has_signed_today_before_click=api_has_signed,
            today=observed_on_ist,
        ):
            previous["xiaomi_seventh_day_commitment_date"] = (
                observed_on_ist + timedelta(days=1)
            ).isoformat()

        if decision_reason == "SIXTH_DAY_CLAIM_COMMIT_TO_SEVENTH_DAY":
            previous["xiaomi_seventh_day_commitment_date"] = (
                observed_on_ist + timedelta(days=1)
            ).isoformat()

        claim_guard_decision = record.get("paced_claim_safety_decision")
        guard_forced_seventh_day = (
            claim_guard_decision == "PROTECT_SEVENTH_DAY_BONUS"
        )
        manager_forced_seventh_day = (
            decision_reason == "PROTECT_SEVENTH_DAY_BONUS"
        )
        if manager_forced_seventh_day or guard_forced_seventh_day:
            previous.pop("xiaomi_seventh_day_commitment_date", None)
            adaptive = previous.get("adaptive_pacing")
            if isinstance(adaptive, dict):
                adaptive["forced_seventh_day_overrides"] = int(
                    adaptive.get("forced_seventh_day_overrides", 0)
                ) + 1

        try:
            target_balance = positive_int_env("TARGET_POINTS", 5000)
            prior_numeric = int(prior_balance) if prior_balance is not None else None
            current_numeric = int(known_points) if known_points is not None else None
            crossed_ready_threshold = (
                prior_numeric is not None
                and prior_numeric < target_balance
                and current_numeric is not None
                and current_numeric >= target_balance
            )
        except (TypeError, ValueError):
            crossed_ready_threshold = False

        seventh_day_committed = (
            previous.get("xiaomi_seventh_day_commitment_date")
            == (observed_on_ist + timedelta(days=1)).isoformat()
        )
        should_replan = successful_claim_requires_adaptive_replan(
            result_name=str(record["result"]),
            decision_reason=decision_reason,
            claim_guard_decision=(
                str(claim_guard_decision) if claim_guard_decision is not None else None
            ),
            run_points_delta=run_points_delta,
            observed_balance_delta=observed_balance_delta,
            balance_decreased=bool(record.get("balance_decreased")),
            crossed_ready_threshold=crossed_ready_threshold,
            seventh_day_committed=seventh_day_committed,
        )
        if should_replan:
            previous["adaptive_replan_after"] = (
                observed_on_ist + timedelta(days=1)
            ).isoformat()

    if mode == "claim" and is_success_record(record):
        # The readiness calendar is India-local, so store dates in IST rather
        # than slicing the UTC audit timestamp (which falls on the prior date).
        observed_on_ist = datetime.now(IST).date().isoformat()
        previous.setdefault("claim_started_on", observed_on_ist)
        # Only add a fresh balance read from this run. Do not turn an older
        # last-known balance into a false zero-change observation.
        observed_points = record.get("after_points")
        if observed_points is None:
            observed_points = record.get("before_points")
        if observed_points is not None:
            record_points_observation(previous, observed_on_ist, observed_points)
    return record


def projected_readiness(points: int | None, target: int, points_per_week: float, today: date) -> str:
    if points is None:
        return "unknown (balance not yet detected)"
    remaining = max(0, target - points)
    if remaining == 0:
        return "target reached; daily checks will continue"
    days = int((remaining * 7 + max(points_per_week, 1) - 1) // max(points_per_week, 1))
    return f"about {days} days ({(today + timedelta(days=days)).isoformat()})"


def send_telegram(message: str) -> bool:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("Telegram manager summary skipped: Telegram credentials are not configured.")
        return False
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    body = urllib.parse.urlencode({"chat_id": chat_id, "text": message, "disable_web_page_preview": "true"}).encode()
    request = urllib.request.Request(url, data=body, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            payload = json.loads(response.read().decode("utf-8", errors="replace"))
            return 200 <= response.status < 300 and payload.get("ok") is True
    except Exception as exc:
        print(f"Telegram manager summary warning: {type(exc).__name__}.")
        return False


def wait_between_accounts(gaps: list[int], next_account_label: str) -> int | None:
    """Actually pause between configured account runs using the selected gap.

    The caller invokes this only when another configured account remains, so
    no delay is added after the final account. Invalid/non-positive values are
    ignored rather than causing a zero or negative sleep.
    """
    valid_gaps = [gap for gap in gaps if isinstance(gap, int) and gap > 0]
    if not valid_gaps:
        return None
    gap_minutes = random.choice(valid_gaps)
    print(f"Waiting {gap_minutes} minutes before starting {next_account_label}.")
    time.sleep(gap_minutes * 60)
    return gap_minutes


def add_months(first_day: date, months: int) -> date:
    """Return the first day of the month offset from first_day."""
    month_index = first_day.year * 12 + (first_day.month - 1) + months
    return date(month_index // 12, month_index % 12 + 1, 1)


def next_rotation_target_month(account_id: int, today: date) -> date:
    """Return this active account's next monthly slot in the repeating active-account cycle."""
    offset = ROTATION_ACCOUNT_IDS.index(account_id)
    target_month = add_months(ROTATION_ANCHOR_MONTH, offset)
    window_end = target_month + timedelta(days=TARGET_WINDOW_DAYS - 1)
    while window_end < today:
        target_month = add_months(target_month, ROTATION_CYCLE_MONTHS)
        window_end = target_month + timedelta(days=TARGET_WINDOW_DAYS - 1)
    return target_month


def initialize_account_schedule(
    state: dict[str, Any], today: date, fallback_points_per_week: int = 170
) -> dict[str, Any]:
    """Create the active-account calendar once, then preserve its dynamic assignments."""
    schedule = state.get("account_schedule")
    if not isinstance(schedule, dict):
        schedule = {}
        state["account_schedule"] = schedule

    valid_entries = {
        str(key): value for key, value in schedule.items()
        if str(key).isdigit()
        and int(key) in ROTATION_ACCOUNT_IDS
        and isinstance(value, dict)
        and value.get("target_ready_month")
        and value.get("target_ready_date")
        and value.get("target_window_start")
        and value.get("target_window_end")
    }
    try:
        valid_months = [str(item["target_ready_month"]) for item in valid_entries.values()]
        dates_valid = all(
            date.fromisoformat(str(item["target_ready_date"])[:10])
            and date.fromisoformat(str(item["target_window_start"])[:10])
            and date.fromisoformat(str(item["target_window_end"])[:10])
            for item in valid_entries.values()
        )
        expected_rotation_keys = {str(account_id) for account_id in ROTATION_ACCOUNT_IDS}
        persistent_calendar = (
            state.get("calendar_version") == 5
            and set(valid_entries) == expected_rotation_keys
            and len(set(valid_months)) == len(valid_months)
            and dates_valid
        )
    except (TypeError, ValueError):
        persistent_calendar = False

    if not persistent_calendar:
        schedule.clear()
        for account_id in ROTATION_ACCOUNT_IDS:
            target_month = next_rotation_target_month(account_id, today)
            target_date = date(target_month.year, target_month.month, TARGET_AIM_DAY)
            schedule[str(account_id)] = {
                "target_ready_month": target_month.strftime("%Y-%m"),
                "target_ready_date": target_date.isoformat(),
                "target_window_start": target_month.isoformat(),
                "target_window_end": (
                    target_month + timedelta(days=TARGET_WINDOW_DAYS - 1)
                ).isoformat(),
            }
        state["calendar_version"] = 5
    else:
        # Keep the dynamic mapping written by the previous run. In particular,
        # do not silently rebuild the original fixed order every morning.
        state["account_schedule"] = schedule

    # Remove metadata from the former A9 standby design.
    state.pop("backup_active", None)
    state.pop("backup_reason", None)
    state.pop("backup_activated_on", None)

    accounts = state.setdefault("accounts", {})
    for account_id in (*ACCOUNT_IDS, *PARKED_ACCOUNT_IDS):
        account_state = accounts.setdefault(str(account_id), {})
        account_state["label"] = account_display_name(account_id)

    # Populate pacing dates for both freshly migrated and persisted dynamic
    # assignments. This keeps setup reminders useful without rebasing the
    # selected monthly account order.
    for account_key, plan in schedule.items():
        account_id = int(account_key)
        account_state = accounts.setdefault(account_key, {})
        target_date = date.fromisoformat(plan["target_ready_date"])
        pace, pace_source = account_planning_rate(
            state, account_id, today, fallback_points_per_week
        )
        started_on = account_state.get("claim_started_on")
        if started_on:
            activation_date = date.fromisoformat(str(started_on)[:10])
            pace_source = "actual first successful claim date; never paused after start"
        else:
            activation_date = calculate_activation_date(
                target_date,
                account_state.get("last_known_points"),
                5000,
                pace,
            )
        plan["planned_activation_date"] = activation_date.isoformat()
        plan["planned_activation_month"] = activation_date.strftime("%Y-%m")
        plan["planning_rate_points_per_week"] = pace
        plan["pacing_source"] = pace_source
    return schedule


def _estimated_ready_date(
    state: dict[str, Any], account_id: int, today: date,
    target_points: int, fallback_points_per_week: int,
) -> tuple[date, float, str, float | None]:
    account_state = state.get("accounts", {}).get(str(account_id), {})
    try:
        balance = max(0, int(account_state.get("last_known_points") or 0))
    except (TypeError, ValueError):
        balance = 0
    pace, source = account_planning_rate(
        state, account_id, today, fallback_points_per_week
    )
    days = int(
        (max(0, target_points - balance) * 7 + max(pace, 1.0) - 1)
        // max(pace, 1.0)
    )
    # A balance snapshot captured after today's check-in already includes
    # today's reward. Do not count that date as another future earning day.
    streak_observed_on = _state_date(account_state.get("xiaomi_streak_observed_at"))
    signed_today = (
        streak_observed_on == today
        and account_state.get("xiaomi_has_signed_today") is True
    )
    # Deferred accounts cannot earn before their planned activation date.
    plan = state.get("account_schedule", {}).get(str(account_id), {})
    planned_start = _state_date(plan.get("planned_activation_date"))
    if account_state.get("claim_started_on"):
        earning_start = today + timedelta(days=1) if signed_today else today
    else:
        earning_start = max(today, planned_start) if planned_start else today
        if signed_today:
            earning_start = max(earning_start, today + timedelta(days=1))
    measured = estimate_account_weekly_rate(account_state, today)
    recovery_due = _state_date(account_state.get("recovery_target_date"))
    rate_ready_date = earning_start + timedelta(days=days)
    if balance < target_points and recovery_due is not None:
        return (
            max(today, recovery_due, rate_ready_date),
            pace,
            "proportional refill target constrained by measured/assumed earning pace",
            measured,
        )
    return rate_ready_date, pace, source, measured


def first_monthly_window_month(ready_date: date) -> date:
    """Return the first month whose 1st–14th window includes ready_date."""
    month = date(ready_date.year, ready_date.month, 1)
    if ready_date.day > TARGET_WINDOW_DAYS:
        month = add_months(month, 1)
    return month


def update_dynamic_monthly_calendar(
    state: dict[str, Any],
    today: date,
    target_points: int,
    fallback_points_per_week: int,
) -> dict[str, Any]:
    """Keep the current slot fixed and rank the nine active accounts by readiness."""
    schedule = state.setdefault("account_schedule", {})
    today_month = date(today.year, today.month, 1)
    if today < ROTATION_ANCHOR_MONTH:
        first_slot_month = ROTATION_ANCHOR_MONTH
    elif today.day <= TARGET_WINDOW_DAYS:
        first_slot_month = today_month
    else:
        first_slot_month = add_months(today_month, 1)

    first_slot_key = first_slot_month.strftime("%Y-%m")
    assigned_ids = [
        int(account_id) for account_id, plan in schedule.items()
        if str(account_id).isdigit()
        and isinstance(plan, dict)
        and plan.get("target_ready_month") == first_slot_key
    ]
    current_id = assigned_ids[0] if assigned_ids else None
    if current_id not in ACCOUNT_IDS:
        months_from_anchor = (
            (first_slot_month.year - ROTATION_ANCHOR_MONTH.year) * 12
            + first_slot_month.month - ROTATION_ANCHOR_MONTH.month
        )
        current_id = ROTATION_ACCOUNT_IDS[months_from_anchor % len(ROTATION_ACCOUNT_IDS)]

    original_current_id = current_id
    current_available, current_slot_blocker = account_monthly_slot_eligibility(
        current_id, state, today, first_slot_month, target_points
    )
    slot_available = current_available
    replacement_details = None
    replacement_blocker_counts: dict[str, int] = {}

    if not current_available:
        replacements = []
        replacement_blocker_counts[current_slot_blocker or "UNKNOWN_BLOCKER"] = 1
        for order_index, account_id in enumerate(ROTATION_ACCOUNT_IDS):
            if account_id == original_current_id:
                continue
            eligible, blocker = account_monthly_slot_eligibility(
                account_id, state, today, first_slot_month, target_points
            )
            if not eligible:
                key = blocker or "UNKNOWN_BLOCKER"
                replacement_blocker_counts[key] = replacement_blocker_counts.get(key, 0) + 1
                continue
            ready, pace, source, measured = _estimated_ready_date(
                state, account_id, today, target_points, fallback_points_per_week
            )
            replacements.append((ready, order_index, account_id, pace, measured))
        if replacements:
            replacements.sort(key=lambda item: (item[0], item[1]))
            _, _, current_id, _, _ = replacements[0]
            slot_available = True
            replacement_details = (
                f"Account {original_current_id} failed monthly-slot check "
                f"({current_slot_blocker or 'UNKNOWN_BLOCKER'}); "
                f"Account {current_id} temporarily covers its slot."
            )
        else:
            slot_available = False
            blocker_summary = ", ".join(
                f"{name}={count}"
                for name, count in sorted(
                    replacement_blocker_counts.items(),
                    key=lambda item: (-item[1], item[0]),
                )
            )
            replacement_details = (
                f"Account {original_current_id} is blocked by "
                f"{current_slot_blocker or 'UNKNOWN_BLOCKER'}. "
                "No replacement passed the same expiry-, balance-, pace-, and "
                f"annual-ledger-aware monthly readiness checks. "
                f"Blockers across {len(ROTATION_ACCOUNT_IDS)} configured accounts: "
                f"{blocker_summary}. This is a calendar eligibility result; it "
                "does not by itself mean the saved login sessions are expired."
            )

    displaced_id = None
    if current_id != original_current_id:
        displaced_id = original_current_id
        state["displaced_account_id"] = displaced_id
        state["displaced_slot_month"] = first_slot_key
    elif state.get("displaced_slot_month") == first_slot_key:
        displaced_id = state.get("displaced_account_id")
    else:
        state["displaced_account_id"] = None
        state["displaced_slot_month"] = None

    state.pop("backup_active", None)
    state.pop("backup_reason", None)
    state.pop("backup_activated_on", None)

    excluded_ids = {
        account_id for account_id in ROTATION_ACCOUNT_IDS
        if account_requires_manual_reauth(state, account_id)
    }
    # A displaced account is not retired from the rotation. Its current balance
    # and proportional recovery date determine its place in the next queue.
    current_index = ROTATION_ACCOUNT_IDS.index(current_id)
    rotated = [
        ROTATION_ACCOUNT_IDS[(current_index + offset) % len(ROTATION_ACCOUNT_IDS)]
        for offset in range(1, len(ROTATION_ACCOUNT_IDS))
    ]

    projected_candidates: list[tuple[bool, date, int, int, float, float | None]] = []
    for order_index, account_id in enumerate(ROTATION_ACCOUNT_IDS):
        if account_id == current_id or account_id in excluded_ids:
            continue
        ready, pace, source, measured = _estimated_ready_date(
            state, account_id, today, target_points, fallback_points_per_week
        )
        # A projected date cannot make an account usable when its session is
        # missing, its claim switch is paused, or its session is degraded.
        # Keep those accounts as later setup placeholders, behind every active
        # account that the manager can actually operate.
        account_state = state.get("accounts", {}).get(str(account_id), {})
        current_year_ledger_block = (
            first_slot_month.year == today.year
            and not account_refill_budget_available(
                account_state, today, target_points
            )
        )
        ineligible = (
            not account_is_rotation_eligible(account_id, state)
            or current_year_ledger_block
        )
        projected_candidates.append(
            (ineligible, ready, order_index, account_id, pace, measured)
        )
    projected_candidates.sort(key=lambda item: (item[0], item[1], item[2]))

    tail = [item[3] for item in projected_candidates]
    tail.extend(
        item for item in rotated
        if item not in excluded_ids and item != current_id and item not in tail
    )
    order = [current_id] + tail

    # Do not allocate a partial-balance account to a month before its own
    # estimated recovery date can fit inside that month's 1st–14th window.
    # A genuine uncovered month is safer than a fictitious ready balance.
    schedule.clear()
    cursor_month = first_slot_month
    for index, account_id in enumerate(order):
        account_state = state.get("accounts", {}).get(str(account_id), {})
        if index == 0:
            month = first_slot_month  # Preserve the already-active monthly slot.
        else:
            ready_date, _, _, _ = _estimated_ready_date(
                state, account_id, today, target_points, fallback_points_per_week
            )
            earliest_month = first_monthly_window_month(ready_date)
            month = max(cursor_month, earliest_month)
        schedule[str(account_id)] = {
            "target_ready_month": month.strftime("%Y-%m"),
            "target_ready_date": date(month.year, month.month, TARGET_AIM_DAY).isoformat(),
            "target_window_start": month.isoformat(),
            "target_window_end": (
                month + timedelta(days=TARGET_WINDOW_DAYS - 1)
            ).isoformat(),
        }
        cursor_month = add_months(month, 1)

    next_entries = sorted(
        (
            date.fromisoformat(plan["target_ready_date"]),
            int(account_id),
        )
        for account_id, plan in schedule.items()
        if int(account_id) != current_id
    )
    if next_entries:
        next_target_date, next_id = next_entries[0]
        next_slot_month = date(next_target_date.year, next_target_date.month, 1)
        estimated_ready, next_pace, _, next_measured_rate = _estimated_ready_date(
            state, next_id, today, target_points, fallback_points_per_week
        )
        selected_from_enabled_account = account_can_fill_monthly_slot(
            next_id, state, today, next_slot_month, target_points
        )
    else:
        next_slot_month = add_months(first_slot_month, 1)
        current_index = ROTATION_ACCOUNT_IDS.index(current_id)
        next_id = ROTATION_ACCOUNT_IDS[(current_index + 1) % len(ROTATION_ACCOUNT_IDS)]
        estimated_ready, next_pace, _, next_measured_rate = _estimated_ready_date(
            state, next_id, today, target_points, fallback_points_per_week
        )
        selected_from_enabled_account = False

    rotation_size = max(1, len(order))
    required_rate = minimum_weekly_rate_for_rotation(target_points, rotation_size)
    healthy_assigned_count = sum(
        1 for account_id in order
        if account_is_calendar_ready(account_id, state, today, target_points)
    )

    # First-use slots come from each account's own projected recovery month.
    # The long-range forecast only adds a hypothetical nine-month repeat after
    # that first slot; real balance observations will replace the assumption.
    direct_month_accounts: dict[str, int] = {}
    for account_key, account_plan in schedule.items():
        month_key = str(account_plan.get("target_ready_month") or "")
        if re.fullmatch(r"\d{4}-\d{2}", month_key):
            direct_month_accounts[month_key] = int(account_key)

    repeat_month_accounts: dict[str, int] = {}
    forecast_end = add_months(first_slot_month, 12)
    for month_key, account_id in direct_month_accounts.items():
        first_month = date.fromisoformat(f"{month_key}-01")
        repeat_month = add_months(first_month, ROTATION_CYCLE_MONTHS)
        while repeat_month < forecast_end:
            repeat_key = repeat_month.strftime("%Y-%m")
            repeat_month_accounts.setdefault(repeat_key, account_id)
            repeat_month = add_months(repeat_month, ROTATION_CYCLE_MONTHS)

    annual_calendar: list[dict[str, Any]] = []
    for month_offset in range(12):
        month = add_months(first_slot_month, month_offset)
        month_key = month.strftime("%Y-%m")
        is_repeat = month_key not in direct_month_accounts and month_key in repeat_month_accounts
        account_id = direct_month_accounts.get(month_key)
        if account_id is None:
            account_id = repeat_month_accounts.get(month_key)

        window_end = month + timedelta(days=TARGET_WINDOW_DAYS - 1)
        current_target_day = date(month.year, month.month, TARGET_AIM_DAY)
        steady_required_rate = minimum_weekly_rate_for_account_cycle(
            target_points, current_target_day, ROTATION_CYCLE_MONTHS
        )

        if account_id is None:
            annual_calendar.append({
                "month": month_key,
                "account_id": None,
                "label": "UNCOVERED",
                "target_day": current_target_day.isoformat(),
                "window_start": month.isoformat(),
                "window_end": window_end.isoformat(),
                "pace_start_date": None,
                "estimated_ready_date": None,
                "planning_rate_points_per_week": None,
                "measured_weekly_rate_points": None,
                "required_weekly_rate_points": None,
                "steady_state_required_weekly_rate_points": steady_required_rate,
                "slot_status": "UNCOVERED",
                "successful_claim_days": 0,
                "probation_complete": False,
            })
            continue

        account_state = state.get("accounts", {}).get(str(account_id), {})
        storage, enabled = account_configuration(account_id)
        probation = account_claim_probation_progress(state, account_id, today)
        month_balance_projection = account_projected_balance_at_month_start(
            account_state, today, month, target_points
        )
        try:
            balance = max(0, int(account_state.get("last_known_points") or 0))
        except (TypeError, ValueError):
            balance = 0
        projected_start_balance = (
            max(0, int(month_balance_projection.get("projected_valid_points") or 0))
            if month_balance_projection.get("verified")
            else balance
        )
        projected_end_value = month_balance_projection.get(
            "projected_valid_points_at_window_end"
        )
        projected_balance = (
            max(0, int(projected_end_value))
            if projected_start_balance < target_points and type(projected_end_value) is int
            else projected_start_balance
        )
        # Each forecast month uses that calendar year's ledger and the full
        # projected refill gap, not merely one 110-point claim reserve.
        annual_budget = account_annual_credit_budget(
            account_state,
            max(today, month),
            required_credit_points=max(1, target_points - projected_balance),
        )
        measured_rate = estimate_account_weekly_rate(account_state, today)

        if is_repeat:
            previous_slot = add_months(month, -ROTATION_CYCLE_MONTHS)
            previous_target_day = date(
                previous_slot.year, previous_slot.month, TARGET_AIM_DAY
            )
            pace_start_date = previous_target_day
            planning_pace = (
                measured_rate if measured_rate is not None
                else float(fallback_points_per_week)
            )
            slot_required_rate = steady_required_rate
            if measured_rate is not None:
                days_to_target = math.ceil(
                    max(0, target_points - projected_balance) * 7
                    / max(measured_rate, 1.0)
                )
                estimated_date = previous_target_day + timedelta(days=days_to_target)
            else:
                estimated_date = None
        else:
            estimated_date, planning_pace, _, _ = _estimated_ready_date(
                state, account_id, today, target_points, fallback_points_per_week
            )
            recovery_anchor = _state_date(account_state.get("recovery_anchor_date"))
            recovery_target = _state_date(account_state.get("recovery_target_date"))
            if recovery_target is not None:
                pace_start_date = recovery_anchor or today
                slot_required_rate = required_weekly_rate_for_window(
                    projected_balance, target_points, pace_start_date, window_end
                )
                expiry_adjusted_days = math.ceil(
                    max(0, target_points - projected_balance) * 7
                    / max(planning_pace, 1.0)
                )
                estimated_date = max(
                    recovery_target,
                    today + timedelta(days=expiry_adjusted_days),
                )
            else:
                pace_start_date, projection_start_date = first_cycle_pace_dates(
                    account_state, today, current_target_day,
                    target_points, planning_pace,
                )
                remaining = max(0, target_points - projected_balance)
                days_to_target = math.ceil(
                    remaining * 7 / max(planning_pace, 1.0)
                )
                estimated_date = projection_start_date + timedelta(days=days_to_target)
                slot_required_rate = required_weekly_rate_for_window(
                    projected_balance, target_points, pace_start_date, window_end,
                )

        if not storage:
            status = "SETUP_PENDING"
        elif account_requires_manual_reauth(state, account_id):
            status = "LOGIN_REQUIRED"
        elif not enabled:
            status = "CLAIMS_PAUSED"
        elif CLAIM_PROBATION_REQUIRED_FOR_ACTIVATION and not probation["complete"]:
            status = "PROBATION_PENDING"
        elif not month_balance_projection.get("verified"):
            status = "EXPIRY_LEDGER_HOLD"
        elif projected_balance >= target_points:
            status = "ON_TRACK"
        elif not annual_budget.get("allowed"):
            status = "LEDGER_HOLD"
        elif measured_rate is None:
            status = "RATE_PENDING"
        elif slot_required_rate is None or measured_rate < slot_required_rate:
            status = "FIRST_CYCLE_PACE_SHORT" if not is_repeat else "LATE"
        elif measured_rate < steady_required_rate:
            status = "BELOW_BREAK_EVEN"
        elif estimated_date is not None and estimated_date > window_end:
            status = "LATE"
        else:
            status = "ON_TRACK"

        annual_calendar.append({
            "month": month_key,
            "account_id": account_id,
            "label": account_display_name(account_id),
            "target_day": current_target_day.isoformat(),
            "window_start": month.isoformat(),
            "window_end": window_end.isoformat(),
            "pace_start_date": pace_start_date.isoformat(),
            "estimated_ready_date": estimated_date.isoformat() if estimated_date else None,
            "projected_balance_at_window_start": projected_start_balance,
            "projected_balance_at_window_end": projected_end_value,
            "points_expiring_during_window": month_balance_projection.get(
                "points_expiring_during_window"
            ),
            "expiry_confidence": month_balance_projection.get("expiry_confidence"),
            "planning_rate_points_per_week": planning_pace,
            "measured_weekly_rate_points": measured_rate,
            "required_weekly_rate_points": slot_required_rate,
            "steady_state_required_weekly_rate_points": steady_required_rate,
            "slot_status": status,
            "annual_ledger_status": annual_budget.get("status"),
            "annual_points_remaining": annual_budget.get("remaining_annual_headroom"),
            "observed_wallet_balance": balance,
            "projected_balance_at_window_start": (
                projected_balance if month_balance_projection.get("verified") else None
            ),
            "points_expiring_before_window": month_balance_projection.get(
                "points_expired_before_window"
            ),
            "expiry_projection_status": month_balance_projection.get("status"),
            "expiry_projection_confidence": month_balance_projection.get(
                "expiry_confidence"
            ),
            "successful_claim_days": probation["successful_days"],
            "probation_complete": probation["complete"],
            "probation_required_for_activation": CLAIM_PROBATION_REQUIRED_FOR_ACTIVATION,
        })

    configured_active_count = sum(
        1 for account_id in ROTATION_ACCOUNT_IDS
        if account_is_rotation_eligible(account_id, state)
    )
    probation_complete_count = sum(
        1 for account_id in ROTATION_ACCOUNT_IDS
        if account_claim_probation_progress(state, account_id, today)["complete"]
    )
    ledger_approved_count = sum(
        1 for account_id in ROTATION_ACCOUNT_IDS
        if account_refill_budget_available(
            state.get("accounts", {}).get(str(account_id), {}), today, target_points
        )
    )
    configuration_status = (
        f"CONFIGURED_{configured_active_count}_OF_{len(ROTATION_ACCOUNT_IDS)}"
    )
    next_target_day = date(next_slot_month.year, next_slot_month.month, TARGET_AIM_DAY)
    next_required_rate = minimum_weekly_rate_for_account_cycle(
        target_points, next_target_day, rotation_size
    )
    next_account_state = state.get("accounts", {}).get(str(next_id), {})
    next_projection = account_projected_balance_at_month_start(
        next_account_state, today, next_slot_month, target_points
    )
    try:
        next_balance = max(0, int(next_account_state.get("last_known_points") or 0))
    except (TypeError, ValueError):
        next_balance = 0
    next_projected_balance = (
        int(next_projection.get("projected_valid_points") or 0)
        if next_projection.get("verified") else next_balance
    )
    next_budget = account_annual_credit_budget(
        next_account_state,
        max(today, next_slot_month),
        required_credit_points=max(1, target_points - next_projected_balance),
    )
    next_policy_ready = bool(
        next_projection.get("verified")
        and (
            next_projected_balance >= target_points
            or next_budget.get("allowed")
        )
    )

    current_account_state = state.get("accounts", {}).get(str(current_id), {})
    current_projection = account_projected_balance_at_month_start(
        current_account_state, today, first_slot_month, target_points
    )
    try:
        current_balance = max(0, int(current_account_state.get("last_known_points") or 0))
    except (TypeError, ValueError):
        current_balance = 0
    current_projected_balance = (
        int(current_projection.get("projected_valid_points") or 0)
        if current_projection.get("verified") else current_balance
    )
    current_budget = account_annual_credit_budget(
        current_account_state,
        max(today, first_slot_month),
        required_credit_points=max(1, target_points - current_projected_balance),
    )
    current_policy_ready = bool(
        current_projection.get("verified")
        and (
            current_projected_balance >= target_points
            or current_budget.get("allowed")
        )
    )
    next_plan = {
        "month": next_slot_month.strftime("%Y-%m"),
        "account_id": next_id,
        "label": account_display_name(next_id),
        "estimated_ready_date": estimated_ready.isoformat(),
        "planning_rate_points_per_week": next_pace,
        "measured_weekly_rate_points": next_measured_rate,
        "minimum_required_weekly_rate_points": next_required_rate,
        "average_steady_state_required_weekly_rate_points": required_rate,
        "capacity_status": (
            "UNVERIFIED" if next_measured_rate is None
            else "MEASURED_PASS" if next_measured_rate >= next_required_rate
            else "BELOW_BREAK_EVEN"
        ),
        "selected_from_enabled_account": selected_from_enabled_account,
        "annual_ledger_status": next_budget.get("status"),
        "annual_points_remaining": next_budget.get("remaining_annual_headroom"),
        "policy_ready_for_target_year": next_policy_ready,
        "recalculated_on": today.isoformat(),
        "current_slot_account_id": current_id,
        "current_slot_month": first_slot_key,
        "current_slot_available": slot_available,
        "current_slot_blocker_status": current_slot_blocker,
        "replacement_blocker_counts": replacement_blocker_counts,
        "current_slot_policy_ready": current_policy_ready,
        "current_slot_annual_ledger_status": current_budget.get("status"),
        "current_slot_expiry_projection_status": current_projection.get("status"),
        "slot_replacement_reason": replacement_details,
        "rotation_size": rotation_size,
        "required_weekly_rate_points": next_required_rate,
        "healthy_assigned_accounts": healthy_assigned_count,
        "ready_for_monthly_slot_accounts": healthy_assigned_count,
        "configured_active_accounts": configured_active_count,
        "probation_complete_accounts": probation_complete_count,
        "claim_probation_required_for_activation": CLAIM_PROBATION_REQUIRED_FOR_ACTIVATION,
        "annual_ledger_approved_accounts": ledger_approved_count,
        "required_accounts": len(ROTATION_ACCOUNT_IDS),
        "configuration_status": configuration_status,
    }
    # Persist the full rolling forecast as well as the immediate next candidate.
    # Without this, reports/tests cannot inspect the 12-month account allocation.
    state["annual_calendar"] = annual_calendar
    state["next_month_candidate"] = next_plan
    state["calendar_last_recalculated_on"] = today.isoformat()
    return next_plan


def monthly_setup_reminder(state: dict[str, Any], today: date) -> tuple[int, str] | None:
    """Remind on days 20-26 to integrate the next session before its first diagnostic."""
    if not 20 <= today.day <= 26:
        return None

    month_key = today.strftime("%Y-%m")
    reminders = state.get("monthly_reminders", {})
    if reminders.get(month_key):
        return None

    schedule = state.get("account_schedule", {})
    upcoming_month_end = add_months(date(today.year, today.month, 1), 2) - timedelta(days=1)
    eligible_missing: list[int] = []
    for account_id in ROTATION_ACCOUNT_IDS:
        secret, _ = account_configuration(account_id)
        plan = schedule.get(str(account_id), {})
        planned = plan.get("planned_activation_date")
        if secret or not planned:
            continue
        try:
            planned_date = date.fromisoformat(str(planned)[:10])
        except ValueError:
            continue
        if planned_date <= upcoming_month_end:
            eligible_missing.append(account_id)

    if not eligible_missing:
        return None

    next_id = eligible_missing[0]
    plan = schedule.get(str(next_id), {})
    activation = date.fromisoformat(plan["planned_activation_date"])
    target_date = date.fromisoformat(plan["target_ready_date"])
    target_month = date.fromisoformat(f"{plan['target_ready_month']}-01")
    setup_deadline = activation - timedelta(days=1)
    message = (
        f"Xiaomi monthly account setup reminder ({today.strftime('%B %Y')}): prepare {account_display_name(next_id)} (A{next_id}). "
        f"Add its session as GitHub secret MI_STORAGE_STATE_ACCOUNT{next_id}_B64 by "
        f"{setup_deadline.isoformat()} so the manager can complete the first read-only session diagnostic. "
        f"Target: 5,000 points by {target_date.isoformat()}, with the readiness window "
        f"{target_month.strftime('%B %Y')} days 1-14. "
        f"The nine active rotation accounts are enabled by default when their session secret is present; set ENABLE_DAILY_CLAIM_ACCOUNT{next_id}=false to pause one. "
        "No multi-day claim-probation wait is required. The first automated click still requires a successful read-only cloud diagnostic of the new or replaced session. "
        "A measured earning rate requires 28 elapsed days of this account's own balance history; that is a forecasting measurement, not an activation hold. "
        "A login failure still quarantines the session until manual reauthentication succeeds. "
        "Never send session JSON or cookies in Telegram or chat."
    )
    return next_id, message

def send_pending_balance_notifications(
    state: dict[str, Any],
    schedule: dict[str, Any],
    target_points: int,
) -> int:
    """Send separate one-time Telegram alerts for each new ready/spend event."""
    sent_count = 0
    accounts = state.get("accounts", {})
    for account_id in ACCOUNT_IDS:
        account_state = accounts.get(str(account_id), {})
        label = account_display_name(account_id)
        plan = schedule.get(str(account_id), {})

        ready_event = account_state.get("ready_notification_pending")
        if isinstance(ready_event, dict):
            month = plan.get("target_ready_month", "not assigned")
            window_start = plan.get("target_window_start", "")
            window_end = plan.get("target_window_end", "")
            message = (
                "🎉🎉🎉 XIAOMI 5,000 MI POINTS READY 🎉🎉🎉\n\n"
                f"👤 Account: {label} (Account {account_id})\n"
                f"💰 Verified balance: {int(ready_event.get('balance', 0)):,} Mi Points\n"
                f"📅 Detected: {ready_event.get('detected_at', 'time unavailable')}\n"
                f"🔔 Ready cycle: #{ready_event.get('cycle', 1)}\n\n"
                "✅ THIS ACCOUNT HAS REACHED YOUR 5,000-POINT TARGET.\n\n"
                f"🗓️ Current calendar assignment: {month}\n"
                f"🎯 Readiness window: {window_start} to {window_end}\n\n"
                "The manager will keep checking this account and continue its enabled "
                "daily check-ins. It will watch for a balance decrease after you redeem "
                "points, record the amount that disappeared, and recalculate which "
                "account should prepare the next month.\n\n"
                "This is a separate milestone alert, sent once for this ready cycle."
            )
            if send_telegram(message):
                account_state["ready_notification_pending"] = None
                account_state["ready_notification_sent_at"] = datetime.now(IST).isoformat(timespec="seconds")
                sent_count += 1

        milestone_event = account_state.get("balance_milestone_pending")
        if isinstance(milestone_event, dict):
            threshold = int(milestone_event.get("threshold", 0))
            remaining = max(0, target_points - int(milestone_event.get("balance", 0)))
            if threshold >= 4990:
                heading = "🚨 XIAOMI FINAL 5,000-POINT ALERT"
                detail = "Only a few points remain. This account is at the final approach to your 5,000-point target."
            elif threshold >= 4900:
                heading = "🔔 XIAOMI 100-POINT WARNING"
                detail = "This account has entered the final 100-point range before your target."
            else:
                heading = "📈 XIAOMI 200-POINT WARNING"
                detail = "This account is now within 200 points of your target."
            message = (
                f"{heading}\n\n"
                f"👤 Account: {label} (A{account_id})\n"
                f"💰 Verified balance: {int(milestone_event.get('balance', 0)):,} Mi Points\n"
                f"🎯 Target: {target_points:,} Mi Points\n"
                f"📉 Remaining: {remaining:,} points\n"
                f"🕒 Detected: {milestone_event.get('detected_at', 'time unavailable')}\n\n"
                f"{detail}\n"
                "This warning is sent once per earning cycle. The final achievement alert is sent separately at 5,000 or above."
            )
            if send_telegram(message):
                notified = account_state.get("balance_milestones_notified", [])
                if not isinstance(notified, list):
                    notified = []
                if threshold not in notified:
                    notified.append(threshold)
                account_state["balance_milestones_notified"] = sorted(
                    set(int(value) for value in notified)
                )
                account_state["balance_milestone_pending"] = None
                account_state["last_balance_milestone_notified_at"] = datetime.now(IST).isoformat(timespec="seconds")
                sent_count += 1

        decrease_event = account_state.get("balance_decrease_pending")
        if isinstance(decrease_event, dict):
            message = (
                "🧾 XIAOMI MI POINTS BALANCE CHANGE DETECTED\n\n"
                f"👤 Account: {label} (Account {account_id})\n"
                f"⬇️ Previous balance: {int(decrease_event.get('from_points', 0)):,}\n"
                f"💰 Latest balance: {int(decrease_event.get('to_points', 0)):,}\n"
                f"📉 Difference: -{int(decrease_event.get('decrease_points', 0)):,} Mi Points\n"
                f"🕒 Detected: {decrease_event.get('detected_at', 'time unavailable')}\n\n"
                "The manager detected a downward balance change. This may be your "
                "redemption or another Xiaomi balance adjustment; the bot cannot "
                "identify the reason from the balance alone.\n\n"
                "The latest balance has been saved and the future monthly account "
                "selection has been recalculated."
            )
            if send_telegram(message):
                account_state["balance_decrease_pending"] = None
                account_state["last_balance_decrease_notified_at"] = datetime.now(IST).isoformat(timespec="seconds")
                sent_count += 1
    return sent_count


SUCCESS_RESULTS = {
    "DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
    "DAILY_CLAIM_UI_CONFIRMED",
    "ALREADY_CLAIMED_NO_ACTION",
    "ALREADY_CLAIMED",
    "CLAIM_ALREADY_DONE",
}
FAILURE_RESULTS = {
    "ERROR",
    "LOGIN_REQUIRED",
    "DAILY_FIRE_CONTROL_NOT_CONFIRMED",
    "AMBIGUOUS_SELECTOR",
    "CLICK_NOT_VERIFIED",
    "ANDROID_RESTRICTION_DETECTED",
    "CLAIM_STATE_UNCERTAIN",
    "UNVERIFIED_SELECTOR_REJECTED",
    "ERROR_DIAGNOSTIC_NOT_CREATED",
    "LIVE_STREAK_STATUS_UNAVAILABLE_HOLD",
    "BALANCE_UNAVAILABLE_HOLD",
}


def is_failure_record(record: dict[str, Any]) -> bool:
    result_name = str(record.get("result", "UNKNOWN"))
    return (
        record.get("exit_code") not in (None, 0)
        or result_name.startswith("ERROR")
        or result_name in FAILURE_RESULTS
    )


def is_success_record(record: dict[str, Any]) -> bool:
    return str(record.get("result", "UNKNOWN")) in SUCCESS_RESULTS


def format_short_date(value: str | date | None) -> str:
    if not value:
        return "not available"
    try:
        parsed = value if isinstance(value, date) else date.fromisoformat(str(value)[:10])
        return parsed.strftime("%-d %b %Y")
    except (TypeError, ValueError):
        return "not available"


def friendly_account_status(record: dict[str, Any], account_state: dict[str, Any]) -> str:
    """Translate internal result codes into short, user-facing status text."""
    result_name = str(record.get("result", "UNKNOWN"))
    if account_requires_manual_reauth({"accounts": {"x": account_state}}, "x"):
        return "Login needed — refresh this account's session"
    if result_name == "ALREADY_CLAIMED_NO_ACTION":
        return "Today's check-in is already complete"
    if result_name == "DAILY_CLAIM_VERIFIED_POINTS_INCREASED":
        return "Today's check-in completed"
    if result_name in {"DAILY_CLAIM_UI_CONFIRMED", "ALREADY_CLAIMED", "CLAIM_ALREADY_DONE"}:
        return "Check-in confirmed"
    if result_name == "DIAGNOSTIC_ONLY":
        return "Balance monitoring only — claims are disabled" if not record.get("enabled") else "Read-only check — no claim attempted"
    if result_name == "SKIPPED_PACING_WAIT":
        return "Monitoring balance — scheduled start has not arrived"
    if result_name == "TARGET_BALANCE_HELD_NO_CLAIM":
        return "Ready balance held — read-only monitoring; reward claims paused"
    if result_name == "LIVE_STREAK_STATUS_UNAVAILABLE_HOLD":
        return "Safe hold — Xiaomi streak data unavailable; retrying"
    if result_name == "BALANCE_UNAVAILABLE_HOLD":
        return "Safe hold — points balance unavailable; no claim attempted"
    if result_name == "SKIPPED_CLAIMS_DISABLED":
        return "Claims are disabled"
    if result_name == "ERROR_ACCOUNT_TIMEOUT":
        return "Timed out — will retry"
    if result_name.startswith("ERROR") or result_name in FAILURE_RESULTS:
        return "Needs attention — see GitHub Actions"
    return "Check complete"


def collect_manager_issues(
    results: list[dict[str, Any]], state: dict[str, Any]
) -> list[dict[str, Any]]:
    """Return actionable account problems; intentional pauses and read-only checks are not errors."""
    accounts = state.get("accounts", {})
    issues: list[dict[str, Any]] = []
    for record in results:
        account_id = int(record.get("account_id", 0))
        if account_id not in ROTATION_ACCOUNT_IDS:
            continue
        account_state = accounts.get(str(account_id), {})
        result_name = str(record.get("result", "UNKNOWN"))

        if not record.get("configured"):
            title = "Session secret missing"
            action = f"Add MI_STORAGE_STATE_ACCOUNT{account_id}_B64 in GitHub Actions secrets."
        elif result_name == "LOGIN_REQUIRED" or account_requires_manual_reauth(
            {"accounts": {str(account_id): account_state}}, account_id
        ):
            title = "Session logged out"
            action = "Sign in to Xiaomi again, save a fresh session, and replace this account's GitHub secret."
        elif result_name == "LIVE_STREAK_STATUS_UNAVAILABLE_HOLD":
            title = "Xiaomi streak status could not be verified"
            action = (
                "The account was not clicked because a slow pace requires a fresh "
                "Xiaomi streak reading. Check the Actions retry runs; do not change "
                "the session unless the diagnostic also reports a login problem."
            )
        elif result_name in {
            "BALANCE_SNAPSHOT_MISMATCH_REQUIRES_RECONCILIATION",
            "BALANCE_EXPECTATION_UNAVAILABLE_HOLD",
            "BALANCE_SNAPSHOT_CHANGED_BEFORE_CLICK_HOLD",
        }:
            title = "Live wallet differs from the reconciled balance snapshot"
            action = (
                "No claim click was sent. The manager has recorded the latest visible "
                "wallet balance, but the point-lot/annual ledger is held until you "
                "reconcile Xiaomi's actual credit, redemption and expiry history."
            )
        elif is_failure_record(record):
            title = "Claim or session check failed"
            if result_name == "ERROR_ACCOUNT_TIMEOUT":
                action = "The account run timed out. Check the GitHub Actions log; it will retry."
            elif result_name.startswith("ERROR_"):
                action = "Automation error. Open the GitHub Actions run for the exact failure."
            elif result_name in {"ANDROID_RESTRICTION_DETECTED"}:
                action = "Xiaomi blocked or restricted the session. Review the Actions log and resolve any account-side prompt manually."
            else:
                action = "The claim could not be verified. Review the GitHub Actions log before changing the session or selector."
        else:
            continue

        issues.append({
            "account_id": account_id,
            "label": account_display_name(account_id),
            "title": title,
            "action": action,
            "fingerprint": f"{result_name}|{title}",
        })

    # A forecast that cannot reach 5,000 by the end of the assigned 1st-14th
    # window is a planning incident, even if every browser session is healthy.
    # Alert once per account/slot/shortfall and re-arm when the plan changes.
    for account_id in ROTATION_ACCOUNT_IDS:
        account_state = accounts.get(str(account_id), {})
        adaptive = account_state.get("adaptive_pacing", {})
        if not isinstance(adaptive, dict) or adaptive.get("window_feasible") is not False:
            continue
        month = str(adaptive.get("slot_day") or adaptive.get("window_end") or "unknown")
        shortfall = int(adaptive.get("window_shortfall_points", 0) or 0)
        issues.append({
            "account_id": account_id,
            "label": account_display_name(account_id),
            "title": "5,000-point readiness window is mathematically at risk",
            "action": (
                f"The current discrete calendar is short by {shortfall:,} points "
                f"for the assigned slot ({month}). The manager must prioritize "
                "this account or select a verified replacement; do not silently "
                "keep a slower pace."
            ),
            "fingerprint": f"WINDOW_INFEASIBLE|{month}|{shortfall}",
        })

    # Xiaomi India's published Mi Points terms state a 5,000-point
    # per-account calendar-year accumulation cap and a 5,000-point balance
    # cap. Until the Daily Fire treatment and account eligibility are clarified
    # with Xiaomi, surface the arithmetic limit rather than presenting a
    # nine-month refill calendar as an assured monthly-redemption supply.
    policy_capacity = adaptive_planner.validate_fresh_monthly_target_capacity(
        monthly_target=5000,
        fresh_targets_per_year=12,
        account_count=len(ROTATION_ACCOUNT_IDS),
        annual_cap_per_account=5000,
    )
    if not policy_capacity["mathematically_feasible"]:
        issues.append({
            "account_id": 0,
            "label": "FLEET",
            "title": "Fresh monthly 5,000-point cycles exceed the published annual cap ceiling",
            "action": (
                f"Twelve fresh monthly targets require {policy_capacity['annual_required_points']:,} "
                f"points/year. The theoretical ceiling for {len(ROTATION_ACCOUNT_IDS)} "
                f"separately eligible accounts at 5,000 points/account/year is "
                f"{policy_capacity['annual_cap_ceiling_points']:,}, a shortfall of "
                f"{policy_capacity['shortfall_points']:,} points ({policy_capacity['shortfall_cycles']} "
                "full 5,000-point cycles). This assumes each account is independently "
                "eligible; it is not authorization to pool or multiply accounts. "
                "A balance carried forward is not a fresh monthly earning cycle. "
                "Xiaomi's India terms do not expressly clarify Daily Fire's treatment "
                "in the annual cap, so do not treat this calendar as policy-cleared "
                "until Xiaomi confirms the rule in writing."
            ),
            "fingerprint": (
                "XIAOMI_ANNUAL_CAP|"
                f"{policy_capacity['annual_required_points']}|"
                f"{policy_capacity['annual_cap_ceiling_points']}"
            ),
        })

    # A backup is useful only if it is actually eligible to cover the current
    # monthly slot. Surface the absence of a verified replacement immediately.
    candidate = state.get("next_month_candidate", {})
    if isinstance(candidate, dict) and candidate.get("current_slot_available") is False:
        month = str(candidate.get("current_slot_month") or candidate.get("month") or "current")
        reason = str(candidate.get("slot_replacement_reason") or "No account passed the monthly readiness checks.")
        blocker = str(candidate.get("current_slot_blocker_status") or "UNCLASSIFIED_READINESS_BLOCK")
        issues.append({
            "account_id": 0,
            "label": "FLEET",
            "title": "Monthly slot is not currently certifiable",
            "action": (
                f"Monthly slot {month} is not certified. Primary blocker: {blocker}. "
                f"{reason} Review the specific point-lot, expiry, annual-credit, balance, "
                "pace, or session blocker before marking the slot ready."
            ),
            "fingerprint": f"MONTHLY_SLOT_NOT_CERTIFIABLE|{month}|{blocker}|{reason}",
        })

    if (
        isinstance(candidate, dict)
        and candidate.get("current_slot_available") is True
        and (
            candidate.get("current_slot_policy_ready") is False
            or candidate.get("policy_ready_for_target_year") is False
        )
    ):
        month = str(candidate.get("current_slot_month") or "current")
        ledger_status = str(
            candidate.get("current_slot_annual_ledger_status") or "UNVERIFIED"
        )
        next_month = str(candidate.get("month") or "next")
        next_status = str(candidate.get("annual_ledger_status") or "UNVERIFIED")
        issues.append({
            "account_id": 0,
            "label": "FLEET",
            "title": "Monthly slot is mathematically feasible but not policy-cleared",
            "action": (
                f"Current slot {month} has an annual-ledger hold ({ledger_status}); "
                f"next slot {next_month} reports {next_status}. Future-year capacity "
                "is only a forecast until that calendar year's baseline and point lots "
                "are reconciled. No adaptive claim is released by this forecast."
            ),
            "fingerprint": (
                f"ANNUAL_LEDGER_HOLD|{month}|{ledger_status}|"
                f"{next_month}|{next_status}"
            ),
        })
    return issues


def format_manager_issue_alert(issues: list[dict[str, Any]]) -> str:
    """Format one compact alert containing only new actionable account issues."""
    count = len(issues)
    lines = [
        "⚠️ XIAOMI ACCOUNT ALERT",
        f"{count} account{'s' if count != 1 else ''} need{'s' if count == 1 else ''} attention",
        "",
    ]
    for issue in issues:
        lines.append(
            f"{issue['label']} (A{issue['account_id']}) — {issue['title']}"
        )
        lines.append(issue["action"])
        lines.append("")
    run_url = manager_run_url()
    if run_url:
        lines.append(f"GitHub Actions: {run_url}")
    return "\n".join(lines).strip()


def manager_run_url() -> str:
    server = os.getenv("GITHUB_SERVER_URL", "https://github.com").rstrip("/")
    repo = os.getenv("GITHUB_REPOSITORY", "").strip("/")
    run_id = os.getenv("GITHUB_RUN_ID", "").strip()
    if repo and run_id:
        return f"{server}/{repo}/actions/runs/{run_id}"
    return ""


def telegram_issue_state_key(issue: dict[str, Any]) -> str:
    """Return a stable key for each distinct fleet or account issue."""
    account_id = str(issue.get("account_id", "0"))
    fingerprint = str(issue.get("fingerprint", "UNKNOWN"))
    if account_id == "0":
        return f"fleet:{fingerprint}"
    return f"account:{account_id}:{fingerprint}"


def send_manager_issue_alerts(
    results: list[dict[str, Any]], state: dict[str, Any]
) -> bool:
    """Alert immediately on new issues, suppressing repeats until the issue clears."""
    previous = state.get("telegram_issue_state", {})
    if not isinstance(previous, dict):
        previous = {}
    previous = dict(previous)
    current_issues = collect_manager_issues(results, state)
    current = {
        telegram_issue_state_key(issue): issue["fingerprint"]
        for issue in current_issues
    }

    # Older versions stored only one fingerprint per numeric account ID (with
    # "0" shared by all fleet issues). Migrate a legacy entry only when its
    # exact fingerprint is still active, preserving deduplication for that issue.
    for legacy_key, legacy_fingerprint in list(previous.items()):
        if not str(legacy_key).isdigit() or not isinstance(legacy_fingerprint, str):
            continue
        previous.pop(legacy_key, None)
        matching_issue = next(
            (
                issue for issue in current_issues
                if str(issue.get("account_id", "0")) == str(legacy_key)
                and issue["fingerprint"] == legacy_fingerprint
            ),
            None,
        )
        if matching_issue is not None:
            previous[telegram_issue_state_key(matching_issue)] = legacy_fingerprint

    new_issues = [
        issue for issue in current_issues
        if previous.get(telegram_issue_state_key(issue)) != issue["fingerprint"]
    ]

    if not new_issues:
        # Clearing a resolved issue rearms notifications if it happens again later.
        state["telegram_issue_state"] = current
        return False

    if send_telegram(format_manager_issue_alert(new_issues)):
        state["telegram_issue_state"] = current
        return True

    # Keep already-delivered active issues, but do not mark new/changed alerts
    # as sent when Telegram rejects the notification; the next retry can try again.
    state["telegram_issue_state"] = {
        issue_key: fingerprint
        for issue_key, fingerprint in previous.items()
        if current.get(issue_key) == fingerprint
    }
    return False


def daily_points_snapshot(
    account_state: dict[str, Any], today: date
) -> tuple[int | None, int | None, int | None]:
    """Return yesterday's balance, today's balance, and the one-day net change."""
    raw_history = account_state.get("points_history", [])
    if not isinstance(raw_history, list) or not raw_history:
        raw_history = account_state.get("balance_history", [])
    by_day: dict[date, int] = {}
    for item in raw_history if isinstance(raw_history, list) else []:
        if not isinstance(item, dict):
            continue
        observed_day = _state_date(item.get("date"))
        try:
            points = int(item.get("points"))
        except (TypeError, ValueError):
            continue
        if observed_day is not None and points >= 0:
            by_day[observed_day] = points
    current = by_day.get(today)
    previous = by_day.get(today - timedelta(days=1))
    if current is None:
        return None, None, None
    if previous is None:
        return None, current, None
    return previous, current, current - previous


def format_manager_telegram_summary(
    results: list[dict[str, Any]],
    state: dict[str, Any],
    schedule: dict[str, Any],
    today: date,
    mode: str,
    target_points: int,
    next_month_plan: dict[str, Any],
    failures: int,
) -> str:
    """Create a useful daily report from the whole day's persisted account state."""
    configured = [item for item in results if item.get("configured")]
    checked_count = len(configured)
    already_results = {
        "ALREADY_CLAIMED_NO_ACTION",
        "ALREADY_CLAIMED",
        "CLAIM_ALREADY_DONE",
    }
    final_already = sum(str(item.get("result")) in already_results for item in configured)
    issues = collect_manager_issues(results, state)
    account_issues = [
        item for item in issues
        if int(item.get("account_id", 0)) in ROTATION_ACCOUNT_IDS
    ]
    fleet_issues = [
        item for item in issues
        if int(item.get("account_id", 0)) not in ROTATION_ACCOUNT_IDS
    ]
    monitoring = sum(
        str(item.get("result")) in {
            "DIAGNOSTIC_ONLY", "SKIPPED_PACING_WAIT", "SKIPPED_CLAIMS_DISABLED",
            "LIVE_STREAK_STATUS_UNAVAILABLE_HOLD"
        }
        for item in configured
    )

    accounts = state.get("accounts", {}) if isinstance(state, dict) else {}
    today_key = today.isoformat()
    daily_successful = 0
    daily_automated = 0
    current_results = {
        int(item.get("account_id", 0)): item
        for item in configured
        if item.get("account_id") is not None
    }
    completed_claim_results = {
        "DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
        "DAILY_CLAIM_UI_CONFIRMED",
        "ALREADY_CLAIMED_NO_ACTION",
        "ALREADY_CLAIMED",
        "CLAIM_ALREADY_DONE",
    }
    automated_claim_results = {
        "DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
        "DAILY_CLAIM_UI_CONFIRMED",
    }
    for account_id in ROTATION_ACCOUNT_IDS:
        account_state = accounts.get(str(account_id), {})
        signed_dates = account_state.get("xiaomi_signed_dates", [])
        trial = account_state.get("claim_probation", {})
        automated_days = (
            trial.get("automated_claim_days", [])
            if isinstance(trial, dict) else []
        )
        if not isinstance(signed_dates, list):
            signed_dates = []
        if not isinstance(automated_days, list):
            automated_days = []
        run_result = str(
            current_results.get(account_id, {}).get("result", "UNKNOWN")
        )
        if signed_dates:
            # Once an account has a signed-date history, trust it rather than
            # inferring a claim from a read-only diagnostic or probation record.
            daily_successful += today_key in signed_dates
        else:
            # Legacy accounts without typed streak history use only explicit
            # check-in result codes from this run as a compatibility fallback.
            daily_successful += run_result in completed_claim_results
        daily_automated += (
            today_key in automated_days
            or run_result in automated_claim_results
        )


    snapshots: dict[int, tuple[int | None, int | None, int | None]] = {}
    measured_changes: list[int] = []
    for account_id in ROTATION_ACCOUNT_IDS:
        account_state = accounts.get(str(account_id), {})
        snapshot = daily_points_snapshot(account_state, today)
        snapshots[account_id] = snapshot
        if snapshot[2] is not None:
            measured_changes.append(snapshot[2])

    healthy_sessions = sum(
        accounts.get(str(account_id), {}).get("session_health") == "healthy"
        for account_id in ROTATION_ACCOUNT_IDS
    )
    mode_label = "Final daily report" if mode == "claim" else "Diagnostic report"
    lines = [
        "🔥 XIAOMI DAILY OPERATIONS",
        f"📅 {today.strftime('%A · %d %b %Y')}  |  {mode_label}",
        "━━━━━━━━━━━━━━━━━━",
        f"🔍 Accounts checked this run: {checked_count}/{len(ROTATION_ACCOUNT_IDS)}",
        f"✅ Check-ins complete: {daily_successful}/{len(ROTATION_ACCOUNT_IDS)}",
        f"🤖 Bot-confirmed claims today: {daily_automated}",
    ]
    if final_already:
        lines.append(f"🔁 Final verification: {final_already} already claimed")
    if measured_changes:
        net_change = sum(measured_changes)
        sign = "+" if net_change > 0 else ""
        lines.append(
            f"💰 Daily balance movement: {sign}{net_change:,} Mi Points "
            f"({len(measured_changes)}/{len(ROTATION_ACCOUNT_IDS)} balances compared)"
        )
    ledger_ready_count = 0
    for account_id in ROTATION_ACCOUNT_IDS:
        account_state = accounts.setdefault(str(account_id), {})
        ledger_ready_count += bool(
            account_annual_credit_budget(account_state, today).get("allowed")
        )
    global_release_open = adaptive_claims_release_authorized()
    # The annual credit/expiry ledger controls point-credit forecasting, not
    # whether an otherwise eligible Daily Fire check-in may be attempted.
    lines.append(
        f"🧮 Daily check-in actions: {'RELEASED' if global_release_open else 'HOLD'} "
        f"(credit-ledger forecasts ready {ledger_ready_count}/{len(ROTATION_ACCOUNT_IDS)}; "
        f"global switch {'ON' if global_release_open else 'OFF'})"
    )
    lines.extend([
        "",
        "📊 ACCOUNT-BY-ACCOUNT",
    ])

    result_by_id = {
        int(item.get("account_id", 0)): item
        for item in results
        if item.get("account_id") is not None
    }
    for account_id in ROTATION_ACCOUNT_IDS:
        label = account_display_name(account_id)
        previous, current, change = snapshots[account_id]
        if current is None:
            record = result_by_id.get(account_id, {})
            current = record.get("after_points")
            if current is None:
                current = record.get("before_points")
            if current is None:
                current = accounts.get(str(account_id), {}).get("last_known_points")
        if current is None:
            lines.append(f"• {label} (A{account_id}) — balance not verified")
        elif change is not None and previous is not None:
            sign = "+" if change > 0 else ""
            lines.append(
                f"• {label} (A{account_id})  {previous:,} → {current:,}  ({sign}{change:,})"
            )
        else:
            lines.append(f"• {label} (A{account_id})  balance: {int(current):,}  (daily change unavailable)")

    lines.extend([
        "━━━━━━━━━━━━━━━━━━",
        f"🛡️ Healthy sessions: {healthy_sessions}/{len(ROTATION_ACCOUNT_IDS)}",
    ])
    if monitoring:
        lines.append(f"⏸️ Not attempted / monitoring: {monitoring}")
    if account_issues:
        lines.append(
            f"⚠️ Accounts needing attention: {len(account_issues)} — details sent separately"
        )
    elif daily_successful == len(ROTATION_ACCOUNT_IDS):
        lines.append("✅ All active accounts completed today's check-in. No account errors.")
    else:
        lines.append("ℹ️ Review required: not all active check-ins are confirmed.")
    if fleet_issues:
        lines.append(
            f"⚠️ Fleet-level policy or calendar warnings: {len(fleet_issues)} — details sent separately"
        )
    return "\n".join(lines)

def automation_runtime_authorized() -> bool:
    """Require explicit operator release and Xiaomi terms clearance before any child run."""
    enabled = os.getenv("XIAOMI_AUTOMATION_ENABLED", "false").strip().lower()
    terms_confirmed = os.getenv("XIAOMI_AUTOMATION_TERMS_CONFIRMED", "false").strip().lower()
    return enabled == "true" and terms_confirmed == "true"


def main() -> int:
    if not automation_runtime_authorized():
        print(
            "AUTOMATION_PAUSED_TERMS_CLEARANCE_REQUIRED: manager stopped before loading "
            "account state or launching any Xiaomi browser child. Both XIAOMI_AUTOMATION_ENABLED "
            "and XIAOMI_AUTOMATION_TERMS_CONFIRMED must be explicitly true only after written "
            "Xiaomi clearance and a reviewed release."
        )
        return 2
    mode = os.getenv("MANAGER_MODE", "claim").strip().lower()
    if mode not in {"claim", "diagnostic"}:
        print("MANAGER_MODE must be 'claim' or 'diagnostic'.")
        return 2

    release_gate_open = adaptive_claims_release_authorized()
    if mode == "claim" and not release_gate_open:
        print(
            "ADAPTIVE CLAIM RELEASE GATE CLOSED: read-only diagnostics only. "
            "Do not enable automated adaptive claims until Xiaomi policy treatment "
            "is confirmed and the annual-credit/expiry ledger has passed acceptance."
        )

    target_points = positive_int_env("TARGET_POINTS", 5000)
    fallback_points_per_week = positive_int_env("POINTS_PER_WEEK", 170)
    timeout_seconds = positive_int_env("ACCOUNT_RUN_TIMEOUT_SECONDS", 540)
    try:
        gaps = [int(part.strip()) for part in os.getenv("MANAGER_GAP_MINUTES", "5,10,15").split(",") if part.strip()]
        gaps = [gap for gap in gaps if gap > 0]
    except ValueError:
        gaps = [5, 10, 15]
    if not gaps:
        gaps = [5, 10, 15]

    try:
        state = load_state()
    except RuntimeError as exc:
        print(str(exc))
        return 2

    ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
    MANAGER_ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
    now_ist = datetime.now(IST)
    today = now_ist.date()
    initialize_account_claim_probation(state)
    for ledger_account_id in ACCOUNT_IDS:
        ledger_account = state.setdefault("accounts", {}).setdefault(
            str(ledger_account_id), {"label": account_display_name(ledger_account_id)}
        )
        mi_points_ledger.ensure_account_ledger(ledger_account, today)
    schedule = initialize_account_schedule(state, today, fallback_points_per_week)
    refresh_pacing_schedule(
        state, schedule, today, target_points, fallback_points_per_week
    )
    adaptive_plans = prepare_all_adaptive_plans(state, today, target_points)

    print(f"Xiaomi nine-account manager | {now_ist.isoformat()} | mode={mode}")
    print(
        f"Monthly goal: {target_points} points by the 7th, with a valid readiness window "
        f"on days 1-14. No multi-day claim-probation period is required for activation. "
        f"New or replaced sessions still need one successful read-only diagnostic before the first click. "
        f"{fallback_points_per_week}/week is a planning fallback, not proof of earning capacity. "
        f"A measured rate requires {MIN_PACE_OBSERVATION_DAYS} elapsed days of the account's own balance history."
    )
    print(
        f"Active monthly rotation: {len(ROTATION_ACCOUNT_IDS)} accounts; "
        f"break-even is approximately {minimum_weekly_rate_for_rotation(target_points, len(ROTATION_ACCOUNT_IDS))} "
        "net points/week per account from zero."
    )
    for account_key, plan in sorted(
        schedule.items(), key=lambda item: item[1].get("target_ready_month", "9999-99")
    ):
        account_id = int(account_key)
        pace = plan.get("planning_rate_points_per_week", fallback_points_per_week)
        print(
            f"  {account_display_name(account_id)}: start {plan.get('planned_activation_date', 'unplanned')} "
            f"(pace {pace}/week; {plan.get('pacing_source', 'not yet measured')}; "
            f"capacity {plan.get('capacity_status', 'UNVERIFIED')}) "
            f"-> aim {plan['target_ready_date']} "
            f"(window {plan['target_window_start']} to {plan['target_window_end']})"
        )
    rotation_text = " -> ".join(
        f"{account_display_name(account_id)} (A{account_id})" for account_id in ROTATION_ACCOUNT_IDS
    )
    print(f"Monthly rotation: {rotation_text} (nine active slots; HIRAL A6 active).")
    print(
        "Adaptive pacing uses only 10/20/30/40/50/60/170 points per seven-day segment. "
        "Every segment schedules at least one check-in; 170 means seven consecutive claims."
    )
    for account_id in ACCOUNT_IDS:
        account_plan = adaptive_plans[account_id]
        account_state = state.get("accounts", {}).get(str(account_id), {})
        decision, reason, tier = adaptive_daily_claim_decision(account_state, today)
        calendar = account_plan.get("calendar", {})
        segment = adaptive_planner.weekly_segment_for_date(calendar, today)
        segment_tier = segment.get("tier") if segment else None
        print(
            f"  {account_display_name(account_id)} adaptive pace={segment_tier} "
            f"today={'CLAIM' if decision else 'MONITOR/WAIT'} ({reason}); "
            f"day-14-feasible={account_plan.get('window_feasible')} "
            f"shortfall={account_plan.get('window_shortfall_points', 0)}"
        )

    results: list[dict[str, Any]] = []
    eligible_count = 0
    pacing_wait_count = 0
    for index, account_id in enumerate(ACCOUNT_IDS):
        storage, enabled = account_configuration(account_id)
        account_state = state.get("accounts", {}).get(str(account_id), {})
        needs_reauth = account_requires_manual_reauth(state, account_id)
        is_degraded = account_state.get("session_health") == "degraded"
        has_schedule = str(account_id) in schedule
        probation_complete = claim_probation_gate_satisfied(state, account_id, today)
        scheduled_claim, decision_reason, selected_tier = adaptive_daily_claim_decision(
            account_state, today
        )
        required_credit_points = required_credit_points_for_daily_decision(
            account_state, today, decision_reason, selected_tier
        )
        wallet_reserve_points = wallet_reserve_points_for_daily_decision(
            decision_reason, selected_tier, required_credit_points
        )
        annual_budget = account_annual_credit_budget(
            account_state, today, required_credit_points=required_credit_points
        )
        annual_budget_allowed = bool(annual_budget.get("allowed"))
        probation_monitoring = probation_monitoring_required(
            manager_mode=mode,
            configured=bool(storage),
            enabled=enabled,
            probation_complete=probation_complete,
            scheduled_claim=scheduled_claim,
        )

        waiting_for_pacing = (
            mode == "claim"
            and bool(storage)
            and enabled
            and probation_complete
            and has_schedule
            and not scheduled_claim
        )

        skip_repeat = should_skip_repeat_account_run(
            mode=mode,
            account_state=account_state,
            today=today,
            probation_complete=probation_complete,
            needs_reauth=needs_reauth,
            is_degraded=is_degraded,
        )
        if skip_repeat:
            account_mode = "skip"
            print(
                f"[{account_display_name(account_id)}] Already verified signed today; "
                "skipping a redundant scheduled retry."
            )
        elif mode == "diagnostic":
            account_mode = "diagnostic"
        elif not release_gate_open:
            account_mode = "diagnostic"
            if storage:
                print(
                    f"[{account_display_name(account_id)}] Adaptive claims held: "
                    "release gate is closed; performing read-only monitoring only."
                )
        elif needs_reauth:
            account_mode = "diagnostic"
            if storage:
                print(f"[{account_display_name(account_id)}] LOGIN REQUIRED: read-only checks continue; refresh its session manually in GitHub Secrets.")
        elif is_degraded:
            account_mode = "diagnostic"
            print(f"[{account_display_name(account_id)}] Quarantined after repeated failures; read-only recovery check only.")
        elif not enabled:
            account_mode = "diagnostic"
            if storage:
                print(f"[{account_display_name(account_id)}] Monitor-only: claims are disabled; balance will still be checked.")
        elif storage and account_requires_initial_diagnostic(account_state):
            account_mode = "diagnostic"
            print(f"[{account_display_name(account_id)}] New or replaced session: read-only cloud diagnostic required before its first automated claim.")
        elif probation_monitoring:
            account_mode = "diagnostic"
            print(
                f"[{account_display_name(account_id)}] Session probation observation: "
                "read-only health check today; the discrete weekly calendar controls "
                "whether a reward claim is due."
            )
        elif waiting_for_pacing:
            account_mode = "diagnostic"
            pacing_wait_count += 1
            print(
                f"[{account_display_name(account_id)}] Adaptive pacing wait: no claim click; "
                f"read-only check. Today decision={decision_reason}; planned tier={selected_tier}."
            )
        else:
            account_mode = "claim"

        diagnostic_preflight_eligible = (
            mode == "claim"
            and release_gate_open
            and not probation_monitoring
            and account_mode == "diagnostic"
            and bool(storage)
            and enabled
            and not needs_reauth
            and not is_degraded
        )
        if account_mode == "skip":
            known_balance = account_state.get("last_known_points")
            result = {
                "account_id": account_id,
                "label": account_display_name(account_id),
                "configured": bool(storage),
                "enabled": enabled,
                "mode": "skip",
                "exit_code": 0,
                "result": "ALREADY_CLAIMED_NO_ACTION",
                "browser_launched": False,
                "before_points": known_balance,
                "after_points": known_balance,
                "known_points": known_balance,
                "decision_reason": "FRESH_SIGNED_TODAY_STATE_REUSED",
            }
        else:
            result = run_one_account(
                account_id, state, account_mode, timeout_seconds,
                decision_reason=decision_reason,
                track_probation=(mode == "claim"),
                annual_budget_allowed=annual_budget_allowed,
                required_credit_points=required_credit_points,
                wallet_reserve_points=wallet_reserve_points,
            )

        # The diagnostic is a preflight for every scheduled click that was
        # held back by first-session verification, probation, or slow pacing.
        # Use its fresh Xiaomi API result immediately; do not wait for a later
        # scheduled retry to capture a mandatory seventh-day bonus or a due
        # calendar claim.
        if diagnostic_preflight_eligible:
            fresh_reason = fresh_diagnostic_claim_decision(
                result,
                today,
                scheduled_claim=scheduled_claim,
                weekly_tier=selected_tier,
                target_points=target_points,
            )
            if fresh_reason == "BREAK_STREAK_BEFORE_UNPLANNED_SEVENTH_DAY_BONUS":
                account_state["adaptive_replan_after"] = (
                    today + timedelta(days=1)
                ).isoformat()
                print(
                    f"[{account_display_name(account_id)}] Fresh Xiaomi status "
                    "shows a five-day streak. Holding this slow-tier claim to "
                    "avoid an unplanned 170-point week; the plan will recalculate tomorrow."
                )
            elif fresh_reason:
                _, refreshed_decision_reason, refreshed_tier = adaptive_daily_claim_decision(
                    account_state, today
                )
                if fresh_reason == "PROTECT_SEVENTH_DAY_BONUS":
                    refreshed_decision_reason = fresh_reason
                refreshed_required_credit_points = required_credit_points_for_daily_decision(
                    account_state,
                    today,
                    refreshed_decision_reason or fresh_reason,
                    refreshed_tier if refreshed_tier is not None else selected_tier,
                )
                refreshed_annual_budget = account_annual_credit_budget(
                    account_state,
                    today,
                    required_credit_points=refreshed_required_credit_points,
                )
                refreshed_wallet_reserve_points = wallet_reserve_points_for_daily_decision(
                    refreshed_decision_reason or fresh_reason,
                    refreshed_tier if refreshed_tier is not None else selected_tier,
                    refreshed_required_credit_points,
                )
                if not diagnostic_preflight_release_allowed(
                    account_state,
                    today,
                    release_gate_open,
                    required_credit_points=refreshed_required_credit_points,
                ):
                    print(
                        f"[{account_display_name(account_id)}] Same-run claim held: "
                        "global release gate is closed."
                    )
                    fresh_reason = None
                else:
                    print(
                        f"[{account_display_name(account_id)}] Fresh Xiaomi diagnostic "
                        f"authorizes same-run action: {fresh_reason}."
                    )
                    result = run_one_account(
                        account_id, state, "claim", timeout_seconds,
                        decision_reason=fresh_reason,
                        track_probation=(mode == "claim"),
                        annual_budget_allowed=bool(refreshed_annual_budget.get("allowed")),
                        required_credit_points=refreshed_required_credit_points,
                        wallet_reserve_points=refreshed_wallet_reserve_points,
                    )
                if waiting_for_pacing:
                    pacing_wait_count = max(0, pacing_wait_count - 1)
            elif scheduled_claim and fresh_diagnostic_streak_unavailable(result, today):
                # A due slow-tier click is not safe without a fresh typed streak
                # observation. Make the hold actionable so it cannot be
                # mistaken for a successful diagnostic or a completed claim.
                result["result"] = "LIVE_STREAK_STATUS_UNAVAILABLE_HOLD"
                result["exit_code"] = 0
                account_state["last_result"] = "LIVE_STREAK_STATUS_UNAVAILABLE_HOLD"
                account_state["adaptive_replan_after"] = (
                    today + timedelta(days=1)
                ).isoformat()
                print(
                    f"[{account_display_name(account_id)}] Scheduled claim held: "
                    "Xiaomi streak state was not verifiable; the manager will retry "
                    "after a fresh next-day diagnostic."
                )

        results.append(result)

        launched = bool(result.get("browser_launched"))
        if storage:
            eligible_count += 1
        if launched:
            remaining_due = False
            for next_id in ACCOUNT_IDS[index + 1:]:
                next_storage, _ = account_configuration(next_id)
                if not next_storage:
                    continue
                next_state = state.get("accounts", {}).get(str(next_id), {})
                next_probation_complete = claim_probation_gate_satisfied(
                    state, next_id, today
                )
                next_needs_reauth = account_requires_manual_reauth(state, next_id)
                next_is_degraded = next_state.get("session_health") == "degraded"
                if should_skip_repeat_account_run(
                    mode=mode,
                    account_state=next_state,
                    today=today,
                    probation_complete=next_probation_complete,
                    needs_reauth=next_needs_reauth,
                    is_degraded=next_is_degraded,
                ):
                    continue
                remaining_due = True
                break
            if remaining_due:
                wait_between_accounts(gaps, account_display_name(next_id))

    successes = sum(1 for record in results if is_success_record(record))
    failures = sum(1 for record in results if is_failure_record(record))

    next_month_plan = update_dynamic_monthly_calendar(
        state, today, target_points, fallback_points_per_week
    )
    refresh_pacing_schedule(
        state, schedule, today, target_points, fallback_points_per_week
    )
    adaptive_plans = prepare_all_adaptive_plans(state, today, target_points)

    reminder = monthly_setup_reminder(state, today)
    summary_message = format_manager_telegram_summary(
        results=results,
        state=state,
        schedule=schedule,
        today=today,
        mode=mode,
        target_points=target_points,
        next_month_plan=next_month_plan,
        failures=failures,
    )
    if reminder:
        _, reminder_text = reminder
        summary_message += "\n\n" + reminder_text
    if mode == "claim" and not release_gate_open:
        summary_message += (
            "\n\n⛔ ADAPTIVE CLAIMS HELD — read-only monitoring only. "
            "Enable XIAOMI_ADAPTIVE_CLAIMS_RELEASED only after written Xiaomi policy "
            "clarification and annual-credit/expiry ledger acceptance."
        )
    print(summary_message)

    state["last_manager_run_ist"] = now_ist.isoformat()
    state["target_points"] = target_points
    state["planning_points_per_week"] = fallback_points_per_week
    state["last_mode"] = mode
    state["last_run_summary"] = {
        "date_ist": today.isoformat(),
        "configured_accounts_attempted": eligible_count,
        "pacing_wait_count": pacing_wait_count,
        "claim_result_count": successes,
        "error_count": failures,
        "adaptive_claim_release_gate_open": release_gate_open,
        "annual_credit_ledger": {
            str(account_id): account_annual_credit_budget(
                state.get("accounts", {}).get(str(account_id), {}), today
            )
            for account_id in ACCOUNT_IDS
        },
        "adaptive_pacing": {
            str(account_id): {
                "weekly_tier": (
                    (segment := adaptive_planner.weekly_segment_for_date(
                        adaptive_plans[account_id].get("calendar", {}), today
                    ) or {}).get("tier")
                ),
                "today_claim_scheduled": adaptive_daily_claim_decision(
                    state.get("accounts", {}).get(str(account_id), {}), today
                )[0],
                "window_feasible": adaptive_plans[account_id].get("window_feasible"),
                "window_shortfall_points": adaptive_plans[account_id].get("window_shortfall_points", 0),
            }
            for account_id in ACCOUNT_IDS
        },
    }
    try:
        save_state(state)
    except Exception as exc:
        print(f"ERROR saving manager state: {type(exc).__name__}: {exc}")
        return 1

    pending_notifications_sent = send_pending_balance_notifications(
        state, schedule, target_points
    )
    try:
        save_state(state)
    except Exception as exc:
        print(f"ERROR saving notification state: {type(exc).__name__}: {exc}")
        return 1

    # Actionable account issues are alerted on every run, including retries.
    # The saved fingerprint suppresses duplicate alerts until the issue clears.
    send_manager_issue_alerts(results, state)
    try:
        save_state(state)
    except Exception as exc:
        print(f"ERROR saving Telegram issue state: {type(exc).__name__}: {exc}")
        return 1

    telegram_sent = False
    if env_bool("MANAGER_NOTIFY_SUMMARY", True):
        telegram_sent = send_telegram(summary_message[:3900])
    else:
        print("Daily summary suppressed on this retry slot; new issue alerts remain enabled.")
    if reminder and telegram_sent:
        reminder_account_id, _ = reminder
        month_key = today.strftime("%Y-%m")
        state.setdefault("monthly_reminders", {})[month_key] = {
            "account_id": reminder_account_id,
            "sent_on": today.isoformat(),
        }
        try:
            save_state(state)
        except Exception as exc:
            print(f"ERROR saving reminder delivery status: {type(exc).__name__}: {exc}")
            return 1

    return 1 if failures else 0

if __name__ == "__main__":
    raise SystemExit(main())
