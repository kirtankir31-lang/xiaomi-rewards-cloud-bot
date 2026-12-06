"""Regression tests for the session saver and production account wiring."""
from pathlib import Path
import unittest

from save_session import account_github_settings


ROOT = Path(__file__).resolve().parent
WORKFLOW = ROOT / ".github" / "workflows" / "multi-account-manager.yml"


class AccountGitHubSettingsTests(unittest.TestCase):
    def test_all_nine_accounts_have_a_complete_secret_and_enable_mapping(self):
        expected = {
            1: ("PANAK", ("MI_STORAGE_STATE_PANAK_B64", "MI_STORAGE_STATE_B64"),
                ("ENABLE_DAILY_CLAIM_PANAK", "ENABLE_DAILY_CLAIM")),
            2: ("KIRTAN", ("MI_STORAGE_STATE_KIRTAN_B64", "MI_STORAGE_STATE_ACCOUNT2_B64"),
                ("ENABLE_DAILY_CLAIM_KIRTAN", "ENABLE_DAILY_CLAIM_ACCOUNT2")),
            3: ("MAYUR", ("MI_STORAGE_STATE_ACCOUNT3_B64",), ("ENABLE_DAILY_CLAIM_ACCOUNT3",)),
            4: ("DEV", ("MI_STORAGE_STATE_ACCOUNT4_B64",), ("ENABLE_DAILY_CLAIM_ACCOUNT4",)),
            5: ("MAHENDRA", ("MI_STORAGE_STATE_ACCOUNT5_B64",), ("ENABLE_DAILY_CLAIM_ACCOUNT5",)),
            6: ("HIRAL", ("MI_STORAGE_STATE_ACCOUNT6_B64",), ("ENABLE_DAILY_CLAIM_ACCOUNT6",)),
            7: ("VIMAL", ("MI_STORAGE_STATE_ACCOUNT7_B64",), ("ENABLE_DAILY_CLAIM_ACCOUNT7",)),
            8: ("VIKAS", ("MI_STORAGE_STATE_ACCOUNT8_B64",), ("ENABLE_DAILY_CLAIM_ACCOUNT8",)),
            9: ("DHAVAL", ("MI_STORAGE_STATE_ACCOUNT9_B64",), ("ENABLE_DAILY_CLAIM_ACCOUNT9",)),
        }
        for account_id, (name, secrets, variables) in expected.items():
            with self.subTest(account_id=account_id):
                actual = account_github_settings(account_id)
                self.assertEqual(actual["name"], name)
                self.assertEqual(actual["secrets"], secrets)
                self.assertEqual(actual["variables"], variables)

    def test_every_printed_secret_is_read_by_production_workflow(self):
        workflow = WORKFLOW.read_text(encoding="utf-8")
        for account_id in range(1, 10):
            with self.subTest(account_id=account_id):
                settings = account_github_settings(account_id)
                for secret_name in settings["secrets"]:
                    self.assertIn(f"secrets.{secret_name}", workflow)

    def test_every_printed_enable_variable_is_read_by_production_workflow(self):
        workflow = WORKFLOW.read_text(encoding="utf-8")
        for account_id in range(1, 10):
            with self.subTest(account_id=account_id):
                settings = account_github_settings(account_id)
                for variable_name in settings["variables"]:
                    self.assertIn(f"vars.{variable_name}", workflow)

    def test_invalid_account_ids_are_rejected(self):
        for account_id in (0, 10, "1", True, None):
            with self.subTest(account_id=account_id):
                with self.assertRaises(ValueError):
                    account_github_settings(account_id)


if __name__ == "__main__":
    unittest.main()
