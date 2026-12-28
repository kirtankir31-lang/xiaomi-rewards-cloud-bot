"""Tests for the HTTP claim step.

The write path has three promises that must never drift: it asks first, it
refuses without an explicit confirmation, and it never claims an account that
already reads as signed.
"""

import base64
import json
import os
import unittest
from unittest import mock

import claim_api
import claim_via_api


def _encoded(cookie_value="c-value"):
    state = {"cookies": [{"name": "cUserId", "value": cookie_value, "domain": ".mi.com", "path": "/"}]}
    return base64.b64encode(json.dumps(state).encode("utf-8")).decode("ascii")


def _payload(signed, streak=2, points=860):
    return {
        "errno": 0,
        "data": {
            "latestScore": points,
            "userInfo": {"points": points, "nickname": "do-not-report"},
            "userSign": {"hasSignedToday": signed, "signContinuousDay": streak},
        },
    }


class ClaimTests(unittest.TestCase):
    def _read(self, signed, points=860):
        body = json.dumps(_payload(signed, points=points)).encode()

        def fake_get(url, cookie_header):
            return {"http": 200, "body": body, "error": None}

        return fake_get

    def test_a_signed_account_is_never_claimed(self):
        with mock.patch.object(claim_api, "http_get", self._read(True)):
            with mock.patch.object(claim_via_api, "request") as claim_call:
                record = claim_via_api.claim_account(4, _encoded(), confirm=True)
        claim_call.assert_not_called()
        self.assertEqual(record["verdict"], "SKIPPED_ALREADY_SIGNED")

    def test_without_confirmation_nothing_is_sent(self):
        with mock.patch.object(claim_api, "http_get", self._read(False)):
            with mock.patch.object(claim_via_api, "request") as claim_call:
                record = claim_via_api.claim_account(2, _encoded(), confirm=False)
        claim_call.assert_not_called()
        self.assertEqual(record["verdict"], "WOULD_CLAIM_NOT_CONFIRMED")

    def test_a_claim_is_verified_by_reading_again(self):
        # First read: unsigned. After the claim: signed, wallet +10.
        sequence = iter(
            [self._read(False)(None, None), self._read(True, points=870)(None, None)]
        )

        def get_in_sequence(url, cookie_header):
            return next(sequence)

        with mock.patch.object(claim_api, "http_get", get_in_sequence):
            with mock.patch.object(
                claim_via_api,
                "request",
                lambda url, cookie, method, body=None: {
                    "http": 200,
                    "body": b'{"errno":0}',
                    "error": None,
                },
            ):
                record = claim_via_api.claim_account(2, _encoded(), confirm=True)
        self.assertEqual(record["verdict"], "CLAIMED_VERIFIED")
        self.assertEqual(record["points_delta"], 10)

    def test_an_unknown_path_stops_after_one_fallback(self):
        sends = []

        def fake_request(url, cookie_header, method, body=None):
            sends.append(method)
            return {"http": 404, "body": b"", "error": "HTTP Error 404"}

        with mock.patch.object(claim_api, "http_get", self._read(False)):
            with mock.patch.object(claim_via_api, "request", fake_request):
                record = claim_via_api.claim_account(2, _encoded(), confirm=True)
        self.assertEqual(sends, ["GET", "GET"])
        self.assertEqual(record["verdict"], "CLAIM_ENDPOINT_UNKNOWN")

    def test_a_server_error_is_not_retried_with_a_second_method(self):
        sends = []

        def fake_request(url, cookie_header, method, body=None):
            sends.append(method)
            return {"http": 500, "body": b"", "error": None}

        with mock.patch.object(claim_api, "http_get", self._read(False)):
            with mock.patch.object(claim_via_api, "request", fake_request):
                record = claim_via_api.claim_account(2, _encoded(), confirm=True)
        self.assertEqual(sends, ["GET"])
        self.assertEqual(record["verdict"], "CLAIM_NOT_VERIFIED")

    def test_a_200_with_an_errno_is_answered_with_the_other_method(self):
        sends = []
        bodies = []

        def fake_request(url, cookie_header, method, body=None):
            sends.append(method)
            bodies.append(body)
            rejected = b'{"errno":1010745100,"errmsg":""}'
            return {"http": 200, "body": rejected, "error": None}

        with mock.patch.object(claim_api, "http_get", self._read(False)):
            with mock.patch.object(claim_via_api, "request", fake_request):
                record = claim_via_api.claim_account(2, _encoded(), confirm=True)
        self.assertEqual(sends, ["GET", "GET"])
        self.assertEqual(bodies, [None, None])
        self.assertEqual(record["verdict"], "CLAIM_PATH_REJECTED")

    def test_the_first_request_is_the_page_named_sign_in_endpoint(self):
        urls = []

        def fake_request(url, cookie_header, method, body=None):
            urls.append((method, url, body))
            return {"http": 200, "body": b'{"errno":190000,"errmsg":""}', "error": None}

        with mock.patch.object(claim_api, "http_get", self._read(False)):
            with mock.patch.object(claim_via_api, "request", fake_request):
                claim_via_api.claim_account(2, _encoded(), confirm=True)
        method, url, body = urls[0]
        self.assertEqual(method, "GET")
        self.assertTrue(url.startswith("https://in-go.buy.mi.com/in/loyalty/signtoday"))
        self.assertIsNone(body)

    def test_the_daily_task_id_from_the_page_list_is_used_for_the_fallback(self):
        body = json.dumps(
            {
                "errno": 0,
                "data": [
                    {"id": 1, "type": 1, "name": "Shopping"},
                    {"id": 2, "type": 2, "name": "Daily check-ins"},
                ],
            }
        ).encode()

        def fake_get(url, cookie_header):
            if "tasklist" in url:
                return {"http": 200, "body": body, "error": None}
            return self._read(False)(url, cookie_header)

        urls = []

        def fake_request(url, cookie_header, method, body=None):
            urls.append(url)
            return {"http": 200, "body": b'{"errno":1010745100,"errmsg":""}', "error": None}

        with mock.patch.object(claim_api, "http_get", fake_get):
            with mock.patch.object(claim_via_api, "request", fake_request):
                record = claim_via_api.claim_account(2, _encoded(), confirm=True)
        self.assertEqual(urls[1], "https://in-go.buy.mi.com/in/tokens/task/complete?task_id=2")
        self.assertEqual(record["attempts"][1]["path"], "/in/tokens/task/complete")

    def test_an_already_signed_answer_is_taken_at_its_word(self):
        def fake_request(url, cookie_header, method, body=None):
            return {"http": 200, "body": b'{"errno":190000,"errmsg":""}', "error": None}

        with mock.patch.object(claim_api, "http_get", self._read(True)):
            with mock.patch.object(claim_via_api, "request", fake_request):
                record = claim_via_api.claim_account(2, _encoded(), confirm=True)
        self.assertEqual(record["verdict"], "SKIPPED_ALREADY_SIGNED")

    def test_the_report_names_paths_never_full_urls(self):
        def fake_request(url, cookie_header, method, body=None):
            return {"http": 200, "body": b'{"errno":190000}', "error": None}

        with mock.patch.object(claim_api, "http_get", self._read(False)):
            with mock.patch.object(claim_via_api, "request", fake_request):
                record = claim_via_api.claim_account(2, _encoded(), confirm=True)
        serialized = json.dumps(record)
        self.assertNotIn("?from=pc", serialized)

    def test_a_paused_account_is_not_claimed_even_if_named(self):
        env = {"ENABLE_DAILY_CLAIM_ACCOUNT3": "false"}
        with mock.patch.dict(os.environ, env), mock.patch.object(
            claim_api, "http_get", self._read(False)
        ):
            with mock.patch.object(claim_via_api, "request") as claim_call:
                report = claim_via_api.run({3}, True)
        claim_call.assert_not_called()
        self.assertEqual(report["accounts"][0]["verdict"], "SKIPPED_DISABLED")

    def test_a_missing_secret_is_named_and_never_claimed(self):
        record = claim_via_api.claim_account(7, "", confirm=True)
        self.assertEqual(record["verdict"], "NO_STORAGE_STATE")

    def test_the_report_carries_no_cookie_value_and_no_nickname(self):
        with mock.patch.object(claim_api, "http_get", self._read(True)):
            record = claim_via_api.claim_account(1, _encoded("sentinel-value"), confirm=True)
        serialized = json.dumps(record)
        self.assertNotIn("sentinel-value", serialized)
        self.assertNotIn("do-not-report", serialized)

    def test_only_named_accounts_are_touched(self):
        touched = []

        def fake_claim(account_id, encoded, confirm, **_):
            touched.append(account_id)
            return {"account": account_id, "verdict": "STUB"}

        with mock.patch.object(claim_via_api, "claim_account", fake_claim):
            report = claim_via_api.run({2, 4}, confirm=False)
        self.assertEqual(touched, [2, 4])
        self.assertEqual([r["account"] for r in report["accounts"]], [2, 4])

    def test_the_command_line_refuses_without_an_account_list(self):
        self.assertEqual(claim_via_api.main(["--only", ""]), 2)

    def test_the_default_is_read_only(self):
        # No --confirm on the command line means no claim is ever sent.
        self.assertEqual(claim_via_api.main(["--only", "2"]), 0)


