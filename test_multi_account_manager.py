import hashlib
import os
import subprocess
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import multi_account_manager as manager
import save_session


def sample_checkout_evidence(
    order_ref: str = "XMIN-MGR-001",
    max_points: int = 5000,
    eligible_value: int = 25000,
) -> dict[str, object]:
    return {
        "order_reference": order_ref,
        "eligible_items": [{"name": "Xiaomi Home Appliance", "value": eligible_value}],
        "excluded_items": [],
        "displayed_max_redeemable_points": max_points,
        "checkout_evidence_reference": f"Private checkout receipt {order_ref}",
        "checkout_evidence_sha256": hashlib.sha256(order_ref.encode("utf-8")).hexdigest(),
    }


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
        account["session_health"] = "healthy"
        account["last_session_verified_at"] = (
            f"{balance_observed_on.isoformat()}T04:00:00+05:30"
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

    def test_vimal_is_account7_without_fixed_december_2027_slot(self):
        self.set_empty_account_env()
        state = {}
        schedule = manager.initialize_account_schedule(state, date(2026, 12, 2))
        self.assertEqual(manager.account_display_name(7), "VIMAL")
        self.assertEqual(schedule, {})
        self.assertEqual(manager.ROTATION_ACCOUNT_IDS, (2, 1, 3, 4, 5, 6, 7, 8, 9))
        self.assertEqual(manager.PARKED_ACCOUNT_IDS, ())

    def test_first_cycle_rate_uses_remaining_balance_and_inclusive_deadline(self):
        self.assertEqual(
            manager.required_weekly_rate_for_window(
                1000, 5000, date(2027, 1, 1), date(2027, 1, 14)
            ),
            2000.0,
        )

    def test_unverified_account_readiness_does_not_manufacture_date(self):
        state = {
            "accounts": {"7": {"last_known_points": 1000}},
        }
        ready, pace, source, measured = manager._estimated_ready_date(
            state, 7, date(2026, 12, 2), 5000, 170
        )
        self.assertIsNone(ready)
        self.assertIsNone(pace)
        self.assertIsNone(measured)
        self.assertIn("theoretical only", source)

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
        for old_cron in ('"37 18 * * *"', '"47 20 * * *"', '"43 21 * * *"'):
            self.assertNotIn(old_cron, workflow)
        self.assertIn("github.event.schedule == '45 20 * * *'", workflow)
        self.assertNotIn("schedule:", tests_workflow)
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

    def test_all_nine_ids_are_primary_and_selection_is_dynamic_without_kirtan_privilege(self):
        expected_order = (2, 1, 3, 4, 5, 6, 7, 8, 9)
        self.assertEqual(manager.CORE_ACCOUNT_IDS, expected_order)
        self.assertEqual(manager.ACCOUNT_IDS, expected_order)
        self.assertEqual(manager.ROTATION_ACCOUNT_IDS, expected_order)
        self.assertEqual(manager.PARKED_ACCOUNT_IDS, ())
        self.assertFalse(hasattr(manager, "ROTATION_ANCHOR_MONTH"))

        # Empty/unverified accounts must not be forced into a fixed June 2027 schedule.
        self.set_empty_account_env()
        empty_state = {}
        schedule = manager.initialize_account_schedule(empty_state, date(2026, 12, 7))
        self.assertEqual(schedule, {})
        self.assertFalse(empty_state["next_month_candidate"]["current_slot_available"])
        self.assertIsNone(empty_state["next_month_candidate"]["current_slot_account_id"])
        self.assertEqual(empty_state["annual_calendar"][0]["slot_status"], "NOT_CERTIFIABLE")
        self.assertIsNone(empty_state["annual_calendar"][0]["estimated_ready_date"])

        # Any of the nine accounts can become first or next when genuinely ready earliest.
        today = date(2026, 12, 7)
        for candidate_id in (9, 7, 3, 1):
            with self.subTest(candidate_id=candidate_id):
                self.set_empty_account_env()
                state = {"accounts": {}}
                for account_id in manager.ROTATION_ACCOUNT_IDS:
                    os.environ[f"MI_STORAGE_STATE_ACCOUNT{account_id}_B64"] = f"SESSION_{account_id}"
                    os.environ[f"ENABLE_DAILY_CLAIM_ACCOUNT{account_id}"] = "true"
                    balance = 5000 if account_id == candidate_id else 500
                    self.mark_calendar_ready(state, account_id, balance, observed_on=today.isoformat())
                plan = manager.update_dynamic_monthly_calendar(state, today, 5000, 170)
                self.assertTrue(plan["current_slot_available"])
                self.assertEqual(plan["current_slot_account_id"], candidate_id)
                self.assertEqual(plan["current_slot_month"], "2026-12")
                self.assertEqual(state["account_schedule"][str(candidate_id)]["target_ready_month"], "2026-12")

    def test_balance_changes_and_readiness_dates_dynamically_change_selection(self):
        self.set_empty_account_env()
        today = date(2026, 12, 7)
        state = {"accounts": {}}
        for account_id in (2, 7, 9):
            os.environ[f"MI_STORAGE_STATE_ACCOUNT{account_id}_B64"] = f"SESSION_{account_id}"
            os.environ[f"ENABLE_DAILY_CLAIM_ACCOUNT{account_id}"] = "true"
        # Account 9 (DHAVAL) needs fewer points (4,750 at 140/wk -> ready 2026-12-20 -> Jan 2027)
        # than Account 2 (KIRTAN, 4,000 at 140/wk -> ready 2027-01-26 -> Feb 2027).
        self.mark_calendar_ready(state, 2, 4000, observed_on=today.isoformat())
        state["accounts"]["2"]["points_history"] = [
            {"date": "2026-11-09", "points": 3440},
            {"date": "2026-12-07", "points": 4000},
        ]
        self.mark_calendar_ready(state, 9, 4750, observed_on=today.isoformat())
        state["accounts"]["9"]["points_history"] = [
            {"date": "2026-11-09", "points": 4190},
            {"date": "2026-12-07", "points": 4750},
        ]
        self.mark_calendar_ready(state, 7, 3000, observed_on=today.isoformat())
        state["accounts"]["7"]["points_history"] = [
            {"date": "2026-11-09", "points": 2440},
            {"date": "2026-12-07", "points": 3000},
        ]

        plan = manager.update_dynamic_monthly_calendar(state, today, 5000, 170)
        self.assertEqual(plan["account_id"], 9)
        self.assertEqual(plan["month"], "2027-01")
        self.assertEqual(state["account_schedule"]["9"]["target_ready_month"], "2027-01")

        # Now Account 7's verified balance rises to 4,850 (ready ~2026-12-15, competing for 2027-01) -> Account 7 overtakes Account 9!
        state["accounts"]["7"]["last_known_points"] = 4850
        state["accounts"]["7"]["mi_points_ledger"]["verified_point_lots"][0]["remaining_points"] = 4850
        updated_plan = manager.update_dynamic_monthly_calendar(state, today, 5000, 170)
        self.assertEqual(updated_plan["account_id"], 7)
        self.assertEqual(updated_plan["month"], "2027-01")
        self.assertEqual(state["account_schedule"]["7"]["target_ready_month"], "2027-01")

    def test_full_and_partial_redemptions_produce_different_refill_calculations(self):
        self.set_empty_account_env()
        today = date(2027, 1, 15)
        for account_id in (5, 8):
            os.environ[f"MI_STORAGE_STATE_ACCOUNT{account_id}_B64"] = f"SESSION_{account_id}"
            os.environ[f"ENABLE_DAILY_CLAIM_ACCOUNT{account_id}"] = "true"
        state = {"accounts": {}}
        self.mark_calendar_ready(state, 5, 5000, start_on="2026-11-01", observed_on=today.isoformat())
        self.mark_calendar_ready(state, 8, 5000, start_on="2026-11-01", observed_on=today.isoformat())
        for account_id in (5, 8):
            state["accounts"][str(account_id)]["points_history"] = [
                {"date": "2026-12-18", "points": 4440},
                {"date": "2027-01-15", "points": 5000},
            ]

        # Account 5: partial redemption of 2,500 (remaining 2,500 -> needs 2,500 at 140/wk = 125 days -> May 2027).
        acct5 = state["accounts"]["5"]
        acct5["last_known_points"] = 2500
        acct5["mi_points_ledger"]["calendar_years"]["2027"]["baseline_credited_points"] = 0
        manager.mi_points_ledger.record_redemption_transaction(
            acct5,
            redeemed_on="2027-01-15",
            redeemed_points=2500,
            balance_before=5000,
            balance_after=2500,
            source="test: partial 2500 redemption",
            **sample_checkout_evidence("XMIN-PARTIAL-A5", max_points=2500),
            verified_post_redemption_lots=[{
                "credited_on": "2026-10-01",
                "expires_on": "2041-12-31",
                "remaining_points": 2500,
            }],
        )
        # Account 8: full redemption of 5,000 (remaining 0 -> needs 5,000 at 140/wk = 250 days -> Sep 2027).
        acct8 = state["accounts"]["8"]
        acct8["last_known_points"] = 0
        acct8["mi_points_ledger"]["calendar_years"]["2027"]["baseline_credited_points"] = 0
        manager.mi_points_ledger.record_redemption_transaction(
            acct8,
            redeemed_on="2027-01-15",
            redeemed_points=5000,
            balance_before=5000,
            balance_after=0,
            source="test: full 5000 redemption",
            **sample_checkout_evidence("XMIN-FULL-A8", max_points=5000),
            verified_post_redemption_lots=[],
        )

        # Assess against July 2027: partial refill (2,500 gap) is ready, full refill (5,000 gap) is still refilling.
        partial = manager.assess_account_readiness(
            5, state, today, target_points=5000, target_month=date(2027, 7, 1)
        )
        full = manager.assess_account_readiness(
            8, state, today, target_points=5000, target_month=date(2027, 7, 1)
        )
        self.assertEqual(partial["points_needed"], 2500)
        self.assertEqual(full["points_needed"], 5000)
        self.assertTrue(partial["eligible_for_monthly_slot"], repr(partial))
        self.assertFalse(full["eligible_for_monthly_slot"], repr(full))
        self.assertIn(
            full["primary_blocker"],
            ("ESTIMATED_READY_AFTER_MONTHLY_WINDOW", "MAXIMUM_REWARD_CALENDAR_INFEASIBLE"),
        )
        full_dec = manager.assess_account_readiness(
            8, state, today, target_points=5000, target_month=date(2027, 12, 1)
        )
        self.assertTrue(full_dec["eligible_for_monthly_slot"], repr(full_dec))
        self.assertLess(partial["certified_ready_date"], full_dec["certified_ready_date"])

    def test_redemption_must_be_recorded_before_refill_forecast_begins(self):
        self.set_empty_account_env()
        os.environ["MI_STORAGE_STATE_ACCOUNT4_B64"] = "SESSION_4"
        os.environ["ENABLE_DAILY_CLAIM_ACCOUNT4"] = "true"
        today = date(2027, 6, 5)
        state = {"accounts": {}}
        self.mark_calendar_ready(state, 4, 5000, observed_on=today.isoformat())
        acct = state["accounts"]["4"]
        acct["points_history"] = [
            {"date": "2027-05-08", "points": 4440},
            {"date": "2027-06-05", "points": 5000},
        ]

        # Reaching 5,000 never starts a refill countdown.
        manager.observe_balance_change(acct, 5000, 5000, f"{today.isoformat()}T01:00:00+05:30")
        self.assertNotIn("recovery_anchor_date", acct)
        self.assertNotIn("recovery_target_date", acct)

        # An unattributed drop below 5,000 without a recorded redemption must block refill certification.
        manager.observe_balance_change(acct, 3200, 5000, f"{today.isoformat()}T18:00:00+05:30")
        self.assertNotIn("recovery_anchor_date", acct)
        self.assertNotIn("recovery_target_date", acct)
        blocked = manager.assess_account_readiness(
            4, state, today, target_points=5000, target_month=date(2027, 10, 1)
        )
        self.assertFalse(blocked["eligible_for_monthly_slot"])
        self.assertEqual(blocked["readiness_status"], "NOT_CERTIFIABLE")
        self.assertIsNone(blocked["certified_ready_date"])
        self.assertIn("REDEMPTION_NOT_RECORDED", blocked["certification_blockers"])

        # Recording the actual redemption + reconciled lots + verified rate unlocks the refill forecast.
        acct["last_known_points"] = 3200
        acct["points_updated_utc"] = "2027-06-05T12:30:00Z"
        acct["mi_points_ledger"]["calendar_years"]["2027"]["baseline_credited_points"] = 0
        manager.mi_points_ledger.record_redemption_transaction(
            acct,
            redeemed_on=today,
            redeemed_points=1800,
            balance_before=5000,
            balance_after=3200,
            source="test: verified partial redemption",
            **sample_checkout_evidence("XMIN-PARTIAL-A4", max_points=2000),
            verified_post_redemption_lots=[{
                "credited_on": "2027-01-01",
                "expires_on": "2041-12-31",
                "remaining_points": 3200,
            }],
        )
        # Re-establish verified earning rate (110 pts/wk over 28 days -> 1,800 gap = 115 days -> 2027-09-28).
        acct["mi_points_ledger"]["events"] = [
            {
                "event_id": "daily-fire:2027-05-08",
                "credited_on": "2027-05-08",
                "calendar_year": 2027,
                "points": 110,
                "observed_balance_delta": 110,
                "result": "DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
                "before_points": 4560,
                "after_points": 4670,
            },
            {
                "event_id": "daily-fire:2027-05-15",
                "credited_on": "2027-05-15",
                "calendar_year": 2027,
                "points": 110,
                "observed_balance_delta": 110,
                "result": "DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
                "before_points": 4670,
                "after_points": 4780,
            },
            {
                "event_id": "daily-fire:2027-05-22",
                "credited_on": "2027-05-22",
                "calendar_year": 2027,
                "points": 110,
                "observed_balance_delta": 110,
                "result": "DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
                "before_points": 4780,
                "after_points": 4890,
            },
            {
                "event_id": "daily-fire:2027-06-05",
                "credited_on": "2027-06-05",
                "calendar_year": 2027,
                "points": 110,
                "observed_balance_delta": 110,
                "result": "DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
                "before_points": 4890,
                "after_points": 5000,
            },
        ]
        # Note: prior unattributed negative adjustment on same day as redemption is attributed once recorded.
        acct["last_balance_decrease"] = {
            "from_points": 5000, "to_points": 3200, "decrease_points": 1800,
            "detected_at": f"{today.isoformat()}T18:00:00+05:30",
        }
        certified = manager.assess_account_readiness(
            4, state, today, target_points=5000, target_month=date(2027, 12, 1)
        )
        self.assertTrue(certified["eligible_for_monthly_slot"], repr(certified))
        self.assertEqual(certified["points_needed"], 1800)
        self.assertIsNotNone(certified["certified_ready_date"])

    def test_state_distinction_operational_vs_eligible_vs_verified_5000_vs_theoretical(self):
        self.set_empty_account_env()
        today = date(2026, 12, 7)
        os.environ["MI_STORAGE_STATE_ACCOUNT6_B64"] = "SESSION_6"
        os.environ["ENABLE_DAILY_CLAIM_ACCOUNT6"] = "true"
        state = {"accounts": {"6": {
            "last_known_points": 5000,
            "points_updated_utc": "2026-12-07T04:00:00Z",
            "session_health": "healthy",
            "last_session_verified_at": "2026-12-07T04:00:00+05:30",
        }}}
        manager.mi_points_ledger.ensure_account_ledger(state["accounts"]["6"], today)
        assessment = manager.assess_account_readiness(
            6, state, today, target_points=5000, target_month=date(2026, 12, 1)
        )
        # Operational for daily claims AND has live 5,000 today, YET NOT certifiable for
        # a monthly redemption slot while point lots remain unreconciled.
        self.assertTrue(assessment["operational_for_daily_claims"])
        self.assertTrue(assessment["has_verified_target_balance"])
        self.assertFalse(assessment["eligible_for_monthly_slot"])
        self.assertEqual(assessment["readiness_status"], "NOT_CERTIFIABLE")
        self.assertIsNone(assessment["certified_ready_date"])
        self.assertTrue(assessment["theoretical_forecast"]["is_theoretical_only"])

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
        self.assertIn("MI_STORAGE_STATE_ACCOUNT4_B64", message)
        self.assertIn("No multi-day claim-probation wait is required", message)
        self.assertIn("successful read-only cloud diagnostic", message)
        self.assertIn("28 elapsed days", message)
        self.assertIn("nine primary accounts are enabled by default", message)
        self.assertIn("set ENABLE_DAILY_CLAIM_ACCOUNT4=false to pause one", message)
        self.assertIn("manual reauthentication succeeds", message)

    def test_reminder_moves_to_next_unconfigured_account_when_secret_exists(self):
        self.set_empty_account_env()
        os.environ["MI_STORAGE_STATE_ACCOUNT2_B64"] = "SESSION_2"
        os.environ["MI_STORAGE_STATE_ACCOUNT1_B64"] = "SESSION_1"
        os.environ["MI_STORAGE_STATE_ACCOUNT3_B64"] = "SESSION_3"
        state = {}
        manager.initialize_account_schedule(state, date(2026, 11, 28))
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

    def test_unverified_account_does_not_borrow_other_accounts_rate(self):
        state = {
            "accounts": {
                "3": {
                    "points_history": [
                        {"date": "2027-01-01", "points": 100},
                        {"date": "2027-01-29", "points": 1100},
                    ]
                },
                "4": {"last_known_points": 500},
            }
        }
        rate, source = manager.account_planning_rate(state, 4, date(2027, 1, 30), 170)
        self.assertEqual(rate, 170.0)
        self.assertIn("theoretical ideal scenario only", source)
        self.assertIsNone(manager.estimate_account_weekly_rate(state["accounts"]["4"], date(2027, 1, 30)))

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
        self.set_empty_account_env()
        os.environ["MI_STORAGE_STATE_ACCOUNT3_B64"] = "SESSION_3"
        os.environ["ENABLE_DAILY_CLAIM_ACCOUNT3"] = "true"
        state = {"accounts": {}}
        self.mark_calendar_ready(state, 3, 1100, start_on="2027-01-13", observed_on="2027-01-29")
        state["accounts"]["3"]["mi_points_ledger"]["calendar_years"]["2027"]["baseline_credited_points"] = 0
        state["accounts"]["3"]["points_history"] = [
            {"date": "2027-01-01", "points": 100},
            {"date": "2027-01-29", "points": 1100},
        ]
        schedule = manager.initialize_account_schedule(state, date(2027, 1, 29))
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

    def test_unattributed_balance_drop_does_not_start_refill_countdown(self):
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
        self.assertIsNone(account.get("recovery_anchor_date"))
        self.assertIsNone(account.get("recovery_target_date"))
        self.assertIsNone(account.get("recovery_planning_basis"))
        self.assertFalse(account["ready_cycle_open"])
        self.assertTrue(
            manager.mi_points_ledger.has_unattributed_decrease_without_redemption(account)
        )

    def test_reaching_5000_without_redemption_does_not_start_refill_countdown(self):
        account = {
            "last_known_points": 4950,
            "points_history": [
                {"date": "2027-07-10", "points": 4270},
                {"date": "2027-08-07", "points": 4950},
            ],
        }
        manager.mi_points_ledger.reconcile_calendar_year(
            account,
            year=2027,
            credited_points_before_tracking=4950,
            reconciled_through="2027-08-07",
            source="test fixture",
            current_balance_points=4950,
            verified_point_lots=[{
                "credited_on": "2027-01-15",
                "expires_on": "2041-12-31",
                "remaining_points": 4950,
                "source": "test fixture",
            }],
        )
        manager.observe_balance_change(
            account, 5000, 5000, "2027-08-08T01:00:00+05:30"
        )
        self.assertTrue(account["ready_cycle_open"])
        self.assertIsNone(account.get("recovery_anchor_date"))
        self.assertIsNone(account.get("recovery_target_date"))
        self.assertIsNone(account.get("recovery_gap_points"))

    def test_recorded_full_and_partial_redemptions_calculate_different_refills(self):
        partial_account = {"last_known_points": 5000}
        full_account = {"last_known_points": 5000}
        for acc, redeemed_pts, after_pts in (
            (partial_account, 2500, 2500),
            (full_account, 5000, 0),
        ):
            manager.mi_points_ledger.reconcile_calendar_year(
                acc,
                year=2027,
                credited_points_before_tracking=0,
                reconciled_through="2027-08-07",
                source="test fixture",
                current_balance_points=5000,
                verified_point_lots=[{
                    "credited_on": "2026-06-01",
                    "expires_on": "2041-12-31",
                    "remaining_points": 5000,
                    "source": "test fixture",
                }],
            )
            acc["last_known_points"] = after_pts
            acc["points_updated_utc"] = "2027-08-07T18:00:00Z"
            manager.mi_points_ledger.record_redemption_transaction(
                acc,
                redeemed_on="2027-08-07",
                redeemed_points=redeemed_pts,
                balance_before=5000,
                balance_after=after_pts,
                transaction_id=f"tx-{redeemed_pts}",
                source="test voucher redemption",
                **sample_checkout_evidence(f"XMIN-GAP-{redeemed_pts}", max_points=5000),
                verified_post_redemption_lots=(
                    [{
                        "credited_on": "2026-06-01",
                        "expires_on": "2041-12-31",
                        "remaining_points": after_pts,
                        "source": "test fixture",
                    }]
                    if after_pts > 0 else []
                ),
            )
            acc["points_history"] = [
                {"date": "2027-07-10", "points": 4320},
                {"date": "2027-08-07", "points": 5000},
            ]
            manager.observe_balance_change(
                acc, after_pts, 5000, "2027-08-07T18:00:00+05:30"
            )

        self.assertEqual(partial_account["recovery_gap_points"], 2500)
        self.assertEqual(full_account["recovery_gap_points"], 5000)

        p_ready, _, _, _ = manager._estimated_ready_date(
            {"accounts": {"1": partial_account}}, 1, date(2027, 8, 7), 5000, 170
        )
        f_ready, _, _, _ = manager._estimated_ready_date(
            {"accounts": {"2": full_account}}, 2, date(2027, 8, 7), 5000, 170
        )
        self.assertIsNotNone(p_ready)
        self.assertIsNotNone(f_ready)
        self.assertLess(p_ready, f_ready)
        self.assertEqual((p_ready - date(2027, 8, 7)).days, 103)
        self.assertEqual((f_ready - date(2027, 8, 7)).days, 206)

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

    def test_recorded_additional_redemption_updates_remaining_gap(self):
        account = {
            "last_known_points": 5000,
            "ready_cycle_open": False,
            "points_history": [
                {"date": "2027-07-03", "points": 4150},
                {"date": "2027-08-07", "points": 5000},
            ],
        }
        manager.mi_points_ledger.record_redemption_transaction(
            account,
            redeemed_on="2027-08-07",
            redeemed_points=1800,
            balance_before=5000,
            balance_after=3200,
            transaction_id="tx-1",
            source="test redemption 1",
            **sample_checkout_evidence("XMIN-ADD-1", max_points=2000),
        )
        manager.mi_points_ledger.record_redemption_transaction(
            account,
            redeemed_on="2027-09-01",
            redeemed_points=700,
            balance_before=3200,
            balance_after=2500,
            transaction_id="tx-2",
            source="test redemption 2",
            **sample_checkout_evidence("XMIN-ADD-2", max_points=1000),
            verified_post_redemption_lots=[{
                "credited_on": "2026-06-01",
                "expires_on": "2041-12-31",
                "remaining_points": 2500,
                "source": "test fixture",
            }],
        )
        manager.observe_balance_change(
            account, 2500, 5000, "2027-09-01T18:00:00+05:30"
        )
        self.assertEqual(account["recovery_anchor_date"], "2027-09-01")
        self.assertEqual(account["recovery_gap_points"], 2500)
        self.assertIn("recorded_redemption", account["recovery_planning_basis"])

    def test_positive_earning_after_recorded_redemption_reduces_remaining_gap(self):
        account = {
            "last_known_points": 5000,
            "ready_cycle_open": False,
            "points_history": [
                {"date": "2027-08-20", "points": 3200},
                {"date": "2027-09-20", "points": 4000},
            ],
        }
        manager.mi_points_ledger.record_redemption_transaction(
            account,
            redeemed_on="2027-08-20",
            redeemed_points=1800,
            balance_before=5000,
            balance_after=3200,
            transaction_id="tx-partial",
            source="test partial redemption",
            **sample_checkout_evidence("XMIN-POS-1", max_points=2000),
        )
        account["last_known_points"] = 4000
        manager.mi_points_ledger.reconcile_calendar_year(
            account,
            year=2027,
            credited_points_before_tracking=1000,
            reconciled_through="2027-09-20",
            source="test fixture",
            current_balance_points=4000,
            verified_point_lots=[{
                "credited_on": "2027-01-01",
                "expires_on": "2041-12-31",
                "remaining_points": 4000,
                "source": "test fixture",
            }],
        )
        manager.observe_balance_change(
            account, 4000, 5000, "2027-09-20T01:00:00+05:30"
        )
        self.assertEqual(account["recovery_anchor_date"], "2027-08-20")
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
        account["last_known_points"] = 3200
        account["points_updated_utc"] = "2027-08-08T04:00:00Z"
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
        manager.mi_points_ledger.record_redemption_transaction(
            account,
            redeemed_on="2027-08-07",
            redeemed_points=1800,
            balance_before=5000,
            balance_after=3200,
            transaction_id="tx-partial-gate",
            source="test fixture voucher",
            **sample_checkout_evidence("XMIN-GATE-1", max_points=2000),
            verified_post_redemption_lots=[{
                "credited_on": "2025-01-01",
                "expires_on": "2041-12-31",
                "remaining_points": 3200,
                "source": "test fixture only",
            }],
        )
        account["points_history"] = [
            {"date": "2027-07-10", "points": 4600},
            {"date": "2027-08-07", "points": 5000},
        ]
        # 1,800 gap at verified 100 pts/week = 126 days from 2027-08-09 -> 2027-12-13.
        self.assertFalse(
            manager.account_can_fill_monthly_slot(
                3, state, date(2027, 8, 8), date(2027, 11, 1), 5000
            )
        )
        self.assertTrue(
            manager.account_can_fill_monthly_slot(
                3, state, date(2027, 8, 8), date(2027, 12, 1), 5000
            )
        )

    def test_proportional_recovery_projection_is_not_faster_than_measured_earning_pace(self):
        state = {
            "accounts": {
                "3": {
                    "last_known_points": 3300,
                    "claim_started_on": "2027-08-07",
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
        self.assertIn("verified", source)
        # 1,700 remaining at 25 net points/week takes 476 days from tomorrow.
        self.assertEqual(ready, date(2027, 9, 5) + timedelta(days=476))

    def test_measured_slow_account_cannot_fill_slot_using_only_maximum_theoretical_tiers(self):
        self.set_empty_account_env()
        os.environ["MI_STORAGE_STATE_ACCOUNT3_B64"] = "SESSION_3"
        os.environ["ENABLE_DAILY_CLAIM_ACCOUNT3"] = "true"
        state = {"accounts": {}}
        self.mark_calendar_ready(state, 3, 3300, start_on="2027-08-07", observed_on="2027-09-04")
        account = state["accounts"]["3"]
        for extra_year in (2028, 2029):
            manager.mi_points_ledger.reconcile_calendar_year(
                account,
                year=extra_year,
                credited_points_before_tracking=0,
                reconciled_through=f"{extra_year}-01-01",
                source="test multi-year budget baseline",
                current_balance_points=3300,
                verified_point_lots=[{
                    "credited_on": "2027-08-07",
                    "expires_on": "2041-12-31",
                    "remaining_points": 3300,
                    "source": "test fixture",
                }],
            )
        account["xiaomi_has_signed_today"] = True
        account["xiaomi_streak_observed_at"] = "2027-09-04T01:00:00+05:30"
        account["points_history"] = [
            {"date": "2027-08-07", "points": 3200},
            {"date": "2027-09-04", "points": 3300},
        ]
        # At 25/wk verified rate, +1,700 pts from 2027-09-05 takes 476 days -> 2028-12-24;
        # ideal 170/wk would finish in 70 days (2027-11), which must not be certified.
        self.assertFalse(
            manager.account_can_fill_monthly_slot(
                3, state, date(2027, 9, 4), date(2028, 11, 1), 5000
            )
        )
        self.assertTrue(
            manager.account_can_fill_monthly_slot(
                3, state, date(2027, 9, 4), date(2029, 1, 1), 5000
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

        # Neither 4,990 nor 5,000 can be certified for a monthly slot without reconciled lots.
        state["accounts"]["3"]["last_known_points"] = 4990
        self.assertFalse(
            manager.account_can_fill_monthly_slot(
                3, state, date(2026, 12, 6), date(2026, 12, 1), 5000
            )
        )

        # Operational balance at 5,000 is distinct from monthly-slot certification.
        state["accounts"]["3"]["last_known_points"] = 5000
        state["accounts"]["3"]["points_updated_utc"] = "2026-12-06T04:00:00Z"
        self.assertFalse(
            manager.account_can_fill_monthly_slot(
                3, state, date(2026, 12, 6), date(2026, 12, 1), 5000
            )
        )
        assessment = manager.assess_account_readiness(
            3, state, date(2026, 12, 6), target_points=5000, target_month=date(2026, 12, 1)
        )
        self.assertTrue(assessment["operational_for_daily_claims"])
        self.assertTrue(assessment["has_verified_target_balance"])
        self.assertFalse(assessment["eligible_for_monthly_slot"])
        self.assertEqual(assessment["primary_blocker"], "POINT_LOTS_UNRECONCILED")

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
        plan = manager.update_dynamic_monthly_calendar(state, today, 5000, 170)

        june = next(
            item for item in state["annual_calendar"]
            if item["month"] == "2027-06"
        )
        self.assertIsNone(june["account_id"])
        self.assertEqual(june["slot_status"], "NOT_CERTIFIABLE")
        self.assertIsNone(june["estimated_ready_date"])

        assessment = manager.assess_account_readiness(
            2, state, today, target_points=5000, target_month=date(2027, 6, 1)
        )
        self.assertTrue(assessment["has_verified_target_balance"])
        self.assertEqual(assessment["projected_valid_balance"], 0)
        self.assertEqual(assessment["expiry_projection"]["points_expired_before_window"], 5000)
        self.assertFalse(assessment["eligible_for_monthly_slot"])
        self.assertEqual(assessment["primary_blocker"], "POINTS_EXPIRING_BEFORE_WINDOW")
        self.assertIsNone(assessment["certified_ready_date"])
        self.assertFalse(plan["next_month_policy_ready"] if plan.get("month") == "2027-06" else False)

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
            2, state, today, date(2026, 12, 1), 5000
        )
        self.assertFalse(eligible)
        self.assertEqual(blocker, "POINT_LOTS_UNRECONCILED")

        plan = manager.update_dynamic_monthly_calendar(state, today, 5000, 170)
        slot0 = state["annual_calendar"][0]
        self.assertIsNone(plan["current_slot_account_id"])
        self.assertFalse(plan["current_slot_available"])
        self.assertEqual(slot0["slot_status"], "NOT_CERTIFIABLE")
        self.assertEqual(plan["current_slot_blocker_status"], "POINT_LOTS_UNRECONCILED")
        self.assertEqual(
            plan["replacement_blocker_counts"],
            {"POINT_LOTS_UNRECONCILED": len(manager.ROTATION_ACCOUNT_IDS)},
        )
        self.assertIn("POINT_LOTS_UNRECONCILED", plan["slot_replacement_reason"])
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
        state["accounts"]["1"]["mi_points_ledger"]["calendar_years"]["2027"]["baseline_credited_points"] = 0
        state["accounts"]["1"]["points_history"] = [
            {"date": "2026-11-08", "points": 2000},
            {"date": "2026-12-06", "points": 3000},
        ]
        self.mark_calendar_ready(state, 3, 4900, observed_on="2026-12-06")  # Higher balance, but no session secret.
        manager.initialize_account_schedule(state, date(2026, 12, 6))

        manager.update_dynamic_monthly_calendar(
            state, date(2026, 12, 6), 5000, 170
        )

        self.assertEqual(state["account_schedule"]["2"]["target_ready_month"], "2026-12")
        self.assertEqual(state["account_schedule"]["1"]["target_ready_month"], "2027-03")
        self.assertIsNone(state["account_schedule"].get("3", {}).get("target_ready_month"))

    def test_next_month_dynamic_choice_uses_fastest_enabled_balance_and_preserves_current_slot(self):
        self.set_empty_account_env()
        today = date(2026, 11, 5)
        for account_id in (1, 2, 3):
            os.environ[f"MI_STORAGE_STATE_ACCOUNT{account_id}_B64"] = f"SESSION_{account_id}"
            os.environ[f"ENABLE_DAILY_CLAIM_ACCOUNT{account_id}"] = "true"
        state = {"accounts": {}}
        for account_id, points in ((1, 4500), (2, 5000), (3, 4900)):
            self.mark_calendar_ready(state, account_id, points, observed_on=today.isoformat())
            state["accounts"][str(account_id)]["mi_points_ledger"]["calendar_years"]["2027"]["baseline_credited_points"] = 0
            state["accounts"][str(account_id)]["points_history"] = [
                {"date": (today - timedelta(days=28)).isoformat(), "points": max(0, points - 680)},
                {"date": today.isoformat(), "points": points},
            ]
        schedule = manager.initialize_account_schedule(state, today)
        plan = manager.update_dynamic_monthly_calendar(state, today, 5000, 170)
        self.assertEqual(plan["current_slot_account_id"], 2)
        self.assertEqual(plan["account_id"], 3)
        self.assertEqual(plan["month"], "2026-12")
        self.assertTrue(plan["selected_from_enabled_account"])
        self.assertEqual(schedule["2"]["target_ready_month"], "2026-11")
        self.assertEqual(schedule["3"]["target_ready_month"], "2026-12")
        self.assertEqual(schedule["1"]["target_ready_month"], "2027-01")

    def test_dynamic_calendar_assignment_survives_next_daily_initialization(self):
        self.set_empty_account_env()
        today = date(2026, 11, 5)
        for account_id in (2, 1, 3):
            os.environ[f"MI_STORAGE_STATE_ACCOUNT{account_id}_B64"] = f"SESSION_{account_id}"
            os.environ[f"ENABLE_DAILY_CLAIM_ACCOUNT{account_id}"] = "true"
        state = {"accounts": {}}
        for account_id, points in ((2, 5000), (1, 100), (3, 4900)):
            self.mark_calendar_ready(state, account_id, points, observed_on=today.isoformat())
            state["accounts"][str(account_id)]["mi_points_ledger"]["calendar_years"]["2027"]["baseline_credited_points"] = 0
            state["accounts"][str(account_id)]["points_history"] = [
                {"date": (today - timedelta(days=28)).isoformat(), "points": max(0, points - 680)},
                {"date": today.isoformat(), "points": points},
            ]
        schedule = manager.initialize_account_schedule(state, today)
        manager.update_dynamic_monthly_calendar(state, today, 5000, 170)
        self.assertEqual(schedule["2"]["target_ready_month"], "2026-11")
        self.assertEqual(schedule["3"]["target_ready_month"], "2026-12")
        next_day = manager.initialize_account_schedule(state, today + timedelta(days=1))
        self.assertEqual(next_day["3"]["target_ready_month"], "2026-12")
        self.assertEqual(next_day["2"]["target_ready_month"], "2026-11")
        self.assertEqual(state["calendar_version"], 6)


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

    def test_rolling_calendar_covers_twelve_months_and_leaves_uncertifiable_slots_unassigned(self):
        self.set_empty_account_env()
        today = date(2026, 11, 5)
        state = {"accounts": {}}
        balances = {
            1: 4800, 2: 5000, 3: 4500, 4: 4100, 5: 3700,
            6: 3300, 7: 2900, 8: 2500, 9: 2100,
        }
        for account_id in manager.ROTATION_ACCOUNT_IDS:
            os.environ[f"MI_STORAGE_STATE_ACCOUNT{account_id}_B64"] = f"SESSION_{account_id}"
            os.environ[f"ENABLE_DAILY_CLAIM_ACCOUNT{account_id}"] = "true"
            pts = balances[account_id]
            self.mark_calendar_ready(state, account_id, pts, observed_on=today.isoformat())
            state["accounts"][str(account_id)]["mi_points_ledger"]["calendar_years"]["2027"]["baseline_credited_points"] = 0
            state["accounts"][str(account_id)]["points_history"] = [
                {"date": (today - timedelta(days=28)).isoformat(), "points": max(0, pts - 680)},
                {"date": today.isoformat(), "points": pts},
            ]
        schedule = manager.initialize_account_schedule(state, today)
        manager.update_dynamic_monthly_calendar(state, today, 5000, 170)
        calendar = state["annual_calendar"]
        self.assertEqual(len(calendar), 12)
        self.assertEqual(calendar[0]["month"], "2026-11")
        self.assertEqual(calendar[-1]["month"], "2027-10")
        self.assertEqual(calendar[0]["window_start"], "2026-11-01")
        self.assertEqual(calendar[0]["window_end"], "2026-11-14")
        self.assertEqual(schedule["2"]["target_ready_month"], "2026-11")
        # Without any recorded redemptions, only the 9 primary accounts can fill 9 unique slots;
        # the remaining 3 months stay honestly NOT_CERTIFIABLE instead of forcing a fake repeat.
        uncertifiable_tail = [item for item in calendar if item["account_id"] is None]
        self.assertEqual(len(uncertifiable_tail), 3)
        self.assertTrue(all(item["slot_status"] == "NOT_CERTIFIABLE" for item in uncertifiable_tail))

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
        today = date(2026, 11, 5)
        for account_id in (2, 1):
            os.environ[f"MI_STORAGE_STATE_ACCOUNT{account_id}_B64"] = f"SESSION_{account_id}"
            os.environ[f"ENABLE_DAILY_CLAIM_ACCOUNT{account_id}"] = "true"
        state = {"accounts": {"2": {"manual_reauth_required": True, "session_health": "login_required"}}}
        self.mark_calendar_ready(state, 1, 5000, observed_on=today.isoformat())
        schedule = manager.initialize_account_schedule(state, today)
        plan = manager.update_dynamic_monthly_calendar(state, today, 5000, 170)
        self.assertEqual(plan["current_slot_account_id"], 1)
        self.assertTrue(plan["current_slot_available"])
        self.assertNotIn("2", schedule)
        self.assertEqual(schedule["1"]["target_ready_month"], "2026-11")

    def test_dhaval_is_primary_and_eligible_without_fixed_ninth_month(self):
        self.set_empty_account_env()
        today = date(2026, 11, 5)
        os.environ["MI_STORAGE_STATE_ACCOUNT9_B64"] = "DHAVAL_SESSION"
        os.environ["ENABLE_DAILY_CLAIM_ACCOUNT9"] = "true"
        # Empty unverified state does NOT invent a 2028-02 hard-coded assignment.
        empty_state = {"accounts": {}}
        empty_schedule = manager.initialize_account_schedule(empty_state, today)
        self.assertTrue(manager.account_is_rotation_eligible(9, empty_state))
        self.assertEqual(empty_schedule, {})

        # When DHAVAL is genuinely ready first, DHAVAL wins the immediate slot dynamically.
        ready_state = {"accounts": {}}
        self.mark_calendar_ready(ready_state, 9, 5000, observed_on=today.isoformat())
        manager.initialize_account_schedule(ready_state, today)
        plan = manager.update_dynamic_monthly_calendar(ready_state, today, 5000, 170)
        self.assertEqual(plan["current_slot_account_id"], 9)
        self.assertEqual(ready_state["account_schedule"]["9"]["target_ready_month"], "2026-11")

    def test_hiral_and_dhaval_appear_in_the_nine_account_annual_calendar(self):
        self.set_empty_account_env()
        today = date(2026, 11, 5)
        state = {"accounts": {}}
        balances = {
            1: 5000, 2: 4700, 3: 4400, 4: 4100, 5: 3800,
            6: 3500, 7: 3200, 8: 2900, 9: 2600,
        }
        for account_id in manager.ROTATION_ACCOUNT_IDS:
            os.environ[f"MI_STORAGE_STATE_ACCOUNT{account_id}_B64"] = f"SESSION_{account_id}"
            os.environ[f"ENABLE_DAILY_CLAIM_ACCOUNT{account_id}"] = "true"
            pts = balances[account_id]
            self.mark_calendar_ready(state, account_id, pts, observed_on=today.isoformat())
            state["accounts"][str(account_id)]["mi_points_ledger"]["calendar_years"]["2027"]["baseline_credited_points"] = 0
            state["accounts"][str(account_id)]["points_history"] = [
                {"date": (today - timedelta(days=28)).isoformat(), "points": max(0, pts - 680)},
                {"date": today.isoformat(), "points": pts},
            ]
        manager.initialize_account_schedule(state, today)
        manager.update_dynamic_monthly_calendar(state, today, 5000, 170)
        self.assertEqual(len(state["account_schedule"]), 9)
        self.assertEqual(len(state["annual_calendar"]), 12)
        annual_ids = [item["account_id"] for item in state["annual_calendar"]]
        annual_labels = [item["label"] for item in state["annual_calendar"]]
        self.assertIn(6, annual_ids)
        self.assertIn(9, annual_ids)
        self.assertIn("HIRAL", annual_labels)
        self.assertIn("DHAVAL", annual_labels)

    def test_nine_account_break_even_rate_and_measured_capacity_warning(self):
        self.set_empty_account_env()
        os.environ["MI_STORAGE_STATE_ACCOUNT3_B64"] = "SESSION_3"
        os.environ["ENABLE_DAILY_CLAIM_ACCOUNT3"] = "true"
        required = manager.minimum_weekly_rate_for_rotation(5000, 9)
        self.assertGreater(required, 127.0)
        self.assertLess(required, 129.0)
        state = {"accounts": {}}
        self.mark_calendar_ready(state, 3, 4500, observed_on="2027-01-30")
        state["accounts"]["3"]["mi_points_ledger"]["calendar_years"]["2027"]["baseline_credited_points"] = 0
        state["accounts"]["3"]["points_history"] = [
            {"date": "2027-01-01", "points": 4293},
            {"date": "2027-01-30", "points": 4500},
        ]
        schedule = manager.initialize_account_schedule(state, date(2027, 1, 30))
        manager.refresh_pacing_schedule(state, schedule, date(2027, 1, 30), 5000, 170)
        self.assertEqual(schedule["3"]["capacity_status"], "BELOW_BREAK_EVEN")
        self.assertLess(schedule["3"]["measured_weekly_rate_points"], required)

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
        self.assertIn("• KIRTAN (A2)  570 → 680 (+110 TODAY · CLAIMED) ✅", message)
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
        # Nine primary accounts with redemption-reopened cycles sustain 12x5,000/yr cleanly.
        issues_nine = manager.collect_manager_issues([], {"accounts": {}})
        self.assertFalse(
            any(item["fingerprint"].startswith("XIAOMI_ANNUAL_CAP|") for item in issues_nine)
        )
        # Reducing fleet size below sustainable pace ceiling raises the capacity alert.
        with patch.object(manager, "ROTATION_ACCOUNT_IDS", (1, 2, 3, 4)):
            issues_four = manager.collect_manager_issues([], {"accounts": {}})
        policy = next(
            item for item in issues_four
            if item["fingerprint"].startswith("XIAOMI_ANNUAL_CAP|")
        )
        self.assertEqual(policy["account_id"], 0)
        self.assertIn("60,000", policy["action"])
        self.assertIn("shortfall", policy["action"])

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
        self.assertEqual(state["telegram_issue_state"], {})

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
        with patch.object(manager, "ROTATION_ACCOUNT_IDS", (1, 2, 3, 7)), patch.object(
            manager, "send_telegram", return_value=True
        ) as send:
            self.assertTrue(manager.send_manager_issue_alerts(results, state))
            first_message = send.call_args.args[0]
            self.assertIn("VIMAL (A7) — Session logged out", first_message)
            self.assertIn("Fresh monthly 5,000-point cycles exceed sustainable fleet capacity", first_message)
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
        fingerprint = "MONTHLY_SLOT_NOT_CERTIFIABLE|2027-06|UNCLASSIFIED_READINESS_BLOCK|No verified replacement is ready."
        state = {
            "accounts": {},
            "next_month_candidate": {
                "current_slot_available": False,
                "current_slot_month": "2027-06",
                "slot_replacement_reason": "No verified replacement is ready.",
            },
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


    def test_future_year_forecast_requires_verified_target_year_baseline(self):
        self.set_empty_account_env()
        os.environ["MI_STORAGE_STATE_ACCOUNT2_B64"] = "SESSION_2"
        os.environ["ENABLE_DAILY_CLAIM_ACCOUNT2"] = "true"
        state = {"accounts": {}}
        self.mark_calendar_ready(state, 2, 1020, observed_on="2026-11-28")
        # The 2027 allowance cannot be invented when its baseline is unverified.
        state["accounts"]["2"]["mi_points_ledger"]["calendar_years"].pop("2027")
        today = date(2026, 11, 28)
        eligible, blocker = manager.account_monthly_slot_eligibility(
            2, state, today, date(2027, 6, 1), 5000
        )
        self.assertFalse(eligible)
        self.assertEqual(blocker, "ANNUAL_BASELINE_UNVERIFIED")
        self.assertFalse(
            manager.account_can_fill_monthly_slot(2, state, today, date(2027, 6, 1), 5000)
        )
        manager.update_dynamic_monthly_calendar(state, today, 5000, 170)
        june = next(item for item in state["annual_calendar"] if item["month"] == "2027-06")
        self.assertIsNone(june["account_id"])
        self.assertEqual(june["slot_status"], "NOT_CERTIFIABLE")
        assessment = manager.assess_account_readiness(
            2, state, today, target_points=5000, target_month=date(2027, 6, 1)
        )
        self.assertEqual(assessment["primary_blocker"], "ANNUAL_BASELINE_UNVERIFIED")

    def test_all_nine_primary_accounts_continue_daily_claims_after_5000_points(self):
        self.set_empty_account_env()
        state = {"accounts": {}}
        for account_id in manager.ROTATION_ACCOUNT_IDS:
            os.environ[f"MI_STORAGE_STATE_ACCOUNT{account_id}_B64"] = f"SESSION_{account_id}"
            os.environ[f"ENABLE_DAILY_CLAIM_ACCOUNT{account_id}"] = "true"
            self.mark_calendar_ready(state, account_id, 5000, observed_on="2026-12-06")
            plan = manager.ensure_account_adaptive_plan(state, account_id, date(2026, 12, 6), 5000)
            self.assertNotIn("paused", str(plan.get("pacing_source", "")).lower())
            self.assertTrue(manager.account_is_rotation_eligible(account_id, state))
            import claim
            decision = claim.adaptive_account_claim_gate(
                controller_enabled=True,
                global_release=True,
                annual_budget_allowed=True,
                observed_balance=5000,
                target_points=5000,
            )
            self.assertEqual(decision, claim.target_balance_claim_decision(5000, 5000))
            self.assertEqual(
                claim.adaptive_wallet_capacity_claim_gate(
                    controller_enabled=True,
                    observed_balance=5000,
                    wallet_reserve_points=10,
                    expected_credit_points=10,
                ),
                "WALLET_CREDIT_MAY_LAPSE",
            )
            assessment = manager.assess_account_readiness(
                account_id, state, date(2026, 12, 6), target_points=5000, target_month=date(2026, 12, 1)
            )
            self.assertTrue(assessment["operational_for_daily_claims"])
            self.assertTrue(assessment["has_verified_target_balance"])

    def test_annual_allowance_exhaustion_prevents_unsupported_readiness_forecast(self):
        self.set_empty_account_env()
        os.environ["MI_STORAGE_STATE_ACCOUNT4_B64"] = "SESSION_4"
        os.environ["ENABLE_DAILY_CLAIM_ACCOUNT4"] = "true"
        state = {"accounts": {}}
        self.mark_calendar_ready(state, 4, 4800, observed_on="2027-06-01")
        account = state["accounts"]["4"]
        manager.mi_points_ledger.reconcile_calendar_year(
            account,
            year=2027,
            credited_points_before_tracking=5000,
            reconciled_through="2027-06-01",
            source="test fixture: 5,000 annual limit already exhausted",
            current_balance_points=4800,
            verified_point_lots=[{
                "credited_on": "2027-01-01",
                "expires_on": "2041-12-31",
                "remaining_points": 4800,
                "source": "test fixture",
            }],
        )
        account["points_history"] = [
            {"date": "2027-05-04", "points": 4120},
            {"date": "2027-06-01", "points": 4800},
        ]
        assessment = manager.assess_account_readiness(
            4, state, date(2027, 6, 1), target_points=5000, target_month=date(2027, 7, 1)
        )
        self.assertFalse(assessment["eligible_for_monthly_slot"])
        self.assertEqual(assessment["primary_blocker"], "ANNUAL_CAP_HEADROOM_INSUFFICIENT")
        self.assertIsNone(assessment["certified_ready_date"])
        self.assertTrue(assessment["theoretical_forecast"]["is_theoretical_only"])

    def test_configured_secret_alone_does_not_certify_session_or_monthly_slot(self):
        self.set_empty_account_env()
        today = date(2026, 12, 6)
        os.environ["MI_STORAGE_STATE_ACCOUNT5_B64"] = "SESSION_5"
        os.environ["ENABLE_DAILY_CLAIM_ACCOUNT5"] = "true"
        state = {"accounts": {}}
        self.mark_calendar_ready(state, 5, 5000, observed_on=today.isoformat())
        acct = state["accounts"]["5"]
        # Simulate a newly added or replaced secret that has not yet passed a read-only diagnostic.
        acct.pop("session_health", None)
        acct.pop("last_session_verified_at", None)

        self.assertTrue(manager.account_is_rotation_eligible(5, state))
        self.assertTrue(manager.account_requires_initial_diagnostic(acct))
        verified, status = manager.account_session_verification_status(5, state)
        self.assertFalse(verified)
        self.assertEqual(status, "SESSION_NOT_VERIFIED_BY_DIAGNOSTIC")

        assessment = manager.assess_account_readiness(
            5, state, today, target_points=5000, target_month=date(2026, 12, 1)
        )
        self.assertTrue(assessment["configured_for_operation"])
        self.assertFalse(assessment["session_verified"])
        self.assertFalse(assessment["operational_for_daily_claims"])
        self.assertFalse(assessment["eligible_for_monthly_slot"])
        self.assertEqual(assessment["primary_blocker"], "SESSION_NOT_VERIFIED_BY_DIAGNOSTIC")

        plan = manager.update_dynamic_monthly_calendar(state, today, 5000, 170)
        self.assertEqual(plan["configured_active_accounts"], 1)
        self.assertEqual(plan["verified_session_accounts_count"], 0)
        self.assertIsNone(plan["current_slot_account_id"])
        self.assertFalse(plan["current_slot_available"])

        # After an initial read-only diagnostic verifies session health, slot certification unlocks.
        manager.update_account_session_health(
            acct, "DIAGNOSTIC_ONLY", f"{today.isoformat()}T04:05:00+05:30"
        )
        unlocked = manager.assess_account_readiness(
            5, state, today, target_points=5000, target_month=date(2026, 12, 1)
        )
        self.assertTrue(unlocked["session_verified"])
        self.assertTrue(unlocked["operational_for_daily_claims"])
        self.assertTrue(unlocked["eligible_for_monthly_slot"])

    def test_ambiguous_same_day_credit_and_redemption_fails_closed_for_monthly_slot(self):
        self.set_empty_account_env()
        today = date(2027, 6, 5)
        os.environ["MI_STORAGE_STATE_ACCOUNT4_B64"] = "SESSION_4"
        os.environ["ENABLE_DAILY_CLAIM_ACCOUNT4"] = "true"
        state = {"accounts": {}}
        self.mark_calendar_ready(state, 4, 4000, observed_on=today.isoformat())
        acct = state["accounts"]["4"]
        acct["mi_points_ledger"]["calendar_years"]["2027"]["baseline_credited_points"] = 0
        # Same-day Daily Fire event 4000 -> 4110 and same-day redemption 5000 -> 2500
        # without timestamps or explicit same_day_order cannot establish ordering safely.
        manager.mi_points_ledger.record_verified_daily_fire_credit(
            acct,
            credited_on=today,
            before_points=4000,
            after_points=4110,
            result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
            expected_credit_points=110,
        )
        acct["last_known_points"] = 5000
        manager.mi_points_ledger.record_redemption_transaction(
            acct,
            redeemed_on=today,
            redeemed_points=2500,
            balance_before=5000,
            balance_after=2500,
            transaction_id="tx-ambig-mgr",
            source="Xiaomi voucher",
            **sample_checkout_evidence("XMIN-AMBIG-1", max_points=2500),
            verified_post_redemption_lots=[{
                "credited_on": "2027-01-01",
                "expires_on": "2041-12-31",
                "remaining_points": 2500,
            }],
        )
        acct["points_history"] = [
            {"date": "2027-05-08", "points": 3320},
            {"date": "2027-06-05", "points": 4000},
        ]
        blocked = manager.assess_account_readiness(
            4, state, today, target_points=5000, target_month=date(2027, 10, 1)
        )
        self.assertFalse(blocked["eligible_for_monthly_slot"])
        self.assertEqual(blocked["readiness_status"], "NOT_CERTIFIABLE")
        self.assertIn("SAME_DAY_CREDIT_ORDER_UNVERIFIED", blocked["certification_blockers"])
        self.assertIsNone(blocked["certified_ready_date"])

    def test_delayed_day_plus_one_redemption_recording_clears_readiness_blocker(self):
        self.set_empty_account_env()
        day_d = date(2027, 8, 7)
        day_d1 = date(2027, 8, 8)
        os.environ["MI_STORAGE_STATE_ACCOUNT3_B64"] = "SESSION_3"
        os.environ["ENABLE_DAILY_CLAIM_ACCOUNT3"] = "true"
        state = {"accounts": {}}
        self.mark_calendar_ready(state, 3, 5000, observed_on=day_d.isoformat())
        acct = state["accounts"]["3"]
        acct["mi_points_ledger"]["calendar_years"]["2027"]["baseline_credited_points"] = 0

        # Manager sees the 5,000 -> 2,500 balance drop on Day D+1.
        manager.mi_points_ledger.record_unattributed_balance_change(
            acct,
            observed_on=day_d1,
            delta_points=-2500,
            reason="Balance changed outside a verified automated Daily Fire credit window",
        )
        manager.observe_balance_change(acct, 2500, 5000, "2027-08-08T00:15:00+05:30")
        acct["points_updated_utc"] = "2027-08-08T04:00:00Z"
        # Give verified Daily Fire ledger history ending the day before redemption (28+ days -> 110/wk).
        for idx, offset in enumerate((0, 7, 14, 21, 28)):
            ev_day = date(2027, 7, 9) + timedelta(days=offset)
            b_pts = 3000 + idx * 110
            manager.mi_points_ledger.record_verified_daily_fire_credit(
                acct,
                credited_on=ev_day,
                before_points=b_pts,
                after_points=b_pts + 110,
                result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
                expected_credit_points=110,
            )
        acct["last_known_points"] = 2500
        acct["points_updated_utc"] = "2027-08-08T04:00:00Z"

        blocked = manager.assess_account_readiness(
            3, state, day_d1, target_points=5000, target_month=date(2028, 3, 1)
        )
        self.assertFalse(blocked["eligible_for_monthly_slot"])
        self.assertIn("REDEMPTION_NOT_RECORDED", blocked["certification_blockers"])

        # Owner records the Day D redemption on Day D+1 with reconciled lots.
        manager.mi_points_ledger.record_redemption_transaction(
            acct,
            redeemed_on=day_d,
            redeemed_points=2500,
            balance_before=5000,
            balance_after=2500,
            transaction_id="tx-delayed-d1",
            source="Xiaomi voucher checked on D+1",
            **sample_checkout_evidence("XMIN-DELAY-1", max_points=2500),
            verified_post_redemption_lots=[{
                "credited_on": "2027-01-01",
                "expires_on": "2041-12-31",
                "remaining_points": 2500,
            }],
        )
        certified = manager.assess_account_readiness(
            3, state, day_d1, target_points=5000, target_month=date(2028, 3, 1)
        )
        self.assertTrue(certified["eligible_for_monthly_slot"], repr(certified))
        self.assertEqual(certified["points_needed"], 2500)
        self.assertNotIn("REDEMPTION_NOT_RECORDED", certified["certification_blockers"])

    def test_pre_redemption_4990_to_5000_late_observation_never_inflates_readiness(self):
        self.set_empty_account_env()
        today = date(2027, 8, 7)
        os.environ["MI_STORAGE_STATE_ACCOUNT4_B64"] = "SESSION_4"
        os.environ["ENABLE_DAILY_CLAIM_ACCOUNT4"] = "true"
        state = {"accounts": {}}
        self.mark_calendar_ready(state, 4, 4990, observed_on=today.isoformat())
        acct = state["accounts"]["4"]
        acct["mi_points_ledger"]["calendar_years"]["2027"]["baseline_credited_points"] = 0
        manager.mi_points_ledger.record_verified_daily_fire_credit(
            acct,
            credited_on=today,
            before_points=4990,
            after_points=5000,
            result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
            expected_credit_points=10,
            credited_at=None,
            observed_at="2027-08-07T15:00:00+05:30",
        )
        manager.mi_points_ledger.record_redemption_transaction(
            acct,
            redeemed_on=today,
            redeemed_points=2500,
            balance_before=5000,
            balance_after=2500,
            transaction_id="tx-pre-4990-mgr",
            source="Xiaomi voucher",
            **sample_checkout_evidence("XMIN-OBS-1", max_points=2500),
            redeemed_at="2027-08-07T12:00:00+05:30",
            verified_post_redemption_lots=[{
                "credited_on": "2027-01-01",
                "expires_on": "2041-12-31",
                "remaining_points": 2500,
            }],
        )
        ready_check = manager.assess_account_readiness(
            4, state, today, target_points=5000, target_month=date(2028, 3, 1)
        )
        self.assertEqual(
            ready_check["redemption_summary"]["verified_credits_after_redemption"], 0
        )
        self.assertEqual(ready_check["points_needed"], 2500)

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

    def test_post_redemption_same_year_refill_certifies_above_5000_gross_credits(self):
        self.set_empty_account_env()
        today = date(2027, 7, 10)
        os.environ["MI_STORAGE_STATE_ACCOUNT4_B64"] = "SESSION_4"
        os.environ["ENABLE_DAILY_CLAIM_ACCOUNT4"] = "true"
        state = {"accounts": {}}
        self.mark_calendar_ready(state, 4, 5000, observed_on="2027-05-31")
        account = state["accounts"]["4"]
        # Historical 5,000 gross credits accumulated earlier in 2027, then redeemed 5,000 -> 2,500.
        manager.mi_points_ledger.reconcile_calendar_year(
            account,
            year=2027,
            credited_points_before_tracking=5000,
            reconciled_through="2027-05-31",
            source="Cycle 1 earned 5,000 before June redemption",
            current_balance_points=5000,
            verified_point_lots=[{
                "credited_on": "2027-02-01",
                "expires_on": "2041-12-31",
                "remaining_points": 5000,
            }],
        )
        manager.mi_points_ledger.record_redemption_transaction(
            account,
            redeemed_on="2027-06-01",
            redeemed_points=2500,
            balance_before=5000,
            balance_after=2500,
            transaction_id="rdm-2027-partial",
            source="Owner verified voucher redemption",
            **sample_checkout_evidence("XMIN-CYCLE-1", max_points=2500),
            verified_post_redemption_lots=[{
                "credited_on": "2027-02-01",
                "expires_on": "2041-12-31",
                "remaining_points": 2500,
            }],
        )
        # Earn verified credits in Cycle 2 across 35 days (total gross > 5,000, pace ~154/week).
        bal = 2500
        for day_offset, pts in (
            (1, 10), (2, 10), (7, 110),
            (8, 10), (9, 10), (14, 110),
            (15, 10), (16, 10), (21, 110),
            (22, 10), (23, 10), (28, 110),
            (29, 10), (30, 10), (35, 110),
        ):
            credit_day = (date(2027, 6, 1) + timedelta(days=day_offset)).isoformat()
            manager.mi_points_ledger.record_verified_daily_fire_credit(
                account,
                credited_on=credit_day,
                before_points=bal,
                after_points=bal + pts,
                result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
                expected_credit_points=pts,
            )
            bal += pts
            account["last_known_points"] = bal
        account["points_updated_utc"] = "2027-07-10T04:00:00Z"

        assessment = manager.assess_account_readiness(
            4, state, today, target_points=5000, target_month=date(2027, 11, 1)
        )
        self.assertTrue(assessment["eligible_for_monthly_slot"], repr(assessment))
        self.assertEqual(assessment["readiness_status"], "CERTIFIED_ON_TRACK")
        self.assertEqual(assessment["gross_calendar_year_credits"], 5650)
        self.assertEqual(assessment["verified_net_redeemed_points"], 2500)
        self.assertEqual(assessment["verified_credits_after_redemption"], 650)
        self.assertEqual(assessment["remaining_wallet_capacity"], 1850)
        self.assertEqual(assessment["points_needed"], 1850)

        # Daily check-in also stays active at full 5,000 balance regardless of annual ledger.
        account["last_known_points"] = 5000
        account["mi_points_ledger"]["verified_point_lots"] = [{
            "credited_on": "2027-07-01",
            "estimated_expires_on": "2041-12-31",
            "expiry_date_is_estimate": False,
            "remaining_points": 5000,
        }]
        full_assessment = manager.assess_account_readiness(
            4, state, today, target_points=5000, target_month=date(2027, 11, 1)
        )
        self.assertTrue(full_assessment["operational_for_daily_claims"])
        self.assertTrue(full_assessment["has_verified_target_balance"])

    def test_streak_memory_seven_consecutive_bonus_rollover_and_day8_to_day13(self):
        sm = manager.streak_memory
        acct = {}
        # Start from confirmed missed Day 0, then 7 consecutive IST claims through Day 7 (+100 weekly bonus).
        sm.record_confirmed_missed_day(acct, missed_on="2026-11-30", reason="missed before cycle")
        for day_num in range(1, 7):
            d = date(2026, 12, day_num)
            res = sm.record_verified_daily_claim(
                acct, claimed_at=f"{d.isoformat()}T00:15:00+05:30", source="DAILY_CLAIM_VERIFIED_POINTS_INCREASED"
            )
            self.assertTrue(res["recorded"])
            snap = sm.reconstruct_streak_from_history(acct, as_of_date=d)
            self.assertEqual(snap["status"], "KNOWN")
            self.assertEqual(snap["streak_days"], day_num)

        # Heading into Day 7 (Dec 7) before clicking: offline reconstructed streak=6 protects seventh-day bonus!
        day7 = date(2026, 12, 7)
        pre_day7 = sm.reconstruct_streak_from_history(acct, as_of_date=day7)
        self.assertEqual(pre_day7["status"], "KNOWN")
        self.assertEqual(pre_day7["streak_days"], 6)
        self.assertEqual(pre_day7["next_claim_streak_day"], 7)
        self.assertTrue(manager.should_force_seventh_day_claim(acct, day7))
        self.assertEqual(
            manager.adaptive_daily_claim_decision(acct, day7),
            (True, "PROTECT_SEVENTH_DAY_BONUS", 170),
        )

        # Claim Day 7 + verify seventh-day +100 weekly bonus (total +110 Daily Fire delta).
        sm.record_verified_daily_claim(acct, claimed_at="2026-12-07T00:15:00+05:30", source="DAILY_CLAIM_VERIFIED_POINTS_INCREASED")
        bonus = sm.record_verified_weekly_bonus(
            acct,
            credited_at="2026-12-07T00:15:00+05:30",
            bonus_points=100,
            expected_credit_points=110,
            source="daily_fire_seventh_day_claim",
        )
        self.assertTrue(bonus["recorded"])
        on_day7 = sm.reconstruct_streak_from_history(acct, as_of_date=day7)
        self.assertEqual(on_day7["streak_days"], 7)
        self.assertTrue(on_day7["cycle_completed_today"])

        # Day 8 pre-claim starts next cycle at 0 until Day 8 claim succeeds.
        day8 = date(2026, 12, 8)
        pre_day8 = sm.reconstruct_streak_from_history(acct, as_of_date=day8)
        self.assertEqual(pre_day8["status"], "KNOWN")
        self.assertEqual(pre_day8["streak_days"], 0)
        self.assertEqual(pre_day8["next_claim_streak_day"], 1)
        self.assertTrue(pre_day8["cycle_completed_before_today"])

        # Exact Day 8–13 example: Day8=1, Day9=2, Day10=3, Day11 missed=0, Day12=1, Day13=2.
        expected_sequence = (
            (date(2026, 12, 8), "claimed", 1),
            (date(2026, 12, 9), "claimed", 2),
            (date(2026, 12, 10), "claimed", 3),
            (date(2026, 12, 11), "missed", 0),
            (date(2026, 12, 12), "claimed", 1),
            (date(2026, 12, 13), "claimed", 2),
        )
        for cur_date, action, expected_streak in expected_sequence:
            if action == "claimed":
                sm.record_verified_daily_claim(acct, claimed_at=f"{cur_date.isoformat()}T00:15:00+05:30")
            else:
                sm.record_confirmed_missed_day(acct, missed_on=cur_date, reason="Confirmed missed claim")
            state_cur = sm.reconstruct_streak_from_history(acct, as_of_date=cur_date)
            self.assertEqual(state_cur["status"], "KNOWN")
            self.assertEqual(state_cur["streak_days"], expected_streak)

    def test_streak_memory_missing_first_day_after_bonus_and_multiple_missed_days(self):
        sm = manager.streak_memory
        acct = {}
        sm.record_verified_daily_claim(acct, claimed_at="2026-12-07T00:15:00+05:30")
        sm.record_verified_weekly_bonus(
            acct,
            credited_at="2026-12-07T00:15:00+05:30",
            bonus_points=100,
            credited_points=110,
            expected_credit_points=110,
            source="daily_fire_seventh_day_claim",
        )
        # Missing first day right after weekly bonus (Dec 8) resets to 0.
        sm.record_confirmed_missed_day(acct, missed_on="2026-12-08")
        self.assertEqual(sm.reconstruct_streak_from_history(acct, as_of_date="2026-12-08")["streak_days"], 0)
        # Multiple consecutive missed days (Dec 9, Dec 10).
        sm.record_confirmed_missed_day(acct, missed_on="2026-12-09")
        sm.record_confirmed_missed_day(acct, missed_on="2026-12-10")
        self.assertEqual(sm.reconstruct_streak_from_history(acct, as_of_date="2026-12-10")["streak_days"], 0)
        # Successful claim on Dec 11 restarts at Day 1.
        sm.record_verified_daily_claim(acct, claimed_at="2026-12-11T00:15:00+05:30")
        day11 = sm.reconstruct_streak_from_history(acct, as_of_date="2026-12-11")
        self.assertEqual(day11["status"], "KNOWN")
        self.assertEqual(day11["streak_days"], 1)

    def test_streak_memory_deduplicates_and_rejects_arbitrary_100_point_bonus(self):
        sm = manager.streak_memory
        acct = {}
        sm.record_confirmed_missed_day(acct, missed_on="2026-12-07")
        first = sm.record_verified_daily_claim(acct, claimed_at="2026-12-08T00:15:00+05:30", claim_id="c-1")
        dup = sm.record_verified_daily_claim(acct, claimed_at="2026-12-08T01:15:00+05:30", claim_id="c-2")
        self.assertTrue(first["recorded"])
        self.assertFalse(dup["recorded"])
        self.assertEqual(dup["reason"], "duplicate_daily_claim")
        self.assertEqual(sm.reconstruct_streak_from_history(acct, as_of_date="2026-12-08")["streak_days"], 1)

    def test_streak_memory_bonus_deduplication_and_anti_spoof_adjustment_isolation(self):
        sm = manager.streak_memory
        acct = {}
        sm.record_verified_daily_claim(acct, claimed_at="2026-12-07T00:15:00+05:30")
        b1 = sm.record_verified_weekly_bonus(
            acct,
            credited_at="2026-12-07T00:15:00+05:30",
            bonus_points=100,
            credited_points=110,
            expected_credit_points=110,
            source="daily_fire_seventh_day_claim",
            bonus_id="b-1",
        )
        b2 = sm.record_verified_weekly_bonus(
            acct,
            credited_at="2026-12-07T01:15:00+05:30",
            bonus_points=100,
            credited_points=110,
            expected_credit_points=110,
            source="daily_fire_seventh_day_claim",
            bonus_id="b-2",
        )
        self.assertTrue(b1["recorded"])
        self.assertFalse(b2["recorded"])
        self.assertEqual(b2["reason"], "duplicate_weekly_bonus")

        # Arbitrary +100 balance adjustment must never be accepted as a weekly bonus.
        with self.assertRaisesRegex(ValueError, "arbitrary balance changes are rejected"):
            sm.record_verified_weekly_bonus(
                acct, credited_at="2026-12-08T00:15:00+05:30", bonus_points=100, source="unattributed_balance_adjustment"
            )
        manager.mi_points_ledger.record_unattributed_balance_change(
            acct, observed_on="2026-12-08", delta_points=100, reason="Unexplained +100 wallet credit"
        )
        sm.record_verified_daily_claim(acct, claimed_at="2026-12-08T00:15:00+05:30")
        day8_rec = acct["streak_memory"]["daily_records"]["2026-12-08"]
        self.assertFalse(day8_rec["weekly_bonus_verified"])
        sm.record_verified_daily_claim(acct, claimed_at="2026-12-09T00:15:00+05:30")
        self.assertEqual(sm.reconstruct_streak_from_history(acct, as_of_date="2026-12-09")["streak_days"], 2)

    def test_streak_memory_manual_api_claims_and_incomplete_history_unknown(self):
        sm = manager.streak_memory
        # Incomplete history returns UNKNOWN (never assumes missing days were missed).
        empty_acct = {}
        self.assertEqual(sm.reconstruct_streak_from_history(empty_acct, as_of_date="2026-12-10")["status"], "UNKNOWN")

        gap_acct = {}
        sm.record_confirmed_missed_day(gap_acct, missed_on="2026-12-07")
        sm.record_verified_daily_claim(gap_acct, claimed_at="2026-12-08T00:15:00+05:30")
        # 2026-12-09 intentionally missing (neither claimed nor confirmed missed).
        sm.record_verified_daily_claim(gap_acct, claimed_at="2026-12-10T00:15:00+05:30")
        unknown_gap = sm.reconstruct_streak_from_history(gap_acct, as_of_date="2026-12-10")
        self.assertEqual(unknown_gap["status"], "UNKNOWN")
        self.assertIsNone(unknown_gap["streak_days"])

        # Manual claims detected through Xiaomi API update persistent history accurately.
        manual_acct = {}
        sm.record_confirmed_missed_day(manual_acct, missed_on="2026-12-07")
        recon = sm.reconcile_live_streak_observation(
            manual_acct,
            has_signed_today=True,
            streak_days=1,
            observed_at="2026-12-08T10:00:00+05:30",
        )
        self.assertFalse(recon["conflict"])
        self.assertTrue(sm.is_day_claimed(manual_acct, "2026-12-08"))
        self.assertEqual(sm.reconstruct_streak_from_history(manual_acct, as_of_date="2026-12-08")["streak_days"], 1)

        # Manual Day 7 via API sets weekly_bonus_verified and rolls Day 9 to 0 before claim.
        day7_acct = {}
        sm.record_confirmed_missed_day(day7_acct, missed_on="2026-12-01")
        for d in range(2, 8):
            sm.record_verified_daily_claim(day7_acct, claimed_at=f"2026-12-0{d}T00:15:00+05:30")
        recon7 = sm.reconcile_live_streak_observation(
            day7_acct,
            has_signed_today=True,
            streak_days=7,
            observed_at="2026-12-08T12:00:00+05:30",
        )
        self.assertFalse(recon7["conflict"])
        self.assertTrue(day7_acct["streak_memory"]["daily_records"]["2026-12-08"]["weekly_bonus_verified"])
        self.assertEqual(sm.reconstruct_streak_from_history(day7_acct, as_of_date="2026-12-09")["streak_days"], 0)

    def test_streak_memory_live_conflict_override_preserves_discrepancy_and_fails_safely(self):
        sm = manager.streak_memory
        acct = {
            "adaptive_pacing": {
                "calendar": {
                    "segments": [{
                        "start_date": "2026-12-08",
                        "end_date": "2026-12-14",
                        "tier": 60,
                        "planned_claim_dates": ["2026-12-11"],
                    }]
                }
            }
        }
        sm.record_confirmed_missed_day(acct, missed_on="2026-12-07")
        for d in (8, 9, 10):
            sm.record_verified_daily_claim(acct, claimed_at=f"2026-12-{d:02d}T00:15:00+05:30")
        # Historical pre-claim streak on Dec 11 is 3, but live Xiaomi API says 6 with has_signed_today=False!
        recon = sm.reconcile_live_streak_observation(
            acct,
            has_signed_today=False,
            streak_days=6,
            observed_at="2026-12-11T00:15:00+05:30",
        )
        self.assertTrue(recon["conflict"])
        self.assertEqual(len(acct["streak_memory"]["discrepancies"]), 1)
        self.assertTrue(acct["streak_memory"]["conflict_active"])

        # Same-day live Xiaomi API remains authoritative (Day 7 bonus still protected).
        acct.update({
            "xiaomi_streak_source": "rewardcenter_api",
            "xiaomi_streak_observed_at": "2026-12-11T00:15:00+05:30",
            "xiaomi_streak_observed_date": "2026-12-11",
            "xiaomi_has_signed_today": False,
            "xiaomi_streak_days": 6,
        })
        self.assertEqual(
            manager.adaptive_daily_claim_decision(acct, date(2026, 12, 11)),
            (True, "PROTECT_SEVENTH_DAY_BONUS", 170),
        )

        # Next day (Dec 12) with live API unavailable: conflicting history fails safely cleanly!
        next_day_recon = sm.reconstruct_streak_from_history(acct, as_of_date=date(2026, 12, 12))
        self.assertEqual(next_day_recon["status"], "CONFLICT")
        self.assertIsNone(next_day_recon["streak_days"])
        self.assertEqual(
            manager.adaptive_daily_claim_decision(acct, date(2026, 12, 12)),
            (False, "STREAK_HISTORY_CONFLICT_HOLD", None),
        )

    def test_streak_memory_current_day_protection_and_ist_midnight_boundaries(self):
        sm = manager.streak_memory
        acct = {
            "session_health": "healthy",
            "last_session_verified_at": "2026-12-07T00:00:00+05:30",
            "session_fingerprint": "fp",
            "claim_probation": {"session_fingerprint": "fp", "successful_days": ["2026-12-01"] * 7},
        }
        sm.record_confirmed_missed_day(acct, missed_on="2026-12-06")
        # 18:29:59Z on Dec 7 == 23:59:59+05:30 IST on 2026-12-07; 18:30:01Z == 00:00:01+05:30 IST on 2026-12-08!
        sm.record_verified_daily_claim(acct, claimed_at="2026-12-07T18:29:59Z")
        sm.record_verified_daily_claim(acct, claimed_at="2026-12-07T18:30:01Z")
        self.assertIn("2026-12-07", acct["streak_memory"]["daily_records"])
        self.assertIn("2026-12-08", acct["streak_memory"]["daily_records"])
        self.assertEqual(
            acct["streak_memory"]["daily_records"]["2026-12-07"]["claimed_at"],
            "2026-12-07T23:59:59+05:30",
        )
        self.assertEqual(
            acct["streak_memory"]["daily_records"]["2026-12-08"]["claimed_at"],
            "2026-12-08T00:00:01+05:30",
        )
        self.assertEqual(sm.reconstruct_streak_from_history(acct, as_of_date="2026-12-08")["streak_days"], 2)

        # Current-day already-claimed blocks duplicate retries on Dec 8.
        self.assertEqual(
            manager.adaptive_daily_claim_decision(acct, date(2026, 12, 8)),
            (False, "XIAOMI_ALREADY_SIGNED_TODAY", None),
        )
        self.assertTrue(
            manager.should_skip_repeat_account_run(
                mode="claim", account_state=acct, today=date(2026, 12, 8), probation_complete=True
            )
        )

        # Historical streak alone NEVER proves Dec 9's claim is available without current-day verification.
        avail_dec9 = sm.current_day_claim_availability(acct, date(2026, 12, 9))
        self.assertIsNone(avail_dec9["claim_available"])
        self.assertEqual(avail_dec9["reason"], "CURRENT_DAY_VERIFICATION_REQUIRED")

    def test_streak_memory_is_independent_across_all_nine_accounts(self):
        sm = manager.streak_memory
        state = {"accounts": {str(aid): {"last_known_points": 5000} for aid in manager.ROTATION_ACCOUNT_IDS}}
        # Set up distinct streak lengths per account 1..9 without cross-account leakage.
        for account_id in manager.ROTATION_ACCOUNT_IDS:
            acct = state["accounts"][str(account_id)]
            if account_id == 9:
                # Leave account 9 incomplete (UNKNOWN).
                continue
            sm.record_confirmed_missed_day(acct, missed_on="2026-12-01")
            streak_len = (account_id % 7) + 1
            for offset in range(1, streak_len + 1):
                day_str = (date(2026, 12, 1) + timedelta(days=offset)).isoformat()
                sm.record_verified_daily_claim(acct, claimed_at=f"{day_str}T00:15:00+05:30")

        for account_id in manager.ROTATION_ACCOUNT_IDS:
            acct = state["accounts"][str(account_id)]
            if account_id == 9:
                res = sm.reconstruct_streak_from_history(acct, as_of_date="2026-12-05")
                self.assertEqual(res["status"], "UNKNOWN")
                self.assertIsNone(res["streak_days"])
            else:
                streak_len = (account_id % 7) + 1
                target_day = date(2026, 12, 1) + timedelta(days=streak_len)
                res = sm.reconstruct_streak_from_history(acct, as_of_date=target_day)
                self.assertEqual(res["status"], "KNOWN")
                self.assertEqual(res["streak_days"], streak_len)

    def test_phase1_production_run_one_account_records_missed_day_and_ignores_waits_and_timeouts(self):
        sm = manager.streak_memory
        manager.CLAIM_SCRIPT.write_text("# mocked claim entrypoint\n", encoding="utf-8")
        mock_diag_path = manager.ROOT / "diag.txt"
        acct = {
            "session_health": "healthy",
            "last_session_verified_at": "2026-12-10T00:15:00+05:30",
        }
        sm.record_confirmed_missed_day(acct, missed_on="2026-12-07")
        for d in (8, 9, 10):
            sm.record_verified_daily_claim(acct, claimed_at=f"2026-12-{d:02d}T00:15:00+05:30")
        state = {"accounts": {"2": acct}}

        # Timeouts / unavailable API / LOGIN_REQUIRED / pacing waits on Dec 11 NEVER create missed days.
        for non_reset_diag in (
            {"result": "LOGIN_REQUIRED", "before_points": None, "after_points": None},
            {"result": "LIVE_STREAK_STATUS_UNAVAILABLE_HOLD", "xiaomi_streak_source": "unavailable"},
            {
                "result": "DIAGNOSTIC_ONLY",
                "before_points": "3000",
                "after_points": "3000",
                "xiaomi_streak_source": "rewardcenter_api",
                "xiaomi_has_signed_today": "false",
                "xiaomi_streak_days": "3",
                "xiaomi_streak_observed_at": "2026-12-11T00:15:00+05:30",
            },
        ):
            with patch.object(manager, "account_configuration", return_value=("b64-secret", True)), \
                 patch.object(manager.subprocess, "run", return_value=SimpleNamespace(returncode=0)), \
                 patch.object(manager, "copy_run_artifacts", return_value=mock_diag_path), \
                 patch.object(manager, "parse_diagnostic", return_value=non_reset_diag):
                rec = manager.run_one_account(2, state, "diagnostic", timeout_seconds=60)
                self.assertNotIn("2026-12-11", state["accounts"]["2"]["streak_memory"]["daily_records"])

        # On Dec 12, fresh rewardcenter_api proves streak reset to 0 after Dec 11 elapsed unclaimed.
        diag_reset = {
            "result": "DIAGNOSTIC_ONLY",
            "before_points": "3000",
            "after_points": "3000",
            "xiaomi_streak_source": "rewardcenter_api",
            "xiaomi_has_signed_today": "false",
            "xiaomi_streak_days": "0",
            "xiaomi_streak_observed_at": "2026-12-12T00:15:00+05:30",
        }
        with patch.object(manager, "account_configuration", return_value=("b64-secret", True)), \
             patch.object(manager.subprocess, "run", return_value=SimpleNamespace(returncode=0)), \
             patch.object(manager, "copy_run_artifacts", return_value=mock_diag_path), \
             patch.object(manager, "parse_diagnostic", return_value=diag_reset):
            rec = manager.run_one_account(2, state, "diagnostic", timeout_seconds=60)
        self.assertFalse(rec["streak_memory_reconciliation"]["conflict"])
        self.assertEqual(len(rec["streak_memory_reconciliation"]["missed_days_recorded"]), 1)
        self.assertEqual(state["accounts"]["2"]["streak_memory"]["daily_records"]["2026-12-11"]["status"], "missed")
        self.assertEqual(state["accounts"]["2"]["adaptive_replan_after"], "2026-12-13")
        self.assertEqual(sm.reconstruct_streak_from_history(state["accounts"]["2"], as_of_date="2026-12-12")["streak_days"], 0)

        # Claiming Day 7 after a pre-click live conflict safely resolves the conflict and anchors Day 7 bonus.
        conflict_acct = {
            "session_health": "healthy",
            "last_session_verified_at": "2026-12-10T00:15:00+05:30",
            "last_known_points": 3000,
        }
        sm.record_confirmed_missed_day(conflict_acct, missed_on="2026-12-07")
        for d in (8, 9, 10):
            sm.record_verified_daily_claim(conflict_acct, claimed_at=f"2026-12-{d:02d}T00:15:00+05:30")
        conflict_state = {"accounts": {"2": conflict_acct}}
        claim_day7_diag = {
            "result": "DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
            "before_points": "3000",
            "after_points": "3110",
            "claim_confirmed_at": "2026-12-11T00:16:00+05:30",
            "expected_daily_fire_credit_points": "110",
            "xiaomi_streak_source": "rewardcenter_api",
            "xiaomi_has_signed_today": "false",
            "xiaomi_streak_days": "6",
            "xiaomi_streak_observed_at": "2026-12-11T00:15:00+05:30",
        }
        with patch.object(manager, "account_configuration", return_value=("b64-secret", True)), \
             patch.object(manager.subprocess, "run", return_value=SimpleNamespace(returncode=0)), \
             patch.object(manager, "copy_run_artifacts", return_value=mock_diag_path), \
             patch.object(manager, "parse_diagnostic", return_value=claim_day7_diag):
            claim_rec = manager.run_one_account(
                2,
                conflict_state,
                "claim",
                timeout_seconds=60,
                decision_reason="PROTECT_SEVENTH_DAY_BONUS",
            )
        self.assertIn("streak_memory_conflict_resolution", claim_rec)
        c_mem = conflict_state["accounts"]["2"]["streak_memory"]
        self.assertFalse(c_mem["conflict_active"])
        self.assertEqual(len(c_mem["discrepancies"]), 1)
        self.assertTrue(c_mem["daily_records"]["2026-12-11"]["weekly_bonus_verified"])
        self.assertEqual(sm.reconstruct_streak_from_history(conflict_state["accounts"]["2"], as_of_date="2026-12-12")["streak_days"], 0)

    def test_phase1_reset_boundary_event_without_invented_missed_dates(self):
        sm = manager.streak_memory
        acct = {}
        sm.record_confirmed_missed_day(acct, missed_on="2026-12-07")
        for d in (8, 9, 10):
            sm.record_verified_daily_claim(acct, claimed_at=f"2026-12-{d:02d}T00:15:00+05:30")
        # Two-day unrecorded gap (Dec 11, Dec 12) before Dec 13 live reset (streak=0, signed=False).
        recon = sm.reconcile_live_streak_observation(
            acct,
            has_signed_today=False,
            streak_days=0,
            observed_at="2026-12-13T00:15:00+05:30",
        )
        self.assertFalse(recon["conflict"])
        self.assertEqual(recon["missed_days_recorded"], [])
        self.assertEqual(len(recon["reset_boundary_events"]), 1)
        # Never invents fake missed records for Dec 11 or Dec 12.
        self.assertNotIn("2026-12-11", acct["streak_memory"]["daily_records"])
        self.assertNotIn("2026-12-12", acct["streak_memory"]["daily_records"])
        ev = acct["streak_memory"]["reset_boundary_events"][0]
        self.assertEqual(ev["observed_date"], "2026-12-13")
        self.assertEqual(ev["observed_at"], "2026-12-13T00:15:00+05:30")
        self.assertEqual(ev["last_verified_anchor"]["date"], "2026-12-10")
        self.assertEqual(ev["live_streak_days"], 0)
        self.assertFalse(ev["has_signed_today"])
        self.assertEqual(ev["evidence_source"], "rewardcenter_api")
        self.assertIsNone(ev["discrepancy"])

        # Claims on Dec 13 and Dec 14 reconstruct cleanly during API outage.
        sm.record_verified_daily_claim(acct, claimed_at="2026-12-13T00:16:00+05:30")
        self.assertEqual(sm.reconstruct_streak_from_history(acct, as_of_date="2026-12-13")["streak_days"], 1)
        sm.record_verified_daily_claim(acct, claimed_at="2026-12-14T00:16:00+05:30")
        self.assertEqual(sm.reconstruct_streak_from_history(acct, as_of_date="2026-12-14")["streak_days"], 2)

    def test_phase1_initial_api_anchors_and_offline_outage_recovery(self):
        sm = manager.streak_memory
        # Case 1: Fresh install observes streak=4 with today's claim completed.
        acct_signed = {}
        sm.reconcile_live_streak_observation(
            acct_signed,
            has_signed_today=True,
            streak_days=4,
            observed_at="2026-12-10T01:15:00+05:30",
        )
        # Does not fabricate fake timestamps/credits for Dec 7..Dec 9.
        self.assertNotIn("2026-12-09", acct_signed["streak_memory"]["daily_records"])
        self.assertEqual(len(acct_signed["streak_memory"]["api_anchors"]), 1)
        # Next day during API outage + after Day 5 claim -> reconstructs Day 5!
        pre_day5 = sm.reconstruct_streak_from_history(acct_signed, as_of_date="2026-12-11")
        self.assertEqual(pre_day5["status"], "KNOWN")
        self.assertEqual(pre_day5["streak_days"], 4)
        self.assertEqual(pre_day5["next_claim_streak_day"], 5)
        sm.record_verified_daily_claim(acct_signed, claimed_at="2026-12-11T00:15:00+05:30")
        self.assertEqual(sm.reconstruct_streak_from_history(acct_signed, as_of_date="2026-12-11")["streak_days"], 5)

        # Case 2: Fresh install observes streak=4 with today's claim still available -> anchor ends yesterday.
        acct_unsigned = {}
        sm.reconcile_live_streak_observation(
            acct_unsigned,
            has_signed_today=False,
            streak_days=4,
            observed_at="2026-12-10T00:15:00+05:30",
        )
        self.assertEqual(acct_unsigned["streak_memory"]["api_anchors"][0]["anchor_date"], "2026-12-09")
        pre = sm.reconstruct_streak_from_history(acct_unsigned, as_of_date="2026-12-10")
        self.assertEqual(pre["status"], "KNOWN")
        self.assertEqual(pre["streak_days"], 4)
        self.assertTrue(pre["current_day_verification_required"])
        # Successful Dec 10 claim (with post-click API down) advances offline reconstruction to Day 5.
        sm.record_verified_daily_claim(acct_unsigned, claimed_at="2026-12-10T00:16:00+05:30")
        self.assertEqual(sm.reconstruct_streak_from_history(acct_unsigned, as_of_date="2026-12-10")["streak_days"], 5)

        # Unexplained missing gap later returns UNKNOWN.
        self.assertEqual(sm.reconstruct_streak_from_history(acct_unsigned, as_of_date="2026-12-12")["status"], "UNKNOWN")

    def test_phase1_legacy_signed_dates_provenance_migration(self):
        sm = manager.streak_memory
        acct = {
            "session_fingerprint": "fp-live",
            "xiaomi_signed_dates": ["2026-11-20", "2026-12-01", "2026-12-02", "2026-12-03"],
            "claim_probation": {
                "session_fingerprint": "fp-live",
                "automated_claim_days": ["2026-12-01"],
            },
            "mi_points_ledger": {
                "years": {
                    "2026": {
                        "transactions": [{
                            "type": "daily_fire_credit",
                            "credited_on": "2026-12-02",
                            "credited_at": "2026-12-02T00:15:00+05:30",
                            "verified": True,
                        }]
                    }
                }
            },
            "xiaomi_streak_source": "rewardcenter_api",
            "xiaomi_has_signed_today": True,
            "xiaomi_streak_observed_at": "2026-12-03T00:15:00+05:30",
        }
        summary = sm.migrate_legacy_signed_dates(acct)
        self.assertEqual(summary["imported_verified_dates"], ["2026-12-01", "2026-12-02", "2026-12-03"])
        self.assertEqual(summary["preserved_unverified_dates"], ["2026-11-20"])
        self.assertNotIn("2026-11-20", acct["streak_memory"]["daily_records"])
        self.assertIn("2026-11-20", acct["streak_memory"]["legacy_unverified_dates"])
        # Corroborated automated probation date without timestamp preserves claimed_at=None rather than fabricating a clock.
        self.assertIsNone(acct["streak_memory"]["daily_records"]["2026-12-01"]["claimed_at"])
        self.assertEqual(acct["streak_memory"]["daily_records"]["2026-12-02"]["claimed_at"], "2026-12-02T00:15:00+05:30")

    def test_phase1_conflict_resolution_and_weekly_bonus_caller_hardening(self):
        sm = manager.streak_memory
        acct = {}
        sm.record_confirmed_missed_day(acct, missed_on="2026-12-07")
        for d in (8, 9, 10):
            sm.record_verified_daily_claim(acct, claimed_at=f"2026-12-{d:02d}T00:15:00+05:30")

        # Trigger conflict on Dec 11 (history=3 vs live=6).
        recon = sm.reconcile_live_streak_observation(
            acct, has_signed_today=False, streak_days=6, observed_at="2026-12-11T00:15:00+05:30"
        )
        self.assertTrue(recon["conflict"])
        self.assertTrue(acct["streak_memory"]["conflict_active"])

        # Stale observation cannot clear the conflict and preserves conflict_active=True.
        with self.assertRaisesRegex(ValueError, "non-current observation"):
            sm.resolve_streak_conflict_from_live_observation(
                acct,
                has_signed_today=False,
                streak_days=6,
                observed_at="2026-12-10T00:15:00+05:30",
                expected_as_of_date="2026-12-11",
            )
        self.assertTrue(acct["streak_memory"]["conflict_active"])

        # Same-day valid post-claim resolution clears conflict cleanly, preserves discrepancy, and anchors Day 7.
        res = sm.resolve_streak_conflict_from_live_observation(
            acct,
            has_signed_today=True,
            streak_days=7,
            observed_at="2026-12-11T01:15:00+05:30",
            expected_as_of_date="2026-12-11",
        )
        self.assertFalse(acct["streak_memory"]["conflict_active"])
        self.assertEqual(len(acct["streak_memory"]["discrepancies"]), 1)
        self.assertEqual(len(acct["streak_memory"]["conflict_resolutions"]), 1)
        self.assertEqual(res["discrepancy_count_preserved"], 1)
        # Future offline reconstruction on Dec 12 works cleanly again (rolled over to 0 after Day 7).
        dec12 = sm.reconstruct_streak_from_history(acct, as_of_date="2026-12-12")
        self.assertEqual(dec12["status"], "KNOWN")
        self.assertEqual(dec12["streak_days"], 0)
        self.assertTrue(dec12["cycle_completed_before_today"])

        # Harden record_verified_weekly_bonus against incomplete / mislabelled callers.
        bad_acct = {}
        sm.record_confirmed_missed_day(bad_acct, missed_on="2026-12-01")
        sm.record_verified_daily_claim(bad_acct, claimed_at="2026-12-02T00:15:00+05:30")
        sm.record_verified_daily_claim(bad_acct, claimed_at="2026-12-03T00:15:00+05:30")
        # Cannot attach 7th-day bonus when prior reconstructed streak is 1 (Day 2), even if claimed as 110.
        with self.assertRaisesRegex(ValueError, "not 6"):
            sm.record_verified_weekly_bonus(
                bad_acct,
                credited_at="2026-12-03T00:15:00+05:30",
                bonus_points=100,
                credited_points=110,
                expected_credit_points=110,
                source="daily_fire_seventh_day_claim",
            )
        # Cannot omit expected_credit_points or pass credited_points=10 on unknown prior history.
        with self.assertRaisesRegex(ValueError, "expected_credit_points == 110"):
            sm.record_verified_weekly_bonus(
                {}, credited_at="2026-12-07T00:15:00+05:30", bonus_points=100, source="daily_fire_seventh_day_claim"
            )
        with self.assertRaisesRegex(ValueError, "credited_points == 110"):
            sm.record_verified_weekly_bonus(
                {}, credited_at="2026-12-07T00:15:00+05:30", bonus_points=100, expected_credit_points=110, source="daily_fire_seventh_day_claim"
            )
        with self.assertRaisesRegex(ValueError, "api_streak_days == 7"):
            sm.record_verified_weekly_bonus(
                {}, credited_at="2026-12-07T00:15:00+05:30", bonus_points=100, source="rewardcenter_api_day_seven", api_streak_days=4
            )

    def test_phase4_and_5_workflow_safeguards_nine_account_readiness_and_no_circular_imports(self):
        repo_root = Path(__file__).resolve().parent
        prod_wf = (repo_root / ".github" / "workflows" / "multi-account-manager.yml").read_text(encoding="utf-8")
        # Concurrency group serializes runs without cancelling active executions.
        self.assertIn("group: xiaomi-daily-fire-checkin", prod_wf)
        self.assertIn("cancel-in-progress: false", prod_wf)
        # Verify 00:15, 01:15, 02:15 IST crons (18:45, 19:45, 20:45 UTC), diagnostic manual default, and persistence script.
        import re
        from datetime import datetime, timezone
        crons = re.findall(r'cron:\s*"([^"]+)"', prod_wf)
        self.assertEqual(crons, ["45 18 * * *", "45 19 * * *", "45 20 * * *"])
        expected_ist = [(0, 15), (1, 15), (2, 15)]
        for expr, exp_hm in zip(crons, expected_ist):
            minute, hour, *_ = expr.split()
            utc_dt = datetime(2026, 12, 7, int(hour), int(minute), tzinfo=timezone.utc)
            ist_dt = utc_dt.astimezone(manager.IST)
            self.assertEqual((ist_dt.hour, ist_dt.minute), exp_hm)
        self.assertIn("queue: max", prod_wf)
        self.assertIn("ref: main", prod_wf)
        self.assertIn(
            "MANAGER_NOTIFY_SUMMARY: ${{ github.event_name != 'schedule' || github.event.schedule == '45 20 * * *' }}",
            prod_wf,
        )
        self.assertIn("default: diagnostic", prod_wf)
        self.assertIn("bash scripts/persist_manager_state.sh", prod_wf)
        self.assertTrue((repo_root / "scripts" / "persist_manager_state.sh").is_file())

        # Verify all production & CLI modules import cleanly with zero circular dependencies.
        import importlib
        for module_name in (
            "claim",
            "multi_account_manager",
            "streak_memory",
            "adaptive_streak_planner",
            "mi_points_ledger",
            "save_session",
            "scripts._state_file_safety",
            "scripts.record_mi_points_redemption",
            "scripts.record_mi_points_adjustment",
            "scripts.reconcile_mi_points_ledger",
            "scripts.reconcile_mi_points_ledger_fleet",
        ):
            mod = importlib.import_module(module_name)
            self.assertIsNotNone(mod)

        # Nine equal primary accounts: when all have verified target balances and healthy sessions,
        # dynamic calendar assigns slots across all nine without fixed-month lockin and maintains
        # post-5,000 daily claims.
        self.set_empty_account_env()
        today = date(2026, 12, 7)
        state = {"accounts": {}}
        for account_id in manager.ROTATION_ACCOUNT_IDS:
            os.environ[f"MI_STORAGE_STATE_ACCOUNT{account_id}_B64"] = f"SESSION_{account_id}"
            os.environ[f"ENABLE_DAILY_CLAIM_ACCOUNT{account_id}"] = "true"
            self.mark_calendar_ready(state, account_id, 5000, observed_on=today.isoformat())
            self.assertEqual(
                manager.adaptive_daily_claim_decision(state["accounts"][str(account_id)], today),
                (True, "MAINTAIN_DAILY_FIRE_STREAK_AT_OR_ABOVE_TARGET", 170),
            )
        plan = manager.update_dynamic_monthly_calendar(state, today, 5000, 170)
        self.assertEqual(plan["rotation_size"], 9)
        self.assertEqual(len(state["account_schedule"]), 9)
        self.assertEqual(
            set(int(k) for k in state["account_schedule"].keys()),
            set(manager.ROTATION_ACCOUNT_IDS),
        )
        # Validate theoretical_forecast strictly carries non-certified theoretical label.
        for row in state["annual_calendar"][:9]:
            self.assertTrue(row["theoretical_forecast"]["is_theoretical_only"])
            self.assertEqual(row["theoretical_forecast"]["ideal_rate_points_per_week"], 170.0)

    def test_claim_without_post_click_api_uses_verified_claim_source_and_preserves_day6_to_day7(self):
        sm = manager.streak_memory
        manager.CLAIM_SCRIPT.write_text("# mocked claim entrypoint\n", encoding="utf-8")
        mock_diag_path = manager.ROOT / "diag.txt"
        acct = {
            "session_health": "healthy",
            "last_session_verified_at": "2026-12-05T00:15:00+05:30",
            "last_known_points": 3000,
        }
        state = {"accounts": {"2": acct}}

        # Day 6 claim: pre-click API says streak=5, hasSignedToday=False; post-click API refresh unavailable!
        day6_diag = {
            "result": "DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
            "before_points": "3000",
            "after_points": "3010",
            "claim_confirmed_at": "2026-12-06T00:15:12+05:30",
            "expected_daily_fire_credit_points": "10",
            "xiaomi_streak_source": "rewardcenter_api",
            "xiaomi_streak_observation_stage": "pre_click_api",
            "xiaomi_has_signed_today": "false",
            "xiaomi_streak_days": "5",
            "xiaomi_streak_observed_at": "2026-12-06T00:15:00+05:30",
        }
        with patch.object(manager, "account_configuration", return_value=("b64-secret", True)), \
             patch.object(manager.subprocess, "run", return_value=SimpleNamespace(returncode=0)), \
             patch.object(manager, "copy_run_artifacts", return_value=mock_diag_path), \
             patch.object(manager, "parse_diagnostic", return_value=day6_diag):
            manager.run_one_account(
                2,
                state,
                "claim",
                timeout_seconds=60,
                decision_reason="SIXTH_DAY_CLAIM_COMMIT_TO_SEVENTH_DAY",
            )

        acct_after_day6 = state["accounts"]["2"]
        # Provenance must NOT claim fresh post-click rewardcenter_api or retain stale streak=5!
        self.assertEqual(acct_after_day6["xiaomi_streak_source"], "verified_claim_result")
        self.assertTrue(acct_after_day6["xiaomi_has_signed_today"])
        self.assertEqual(acct_after_day6["xiaomi_streak_observed_date"], "2026-12-06")
        self.assertEqual(acct_after_day6["xiaomi_streak_observed_at"], "2026-12-06T00:15:12+05:30")
        self.assertEqual(acct_after_day6["last_claim_confirmed_at"], "2026-12-06T00:15:12+05:30")
        self.assertIsNone(acct_after_day6.get("xiaomi_streak_days"))
        self.assertEqual(acct_after_day6["xiaomi_pre_click_api_observation"]["streak_days"], 5)
        self.assertFalse(acct_after_day6["xiaomi_pre_click_api_observation"]["has_signed_today"])
        self.assertEqual(acct_after_day6["xiaomi_seventh_day_commitment_date"], "2026-12-07")

        # Reconstructed streak on Dec 6 equals Day 6; account must not be clicked again on Dec 6.
        day6 = date(2026, 12, 6)
        day6_recon = sm.reconstruct_streak_from_history(acct_after_day6, as_of_date=day6)
        self.assertEqual(day6_recon["status"], "KNOWN")
        self.assertEqual(day6_recon["streak_days"], 6)
        self.assertEqual(
            manager.adaptive_daily_claim_decision(acct_after_day6, day6),
            (False, "XIAOMI_ALREADY_SIGNED_TODAY", None),
        )
        self.assertTrue(
            manager.should_skip_repeat_account_run(
                mode="claim",
                account_state=acct_after_day6,
                today=day6,
                probation_complete=True,
            )
        )

        # On Dec 7: seventh-day override and bonus handling stay accurate.
        day7 = date(2026, 12, 7)
        day7_pre = sm.reconstruct_streak_from_history(acct_after_day6, as_of_date=day7)
        self.assertEqual(day7_pre["status"], "KNOWN")
        self.assertEqual(day7_pre["streak_days"], 6)
        self.assertEqual(day7_pre["next_claim_streak_day"], 7)
        self.assertTrue(manager.should_force_seventh_day_claim(acct_after_day6, day7))
        self.assertEqual(
            manager.adaptive_daily_claim_decision(acct_after_day6, day7),
            (True, "PROTECT_SEVENTH_DAY_BONUS", 170),
        )

        # Complete Day 7 (+110 with post-click API unavailable -> verified_claim_result + bonus verified).
        day7_diag = {
            "result": "DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
            "before_points": "3010",
            "after_points": "3120",
            "claim_confirmed_at": "2026-12-07T00:15:10+05:30",
            "expected_daily_fire_credit_points": "110",
            "xiaomi_streak_source": "rewardcenter_api",
            "xiaomi_streak_observation_stage": "pre_click_api",
            "xiaomi_has_signed_today": "false",
            "xiaomi_streak_days": "6",
            "xiaomi_streak_observed_at": "2026-12-07T00:15:00+05:30",
        }
        with patch.object(manager, "account_configuration", return_value=("b64-secret", True)), \
             patch.object(manager.subprocess, "run", return_value=SimpleNamespace(returncode=0)), \
             patch.object(manager, "copy_run_artifacts", return_value=mock_diag_path), \
             patch.object(manager, "parse_diagnostic", return_value=day7_diag):
            manager.run_one_account(
                2,
                state,
                "claim",
                timeout_seconds=60,
                decision_reason="PROTECT_SEVENTH_DAY_BONUS",
            )
        self.assertEqual(acct_after_day6["xiaomi_streak_source"], "verified_claim_result")
        self.assertIsNone(acct_after_day6.get("xiaomi_streak_days"))
        self.assertTrue(acct_after_day6["streak_memory"]["daily_records"]["2026-12-07"]["weekly_bonus_verified"])
        self.assertEqual(sm.reconstruct_streak_from_history(acct_after_day6, as_of_date=date(2026, 12, 8))["streak_days"], 0)

    def test_claim_with_post_click_api_refresh_preserves_authoritative_api_provenance(self):
        manager.CLAIM_SCRIPT.write_text("# mocked claim entrypoint\n", encoding="utf-8")
        mock_diag_path = manager.ROOT / "diag.txt"
        acct = {
            "session_health": "healthy",
            "last_session_verified_at": "2026-12-05T00:15:00+05:30",
            "last_known_points": 3000,
        }
        state = {"accounts": {"2": acct}}
        post_click_diag = {
            "result": "DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
            "before_points": "3000",
            "after_points": "3010",
            "claim_confirmed_at": "2026-12-06T00:15:10+05:30",
            "expected_daily_fire_credit_points": "10",
            "xiaomi_streak_source": "rewardcenter_api",
            "xiaomi_streak_observation_stage": "post_click_api",
            "xiaomi_has_signed_today": "true",
            "xiaomi_streak_days": "6",
            "xiaomi_streak_observed_at": "2026-12-06T00:15:15+05:30",
        }
        with patch.object(manager, "account_configuration", return_value=("b64-secret", True)), \
             patch.object(manager.subprocess, "run", return_value=SimpleNamespace(returncode=0)), \
             patch.object(manager, "copy_run_artifacts", return_value=mock_diag_path), \
             patch.object(manager, "parse_diagnostic", return_value=post_click_diag):
            manager.run_one_account(2, state, "claim", timeout_seconds=60)

        saved = state["accounts"]["2"]
        self.assertEqual(saved["xiaomi_streak_source"], "rewardcenter_api")
        self.assertTrue(saved["xiaomi_has_signed_today"])
        self.assertEqual(saved["xiaomi_streak_days"], 6)
        self.assertEqual(saved["xiaomi_streak_observed_at"], "2026-12-06T00:15:15+05:30")
        self.assertEqual(saved["last_claim_confirmed_at"], "2026-12-06T00:15:10+05:30")
        self.assertEqual(saved["xiaomi_post_click_api_observation"]["streak_days"], 6)


class TelegramOperationsReportTests(unittest.TestCase):
    @staticmethod
    def _make_ledger(
        start_date: date,
        events: list[tuple[date, int, int, str]] | None = None,
        adjustments: list[dict[str, object]] | None = None,
    ) -> dict[str, object]:
        acct: dict[str, object] = {}
        manager.mi_points_ledger.ensure_account_ledger(acct, start_date)
        ledger = acct[manager.mi_points_ledger.LEDGER_KEY]
        ledger["tracking_started_on"] = start_date.isoformat()
        for ev_date, before_pts, delta_pts, result_name in events or []:
            manager.mi_points_ledger.record_verified_daily_fire_credit(
                acct,
                credited_on=ev_date,
                before_points=before_pts,
                after_points=before_pts + delta_pts,
                result_name=result_name,
                expected_credit_points=delta_pts,
            )
        if adjustments:
            ledger["balance_adjustments"].extend(adjustments)
        return acct[manager.mi_points_ledger.LEDGER_KEY]

    @staticmethod
    def _make_pacing(
        start_date: date,
        end_date: date,
        tier: int,
        planned_claim_dates: list[str],
        extra_segments: list[dict[str, object]] | None = None,
    ) -> dict[str, object]:
        segments = [
            {
                "start_date": start_date.isoformat(),
                "end_date": end_date.isoformat(),
                "period_days": (end_date - start_date).days + 1,
                "tier": tier,
                "planned_claim_dates": planned_claim_dates,
                "status": "PLANNED",
            }
        ]
        if extra_segments:
            segments.extend(extra_segments)
        return {
            "planner_version": 2,
            "calendar": {
                "planner_version": 2,
                "start_date": start_date.isoformat(),
                "deadline": segments[-1]["end_date"],
                "segments": segments,
                "claim_dates": [d for seg in segments for d in seg["planned_claim_dates"]],
            },
        }

    def test_successful_claim_and_already_claimed_formats_with_verified_pace(self):
        today = date(2026, 12, 7)
        yesterday = today - timedelta(days=1)
        seg_start = date(2026, 12, 5)
        seg_end = date(2026, 12, 11)

        # KIRTAN (A2): Bot-confirmed claim today (+10) + earlier verified purchase adjustment (+20) = 30 MP this week.
        a2_ledger = self._make_ledger(
            seg_start,
            events=[(today, 330, 10, "DAILY_CLAIM_VERIFIED_POINTS_INCREASED")],
        )
        a2_wrap = {"mi_points_ledger": a2_ledger}
        manager.mi_points_ledger.record_verified_credit_adjustment(
            a2_wrap,
            observed_on=date(2026, 12, 6),
            delta_points=20,
            attribution="purchase_credit",
            source="Xiaomi Store order verified credit",
            reference_id="purch-20",
        )
        # PANAK (A1): Already claimed before bot attempted it.
        a1_ledger = self._make_ledger(
            seg_start,
            events=[
                (date(2026, 12, 5), 310, 10, "DAILY_CLAIM_VERIFIED_POINTS_INCREASED"),
                (date(2026, 12, 6), 320, 10, "DAILY_CLAIM_VERIFIED_POINTS_INCREASED"),
                (today, 330, 10, "DAILY_CLAIM_UI_CONFIRMED"),
            ],
        )
        state = {
            "accounts": {
                "2": {
                    "last_known_points": 340,
                    "session_health": "healthy",
                    "points_history": [
                        {"date": yesterday.isoformat(), "points": 330},
                        {"date": today.isoformat(), "points": 340},
                    ],
                    "xiaomi_signed_dates": [today.isoformat()],
                    "claim_probation": {"automated_claim_days": [today.isoformat()]},
                    "adaptive_pacing": self._make_pacing(
                        seg_start,
                        seg_end,
                        170,
                        [(seg_start + timedelta(days=i)).isoformat() for i in range(7)],
                    ),
                    "mi_points_ledger": a2_wrap["mi_points_ledger"],
                },
                "1": {
                    "last_known_points": 340,
                    "session_health": "healthy",
                    "xiaomi_signed_dates": [today.isoformat()],
                    "claim_probation": {"automated_claim_days": []},
                    "adaptive_pacing": self._make_pacing(
                        seg_start,
                        seg_end,
                        170,
                        [(seg_start + timedelta(days=i)).isoformat() for i in range(7)],
                    ),
                    "mi_points_ledger": a1_ledger,
                },
            }
        }
        results = [
            {
                "account_id": 2,
                "configured": True,
                "enabled": True,
                "result": "DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
                "before_points": 330,
                "after_points": 340,
            },
            {
                "account_id": 1,
                "configured": True,
                "enabled": True,
                "result": "ALREADY_CLAIMED_NO_ACTION",
                "before_points": 340,
                "after_points": 340,
            },
        ]
        msg = manager.format_manager_telegram_summary(results, state, {}, today, "claim", 5000, {}, 0)
        self.assertIn("Bot-confirmed claims today: 1", msg)
        self.assertIn("Final verification: 1 already claimed", msg)
        self.assertIn("• KIRTAN (A2)  330 → 340 (+10 TODAY · CLAIMED) ✅", msg)
        self.assertIn("• PANAK (A1)  340 MP (ALREADY CLAIMED) ✅", msg)
        self.assertEqual(msg.count("  Week: 170 / 30 MP"), 2)

    def test_paused_account_and_safety_hold_separate_review_and_resume_dates(self):
        today = date(2026, 12, 7)
        seg_start = date(2026, 12, 7)
        seg_end = date(2026, 12, 13)

        # PANAK (A1): Paused under tier 10, next claim 9 December 2026.
        a1_ledger = self._make_ledger(seg_start)
        # KIRTAN (A2): On balance reconciliation hold with 20 verified weekly MP out of 60 MP tier.
        a2_start = date(2026, 12, 1)
        a2_end = date(2026, 12, 7)
        a2_ledger = self._make_ledger(
            a2_start,
            events=[
                (date(2026, 12, 1), 310, 10, "DAILY_CLAIM_VERIFIED_POINTS_INCREASED"),
                (date(2026, 12, 3), 320, 10, "DAILY_CLAIM_VERIFIED_POINTS_INCREASED"),
            ],
        )
        # MAYUR (A3): Claimed today despite tier 10 calendar saying wait -> NOT inferred as PAUSED.
        a3_ledger = self._make_ledger(
            seg_start,
            events=[(today, 210, 10, "DAILY_CLAIM_VERIFIED_POINTS_INCREASED")],
        )
        state = {
            "accounts": {
                "2": {
                    "last_known_points": 330,
                    "session_health": "healthy",
                    "adaptive_pacing": self._make_pacing(
                        a2_start,
                        a2_end,
                        60,
                        ["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-05", "2026-12-06", "2026-12-07"],
                    ),
                    "mi_points_ledger": a2_ledger,
                },
                "1": {
                    "last_known_points": 220,
                    "session_health": "healthy",
                    "adaptive_pacing": self._make_pacing(
                        seg_start,
                        seg_end,
                        10,
                        ["2026-12-09"],
                    ),
                    "mi_points_ledger": a1_ledger,
                },
                "3": {
                    "last_known_points": 220,
                    "session_health": "healthy",
                    "xiaomi_signed_dates": [today.isoformat()],
                    "claim_probation": {"automated_claim_days": []},
                    "adaptive_pacing": self._make_pacing(
                        seg_start,
                        seg_end,
                        10,
                        ["2026-12-13"],
                    ),
                    "mi_points_ledger": a3_ledger,
                },
                # DEV (A4): Temporary safety hold where expected_resume_date equals review_date -> still Pending clearance!
                "4": {
                    "last_known_points": 400,
                    "session_health": "degraded",
                    "manual_reauth_required": True,
                    "next_review_date": "2026-12-08",
                    "expected_resume_date": "2026-12-08",
                    "adaptive_pacing": self._make_pacing(seg_start, seg_end, 30, ["2026-12-08", "2026-12-10", "2026-12-13"]),
                    "mi_points_ledger": self._make_ledger(seg_start),
                },
                # MAHENDRA (A5): Already satisfied tier 20 this week -> next claim jumps to next segment 15 December 2026.
                "5": {
                    "last_known_points": 500,
                    "session_health": "healthy",
                    "xiaomi_signed_dates": ["2026-12-07"],  # Only 1 needed? Give 1 planned date in seg_start..seg_end? Wait: use 2026-12-06 + streak_memory not today!
                    "adaptive_pacing": self._make_pacing(
                        date(2026, 12, 1),
                        date(2026, 12, 7),
                        20,
                        ["2026-12-03", "2026-12-07"],
                        extra_segments=[{
                            "start_date": "2026-12-08",
                            "end_date": "2026-12-14",
                            "period_days": 7,
                            "tier": 40,
                            "planned_claim_dates": ["2026-12-08", "2026-12-10", "2026-12-12", "2026-12-14"],
                            "status": "PLANNED",
                        }],
                    ),
                    "mi_points_ledger": self._make_ledger(date(2026, 12, 1)),
                },
                # HIRAL (A6): Missing ledger -> Unknown; diagnostic check with no yesterday balance -> daily change unavailable.
                "6": {
                    "last_known_points": 150,
                    "session_health": "healthy",
                    "adaptive_pacing": self._make_pacing(seg_start, seg_end, 50, ["2026-12-07", "2026-12-08", "2026-12-10", "2026-12-11", "2026-12-13"]),
                },
            }
        }
        # Clean A5 signed_dates so A5 didn't sign today but satisfied 2 claims in Dec 1..7 -> 2026-12-01, 2026-12-04:
        state["accounts"]["5"]["xiaomi_signed_dates"] = ["2026-12-01", "2026-12-04"]
        results = [
            {"account_id": 2, "configured": True, "enabled": True, "result": "BALANCE_SNAPSHOT_MISMATCH_REQUIRES_RECONCILIATION"},
            {"account_id": 1, "configured": True, "enabled": True, "result": "SKIPPED_PACING_WAIT"},
            {"account_id": 3, "configured": True, "enabled": True, "result": "ALREADY_CLAIMED_NO_ACTION"},
            {"account_id": 4, "configured": True, "enabled": True, "result": "LOGIN_REQUIRED"},
            {"account_id": 5, "configured": True, "enabled": True, "result": "DIAGNOSTIC_ONLY"},
            {"account_id": 6, "configured": True, "enabled": True, "result": "DIAGNOSTIC_ONLY"},
        ]
        msg = manager.format_manager_telegram_summary(results, state, {}, today, "claim", 5000, {}, 0)

        # KIRTAN safety hold matches exact lines:
        self.assertIn(
            "\n".join([
                "• KIRTAN (A2)  330 MP · ON HOLD ⚠️",
                "  Week: 60 / 20 MP",
                "  Reason: Balance reconciliation",
                "  Next review: 8 December 2026",
                "  Resume: Pending clearance",
            ]),
            msg,
        )
        # PANAK paused matches exact lines:
        self.assertIn(
            "\n".join([
                "• PANAK (A1)  220 MP · PAUSED ⏸️",
                "  Week: 10 / 0 MP",
                "  Reason: Weekly pacing wait (tier 10)",
                "  Next claim: 9 December 2026",
            ]),
            msg,
        )
        # MAYUR claimed today despite tier 10 schedule -> NOT paused:
        self.assertIn("• MAYUR (A3)  220 MP (ALREADY CLAIMED) ✅", msg)
        # DEV login hold never promotes review_date to resume_date:
        self.assertIn("• DEV (A4)  400 MP · ON HOLD ⚠️", msg)
        self.assertIn("  Reason: Session login required", msg)
        self.assertIn("  Resume: Pending clearance", msg)
        # MAHENDRA satisfied current segment -> pauses and points to next segment claim 8 December 2026:
        self.assertIn("• MAHENDRA (A5)  500 MP · PAUSED ⏸️", msg)
        self.assertIn("  Next claim: 8 December 2026", msg)
        # HIRAL diagnostic on scheduled claim day preserves daily change unavailable & Unknown missing ledger:
        self.assertIn("• HIRAL (A6)  balance: 150 MP  (daily change unavailable)", msg)
        self.assertIn("  Week: 50 / Unknown MP", msg)
        # VIMAL / VIKAS / DHAVAL missing pace & ledger show Unknown, and all 9 appear once in exact order:
        order_positions = [
            msg.index(f"• {manager.account_display_name(aid)} (A{aid})")
            for aid in manager.ROTATION_ACCOUNT_IDS
        ]
        self.assertEqual(order_positions, sorted(order_positions))
        for aid in manager.ROTATION_ACCOUNT_IDS:
            self.assertEqual(msg.count(f"• {manager.account_display_name(aid)} (A{aid})"), 1)
        # Fleet summary & warnings remain intact:
        self.assertIn("🔥 XIAOMI DAILY OPERATIONS", msg)
        self.assertIn("Accounts checked this run: 6/9", msg)
        self.assertIn("Healthy sessions: 5/9", msg)
        self.assertIn("Not attempted / monitoring: 3", msg)
        self.assertIn("Accounts needing attention: 2 — details sent separately", msg)

    def test_weekly_earned_boundaries_streak_reset_and_rejects_unverified_movements(self):
        today = date(2026, 12, 10)
        prev_week_day = date(2026, 12, 6)
        seg_start = date(2026, 12, 7)
        seg_end = date(2026, 12, 13)

        # Previous-week credit (+110 on Dec 6) + wallet jump (+50 in points_history) must NEVER leak into this week!
        acct = {
            "last_known_points": 570,
            "points_history": [
                {"date": "2026-12-09", "points": 520},
                {"date": "2026-12-10", "points": 570},
            ],
            "adaptive_pacing": self._make_pacing(seg_start, seg_end, 40, ["2026-12-07", "2026-12-09", "2026-12-11", "2026-12-13"]),
            "mi_points_ledger": self._make_ledger(
                date(2026, 12, 1),
                events=[
                    (prev_week_day, 400, 110, "DAILY_CLAIM_VERIFIED_POINTS_INCREASED"),
                    (date(2026, 12, 7), 510, 10, "DAILY_CLAIM_VERIFIED_POINTS_INCREASED"),
                ],
            ),
        }
        pace_clean = manager.account_weekly_pace_summary(acct, today)
        self.assertEqual(pace_clean["planned_weekly_points"], 40)
        self.assertEqual(pace_clean["verified_weekly_earned"], 10)
        self.assertEqual(pace_clean["week_text"], "40 / 10 MP")

        # Missing pace/calendar yields Unknown without inventing zero; missing schedule next claim -> Pending schedule.
        no_pace_acct = {"last_known_points": 300, "mi_points_ledger": acct["mi_points_ledger"]}
        self.assertEqual(manager.account_weekly_pace_summary(no_pace_acct, today)["week_text"], "Unknown")
        self.assertIsNone(manager.adaptive_next_claim_date(no_pace_acct, today))

        # Mid-week tracking_started_on > seg_start yields Unknown.
        acct_mid_start = {
            "adaptive_pacing": self._make_pacing(seg_start, seg_end, 30, ["2026-12-08", "2026-12-10", "2026-12-13"]),
            "mi_points_ledger": self._make_ledger(date(2026, 12, 8)),
        }
        self.assertEqual(manager.account_weekly_pace_summary(acct_mid_start, today)["week_text"], "30 / Unknown MP")

        # Unverified / unattributed positive adjustment inside current week -> Unknown, never counted!
        manager.mi_points_ledger.record_unattributed_balance_change(
            acct, observed_on=today, delta_points=50, reason="Unexplained wallet jump"
        )
        pace_unver = manager.account_weekly_pace_summary(acct, today)
        self.assertIsNone(pace_unver["verified_weekly_earned"])
        self.assertEqual(pace_unver["week_text"], "40 / Unknown MP")

        # Check all seven supported tiers render cleanly on clean ledgers and unavailable comparison preserves label.
        for tier in (10, 20, 30, 40, 50, 60, 170):
            with self.subTest(tier=tier):
                t_acct = {
                    "last_known_points": 110,
                    "adaptive_pacing": self._make_pacing(seg_start, seg_end, tier, [today.isoformat()]),
                    "mi_points_ledger": self._make_ledger(seg_start),
                }
                self.assertEqual(manager.account_weekly_pace_summary(t_acct, today)["week_text"], f"{tier} / 0 MP")

        # Unavailable daily balance comparison on a bot-confirmed claim still preserves "daily change unavailable".
        claim_no_hist = manager.format_manager_telegram_summary(
            [{"account_id": 2, "configured": True, "enabled": True, "result": "DAILY_CLAIM_UI_CONFIRMED", "after_points": 340}],
            {"accounts": {"2": {"last_known_points": 340, "session_health": "healthy", "adaptive_pacing": acct["adaptive_pacing"], "mi_points_ledger": self._make_ledger(seg_start)}}},
            {},
            today,
            "claim",
            5000,
            {},
            0,
        )
        self.assertIn("• KIRTAN (A2)  340 MP (TODAY · CLAIMED · daily change unavailable) ✅", claim_no_hist)


class RecurringRateSeparationAndMaintenanceTests(unittest.TestCase):
    def _record_daily_fire_series(self, acct: dict[str, object], start: date, days: int, daily_pts: int = 10) -> int:
        bal = int(acct.get("last_known_points") or 0)
        manager.mi_points_ledger.ensure_account_ledger(acct, start)
        acct[manager.mi_points_ledger.LEDGER_KEY]["tracking_started_on"] = start.isoformat()
        for d in range(days + 1):
            cur_day = start + timedelta(days=d)
            manager.mi_points_ledger.record_verified_daily_fire_credit(
                acct,
                credited_on=cur_day,
                before_points=bal,
                after_points=bal + daily_pts,
                result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
                expected_credit_points=daily_pts,
            )
            bal += daily_pts
        acct["last_known_points"] = bal
        return bal

    def test_rate_separation_across_daily_fire_one_off_bonuses_unknown_negative_and_stale(self):
        today = date(2027, 2, 1)
        start = date(2027, 1, 1)  # 31 elapsed days

        # 1. Ordinary verified +10 Daily Fire credits -> sustainable 70.0/wk
        acct = {"last_known_points": 100}
        self._record_daily_fire_series(acct, start, 31, 10)
        self.assertEqual(manager.estimate_account_weekly_rate(acct, today), 70.0)

        # 2-4. Verified +37, +110, and +227 one-off bonuses inflate wallet & weekly earned, NOT recurring pace!
        for bonus_pts, ref in ((37, "b-37"), (110, "b-110"), (227, "b-227")):
            manager.mi_points_ledger.record_verified_credit_adjustment(
                acct,
                observed_on=date(2027, 1, 15),
                delta_points=bonus_pts,
                attribution="purchase_credit",
                source=f"One-off bonus {bonus_pts}",
                reference_id=ref,
            )
            acct["last_known_points"] = int(acct["last_known_points"]) + bonus_pts
        # Polluted points_history reflecting 100 -> 794 (includes 37+110+227 = +374 bonus!) must NOT leak into rate:
        acct["points_history"] = [
            {"date": start.isoformat(), "points": 100},
            {"date": today.isoformat(), "points": int(acct["last_known_points"])},
        ]
        self.assertEqual(manager.estimate_account_weekly_rate(acct, today), 70.0)

        # 5. points_history fallback WITH only a +227 one-off bonus (no recurring Daily Fire events) -> None!
        bonus_only_acct = {
            "last_known_points": 327,
            "points_history": [
                {"date": start.isoformat(), "points": 100},
                {"date": today.isoformat(), "points": 327},
            ],
        }
        manager.mi_points_ledger.record_verified_credit_adjustment(
            bonus_only_acct,
            observed_on=date(2027, 1, 15),
            delta_points=227,
            attribution="promotional_credit",
            source="One-off promo 227",
            reference_id="promo-227",
        )
        self.assertIsNone(manager.estimate_account_weekly_rate(bonus_only_acct, today))

        # 6. Unknown positive adjustment (Nov 29 110 -> Dec 7 390 over 8 days, or 28d unknown +227) -> None!
        short_spike = {
            "last_known_points": 390,
            "points_history": [
                {"date": "2026-11-29", "points": 110},
                {"date": "2026-12-07", "points": 390},
            ],
        }
        self.assertIsNone(manager.estimate_account_weekly_rate(short_spike, date(2026, 12, 7)))
        unknown_acct = {
            "last_known_points": 327,
            "points_history": [
                {"date": start.isoformat(), "points": 100},
                {"date": today.isoformat(), "points": 327},
            ],
        }
        manager.mi_points_ledger.record_unattributed_balance_change(
            unknown_acct, observed_on=date(2027, 1, 20), delta_points=227, reason="Unexplained credit"
        )
        self.assertIsNone(manager.estimate_account_weekly_rate(unknown_acct, today))

        # 7. Negative wallet adjustment -> None
        neg_acct = {
            "last_known_points": 50,
            "points_history": [
                {"date": start.isoformat(), "points": 300},
                {"date": today.isoformat(), "points": 50},
            ],
        }
        self.assertIsNone(manager.estimate_account_weekly_rate(neg_acct, today))

        # 8. Duplicate transaction record in ledger -> fail closed (None)
        dup_acct = {"last_known_points": 100}
        self._record_daily_fire_series(dup_acct, start, 31, 10)
        dup_ev = dict(dup_acct["mi_points_ledger"]["events"][0])
        dup_acct["mi_points_ledger"]["events"].append(dup_ev)
        self.assertIsNone(manager.mi_points_ledger.verified_earning_rate_from_ledger(dup_acct, today=today))
        self.assertIsNone(manager.estimate_account_weekly_rate(dup_acct, today))

        # 9. Irregular observation intervals (sparse 2 events 28 days apart) -> exact sparse recurring pace (2.5/wk)
        sparse_acct: dict[str, object] = {}
        manager.mi_points_ledger.ensure_account_ledger(sparse_acct, start)
        sparse_acct["mi_points_ledger"]["tracking_started_on"] = start.isoformat()
        manager.mi_points_ledger.record_verified_daily_fire_credit(
            sparse_acct, credited_on=start, before_points=100, after_points=110,
            result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED", expected_credit_points=10,
        )
        manager.mi_points_ledger.record_verified_daily_fire_credit(
            sparse_acct, credited_on=start + timedelta(days=28), before_points=110, after_points=120,
            result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED", expected_credit_points=10,
        )
        self.assertEqual(manager.estimate_account_weekly_rate(sparse_acct, today), 2.5)

        # 10. Stale balance history (> 35 days old) & missing ledger entries -> None
        stale_acct = {
            "points_history": [
                {"date": "2026-11-01", "points": 100},
                {"date": "2026-12-01", "points": 500},
            ]
        }
        self.assertIsNone(manager.estimate_account_weekly_rate(stale_acct, date(2027, 2, 1)))
        untracked_spike = {
            "last_known_points": 500,
            "points_history": [
                {"date": start.isoformat(), "points": 100},
                {"date": today.isoformat(), "points": 500},
            ],
            "mi_points_ledger": {
                "schema_version": 1,
                "tracking_started_on": start.isoformat(),
                "events": [],
                "balance_adjustments": [],
                "calendar_years": {"2027": {"baseline_verified": False, "reconciliation_required": True, "reconciliation_reasons": []}},
                "point_lots_reconciled": False,
            },
        }
        self.assertIsNone(manager.estimate_account_weekly_rate(untracked_spike, today))

    def test_telegram_weekly_maintenance_at_and_above_5000_vs_4999_and_payload_limits(self):
        today = date(2026, 12, 7)
        seg_start = date(2026, 12, 7)
        seg_end = date(2026, 12, 13)

        def build_acct(bal: int) -> dict[str, object]:
            acct: dict[str, object] = {
                "last_known_points": bal,
                "session_health": "healthy",
                "adaptive_pacing": TelegramOperationsReportTests._make_pacing(seg_start, seg_end, 10, ["2026-12-13"]),
                "mi_points_ledger": TelegramOperationsReportTests._make_ledger(
                    seg_start,
                    events=[(today, bal - 10, 10, "DAILY_CLAIM_VERIFIED_POINTS_INCREASED")] if bal <= 5000 else [],
                ),
            }
            return acct

        # 4,999 uses accumulation tier 10; 5,000, 5,001, and 5,500 report Maintenance (170 streak) and keep claims enabled!
        p4999 = manager.account_weekly_pace_summary(build_acct(4999), today, target_points=5000)
        self.assertEqual(p4999["mode"], "accumulation")
        self.assertEqual(p4999["week_text"], "10 / 10 MP")

        for bal, exp_earned in ((5000, "10"), (5001, "0"), (5500, "0")):
            with self.subTest(balance=bal):
                acct = build_acct(bal)
                should_claim, reason, tier = manager.adaptive_daily_claim_decision(acct, today)
                self.assertTrue(should_claim)
                self.assertEqual(reason, "MAINTAIN_DAILY_FIRE_STREAK_AT_OR_ABOVE_TARGET")
                self.assertEqual(tier, 170)
                pace = manager.account_weekly_pace_summary(acct, today, target_points=5000)
                self.assertEqual(pace["mode"], "maintenance")
                self.assertEqual(pace["planned_weekly_points"], 170)
                self.assertEqual(pace["week_text"], f"Maintenance (170 streak) / {exp_earned} MP")

        # Worst-case 9-account ON HOLD + special chars stays clean, sanitized, and safely below Telegram 3,900 limit.
        state_worst = {
            "accounts": {},
            "cycle_reservations": {
                "acct:1:cycle:0": {
                    "cycle_id": "acct:1:cycle:0",
                    "cycle_number": 0,
                    "account_id": 1,
                    "month": "2026-12",
                    "redeemed": False,
                    "certified": True,
                }
            },
            "first_to_5000_forecast": {
                "accounts_ranked": [
                    {"account_id": 2, "plan_status": "PROVISIONAL", "earliest_viable_window_month": "2027-02\nINJECT"}
                ]
            },
            "latest_reasoning_cycle": {
                "fleet_plan_comparison": {"fleet_plan_rationale": "Exact cycle DP evaluated 12 reachable state(s)."}
            },
        }
        results_worst = []
        for aid in manager.ROTATION_ACCOUNT_IDS:
            state_worst["accounts"][str(aid)] = {
                "last_known_points": 5200 if aid == 1 else 4999,
                "session_health": "healthy",
                "adaptive_pacing": TelegramOperationsReportTests._make_pacing(seg_start, seg_end, 60, [today.isoformat()]),
                "mi_points_ledger": TelegramOperationsReportTests._make_ledger(seg_start),
            }
            results_worst.append({
                "account_id": aid,
                "configured": True,
                "enabled": True,
                "result": "BALANCE_SNAPSHOT_MISMATCH_REQUIRES_RECONCILIATION",
            })
        msg = manager.format_manager_telegram_summary(results_worst, state_worst, {}, today, "claim", 5000, {}, 0)
        self.assertLess(len(msg), 3900)
        self.assertIn("Maintenance (170 streak) / 0 MP", msg)
        self.assertIn("Reserved 2026-12; needs verified redemption for next cycle", msg)
        self.assertIn("Provisional (~2027-02 INJECT; not certified)", msg)
        self.assertNotIn("2027-02\nINJECT", msg)
        self.assertNotIn("UNVERIFIED", msg)


if __name__ == "__main__":
    unittest.main(verbosity=2)
