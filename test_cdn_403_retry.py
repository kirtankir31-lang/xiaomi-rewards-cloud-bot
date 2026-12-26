import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import claim
import multi_account_manager as mam


class FakeRequest:
    def __init__(self, url, redirected_from=None):
        self.url = url
        self.redirected_from = redirected_from


class FakeResponse:
    def __init__(self, status: int, request=None):
        self.status = status
        self.request = request


class FakeLocator:
    def __init__(self, text: str = "", count_val: int = 0):
        self._text = text
        self._count = count_val

    async def count(self):
        return self._count

    @property
    def first(self):
        return self

    async def inner_text(self, timeout=None):
        return self._text


class FakePage:
    def __init__(self, responses, body_texts, events_log, url=claim.TARGET_URL):
        self._responses = responses
        self._body_texts = body_texts
        self._events = events_log
        self.url = url
        self._listeners = {}
        self.goto_calls = 0

    def on(self, event, callback):
        self._listeners.setdefault(event, []).append(callback)

    async def goto(self, url, wait_until=None, timeout=None):
        if url == claim.AKAMAI_WARMUP_URL:
            # Warm-up navigations are recorded separately; they never consume a
            # scripted target response.
            self._events.setdefault("warmups", []).append(url)
            if getattr(self, "is_cookie_less_probe", False):
                self._events["probe_count"] = self._events.get("probe_count", 0) + 1
                return FakeResponse(self._events.get("probe_status", 200))
            warmup_error = self._events.get("warmup_error")
            if warmup_error is not None:
                raise warmup_error
            return FakeResponse(self._events.get("warmup_status", 200))
        idx = self._events["goto_count"]
        self._events["goto_count"] += 1
        self._events["timeline"].append(f"goto:{idx + 1}")
        self.goto_calls += 1
        status = self._responses[min(idx, len(self._responses) - 1)]
        if isinstance(status, Exception):
            raise status
        self._events["current_body"] = self._body_texts[min(idx, len(self._body_texts) - 1)]
        landed = self._events.get("landed")
        if landed:
            self.url = landed[min(idx, len(landed) - 1)]
        request = None
        chains = self._events.get("chains")
        if chains:
            for hop in chains[min(idx, len(chains) - 1)] or []:
                request = FakeRequest(hop, redirected_from=request)
        return FakeResponse(status, request=request)

    async def wait_for_load_state(self, state, timeout=None):
        return None

    async def wait_for_timeout(self, ms):
        return None

    async def evaluate(self, expression, *args, **kwargs):
        if "navigator.userAgent" in expression:
            return "Mozilla/5.0 Pixel 7 Mock"
        if "innerWidth" in expression:
            return {"width": 412, "height": 839, "dpr": 2.625}
        if "ontouchstart" in expression:
            return True
        if "maxTouchPoints" in expression:
            return 1
        return None

    async def screenshot(self, path=None, full_page=False):
        return None

    def locator(self, selector):
        if selector == "body":
            return FakeLocator(text=self._events.get("current_body", ""), count_val=1)
        return FakeLocator(text="", count_val=0)


class FakeContext:
    def __init__(self, idx, state_ref, page, events_log):
        self.idx = idx
        self.state_ref = state_ref
        self._page = page
        self._events = events_log
        self.closed = False

    async def new_page(self):
        return self._page

    async def close(self):
        self.closed = True
        self._events["timeline"].append(f"close_context:{self.idx}")


class FakeBrowser:
    def __init__(self, responses, body_texts, events_log):
        self._responses = responses
        self._body_texts = body_texts
        self._events = events_log
        self.contexts = []

    async def new_context(self, **kwargs):
        idx = len(self.contexts) + 1
        self._events["context_states"].append(kwargs.get("storage_state"))
        page = FakePage(self._responses, self._body_texts, self._events)
        page.is_cookie_less_probe = kwargs.get("storage_state") is None
        ctx = FakeContext(idx, kwargs.get("storage_state"), page, self._events)
        self.contexts.append(ctx)
        self._events["timeline"].append(f"new_context:{idx}")
        return ctx

    async def close(self):
        return None


