"""Shared atomic persistence, fresh wallet snapshot, and SHA-256 helpers for owner CLIs."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    IST = ZoneInfo("Asia/Kolkata")
except ZoneInfoNotFoundError:
    # India has no daylight-saving changes; fixed offset is a safe Windows fallback.
    IST = timezone(timedelta(hours=5, minutes=30))


def require_fresh_wallet_snapshot(
    account: dict[str, Any],
    *,
    expected_balance_after: int,
    today_ist: date,
    action_description: str = "recording a redemption",
    after_flag_name: str = "--balance-after",
) -> None:
    """Verify the saved wallet snapshot matches expected post-event balance on today IST."""
    saved_points = account.get("last_known_points")
    if type(saved_points) is not int or saved_points != expected_balance_after:
        raise ValueError(
            f"Saved wallet balance does not match {after_flag_name}; run a fresh "
            f"read-only diagnostic first after {action_description}."
        )
    observed_raw = account.get("points_updated_utc")
    if not isinstance(observed_raw, str) or not observed_raw.strip():
        raise ValueError(
            "Saved wallet balance has no observation timestamp; run a fresh read-only diagnostic first."
        )
    try:
        observed_at = datetime.fromisoformat(observed_raw.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(
            "Saved wallet observation timestamp is invalid; run a fresh read-only diagnostic first."
        ) from exc
    if observed_at.tzinfo is None:
        observed_at = observed_at.replace(tzinfo=timezone.utc)
    if observed_at.astimezone(IST).date() != today_ist:
        raise ValueError(
            "Saved wallet balance was not observed on the current India date; "
            "run a fresh read-only diagnostic before persisting ledger updates."
        )


def file_sha256(path: Path) -> str:
    """Return the hex SHA-256 digest of a file."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_verified_state_file(state_file: Path) -> tuple[dict[str, Any], str]:
    """Read, hash, and structurally validate the manager JSON state file."""
    if not state_file.is_file():
        raise FileNotFoundError(f"Manager state file not found: {state_file}")
    original_bytes = state_file.read_bytes()
    expected_sha256 = hashlib.sha256(original_bytes).hexdigest()
    original_state = json.loads(original_bytes.decode("utf-8"))
    if not isinstance(original_state, dict) or not isinstance(original_state.get("accounts"), dict):
        raise ValueError("Manager state has no valid accounts object")
    return original_state, expected_sha256


def atomic_write_json_with_backup(
    state_file: Path,
    state: dict[str, Any],
    *,
    expected_sha256: str,
    backup_tag: str = "pre-redemption",
    _before_replace_hook: Callable[[Path], None] | None = None,
) -> str:
    """Write JSON state atomically with SHA-256 optimistic concurrency and timestamped backup."""
    if file_sha256(state_file) != expected_sha256:
        raise RuntimeError(
            "State file changed concurrently since it was read; aborting without overwriting."
        )
    stamp = datetime.now(IST).strftime("%Y%m%dT%H%M%S%f")
    backup = state_file.with_name(f"{state_file.name}.{backup_tag}.{stamp}.bak")
    shutil.copy2(state_file, backup)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{state_file.name}.",
        suffix=".tmp",
        dir=str(state_file.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(state, indent=2, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        if _before_replace_hook is not None:
            _before_replace_hook(state_file)
        if file_sha256(state_file) != expected_sha256:
            raise RuntimeError(
                "State file changed concurrently since it was read; aborting without overwriting."
            )
        os.replace(tmp_path, state_file)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        if backup.exists():
            backup.unlink(missing_ok=True)
        raise
    return str(backup)
