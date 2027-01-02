#!/usr/bin/env python3
"""Single sequential manager for Xiaomi accounts in the fixed 2,1,3-9 order.

This module deliberately does not import claim.py. Each account runs in a fresh
subprocess with only that account's storage-state secret mapped to the generic
MI_STORAGE_STATE_B64 variable expected by claim.py.
"""
from __future__ import annotations

import copy
import hashlib
import html
import io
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
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, date, timezone, tzinfo
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from PIL import Image, ImageDraw, ImageFont

import claim_state_recorder
import report_card

import adaptive_streak_planner as adaptive_planner

import fixed_rotation

import mi_points_ledger

import practical_reasoning

# The weekly pace decision lives in one place, shared with the HTTPS claim.
from paced_claim_plan import (  # noqa: F401  (re-exported for existing call sites)
    account_state_int,
    adaptive_daily_claim_decision,
    should_force_seventh_day_claim,
)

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
# Preserve the nine-account roster and fixed rotation sequence.
# Runtime guards keep all Xiaomi browser access paused until a reviewed release.
CORE_ACCOUNT_IDS = fixed_rotation.CORE_ACCOUNT_IDS
ACCOUNT_IDS = fixed_rotation.ACCOUNT_IDS
ROTATION_ACCOUNT_IDS = fixed_rotation.ROTATION_ACCOUNT_IDS
PARKED_ACCOUNT_IDS = ()
ACCOUNT_DISPLAY_NAMES = fixed_rotation.ACCOUNT_DISPLAY_NAMES
ROTATION_START_YEAR = fixed_rotation.ROTATION_START_YEAR
ROTATION_START_MONTH = fixed_rotation.ROTATION_START_MONTH
get_monthly_assignment = fixed_rotation.get_monthly_assignment
next_responsibility_month = fixed_rotation.next_responsibility_month
evaluate_monthly_slot_execution = fixed_rotation.evaluate_monthly_slot_execution
account_display_name = fixed_rotation.account_display_name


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


def _timestamp_to_ist_date(
    raw: Any, *, default_tz: tzinfo | None = None
) -> date | None:
    """Parse a date-only label or ISO timestamp and return its Asia/Kolkata date."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        try:
            return date.fromisoformat(text)
        except ValueError:
            return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        if default_tz is None:
            return None
        dt = dt.replace(tzinfo=default_tz)
    return dt.astimezone(IST).date()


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
    target_claims_per_week: int | None = None,
    weekly_tier: int | None = None,
    target_points: int = 5000,
) -> str | None:
    """Authorize a scheduled click from fresh read-only Xiaomi streak evidence.

    A full wallet or a closed annual-credit budget does not cancel the daily
    check-in action. It only means an expected reward may not be credited.
    """
    if record.get("result") != "DIAGNOSTIC_ONLY":
        return None
    # A raw live API observation must never bypass a failed streak-memory
    # reconciliation in this same-run preflight path. Only a later clean
    # reconciliation may clear the hold and make a click eligible.
    if (
        record.get("streak_reconciliation_needs_review") is True
        or record.get("streak_reconciliation_status") == "NEEDS_REVIEW"
    ):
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

    if type(target_claims_per_week) is int and 1 <= target_claims_per_week <= 7:
        cadence = target_claims_per_week
    elif type(weekly_tier) is int and weekly_tier >= 7:
        cadence = 7 if weekly_tier == 170 else min(6, max(1, weekly_tier // 10))
    else:
        return None

    if streak == 5 and cadence < adaptive_planner.MAX_CLAIMS_PER_WEEK:
        return "BREAK_STREAK_BEFORE_UNPLANNED_SEVENTH_DAY_BONUS"
    if streak == 5 and cadence == adaptive_planner.MAX_CLAIMS_PER_WEEK:
        return "SIXTH_DAY_CLAIM_COMMIT_TO_SEVENTH_DAY"
    if cadence == adaptive_planner.MAX_CLAIMS_PER_WEEK:
        return "WEEKLY_PACE_DAILY_CLAIM"
    return "FOLLOW_WEEKLY_PACE_CADENCE"


def account_adaptive_deadline(
    account_id: int,
    schedule: dict[str, Any],
    today: date,
    *,
    account_state: dict[str, Any] | None = None,
    target_points: int = 5000,
    ideal_points_per_week: int = 170,
) -> tuple[date, date, date]:
    """Return (slot aim day, 14th-day window end, active deadline) from fixed rotation."""
    resp = fixed_rotation.next_responsibility_month(
        account_id, today, target_points=target_points
    )
    current_bal = (
        parse_points(account_state.get("last_known_points"))
        if isinstance(account_state, dict)
        else None
    )
    if (
        resp.get("current_month_role") in {"PRIMARY", "BACKUP"}
        and (current_bal is None or current_bal < target_points)
    ):
        curr = fixed_rotation.get_monthly_assignment(
            today.year, today.month, target_points=target_points
        )
        aim_day = date.fromisoformat(curr["aim_date"])
        window_end = date.fromisoformat(curr["window_end"])
    else:
        aim_day = date.fromisoformat(resp["aim_date"])
        window_end = date.fromisoformat(resp["window_end"])
    deadline = aim_day if today <= aim_day else window_end
    return aim_day, window_end, deadline


def ensure_account_adaptive_plan(
    state: dict[str, Any], account_id: int, today: date, target_points: int
) -> dict[str, Any]:
    """Ensure one account has a valid Layer 2 ``weekly_pace`` record anchored to the shared 7-day cycle."""
    accounts = state.setdefault("accounts", {})
    account = accounts.setdefault(str(account_id), {})
    if not isinstance(account, dict):
        account = {}
        accounts[str(account_id)] = account
    review = adaptive_planner.ensure_weekly_pace_review(state, today)
    period_start = _state_date(review.get("period_start_date")) or today
    next_review = _state_date(review.get("next_review_date")) or (
        period_start + timedelta(days=adaptive_planner.WEEKLY_CYCLE_DAYS)
    )

    existing = account.get("weekly_pace")
    if not isinstance(existing, dict):
        existing = {}
    cadence = existing.get("target_claims_per_week")
    if type(cadence) is not int or not (
        adaptive_planner.MIN_CLAIMS_PER_WEEK <= cadence <= adaptive_planner.MAX_CLAIMS_PER_WEEK
    ):
        cadence = adaptive_planner.DEFAULT_CLAIMS_PER_WEEK

    planned_dates = adaptive_planner.scheduled_claim_dates_for_period(
        period_start, cadence, period_days=adaptive_planner.WEEKLY_CYCLE_DAYS
    )
    aim_day, window_end, _ = account_adaptive_deadline(
        account_id, {}, today, account_state=account, target_points=target_points
    )
    existing.setdefault("controller_version", adaptive_planner.PLANNER_VERSION)
    existing["target_claims_per_week"] = cadence
    existing["period_start_date"] = period_start.isoformat()
    existing["next_review_date"] = next_review.isoformat()
    existing["planned_claim_dates"] = planned_dates
    existing.setdefault("aim_date", aim_day.isoformat())
    existing.setdefault("window_end", window_end.isoformat())
    account["weekly_pace"] = existing
    return existing


def prepare_all_adaptive_plans(
    state: dict[str, Any], today: date, target_points: int
) -> dict[int, dict[str, Any]]:
    """Ensure ``weekly_pace`` records exist for all nine accounts."""
    plans: dict[int, dict[str, Any]] = {}
    for account_id in ACCOUNT_IDS:
        plans[account_id] = ensure_account_adaptive_plan(
            state, account_id, today, target_points
        )
    return plans


def required_credit_points_for_daily_decision(
    account_state: dict[str, Any],
    today: date,
    decision_reason: str,
    target_claims_per_week: int | None,
) -> int:
    """Reserve annual credit headroom conservatively for daily or 7th-day streak runs."""
    if decision_reason == "PROTECT_SEVENTH_DAY_BONUS":
        return 110
    if target_claims_per_week != adaptive_planner.MAX_CLAIMS_PER_WEEK:
        return mi_points_ledger.MAX_DAILY_FIRE_CREDIT

    wp = account_state.get("weekly_pace")
    wp = wp if isinstance(wp, dict) else {}
    planned_dates = wp.get("planned_claim_dates")
    if not isinstance(planned_dates, list) or not planned_dates:
        return mi_points_ledger.MAX_DAILY_FIRE_CREDIT
    try:
        parsed_dates = [date.fromisoformat(str(value)) for value in planned_dates]
    except ValueError:
        return mi_points_ledger.MAX_DAILY_FIRE_CREDIT

    signed_dates = account_state.get("xiaomi_signed_dates", [])
    if not isinstance(signed_dates, list):
        signed_dates = []
    signed = {str(value) for value in signed_dates}
    remaining_dates = [
        value for value in parsed_dates
        if value >= today and value.isoformat() not in signed
    ]
    if not remaining_dates:
        return mi_points_ledger.MAX_DAILY_FIRE_CREDIT
    if any(value.year != today.year for value in remaining_dates):
        return mi_points_ledger.ANNUAL_ACCUMULATION_CAP + 1

    required = len(remaining_dates) * 10
    seventh_day = max(parsed_dates)
    if seventh_day.isoformat() not in signed and seventh_day >= today:
        required += 100
    return max(mi_points_ledger.MAX_DAILY_FIRE_CREDIT, required)


def wallet_reserve_points_for_daily_decision(
    decision_reason: str | None,
    target_claims_per_week: int | None,
    required_credit_points: int | None,
) -> int | None:
    """Return wallet headroom separately from the annual earning-cap reserve."""
    if decision_reason == "PROTECT_SEVENTH_DAY_BONUS":
        return 110
    if (
        type(target_claims_per_week) is int
        and target_claims_per_week == adaptive_planner.MAX_CLAIMS_PER_WEEK
    ):
        if type(required_credit_points) is int and 1 <= required_credit_points <= 5000:
            return required_credit_points
        return None
    if (
        type(target_claims_per_week) is int
        and 1 <= target_claims_per_week < adaptive_planner.MAX_CLAIMS_PER_WEEK
    ):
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
        and account_state.get("streak_reconciliation_status") != "NEEDS_REVIEW"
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
    net_gain = last_points - first_points
    if elapsed_days < MIN_PACE_OBSERVATION_DAYS or net_gain <= 0:
        return None
    return round(net_gain * 7 / elapsed_days, 1)


def _latest_non_earning_movement_date(
    account_state: dict[str, Any], today: date
) -> date | None:
    """Return the most recent non-Daily-Fire wallet movement date (redemption, expiry, or adjustment)."""
    ledger = account_state.get(mi_points_ledger.LEDGER_KEY)
    latest: date | None = None
    if isinstance(ledger, dict):
        for list_key, date_key in (
            ("redemptions", "redeemed_on"),
            ("expiries", "expired_on"),
            ("adjustments", "adjusted_on"),
        ):
            entries = ledger.get(list_key)
            if not isinstance(entries, list):
                continue
            for item in entries:
                if not isinstance(item, dict):
                    continue
                parsed = _state_date(item.get(date_key))
                if parsed is not None and parsed <= today and (latest is None or parsed > latest):
                    latest = parsed
    return latest


def estimate_account_weekly_rate(account_state: dict[str, Any], today: date) -> float | None:
    """Estimate net points/week strictly from this account's own verified earning history.

    Separates Daily Fire earnings from wallet balance movements so redemptions,
    expiries, and manual adjustments never masquerade as earning rewards or losses.
    """
    if not isinstance(account_state, dict):
        return None

    # Prefer pure Daily Fire credit events when the reconciled ledger covers >= 28 days.
    ledger_rate = mi_points_ledger.verified_earning_rate_from_ledger(
        account_state, today=today
    )
    if ledger_rate is not None:
        return ledger_rate

    if mi_points_ledger.has_unattributed_decrease_without_redemption(
        account_state, today=today
    ):
        return None

    history = account_state.get("points_history", [])
    latest_movement = _latest_non_earning_movement_date(account_state, today)
    if latest_movement is not None:
        post_rate = _rate_from_points_history(history, today, min_date=latest_movement)
        if post_rate is not None:
            return post_rate
        redemption = mi_points_ledger.latest_redemption_summary(account_state, today=today)
        redeemed_on = _state_date(redemption.get("redeemed_on")) if redemption else None
        if redeemed_on is not None and redeemed_on == latest_movement:
            return _rate_from_points_history(history, today, max_date=redeemed_on)
        return None

    return _rate_from_points_history(history, today)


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


def account_operational_health(
    account_id: int, state: dict[str, Any]
) -> tuple[bool, list[str]]:
    """Return operational usability and genuine operational blockers (never balance/pace)."""
    storage, enabled = account_configuration(account_id)
    account_state = state.get("accounts", {}).get(str(account_id), {})
    if not isinstance(account_state, dict):
        account_state = {}
    blockers: list[str] = []
    if not storage:
        blockers.append("MISSING_SESSION_SECRET")
    if not enabled or account_state.get("claims_enabled") is False:
        blockers.append("CLAIMS_DISABLED")
    if account_requires_manual_reauth(state, account_id) or account_state.get("last_result") == "LOGIN_REQUIRED":
        blockers.append("LOGIN_REQUIRED")
    if account_state.get("session_health") == "degraded":
        blockers.append("SESSION_DEGRADED")
    if account_state.get("last_result") == "ANDROID_RESTRICTION_DETECTED" and account_state.get("session_health") != "healthy":
        blockers.append("ANDROID_RESTRICTION_DETECTED")
    return len(blockers) == 0, blockers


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


def _is_valid_iso_timestamp(raw: Any) -> bool:
    if not isinstance(raw, str):
        return False
    text = raw.strip()
    if not text or ("T" not in text and " " not in text):
        return False
    try:
        datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def account_session_health_display_status(
    account_id: int, state: dict[str, Any]
) -> tuple[bool, str, bool]:
    """Return reporting-only (is_session_healthy, session_label, claims_enabled).

    Evaluates Xiaomi session health independently of account-level claim
    enablement. Never mutates state or alters claim-safety gates.
    """
    storage, enabled = account_configuration(account_id)
    account_state = state.get("accounts", {}).get(str(account_id), {})
    if not isinstance(account_state, dict):
        account_state = {}
    if account_requires_manual_reauth(state, account_id):
        return False, "login required", bool(enabled)
    if account_state.get("session_health") == "degraded":
        return False, "degraded", bool(enabled)
    if (
        not storage
        or account_requires_initial_diagnostic(account_state)
        or not _is_valid_iso_timestamp(account_state.get("last_session_verified_at"))
    ):
        return False, "not confirmed", bool(enabled)
    return True, "healthy", bool(enabled)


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

    if measured_rate is None or measured_rate <= 0:
        return {
            "allowed": False,
            "status": "EARNING_RATE_UNTRUSTED",
            "remaining_annual_headroom": None,
            "earning_start": base_start,
            "cross_year": True,
        }

    # Cap each year's usable headroom by what can actually be earned within that year
    # at the account's verified rate.
    pace_cap = measured_rate
    days_left_current_year = max(0, (date(today.year, 12, 31) - base_start).days + 1)
    max_earnable_current_year = int(days_left_current_year * pace_cap // 7)
    usable_current_headroom = min(current_headroom, max_earnable_current_year)

    # Otherwise verify headroom in each subsequent year through target_month.year.
    total_headroom = usable_current_headroom
    target_year_budget: dict[str, Any] = current_budget
    for year in range(today.year + 1, target_month.year + 1):
        year_probe = date(year, 1, 1)
        year_budget = account_annual_credit_budget(
            account_state, year_probe, required_credit_points=1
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
    estimated_lot_inventory = (
        ledger.get("estimated_point_lot_inventory")
        if isinstance(ledger, dict) else None
    )
    estimated_lots_complete = (
        isinstance(estimated_lot_inventory, dict)
        and estimated_lot_inventory.get("inventory_complete") is True
        and estimated_lot_inventory.get("inventory_balance_matches_current") is True
    )
    ledger_reconciled = (
        isinstance(ledger, dict)
        and (
            ledger.get("point_lots_reconciled") is True
            or estimated_lots_complete
        )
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
            f"Ideal {int(ideal_rate)} points/7-day mathematical reference only; "
            "not a guaranteed earning rate or certified readiness date."
        ),
    }

    month_balance = account_projected_balance_at_month_start(
        account, today, slot_month, target_points
    )
    has_verified_target_balance = bool(
        balance_is_fresh
        and current_balance is not None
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

    if not month_balance.get("verified"):
        status_code = str(month_balance.get("status") or "POINT_LOTS_UNRECONCILED")
        pending_balance = (
            ledger.get("pending_balance_reconciliation")
            if isinstance(ledger, dict) else None
        )
        if isinstance(pending_balance, dict) and pending_balance.get("status") != "settled":
            status_code = "BALANCE_RECONCILIATION_PENDING"
        elif (
            isinstance(pending_balance, dict)
            and pending_balance.get("status") == "settled"
            and status_code == "POINT_LOTS_UNRECONCILED"
        ):
            status_code = "POINT_LOT_EXPIRY_RECONCILIATION_REQUIRED"
        if status_code not in blockers:
            blockers.append(status_code)
    elif (
        isinstance(ledger, dict)
        and ledger.get("point_lots_reconciled") is False
        and not estimated_lots_complete
    ):
        pending_balance = ledger.get("pending_balance_reconciliation")
        inventory_status = (
            estimated_lot_inventory.get("status")
            if isinstance(estimated_lot_inventory, dict) else None
        )
        point_lot_blocker = (
            "BALANCE_RECONCILIATION_PENDING"
            if isinstance(pending_balance, dict) and pending_balance.get("status") != "settled"
            else "LEGACY_POINT_BALANCE_EXPIRY_DATE_UNVERIFIED"
            if inventory_status == "LEGACY_BALANCE_DATE_UNTRACEABLE"
            else "POINT_LOT_EXPIRY_RECONCILIATION_REQUIRED"
            if isinstance(pending_balance, dict) and pending_balance.get("status") == "settled"
            else "POINT_LOTS_UNRECONCILED"
        )
        if point_lot_blocker not in blockers:
            blockers.append(point_lot_blocker)

    if month_balance.get("verified"):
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
            if earning_start > window_end or certified_ready_date > window_end:
                blockers.append("ESTIMATED_READY_AFTER_MONTHLY_WINDOW")

    eligible_for_monthly_slot = len(blockers) == 0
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

    return {
        "account_id": account_id,
        "label": account_display_name(account_id),
        "month": slot_month.strftime("%Y-%m"),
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
        "primary_blocker": blockers[0] if blockers else None,
        "certification_blockers": blockers,
        "certified_ready_date": certified_date_iso,
        "observed_balance": current_balance,
        "projected_valid_balance": projected_valid_balance,
        "points_needed": points_needed,
        "observed_weekly_rate_points": measured_rate,
        "redemption_summary": redemption,
        "ledger_reconciled": ledger_reconciled,
        "annual_ledger_status": annual_budget.get("status"),
        "annual_points_remaining": annual_budget.get("remaining_annual_headroom"),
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

    if result_name == "CDN_ACCESS_DENIED_403":
        # An edge deny says nothing about the validity of the stored session.
        account_state["last_cdn_block_at"] = observed_at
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
    """Refresh deterministic per-account pace telemetry in ``schedule`` without mutating fixed monthly assignments."""
    accounts = state.setdefault("accounts", {})
    for account_id in ROTATION_ACCOUNT_IDS:
        key = str(account_id)
        account_state = accounts.setdefault(key, {})
        if not isinstance(account_state, dict):
            account_state = {}
            accounts[key] = account_state
        account_state["label"] = account_display_name(account_id)
        resp = fixed_rotation.next_responsibility_month(
            account_id, today, target_points=target_points
        )
        plan = schedule.setdefault(key, {})
        plan["target_ready_month"] = resp["responsibility_month"]
        plan["target_ready_role"] = resp["responsibility_role"]
        plan["target_ready_date"] = resp["aim_date"]
        plan["target_window_start"] = resp["window_start"]
        plan["target_window_end"] = resp["window_end"]
        plan["next_primary_month"] = resp["next_primary_month"]
        plan["next_backup_month"] = resp["next_backup_month"]
        measured_rate = estimate_account_weekly_rate(account_state, today)
        try:
            current_bal = max(0, int(account_state.get("last_known_points") or 0))
        except (TypeError, ValueError):
            current_bal = 0
        aim_dt = date.fromisoformat(resp["aim_date"])
        req_rate, _ = adaptive_planner.required_weekly_rate(
            max(0, target_points - current_bal), today, aim_dt
        )
        plan["measured_weekly_rate_points"] = measured_rate
        plan["required_weekly_rate_points"] = req_rate
        plan["minimum_required_weekly_rate_points"] = req_rate
        if current_bal >= target_points:
            plan["capacity_status"] = "TARGET_REACHED"
        elif measured_rate is None:
            plan["capacity_status"] = "UNMEASURED"
        elif req_rate is not None and measured_rate >= req_rate:
            plan["capacity_status"] = "ON_TRACK"
        else:
            plan["capacity_status"] = "BELOW_REQUIRED_PACE"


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


def redact_evidence(text: str) -> str:
    """Keep a killed run's words without letting a secret ride along."""
    cleaned = re.sub(r"(\?[^ \t\r\n\"']*)", "?[REDACTED]", text)
    for env_var in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
        value = os.getenv(env_var, "").strip()
        if value and len(value) > 4:
            cleaned = cleaned.replace(value, "[REDACTED]")
    for name, value in os.environ.items():
        if name.startswith("MI_STORAGE_STATE") and len(value or "") > 20:
            cleaned = cleaned.replace(value, "[REDACTED]")
    return cleaned