class FakeChromium:
    def __init__(self, browser):
        self._browser = browser
        self.calls = []

    async def launch(self, headless=True, **kwargs):
        self.calls.append((headless, kwargs.get("channel")))
        # A runner can be missing the requested browser; that must fall back.
        error = getattr(self._browser, "channel_error", None)
        if kwargs.get("channel") and error is not None:
            raise error
        return self._browser


class FakePlaywright:
    def __init__(self, browser):
        self.chromium = FakeChromium(browser)
        self.devices = {"Pixel 7": {"viewport": {"width": 412, "height": 839}}}

    async def start(self):
        return self

    async def stop(self):
        return None


class FakeAsyncPlaywright:
    def __init__(self, pw):
        self._pw = pw

    async def start(self):
        return self._pw


def _run_claim_main(
    responses,
    body_texts,
    balance="500",
    post_balance="510",
    claim_state="AVAILABLE",
    inspect_error=None,
    state_obj=None,
    warmup_error=None,
    chains=None,
    landed=None,
    probe_status=None,
    dispatch_result=None,
):
    events = {"goto_count": 0, "timeline": [], "context_states": [], "current_body": ""}
    if probe_status is not None:
        events["probe_status"] = probe_status
    if state_obj is None:
        state_obj = {"cookies": [{"name": "c", "value": "v", "domain": ".mi.com", "path": "/"}]}
    if warmup_error is not None:
        events["warmup_error"] = warmup_error
    if chains is not None:
        events["chains"] = chains
    if landed is not None:
        events["landed"] = landed
    browser = FakeBrowser(responses, body_texts, events)
    pw = FakePlaywright(browser)

    call_state = {"bal_calls": 0}

    async def fake_balance(_page):
        call_state["bal_calls"] += 1
        if responses[min(events["goto_count"] - 1, len(responses) - 1)] == 403:
            return None
        return balance if call_state["bal_calls"] == 1 else post_balance

    async def fake_inspect(_page):
        if inspect_error is not None:
            raise inspect_error
        if responses[min(events["goto_count"] - 1, len(responses) - 1)] == 403:
            return "UNKNOWN", None, "Widget missing"
        return claim_state, object(), "Daily fire ready"

    async def fake_dispatch(*args, **kwargs):
        if dispatch_result is not None:
            return dispatch_result, ["Mock gate result."], None
        if kwargs.get("claim_state") == "UNKNOWN":
            return "BALANCE_UNAVAILABLE_HOLD", ["Mock hold: balance unavailable."], None
        return "CLICK_DISPATCHED", ["Mock click dispatched."], claim.VERIFIED_DAILY_FIRE_SELECTOR

    async def fake_api(_page, refresh=False):
        return None

    async def fake_sleep(_seconds):
        events["timeline"].append("sleep")

    async def fake_send_tg(_msg):
        return True

    with tempfile.TemporaryDirectory() as tmpdir:
        artifacts = Path(tmpdir)
        with (
            mock.patch.object(claim, "ARTIFACTS", artifacts),
            mock.patch.object(claim, "BOT_MODE", "claim"),
            mock.patch.object(claim, "ENABLE_DAILY_CLAIM", True),
            mock.patch.object(claim, "automation_runtime_authorized", return_value=True),
            mock.patch.object(claim, "adaptive_controller_enabled", return_value=False),
            mock.patch.object(claim, "load_storage_state", return_value=state_obj),
            mock.patch.object(claim, "async_playwright", return_value=FakeAsyncPlaywright(pw)),
            mock.patch.object(claim, "get_points_balance", side_effect=fake_balance),
            mock.patch.object(claim, "inspect_daily_fire_state", side_effect=fake_inspect),
            mock.patch.object(claim, "dispatch_claim_gate", side_effect=fake_dispatch),
            mock.patch.object(claim, "fetch_rewardcenter_api_status", side_effect=fake_api),
            mock.patch.object(claim, "install_rewardcenter_api_capture", return_value=None),
            mock.patch.object(claim, "should_send_telegram_notification", return_value=False),
            mock.patch.object(claim, "send_telegram", side_effect=fake_send_tg),
            mock.patch.object(claim.asyncio, "sleep", side_effect=fake_sleep),
            mock.patch.dict(os.environ, {}, clear=False),
        ):
            exit_code = asyncio.run(claim.main(exit_on_finish=False))
        diag = (artifacts / "diagnostic.txt").read_text(encoding="utf-8")
    return exit_code, diag, events, state_obj, browser


