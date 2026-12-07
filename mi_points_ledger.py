"""Conservative per-account Mi Points annual-credit and expiry observation ledger.

This module records only observed balance deltas from verified Daily Fire claims.
It deliberately does not infer purchase credits, manual claims, redemption order,
or expiry from a balance snapshot. Unknown movements force reconciliation and
keep the annual-cap budget closed.
"""
from __future__ import annotations

import copy
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import hmac
import math
from pathlib import Path
import re
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import adaptive_streak_planner as adaptive_planner

try:
    _IST = ZoneInfo("Asia/Kolkata")
except ZoneInfoNotFoundError:
    _IST = timezone(timedelta(hours=5, minutes=30))

LEDGER_KEY = "mi_points_ledger"
LEDGER_SCHEMA_VERSION = 1
PUBLISHED_WALLET_BALANCE_LIMIT = 5000
ANNUAL_ACCUMULATION_CAP = 5000
WALLET_LIMIT_EXCEPTION_KEY = "wallet_limit_exception"
LEGACY_STATUS_UNKNOWN = "UNKNOWN"
LEGACY_STATUS_RECONCILED = "RECONCILED"
LEGACY_STATUS_VERIFIED = "VERIFIED"
FORWARD_TRACKING_ACTIVE = "ACTIVE"
MAX_DAILY_FIRE_CREDIT = 110
_EVIDENCE_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
VALID_SAME_DAY_ORDERS = ("after_daily_credit", "before_daily_credit")
VERIFIED_CLAIM_RESULTS = {
    "DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
    "DAILY_CLAIM_UI_CONFIRMED",
}
VERIFIED_MANUAL_CLAIM_RESULT = "DAILY_FIRE_MANUAL_VERIFIED_BY_REWARDCENTER_API"
VERIFIED_DAILY_FIRE_EVENT_RESULTS = VERIFIED_CLAIM_RESULTS | {VERIFIED_MANUAL_CLAIM_RESULT}
VERIFIED_CREDIT_ATTRIBUTIONS = frozenset({
    "daily_fire",
    "daily_fire_manual",
    "manual_claim",
    "purchase",
    "purchase_credit",
    "promo",
    "promotional_credit",
    "bonus",
    "verified_bonus",
    "verified_credit",
    "other_verified_credit",
})
_WEEKLY_CREDIT_INTEGRITY_REASONS = frozenset({
    "conflicting_daily_fire_credit_observation",
    "conflicting_uncredited_checkin_observation",
    "wallet_delta_did_not_match_expected_daily_fire_credit",
    "claim_result_not_independently_verified",
    "expected_daily_fire_credit_unknown_from_live_streak",
    "event_history_invalid_or_missing",
})


def _parse_aware_datetime(
    value: str | datetime, *, expected_date: date | None = None
) -> datetime:
    """Parse a timezone-aware ISO datetime, optionally asserting its IST date."""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise ValueError("Timestamps must be non-empty ISO datetimes.")
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        parsed = datetime.fromisoformat(raw)
    else:
        raise ValueError("Timestamps must be timezone-aware ISO datetimes.")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("Timestamps must include a timezone offset.")
    if expected_date is not None and parsed.astimezone(_IST).date() != expected_date:
        raise ValueError("Timestamp date in Asia/Kolkata must match the transaction date.")
    return parsed


def _parse_date(value: str | date) -> date:
    """Parse a strict ISO calendar date without silently truncating bad input."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = str(value).strip()
    if len(raw) != 10:
        raise ValueError("Dates must use the YYYY-MM-DD ISO format.")
    return date.fromisoformat(raw)


def _one_year_anniversary(value: date) -> date:
    """Estimate month-end expiry using Xiaomi India's published FAQ example.

    Delegates to ``adaptive_streak_planner.estimate_xiaomi_points_expiry`` so
    ledger lot recording and future discrete simulations always share one calculation.
    """
    return adaptive_planner.estimate_xiaomi_points_expiry(value)

def _add_reason(year_state: dict[str, Any], reason: str) -> None:
    reasons = year_state.setdefault("reconciliation_reasons", [])
    if not isinstance(reasons, list):
        reasons = []
        year_state["reconciliation_reasons"] = reasons
    if reason not in reasons:
        reasons.append(reason)


def _extract_ledger_dict(account_or_ledger: Any) -> dict[str, Any] | None:
    """Return the Mi Points ledger dict whether given an account state or ledger dict."""
    if not isinstance(account_or_ledger, dict):
        return None
    if LEDGER_KEY in account_or_ledger and isinstance(account_or_ledger.get(LEDGER_KEY), dict):
        return account_or_ledger.get(LEDGER_KEY)
    if "calendar_years" in account_or_ledger or WALLET_LIMIT_EXCEPTION_KEY in account_or_ledger or "events" in account_or_ledger:
        return account_or_ledger
    return None


def validate_wallet_limit_exception(
    account_or_ledger: Any,
    *,
    observed_balance: int | None = None,
    as_of: str | date | None = None,
) -> dict[str, Any]:
    """Fail closed on self-attested >5,000 exceptions because SHA-256 cannot prove Xiaomi origin.

    Trust boundary:
    - A SHA-256 digest verifies only file-byte integrity, never document authenticity
      or that Xiaomi granted a policy exception above the published 5,000-point limit.
    - Manually entered fields (``verified=True``, ``human_reviewed=True``, ``source``,
      ``reason``, ``reference_id``, ``evidence_reference``, or a matching 64-hex
      ``evidence_sha256``) MUST NEVER authorize an above-5,000 balance bypass.
    - No external Xiaomi cryptographic/human-authenticated exception verifier exists in
      this build, so ``effective_wallet_limit`` strictly stays ``5,000``.
    """
    ledger = _extract_ledger_dict(account_or_ledger)
    exc = ledger.get(WALLET_LIMIT_EXCEPTION_KEY) if isinstance(ledger, dict) else None
    if exc is None:
        return {
            "has_exception": False,
            "valid": False,
            "authenticity_verified": False,
            "human_review_verified": False,
            "published_wallet_limit": PUBLISHED_WALLET_BALANCE_LIMIT,
            "allowed_max_balance": PUBLISHED_WALLET_BALANCE_LIMIT,
            "effective_wallet_limit": PUBLISHED_WALLET_BALANCE_LIMIT,
            "within_exception_limit": observed_balance is None or (type(observed_balance) is int and observed_balance <= PUBLISHED_WALLET_BALANCE_LIMIT),
            "status": "PUBLISHED_WALLET_LIMIT",
        }
    if not isinstance(exc, dict):
        return {
            "has_exception": True,
            "valid": False,
            "authenticity_verified": False,
            "human_review_verified": False,
            "published_wallet_limit": PUBLISHED_WALLET_BALANCE_LIMIT,
            "allowed_max_balance": PUBLISHED_WALLET_BALANCE_LIMIT,
            "effective_wallet_limit": PUBLISHED_WALLET_BALANCE_LIMIT,
            "within_exception_limit": False,
            "status": "INVALID_WALLET_LIMIT_EXCEPTION",
        }

    verified_flag = exc.get("verified")
    allowed_max = exc.get("allowed_max_balance")
    reason = exc.get("reason")
    source = exc.get("source")
    ev_ref = exc.get("evidence_reference")
    ev_sha = exc.get("evidence_sha256")
    verified_on_raw = exc.get("verified_on")
    expires_on_raw = exc.get("expires_on")
    ref_id = exc.get("reference_id")

    if (
        verified_flag is not True
        or type(allowed_max) is not int
        or allowed_max <= PUBLISHED_WALLET_BALANCE_LIMIT
        or not isinstance(reason, str)
        or not reason.strip()
        or not isinstance(source, str)
        or not source.strip()
        or not isinstance(ev_ref, str)
        or not ev_ref.strip()
        or len(ev_ref.strip()) > 240
        or ("data:" in ev_ref.lower() and "base64" in ev_ref.lower())
        or not isinstance(ev_sha, str)
        or not _EVIDENCE_SHA256_RE.fullmatch(ev_sha.strip())
        or (ref_id is not None and (not isinstance(ref_id, str) or not ref_id.strip()))
    ):
        return {
            "has_exception": True,
            "valid": False,
            "authenticity_verified": False,
            "human_review_verified": False,
            "published_wallet_limit": PUBLISHED_WALLET_BALANCE_LIMIT,
            "allowed_max_balance": PUBLISHED_WALLET_BALANCE_LIMIT,
            "effective_wallet_limit": PUBLISHED_WALLET_BALANCE_LIMIT,
            "within_exception_limit": False,
            "status": "INVALID_WALLET_LIMIT_EXCEPTION",
        }

    try:
        verified_day = _parse_date(verified_on_raw)
        expires_day = _parse_date(expires_on_raw) if expires_on_raw is not None else None
        _ = _parse_date(as_of) if as_of is not None else None
    except (TypeError, ValueError):
        return {
            "has_exception": True,
            "valid": False,
            "authenticity_verified": False,
            "human_review_verified": False,
            "published_wallet_limit": PUBLISHED_WALLET_BALANCE_LIMIT,
            "allowed_max_balance": PUBLISHED_WALLET_BALANCE_LIMIT,
            "effective_wallet_limit": PUBLISHED_WALLET_BALANCE_LIMIT,
            "within_exception_limit": False,
            "status": "INVALID_WALLET_LIMIT_EXCEPTION",
        }

    if verified_day.year < 2000 or (expires_day is not None and expires_day < verified_day):
        return {
            "has_exception": True,
            "valid": False,
            "authenticity_verified": False,
            "human_review_verified": False,
            "published_wallet_limit": PUBLISHED_WALLET_BALANCE_LIMIT,
            "allowed_max_balance": PUBLISHED_WALLET_BALANCE_LIMIT,
            "effective_wallet_limit": PUBLISHED_WALLET_BALANCE_LIMIT,
            "within_exception_limit": False,
            "status": "INVALID_WALLET_LIMIT_EXCEPTION",
        }

    # Fail closed even on syntactically complete exception records: local hashes and
    # JSON flags cannot authenticate Xiaomi origin or independent human review.
    return {
        "has_exception": True,
        "valid": False,
        "authenticity_verified": False,
        "human_review_verified": False,
        "published_wallet_limit": PUBLISHED_WALLET_BALANCE_LIMIT,
        "allowed_max_balance": PUBLISHED_WALLET_BALANCE_LIMIT,
        "effective_wallet_limit": PUBLISHED_WALLET_BALANCE_LIMIT,
        "within_exception_limit": observed_balance is None or (type(observed_balance) is int and observed_balance <= PUBLISHED_WALLET_BALANCE_LIMIT),
        "status": "WALLET_LIMIT_EXCEPTION_UNAUTHENTICATED",
        "verified_on": verified_day.isoformat(),
        "expires_on": expires_day.isoformat() if expires_day is not None else None,
        "source": source.strip()[:240],
        "reason": reason.strip()[:240],
        "evidence_reference": ev_ref.strip()[:240],
        "evidence_sha256": ev_sha.strip().lower(),
        "reference_id": ref_id.strip()[:120] if isinstance(ref_id, str) else None,
    }


def evaluate_wallet_limit_policy(
    account_state: dict[str, Any] | None,
    *,
    observed_balance: int | None = None,
    as_of: str | date | None = None,
) -> dict[str, Any]:
    """Classify an observed wallet balance against Xiaomi's published 5,000 limit."""
    bal = (
        observed_balance
        if observed_balance is not None
        else (account_state.get("last_known_points") if isinstance(account_state, dict) else None)
    )
    exc_info = validate_wallet_limit_exception(
        account_state,
        observed_balance=bal if type(bal) is int else None,
        as_of=as_of,
    )
    if type(bal) is not int or bal < 0:
        return {
            "observed_balance": bal,
            "published_wallet_limit": PUBLISHED_WALLET_BALANCE_LIMIT,
            "effective_wallet_limit": PUBLISHED_WALLET_BALANCE_LIMIT,
            "within_published_limit": False,
            "exception_verified": False,
            "policy_valid": False,
            "excess_above_published_limit": 0,
            "spendable_verified_balance": None,
            "status": "WALLET_BALANCE_OUT_OF_RANGE",
            "exception": exc_info,
        }
    if bal <= PUBLISHED_WALLET_BALANCE_LIMIT:
        return {
            "observed_balance": bal,
            "published_wallet_limit": PUBLISHED_WALLET_BALANCE_LIMIT,
            "effective_wallet_limit": PUBLISHED_WALLET_BALANCE_LIMIT,
            "within_published_limit": True,
            "exception_verified": False,
            "policy_valid": True,
            "excess_above_published_limit": 0,
            "spendable_verified_balance": bal,
            "status": "WITHIN_PUBLISHED_WALLET_LIMIT",
            "exception": exc_info,
        }

    excess = bal - PUBLISHED_WALLET_BALANCE_LIMIT
    return {
        "observed_balance": bal,
        "published_wallet_limit": PUBLISHED_WALLET_BALANCE_LIMIT,
        "effective_wallet_limit": PUBLISHED_WALLET_BALANCE_LIMIT,
        "within_published_limit": False,
        "exception_verified": False,
        "policy_valid": False,
        "excess_above_published_limit": excess,
        "spendable_verified_balance": None,
        "status": "BALANCE_ABOVE_PUBLISHED_WALLET_LIMIT",
        "exception": exc_info,
    }


def record_verified_wallet_limit_exception(
    account_state: dict[str, Any],
    *,
    allowed_max_balance: int,
    verified_on: str | date,
    reason: str,
    source: str,
    evidence_reference: str,
    evidence_sha256: str,
    reference_id: str | None = None,
    expires_on: str | date | None = None,
) -> dict[str, Any]:
    """Fail closed: self-attested hashes/flags cannot approve an above-5,000 policy bypass.

    Trust boundary: a SHA-256 digest only checks local byte integrity and does not prove
    Xiaomi origin or policy approval. Any future exception approval flow must verify the
    actual evidence file, require separate human-reviewed sign-off, and authenticate
    Xiaomi provenance externally before lifting the 5,000-point wallet limit.
    """
    raise ValueError(
        "WALLET_LIMIT_EXCEPTION_AUTHENTICATION_UNAVAILABLE: Above-5,000 Xiaomi policy "
        "exceptions cannot be enabled from manual flags, source text, reference IDs, or "
        "local SHA-256 digests alone without independent Xiaomi authentication and explicit "
        "human review."
    )


def _annual_event_points(
    ledger: dict[str, Any],
    *,
    year: int,
    after_date: date,
    through_date: date,
    baseline_included_event_ids: set[str] | None = None,
) -> int | None:
    """Validate the complete event stream and total one year's post-baseline credits.

    Returning None is intentionally fail-closed: corrupt, duplicate, or
    hand-edited event rows must never create more annual-cap headroom.
    """
    events = ledger.get("events")
    if not isinstance(events, list):
        return None

    seen: set[str] = set()
    total = 0
    for item in events:
        if type(item) is not dict:
            return None
        try:
            credited_on = _parse_date(item.get("credited_on"))
            points = item.get("points")
            before_points = item.get("before_points")
            after_points = item.get("after_points")
            event_id = item.get("event_id")
            result_name = item.get("result")
            calendar_year = item.get("calendar_year")
            observed_delta = item.get("observed_balance_delta")
        except (TypeError, ValueError):
            return None

        ev_limit = validate_wallet_limit_exception(ledger, as_of=credited_on)["effective_wallet_limit"]
        expected_id = f"daily-fire:{credited_on.isoformat()}"
        if (
            type(event_id) is not str
            or event_id != expected_id
            or event_id in seen
            or type(points) is not int
            or points not in (10, 110)
            or type(before_points) is not int
            or type(after_points) is not int
            or not 0 <= before_points <= ev_limit
            or not 0 <= after_points <= ev_limit
            or after_points - before_points != points
            or type(observed_delta) is not int
            or observed_delta != points
            or type(calendar_year) is not int
            or calendar_year != credited_on.year
            or result_name not in VERIFIED_DAILY_FIRE_EVENT_RESULTS
        ):
            return None

        seen.add(event_id)
        included_ids = baseline_included_event_ids or set()
        if (
            credited_on.year == year
            and credited_on <= through_date
            and (
                credited_on > after_date
                or (credited_on == after_date and event_id not in included_ids)
            )
        ):
            total += points

    return total


def _adjustment_canonical_id(item: dict[str, Any], index: int) -> str:
    """Return a stable canonical identifier for a balance_adjustments row."""
    ref = item.get("reference_id")
    if isinstance(ref, str) and ref.strip():
        return f"ref:{ref.strip()}"
    return (
        f"idx:{index}:{item.get('observed_on')}:{item.get('attribution')}:{item.get('delta_points')}"
    )


def _annual_credit_adjustment_points(
    ledger: dict[str, Any],
    *,
    year: int,
    after_date: date,
    through_date: date,
    baseline_included_adjustment_ids: set[str] | None = None,
    ignore_after_through: bool = False,
    fail_on_unattributed: bool = True,
) -> tuple[int | None, str | None]:
    """Validate year adjustments and total verified positive non-Daily-Fire credits.

    Unattributed or unverified positive adjustments in ``year`` after the baseline
    cutoff fail closed with ``ANNUAL_CREDIT_RECONCILIATION_REQUIRED``.
    Previous-year adjustments never contaminate ``year``.
    """
    adjustments = ledger.get("balance_adjustments", [])
    if adjustments is None:
        return 0, None
    if not isinstance(adjustments, list):
        return None, "ANNUAL_EVENT_LEDGER_INVALID"

    included_ids = baseline_included_adjustment_ids or set()
    total = 0
    for idx, item in enumerate(adjustments):
        if type(item) is not dict:
            return None, "ANNUAL_EVENT_LEDGER_INVALID"
        try:
            obs_on = _parse_date(item.get("observed_on"))
        except (TypeError, ValueError):
            return None, "ANNUAL_EVENT_LEDGER_INVALID"
        delta = item.get("delta_points")
        if type(delta) is not int:
            return None, "ANNUAL_EVENT_LEDGER_INVALID"
        if obs_on.year != year:
            continue
        if obs_on > through_date:
            if ignore_after_through:
                continue
            return None, "ANNUAL_EVENT_LEDGER_INVALID"
        if delta <= 0:
            continue
        attr = str(item.get("attribution") or "unknown").strip().lower()
        if attr == "cancellation_restoration":
            continue
        adj_id = _adjustment_canonical_id(item, idx)
        if obs_on < after_date or (obs_on == after_date and adj_id in included_ids):
            continue
        src = item.get("source")
        if (
            attr in VERIFIED_CREDIT_ATTRIBUTIONS
            and item.get("verified") is True
            and isinstance(src, str)
            and src.strip()
        ):
            total += delta
        elif fail_on_unattributed:
            return None, "ANNUAL_CREDIT_RECONCILIATION_REQUIRED"
    return total, None


def _has_pre_year_observed_balance(
    account_state: dict[str, Any],
    ledger: dict[str, Any],
    *,
    year: int,
) -> bool:
    """Return True when a valid observed wallet balance existed before ``year``-01-01."""
    jan_1 = date(year, 1, 1)
    snap = ledger.get("opening_snapshot")
    if (
        isinstance(snap, dict)
        and type(snap.get("opening_balance_points")) is int
        and int(snap["opening_balance_points"]) >= 0
        and isinstance(snap.get("opening_balance_observed_at"), str)
        and len(snap["opening_balance_observed_at"].strip()) >= 10
    ):
        try:
            if _parse_date(snap["opening_balance_observed_at"].strip()[:10]) < jan_1:
                return True
        except ValueError:
            pass

    for list_key, date_key, bal_key in (
        ("events", "credited_on", "after_points"),
        ("redemptions", "redeemed_on", "balance_after"),
        ("cancellations", "cancelled_on", "balance_after"),
        ("expirations", "expired_on", "balance_after"),
    ):
        rows = ledger.get(list_key)
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                dt = _parse_date(row.get(date_key))
            except (TypeError, ValueError):
                continue
            if dt < jan_1 and type(row.get(bal_key)) is int and int(row[bal_key]) >= 0:
                return True

    years_map = ledger.get("calendar_years")
    if isinstance(years_map, dict):
        for yr_key, ys in years_map.items():
            try:
                yr_num = int(yr_key)
            except (TypeError, ValueError):
                continue
            if yr_num < year and isinstance(ys, dict) and ys.get("baseline_verified") is True:
                return True

    if isinstance(account_state, dict):
        for hist_key in ("balance_history", "points_history"):
            hist = account_state.get(hist_key)
            if not isinstance(hist, list):
                continue
            for item in hist:
                if not isinstance(item, dict):
                    continue
                try:
                    dt = _parse_date(item.get("date"))
                except (TypeError, ValueError):
                    continue
                if dt < jan_1 and type(item.get("points")) is int and int(item["points"]) >= 0:
                    return True
    return False


