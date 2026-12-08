"""Practical operational reasoning layer for Xiaomi nine-account check-ins.

Combines the deterministic Layer 1 monthly rotation schedule and Layer 2
per-account weekly pace controller with explicit fail-closed safety checks:

    OBSERVE -> UNDERSTAND -> VALIDATE -> CALCULATE -> DECIDE ->
    CHECK_SAFETY -> ACT -> VERIFY -> REPLAN
"""
from __future__ import annotations

import calendar as std_calendar
from datetime import date
from typing import Any

PIPELINE_STAGES = (
    "OBSERVE",
    "UNDERSTAND",
    "VALIDATE",
    "CALCULATE",
    "DECIDE",
    "CHECK_SAFETY",
    "ACT",
    "VERIFY",
    "REPLAN",
)


def classify_wallet_delta(
    expected_balance: int | None,
    observed_balance: int | None,
    *,
    has_signed_today: bool | None = None,
) -> dict[str, Any]:
    """Apply common-sense interpretation to a live balance movement vs saved snapshot."""
    if observed_balance is None or type(observed_balance) is not int or observed_balance < 0:
        return {
            "status": "LIVE_BALANCE_MISSING_OR_INVALID",
            "delta": None,
            "likely_manual_claim": False,
            "proof_of_daily_claim": False,
            "hold_unclaimed_action": True,
            "summary": "Live wallet balance is unavailable; fail closed.",
        }
    if expected_balance is None or type(expected_balance) is not int or expected_balance < 0:
        return {
            "status": "BASELINE_BALANCE_MISSING_OR_INVALID",
            "delta": None,
            "likely_manual_claim": False,
            "proof_of_daily_claim": False,
            "hold_unclaimed_action": True,
            "summary": "Saved balance snapshot is unavailable; fail closed.",
        }
    delta = observed_balance - expected_balance
    if delta == 0:
        return {
            "status": "UNCHANGED",
            "delta": 0,
            "likely_manual_claim": False,
            "proof_of_daily_claim": bool(has_signed_today),
            "hold_unclaimed_action": False,
            "summary": "Wallet matches saved snapshot; continue through live & weekly checks.",
        }
    if delta == 10:
        return {
            "status": "EXACT_PLUS_10_HINT",
            "delta": 10,
            "likely_manual_claim": True,
            "proof_of_daily_claim": False,
            "hold_unclaimed_action": False,
            "summary": (
                "Wallet increased by +10; likely manual Daily Claim (not proof). "
                "Verify live Xiaomi status before acting."
            ),
        }
    if delta > 0:
        return {
            "status": "NON_10_POSITIVE_INCREASE",
            "delta": delta,
            "likely_manual_claim": False,
            "proof_of_daily_claim": False,
            "hold_unclaimed_action": False,
            "summary": (
                f"Wallet increased by +{delta}; possible purchase/promo credit, not proof of a Daily Claim. "
                "Defer to live claim status and normal weekly pacing."
            ),
        }
    return {
        "status": "UNEXPECTED_DECREASE",
        "delta": delta,
        "likely_manual_claim": False,
        "proof_of_daily_claim": False,
        "hold_unclaimed_action": True,
        "summary": (
            f"Wallet decreased by {delta} ({expected_balance} -> {observed_balance}); "
            "hold any unclaimed click until reconciled."
        ),
    }


