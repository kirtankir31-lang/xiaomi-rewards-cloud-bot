"""Persistent, reset-aware per-account Xiaomi Daily Fire streak memory.

Tracks verified IST calendar-day claims, confirmed missed days, and verified
seventh-day weekly bonus completions independently per account, while keeping
fresh Xiaomi reward-center API state authoritative and failing safely when
history is incomplete or conflicts with live observations.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    IST = ZoneInfo("Asia/Kolkata")
except ZoneInfoNotFoundError:
    IST = timezone(timedelta(hours=5, minutes=30), name="IST")

STREAK_MEMORY_KEY = "streak_memory"
STREAK_MEMORY_SCHEMA_VERSION = 1
MAX_RETAINED_DAYS = 400
MAX_RETAINED_DISCREPANCIES = 100
VALID_WEEKLY_BONUS_SOURCES = frozenset({
    "daily_fire_seventh_day_claim",
    "rewardcenter_api_day_seven",
})


def parse_ist_datetime(value: str | datetime) -> datetime:
    """Parse a timezone-aware ISO datetime and convert it to Asia/Kolkata."""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise ValueError("Timestamp must be a non-empty timezone-aware ISO datetime.")
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        parsed = datetime.fromisoformat(raw)
    else:
        raise ValueError("Timestamp must be a timezone-aware ISO datetime.")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("Timestamp must include a timezone offset.")
    return parsed.astimezone(IST)


def parse_ist_date(value: str | date | datetime) -> date:
    """Parse a strict IST calendar date from date, YYYY-MM-DD, or aware datetime."""
    if isinstance(value, datetime):
        return parse_ist_datetime(value).date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        raise ValueError("Date must be a date, aware ISO datetime, or YYYY-MM-DD string.")
    raw = value.strip()
    if len(raw) == 10:
        return date.fromisoformat(raw)
    if "T" in raw or " " in raw:
        return parse_ist_datetime(raw).date()
    raise ValueError("Date must be YYYY-MM-DD or timezone-aware ISO datetime.")


def ensure_streak_memory(account_state: dict[str, Any]) -> dict[str, Any]:
    """Initialize or normalize one account's persistent streak memory."""
    if not isinstance(account_state, dict):
        raise ValueError("account_state must be a dictionary.")
    memory = account_state.get(STREAK_MEMORY_KEY)
    if (
        not isinstance(memory, dict)
        or memory.get("schema_version") != STREAK_MEMORY_SCHEMA_VERSION
    ):
        memory = {
            "schema_version": STREAK_MEMORY_SCHEMA_VERSION,
            "daily_records": {},
            "discrepancies": [],
            "conflict_active": False,
        }
        account_state[STREAK_MEMORY_KEY] = memory
    if not isinstance(memory.get("daily_records"), dict):
        memory["daily_records"] = {}
    if not isinstance(memory.get("discrepancies"), list):
        memory["discrepancies"] = []
    if type(memory.get("conflict_active")) is not bool:
        memory["conflict_active"] = bool(memory.get("discrepancies"))
    return memory


def _prune_daily_records(records: dict[str, Any]) -> None:
    if len(records) <= MAX_RETAINED_DAYS:
        return
    valid_keys = sorted(k for k in records if isinstance(k, str))
    for stale_key in valid_keys[:-MAX_RETAINED_DAYS]:
        records.pop(stale_key, None)


