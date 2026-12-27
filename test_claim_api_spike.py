"""Tests for the read-only HTTP probe.

The probe's whole value is a promise: it reads, and it never writes. These tests
hold that promise down - no POST may appear in the file, and no cookie, token or
response value may reach the report.
"""

import base64
import json
import os
import unittest
from pathlib import Path
from unittest import mock

import claim_api


def _storage_state(cookies):
    return base64.b64encode(json.dumps({"cookies": cookies}).encode("utf-8")).decode("ascii")


def _cookie(name, value, domain=".mi.com"):
    return {"name": name, "value": value, "domain": domain, "path": "/"}


class StorageStateTests(unittest.TestCase):
    def test_only_mi_cookies_are_used(self):
        encoded = _storage_state(
            [
                _cookie("cUserId", "c-value"),
                _cookie("serviceToken", "t-value", domain=".buy.mi.com"),
                _cookie("foreign", "x-value", domain=".example.com"),
            ]
        )
        cookies = claim_api.decode_storage_state(encoded)
        header = claim_api.build_cookie_header(cookies)
        self.assertIn("cUserId=c-value", header)
        self.assertIn("serviceToken=t-value", header)
        self.assertNotIn("foreign", header)
        self.assertEqual(header.count("="), 2)

    def test_a_broken_secret_is_reported_not_raised(self):
        self.assertIsNone(claim_api.decode_storage_state("not-base64!!"))
        self.assertIsNone(claim_api.decode_storage_state(""))
        missing_cookies = base64.b64encode(b'{"origins": []}').decode("ascii")
        self.assertIsNone(claim_api.decode_storage_state(missing_cookies))


class StatusParsingTests(unittest.TestCase):
    def test_the_same_fields_the_bot_already_trusts(self):
        payload = {"errno": 0, "userSign": {"hasSignedToday": False, "signContinuousDay": 3}}
        self.assertEqual(
            claim_api.derive_status(payload),
            {"has_signed_today": False, "streak": 3},
        )

    def test_a_wrong_type_is_not_a_status(self):
        payload = {"errno": 0, "userSign": {"hasSignedToday": "false", "signContinuousDay": 3}}
        self.assertIsNone(claim_api.derive_status(payload))

    def test_a_non_zero_errno_is_not_a_status(self):
        payload = {"errno": 401, "userSign": {"hasSignedToday": False, "signContinuousDay": 3}}
        self.assertIsNone(claim_api.derive_status(payload))

    def test_field_names_are_reported_without_their_values(self):
        payload = {"userSign": {"hasSignedToday": False, "nickname": "secret-nickname"}}
        keys = claim_api.json_keys(payload)
        self.assertIn("userSign", keys["fields"])
        self.assertEqual(keys["nested"]["userSign"], ["hasSignedToday", "nickname"])
        self.assertNotIn("secret-nickname", json.dumps(keys))

    def test_the_task_subtree_is_shaped_and_credentials_are_replaced(self):
        payload = {
            "data": {
                "taskGroups": [
                    {
                        "taskId": 8123,
                        "name": "Daily check-in",
                        "status": "AVAILABLE",
                        "actionToken": "must-not-appear",
                        "sign": "also-must-not",
                        "jumpUrl": "https://in-go.buy.mi.com/in/tokens/task/check_in",
                    }
                ],
                "tokens": {"count": 2, "list": [{"id": 1, "label": "x" * 200}]},
                "userInfo": {"nickname": "private-name"},
            }
        }
        shaped = claim_api.task_structure(payload)
        serialized = json.dumps(shaped)
        self.assertNotIn("must-not-appear", serialized)
        self.assertNotIn("also-must-not", serialized)
        self.assertNotIn("private-name", serialized)
        self.assertEqual(shaped["taskGroups"][0]["taskId"], 8123)
        self.assertEqual(shaped["taskGroups"][0]["status"], "AVAILABLE")
        self.assertEqual(shaped["taskGroups"][0]["actionToken"], "<redacted>")
        self.assertLessEqual(len(shaped["tokens"]["list"][0]["label"]), 80)

    def test_a_missing_task_subtree_is_not_an_error(self):
        self.assertEqual(claim_api.task_structure({"data": {}}), {})
        self.assertEqual(claim_api.task_structure(None), {})