def assess_account_situation(
    *,
    account_id: int,
    label: str,
    account_state: dict[str, Any],
    today: date,
    configured: bool,
    enabled: bool,
    needs_reauth: bool,
    session_degraded: bool,
    session_verified: bool,
    probation_complete: bool,
    saved_expected_balance: int | None = None,
    persisted_observed_balance: int | None = None,
    persisted_balance_observed_on: date | None = None,
    fresh_child_observed_balance: int | None = None,
    fresh_child_observed_on: date | None = None,
    fresh_child_after_balance: int | None = None,
    child_run_completed: bool = False,
    redemption_summary: dict[str, Any] | None = None,
    annual_budget: dict[str, Any],
    readiness: dict[str, Any],
) -> dict[str, Any]:
    """Stages 1-3: OBSERVE -> UNDERSTAND -> VALIDATE facts vs missing evidence."""
    observed_on = account_state.get("xiaomi_streak_observed_at")
    observed_streak_date = str(observed_on)[:10] if observed_on else None
    today_key = today.isoformat()
    has_signed_today = (
        account_state.get("xiaomi_has_signed_today")
        if observed_streak_date == today_key
        else None
    )

    if fresh_child_observed_on == today and fresh_child_observed_balance is not None:
        balance_provenance = "fresh_child_browser_observation"
        balance_fresh = True
        delta_info = classify_wallet_delta(
            saved_expected_balance,
            fresh_child_observed_balance,
            has_signed_today=has_signed_today if isinstance(has_signed_today, bool) else None,
        )
    elif child_run_completed:
        balance_provenance = "fresh_child_observation_missing"
        balance_fresh = False
        delta_info = classify_wallet_delta(
            saved_expected_balance,
            None,
            has_signed_today=has_signed_today if isinstance(has_signed_today, bool) else None,
        )
    else:
        balance_provenance = (
            "persisted_prior_snapshot" if persisted_observed_balance is not None else "unavailable"
        )
        balance_fresh = bool(
            persisted_balance_observed_on == today and persisted_observed_balance is not None
        )
        baseline_valid = (
            type(saved_expected_balance) is int and saved_expected_balance >= 0
        )
        delta_info = {
            "status": (
                "AWAITING_LIVE_CHILD_OBSERVATION"
                if baseline_valid
                else "BASELINE_BALANCE_MISSING_OR_INVALID"
            ),
            "delta": None,
            "likely_manual_claim": False,
            "proof_of_daily_claim": False,
            "hold_unclaimed_action": not baseline_valid,
            "summary": (
                "Pre-run saved baseline present; awaiting fresh child-browser observation (never comparing persisted balance to itself)."
                if baseline_valid
                else "Saved balance baseline is missing or invalid; fail closed."
            ),
        }

    verified_facts: list[str] = []
    unverified_or_missing: list[str] = []

    if not configured:
        unverified_or_missing.append("Session secret missing")
    elif not session_verified:
        unverified_or_missing.append("Fresh diagnostic session verification missing")
    else:
        verified_facts.append("Session verified")

    if needs_reauth:
        unverified_or_missing.append("Session requires manual login refresh")
    if session_degraded:
        unverified_or_missing.append("Session marked degraded after repeated failures")

    if balance_provenance == "fresh_child_browser_observation":
        verified_facts.append(
            f"Fresh child-browser live wallet {fresh_child_observed_balance} pts observed on {today_key}"
        )
    elif balance_provenance == "fresh_child_observation_missing":
        unverified_or_missing.append("Child browser run did not detect a live wallet balance")
    elif balance_fresh:
        verified_facts.append(f"Earlier persisted wallet {persisted_observed_balance} pts on {today_key}")
    else:
        unverified_or_missing.append("Fresh same-day live wallet balance not yet verified")

    if isinstance(has_signed_today, bool):
        verified_facts.append(
            f"Today's Xiaomi claim status verified: {'claimed' if has_signed_today else 'unclaimed'}"
        )
    else:
        unverified_or_missing.append("Today's live Xiaomi claim status requires check")

    if readiness.get("point_lots_reconciled"):
        verified_facts.append("Point lots reconciled")
    else:
        unverified_or_missing.append("Point lots unreconciled")

    if annual_budget.get("allowed"):
        verified_facts.append("Annual credit budget verified")
    else:
        unverified_or_missing.append(f"Annual ledger hold: {annual_budget.get('status')}")

    return {
        "account_id": account_id,
        "label": label,
        "configured": configured,
        "enabled": enabled,
        "previous_result": account_state.get("last_result"),
        "previous_run_utc": account_state.get("last_run_utc"),
        "claimed_today_confirmed": has_signed_today is True,
        "xiaomi_has_signed_today": has_signed_today,
        "xiaomi_streak_days": (
            account_state.get("xiaomi_streak_days")
            if type(account_state.get("xiaomi_streak_days")) is int
            else None
        ),
        "xiaomi_streak_source": account_state.get("xiaomi_streak_source"),
        "saved_expected_balance": saved_expected_balance,
        "persisted_observed_balance": persisted_observed_balance,
        "fresh_child_observed_balance": fresh_child_observed_balance,
        "fresh_child_after_balance": fresh_child_after_balance,
        "balance_observation_provenance": balance_provenance,
        "observed_balance": (
            fresh_child_observed_balance
            if balance_provenance == "fresh_child_browser_observation"
            else None if child_run_completed else persisted_observed_balance
        ),
        "balance_fresh": balance_fresh,
        "wallet_delta_assessment": delta_info,
        "probation_complete": probation_complete,
        "redemption_present": redemption_summary is not None,
        "readiness_blockers": list(readiness.get("blockers") or []),
        "verified_facts": verified_facts,
        "unverified_or_missing": unverified_or_missing,
    }


