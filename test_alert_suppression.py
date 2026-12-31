"""A diagnostic run must never page the owner about an account.

Written for 31 December 2026. A test dispatch (run 52965446541) died on its
browser step and sent "VIMAL (A7) — Claim or session check failed", while
VIMAL's own record said `session_health: healthy`, `last_exit_code: 0` and a
balance of 560 that never moved. A diagnostic run cannot claim anything, so its
failures are evidence about the runner, not about the owner's points.
"""

from __future__ import annotations

import inspect
import unittest
from unittest.mock import patch

import multi_account_manager as manager


def failing_result(account_id: int = 7) -> dict:
    """A record shaped like the one the crashed diagnostic run produced."""
    return {
        "account_id": account_id,
        "configured": True,
        "enabled": True,
        "result": "ERROR_PLAYWRIGHT_TIMEOUT",
        "exit_code": 1,
    }


def logged_out_result(account_id: int = 7) -> dict:
    """An issue that must stay loud in every mode: the session itself is gone."""
    return {
        "account_id": account_id,
        "configured": True,
        "enabled": True,
        "result": "LOGIN_REQUIRED",
    }


class DiagnosticRunAlertTests(unittest.TestCase):
    def test_a_diagnostic_run_sends_no_alert(self):
        state = {"accounts": {"7": {"session_health": "healthy"}}}
        with patch.object(manager, "send_telegram", return_value=True) as send:
            self.assertFalse(
                manager.send_manager_issue_alerts(
                    [failing_result()], state, allow_alerts=False
                )
            )
            send.assert_not_called()

    def test_a_suppressed_diagnostic_leaves_the_issue_state_alone(self):
        # If a diagnostic run wrote the fingerprint, the next real claim run
        # would treat the issue as already reported and stay silent.
        state = {"accounts": {"7": {"session_health": "healthy"}}}
        with patch.object(manager, "send_telegram", return_value=True):
            manager.send_manager_issue_alerts(
                [failing_result()], state, allow_alerts=False
            )
        self.assertNotIn("telegram_issue_state", state)

    def test_a_claim_run_still_alerts_about_a_dead_session(self):
        state = {"accounts": {"7": {"manual_reauth_required": True}}}
        with patch.object(manager, "send_telegram", return_value=True) as send:
            self.assertTrue(
                manager.send_manager_issue_alerts(
                    [logged_out_result()], state, allow_alerts=True
                )
            )
            send.assert_called_once()
            self.assertIn("VIMAL (A7) — Session logged out", send.call_args.args[0])

    def test_a_suppressed_diagnostic_does_not_silence_the_next_claim_run(self):
        state = {"accounts": {"7": {"manual_reauth_required": True}}}
        with patch.object(manager, "send_telegram", return_value=True) as send:
            manager.send_manager_issue_alerts(
                [failing_result()], state, allow_alerts=False
            )
            self.assertTrue(
                manager.send_manager_issue_alerts(
                    [logged_out_result()], state, allow_alerts=True
                )
            )
            send.assert_called_once()

    def test_the_default_still_alerts(self):
        # Every existing caller that never passes the flag keeps its behaviour.
        state = {"accounts": {"7": {"manual_reauth_required": True}}}
        with patch.object(manager, "send_telegram", return_value=True) as send:
            self.assertTrue(manager.send_manager_issue_alerts([logged_out_result()], state))
            send.assert_called_once()


class AlertWiringTests(unittest.TestCase):
    def test_only_a_claim_run_may_alert(self):
        source = inspect.getsource(manager.main)
        self.assertIn('allow_alerts=(mode == "claim")', source)


if __name__ == "__main__":
    unittest.main()
