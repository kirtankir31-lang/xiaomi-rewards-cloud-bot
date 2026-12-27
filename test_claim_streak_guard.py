import asyncio
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import claim
from claim import (
    AVAILABILITY_LABEL_SELECTOR,
    POINTS_BALANCE_SELECTOR,
    SIGNIN_STREAK_SELECTOR,
    SIGNIN_WIDGET_SELECTOR,
    TARGET_URL,
    VERIFIED_DAILY_FIRE_SELECTOR,
    adaptive_account_claim_gate,
    adaptive_claims_release_authorized,
    adaptive_controller_enabled,
    adaptive_expected_balance_gate,
    adaptive_wallet_capacity_claim_gate,
    expected_daily_fire_credit_from_validated_status,
    paced_claim_safety_decision,
    should_send_telegram_notification,
    target_balance_claim_decision,
)


def status(*, streak, has_signed_today=False, http=200):
    return {
        "http": http,
        "errno": 0,
        "errmsg": "",
        "userSign": {
            "hasSignedToday": has_signed_today,
            "signContinuousDay": streak,
        },
    }


class PacedClaimSafetyTests(unittest.TestCase):


    def test_balance_delta_only_classifies_manual_claim_vs_other_xiaomi_credits(self):
        cases = (
            (700, 710, "EXACT_PLUS_10_LIKELY_MANUAL_CLAIM_CHECK_LIVE_BUTTON"),
            (700, 705, "POSITIVE_BALANCE_INCREASE_CHECK_LIVE_BUTTON"),
            (700, 737, "POSITIVE_BALANCE_INCREASE_CHECK_LIVE_BUTTON"),
            (700, 749, "POSITIVE_BALANCE_INCREASE_CHECK_LIVE_BUTTON"),
            (700, 927, "POSITIVE_BALANCE_INCREASE_CHECK_LIVE_BUTTON"),
            (700, 700, "BALANCE_SNAPSHOT_MATCH"),
            (700, 690, "BALANCE_SNAPSHOT_MISMATCH_REQUIRES_RECONCILIATION"),
            (None, 710, "BALANCE_EXPECTATION_UNAVAILABLE_HOLD"),
            ("", 710, "BALANCE_EXPECTATION_UNAVAILABLE_HOLD"),
            ("abc", 710, "BALANCE_EXPECTATION_UNAVAILABLE_HOLD"),
            (-5, 710, "BALANCE_EXPECTATION_UNAVAILABLE_HOLD"),
            (True, 710, "BALANCE_EXPECTATION_UNAVAILABLE_HOLD"),
            (700, None, "BALANCE_UNAVAILABLE_HOLD"),
            (700, "", "BALANCE_UNAVAILABLE_HOLD"),
            (700, "abc", "BALANCE_UNAVAILABLE_HOLD"),
            (700, -1, "BALANCE_UNAVAILABLE_HOLD"),
            (700, False, "BALANCE_UNAVAILABLE_HOLD"),
        )
        for expected, observed, result in cases:
            with self.subTest(expected=expected, observed=observed):
                self.assertEqual(
                    adaptive_expected_balance_gate(
                        controller_enabled=True,
                        expected_balance=expected,
                        observed_balance=observed,
                    ),
                    result,
                )
        self.assertEqual(
            adaptive_expected_balance_gate(
                controller_enabled=False,
                expected_balance=None,
                observed_balance=710,
            ),
            "LEGACY_CONTROLLER_NOT_GATED",
        )


    def test_expected_reward_uses_fresh_seventh_day_status(self):
        self.assertEqual(expected_daily_fire_credit_from_validated_status({"has_signed_today": False, "streak": 6}), 110)
        self.assertEqual(expected_daily_fire_credit_from_validated_status({"has_signed_today": False, "streak": 5}), 10)
        self.assertEqual(expected_daily_fire_credit_from_validated_status({"has_signed_today": False, "streak": 0}), 10)

    def test_expected_reward_is_unknown_for_signed_or_invalid_status(self):
        self.assertIsNone(expected_daily_fire_credit_from_validated_status({"has_signed_today": True, "streak": 6}))
        self.assertIsNone(expected_daily_fire_credit_from_validated_status({"has_signed_today": False, "streak": 8}))
        self.assertIsNone(expected_daily_fire_credit_from_validated_status(None))

    def test_adaptive_claim_release_gate_requires_owner_and_terms_confirmation(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(adaptive_claims_release_authorized())
            os.environ["XIAOMI_ADAPTIVE_CLAIMS_RELEASED"] = "true"
            self.assertFalse(adaptive_claims_release_authorized())
            os.environ["XIAOMI_AUTOMATION_TERMS_CONFIRMED"] = "true"
            self.assertTrue(adaptive_claims_release_authorized())
            os.environ["XIAOMI_ADAPTIVE_CLAIMS_RELEASED"] = "false"
            self.assertFalse(adaptive_claims_release_authorized())

        self.assertFalse(adaptive_claims_release_authorized("true", "false"))
        self.assertFalse(adaptive_claims_release_authorized("false", "true"))
        self.assertTrue(adaptive_claims_release_authorized("true", "true"))
    def test_adaptive_controller_release_gate_is_independent_of_point_credit_budget(self):
        self.assertEqual(
            adaptive_account_claim_gate(
                controller_enabled=True,
                global_release=False,
                annual_budget_allowed=True,
                observed_balance=100,
            ),
            "ADAPTIVE_CLAIMS_RELEASE_GATE_CLOSED",
        )
        self.assertEqual(
            adaptive_account_claim_gate(
                controller_enabled=True,
                global_release=True,
                annual_budget_allowed=False,
                observed_balance=5000,
            ),
            "CLAIM_ACTION_ALLOWED",
        )
        self.assertEqual(
            adaptive_account_claim_gate(
                controller_enabled=True,
                global_release=True,
                annual_budget_allowed=True,
                observed_balance=100,
            ),
            "CLAIM_ACTION_ALLOWED",
        )

    def test_full_wallet_does_not_suppress_daily_claim_action(self):
        for balance in ("5000", "5,000", "5,100", "4990"):
            self.assertEqual(target_balance_claim_decision(balance, 5000), "CLAIM_ACTION_ALLOWED")
        self.assertEqual(target_balance_claim_decision(None, 5000), "BALANCE_UNAVAILABLE_HOLD")
        self.assertEqual(target_balance_claim_decision("not-a-number", 5000), "BALANCE_UNAVAILABLE_HOLD")

    def test_wallet_capacity_warning_does_not_mean_the_checkin_must_be_skipped(self):
        self.assertEqual(
            adaptive_wallet_capacity_claim_gate(
                controller_enabled=True,
                observed_balance=5000,
                wallet_reserve_points="110",
                expected_credit_points=10,
            ),
            "WALLET_CREDIT_MAY_LAPSE",
        )
        self.assertEqual(
            adaptive_wallet_capacity_claim_gate(
                controller_enabled=True,
                observed_balance=4890,
                wallet_reserve_points="110",
                expected_credit_points=10,
            ),
            "WALLET_CAPACITY_AVAILABLE",
        )
        self.assertEqual(
            adaptive_wallet_capacity_claim_gate(
                controller_enabled=True,
                observed_balance=4000,
                wallet_reserve_points=None,
                expected_credit_points=10,
            ),
            "WALLET_CAPACITY_AVAILABLE",
        )
        self.assertEqual(
            adaptive_wallet_capacity_claim_gate(
                controller_enabled=True,
                observed_balance=None,
                wallet_reserve_points="110",
                expected_credit_points=10,
            ),
            "WALLET_CAPACITY_UNAVAILABLE_HOLD",
        )


    def test_legacy_child_does_not_inherit_adaptive_release_gate_by_default(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(adaptive_controller_enabled())
        self.assertEqual(
            adaptive_account_claim_gate(
                controller_enabled=False,
                global_release=False,
                annual_budget_allowed=False,
                observed_balance=None,
            ),
            "LEGACY_CONTROLLER_NOT_GATED",
        )

    def test_claim_script_allows_daily_checkin_at_and_above_target(self):
        self.assertEqual(target_balance_claim_decision("5000", 5000), "CLAIM_ACTION_ALLOWED")
        self.assertEqual(target_balance_claim_decision("5,100", 5000), "CLAIM_ACTION_ALLOWED")
        self.assertEqual(target_balance_claim_decision("4990", 5000), "CLAIM_ACTION_ALLOWED")
        self.assertEqual(target_balance_claim_decision(None, 5000), "BALANCE_UNAVAILABLE_HOLD")
        self.assertEqual(target_balance_claim_decision("not-a-number", 5000), "BALANCE_UNAVAILABLE_HOLD")

    def test_slow_plan_holds_before_creating_sixth_consecutive_day(self):
        self.assertEqual(
            paced_claim_safety_decision(
                status(streak=5),
                allow_sixth_consecutive_claim=False,
                require_live_status=True,
            ),
            "SIXTH_CONSECUTIVE_CLAIM_HELD_FOR_SLOW_PACE",
        )

    def test_maximum_plan_can_continue_the_seven_day_streak(self):
        self.assertEqual(
            paced_claim_safety_decision(
                status(streak=5),
                allow_sixth_consecutive_claim=True,
                require_live_status=True,
            ),
            "STREAK_SAFE_FOR_SCHEDULED_CLAIM",
        )

    def test_paced_guard_accepts_its_own_normalized_validated_status(self):
        # This is the exact shape returned by validate_rewardcenter_api_status
        # and then passed by the runtime into paced_claim_safety_decision.
        self.assertEqual(
            paced_claim_safety_decision(
                {"has_signed_today": False, "streak": 2},
                allow_sixth_consecutive_claim=False,
                require_live_status=True,
            ),
            "STREAK_SAFE_FOR_SCHEDULED_CLAIM",
        )
        self.assertEqual(
            paced_claim_safety_decision(
                {"has_signed_today": False, "streak": 6},
                allow_sixth_consecutive_claim=False,
                require_live_status=True,
            ),
            "PROTECT_SEVENTH_DAY_BONUS",
        )
        self.assertEqual(
            paced_claim_safety_decision(
                {"has_signed_today": True, "streak": 2},
                allow_sixth_consecutive_claim=False,
                require_live_status=True,
            ),
            "XIAOMI_ALREADY_SIGNED_TODAY",
        )

    def test_malformed_normalized_status_still_fails_closed(self):
        for invalid in (
            {"has_signed_today": "false", "streak": 2},
            {"has_signed_today": False, "streak": 8},
            {"has_signed_today": False, "streak": True},
            {"has_signed_today": False, "streak": 2, "extra": "unexpected"},
        ):
            with self.subTest(invalid=invalid):
                self.assertEqual(
                    paced_claim_safety_decision(
                        invalid,
                        allow_sixth_consecutive_claim=False,
                        require_live_status=True,
                    ),
                    "LIVE_STREAK_STATUS_UNAVAILABLE_HOLD",
                )

    def test_day_six_requires_full_remaining_170_segment_budget(self):
        self.assertEqual(
            paced_claim_safety_decision(
                status(streak=5),
                allow_sixth_consecutive_claim=True,
                require_live_status=True,
                seventh_day_commitment_budget_allowed=False,
            ),
            "SEVENTH_DAY_COMMITMENT_BUDGET_UNAVAILABLE_HOLD",
        )
        self.assertEqual(
            paced_claim_safety_decision(
                status(streak=5),
                allow_sixth_consecutive_claim=True,
                require_live_status=True,
                seventh_day_commitment_budget_allowed=True,
            ),
            "STREAK_SAFE_FOR_SCHEDULED_CLAIM",
        )

    def test_unknown_streak_needs_seventh_day_commitment_reserve_for_maximum_plan(self):
        self.assertEqual(
            paced_claim_safety_decision(
                None,
                allow_sixth_consecutive_claim=True,
                require_live_status=False,
                seventh_day_commitment_budget_allowed=False,
            ),
            "SEVENTH_DAY_COMMITMENT_BUDGET_UNAVAILABLE_HOLD",
        )
        self.assertEqual(
            paced_claim_safety_decision(
                None,
                allow_sixth_consecutive_claim=True,
                require_live_status=False,
                seventh_day_commitment_budget_allowed=True,
            ),
            "ALLOW_UNKNOWN_STREAK_FOR_MAXIMUM_PLAN",
        )

    def test_manager_suppresses_per_account_success_notices_but_keeps_failure_alerts(self):
        notification_env = {
            "TELEGRAM_NOTIFY_SUCCESS": "false",
            "TELEGRAM_NOTIFY_FAILURES": "true",
            "TELEGRAM_NOTIFY_ALREADY_CLAIMED": "false",
        }
        with patch.dict(os.environ, notification_env, clear=False), patch.object(claim, "BOT_MODE", "claim"):
            self.assertFalse(
                should_send_telegram_notification("DAILY_CLAIM_VERIFIED_POINTS_INCREASED")
            )
            self.assertFalse(
                should_send_telegram_notification("DAILY_CLAIM_UI_CONFIRMED")
            )
            self.assertTrue(should_send_telegram_notification("LOGIN_REQUIRED"))
            self.assertTrue(should_send_telegram_notification("ERROR"))
            self.assertFalse(should_send_telegram_notification("ALREADY_CLAIMED_NO_ACTION"))
            self.assertTrue(should_send_telegram_notification("ERROR", startup_failure=True))

        with patch.dict(os.environ, {"TELEGRAM_NOTIFY_SUCCESS": "true"}, clear=False):
            self.assertTrue(
                should_send_telegram_notification("DAILY_CLAIM_VERIFIED_POINTS_INCREASED")
            )

        with patch.dict(os.environ, {"TELEGRAM_NOTIFY_DIAGNOSTIC": "false"}, clear=False), patch.object(claim, "BOT_MODE", "diagnostic"):
            self.assertFalse(should_send_telegram_notification("DIAGNOSTIC_ONLY"))
        with patch.dict(os.environ, {"TELEGRAM_NOTIFY_DIAGNOSTIC": "true"}, clear=False), patch.object(claim, "BOT_MODE", "diagnostic"):
            self.assertTrue(should_send_telegram_notification("DIAGNOSTIC_ONLY"))

    def test_day_six_budget_hold_is_quiet_and_does_not_spam_telegram(self):
        self.assertFalse(
            should_send_telegram_notification(
                "SEVENTH_DAY_COMMITMENT_BUDGET_UNAVAILABLE_HOLD"
            )
        )

    def test_mandatory_day_seven_does_not_need_a_new_120_point_commitment(self):
        self.assertEqual(
            paced_claim_safety_decision(
                status(streak=6),
                allow_sixth_consecutive_claim=True,
                require_live_status=True,
                seventh_day_commitment_budget_allowed=False,
            ),
            "PROTECT_SEVENTH_DAY_BONUS",
        )

    def test_seventh_day_is_always_allowed_even_on_a_slow_plan(self):
        self.assertEqual(
            paced_claim_safety_decision(
                status(streak=6),
                allow_sixth_consecutive_claim=False,
                require_live_status=True,
            ),
            "PROTECT_SEVENTH_DAY_BONUS",
        )

    def test_xiaomi_already_signed_today_never_clicks_again(self):
        self.assertEqual(
            paced_claim_safety_decision(
                status(streak=6, has_signed_today=True),
                allow_sixth_consecutive_claim=False,
                require_live_status=True,
            ),
            "XIAOMI_ALREADY_SIGNED_TODAY",
        )

    def test_stale_persisted_seventh_day_override_requires_live_confirmation(self):
        self.assertEqual(
            paced_claim_safety_decision(
                status(streak=7),
                allow_sixth_consecutive_claim=False,
                require_live_status=True,
                force_seventh_day_claim=True,
            ),
            "STALE_SEVENTH_DAY_OVERRIDE_CANCELLED",
        )
        self.assertEqual(
            paced_claim_safety_decision(
                status(streak=6),
                allow_sixth_consecutive_claim=False,
                require_live_status=True,
                force_seventh_day_claim=True,
            ),
            "PROTECT_SEVENTH_DAY_BONUS",
        )

    def test_unverified_forced_seventh_day_does_not_click(self):
        self.assertEqual(
            paced_claim_safety_decision(
                None,
                allow_sixth_consecutive_claim=False,
                require_live_status=False,
                force_seventh_day_claim=True,
            ),
            "LIVE_STREAK_STATUS_UNAVAILABLE_HOLD",
        )

    def test_missing_live_status_holds_slow_plan_but_allows_maximum_plan(self):
        self.assertEqual(
            paced_claim_safety_decision(
                None,
                allow_sixth_consecutive_claim=False,
                require_live_status=True,
            ),
            "LIVE_STREAK_STATUS_UNAVAILABLE_HOLD",
        )
        self.assertEqual(
            paced_claim_safety_decision(
                None,
                allow_sixth_consecutive_claim=True,
                require_live_status=True,
            ),
            "ALLOW_UNKNOWN_STREAK_FOR_MAXIMUM_PLAN",
        )

    def test_malformed_or_unverified_api_status_fails_closed_for_slow_plan(self):
        for invalid in (
            {},
            status(streak=8),
            status(streak=True),
            status(streak=2, http=503),
            {
                "http": 200,
                "errno": 0,
                "errmsg": "",
                "userSign": {"hasSignedToday": "false", "signContinuousDay": 2},
            },
        ):
            with self.subTest(invalid=invalid):
                self.assertEqual(
                    paced_claim_safety_decision(
                        invalid,
                        allow_sixth_consecutive_claim=False,
                        require_live_status=True,
                    ),
                    "LIVE_STREAK_STATUS_UNAVAILABLE_HOLD",
                )


class _FakeElement:
    def __init__(self, text="", *, visible=True, enabled=True, on_click=None):
        self._text = text
        self._visible = visible
        self._enabled = enabled
        self._on_click = on_click
        self.clicked_count = 0

    async def inner_text(self, timeout=None):
        return self._text() if callable(self._text) else self._text

    async def is_visible(self):
        return self._visible

    async def is_enabled(self):
        return self._enabled

    async def bounding_box(self, timeout=None):
        return {"x": 100.0, "y": 200.0, "width": 44.0, "height": 44.0}

    async def evaluate(self, script):
        if "animationPlayState" in script:
            return "paused"
        return ""

    async def click(self, timeout=None):
        self.clicked_count += 1
        if self._on_click is not None:
            self._on_click()


class _FakeLocator:
    def __init__(self, items):
        self._items = items

    async def count(self):
        return len(self._items() if callable(self._items) else self._items)

    @property
    def first(self):
        resolved = self._items() if callable(self._items) else self._items
        return resolved[0]

    def nth(self, idx):
        resolved = self._items() if callable(self._items) else self._items
        return resolved[idx]

    async def inner_text(self, timeout=None):
        return await self.first.inner_text(timeout=timeout)


class _FakeResponse:
    def __init__(self, url, status_code=200, payload=None):
        self.url = url
        self.status = status_code
        self._payload = payload

    async def json(self):
        return self._payload


class _FakePage:
    def __init__(
        self,
        *,
        balances,
        api_payload,
        streak_text="2/7",
        claimed_ui=False,
        unknown_ui=False,
        body_text="Points Center",
        on_click=None,
    ):
        self.url = TARGET_URL
        self._handlers = {}
        self._balances = list(balances)
        self._balance_idx = 0
        self._api_payload = api_payload
        self._streak_text = streak_text
        self._claimed_ui = claimed_ui
        self._unknown_ui = unknown_ui
        self._body_text = body_text
        self.fire_button = _FakeElement(visible=not unknown_ui, enabled=True, on_click=on_click)

    def on(self, event_name, handler):
        # Playwright keeps every registered listener; mirror that so a second
        # "response" listener cannot silently replace the first one.
        self._handlers.setdefault(event_name, []).append(handler)

    def _emit_rewardcenter(self):
        if self._api_payload is None:
            return
        response = _FakeResponse(
            "https://m.store.mi.com/in/loyalty/rewardcenter",
            status_code=200,
            payload=self._api_payload,
        )
        for handler in self._handlers.get("response", []):
            handler(response)

    async def goto(self, url, wait_until=None, timeout=None):
        self._emit_rewardcenter()
        return _FakeResponse(url, status_code=200)

    async def reload(self, wait_until=None, timeout=None):
        self._emit_rewardcenter()
        return _FakeResponse(self.url, status_code=200)

    async def wait_for_load_state(self, state, timeout=None):
        return None

    async def wait_for_timeout(self, ms):
        return None

    async def add_style_tag(self, content=None):
        return None

    async def screenshot(self, path=None, full_page=False):
        return None

    async def evaluate(self, script):
        if "navigator.userAgent" in script:
            return "MockMobileUA"
        if "window.innerWidth" in script:
            return {"width": 412, "height": 915, "dpr": 2.625}
        if "ontouchstart" in script:
            return True
        if "maxTouchPoints" in script:
            return 5
        return None

    def _next_balance_elements(self):
        if not self._balances:
            return []
        idx = min(self._balance_idx, len(self._balances) - 1)
        val = self._balances[idx]
        self._balance_idx += 1
        if val is None:
            return []
        return [_FakeElement(text=str(val), visible=True)]

    def locator(self, selector):
        if selector == "body":
            return _FakeLocator([_FakeElement(text=self._body_text, visible=True)])
        if selector == POINTS_BALANCE_SELECTOR:
            return _FakeLocator(self._next_balance_elements())
        if selector == SIGNIN_WIDGET_SELECTOR:
            txt = "Checked in today" if self._claimed_ui else f"{self._streak_text}"
            return _FakeLocator([_FakeElement(text=txt, visible=True)])
        if selector == SIGNIN_STREAK_SELECTOR:
            if self._unknown_ui:
                return _FakeLocator([])
            return _FakeLocator([_FakeElement(text=self._streak_text, visible=True)])
        if selector == AVAILABILITY_LABEL_SELECTOR:
            if self._claimed_ui or self._unknown_ui:
                return _FakeLocator([])
            return _FakeLocator([_FakeElement(text="Tap to collect", visible=True)])
        if selector == VERIFIED_DAILY_FIRE_SELECTOR:
            if self._unknown_ui or self._claimed_ui:
                return _FakeLocator([])
            return _FakeLocator([self.fire_button])
        return _FakeLocator([])


class _FakeContext:
    def __init__(self, page):
        self._page = page

    async def new_page(self):
        return self._page

    async def close(self):
        return None


class _FakeBrowser:
    def __init__(self, page):
        self._page = page

    async def new_context(self, **kwargs):
        return _FakeContext(self._page)

    async def close(self):
        return None


class _FakeChromium:
    def __init__(self, page):
        self._page = page

    async def launch(self, headless=True):
        return _FakeBrowser(self._page)


class _FakePlaywrightRuntime:
    def __init__(self, page):
        self.devices = {"Pixel 7": {}}
        self.chromium = _FakeChromium(page)

    async def stop(self):
        return None


class _FakeAsyncPlaywrightStarter:
    def __init__(self, page):
        self._runtime = _FakePlaywrightRuntime(page)

    async def start(self):
        return self._runtime


class ClaimFlowIntegrationTests(unittest.TestCase):
    def _run_claim_flow(
        self,
        *,
        expected_balance,
        balances,
        api_payload,
        streak_text="2/7",
        claimed_ui=False,
        unknown_ui=False,
        bot_mode="claim",
        enable_daily_claim=True,
        release_authorized=True,
        allow_sixth=False,
        require_live_status=True,
        force_seventh=False,
        seventh_commitment_budget=False,
        click_adds_points=10,
    ):
        page_holder = {}

        def on_click():
            if click_adds_points and page_holder.get("page"):
                p = page_holder["page"]
                current = int(p._balances[min(p._balance_idx - 1, len(p._balances) - 1)])
                p._balances.append(str(current + click_adds_points))

        page = _FakePage(
            balances=balances,
            api_payload=api_payload,
            streak_text=streak_text,
            claimed_ui=claimed_ui,
            unknown_ui=unknown_ui,
            on_click=on_click,
        )
        page_holder["page"] = page

        env = {
            "XIAOMI_AUTOMATION_ENABLED": "true",
            "XIAOMI_AUTOMATION_TERMS_CONFIRMED": "true" if release_authorized else "false",
            "XIAOMI_ADAPTIVE_CONTROLLER": "true",
            "XIAOMI_ADAPTIVE_CLAIMS_RELEASED": "true" if release_authorized else "false",
            "XIAOMI_ACCOUNT_ANNUAL_BUDGET_ALLOWED": "true",
            "XIAOMI_ACCOUNT_WALLET_RESERVE_POINTS": "110",
            "XIAOMI_ACCOUNT_SEVENTH_DAY_COMMITMENT_BUDGET_ALLOWED": (
                "true" if seventh_commitment_budget else "false"
            ),
            "TELEGRAM_BOT_TOKEN": "",
            "TELEGRAM_CHAT_ID": "",
        }
        if expected_balance is not None:
            env["XIAOMI_ACCOUNT_EXPECTED_BALANCE_POINTS"] = str(expected_balance)

        async def _noop_telegram(*args, **kwargs):
            return None

        with tempfile.TemporaryDirectory() as tmp:
            artifacts = Path(tmp)
            with patch.dict(os.environ, env, clear=True), \
                 patch.object(claim, "ARTIFACTS", artifacts), \
                 patch.object(claim, "BOT_MODE", bot_mode), \
                 patch.object(claim, "ENABLE_DAILY_CLAIM", enable_daily_claim), \
                 patch.object(claim, "CLAIM_BUTTON_SELECTOR", VERIFIED_DAILY_FIRE_SELECTOR), \
                 patch.object(claim, "ALLOW_SIXTH_CONSECUTIVE_CLAIM", allow_sixth), \
                 patch.object(claim, "REQUIRE_LIVE_REWARDCENTER_STATUS_FOR_PACED_CLAIM", require_live_status), \
                 patch.object(claim, "FORCE_SEVENTH_DAY_CLAIM", force_seventh), \
                 patch.object(claim, "load_storage_state", return_value={"cookies": [], "origins": []}), \
                 patch.object(claim, "send_telegram", side_effect=_noop_telegram), \
                 patch.object(claim, "async_playwright", return_value=_FakeAsyncPlaywrightStarter(page)):
                exit_code = asyncio.run(claim.main(exit_on_finish=False))
            diag = (artifacts / "diagnostic.txt").read_text(encoding="utf-8")

        parsed = {}
        for line in diag.splitlines():
            if "=" in line and not line.startswith("---"):
                k, v = line.split("=", 1)
                parsed[k] = v
        return exit_code, parsed, page.fire_button.clicked_count

    def test_1_no_balance_change_claims_normally_on_scheduled_day(self):
        code, diag, clicks = self._run_claim_flow(
            expected_balance="700",
            balances=["700", "700"],
            api_payload=status(streak=2, has_signed_today=False),
            streak_text="2/7",
        )
        self.assertEqual(code, 0)
        self.assertEqual(clicks, 1)
        self.assertEqual(diag["balance_snapshot_gate"], "BALANCE_SNAPSHOT_MATCH")
        self.assertEqual(diag["result"], "DAILY_CLAIM_VERIFIED_POINTS_INCREASED")
        self.assertEqual(diag["after_points"], "710")

    def test_2_exact_plus_10_with_already_claimed_returns_already_claimed_no_action(self):
        code, diag, clicks = self._run_claim_flow(
            expected_balance="700",
            balances=["710"],
            api_payload=status(streak=3, has_signed_today=True),
            streak_text="3/7",
            claimed_ui=True,
        )
        self.assertEqual(code, 0)
        self.assertEqual(clicks, 0)
        self.assertEqual(
            diag["balance_snapshot_gate"],
            "EXACT_PLUS_10_LIKELY_MANUAL_CLAIM_CHECK_LIVE_BUTTON",
        )
        self.assertEqual(diag["result"], "ALREADY_CLAIMED_NO_ACTION")

    def test_3_exact_plus_10_with_unclaimed_live_status_clicks_when_plan_allows(self):
        code, diag, clicks = self._run_claim_flow(
            expected_balance="700",
            balances=["710", "710"],
            api_payload=status(streak=2, has_signed_today=False),
            streak_text="2/7",
        )
        self.assertEqual(code, 0)
        self.assertEqual(clicks, 1)
        self.assertEqual(
            diag["balance_snapshot_gate"],
            "EXACT_PLUS_10_LIKELY_MANUAL_CLAIM_CHECK_LIVE_BUTTON",
        )
        self.assertEqual(diag["result"], "DAILY_CLAIM_VERIFIED_POINTS_INCREASED")

    def test_4_negative_balance_change_holds_and_never_clicks(self):
        code, diag, clicks = self._run_claim_flow(
            expected_balance="700",
            balances=["690", "690"],
            api_payload=status(streak=2, has_signed_today=False),
            streak_text="2/7",
        )
        self.assertEqual(code, 0)
        self.assertEqual(clicks, 0)
        self.assertEqual(
            diag["balance_snapshot_gate"],
            "BALANCE_SNAPSHOT_MISMATCH_REQUIRES_RECONCILIATION",
        )
        self.assertEqual(diag["result"], "BALANCE_SNAPSHOT_MISMATCH_REQUIRES_RECONCILIATION")

    def test_5_missing_or_invalid_expected_balance_fails_closed(self):
        for bad_expected in (None, "", "bad-num", "-1"):
            with self.subTest(expected_balance=bad_expected):
                code, diag, clicks = self._run_claim_flow(
                    expected_balance=bad_expected,
                    balances=["700", "700"],
                    api_payload=status(streak=2, has_signed_today=False),
                    streak_text="2/7",
                )
                self.assertEqual(code, 0)
                self.assertEqual(clicks, 0)
                self.assertEqual(diag["result"], "BALANCE_EXPECTATION_UNAVAILABLE_HOLD")

    def test_6_missing_or_unreadable_live_balance_fails_closed(self):
        for bad_live in (None, "", "not-a-number"):
            with self.subTest(observed_balance=bad_live):
                code, diag, clicks = self._run_claim_flow(
                    expected_balance="700",
                    balances=[bad_live],
                    api_payload=status(streak=2, has_signed_today=False),
                    streak_text="2/7",
                )
                self.assertEqual(code, 0)
                self.assertEqual(clicks, 0)
                self.assertEqual(diag["result"], "BALANCE_UNAVAILABLE_HOLD")

        async def _negative_balance(_page):
            return "-10"

        with patch.object(claim, "get_points_balance", side_effect=_negative_balance):
            code_neg, diag_neg, clicks_neg = self._run_claim_flow(
                expected_balance="700",
                balances=["700"],
                api_payload=status(streak=2, has_signed_today=False),
                streak_text="2/7",
            )
        self.assertEqual(code_neg, 0)
        self.assertEqual(clicks_neg, 0)
        self.assertEqual(diag_neg["result"], "BALANCE_UNAVAILABLE_HOLD")

    def test_7_ambiguous_ui_or_missing_live_status_under_slow_pace_fails_closed(self):
        code_ui, diag_ui, clicks_ui = self._run_claim_flow(
            expected_balance="700",
            balances=["710"],
            api_payload=status(streak=2, has_signed_today=False),
            unknown_ui=True,
        )
        self.assertEqual(code_ui, 1)
        self.assertEqual(clicks_ui, 0)
        self.assertEqual(diag_ui["result"], "CLAIM_STATE_UNCERTAIN")

        code_api, diag_api, clicks_api = self._run_claim_flow(
            expected_balance="700",
            balances=["737"],
            api_payload=None,
            allow_sixth=False,
            require_live_status=True,
        )
        self.assertEqual(code_api, 0)
        self.assertEqual(clicks_api, 0)
        self.assertEqual(diag_api["result"], "LIVE_STREAK_STATUS_UNAVAILABLE_HOLD")

    def test_8_other_positive_increases_click_on_scheduled_day(self):
        for delta in (5, 37, 49, 227):
            with self.subTest(delta=delta):
                obs = 700 + delta
                code, diag, clicks = self._run_claim_flow(
                    expected_balance="700",
                    balances=[str(obs), str(obs)],
                    api_payload=status(streak=2, has_signed_today=False),
                    streak_text="2/7",
                )
                self.assertEqual(code, 0)
                self.assertEqual(clicks, 1)
                self.assertEqual(
                    diag["balance_snapshot_gate"],
                    "POSITIVE_BALANCE_INCREASE_CHECK_LIVE_BUTTON",
                )
                self.assertEqual(diag["result"], "DAILY_CLAIM_VERIFIED_POINTS_INCREASED")
                self.assertEqual(diag["after_points"], str(obs + 10))

    def test_9_positive_increase_on_unscheduled_wait_day_does_not_click(self):
        code, diag, clicks = self._run_claim_flow(
            expected_balance="700",
            balances=["737"],
            api_payload=status(streak=2, has_signed_today=False),
            bot_mode="diagnostic",
            enable_daily_claim=True,
        )
        self.assertEqual(code, 0)
        self.assertEqual(clicks, 0)
        self.assertEqual(diag["result"], "DIAGNOSTIC_ONLY")

        import multi_account_manager as manager
        from datetime import date

        today = date(2026, 12, 7)
        account_state = {
            "last_known_points": 737,
            "weekly_pace": {
                "target_claims_per_week": 1,
                "period_start_date": "2026-12-07",
                "next_review_date": "2026-12-14",
                "planned_claim_dates": ["2026-12-13"],
            },
        }
        should_claim, reason, _ = manager.adaptive_daily_claim_decision(account_state, today)
        self.assertFalse(should_claim)
        self.assertEqual(reason, "WAIT_FOR_WEEKLY_PACE_CADENCE")

    def test_10_other_positive_increase_with_already_signed_today_no_action(self):
        code, diag, clicks = self._run_claim_flow(
            expected_balance="700",
            balances=["737"],
            api_payload=status(streak=3, has_signed_today=True),
            streak_text="3/7",
            claimed_ui=True,
        )
        self.assertEqual(code, 0)
        self.assertEqual(clicks, 0)
        self.assertEqual(
            diag["balance_snapshot_gate"],
            "POSITIVE_BALANCE_INCREASE_CHECK_LIVE_BUTTON",
        )
        self.assertEqual(diag["result"], "ALREADY_CLAIMED_NO_ACTION")

    def test_11_same_run_pre_click_balance_change_is_held(self):
        code, diag, clicks = self._run_claim_flow(
            expected_balance="700",
            balances=["737", "727"],
            api_payload=status(streak=2, has_signed_today=False),
            streak_text="2/7",
        )
        self.assertEqual(code, 0)
        self.assertEqual(clicks, 0)
        self.assertEqual(diag["result"], "BALANCE_SNAPSHOT_CHANGED_BEFORE_CLICK_HOLD")
        self.assertEqual(diag["after_points"], "727")

    def test_12_disabled_claim_or_closed_release_never_clicks(self):
        code_disabled, diag_disabled, clicks_disabled = self._run_claim_flow(
            expected_balance="700",
            balances=["710"],
            api_payload=status(streak=2, has_signed_today=False),
            enable_daily_claim=False,
        )
        self.assertEqual(code_disabled, 0)
        self.assertEqual(clicks_disabled, 0)
        self.assertEqual(diag_disabled["result"], "DIAGNOSTIC_ONLY")

        code_rel, diag_rel, clicks_rel = self._run_claim_flow(
            expected_balance="700",
            balances=["737"],
            api_payload=status(streak=2, has_signed_today=False),
            release_authorized=False,
        )
        self.assertEqual(code_rel, 2)
        self.assertEqual(clicks_rel, 0)

    def test_slow_tier_day_5_hold_and_day_7_protection_preserved_with_positive_increases(self):
        # Day 5 slow-pace hold must hold even if balance increased by +10 or +37
        for observed in ("710", "737"):
            with self.subTest(day5_observed=observed):
                code, diag, clicks = self._run_claim_flow(
                    expected_balance="700",
                    balances=[observed, observed],
                    api_payload=status(streak=5, has_signed_today=False),
                    streak_text="5/7",
                    allow_sixth=False,
                    require_live_status=True,
                )
                self.assertEqual(code, 0)
                self.assertEqual(clicks, 0)
                self.assertEqual(diag["result"], "SIXTH_CONSECUTIVE_CLAIM_HELD_FOR_SLOW_PACE")

        # Day 7 bonus protection (streak=6, hasSignedToday=False) still claims even with +37
        code7, diag7, clicks7 = self._run_claim_flow(
            expected_balance="700",
            balances=["737", "737"],
            api_payload=status(streak=6, has_signed_today=False),
            streak_text="6/7",
            allow_sixth=False,
            force_seventh=True,
            click_adds_points=110,
        )
        self.assertEqual(code7, 0)
        self.assertEqual(clicks7, 1)
        self.assertEqual(diag7["result"], "DAILY_CLAIM_VERIFIED_POINTS_INCREASED")
        self.assertEqual(diag7["after_points"], "847")

        # Release gate closed still holds when XIAOMI_AUTOMATION_ENABLED is true
        with tempfile.TemporaryDirectory() as tmp:
            page = _FakePage(
                balances=["737"],
                api_payload=status(streak=2, has_signed_today=False),
                streak_text="2/7",
            )
            env = {
                "XIAOMI_AUTOMATION_ENABLED": "true",
                "XIAOMI_AUTOMATION_TERMS_CONFIRMED": "true",
                "XIAOMI_ADAPTIVE_CONTROLLER": "true",
                "XIAOMI_ADAPTIVE_CLAIMS_RELEASED": "false",
                "XIAOMI_ACCOUNT_EXPECTED_BALANCE_POINTS": "700",
            }
            with patch.dict(os.environ, env, clear=True), \
                 patch.object(claim, "ARTIFACTS", Path(tmp)), \
                 patch.object(claim, "BOT_MODE", "claim"), \
                 patch.object(claim, "ENABLE_DAILY_CLAIM", True), \
                 patch.object(claim, "CLAIM_BUTTON_SELECTOR", VERIFIED_DAILY_FIRE_SELECTOR), \
                 patch.object(claim, "load_storage_state", return_value={"cookies": [], "origins": []}), \
                 patch.object(claim, "async_playwright", return_value=_FakeAsyncPlaywrightStarter(page)):
                asyncio.run(claim.main(exit_on_finish=False))
            diag_txt = (Path(tmp) / "diagnostic.txt").read_text(encoding="utf-8")
            self.assertEqual(page.fire_button.clicked_count, 0)
            self.assertIn("result=ADAPTIVE_CLAIMS_RELEASE_GATE_CLOSED", diag_txt)

    def test_already_signed_today_returns_already_claimed_and_retains_wallet_reconciliation_issue(self):
        import multi_account_manager as manager

        # Case A: hasSignedToday=True + wallet decrease (700 -> 690)
        code_dec, diag_dec, clicks_dec = self._run_claim_flow(
            expected_balance="700",
            balances=["690", "690"],
            api_payload=status(streak=3, has_signed_today=True),
            streak_text="3/7",
            claimed_ui=True,
        )
        self.assertEqual(code_dec, 0)
        self.assertEqual(clicks_dec, 0)
        self.assertEqual(diag_dec["result"], "ALREADY_CLAIMED_NO_ACTION")
        self.assertEqual(
            diag_dec["balance_snapshot_gate"],
            "BALANCE_SNAPSHOT_MISMATCH_REQUIRES_RECONCILIATION",
        )

        # Case B: hasSignedToday=True + unreadable live balance (None)
        code_unavail, diag_unavail, clicks_unavail = self._run_claim_flow(
            expected_balance="700",
            balances=[None],
            api_payload=status(streak=3, has_signed_today=True),
            streak_text="3/7",
            claimed_ui=True,
        )
        self.assertEqual(code_unavail, 0)
        self.assertEqual(clicks_unavail, 0)
        self.assertEqual(diag_unavail["result"], "ALREADY_CLAIMED_NO_ACTION")
        self.assertEqual(diag_unavail["balance_snapshot_gate"], "BALANCE_UNAVAILABLE_HOLD")

        # Manager still raises independent wallet reconciliation / unreadable-wallet issues!
        issues = manager.collect_manager_issues(
            [
                {
                    "account_id": 2,
                    "configured": True,
                    "result": diag_dec["result"],
                    "balance_snapshot_gate": diag_dec["balance_snapshot_gate"],
                },
                {
                    "account_id": 3,
                    "configured": True,
                    "result": diag_unavail["result"],
                    "balance_snapshot_gate": diag_unavail["balance_snapshot_gate"],
                },
            ],
            {"accounts": {"2": {"label": "KIRTAN"}, "3": {"label": "MAYUR"}}},
        )
        titles = {(item["account_id"], item["title"]) for item in issues}
        self.assertIn((2, "Live wallet differs from the reconciled balance snapshot"), titles)
        self.assertIn((3, "Live wallet balance could not be verified"), titles)


if __name__ == "__main__":
    unittest.main()
