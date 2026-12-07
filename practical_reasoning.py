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

PLAN_STATUSES = (
    "FEASIBLE",
    "PROVISIONAL",
    "NOT_CERTIFIABLE",
    "NOT_FEASIBLE",
    "FORECAST_UNAVAILABLE",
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


def _slot_quality_key(assessment: dict[str, Any]) -> tuple[int, int, str, int]:
    """Meaningful per-slot readiness metrics (certified first, verified target, ready date, valid points)."""
    return (
        0 if assessment.get("eligible_for_monthly_slot") else 1,
        0 if assessment.get("has_verified_target_balance") else 1,
        str(
            assessment.get("certified_ready_date")
            or assessment.get("immediate_ready_date")
            or "9999-99-99"
        ),
        -(int(assessment.get("projected_valid_balance") or 0)),
    )


def _slot_expiry_loss(assessment: dict[str, Any]) -> int:
    exp_proj = assessment.get("expiry_projection") or {}
    return int(exp_proj.get("points_expired_before_window") or 0) + int(
        exp_proj.get("points_expiring_during_window") or 0
    )


def _is_hard_eligible_candidate(
    ass: dict[str, Any],
    *,
    allow_immediate_unreconciled: bool = False,
) -> bool:
    """Enforce hard certification/eligibility constraints independently of DP scores."""
    if not isinstance(ass, dict):
        return False
    if (
        allow_immediate_unreconciled
        and ass.get("immediate_current_month_allocation_eligible") is True
        and ass.get("immediate_readiness_state") == "READY_NOW"
        and ass.get("has_verified_target_balance") is True
    ):
        return True
    if ass.get("eligible_for_monthly_slot") is False:
        return False
    if ass.get("provisional") is True or ass.get("certified") is False:
        return False
    if str(ass.get("readiness_status") or "") == "NOT_CERTIFIABLE":
        return False
    if str(ass.get("plan_status") or "") in {
        "PROVISIONAL",
        "NOT_FEASIBLE",
        "NOT_CERTIFIABLE",
        "FORECAST_UNAVAILABLE",
    }:
        return False
    if not ass.get("certified_ready_date"):
        return False
    return True


def _candidate_cycle_token(account_id: int, assessment: dict[str, Any]) -> str:
    """Return the unique verified balance-cycle token for one candidate assignment."""
    explicit = assessment.get("cycle_key")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    try:
        cycle_no = int(assessment.get("cycle_number", 0) or 0)
    except (TypeError, ValueError):
        cycle_no = 0
    return f"acct:{int(account_id)}:cycle:{cycle_no}"


def choose_best_monthly_fleet_plan(
    month_entries: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    """Exact liveness-pruned cycle DP optimizer across all nine accounts and 12 months.

    Allows the same account ID to be allocated repeatedly in different months across
    verified recurring cycles while strictly preventing double-counting of any
    single unredeemed balance cycle (each verified cycle token may be used at most
    once). Enforces at most one account ID per monthly slot.

    Exact lexicographic minimization objective order:
    1. Maximize total certified monthly slots filled (-filled).
    2. Maximize contiguous early monthly readiness (-contiguous_from_month_0).
    3. Minimize cumulative expiry-related point loss (expiry_loss_sum).
    4. Prefer verified readiness and earlier achievable dates across slots.
    5. Deterministic account-ID tie-break only when all meaningful criteria match.
    """
    if not month_entries:
        return {
            "algorithm": "exact_bitmask_dp",
            "chosen_assignments": [],
            "chosen_cycle_keys": [],
            "filled_slots": 0,
            "greedy_baseline_filled_slots": 0,
            "cumulative_expiry_loss_points": 0,
            "allocation_counts_by_account": {},
            "reused_account_ids": [],
            "slot_comparisons": [],
            "fleet_plan_rationale": "No monthly slots evaluated.",
            "alternatives_evaluated_count": 0,
        }

    num_months = len(month_entries)
    per_month_sorted: list[list[tuple[int, dict[str, Any], str]]] = []
    months_per_token: dict[str, set[int]] = {}
    for m_idx, entry in enumerate(month_entries):
        allow_immediate_unreconciled = (
            m_idx == 0 and int(entry.get("month_offset", m_idx)) == 0
        )
        raw_candidates: dict[int, dict[str, Any]] = {
            int(aid): ass
            for aid, ass in (entry.get("candidates") or {}).items()
            if _is_hard_eligible_candidate(
                ass,
                allow_immediate_unreconciled=allow_immediate_unreconciled,
            )
        }
        sorted_cands = [
            (aid, ass, _candidate_cycle_token(aid, ass))
            for aid, ass in sorted(
                raw_candidates.items(),
                key=lambda item: (*_slot_quality_key(item[1]), _slot_expiry_loss(item[1]), int(item[0])),
            )
        ]
        per_month_sorted.append(sorted_cands)
        for _aid, _ass, token in sorted_cands:
            months_per_token.setdefault(token, set()).add(m_idx)

    # Assign bitmask indices only to cycle tokens appearing in >=2 months;
    # prune bits once no future month references that token.
    shared_tokens = sorted(tok for tok, ms in months_per_token.items() if len(ms) >= 2)
    bit_by_token = {tok: (1 << idx) for idx, tok in enumerate(shared_tokens)}
    future_live_mask: list[int] = [0] * (num_months + 1)
    for m_idx in range(num_months - 1, -1, -1):
        mask = future_live_mask[m_idx + 1]
        for _aid, _ass, token in per_month_sorted[m_idx]:
            mask |= bit_by_token.get(token, 0)
        future_live_mask[m_idx] = mask

    empty_quality = (9, 9, "9999-99-99", 0)
    memo: dict[tuple[int, int, bool], tuple[tuple[Any, ...], tuple[int | None, ...], tuple[str | None, ...]]] = {}

    def solve(
        m_idx: int, used_mask: int, prefix_unbroken: bool
    ) -> tuple[tuple[Any, ...], tuple[int | None, ...], tuple[str | None, ...]]:
        if m_idx == num_months:
            return (0, 0, 0, (), ()), (), ()
        live_used = used_mask & future_live_mask[m_idx]
        state_key = (m_idx, live_used, prefix_unbroken)
        cached = memo.get(state_key)
        if cached is not None:
            return cached

        sorted_cands = per_month_sorted[m_idx]
        available = [
            (aid, ass, token)
            for aid, ass, token in sorted_cands
            if (live_used & bit_by_token.get(token, 0)) == 0
        ]

        best_score: tuple[Any, ...] | None = None
        best_path: tuple[int | None, ...] = ()
        best_tokens: tuple[str | None, ...] = ()

        if not available:
            tail_score, tail_path, tail_tokens = solve(m_idx + 1, live_used, False)
            _, _, t_loss, t_qual, t_ids = tail_score
            best_score = (
                tail_score[0],
                0,
                t_loss,
                (empty_quality,) + t_qual,
                (999,) + t_ids,
            )
            best_path = (None,) + tail_path
            best_tokens = (None,) + tail_tokens
        else:
            for aid, ass, token in available:
                next_mask = (live_used | bit_by_token.get(token, 0)) & future_live_mask[m_idx + 1]
                tail_score, tail_path, tail_tokens = solve(m_idx + 1, next_mask, prefix_unbroken)
                t_neg_filled, t_neg_contig, t_loss, t_qual, t_ids = tail_score
                neg_filled = t_neg_filled - 1
                neg_contig = (t_neg_contig - 1) if prefix_unbroken else 0
                loss = t_loss + _slot_expiry_loss(ass)
                candidate_score = (
                    neg_filled,
                    neg_contig,
                    loss,
                    (_slot_quality_key(ass),) + t_qual,
                    (int(aid),) + t_ids,
                )
                if best_score is None or candidate_score < best_score:
                    best_score = candidate_score
                    best_path = (int(aid),) + tail_path
                    best_tokens = (token,) + tail_tokens

        result = (best_score, best_path, best_tokens)  # type: ignore[assignment]
        memo[state_key] = result
        return result

    best_score, best_path_tuple, best_tokens_tuple = solve(0, 0, True)
    best_path = list(best_path_tuple)
    best_tokens = list(best_tokens_tuple)
    best_filled = -int(best_score[0])
    best_loss = int(best_score[2])

    allocation_counts: dict[int, int] = {}
    for aid in best_path:
        if aid is not None:
            allocation_counts[aid] = allocation_counts.get(aid, 0) + 1
    reused_account_ids = sorted(aid for aid, count in allocation_counts.items() if count > 1)

    # Naive greedy baseline by distinct verified cycle token.
    greedy_used_tokens: set[str] = set()
    greedy_path: list[int | None] = []
    for sorted_cands in per_month_sorted:
        picked_row = next(
            ((cid, tok) for cid, _cass, tok in sorted_cands if tok not in greedy_used_tokens),
            None,
        )
        if picked_row is not None:
            greedy_used_tokens.add(picked_row[1])
            greedy_path.append(picked_row[0])
        else:
            greedy_path.append(None)
    greedy_filled = sum(1 for cid in greedy_path if cid is not None)

    slot_comparisons: list[dict[str, Any]] = []
    rationale_notes: list[str] = []
    for m_idx, (entry, sorted_cands, winner_id) in enumerate(
        zip(month_entries, per_month_sorted, best_path)
    ):
        month_key = str(entry.get("month", ""))
        used_tokens_before = {tok for tok in best_tokens[:m_idx] if tok is not None}
        remaining_cands = [
            (cid, cass) for cid, cass, tok in sorted_cands if tok not in used_tokens_before
        ]
        if winner_id is None:
            slot_comparisons.append({
                "month": month_key,
                "chosen_account_id": None,
                "chosen_cycle_key": None,
                "alternatives": [],
                "reason": "No unused verified balance cycle satisfies all readiness, ledger, session, and expiry rules.",
            })
            continue

        winner_assessment = dict(entry["candidates"][winner_id])
        winner_token = best_tokens[m_idx]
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
                "cycle_key": _candidate_cycle_token(alt_id, alt_ass),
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
                f"Exact bitmask DP selected A{winner_id} for {month_key} instead of greedy choice A{greedy_choice} "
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
            "chosen_cycle_key": winner_token,
            "alternatives": alt_summaries,
            "reason": slot_reason,
        })

    fleet_rationale = (
        " | ".join(rationale_notes[:2])
        if rationale_notes
        else (
            f"Exact cycle DP evaluated {len(memo)} reachable state(s); "
            f"filled {best_filled}/{len(month_entries)} slots (expiry loss {best_loss} pts)."
        )
    )
    return {
        "algorithm": "exact_bitmask_dp",
        "chosen_assignments": best_path,
        "chosen_cycle_keys": best_tokens,
        "filled_slots": best_filled,
        "greedy_baseline_filled_slots": greedy_filled,
        "cumulative_expiry_loss_points": best_loss,
        "allocation_counts_by_account": allocation_counts,
        "reused_account_ids": reused_account_ids,
        "slot_comparisons": slot_comparisons,
        "fleet_plan_rationale": fleet_rationale,
        "alternatives_evaluated_count": len(memo),
    }