def record_verified_daily_claim(
    account_state: dict[str, Any],
    *,
    claimed_at: str | datetime,
    source: str = "verified_claim_result",
    claim_id: str | None = None,
) -> dict[str, Any]:
    """Record one verified IST daily check-in idempotently."""
    if not isinstance(source, str) or not source.strip():
        raise ValueError("Claim source must be a non-empty string.")
    source_text = source.strip()[:80]
    ist_dt = parse_ist_datetime(claimed_at)
    day_iso = ist_dt.date().isoformat()
    ts_iso = ist_dt.isoformat(timespec="seconds")

    memory = ensure_streak_memory(account_state)
    records = memory["daily_records"]
    existing = records.get(day_iso)

    dedupe_key = (claim_id.strip() if isinstance(claim_id, str) and claim_id.strip() else f"claim:{day_iso}")
    if isinstance(existing, dict) and existing.get("status") == "claimed":
        seen_ids = existing.setdefault("claim_ids", [])
        if not isinstance(seen_ids, list):
            seen_ids = []
            existing["claim_ids"] = seen_ids
        sources = existing.setdefault("sources", [])
        if not isinstance(sources, list):
            sources = []
            existing["sources"] = sources
        if source_text not in sources:
            sources.append(source_text)
        if dedupe_key not in seen_ids:
            seen_ids.append(dedupe_key)
        # Keep claimed timestamp consistent without double-counting the day.
        if not existing.get("claimed_at"):
            existing["claimed_at"] = ts_iso
        return {"recorded": False, "reason": "duplicate_daily_claim", "date": day_iso, "record": dict(existing)}

    entry = {
        "date": day_iso,
        "status": "claimed",
        "claimed_at": ts_iso,
        "sources": [source_text],
        "claim_ids": [dedupe_key],
        "weekly_bonus_verified": False,
        "weekly_bonus_points": 0,
        "weekly_bonus_source": None,
        "weekly_bonus_confirmed_at": None,
        "weekly_bonus_events": [],
    }
    records[day_iso] = entry
    _prune_daily_records(records)
    return {"recorded": True, "date": day_iso, "record": dict(entry)}


def record_confirmed_missed_day(
    account_state: dict[str, Any],
    *,
    missed_on: str | date | datetime,
    reason: str = "confirmed_missed_claim",
    confirmed_at: str | datetime | None = None,
) -> dict[str, Any]:
    """Record a confirmed missed IST calendar day; never inferred from empty history."""
    day = parse_ist_date(missed_on)
    day_iso = day.isoformat()
    reason_text = str(reason).strip()[:160] or "confirmed_missed_claim"
    ts_iso = (
        parse_ist_datetime(confirmed_at).isoformat(timespec="seconds")
        if confirmed_at is not None
        else None
    )

    memory = ensure_streak_memory(account_state)
    records = memory["daily_records"]
    existing = records.get(day_iso)
    if isinstance(existing, dict) and existing.get("status") == "claimed":
        raise ValueError(f"Cannot mark verified claimed date {day_iso} as missed.")
    if isinstance(existing, dict) and existing.get("status") == "missed":
        return {"recorded": False, "reason": "duplicate_missed_day", "date": day_iso, "record": dict(existing)}

    entry = {
        "date": day_iso,
        "status": "missed",
        "reason": reason_text,
        "confirmed_at": ts_iso,
        "weekly_bonus_verified": False,
        "weekly_bonus_points": 0,
    }
    records[day_iso] = entry
    _prune_daily_records(records)
    return {"recorded": True, "date": day_iso, "record": dict(entry)}


