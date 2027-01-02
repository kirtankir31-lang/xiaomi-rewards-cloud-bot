"""Every path that produces a record must stamp the account it belongs to.

Written for 2 January 2027. All nine accounts had claimed on 1 and 2 January -
balances, ledger events and the HTTPS claim report all agreed - while the state
still read `last_attempt_utc: 2026-12-31T12:35:45Z`. The browser path was the
only writer, and every run since had finished without a browser: signed earlier
today, secret missing, or claims disabled.
"""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

import multi_account_manager as manager


def account(**extra) -> dict:
    """An account record shaped like the live state on 2 January 2027."""
    base = {
        "label": "KIRTAN",
        "last_known_points": 1470,
        "last_attempt_utc": "2026-12-31T12:35:05Z",
        "last_result": "ALREADY_CLAIMED_NO_ACTION",
        "points_updated_utc": "2027-01-02T01:31:00Z",
        "session_health": "healthy",
    }
    base.update(extra)
    return base


class StampAccountAttemptTests(unittest.TestCase):
    def test_the_stamp_moves_the_attempt_to_now(self):
        state = account()
        manager.stamp_account_attempt(
            state,
            result="ALREADY_CLAIMED_NO_ACTION",
            started_utc="2027-01-02T06:20:00Z",
            exit_code=0,
            enabled=True,
        )
        self.assertEqual(state["last_attempt_utc"], "2027-01-02T06:20:00Z")
        self.assertEqual(state["last_result"], "ALREADY_CLAIMED_NO_ACTION")
        self.assertEqual(state["last_exit_code"], 0)
        self.assertTrue(state["claims_enabled"])

    def test_a_missing_account_record_is_not_created(self):
        manager.stamp_account_attempt(None, result="X", started_utc="2027-01-02T00:00:00Z")
        manager.stamp_account_attempt({}, result="Y", started_utc="2027-01-02T00:00:00Z")
        # A dict is stamped in place; None is ignored rather than crashing a run.

    def test_the_stamp_never_rewrites_other_history(self):
        state = account()
        before = dict(state)
        manager.stamp_account_attempt(
            state, result="SKIPPED_CLAIMS_DISABLED", started_utc="2027-01-02T07:00:00Z"
        )
        for key in before:
            if key in {"last_attempt_utc", "last_result", "last_exit_code", "claims_enabled"}:
                continue
            self.assertEqual(state[key], before[key], key)


class SignedTodayReuseTests(unittest.TestCase):
    def test_reusing_the_state_stamps_the_attempt(self):
        state = account()
        result = manager.signed_today_reuse_result(
            state, 2, configured=True, enabled=True
        )
        self.assertEqual(result["mode"], "skip")
        self.assertEqual(result["result"], "ALREADY_CLAIMED_NO_ACTION")
        self.assertEqual(result["decision_reason"], "FRESH_SIGNED_TODAY_STATE_REUSED")
        self.assertIs(result["browser_launched"], False)
        self.assertEqual(state["last_attempt_utc"], result["started_utc"])
        self.assertEqual(state["last_result"], "ALREADY_CLAIMED_NO_ACTION")

    def test_the_reused_record_carries_the_balance_it_read(self):
        state = account(last_known_points=1470)
        result = manager.signed_today_reuse_result(
            state, 2, configured=True, enabled=True
        )
        self.assertEqual(result["known_points"], 1470)
        self.assertEqual(result["before_points"], 1470)
        self.assertEqual(result["after_points"], 1470)

    def test_the_reuse_timestamp_is_utc_and_to_the_second(self):
        result = manager.signed_today_reuse_result(
            account(), 2, configured=True, enabled=True
        )
        started = result["started_utc"]
        self.assertTrue(started.endswith("Z"), started)
        parsed = datetime.fromisoformat(started.replace("Z", "+00:00"))
        self.assertEqual(parsed.microsecond, 0)
        self.assertLess(
            abs((datetime.now(timezone.utc) - parsed).total_seconds()), 120
        )

    def test_the_state_stops_contradicting_itself(self):
        # The invariant the live state broke: an attempt can never be older than
        # the balance the account already holds.
        state = account()
        manager.signed_today_reuse_result(state, 2, configured=True, enabled=True)
        attempt = datetime.fromisoformat(state["last_attempt_utc"].replace("Z", "+00:00"))
        balance_read = datetime.fromisoformat(
            state["points_updated_utc"].replace("Z", "+00:00")
        )
        self.assertGreaterEqual(attempt, balance_read)

    def test_a_degraded_session_is_still_stamped(self):
        state = account(session_health="degraded")
        manager.signed_today_reuse_result(state, 2, configured=True, enabled=True)
        self.assertEqual(state["last_result"], "ALREADY_CLAIMED_NO_ACTION")
        self.assertEqual(state["session_health"], "degraded")


if __name__ == "__main__":
    unittest.main()
