"""Tests for the state recorder that gives the HTTP claim a memory.

The recorder is allowed to write the same four things the browser writes, and
nothing else. These tests exist to hold three promises:

1. it never invents points — a credit needs a matching wallet delta;
2. it never double-counts a day, even when the same report is applied twice or
   the browser later reports the same day;
3. it never touches the state file during a dry run.
"""

import json
import os
import tempfile
import unittest
from unittest import mock
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import claim_state_recorder
import mi_points_ledger

IST = ZoneInfo("Asia/Kolkata")


def _status(signed, streak):
    return {"has_signed_today": signed, "streak": streak}


def _points(value):
    # The shape the live API returns (run 52153591060, 2026-12-28 00:08 IST):
    # the wallet lives in userInfo.score. latestScore is present too, and it is
    # frozen across a claim - it is not the balance.
    return {"latestScore": value, "scoresTotal": 0, "userInfo.score": value}


def _live_points(latest_score, user_score):
    """A real payload where the two balance fields disagree, as they do on a claim."""
    return {
        "latestScore": latest_score,
        "scoresTotal": 0,
        "userInfo.invalidScore": 0,
        "userInfo.level": 0,
        "userInfo.score": user_score,
    }


def _live_claimed(before_wallet, after_wallet, streak=1):
    """A CLAIMED_VERIFIED record with latestScore frozen and userInfo.score moved."""
    return {
        "account": 1,
        "configured": True,
        "before": {
            "http": 200,
            "points": _live_points(before_wallet, before_wallet),
            "status": _status(False, streak),
        },
        "attempts": [{"http": 200, "errno": 0}],
        "after": {
            "http": 200,
            "points": _live_points(before_wallet, after_wallet),
            "status": _status(True, streak + 1),
        },
        "verdict": "CLAIMED_VERIFIED",
        "points_delta": after_wallet - before_wallet,
    }


def _claimed(before_points, after_points, before_streak=2, after_status="signed"):
    return {
        "account": 4,
        "configured": True,
        "before": {"http": 200, "points": _points(before_points), "status": _status(False, before_streak)},
        "attempts": [{"http": 200, "errno": 0}],
        "after": {
            "http": 200,
            "points": _points(after_points),
            "status": _status(after_status == "signed", before_streak + 1),
        },
        "verdict": "CLAIMED_VERIFIED",
        "points_delta": after_points - before_points,
    }


def _skipped(points_value, streak=3):
    return {
        "account": 2,
        "configured": True,
        "before": {"http": 200, "points": _points(points_value), "status": _status(True, streak)},
        "verdict": "SKIPPED_ALREADY_SIGNED",
    }


def _report(*records):
    return {
        "kind": "xiaomi_api_claim",
        "generated_utc": "2026-12-28T00:37:00+00:00",
        "confirmed": True,
        "accounts": list(records),
    }


def _state():
    return {"version": 1, "target_points": 5000, "accounts": {}}


def _events(account_state):
    ledger = account_state.get("mi_points_ledger") or {}
    return ledger.get("events") or []


class PointReadingTests(unittest.TestCase):
    def test_the_wallet_is_read_in_the_same_order_as_before(self):
        self.assertEqual(claim_state_recorder.wallet_points({"userInfo.points": 5, "latestScore": 9}), 5)
        self.assertEqual(claim_state_recorder.wallet_points({"latestScore": 9, "scoresTotal": 3}), 9)
        self.assertEqual(claim_state_recorder.wallet_points({"scoresTotal": 3}), 3)
        self.assertIsNone(claim_state_recorder.wallet_points({}))
        self.assertIsNone(claim_state_recorder.wallet_points(None))

    def test_a_delta_needs_the_same_field_on_both_sides(self):
        self.assertEqual(claim_state_recorder.points_delta({"latestScore": 10}, {"latestScore": 20}), 10)
        self.assertIsNone(claim_state_recorder.points_delta({"latestScore": 10}, {"scoresTotal": 20}))
        self.assertIsNone(claim_state_recorder.points_delta(None, {"latestScore": 20}))

    def test_the_expected_award_is_tens_except_on_day_seven(self):
        self.assertEqual(claim_state_recorder.expected_credit_points(_status(False, 0)), 10)
        self.assertEqual(claim_state_recorder.expected_credit_points(_status(False, 5)), 10)
        self.assertEqual(claim_state_recorder.expected_credit_points(_status(False, 6)), 110)
        self.assertIsNone(claim_state_recorder.expected_credit_points(_status(True, 6)))
        self.assertIsNone(claim_state_recorder.expected_credit_points(_status(False, 8)))
        self.assertIsNone(claim_state_recorder.expected_credit_points({"streak": 2}))
        self.assertIsNone(claim_state_recorder.expected_credit_points(None))


