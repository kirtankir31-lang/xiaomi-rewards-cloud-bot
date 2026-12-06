#!/usr/bin/env python3
"""Single sequential manager for Xiaomi accounts in the fixed 2,1,3-9 order.

This module deliberately does not import claim.py. Each account runs in a fresh
subprocess with only that account's storage-state secret mapped to the generic
MI_STORAGE_STATE_B64 variable expected by claim.py.
"""
from __future__ import annotations

import adaptive_pacing as adaptive_pacing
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
# Nine active accounts claim daily and share the monthly rotation.
# HIRAL (A6) joins the established order between MAHENDRA and VIMAL.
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


def parse_points(value: str | None) -> int | None:
    if value is None:
        return None
    match = re.search(r"\d+", value.replace(",", ""))
    if not match:
        return None
    try:
        return int(match.group(0))
    except ValueError:
        return None


def parse_bool_value(value: str | None) -> bool | None:
    if value is None:
        return None
    normalized = value.strip().lower()
    if normalized in {"true", "1", "yes", "on"}:
        return True
    if normalized in {"false", "0", "no", "off"}:
        return False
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
    if result_name in PROBATION_SUCCESS_RESULTS:
        # A verified read-only daily monitor is a successful health check,
        # not a missed claim. The trial still requires at least one bot click.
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
    """Exact per-account refill rate for its scheduled target-day anniversary."""
    next_target_day = add_months(target_day, max(1, int(rotation_size)))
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
    if not account_is_rotation_eligible(account_id, state):
        return False
    if not account_claim_probation_progress(state, account_id, today)["complete"]:
        return False
    account = state.get("accounts", {}).get(str(account_id), {})
    try:
        balance = max(0, int(account.get("last_known_points") or 0))
    except (TypeError, ValueError):
        balance = 0
    if balance >= target_points:
        return True
    measured_rate = estimate_account_weekly_rate(account, today)
    rotation_size = len(state.get("account_schedule", {})) or len(ROTATION_ACCOUNT_IDS)
    plan = state.get("account_schedule", {}).get(str(account_id), {})
    target_day = _state_date(plan.get("target_ready_date"))
    required_rate = (
        minimum_weekly_rate_for_account_cycle(target_points, target_day, rotation_size)
        if target_day else minimum_weekly_rate_for_rotation(target_points, rotation_size)
    )
    return measured_rate is not None and measured_rate >= required_rate


def account_can_fill_monthly_slot(
    account_id: int, state: dict[str, Any], today: date, target_month: date,
    target_points: int,
) -> bool:
    if not account_is_calendar_ready(
        account_id, state, today, target_points
    ):
        return False
    estimated_date, _, _, _ = _estimated_ready_date(
        state, account_id, today, target_points,
        positive_int_env("POINTS_PER_WEEK", 170),
    )
    window_end = target_month + timedelta(days=TARGET_WINDOW_DAYS - 1)
    return estimated_date <= window_end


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


def child_environment(account_id: int, storage_state_b64: str, enabled: bool, mode: str) -> dict[str, str]:
    child_env = os.environ.copy()
    # Remove all account-specific credentials from the child process. It receives
    # exactly one account session via the generic variable claim.py already reads.
    for key in list(child_env):
        if key.startswith("MI_STORAGE_STATE_ACCOUNT") or key.startswith("ENABLE_DAILY_CLAIM_ACCOUNT"):
            child_env.pop(key, None)
    child_env["MI_STORAGE_STATE_B64"] = storage_state_b64
    child_env["ENABLE_DAILY_CLAIM"] = "true" if enabled else "false"
    child_env["BOT_MODE"] = mode
    child_env["ACCOUNT_LABEL"] = account_display_name(account_id, prefix="Xiaomi Account")
    # Telegram is managed centrally so one concise summary and deduplicated
    # issue alerts are sent instead of one noisy message per account.
    child_env["TELEGRAM_BOT_TOKEN"] = ""
    child_env["TELEGRAM_CHAT_ID"] = ""
    child_env.pop("CLAIM_ENABLED", None)
    return child_env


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
    if previous_points is not None and current < previous_points:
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


