"""Tests for the evidence a killed account leaves behind.

A timed-out account used to be a blackout: the child was killed, its output was
discarded, and nothing explained the hang. These tests pin the replacement.
"""

import os
import tempfile
import unittest
from pathlib import Path

import claim
import multi_account_manager as manager


class _Timeout(Exception):
    def __init__(self, stdout=None, stderr=None):
        self.stdout = stdout
        self.stderr = stderr


class StageBeaconTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self._saved = claim.ARTIFACTS
        claim.ARTIFACTS = self.root / "artifacts"
        claim.STAGE_FILE = claim.ARTIFACTS / "stage.txt"

    def tearDown(self):
        claim.ARTIFACTS = self._saved

    def test_stage_is_written_where_the_manager_can_find_it(self):
        claim.note_stage("wallet read")
        text = (claim.ARTIFACTS / "stage.txt").read_text(encoding="utf-8")
        self.assertIn("wallet read", text)
        self.assertRegex(text, r"^\d{4}-\d\d-\d\dT")

    def test_a_broken_artifact_path_never_raises(self):
        claim.ARTIFACTS = Path("/proc/not-writable/stage")
        claim.note_stage("wallet read")  # must not raise


class TimeoutEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self._d1 = manager.ARTIFACTS_DIR
        self._d2 = manager.MANAGER_ARTIFACTS_DIR
        manager.ARTIFACTS_DIR = self.root / "artifacts"
        manager.MANAGER_ARTIFACTS_DIR = manager.ARTIFACTS_DIR / "multi-account"
        manager.ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        manager.ARTIFACTS_DIR = self._d1
        manager.MANAGER_ARTIFACTS_DIR = self._d2

    def test_query_strings_and_secrets_are_redacted(self):
        os.environ["TELEGRAM_BOT_TOKEN"] = "123456:secret-token-value"
        try:
            cleaned = manager.redact_evidence(
                "GET https://x.test/p?ticket=abc123 failed with 123456:secret-token-value"
            )
        finally:
            os.environ.pop("TELEGRAM_BOT_TOKEN", None)
        self.assertNotIn("ticket=abc123", cleaned)
        self.assertNotIn("secret-token-value", cleaned)

    def test_stage_and_child_output_are_kept_together(self):
        (manager.ARTIFACTS_DIR / "stage.txt").write_text(
            "2026-12-27T03:30:00+00:00 click dispatched\n", encoding="utf-8"
        )
        manager.save_timeout_evidence(
            2, "20261227T033000Z", _Timeout(stdout="Points before: 1250\n")
        )
        written = manager.MANAGER_ARTIFACTS_DIR / "account-02-20261227T033000Z-timeout.txt"
        text = written.read_text(encoding="utf-8")
        self.assertIn("click dispatched", text)
        self.assertIn("Points before: 1250", text)

    def test_bytes_output_is_decoded(self):
        manager.save_timeout_evidence(
            4, "20261227T033100Z", _Timeout(stdout=b"Points after: 860\n")
        )
        written = manager.MANAGER_ARTIFACTS_DIR / "account-04-20261227T033100Z-timeout.txt"
        self.assertIn("Points after: 860", written.read_text(encoding="utf-8"))

    def test_nothing_to_say_writes_nothing(self):
        manager.save_timeout_evidence(9, "20261227T033200Z", _Timeout())
        self.assertFalse(
            (manager.MANAGER_ARTIFACTS_DIR / "account-09-20261227T033200Z-timeout.txt").exists()
        )

    def test_browser_teardown_is_bounded(self):
        # A browser that never answers its close must not eat the account budget;
        # every close in claim.py has to be wrapped in a timeout.
        source = (Path(__file__).resolve().parent / "claim.py").read_text(encoding="utf-8")
        teardown = source.split("Safe independent teardown in reverse dependency order")[1]
        teardown = teardown.split("return ")[0]
        for call in ("context.close()", "browser.close()", "playwright.stop()"):
            self.assertIn("asyncio.wait_for(", teardown)
            self.assertIn(call, teardown)
        self.assertIn("TEARDOWN_TIMEOUT_SECONDS = ", source)

    def test_the_soft_deadline_and_teardown_fit_inside_the_account_cap(self):
        # If this ever fails, an account can be SIGKILLed before it reports.
        account_cap = 540
        self.assertLess(
            claim.SOFT_DEADLINE_SECONDS + 3 * claim.TEARDOWN_TIMEOUT_SECONDS,
            account_cap,
        )

    def test_the_deadline_is_wired_into_the_entry_point(self):
        source = (Path(__file__).resolve().parent / "claim.py").read_text(encoding="utf-8")
        self.assertIn(
            "asyncio.wait_for(main(), timeout=SOFT_DEADLINE_SECONDS)", source
        )
        self.assertIn("except asyncio.CancelledError:", source)
        self.assertIn("ERROR_CLAIM_DEADLINE_EXCEEDED", source)

    def test_navigation_timeouts_are_below_the_playwright_default(self):
        # A 60 s navigation timeout is twice Playwright's own default and is what
        # let one slow account spend the whole budget on three page loads.
        source = (Path(__file__).resolve().parent / "claim.py").read_text(encoding="utf-8")
        self.assertNotIn("timeout=60000", source)
        self.assertLessEqual(claim.NAV_TIMEOUT_MS, 30_000)

    def test_the_stage_trail_keeps_every_phase(self):
        # The single-line file lost the phase that stalled: the deadline handler
        # and the teardown each wrote one more line over it.
        with tempfile.TemporaryDirectory() as tmp:
            original = claim.STAGE_FILE
            claim.STAGE_FILE = Path(tmp) / "stage.txt"
            try:
                claim.note_stage("wallet read")
                claim.note_stage("gate: streak recheck passed")
                claim.note_stage("teardown")
                trail = claim.STAGE_FILE.read_text(encoding="utf-8").splitlines()
            finally:
                claim.STAGE_FILE = original
        self.assertEqual(len(trail), 3)
        self.assertIn("wallet read", trail[0])
        self.assertIn("gate: streak recheck passed", trail[1])
        self.assertIn("teardown", trail[2])

    def test_the_stage_trail_is_bounded(self):
        with tempfile.TemporaryDirectory() as tmp:
            original = claim.STAGE_FILE
            claim.STAGE_FILE = Path(tmp) / "stage.txt"
            try:
                for index in range(claim.STAGE_TRAIL_LIMIT + 10):
                    claim.note_stage(f"phase {index}")
                trail = claim.STAGE_FILE.read_text(encoding="utf-8").splitlines()
            finally:
                claim.STAGE_FILE = original
        self.assertEqual(len(trail), claim.STAGE_TRAIL_LIMIT)
        self.assertTrue(trail[-1].endswith(f"phase {claim.STAGE_TRAIL_LIMIT + 9}"))


if __name__ == "__main__":
    unittest.main()