class TestCdn403Retry(unittest.TestCase):
    def test_attempt1_200_single_goto_unchanged_details(self):
        exit_code, diag, events, _, _ = _run_claim_main([200], ["Mi Points 500"])
        self.assertEqual(exit_code, 0)
        self.assertEqual(events["goto_count"], 1)
        self.assertIn("result=DAILY_CLAIM_VERIFIED_POINTS_INCREASED", diag)
        self.assertIn("HTTP status: 200", diag)
        self.assertNotIn("attempt 1", diag)
        self.assertNotIn("attempt 2", diag)

    def test_attempt1_403_attempt2_200_succeeds_in_fresh_context(self):
        exit_code, diag, events, state_obj, browser = _run_claim_main(
            [403, 200],
            ["Access Denied Reference #18.9d40b17.1797967808.1cb710a1", "Mi Points 500"],
        )
        self.assertEqual(exit_code, 0)
        self.assertEqual(events["goto_count"], 2)
        self.assertIn("HTTP status (attempt 1): 403", diag)
        self.assertIn("HTTP status (attempt 2): 200", diag)
        self.assertIn("result=DAILY_CLAIM_VERIFIED_POINTS_INCREASED", diag)
        self.assertNotIn("CDN_ACCESS_DENIED_403", diag)

        # Second context rebuilt from original state AFTER first context closed
        self.assertEqual(len(events["context_states"]), 2)
        self.assertIs(events["context_states"][0], state_obj)
        self.assertIs(events["context_states"][1], state_obj)
        self.assertTrue(browser.contexts[0].closed)
        self.assertLess(
            events["timeline"].index("close_context:1"),
            events["timeline"].index("goto:2"),
        )

    def test_403_then_403_with_reference_records_cdn_access_denied(self):
        ref = "Reference #18.486d3e17.1798077684.372508c"
        exit_code, diag, events, _, _ = _run_claim_main(
            [403, 403],
            [f"Access Denied\n{ref}", f"Access Denied\n{ref}"],
        )
        self.assertEqual(exit_code, 0)
        self.assertEqual(events["goto_count"], 2)
        self.assertIn("result=CDN_ACCESS_DENIED_403", diag)
        self.assertIn(ref, diag)

    def test_403_then_403_without_reference_still_cdn_access_denied(self):
        exit_code, diag, events, _, _ = _run_claim_main(
            [403, 403],
            ["Access Denied", "Access Denied"],
        )
        self.assertEqual(exit_code, 0)
        self.assertEqual(events["goto_count"], 2)
        self.assertIn("result=CDN_ACCESS_DENIED_403", diag)
        self.assertNotIn("Akamai block reference: None", diag)

    def test_200_page_with_access_denied_text_not_converted(self):
        exit_code, diag, events, _, _ = _run_claim_main(
            [200],
            ["Access Denied Reference #18.486d3e17.1798077684.372508c"],
            balance=None,
            claim_state="UNKNOWN",
        )
        self.assertEqual(events["goto_count"], 1)
        self.assertNotIn("result=CDN_ACCESS_DENIED_403", diag)

    def test_manager_session_health_and_issue_alert_for_cdn_403(self):
        account_state = {
            "session_health": "healthy",
            "consecutive_failures": 1,
        }
        mam.update_account_session_health(
            account_state, "CDN_ACCESS_DENIED_403", "2026-12-24T10:00:00+05:30"
        )
        self.assertEqual(account_state["last_cdn_block_at"], "2026-12-24T10:00:00+05:30")
        self.assertEqual(account_state["consecutive_failures"], 1)
        self.assertEqual(account_state["session_health"], "healthy")
        self.assertIn("CDN_ACCESS_DENIED_403", mam.FAILURE_RESULTS)

        issues = mam.collect_manager_issues(
            [{"account_id": 3, "configured": True, "result": "CDN_ACCESS_DENIED_403"}],
            {"accounts": {"3": account_state}},
        )
        self.assertEqual(len(issues), 1)
        self.assertIn("Akamai 403", issues[0]["action"])
        self.assertNotIn("balance unavailable", issues[0]["action"].lower())

    def test_403_then_second_goto_timeout_records_cdn_access_denied_and_preserves_health(self):
        exit_code, diag, events, _, _ = _run_claim_main(
            [403, TimeoutError("second goto timed out")],
            ["Access Denied", ""],
        )
        self.assertEqual(exit_code, 0)
        self.assertEqual(events["goto_count"], 2)
        self.assertIn("result=CDN_ACCESS_DENIED_403", diag)
        self.assertNotIn("result=ERROR", diag)

        account_state = {
            "session_health": "healthy",
            "consecutive_failures": 2,
        }
        mam.update_account_session_health(
            account_state, "CDN_ACCESS_DENIED_403", "2026-12-24T10:30:00+05:30"
        )
        self.assertEqual(account_state["consecutive_failures"], 2)
        self.assertEqual(account_state["session_health"], "healthy")

    def test_403_then_200_then_unrelated_crash_stays_error(self):
        exit_code, diag, events, _, _ = _run_claim_main(
            [403, 200],
            ["Access Denied", "Mi Points 500"],
            inspect_error=RuntimeError("unrelated post-load crash"),
        )
        self.assertEqual(exit_code, 1)
        self.assertEqual(events["goto_count"], 2)
        self.assertIn("result=ERROR", diag)
        self.assertNotIn("result=CDN_ACCESS_DENIED_403", diag)