def record_verified_weekly_bonus(
    account_state: dict[str, Any],
    *,
    credited_at: str | datetime,
    bonus_points: int = 100,
    source: str,
    bonus_id: str | None = None,
    expected_credit_points: int | None = None,
) -> dict[str, Any]:
    """Anchor seventh-day cycle completion using verified Xiaomi bonus evidence only.

    Arbitrary +100 balance changes outside verified Xiaomi seventh-day claim or
    API evidence are strictly rejected.
    """
    if not isinstance(source, str) or source.strip() not in VALID_WEEKLY_BONUS_SOURCES:
        raise ValueError(
            "Weekly bonus requires verified Xiaomi seventh-day evidence "
            f"(one of {sorted(VALID_WEEKLY_BONUS_SOURCES)}); arbitrary balance changes are rejected."
        )
    source_text = source.strip()
    if type(bonus_points) is not int or bonus_points != 100:
        raise ValueError("Verified Xiaomi seventh-day bonus_points must equal 100.")
    if source_text == "daily_fire_seventh_day_claim" and expected_credit_points is not None:
        if type(expected_credit_points) is not int or expected_credit_points != 110:
            raise ValueError(
                "daily_fire_seventh_day_claim requires expected_credit_points == 110."
            )

    ist_dt = parse_ist_datetime(credited_at)
    day_iso = ist_dt.date().isoformat()
    ts_iso = ist_dt.isoformat(timespec="seconds")
    b_id = bonus_id.strip() if isinstance(bonus_id, str) and bonus_id.strip() else f"weekly-bonus:{day_iso}"

    memory = ensure_streak_memory(account_state)
    records = memory["daily_records"]
    existing = records.get(day_iso)
    if isinstance(existing, dict) and existing.get("status") == "missed":
        raise ValueError(f"Cannot attach weekly bonus to confirmed missed date {day_iso}.")

    if not isinstance(existing, dict) or existing.get("status") != "claimed":
        record_verified_daily_claim(
            account_state,
            claimed_at=ist_dt,
            source=source_text,
            claim_id=b_id,
        )
        existing = records[day_iso]

    bonus_events = existing.setdefault("weekly_bonus_events", [])
    if not isinstance(bonus_events, list):
        bonus_events = []
        existing["weekly_bonus_events"] = bonus_events

    if existing.get("weekly_bonus_verified") is True or b_id in bonus_events:
        if b_id not in bonus_events:
            bonus_events.append(b_id)
        return {
            "recorded": False,
            "reason": "duplicate_weekly_bonus",
            "date": day_iso,
            "record": dict(existing),
        }

    bonus_events.append(b_id)
    existing["weekly_bonus_verified"] = True
    existing["weekly_bonus_points"] = 100
    existing["weekly_bonus_source"] = source_text
    existing["weekly_bonus_confirmed_at"] = ts_iso
    return {"recorded": True, "date": day_iso, "record": dict(existing)}