def calculate_account_outlook(
    *,
    today: date,
    target_points: int,
    account_state: dict[str, Any],
    weekly_pace: dict[str, Any],
    readiness: dict[str, Any],
    target_claims_per_week: int | None,
    scheduled_claim: bool,
    decision_reason: str,
    required_credit_points: int | None,
) -> dict[str, Any]:
    """Stage 4: CALCULATE needs, pace targets, expiry, and fixed-rotation horizon."""
    raw_balance = account_state.get("last_known_points")
    has_now = raw_balance if type(raw_balance) is int and raw_balance >= 0 else 0
    exp_proj = readiness.get("expiry_projection") or {}
    raw_projected_valid = readiness.get("projected_valid_balance")
    if raw_projected_valid is not None and type(raw_projected_valid) is not bool:
        try:
            projected_valid = max(0, int(raw_projected_valid))
        except (TypeError, ValueError):
            projected_valid = has_now
    else:
        projected_valid = has_now
    needs_points = max(0, int(target_points) - projected_valid)

    today_key = today.isoformat()
    planned_dates = weekly_pace.get("planned_claim_dates") if isinstance(weekly_pace, dict) else []
    remaining_claim_dates = (
        [str(d) for d in planned_dates if str(d) >= today_key]
        if isinstance(planned_dates, list)
        else []
    )
    cadence = (
        target_claims_per_week
        if type(target_claims_per_week) is int
        else (
            weekly_pace.get("target_claims_per_week")
            if isinstance(weekly_pace, dict)
            else None
        )
    )

    observed_streak = account_state.get("xiaomi_streak_days")
    seventh_day_at_risk = bool(
        (type(observed_streak) is int and observed_streak == 6)
        or (
            type(observed_streak) is int
            and observed_streak == 5
            and scheduled_claim
            and (cadence is None or cadence < 7)
        )
    )

    expiring_before = int(exp_proj.get("points_expired_before_window") or 0)
    expiring_during = int(exp_proj.get("points_expiring_during_window") or 0)
    headroom_below_5000 = max(0, 5000 - has_now)
    planned_award = int(required_credit_points) if required_credit_points is not None else 10
    credit_may_lapse = has_now + planned_award > 5000

    window_end_raw = str((weekly_pace or {}).get("window_end") or "")
    year_boundary_crossed = False
    if len(window_end_raw) >= 4:
        try:
            year_boundary_crossed = int(window_end_raw[:4]) > today.year
        except ValueError:
            year_boundary_crossed = False
    _, month_length = std_calendar.monthrange(today.year, today.month)

    pace_status = str((weekly_pace or {}).get("status") or "UNMEASURED")
    return {
        "has_now_points": has_now,
        "projected_valid_points": projected_valid,
        "needs_points": needs_points,
        "measured_weekly_rate": (weekly_pace or {}).get("observed_weekly_rate_points"),
        "required_weekly_rate_to_aim": (weekly_pace or {}).get("required_weekly_rate_to_aim"),
        "required_weekly_rate_to_deadline": (weekly_pace or {}).get("required_weekly_rate_to_deadline"),
        "pace_status": pace_status,
        "target_claims_per_week": cadence,
        "remaining_weekly_claim_dates": remaining_claim_dates,
        "seventh_day_bonus_at_risk": seventh_day_at_risk,
        "expiry_risk_points": expiring_before + expiring_during,
        "wallet_headroom_below_5000": headroom_below_5000,
        "wallet_credit_may_lapse": credit_may_lapse,
        "calendar_context": {
            "today": today_key,
            "current_month_days": month_length,
            "window_end": window_end_raw or None,
            "responsibility_month": (weekly_pace or {}).get("responsibility_month"),
            "responsibility_role": (weekly_pace or {}).get("responsibility_role"),
            "year_boundary_crossed": year_boundary_crossed,
        },
        "decision_reason": decision_reason,
    }


