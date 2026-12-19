"""Persistent, reset-aware per-account Xiaomi Daily Fire streak memory.

Tracks verified IST calendar-day claims, confirmed missed days, auditable
reset-boundary events, API-derived initial/recovery anchors, conflict
discrepancies + resolutions, and verified seventh-day weekly bonus completions
independently per account, while keeping fresh Xiaomi reward-center API state
authoritative and failing safely when history is incomplete or conflicts with
live observations.
"""
from __future__ import annotations

import copy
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
MAX_RETAINED_ANCHORS = 100
MAX_RETAINED_RESETS = 100
MAX_RETAINED_DISCREPANCIES = 100
MAX_RETAINED_RESOLUTIONS = 100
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
            "api_anchors": [],
            "reset_boundary_events": [],
            "discrepancies": [],
            "conflict_resolutions": [],
            "conflict_active": False,
            "pending_live_anchor": None,
            "legacy_unverified_dates": [],
        }
        account_state[STREAK_MEMORY_KEY] = memory
    if not isinstance(memory.get("daily_records"), dict):
        memory["daily_records"] = {}
    for list_key in (
        "api_anchors",
        "reset_boundary_events",
        "discrepancies",
        "conflict_resolutions",
        "legacy_unverified_dates",
    ):
        if not isinstance(memory.get(list_key), list):
            memory[list_key] = []
    if type(memory.get("conflict_active")) is not bool:
        memory["conflict_active"] = bool(memory["discrepancies"])
    if "pending_live_anchor" not in memory:
        memory["pending_live_anchor"] = None
    return memory


def _prune_daily_records(records: dict[str, Any]) -> None:
    if len(records) <= MAX_RETAINED_DAYS:
        return
    valid_keys = sorted(k for k in records if isinstance(k, str))
    for stale_key in valid_keys[:-MAX_RETAINED_DAYS]:
        records.pop(stale_key, None)


def _trim_tail(items: list[Any], limit: int) -> None:
    if len(items) > limit:
        del items[:-limit]


def _validate_live_api_inputs(
    *,
    has_signed_today: bool,
    streak_days: int,
    observed_at: str | datetime,
) -> datetime:
    if type(has_signed_today) is not bool:
        raise ValueError("has_signed_today must be a boolean.")
    if type(streak_days) is not int or not 0 <= streak_days <= 7:
        raise ValueError("streak_days must be an integer between 0 and 7.")
    if has_signed_today and streak_days == 0:
        raise ValueError("streak_days must be >= 1 when has_signed_today is True.")
    return parse_ist_datetime(observed_at)