def _compute_reconstructed_run(
    records: dict[str, Any],
    today: date,
    *,
    max_lookback_days: int = 30,
) -> dict[str, Any]:
    today_iso = today.isoformat()
    today_rec = records.get(today_iso)

    if isinstance(today_rec, dict) and today_rec.get("status") == "missed":
        return {
            "status": "KNOWN",
            "streak_days": 0,
            "signed_today": False,
            "cycle_completed_today": False,
            "cycle_completed_before_today": False,
            "reset_detected": True,
            "boundary": "today_missed",
        }

    include_today = isinstance(today_rec, dict) and today_rec.get("status") == "claimed"
    anchor_end = today if include_today else (today - timedelta(days=1))
    signed_today: bool | None = True if include_today else None

    if not include_today:
        prev_rec = records.get(anchor_end.isoformat())
        if not isinstance(prev_rec, dict):
            return {
                "status": "UNKNOWN",
                "streak_days": None,
                "signed_today": None,
                "cycle_completed_today": False,
                "cycle_completed_before_today": False,
                "reset_detected": False,
                "boundary": "missing_prior_day",
            }
        prev_status = prev_rec.get("status")
        if prev_status == "missed":
            return {
                "status": "KNOWN",
                "streak_days": 0,
                "signed_today": None,
                "cycle_completed_today": False,
                "cycle_completed_before_today": False,
                "reset_detected": True,
                "boundary": "prior_day_missed",
            }
        if prev_status == "claimed" and prev_rec.get("weekly_bonus_verified") is True:
            # Yesterday finished a 7-day cycle; today begins at 0 until today claims.
            return {
                "status": "KNOWN",
                "streak_days": 0,
                "signed_today": None,
                "cycle_completed_today": False,
                "cycle_completed_before_today": True,
                "reset_detected": False,
                "boundary": "weekly_bonus_rollover",
            }
        if prev_status != "claimed":
            return {
                "status": "UNKNOWN",
                "streak_days": None,
                "signed_today": None,
                "cycle_completed_today": False,
                "cycle_completed_before_today": False,
                "reset_detected": False,
                "boundary": "invalid_prior_record",
            }

    # Walk backwards day-by-day across consecutive claimed IST calendar days.
    anchor_rec = records.get(anchor_end.isoformat())
    anchor_is_bonus = (
        isinstance(anchor_rec, dict) and anchor_rec.get("weekly_bonus_verified") is True
    )
    count = 0
    cursor = anchor_end
    for _ in range(max_lookback_days):
        rec = records.get(cursor.isoformat())
        if not isinstance(rec, dict):
            if anchor_is_bonus and include_today and count == 7:
                return {
                    "status": "KNOWN",
                    "streak_days": 7,
                    "signed_today": True,
                    "cycle_completed_today": True,
                    "cycle_completed_before_today": False,
                    "reset_detected": False,
                    "boundary": "seventh_day_bonus_anchor",
                }
            return {
                "status": "UNKNOWN",
                "streak_days": None,
                "signed_today": signed_today,
                "cycle_completed_today": False,
                "cycle_completed_before_today": False,
                "reset_detected": False,
                "boundary": "incomplete_history_gap",
            }
        st = rec.get("status")
        if st == "missed":
            return {
                "status": "KNOWN",
                "streak_days": count,
                "signed_today": signed_today,
                "cycle_completed_today": include_today and (anchor_is_bonus or count == 7),
                "cycle_completed_before_today": False,
                "reset_detected": False,
                "boundary": "confirmed_missed_day",
            }
        if st != "claimed":
            return {
                "status": "UNKNOWN",
                "streak_days": None,
                "signed_today": signed_today,
                "cycle_completed_today": False,
                "cycle_completed_before_today": False,
                "reset_detected": False,
                "boundary": "invalid_record_status",
            }
        if cursor < anchor_end and rec.get("weekly_bonus_verified") is True:
            return {
                "status": "KNOWN",
                "streak_days": count,
                "signed_today": signed_today,
                "cycle_completed_today": include_today and (anchor_is_bonus or count == 7),
                "cycle_completed_before_today": False,
                "reset_detected": False,
                "boundary": "prior_weekly_bonus",
            }
        count += 1
        if count > 7:
            return {
                "status": "UNKNOWN",
                "streak_days": None,
                "signed_today": signed_today,
                "cycle_completed_today": False,
                "cycle_completed_before_today": False,
                "reset_detected": False,
                "boundary": "missing_seventh_day_bonus_anchor",
            }
        if count == 7 and anchor_is_bonus and include_today:
            return {
                "status": "KNOWN",
                "streak_days": 7,
                "signed_today": True,
                "cycle_completed_today": True,
                "cycle_completed_before_today": False,
                "reset_detected": False,
                "boundary": "seventh_day_bonus_completed",
            }
        cursor -= timedelta(days=1)

    return {
        "status": "UNKNOWN",
        "streak_days": None,
        "signed_today": signed_today,
        "cycle_completed_today": False,
        "cycle_completed_before_today": False,
        "reset_detected": False,
        "boundary": "lookback_limit_reached",
    }


def reconstruct_streak_from_history(
    account_state: dict[str, Any],
    *,
    as_of_date: str | date | datetime,
    max_lookback_days: int = 30,
    respect_conflict: bool = True,
) -> dict[str, Any]:
    """Reconstruct an account's reset-aware streak strictly from persistent IST history."""
    today = parse_ist_date(as_of_date)
    memory = account_state.get(STREAK_MEMORY_KEY) if isinstance(account_state, dict) else None
    if not isinstance(memory, dict) or not isinstance(memory.get("daily_records"), dict):
        return {
            "status": "UNKNOWN",
            "streak_days": None,
            "signed_today": None,
            "current_day_verification_required": True,
            "as_of_date": today.isoformat(),
            "cycle_completed_today": False,
            "cycle_completed_before_today": False,
            "reset_detected": False,
            "next_claim_streak_day": None,
            "conflict_active": False,
            "discrepancy_count": 0,
            "boundary": "uninitialized",
        }

    records = memory["daily_records"]
    discrepancies = memory.get("discrepancies", [])
    conflict_active = bool(memory.get("conflict_active"))
    run = _compute_reconstructed_run(records, today, max_lookback_days=max_lookback_days)

    if respect_conflict and conflict_active:
        return {
            "status": "CONFLICT",
            "streak_days": None,
            "raw_reconstructed_streak_days": run["streak_days"],
            "raw_reconstructed_status": run["status"],
            "signed_today": None,
            "current_day_verification_required": True,
            "as_of_date": today.isoformat(),
            "cycle_completed_today": False,
            "cycle_completed_before_today": False,
            "reset_detected": False,
            "next_claim_streak_day": None,
            "conflict_active": True,
            "discrepancy_count": len(discrepancies) if isinstance(discrepancies, list) else 0,
            "boundary": "conflict_hold",
        }

    streak_days = run["streak_days"]
    signed_today = run["signed_today"]
    next_day = None
    if run["status"] == "KNOWN" and type(streak_days) is int and signed_today is None and streak_days < 7:
        next_day = streak_days + 1
    return {
        **run,
        "current_day_verification_required": signed_today is None,
        "as_of_date": today.isoformat(),
        "next_claim_streak_day": next_day,
        "conflict_active": conflict_active,
        "discrepancy_count": len(discrepancies) if isinstance(discrepancies, list) else 0,
    }


