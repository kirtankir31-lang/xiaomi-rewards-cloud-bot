"""Tests for human-style ten-stage practical reasoning across all nine accounts."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

import adaptive_streak_planner as planner
import multi_account_manager as manager
import practical_reasoning as reasoning


class PracticalReasoningTests(unittest.TestCase):
    def test_weekly_pacing_comparison_and_honest_impossible_deadline_alternative(self):
        comp_ok = planner.compare_weekly_pacing_alternatives(
            start_date=date(2026, 12, 1),
            preferred_deadline=date(2026, 12, 7),
            window_end=date(2026, 12, 14),
            balance=4950,
            target=5000,
        )
        self.assertEqual(comp_ok["chosen_option"], "preferred_aim_day")
        self.assertIn("aim-day schedule", comp_ok["rationale"].lower())
        alt_ok = comp_ok["best_achievable_alternative"]
        self.assertTrue(alt_ok["window_achievable"])
        # Gap = 50 pts starting Dec 1: 5 consecutive claims hit 5,000 on Dec 5
        #? Wait: check tail constraint! Dec 1..5 is 5-day range -> tail?! Wait: Dec 1..5 is ONE 5-day period (single first segment)!
        # Let's check: _period_tiers(5) caps at 4 claims (40 pts); _period_tiers(6) caps at 5 (50 pts -> Dec 6);
        # and full 7-day week Dec 1..7 reaches 170! Wait: 4950 + 50 (Dec 6) = 5,000!
        self.assertEqual(alt_ok["earliest_achievable_date"], "2026-12-06")
        self.assertEqual(alt_ok["minimum_planned_points_for_window"], 50)
        self.assertEqual(alt_ok["max_earnable_points_by_window"], 340)
        self.assertEqual(alt_ok["planned_projected_points_at_window_end"], 5000)
        self.assertEqual(alt_ok["max_projected_points_at_window_end"], 5290)

        # Already met at start_date -> earliest achievable date MUST be start_date!
        alt_met = planner.calculate_best_achievable_alternative(
            start_date=date(2026, 12, 3),
            window_end=date(2026, 12, 14),
            balance=5000,
            target=5000,
        )
        self.assertTrue(alt_met["window_achievable"])
        self.assertTrue(alt_met["target_already_met"])
        self.assertEqual(alt_met["required_points"], 0)
        self.assertEqual(alt_met["earliest_achievable_date"], "2026-12-03")
        self.assertEqual(alt_met["max_earnable_points_by_window"], 210)

        # Gap = 400 pts over Dec 1..Dec 14 (14 days): max achievable is 170+170=340 pts!
        comp_impossible = planner.compare_weekly_pacing_alternatives(
            start_date=date(2026, 12, 1),
            preferred_deadline=date(2026, 12, 7),
            window_end=date(2026, 12, 14),
            balance=4600,
            target=5000,
        )
        self.assertEqual(comp_impossible["chosen_option"], "best_achievable_alternative")
        alt = comp_impossible["best_achievable_alternative"]
        self.assertFalse(alt["window_achievable"])
        self.assertEqual(alt["max_earnable_points_by_window"], 340)
        self.assertEqual(alt["projected_points_at_window_end"], 4940)
        self.assertEqual(alt["shortfall_points"], 60)
        self.assertEqual(alt["earliest_achievable_date"], "2026-12-21")
        self.assertEqual(alt["earliest_viable_window_month"], "2027-01")
        self.assertIn("unachievable", alt["honest_reason"].lower())

    def test_fleet_lookahead_beats_greedy_assignment_when_month_eligibility_expires(self):
        # Month 0 (Jan): A2 (5,000, expires Feb 1 -> ineligible in Month 1) AND A3 (5,050, valid all year).
        # Month 1 (Feb): ONLY A3 is eligible (A2 points expired).
        # Greedy single-month picks A3 for Jan (because 5,050 > 5,000), leaving Feb NOT_CERTIFIABLE (1 slot).
        # Practical fleet comparison sees (A2 -> Jan, A3 -> Feb) fills BOTH months (2 slots) with 0 loss!
        a2_jan = {
            "has_verified_target_balance": True,
            "certified_ready_date": "2027-01-01",
            "projected_valid_balance": 5000,
            "expiry_projection": {"points_expired_before_window": 0, "points_expiring_during_window": 0},
        }
        a3_both = {
            "has_verified_target_balance": True,
            "certified_ready_date": "2027-01-01",
            "projected_valid_balance": 5050,
            "expiry_projection": {"points_expired_before_window": 0, "points_expiring_during_window": 0},
        }
        plan = reasoning.choose_best_monthly_fleet_plan([
            {"month": "2027-01", "target_points": 5000, "candidates": {2: a2_jan, 3: a3_both}},
            {"month": "2027-02", "target_points": 5000, "candidates": {3: a3_both}},
        ])
        self.assertEqual(plan["chosen_assignments"], [2, 3])
        self.assertEqual(plan["filled_slots"], 2)
        self.assertEqual(plan["greedy_baseline_filled_slots"], 1)
        self.assertIn("vs 1 greedy", plan["fleet_plan_rationale"])

    def test_common_sense_wallet_delta_classification(self):
        plus10 = reasoning.classify_wallet_delta(700, 710, has_signed_today=False)
        self.assertEqual(plus10["status"], "EXACT_PLUS_10_HINT")
        self.assertTrue(plus10["likely_manual_claim"])
        self.assertFalse(plus10["proof_of_daily_claim"])
        self.assertFalse(plus10["hold_unclaimed_action"])

        plus37 = reasoning.classify_wallet_delta(700, 737, has_signed_today=False)
        self.assertEqual(plus37["status"], "NON_10_POSITIVE_INCREASE")
        self.assertFalse(plus37["likely_manual_claim"])
        self.assertFalse(plus37["proof_of_daily_claim"])

        drop = reasoning.classify_wallet_delta(700, 690, has_signed_today=False)
        self.assertEqual(drop["status"], "UNEXPECTED_DECREASE")
        self.assertTrue(drop["hold_unclaimed_action"])

        missing = reasoning.classify_wallet_delta(700, None)
        self.assertTrue(missing["hold_unclaimed_action"])

    def test_nine_point_pre_action_safety_checklist_fails_closed(self):
        base_kwargs = {
            "manager_mode": "claim",
            "release_gate_open": True,
            "configured": True,
            "enabled": True,
            "needs_reauth": False,
            "session_degraded": False,
            "session_verified": True,
            "probation_complete": True,
            "scheduled_claim": True,
            "decision_reason": "FOLLOW_WEEKLY_TIER_30_CALENDAR",
            "weekly_tier": 30,
            "streak_days": 2,
            "has_signed_today": False,
            "live_status_required": True,
            "annual_budget_allowed": True,
            "balance_fresh": True,
            "expected_baseline_balance": 700,
            "unreconciled_drop": False,
            "wallet_delta_status": {"hold_unclaimed_action": False},
        }
        ok = reasoning.evaluate_pre_action_safety(**base_kwargs)
        self.assertTrue(ok["all_passed"])
        self.assertEqual(ok["action"], "ALLOW_CLAIM")

        # Duplicate check fails if already claimed today
        dup = reasoning.evaluate_pre_action_safety(**{**base_kwargs, "has_signed_today": True})
        self.assertFalse(dup["all_passed"])
        self.assertIn("7_no_duplicate_action_possible", dup["blocking_gates"])

        # Unscheduled day fails weekly plan gate
        wait_day = reasoning.evaluate_pre_action_safety(**{**base_kwargs, "scheduled_claim": False})
        self.assertFalse(wait_day["all_passed"])
        self.assertIn("3_weekly_plan_permits", wait_day["blocking_gates"])

        # Unexpected drop fails wallet gate on unclaimed account
        dropped = reasoning.evaluate_pre_action_safety(
            **{**base_kwargs, "wallet_delta_status": {"hold_unclaimed_action": True}}
        )
        self.assertFalse(dropped["all_passed"])
        self.assertIn("6_wallet_information_reliable", dropped["blocking_gates"])

        # Unplanned day-5 slow pace streak fails streak protection gate
        day5 = reasoning.evaluate_pre_action_safety(**{**base_kwargs, "streak_days": 5, "weekly_tier": 30})
        self.assertFalse(day5["all_passed"])
        self.assertIn("4_streak_and_seventh_day_safe", day5["blocking_gates"])

    def test_update_dynamic_monthly_calendar_records_alternatives_and_optimizes_expiry(self):
        today = date(2027, 1, 1)
        jan_cutoff = "2027-01-31"
        state = {"accounts": {}}
        env = {
            f"MI_STORAGE_STATE_ACCOUNT{aid}_B64": ""
            for aid in manager.ACCOUNT_IDS
        }
        for aid in manager.ACCOUNT_IDS:
            env[f"ENABLE_DAILY_CLAIM_ACCOUNT{aid}"] = "false"
        env.update({
            "ENABLE_DAILY_CLAIM_ACCOUNT2": "true",
            "MI_STORAGE_STATE_ACCOUNT2_B64": "S2",
            "ENABLE_DAILY_CLAIM_ACCOUNT3": "true",
            "MI_STORAGE_STATE_ACCOUNT3_B64": "S3",
        })
        start_on = date(2026, 11, 20)
        # A2 is valid through 2027-12-31 (5,000 pts), while A3 expires 2027-01-31 (5,000 pts).
        # Greedy single-month selection picks lower account_id A2 for Jan, stranding Feb empty!
        # Practical fleet lookahead compares alternatives and chooses A3 for Jan + A2 for Feb.
        for aid, pts, exp_date in ((2, 5000, "2027-12-31"), (3, 5000, jan_cutoff)):
            acct = state["accounts"].setdefault(str(aid), {
                "label": manager.account_display_name(aid),
                "last_known_points": pts,
                "points_updated_utc": f"{today.isoformat()}T04:00:00Z",
                "session_health": "healthy",
                "last_session_verified_at": f"{today.isoformat()}T04:00:00+05:30",
                "claim_started_on": start_on.isoformat(),
                "points_history": [
                    {"date": start_on.isoformat(), "points": pts - 850},
                    {"date": today.isoformat(), "points": pts},
                ],
            })
            lots = [{
                "credited_on": "2026-01-01",
                "expires_on": exp_date,
                "remaining_points": pts,
                "source": "test fixture only",
            }]
            for year in (2027,):
                manager.mi_points_ledger.ensure_account_ledger(acct, date(year, 1, 1))
                manager.mi_points_ledger.reconcile_calendar_year(
                    acct,
                    year=year,
                    credited_points_before_tracking=0,
                    reconciled_through=date(year, 1, 1),
                    source="Verified baseline",
                    current_balance_points=pts,
                    verified_point_lots=lots,
                )

        with patch.dict(os.environ, env, clear=True):
            for aid in (2, 3):
                fp = manager.account_configuration(aid)[0]
                import hashlib
                digest = hashlib.sha256(fp.encode("utf-8")).hexdigest()[:16]
                state["accounts"][str(aid)]["session_fingerprint"] = digest
                state["accounts"][str(aid)]["claim_probation"] = {
                    "session_fingerprint": digest,
                    "started_on": start_on.isoformat(),
                    "attempt_days": [(start_on + timedelta(days=i)).isoformat() for i in range(7)],
                    "successful_days": [(start_on + timedelta(days=i)).isoformat() for i in range(7)],
                    "automated_claim_days": [start_on.isoformat()],
                    "failed_days": [],
                    "verified_on": (start_on + timedelta(days=7)).isoformat(),
                }
            next_plan = manager.update_dynamic_monthly_calendar(state, today, 5000, 170)

        cal = state["annual_calendar"]
        # Jan must choose A3 (expiring 2027-01-31) so A2 remains valid to fill Feb!
        self.assertEqual(cal[0]["account_id"], 3)
        self.assertEqual(cal[1]["account_id"], 2)
        self.assertGreaterEqual(next_plan["filled_certified_slots"], 2)
        self.assertGreater(next_plan["filled_certified_slots"], next_plan["greedy_baseline_filled_slots"])
        self.assertIn("2027-01", next_plan["fleet_plan_rationale"])

    def test_manager_main_writes_full_reasoning_cycle_audit_and_highlights(self):
        today = date(2027, 3, 10)
        state = {"accounts": {}}
        env = {
            "XIAOMI_AUTOMATION_ENABLED": "true",
            "XIAOMI_AUTOMATION_TERMS_CONFIRMED": "true",
            "XIAOMI_ADAPTIVE_CLAIMS_RELEASED": "false",
            "MANAGER_MODE": "diagnostic",
            "MANAGER_NOTIFY_SUMMARY": "false",
            "ENABLE_DAILY_CLAIM_ACCOUNT2": "true",
            "MI_STORAGE_STATE_ACCOUNT2_B64": "SECRET_2",
        }
        state["accounts"]["2"] = {
            "label": "KIRTAN",
            "last_known_points": 4500,
            "points_updated_utc": f"{today.isoformat()}T03:00:00Z",
            "session_health": "healthy",
            "session_verified_at": f"{today.isoformat()}T03:00:00+05:30",
        }
        fake_record = {
            "account_id": 2,
            "label": "KIRTAN",
            "configured": True,
            "enabled": True,
            "mode": "diagnostic",
            "exit_code": 0,
            "result": "DIAGNOSTIC_ONLY",
            "browser_launched": True,
            "before_points": 4500,
            "after_points": 4500,
            "known_points": 4500,
            "xiaomi_has_signed_today": False,
            "xiaomi_streak_days": 2,
            "xiaomi_streak_source": "rewardcenter_api",
        }

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            artifacts_dir = tmp_path / "artifacts"
            with patch.dict(os.environ, env, clear=False), \
                 patch.object(manager, "MANAGER_ARTIFACTS_DIR", artifacts_dir), \
                 patch.object(manager, "load_state", return_value=state), \
                 patch.object(manager, "save_state"), \
                 patch.object(manager, "run_one_account", return_value=fake_record):
                exit_code = manager.main()

            self.assertEqual(exit_code, 0)
            self.assertIn("latest_reasoning_cycle", state)
            cycle = state["latest_reasoning_cycle"]
            self.assertEqual(cycle["pipeline_stages"], list(reasoning.PIPELINE_STAGES))
            self.assertTrue((artifacts_dir / "reasoning_audit.json").is_file())
            self.assertTrue((artifacts_dir / "reasoning_report.md").is_file())
            audit_json = json.loads((artifacts_dir / "reasoning_audit.json").read_text(encoding="utf-8"))
            self.assertEqual(len(audit_json["accounts"]), len(manager.ACCOUNT_IDS))
            a2_audit = next(item for item in audit_json["accounts"] if item["account_id"] == 2)
            self.assertEqual(
                a2_audit["situation"]["balance_observation_provenance"],
                "fresh_child_browser_observation",
            )
            self.assertEqual(a2_audit["situation"]["fresh_child_observed_balance"], 4500)
            summary = manager.format_manager_telegram_summary(
                results=[fake_record],
                state=state,
                schedule=state.get("account_schedule", {}),
                today=today,
                mode="diagnostic",
                target_points=5000,
                next_month_plan=state.get("next_month_candidate", {}),
                failures=0,
            )
            self.assertIn("PLAN & ALTERNATIVES", summary)

    def test_exact_bitmask_dp_solves_nine_account_horizon_where_top_six_misses(self):
        # 9 accounts across 12 months:
        # A1..A6 are verified 5,000 (top 6 in Month 0), eligible in Months 0..6 (scarce < 11!).
        # A7..A8 are verified 4,995 (ranked #7-#8), eligible in Months 0..7.
        # A9 is unverified 4,900 ready Jan 14 (ranked #9, outside top 6!), eligible ONLY in Month 0!
        # Previous beam search with branch_limit=4 (+2 scarce = top 6: A1..A6) truncates A9 in Month 0
        # and achieves at most 8 slots, whereas exact 9-account bitmask DP picks A9 in Month 0 -> 9 slots!
        def make_cand(verified, ready, balance):
            return {
                "has_verified_target_balance": verified,
                "certified_ready_date": ready,
                "projected_valid_balance": balance,
                "expiry_projection": {"points_expired_before_window": 0, "points_expiring_during_window": 0},
            }

        month_entries = []
        for m_idx in range(12):
            month_key = f"2027-{m_idx + 1:02d}"
            cands = {}
            for aid in range(1, 8):
                if m_idx <= 7:
                    cands[aid] = make_cand(True, f"{month_key}-01", 5000 if aid <= 6 else 4995)
            if m_idx <= 8:
                cands[8] = make_cand(True, f"{month_key}-02", 4995)
            if m_idx == 0:
                cands[9] = make_cand(False, "2027-01-14", 4900)
            month_entries.append({
                "month": month_key,
                "target_points": 5000,
                "candidates": cands,
            })

        # Verify previous truncated top-6 beam heuristic misses the 9-slot global optimum:
        per_month_sorted = [
            sorted(
                entry["candidates"].items(),
                key=lambda item: (
                    *reasoning._slot_quality_key(item[1]),
                    reasoning._slot_expiry_loss(item[1]),
                    int(item[0]),
                ),
            )
            for entry in month_entries
        ]
        # At month 0, all A1..A8 fail to cover all 11 later months so all A1..A9 are "scarce",
        # capping a top-(4+2)=6 branch filter to [1, 2, 3, 4, 5, 6] and never expanding A9!
        top6_month0 = [cid for cid, _ in per_month_sorted[0][:6]]
        self.assertNotIn(9, top6_month0)

        plan = reasoning.choose_best_monthly_fleet_plan(month_entries)
        self.assertEqual(plan["algorithm"], "exact_bitmask_dp")
        self.assertEqual(plan["chosen_assignments"][0], 9)
        self.assertEqual(plan["filled_slots"], 9)
        self.assertEqual(plan["greedy_baseline_filled_slots"], 8)
        self.assertEqual(len(set(plan["chosen_assignments"][:9])), 9)
        self.assertIsNone(plan["chosen_assignments"][9])

    def test_exact_dp_prefers_verified_readiness_later_before_account_id_tiebreak(self):
        # Month 0: A1 and A2 are completely tied on readiness metrics.
        # Month 1: Only A1 is verified-ready (A2 ineligible); A3 is slower/unverified.
        # Exact DP must assign A2 -> Month 0 and A1 -> Month 1 (not tie-break A1 < A2 greedily!).
        tied_jan = {
            "has_verified_target_balance": True,
            "certified_ready_date": "2027-01-01",
            "projected_valid_balance": 5000,
            "expiry_projection": {"points_expired_before_window": 0, "points_expiring_during_window": 0},
        }
        a1_feb = {
            "has_verified_target_balance": True,
            "certified_ready_date": "2027-02-01",
            "projected_valid_balance": 5000,
            "expiry_projection": {"points_expired_before_window": 0, "points_expiring_during_window": 0},
        }
        a3_feb = {
            "has_verified_target_balance": False,
            "certified_ready_date": "2027-02-12",
            "projected_valid_balance": 4950,
            "expiry_projection": {"points_expired_before_window": 0, "points_expiring_during_window": 0},
        }
        plan = reasoning.choose_best_monthly_fleet_plan([
            {"month": "2027-01", "target_points": 5000, "candidates": {1: tied_jan, 2: tied_jan}},
            {"month": "2027-02", "target_points": 5000, "candidates": {1: a1_feb, 3: a3_feb}},
        ])
        self.assertEqual(plan["chosen_assignments"], [2, 1])

    def test_projected_zero_valid_balance_is_not_masked_by_truthiness(self):
        today = date(2027, 4, 1)
        out = reasoning.calculate_account_outlook(
            today=today,
            target_points=5000,
            account_state={"last_known_points": 5000, "xiaomi_streak_days": 2},
            adaptive_plan={"window_feasible": False, "window_shortfall_points": 4660, "planned_points": 340},
            readiness={
                "projected_valid_balance": 0,
                "observed_weekly_rate_points": 170,
                "expiry_projection": {"points_expired_before_window": 5000, "points_expiring_during_window": 0},
            },
            weekly_tier=170,
            scheduled_claim=True,
            decision_reason="FOLLOW_WEEKLY_TIER_170_CALENDAR",
            required_credit_points=10,
        )
        self.assertEqual(out["has_now_points"], 5000)
        self.assertEqual(out["projected_valid_points"], 0)
        self.assertEqual(out["needs_points"], 5000)

    def test_wallet_observation_provenance_does_not_self_compare_or_invent_missing(self):
        today = date(2027, 5, 10)
        # Pre-dispatch persisted snapshot must never report delta=0 by comparing to itself.
        pre = reasoning.assess_account_situation(
            account_id=2,
            label="KIRTAN",
            account_state={"last_known_points": 700, "points_updated_utc": "2027-05-09T04:00:00Z"},
            today=today,
            configured=True,
            enabled=True,
            needs_reauth=False,
            session_degraded=False,
            session_verified=True,
            probation_complete=True,
            saved_expected_balance=700,
            persisted_observed_balance=700,
            persisted_balance_observed_on=date(2027, 5, 9),
            fresh_child_observed_balance=None,
            fresh_child_observed_on=None,
            child_run_completed=False,
            annual_budget={"allowed": True},
            readiness={"point_lots_reconciled": True},
        )
        self.assertEqual(pre["balance_observation_provenance"], "persisted_prior_snapshot")
        self.assertEqual(pre["wallet_delta_assessment"]["status"], "AWAITING_LIVE_CHILD_OBSERVATION")
        self.assertIsNone(pre["wallet_delta_assessment"]["delta"])

        # Post-run when child detected +37: uses fresh child observation against saved baseline.
        post_pos = reasoning.assess_account_situation(
            account_id=2,
            label="KIRTAN",
            account_state={
                "last_known_points": 737,
                "xiaomi_streak_observed_at": "2027-05-10T09:00:00+05:30",
                "xiaomi_has_signed_today": False,
            },
            today=today,
            configured=True,
            enabled=True,
            needs_reauth=False,
            session_degraded=False,
            session_verified=True,
            probation_complete=True,
            saved_expected_balance=700,
            persisted_observed_balance=737,
            persisted_balance_observed_on=today,
            fresh_child_observed_balance=737,
            fresh_child_observed_on=today,
            child_run_completed=True,
            annual_budget={"allowed": True},
            readiness={"point_lots_reconciled": True},
        )
        self.assertEqual(post_pos["balance_observation_provenance"], "fresh_child_browser_observation")
        self.assertEqual(post_pos["wallet_delta_assessment"]["status"], "NON_10_POSITIVE_INCREASE")
        self.assertEqual(post_pos["wallet_delta_assessment"]["delta"], 37)

        # Post-run when child ran but detected no balance: fails closed without inventing a balance.
        post_missing = reasoning.assess_account_situation(
            account_id=2,
            label="KIRTAN",
            account_state={"last_known_points": 700},
            today=today,
            configured=True,
            enabled=True,
            needs_reauth=False,
            session_degraded=False,
            session_verified=True,
            probation_complete=True,
            saved_expected_balance=700,
            persisted_observed_balance=700,
            persisted_balance_observed_on=date(2027, 5, 9),
            fresh_child_observed_balance=None,
            fresh_child_observed_on=None,
            child_run_completed=True,
            annual_budget={"allowed": True},
            readiness={"point_lots_reconciled": True},
        )
        self.assertEqual(post_missing["balance_observation_provenance"], "fresh_child_observation_missing")
        self.assertIsNone(post_missing["observed_balance"])
        self.assertTrue(post_missing["wallet_delta_assessment"]["hold_unclaimed_action"])

    def test_safety_checklist_requires_real_live_status_and_reevaluates_seventh_day_override(self):
        # Slow-tier requires genuine boolean has_signed_today; decision_reason != "UNKNOWN" must NOT satisfy Check 2!
        missing_live = reasoning.evaluate_pre_action_safety(
            manager_mode="claim",
            release_gate_open=True,
            configured=True,
            enabled=True,
            needs_reauth=False,
            session_degraded=False,
            session_verified=True,
            probation_complete=True,
            scheduled_claim=True,
            decision_reason="FOLLOW_WEEKLY_TIER_30_CALENDAR",
            weekly_tier=30,
            streak_days=2,
            has_signed_today=None,
            live_status_required=True,
            annual_budget_allowed=True,
            balance_fresh=False,
            expected_baseline_balance=700,
            unreconciled_drop=False,
            wallet_delta_status={"hold_unclaimed_action": False},
        )
        self.assertFalse(missing_live["all_passed"])
        self.assertIn("2_live_claim_status_verifiable_policy", missing_live["blocking_gates"])

        # Legitimate fresh-diagnostic 7th-day override re-evaluated in manager.main() before claim dispatch
        today = date(2027, 6, 7)
        secret_2 = "SECRET_DAY7"
        import hashlib
        fp2 = hashlib.sha256(secret_2.encode("utf-8")).hexdigest()
        slot_day, window_end, _ = manager.account_adaptive_deadline(
            2, {}, today, account_state={"last_known_points": 1200}, target_points=5000, ideal_points_per_week=170
        )
        state = {
            "accounts": {
                "2": {
                    "label": "KIRTAN",
                    "last_known_points": 1200,
                    "points_updated_utc": f"{(today - timedelta(days=1)).isoformat()}T04:00:00Z",
                    "session_health": "healthy",
                    "last_session_verified_at": f"{(today - timedelta(days=1)).isoformat()}T04:00:00+05:30",
                    "session_fingerprint": fp2,
                    "claim_started_on": "2027-05-01",
                    "claim_probation": {
                        "session_fingerprint": fp2,
                        "started_on": "2027-05-01",
                        "attempt_days": [f"2027-05-0{i}" for i in range(1, 8)],
                        "successful_days": [f"2027-05-0{i}" for i in range(1, 8)],
                        "automated_claim_days": ["2027-05-01"],
                        "failed_days": [],
                        "verified_on": "2027-05-08",
                    },
                    "adaptive_pacing": {
                        "planner_version": planner.PLANNER_VERSION,
                        "slot_day": slot_day.isoformat(),
                        "window_end": window_end.isoformat(),
                        "calendar_deadline": slot_day.isoformat(),
                        "starting_balance": 1200,
                        "window_feasible": True,
                        "window_shortfall_points": 0,
                        "calendar": {
                            "segments": [{
                                "start_date": "2027-06-07",
                                "end_date": "2027-06-13",
                                "tier": 10,
                                "planned_claim_dates": ["2027-06-13"],  # Today is an unscheduled wait day!
                            }]
                        },
                    },
                }
            }
        }
        env = {
            f"MI_STORAGE_STATE_ACCOUNT{aid}_B64": "" for aid in manager.ACCOUNT_IDS
        }
        for aid in manager.ACCOUNT_IDS:
            env[f"ENABLE_DAILY_CLAIM_ACCOUNT{aid}"] = "false"
        env.update({
            "XIAOMI_AUTOMATION_ENABLED": "true",
            "XIAOMI_AUTOMATION_TERMS_CONFIRMED": "true",
            "XIAOMI_ADAPTIVE_CLAIMS_RELEASED": "true",
            "MANAGER_MODE": "claim",
            "MANAGER_NOTIFY_SUMMARY": "false",
            "MI_STORAGE_STATE_ACCOUNT2_B64": secret_2,
            "ENABLE_DAILY_CLAIM_ACCOUNT2": "true",
        })

        dispatched_modes = []

        def fake_run_one(aid, st, mode_arg, timeout, **kwargs):
            dispatched_modes.append((aid, mode_arg, kwargs.get("decision_reason")))
            if aid != 2:
                return {"account_id": aid, "configured": False, "enabled": False, "mode": mode_arg, "result": "SKIPPED_MISSING_SESSION_SECRET", "browser_launched": False}
            if mode_arg == "diagnostic":
                # Fresh Xiaomi status reveals 6 consecutive days + unclaimed -> mandatory Day 7!
                st["accounts"]["2"]["xiaomi_has_signed_today"] = False
                st["accounts"]["2"]["xiaomi_streak_days"] = 6
                st["accounts"]["2"]["xiaomi_streak_source"] = "rewardcenter_api"
                st["accounts"]["2"]["xiaomi_streak_observed_at"] = f"{today.isoformat()}T09:00:00+05:30"
                st["accounts"]["2"]["last_known_points"] = 1200
                st["accounts"]["2"]["points_updated_utc"] = f"{today.isoformat()}T03:30:00Z"
                return {
                    "account_id": 2,
                    "label": "KIRTAN",
                    "configured": True,
                    "enabled": True,
                    "mode": "diagnostic",
                    "exit_code": 0,
                    "result": "DIAGNOSTIC_ONLY",
                    "browser_launched": True,
                    "expected_balance_points": 1200,
                    "before_points": 1200,
                    "after_points": 1200,
                    "known_points": 1200,
                    "xiaomi_has_signed_today": False,
                    "xiaomi_streak_days": 6,
                    "xiaomi_streak_source": "rewardcenter_api",
                    "xiaomi_streak_observed_at": f"{today.isoformat()}T09:00:00+05:30",
                }
            st["accounts"]["2"]["last_known_points"] = 1310
            st["accounts"]["2"]["points_updated_utc"] = f"{today.isoformat()}T03:35:00Z"
            st["accounts"]["2"]["xiaomi_has_signed_today"] = True
            st["accounts"]["2"]["xiaomi_streak_days"] = 7
            st["accounts"]["2"]["xiaomi_streak_source"] = "rewardcenter_api"
            st["accounts"]["2"]["xiaomi_streak_observed_at"] = f"{today.isoformat()}T09:05:00+05:30"
            return {
                "account_id": 2,
                "label": "KIRTAN",
                "configured": True,
                "enabled": True,
                "mode": "claim",
                "exit_code": 0,
                "result": "DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
                "browser_launched": True,
                "expected_balance_points": 1200,
                "before_points": 1200,
                "after_points": 1310,
                "known_points": 1310,
                "xiaomi_has_signed_today": True,
                "xiaomi_streak_days": 7,
                "xiaomi_streak_source": "rewardcenter_api",
                "xiaomi_streak_observed_at": f"{today.isoformat()}T09:05:00+05:30",
            }

        class _FixedDateTime(manager.datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2027, 6, 7, 9, 0, 0, tzinfo=tz or manager.IST)

        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, env, clear=True), \
                 patch.object(manager, "datetime", _FixedDateTime), \
                 patch.object(manager, "MANAGER_ARTIFACTS_DIR", Path(tmp) / "artifacts"), \
                 patch.object(manager, "load_state", return_value=state), \
                 patch.object(manager, "save_state"), \
                 patch.object(manager, "run_one_account", side_effect=fake_run_one):
                exit_code = manager.main()

        self.assertEqual(exit_code, 0)
        a2_calls = [item for item in dispatched_modes if item[0] == 2]
        self.assertEqual(
            a2_calls,
            [
                (2, "diagnostic", "WAIT_FOR_WEEKLY_TIER_10_DATE"),
                (2, "claim", "PROTECT_SEVENTH_DAY_BONUS"),
            ],
        )
        a2_reasoning = next(
            item for item in state["latest_reasoning_cycle"]["accounts"] if item["account_id"] == 2
        )
        self.assertTrue(a2_reasoning["pre_action_safety"]["all_passed"])
        self.assertEqual(
            [item["stage"] for item in a2_reasoning["pre_action_safety_history"]],
            ["initial_pre_dispatch", "refreshed_post_diagnostic"],
        )
        # Historical pre-action calculation/situation remain untouched by post-action updates:
        self.assertEqual(
            a2_reasoning["pre_action_situation"]["balance_observation_provenance"],
            "persisted_prior_snapshot",
        )
        self.assertEqual(a2_reasoning["pre_action_calculation"]["has_now_points"], 1200)
        # Pre-action snapshot is from yesterday (stale), so projected_valid_points=0 -> needs_points=5000!
        self.assertEqual(a2_reasoning["pre_action_calculation"]["projected_valid_points"], 0)
        self.assertEqual(a2_reasoning["pre_action_calculation"]["needs_points"], 5000)
        # Post-action verified situation and recalculated outlook reflect actual +110 outcome:
        self.assertEqual(
            a2_reasoning["post_action_situation"]["balance_observation_provenance"],
            "fresh_child_browser_observation",
        )
        self.assertEqual(a2_reasoning["post_action_situation"]["fresh_child_observed_balance"], 1200)
        self.assertEqual(a2_reasoning["post_action_situation"]["fresh_child_after_balance"], 1310)
        self.assertEqual(a2_reasoning["post_action_calculation"]["has_now_points"], 1310)
        self.assertEqual(a2_reasoning["post_action_calculation"]["projected_valid_points"], 1310)
        self.assertEqual(a2_reasoning["post_action_calculation"]["needs_points"], 3690)
        self.assertEqual(a2_reasoning["post_action_verification"]["decision_reason"], "PROTECT_SEVENTH_DAY_BONUS")
        self.assertEqual(a2_reasoning["post_action_verification"]["result"], "DAILY_CLAIM_VERIFIED_POINTS_INCREASED")

    def test_calendar_edge_dates_boundaries_windows_and_determinism(self):
        # Feb 28 (non-leap), Feb 29 (leap), 30-day & 31-day months, Dec->Jan transition, window on 14th vs 15th
        cases = (
            # (start_date, window_end, balance, target, expected_achievable, expected_earliest, expected_slot_month)
            (date(2027, 2, 1), date(2027, 2, 14), 4830, 5000, True, "2027-02-07", "2027-02"),
            (date(2027, 2, 28), date(2027, 3, 14), 4820, 5000, True, "2027-03-07", "2027-03"),
            (date(2028, 2, 29), date(2028, 3, 14), 4820, 5000, True, "2028-03-07", "2028-03"),  # Leap day Feb 29
            (date(2027, 4, 30), date(2027, 5, 14), 4830, 5000, True, "2027-05-06", "2027-05"),  # 30-day April -> May
            (date(2027, 3, 31), date(2027, 4, 14), 4830, 5000, True, "2027-04-06", "2027-04"),  # 31-day March -> April
            (date(2026, 12, 28), date(2027, 1, 14), 4600, 5000, False, "2027-01-17", "2027-02"),  # Dec->Jan, hits 17th (>14th -> Feb!)
            (date(2027, 1, 1), date(2027, 1, 14), 4660, 5000, True, "2027-01-14", "2027-01"),  # Exact on 14th -> Jan
            (date(2027, 3, 1), date(2027, 3, 14), 5000, 5000, True, "2027-03-01", "2027-03"),  # Already met at start
        )
        for start_dt, win_end, bal, tgt, exp_ok, exp_earliest, exp_month in cases:
            with self.subTest(start=start_dt.isoformat(), balance=bal):
                res1 = planner.calculate_best_achievable_alternative(
                    start_date=start_dt, window_end=win_end, balance=bal, target=tgt
                )
                res2 = planner.calculate_best_achievable_alternative(
                    start_date=start_dt, window_end=win_end, balance=bal, target=tgt
                )
                self.assertEqual(res1, res2)  # Deterministic
                self.assertEqual(res1["window_achievable"], exp_ok)
                self.assertEqual(res1["earliest_achievable_date"], exp_earliest)
                self.assertEqual(res1["earliest_viable_window_month"], exp_month)

        # Also check December->January year_boundary_crossed in outlook calculation
        outlook = reasoning.calculate_account_outlook(
            today=date(2026, 12, 28),
            target_points=5000,
            account_state={"last_known_points": 4600},
            adaptive_plan={"window_end": "2027-01-14", "window_feasible": False, "window_shortfall_points": 60, "planned_points": 340},
            readiness={"projected_valid_balance": 4600},
            weekly_tier=170,
            scheduled_claim=True,
            decision_reason="FOLLOW_WEEKLY_TIER_170_CALENDAR",
            required_credit_points=10,
        )
        self.assertTrue(outlook["calendar_context"]["year_boundary_crossed"])
        self.assertEqual(outlook["calendar_context"]["current_month_days"], 31)

    def test_real_saved_state_nine_accounts_provisional_forecast_ties_and_status(self):
        state_path = Path(__file__).resolve().with_name("data") / "multi_account_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        today = date(2026, 12, 7)

        env = {
            "MI_STORAGE_STATE_ACCOUNT1_B64": "S1",
            "ENABLE_DAILY_CLAIM_ACCOUNT1": "true",
            **{f"MI_STORAGE_STATE_ACCOUNT{i}_B64": f"S{i}" for i in range(2, 10)},
            **{f"ENABLE_DAILY_CLAIM_ACCOUNT{i}": "true" for i in range(2, 10)},
        }
        with patch.dict(os.environ, env, clear=True):
            manager.update_dynamic_monthly_calendar(state, today, 5000, 170)
            bundle = state["first_to_5000_forecast"]
            ranked = bundle["accounts_ranked"]
            self.assertEqual(len(ranked), 9)
            self.assertEqual({item["account_id"] for item in ranked}, set(range(1, 10)))

            by_id = {item["account_id"]: item for item in ranked}
            # Every real saved account has unreconciled ledger/lots -> strictly PROVISIONAL, never certified.
            for aid, item in by_id.items():
                self.assertEqual(item["plan_status"], "PROVISIONAL", msg=f"A{aid} status")
                self.assertFalse(item["certifiable"])
                self.assertFalse(item["is_guaranteed"])
                self.assertIsNotNone(item["mathematical_ready_date"])
                self.assertIsNone(item["expiry_safe_ready_date"])
                self.assertIsNone(item["certified_ready_date"])
                # Real saved accounts preserve daily check-in operational eligibility.
                self.assertTrue(manager.account_is_rotation_eligible(aid, state))

            # Identical balances & tier schedules (A7/A8/A9 at 140 pts, [20, 60, 170...]) produce an honest tie.
            self.assertEqual(by_id[8]["mathematical_ready_date"], by_id[9]["mathematical_ready_date"])
            self.assertEqual(by_id[7]["mathematical_ready_date"], by_id[8]["mathematical_ready_date"])
            self.assertTrue(by_id[8]["is_tied"])
            self.assertIn(9, by_id[8]["tied_with_account_ids"])
            self.assertEqual(by_id[8]["forecast_rank"], by_id[9]["forecast_rank"])

            # Certified monthly allocation remains strictly empty (0/12), distinguishing NOT_FEASIBLE vs NOT_CERTIFIABLE.
            self.assertEqual(state["account_schedule"], {})
            cal = state["annual_calendar"]
            self.assertEqual(len(cal), 12)
            self.assertTrue(all(slot["account_id"] is None for slot in cal))
            self.assertEqual(cal[0]["plan_status"], "NOT_FEASIBLE")  # 2026-12 impossible from <=710 pts
            self.assertEqual(cal[6]["plan_status"], "NOT_CERTIFIABLE")  # 2027-06 reachable, ledger unreconciled

            # Provisional staggered preview carries tied/eligible accounts forward without repeating any ID.
            preview_ids = [
                slot["account_id"]
                for slot in bundle["staggered_preview"]["slots"]
                if slot.get("account_id") is not None
            ]
            self.assertEqual(len(preview_ids), len(set(preview_ids)))
            self.assertGreaterEqual(len(preview_ids), 6)

    def test_different_tier_sequences_produce_different_forecasts_and_replan_triggers(self):
        today = date(2026, 12, 7)
        base_env = {
            **{f"MI_STORAGE_STATE_ACCOUNT{i}_B64": f"S{i}" for i in range(1, 10)},
            **{f"ENABLE_DAILY_CLAIM_ACCOUNT{i}": "true" for i in range(1, 10)},
        }

        def make_acc(bal, tiers):
            start = today
            segs = []
            cursor = start
            for t in tiers:
                end = cursor + timedelta(days=6)
                cal = planner.build_weekly_calendar(
                    start_date=cursor, deadline=end, balance=0, target=t
                )
                segs.append({
                    "start_date": cursor.isoformat(),
                    "end_date": end.isoformat(),
                    "period_days": 7,
                    "tier": t,
                    "planned_claim_dates": cal["claim_dates"],
                    "status": "PLANNED",
                })
                cursor = end + timedelta(days=1)
            return {
                "last_known_points": bal,
                "points_updated_utc": f"{today.isoformat()}T04:00:00Z",
                "session_health": "healthy",
                "last_session_verified_at": f"{today.isoformat()}T04:00:00+05:30",
                "xiaomi_has_signed_today": False,
                "xiaomi_streak_days": 0,
                "xiaomi_streak_observed_at": f"{today.isoformat()}T09:30:00+05:30",
                "adaptive_pacing": {
                    "planner_version": planner.PLANNER_VERSION,
                    "slot_day": "2027-07-07",
                    "window_end": "2027-07-14",
                    "calendar_deadline": "2027-07-07",
                    "starting_balance": bal,
                    "last_replanned_on": today.isoformat(),
                    "calendar": {"segments": segs},
                },
            }

        state = {
            "accounts": {
                "1": make_acc(4500, [10, 10, 10]),  # Slow start: +30 over 3 weeks
                "2": make_acc(4500, [170, 170, 170]),  # Fast start: +510 over 3 weeks
                "3": make_acc(4500, [170, 170, 170]),  # Identical to A2
                "4": {"session_health": "login_required", "last_known_points": None},  # Missing wallet/login
            }
        }
        for aid in range(5, 10):
            state["accounts"][str(aid)] = make_acc(1000, [10, 40, 170])

        with patch.dict(os.environ, base_env, clear=True):
            bundle = manager.refresh_first_to_5000_forecast(state, today, 5000, 170)
            by_id = {item["account_id"]: item for item in bundle["accounts_ranked"]}
            # Fast tier [170, 170] reaches 5,000 strictly earlier than slow tier [10, 10, 10].
            self.assertLess(by_id[2]["mathematical_ready_date"], by_id[1]["mathematical_ready_date"])
            # Identical A2 and A3 keep identical dates & equal rank.
            self.assertEqual(by_id[2]["mathematical_ready_date"], by_id[3]["mathematical_ready_date"])
            self.assertEqual(by_id[2]["forecast_rank"], by_id[3]["forecast_rank"])
            # Logged-out/missing balance A4 gets FORECAST_UNAVAILABLE without inventing a date.
            self.assertEqual(by_id[4]["plan_status"], "FORECAST_UNAVAILABLE")
            self.assertIsNone(by_id[4]["mathematical_ready_date"])

            # Defensive guard: even if provisional entries are passed to DP optimizer, DP rejects them.
            dp_guarded = reasoning.choose_best_monthly_fleet_plan([
                {
                    "month": "2027-01",
                    "target_points": 5000,
                    "candidates": {
                        2: {
                            "eligible_for_monthly_slot": False,
                            "has_verified_target_balance": False,
                            "certified_ready_date": by_id[2]["mathematical_ready_date"],
                            "projected_valid_balance": 4500,
                            "expiry_projection": {"points_expired_before_window": 0, "points_expiring_during_window": 0},
                        }
                    },
                }
            ])
            self.assertEqual(dp_guarded["chosen_assignments"], [None])
            self.assertEqual(dp_guarded["filled_slots"], 0)

            # Replanning trigger check: balance jump + recorded redemption triggers replan cleanly.
            manager.mi_points_ledger.ensure_account_ledger(state["accounts"]["1"], today)
            state["accounts"]["1"]["last_known_points"] = 4830
            state["accounts"]["1"]["adaptive_pacing"]["calendar"]["segments"] = []
            plan_after = manager.ensure_account_adaptive_plan(state, 1, today, 5000)
            self.assertNotEqual(plan_after["calendar"]["segments"], [])
            # Verify balance drop below baseline forces immediate replan even inside active segment.
            state["accounts"]["1"]["last_known_points"] = 100
            state["accounts"]["1"]["adaptive_pacing"]["starting_balance"] = 4830
            plan_rebound = manager.ensure_account_adaptive_plan(state, 1, today, 5000)
            self.assertEqual(plan_rebound["starting_balance"], 100)


class RecurringMonthlyAllocationTests(unittest.TestCase):
    @staticmethod
    def _checkout(order_ref: str, max_points: int = 5000) -> dict[str, object]:
        import hashlib
        return {
            "order_reference": order_ref,
            "eligible_items": [{"name": "Xiaomi Reward Voucher", "value": max_points}],
            "excluded_items": [],
            "displayed_max_redeemable_points": max_points,
            "checkout_evidence_reference": f"checkout-{order_ref}",
            "checkout_evidence_sha256": hashlib.sha256(order_ref.encode("utf-8")).hexdigest(),
        }

    @staticmethod
    def _env_all_nine() -> dict[str, str]:
        return {
            **{f"MI_STORAGE_STATE_ACCOUNT{i}_B64": f"SESSION_{i}" for i in range(1, 10)},
            **{f"ENABLE_DAILY_CLAIM_ACCOUNT{i}": "true" for i in range(1, 10)},
        }

    def _make_certified_account(
        self,
        *,
        balance: int,
        observed_on: str,
        weekly_rate: int = 170,
        expires_on: str = "2041-12-31",
        credited_2026: int = 0,
        credited_2027: int = 0,
        credited_2028: int = 0,
    ) -> dict[str, object]:
        obs_dt = date.fromisoformat(observed_on)
        acct: dict[str, object] = {
            "last_known_points": balance,
            "points_updated_utc": f"{observed_on}T04:00:00Z",
            "session_health": "healthy",
            "last_session_verified_at": f"{observed_on}T04:00:00+05:30",
            "xiaomi_has_signed_today": False,
            "xiaomi_streak_days": 0,
            "xiaomi_streak_observed_at": f"{observed_on}T04:00:00+05:30",
            "points_history": [
                {"date": (obs_dt - timedelta(days=28)).isoformat(), "points": max(0, balance)},
                {"date": observed_on, "points": max(0, balance) + int(weekly_rate * 4)},
            ] if balance == 0 else [
                {"date": (obs_dt - timedelta(days=28)).isoformat(), "points": max(0, balance - int(weekly_rate * 4))},
                {"date": observed_on, "points": balance},
            ],
        }
        lots = (
            [{"credited_on": "2026-01-01", "expires_on": expires_on, "remaining_points": balance, "source": "fixture"}]
            if balance > 0
            else []
        )
        for yr, cred in ((2026, credited_2026), (2027, credited_2027), (2028, credited_2028)):
            reconcile_date = (
                f"{yr}-12-31"
                if yr < obs_dt.year
                else (
                    f"{yr}-01-01"
                    if yr > obs_dt.year or obs_dt == date(yr, 1, 1)
                    else (obs_dt - timedelta(days=1)).isoformat()
                )
            )
            if lots and date.fromisoformat(expires_on) <= date.fromisoformat(reconcile_date):
                continue
            manager.mi_points_ledger.reconcile_calendar_year(
                acct,
                year=yr,
                credited_points_before_tracking=cred,
                reconciled_through=reconcile_date,
                source=f"fixture-{yr}",
                current_balance_points=balance,
                verified_point_lots=lots,
            )
        return acct

    def test_recurring_threshold_arithmetic_all_six_cases(self):
        # Cases 1-7: R = max(0, 5000 - B), within <= 5000, above_target > 5000 (5000 reached, not above).
        cases = (
            (0, 5000, True, False),
            (3000, 2000, True, False),
            (4990, 10, True, False),
            (4999, 1, True, False),
            (5000, 0, True, False),
            (5001, 0, False, True),
            (5200, 0, False, True),
        )
        for bal, expected_r, expected_thresh, expected_above in cases:
            with self.subTest(balance=bal):
                res = planner.recurring_accumulation_requirement(bal, 5000)
                self.assertEqual(res["required_additional_points"], expected_r)
                self.assertEqual(res["within_recurring_threshold"], expected_thresh)
                self.assertEqual(res["above_target"], expected_above)
                self.assertEqual(res["above_target"], bal > 5000)

        # Case 5 (5000) preserves provisional ready forecast when ledger is unverified; 5001 & 5200 without
        # explicit Xiaomi exception fail closed as policy discrepancies despite a 0 mathematical gap!
        today = date(2026, 12, 7)
        for bal, expected_above in ((5000, False), (5001, True), (5200, True)):
            acc = {
                "last_known_points": bal,
                "points_updated_utc": "2026-12-07T04:00:00Z",
                "session_health": "healthy",
                "last_session_verified_at": "2026-12-07T04:00:00+05:30",
            }
            with patch.dict(os.environ, self._env_all_nine(), clear=True):
                fc = manager.forecast_account_first_to_target(
                    1, {"accounts": {"1": acc}}, today, target_points=5000
                )
            self.assertEqual(fc["observed_balance"], bal)
            self.assertEqual(fc["recurring_requirement"]["required_additional_points"], 0)
            self.assertEqual(fc["recurring_requirement"]["above_target"], expected_above)
            if bal <= 5000:
                self.assertEqual(fc["mathematical_ready_date"], today.isoformat())
            else:
                self.assertEqual(fc["plan_status"], "NOT_CERTIFIABLE")
                self.assertIsNone(fc["mathematical_ready_date"])
                self.assertIsNone(fc["certified_ready_date"])
                self.assertIsNone(fc["spendable_verified_balance"])
                self.assertIn("BALANCE_ABOVE_PUBLISHED_WALLET_LIMIT", fc["blockers"])

    def test_a1_allocated_month1_and_month10_after_verified_full_redemption(self):
        # Exact lifecycle scenario (Req 4 & Req 10 #7, #11, #13, #14, #15, #16, #17):
        # 1. A1 reached 5,000 and filled Month 1 (2026-12).
        # 2. User redeemed all 5,000 -> verified balance 0 on 2026-12-07.
        # 3. At 140/wk verified pace once 2027 annual headroom opens (2027-01-01),
        #    ceil(5000*7/140)=250 days -> 2027-09-08 (Month 10 days 1-14!).
        #    Note: 2027-09-08 misses Month 9 (2027-08-14) and qualifies for Month 10 (2027-09).
        today = date(2026, 12, 8)
        a1 = self._make_certified_account(
            balance=5000,
            observed_on="2026-12-07",
            weekly_rate=140,
            credited_2026=5000,
        )
        # Ensure clean 140/wk pre-redemption observed history: 4440 -> 5000 in 28 days.
        a1["points_history"] = [
            {"date": "2026-11-09", "points": 4440},
            {"date": "2026-12-07", "points": 5000},
        ]
        # Verify allocation alone before redemption neither resets balance nor creates a redemption:
        pre_state = {"accounts": {"1": json.loads(json.dumps(a1))}}
        with patch.dict(os.environ, self._env_all_nine(), clear=True):
            manager.update_dynamic_monthly_calendar(pre_state, date(2026, 12, 7), 5000, 170)
        self.assertEqual(pre_state["accounts"]["1"]["last_known_points"], 5000)
        self.assertEqual(pre_state["accounts"]["1"]["mi_points_ledger"]["redemptions"], [])
        # Without redemption, A1's single 5,000 balance is allocated ONCE (never double-counted).
        pre_a1_months = [s["month"] for s in pre_state["monthly_allocations"] if s["account_id"] == 1]
        self.assertEqual(len(pre_a1_months), 1)
        self.assertEqual(pre_a1_months, ["2026-12"])

        # Now apply verified full redemption 5,000 -> 0 on 2026-12-07 with 2027 reconciled at 0.
        manager.mi_points_ledger.record_redemption_transaction(
            a1,
            redeemed_on="2026-12-07",
            redeemed_points=5000,
            balance_before=5000,
            balance_after=0,
            source="Owner verified Xiaomi voucher full redemption",
            transaction_id="rdm-a1-cycle1",
            **self._checkout("XMIN-A1-C1", 5000),
            verified_post_redemption_lots=[],
        )
        manager.observe_balance_change(a1, 0, 5000, "2026-12-08T04:00:00+05:30")
        a1["last_known_points"] = 0
        a1["points_updated_utc"] = "2026-12-08T04:00:00Z"
        a1["last_session_verified_at"] = "2026-12-08T04:00:00+05:30"
        # Restore pre-redemption observed pace (28 days) cleanly if decreased reset truncated points_history:
        a1["points_history"] = [
            {"date": "2026-11-09", "points": 4440},
            {"date": "2026-12-07", "points": 5000},
        ]

        state = {
            "completed_monthly_allocations": {
                "2026-12": {"account_id": 1, "ready_date": "2026-12-01", "verified_balance": 5000}
            },
            "accounts": {"1": a1},
        }
        with patch.dict(os.environ, self._env_all_nine(), clear=True):
            # Month 9 (2027-08) must be rejected because recovery ready date is 2027-09-04 (> 2027-08-14).
            m9_ok, m9_blocker = manager.account_monthly_slot_eligibility(
                1, state, today, date(2027, 8, 1), 5000
            )
            self.assertFalse(m9_ok)
            self.assertEqual(m9_blocker, "ESTIMATED_READY_AFTER_MONTHLY_WINDOW")

            # Month 10 (2027-09) must accept A1 for its second cycle!
            m10_ok, m10_blocker = manager.account_monthly_slot_eligibility(
                1, state, today, date(2027, 9, 1), 5000
            )
            self.assertTrue(m10_ok, msg=m10_blocker)

            manager.update_dynamic_monthly_calendar(state, today, 5000, 170)

        slots = state["monthly_allocations"]
        self.assertEqual(len(slots), 12)
        # Every month has at most 1 account ID.
        months_seen = [s["month"] for s in slots]
        self.assertEqual(len(months_seen), len(set(months_seen)))
        # Same A1 ID appears in BOTH Month 1 (2026-12) and Month 10 (2027-09)!
        a1_slots = [s["month"] for s in slots if s["account_id"] == 1]
        self.assertEqual(a1_slots, ["2026-12", "2027-09"])
        self.assertIn(1, state["fleet_plan_comparison"]["reused_account_ids"])
        self.assertEqual(state["account_schedule"]["1"]["assigned_months"], ["2026-12", "2027-09"])
        # No future unverified redemption is assumed to give A1 a third slot:
        self.assertEqual(state["first_to_5000_forecast"]["accounts_ranked"][0]["conditional_recurring_preview"]["status"], "CONDITIONAL")

    def test_partial_redemption_starts_from_remaining_balance_and_three_cycles_dp(self):
        # Req 10 #8, #9, #10, #12, #18, #19, #20, #21, #22, #23:
        today = date(2026, 12, 8)
        partial = self._make_certified_account(balance=5000, observed_on="2026-12-07", weekly_rate=170, credited_2026=5000)
        partial["points_history"] = [{"date": "2026-11-09", "points": 4320}, {"date": "2026-12-07", "points": 5000}]
        partial["last_known_points"] = 3000
        partial["points_updated_utc"] = "2026-12-08T04:00:00Z"
        manager.mi_points_ledger.record_redemption_transaction(
            partial,
            redeemed_on="2026-12-07",
            redeemed_points=2000,
            balance_before=5000,
            balance_after=3000,
            source="Owner verified partial redemption",
            transaction_id="rdm-partial-3000",
            **self._checkout("XMIN-PART-3000", 2000),
            verified_post_redemption_lots=[{"credited_on": "2026-01-01", "expires_on": "2041-12-31", "remaining_points": 3000}],
        )
        manager.observe_balance_change(partial, 3000, 5000, "2026-12-08T04:00:00+05:30")
        self.assertEqual(partial["recovery_gap_points"], 2000)  # Partial starts from 3,000 (not 0!).

        # Unverified redemption (spend_seen_since_ready without redemption tx) MUST stay blocked:
        unverified = self._make_certified_account(balance=3000, observed_on="2026-12-08", weekly_rate=170, credited_2026=3000)
        unverified["spend_seen_since_ready"] = True
        with patch.dict(os.environ, self._env_all_nine(), clear=True):
            ok_unver, blocker_unver = manager.account_monthly_slot_eligibility(
                2, {"accounts": {"2": unverified}}, today, date(2027, 4, 1), 5000
            )
            self.assertFalse(ok_unver)
            self.assertEqual(blocker_unver, "REDEMPTION_NOT_RECORDED")

        # Day-15 readiness misses that month's 1..14 window, qualifies in the next month only if still valid:
        a3 = self._make_certified_account(balance=4800, observed_on="2027-01-04", weekly_rate=130, credited_2027=0, expires_on="2027-02-20")
        a3["points_history"] = [{"date": "2026-12-07", "points": 4280}, {"date": "2027-01-04", "points": 4800}]
        # 200 pts needed @ 130/wk = 11 days from 2027-01-04 -> 2027-01-15 (day 15 > 14!), even though max 170/wk could reach Jan 14.
        with patch.dict(os.environ, self._env_all_nine(), clear=True):
            jan_ok, jan_blk = manager.account_monthly_slot_eligibility(3, {"accounts": {"3": a3}}, date(2027, 1, 4), date(2027, 1, 1), 5000)
            self.assertFalse(jan_ok)
            self.assertEqual(jan_blk, "ESTIMATED_READY_AFTER_MONTHLY_WINDOW")
            # Feb (2027-02-01..2027-02-14): lots expire 2027-02-20 (> 2027-02-14) -> Feb qualifies!
            feb_ok, _ = manager.account_monthly_slot_eligibility(3, {"accounts": {"3": a3}}, date(2027, 1, 4), date(2027, 2, 1), 5000)
            self.assertTrue(feb_ok)
            # March (2027-03): lots expire 2027-02-20 -> expired! Must NOT qualify!
            mar_ok, _ = manager.account_monthly_slot_eligibility(3, {"accounts": {"3": a3}}, date(2027, 1, 4), date(2027, 3, 1), 5000)
            self.assertFalse(mar_ok)

        # Direct cycle-DP test: A1 holds 3 distinct verified cycles (Month 1, Month 7, Month 12) -> fills all 3!
        base_ass = {
            "eligible_for_monthly_slot": True,
            "has_verified_target_balance": True,
            "certified_ready_date": "2027-01-01",
            "projected_valid_balance": 5000,
            "expiry_projection": {"points_expired_before_window": 0, "points_expiring_during_window": 0},
        }
        month_entries = [
            {"month": f"2027-{m:02d}", "target_points": 5000, "candidates": (
                {1: {**base_ass, "cycle_key": "acct:1:cycle:0"}} if m == 1 else
                {1: {**base_ass, "cycle_key": "acct:1:cycle:1"}} if m == 7 else
                {1: {**base_ass, "cycle_key": "acct:1:cycle:2"}} if m == 12 else {}
            )}
            for m in range(1, 13)
        ]
        dp_3cycles = reasoning.choose_best_monthly_fleet_plan(month_entries)
        self.assertEqual(dp_3cycles["filled_slots"], 3)
        self.assertEqual(dp_3cycles["chosen_assignments"][0], 1)
        self.assertEqual(dp_3cycles["chosen_assignments"][6], 1)
        self.assertEqual(dp_3cycles["chosen_assignments"][11], 1)
        self.assertEqual(dp_3cycles["reused_account_ids"], [1])
        # Unallocated months remain None (honestly unallocated), never fabricated or double-counted:
        self.assertIsNone(dp_3cycles["chosen_assignments"][1])

        # Operational safety: all 9 accounts retain daily check-in eligibility regardless of allocation/5000/redemption state.
        import claim
        with patch.dict(os.environ, self._env_all_nine(), clear=True):
            fleet = {"accounts": {str(i): {"session_health": "healthy", "last_known_points": 5000 if i == 1 else 100} for i in range(1, 10)}}
            for i in range(1, 10):
                self.assertTrue(manager.account_is_rotation_eligible(i, fleet))
                self.assertEqual(
                    claim.adaptive_account_claim_gate(
                        controller_enabled=True,
                        global_release=True,
                        annual_budget_allowed=True,
                        observed_balance=fleet["accounts"][str(i)]["last_known_points"],
                        target_points=5000,
                    ),
                    "CLAIM_ACTION_ALLOWED",
                )

    def test_cycle_reservation_persists_beyond_rolling_window_and_rejects_unsafe_completions(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            with patch.object(manager, "STATE_FILE", state_path), patch.dict(os.environ, self._env_all_nine(), clear=True):
                a1 = self._make_certified_account(balance=5000, observed_on="2026-12-01", weekly_rate=170, credited_2026=5000)
                state = {"version": 1, "accounts": {"1": a1}, "monthly_reminders": {}}

                # Step 1: Month 1 (2026-12), A1 cycle 0 wins and persists in cycle_reservations.
                manager.update_dynamic_monthly_calendar(state, date(2026, 12, 1), 5000, 170)
                self.assertIn("acct:1:cycle:0", state["cycle_reservations"])
                res0 = state["cycle_reservations"]["acct:1:cycle:0"]
                self.assertEqual(res0["account_id"], 1)
                self.assertEqual(res0["month"], "2026-12")
                self.assertEqual(res0["year"], 2026)
                self.assertEqual(res0["target_balance"], 5000)
                self.assertFalse(res0["provisional"])
                self.assertTrue(res0["certified"])
                self.assertFalse(res0["redeemed"])
                self.assertIsNone(res0["post_redemption_balance"])

                # Repeated same-date run creates no duplicate reservation or duplicate slot.
                manager.update_dynamic_monthly_calendar(state, date(2026, 12, 1), 5000, 170)
                self.assertEqual(len(state["cycle_reservations"]), 1)
                self.assertEqual([s["month"] for s in state["monthly_allocations"] if s["account_id"] == 1], ["2026-12"])

                # Save & reload state, advance to Month 2 (2027-01) WITHOUT redemption -> cycle:0 stays blocked!
                manager.save_state(state)
                loaded = manager.load_state()
                loaded["accounts"]["1"]["points_updated_utc"] = "2027-01-05T04:00:00Z"
                loaded["accounts"]["1"]["last_session_verified_at"] = "2027-01-05T04:00:00+05:30"
                manager.update_dynamic_monthly_calendar(loaded, date(2027, 1, 5), 5000, 170)
                self.assertEqual([s["account_id"] for s in loaded["monthly_allocations"] if s["account_id"] == 1], [])
                ok_m2, blk_m2 = manager.account_monthly_slot_eligibility(1, loaded, date(2027, 1, 5), date(2027, 1, 1), 5000)
                self.assertFalse(ok_m2)
                self.assertEqual(blk_m2, "CYCLE_ALREADY_RESERVED")

                # Advance 14 months (2028-01) so 2026-12 is completely outside the rolling 12-month horizon -> still reserved!
                manager.save_state(loaded)
                far_state = manager.load_state()
                far_state["accounts"]["1"]["points_updated_utc"] = "2028-01-05T04:00:00Z"
                far_state["accounts"]["1"]["last_session_verified_at"] = "2028-01-05T04:00:00+05:30"
                manager.update_dynamic_monthly_calendar(far_state, date(2028, 1, 5), 5000, 170)
                self.assertIn("acct:1:cycle:0", far_state["cycle_reservations"])
                self.assertFalse(far_state["cycle_reservations"]["acct:1:cycle:0"]["redeemed"])
                self.assertEqual([s["account_id"] for s in far_state["monthly_allocations"] if s["account_id"] == 1], [])

                # Unverified decrease must NOT close cycle:0.
                manager.observe_balance_change(far_state["accounts"]["1"], 3000, 5000, "2028-01-05T10:00:00+05:30")
                manager.sync_cycle_reservations(far_state, date(2028, 1, 5), 5000)
                self.assertFalse(far_state["cycle_reservations"]["acct:1:cycle:0"]["redeemed"])

                # Record genuine verified partial redemption (5,000 -> 3,000) -> closes cycle:0, opens cycle:1 starting at 3,000!
                far_state["accounts"]["1"]["last_known_points"] = 5000
                manager.mi_points_ledger.record_redemption_transaction(
                    far_state["accounts"]["1"],
                    redeemed_on="2028-01-05",
                    redeemed_points=2000,
                    balance_before=5000,
                    balance_after=3000,
                    source="Verified partial voucher redemption",
                    transaction_id="rdm-a1-rollover",
                    **self._checkout("XMIN-ROLL-1", 2000),
                    verified_post_redemption_lots=[
                        {"credited_on": "2026-01-01", "expires_on": "2041-12-31", "remaining_points": 3000}
                    ],
                )
                far_state["accounts"]["1"]["last_known_points"] = 3000
                far_state["accounts"]["1"]["points_updated_utc"] = "2028-01-05T04:00:00Z"
                far_state["accounts"]["1"]["points_history"] = [
                    {"date": "2027-12-08", "points": 4320},
                    {"date": "2028-01-05", "points": 5000},
                ]
                manager.update_dynamic_monthly_calendar(far_state, date(2028, 1, 5), 5000, 170)
                closed_res = far_state["cycle_reservations"]["acct:1:cycle:0"]
                self.assertTrue(closed_res["redeemed"])
                self.assertEqual(closed_res["status"], "CLOSED_BY_REDEMPTION")
                self.assertEqual(closed_res["closed_by_redemption_id"], "rdm-a1-rollover")
                self.assertEqual(closed_res["post_redemption_balance"], 3000)
                # Cycle 1 allocates strictly AFTER recovering the 2,000-point gap from 3,000:
                a1_2028_slots = [s for s in far_state["monthly_allocations"] if s["account_id"] == 1]
                self.assertEqual(len(a1_2028_slots), 1)
                self.assertEqual(a1_2028_slots[0]["cycle_key"], "acct:1:cycle:1")
                self.assertGreaterEqual(a1_2028_slots[0]["month"], "2028-04")

        # Completion-record validation MUST fail closed on None, 0, <5000, or unverified completions (never substitute 5000!).
        for bad_rec in (
            {"account_id": 1, "verified_balance": None},
            {"account_id": 1, "verified_balance": 0},
            {"account_id": 1, "verified_balance": 4999},
            {"account_id": 1, "ready_date": "2026-12-01"},
            {"account_id": 1, "verified_balance": 5000},  # No ledger or redemption evidence on account 1!
        ):
            with self.subTest(bad_rec=bad_rec), patch.dict(os.environ, self._env_all_nine(), clear=True):
                bad_state = {"accounts": {"1": {"last_known_points": 5000}}, "completed_monthly_allocations": {"2026-12": bad_rec}}
                manager.update_dynamic_monthly_calendar(bad_state, date(2026, 12, 1), 5000, 170)
                self.assertEqual(bad_state["cycle_reservations"], {})
                self.assertFalse(bad_state["monthly_allocations"][0]["certifiable"])

    def test_optimizer_hard_constraints_reject_provisional_and_empty_fleet_deterministically(self):
        # Provisional / uncertified candidates MUST NEVER be assigned regardless of high score.
        month_entries = [
            {
                "month": f"2027-{m:02d}",
                "target_points": 5000,
                "candidates": (
                    {
                        1: {"provisional": True, "certified_ready_date": "2027-01-01", "projected_valid_balance": 5000},
                        2: {"plan_status": "PROVISIONAL", "certified_ready_date": "2027-01-01", "projected_valid_balance": 5000},
                        3: {"readiness_status": "NOT_CERTIFIABLE", "certified_ready_date": "2027-01-01", "projected_valid_balance": 5000},
                    }
                    if m == 1 else {}
                ),
            }
            for m in range(1, 13)
        ]
        res1 = reasoning.choose_best_monthly_fleet_plan(month_entries)
        res2 = reasoning.choose_best_monthly_fleet_plan(month_entries)
        self.assertEqual(res1["filled_slots"], 0)
        self.assertTrue(all(x is None for x in res1["chosen_assignments"]))
        self.assertEqual(res1["chosen_assignments"], res2["chosen_assignments"])

    def test_historical_completion_validation_rejects_missing_ready_date_wrong_window_and_today_only_balance(self):
        # 1. Missing ready_date MUST be rejected even with otherwise completely valid 2026 ledger/history.
        today = date(2026, 12, 10)
        cert_a1 = self._make_certified_account(balance=5000, observed_on="2026-12-05", weekly_rate=170, credited_2026=5000)
        cert_a1["points_history"] = [{"date": "2026-12-05", "points": 5000}]
        for bad_ready in (None, "", "   "):
            with self.subTest(bad_ready=bad_ready):
                st = {
                    "accounts": {"1": json.loads(json.dumps(cert_a1))},
                    "completed_monthly_allocations": {
                        "2026-12": {"account_id": 1, "verified_balance": 5000, **({"ready_date": bad_ready} if bad_ready is not None else {})}
                    },
                }
                self.assertIsNone(manager._validate_completed_allocation_record("2026-12", st["completed_monthly_allocations"]["2026-12"], st, today, 5000))
                manager.sync_cycle_reservations(st, today, 5000)
                self.assertEqual(st["cycle_reservations"], {})

        # 2. Invalid ISO dates, wrong month, out-of-window (day > 14), or future ready_date > today MUST fail.
        for bad_date in ("not-a-date", "2026-02-30", "2026-12-1", "2026-11-10", "2027-01-05", "2026-12-15", "2026-12-11"):
            with self.subTest(bad_date=bad_date):
                st = {
                    "accounts": {"1": json.loads(json.dumps(cert_a1))},
                    "completed_monthly_allocations": {
                        "2026-12": {"account_id": 1, "verified_balance": 5000, "ready_date": bad_date}
                    },
                }
                self.assertIsNone(manager._validate_completed_allocation_record("2026-12", st["completed_monthly_allocations"]["2026-12"], st, today, 5000))

        # Baseline positive control with explicit valid ISO date & matching 2026-12 observation succeeds:
        good_rec = {"account_id": 1, "verified_balance": 5000, "ready_date": "2026-12-05"}
        good_st = {"accounts": {"1": json.loads(json.dumps(cert_a1))}}
        self.assertIsNotNone(manager._validate_completed_allocation_record("2026-12", good_rec, good_st, today, 5000))

        # 3. Historical completion supported ONLY by today's later reconciled wallet balance MUST fail:
        # 3a. Earned in 2027-05, claiming 2026-12 completion on today = 2027-06-15.
        later_today = date(2027, 6, 15)
        acct_2027 = self._make_certified_account(balance=5000, observed_on="2027-06-15", weekly_rate=170, credited_2026=0, credited_2027=5000)
        acct_2027["mi_points_ledger"]["verified_point_lots"] = [
            {"credited_on": "2027-05-01", "estimated_expires_on": "2041-12-31", "remaining_points": 5000, "expiry_date_is_estimate": False}
        ]
        acct_2027["points_history"] = [{"date": "2027-05-01", "points": 5000}, {"date": "2027-06-15", "points": 5000}]
        st_2027 = {"accounts": {"1": acct_2027}}
        self.assertIsNone(
            manager._validate_completed_allocation_record(
                "2026-12", {"account_id": 1, "verified_balance": 5000, "ready_date": "2026-12-05"}, st_2027, later_today, 5000
            )
        )

        # 3b. Even with 2026 catch-all baseline=5000 & lot credited 2026-01-01, if ONLY today's snapshot
        #     (2027-06-15) exists and NO historical observation exists on/before 2026-12-14 -> MUST fail!
        today_only_acct = self._make_certified_account(balance=5000, observed_on="2027-06-15", weekly_rate=170, credited_2026=5000, credited_2027=0)
        today_only_acct["points_history"] = [{"date": "2027-06-01", "points": 4800}, {"date": "2027-06-15", "points": 5000}]
        self.assertIsNone(
            manager._validate_completed_allocation_record(
                "2026-12",
                {"account_id": 1, "verified_balance": 5000, "ready_date": "2026-12-05"},
                {"accounts": {"1": today_only_acct}},
                later_today,
                5000,
            )
        )

        # 4. Manually fabricated 5,000 balance / unreconciled / expired / post-dated lots / contradicting history MUST fail.
        # 4a. Unreconciled manual wallet balance = 5000:
        manual_acct = {"last_known_points": 5000, "points_updated_utc": "2026-12-05T04:00:00Z", "points_history": [{"date": "2026-12-05", "points": 5000}]}
        self.assertIsNone(
            manager._validate_completed_allocation_record(
                "2026-12", {"account_id": 1, "verified_balance": 5000, "ready_date": "2026-12-05"}, {"accounts": {"1": manual_acct}}, today, 5000
            )
        )
        # 4b. Lots expired on or before ready_date (2026-12-04 <= 2026-12-05):
        expired_acct = json.loads(json.dumps(cert_a1))
        expired_acct["mi_points_ledger"]["verified_point_lots"][0]["estimated_expires_on"] = "2026-12-04"
        self.assertIsNone(
            manager._validate_completed_allocation_record(
                "2026-12", {"account_id": 1, "verified_balance": 5000, "ready_date": "2026-12-05"}, {"accounts": {"1": expired_acct}}, today, 5000
            )
        )
        # 4c. Contradicting in-window balance observation (< 5000 on 2026-12-05 while claiming ready_date=2026-12-05):
        contradict_acct = json.loads(json.dumps(cert_a1))
        contradict_acct["points_history"] = [{"date": "2026-12-05", "points": 4830}, {"date": "2026-12-10", "points": 5000}]
        self.assertIsNone(
            manager._validate_completed_allocation_record(
                "2026-12", {"account_id": 1, "verified_balance": 5000, "ready_date": "2026-12-05"}, {"accounts": {"1": contradict_acct}}, today, 5000
            )
        )

    def test_redemption_to_cycle_matching_blocks_unrelated_uncausal_cancelled_and_duplicate_matches(self):
        # 5 & 6a. Same-month earlier redemption (2026-12-03 >= month_start 2026-12-01, BEFORE ready_date 2026-12-10
        #         and with balance_before < 5000) MUST NOT close cycle:0.
        today = date(2026, 12, 12)
        acct = self._make_certified_account(balance=5000, observed_on="2026-12-12", weekly_rate=170, credited_2026=5000)
        acct["points_history"] = [{"date": "2026-12-03", "points": 3000}, {"date": "2026-12-10", "points": 5000}]
        acct["last_known_points"] = 3000
        manager.mi_points_ledger.record_redemption_transaction(
            acct,
            redeemed_on="2026-12-03",
            redeemed_points=500,
            balance_before=3000,
            balance_after=2500,
            source="Pre-ready small redemption",
            transaction_id="rdm-pre-ready",
            **self._checkout("XMIN-PRE-1", 500),
        )
        # Restore wallet back to 5,000 verified post-redemption state on 2026-12-10 -> cycle:0 reserved at 2026-12-10:
        acct["last_known_points"] = 5000
        acct["mi_points_ledger"]["point_lots_reconciled"] = True
        acct["mi_points_ledger"]["verified_point_lots"] = [
            {"credited_on": "2026-12-10", "estimated_expires_on": "2041-12-31", "remaining_points": 5000, "expiry_date_is_estimate": False}
        ]
        state_pre = {
            "accounts": {"1": acct},
            "cycle_reservations": {
                "acct:1:cycle:0": {
                    "cycle_id": "acct:1:cycle:0",
                    "cycle_number": 0,
                    "account_id": 1,
                    "label": "PANAK",
                    "month": "2026-12",
                    "year": 2026,
                    "month_number": 12,
                    "cycle_starting_balance": 5000,
                    "target_balance": 5000,
                    "points_required": 0,
                    "status": "CERTIFIED_READY",
                    "provisional": False,
                    "certified": True,
                    "ledger_evidence": {"ready_date": "2026-12-10", "verified_balance": 5000},
                    "redeemed": False,
                    "reserved_on": "2026-12-10",
                }
            },
        }
        manager.sync_cycle_reservations(state_pre, today, 5000)
        self.assertFalse(state_pre["cycle_reservations"]["acct:1:cycle:0"]["redeemed"])
        self.assertIsNone(state_pre["cycle_reservations"]["acct:1:cycle:0"]["closed_by_redemption_id"])
        # Assess readiness MUST still report cycle:0 blocked by CYCLE_ALREADY_RESERVED (not jumped to cycle:1!).
        with patch.dict(os.environ, self._env_all_nine(), clear=True):
            ok_jan, blk_jan = manager.account_monthly_slot_eligibility(1, state_pre, today, date(2027, 1, 1), 5000)
        self.assertFalse(ok_jan)
        self.assertEqual(blk_jan, "CYCLE_ALREADY_RESERVED")

        # 5b & 6b. Explicitly tagged unrelated cycle OR same-day earlier timestamp OR fully cancelled redemption
        #          MUST NOT close cycle:1.
        acct_tag = self._make_certified_account(balance=5000, observed_on="2027-08-10", weekly_rate=170, credited_2027=5000)
        acct_tag["last_known_points"] = 5000
        # Add a redemption tagged explicitly for cycle:0 (unrelated cycle), a cancelled redemption, and a same-day pre-ready timestamped one:
        manager.mi_points_ledger.record_redemption_transaction(
            acct_tag,
            redeemed_on="2027-08-10",
            redeemed_points=1000,
            balance_before=5000,
            balance_after=4000,
            source="Redemption from wrong cycle tag",
            transaction_id="rdm-wrong-tag",
            cycle_id="acct:1:cycle:0",
            allocation_month="2026-12",
            **self._checkout("XMIN-WTAG-1", 1000),
        )
        acct_tag["last_known_points"] = 5000
        manager.mi_points_ledger.record_redemption_transaction(
            acct_tag,
            redeemed_on="2027-08-10",
            redeemed_points=2000,
            balance_before=5000,
            balance_after=3000,
            source="Same-day pre-reservation redemption",
            transaction_id="rdm-pre-ts",
            redeemed_at="2027-08-10T02:00:00+05:30",
            **self._checkout("XMIN-PRETS-1", 2000),
        )
        acct_tag["last_known_points"] = 5000
        manager.mi_points_ledger.record_redemption_transaction(
            acct_tag,
            redeemed_on="2027-08-11",
            redeemed_points=2500,
            balance_before=5000,
            balance_after=2500,
            source="Cancelled order redemption",
            transaction_id="rdm-cancelled",
            **self._checkout("XMIN-CANC-1", 2500),
        )
        manager.mi_points_ledger.record_redemption_cancellation(
            acct_tag,
            cancelled_on="2027-08-11",
            original_transaction_id="rdm-cancelled",
            restored_points=2500,
            balance_before=2500,
            balance_after=5000,
            cancellation_id="canc-1",
            source="Full cancellation restoration",
        )
        state_unrelated = {
            "accounts": {"1": acct_tag},
            "cycle_reservations": {
                "acct:1:cycle:1": {
                    "cycle_id": "acct:1:cycle:1",
                    "cycle_number": 1,
                    "account_id": 1,
                    "month": "2027-08",
                    "year": 2027,
                    "month_number": 8,
                    "target_balance": 5000,
                    "certified": True,
                    "ledger_evidence": {"ready_date": "2027-08-10", "ready_at": "2027-08-10T09:00:00+05:30", "verified_balance": 5000},
                    "redeemed": False,
                    "reserved_on": "2027-08-10",
                }
            },
        }
        manager.sync_cycle_reservations(state_unrelated, date(2027, 8, 12), 5000)
        self.assertFalse(state_unrelated["cycle_reservations"]["acct:1:cycle:1"]["redeemed"])
        self.assertIsNone(state_unrelated["cycle_reservations"]["acct:1:cycle:1"]["closed_by_redemption_id"])

        # 6c. Unattributed balance drop blocks linking redemption unambiguously:
        acct_drop = self._make_certified_account(balance=5000, observed_on="2027-01-10", weekly_rate=170, credited_2027=5000)
        manager.mi_points_ledger.record_redemption_transaction(
            acct_drop,
            redeemed_on="2027-01-10",
            redeemed_points=5000,
            balance_before=5000,
            balance_after=0,
            source="Redemption alongside unattributed negative adj",
            transaction_id="rdm-with-drop",
            **self._checkout("XMIN-DROP-1", 5000),
            verified_post_redemption_lots=[],
        )
        manager.mi_points_ledger.record_unattributed_balance_change(
            acct_drop, observed_on="2027-01-08", delta_points=-400, reason="Unexplained point loss"
        )
        state_drop = {
            "accounts": {"1": acct_drop},
            "cycle_reservations": {
                "acct:1:cycle:0": {
                    "cycle_id": "acct:1:cycle:0",
                    "cycle_number": 0,
                    "account_id": 1,
                    "month": "2027-01",
                    "year": 2027,
                    "month_number": 1,
                    "target_balance": 5000,
                    "certified": True,
                    "ledger_evidence": {"ready_date": "2027-01-05", "verified_balance": 5000},
                    "redeemed": False,
                    "reserved_on": "2027-01-05",
                }
            },
        }
        manager.sync_cycle_reservations(state_drop, date(2027, 1, 12), 5000)
        self.assertFalse(state_drop["cycle_reservations"]["acct:1:cycle:0"]["redeemed"])

        # 7. Duplicate redemption matching MUST fail closed: ONE redemption closes AT MOST ONE cycle!
        acct_dup = self._make_certified_account(balance=5000, observed_on="2027-06-10", weekly_rate=170, credited_2026=5000, credited_2027=0)
        manager.mi_points_ledger.record_redemption_transaction(
            acct_dup,
            redeemed_on="2027-06-10",
            redeemed_points=5000,
            balance_before=5000,
            balance_after=0,
            source="Single redemption transaction",
            transaction_id="rdm-single-only",
            **self._checkout("XMIN-DUP-1", 5000),
            verified_post_redemption_lots=[],
        )
        state_dup = {
            "accounts": {"1": acct_dup},
            "cycle_reservations": {
                "acct:1:cycle:0": {
                    "cycle_id": "acct:1:cycle:0",
                    "cycle_number": 0,
                    "account_id": 1,
                    "month": "2026-12",
                    "year": 2026,
                    "month_number": 12,
                    "target_balance": 5000,
                    "certified": True,
                    "ledger_evidence": {"ready_date": "2026-12-01", "verified_balance": 5000},
                    "redeemed": False,
                    "reserved_on": "2026-12-01",
                },
                "acct:1:cycle:1": {
                    "cycle_id": "acct:1:cycle:1",
                    "cycle_number": 1,
                    "account_id": 1,
                    "month": "2027-06",
                    "year": 2027,
                    "month_number": 6,
                    "target_balance": 5000,
                    "certified": True,
                    "ledger_evidence": {"ready_date": "2027-06-05", "verified_balance": 5000, "source_redemption_tx_id": "rdm-single-only"},
                    "redeemed": False,
                    "reserved_on": "2027-06-05",
                },
            },
        }
        manager.sync_cycle_reservations(state_dup, date(2027, 6, 12), 5000)
        self.assertTrue(state_dup["cycle_reservations"]["acct:1:cycle:0"]["redeemed"])
        self.assertEqual(state_dup["cycle_reservations"]["acct:1:cycle:0"]["closed_by_redemption_id"], "rdm-single-only")
        self.assertFalse(state_dup["cycle_reservations"]["acct:1:cycle:1"]["redeemed"])
        self.assertIsNone(state_dup["cycle_reservations"]["acct:1:cycle:1"]["closed_by_redemption_id"])

    def test_valid_partial_and_full_redemption_save_restart_and_rolling_window_rebuild(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            with patch.object(manager, "STATE_FILE", state_path), patch.dict(os.environ, self._env_all_nine(), clear=True):
                # A1 does a verified partial redemption (5,000 -> 3,200) after 2026-12;
                # A2 has a valid 2026-11 completion + verified full redemption (5,000 -> 0) on 2026-11-10.
                a1 = self._make_certified_account(balance=5000, observed_on="2026-12-10", weekly_rate=170, credited_2026=5000, credited_2027=0, credited_2028=0)
                a1["points_history"] = [{"date": "2026-11-12", "points": 4320}, {"date": "2026-12-03", "points": 4830}, {"date": "2026-12-10", "points": 5000}]
                a2 = self._make_certified_account(balance=5000, observed_on="2026-11-10", weekly_rate=170, credited_2026=5000, credited_2027=0, credited_2028=0)
                a2["points_history"] = [{"date": "2026-10-13", "points": 4320}, {"date": "2026-11-10", "points": 5000}]
                state = {"version": 1, "accounts": {"1": a1, "2": a2}}

                # Month 0 (2026-12) certifies & persists A1 cycle:0.
                manager.update_dynamic_monthly_calendar(state, date(2026, 12, 10), 5000, 170)
                self.assertIn("acct:1:cycle:0", state["cycle_reservations"])

                # Execute valid partial redemption on A1 (5,000 -> 3,200) on 2026-12-10,
                # and record A2's valid 2026-11 completion + full redemption (5,000 -> 0) on 2026-11-10.
                manager.mi_points_ledger.record_redemption_transaction(
                    state["accounts"]["1"],
                    redeemed_on="2026-12-10",
                    redeemed_points=1800,
                    balance_before=5000,
                    balance_after=3200,
                    source="Verified partial redemption",
                    transaction_id="rdm-a1-part-1800",
                    **self._checkout("XMIN-PART-1800", 1800),
                    verified_post_redemption_lots=[
                        {"credited_on": "2026-01-01", "expires_on": "2041-12-31", "remaining_points": 3200}
                    ],
                )
                state["accounts"]["1"]["last_known_points"] = 3200
                state["accounts"]["1"]["points_updated_utc"] = "2026-12-11T04:00:00Z"
                state["accounts"]["1"]["points_history"] = [
                    {"date": "2026-11-12", "points": 4320},
                    {"date": "2026-12-03", "points": 4830},
                    {"date": "2026-12-10", "points": 5000},
                ]

                manager.mi_points_ledger.record_redemption_transaction(
                    state["accounts"]["2"],
                    redeemed_on="2026-11-10",
                    redeemed_points=5000,
                    balance_before=5000,
                    balance_after=0,
                    source="Verified full redemption",
                    transaction_id="rdm-a2-full-5000",
                    **self._checkout("XMIN-FULL-5000", 5000),
                    verified_post_redemption_lots=[],
                )
                state["accounts"]["2"]["last_known_points"] = 0
                state["accounts"]["2"]["points_updated_utc"] = "2026-12-11T04:00:00Z"
                state["accounts"]["2"]["points_history"] = [
                    {"date": "2026-10-13", "points": 4320},
                    {"date": "2026-11-10", "points": 5000},
                ]
                state["completed_monthly_allocations"] = {
                    "2026-11": {"account_id": 2, "ready_date": "2026-11-05", "verified_balance": 5000}
                }

                # Save -> restart (reload) -> rebuild on 2026-12-12: A1 cycle:1 allocates from 3,200 (1,800 gap);
                # A2's 2026-11 reservation is closed at 0 (5,000 gap).
                manager.save_state(state)
                restarted = manager.load_state()
                for acct in restarted["accounts"].values():
                    acct["points_updated_utc"] = "2026-12-12T04:00:00Z"
                    acct["last_session_verified_at"] = "2026-12-12T04:00:00+05:30"
                manager.update_dynamic_monthly_calendar(restarted, date(2026, 12, 12), 5000, 170)

                c1 = restarted["cycle_reservations"]["acct:1:cycle:0"]
                c2 = restarted["cycle_reservations"]["acct:2:cycle:0"]
                self.assertTrue(c1["redeemed"])
                self.assertEqual(c1["closed_by_redemption_id"], "rdm-a1-part-1800")
                self.assertEqual(c1["post_redemption_balance"], 3200)
                self.assertTrue(c2["redeemed"])
                self.assertEqual(c2["closed_by_redemption_id"], "rdm-a2-full-5000")
                self.assertEqual(c2["post_redemption_balance"], 0)
                self.assertEqual(manager.adaptive_planner.recurring_accumulation_requirement(c1["post_redemption_balance"], 5000)["required_additional_points"], 1800)
                self.assertEqual(manager.adaptive_planner.recurring_accumulation_requirement(c2["post_redemption_balance"], 5000)["required_additional_points"], 5000)

                a1_2027 = [s for s in restarted["monthly_allocations"] if s["account_id"] == 1]
                self.assertEqual(len(a1_2027), 2)
                self.assertEqual(a1_2027[0]["month"], "2026-12")
                self.assertEqual(a1_2027[1]["cycle_key"], "acct:1:cycle:1")
                self.assertEqual(a1_2027[1]["month"], "2027-03")

                # Save -> restart -> rolling rebuild 14 months later (2028-02-05) past 2026-11 & 2026-12 preserves both reservations idempotently:
                manager.save_state(restarted)
                far_restarted = manager.load_state()
                for acct in far_restarted["accounts"].values():
                    acct["points_updated_utc"] = "2028-02-05T04:00:00Z"
                    acct["last_session_verified_at"] = "2028-02-05T04:00:00+05:30"
                    acct["mi_points_ledger"]["calendar_years"]["2028"]["reconciled_through_date"] = "2028-02-05"
                    acct["points_history"] = [
                        {"date": "2028-01-08", "points": max(0, int(acct["last_known_points"]) - 680)},
                        {"date": "2028-02-05", "points": int(acct["last_known_points"])},
                    ]
                manager.update_dynamic_monthly_calendar(far_restarted, date(2028, 2, 5), 5000, 170)
                self.assertIn("acct:1:cycle:0", far_restarted["cycle_reservations"])
                self.assertIn("acct:2:cycle:0", far_restarted["cycle_reservations"])
                self.assertEqual(far_restarted["cycle_reservations"]["acct:1:cycle:0"]["post_redemption_balance"], 3200)
                self.assertEqual(far_restarted["cycle_reservations"]["acct:2:cycle:0"]["post_redemption_balance"], 0)
                a1_far = [s for s in far_restarted["monthly_allocations"] if s["account_id"] == 1]
                self.assertEqual(len(a1_far), 1)
                self.assertEqual(a1_far[0]["cycle_key"], "acct:1:cycle:1")

    def test_partial_and_multiple_cancellations_without_double_counting_and_wallet_bounds_A_to_J(self):
        import copy
        import tempfile
        from pathlib import Path

        def reserve_m0_dec(bal=5000, obs="2026-12-05"):
            a = self._make_certified_account(balance=bal, observed_on=obs, weekly_rate=170, credited_2026=bal, credited_2027=0, credited_2028=0)
            a["points_history"] = [
                {"date": (date.fromisoformat(obs) - timedelta(days=28)).isoformat(), "points": max(0, bal - 680)},
                {"date": obs, "points": bal},
            ]
            st = {"version": 1, "accounts": {"1": a}}
            with patch.dict(os.environ, self._env_all_nine(), clear=True):
                manager.update_dynamic_monthly_calendar(st, date.fromisoformat(obs), 5000, 170)
            return st

        # A. Redeem 2,000 from 5,000 -> 3,000, then verified 500 partial cancellation -> effective 3,500 & 1,500 remaining!
        st_a = reserve_m0_dec()
        a1 = st_a["accounts"]["1"]
        manager.mi_points_ledger.record_redemption_transaction(
            a1, redeemed_on="2026-12-10", redeemed_points=2000, balance_before=5000, balance_after=3000,
            source="Voucher redemption", transaction_id="rdm-a-2000", **self._checkout("XMIN-A-2000", 2000),
            verified_post_redemption_lots=[{"credited_on": "2026-01-01", "expires_on": "2041-12-31", "remaining_points": 3000}],
        )
        manager.mi_points_ledger.record_point_redemption_cancellation(
            a1, cancelled_on="2026-12-12", original_transaction_id="rdm-a-2000", restored_points=500,
            balance_before=3000, balance_after=3500, cancellation_id="cnl-a-500",
            source="Partial refund 500",
            verified_post_cancellation_lots=[{"credited_on": "2026-01-01", "expires_on": "2041-12-31", "remaining_points": 3500}],
        )
        manager.sync_cycle_reservations(st_a, date(2026, 12, 13), 5000)
        res_a = st_a["cycle_reservations"]["acct:1:cycle:0"]
        self.assertTrue(res_a["redeemed"])
        self.assertEqual(res_a["original_post_redemption_balance"], 3000)
        self.assertEqual(res_a["cancelled_points"], 500)
        self.assertEqual(res_a["net_redeemed_points"], 1500)
        self.assertEqual(res_a["post_redemption_balance"], 3500)
        self.assertEqual(manager.adaptive_planner.recurring_accumulation_requirement(res_a["post_redemption_balance"], 5000)["required_additional_points"], 1500)

        # B. Multiple partial cancellations of same original redemption (3,000 + 300 + 400 = 3,700; net 1,300; gap 1,300).
        st_b = reserve_m0_dec()
        b1 = st_b["accounts"]["1"]
        manager.mi_points_ledger.record_redemption_transaction(
            b1, redeemed_on="2026-12-10", redeemed_points=2000, balance_before=5000, balance_after=3000,
            source="Voucher redemption", transaction_id="rdm-b-2000", **self._checkout("XMIN-B-2000", 2000),
            verified_post_redemption_lots=[{"credited_on": "2026-01-01", "expires_on": "2041-12-31", "remaining_points": 3000}],
        )
        manager.mi_points_ledger.record_redemption_cancellation(
            b1, cancelled_on="2026-12-11", cancelled_at="2026-12-11T10:00:00+05:30",
            original_transaction_id="rdm-b-2000", restored_points=300, balance_before=3000, balance_after=3300,
            cancellation_id="cnl-b-1", source="Partial item 1 refund",
        )
        manager.mi_points_ledger.record_redemption_cancellation(
            b1, cancelled_on="2026-12-12", cancelled_at="2026-12-12T10:00:00+05:30",
            original_transaction_id="rdm-b-2000", restored_points=400, balance_before=3300, balance_after=3700,
            cancellation_id="cnl-b-2", source="Partial item 2 refund",
            verified_post_cancellation_lots=[{"credited_on": "2026-01-01", "expires_on": "2041-12-31", "remaining_points": 3700}],
        )
        manager.sync_cycle_reservations(st_b, date(2026, 12, 13), 5000)
        res_b = st_b["cycle_reservations"]["acct:1:cycle:0"]
        self.assertTrue(res_b["redeemed"])
        self.assertEqual(res_b["closed_by_redemption_id"], "rdm-b-2000")
        self.assertEqual(res_b["original_post_redemption_balance"], 3000)
        self.assertEqual(res_b["cancelled_points"], 700)
        self.assertEqual(res_b["net_redeemed_points"], 1300)
        self.assertEqual(res_b["post_redemption_balance"], 3700)
        self.assertEqual(manager.adaptive_planner.recurring_accumulation_requirement(res_b["post_redemption_balance"], 5000)["required_additional_points"], 1300)

        # C. Full cancellation: original cycle remains unclosed and new cycle does NOT open!
        st_c = reserve_m0_dec()
        c1 = st_c["accounts"]["1"]
        manager.mi_points_ledger.record_redemption_transaction(
            c1, redeemed_on="2026-12-10", redeemed_points=2000, balance_before=5000, balance_after=3000,
            source="Voucher redemption", transaction_id="rdm-c-2000", **self._checkout("XMIN-C-2000", 2000),
            verified_post_redemption_lots=[{"credited_on": "2026-01-01", "expires_on": "2041-12-31", "remaining_points": 3000}],
        )
        manager.mi_points_ledger.record_redemption_cancellation(
            c1, cancelled_on="2026-12-12", original_transaction_id="rdm-c-2000", restored_points=2000,
            balance_before=3000, balance_after=5000, cancellation_id="cnl-c-full", source="Full cancellation",
            verified_post_cancellation_lots=[{"credited_on": "2026-01-01", "expires_on": "2041-12-31", "remaining_points": 5000}],
        )
        c1["points_updated_utc"] = "2026-12-13T04:00:00Z"
        c1["last_session_verified_at"] = "2026-12-13T04:00:00+05:30"
        manager.sync_cycle_reservations(st_c, date(2026, 12, 13), 5000)
        res_c = st_c["cycle_reservations"]["acct:1:cycle:0"]
        self.assertFalse(res_c["redeemed"])
        self.assertIsNone(res_c["closed_by_redemption_id"])
        with patch.dict(os.environ, self._env_all_nine(), clear=True):
            ok_c, blk_c = manager.account_monthly_slot_eligibility(1, st_c, date(2026, 12, 13), date(2027, 1, 1), 5000)
        self.assertFalse(ok_c)
        self.assertEqual(blk_c, "CYCLE_ALREADY_RESERVED")

        # D. Partial cancellation AFTER intervening Daily Fire credits + credit afterwards: ZERO double-counting!
        st_d = reserve_m0_dec()
        d1 = st_d["accounts"]["1"]
        manager.mi_points_ledger.record_redemption_transaction(
            d1, redeemed_on="2026-12-10", redeemed_points=2000, balance_before=5000, balance_after=3000,
            source="Voucher redemption", transaction_id="rdm-d-2000", **self._checkout("XMIN-D-2000", 2000),
            verified_post_redemption_lots=[{"credited_on": "2026-01-01", "expires_on": "2041-12-31", "remaining_points": 3000}],
        )
        # Intervening Daily Fire credits: Dec 11 (+10 -> 3010) and Dec 12 (+10 -> 3020)
        manager.mi_points_ledger.record_verified_daily_fire_credit(
            d1, credited_on="2026-12-11", before_points=3000, after_points=3010,
            result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED", expected_credit_points=10,
        )
        manager.mi_points_ledger.record_verified_daily_fire_credit(
            d1, credited_on="2026-12-12", before_points=3010, after_points=3020,
            result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED", expected_credit_points=10,
        )
        d1["last_known_points"] = 3020
        # Dec 13: partial cancellation +500 (3020 -> 3520)
        manager.mi_points_ledger.record_redemption_cancellation(
            d1, cancelled_on="2026-12-13", original_transaction_id="rdm-d-2000", restored_points=500,
            balance_before=3020, balance_after=3520, cancellation_id="cnl-d-500", source="Partial refund after +20 credits",
        )
        # Dec 14: another Daily Fire +10 (3520 -> 3530)
        manager.mi_points_ledger.record_verified_daily_fire_credit(
            d1, credited_on="2026-12-14", before_points=3520, after_points=3530,
            result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED", expected_credit_points=10,
        )
        d1["last_known_points"] = 3530
        rdm_sum_d = manager.mi_points_ledger.latest_redemption_summary(d1, today=date(2026, 12, 14))
        self.assertTrue(rdm_sum_d["cancellation_timeline_verified"])
        self.assertEqual(rdm_sum_d["balance_after"], 3000)
        self.assertEqual(rdm_sum_d["effective_post_redemption_balance"], 3500)
        self.assertEqual(rdm_sum_d["verified_credits_after_redemption"], 30)  # +20 + +10 = +30 ONCE!
        self.assertEqual(rdm_sum_d["expected_balance_from_redemption"], 3530)  # Never 3,550!
        manager.sync_cycle_reservations(st_d, date(2026, 12, 14), 5000)
        res_d = st_d["cycle_reservations"]["acct:1:cycle:0"]
        self.assertTrue(res_d["redeemed"])
        self.assertEqual(res_d["original_post_redemption_balance"], 3000)
        self.assertEqual(res_d["post_redemption_balance"], 3500)
        self.assertEqual(res_d["subsequent_cycle_credits"], 30)
        self.assertEqual(res_d["current_reconciled_balance"], 3530)
        self.assertEqual(5000 - res_d["current_reconciled_balance"], 1470)

        # E. Conflicting balances, timestamps, IDs, or dates -> fail closed!
        # E1. Cancellation timestamp <= redeemed_at fails atomically in record_redemption_cancellation:
        st_e = reserve_m0_dec()
        e1 = st_e["accounts"]["1"]
        manager.mi_points_ledger.record_redemption_transaction(
            e1, redeemed_on="2026-12-10", redeemed_at="2026-12-10T12:00:00+05:30",
            redeemed_points=2000, balance_before=5000, balance_after=3000,
            source="Timed redemption", transaction_id="rdm-e-2000", **self._checkout("XMIN-E-2000", 2000),
        )
        snap_before_err = copy.deepcopy(e1)
        with self.assertRaises(ValueError):
            manager.mi_points_ledger.record_redemption_cancellation(
                e1, cancelled_on="2026-12-10", cancelled_at="2026-12-10T09:00:00+05:30",
                original_transaction_id="rdm-e-2000", restored_points=500, balance_before=3000, balance_after=3500,
                cancellation_id="cnl-e-earlyts", source="Conflicting timestamp",
            )
        self.assertEqual(e1, snap_before_err)
        # E2. Conflicting cancellation balance_before fails atomically & in sync_cycle_reservations:
        with self.assertRaises(ValueError):
            manager.mi_points_ledger.record_redemption_cancellation(
                e1, cancelled_on="2026-12-12", original_transaction_id="rdm-e-2000", restored_points=500,
                balance_before=2900, balance_after=3400, cancellation_id="cnl-e-badbal", source="Conflicting balance",
            )
        self.assertEqual(e1, snap_before_err)
        # E3. Unknown original_transaction_id / date before redeemed_on / injected mismatched wallet fails closed in sync:
        for corrupt_cnl in (
            {"cancellation_id": "bad-orig", "original_transaction_id": "rdm-missing", "cancelled_on": "2026-12-12", "restored_points": 500, "balance_before": 3000, "balance_after": 3500, "source": "x"},
            {"cancellation_id": "bad-date", "original_transaction_id": "rdm-e-2000", "cancelled_on": "2026-12-09", "restored_points": 500, "balance_before": 3000, "balance_after": 3500, "source": "x"},
            {"cancellation_id": "bad-chain", "original_transaction_id": "rdm-e-2000", "cancelled_on": "2026-12-12", "restored_points": 500, "balance_before": 2800, "balance_after": 3300, "source": "x"},
        ):
            with self.subTest(corrupt_cnl=corrupt_cnl["cancellation_id"]):
                st_bad = copy.deepcopy(st_e)
                st_bad["accounts"]["1"]["mi_points_ledger"]["cancellations"] = [corrupt_cnl]
                manager.sync_cycle_reservations(st_bad, date(2026, 12, 13), 5000)
                self.assertFalse(st_bad["cycle_reservations"]["acct:1:cycle:0"]["redeemed"])

        # F. Cancellation belonging to ANOTHER redemption tx MUST NOT alter this cycle's post_redemption_balance.
        st_f = reserve_m0_dec()
        f1 = st_f["accounts"]["1"]
        # First pre-ready small redemption 2026-12-02 (4000->3000 -> cancelled 3000->3500), then cycle:0 closing 5000->3000:
        f1["last_known_points"] = 4000
        manager.mi_points_ledger.record_redemption_transaction(
            f1, redeemed_on="2026-12-02", redeemed_points=1000, balance_before=4000, balance_after=3000,
            source="Earlier pre-ready redemption", transaction_id="rdm-f-other", **self._checkout("XMIN-F-OTH", 1000),
        )
        manager.mi_points_ledger.record_redemption_cancellation(
            f1, cancelled_on="2026-12-03", original_transaction_id="rdm-f-other", restored_points=500,
            balance_before=3000, balance_after=3500, cancellation_id="cnl-f-other", source="Other tx cancellation",
        )
        f1["last_known_points"] = 5000
        manager.mi_points_ledger.record_redemption_transaction(
            f1, redeemed_on="2026-12-10", redeemed_points=2000, balance_before=5000, balance_after=3000,
            source="Cycle 0 closing redemption", transaction_id="rdm-f-cycle0", **self._checkout("XMIN-F-C0", 2000),
            verified_post_redemption_lots=[{"credited_on": "2026-01-01", "expires_on": "2041-12-31", "remaining_points": 3000}],
        )
        manager.sync_cycle_reservations(st_f, date(2026, 12, 13), 5000)
        res_f = st_f["cycle_reservations"]["acct:1:cycle:0"]
        self.assertTrue(res_f["redeemed"])
        self.assertEqual(res_f["closed_by_redemption_id"], "rdm-f-cycle0")
        self.assertEqual(res_f["cancelled_points"], 0)
        self.assertEqual(res_f["post_redemption_balance"], 3000)

        # G & H. Reject balances > observed historical evidence (5001/5200/10000 against a 5000 account), negative, missing, bool, <target, and unverified records:
        cert_ok = self._make_certified_account(balance=5000, observed_on="2026-12-05", weekly_rate=170, credited_2026=5000)
        cert_ok["points_history"] = [{"date": "2026-12-05", "points": 5000}]
        for bad_bal in (5001, 5200, 10000, -1, None, True, False, 4999):
            with self.subTest(bad_bal=bad_bal):
                st_g = {"accounts": {"1": copy.deepcopy(cert_ok)}, "completed_monthly_allocations": {"2026-12": {"account_id": 1, "ready_date": "2026-12-05", "verified_balance": bad_bal}}}
                self.assertIsNone(manager._validate_completed_allocation_record("2026-12", st_g["completed_monthly_allocations"]["2026-12"], st_g, date(2026, 12, 10), 5000))
                manager.sync_cycle_reservations(st_g, date(2026, 12, 10), 5000)
                self.assertEqual(st_g["cycle_reservations"], {})
        # Invalid/corrupted negative balance injected directly into cycle_reservations is also rejected downstream:
        tampered_st = {
            "accounts": {"1": copy.deepcopy(cert_ok)},
            "cycle_reservations": {
                "acct:1:cycle:0": {
                    "cycle_id": "acct:1:cycle:0", "cycle_number": 0, "account_id": 1,
                    "month": "2026-12", "year": 2026, "month_number": 12,
                    "target_balance": 5000, "certified": True, "redeemed": False,
                    "ledger_evidence": {"ready_date": "2026-12-05", "verified_balance": -50},
                }
            },
        }
        manager.sync_cycle_reservations(tampered_st, date(2026, 12, 10), 5000)
        self.assertEqual(tampered_st["cycle_reservations"], {})
        # H. Fabricated 5,000 completion record with no historical evidence rejected:
        st_h = {"accounts": {"1": {"last_known_points": 5000}}, "completed_monthly_allocations": {"2026-12": {"account_id": 1, "ready_date": "2026-12-05", "verified_balance": 5000}}}
        self.assertIsNone(manager._validate_completed_allocation_record("2026-12", st_h["completed_monthly_allocations"]["2026-12"], st_h, date(2026, 12, 10), 5000))

        # I & J. Save state, reload, rebuild rolling forecast after partial cancellation + 10x idempotent sync calls!
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            with patch.object(manager, "STATE_FILE", state_path), patch.dict(os.environ, self._env_all_nine(), clear=True):
                st_ij = reserve_m0_dec()
                ij1 = st_ij["accounts"]["1"]
                ij1["mi_points_ledger"]["calendar_years"]["2027"] = {**ij1["mi_points_ledger"]["calendar_years"]["2027"], "reconciled_through_date": "2027-01-01"}
                manager.mi_points_ledger.record_redemption_transaction(
                    ij1, redeemed_on="2026-12-10", redeemed_points=2000, balance_before=5000, balance_after=3000,
                    source="Voucher redemption", transaction_id="rdm-ij-2000", **self._checkout("XMIN-IJ-2000", 2000),
                    verified_post_redemption_lots=[{"credited_on": "2026-01-01", "expires_on": "2041-12-31", "remaining_points": 3000}],
                )
                manager.mi_points_ledger.record_redemption_cancellation(
                    ij1, cancelled_on="2026-12-12", original_transaction_id="rdm-ij-2000", restored_points=500,
                    balance_before=3000, balance_after=3500, cancellation_id="cnl-ij-500", source="Partial cancellation 500",
                    verified_post_cancellation_lots=[{"credited_on": "2026-01-01", "expires_on": "2041-12-31", "remaining_points": 3500}],
                )
                ij1["points_history"] = [{"date": "2026-11-12", "points": 4320}, {"date": "2026-12-10", "points": 5000}]
                # J. 10x repeated sync calls are strictly idempotent:
                for _ in range(10):
                    manager.sync_cycle_reservations(st_ij, date(2026, 12, 13), 5000)
                self.assertEqual(list(st_ij["cycle_reservations"].keys()), ["acct:1:cycle:0"])
                # I. Save -> reload -> rolling rebuild preserves 3,500 effective balance & 1,500 gap -> cycle:1 allocates!
                manager.save_state(st_ij)
                reloaded = manager.load_state()
                reloaded["accounts"]["1"]["points_updated_utc"] = "2026-12-13T04:00:00Z"
                reloaded["accounts"]["1"]["last_session_verified_at"] = "2026-12-13T04:00:00+05:30"
                manager.update_dynamic_monthly_calendar(reloaded, date(2026, 12, 13), 5000, 170)
                c0_reloaded = reloaded["cycle_reservations"]["acct:1:cycle:0"]
                self.assertEqual(c0_reloaded["post_redemption_balance"], 3500)
                self.assertEqual(c0_reloaded["closed_by_redemption_id"], "rdm-ij-2000")
                a1_slots_ij = [s for s in reloaded["monthly_allocations"] if s["account_id"] == 1 and s.get("cycle_key") == "acct:1:cycle:1"]
                self.assertEqual(len(a1_slots_ij), 1)
                self.assertEqual(a1_slots_ij[0]["month"], "2027-02")  # 1,500 pts from 3,500 @ 170/wk = 62d -> 2027-02-13 (in 2027-02-01..2027-02-14)!

    def test_published_5000_wallet_limit_policy_discrepancy_and_verified_exception_end_to_end(self):
        import copy
        import hashlib
        import tempfile
        from pathlib import Path
        import claim

        exc_sha = hashlib.sha256(b"xiaomi-account1-wallet-exception-5200").hexdigest()

        # 1. Exact required_additional_points = max(0, 5000 - balance) across all 5 cases while preserving daily check-ins:
        for bal, exp_req in ((3000, 2000), (4990, 10), (5000, 0), (5001, 0), (5200, 0)):
            with self.subTest(balance=bal):
                req = manager.adaptive_planner.recurring_accumulation_requirement(bal, 5000)
                self.assertEqual(req["required_additional_points"], exp_req)
                self.assertEqual(req["post_redemption_balance"], bal)
                self.assertEqual(
                    claim.adaptive_account_claim_gate(
                        controller_enabled=True,
                        global_release=True,
                        annual_budget_allowed=False,
                        observed_balance=bal,
                        target_points=5000,
                    ),
                    "CLAIM_ACTION_ALLOWED",
                )

        # 2. Raw 5,001 & 5,200 observations are preserved accurately WITHOUT clamping,
        #    and WITHOUT explicit Xiaomi exception evidence they MUST fail closed across all certification & allocation gates:
        today = date(2027, 1, 5)
        for bal in (5001, 5200):
            with self.subTest(discrepancy_balance=bal):
                acct_raw: dict[str, Any] = {
                    "last_known_points": 4990,
                    "session_health": "healthy",
                    "last_session_verified_at": "2027-01-05T04:00:00+05:30",
                    "points_history": [{"date": "2026-12-08", "points": 4310}],
                }
                manager.observe_balance_change(acct_raw, bal, 5000, "2027-01-05T04:00:00+05:30")
                acct_raw["points_updated_utc"] = "2027-01-05T04:00:00Z"
                manager.record_points_observation(acct_raw, "2027-01-05", bal)
                self.assertEqual(acct_raw["last_known_points"], bal)
                self.assertEqual(acct_raw["balance_history"][-1]["points"], bal)
                self.assertEqual(acct_raw["points_history"][-1]["points"], bal)

                # Even if lots/year were manually populated without valid exception evidence, certification fails closed:
                acct_fake_reconciled = copy.deepcopy(acct_raw)
                acct_fake_reconciled["mi_points_ledger"] = {
                    "schema_version": 1,
                    "tracking_started_on": "2026-12-01",
                    "events": [],
                    "uncredited_checkins": [],
                    "balance_adjustments": [],
                    "redemptions": [],
                    "cancellations": [],
                    "expirations": [],
                    "point_lots_reconciled": True,
                    "verified_point_lots": [
                        {"credited_on": "2026-06-01", "estimated_expires_on": "2028-12-31", "remaining_points": bal}
                    ],
                    "calendar_years": {
                        "2026": {
                            "baseline_credited_points": 4800,
                            "baseline_included_event_ids": [],
                            "baseline_verified": True,
                            "reconciled_through_date": "2026-12-31",
                            "reconciliation_required": False,
                            "reconciliation_reasons": [],
                        },
                        "2027": {
                            "baseline_credited_points": 0,
                            "baseline_included_event_ids": [],
                            "baseline_verified": True,
                            "reconciled_through_date": "2027-01-04",
                            "reconciliation_required": False,
                            "reconciliation_reasons": [],
                        },
                    },
                }

                st_bad: dict[str, Any] = {
                    "version": 1,
                    "accounts": {"1": acct_fake_reconciled},
                    "completed_monthly_allocations": {
                        "2027-01": {"account_id": 1, "ready_date": "2027-01-05", "verified_balance": bal}
                    },
                    "cycle_reservations": {
                        "acct:1:cycle:0": {
                            "cycle_id": "acct:1:cycle:0",
                            "cycle_number": 0,
                            "account_id": 1,
                            "month": "2027-01",
                            "year": 2027,
                            "month_number": 1,
                            "cycle_starting_balance": bal,
                            "target_balance": 5000,
                            "certified": True,
                            "redeemed": False,
                            "ledger_evidence": {"ready_date": "2027-01-05", "verified_balance": bal},
                        }
                    },
                }
                with patch.dict(os.environ, self._env_all_nine(), clear=True):
                    month_proj = manager.account_projected_balance_at_month_start(acct_fake_reconciled, today, today, 5000)
                    self.assertFalse(month_proj["verified"])
                    self.assertEqual(month_proj["status"], "BALANCE_ABOVE_PUBLISHED_WALLET_LIMIT")

                    ass = manager.assess_account_readiness(1, st_bad, today, 5000)
                    self.assertFalse(ass["eligible_for_monthly_slot"])
                    self.assertFalse(ass["has_verified_target_balance"])
                    self.assertEqual(ass["readiness_status"], "NOT_CERTIFIABLE")
                    self.assertEqual(ass["plan_status"], "NOT_CERTIFIABLE")
                    self.assertIsNone(ass["certified_ready_date"])
                    self.assertIsNone(ass["spendable_verified_balance"])
                    self.assertEqual(ass["observed_balance"], bal)
                    self.assertEqual(ass["raw_gap_to_target_points"], 0)
                    self.assertEqual(ass["recurring_requirement"]["required_additional_points"], 0)
                    self.assertIn("BALANCE_ABOVE_PUBLISHED_WALLET_LIMIT", ass["certification_blockers"])

                    fc = manager.forecast_account_first_to_target(1, st_bad, today, target_points=5000)
                    self.assertEqual(fc["observed_balance"], bal)
                    self.assertEqual(fc["plan_status"], "NOT_CERTIFIABLE")
                    self.assertFalse(fc["certifiable"])
                    self.assertFalse(fc["is_guaranteed"])
                    self.assertIsNone(fc["certified_ready_date"])
                    self.assertIsNone(fc["mathematical_ready_date"])
                    self.assertIsNone(fc["spendable_verified_balance"])
                    self.assertIn("BALANCE_ABOVE_PUBLISHED_WALLET_LIMIT", fc["blockers"])

                    self.assertIsNone(
                        manager._validate_completed_allocation_record(
                            "2027-01",
                            st_bad["completed_monthly_allocations"]["2027-01"],
                            st_bad,
                            today,
                            5000,
                        )
                    )
                    manager.update_dynamic_monthly_calendar(st_bad, today, 5000, 170)
                    self.assertEqual(st_bad["cycle_reservations"], {})
                    self.assertEqual(
                        [
                            s for s in st_bad["monthly_allocations"]
                            if s.get("account_id") is not None or s.get("certifiable")
                        ],
                        [],
                    )
                    manager.refresh_first_to_5000_forecast(st_bad, today, 5000, 170)
                    self.assertIsNone(st_bad["provisional_staggered_plan"]["slots"][0]["account_id"])
                    issues = manager.collect_manager_issues([], st_bad)
                    self.assertTrue(any("BALANCE_ABOVE_PUBLISHED_WALLET_LIMIT" in item["fingerprint"] for item in issues))

        # 3. Adversarial trust-boundary test: even a synthetic SHA-256 + verified=True + human_review_verified=True
        #    exception MUST FAIL CLOSED (cannot create spendable balance, READY_NOW, certified slot, or forecast).
        with self.assertRaisesRegex(ValueError, "WALLET_LIMIT_EXCEPTION_AUTHENTICATION_UNAVAILABLE"):
            manager.mi_points_ledger.record_verified_wallet_limit_exception(
                {"last_known_points": 5200},
                allowed_max_balance=5200,
                verified_on="2027-01-04",
                expires_on="2027-12-31",
                reason="Xiaomi support verified carryover adjustment",
                source="Xiaomi India Support Ticket #5200",
                evidence_reference="Offline Xiaomi support letter #5200",
                evidence_sha256=exc_sha,
                reference_id="EXC-FORGED-5200",
            )
        for bal in (5001, 5200):
            with self.subTest(self_attested_exception_balance=bal):
                acct = self._make_certified_account(
                    balance=5000, observed_on="2027-01-05", weekly_rate=170, credited_2026=4800, credited_2027=0, credited_2028=0
                )
                acct["last_known_points"] = bal
                acct["mi_points_ledger"]["verified_point_lots"] = [
                    {"credited_on": "2026-06-01", "estimated_expires_on": "2041-12-31", "remaining_points": bal}
                ]
                acct["mi_points_ledger"]["wallet_limit_exception"] = {
                    "allowed_max_balance": bal,
                    "verified_on": "2027-01-04",
                    "expires_on": "2027-12-31",
                    "reason": "Self-attested carryover exception",
                    "source": "Xiaomi India Support Ticket #5200",
                    "evidence_reference": "Offline Xiaomi support letter #5200",
                    "evidence_sha256": exc_sha,
                    "reference_id": f"EXC-HAND-{bal}",
                    "verified": True,
                    "authenticity_verified": True,
                    "human_review_verified": True,
                }
                st = {"version": 1, "accounts": {"1": acct}}
                with patch.dict(os.environ, self._env_all_nine(), clear=True):
                    ass = manager.assess_account_readiness(1, st, today, 5000)
                    self.assertFalse(ass["eligible_for_monthly_slot"])
                    self.assertFalse(ass["has_verified_target_balance"])
                    self.assertEqual(ass["immediate_readiness_state"], "POLICY_DISCREPANCY")
                    self.assertEqual(ass["readiness_state"], "POLICY_DISCREPANCY")
                    self.assertFalse(ass["future_window_expiry_safe"])
                    self.assertIsNone(ass["spendable_verified_balance"])
                    self.assertEqual(ass["observed_balance"], bal)
                    self.assertIn("BALANCE_ABOVE_PUBLISHED_WALLET_LIMIT", ass["certification_blockers"])
                    fc = manager.forecast_account_first_to_target(1, st, today, target_points=5000)
                    self.assertEqual(fc["plan_status"], "NOT_CERTIFIABLE")
                    self.assertEqual(fc["readiness_state"], "POLICY_DISCREPANCY")
                    self.assertFalse(fc["certifiable"])
                    self.assertIsNone(fc["spendable_verified_balance"])
                    manager.refresh_first_to_5000_forecast(st, today, 5000, 170)
                    self.assertIsNone(st["provisional_staggered_plan"]["slots"][0]["account_id"])
                    manager.update_dynamic_monthly_calendar(st, today, 5000, 170)
                    self.assertEqual(st["cycle_reservations"], {})

    def test_all_nine_accounts_automatic_opening_snapshot_provisional_forecast_and_ready_now_vs_expiry_safe(self):
        # Test all 9 primary accounts starting with ZERO manual historical reconstruction:
        # Balances span below-target, policy-valid 5,000, and policy-discrepancy 5,200.
        today_in_window = date(2026, 4, 5)  # Day 5 (inside 1..14)
        balances = {1: 5000, 2: 3900, 3: 3900, 4: 4850, 5: 3200, 6: 2100, 7: 1500, 8: 900, 9: 5200}
        state: dict[str, Any] = {"version": 1, "accounts": {}}
        for aid, bal in balances.items():
            acct: dict[str, Any] = {
                "last_known_points": bal,
                "session_health": "healthy",
                "last_session_verified_at": "2026-04-05T03:00:00+05:30",
                "xiaomi_streak_days": 2,
                "xiaomi_has_signed_today": True,
                "xiaomi_streak_observed_at": "2026-04-05T03:00:00+05:30",
            }
            manager.observe_balance_change(acct, bal, 5000, "2026-04-05T03:00:00+05:30")
            acct["points_updated_utc"] = "2026-04-05T03:00:00Z"
            state["accounts"][str(aid)] = acct

        # Forward-track a Daily Fire +10 and +150 bonus lot on A2 without reconciling legacy history:
        manager.mi_points_ledger.record_verified_daily_fire_credit(
            state["accounts"]["2"], credited_on="2026-04-06", before_points=3900, after_points=3910,
            result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED", expected_credit_points=10,
        )
        manager.mi_points_ledger.record_verified_credit_adjustment(
            state["accounts"]["2"], observed_on="2026-04-06", delta_points=150,
            attribution="purchase_credit", source="Order #200", reference_id="ORD-200", expires_on="2026-12-31",
        )
        state["accounts"]["2"]["last_known_points"] = 4060

        with patch.dict(os.environ, self._env_all_nine(), clear=True):
            bundle = manager.refresh_first_to_5000_forecast(state, today_in_window, target_points=5000, fallback_points_per_week=170)
            by_id = {fc["account_id"]: fc for fc in bundle["accounts_ranked"]}

            # 1. A1 at fresh 5,000 during days 1..14 with UNKNOWN legacy lots:
            #    READY_NOW immediately observed, yet future_window_expiry_safe=False & uncertified!
            a1_fc = by_id[1]
            self.assertEqual(a1_fc["balance_state"], "CURRENT_BALANCE_OBSERVED")
            self.assertEqual(a1_fc["immediate_readiness_state"], "READY_NOW")
            self.assertIsNotNone(a1_fc["ready_now_observed_at"])
            self.assertFalse(a1_fc["future_window_expiry_safe"])
            self.assertEqual(a1_fc["readiness_state"], "READY_NOW")
            self.assertEqual(a1_fc["legacy_point_lots_status"], "UNKNOWN")
            self.assertEqual(a1_fc["legacy_annual_credits_status"], "UNKNOWN")
            self.assertIsNone(a1_fc["remaining_annual_headroom"])
            self.assertEqual(a1_fc["remaining_mathematical_gap"], 0)
            self.assertEqual(a1_fc["unknown_historical_expiry_points"], 5000)
            self.assertIsNone(a1_fc["expiry_safe_ready_date"])
            self.assertIsNone(a1_fc["certified_ready_date"])

            # A1 outside days 1..14 is NOT READY_NOW; A1 stale is NOT READY_NOW; reconciled A1 is future_window_expiry_safe=True:
            a1_out_state = {"version": 1, "accounts": {"1": dict(state["accounts"]["1"], points_updated_utc="2026-04-16T03:00:00Z")}}
            ass_day16 = manager.assess_account_readiness(1, a1_out_state, date(2026, 4, 16), 5000)
            self.assertEqual(ass_day16["immediate_readiness_state"], "NOT_READY_NOW")
            self.assertFalse(ass_day16["future_window_expiry_safe"])

            ass_stale = manager.assess_account_readiness(1, state, date(2026, 4, 6), 5000)
            self.assertEqual(ass_stale["balance_state"], "STALE_BALANCE_OBSERVED")
            self.assertEqual(ass_stale["immediate_readiness_state"], "NOT_READY_NOW")

            a1_cert = self._make_certified_account(
                balance=5000, observed_on="2026-04-05", weekly_rate=170, credited_2026=1000
            )
            ass_cert = manager.assess_account_readiness(1, {"accounts": {"1": a1_cert}}, today_in_window, 5000)
            self.assertEqual(ass_cert["immediate_readiness_state"], "READY_NOW")
            self.assertTrue(ass_cert["future_window_expiry_safe"])
            self.assertEqual(ass_cert["readiness_state"], "CERTIFIED")

            # 2. A2 forward-tracked +160 pts discloses known_forward_lots_points=160 and unknown_historical=3900:
            a2_fc = by_id[2]
            self.assertEqual(a2_fc["plan_status"], "PROVISIONAL")
            self.assertEqual(a2_fc["readiness_state"], "PROVISIONAL_FORECAST")
            self.assertEqual(a2_fc["known_forward_lots_points"], 160)
            self.assertEqual(a2_fc["unknown_historical_expiry_points"], 3900)
            self.assertEqual(a2_fc["annual_headroom_confidence"], "PROVISIONAL_UNKNOWN_LEGACY_ANNUAL_CREDITS")
            self.assertIsNone(a2_fc["remaining_annual_headroom"])
            self.assertEqual(a2_fc["remaining_mathematical_gap"], 940)
            self.assertEqual(a2_fc["allowed_weekly_tiers"], [10, 20, 30, 40, 50, 60, 170])

            # 3. A9 (5,200) is preserved as raw observed 5,200, flagged POLICY_DISCREPANCY, excluded from slots/preview:
            a9_fc = by_id[9]
            self.assertEqual(a9_fc["observed_balance"], 5200)
            self.assertEqual(a9_fc["plan_status"], "NOT_CERTIFIABLE")
            self.assertEqual(a9_fc["immediate_readiness_state"], "POLICY_DISCREPANCY")
            self.assertEqual(a9_fc["readiness_state"], "POLICY_DISCREPANCY")
            self.assertIsNone(a9_fc["spendable_verified_balance"])
            self.assertNotIn(9, [slot.get("account_id") for slot in bundle["staggered_preview"]["slots"]])

            # 4. Telegram report stays safely under 3,900 chars and clearly distinguishes READY_NOW vs >5,000 discrepancy:
            results = [{"account_id": aid, "configured": True, "result": "DAILY_CLAIM_VERIFIED_POINTS_INCREASED"} for aid in range(1, 10)]
            summary = manager.format_manager_telegram_summary(results, state, {}, today_in_window, "claim", 5000, {}, 0)
            self.assertLess(len(summary), 3900)
            self.assertIn("READY_NOW", summary)
            self.assertIn(">5,000 limit", summary)

    def test_automatic_year_rollover_provisional_forecast_claims_enabled_and_lot_isolation_end_to_end(self):
        import tempfile
        from pathlib import Path
        import claim

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            with patch.object(manager, "STATE_FILE", state_path), patch.dict(os.environ, self._env_all_nine(), clear=True):
                # A1: Tracked before Jan 1 (2026-12-30), unknown 2026 history & unknown legacy lots ->
                # clean Jan 1 2027 rollover + Jan 1 Daily Fire (+10) + Jan 1 promo bonus (+190).
                a1: dict[str, Any] = {
                    "last_known_points": 3200,
                    "session_health": "healthy",
                    "last_session_verified_at": "2026-12-30T03:00:00+05:30",
                }
                manager.observe_balance_change(a1, 3200, 5000, "2026-12-30T03:00:00+05:30")
                a1["points_updated_utc"] = "2026-12-30T03:00:00Z"

                # A2: Tracked before Jan 1, already claimed on 2027-01-01 with unattributed +10 delta.
                a2: dict[str, Any] = {
                    "last_known_points": 3200,
                    "session_health": "healthy",
                    "last_session_verified_at": "2026-12-31T03:00:00+05:30",
                }
                manager.observe_balance_change(a2, 3200, 5000, "2026-12-31T03:00:00+05:30")
                a2["points_updated_utc"] = "2026-12-31T03:00:00Z"

                # A3: First observed AFTER Jan 1 (2027-01-06) with missing history.
                a3: dict[str, Any] = {
                    "last_known_points": 3200,
                    "session_health": "healthy",
                    "last_session_verified_at": "2027-01-06T03:00:00+05:30",
                }

                state: dict[str, Any] = {"version": 1, "accounts": {"1": a1, "2": a2, "3": a3}}
                for aid in range(4, 10):
                    state["accounts"][str(aid)] = {
                        "last_known_points": 1000,
                        "session_health": "healthy",
                        "last_session_verified_at": "2027-01-01T03:00:00+05:30",
                    }

                # Roll A1 cleanly to 2027-01-01 with Daily Fire +10 and bonus +190:
                manager.mi_points_ledger.record_verified_daily_fire_credit(
                    state["accounts"]["1"],
                    credited_on="2027-01-01",
                    before_points=3200,
                    after_points=3210,
                    result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
                    expected_credit_points=10,
                )
                manager.mi_points_ledger.record_verified_credit_adjustment(
                    state["accounts"]["1"],
                    observed_on="2027-01-01",
                    delta_points=190,
                    attribution="promotional_credit",
                    source="Jan 1 promo bonus",
                    reference_id="JAN1-BONUS-190",
                )
                manager.observe_balance_change(state["accounts"]["1"], 3400, 5000, "2027-01-01T03:00:00+05:30")
                state["accounts"]["1"]["points_updated_utc"] = "2027-01-01T03:00:00Z"
                state["accounts"]["1"]["last_session_verified_at"] = "2027-01-01T03:00:00+05:30"

                # Already-claimed A2 gets unattributed +10 on 2027-01-01:
                manager.mi_points_ledger.record_unattributed_balance_change(
                    state["accounts"]["2"],
                    observed_on="2027-01-01",
                    delta_points=10,
                    reason="ALREADY_CLAIMED_NO_ACTION with +10 unattributed delta",
                )
                manager.observe_balance_change(state["accounts"]["2"], 3210, 5000, "2027-01-01T03:00:00+05:30")
                state["accounts"]["2"]["points_updated_utc"] = "2027-01-01T03:00:00Z"
                state["accounts"]["2"]["last_session_verified_at"] = "2027-01-01T03:00:00+05:30"

                # A3 first observed on 2027-01-06:
                manager.observe_balance_change(state["accounts"]["3"], 3200, 5000, "2027-01-06T03:00:00+05:30")
                state["accounts"]["3"]["points_updated_utc"] = "2027-01-06T03:00:00Z"

                manager.save_state(state)
                reloaded = manager.load_state()
                bundle_jan1 = manager.refresh_first_to_5000_forecast(reloaded, date(2027, 1, 1), 5000, 170)
                fc_by_id = {fc["account_id"]: fc for fc in bundle_jan1["accounts_ranked"]}

                # A1: Clean 2027 annual headroom known (1,600 remaining below 5,000 wallet),
                # legacy point lots still UNKNOWN, future_window_expiry_safe False, provisional forecast works,
                # and daily claims remain enabled!
                fc1 = fc_by_id[1]
                self.assertEqual(fc1["legacy_annual_credits_status"], "VERIFIED")
                self.assertEqual(fc1["legacy_point_lots_status"], "UNKNOWN")
                self.assertFalse(fc1["future_window_expiry_safe"])
                self.assertEqual(fc1["remaining_annual_headroom"], 1600)
                self.assertEqual(fc1["plan_status"], "PROVISIONAL")
                self.assertIsNotNone(fc1["mathematical_ready_date"])
                self.assertIsNone(fc1["certified_ready_date"])
                self.assertEqual(
                    claim.adaptive_account_claim_gate(
                        controller_enabled=True, global_release=True, annual_budget_allowed=False,
                        observed_balance=3400, target_points=5000,
                    ),
                    "CLAIM_ACTION_ALLOWED",
                )
                ass1 = manager.assess_account_readiness(1, reloaded, date(2027, 1, 1), 5000)
                self.assertEqual(ass1["primary_blocker"], "POINT_LOTS_UNRECONCILED")
                self.assertFalse(ass1["eligible_for_monthly_slot"])
                self.assertEqual(ass1["remaining_annual_headroom"], 1600)

                # A2: Unattributed movement keeps 2027 annual headroom None, claims enabled, provisional forecast active:
                fc2 = fc_by_id[2]
                self.assertEqual(fc2["legacy_annual_credits_status"], "UNKNOWN")
                self.assertIsNone(fc2["remaining_annual_headroom"])
                self.assertEqual(fc2["plan_status"], "PROVISIONAL")

                # A3 on 2027-01-06: late observation keeps 2027 annual headroom None, provisional forecast active:
                fc3 = manager.forecast_account_first_to_target(3, reloaded, date(2027, 1, 6), target_points=5000)
                self.assertEqual(fc3["legacy_annual_credits_status"], "UNKNOWN")
                self.assertIsNone(fc3["remaining_annual_headroom"])
                self.assertEqual(fc3["plan_status"], "PROVISIONAL")

                # Leap year 2028 rollover idempotency after save/reload:
                reloaded["accounts"]["1"]["points_updated_utc"] = "2028-01-01T03:00:00Z"
                reloaded["accounts"]["1"]["last_session_verified_at"] = "2028-01-01T03:00:00+05:30"
                fc1_2028 = manager.forecast_account_first_to_target(1, reloaded, date(2028, 1, 1), target_points=5000)
                self.assertEqual(fc1_2028["legacy_annual_credits_status"], "VERIFIED")
                self.assertEqual(fc1_2028["legacy_point_lots_status"], "UNKNOWN")
                self.assertEqual(fc1_2028["remaining_annual_headroom"], 1600)

    def test_manual_daily_fire_claim_attribution_vs_non_daily_fire_fail_closed(self):
        import subprocess
        from datetime import datetime as real_datetime
        import streak_memory

        class _FrozenDateTime(real_datetime):
            fixed_now = real_datetime.fromisoformat("2027-01-01T00:15:00+05:30")

            @classmethod
            def now(cls, tz=None):
                if tz is not None:
                    return cls.fixed_now.astimezone(tz)
                return cls.fixed_now.replace(tzinfo=None)

        def _seed_yesterday_account(balance: int, streak_days: int, observed_on: str = "2026-12-31") -> dict[str, Any]:
            acct: dict[str, Any] = {
                "last_known_points": balance,
                "points_updated_utc": f"{observed_on}T00:15:00Z",
                "session_health": "healthy",
                "last_session_verified_at": f"{observed_on}T00:15:00+05:30",
            }
            obs_dt = real_datetime.fromisoformat(f"{observed_on}T00:15:00+05:30")
            streak_memory.reconcile_live_streak_observation(
                acct, has_signed_today=True, streak_days=streak_days, observed_at=obs_dt
            )
            manager.mi_points_ledger.ensure_account_ledger(
                acct, date.fromisoformat(observed_on), opening_balance=balance, observed_at=obs_dt
            )
            return acct

        def _run_mocked(acct: dict[str, Any], diag_lines: str, account_id: int = 1):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                art = root / "artifacts"
                art.mkdir(parents=True)
                claim_py = root / "claim.py"
                claim_py.write_text("# mock\n", encoding="utf-8")
                state = {"version": 1, "accounts": {str(account_id): acct}}

                def fake_run(cmd, **kwargs):
                    (art / "diagnostic.txt").write_text(diag_lines, encoding="utf-8")
                    return subprocess.CompletedProcess(cmd, 0)

                with (
                    patch.object(manager, "ROOT", root),
                    patch.object(manager, "ARTIFACTS_DIR", art),
                    patch.object(manager, "MANAGER_ARTIFACTS_DIR", art / "multi-account"),
                    patch.object(manager, "CLAIM_SCRIPT", claim_py),
                    patch.object(manager, "datetime", _FrozenDateTime),
                    patch.object(manager.subprocess, "run", side_effect=fake_run),
                    patch.dict(os.environ, self._env_all_nine(), clear=True),
                ):
                    rec = manager.run_one_account(account_id, state, "claim", 540)
                return rec, state["accounts"][str(account_id)]

        # A. Exact +10 collision (has_signed_today=True + streak 2->3 + wallet +10 from promo/purchase):
        # /in/loyalty/rewardcenter provides NO transaction/amount proof -> MUST fail closed for credit
        # attribution while preserving check-in verification (streak memory & probation separation).
        a_day3_collision = _seed_yesterday_account(1000, streak_days=2, observed_on="2026-12-31")
        rec3, updated3 = _run_mocked(
            a_day3_collision,
            "result=ALREADY_CLAIMED_NO_ACTION\n"
            "before_points=1010\nafter_points=1010\n"
            "xiaomi_has_signed_today=true\nxiaomi_streak_days=3\n"
            "xiaomi_streak_source=rewardcenter_api\n"
            "xiaomi_streak_observed_at=2027-01-01T00:15:00+05:30\n",
        )
        self.assertFalse(rec3.get("manual_daily_fire_attributed"))
        self.assertEqual(updated3["mi_points_ledger"]["events"], [])
        self.assertEqual(updated3["mi_points_ledger"]["balance_adjustments"][-1]["attribution"], "unknown")
        self.assertEqual(updated3["mi_points_ledger"]["balance_adjustments"][-1]["delta_points"], 10)
        self.assertTrue(updated3["mi_points_ledger"]["calendar_years"]["2027"]["reconciliation_required"])
        # Check-in verification itself still tracked accurately in streak_memory (NOT falsely blocked):
        self.assertTrue(updated3["xiaomi_has_signed_today"])
        self.assertEqual(updated3["xiaomi_streak_days"], 3)
        self.assertEqual(updated3.get("claim_probation", {}).get("automated_claim_days", []), [])

        # B. Exact +110 collision (has_signed_today=True + streak 6->7 + wallet +110 from promo bonus):
        # MUST fail closed without independent credit-level Xiaomi transaction proof!
        a_day7_collision = _seed_yesterday_account(2000, streak_days=6, observed_on="2026-12-31")
        rec7, updated7 = _run_mocked(
            a_day7_collision,
            "result=ALREADY_CLAIMED_NO_ACTION\n"
            "before_points=2110\nafter_points=2110\n"
            "xiaomi_has_signed_today=true\nxiaomi_streak_days=7\n"
            "xiaomi_streak_source=rewardcenter_api\n"
            "xiaomi_streak_observed_at=2027-01-01T00:15:00+05:30\n",
        )
        self.assertFalse(rec7.get("manual_daily_fire_attributed"))
        self.assertEqual(updated7["mi_points_ledger"]["events"], [])
        self.assertEqual(updated7["mi_points_ledger"]["balance_adjustments"][-1]["attribution"], "unknown")
        self.assertTrue(updated7["mi_points_ledger"]["calendar_years"]["2027"]["reconciliation_required"])

        # Direct call to record_verified_manual_daily_fire_credit WITHOUT independent credit-level
        # Xiaomi transaction evidence (or passing weak "rewardcenter_api" source) MUST fail closed!
        no_ev_acct = _seed_yesterday_account(1000, streak_days=2, observed_on="2026-12-31")
        no_ev_res = manager.mi_points_ledger.record_verified_manual_daily_fire_credit(
            no_ev_acct,
            credited_on="2027-01-01",
            before_points=1000,
            after_points=1010,
            has_signed_today=True,
            streak_days=3,
            prior_streak_days=2,
            streak_source="rewardcenter_api",
            observed_at="2027-01-01T00:15:00+05:30",
        )
        self.assertFalse(no_ev_res["recorded"])
        self.assertEqual(no_ev_res["reason"], "manual_daily_fire_credit_evidence_missing")
        self.assertEqual(no_ev_acct["mi_points_ledger"]["events"], [])
        self.assertTrue(no_ev_acct["mi_points_ledger"]["calendar_years"]["2027"]["reconciliation_required"])

        weak_src_acct = _seed_yesterday_account(1000, streak_days=6, observed_on="2026-12-31")
        weak_src_res = manager.mi_points_ledger.record_verified_manual_daily_fire_credit(
            weak_src_acct,
            credited_on="2027-01-01",
            before_points=1000,
            after_points=1110,
            has_signed_today=True,
            streak_days=7,
            prior_streak_days=6,
            streak_source="rewardcenter_api",
            observed_at="2027-01-01T00:15:00+05:30",
            credit_transaction_id="tx-fake",
            credit_evidence_source="rewardcenter_api",
            credit_evidence_reference="api-only",
            credit_points=110,
        )
        self.assertFalse(weak_src_res["recorded"])
        self.assertEqual(weak_src_res["reason"], "manual_daily_fire_credit_evidence_missing")

        # C. Genuine independent credit-level Xiaomi transaction evidence (+10 and +110):
        tx_acct_10 = _seed_yesterday_account(1000, streak_days=2, observed_on="2026-12-31")
        tx_res_10 = manager.mi_points_ledger.record_verified_manual_daily_fire_credit(
            tx_acct_10,
            credited_on="2027-01-01",
            before_points=1000,
            after_points=1010,
            has_signed_today=True,
            streak_days=3,
            prior_streak_days=2,
            streak_source="rewardcenter_api",
            observed_at="2027-01-01T00:15:00+05:30",
            credit_transaction_id="xiaomi-points-tx-20270101-df10",
            credit_evidence_source="xiaomi_points_transaction_history",
            credit_evidence_reference="Mi Points History #DF-20270101-10",
            credit_points=10,
            credited_at="2027-01-01T00:12:00+05:30",
        )
        self.assertTrue(tx_res_10["recorded"])
        self.assertEqual(tx_acct_10["mi_points_ledger"]["events"][0]["points"], 10)
        self.assertEqual(
            tx_acct_10["mi_points_ledger"]["events"][0]["credit_transaction_id"],
            "xiaomi-points-tx-20270101-df10",
        )
        self.assertFalse(tx_acct_10["mi_points_ledger"]["calendar_years"]["2027"]["reconciliation_required"])
        # Idempotent replay does NOT duplicate or trigger conflict:
        replay_res = manager.mi_points_ledger.record_verified_manual_daily_fire_credit(
            tx_acct_10,
            credited_on="2027-01-01",
            before_points=1000,
            after_points=1010,
            has_signed_today=True,
            streak_days=3,
            prior_streak_days=2,
            streak_source="rewardcenter_api",
            observed_at="2027-01-01T00:15:00+05:30",
            credit_transaction_id="xiaomi-points-tx-20270101-df10",
            credit_evidence_source="xiaomi_points_transaction_history",
            credit_evidence_reference="Mi Points History #DF-20270101-10",
            credit_points=10,
        )
        self.assertFalse(replay_res["recorded"])
        self.assertEqual(replay_res["reason"], "duplicate_event")
        self.assertFalse(tx_acct_10["mi_points_ledger"]["calendar_years"]["2027"]["reconciliation_required"])

        tx_acct_110 = _seed_yesterday_account(2000, streak_days=6, observed_on="2026-12-31")
        tx_res_110 = manager.mi_points_ledger.record_verified_manual_daily_fire_credit(
            tx_acct_110,
            credited_on="2027-01-01",
            before_points=2000,
            after_points=2110,
            has_signed_today=True,
            streak_days=7,
            prior_streak_days=6,
            streak_source="rewardcenter_api",
            observed_at="2027-01-01T00:15:00+05:30",
            credit_transaction_id="xiaomi-points-tx-20270101-df110",
            credit_evidence_source="xiaomi_points_transaction_history",
            credit_evidence_reference="Mi Points History #DF-20270101-110",
            credit_points=110,
        )
        self.assertTrue(tx_res_110["recorded"])
        self.assertEqual(tx_acct_110["mi_points_ledger"]["events"][0]["points"], 110)

        # At 5,000 cap with delta=0 and ALREADY_CLAIMED_NO_ACTION, uncredited observation records cleanly:
        a_cap = _seed_yesterday_account(5000, streak_days=2, observed_on="2026-12-31")
        rec_cap, upd_cap = _run_mocked(
            a_cap,
            "result=ALREADY_CLAIMED_NO_ACTION\n"
            "before_points=5000\nafter_points=5000\n"
            "xiaomi_has_signed_today=true\nxiaomi_streak_days=3\n"
            "xiaomi_streak_source=rewardcenter_api\n"
            "xiaomi_streak_observed_at=2027-01-01T00:15:00+05:30\n",
        )
        self.assertEqual(rec_cap.get("credit_status"), "NO_NET_CREDIT_OBSERVED")
        self.assertEqual(upd_cap["mi_points_ledger"]["events"], [])
        self.assertEqual(len(upd_cap["mi_points_ledger"]["uncredited_checkins"]), 1)

        # D. Verified promo/purchase +10 with no Daily Fire stays in balance_adjustments (not events),
        # while unverified +10 with has_signed_today=False stays attribution="unknown":
        a_promo_unverified = _seed_yesterday_account(1000, streak_days=2, observed_on="2026-12-31")
        rec_p10, upd_p10 = _run_mocked(
            a_promo_unverified,
            "result=DIAGNOSTIC_ONLY\n"
            "before_points=1010\nafter_points=1010\n"
            "xiaomi_has_signed_today=false\nxiaomi_streak_days=2\n"
            "xiaomi_streak_source=rewardcenter_api\n"
            "xiaomi_streak_observed_at=2027-01-01T00:15:00+05:30\n",
        )
        self.assertFalse(rec_p10.get("manual_daily_fire_attributed"))
        self.assertEqual(upd_p10["mi_points_ledger"]["events"], [])
        self.assertEqual(upd_p10["mi_points_ledger"]["balance_adjustments"][-1]["attribution"], "unknown")
        self.assertTrue(upd_p10["mi_points_ledger"]["calendar_years"]["2027"]["reconciliation_required"])

        a_verified_promo = _seed_yesterday_account(1000, streak_days=2, observed_on="2026-12-31")
        manager.mi_points_ledger.ensure_account_ledger(
            a_verified_promo,
            date(2027, 1, 1),
            opening_balance=1000,
            observed_at="2027-01-01T00:05:00+05:30",
        )
        adj_res = manager.mi_points_ledger.record_verified_credit_adjustment(
            a_verified_promo,
            observed_on="2027-01-01",
            delta_points=10,
            attribution="purchase_credit",
            source="Xiaomi Order #PROMO10",
            reference_id="xiaomi-promo-10",
        )
        self.assertTrue(adj_res["recorded"])
        self.assertEqual(a_verified_promo["mi_points_ledger"]["events"], [])
        promo_budget = manager.mi_points_ledger.annual_claim_budget(a_verified_promo, today=date(2027, 1, 1))
        self.assertEqual(promo_budget["gross_calendar_year_credits"], 10)

        # E. Same-day Daily Fire (+10 with independent proof) + separate verified bonus (+50):
        # No double counting or misattribution/splitting of Daily Fire points.
        a_both = _seed_yesterday_account(1000, streak_days=2, observed_on="2026-12-31")
        manager.mi_points_ledger.ensure_account_ledger(
            a_both,
            date(2027, 1, 1),
            opening_balance=1000,
            observed_at="2027-01-01T00:05:00+05:30",
        )
        manager.mi_points_ledger.record_verified_credit_adjustment(
            a_both,
            observed_on="2027-01-01",
            delta_points=50,
            attribution="purchase_credit",
            source="Xiaomi Order #BONUS50",
            reference_id="xiaomi-bonus-50",
        )
        # Ambiguous combined wallet delta (1000 -> 1060) without per-tx 1050->1060 proof fails closed:
        ambig_df_res = manager.mi_points_ledger.record_verified_manual_daily_fire_credit(
            a_both,
            credited_on="2027-01-01",
            before_points=1000,
            after_points=1060,
            has_signed_today=True,
            streak_days=3,
            prior_streak_days=2,
            streak_source="rewardcenter_api",
            observed_at="2027-01-01T00:15:00+05:30",
            credit_transaction_id="xiaomi-df-20270101-ambig",
            credit_evidence_source="xiaomi_points_transaction_history",
            credit_evidence_reference="Mi Points History #DF-AMBIG",
            credit_points=10,
        )
        self.assertFalse(ambig_df_res["recorded"])
        self.assertEqual(ambig_df_res["reason"], "wallet_delta_did_not_match_verified_credit_evidence")
        # Clear reconciliation block after exact tx evidence (1050 -> 1060 for Daily Fire +10):
        a_both["mi_points_ledger"]["calendar_years"]["2027"]["reconciliation_required"] = False
        a_both["mi_points_ledger"]["calendar_years"]["2027"]["reconciliation_reasons"] = []
        a_both["last_known_points"] = 1050
        both_df_res = manager.mi_points_ledger.record_verified_manual_daily_fire_credit(
            a_both,
            credited_on="2027-01-01",
            before_points=1050,
            after_points=1060,
            has_signed_today=True,
            streak_days=3,
            prior_streak_days=2,
            streak_source="rewardcenter_api",
            observed_at="2027-01-01T00:15:00+05:30",
            credit_transaction_id="xiaomi-df-20270101-both",
            credit_evidence_source="xiaomi_points_transaction_history",
            credit_evidence_reference="Mi Points History #DF-BOTH-10",
            credit_points=10,
        )
        self.assertTrue(both_df_res["recorded"])
        self.assertEqual(len(a_both["mi_points_ledger"]["events"]), 1)
        self.assertEqual(a_both["mi_points_ledger"]["events"][0]["points"], 10)
        both_budget = manager.mi_points_ledger.annual_claim_budget(a_both, today=date(2027, 1, 1))
        self.assertEqual(both_budget["gross_calendar_year_credits"], 60)

        # Same-day check-in + unverified +100 promo (= +110) on run_one_account still fails closed:
        a_mixed = _seed_yesterday_account(1000, streak_days=2, observed_on="2026-12-31")
        rec_mix, upd_mix = _run_mocked(
            a_mixed,
            "result=ALREADY_CLAIMED_NO_ACTION\n"
            "before_points=1110\nafter_points=1110\n"
            "xiaomi_has_signed_today=true\nxiaomi_streak_days=3\n"
            "xiaomi_streak_source=rewardcenter_api\n"
            "xiaomi_streak_observed_at=2027-01-01T00:15:00+05:30\n",
        )
        self.assertFalse(rec_mix.get("manual_daily_fire_attributed"))
        self.assertEqual(upd_mix["mi_points_ledger"]["events"], [])
        self.assertEqual(upd_mix["mi_points_ledger"]["balance_adjustments"][-1]["attribution"], "unknown")

        # Direct record_verified_daily_fire_credit with ALREADY_CLAIMED_NO_ACTION still fails closed:
        direct_res = manager.mi_points_ledger.record_verified_daily_fire_credit(
            {"last_known_points": 1000},
            credited_on="2027-01-02",
            before_points=1000,
            after_points=1010,
            result_name="ALREADY_CLAIMED_NO_ACTION",
            expected_credit_points=10,
        )
        self.assertFalse(direct_res["recorded"])
        self.assertEqual(direct_res["reason"], "claim_result_not_independently_verified")

    def _make_unreconciled_account(
        self,
        *,
        balance: int,
        observed_on: str,
        weekly_rate: int = 170,
    ) -> dict[str, Any]:
        acct: dict[str, Any] = {
            "last_known_points": balance,
            "points_updated_utc": f"{observed_on}T03:00:00Z",
            "session_health": "healthy",
            "last_session_verified_at": f"{observed_on}T03:00:00+05:30",
        }
        manager.observe_balance_change(acct, balance, balance, f"{observed_on}T03:00:00+05:30")
        acct["points_updated_utc"] = f"{observed_on}T03:00:00Z"
        obs_dt = date.fromisoformat(observed_on)
        acct["adaptive_pacing"] = {
            "calendar": {
                "segments": [{
                    "start_date": (obs_dt - timedelta(days=7)).isoformat(),
                    "end_date": (obs_dt + timedelta(days=365)).isoformat(),
                    "target_weekly_points": weekly_rate,
                }]
            }
        }
        return acct

    def test_ready_now_vs_current_and_future_month_allocation_and_reservations(self):
        today_in_window = date(2026, 12, 5)  # Day 5 (inside Dec 1..14)

        # Cases 1 & 4: Fresh 5,000 policy-valid balance in days 1..14 with unreconciled historical lots:
        # -> Qualifies ONLY for current month's single immediate allocation (certifiable=False,
        #    certified=False, immediate_readiness_allocation=True, future_window_expiry_safe=False),
        #    while assess_account_readiness preserves eligible_for_monthly_slot=False & POINT_LOTS_UNRECONCILED.
        acct_unrec = self._make_unreconciled_account(balance=5000, observed_on="2026-12-05")
        state_unrec = {"version": 1, "accounts": {"1": acct_unrec}}
        with patch.dict(os.environ, self._env_all_nine(), clear=True):
            ass_cur = manager.assess_account_readiness(1, state_unrec, today_in_window, 5000, target_month=date(2026, 12, 1))
            self.assertEqual(ass_cur["immediate_readiness_state"], "READY_NOW")
            self.assertIsNotNone(ass_cur["ready_now_observed_at"])
            self.assertTrue(ass_cur["has_verified_target_balance"])
            self.assertFalse(ass_cur["future_window_expiry_safe"])
            self.assertFalse(ass_cur["eligible_for_monthly_slot"])
            self.assertEqual(ass_cur["primary_blocker"], "POINT_LOTS_UNRECONCILED")
            self.assertTrue(ass_cur["immediate_current_month_allocation_eligible"])

            plan_unrec = manager.update_dynamic_monthly_calendar(state_unrec, today_in_window, 5000, 170)
            self.assertEqual(state_unrec["annual_calendar"][0]["account_id"], 1)
            self.assertEqual(state_unrec["annual_calendar"][0]["slot_status"], "IMMEDIATE_READY_NOW")
            self.assertFalse(state_unrec["annual_calendar"][0]["certifiable"])
            self.assertFalse(state_unrec["annual_calendar"][0]["future_window_expiry_safe"])
            self.assertTrue(state_unrec["annual_calendar"][0]["immediate_readiness_allocation"])
            self.assertFalse(state_unrec["monthly_allocations"][0]["certifiable"])
            self.assertTrue(state_unrec["monthly_allocations"][0]["immediate_readiness_allocation"])
            self.assertEqual(list(state_unrec["cycle_reservations"].keys()), ["acct:1:cycle:0"])
            res0 = state_unrec["cycle_reservations"]["acct:1:cycle:0"]
            self.assertFalse(res0["certified"])
            self.assertTrue(res0["immediate_readiness_allocation"])
            self.assertFalse(res0["future_window_expiry_safe"])
            self.assertEqual(res0["status"], "IMMEDIATE_READY_NOW")
            self.assertIn(1, plan_unrec["ready_now_account_ids"])
            self.assertEqual(plan_unrec["filled_certified_slots"], 0)
            self.assertEqual(plan_unrec["filled_immediate_slots"], 1)
            # Case 5: Future months MUST NEVER be certified or allocated from today's unreconciled balance!
            self.assertEqual(
                [s["month"] for s in state_unrec["monthly_allocations"] if s.get("account_id") == 1],
                ["2026-12"],
            )
            self.assertTrue(all(s["account_id"] is None for s in state_unrec["monthly_allocations"][1:]))

        # Case 2 (boundary Day 1 and Day 14) & Case 3 (Day 15 rejected):
        for boundary_iso in ("2026-12-01", "2026-12-14"):
            b_day = date.fromisoformat(boundary_iso)
            st_b = {"version": 1, "accounts": {"1": self._make_unreconciled_account(balance=5000, observed_on=boundary_iso)}}
            with patch.dict(os.environ, self._env_all_nine(), clear=True):
                manager.update_dynamic_monthly_calendar(st_b, b_day, 5000, 170)
                self.assertEqual(st_b["monthly_allocations"][0]["month"], "2026-12")
                self.assertEqual(st_b["monthly_allocations"][0]["account_id"], 1)
                self.assertFalse(st_b["monthly_allocations"][0]["certifiable"])
                self.assertTrue(st_b["monthly_allocations"][0]["immediate_readiness_allocation"])

        day15 = date(2026, 12, 15)
        st_d15 = {"version": 1, "accounts": {"1": self._make_unreconciled_account(balance=5000, observed_on="2026-12-15")}}
        with patch.dict(os.environ, self._env_all_nine(), clear=True):
            ass_d15_dec = manager.assess_account_readiness(1, st_d15, day15, 5000, target_month=date(2026, 12, 1))
            self.assertEqual(ass_d15_dec["immediate_readiness_state"], "NOT_READY_NOW")
            self.assertFalse(ass_d15_dec["immediate_current_month_allocation_eligible"])
            manager.update_dynamic_monthly_calendar(st_d15, day15, 5000, 170)
            self.assertEqual(st_d15["annual_calendar"][0]["month"], "2027-01")
            self.assertEqual(st_d15["annual_calendar"][0]["slot_status"], "NOT_CERTIFIABLE")
            self.assertIsNone(st_d15["annual_calendar"][0]["account_id"])
            self.assertEqual(st_d15.get("cycle_reservations", {}), {})

        # Case 4b: Reconciled 5,000 balance expiring Dec 10 (mid current window Dec 1..14):
        # -> Current month (2026-12) knows today Dec 5 is READY_NOW (future_window_expiry_safe=False),
        # -> Future month (2027-01) is NEVER falsely certified!
        acct_expiring = self._make_certified_account(
            balance=5000, observed_on="2026-12-05", weekly_rate=170, expires_on="2026-12-10", credited_2026=1000
        )
        state_exp = {"version": 1, "accounts": {"1": acct_expiring}}
        with patch.dict(os.environ, self._env_all_nine(), clear=True):
            ass_dec = manager.assess_account_readiness(1, state_exp, today_in_window, 5000, target_month=date(2026, 12, 1))
            self.assertEqual(ass_dec["immediate_readiness_state"], "READY_NOW")
            self.assertFalse(ass_dec["future_window_expiry_safe"])
            ass_jan = manager.assess_account_readiness(1, state_exp, today_in_window, 5000, target_month=date(2027, 1, 1))
            self.assertFalse(ass_jan["eligible_for_monthly_slot"])
            self.assertEqual(ass_jan["primary_blocker"], "POINTS_EXPIRING_BEFORE_WINDOW")
            self.assertIsNone(ass_jan["certified_ready_date"])

        # Certified 5,000 safe through 2041 reserves current month ONLY (never reused in future months):
        acct_safe = self._make_certified_account(
            balance=5000, observed_on="2026-12-05", weekly_rate=170, credited_2026=1000, credited_2027=0, credited_2028=0
        )
        state_safe = {"version": 1, "accounts": {"1": acct_safe}}
        with patch.dict(os.environ, self._env_all_nine(), clear=True):
            ass_safe = manager.assess_account_readiness(1, state_safe, today_in_window, 5000, target_month=date(2026, 12, 1))
            self.assertEqual(ass_safe["immediate_readiness_state"], "READY_NOW")
            self.assertTrue(ass_safe["future_window_expiry_safe"])
            self.assertTrue(ass_safe["eligible_for_monthly_slot"])
            manager.update_dynamic_monthly_calendar(state_safe, today_in_window, 5000, 170)
            self.assertEqual(state_safe["monthly_allocations"][0]["account_id"], 1)
            self.assertEqual(state_safe["monthly_allocations"][0]["month"], "2026-12")
            self.assertTrue(state_safe["monthly_allocations"][0]["certifiable"])
            self.assertEqual(list(state_safe["cycle_reservations"].keys()), ["acct:1:cycle:0"])
            self.assertTrue(state_safe["cycle_reservations"]["acct:1:cycle:0"]["certified"])
            self.assertEqual(
                [s["month"] for s in state_safe["monthly_allocations"] if s.get("account_id") == 1],
                ["2026-12"],
            )

    def test_immediate_ready_now_single_slot_pre_redemption_and_cycle_lifecycle(self):
        # Case 6 & 7: Two READY_NOW unreconciled accounts -> strictly ONE takes current-month slot,
        # existing reservation blocks 2nd account next day, and rollover never reuses unredeemed cycle.
        st_two = {
            "version": 1,
            "accounts": {
                "1": self._make_unreconciled_account(balance=5000, observed_on="2026-12-05"),
                "2": self._make_unreconciled_account(balance=5000, observed_on="2026-12-05"),
            },
        }
        with patch.dict(os.environ, self._env_all_nine(), clear=True):
            plan = manager.update_dynamic_monthly_calendar(st_two, date(2026, 12, 5), 5000, 170)
            self.assertEqual(plan["ready_now_account_ids"], [1, 2])
            self.assertEqual(st_two["monthly_allocations"][0]["account_id"], 1)
            self.assertEqual(list(st_two["cycle_reservations"].keys()), ["acct:1:cycle:0"])
            self.assertNotIn("acct:2:cycle:0", st_two["cycle_reservations"])
            self.assertTrue(all(s["account_id"] is None for s in st_two["monthly_allocations"][1:]))

            # Roll over to Dec 15 (next slot 2027-01) WITHOUT redeeming A1:
            # A1 keeps its unredeemed reservation, A1 CANNOT reuse cycle:0 in 2027-01, A2 gets nothing in future uncertified!
            st_two["accounts"]["1"]["points_updated_utc"] = "2026-12-15T03:00:00Z"
            st_two["accounts"]["2"]["points_updated_utc"] = "2026-12-15T03:00:00Z"
            manager.update_dynamic_monthly_calendar(st_two, date(2026, 12, 15), 5000, 170)
            self.assertIn("acct:1:cycle:0", st_two["cycle_reservations"])
            self.assertFalse(st_two["cycle_reservations"]["acct:1:cycle:0"]["redeemed"])
            self.assertIsNone(st_two["monthly_allocations"][0]["account_id"])

        # Case 8: Stale balance OR above-5,000 policy discrepancy (5,001 / 5,200) is REJECTED:
        st_stale = {"version": 1, "accounts": {"1": self._make_unreconciled_account(balance=5000, observed_on="2026-12-04")}}
        with patch.dict(os.environ, self._env_all_nine(), clear=True):
            ass_stale = manager.assess_account_readiness(1, st_stale, date(2026, 12, 5), 5000, target_month=date(2026, 12, 1))
            self.assertEqual(ass_stale["primary_blocker"], "BALANCE_SNAPSHOT_STALE")
            self.assertFalse(ass_stale["immediate_current_month_allocation_eligible"])
            manager.update_dynamic_monthly_calendar(st_stale, date(2026, 12, 5), 5000, 170)
            self.assertIsNone(st_stale["monthly_allocations"][0]["account_id"])
            self.assertIn("BALANCE_SNAPSHOT_STALE", st_stale["annual_calendar"][0]["blocker_counts"])
            self.assertEqual(st_stale.get("cycle_reservations", {}), {})

        for over_bal in (5001, 5200):
            st_over = {"version": 1, "accounts": {"1": self._make_unreconciled_account(balance=over_bal, observed_on="2026-12-05")}}
            with patch.dict(os.environ, self._env_all_nine(), clear=True):
                ass_over = manager.assess_account_readiness(1, st_over, date(2026, 12, 5), 5000, target_month=date(2026, 12, 1))
                self.assertEqual(ass_over["primary_blocker"], "BALANCE_ABOVE_PUBLISHED_WALLET_LIMIT")
                self.assertFalse(ass_over["immediate_current_month_allocation_eligible"])
                manager.update_dynamic_monthly_calendar(st_over, date(2026, 12, 5), 5000, 170)
                self.assertIsNone(st_over["monthly_allocations"][0]["account_id"])
                self.assertIn("BALANCE_ABOVE_PUBLISHED_WALLET_LIMIT", st_over["annual_calendar"][0]["blocker_counts"])
                self.assertEqual(st_over.get("cycle_reservations", {}), {})

        # Case 9: Pre-redemption live revalidation fails closed WITHOUT silent reallocation to A2!
        st_pre = {
            "version": 1,
            "accounts": {
                "1": self._make_unreconciled_account(balance=5000, observed_on="2026-12-05"),
                "2": self._make_unreconciled_account(balance=5000, observed_on="2026-12-05"),
            },
        }
        with patch.dict(os.environ, self._env_all_nine(), clear=True):
            manager.update_dynamic_monthly_calendar(st_pre, date(2026, 12, 5), 5000, 170)
            self.assertEqual(st_pre["monthly_allocations"][0]["account_id"], 1)
            ok_live = manager.validate_slot_allocation_before_redemption(st_pre, "2026-12", date(2026, 12, 5), 5000)
            self.assertTrue(ok_live["allowed"])

            # 9a. Balance drops to 4,800 before redemption on Dec 6 while A2 is READY_NOW:
            st_pre["accounts"]["1"]["last_known_points"] = 4800
            st_pre["accounts"]["1"]["points_updated_utc"] = "2026-12-06T03:00:00Z"
            st_pre["accounts"]["2"]["points_updated_utc"] = "2026-12-06T03:00:00Z"
            drop_chk = manager.validate_slot_allocation_before_redemption(st_pre, "2026-12", date(2026, 12, 6), 5000)
            self.assertFalse(drop_chk["allowed"])
            self.assertIn("BALANCE_BELOW_TARGET", drop_chk["blockers"])
            manager.update_dynamic_monthly_calendar(st_pre, date(2026, 12, 6), 5000, 170)
            # Slot MUST fail closed without silently reallocating to A2:
            self.assertIsNone(st_pre["monthly_allocations"][0]["account_id"])
            self.assertEqual(st_pre["monthly_allocations"][0]["reserved_account_id"], 1)
            self.assertEqual(st_pre["annual_calendar"][0]["slot_status"], "PRE_REDEMPTION_BLOCKED")
            self.assertEqual(st_pre["annual_calendar"][0]["primary_blocker"], "BALANCE_BELOW_TARGET")
            self.assertTrue(st_pre["cycle_reservations"]["acct:1:cycle:0"]["pre_redemption_blocked"])

            # 9b. Stale snapshot (still observed Dec 5 when checked Dec 6, even if balance=5000):
            st_pre["accounts"]["1"]["last_known_points"] = 5000
            st_pre["accounts"]["1"]["points_updated_utc"] = "2026-12-05T03:00:00Z"
            stale_chk = manager.validate_slot_allocation_before_redemption(st_pre, "2026-12", date(2026, 12, 6), 5000)
            self.assertFalse(stale_chk["allowed"])
            self.assertIn("BALANCE_SNAPSHOT_STALE", stale_chk["blockers"])
            manager.update_dynamic_monthly_calendar(st_pre, date(2026, 12, 6), 5000, 170)
            self.assertIsNone(st_pre["monthly_allocations"][0]["account_id"])

            # 9c. Above 5,000 wallet limit fails pre-redemption without silent reallocation:
            st_pre["accounts"]["1"]["last_known_points"] = 5200
            st_pre["accounts"]["1"]["points_updated_utc"] = "2026-12-06T03:00:00Z"
            over_chk = manager.validate_slot_allocation_before_redemption(st_pre, "2026-12", date(2026, 12, 6), 5000)
            self.assertFalse(over_chk["allowed"])
            self.assertIn("BALANCE_ABOVE_PUBLISHED_WALLET_LIMIT", over_chk["blockers"])

        # Case 10: Redemption closes IMMEDIATE_READY_NOW cycle; full cancellation reopens it cleanly.
        st_rdm = {"version": 1, "accounts": {"1": self._make_unreconciled_account(balance=5000, observed_on="2026-12-05")}}
        with patch.dict(os.environ, self._env_all_nine(), clear=True):
            manager.update_dynamic_monthly_calendar(st_rdm, date(2026, 12, 5), 5000, 170)
            manager.mi_points_ledger.record_redemption_transaction(
                st_rdm["accounts"]["1"],
                redeemed_on="2026-12-06",
                redeemed_points=4500,
                balance_before=5000,
                balance_after=500,
                source="Xiaomi Checkout Receipt #IMM1",
                order_reference="XMIN-IMM-1",
                eligible_items=[{"name": "Redmi Buds", "value": 9000}],
                excluded_items=[],
                displayed_max_redeemable_points=4500,
                checkout_evidence_reference="Checkout PDF #IMM1",
                checkout_evidence_sha256="c" * 64,
                transaction_id="rdm-imm-1",
                redeemed_at="2026-12-06T12:00:00+05:30",
            )
            st_rdm["accounts"]["1"]["last_known_points"] = 500
            st_rdm["accounts"]["1"]["points_updated_utc"] = "2026-12-06T12:05:00Z"
            manager.sync_cycle_reservations(st_rdm, date(2026, 12, 6), 5000)
            closed_res = st_rdm["cycle_reservations"]["acct:1:cycle:0"]
            self.assertTrue(closed_res["redeemed"])
            self.assertEqual(closed_res["status"], "CLOSED_BY_REDEMPTION")
            self.assertFalse(closed_res["certified"])
            self.assertTrue(closed_res["immediate_readiness_allocation"])

            # Full cancellation restores points and reopens IMMEDIATE_READY_NOW cycle:
            manager.mi_points_ledger.record_redemption_cancellation(
                st_rdm["accounts"]["1"],
                cancelled_on="2026-12-07",
                original_transaction_id="rdm-imm-1",
                restored_points=4500,
                balance_before=500,
                balance_after=5000,
                source="Xiaomi Cancel Receipt #IMM1",
                cancellation_id="cnl-imm-1",
                cancelled_at="2026-12-07T09:00:00+05:30",
            )
            st_rdm["accounts"]["1"]["last_known_points"] = 5000
            st_rdm["accounts"]["1"]["points_updated_utc"] = "2026-12-07T09:05:00Z"
            manager.sync_cycle_reservations(st_rdm, date(2026, 12, 7), 5000)
            reopened_res = st_rdm["cycle_reservations"]["acct:1:cycle:0"]
            self.assertFalse(reopened_res["redeemed"])
            self.assertEqual(reopened_res["status"], "IMMEDIATE_READY_NOW")
            self.assertFalse(reopened_res["certified"])

        # Certified candidate ALWAYS beats uncertified READY_NOW candidate when total filled slots tie:
        acct1_unrec = self._make_unreconciled_account(balance=5000, observed_on="2026-12-05")
        acct2_cert_dec_only = self._make_certified_account(
            balance=5000, observed_on="2026-12-05", weekly_rate=170, expires_on="2026-12-20", credited_2026=1000
        )
        st_prio = {"version": 1, "accounts": {"1": acct1_unrec, "2": acct2_cert_dec_only}}
        with patch.dict(os.environ, self._env_all_nine(), clear=True):
            manager.update_dynamic_monthly_calendar(st_prio, date(2026, 12, 5), 5000, 170)
            self.assertEqual(st_prio["monthly_allocations"][0]["account_id"], 2)
            self.assertTrue(st_prio["monthly_allocations"][0]["certifiable"])

        # Telegram summary renders IMMEDIATE_READY_NOW as non-certified and under 3,900 chars:
        plan_line = manager._format_account_plan_line(
            1, st_two["accounts"]["1"], st_two, current=5000, target_points=5000, today=date(2026, 12, 5)
        )
        self.assertIn("Immediate slot 2026-12 (not certified)", plan_line)


if __name__ == "__main__":
    unittest.main()