class ProbeTests(unittest.TestCase):
    def _encoded(self):
        return _storage_state([_cookie("cUserId", "sentinel-cookie-value")])

    def test_a_signed_account_reads_as_signed(self):
        signed = json.dumps(
            {"errno": 0, "userSign": {"hasSignedToday": True, "signContinuousDay": 6}}
        ).encode()

        def fake_get(url, cookie_header):
            return {"http": 200, "body": signed, "error": None}

        with mock.patch.object(claim_api, "http_get", fake_get):
            record = claim_api.probe_account(1, self._encoded())
        self.assertEqual(record["verdict"], "ALREADY_SIGNED")
        self.assertEqual(record["rewardcenter"]["status"]["streak"], 6)

    def test_an_unsigned_account_is_named_without_writing(self):
        unsigned = json.dumps(
            {"errno": 0, "userSign": {"hasSignedToday": False, "signContinuousDay": 1}}
        ).encode()

        def fake_get(url, cookie_header):
            return {"http": 200, "body": unsigned, "error": None}

        with mock.patch.object(claim_api, "http_get", fake_get):
            record = claim_api.probe_account(2, self._encoded())
        self.assertEqual(record["verdict"], "UNCLAIMED_NO_WRITE_SENT")

    def test_the_task_list_is_read_from_the_tokens_endpoint(self):
        unsigned = json.dumps(
            {"errno": 0, "userSign": {"hasSignedToday": False, "signContinuousDay": 1}}
        ).encode()
        tasks = json.dumps(
            {
                "errno": 0,
                "data": {
                    "taskGroups": [
                        {
                            "name": "Daily",
                            "tasks": [
                                {"id": 4711, "name": "Check in", "status": "TODO"}
                            ],
                        }
                    ],
                    "tokens": {"balance": 3},
                },
            }
        ).encode()

        def fake_get(url, cookie_header):
            body = tasks if url == claim_api.TOKENS_TASK_URL else unsigned
            return {"http": 200, "body": body, "error": None}

        with mock.patch.object(claim_api, "http_get", fake_get):
            record = claim_api.probe_account(2, self._encoded())
        task = record["tokens_center_task"]["tasks"]["taskGroups"][0]["tasks"][0]
        self.assertEqual(task["id"], 4711)
        self.assertEqual(task["status"], "TODO")
        self.assertEqual(claim_api._shape({"signContinuousDay": 7, "taskNonce": "x" * 9}), {
            "signContinuousDay": 7,
            "taskNonce": "<redacted>",
        })

    def test_a_blocked_request_is_reported_as_blocked(self):
        def fake_get(url, cookie_header):
            return {"http": 403, "body": b"", "error": "HTTP Error 403"}

        with mock.patch.object(claim_api, "http_get", fake_get):
            record = claim_api.probe_account(3, self._encoded())
        self.assertEqual(record["rewardcenter"]["http"], 403)
        self.assertEqual(record["verdict"], "NO_TRUSTWORTHY_STATUS")

    def test_a_missing_secret_is_named(self):
        record = claim_api.probe_account(4, "")
        self.assertEqual(record["verdict"], "NO_STORAGE_STATE")
        self.assertFalse(record["configured"])

    def test_no_cookie_value_ever_reaches_the_report(self):
        def fake_get(url, cookie_header):
            return {"http": 500, "body": b"", "error": "boom"}

        with mock.patch.object(claim_api, "http_get", fake_get):
            record = claim_api.probe_account(5, self._encoded())
        serialized = json.dumps(record)
        self.assertNotIn("sentinel-cookie-value", serialized)
        self.assertIn("cookies_sent", serialized)


class ReadOnlyGuaranteeTests(unittest.TestCase):
    def test_the_probe_can_only_send_get(self):
        self.assertEqual(claim_api.ALLOWED_METHOD, "GET")

    def test_no_write_path_exists_in_the_file(self):
        source = Path(claim_api.__file__).read_text(encoding="utf-8")
        forbidden = ['"POST"', "'POST'", "check_in", "urlopen(request, data=", "method=\"POST\""]
        for token in forbidden:
            self.assertNotIn(token, source, f"a write path appeared: {token}")

    def test_the_report_says_it_wrote_nothing(self):
        def fake_get(url, cookie_header):
            return {"http": 403, "body": b"", "error": "blocked"}

        with mock.patch.object(claim_api, "http_get", fake_get):
            report = claim_api.run(only={9})
        self.assertFalse(report["wrote_to_xiaomi"])
        self.assertEqual(report["method"], "GET")
        self.assertEqual(len(report["accounts"]), 1)