def _can_auto_initialize_jan1_rollover(
    account_state: dict[str, Any],
    ledger: dict[str, Any],
    *,
    year: int,
    observed_on: date,
    prior_ledger_existed: bool,
    malformed_ledger: bool,
) -> bool:
    """Authorize a zero January 1 baseline only when tracking covered the year start cleanly.

    Requires tracking active strictly before ``date(year, 1, 1)`` with an observed
    pre-Jan-1 balance anchor and zero unattributed/conflicting movements in ``year``.
    Previous-year unknown baselines or unknown point lots do not block a clean new year.
    """
    if not prior_ledger_existed or malformed_ledger:
        return False
    jan_1 = date(year, 1, 1)
    if observed_on < jan_1:
        return False

    raw_start = (
        ledger.get("tracking_started_on")
        or (ledger.get("opening_snapshot") or {}).get("tracking_started_at")
    )
    if not isinstance(raw_start, str) or len(raw_start.strip()) < 10:
        return False
    try:
        tracking_started = _parse_date(raw_start.strip()[:10])
    except ValueError:
        return False
    if tracking_started >= jan_1:
        return False

    if not _has_pre_year_observed_balance(account_state, ledger, year=year):
        return False

    years_map = ledger.get("calendar_years")
    existing_ys = years_map.get(str(year)) if isinstance(years_map, dict) else None
    if isinstance(existing_ys, dict):
        if existing_ys.get("baseline_verified") is True:
            return False
        if existing_ys.get("baseline_source") is not None or existing_ys.get("reconciled_through_date") is not None:
            return False
        reasons = existing_ys.get("reconciliation_reasons") or []
        if not isinstance(reasons, list) or not set(str(r) for r in reasons) <= {
            "historical_calendar_year_baseline_missing"
        }:
            return False

    ev_pts = _annual_event_points(
        ledger,
        year=year,
        after_date=jan_1,
        through_date=observed_on,
        baseline_included_event_ids=set(),
    )
    if ev_pts is None:
        return False

    events = ledger.get("events", [])
    if any(
        isinstance(ev, dict)
        and _parse_date(ev.get("credited_on")).year == year
        and _parse_date(ev.get("credited_on")) > observed_on
        for ev in events
    ):
        return False

    adj_pts, adj_err = _annual_credit_adjustment_points(
        ledger,
        year=year,
        after_date=jan_1,
        through_date=observed_on,
        baseline_included_adjustment_ids=set(),
    )
    if adj_err or adj_pts is None:
        return False

    cycle_movements, movement_err = _verified_year_cycle_movements(
        ledger, year=year, through_date=observed_on
    )
    if movement_err or cycle_movements is None:
        return False

    return True



def _resolve_freshest_balance_observation(
    account_state: dict[str, Any],
    *,
    opening_balance: int | None = None,
    observed_at: str | datetime | None = None,
    source: str | None = None,
) -> tuple[int | None, str | None, str | None]:
    """Return the freshest observed Xiaomi balance, timestamp, and provenance without inventing history."""
    if type(opening_balance) is int and opening_balance >= 0:
        obs_str = (
            observed_at.isoformat()
            if isinstance(observed_at, datetime)
            else str(observed_at).strip()
            if isinstance(observed_at, str) and observed_at.strip()
            else None
        )
        src_str = (
            str(source).strip()[:240]
            if isinstance(source, str) and source.strip()
            else "xiaomi_points_center_diagnostic_snapshot"
        )
        return opening_balance, obs_str, src_str

    if not isinstance(account_state, dict):
        return None, None, None
    raw_bal = account_state.get("last_known_points")
    if type(raw_bal) is int and raw_bal >= 0:
        updated_raw = account_state.get("points_updated_utc")
        obs_str = updated_raw.strip() if isinstance(updated_raw, str) and updated_raw.strip() else None
        if obs_str is None:
            for hist_key in ("balance_history", "points_history"):
                hist = account_state.get(hist_key)
                if isinstance(hist, list) and hist:
                    last_row = hist[-1]
                    if isinstance(last_row, dict) and isinstance(last_row.get("date"), str) and last_row["date"].strip():
                        obs_str = last_row["date"].strip()[:10]
                        break
        src_str = (
            str(source).strip()[:240]
            if isinstance(source, str) and source.strip()
            else (
                "xiaomi_points_center_diagnostic_snapshot"
                if isinstance(updated_raw, str) and updated_raw.strip()
                else "xiaomi_saved_balance_snapshot"
            )
        )
        return raw_bal, obs_str, src_str

    for hist_key in ("balance_history", "points_history"):
        hist = account_state.get(hist_key)
        if isinstance(hist, list):
            for row in reversed(hist):
                if (
                    isinstance(row, dict)
                    and type(row.get("points")) is int
                    and row["points"] >= 0
                ):
                    row_date = row.get("date")
                    obs_str = row_date.strip()[:10] if isinstance(row_date, str) and row_date.strip() else None
                    return row["points"], obs_str, "xiaomi_saved_balance_history"
    return None, None, None


def _append_forward_point_lot(
    ledger: dict[str, Any],
    *,
    lot_id: str,
    credited_on: date,
    points: int,
    expires_on: date,
    expiry_date_is_estimate: bool,
    source: str,
) -> None:
    """Record a newly forward-tracked point lot idempotently without touching legacy lots."""
    if type(points) is not int or points <= 0:
        return
    forward_lots = ledger.setdefault("forward_point_lots", [])
    if not isinstance(forward_lots, list):
        forward_lots = []
        ledger["forward_point_lots"] = forward_lots
    if any(isinstance(item, dict) and item.get("lot_id") == lot_id for item in forward_lots):
        return
    forward_lots.append({
        "lot_id": lot_id,
        "credited_on": credited_on.isoformat(),
        "remaining_points": int(points),
        "estimated_expires_on": expires_on.isoformat(),
        "expiry_date_is_estimate": bool(expiry_date_is_estimate),
        "source": str(source)[:240],
        "origin": "forward_tracked",
    })


def _forward_tracked_year_credits(
    ledger: dict[str, Any],
    *,
    year: int,
    through_date: date,
) -> int:
    """Sum verified forward-tracked credits earned in ``year`` through ``through_date``."""
    total = 0
    for ev in ledger.get("events", []) if isinstance(ledger.get("events"), list) else []:
        if not isinstance(ev, dict):
            continue
        try:
            ev_d = _parse_date(ev.get("credited_on"))
        except (TypeError, ValueError):
            continue
        pts = ev.get("points")
        if ev_d.year == year and ev_d <= through_date and type(pts) is int and pts > 0:
            total += pts
    for adj in ledger.get("balance_adjustments", []) if isinstance(ledger.get("balance_adjustments"), list) else []:
        if not isinstance(adj, dict):
            continue
        attr = str(adj.get("attribution") or "").strip().lower()
        if attr not in VERIFIED_CREDIT_ATTRIBUTIONS or adj.get("verified") is not True:
            continue
        delta = adj.get("delta_points")
        if type(delta) is not int or delta <= 0:
            continue
        try:
            adj_d = _parse_date(adj.get("observed_on"))
        except (TypeError, ValueError):
            continue
        if adj_d.year == year and adj_d <= through_date:
            total += delta
    return total


def _adjustment_canonical_id(item: dict[str, Any], index: int) -> str:
    """Return a stable canonical identifier for a balance_adjustments row."""
    ref = item.get("reference_id")
    if isinstance(ref, str) and ref.strip():
        return f"ref:{ref.strip()}"
    return (
        f"idx:{index}:{item.get('observed_on')}:{item.get('attribution')}:{item.get('delta_points')}"
    )


def _annual_credit_adjustment_points(
    ledger: dict[str, Any],
    *,
    year: int,
    after_date: date,
    through_date: date,
    baseline_included_adjustment_ids: set[str] | None = None,
    ignore_after_through: bool = False,
    fail_on_unattributed: bool = True,
) -> tuple[int | None, str | None]:
    """Validate year adjustments and total verified positive non-Daily-Fire credits.

    Unattributed or unverified positive adjustments in ``year`` after the baseline
    cutoff fail closed with ``ANNUAL_CREDIT_RECONCILIATION_REQUIRED``.
    Previous-year adjustments never contaminate ``year``.
    """
    adjustments = ledger.get("balance_adjustments", [])
    if adjustments is None:
        return 0, None
    if not isinstance(adjustments, list):
        return None, "ANNUAL_EVENT_LEDGER_INVALID"

    included_ids = baseline_included_adjustment_ids or set()
    total = 0
    for idx, item in enumerate(adjustments):
        if type(item) is not dict:
            return None, "ANNUAL_EVENT_LEDGER_INVALID"
        try:
            obs_on = _parse_date(item.get("observed_on"))
        except (TypeError, ValueError):
            return None, "ANNUAL_EVENT_LEDGER_INVALID"
        delta = item.get("delta_points")
        if type(delta) is not int:
            return None, "ANNUAL_EVENT_LEDGER_INVALID"
        if obs_on.year != year:
            continue
        if obs_on > through_date:
            if ignore_after_through:
                continue
            return None, "ANNUAL_EVENT_LEDGER_INVALID"
        if delta <= 0:
            continue
        attr = str(item.get("attribution") or "unknown").strip().lower()
        if attr == "cancellation_restoration":
            continue
        adj_id = _adjustment_canonical_id(item, idx)
        if obs_on < after_date or (obs_on == after_date and adj_id in included_ids):
            continue
        src = item.get("source")
        if (
            attr in VERIFIED_CREDIT_ATTRIBUTIONS
            and item.get("verified") is True
            and isinstance(src, str)
            and src.strip()
        ):
            total += delta
        elif fail_on_unattributed:
            return None, "ANNUAL_CREDIT_RECONCILIATION_REQUIRED"
    return total, None


def _has_pre_year_observed_balance(
    account_state: dict[str, Any],
    ledger: dict[str, Any],
    *,
    year: int,
) -> bool:
    """Return True when a valid observed wallet balance existed before ``year``-01-01."""
    jan_1 = date(year, 1, 1)
    snap = ledger.get("opening_snapshot")
    if (
        isinstance(snap, dict)
        and type(snap.get("opening_balance_points")) is int
        and int(snap["opening_balance_points"]) >= 0
        and isinstance(snap.get("opening_balance_observed_at"), str)
        and len(snap["opening_balance_observed_at"].strip()) >= 10
    ):
        try:
            if _parse_date(snap["opening_balance_observed_at"].strip()[:10]) < jan_1:
                return True
        except ValueError:
            pass

    for list_key, date_key, bal_key in (
        ("events", "credited_on", "after_points"),
        ("redemptions", "redeemed_on", "balance_after"),
        ("cancellations", "cancelled_on", "balance_after"),
        ("expirations", "expired_on", "balance_after"),
    ):
        rows = ledger.get(list_key)
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                dt = _parse_date(row.get(date_key))
            except (TypeError, ValueError):
                continue
            if dt < jan_1 and type(row.get(bal_key)) is int and int(row[bal_key]) >= 0:
                return True

    years_map = ledger.get("calendar_years")
    if isinstance(years_map, dict):
        for yr_key, ys in years_map.items():
            try:
                yr_num = int(yr_key)
            except (TypeError, ValueError):
                continue
            if yr_num < year and isinstance(ys, dict) and ys.get("baseline_verified") is True:
                return True

    if isinstance(account_state, dict):
        for hist_key in ("balance_history", "points_history"):
            hist = account_state.get(hist_key)
            if not isinstance(hist, list):
                continue
            for item in hist:
                if not isinstance(item, dict):
                    continue
                try:
                    dt = _parse_date(item.get("date"))
                except (TypeError, ValueError):
                    continue
                if dt < jan_1 and type(item.get("points")) is int and int(item["points"]) >= 0:
                    return True
    return False


def _can_auto_initialize_jan1_rollover(
    account_state: dict[str, Any],
    ledger: dict[str, Any],
    *,
    year: int,
    observed_on: date,
    prior_ledger_existed: bool,
    malformed_ledger: bool,
) -> bool:
    """Authorize a zero January 1 baseline only when tracking covered the year start cleanly.

    Requires tracking active strictly before ``date(year, 1, 1)`` with an observed
    pre-Jan-1 balance anchor and zero unattributed/conflicting movements in ``year``.
    Previous-year unknown baselines or unknown point lots do not block a clean new year.
    """
    if not prior_ledger_existed or malformed_ledger:
        return False
    jan_1 = date(year, 1, 1)
    if observed_on < jan_1:
        return False

    raw_start = (
        ledger.get("tracking_started_on")
        or (ledger.get("opening_snapshot") or {}).get("tracking_started_at")
    )
    if not isinstance(raw_start, str) or len(raw_start.strip()) < 10:
        return False
    try:
        tracking_started = _parse_date(raw_start.strip()[:10])
    except ValueError:
        return False
    if tracking_started >= jan_1:
        return False

    if not _has_pre_year_observed_balance(account_state, ledger, year=year):
        return False

    years_map = ledger.get("calendar_years")
    existing_ys = years_map.get(str(year)) if isinstance(years_map, dict) else None
    if isinstance(existing_ys, dict):
        if existing_ys.get("baseline_verified") is True:
            return False
        if existing_ys.get("baseline_source") is not None or existing_ys.get("reconciled_through_date") is not None:
            return False
        reasons = existing_ys.get("reconciliation_reasons") or []
        if not isinstance(reasons, list) or not set(str(r) for r in reasons) <= {
            "historical_calendar_year_baseline_missing"
        }:
            return False

    ev_pts = _annual_event_points(
        ledger,
        year=year,
        after_date=jan_1,
        through_date=observed_on,
        baseline_included_event_ids=set(),
    )
    if ev_pts is None:
        return False

    events = ledger.get("events", [])
    if any(
        isinstance(ev, dict)
        and _parse_date(ev.get("credited_on")).year == year
        and _parse_date(ev.get("credited_on")) > observed_on
        for ev in events
    ):
        return False

    adj_pts, adj_err = _annual_credit_adjustment_points(
        ledger,
        year=year,
        after_date=jan_1,
        through_date=observed_on,
        baseline_included_adjustment_ids=set(),
    )
    if adj_err or adj_pts is None:
        return False

    cycle_movements, movement_err = _verified_year_cycle_movements(
        ledger, year=year, through_date=observed_on
    )
    if movement_err or cycle_movements is None:
        return False

    return True


def bootstrap_opening_snapshot(
    account_state: dict[str, Any],
    today: str | date,
    *,
    opening_balance: int | None = None,
    observed_at: str | datetime | None = None,
    source: str | None = None,
) -> dict[str, Any]:
    """Establish or migrate an idempotent opening snapshot without fabricating legacy history."""
    observed_on = _parse_date(today)
    ledger = ensure_account_ledger(
        account_state,
        observed_on,
        opening_balance=opening_balance,
        observed_at=observed_at,
        source=source,
    )
    return copy.deepcopy(ledger["opening_snapshot"])


def ensure_account_ledger(
    account_state: dict[str, Any],
    today: str | date,
    *,
    opening_balance: int | None = None,
    observed_at: str | datetime | None = None,
    source: str | None = None,
    allow_year_rollover: bool = True,
) -> dict[str, Any]:
    """Create or safely migrate the ledger using automatic opening snapshot + forward tracking."""
    observed_on = _parse_date(today)
    prior_ledger = account_state.get(LEDGER_KEY)
    prior_ledger_existed = (
        isinstance(prior_ledger, dict) and prior_ledger.get("schema_version") == LEDGER_SCHEMA_VERSION
    )
    ledger = prior_ledger
    if not prior_ledger_existed:
        ledger = {
            "schema_version": LEDGER_SCHEMA_VERSION,
            "tracking_started_on": observed_on.isoformat(),
            "events": [],
            "uncredited_checkins": [],
            "balance_adjustments": [],
            "redemptions": [],
            "cancellations": [],
            "expirations": [],
            "forward_point_lots": [],
            "calendar_years": {},
            "point_lots_reconciled": False,
            "point_lot_reconciliation_reason": (
                "Opening balance contains pre-tracking points with unknown credit dates."
            ),
        }
        account_state[LEDGER_KEY] = ledger

    events = ledger.get("events")
    events_invalid = not isinstance(events, list)
    if events_invalid:
        # Preserve fail-closed state even though the malformed value is replaced.
        ledger["events"] = []

    uncredited = ledger.get("uncredited_checkins")
    if uncredited is None:
        ledger["uncredited_checkins"] = []
    elif not isinstance(uncredited, list):
        ledger["uncredited_checkins"] = []
        # A malformed observation log is not allowed to create credited points.
        # Mark the annual record for review without blocking daily check-in actions.
        years_for_review = ledger.get("calendar_years")
        if isinstance(years_for_review, dict):
            review_state = years_for_review.get(str(observed_on.year))
            if isinstance(review_state, dict):
                review_state["reconciliation_required"] = True
                _add_reason(review_state, "uncredited_checkin_history_invalid")

    adjustments = ledger.get("balance_adjustments")
    adjustments_invalid = not isinstance(adjustments, list)
    if adjustments_invalid:
        ledger["balance_adjustments"] = []

    redemptions = ledger.get("redemptions")
    redemptions_invalid = False
    if redemptions is None:
        ledger["redemptions"] = []
    elif not isinstance(redemptions, list):
        ledger["redemptions"] = []
        redemptions_invalid = True

    cancellations = ledger.get("cancellations")
    cancellations_invalid = False
    if cancellations is None:
        ledger["cancellations"] = []
    elif not isinstance(cancellations, list):
        ledger["cancellations"] = []
        cancellations_invalid = True

    expirations = ledger.get("expirations")
    expirations_invalid = False
    if expirations is None:
        ledger["expirations"] = []
    elif not isinstance(expirations, list):
        ledger["expirations"] = []
        expirations_invalid = True

    if not isinstance(ledger.get("forward_point_lots"), list):
        ledger["forward_point_lots"] = []

    years = ledger.get("calendar_years")
    years_invalid = not isinstance(years, dict)
    if years_invalid:
        ledger["calendar_years"] = {}

    year_key = str(observed_on.year)
    year_state = ledger["calendar_years"].get(year_key)
    if not isinstance(year_state, dict):
        year_state = {
            "baseline_credited_points": None,
            "baseline_verified": False,
            "baseline_verified_on": None,
            "baseline_source": None,
            "reconciled_through_date": None,
            "reconciliation_required": True,
            "reconciliation_reasons": ["historical_calendar_year_baseline_missing"],
        }
        ledger["calendar_years"][year_key] = year_state

    if events_invalid:
        year_state["reconciliation_required"] = True
        _add_reason(year_state, "event_history_invalid_or_missing")
    if redemptions_invalid:
        year_state["reconciliation_required"] = True
        _add_reason(year_state, "redemption_history_invalid")
    if cancellations_invalid:
        year_state["reconciliation_required"] = True
        _add_reason(year_state, "cancellation_history_invalid")
    if expirations_invalid:
        year_state["reconciliation_required"] = True
        _add_reason(year_state, "expiration_history_invalid")
    if (
        adjustments_invalid
        or years_invalid
        or redemptions_invalid
        or cancellations_invalid
        or expirations_invalid
    ):
        ledger["point_lots_reconciled"] = False
        ledger["point_lot_reconciliation_reason"] = (
            "Ledger adjustment or calendar-year history is malformed; reconcile from Xiaomi records."
        )

    # Establish or migrate the opening snapshot idempotently without fabricating legacy facts.
    existing_snap = ledger.get("opening_snapshot")
    has_settled_snap = (
        isinstance(existing_snap, dict)
        and type(existing_snap.get("opening_balance_points")) is int
        and int(existing_snap["opening_balance_points"]) >= 0
        and isinstance(existing_snap.get("opening_balance_observed_at"), str)
        and bool(existing_snap["opening_balance_observed_at"].strip())
    )
    if not has_settled_snap:
        snap_bal, snap_obs_at, snap_src = _resolve_freshest_balance_observation(
            account_state,
            opening_balance=opening_balance,
            observed_at=observed_at,
            source=source,
        )
        prior_started = ledger.get("tracking_started_at") or ledger.get("tracking_started_on") or observed_on.isoformat()
        effective_obs_at = snap_obs_at or (observed_on.isoformat() if snap_bal is not None else None)
        snap_payload = {
            "opening_balance_points": snap_bal,
            "opening_balance_observed_at": effective_obs_at,
            "opening_balance_source": snap_src if snap_bal is not None else None,
            "tracking_started_at": prior_started,
        }
        ledger["opening_snapshot"] = snap_payload
        ledger["opening_balance_points"] = snap_bal
        ledger["opening_balance_observed_at"] = effective_obs_at
        ledger["opening_balance_source"] = snap_payload["opening_balance_source"]
        ledger["tracking_started_at"] = prior_started
    else:
        ledger.setdefault("opening_balance_points", existing_snap.get("opening_balance_points"))
        ledger.setdefault("opening_balance_observed_at", existing_snap.get("opening_balance_observed_at"))
        ledger.setdefault("opening_balance_source", existing_snap.get("opening_balance_source"))
        ledger.setdefault("tracking_started_at", existing_snap.get("tracking_started_at") or ledger.get("tracking_started_on"))

    malformed_ledger = (
        events_invalid
        or adjustments_invalid
        or years_invalid
        or redemptions_invalid
        or cancellations_invalid
        or expirations_invalid
    )
    if (
        allow_year_rollover
        and not year_state.get("baseline_verified")
        and _can_auto_initialize_jan1_rollover(
            account_state,
            ledger,
            year=observed_on.year,
            observed_on=observed_on,
            prior_ledger_existed=prior_ledger_existed,
            malformed_ledger=malformed_ledger,
        )
    ):
        jan_1_iso = date(observed_on.year, 1, 1).isoformat()
        year_state.update({
            "baseline_credited_points": 0,
            "baseline_included_event_ids": [],
            "baseline_included_adjustment_ids": [],
            "baseline_verified": True,
            "baseline_verified_on": jan_1_iso,
            "baseline_source": f"automatic_calendar_year_rollover:{jan_1_iso}",
            "reconciled_through_date": jan_1_iso,
            "reconciliation_required": False,
            "reconciliation_reasons": [],
        })

    ledger["legacy_point_lots_status"] = (
        LEGACY_STATUS_RECONCILED if ledger.get("point_lots_reconciled") is True else LEGACY_STATUS_UNKNOWN
    )
    ledger["legacy_annual_credits_status"] = (
        LEGACY_STATUS_VERIFIED
        if year_state.get("baseline_verified") is True and year_state.get("reconciliation_required") is not True
        else LEGACY_STATUS_UNKNOWN
    )
    if ledger.get("legacy_redemption_history_status") != LEGACY_STATUS_VERIFIED:
        ledger["legacy_redemption_history_status"] = LEGACY_STATUS_UNKNOWN
    ledger["forward_tracking_status"] = FORWARD_TRACKING_ACTIVE

    return ledger


