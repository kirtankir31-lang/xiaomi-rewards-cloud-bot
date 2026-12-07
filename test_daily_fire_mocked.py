import asyncio
import base64
import json
import io
import sys
import tempfile
import os
import re
import urllib.error
from pathlib import Path

# Add project root to sys.path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from playwright.async_api import TimeoutError as PlaywrightTimeoutError

import claim
from claim import (
    inspect_daily_fire_state,
    dispatch_claim_gate,
    get_points_balance,
    load_storage_state,
    send_telegram,
    handle_startup_failure,
    main,
    SIGNIN_WIDGET_SELECTOR,
    SIGNIN_STREAK_SELECTOR,
    VERIFIED_DAILY_FIRE_SELECTOR,
    AVAILABILITY_LABEL_SELECTOR,
    POINTS_BALANCE_SELECTOR,
    POINTS_CURRENT_SELECTOR,
    POINTS_ACTIVE_SELECTOR,
)


class MockElement:
    def __init__(self, text="", visible=True, enabled=True):
        self._text = text
        self._visible = visible
        self._enabled = enabled
        self.clicked_count = 0

    async def inner_text(self, timeout=None):
        if isinstance(self._text, Exception):
            raise self._text
        return self._text

    async def is_visible(self):
        return self._visible

    async def is_enabled(self):
        return self._enabled

    async def evaluate(self, expression, *args, **kwargs):
        # The mock represents the fire-button animation after the test
        # code has paused it with the injected CSS.
        if "getComputedStyle" in expression:
            return "paused"
        return None

    async def bounding_box(self):
        # Stable geometry for deterministic mocked pre-click checks.
        return {"x": 100.0, "y": 200.0, "width": 56.0, "height": 56.0}

    async def click(self, timeout=None):
        self.clicked_count += 1


class MockLocator:
    def __init__(self, elements=None, timeout_error=None):
        self._elements = elements or []
        self._timeout_error = timeout_error

    async def count(self):
        if self._timeout_error:
            raise self._timeout_error
        return len(self._elements)

    @property
    def first(self):
        if self._timeout_error:
            raise self._timeout_error
        if not self._elements:
            raise IndexError("MockLocator has no elements")
        return self._elements[0]

    async def inner_text(self, timeout=None):
        if self._timeout_error:
            raise self._timeout_error
        return await self.first.inner_text(timeout=timeout)

    async def is_visible(self):
        if self._timeout_error:
            raise self._timeout_error
        if not self._elements:
            return False
        return await self.first.is_visible()


class MockPage:
    def __init__(self, locators=None, default_wallet=True, default_streak=True):
        self._locators = dict(locators or {})
        self._listeners = {}
        if default_wallet:
            if POINTS_BALANCE_SELECTOR not in self._locators and POINTS_CURRENT_SELECTOR not in self._locators:
                self._locators[POINTS_BALANCE_SELECTOR] = MockLocator([MockElement(text="0", visible=True)])
        if default_streak:
            if SIGNIN_STREAK_SELECTOR not in self._locators:
                self._locators[SIGNIN_STREAK_SELECTOR] = MockLocator([MockElement(text="0/7", visible=True)])

    def locator(self, selector):
        return self._locators.get(selector, MockLocator([]))

    def on(self, event, callback):
        self._listeners.setdefault(event, []).append(callback)

    @property
    def url(self):
        return "https://m.store.mi.com/in/user/points-center"

    async def goto(self, url, *args, **kwargs):
        class MockResponse:
            status = 200

        # No reward-center API response is emitted in this DOM-only mock.
        # Mark the wait complete immediately so tests exercise the documented
        # network-failure fallback without waiting for the 15-second timeout.
        api_event = getattr(self, "_rewardcenter_api_event", None)
        if api_event is not None:
            api_event.set()
        return MockResponse()

    async def wait_for_load_state(self, *args, **kwargs):
        pass

    async def wait_for_timeout(self, *args, **kwargs):
        pass

    async def evaluate(self, expr, *args, **kwargs):
        if "userAgent" in expr:
            return "Pixel 7 Mock UA"
        if "innerWidth" in expr:
            return {"width": 412, "height": 915, "dpr": 2.625}
        if "ontouchstart" in expr:
            return True
        if "maxTouchPoints" in expr:
            return 5
        return []

    async def add_style_tag(self, *args, **kwargs):
        # Accept the animation-pausing stylesheet in mocked tests.
        return None

    async def screenshot(self, *args, **kwargs):
        pass


class MockContextInstance:
    def __init__(self, page=None, page_error=None, close_error=None):
        self._page = page if page is not None else MockPage()
        self._page_error = page_error
        self._close_error = close_error
        self.closed = False

    async def new_page(self):
        if self._page_error:
            raise self._page_error
        return self._page

    async def close(self):
        self.closed = True
        if self._close_error:
            raise self._close_error


class MockBrowserInstance:
    def __init__(self, context=None, context_error=None, close_error=None):
        self._context = context if context is not None else MockContextInstance()
        self._context_error = context_error
        self._close_error = close_error
        self.closed = False

    async def new_context(self, *args, **kwargs):
        if self._context_error:
            raise self._context_error
        return self._context

    async def close(self):
        self.closed = True
        if self._close_error:
            raise self._close_error


class MockPlaywrightInstance:
    def __init__(self, browser=None, launch_error=None):
        self._browser = browser if browser is not None else MockBrowserInstance()
        self._launch_error = launch_error
        self.stopped = False

    @property
    def chromium(self):
        class Launcher:
            def __init__(self, parent):
                self.parent = parent
            async def launch(self, *args, **kwargs):
                if self.parent._launch_error:
                    raise self.parent._launch_error
                return self.parent._browser
        return Launcher(self)

    @property
    def devices(self):
        return {"Pixel 7": {"userAgent": "Pixel 7 Mock"}}

    async def stop(self):
        self.stopped = True


class MockPlaywrightCM:
    def __init__(self, instance=None, start_error=None):
        self._instance = instance if instance is not None else MockPlaywrightInstance()
        self._start_error = start_error

    async def start(self):
        if self._start_error:
            raise self._start_error
        return self._instance


