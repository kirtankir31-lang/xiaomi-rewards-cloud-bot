"""The dispatch slots must do the whole job over HTTPS, with no browser.

These tests pin the rule that matters: a browser is skipped only when the HTTPS
claim report already carries a verified answer for that account today. Anything
else — stale report, missing account, unconfirmed claim — starts the browser.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from unittest import mock

import multi_account_manager as manager

#: The code under test asks the real clock for "today in IST", so the tests must
#: too. A hardcoded date made this file pass or fail depending on the hour.
TODAY = datetime.now(timezone.utc).astimezone(manager.IST).date()


def report_entry(account: int, verdict: str, *, after: int = 960, before: int = 950, signed: bool = True, streak: int = 1) -> dict:
    return {
        "account": account,
        "verdict": verdict,
        "points_delta": after - before,
        "pace": {"claim_today": True, "claims_per_week": 7, "reason": "WEEKLY_PACE_DAILY_CLAIM"},
        "before": {"http": 200, "points": {"userInfo.score": before}, "status": {"has_signed_today": False, "streak": streak - 1}},
        "after": {"http": 200, "points": {"userInfo.score": after}, "status": {"has_signed_today": signed, "streak": streak}},
    }


#: 04:00 UTC is 09:30 IST on TODAY — far from midnight in either zone, so no
#: rounding at the date boundary can move it into the wrong day.
FIXED_GENERATED = datetime.combine(TODAY, time(4, 0), tzinfo=timezone.utc)


def write_report(path: Path, entries: list[dict], *, generated: datetime | None = None) -> None:
    generated = generated or FIXED_GENERATED
    path.write_text(
        json.dumps(
            {
                "generated_utc": generated.isoformat(timespec="seconds"),
                "accounts": entries,
            }
        ),
        encoding="utf-8",
    )


class HttpOnlyRecordTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "api_claim_report.json"
        patcher = mock.patch.object(manager, "HTTP_CLAIM_REPORT_FILE", self.path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_verified_claim_becomes_the_same_result_the_browser_would_report(self) -> None:
        write_report(self.path, [report_entry(1, "CLAIMED_VERIFIED")])
        record = manager.http_only_record(1, TODAY)
        self.assertIsNotNone(record)
        assert record is not None
        self.assertEqual(record["result"], "DAILY_CLAIM_VERIFIED_POINTS_INCREASED")
        self.assertEqual(record["decision_reason"], "HTTP_CLAIM_VERIFIED")
        self.assertFalse(record["browser_launched"])
        self.assertEqual(record["before_points"], 950)
        self.assertEqual(record["after_points"], 960)
        self.assertEqual(record["known_points"], 960)
        self.assertEqual(record["xiaomi_streak_days"], 1)
        self.assertEqual(record["paced_claim_safety_decision"], "WEEKLY_PACE_DAILY_CLAIM")
        self.assertIsNotNone(record["claim_confirmed_at"])

    def test_already_signed_becomes_an_already_claimed_result(self) -> None:
        write_report(self.path, [report_entry(2, "SKIPPED_ALREADY_SIGNED")])
        record = manager.http_only_record(2, TODAY)
        assert record is not None
        self.assertEqual(record["result"], "ALREADY_CLAIMED_NO_ACTION")
        self.assertIsNone(record["claim_confirmed_at"])

    def test_planned_pause_is_carried_through(self) -> None:
        write_report(self.path, [report_entry(3, "SKIPPED_PACE_PAUSE")])
        record = manager.http_only_record(3, TODAY)
        assert record is not None
        self.assertEqual(record["result"], "SKIPPED_PACING_WAIT")
        self.assertEqual(record["decision_reason"], "HTTP_PACE_PAUSE")

    def test_an_unconfirmed_claim_falls_back_to_the_browser(self) -> None:
        for verdict in (
            "CLAIM_NOT_VERIFIED",
            "CLAIM_SENT_READ_AFTER_FAILED",
            "CLAIM_ENDPOINT_UNKNOWN",
            "CLAIM_PATH_REJECTED",
            "READ_FAILED",
            "NO_STORAGE_STATE",
            "NO_MI_COOKIES",
            "CLAIM_ERROR",
            "SKIPPED_DISABLED",
        ):
            with self.subTest(verdict=verdict):
                write_report(self.path, [report_entry(4, verdict)])
                self.assertIsNone(manager.http_only_record(4, TODAY))

    def test_a_report_from_another_day_is_not_used(self) -> None:
        yesterday = FIXED_GENERATED - timedelta(days=1)
        write_report(self.path, [report_entry(1, "CLAIMED_VERIFIED")], generated=yesterday)
        self.assertIsNone(manager.http_only_record(1, TODAY))

    def test_an_account_missing_from_the_report_is_not_invented(self) -> None:
        write_report(self.path, [report_entry(1, "CLAIMED_VERIFIED")])
        self.assertIsNone(manager.http_only_record(7, TODAY))

    def test_a_missing_or_broken_report_is_not_used(self) -> None:
        self.assertIsNone(manager.http_only_record(1, TODAY))
        self.path.write_text("{not json", encoding="utf-8")
        self.assertIsNone(manager.http_only_record(1, TODAY))

    def test_the_record_carries_the_reports_own_timestamp(self) -> None:
        """A report generated yesterday must not look generated now."""
        write_report(self.path, [report_entry(1, "CLAIMED_VERIFIED")])
        record = manager.http_only_record(1, TODAY)
        assert record is not None
        stamp = FIXED_GENERATED.isoformat(timespec="seconds")
        self.assertEqual(record["claim_confirmed_at"], stamp)
        self.assertEqual(record["finished_utc"], stamp)
        self.assertEqual(record["xiaomi_streak_observed_at"], stamp)

    def test_the_balance_observation_date_is_a_date(self) -> None:
        """The field name says date; downstream comparisons expect a date."""
        write_report(self.path, [report_entry(1, "CLAIMED_VERIFIED")])
        record = manager.http_only_record(1, TODAY)
        assert record is not None
        self.assertEqual(record["balance_observed_ist_date"], TODAY.isoformat())
        self.assertRegex(record["balance_observed_ist_date"], r"^\d{4}-\d{2}-\d{2}$")

    def test_the_mode_is_off_unless_asked(self) -> None:
        self.assertIs(manager.HTTP_ONLY_MODE, False)


class HttpOnlyRunTests(unittest.TestCase):
    """run_one_account must not start a subprocess when the report answers."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "api_claim_report.json"
        self.state = {"accounts": {"1": {"last_known_points": 950}}}
        for patcher in (
            mock.patch.object(manager, "HTTP_CLAIM_REPORT_FILE", self.path),
            mock.patch.object(manager, "account_configuration", return_value=("storage", True)),
            mock.patch.object(manager, "CLAIM_SCRIPT", Path(__file__)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_account(self, *, http_only: bool) -> tuple[dict, mock.Mock]:
        with mock.patch.object(manager, "HTTP_ONLY_MODE", http_only), mock.patch.object(
            manager.subprocess, "run"
        ) as run:
            run.return_value = mock.Mock(returncode=0, stdout="", stderr="")
            record = manager.run_one_account(1, self.state, "claim", 60)
        return record, run

    def test_no_browser_starts_when_the_report_is_verified(self) -> None:
        write_report(self.path, [report_entry(1, "CLAIMED_VERIFIED")])
        record, run = self.run_account(http_only=True)
        run.assert_not_called()
        self.assertFalse(record["browser_launched"])
        self.assertEqual(record["result"], "DAILY_CLAIM_VERIFIED_POINTS_INCREASED")

    def test_the_browser_starts_when_the_report_cannot_answer(self) -> None:
        write_report(self.path, [report_entry(1, "CLAIM_NOT_VERIFIED")])
        record, run = self.run_account(http_only=True)
        run.assert_called_once()
        self.assertTrue(record["browser_launched"])

    def test_the_browser_still_runs_when_the_mode_is_off(self) -> None:
        write_report(self.path, [report_entry(1, "CLAIMED_VERIFIED")])
        record, run = self.run_account(http_only=False)
        run.assert_called_once()
        self.assertTrue(record["browser_launched"])


class HttpOnlyWorkflowTests(unittest.TestCase):
    def test_dispatch_claim_runs_are_http_only_and_timers_are_not(self) -> None:
        workflow = (
            Path(__file__).resolve().parent / ".github" / "workflows" / "multi-account-manager.yml"
        ).read_text(encoding="utf-8")
        self.assertIn("MANAGER_HTTP_ONLY:", workflow)
        self.assertIn(
            "github.event_name == 'workflow_dispatch' && inputs.mode == 'claim'",
            workflow,
        )
        # the browser step must still exist for the timers
        self.assertIn("Run all nine accounts in configured order", workflow)


if __name__ == "__main__":
    unittest.main()