def record_uncredited_daily_fire_observation(
    account_state: dict[str, Any],
    *,
    credited_on: str | date,
    before_points: int,
    after_points: int,
    expected_credit_points: int | None,
) -> dict[str, Any]:
    """Record a completed check-in whose wallet showed no net point increase.

    This is an observation, not a points-credit event. It must never increase
    annual credited totals or point lots. A same-day duplicate is idempotent.
    """
    day = _parse_date(credited_on)
    if (
        type(before_points) is not int
        or type(after_points) is not int
        or before_points < 0
        or after_points < 0
        or before_points != after_points
    ):
        raise ValueError("An uncredited check-in observation requires an unchanged valid wallet balance.")
    if expected_credit_points is not None and (
        type(expected_credit_points) is not int
        or expected_credit_points not in (10, 110)
    ):
        raise ValueError("Expected Daily Fire reward must be 10, 110, or unknown.")

    ledger = ensure_account_ledger(account_state, day)
    observations = ledger.setdefault("uncredited_checkins", [])
    if not isinstance(observations, list):
        raise ValueError("Uncredited check-in history is invalid; reconcile it before recording.")
    event_id = f"daily-fire-no-credit:{day.isoformat()}"
    entry = {
        "event_id": event_id,
        "observed_on": day.isoformat(),
        "expected_credit_points": expected_credit_points,
        "before_points": before_points,
        "after_points": after_points,
        "observed_balance_delta": 0,
        "status": "CHECK_IN_CONFIRMED_NO_NET_CREDIT",
    }
    existing = next(
        (
            item for item in observations
            if isinstance(item, dict) and item.get("event_id") == event_id
        ),
        None,
    )
    if existing is not None:
        if existing != entry:
            year_state = ledger["calendar_years"][str(day.year)]
            year_state["reconciliation_required"] = True
            _add_reason(year_state, "conflicting_uncredited_checkin_observation")
            return {"recorded": False, "reason": "duplicate_or_conflicting_observation"}
        return {"recorded": False, "reason": "duplicate_observation", "event": existing}

    observations.append(entry)
    return {"recorded": True, "event": entry}


def record_verified_daily_fire_credit(
    account_state: dict[str, Any],
    *,
    credited_on: str | date,
    before_points: int,
    after_points: int,
    result_name: str,
    expected_credit_points: int | None,
    credited_at: str | datetime | None = None,
    observed_at: str | datetime | None = None,
) -> dict[str, Any]:
    """Record credit only when live streak evidence and wallet delta agree."""
    day = _parse_date(credited_on)
    parsed_credited_at = (
        _parse_aware_datetime(credited_at, expected_date=day).isoformat()
        if credited_at is not None else None
    )
    parsed_observed_at = (
        _parse_aware_datetime(observed_at, expected_date=day).isoformat()
        if observed_at is not None else None
    )
    ledger = ensure_account_ledger(account_state, day)
    delta = int(after_points) - int(before_points)
    year_state = ledger["calendar_years"][str(day.year)]

    event_id = f"daily-fire:{day.isoformat()}"
    existing = next(
        (
            item for item in ledger["events"]
            if isinstance(item, dict) and item.get("event_id") == event_id
        ),
        None,
    )
    if existing is not None:
        same = (
            existing.get("points") == expected_credit_points
            and existing.get("observed_balance_delta") == delta
            and existing.get("before_points") == int(before_points)
            and existing.get("after_points") == int(after_points)
        )
        if not same:
            year_state["reconciliation_required"] = True
            reasons = year_state.setdefault("reconciliation_reasons", [])
            if "conflicting_daily_fire_credit_observation" not in reasons:
                reasons.append("conflicting_daily_fire_credit_observation")
        return {"recorded": False, "reason": "duplicate_or_conflicting_event"}

    exc_limit = validate_wallet_limit_exception(account_state, as_of=day)["effective_wallet_limit"]
    if result_name not in VERIFIED_CLAIM_RESULTS:
        reason = "claim_result_not_independently_verified"
    elif type(expected_credit_points) is not int or expected_credit_points not in (10, 110):
        reason = "expected_daily_fire_credit_unknown_from_live_streak"
    elif delta != expected_credit_points:
        reason = "wallet_delta_did_not_match_expected_daily_fire_credit"
    elif int(before_points) > exc_limit or int(after_points) > exc_limit:
        reason = "balance_above_published_wallet_limit"
    else:
        reason = None

    if reason is not None:
        year_state["reconciliation_required"] = True
        reasons = year_state.setdefault("reconciliation_reasons", [])
        if reason not in reasons:
            reasons.append(reason)
        return {"recorded": False, "reason": reason, "observed_delta": delta}

    event = {
        "event_id": event_id,
        "credited_on": day.isoformat(),
        "calendar_year": day.year,
        "points": expected_credit_points,
        "observed_balance_delta": delta,
        "source": "verified_daily_fire_claim_window_balance_delta_and_live_streak",
        "result": result_name,
        "before_points": int(before_points),
        "after_points": int(after_points),
        "estimated_expires_on": _one_year_anniversary(day).isoformat(),
        "expiry_date_is_estimate": True,
        "expiry_basis": "India terms say one year from credit; confirm exact UI expiry",
    }
    if parsed_credited_at is not None:
        event["credited_at"] = parsed_credited_at
    if parsed_observed_at is not None:
        event["observed_at"] = parsed_observed_at
    ledger["events"].append(event)
    _append_forward_point_lot(
        ledger,
        lot_id=event_id,
        credited_on=day,
        points=delta,
        expires_on=_parse_date(event["estimated_expires_on"]),
        expiry_date_is_estimate=True,
        source=event["source"],
    )

    # Keep the persisted wallet snapshot synchronized with a verified post-claim
    # balance. The manager may already have observed this value; direct ledger
    # callers and recovery tools must not leave a stale pre-claim snapshot.
    wallet_snapshot = account_state.get("last_known_points")
    if wallet_snapshot is None or wallet_snapshot in (
        int(before_points), int(after_points)
    ):
        account_state["last_known_points"] = int(after_points)
    else:
        ledger["point_lots_reconciled"] = False
        ledger["point_lot_reconciliation_reason"] = (
            "Verified credit event did not match the persisted wallet snapshot."
        )

    if ledger.get("point_lots_reconciled") is True:
        lots = ledger.get("verified_point_lots", [])
        try:
            known_lot_balance = sum(int(item.get("remaining_points", 0)) for item in lots)
        except (AttributeError, TypeError, ValueError):
            known_lot_balance = -1
        if known_lot_balance == int(before_points):
            lots.append({
                "credited_on": day.isoformat(),
                "remaining_points": delta,
                "estimated_expires_on": event["estimated_expires_on"],
                "expiry_date_is_estimate": True,
                "source": "verified_daily_fire_claim_window_balance_delta_and_live_streak",
            })
            ledger["verified_point_lots"] = lots
        else:
            ledger["point_lots_reconciled"] = False
            ledger["point_lot_reconciliation_reason"] = (
                "Verified point lots did not match the pre-claim wallet balance."
            )
    return {"recorded": True, "event": event}


WEAK_DAILY_FIRE_EVIDENCE_SOURCES = frozenset({
    "",
    "rewardcenter_api",
    "points_center",
    "points_center_balance_only",
    "wallet_delta",
    "balance_delta",
    "inferred",
    "aggregate_balance",
})


def record_verified_manual_daily_fire_credit(
    account_state: dict[str, Any],
    *,
    credited_on: str | date,
    before_points: int,
    after_points: int,
    has_signed_today: bool,
    streak_days: int,
    prior_streak_days: int,
    streak_source: str,
    observed_at: str | datetime,
    credit_transaction_id: str | None = None,
    credit_evidence_source: str | None = None,
    credit_evidence_reference: str | None = None,
    credit_points: int | None = None,
    credited_at: str | datetime | None = None,
) -> dict[str, Any]:
    """Record a manual same-IST-day Daily Fire credit only with independent credit-level Xiaomi evidence.

    Because ``/in/loyalty/rewardcenter`` exposes only check-in boolean/streak
    counters (not transactions or credited amounts) and aggregate wallet deltas
    can collide with independent +10/+110 purchase or promotional bonuses,
    inference from ``has_signed_today`` + streak + wallet delta is rejected.
    Independent credit-level Xiaomi transaction evidence
    (``credit_transaction_id``, non-inference ``credit_evidence_source``,
    ``credit_evidence_reference``, and exact ``credit_points``) is mandatory.
    """
    day = _parse_date(credited_on)
    parsed_observed_at = _parse_aware_datetime(observed_at, expected_date=day).isoformat()
    parsed_credited_at = (
        _parse_aware_datetime(credited_at, expected_date=day).isoformat()
        if credited_at is not None
        else None
    )
    ledger = ensure_account_ledger(account_state, day)

    if (
        type(before_points) is not int
        or type(after_points) is not int
        or before_points < 0
        or after_points < 0
    ):
        return {"recorded": False, "reason": "invalid_manual_claim_balance"}

    delta = int(after_points) - int(before_points)
    event_id = f"daily-fire:{day.isoformat()}"
    tx_id = str(credit_transaction_id).strip() if isinstance(credit_transaction_id, str) else ""
    ev_src = str(credit_evidence_source).strip() if isinstance(credit_evidence_source, str) else ""
    ev_ref = str(credit_evidence_reference).strip() if isinstance(credit_evidence_reference, str) else ""

    for adj in ledger.get("balance_adjustments", []):
        if isinstance(adj, dict) and tx_id and str(adj.get("reference_id") or "").strip() == tx_id:
            mark_year_reconciliation_required(
                account_state,
                observed_on=day,
                reason="conflicting_daily_fire_transaction_id_with_adjustment",
            )
            return {"recorded": False, "reason": "duplicate_or_conflicting_event"}

    existing = next(
        (
            item for item in ledger["events"]
            if isinstance(item, dict)
            and (
                item.get("event_id") == event_id
                or (tx_id and str(item.get("credit_transaction_id") or "").strip() == tx_id)
            )
        ),
        None,
    )
    if existing is not None:
        same = (
            existing.get("event_id") == event_id
            and bool(tx_id)
            and str(existing.get("credit_transaction_id") or "").strip() == tx_id
            and existing.get("points") == credit_points
            and existing.get("observed_balance_delta") == delta
            and existing.get("before_points") == int(before_points)
            and existing.get("after_points") == int(after_points)
            and existing.get("credit_evidence_source") == ev_src
            and existing.get("credit_evidence_reference") == ev_ref
        )
        if same:
            return {"recorded": False, "reason": "duplicate_event", "event": existing}
        mark_year_reconciliation_required(
            account_state,
            observed_on=day,
            reason="conflicting_daily_fire_credit_observation",
        )
        return {"recorded": False, "reason": "duplicate_or_conflicting_event"}

    exc_limit = validate_wallet_limit_exception(account_state, as_of=day)["effective_wallet_limit"]
    expected_credit: int | None = None
    if (
        streak_source == "rewardcenter_api"
        and has_signed_today is True
        and type(streak_days) is int
        and 1 <= streak_days <= 7
        and type(prior_streak_days) is int
        and 0 <= prior_streak_days <= 6
        and streak_days == prior_streak_days + 1
    ):
        expected_credit = 110 if streak_days == 7 else 10

    if not tx_id or not ev_src or ev_src.lower() in WEAK_DAILY_FIRE_EVIDENCE_SOURCES or not ev_ref:
        reason = "manual_daily_fire_credit_evidence_missing"
    elif expected_credit is None:
        reason = "manual_daily_fire_streak_evidence_insufficient"
    elif type(credit_points) is not int or credit_points != expected_credit:
        reason = "credit_transaction_amount_mismatch"
    elif delta != credit_points:
        reason = "wallet_delta_did_not_match_verified_credit_evidence"
    elif int(before_points) > exc_limit or int(after_points) > exc_limit:
        reason = "balance_above_published_wallet_limit"
    else:
        reason = None

    if reason is not None:
        mark_year_reconciliation_required(account_state, observed_on=day, reason=reason)
        return {"recorded": False, "reason": reason, "observed_delta": delta}

    source_text = f"verified_manual_daily_fire:{ev_src}"
    event = {
        "event_id": event_id,
        "credited_on": day.isoformat(),
        "calendar_year": day.year,
        "points": int(credit_points),
        "observed_balance_delta": delta,
        "source": source_text,
        "result": VERIFIED_MANUAL_CLAIM_RESULT,
        "manual_claim": True,
        "credit_transaction_id": tx_id,
        "credit_evidence_source": ev_src,
        "credit_evidence_reference": ev_ref,
        "xiaomi_streak_days": streak_days,
        "before_points": int(before_points),
        "after_points": int(after_points),
        "estimated_expires_on": _one_year_anniversary(day).isoformat(),
        "expiry_date_is_estimate": True,
        "expiry_basis": "India terms say one year from credit; confirm exact UI expiry",
        "observed_at": parsed_observed_at,
    }
    if parsed_credited_at is not None:
        event["credited_at"] = parsed_credited_at
    ledger["events"].append(event)
    _append_forward_point_lot(
        ledger,
        lot_id=event_id,
        credited_on=day,
        points=int(credit_points),
        expires_on=_parse_date(event["estimated_expires_on"]),
        expiry_date_is_estimate=True,
        source=source_text,
    )

    wallet_snapshot = account_state.get("last_known_points")
    if wallet_snapshot is None or wallet_snapshot in (int(before_points), int(after_points)):
        account_state["last_known_points"] = int(after_points)
    else:
        ledger["point_lots_reconciled"] = False
        ledger["legacy_point_lots_status"] = LEGACY_STATUS_UNKNOWN
        ledger["point_lot_reconciliation_reason"] = (
            "Verified manual credit event did not match the persisted wallet snapshot."
        )

    if ledger.get("point_lots_reconciled") is True:
        lots = ledger.get("verified_point_lots", [])
        try:
            known_lot_balance = sum(int(item.get("remaining_points", 0)) for item in lots)
        except (AttributeError, TypeError, ValueError):
            known_lot_balance = -1
        if known_lot_balance == int(before_points) and delta == int(credit_points):
            lots.append({
                "credited_on": day.isoformat(),
                "remaining_points": int(credit_points),
                "estimated_expires_on": event["estimated_expires_on"],
                "expiry_date_is_estimate": True,
                "source": source_text,
            })
            ledger["verified_point_lots"] = lots
        else:
            ledger["point_lots_reconciled"] = False
            ledger["legacy_point_lots_status"] = LEGACY_STATUS_UNKNOWN
            ledger["point_lot_reconciliation_reason"] = (
                "Verified point lots did not match the pre-claim wallet balance."
            )
    return {"recorded": True, "event": event}


def mark_year_reconciliation_required(
    account_state: dict[str, Any],
    *,
    observed_on: str | date,
    reason: str,
) -> None:
    """Flag a missing or ambiguous credit observation without inventing an amount."""
    day = _parse_date(observed_on)
    ledger = ensure_account_ledger(account_state, day)
    year_state = ledger["calendar_years"][str(day.year)]
    year_state["reconciliation_required"] = True
    reasons = year_state.setdefault("reconciliation_reasons", [])
    reason_text = str(reason)[:200]
    if reason_text not in reasons:
        reasons.append(reason_text)
    ledger["legacy_annual_credits_status"] = LEGACY_STATUS_UNKNOWN


def record_unattributed_balance_change(
    account_state: dict[str, Any],
    *,
    observed_on: str | date,
    delta_points: int,
    reason: str,
) -> None:
    """Keep unknown balance movements visible and require manual reconciliation."""
    delta = int(delta_points)
    if delta == 0:
        return
    day = _parse_date(observed_on)
    ledger = ensure_account_ledger(account_state, day)
    ledger["balance_adjustments"].append({
        "observed_on": day.isoformat(),
        "delta_points": delta,
        "reason": str(reason)[:160],
        "attribution": "unknown",
    })
    ledger["point_lots_reconciled"] = False
    ledger["legacy_point_lots_status"] = LEGACY_STATUS_UNKNOWN
    ledger["point_lot_reconciliation_reason"] = (
        "Unattributed balance movement changed the remaining point-lot inventory."
    )

    year_state = ledger["calendar_years"][str(day.year)]
    if delta > 0:
        year_state["reconciliation_required"] = True
        year_state.setdefault("reconciliation_reasons", []).append(
            "unattributed_positive_balance_movement"
        )
        ledger["legacy_annual_credits_status"] = LEGACY_STATUS_UNKNOWN
    else:
        ledger["point_lots_reconciled"] = False
        ledger["point_lot_reconciliation_reason"] = (
            "Balance decreased; redemption, expiry, and adjustment cannot be distinguished."
        )


def _validate_and_normalize_supplied_lots(
    raw_lots: Any,
    *,
    as_of_day: date,
    expected_balance: int,
    source_text: str,
    lot_label: str,
    require_balance_sum_message: str,
) -> list[dict[str, Any]]:
    """Validate and normalize a supplied point-lot inventory against its wallet balance."""
    if not isinstance(raw_lots, list):
        raise ValueError(f"{lot_label} must be a list.")
    normalized_lots: list[dict[str, Any]] = []
    for item in raw_lots:
        if not isinstance(item, dict):
            raise ValueError("Each point lot must be an object.")
        credited_on = _parse_date(item.get("credited_on"))
        raw_remaining = item.get("remaining_points")
        if type(raw_remaining) is not int or raw_remaining <= 0:
            raise ValueError(
                f"{lot_label} require positive integer remaining_points."
            )
        if credited_on > as_of_day:
            raise ValueError(
                f"{lot_label} credit date cannot be after {as_of_day.isoformat()}."
            )
        supplied_expiry = item.get("expires_on") or item.get("estimated_expires_on")
        if supplied_expiry and item.get("expiry_date_is_estimate") is not True:
            expiry_date = _parse_date(supplied_expiry)
            expiry_is_estimate = False
        else:
            expiry_date = (
                _parse_date(supplied_expiry)
                if supplied_expiry
                else _one_year_anniversary(credited_on)
            )
            expiry_is_estimate = True
        if expiry_date < credited_on:
            raise ValueError("A point lot expiry date cannot precede its credit date.")
        if expiry_date <= as_of_day:
            raise ValueError("Remaining point lots must not already be expired.")
        normalized_lots.append({
            "credited_on": credited_on.isoformat(),
            "remaining_points": raw_remaining,
            "estimated_expires_on": expiry_date.isoformat(),
            "expiry_date_is_estimate": expiry_is_estimate,
            "source": str(item.get("source") or source_text)[:240],
        })
    if sum(item["remaining_points"] for item in normalized_lots) != expected_balance:
        raise ValueError(require_balance_sum_message)
    return normalized_lots


def _normalize_checkout_items(
    raw_items: Any,
    *,
    require_non_empty: bool,
    require_positive_value: bool,
    item_label: str,
    default_reason: str | None = None,
) -> tuple[list[dict[str, Any]], int | float]:
    """Validate Xiaomi checkout product line items without applying any rounding formula."""
    if not isinstance(raw_items, list):
        raise ValueError(f"{item_label} must be a list of product line-item objects.")
    if require_non_empty and not raw_items:
        raise ValueError(
            f"{item_label} must contain at least one verified product line item."
        )
    normalized: list[dict[str, Any]] = []
    exact_total = Decimal("0")
    for raw_item in raw_items:
        if type(raw_item) is not dict:
            raise ValueError(f"Each entry in {item_label} must be an object.")
        raw_name = raw_item.get("name")
        if raw_name is None:
            raw_name = raw_item.get("product")
        if raw_name is None:
            raw_name = raw_item.get("title")
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise ValueError(f"Each entry in {item_label} requires a non-empty product name.")
        name_text = raw_name.strip()[:160]

        raw_value = raw_item.get("value")
        for key in ("eligible_value", "amount", "price"):
            if raw_value is None:
                raw_value = raw_item.get(key)
        if (
            type(raw_value) not in (int, float)
            or isinstance(raw_value, bool)
            or not math.isfinite(raw_value)
        ):
            raise ValueError(f"Each entry in {item_label} requires a finite numeric value.")
        if require_positive_value and raw_value <= 0:
            raise ValueError(f"Each entry in {item_label} must have a positive value.")
        if not require_positive_value and raw_value < 0:
            raise ValueError(f"Each entry in {item_label} cannot have a negative value.")

        item_dec = Decimal(str(raw_value))
        exact_total += item_dec
        clean_value: int | float = (
            int(raw_value) if isinstance(raw_value, int) else float(raw_value)
        )
        normalized_item: dict[str, Any] = {
            "name": name_text,
            "value": clean_value,
        }
        qty = raw_item.get("quantity")
        if qty is not None:
            if type(qty) is not int or qty <= 0:
                raise ValueError(f"Optional quantity in {item_label} must be a positive integer.")
            normalized_item["quantity"] = qty
        for opt_key in ("sku", "category"):
            opt_val = raw_item.get(opt_key)
            if opt_val is not None:
                if not isinstance(opt_val, str) or not opt_val.strip():
                    raise ValueError(f"Optional {opt_key} in {item_label} must be a non-empty string.")
                normalized_item[opt_key] = opt_val.strip()[:80]
        if default_reason is not None:
            raw_reason = raw_item.get("reason")
            if raw_reason is None:
                raw_reason = raw_item.get("exclusion_reason")
            if raw_reason is None:
                normalized_item["reason"] = default_reason
            elif not isinstance(raw_reason, str) or not raw_reason.strip():
                raise ValueError(f"Excluded item reason in {item_label} cannot be blank when supplied.")
            else:
                normalized_item["reason"] = raw_reason.strip()[:200]
        normalized.append(normalized_item)

    total_value: int | float = (
        int(exact_total) if exact_total == exact_total.to_integral_value() else float(exact_total)
    )
    return normalized, total_value


