"""Tests for human-style ten-stage practical reasoning across all nine accounts."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

import fixed_rotation
import multi_account_manager as manager
import practical_reasoning as reasoning


class PracticalReasoningTests(unittest.TestCase):
    def test_layer1_fixed_rotation_and_layer2_weekly_pace_determinism(self):
        # Verify fixed rotation determinism regardless of balance/forecasts across boundary dates
        for sample_date in (date(2027, 2, 1), date(2028, 2, 29), date(2028, 3, 1)):
            slot_a = fixed_rotation.get_monthly_assignment(sample_date.year, sample_date.month)
            slot_b = fixed_rotation.get_monthly_assignment(sample_date.year, sample_date.month)
            self.assertEqual(slot_a, slot_b)

        state = {
            "accounts": {
                str(aid): {"last_known_points": 5000 if aid == 1 else 200}
                for aid in manager.ROTATION_ACCOUNT_IDS
            },
            "weekly_pace_review": {
                "period_start_date": "2027-06-01",
                "next_review_date": "2027-06-08",
            },
        }
        # In June 2027, KIRTAN (2) stays PRIMARY even at 200 pts when healthy vs PANAK (1) at 5000
        exec_slot = fixed_rotation.evaluate_monthly_slot_execution(
            2027,
            6,
            state,
            date(2027, 6, 3),
            account_operational_fn=lambda aid, st: (True, []),
        )
        self.assertEqual(exec_slot["primary_account_id"], 2)
        self.assertEqual(exec_slot["active_account_id"], 2)
        self.assertEqual(exec_slot["backup_account_id"], 1)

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
                next_month_plan=state.get("current_monthly_slot", {}),
                failures=0,
            )
            self.assertIn("3. FIXED MONTHLY ROTATION", summary)
            self.assertIn("4. INDEPENDENT WEEKLY PACE", summary)

    def test_projected_zero_valid_balance_is_not_masked_by_truthiness(self):
        today = date(2027, 4, 1)
        out = reasoning.calculate_account_outlook(
            today=today,
            target_points=5000,
            account_state={"last_known_points": 5000, "xiaomi_streak_days": 2},
            weekly_pace={"status": "STALE_DATA", "target_claims_per_week": 7},
            readiness={
                "projected_valid_balance": 0,
                "observed_weekly_rate_points": None,
                "expiry_projection": {"points_expired_before_window": 5000, "points_expiring_during_window": 0},
            },
            target_claims_per_week=7,
            scheduled_claim=True,
            decision_reason="WEEKLY_PACE_DAILY_CLAIM",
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
            "weekly_pace_review": {
                "cycle_version": 1,
                "cycle_days": 7,
                "timezone": "Asia/Kolkata",
                "period_start_date": "2027-06-07",
                "next_review_date": "2027-06-14",
                "last_reviewed_on": None,
                "last_completed_period_id": None,
                "last_notification_period_id": None,
                "pending_notification": None,
                "period_history": [],
            },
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
                    "weekly_pace": {
                        "controller_version": 3,
                        "target_claims_per_week": 1,
                        "period_start_date": "2027-06-07",
                        "next_review_date": "2027-06-14",
                        "planned_claim_dates": ["2027-06-10"],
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
                (2, "diagnostic", "WAIT_FOR_WEEKLY_PACE_CADENCE"),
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
        # Feb 28 (non-leap), Feb 29 (leap), 30-day & 31-day months, century 2100, Dec->Jan transition
        for sample_date in (
            date(2027, 2, 1),
            date(2027, 2, 28),
            date(2028, 2, 29),
            date(2027, 4, 30),
            date(2027, 3, 31),
            date(2026, 12, 28),
            date(2027, 6, 1),
            date(2100, 2, 28),
        ):
            with self.subTest(sample_date=sample_date.isoformat()):
                res1 = fixed_rotation.get_monthly_assignment(sample_date.year, sample_date.month)
                res2 = fixed_rotation.get_monthly_assignment(sample_date.year, sample_date.month)
                self.assertEqual(res1, res2)
                self.assertEqual(res1["aim_date"], f"{sample_date.year:04d}-{sample_date.month:02d}-07")
                self.assertEqual(res1["window_end"], f"{sample_date.year:04d}-{sample_date.month:02d}-14")

        # Also check December->January year_boundary_crossed in outlook calculation
        outlook = reasoning.calculate_account_outlook(
            today=date(2026, 12, 28),
            target_points=5000,
            account_state={"last_known_points": 4600},
            weekly_pace={"window_end": "2027-01-14", "status": "AT_RISK", "target_claims_per_week": 7},
            readiness={"projected_valid_balance": 4600},
            target_claims_per_week=7,
            scheduled_claim=True,
            decision_reason="WEEKLY_PACE_DAILY_CLAIM",
            required_credit_points=10,
        )
        self.assertTrue(outlook["calendar_context"]["year_boundary_crossed"])
        self.assertEqual(outlook["calendar_context"]["current_month_days"], 31)


if __name__ == "__main__":
    unittest.main()