def account_target_deadline(
    account_plan: dict[str, Any], today: date
) -> date:
    """Return this account's next 1-14 readiness-window deadline.

    Accounts keep their assigned monthly turn, then repeat after the nine-slot
    cycle. A missed slot rolls forward to the next turn instead of pretending
    that its already-expired window is still reachable.
    """
    month_start = _state_date(account_plan.get("target_window_start"))
    if month_start is None:
        target_day = _state_date(account_plan.get("target_ready_date"))
        month_start = date(target_day.year, target_day.month, 1) if target_day else add_months(
            date(today.year, today.month, 1), 9
        )
    deadline = month_start + timedelta(days=TARGET_WINDOW_DAYS - 1)
    while deadline < today:
        month_start = add_months(month_start, max(1, len(ROTATION_ACCOUNT_IDS)))
        deadline = month_start + timedelta(days=TARGET_WINDOW_DAYS - 1)
    return deadline


def prepare_adaptive_pacing_plans(
    state: dict[str, Any],
    schedule: dict[str, Any],
    today: date,
    target_points: int,
) -> dict[int, dict[str, Any]]:
    """Prepare stable weekly allocations and the daily action for every account."""
    accounts = state.setdefault("accounts", {})
    decisions: dict[int, dict[str, Any]] = {}
    stored_daily: dict[str, Any] = {}
    for account_id in ROTATION_ACCOUNT_IDS:
        key = str(account_id)
        account_state = accounts.setdefault(key, {"label": account_display_name(account_id)})
        account_state["label"] = account_display_name(account_id)
        account_plan = schedule.get(key, {})
        deadline = account_target_deadline(account_plan, today)
        week_plan = adaptive_pacing.make_weekly_plan(
            account_state, today, deadline, target_points
        )
        decision = adaptive_pacing.daily_claim_decision(account_state, today, week_plan)
        decisions[account_id] = decision
        stored_daily[key] = {
            "action": decision["action"],
            "reason": decision["reason"],
            "bonus_protected": bool(decision.get("bonus_protected")),
            "weekly_tier": week_plan["tier"],
            "deadline": deadline.isoformat(),
        }
    state["adaptive_pacing_meta"] = {
        "version": 1,
        "last_planned_on": today.isoformat(),
        "target_points": target_points,
        "minimum_weekly_points_per_account": adaptive_pacing.MIN_WEEKLY_POINTS,
        "maximum_weekly_points_per_account": adaptive_pacing.FASTEST_WEEKLY_POINTS,
        "seventh_day_daily_plus_bonus": adaptive_pacing.BONUS_DAY_TOTAL,
    }
    state["daily_claim_plan"] = {"date": today.isoformat(), "accounts": stored_daily}
    return decisions