def _validate_checkout_redemption_evidence(
    *,
    redeemed_points: int,
    order_reference: Any,
    eligible_items: Any,
    excluded_items: Any,
    displayed_max_redeemable_points: Any,
    checkout_evidence_reference: Any,
    checkout_evidence_sha256: Any,
) -> dict[str, Any]:
    """Validate required Xiaomi checkout evidence and enforce the displayed max points limit."""
    if not isinstance(order_reference, str) or not order_reference.strip():
        raise ValueError(
            "Xiaomi order_reference is required as checkout evidence for redemption recording."
        )
    order_ref = order_reference.strip()
    if len(order_ref) > 120:
        raise ValueError("order_reference must be 120 characters or fewer.")

    if not isinstance(checkout_evidence_reference, str) or not checkout_evidence_reference.strip():
        raise ValueError(
            "checkout_evidence_reference is required to trace the Xiaomi checkout screenshot or receipt."
        )
    evidence_ref = checkout_evidence_reference.strip()
    if len(evidence_ref) > 240:
        raise ValueError("checkout_evidence_reference must be 240 characters or fewer.")
    if "data:" in evidence_ref.lower() and "base64" in evidence_ref.lower():
        raise ValueError(
            "checkout_evidence_reference must not embed inline base64 screenshot payloads."
        )

    if (
        not isinstance(checkout_evidence_sha256, str)
        or not _EVIDENCE_SHA256_RE.fullmatch(checkout_evidence_sha256.strip())
    ):
        raise ValueError(
            "checkout_evidence_sha256 must be a valid 64-character hexadecimal SHA-256 digest."
        )
    evidence_sha256 = checkout_evidence_sha256.strip().lower()

    if type(displayed_max_redeemable_points) is not int or displayed_max_redeemable_points < 0:
        raise ValueError(
            "displayed_max_redeemable_points must be a non-negative integer from Xiaomi checkout."
        )
    if redeemed_points > displayed_max_redeemable_points:
        raise ValueError(
            f"redeemed_points ({redeemed_points}) exceeds Xiaomi checkout's "
            f"displayed_max_redeemable_points ({displayed_max_redeemable_points})."
        )

    normalized_eligible, eligible_total = _normalize_checkout_items(
        eligible_items,
        require_non_empty=True,
        require_positive_value=True,
        item_label="eligible_items",
    )
    normalized_excluded, excluded_total = _normalize_checkout_items(
        excluded_items,
        require_non_empty=False,
        require_positive_value=False,
        item_label="excluded_items",
        default_reason="Excluded at Xiaomi checkout",
    )
    return {
        "order_reference": order_ref,
        "eligible_items": normalized_eligible,
        "eligible_total_value": eligible_total,
        "excluded_items": normalized_excluded,
        "excluded_total_value": excluded_total,
        "displayed_max_redeemable_points": displayed_max_redeemable_points,
        "checkout_evidence_reference": evidence_ref,
        "checkout_evidence_sha256": evidence_sha256,
    }


def verify_redemption_checkout_evidence_file(
    redemption: dict[str, Any], evidence_file: str | Path
) -> bool:
    """Verify whether a local Xiaomi checkout screenshot/receipt matches the recorded SHA-256."""
    if not isinstance(redemption, dict):
        return False
    expected = redemption.get("checkout_evidence_sha256")
    if not isinstance(expected, str) or not _EVIDENCE_SHA256_RE.fullmatch(expected.strip()):
        return False
    path = Path(evidence_file)
    if not path.is_file():
        return False
    actual = hashlib.sha256(path.read_bytes()).hexdigest()
    return hmac.compare_digest(actual.lower(), expected.strip().lower())


def _validate_stored_redemption_entry(
    item: Any,
    *,
    ledger_or_account: Any = None,
) -> tuple[date, dict[str, Any]] | None:
    """Validate one persisted redemption row including Xiaomi checkout evidence."""
    if type(item) is not dict:
        return None
    tx_id = item.get("transaction_id")
    rd_pts = item.get("redeemed_points")
    b_before = item.get("balance_before")
    b_after = item.get("balance_after")
    src = item.get("source")
    try:
        rd_day = _parse_date(item.get("redeemed_on"))
    except (TypeError, ValueError):
        return None
    max_bal = (
        validate_wallet_limit_exception(ledger_or_account, as_of=rd_day)["effective_wallet_limit"]
        if ledger_or_account is not None
        else PUBLISHED_WALLET_BALANCE_LIMIT
    )
    if (
        type(tx_id) is not str
        or not tx_id.strip()
        or type(rd_pts) is not int
        or rd_pts <= 0
        or type(b_before) is not int
        or type(b_after) is not int
        or b_before < rd_pts
        or b_before > max_bal
        or b_after < 0
        or b_after > max_bal
        or b_before - b_after != rd_pts
        or type(src) is not str
        or not src.strip()
    ):
        return None
    try:
        _validate_checkout_redemption_evidence(
            redeemed_points=rd_pts,
            order_reference=item.get("order_reference"),
            eligible_items=item.get("eligible_items"),
            excluded_items=item.get("excluded_items"),
            displayed_max_redeemable_points=item.get("displayed_max_redeemable_points"),
            checkout_evidence_reference=item.get("checkout_evidence_reference"),
            checkout_evidence_sha256=item.get("checkout_evidence_sha256"),
        )
    except ValueError:
        return None
    return rd_day, item


def _verified_year_cycle_movements(
    ledger: dict[str, Any],
    *,
    year: int,
    through_date: date,
) -> tuple[dict[str, Any] | None, str | None]:
    """Validate redemptions, cancellation restorations, and expiry rows for a year.

    Isolates strictly previous-year (``< year``) invalid/legacy rows that do not
    participate in ``year`` (or later) redemptions or cross-year cancellations,
    while enforcing strict cross-year integrity whenever a prior-year redemption is
    referenced by a cancellation in ``year`` or later.
    """
    redemptions_raw = ledger.get("redemptions", [])
    if not isinstance(redemptions_raw, list):
        return None, "REDEMPTION_LEDGER_INVALID"

    cancellations_raw = ledger.get("cancellations", [])
    if cancellations_raw is None:
        cancellations_raw = []
    if not isinstance(cancellations_raw, list):
        return None, "CANCELLATION_LEDGER_INVALID"

    # First pass over cancellations: enforce structural uniqueness/parseable dates
    # and discover every prior-year redemption referenced by a cancellation >= year.
    parsed_cancellations: list[tuple[date, str, str, dict[str, Any]]] = []
    seen_cancel_ids: set[str] = set()
    cross_year_referenced_tx_ids: set[str] = set()
    for item in cancellations_raw:
        if type(item) is not dict:
            return None, "CANCELLATION_LEDGER_INVALID"
        c_id = item.get("cancellation_id")
        orig_id = item.get("original_transaction_id")
        try:
            c_day = _parse_date(item.get("cancelled_on"))
        except (TypeError, ValueError):
            return None, "CANCELLATION_LEDGER_INVALID"
        if (
            type(c_id) is not str
            or not c_id.strip()
            or c_id.strip() in seen_cancel_ids
            or type(orig_id) is not str
            or not orig_id.strip()
        ):
            return None, "CANCELLATION_LEDGER_INVALID"
        c_id_clean = c_id.strip()
        orig_id_clean = orig_id.strip()
        seen_cancel_ids.add(c_id_clean)
        parsed_cancellations.append((c_day, c_id_clean, orig_id_clean, item))
        if c_day.year >= year:
            cross_year_referenced_tx_ids.add(orig_id_clean)

    # Pass over redemptions: enforce unique IDs/parseable dates across all rows, and
    # strictly validate every redemption in >= year or linked to a cancellation >= year.
    raw_redemptions_meta: dict[str, tuple[date, dict[str, Any]]] = {}
    redemptions_by_id: dict[str, tuple[date, dict[str, Any]]] = {}
    for item in redemptions_raw:
        if type(item) is not dict:
            return None, "REDEMPTION_LEDGER_INVALID"
        tx_id = item.get("transaction_id")
        try:
            rd_day = _parse_date(item.get("redeemed_on"))
        except (TypeError, ValueError):
            return None, "REDEMPTION_LEDGER_INVALID"
        if type(tx_id) is not str or not tx_id.strip():
            return None, "REDEMPTION_LEDGER_INVALID"
        tx_key = tx_id.strip()
        if tx_key in raw_redemptions_meta:
            return None, "REDEMPTION_LEDGER_INVALID"
        raw_redemptions_meta[tx_key] = (rd_day, item)

        if rd_day.year >= year or tx_key in cross_year_referenced_tx_ids:
            validated = _validate_stored_redemption_entry(item, ledger_or_account=ledger)
            if validated is None:
                return None, "REDEMPTION_LEDGER_INVALID"
            redemptions_by_id[tx_key] = validated

    # Second pass over cancellations: enforce full validation for any cancellation in >= year,
    # for any same-year/future redemption, and for all cancellations linked to a cross-year redemption.
    cancelled_per_tx: dict[str, int] = {}
    cancelled_for_year_redemptions = 0
    same_year_restored_points = 0
    for c_day, _c_id, orig_id_clean, item in parsed_cancellations:
        orig_meta = raw_redemptions_meta.get(orig_id_clean)
        orig_year_ge = orig_meta is not None and orig_meta[0].year >= year
        affects_target_or_later = (
            c_day.year >= year
            or orig_year_ge
            or orig_id_clean in cross_year_referenced_tx_ids
        )
        if not affects_target_or_later:
            # Isolated previous-year cancellation unrelated to target year or cross-year state.
            continue

        if orig_id_clean not in redemptions_by_id:
            return None, "CANCELLATION_LEDGER_INVALID"
        restored = item.get("restored_points")
        b_before = item.get("balance_before")
        b_after = item.get("balance_after")
        src = item.get("source")
        c_limit = validate_wallet_limit_exception(ledger, as_of=c_day)["effective_wallet_limit"]
        if (
            type(restored) is not int
            or restored <= 0
            or type(b_before) is not int
            or type(b_after) is not int
            or not 0 <= b_before <= c_limit
            or not 0 <= b_after <= c_limit
            or b_after - b_before != restored
            or type(src) is not str
            or not src.strip()
        ):
            return None, "CANCELLATION_LEDGER_INVALID"
        orig_day, orig_row = redemptions_by_id[orig_id_clean]
        if c_day < orig_day:
            return None, "CANCELLATION_LEDGER_INVALID"
        total_for_tx = cancelled_per_tx.get(orig_id_clean, 0) + restored
        if total_for_tx > int(orig_row["redeemed_points"]):
            return None, "CANCELLATION_LEDGER_INVALID"
        cancelled_per_tx[orig_id_clean] = total_for_tx
        if orig_day.year == year and orig_day <= through_date and c_day <= through_date:
            cancelled_for_year_redemptions += restored
        if c_day.year == year and c_day <= through_date:
            same_year_restored_points += restored

    expirations_raw = ledger.get("expirations", [])
    if expirations_raw is None:
        expirations_raw = []
    if not isinstance(expirations_raw, list):
        return None, "EXPIRATION_LEDGER_INVALID"
    seen_exp_ids: set[str] = set()
    expired_year_points = 0
    for item in expirations_raw:
        if type(item) is not dict:
            return None, "EXPIRATION_LEDGER_INVALID"
        e_id = item.get("expiry_id")
        try:
            e_day = _parse_date(item.get("expired_on"))
        except (TypeError, ValueError):
            return None, "EXPIRATION_LEDGER_INVALID"
        if type(e_id) is not str or not e_id.strip() or e_id.strip() in seen_exp_ids:
            return None, "EXPIRATION_LEDGER_INVALID"
        seen_exp_ids.add(e_id.strip())
        if e_day.year < year:
            # Previous-year expiration records belong to historical lot/expiry uncertainty,
            # isolated in point_lots_reconciled=False rather than blocking new-year credit tracking.
            continue
        e_pts = item.get("expired_points")
        b_before = item.get("balance_before")
        b_after = item.get("balance_after")
        src = item.get("source")
        e_limit = validate_wallet_limit_exception(ledger, as_of=e_day)["effective_wallet_limit"]
        if (
            type(e_pts) is not int
            or e_pts <= 0
            or type(b_before) is not int
            or type(b_after) is not int
            or not 0 <= b_before <= e_limit
            or not 0 <= b_after <= e_limit
            or b_before - b_after != e_pts
            or type(src) is not str
            or not src.strip()
        ):
            return None, "EXPIRATION_LEDGER_INVALID"
        if item.get("expiry_evidence_basis") != "exact_xiaomi_record":
            return None, "EXPIRATION_EVIDENCE_RECONCILIATION_REQUIRED"
        if e_day.year == year and e_day <= through_date:
            expired_year_points += e_pts

    gross_redeemed_points = sum(
        int(row["redeemed_points"])
        for rd_day, row in redemptions_by_id.values()
        if rd_day.year == year and rd_day <= through_date
    )
    net_redeemed_points = max(0, gross_redeemed_points - cancelled_for_year_redemptions)
    return {
        "gross_redeemed_points": gross_redeemed_points,
        "cancelled_points": cancelled_for_year_redemptions,
        "net_redeemed_points": net_redeemed_points,
        "expired_points": expired_year_points,
        "same_year_cancellation_restored_points": same_year_restored_points,
        "cancelled_per_transaction": cancelled_per_tx,
    }, None


def reconcile_calendar_year(
    account_state: dict[str, Any],
    *,
    year: int,
    credited_points_before_tracking: int,
    reconciled_through: str | date,
    source: str,
    current_balance_points: int,
    verified_point_lots: list[dict[str, Any]],
    point_lots_as_of: str | date | None = None,
) -> None:
    """Apply an owner-verified annual baseline; this is never inferred by the bot."""
    value = int(credited_points_before_tracking)
    if year < 2000 or value < 0:
        raise ValueError("Annual baseline must be a non-negative integer for year >= 2000.")
    source_text = str(source).strip()
    if not source_text:
        raise ValueError("A reconciliation source/record reference is required.")

    day = _parse_date(reconciled_through)
    if day.year != year:
        raise ValueError("Reconciliation date must belong to the selected calendar year.")
    lots_as_of = _parse_date(point_lots_as_of or day)
    if lots_as_of < day:
        raise ValueError("Point-lot inventory date cannot precede the annual reconciliation cutoff.")

    current_balance = int(current_balance_points)
    if current_balance < 0:
        raise ValueError("Current wallet balance must be a non-negative integer.")
    if int(account_state.get("last_known_points", -1)) != current_balance:
        raise ValueError(
            "The supplied current balance does not match saved manager state. "
            "Run a fresh read-only diagnostic first."
        )
    wallet_policy = evaluate_wallet_limit_policy(
        account_state, observed_balance=current_balance, as_of=lots_as_of
    )
    if not wallet_policy["policy_valid"]:
        raise ValueError(
            "BALANCE_ABOVE_PUBLISHED_WALLET_LIMIT: Current wallet balance exceeds Xiaomi's "
            "5,000-point wallet limit without explicit verified exception evidence."
        )
    if not isinstance(verified_point_lots, list):
        raise ValueError("verified_point_lots must be a list.")

    ledger = ensure_account_ledger(account_state, day)
    cycle_movements, movement_err = _verified_year_cycle_movements(
        ledger, year=year, through_date=day
    )
    if movement_err or cycle_movements is None:
        raise ValueError(
            "Redemption, cancellation, or expiry ledger history is invalid; repair it before reconciling."
        )
    max_allowed_baseline = ANNUAL_ACCUMULATION_CAP + int(
        cycle_movements["net_redeemed_points"]
    )
    if value > max_allowed_baseline:
        raise ValueError(
            "Annual baseline cannot exceed 5,000 plus verified net redeemed points in this calendar year."
        )

    year_state = ledger["calendar_years"][str(year)]
    existing_baseline_verified = year_state.get("baseline_verified") is True
    previous_baseline = 0
    if existing_baseline_verified:
        previous_through_raw = year_state.get("reconciled_through_date")
        previous_baseline_raw = year_state.get("baseline_credited_points")
        try:
            previous_through = _parse_date(previous_through_raw)
        except (TypeError, ValueError):
            raise ValueError(
                "Existing annual baseline has an invalid reconciliation date; inspect and repair the ledger."
            )
        if (
            previous_through.year != year
            or type(previous_baseline_raw) is not int
            or not 0 <= previous_baseline_raw <= max_allowed_baseline
        ):
            raise ValueError("Existing annual baseline is invalid; inspect and repair the ledger.")
        if day < previous_through:
            raise ValueError(
                "Annual reconciliation cannot move its through-date backwards."
            )
        previous_baseline = previous_baseline_raw
        prior_ids = year_state.get("baseline_included_event_ids")
        if (
            isinstance(prior_ids, list)
            and all(type(item) is str for item in prior_ids)
            and len(prior_ids) == len(set(prior_ids))
        ):
            prior_included_ids = set(prior_ids)
        else:
            # Legacy baselines have no same-day cutoff snapshot. Count every
            # verified event on the old cutoff date again rather than risk
            # silently omitting a claim made later that same day.
            prior_included_ids = set()
        prior_adj_ids = year_state.get("baseline_included_adjustment_ids")
        if (
            isinstance(prior_adj_ids, list)
            and all(type(item) is str for item in prior_adj_ids)
            and len(prior_adj_ids) == len(set(prior_adj_ids))
        ):
            prior_included_adj_ids = set(prior_adj_ids)
        else:
            prior_included_adj_ids = set()
        newly_observed = _annual_event_points(
            ledger,
            year=year,
            after_date=previous_through,
            through_date=day,
            baseline_included_event_ids=prior_included_ids,
        )
        newly_observed_adj, newly_adj_err = _annual_credit_adjustment_points(
            ledger,
            year=year,
            after_date=previous_through,
            through_date=day,
            baseline_included_adjustment_ids=prior_included_adj_ids,
            ignore_after_through=True,
            fail_on_unattributed=False,
        )
        if newly_observed is None or newly_adj_err or newly_observed_adj is None:
            raise ValueError(
                "Daily Fire or verified credit history is invalid; reconcile the source history before setting the annual baseline."
            )
        minimum_baseline = previous_baseline + newly_observed + newly_observed_adj
    else:
        year_floor = date(year, 1, 1) - timedelta(days=1)
        observed_events_total = _annual_event_points(
            ledger,
            year=year,
            after_date=year_floor,
            through_date=day,
            baseline_included_event_ids=set(),
        )
        observed_adj_total, observed_adj_err = _annual_credit_adjustment_points(
            ledger,
            year=year,
            after_date=year_floor,
            through_date=day,
            baseline_included_adjustment_ids=set(),
            ignore_after_through=True,
            fail_on_unattributed=False,
        )
        if observed_events_total is None or observed_adj_err or observed_adj_total is None:
            raise ValueError(
                "Daily Fire or verified credit history is invalid; reconcile the source history before setting the annual baseline."
            )
        minimum_baseline = observed_events_total + observed_adj_total

    if value < minimum_baseline:
        raise ValueError(
            "Annual baseline cannot be lower than previously reconciled credits plus verified Daily Fire events through the new date."
        )

    normalized_lots: list[dict[str, Any]] = []
    for item in verified_point_lots:
        if not isinstance(item, dict):
            raise ValueError("Each point lot must be an object.")
        credited_on = _parse_date(item.get("credited_on"))
        remaining = int(item.get("remaining_points", -1))
        if credited_on > lots_as_of or remaining <= 0:
            raise ValueError(
                "Point lots need a valid credit date on or before the wallet-inventory observation date and a positive remaining balance."
            )
        supplied_expiry = item.get("expires_on")
        if supplied_expiry:
            expiry_date = _parse_date(supplied_expiry)
            if expiry_date < credited_on:
                raise ValueError("A point lot expiry date cannot precede its credit date.")
            if expiry_date <= lots_as_of:
                raise ValueError(
                    "A remaining point lot cannot already be expired or expire on the wallet-inventory observation date. "
                    "Check the exact Xiaomi expiry date and current wallet history."
                )
            expiry_is_estimate = False
        else:
            expiry_date = _one_year_anniversary(credited_on)
            expiry_is_estimate = True
            if expiry_date <= lots_as_of:
                raise ValueError(
                    "The estimated point-lot expiry is on or before the wallet-inventory observation date. "
                    "Supply the exact later expiry shown by Xiaomi only if the account confirms the points are still valid."
                )
        normalized_lots.append({
            "credited_on": credited_on.isoformat(),
            "remaining_points": remaining,
            "estimated_expires_on": expiry_date.isoformat(),
            "expiry_date_is_estimate": expiry_is_estimate,
            "source": str(item.get("source") or source_text)[:240],
        })
    if sum(item["remaining_points"] for item in normalized_lots) != current_balance:
        raise ValueError(
            "Remaining point-lot amounts must add up exactly to the current wallet balance."
        )

    if lots_as_of > day:
        # The annual baseline intentionally stops at a completed day, while
        # the wallet/lot snapshot is taken today. Current-day lots are safe to
        # accept only when their remaining amount is covered by already
        # verified Daily Fire events; unknown purchase/manual credits must
        # wait until they can be included in a completed-day baseline.
        adjustments = ledger.get("balance_adjustments", [])
        if not isinstance(adjustments, list):
            raise ValueError(
                "Balance-adjustment history is invalid; reconcile after reviewing the full Xiaomi history."
            )
        for adjustment in adjustments:
            if type(adjustment) is not dict:
                raise ValueError(
                    "Balance-adjustment history is invalid; reconcile after reviewing the full Xiaomi history."
                )
            try:
                adjusted_on = _parse_date(adjustment.get("observed_on"))
                delta = adjustment.get("delta_points")
            except (TypeError, ValueError):
                raise ValueError(
                    "Balance-adjustment history is invalid; reconcile after reviewing the full Xiaomi history."
                )
            if type(delta) is not int:
                raise ValueError(
                    "Balance-adjustment history is invalid; reconcile after reviewing the full Xiaomi history."
                )
            if (
                day < adjusted_on <= lots_as_of
                and delta > 0
                and adjustment.get("attribution", "unknown") == "unknown"
            ):
                raise ValueError(
                    "An unattributed positive balance movement occurred after the annual cutoff. "
                    "Reconcile through that completed day or record its verified credit before reconciling."
                )

        tracked_after_cutoff = 0
        for event_year in range(day.year, lots_as_of.year + 1):
            event_points = _annual_event_points(
                ledger,
                year=event_year,
                after_date=day,
                through_date=lots_as_of,
                baseline_included_event_ids=set(),
            )
            adj_points, adj_err = _annual_credit_adjustment_points(
                ledger,
                year=event_year,
                after_date=day,
                through_date=lots_as_of,
                baseline_included_adjustment_ids=set(),
            )
            if event_points is None or adj_err or adj_points is None:
                raise ValueError(
                    "Daily Fire event history after the annual cutoff is invalid; reconcile the source history first."
                )
            tracked_after_cutoff += event_points + adj_points

        remaining_lots_after_cutoff = sum(
            item["remaining_points"]
            for item in normalized_lots
            if _parse_date(item["credited_on"]) > day
        )
        if remaining_lots_after_cutoff > tracked_after_cutoff:
            raise ValueError(
                "The current wallet contains point lots credited after the annual cutoff "
                "that are not covered by verified Daily Fire events. Reconcile through a completed day "
                "or record the additional credit from Xiaomi's transaction history first."
            )

    included_event_ids = sorted(
        item["event_id"]
        for item in ledger["events"]
        if _parse_date(item["credited_on"]).year == year
        and _parse_date(item["credited_on"]) <= day
    )
    included_adjustment_ids = sorted(
        _adjustment_canonical_id(item, idx)
        for idx, item in enumerate(ledger.get("balance_adjustments", []))
        if isinstance(item, dict)
        and str(item.get("attribution") or "unknown").strip().lower() != "cancellation_restoration"
        and type(item.get("delta_points")) is int
        and item["delta_points"] > 0
        and _parse_date(item["observed_on"]).year == year
        and _parse_date(item["observed_on"]) <= day
    )
    ledger["calendar_years"][str(year)].update({
        "baseline_credited_points": value,
        "baseline_included_event_ids": included_event_ids,
        "baseline_included_adjustment_ids": included_adjustment_ids,
        "baseline_verified": True,
        "baseline_verified_on": day.isoformat(),
        "baseline_source": source_text[:240],
        "reconciled_through_date": day.isoformat(),
        "reconciliation_required": False,
        "reconciliation_reasons": [],
    })
    ledger["verified_point_lots"] = normalized_lots
    ledger["point_lots_reconciled"] = True
    ledger["point_lot_reconciliation_reason"] = None
    ledger["legacy_point_lots_status"] = LEGACY_STATUS_RECONCILED
    ledger["legacy_annual_credits_status"] = LEGACY_STATUS_VERIFIED