def rank_first_to_target_forecasts(
    forecasts: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Rank all nine accounts independently by calculated readiness date.

    Identical balances/tier schedules keep identical readiness dates and receive
    identical tie-group rank metadata without inventing artificial staggers.
    """
    status_bucket = {
        "FEASIBLE": 0,
        "PROVISIONAL": 0,
        "NOT_CERTIFIABLE": 1,
        "NOT_FEASIBLE": 2,
        "FORECAST_UNAVAILABLE": 3,
    }

    def sort_key(item: dict[str, Any]) -> tuple[int, str, int, int]:
        bucket = status_bucket.get(str(item.get("plan_status") or "FORECAST_UNAVAILABLE"), 3)
        ready = str(item.get("mathematical_ready_date") or "9999-99-99")
        pts = int(item.get("effective_points") or 0)
        return (bucket, ready, -pts, int(item.get("account_id") or 999))

    ordered = [dict(item) for item in sorted(forecasts, key=sort_key)]
    tie_groups: dict[tuple[int, str, int], list[int]] = {}
    for item in ordered:
        key = (
            status_bucket.get(str(item.get("plan_status") or "FORECAST_UNAVAILABLE"), 3),
            str(item.get("mathematical_ready_date") or "9999-99-99"),
            int(item.get("effective_points") or 0),
        )
        tie_groups.setdefault(key, []).append(int(item["account_id"]))

    last_key: tuple[int, str, int] | None = None
    current_rank = 0
    for idx, item in enumerate(ordered, start=1):
        key = (
            status_bucket.get(str(item.get("plan_status") or "FORECAST_UNAVAILABLE"), 3),
            str(item.get("mathematical_ready_date") or "9999-99-99"),
            int(item.get("effective_points") or 0),
        )
        if key != last_key:
            current_rank = idx
            last_key = key
        peers = [aid for aid in tie_groups[key] if aid != int(item["account_id"])]
        item["forecast_rank"] = current_rank
        item["is_tied"] = len(peers) > 0
        item["tied_with_account_ids"] = peers
    return ordered


def compute_practical_staggered_preview(
    forecasts: Sequence[dict[str, Any]],
    month_starts: Sequence[date],
    *,
    target_points: int = 5000,
    window_days: int = 14,
) -> dict[str, Any]:
    """Compute a non-binding 12-month staggered preview from independent forecasts.

    Tied accounts retain identical forecast dates, while at most one account is
    previewed per monthly window and carried forward cleanly if later windows
    remain mathematically feasible. Never enters certified ``account_schedule``.
    """
    from datetime import timedelta

    month_specs: list[dict[str, Any]] = []
    forecasts_by_id = {
        int(item["account_id"]): item
        for item in forecasts
        if item.get("account_id") is not None
    }
    for m_start in month_starts:
        w_end = m_start + timedelta(days=window_days - 1)
        m_key = m_start.strftime("%Y-%m")
        candidates: dict[int, dict[str, Any]] = {}
        for aid, fc in forecasts_by_id.items():
            if fc.get("plan_status") not in {"FEASIBLE", "PROVISIONAL"}:
                continue
            ready_raw = fc.get("mathematical_ready_date")
            if not ready_raw:
                continue
            ready_dt = date.fromisoformat(str(ready_raw)[:10])
            if ready_dt <= w_end:
                candidates[aid] = {
                    "eligible_for_monthly_slot": True,
                    "has_verified_target_balance": int(fc.get("effective_points") or 0) >= target_points,
                    "certified_ready_date": ready_raw,
                    "projected_valid_balance": int(fc.get("effective_points") or 0),
                    "expiry_projection": {
                        "points_expired_before_window": int(fc.get("points_expiring_before_target") or 0),
                        "points_expiring_during_window": 0,
                    },
                }
        month_specs.append({
            "month": m_key,
            "target_points": target_points,
            "candidates": candidates,
        })

    dp_result = choose_best_monthly_fleet_plan(month_specs)
    chosen = dp_result.get("chosen_assignments", [])
    slots: list[dict[str, Any]] = []
    for m_start, winner_id in zip(month_starts, chosen):
        m_key = m_start.strftime("%Y-%m")
        if winner_id is None:
            any_operational = any(
                fc.get("plan_status") in {"FEASIBLE", "PROVISIONAL", "NOT_CERTIFIABLE"}
                for fc in forecasts_by_id.values()
            )
            slots.append({
                "month": m_key,
                "account_id": None,
                "label": None,
                "plan_status": "NOT_FEASIBLE" if any_operational else "FORECAST_UNAVAILABLE",
                "certified": False,
                "is_provisional_preview": True,
            })
        else:
            fc = forecasts_by_id[winner_id]
            slots.append({
                "month": m_key,
                "account_id": winner_id,
                "label": fc.get("label"),
                "mathematical_ready_date": fc.get("mathematical_ready_date"),
                "plan_status": fc.get("plan_status"),
                "certified": fc.get("plan_status") == "FEASIBLE",
                "is_provisional_preview": fc.get("plan_status") != "FEASIBLE",
                "maintains_daily_checkins": True,
            })
    return {
        "is_provisional_preview": True,
        "maintains_all_nine_daily_checkins": True,
        "filled_preview_slots": sum(1 for s in slots if s.get("account_id") is not None),
        "slots": slots,
        "rationale": dp_result.get("fleet_plan_rationale"),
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
    raw_projected_valid = readiness.get("projected_valid_balance")
    if raw_projected_valid is not None and type(raw_projected_valid) is not bool:
        try:
            projected_valid = max(0, int(raw_projected_valid))
        except (TypeError, ValueError):
            projected_valid = has_now
    else:
        projected_valid = has_now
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
    planned_award = int(required_credit_points) if required_credit_points is not None else 10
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
    seventh_day_override = decision_reason == "PROTECT_SEVENTH_DAY_BONUS"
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
                and (weekly_tier is None or weekly_tier < 170)
                and decision_reason != "SIXTH_DAY_CLAIM_COMMIT_TO_SEVENTH_DAY"
            )
            or (
                streak_days == 6
                and not seventh_day_override
                and weekly_tier != 170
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
            f"tier={pre_calc.get('active_segment_tier')}, day14_feasible={pre_calc.get('window_feasible')}, "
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
            f"tier={post_calc.get('active_segment_tier')}, day14_feasible={post_calc.get('window_feasible')}"
        )
        pacing_comp = post_calc.get("pacing_comparison") or {}
        if pacing_comp.get("rationale"):
            lines.append(f"- Pacing Comparison: {pacing_comp.get('rationale')}")
        if ver:
            lines.append(
                f"- Verify & Replan: result={ver.get('result')}, before={ver.get('before_points')}, "
                f"after={ver.get('after_points')}, replan={ver.get('replan_scheduled')}"
            )

    forecast_bundle = cycle.get("first_to_5000_forecast") or {}
    ranked_accounts = forecast_bundle.get("accounts_ranked") or []
    if ranked_accounts:
        lines.extend(["", "## Independent First-to-5,000 Forecast (All 9 Accounts)"])
        for fc in ranked_accounts:
            tie_note = (
                f" [TIED with A{', A'.join(str(x) for x in fc.get('tied_with_account_ids') or [])}]"
                if fc.get("is_tied")
                else ""
            )
            lines.append(
                f"- Rank #{fc.get('forecast_rank')}{tie_note}: {fc.get('label')} (A{fc.get('account_id')}) | "
                f"status={fc.get('plan_status')} | state={fc.get('readiness_state')} | "
                f"immediate={fc.get('immediate_readiness_state')} | future_safe={fc.get('future_window_expiry_safe')} | "
                f"math={fc.get('mathematical_ready_date')} | "
                f"expiry_safe={fc.get('expiry_safe_ready_date')} | certified={fc.get('certified_ready_date')} | "
                f"legacy_lots={fc.get('legacy_point_lots_status')} | legacy_credits={fc.get('legacy_annual_credits_status')} | "
                f"tiers={fc.get('tier_sequence', [])[:4]}"
            )
    return "\n".join(lines) + "\n"
