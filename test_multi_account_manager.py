import os
import subprocess
import tempfile
import unittest
from datetime import date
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

    def test_account_3_visible_name_is_mayur_and_other_ids_stay_numeric(self):
        self.assertEqual(manager.account_display_name(3), "MAYUR")
        self.assertEqual(manager.account_display_name(3, prefix="Xiaomi Account"), "MAYUR")
        self.assertEqual(manager.account_display_name(4), "Account 4")
        self.assertEqual(manager.account_display_name(4, prefix="Xiaomi Account"), "Xiaomi Account 4")

    def test_refresh_pacing_schedule_updates_saved_account3_label(self):
        today = date(2026, 11, 28)
        state = {"accounts": {"3": {"label": "Account 3", "last_known_points": 100}}}
        schedule = manager.initialize_account_schedule(state, today)
        manager.refresh_pacing_schedule(state, schedule, today, 5000, 170)
        self.assertEqual(state["accounts"]["3"]["label"], "MAYUR")
        self.assertEqual(state["accounts"]["4"]["label"], "Account 4")

    def test_manager_only_targets_accounts_3_to_12(self):
        self.assertEqual(manager.ACCOUNT_IDS, tuple(range(3, 13)))
        self.assertNotIn(1, manager.ACCOUNT_IDS)
        self.assertNotIn(2, manager.ACCOUNT_IDS)

    def test_child_environment_contains_only_selected_account_session(self):
        os.environ.update({
            "MI_STORAGE_STATE_ACCOUNT3_B64": "SESSION_3",
            "MI_STORAGE_STATE_ACCOUNT4_B64": "SESSION_4",
            "ENABLE_DAILY_CLAIM_ACCOUNT3": "true",
            "ENABLE_DAILY_CLAIM_ACCOUNT4": "true",
            "TELEGRAM_BOT_TOKEN": "TEST_TOKEN",
            "TELEGRAM_CHAT_ID": "TEST_CHAT",
            "CLAIM_BUTTON_SELECTOR": ".verified-selector",
            "CLAIM_ENABLED": "true",
        })
        child = manager.child_environment(3, "ONLY_SESSION_3", True, "claim")
        self.assertEqual(child["MI_STORAGE_STATE_B64"], "ONLY_SESSION_3")
        self.assertEqual(child["ENABLE_DAILY_CLAIM"], "true")
        self.assertEqual(child["BOT_MODE"], "claim")
        self.assertEqual(child["ACCOUNT_LABEL"], "MAYUR")
        self.assertNotIn("MI_STORAGE_STATE_ACCOUNT3_B64", child)
        self.assertNotIn("MI_STORAGE_STATE_ACCOUNT4_B64", child)
        self.assertFalse(any(k.startswith("ENABLE_DAILY_CLAIM_ACCOUNT") for k in child))
        self.assertNotIn("CLAIM_ENABLED", child)
        self.assertEqual(child["TELEGRAM_BOT_TOKEN"], "TEST_TOKEN")
        self.assertEqual(child["TELEGRAM_CHAT_ID"], "TEST_CHAT")
        self.assertEqual(child["CLAIM_BUTTON_SELECTOR"], ".verified-selector")

    def test_account_configuration_defaults_claims_to_disabled(self):
        os.environ["MI_STORAGE_STATE_ACCOUNT3_B64"] = "SESSION_3"
        os.environ.pop("ENABLE_DAILY_CLAIM_ACCOUNT3", None)
        self.assertEqual(manager.account_configuration(3), ("SESSION_3", False))

    def test_monthly_schedule_starts_two_months_ahead_after_day_26(self):
        state = {}
        schedule = manager.initialize_account_schedule(state, date(2026, 11, 28))
        self.assertEqual(schedule["3"]["planned_activation_date"], "2027-01-13")
        self.assertEqual(schedule["3"]["target_ready_month"], "2027-08")
        self.assertEqual(schedule["3"]["target_ready_date"], "2027-08-07")
        self.assertEqual(schedule["3"]["target_window_start"], "2027-08-01")
        self.assertEqual(schedule["3"]["target_window_end"], "2027-08-14")
        self.assertEqual(schedule["4"]["planned_activation_date"], "2027-02-13")
        self.assertEqual(schedule["4"]["target_ready_month"], "2027-09")

    def test_schedule_is_persistent_and_not_rebased_each_run(self):
        state = {}
        first = manager.initialize_account_schedule(state, date(2026, 11, 28))
        original = {key: dict(value) for key, value in first.items()}
        second = manager.initialize_account_schedule(state, date(2027, 3, 21))
        self.assertEqual(second, original)

    def test_schedule_started_before_reminder_cutoff_uses_next_month(self):
        schedule = manager.initialize_account_schedule({}, date(2026, 11, 20))
        self.assertEqual(schedule["3"]["planned_activation_month"], "2026-12")
        self.assertEqual(schedule["3"]["target_ready_month"], "2027-07")

    def test_monthly_reminder_only_runs_between_20th_and_26th(self):
        self.set_empty_account_env()
        state = {}
        manager.initialize_account_schedule(state, date(2026, 11, 28))
        self.assertIsNone(manager.monthly_setup_reminder(state, date(2026, 12, 19)))
        reminder = manager.monthly_setup_reminder(state, date(2026, 12, 20))
        self.assertIsNotNone(reminder)
        account_id, message = reminder
        self.assertEqual(account_id, 3)
        self.assertIn("by 2027-01-06", message)
        self.assertIn("calculated claim start: 2027-01-13", message)
        self.assertIn("August 2027 days 1-14", message)
        self.assertIn("diagnostic mode", message)
        self.assertIn("unset/false", message)

    def test_reminder_moves_to_next_scheduled_account_when_secret_exists(self):
        self.set_empty_account_env()
        state = {}
        manager.initialize_account_schedule(state, date(2026, 11, 28))
        os.environ["MI_STORAGE_STATE_ACCOUNT3_B64"] = "SESSION_3"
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
                        {"date": "2027-01-15", "points": 600},
                    ]
                }
            }
        }
        schedule = manager.initialize_account_schedule(state, date(2026, 11, 28))
        manager.refresh_pacing_schedule(state, schedule, date(2027, 1, 16), 5000, 170)
        self.assertEqual(schedule["4"]["planning_rate_points_per_week"], 250.0)
        self.assertEqual(schedule["4"]["planned_activation_date"], "2027-04-20")

    def test_account_history_requires_fourteen_days_and_uses_net_gain(self):
        account_state = {
            "points_history": [
                {"date": "2027-01-01", "points": 100},
                {"date": "2027-01-08", "points": 350},
            ]
        }
        self.assertIsNone(manager.estimate_account_weekly_rate(account_state, date(2027, 1, 8)))
        account_state["points_history"].append({"date": "2027-01-15", "points": 600})
        self.assertEqual(manager.estimate_account_weekly_rate(account_state, date(2027, 1, 15)), 250.0)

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
                        {"date": "2027-01-13", "points": 100},
                        {"date": "2027-01-27", "points": 1100},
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