def evaluate_pre_action_safety(
    *,
    manager_mode: str,
    release_gate_open: bool,
    configured: bool,
    enabled: bool,
    needs_reauth: bool,
    session_degraded: bool,
    session_verified: bool,
    probation_complete: bool,
    scheduled_claim: bool,
    decision_reason: str,
    target_claims_per_week: int | None = None,
    weekly_tier: int | None = None,
    streak_days: int | None,
    has_signed_today: bool | None,
    live_status_required: bool,
    annual_budget_allowed: bool,
    balance_fresh: bool = True,
    expected_baseline_balance: int | None = None,
    unreconciled_drop: bool = False,
    wallet_delta_status: dict[str, Any],
    child_will_enforce_selector_and_balance: bool = True,
) -> dict[str, Any]:
    """Stage 7: CHECK_SAFETY — verify all 9 mandatory preconditions before clicking."""
    wallet_reliable = (
        not (bool(wallet_delta_status.get("hold_unclaimed_action")) and has_signed_today is not True)
        if balance_fresh
        else (
            type(expected_baseline_balance) is int
            and expected_baseline_balance >= 0
            and not unreconciled_drop
        )
    )
    seventh_day_override = decision_reason == "PROTECT_SEVENTH_DAY_BONUS"
    full_daily_cadence = (
        target_claims_per_week == 7
        if target_claims_per_week is not None
        else weekly_tier == 170
    )
    checks = {
        "1_authorized_and_healthy_session": (
            manager_mode == "claim"
            and release_gate_open
            and configured
            and enabled
            and not needs_reauth
            and not session_degraded
            and session_verified
            and probation_complete
        ),
        "2_live_claim_status_verifiable_policy": (
            (not live_status_required) or isinstance(has_signed_today, bool)
        ),
        "3_weekly_plan_permits": bool(scheduled_claim) or seventh_day_override,
        "4_streak_and_seventh_day_safe": not (
            decision_reason == "BREAK_STREAK_BEFORE_UNPLANNED_SEVENTH_DAY_BONUS"
            or (
                streak_days == 5
                and not full_daily_cadence
                and decision_reason != "SIXTH_DAY_CLAIM_COMMIT_TO_SEVENTH_DAY"
            )
            or (
                streak_days == 6
                and not seventh_day_override
                and not full_daily_cadence
            )
        ),
        "5_monthly_and_annual_constraints_evaluated": isinstance(annual_budget_allowed, bool),
        "6_wallet_information_reliable": wallet_reliable,
        "7_no_duplicate_action_possible": has_signed_today is not True,
        "8_unique_target_button_enforced_in_child": bool(child_will_enforce_selector_and_balance),
        "9_pre_click_wallet_stability_enforced_in_child": bool(child_will_enforce_selector_and_balance),
    }
    blocking = [name for name, ok in checks.items() if not ok]
    return {
        "all_passed": len(blocking) == 0,
        "checks": checks,
        "blocking_gates": blocking,
        "action": "ALLOW_CLAIM" if not blocking else "NO_CLICK",
    }


def verify_post_action_outcome(
    *,
    account_id: int,
    label: str,
    planned_action: str,
    decision_reason: str,
    record: dict[str, Any],
    safety_checklist: dict[str, Any],
    replan_scheduled: bool,
) -> dict[str, Any]:
    """Stages 9-10: VERIFY -> REPLAN audit entry after acting."""
    before_pts = record.get("before_points")
    after_pts = record.get("after_points")
    expected_credit = record.get("expected_daily_fire_credit_points")
    actual_delta: int | None = None
    try:
        if before_pts is not None and after_pts is not None:
            actual_delta = int(after_pts) - int(before_pts)
    except (TypeError, ValueError):
        actual_delta = None

    return {
        "account_id": account_id,
        "label": label,
        "planned_action": planned_action,
        "decision_reason": decision_reason,
        "pre_action_safety_passed": bool(safety_checklist.get("all_passed")),
        "blocking_gates": list(safety_checklist.get("blocking_gates") or []),
        "executed_mode": record.get("mode"),
        "result": record.get("result"),
        "before_points": before_pts,
        "after_points": after_pts,
        "expected_daily_credit": expected_credit,
        "observed_run_delta": actual_delta,
        "xiaomi_has_signed_today": record.get("xiaomi_has_signed_today"),
        "xiaomi_streak_days": record.get("xiaomi_streak_days"),
        "xiaomi_streak_source": record.get("xiaomi_streak_source"),
        "replan_scheduled": bool(replan_scheduled),
    }