class LivePayloadShapeTests(unittest.TestCase):
    """The real API shape: latestScore frozen, userInfo.score moving.

    On 2026-12-29 00:17 IST every one of the nine accounts claimed and gained ten
    points, and the claim report said ``points_delta: 0`` for all nine because the
    wallet was read from ``latestScore`` - the one field Xiaomi does not move.
    These tests hold the reader to the field that actually carries the balance.
    """

    moment = datetime(2026, 12, 28, 0, 7, tzinfo=IST)

    def test_the_wallet_is_the_field_xiaomi_moves(self):
        self.assertEqual(claim_state_recorder.wallet_points(_live_points(950, 960)), 960)
        self.assertEqual(
            claim_state_recorder.points_delta(_live_points(950, 950), _live_points(950, 960)),
            10,
        )

    def test_a_live_claim_books_a_ten_point_credit(self):
        state = _state()
        claim_state_recorder.apply_report(state, _report(_live_claimed(950, 960)), self.moment)
        account = state["accounts"]["1"]
        events = _events(account)
        self.assertEqual(len(events), 1, "a verified live claim must write one credit")
        self.assertEqual(events[0]["points"], 10)
        self.assertEqual(events[0]["before_points"], 950)
        self.assertEqual(events[0]["after_points"], 960)
        self.assertEqual(events[0]["credited_on"], "2026-12-28")
        uncredited = (account.get("mi_points_ledger") or {}).get("uncredited_checkins") or []
        self.assertEqual(uncredited, [], "a paid claim must not be filed as uncredited")
        self.assertEqual(account["last_known_points"], 960)

    def test_the_seventh_day_bonus_is_read_from_the_same_field(self):
        state = _state()
        claim_state_recorder.apply_report(
            state, _report(_live_claimed(840, 950, streak=6)), self.moment
        )
        account = state["accounts"]["1"]
        events = _events(account)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["points"], 110)
        self.assertEqual(account["last_known_points"], 950)

    def test_a_frozen_latest_score_cannot_pull_the_wallet_backwards(self):
        state = _state()
        state["accounts"]["1"] = {
            "last_known_points": 960,
            "balance_history": [{"date": "2026-12-28", "points": 960}],
        }
        skipped = {
            "account": 1,
            "configured": True,
            "before": {"http": 200, "points": _live_points(950, 960), "status": _status(True, 2)},
            "verdict": "SKIPPED_ALREADY_SIGNED",
        }
        claim_state_recorder.apply_report(state, _report(skipped), self.moment)
        account = state["accounts"]["1"]
        self.assertEqual(account["last_known_points"], 960)
        self.assertEqual(account["balance_history"][-1]["points"], 960)
        self.assertEqual(_events(account), [])

    def test_a_payload_without_the_wallet_field_still_reads_a_balance(self):
        """Older answers, and any field rename, keep working through the fallbacks."""
        self.assertEqual(claim_state_recorder.wallet_points({"latestScore": 9, "scoresTotal": 3}), 9)
        self.assertEqual(claim_state_recorder.wallet_points({"scoresTotal": 3}), 3)