def is_day_claimed(account_state: dict[str, Any], day: str | date | datetime) -> bool:
    """Return True only when the given IST date has a verified claim and no active conflict."""
    target = parse_ist_date(day).isoformat()
    memory = account_state.get(STREAK_MEMORY_KEY) if isinstance(account_state, dict) else None
    if not isinstance(memory, dict) or memory.get("conflict_active"):
        return False
    rec = memory.get("daily_records", {}).get(target)
    return isinstance(rec, dict) and rec.get("status") == "claimed"


def reconcile_live_streak_observation(
    account_state: dict[str, Any],
    *,
    has_signed_today: bool,
    streak_days: int,
    observed_at: str | datetime,
) -> dict[str, Any]:
    """Reconcile authoritative Xiaomi API status against persistent streak memory.

    Detects manual claims when has_signed_today=True, anchors Day 7 completion on
    streak_days==7, and preserves any discrepancy when live and reconstructed state
    disagree so offline fallback fails safely.
    """
    if type(has_signed_today) is not bool:
        raise ValueError("has_signed_today must be a boolean.")
    if type(streak_days) is not int or not 0 <= streak_days <= 7:
        raise ValueError("streak_days must be an integer between 0 and 7.")

    ist_dt = parse_ist_datetime(observed_at)
    today = ist_dt.date()
    today_iso = today.isoformat()
    ts_iso = ist_dt.isoformat(timespec="seconds")

    memory = ensure_streak_memory(account_state)
    records = memory["daily_records"]
    existing_today = records.get(today_iso)
    prior = reconstruct_streak_from_history(
        account_state, as_of_date=today, respect_conflict=False
    )

    conflict_reason: str | None = None
    if has_signed_today:
        if isinstance(existing_today, dict) and existing_today.get("status") == "missed":
            conflict_reason = (
                f"Live Xiaomi API reports has_signed_today=True (streak={streak_days}) "
                f"on {today_iso}, conflicting with confirmed missed history."
            )
        elif prior["status"] == "KNOWN" and type(prior["streak_days"]) is int:
            already_claimed_in_history = (
                isinstance(existing_today, dict) and existing_today.get("status") == "claimed"
            )
            expected_live = (
                prior["streak_days"]
                if already_claimed_in_history
                else prior["streak_days"] + 1
            )
            if streak_days != expected_live:
                conflict_reason = (
                    f"Live Xiaomi API streak={streak_days} conflicts with "
                    f"reconstructed post-claim streak={expected_live} on {today_iso}."
                )
    else:
        if isinstance(existing_today, dict) and existing_today.get("status") == "claimed":
            conflict_reason = (
                f"Live Xiaomi API reports has_signed_today=False (streak={streak_days}) "
                f"on {today_iso}, conflicting with recorded claim in streak memory."
            )
        elif prior["status"] == "KNOWN" and type(prior["streak_days"]) is int:
            if streak_days != prior["streak_days"]:
                conflict_reason = (
                    f"Live Xiaomi API pre-claim streak={streak_days} conflicts with "
                    f"reconstructed streak={prior['streak_days']} on {today_iso}."
                )

    discrepancy: dict[str, Any] | None = None
    if conflict_reason is not None:
        discrepancy = {
            "date": today_iso,
            "recorded_at": ts_iso,
            "live_has_signed_today": has_signed_today,
            "live_streak_days": streak_days,
            "reconstructed_streak_days": prior.get("streak_days"),
            "reconstructed_status": prior.get("status"),
            "reason": conflict_reason,
        }
        memory["discrepancies"].append(discrepancy)
        if len(memory["discrepancies"]) > MAX_RETAINED_DISCREPANCIES:
            memory["discrepancies"] = memory["discrepancies"][-MAX_RETAINED_DISCREPANCIES:]
        memory["conflict_active"] = True

    if has_signed_today and conflict_reason is None:
        record_verified_daily_claim(
            account_state,
            claimed_at=ist_dt,
            source="rewardcenter_api",
            claim_id=f"api-signed:{today_iso}",
        )
        if streak_days == 7:
            record_verified_weekly_bonus(
                account_state,
                credited_at=ist_dt,
                bonus_points=100,
                source="rewardcenter_api_day_seven",
                bonus_id=f"api-day7:{today_iso}",
            )

    return {
        "conflict": conflict_reason is not None,
        "discrepancy": discrepancy,
        "live_streak_days": streak_days,
        "live_has_signed_today": has_signed_today,
        "observed_on": today_iso,
    }


