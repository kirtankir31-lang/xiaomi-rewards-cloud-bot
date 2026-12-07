import hashlib
import os
import subprocess
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

import multi_account_manager as manager
import save_session


class MultiAccountManagerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.originals = {
            "ROOT": manager.ROOT,
            "CLAIM_SCRIPT": manager.CLAIM_SCRIPT,
            "STATE_FILE": manager.STATE_FILE,
            "ARTIFACTS_DIR": manager.ARTIFACTS_DIR,
            "MANAGER_ARTIFACTS_DIR": manager.MANAGER_ARTIFACTS_DIR,
        }
        manager.ROOT = self.root
        manager.CLAIM_SCRIPT = self.root / "claim.py"
        manager.STATE_FILE = self.root / "data" / "multi_account_state.json"
        manager.ARTIFACTS_DIR = self.root / "artifacts"
        manager.MANAGER_ARTIFACTS_DIR = manager.ARTIFACTS_DIR / "multi-account"
        self.env_patch = patch.dict(os.environ, {}, clear=True)
        self.env_patch.start()

    def tearDown(self):
        self.env_patch.stop()
        for name, value in self.originals.items():
            setattr(manager, name, value)
        self.temp.cleanup()

    def set_empty_account_env(self):
        for account_id in manager.ACCOUNT_IDS:
            os.environ[f"MI_STORAGE_STATE_ACCOUNT{account_id}_B64"] = ""
            os.environ[f"ENABLE_DAILY_CLAIM_ACCOUNT{account_id}"] = "false"

    def mark_calendar_ready(
        self, state, account_id, current_points,
        start_on="2026-10-30", observed_on=None,
    ):
        account = state.setdefault("accounts", {}).setdefault(str(account_id), {})
        account["session_fingerprint"] = f"SESSION_{account_id}_FINGERPRINT"
        start = date.fromisoformat(start_on)
        balance_observed_on = (
            date.fromisoformat(observed_on)
            if observed_on else start + manager.timedelta(days=28)
        )
        account["points_updated_utc"] = (
            f"{balance_observed_on.isoformat()}T04:00:00Z"
        )
        account["claim_started_on"] = start_on
        account["claim_probation"] = {
            "session_fingerprint": account["session_fingerprint"],
            "started_on": start_on,
            "attempt_days": [(start + manager.timedelta(days=n)).isoformat() for n in range(7)],
            "successful_days": [(start + manager.timedelta(days=n)).isoformat() for n in range(7)],
            "automated_claim_days": [start_on],
            "failed_days": [],
            "verified_on": (start + manager.timedelta(days=7)).isoformat(),
        }
        account["points_history"] = [
            {"date": start.isoformat(), "points": 0},
            {"date": (start + manager.timedelta(days=28)).isoformat(), "points": 1000},
        ]
        account["last_known_points"] = current_points
        # Test fixtures model an owner-reconciled wallet and a calendar-year
        # credit baseline. Production accounts must supply their actual history.
        lots = (
            [{
                "credited_on": "2025-01-01",
                "expires_on": "2041-12-31",
                "remaining_points": int(current_points),
                "source": "test fixture only",
            }]
            if int(current_points) > 0 else []
        )
        for year in range(2026, 2041):
            manager.mi_points_ledger.ensure_account_ledger(account, date(year, 1, 1))
            manager.mi_points_ledger.reconcile_calendar_year(
                account,
                year=year,
                credited_points_before_tracking=0,
                reconciled_through=date(year, 1, 1),
                source="test fixture: fully reconciled history",
                current_balance_points=int(current_points),
                verified_point_lots=lots,
            )

    def test_missing_live_streak_status_alerts_without_quarantining_session(self):
        record = {
            "result": "LIVE_STREAK_STATUS_UNAVAILABLE_HOLD",
            "exit_code": 1,
            "account_id": 2,
            "configured": True,
        }
        self.assertTrue(manager.is_failure_record(record))
        account = {
            "session_health": "healthy",
            "consecutive_failures": 2,
        }
        manager.update_account_session_health(
            account, "LIVE_STREAK_STATUS_UNAVAILABLE_HOLD",
            "2026-12-06T00:15:00+05:30",
        )
        self.assertEqual(account["session_health"], "healthy")
        self.assertEqual(account["consecutive_failures"], 2)
        self.assertEqual(
            account["last_rewardcenter_api_unavailable_at"],
            "2026-12-06T00:15:00+05:30",
        )

    def test_missing_points_balance_is_a_safe_hold_without_quarantining_session(self):
        record = {
            "result": "BALANCE_UNAVAILABLE_HOLD",
            "exit_code": 0,
            "account_id": 2,
            "configured": True,
        }
        self.assertTrue(manager.is_failure_record(record))
        account = {"session_health": "healthy", "consecutive_failures": 2}
        manager.update_account_session_health(
            account, "BALANCE_UNAVAILABLE_HOLD",
            "2026-12-06T00:15:00+05:30",
        )
        self.assertEqual(account["session_health"], "healthy")
        self.assertEqual(account["consecutive_failures"], 2)
        self.assertEqual(
            account["last_points_balance_unavailable_at"],
            "2026-12-06T00:15:00+05:30",
        )

    def test_slow_streak_hold_is_a_verified_probation_observation_not_a_click(self):
        record = {
            "result": "SIXTH_CONSECUTIVE_CLAIM_HELD_FOR_SLOW_PACE",
            "xiaomi_streak_source": "rewardcenter_api",
            "xiaomi_has_signed_today": False,
            "xiaomi_streak_days": 5,
        }
        self.assertEqual(
            manager.probation_observation_result(record),
            "PROBATION_DIAGNOSTIC_SUCCESS",
        )

    def test_probation_never_forces_extra_monitoring_days_when_disabled(self):
        self.assertFalse(manager.probation_monitoring_required(
            manager_mode="claim", configured=True, enabled=True,
            probation_complete=False, scheduled_claim=False,
        ))
        self.assertFalse(manager.probation_monitoring_required(
            manager_mode="claim", configured=True, enabled=True,
            probation_complete=False, scheduled_claim=True,
        ))
        self.assertFalse(manager.probation_monitoring_required(
            manager_mode="claim", configured=True, enabled=False,
            probation_complete=False, scheduled_claim=False,
        ))
        self.assertFalse(manager.probation_monitoring_required(
            manager_mode="diagnostic", configured=True, enabled=True,
            probation_complete=False, scheduled_claim=False,
        ))

    def test_only_typed_xiaomi_diagnostics_count_as_probation_observations(self):
        verified = {
            "result": "DIAGNOSTIC_ONLY",
            "xiaomi_streak_source": "rewardcenter_api",
            "xiaomi_has_signed_today": False,
            "xiaomi_streak_days": 2,
        }
        self.assertEqual(
            manager.probation_observation_result(verified),
            "PROBATION_DIAGNOSTIC_SUCCESS",
        )
        unverified = dict(verified, xiaomi_streak_source="unavailable")
        self.assertIsNone(manager.probation_observation_result(unverified))
        self.assertEqual(
            manager.probation_observation_result({
                "result": "DAILY_CLAIM_UI_CONFIRMED"
            }),
            "DAILY_CLAIM_UI_CONFIRMED",
        )

    def test_seven_day_probation_requires_elapsed_observations_and_one_bot_click(self):
        account = {
            "session_fingerprint": "test-session",
            "claim_probation": manager._empty_claim_probation("test-session"),
        }
        start = date(2026, 12, 1)
        for offset in range(8):
            manager.record_account_claim_probation_result(
                account, "ALREADY_CLAIMED_NO_ACTION",
                (start + timedelta(days=offset)).isoformat(),
            )
        progress = manager.account_claim_probation_progress(
            {"accounts": {"2": account}}, 2, start + timedelta(days=7)
        )
        self.assertFalse(progress["complete"])
        self.assertEqual(progress["successful_days"], 8)
        self.assertEqual(progress["automated_claim_days"], 0)

        manager.record_account_claim_probation_result(
            account, "DAILY_CLAIM_UI_CONFIRMED",
            (start + timedelta(days=7)).isoformat(),
        )
        progress = manager.account_claim_probation_progress(
            {"accounts": {"2": account}}, 2, start + timedelta(days=7)
        )
        self.assertTrue(progress["complete"])
        self.assertEqual(progress["automated_claim_days"], 1)

    def test_fresh_pacing_diagnostic_forces_same_day_seventh_day_claim(self):
        today = date(2026, 12, 6)
        record = {
            "result": "DIAGNOSTIC_ONLY",
            "xiaomi_streak_source": "rewardcenter_api",
            "xiaomi_streak_observed_at": "2026-12-06T00:15:00+05:30",
            "xiaomi_has_signed_today": False,
            "xiaomi_streak_days": 6,
        }
        self.assertTrue(
            manager.fresh_diagnostic_proves_seventh_day_due(record, today)
        )

        stale = dict(record, xiaomi_streak_observed_at="2026-12-05T23:59:00+05:30")
        self.assertFalse(
            manager.fresh_diagnostic_proves_seventh_day_due(stale, today)
        )
        already_signed = dict(record, xiaomi_has_signed_today=True)
        self.assertFalse(
            manager.fresh_diagnostic_proves_seventh_day_due(already_signed, today)
        )
        wrong_streak = dict(record, xiaomi_streak_days=5)
        self.assertFalse(
            manager.fresh_diagnostic_proves_seventh_day_due(wrong_streak, today)
        )
        untrusted_source = dict(record, xiaomi_streak_source="verified_claim_result")
        self.assertFalse(
            manager.fresh_diagnostic_proves_seventh_day_due(untrusted_source, today)
        )
        failed_diagnostic = dict(record, result="ERROR")
        self.assertFalse(
            manager.fresh_diagnostic_proves_seventh_day_due(failed_diagnostic, today)
        )

    def test_verified_sixth_day_claim_commits_to_seventh_day_only_from_fresh_xiaomi_status(self):
        today = date(2026, 12, 6)
        valid = {
            "streak_source": "rewardcenter_api",
            "observed_at": "2026-12-06T00:15:00+05:30",
            "streak_days": 5,
            "has_signed_today_before_click": False,
            "today": today,
        }
        self.assertTrue(manager.verified_claim_created_day_six(**valid))
        for change in (
            {"observed_at": "2026-12-05T23:59:00+05:30"},
            {"streak_days": 6},
            {"has_signed_today_before_click": True},
            {"streak_source": "verified_claim_result"},
        ):
            values = {**valid, **change}
            self.assertFalse(manager.verified_claim_created_day_six(**values))

    def test_due_slow_claim_holds_when_fresh_diagnostic_lacks_typed_streak_state(self):
        today = date(2026, 12, 6)
        base = {
            "result": "DIAGNOSTIC_ONLY",
            "xiaomi_streak_source": "rewardcenter_api",
            "xiaomi_streak_observed_at": "2026-12-06T00:15:00+05:30",
            "xiaomi_has_signed_today": False,
            "xiaomi_streak_days": 3,
        }
        self.assertFalse(manager.fresh_diagnostic_streak_unavailable(base, today))
        for changes in (
            {"xiaomi_streak_source": "unavailable"},
            {"xiaomi_streak_observed_at": "2026-12-05T23:59:00+05:30"},
            {"xiaomi_has_signed_today": None},
            {"xiaomi_streak_days": None},
            {"xiaomi_streak_days": 8},
        ):
            with self.subTest(changes=changes):
                self.assertTrue(
                    manager.fresh_diagnostic_streak_unavailable(
                        {**base, **changes}, today
                    )
                )
        self.assertFalse(
            manager.fresh_diagnostic_streak_unavailable(
                {**base, "result": "DAILY_CLAIM_UI_CONFIRMED"}, today
            )
        )

    def test_fresh_diagnostic_releases_scheduled_claim_only_when_live_streak_is_safe(self):
        today = date(2026, 12, 6)
        def record(streak, signed=False, observed="2026-12-06T00:15:00+05:30"):
            return {
                "result": "DIAGNOSTIC_ONLY",
                "before_points": 5000,
                "xiaomi_streak_source": "rewardcenter_api",
                "xiaomi_streak_observed_at": observed,
                "xiaomi_has_signed_today": signed,
                "xiaomi_streak_days": streak,
            }

        self.assertEqual(
            manager.fresh_diagnostic_claim_decision(
                record(6), today, scheduled_claim=False, weekly_tier=10
            ),
            "PROTECT_SEVENTH_DAY_BONUS",
        )
        self.assertEqual(
            manager.fresh_diagnostic_claim_decision(
                dict(record(6), before_points=5000),
                today,
                scheduled_claim=False,
                weekly_tier=None,
            ),
            "PROTECT_SEVENTH_DAY_BONUS",
        )
        self.assertEqual(
            manager.fresh_diagnostic_claim_decision(
                record(6),
                today,
                scheduled_claim=False,
                weekly_tier=None,
            ),
            "PROTECT_SEVENTH_DAY_BONUS",
        )
        self.assertEqual(
            manager.fresh_diagnostic_claim_decision(
                record(5), today, scheduled_claim=True, weekly_tier=170
            ),
            "SIXTH_DAY_CLAIM_COMMIT_TO_SEVENTH_DAY",
        )
        self.assertEqual(
            manager.fresh_diagnostic_claim_decision(
                record(4), today, scheduled_claim=True, weekly_tier=60
            ),
            "FOLLOW_WEEKLY_TIER_60_CALENDAR",
        )
        self.assertEqual(
            manager.fresh_diagnostic_claim_decision(
                record(5), today, scheduled_claim=True, weekly_tier=60
            ),
            "BREAK_STREAK_BEFORE_UNPLANNED_SEVENTH_DAY_BONUS",
        )
        self.assertIsNone(
            manager.fresh_diagnostic_claim_decision(
                record(6, signed=True), today, scheduled_claim=True, weekly_tier=10
            )
        )
        self.assertIsNone(
            manager.fresh_diagnostic_claim_decision(
                record(4, observed="2026-12-05T23:59:00+05:30"),
                today, scheduled_claim=True, weekly_tier=60
            )
        )
        self.assertIsNone(
            manager.fresh_diagnostic_claim_decision(
                dict(record(4), xiaomi_streak_source="untrusted"),
                today, scheduled_claim=True, weekly_tier=60
            )
        )

    def test_slow_weekly_tier_breaks_before_an_unplanned_sixth_consecutive_claim(self):
        account = {
            "xiaomi_streak_observed_at": "2026-12-06T00:15:00+05:30",
            "xiaomi_streak_days": 5,
            "xiaomi_has_signed_today": False,
            "xiaomi_signed_dates": [],
            "adaptive_pacing": {
                "calendar": {
                    "segments": [{
                        "start_date": "2026-12-06",
                        "end_date": "2026-12-12",
                        "tier": 60,
                        "planned_claim_dates": ["2026-12-06", "2026-12-07"],
                    }]
                }
            },
        }
        self.assertEqual(
            manager.adaptive_daily_claim_decision(account, date(2026, 12, 6)),
            (False, "BREAK_STREAK_BEFORE_UNPLANNED_SEVENTH_DAY_BONUS", 60),
        )
        account["adaptive_pacing"]["calendar"]["segments"][0]["tier"] = 170
        self.assertEqual(
            manager.adaptive_daily_claim_decision(account, date(2026, 12, 6)),
            (True, "SIXTH_DAY_CLAIM_COMMIT_TO_SEVENTH_DAY", 170),
        )

    def test_full_target_balance_continues_daily_fire_streak_claims(self):
        account = {
            "last_known_points": 5000,
            "xiaomi_streak_observed_at": "2026-12-06T00:15:00+05:30",
            "xiaomi_streak_days": 6,
            "xiaomi_has_signed_today": False,
            "xiaomi_signed_dates": [],
        }
        self.assertEqual(
            manager.adaptive_daily_claim_decision(account, date(2026, 12, 6)),
            (True, "PROTECT_SEVENTH_DAY_BONUS", 170),
        )

        account.update({
            "xiaomi_streak_days": 2,
            "xiaomi_has_signed_today": False,
        })
        self.assertEqual(
            manager.adaptive_daily_claim_decision(account, date(2026, 12, 6)),
            (True, "MAINTAIN_DAILY_FIRE_STREAK_AT_OR_ABOVE_TARGET", 170),
        )

        # A same-day completed check-in is still idempotent at the full wallet.
        account["xiaomi_has_signed_today"] = True
        self.assertEqual(
            manager.adaptive_daily_claim_decision(account, date(2026, 12, 6)),
            (False, "XIAOMI_ALREADY_SIGNED_TODAY", None),
        )


    def test_old_streak_five_observation_does_not_block_current_slow_claim(self):
        account = {
            "xiaomi_streak_observed_at": "2026-12-03T00:15:00+05:30",
            "xiaomi_streak_days": 5,
            "xiaomi_has_signed_today": False,
            "xiaomi_signed_dates": [],
            "adaptive_pacing": {
                "calendar": {
                    "segments": [{
                        "start_date": "2026-12-06",
                        "end_date": "2026-12-12",
                        "tier": 60,
                        "planned_claim_dates": ["2026-12-06", "2026-12-07"],
                    }]
                }
            },
        }
        self.assertEqual(
            manager.adaptive_daily_claim_decision(account, date(2026, 12, 6)),
            (True, "FOLLOW_WEEKLY_TIER_60_CALENDAR", 60),
        )

    def test_expected_plus10_claim_does_not_reanchor_or_accelerate_weekly_pace(self):
        common = {
            "decision_reason": "FOLLOW_WEEKLY_TIER_20_CALENDAR",
            "claim_guard_decision": "STREAK_SAFE_FOR_SCHEDULED_CLAIM",
            "run_points_delta": 10,
            "observed_balance_delta": 10,
            "balance_decreased": False,
            "crossed_ready_threshold": False,
            "seventh_day_committed": False,
        }
        self.assertFalse(
            manager.successful_claim_requires_adaptive_replan(
                result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
                **common,
            )
        )
        self.assertFalse(
            manager.successful_claim_requires_adaptive_replan(
                result_name="ALREADY_CLAIMED_NO_ACTION",
                **{**common, "run_points_delta": None},
            )
        )

    def test_bonus_or_unexpected_credit_replans_from_the_following_day(self):
        common = {
            "decision_reason": "FOLLOW_WEEKLY_TIER_170_CALENDAR",
            "claim_guard_decision": "STREAK_SAFE_FOR_SCHEDULED_CLAIM",
            "observed_balance_delta": 110,
            "balance_decreased": False,
            "crossed_ready_threshold": False,
            "seventh_day_committed": False,
        }
        self.assertTrue(
            manager.successful_claim_requires_adaptive_replan(
                result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
                run_points_delta=110,
                **common,
            )
        )
        self.assertTrue(
            manager.successful_claim_requires_adaptive_replan(
                result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
                run_points_delta=20,
                **{**common, "observed_balance_delta": 20},
            )
        )
        self.assertFalse(
            manager.successful_claim_requires_adaptive_replan(
                result_name="DAILY_CLAIM_UI_CONFIRMED",
                run_points_delta=0,
                **{**common, "observed_balance_delta": 0},
            )
        )
        self.assertFalse(
            manager.successful_claim_requires_adaptive_replan(
                result_name="DAILY_CLAIM_UI_CONFIRMED",
                run_points_delta=None,
                **{**common, "observed_balance_delta": None},
            )
        )
        self.assertTrue(
            manager.successful_claim_requires_adaptive_replan(
                result_name="DAILY_CLAIM_UI_CONFIRMED",
                run_points_delta=0,
                **{**common, "observed_balance_delta": 110},
            )
        )

    def test_forced_seventh_day_replans_but_day_six_commitment_does_not(self):
        common = {
            "result_name": "DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
            "run_points_delta": 10,
            "observed_balance_delta": 10,
            "balance_decreased": False,
            "crossed_ready_threshold": False,
            "seventh_day_committed": False,
        }
        self.assertFalse(
            manager.successful_claim_requires_adaptive_replan(
                **common,
                decision_reason="SIXTH_DAY_CLAIM_COMMIT_TO_SEVENTH_DAY",
                claim_guard_decision="STREAK_SAFE_FOR_SCHEDULED_CLAIM",
            )
        )
        self.assertTrue(
            manager.successful_claim_requires_adaptive_replan(
                **common,
                decision_reason="FOLLOW_WEEKLY_TIER_170_CALENDAR",
                claim_guard_decision="PROTECT_SEVENTH_DAY_BONUS",
            )
        )
        self.assertTrue(
            manager.successful_claim_requires_adaptive_replan(
                **common,
                decision_reason="PROTECT_SEVENTH_DAY_BONUS",
                claim_guard_decision="PROTECT_SEVENTH_DAY_BONUS",
            )
        )

    def test_threshold_crossing_and_redemption_always_replan(self):
        base = {
            "result_name": "DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
            "decision_reason": "FOLLOW_WEEKLY_TIER_10_CALENDAR",
            "claim_guard_decision": "STREAK_SAFE_FOR_SCHEDULED_CLAIM",
            "run_points_delta": 10,
            "observed_balance_delta": 10,
            "balance_decreased": False,
            "crossed_ready_threshold": False,
            "seventh_day_committed": False,
        }
        self.assertTrue(
            manager.successful_claim_requires_adaptive_replan(
                **{**base, "crossed_ready_threshold": True}
            )
        )
        self.assertTrue(
            manager.successful_claim_requires_adaptive_replan(
                **{**base, "balance_decreased": True}
            )
        )

    def test_probation_diagnostic_counts_as_session_observation_not_claim(self):
        record = {
            "result": "DIAGNOSTIC_ONLY",
            "xiaomi_streak_source": "rewardcenter_api",
            "xiaomi_has_signed_today": False,
            "xiaomi_streak_days": 2,
        }
        self.assertEqual(
            manager.probation_observation_result(record),
            "PROBATION_DIAGNOSTIC_SUCCESS",
        )
        account = {"session_fingerprint": "fingerprint"}
        manager.record_account_claim_probation_result(
            account, "PROBATION_DIAGNOSTIC_SUCCESS", "2027-01-01"
        )
        progress = manager.account_claim_probation_progress(
            {"accounts": {"x": account}}, "x", date(2027, 1, 1)
        )
        self.assertEqual(progress["successful_days"], 1)
        self.assertEqual(progress["automated_claim_days"], 0)
        self.assertFalse(progress["complete"])

    def test_probation_is_telemetry_only_and_does_not_delay_activation(self):
        self.assertFalse(manager.CLAIM_PROBATION_REQUIRED_FOR_ACTIVATION)
        state = {
            "accounts": {
                "3": {
                    "session_fingerprint": "fingerprint",
                    "claim_probation": {
                        "session_fingerprint": "fingerprint",
                        "started_on": "2027-01-01",
                        "successful_days": ["2027-01-01"],
                        "automated_claim_days": [],
                    },
                }
            }
        }
        # Historical progress remains truthful, but it is no longer an activation gate.
        self.assertFalse(
            manager.account_claim_probation_progress(
                state, 3, date(2027, 1, 1)
            )["complete"]
        )
        self.assertTrue(
            manager.claim_probation_gate_satisfied(state, 3, date(2027, 1, 1))
        )
        self.assertFalse(manager.probation_monitoring_required(
            manager_mode="claim", configured=True, enabled=True,
            probation_complete=False, scheduled_claim=False,
        ))
        self.assertFalse(manager.probation_monitoring_required(
            manager_mode="claim", configured=True, enabled=True,
            probation_complete=False, scheduled_claim=True,
        ))
        self.assertFalse(manager.probation_monitoring_required(
            manager_mode="diagnostic", configured=True, enabled=True,
            probation_complete=False, scheduled_claim=False,
        ))

    def test_monthly_slot_eligibility_does_not_wait_for_probation_days(self):
        self.set_empty_account_env()
        os.environ["MI_STORAGE_STATE_ACCOUNT3_B64"] = "SESSION_3"
        os.environ["ENABLE_DAILY_CLAIM_ACCOUNT3"] = "true"
        state = {"accounts": {}}
        self.mark_calendar_ready(
            state, 3, 5000, start_on="2026-10-30", observed_on="2026-11-27"
        )
        account = state["accounts"]["3"]
        account["claim_probation"]["successful_days"] = []
        account["claim_probation"]["automated_claim_days"] = []
        self.assertFalse(
            manager.account_claim_probation_progress(
                state, 3, date(2026, 11, 27)
            )["complete"]
        )
        self.assertTrue(
            manager.account_can_fill_monthly_slot(
                3, state, date(2026, 11, 27), date(2026, 12, 1), 5000
            )
        )

    def test_read_only_probation_diagnostics_are_not_reported_as_checkins(self):
        today = date(2026, 12, 6)
        accounts = {
            str(account_id): {
                "label": manager.account_display_name(account_id),
                "session_health": "healthy",
                "claim_probation": {
                    "successful_days": [today.isoformat()],
                    "automated_claim_days": [],
                },
                "last_known_points": 100,
            }
            for account_id in manager.ROTATION_ACCOUNT_IDS
        }
        results = [{
            "account_id": account_id,
            "configured": True,
            "enabled": True,
            "result": "DIAGNOSTIC_ONLY",
            "exit_code": 0,
        } for account_id in manager.ROTATION_ACCOUNT_IDS]
        message = manager.format_manager_telegram_summary(
            results, {"accounts": accounts}, {}, today,
            "claim", 5000, {}, 0,
        )
        self.assertIn("Check-ins complete: 0/9", message)
        self.assertIn("Bot-confirmed claims today: 0", message)

    def test_named_accounts_and_other_ids_keep_stable_labels(self):
        self.assertEqual(manager.account_display_name(2), "KIRTAN")
        self.assertEqual(manager.account_display_name(1), "PANAK")
        self.assertEqual(manager.account_display_name(3), "MAYUR")
        self.assertEqual(manager.account_display_name(3, prefix="Xiaomi Account"), "MAYUR")
        self.assertEqual(manager.account_display_name(4), "DEV")
        self.assertEqual(manager.account_display_name(4, prefix="Xiaomi Account"), "DEV")
        self.assertEqual(manager.account_display_name(5), "MAHENDRA")
        self.assertEqual(manager.account_display_name(5, prefix="Xiaomi Account"), "MAHENDRA")
        self.assertEqual(manager.account_display_name(6), "HIRAL")
        self.assertEqual(manager.account_display_name(6, prefix="Xiaomi Account"), "HIRAL")
        self.assertEqual(manager.account_display_name(7), "VIMAL")
        self.assertEqual(manager.account_display_name(7, prefix="Xiaomi Account"), "VIMAL")
        self.assertEqual(manager.account_display_name(8), "VIKAS")
        self.assertEqual(manager.account_display_name(8, prefix="Xiaomi Account"), "VIKAS")
        self.assertEqual(manager.account_display_name(9), "DHAVAL")
        self.assertEqual(manager.account_display_name(9, prefix="Xiaomi Account"), "DHAVAL")
        self.assertEqual(manager.account_display_name(6), "HIRAL")

    def test_refresh_pacing_schedule_updates_saved_account3_label(self):
        today = date(2026, 11, 28)
        state = {"accounts": {"3": {"label": "Account 3", "last_known_points": 100}, "5": {"label": "Account 5", "last_known_points": None}, "8": {"label": "Account 8", "last_known_points": None}}}
        schedule = manager.initialize_account_schedule(state, today)
        manager.refresh_pacing_schedule(state, schedule, today, 5000, 170)
        self.assertEqual(state["accounts"]["3"]["label"], "MAYUR")
        self.assertEqual(state["accounts"]["4"]["label"], "DEV")
        self.assertEqual(state["accounts"]["5"]["label"], "MAHENDRA")
        self.assertEqual(state["accounts"]["6"]["label"], "HIRAL")
        self.assertEqual(state["accounts"]["8"]["label"], "VIKAS")

    def test_vimal_is_account7_and_uses_december_2027_in_nine_account_cycle(self):
        state = {}
        schedule = manager.initialize_account_schedule(state, date(2026, 12, 2))
        self.assertEqual(manager.account_display_name(7), "VIMAL")
        self.assertEqual(schedule["7"]["target_ready_month"], "2027-12")
        self.assertEqual(manager.ROTATION_ACCOUNT_IDS, (2, 1, 3, 4, 5, 6, 7, 8, 9))

    def test_first_cycle_rate_uses_remaining_balance_and_inclusive_deadline(self):
        self.assertEqual(
            manager.required_weekly_rate_for_window(
                1000, 5000, date(2027, 1, 1), date(2027, 1, 14)
            ),
            2000.0,
        )

    def test_unstarted_account_readiness_projection_respects_activation_date(self):
        state = {
            "accounts": {"7": {"last_known_points": 0}},
            "account_schedule": {"7": {"planned_activation_date": "2027-05-15"}},
        }
        ready, pace, source, measured = manager._estimated_ready_date(
            state, 7, date(2026, 12, 2), 5000, 170
        )
        expected_days = (5000 * 7 + 169) // 170
        self.assertEqual(ready, date(2027, 5, 15) + manager.timedelta(days=expected_days))
        self.assertEqual(pace, 170.0)
        self.assertIsNone(measured)

    def test_nine_active_accounts_share_rotation_and_include_hiral(self):
        expected = (2, 1, 3, 4, 5, 6, 7, 8, 9)
        self.assertEqual(manager.ROTATION_ACCOUNT_IDS, expected)
        self.assertEqual(manager.CORE_ACCOUNT_IDS, expected)
        self.assertEqual(manager.ACCOUNT_IDS, expected)
        self.assertEqual(len(manager.ROTATION_ACCOUNT_IDS), 9)
        self.assertIn(6, manager.ACCOUNT_IDS)
        self.assertEqual(manager.PARKED_ACCOUNT_IDS, ())
        self.assertEqual(manager.account_display_name(6), "HIRAL")
        self.assertEqual(manager.account_display_name(9), "DHAVAL")
        self.assertNotIn(10, manager.ACCOUNT_IDS)

    def test_child_environment_contains_only_selected_account_session(self):
        os.environ["TELEGRAM_BOT_TOKEN"] = "TEST_TOKEN"
        os.environ["TELEGRAM_CHAT_ID"] = "TEST_CHAT"
        os.environ["MI_STORAGE_STATE_ACCOUNT2_B64"] = "OTHER_SECRET"
        child = manager.child_environment(3, "ONLY_SESSION_3", True, "claim")
        self.assertEqual(child["MI_STORAGE_STATE_B64"], "ONLY_SESSION_3")
        self.assertNotIn("MI_STORAGE_STATE_ACCOUNT2_B64", child)
        self.assertEqual(child["TELEGRAM_BOT_TOKEN"], "")
        self.assertEqual(child["TELEGRAM_CHAT_ID"], "")
        self.assertEqual(child["ALLOW_SIXTH_CONSECUTIVE_CLAIM"], "false")
        self.assertEqual(
            child["REQUIRE_LIVE_REWARDCENTER_STATUS_FOR_PACED_CLAIM"], "true"
        )
        self.assertEqual(child["FORCE_SEVENTH_DAY_CLAIM"], "false")
        self.assertEqual(child["XIAOMI_ADAPTIVE_CONTROLLER"], "true")
        self.assertEqual(child["XIAOMI_ACCOUNT_ANNUAL_BUDGET_ALLOWED"], "false")
        self.assertEqual(child["XIAOMI_ACCOUNT_EXPECTED_BALANCE_POINTS"], "")
        self.assertEqual(child["XIAOMI_ACCOUNT_REQUIRED_CREDIT_POINTS"], "")
        self.assertEqual(child["XIAOMI_ACCOUNT_WALLET_RESERVE_POINTS"], "")
        self.assertEqual(
            child["XIAOMI_ACCOUNT_SEVENTH_DAY_COMMITMENT_BUDGET_ALLOWED"], "false"
        )

    def test_child_environment_passes_only_explicit_per_account_annual_budget(self):
        held = manager.child_environment(3, "SESSION_3", True, "claim")
        self.assertEqual(held["XIAOMI_ADAPTIVE_CONTROLLER"], "true")
        self.assertEqual(held["XIAOMI_ACCOUNT_ANNUAL_BUDGET_ALLOWED"], "false")

        approved = manager.child_environment(
            3, "SESSION_3", True, "claim",
            annual_budget_allowed=True,
            expected_balance_points=3200,
            required_credit_points=170,
            wallet_reserve_points=10,
            allow_sixth_consecutive_claim=True,
        )
        self.assertEqual(approved["XIAOMI_ADAPTIVE_CONTROLLER"], "true")
        self.assertEqual(approved["XIAOMI_ACCOUNT_ANNUAL_BUDGET_ALLOWED"], "true")
        self.assertEqual(approved["XIAOMI_ACCOUNT_EXPECTED_BALANCE_POINTS"], "3200")
        self.assertEqual(approved["XIAOMI_ACCOUNT_REQUIRED_CREDIT_POINTS"], "170")
        self.assertEqual(approved["XIAOMI_ACCOUNT_WALLET_RESERVE_POINTS"], "10")
        self.assertEqual(
            approved["XIAOMI_ACCOUNT_SEVENTH_DAY_COMMITMENT_BUDGET_ALLOWED"], "true"
        )

    def test_wallet_reserve_separates_wallet_headroom_from_annual_budget(self):
        # A slow tier needs only +10 wallet headroom on a normal day, even though
        # its annual ledger reserves +110 in case Xiaomi reports a forced bonus.
        self.assertEqual(
            manager.wallet_reserve_points_for_daily_decision(
                "FOLLOW_WEEKLY_TIER_60_CALENDAR", 60, 110
            ),
            10,
        )
        self.assertEqual(
            manager.wallet_reserve_points_for_daily_decision(
                "PROTECT_SEVENTH_DAY_BONUS", 60, 110
            ),
            110,
        )
        self.assertEqual(
            manager.wallet_reserve_points_for_daily_decision(
                "SIXTH_DAY_CLAIM_COMMIT_TO_SEVENTH_DAY", 170, 120
            ),
            120,
        )
        self.assertEqual(
            manager.wallet_reserve_points_for_daily_decision(
                "FOLLOW_WEEKLY_TIER_170_CALENDAR", 170, 170
            ),
            170,
        )
        self.assertIsNone(
            manager.wallet_reserve_points_for_daily_decision(
                "FOLLOW_WEEKLY_TIER_170_CALENDAR", 170, None
            )
        )

    def test_child_environment_enforces_live_streak_guard_for_slow_claims(self):
        slow = manager.child_environment(3, "SESSION_3", True, "claim")
        self.assertEqual(slow["ALLOW_SIXTH_CONSECUTIVE_CLAIM"], "false")
        self.assertEqual(
            slow["REQUIRE_LIVE_REWARDCENTER_STATUS_FOR_PACED_CLAIM"], "true"
        )
        maximum = manager.child_environment(
            3, "SESSION_3", True, "claim",
            allow_sixth_consecutive_claim=True,
        )
        self.assertEqual(maximum["ALLOW_SIXTH_CONSECUTIVE_CLAIM"], "true")
        self.assertEqual(
            maximum["REQUIRE_LIVE_REWARDCENTER_STATUS_FOR_PACED_CLAIM"], "false"
        )
        self.assertEqual(maximum["FORCE_SEVENTH_DAY_CLAIM"], "false")
        forced = manager.child_environment(
            3, "SESSION_3", True, "claim", force_seventh_day_claim=True,
        )
        self.assertEqual(forced["FORCE_SEVENTH_DAY_CLAIM"], "true")

    def test_adaptive_claim_release_gate_requires_owner_release_and_terms_clearance(self):
        previous_release = os.environ.get("XIAOMI_ADAPTIVE_CLAIMS_RELEASED")
        previous_terms = os.environ.get("XIAOMI_AUTOMATION_TERMS_CONFIRMED")
        try:
            os.environ.pop("XIAOMI_ADAPTIVE_CLAIMS_RELEASED", None)
            os.environ.pop("XIAOMI_AUTOMATION_TERMS_CONFIRMED", None)
            self.assertFalse(manager.adaptive_claims_release_authorized())

            os.environ["XIAOMI_ADAPTIVE_CLAIMS_RELEASED"] = "true"
            self.assertFalse(manager.adaptive_claims_release_authorized())
            os.environ["XIAOMI_AUTOMATION_TERMS_CONFIRMED"] = "true"
            self.assertTrue(manager.adaptive_claims_release_authorized())

            os.environ["XIAOMI_ADAPTIVE_CLAIMS_RELEASED"] = "false"
            self.assertFalse(manager.adaptive_claims_release_authorized())
        finally:
            for name, value in (
                ("XIAOMI_ADAPTIVE_CLAIMS_RELEASED", previous_release),
                ("XIAOMI_AUTOMATION_TERMS_CONFIRMED", previous_terms),
            ):
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value

    def test_manager_runtime_lock_blocks_claim_and_diagnostic_before_state_or_children(self):
        with patch.dict(os.environ, {}, clear=True):
            with patch.object(manager, "load_state", side_effect=AssertionError("state must not load while paused")):
                self.assertEqual(manager.main(), 2)
                os.environ["MANAGER_MODE"] = "diagnostic"
                self.assertEqual(manager.main(), 2)
            with patch.object(save_session, "sync_playwright", side_effect=AssertionError("session browser must not launch while paused")) as browser:
                self.assertEqual(save_session.main(), 2)
                browser.assert_not_called()

        for values in (
            {"XIAOMI_AUTOMATION_ENABLED": "true"},
            {"XIAOMI_AUTOMATION_TERMS_CONFIRMED": "true"},
            {"XIAOMI_AUTOMATION_ENABLED": "true", "XIAOMI_AUTOMATION_TERMS_CONFIRMED": "false"},
        ):
            with patch.dict(os.environ, values, clear=True):
                self.assertFalse(manager.automation_runtime_authorized())
        with patch.dict(os.environ, {
            "XIAOMI_AUTOMATION_ENABLED": "true",
            "XIAOMI_AUTOMATION_TERMS_CONFIRMED": "true",
        }, clear=True):
            self.assertTrue(manager.automation_runtime_authorized())

    def test_scheduled_cloud_automation_is_configured_for_owner_cleared_scope(self):
        workflows_dir = Path(__file__).parent / ".github" / "workflows"
        workflow_path = workflows_dir / "multi-account-manager.yml"
        self.assertTrue(workflow_path.is_file())
        active_workflows = [p.name for p in workflows_dir.glob("*.yml")]
        self.assertCountEqual(
            active_workflows,
            ["multi-account-manager-tests.yml", "multi-account-manager.yml"],
        )

        workflow = workflow_path.read_text(encoding="utf-8")
        self.assertIn("runs-on: ubuntu-24.04", workflow)
        self.assertNotIn("runs-on: ubuntu-22.04", workflow)

        tests_workflow_path = workflows_dir / "multi-account-manager-tests.yml"
        tests_workflow = tests_workflow_path.read_text(encoding="utf-8")
        self.assertIn("runs-on: ubuntu-24.04", tests_workflow)
        self.assertNotIn("runs-on: ubuntu-22.04", tests_workflow)

        for cron in ('"45 18 * * *"', '"45 19 * * *"', '"45 20 * * *"'):
            self.assertIn(cron, workflow)
        self.assertIn("default: diagnostic", workflow)
        self.assertIn("XIAOMI_AUTOMATION_ENABLED: \"true\"", workflow)
        self.assertIn("XIAOMI_AUTOMATION_TERMS_CONFIRMED: \"true\"", workflow)
        self.assertIn("XIAOMI_ADAPTIVE_CLAIMS_RELEASED: \"true\"", workflow)
        for account_id in range(1, 10):
            self.assertIn(f"MI_STORAGE_STATE_ACCOUNT{account_id}_B64:", workflow)
            self.assertIn(f"ENABLE_DAILY_CLAIM_ACCOUNT{account_id}:", workflow)

    def test_new_sessions_default_to_read_only_until_explicitly_enabled(self):
        for account_id in (3, 5, 6, 7, 8, 9):
            os.environ[f"MI_STORAGE_STATE_ACCOUNT{account_id}_B64"] = f"SESSION_{account_id}"
            os.environ.pop(f"ENABLE_DAILY_CLAIM_ACCOUNT{account_id}", None)
            self.assertEqual(manager.account_configuration(account_id), (f"SESSION_{account_id}", False))
        os.environ["MI_STORAGE_STATE_ACCOUNT7_B64"] = "VIMAL_SESSION"
        os.environ["ENABLE_DAILY_CLAIM_ACCOUNT7"] = "true"
        self.assertEqual(manager.account_configuration(7), ("VIMAL_SESSION", True))

    def test_new_or_replaced_sessions_require_initial_read_only_diagnostic(self):
        self.assertTrue(manager.account_requires_initial_diagnostic({}))
        verified = {
            "session_health": "healthy",
            "last_session_verified_at": "2026-12-03T04:00:00+05:30",
        }
        self.assertFalse(manager.account_requires_initial_diagnostic(verified))

        os.environ["MI_STORAGE_STATE_ACCOUNT8_B64"] = "NEW_VIKAS_SESSION"
        state = {
            "accounts": {
                "8": {
                    "session_fingerprint": "OLD_FINGERPRINT",
                    "session_health": "healthy",
                    "last_session_verified_at": "2026-12-02T04:00:00+05:30",
                    "claim_probation": {"session_fingerprint": "OLD_FINGERPRINT", "started_on": "2026-12-01"},
                }
            }
        }
        manager.initialize_account_claim_probation(state)
        account = state["accounts"]["8"]
        self.assertEqual(account["session_health"], "unverified")
        self.assertNotIn("last_session_verified_at", account)
        self.assertTrue(manager.account_requires_initial_diagnostic(account))

    def test_explicit_false_still_pauses_claims(self):
        for account_id in (3, 4, 8):
            os.environ[f"MI_STORAGE_STATE_ACCOUNT{account_id}_B64"] = f"SESSION_{account_id}"
            os.environ[f"ENABLE_DAILY_CLAIM_ACCOUNT{account_id}"] = "false"
            self.assertEqual(
                manager.account_configuration(account_id),
                (f"SESSION_{account_id}", False),
            )

    def test_hiral_account6_uses_normal_session_and_claim_switch(self):
        os.environ["MI_STORAGE_STATE_ACCOUNT6_B64"] = "HIRAL_SESSION"
        os.environ["ENABLE_DAILY_CLAIM_ACCOUNT6"] = "true"
        self.assertEqual(manager.account_configuration(6), ("HIRAL_SESSION", True))
        self.assertTrue(manager.account_is_rotation_eligible(6, {"accounts": {}}))

    def test_dhaval_account9_uses_normal_session_and_claim_switch(self):
        os.environ["MI_STORAGE_STATE_ACCOUNT9_B64"] = "DHAVAL_SESSION"
        os.environ["ENABLE_DAILY_CLAIM_ACCOUNT9"] = "true"
        self.assertEqual(manager.account_configuration(9), ("DHAVAL_SESSION", True))
        self.assertTrue(manager.account_is_rotation_eligible(9, {"accounts": {}}))

    def test_monthly_schedule_uses_nine_active_slots_from_june_2027(self):
        state = {
            "accounts": {
                "1": {"last_known_points": 100, "claim_started_on": "2026-11-28"},
                "2": {"last_known_points": 520, "claim_started_on": "2026-11-28"},
            }
        }
        schedule = manager.initialize_account_schedule(state, date(2026, 11, 28))
        expected = {
            "2": ("2027-06", "2027-06-07", "2027-06-01", "2027-06-14"),
            "1": ("2027-07", "2027-07-07", "2027-07-01", "2027-07-14"),
            "3": ("2027-08", "2027-08-07", "2027-08-01", "2027-08-14"),
            "4": ("2027-09", "2027-09-07", "2027-09-01", "2027-09-14"),
            "5": ("2027-10", "2027-10-07", "2027-10-01", "2027-10-14"),
            "6": ("2027-11", "2027-11-07", "2027-11-01", "2027-11-14"),
            "7": ("2027-12", "2027-12-07", "2027-12-01", "2027-12-14"),
            "8": ("2028-01", "2028-01-07", "2028-01-01", "2028-01-14"),
            "9": ("2028-02", "2028-02-07", "2028-02-01", "2028-02-14"),
        }
        for account_id, values in expected.items():
            entry = schedule[account_id]
            self.assertEqual(
                (entry["target_ready_month"], entry["target_ready_date"], entry["target_window_start"], entry["target_window_end"]),
                values,
            )
        self.assertEqual(schedule["2"]["planned_activation_date"], "2026-11-28")
        self.assertEqual(schedule["1"]["planned_activation_date"], "2026-11-28")
        self.assertEqual(schedule["9"]["target_ready_month"], "2028-02")
        self.assertEqual(state["calendar_version"], 5)

    def test_legacy_eight_account_calendar_migrates_to_nine_active_accounts(self):
        def entry(month):
            month_date = date.fromisoformat(month + "-01")
            return {
                "target_ready_month": month,
                "target_ready_date": date(month_date.year, month_date.month, 7).isoformat(),
                "target_window_start": month_date.isoformat(),
                "target_window_end": (month_date + manager.timedelta(days=13)).isoformat(),
            }

        legacy = {
            "calendar_version": 4,
            "account_schedule": {
                "2": entry("2027-06"), "1": entry("2027-07"),
                "3": entry("2027-08"), "4": entry("2027-09"),
                "5": entry("2027-10"), "6": entry("2027-11"),
                "7": entry("2027-12"), "8": entry("2028-01"),
            },
        }
        schedule = manager.initialize_account_schedule(legacy, date(2026, 11, 28))
        expected = {"1", "2", "3", "4", "5", "6", "7", "8", "9"}
        self.assertEqual(set(schedule), expected)
        self.assertEqual(schedule["6"]["target_ready_month"], "2027-11")
        self.assertEqual(schedule["7"]["target_ready_month"], "2027-12")
        self.assertEqual(schedule["8"]["target_ready_month"], "2028-01")
        self.assertEqual(schedule["9"]["target_ready_month"], "2028-02")
        self.assertEqual(legacy["calendar_version"], 5)

    def test_schedule_is_persistent_and_not_rebased_each_run(self):
        state = {}
        first = manager.initialize_account_schedule(state, date(2026, 11, 28))
        original = {key: dict(value) for key, value in first.items()}
        second = manager.initialize_account_schedule(state, date(2027, 3, 21))
        self.assertEqual(second, original)

    def test_nine_account_monthly_rotation_repeats_without_horizon_end_through_2036(self):
        anchor_month = manager.ROTATION_ANCHOR_MONTH
        for month_offset in range(0, 12 * 10):
            month = manager.add_months(anchor_month, month_offset)
            account_id = manager.ROTATION_ACCOUNT_IDS[
                month_offset % len(manager.ROTATION_ACCOUNT_IDS)
            ]
            with self.subTest(month=month, account_id=account_id):
                self.assertEqual(
                    manager.next_rotation_target_month(account_id, month),
                    month,
                )
                next_cycle = manager.add_months(month, 9)
                self.assertEqual(
                    manager.next_rotation_target_month(account_id, next_cycle),
                    next_cycle,
                )
                self.assertEqual(
                    manager.next_rotation_target_month(
                        account_id, next_cycle + timedelta(days=15)
                    ),
                    manager.add_months(next_cycle, 9),
                )

    def test_rotation_targets_repeat_every_nine_months_and_keep_window_through_day_14(self):
        schedule = manager.initialize_account_schedule({}, date(2026, 11, 20))
        self.assertEqual(schedule["2"]["target_ready_month"], "2027-06")
        self.assertEqual(schedule["1"]["target_ready_month"], "2027-07")
        self.assertEqual(manager.next_rotation_target_month(2, date(2028, 3, 14)), date(2028, 3, 1))
        self.assertEqual(manager.next_rotation_target_month(2, date(2028, 3, 15)), date(2028, 12, 1))

    def test_all_nine_ids_are_primary_and_kirtan_returns_in_tenth_month(self):
        expected_order = (2, 1, 3, 4, 5, 6, 7, 8, 9)
        self.assertEqual(manager.CORE_ACCOUNT_IDS, expected_order)
        self.assertEqual(manager.ACCOUNT_IDS, expected_order)
        self.assertEqual(manager.ROTATION_ACCOUNT_IDS, expected_order)
        self.assertEqual(manager.PARKED_ACCOUNT_IDS, ())

        state = {}
        schedule = manager.initialize_account_schedule(state, date(2026, 11, 20))
        expected_months = {
            "2": "2027-06", "1": "2027-07", "3": "2027-08",
            "4": "2027-09", "5": "2027-10", "6": "2027-11",
            "7": "2027-12", "8": "2028-01", "9": "2028-02",
        }
        self.assertEqual(
            {key: value["target_ready_month"] for key, value in schedule.items()},
            expected_months,
        )
        self.assertEqual(
            manager.next_rotation_target_month(2, date(2028, 3, 7)),
            date(2028, 3, 1),
        )

        six_month_rate = manager.minimum_weekly_rate_for_account_cycle(
            5000, date(2027, 6, 7), 6
        )
        seven_month_rate = manager.minimum_weekly_rate_for_account_cycle(
            5000, date(2027, 6, 7), 7
        )
        self.assertGreater(six_month_rate, 170)
        self.assertLessEqual(seven_month_rate, 170)

    def test_monthly_reminder_only_runs_between_20th_and_26th(self):
        self.set_empty_account_env()
        for account_id in (2, 1, 3):
            os.environ[f"MI_STORAGE_STATE_ACCOUNT{account_id}_B64"] = f"SESSION_{account_id}"
        state = {}
        manager.initialize_account_schedule(state, date(2026, 11, 28))
        self.assertIsNone(manager.monthly_setup_reminder(state, date(2027, 1, 19)))
        reminder = manager.monthly_setup_reminder(state, date(2027, 1, 20))
        self.assertIsNotNone(reminder)
        account_id, message = reminder
        self.assertEqual(account_id, 4)
        self.assertIn("by 2027-02-12", message)
        self.assertIn("September 2027 days 1-14", message)
        self.assertNotIn("calculated claim start", message)
        self.assertIn("No multi-day claim-probation wait is required", message)
        self.assertIn("successful read-only cloud diagnostic", message)
        self.assertIn("28 elapsed days", message)
        self.assertIn("nine active rotation accounts are enabled by default", message)
        self.assertIn("set ENABLE_DAILY_CLAIM_ACCOUNT4=false to pause one", message)
        self.assertIn("manual reauthentication succeeds", message)

    def test_reminder_moves_to_next_scheduled_account_when_secret_exists(self):
        self.set_empty_account_env()
        os.environ["MI_STORAGE_STATE_ACCOUNT2_B64"] = "SESSION_2"
        os.environ["MI_STORAGE_STATE_ACCOUNT1_B64"] = "SESSION_1"
        os.environ["MI_STORAGE_STATE_ACCOUNT3_B64"] = "SESSION_3"
        state = {}
        manager.initialize_account_schedule(state, date(2026, 11, 28))
        self.assertIsNone(manager.monthly_setup_reminder(state, date(2026, 12, 20)))
        reminder = manager.monthly_setup_reminder(state, date(2027, 1, 20))
        self.assertIsNotNone(reminder)
        self.assertEqual(reminder[0], 4)

    def test_sent_reminder_is_not_repeated_same_month(self):
        self.set_empty_account_env()
        state = {"monthly_reminders": {"2026-12": {"account_id": 3}}}
        manager.initialize_account_schedule(state, date(2026, 11, 28))
        self.assertIsNone(manager.monthly_setup_reminder(state, date(2026, 12, 22)))

    def test_parse_points_and_readiness(self):
        self.assertEqual(manager.parse_points("1,234"), 1234)
        self.assertEqual(manager.parse_points(5000), 5000)
        self.assertIsNone(manager.parse_points(True))
        self.assertIsNone(manager.parse_points(None))
        self.assertIsNone(manager.parse_points(-1))
        self.assertIsNone(manager.parse_points("-1"))
        self.assertIsNone(manager.parse_points("balance: 5000"))
        self.assertIsNone(manager.parse_points("12,34"))
        self.assertEqual(
            manager.projected_readiness(5000, 5000, 170, date(2026, 11, 28)),
            "target reached; daily checks will continue",
        )
        self.assertIn("about 7 days", manager.projected_readiness(4830, 5000, 170, date(2026, 11, 28)))


    def test_faster_observed_pace_delays_future_account_activation(self):
        state = {
            "accounts": {
                "3": {
                    "points_history": [
                        {"date": "2027-01-01", "points": 100},
                        {"date": "2027-01-29", "points": 1100},
                    ]
                }
            }
        }
        schedule = manager.initialize_account_schedule(state, date(2026, 11, 28))
        manager.refresh_pacing_schedule(state, schedule, date(2027, 1, 30), 5000, 170)
        self.assertEqual(schedule["4"]["planning_rate_points_per_week"], 250.0)
        self.assertEqual(schedule["4"]["planned_activation_date"], "2027-04-20")

    def test_account_history_requires_28_elapsed_days_and_uses_net_gain(self):
        account_state = {
            "points_history": [
                {"date": "2027-01-01", "points": 100},
                {"date": "2027-01-15", "points": 200},
                {"date": "2027-01-28", "points": 250},
            ]
        }
        self.assertIsNone(manager.estimate_account_weekly_rate(account_state, date(2027, 1, 28)))
        account_state["points_history"].append({"date": "2027-01-29", "points": 300})
        self.assertEqual(manager.estimate_account_weekly_rate(account_state, date(2027, 1, 29)), 50.0)

    def test_first_cycle_window_excludes_today_after_successful_claim(self):
        active = {
            "claim_started_on": "2026-11-28",
            "last_known_points": 560,
            "claim_probation": {"successful_days": ["2026-12-01", "2026-12-02"]},
        }
        pace_start, projection_start = manager.first_cycle_pace_dates(
            active, date(2026, 12, 2), date(2027, 6, 7), 5000, 170
        )
        self.assertEqual(pace_start, date(2026, 12, 3))
        self.assertEqual(projection_start, date(2026, 12, 2))
        self.assertEqual(
            manager.required_weekly_rate_for_window(
                560, 5000, pace_start, date(2027, 6, 14)
            ),
            160.2,
        )

        active["claim_probation"]["successful_days"] = ["2026-12-01"]
        pace_start, projection_start = manager.first_cycle_pace_dates(
            active, date(2026, 12, 2), date(2027, 6, 7), 5000, 170
        )
        self.assertEqual(pace_start, date(2026, 12, 2))
        self.assertEqual(projection_start, date(2026, 12, 2))

    def test_unstarted_first_cycle_uses_planned_activation_as_both_dates(self):
        pending = {"last_known_points": 0}
        expected = manager.calculate_activation_date(
            date(2027, 12, 7), 0, 5000, 170
        )
        pace_start, projection_start = manager.first_cycle_pace_dates(
            pending, date(2026, 12, 2), date(2027, 12, 7), 5000, 170
        )
        self.assertEqual(pace_start, expected)
        self.assertEqual(projection_start, expected)

    def test_pacing_wait_only_applies_before_start_and_below_target(self):
        state = {"accounts": {"3": {"last_known_points": 1200}}}
        schedule = {"3": {"planned_activation_date": "2027-03-20"}}
        self.assertTrue(manager.account_waiting_for_pacing(3, state, schedule, date(2027, 3, 19), 5000))
        self.assertFalse(manager.account_waiting_for_pacing(3, state, schedule, date(2027, 3, 20), 5000))
        state["accounts"]["3"]["last_known_points"] = 5000
        self.assertFalse(manager.account_waiting_for_pacing(3, state, schedule, date(2027, 3, 1), 5000))

    def test_started_account_never_gets_repaused_by_rate_recalculation(self):
        state = {
            "accounts": {
                "3": {
                    "claim_started_on": "2027-01-13",
                    "points_history": [
                        {"date": "2027-01-01", "points": 100},
                        {"date": "2027-01-29", "points": 1100},
                    ],
                }
            }
        }
        schedule = manager.initialize_account_schedule(state, date(2026, 11, 28))
        manager.refresh_pacing_schedule(state, schedule, date(2027, 2, 1), 5000, 170)
        self.assertEqual(schedule["3"]["planned_activation_date"], "2027-01-13")
        self.assertIn("never paused", schedule["3"]["pacing_source"])

    def test_failure_and_success_result_classification(self):
        self.assertTrue(manager.is_failure_record({"result": "AMBIGUOUS_SELECTOR", "exit_code": 1}))
        self.assertTrue(manager.is_failure_record({"result": "ERROR_DIAGNOSTIC_NOT_CREATED", "exit_code": 0}))
        self.assertTrue(manager.is_success_record({"result": "ALREADY_CLAIMED_NO_ACTION"}))
        self.assertTrue(manager.is_success_record({"result": "DAILY_CLAIM_UI_CONFIRMED"}))
        self.assertFalse(manager.is_failure_record({"result": "DIAGNOSTIC_ONLY", "exit_code": 0}))
        self.assertFalse(manager.is_failure_record({"result": "SKIPPED_CLAIMS_DISABLED", "exit_code": None}))

    def test_state_file_round_trip(self):
        sample = {"version": 1, "accounts": {"3": {"last_known_points": 100}}, "monthly_reminders": {}}
        manager.save_state(sample)
        self.assertEqual(manager.load_state(), sample)

    def test_diagnostic_copy_failure_does_not_raise(self):
        manager.ARTIFACTS_DIR.mkdir(parents=True)
        source = manager.ARTIFACTS_DIR / "diagnostic.txt"
        source.write_text("result=DAILY_CLAIM_UI_CONFIRMED\n", encoding="utf-8")
        with patch.object(manager.shutil, "copy2", side_effect=OSError("simulated copy error")):
            result = manager.copy_run_artifacts(3, "20261128T000000Z", set(), None)
        self.assertIsNone(result)

    def test_artifact_directory_creation_failure_does_not_raise(self):
        manager.ARTIFACTS_DIR.mkdir(parents=True)
        source = manager.ARTIFACTS_DIR / "diagnostic.txt"
        source.write_text("result=DAILY_CLAIM_UI_CONFIRMED\\n", encoding="utf-8")
        with patch.object(Path, "mkdir", side_effect=OSError("simulated directory error")):
            result = manager.copy_run_artifacts(3, "20261128T000000Z", set(), None)
        self.assertIsNone(result)

    def test_run_one_account_isolates_session_and_updates_balance(self):
        manager.CLAIM_SCRIPT.write_text("# mocked claim entrypoint\n", encoding="utf-8")
        manager.ARTIFACTS_DIR.mkdir(parents=True)
        diagnostic = manager.ARTIFACTS_DIR / "diagnostic.txt"
        diagnostic.write_text("result=OLD\nbefore_points=1\nafter_points=1\n", encoding="utf-8")
        os.environ["MI_STORAGE_STATE_ACCOUNT3_B64"] = "ENCODED_SESSION_3"
        os.environ["MI_STORAGE_STATE_ACCOUNT4_B64"] = "ENCODED_SESSION_4"
        os.environ["ENABLE_DAILY_CLAIM_ACCOUNT3"] = "true"
        os.environ["ENABLE_DAILY_CLAIM_ACCOUNT4"] = "true"

        def fake_run(command, **kwargs):
            child_env = kwargs["env"]
            self.assertEqual(child_env["MI_STORAGE_STATE_B64"], "ENCODED_SESSION_3")
            self.assertEqual(child_env["XIAOMI_ADAPTIVE_CONTROLLER"], "true")
            self.assertEqual(child_env["XIAOMI_ACCOUNT_ANNUAL_BUDGET_ALLOWED"], "true")
            self.assertNotIn("MI_STORAGE_STATE_ACCOUNT4_B64", child_env)
            self.assertNotIn("MI_STORAGE_STATE_ACCOUNT3_B64", child_env)
            diagnostic.write_text(
                "result=DAILY_CLAIM_VERIFIED_POINTS_INCREASED\n"
                "before_points=500\nafter_points=520\n",
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(command, 0)

        state = {"accounts": {}, "monthly_reminders": {}}
        with patch.object(manager.subprocess, "run", side_effect=fake_run):
            record = manager.run_one_account(
                3, state, "claim", 540, annual_budget_allowed=True
            )

        self.assertEqual(record["label"], "MAYUR")
        self.assertEqual(state["accounts"]["3"]["label"], "MAYUR")
        self.assertEqual(record["result"], "DAILY_CLAIM_VERIFIED_POINTS_INCREASED")
        self.assertTrue(record["browser_launched"])
        self.assertEqual(record["before_points"], 500)
        self.assertEqual(record["after_points"], 520)
        self.assertEqual(record["known_points"], 520)
        self.assertEqual(state["accounts"]["3"]["last_known_points"], 520)
        self.assertIn("claim_started_on", state["accounts"]["3"])
        self.assertEqual(len(state["accounts"]["3"]["points_history"]), 1)
        self.assertEqual(state["accounts"]["3"]["points_history"][0]["points"], 520)
        self.assertTrue(Path(manager.ROOT / record["diagnostic_artifact"]).is_file())


    def test_old_last_known_balance_is_not_added_as_new_history_sample(self):
        manager.CLAIM_SCRIPT.write_text("# mocked claim entrypoint\\n", encoding="utf-8")
        manager.ARTIFACTS_DIR.mkdir(parents=True)
        os.environ["MI_STORAGE_STATE_ACCOUNT3_B64"] = "ENCODED_SESSION_3"
        os.environ["ENABLE_DAILY_CLAIM_ACCOUNT3"] = "true"

        def fake_run(command, **kwargs):
            (manager.ARTIFACTS_DIR / "diagnostic.txt").write_text(
                "result=ALREADY_CLAIMED_NO_ACTION\\nbefore_points=None\\nafter_points=None\\n",
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(command, 0)

        state = {"accounts": {"3": {"last_known_points": 800}}}
        with patch.object(manager.subprocess, "run", side_effect=fake_run):
            record = manager.run_one_account(3, state, "claim", 540)

        self.assertEqual(record["known_points"], 800)
        self.assertNotIn("points_history", state["accounts"]["3"])

    def test_account_at_5000_points_is_still_run(self):
        manager.CLAIM_SCRIPT.write_text("# mocked claim entrypoint\n", encoding="utf-8")
        manager.ARTIFACTS_DIR.mkdir(parents=True)
        os.environ["MI_STORAGE_STATE_ACCOUNT3_B64"] = "ENCODED_SESSION_3"
        os.environ["ENABLE_DAILY_CLAIM_ACCOUNT3"] = "true"

        def fake_run(command, **kwargs):
            (manager.ARTIFACTS_DIR / "diagnostic.txt").write_text(
                "result=ALREADY_CLAIMED_NO_ACTION\nbefore_points=5000\nafter_points=5000\n",
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(command, 0)

        state = {"accounts": {"3": {"last_known_points": 5000}}}
        with patch.object(manager.subprocess, "run", side_effect=fake_run) as mocked:
            record = manager.run_one_account(3, state, "claim", 540)

        mocked.assert_called_once()
        self.assertEqual(record["result"], "ALREADY_CLAIMED_NO_ACTION")
        self.assertEqual(record["known_points"], 5000)
        self.assertTrue(manager.is_success_record(record))

    def test_account_timeout_is_recorded_as_failure(self):
        manager.CLAIM_SCRIPT.write_text("# mocked claim entrypoint\n", encoding="utf-8")
        os.environ["MI_STORAGE_STATE_ACCOUNT3_B64"] = "ENCODED_SESSION_3"
        os.environ["ENABLE_DAILY_CLAIM_ACCOUNT3"] = "true"
        with patch.object(
            manager.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(["python", "claim.py"], 540),
        ):
            record = manager.run_one_account(3, {"accounts": {}}, "claim", 540)
        self.assertEqual(record["exit_code"], 124)
        self.assertEqual(record["result"], "ERROR_ACCOUNT_TIMEOUT")
        self.assertTrue(manager.is_failure_record(record))


    def test_ready_milestone_is_queued_once_per_full_cycle(self):
        account = {"last_known_points": 4990}
        first = manager.observe_balance_change(
            account, 5000, 5000, "2027-06-01T00:15:00+05:30"
        )
        self.assertIn("ready_milestone", first)
        self.assertEqual(account["ready_notification_pending"]["balance"], 5000)
        self.assertTrue(account["ready_cycle_open"])
        second = manager.observe_balance_change(
            account, 5010, 5000, "2027-06-02T00:15:00+05:30"
        )
        self.assertNotIn("ready_milestone", second)
        self.assertEqual(account["ready_cycle_number"], 1)

    def test_balance_drop_detects_spend_and_closes_full_cycle(self):
        account = {
            "last_known_points": 5010,
            "ready_cycle_open": True,
            "ready_cycle_number": 1,
            "spend_seen_since_ready": False,
        }
        event = manager.observe_balance_change(
            account, 2210, 5000, "2027-06-12T00:15:00+05:30"
        )
        self.assertEqual(event["balance_decrease"]["decrease_points"], 2800)
        self.assertEqual(account["points_history"], [{"date": "2027-06-12", "points": 2210}])
        self.assertEqual(account["points_history_reset_on"], "2027-06-12")
        self.assertFalse(account["ready_cycle_open"])
        self.assertTrue(account["spend_seen_since_ready"])
        self.assertEqual(account["last_known_points"], 2210)
        self.assertIsNotNone(account["balance_decrease_pending"])

    def test_partial_spend_sets_proportional_recovery_date_from_actual_remaining_gap(self):
        anchor = date(2027, 8, 7)
        account = {
            "last_known_points": 5000,
            "ready_cycle_open": True,
            "ready_cycle_number": 1,
            "ready_cycle_opened_at": "2027-08-07T10:00:00+05:30",
            "spend_seen_since_ready": False,
        }
        event = manager.observe_balance_change(
            account, 3200, 5000, "2027-08-07T18:00:00+05:30"
        )
        self.assertEqual(event["balance_decrease"]["decrease_points"], 1800)
        self.assertEqual(account["recovery_anchor_date"], anchor.isoformat())
        self.assertEqual(account["recovery_gap_points"], 1800)
        self.assertEqual(account["recovery_target_date"], "2027-11-14")
        self.assertEqual(account["recovery_target_month"], "2027-11")
        self.assertIn("cause_not_inferred", account["recovery_planning_basis"])
        self.assertFalse(account["ready_cycle_open"])

    def test_full_spend_uses_full_nine_month_recovery_window(self):
        account = {
            "last_known_points": 5000,
            "ready_cycle_open": True,
            "ready_cycle_number": 1,
            "ready_cycle_opened_at": "2027-08-07T10:00:00+05:30",
        }
        manager.observe_balance_change(
            account, 0, 5000, "2027-08-07T18:00:00+05:30"
        )
        self.assertEqual(account["recovery_gap_points"], 5000)
        self.assertEqual(account["recovery_target_date"], "2028-05-07")
        self.assertEqual(account["recovery_target_month"], "2028-05")

    def test_partial_spend_examples_match_proportional_recovery_calendar(self):
        anchor = date(2027, 8, 7)
        cases = (
            (3800, date(2027, 10, 12)),  # 1,200 points used
            (3200, date(2027, 11, 14)),  # 1,800 points used
            (2500, date(2027, 12, 22)),  # 2,500 points used
            (2200, date(2028, 1, 8)),    # 2,800 points used
            (1700, date(2028, 2, 4)),    # 3,300 points used
            (0, date(2028, 5, 7)),       # full 5,000 points used
        )
        for remaining_balance, expected_date in cases:
            with self.subTest(remaining_balance=remaining_balance):
                due_date, full_cycle_days = manager.proportional_recovery_target_date(
                    anchor, remaining_balance, 5000
                )
                self.assertEqual(full_cycle_days, 274)
                self.assertEqual(due_date, expected_date)

    def test_additional_decrease_recalculates_same_refill_cycle_anchor(self):
        account = {
            "last_known_points": 3200,
            "ready_cycle_open": False,
            "recovery_anchor_date": "2027-08-07",
            "recovery_full_cycle_days": 274,
        }
        manager.observe_balance_change(
            account, 2500, 5000, "2027-09-01T18:00:00+05:30"
        )
        self.assertEqual(account["recovery_anchor_date"], "2027-08-07")
        self.assertEqual(account["recovery_gap_points"], 2500)
        self.assertEqual(account["recovery_full_cycle_days"], 274)
        self.assertEqual(account["recovery_target_date"], "2027-12-22")

    def test_first_partial_spend_anchors_to_observed_decrease_not_original_ready_date(self):
        account = {
            "last_known_points": 5000,
            "ready_cycle_open": True,
            "ready_cycle_opened_at": "2027-08-07T10:00:00+05:30",
            "spend_seen_since_ready": False,
        }
        manager.observe_balance_change(
            account, 3200, 5000, "2027-08-20T18:00:00+05:30"
        )
        self.assertEqual(account["recovery_anchor_date"], "2027-08-20")
        self.assertEqual(account["recovery_gap_points"], 1800)
        self.assertEqual(account["recovery_target_date"], "2027-11-27")

    def test_ordinary_positive_earning_does_not_reanchor_proportional_recovery(self):
        account = {
            "last_known_points": 3200,
            "ready_cycle_open": False,
            "recovery_anchor_date": "2027-08-20",
            "recovery_target_date": "2027-11-27",
            "recovery_full_cycle_days": 274,
            "recovery_gap_points": 1800,
        }
        manager.observe_balance_change(
            account, 4000, 5000, "2027-09-20T01:00:00+05:30"
        )
        self.assertEqual(account["recovery_anchor_date"], "2027-08-20")
        self.assertEqual(account["recovery_target_date"], "2027-10-14")
        self.assertEqual(account["recovery_gap_points"], 1000)

    def test_refill_window_gate_does_not_allocate_partial_balance_before_due_month(self):
        self.set_empty_account_env()
        os.environ["MI_STORAGE_STATE_ACCOUNT3_B64"] = "SESSION_3"
        os.environ["ENABLE_DAILY_CLAIM_ACCOUNT3"] = "true"
        state = {"accounts": {"3": {}}}
        self.mark_calendar_ready(state, 3, 5000, observed_on="2027-08-08")
        account = state["accounts"]["3"]
        account["ready_cycle_open"] = True
        account["ready_cycle_number"] = 1
        account["ready_cycle_opened_at"] = "2027-08-07T10:00:00+05:30"
        manager.observe_balance_change(
            account, 3200, 5000, "2027-08-07T18:00:00+05:30"
        )
        account["points_updated_utc"] = "2027-08-08T04:00:00Z"
        # A below-target wallet movement invalidates the previous point-lot
        # inventory. The scheduler test must model the owner's verified
        # post-redemption lot reconciliation before asserting refill eligibility.
        manager.mi_points_ledger.reconcile_calendar_year(
            account,
            year=2027,
            credited_points_before_tracking=0,
            reconciled_through="2027-08-07",
            source="test fixture: verified post-redemption Xiaomi point lots",
            current_balance_points=3200,
            verified_point_lots=[{
                "credited_on": "2025-01-01",
                "expires_on": "2041-12-31",
                "remaining_points": 3200,
                "source": "test fixture only",
            }],
        )
        self.assertFalse(
            manager.account_can_fill_monthly_slot(
                3, state, date(2027, 8, 8), date(2027, 10, 1), 5000
            )
        )
        self.assertTrue(
            manager.account_can_fill_monthly_slot(
                3, state, date(2027, 8, 8), date(2027, 11, 1), 5000
            )
        )

    def test_proportional_recovery_projection_is_not_faster_than_measured_earning_pace(self):
        state = {
            "accounts": {
                "3": {
                    "last_known_points": 3200,
                    "claim_started_on": "2027-08-07",
                    "recovery_anchor_date": "2027-08-07",
                    "recovery_target_date": "2027-11-14",
                    "recovery_full_cycle_days": 274,
                    "xiaomi_has_signed_today": True,
                    "xiaomi_streak_observed_at": "2027-09-04T01:00:00+05:30",
                    "points_history": [
                        {"date": "2027-08-07", "points": 3200},
                        {"date": "2027-09-04", "points": 3300},
                    ],
                }
            },
            "account_schedule": {
                "3": {"planned_activation_date": "2027-08-07"}
            },
        }
        ready, pace, source, measured = manager._estimated_ready_date(
            state, 3, date(2027, 9, 4), 5000, 170
        )
        self.assertEqual(measured, 25.0)
        self.assertEqual(pace, 25.0)
        self.assertIn("measured/assumed earning pace", source)
        # 1,800 remaining at 25 net points/week takes 504 days, starting tomorrow
        # because today's balance already includes today's check-in.
        self.assertEqual(ready, date(2027, 9, 5) + timedelta(days=504))
        self.assertGreater(ready, date(2027, 11, 14))

    def test_measured_slow_account_cannot_fill_slot_using_only_maximum_theoretical_tiers(self):
        self.set_empty_account_env()
        os.environ["MI_STORAGE_STATE_ACCOUNT3_B64"] = "SESSION_3"
        os.environ["ENABLE_DAILY_CLAIM_ACCOUNT3"] = "true"
        state = {"accounts": {}}
        self.mark_calendar_ready(state, 3, 3200, start_on="2027-08-07")
        account = state["accounts"]["3"]
        account["recovery_anchor_date"] = "2027-08-07"
        account["recovery_target_date"] = "2027-11-14"
        account["recovery_full_cycle_days"] = 274
        account["xiaomi_has_signed_today"] = True
        account["xiaomi_streak_observed_at"] = "2027-09-04T01:00:00+05:30"
        account["points_history"] = [
            {"date": "2027-08-07", "points": 3200},
            {"date": "2027-09-04", "points": 3300},
        ]
        self.assertFalse(
            manager.account_can_fill_monthly_slot(
                3, state, date(2027, 9, 4), date(2029, 1, 1), 5000
            )
        )
        self.assertTrue(
            manager.account_can_fill_monthly_slot(
                3, state, date(2027, 9, 4), date(2029, 2, 1), 5000
            )
        )

    def test_partial_redemption_keeps_account_ready_when_balance_stays_above_5000(self):
        account = {
            "last_known_points": 7000,
            "ready_cycle_open": True,
            "ready_cycle_number": 1,
            "spend_seen_since_ready": False,
        }
        event = manager.observe_balance_change(
            account, 6000, 5000, "2027-06-12T00:15:00+05:30"
        )
        self.assertEqual(event["balance_decrease"]["decrease_points"], 1000)
        self.assertTrue(account["ready_cycle_open"])
        self.assertTrue(account["spend_seen_since_ready"])
        self.assertEqual(account["ready_balance_last_seen"], 6000)

    def test_unreconciled_current_year_ledger_blocks_below_target_monthly_candidate(self):
        self.set_empty_account_env()
        os.environ["MI_STORAGE_STATE_ACCOUNT3_B64"] = "SESSION_3"
        os.environ["ENABLE_DAILY_CLAIM_ACCOUNT3"] = "true"
        state = {"accounts": {}}
        self.mark_calendar_ready(state, 3, 3200)
        state["accounts"]["3"].pop("mi_points_ledger", None)

        self.assertFalse(
            manager.account_is_calendar_ready(
                3, state, date(2026, 12, 6), 5000
            )
        )

        # A current-year candidate that needs only 10 points is feasible on
        # reward pace alone, but cannot be released without a verified ledger.
        state["accounts"]["3"]["last_known_points"] = 4990
        self.assertFalse(
            manager.account_can_fill_monthly_slot(
                3, state, date(2026, 12, 6), date(2026, 12, 1), 5000
            )
        )

        # A currently observed 5,000 balance needs no new earning budget.
        state["accounts"]["3"]["last_known_points"] = 5000
        state["accounts"]["3"]["points_updated_utc"] = "2026-12-06T04:00:00Z"
        self.assertTrue(
            manager.account_can_fill_monthly_slot(
                3, state, date(2026, 12, 6), date(2026, 12, 1), 5000
            )
        )

    def test_stale_5000_wallet_snapshot_is_not_treated_as_live_monthly_readiness(self):
        self.set_empty_account_env()
        os.environ["MI_STORAGE_STATE_ACCOUNT3_B64"] = "SESSION_3"
        os.environ["ENABLE_DAILY_CLAIM_ACCOUNT3"] = "true"
        state = {"accounts": {}}
        self.mark_calendar_ready(state, 3, 5000, observed_on="2026-12-06")
        account = state["accounts"]["3"]
        account["points_updated_utc"] = "2026-12-05T06:30:00Z"

        stale = manager.account_projected_balance_at_month_start(
            account, date(2026, 12, 6), date(2026, 12, 1), 5000
        )
        self.assertFalse(stale["verified"])
        self.assertFalse(
            manager.account_can_fill_monthly_slot(
                3, state, date(2026, 12, 6), date(2026, 12, 1), 5000
            )
        )
        self.assertFalse(
            manager.account_is_calendar_ready(3, state, date(2026, 12, 6), 5000)
        )

        # The same stale snapshot must not be used for a future expiry projection.
        account["last_known_points"] = 4000
        account["mi_points_ledger"]["verified_point_lots"][0]["remaining_points"] = 4000
        future_stale = manager.account_projected_balance_at_month_start(
            account, date(2026, 12, 6), date(2027, 1, 1), 5000
        )
        self.assertFalse(future_stale["verified"])
        account["last_known_points"] = 5000
        account["mi_points_ledger"]["verified_point_lots"][0]["remaining_points"] = 5000

        account["points_updated_utc"] = "2026-12-06T04:00:00Z"
        fresh = manager.account_projected_balance_at_month_start(
            account, date(2026, 12, 6), date(2026, 12, 1), 5000
        )
        self.assertTrue(fresh["verified"])
        self.assertEqual(fresh["status"], "LIVE_BALANCE_OBSERVED_IN_ACTIVE_WINDOW")
        self.assertTrue(
            manager.account_can_fill_monthly_slot(
                3, state, date(2026, 12, 6), date(2026, 12, 1), 5000
            )
        )

    def test_future_month_summary_does_not_mark_expiring_5000_balance_policy_ready(self):
        self.set_empty_account_env()
        os.environ["MI_STORAGE_STATE_ACCOUNT2_B64"] = "SESSION_2"
        os.environ["ENABLE_DAILY_CLAIM_ACCOUNT2"] = "true"
        state = {"accounts": {}}
        self.mark_calendar_ready(state, 2, 5000, observed_on="2026-12-06")
        account = state["accounts"]["2"]
        account["mi_points_ledger"]["verified_point_lots"] = [{
            "credited_on": "2026-06-01",
            "remaining_points": 5000,
            "estimated_expires_on": "2027-03-31",
            "expiry_date_is_estimate": False,
            "source": "test: verified Xiaomi expiry",
        }]
        today = date(2026, 12, 6)
        manager.initialize_account_schedule(state, today, 170)
        manager.update_dynamic_monthly_calendar(state, today, 5000, 170)

        june = next(
            item for item in state["annual_calendar"]
            if item["month"] == "2027-06"
        )
        self.assertEqual(june["observed_wallet_balance"], 5000)
        self.assertEqual(june["projected_balance_at_window_start"], 0)
        self.assertEqual(june["points_expiring_before_window"], 5000)
        self.assertNotEqual(june["slot_status"], "ON_TRACK")
        self.assertFalse(state["next_month_candidate"]["current_slot_policy_ready"])

    def test_monthly_slot_diagnostic_reports_unreconciled_lots_not_active_claim_verification(self):
        self.set_empty_account_env()
        state = {"accounts": {}}
        today = date(2026, 12, 7)
        for account_id in manager.ROTATION_ACCOUNT_IDS:
            os.environ[f"MI_STORAGE_STATE_ACCOUNT{account_id}_B64"] = f"SESSION_{account_id}"
            os.environ[f"ENABLE_DAILY_CLAIM_ACCOUNT{account_id}"] = "true"
            self.mark_calendar_ready(
                state, account_id, 500 + account_id * 10,
                observed_on=today.isoformat(),
            )
            ledger = state["accounts"][str(account_id)]["mi_points_ledger"]
            ledger["point_lots_reconciled"] = False
            ledger["point_lot_reconciliation_reason"] = (
                "Opening balance contains pre-tracking points with unknown credit dates."
            )

        manager.initialize_account_schedule(state, today, 170)
        eligible, blocker = manager.account_monthly_slot_eligibility(
            2, state, today, date(2027, 6, 1), 5000
        )
        self.assertFalse(eligible)
        self.assertEqual(blocker, "POINT_LOTS_UNRECONCILED")

        plan = manager.update_dynamic_monthly_calendar(state, today, 5000, 170)
        self.assertEqual(plan["current_slot_account_id"], 2)
        self.assertFalse(plan["current_slot_available"])
        self.assertEqual(plan["current_slot_blocker_status"], "POINT_LOTS_UNRECONCILED")
        self.assertEqual(
            plan["replacement_blocker_counts"],
            {"POINT_LOTS_UNRECONCILED": len(manager.ROTATION_ACCOUNT_IDS)},
        )
        self.assertIn("POINT_LOTS_UNRECONCILED", plan["slot_replacement_reason"])
        self.assertIn("does not by itself mean the saved login sessions are expired", plan["slot_replacement_reason"])
        self.assertNotIn("active-claim verification", plan["slot_replacement_reason"])
        self.assertEqual(
            sum(
                manager.account_is_rotation_eligible(account_id, state)
                for account_id in manager.ROTATION_ACCOUNT_IDS
            ),
            len(manager.ROTATION_ACCOUNT_IDS),
        )

    def test_dynamic_calendar_ranks_configured_accounts_before_unconfigured_placeholders(self):
        self.set_empty_account_env()
        for account_id in (1, 2):
            os.environ[f"MI_STORAGE_STATE_ACCOUNT{account_id}_B64"] = f"SESSION_{account_id}"
            os.environ[f"ENABLE_DAILY_CLAIM_ACCOUNT{account_id}"] = "true"

        state = {"accounts": {}}
        self.mark_calendar_ready(state, 2, 5000, observed_on="2026-12-06")
        self.mark_calendar_ready(state, 1, 3000, observed_on="2026-12-06")
        self.mark_calendar_ready(state, 3, 4900, observed_on="2026-12-06")  # Higher balance, but no session secret.
        manager.initialize_account_schedule(state, date(2026, 11, 28))

        manager.update_dynamic_monthly_calendar(
            state, date(2026, 12, 6), 5000, 170
        )

        self.assertEqual(state["account_schedule"]["2"]["target_ready_month"], "2027-06")
        self.assertEqual(state["account_schedule"]["1"]["target_ready_month"], "2027-07")
        self.assertEqual(state["account_schedule"]["3"]["target_ready_month"], "2027-08")

    def test_next_month_dynamic_choice_uses_fastest_enabled_balance_and_preserves_current_slot(self):
        self.set_empty_account_env()
        # June 2027 is KIRTAN's already assigned slot.
        os.environ["MI_STORAGE_STATE_ACCOUNT2_B64"] = "SESSION_2"
        os.environ["ENABLE_DAILY_CLAIM_ACCOUNT2"] = "true"
        os.environ["MI_STORAGE_STATE_ACCOUNT1_B64"] = "SESSION_1"
        os.environ["ENABLE_DAILY_CLAIM_ACCOUNT1"] = "true"
        os.environ["MI_STORAGE_STATE_ACCOUNT3_B64"] = "SESSION_3"
        os.environ["ENABLE_DAILY_CLAIM_ACCOUNT3"] = "true"
        state = {
            "accounts": {
                "1": {"last_known_points": 1000},
                "2": {"last_known_points": 520},
                "3": {"last_known_points": 4900},
            }
        }
        for account_id, points in ((1, 1000), (2, 520), (3, 4900)):
            self.mark_calendar_ready(state, account_id, points, observed_on="2026-11-28")
        schedule = manager.initialize_account_schedule(state, date(2026, 11, 28))
        plan = manager.update_dynamic_monthly_calendar(
            state, date(2026, 11, 28), 5000, 170
        )
        self.assertEqual(plan["current_slot_account_id"], 2)
        self.assertEqual(plan["account_id"], 3)
        self.assertEqual(plan["month"], "2027-07")
        self.assertTrue(plan["selected_from_enabled_account"])
        self.assertEqual(schedule["2"]["target_ready_month"], "2027-06")
        self.assertEqual(schedule["3"]["target_ready_month"], "2027-07")


    def test_dynamic_calendar_assignment_survives_next_daily_initialization(self):
        self.set_empty_account_env()
        for account_id in (2, 1, 3):
            os.environ[f"MI_STORAGE_STATE_ACCOUNT{account_id}_B64"] = f"SESSION_{account_id}"
            os.environ[f"ENABLE_DAILY_CLAIM_ACCOUNT{account_id}"] = "true"
        state = {"accounts": {"2": {"last_known_points": 520}, "1": {"last_known_points": 100}, "3": {"last_known_points": 4900}}}
        for account_id, points in ((2, 520), (1, 100), (3, 4900)):
            self.mark_calendar_ready(state, account_id, points, observed_on="2026-11-28")
        schedule = manager.initialize_account_schedule(state, date(2026, 11, 28))
        plan = manager.update_dynamic_monthly_calendar(state, date(2026, 11, 28), 5000, 170)
        assigned = schedule["3"]["target_ready_month"]
        self.assertEqual(assigned, "2027-07")
        next_day = manager.initialize_account_schedule(state, date(2026, 11, 29))
        self.assertEqual(next_day["3"]["target_ready_month"], "2027-07")
        self.assertEqual(next_day["2"]["target_ready_month"], "2027-06")
        self.assertEqual(state["calendar_version"], 5)


    def test_new_account_requires_seven_successful_claim_days_and_seven_elapsed_days(self):
        self.set_empty_account_env()
        os.environ["MI_STORAGE_STATE_ACCOUNT3_B64"] = "SESSION_3"
        state = {"accounts": {"3": {}}}
        manager.initialize_account_claim_probation(state)
        account = state["accounts"]["3"]
        for offset in range(7):
            day = date(2027, 1, 1) + manager.timedelta(days=offset)
            result = (
                "DAILY_CLAIM_VERIFIED_POINTS_INCREASED"
                if offset == 0 else "ALREADY_CLAIMED_NO_ACTION"
            )
            manager.record_account_claim_probation_result(account, result, day.isoformat())
        progress = manager.account_claim_probation_progress(state, 3, date(2027, 1, 7))
        self.assertEqual(progress["successful_days"], 7)
        self.assertEqual(progress["automated_claim_days"], 1)
        self.assertFalse(progress["complete"])
        manager.record_account_claim_probation_result(
            account, "ALREADY_CLAIMED_NO_ACTION", "2027-01-08"
        )
        self.assertTrue(
            manager.account_claim_probation_progress(state, 3, date(2027, 1, 8))["complete"]
        )

    def test_already_claimed_no_action_alone_does_not_prove_bot_can_click(self):
        account = {
            "session_fingerprint": "fingerprint",
            "claim_probation": {
                "session_fingerprint": "fingerprint",
                "started_on": "2027-01-01",
                "successful_days": [f"2027-01-0{n}" for n in range(1, 8)],
                "automated_claim_days": [],
                "attempt_days": [f"2027-01-0{n}" for n in range(1, 8)],
                "failed_days": [],
            },
        }
        state = {"accounts": {"3": account}}
        self.assertFalse(
            manager.account_claim_probation_progress(state, 3, date(2027, 1, 8))["complete"]
        )

    def test_replacing_session_secret_restarts_probation_and_pace_history(self):
        old_fp = hashlib.sha256(b"OLD_SESSION").hexdigest()
        os.environ["MI_STORAGE_STATE_ACCOUNT3_B64"] = "OLD_SESSION"
        account = {
            "session_fingerprint": old_fp,
            "claim_probation": {
                "session_fingerprint": old_fp,
                "started_on": "2027-01-01",
                "attempt_days": ["2027-01-01"],
                "successful_days": ["2027-01-01"],
                "automated_claim_days": ["2027-01-01"],
                "failed_days": [],
            },
            "points_history": [{"date": "2027-01-01", "points": 100}],
        }
        state = {"accounts": {"3": account}}
        os.environ["MI_STORAGE_STATE_ACCOUNT3_B64"] = "FRESH_SESSION"
        manager.initialize_account_claim_probation(state)
        self.assertEqual(
            account["session_fingerprint"], hashlib.sha256(b"FRESH_SESSION").hexdigest()
        )
        self.assertIsNone(account["claim_probation"]["started_on"])
        self.assertEqual(account["claim_probation"]["successful_days"], [])
        self.assertEqual(account["points_history"], [])
        self.assertFalse(
            manager.account_claim_probation_progress(state, 3, date(2027, 1, 8))["complete"]
        )

    def test_login_required_resets_claim_probation_and_pace_history(self):
        account = {
            "session_fingerprint": "fingerprint",
            "claim_probation": {
                "session_fingerprint": "fingerprint",
                "started_on": "2027-01-01",
                "successful_days": ["2027-01-01"],
                "automated_claim_days": ["2027-01-01"],
            },
            "points_history": [{"date": "2027-01-01", "points": 100}],
        }
        manager.update_account_session_health(
            account, "LOGIN_REQUIRED", "2027-01-02T00:00:00+05:30"
        )
        self.assertIsNone(account["claim_probation"]["started_on"])
        self.assertEqual(account["claim_probation"]["successful_days"], [])
        self.assertEqual(account["points_history"], [])


    def test_calendar_eligibility_requires_break_even_pace_or_existing_target_balance(self):
        self.set_empty_account_env()
        os.environ["MI_STORAGE_STATE_ACCOUNT3_B64"] = "SESSION_3"
        os.environ["ENABLE_DAILY_CLAIM_ACCOUNT3"] = "true"
        state = {"accounts": {"3": {}}}
        self.mark_calendar_ready(state, 3, 1000, observed_on="2027-01-29")
        state["accounts"]["3"]["points_history"] = [
            {"date": "2027-01-01", "points": 0},
            {"date": "2027-01-29", "points": 280},
        ]
        self.assertFalse(
            manager.account_is_calendar_ready(3, state, date(2027, 1, 29), 5000)
        )
        state["accounts"]["3"]["last_known_points"] = 5000
        state["accounts"]["3"]["points_updated_utc"] = "2027-01-08T04:00:00Z"
        self.assertTrue(
            manager.account_is_calendar_ready(3, state, date(2027, 1, 8), 5000)
        )

    def test_month_slot_is_rejected_when_estimated_ready_date_misses_first_fourteen_days(self):
        self.set_empty_account_env()
        os.environ["MI_STORAGE_STATE_ACCOUNT3_B64"] = "SESSION_3"
        os.environ["ENABLE_DAILY_CLAIM_ACCOUNT3"] = "true"
        state = {"accounts": {"3": {}}}
        self.mark_calendar_ready(state, 3, 1000, observed_on="2027-01-01")
        self.assertFalse(
            manager.account_can_fill_monthly_slot(
                3, state, date(2027, 1, 1), date(2027, 2, 1), 5000
            )
        )

    def test_rolling_calendar_covers_twelve_months_and_repeats_nine_account_cycle(self):
        self.set_empty_account_env()
        state = {"accounts": {}}
        for account_id in manager.ROTATION_ACCOUNT_IDS:
            os.environ[f"MI_STORAGE_STATE_ACCOUNT{account_id}_B64"] = f"SESSION_{account_id}"
            os.environ[f"ENABLE_DAILY_CLAIM_ACCOUNT{account_id}"] = "true"
            self.mark_calendar_ready(state, account_id, 1000 + 10 * account_id, observed_on="2026-11-28")
        schedule = manager.initialize_account_schedule(state, date(2026, 11, 28))
        manager.update_dynamic_monthly_calendar(state, date(2026, 11, 28), 5000, 170)
        calendar = state["annual_calendar"]
        self.assertEqual(len(calendar), 12)
        self.assertEqual(calendar[0]["month"], "2027-06")
        self.assertEqual(calendar[-1]["month"], "2028-05")
        self.assertEqual(calendar[0]["account_id"], calendar[9]["account_id"])
        self.assertEqual(calendar[0]["window_start"], "2027-06-01")
        self.assertEqual(calendar[0]["window_end"], "2027-06-14")
        self.assertEqual(schedule["2"]["target_ready_month"], "2027-06")

    def test_login_required_quarantines_account_until_successful_diagnostic(self):
        os.environ["MI_STORAGE_STATE_ACCOUNT3_B64"] = "SESSION_3"
        os.environ["ENABLE_DAILY_CLAIM_ACCOUNT3"] = "true"
        state = {"accounts": {"3": {}}}
        manager.update_account_session_health(
            state["accounts"]["3"], "LOGIN_REQUIRED", "2027-01-01T00:00:00+05:30"
        )
        self.assertTrue(manager.account_requires_manual_reauth(state, 3))
        self.assertFalse(manager.account_is_rotation_eligible(3, state))
        manager.update_account_session_health(
            state["accounts"]["3"], "DIAGNOSTIC_ONLY", "2027-01-02T00:00:00+05:30"
        )
        self.assertFalse(manager.account_requires_manual_reauth(state, 3))
        self.assertTrue(manager.account_is_rotation_eligible(3, state))
        self.assertEqual(state["accounts"]["3"]["session_health"], "healthy")

    def test_logged_out_current_account_is_replaced_and_excluded_from_calendar(self):
        self.set_empty_account_env()
        for account_id in (2, 1):
            os.environ[f"MI_STORAGE_STATE_ACCOUNT{account_id}_B64"] = f"SESSION_{account_id}"
            os.environ[f"ENABLE_DAILY_CLAIM_ACCOUNT{account_id}"] = "true"
        state = {"accounts": {"2": {"manual_reauth_required": True, "session_health": "login_required"}}}
        self.mark_calendar_ready(state, 1, 1000, observed_on="2026-11-28")
        schedule = manager.initialize_account_schedule(state, date(2026, 11, 28))
        plan = manager.update_dynamic_monthly_calendar(state, date(2026, 11, 28), 5000, 170)
        self.assertEqual(plan["current_slot_account_id"], 1)
        self.assertTrue(plan["current_slot_available"])
        self.assertNotIn("2", schedule)
        self.assertEqual(schedule["1"]["target_ready_month"], "2027-06")

    def test_dhaval_has_a_regular_ninth_monthly_slot(self):
        self.set_empty_account_env()
        os.environ["MI_STORAGE_STATE_ACCOUNT9_B64"] = "DHAVAL_SESSION"
        os.environ["ENABLE_DAILY_CLAIM_ACCOUNT9"] = "true"
        state = {"accounts": {}}
        schedule = manager.initialize_account_schedule(state, date(2026, 11, 28))
        self.assertTrue(manager.account_is_rotation_eligible(9, state))
        self.assertEqual(schedule["9"]["target_ready_month"], "2028-02")
        self.assertEqual(len(schedule), 9)

    def test_hiral_and_dhaval_appear_in_the_nine_account_annual_calendar(self):
        self.set_empty_account_env()
        state = {"accounts": {}}
        for account_id in manager.ROTATION_ACCOUNT_IDS:
            os.environ[f"MI_STORAGE_STATE_ACCOUNT{account_id}_B64"] = f"SESSION_{account_id}"
            os.environ[f"ENABLE_DAILY_CLAIM_ACCOUNT{account_id}"] = "true"
            self.mark_calendar_ready(state, account_id, 1000 + 10 * account_id, observed_on="2026-11-28")
        manager.initialize_account_schedule(state, date(2026, 11, 28))
        manager.update_dynamic_monthly_calendar(state, date(2026, 11, 28), 5000, 170)
        self.assertEqual(len(state["account_schedule"]), 9)
        self.assertEqual(len(state["annual_calendar"]), 12)
        annual_ids = [item["account_id"] for item in state["annual_calendar"]]
        annual_labels = [item["label"] for item in state["annual_calendar"]]
        self.assertIn(6, annual_ids)
        self.assertIn(9, annual_ids)
        self.assertIn("HIRAL", annual_labels)
        self.assertIn("DHAVAL", annual_labels)

    def test_nine_account_break_even_rate_and_measured_capacity_warning(self):
        required = manager.minimum_weekly_rate_for_rotation(5000, 9)
        self.assertGreater(required, 127.0)
        self.assertLess(required, 129.0)
        state = {
            "accounts": {
                "3": {"points_history": [
                    {"date": "2027-01-01", "points": 100},
                    {"date": "2027-01-29", "points": 300},
                ]}
            }
        }
        schedule = manager.initialize_account_schedule(state, date(2026, 11, 28))
        manager.refresh_pacing_schedule(state, schedule, date(2027, 1, 30), 5000, 170)
        self.assertEqual(schedule["3"]["capacity_status"], "BELOW_BREAK_EVEN")
        self.assertEqual(schedule["3"]["measured_weekly_rate_points"], 50.0)

    def test_account_cycle_rate_uses_target_day_anniversary_not_month_start(self):
        cases = (
            (date(2027, 6, 7), 127.7),  # 274 days to 7 March 2028
            (date(2028, 3, 7), 127.3),  # 275 days to 7 December 2028
            (date(2028, 5, 31), 128.2),  # Clamp 31 February to 28 February 2029
        )
        for target_day, expected_rate in cases:
            with self.subTest(target_day=target_day):
                self.assertEqual(
                    manager.minimum_weekly_rate_for_account_cycle(
                        5000, target_day, 9
                    ),
                    expected_rate,
                )

    def test_telegram_summary_uses_plain_language_and_groups_missing_accounts(self):
        self.set_empty_account_env()
        results = [
            {"account_id": 2, "configured": True, "enabled": True, "result": "ALREADY_CLAIMED_NO_ACTION"},
            {"account_id": 1, "configured": True, "enabled": True, "result": "DAILY_CLAIM_VERIFIED_POINTS_INCREASED", "before_points": 100, "after_points": 110},
            {"account_id": 3, "configured": True, "enabled": True, "result": "DIAGNOSTIC_ONLY"},
        ] + [
            {"account_id": account_id, "configured": False, "enabled": False, "result": "SKIPPED_MISSING_SESSION_SECRET"}
            for account_id in (4, 5, 6, 7, 8, 9)
        ]
        message = manager.format_manager_telegram_summary(
            results, {"accounts": {}}, {}, date(2026, 11, 28),
            "claim", 5000, {}, 6,
        )
        self.assertIn("Check-ins complete: 2/9", message)
        self.assertIn("Bot-confirmed claims today: 1", message)
        self.assertIn("Final verification: 1 already claimed", message)
        self.assertIn("Accounts needing attention: 6", message)
        self.assertNotIn("12-MONTH CALENDAR", message)
        self.assertNotIn("NEXT MONTH", message)
    def test_daily_telegram_summary_aggregates_claims_across_retries(self):
        today = date(2026, 12, 4)
        previous = today - timedelta(days=1)
        results = []
        accounts = {}
        changes = {2: 110, 1: 10, 3: 10, 4: 10, 5: 10, 6: 10, 7: 10, 8: 10, 9: 10}
        starting = {2: 570, 1: 250, 3: 150, 4: 230, 5: 140, 6: 100, 7: 110, 8: 110, 9: 110}
        for account_id in manager.ROTATION_ACCOUNT_IDS:
            end = starting[account_id] + changes[account_id]
            accounts[str(account_id)] = {
                "label": manager.account_display_name(account_id),
                "last_known_points": end,
                "session_health": "healthy",
                "claim_probation": {
                    "successful_days": [today.isoformat()],
                    "automated_claim_days": [today.isoformat()],
                },
                "points_history": [
                    {"date": previous.isoformat(), "points": starting[account_id]},
                    {"date": today.isoformat(), "points": end},
                ],
            }
            results.append({
                "account_id": account_id,
                "configured": True,
                "enabled": True,
                "result": "ALREADY_CLAIMED_NO_ACTION",
                "exit_code": 0,
            })
        message = manager.format_manager_telegram_summary(
            results, {"accounts": accounts}, {}, today,
            "claim", 5000, {}, 0,
        )
        self.assertIn("Check-ins complete: 9/9", message)
        self.assertIn("Bot-confirmed claims today: 9", message)
        self.assertIn("Final verification: 9 already claimed", message)
        self.assertIn("Daily balance movement: +190 Mi Points (9/9 balances compared)", message)
        self.assertIn("KIRTAN (A2)  570 → 680  (+110)", message)
        self.assertIn("Healthy sessions: 9/9", message)
        self.assertIn("All active accounts completed today's check-in", message)
        self.assertNotIn("Claims completed: 0", message)

    def test_telegram_manager_summary_is_clean_and_hides_internal_codes(self):
        results = [
            {"account_id": 2, "configured": True, "enabled": True, "result": "ALREADY_CLAIMED_NO_ACTION"},
            {"account_id": 1, "configured": True, "enabled": True, "result": "DIAGNOSTIC_ONLY"},
        ]
        message = manager.format_manager_telegram_summary(
            results, {"accounts": {}}, {}, date(2026, 11, 28),
            "diagnostic", 5000, {}, 0,
        )
        self.assertIn("🔥 XIAOMI DAILY", message)
        self.assertIn("Check-ins complete: 1/9", message)
        self.assertIn("Final verification: 1 already claimed", message)
        for internal_code in ("ALREADY_CLAIMED_NO_ACTION", "DIAGNOSTIC_ONLY", "UNVERIFIED", "127.8", "INCOMPLETE_"):
            self.assertNotIn(internal_code, message)
        for dashboard_section in ("12-MONTH CALENDAR", "NEXT MONTH", "break-even"):
            self.assertNotIn(dashboard_section, message)
    def test_inter_account_gap_performs_a_real_wait_for_the_selected_duration(self):
        with patch.object(manager.random, "choice", return_value=10) as choose_gap:
            with patch.object(manager.time, "sleep") as sleep:
                with patch("builtins.print") as print_message:
                    actual_gap = manager.wait_between_accounts(
                        [5, 10, 15], "PANAK (A1)"
                    )

        self.assertEqual(actual_gap, 10)
        choose_gap.assert_called_once_with([5, 10, 15])
        sleep.assert_called_once_with(600)
        print_message.assert_called_once_with(
            "Waiting 10 minutes before starting PANAK (A1)."
        )

    def test_inter_account_gap_ignores_non_positive_values(self):
        with patch.object(manager.time, "sleep") as sleep:
            actual_gap = manager.wait_between_accounts([0, -5], "PANAK (A1)")

        self.assertIsNone(actual_gap)
        sleep.assert_not_called()

    def test_child_environment_disables_telegram_for_read_only_monitor_checks(self):
        os.environ["TELEGRAM_BOT_TOKEN"] = "TEST_TOKEN"
        os.environ["TELEGRAM_CHAT_ID"] = "TEST_CHAT"
        child = manager.child_environment(3, "ONLY_SESSION_3", False, "diagnostic")
        self.assertEqual(child["BOT_MODE"], "diagnostic")
        self.assertEqual(child["ENABLE_DAILY_CLAIM"], "false")
        self.assertEqual(child["TELEGRAM_BOT_TOKEN"], "")
        self.assertEqual(child["TELEGRAM_CHAT_ID"], "")



    def test_daily_summary_separates_checkin_release_from_credit_ledger_readiness(self):
        with patch.dict(os.environ, {
            "XIAOMI_ADAPTIVE_CLAIMS_RELEASED": "false",
            "XIAOMI_AUTOMATION_TERMS_CONFIRMED": "false",
        }, clear=False):
            held_message = manager.format_manager_telegram_summary(
                [], {"accounts": {}}, {}, date(2026, 12, 6),
                "claim", 5000, {}, 0,
            )
        self.assertIn("Daily check-in actions: HOLD", held_message)
        self.assertIn("credit-ledger forecasts ready 0/9", held_message)
        self.assertIn("global switch OFF", held_message)

        with patch.dict(os.environ, {
            "XIAOMI_ADAPTIVE_CLAIMS_RELEASED": "true",
            "XIAOMI_AUTOMATION_TERMS_CONFIRMED": "true",
        }, clear=False):
            released_message = manager.format_manager_telegram_summary(
                [], {"accounts": {}}, {}, date(2026, 12, 6),
                "claim", 5000, {}, 0,
            )
        # A missing annual ledger must not be reported as a check-in hold.
        self.assertIn("Daily check-in actions: RELEASED", released_message)
        self.assertIn("credit-ledger forecasts ready 0/9", released_message)
        self.assertIn("global switch ON", released_message)

    def test_telegram_daily_summary_is_compact_and_excludes_planning_dashboard(self):
        results = [
            {"account_id": 2, "configured": True, "enabled": True, "result": "DAILY_CLAIM_VERIFIED_POINTS_INCREASED", "before_points": 100, "after_points": 110},
            {"account_id": 1, "configured": True, "enabled": True, "result": "ALREADY_CLAIMED_NO_ACTION"},
            {"account_id": 7, "configured": True, "enabled": True, "result": "DIAGNOSTIC_ONLY"},
        ]
        state = {"accounts": {}}
        message = manager.format_manager_telegram_summary(
            results, state, {}, date(2026, 12, 3), "claim", 5000, {}, 0
        )
        self.assertIn("Check-ins complete: 2/9", message)
        self.assertIn("Bot-confirmed claims today: 1", message)
        self.assertIn("Final verification: 1 already claimed", message)
        self.assertNotIn("Daily balance movement:", message)
        self.assertIn("Not attempted / monitoring: 1", message)
        for unwanted in ("12-MONTH CALENDAR", "NEXT MONTH", "probation", "break-even", "earning rate"):
            self.assertNotIn(unwanted, message)

    def test_planner_infeasibility_and_uncovered_monthly_slot_raise_alerts(self):
        state = {
            "accounts": {
                "2": {
                    "adaptive_pacing": {
                        "window_feasible": False,
                        "window_shortfall_points": 240,
                        "slot_day": "2027-06-07",
                    }
                }
            },
            "next_month_candidate": {
                "month": "2027-06",
                "current_slot_available": False,
                "slot_replacement_reason": "No verified replacement is ready.",
            },
        }
        issues = manager.collect_manager_issues([], state)
        by_id = {item["account_id"]: item for item in issues}
        self.assertIn(2, by_id)
        self.assertIn(0, by_id)
        self.assertIn("240", by_id[2]["action"])
        self.assertIn("2027-06", by_id[0]["action"])
        self.assertIn("WINDOW_INFEASIBLE", by_id[2]["fingerprint"])
        self.assertIn("MONTHLY_SLOT_NOT_CERTIFIABLE", by_id[0]["fingerprint"])

    def test_fresh_monthly_annual_cap_policy_conflict_is_alerted(self):
        issues = manager.collect_manager_issues([], {"accounts": {}})
        policy = next(
            item for item in issues
            if item["fingerprint"].startswith("XIAOMI_ANNUAL_CAP|")
        )
        self.assertEqual(policy["account_id"], 0)
        self.assertIn("60,000", policy["action"])
        self.assertIn("45,000", policy["action"])
        self.assertIn("15,000", policy["action"])
        self.assertIn("not authorization", policy["action"])
        self.assertIn("in writing", policy["action"])

    def test_issue_alert_identifies_logged_out_session_and_missing_secret(self):
        results = [
            {"account_id": 7, "configured": True, "enabled": True, "result": "LOGIN_REQUIRED"},
            {"account_id": 9, "configured": False, "enabled": False, "result": "SKIPPED_MISSING_SESSION_SECRET"},
        ]
        state = {"accounts": {"7": {"manual_reauth_required": True}}}
        issues = manager.collect_manager_issues(results, state)
        message = manager.format_manager_issue_alert(issues)
        self.assertIn("VIMAL (A7) — Session logged out", message)
        self.assertIn("DHAVAL (A9) — Session secret missing", message)
        self.assertIn("replace this account's GitHub secret", message)
        self.assertNotIn("LOGIN_REQUIRED", message)

    def test_issue_alert_deduplicates_until_recovery(self):
        results = [{"account_id": 7, "configured": True, "enabled": True, "result": "LOGIN_REQUIRED"}]
        state = {"accounts": {"7": {"manual_reauth_required": True}}}
        with patch.object(manager, "send_telegram", return_value=True) as send:
            self.assertTrue(manager.send_manager_issue_alerts(results, state))
            self.assertFalse(manager.send_manager_issue_alerts(results, state))
            send.assert_called_once()
        self.assertIn("account:7:LOGIN_REQUIRED|Session logged out", state["telegram_issue_state"])
        state["accounts"]["7"]["manual_reauth_required"] = False
        state["accounts"]["7"]["session_health"] = "healthy"
        recovered = [{"account_id": 7, "configured": True, "enabled": True, "result": "DIAGNOSTIC_ONLY"}]
        self.assertFalse(manager.send_manager_issue_alerts(recovered, state))
        self.assertNotIn("7", state["telegram_issue_state"])
        # The fleet-level annual-cap warning is independent of account-7's
        # recovered login issue and remains active until the policy assumption
        # or target changes.
        self.assertEqual(
            state["telegram_issue_state"],
            {"fleet:XIAOMI_ANNUAL_CAP|60000|45000": "XIAOMI_ANNUAL_CAP|60000|45000"},
        )

    def test_distinct_account_and_fleet_alerts_are_tracked_independently(self):
        state = {
            "accounts": {
                "7": {
                    "adaptive_pacing": {
                        "window_feasible": False,
                        "slot_day": "2027-11-07",
                        "window_shortfall_points": 50,
                    }
                }
            },
            "next_month_candidate": {
                "current_slot_available": False,
                "current_slot_month": "2027-06",
                "slot_replacement_reason": "No verified replacement is ready.",
            },
        }
        results = [
            {"account_id": 7, "configured": True, "enabled": True, "result": "LOGIN_REQUIRED"}
        ]
        with patch.object(manager, "send_telegram", return_value=True) as send:
            self.assertTrue(manager.send_manager_issue_alerts(results, state))
            first_message = send.call_args.args[0]
            self.assertIn("VIMAL (A7) — Session logged out", first_message)
            self.assertIn("Fresh monthly 5,000-point cycles exceed the published annual cap ceiling", first_message)
            self.assertIn("Monthly slot is not currently certifiable", first_message)
            self.assertIn("Primary blocker: UNCLASSIFIED_READINESS_BLOCK", first_message)
            self.assertIn("5,000-point readiness window is mathematically at risk", first_message)
            self.assertFalse(manager.send_manager_issue_alerts(results, state))
            send.assert_called_once()

        keys = list(state["telegram_issue_state"])
        self.assertEqual(len(keys), 4)
        self.assertEqual(len(set(keys)), 4)
        self.assertEqual(sum(key.startswith("fleet:") for key in keys), 2)
        self.assertEqual(sum(key.startswith("account:7:") for key in keys), 2)

    def test_legacy_single_fleet_alert_key_migrates_without_duplicate_notification(self):
        fingerprint = "XIAOMI_ANNUAL_CAP|60000|45000"
        state = {
            "accounts": {},
            "telegram_issue_state": {"0": fingerprint},
        }
        with patch.object(manager, "send_telegram", return_value=True) as send:
            self.assertFalse(manager.send_manager_issue_alerts([], state))
            send.assert_not_called()
        self.assertEqual(
            state["telegram_issue_state"],
            {f"fleet:{fingerprint}": fingerprint},
        )

    def test_balance_milestone_alerts_escalate_once_and_reset_after_redemption(self):
        account = {}
        schedule = {}
        with patch.object(manager, "send_telegram", return_value=True) as send:
            manager.observe_balance_change(account, 4800, 5000, "2026-12-04T01:00:00+05:30")
            self.assertEqual(account["balance_milestone_pending"]["threshold"], 4800)
            manager.send_pending_balance_notifications({"accounts": {"2": account}}, schedule, 5000)
            self.assertEqual(account["balance_milestones_notified"], [4800])
            self.assertIsNone(account["balance_milestone_pending"])

            manager.observe_balance_change(account, 4900, 5000, "2026-12-05T01:00:00+05:30")
            self.assertEqual(account["balance_milestone_pending"]["threshold"], 4900)
            manager.send_pending_balance_notifications({"accounts": {"2": account}}, schedule, 5000)
            self.assertEqual(account["balance_milestones_notified"], [4800, 4900])

            manager.observe_balance_change(account, 4990, 5000, "2026-12-06T01:00:00+05:30")
            self.assertEqual(account["balance_milestone_pending"]["threshold"], 4990)
            manager.send_pending_balance_notifications({"accounts": {"2": account}}, schedule, 5000)
            self.assertEqual(account["balance_milestones_notified"], [4800, 4900, 4990])

            # Repeated observations in the same cycle do not send duplicate warnings.
            manager.observe_balance_change(account, 4995, 5000, "2026-12-06T02:00:00+05:30")
            self.assertIsNone(account["balance_milestone_pending"])

            # Reaching the goal uses the existing, stronger achievement notification.
            events = manager.observe_balance_change(account, 5000, 5000, "2026-12-07T01:00:00+05:30")
            self.assertIn("ready_milestone", events)
            self.assertIsInstance(account["ready_notification_pending"], dict)
            self.assertIsNone(account["balance_milestone_pending"])

            # Spending below 5,000 opens a new earning cycle and rearms warnings.
            manager.observe_balance_change(account, 4700, 5000, "2026-12-08T01:00:00+05:30")
            self.assertEqual(account["balance_milestones_notified"], [])
            self.assertIsNone(account["balance_milestone_pending"])
            manager.observe_balance_change(account, 4800, 5000, "2026-12-09T01:00:00+05:30")
            self.assertEqual(account["balance_milestone_pending"]["threshold"], 4800)
            self.assertEqual(send.call_count, 3)

    def test_balance_decrease_below_target_rearms_warning_sequence(self):
        account = {
            "last_known_points": 4950,
            "balance_milestones_notified": [4800, 4900],
        }
        manager.observe_balance_change(account, 4700, 5000, "2026-12-04T01:00:00+05:30")
        self.assertEqual(account["balance_milestones_notified"], [])
        self.assertIsNone(account["balance_milestone_pending"])
        manager.observe_balance_change(account, 4800, 5000, "2026-12-05T01:00:00+05:30")
        self.assertEqual(account["balance_milestone_pending"]["threshold"], 4800)

    def test_balance_milestone_alert_waits_for_telegram_success(self):
        account = {}
        manager.observe_balance_change(account, 4900, 5000, "2026-12-04T01:00:00+05:30")
        with patch.object(manager, "send_telegram", return_value=False):
            manager.send_pending_balance_notifications({"accounts": {"2": account}}, {}, 5000)
        self.assertEqual(account["balance_milestone_pending"]["threshold"], 4900)
        self.assertNotIn(4900, account.get("balance_milestones_notified", []))
        with patch.object(manager, "send_telegram", return_value=True):
            manager.send_pending_balance_notifications({"accounts": {"2": account}}, {}, 5000)
        self.assertIsNone(account["balance_milestone_pending"])
        self.assertIn(4900, account["balance_milestones_notified"])

    def test_child_environment_never_sends_per_account_telegram_messages(self):
        os.environ["TELEGRAM_BOT_TOKEN"] = "TEST_TOKEN"
        os.environ["TELEGRAM_CHAT_ID"] = "TEST_CHAT"
        child = manager.child_environment(7, "SESSION_7", True, "claim")
        self.assertEqual(child["TELEGRAM_BOT_TOKEN"], "")
        self.assertEqual(child["TELEGRAM_CHAT_ID"], "")


    def test_same_day_signed_state_is_reused_for_scheduled_retries(self):
        today = date(2026, 12, 6)
        self.assertTrue(
            manager.account_signed_today_from_state(
                {"xiaomi_has_signed_today": True, "xiaomi_streak_observed_date": "2026-12-06"},
                today,
            )
        )
        self.assertTrue(
            manager.account_signed_today_from_state(
                {"xiaomi_signed_dates": ["2026-12-05", "2026-12-06"]},
                today,
            )
        )
        self.assertFalse(
            manager.account_signed_today_from_state(
                {"xiaomi_has_signed_today": True, "xiaomi_streak_observed_date": "2026-12-05"},
                today,
            )
        )

    def test_repeat_retry_skip_requires_complete_probation_and_healthy_session(self):
        today = date(2026, 12, 6)
        account = {
            "session_health": "healthy",
            "last_session_verified_at": "2026-12-06T00:15:00+05:30",
            "xiaomi_has_signed_today": True,
            "xiaomi_streak_observed_date": "2026-12-06",
        }
        self.assertTrue(
            manager.should_skip_repeat_account_run(
                mode="claim", account_state=account, today=today,
                probation_complete=True,
            )
        )
        self.assertFalse(
            manager.should_skip_repeat_account_run(
                mode="diagnostic", account_state=account, today=today,
                probation_complete=True,
            )
        )
        self.assertFalse(
            manager.should_skip_repeat_account_run(
                mode="claim", account_state=account, today=today,
                probation_complete=False,
            )
        )
        self.assertFalse(
            manager.should_skip_repeat_account_run(
                mode="claim", account_state=account, today=today,
                probation_complete=True, needs_reauth=True,
            )
        )
        self.assertFalse(
            manager.should_skip_repeat_account_run(
                mode="claim", account_state={**account, "session_health": "degraded"},
                today=today, probation_complete=True,
            )
        )


    def test_reconciled_test_fixture_has_a_valid_current_year_refill_budget(self):
        state = {"accounts": {}}
        self.mark_calendar_ready(state, 3, 3200, start_on="2027-08-07")
        budget = manager.account_annual_credit_budget(
            state["accounts"]["3"], date(2027, 9, 4)
        )
        self.assertTrue(budget["allowed"], repr(budget))


    def test_future_year_forecast_uses_target_year_ledger_without_blocking_math(self):
        self.set_empty_account_env()
        for account_id in manager.ROTATION_ACCOUNT_IDS:
            os.environ[f"MI_STORAGE_STATE_ACCOUNT{account_id}_B64"] = f"SESSION_{account_id}"
            os.environ[f"ENABLE_DAILY_CLAIM_ACCOUNT{account_id}"] = "true"
        state = {"accounts": {}}
        for account_id in manager.ROTATION_ACCOUNT_IDS:
            self.mark_calendar_ready(state, account_id, 1000 + 10 * account_id, observed_on="2026-11-28")
        # The 2027 allowance cannot be assumed from the 2026 ledger.
        state["accounts"]["2"]["mi_points_ledger"]["calendar_years"].pop("2027")
        today = date(2026, 11, 28)
        manager.initialize_account_schedule(state, today)
        projection = manager.account_projected_balance_at_month_start(
            state["accounts"]["2"], today, date(2027, 6, 1), 5000
        )
        measured = manager.estimate_account_weekly_rate(
            state["accounts"]["2"], today
        )
        estimated = manager._estimated_ready_date(
            state, 2, today, 5000, 170
        )
        monthly_calendar = manager.adaptive_planner.build_weekly_calendar(
            start_date=today,
            deadline=date(2027, 6, 14),
            balance=1020,
            target=5000,
        )
        self.assertTrue(
            manager.account_can_fill_monthly_slot(
                2, state, today, date(2027, 6, 1), 5000
            ),
            repr({
                "projection": projection, "measured": measured,
                "estimated": estimated, "calendar": monthly_calendar,
            }),
        )
        plan = manager.update_dynamic_monthly_calendar(state, today, 5000, 170)
        june = next(item for item in state["annual_calendar"] if item["month"] == "2027-06")
        self.assertEqual(june["account_id"], 2)
        self.assertEqual(june["slot_status"], "LEDGER_HOLD")
        self.assertEqual(june["annual_ledger_status"], "ANNUAL_BASELINE_UNVERIFIED")
        self.assertTrue(plan["current_slot_available"])
        self.assertFalse(plan["current_slot_policy_ready"])
        self.assertEqual(
            plan["current_slot_annual_ledger_status"],
            "ANNUAL_BASELINE_UNVERIFIED",
        )

    def test_current_year_monthly_slot_requires_current_year_ledger_budget(self):
        self.set_empty_account_env()
        os.environ["MI_STORAGE_STATE_ACCOUNT3_B64"] = "SESSION_3"
        os.environ["ENABLE_DAILY_CLAIM_ACCOUNT3"] = "true"
        state = {"accounts": {}}
        self.mark_calendar_ready(state, 3, 3200, observed_on="2026-12-06")
        state["accounts"]["3"]["mi_points_ledger"]["calendar_years"].pop("2026")
        self.assertFalse(
            manager.account_can_fill_monthly_slot(
                3, state, date(2026, 12, 6), date(2026, 12, 1), 5000
            )
        )


    def test_policy_alert_covers_next_month_future_year_ledger_hold(self):
        state = {
            "accounts": {},
            "next_month_candidate": {
                "current_slot_available": True,
                "current_slot_policy_ready": True,
                "current_slot_month": "2027-06",
                "current_slot_annual_ledger_status": "CAP_HEADROOM_AVAILABLE",
                "month": "2027-07",
                "policy_ready_for_target_year": False,
                "annual_ledger_status": "ANNUAL_BASELINE_UNVERIFIED",
            },
        }
        issues = manager.collect_manager_issues([], state)
        issue = next(
            item for item in issues
            if item["fingerprint"].startswith("ANNUAL_LEDGER_HOLD|")
        )
        self.assertIn("2027-07", issue["action"])
        self.assertIn("ANNUAL_BASELINE_UNVERIFIED", issue["action"])
        self.assertIn("No adaptive claim is released", issue["action"])


    def test_170_point_claim_reserves_the_remaining_weekly_segment(self):
        calendar = {
            "segments": [{
                "start_date": "2027-01-01",
                "end_date": "2027-01-07",
                "tier": 170,
                "planned_claim_dates": [
                    "2027-01-01", "2027-01-02", "2027-01-03",
                    "2027-01-04", "2027-01-05", "2027-01-06",
                    "2027-01-07",
                ],
            }]
        }
        account = {"adaptive_pacing": {"calendar": calendar}}
        today = date(2027, 1, 1)
        self.assertEqual(
            manager.required_credit_points_for_daily_decision(
                account, today, "FOLLOW_WEEKLY_TIER_170_CALENDAR", 170
            ),
            170,
        )
        account["xiaomi_signed_dates"] = [
            "2027-01-01", "2027-01-02", "2027-01-03",
            "2027-01-04", "2027-01-05",
        ]
        self.assertEqual(
            manager.required_credit_points_for_daily_decision(
                account, date(2027, 1, 6), "SIXTH_DAY_CLAIM_COMMIT_TO_SEVENTH_DAY", 170
            ),
            120,
        )
        account["xiaomi_signed_dates"].append("2027-01-06")
        self.assertEqual(
            manager.required_credit_points_for_daily_decision(
                account, date(2027, 1, 7), "FOLLOW_WEEKLY_TIER_170_CALENDAR", 170
            ),
            110,
        )

    def test_slow_tier_keeps_seventh_day_safety_reserve(self):
        account = {
            "adaptive_pacing": {
                "calendar": {
                    "segments": [{
                        "start_date": "2027-01-01",
                        "end_date": "2027-01-07",
                        "tier": 60,
                        "planned_claim_dates": [
                            "2027-01-01", "2027-01-02", "2027-01-03",
                            "2027-01-05", "2027-01-06", "2027-01-07",
                        ],
                    }]
                }
            }
        }
        self.assertEqual(
            manager.required_credit_points_for_daily_decision(
                account, date(2027, 1, 1), "FOLLOW_WEEKLY_TIER_60_CALENDAR", 60
            ),
            110,
        )
        self.assertEqual(
            manager.required_credit_points_for_daily_decision(
                account, date(2027, 1, 7), "PROTECT_SEVENTH_DAY_BONUS", 60
            ),
            110,
        )

    def test_170_point_segment_crossing_calendar_year_is_held(self):
        account = {
            "adaptive_pacing": {
                "calendar": {
                    "segments": [{
                        "start_date": "2026-12-28",
                        "end_date": "2027-01-03",
                        "tier": 170,
                        "planned_claim_dates": [
                            "2026-12-28", "2026-12-29", "2026-12-30",
                            "2026-12-31", "2027-01-01", "2027-01-02",
                            "2027-01-03",
                        ],
                    }]
                }
            }
        }
        self.assertEqual(
            manager.required_credit_points_for_daily_decision(
                account, date(2026, 12, 28), "FOLLOW_WEEKLY_TIER_170_CALENDAR", 170
            ),
            manager.mi_points_ledger.ANNUAL_ACCUMULATION_CAP + 1,
        )


    def test_refill_budget_requires_the_entire_remaining_target_gap(self):
        account = {"last_known_points": 4900}
        manager.mi_points_ledger.reconcile_calendar_year(
            account,
            year=2027,
            credited_points_before_tracking=4900,
            reconciled_through="2027-01-01",
            source="test fixture: verified annual credit history",
            current_balance_points=4900,
            verified_point_lots=[{
                "credited_on": "2026-06-01",
                "expires_on": "2041-12-31",
                "remaining_points": 4900,
                "source": "test fixture only",
            }],
        )
        self.assertTrue(
            manager.account_refill_budget_available(account, date(2027, 1, 2), 5000)
        )
        self.assertFalse(
            manager.account_annual_credit_budget(
                account, date(2027, 1, 2), required_credit_points=101
            )["allowed"]
        )


    def test_monthly_forecast_subtracts_lots_expiring_inside_days_one_to_fourteen(self):
        self.set_empty_account_env()
        os.environ["MI_STORAGE_STATE_ACCOUNT2_B64"] = "SESSION_2"
        os.environ["ENABLE_DAILY_CLAIM_ACCOUNT2"] = "true"
        state = {"accounts": {}}
        self.mark_calendar_ready(state, 2, 4900, start_on="2027-05-04", observed_on="2027-06-01")
        account = state["accounts"]["2"]
        account["points_history"] = [
            {"date": "2027-05-25", "points": 4800},
            {"date": "2027-06-01", "points": 4900},
        ]
        account["mi_points_ledger"]["verified_point_lots"] = [
            {
                "credited_on": "2027-05-01",
                "estimated_expires_on": "2027-06-05",
                "expiry_date_is_estimate": False,
                "remaining_points": 1000,
                "source": "test: exact expiry",
            },
            {
                "credited_on": "2027-05-02",
                "estimated_expires_on": "2027-06-30",
                "expiry_date_is_estimate": False,
                "remaining_points": 3900,
                "source": "test: exact expiry",
            },
        ]
        today = date(2027, 6, 1)
        projection = manager.account_projected_balance_at_month_start(
            account, today, date(2027, 6, 1), 5000
        )
        self.assertEqual(projection["projected_valid_points"], 4900)
        self.assertEqual(projection["projected_valid_points_at_window_end"], 3900)
        self.assertEqual(projection["points_expiring_during_window"], 1000)
        self.assertFalse(
            manager.account_can_fill_monthly_slot(
                2, state, today, date(2027, 6, 1), 5000
            )
        )


    def test_live_wallet_snapshot_mismatch_raises_reconciliation_alert(self):
        issues = manager.collect_manager_issues(
            [{
                "account_id": 2,
                "configured": True,
                "result": "BALANCE_SNAPSHOT_MISMATCH_REQUIRES_RECONCILIATION",
            }],
            {"accounts": {"2": {"label": "KIRTAN"}}},
        )
        issue = next(
            item for item in issues
            if item["title"] == "Live wallet differs from the reconciled balance snapshot"
        )
        self.assertIn("No claim click was sent", issue["action"])
        self.assertIn("reconcile Xiaomi's actual", issue["action"])

if __name__ == "__main__":
    unittest.main(verbosity=2)