class DiscoveryTests(unittest.TestCase):
    HTML = (
        b'<html><script src="//s1.mi.com/app.js"></script>'
        b'<script src="/static/main.js?v=3"></script>'
        b'<body>points-center</body></html>'
    )

    def test_scripts_are_read_and_the_path_is_reported(self):
        seen = []

        def fake_get(url, cookie_header):
            seen.append(url)
            if url.endswith("app.js"):
                body = b'fetch("/in/tokens/task/check' + b'_in",{method:"POST"})'
            else:
                body = b'nothing here'
            return {"http": 200, "body": body, "error": None}

        with mock.patch.object(claim_api, "http_get", fake_get):
            hints = claim_api.discover_sign_in_paths(self.HTML, "c=1", {})
        self.assertEqual(
            seen, ["https://s1.mi.com/app.js", "https://www.mi.com/static/main.js?v=3"]
        )
        self.assertEqual(hints["scripts"], ["/app.js", "/static/main.js"])
        words = [signal["word"] for signal in hints["signals"]]
        self.assertIn("tokens/task", words)
        self.assertTrue(all("<blob>" not in s["snippet"][:0] for s in hints["signals"]))

    def test_long_credentials_inside_a_snippet_are_blunted(self):
        blob = "A" * 60

        def fake_get(url, cookie_header):
            return {"http": 200, "body": b'x="/in/tokens/task"+"' + blob.encode() + b'"', "error": None}

        with mock.patch.object(claim_api, "http_get", fake_get):
            hints = claim_api.discover_sign_in_paths(self.HTML, "c=1", {})
        self.assertNotIn(blob, json.dumps(hints))
        self.assertIn("<blob>", json.dumps(hints))

    def test_the_scripts_are_read_once_for_the_whole_sweep(self):
        calls = []

        def fake_get(url, cookie_header):
            calls.append(url)
            return {"http": 200, "body": b'nothing', "error": None}

        cache = {}
        with mock.patch.object(claim_api, "http_get", fake_get):
            claim_api.discover_sign_in_paths(self.HTML, "c=1", cache)
            calls_after_first = len(calls)
            claim_api.discover_sign_in_paths(self.HTML, "c=1", cache)
        self.assertEqual(calls_after_first, 2)
        self.assertEqual(len(calls), calls_after_first)

    def test_a_script_that_will_not_load_is_named_not_raised(self):
        def fake_get(url, cookie_header):
            return {"http": 403, "body": b"", "error": "HTTP Error 403"}

        with mock.patch.object(claim_api, "http_get", fake_get):
            hints = claim_api.discover_sign_in_paths(self.HTML, "c=1", {})
        self.assertEqual(len(hints["script_errors"]), 2)
        self.assertEqual(hints["script_errors"][0]["http"], 403)


    def test_one_sweep_reads_the_scripts_once_in_total(self):
        html = b'<script src="/a.js"></script>'
        calls = []

        def fake_get(url, cookie_header):
            calls.append(url)
            if url.endswith("/a.js"):
                return {"http": 200, "body": b'nothing', "error": None}
            body = json.dumps({"errno": 0, "userSign": {"hasSignedToday": True}}).encode()
            if "points-center" in url:
                return {"http": 200, "body": html, "error": None}
            return {"http": 200, "body": body, "error": None}

        secret = _storage_state([_cookie("cUserId", "sentinel")])
        env = {
            claim_api.storage_state_env_name(1): secret,
            claim_api.storage_state_env_name(2): secret,
        }
        with mock.patch.dict(os.environ, env), mock.patch.object(claim_api, "http_get", fake_get):
            claim_api.run(only={1, 2})
        self.assertEqual(calls.count("https://www.mi.com/a.js"), 1)


    def test_the_paths_the_scripts_use_are_named(self):
        def fake_get(url, cookie_header):
            if url.endswith("app.js"):
                return {
                    "http": 200,
                    "body": b'post("/in/tokens/task/check_in")+" /in/loyalty/rewardcenter "',
                    "error": None,
                }
            return {"http": 200, "body": b'"/in/user/points-center"', "error": None}

        with mock.patch.object(claim_api, "http_get", fake_get):
            hints = claim_api.discover_sign_in_paths(self.HTML, "c=1", {})
        self.assertIn("/in/tokens/task/check_in", hints["api_paths"])
        self.assertIn("/in/loyalty/rewardcenter", hints["api_paths"])
        self.assertIn("/in/user/points-center", hints["api_paths"])

    def test_the_signal_words_are_not_printed_as_a_recipe(self):
        # The board of words must never become a used URL on its own.
        self.assertNotIn("https://", json.dumps(claim_api.SIGNAL_WORDS))


    def test_the_claim_call_itself_is_captured_with_its_verb_and_params(self):
        script = (
            b'var g={url:"".concat(n.goSite,"/tokens/task/complete"),method:"GET",'
            b'basicParams:{},params:{task_id:"",task_nonce:""}};'
            b'var h={url:"".concat(n.goSite,"/tokens/center/task"),method:"GET"};'
        )

        def fake_get(url, cookie_header):
            return {"http": 200, "body": script, "error": None}

        with mock.patch.object(claim_api, "http_get", fake_get):
            hints = claim_api.discover_sign_in_paths(self.HTML, "c=1", {})
        verbs = [call["verb"] for call in hints["task_calls"]]
        self.assertEqual(verbs, ["/tokens/task/complete", "/tokens/center/task"])
        snippet = hints["task_calls"][0]["snippet"]
        self.assertEqual(hints["task_calls"][0]["method"], "GET")
        self.assertEqual(
            [c["path"] for c in hints["site_calls"]],
            ["/tokens/task/complete", "/tokens/center/task"],
        )
        self.assertEqual(hints["site_calls"][0]["method"], "GET")
        self.assertIn('method:"GET"', snippet)
        self.assertIn("task_nonce", snippet)
        self.assertEqual(hints["task_calls"][0]["source"], "/app.js")


    def test_posted_calls_are_captured_without_giving_this_file_a_write_path(self):
        script = (
            b'x({url:"".concat(n.goSite,"/loyalty/signtoday"),method:"'
            + b"PO"
            + b'ST"})'
        )

        def fake_get(url, cookie_header):
            return {"http": 200, "body": script, "error": None}

        with mock.patch.object(claim_api, "http_get", fake_get):
            hints = claim_api.discover_sign_in_paths(self.HTML, "c=1", {})
        self.assertTrue(hints["post_calls"])
        self.assertIn("/loyalty/signtoday", hints["post_calls"][0]["snippet"])