class TestAkamaiTicketCookies(unittest.TestCase):
    def test_drops_only_akamai_ticket_cookies(self):
        state = {
            "cookies": [
                {"name": "cUserId", "value": "keep", "domain": ".mi.com", "path": "/"},
                {"name": "_abck", "value": "stale", "domain": ".mi.com", "path": "/"},
                {"name": "bm_sz", "value": "stale", "domain": ".mi.com", "path": "/"},
                {"name": "ak_bmsc", "value": "stale", "domain": "m.store.mi.com", "path": "/"},
                {"name": "serviceToken", "value": "keep", "domain": ".mi.com", "path": "/"},
            ],
            "origins": [],
        }
        sanitized, dropped = claim.sanitize_storage_state(state)
        self.assertEqual(dropped, ["_abck", "bm_sz", "ak_bmsc"])
        self.assertEqual([c["name"] for c in sanitized["cookies"]], ["cUserId", "serviceToken"])
        self.assertEqual(sanitized["origins"], [])

    def test_leaves_state_untouched_when_no_ticket_present(self):
        state = {"cookies": [{"name": "cUserId", "value": "keep"}]}
        sanitized, dropped = claim.sanitize_storage_state(state)
        self.assertEqual(dropped, [])
        self.assertIs(sanitized, state)

    def test_does_not_mutate_the_stored_state(self):
        state = {"cookies": [{"name": "_abck", "value": "stale"}, {"name": "cUserId", "value": "keep"}]}
        claim.sanitize_storage_state(state)
        self.assertEqual([c["name"] for c in state["cookies"]], ["_abck", "cUserId"])

    def test_tolerates_missing_or_malformed_cookies(self):
        for state in ({}, {"cookies": None}, {"cookies": ["not-a-dict"]}, None):
            sanitized, dropped = claim.sanitize_storage_state(state)
            self.assertEqual(dropped, [])

    def test_claim_run_uses_sanitized_state_in_the_browser_context(self):
        state = {
            "cookies": [
                {"name": "cUserId", "value": "keep", "domain": ".mi.com", "path": "/"},
                {"name": "_abck", "value": "stale", "domain": ".mi.com", "path": "/"},
            ]
        }
        exit_code, diag, events, _, _ = _run_claim_main(
            [200], ["Mi Points 500"], state_obj=state
        )
        self.assertEqual(exit_code, 0)
        passed = [c["name"] for c in events["context_states"][0]["cookies"]]
        self.assertEqual(passed, ["cUserId"])
        self.assertIn("Akamai ticket cookies dropped: _abck", diag)
        self.assertEqual([c["name"] for c in state["cookies"]], ["cUserId", "_abck"])