def save_timeout_evidence(account_id: int, timestamp: str, exc) -> None:
    """Keep the killed account's last words, so a timeout can be explained."""
    chunks = []
    stage_file = ARTIFACTS_DIR / "stage.txt"
    try:
        if stage_file.exists():
            chunks.append("stage: " + stage_file.read_text(encoding="utf-8").strip())
    except OSError:
        pass
    for name in ("stdout", "stderr"):
        raw = getattr(exc, name, None)
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", "replace")
        if isinstance(raw, str) and raw.strip():
            chunks.append(f"{name}:\n{redact_evidence(raw)[-4000:]}")
    if not chunks:
        return
    try:
        MANAGER_ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
        destination = MANAGER_ARTIFACTS_DIR / f"account-{account_id:02d}-{timestamp}-timeout.txt"
        destination.write_text("\n".join(chunks)[-8000:], encoding="utf-8")
    except OSError as write_exc:
        print(f"[{account_display_name(account_id)}] Timeout evidence warning: {type(write_exc).__name__}")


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

    source_stage = ARTIFACTS_DIR / "stage.txt"
    if source_stage.exists() and file_signature(source_stage) != previous_diag_signature:
        try:
            shutil.copy2(
                source_stage,
                MANAGER_ARTIFACTS_DIR / f"account-{account_id:02d}-{timestamp}-stage.txt",
            )
        except OSError:
            pass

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
    # Remove all account-specific credentials and platform tokens from the child process.
    # It receives only one account session via MI_STORAGE_STATE_B64.
    for key in list(child_env):
        if (
            key.startswith("MI_STORAGE_STATE_ACCOUNT")
            or key.startswith("ENABLE_DAILY_CLAIM_ACCOUNT")
            or key in {"GITHUB_TOKEN", "GH_TOKEN", "MANAGER_GIT_PUSH_TOKEN"}
        ):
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
    """Theoretical reference helper only; never used by live fixed scheduling."""
    if target_points <= 0 or full_cycle_months <= 0:
        raise ValueError("target_points and full_cycle_months must be positive")
    next_month = add_months(date(anchor_date.year, anchor_date.month, 1), full_cycle_months)
    month_after = add_months(next_month, 1)
    last_day = (month_after - timedelta(days=1)).day
    anniversary = date(next_month.year, next_month.month, min(anchor_date.day, last_day))
    full_cycle_days = max(1, (anniversary - anchor_date).days)
    remaining = max(0, target_points - max(0, int(current_balance)))
    required_days = (remaining * full_cycle_days + target_points - 1) // target_points
    return anchor_date + timedelta(days=required_days), full_cycle_days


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
    mi_points_ledger.refresh_estimated_point_lot_inventory(
        account_state, as_of=observation_date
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


def _mark_streak_reconciliation_needs_review(
    account_state: dict[str, Any],
    record: dict[str, Any],
    *,
    stage: str,
    error: ValueError,
    has_signed_today: bool | None,
    streak_days: int | None,
    observed_at: str | None,
) -> dict[str, Any]:
    """Preserve raw Xiaomi evidence and hold this account after a streak validator error."""
    pending = {
        "status": "NEEDS_REVIEW",
        "stage": stage,
        "source": "rewardcenter_api",
        "has_signed_today": has_signed_today,
        "streak_days": streak_days,
        "observed_at": observed_at,
        "error_type": type(error).__name__,
        "error": str(error)[:500],
    }
    account_state["streak_reconciliation_status"] = "NEEDS_REVIEW"
    account_state["streak_reconciliation_pending"] = dict(pending)
    record["streak_reconciliation_status"] = "NEEDS_REVIEW"
    record["streak_reconciliation_pending"] = dict(pending)
    record["streak_reconciliation_needs_review"] = True
    print(
        f"[{record.get('label', 'Account')}] WARNING: streak reconciliation needs review "
        f"at {stage}; raw Xiaomi evidence is retained and future claims are held. "
        f"{type(error).__name__}: {error}"
    )
    return {
        "conflict": False,
        "conflict_resolved": False,
        "reconciliation_needs_review": True,
        "pending_observation": dict(pending),
    }


def _reconcile_live_streak_observation_safely(
    account_state: dict[str, Any],
    record: dict[str, Any],
    *,
    has_signed_today: bool,
    streak_days: int,
    observed_at: str,
) -> dict[str, Any]:
    """Keep a validator ValueError local to one account and retain its raw API evidence."""
    try:
        result = streak_memory.reconcile_live_streak_observation(
            account_state,
            has_signed_today=has_signed_today,
            streak_days=streak_days,
            observed_at=observed_at,
        )
    except ValueError as exc:
        return _mark_streak_reconciliation_needs_review(
            account_state,
            record,
            stage="live_api_observation",
            error=exc,
            has_signed_today=has_signed_today,
            streak_days=streak_days,
            observed_at=observed_at,
        )
    if not result.get("conflict"):
        account_state.pop("streak_reconciliation_status", None)
        account_state.pop("streak_reconciliation_pending", None)
        record.pop("streak_reconciliation_status", None)
        record.pop("streak_reconciliation_pending", None)
        record.pop("streak_reconciliation_needs_review", None)
    return result


def _record_weekly_bonus_safely(
    account_state: dict[str, Any],
    record: dict[str, Any],
    **bonus_args: Any,
) -> dict[str, Any] | None:
    """Do not let a weekly-bonus validation error abort the remaining accounts."""
    try:
        return streak_memory.record_verified_weekly_bonus(account_state, **bonus_args)
    except ValueError as exc:
        return _mark_streak_reconciliation_needs_review(
            account_state,
            record,
            stage="post_claim_weekly_bonus",
            error=exc,
            has_signed_today=account_state.get("xiaomi_has_signed_today"),
            streak_days=account_state.get("xiaomi_streak_days"),
            observed_at=(
                str(account_state.get("xiaomi_streak_observed_at"))
                if account_state.get("xiaomi_streak_observed_at") else None
            ),
        )


HTTP_ONLY_MODE = env_bool("MANAGER_HTTP_ONLY", False)
HTTP_CLAIM_REPORT_FILE = ROOT / "data" / "api_claim_report.json"

# Only an already-verified verdict may stand in for the browser. Read failures,
# unconfirmed claims and missing cookies all go to the browser instead.
HTTP_ONLY_VERDICTS: dict[str, tuple[str, str]] = {
    "CLAIMED_VERIFIED": ("DAILY_CLAIM_VERIFIED_POINTS_INCREASED", "HTTP_CLAIM_VERIFIED"),
    "SKIPPED_ALREADY_SIGNED": ("ALREADY_CLAIMED_NO_ACTION", "HTTP_ALREADY_SIGNED_TODAY"),
    "SKIPPED_PACE_PAUSE": ("SKIPPED_PACING_WAIT", "HTTP_PACE_PAUSE"),
}


def https_claim_report_for(today: date) -> dict[str, Any] | None:
    """Return today's HTTPS claim report, or None when there is none for today.

    One loader for both readers below, so the "is this report today's?" rule
    cannot drift between what the run *does* and what the report *says*.
    """
    try:
        report = json.loads(HTTP_CLAIM_REPORT_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(report, dict):
        return None
    if _timestamp_to_ist_date(report.get("generated_utc"), default_tz=timezone.utc) != today:
        return None
    return report


def https_claim_verdicts(today: date) -> dict[int, str]:
    """Per-account verdict from today's HTTPS claim report; {} when there is none.

    Labels only: this never changes what a run does, only what the daily report
    says happened. An account skipped because the HTTPS claim already signed it
    today is a claim, not a "reused state" no-op.
    """
    report = https_claim_report_for(today)
    if report is None:
        return {}
    verdicts: dict[int, str] = {}
    for entry in report.get("accounts") or []:
        if not isinstance(entry, dict):
            continue
        account_id = entry.get("account")
        verdict = str(entry.get("verdict") or "").strip()
        if type(account_id) is int and verdict:
            verdicts[account_id] = verdict
    return verdicts


def http_only_record(account_id: int, today: date) -> dict[str, Any] | None:
    """Rebuild one account's result from the HTTPS claim report, without a browser.

    Returns None when the report cannot answer for this account today, so the
    caller starts the browser instead of guessing.
    """
    report = https_claim_report_for(today)
    if report is None:
        return None
    generated_utc = report.get("generated_utc")
    generated_utc = (
        str(generated_utc).strip() if isinstance(generated_utc, str) and str(generated_utc).strip() else None
    )

    entry = next(
        (
            item
            for item in report.get("accounts") or []
            if isinstance(item, dict) and item.get("account") == account_id
        ),
        None,
    )
    if entry is None:
        return None

    mapped = HTTP_ONLY_VERDICTS.get(str(entry.get("verdict") or ""))
    if mapped is None:
        return None
    result, reason = mapped

    after = entry.get("after") if isinstance(entry.get("after"), dict) else {}
    before = entry.get("before") if isinstance(entry.get("before"), dict) else {}
    status = after.get("status") if isinstance(after.get("status"), dict) else {}
    after_points = claim_state_recorder.wallet_points(after.get("points"))
    before_points = claim_state_recorder.wallet_points(before.get("points"))
    signed_today = status.get("has_signed_today")
    streak = status.get("streak")
    pace = entry.get("pace") if isinstance(entry.get("pace"), dict) else {}
    # The report is the evidence, so the record carries the report's own
    # timestamp. Stamping it with the wall clock let a report generated
    # yesterday be recorded as if it had been generated now.
    observed_at = generated_utc or datetime.now(timezone.utc).isoformat(timespec="seconds")

    return {
        "result": result,
        "decision_reason": reason,
        "browser_launched": False,
        "exit_code": 0,
        "before_points": before_points,
        "after_points": after_points,
        "known_points": after_points if after_points is not None else before_points,
        "claim_confirmed_at": observed_at if result == "DAILY_CLAIM_VERIFIED_POINTS_INCREASED" else None,
        "xiaomi_has_signed_today": signed_today if isinstance(signed_today, bool) else None,
        "xiaomi_streak_days": streak if type(streak) is int else None,
        "xiaomi_streak_source": "rewardcenter_api",
        "xiaomi_streak_observed_at": observed_at,
        "paced_claim_safety_decision": pace.get("reason"),
        "balance_observation_provenance": "https_claim_report",
        # A date, as the field name says. It held a UTC timestamp before, which
        # no date comparison downstream could ever match.
        "balance_observed_ist_date": today.isoformat(),
        "diagnostic_artifact": None,
        "finished_utc": observed_at,
    }


def stamp_account_attempt(
    account_state: dict[str, Any],
    *,
    result: str,
    started_utc: str,
    exit_code: int | None = 0,
    enabled: bool | None = None,
) -> None:
    """Record what the last attempt was, on every path that produces a record.

    Written on 2027-01-02. All nine accounts had claimed on 1 and 2 January -
    their balances, ledger events and HTTPS claim reports all said so - while
    `last_attempt_utc` still read 2026-12-31T12:35:45Z. The browser path was the
    only writer, and every run since had finished without launching a browser:
    signed earlier today, secret missing, or claims disabled. The state therefore
    contradicted itself, showing yesterday's attempt beside today's points.
    """
    if not isinstance(account_state, dict):
        return
    account_state["last_attempt_utc"] = started_utc
    account_state["last_result"] = result
    account_state["last_exit_code"] = exit_code
    if enabled is not None:
        account_state["claims_enabled"] = bool(enabled)


def signed_today_reuse_result(
    account_state: dict[str, Any],
    account_id: int,
    *,
    configured: bool,
    enabled: bool,
) -> dict[str, Any]:
    """The record for an account the HTTPS claim already signed today.

    It is a real attempt - the run verified the account before deciding to do
    nothing - so it stamps the account. Leaving the stamp out was what let
    `last_attempt_utc` fall a day behind while the wallet moved.
    """
    known_balance = (
        account_state.get("last_known_points")
        if isinstance(account_state, dict) else None
    )
    started_utc = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    result: dict[str, Any] = {
        "account_id": account_id,
        "label": account_display_name(account_id),
        "configured": bool(configured),
        "enabled": enabled,
        "mode": "skip",
        "started_utc": started_utc,
        "exit_code": 0,
        "result": "ALREADY_CLAIMED_NO_ACTION",
        "browser_launched": False,
        "before_points": known_balance,
        "after_points": known_balance,
        "known_points": known_balance,
        "decision_reason": "FRESH_SIGNED_TODAY_STATE_REUSED",
    }
    stamp_account_attempt(
        account_state,
        result=result["result"],
        started_utc=started_utc,
        exit_code=0,
        enabled=enabled,
    )
    return result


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
        stamp_account_attempt(
            account_state,
            result=record["result"],
            started_utc=record["started_utc"],
            exit_code=0,
            enabled=enabled,
        )
        print(f"[{label}] Skipped: GitHub secret MI_STORAGE_STATE_ACCOUNT{account_id}_B64 is not configured.")
        return record
    if not enabled and mode == "claim":
        record["result"] = "SKIPPED_CLAIMS_DISABLED"
        stamp_account_attempt(
            account_state,
            result=record["result"],
            started_utc=record["started_utc"],
            exit_code=0,
            enabled=enabled,
        )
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
        decision_reason == "WEEKLY_PACE_DAILY_CLAIM"
        or decision_reason == "SIXTH_DAY_CLAIM_COMMIT_TO_SEVENTH_DAY"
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
    http_record = http_only_record(account_id, datetime.now(IST).date()) if HTTP_ONLY_MODE else None
    if http_record is None and HTTP_ONLY_MODE:
        print(f"[{label}] The HTTPS report cannot answer for this account; starting the browser.")
    if http_record is None:
        print(f"[{label}] Starting {mode} run. Claims enabled: {enabled}.")

    if http_record is not None:
        record.update(http_record)
        print(
            f"[{label}] HTTPS-only run: {record['result']} "
            f"({record.get('known_points')} Mi Points). The browser was not started."
        )
    else:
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
        except subprocess.TimeoutExpired as exc:
            record["exit_code"] = 124
            record["result"] = "ERROR_ACCOUNT_TIMEOUT"
            print(f"[{label}] ERROR: account run exceeded {timeout_seconds} seconds and was stopped.")
            # A killed account used to leave nothing behind, so the reason it hung
            # was unknowable. Keep whatever it managed to say.
            save_timeout_evidence(account_id, timestamp, exc)
        except Exception as exc:
            record["exit_code"] = 1
            record["result"] = f"ERROR_{type(exc).__name__}"
            print(f"[{label}] ERROR launching claim.py: {type(exc).__name__}.")

    # claim.py reuses artifacts/diagnostic.txt. Copy it immediately, before the
    # next account subprocess can replace it.
    copied_diag = (
        None
        if http_record is not None
        else copy_run_artifacts(account_id, timestamp, previous_screenshots, previous_diag_signature)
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
        record["browser_channel"] = diagnostic.get("browser_channel")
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
    stamp_account_attempt(
        previous,
        result=record["result"],
        started_utc=record["started_utc"],
        exit_code=record["exit_code"],
        enabled=enabled,
    )
    previous["browser_channel"] = record.get("browser_channel")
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
        if (
            previous.get("xiaomi_signed_dates")
            and not isinstance(
                (previous.get(streak_memory.STREAK_MEMORY_KEY) or {}).get("legacy_migration"),
                dict,
            )
        ):
            streak_memory.migrate_legacy_signed_dates(previous)
        recon = _reconcile_live_streak_observation_safely(
            previous,
            record,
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
            credit_result = mi_points_ledger.record_verified_daily_fire_credit(
                previous,
                credited_on=ledger_day,
                before_points=int(record["before_points"]),
                after_points=int(record["after_points"]),
                credited_at=valid_credited_at,
                result_name=str(record["result"]),
                expected_credit_points=record.get("expected_daily_fire_credit_points"),
                observed_at=health_observed_at,
            )
            if isinstance(credit_result, dict) and credit_result.get("recorded"):
                # A bonus that posts in two parts, or any credit that lands
                # between runs, shows up only as a seam between this claim and
                # the previous one. File it while the numbers are still here.
                mi_points_ledger.record_unfiled_credit_gap(previous)
            if observed_balance_delta is not None and observed_balance_delta != run_points_delta:
                mi_points_ledger.record_unattributed_balance_change(
                    previous,
                    observed_on=ledger_day,
                    delta_points=observed_balance_delta - run_points_delta,
                    reason="Saved-balance change differed from the verified claim-window delta",
                    balance_after_observation=known_points,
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
            balance_after_observation=known_points,
        )

    # Only verified +10/+110 claim events after the latest unexplained movement
    # can advance its two-consecutive-day settlement window. Run this after
    # recording today's possible adjustment so an unusual same-day delta can
    # never validate itself.
    pending_balance_reconciliation = (
        previous.get(mi_points_ledger.LEDGER_KEY, {}).get("pending_balance_reconciliation")
        if isinstance(previous.get(mi_points_ledger.LEDGER_KEY), dict)
        else None
    )
    if isinstance(pending_balance_reconciliation, dict):
        record["balance_reconciliation"] = (
            mi_points_ledger.reconcile_pending_balance_movement(previous)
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
            _record_weekly_bonus_safely(
                previous,
                record,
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
            weekly_pace = previous.get("weekly_pace")
            if isinstance(weekly_pace, dict):
                weekly_pace["forced_seventh_day_overrides"] = int(
                    weekly_pace.get("forced_seventh_day_overrides", 0)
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


def _telegram_png_dimensions_valid(photo_png: bytes) -> bool:
    """Validate PNG header and the Bot API's photo dimension constraints."""
    if not isinstance(photo_png, bytes) or len(photo_png) < 24:
        return False
    if not photo_png.startswith(b"\x89PNG\r\n\x1a\n"):
        return False
    width = int.from_bytes(photo_png[16:20], "big")
    height = int.from_bytes(photo_png[20:24], "big")
    return (
        width > 0
        and height > 0
        and width + height <= 10_000
        and max(width, height) <= 20 * min(width, height)
    )


def _telegram_api_request_payload(
    request: urllib.request.Request,
    *,
    timeout: int,
    max_429_retries: int = 2,
    max_retry_after_seconds: int = 120,
) -> dict[str, Any] | None:
    """Perform one Bot API request, respecting explicit flood-control retry_after."""
    for attempt in range(max_429_retries + 1):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read().decode("utf-8", errors="replace")
                payload = json.loads(raw)
                if (
                    200 <= response.status < 300
                    and isinstance(payload, dict)
                    and payload.get("ok") is True
                ):
                    return payload

                error_code = payload.get("error_code") if isinstance(payload, dict) else None
                parameters = payload.get("parameters", {}) if isinstance(payload, dict) else {}
                retry_after = parameters.get("retry_after") if isinstance(parameters, dict) else None
                if error_code == 429:
                    wait_seconds = retry_after if type(retry_after) is int else 1
                    if (
                        attempt < max_429_retries
                        and 0 <= wait_seconds <= max_retry_after_seconds
                    ):
                        time.sleep(max(1, wait_seconds))
                        continue
                description = payload.get("description", "unsuccessful Bot API response") if isinstance(payload, dict) else "invalid Bot API response"
                print(f"Telegram Bot API warning: HTTP {response.status}; {description}.")
                return None

        except urllib.error.HTTPError as exc:
            raw = b""
            try:
                raw = exc.read()
            except Exception:
                pass
            try:
                payload = json.loads(raw.decode("utf-8", errors="replace")) if raw else {}
            except (TypeError, ValueError):
                payload = {}
            parameters = payload.get("parameters", {}) if isinstance(payload, dict) else {}
            retry_after = parameters.get("retry_after") if isinstance(parameters, dict) else None
            error_code = payload.get("error_code", exc.code) if isinstance(payload, dict) else exc.code
            if error_code == 429:
                wait_seconds = retry_after if type(retry_after) is int else 1
                if (
                    attempt < max_429_retries
                    and 0 <= wait_seconds <= max_retry_after_seconds
                ):
                    time.sleep(max(1, wait_seconds))
                    continue
            description = payload.get("description", str(exc)) if isinstance(payload, dict) else str(exc)
            print(f"Telegram Bot API warning: HTTP {exc.code}; {description}.")
            return None
        except Exception as exc:
            # Do not retry ambiguous network failures: Telegram may already have
            # accepted the message before the connection failed, and retrying can
            # create a duplicate report.
            print(f"Telegram Bot API connection warning: {type(exc).__name__}.")
            return None

    print("Telegram Bot API warning: flood-control retries exhausted.")
    return None


def send_telegram(message: str) -> bool:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("Telegram manager summary skipped: Telegram credentials are not configured.")
        return False
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    body_values = {"chat_id": chat_id, "text": message, "disable_web_page_preview": "true"}
    if any(marker in message for marker in ("<b>", "</b>", "<i>", "</i>")):
        body_values["parse_mode"] = "HTML"
    body = urllib.parse.urlencode(body_values).encode()
    request = urllib.request.Request(url, data=body, method="POST")
    return _telegram_api_request_payload(request, timeout=20) is not None


def send_telegram_photo(
    photo_png: bytes,
    *,
    filename: str = "xiaomi-report-table.png",
    caption: str | None = None,
) -> bool:
    """Send a rendered PNG table through Telegram sendPhoto multipart upload."""
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("Telegram manager photo skipped: Telegram credentials are not configured.")
        return False
    if (
        not _telegram_png_dimensions_valid(photo_png)
        or len(photo_png) > 10 * 1024 * 1024
    ):
        print("Telegram manager photo warning: invalid PNG, dimensions, or file size.")
        return False
    if caption is not None and len(caption) > 1024:
        print("Telegram manager photo warning: caption exceeds Telegram's 1024-character limit.")
        return False

    safe_filename = os.path.basename(filename).replace('"', "_").replace("\r", "").replace("\n", "")
    boundary = f"----XiaomiRewards{uuid.uuid4().hex}"
    boundary_bytes = boundary.encode("ascii")
    parts = [
        b"--" + boundary_bytes + b"\r\n",
        b'Content-Disposition: form-data; name="chat_id"\r\n\r\n',
        chat_id.encode("utf-8") + b"\r\n",
    ]
    if caption:
        parts.extend([
            b"--" + boundary_bytes + b"\r\n",
            b'Content-Disposition: form-data; name="caption"\r\n\r\n',
            caption.encode("utf-8") + b"\r\n",
        ])
    parts.extend([
        b"--" + boundary_bytes + b"\r\n",
        (
            f'Content-Disposition: form-data; name="photo"; filename="{safe_filename}"\r\n'
            "Content-Type: image/png\r\n\r\n"
        ).encode("utf-8"),
        photo_png,
        b"\r\n--" + boundary_bytes + b"--\r\n",
    ])
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendPhoto",
        data=b"".join(parts),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    return _telegram_api_request_payload(request, timeout=30) is not None



def send_telegram_document(
    document_png: bytes,
    *,
    filename: str = "xiaomi-six-section-daily-report-HD.png",
    caption: str | None = None,
) -> bool:
    """Send the original lossless HD report PNG as a Telegram document."""
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("Telegram manager HD document skipped: Telegram credentials are not configured.")
        return False
    if (
        not isinstance(document_png, bytes)
        or len(document_png) < 24
        or not document_png.startswith(b"\x89PNG\r\n\x1a\n")
        or len(document_png) > 49_000_000
        or int.from_bytes(document_png[16:20], "big") <= 0
        or int.from_bytes(document_png[20:24], "big") <= 0
    ):
        print("Telegram manager HD document warning: invalid PNG or file size (maximum 49 MB).")
        return False
    if caption is not None and len(caption) > 1024:
        print("Telegram manager HD document warning: caption exceeds Telegram's 1024-character limit.")
        return False

    safe_filename = os.path.basename(filename).replace('"', "_").replace("\r", "").replace("\n", "")
    boundary = f"----XiaomiRewards{uuid.uuid4().hex}"
    boundary_bytes = boundary.encode("ascii")
    parts = [
        b"--" + boundary_bytes + b"\r\n",
        b'Content-Disposition: form-data; name="chat_id"\r\n\r\n',
        chat_id.encode("utf-8") + b"\r\n",
    ]
    if caption:
        parts.extend([
            b"--" + boundary_bytes + b"\r\n",
            b'Content-Disposition: form-data; name="caption"\r\n\r\n',
            caption.encode("utf-8") + b"\r\n",
        ])
    parts.extend([
        b"--" + boundary_bytes + b"\r\n",
        (
            f'Content-Disposition: form-data; name="document"; filename="{safe_filename}"\r\n'
            "Content-Type: image/png\r\n\r\n"
        ).encode("utf-8"),
        document_png,
        b"\r\n--" + boundary_bytes + b"--\r\n",
    ])
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendDocument",
        data=b"".join(parts),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    return _telegram_api_request_payload(request, timeout=60) is not None

def _parse_gap_values(raw: str) -> list[int]:
    values: list[int] = []
    for part in raw.split(","):
        token = part.strip()
        if not token:
            continue
        if "-" in token:
            lo_s, hi_s = token.split("-", 1)
            lo = int(lo_s.strip())
            hi = int(hi_s.strip())
            if lo > 0 and hi >= lo:
                values.extend(range(lo, hi + 1))
        else:
            val = int(token)
            if val > 0:
                values.append(val)
    return values


def _resolve_inter_account_gaps() -> tuple[list[int], int]:
    """Return (gap_choices, unit_seconds), defaulting to random 10-15 seconds."""
    default_seconds = [10, 11, 12, 13, 14, 15]
    raw_seconds = os.getenv("MANAGER_GAP_SECONDS")
    if raw_seconds is not None and raw_seconds.strip():
        try:
            parsed = _parse_gap_values(raw_seconds)
            if parsed:
                return parsed, 1
        except ValueError:
            pass
        return default_seconds, 1
    raw_minutes = os.getenv("MANAGER_GAP_MINUTES")
    if raw_minutes is not None and raw_minutes.strip():
        try:
            parsed = _parse_gap_values(raw_minutes)
            if parsed:
                return parsed, 60
        except ValueError:
            pass
    return default_seconds, 1


def wait_between_accounts(
    gaps: list[int],
    next_account_label: str,
    *,
    unit_seconds: int = 60,
) -> int | None:
    """Actually pause between configured account runs using the selected gap.

    The caller invokes this only when another configured account remains, so
    no delay is added after the final account. Invalid/non-positive values are
    ignored rather than causing a zero or negative sleep.
    """
    valid_gaps = [gap for gap in gaps if isinstance(gap, int) and gap > 0]
    if not valid_gaps or unit_seconds <= 0:
        return None
    gap_value = random.choice(valid_gaps)
    unit_label = "seconds" if unit_seconds == 1 else "minutes"
    print(f"Waiting {gap_value} {unit_label} before starting {next_account_label}.")
    time.sleep(gap_value * unit_seconds)
    return gap_value


def add_months(first_day: date, months: int) -> date:
    """Return the first day of the month offset from first_day."""
    month_index = first_day.year * 12 + (first_day.month - 1) + months
    return date(month_index // 12, month_index % 12 + 1, 1)


def account_balance_verification_fact(
    account_state: dict[str, Any], today: date
) -> tuple[int | None, date | None, bool, bool]:
    """Return (raw_balance, observed_on, is_fresh_within_window, unattributed_decrease)."""
    if not isinstance(account_state, dict):
        return None, None, False, False
    raw = account_state.get("last_known_points")
    bal = raw if type(raw) is int and raw >= 0 else None
    observed_on = points_balance_observed_on(account_state)
    age = (today - observed_on).days if observed_on is not None else None
    fresh = (
        bal is not None
        and observed_on is not None
        and age is not None
        and -1 <= age <= adaptive_planner.STALE_BALANCE_MAX_DAYS
    )
    unattributed = mi_points_ledger.has_unattributed_decrease_without_redemption(
        account_state, today=today
    )
    return bal, observed_on, fresh, unattributed


def migrate_manager_state(state: dict[str, Any], today: date) -> dict[str, Any]:
    """Safely migrate legacy state into fixed Layer 1 rotation + Layer 2 weekly pace config.

    Preserves all nine account records, unfinished streak commitments
    (``xiaomi_seventh_day_commitment_date``), streak memory, override counters,
    balances, histories, and Mi Points ledgers without resetting streaks.
    """
    preserved_overrides: dict[int, int] = {}
    accounts = state.setdefault("accounts", {})
    for account_id in ACCOUNT_IDS:
        acc_state = accounts.setdefault(str(account_id), {})
        if not isinstance(acc_state, dict):
            acc_state = {}
            accounts[str(account_id)] = acc_state
        acc_state["label"] = account_display_name(account_id)
        # Rebuild dated expiry estimates from retained daily wallet snapshots.
        # Any opening/gap balance without an observed earning date stays explicitly
        # untracked and cannot be assigned a fabricated expiry.
        mi_points_ledger.refresh_estimated_point_lot_inventory(
            acc_state, as_of=today
        )
        old_adaptive = acc_state.pop("adaptive_pacing", None)
        if isinstance(old_adaptive, dict):
            try:
                ov = int(old_adaptive.get("forced_seventh_day_overrides", 0))
            except (TypeError, ValueError):
                ov = 0
            if ov > 0:
                preserved_overrides[account_id] = ov

    state["monthly_rotation_config"] = {
        "version": 1,
        "start_year": fixed_rotation.ROTATION_START_YEAR,
        "start_month": fixed_rotation.ROTATION_START_MONTH,
        "start_key": fixed_rotation.ROTATION_START_KEY,
        "order_account_ids": list(fixed_rotation.ROTATION_ACCOUNT_IDS),
        "order_labels": [
            fixed_rotation.account_display_name(aid)
            for aid in fixed_rotation.ROTATION_ACCOUNT_IDS
        ],
        "target_points": fixed_rotation.TARGET_POINTS,
        "target_aim_day": fixed_rotation.TARGET_AIM_DAY,
        "target_window_days": fixed_rotation.TARGET_WINDOW_DAYS,
        "mode": "fixed_cyclical",
    }
    adaptive_planner.ensure_weekly_pace_review(state, today)
    for account_id in ACCOUNT_IDS:
        wp = ensure_account_adaptive_plan(
            state, account_id, today, positive_int_env("TARGET_POINTS", 5000)
        )
        if account_id in preserved_overrides and "forced_seventh_day_overrides" not in wp:
            wp["forced_seventh_day_overrides"] = preserved_overrides[account_id]

    # Retire obsolete dynamic DP planner keys idempotently.
    state.pop("fleet_plan_comparison", None)
    state.pop("displaced_account_id", None)
    state.pop("displaced_slot_month", None)
    state.pop("next_month_candidate", None)
    state.pop("backup_active", None)
    state.pop("backup_reason", None)
    state.pop("backup_activated_on", None)
    state["calendar_version"] = 7
    state["retired_legacy_planner"] = True
    return state


def initialize_account_schedule(
    state: dict[str, Any], today: date, fallback_points_per_week: int = 170
) -> dict[str, Any]:
    """Initialize each account's deterministic Layer 1 responsibility schedule."""
    migrate_manager_state(state, today)
    schedule = state.setdefault("account_schedule", {})
    if not isinstance(schedule, dict):
        schedule = {}
        state["account_schedule"] = schedule
    target_points = positive_int_env("TARGET_POINTS", 5000)
    update_fixed_monthly_rotation(state, today, target_points=target_points)
    refresh_pacing_schedule(
        state, schedule, today, target_points, fallback_points_per_week
    )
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
            f"earning rate unverified (requires {MIN_PACE_OBSERVATION_DAYS}d history)",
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


def update_fixed_monthly_rotation(
    state: dict[str, Any],
    today: date,
    target_points: int = 5000,
) -> dict[str, Any]:
    """Compute deterministic Layer 1 fixed monthly rotation schedule for 12+ months."""
    schedule = state.setdefault("account_schedule", {})
    if not isinstance(schedule, dict):
        schedule = {}
        state["account_schedule"] = schedule

    for account_id in ROTATION_ACCOUNT_IDS:
        resp = fixed_rotation.next_responsibility_month(
            account_id, today, target_points=target_points
        )
        schedule[str(account_id)] = {
            "target_ready_month": resp["responsibility_month"],
            "target_ready_role": resp["responsibility_role"],
            "target_ready_date": resp["aim_date"],
            "target_window_start": resp["window_start"],
            "target_window_end": resp["window_end"],
            "next_primary_month": resp["next_primary_month"],
            "next_backup_month": resp["next_backup_month"],
        }

    current_slot = fixed_rotation.evaluate_monthly_slot_execution(
        today.year,
        today.month,
        state,
        today,
        account_operational_fn=account_operational_health,
        account_verification_fn=account_session_verification_status,
        account_balance_fact_fn=account_balance_verification_fact,
        target_points=target_points,
    )
    upcoming_schedule = fixed_rotation.build_rotation_schedule_summary(
        state,
        today,
        account_operational_fn=account_operational_health,
        account_verification_fn=account_session_verification_status,
        account_balance_fact_fn=account_balance_verification_fact,
        target_points=target_points,
        months_ahead=12,
    )
    state["calendar_version"] = 7
    state["monthly_rotation_schedule"] = upcoming_schedule
    state["annual_calendar"] = upcoming_schedule
    state["current_monthly_slot"] = current_slot
    state["calendar_last_recalculated_on"] = today.isoformat()
    return current_slot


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
    "CDN_ACCESS_DENIED_403",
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
        elif result_name == "CDN_ACCESS_DENIED_403":
            title = "Xiaomi edge blocked the request (Akamai 403)"
            action = "Xiaomi edge blocked the request (Akamai 403). Session is fine; nothing was clicked."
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
        elif (
            snapshot_gate == "BALANCE_UNAVAILABLE_HOLD"
            and result_name != "BALANCE_UNAVAILABLE_HOLD"
            and not title
        ):
            # Only report the unreadable balance when nothing harder was already
            # raised for this account. A 403 also blinds the balance read, and
            # reporting it twice doubles the apparent severity of one fault.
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

    # Alert if Layer 1 active monthly slot is blocked or running on designated backup.
    current_slot = state.get("current_monthly_slot")
    if isinstance(current_slot, dict) and current_slot.get("rotation_started"):
        slot_month = str(current_slot.get("month") or "current")
        slot_status = str(current_slot.get("slot_status") or "")
        primary_label = str(current_slot.get("primary_label") or "")
        backup_label = str(current_slot.get("backup_label") or "")
        if slot_status == "BLOCKED":
            issues.append({
                "account_id": 0,
                "label": "FLEET",
                "title": f"Fixed monthly slot {slot_month} is operationally blocked",
                "action": (
                    f"Both designated Primary ({primary_label}) and Backup ({backup_label}) "
                    "for this fixed rotation month have operational blockers. Restore session/claims "
                    "on Primary or Backup."
                ),
                "fingerprint": f"FIXED_SLOT_BLOCKED|{slot_month}|{primary_label}|{backup_label}",
            })
        elif slot_status == "BACKUP_ACTIVATED":
            issues.append({
                "account_id": 0,
                "label": "FLEET",
                "title": f"Fixed monthly slot {slot_month} running on Backup {backup_label}",
                "action": (
                    f"Primary {primary_label} has an operational blocker "
                    f"({', '.join(current_slot.get('backup_activation_reason') or [])}); "
                    f"designated Backup {backup_label} is active without changing future months."
                ),
                "fingerprint": f"FIXED_SLOT_BACKUP_ACTIVE|{slot_month}|{primary_label}|{backup_label}",
            })

    # Alert when an account misses its own fixed-rotation Day-14 window while below 5,000.
    for account_id in ROTATION_ACCOUNT_IDS:
        account_state = accounts.get(str(account_id), {})
        wp = account_state.get("weekly_pace") if isinstance(account_state, dict) else None
        if not isinstance(wp, dict):
            continue
        if wp.get("status") == "AT_RISK" and wp.get("overdue_past_deadline"):
            slot_month = str(wp.get("responsibility_month") or "unknown")
            remaining = int(wp.get("remaining_points") or 0)
            issues.append({
                "account_id": account_id,
                "label": account_display_name(account_id),
                "title": "Fixed monthly slot is overdue / in recovery",
                "action": (
                    f"Assigned slot {slot_month} passed Day 14 with {remaining:,} pts remaining. "
                    "Keep slot assigned in recovery at full daily check-in pace."
                ),
                "fingerprint": f"FIXED_SLOT_OVERDUE|{slot_month}|{remaining}",
            })
    return issues


def format_manager_issue_alert(issues: list[dict[str, Any]]) -> str:
    """Format one compact alert containing only new actionable account issues."""
    # One account can raise more than one issue: a 403 also blinds the balance read.
    # Count the accounts behind the alert, never the issue rows.
    raw_ids = {str(issue.get("account_id", "0")) for issue in issues}
    count = len(raw_ids - {"0"})
    if count:
        summary = f"{count} account{'s' if count != 1 else ''} need{'s' if count == 1 else ''} attention"
        if "0" in raw_ids:
            summary += " · fleet alert"
    else:
        summary = "Fleet alert"
    lines = [
        "⚠️ XIAOMI ACCOUNT ALERT",
        summary,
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


def telegram_issue_state_key(issue: dict[str, Any], alert_day: str | None = None) -> str:
    """Return a stable key for each distinct fleet or account issue.

    Passing the IST day scopes the key to that day. Without it a problem that
    survives overnight keeps its fingerprint, is treated as already notified,
    and is silenced until it happens to clear.
    """
    account_id = str(issue.get("account_id", "0"))
    fingerprint = str(issue.get("fingerprint", "UNKNOWN"))
    if account_id == "0":
        key = f"fleet:{fingerprint}"
    else:
        key = f"account:{account_id}:{fingerprint}"
    return f"{key}@{alert_day}" if alert_day else key


# A single browser failure is a flap, not a fault. The report still lists it -
# collect_manager_issues() is left untouched - but the phone only buzzes once
# the failure repeats, or when the account's own record already says something
# is wrong with the session. Requiring two consecutive failures is the standard
# answer to noisy checks: one missed page is cheap, a muted channel is not.
FAILURE_ALERT_MIN_CONSECUTIVE = 2
GENERIC_FAILURE_TITLE = "Claim or session check failed"
ALWAYS_LOUD_FAILURE_RESULTS = {"ANDROID_RESTRICTION_DETECTED"}


def issue_has_alert_evidence(issue: dict[str, Any], state: dict[str, Any]) -> bool:
    """True when this issue is confirmed enough to interrupt the owner.

    Every issue other than the generic failure is confirmed by its own nature: a
    logged-out session, a missing secret, an Akamai block, a wallet that does not
    reconcile. Those alert on the first sighting, as they always have.
    """
    if issue.get("title") != GENERIC_FAILURE_TITLE:
        return True
    result_name = str(issue.get("fingerprint") or "").split("|", 1)[0]
    if result_name in ALWAYS_LOUD_FAILURE_RESULTS:
        return True
    accounts = state.get("accounts") if isinstance(state, dict) else None
    account_state = accounts.get(str(issue.get("account_id"))) if isinstance(accounts, dict) else None
    if not isinstance(account_state, dict):
        # No record to judge by: do not invent a reason to stay quiet.
        return True
    health = str(account_state.get("session_health") or "").strip()
    if health and health != "healthy":
        return True
    try:
        failures = int(account_state.get("consecutive_failures") or 0)
    except (TypeError, ValueError):
        failures = 0
    return failures >= FAILURE_ALERT_MIN_CONSECUTIVE


def send_manager_issue_alerts(
    results: list[dict[str, Any]],
    state: dict[str, Any],
    *,
    allow_alerts: bool = True,
) -> bool:
    """Alert immediately on new issues, suppressing repeats until the issue clears.

    ``allow_alerts`` is False for a diagnostic run. A diagnostic run inspects and
    never claims, so a browser failure inside it says nothing about the owner's
    points - but it used to page the phone with "an account needs attention"
    anyway. On 2026-12-31 a test dispatch that crashed on its browser step
    reported VIMAL as failing while VIMAL's own record said healthy, and the
    owner was told to look at an account that had nothing wrong with it.

    The issue state is deliberately left untouched here: a real claim run must
    still be able to alert about the same account, and a diagnostic run that
    swallowed the fingerprint would silence it.
    """
    if not allow_alerts:
        return False
    previous = state.get("telegram_issue_state", {})
    if not isinstance(previous, dict):
        previous = {}
    previous = dict(previous)
    alert_day = datetime.now(IST).date().isoformat()
    # The report keeps every issue; the alert keeps only the confirmed ones.
    current_issues = [
        issue
        for issue in collect_manager_issues(results, state)
        if issue_has_alert_evidence(issue, state)
    ]
    current = {
        telegram_issue_state_key(issue, alert_day): issue["fingerprint"]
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
            previous[telegram_issue_state_key(matching_issue, alert_day)] = legacy_fingerprint

    new_issues = [
        issue for issue in current_issues
        if previous.get(telegram_issue_state_key(issue, alert_day)) != issue["fingerprint"]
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
    """Return yesterday's balance, today's balance, and the one-day net change.

    Both history lists are read instead of picking one. ``balance_history`` holds
    the verified wallet balance per day and is written every run, while
    ``points_history`` is written less often; either can be the one that knows
    today. Days seen in both take the ``balance_history`` value, so the verified
    balance always wins a disagreement.
    """
    by_day: dict[date, int] = {}
    for key in ("points_history", "balance_history"):
        raw_history = account_state.get(key)
        if not isinstance(raw_history, list):
            continue
        for item in raw_history:
            if not isinstance(item, dict):
                continue
            observed_day = _state_date(item.get("date"))
            try:
                points = int(item.get("points"))
            except (TypeError, ValueError):
                continue
            if observed_day is not None and points >= 0:
                # Later sources are more authoritative and overwrite earlier ones.
                by_day[observed_day] = points
    current = by_day.get(today)
    previous = by_day.get(today - timedelta(days=1))
    if current is None:
        return None, None, None
    if previous is None:
        return None, current, None
    return previous, current, current - previous


# ---------------------------------------------------------------------------
# Slot watchdog.
#
# Four slots a day are meant to arrive: two dispatches from cron-job.org and two
# GitHub timers. A slot that never fires leaves no run behind, so the only way
# the owner can learn about it is if the report says so. Every run records the
# slot it belongs to; the report names the four and marks the silent ones.
# ---------------------------------------------------------------------------
SCHEDULED_SLOTS_IST: dict[str, tuple[int, int]] = {
    "00:07": (0, 7),
    "02:07": (2, 7),
    "04:13": (4, 13),
    "06:17": (6, 17),
}
# The repository timers as they are written in the workflow (UTC). The cron
# string is the only reliable name for a timer that arrives hours late.
# `47 0` is the 06:17 backstop added on 2026-12-31; it names the same slot the
# cron-job.org dispatch owns, so the report says "06:17 arrived" whichever of the
# two turned up.
SLOT_CRON_NAMES: dict[str, str] = {
    "47 0 * * *": "06:17",
    "37 20 * * *": "02:07",
    "43 22 * * *": "04:13",
}
# cron-job.org fires within seconds; a wider window would swallow a person's
# manual dispatch, which is not a slot and must never hide a silent one.
SLOT_DISPATCH_WINDOW_MINUTES = 10
SLOT_GRACE_MINUTES = 30
SLOT_VISIT_KEY = "slot_visits"
SLOT_VISIT_DAYS_KEPT = 5


def scheduled_slot_for(
    event_name: Any,
    event_schedule: Any,
    now_ist: datetime,
) -> str | None:
    """Name the slot this run belongs to, or None when nobody scheduled it.

    A GitHub timer says which cron fired in `github.event.schedule`, so a run
    that arrives hours late is still attributed to the right slot. A dispatch
    carries no such field; it is matched by the time it arrives, which is safe
    because cron-job.org fires within seconds and a person pressing the button
    is not a slot.
    """
    event = str(event_name or "").strip().lower()
    schedule = " ".join(str(event_schedule or "").split())
    if event == "schedule":
        return SLOT_CRON_NAMES.get(schedule)
    if event == "workflow_dispatch":
        for slot, (hour, minute) in SCHEDULED_SLOTS_IST.items():
            due = now_ist.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if abs((now_ist - due).total_seconds()) <= SLOT_DISPATCH_WINDOW_MINUTES * 60:
                return slot
    return None


def record_slot_visit(state: dict[str, Any], slot: str | None, now_ist: datetime) -> None:
    """Remember that this slot arrived today. Silent slots write nothing."""
    if not slot or not isinstance(state, dict):
        return
    visits = state.get(SLOT_VISIT_KEY)
    if not isinstance(visits, dict):
        visits = {}
        state[SLOT_VISIT_KEY] = visits
    day_key = now_ist.date().isoformat()
    day_visits = visits.get(day_key)
    if not isinstance(day_visits, dict):
        day_visits = {}
        visits[day_key] = day_visits
    day_visits.setdefault(slot, {"at": now_ist.isoformat(timespec="seconds")})
    for stale in sorted(visits)[:-SLOT_VISIT_DAYS_KEPT]:
        visits.pop(stale, None)


def slot_watchdog_summary(state: dict[str, Any], now_ist: datetime) -> str:
    """How many of today's four slots have arrived, and which one is missing.

    The picture is the only thing the owner reads, so this is written to fit one
    SYSTEM row: "3/4 · 06:17 missed".
    """
    visits = state.get(SLOT_VISIT_KEY) if isinstance(state, dict) else None
    day_visits = visits.get(now_ist.date().isoformat()) if isinstance(visits, dict) else None
    if not isinstance(day_visits, dict):
        day_visits = {}
    arrived: list[str] = []
    missed: list[str] = []
    pending = 0
    for slot, (hour, minute) in SCHEDULED_SLOTS_IST.items():
        due = now_ist.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if slot in day_visits:
            arrived.append(slot)
        elif now_ist >= due + timedelta(minutes=SLOT_GRACE_MINUTES):
            missed.append(slot)
        else:
            pending += 1
    total = len(SCHEDULED_SLOTS_IST)
    head = f"{len(arrived)}/{total}"
    if missed:
        return f"{head} · missed {', '.join(missed)}"
    if pending == total:
        return f"{head} · none due yet"
    return f"{head} · all arrived"


def format_manager_telegram_summary(
    results: list[dict[str, Any]],
    state: dict[str, Any],
    schedule: dict[str, Any],
    today: date,
    mode: str,
    target_points: int,
    next_month_plan: dict[str, Any],
    failures: int,
    slot_summary: str = "",
) -> str:
    """Render a Telegram operations dashboard from verified persisted state only."""
    accounts = state.get("accounts", {}) if isinstance(state, dict) else {}
    if not isinstance(accounts, dict):
        accounts = {}
    configured_by_id: dict[int, dict[str, Any]] = {}
    results_by_id: dict[int, list[dict[str, Any]]] = {}
    for item in results:
        if not isinstance(item, dict) or item.get("account_id") is None:
            continue
        aid = int(item["account_id"])
        results_by_id.setdefault(aid, []).append(item)
        if item.get("configured"):
            configured_by_id[aid] = item
    result_by_id = {
        aid: items[-1] for aid, items in results_by_id.items() if items
    }
    processed_count = sum(
        1 for aid in ROTATION_ACCOUNT_IDS if aid in configured_by_id
    )
    browser_checked_count = sum(
        1
        for aid in ROTATION_ACCOUNT_IDS
        if any(
            isinstance(item, dict) and item.get("browser_launched") is True
            for item in results_by_id.get(aid, [])
        )
    )
    signed_result_codes = {
        "DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
        "DAILY_CLAIM_UI_CONFIRMED",
        "ALREADY_CLAIMED_NO_ACTION",
        "ALREADY_CLAIMED",
        "CLAIM_ALREADY_DONE",
    }
    automated_result_codes = {
        "DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
        "DAILY_CLAIM_UI_CONFIRMED",
    }
    already_result_codes = {
        "ALREADY_CLAIMED_NO_ACTION",
        "ALREADY_CLAIMED",
        "CLAIM_ALREADY_DONE",
    }

    today_key = today.isoformat()

    def _is_state_reused_today(rec: dict[str, Any]) -> bool:
        if not isinstance(rec, dict) or rec.get("browser_launched") is not False:
            return False
        if str(rec.get("decision_reason") or "") != "FRESH_SIGNED_TODAY_STATE_REUSED":
            return False
        for key, default_tz in (
            ("finished_utc", timezone.utc),
            ("observed_on", None),
            ("started_utc", timezone.utc),
        ):
            raw_ts = rec.get(key)
            if isinstance(raw_ts, str) and raw_ts.strip():
                ts_date = _timestamp_to_ist_date(raw_ts, default_tz=default_tz)
                if ts_date is None or ts_date != today:
                    return False
                return True
        return True

    reused_state_count = sum(
        1
        for aid in ROTATION_ACCOUNT_IDS
        if aid in configured_by_id
        and _is_state_reused_today(configured_by_id[aid])
    )
    live_already_claimed = sum(
        1
        for aid in ROTATION_ACCOUNT_IDS
        if aid in configured_by_id
        and str(configured_by_id[aid].get("result")) in already_result_codes
        and configured_by_id[aid].get("browser_launched") is True
    )

    def _is_account_signed_today(
        account_state: dict[str, Any], record: dict[str, Any]
    ) -> bool:
        signed_dates = account_state.get("xiaomi_signed_dates", [])
        observed_at = str(account_state.get("xiaomi_streak_observed_at") or "").strip()[:10]
        live_signed = account_state.get("xiaomi_has_signed_today")
        has_same_day_streak = observed_at == today_key and isinstance(live_signed, bool)
        if isinstance(signed_dates, list) and signed_dates:
            if today_key in signed_dates:
                return True
            if has_same_day_streak:
                return bool(live_signed)
            return False
        if has_same_day_streak:
            return bool(live_signed)
        return str(record.get("result") or "") in signed_result_codes

    daily_successful = 0
    daily_automated = 0
    for account_id in ROTATION_ACCOUNT_IDS:
        account_state = accounts.get(str(account_id), {})
        if not isinstance(account_state, dict):
            account_state = {}
        record = result_by_id.get(account_id, {})
        account_results = results_by_id.get(account_id, [])
        trial = account_state.get("claim_probation", {})
        automated_days = (
            trial.get("automated_claim_days", [])
            if isinstance(trial, dict) else []
        )
        if not isinstance(automated_days, list):
            automated_days = []
        if _is_account_signed_today(account_state, record):
            daily_successful += 1
        if today_key in automated_days or any(
            str(item.get("result")) in automated_result_codes
            for item in account_results
        ):
            daily_automated += 1

    issues = collect_manager_issues(results, state)
    account_issues = [
        item for item in issues
        if int(item.get("account_id", 0)) in ROTATION_ACCOUNT_IDS
    ]
    fleet_issues = [
        item for item in issues
        if int(item.get("account_id", 0)) not in ROTATION_ACCOUNT_IDS
    ]
    session_status_by_id = {
        account_id: account_session_health_display_status(account_id, state)
        for account_id in ROTATION_ACCOUNT_IDS
    }
    healthy_sessions = sum(
        1
        for account_id in ROTATION_ACCOUNT_IDS
        if session_status_by_id[account_id][0]
    )

    reasoning_cycle = state.get("latest_reasoning_cycle", {})
    if not isinstance(reasoning_cycle, dict):
        reasoning_cycle = {}
    reasoning_accounts = {
        int(item.get("account_id")): item
        for item in reasoning_cycle.get("accounts", [])
        if isinstance(item, dict) and item.get("account_id") is not None
    }
    last_run_summary = state.get("last_run_summary", {})
    if not isinstance(last_run_summary, dict):
        last_run_summary = {}
    weekly_summary = (
        last_run_summary.get("weekly_pace", {})
        if str(last_run_summary.get("date_ist") or "") == today_key
        else {}
    )
    if not isinstance(weekly_summary, dict):
        weekly_summary = {}
    weekly_review = state.get("weekly_pace_review", {})
    if not isinstance(weekly_review, dict):
        weekly_review = {}

    def _as_nonnegative_int(value: Any) -> int | None:
        if type(value) is int and value >= 0:
            return value
        return None

    def _friendly_claim_result(
        record: dict[str, Any],
        signed_today: bool,
        http_verdict: str | None = None,
    ) -> str:
        code = str(record.get("result") or "").strip()
        reason = str(record.get("decision_reason") or "")
        if code == "DAILY_CLAIM_VERIFIED_POINTS_INCREASED" and reason.startswith("HTTP_"):
            return "HTTPS claim"
        if code in already_result_codes and record.get("browser_launched") is False:
            if str(record.get("decision_reason") or "") == "FRESH_SIGNED_TODAY_STATE_REUSED":
                # The run reused signed-today state, but today's HTTPS report may
                # be what produced that state. Name the claim instead of hiding it.
                if http_verdict == "CLAIMED_VERIFIED":
                    return "HTTPS claim"
                if http_verdict == "SKIPPED_ALREADY_SIGNED":
                    return "Already signed"
                return "Signed earlier"
            return "No browser"
        labels = {
            "DAILY_CLAIM_VERIFIED_POINTS_INCREASED": "Bot claim verified",
            "DAILY_CLAIM_UI_CONFIRMED": "Claim confirmed",
            "ALREADY_CLAIMED_NO_ACTION": "Already claimed",
            "ALREADY_CLAIMED": "Already claimed",
            "CLAIM_ALREADY_DONE": "Already claimed",
            "DIAGNOSTIC_ONLY": "Monitoring",
            "SKIPPED_PACING_WAIT": "Paused by plan",
            "SKIPPED_CLAIMS_DISABLED": "Claims held",
            "SKIPPED_MISSING_SESSION_SECRET": "Secret missing",
            "SKIPPED_REPEAT_SIGNED_TODAY": "Already signed",
        }
        if code in labels:
            return labels[code]
        if signed_today and not code:
            return "Already signed"
        if not code or code == "UNKNOWN":
            return "No result"
        if "ERROR" in code or "FAILED" in code:
            return "Error"
        return code.replace("_", " ").title()

    def _record_is_fresh_today(record: dict[str, Any]) -> bool:
        if not isinstance(record, dict) or not record:
            return False
        raw_finished = record.get("finished_utc")
        if isinstance(raw_finished, str) and raw_finished.strip():
            return _timestamp_to_ist_date(raw_finished, default_tz=timezone.utc) == today
        raw_observed = record.get("observed_on")
        if isinstance(raw_observed, str) and raw_observed.strip():
            return _timestamp_to_ist_date(raw_observed, default_tz=None) == today
        if record.get("balance_observation_provenance") == "fresh_child_browser_observation":
            raw_ist_date = record.get("balance_observed_ist_date")
            return _timestamp_to_ist_date(raw_ist_date, default_tz=None) == today
        return False

    target = target_points if type(target_points) is int and target_points > 0 else 5000
    snapshots: dict[int, tuple[int | None, int | None, int | None]] = {}
    display_balances: dict[int, int | None] = {}
    measured_changes: list[int] = []
    for account_id in ROTATION_ACCOUNT_IDS:
        account_state = accounts.get(str(account_id), {})
        if not isinstance(account_state, dict):
            account_state = {}
        snapshot = daily_points_snapshot(account_state, today)
        snapshots[account_id] = snapshot
        if snapshot[2] is not None:
            measured_changes.append(snapshot[2])

        record = result_by_id.get(account_id, {})
        entry = reasoning_accounts.get(account_id, {})
        situation = (
            entry.get("post_action_situation")
            or entry.get("pre_action_situation")
            or entry.get("situation")
            or {}
        )
        if not isinstance(situation, dict):
            situation = {}
        balance = snapshot[1]
        if balance is None and _record_is_fresh_today(record):
            balance = _as_nonnegative_int(record.get("after_points"))
            if balance is None and record.get("browser_launched"):
                balance = _as_nonnegative_int(record.get("before_points"))
        if balance is None:
            observed_balance = _as_nonnegative_int(situation.get("observed_balance"))
            if observed_balance is not None and (
                situation.get("balance_fresh") is True
                or (
                    situation.get("balance_observation_provenance")
                    == "fresh_child_browser_observation"
                    and _timestamp_to_ist_date(
                        situation.get("balance_observed_ist_date"), default_tz=None
                    )
                    == today
                )
            ):
                balance = observed_balance
        if balance is None and points_balance_observed_on(account_state) == today:
            balance = _as_nonnegative_int(account_state.get("last_known_points"))
        display_balances[account_id] = balance

    def _box_table(headers: list[str], rows: list[list[str]], alignments: list[str] | None = None) -> list[str]:
        widths = [len(h) for h in headers]
        for row in rows:
            for idx, cell in enumerate(row):
                widths[idx] = max(widths[idx], len(cell))
        align = alignments or ["<"] * len(headers)

        def _fmt_row(cells: list[str]) -> str:
            parts = []
            for idx, cell in enumerate(cells):
                spec = f"{align[idx]}{widths[idx]}"
                parts.append(f" {format(cell, spec)} ")
            return "│" + "│".join(parts) + "│"

        top = "┌" + "┬".join("─" * (w + 2) for w in widths) + "┐"
        mid = "├" + "┼".join("─" * (w + 2) for w in widths) + "┤"
        bot = "└" + "┴".join("─" * (w + 2) for w in widths) + "┘"
        out = [top, _fmt_row(headers), mid]
        out.extend(_fmt_row(r) for r in rows)
        out.append(bot)
        return out

    def _kv_box(rows: list[tuple[str, str]], key_min: int = 0, val_min: int = 0) -> list[str]:
        kw = max([key_min, *(len(k) for k, _ in rows)])
        vw = max([val_min, *(len(v) for _, v in rows)])
        top = f"┌{'─' * (kw + 2)}┬{'─' * (vw + 2)}┐"
        bot = f"└{'─' * (kw + 2)}┴{'─' * (vw + 2)}┘"
        out = [top]
        for k, v in rows:
            out.append(f"│ {k:<{kw}} │ {v:<{vw}} │")
        out.append(bot)
        return out

    total_accounts = len(ROTATION_ACCOUNT_IDS)
    report_kind = "Final report" if mode == "claim" else "Diagnostic report"
    lines = [
        "🔥 XIAOMI REWARDS",
        "DAILY OPERATIONS REPORT",
        f"📅 {today.strftime('%A · %d %B %Y')} · {report_kind}",
        "",
        "1. FLEET OVERVIEW",
    ]
    if measured_changes:
        net_change = sum(measured_changes)
        sign = "+" if net_change > 0 else ""
        delta_summary = f"{sign}{net_change:,} ({len(measured_changes)}/{total_accounts})"
    else:
        delta_summary = f"— (0/{total_accounts})"
    lines.extend(_kv_box([
        ("Accounts checked", f"{processed_count}/{total_accounts}"),
        ("Browser / reused", f"{browser_checked_count}/{total_accounts} | {reused_state_count} reused"),
        ("Check-ins / bot", f"{daily_successful}/{total_accounts} | {daily_automated} bot"),
        ("Already claimed", str(live_already_claimed)),
        ("Healthy sessions", f"{healthy_sessions}/{total_accounts}"),
        ("Balance change", delta_summary),
        ("Run errors", str(max(0, int(failures or 0)))),
    ]))
    if measured_changes and len(measured_changes) < total_accounts:
        lines.append("Matched snapshots only; not a 9-account total.")
    lines.append("Already-claimed checks & claims can overlap; do not add.")
    lines.extend(["", "2. ACCOUNT PROGRESS"])

    progress_rows: list[list[str]] = []
    status_lines: list[str] = []
    https_verdict_by_account = https_claim_verdicts(today)
    for account_id in ROTATION_ACCOUNT_IDS:
        label = account_display_name(account_id)
        account_state = accounts.get(str(account_id), {})
        if not isinstance(account_state, dict):
            account_state = {}
        record = result_by_id.get(account_id, {})
        balance = display_balances[account_id]
        _, _, change = snapshots[account_id]
        signed_today = _is_account_signed_today(account_state, record)
        checkin_label = "VERIFIED" if signed_today else "UNCONF"
        claim_label = _friendly_claim_result(
            record, signed_today, https_verdict_by_account.get(account_id)
        )
        _, session_health, claims_enabled = session_status_by_id[account_id]

        if balance is None:
            bal_cell, prog_cell, left_cell = "unverif", "—", "—"
        else:
            percent = min(100.0, balance * 100.0 / target)
            remaining = max(0, target - balance)
            bal_cell = f"{balance:,}"
            prog_cell = f"{percent:.1f}%"
            left_cell = f"{remaining:,}"
        if change is None:
            delta_cell = "—"
        else:
            delta_sign = "+" if change > 0 else ""
            delta_cell = f"{delta_sign}{change:,}"
        progress_rows.append([f"{label} A{account_id}", bal_cell, prog_cell, left_cell, delta_cell])
        claims_suffix = "" if claims_enabled else " | claims off"
        status_lines.append(
            f"A{account_id}: {checkin_label} | {claim_label} | {session_health}{claims_suffix}"
        )

    lines.extend(_box_table(
        ["Account", "Bal", "Prog", "Left", "Δ"],
        progress_rows,
        ["<", ">", ">", ">", ">"],
    ))
    lines.extend(status_lines)
    lines.append("— = daily Δ unavailable, not 0.")

    lines.extend(["", "3. FIXED MONTHLY ROTATION"])
    slot = next_month_plan if isinstance(next_month_plan, dict) and next_month_plan else {}
    if not slot:
        slot = state.get("current_monthly_slot", {})
    if not isinstance(slot, dict):
        slot = {}
    slot_month = str(slot.get("month") or today.strftime("%Y-%m"))
    rotation_started = bool(slot.get("rotation_started"))
    slot_status = str(slot.get("slot_status") or slot.get("status") or "UNKNOWN")
    if rotation_started:
        primary_id = slot.get("primary_account_id")
        backup_id = slot.get("backup_account_id")
        primary_label = (
            f"{slot.get('primary_label')} (A{primary_id})"
            if primary_id is not None else "not available"
        )
        backup_label = (
            f"{slot.get('backup_label')} (A{backup_id})"
            if backup_id is not None else "not available"
        )
        rot_rows = [
            ("Status", slot_status),
            ("Current slot", slot_month),
            ("Primary", primary_label),
            ("Backup", backup_label),
        ]
        if slot.get("active_label"):
            rot_rows.append((
                "Active",
                f"{slot.get('active_label')} ({slot.get('active_role') or 'n/a'})",
            ))
    else:
        first_assignment = slot.get("next_scheduled_assignment") or {}
        if not isinstance(first_assignment, dict):
            first_assignment = {}
        first_month = str(first_assignment.get("month") or "2027-06")
        first_primary_id = first_assignment.get("primary_account_id", 2)
        first_backup_id = first_assignment.get("backup_account_id", 1)
        first_primary = str(first_assignment.get("primary_label") or "KIRTAN")
        first_backup = str(first_assignment.get("backup_label") or "PANAK")
        rot_rows = [
            ("Status", "NOT STARTED"),
            ("Current month", today.strftime("%B %Y")),
            ("Rotation begins", first_month),
            ("First primary", f"{first_primary} (A{first_primary_id})"),
            ("First backup", f"{first_backup} (A{first_backup_id})"),
        ]
    lines.extend(_kv_box(rot_rows))
    rotation_assignments_insert_at = len(lines)
    rotation_order = " → ".join(
        account_display_name(account_id)
        for account_id in ROTATION_ACCOUNT_IDS
    )
    lines.append(f"Order: {rotation_order} → repeat.")
    lines.append("Assignments stay fixed; balances never change roles.")

    lines.extend(["", "4. INDEPENDENT WEEKLY PACE"])
    period_start = _state_date(weekly_review.get("period_start_date"))
    next_review = str(weekly_review.get("next_review_date") or "not available")
    if period_start is not None:
        period_end = period_start + timedelta(days=6)
        lines.append(
            f"Cycle: {period_start.strftime('%d')}–{period_end.strftime('%d %B %Y')} "
            f"| Next review: {next_review}"
        )
    else:
        period_end = today
        lines.append(f"Cycle unavailable | Next review: {next_review}")

    pace_rows: list[list[str]] = []
    for account_id in ROTATION_ACCOUNT_IDS:
        account_state = accounts.get(str(account_id), {})
        if not isinstance(account_state, dict):
            account_state = {}
        entry = reasoning_accounts.get(account_id, {})
        if not isinstance(entry, dict):
            entry = {}
        report_meta = entry.get("weekly_pace_report", {})
        if not isinstance(report_meta, dict):
            report_meta = {}
        calculation = (
            entry.get("post_action_calculation")
            or entry.get("calculation")
            or entry.get("pre_action_calculation")
            or {}
        )
        if not isinstance(calculation, dict):
            calculation = {}
        calendar_context = calculation.get("calendar_context", {})
        if not isinstance(calendar_context, dict):
            calendar_context = {}
        account_pace = (
            account_state.get("weekly_pace")
            or account_state.get("adaptive_weekly_pace")
            or {}
        )
        if not isinstance(account_pace, dict):
            account_pace = {}
        pace = weekly_summary.get(str(account_id), {})
        if not isinstance(pace, dict):
            pace = {}
        cadence = (
            report_meta.get("target_claims_per_week")
            or calculation.get("target_claims_per_week")
            or account_pace.get("target_claims_per_week")
            or pace.get("target_claims_per_week")
        )
        status = str(
            report_meta.get("pace_status")
            or calculation.get("pace_status")
            or account_pace.get("status")
            or pace.get("status")
            or "UNMEASURED"
        )
        if period_start is not None:
            actual_claims = adaptive_planner.count_verified_claim_days(
                account_state, period_start, min(today, period_end)
            )
            actual_label = str(actual_claims)
        else:
            actual_label = "?"
        cadence_label = str(cadence) if type(cadence) is int else "?"
        signed_today = _is_account_signed_today(account_state, result_by_id.get(account_id, {}))
        planned_flag = report_meta.get("planned_claim_today")
        if planned_flag is None and "scheduled_claim" in calculation:
            planned_flag = calculation.get("scheduled_claim")
        if planned_flag is None and "today_claim_scheduled" in pace:
            planned_flag = pace.get("today_claim_scheduled")
        next_planned_date = (
            report_meta.get("next_scheduled_claim_date")
            or pace.get("next_scheduled_claim_date")
        )
        if not next_planned_date and isinstance(account_pace.get("planned_claim_dates"), list):
            future_dates = [
                str(d) for d in account_pace["planned_claim_dates"]
                if isinstance(d, str) and d > today_key
            ]
            if future_dates:
                next_planned_date = future_dates[0]
        if signed_today:
            today_plan_label = "Verified"
        elif isinstance(planned_flag, bool):
            if planned_flag:
                today_plan_label = "Planned"
            elif isinstance(next_planned_date, str) and next_planned_date:
                today_plan_label = next_planned_date[5:]
            else:
                today_plan_label = "No"
        else:
            today_plan_label = "Unavail"
        responsibility_month = (
            report_meta.get("responsibility_month")
            or calendar_context.get("responsibility_month")
            or account_pace.get("responsibility_month")
            or pace.get("responsibility_month")
        )
        responsibility_role = (
            report_meta.get("responsibility_role")
            or calendar_context.get("responsibility_role")
            or account_pace.get("responsibility_role")
        )
        pace_rows.append([
            f"{account_display_name(account_id)} A{account_id}",
            f"{actual_label}/{cadence_label}",
            status,
            today_plan_label,
        ])

    lines.extend(_box_table(
        ["Account", "Clm", "Pace Status", "Today"],
        pace_rows,
        ["<", ">", "<", "<"],
    ))
    assignment_rows: list[list[str]] = []
    for account_id in ROTATION_ACCOUNT_IDS:
        responsibility = fixed_rotation.next_responsibility_month(
            account_id, today, target_points=target
        )
        assignment_rows.append([
            str(responsibility.get("responsibility_month") or "—"),
            f"{account_display_name(account_id)} A{account_id}",
            str(responsibility.get("responsibility_role") or "—"),
        ])
    assignment_block = ["Upcoming fixed assignments"]
    assignment_block.extend(_box_table(
        ["Month", "Account", "Role"], assignment_rows, ["<", "<", "<"]
    ))
    lines[rotation_assignments_insert_at:rotation_assignments_insert_at] = assignment_block
    lines.append("Actual vs planned claims separate; TARGET_REACHED never disables daily activity.")

    lines.extend(["", "5. CLAIM RELEASE & CREDIT LEDGER"])
    ledger_ready_count = 0
    ledger_status_counts: dict[str, int] = {}
    for account_id in ROTATION_ACCOUNT_IDS:
        account_state = accounts.get(str(account_id), {})
        if not isinstance(account_state, dict):
            account_state = {}
        budget = account_annual_credit_budget(copy.deepcopy(account_state), today)
        ledger_ready_count += bool(budget.get("allowed"))
        status = str(budget.get("status") or "STATUS UNAVAILABLE")
        ledger_status_counts[status] = ledger_status_counts.get(status, 0) + 1
    global_release_open = adaptive_claims_release_authorized()
    if mode == "claim":
        release_label = "RELEASED" if global_release_open else "HOLD"
    else:
        release_label = "DIAGNOSTIC ONLY"
    system_rows = [
        ("Daily check-in release", release_label),
        ("Global release switch", "ON" if global_release_open else "OFF"),
        ("Credit-ledger ready", f"{ledger_ready_count}/{total_accounts}"),
    ]
    if slot_summary:
        system_rows.append(("Slots today", slot_summary))
    lines.extend(_kv_box(system_rows))
    lines.append(
        "Daily claim permission and annual credit-ledger forecasting are separate. "
        "Claims can be released while ledger forecasts remain uncertified."
    )

    lines.extend(["", "6. ALERTS & SYSTEM HEALTH"])
    session_health_summary = (
        f"{healthy_sessions}/{total_accounts} HEALTHY"
        if healthy_sessions == total_accounts
        else f"{healthy_sessions}/{total_accounts}"
    )
    run_error_count = max(0, int(failures or 0))
    lines.extend(_kv_box([
        ("Session health", session_health_summary),
        ("Account errors", f"{len(account_issues)} alerts | {run_error_count} run"),
        ("Ledger / policy warnings", str(len(fleet_issues))),
    ]))
    lines.append("Only real warnings are listed. Detailed account problems and fleet-level warnings are sent separately.")
    if account_issues or fleet_issues or failures:
        lines.append("Review separate alert details before treating run as clear.")
    elif daily_successful == total_accounts:
        lines.append("✅ All nine accounts have verified today's check-in.")
    else:
        lines.append("ℹ️ Some check-ins remain unconfirmed; review account results.")
    lines.extend([
        "━━━━━━━━━━━━━━━━━━",
        "Xiaomi Rewards · Nine-account operations · Asia/Kolkata",
    ])
    return "\n".join(lines)


def format_manager_telegram_html_report(message: str) -> str:
    """Format text-only report sections; boxed tables are delivered as PNG photos."""
    section_headings = {
        "1. FLEET OVERVIEW": "📊 1. FLEET OVERVIEW",
        "2. ACCOUNT PROGRESS": "💰 2. ACCOUNT PROGRESS",
        "3. FIXED MONTHLY ROTATION": "🔄 3. FIXED MONTHLY ROTATION",
        "4. INDEPENDENT WEEKLY PACE": "🎯 4. INDEPENDENT WEEKLY PACE",
        "5. CLAIM RELEASE & CREDIT LEDGER": "🔐 5. CLAIM RELEASE & CREDIT LEDGER",
        "6. ALERTS & SYSTEM HEALTH": "🩺 6. ALERTS & SYSTEM HEALTH",
    }
    rendered: list[str] = []
    for line in message.splitlines():
        if line.startswith("┌"):
            raise ValueError("Boxed tables must be sent as PNG panels, not Telegram text.")
        heading = section_headings.get(line)
        if heading is not None:
            rendered.append(f"<b>{html.escape(heading, quote=False)}</b>")
        elif line in {"🔥 XIAOMI REWARDS", "DAILY OPERATIONS REPORT"}:
            rendered.append(f"<b>{html.escape(line, quote=False)}</b>")
        else:
            rendered.append(html.escape(line, quote=False))
    return "\n".join(rendered)


MANAGER_REPORT_SECTION_HEADINGS = (
    "1. FLEET OVERVIEW",
    "2. ACCOUNT PROGRESS",
    "3. FIXED MONTHLY ROTATION",
    "4. INDEPENDENT WEEKLY PACE",
    "5. CLAIM RELEASE & CREDIT LEDGER",
    "6. ALERTS & SYSTEM HEALTH",
)


def parse_manager_telegram_report_sections(
    message: str,
) -> tuple[list[str], list[tuple[str, list[str]]]]:
    """Split the complete report into its preamble and six ordered sections."""
    if not isinstance(message, str) or not message.strip():
        raise ValueError("A non-empty operations report is required.")

    preamble: list[str] = []
    sections: list[tuple[str, list[str]]] = []
    current_heading: str | None = None
    current_lines: list[str] = []

    for line in message.splitlines():
        if line in MANAGER_REPORT_SECTION_HEADINGS:
            if current_heading is not None:
                sections.append((current_heading, current_lines))
            current_heading = line
            current_lines = []
        elif current_heading is None:
            preamble.append(line)
        else:
            current_lines.append(line)

    if current_heading is not None:
        sections.append((current_heading, current_lines))

    actual_headings = tuple(heading for heading, _ in sections)
    if actual_headings != MANAGER_REPORT_SECTION_HEADINGS:
        raise ValueError(
            "The report must contain all six sections exactly once and in order."
        )
    if any(not any(line.strip() for line in body) for _, body in sections):
        raise ValueError("Every report section must contain its full section content.")
    return preamble, sections


def _load_report_font(candidates: tuple[str, ...], size: int) -> ImageFont.FreeTypeFont:
    for path in candidates:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    raise RuntimeError("A supported TrueType font is required to render the Telegram report.")


def _wrap_report_text(
    text: str,
    font: ImageFont.FreeTypeFont,
    draw: ImageDraw.ImageDraw,
    max_width: int,
) -> list[str]:
    """Wrap prose by measured pixel width without dropping any words."""
    words = text.split()
    if not words:
        return [""]
    result: list[str] = []
    current = words[0]
    for word in words[1:]:
        candidate = current + " " + word
        if draw.textlength(candidate, font=font) <= max_width:
            current = candidate
        else:
            result.append(current)
            current = word
    result.append(current)
    for line in result:
        if draw.textlength(line, font=font) > max_width:
            raise ValueError("A report word is too wide to fit safely in the dashboard image.")
    return result


def expand_manager_report_table_lines(
    table_lines: list[str], target_total_chars: int
) -> list[str]:
    """Expand fixed-width box-table columns to use the available card width."""
    if (
        len(table_lines) < 3
        or not table_lines[0].startswith("┌")
        or not table_lines[0].endswith("┐")
        or not table_lines[-1].startswith("└")
        or not table_lines[-1].endswith("┘")
    ):
        raise ValueError("A complete box table is required for width expansion.")

    column_widths = [len(part) for part in table_lines[0][1:-1].split("┬")]
    if not column_widths or any(width < 2 for width in column_widths):
        raise ValueError("Invalid box-table column widths.")
    expected_count = len(column_widths)
    original_total = len(table_lines[0])
    extra = max(0, target_total_chars - original_total)
    if extra:
        weight_total = sum(column_widths)
        additions = [
            (extra * width) // weight_total for width in column_widths
        ]
        remainder = extra - sum(additions)
        order = sorted(
            range(expected_count),
            key=lambda index: column_widths[index],
            reverse=True,
        )
        for index in range(remainder):
            additions[order[index % expected_count]] += 1
        column_widths = [
            width + addition
            for width, addition in zip(column_widths, additions)
        ]

    expanded: list[str] = []
    for line in table_lines:
        if line.startswith("┌") and line.endswith("┐"):
            expanded.append(
                "┌" + "┬".join("─" * width for width in column_widths) + "┐"
            )
        elif line.startswith("├") and line.endswith("┤"):
            expanded.append(
                "├" + "┼".join("─" * width for width in column_widths) + "┤"
            )
        elif line.startswith("└") and line.endswith("┘"):
            expanded.append(
                "└" + "┴".join("─" * width for width in column_widths) + "┘"
            )
        elif line.startswith("│") and line.endswith("│"):
            cells = line[1:-1].split("│")
            if len(cells) != expected_count:
                raise ValueError("Box-table row has a different number of columns.")
            rendered_cells: list[str] = []
            for cell, new_width in zip(cells, column_widths):
                value = cell.strip()
                leading = len(cell) - len(cell.lstrip(" "))
                trailing = len(cell) - len(cell.rstrip(" "))
                if leading > trailing:
                    alignment = ">"
                elif trailing > leading:
                    alignment = "<"
                else:
                    alignment = "^"
                field_width = new_width - 2
                if len(value) > field_width:
                    raise ValueError("Expanded table column would truncate a cell.")
                rendered_cells.append(
                    " " + format(value, f"{alignment}{field_width}") + " "
                )
            expanded.append("│" + "│".join(rendered_cells) + "│")
        else:
            raise ValueError("Unsupported line in box-table data.")
    if len({len(line) for line in expanded}) != 1:
        raise ValueError("Expanded table rows do not share one aligned width.")
    return expanded


def render_manager_telegram_report_png(message: str, *, scale: int = 1) -> bytes:
    """Render all six report sections at native scale for lossless Telegram delivery."""
    if type(scale) is not int or scale not in (1, 2):
        raise ValueError("Report render scale must be 1 or 2.")
    preamble, sections = parse_manager_telegram_report_sections(message)

    width = 1600 * scale
    outer_margin = 28 * scale
    card_padding_x = 24 * scale
    card_padding_y = 20 * scale
    card_width = width - 2 * outer_margin
    inner_width = card_width - 2 * card_padding_x
    table_padding_x = 12 * scale
    table_padding_y = 11 * scale
    section_gap = 16 * scale

    font_root = "/usr/share/fonts/truetype/dejavu/"
    mono_candidates = (
        font_root + "DejaVuSansMono.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationMono-Regular.ttf",
        "C:/Windows/Fonts/consola.ttf",
        "/System/Library/Fonts/Menlo.ttc",
    )
    sans_candidates = (
        font_root + "DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
        "C:/Windows/Fonts/arial.ttf",
    )
    bold_candidates = (
        font_root + "DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf",
        "C:/Windows/Fonts/arialbd.ttf",
    )

    title_font = _load_report_font(sans_candidates, 48 * scale)
    brand_font = _load_report_font(bold_candidates, 33 * scale)
    meta_font = _load_report_font(sans_candidates, 24 * scale)
    section_font = _load_report_font(bold_candidates, 35 * scale)
    body_font = _load_report_font(sans_candidates, 25 * scale)
    body_bold_font = _load_report_font(bold_candidates, 27 * scale)
    table_font_size = 30 * scale
    table_font = _load_report_font(mono_candidates, table_font_size)

    measure_image = Image.new("RGB", (8 * scale, 8 * scale))
    measure_draw = ImageDraw.Draw(measure_image)
    body_bbox = body_font.getbbox("Ag")
    body_line_height = body_bbox[3] - body_bbox[1] + 11 * scale
    bold_bbox = body_bold_font.getbbox("Ag")
    bold_line_height = bold_bbox[3] - bold_bbox[1] + 10 * scale
    section_bbox = section_font.getbbox("Ag")
    section_line_height = section_bbox[3] - section_bbox[1] + 12 * scale

    section_layouts: list[tuple[str, list[tuple[str, Any, int]], int]] = []
    for heading, body_lines in sections:
        blocks: list[tuple[str, Any, int]] = []
        block_height = 0
        index = 0
        while index < len(body_lines):
            line = body_lines[index]
            if line.startswith("┌"):
                table_lines = [line]
                index += 1
                while index < len(body_lines) and body_lines[index].startswith(("│", "├", "└")):
                    table_lines.append(body_lines[index])
                    index += 1
                    if table_lines[-1].startswith("└"):
                        break
                if (
                    len(table_lines) < 3
                    or not table_lines[-1].startswith("└")
                    or not all(item.startswith(("┌", "│", "├", "└")) for item in table_lines)
                ):
                    raise ValueError(f"Incomplete table detected inside {heading}.")
                selected_font = table_font
                measured_width = max(
                    measure_draw.textlength(item, font=selected_font)
                    for item in table_lines
                )
                while measured_width > inner_width - 2 * table_padding_x and table_font_size > 13 * scale:
                    table_font_size -= scale
                    table_font = _load_report_font(mono_candidates, table_font_size)
                    selected_font = table_font
                    measured_width = max(
                        measure_draw.textlength(item, font=selected_font)
                        for item in table_lines
                    )
                if measured_width > inner_width - 2 * table_padding_x:
                    raise ValueError(f"A table in {heading} is too wide for the single-image layout.")
                table_content_width = inner_width - 2 * table_padding_x
                monospace_advance = measure_draw.textlength("M", font=selected_font)
                target_total_chars = max(
                    len(table_lines[0]),
                    int(table_content_width / max(1.0, monospace_advance)),
                )
                expanded_table_lines = expand_manager_report_table_lines(
                    table_lines, target_total_chars
                )
                bbox = selected_font.getbbox("Ag│")
                table_line_height = max(32 * scale, bbox[3] - bbox[1] + 10 * scale)
                height = len(expanded_table_lines) * table_line_height + 2 * table_padding_y
                blocks.append(("table", (expanded_table_lines, selected_font, table_line_height), height))
                block_height += height + 13 * scale
                continue

            index += 1
            if not line.strip():
                blocks.append(("gap", None, 10 * scale))
                block_height += 10 * scale
                continue

            if line == "Upcoming fixed assignments":
                wrapped = _wrap_report_text(line, body_bold_font, measure_draw, inner_width - 4)
                height = len(wrapped) * bold_line_height + 4 * scale
                blocks.append(("subheading", wrapped, height))
            else:
                safe_line = (
                    line.replace("📅 ", "")
                    .replace("✅ ", "✓ ")
                    .replace("ℹ️ ", "i ")
                )
                wrapped = _wrap_report_text(safe_line, body_font, measure_draw, inner_width - 4)
                height = len(wrapped) * body_line_height + 3 * scale
                blocks.append(("text", wrapped, height))
            block_height += height + 8 * scale

        content_height = (
            card_padding_y
            + section_line_height
            + 18 * scale
            + block_height
            + card_padding_y
        )
        section_layouts.append((heading, blocks, content_height))

    header_height = 178 * scale
    total_height = (
        outer_margin
        + header_height
        + section_gap
        + sum(layout[2] for layout in section_layouts)
        + section_gap * (len(section_layouts) - 1)
        + outer_margin
    )
    if width * total_height > 40_000_000:
        raise ValueError(
            f"The complete six-section HD dashboard is too large to render safely ({width}x{total_height})."
        )

    image = Image.new("RGB", (width, total_height), (31, 44, 57))
    draw = ImageDraw.Draw(image)

    header_y = outer_margin
    header_box = (
        outer_margin,
        header_y,
        width - outer_margin,
        header_y + header_height,
    )
    draw.rounded_rectangle(
        header_box,
        radius=24 * scale,
        fill=(53, 68, 82),
        outline=(213, 222, 229),
        width=3 * scale,
    )
    draw.rounded_rectangle(
        (outer_margin, header_y + 16 * scale, outer_margin + 9 * scale, header_y + header_height - 16 * scale),
        radius=4 * scale,
        fill=(229, 169, 91),
    )

    title_x = outer_margin + 36 * scale
    title_y = header_y + 18 * scale
    draw.text((title_x, title_y), "XIAOMI REWARDS", font=brand_font, fill=(255, 222, 170))
    draw.text((title_x, title_y + 46 * scale), "DAILY OPERATIONS REPORT", font=title_font, fill=(255, 255, 255))
    meta_lines = [
        line.replace("📅 ", "").strip()
        for line in preamble
        if line.strip() and line not in {"🔥 XIAOMI REWARDS", "DAILY OPERATIONS REPORT"}
    ]
    meta = meta_lines[0] if meta_lines else "Six-section manager dashboard"
    meta_wrapped = _wrap_report_text(
        meta, meta_font, draw, width - title_x - outer_margin - 20 * scale
    )
    meta_y = title_y + 111 * scale
    meta_bbox = meta_font.getbbox("Ag")
    meta_line_height = meta_bbox[3] - meta_bbox[1] + 5 * scale
    for meta_line in meta_wrapped[:2]:
        draw.text((title_x, meta_y), meta_line, font=meta_font, fill=(255, 255, 255))
        meta_y += meta_line_height

    y = header_y + header_height + section_gap
    for heading, blocks, card_height in section_layouts:
        x0 = outer_margin
        x1 = width - outer_margin
        y1 = y + card_height
        draw.rounded_rectangle(
            (x0, y, x1, y1),
            radius=21 * scale,
            fill=(59, 72, 85),
            outline=(192, 205, 215),
            width=2 * scale,
        )
        draw.rounded_rectangle(
            (x0, y + 13 * scale, x0 + 8 * scale, y1 - 13 * scale),
            radius=4 * scale,
            fill=(229, 169, 91),
        )
        text_x = x0 + card_padding_x
        text_y = y + card_padding_y
        draw.text((text_x, text_y), heading, font=section_font, fill=(255, 255, 255))
        text_y += section_line_height + 18 * scale

        for kind, value, block_height in blocks:
            if kind == "table":
                table_lines, selected_font, table_line_height = value
                table_top = text_y
                table_bottom = table_top + block_height
                draw.rounded_rectangle(
                    (text_x - 10 * scale, table_top, x1 - card_padding_x + 10 * scale, table_bottom),
                    radius=12 * scale,
                    fill=(39, 53, 66),
                    outline=(177, 193, 205),
                    width=1 * scale
                )
                table_x = text_x + table_padding_x - 4 * scale
                line_y = table_top + table_padding_y
                for table_line in table_lines:
                    draw.text(
                        (table_x, line_y),
                        table_line,
                        font=selected_font,
                        fill=(255, 255, 255),
                    )
                    line_y += table_line_height
                text_y += block_height + 13 * scale
            elif kind == "subheading":
                for wrapped_line in value:
                    draw.text(
                        (text_x, text_y),
                        wrapped_line,
                        font=body_bold_font,
                        fill=(255, 224, 178),
                    )
                    text_y += bold_line_height
                text_y += 8 * scale
            elif kind == "text":
                for wrapped_line in value:
                    draw.text(
                        (text_x, text_y),
                        wrapped_line,
                        font=body_font,
                        fill=(255, 255, 255),
                    )
                    text_y += body_line_height
                text_y += 8 * scale
            elif kind == "gap":
                text_y += block_height

        y = y1 + section_gap

    output = io.BytesIO()
    image.save(output, format="PNG", optimize=True)
    photo = output.getvalue()
    if len(photo) > 49_000_000 or width * total_height > 40_000_000:
        raise ValueError(
            f"The complete HD report PNG is invalid or oversized ({width}x{total_height}, {len(photo)} bytes)."
        )
    return photo



def make_manager_telegram_photo_preview(full_resolution_png: bytes) -> bytes:
    """Create a Telegram-compliant photo preview without changing the HD original."""
    if not isinstance(full_resolution_png, bytes) or not full_resolution_png.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("The full-resolution report must be a PNG image.")
    with Image.open(io.BytesIO(full_resolution_png)) as source:
        if source.format != "PNG":
            raise ValueError("The full-resolution report must be a PNG image.")
        preview = source.convert("RGB")

    width, height = preview.size
    dimension_scale = min(
        1.0,
        9_999 / max(1, width + height),
        (20 * min(width, height)) / max(width, height),
    )
    if dimension_scale < 1.0:
        preview = preview.resize(
            (max(1, int(width * dimension_scale)), max(1, int(height * dimension_scale))),
            resample=Image.Resampling.LANCZOS,
        )

    for attempt in range(5):
        output = io.BytesIO()
        preview.save(output, format="PNG", optimize=True, compress_level=9)
        payload = output.getvalue()
        if len(payload) <= 10_000_000 and _telegram_png_dimensions_valid(payload):
            return payload
        if attempt < 4:
            next_size = (max(1, int(preview.width * 0.85)), max(1, int(preview.height * 0.85)))
            preview = preview.resize(next_size, resample=Image.Resampling.LANCZOS)

    raise ValueError("The Telegram photo preview could not be reduced below its upload limits.")

REPORT_CARD_PALETTE = os.getenv("MANAGER_REPORT_CARD_PALETTE", "ivory").strip().lower() or "ivory"
REPORT_CARD_LAYOUT = os.getenv("MANAGER_REPORT_CARD_LAYOUT", "portrait").strip().lower() or "portrait"
# The document copy is lossless, so give it all the pixels Telegram accepts;
# the in-chat photo is recompressed by Telegram itself and is capped separately.
REPORT_CARD_DOCUMENT_SCALE = int(os.getenv("MANAGER_REPORT_CARD_SCALE", "4") or 4)


def render_manager_report_png(message: str, *, scale: int = 2) -> bytes:
    """Draw the report card from the report text; fall back to the legacy image.

    The card reads the finished report, so the picture shows exactly what the
    Telegram text says. If anything about the text is unexpected the legacy
    renderer draws it instead and the report still arrives.
    """
    palette = REPORT_CARD_PALETTE if REPORT_CARD_PALETTE in report_card.PALETTES else "ivory"
    layout = REPORT_CARD_LAYOUT if REPORT_CARD_LAYOUT in {"portrait", "landscape"} else "portrait"
    try:
        data = report_card.card_data_from_report(message)
        return report_card.render_card(data, scale=scale, palette=palette, layout=layout)
    except Exception as exc:
        print(
            f"Report card warning: {type(exc).__name__}: {exc} "
            "Falling back to the legacy report image."
        )
        # the legacy renderer only knows 1x and 2x
        return render_manager_telegram_report_png(message, scale=min(scale, 2))


def format_manager_telegram_delivery_parts(
    message: str, *, max_chars: int = 3500
) -> list[tuple[str, bytes]]:
    """Return a Telegram preview plus the original 2x HD PNG attachment."""
    scale = REPORT_CARD_DOCUMENT_SCALE if REPORT_CARD_DOCUMENT_SCALE in (1, 2, 3, 4) else 4
    full_resolution_png = render_manager_report_png(message, scale=scale)
    preview_png = make_manager_telegram_photo_preview(full_resolution_png)
    return [("photo", preview_png), ("document", full_resolution_png)]


DAILY_SUMMARY_SENT_KEY = "last_daily_summary_ist_date"


def daily_summary_already_sent(state: dict[str, Any], today: date) -> bool:
    """True when this India day already had its daily report delivered."""
    sent_on = state.get(DAILY_SUMMARY_SENT_KEY)
    return isinstance(sent_on, str) and sent_on.strip()[:10] == today.isoformat()


def mark_daily_summary_sent(state: dict[str, Any], today: date) -> None:
    """Remember that today's report went out, so a later slot stays quiet."""
    state[DAILY_SUMMARY_SENT_KEY] = today.isoformat()


def send_manager_telegram_report(message: str, *, max_chars: int = 3500) -> bool:
    """Send the readable preview and lossless 2x HD PNG through the existing bot."""
    try:
        parts = format_manager_telegram_delivery_parts(message, max_chars=max_chars)
    except Exception as exc:
        print(f"Telegram manager summary formatting warning: {type(exc).__name__}.")
        return False

    if (
        len(parts) != 2
        or parts[0][0] != "photo"
        or parts[1][0] != "document"
        or not isinstance(parts[0][1], bytes)
        or not isinstance(parts[1][1], bytes)
    ):
        print("Telegram manager summary warning: expected one photo preview and one HD PNG document.")
        return False

    photo_sent = send_telegram_photo(
        parts[0][1],
        filename="xiaomi-six-section-daily-report-preview.png",
        caption="Xiaomi Rewards · Daily Operations Report (preview)",
    )
    document_sent = send_telegram_document(
        parts[1][1],
        filename="xiaomi-six-section-daily-report-HD-2x.png",
        caption="HD original · 2x resolution · lossless PNG · open/download for full detail",
    )
    if not photo_sent:
        print("Telegram report preview was not delivered; HD original delivery was attempted separately.")
    if not document_sent:
        print("Telegram HD original was not delivered; preview delivery was attempted separately.")
    return document_sent



def split_telegram_message(text: str, max_chars: int = 3900) -> list[str]:
    """Split report text without cutting a boxed table across Telegram messages."""
    if not text or len(text) <= max_chars:
        return [text]

    lines = text.splitlines()
    blocks: list[str] = []
    index = 0
    while index < len(lines):
        if lines[index].startswith("┌"):
            table_lines = [lines[index]]
            index += 1
            while index < len(lines) and lines[index].startswith(("│", "├", "└")):
                table_lines.append(lines[index])
                index += 1
                if table_lines[-1].startswith("└"):
                    break
            blocks.append("\n".join(table_lines))
        else:
            blocks.append(lines[index])
            index += 1

    chunks: list[str] = []
    current_blocks: list[str] = []
    current_len = 0
    for block in blocks:
        if len(block) > max_chars:
            if current_blocks:
                chunks.append("\n".join(current_blocks))
                current_blocks = []
                current_len = 0
            block_lines = block.splitlines()
            for line in block_lines:
                if len(line) <= max_chars:
                    chunks.append(line)
                else:
                    chunks.extend(
                        line[start:start + max_chars]
                        for start in range(0, len(line), max_chars)
                    )
            continue

        added = len(block) + (1 if current_blocks else 0)
        if current_len + added > max_chars and current_blocks:
            chunks.append("\n".join(current_blocks))
            current_blocks = [block]
            current_len = len(block)
        else:
            current_blocks.append(block)
            current_len += added

    if current_blocks:
        chunks.append("\n".join(current_blocks))
    return chunks or [text[:max_chars]]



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
    gaps, gap_unit_seconds = _resolve_inter_account_gaps()

    try:
        state = load_state()
    except RuntimeError as exc:
        print(str(exc))
        return 2

    ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
    MANAGER_ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
    now_ist = datetime.now(IST)
    today = now_ist.date()
    record_slot_visit(
        state,
        scheduled_slot_for(
            os.getenv("MANAGER_TRIGGER_EVENT"),
            os.getenv("MANAGER_TRIGGER_SCHEDULE"),
            now_ist,
        ),
        now_ist,
    )
    initialize_account_claim_probation(state)
    for ledger_account_id in ACCOUNT_IDS:
        ledger_account = state.setdefault("accounts", {}).setdefault(
            str(ledger_account_id), {"label": account_display_name(ledger_account_id)}
        )
        mi_points_ledger.ensure_account_ledger(ledger_account, today)
    schedule = initialize_account_schedule(state, today, fallback_points_per_week)
    current_slot_exec = update_fixed_monthly_rotation(
        state, today, target_points=target_points
    )
    adaptive_plans = prepare_all_adaptive_plans(state, today, target_points)

    print(
        f"Xiaomi nine-account manager | {now_ist.isoformat()} | mode={mode} "
        "(Layer 1 fixed monthly rotation starting 2027-06; Layer 2 independent 8th-day pace controller)"
    )
    print(
        f"Monthly target reference: {target_points} points (aim day {TARGET_AIM_DAY}, window days 1-{TARGET_WINDOW_DAYS}). "
        "New or replaced secrets stay unverified until one read-only diagnostic succeeds; "
        "monthly role order never changes due to balances or forecasts."
    )
    print(
        f"Fixed rotation order ({len(ROTATION_ACCOUNT_IDS)} accounts): "
        f"{' -> '.join(f'{account_display_name(i)} (A{i})' for i in ROTATION_ACCOUNT_IDS)}."
    )
    if current_slot_exec.get("rotation_started"):
        print(
            f"Current fixed monthly slot {current_slot_exec['month']}: "
            f"Primary={current_slot_exec['primary_label']} "
            f"Backup={current_slot_exec['backup_label']} "
            f"status={current_slot_exec['slot_status']} (active={current_slot_exec.get('active_label')})"
        )
    else:
        first_slot = current_slot_exec.get("next_scheduled_assignment") or {}
        print(
            f"Current month {current_slot_exec['month']}: rotation NOT_STARTED "
            f"(fixed rotation starts {first_slot.get('month', '2027-06')}: "
            f"Primary={first_slot.get('primary_label', 'KIRTAN')}, "
            f"Backup={first_slot.get('backup_label', 'PANAK')})"
        )

    account_reasoning_map: dict[int, dict[str, Any]] = {}
    for account_id in ACCOUNT_IDS:
        account_plan = adaptive_plans[account_id]
        account_state = state.get("accounts", {}).get(str(account_id), {})
        decision, reason, target_cadence = adaptive_daily_claim_decision(account_state, today)
        storage_cfg, enabled_cfg = account_configuration(account_id)
        readiness = assess_account_readiness(
            account_id,
            state,
            today,
            target_points=target_points,
            ideal_points_per_week=fallback_points_per_week,
        )
        req_credit = required_credit_points_for_daily_decision(
            account_state, today, reason, target_cadence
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
            weekly_pace=account_plan,
            readiness=readiness,
            target_claims_per_week=target_cadence,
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
        print(
            f"  {account_display_name(account_id)} (A{account_id}) "
            f"cadence={account_plan.get('target_claims_per_week', 7)}d/wk "
            f"today={'CLAIM' if decision else 'MONITOR/WAIT'} ({reason}); "
            f"slot={account_plan.get('responsibility_month') or account_plan.get('aim_date', '')[:7]}"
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
        scheduled_claim, decision_reason, selected_cadence = adaptive_daily_claim_decision(
            account_state, today
        )
        required_credit_points = required_credit_points_for_daily_decision(
            account_state, today, decision_reason, selected_cadence
        )
        wallet_reserve_points = wallet_reserve_points_for_daily_decision(
            decision_reason, selected_cadence, required_credit_points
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
                f"[{account_display_name(account_id)}] Weekly pace wait: no claim click; "
                f"read-only check. Today decision={decision_reason}; cadence={selected_cadence}d/wk."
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
            target_claims_per_week=selected_cadence,
            streak_days=acct_sit.get("xiaomi_streak_days"),
            has_signed_today=acct_sit.get("xiaomi_has_signed_today"),
            live_status_required=(selected_cadence is None or selected_cadence < adaptive_planner.MAX_CLAIMS_PER_WEEK),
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
            result = signed_today_reuse_result(
                account_state,
                account_id,
                configured=bool(storage),
                enabled=enabled,
            )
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
                target_claims_per_week=selected_cadence,
                target_points=target_points,
            )
            if fresh_reason == "BREAK_STREAK_BEFORE_UNPLANNED_SEVENTH_DAY_BONUS":
                account_state["adaptive_replan_after"] = (
                    today + timedelta(days=1)
                ).isoformat()
                print(
                    f"[{account_display_name(account_id)}] Fresh Xiaomi status "
                    "shows a five-day streak. Holding this reduced-cadence claim to "
                    "avoid an unplanned seventh-day run."
                )
            elif fresh_reason:
                refreshed_sched, refreshed_decision_reason, refreshed_cadence = adaptive_daily_claim_decision(
                    account_state, today
                )
                if fresh_reason == "PROTECT_SEVENTH_DAY_BONUS":
                    refreshed_decision_reason = fresh_reason
                refreshed_eff_cadence = (
                    refreshed_cadence if refreshed_cadence is not None else selected_cadence
                )
                refreshed_required_credit_points = required_credit_points_for_daily_decision(
                    account_state,
                    today,
                    refreshed_decision_reason or fresh_reason,
                    refreshed_eff_cadence,
                )
                refreshed_annual_budget = account_annual_credit_budget(
                    account_state,
                    today,
                    required_credit_points=refreshed_required_credit_points,
                )
                refreshed_wallet_reserve_points = wallet_reserve_points_for_daily_decision(
                    refreshed_decision_reason or fresh_reason,
                    refreshed_eff_cadence,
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
                    target_claims_per_week=refreshed_eff_cadence,
                    streak_days=refreshed_situation.get("xiaomi_streak_days"),
                    has_signed_today=refreshed_situation.get("xiaomi_has_signed_today"),
                    live_status_required=(refreshed_eff_cadence is None or refreshed_eff_cadence < adaptive_planner.MAX_CLAIMS_PER_WEEK),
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
                wait_between_accounts(
                    gaps,
                    account_display_name(next_id),
                    unit_seconds=gap_unit_seconds,
                )

    successes = sum(1 for record in results if is_success_record(record))
    failures = sum(1 for record in results if is_failure_record(record))

    next_month_plan = update_fixed_monthly_rotation(
        state, today, target_points=target_points
    )
    refresh_pacing_schedule(
        state, schedule, today, target_points, fallback_points_per_week
    )
    pace_review_outcome = adaptive_planner.run_weekly_pace_controller(
        state,
        today,
        target_points=target_points,
        account_operational_fn=account_operational_health,
        account_balance_date_fn=points_balance_observed_on,
        account_rate_fn=estimate_account_weekly_rate,
        unattributed_drop_fn=lambda acc, day: mi_points_ledger.has_unattributed_decrease_without_redemption(
            acc, today=day
        ),
        current_slot_execution=next_month_plan,
    )
    adaptive_plans = prepare_all_adaptive_plans(state, today, target_points)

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
        post_sched, post_reason, post_cadence = adaptive_daily_claim_decision(acc_state, today)
        post_req_credit = required_credit_points_for_daily_decision(
            acc_state, today, post_reason, post_cadence
        )
        post_calc = practical_reasoning.calculate_account_outlook(
            today=today,
            target_points=target_points,
            account_state=acc_state,
            weekly_pace=adaptive_plans[account_id],
            readiness=post_readiness,
            target_claims_per_week=post_cadence,
            scheduled_claim=post_sched,
            decision_reason=post_reason,
            required_credit_points=post_req_credit,
        )
        entry["post_action_calculation"] = post_calc
        entry["calculation"] = post_calc
        pre_calc = entry.get("pre_action_calculation") or {}
        pre_sched = pre_calc.get("scheduled_claim") if isinstance(pre_calc, dict) else None
        pre_reason = pre_calc.get("decision_reason") if isinstance(pre_calc, dict) else None
        entry["weekly_pace_report"] = {
            "planned_claim_today": pre_sched if isinstance(pre_sched, bool) else post_sched,
            "planned_claim_reason": pre_reason if isinstance(pre_reason, str) else post_reason,
            "target_claims_per_week": post_cadence,
            "pace_status": adaptive_plans[account_id].get("status", "UNMEASURED"),
            "responsibility_month": adaptive_plans[account_id].get("responsibility_month"),
            "responsibility_role": (
                (post_calc.get("calendar_context") or {}).get("responsibility_role")
                or (acc_state.get("weekly_pace") or {}).get("responsibility_role")
            ),
            "next_scheduled_claim_date": adaptive_plans[account_id].get("next_scheduled_claim_date"),
        }

    if next_month_plan.get("rotation_started"):
        rotation_summary = (
            f"{next_month_plan['month']} Primary={next_month_plan['primary_label']}, "
            f"Backup={next_month_plan['backup_label']} ({next_month_plan['slot_status']})"
        )
    else:
        nxt_first = next_month_plan.get("next_scheduled_assignment") or {}
        rotation_summary = (
            f"{next_month_plan.get('month')} NOT_STARTED; begins {nxt_first.get('month', '2027-06')} "
            f"(Primary={nxt_first.get('primary_label', 'KIRTAN')}, Backup={nxt_first.get('backup_label', 'PANAK')})"
        )
    pace_cycle = state.get("weekly_pace_review") or {}
    weekly_pace_summary = (
        f"period {pace_cycle.get('period_start_date')} -> next review {pace_cycle.get('next_review_date')} (IST)"
    )
    reasoning_cycle = {
        "date": today.isoformat(),
        "mode": mode,
        "release_gate_open": release_gate_open,
        "pipeline_stages": list(practical_reasoning.PIPELINE_STAGES),
        "fixed_rotation_summary": rotation_summary,
        "weekly_pace_summary": weekly_pace_summary,
        "weekly_pace_review_executed": bool(pace_review_outcome.get("review_executed")),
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
        slot_summary=slot_watchdog_summary(state, now_ist),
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
        "weekly_pace": {
            str(account_id): {
                "target_claims_per_week": adaptive_plans[account_id].get("target_claims_per_week", 7),
                "status": adaptive_plans[account_id].get("status", "UNMEASURED"),
                "today_claim_scheduled": adaptive_daily_claim_decision(
                    state.get("accounts", {}).get(str(account_id), {}), today
                )[0],
                "responsibility_month": adaptive_plans[account_id].get("responsibility_month"),
            }
            for account_id in ACCOUNT_IDS
        },
    }
    try:
        save_state(state)
    except Exception as exc:
        print(f"ERROR saving manager state: {type(exc).__name__}: {exc}")
        return 1

    adaptive_planner.deliver_weekly_pace_review_notification(
        state, send_telegram, now_ist.isoformat(timespec="seconds")
    )
    pending_notifications_sent = send_pending_balance_notifications(
        state, schedule, target_points
    )
    try:
        save_state(state)
    except Exception as exc:
        print(f"ERROR saving notification state: {type(exc).__name__}: {exc}")
        return 1

    # Actionable account issues are alerted on every claim run, including
    # retries. The saved fingerprint suppresses duplicate alerts until the issue
    # clears. A diagnostic run cannot claim anything, so it must not page the
    # owner about a failure that may only be its own browser step.
    send_manager_issue_alerts(results, state, allow_alerts=(mode == "claim"))
    try:
        save_state(state)
    except Exception as exc:
        print(f"ERROR saving Telegram issue state: {type(exc).__name__}: {exc}")
        return 1

    telegram_sent = False
    if env_bool("MANAGER_NOTIFY_SUMMARY", True):
        # A scheduled day allows two slots to offer the report (06:07 and 08:07
        # IST) so a dropped or badly delayed final slot cannot leave the owner
        # with nothing. The mark keeps it to one report per India day; a manual
        # dispatch always sends, because a person asked for it.
        once_per_day = env_bool("MANAGER_SUMMARY_ONCE_PER_DAY", False)
        if once_per_day and daily_summary_already_sent(state, today):
            print("Daily summary already delivered for today; not sending a second copy.")
        else:
            telegram_sent = send_manager_telegram_report(summary_message, max_chars=3500)
            if telegram_sent and once_per_day:
                mark_daily_summary_sent(state, today)
                try:
                    save_state(state)
                except Exception as exc:
                    print(
                        f"WARNING saving daily-summary mark: {type(exc).__name__}: {exc}"
                    )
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