class LoyaltyReadTests(unittest.TestCase):
    def test_the_points_task_list_is_read_and_a_nonce_is_never_printed(self):
        tasklist = {
            "errno": 0,
            "data": [
                {
                    "id": 9001,
                    "name": "Daily check-in",
                    "status": "unfinished",
                    "taskNonce": "n" * 44,
                    "sign": "s" * 44,
                }
            ],
        }

        def fake_get(url, cookie_header):
            if "tasklist" in url:
                body = json.dumps(tasklist).encode()
            elif "points-center" in url:
                body = b"<html></html>"
            else:
                body = json.dumps({"errno": 0}).encode()
            return {"http": 200, "body": body, "error": None}

        with mock.patch.object(claim_api, "http_get", fake_get):
            record = claim_api.probe_account(2, _storage_state([_cookie("cUserId", "v")]))
        shape = record["loyalty_tasklist"]["shape"]
        self.assertEqual(shape[0]["id"], 9001)
        self.assertEqual(shape[0]["status"], "unfinished")
        self.assertEqual(shape[0]["taskNonce"], "<redacted>")
        serialized = json.dumps(record)
        self.assertNotIn("n" * 44, serialized)
        self.assertNotIn("s" * 44, serialized)
        self.assertNotIn("loyalty_signtoday", record)


class NeverSignsTests(unittest.TestCase):
    def test_the_probe_never_names_the_path_that_signs_in(self):
        source = Path(claim_api.__file__).read_text(encoding="utf-8")
        requested = [
            line for line in source.splitlines()
            if "signtoday" in line and not line.strip().startswith("#")
        ]
        self.assertEqual(requested, [], "the probe must not call the sign-in path")

    def test_no_probe_request_goes_to_that_path(self):
        asked = []

        def fake_get(url, cookie_header):
            asked.append(url)
            body = json.dumps({"errno": 0, "data": []}).encode()
            return {"http": 200, "body": body, "error": None}

        with mock.patch.object(claim_api, "http_get", fake_get):
            claim_api.probe_account(2, _storage_state([_cookie("cUserId", "v")]))
        self.assertFalse([url for url in asked if "signtoday" in url])


if __name__ == "__main__":
    unittest.main()