class TestEdgeWarmUp(unittest.TestCase):
    def test_warm_up_precedes_the_target_page(self):
        exit_code, diag, events, _, _ = _run_claim_main([200], ["Mi Points 500"])
        self.assertEqual(exit_code, 0)
        self.assertEqual(events.get("warmups"), [claim.AKAMAI_WARMUP_URL])
        self.assertEqual(events["goto_count"], 1)
        self.assertIn("Edge warm-up status: 200", diag)

    def test_each_attempt_gets_its_own_warm_up(self):
        exit_code, diag, events, _, _ = _run_claim_main(
            [403, 200], ["Access Denied", "Mi Points 500"]
        )
        self.assertEqual(exit_code, 0)
        self.assertEqual(len(events.get("warmups", [])), 2)
        self.assertEqual(events["goto_count"], 2)

    def test_warm_up_failure_is_recorded_and_never_fails_the_run(self):
        exit_code, diag, events, _, _ = _run_claim_main(
            [200], ["Mi Points 500"], warmup_error=TimeoutError("warm-up timed out")
        )
        self.assertEqual(exit_code, 0)
        self.assertIn("Edge warm-up failed: TimeoutError", diag)
        self.assertIn("result=DAILY_CLAIM_VERIFIED_POINTS_INCREASED", diag)


class TestLandingChain(unittest.TestCase):
    def test_records_the_full_redirect_chain(self):
        chain = [
            "https://www.mi.com/in/user/points-center",
            "https://account.mi.com/fe/service/login?callback=secret",
            "http://store.mi.com/in/login/callback?sign=SECRET",
        ]
        exit_code, diag, events, _, _ = _run_claim_main(
            [403, 200],
            ["Access Denied Reference #18.9d40b17.1.1", "Mi Points 500"],
            chains=[chain, ["https://m.store.mi.com/in/user/points-center"]],
        )
        self.assertEqual(exit_code, 0)
        self.assertIn("Landing chain (attempt 1, 3 hops)", diag)
        self.assertIn("https://www.mi.com/in/user/points-center", diag)
        self.assertIn("http://store.mi.com/in/login/callback", diag)
        self.assertIn("Plain-http hop present in attempt 1: yes", diag)
        self.assertNotIn("SECRET", diag)
        self.assertNotIn("?sign=", diag)

    def test_clean_chain_reports_no_plain_http_hop(self):
        exit_code, diag, events, _, _ = _run_claim_main(
            [200],
            ["Mi Points 500"],
            chains=[["https://www.mi.com/in/user/points-center"]],
        )
        self.assertEqual(exit_code, 0)
        self.assertIn("Landing chain (attempt 1, 1 hop)", diag)
        self.assertNotIn("Plain-http hop present", diag)

    def test_plain_http_landing_is_requested_again_over_https(self):
        exit_code, diag, events, _, _ = _run_claim_main(
            [403, 200],
            ["Access Denied", "Mi Points 500"],
            landed=[
                "http://www.mi.com/in/user/points-center",
                "https://www.mi.com/in/user/points-center",
            ],
        )
        self.assertEqual(exit_code, 0)
        self.assertIn(
            "Plain-http landing upgraded: http://www.mi.com/in/user/points-center"
            " -> https://www.mi.com/in/user/points-center",
            diag,
        )
        self.assertIn("HTTP status: 200", diag)
        self.assertEqual(events["goto_count"], 2)

    def test_https_landing_is_left_alone(self):
        exit_code, diag, events, _, _ = _run_claim_main([200], ["Mi Points 500"])
        self.assertEqual(exit_code, 0)
        self.assertNotIn("Plain-http landing upgraded", diag)
        self.assertEqual(events["goto_count"], 1)

    def test_successful_plain_http_landing_is_not_re_requested(self):
        # The upgrade is a 403 rescue only; a working navigation is never touched.
        exit_code, diag, events, _, _ = _run_claim_main(
            [200],
            ["Mi Points 500"],
            landed=["http://www.mi.com/in/user/points-center"],
        )
        self.assertEqual(exit_code, 0)
        self.assertNotIn("Plain-http landing upgraded", diag)
        self.assertEqual(events["goto_count"], 1)

    def test_failed_upgrade_keeps_the_original_response(self):
        exit_code, diag, events, _, _ = _run_claim_main(
            [403, TimeoutError("upgrade timed out")],
            ["Access Denied", ""],
            landed=["http://store.mi.com/in/login/callback"],
        )
        self.assertIn("Plain-http upgrade failed: TimeoutError", diag)
        self.assertIn("result=CDN_ACCESS_DENIED_403", diag)