def projected_valid_point_balance(
    account_state: dict[str, Any], *, as_of: str | date
) -> dict[str, Any]:
    """Project only reconciled point lots that remain valid beyond the requested date."""
    day = _parse_date(as_of)
    ledger = account_state.get(LEDGER_KEY)
    if not isinstance(ledger, dict) or ledger.get("point_lots_reconciled") is not True:
        return {"verified": False, "status": "POINT_LOTS_UNRECONCILED"}

    lots = ledger.get("verified_point_lots")
    current_balance = account_state.get("last_known_points")
    if not isinstance(lots, list) or type(current_balance) is not int:
        return {"verified": False, "status": "POINT_LOTS_INVALID"}

    try:
        if any(
            not isinstance(item, dict)
            or type(item.get("remaining_points")) is not int
            or item["remaining_points"] <= 0
            for item in lots
        ):
            return {"verified": False, "status": "POINT_LOTS_INVALID"}
        if sum(item["remaining_points"] for item in lots) != current_balance:
            return {"verified": False, "status": "POINT_LOTS_UNRECONCILED"}
        wallet_policy = evaluate_wallet_limit_policy(
            account_state, observed_balance=current_balance, as_of=day
        )
        if not wallet_policy["policy_valid"]:
            return {
                "verified": False,
                "status": str(wallet_policy["status"]),
                "observed_balance": current_balance,
                "published_wallet_limit": PUBLISHED_WALLET_BALANCE_LIMIT,
                "effective_wallet_limit": wallet_policy["effective_wallet_limit"],
                "excess_above_published_limit": wallet_policy["excess_above_published_limit"],
            }

        valid_points = 0
        expiring_points = 0
        estimated_lot_count = 0
        exact_lot_count = 0
        for item in lots:
            expiry = _parse_date(item.get("estimated_expires_on"))
            credited = _parse_date(item.get("credited_on"))
            if expiry < credited:
                return {"verified": False, "status": "POINT_LOTS_INVALID"}
            if item.get("expiry_date_is_estimate") is True:
                estimated_lot_count += 1
            else:
                exact_lot_count += 1
            if expiry > day:
                valid_points += item["remaining_points"]
            else:
                expiring_points += item["remaining_points"]
    except (AttributeError, KeyError, TypeError, ValueError):
        return {"verified": False, "status": "POINT_LOTS_INVALID"}

    return {
        "verified": True,
        "status": "VERIFIED_LOT_PROJECTION",
        "as_of": day.isoformat(),
        "projected_valid_points": valid_points,
        "points_expired_by_date": expiring_points,
        "estimate_based_lot_count": estimated_lot_count,
        "exact_expiry_lot_count": exact_lot_count,
        "expiry_confidence": (
            "MIXED_EXACT_AND_ESTIMATED"
            if estimated_lot_count and exact_lot_count
            else "ESTIMATED" if estimated_lot_count
            else "EXACT_OWNER_RECONCILED"
        ),
    }


def annual_claim_budget(
    account_state: dict[str, Any],
    *,
    today: str | date,
    required_credit_points: int = MAX_DAILY_FIRE_CREDIT,
    allow_year_rollover: bool = True,
) -> dict[str, Any]:
    """Allow a claim only with a verified yearly baseline and enough cap headroom."""
    day = _parse_date(today)
    if type(required_credit_points) is not int or not 1 <= required_credit_points <= ANNUAL_ACCUMULATION_CAP:
        return {"allowed": False, "status": "INVALID_REQUIRED_CREDIT_POINTS"}
    ledger = account_state.get(LEDGER_KEY)
    if not isinstance(ledger, dict):
        return {"allowed": False, "status": "LEDGER_NOT_INITIALIZED", "provisional": True, "daily_checkin_allowed": True}
    if allow_year_rollover:
        ledger = ensure_account_ledger(account_state, day, allow_year_rollover=True)

    raw_balance = account_state.get("last_known_points")
    forward_year_credits = _forward_tracked_year_credits(ledger, year=day.year, through_date=day)
    wallet_cap_remaining = (
        max(0, ANNUAL_ACCUMULATION_CAP - raw_balance)
        if type(raw_balance) is int and raw_balance >= 0
        else None
    )
    if type(raw_balance) is int and raw_balance > PUBLISHED_WALLET_BALANCE_LIMIT:
        return {
            "allowed": False,
            "status": "BALANCE_ABOVE_PUBLISHED_WALLET_LIMIT",
            "provisional": True,
            "daily_checkin_allowed": True,
            "current_balance_points": raw_balance,
            "published_wallet_limit": PUBLISHED_WALLET_BALANCE_LIMIT,
            "effective_wallet_limit": PUBLISHED_WALLET_BALANCE_LIMIT,
            "excess_above_published_limit": raw_balance - PUBLISHED_WALLET_BALANCE_LIMIT,
            "remaining_wallet_capacity": 0,
            "forward_tracked_year_credits": forward_year_credits,
            "remaining_annual_headroom": None,
            "annual_headroom_confidence": "POLICY_DISCREPANCY",
        }

    year_state = ledger.get("calendar_years", {}).get(str(day.year))
    if not isinstance(year_state, dict) or year_state.get("baseline_verified") is not True:
        return {
            "allowed": False,
            "status": "ANNUAL_BASELINE_UNVERIFIED",
            "provisional": True,
            "daily_checkin_allowed": True,
            "legacy_annual_credits_status": LEGACY_STATUS_UNKNOWN,
            "legacy_point_lots_status": ledger.get("legacy_point_lots_status") or LEGACY_STATUS_UNKNOWN,
            "annual_headroom_confidence": "PROVISIONAL_UNKNOWN_LEGACY_ANNUAL_CREDITS",
            "forward_tracked_year_credits": forward_year_credits,
            "remaining_annual_headroom": None,
            "current_balance_points": raw_balance if type(raw_balance) is int and raw_balance >= 0 else None,
            "remaining_wallet_capacity": wallet_cap_remaining,
        }

    if year_state.get("reconciliation_required", True):
        return {
            "allowed": False,
            "status": "ANNUAL_CREDIT_RECONCILIATION_REQUIRED",
            "provisional": True,
            "daily_checkin_allowed": True,
            "legacy_annual_credits_status": LEGACY_STATUS_UNKNOWN,
            "legacy_point_lots_status": ledger.get("legacy_point_lots_status") or LEGACY_STATUS_UNKNOWN,
            "annual_headroom_confidence": "PROVISIONAL_RECONCILIATION_REQUIRED",
            "forward_tracked_year_credits": forward_year_credits,
            "remaining_annual_headroom": None,
            "current_balance_points": raw_balance if type(raw_balance) is int and raw_balance >= 0 else None,
            "remaining_wallet_capacity": wallet_cap_remaining,
        }

    cycle_movements, movement_err = _verified_year_cycle_movements(
        ledger, year=day.year, through_date=day
    )
    if movement_err or cycle_movements is None:
        return {"allowed": False, "status": movement_err or "REDEMPTION_LEDGER_INVALID"}

    net_redeemed_year = int(cycle_movements["net_redeemed_points"])
    effective_year_allowance = ANNUAL_ACCUMULATION_CAP + net_redeemed_year

    baseline = year_state.get("baseline_credited_points")
    if type(baseline) is not int or not 0 <= baseline <= effective_year_allowance:
        return {"allowed": False, "status": "ANNUAL_BASELINE_INVALID"}

    try:
        through = _parse_date(year_state.get("reconciled_through_date"))
    except (TypeError, ValueError):
        return {"allowed": False, "status": "ANNUAL_BASELINE_INVALID"}
    if through.year != day.year or through > day:
        return {"allowed": False, "status": "ANNUAL_BASELINE_INVALID"}

    included_ids_raw = year_state.get("baseline_included_event_ids")
    if (
        not isinstance(included_ids_raw, list)
        or any(type(item) is not str for item in included_ids_raw)
        or len(included_ids_raw) != len(set(included_ids_raw))
    ):
        return {"allowed": False, "status": "ANNUAL_BASELINE_EVENT_SNAPSHOT_MISSING"}

    included_adj_raw = year_state.get("baseline_included_adjustment_ids")
    if included_adj_raw is None:
        included_adj_ids: set[str] = set()
    elif (
        isinstance(included_adj_raw, list)
        and all(type(item) is str for item in included_adj_raw)
        and len(included_adj_raw) == len(set(included_adj_raw))
    ):
        included_adj_ids = set(included_adj_raw)
    else:
        return {"allowed": False, "status": "ANNUAL_BASELINE_EVENT_SNAPSHOT_MISSING"}

    tracked_events = _annual_event_points(
        ledger,
        year=day.year,
        after_date=through,
        through_date=day,
        baseline_included_event_ids=set(included_ids_raw),
    )
    if tracked_events is None:
        return {"allowed": False, "status": "ANNUAL_EVENT_LEDGER_INVALID"}

    tracked_adjustments, adj_err = _annual_credit_adjustment_points(
        ledger,
        year=day.year,
        after_date=through,
        through_date=day,
        baseline_included_adjustment_ids=included_adj_ids,
    )
    if adj_err or tracked_adjustments is None:
        return {
            "allowed": False,
            "status": adj_err or "ANNUAL_CREDIT_RECONCILIATION_REQUIRED",
            "provisional": True,
            "daily_checkin_allowed": True,
            "legacy_annual_credits_status": LEGACY_STATUS_UNKNOWN,
            "legacy_point_lots_status": ledger.get("legacy_point_lots_status") or LEGACY_STATUS_UNKNOWN,
            "annual_headroom_confidence": "PROVISIONAL_RECONCILIATION_REQUIRED",
            "forward_tracked_year_credits": forward_year_credits,
            "remaining_annual_headroom": None,
            "current_balance_points": raw_balance if type(raw_balance) is int and raw_balance >= 0 else None,
            "remaining_wallet_capacity": wallet_cap_remaining,
        }

    # A future-dated event in the current calendar year is an integrity error,
    # not a credit that can safely be ignored for today's budget.
    for event in ledger.get("events", []):
        if _parse_date(event.get("credited_on")).year == day.year:
            if _parse_date(event.get("credited_on")) > day:
                return {"allowed": False, "status": "ANNUAL_EVENT_LEDGER_INVALID"}

    tracked = tracked_events + tracked_adjustments
    used = baseline + tracked
    allowance_headroom = effective_year_allowance - used
    redemption = latest_redemption_summary(account_state, today=day)
    credits_after_redemption = (
        0
        if redemption is None
        else redemption.get("verified_credits_after_redemption")
    )

    if ledger.get("point_lots_reconciled") is not True:
        remaining_known = (
            allowance_headroom
            if allowance_headroom < 0 or wallet_cap_remaining is None
            else min(allowance_headroom, wallet_cap_remaining)
        )
        return {
            "allowed": False,
            "status": "ANNUAL_CAP_ALREADY_EXCEEDED" if allowance_headroom < 0 else "POINT_LOTS_UNRECONCILED",
            "provisional": True,
            "daily_checkin_allowed": True,
            "legacy_annual_credits_status": LEGACY_STATUS_VERIFIED,
            "legacy_point_lots_status": LEGACY_STATUS_UNKNOWN,
            "annual_headroom_confidence": "VERIFIED",
            "calendar_year": day.year,
            "baseline_credited_points": baseline,
            "tracked_credited_points": tracked,
            "total_accounted_for": used,
            "gross_calendar_year_credits": used,
            "verified_redeemed_points": cycle_movements["gross_redeemed_points"],
            "verified_cancelled_points": cycle_movements["cancelled_points"],
            "verified_net_redeemed_points": net_redeemed_year,
            "effective_year_allowance": effective_year_allowance,
            "allowance_headroom": allowance_headroom,
            "current_balance_points": raw_balance if type(raw_balance) is int and raw_balance >= 0 else None,
            "remaining_wallet_capacity": wallet_cap_remaining,
            "verified_credits_after_redemption": credits_after_redemption,
            "verified_expired_points": cycle_movements["expired_points"],
            "remaining_annual_headroom": remaining_known,
            "redemption_cycle_reopened": net_redeemed_year > 0,
            "forward_tracked_year_credits": forward_year_credits,
        }

    lots = ledger.get("verified_point_lots")
    if not isinstance(lots, list):
        return {"allowed": False, "status": "POINT_LOTS_UNRECONCILED"}
    try:
        current_balance = account_state.get("last_known_points")
        if type(current_balance) is not int or current_balance < 0:
            return {"allowed": False, "status": "WALLET_BALANCE_OUT_OF_RANGE"}
        wallet_policy = evaluate_wallet_limit_policy(
            account_state, observed_balance=current_balance, as_of=day
        )
        if not wallet_policy["policy_valid"]:
            return {
                "allowed": False,
                "status": str(wallet_policy["status"]),
                "current_balance_points": current_balance,
                "published_wallet_limit": PUBLISHED_WALLET_BALANCE_LIMIT,
                "effective_wallet_limit": wallet_policy["effective_wallet_limit"],
                "excess_above_published_limit": wallet_policy["excess_above_published_limit"],
                "remaining_wallet_capacity": 0,
            }
        if any(
            type(item) is not dict
            or type(item.get("remaining_points")) is not int
            or item.get("remaining_points") <= 0
            for item in lots
        ):
            return {"allowed": False, "status": "POINT_LOTS_INVALID"}
        for item in lots:
            credited_on = _parse_date(item.get("credited_on"))
            expires_on = _parse_date(item.get("estimated_expires_on"))
            if credited_on > day or expires_on < credited_on:
                return {"allowed": False, "status": "POINT_LOTS_INVALID"}
        lot_balance = sum(item["remaining_points"] for item in lots)
        expired_lots = [
            item for item in lots
            if _parse_date(item.get("estimated_expires_on")) <= day
        ]
    except (AttributeError, TypeError, ValueError):
        return {"allowed": False, "status": "POINT_LOTS_INVALID"}
    if lot_balance != current_balance:
        return {"allowed": False, "status": "POINT_LOTS_UNRECONCILED"}
    if expired_lots:
        return {
            "allowed": False,
            "status": "POINT_LOT_EXPIRY_RECONCILIATION_REQUIRED",
            "expired_lot_count": len(expired_lots),
            "expired_lot_points": sum(int(item["remaining_points"]) for item in expired_lots),
        }

    # Historical gross verified calendar-year credits stay immutable for audit;
    # owner-verified redemptions reopen same-year earning allowance up to the
    # remaining wallet space below 5,000 points.
    remaining_wallet_capacity = max(0, ANNUAL_ACCUMULATION_CAP - current_balance)

    if allowance_headroom < 0:
        return {
            "allowed": False,
            "status": "ANNUAL_CAP_ALREADY_EXCEEDED",
            "calendar_year": day.year,
            "baseline_credited_points": baseline,
            "tracked_credited_points": tracked,
            "total_accounted_for": used,
            "gross_calendar_year_credits": used,
            "verified_redeemed_points": cycle_movements["gross_redeemed_points"],
            "verified_cancelled_points": cycle_movements["cancelled_points"],
            "verified_net_redeemed_points": net_redeemed_year,
            "effective_year_allowance": effective_year_allowance,
            "allowance_headroom": allowance_headroom,
            "current_balance_points": current_balance,
            "remaining_wallet_capacity": remaining_wallet_capacity,
            "verified_credits_after_redemption": credits_after_redemption,
            "verified_expired_points": cycle_movements["expired_points"],
            "remaining_annual_headroom": allowance_headroom,
            "redemption_cycle_reopened": net_redeemed_year > 0,
            "provisional": False,
            "daily_checkin_allowed": True,
            "legacy_annual_credits_status": LEGACY_STATUS_VERIFIED,
            "legacy_point_lots_status": LEGACY_STATUS_RECONCILED,
            "annual_headroom_confidence": "VERIFIED",
            "forward_tracked_year_credits": forward_year_credits,
        }
    remaining = min(allowance_headroom, remaining_wallet_capacity)
    needed = required_credit_points
    allowed = remaining >= needed
    return {
        "allowed": allowed,
        "status": "CAP_HEADROOM_AVAILABLE" if allowed else "ANNUAL_CAP_HEADROOM_INSUFFICIENT",
        "calendar_year": day.year,
        "baseline_credited_points": baseline,
        "tracked_credited_points": tracked,
        "total_accounted_for": used,
        "gross_calendar_year_credits": used,
        "verified_redeemed_points": cycle_movements["gross_redeemed_points"],
        "verified_cancelled_points": cycle_movements["cancelled_points"],
        "verified_net_redeemed_points": net_redeemed_year,
        "effective_year_allowance": effective_year_allowance,
        "allowance_headroom": allowance_headroom,
        "current_balance_points": current_balance,
        "remaining_wallet_capacity": remaining_wallet_capacity,
        "verified_credits_after_redemption": credits_after_redemption,
        "verified_expired_points": cycle_movements["expired_points"],
        "remaining_annual_headroom": remaining,
        "required_credit_points": needed,
        "redemption_cycle_reopened": net_redeemed_year > 0,
        "provisional": False,
        "daily_checkin_allowed": True,
        "legacy_annual_credits_status": LEGACY_STATUS_VERIFIED,
        "legacy_point_lots_status": LEGACY_STATUS_RECONCILED,
        "annual_headroom_confidence": "VERIFIED",
        "forward_tracked_year_credits": forward_year_credits,
    }