def _record_verified_daily_claim_entry(
    account_state: dict[str, Any],
    *,
    day_iso: str,
    claimed_at_iso: str | None,
    source_text: str,
    dedupe_key: str,
) -> dict[str, Any]:
    memory = ensure_streak_memory(account_state)
    records = memory["daily_records"]
    existing = records.get(day_iso)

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
        if not existing.get("claimed_at") and claimed_at_iso:
            existing["claimed_at"] = claimed_at_iso
        return {"recorded": False, "reason": "duplicate_daily_claim", "date": day_iso, "record": dict(existing)}

    entry = {
        "date": day_iso,
        "status": "claimed",
        "claimed_at": claimed_at_iso,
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
    dedupe_key = (
        claim_id.strip()
        if isinstance(claim_id, str) and claim_id.strip()
        else f"claim:{day_iso}"
    )
    return _record_verified_daily_claim_entry(
        account_state,
        day_iso=day_iso,
        claimed_at_iso=ts_iso,
        source_text=source_text,
        dedupe_key=dedupe_key,
    )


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


def record_api_streak_anchor(
    account_state: dict[str, Any],
    *,
    observed_at: str | datetime,
    has_signed_today: bool,
    streak_days: int,
    source: str = "rewardcenter_api",
    anchor_kind: str = "live_api_anchor",
) -> dict[str, Any]:
    """Store an auditable API-derived streak anchor without fabricating prior claims.

    When has_signed_today=True, the aggregate streak ends on today's IST date.
    When has_signed_today=False, the completed streak ended on yesterday (today - 1 day).
    """
    if source != "rewardcenter_api":
        raise ValueError("API streak anchors require source='rewardcenter_api'.")
    ist_dt = _validate_live_api_inputs(
        has_signed_today=has_signed_today,
        streak_days=streak_days,
        observed_at=observed_at,
    )
    obs_date = ist_dt.date()
    anchor_date = obs_date if has_signed_today else (obs_date - timedelta(days=1))
    anchor_date_iso = anchor_date.isoformat()
    ts_iso = ist_dt.isoformat(timespec="seconds")

    memory = ensure_streak_memory(account_state)
    anchors = memory["api_anchors"]
    anchor = {
        "anchor_date": anchor_date_iso,
        "streak_days": streak_days,
        "has_signed_today_at_observation": has_signed_today,
        "observed_date": obs_date.isoformat(),
        "observed_at": ts_iso,
        "source": source,
        "anchor_kind": anchor_kind,
    }
    anchors[:] = [
        item for item in anchors
        if not (isinstance(item, dict) and item.get("anchor_date") == anchor_date_iso)
    ]
    anchors.append(anchor)
    anchors.sort(key=lambda item: (str(item.get("anchor_date", "")), str(item.get("observed_at", ""))))
    _trim_tail(anchors, MAX_RETAINED_ANCHORS)
    return dict(anchor)


def _record_reset_boundary_event(
    account_state: dict[str, Any],
    *,
    ist_dt: datetime,
    last_verified_anchor: dict[str, Any] | None,
    live_streak_days: int,
    has_signed_today: bool,
    evidence_source: str,
    discrepancy: dict[str, Any] | None,
    boundary_type: str,
) -> dict[str, Any]:
    memory = ensure_streak_memory(account_state)
    events = memory["reset_boundary_events"]
    obs_date_iso = ist_dt.date().isoformat()
    ts_iso = ist_dt.isoformat(timespec="seconds")
    for existing in events:
        if (
            isinstance(existing, dict)
            and existing.get("observed_date") == obs_date_iso
            and existing.get("live_streak_days") == live_streak_days
            and existing.get("has_signed_today") == has_signed_today
            and existing.get("boundary_type") == boundary_type
        ):
            return dict(existing)
    event = {
        "observed_date": obs_date_iso,
        "observed_at": ts_iso,
        "last_verified_anchor": dict(last_verified_anchor) if last_verified_anchor else None,
        "live_streak_days": live_streak_days,
        "has_signed_today": has_signed_today,
        "pre_claim_streak_days": (live_streak_days - 1) if has_signed_today else live_streak_days,
        "evidence_source": evidence_source,
        "discrepancy": dict(discrepancy) if discrepancy else None,
        "boundary_type": boundary_type,
    }
    events.append(event)
    _trim_tail(events, MAX_RETAINED_RESETS)
    return dict(event)


def record_verified_weekly_bonus(
    account_state: dict[str, Any],
    *,
    credited_at: str | datetime,
    bonus_points: int = 100,
    source: str,
    bonus_id: str | None = None,
    expected_credit_points: int | None = None,
    credited_points: int | None = None,
    api_streak_days: int | None = None,
) -> dict[str, Any]:
    """Anchor seventh-day cycle completion using verified Xiaomi bonus evidence only.

    Arbitrary +100 balance changes and incomplete or mislabelled callers are rejected.
    """
    if not isinstance(source, str) or source.strip() not in VALID_WEEKLY_BONUS_SOURCES:
        raise ValueError(
            "Weekly bonus requires verified Xiaomi seventh-day evidence "
            f"(one of {sorted(VALID_WEEKLY_BONUS_SOURCES)}); arbitrary balance changes are rejected."
        )
    source_text = source.strip()
    if type(bonus_points) is not int or bonus_points != 100:
        raise ValueError("Verified Xiaomi seventh-day bonus_points must equal 100.")

    ist_dt = parse_ist_datetime(credited_at)
    day = ist_dt.date()
    day_iso = day.isoformat()
    ts_iso = ist_dt.isoformat(timespec="seconds")
    b_id = bonus_id.strip() if isinstance(bonus_id, str) and bonus_id.strip() else f"weekly-bonus:{day_iso}"

    memory = ensure_streak_memory(account_state)
    records = memory["daily_records"]
    existing = records.get(day_iso)
    if isinstance(existing, dict) and existing.get("status") == "missed":
        raise ValueError(f"Cannot attach weekly bonus to confirmed missed date {day_iso}.")

    # Idempotency is checked before reconstructing history. A previously verified bonus
    # must not be re-rejected merely because the older daily history is still incomplete.
    existing_bonus_events = (
        existing.get("weekly_bonus_events", [])
        if isinstance(existing, dict) else []
    )
    if not isinstance(existing_bonus_events, list):
        existing_bonus_events = []
    if (
        isinstance(existing, dict)
        and (
            existing.get("weekly_bonus_verified") is True
            or b_id in existing_bonus_events
        )
    ):
        if b_id not in existing_bonus_events:
            existing_bonus_events.append(b_id)
        existing["weekly_bonus_events"] = existing_bonus_events
        return {
            "recorded": False,
            "reason": "duplicate_weekly_bonus",
            "date": day_iso,
            "record": dict(existing),
        }

    # Inspect prior-day reconstructed streak when available so day 1..5 can never be marked Day 7,
    # unless a verified conflict-resolution anchor for day_iso has already superseded stale history.
    anchor_today = _anchor_map(memory).get(day_iso)
    resolved_day7_override = (
        isinstance(anchor_today, dict)
        and anchor_today.get("anchor_kind") == "conflict_resolution_anchor"
        and anchor_today.get("streak_days") == 7
        and source_text in VALID_WEEKLY_BONUS_SOURCES
    )

    resolved_api_streak = api_streak_days
    if source_text == "rewardcenter_api_day_seven" and resolved_api_streak is None:
        obs_raw = account_state.get("xiaomi_streak_observed_at") or account_state.get("xiaomi_streak_observed_date")
        try:
            obs_date = parse_ist_date(obs_raw) if obs_raw else None
        except ValueError:
            obs_date = None
        if (
            account_state.get("xiaomi_streak_source") == "rewardcenter_api"
            and obs_date == day
            and account_state.get("xiaomi_has_signed_today") is True
            and type(account_state.get("xiaomi_streak_days")) is int
        ):
            resolved_api_streak = account_state["xiaomi_streak_days"]
    if source_text == "rewardcenter_api_day_seven":
        if type(resolved_api_streak) is not int or resolved_api_streak != 7:
            raise ValueError(
                "rewardcenter_api_day_seven requires verified api_streak_days == 7."
            )

    # A same-day API Day-7 observation is direct Xiaomi evidence, even when the
    # local daily ledger is stale or has an incomplete gap. It may supersede that
    # incomplete reconstruction only when the exact observation that created the
    # anchor is being applied and no confirmed missed day / prior Day-7 rollover
    # contradicts the seven-day live window.
    live_api_day7_override = (
        source_text == "rewardcenter_api_day_seven"
        and resolved_api_streak == 7
        and isinstance(anchor_today, dict)
        and anchor_today.get("anchor_date") == day_iso
        and anchor_today.get("source") == "rewardcenter_api"
        and anchor_today.get("anchor_kind") == "live_api_anchor"
        and anchor_today.get("has_signed_today_at_observation") is True
        and anchor_today.get("observed_date") == day_iso
        and anchor_today.get("observed_at") == ts_iso
        and anchor_today.get("streak_days") == 7
        and _history_contradicts_live_window(
            records,
            today=day,
            has_signed_today=True,
            streak_days=7,
        ) is None
    )
    history_override = resolved_day7_override or live_api_day7_override

    prior_before_day = reconstruct_streak_from_history(
        account_state,
        as_of_date=day - timedelta(days=1),
        respect_conflict=False,
    )
    if (
        not history_override
        and prior_before_day.get("status") == "KNOWN"
        and type(prior_before_day.get("streak_days")) is int
        and prior_before_day["streak_days"] != 6
    ):
        raise ValueError(
            f"Cannot anchor seventh-day weekly bonus on {day_iso}: "
            f"reconstructed streak through {(day - timedelta(days=1)).isoformat()} "
            f"is {prior_before_day['streak_days']}, not 6."
        )
    if (
        source_text == "rewardcenter_api_day_seven"
        and prior_before_day.get("status") != "KNOWN"
        and not history_override
    ):
        raise ValueError(
            "rewardcenter_api_day_seven requires a known six-day history or "
            "a fresh same-day live Xiaomi API Day-7 anchor."
        )

    if source_text == "daily_fire_seventh_day_claim":
        if type(expected_credit_points) is not int or expected_credit_points != 110:
            raise ValueError(
                "daily_fire_seventh_day_claim requires expected_credit_points == 110."
            )
        if credited_points is not None:
            if type(credited_points) is not int or credited_points != 110:
                raise ValueError(
                    "daily_fire_seventh_day_claim requires credited_points == 110 when supplied."
                )
        elif prior_before_day.get("status") != "KNOWN":
            raise ValueError(
                "daily_fire_seventh_day_claim requires credited_points == 110 when prior 6-day history is not established."
            )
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


def _anchor_map(memory: dict[str, Any]) -> dict[str, dict[str, Any]]:
    mapping: dict[str, dict[str, Any]] = {}
    for item in memory.get("api_anchors", []):
        if isinstance(item, dict) and isinstance(item.get("anchor_date"), str):
            mapping[item["anchor_date"]] = item
    return mapping


def _find_latest_anchor_before(
    memory: dict[str, Any],
    *,
    before_date: date,
) -> dict[str, Any] | None:
    records = memory.get("daily_records", {})
    latest_claim_date: date | None = None
    latest_claim_rec: dict[str, Any] | None = None
    for day_str, rec in records.items():
        if not isinstance(rec, dict) or rec.get("status") != "claimed":
            continue
        try:
            parsed_d = date.fromisoformat(day_str)
        except ValueError:
            continue
        if parsed_d < before_date and (latest_claim_date is None or parsed_d > latest_claim_date):
            latest_claim_date = parsed_d
            latest_claim_rec = rec

    latest_api_date: date | None = None
    latest_api_rec: dict[str, Any] | None = None
    for anchor in memory.get("api_anchors", []):
        if not isinstance(anchor, dict):
            continue
        try:
            parsed_d = date.fromisoformat(str(anchor.get("anchor_date", "")))
        except ValueError:
            continue
        if parsed_d < before_date and (latest_api_date is None or parsed_d > latest_api_date):
            latest_api_date = parsed_d
            latest_api_rec = anchor

    if latest_api_date is not None and (
        latest_claim_date is None or latest_api_date > latest_claim_date
    ):
        return {
            "date": latest_api_date.isoformat(),
            "anchor_type": "api_anchor",
            "streak_days": latest_api_rec.get("streak_days"),
            "weekly_bonus_verified": latest_api_rec.get("streak_days") == 7,
        }
    if latest_claim_date is not None and latest_claim_rec is not None:
        return {
            "date": latest_claim_date.isoformat(),
            "anchor_type": "daily_record",
            "streak_days": latest_api_rec.get("streak_days")
            if latest_api_date == latest_claim_date and latest_api_rec is not None
            else None,
            "weekly_bonus_verified": bool(latest_claim_rec.get("weekly_bonus_verified")),
        }
    return None


def _compute_reconstructed_run(
    memory: dict[str, Any],
    today: date,
    *,
    max_lookback_days: int = 30,
) -> dict[str, Any]:
    records = memory.get("daily_records", {})
    anchors = _anchor_map(memory)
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

    # A pre-claim API observation on D+1 with has_signed_today=False anchors the
    # completed streak through D. Honour that exact as-of-date anchor rather than
    # rebuilding D from older daily records and silently losing the live observation.
    next_day_preclaim_anchor = anchors.get(today_iso)
    if (
        not include_today
        and not isinstance(today_rec, dict)
        and isinstance(next_day_preclaim_anchor, dict)
        and next_day_preclaim_anchor.get("anchor_date") == today_iso
        and next_day_preclaim_anchor.get("source") == "rewardcenter_api"
        and next_day_preclaim_anchor.get("anchor_kind") == "live_api_anchor"
        and next_day_preclaim_anchor.get("has_signed_today_at_observation") is False
        and next_day_preclaim_anchor.get("observed_date")
        == (today + timedelta(days=1)).isoformat()
        and type(next_day_preclaim_anchor.get("streak_days")) is int
        and 0 <= next_day_preclaim_anchor["streak_days"] <= 7
    ):
        anchored_streak = next_day_preclaim_anchor["streak_days"]
        return {
            "status": "KNOWN",
            "streak_days": anchored_streak,
            "signed_today": anchored_streak > 0,
            "cycle_completed_today": anchored_streak == 7,
            "cycle_completed_before_today": False,
            "reset_detected": anchored_streak == 0,
            "boundary": "next_day_preclaim_api_anchor",
        }

    if not include_today:
        prev_iso = anchor_end.isoformat()
        prev_rec = records.get(prev_iso)
        prev_api = anchors.get(prev_iso)
        if not isinstance(prev_rec, dict):
            if isinstance(prev_api, dict) and type(prev_api.get("streak_days")) is int:
                api_val = prev_api["streak_days"]
                if api_val == 7:
                    return {
                        "status": "KNOWN",
                        "streak_days": 0,
                        "signed_today": None,
                        "cycle_completed_today": False,
                        "cycle_completed_before_today": True,
                        "reset_detected": False,
                        "boundary": "api_anchor_weekly_rollover",
                    }
                return {
                    "status": "KNOWN",
                    "streak_days": api_val,
                    "signed_today": None,
                    "cycle_completed_today": False,
                    "cycle_completed_before_today": False,
                    "reset_detected": api_val == 0,
                    "boundary": "api_anchor",
                }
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

    anchor_rec = records.get(anchor_end.isoformat())
    anchor_is_bonus = (
        isinstance(anchor_rec, dict) and anchor_rec.get("weekly_bonus_verified") is True
    )
    count = 0
    cursor = anchor_end
    for _ in range(max_lookback_days):
        cursor_iso = cursor.isoformat()
        rec = records.get(cursor_iso)
        api_anchor = anchors.get(cursor_iso)

        if not isinstance(rec, dict):
            if isinstance(api_anchor, dict) and type(api_anchor.get("streak_days")) is int:
                base_streak = api_anchor["streak_days"]
                if base_streak == 7:
                    # Claims on days after a Day-7 anchor belong to the new cycle.
                    total = count
                    if total <= 7 and (total < 7 or (include_today and anchor_is_bonus)):
                        return {
                            "status": "KNOWN",
                            "streak_days": total,
                            "signed_today": signed_today,
                            "cycle_completed_today": include_today and (anchor_is_bonus or total == 7),
                            "cycle_completed_before_today": False,
                            "reset_detected": False,
                            "boundary": "prior_api_day7_anchor",
                        }
                else:
                    total = count + base_streak
                    if 0 <= total <= 7:
                        if total == 7 and not (include_today and anchor_is_bonus):
                            return {
                                "status": "UNKNOWN",
                                "streak_days": None,
                                "signed_today": signed_today,
                                "cycle_completed_today": False,
                                "cycle_completed_before_today": False,
                                "reset_detected": False,
                                "boundary": "missing_seventh_day_bonus_anchor",
                            }
                        return {
                            "status": "KNOWN",
                            "streak_days": total,
                            "signed_today": signed_today,
                            "cycle_completed_today": include_today and (anchor_is_bonus or total == 7),
                            "cycle_completed_before_today": False,
                            "reset_detected": False,
                            "boundary": "api_anchor",
                        }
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
        if isinstance(api_anchor, dict) and type(api_anchor.get("streak_days")) is int:
            api_val = api_anchor["streak_days"]
            # If the claim day itself carries an API anchor (e.g., initial Day 4 on first API sync),
            # combine earlier steps with the anchored continuous count without double-counting cursor.
            if api_val >= 1 and (count - 1 + api_val) <= 7:
                total = count - 1 + api_val
                if total == 7 and not (include_today and anchor_is_bonus):
                    return {
                        "status": "UNKNOWN",
                        "streak_days": None,
                        "signed_today": signed_today,
                        "cycle_completed_today": False,
                        "cycle_completed_before_today": False,
                        "reset_detected": False,
                        "boundary": "missing_seventh_day_bonus_anchor",
                    }
                return {
                    "status": "KNOWN",
                    "streak_days": total,
                    "signed_today": signed_today,
                    "cycle_completed_today": include_today and (anchor_is_bonus or total == 7),
                    "cycle_completed_before_today": False,
                    "reset_detected": False,
                    "boundary": "claimed_api_anchor",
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

    discrepancies = memory.get("discrepancies", [])
    conflict_active = bool(memory.get("conflict_active"))
    run = _compute_reconstructed_run(memory, today, max_lookback_days=max_lookback_days)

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


def migrate_legacy_signed_dates(account_state: dict[str, Any]) -> dict[str, Any]:
    """Import legacy xiaomi_signed_dates only when backed by trustworthy corroborating evidence.

    Uncorroborated dates are preserved under legacy_unverified_dates as context only,
    never promoted into proven daily_records claims.
    """
    memory = ensure_streak_memory(account_state)
    raw_signed = account_state.get("xiaomi_signed_dates", [])
    if not isinstance(raw_signed, list):
        raw_signed = []

    # Build sets of independently corroborated claim dates.
    ledger_claimed_at: dict[str, str | None] = {}
    ledger = account_state.get("mi_points_ledger")
    if isinstance(ledger, dict):
        years = ledger.get("years", {})
        if isinstance(years, dict):
            for year_entry in years.values():
                if not isinstance(year_entry, dict):
                    continue
                for tx in year_entry.get("transactions", []):
                    if (
                        isinstance(tx, dict)
                        and tx.get("type") == "daily_fire_credit"
                        and tx.get("verified") is True
                        and isinstance(tx.get("credited_on"), str)
                    ):
                        ledger_claimed_at[tx["credited_on"]] = tx.get("credited_at")

    probation_dates: set[str] = set()
    session_fp = str(account_state.get("session_fingerprint") or "")
    probation = account_state.get("claim_probation")
    if (
        isinstance(probation, dict)
        and session_fp
        and probation.get("session_fingerprint") == session_fp
        and isinstance(probation.get("automated_claim_days"), list)
    ):
        for val in probation["automated_claim_days"]:
            try:
                probation_dates.add(parse_ist_date(val).isoformat())
            except ValueError:
                continue

    api_signed_date: str | None = None
    api_signed_at: str | None = None
    if (
        account_state.get("xiaomi_streak_source") == "rewardcenter_api"
        and account_state.get("xiaomi_has_signed_today") is True
    ):
        raw_obs = account_state.get("xiaomi_streak_observed_at") or account_state.get("xiaomi_streak_observed_date")
        if raw_obs:
            try:
                api_signed_date = parse_ist_date(raw_obs).isoformat()
                if account_state.get("xiaomi_streak_observed_at"):
                    api_signed_at = parse_ist_datetime(account_state["xiaomi_streak_observed_at"]).isoformat(timespec="seconds")
            except ValueError:
                api_signed_date = None

    imported_dates: list[str] = []
    unverified_set: set[str] = set(
        str(v) for v in memory.get("legacy_unverified_dates", []) if isinstance(v, str)
    )
    records = memory["daily_records"]

    for value in raw_signed:
        try:
            d_iso = parse_ist_date(value).isoformat()
        except ValueError:
            continue
        existing = records.get(d_iso)
        if isinstance(existing, dict) and existing.get("status") == "claimed":
            unverified_set.discard(d_iso)
            continue

        if d_iso in ledger_claimed_at:
            _record_verified_daily_claim_entry(
                account_state,
                day_iso=d_iso,
                claimed_at_iso=ledger_claimed_at[d_iso],
                source_text="legacy_ledger_verified",
                dedupe_key=f"legacy-ledger:{d_iso}",
            )
            imported_dates.append(d_iso)
            unverified_set.discard(d_iso)
        elif d_iso == api_signed_date:
            _record_verified_daily_claim_entry(
                account_state,
                day_iso=d_iso,
                claimed_at_iso=api_signed_at,
                source_text="legacy_rewardcenter_api",
                dedupe_key=f"legacy-api:{d_iso}",
            )
            imported_dates.append(d_iso)
            unverified_set.discard(d_iso)
        elif d_iso in probation_dates:
            _record_verified_daily_claim_entry(
                account_state,
                day_iso=d_iso,
                claimed_at_iso=None,
                source_text="legacy_probation_verified",
                dedupe_key=f"legacy-probation:{d_iso}",
            )
            imported_dates.append(d_iso)
            unverified_set.discard(d_iso)
        else:
            unverified_set.add(d_iso)

    memory["legacy_unverified_dates"] = sorted(unverified_set)[-MAX_RETAINED_DAYS:]
    summary = {
        "imported_verified_dates": sorted(set(imported_dates)),
        "preserved_unverified_dates": list(memory["legacy_unverified_dates"]),
    }
    memory["legacy_migration"] = summary
    return summary


def resolve_streak_conflict_from_live_observation(
    account_state: dict[str, Any],
    *,
    has_signed_today: bool,
    streak_days: int,
    observed_at: str | datetime,
    expected_as_of_date: str | date | datetime,
    resolution_source: str = "rewardcenter_api",
    reason: str = "verified_live_api_reconciliation",
) -> dict[str, Any]:
    """Safely clear an active streak conflict using a fresh, valid same-day Xiaomi observation.

    Preserves all historical discrepancies and appends an explicit resolution audit record.
    Stale, malformed, or non-matching-date observations are rejected before mutation.
    """
    if resolution_source != "rewardcenter_api":
        raise ValueError("Conflict resolution requires resolution_source='rewardcenter_api'.")
    ist_dt = _validate_live_api_inputs(
        has_signed_today=has_signed_today,
        streak_days=streak_days,
        observed_at=observed_at,
    )
    as_of = parse_ist_date(expected_as_of_date)
    if ist_dt.date() != as_of:
        raise ValueError(
            f"Cannot resolve streak conflict with non-current observation dated {ist_dt.date().isoformat()} "
            f"(expected {as_of.isoformat()})."
        )

    memory = ensure_streak_memory(account_state)
    existing_today = memory["daily_records"].get(as_of.isoformat())
    if not has_signed_today and isinstance(existing_today, dict) and existing_today.get("status") == "claimed":
        raise ValueError(
            f"Cannot resolve conflict on {as_of.isoformat()} when live has_signed_today=False contradicts today's claimed record."
        )
    if has_signed_today and isinstance(existing_today, dict) and existing_today.get("status") == "missed":
        raise ValueError(
            f"Cannot resolve conflict on {as_of.isoformat()} when live has_signed_today=True contradicts today's missed record."
        )

    anchor = record_api_streak_anchor(
        account_state,
        observed_at=ist_dt,
        has_signed_today=has_signed_today,
        streak_days=streak_days,
        source="rewardcenter_api",
        anchor_kind="conflict_resolution_anchor",
    )
    if has_signed_today:
        record_verified_daily_claim(
            account_state,
            claimed_at=ist_dt,
            source="rewardcenter_api",
            claim_id=f"api-signed:{as_of.isoformat()}",
        )
        if streak_days == 7:
            record_verified_weekly_bonus(
                account_state,
                credited_at=ist_dt,
                bonus_points=100,
                source="rewardcenter_api_day_seven",
                bonus_id=f"api-day7:{as_of.isoformat()}",
                api_streak_days=7,
            )

    resolution_entry = {
        "resolved_date": as_of.isoformat(),
        "resolved_at": ist_dt.isoformat(timespec="seconds"),
        "resolution_source": resolution_source,
        "reason": str(reason).strip()[:160] or "verified_live_api_reconciliation",
        "live_has_signed_today": has_signed_today,
        "live_streak_days": streak_days,
        "established_anchor": anchor,
        "discrepancy_count_preserved": len(memory["discrepancies"]),
    }
    memory["conflict_resolutions"].append(resolution_entry)
    _trim_tail(memory["conflict_resolutions"], MAX_RETAINED_RESOLUTIONS)
    memory["conflict_active"] = False
    memory["pending_live_anchor"] = None
    return resolution_entry


def _history_contradicts_live_window(
    records: dict[str, Any],
    *,
    today: date,
    has_signed_today: bool,
    streak_days: int,
) -> str | None:
    """Detect missed or bonus-rollover records inside the continuous run claimed by live API."""
    if streak_days <= 0:
        return None
    end_offset = 0 if has_signed_today else 1
    for step in range(streak_days):
        d = today - timedelta(days=end_offset + step)
        rec = records.get(d.isoformat())
        if not isinstance(rec, dict):
            continue
        if rec.get("status") == "missed":
            return (
                f"Live Xiaomi API implies continuous run through {d.isoformat()}, "
                "conflicting with confirmed missed day in streak memory."
            )
        # No intermediate day strictly before the last claimed day of this streak can have a Day-7 rollover.
        if step > 0 and rec.get("status") == "claimed" and rec.get("weekly_bonus_verified") is True:
            return (
                f"Live Xiaomi API streak={streak_days} spans across prior verified Day-7 bonus on {d.isoformat()}."
            )
    return None


def _pending_anchor_matches_live(
    pending: Any,
    *,
    today: date,
    has_signed_today: bool,
    streak_days: int,
    ist_dt: datetime,
) -> bool:
    if not isinstance(pending, dict):
        return False
    try:
        pending_obs_date = date.fromisoformat(str(pending.get("observed_date", "")))
        pending_obs_at = parse_ist_datetime(str(pending.get("observed_at", "")))
        pending_anchor_date = date.fromisoformat(str(pending.get("anchor_date", "")))
        pending_streak = int(pending.get("streak_days"))
    except (TypeError, ValueError):
        return False
    if pending_obs_date >= today or ist_dt <= pending_obs_at:
        return False
    live_end = today if has_signed_today else (today - timedelta(days=1))
    gap = (live_end - pending_anchor_date).days
    if gap < 0:
        return False
    if pending_streak == 7:
        return streak_days <= gap
    return streak_days == pending_streak + gap or (gap >= 2 and (
        (not has_signed_today and streak_days == 0) or (has_signed_today and streak_days == 1)
    ))


def _reconcile_live_streak_observation(
    account_state: dict[str, Any],
    *,
    has_signed_today: bool,
    streak_days: int,
    observed_at: str | datetime,
) -> dict[str, Any]:
    """Reconcile authoritative Xiaomi API status against persistent streak memory.

    - Records verified confirmed missed days when an exact single-day gap breaks a streak.
    - Records auditable reset-boundary events when Xiaomi proves a streak reset without
      establishing exact missed dates.
    - Establishes explicit API-derived anchors for fresh initialization or clean recovery.
    - Preserves discrepancies when live vs reconstructed state disagree and resolves an
      existing conflict only upon a subsequent corroborating fresh live confirmation.
    """
    ist_dt = _validate_live_api_inputs(
        has_signed_today=has_signed_today,
        streak_days=streak_days,
        observed_at=observed_at,
    )
    today = ist_dt.date()
    today_iso = today.isoformat()
    ts_iso = ist_dt.isoformat(timespec="seconds")

    memory = ensure_streak_memory(account_state)
    records = memory["daily_records"]
    existing_today = records.get(today_iso)

    missed_days_recorded: list[dict[str, Any]] = []
    reset_boundary_events: list[dict[str, Any]] = []
    resolution_record: dict[str, Any] | None = None

    # Check whether a multi-day or single-day verified reset explains live=0 entering today.
    live_entering_zero = (not has_signed_today and streak_days == 0) or (
        has_signed_today and streak_days == 1
    )
    prior_before = reconstruct_streak_from_history(
        account_state, as_of_date=today, respect_conflict=False
    )
    latest_anchor = _find_latest_anchor_before(memory, before_date=today)

    if live_entering_zero and prior_before["status"] != "KNOWN" and latest_anchor is not None:
        last_d = date.fromisoformat(latest_anchor["date"])
        days_since_last = (today - last_d).days
        gap_day = today - timedelta(days=1)
        gap_rec = records.get(gap_day.isoformat())
        if days_since_last == 2 and not isinstance(gap_rec, dict):
            missed_res = record_confirmed_missed_day(
                account_state,
                missed_on=gap_day,
                reason="verified_xiaomi_api_streak_reset",
                confirmed_at=ist_dt,
            )
            if missed_res.get("recorded"):
                missed_days_recorded.append(missed_res)
        elif days_since_last >= 3:
            # Never invent exact intermediate missed calendar dates across multi-day gaps.
            reset_ev = _record_reset_boundary_event(
                account_state,
                ist_dt=ist_dt,
                last_verified_anchor=latest_anchor,
                live_streak_days=streak_days,
                has_signed_today=has_signed_today,
                evidence_source="rewardcenter_api",
                discrepancy=None,
                boundary_type="multi_day_gap_reset",
            )
            reset_boundary_events.append(reset_ev)
            record_api_streak_anchor(
                account_state,
                observed_at=ist_dt,
                has_signed_today=has_signed_today,
                streak_days=streak_days,
                source="rewardcenter_api",
                anchor_kind="reset_boundary_anchor",
            )

    # Recompute reconstructed state after verified single-day reset or multi-day boundary update.
    prior = reconstruct_streak_from_history(
        account_state, as_of_date=today, respect_conflict=False
    )

    # If a conflict was already active from an earlier day and today's fresh observation matches
    # the pending live trajectory cleanly, safely resolve the conflict while preserving discrepancies.
    if (
        memory.get("conflict_active")
        and _pending_anchor_matches_live(
            memory.get("pending_live_anchor"),
            today=today,
            has_signed_today=has_signed_today,
            streak_days=streak_days,
            ist_dt=ist_dt,
        )
    ):
        resolution_record = resolve_streak_conflict_from_live_observation(
            account_state,
            has_signed_today=has_signed_today,
            streak_days=streak_days,
            observed_at=ist_dt,
            expected_as_of_date=today,
            resolution_source="rewardcenter_api",
            reason="corroborated_subsequent_live_api_observation",
        )
        return {
            "conflict": False,
            "conflict_resolved": True,
            "resolution": resolution_record,
            "discrepancy": None,
            "missed_days_recorded": missed_days_recorded,
            "reset_boundary_events": reset_boundary_events,
            "live_streak_days": streak_days,
            "live_has_signed_today": has_signed_today,
            "observed_on": today_iso,
        }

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
            conflict_reason = _history_contradicts_live_window(
                records, today=today, has_signed_today=has_signed_today, streak_days=streak_days
            )
    else:
        if isinstance(existing_today, dict) and existing_today.get("status") == "claimed":
            conflict_reason = (
                f"Live Xiaomi API reports has_signed_today=False (streak={streak_days}) "
                f"on {today_iso}, conflicting with recorded claim in streak memory."
            )
        elif prior["status"] == "KNOWN" and type(prior["streak_days"]) is int:
            # Treat pre-claim streak_days == 7 after Day-7 completion cleanly as rolled over 0 vs 7.
            expected_rollover = prior.get("cycle_completed_before_today") and streak_days in (0, 7)
            if not expected_rollover and streak_days != prior["streak_days"]:
                conflict_reason = (
                    f"Live Xiaomi API pre-claim streak={streak_days} conflicts with "
                    f"reconstructed streak={prior['streak_days']} on {today_iso}."
                )
        else:
            conflict_reason = _history_contradicts_live_window(
                records, today=today, has_signed_today=has_signed_today, streak_days=streak_days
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
        _trim_tail(memory["discrepancies"], MAX_RETAINED_DISCREPANCIES)
        memory["conflict_active"] = True
        anchor_date = today if has_signed_today else (today - timedelta(days=1))
        memory["pending_live_anchor"] = {
            "anchor_date": anchor_date.isoformat(),
            "streak_days": streak_days,
            "has_signed_today": has_signed_today,
            "observed_date": today_iso,
            "observed_at": ts_iso,
        }
        if live_entering_zero:
            reset_ev = _record_reset_boundary_event(
                account_state,
                ist_dt=ist_dt,
                last_verified_anchor=latest_anchor,
                live_streak_days=streak_days,
                has_signed_today=has_signed_today,
                evidence_source="rewardcenter_api",
                discrepancy=discrepancy,
                boundary_type="conflicting_live_reset",
            )
            reset_boundary_events.append(reset_ev)
    else:
        anchor_established = record_api_streak_anchor(
            account_state,
            observed_at=ist_dt,
            has_signed_today=has_signed_today,
            streak_days=streak_days,
            source="rewardcenter_api",
            anchor_kind="live_api_anchor",
        )
        if has_signed_today:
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
                    api_streak_days=7,
                )
        else:
            _ = anchor_established

    return {
        "conflict": conflict_reason is not None,
        "conflict_resolved": False,
        "resolution": None,
        "discrepancy": discrepancy,
        "missed_days_recorded": missed_days_recorded,
        "reset_boundary_events": reset_boundary_events,
        "live_streak_days": streak_days,
        "live_has_signed_today": has_signed_today,
        "observed_on": today_iso,
    }


def reconcile_live_streak_observation(
    account_state: dict[str, Any],
    *,
    has_signed_today: bool,
    streak_days: int,
    observed_at: str | datetime,
) -> dict[str, Any]:
    """Apply a live API observation atomically.

    If any validation fails after intermediate memory writes, restore the exact
    input account state and re-raise. Callers can then retain the raw API
    observation separately as pending evidence without leaving half a Day-7
    record behind.
    """
    snapshot = copy.deepcopy(account_state)
    try:
        return _reconcile_live_streak_observation(
            account_state,
            has_signed_today=has_signed_today,
            streak_days=streak_days,
            observed_at=observed_at,
        )
    except Exception:
        account_state.clear()
        account_state.update(snapshot)
        raise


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