class TestEdgeDenyProbe(unittest.TestCase):
    """A denied page must be named as a deny, and probed once to find the cause."""

    def test_uncertain_gate_on_a_403_is_reported_as_edge_block(self):
        # The denied page has no sign-in widget, so the gate reports
        # CLAIM_STATE_UNCERTAIN. That label hid three real 403s in run #118.
        exit_code, diag, events, _, _ = _run_claim_main(
            [403, 403],
            ["Access Denied Reference #18.4d6d3e17.1798263091.3f169cd"] * 2,
            dispatch_result="CLAIM_STATE_UNCERTAIN",
        )
        self.assertIn("result=CDN_ACCESS_DENIED_403", diag)
        self.assertNotIn("result=CLAIM_STATE_UNCERTAIN", diag)

    def test_uncertain_gate_on_a_served_page_is_left_alone(self):
        # No 403 was observed, so uncertainty keeps its own name.
        exit_code, diag, events, _, _ = _run_claim_main(
            [200],
            ["Mi Points 500"],
            claim_state="UNKNOWN",
            dispatch_result="CLAIM_STATE_UNCERTAIN",
        )
        self.assertIn("result=CLAIM_STATE_UNCERTAIN", diag)
        self.assertNotIn("CDN_ACCESS_DENIED_403", diag)

    def test_probe_runs_once_after_two_refusals(self):
        exit_code, diag, events, _, _ = _run_claim_main(
            [403, 403],
            ["Access Denied"] * 2,
            probe_status=200,
        )
        self.assertEqual(events["probe_count"], 1)
        self.assertIn("Cookie-less edge probe (no cookies sent): 200", diag)
        self.assertIn("stored cookies are what the edge refuses", diag)
        # The probe is a third request, but it never becomes a third claim attempt.
        self.assertEqual(events["goto_count"], 2)

    def test_probe_says_the_address_is_refused_when_it_is_also_denied(self):
        exit_code, diag, events, _, _ = _run_claim_main(
            [403, 403],
            ["Access Denied"] * 2,
            probe_status=403,
        )
        self.assertEqual(events["probe_count"], 1)
        self.assertIn("Cookie-less edge probe (no cookies sent): 403", diag)
        self.assertIn("the stored session is not the cause", diag)
        self.assertIn("result=CDN_ACCESS_DENIED_403", diag)

    def test_probe_carries_no_cookies(self):
        exit_code, diag, events, _, _ = _run_claim_main(
            [403, 403],
            ["Access Denied"] * 2,
            probe_status=200,
        )
        self.assertIsNone(events["context_states"][-1])

    def test_no_probe_when_the_second_attempt_succeeds(self):
        exit_code, diag, events, _, _ = _run_claim_main(
            [403, 200],
            ["Access Denied", "Mi Points 500"],
        )
        self.assertEqual(events.get("probe_count", 0), 0)
        self.assertNotIn("Cookie-less edge probe", diag)

    def test_no_probe_on_a_first_attempt_success(self):
        exit_code, diag, events, _, _ = _run_claim_main([200], ["Mi Points 500"])
        self.assertEqual(events.get("probe_count", 0), 0)
        self.assertNotIn("Cookie-less edge probe", diag)


