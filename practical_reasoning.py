"""Human-style practical reasoning layer for Xiaomi nine-account operations.

Implements an explicit ten-stage operational decision cycle without altering
existing discrete weekly-tier math, annual ledger accounting, or fail-closed gates:

    OBSERVE -> UNDERSTAND -> VALIDATE -> CALCULATE -> COMPARE ->
    DECIDE -> CHECK_SAFETY -> ACT -> VERIFY -> REPLAN
"""
from __future__ import annotations

import calendar as std_calendar
from datetime import date
from typing import Any, Sequence

PIPELINE_STAGES = (
    "OBSERVE",
    "UNDERSTAND",
    "VALIDATE",
    "CALCULATE",
    "COMPARE",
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


def _candidate_sort_key(account_id: int, assessment: dict[str, Any]) -> tuple[Any, ...]:
    exp_proj = assessment.get("expiry_projection") or {}
    expiry_loss = int(exp_proj.get("points_expired_before_window") or 0) + int(
        exp_proj.get("points_expiring_during_window") or 0
    )
    return (
        0 if assessment.get("has_verified_target_balance") else 1,
        str(assessment.get("certified_ready_date") or "9999-99-99"),
        expiry_loss,
        -(int(assessment.get("projected_valid_balance") or 0)),
        int(account_id),
    )


def _runner_up_reason(
    winner_id: int,
    winner: dict[str, Any],
    alt_id: int,
    alt: dict[str, Any],
    *,
    preserved_for_future_slot: bool,
) -> str:
    if preserved_for_future_slot:
        return (
            f"Saved A{alt_id} for a subsequent monthly slot while A{winner_id} filled this slot, "
            "maximizing total verified monthly slots covered without expiry loss."
        )
    if winner.get("has_verified_target_balance") and not alt.get("has_verified_target_balance"):
        return f"A{winner_id} already holds verified >=5,000 points whereas A{alt_id} still needs credits."
    w_ready = str(winner.get("certified_ready_date") or "")
    a_ready = str(alt.get("certified_ready_date") or "")
    if w_ready and a_ready and w_ready != a_ready:
        return f"A{winner_id} reaches certified readiness earlier ({w_ready} vs {a_ready})."
    w_proj = int(winner.get("projected_valid_balance") or 0)
    a_proj = int(alt.get("projected_valid_balance") or 0)
    if w_proj != a_proj:
        return f"A{winner_id} projects higher valid points at window ({w_proj:,} vs {a_proj:,})."
    return f"Tied on verified readiness metrics; deterministic tie-break selected A{winner_id} over A{alt_id}."


def choose_best_monthly_fleet_plan(
    month_entries: Sequence[dict[str, Any]],
    *,
    beam_width: int = 24,
    branch_limit: int = 4,
) -> dict[str, Any]:
    """Compare multi-month fleet alternatives across all accounts without fixed priorities.

    Objective hierarchy (strictly mathematical, preserving business rules):
    1. Maximize total certified monthly slots filled across the horizon.
    2. Maximize contiguous certified slots from month 0 onward.
    3. Minimize cumulative expiry waste inside assigned windows.
    4. Prefer already-verified target readiness, earliest ready date, and highest
       valid projected balance (breaking ties deterministically by account_id).
    """
    if not month_entries:
        return {
            "chosen_assignments": [],
            "slot_comparisons": [],
            "fleet_plan_rationale": "No monthly slots evaluated.",
            "alternatives_evaluated_count": 0,
        }

    # Each beam state: (used_set, assignment_tuple, expiry_loss_sum, tie_vector)
    beam: list[tuple[frozenset[int], tuple[int | None, ...], int, tuple[Any, ...]]] = [
        (frozenset(), (), 0, ())
    ]
    per_month_sorted: list[list[tuple[int, dict[str, Any]]]] = []

    for m_idx, entry in enumerate(month_entries):
        raw_candidates: dict[int, dict[str, Any]] = entry.get("candidates") or {}
        sorted_cands = sorted(
            raw_candidates.items(),
            key=lambda item: _candidate_sort_key(item[0], item[1]),
        )
        per_month_sorted.append(sorted_cands)

        # Include top candidates plus any candidate whose eligibility disappears in later months
        later_months = month_entries[m_idx + 1 :]
        scarce_ids: set[int] = set()
        for cid, _ in sorted_cands:
            future_count = sum(
                1 for later in later_months if cid in (later.get("candidates") or {})
            )
            if future_count < len(later_months):
                scarce_ids.add(cid)

        next_beam: list[tuple[frozenset[int], tuple[int | None, ...], int, tuple[Any, ...]]] = []
        for used, path, exp_sum, tie_vec in beam:
            available = [(cid, cass) for cid, cass in sorted_cands if cid not in used]
            if not available:
                next_beam.append((
                    used,
                    path + (None,),
                    exp_sum,
                    tie_vec + ((9, "9999-99-99", 0, 0, 999),),
                ))
                continue

            chosen_branch: list[tuple[int, dict[str, Any]]] = []
            seen_branch: set[int] = set()
            for cid, cass in available[:branch_limit]:
                chosen_branch.append((cid, cass))
                seen_branch.add(cid)
            for cid, cass in available:
                if cid in scarce_ids and cid not in seen_branch and len(chosen_branch) < branch_limit + 2:
                    chosen_branch.append((cid, cass))
                    seen_branch.add(cid)

            for cid, cass in chosen_branch:
                key = _candidate_sort_key(cid, cass)
                next_beam.append((
                    used | {cid},
                    path + (cid,),
                    exp_sum + int(key[2]),
                    tie_vec + (key,),
                ))

        def _beam_score(state_item: tuple[frozenset[int], tuple[int | None, ...], int, tuple[Any, ...]]) -> tuple[Any, ...]:
            _, path_seq, loss, t_vec = state_item
            filled = sum(1 for item in path_seq if item is not None)
            contiguous = 0
            for item in path_seq:
                if item is None:
                    break
                contiguous += 1
            return (-filled, -contiguous, loss, t_vec)

        next_beam.sort(key=_beam_score)
        # Keep unique prefixes (same assignment suffix order preserved) up to beam_width
        beam = next_beam[:beam_width]

    def _final_score(state_item: tuple[frozenset[int], tuple[int | None, ...], int, tuple[Any, ...]]) -> tuple[Any, ...]:
        _, path_seq, loss, t_vec = state_item
        filled = sum(1 for item in path_seq if item is not None)
        contiguous = 0
        for item in path_seq:
            if item is None:
                break
            contiguous += 1
        return (-filled, -contiguous, loss, t_vec)

    beam.sort(key=_final_score)
    best_used, best_path, best_loss, _ = beam[0]
    _ = best_used

    # Also build the naive greedy assignment baseline so we can explain explicitly
    # whenever global lookahead beats greedy single-month picking.
    greedy_used: set[int] = set()
    greedy_path: list[int | None] = []
    for sorted_cands in per_month_sorted:
        pick = next((cid for cid, _ in sorted_cands if cid not in greedy_used), None)
        if pick is not None:
            greedy_used.add(pick)
        greedy_path.append(pick)

    greedy_filled = sum(1 for cid in greedy_path if cid is not None)
    best_filled = sum(1 for cid in best_path if cid is not None)

    slot_comparisons: list[dict[str, Any]] = []
    rationale_notes: list[str] = []
    for m_idx, (entry, sorted_cands, winner_id) in enumerate(
        zip(month_entries, per_month_sorted, best_path)
    ):
        month_key = str(entry.get("month", ""))
        used_before = {aid for aid in best_path[:m_idx] if aid is not None}
        remaining_cands = [(cid, cass) for cid, cass in sorted_cands if cid not in used_before]
        if winner_id is None:
            slot_comparisons.append({
                "month": month_key,
                "chosen_account_id": None,
                "alternatives": [],
                "reason": "No unused account satisfies all readiness, ledger, session, and expiry rules.",
            })
            continue

        winner_assessment = dict(entry["candidates"][winner_id])
        greedy_choice = greedy_path[m_idx]
        rerouted_to_preserve_slots = (
            best_filled > greedy_filled
            and greedy_choice is not None
            and greedy_choice != winner_id
        )
        alt_summaries: list[dict[str, Any]] = []
        for alt_id, alt_ass in remaining_cands[:3]:
            alt_summaries.append({
                "account_id": alt_id,
                "label": f"A{alt_id}",
                "certified_ready_date": alt_ass.get("certified_ready_date"),
                "projected_valid_balance": alt_ass.get("projected_valid_balance"),
                "points_needed": max(
                    0,
                    int(entry.get("target_points", 5000))
                    - int(alt_ass.get("projected_valid_balance") or 0),
                ),
                "has_verified_target_balance": bool(alt_ass.get("has_verified_target_balance")),
                "selected": alt_id == winner_id,
                "comparison_note": (
                    "Selected winner"
                    if alt_id == winner_id
                    else _runner_up_reason(
                        winner_id,
                        winner_assessment,
                        alt_id,
                        alt_ass,
                        preserved_for_future_slot=rerouted_to_preserve_slots,
                    )
                ),
            })

        if rerouted_to_preserve_slots and greedy_choice is not None:
            slot_reason = (
                f"Lookahead selected A{winner_id} for {month_key} instead of greedy choice A{greedy_choice} "
                f"so {best_filled} slots fill across the horizon (vs {greedy_filled} greedy)."
            )
            rationale_notes.append(slot_reason)
        elif len(remaining_cands) > 1:
            runner_up_id, runner_up = remaining_cands[1]
            if runner_up_id == winner_id:
                runner_up_id, runner_up = remaining_cands[0]
            slot_reason = (
                f"For {month_key}, chose A{winner_id} over runner-up A{runner_up_id}: "
                + _runner_up_reason(
                    winner_id,
                    winner_assessment,
                    runner_up_id,
                    runner_up,
                    preserved_for_future_slot=False,
                )
            )
            if m_idx < 2:
                rationale_notes.append(slot_reason)
        else:
            slot_reason = (
                f"For {month_key}, A{winner_id} is the only currently eligible certified candidate "
                f"(ready {winner_assessment.get('certified_ready_date')})."
            )
            if m_idx < 2:
                rationale_notes.append(slot_reason)

        slot_comparisons.append({
            "month": month_key,
            "chosen_account_id": winner_id,
            "alternatives": alt_summaries,
            "reason": slot_reason,
        })

    fleet_rationale = (
        " | ".join(rationale_notes[:2])
        if rationale_notes
        else f"Evaluated {len(beam)} fleet schedule(s); filled {best_filled}/{len(month_entries)} slots (expiry risk {best_loss} pts)."
    )
    return {
        "chosen_assignments": list(best_path),
        "filled_slots": best_filled,
        "greedy_baseline_filled_slots": greedy_filled,
        "cumulative_expiry_loss_points": best_loss,
        "slot_comparisons": slot_comparisons,
        "fleet_plan_rationale": fleet_rationale,
        "alternatives_evaluated_count": len(beam),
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
    expected_previous_balance: int | None,
    observed_balance: int | None,
    balance_observed_on: date | None,
    redemption_summary: dict[str, Any] | None,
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
    balance_fresh = balance_observed_on == today and observed_balance is not None
    delta_info = classify_wallet_delta(
        expected_previous_balance,
        observed_balance if balance_fresh else None,
        has_signed_today=has_signed_today if isinstance(has_signed_today, bool) else None,
    )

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

    if balance_fresh:
        verified_facts.append(f"Wallet {observed_balance} pts observed on {today_key}")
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
        "observed_balance": observed_balance,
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
    adaptive_plan: dict[str, Any],
    readiness: dict[str, Any],
    weekly_tier: int | None,
    scheduled_claim: bool,
    decision_reason: str,
    required_credit_points: int | None,
) -> dict[str, Any]:
    """Stage 4: CALCULATE needs, capacity, commitments, expiry, and calendar horizon."""
    raw_balance = account_state.get("last_known_points")
    has_now = raw_balance if type(raw_balance) is int and raw_balance >= 0 else 0
    exp_proj = readiness.get("expiry_projection") or {}
    projected_valid = int(readiness.get("projected_valid_balance") or has_now)
    needs_points = max(0, int(target_points) - projected_valid)

    calendar = adaptive_plan.get("calendar") if isinstance(adaptive_plan.get("calendar"), dict) else {}
    segments = calendar.get("segments") if isinstance(calendar.get("segments"), list) else []
    active_segment = None
    today_key = today.isoformat()
    for seg in segments:
        if isinstance(seg, dict) and str(seg.get("start_date", "")) <= today_key <= str(seg.get("end_date", "")):
            active_segment = seg
            break
    remaining_claim_dates = [
        str(d) for d in (active_segment.get("planned_claim_dates") or []) if str(d) >= today_key
    ] if active_segment else []

    observed_streak = account_state.get("xiaomi_streak_days")
    seventh_day_at_risk = bool(
        (type(observed_streak) is int and observed_streak == 6)
        or (
            type(observed_streak) is int
            and observed_streak == 5
            and scheduled_claim
            and (weekly_tier is None or weekly_tier < 170)
        )
    )

    expiring_before = int(exp_proj.get("points_expired_before_window") or 0)
    expiring_during = int(exp_proj.get("points_expiring_during_window") or 0)
    headroom_below_5000 = max(0, 5000 - has_now)
    planned_award = int(required_credit_points or 10)
    credit_may_lapse = has_now + planned_award > 5000

    window_end_raw = str(adaptive_plan.get("window_end") or "")
    year_boundary_crossed = False
    if len(window_end_raw) >= 4:
        try:
            year_boundary_crossed = int(window_end_raw[:4]) > today.year
        except ValueError:
            year_boundary_crossed = False
    _, month_length = std_calendar.monthrange(today.year, today.month)

    window_feasible = bool(adaptive_plan.get("window_feasible", False))
    shortfall = int(adaptive_plan.get("window_shortfall_points", 0))
    best_alt = adaptive_plan.get("best_achievable_alternative")
    pacing_comparison = adaptive_plan.get("pacing_comparison")

    return {
        "has_now_points": has_now,
        "projected_valid_points": projected_valid,
        "needs_points": needs_points,
        "can_realistically_earn_in_plan": int(adaptive_plan.get("planned_points", 0)),
        "measured_weekly_rate": readiness.get("observed_weekly_rate_points"),
        "active_segment_tier": active_segment.get("tier") if active_segment else weekly_tier,
        "remaining_weekly_claim_dates": remaining_claim_dates,
        "seventh_day_bonus_at_risk": seventh_day_at_risk,
        "expiry_risk_points": expiring_before + expiring_during,
        "wallet_headroom_below_5000": headroom_below_5000,
        "wallet_credit_may_lapse": credit_may_lapse,
        "calendar_context": {
            "today": today_key,
            "current_month_days": month_length,
            "window_end": window_end_raw or None,
            "year_boundary_crossed": year_boundary_crossed,
        },
        "aim_day_feasible": bool(adaptive_plan.get("aim_day_feasible", False)),
        "window_feasible": window_feasible,
        "deadline_impossible": not window_feasible,
        "window_shortfall_points": shortfall,
        "best_achievable_alternative": best_alt,
        "pacing_comparison": pacing_comparison,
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
    weekly_tier: int | None,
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
            not live_status_required or has_signed_today is not None or decision_reason != "UNKNOWN"
        ),
        "3_weekly_plan_permits": bool(scheduled_claim),
        "4_streak_and_seventh_day_safe": not (
            decision_reason == "BREAK_STREAK_BEFORE_UNPLANNED_SEVENTH_DAY_BONUS"
            or (streak_days == 5 and (weekly_tier is None or weekly_tier < 170) and decision_reason != "SIXTH_DAY_CLAIM_COMMIT_TO_SEVENTH_DAY")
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
    """Return brief human-readable rationale and impossibility alerts for reporting."""
    lines: list[str] = []
    fleet_rationale = str(cycle.get("fleet_plan_rationale") or "").strip()
    if fleet_rationale:
        lines.append(f"Plan choice: {fleet_rationale}")
    impossible = cycle.get("impossible_deadlines") or []
    for item in impossible[:3]:
        if not isinstance(item, dict):
            continue
        label = item.get("label") or f"A{item.get('account_id')}"
        alt = item.get("best_achievable_alternative") or {}
        shortfall = alt.get("shortfall_points", item.get("shortfall_points"))
        earliest = alt.get("earliest_achievable_date")
        viable_month = alt.get("earliest_viable_window_month")
        if earliest:
            lines.append(
                f"Impossible deadline ({label}): short {shortfall} pts before {alt.get('window_end')}; "
                f"best alternative ready {earliest} (slot {viable_month})."
            )
        else:
            lines.append(
                f"Impossible deadline ({label}): short {shortfall} pts before {alt.get('window_end')}."
            )
    return lines


def format_reasoning_report(cycle: dict[str, Any]) -> str:
    """Render full structured ten-stage audit report for logs and artifacts."""
    lines = [
        f"# Xiaomi Nine-Account Practical Reasoning Report ({cycle.get('date')})",
        "",
        f"Pipeline: {' -> '.join(PIPELINE_STAGES)}",
        f"Mode: {cycle.get('mode')} | Release Authorized: {cycle.get('release_gate_open')}",
        "",
        "## Fleet Slot Comparison & Rationale",
        f"- Rationale: {cycle.get('fleet_plan_rationale')}",
    ]
    for slot in cycle.get("slot_comparisons") or []:
        month = slot.get("month")
        winner = slot.get("chosen_account_id")
        lines.append(f"- {month}: winner={'A' + str(winner) if winner else 'NOT_CERTIFIABLE'} — {slot.get('reason')}")
        for alt in slot.get("alternatives") or []:
            if not alt.get("selected"):
                lines.append(
                    f"  - Alternative {alt.get('label')}: ready={alt.get('certified_ready_date')}, "
                    f"valid={alt.get('projected_valid_balance')} ({alt.get('comparison_note')})"
                )

    lines.extend(["", "## Per-Account Situation, Calculation, Safety & Verification"])
    for acct in cycle.get("accounts") or []:
        sit = acct.get("situation") or {}
        calc = acct.get("calculation") or {}
        safety = acct.get("pre_action_safety") or {}
        ver = acct.get("post_action_verification") or {}
        lines.append(
            f"### {acct.get('label')} (A{acct.get('account_id')})"
        )
        lines.append(
            f"- Observe/Validate: verified={sit.get('verified_facts')}; missing={sit.get('unverified_or_missing')}"
        )
        lines.append(
            f"- Calculate: has={calc.get('has_now_points')}, needs={calc.get('needs_points')}, "
            f"tier={calc.get('active_segment_tier')}, day14_feasible={calc.get('window_feasible')}, "
            f"expiry_risk={calc.get('expiry_risk_points')}"
        )
        pacing_comp = calc.get("pacing_comparison") or {}
        if pacing_comp.get("rationale"):
            lines.append(f"- Pacing Comparison: {pacing_comp.get('rationale')}")
        lines.append(
            f"- Safety Checklist ({'PASS' if safety.get('all_passed') else 'HOLD'}): "
            f"action={safety.get('action')}, blocking={safety.get('blocking_gates')}"
        )
        if ver:
            lines.append(
                f"- Verify & Replan: result={ver.get('result')}, before={ver.get('before_points')}, "
                f"after={ver.get('after_points')}, replan={ver.get('replan_scheduled')}"
            )
    return "\n".join(lines) + "\n"
