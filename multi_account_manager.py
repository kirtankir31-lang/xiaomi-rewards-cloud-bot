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

import practical_reasoning

import streak_memory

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
    *,
    allow_year_rollover: bool = True,
) -> dict[str, Any]:
    """Return the annual-cap budget for the exact required points."""
    if required_credit_points > mi_points_ledger.ANNUAL_ACCUMULATION_CAP:
        return {
            "allowed": False,
            "status": "CROSS_YEAR_STREAK_COMMITMENT_UNVERIFIED",
            "required_credit_points": required_credit_points,
        }
    mi_points_ledger.ensure_account_ledger(
        account_state, today, allow_year_rollover=allow_year_rollover
    )
    return mi_points_ledger.annual_claim_budget(
        account_state,
        today=today,
        required_credit_points=required_credit_points,
        allow_year_rollover=allow_year_rollover,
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

    wallet_policy = mi_points_ledger.evaluate_wallet_limit_policy(
        account_state, observed_balance=current_balance, as_of=today
    )
    if not wallet_policy["policy_valid"]:
        return {
            "verified": False,
            "status": str(wallet_policy["status"]),
            "observed_balance": current_balance,
            "published_wallet_limit": mi_points_ledger.PUBLISHED_WALLET_BALANCE_LIMIT,
            "effective_wallet_limit": wallet_policy["effective_wallet_limit"],
            "excess_above_published_limit": wallet_policy["excess_above_published_limit"],
            "observed_on": observed_on.isoformat(),
            "projected_valid_points": None,
            "projected_valid_points_at_window_end": None,
            "points_expired_before_window": None,
            "points_expiring_during_window": None,
            "window_projection_verified": False,
        }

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
PRIMARY_ACCOUNT_COUNT = len(ROTATION_ACCOUNT_IDS)


def current_open_slot_month(today: date) -> date:
    """Return the current open monthly readiness window (1st-14th)."""
    today_month = date(today.year, today.month, 1)
    if today.day <= TARGET_WINDOW_DAYS:
        return today_month
    return add_months(today_month, 1)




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
    observed_on = _state_date(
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

    commitment = _state_date(account_state.get("xiaomi_seventh_day_commitment_date"))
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
    account_id: int,
    schedule: dict[str, Any],
    today: date,
    *,
    account_state: dict[str, Any] | None = None,
    target_points: int = 5000,
    ideal_points_per_week: int = 170,
) -> tuple[date, date, date]:
    """Return (slot aim day, 14th-day window end, active planning deadline)."""
    plan = schedule.get(str(account_id), {}) if isinstance(schedule, dict) else {}
    slot_day = _state_date(plan.get("target_ready_date"))
    window_end = _state_date(plan.get("target_window_end"))
    if slot_day is not None:
        if window_end is None:
            window_end = date(slot_day.year, slot_day.month, 1) + timedelta(days=TARGET_WINDOW_DAYS - 1)
        if today <= slot_day:
            return slot_day, window_end, slot_day
        if today <= window_end:
            return slot_day, window_end, window_end

    # Without an assigned certified slot, plan against a neutral balance-derived
    # theoretical horizon from today rather than any hard-coded fixed month.
    balance = 0
    if isinstance(account_state, dict):
        try:
            balance = max(0, int(account_state.get("last_known_points") or 0))
        except (TypeError, ValueError):
            balance = 0
    ideal_days = math.ceil(max(0, target_points - balance) * 7 / max(ideal_points_per_week, 1))
    ideal_ready = today + timedelta(days=ideal_days)
    target_month = max(current_open_slot_month(today), first_monthly_window_month(ideal_ready))
    slot_day = date(target_month.year, target_month.month, TARGET_AIM_DAY)
    window_end = target_month + timedelta(days=TARGET_WINDOW_DAYS - 1)
    deadline = slot_day if today <= slot_day else window_end
    return slot_day, window_end, deadline


def ensure_account_adaptive_plan(
    state: dict[str, Any], account_id: int, today: date, target_points: int
) -> dict[str, Any]:
    """Create or retain one account's explicit weekly-tier/daily-date calendar."""
    accounts = state.setdefault("accounts", {})
    account = accounts.setdefault(str(account_id), {})
    schedule = state.get("account_schedule", {})
    ideal_rate = positive_int_env("POINTS_PER_WEEK", 170)
    slot_assigned = bool(
        isinstance(schedule, dict)
        and isinstance(schedule.get(str(account_id)), dict)
        and _state_date(schedule[str(account_id)].get("target_ready_date")) is not None
    )
    slot_day, window_end, preferred_deadline = account_adaptive_deadline(
        account_id,
        schedule,
        today,
        account_state=account,
        target_points=target_points,
        ideal_points_per_week=ideal_rate,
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
    last_replanned_on = _state_date(existing.get("last_replanned_on"))
    redemption = mi_points_ledger.latest_redemption_summary(account, today=today)
    redeemed_on = _state_date(redemption.get("redeemed_on")) if isinstance(redemption, dict) else None
    redemption_after_plan = bool(
        redeemed_on is not None
        and (last_replanned_on is None or redeemed_on > last_replanned_on)
    )
    existing_slot_assigned = existing.get("slot_assigned")
    slot_assignment_changed = (
        existing_slot_assigned is not None
        and bool(existing_slot_assigned) != slot_assigned
    )
    expiry_reduced_valid_balance = False
    ledger = account.get(mi_points_ledger.LEDGER_KEY)
    if isinstance(ledger, dict) and ledger.get("point_lots_reconciled") is True:
        proj_window_end = mi_points_ledger.projected_valid_point_balance(
            account, as_of=window_end
        )
        if proj_window_end.get("verified") and int(proj_window_end.get("projected_valid_points") or 0) < baseline_balance:
            expiry_reduced_valid_balance = True

    existing_deadline = _state_date(existing.get("calendar_deadline"))
    plan_valid = (
        existing.get("planner_version") == adaptive_planner.PLANNER_VERSION
        and existing.get("slot_day") == slot_day.isoformat()
        and existing_deadline is not None
        and segment is not None
        and balance >= baseline_balance
        and not replan_due
        and not redemption_after_plan
        and not slot_assignment_changed
        and not expiry_reduced_valid_balance
        and planning_start <= existing_deadline
    )
    if plan_valid:
        if "pacing_comparison" not in existing or "best_achievable_alternative" not in existing:
            pacing_comparison = adaptive_planner.compare_weekly_pacing_alternatives(
                start_date=planning_start,
                preferred_deadline=max(planning_start, preferred_deadline),
                window_end=max(planning_start, window_end),
                balance=balance,
                target=target_points,
            )
            existing["pacing_comparison"] = pacing_comparison
            existing["best_achievable_alternative"] = pacing_comparison["best_achievable_alternative"]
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
    pacing_comparison = adaptive_planner.compare_weekly_pacing_alternatives(
        start_date=planning_start,
        preferred_deadline=max(planning_start, preferred_deadline),
        window_end=max(planning_start, window_end),
        balance=balance,
        target=target_points,
    )
    adaptive = {
        "planner_version": adaptive_planner.PLANNER_VERSION,
        "slot_assigned": slot_assigned,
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
        "pacing_comparison": pacing_comparison,
        "best_achievable_alternative": pacing_comparison["best_achievable_alternative"],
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

    live_says_unsigned_today = (
        observed_on == today
        and account_state.get("xiaomi_streak_source") == "rewardcenter_api"
        and account_state.get("xiaomi_has_signed_today") is False
    )
    if not live_says_unsigned_today and streak_memory.is_day_claimed(account_state, today):
        return False, "XIAOMI_ALREADY_SIGNED_TODAY", None

    if should_force_seventh_day_claim(account_state, today):
        return True, "PROTECT_SEVENTH_DAY_BONUS", 170

    effective_streak = streak_memory.resolve_effective_streak_state(account_state, today)
    if (
        observed_on != today
        and effective_streak.get("status") == "CONFLICT"
    ):
        return False, "STREAK_HISTORY_CONFLICT_HOLD", None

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
    verified_dates = {
        str(value) for value in signed_dates
        if start_key <= str(value) <= end_key
    }
    streak_mem = account_state.get(streak_memory.STREAK_MEMORY_KEY)
    if isinstance(streak_mem, dict) and not streak_mem.get("conflict_active"):
        for d_iso, rec in streak_mem.get("daily_records", {}).items():
            if (
                isinstance(d_iso, str)
                and start_key <= d_iso <= end_key
                and isinstance(rec, dict)
                and rec.get("status") == "claimed"
            ):
                verified_dates.add(d_iso)
    actual_count = len(verified_dates)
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
    observed_on = _state_date(
        account_state.get("xiaomi_streak_observed_at")
        or account_state.get("xiaomi_streak_observed_date")
    )
    if (
        observed_on == today
        and account_state.get("xiaomi_streak_source") == "rewardcenter_api"
        and account_state.get("xiaomi_has_signed_today") is False
    ):
        return False
    if (
        account_state.get("xiaomi_has_signed_today") is True
        and _state_date(account_state.get("xiaomi_streak_observed_date")) == today
    ):
        return True
    if streak_memory.is_day_claimed(account_state, today):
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


def _rate_from_points_history(
    history: Any,
    today: date,
    *,
    min_date: date | None = None,
    max_date: date | None = None,
    account_state: dict[str, Any] | None = None,
) -> float | None:
    if not isinstance(history, list):
        return None
    cutoff = today - timedelta(days=PACE_HISTORY_DAYS)
    if min_date is not None and min_date > cutoff:
        cutoff = min_date
    upper = today if max_date is None else min(today, max_date)
    valid: list[tuple[date, int]] = []
    for item in history:
        if not isinstance(item, dict):
            continue
        try:
            observed_on = date.fromisoformat(str(item.get("date", ""))[:10])
            points = int(item.get("points"))
        except (TypeError, ValueError):
            continue
        if cutoff <= observed_on <= upper:
            valid.append((observed_on, points))
    if len(valid) < 2:
        return None
    valid.sort(key=lambda item: item[0])
    first_date, first_points = valid[0]
    last_date, last_points = valid[-1]
    elapsed_days = (last_date - first_date).days
    raw_net_gain = last_points - first_points
    if elapsed_days < MIN_PACE_OBSERVATION_DAYS or raw_net_gain <= 0:
        return None

    net_gain = raw_net_gain
    if isinstance(account_state, dict):
        pace_meta = mi_points_ledger.classify_adjustments_for_pace_window(
            account_state, after_date=first_date, through_date=last_date
        )
        if (
            not pace_meta.get("valid_ledger")
            or pace_meta.get("integrity_conflict")
            or pace_meta.get("has_unexplained_positive")
            or pace_meta.get("has_unexplained_negative")
        ):
            return None
        if (
            pace_meta.get("tracking_covers_window")
            and not pace_meta.get("owner_reconciled")
            and int(pace_meta.get("verified_daily_fire_events") or 0) < 2
        ):
            # Unreconciled ledger already covers the full observation window with < 2 verified
            # Daily Fire claims -> wallet gain did not come from recurring claims.
            return None
        net_gain -= int(pace_meta.get("non_recurring_credit_total") or 0)
        if net_gain <= 0:
            return None

    return round(net_gain * 7 / elapsed_days, 1)


def estimate_account_weekly_rate(account_state: dict[str, Any], today: date) -> float | None:
    """Estimate sustainable net points/week strictly from recurring Daily Fire evidence.

    Prefers verified Daily Fire ledger events first so one-off purchase, promo,
    or unknown credits never inflate sustainable recurring pace; when falling back
    to ``points_history``, excludes classified non-recurring credits and fails
    closed on unexplained adjustments or uncorroborated wallet spikes.
    """
    if not isinstance(account_state, dict):
        return None
    history = account_state.get("points_history", [])
    redemption = mi_points_ledger.latest_redemption_summary(account_state, today=today)
    if redemption is not None:
        redeemed_on = _state_date(redemption.get("redeemed_on"))
        post_ledger = mi_points_ledger.verified_earning_rate_from_ledger(
            account_state, today=today, min_date=redeemed_on
        )
        if post_ledger is not None:
            return post_ledger
        post_rate = _rate_from_points_history(
            history, today, min_date=redeemed_on, account_state=account_state
        )
        if post_rate is not None:
            return post_rate
        ledger_rate = mi_points_ledger.verified_earning_rate_from_ledger(
            account_state, today=today
        )
        if ledger_rate is not None:
            return ledger_rate
        if (
            redeemed_on is not None
            and not mi_points_ledger.has_unattributed_decrease_without_redemption(
                account_state, today=today
            )
        ):
            pre_ledger = mi_points_ledger.verified_earning_rate_from_ledger(
                account_state, today=today, max_date=redeemed_on
            )
            if pre_ledger is not None:
                return pre_ledger
            pre_rate = _rate_from_points_history(
                history, today, max_date=redeemed_on, account_state=account_state
            )
            if pre_rate is not None:
                return pre_rate
        return None

    if mi_points_ledger.has_unattributed_decrease_without_redemption(account_state, today=today):
        ledger_only = mi_points_ledger.verified_earning_rate_from_ledger(
            account_state, today=today
        )
        return ledger_only

    direct_ledger = mi_points_ledger.verified_earning_rate_from_ledger(
        account_state, today=today
    )
    if direct_ledger is not None:
        return direct_ledger
    return _rate_from_points_history(history, today, account_state=account_state)


def account_planning_rate(
    state: dict[str, Any], account_id: int, today: date, fallback_points_per_week: int
) -> tuple[float, str]:
    """Return this account's verified rate, or clearly label the ideal 170/week reference."""
    accounts = state.get("accounts", {})
    own_state = accounts.get(str(account_id), {}) if isinstance(accounts, dict) else {}
    own_rate = estimate_account_weekly_rate(own_state, today)
    if own_rate is not None:
        return own_rate, "this account's verified 35-day earning history"

    return (
        float(fallback_points_per_week),
        f"theoretical ideal scenario only ({fallback_points_per_week}/week); account earning rate unverified",
    )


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
    """Return True when the account has configuration + non-quarantined status.

    Note: configuration eligibility is distinct from verified session readiness.
    A newly configured or replaced secret is eligible to run an initial
    read-only diagnostic, but cannot be certified for a monthly redemption slot
    until ``account_session_verification_status`` confirms a verified session.
    """
    storage, enabled = account_configuration(account_id)
    if not storage or not enabled or account_requires_manual_reauth(state, account_id):
        return False
    account_state = state.get("accounts", {}).get(str(account_id), {})
    if account_state.get("session_health") == "degraded":
        return False
    return True


def account_session_verification_status(
    account_id: int, state: dict[str, Any]
) -> tuple[bool, str]:
    """Return (is_session_verified, status_code) independently of secret presence."""
    storage, enabled = account_configuration(account_id)
    if not storage:
        return False, "MISSING_SESSION_SECRET"
    if not enabled:
        return False, "CLAIMS_DISABLED"
    if account_requires_manual_reauth(state, account_id):
        return False, "LOGIN_REQUIRED"
    account_state = state.get("accounts", {}).get(str(account_id), {})
    if isinstance(account_state, dict) and account_state.get("session_health") == "degraded":
        return False, "SESSION_DEGRADED"
    if not isinstance(account_state, dict) or account_requires_initial_diagnostic(account_state):
        return False, "SESSION_NOT_VERIFIED_BY_DIAGNOSTIC"
    return True, "VERIFIED"


def _multi_year_annual_budget_check(
    account_state: dict[str, Any],
    today: date,
    target_month: date,
    points_needed: int,
    measured_rate: float | None,
) -> dict[str, Any]:
    """Verify annual credit headroom across every calendar year required for refill."""
    if points_needed <= 0:
        return {
            "allowed": True,
            "status": "NO_NEW_CREDITS_REQUIRED",
            "remaining_annual_headroom": None,
            "earning_start": today,
            "cross_year": False,
        }

    if target_month.year == today.year:
        budget = account_annual_credit_budget(
            account_state, today, required_credit_points=points_needed
        )
        return {
            **budget,
            "earning_start": today,
            "cross_year": False,
        }

    # Check current year first: an unverified/corrupt current-year ledger cannot
    # supply trusted credits toward the target, and 0 remaining headroom pushes
    # earning into the next calendar year.
    current_budget = account_annual_credit_budget(
        account_state, today, required_credit_points=1
    )
    current_status = str(current_budget.get("status") or "")
    current_known_statuses = {"CAP_HEADROOM_AVAILABLE", "ANNUAL_CAP_HEADROOM_INSUFFICIENT"}
    if current_status not in current_known_statuses:
        return {
            "allowed": False,
            "status": current_status or "ANNUAL_BASELINE_UNVERIFIED",
            "remaining_annual_headroom": None,
            "earning_start": today,
            "cross_year": True,
        }

    current_headroom = max(0, int(current_budget.get("remaining_annual_headroom") or 0))
    signed_today = (
        _state_date(account_state.get("xiaomi_streak_observed_at")) == today
        and account_state.get("xiaomi_has_signed_today") is True
    )
    base_start = today + timedelta(days=1) if signed_today else today

    # If the current year alone covers all needed credits AND the measured rate
    # reaches target on or before 31 Dec of today.year, future-year credits are not needed.
    if current_headroom >= points_needed and measured_rate is not None and measured_rate > 0:
        days_to_target = math.ceil(points_needed * 7 / measured_rate)
        if base_start + timedelta(days=days_to_target) <= date(today.year, 12, 31):
            return {
                "allowed": True,
                "status": "CAP_HEADROOM_AVAILABLE",
                "remaining_annual_headroom": current_headroom,
                "earning_start": base_start,
                "cross_year": False,
            }

    # Cap each year's usable headroom by what can actually be earned within that year
    # at the account's verified rate (or 170/week upper bound if needed).
    pace_cap = measured_rate if (measured_rate is not None and measured_rate > 0) else 170.0
    days_left_current_year = max(0, (date(today.year, 12, 31) - base_start).days + 1)
    max_earnable_current_year = int(days_left_current_year * pace_cap // 7)
    usable_current_headroom = min(current_headroom, max_earnable_current_year)

    # Otherwise verify headroom in each subsequent year through target_month.year.
    total_headroom = usable_current_headroom
    target_year_budget: dict[str, Any] = current_budget
    for year in range(today.year + 1, target_month.year + 1):
        year_probe = date(year, 1, 1)
        year_budget = account_annual_credit_budget(
            account_state, year_probe, required_credit_points=1, allow_year_rollover=False
        )
        year_status = str(year_budget.get("status") or "")
        if year_status not in current_known_statuses:
            return {
                "allowed": False,
                "status": year_status or "ANNUAL_BASELINE_UNVERIFIED",
                "remaining_annual_headroom": None,
                "earning_start": base_start,
                "cross_year": True,
            }
        year_headroom = max(0, int(year_budget.get("remaining_annual_headroom") or 0))
        if year == target_month.year:
            year_end_cap = date(year, target_month.month, 1) + timedelta(days=TARGET_WINDOW_DAYS - 1)
            days_in_year = max(0, (year_end_cap - date(year, 1, 1)).days + 1)
            year_earnable = int(days_in_year * pace_cap // 7)
            total_headroom += min(year_headroom, year_earnable)
        else:
            days_in_year = (date(year, 12, 31) - date(year, 1, 1)).days + 1
            year_earnable = int(days_in_year * pace_cap // 7)
            total_headroom += min(year_headroom, year_earnable)
        target_year_budget = year_budget

    earning_start = base_start
    if current_headroom <= 0:
        earning_start = max(earning_start, date(today.year + 1, 1, 1))

    if total_headroom < points_needed:
        return {
            "allowed": False,
            "status": "ANNUAL_CAP_HEADROOM_INSUFFICIENT",
            "remaining_annual_headroom": total_headroom,
            "earning_start": earning_start,
            "cross_year": True,
        }
    return {
        "allowed": True,
        "status": str(target_year_budget.get("status") or "CAP_HEADROOM_AVAILABLE"),
        "remaining_annual_headroom": total_headroom,
        "earning_start": earning_start,
        "cross_year": True,
    }


def _account_tracking_and_readiness_disclosure(
    account_state: dict[str, Any],
    *,
    today: date,
    target_points: int,
    observed_balance: int | None,
    observed_on: date | None,
    balance_fresh: bool,
    wallet_policy: dict[str, Any] | None,
    ledger_reconciled: bool,
    window_end: date | None = None,
    certified: bool = False,
    month_window_expiry_safe: bool | None = None,
    plan_status: str | None = None,
    annual_budget: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build explicit separation between current observation, provisional forecast, and certified state."""
    ledger = account_state.get(mi_points_ledger.LEDGER_KEY) if isinstance(account_state, dict) else None
    snapshot = (
        (ledger.get("opening_snapshot") if isinstance(ledger, dict) else None)
        or (account_state.get("opening_snapshot") if isinstance(account_state, dict) else None)
    )

    if ledger_reconciled:
        legacy_lots_status = str(
            (ledger or {}).get("legacy_point_lots_status")
            or mi_points_ledger.LEGACY_STATUS_RECONCILED
        )
    elif isinstance(ledger, dict):
        legacy_lots_status = str(
            ledger.get("legacy_point_lots_status")
            or mi_points_ledger.LEGACY_STATUS_UNKNOWN
        )
    else:
        legacy_lots_status = mi_points_ledger.LEGACY_STATUS_UNKNOWN

    budget = annual_budget if isinstance(annual_budget, dict) else {}
    if not budget or budget.get("status") == "NO_NEW_CREDITS_REQUIRED":
        budget = (
            mi_points_ledger.annual_claim_budget(
                account_state, today=today, required_credit_points=1
            )
            if isinstance(account_state, dict) and account_state
            else {}
        )

    known_headroom_statuses = {
        "CAP_HEADROOM_AVAILABLE",
        "ANNUAL_CAP_HEADROOM_INSUFFICIENT",
        "ANNUAL_CAP_ALREADY_EXCEEDED",
    }
    legacy_credits_status = str(
        budget.get("legacy_annual_credits_status")
        or ((ledger or {}).get("legacy_annual_credits_status") if isinstance(ledger, dict) else None)
        or mi_points_ledger.LEGACY_STATUS_UNKNOWN
    )
    annual_confidence = str(
        budget.get("annual_headroom_confidence")
        or ("VERIFIED" if str(budget.get("status") or "") in known_headroom_statuses else "UNKNOWN")
    )
    if (
        (
            str(budget.get("status") or "") in known_headroom_statuses
            or budget.get("legacy_annual_credits_status") == mi_points_ledger.LEGACY_STATUS_VERIFIED
        )
        and budget.get("remaining_annual_headroom") is not None
    ):
        remaining_annual_headroom: int | None = max(0, int(budget["remaining_annual_headroom"]))
    else:
        remaining_annual_headroom = None

    today_iso = today.isoformat()
    horizon_iso = window_end.isoformat() if window_end is not None else today_iso
    forward_lots = (
        ledger.get("forward_point_lots")
        if isinstance(ledger, dict) and isinstance(ledger.get("forward_point_lots"), list)
        else []
    )
    known_forward_points = 0
    forward_expiring_points = 0
    for lot in forward_lots:
        if not isinstance(lot, dict):
            continue
        rem = lot.get("remaining_points")
        if type(rem) is not int or rem <= 0:
            continue
        exp_raw = str(lot.get("expires_on") or lot.get("estimated_expires_on") or "")[:10]
        if not exp_raw or exp_raw > today_iso:
            known_forward_points += rem
        if exp_raw and exp_raw <= horizon_iso:
            forward_expiring_points += rem

    if ledger_reconciled:
        unknown_historical_expiry_points: int | None = 0
        raw_verified_lots = ledger.get("verified_point_lots") if isinstance(ledger, dict) else None
        if isinstance(raw_verified_lots, list):
            known_expiry_risk_points = sum(
                int(lot.get("remaining_points") or 0)
                for lot in raw_verified_lots
                if isinstance(lot, dict)
                and type(lot.get("remaining_points")) is int
                and int(lot["remaining_points"]) > 0
                and str(lot.get("estimated_expires_on") or "")[:10]
                and str(lot.get("estimated_expires_on"))[:10] <= horizon_iso
            )
        else:
            known_expiry_risk_points = forward_expiring_points
    elif observed_balance is not None:
        unknown_historical_expiry_points = max(0, observed_balance - known_forward_points)
        known_expiry_risk_points = forward_expiring_points
    else:
        unknown_historical_expiry_points = None
        known_expiry_risk_points = forward_expiring_points

    raw_ts = account_state.get("points_updated_utc") if isinstance(account_state, dict) else None
    if not raw_ts and isinstance(snapshot, dict):
        raw_ts = snapshot.get("opening_balance_observed_at")
    balance_observed_at = str(raw_ts) if raw_ts else (observed_on.isoformat() if observed_on else None)
    balance_observed_source = (
        str(snapshot.get("opening_balance_source"))
        if isinstance(snapshot, dict) and snapshot.get("opening_balance_source")
        else ("xiaomi_points_center_observation" if observed_balance is not None else None)
    )

    if observed_balance is None:
        balance_state = "BALANCE_UNAVAILABLE"
    elif balance_fresh:
        balance_state = "CURRENT_BALANCE_OBSERVED"
    else:
        balance_state = "STALE_BALANCE_OBSERVED"

    policy_valid = True if wallet_policy is None else bool(wallet_policy.get("policy_valid"))
    in_monthly_ready_days = 1 <= today.day <= TARGET_WINDOW_DAYS

    if observed_balance is not None and not policy_valid:
        immediate_readiness_state = "POLICY_DISCREPANCY"
        ready_now_observed_at: str | None = None
    elif (
        in_monthly_ready_days
        and balance_fresh
        and observed_balance is not None
        and observed_balance >= target_points
    ):
        if ledger_reconciled:
            today_valid = mi_points_ledger.projected_valid_point_balance(account_state, as_of=today)
            immediate_ok = (
                bool(today_valid.get("verified"))
                and int(today_valid.get("projected_valid_points") or 0) >= target_points
            )
        else:
            immediate_ok = True
        immediate_readiness_state = "READY_NOW" if immediate_ok else "NOT_READY_NOW"
        ready_now_observed_at = balance_observed_at if immediate_ok else None
    else:
        immediate_readiness_state = "NOT_READY_NOW"
        ready_now_observed_at = None

    if month_window_expiry_safe is not None:
        resolved_window_expiry_safe = bool(policy_valid and ledger_reconciled and month_window_expiry_safe)
    elif policy_valid and ledger_reconciled and window_end is not None:
        end_proj = mi_points_ledger.projected_valid_point_balance(account_state, as_of=window_end)
        resolved_window_expiry_safe = bool(
            end_proj.get("verified")
            and int(end_proj.get("projected_valid_points") or 0) >= target_points
        )
    else:
        resolved_window_expiry_safe = bool(policy_valid and ledger_reconciled and certified)
    future_window_expiry_safe = resolved_window_expiry_safe

    if observed_balance is not None and not policy_valid:
        readiness_state = "POLICY_DISCREPANCY"
        forecast_confidence = "POLICY_DISCREPANCY"
    elif certified or plan_status == "FEASIBLE":
        readiness_state = "CERTIFIED"
        forecast_confidence = "CERTIFIED"
    elif immediate_readiness_state == "READY_NOW":
        readiness_state = "READY_NOW"
        forecast_confidence = (
            "PROVISIONAL_FORECAST" if plan_status == "PROVISIONAL" else "CURRENT_BALANCE_OBSERVED"
        )
    elif plan_status == "NOT_FEASIBLE":
        readiness_state = "NOT_FEASIBLE"
        forecast_confidence = "NOT_FEASIBLE"
    elif observed_balance is None or plan_status == "FORECAST_UNAVAILABLE":
        readiness_state = "FORECAST_UNAVAILABLE"
        forecast_confidence = "UNAVAILABLE"
    else:
        readiness_state = "PROVISIONAL_FORECAST"
        forecast_confidence = "PROVISIONAL_FORECAST"

    return {
        "balance_state": balance_state,
        "balance_observed_at": balance_observed_at,
        "balance_observed_source": balance_observed_source,
        "immediate_readiness_state": immediate_readiness_state,
        "ready_now_observed_at": ready_now_observed_at,
        "future_window_expiry_safe": future_window_expiry_safe,
        "readiness_state": readiness_state,
        "legacy_point_lots_status": legacy_lots_status,
        "legacy_annual_credits_status": legacy_credits_status,
        "known_forward_lots_points": known_forward_points,
        "unknown_historical_expiry_points": unknown_historical_expiry_points,
        "known_expiry_risk_points": known_expiry_risk_points,
        "annual_headroom_confidence": annual_confidence,
        "remaining_annual_headroom": remaining_annual_headroom,
        "remaining_mathematical_gap": (
            max(0, int(target_points) - observed_balance)
            if observed_balance is not None
            else None
        ),
        "allowed_weekly_tiers": list(adaptive_planner.WEEKLY_POINT_TIERS),
        "forecast_confidence": forecast_confidence,
    }


def assess_account_readiness(
    account_id: int,
    state: dict[str, Any],
    today: date,
    target_points: int = 5000,
    target_month: date | None = None,
    ideal_points_per_week: int = 170,
) -> dict[str, Any]:
    """Evaluate an account while separating operational, slot-eligible, verified-5000, and theoretical states."""
    slot_month = (
        date(target_month.year, target_month.month, 1)
        if target_month is not None
        else current_open_slot_month(today)
    )
    window_start = slot_month
    window_end = slot_month + timedelta(days=TARGET_WINDOW_DAYS - 1)

    storage, enabled = account_configuration(account_id)
    account = state.get("accounts", {}).get(str(account_id), {})
    if not isinstance(account, dict):
        account = {}

    configuration_blockers: list[str] = []
    if not storage:
        configuration_blockers.append("MISSING_SESSION_SECRET")
    if not enabled:
        configuration_blockers.append("CLAIMS_DISABLED")
    configured_for_operation = len(configuration_blockers) == 0

    session_verified, session_verification_status = account_session_verification_status(
        account_id, state
    )
    operational_blockers = list(configuration_blockers)
    if account_requires_manual_reauth(state, account_id):
        operational_blockers.append("LOGIN_REQUIRED")
    if account.get("session_health") == "degraded":
        operational_blockers.append("SESSION_DEGRADED")
    if configured_for_operation and not session_verified and session_verification_status == "SESSION_NOT_VERIFIED_BY_DIAGNOSTIC":
        operational_blockers.append("SESSION_NOT_VERIFIED_BY_DIAGNOSTIC")
    operational_for_daily_claims = configured_for_operation and session_verified

    observed_on = points_balance_observed_on(account)
    raw_points = account.get("last_known_points")
    current_balance = (
        raw_points
        if type(raw_points) is int and raw_points >= 0
        else None
    )
    balance_is_fresh = observed_on == today and current_balance is not None

    ledger = account.get(mi_points_ledger.LEDGER_KEY)
    ledger_reconciled = (
        isinstance(ledger, dict)
        and ledger.get("point_lots_reconciled") is True
    )
    redemption = mi_points_ledger.latest_redemption_summary(account, today=today)
    unattributed_drop = mi_points_ledger.has_unattributed_decrease_without_redemption(
        account, today=today
    )

    ideal_rate = float(max(1, int(ideal_points_per_week)))
    ideal_gap = max(0, int(target_points) - (current_balance or 0))
    ideal_days = math.ceil(ideal_gap * 7 / ideal_rate)
    theoretical_forecast = {
        "is_theoretical_only": True,
        "ideal_rate_points_per_week": ideal_rate,
        "theoretical_gap_points": ideal_gap,
        "ideal_ready_date": (today + timedelta(days=ideal_days)).isoformat(),
        "note": (
            "Ideal 170 points/7-day mathematical reference only; "
            "not a guaranteed earning rate or certified readiness date."
        ),
    }

    wallet_policy = (
        mi_points_ledger.evaluate_wallet_limit_policy(
            account, observed_balance=current_balance, as_of=today
        )
        if current_balance is not None
        else None
    )
    policy_valid = wallet_policy is None or bool(wallet_policy.get("policy_valid"))

    month_balance = account_projected_balance_at_month_start(
        account, today, slot_month, target_points
    )
    has_verified_target_balance = bool(
        balance_is_fresh
        and current_balance is not None
        and policy_valid
        and current_balance >= target_points
    )
    if has_verified_target_balance and ledger_reconciled:
        today_valid = mi_points_ledger.projected_valid_point_balance(account, as_of=today)
        if not today_valid.get("verified") or int(today_valid.get("projected_valid_points") or 0) < target_points:
            has_verified_target_balance = False

    blockers: list[str] = []
    if not configured_for_operation:
        blockers.append("ACCOUNT_SESSION_OR_CLAIM_CONFIGURATION_INELIGIBLE")
    elif not session_verified:
        blockers.append(session_verification_status)
    if (
        CLAIM_PROBATION_REQUIRED_FOR_ACTIVATION
        and not account_claim_probation_progress(state, account_id, today)["complete"]
    ):
        blockers.append("CLAIM_PROBATION_REQUIRED")
    if window_end < today:
        blockers.append("MONTHLY_READINESS_WINDOW_EXPIRED")
    if not balance_is_fresh:
        blockers.append("BALANCE_SNAPSHOT_STALE")

    if wallet_policy is not None and not policy_valid:
        policy_status = str(wallet_policy.get("status") or "BALANCE_ABOVE_PUBLISHED_WALLET_LIMIT")
        if policy_status not in blockers:
            blockers.append(policy_status)

    if not month_balance.get("verified"):
        status_code = str(month_balance.get("status") or "POINT_LOTS_UNRECONCILED")
        if status_code not in blockers:
            blockers.append(status_code)
    if not ledger_reconciled and "POINT_LOTS_UNRECONCILED" not in blockers:
        blockers.append("POINT_LOTS_UNRECONCILED")

    if not policy_valid:
        projected_valid_balance = 0
    elif month_balance.get("verified"):
        proj_start = max(0, int(month_balance.get("projected_valid_points") or 0))
        if month_balance.get("window_projection_verified"):
            proj_end = max(0, int(month_balance.get("projected_valid_points_at_window_end") or 0))
            projected_valid_balance = min(proj_start, proj_end)
        else:
            projected_valid_balance = proj_start
    else:
        projected_valid_balance = current_balance if balance_is_fresh and current_balance is not None else 0

    points_needed = max(0, int(target_points) - projected_valid_balance)

    if redemption is not None and redemption.get("same_day_ordering_verified") is False:
        blockers.append(
            str(redemption.get("same_day_ordering_status") or "SAME_DAY_CREDIT_ORDER_UNVERIFIED")
        )

    # Reaching 5,000 never starts a refill countdown; dropping below 5,000 after
    # a ready cycle or decrease requires an actual recorded redemption before a
    # refill projection can be certified.
    if points_needed > 0 and (
        unattributed_drop
        or (bool(account.get("spend_seen_since_ready")) and redemption is None)
    ):
        blockers.append("REDEMPTION_NOT_RECORDED")

    measured_rate = estimate_account_weekly_rate(account, today)
    current_year_budget = account_annual_credit_budget(account, today, required_credit_points=1)
    annual_budget: dict[str, Any]
    certified_ready_date: date | None = None

    if points_needed == 0:
        annual_budget = {
            "allowed": True,
            "status": "NO_NEW_CREDITS_REQUIRED",
            "remaining_annual_headroom": None,
        }
        if not blockers:
            certified_ready_date = max(today, window_start) if window_start > today else today
    else:
        if month_balance.get("verified") and not month_balance.get("window_projection_verified"):
            blockers.append(
                str(month_balance.get("status") or "EXPIRY_WINDOW_PROJECTION_UNVERIFIED")
            )
        if (
            month_balance.get("verified")
            and int(month_balance.get("points_expired_before_window") or 0) > 0
            and (current_balance or 0) >= target_points
        ):
            blockers.append("POINTS_EXPIRING_BEFORE_WINDOW")

        annual_budget = _multi_year_annual_budget_check(
            account, today, slot_month, points_needed, measured_rate
        )
        if not annual_budget.get("allowed"):
            budget_status = str(
                annual_budget.get("status") or "ANNUAL_CREDIT_BUDGET_UNAVAILABLE"
            )
            if budget_status not in blockers:
                blockers.append(budget_status)
        if measured_rate is None:
            blockers.append("EARNING_RATE_UNTRUSTED")

        earning_start = annual_budget.get("earning_start")
        if not isinstance(earning_start, date):
            earning_start = today
        if measured_rate is not None and not any(
            code in blockers
            for code in (
                "BALANCE_SNAPSHOT_STALE",
                "BALANCE_ABOVE_PUBLISHED_WALLET_LIMIT",
                "POINT_LOTS_UNRECONCILED",
                "POINT_LOTS_INVALID",
                "POINT_LOT_EXPIRY_RECONCILIATION_REQUIRED",
                "EXPIRY_WINDOW_PROJECTION_UNVERIFIED",
                "REDEMPTION_NOT_RECORDED",
                "ANNUAL_BASELINE_UNVERIFIED",
                "ANNUAL_CREDIT_RECONCILIATION_REQUIRED",
                "ANNUAL_CAP_HEADROOM_INSUFFICIENT",
                "ANNUAL_CAP_ALREADY_EXCEEDED",
                "LEDGER_NOT_INITIALIZED",
                "ANNUAL_BASELINE_INVALID",
                "ANNUAL_BASELINE_EVENT_SNAPSHOT_MISSING",
                "ANNUAL_EVENT_LEDGER_INVALID",
            )
        ):
            days_needed = math.ceil(points_needed * 7 / measured_rate)
            certified_ready_date = earning_start + timedelta(days=days_needed)
            # If the account also has an explicit active weekly-tier schedule, never certify
            # earlier than its discrete tier-and-streak simulation reaches target.
            adaptive = account.get("adaptive_pacing")
            if isinstance(adaptive, dict):
                cal = adaptive.get("calendar")
                if isinstance(cal, dict) and isinstance(cal.get("segments"), list) and cal["segments"]:
                    tail_end = str(cal["segments"][-1].get("end_date", ""))[:10]
                    if tail_end >= earning_start.isoformat():
                        sched_sim = adaptive_planner.simulate_discrete_first_to_target(
                            start_date=earning_start,
                            balance=projected_valid_balance,
                            target=target_points,
                            segments=cal["segments"],
                            wallet_cap=max(5000, target_points),
                        )
                        if sched_sim.get("ready_date"):
                            sched_dt = date.fromisoformat(str(sched_sim["ready_date"]))
                            if sched_dt > certified_ready_date:
                                certified_ready_date = sched_dt
            if earning_start <= window_end:
                max_calendar = adaptive_planner.build_weekly_calendar(
                    start_date=earning_start,
                    deadline=window_end,
                    balance=projected_valid_balance,
                    target=target_points,
                )
                if not max_calendar.get("feasible"):
                    blockers.append("MAXIMUM_REWARD_CALENDAR_INFEASIBLE")
                elif certified_ready_date > window_end:
                    blockers.append("ESTIMATED_READY_AFTER_MONTHLY_WINDOW")
            else:
                blockers.append("ESTIMATED_READY_AFTER_MONTHLY_WINDOW")
            if certified_ready_date > window_end:
                # Readiness misses this window, though the account's real
                # certified_ready_date remains valid for later windows.
                pass

    eligible_for_monthly_slot = len(blockers) == 0
    infeasible_blockers = {
        "MAXIMUM_REWARD_CALENDAR_INFEASIBLE",
        "ESTIMATED_READY_AFTER_MONTHLY_WINDOW",
        "MONTHLY_READINESS_WINDOW_EXPIRED",
        "ANNUAL_CAP_HEADROOM_INSUFFICIENT",
        "ANNUAL_CAP_ALREADY_EXCEEDED",
        "POINTS_EXPIRING_BEFORE_WINDOW",
    }
    unavailable_blockers = {
        "ACCOUNT_SESSION_OR_CLAIM_CONFIGURATION_INELIGIBLE",
        "LOGIN_REQUIRED",
        "SESSION_DEGRADED",
        "MISSING_SESSION_SECRET",
        "CLAIMS_DISABLED",
    }
    window_math_impossible = False
    if not eligible_for_monthly_slot and current_balance is not None and policy_valid and not any(
        code in unavailable_blockers for code in blockers
    ):
        signed_today_probe = (
            points_balance_observed_on(account) == today
            and account.get("xiaomi_has_signed_today") is True
            and _state_date(account.get("xiaomi_streak_observed_at")) == today
        )
        probe_start = today + timedelta(days=1) if signed_today_probe else today
        if window_end < today:
            window_math_impossible = True
        elif points_needed > 0:
            if probe_start > window_end:
                window_math_impossible = True
            else:
                probe_max_cal = adaptive_planner.build_weekly_calendar(
                    start_date=probe_start,
                    deadline=window_end,
                    balance=projected_valid_balance,
                    target=target_points,
                )
                if not probe_max_cal.get("feasible"):
                    window_math_impossible = True

    if eligible_for_monthly_slot:
        slot_plan_status = "FEASIBLE"
    elif current_balance is None or any(code in unavailable_blockers for code in blockers):
        slot_plan_status = "FORECAST_UNAVAILABLE"
    elif window_math_impossible or any(code in infeasible_blockers for code in blockers):
        slot_plan_status = "NOT_FEASIBLE"
    else:
        slot_plan_status = "NOT_CERTIFIABLE"

    if not eligible_for_monthly_slot:
        readiness_status = "NOT_CERTIFIABLE"
        certified_date_iso = (
            certified_ready_date.isoformat()
            if certified_ready_date is not None and set(blockers) <= {"ESTIMATED_READY_AFTER_MONTHLY_WINDOW", "MAXIMUM_REWARD_CALENDAR_INFEASIBLE", "MONTHLY_READINESS_WINDOW_EXPIRED"}
            else None
        )
    elif points_needed == 0:
        readiness_status = "VERIFIED_BALANCE_READY"
        certified_date_iso = (
            certified_ready_date.isoformat()
            if certified_ready_date is not None
            else today.isoformat()
        )
    else:
        readiness_status = "CERTIFIED_ON_TRACK"
        certified_date_iso = (
            certified_ready_date.isoformat() if certified_ready_date is not None else None
        )

    reservations = state.get("cycle_reservations", {}) if isinstance(state, dict) else {}
    acct_reservations = (
        [
            res
            for res in reservations.values()
            if isinstance(res, dict)
            and res.get("account_id") == account_id
            and type(res.get("cycle_number")) is int
        ]
        if isinstance(reservations, dict)
        else []
    )
    open_acct_res = sorted(
        (res for res in acct_reservations if res.get("redeemed") is not True),
        key=lambda res: (int(res["cycle_number"]), str(res.get("month") or "")),
    )
    if open_acct_res:
        cycle_number = int(open_acct_res[0]["cycle_number"])
    elif acct_reservations:
        cycle_number = max(int(res["cycle_number"]) for res in acct_reservations) + 1
    elif isinstance(redemption, dict):
        cycle_number = sum(
            1
            for item in redemption.get("verified_redemptions", [])
            if isinstance(item, dict)
            and int(item.get("net_redeemed_points", item.get("redeemed_points", 0)) or 0) > 0
            and type(item.get("balance_before")) is int
            and item["balance_before"] >= target_points
        )
    else:
        cycle_number = 0
    cycle_key = f"acct:{account_id}:cycle:{cycle_number}"
    recurring_requirement = (
        adaptive_planner.recurring_accumulation_requirement(
            current_balance, target_points
        )
        if current_balance is not None
        else None
    )

    # Check persistent unredeemed cycle reservation: once this cycle is reserved
    # for a monthly slot, it stays blocked from any other month even after its
    # original month falls out of the rolling 12-month forecast window.
    reservations = state.get("cycle_reservations", {}) if isinstance(state, dict) else {}
    existing_res = reservations.get(cycle_key) if isinstance(reservations, dict) else None
    slot_month_key = slot_month.strftime("%Y-%m")
    if (
        isinstance(existing_res, dict)
        and existing_res.get("redeemed") is not True
        and str(existing_res.get("month") or "") != slot_month_key
    ):
        if "CYCLE_ALREADY_RESERVED" not in blockers:
            blockers.append("CYCLE_ALREADY_RESERVED")
        eligible_for_monthly_slot = False
        readiness_status = "NOT_CERTIFIABLE"
        slot_plan_status = "NOT_CERTIFIABLE"
        certified_date_iso = None

    is_current_calendar_month = slot_month == date(today.year, today.month, 1)
    immediate_only_blockers = {
        "POINT_LOTS_UNRECONCILED",
        "EXPIRY_WINDOW_PROJECTION_UNVERIFIED",
        "POINT_LOT_EXPIRY_RECONCILIATION_REQUIRED",
    }
    immediate_current_month_allocation_eligible = bool(
        is_current_calendar_month
        and 1 <= today.day <= TARGET_WINDOW_DAYS
        and not eligible_for_monthly_slot
        and not ledger_reconciled
        and has_verified_target_balance
        and configured_for_operation
        and session_verified
        and policy_valid
        and bool(blockers)
        and set(blockers) <= immediate_only_blockers
    )
    immediate_ready_date_iso = (
        today.isoformat() if immediate_current_month_allocation_eligible else None
    )

    month_window_expiry_safe: bool | None = None
    if ledger_reconciled and policy_valid:
        if month_balance.get("verified") and month_balance.get("window_projection_verified"):
            month_window_expiry_safe = projected_valid_balance >= target_points
        else:
            end_proj = mi_points_ledger.projected_valid_point_balance(account, as_of=window_end)
            month_window_expiry_safe = bool(
                end_proj.get("verified")
                and int(end_proj.get("projected_valid_points") or 0) >= target_points
            )
    disclosure = _account_tracking_and_readiness_disclosure(
        account,
        today=today,
        target_points=target_points,
        observed_balance=current_balance,
        observed_on=observed_on,
        balance_fresh=balance_is_fresh,
        wallet_policy=wallet_policy,
        ledger_reconciled=ledger_reconciled,
        window_end=window_end,
        certified=eligible_for_monthly_slot,
        month_window_expiry_safe=month_window_expiry_safe,
        plan_status=slot_plan_status,
        annual_budget=annual_budget,
    )

    return {
        "account_id": account_id,
        "label": account_display_name(account_id),
        "month": slot_month.strftime("%Y-%m"),
        "cycle_number": cycle_number,
        "cycle_key": cycle_key,
        "recurring_requirement": recurring_requirement,
        "configured_for_operation": configured_for_operation,
        "configuration_blockers": configuration_blockers,
        "session_verified": session_verified,
        "session_verification_status": session_verification_status,
        "operational_for_daily_claims": operational_for_daily_claims,
        "operational_blockers": operational_blockers,
        "has_verified_target_balance": has_verified_target_balance,
        "eligible_for_monthly_slot": eligible_for_monthly_slot,
        "certified_ready": eligible_for_monthly_slot,
        "readiness_status": readiness_status,
        "plan_status": slot_plan_status,
        "primary_blocker": blockers[0] if blockers else None,
        "certification_blockers": blockers,
        "certified_ready_date": certified_date_iso,
        "observed_balance": current_balance,
        "spendable_verified_balance": (
            wallet_policy["spendable_verified_balance"] if wallet_policy is not None else None
        ),
        "wallet_limit_policy_status": (
            wallet_policy["status"] if wallet_policy is not None else "BALANCE_UNAVAILABLE"
        ),
        "published_wallet_limit": mi_points_ledger.PUBLISHED_WALLET_BALANCE_LIMIT,
        "effective_wallet_limit": (
            wallet_policy["effective_wallet_limit"]
            if wallet_policy is not None
            else mi_points_ledger.PUBLISHED_WALLET_BALANCE_LIMIT
        ),
        "excess_above_published_limit": (
            wallet_policy["excess_above_published_limit"] if wallet_policy is not None else 0
        ),
        "raw_gap_to_target_points": (
            max(0, int(target_points) - current_balance) if current_balance is not None else None
        ),
        "projected_valid_balance": projected_valid_balance,
        "points_needed": points_needed,
        "observed_weekly_rate_points": measured_rate,
        "redemption_summary": redemption,
        "ledger_reconciled": ledger_reconciled,
        "annual_ledger_status": annual_budget.get("status"),
        "annual_points_remaining": disclosure["remaining_annual_headroom"],
        "gross_calendar_year_credits": (
            annual_budget.get("gross_calendar_year_credits")
            if annual_budget.get("gross_calendar_year_credits") is not None
            else current_year_budget.get("gross_calendar_year_credits")
        ),
        "verified_net_redeemed_points": (
            annual_budget.get("verified_net_redeemed_points")
            if annual_budget.get("verified_net_redeemed_points") is not None
            else current_year_budget.get("verified_net_redeemed_points")
        ),
        "remaining_wallet_capacity": (
            max(0, 5000 - current_balance)
            if current_balance is not None
            else annual_budget.get("remaining_wallet_capacity")
        ),
        "verified_credits_after_redemption": (
            redemption.get("verified_credits_after_redemption")
            if isinstance(redemption, dict)
            else 0
        ),
        "expiry_projection": month_balance,
        "theoretical_forecast": theoretical_forecast,
        "immediate_current_month_allocation_eligible": immediate_current_month_allocation_eligible,
        "immediate_ready_date": immediate_ready_date_iso,
        **disclosure,
    }


def account_is_calendar_ready(
    account_id: int, state: dict[str, Any], today: date,
    target_points: int
) -> bool:
    """Report readiness using the same expiry-, ledger-, and rate-aware monthly-slot test."""
    return account_can_fill_monthly_slot(
        account_id, state, today, current_open_slot_month(today), target_points
    )


def account_monthly_slot_eligibility(
    account_id: int, state: dict[str, Any], today: date, target_month: date,
    target_points: int,
) -> tuple[bool, str | None]:
    """Return monthly-slot eligibility plus a precise, user-safe blocker code."""
    assessment = assess_account_readiness(
        account_id,
        state,
        today,
        target_points=target_points,
        target_month=target_month,
        ideal_points_per_week=positive_int_env("POINTS_PER_WEEK", 170),
    )
    return bool(assessment["eligible_for_monthly_slot"]), assessment["primary_blocker"]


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
    full_cycle_months: int = PRIMARY_ACCOUNT_COUNT,
) -> tuple[date, int]:
    """Theoretical reference helper only; never used by live dynamic scheduling."""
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

    # Never start a refill countdown merely because an account reached 5,000
    # or because an unattributed balance drop was seen. Only a recorded
    # redemption transaction with a trustworthy reconciled balance starts a
    # tracked refill gap.
    if current >= target_points:
        for key in (
            "recovery_anchor_date", "recovery_target_date",
            "recovery_target_month", "recovery_gap_points",
            "recovery_full_cycle_days", "recovery_planning_basis",
        ):
            account_state.pop(key, None)
    else:
        observed_date = date.fromisoformat(observed_at[:10])
        redemption = mi_points_ledger.latest_redemption_summary(
            account_state, today=observed_date
        )
        unattributed_drop = mi_points_ledger.has_unattributed_decrease_without_redemption(
            account_state, today=observed_date
        )
        ledger = account_state.get(mi_points_ledger.LEDGER_KEY)
        lots_reconciled = (
            isinstance(ledger, dict)
            and ledger.get("point_lots_reconciled") is True
        )
        if (
            redemption is not None
            and redemption.get("cancellation_integrity_verified", True)
            and redemption.get("cancellation_timeline_verified", True)
            and int(redemption.get("net_redeemed_points", redemption.get("redeemed_points", 0)) or 0) > 0
            and redemption.get("same_day_ordering_verified", True)
            and not balance_decreased
            and not unattributed_drop
            and lots_reconciled
        ):
            account_state.update({
                "recovery_anchor_date": redemption["redeemed_on"],
                "recovery_gap_points": max(0, target_points - current),
                "recovery_planning_basis": (
                    "recorded_redemption_transaction;verified_post_redemption_balance"
                ),
            })
            measured_rate = estimate_account_weekly_rate(account_state, observed_date)
            if measured_rate is not None and measured_rate > 0:
                days_needed = math.ceil(max(0, target_points - current) * 7 / measured_rate)
                due_date = observed_date + timedelta(days=days_needed)
                account_state["recovery_target_date"] = due_date.isoformat()
                account_state["recovery_target_month"] = due_date.strftime("%Y-%m")
            else:
                account_state.pop("recovery_target_date", None)
                account_state.pop("recovery_target_month", None)
        else:
            for key in (
                "recovery_anchor_date", "recovery_target_date",
                "recovery_target_month", "recovery_gap_points",
                "recovery_full_cycle_days", "recovery_planning_basis",
            ):
                account_state.pop(key, None)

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
    try:
        obs_date = date.fromisoformat(observed_at[:10])
    except ValueError:
        obs_date = datetime.now(timezone.utc).date()
    mi_points_ledger.ensure_account_ledger(
        account_state,
        obs_date,
        opening_balance=current,
        observed_at=observed_at,
        source="xiaomi_points_center_observation",
    )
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
        confirmed_raw = str(diagnostic.get("claim_confirmed_at") or "").strip()
        record["claim_confirmed_at"] = (
            confirmed_raw
            if confirmed_raw and confirmed_raw.lower() != "unknown"
            else None
        )
        record["xiaomi_has_signed_today"] = parse_diagnostic_bool(
            diagnostic.get("xiaomi_has_signed_today")
        )
        record["xiaomi_streak_days"] = parse_diagnostic_int(
            diagnostic.get("xiaomi_streak_days")
        )
        record["xiaomi_streak_source"] = diagnostic.get("xiaomi_streak_source")
        record["xiaomi_streak_observation_stage"] = diagnostic.get(
            "xiaomi_streak_observation_stage"
        )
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

    ledger_day = datetime.now(IST).date()
    pre_run_balance_date = points_balance_observed_on(previous)
    pre_run_already_signed_today = (
        previous.get("xiaomi_has_signed_today") is True
        and _state_date(previous.get("xiaomi_streak_observed_at") or previous.get("xiaomi_streak_observed_date")) == ledger_day
    )
    pre_run_streak = streak_memory.reconstruct_streak_from_history(previous, as_of_date=ledger_day)
    recon: dict[str, Any] = {}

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
        if (
            previous.get("xiaomi_signed_dates")
            and not isinstance(
                (previous.get(streak_memory.STREAK_MEMORY_KEY) or {}).get("legacy_migration"),
                dict,
            )
        ):
            streak_memory.migrate_legacy_signed_dates(previous)
        recon = streak_memory.reconcile_live_streak_observation(
            previous,
            has_signed_today=api_has_signed,
            streak_days=api_streak,
            observed_at=api_observed_at,
        )
        record["streak_memory_reconciliation"] = recon
        if recon.get("missed_days_recorded") or recon.get("reset_boundary_events"):
            previous["adaptive_replan_after"] = (
                api_observed_date + timedelta(days=1)
            ).isoformat()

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

    # Preserve only verified claim-window credit deltas or strictly corroborated
    # same-IST-day manual Daily Fire check-ins. Any ambiguous increase or
    # uncorroborated bonus remains unattributed and closes annual budget headroom.
    ledger_day = datetime.now(IST).date()
    mi_points_ledger.ensure_account_ledger(previous, ledger_day)
    if str(record.get("result")) in mi_points_ledger.VERIFIED_CLAIM_RESULTS:
        if (
            run_points_delta is not None
            and run_points_delta > 0
            and record.get("before_points") is not None
            and record.get("after_points") is not None
        ):
            claim_confirmed_at = record.get("claim_confirmed_at")
            valid_credited_at = None
            if claim_confirmed_at:
                try:
                    mi_points_ledger._parse_aware_datetime(
                        claim_confirmed_at, expected_date=ledger_day
                    )
                    valid_credited_at = claim_confirmed_at
                except ValueError:
                    valid_credited_at = None
            mi_points_ledger.record_verified_daily_fire_credit(
                previous,
                credited_on=ledger_day,
                before_points=int(record["before_points"]),
                after_points=int(record["after_points"]),
                result_name=str(record["result"]),
                expected_credit_points=record.get("expected_daily_fire_credit_points"),
                credited_at=valid_credited_at,
                observed_at=health_observed_at,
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
    else:
        # /in/loyalty/rewardcenter exposes check-in boolean/streak counters only
        # (never transaction IDs or credited point amounts), and aggregate wallet
        # deltas can collide with +10/+110 purchase or promotional bonuses.
        # Keep check-in verification separate from credit attribution; NEVER infer
        # Daily Fire credits from ALREADY_CLAIMED_NO_ACTION or wallet deltas.
        uncredited_at_cap_recorded = False
        prior_streak_val = (
            pre_run_streak.get("streak_days")
            if isinstance(pre_run_streak, dict)
            and pre_run_streak.get("status") == "KNOWN"
            and pre_run_streak.get("signed_today") is not True
            and type(pre_run_streak.get("streak_days")) is int
            else None
        )
        continuous_prior_balance = (
            pre_run_balance_date is not None
            and pre_run_balance_date in (ledger_day - timedelta(days=1), ledger_day)
            and type(prior_balance) is int
            and type(known_points) is int
        )
        if (
            str(record.get("result")) in {"ALREADY_CLAIMED_NO_ACTION", "DIAGNOSTIC_ONLY"}
            and not pre_run_already_signed_today
            and record.get("xiaomi_streak_source") == "rewardcenter_api"
            and api_has_signed is True
            and type(api_streak) is int
            and 1 <= api_streak <= 7
            and api_observed_date == ledger_day
            and prior_streak_val is not None
            and api_streak == prior_streak_val + 1
            and continuous_prior_balance
            and observed_balance_delta == 0
            and int(prior_balance) >= mi_points_ledger.PUBLISHED_WALLET_BALANCE_LIMIT
            and int(known_points) == int(prior_balance)
        ):
            expected_at_cap = 110 if api_streak == 7 else 10
            mi_points_ledger.record_uncredited_daily_fire_observation(
                previous,
                credited_on=ledger_day,
                before_points=int(prior_balance),
                after_points=int(known_points),
                expected_credit_points=expected_at_cap,
            )
            record["credit_status"] = "NO_NET_CREDIT_OBSERVED"
            previous["last_daily_fire_credit_status"] = "NO_NET_CREDIT_OBSERVED"
            uncredited_at_cap_recorded = True

        if not uncredited_at_cap_recorded and observed_balance_delta not in (None, 0):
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
        claim_confirmed_ist: str | None = None
        if record.get("claim_confirmed_at"):
            try:
                claim_confirmed_ist = streak_memory.parse_ist_datetime(
                    str(record["claim_confirmed_at"])
                ).isoformat(timespec="seconds")
            except ValueError:
                claim_confirmed_ist = None
        if claim_confirmed_ist is None:
            claim_confirmed_ist = datetime.now(IST).isoformat(timespec="seconds")
        observed_on_ist = streak_memory.parse_ist_date(claim_confirmed_ist)
        signed_dates = previous.get("xiaomi_signed_dates", [])
        if not isinstance(signed_dates, list):
            signed_dates = []
        signed_set = {
            str(value) for value in signed_dates if _state_date(value) is not None
        }
        signed_set.add(observed_on_ist.isoformat())
        previous["xiaomi_signed_dates"] = sorted(signed_set)[-400:]
        obs_stage = record.get("xiaomi_streak_observation_stage")
        has_fresh_post_click_api = (
            record.get("xiaomi_streak_source") == "rewardcenter_api"
            and api_observed_date == observed_on_ist
            and api_has_signed is True
            and type(api_streak) is int
            and 1 <= api_streak <= 7
            and obs_stage in (None, "post_click_api")
        )
        if (
            record.get("xiaomi_streak_source") == "rewardcenter_api"
            and api_observed_date is not None
            and type(api_has_signed) is bool
            and type(api_streak) is int
            and not has_fresh_post_click_api
        ):
            previous["xiaomi_pre_click_api_observation"] = {
                "has_signed_today": api_has_signed,
                "streak_days": api_streak,
                "observed_at": api_observed_at,
                "observed_date": api_observed_date.isoformat(),
                "source": "rewardcenter_api",
            }
        previous["last_claim_confirmed_at"] = claim_confirmed_ist
        if has_fresh_post_click_api:
            previous["xiaomi_has_signed_today"] = True
            previous["xiaomi_streak_days"] = api_streak
            previous["xiaomi_streak_observed_date"] = api_observed_date.isoformat()
            previous["xiaomi_streak_observed_at"] = api_observed_at
            previous["xiaomi_streak_source"] = "rewardcenter_api"
            previous["xiaomi_post_click_api_observation"] = {
                "has_signed_today": True,
                "streak_days": api_streak,
                "observed_at": api_observed_at,
                "observed_date": api_observed_date.isoformat(),
                "source": "rewardcenter_api",
            }
        else:
            previous["xiaomi_has_signed_today"] = True
            previous["xiaomi_streak_observed_date"] = observed_on_ist.isoformat()
            previous["xiaomi_streak_observed_at"] = claim_confirmed_ist
            previous["xiaomi_streak_source"] = "verified_claim_result"
            previous.pop("xiaomi_streak_days", None)
        streak_memory.record_verified_daily_claim(
            previous,
            claimed_at=claim_confirmed_ist,
            source=str(record["result"]),
        )
        # If an active streak conflict existed from stale history and today's verified claim
        # progressed directly from a fresh pre-click rewardcenter_api observation, resolve the
        # conflict cleanly while preserving every discrepancy record.
        if (
            isinstance(previous.get(streak_memory.STREAK_MEMORY_KEY), dict)
            and previous[streak_memory.STREAK_MEMORY_KEY].get("conflict_active")
            and record.get("xiaomi_streak_source") == "rewardcenter_api"
            and api_observed_date == observed_on_ist
            and api_has_signed is False
            and type(api_streak) is int
            and 0 <= api_streak <= 6
        ):
            post_claim_streak = 7 if api_streak == 6 else (api_streak + 1)
            record["streak_memory_conflict_resolution"] = (
                streak_memory.resolve_streak_conflict_from_live_observation(
                    previous,
                    has_signed_today=True,
                    streak_days=post_claim_streak,
                    observed_at=claim_confirmed_ist,
                    expected_as_of_date=observed_on_ist,
                    resolution_source="rewardcenter_api",
                    reason="verified_claim_confirmed_live_streak",
                )
            )
        if (
            str(record.get("result")) == "DAILY_CLAIM_VERIFIED_POINTS_INCREASED"
            and run_points_delta == 110
            and record.get("expected_daily_fire_credit_points") == 110
        ):
            streak_memory.record_verified_weekly_bonus(
                previous,
                credited_at=claim_confirmed_ist,
                bonus_points=100,
                credited_points=run_points_delta,
                expected_credit_points=110,
                source="daily_fire_seventh_day_claim",
            )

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


def initialize_account_schedule(
    state: dict[str, Any], today: date, fallback_points_per_week: int = 170
) -> dict[str, Any]:
    """Maintain dynamic account-to-month assignments without any fixed sequence."""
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
        persistent_calendar = (
            state.get("calendar_version") == 6
            and len(valid_entries) == len(schedule)
            and len(set(valid_months)) == len(valid_months)
            and dates_valid
        )
    except (TypeError, ValueError):
        persistent_calendar = False

    # Remove metadata from the former A9 standby design.
    state.pop("backup_active", None)
    state.pop("backup_reason", None)
    state.pop("backup_activated_on", None)

    accounts = state.setdefault("accounts", {})
    for account_id in (*ACCOUNT_IDS, *PARKED_ACCOUNT_IDS):
        account_state = accounts.setdefault(str(account_id), {})
        account_state["label"] = account_display_name(account_id)

    if not persistent_calendar:
        # Never seed a fixed June 2027-Feb 2028 or KIRTAN-first schedule.
        # Derive initial assignments strictly from verified dynamic readiness.
        schedule.clear()
        state["calendar_version"] = 6
        update_dynamic_monthly_calendar(
            state, today, positive_int_env("TARGET_POINTS", 5000), fallback_points_per_week
        )
    else:
        state["account_schedule"] = schedule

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
                positive_int_env("TARGET_POINTS", 5000),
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
) -> tuple[date | None, float | None, str, float | None]:
    """Return (certified_ready_date_or_None, rate_used, source, measured_rate)."""
    account_state = state.get("accounts", {}).get(str(account_id), {})
    try:
        balance = max(0, int(account_state.get("last_known_points") or 0))
    except (TypeError, ValueError):
        balance = 0
    measured = estimate_account_weekly_rate(account_state, today)
    if balance >= target_points:
        return today, measured, "verified balance at or above target", measured
    if measured is None or measured <= 0:
        return (
            None,
            None,
            f"earning rate unverified (ideal {fallback_points_per_week}/week is theoretical only)",
            None,
        )
    if mi_points_ledger.has_unattributed_decrease_without_redemption(
        account_state, today=today
    ):
        return (
            None,
            measured,
            "redemption transaction not yet recorded for observed balance decrease",
            measured,
        )

    days = int((max(0, target_points - balance) * 7 + measured - 1) // measured)
    streak_observed_on = _state_date(account_state.get("xiaomi_streak_observed_at"))
    signed_today = (
        streak_observed_on == today
        and account_state.get("xiaomi_has_signed_today") is True
    )
    earning_start = today + timedelta(days=1) if signed_today else today
    return (
        earning_start + timedelta(days=days),
        measured,
        "this account's verified 35-day earning history",
        measured,
    )


def first_monthly_window_month(ready_date: date) -> date:
    """Return the first month whose 1st-14th window includes ready_date."""
    month = date(ready_date.year, ready_date.month, 1)
    if ready_date.day > TARGET_WINDOW_DAYS:
        month = add_months(month, 1)
    return month


def forecast_account_first_to_target(
    account_id: int,
    state: dict[str, Any],
    today: date,
    *,
    target_points: int = 5000,
    ideal_points_per_week: int = 170,
) -> dict[str, Any]:
    """Compute one account's independent first-to-target forecast across all checks.

    Separates:
    - Mathematical projected readiness (using this account's own weekly-tier calendar,
      live streak, observed balance, and observed rate when verified),
    - Verified expiry-safe readiness (requires reconciled point lots),
    - Annual-ledger-certified readiness (requires full certification).
    """
    accounts = state.get("accounts", {}) if isinstance(state, dict) else {}
    account = accounts.get(str(account_id), {}) if isinstance(accounts, dict) else {}
    if not isinstance(account, dict):
        account = {}

    storage, enabled = account_configuration(account_id)
    needs_reauth = account_requires_manual_reauth(state, account_id)
    is_degraded = account.get("session_health") == "degraded"
    session_verified, session_status = account_session_verification_status(account_id, state)

    raw_points = account.get("last_known_points")
    observed_balance = raw_points if type(raw_points) is int and raw_points >= 0 else None
    observed_on = points_balance_observed_on(account)
    balance_fresh = observed_on == today and observed_balance is not None

    ledger = account.get(mi_points_ledger.LEDGER_KEY)
    ledger_reconciled = isinstance(ledger, dict) and ledger.get("point_lots_reconciled") is True
    expiring_lots: list[tuple[date, int]] | None = None
    effective_points = observed_balance if observed_balance is not None else 0
    if ledger_reconciled and observed_balance is not None:
        raw_lots = ledger.get("verified_point_lots")
        today_valid = mi_points_ledger.projected_valid_point_balance(account, as_of=today)
        if today_valid.get("verified") and isinstance(raw_lots, list):
            try:
                parsed_lots = [
                    (date.fromisoformat(str(lot.get("estimated_expires_on"))[:10]), int(lot.get("remaining_points")))
                    for lot in raw_lots
                    if isinstance(lot, dict)
                ]
                if sum(amt for _, amt in parsed_lots) == observed_balance:
                    expiring_lots = parsed_lots
                    effective_points = int(today_valid.get("projected_valid_points") or 0)
            except (TypeError, ValueError):
                expiring_lots = None

    # Check if account cannot operate at all (missing secret, claims disabled, reauth, degraded, missing wallet)
    unavailable_reasons: list[str] = []
    if not storage:
        unavailable_reasons.append("MISSING_SESSION_SECRET")
    if not enabled:
        unavailable_reasons.append("CLAIMS_DISABLED")
    if needs_reauth:
        unavailable_reasons.append("LOGIN_REQUIRED")
    if is_degraded:
        unavailable_reasons.append("SESSION_DEGRADED")
    if observed_balance is None:
        unavailable_reasons.append("BALANCE_UNAVAILABLE")

    if unavailable_reasons:
        unavailable_disclosure = _account_tracking_and_readiness_disclosure(
            account,
            today=today,
            target_points=target_points,
            observed_balance=observed_balance,
            observed_on=observed_on,
            balance_fresh=balance_fresh,
            wallet_policy=(
                mi_points_ledger.evaluate_wallet_limit_policy(
                    account, observed_balance=observed_balance, as_of=today
                )
                if observed_balance is not None
                else None
            ),
            ledger_reconciled=ledger_reconciled,
            plan_status="FORECAST_UNAVAILABLE",
        )
        return {
            "account_id": account_id,
            "label": account_display_name(account_id),
            "plan_status": "FORECAST_UNAVAILABLE",
            "observed_balance": observed_balance,
            "effective_points": observed_balance,
            "balance_observed_on": observed_on.isoformat() if observed_on else None,
            "balance_fresh": balance_fresh,
            "observed_weekly_rate_points": estimate_account_weekly_rate(account, today),
            "tier_sequence": [],
            "mathematical_ready_date": None,
            "max_pace_ready_date": None,
            "expiry_safe_ready_date": None,
            "certified_ready_date": None,
            "earliest_viable_window_month": None,
            "points_expiring_before_target": None,
            "ledger_reconciled": ledger_reconciled,
            "is_guaranteed": False,
            "certifiable": False,
            "blockers": unavailable_reasons,
            "mathematical_explanation": (
                f"Forecast unavailable for {account_display_name(account_id)} (A{account_id}): "
                + ", ".join(unavailable_reasons)
                + "."
            ),
            **unavailable_disclosure,
        }

    assert observed_balance is not None
    wallet_policy = mi_points_ledger.evaluate_wallet_limit_policy(
        account, observed_balance=observed_balance, as_of=today
    )
    redemption_summary = mi_points_ledger.latest_redemption_summary(account, today=today)
    cycle_number = (
        int(redemption_summary.get("redemption_count", 1))
        if isinstance(redemption_summary, dict)
        else 0
    )
    cycle_key = f"acct:{account_id}:cycle:{cycle_number}"
    recurring_req = adaptive_planner.recurring_accumulation_requirement(
        observed_balance, target_points
    )
    conditional_preview = {
        "status": "CONDITIONAL",
        "is_conditional": True,
        "certified": False,
        "assumed_in_optimizer": False,
        "cycle_number": cycle_number + 1,
        "note": (
            "CONDITIONAL scenario only: subsequent reuse after achieving 5,000 requires "
            "an actual verified redemption transaction and post-redemption wallet balance; "
            "never assumed or reserved before redemption occurs."
        ),
    }

    if not wallet_policy["policy_valid"]:
        discrepancy_ass = assess_account_readiness(
            account_id,
            state,
            today,
            target_points=target_points,
            ideal_points_per_week=ideal_points_per_week,
        )
        discrepancy_blockers = list(discrepancy_ass.get("certification_blockers") or [])
        if str(wallet_policy["status"]) not in discrepancy_blockers:
            discrepancy_blockers.insert(0, str(wallet_policy["status"]))
        discrepancy_disclosure = _account_tracking_and_readiness_disclosure(
            account,
            today=today,
            target_points=target_points,
            observed_balance=observed_balance,
            observed_on=observed_on,
            balance_fresh=balance_fresh,
            wallet_policy=wallet_policy,
            ledger_reconciled=ledger_reconciled,
            plan_status="NOT_CERTIFIABLE",
        )
        return {
            "account_id": account_id,
            "label": account_display_name(account_id),
            "plan_status": "NOT_CERTIFIABLE",
            "observed_balance": observed_balance,
            "spendable_verified_balance": None,
            "effective_points": 0,
            "balance_observed_on": observed_on.isoformat() if observed_on else None,
            "balance_fresh": balance_fresh,
            "observed_weekly_rate_points": estimate_account_weekly_rate(account, today),
            "tier_sequence": [],
            "cycle_number": cycle_number,
            "cycle_key": cycle_key,
            "recurring_requirement": recurring_req,
            "conditional_recurring_preview": conditional_preview,
            "mathematical_ready_date": None,
            "max_pace_ready_date": None,
            "max_pace_is_upper_bound": True,
            "expiry_safe_ready_date": None,
            "certified_ready_date": None,
            "earliest_viable_window_month": None,
            "points_expiring_before_target": None,
            "ledger_reconciled": ledger_reconciled,
            "wallet_limit_policy_status": wallet_policy["status"],
            "published_wallet_limit": mi_points_ledger.PUBLISHED_WALLET_BALANCE_LIMIT,
            "effective_wallet_limit": wallet_policy["effective_wallet_limit"],
            "excess_above_published_limit": wallet_policy["excess_above_published_limit"],
            "is_guaranteed": False,
            "certifiable": False,
            "blockers": discrepancy_blockers,
            "mathematical_explanation": (
                f"NOT_CERTIFIABLE for {account_display_name(account_id)} (A{account_id}): "
                f"{wallet_policy['status']} (raw wallet={observed_balance:,}, excess above 5,000="
                f"{wallet_policy['excess_above_published_limit']:,} without verified Xiaomi exception evidence)."
            ),
            **discrepancy_disclosure,
        }

    streak_obs_date = _state_date(
        account.get("xiaomi_streak_observed_at") or account.get("xiaomi_streak_observed_date")
    )
    signed_today = account_signed_today_from_state(account, today)
    earning_start = today + timedelta(days=1) if signed_today else today

    raw_streak = account.get("xiaomi_streak_days")
    if streak_obs_date == today and type(raw_streak) is int and 0 <= raw_streak <= 7:
        initial_streak = raw_streak
    elif streak_obs_date == today - timedelta(days=1) and account.get("xiaomi_has_signed_today") is True and type(raw_streak) is int and 0 <= raw_streak <= 7:
        initial_streak = raw_streak
    else:
        resolved = streak_memory.resolve_effective_streak_state(account, today)
        r_days = resolved.get("streak_days") if resolved.get("status") == "KNOWN" else None
        initial_streak = r_days if type(r_days) is int and 0 <= r_days <= 7 else 0

    adaptive = account.get("adaptive_pacing")
    segments: list[dict[str, Any]] | None = None
    if isinstance(adaptive, dict):
        cal = adaptive.get("calendar")
        if isinstance(cal, dict) and isinstance(cal.get("segments"), list) and cal["segments"]:
            tail_end = str(cal["segments"][-1].get("end_date", ""))[:10]
            if tail_end >= earning_start.isoformat():
                segments = cal["segments"]
    if segments is None:
        _, _, deadline_dt = account_adaptive_deadline(
            account_id,
            state.get("account_schedule", {}) if isinstance(state, dict) else {},
            today,
            account_state=account,
            target_points=target_points,
            ideal_points_per_week=ideal_points_per_week,
        )
        fallback_cal = adaptive_planner.build_weekly_calendar(
            start_date=earning_start,
            deadline=max(earning_start, deadline_dt),
            balance=observed_balance,
            target=target_points,
        )
        segments = fallback_cal.get("segments") if isinstance(fallback_cal.get("segments"), list) else []

    annual_headroom: dict[int, int] | None = None
    verified_years: dict[int, int] = {}
    for year in range(today.year, today.year + 3):
        probe = today if year == today.year else date(year, 1, 1)
        budget = account_annual_credit_budget(
            account,
            probe,
            required_credit_points=1,
            allow_year_rollover=(year == today.year),
        )
        b_status = str(budget.get("status") or "")
        if (
            b_status
            in {
                "CAP_HEADROOM_AVAILABLE",
                "ANNUAL_CAP_HEADROOM_INSUFFICIENT",
                "ANNUAL_CAP_ALREADY_EXCEEDED",
            }
            or budget.get("legacy_annual_credits_status") == mi_points_ledger.LEGACY_STATUS_VERIFIED
        ) and budget.get("remaining_annual_headroom") is not None:
            verified_years[year] = max(0, int(budget.get("remaining_annual_headroom") or 0))
    if verified_years:
        annual_headroom = verified_years

    scheduled_sim = adaptive_planner.simulate_discrete_first_to_target(
        start_date=earning_start,
        balance=observed_balance,
        target=target_points,
        initial_streak=initial_streak,
        segments=segments,
        expiring_lots=expiring_lots,
        annual_headroom_by_year=annual_headroom,
        wallet_cap=max(wallet_policy["effective_wallet_limit"], target_points),
    )
    max_pace_sim = adaptive_planner.simulate_discrete_first_to_target(
        start_date=earning_start,
        balance=observed_balance,
        target=target_points,
        initial_streak=initial_streak,
        segments=None,
        expiring_lots=expiring_lots,
        annual_headroom_by_year=annual_headroom,
        wallet_cap=max(wallet_policy["effective_wallet_limit"], target_points),
    )

    measured_rate = estimate_account_weekly_rate(account, today)
    sched_ready_raw = scheduled_sim.get("ready_date")
    math_ready_date = date.fromisoformat(str(sched_ready_raw)) if sched_ready_raw else None
    if math_ready_date is not None and measured_rate is not None and 0 < measured_rate < float(adaptive_planner.MAX_WEEKLY_POINTS):
        net_gap = max(0, target_points - effective_points)
        if net_gap > 0:
            rate_days = math.ceil(net_gap * 7 / measured_rate)
            rate_ready_date = earning_start + timedelta(days=rate_days)
            if rate_ready_date > math_ready_date:
                math_ready_date = rate_ready_date

    # Check if observed_balance already satisfies target at today (accounting for verified expiry if reconciled).
    if effective_points >= target_points and (not expiring_lots or all(exp > today for exp, _ in expiring_lots)):
        if observed_balance >= target_points and effective_points >= target_points:
            math_ready_date = today

    max_ready_raw = max_pace_sim.get("ready_date")
    expiry_safe_ready_iso = (
        math_ready_date.isoformat()
        if math_ready_date is not None and expiring_lots is not None
        else None
    )

    certified_ready_iso: str | None = None
    target_assessment: dict[str, Any] | None = None
    if math_ready_date is not None:
        viable_month = first_monthly_window_month(math_ready_date)
        target_assessment = assess_account_readiness(
            account_id,
            state,
            today,
            target_points=target_points,
            target_month=viable_month,
            ideal_points_per_week=ideal_points_per_week,
        )
        if target_assessment.get("eligible_for_monthly_slot") and target_assessment.get("certified_ready_date"):
            certified_ready_iso = str(target_assessment["certified_ready_date"])
    else:
        target_assessment = assess_account_readiness(
            account_id,
            state,
            today,
            target_points=target_points,
            ideal_points_per_week=ideal_points_per_week,
        )

    blockers = list(target_assessment.get("certification_blockers") or [])
    if scheduled_sim.get("blocked_reason") and scheduled_sim["blocked_reason"] not in blockers:
        blockers.append(str(scheduled_sim["blocked_reason"]))

    infeasible_reasons = {
        "ANNUAL_CAP_HEADROOM_INSUFFICIENT",
        "ANNUAL_CAP_ALREADY_EXCEEDED",
        "EXPIRY_LOSS_MAKES_TARGET_INFEASIBLE",
        "HORIZON_EXCEEDED",
        "MAXIMUM_REWARD_CALENDAR_INFEASIBLE",
    }
    if certified_ready_iso is not None and not blockers:
        plan_status = "FEASIBLE"
    elif math_ready_date is None or any(
        code in infeasible_reasons
        for code in ([scheduled_sim.get("blocked_reason")] if scheduled_sim.get("blocked_reason") else [])
    ):
        plan_status = "NOT_FEASIBLE"
    else:
        plan_status = "PROVISIONAL"

    math_ready_iso = math_ready_date.isoformat() if math_ready_date is not None else None
    viable_month_iso = (
        first_monthly_window_month(math_ready_date).strftime("%Y-%m")
        if math_ready_date is not None
        else None
    )
    tier_seq = list(scheduled_sim.get("tier_sequence") or [])
    exp_loss = (
        int(scheduled_sim.get("points_expired_before_target") or 0)
        if expiring_lots is not None
        else None
    )

    if plan_status == "FEASIBLE":
        explanation = (
            f"Certified FEASIBLE: reaches {target_points:,} on {certified_ready_iso} "
            f"(viable slot {viable_month_iso}; valid={effective_points:,}, req={recurring_req['required_additional_points']:,}, "
            f"rate={measured_rate}/wk, tiers={tier_seq[:4]}, cycle={cycle_number})."
        )
    elif plan_status == "NOT_FEASIBLE":
        explanation = (
            f"NOT_FEASIBLE: discrete/cap simulation blocked by {scheduled_sim.get('blocked_reason') or ', '.join(blockers)} "
            f"(wallet={observed_balance:,}, tiers={tier_seq[:4]}, cycle={cycle_number})."
        )
    else:
        rate_note = f"observed {measured_rate}/wk" if measured_rate is not None else "tier schedule (rate <28d unverified)"
        explanation = (
            f"PROVISIONAL (not guaranteed): mathematical projection {math_ready_iso} "
            f"(max-pace upper bound {max_ready_raw}; wallet={observed_balance:,}, req={recurring_req['required_additional_points']:,}, "
            f"streak={initial_streak}, tiers={tier_seq[:4]}, {rate_note}, cycle={cycle_number}; "
            f"uncertified due to: {', '.join(blockers) or session_status})."
        )

    viable_month_dt = (
        first_monthly_window_month(math_ready_date)
        if math_ready_date is not None
        else None
    )
    viable_window_end = (
        viable_month_dt + timedelta(days=TARGET_WINDOW_DAYS - 1)
        if viable_month_dt is not None
        else None
    )
    disclosure = _account_tracking_and_readiness_disclosure(
        account,
        today=today,
        target_points=target_points,
        observed_balance=observed_balance,
        observed_on=observed_on,
        balance_fresh=balance_fresh,
        wallet_policy=wallet_policy,
        ledger_reconciled=ledger_reconciled,
        window_end=viable_window_end,
        certified=(plan_status == "FEASIBLE"),
        month_window_expiry_safe=bool(target_assessment.get("future_window_expiry_safe")),
        plan_status=plan_status,
        annual_budget=account_annual_credit_budget(account, today, required_credit_points=1),
    )

    return {
        "account_id": account_id,
        "label": account_display_name(account_id),
        "plan_status": plan_status,
        "observed_balance": observed_balance,
        "spendable_verified_balance": wallet_policy["spendable_verified_balance"],
        "effective_points": effective_points,
        "wallet_limit_policy_status": wallet_policy["status"],
        "published_wallet_limit": mi_points_ledger.PUBLISHED_WALLET_BALANCE_LIMIT,
        "effective_wallet_limit": wallet_policy["effective_wallet_limit"],
        "excess_above_published_limit": wallet_policy["excess_above_published_limit"],
        "balance_observed_on": observed_on.isoformat() if observed_on else None,
        "balance_fresh": balance_fresh,
        "observed_weekly_rate_points": measured_rate,
        "initial_streak_days": initial_streak,
        "signed_today": signed_today,
        "tier_sequence": tier_seq,
        "cycle_number": cycle_number,
        "cycle_key": cycle_key,
        "recurring_requirement": recurring_req,
        "conditional_recurring_preview": conditional_preview,
        "mathematical_ready_date": math_ready_iso,
        "max_pace_ready_date": max_ready_raw,
        "max_pace_is_upper_bound": True,
        "expiry_safe_ready_date": expiry_safe_ready_iso,
        "certified_ready_date": certified_ready_iso,
        "earliest_viable_window_month": viable_month_iso,
        "points_expiring_before_target": exp_loss,
        "ledger_reconciled": ledger_reconciled,
        "is_guaranteed": plan_status == "FEASIBLE",
        "certifiable": plan_status == "FEASIBLE",
        "blockers": blockers,
        "mathematical_explanation": explanation,
        **disclosure,
    }


def refresh_first_to_5000_forecast(
    state: dict[str, Any],
    today: date,
    target_points: int = 5000,
    fallback_points_per_week: int = 170,
) -> dict[str, Any]:
    """Compute and persist independent nine-account first-to-target forecasts."""
    forecasts = [
        forecast_account_first_to_target(
            account_id,
            state,
            today,
            target_points=target_points,
            ideal_points_per_week=fallback_points_per_week,
        )
        for account_id in ROTATION_ACCOUNT_IDS
    ]
    ranked = practical_reasoning.rank_first_to_target_forecasts(forecasts)
    first_slot_month = current_open_slot_month(today)
    month_starts = [add_months(first_slot_month, offset) for offset in range(12)]
    staggered_preview = practical_reasoning.compute_practical_staggered_preview(
        ranked,
        month_starts,
        target_points=target_points,
        window_days=TARGET_WINDOW_DAYS,
    )
    bundle = {
        "as_of_date": today.isoformat(),
        "target_points": target_points,
        "accounts_ranked": ranked,
        "staggered_preview": staggered_preview,
    }
    state["first_to_5000_forecast"] = bundle
    state["provisional_staggered_plan"] = staggered_preview
    return bundle


def _parse_iso_ready_date_in_window(
    raw_ready: Any,
    month_key: str,
    max_allowed_date: date,
) -> date | None:
    """Strictly parse an ISO readiness date within the month's 1..14 readiness window."""
    if not re.fullmatch(r"\d{4}-(?:0[1-9]|1[0-2])", str(month_key or "")):
        return None
    if not isinstance(raw_ready, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw_ready):
        return None
    try:
        ready_dt = date.fromisoformat(raw_ready)
    except ValueError:
        return None
    month_start = date(int(month_key[:4]), int(month_key[5:7]), 1)
    window_end = month_start + timedelta(days=TARGET_WINDOW_DAYS - 1)
    if not (month_start <= ready_dt <= window_end) or ready_dt > max_allowed_date:
        return None
    return ready_dt


def _historical_observations_for_account(
    account: dict[str, Any],
    today: date,
) -> list[tuple[date, int, str]]:
    """Collect dated historical balance observations on or before ``today``."""
    observations: list[tuple[date, int, str]] = []
    for history_key in ("points_history", "balance_history"):
        rows = account.get(history_key)
        if not isinstance(rows, list):
            continue
        for item in rows:
            if not isinstance(item, dict):
                continue
            raw_d = item.get("date")
            pts = parse_points(item.get("points"))
            if not isinstance(raw_d, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw_d) or pts is None:
                continue
            try:
                obs_d = date.fromisoformat(raw_d)
            except ValueError:
                continue
            if obs_d <= today:
                observations.append((obs_d, pts, history_key))

    obs_on = points_balance_observed_on(account)
    cur_bal = parse_points(account.get("last_known_points"))
    if obs_on is not None and cur_bal is not None and obs_on <= today:
        observations.append((obs_on, cur_bal, "live_snapshot"))

    ledger = account.get(mi_points_ledger.LEDGER_KEY)
    if isinstance(ledger, dict):
        for ev in ledger.get("events", []) if isinstance(ledger.get("events"), list) else []:
            if not isinstance(ev, dict):
                continue
            raw_ev_d = ev.get("credited_on")
            ev_after = parse_points(ev.get("after_points"))
            if not isinstance(raw_ev_d, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw_ev_d) or ev_after is None:
                continue
            try:
                ev_d = date.fromisoformat(raw_ev_d)
            except ValueError:
                continue
            if ev_d <= today:
                observations.append((ev_d, ev_after, "ledger_event"))

        rdm = mi_points_ledger.latest_redemption_summary(account, today=today)
        for item in rdm.get("verified_redemptions", []) if isinstance(rdm, dict) else []:
            if not isinstance(item, dict):
                continue
            raw_rd_d = item.get("redeemed_on")
            b_before = item.get("balance_before")
            if not isinstance(raw_rd_d, str) or type(b_before) is not int:
                continue
            try:
                rd_d = date.fromisoformat(raw_rd_d)
            except ValueError:
                continue
            if rd_d <= today:
                observations.append((rd_d, b_before, "redemption_before"))
                b_after = item.get("balance_after")
                if type(b_after) is int:
                    observations.append((rd_d, b_after, "redemption_after"))

    return observations


def _has_historical_balance_evidence_for_window(
    observations: list[tuple[date, int, str]],
    *,
    month_start: date,
    ready_dt: date,
    window_end: date,
    target_points: int,
    matching_rdm_date: date | None,
    valid_lots_at_ready: int,
    lots_earliest_credited: date | None,
) -> bool:
    """Require timestamped historical balance observations tying ``target_points`` to ``ready_dt``."""
    # Any non-redemption observation inside [ready_dt, min(window_end, matching_rdm_date)] strictly
    # below target_points proves the account had NOT completed target_points by ready_dt.
    for obs_d, pts, src in observations:
        if not (ready_dt <= obs_d <= window_end):
            continue
        if matching_rdm_date is not None and obs_d >= matching_rdm_date:
            continue
        if pts < target_points:
            return False

    # Direct proof: an observation inside [ready_dt, window_end] reached target_points.
    if any(
        ready_dt <= obs_d <= window_end and pts >= target_points
        for obs_d, pts, _ in observations
    ):
        return True

    # Carry-over proof: observed >= target_points on/before ready_dt (not a later today snapshot),
    # with zero intervening < target_points drops up to ready_dt and valid unredeemed lots from <= obs_d.
    if valid_lots_at_ready >= target_points:
        prior_highs = [
            obs_d
            for obs_d, pts, _ in observations
            if obs_d <= ready_dt and pts >= target_points
        ]
        if prior_highs:
            latest_high = max(prior_highs)
            dropped_after = any(
                latest_high <= obs_d <= ready_dt and pts < target_points
                for obs_d, pts, _ in observations
            )
            if not dropped_after and (lots_earliest_credited is None or lots_earliest_credited <= ready_dt):
                return True

    return False


def _validate_completed_allocation_record(
    month_key: str,
    rec: Any,
    state: dict[str, Any],
    today: date,
    target_points: int,
) -> dict[str, Any] | None:
    """Validate an explicit monthly completion record with full historical and ledger proof."""
    if not isinstance(rec, dict) or not re.fullmatch(r"\d{4}-(?:0[1-9]|1[0-2])", str(month_key or "")):
        return None
    if rec.get("month") is not None and str(rec.get("month")) != month_key:
        return None
    raw_aid = rec.get("account_id")
    if type(raw_aid) is not int or raw_aid not in ROTATION_ACCOUNT_IDS:
        return None

    raw_bal = rec.get("verified_balance")
    if type(raw_bal) is not int or raw_bal < target_points:
        return None

    ready_dt = _parse_iso_ready_date_in_window(rec.get("ready_date"), month_key, today)
    if ready_dt is None:
        return None

    month_start = date(int(month_key[:4]), int(month_key[5:7]), 1)
    window_end = month_start + timedelta(days=TARGET_WINDOW_DAYS - 1)

    accounts = state.get("accounts", {}) if isinstance(state, dict) else {}
    account = accounts.get(str(raw_aid), {}) if isinstance(accounts, dict) else {}
    if not isinstance(account, dict):
        return None

    wallet_policy = mi_points_ledger.evaluate_wallet_limit_policy(
        account, observed_balance=raw_bal, as_of=ready_dt
    )
    if not wallet_policy["policy_valid"]:
        return None

    ledger = account.get(mi_points_ledger.LEDGER_KEY)
    if not isinstance(ledger, dict) or ledger.get("point_lots_reconciled") is not True:
        return None
    if mi_points_ledger.has_unattributed_decrease_without_redemption(account, today=today):
        return None

    # Year baseline and ledger adjustments must be verified and free of unexplained spikes up to window_end.
    years = ledger.get("calendar_years", {})
    ys = years.get(str(ready_dt.year)) if isinstance(years, dict) else None
    if not (
        isinstance(ys, dict)
        and ys.get("baseline_verified") is True
        and ys.get("reconciliation_required") is False
    ):
        return None
    reasons = ys.get("reconciliation_reasons", [])
    if isinstance(reasons, list) and "unattributed_positive_balance_movement" in reasons:
        return None
    raw_rec_through = ys.get("reconciled_through_date")
    if not isinstance(raw_rec_through, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw_rec_through):
        return None
    try:
        rec_through = date.fromisoformat(raw_rec_through)
    except ValueError:
        return None
    if rec_through > today:
        return None

    for adj in ledger.get("balance_adjustments", []) if isinstance(ledger.get("balance_adjustments"), list) else []:
        if not isinstance(adj, dict):
            return None
        try:
            adj_d = date.fromisoformat(str(adj.get("observed_on") or ""))
        except ValueError:
            return None
        if adj_d <= window_end and adj.get("attribution", "unknown") == "unknown" and (adj.get("delta_points") or 0) > 0:
            return None

    # Verify reconciled lots and their creation/expiry dates relative to ready_dt.
    lots = ledger.get("verified_point_lots")
    if not isinstance(lots, list):
        return None
    valid_lots_at_ready = 0
    lots_earliest_credited: date | None = None
    for lot in lots:
        if not isinstance(lot, dict):
            return None
        pts = lot.get("remaining_points")
        if type(pts) is not int or pts <= 0:
            return None
        try:
            cred_d = date.fromisoformat(str(lot.get("credited_on") or ""))
            exp_d = date.fromisoformat(str(lot.get("estimated_expires_on") or ""))
        except ValueError:
            return None
        if cred_d > today or exp_d < cred_d:
            return None
        if cred_d <= ready_dt and exp_d > ready_dt:
            valid_lots_at_ready += pts
            if lots_earliest_credited is None or cred_d < lots_earliest_credited:
                lots_earliest_credited = cred_d

    # Compute year credits through window_end from baseline + post-baseline verified Daily Fire events.
    baseline_pts = int(ys.get("baseline_credited_points") or 0)
    year_ev_pts = 0
    for ev in ledger.get("events", []) if isinstance(ledger.get("events"), list) else []:
        if not isinstance(ev, dict):
            continue
        try:
            ev_d = date.fromisoformat(str(ev.get("credited_on") or ""))
        except ValueError:
            continue
        pts = ev.get("points")
        if ev_d.year == ready_dt.year and rec_through < ev_d <= window_end and type(pts) is int and pts > 0:
            year_ev_pts += pts
    year_credits_by_window = baseline_pts + year_ev_pts

    observations = _historical_observations_for_account(account, today)

    # Check if an existing reservation agrees cleanly on account, month, and exact ready_date.
    reservations = state.get("cycle_reservations", {}) if isinstance(state, dict) else {}
    if isinstance(reservations, dict):
        for res in reservations.values():
            if (
                isinstance(res, dict)
                and res.get("account_id") == raw_aid
                and res.get("month") == month_key
                and res.get("certified") is True
            ):
                ev_res = res.get("ledger_evidence") or {}
                if ev_res.get("ready_date") and ev_res.get("ready_date") != ready_dt.isoformat():
                    return None

    # Find chronologically compatible non-cancelled verified redemption(s) for this completion, if redeemed.
    explicit_tx_id = rec.get("redemption_transaction_id") or rec.get("transaction_id")
    rdm_summary = mi_points_ledger.latest_redemption_summary(account, today=today)
    verified_rdms = list(rdm_summary.get("verified_redemptions", [])) if isinstance(rdm_summary, dict) else []

    matching_rdm_date: date | None = None
    matching_rdm_tx_id: str | None = None
    candidate_rdms: list[tuple[date, dict[str, Any]]] = []
    for item in verified_rdms:
        if not isinstance(item, dict):
            continue
        net_pts = int(item.get("net_redeemed_points", item.get("redeemed_points", 0)) or 0)
        b_before = item.get("balance_before")
        if net_pts <= 0 or type(b_before) is not int or b_before < target_points:
            continue
        if item.get("allocation_month") is not None and str(item["allocation_month"]) != month_key:
            continue
        try:
            rd_d = date.fromisoformat(str(item.get("redeemed_on") or ""))
        except ValueError:
            continue
        if rd_d < ready_dt or rd_d > today:
            continue
        if explicit_tx_id is not None and str(item.get("transaction_id") or "") != str(explicit_tx_id):
            continue
        if rd_d == today and isinstance(rdm_summary, dict) and rdm_summary.get("transaction_id") == item.get("transaction_id"):
            if rdm_summary.get("same_day_ordering_verified") is False:
                continue
        candidate_rdms.append((rd_d, item))

    if explicit_tx_id is not None and not candidate_rdms:
        return None

    # If unredeemed lots still hold >= raw_bal (>= target_points) at ready_dt, validate directly with historical observations.
    if valid_lots_at_ready >= raw_bal and explicit_tx_id is None:
        if not _has_historical_balance_evidence_for_window(
            observations,
            month_start=month_start,
            ready_dt=ready_dt,
            window_end=window_end,
            target_points=raw_bal,
            matching_rdm_date=None,
            valid_lots_at_ready=valid_lots_at_ready,
            lots_earliest_credited=lots_earliest_credited,
        ):
            return None
        return {
            "month": month_key,
            "account_id": raw_aid,
            "verified_balance": raw_bal,
            "ready_date": ready_dt.isoformat(),
        }

    # Otherwise, completion points must be substantiated by a chronologically linked verified redemption.
    for rd_d, item in candidate_rdms:
        # Either the redemption happened in [ready_dt, window_end], OR a pre-redemption observation
        # in [ready_dt, window_end] proved >= target_points before rd_d with no earlier redemption in between.
        earlier_rdms_in_gap = any(
            ready_dt <= date.fromisoformat(str(other.get("redeemed_on"))) < rd_d
            and other.get("transaction_id") != item.get("transaction_id")
            for other in verified_rdms
            if isinstance(other, dict) and other.get("redeemed_on")
        )
        if earlier_rdms_in_gap:
            continue
        in_window_rdm = ready_dt <= rd_d <= window_end
        if not in_window_rdm:
            # Later-date redemption requires explicit historical balance proof inside [ready_dt, window_end]
            # before rd_d AND non-zero verified ledger credits by window_end.
            has_in_win_obs = any(
                ready_dt <= obs_d <= window_end and pts >= target_points
                for obs_d, pts, src in observations
                if src != "redemption_before"
            )
            if not has_in_win_obs:
                continue
        if _has_historical_balance_evidence_for_window(
            observations,
            month_start=month_start,
            ready_dt=ready_dt,
            window_end=window_end,
            target_points=raw_bal,
            matching_rdm_date=rd_d,
            valid_lots_at_ready=valid_lots_at_ready,
            lots_earliest_credited=lots_earliest_credited,
        ) and (year_credits_by_window > 0 or valid_lots_at_ready > 0):
            matching_rdm_date = rd_d
            matching_rdm_tx_id = str(item.get("transaction_id") or "")
            break

    if matching_rdm_date is None:
        return None

    return {
        "month": month_key,
        "account_id": raw_aid,
        "verified_balance": raw_bal,
        "ready_date": ready_dt.isoformat(),
        "supporting_redemption_tx_id": matching_rdm_tx_id,
    }


def _redemption_matches_reservation(
    res: dict[str, Any],
    rdm_item: dict[str, Any],
    rdm_idx: int,
    *,
    rdm_summary: dict[str, Any] | None,
    src_idx_map: dict[str, tuple[int, date]],
    prev_closed_idx: int | None,
    prev_closed_date: date | None,
    used_tx_ids: set[str],
    has_unattributed_drop: bool,
    target_points: int,
    today: date,
    account_state: dict[str, Any] | None = None,
) -> bool:
    """Strictly check transaction identity and chronological continuity between a cycle and redemption."""
    if has_unattributed_drop:
        return False
    if isinstance(rdm_summary, dict) and (
        rdm_summary.get("cancellation_integrity_verified") is False
        or rdm_summary.get("cancellation_timeline_verified") is False
    ):
        return False
    if rdm_item.get("cancellation_timeline_verified") is False:
        return False
    tx_id = str(rdm_item.get("transaction_id") or "").strip()
    if not tx_id or tx_id in used_tx_ids:
        return False
    net_pts = int(rdm_item.get("net_redeemed_points", rdm_item.get("redeemed_points", 0)) or 0)
    if net_pts <= 0:
        return False
    try:
        rd_dt = date.fromisoformat(str(rdm_item.get("redeemed_on") or ""))
    except ValueError:
        return False
    if rd_dt > today:
        return False
    eff_limit = mi_points_ledger.validate_wallet_limit_exception(
        account_state, as_of=rd_dt
    )["effective_wallet_limit"]
    eff_post_bal = rdm_item.get("effective_post_redemption_balance", rdm_item.get("balance_after"))
    if type(eff_post_bal) is not int or not (0 <= eff_post_bal <= eff_limit):
        return False
    req_target = int(res.get("target_balance") or target_points)
    b_before = rdm_item.get("balance_before")
    if type(b_before) is not int or b_before < req_target or b_before > eff_limit:
        return False

    # Explicit cycle / month tags on a redemption must match this reservation.
    if rdm_item.get("cycle_id") is not None and str(rdm_item["cycle_id"]) != str(res.get("cycle_id") or ""):
        return False
    if type(rdm_item.get("cycle_number")) is int and rdm_item["cycle_number"] != res.get("cycle_number"):
        return False
    if rdm_item.get("allocation_month") is not None and str(rdm_item["allocation_month"]) != str(res.get("month") or ""):
        return False

    # Strict same-day ordering verification when available.
    if (
        isinstance(rdm_summary, dict)
        and rdm_summary.get("transaction_id") == tx_id
        and rdm_summary.get("same_day_ordering_verified") is False
    ):
        return False

    # Require explicit completion readiness / reservation chronology: redemption cannot precede readiness.
    ev = res.get("ledger_evidence") or {}
    month_key = str(res.get("month") or "")
    try:
        month_start = date(int(month_key[:4]), int(month_key[5:7]), 1)
    except (TypeError, ValueError):
        return False
    window_end = month_start + timedelta(days=TARGET_WINDOW_DAYS - 1)
    ready_dt = _parse_iso_ready_date_in_window(ev.get("ready_date"), month_key, max(today, window_end))
    if ready_dt is None:
        return False

    anchor_dt = ready_dt
    raw_reserved_on = res.get("reserved_on")
    if isinstance(raw_reserved_on, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw_reserved_on):
        try:
            anchor_dt = max(anchor_dt, date.fromisoformat(raw_reserved_on))
        except ValueError:
            return False
    if rd_dt < anchor_dt:
        return False

    raw_rd_at = rdm_item.get("redeemed_at")
    raw_anchor_at = ev.get("ready_at") or res.get("reserved_at")
    if isinstance(raw_rd_at, str) and isinstance(raw_anchor_at, str):
        try:
            rd_ts = datetime.fromisoformat(raw_rd_at.replace("Z", "+00:00"))
            anchor_ts = datetime.fromisoformat(raw_anchor_at.replace("Z", "+00:00"))
        except ValueError:
            return False
        if rd_ts.tzinfo is not None and anchor_ts.tzinfo is not None and rd_ts <= anchor_ts:
            return False

    # Opening source redemption for this cycle cannot also close this cycle or precede it.
    src_tx_id = str(ev.get("source_redemption_tx_id") or "").strip()
    if src_tx_id:
        if tx_id == src_tx_id:
            return False
        if src_tx_id in src_idx_map:
            src_idx, src_dt = src_idx_map[src_tx_id]
            if rdm_idx <= src_idx or rd_dt < src_dt:
                return False

    # Prior closed reservation on this account must strictly precede any next closing redemption.
    if prev_closed_idx is not None:
        if rdm_idx <= prev_closed_idx:
            return False
        if prev_closed_date is not None and rd_dt < prev_closed_date:
            return False

    return True


def validate_slot_allocation_before_redemption(
    state: dict[str, Any],
    month_key: str,
    today: date,
    target_points: int = 5000,
) -> dict[str, Any]:
    """Revalidate an allocated monthly slot against live Xiaomi state before redemption.

    Fails closed when wallet balance dropped below ``target_points``, exceeds the
    published 5,000 limit, snapshot is stale (not observed on ``today``), or session
    health fails, without clearing or silently reallocating the slot to another account.
    """
    reservations = state.get("cycle_reservations", {}) if isinstance(state, dict) else {}
    res_rec = next(
        (
            val
            for val in reservations.values()
            if isinstance(val, dict) and str(val.get("month") or "") == str(month_key)
        ),
        None,
    ) if isinstance(reservations, dict) else None

    aid = res_rec.get("account_id") if isinstance(res_rec, dict) else None
    if type(aid) is not int or aid not in ROTATION_ACCOUNT_IDS:
        return {
            "allowed": False,
            "month": month_key,
            "account_id": aid,
            "blockers": ["NO_SLOT_ALLOCATION"],
            "primary_blocker": "NO_SLOT_ALLOCATION",
            "reservation": res_rec,
        }

    blockers: list[str] = []
    if res_rec.get("redeemed") is True:
        blockers.append("CYCLE_ALREADY_REDEEMED")
    if res_rec.get("immediate_readiness_allocation") is True and res_rec.get("certified") is False:
        current_month_key = date(today.year, today.month, 1).strftime("%Y-%m")
        if str(month_key) != current_month_key or not (1 <= today.day <= TARGET_WINDOW_DAYS):
            blockers.append("MONTHLY_READINESS_WINDOW_EXPIRED")

    accounts_map = state.get("accounts", {}) if isinstance(state, dict) else {}
    account = accounts_map.get(str(aid), {}) if isinstance(accounts_map, dict) else {}
    observed_bal = (
        account.get("last_known_points")
        if isinstance(account, dict) and type(account.get("last_known_points")) is int
        else None
    )
    observed_on = points_balance_observed_on(account)
    if observed_bal is None:
        blockers.append("BALANCE_UNAVAILABLE")
    else:
        if observed_on != today:
            blockers.append("BALANCE_SNAPSHOT_STALE")
        wallet_policy = mi_points_ledger.evaluate_wallet_limit_policy(
            account, observed_balance=observed_bal, as_of=today
        )
        if not wallet_policy.get("policy_valid"):
            blockers.append(
                str(wallet_policy.get("status") or "BALANCE_ABOVE_PUBLISHED_WALLET_LIMIT")
            )
        if observed_bal < int(target_points):
            blockers.append("BALANCE_BELOW_TARGET")

    storage, enabled = account_configuration(aid)
    configured = bool(storage and enabled)
    session_ok, session_status = account_session_verification_status(aid, state)
    if not configured:
        blockers.append("ACCOUNT_SESSION_OR_CLAIM_CONFIGURATION_INELIGIBLE")
    elif not session_ok:
        blockers.append(session_status)

    if res_rec.get("certified") is True:
        ledger = account.get(mi_points_ledger.LEDGER_KEY) if isinstance(account, dict) else None
        if not (isinstance(ledger, dict) and ledger.get("point_lots_reconciled") is True):
            blockers.append("POINT_LOTS_UNRECONCILED")
        else:
            today_proj = mi_points_ledger.projected_valid_point_balance(account, as_of=today)
            if not today_proj.get("verified") or int(today_proj.get("projected_valid_points") or 0) < int(target_points):
                blockers.append("VERIFIED_VALID_BALANCE_BELOW_TARGET")

    return {
        "allowed": len(blockers) == 0,
        "month": month_key,
        "account_id": aid,
        "observed_balance": observed_bal,
        "observed_on": observed_on.isoformat() if observed_on else None,
        "certified": bool(res_rec.get("certified")),
        "immediate_readiness_allocation": bool(res_rec.get("immediate_readiness_allocation")),
        "blockers": blockers,
        "primary_blocker": blockers[0] if blockers else None,
        "reservation": res_rec,
    }


def sync_cycle_reservations(
    state: dict[str, Any],
    today: date,
    target_points: int = 5000,
) -> dict[str, dict[str, Any]]:
    """Persist and reconcile historical monthly cycle reservations independently of the 12-month window.

    Reservations survive once their month leaves the 12-month rolling forecast, and
    only genuinely verified redemption transactions chronologically linked to that cycle
    close it and open a distinct next cycle starting from ``balance_after``.
    """
    reservations = state.get("cycle_reservations")
    if not isinstance(reservations, dict):
        reservations = {}
        state["cycle_reservations"] = reservations

    accounts_map = state.get("accounts", {}) if isinstance(state, dict) else {}
    # Collect existing reservations keyed by cycle_id with valid metadata and readiness date.
    normalized: dict[str, dict[str, Any]] = {}
    for _, val in reservations.items():
        if not isinstance(val, dict):
            continue
        aid = val.get("account_id")
        month_k = str(val.get("month") or "")
        if type(aid) is not int or aid not in ROTATION_ACCOUNT_IDS or not re.fullmatch(r"\d{4}-(?:0[1-9]|1[0-2])", month_k):
            continue
        cycle_num = val.get("cycle_number")
        if type(cycle_num) is not int or cycle_num < 0:
            continue
        if type(val.get("target_balance")) is not int or int(val["target_balance"]) < target_points:
            continue
        ev_val = val.get("ledger_evidence")
        if not isinstance(ev_val, dict):
            continue
        m_start = date(int(month_k[:4]), int(month_k[5:7]), 1)
        m_end = m_start + timedelta(days=TARGET_WINDOW_DAYS - 1)
        res_ready_dt = _parse_iso_ready_date_in_window(ev_val.get("ready_date"), month_k, max(today, m_end))
        if res_ready_dt is None:
            continue
        acct_for_res = accounts_map.get(str(aid), {}) if isinstance(accounts_map, dict) else {}
        acct_res_limit = mi_points_ledger.validate_wallet_limit_exception(
            acct_for_res, as_of=res_ready_dt
        )["effective_wallet_limit"]
        ev_vbal = ev_val.get("verified_balance")
        if ev_vbal is not None and (
            type(ev_vbal) is not int
            or not (0 <= ev_vbal <= acct_res_limit)
            or (val.get("status") == "COMPLETED" and ev_vbal < target_points)
        ):
            continue
        sb_val = val.get("cycle_starting_balance")
        if sb_val is not None and (type(sb_val) is not int or not (0 <= sb_val <= acct_res_limit)):
            continue
        pb_limit = mi_points_ledger.validate_wallet_limit_exception(
            acct_for_res, as_of=today
        )["effective_wallet_limit"]
        pb_val = val.get("post_redemption_balance")
        if pb_val is not None and (type(pb_val) is not int or not (0 <= pb_val <= pb_limit)):
            continue
        cycle_id = str(val.get("cycle_id") or f"acct:{aid}:cycle:{cycle_num}")
        entry = dict(val)
        entry["cycle_id"] = cycle_id
        normalized[cycle_id] = entry

    raw_completed = state.get("completed_monthly_allocations")
    completed_items: list[tuple[str, dict[str, Any]]] = []
    if isinstance(raw_completed, dict):
        for m_k, rec in raw_completed.items():
            completed_items.append((str(m_k), rec))
    elif isinstance(raw_completed, list):
        for rec in raw_completed:
            if isinstance(rec, dict) and rec.get("month"):
                completed_items.append((str(rec["month"]), rec))

    validated_completed: dict[str, dict[str, Any]] = {}
    for m_k, rec in sorted(completed_items, key=lambda pair: pair[0]):
        valid_rec = _validate_completed_allocation_record(m_k, rec, state, today, target_points)
        if valid_rec is not None:
            validated_completed[m_k] = valid_rec

    accounts = state.get("accounts", {}) if isinstance(state, dict) else {}

    def _reconcile_account_closures(aid: int) -> tuple[dict[str, tuple[int, dict[str, Any]]], int]:
        acct = accounts.get(str(aid), {}) if isinstance(accounts, dict) else {}
        rdm = mi_points_ledger.latest_redemption_summary(acct, today=today)
        rdms = sorted(
            list(rdm.get("verified_redemptions", [])) if isinstance(rdm, dict) else [],
            key=lambda item: (str(item.get("redeemed_on", "")), str(item.get("redeemed_at") or ""), str(item.get("transaction_id") or "")),
        )
        has_drop = mi_points_ledger.has_unattributed_decrease_without_redemption(acct, today=today)
        tx_pos_map: dict[str, tuple[int, date]] = {}
        for idx, item in enumerate(rdms):
            tid = str(item.get("transaction_id") or "").strip()
            if tid and tid not in tx_pos_map:
                try:
                    tx_pos_map[tid] = (idx, date.fromisoformat(str(item.get("redeemed_on") or "")))
                except ValueError:
                    pass

        aid_res = sorted(
            (res for res in normalized.values() if res.get("account_id") == aid),
            key=lambda res: (int(res["cycle_number"]), str(res["month"])),
        )
        used_tx_ids: set[str] = set()
        prev_closed_idx: int | None = None
        prev_closed_date: date | None = None
        matched_by_cid: dict[str, tuple[int, dict[str, Any]]] = {}

        for res in aid_res:
            chosen_idx: int | None = None
            chosen_item: dict[str, Any] | None = None

            # Preserve existing verified closure binding first if still valid and unique.
            existing_tx = str(res.get("closed_by_redemption_id") or "").strip() if res.get("redeemed") is True else ""
            if existing_tx:
                for idx, item in enumerate(rdms):
                    if str(item.get("transaction_id") or "").strip() != existing_tx:
                        continue
                    if _redemption_matches_reservation(
                        res, item, idx,
                        rdm_summary=rdm,
                        src_idx_map=tx_pos_map,
                        prev_closed_idx=prev_closed_idx,
                        prev_closed_date=prev_closed_date,
                        used_tx_ids=used_tx_ids,
                        has_unattributed_drop=has_drop,
                        target_points=target_points,
                        today=today,
                        account_state=acct,
                    ):
                        chosen_idx = idx
                        chosen_item = item
                    break

            # Otherwise bind the first unused, chronologically linked target-cycle redemption.
            if chosen_item is None:
                for idx, item in enumerate(rdms):
                    if _redemption_matches_reservation(
                        res, item, idx,
                        rdm_summary=rdm,
                        src_idx_map=tx_pos_map,
                        prev_closed_idx=prev_closed_idx,
                        prev_closed_date=prev_closed_date,
                        used_tx_ids=used_tx_ids,
                        has_unattributed_drop=has_drop,
                        target_points=target_points,
                        today=today,
                        account_state=acct,
                    ):
                        chosen_idx = idx
                        chosen_item = item
                        break

            if chosen_item is not None and chosen_idx is not None:
                tx_id = str(chosen_item["transaction_id"]).strip()
                orig_after = int(chosen_item["balance_after"])
                cancelled_pts = int(chosen_item.get("cancelled_points") or 0)
                net_rdm_pts = int(chosen_item.get("net_redeemed_points") or 0)
                eff_post_bal = chosen_item.get("effective_post_redemption_balance", orig_after)
                chosen_limit = mi_points_ledger.validate_wallet_limit_exception(
                    acct, as_of=date.fromisoformat(str(chosen_item["redeemed_on"]))
                )["effective_wallet_limit"]
                if net_rdm_pts <= 0 or type(eff_post_bal) is not int or not (0 <= eff_post_bal <= chosen_limit):
                    res["redeemed"] = False
                    if res.get("status") == "CLOSED_BY_REDEMPTION":
                        res["status"] = (
                            "IMMEDIATE_READY_NOW"
                            if res.get("immediate_readiness_allocation") is True and res.get("certified") is False
                            else "COMPLETED"
                        )
                    res["closed_by_redemption_id"] = None
                    res["closed_on"] = None
                    res["original_post_redemption_balance"] = None
                    res["cancelled_points"] = None
                    res["net_redeemed_points"] = None
                    res["post_redemption_balance"] = None
                    res["subsequent_cycle_credits"] = None
                    res["subsequent_other_adjustments"] = None
                    res["subsequent_expirations"] = None
                    res["current_reconciled_balance"] = None
                else:
                    used_tx_ids.add(tx_id)
                    prev_closed_idx = chosen_idx
                    prev_closed_date = date.fromisoformat(str(chosen_item["redeemed_on"]))
                    res["redeemed"] = True
                    res["status"] = "CLOSED_BY_REDEMPTION"
                    res["closed_by_redemption_id"] = tx_id
                    res["closed_on"] = chosen_item.get("redeemed_on")
                    res["original_post_redemption_balance"] = orig_after
                    res["cancelled_points"] = cancelled_pts
                    res["net_redeemed_points"] = net_rdm_pts
                    res["post_redemption_balance"] = eff_post_bal
                    res["subsequent_cycle_credits"] = chosen_item.get("subsequent_cycle_credits")
                    res["subsequent_other_adjustments"] = chosen_item.get("subsequent_other_adjustments")
                    res["subsequent_expirations"] = chosen_item.get("subsequent_expirations")
                    res["current_reconciled_balance"] = chosen_item.get("expected_current_balance")
                    matched_by_cid[str(res["cycle_id"])] = (chosen_idx, chosen_item)
            else:
                res["redeemed"] = False
                if res.get("status") == "CLOSED_BY_REDEMPTION":
                    res["status"] = (
                        "IMMEDIATE_READY_NOW"
                        if res.get("immediate_readiness_allocation") is True and res.get("certified") is False
                        else "COMPLETED"
                    )
                res["closed_by_redemption_id"] = None
                res["closed_on"] = None
                res["original_post_redemption_balance"] = None
                res["cancelled_points"] = None
                res["net_redeemed_points"] = None
                res["post_redemption_balance"] = None
                res["subsequent_cycle_credits"] = None
                res["subsequent_other_adjustments"] = None
                res["subsequent_expirations"] = None
                res["current_reconciled_balance"] = None

        return matched_by_cid, len(rdms)

    # First reconcile existing persisted reservations before creating any new records from completed_monthly_allocations.
    for aid in ROTATION_ACCOUNT_IDS:
        _reconcile_account_closures(aid)
        aid_comp_months = sorted(
            m_k for m_k, vrec in validated_completed.items() if vrec["account_id"] == aid
        )
        for m_k in aid_comp_months:
            existing_months = {
                res["month"] for res in normalized.values() if res.get("account_id") == aid
            }
            if m_k in existing_months:
                continue
            vrec = validated_completed[m_k]
            v_ready_dt = date.fromisoformat(vrec["ready_date"])

            # A new completed cycle can only start if no earlier cycle for aid remains unredeemed.
            prior_aid_res = sorted(
                (res for res in normalized.values() if res.get("account_id") == aid),
                key=lambda res: (int(res["cycle_number"]), str(res["month"])),
            )
            if prior_aid_res:
                last_res = prior_aid_res[-1]
                if last_res.get("redeemed") is not True or not last_res.get("closed_on"):
                    continue
                try:
                    if date.fromisoformat(str(last_res["closed_on"])) > v_ready_dt:
                        continue
                except ValueError:
                    continue
                cnum = int(last_res["cycle_number"]) + 1
                start_bal = (
                    int(last_res["post_redemption_balance"])
                    if type(last_res.get("post_redemption_balance")) is int
                    else vrec["verified_balance"]
                )
                src_rdm_id = last_res.get("closed_by_redemption_id")
            else:
                acct = accounts.get(str(aid), {}) if isinstance(accounts, dict) else {}
                rdm = mi_points_ledger.latest_redemption_summary(acct, today=today)
                prior_rdms = [
                    item
                    for item in (rdm.get("verified_redemptions", []) if isinstance(rdm, dict) else [])
                    if isinstance(item, dict)
                    and int(item.get("net_redeemed_points", item.get("redeemed_points", 0)) or 0) > 0
                    and type(item.get("balance_before")) is int
                    and item["balance_before"] >= target_points
                    and str(item.get("redeemed_on") or "") < vrec["ready_date"]
                ]
                cnum = len(prior_rdms)
                prior_eff_bal = (
                    prior_rdms[-1].get("effective_post_redemption_balance", prior_rdms[-1].get("balance_after"))
                    if prior_rdms
                    else None
                )
                acct_res_limit_comp = mi_points_ledger.validate_wallet_limit_exception(
                    acct, as_of=v_ready_dt
                )["effective_wallet_limit"]
                start_bal = (
                    int(prior_eff_bal)
                    if prior_rdms and type(prior_eff_bal) is int and 0 <= prior_eff_bal <= acct_res_limit_comp
                    else vrec["verified_balance"]
                )
                src_rdm_id = prior_rdms[-1].get("transaction_id") if prior_rdms else None

            cid = f"acct:{aid}:cycle:{cnum}"
            if cid in normalized:
                continue
            normalized[cid] = {
                "cycle_id": cid,
                "cycle_number": cnum,
                "account_id": aid,
                "label": account_display_name(aid),
                "month": m_k,
                "year": int(m_k[:4]),
                "month_number": int(m_k[5:7]),
                "cycle_starting_balance": start_bal,
                "target_balance": int(target_points),
                "points_required": max(0, int(target_points) - start_bal),
                "status": "COMPLETED",
                "provisional": False,
                "certified": True,
                "ledger_evidence": {
                    "ready_date": vrec["ready_date"],
                    "verified_balance": vrec["verified_balance"],
                    "source": "validated_completed_allocation",
                    "source_redemption_tx_id": src_rdm_id,
                },
                "redeemed": False,
                "closed_by_redemption_id": None,
                "closed_on": None,
                "post_redemption_balance": None,
                "reserved_on": vrec["ready_date"],
            }
            _reconcile_account_closures(aid)

    state["cycle_reservations"] = normalized
    return normalized


def update_dynamic_monthly_calendar(
    state: dict[str, Any],
    today: date,
    target_points: int,
    fallback_points_per_week: int,
) -> dict[str, Any]:
    """Dynamically evaluate all nine primary accounts for each monthly slot."""
    schedule = state.setdefault("account_schedule", {})
    first_slot_month = current_open_slot_month(today)
    first_slot_key = first_slot_month.strftime("%Y-%m")

    state.pop("backup_active", None)
    state.pop("backup_reason", None)
    state.pop("backup_activated_on", None)
    state["displaced_account_id"] = None
    state["displaced_slot_month"] = None

    schedule.clear()
    annual_calendar: list[dict[str, Any]] = []
    first_slot_assessment: dict[str, Any] | None = None
    second_slot_assessment: dict[str, Any] | None = None
    first_slot_blockers: dict[str, int] = {}
    second_slot_blockers: dict[str, int] = {}

    reservations = sync_cycle_reservations(state, today, target_points)
    reserved_by_month: dict[str, dict[str, Any]] = {
        str(res["month"]): res
        for res in reservations.values()
        if isinstance(res, dict) and res.get("month")
    }

    # Pre-consume unredeemed reservations whose months have already rolled past first_slot_key
    # so they remain permanently unavailable until a verified redemption closes them.
    pre_consumed_cycle_keys: set[str] = {
        str(cid)
        for cid, res in reservations.items()
        if res.get("redeemed") is not True and str(res.get("month") or "") < first_slot_key
    }

    month_specs: list[dict[str, Any]] = []
    for month_offset in range(12):
        month = add_months(first_slot_month, month_offset)
        month_key = month.strftime("%Y-%m")
        window_end = month + timedelta(days=TARGET_WINDOW_DAYS - 1)
        current_target_day = date(month.year, month.month, TARGET_AIM_DAY)
        steady_required_rate = minimum_weekly_rate_for_account_cycle(
            target_points, current_target_day, PRIMARY_ACCOUNT_COUNT
        )
        assessments_for_month: dict[int, dict[str, Any]] = {}
        eligible_candidates: dict[int, dict[str, Any]] = {}
        res_rec = reserved_by_month.get(month_key)
        res_ev = (res_rec.get("ledger_evidence") or {}) if isinstance(res_rec, dict) else {}
        res_vbal_raw = res_ev.get("verified_balance")
        is_res_certified = isinstance(res_rec, dict) and res_rec.get("certified") is True
        is_res_immediate = (
            isinstance(res_rec, dict)
            and res_rec.get("certified") is False
            and res_rec.get("immediate_readiness_allocation") is True
        )
        res_ready_dt = (
            _parse_iso_ready_date_in_window(
                res_ev.get("ready_date"),
                month_key,
                max(today, window_end),
            )
            if (is_res_certified or is_res_immediate)
            else None
        )
        res_acct_obj = (
            (state.get("accounts") or {}).get(str(res_rec.get("account_id")), {})
            if isinstance(res_rec, dict) and isinstance(state.get("accounts"), dict)
            else {}
        )
        res_bal_policy = (
            mi_points_ledger.evaluate_wallet_limit_policy(
                res_acct_obj, observed_balance=res_vbal_raw, as_of=res_ready_dt or today
            )
            if res_vbal_raw is not None
            else {"policy_valid": True}
        )
        res_live_policy = (
            mi_points_ledger.evaluate_wallet_limit_policy(res_acct_obj, as_of=today)
            if isinstance(res_rec, dict)
            and res_rec.get("redeemed") is not True
            and isinstance(res_acct_obj, dict)
            and type(res_acct_obj.get("last_known_points")) is int
            else {"policy_valid": True}
        )
        res_vbal_valid = (
            (res_vbal_raw is None or (type(res_vbal_raw) is int and res_vbal_raw >= 0))
            and bool(res_bal_policy.get("policy_valid"))
            and bool(res_live_policy.get("policy_valid"))
        )
        blocked_reservation: dict[str, Any] | None = None
        if res_rec is not None and is_res_immediate and res_ready_dt is not None:
            if res_rec.get("redeemed") is True:
                if not res_vbal_valid:
                    res_ready_dt = None
            else:
                pre_check = validate_slot_allocation_before_redemption(
                    state, month_key, today, target_points=target_points
                )
                if pre_check["allowed"]:
                    res_rec.pop("pre_redemption_blocked", None)
                    res_rec.pop("pre_redemption_blockers", None)
                    res_rec.pop("pre_redemption_checked_on", None)
                else:
                    res_rec["pre_redemption_blocked"] = True
                    res_rec["pre_redemption_blockers"] = list(pre_check["blockers"])
                    res_rec["pre_redemption_checked_on"] = today.isoformat()
                    blocked_reservation = pre_check
                    pre_consumed_cycle_keys.add(str(res_rec["cycle_id"]))
        elif not res_vbal_valid:
            res_ready_dt = None

        if res_rec is not None and blocked_reservation is not None:
            for account_id in ROTATION_ACCOUNT_IDS:
                assessments_for_month[account_id] = assess_account_readiness(
                    account_id,
                    state,
                    today,
                    target_points=target_points,
                    target_month=month,
                    ideal_points_per_week=fallback_points_per_week,
                )
        elif res_rec is not None and res_ready_dt is not None:
            res_aid = int(res_rec["account_id"])
            for account_id in ROTATION_ACCOUNT_IDS:
                assessments_for_month[account_id] = assess_account_readiness(
                    account_id,
                    state,
                    today,
                    target_points=target_points,
                    target_month=month,
                    ideal_points_per_week=fallback_points_per_week,
                )
            res_base = dict(assessments_for_month.get(res_aid, {}))
            ev = res_rec.get("ledger_evidence") or {}
            res_limit_m = mi_points_ledger.validate_wallet_limit_exception(
                res_acct_obj, as_of=res_ready_dt
            )["effective_wallet_limit"]
            verified_bal = ev.get("verified_balance")
            if is_res_immediate and res_rec.get("redeemed") is not True:
                live_bal = res_acct_obj.get("last_known_points") if isinstance(res_acct_obj, dict) else None
                if type(live_bal) is int and 0 <= live_bal <= res_limit_m:
                    verified_bal = live_bal
            if type(verified_bal) is not int or not (0 <= verified_bal <= res_limit_m):
                verified_bal = parse_points(res_base.get("projected_valid_balance"))
            if verified_bal is None or verified_bal < target_points or verified_bal > res_limit_m:
                raw_tbal = res_rec.get("target_balance")
                if res_rec.get("redeemed") and type(raw_tbal) is int and target_points <= raw_tbal <= res_limit_m:
                    verified_bal = raw_tbal
                else:
                    verified_bal = 0
            res_cycle_key = (
                f"acct:{res_aid}:completed:{month_key}"
                if res_rec.get("redeemed") is True
                else str(res_rec["cycle_id"])
            )
            if is_res_immediate:
                res_base.update({
                    "eligible_for_monthly_slot": False,
                    "certified_ready": False,
                    "immediate_current_month_allocation_eligible": True,
                    "immediate_readiness_allocation": True,
                    "immediate_readiness_state": "READY_NOW",
                    "immediate_ready_date": res_ready_dt.isoformat(),
                    "future_window_expiry_safe": False,
                    "has_verified_target_balance": verified_bal >= target_points,
                    "readiness_status": "READY_NOW",
                    "plan_status": "IMMEDIATE_READY_NOW",
                    "primary_blocker": "POINT_LOTS_UNRECONCILED",
                    "certification_blockers": ["POINT_LOTS_UNRECONCILED"],
                    "certified_ready_date": None,
                    "projected_valid_balance": verified_bal,
                    "points_needed": max(0, int(target_points) - verified_bal),
                    "cycle_key": res_cycle_key,
                    "cycle_number": int(res_rec.get("cycle_number") or 0),
                    "completed_allocation": bool(res_rec.get("redeemed")),
                    "reserved_allocation": True,
                })
            else:
                res_base.update({
                    "eligible_for_monthly_slot": True,
                    "certified_ready": True,
                    "has_verified_target_balance": verified_bal >= target_points,
                    "readiness_status": "VERIFIED_BALANCE_READY" if verified_bal >= target_points else "CERTIFIED_ON_TRACK",
                    "plan_status": "FEASIBLE",
                    "primary_blocker": None,
                    "certification_blockers": [],
                    "certified_ready_date": res_ready_dt.isoformat(),
                    "projected_valid_balance": verified_bal,
                    "points_needed": max(0, int(target_points) - verified_bal),
                    "cycle_key": res_cycle_key,
                    "cycle_number": int(res_rec.get("cycle_number") or 0),
                    "completed_allocation": bool(res_rec.get("redeemed") or res_rec.get("status") == "COMPLETED"),
                    "reserved_allocation": True,
                    "expiry_projection": {
                        "verified": True,
                        "status": "VERIFIED_LOT_PROJECTION",
                        "projected_valid_points": verified_bal,
                        "projected_valid_points_at_window_end": verified_bal,
                        "points_expired_before_window": 0,
                        "points_expiring_during_window": 0,
                        "expiry_confidence": "EXACT_OWNER_RECONCILED",
                    },
                })
            assessments_for_month[res_aid] = res_base
            eligible_candidates[res_aid] = res_base
        else:
            for account_id in ROTATION_ACCOUNT_IDS:
                assessment = assess_account_readiness(
                    account_id,
                    state,
                    today,
                    target_points=target_points,
                    target_month=month,
                    ideal_points_per_week=fallback_points_per_week,
                )
                assessments_for_month[account_id] = assessment
                c_key = str(assessment.get("cycle_key") or f"acct:{account_id}:cycle:0")
                if c_key not in pre_consumed_cycle_keys:
                    if assessment["eligible_for_monthly_slot"] and assessment["certified_ready_date"]:
                        eligible_candidates[account_id] = assessment
                    elif (
                        month_offset == 0
                        and assessment.get("immediate_current_month_allocation_eligible")
                    ):
                        eligible_candidates[account_id] = assessment
        month_specs.append({
            "month_offset": month_offset,
            "month_date": month,
            "month": month_key,
            "target_points": target_points,
            "window_end": window_end,
            "target_day": current_target_day,
            "steady_required_rate": steady_required_rate,
            "assessments": assessments_for_month,
            "candidates": eligible_candidates,
            "blocked_reservation": blocked_reservation,
        })

    fleet_plan = practical_reasoning.choose_best_monthly_fleet_plan(month_specs)
    chosen_assignments = fleet_plan.get("chosen_assignments", [])
    chosen_cycle_keys = fleet_plan.get("chosen_cycle_keys", [])
    slot_comparisons = fleet_plan.get("slot_comparisons", [])
    monthly_allocations: list[dict[str, Any]] = []
    consumed_cycle_keys_so_far: set[str] = set(pre_consumed_cycle_keys)

    # Persist Month 0 (current active slot month) certified allocation into cycle_reservations
    # cleanly and idempotently so advancing months never loses an active unredeemed cycle.
    if month_specs and chosen_assignments:
        m0_spec = month_specs[0]
        m0_winner = chosen_assignments[0]
        m0_key = chosen_cycle_keys[0] if chosen_cycle_keys else None
        if (
            m0_winner is not None
            and m0_winner in m0_spec["candidates"]
            and m0_key
            and not str(m0_key).startswith(f"acct:{m0_winner}:completed:")
        ):
            m0_ass = m0_spec["candidates"][m0_winner]
            existing_res = reservations.get(str(m0_key))
            m0_obs_bal = m0_ass.get("observed_balance")
            acct_m0 = state.get("accounts", {}).get(str(m0_winner), {})
            m0_policy = mi_points_ledger.evaluate_wallet_limit_policy(
                acct_m0, observed_balance=m0_obs_bal, as_of=today
            )
            m0_is_certified = bool(m0_ass.get("certified_ready"))
            m0_is_immediate = (
                not m0_is_certified
                and bool(m0_ass.get("immediate_current_month_allocation_eligible"))
            )
            if (
                existing_res is None
                and type(m0_obs_bal) is int
                and (m0_is_certified or m0_is_immediate)
                and m0_policy["policy_valid"]
            ):
                rdm_m0 = mi_points_ledger.latest_redemption_summary(acct_m0, today=today)
                rdms_m0 = [
                    item
                    for item in (rdm_m0.get("verified_redemptions", []) if isinstance(rdm_m0, dict) else [])
                    if isinstance(item, dict)
                    and int(item.get("net_redeemed_points", item.get("redeemed_points", 0)) or 0) > 0
                    and type(item.get("balance_before")) is int
                    and item["balance_before"] >= target_points
                ]
                cnum_m0 = int(m0_ass.get("cycle_number") or 0)
                prev_res_m0 = reservations.get(f"acct:{m0_winner}:cycle:{cnum_m0 - 1}") if cnum_m0 > 0 else None
                if (
                    isinstance(prev_res_m0, dict)
                    and prev_res_m0.get("redeemed") is True
                    and type(prev_res_m0.get("post_redemption_balance")) is int
                ):
                    start_bal_m0 = int(prev_res_m0["post_redemption_balance"])
                    source_rdm_id = prev_res_m0.get("closed_by_redemption_id")
                elif cnum_m0 > 0 and cnum_m0 - 1 < len(rdms_m0):
                    prev_eff = rdms_m0[cnum_m0 - 1].get("effective_post_redemption_balance", rdms_m0[cnum_m0 - 1].get("balance_after"))
                    if type(prev_eff) is int and prev_eff >= 0:
                        start_bal_m0 = int(prev_eff)
                        source_rdm_id = rdms_m0[cnum_m0 - 1].get("transaction_id")
                    else:
                        start_bal_m0 = int(m0_obs_bal)
                        source_rdm_id = None
                else:
                    start_bal_m0 = int(m0_obs_bal)
                    source_rdm_id = None

                if m0_is_certified:
                    m0_res_status = "CERTIFIED_READY" if m0_ass.get("has_verified_target_balance") else "RESERVED"
                    m0_ledger_evidence = {
                        "ready_date": m0_ass.get("certified_ready_date"),
                        "verified_balance": int(m0_obs_bal),
                        "projected_valid_balance": int(m0_ass.get("projected_valid_balance") or 0),
                        "annual_ledger_status": m0_ass.get("annual_ledger_status"),
                        "source_redemption_tx_id": source_rdm_id,
                    }
                    m0_res_record = {
                        "cycle_id": str(m0_key),
                        "cycle_number": cnum_m0,
                        "account_id": int(m0_winner),
                        "label": account_display_name(int(m0_winner)),
                        "month": m0_spec["month"],
                        "year": m0_spec["month_date"].year,
                        "month_number": m0_spec["month_date"].month,
                        "cycle_starting_balance": start_bal_m0,
                        "target_balance": int(target_points),
                        "points_required": max(0, int(target_points) - start_bal_m0),
                        "status": m0_res_status,
                        "provisional": False,
                        "certified": True,
                        "ledger_evidence": m0_ledger_evidence,
                        "redeemed": False,
                        "closed_by_redemption_id": None,
                        "closed_on": None,
                        "post_redemption_balance": None,
                        "reserved_on": today.isoformat(),
                    }
                else:
                    raw_obs_ts = (
                        acct_m0.get("points_updated_utc")
                        or m0_ass.get("ready_now_observed_at")
                        or m0_ass.get("balance_observed_at")
                    )
                    m0_ledger_evidence = {
                        "ready_date": today.isoformat(),
                        "ready_at": str(raw_obs_ts) if isinstance(raw_obs_ts, str) and "T" in raw_obs_ts else None,
                        "verified_balance": int(m0_obs_bal),
                        "projected_valid_balance": int(m0_ass.get("projected_valid_balance") or 0),
                        "annual_ledger_status": m0_ass.get("annual_ledger_status"),
                        "evidence_source": m0_ass.get("balance_observed_source") or "xiaomi_points_center_observation",
                        "source": "immediate_ready_now_current_month_observation",
                        "source_redemption_tx_id": source_rdm_id,
                    }
                    m0_res_record = {
                        "cycle_id": str(m0_key),
                        "cycle_number": cnum_m0,
                        "account_id": int(m0_winner),
                        "label": account_display_name(int(m0_winner)),
                        "month": m0_spec["month"],
                        "year": m0_spec["month_date"].year,
                        "month_number": m0_spec["month_date"].month,
                        "cycle_starting_balance": start_bal_m0,
                        "target_balance": int(target_points),
                        "points_required": max(0, int(target_points) - start_bal_m0),
                        "status": "IMMEDIATE_READY_NOW",
                        "provisional": False,
                        "certified": False,
                        "immediate_readiness_allocation": True,
                        "future_window_expiry_safe": False,
                        "ledger_evidence": m0_ledger_evidence,
                        "redeemed": False,
                        "closed_by_redemption_id": None,
                        "closed_on": None,
                        "post_redemption_balance": None,
                        "reserved_on": today.isoformat(),
                    }
                reservations[str(m0_key)] = m0_res_record

    for month_offset, spec in enumerate(month_specs):
        month = spec["month_date"]
        month_key = spec["month"]
        window_end = spec["window_end"]
        current_target_day = spec["target_day"]
        steady_required_rate = spec["steady_required_rate"]
        assessments_for_month = spec["assessments"]
        eligible_candidates = spec["candidates"]

        month_blocker_counts: dict[str, int] = {}
        theoretical_candidates: list[tuple[date, int, dict[str, Any]]] = []
        for account_id in ROTATION_ACCOUNT_IDS:
            assessment = assessments_for_month[account_id]
            c_key = str(assessment.get("cycle_key") or f"acct:{account_id}:cycle:0")
            if c_key in consumed_cycle_keys_so_far:
                continue
            if not (assessment["eligible_for_monthly_slot"] and assessment["certified_ready_date"]):
                blocker_code = str(assessment.get("primary_blocker") or "NOT_CERTIFIABLE")
                month_blocker_counts[blocker_code] = month_blocker_counts.get(blocker_code, 0) + 1
                if assessment["operational_for_daily_claims"]:
                    ideal_dt = date.fromisoformat(
                        assessment["theoretical_forecast"]["ideal_ready_date"]
                    )
                    if ideal_dt <= window_end:
                        theoretical_candidates.append((ideal_dt, account_id, assessment))

        winner_id = (
            chosen_assignments[month_offset]
            if month_offset < len(chosen_assignments)
            else None
        )
        winner_cycle_key = (
            chosen_cycle_keys[month_offset]
            if month_offset < len(chosen_cycle_keys)
            else None
        )
        slot_comp = (
            slot_comparisons[month_offset]
            if month_offset < len(slot_comparisons)
            else {}
        )
        if winner_id is not None and winner_id in eligible_candidates:
            winner = eligible_candidates[winner_id]
            winner_certified = bool(winner.get("eligible_for_monthly_slot") and winner.get("certified", True))
            winner_immediate = bool(
                not winner_certified
                and winner.get("immediate_current_month_allocation_eligible")
            )
            winner_ready_str = (
                winner["certified_ready_date"]
                if winner_certified
                else (winner.get("immediate_ready_date") or current_target_day.isoformat())
            )
            if winner_cycle_key:
                consumed_cycle_keys_so_far.add(str(winner_cycle_key))
            existing_plan = schedule.get(str(winner_id))
            if not isinstance(existing_plan, dict):
                schedule[str(winner_id)] = {
                    "target_ready_month": month_key,
                    "target_ready_date": str(winner_ready_str or current_target_day.isoformat()),
                    "target_window_start": month.isoformat(),
                    "target_window_end": window_end.isoformat(),
                    "assigned_months": [month_key],
                }
            else:
                assigned = existing_plan.setdefault("assigned_months", [existing_plan.get("target_ready_month")])
                if month_key not in assigned:
                    assigned.append(month_key)
            monthly_allocations.append({
                "month": month_key,
                "account_id": winner_id,
                "label": account_display_name(winner_id),
                "cycle_key": winner_cycle_key,
                "cycle_number": winner.get("cycle_number", 0),
                "completed": bool(winner.get("completed_allocation")),
                "plan_status": "FEASIBLE" if winner_certified else "IMMEDIATE_READY_NOW",
                "certifiable": winner_certified,
                "immediate_readiness_allocation": winner_immediate,
                "future_window_expiry_safe": (
                    bool(winner.get("future_window_expiry_safe")) if winner_certified else False
                ),
            })
            account_state = state.get("accounts", {}).get(str(winner_id), {})
            probation = account_claim_probation_progress(state, winner_id, today)
            exp_proj = winner["expiry_projection"]
            redemption = winner["redemption_summary"]
            pace_start = (
                _state_date(redemption["redeemed_on"])
                if redemption and _state_date(redemption.get("redeemed_on"))
                else _state_date(account_state.get("claim_started_on")) or today
            )
            slot_required_rate = required_weekly_rate_for_window(
                winner["projected_valid_balance"], target_points, pace_start, window_end
            )
            entry = {
                "month": month_key,
                "account_id": winner_id,
                "label": account_display_name(winner_id),
                "target_day": current_target_day.isoformat(),
                "window_start": month.isoformat(),
                "window_end": window_end.isoformat(),
                "pace_start_date": pace_start.isoformat(),
                "estimated_ready_date": winner["certified_ready_date"] if winner_certified else None,
                "immediate_ready_date": winner.get("immediate_ready_date") if winner_immediate else None,
                "projected_balance_at_window_start": exp_proj.get("projected_valid_points"),
                "projected_balance_at_window_end": exp_proj.get("projected_valid_points_at_window_end"),
                "points_expiring_before_window": exp_proj.get("points_expired_before_window"),
                "points_expiring_during_window": exp_proj.get("points_expiring_during_window"),
                "expiry_confidence": exp_proj.get("expiry_confidence"),
                "expiry_projection_status": exp_proj.get("status"),
                "expiry_projection_confidence": exp_proj.get("expiry_confidence"),
                "planning_rate_points_per_week": winner["observed_weekly_rate_points"],
                "measured_weekly_rate_points": winner["observed_weekly_rate_points"],
                "required_weekly_rate_points": slot_required_rate,
                "steady_state_required_weekly_rate_points": steady_required_rate,
                "slot_status": "ON_TRACK" if winner_certified else "IMMEDIATE_READY_NOW",
                "plan_status": "FEASIBLE" if winner_certified else "IMMEDIATE_READY_NOW",
                "readiness_status": winner["readiness_status"] if winner_certified else "READY_NOW",
                "certifiable": winner_certified,
                "immediate_readiness_allocation": winner_immediate,
                "future_window_expiry_safe": (
                    bool(winner.get("future_window_expiry_safe")) if winner_certified else False
                ),
                "operational_for_daily_claims": winner["operational_for_daily_claims"],
                "eligible_for_monthly_slot": winner_certified,
                "has_verified_target_balance": winner["has_verified_target_balance"],
                "primary_blocker": None if winner_certified else winner.get("primary_blocker"),
                "theoretical_forecast": winner["theoretical_forecast"],
                "redemption_summary": redemption,
                "annual_ledger_status": winner["annual_ledger_status"],
                "annual_points_remaining": winner["annual_points_remaining"],
                "observed_wallet_balance": winner["observed_balance"],
                "successful_claim_days": probation["successful_days"],
                "probation_complete": probation["complete"],
                "probation_required_for_activation": CLAIM_PROBATION_REQUIRED_FOR_ACTIVATION,
                "alternative_comparison": slot_comp,
            }
            annual_calendar.append(entry)
            if month_offset == 0:
                first_slot_assessment = winner
                first_slot_blockers = month_blocker_counts
            elif month_offset == 1:
                second_slot_assessment = winner
                second_slot_blockers = month_blocker_counts
        else:
            blocked_res = spec.get("blocked_reservation")
            if isinstance(blocked_res, dict):
                primary_blocker = str(blocked_res.get("primary_blocker") or "PRE_REDEMPTION_REVALIDATION_FAILED")
                for b_code in blocked_res.get("blockers") or []:
                    month_blocker_counts[str(b_code)] = month_blocker_counts.get(str(b_code), 0) + 1
                slot_plan_status = "PRE_REDEMPTION_BLOCKED"
                slot_status_str = "PRE_REDEMPTION_BLOCKED"
                slot_label_str = f"BLOCKED_A{blocked_res.get('account_id')}"
            else:
                primary_blocker = (
                    sorted(month_blocker_counts.items(), key=lambda item: (-item[1], item[0]))[0][0]
                    if month_blocker_counts else "NO_ELIGIBLE_ACCOUNT"
                )
                unused_assessments = [
                    assessments_for_month[aid]
                    for aid in ROTATION_ACCOUNT_IDS
                    if str(assessments_for_month[aid].get("cycle_key") or f"acct:{aid}:cycle:0")
                    not in consumed_cycle_keys_so_far
                ]
                if unused_assessments and all(
                    ass.get("plan_status") == "FORECAST_UNAVAILABLE" for ass in unused_assessments
                ):
                    slot_plan_status = "FORECAST_UNAVAILABLE"
                elif unused_assessments and all(
                    ass.get("plan_status") in {"NOT_FEASIBLE", "FORECAST_UNAVAILABLE"}
                    for ass in unused_assessments
                ):
                    slot_plan_status = "NOT_FEASIBLE"
                else:
                    slot_plan_status = "NOT_CERTIFIABLE"
                slot_status_str = "NOT_CERTIFIABLE"
                slot_label_str = "NOT_CERTIFIABLE"
            theoretical_ideal = None
            if theoretical_candidates:
                theoretical_candidates.sort(key=lambda item: (item[0], item[1]))
                ideal_dt, ideal_id, ideal_assessment = theoretical_candidates[0]
                theoretical_ideal = {
                    "is_theoretical_only": True,
                    "candidate_account_id": ideal_id,
                    "candidate_label": account_display_name(ideal_id),
                    "ideal_ready_date": ideal_dt.isoformat(),
                    "ideal_rate_points_per_week": fallback_points_per_week,
                    "note": "Ideal theoretical scenario only; slot is NOT certifiable.",
                }
            entry = {
                "month": month_key,
                "account_id": None,
                "reserved_account_id": blocked_res.get("account_id") if isinstance(blocked_res, dict) else None,
                "label": slot_label_str,
                "target_day": current_target_day.isoformat(),
                "window_start": month.isoformat(),
                "window_end": window_end.isoformat(),
                "pace_start_date": None,
                "estimated_ready_date": None,
                "projected_balance_at_window_start": None,
                "projected_balance_at_window_end": None,
                "points_expiring_before_window": None,
                "points_expiring_during_window": None,
                "expiry_confidence": None,
                "planning_rate_points_per_week": None,
                "measured_weekly_rate_points": None,
                "required_weekly_rate_points": None,
                "steady_state_required_weekly_rate_points": steady_required_rate,
                "slot_status": slot_status_str,
                "plan_status": slot_plan_status,
                "readiness_status": slot_status_str,
                "certifiable": False,
                "future_window_expiry_safe": False,
                "pre_redemption_blocked": isinstance(blocked_res, dict),
                "pre_redemption_validation": blocked_res if isinstance(blocked_res, dict) else None,
                "operational_for_daily_claims": False,
                "eligible_for_monthly_slot": False,
                "has_verified_target_balance": False,
                "primary_blocker": primary_blocker,
                "blocker_counts": dict(month_blocker_counts),
                "theoretical_forecast": theoretical_ideal,
                "successful_claim_days": 0,
                "probation_complete": False,
                "probation_required_for_activation": CLAIM_PROBATION_REQUIRED_FOR_ACTIVATION,
                "alternative_comparison": slot_comp,
            }
            monthly_allocations.append({
                "month": month_key,
                "account_id": None,
                "reserved_account_id": blocked_res.get("account_id") if isinstance(blocked_res, dict) else None,
                "label": None,
                "cycle_key": None,
                "cycle_number": None,
                "completed": False,
                "plan_status": slot_plan_status,
                "certifiable": False,
                "pre_redemption_blocked": isinstance(blocked_res, dict),
            })
            annual_calendar.append(entry)
            if month_offset == 0:
                first_slot_blockers = month_blocker_counts
            elif month_offset == 1:
                second_slot_blockers = month_blocker_counts

    configured_active_count = sum(
        1 for account_id in ROTATION_ACCOUNT_IDS
        if account_is_rotation_eligible(account_id, state)
    )
    verified_session_accounts_count = sum(
        1 for account_id in ROTATION_ACCOUNT_IDS
        if account_session_verification_status(account_id, state)[0]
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
    verified_balance_accounts_count = sum(
        1 for account_id in ROTATION_ACCOUNT_IDS
        if assess_account_readiness(
            account_id, state, today, target_points=target_points,
            target_month=first_slot_month, ideal_points_per_week=fallback_points_per_week,
        )["has_verified_target_balance"]
    )
    eligible_for_current_slot_count = sum(
        1 for account_id in ROTATION_ACCOUNT_IDS
        if account_can_fill_monthly_slot(
            account_id, state, today, first_slot_month, target_points
        )
    )

    slot0 = annual_calendar[0]
    slot1 = annual_calendar[1]
    next_slot_month = add_months(first_slot_month, 1)
    next_target_day = date(next_slot_month.year, next_slot_month.month, TARGET_AIM_DAY)
    next_required_rate = minimum_weekly_rate_for_account_cycle(
        target_points, next_target_day, len(ROTATION_ACCOUNT_IDS)
    )
    required_rate = minimum_weekly_rate_for_rotation(
        target_points, len(ROTATION_ACCOUNT_IDS)
    )
    configuration_status = (
        f"CONFIGURED_{configured_active_count}_OF_{len(ROTATION_ACCOUNT_IDS)}"
    )

    slot0_available = bool(slot0.get("certifiable"))
    slot0_immediate = bool(slot0.get("immediate_readiness_allocation"))
    slot0_blocker = slot0.get("primary_blocker") if not slot0_available else None
    slot0_reason = None
    if slot0_immediate and slot0.get("account_id") is not None:
        slot0_reason = (
            f"A{slot0['account_id']} holds immediate current-month ({first_slot_key}) READY_NOW "
            f"allocation (5,000+ observed in days 1-{TARGET_WINDOW_DAYS}); historical point lots "
            "remain uncertified (future_window_expiry_safe=False)."
        )
    elif not slot0_available:
        blocker_summary = ", ".join(
            f"{name}={count}"
            for name, count in sorted(
                first_slot_blockers.items(), key=lambda item: (-item[1], item[0])
            )
        )
        slot0_reason = (
            "No primary account passed the verified wallet, recorded redemption, "
            "expiry, observed-rate, and annual-ledger certification checks for "
            f"{first_slot_key}. Blockers across {len(ROTATION_ACCOUNT_IDS)} accounts: "
            f"{blocker_summary}."
        )

    slot1_available = bool(slot1.get("certifiable"))
    next_measured_rate = (
        second_slot_assessment["observed_weekly_rate_points"]
        if second_slot_assessment is not None else None
    )
    next_plan = {
        "month": next_slot_month.strftime("%Y-%m"),
        "account_id": slot1.get("account_id"),
        "label": slot1.get("label"),
        "estimated_ready_date": slot1.get("estimated_ready_date"),
        "readiness_status": slot1.get("readiness_status"),
        "planning_rate_points_per_week": (
            next_measured_rate if next_measured_rate is not None else None
        ),
        "measured_weekly_rate_points": next_measured_rate,
        "minimum_required_weekly_rate_points": next_required_rate,
        "average_steady_state_required_weekly_rate_points": required_rate,
        "capacity_status": (
            "UNVERIFIED" if next_measured_rate is None
            else "MEASURED_PASS" if next_measured_rate >= next_required_rate
            else "BELOW_BREAK_EVEN"
        ),
        "selected_from_enabled_account": slot1_available,
        "annual_ledger_status": (
            second_slot_assessment["annual_ledger_status"]
            if second_slot_assessment is not None
            else slot1.get("primary_blocker")
        ),
        "annual_points_remaining": (
            second_slot_assessment["annual_points_remaining"]
            if second_slot_assessment is not None else None
        ),
        "policy_ready_for_target_year": slot1_available,
        "next_slot_blocker_status": slot1.get("primary_blocker"),
        "next_slot_blocker_counts": second_slot_blockers,
        "theoretical_ideal_candidate": slot1.get("theoretical_forecast"),
        "recalculated_on": today.isoformat(),
        "current_slot_account_id": slot0.get("account_id"),
        "current_slot_month": first_slot_key,
        "current_slot_available": slot0_available,
        "current_slot_immediate_ready": slot0_immediate,
        "current_slot_blocker_status": slot0_blocker,
        "replacement_blocker_counts": first_slot_blockers,
        "current_slot_policy_ready": slot0_available,
        "current_slot_annual_ledger_status": (
            first_slot_assessment["annual_ledger_status"]
            if first_slot_assessment is not None else slot0_blocker
        ),
        "current_slot_expiry_projection_status": (
            first_slot_assessment["expiry_projection"].get("status")
            if first_slot_assessment is not None else slot0_blocker
        ),
        "slot_replacement_reason": slot0_reason,
        "rotation_size": len(ROTATION_ACCOUNT_IDS),
        "required_weekly_rate_points": next_required_rate,
        "healthy_assigned_accounts": eligible_for_current_slot_count,
        "ready_for_monthly_slot_accounts": eligible_for_current_slot_count,
        "operational_accounts_count": verified_session_accounts_count,
        "verified_session_accounts_count": verified_session_accounts_count,
        "verified_balance_accounts_count": verified_balance_accounts_count,
        "eligible_for_current_slot_count": eligible_for_current_slot_count,
        "configured_active_accounts": configured_active_count,
        "probation_complete_accounts": probation_complete_count,
        "claim_probation_required_for_activation": CLAIM_PROBATION_REQUIRED_FOR_ACTIVATION,
        "annual_ledger_approved_accounts": ledger_approved_count,
        "required_accounts": len(ROTATION_ACCOUNT_IDS),
        "configuration_status": configuration_status,
        "fleet_plan_rationale": fleet_plan.get("fleet_plan_rationale"),
        "filled_certified_slots": sum(
            1 for item in monthly_allocations if item.get("certifiable")
        ),
        "filled_immediate_slots": sum(
            1 for item in monthly_allocations if item.get("immediate_readiness_allocation")
        ),
        "greedy_baseline_filled_slots": fleet_plan.get("greedy_baseline_filled_slots"),
        "slot_comparisons": slot_comparisons[:3],
    }
    state["calendar_version"] = 6
    state["annual_calendar"] = annual_calendar
    state["monthly_allocations"] = monthly_allocations
    state["next_month_candidate"] = next_plan
    state["fleet_plan_comparison"] = {
        "rationale": fleet_plan.get("fleet_plan_rationale"),
        "filled_slots": fleet_plan.get("filled_slots"),
        "greedy_baseline_filled_slots": fleet_plan.get("greedy_baseline_filled_slots"),
        "cumulative_expiry_loss_points": fleet_plan.get("cumulative_expiry_loss_points"),
        "allocation_counts_by_account": fleet_plan.get("allocation_counts_by_account", {}),
        "reused_account_ids": fleet_plan.get("reused_account_ids", []),
        "slot_comparisons": slot_comparisons,
    }
    forecast_bundle = refresh_first_to_5000_forecast(
        state, today, target_points, fallback_points_per_week
    )
    ready_now_ids = [
        int(item["account_id"])
        for item in forecast_bundle.get("accounts_ranked", [])
        if isinstance(item, dict)
        and item.get("immediate_readiness_state") == "READY_NOW"
        and type(item.get("account_id")) is int
    ]
    next_plan["ready_now_account_ids"] = sorted(ready_now_ids)
    next_plan["ready_now_accounts_count"] = len(ready_now_ids)
    next_plan["first_to_5000_summary"] = [
        {
            "rank": item.get("forecast_rank"),
            "account_id": item.get("account_id"),
            "label": item.get("label"),
            "plan_status": item.get("plan_status"),
            "readiness_state": item.get("readiness_state"),
            "immediate_readiness_state": item.get("immediate_readiness_state"),
            "future_window_expiry_safe": item.get("future_window_expiry_safe"),
            "mathematical_ready_date": item.get("mathematical_ready_date"),
            "expiry_safe_ready_date": item.get("expiry_safe_ready_date"),
            "certified_ready_date": item.get("certified_ready_date"),
            "is_tied": item.get("is_tied"),
        }
        for item in forecast_bundle.get("accounts_ranked", [])
    ]
    state["calendar_last_recalculated_on"] = today.isoformat()
    return next_plan


def monthly_setup_reminder(state: dict[str, Any], today: date) -> tuple[int, str] | None:
    """Remind on days 20-26 if any primary account still lacks a session secret."""
    if not 20 <= today.day <= 26:
        return None

    month_key = today.strftime("%Y-%m")
    reminders = state.get("monthly_reminders", {})
    if reminders.get(month_key):
        return None

    schedule = state.get("account_schedule", {})
    upcoming_month_end = add_months(date(today.year, today.month, 1), 2) - timedelta(days=1)
    scheduled_missing: list[int] = []
    unconfigured_missing: list[int] = []
    for account_id in ROTATION_ACCOUNT_IDS:
        secret, _ = account_configuration(account_id)
        if secret:
            continue
        unconfigured_missing.append(account_id)
        plan = schedule.get(str(account_id), {})
        planned = plan.get("planned_activation_date")
        if planned:
            try:
                planned_date = date.fromisoformat(str(planned)[:10])
                if planned_date <= upcoming_month_end:
                    scheduled_missing.append(account_id)
            except ValueError:
                pass

    eligible_missing = scheduled_missing or unconfigured_missing
    if not eligible_missing:
        return None

    next_id = eligible_missing[0]
    plan = schedule.get(str(next_id), {})
    slot_phrase = ""
    if plan.get("target_ready_date") and plan.get("target_ready_month"):
        target_date = date.fromisoformat(plan["target_ready_date"])
        target_month = date.fromisoformat(f"{plan['target_ready_month']}-01")
        slot_phrase = (
            f"Current projected slot target: 5,000 points by {target_date.isoformat()}, "
            f"with the readiness window {target_month.strftime('%B %Y')} days 1-14. "
        )
    message = (
        f"Xiaomi monthly account setup reminder ({today.strftime('%B %Y')}): prepare {account_display_name(next_id)} (A{next_id}). "
        f"Add its session as GitHub secret MI_STORAGE_STATE_ACCOUNT{next_id}_B64 "
        f"so the manager can complete the first read-only session diagnostic. "
        f"{slot_phrase}"
        f"All nine primary accounts are enabled by default when their session secret is present; set ENABLE_DAILY_CLAIM_ACCOUNT{next_id}=false to pause one. "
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
            title = ""
            action = ""

        if title:
            issues.append({
                "account_id": account_id,
                "label": account_display_name(account_id),
                "title": title,
                "action": action,
                "fingerprint": f"{result_name}|{title}",
            })

        # Retain independent wallet-reconciliation / balance-read alerts even when
        # Xiaomi confirms today's check-in is already complete (ALREADY_CLAIMED_NO_ACTION).
        snapshot_gate = str(record.get("balance_snapshot_gate") or "")
        if snapshot_gate in {
            "BALANCE_SNAPSHOT_MISMATCH_REQUIRES_RECONCILIATION",
            "BALANCE_EXPECTATION_UNAVAILABLE_HOLD",
            "BALANCE_SNAPSHOT_CHANGED_BEFORE_CLICK_HOLD",
        } and result_name != snapshot_gate:
            issues.append({
                "account_id": account_id,
                "label": account_display_name(account_id),
                "title": "Live wallet differs from the reconciled balance snapshot",
                "action": (
                    "No claim click was sent. The manager has recorded the latest visible "
                    "wallet balance, but the point-lot/annual ledger is held until you "
                    "reconcile Xiaomi's actual credit, redemption and expiry history."
                ),
                "fingerprint": f"{snapshot_gate}|Live wallet differs from the reconciled balance snapshot",
            })
        elif snapshot_gate == "BALANCE_UNAVAILABLE_HOLD" and result_name != "BALANCE_UNAVAILABLE_HOLD":
            issues.append({
                "account_id": account_id,
                "label": account_display_name(account_id),
                "title": "Live wallet balance could not be verified",
                "action": (
                    "No claim click was sent. Xiaomi confirmed today's daily status, but "
                    "the live wallet balance could not be read reliably; review the diagnostic log."
                ),
                "fingerprint": "BALANCE_UNAVAILABLE_HOLD|Live wallet balance could not be verified",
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

    for account_id in ROTATION_ACCOUNT_IDS:
        account_state = accounts.get(str(account_id), {})
        if not isinstance(account_state, dict):
            continue
        raw_bal = account_state.get("last_known_points")
        if (
            type(raw_bal) is int
            and raw_bal > mi_points_ledger.PUBLISHED_WALLET_BALANCE_LIMIT
        ):
            bal_policy = mi_points_ledger.evaluate_wallet_limit_policy(
                account_state, observed_balance=raw_bal
            )
            if not bal_policy["policy_valid"]:
                issues.append({
                    "account_id": account_id,
                    "label": account_display_name(account_id),
                    "title": "Wallet balance exceeds Xiaomi's 5,000-point limit",
                    "action": (
                        f"Observed balance {raw_bal:,} exceeds Xiaomi's published 5,000-point "
                        "wallet limit without explicit verified exception evidence. Point-lot "
                        "certification, monthly readiness, cycle reservations, and certified "
                        "forecasts remain blocked until Xiaomi records clarify this discrepancy."
                    ),
                    "fingerprint": f"BALANCE_ABOVE_PUBLISHED_WALLET_LIMIT|{raw_bal}",
                })

    # Owner-verified rule: redeeming Mi Points reopens same-calendar-year earning
    # eligibility up to the remaining space below the 5,000-point wallet cap.
    # Evaluate fleet capacity under redemption-reopened cycles rather than a
    # permanently non-reopenable 5,000-point calendar-year ceiling.
    policy_capacity = adaptive_planner.validate_fresh_monthly_target_capacity(
        monthly_target=5000,
        fresh_targets_per_year=12,
        account_count=len(ROTATION_ACCOUNT_IDS),
        annual_cap_per_account=5000,
        wallet_cap_per_account=5000,
        redemption_reopens_capacity=True,
    )
    if not policy_capacity["mathematically_feasible"]:
        issues.append({
            "account_id": 0,
            "label": "FLEET",
            "title": "Fresh monthly 5,000-point cycles exceed sustainable fleet capacity",
            "action": (
                f"Twelve fresh monthly targets require {policy_capacity['annual_required_points']:,} "
                f"points/year. Under redemption-reopened cycles across {len(ROTATION_ACCOUNT_IDS)} "
                f"separately eligible accounts (5,000-point wallet cap per cycle), maximum annual "
                f"pace capacity is {policy_capacity['annual_cap_ceiling_points']:,} points, a "
                f"shortfall of {policy_capacity['shortfall_points']:,} points "
                f"({policy_capacity['shortfall_cycles']} cycles). Each account remains independently "
                "operated and requires verified redemptions to reopen wallet capacity."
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


def _format_human_date(day: date) -> str:
    """Format a date cleanly as 'D Month YYYY' across Windows and Linux."""
    return f"{day.day} {day.strftime('%B')} {day.year}"


def _sanitize_telegram_text(value: Any, *, max_len: int = 80) -> str:
    """Strip control characters/newlines and clip dynamic Telegram text safely."""
    raw = re.sub(r"[\r\n\t\x00-\x1f\x7f]+", " ", str(value or "")).strip()
    return raw[:max_len]


def account_weekly_pace_summary(
    account_state: dict[str, Any],
    today: date,
    *,
    target_points: int = 5000,
) -> dict[str, Any]:
    """Compute planned weekly pace (or >=5,000 maintenance mode) and verified earned points.

    Below ``target_points``, reads the active discrete weekly segment (10..170 MP)
    from ``account_state["adaptive_pacing"]["calendar"]``. At or above ``target_points``,
    explicitly identifies daily maintenance mode (modeled 170-point streak maintenance)
    rather than misleadingly reporting a zero-gap minimum tier of 10. Verified weekly
    earnings come strictly from ``mi_points_ledger.verified_weekly_earned_points`` inside
    ``[segment.start_date, min(segment.end_date, today)]``.
    """
    current_balance = parse_points(
        account_state.get("last_known_points") if isinstance(account_state, dict) else None
    )
    at_or_above_target = current_balance is not None and current_balance >= int(target_points)

    adaptive = account_state.get("adaptive_pacing") if isinstance(account_state, dict) else None
    calendar = adaptive.get("calendar") if isinstance(adaptive, dict) else None
    segment = (
        adaptive_planner.weekly_segment_for_date(calendar, today)
        if isinstance(calendar, dict)
        else None
    )

    seg_start = _state_date(segment.get("start_date")) if isinstance(segment, dict) else None
    seg_end = _state_date(segment.get("end_date")) if isinstance(segment, dict) else None
    verified_earned: int | None = None
    if seg_start is not None and seg_end is not None and seg_end >= seg_start:
        verified_earned = mi_points_ledger.verified_weekly_earned_points(
            account_state,
            start_date=seg_start,
            end_date=seg_end,
            today=today,
        )
    earned_text = str(verified_earned) if verified_earned is not None else "Unknown"

    if at_or_above_target:
        return {
            "mode": "maintenance",
            "maintenance_mode": True,
            "planned_weekly_points": adaptive_planner.MAX_WEEKLY_POINTS,
            "verified_weekly_earned": verified_earned,
            "segment_start": seg_start.isoformat() if seg_start else None,
            "segment_end": seg_end.isoformat() if seg_end else None,
            "week_text": f"Maintenance ({adaptive_planner.MAX_WEEKLY_POINTS} streak) / {earned_text} MP",
        }

    raw_tier = segment.get("tier") if isinstance(segment, dict) else None
    if (
        not isinstance(segment, dict)
        or seg_start is None
        or seg_end is None
        or seg_end < seg_start
        or type(raw_tier) is not int
        or raw_tier not in adaptive_planner.WEEKLY_POINT_TIERS
    ):
        return {
            "mode": "unknown",
            "maintenance_mode": False,
            "planned_weekly_points": None,
            "verified_weekly_earned": None,
            "segment_start": seg_start.isoformat() if seg_start else None,
            "segment_end": seg_end.isoformat() if seg_end else None,
            "week_text": "Unknown",
        }

    return {
        "mode": "accumulation",
        "maintenance_mode": False,
        "planned_weekly_points": raw_tier,
        "verified_weekly_earned": verified_earned,
        "segment_start": seg_start.isoformat(),
        "segment_end": seg_end.isoformat(),
        "week_text": f"{raw_tier} / {earned_text} MP",
    }


def adaptive_next_claim_date(
    account_state: dict[str, Any],
    today: date,
    *,
    decision_reason: str | None = None,
) -> date | None:
    """Return the exact next scheduled claim date after ``today`` from the adaptive calendar."""
    adaptive = account_state.get("adaptive_pacing")
    calendar = adaptive.get("calendar") if isinstance(adaptive, dict) else None
    if not isinstance(calendar, dict):
        return None

    if decision_reason is None:
        _, decision_reason, _ = adaptive_daily_claim_decision(account_state, today)

    min_after = today
    curr_segment = adaptive_planner.weekly_segment_for_date(calendar, today)
    if (
        isinstance(decision_reason, str)
        and decision_reason.startswith("WEEKLY_TIER_")
        and decision_reason.endswith("_ALREADY_SATISFIED")
        and isinstance(curr_segment, dict)
    ):
        curr_end = _state_date(curr_segment.get("end_date"))
        if curr_end is not None:
            min_after = max(today, curr_end)

    candidates: list[date] = []
    segments = calendar.get("segments", [])
    if isinstance(segments, list) and segments:
        for seg in segments:
            if not isinstance(seg, dict):
                continue
            raw_dates = seg.get("planned_claim_dates", [])
            if not isinstance(raw_dates, list):
                continue
            for raw in raw_dates:
                parsed = _state_date(raw)
                if parsed is not None and parsed > min_after:
                    candidates.append(parsed)
    else:
        raw_dates = calendar.get("claim_dates", [])
        if isinstance(raw_dates, list):
            for raw in raw_dates:
                parsed = _state_date(raw)
                if parsed is not None and parsed > min_after:
                    candidates.append(parsed)

    return min(candidates) if candidates else None


def _account_hold_details(
    account_id: int,
    account_state: dict[str, Any],
    record: dict[str, Any],
    today: date,
    *,
    decision_reason: str,
    bot_claimed_today: bool,
    already_claimed_before_bot: bool,
) -> dict[str, str] | None:
    """Classify temporary safety/reconciliation holds separately from weekly pacing pauses."""
    run_result = str(record.get("result") or "UNKNOWN")
    snapshot_gate = str(record.get("balance_snapshot_gate") or "")
    last_result = str(account_state.get("last_result") or "")
    reconcile_codes = {
        "BALANCE_SNAPSHOT_MISMATCH_REQUIRES_RECONCILIATION",
        "BALANCE_EXPECTATION_UNAVAILABLE_HOLD",
        "BALANCE_SNAPSHOT_CHANGED_BEFORE_CLICK_HOLD",
    }

    hold_reason: str | None = None
    if (
        run_result in reconcile_codes
        or snapshot_gate in reconcile_codes
        or (not record and last_result in reconcile_codes and not bot_claimed_today)
    ):
        hold_reason = "Balance reconciliation"
    elif run_result == "LIVE_STREAK_STATUS_UNAVAILABLE_HOLD" or (
        not record
        and last_result == "LIVE_STREAK_STATUS_UNAVAILABLE_HOLD"
        and not bot_claimed_today
        and not already_claimed_before_bot
    ):
        hold_reason = "Live streak check unavailable"
    elif run_result == "BALANCE_UNAVAILABLE_HOLD" or snapshot_gate == "BALANCE_UNAVAILABLE_HOLD":
        hold_reason = "Live balance unavailable"
    elif (
        decision_reason == "STREAK_HISTORY_CONFLICT_HOLD"
        and not bot_claimed_today
        and not already_claimed_before_bot
    ):
        hold_reason = "Streak history conflict"
    elif run_result == "LOGIN_REQUIRED" or account_requires_manual_reauth(
        {"accounts": {str(account_id): account_state}}, account_id
    ):
        hold_reason = "Session login required"
    elif run_result == "ERROR_ACCOUNT_TIMEOUT":
        hold_reason = "Check timed out"
    elif run_result == "ANDROID_RESTRICTION_DETECTED":
        hold_reason = "Account restriction detected"
    elif account_state.get("session_health") == "degraded" and not bot_claimed_today:
        hold_reason = "Session health hold"
    elif record and is_failure_record(record):
        hold_reason = "Claim check failed"

    if hold_reason is None:
        return None

    explicit_review = _state_date(
        record.get("next_review_date")
        or account_state.get("next_review_date")
        or account_state.get("adaptive_replan_after")
    )
    review_date = (
        explicit_review
        if explicit_review is not None and explicit_review >= today
        else today + timedelta(days=1)
    )
    explicit_resume = _state_date(
        record.get("expected_resume_date") or account_state.get("expected_resume_date")
    )
    if explicit_resume is not None and explicit_resume > review_date:
        resume_text = _format_human_date(explicit_resume)
    else:
        resume_text = "Pending clearance"

    return {
        "reason": hold_reason,
        "next_review": _format_human_date(review_date),
        "resume": resume_text,
    }


def _format_account_plan_line(
    account_id: int,
    account_state: dict[str, Any],
    state: dict[str, Any],
    *,
    current: int | None,
    target_points: int,
    today: date,
) -> str:
    """Format concise gap, allocation (certified vs provisional), reservation, and redemption note."""
    wallet_policy = (
        mi_points_ledger.evaluate_wallet_limit_policy(
            account_state, observed_balance=current, as_of=today
        )
        if current is not None
        else None
    )
    ledger = account_state.get(mi_points_ledger.LEDGER_KEY)
    ledger_reconciled = isinstance(ledger, dict) and ledger.get("point_lots_reconciled") is True
    if current is None:
        gap_part = "Gap Unknown"
    elif wallet_policy is not None and not wallet_policy["policy_valid"]:
        gap_part = f"Gap 0 MP (>{mi_points_ledger.PUBLISHED_WALLET_BALANCE_LIMIT:,} limit)"
    elif current >= target_points:
        if ledger_reconciled:
            gap_part = "Target reached (0 gap)"
        elif 1 <= today.day <= TARGET_WINDOW_DAYS and points_balance_observed_on(account_state) == today:
            gap_part = "READY_NOW (0 gap; obs)"
        else:
            gap_part = "0 gap (obs; uncertified)"
    else:
        gap_part = f"Gap {target_points - current:,} MP"

    reservations = state.get("cycle_reservations", {}) if isinstance(state, dict) else {}
    open_res = None
    if isinstance(reservations, dict):
        matching_open = [
            res
            for res in reservations.values()
            if isinstance(res, dict)
            and res.get("account_id") == account_id
            and res.get("redeemed") is not True
        ]
        if matching_open:
            matching_open.sort(key=lambda item: (int(item.get("cycle_number") or 0), str(item.get("month") or "")))
            open_res = matching_open[0]

    monthly_allocs = state.get("monthly_allocations", []) if isinstance(state, dict) else []
    certified_months = [
        _sanitize_telegram_text(slot.get("month"), max_len=16)
        for slot in (monthly_allocs if isinstance(monthly_allocs, list) else [])
        if isinstance(slot, dict)
        and slot.get("account_id") == account_id
        and slot.get("certifiable") is True
        and slot.get("month")
    ]

    if open_res is not None:
        res_month = _sanitize_telegram_text(open_res.get("month"), max_len=16)
        if open_res.get("immediate_readiness_allocation") is True and open_res.get("certified") is False:
            alloc_part = f"Immediate slot {res_month} (not certified); needs verified redemption"
        else:
            alloc_part = f"Reserved {res_month}; needs verified redemption for next cycle"
    elif certified_months:
        alloc_part = f"Certified slot {', '.join(certified_months)}"
    else:
        forecast_bundle = state.get("first_to_5000_forecast", {}) if isinstance(state, dict) else {}
        ranked = forecast_bundle.get("accounts_ranked", []) if isinstance(forecast_bundle, dict) else []
        acct_fc = next(
            (item for item in ranked if isinstance(item, dict) and item.get("account_id") == account_id),
            None,
        )
        if isinstance(acct_fc, dict) and acct_fc.get("plan_status") == "PROVISIONAL":
            est_mo = _sanitize_telegram_text(acct_fc.get("earliest_viable_window_month"), max_len=16)
            alloc_part = (
                f"Provisional (~{est_mo}; not certified)"
                if est_mo
                else "Provisional (not certified)"
            )
        elif isinstance(acct_fc, dict) and acct_fc.get("blockers"):
            top_blk = str(acct_fc["blockers"][0])
            if "REDEMPTION" in top_blk:
                reason_str = "needs verified redemption"
            elif "LOT" in top_blk or "BASELINE" in top_blk or "RECONCIL" in top_blk or "LEDGER" in top_blk:
                reason_str = "needs ledger check"
            elif "SESSION" in top_blk or "LOGIN" in top_blk or "SECRET" in top_blk or "DISABLED" in top_blk:
                reason_str = "needs active session"
            elif "AFTER_MONTHLY_WINDOW" in top_blk:
                reason_str = "after window"
            elif "PUBLISHED_WALLET_LIMIT" in top_blk or "WALLET_LIMIT_EXCEPTION" in top_blk:
                reason_str = "above 5,000 wallet limit"
            elif "CYCLE_ALREADY_RESERVED" in top_blk:
                reason_str = "cycle reserved; needs redemption"
            else:
                reason_str = "pending checks"
            alloc_part = f"Unallocated ({reason_str})"
        else:
            alloc_part = "Slot pending verification"

    return _sanitize_telegram_text(f"  Plan: {gap_part} | {alloc_part}", max_len=120)


def _format_account_report_lines(
    account_id: int,
    account_state: dict[str, Any],
    record: dict[str, Any],
    *,
    previous: int | None,
    current: int | None,
    change: int | None,
    today: date,
    mode: str,
    bot_claimed_today: bool,
    already_claimed_before_bot: bool,
    state: dict[str, Any] | None = None,
    target_points: int = 5000,
) -> list[str]:
    """Render concise per-account status, weekly pace/earned points, and pause/hold details."""
    label = account_display_name(account_id)
    pace = account_weekly_pace_summary(account_state, today, target_points=target_points)
    week_line = f"  Week: {pace['week_text']}"
    plan_line = _format_account_plan_line(
        account_id,
        account_state,
        state if isinstance(state, dict) else {},
        current=current,
        target_points=target_points,
        today=today,
    )
    run_result = str(record.get("result") or "UNKNOWN")
    decision_scheduled, decision_reason, decision_tier = adaptive_daily_claim_decision(
        account_state, today
    )

    hold = _account_hold_details(
        account_id,
        account_state,
        record,
        today,
        decision_reason=decision_reason,
        bot_claimed_today=bot_claimed_today,
        already_claimed_before_bot=already_claimed_before_bot,
    )
    if hold is not None:
        if current is not None:
            head = f"• {label} (A{account_id})  {int(current):,} MP · ON HOLD ⚠️"
        else:
            head = f"• {label} (A{account_id}) — balance not verified · ON HOLD ⚠️"
        reason_text = _sanitize_telegram_text(hold["reason"], max_len=60)
        if bot_claimed_today or already_claimed_before_bot:
            reason_text = f"{reason_text} (already claimed today)"
        return [
            head,
            week_line,
            f"  Reason: {reason_text}",
            f"  Next review: {hold['next_review']}",
            f"  Resume: {hold['resume']}",
            f"  {plan_line.lstrip()}",
        ]

    if bot_claimed_today:
        if previous is not None and change is not None and current is not None:
            sign = "+" if change > 0 else ""
            head = (
                f"• {label} (A{account_id})  {previous:,} → {int(current):,} "
                f"({sign}{change:,} TODAY · CLAIMED) ✅"
            )
        elif current is not None:
            head = (
                f"• {label} (A{account_id})  {int(current):,} MP "
                "(TODAY · CLAIMED · daily change unavailable) ✅"
            )
        else:
            head = f"• {label} (A{account_id}) — balance not verified (TODAY · CLAIMED) ✅"
        return [head, week_line, f"  {plan_line.lstrip()}"]

    if already_claimed_before_bot:
        if current is not None:
            if previous is not None and change is not None and change != 0:
                sign = "+" if change > 0 else ""
                head = (
                    f"• {label} (A{account_id})  {previous:,} → {int(current):,} "
                    f"({sign}{change:,} balance change · ALREADY CLAIMED) ✅"
                )
            else:
                head = f"• {label} (A{account_id})  {int(current):,} MP (ALREADY CLAIMED) ✅"
        else:
            head = f"• {label} (A{account_id}) — balance not verified (ALREADY CLAIMED) ✅"
        return [head, week_line, f"  {plan_line.lstrip()}"]

    pacing_wait_reasons = (
        decision_reason == "BREAK_STREAK_BEFORE_UNPLANNED_SEVENTH_DAY_BONUS"
        or decision_reason.startswith("WAIT_FOR_WEEKLY_TIER_")
        or (
            decision_reason.startswith("WEEKLY_TIER_")
            and decision_reason.endswith("_ALREADY_SATISFIED")
        )
    )
    is_paused = run_result in {
        "SKIPPED_PACING_WAIT",
        "TARGET_BALANCE_HELD_NO_CLAIM",
        "SKIPPED_CLAIMS_DISABLED",
    } or (
        not decision_scheduled
        and pacing_wait_reasons
        and (run_result in {"DIAGNOSTIC_ONLY", "UNKNOWN"} or mode == "claim")
    )
    if is_paused:
        if current is not None:
            if previous is not None and change is not None and change != 0:
                sign = "+" if change > 0 else ""
                head = (
                    f"• {label} (A{account_id})  {previous:,} → {int(current):,} "
                    f"({sign}{change:,}) · PAUSED ⏸️"
                )
            else:
                head = f"• {label} (A{account_id})  {int(current):,} MP · PAUSED ⏸️"
        else:
            head = f"• {label} (A{account_id}) — balance not verified · PAUSED ⏸️"

        if run_result == "TARGET_BALANCE_HELD_NO_CLAIM":
            pause_reason = "Claims paused at target balance"
        elif run_result == "SKIPPED_CLAIMS_DISABLED":
            pause_reason = "Account claims disabled"
        elif decision_reason == "BREAK_STREAK_BEFORE_UNPLANNED_SEVENTH_DAY_BONUS":
            pause_reason = "Planned streak break before 7th-day bonus"
        elif decision_reason.startswith("WEEKLY_TIER_") and decision_reason.endswith("_ALREADY_SATISFIED"):
            tier_label = decision_tier if decision_tier is not None else pace["planned_weekly_points"]
            pause_reason = f"Weekly tier {tier_label} target already met"
        elif decision_reason.startswith("WAIT_FOR_WEEKLY_TIER_") and decision_tier is not None:
            pause_reason = f"Weekly pacing wait (tier {decision_tier})"
        else:
            pause_reason = "Weekly pacing wait"

        next_claim = adaptive_next_claim_date(
            account_state, today, decision_reason=decision_reason
        )
        next_claim_text = (
            _format_human_date(next_claim) if next_claim is not None else "Pending schedule"
        )
        return [
            head,
            week_line,
            f"  Reason: {pause_reason}",
            f"  Next claim: {next_claim_text}",
            f"  {plan_line.lstrip()}",
        ]

    if current is None:
        head = f"• {label} (A{account_id}) — balance not verified"
    elif change is not None and previous is not None:
        sign = "+" if change > 0 else ""
        head = f"• {label} (A{account_id})  {previous:,} → {int(current):,} ({sign}{change:,})"
    else:
        head = f"• {label} (A{account_id})  balance: {int(current):,} MP  (daily change unavailable)"
    return [head, week_line, f"  {plan_line.lstrip()}"]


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
    bot_claimed_by_id: dict[int, bool] = {}
    already_claimed_by_id: dict[int, bool] = {}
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
        is_bot_claimed = (
            today_key in automated_days
            or run_result in automated_claim_results
        )
        daily_automated += is_bot_claimed
        bot_claimed_by_id[account_id] = is_bot_claimed
        is_signed_evidence = (
            today_key in signed_dates
            if signed_dates
            else (
                run_result in already_results
                or (
                    account_state.get("xiaomi_has_signed_today") is True
                    and _state_date(account_state.get("xiaomi_streak_observed_at")) == today
                )
            )
        )
        already_claimed_by_id[account_id] = (not is_bot_claimed) and is_signed_evidence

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
        account_state = accounts.get(str(account_id), {})
        if isinstance(account_state, dict):
            ledger_ready_count += bool(
                mi_points_ledger.annual_claim_budget(account_state, today=today).get("allowed")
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
        account_state = accounts.get(str(account_id), {})
        record = result_by_id.get(account_id, {})
        previous, current, change = snapshots[account_id]
        if current is None:
            for cand_bal in (
                record.get("after_points"),
                record.get("before_points"),
                account_state.get("last_known_points"),
            ):
                parsed = parse_points(cand_bal)
                if parsed is not None:
                    current = parsed
                    break
        lines.extend(
            _format_account_report_lines(
                account_id,
                account_state,
                record,
                previous=previous,
                current=current,
                change=change,
                today=today,
                mode=mode,
                bot_claimed_today=bot_claimed_by_id.get(account_id, False),
                already_claimed_before_bot=already_claimed_by_id.get(account_id, False),
                state=state,
                target_points=target_points,
            )
        )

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
    reasoning_cycle = state.get("latest_reasoning_cycle") if isinstance(state, dict) else None
    if isinstance(reasoning_cycle, dict):
        highlights = practical_reasoning.format_concise_reasoning_highlights(reasoning_cycle)
        if highlights:
            lines.extend(["", "🧠 PLAN & ALTERNATIVES"])
            lines.extend(f"• {item}" for item in highlights)
    return "\n".join(lines)

def automation_runtime_authorized() -> bool:
    """Require explicit operator release and Xiaomi terms clearance before any child run."""
    enabled = os.getenv("XIAOMI_AUTOMATION_ENABLED", "false").strip().lower()
    terms_confirmed = os.getenv("XIAOMI_AUTOMATION_TERMS_CONFIRMED", "false").strip().lower()
    return enabled == "true" and terms_confirmed == "true"


def _build_reasoning_situation(
    account_id: int,
    state: dict[str, Any],
    today: date,
    readiness: dict[str, Any],
    ann_budget: dict[str, Any],
    *,
    saved_expected_balance: int | None = None,
    record: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build or refresh an account's OBSERVE->VALIDATE situation with exact provenance."""
    account_state = state.get("accounts", {}).get(str(account_id), {})
    if not isinstance(account_state, dict):
        account_state = {}
    storage_cfg, enabled_cfg = account_configuration(account_id)
    session_verified, _ = account_session_verification_status(account_id, state)
    persisted_bal = parse_points(account_state.get("last_known_points"))
    persisted_date = points_balance_observed_on(account_state)
    expected_bal = saved_expected_balance if saved_expected_balance is not None else persisted_bal
    fresh_bal: int | None = None
    fresh_after: int | None = None
    fresh_date: date | None = None
    child_completed = False
    if isinstance(record, dict):
        if record.get("expected_balance_points") is not None:
            expected_bal = parse_points(record.get("expected_balance_points"))
        if bool(record.get("browser_launched")):
            child_completed = True
            child_before = parse_points(record.get("before_points"))
            child_after = parse_points(record.get("after_points"))
            fresh_bal = child_before if child_before is not None else child_after
            fresh_after = child_after
            if fresh_bal is not None:
                fresh_date = today
    return practical_reasoning.assess_account_situation(
        account_id=account_id,
        label=account_display_name(account_id),
        account_state=account_state,
        today=today,
        configured=bool(storage_cfg),
        enabled=enabled_cfg,
        needs_reauth=account_requires_manual_reauth(state, account_id),
        session_degraded=account_state.get("session_health") == "degraded",
        session_verified=session_verified,
        probation_complete=claim_probation_gate_satisfied(state, account_id, today),
        saved_expected_balance=expected_bal,
        persisted_observed_balance=persisted_bal,
        persisted_balance_observed_on=persisted_date,
        fresh_child_observed_balance=fresh_bal,
        fresh_child_observed_on=fresh_date,
        fresh_child_after_balance=fresh_after,
        child_run_completed=child_completed,
        redemption_summary=mi_points_ledger.latest_redemption_summary(account_state, today=today),
        annual_budget=ann_budget,
        readiness=readiness,
    )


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
    refresh_first_to_5000_forecast(
        state, today, target_points, fallback_points_per_week
    )

    print(
        f"Xiaomi nine-account manager | {now_ist.isoformat()} | mode={mode} "
        "(all 9 primary accounts; dynamic event-driven slot selection)"
    )
    print(
        f"Monthly target reference: {target_points} points (readiness window days 1-14). "
        f"New or replaced secrets stay unverified until one read-only diagnostic succeeds; "
        f"daily check-ins continue even at {target_points:,}+ points. "
        f"170 pts/7 days is an ideal mathematical reference only, not guaranteed earnings."
    )
    print(
        f"Primary accounts ({len(ROTATION_ACCOUNT_IDS)} equal): "
        f"{', '.join(f'{account_display_name(i)} (A{i})' for i in ROTATION_ACCOUNT_IDS)}. "
        f"Theoretical single-cycle fleet break-even reference: ~{minimum_weekly_rate_for_rotation(target_points, len(ROTATION_ACCOUNT_IDS))} "
        "net pts/week per account from zero."
    )
    for account_id in ROTATION_ACCOUNT_IDS:
        acc_state = state.get("accounts", {}).get(str(account_id), {})
        if not isinstance(acc_state, dict):
            acc_state = {}
        _, session_status = account_session_verification_status(account_id, state)
        assessment = assess_account_readiness(
            account_id, state, today, target_points=target_points,
            ideal_points_per_week=fallback_points_per_week,
        )
        slot_plan = schedule.get(str(account_id), {})
        if isinstance(slot_plan, dict) and slot_plan.get("target_ready_month"):
            print(
                f"  {account_display_name(account_id)} (A{account_id}): CERTIFIED slot={slot_plan['target_ready_month']} "
                f"(ready {assessment['certified_ready_date']}; rate={assessment['observed_weekly_rate_points']}/week; "
                f"session={session_status})"
            )
        else:
            print(
                f"  {account_display_name(account_id)} (A{account_id}): NOT_CERTIFIABLE "
                f"(blocker={assessment['primary_blocker']}; session={session_status}; "
                f"balance={assessment['observed_balance']})"
            )
    slot_summary_parts = [
        (
            f"{item['month']}={item['label']}(A{item['account_id']})"
            if item.get("account_id") is not None
            else f"{item['month']}=NOT_CERTIFIABLE({item.get('primary_blocker', 'UNKNOWN')})"
        )
        for item in state.get("annual_calendar", [])[:3]
    ]
    print(f"Dynamic event-driven slots (next 3 windows): {' | '.join(slot_summary_parts) or 'none'}")
    fleet_comparison = state.get("fleet_plan_comparison") or {}
    if fleet_comparison.get("rationale"):
        print(f"Fleet alternative comparison rationale: {fleet_comparison['rationale']}")
    print(
        "Adaptive pacing uses only 10/20/30/40/50/60/170 points per seven-day segment. "
        "Every segment schedules at least one check-in; 170 means seven consecutive claims."
    )
    account_reasoning_map: dict[int, dict[str, Any]] = {}
    impossible_deadlines: list[dict[str, Any]] = []
    for account_id in ACCOUNT_IDS:
        account_plan = adaptive_plans[account_id]
        account_state = state.get("accounts", {}).get(str(account_id), {})
        decision, reason, tier = adaptive_daily_claim_decision(account_state, today)
        calendar = account_plan.get("calendar", {})
        segment = adaptive_planner.weekly_segment_for_date(calendar, today)
        segment_tier = segment.get("tier") if segment else None
        storage_cfg, enabled_cfg = account_configuration(account_id)
        session_verified, _ = account_session_verification_status(account_id, state)
        readiness = assess_account_readiness(
            account_id,
            state,
            today,
            target_points=target_points,
            ideal_points_per_week=fallback_points_per_week,
        )
        req_credit = required_credit_points_for_daily_decision(
            account_state, today, reason, tier
        )
        ann_budget = account_annual_credit_budget(
            account_state, today, required_credit_points=req_credit
        )
        situation = _build_reasoning_situation(
            account_id,
            state,
            today,
            readiness,
            ann_budget,
            saved_expected_balance=parse_points(account_state.get("last_known_points")),
        )
        calculation = practical_reasoning.calculate_account_outlook(
            today=today,
            target_points=target_points,
            account_state=account_state,
            adaptive_plan=account_plan,
            readiness=readiness,
            weekly_tier=tier,
            scheduled_claim=decision,
            decision_reason=reason,
            required_credit_points=req_credit,
        )
        account_reasoning_map[account_id] = {
            "account_id": account_id,
            "label": account_display_name(account_id),
            "pre_action_situation": situation,
            "pre_action_calculation": calculation,
            "situation": situation,
            "calculation": calculation,
            "pre_action_safety": {},
            "pre_action_safety_history": [],
            "post_action_situation": {},
            "post_action_calculation": {},
            "post_action_verification": {},
        }
        if calculation.get("deadline_impossible") and bool(storage_cfg):
            best_alt = calculation.get("best_achievable_alternative") or {}
            impossible_deadlines.append({
                "account_id": account_id,
                "label": account_display_name(account_id),
                "shortfall_points": calculation.get("window_shortfall_points", 0),
                "best_achievable_alternative": best_alt,
            })
            print(
                f"  [{account_display_name(account_id)}] Impossible deadline noticed honestly: "
                f"{best_alt.get('honest_reason', 'window unachievable')}"
            )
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

        acct_entry = account_reasoning_map.get(account_id, {})
        acct_sit = acct_entry.get("situation", {})
        pre_run_saved_balance = acct_sit.get("saved_expected_balance")
        safety_checklist = practical_reasoning.evaluate_pre_action_safety(
            manager_mode=mode,
            release_gate_open=release_gate_open,
            configured=bool(storage),
            enabled=enabled,
            needs_reauth=needs_reauth,
            session_degraded=is_degraded,
            session_verified=account_session_verification_status(account_id, state)[0],
            probation_complete=probation_complete,
            scheduled_claim=scheduled_claim,
            decision_reason=decision_reason,
            weekly_tier=selected_tier,
            streak_days=acct_sit.get("xiaomi_streak_days"),
            has_signed_today=acct_sit.get("xiaomi_has_signed_today"),
            live_status_required=(selected_tier is None or selected_tier < adaptive_planner.MAX_WEEKLY_POINTS),
            annual_budget_allowed=annual_budget_allowed,
            balance_fresh=bool(acct_sit.get("balance_fresh")),
            expected_baseline_balance=pre_run_saved_balance,
            unreconciled_drop=mi_points_ledger.has_unattributed_decrease_without_redemption(
                account_state, today=today
            ),
            wallet_delta_status=acct_sit.get("wallet_delta_assessment") or {},
        )
        if account_mode == "claim" and not safety_checklist["all_passed"]:
            account_mode = "diagnostic"
            print(
                f"[{account_display_name(account_id)}] Safety checklist held claim "
                f"before dispatch: {safety_checklist['blocking_gates']}."
            )
        if account_id in account_reasoning_map:
            account_reasoning_map[account_id]["pre_action_safety"] = safety_checklist
            account_reasoning_map[account_id]["pre_action_safety_history"].append({
                "stage": "initial_pre_dispatch",
                "decision_reason": decision_reason,
                **safety_checklist,
            })

        effective_scheduled_claim = scheduled_claim
        effective_decision_reason = decision_reason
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
                refreshed_sched, refreshed_decision_reason, refreshed_tier = adaptive_daily_claim_decision(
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
                refreshed_readiness = assess_account_readiness(
                    account_id,
                    state,
                    today,
                    target_points=target_points,
                    ideal_points_per_week=fallback_points_per_week,
                )
                refreshed_situation = _build_reasoning_situation(
                    account_id,
                    state,
                    today,
                    refreshed_readiness,
                    refreshed_annual_budget,
                    saved_expected_balance=pre_run_saved_balance,
                    record=result,
                )
                if account_id in account_reasoning_map:
                    account_reasoning_map[account_id]["post_action_situation"] = refreshed_situation
                    account_reasoning_map[account_id]["situation"] = refreshed_situation
                refreshed_eff_tier = refreshed_tier if refreshed_tier is not None else selected_tier
                refreshed_safety = practical_reasoning.evaluate_pre_action_safety(
                    manager_mode=mode,
                    release_gate_open=release_gate_open,
                    configured=bool(storage),
                    enabled=enabled,
                    needs_reauth=needs_reauth,
                    session_degraded=is_degraded,
                    session_verified=account_session_verification_status(account_id, state)[0],
                    probation_complete=probation_complete,
                    scheduled_claim=(refreshed_sched or fresh_reason == "PROTECT_SEVENTH_DAY_BONUS"),
                    decision_reason=refreshed_decision_reason or fresh_reason,
                    weekly_tier=refreshed_eff_tier,
                    streak_days=refreshed_situation.get("xiaomi_streak_days"),
                    has_signed_today=refreshed_situation.get("xiaomi_has_signed_today"),
                    live_status_required=(refreshed_eff_tier is None or refreshed_eff_tier < adaptive_planner.MAX_WEEKLY_POINTS),
                    annual_budget_allowed=bool(refreshed_annual_budget.get("allowed")),
                    balance_fresh=bool(refreshed_situation.get("balance_fresh")),
                    expected_baseline_balance=pre_run_saved_balance,
                    unreconciled_drop=mi_points_ledger.has_unattributed_decrease_without_redemption(
                        account_state, today=today
                    ),
                    wallet_delta_status=refreshed_situation.get("wallet_delta_assessment") or {},
                )
                if account_id in account_reasoning_map:
                    account_reasoning_map[account_id]["pre_action_safety"] = refreshed_safety
                    account_reasoning_map[account_id]["pre_action_safety_history"].append({
                        "stage": "refreshed_post_diagnostic",
                        "decision_reason": refreshed_decision_reason or fresh_reason,
                        **refreshed_safety,
                    })
                safety_checklist = refreshed_safety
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
                elif not refreshed_safety["all_passed"]:
                    print(
                        f"[{account_display_name(account_id)}] Refreshed safety checklist held same-run claim: "
                        f"{refreshed_safety['blocking_gates']}."
                    )
                    fresh_reason = None
                else:
                    print(
                        f"[{account_display_name(account_id)}] Fresh Xiaomi diagnostic "
                        f"authorizes same-run action: {fresh_reason}."
                    )
                    effective_scheduled_claim = True
                    effective_decision_reason = refreshed_decision_reason or fresh_reason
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

        if account_id in account_reasoning_map:
            final_readiness = assess_account_readiness(
                account_id,
                state,
                today,
                target_points=target_points,
                ideal_points_per_week=fallback_points_per_week,
            )
            final_ann_budget = account_annual_credit_budget(
                account_state, today, required_credit_points=required_credit_points
            )
            final_post_situation = _build_reasoning_situation(
                account_id,
                state,
                today,
                final_readiness,
                final_ann_budget,
                saved_expected_balance=pre_run_saved_balance,
                record=result,
            )
            account_reasoning_map[account_id]["post_action_situation"] = final_post_situation
            account_reasoning_map[account_id]["situation"] = final_post_situation
            account_reasoning_map[account_id]["_final_record"] = result
            account_reasoning_map[account_id]["_final_readiness"] = final_readiness
            replan_scheduled = bool(
                account_state.get("adaptive_replan_after")
            )
            account_reasoning_map[account_id]["post_action_verification"] = (
                practical_reasoning.verify_post_action_outcome(
                    account_id=account_id,
                    label=account_display_name(account_id),
                    planned_action=(
                        "CLAIM" if effective_scheduled_claim else "MONITOR/WAIT"
                    ),
                    decision_reason=effective_decision_reason,
                    record=result,
                    safety_checklist=safety_checklist,
                    replan_scheduled=replan_scheduled,
                )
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
    refresh_first_to_5000_forecast(
        state, today, target_points, fallback_points_per_week
    )

    post_impossible_deadlines: list[dict[str, Any]] = []
    for account_id in ACCOUNT_IDS:
        entry = account_reasoning_map.get(account_id)
        if not entry:
            continue
        acc_state = state.get("accounts", {}).get(str(account_id), {})
        if not isinstance(acc_state, dict):
            acc_state = {}
        post_readiness = entry.pop("_final_readiness", None) or assess_account_readiness(
            account_id,
            state,
            today,
            target_points=target_points,
            ideal_points_per_week=fallback_points_per_week,
        )
        entry.pop("_final_record", None)
        post_sched, post_reason, post_tier = adaptive_daily_claim_decision(acc_state, today)
        post_req_credit = required_credit_points_for_daily_decision(
            acc_state, today, post_reason, post_tier
        )
        post_calc = practical_reasoning.calculate_account_outlook(
            today=today,
            target_points=target_points,
            account_state=acc_state,
            adaptive_plan=adaptive_plans[account_id],
            readiness=post_readiness,
            weekly_tier=post_tier,
            scheduled_claim=post_sched,
            decision_reason=post_reason,
            required_credit_points=post_req_credit,
        )
        entry["post_action_calculation"] = post_calc
        entry["calculation"] = post_calc
        storage_cfg, _ = account_configuration(account_id)
        if post_calc.get("deadline_impossible") and bool(storage_cfg):
            post_impossible_deadlines.append({
                "account_id": account_id,
                "label": account_display_name(account_id),
                "shortfall_points": post_calc.get("window_shortfall_points", 0),
                "best_achievable_alternative": post_calc.get("best_achievable_alternative") or {},
            })

    fleet_comp_after = state.get("fleet_plan_comparison") or {}
    reasoning_cycle = {
        "date": today.isoformat(),
        "mode": mode,
        "release_gate_open": release_gate_open,
        "pipeline_stages": list(practical_reasoning.PIPELINE_STAGES),
        "fleet_plan_rationale": fleet_comp_after.get("rationale"),
        "slot_comparisons": (fleet_comp_after.get("slot_comparisons") or [])[:4],
        "first_to_5000_forecast": state.get("first_to_5000_forecast"),
        "provisional_staggered_plan": state.get("provisional_staggered_plan"),
        "pre_action_impossible_deadlines": impossible_deadlines,
        "impossible_deadlines": post_impossible_deadlines,
        "accounts": [account_reasoning_map[aid] for aid in ACCOUNT_IDS if aid in account_reasoning_map],
    }
    state["latest_reasoning_cycle"] = reasoning_cycle
    try:
        (MANAGER_ARTIFACTS_DIR / "reasoning_audit.json").write_text(
            json.dumps(reasoning_cycle, indent=2, default=str),
            encoding="utf-8",
        )
        (MANAGER_ARTIFACTS_DIR / "reasoning_report.md").write_text(
            practical_reasoning.format_reasoning_report(reasoning_cycle),
            encoding="utf-8",
        )
    except OSError:
        pass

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
                "mode": account_weekly_pace_summary(
                    state.get("accounts", {}).get(str(account_id), {}),
                    today,
                    target_points=target_points,
                ).get("mode"),
                "weekly_tier": account_weekly_pace_summary(
                    state.get("accounts", {}).get(str(account_id), {}),
                    today,
                    target_points=target_points,
                ).get("planned_weekly_points"),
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