def format_concise_reasoning_highlights(cycle: dict[str, Any]) -> list[str]:
    """Return brief human-readable rotation & pace summary lines for reporting."""
    lines: list[str] = []
    rotation_summary = str(cycle.get("fixed_rotation_summary") or "").strip()
    if rotation_summary:
        lines.append(f"Fixed rotation: {rotation_summary}")
    review_summary = str(cycle.get("weekly_pace_summary") or "").strip()
    if review_summary:
        lines.append(f"Weekly pace cycle: {review_summary}")
    return lines


def format_reasoning_report(cycle: dict[str, Any]) -> str:
    """Render full structured audit report for logs and artifacts."""
    lines = [
        f"# Xiaomi Nine-Account Practical Reasoning Report ({cycle.get('date')})",
        "",
        f"Pipeline: {' -> '.join(PIPELINE_STAGES)}",
        f"Mode: {cycle.get('mode')} | Release Authorized: {cycle.get('release_gate_open')}",
        "",
        "## Fixed Monthly Rotation & Weekly Pace Cycle",
        f"- Fixed Rotation: {cycle.get('fixed_rotation_summary')}",
        f"- Weekly Pace Cycle: {cycle.get('weekly_pace_summary')}",
    ]

    lines.extend(["", "## Per-Account Situation, Calculation, Safety & Verification"])
    for acct in cycle.get("accounts") or []:
        pre_sit = acct.get("pre_action_situation") or acct.get("situation") or {}
        pre_calc = acct.get("pre_action_calculation") or acct.get("calculation") or {}
        post_sit = acct.get("post_action_situation") or acct.get("situation") or {}
        post_calc = acct.get("post_action_calculation") or acct.get("calculation") or {}
        safety = acct.get("pre_action_safety") or {}
        ver = acct.get("post_action_verification") or {}
        lines.append(
            f"### {acct.get('label')} (A{acct.get('account_id')})"
        )
        lines.append(
            f"- Pre-Action Observe/Validate: provenance={pre_sit.get('balance_observation_provenance')}, "
            f"verified={pre_sit.get('verified_facts')}; missing={pre_sit.get('unverified_or_missing')}"
        )
        lines.append(
            f"- Pre-Action Calculate: has={pre_calc.get('has_now_points')}, needs={pre_calc.get('needs_points')}, "
            f"pace_status={pre_calc.get('pace_status')}, cadence={pre_calc.get('target_claims_per_week')}d/wk, "
            f"expiry_risk={pre_calc.get('expiry_risk_points')}"
        )
        lines.append(
            f"- Safety Checklist ({'PASS' if safety.get('all_passed') else 'HOLD'}): "
            f"action={safety.get('action')}, blocking={safety.get('blocking_gates')}"
        )
        lines.append(
            f"- Post-Action Verified Situation: provenance={post_sit.get('balance_observation_provenance')}, "
            f"child_observed={post_sit.get('fresh_child_observed_balance')}, delta={((post_sit.get('wallet_delta_assessment') or {}).get('status'))}"
        )
        lines.append(
            f"- Post-Action Recalculated Outlook: has={post_calc.get('has_now_points')}, needs={post_calc.get('needs_points')}, "
            f"pace_status={post_calc.get('pace_status')}, cadence={post_calc.get('target_claims_per_week')}d/wk"
        )
        if ver:
            lines.append(
                f"- Verify & Replan: result={ver.get('result')}, before={ver.get('before_points')}, "
                f"after={ver.get('after_points')}, replan={ver.get('replan_scheduled')}"
            )
    return "\n".join(lines) + "\n"