def run_one_account(
    account_id: int,
    state: dict[str, Any],
    mode: str,
    timeout_seconds: int,
    manager_mode: str | None = None,
) -> dict[str, Any]:
    if manager_mode is None:
        manager_mode = mode
    storage_state_b64, enabled = account_configuration(account_id)
    label = account_display_name(account_id)
    record: dict[str, Any] = {
        "account_id": account_id,
        "label": label,
        "configured": bool(storage_state_b64),
        "enabled": enabled,
        "mode": mode,
        "started_utc": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "exit_code": None,
        "result": "SKIPPED",
        "before_points": None,
        "after_points": None,
        "known_points": None,
        "has_signed_today": None,
        "xiaomi_streak": None,
        "streak_source": None,
        "claim_streak_before": None,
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
    run_env = child_environment(account_id, storage_state_b64, enabled, mode)
    print(f"[{label}] Starting {mode} run. Claims enabled: {enabled}.")

    try:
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
        record["has_signed_today"] = parse_bool_value(
            diagnostic.get("rewardcenter_has_signed_today")
        )
        record["xiaomi_streak"] = parse_points(diagnostic.get("rewardcenter_streak"))
        record["streak_source"] = diagnostic.get("rewardcenter_data_source") or None
        record["claim_streak_before"] = parse_points(
            diagnostic.get("rewardcenter_claim_streak_before")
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
    previous_balance = previous.get("last_known_points")
    try:
        previous_balance_int = int(previous_balance) if previous_balance is not None else None
    except (TypeError, ValueError):
        previous_balance_int = None
    actual_balance_delta = (
        int(known_points) - previous_balance_int
        if known_points is not None and previous_balance_int is not None
        else None
    )
    observed_on_ist = datetime.now(IST).date()
    # Record reward before replacing the last streak snapshot so the helper can
    # compare today's seventh-day evidence with yesterday's real Xiaomi state.
    if record["has_signed_today"] is True:
        estimated_reward = adaptive_pacing.record_claim_reward(
            previous,
            observed_on_ist,
            record["has_signed_today"],
            record["xiaomi_streak"],
            actual_balance_delta=actual_balance_delta,
            streak_before_click=record["claim_streak_before"],
        )
        record["estimated_reward_points"] = estimated_reward
    if record["has_signed_today"] is not None and record["xiaomi_streak"] is not None:
        adaptive_pacing.record_streak_observation(
            previous,
            observed_on_ist,
            record["has_signed_today"],
            record["xiaomi_streak"],
            record["streak_source"],
        )
    previous["label"] = label
    previous["last_attempt_utc"] = record["started_utc"]
    previous["last_result"] = record["result"]
    previous["last_exit_code"] = record["exit_code"]
    previous["claims_enabled"] = enabled
    health_observed_at = datetime.now(IST).isoformat(timespec="seconds")
    update_account_session_health(previous, str(record["result"]), health_observed_at)
    if manager_mode == "claim" and enabled and str(record["result"]) != "LOGIN_REQUIRED":
        record_account_claim_probation_result(
            previous, str(record["result"]), observed_on_ist.isoformat()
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
    record["known_points"] = previous.get("last_known_points")
    if manager_mode == "claim" and is_success_record(record):
        # Preserve the legacy first-success marker even when an older/test
        # diagnostic has no structured streak fields. New real diagnostics
        # still persist the actual Xiaomi streak independently above.
        previous.setdefault("claim_started_on", observed_on_ist.isoformat())
    # Monitor-only runs still provide genuine daily balance observations. This
    # is essential: measured earning pace must include deliberate rest days.
    if known_points is not None:
        record_points_observation(previous, observed_on_ist.isoformat(), known_points)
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
    # Deferred accounts cannot earn before their planned activation date.
    # Once claims start, they continue daily and are not re-paused.
    if account_state.get("claim_started_on"):
        earning_start = today
    else:
        plan = state.get("account_schedule", {}).get(str(account_id), {})
        planned_start = _state_date(plan.get("planned_activation_date"))
        earning_start = max(today, planned_start) if planned_start else today
    measured = estimate_account_weekly_rate(account_state, today)
    return earning_start + timedelta(days=days), pace, source, measured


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
    current_available = account_can_fill_monthly_slot(
        current_id, state, today, first_slot_month, target_points
    )
    slot_available = current_available
    replacement_details = None

    if not current_available:
        replacements = []
        for order_index, account_id in enumerate(ROTATION_ACCOUNT_IDS):
            if account_id == original_current_id:
                continue
            if not account_can_fill_monthly_slot(
                account_id, state, today, first_slot_month, target_points
            ):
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
                f"Account {original_current_id} unavailable or unverified; "
                f"Account {current_id} temporarily covers its slot."
            )
        else:
            slot_available = False
            replacement_details = (
                f"Account {original_current_id} does not yet have measured earning capacity "
                "for its monthly window, and no measured replacement is ready."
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

    next_slot_month = add_months(first_slot_month, 1)
    candidates: list[tuple[date, int, int, float, float | None]] = []
    for order_index, account_id in enumerate(ROTATION_ACCOUNT_IDS):
        if account_id == current_id:
            continue
        if not account_can_fill_monthly_slot(
            account_id, state, today, next_slot_month, target_points
        ):
            continue
        ready, pace, source, measured = _estimated_ready_date(
            state, account_id, today, target_points, fallback_points_per_week
        )
        candidates.append((ready, order_index, account_id, pace, measured))

    candidates.sort(key=lambda item: (item[0], item[1]))
    if candidates:
        estimated_ready, _, next_id, next_pace, next_measured_rate = candidates[0]
        selected_from_enabled_account = True
    else:
        current_index = ROTATION_ACCOUNT_IDS.index(current_id)
        next_id = ROTATION_ACCOUNT_IDS[(current_index + 1) % len(ROTATION_ACCOUNT_IDS)]
        estimated_ready, next_pace, _, next_measured_rate = _estimated_ready_date(
            state, next_id, today, target_points, fallback_points_per_week
        )
        selected_from_enabled_account = False

    excluded_ids = {
        account_id for account_id in ROTATION_ACCOUNT_IDS
        if account_requires_manual_reauth(state, account_id)
    }
    if displaced_id in ROTATION_ACCOUNT_IDS:
        excluded_ids.add(int(displaced_id))
    current_index = ROTATION_ACCOUNT_IDS.index(current_id)
    rotated = [
        ROTATION_ACCOUNT_IDS[(current_index + offset) % len(ROTATION_ACCOUNT_IDS)]
        for offset in range(1, len(ROTATION_ACCOUNT_IDS))
    ]
    ranked_verified_ids = [item[2] for item in candidates]
    tail = [item for item in ranked_verified_ids if item not in excluded_ids and item != current_id]
    tail.extend(
        item for item in rotated
        if item not in excluded_ids and item != current_id and item not in tail
    )
    if next_id in tail:
        tail.remove(next_id)
    tail.insert(0, next_id)
    order = [current_id] + tail

    schedule.clear()
    for offset, account_id in enumerate(order):
        month = add_months(first_slot_month, offset)
        schedule[str(account_id)] = {
            "target_ready_month": month.strftime("%Y-%m"),
            "target_ready_date": date(month.year, month.month, TARGET_AIM_DAY).isoformat(),
            "target_window_start": month.isoformat(),
            "target_window_end": (
                month + timedelta(days=TARGET_WINDOW_DAYS - 1)
            ).isoformat(),
        }

    rotation_size = max(1, len(order))
    required_rate = minimum_weekly_rate_for_rotation(target_points, rotation_size)
    healthy_assigned_count = sum(
        1 for account_id in order
        if account_is_calendar_ready(account_id, state, today, target_points)
    )

    annual_calendar: list[dict[str, Any]] = []
    for month_offset in range(12):
        month = add_months(first_slot_month, month_offset)
        account_id = order[month_offset % len(order)]
        account_state = state.get("accounts", {}).get(str(account_id), {})
        storage, enabled = account_configuration(account_id)
        probation = account_claim_probation_progress(state, account_id, today)
        try:
            balance = max(0, int(account_state.get("last_known_points") or 0))
        except (TypeError, ValueError):
            balance = 0
        measured_rate = estimate_account_weekly_rate(account_state, today)
        if month_offset < len(order):
            estimated_date, planning_pace, _, _ = _estimated_ready_date(
                state, account_id, today, target_points, fallback_points_per_week
            )
        elif measured_rate is not None:
            previous_slot = add_months(month, -len(order))
            previous_target_day = date(previous_slot.year, previous_slot.month, TARGET_AIM_DAY)
            days_to_rebuild = math.ceil(target_points * 7 / max(measured_rate, 1.0))
            estimated_date = previous_target_day + timedelta(days=days_to_rebuild)
            planning_pace = measured_rate
        else:
            estimated_date = None
            planning_pace = fallback_points_per_week

        window_end = month + timedelta(days=TARGET_WINDOW_DAYS - 1)
        current_target_day = date(month.year, month.month, TARGET_AIM_DAY)
        steady_required_rate = minimum_weekly_rate_for_account_cycle(
            target_points, current_target_day, len(order)
        )
        if month_offset < len(order):
            pace_start_date, projection_start_date = first_cycle_pace_dates(
                account_state, today,
                date(month.year, month.month, TARGET_AIM_DAY),
                target_points, planning_pace,
            )
            remaining = max(0, target_points - balance)
            days_to_target = math.ceil(remaining * 7 / max(planning_pace, 1.0))
            estimated_date = projection_start_date + timedelta(days=days_to_target)
            slot_required_rate = required_weekly_rate_for_window(
                balance, target_points, pace_start_date, window_end,
            )
        else:
            previous_slot = add_months(month, -len(order))
            previous_target_day = date(previous_slot.year, previous_slot.month, TARGET_AIM_DAY)
            pace_start_date = previous_target_day
            slot_required_rate = steady_required_rate
            if measured_rate is not None:
                days_to_target = math.ceil(target_points * 7 / max(measured_rate, 1.0))
                estimated_date = previous_target_day + timedelta(days=days_to_target)
            else:
                estimated_date = None

        if not storage:
            status = "SETUP_PENDING"
        elif account_requires_manual_reauth(state, account_id):
            status = "LOGIN_REQUIRED"
        elif not enabled:
            status = "CLAIMS_PAUSED"
        elif not probation["complete"]:
            status = "PROBATION_PENDING"
        elif month_offset < len(order) and balance >= target_points:
            status = "ON_TRACK"
        elif measured_rate is None:
            status = "RATE_PENDING"
        elif slot_required_rate is None or measured_rate < slot_required_rate:
            status = "FIRST_CYCLE_PACE_SHORT" if month_offset < len(order) else "LATE"
        elif measured_rate < steady_required_rate:
            status = "BELOW_BREAK_EVEN"
        elif estimated_date is not None and estimated_date > window_end:
            status = "LATE"
        else:
            status = "ON_TRACK"

        annual_calendar.append({
            "month": month.strftime("%Y-%m"),
            "account_id": account_id,
            "label": account_display_name(account_id),
            "target_day": date(month.year, month.month, TARGET_AIM_DAY).isoformat(),
            "window_start": month.isoformat(),
            "window_end": window_end.isoformat(),
            "pace_start_date": pace_start_date.isoformat(),
            "estimated_ready_date": estimated_date.isoformat() if estimated_date else None,
            "planning_rate_points_per_week": planning_pace,
            "measured_weekly_rate_points": measured_rate,
            "required_weekly_rate_points": slot_required_rate,
            "steady_state_required_weekly_rate_points": steady_required_rate,
            "slot_status": status,
            "successful_claim_days": probation["successful_days"],
            "probation_complete": probation["complete"],
        })
    state["annual_calendar"] = annual_calendar
    # Keep a ten-year forecast for inspection; the rotation logic itself is
    # algorithmic and continues beyond this visible horizon indefinitely.
    state["long_range_calendar"] = adaptive_pacing.build_rolling_month_calendar(
        first_slot_month, order, months=120,
        target_day=TARGET_AIM_DAY, window_days=TARGET_WINDOW_DAYS,
    )
    state["long_range_calendar_metadata"] = {
        "generated_on": today.isoformat(),
        "months": 120,
        "first_month": first_slot_month.strftime("%Y-%m"),
        "rotation_accounts": len(order),
        "continues_algorithmically": True,
    }

    configuration_status = (
        f"READY_{healthy_assigned_count}_OF_{len(ROTATION_ACCOUNT_IDS)}"
        if healthy_assigned_count == len(ROTATION_ACCOUNT_IDS)
        else f"INCOMPLETE_{healthy_assigned_count}_OF_{len(ROTATION_ACCOUNT_IDS)}"
    )
    next_target_day = date(next_slot_month.year, next_slot_month.month, TARGET_AIM_DAY)
    next_required_rate = minimum_weekly_rate_for_account_cycle(
        target_points, next_target_day, rotation_size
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
        "recalculated_on": today.isoformat(),
        "current_slot_account_id": current_id,
        "current_slot_available": slot_available,
        "slot_replacement_reason": replacement_details,
        "rotation_size": rotation_size,
        "required_weekly_rate_points": next_required_rate,
        "healthy_assigned_accounts": healthy_assigned_count,
        "required_accounts": len(ROTATION_ACCOUNT_IDS),
        "configuration_status": configuration_status,
    }
    state["next_month_candidate"] = next_plan
    state["calendar_last_recalculated_on"] = today.isoformat()
    return next_plan


def monthly_setup_reminder(state: dict[str, Any], today: date) -> tuple[int, str] | None:
    """Remind on days 20-26 to integrate the next session early enough for claim probation."""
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
    setup_deadline = activation - timedelta(days=7)
    message = (
        f"Xiaomi monthly account setup reminder ({today.strftime('%B %Y')}): prepare {account_display_name(next_id)} (A{next_id}). "
        f"Add its session as GitHub secret MI_STORAGE_STATE_ACCOUNT{next_id}_B64 by "
        f"{setup_deadline.isoformat()} so the manager has time to verify the session. "
        f"Target: 5,000 points by {target_date.isoformat()}, with the readiness window "
        f"{target_month.strftime('%B %Y')} days 1-14. "
        f"The nine active rotation accounts are enabled by default when their session secret is present; set ENABLE_DAILY_CLAIM_ACCOUNT{next_id}=false to pause one. "
        "The daily claim probation checks seven successful claim-days across at least seven elapsed days and requires at least one bot-confirmed click. "
        "These days need not be consecutive and do not prove Xiaomi's seven-day streak bonus. "
        "A measured earning rate requires 28 elapsed days of this account's own balance history. "
        "After verification it uses this account's measured earning rate to rank monthly slots; daily claims continue. "
        "A login failure or replacement session restarts the seven-day probation. "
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
# Probation verifies a healthy daily page/session plus at least one automated
# click; intentional monitor-only days must not make a slow account fail.
PROBATION_SUCCESS_RESULTS = SUCCESS_RESULTS | {"DIAGNOSTIC_ONLY"}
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

    # A mathematically impossible deadline is a real operational issue even
    # when the browser/session run itself succeeded.
    accounts_with_issues = {int(item["account_id"]) for item in issues}
    for account_id in ROTATION_ACCOUNT_IDS:
        if account_id in accounts_with_issues:
            continue
        account_state = accounts.get(str(account_id), {})
        week_plan = account_state.get("adaptive_week_plan", {})
        if not isinstance(week_plan, dict) or week_plan.get("capacity_status") != "MAXIMUM_INSUFFICIENT":
            continue
        required = float(week_plan.get("buffered_required_points_per_week", 0) or 0)
        shortfall = float(week_plan.get("shortfall_points_per_week", 0) or 0)
        deadline = week_plan.get("deadline", "unknown")
        issues.append({
            "account_id": account_id,
            "label": account_display_name(account_id),
            "title": "Monthly 5,000-point deadline exceeds maximum pace",
            "action": (
                f"Current balance and deadline {deadline} require about {required:.1f} "
                f"net points/week, above the {adaptive_pacing.FASTEST_WEEKLY_POINTS}/week maximum. "
                f"The manager is running maximum pace; this account or its monthly slot must be reassessed."
            ),
            "fingerprint": f"capacity|{deadline}|{shortfall:.1f}",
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


def send_manager_issue_alerts(
    results: list[dict[str, Any]], state: dict[str, Any]
) -> bool:
    """Alert immediately on new issues, suppressing repeats until the issue clears."""
    previous = state.get("telegram_issue_state", {})
    if not isinstance(previous, dict):
        previous = {}
    current_issues = collect_manager_issues(results, state)
    current = {
        str(issue["account_id"]): issue["fingerprint"]
        for issue in current_issues
    }
    new_issues = [
        issue for issue in current_issues
        if previous.get(str(issue["account_id"])) != issue["fingerprint"]
    ]

    if not new_issues:
        # Clearing a resolved issue rearms notifications if it happens again later.
        state["telegram_issue_state"] = current
        return False

    if send_telegram(format_manager_issue_alert(new_issues)):
        state["telegram_issue_state"] = current
        return True

    # Keep unresolved issues that were already notified, but do not mark a new
    # alert as sent when Telegram rejected it; the next retry can try again.
    state["telegram_issue_state"] = {
        account_id: fingerprint
        for account_id, fingerprint in previous.items()
        if account_id in current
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
    monitoring = sum(
        str(item.get("result")) in {
            "DIAGNOSTIC_ONLY", "SKIPPED_PACING_WAIT", "SKIPPED_CLAIMS_DISABLED"
        }
        for item in configured
    )

    accounts = state.get("accounts", {}) if isinstance(state, dict) else {}
    today_key = today.isoformat()
    daily_successful = 0
    daily_automated = 0
    has_daily_probation_data = False
    for account_id in ROTATION_ACCOUNT_IDS:
        account_state = accounts.get(str(account_id), {})
        trial = account_state.get("claim_probation", {})
        if not isinstance(trial, dict):
            continue
        successful_days = trial.get("successful_days", [])
        automated_days = trial.get("automated_claim_days", [])
        if not isinstance(successful_days, list):
            successful_days = []
        if not isinstance(automated_days, list):
            automated_days = []
        if today_key in successful_days or today_key in automated_days:
            has_daily_probation_data = True
        daily_successful += today_key in successful_days
        daily_automated += today_key in automated_days

    # Older state files may not yet contain daily probation records. In that
    # case preserve the previous current-run interpretation rather than guessing.
    if not has_daily_probation_data:
        claim_results = {
            "DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
            "DAILY_CLAIM_UI_CONFIRMED",
        }
        daily_automated = sum(
            str(item.get("result")) in claim_results for item in configured
        )
        daily_successful = daily_automated + final_already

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
    pace_parts = []
    for account_id in ROTATION_ACCOUNT_IDS:
        account_state = accounts.get(str(account_id), {})
        weekly_plan = account_state.get("adaptive_week_plan", {})
        if isinstance(weekly_plan, dict):
            pace_parts.append(
                f"{account_display_name(account_id)} {int(weekly_plan.get('tier', 10) or 10)}"
            )
    if pace_parts:
        lines.append("🧠 Weekly pace targets: " + " | ".join(pace_parts) + " points")
    streak_parts = []
    for account_id in ROTATION_ACCOUNT_IDS:
        account_state = accounts.get(str(account_id), {})
        streak = account_state.get("xiaomi_streak")
        observed_on = _state_date(account_state.get("xiaomi_streak_observed_on"))
        if streak is None or observed_on is None:
            continue
        try:
            streak_value = max(0, min(7, int(streak)))
        except (TypeError, ValueError):
            continue
        if observed_on == today:
            state_label = "claimed" if account_state.get("xiaomi_has_signed_today") is True else "pending"
        else:
            state_label = f"last seen {observed_on.isoformat()}"
        streak_parts.append(
            f"{account_display_name(account_id)} {streak_value}/7 ({state_label})"
        )
    if streak_parts:
        lines.append("🔥 Xiaomi streaks: " + " | ".join(streak_parts))
    daily_plan = state.get("daily_claim_plan", {})
    daily_plan_accounts = daily_plan.get("accounts", {}) if isinstance(daily_plan, dict) else {}
    bonus_names = [
        account_display_name(account_id)
        for account_id in ROTATION_ACCOUNT_IDS
        if isinstance(daily_plan_accounts.get(str(account_id)), dict)
        and daily_plan_accounts[str(account_id)].get("bonus_protected")
    ]
    if bonus_names:
        lines.append("🎁 Seventh-day +110 protected today: " + ", ".join(bonus_names))
    if final_already:
        lines.append(f"🔁 Final verification: {final_already} already claimed")
    if measured_changes:
        net_change = sum(measured_changes)
        sign = "+" if net_change > 0 else ""
        lines.append(
            f"💰 Daily balance movement: {sign}{net_change:,} Mi Points "
            f"({len(measured_changes)}/{len(ROTATION_ACCOUNT_IDS)} balances compared)"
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

    long_range = state.get("long_range_calendar", [])
    long_range_end = (
        long_range[-1].get("month")
        if isinstance(long_range, list) and long_range and isinstance(long_range[-1], dict)
        else None
    )
    lines.extend([
        "━━━━━━━━━━━━━━━━━━",
        f"🛡️ Healthy sessions: {healthy_sessions}/{len(ROTATION_ACCOUNT_IDS)}",
    ])
    if long_range_end:
        lines.append(f"🗓️ Rolling monthly rotation forecast: through {long_range_end} (algorithm continues beyond it)")
    if monitoring:
        lines.append(f"⏸️ Not attempted / monitoring: {monitoring}")
    if issues:
        lines.append(f"⚠️ Accounts needing attention: {len(issues)} — details sent separately")
    elif daily_successful == len(ROTATION_ACCOUNT_IDS):
        lines.append("✅ All active accounts completed today's check-in. No account errors.")
    else:
        lines.append("ℹ️ Review required: not all active check-ins are confirmed.")
    return "\n".join(lines)

def main() -> int:
    mode = os.getenv("MANAGER_MODE", "claim").strip().lower()
    if mode not in {"claim", "diagnostic"}:
        print("MANAGER_MODE must be 'claim' or 'diagnostic'.")
        return 2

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
    schedule = initialize_account_schedule(state, today, fallback_points_per_week)
    refresh_pacing_schedule(
        state, schedule, today, target_points, fallback_points_per_week
    )
    pacing_decisions = prepare_adaptive_pacing_plans(
        state, schedule, today, target_points
    )

    print(f"Xiaomi nine-account manager | {now_ist.isoformat()} | mode={mode}")
    print(
        f"Monthly goal: {target_points} points by the 7th, with a valid readiness window "
        f"on days 1-14. Each account needs seven successful daily Xiaomi verifications across at least "
        f"seven elapsed days, including at least one bot-confirmed click, before monthly ranking. "
        f"{fallback_points_per_week}/week is a planning fallback, not proof of earning capacity. "
        f"A measured rate requires {MIN_PACE_OBSERVATION_DAYS} elapsed days of the account's own balance history. "
        "The seven-day claim-verification trial is not a consecutive-streak or streak-bonus test."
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
        "Adaptive pacing: each account receives a weekly 10-60 or 170-point target; "
        "actual Xiaomi streak state and the seventh-day +100 bonus override rest days."
    )
    print("Every enabled account is monitored daily; each receives at least one planned claim per ISO week.")
    print("Reaching 5,000 reduces the account to maintenance pace unless a future deadline requires acceleration.")

    for account_id in ACCOUNT_IDS:
        account_state = state.get("accounts", {}).get(str(account_id), {})
        week_plan = account_state.get("adaptive_week_plan", {})
        decision = pacing_decisions.get(account_id, {})
        print(
            f"  {account_display_name(account_id)}: {week_plan.get('tier', 10)}/week; "
            f"today={decision.get('action', 'monitor')} "
            f"({decision.get('reason', 'no decision')})"
        )

    results: list[dict[str, Any]] = []
    eligible_count = 0
    pacing_wait_count = 0
    for index, account_id in enumerate(ACCOUNT_IDS):
        storage, enabled = account_configuration(account_id)
        account_state = state.get("accounts", {}).get(str(account_id), {})
        needs_reauth = account_requires_manual_reauth(state, account_id)
        is_degraded = account_state.get("session_health") == "degraded"
        daily_decision = pacing_decisions.get(account_id, {
            "action": "claim",
            "reason": "missing adaptive plan; conservative claim fallback",
            "bonus_protected": False,
        })

        if mode == "diagnostic":
            account_mode = "diagnostic"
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
        else:
            account_mode = "claim" if daily_decision["action"] == "claim" else "diagnostic"
            if account_mode == "diagnostic":
                pacing_wait_count += 1
            print(
                f"[{account_display_name(account_id)}] Adaptive decision: {account_mode}; "
                f"{daily_decision['reason']}."
            )

        result = run_one_account(
            account_id, state, account_mode, timeout_seconds, manager_mode=mode
        )

        # A fresh read-only pass may be the first trustworthy view of a new
        # session. Preserve the original planned claim after diagnosis, and
        # independently override a rest day if Xiaomi shows a sixth-day streak.
        should_claim_after_diagnostic = (
            daily_decision.get("action") == "claim"
            or result.get("xiaomi_streak") == 6
        )
        if (
            mode == "claim"
            and account_mode == "diagnostic"
            and enabled
            and result.get("result") == "DIAGNOSTIC_ONLY"
            and result.get("has_signed_today") is False
            and should_claim_after_diagnostic
            and not account_requires_manual_reauth(state, account_id)
            and state.get("accounts", {}).get(str(account_id), {}).get("session_health") == "healthy"
        ):
            if result.get("xiaomi_streak") == 6:
                print(
                    f"[{account_display_name(account_id)}] BONUS GUARD: live Xiaomi state shows "
                    "streak 6/7 and not signed today; running the seventh-day claim now."
                )
            else:
                print(
                    f"[{account_display_name(account_id)}] FIRST-CLAIM GUARD: live session "
                    "diagnostic passed and today's planned claim is still due; claiming now."
                )
            result = run_one_account(
                account_id, state, "claim", timeout_seconds, manager_mode=mode
            )
            daily_plan_state = state.get("daily_claim_plan", {})
            daily_plan_accounts = daily_plan_state.get("accounts", {}) if isinstance(daily_plan_state, dict) else {}
            daily_plan_accounts[str(account_id)] = {
                "action": "claim",
                "reason": "Seventh-day bonus discovered during live read-only inspection and immediately protected",
                "bonus_protected": True,
                "weekly_tier": state.get("accounts", {}).get(str(account_id), {}).get("adaptive_week_plan", {}).get("tier", 10),
                "deadline": state.get("accounts", {}).get(str(account_id), {}).get("adaptive_week_plan", {}).get("deadline"),
            }

        results.append(result)

        launched = bool(storage)
        if launched:
            eligible_count += 1
            remaining_due = False
            for next_id in ACCOUNT_IDS[index + 1:]:
                next_storage, _ = account_configuration(next_id)
                if not next_storage:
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