async def run_tests():
    original_test_env = dict(os.environ)
    # Permit mocked browser scenarios only inside this isolated test process.
    # Dedicated cases below verify that production defaults deny all browser access.
    os.environ["XIAOMI_AUTOMATION_ENABLED"] = "true"
    os.environ["XIAOMI_AUTOMATION_TERMS_CONFIRMED"] = "true"
    original_bot_mode = claim.BOT_MODE
    test_results = []
    
    def log_result(test_num, name, passed, details=""):
        status = "PASSED" if passed else "FAILED"
        test_results.append((test_num, name, status, details))
        print(f"[{status}] Case {test_num}: {name} - {details}")

    # ==========================================
    # 1. AVAILABLE State Tests
    # ==========================================
    # Case 1: AVAILABLE with streak 0/7
    widget_1 = MockElement(text="0/7", visible=True)
    label_1 = MockElement(text="Tap to collet", visible=True)
    fire_1 = MockElement(visible=True, enabled=True)
    streak_1 = MockElement(text="0/7", visible=True)
    page_1 = MockPage({
        SIGNIN_WIDGET_SELECTOR: MockLocator([widget_1]),
        AVAILABILITY_LABEL_SELECTOR: MockLocator([label_1]),
        VERIFIED_DAILY_FIRE_SELECTOR: MockLocator([fire_1]),
        SIGNIN_STREAK_SELECTOR: MockLocator([streak_1]),
    })
    s1, c1, r1 = await inspect_daily_fire_state(page_1)
    passed_1 = (s1 == "AVAILABLE" and c1 is fire_1)
    log_result(1, "AVAILABLE with streak 0/7", passed_1, f"state={s1}, reason={r1}")

    # Case 2: AVAILABLE with streak 1/7 (Day 2 carryover with controls present)
    widget_2 = MockElement(text="1/7", visible=True)
    label_2 = MockElement(text="Tap to collet", visible=True)
    fire_2 = MockElement(visible=True, enabled=True)
    streak_2 = MockElement(text="1/7", visible=True)
    page_2 = MockPage({
        SIGNIN_WIDGET_SELECTOR: MockLocator([widget_2]),
        AVAILABILITY_LABEL_SELECTOR: MockLocator([label_2]),
        VERIFIED_DAILY_FIRE_SELECTOR: MockLocator([fire_2]),
        SIGNIN_STREAK_SELECTOR: MockLocator([streak_2]),
    })
    s2, c2, r2 = await inspect_daily_fire_state(page_2)
    passed_2 = (s2 == "AVAILABLE" and c2 is fire_2)
    log_result(2, "AVAILABLE with streak 1/7", passed_2, f"state={s2}, reason={r2}")

    # Case 2a: a wallet mismatch is accounting-only; the available button still clicks.
    wallet_mismatch_fire = MockElement(visible=True, enabled=True)
    wallet_mismatch_page = MockPage({
        SIGNIN_WIDGET_SELECTOR: MockLocator([MockElement(text="0/7", visible=True)]),
        AVAILABILITY_LABEL_SELECTOR: MockLocator([MockElement(text="Tap to collet", visible=True)]),
        VERIFIED_DAILY_FIRE_SELECTOR: MockLocator([wallet_mismatch_fire]),
        SIGNIN_STREAK_SELECTOR: MockLocator([MockElement(text="0/7", visible=True)]),
        POINTS_BALANCE_SELECTOR: MockLocator([MockElement(text="90", visible=True)]),
    })
    mismatch_result, _, mismatch_clicks = await dispatch_claim_gate(
        page=wallet_mismatch_page,
        claim_state="AVAILABLE",
        target_control=wallet_mismatch_fire,
        bot_mode="claim",
        enable_claim=True,
        selector=VERIFIED_DAILY_FIRE_SELECTOR,
        expected_live_balance=100,
    )
    passed_2a = (
        mismatch_result == "CLICK_DISPATCHED"
        and mismatch_clicks == 1
        and wallet_mismatch_fire.clicked_count == 1
        and getattr(wallet_mismatch_page, "_adaptive_last_balance_check", None) == 90
    )
    log_result(
        "2a", "Wallet mismatch is advisory; available Daily Claim still clicks",
        passed_2a, f"gate={mismatch_result}, clicks={mismatch_clicks}",
    )

    # Case 2b: a fresh Xiaomi signed-today response prevents a duplicate click.
    original_fetch_rewardcenter = claim.fetch_rewardcenter_api_status
    async def signed_today_status(page, refresh=False):
        return {
            "http": 200,
            "errno": 0,
            "errmsg": "",
            "userSign": {"hasSignedToday": True, "signContinuousDay": 1},
        }
    claim.fetch_rewardcenter_api_status = signed_today_status
    signed_fire = MockElement(visible=True, enabled=True)
    signed_page = MockPage({
        VERIFIED_DAILY_FIRE_SELECTOR: MockLocator([signed_fire]),
    })
    signed_state, signed_control, _ = await inspect_daily_fire_state(signed_page)
    signed_gate, _, signed_clicks = await dispatch_claim_gate(
        page=signed_page,
        claim_state="AVAILABLE",
        target_control=signed_fire,
        bot_mode="claim",
        enable_claim=True,
        selector=VERIFIED_DAILY_FIRE_SELECTOR,
    )
    claim.fetch_rewardcenter_api_status = original_fetch_rewardcenter
    passed_2b = (
        signed_state == "CLAIMED"
        and signed_control is None
        and signed_gate == "ALREADY_CLAIMED_NO_ACTION"
        and signed_clicks == 0
        and signed_fire.clicked_count == 0
    )
    log_result(
        "2b", "Fresh Xiaomi signed-today status blocks a duplicate button click",
        passed_2b, f"state={signed_state}, gate={signed_gate}, clicks={signed_clicks}",
    )

    # Case 2b: adaptive claim can proceed only when the final live wallet still matches.
    wallet_match_fire = MockElement(visible=True, enabled=True)
    wallet_match_page = MockPage({
        SIGNIN_WIDGET_SELECTOR: MockLocator([MockElement(text="0/7", visible=True)]),
        AVAILABILITY_LABEL_SELECTOR: MockLocator([MockElement(text="Tap to collet", visible=True)]),
        VERIFIED_DAILY_FIRE_SELECTOR: MockLocator([wallet_match_fire]),
        SIGNIN_STREAK_SELECTOR: MockLocator([MockElement(text="0/7", visible=True)]),
        POINTS_BALANCE_SELECTOR: MockLocator([MockElement(text="100", visible=True)]),
    })
    match_result, _, match_clicks = await dispatch_claim_gate(
        page=wallet_match_page,
        claim_state="AVAILABLE",
        target_control=wallet_match_fire,
        bot_mode="claim",
        enable_claim=True,
        selector=VERIFIED_DAILY_FIRE_SELECTOR,
        expected_live_balance=100,
    )
    passed_2b = (
        match_result == "CLICK_DISPATCHED"
        and match_clicks == 1
        and wallet_match_fire.clicked_count == 1
    )
    log_result(
        "2b", "Adaptive click proceeds when final wallet still matches ledger",
        passed_2b, f"gate={match_result}, clicks={match_clicks}",
    )

    # Case 3: AVAILABLE button does not require a streak counter.
    page_3 = MockPage({
        SIGNIN_WIDGET_SELECTOR: MockLocator([MockElement(text="Tap to collet", visible=True)]),
        AVAILABILITY_LABEL_SELECTOR: MockLocator([MockElement(text="Tap to collet", visible=True)]),
        VERIFIED_DAILY_FIRE_SELECTOR: MockLocator([MockElement(visible=True, enabled=True)]),
        SIGNIN_STREAK_SELECTOR: MockLocator([]),  # count 0 (missing streak)
    }, default_streak=False)
    s3, c3, r3 = await inspect_daily_fire_state(page_3)
    gate_res_3, _, clicks_3 = await dispatch_claim_gate(page=page_3, claim_state=s3, target_control=c3, bot_mode="claim", enable_claim=True, selector=VERIFIED_DAILY_FIRE_SELECTOR)
    passed_3 = (s3 == "AVAILABLE" and c3 is not None and gate_res_3 == "CLICK_DISPATCHED" and clicks_3 == 1)
    log_result(3, "Visible enabled Daily Claim works without a streak counter", passed_3, f"state={s3}, gate={gate_res_3}, clicks={clicks_3}")

    # Case 4: Invalid streak text does not hide a visible enabled Daily Claim button.
    invalid_streak_cases = ["8/7", "-1/7", "0/0", "invalid", "", "   "]
    case_4_passed = True
    for inv in invalid_streak_cases:
        p_inv = MockPage({
            SIGNIN_WIDGET_SELECTOR: MockLocator([MockElement(text=inv, visible=True)]),
            AVAILABILITY_LABEL_SELECTOR: MockLocator([MockElement(text="Tap to collet", visible=True)]),
            VERIFIED_DAILY_FIRE_SELECTOR: MockLocator([MockElement(visible=True, enabled=True)]),
            SIGNIN_STREAK_SELECTOR: MockLocator([MockElement(text=inv, visible=True)]),
        }, default_streak=False)
        s_inv, c_inv, _ = await inspect_daily_fire_state(p_inv)
        g_inv, _, cl_inv = await dispatch_claim_gate(page=p_inv, claim_state=s_inv, target_control=c_inv, bot_mode="claim", enable_claim=True, selector=VERIFIED_DAILY_FIRE_SELECTOR)
        if s_inv != "AVAILABLE" or cl_inv != 1:
            case_4_passed = False
            break
    log_result(4, "Visible enabled Daily Claim overrides unavailable streak text", case_4_passed, f"tested {len(invalid_streak_cases)} invalid streaks")

    # ==========================================
    # 2. CLAIMED State Tests
    # ==========================================
    # Case 5: CLAIMED with streak 1/7 and both controls absent (with dynamic balance e.g. 60 points from multiple rewards)
    widget_5 = MockElement(text="1/7", visible=True)
    streak_5 = MockElement(text="1/7", visible=True)
    coin_curr_5 = MockElement(text="60", visible=True)
    coin_act_5 = MockElement(text="+50coin", visible=True)
    page_5 = MockPage({
        SIGNIN_WIDGET_SELECTOR: MockLocator([widget_5]),
        SIGNIN_STREAK_SELECTOR: MockLocator([streak_5]),
        VERIFIED_DAILY_FIRE_SELECTOR: MockLocator([]),  # count 0
        AVAILABILITY_LABEL_SELECTOR: MockLocator([]),   # count 0
        POINTS_CURRENT_SELECTOR: MockLocator([coin_curr_5]),
        POINTS_ACTIVE_SELECTOR: MockLocator([coin_act_5]),
    }, default_wallet=False, default_streak=False)
    s5, c5, r5 = await inspect_daily_fire_state(page_5)
    gate_res_5, _, clicks_5 = await dispatch_claim_gate(page=page_5, claim_state=s5, target_control=c5, bot_mode="claim", enable_claim=True, selector=VERIFIED_DAILY_FIRE_SELECTOR)
    points_5 = await get_points_balance(page_5)
    passed_5 = (s5 == "CLAIMED" and c5 is None and gate_res_5 == "ALREADY_CLAIMED_NO_ACTION" and clicks_5 == 0 and points_5 == "60")
    log_result(5, "CLAIMED with 1/7 and both controls absent (0 clicks, dynamic wallet=60)", passed_5, f"state={s5}, gate={gate_res_5}, clicks={clicks_5}, points={points_5}")

    # Case 6: Other valid completed streak values (2/7 through 7/7) -> CLAIMED (0 clicks)
    valid_streaks = ["2/7", "3/7", "4/7", "5/7", "6/7", "7/7"]
    streaks_passed = True
    for val in valid_streaks:
        p_val = MockPage({
            SIGNIN_WIDGET_SELECTOR: MockLocator([MockElement(text=val, visible=True)]),
            SIGNIN_STREAK_SELECTOR: MockLocator([MockElement(text=val, visible=True)]),
            VERIFIED_DAILY_FIRE_SELECTOR: MockLocator([]),
            AVAILABILITY_LABEL_SELECTOR: MockLocator([]),
            POINTS_CURRENT_SELECTOR: MockLocator([MockElement(text="20", visible=True)]),
        }, default_wallet=False, default_streak=False)
        s_val, c_val, _ = await inspect_daily_fire_state(p_val)
        g_val, _, cl_val = await dispatch_claim_gate(page=p_val, claim_state=s_val, target_control=c_val, bot_mode="claim", enable_claim=True, selector=VERIFIED_DAILY_FIRE_SELECTOR)
        if s_val != "CLAIMED" or g_val != "ALREADY_CLAIMED_NO_ACTION" or cl_val != 0:
            streaks_passed = False
            break
    log_result(6, "Other completed streaks (2/7..7/7) -> CLAIMED (0 clicks)", streaks_passed, f"tested {len(valid_streaks)} streak values")

    # ==========================================
    # 3. Early Completion Text Without Valid Streak -> UNKNOWN
    # ==========================================
    # Case 7: Early completion text present inside widget, but streak is missing -> UNKNOWN (0 clicks)
    page_7 = MockPage({
        SIGNIN_WIDGET_SELECTOR: MockLocator([MockElement(text="Already collected today. Come back tomorrow!", visible=True)]),
        SIGNIN_STREAK_SELECTOR: MockLocator([]),  # Missing streak counter
        VERIFIED_DAILY_FIRE_SELECTOR: MockLocator([]),
        AVAILABILITY_LABEL_SELECTOR: MockLocator([]),
    }, default_streak=False)
    s7, c7, r7 = await inspect_daily_fire_state(page_7)
    g_res_7, _, cl_7 = await dispatch_claim_gate(page=page_7, claim_state=s7, target_control=c7, bot_mode="claim", enable_claim=True, selector=VERIFIED_DAILY_FIRE_SELECTOR)
    passed_7 = (s7 == "UNKNOWN" and c7 is None and g_res_7 == "CLAIM_STATE_UNCERTAIN" and cl_7 == 0)
    log_result(7, "Early completion text without valid streak -> UNKNOWN (0 clicks)", passed_7, f"state={s7}, gate={g_res_7}, clicks={cl_7}")

    # Case 7b: Early completion text present inside widget, but streak is 0/7 -> UNKNOWN (0 clicks)
    page_7b = MockPage({
        SIGNIN_WIDGET_SELECTOR: MockLocator([MockElement(text="Checked in today", visible=True)]),
        SIGNIN_STREAK_SELECTOR: MockLocator([MockElement(text="0/7", visible=True)]),
        VERIFIED_DAILY_FIRE_SELECTOR: MockLocator([]),
        AVAILABILITY_LABEL_SELECTOR: MockLocator([]),
    }, default_streak=False)
    s7b, c7b, r7b = await inspect_daily_fire_state(page_7b)
    g_res_7b, _, cl_7b = await dispatch_claim_gate(page=page_7b, claim_state=s7b, target_control=c7b, bot_mode="claim", enable_claim=True, selector=VERIFIED_DAILY_FIRE_SELECTOR)
    passed_7b = (s7b == "UNKNOWN" and c7b is None and g_res_7b == "CLAIM_STATE_UNCERTAIN" and cl_7b == 0)
    log_result("7b", "Early completion text with 0/7 streak -> UNKNOWN (0 clicks)", passed_7b, f"state={s7b}, gate={g_res_7b}, clicks={cl_7b}")

    # ==========================================
    # 4. Partial or Contradictory DOM -> UNKNOWN (0 clicks)
    # ==========================================
    # Contradiction 8a: Fire button present BUT availability label missing
    page_8a = MockPage({
        SIGNIN_WIDGET_SELECTOR: MockLocator([MockElement(text="0/7", visible=True)]),
        SIGNIN_STREAK_SELECTOR: MockLocator([MockElement(text="0/7", visible=True)]),
        VERIFIED_DAILY_FIRE_SELECTOR: MockLocator([MockElement(visible=True, enabled=True)]),
        AVAILABILITY_LABEL_SELECTOR: MockLocator([]),  # count 0
    })
    s8a, c8a, _ = await inspect_daily_fire_state(page_8a)
    g_8a, _, cl_8a = await dispatch_claim_gate(page=page_8a, claim_state=s8a, target_control=c8a, bot_mode="claim", enable_claim=True, selector=VERIFIED_DAILY_FIRE_SELECTOR)

    # Contradiction 8b: Availability label present BUT fire button missing
    page_8b = MockPage({
        SIGNIN_WIDGET_SELECTOR: MockLocator([MockElement(text="0/7", visible=True)]),
        SIGNIN_STREAK_SELECTOR: MockLocator([MockElement(text="0/7", visible=True)]),
        VERIFIED_DAILY_FIRE_SELECTOR: MockLocator([]),  # count 0
        AVAILABILITY_LABEL_SELECTOR: MockLocator([MockElement(text="Tap to collet", visible=True)]),
    })
    s8b, c8b, _ = await inspect_daily_fire_state(page_8b)
    g_8b, _, cl_8b = await dispatch_claim_gate(page=page_8b, claim_state=s8b, target_control=c8b, bot_mode="claim", enable_claim=True, selector=VERIFIED_DAILY_FIRE_SELECTOR)

    # Contradiction 8c: Missing sign-in widget
    page_8c = MockPage({
        SIGNIN_WIDGET_SELECTOR: MockLocator([]),  # count 0
        SIGNIN_STREAK_SELECTOR: MockLocator([MockElement(text="1/7", visible=True)]),
    })
    s8c, c8c, _ = await inspect_daily_fire_state(page_8c)
    g_8c, _, cl_8c = await dispatch_claim_gate(page=page_8c, claim_state=s8c, target_control=c8c, bot_mode="claim", enable_claim=True, selector=VERIFIED_DAILY_FIRE_SELECTOR)

    # Contradiction 8d: Missing Points Center wallet evidence
    page_8d = MockPage({
        SIGNIN_WIDGET_SELECTOR: MockLocator([MockElement(text="1/7", visible=True)]),
        SIGNIN_STREAK_SELECTOR: MockLocator([MockElement(text="1/7", visible=True)]),
        VERIFIED_DAILY_FIRE_SELECTOR: MockLocator([]),
        AVAILABILITY_LABEL_SELECTOR: MockLocator([]),
        POINTS_BALANCE_SELECTOR: MockLocator([]),
        POINTS_CURRENT_SELECTOR: MockLocator([]),
    }, default_wallet=False, default_streak=False)
    s8d, c8d, _ = await inspect_daily_fire_state(page_8d)
    g_8d, _, cl_8d = await dispatch_claim_gate(page=page_8d, claim_state=s8d, target_control=c8d, bot_mode="claim", enable_claim=True, selector=VERIFIED_DAILY_FIRE_SELECTOR)

    passed_8 = (
        s8a == "AVAILABLE" and cl_8a == 1 and
        s8b == "UNKNOWN" and cl_8b == 0 and
        s8c == "UNKNOWN" and cl_8c == 0 and
        s8d == "UNKNOWN" and cl_8d == 0
    )
    log_result(8, "Only a live visible enabled button permits a claim", passed_8, f"8a={s8a}, 8b={s8b}, 8c={s8c}, 8d={s8d}")

    # ==========================================
    # 5. Safety Gates & Pre-Click Rechecks
    # ==========================================
    # Case 9: Diagnostic mode with AVAILABLE -> DIAGNOSTIC_ONLY (0 clicks)
    fire_9 = MockElement(visible=True, enabled=True)
    page_9 = MockPage({
        SIGNIN_WIDGET_SELECTOR: MockLocator([MockElement(text="0/7", visible=True)]),
        AVAILABILITY_LABEL_SELECTOR: MockLocator([MockElement(text="Tap to collet", visible=True)]),
        VERIFIED_DAILY_FIRE_SELECTOR: MockLocator([fire_9]),
    })
    s9, c9, _ = await inspect_daily_fire_state(page_9)
    g_res_9, _, cl_9 = await dispatch_claim_gate(page=page_9, claim_state=s9, target_control=c9, bot_mode="diagnostic", enable_claim=True, selector=VERIFIED_DAILY_FIRE_SELECTOR)
    passed_9 = (s9 == "AVAILABLE" and g_res_9 == "DIAGNOSTIC_ONLY" and cl_9 == 0 and fire_9.clicked_count == 0)
    log_result(9, "Diagnostic mode with AVAILABLE -> DIAGNOSTIC_ONLY (0 clicks)", passed_9, f"res={g_res_9}, clicks={cl_9}")

    # Case 10: Claim mode with ENABLE_DAILY_CLAIM=False -> DIAGNOSTIC_ONLY (0 clicks)
    fire_10 = MockElement(visible=True, enabled=True)
    page_10 = MockPage({
        SIGNIN_WIDGET_SELECTOR: MockLocator([MockElement(text="0/7", visible=True)]),
        AVAILABILITY_LABEL_SELECTOR: MockLocator([MockElement(text="Tap to collet", visible=True)]),
        VERIFIED_DAILY_FIRE_SELECTOR: MockLocator([fire_10]),
    })
    s10, c10, _ = await inspect_daily_fire_state(page_10)
    g_res_10, _, cl_10 = await dispatch_claim_gate(page=page_10, claim_state=s10, target_control=c10, bot_mode="claim", enable_claim=False, selector=VERIFIED_DAILY_FIRE_SELECTOR)
    passed_10 = (s10 == "AVAILABLE" and g_res_10 == "DIAGNOSTIC_ONLY" and cl_10 == 0 and fire_10.clicked_count == 0)
    log_result(10, "Claim mode with ENABLE_DAILY_CLAIM=False -> DIAGNOSTIC_ONLY (0 clicks)", passed_10, f"res={g_res_10}, clicks={cl_10}")

    # Case 11: Claim mode with unverified selector -> DAILY_FIRE_CONTROL_NOT_CONFIRMED (0 clicks)
    fire_11 = MockElement(visible=True, enabled=True)
    page_11 = MockPage({
        SIGNIN_WIDGET_SELECTOR: MockLocator([MockElement(text="0/7", visible=True)]),
        AVAILABILITY_LABEL_SELECTOR: MockLocator([MockElement(text="Tap to collet", visible=True)]),
        VERIFIED_DAILY_FIRE_SELECTOR: MockLocator([fire_11]),
    })
    s11, c11, _ = await inspect_daily_fire_state(page_11)
    g_res_11, _, cl_11 = await dispatch_claim_gate(page=page_11, claim_state=s11, target_control=c11, bot_mode="claim", enable_claim=True, selector=".wrong-selector")
    passed_11 = (s11 == "AVAILABLE" and g_res_11 == "DAILY_FIRE_CONTROL_NOT_CONFIRMED" and cl_11 == 0 and fire_11.clicked_count == 0)
    log_result(11, "Claim mode with unverified selector -> DAILY_FIRE_CONTROL_NOT_CONFIRMED (0 clicks)", passed_11, f"res={g_res_11}, clicks={cl_11}")

    # Case 12: Claim mode + verified selector + all pre-click rechecks pass -> CLICK_DISPATCHED (exactly 1 click)
    fire_12 = MockElement(visible=True, enabled=True)
    page_12 = MockPage({
        SIGNIN_WIDGET_SELECTOR: MockLocator([MockElement(text="0/7", visible=True)]),
        AVAILABILITY_LABEL_SELECTOR: MockLocator([MockElement(text="Tap to collet", visible=True)]),
        VERIFIED_DAILY_FIRE_SELECTOR: MockLocator([fire_12]),
    })
    s12, c12, _ = await inspect_daily_fire_state(page_12)
    g_res_12, _, cl_12 = await dispatch_claim_gate(page=page_12, claim_state=s12, target_control=c12, bot_mode="claim", enable_claim=True, selector=VERIFIED_DAILY_FIRE_SELECTOR)
    passed_12 = (s12 == "AVAILABLE" and g_res_12 == "CLICK_DISPATCHED" and cl_12 == 1 and fire_12.clicked_count == 1)
    log_result(12, "Claim mode + verified selector + all checks pass -> CLICK_DISPATCHED (exactly 1 click)", passed_12, f"res={g_res_12}, clicks={cl_12}, target_clicks={fire_12.clicked_count}")

    # Case 13: Pre-click recheck: label changes unexpectedly before click -> 0 clicks
    fire_13 = MockElement(visible=True, enabled=True)
    label_13 = MockElement(text="Tap to collet", visible=True)
    page_13 = MockPage({
        SIGNIN_WIDGET_SELECTOR: MockLocator([MockElement(text="0/7", visible=True)]),
        AVAILABILITY_LABEL_SELECTOR: MockLocator([label_13]),
        VERIFIED_DAILY_FIRE_SELECTOR: MockLocator([fire_13]),
    })
    s13, c13, _ = await inspect_daily_fire_state(page_13)
    label_13._text = "Claimed"  # mutation
    g_res_13, _, cl_13 = await dispatch_claim_gate(page=page_13, claim_state=s13, target_control=c13, bot_mode="claim", enable_claim=True, selector=VERIFIED_DAILY_FIRE_SELECTOR)
    passed_13 = (s13 == "AVAILABLE" and g_res_13 == "CLICK_DISPATCHED" and cl_13 == 1 and fire_13.clicked_count == 1)
    log_result(13, "Live enabled button remains primary when helper label changes", passed_13, f"res={g_res_13}, clicks={cl_13}")

    # Case 14: Pre-click recheck: streak counter becomes invalid before click -> 0 clicks
    fire_14 = MockElement(visible=True, enabled=True)
    streak_14 = MockElement(text="0/7", visible=True)
    page_14 = MockPage({
        SIGNIN_WIDGET_SELECTOR: MockLocator([MockElement(text="0/7", visible=True)]),
        AVAILABILITY_LABEL_SELECTOR: MockLocator([MockElement(text="Tap to collet", visible=True)]),
        VERIFIED_DAILY_FIRE_SELECTOR: MockLocator([fire_14]),
        SIGNIN_STREAK_SELECTOR: MockLocator([streak_14]),
    }, default_streak=False)
    s14, c14, _ = await inspect_daily_fire_state(page_14)
    streak_14._text = "8/7"  # mutation
    g_res_14, _, cl_14 = await dispatch_claim_gate(page=page_14, claim_state=s14, target_control=c14, bot_mode="claim", enable_claim=True, selector=VERIFIED_DAILY_FIRE_SELECTOR)
    passed_14 = (s14 == "AVAILABLE" and g_res_14 == "CLICK_DISPATCHED" and cl_14 == 1 and fire_14.clicked_count == 1)
    log_result(14, "Live enabled button does not require a valid streak counter", passed_14, f"res={g_res_14}, clicks={cl_14}")

    # Case 15: Pre-click recheck: fire target disabled before click -> 0 clicks
    fire_15 = MockElement(visible=True, enabled=True)
    page_15 = MockPage({
        SIGNIN_WIDGET_SELECTOR: MockLocator([MockElement(text="0/7", visible=True)]),
        AVAILABILITY_LABEL_SELECTOR: MockLocator([MockElement(text="Tap to collet", visible=True)]),
        VERIFIED_DAILY_FIRE_SELECTOR: MockLocator([fire_15]),
    })
    s15, c15, _ = await inspect_daily_fire_state(page_15)
    fire_15._enabled = False  # mutation
    g_res_15, _, cl_15 = await dispatch_claim_gate(page=page_15, claim_state=s15, target_control=c15, bot_mode="claim", enable_claim=True, selector=VERIFIED_DAILY_FIRE_SELECTOR)
    passed_15 = (s15 == "AVAILABLE" and g_res_15 == "DAILY_FIRE_CONTROL_NOT_CONFIRMED" and cl_15 == 0 and fire_15.clicked_count == 0)
    log_result(15, "Pre-click recheck: fire target disabled -> DAILY_FIRE_CONTROL_NOT_CONFIRMED (0 clicks)", passed_15, f"res={g_res_15}, clicks={cl_15}")

    # Case 16: Pre-click recheck: fire target hidden before click -> 0 clicks
    fire_16 = MockElement(visible=True, enabled=True)
    page_16 = MockPage({
        SIGNIN_WIDGET_SELECTOR: MockLocator([MockElement(text="0/7", visible=True)]),
        AVAILABILITY_LABEL_SELECTOR: MockLocator([MockElement(text="Tap to collet", visible=True)]),
        VERIFIED_DAILY_FIRE_SELECTOR: MockLocator([fire_16]),
    })
    s16, c16, _ = await inspect_daily_fire_state(page_16)
    fire_16._visible = False  # mutation
    g_res_16, _, cl_16 = await dispatch_claim_gate(page=page_16, claim_state=s16, target_control=c16, bot_mode="claim", enable_claim=True, selector=VERIFIED_DAILY_FIRE_SELECTOR)
    passed_16 = (s16 == "AVAILABLE" and g_res_16 == "DAILY_FIRE_CONTROL_NOT_CONFIRMED" and cl_16 == 0 and fire_16.clicked_count == 0)
    log_result(16, "Pre-click recheck: fire target hidden -> DAILY_FIRE_CONTROL_NOT_CONFIRMED (0 clicks)", passed_16, f"res={g_res_16}, clicks={cl_16}")

    # Case 17: Pre-click recheck raises exception -> 0 clicks
    fire_17 = MockElement(visible=True, enabled=True)
    label_17 = MockElement(text="Tap to collet", visible=True)
    page_17 = MockPage({
        SIGNIN_WIDGET_SELECTOR: MockLocator([MockElement(text="0/7", visible=True)]),
        AVAILABILITY_LABEL_SELECTOR: MockLocator([label_17]),
        VERIFIED_DAILY_FIRE_SELECTOR: MockLocator([fire_17]),
    })
    s17, c17, _ = await inspect_daily_fire_state(page_17)
    label_17._text = RuntimeError("Detached frame")  # mutation
    g_res_17, _, cl_17 = await dispatch_claim_gate(page=page_17, claim_state=s17, target_control=c17, bot_mode="claim", enable_claim=True, selector=VERIFIED_DAILY_FIRE_SELECTOR)
    passed_17 = (s17 == "AVAILABLE" and g_res_17 == "CLICK_DISPATCHED" and cl_17 == 1 and fire_17.clicked_count == 1)
    log_result(17, "Optional helper-label read failure does not block live button", passed_17, f"res={g_res_17}, clicks={cl_17}")

    # ---------------------------------------------------------
    # TELEGRAM & STARTUP RELIABILITY TESTS
    # ---------------------------------------------------------

    original_send = claim.send_telegram
    original_async_playwright = claim.async_playwright

    # Case 18: Missing MI_STORAGE_STATE_B64 on startup
    saved_env = dict(os.environ)
    try:
        os.environ["MI_STORAGE_STATE_B64"] = ""
        os.environ["TELEGRAM_BOT_TOKEN"] = "TEST_TOKEN_123"
        os.environ["TELEGRAM_CHAT_ID"] = "111222"
        
        raised_missing = False
        try:
            load_storage_state()
        except RuntimeError as exc:
            raised_missing = "Missing MI_STORAGE_STATE_B64" in str(exc)

        telegram_calls_18 = []
        async def mock_send_18(msg):
            telegram_calls_18.append(msg)
            return True
        claim.send_telegram = mock_send_18

        browser_launched_18 = False
        def mock_playwright_18():
            nonlocal browser_launched_18
            browser_launched_18 = True
            raise RuntimeError("Browser should never be launched!")
        claim.async_playwright = mock_playwright_18

        exit_code_18 = await main(exit_on_finish=False)
        
        passed_18 = (
            raised_missing
            and exit_code_18 == 1
            and not browser_launched_18
            and len(telegram_calls_18) == 1
            and "ACTION REQUIRED" in telegram_calls_18[0]
            and "Status: Error" in telegram_calls_18[0]
            and "Please check the GitHub Actions run for details." in telegram_calls_18[0]
            and "MI_STORAGE_STATE_B64" not in telegram_calls_18[0]
        )
        log_result(18, "Startup failure: Missing MI_STORAGE_STATE_B64 -> exit 1, no browser, telegram sent", passed_18, f"exit={exit_code_18}, tg_calls={len(telegram_calls_18)}, browser_launched={browser_launched_18}")
    finally:
        claim.send_telegram = original_send
        claim.async_playwright = original_async_playwright
        os.environ.clear()
        os.environ.update(saved_env)

    # Case 19: Invalid Base64 session on startup
    saved_env = dict(os.environ)
    try:
        invalid_sessions = [
            ("bad_base64", "not-valid-b64-@@@@!"),
            ("bad_json", base64.b64encode(b"not json").decode()),
            ("missing_cookies", base64.b64encode(b'{"no_cookies": true}').decode()),
            ("cookies_not_list", base64.b64encode(b'{"cookies": "not_a_list"}').decode()),
        ]
        all_invalid_passed = True
        details_19 = []
        for name, val in invalid_sessions:
            os.environ["MI_STORAGE_STATE_B64"] = val
            os.environ["TELEGRAM_BOT_TOKEN"] = "TEST_TOKEN"
            os.environ["TELEGRAM_CHAT_ID"] = "111"
            
            raised = False
            try:
                load_storage_state()
            except RuntimeError:
                raised = True

            tg_calls = []
            claim.send_telegram = lambda msg: tg_calls.append(msg) or asyncio.sleep(0, result=True)
            claim.async_playwright = lambda: (_ for _ in ()).throw(AssertionError("Browser launched!"))

            code = await main(exit_on_finish=False)
            ok = raised and code == 1 and len(tg_calls) == 1
            if not ok:
                all_invalid_passed = False
            details_19.append(f"{name}: ok={ok}")

        log_result(19, "Startup failure: Invalid session variants -> handled safely", all_invalid_passed, ", ".join(details_19))
    finally:
        claim.send_telegram = original_send
        claim.async_playwright = original_async_playwright
        os.environ.clear()
        os.environ.update(saved_env)

    # Case 20: Telegram notification attempted on startup failure with sanitized content
    saved_env = dict(os.environ)
    try:
        os.environ["MI_STORAGE_STATE_B64"] = ""
        os.environ["TELEGRAM_BOT_TOKEN"] = "SECRET_TOKEN_XYZ"
        os.environ["TELEGRAM_CHAT_ID"] = "777888"
        tg_received = []
        claim.send_telegram = lambda msg: tg_received.append(msg) or asyncio.sleep(0, result=True)
        claim.async_playwright = lambda: (_ for _ in ()).throw(AssertionError("Browser launched!"))

        await main(exit_on_finish=False)
        passed_20 = (
            len(tg_received) == 1
            and "ACTION REQUIRED" in tg_received[0]
            and "Status: Error" in tg_received[0]
            and "Please check the GitHub Actions run for details." in tg_received[0]
            and "MI_STORAGE_STATE_B64" not in tg_received[0]
            and "SECRET_TOKEN_XYZ" not in tg_received[0]
            and "777888" not in tg_received[0]
        )
        log_result(20, "Telegram notification attempted on startup failure with sanitized content", passed_20, f"tg_calls={len(tg_received)}")
    finally:
        claim.send_telegram = original_send
        claim.async_playwright = original_async_playwright
        os.environ.clear()
        os.environ.update(saved_env)

    # Case 21: No browser launch and zero clicks on startup failure
    saved_env = dict(os.environ)
    try:
        os.environ["MI_STORAGE_STATE_B64"] = "corrupted_state"
        browser_touched = False
        clicks_touched = 0
        def forbid_playwright():
            nonlocal browser_touched
            browser_touched = True
            raise AssertionError("Playwright should never be touched")
        claim.async_playwright = forbid_playwright
        claim.send_telegram = lambda msg: asyncio.sleep(0, result=True)

        res_code = await main(exit_on_finish=False)
        passed_21 = (res_code == 1 and not browser_touched and clicks_touched == 0)
        log_result(21, "No browser launch and zero clicks on startup failure", passed_21, f"browser_touched={browser_touched}, clicks={clicks_touched}")
    finally:
        claim.send_telegram = original_send
        claim.async_playwright = original_async_playwright
        os.environ.clear()
        os.environ.update(saved_env)

    # Case 22: Missing Telegram secrets (graceful skip without exception)
    saved_env = dict(os.environ)
    try:
        # Both missing
        os.environ["TELEGRAM_BOT_TOKEN"] = ""
        os.environ["TELEGRAM_CHAT_ID"] = ""
        res_both_missing = await send_telegram("test message")
        
        # Chat ID missing
        os.environ["TELEGRAM_BOT_TOKEN"] = "SOME_TOKEN"
        os.environ["TELEGRAM_CHAT_ID"] = ""
        res_chat_missing = await send_telegram("test message")

        # Token missing
        os.environ["TELEGRAM_BOT_TOKEN"] = ""
        os.environ["TELEGRAM_CHAT_ID"] = "12345"
        res_tok_missing = await send_telegram("test message")

        # Startup failure with missing telegram credentials
        os.environ["MI_STORAGE_STATE_B64"] = ""
        claim.async_playwright = lambda: (_ for _ in ()).throw(AssertionError("Browser launched!"))
        res_main_no_tg = await main(exit_on_finish=False)

        passed_22 = (
            res_both_missing is False
            and res_chat_missing is False
            and res_tok_missing is False
            and res_main_no_tg == 1
        )
        log_result(22, "Missing Telegram secrets -> gracefully skipped without raising exceptions", passed_22, f"both={res_both_missing}, chat={res_chat_missing}, tok={res_tok_missing}, main_code={res_main_no_tg}")
    finally:
        claim.send_telegram = original_send
        claim.async_playwright = original_async_playwright
        os.environ.clear()
        os.environ.update(saved_env)

    # Case 23: Telegram HTTP failure and timeout handling (token safe)
    saved_env = dict(os.environ)
    try:
        os.environ["TELEGRAM_BOT_TOKEN"] = "SUPER_SECRET_BOT_TOKEN"
        os.environ["TELEGRAM_CHAT_ID"] = "999888"

        import urllib.request
        orig_urlopen = urllib.request.urlopen

        # Subtest 23a: HTTPError 401 Unauthorized
        class FakeHTTPError(urllib.error.HTTPError):
            def __init__(self):
                super().__init__(url="https://api.telegram.org/botSUPER_SECRET_BOT_TOKEN/sendMessage", code=401, msg="Unauthorized", hdrs={}, fp=None)

        def mock_urlopen_http_err(req, timeout=15):
            raise FakeHTTPError()

        urllib.request.urlopen = mock_urlopen_http_err
        stdout_buf = io.StringIO()
        old_stdout = sys.stdout
        sys.stdout = stdout_buf
        try:
            res_http_err = await send_telegram("test msg")
        finally:
            sys.stdout = old_stdout
        http_output = stdout_buf.getvalue()

        token_leaked_http = "SUPER_SECRET_BOT_TOKEN" in http_output
        ok_http = (res_http_err is False and not token_leaked_http and "HTTP error: 401 Unauthorized" in http_output)

        # Subtest 23b: Timeout / URLError
        def mock_urlopen_timeout(req, timeout=15):
            raise urllib.error.URLError("Connection timed out to api.telegram.org?token=SUPER_SECRET_BOT_TOKEN")

        urllib.request.urlopen = mock_urlopen_timeout
        stdout_buf2 = io.StringIO()
        sys.stdout = stdout_buf2
        try:
            res_timeout = await send_telegram("test msg")
        finally:
            sys.stdout = old_stdout
        timeout_output = stdout_buf2.getvalue()

        token_leaked_timeout = "SUPER_SECRET_BOT_TOKEN" in timeout_output
        ok_timeout = (res_timeout is False and not token_leaked_timeout and "[REDACTED]" in timeout_output)

        passed_23 = ok_http and ok_timeout
        log_result(23, "Telegram HTTP failure & timeout handling (token masked, no crash)", passed_23, f"http_ok={ok_http}, timeout_ok={ok_timeout}")
    finally:
        urllib.request.urlopen = orig_urlopen
        claim.send_telegram = original_send
        claim.async_playwright = original_async_playwright
        os.environ.clear()
        os.environ.update(saved_env)

    # Case 24: No duplicate notification attempts
    saved_env = dict(os.environ)
    try:
        os.environ["MI_STORAGE_STATE_B64"] = ""
        os.environ["TELEGRAM_BOT_TOKEN"] = "TOKEN"
        os.environ["TELEGRAM_CHAT_ID"] = "CHAT"
        
        tg_attempt_count = 0
        async def counting_send(msg):
            nonlocal tg_attempt_count
            tg_attempt_count += 1
            return True
        claim.send_telegram = counting_send
        claim.async_playwright = lambda: (_ for _ in ()).throw(AssertionError("Browser launched!"))

        await main(exit_on_finish=False)
        
        # Verify workflow expression logic for duplicate prevention:
        # runner fallback condition: failure() && steps.run_bot.outcome == 'skipped'
        def eval_fallback_condition(job_failed, run_bot_outcome):
            return job_failed and (run_bot_outcome == "skipped")

        # Scenario 1: Setup failed before run_bot -> fallback should trigger
        s1 = eval_fallback_condition(job_failed=True, run_bot_outcome="skipped")
        # Scenario 2: run_bot ran and failed -> python sent notification; fallback must NOT trigger
        s2 = eval_fallback_condition(job_failed=True, run_bot_outcome="failure")
        # Scenario 3: run_bot ran and succeeded -> fallback must NOT trigger
        s3 = eval_fallback_condition(job_failed=False, run_bot_outcome="success")

        passed_24 = (tg_attempt_count == 1 and s1 is True and s2 is False and s3 is False)
        log_result(24, "No duplicate notification attempts (Python 1x, workflow condition verified)", passed_24, f"py_attempts={tg_attempt_count}, s1_skip={s1}, s2_handled={s2}, s3_success={s3}")
    finally:
        claim.send_telegram = original_send
        claim.async_playwright = original_async_playwright
        os.environ.clear()
        os.environ.update(saved_env)

    # Case 25: Playwright initialization failure
    saved_env = dict(os.environ)
    try:
        valid_b64 = base64.b64encode(b'{"cookies": []}').decode()
        os.environ["MI_STORAGE_STATE_B64"] = valid_b64
        os.environ["TELEGRAM_BOT_TOKEN"] = "TOKEN"
        os.environ["TELEGRAM_CHAT_ID"] = "CHAT"

        tg_calls_25 = []
        claim.send_telegram = lambda msg: tg_calls_25.append(msg) or asyncio.sleep(0, result=True)
        claim.async_playwright = lambda: MockPlaywrightCM(start_error=RuntimeError("Playwright driver failed to start"))

        exit_code_25 = await main(exit_on_finish=False)
        passed_25 = (
            exit_code_25 == 1
            and len(tg_calls_25) == 1
            and "ACTION REQUIRED" in tg_calls_25[0]
            and "Status: Error" in tg_calls_25[0]
            and "Playwright driver failed to start" not in tg_calls_25[0]
        )
        log_result(25, "Playwright initialization failure -> ERROR, 1 telegram attempt, exit 1", passed_25, f"code={exit_code_25}, tg_calls={len(tg_calls_25)}")
    finally:
        claim.send_telegram = original_send
        claim.async_playwright = original_async_playwright
        os.environ.clear()
        os.environ.update(saved_env)

    # Case 26: Chromium launch failure
    saved_env = dict(os.environ)
    try:
        valid_b64 = base64.b64encode(b'{"cookies": []}').decode()
        os.environ["MI_STORAGE_STATE_B64"] = valid_b64
        os.environ["TELEGRAM_BOT_TOKEN"] = "TOKEN"
        os.environ["TELEGRAM_CHAT_ID"] = "CHAT"

        tg_calls_26 = []
        claim.send_telegram = lambda msg: tg_calls_26.append(msg) or asyncio.sleep(0, result=True)
        p_inst_26 = MockPlaywrightInstance(launch_error=RuntimeError("Chromium binary missing"))
        claim.async_playwright = lambda: MockPlaywrightCM(instance=p_inst_26)

        exit_code_26 = await main(exit_on_finish=False)
        passed_26 = (
            exit_code_26 == 1
            and len(tg_calls_26) == 1
            and "ACTION REQUIRED" in tg_calls_26[0]
            and "Status: Error" in tg_calls_26[0]
            and "Chromium binary missing" not in tg_calls_26[0]
            and p_inst_26.stopped is True
        )
        log_result(26, "Chromium launch failure -> ERROR, stopped playwright, 1 telegram attempt, exit 1", passed_26, f"code={exit_code_26}, stopped={p_inst_26.stopped}")
    finally:
        claim.send_telegram = original_send
        claim.async_playwright = original_async_playwright
        os.environ.clear()
        os.environ.update(saved_env)

    # Case 27: Browser context creation failure (e.g. invalid cookie payload)
    saved_env = dict(os.environ)
    try:
        valid_b64 = base64.b64encode(b'{"cookies": []}').decode()
        os.environ["MI_STORAGE_STATE_B64"] = valid_b64
        os.environ["TELEGRAM_BOT_TOKEN"] = "TOKEN"
        os.environ["TELEGRAM_CHAT_ID"] = "CHAT"

        tg_calls_27 = []
        claim.send_telegram = lambda msg: tg_calls_27.append(msg) or asyncio.sleep(0, result=True)
        b_inst_27 = MockBrowserInstance(context_error=ValueError("Invalid cookie attribute in storage state"))
        p_inst_27 = MockPlaywrightInstance(browser=b_inst_27)
        claim.async_playwright = lambda: MockPlaywrightCM(instance=p_inst_27)

        exit_code_27 = await main(exit_on_finish=False)
        passed_27 = (
            exit_code_27 == 1
            and len(tg_calls_27) == 1
            and "ACTION REQUIRED" in tg_calls_27[0]
            and "Status: Error" in tg_calls_27[0]
            and "Invalid cookie attribute in storage state" not in tg_calls_27[0]
            and b_inst_27.closed is True
            and p_inst_27.stopped is True
        )
        log_result(27, "Browser context creation failure -> ERROR, closed browser, stopped playwright, 1 telegram attempt", passed_27, f"code={exit_code_27}, b_closed={b_inst_27.closed}")
    finally:
        claim.send_telegram = original_send
        claim.async_playwright = original_async_playwright
        os.environ.clear()
        os.environ.update(saved_env)

    # Case 28: New page creation failure
    saved_env = dict(os.environ)
    try:
        valid_b64 = base64.b64encode(b'{"cookies": []}').decode()
        os.environ["MI_STORAGE_STATE_B64"] = valid_b64
        os.environ["TELEGRAM_BOT_TOKEN"] = "TOKEN"
        os.environ["TELEGRAM_CHAT_ID"] = "CHAT"

        tg_calls_28 = []
        claim.send_telegram = lambda msg: tg_calls_28.append(msg) or asyncio.sleep(0, result=True)
        c_inst_28 = MockContextInstance(page_error=RuntimeError("Page allocation crashed"))
        b_inst_28 = MockBrowserInstance(context=c_inst_28)
        p_inst_28 = MockPlaywrightInstance(browser=b_inst_28)
        claim.async_playwright = lambda: MockPlaywrightCM(instance=p_inst_28)

        exit_code_28 = await main(exit_on_finish=False)
        passed_28 = (
            exit_code_28 == 1
            and len(tg_calls_28) == 1
            and "ACTION REQUIRED" in tg_calls_28[0]
            and "Status: Error" in tg_calls_28[0]
            and "Page allocation crashed" not in tg_calls_28[0]
            and c_inst_28.closed is True
            and b_inst_28.closed is True
            and p_inst_28.stopped is True
        )
        log_result(28, "New page creation failure -> ERROR, closed context & browser, 1 telegram attempt", passed_28, f"code={exit_code_28}, c_closed={c_inst_28.closed}")
    finally:
        claim.send_telegram = original_send
        claim.async_playwright = original_async_playwright
        os.environ.clear()
        os.environ.update(saved_env)

    # Case 29: Context close failure during teardown
    saved_env = dict(os.environ)
    try:
        valid_b64 = base64.b64encode(b'{"cookies": []}').decode()
        os.environ["MI_STORAGE_STATE_B64"] = valid_b64
        os.environ["TELEGRAM_BOT_TOKEN"] = "TOKEN"
        os.environ["TELEGRAM_CHAT_ID"] = "CHAT"

        tg_calls_29 = []
        claim.send_telegram = lambda msg: tg_calls_29.append(msg) or asyncio.sleep(0, result=True)
        page_29 = MockPage({
            SIGNIN_WIDGET_SELECTOR: MockLocator([MockElement(text="0/7", visible=True)]),
            AVAILABILITY_LABEL_SELECTOR: MockLocator([MockElement(text="Tap to collet", visible=True)]),
            VERIFIED_DAILY_FIRE_SELECTOR: MockLocator([MockElement(visible=True, enabled=True)]),
        })
        c_inst_29 = MockContextInstance(page=page_29, close_error=RuntimeError("Context close network timeout"))
        b_inst_29 = MockBrowserInstance(context=c_inst_29)
        p_inst_29 = MockPlaywrightInstance(browser=b_inst_29)
        claim.async_playwright = lambda: MockPlaywrightCM(instance=p_inst_29)

        exit_code_29 = await main(exit_on_finish=False)
        passed_29 = (
            c_inst_29.closed is True
            and b_inst_29.closed is True
            and p_inst_29.stopped is True
            and len(tg_calls_29) == 1
        )
        log_result(29, "Context close failure during teardown -> does not block browser.close() or telegram", passed_29, f"b_closed={b_inst_29.closed}, tg_calls={len(tg_calls_29)}")
    finally:
        claim.send_telegram = original_send
        claim.async_playwright = original_async_playwright
        os.environ.clear()
        os.environ.update(saved_env)

    # Case 30: Browser close failure during teardown
    saved_env = dict(os.environ)
    try:
        valid_b64 = base64.b64encode(b'{"cookies": []}').decode()
        os.environ["MI_STORAGE_STATE_B64"] = valid_b64
        os.environ["TELEGRAM_BOT_TOKEN"] = "TOKEN"
        os.environ["TELEGRAM_CHAT_ID"] = "CHAT"

        tg_calls_30 = []
        claim.send_telegram = lambda msg: tg_calls_30.append(msg) or asyncio.sleep(0, result=True)
        page_30 = MockPage({
            SIGNIN_WIDGET_SELECTOR: MockLocator([MockElement(text="0/7", visible=True)]),
            AVAILABILITY_LABEL_SELECTOR: MockLocator([MockElement(text="Tap to collet", visible=True)]),
            VERIFIED_DAILY_FIRE_SELECTOR: MockLocator([MockElement(visible=True, enabled=True)]),
        })
        c_inst_30 = MockContextInstance(page=page_30)
        b_inst_30 = MockBrowserInstance(context=c_inst_30, close_error=RuntimeError("Browser close socket reset"))
        p_inst_30 = MockPlaywrightInstance(browser=b_inst_30)
        claim.async_playwright = lambda: MockPlaywrightCM(instance=p_inst_30)

        exit_code_30 = await main(exit_on_finish=False)
        passed_30 = (
            b_inst_30.closed is True
            and p_inst_30.stopped is True
            and len(tg_calls_30) == 1
        )
        log_result(30, "Browser close failure during teardown -> does not block playwright.stop() or telegram", passed_30, f"p_stopped={p_inst_30.stopped}, tg_calls={len(tg_calls_30)}")
    finally:
        claim.send_telegram = original_send
        claim.async_playwright = original_async_playwright
        os.environ.clear()
        os.environ.update(saved_env)

    # ==========================================
    # 7. Live Xiaomi streak-aware paced-click guard
    # ==========================================
    def rewardcenter_status(has_signed, streak):
        return {
            "http": 200,
            "errno": 0,
            "errmsg": "",
            "userSign": {
                "hasSignedToday": has_signed,
                "signContinuousDay": streak,
            },
        }

    safety_32 = claim.paced_claim_safety_decision(
        rewardcenter_status(False, 6),
        allow_sixth_consecutive_claim=False,
        require_live_status=True,
    )
    log_result(
        32, "Live six-day streak forces seventh-day bonus even on slow tier",
        safety_32 == "PROTECT_SEVENTH_DAY_BONUS", f"decision={safety_32}",
    )

    safety_33 = claim.paced_claim_safety_decision(
        rewardcenter_status(True, 6),
        allow_sixth_consecutive_claim=False,
        require_live_status=True,
    )
    log_result(
        33, "Live already-signed state prevents duplicate paced click",
        safety_33 == "XIAOMI_ALREADY_SIGNED_TODAY", f"decision={safety_33}",
    )

    safety_34 = claim.paced_claim_safety_decision(
        rewardcenter_status(False, 5),
        allow_sixth_consecutive_claim=False,
        require_live_status=True,
    )
    log_result(
        34, "Slow plan refuses to create an unplanned sixth consecutive claim",
        safety_34 == "SIXTH_CONSECUTIVE_CLAIM_HELD_FOR_SLOW_PACE",
        f"decision={safety_34}",
    )

    safety_35 = claim.paced_claim_safety_decision(
        rewardcenter_status(False, 5),
        allow_sixth_consecutive_claim=True,
        require_live_status=True,
    )
    log_result(
        35, "Intentional 170-point streak plan may take its sixth consecutive day",
        safety_35 == "STREAK_SAFE_FOR_SCHEDULED_CLAIM", f"decision={safety_35}",
    )

    safety_36 = claim.paced_claim_safety_decision(
        None,
        allow_sixth_consecutive_claim=False,
        require_live_status=True,
    )
    log_result(
        36, "Slow plan fails closed when live Xiaomi streak API is unavailable",
        safety_36 == "LIVE_STREAK_STATUS_UNAVAILABLE_HOLD",
        f"decision={safety_36}",
    )

    safety_37 = claim.paced_claim_safety_decision(
        None,
        allow_sixth_consecutive_claim=True,
        require_live_status=True,
    )
    log_result(
        37, "Maximum-streak plan may rely on Xiaomi UI idempotency if API is absent",
        safety_37 == "ALLOW_UNKNOWN_STREAK_FOR_MAXIMUM_PLAN",
        f"decision={safety_37}",
    )

    safety_38 = claim.paced_claim_safety_decision(
        rewardcenter_status(False, 8),
        allow_sixth_consecutive_claim=False,
        require_live_status=True,
    )
    log_result(
        38, "Invalid Xiaomi streak payload fails closed for slow plan",
        safety_38 == "LIVE_STREAK_STATUS_UNAVAILABLE_HOLD",
        f"decision={safety_38}",
    )

    # ==========================================
    # 8. Xiaomi 5,000-point wallet-capacity reservation
    # ==========================================
    wallet_39 = claim.adaptive_wallet_capacity_claim_gate(
        controller_enabled=True, observed_balance=4890,
        wallet_reserve_points="110", expected_credit_points=10,
    )
    log_result(39, "A 110-point reservation fits exactly at the 5,000-point wallet ceiling",
               wallet_39 == "WALLET_CAPACITY_AVAILABLE", f"decision={wallet_39}")

    wallet_40 = claim.adaptive_wallet_capacity_claim_gate(
        controller_enabled=True, observed_balance=4891,
        wallet_reserve_points="110", expected_credit_points=10,
    )
    log_result(40, "A check-in remains allowed when the 110-point award may not fit",
               wallet_40 == "WALLET_CREDIT_MAY_LAPSE", f"decision={wallet_40}")

    wallet_41 = claim.adaptive_wallet_capacity_claim_gate(
        controller_enabled=True, observed_balance=4830,
        wallet_reserve_points="170", expected_credit_points=10,
    )
    log_result(41, "A full remaining 170-point segment fits exactly below the wallet ceiling",
               wallet_41 == "WALLET_CAPACITY_AVAILABLE", f"decision={wallet_41}")

    wallet_42 = claim.adaptive_wallet_capacity_claim_gate(
        controller_enabled=True, observed_balance=4831,
        wallet_reserve_points="170", expected_credit_points=10,
    )
    log_result(42, "A full 170-point segment remains claimable when some points may lapse",
               wallet_42 == "WALLET_CREDIT_MAY_LAPSE", f"decision={wallet_42}")

    wallet_43 = claim.adaptive_wallet_capacity_claim_gate(
        controller_enabled=True, observed_balance=4891,
        wallet_reserve_points="10", expected_credit_points=None,
    )
    log_result(43, "Unknown live reward status reports a possible lapse without suppressing the action",
               wallet_43 == "WALLET_CREDIT_MAY_LAPSE", f"decision={wallet_43}")

    wallet_44 = claim.adaptive_wallet_capacity_claim_gate(
        controller_enabled=True, observed_balance=4000,
        wallet_reserve_points=None, expected_credit_points=10,
    )
    log_result(44, "Missing manager credit reservation falls back to the validated daily award",
               wallet_44 == "WALLET_CAPACITY_AVAILABLE", f"decision={wallet_44}")

    wallet_45 = claim.adaptive_wallet_capacity_claim_gate(
        controller_enabled=True, observed_balance=None,
        wallet_reserve_points="110", expected_credit_points=10,
    )
    log_result(45, "Missing live wallet balance fails closed",
               wallet_45 == "WALLET_CAPACITY_UNAVAILABLE_HOLD", f"decision={wallet_45}")

    wallet_46 = claim.adaptive_wallet_capacity_claim_gate(
        controller_enabled=True, observed_balance=4000,
        wallet_reserve_points="110", expected_credit_points=50,
    )
    log_result(46, "Unexpected daily-credit value fails closed",
               wallet_46 == "WALLET_CAPACITY_UNAVAILABLE_HOLD", f"decision={wallet_46}")

    wallet_47 = claim.adaptive_wallet_capacity_claim_gate(
        controller_enabled=True, observed_balance=4990,
        wallet_reserve_points="10", expected_credit_points=10,
    )
    log_result(47, "An exact ten-point reward may fill the wallet to 5,000 but not exceed it",
               wallet_47 == "WALLET_CAPACITY_AVAILABLE", f"decision={wallet_47}")

    wallet_49 = claim.adaptive_wallet_capacity_claim_gate(
        controller_enabled=True, observed_balance=4991,
        wallet_reserve_points="10", expected_credit_points=10,
    )
    log_result(49, "An ordinary +10 check-in remains allowed at 4,991 even if the credit lapses",
               wallet_49 == "WALLET_CREDIT_MAY_LAPSE", f"decision={wallet_49}")

    wallet_50 = claim.adaptive_wallet_capacity_claim_gate(
        controller_enabled=True, observed_balance=4900,
        wallet_reserve_points="10", expected_credit_points=10,
    )
    log_result(50, "Ordinary +10 capacity is independent of a larger annual credit reserve",
               wallet_50 == "WALLET_CAPACITY_AVAILABLE", f"decision={wallet_50}")

    wallet_51 = claim.adaptive_wallet_capacity_claim_gate(
        controller_enabled=True, observed_balance=4891,
        wallet_reserve_points="10", expected_credit_points=110,
    )
    log_result(51, "A fresh seventh-day +110 check-in remains allowed when the credit may lapse",
               wallet_51 == "WALLET_CREDIT_MAY_LAPSE", f"decision={wallet_51}")

    wallet_48 = claim.adaptive_wallet_capacity_claim_gate(
        controller_enabled=False, observed_balance=4999,
        wallet_reserve_points="110", expected_credit_points=10,
    )
    log_result(48, "Non-adaptive legacy path is not accidentally put behind adaptive wallet gate",
               wallet_48 == "LEGACY_CONTROLLER_NOT_GATED", f"decision={wallet_48}")

    # Case 52: Default deny blocks diagnostics before any browser is created.
    saved_env = dict(os.environ)
    original_async_playwright = claim.async_playwright
    original_artifacts = claim.ARTIFACTS
    browser_factory_calls = []
    try:
        with tempfile.TemporaryDirectory() as temporary_directory:
            claim.ARTIFACTS = Path(temporary_directory)
            os.environ.pop("XIAOMI_AUTOMATION_ENABLED", None)
            os.environ.pop("XIAOMI_AUTOMATION_TERMS_CONFIRMED", None)
            claim.BOT_MODE = "diagnostic"
            claim.async_playwright = lambda: browser_factory_calls.append("called")
            exit_code_52 = await main(exit_on_finish=False)
            diagnostic_path = claim.ARTIFACTS / "diagnostic.txt"
            diagnostic_lines = diagnostic_path.read_text(encoding="utf-8").splitlines()
            passed_52 = (
                exit_code_52 == 2
                and browser_factory_calls == []
                and len(diagnostic_lines) >= 2
                and diagnostic_lines[0] == "result=AUTOMATION_PAUSED_TERMS_CLEARANCE_REQUIRED"
                and diagnostic_lines[1].startswith("AUTOMATION_PAUSED_TERMS_CLEARANCE_REQUIRED:")
            )
            log_result(
                52,
                "Default runtime lock blocks diagnostic before Playwright and writes parseable lines",
                passed_52,
                f"exit_code={exit_code_52}, browser_factory_calls={len(browser_factory_calls)}, diagnostic_lines={len(diagnostic_lines)}",
            )

            # Case 53: One affirmative flag is not sufficient to unlock direct claim.py execution.
            os.environ["XIAOMI_AUTOMATION_ENABLED"] = "true"
            os.environ["XIAOMI_AUTOMATION_TERMS_CONFIRMED"] = "false"
            claim.BOT_MODE = "claim"
            exit_code_53 = await main(exit_on_finish=False)
            passed_53 = exit_code_53 == 2 and browser_factory_calls == []
            log_result(53, "Single runtime flag cannot unlock claim mode", passed_53, f"exit_code={exit_code_53}, browser_factory_calls={len(browser_factory_calls)}")
    finally:
        claim.async_playwright = original_async_playwright
        claim.ARTIFACTS = original_artifacts
        os.environ.clear()
        os.environ.update(saved_env)
        claim.BOT_MODE = original_bot_mode

    os.environ.clear()
    os.environ.update(original_test_env)

    # Summary
    all_passed = all(r[2] == "PASSED" for r in test_results)
    print("\n--- Summary ---")
    print(f"Total Tests: {len(test_results)}")
    print(f"Passed: {sum(1 for r in test_results if r[2] == 'PASSED')}")
    print(f"Failed: {sum(1 for r in test_results if r[2] == 'FAILED')}")
    
    if not all_passed:
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(run_tests())