class RecordingTests(unittest.TestCase):
    def setUp(self):
        self.moment = datetime(2026, 12, 28, 0, 7, tzinfo=IST)

    def test_a_verified_claim_writes_one_dated_credit(self):
        state = _state()
        summary = claim_state_recorder.apply_report(state, _report(_claimed(860, 870)), self.moment)
        account = state["accounts"]["4"]
        events = _events(account)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event_id"], "daily-fire:2026-12-28")
        self.assertEqual(events[0]["points"], 10)
        self.assertEqual(events[0]["observed_balance_delta"], 10)
        self.assertEqual(account["last_known_points"], 870)
        self.assertIn("2026-12-28", account["xiaomi_signed_dates"])
        self.assertIn("wallet", summary["accounts"][0]["wrote"])
        self.assertIn("credited", summary["accounts"][0]["wrote"])
        self.assertEqual(summary["written"], 1)

    def test_the_day_is_the_india_day_not_the_utc_day(self):
        # 00:07 IST on the 28th is still the 27th in UTC; the credit must be the 28th.
        state = _state()
        claim_state_recorder.apply_report(state, _report(_claimed(860, 870)), self.moment)
        self.assertEqual(_events(state["accounts"]["4"])[0]["credited_on"], "2026-12-28")
        self.assertEqual(state["accounts"]["4"]["balance_history"][-1]["date"], "2026-12-28")

    def test_a_seventh_day_claim_credits_110(self):
        state = _state()
        claim_state_recorder.apply_report(
            state, _report(_claimed(530, 640, before_streak=6)), self.moment
        )
        events = _events(state["accounts"]["4"])
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["points"], 110)

    def test_a_claim_that_moved_no_points_is_an_observation_not_a_credit(self):
        state = _state()
        claim_state_recorder.apply_report(state, _report(_claimed(860, 860)), self.moment)
        account = state["accounts"]["4"]
        self.assertEqual(_events(account), [])
        observations = account["mi_points_ledger"]["uncredited_checkins"]
        self.assertEqual(len(observations), 1)
        self.assertEqual(observations[0]["observed_balance_delta"], 0)
        self.assertEqual(account["last_daily_fire_credit_status"], "NO_NET_CREDIT_OBSERVED")

    def test_a_wallet_delta_that_does_not_match_the_award_is_flagged_not_counted(self):
        state = _state()
        summary = claim_state_recorder.apply_report(
            state, _report(_claimed(860, 885)), self.moment
        )
        account = state["accounts"]["4"]
        self.assertEqual(_events(account), [])
        year_state = account["mi_points_ledger"]["calendar_years"]["2026"]
        self.assertTrue(year_state["reconciliation_required"])
        self.assertIn("needs_reconciliation", summary["accounts"][0]["wrote"])

    def test_an_already_signed_account_records_the_wallet_and_the_date_only(self):
        state = _state()
        claim_state_recorder.apply_report(state, _report(_skipped(1260)), self.moment)
        account = state["accounts"]["2"]
        self.assertEqual(_events(account), [])
        self.assertEqual(account["last_known_points"], 1260)
        self.assertIn("2026-12-28", account["xiaomi_signed_dates"])
        self.assertTrue(account["xiaomi_has_signed_today"])

    def test_applying_the_same_report_twice_never_double_counts(self):
        state = _state()
        claim_state_recorder.apply_report(state, _report(_claimed(860, 870)), self.moment)
        twice = claim_state_recorder.apply_report(state, _report(_claimed(860, 870)), self.moment)
        account = state["accounts"]["4"]
        self.assertEqual(len(_events(account)), 1)
        self.assertEqual(len(account["balance_history"]), 1)
        reasons = account["mi_points_ledger"]["calendar_years"]["2026"]["reconciliation_reasons"]
        # The ledger starts life already flagged for a missing 2026 baseline; what must
        # not appear is a conflict, which is how a double count would show up.
        self.assertNotIn("conflicting_daily_fire_credit_observation", reasons)
        self.assertIn("duplicate_or_conflicting_event", twice["accounts"][0]["wrote"])

    def test_a_second_claim_in_the_day_is_refused_by_the_ledger(self):
        state = _state()
        claim_state_recorder.apply_report(state, _report(_claimed(860, 870)), self.moment)
        # The browser afterwards claims the same day from a different window.
        claim_state_recorder.apply_report(state, _report(_claimed(870, 880)), self.moment)
        self.assertEqual(len(_events(state["accounts"]["4"])), 1)

    def test_verdicts_that_are_not_a_read_result_are_ignored(self):
        state = _state()
        summary = claim_state_recorder.apply_report(
            state,
            _report(
                {"account": 1, "verdict": "WOULD_CLAIM_NOT_CONFIRMED"},
                {"account": 3, "verdict": "READ_FAILED"},
                {"account": 5, "verdict": "SKIPPED_DISABLED"},
            ),
            self.moment,
        )
        self.assertEqual(summary["written"], 0)
        self.assertEqual(state["accounts"], {})

    def test_the_summary_carries_no_cookie_and_no_nickname(self):
        state = _state()
        record = _claimed(860, 870)
        record["before"]["points"]["userInfo.nickname"] = "do-not-report"
        summary = claim_state_recorder.apply_report(state, _report(record), self.moment)
        text = json.dumps(summary)
        self.assertNotIn("do-not-report", text)
        self.assertNotIn("cUserId", text)


class StateFileTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "state.json"
        self.path.write_text(json.dumps(_state()), encoding="utf-8")
        self.moment = datetime(2026, 12, 28, 0, 7, tzinfo=IST)

    def tearDown(self):
        self.directory.cleanup()

    def test_a_changed_state_is_saved(self):
        summary = claim_state_recorder.record_state_file(self.path, _report(_claimed(860, 870)), self.moment)
        self.assertTrue(summary["saved"])
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(saved["accounts"]["4"]["last_known_points"], 870)

    def test_an_unchanged_state_is_not_rewritten(self):
        summary = claim_state_recorder.record_state_file(self.path, _report(), self.moment)
        self.assertFalse(summary["saved"])
        self.assertEqual(summary["written"], 0)

    def test_a_missing_state_file_is_named_and_never_created(self):
        missing = Path(self.directory.name) / "absent.json"
        summary = claim_state_recorder.record_state_file(missing, _report(_claimed(860, 870)), self.moment)
        self.assertEqual(summary["error"], "state_file_missing")
        self.assertFalse(missing.exists())

    def test_the_saved_file_is_valid_json_with_a_trailing_newline(self):
        claim_state_recorder.record_state_file(self.path, _report(_claimed(860, 870)), self.moment)
        text = self.path.read_text(encoding="utf-8")
        self.assertTrue(text.endswith("\n"))
        json.loads(text)


class WiringTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "state.json"
        self.path.write_text(json.dumps(_state()), encoding="utf-8")

    def tearDown(self):
        self.directory.cleanup()

    def test_a_dry_run_never_touches_the_state_file(self):
        import claim_via_api

        before = self.path.read_text(encoding="utf-8")
        with mock.patch.object(claim_via_api, "claim_account") as claim:
            claim.return_value = _claimed(860, 870)
            report = claim_via_api.run({4}, confirm=False, state_path=self.path)
        self.assertEqual(self.path.read_text(encoding="utf-8"), before)
        self.assertEqual(report["state_update"], {"saved": False, "reason": "not_confirmed"})

    def test_the_command_line_passes_the_state_file_through(self):
        import claim_via_api

        with mock.patch.object(claim_via_api, "run") as run_mock:
            run_mock.return_value = {"accounts": [], "state_update": {"written": 0, "saved": False}}
            claim_via_api.main(["--only", "4", "--confirm", "--record-state", str(self.path)])
        self.assertEqual(run_mock.call_args.args[3], str(self.path))

    def test_the_state_file_is_only_asked_for_when_named(self):
        import claim_via_api

        with mock.patch.object(claim_via_api, "run") as run_mock:
            run_mock.return_value = {"accounts": []}
            claim_via_api.main(["--only", "4"])
        self.assertIsNone(run_mock.call_args.args[3])

    def test_the_recorder_makes_no_network_call(self):
        source = Path(claim_state_recorder.__file__).read_text(encoding="utf-8")
        for banned in ("urllib", "http://", "https://", "socket", "requests."):
            self.assertNotIn(banned, source, f"claim_state_recorder must stay offline: {banned}")

    def test_the_recorder_does_not_import_the_claim_tool(self):
        source = Path(claim_state_recorder.__file__).read_text(encoding="utf-8")
        self.assertNotIn("import claim_via_api", source)
        self.assertNotIn("import claim_api", source)


if __name__ == "__main__":
    unittest.main()


def _browser_module_available():
    try:
        import multi_account_manager  # noqa: F401
    except Exception:
        return False
    return True


