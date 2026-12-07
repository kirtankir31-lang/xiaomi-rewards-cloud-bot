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
        self.assertTrue(comp_ok["best_achievable_alternative"]["window_achievable"])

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


if __name__ == "__main__":
    unittest.main()
