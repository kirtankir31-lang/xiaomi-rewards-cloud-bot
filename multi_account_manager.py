#!/usr/bin/env python3
"""Separate sequential manager for Xiaomi Accounts 3-12.

This module deliberately does not import claim.py. Each account runs in a fresh
subprocess with only that account's storage-state secret mapped to the generic
MI_STORAGE_STATE_B64 variable expected by claim.py.
"""
from __future__ import annotations

import json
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
ACCOUNT_IDS = tuple(range(3, 13))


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


def file_signature(path: Path) -> tuple[int, int] | None:
    try:
        stat = path.stat()
        return (stat.st_mtime_ns, stat.st_size)
    except OSError:
        return None


def copy_run_artifacts(
    account_id: int, timestamp: str, previous_screenshots: set[Path],
    previous_diag_signature: tuple[int, int] | None,
) -> Path | None:
    try:
        MANAGER_ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        # Missing artifact storage must not abort the remaining account sequence.
        print(f"[Account {account_id}] Artifact directory warning: {type(exc).__name__}")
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
            print(f"[Account {account_id}] Diagnostic copy warning: {type(exc).__name__}")
            copied_diag = None

    for screenshot in sorted(ARTIFACTS_DIR.glob("points-center-*.png")):
        if screenshot not in previous_screenshots:
            destination = MANAGER_ARTIFACTS_DIR / f"account-{account_id:02d}-{timestamp}-{screenshot.name}"
            try:
                shutil.copy2(screenshot, destination)
            except OSError as exc:
                print(f"[Account {account_id}] Screenshot copy warning: {type(exc).__name__}")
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
    child_env["ACCOUNT_LABEL"] = f"Xiaomi Account {account_id}"
    # Preserve the existing shared selector and Telegram settings from workflow env.
    child_env.pop("CLAIM_ENABLED", None)
    return child_env