def resolve_effective_streak_state(
    account_state: dict[str, Any],
    today: str | date | datetime,
) -> dict[str, Any]:
    """Return authoritative live API streak when observed today, else consistent reconstructed history."""
    target_day = parse_ist_date(today)
    if isinstance(account_state, dict):
        obs_raw = account_state.get("xiaomi_streak_observed_at") or account_state.get("xiaomi_streak_observed_date")
        obs_date: date | None = None
        if obs_raw:
            try:
                obs_date = parse_ist_date(obs_raw)
            except ValueError:
                obs_date = None
        api_streak = account_state.get("xiaomi_streak_days")
        api_signed = account_state.get("xiaomi_has_signed_today")
        api_source = account_state.get("xiaomi_streak_source")
        if (
            obs_date == target_day
            and type(api_streak) is int
            and 0 <= api_streak <= 7
            and type(api_signed) is bool
            and (api_source in (None, "rewardcenter_api"))
        ):
            memory = account_state.get(STREAK_MEMORY_KEY)
            conflict_active = isinstance(memory, dict) and bool(memory.get("conflict_active"))
            return {
                "source": "rewardcenter_api",
                "status": "KNOWN",
                "streak_days": api_streak,
                "signed_today": api_signed,
                "current_day_verification_required": False,
                "conflict_active": conflict_active,
            }

    reconstructed = reconstruct_streak_from_history(
        account_state, as_of_date=target_day, respect_conflict=True
    )
    return {
        "source": "reconstructed_history" if reconstructed["status"] == "KNOWN" else "unavailable",
        **reconstructed,
    }


def current_day_claim_availability(
    account_state: dict[str, Any],
    today: str | date | datetime,
) -> dict[str, Any]:
    """Require current-day Xiaomi verification to prove a claim is still available today.

    Historical streak reconstruction alone never proves today's claim is unclaimed.
    """
    target_day = parse_ist_date(today)
    effective = resolve_effective_streak_state(account_state, target_day)
    if effective["source"] == "rewardcenter_api":
        available = not bool(effective["signed_today"])
        return {
            "claim_available": available,
            "reason": "CURRENT_DAY_LIVE_API_AVAILABLE" if available else "XIAOMI_ALREADY_SIGNED_TODAY",
            "verification_source": "rewardcenter_api",
        }
    if is_day_claimed(account_state, target_day):
        return {
            "claim_available": False,
            "reason": "XIAOMI_ALREADY_SIGNED_TODAY",
            "verification_source": "reconstructed_history",
        }
    return {
        "claim_available": None,
        "reason": "CURRENT_DAY_VERIFICATION_REQUIRED",
        "verification_source": effective["source"],
    }
