import asyncio
import sys
import os
import re
from pathlib import Path

# Add project root to sys.path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from playwright.async_api import TimeoutError as PlaywrightTimeoutError

import claim
from claim import (
    inspect_daily_fire_state,
    dispatch_claim_gate,
    get_points_balance,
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
        if default_wallet:
            if POINTS_BALANCE_SELECTOR not in self._locators and POINTS_CURRENT_SELECTOR not in self._locators:
                self._locators[POINTS_BALANCE_SELECTOR] = MockLocator([MockElement(text="0", visible=True)])
        if default_streak:
            if SIGNIN_STREAK_SELECTOR not in self._locators:
                self._locators[SIGNIN_STREAK_SELECTOR] = MockLocator([MockElement(text="0/7", visible=True)])

    def locator(self, selector):
        return self._locators.get(selector, MockLocator([]))


async def run_tests():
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

    # Case 3: AVAILABLE with missing streak counter -> UNKNOWN
    page_3 = MockPage({
        SIGNIN_WIDGET_SELECTOR: MockLocator([MockElement(text="Tap to collet", visible=True)]),
        AVAILABILITY_LABEL_SELECTOR: MockLocator([MockElement(text="Tap to collet", visible=True)]),
        VERIFIED_DAILY_FIRE_SELECTOR: MockLocator([MockElement(visible=True, enabled=True)]),
        SIGNIN_STREAK_SELECTOR: MockLocator([]),  # count 0 (missing streak)
    }, default_streak=False)
    s3, c3, r3 = await inspect_daily_fire_state(page_3)
    gate_res_3, _, clicks_3 = await dispatch_claim_gate(page=page_3, claim_state=s3, target_control=c3, bot_mode="claim", enable_claim=True, selector=VERIFIED_DAILY_FIRE_SELECTOR)
    passed_3 = (s3 == "UNKNOWN" and c3 is None and gate_res_3 == "CLAIM_STATE_UNCERTAIN" and clicks_3 == 0)
    log_result(3, "AVAILABLE with missing streak counter -> UNKNOWN (0 clicks)", passed_3, f"state={s3}, gate={gate_res_3}, clicks={clicks_3}")

    # Case 4: AVAILABLE with invalid streak text -> UNKNOWN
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
        if s_inv != "UNKNOWN" or cl_inv != 0:
            case_4_passed = False
            break
    log_result(4, "AVAILABLE with invalid streak text -> UNKNOWN (0 clicks)", case_4_passed, f"tested {len(invalid_streak_cases)} invalid streaks")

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
        s8a == "UNKNOWN" and cl_8a == 0 and
        s8b == "UNKNOWN" and cl_8b == 0 and
        s8c == "UNKNOWN" and cl_8c == 0 and
        s8d == "UNKNOWN" and cl_8d == 0
    )
    log_result(8, "Partial or contradictory DOM combinations -> UNKNOWN (0 clicks)", passed_8, f"8a={s8a}, 8b={s8b}, 8c={s8c}, 8d={s8d}")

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
    passed_13 = (s13 == "AVAILABLE" and g_res_13 == "CLAIM_STATE_UNCERTAIN" and cl_13 == 0 and fire_13.clicked_count == 0)
    log_result(13, "Pre-click recheck: label changes unexpectedly -> CLAIM_STATE_UNCERTAIN (0 clicks)", passed_13, f"res={g_res_13}, clicks={cl_13}")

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
    passed_14 = (s14 == "AVAILABLE" and g_res_14 == "CLAIM_STATE_UNCERTAIN" and cl_14 == 0 and fire_14.clicked_count == 0)
    log_result(14, "Pre-click recheck: streak becomes invalid -> CLAIM_STATE_UNCERTAIN (0 clicks)", passed_14, f"res={g_res_14}, clicks={cl_14}")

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
    passed_17 = (s17 == "AVAILABLE" and g_res_17 == "CLAIM_STATE_UNCERTAIN" and cl_17 == 0 and fire_17.clicked_count == 0)
    log_result(17, "Pre-click recheck exception -> CLAIM_STATE_UNCERTAIN (0 clicks)", passed_17, f"res={g_res_17}, clicks={cl_17}")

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