class TestBrowserChannel(unittest.TestCase):
    """The client is under test, so the run must say which client it used."""

    @staticmethod
    def _env(value):
        env = {k: v for k, v in os.environ.items() if k != claim.BROWSER_CHANNEL_ENV}
        if value is not None:
            env[claim.BROWSER_CHANNEL_ENV] = value
        return env

    def test_chrome_is_resolved(self):
        with mock.patch.dict(os.environ, self._env("chrome"), clear=True):
            self.assertEqual(claim.resolve_browser_channel(), "chrome")

    def test_case_and_padding_are_tolerated(self):
        with mock.patch.dict(os.environ, self._env("  CHROME "), clear=True):
            self.assertEqual(claim.resolve_browser_channel(), "chrome")

    def test_bundled_and_unknown_values_keep_the_bundled_build(self):
        for value in ("bundled", "chromium", "firefox", "", "   "):
            with mock.patch.dict(os.environ, self._env(value), clear=True):
                self.assertIsNone(claim.resolve_browser_channel(), value)

    def test_missing_variable_keeps_the_bundled_build(self):
        with mock.patch.dict(os.environ, self._env(None), clear=True):
            self.assertIsNone(claim.resolve_browser_channel())

    def _launch(self, value, channel_error=None):
        events = {"goto_count": 0, "timeline": [], "context_states": [], "current_body": ""}
        browser = FakeBrowser([200], ["Mi Points 500"], events)
        browser.channel_error = channel_error
        pw = FakePlaywright(browser)
        details = []
        with mock.patch.dict(os.environ, self._env(value), clear=True):
            got = asyncio.run(claim.launch_browser(pw, details))
        return got, details, pw.chromium.calls

    def test_requested_chrome_is_launched(self):
        (got, channel), details, calls = self._launch("chrome")
        self.assertIsNotNone(got)
        self.assertEqual(channel, "chrome")
        self.assertEqual(calls, [(True, "chrome")])
        self.assertEqual(details, ["Browser channel: chrome (installed browser)"])

    def test_missing_chrome_falls_back_instead_of_failing(self):
        (got, channel), details, calls = self._launch(
            "chrome", channel_error=RuntimeError("no chrome")
        )
        self.assertIsNotNone(got)
        self.assertEqual(channel, "bundled")
        self.assertEqual(calls, [(True, "chrome"), (True, None)])
        self.assertIn("Browser channel chrome unavailable (RuntimeError)", details[0])
        self.assertEqual(details[-1], "Browser channel: bundled Chromium")

    def test_no_request_launches_the_bundled_build(self):
        (got, channel), details, calls = self._launch(None)
        self.assertIsNotNone(got)
        self.assertEqual(channel, "bundled")
        self.assertEqual(calls, [(True, None)])
        self.assertEqual(details, ["Browser channel: bundled Chromium"])

    def test_diagnostic_records_which_browser_ran(self):
        # The artifact cannot be read from every machine, so the client that ran
        # is also a machine-readable field the manager keeps in the state file.
        for value, expected in (("", "bundled"), ("chrome", "chrome")):
            with mock.patch.dict(os.environ, {claim.BROWSER_CHANNEL_ENV: value}):
                exit_code, diag, events, _, _ = _run_claim_main([200], ["Mi Points 500"])
            self.assertIn(f"browser_channel={expected}", diag)
            self.assertIn("Browser channel:", diag)


if __name__ == "__main__":
    unittest.main()