def _paced_account(*, cadence, planned, signed_dates, balance=1000):
    """A stored account with a weekly plan, the shape the manager writes."""
    return {
        "label": "TEST",
        "last_known_points": balance,
        "weekly_pace": {
            "target_claims_per_week": cadence,
            "period_start_date": "2026-12-22",
            "planned_claim_dates": planned,
            "latest_balance": balance,
        },
        "xiaomi_signed_dates": signed_dates,
        "streak_memory": {"daily_records": {}},
    }


ALL_SEVEN = [f"2026-12-{day}" for day in range(22, 29)]


class PacePlanGateTests(unittest.TestCase):
    """The HTTPS claim must reduce and increase with the week, like the browser.

    2026-12-28: it ignored the plan completely and claimed every enabled account
    every day, so a 6-per-week plan was reported while 7 were spent.
    """

    def test_a_satisfied_week_is_a_pause_and_nothing_is_sent(self):
        # Six of the seven planned days are already proved, so the week is done.
        account = _paced_account(
            cadence=6, planned=ALL_SEVEN[:6], signed_dates=ALL_SEVEN[:6]
        )
        with mock.patch.object(claim_api, "http_get", ClaimTests()._read(False)):
            with mock.patch.object(claim_via_api, "request") as claim_call:
                record = claim_via_api.claim_account(
                    2, _encoded(), confirm=True, account_state=account
                )
        claim_call.assert_not_called()
        self.assertEqual(record["verdict"], "SKIPPED_PACE_PAUSE")
        self.assertEqual(record["pace"]["reason"], "WEEKLY_PACE_CADENCE_SATISFIED")
        self.assertEqual(record["pace"]["claims_per_week"], 6)

    def test_a_planned_day_still_claims(self):
        account = _paced_account(
            cadence=6, planned=ALL_SEVEN[:6], signed_dates=ALL_SEVEN[:1]
        )
        sequence = iter(
            [ClaimTests()._read(False)(None, None), ClaimTests()._read(True, points=870)(None, None)]
        )
        with mock.patch.object(claim_api, "http_get", lambda url, cookie: next(sequence)):
            with mock.patch.object(claim_via_api, "request") as claim_call:
                claim_call.return_value = {"http": 200, "body": _payload(0), "error": None}
                record = claim_via_api.claim_account(
                    2, _encoded(), confirm=True, account_state=account
                )
        claim_call.assert_called_once()
        self.assertEqual(record["verdict"], "CLAIMED_VERIFIED")
        self.assertEqual(record["pace"]["claims_per_week"], 6)

    def test_seven_a_week_still_claims_every_day(self):
        account = _paced_account(cadence=7, planned=ALL_SEVEN, signed_dates=ALL_SEVEN[:6])
        sequence = iter(
            [ClaimTests()._read(False)(None, None), ClaimTests()._read(True, points=870)(None, None)]
        )
        with mock.patch.object(claim_api, "http_get", lambda url, cookie: next(sequence)):
            with mock.patch.object(claim_via_api, "request") as claim_call:
                claim_call.return_value = {"http": 200, "body": _payload(0), "error": None}
                record = claim_via_api.claim_account(
                    2, _encoded(), confirm=True, account_state=account
                )
        claim_call.assert_called_once()
        self.assertEqual(record["verdict"], "CLAIMED_VERIFIED")

    def test_an_already_signed_account_still_wins_over_the_plan(self):
        account = _paced_account(cadence=7, planned=ALL_SEVEN, signed_dates=ALL_SEVEN)
        with mock.patch.object(claim_api, "http_get", ClaimTests()._read(True)):
            with mock.patch.object(claim_via_api, "request") as claim_call:
                record = claim_via_api.claim_account(
                    2, _encoded(), confirm=True, account_state=account
                )
        claim_call.assert_not_called()
        self.assertEqual(record["verdict"], "SKIPPED_ALREADY_SIGNED")

    def test_no_state_means_no_gate_and_yesterdays_behaviour(self):
        with mock.patch.object(claim_api, "http_get", ClaimTests()._read(False)):
            with mock.patch.object(claim_via_api, "request") as claim_call:
                claim_via_api.claim_account(2, _encoded(), confirm=False)
        claim_call.assert_not_called()

    def test_the_http_and_browser_decisions_are_one_function(self):
        import multi_account_manager
        import paced_claim_plan

        self.assertIs(
            multi_account_manager.adaptive_daily_claim_decision,
            paced_claim_plan.adaptive_daily_claim_decision,
        )


if __name__ == "__main__":
    unittest.main()