def record_redemption_transaction(
    account_state: dict[str, Any],
    *,
    redeemed_on: str | date,
    redeemed_points: int,
    balance_before: int,
    balance_after: int,
    source: str,
    order_reference: str | None = None,
    eligible_items: list[dict[str, Any]] | None = None,
    excluded_items: list[dict[str, Any]] | None = None,
    displayed_max_redeemable_points: int | None = None,
    checkout_evidence_reference: str | None = None,
    checkout_evidence_sha256: str | None = None,
    transaction_id: str | None = None,
    redeemed_at: str | datetime | None = None,
    same_day_order: str | None = None,
    cycle_id: str | None = None,
    allocation_month: str | None = None,
    verified_post_redemption_lots: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Record an owner-verified partial or full redemption atomically.

    Requires Xiaomi checkout evidence (order reference, eligible product line
    items and values, excluded items, and Xiaomi's displayed maximum redeemable
    points) and rejects transactions exceeding the displayed checkout limit.
    Every input and supplied point lot is fully validated before mutating
    ``account_state``. On any validation error or conflicting duplicate ID, the
    original ``account_state`` remains completely unchanged and cumulative gross
    earned credits are never modified.
    """
    if not isinstance(account_state, dict):
        raise ValueError("account_state must be a dictionary.")

    day = _parse_date(redeemed_on)
    eff_limit = validate_wallet_limit_exception(account_state, as_of=day)["effective_wallet_limit"]
    if type(redeemed_points) is not int or redeemed_points <= 0:
        raise ValueError("redeemed_points must be a positive integer.")
    if (
        type(balance_before) is not int
        or balance_before < redeemed_points
        or balance_before > eff_limit
    ):
        raise ValueError(
            f"balance_before must be an integer between redeemed_points and {eff_limit:,}."
        )
    if (
        type(balance_after) is not int
        or balance_after != balance_before - redeemed_points
        or not 0 <= balance_after <= eff_limit
    ):
        raise ValueError(
            f"balance_after must equal balance_before - redeemed_points within 0..{eff_limit:,}."
        )
    if not isinstance(source, str) or not source.strip():
        raise ValueError("A redemption verification source is required.")
    source_text = source.strip()

    checkout_evidence = _validate_checkout_redemption_evidence(
        redeemed_points=redeemed_points,
        order_reference=order_reference,
        eligible_items=eligible_items,
        excluded_items=excluded_items,
        displayed_max_redeemable_points=displayed_max_redeemable_points,
        checkout_evidence_reference=checkout_evidence_reference,
        checkout_evidence_sha256=checkout_evidence_sha256,
    )

    if transaction_id is not None:
        if not isinstance(transaction_id, str) or not transaction_id.strip():
            raise ValueError("transaction_id must be a non-empty string when provided.")
        tx_id = transaction_id.strip()
    else:
        tx_id = f"redemption:{day.isoformat()}:{redeemed_points}:{balance_before}->{balance_after}"

    parsed_redeemed_at = (
        _parse_aware_datetime(redeemed_at, expected_date=day).isoformat()
        if redeemed_at is not None else None
    )
    if same_day_order is not None:
        if not isinstance(same_day_order, str) or same_day_order not in VALID_SAME_DAY_ORDERS:
            raise ValueError(
                f"same_day_order must be one of {VALID_SAME_DAY_ORDERS} when provided."
            )

    normalized_lots: list[dict[str, Any]] | None = None
    if verified_post_redemption_lots is not None:
        normalized_lots = _validate_and_normalize_supplied_lots(
            verified_post_redemption_lots,
            as_of_day=day,
            expected_balance=balance_after,
            source_text=source_text,
            lot_label="Post-redemption point lots",
            require_balance_sum_message=(
                "Remaining post-redemption point lots must sum exactly to balance_after."
            ),
        )

    entry: dict[str, Any] = {
        "transaction_id": tx_id,
        "redeemed_on": day.isoformat(),
        "redeemed_points": redeemed_points,
        "balance_before": balance_before,
        "balance_after": balance_after,
        "source": source_text[:240],
        **checkout_evidence,
    }
    if redeemed_at is not None:
        entry["redeemed_at"] = parsed_redeemed_at
    if same_day_order is not None:
        entry["same_day_order"] = same_day_order
    if cycle_id is not None:
        if not isinstance(cycle_id, str) or not cycle_id.strip():
            raise ValueError("cycle_id must be a non-empty string when provided.")
        entry["cycle_id"] = cycle_id.strip()
    if allocation_month is not None:
        if not isinstance(allocation_month, str) or not re.fullmatch(
            r"\d{4}-(?:0[1-9]|1[0-2])", allocation_month.strip()
        ):
            raise ValueError("allocation_month must match YYYY-MM when provided.")
        entry["allocation_month"] = allocation_month.strip()

    # Work on an isolated copy until every invariant and wallet check succeeds.
    staged = copy.deepcopy(account_state)
    ledger = ensure_account_ledger(staged, day)
    redemptions = ledger.setdefault("redemptions", [])

    existing = next(
        (
            item for item in redemptions
            if isinstance(item, dict) and item.get("transaction_id") == tx_id
        ),
        None,
    )
    if existing is not None:
        if existing == entry:
            return {"recorded": False, "reason": "duplicate_redemption", "redemption": copy.deepcopy(existing)}
        raise ValueError(
            f"Conflicting redemption transaction ID {tx_id!r} already exists; "
            "original account state was left unchanged."
        )
    conflicting_order = next(
        (
            item for item in redemptions
            if isinstance(item, dict)
            and item.get("order_reference") == checkout_evidence["order_reference"]
        ),
        None,
    )
    if conflicting_order is not None:
        raise ValueError(
            f"Conflicting redemption for order_reference {checkout_evidence['order_reference']!r} "
            "already exists; original account state was left unchanged."
        )

    wallet_snapshot = staged.get("last_known_points")
    if wallet_snapshot is not None and (
        type(wallet_snapshot) is not int or wallet_snapshot not in (balance_before, balance_after)
    ):
        raise ValueError(
            "Saved wallet snapshot does not match redemption balance_before or balance_after."
        )

    redemptions.append(entry)
    staged["last_known_points"] = balance_after

    if balance_after < ANNUAL_ACCUMULATION_CAP:
        staged["ready_cycle_open"] = False
        staged["spend_seen_since_ready"] = True

    if normalized_lots is not None:
        ledger["verified_point_lots"] = normalized_lots
        ledger["point_lots_reconciled"] = True
        ledger["point_lot_reconciliation_reason"] = None
    else:
        ledger["point_lots_reconciled"] = False
        ledger["point_lot_reconciliation_reason"] = (
            "Redemption recorded; reconcile remaining point lots from Xiaomi records."
        )

    # Link at most one matching unattributed negative adjustment or wallet drop
    # observed on or after redeemed_on (supports delayed recording on day D+1).
    adjustments = ledger.get("balance_adjustments")
    if isinstance(adjustments, list):
        candidates: list[tuple[date, int, dict[str, Any]]] = []
        for idx, item in enumerate(adjustments):
            if not isinstance(item, dict):
                continue
            if item.get("attribution", "unknown") != "unknown":
                continue
            if item.get("delta_points") != -redeemed_points:
                continue
            try:
                obs_on = _parse_date(item.get("observed_on"))
            except (TypeError, ValueError):
                continue
            if obs_on >= day:
                candidates.append((obs_on, idx, item))
        if candidates:
            candidates.sort(key=lambda row: (row[0], row[1]))
            matched_adj = candidates[0][2]
            matched_adj["attribution"] = "redemption"
            matched_adj["attributed_redemption_id"] = tx_id
            matched_adj["attributed_redeemed_on"] = day.isoformat()

    for drop_key in ("last_balance_decrease", "balance_decrease_pending"):
        drop_obj = staged.get(drop_key)
        if not isinstance(drop_obj, dict) or drop_obj.get("attributed_redemption_id"):
            continue
        if _redemption_matches_decrease(
            entry,
            observed_on=str(drop_obj.get("detected_at", ""))[:10],
            decrease_points=drop_obj.get("decrease_points"),
            from_points=drop_obj.get("from_points"),
            to_points=drop_obj.get("to_points"),
        ):
            drop_obj["attributed_redemption_id"] = tx_id

    account_state.clear()
    account_state.update(staged)
    return {"recorded": True, "redemption": copy.deepcopy(entry)}


def record_redemption_cancellation(
    account_state: dict[str, Any],
    *,
    cancelled_on: str | date,
    original_transaction_id: str,
    restored_points: int,
    balance_before: int,
    balance_after: int,
    source: str,
    cancellation_id: str | None = None,
    cancelled_at: str | datetime | None = None,
    verified_post_cancellation_lots: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Record an owner-verified redemption cancellation restoration atomically.

    Restored points return to the wallet without creating new earned credits and
    reduce net redeemed capacity linked to the original redemption transaction.
    """
    if not isinstance(account_state, dict):
        raise ValueError("account_state must be a dictionary.")
    day = _parse_date(cancelled_on)
    eff_limit = validate_wallet_limit_exception(account_state, as_of=day)["effective_wallet_limit"]
    if not isinstance(original_transaction_id, str) or not original_transaction_id.strip():
        raise ValueError("original_transaction_id must be a non-empty string.")
    orig_id = original_transaction_id.strip()
    if type(restored_points) is not int or restored_points <= 0:
        raise ValueError("restored_points must be a positive integer.")
    if (
        type(balance_before) is not int
        or not 0 <= balance_before <= eff_limit
    ):
        raise ValueError(f"balance_before must be an integer within 0..{eff_limit:,}.")
    if (
        type(balance_after) is not int
        or balance_after != balance_before + restored_points
        or not 0 <= balance_after <= eff_limit
    ):
        raise ValueError(
            f"balance_after must equal balance_before + restored_points within 0..{eff_limit:,}."
        )
    if not isinstance(source, str) or not source.strip():
        raise ValueError("A cancellation verification source is required.")
    source_text = source.strip()

    if cancellation_id is not None:
        if not isinstance(cancellation_id, str) or not cancellation_id.strip():
            raise ValueError("cancellation_id must be a non-empty string when provided.")
        c_id = cancellation_id.strip()
    else:
        c_id = f"cancellation:{day.isoformat()}:{orig_id}:{restored_points}"

    parsed_cancelled_at = (
        _parse_aware_datetime(cancelled_at, expected_date=day).isoformat()
        if cancelled_at is not None else None
    )
    normalized_lots: list[dict[str, Any]] | None = None
    if verified_post_cancellation_lots is not None:
        normalized_lots = _validate_and_normalize_supplied_lots(
            verified_post_cancellation_lots,
            as_of_day=day,
            expected_balance=balance_after,
            source_text=source_text,
            lot_label="Post-cancellation point lots",
            require_balance_sum_message=(
                "Remaining post-cancellation point lots must sum exactly to balance_after."
            ),
        )

    entry: dict[str, Any] = {
        "cancellation_id": c_id,
        "original_transaction_id": orig_id,
        "cancelled_on": day.isoformat(),
        "restored_points": restored_points,
        "balance_before": balance_before,
        "balance_after": balance_after,
        "source": source_text[:240],
    }
    if parsed_cancelled_at is not None:
        entry["cancelled_at"] = parsed_cancelled_at

    staged = copy.deepcopy(account_state)
    ledger = ensure_account_ledger(staged, day)
    cancellations = ledger.setdefault("cancellations", [])

    existing = next(
        (
            item for item in cancellations
            if isinstance(item, dict) and item.get("cancellation_id") == c_id
        ),
        None,
    )
    if existing is not None:
        if existing == entry:
            return {
                "recorded": False,
                "reason": "duplicate_cancellation",
                "cancellation": copy.deepcopy(existing),
            }
        raise ValueError(
            f"Conflicting cancellation ID {c_id!r} already exists; original account state was left unchanged."
        )

    orig_tx = next(
        (
            item for item in ledger.get("redemptions", [])
            if isinstance(item, dict) and item.get("transaction_id") == orig_id
        ),
        None,
    )
    if orig_tx is None:
        raise ValueError(
            f"Original redemption transaction {orig_id!r} was not found."
        )
    if day < _parse_date(orig_tx["redeemed_on"]):
        raise ValueError(
            "Cancellation date cannot precede the original redemption date."
        )
    orig_day = _parse_date(orig_tx["redeemed_on"])
    if parsed_cancelled_at is not None and orig_tx.get("redeemed_at") is not None:
        orig_at = _parse_aware_datetime(orig_tx["redeemed_at"], expected_date=orig_day)
        c_at = _parse_aware_datetime(parsed_cancelled_at, expected_date=day)
        if c_at <= orig_at:
            raise ValueError(
                "Cancellation timestamp must be strictly after the original redemption timestamp."
            )
    already_cancelled = sum(
        int(item["restored_points"])
        for item in cancellations
        if isinstance(item, dict) and item.get("original_transaction_id") == orig_id
    )
    if already_cancelled + restored_points > int(orig_tx["redeemed_points"]):
        raise ValueError(
            "Restored cancellation points cannot exceed remaining uncancelled points on the original redemption."
        )

    wallet_snapshot = staged.get("last_known_points")
    if wallet_snapshot is not None and (
        type(wallet_snapshot) is not int or wallet_snapshot not in (balance_before, balance_after)
    ):
        raise ValueError(
            "Saved wallet snapshot does not match cancellation balance_before or balance_after."
        )

    cancellations.append(entry)
    staged["last_known_points"] = balance_after

    all_redemptions_by_id: dict[str, tuple[date, dict[str, Any]]] = {}
    valid_rdms: list[tuple[date, int, dict[str, Any]]] = []
    for r_idx, r_item in enumerate(ledger.get("redemptions", [])):
        val_r = _validate_stored_redemption_entry(r_item, ledger_or_account=ledger)
        if val_r is None:
            raise ValueError("Redemption ledger is invalid; original account state was left unchanged.")
        all_redemptions_by_id[str(val_r[1]["transaction_id"]).strip()] = val_r
        if val_r[0] <= day:
            valid_rdms.append((val_r[0], r_idx, val_r[1]))
    valid_rdms.sort(key=lambda row: (row[0], str(row[2].get("redeemed_at") or ""), row[1]))
    orig_pos = next(i for i, row in enumerate(valid_rdms) if str(row[2].get("transaction_id")).strip() == orig_id)
    acct_res = _chronological_redemption_accounting(
        staged, ledger, valid_rdms, all_redemptions_by_id, orig_pos, cutoff=day
    )
    if not acct_res["cancellation_timeline_verified"]:
        raise ValueError(
            "Cancellation conflicts with verified chronological wallet timeline; original account state was left unchanged."
        )

    if normalized_lots is not None:
        ledger["verified_point_lots"] = normalized_lots
        ledger["point_lots_reconciled"] = True
        ledger["point_lot_reconciliation_reason"] = None
    else:
        ledger["point_lots_reconciled"] = False
        ledger["point_lot_reconciliation_reason"] = (
            "Cancellation restoration recorded; reconcile remaining point lots from Xiaomi records."
        )

    adjustments = ledger.get("balance_adjustments")
    if isinstance(adjustments, list):
        for item in adjustments:
            if (
                isinstance(item, dict)
                and item.get("attribution", "unknown") == "unknown"
                and item.get("delta_points") == restored_points
            ):
                try:
                    obs_on = _parse_date(item.get("observed_on"))
                except (TypeError, ValueError):
                    continue
                if obs_on >= day:
                    item["attribution"] = "cancellation_restoration"
                    item["attributed_cancellation_id"] = c_id
                    break

    account_state.clear()
    account_state.update(staged)
    return {"recorded": True, "cancellation": copy.deepcopy(entry)}


record_point_redemption_cancellation = record_redemption_cancellation


def record_point_expiry_event(
    account_state: dict[str, Any],
    *,
    expired_on: str | date,
    expired_points: int,
    balance_before: int,
    balance_after: int,
    source: str,
    expiry_id: str | None = None,
    expiry_evidence_basis: str | None = None,
    verified_post_expiry_lots: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Record a verified Mi Points expiry event atomically without reopening earning capacity."""
    if not isinstance(account_state, dict):
        raise ValueError("account_state must be a dictionary.")
    day = _parse_date(expired_on)
    eff_limit = validate_wallet_limit_exception(account_state, as_of=day)["effective_wallet_limit"]
    if type(expired_points) is not int or expired_points <= 0:
        raise ValueError("expired_points must be a positive integer.")
    if (
        type(balance_before) is not int
        or balance_before < expired_points
        or balance_before > eff_limit
    ):
        raise ValueError(
            f"balance_before must be an integer between expired_points and {eff_limit:,}."
        )
    if (
        type(balance_after) is not int
        or balance_after != balance_before - expired_points
        or not 0 <= balance_after <= eff_limit
    ):
        raise ValueError(
            f"balance_after must equal balance_before - expired_points within 0..{eff_limit:,}."
        )
    if not isinstance(source, str) or not source.strip():
        raise ValueError("An expiry verification source is required.")
    source_text = source.strip()

    if expiry_evidence_basis is None:
        raise ValueError(
            "Exact Xiaomi expiry evidence is required (expiry_evidence_basis='exact_xiaomi_record')."
        )
    if not isinstance(expiry_evidence_basis, str) or not expiry_evidence_basis.strip():
        raise ValueError("expiry_evidence_basis must be a non-empty string.")
    candidate_basis = expiry_evidence_basis.strip()
    if candidate_basis == "estimated_date_elapsed":
        raise ValueError(
            "Cannot infer point expiry merely because an estimated expiry date elapsed; "
            "verify exact expired points in Xiaomi's Mi Points history first."
        )
    if candidate_basis != "exact_xiaomi_record":
        raise ValueError(
            "expiry_evidence_basis must be 'exact_xiaomi_record' for confirmed expiry events."
        )
    normalized_basis = candidate_basis

    if expiry_id is not None:
        if not isinstance(expiry_id, str) or not expiry_id.strip():
            raise ValueError("expiry_id must be a non-empty string when provided.")
        e_id = expiry_id.strip()
    else:
        e_id = f"expiry:{day.isoformat()}:{expired_points}:{balance_before}->{balance_after}"

    normalized_lots: list[dict[str, Any]] | None = None
    if verified_post_expiry_lots is not None:
        normalized_lots = _validate_and_normalize_supplied_lots(
            verified_post_expiry_lots,
            as_of_day=day,
            expected_balance=balance_after,
            source_text=source_text,
            lot_label="Post-expiry point lots",
            require_balance_sum_message=(
                "Remaining post-expiry point lots must sum exactly to balance_after."
            ),
        )

    entry: dict[str, Any] = {
        "expiry_id": e_id,
        "expired_on": day.isoformat(),
        "expired_points": expired_points,
        "balance_before": balance_before,
        "balance_after": balance_after,
        "source": source_text[:240],
        "expiry_evidence_basis": normalized_basis,
    }

    staged = copy.deepcopy(account_state)
    ledger = ensure_account_ledger(staged, day)
    expirations = ledger.setdefault("expirations", [])

    existing = next(
        (
            item for item in expirations
            if isinstance(item, dict) and item.get("expiry_id") == e_id
        ),
        None,
    )
    if existing is not None:
        if existing == entry:
            return {"recorded": False, "reason": "duplicate_expiry", "expiry": copy.deepcopy(existing)}
        raise ValueError(
            f"Conflicting expiry ID {e_id!r} already exists; original account state was left unchanged."
        )

    wallet_snapshot = staged.get("last_known_points")
    if wallet_snapshot is not None and (
        type(wallet_snapshot) is not int or wallet_snapshot not in (balance_before, balance_after)
    ):
        raise ValueError(
            "Saved wallet snapshot does not match expiry balance_before or balance_after."
        )

    expirations.append(entry)
    staged["last_known_points"] = balance_after

    if normalized_lots is not None:
        ledger["verified_point_lots"] = normalized_lots
        ledger["point_lots_reconciled"] = True
        ledger["point_lot_reconciliation_reason"] = None
    else:
        ledger["point_lots_reconciled"] = False
        ledger["point_lot_reconciliation_reason"] = (
            "Expiry event recorded; reconcile remaining point lots from Xiaomi records."
        )
        # Deduct any expired forward-tracked lots chronologically without fabricating legacy lots.
        fwd_lots = ledger.get("forward_point_lots")
        if isinstance(fwd_lots, list) and fwd_lots:
            rem_exp = expired_points
            updated_fwd: list[dict[str, Any]] = []
            for fl in sorted(
                (x for x in fwd_lots if isinstance(x, dict)),
                key=lambda x: (str(x.get("estimated_expires_on") or "9999-99-99"), str(x.get("credited_on") or "")),
            ):
                pts_f = fl.get("remaining_points")
                exp_f = str(fl.get("estimated_expires_on") or "")[:10]
                if type(pts_f) is int and pts_f > 0 and rem_exp > 0 and exp_f and exp_f <= day.isoformat():
                    deduct = min(pts_f, rem_exp)
                    rem_exp -= deduct
                    new_pts = pts_f - deduct
                    if new_pts > 0:
                        fl_copy = dict(fl)
                        fl_copy["remaining_points"] = new_pts
                        updated_fwd.append(fl_copy)
                elif type(pts_f) is int and pts_f > 0:
                    updated_fwd.append(fl)
            ledger["forward_point_lots"] = updated_fwd

    adjustments = ledger.get("balance_adjustments")
    if isinstance(adjustments, list):
        for item in adjustments:
            if (
                isinstance(item, dict)
                and item.get("attribution", "unknown") == "unknown"
                and item.get("delta_points") == -expired_points
            ):
                try:
                    obs_on = _parse_date(item.get("observed_on"))
                except (TypeError, ValueError):
                    continue
                if obs_on >= day:
                    item["attribution"] = "expiry"
                    item["attributed_expiry_id"] = e_id
                    break

    for drop_key in ("last_balance_decrease", "balance_decrease_pending"):
        drop_obj = staged.get(drop_key)
        if not isinstance(drop_obj, dict) or drop_obj.get("attributed_redemption_id") or drop_obj.get("attributed_expiry_id"):
            continue
        if (
            drop_obj.get("decrease_points") == expired_points
            and (
                drop_obj.get("from_points") is None
                or (
                    drop_obj.get("from_points") == balance_before
                    and drop_obj.get("to_points") == balance_after
                )
            )
        ):
            try:
                obs_date = _parse_date(str(drop_obj.get("detected_at", ""))[:10])
            except (TypeError, ValueError):
                continue
            if obs_date >= day:
                drop_obj["attributed_expiry_id"] = e_id

    account_state.clear()
    account_state.update(staged)
    return {"recorded": True, "expiry": copy.deepcopy(entry)}


def _validated_events(ledger: dict[str, Any]) -> list[tuple[date, dict[str, Any]]] | None:
    events = ledger.get("events")
    if not isinstance(events, list):
        return None
    seen: set[str] = set()
    parsed: list[tuple[date, dict[str, Any]]] = []
    for item in events:
        if type(item) is not dict:
            return None
        try:
            credited_on = _parse_date(item.get("credited_on"))
            points = item.get("points")
            before_points = item.get("before_points")
            after_points = item.get("after_points")
            event_id = item.get("event_id")
            result_name = item.get("result")
            calendar_year = item.get("calendar_year")
            observed_delta = item.get("observed_balance_delta")
        except (TypeError, ValueError):
            return None

        ev_limit = validate_wallet_limit_exception(ledger, as_of=credited_on)["effective_wallet_limit"]
        expected_id = f"daily-fire:{credited_on.isoformat()}"
        if (
            type(event_id) is not str
            or event_id != expected_id
            or event_id in seen
            or type(points) is not int
            or points not in (10, 110)
            or type(before_points) is not int
            or type(after_points) is not int
            or not 0 <= before_points <= ev_limit
            or not 0 <= after_points <= ev_limit
            or after_points - before_points != points
            or type(observed_delta) is not int
            or observed_delta != points
            or type(calendar_year) is not int
            or calendar_year != credited_on.year
            or result_name not in VERIFIED_DAILY_FIRE_EVENT_RESULTS
        ):
            return None
        seen.add(event_id)
        parsed.append((credited_on, item))
    parsed.sort(key=lambda pair: pair[0])
    return parsed


def _validated_cancellation_rows(
    ledger: dict[str, Any],
    all_redemptions_by_id: dict[str, tuple[date, dict[str, Any]]],
    *,
    cutoff: date | None = None,
) -> tuple[list[tuple[date, str, dict[str, Any]]], bool]:
    """Validate all persisted cancellation rows strictly against linked redemptions and bounds."""
    cancellations_raw = ledger.get("cancellations", [])
    if cancellations_raw is None:
        return [], True
    if not isinstance(cancellations_raw, list):
        return [], False

    seen_ids: set[str] = set()
    cum_per_tx: dict[str, int] = {}
    valid_rows: list[tuple[date, str, dict[str, Any]]] = []
    for item in cancellations_raw:
        if type(item) is not dict:
            return [], False
        c_id = item.get("cancellation_id")
        orig_id = item.get("original_transaction_id")
        restored = item.get("restored_points")
        b_before = item.get("balance_before")
        b_after = item.get("balance_after")
        src = item.get("source")
        try:
            c_day = _parse_date(item.get("cancelled_on"))
        except (TypeError, ValueError):
            return [], False
        c_limit = validate_wallet_limit_exception(ledger, as_of=c_day)["effective_wallet_limit"]
        if (
            type(c_id) is not str
            or not c_id.strip()
            or c_id.strip() in seen_ids
            or type(orig_id) is not str
            or not orig_id.strip()
            or orig_id.strip() not in all_redemptions_by_id
            or type(restored) is not int
            or restored <= 0
            or type(b_before) is not int
            or type(b_after) is not int
            or not 0 <= b_before <= c_limit
            or not 0 <= b_after <= c_limit
            or b_after - b_before != restored
            or type(src) is not str
            or not src.strip()
        ):
            return [], False
        orig_day, orig_row = all_redemptions_by_id[orig_id.strip()]
        if c_day < orig_day:
            return [], False
        raw_c_at = item.get("cancelled_at")
        c_at_key = ""
        if raw_c_at is not None:
            try:
                c_dt = _parse_aware_datetime(raw_c_at, expected_date=c_day)
            except ValueError:
                return [], False
            c_at_key = c_dt.isoformat()
            if orig_row.get("redeemed_at") is not None:
                try:
                    orig_dt = _parse_aware_datetime(orig_row["redeemed_at"], expected_date=orig_day)
                except ValueError:
                    return [], False
                if c_dt <= orig_dt:
                    return [], False
        total_for_tx = cum_per_tx.get(orig_id.strip(), 0) + restored
        if total_for_tx > int(orig_row["redeemed_points"]):
            return [], False
        seen_ids.add(c_id.strip())
        cum_per_tx[orig_id.strip()] = total_for_tx
        if cutoff is None or c_day <= cutoff:
            valid_rows.append((c_day, c_at_key, item))

    valid_rows.sort(key=lambda row: (row[0], row[1], str(row[2].get("cancellation_id") or "")))
    return valid_rows, True


def _chronological_redemption_accounting(
    account_state: dict[str, Any],
    ledger: dict[str, Any],
    valid_redemptions: list[tuple[date, int, dict[str, Any]]],
    all_redemptions_by_id: dict[str, tuple[date, dict[str, Any]]],
    target_row_idx: int,
    *,
    cutoff: date | None = None,
) -> dict[str, Any]:
    """Chronologically compute effective post-redemption wallet balance without double-counting credits."""
    rd_date, _, target_item = valid_redemptions[target_row_idx]
    target_tx_id = str(target_item.get("transaction_id") or "").strip()
    balance_before = int(target_item["balance_before"])
    balance_after = int(target_item["balance_after"])
    redeemed_pts = int(target_item["redeemed_points"])

    credits_after = 0
    other_adjustments_after = 0
    expirations_after = 0
    same_day_ordering_verified = True
    same_day_ordering_status = "UNAMBIGUOUS"

    validated_events = _validated_events(ledger)
    if validated_events is None:
        return {
            "cancelled_points": 0,
            "net_redeemed_points": redeemed_pts,
            "effective_post_redemption_balance": None,
            "subsequent_cycle_credits": None,
            "subsequent_other_adjustments": 0,
            "subsequent_expirations": 0,
            "same_day_ordering_verified": False,
            "same_day_ordering_status": "LEDGER_EVENTS_INVALID",
            "cancellation_integrity_verified": False,
            "cancellation_timeline_verified": False,
            "expected_current_balance": None,
        }

    cancel_rows, cancel_integrity_ok = _validated_cancellation_rows(
        ledger, all_redemptions_by_id, cutoff=cutoff
    )

    # Collect post-redemption Daily Fire events cleanly using strict same-day rules.
    post_events: list[tuple[date, str | None, int, int, int]] = []
    for event_date, event in validated_events:
        if cutoff is not None and event_date > cutoff:
            continue
        if event_date > rd_date:
            ev_pts = int(event["points"])
            credits_after += ev_pts
            post_events.append((
                event_date,
                str(event["credited_at"]) if event.get("credited_at") is not None else None,
                ev_pts,
                int(event["before_points"]),
                int(event["after_points"]),
            ))
        elif event_date == rd_date:
            ev_before = int(event["before_points"])
            ev_after = int(event["after_points"])
            ev_points = int(event["points"])
            ev_at_raw = event.get("credited_at")
            rd_at_raw = target_item.get("redeemed_at")
            same_day_order = target_item.get("same_day_order")
            if ev_at_raw is not None and rd_at_raw is not None:
                try:
                    ev_at = _parse_aware_datetime(ev_at_raw, expected_date=rd_date)
                    rd_at = _parse_aware_datetime(rd_at_raw, expected_date=rd_date)
                except ValueError:
                    same_day_ordering_verified = False
                    same_day_ordering_status = "SAME_DAY_CREDIT_ORDER_UNVERIFIED"
                    continue
                if ev_at == rd_at:
                    same_day_ordering_verified = False
                    same_day_ordering_status = "SAME_DAY_CREDIT_ORDER_UNVERIFIED"
                elif ev_at < rd_at:
                    if same_day_order == "before_daily_credit":
                        same_day_ordering_verified = False
                        same_day_ordering_status = "SAME_DAY_CREDIT_ORDER_UNVERIFIED"
                else:
                    if (
                        same_day_order == "after_daily_credit"
                        or ev_after == balance_before
                        or ev_before != balance_after
                    ):
                        same_day_ordering_verified = False
                        same_day_ordering_status = "SAME_DAY_CREDIT_ORDER_UNVERIFIED"
                    else:
                        credits_after += ev_points
                        post_events.append((
                            event_date,
                            ev_at.isoformat(),
                            ev_points,
                            ev_before,
                            ev_after,
                        ))
            elif same_day_order in VALID_SAME_DAY_ORDERS:
                if same_day_order == "after_daily_credit":
                    pass
                else:
                    if ev_after == balance_before or ev_before != balance_after or ev_after <= balance_after:
                        same_day_ordering_verified = False
                        same_day_ordering_status = "SAME_DAY_CREDIT_ORDER_UNVERIFIED"
                    else:
                        credits_after += ev_points
                        post_events.append((
                            event_date,
                            None,
                            ev_points,
                            ev_before,
                            ev_after,
                        ))
            elif ev_after == balance_before:
                pass
            else:
                same_day_ordering_verified = False
                same_day_ordering_status = "SAME_DAY_CREDIT_ORDER_UNVERIFIED"

    cancelled_for_tx = sum(
        int(c_item["restored_points"])
        for _, _, c_item in cancel_rows
        if str(c_item.get("original_transaction_id") or "").strip() == target_tx_id
    )
    net_redeemed = max(0, redeemed_pts - cancelled_for_tx)
    effective_post_bal = balance_after + cancelled_for_tx
    eff_rdm_limit = validate_wallet_limit_exception(ledger, as_of=rd_date)["effective_wallet_limit"]
    timeline_ok = bool(cancel_integrity_ok and 0 <= effective_post_bal <= eff_rdm_limit)

    # Collect post-redemption expirations, non-shadow adjustments, cancellations, and subsequent redemptions.
    movements_by_day: dict[date, list[dict[str, Any]]] = {}

    for ev_d, ev_at_iso, ev_pts, ev_b, ev_a in post_events:
        movements_by_day.setdefault(ev_d, []).append({
            "kind": "event", "ts": ev_at_iso, "delta": ev_pts, "before": ev_b, "after": ev_a, "orig_id": None,
        })

    # Track prior redemption IDs on the same day so we don't mix cancellations from an earlier same-day tx.
    prior_same_day_tx_ids = {
        str(row[2].get("transaction_id") or "").strip()
        for idx_i, row in enumerate(valid_redemptions)
        if idx_i < target_row_idx and row[0] == rd_date
    }
    later_tx_dates = {
        str(row[2].get("transaction_id") or "").strip(): (row[0], str(row[2].get("redeemed_at") or ""))
        for idx_i, row in enumerate(valid_redemptions)
        if idx_i > target_row_idx
    }
    target_rd_at = str(target_item.get("redeemed_at") or "")
    for c_d, c_at_iso, c_item in cancel_rows:
        if c_d < rd_date:
            continue
        c_orig_id = str(c_item.get("original_transaction_id") or "").strip()
        if c_orig_id in prior_same_day_tx_ids:
            if not (c_at_iso and target_rd_at and c_at_iso > target_rd_at):
                continue
        if c_d == rd_date and c_orig_id == target_tx_id and c_at_iso and target_rd_at and c_at_iso <= target_rd_at:
            timeline_ok = False
        movements_by_day.setdefault(c_d, []).append({
            "kind": "cancellation",
            "ts": c_at_iso or None,
            "delta": int(c_item["restored_points"]),
            "before": int(c_item["balance_before"]),
            "after": int(c_item["balance_after"]),
            "orig_id": c_orig_id,
        })

    expirations_raw = ledger.get("expirations", [])
    if isinstance(expirations_raw, list):
        for exp_item in expirations_raw:
            if type(exp_item) is not dict:
                timeline_ok = False
                continue
            try:
                e_d = _parse_date(exp_item.get("expired_on"))
            except (TypeError, ValueError):
                timeline_ok = False
                continue
            if cutoff is not None and e_d > cutoff:
                continue
            if e_d < rd_date:
                continue
            e_pts = exp_item.get("expired_points")
            e_b = exp_item.get("balance_before")
            e_a = exp_item.get("balance_after")
            if (
                type(e_pts) is not int or e_pts <= 0
                or type(e_b) is not int or type(e_a) is not int
                or e_b - e_a != e_pts
                or exp_item.get("expiry_evidence_basis") != "exact_xiaomi_record"
            ):
                timeline_ok = False
                continue
            if e_d == rd_date and e_a == balance_before:
                continue
            expirations_after += e_pts
            movements_by_day.setdefault(e_d, []).append({
                "kind": "expiry", "ts": None, "delta": -e_pts, "before": e_b, "after": e_a, "orig_id": None,
            })
    elif expirations_raw is not None:
        timeline_ok = False

    adjustments_raw = ledger.get("balance_adjustments", [])
    if isinstance(adjustments_raw, list):
        for adj_item in adjustments_raw:
            if not isinstance(adj_item, dict):
                timeline_ok = False
                continue
            try:
                adj_d = _parse_date(adj_item.get("observed_on"))
            except (TypeError, ValueError):
                timeline_ok = False
                continue
            if cutoff is not None and adj_d > cutoff:
                continue
            if adj_d < rd_date:
                continue
            attr = str(adj_item.get("attribution") or "unknown")
            if attr in ("redemption", "cancellation_restoration", "expiry"):
                continue
            delta_pts = adj_item.get("delta_points")
            if type(delta_pts) is not int:
                timeline_ok = False
                continue
            if attr == "unknown":
                timeline_ok = False
                continue
            if adj_d == rd_date and delta_pts < 0:
                continue
            other_adjustments_after += delta_pts
            movements_by_day.setdefault(adj_d, []).append({
                "kind": "adjustment", "ts": None, "delta": delta_pts, "before": None, "after": None, "orig_id": None,
            })

    for o_idx, (o_d, _, o_item) in enumerate(valid_redemptions):
        if o_idx <= target_row_idx:
            continue
        if o_d < rd_date:
            continue
        o_pts = int(o_item["redeemed_points"])
        o_b = int(o_item["balance_before"])
        o_a = int(o_item["balance_after"])
        o_ts = str(o_item["redeemed_at"]) if o_item.get("redeemed_at") is not None else None
        movements_by_day.setdefault(o_d, []).append({
            "kind": "redemption",
            "ts": o_ts,
            "delta": -o_pts,
            "before": o_b,
            "after": o_a,
            "orig_id": str(o_item.get("transaction_id") or "").strip(),
        })

    # Replay wallet transitions day by day from balance_after through cutoff.
    running = balance_after
    for d in sorted(movements_by_day):
        pending = list(movements_by_day[d])
        while pending:
            ts_items = [m for m in pending if m["ts"] is not None]
            matched_idx: int | None = None
            if ts_items:
                earliest_ts = min(m["ts"] for m in ts_items)
                # Prefer timestamped earliest item when it matches running directly.
                for idx_m, m in enumerate(pending):
                    if m["ts"] == earliest_ts and (m["before"] is None or m["before"] == running):
                        matched_idx = idx_m
                        break
            if matched_idx is None:
                # Otherwise match an un-timestamped item whose before == running, or timestamped exact match.
                for idx_m, m in enumerate(pending):
                    if m["before"] is not None and m["before"] == running:
                        # Do not allow an untimestamped item to jump ahead of an earlier timestamped item on same day.
                        if m["ts"] is None or m["ts"] == min((x["ts"] for x in ts_items), default=m["ts"]):
                            matched_idx = idx_m
                            break
            if matched_idx is None:
                for idx_m, m in enumerate(pending):
                    if m["before"] is None:
                        matched_idx = idx_m
                        break
            if matched_idx is None:
                timeline_ok = False
                break
            chosen = pending.pop(matched_idx)
            running += int(chosen["delta"])
            day_limit = validate_wallet_limit_exception(ledger, as_of=d)["effective_wallet_limit"]
            if not 0 <= running <= day_limit:
                timeline_ok = False
                break
        if not timeline_ok:
            break

    # When ledger has cancellations, verify wallet snapshot matches replayed balance if no post-cutoff rows exist.
    has_any_cancellations = bool(ledger.get("cancellations"))
    if has_any_cancellations and timeline_ok:
        wallet_bal = account_state.get("last_known_points")
        has_future_activity = False
        if cutoff is not None:
            for item in ledger.get("cancellations", []) if isinstance(ledger.get("cancellations"), list) else []:
                if isinstance(item, dict) and item.get("cancelled_on"):
                    try:
                        if _parse_date(item.get("cancelled_on")) > cutoff:
                            has_future_activity = True
                    except ValueError:
                        pass
            for _, ev_item in validated_events:
                if _parse_date(ev_item["credited_on"]) > cutoff:
                    has_future_activity = True
            for r_item in ledger.get("redemptions", []):
                val_r = _validate_stored_redemption_entry(r_item, ledger_or_account=ledger)
                if val_r is not None and val_r[0] > cutoff:
                    has_future_activity = True
        if not has_future_activity and type(wallet_bal) is int and wallet_bal != running:
            timeline_ok = False

    if not timeline_ok:
        effective_out = None
        expected_out = None
    else:
        effective_out = effective_post_bal
        expected_out = running if same_day_ordering_verified else None

    return {
        "cancelled_points": cancelled_for_tx,
        "net_redeemed_points": net_redeemed,
        "effective_post_redemption_balance": effective_out,
        "subsequent_cycle_credits": credits_after if same_day_ordering_verified else None,
        "subsequent_other_adjustments": other_adjustments_after,
        "subsequent_expirations": expirations_after,
        "same_day_ordering_verified": same_day_ordering_verified,
        "same_day_ordering_status": same_day_ordering_status,
        "cancellation_integrity_verified": cancel_integrity_ok,
        "cancellation_timeline_verified": bool(timeline_ok and same_day_ordering_verified),
        "expected_current_balance": expected_out,
    }


def latest_redemption_summary(
    account_state: dict[str, Any], *, today: str | date | None = None
) -> dict[str, Any] | None:
    """Return the latest valid recorded redemption and chronological post-redemption balance."""
    ledger = account_state.get(LEDGER_KEY)
    if not isinstance(ledger, dict):
        return None
    redemptions = ledger.get("redemptions")
    if not isinstance(redemptions, list) or not redemptions:
        return None
    cutoff = _parse_date(today) if today is not None else None

    all_redemptions_by_id: dict[str, tuple[date, dict[str, Any]]] = {}
    valid_redemptions: list[tuple[date, int, dict[str, Any]]] = []
    for idx, item in enumerate(redemptions):
        validated = _validate_stored_redemption_entry(item, ledger_or_account=ledger)
        if validated is None:
            return None
        redeemed_on, valid_item = validated
        tx_key = str(valid_item.get("transaction_id") or "").strip()
        if tx_key in all_redemptions_by_id:
            return None
        all_redemptions_by_id[tx_key] = (redeemed_on, valid_item)
        if cutoff is not None and redeemed_on > cutoff:
            continue
        valid_redemptions.append((redeemed_on, idx, valid_item))

    if not valid_redemptions:
        return None
    valid_redemptions.sort(key=lambda row: (row[0], str(row[2].get("redeemed_at") or ""), row[1]))

    per_redemption_rows: list[dict[str, Any]] = []
    latest_accounting: dict[str, Any] | None = None
    for row_idx, (r_date, _, item) in enumerate(valid_redemptions):
        acct = _chronological_redemption_accounting(
            account_state, ledger, valid_redemptions, all_redemptions_by_id, row_idx, cutoff=cutoff
        )
        per_redemption_rows.append({
            "transaction_id": item.get("transaction_id"),
            "redeemed_on": r_date.isoformat(),
            "redeemed_at": item.get("redeemed_at"),
            "redeemed_points": int(item["redeemed_points"]),
            "cancelled_points": acct["cancelled_points"],
            "net_redeemed_points": acct["net_redeemed_points"],
            "balance_before": int(item["balance_before"]),
            "balance_after": int(item["balance_after"]),
            "effective_post_redemption_balance": acct["effective_post_redemption_balance"],
            "subsequent_cycle_credits": acct["subsequent_cycle_credits"],
            "subsequent_other_adjustments": acct["subsequent_other_adjustments"],
            "subsequent_expirations": acct["subsequent_expirations"],
            "expected_current_balance": acct["expected_current_balance"],
            "cancellation_timeline_verified": acct["cancellation_timeline_verified"],
            "order_reference": item.get("order_reference"),
            "cycle_id": item.get("cycle_id"),
            "allocation_month": item.get("allocation_month"),
        })
        if row_idx == len(valid_redemptions) - 1:
            latest_accounting = acct

    latest_date, _, latest = valid_redemptions[-1]
    assert latest_accounting is not None
    balance_before = int(latest["balance_before"])
    balance_after = int(latest["balance_after"])
    cancelled_for_latest = int(latest_accounting["cancelled_points"])
    net_redeemed_latest = int(latest_accounting["net_redeemed_points"])

    return {
        "transaction_id": latest.get("transaction_id"),
        "redeemed_on": latest_date.isoformat(),
        "redeemed_points": int(latest["redeemed_points"]),
        "redemption_count": len(valid_redemptions),
        "verified_redemptions": per_redemption_rows,
        "cancelled_points": cancelled_for_latest,
        "net_redeemed_points": net_redeemed_latest,
        "balance_before": balance_before,
        "balance_after": balance_after,
        "effective_post_redemption_balance": latest_accounting["effective_post_redemption_balance"],
        "cancellation_integrity_verified": latest_accounting["cancellation_integrity_verified"],
        "cancellation_timeline_verified": latest_accounting["cancellation_timeline_verified"],
        "source": latest.get("source"),
        "order_reference": latest.get("order_reference"),
        "displayed_max_redeemable_points": latest.get("displayed_max_redeemable_points"),
        "checkout_evidence_reference": latest.get("checkout_evidence_reference"),
        "checkout_evidence_sha256": latest.get("checkout_evidence_sha256"),
        "eligible_items": copy.deepcopy(latest.get("eligible_items")),
        "eligible_total_value": latest.get("eligible_total_value"),
        "excluded_items": copy.deepcopy(latest.get("excluded_items")),
        "excluded_total_value": latest.get("excluded_total_value"),
        "redeemed_at": latest.get("redeemed_at"),
        "same_day_order": latest.get("same_day_order"),
        "same_day_ordering_verified": latest_accounting["same_day_ordering_verified"],
        "same_day_ordering_status": latest_accounting["same_day_ordering_status"],
        "verified_credits_after_redemption": latest_accounting["subsequent_cycle_credits"],
        "expected_balance_from_redemption": latest_accounting["expected_current_balance"],
    }


def _redemption_matches_decrease(
    redemption: dict[str, Any],
    *,
    observed_on: str | date,
    decrease_points: Any,
    from_points: Any = None,
    to_points: Any = None,
    require_wallet_endpoints: bool = True,
) -> bool:
    """Return True only when an observed balance decrease matches the redemption exactly."""
    if not isinstance(redemption, dict):
        return False
    try:
        obs_date = _parse_date(observed_on)
        redeemed_date = _parse_date(redemption.get("redeemed_on"))
    except (TypeError, ValueError):
        return False
    if obs_date < redeemed_date:
        return False
    redeemed_pts = redemption.get("redeemed_points")
    b_before = redemption.get("balance_before")
    b_after = redemption.get("balance_after")
    if (
        type(redeemed_pts) is not int
        or type(b_before) is not int
        or type(b_after) is not int
        or type(decrease_points) is not int
        or decrease_points <= 0
        or decrease_points != redeemed_pts
    ):
        return False
    if from_points is not None or to_points is not None:
        return (
            type(from_points) is int
            and type(to_points) is int
            and from_points == b_before
            and to_points == b_after
        )
    return not require_wallet_endpoints


def has_unattributed_decrease_without_redemption(
    account_state: dict[str, Any], *, today: str | date | None = None
) -> bool:
    """True when any negative adjustment or decrease lacks a matching verified redemption."""
    ledger = account_state.get(LEDGER_KEY)
    cutoff = _parse_date(today) if today is not None else None

    valid_redemptions: list[dict[str, Any]] = []
    valid_by_id: dict[str, dict[str, Any]] = {}
    if isinstance(ledger, dict):
        redemptions = ledger.get("redemptions")
        if redemptions is not None and not isinstance(redemptions, list):
            return True
        if isinstance(redemptions, list):
            for item in redemptions:
                validated = _validate_stored_redemption_entry(item, ledger_or_account=ledger)
                if validated is None:
                    return True
                rd_date, valid_item = validated
                if cutoff is not None and rd_date > cutoff:
                    continue
                valid_redemptions.append(valid_item)
                tx_id = valid_item.get("transaction_id")
                if isinstance(tx_id, str) and tx_id.strip():
                    valid_by_id[tx_id.strip()] = valid_item

    valid_expiries_by_id: dict[str, dict[str, Any]] = {}
    if isinstance(ledger, dict):
        expirations = ledger.get("expirations")
        if expirations is not None and not isinstance(expirations, list):
            return True
        if isinstance(expirations, list):
            for item in expirations:
                if type(item) is not dict:
                    return True
                try:
                    exp_date = _parse_date(item.get("expired_on"))
                except (TypeError, ValueError):
                    return True
                exp_pts = item.get("expired_points")
                b_before = item.get("balance_before")
                b_after = item.get("balance_after")
                exp_id = item.get("expiry_id")
                if (
                    type(exp_pts) is not int
                    or exp_pts <= 0
                    or type(b_before) is not int
                    or type(b_after) is not int
                    or b_before - b_after != exp_pts
                    or not 0 <= b_before <= validate_wallet_limit_exception(ledger, as_of=exp_date)["effective_wallet_limit"]
                    or b_after < 0
                    or item.get("expiry_evidence_basis") != "exact_xiaomi_record"
                ):
                    return True
                if cutoff is not None and exp_date > cutoff:
                    continue
                if isinstance(exp_id, str) and exp_id.strip():
                    valid_expiries_by_id[exp_id.strip()] = item

    # Each negative balance_adjustment must match one distinct recorded redemption or expiry.
    consumed_ids: set[int] = set()
    consumed_expiry_ids: set[int] = set()
    if isinstance(ledger, dict):
        adjustments = ledger.get("balance_adjustments", [])
        if not isinstance(adjustments, list):
            return True
        # First validate explicitly attributed items and reserve their transactions 1-to-1.
        for item in adjustments:
            if not isinstance(item, dict):
                return True
            delta = item.get("delta_points")
            if type(delta) is not int or delta >= 0:
                continue
            if cutoff is not None:
                try:
                    if _parse_date(item.get("observed_on")) > cutoff:
                        continue
                except (TypeError, ValueError):
                    return True
            if item.get("attribution") == "redemption":
                attr_id = item.get("attributed_redemption_id")
                target = valid_by_id.get(attr_id) if isinstance(attr_id, str) else None
                if (
                    target is None
                    or id(target) in consumed_ids
                    or not _redemption_matches_decrease(
                        target,
                        observed_on=item.get("observed_on"),
                        decrease_points=-delta,
                        require_wallet_endpoints=False,
                    )
                ):
                    return True
                consumed_ids.add(id(target))
            elif item.get("attribution") == "expiry":
                attr_exp_id = item.get("attributed_expiry_id")
                exp_target = valid_expiries_by_id.get(attr_exp_id) if isinstance(attr_exp_id, str) else None
                if (
                    exp_target is None
                    or id(exp_target) in consumed_expiry_ids
                    or exp_target.get("expired_points") != -delta
                ):
                    return True
                try:
                    if _parse_date(item.get("observed_on")) < _parse_date(exp_target.get("expired_on")):
                        return True
                except (TypeError, ValueError):
                    return True
                consumed_expiry_ids.add(id(exp_target))

        for item in adjustments:
            if not isinstance(item, dict):
                return True
            delta = item.get("delta_points")
            if type(delta) is not int or delta >= 0:
                continue
            try:
                obs_on = _parse_date(item.get("observed_on"))
            except (TypeError, ValueError):
                return True
            if cutoff is not None and obs_on > cutoff:
                continue
            if item.get("attribution") in ("redemption", "expiry"):
                continue
            match = next(
                (
                    r for r in valid_redemptions
                    if id(r) not in consumed_ids
                    and _redemption_matches_decrease(
                        r,
                        observed_on=obs_on,
                        decrease_points=-delta,
                        require_wallet_endpoints=False,
                    )
                ),
                None,
            )
            if match is None:
                return True
            consumed_ids.add(id(match))

    last_decrease = account_state.get("last_balance_decrease")
    if isinstance(last_decrease, dict):
        try:
            decrease_points = int(last_decrease.get("decrease_points", 0))
            detected_raw = str(last_decrease.get("detected_at", ""))[:10]
            detected_on = _parse_date(detected_raw) if detected_raw else None
        except (TypeError, ValueError):
            return True
        if decrease_points > 0:
            if detected_on is None:
                return True
            if cutoff is None or detected_on <= cutoff:
                attr_id = last_decrease.get("attributed_redemption_id")
                attr_exp_id = last_decrease.get("attributed_expiry_id")
                if isinstance(attr_id, str) and attr_id in valid_by_id:
                    matched = _redemption_matches_decrease(
                        valid_by_id[attr_id],
                        observed_on=detected_on,
                        decrease_points=decrease_points,
                        from_points=last_decrease.get("from_points"),
                        to_points=last_decrease.get("to_points"),
                        require_wallet_endpoints=True,
                    )
                    if not matched:
                        return True
                elif isinstance(attr_exp_id, str) and attr_exp_id in valid_expiries_by_id:
                    exp_row = valid_expiries_by_id[attr_exp_id]
                    try:
                        exp_date = _parse_date(exp_row.get("expired_on"))
                    except (TypeError, ValueError):
                        return True
                    if (
                        detected_on < exp_date
                        or exp_row.get("expired_points") != decrease_points
                        or last_decrease.get("from_points") != exp_row.get("balance_before")
                        or last_decrease.get("to_points") != exp_row.get("balance_after")
                    ):
                        return True
                else:
                    matched_any = any(
                        _redemption_matches_decrease(
                            r,
                            observed_on=detected_on,
                            decrease_points=decrease_points,
                            from_points=last_decrease.get("from_points"),
                            to_points=last_decrease.get("to_points"),
                            require_wallet_endpoints=True,
                        )
                        for r in valid_redemptions
                    )
                    if not matched_any:
                        return True

    return False


def verified_earning_rate_from_ledger(
    account_state: dict[str, Any],
    *,
    today: str | date,
    min_elapsed_days: int = 28,
    window_days: int = 35,
    min_date: date | None = None,
    max_date: date | None = None,
) -> float | None:
    """Compute net weekly earning pace strictly from verified Daily Fire credit events."""
    ledger = account_state.get(LEDGER_KEY)
    if not isinstance(ledger, dict):
        return None
    validated = _validated_events(ledger)
    if not validated:
        return None
    day = _parse_date(today)
    cutoff = day - timedelta(days=window_days)
    if min_date is not None and min_date > cutoff:
        cutoff = min_date
    upper = day if max_date is None else min(day, max_date)
    in_window = [
        (event_date, event)
        for event_date, event in validated
        if cutoff <= event_date <= upper
    ]
    if len(in_window) < 2:
        return None
    first_date = in_window[0][0]
    last_date = in_window[-1][0]
    elapsed_days = (last_date - first_date).days
    if elapsed_days < min_elapsed_days:
        return None
    net_gain = sum(
        int(event["points"])
        for event_date, event in in_window[1:]
        if event_date > first_date
    )
    if net_gain <= 0:
        return None
    return round(net_gain * 7.0 / elapsed_days, 1)


def classify_adjustments_for_pace_window(
    account_state: dict[str, Any],
    *,
    after_date: date,
    through_date: date,
) -> dict[str, Any]:
    """Inspect ledger provenance over (after_date, through_date] to isolate recurring vs one-off credits."""
    ledger = account_state.get(LEDGER_KEY)
    if not isinstance(ledger, dict):
        return {
            "has_ledger": False,
            "valid_ledger": True,
            "tracking_covers_window": False,
            "verified_daily_fire_events": 0,
            "non_recurring_credit_total": 0,
            "has_unexplained_positive": False,
            "has_unexplained_negative": False,
            "integrity_conflict": False,
        }

    tracking_covers_window = False
    try:
        started = _parse_date(ledger.get("tracking_started_on"))
        tracking_covers_window = started <= after_date
    except (TypeError, ValueError):
        pass

    validated = _validated_events(ledger)
    if validated is None:
        return {
            "has_ledger": True,
            "valid_ledger": False,
            "tracking_covers_window": tracking_covers_window,
            "verified_daily_fire_events": 0,
            "non_recurring_credit_total": 0,
            "has_unexplained_positive": False,
            "has_unexplained_negative": False,
            "integrity_conflict": True,
        }
    ev_count = sum(1 for ev_d, _ in validated if after_date <= ev_d <= through_date)

    adjustments = ledger.get("balance_adjustments", [])
    if not isinstance(adjustments, list):
        return {
            "has_ledger": True,
            "valid_ledger": False,
            "tracking_covers_window": tracking_covers_window,
            "verified_daily_fire_events": ev_count,
            "non_recurring_credit_total": 0,
            "has_unexplained_positive": False,
            "has_unexplained_negative": False,
            "integrity_conflict": True,
        }

    non_recurring = 0
    has_unexplained_positive = False
    has_unexplained_negative = False
    for item in adjustments:
        if type(item) is not dict:
            return {
                "has_ledger": True,
                "valid_ledger": False,
                "tracking_covers_window": tracking_covers_window,
                "verified_daily_fire_events": ev_count,
                "non_recurring_credit_total": 0,
                "has_unexplained_positive": False,
                "has_unexplained_negative": False,
                "integrity_conflict": True,
            }
        try:
            obs_on = _parse_date(item.get("observed_on"))
        except (TypeError, ValueError):
            return {
                "has_ledger": True,
                "valid_ledger": False,
                "tracking_covers_window": tracking_covers_window,
                "verified_daily_fire_events": ev_count,
                "non_recurring_credit_total": 0,
                "has_unexplained_positive": False,
                "has_unexplained_negative": False,
                "integrity_conflict": True,
            }
        delta = item.get("delta_points")
        if type(delta) is not int:
            return {
                "has_ledger": True,
                "valid_ledger": False,
                "tracking_covers_window": tracking_covers_window,
                "verified_daily_fire_events": ev_count,
                "non_recurring_credit_total": 0,
                "has_unexplained_positive": False,
                "has_unexplained_negative": False,
                "integrity_conflict": True,
            }
        if not (after_date < obs_on <= through_date) or delta == 0:
            continue
        attr = str(item.get("attribution") or "unknown").strip().lower()
        if delta > 0:
            if attr in ("daily_fire", "daily_fire_manual") and item.get("verified") is True and isinstance(item.get("source"), str) and item["source"].strip():
                continue
            if attr == "cancellation_restoration":
                non_recurring += delta
            elif (
                attr in VERIFIED_CREDIT_ATTRIBUTIONS
                and item.get("verified") is True
                and isinstance(item.get("source"), str)
                and item["source"].strip()
            ):
                non_recurring += delta
            else:
                has_unexplained_positive = True
        else:
            if attr not in ("redemption", "expiry"):
                has_unexplained_negative = True

    integrity_conflict = False
    owner_reconciled = ledger.get("point_lots_reconciled") is True
    years_map = ledger.get("calendar_years")
    if isinstance(years_map, dict):
        for yr in {after_date.year, through_date.year}:
            ys = years_map.get(str(yr))
            if not isinstance(ys, dict) or ys.get("baseline_verified") is not True or ys.get("reconciliation_required") is True:
                owner_reconciled = False
            if isinstance(ys, dict) and ys.get("reconciliation_required") is True:
                reasons = ys.get("reconciliation_reasons", [])
                if not isinstance(reasons, list) or any(
                    str(r) in _WEEKLY_CREDIT_INTEGRITY_REASONS for r in reasons
                ):
                    integrity_conflict = True
    else:
        owner_reconciled = False

    return {
        "has_ledger": True,
        "valid_ledger": True,
        "tracking_covers_window": tracking_covers_window,
        "owner_reconciled": owner_reconciled,
        "verified_daily_fire_events": ev_count,
        "non_recurring_credit_total": non_recurring,
        "has_unexplained_positive": has_unexplained_positive,
        "has_unexplained_negative": has_unexplained_negative,
        "integrity_conflict": integrity_conflict,
    }


def record_verified_credit_adjustment(
    account_state: dict[str, Any],
    *,
    observed_on: str | date,
    delta_points: int,
    attribution: str,
    source: str,
    reference_id: str | None = None,
    expires_on: str | date | None = None,
) -> dict[str, Any]:
    """Record a properly classified non-Daily-Fire verified Mi Points credit."""
    day = _parse_date(observed_on)
    if type(delta_points) is not int or delta_points <= 0:
        raise ValueError("Verified credit points must be a positive integer.")
    attr = str(attribution or "").strip().lower()
    if attr not in VERIFIED_CREDIT_ATTRIBUTIONS:
        raise ValueError("Unsupported verified credit attribution.")
    src = str(source or "").strip()
    if not src:
        raise ValueError("Verified credit source is required.")
    if expires_on is not None:
        exp_day = _parse_date(expires_on)
        if exp_day < day:
            raise ValueError("Credit expiry date cannot precede the credit observation date.")
        exp_is_est = False
    else:
        exp_day = _one_year_anniversary(day)
        exp_is_est = True
    ledger = ensure_account_ledger(account_state, day)
    adjustments = ledger.setdefault("balance_adjustments", [])
    if not isinstance(adjustments, list):
        raise ValueError("Balance-adjustment history is invalid.")
    ref = str(reference_id).strip() if reference_id is not None else None
    entry: dict[str, Any] = {
        "observed_on": day.isoformat(),
        "delta_points": int(delta_points),
        "reason": src[:160],
        "source": src[:240],
        "attribution": attr,
        "verified": True,
    }
    if ref:
        entry["reference_id"] = ref
        for existing in adjustments:
            if isinstance(existing, dict) and existing.get("reference_id") == ref:
                if existing == entry:
                    return {"recorded": False, "reason": "duplicate_credit", "entry": existing}
                raise ValueError("Conflicting verified credit adjustment for the same reference_id.")
    adjustments.append(entry)
    lot_id = f"credit_adj:{ref}" if ref else f"credit_adj:{day.isoformat()}:{attr}:{len(adjustments)}:{delta_points}"
    _append_forward_point_lot(
        ledger,
        lot_id=lot_id,
        credited_on=day,
        points=int(delta_points),
        expires_on=exp_day,
        expiry_date_is_estimate=exp_is_est,
        source=src,
    )
    return {"recorded": True, "entry": entry}


def verified_weekly_earned_points(
    account_state: dict[str, Any],
    *,
    start_date: str | date,
    end_date: str | date,
    today: str | date | None = None,
) -> int | None:
    """Return verified Mi Points earned during [start_date, min(end_date, today)], or None if unknown/unreconciled.

    Counts validated Daily Fire ledger events and properly classified verified
    credit adjustments within the planner-defined weekly period. Never counts
    wallet-balance differences, unverified bonuses, prior-week credits, or
    unattributed positive adjustments; returns None when weekly data is missing,
    incomplete, inconsistent, or unreconciled.
    """
    try:
        start = _parse_date(start_date)
        end = _parse_date(end_date)
        cutoff = _parse_date(today) if today is not None else end
    except (TypeError, ValueError):
        return None
    if end < start or cutoff < start:
        return None
    effective_end = min(end, cutoff)

    ledger = account_state.get(LEDGER_KEY)
    if not isinstance(ledger, dict):
        return None
    try:
        tracking_started = _parse_date(ledger.get("tracking_started_on"))
    except (TypeError, ValueError):
        return None
    if tracking_started > start:
        return None

    validated_events = _validated_events(ledger)
    if validated_events is None:
        return None

    if ledger.get("uncredited_checkins") is not None and not isinstance(
        ledger.get("uncredited_checkins"), list
    ):
        return None

    adjustments = ledger.get("balance_adjustments", [])
    if not isinstance(adjustments, list):
        return None

    earned = 0
    for event_date, event in validated_events:
        if start <= event_date <= effective_end:
            earned += int(event["points"])

    has_unknown_positive_adj = False
    for item in adjustments:
        if type(item) is not dict:
            return None
        try:
            obs_on = _parse_date(item.get("observed_on"))
        except (TypeError, ValueError):
            return None
        delta = item.get("delta_points")
        if type(delta) is not int:
            return None
        if not (start <= obs_on <= effective_end):
            if delta > 0 and str(item.get("attribution") or "unknown").strip().lower() == "unknown":
                has_unknown_positive_adj = True
            continue
        if delta <= 0:
            continue
        attr = str(item.get("attribution") or "unknown").strip().lower()
        if attr == "cancellation_restoration":
            continue
        src = item.get("source")
        if (
            attr in VERIFIED_CREDIT_ATTRIBUTIONS
            and item.get("verified") is True
            and isinstance(src, str)
            and src.strip()
        ):
            earned += delta
        else:
            # Unverified bonus or unexplained positive wallet movement in this weekly cycle.
            return None

    years_map = ledger.get("calendar_years")
    if not isinstance(years_map, dict):
        return None
    for yr in {start.year, effective_end.year}:
        year_state = years_map.get(str(yr))
        if not isinstance(year_state, dict):
            continue
        if year_state.get("reconciliation_required") is True:
            reasons = year_state.get("reconciliation_reasons", [])
            if not isinstance(reasons, list):
                return None
            if any(str(r) in _WEEKLY_CREDIT_INTEGRITY_REASONS for r in reasons):
                return None
            if (
                "unattributed_positive_balance_movement" in reasons
                and not has_unknown_positive_adj
            ):
                # Reconcile reason says an unattributed positive adjustment happened in
                # this year without any dated adjustment excluding the current week.
                return None

    return earned