def run_one_account(account_id: int, state: dict[str, Any], mode: str, timeout_seconds: int) -> dict[str, Any]:
    storage_state_b64, enabled = account_configuration(account_id)
    label = f"Account {account_id}"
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
    if known_points is not None:
        previous["last_known_points"] = known_points
        previous["points_updated_utc"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    record["known_points"] = previous.get("last_known_points")
    return record


def projected_readiness(points: int | None, target: int, points_per_week: int, today: date) -> str:
    if points is None:
        return "unknown (balance not yet detected)"
    remaining = max(0, target - points)
    if remaining == 0:
        return "target reached; daily checks will continue"
    days = (remaining * 7 + points_per_week - 1) // points_per_week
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


def add_months(first_day: date, months: int) -> date:
    """Return the first day of the month offset from first_day."""
    month_index = first_day.year * 12 + (first_day.month - 1) + months
    return date(month_index // 12, month_index % 12 + 1, 1)


def initialize_account_schedule(state: dict[str, Any], today: date) -> dict[str, Any]:
    """Assign one managed account per month, with seven months to accumulate points.

    A reminder can be sent on days 20-26. If the first run is after day 26,
    begin the plan two months ahead so the user still gets the next reminder
    window before the first account's planned activation month.
    """
    schedule = state.get("account_schedule")
    if not isinstance(schedule, dict):
        schedule = {}
        state["account_schedule"] = schedule
    lead_months = 1 if today.day <= 26 else 2
    anchor_month = add_months(date(today.year, today.month, 1), lead_months)

    for offset, account_id in enumerate(ACCOUNT_IDS):
        key = str(account_id)
        entry = schedule.get(key)
        if not isinstance(entry, dict):
            entry = {}
            schedule[key] = entry
        activation_month = add_months(anchor_month, offset)
        target_month = add_months(activation_month, 7)
        entry.setdefault("planned_activation_month", activation_month.strftime("%Y-%m"))
        entry.setdefault("target_ready_month", target_month.strftime("%Y-%m"))
        entry.setdefault("target_window_start", target_month.isoformat())
        entry.setdefault("target_window_end", (target_month + timedelta(days=14)).isoformat())

    return schedule


def monthly_setup_reminder(state: dict[str, Any], today: date) -> tuple[int, str] | None:
    """Remind during days 20-26 to prepare the next account scheduled to activate."""
    if not 20 <= today.day <= 26:
        return None

    month_key = today.strftime("%Y-%m")
    reminders = state.get("monthly_reminders", {})
    if reminders.get(month_key):
        return None

    schedule = state.get("account_schedule", {})
    upcoming_activation_month = add_months(date(today.year, today.month, 1), 1)
    eligible_missing: list[int] = []
    for account_id in ACCOUNT_IDS:
        secret, _ = account_configuration(account_id)
        planned = schedule.get(str(account_id), {}).get("planned_activation_month")
        if secret or not planned:
            continue
        try:
            planned_month = date.fromisoformat(f"{planned}-01")
        except ValueError:
            continue
        if planned_month <= upcoming_activation_month:
            eligible_missing.append(account_id)

    if not eligible_missing:
        return None

    next_id = eligible_missing[0]
    plan = schedule.get(str(next_id), {})
    activation = date.fromisoformat(f"{plan['planned_activation_month']}-01")
    target_month = date.fromisoformat(f"{plan['target_ready_month']}-01")
    setup_deadline = activation - timedelta(days=1)
    message = (
        f"Xiaomi monthly account setup reminder ({today.strftime('%B %Y')}): prepare Account {next_id}. "
        f"Add its session as GitHub secret MI_STORAGE_STATE_ACCOUNT{next_id}_B64 by "
        f"{setup_deadline.isoformat()} (planned activation: {activation.strftime('%B %Y')}). "
        f"Target readiness window: {target_month.strftime('%B %Y')} days 1-15. "
        f"Keep ENABLE_DAILY_CLAIM_ACCOUNT{next_id} unset/false, run diagnostic mode first, "
        "and enable claims only after the session has been verified. "
        "Never send session JSON or cookies in Telegram or chat."
    )
    # The caller records this reminder only after Telegram confirms delivery.
    return next_id, message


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


def main() -> int:
    mode = os.getenv("MANAGER_MODE", "claim").strip().lower()
    if mode not in {"claim", "diagnostic"}:
        print("MANAGER_MODE must be 'claim' or 'diagnostic'.")
        return 2

    target_points = positive_int_env("TARGET_POINTS", 5000)
    points_per_week = positive_int_env("POINTS_PER_WEEK", 170)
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
    schedule = initialize_account_schedule(state, today)
    print(f"Xiaomi multi-account manager | {now_ist.isoformat()} | mode={mode}")
    print("Monthly readiness plan (170 points/week reference; actual dates depend on credited points):")
    for account_id in ACCOUNT_IDS:
        plan = schedule[str(account_id)]
        print(
            f"  Account {account_id}: activate {plan['planned_activation_month']} "
            f"-> target ready {plan['target_ready_month']} (days 1-15)"
        )
    print("Managed accounts: 3-12 only. Accounts 1 and 2 are not read, changed, or launched here.")
    print(f"Target reference: {target_points} points; planning rate: {points_per_week} points/week.")
    print("The manager does not stop or disable claims when an account reaches the target balance.")

    results: list[dict[str, Any]] = []
    eligible_count = 0
    for index, account_id in enumerate(ACCOUNT_IDS):
        storage, enabled = account_configuration(account_id)
        will_run = bool(storage) and (enabled or mode == "diagnostic")
        result = run_one_account(account_id, state, mode, timeout_seconds)
        results.append(result)
        if will_run:
            eligible_count += 1
            remaining_configured = any(
                account_configuration(next_id)[0]
                and (account_configuration(next_id)[1] or mode == "diagnostic")
                for next_id in ACCOUNT_IDS[account_id - ACCOUNT_IDS[0] + 1:]
            )
            if remaining_configured:
                gap = random.choice(gaps)
                print(f"Waiting {gap} minutes before the next configured account.")
                time.sleep(gap * 60)

    summaries: list[str] = []
    summaries.append(f"Xiaomi Multi-Account Manager — {today.isoformat()} ({mode})")
    successes = 0
    failures = 0
    for record in results:
        account_id = record["account_id"]
        account_state = state.get("accounts", {}).get(str(account_id), {})
        points = account_state.get("last_known_points")
        result_name = str(record.get("result", "UNKNOWN"))
        if is_success_record(record):
            successes += 1
        if is_failure_record(record):
            failures += 1
        if record.get("configured"):
            projection = projected_readiness(points, target_points, points_per_week, today)
            points_text = str(points) if points is not None else "not detected"
            target_month = schedule.get(str(account_id), {}).get("target_ready_month", "unplanned")
            summaries.append(
                f"A{account_id}: {result_name} | points={points_text} | "
                f"projected 5,000: {projection} | planned-ready window: {target_month} days 1-15"
            )
        else:
            summaries.append(f"A{account_id}: {result_name} | session secret missing")

    reminder = monthly_setup_reminder(state, today)
    if reminder:
        _, reminder_text = reminder
        summaries.append(reminder_text)

    summaries.append(f"Configured runs: {eligible_count}; claim results: {successes}; errors: {failures}.")
    summaries.append("Accounts 1-2 were left untouched. Reaching 5,000 does not stop future daily attempts.")
    summary_message = "\n".join(summaries)
    print(summary_message)

    state["last_manager_run_ist"] = now_ist.isoformat()
    state["target_points"] = target_points
    state["planning_points_per_week"] = points_per_week
    state["last_mode"] = mode
    state["last_run_summary"] = {
        "date_ist": today.isoformat(),
        "configured_accounts_attempted": eligible_count,
        "claim_result_count": successes,
        "error_count": failures,
    }
    try:
        save_state(state)
    except Exception as exc:
        print(f"ERROR saving manager state: {type(exc).__name__}: {exc}")
        return 1

    telegram_sent = send_telegram(summary_message[:3900])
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