@unittest.skipUnless(_browser_module_available(), "the browser module (Pillow) is not installed")
class BrowserParityTests(unittest.TestCase):
    """The wallet write here is a copy; this keeps the copy honest."""

    def test_the_wallet_write_matches_the_browser_write(self):
        import multi_account_manager

        moment = datetime(2026, 12, 28, 0, 7, tzinfo=IST)
        observed_at = moment.isoformat(timespec="seconds")
        mine = {"balance_history": [
            {"date": "2026-12-26", "points": 850},
            {"date": "2026-12-27", "points": 860},
        ], "last_known_points": 860}
        theirs = {"balance_history": [
            {"date": "2026-12-26", "points": 850},
            {"date": "2026-12-27", "points": 860},
        ], "last_known_points": 860}

        claim_state_recorder.observe_wallet(mine, {"latestScore": 870}, observed_at)
        multi_account_manager.observe_balance_change(theirs, 870, 5000, observed_at)

        self.assertEqual(mine["balance_history"], theirs["balance_history"])
        self.assertEqual(mine["last_known_points"], theirs["last_known_points"])

    def test_the_same_day_row_is_replaced_not_appended(self):
        import multi_account_manager

        moment = datetime(2026, 12, 28, 18, 30, tzinfo=IST)
        observed_at = moment.isoformat(timespec="seconds")
        mine = {"balance_history": [{"date": "2026-12-28", "points": 860}], "last_known_points": 860}
        theirs = {"balance_history": [{"date": "2026-12-28", "points": 860}], "last_known_points": 860}

        claim_state_recorder.observe_wallet(mine, {"latestScore": 870}, observed_at)
        multi_account_manager.observe_balance_change(theirs, 870, 5000, observed_at)

        self.assertEqual(mine["balance_history"], theirs["balance_history"])
        self.assertEqual(len(mine["balance_history"]), 1)

class StateFileFormatTests(unittest.TestCase):
    """The recorder and the manager must write the state file identically.

    They used to disagree (indent 1 + sorted keys against indent 2 + insertion
    order), so a claim run rewrote the whole file and every later merge had to be
    hand-repaired. One format, pinned from both sides.
    """

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "multi_account_state.json"
        # deliberately unsorted, nested and non-ASCII
        self.state = {
            "zulu": 1,
            "accounts": {"9": {"label": "DHAVAL"}, "1": {"label": "PANAK"}},
            "alpha": "café",
        }

    def test_the_recorder_writes_exactly_like_the_manager(self):
        claim_state_recorder.save_state(self.path, self.state)
        expected = claim_state_recorder.serialise_state(self.state)
        self.assertEqual(self.path.read_text(encoding="utf-8"), expected)
        self.assertEqual(expected, json.dumps(self.state, indent=2, ensure_ascii=False) + "\n")

    def test_the_manager_and_the_recorder_produce_the_same_bytes(self):
        import multi_account_manager as manager

        with mock.patch.object(manager, "STATE_FILE", self.path):
            manager.save_state(self.state)
        by_manager = self.path.read_text(encoding="utf-8")
        claim_state_recorder.save_state(self.path, self.state)
        self.assertEqual(self.path.read_text(encoding="utf-8"), by_manager)

    def test_key_order_survives_a_round_trip(self):
        claim_state_recorder.save_state(self.path, self.state)
        self.assertEqual(list(claim_state_recorder.load_state(self.path)), list(self.state))
        self.assertEqual(
            list(claim_state_recorder.load_state(self.path)["accounts"]), ["9", "1"]
        )

    def test_a_rewrite_of_unchanged_state_is_byte_identical(self):
        claim_state_recorder.save_state(self.path, self.state)
        first = self.path.read_bytes()
        claim_state_recorder.save_state(self.path, claim_state_recorder.load_state(self.path))
        self.assertEqual(self.path.read_bytes(), first)

    def test_the_write_leaves_no_temporary_file_behind(self):
        claim_state_recorder.save_state(self.path, self.state)
        self.assertEqual(sorted(p.name for p in self.path.parent.iterdir()), [self.path.name])


if __name__ == "__main__":
    unittest.main()
