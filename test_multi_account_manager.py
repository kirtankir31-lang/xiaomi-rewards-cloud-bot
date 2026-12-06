import hashlib
import os
import subprocess
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

import multi_account_manager as manager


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

    def mark_calendar_ready(self, state, account_id, current_points, start_on="2026-10-30"):
        account = state.setdefault("accounts", {}).setdefault(str(account_id), {})
        account["session_fingerprint"] = f"SESSION_{account_id}_FINGERPRINT"
        start = date.fromisoformat(start_on)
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
    def test_workflow_defaults_enable_all_nine_accounts_including_hiral(self):
        workflow_path = Path(__file__).parent / ".github" / "workflows" / "multi-account-manager.yml"
        workflow = workflow_path.read_text(encoding="utf-8")
        for account_id in (3, 4, 5, 6, 7, 9):
            self.assertIn(
                f"ENABLE_DAILY_CLAIM_ACCOUNT{account_id}: ${{{{ vars.ENABLE_DAILY_CLAIM_ACCOUNT{account_id} || 'true' }}}}",
                workflow,
            )
        # VIKAS is deliberately forced on; an old repository variable must not pause A8.
        self.assertIn("ENABLE_DAILY_CLAIM_ACCOUNT8: 'true'", workflow)
        self.assertIn("MI_STORAGE_STATE_ACCOUNT6_B64: ${{ secrets.MI_STORAGE_STATE_ACCOUNT6_B64 }}", workflow)
        self.assertIn("ENABLE_DAILY_CLAIM_ACCOUNT6: ${{ vars.ENABLE_DAILY_CLAIM_ACCOUNT6 || 'true' }}", workflow)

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
        os.environ["MI_STORAGE_STATE_ACCOUNT3_B64"] = "SESSION_3"
        os.environ["ENABLE_DAILY_CLAIM_ACCOUNT3"] = "false"
        self.assertEqual(manager.account_configuration(3), ("SESSION_3", False))
        os.environ["MI_STORAGE_STATE_ACCOUNT4_B64"] = ""
        self.assertEqual(manager.account_configuration(4), ("", False))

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

    def test_rotation_targets_repeat_every_nine_months_and_keep_window_through_day_14(self):
        schedule = manager.initialize_account_schedule({}, date(2026, 11, 20))
        self.assertEqual(schedule["2"]["target_ready_month"], "2027-06")
        self.assertEqual(schedule["1"]["target_ready_month"], "2027-07")
        self.assertEqual(manager.next_rotation_target_month(2, date(2028, 3, 14)), date(2028, 3, 1))
        self.assertEqual(manager.next_rotation_target_month(2, date(2028, 3, 15)), date(2028, 12, 1))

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
        self.assertIn("by 2027-02-06", message)
        self.assertIn("September 2027 days 1-14", message)
        self.assertNotIn("calculated claim start", message)
        self.assertIn("daily claim probation", message)
        self.assertIn("seven successful", message)
        self.assertIn("nine active rotation accounts are enabled by default", message)
        self.assertIn("set ENABLE_DAILY_CLAIM_ACCOUNT4=false to pause one", message)
        self.assertIn("replacement session restarts", message)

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
        self.assertIsNone(manager.parse_points(None))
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
            record = manager.run_one_account(3, state, "claim", 540)

        self.assertEqual(record["label"], "MAYUR")
        self.assertEqual(state["accounts"]["3"]["label"], "MAYUR")
        self.assertEqual(record["result"], "DAILY_CLAIM_VERIFIED_POINTS_INCREASED")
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
            self.mark_calendar_ready(state, account_id, points)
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
            self.mark_calendar_ready(state, account_id, points)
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
        self.mark_calendar_ready(state, 3, 1000)
        state["accounts"]["3"]["points_history"] = [
            {"date": "2027-01-01", "points": 0},
            {"date": "2027-01-29", "points": 280},
        ]
        self.assertFalse(
            manager.account_is_calendar_ready(3, state, date(2027, 1, 29), 5000)
        )
        state["accounts"]["3"]["last_known_points"] = 5000
        self.assertTrue(
            manager.account_is_calendar_ready(3, state, date(2027, 1, 8), 5000)
        )

    def test_month_slot_is_rejected_when_estimated_ready_date_misses_first_fourteen_days(self):
        self.set_empty_account_env()
        os.environ["MI_STORAGE_STATE_ACCOUNT3_B64"] = "SESSION_3"
        os.environ["ENABLE_DAILY_CLAIM_ACCOUNT3"] = "true"
        state = {"accounts": {"3": {}}}
        self.mark_calendar_ready(state, 3, 1000)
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
            self.mark_calendar_ready(state, account_id, 1000 + 10 * account_id)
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
        self.mark_calendar_ready(state, 1, 1000)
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
            self.mark_calendar_ready(state, account_id, 1000 + 10 * account_id)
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
        self.assertIn("7", state["telegram_issue_state"])
        state["accounts"]["7"]["manual_reauth_required"] = False
        state["accounts"]["7"]["session_health"] = "healthy"
        recovered = [{"account_id": 7, "configured": True, "enabled": True, "result": "DIAGNOSTIC_ONLY"}]
        self.assertFalse(manager.send_manager_issue_alerts(recovered, state))
        self.assertEqual(state["telegram_issue_state"], {})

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

    def test_account_target_deadline_rolls_forward_by_nine_months_after_missed_window(self):
        deadline = manager.account_target_deadline(
            {"target_window_start": "2027-06-01"},
            date(2027, 6, 15),
        )
        self.assertEqual(deadline, date(2028, 3, 14))

    def test_prepare_adaptive_pacing_protects_six_day_streak_for_all_nine(self):
        today = date(2026, 12, 7)
        state = {"accounts": {}}
        schedule = {}
        for account_id in manager.ROTATION_ACCOUNT_IDS:
            state["accounts"][str(account_id)] = {
                "label": manager.account_display_name(account_id),
                "last_known_points": 100,
                "xiaomi_streak_history": [{
                    "date": "2026-12-06",
                    "has_signed_today": True,
                    "streak": 6,
                    "source": "api",
                }],
            }
            month = manager.add_months(date(2027, 6, 1), len(schedule))
            schedule[str(account_id)] = {
                "target_window_start": month.isoformat(),
                "target_window_end": (month + timedelta(days=13)).isoformat(),
                "target_ready_date": date(month.year, month.month, 7).isoformat(),
            }
        decisions = manager.prepare_adaptive_pacing_plans(state, schedule, today, 5000)
        self.assertEqual(set(decisions), set(manager.ROTATION_ACCOUNT_IDS))
        self.assertTrue(all(item["action"] == "claim" for item in decisions.values()))
        self.assertTrue(all(item["bonus_protected"] for item in decisions.values()))
        self.assertEqual(state["daily_claim_plan"]["date"], today.isoformat())

    def test_monitor_only_days_complete_probation_after_one_automated_claim(self):
        account = {"session_fingerprint": "test-session"}
        start = date(2026, 12, 7)
        for offset in range(8):
            day = start + timedelta(days=offset)
            result = (
                "DAILY_CLAIM_VERIFIED_POINTS_INCREASED"
                if offset == 0 else "DIAGNOSTIC_ONLY"
            )
            manager.record_account_claim_probation_result(
                account, result, day.isoformat()
            )
        progress = manager.account_claim_probation_progress(
            {"accounts": {"2": account}}, 2, start + timedelta(days=7)
        )
        self.assertTrue(progress["complete"])
        self.assertEqual(progress["successful_days"], 8)
        self.assertEqual(progress["automated_claim_days"], 1)

    def test_capacity_shortfall_becomes_actionable_manager_issue(self):
        state = {"accounts": {
            "2": {
                "adaptive_week_plan": {
                    "capacity_status": "MAXIMUM_INSUFFICIENT",
                    "buffered_required_points_per_week": 182.5,
                    "shortfall_points_per_week": 12.5,
                    "deadline": "2027-06-14",
                }
            }
        }}
        record = {
            "account_id": 2,
            "configured": True,
            "result": "DIAGNOSTIC_ONLY",
            "exit_code": 0,
        }
        issues = manager.collect_manager_issues([record], state)
        self.assertEqual(len(issues), 1)
        self.assertIn("maximum pace", issues[0]["title"].lower())
        self.assertIn("182.5", issues[0]["action"])

if __name__ == "__main__":
    unittest.main(verbosity=2)
