import asyncio
import base64
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit
import urllib.error
import urllib.parse
import urllib.request

from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeoutError

TARGET_URL = "https://m.store.mi.com/in/user/points-center"
ARTIFACTS = Path("artifacts")
ARTIFACTS.mkdir(exist_ok=True)

# Exact configuration environment variables
ENABLE_DAILY_CLAIM = os.getenv("ENABLE_DAILY_CLAIM", os.getenv("CLAIM_ENABLED", "false")).strip().lower() == "true"
CLAIM_BUTTON_SELECTOR = os.getenv("CLAIM_BUTTON_SELECTOR", "").strip()
BOT_MODE = os.getenv("BOT_MODE", "diagnostic").strip().lower()

# Forensically verified DOM selectors for Xiaomi India Points Center
SIGNIN_WIDGET_SELECTOR = ".points-center__signin"
SIGNIN_STREAK_SELECTOR = ".points-center__signin-num-value"
VERIFIED_DAILY_FIRE_SELECTOR = ".points-center__signin .points-center__signin-btn"
AVAILABILITY_LABEL_SELECTOR = ".points-center__signin-hand-text"
POINTS_BALANCE_SELECTOR = ".points-center__coin"
POINTS_CURRENT_SELECTOR = ".points-center__coin-current"
POINTS_ACTIVE_SELECTOR = ".points-center__coin-active"

# Match the single daily fire/check-in action availability label.
AVAILABLE_ACTION_TEXT = re.compile(r"^tap\s*to\s*col(?:lect|let)$", re.IGNORECASE)

# Match verified streak progress values for completed state (1/7 through 7/7)
COMPLETED_STREAK_PATTERN = re.compile(r"^[1-7]\s*/\s*7$")

# Match valid streak progress values for available state (0/7 through 7/7)
VALID_STREAK_PATTERN = re.compile(r"^[0-7]\s*/\s*7$")

# Positive completion evidence inside the sign-in widget or page
ALREADY_CLAIMED_TEXT = re.compile(
    r"(?:already\s*checked\s*in|checked\s*in\s*today|come\s*back\s*tomorrow|"
    r"collected\s*today|claimed\s*today|daily\s*check[\s-]*in\s*complete|"
    r"check[\s-]*in\s*tomorrow|already\s*collected|already\s*claimed|\bchecked\s*in\b)",
    re.IGNORECASE,
)
LOGIN_TEXT = re.compile(r"(?:please\s*log\s*in|sign\s*in\s*to\s*continue|account\s*login)", re.I)
ANDROID_RESTRICTION_TEXT = re.compile(
    r"(?:supports?\s*visitors?\s*using\s*android|only\s*supports?\s*android|"
    r"open\s*in\s*(?:mi\s*)?(?:store\s*)?app|please\s*use\s*android)",
    re.IGNORECASE,
)


def sanitize_url(url: str) -> str:
    """Strips query parameters and fragments so credentials or tickets are never logged."""
    if not url:
        return ""
    try:
        parts = urlsplit(url)
        return f"{parts.scheme}://{parts.netloc}{parts.path}"
    except Exception:
        return "[sanitized-url]"


def sanitize_message(message: str, secret: str = "") -> str:
    """Strips query strings from URLs in messages and redacts specified secrets and credentials."""
    if not message:
        return ""
    cleaned = re.sub(r"(\?[^ \t\r\n\"'<>]*)", "?[REDACTED]", message)
    if secret and len(secret) > 4:
        cleaned = cleaned.replace(secret, "[REDACTED]")

    # Explicitly redact sensitive environment secrets
    for env_var in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "MI_STORAGE_STATE_B64"):
        val = os.getenv(env_var, "").strip()
        if val and len(val) > 4:
            cleaned = cleaned.replace(val, "[REDACTED]")

    # Redact common cookie/session patterns if serialized into error string
    cleaned = re.sub(r"('name':\s*'[^']+',\s*'value':\s*)'[^']+'", r"\1'[REDACTED]'", cleaned)
    cleaned = re.sub(r"(\"name\":\s*\"[^\"]+\",\s*\"value\":\s*)\"[^\"]+\"", r"\1\"[REDACTED]\"", cleaned)
    return cleaned


def load_storage_state():
    encoded = os.getenv("MI_STORAGE_STATE_B64", "").strip()
    if not encoded:
        raise RuntimeError("Missing MI_STORAGE_STATE_B64 GitHub Secret.")
    try:
        raw = base64.b64decode(encoded, validate=True)
        state = json.loads(raw.decode("utf-8"))
        if not isinstance(state, dict) or not isinstance(state.get("cookies"), list):
            raise ValueError("Storage state JSON must contain a cookies array.")
        return state
    except Exception as exc:
        raise RuntimeError(f"MI_STORAGE_STATE_B64 is not valid Playwright storage state: {exc}") from exc


async def get_points_balance(page):
    """
    Extract the user's primary Mi Points balance from the dedicated wallet DOM locator
    (.points-center__coin-current or .points-center__coin).
    Avoids matching promotional task text (e.g., '1 Mi Points' on shopping cards)
    or streak progress counters (e.g., '0/7').
    """
    try:
        current_locator = page.locator(POINTS_CURRENT_SELECTOR)
        if await current_locator.count() == 1:
            raw_text = (await current_locator.first.inner_text()).strip()
            match = re.search(r"(\d[\d,]*)", raw_text)
            if match:
                return match.group(1).replace(",", "")

        coin_locator = page.locator(POINTS_BALANCE_SELECTOR)
        if await coin_locator.count() == 1:
            raw_text = (await coin_locator.first.inner_text()).strip()
            match = re.search(r"(\d[\d,]*)", raw_text)
            if match:
                return match.group(1).replace(",", "")
    except Exception:
        pass
    return None


async def send_telegram(message):
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("Telegram not configured; skipping notification.")
        return False

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": message}).encode()
    request = urllib.request.Request(url, data=data, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            if response.status != 200:
                print(f"Telegram notification returned HTTP {response.status}")
                return False
            return True
    except urllib.error.HTTPError as exc:
        # Never log raw exc or exc.url because it exposes the bot token
        print(f"Telegram notification HTTP error: {exc.code} {exc.reason}")
        return False
    except Exception as exc:
        safe_err = sanitize_message(str(exc), secret=token)
        print(f"Telegram notification failed: {type(exc).__name__}: {safe_err}")
        return False


async def inspect_candidate_elements(page):
    """
    Safely inspect interactive candidate elements in diagnostic mode to assist
    in validating a unique selector. Omits any sensitive data or values.
    """
    try:
        elements_info = await page.evaluate(
            """() => {
                const candidates = [];
                const selectorList = ['button', 'a', '[role="button"]', '[class*="fire"]', '[class*="check"]', '[class*="claim"]', '[class*="point"]'];
                const elements = document.querySelectorAll(selectorList.join(','));
                const seen = new Set();
                for (const el of elements) {
                    if (seen.has(el)) continue;
                    seen.add(el);
                    const rect = el.getBoundingClientRect();
                    if (rect.width > 0 && rect.height > 0) {
                        const rawText = (el.innerText || el.textContent || '').trim().replace(/\\s+/g, ' ');
                        const text = rawText.slice(0, 50);
                        const className = typeof el.className === 'string' ? el.className.trim() : '';
                        candidates.push({
                            tag: el.tagName.toLowerCase(),
                            id: el.id || '',
                            class: className.slice(0, 100),
                            role: el.getAttribute('role') || '',
                            ariaLabel: el.getAttribute('aria-label') || '',
                            text: text,
                            y: Math.round(rect.top)
                        });
                    }
                    if (candidates.length >= 20) break;
                }
                return candidates;
            }"""
        )
        return elements_info
    except Exception as exc:
        return [{"error": f"Candidate inspection failed: {exc}"}]


async def inspect_daily_fire_state(page):
    """
    Perform strict fail-closed three-state inspection of Xiaomi's Daily Fire control.

    States:
    - AVAILABLE:
        1. Points Center wallet evidence (.points-center__coin or .points-center__coin-current)
           exists uniquely and is visible.
        2. Sign-in widget (.points-center__signin) exists uniquely and is visible.
        3. Availability label exists uniquely, is visible, and normalized text positively
           matches 'Tap to collet' or 'Tap to collect'.
        4. Fire target exists uniquely, is visible, and is enabled.
        5. No contradictory completed streak (e.g. not 1/7 through 7/7).
    - CLAIMED:
        1. Points Center wallet evidence exists uniquely and is visible.
        2. Sign-in widget exists uniquely and is visible.
        3. Streak progress element (.points-center__signin-num-value) exists uniquely,
           is visible, and normalized text matches '1/7' through '7/7'.
        4. Fire target (.points-center__signin .points-center__signin-btn) is absent (count == 0).
        5. Availability label (.points-center__signin-hand-text) is absent (count == 0).
    - UNKNOWN:
        Any incomplete, contradictory, ambiguous, or unexpected DOM state.
        Timeout or any exception during DOM inspection.
        Never permits a click.

    Returns:
        (state, target_control, details_reason)
        state is strictly: 'AVAILABLE', 'CLAIMED', or 'UNKNOWN'
    """
    try:
        # 1. Sign-in widget verification
        widget_locator = page.locator(SIGNIN_WIDGET_SELECTOR)
        widget_count = await widget_locator.count()
        if widget_count != 1:
            return (
                "UNKNOWN",
                None,
                f"Sign-in widget '{SIGNIN_WIDGET_SELECTOR}' count is {widget_count} (expected exactly 1).",
            )
        widget = widget_locator.first
        if not await widget.is_visible():
            return (
                "UNKNOWN",
                None,
                f"Sign-in widget '{SIGNIN_WIDGET_SELECTOR}' is not visible.",
            )

        # 2. Points Center wallet evidence verification
        current_locator = page.locator(POINTS_CURRENT_SELECTOR)
        coin_locator = page.locator(POINTS_BALANCE_SELECTOR)
        has_current = (await current_locator.count() == 1) and (await current_locator.first.is_visible())
        has_coin = (await coin_locator.count() == 1) and (await coin_locator.first.is_visible())
        if not (has_current or has_coin):
            return (
                "UNKNOWN",
                None,
                "Points Center wallet evidence (.points-center__coin / .points-center__coin-current) is missing or not visible.",
            )

        # 3. Inspect streak progress counter
        streak_locator = page.locator(SIGNIN_STREAK_SELECTOR)
        streak_count = await streak_locator.count()
        if streak_count != 1:
            return (
                "UNKNOWN",
                None,
                f"Streak progress counter '{SIGNIN_STREAK_SELECTOR}' count is {streak_count} (expected exactly 1).",
            )
        streak_el = streak_locator.first
        if not await streak_el.is_visible():
            return (
                "UNKNOWN",
                None,
                f"Streak progress counter '{SIGNIN_STREAK_SELECTOR}' is not visible.",
            )
        raw_streak = await streak_el.inner_text()
        streak_val = re.sub(r"\s+", "", raw_streak).strip()

        # 4. Inspect interactive fire controls
        label_locator = page.locator(AVAILABILITY_LABEL_SELECTOR)
        label_count = await label_locator.count()

        fire_locator = page.locator(VERIFIED_DAILY_FIRE_SELECTOR)
        fire_count = await fire_locator.count()

        # 1. State: Both controls ABSENT -> Check for CLAIMED completed state
        if fire_count == 0 and label_count == 0:
            if streak_val and COMPLETED_STREAK_PATTERN.match(streak_val):
                return (
                    "CLAIMED",
                    None,
                    f"Confirmed completed daily check-in (streak progress: '{streak_val}', fire target count=0, label count=0).",
                )
            return (
                "UNKNOWN",
                None,
                f"Daily fire button and label are absent, but streak progress '{streak_val}' is not a valid completed streak (1/7 through 7/7).",
            )

        # 2. State: Both controls PRESENT -> Check for AVAILABLE state
        # (Streak progress may carry over from yesterday, e.g. 1/7 through 7/7)
        if fire_count == 1 and label_count == 1:
            if not streak_val or not VALID_STREAK_PATTERN.match(streak_val):
                return (
                    "UNKNOWN",
                    None,
                    f"Streak counter text '{streak_val}' is invalid (expected 0/7 through 7/7).",
                )

            label_el = label_locator.first
            if not await label_el.is_visible():
                return (
                    "UNKNOWN",
                    None,
                    f"Availability label '{AVAILABILITY_LABEL_SELECTOR}' is not visible.",
                )

            raw_label = await label_el.inner_text()
            normalized_label = re.sub(r"\s+", " ", raw_label).strip()
            if not normalized_label:
                return (
                    "UNKNOWN",
                    None,
                    f"Availability label '{AVAILABILITY_LABEL_SELECTOR}' is empty.",
                )

            if not AVAILABLE_ACTION_TEXT.match(normalized_label):
                return (
                    "UNKNOWN",
                    None,
                    f"Availability label text '{normalized_label}' did not match expected available pattern ('Tap to collet' / 'Tap to collect').",
                )

            fire_el = fire_locator.first
            if not await fire_el.is_visible():
                return (
                    "UNKNOWN",
                    None,
                    f"Daily fire target '{VERIFIED_DAILY_FIRE_SELECTOR}' is not visible.",
                )

            if hasattr(fire_el, "is_enabled") and not await fire_el.is_enabled():
                return (
                    "UNKNOWN",
                    None,
                    f"Daily fire target '{VERIFIED_DAILY_FIRE_SELECTOR}' is not enabled.",
                )

            return (
                "AVAILABLE",
                fire_el,
                f"Daily fire control is confirmed AVAILABLE (streak: '{streak_val}', label: '{normalized_label}', fire target count=1, visible=True).",
            )

        # 3. Partial, ambiguous, or contradictory DOM (e.g. fire_count != label_count, or count > 1)
        return (
            "UNKNOWN",
            None,
            f"Partial or contradictory DOM: fire target count={fire_count}, label count={label_count}, streak='{streak_val}'.",
        )

    except Exception as exc:
        return (
            "UNKNOWN",
            None,
            f"Exception during Daily Fire state inspection: {type(exc).__name__}: {sanitize_message(str(exc))}",
        )


async def find_daily_control(page):
    """Backwards-compatible helper wrapping inspect_daily_fire_state."""
    state, control, reason = await inspect_daily_fire_state(page)
    if state == "AVAILABLE":
        return ("verified forensic selector", control, None, None)
    return (
        None,
        None,
        reason,
        "DAILY_FIRE_CONTROL_NOT_CONFIRMED" if state == "UNKNOWN" else "ALREADY_CLAIMED_NO_ACTION",
    )


async def dispatch_claim_gate(page, claim_state, target_control, bot_mode=None, enable_claim=None, selector=None):
    """
    Enforces the fail-closed claim click gate.
    All 5 conditions must be strictly satisfied before any click:
    1. State is strictly AVAILABLE.
    2. bot_mode == "claim".
    3. enable_claim is True.
    4. selector matches VERIFIED_DAILY_FIRE_SELECTOR exactly.
    5. Target count is exactly 1 and it is visible immediately prior to interaction.

    Returns:
        (gate_result, details_list, clicks_dispatched)
    """
    if bot_mode is None:
        bot_mode = BOT_MODE
    if enable_claim is None:
        enable_claim = ENABLE_DAILY_CLAIM
    if selector is None:
        selector = CLAIM_BUTTON_SELECTOR

    gate_details = []

    if claim_state == "CLAIMED":
        gate_details.append("Sign-in widget indicates daily check-in is already complete; no click dispatched.")
        return ("ALREADY_CLAIMED_NO_ACTION", gate_details, 0)

    if claim_state == "UNKNOWN":
        gate_details.append("Daily Fire state could not be verified confidently; refusing to click (fail-closed).")
        return ("CLAIM_STATE_UNCERTAIN", gate_details, 0)

    if claim_state != "AVAILABLE":
        gate_details.append(f"Unexpected state '{claim_state}'; refusing click.")
        return ("CLAIM_STATE_UNCERTAIN", gate_details, 0)

    gate_details.append("Daily fire control presence: confirmed")

    if bot_mode != "claim":
        gate_details.append("BOT_MODE is not exactly 'claim'; no click dispatched.")
        return ("DIAGNOSTIC_ONLY", gate_details, 0)

    if not enable_claim:
        gate_details.append("ENABLE_DAILY_CLAIM is false; no click dispatched.")
        return ("DIAGNOSTIC_ONLY", gate_details, 0)

    if not selector:
        gate_details.append("Explicit claim selector is missing; refusing to click.")
        return ("DAILY_FIRE_CONTROL_NOT_CONFIRMED", gate_details, 0)

    if selector != VERIFIED_DAILY_FIRE_SELECTOR:
        gate_details.append(
            f"Configured selector '{selector}' does not match verified selector "
            f"'{VERIFIED_DAILY_FIRE_SELECTOR}'; refusing click."
        )
        return ("DAILY_FIRE_CONTROL_NOT_CONFIRMED", gate_details, 0)

    if target_control is None:
        gate_details.append("Target control element is None; refusing to click.")
        return ("DAILY_FIRE_CONTROL_NOT_CONFIRMED", gate_details, 0)

    # Immediate pre-click safety rechecks (fail-closed)
    try:
        # 1. Recheck streak counter count, visibility, and validity (0/7 through 7/7)
        streak_locator = page.locator(SIGNIN_STREAK_SELECTOR)
        if await streak_locator.count() != 1:
            stk_count = await streak_locator.count()
            gate_details.append(
                f"Pre-click recheck failed: streak counter '{SIGNIN_STREAK_SELECTOR}' "
                f"count is {stk_count} (expected exactly 1); refusing to click."
            )
            return ("CLAIM_STATE_UNCERTAIN", gate_details, 0)

        streak_el = streak_locator.first
        if not await streak_el.is_visible():
            gate_details.append(
                f"Pre-click recheck failed: streak counter '{SIGNIN_STREAK_SELECTOR}' is not visible; refusing to click."
            )
            return ("CLAIM_STATE_UNCERTAIN", gate_details, 0)

        raw_streak = await streak_el.inner_text()
        normalized_streak = re.sub(r"\s+", "", raw_streak).strip()
        if not VALID_STREAK_PATTERN.match(normalized_streak):
            gate_details.append(
                f"Pre-click recheck failed: streak counter text '{normalized_streak}' is invalid (expected 0/7 through 7/7); refusing to click."
            )
            return ("CLAIM_STATE_UNCERTAIN", gate_details, 0)

        # 2. Recheck availability label count
        label_locator = page.locator(AVAILABILITY_LABEL_SELECTOR)
        if await label_locator.count() != 1:
            lbl_count = await label_locator.count()
            gate_details.append(
                f"Pre-click recheck failed: availability label '{AVAILABILITY_LABEL_SELECTOR}' "
                f"count is {lbl_count} (expected exactly 1); refusing to click."
            )
            return ("CLAIM_STATE_UNCERTAIN", gate_details, 0)

        # 2. Recheck availability label visibility
        label_el = label_locator.first
        if not await label_el.is_visible():
            gate_details.append(
                f"Pre-click recheck failed: availability label '{AVAILABILITY_LABEL_SELECTOR}' "
                f"is not visible; refusing to click."
            )
            return ("CLAIM_STATE_UNCERTAIN", gate_details, 0)

        # 3. Read current text and normalize whitespace
        raw_label = await label_el.inner_text()
        normalized_label = re.sub(r"\s+", " ", raw_label).strip()

        # 4. Require it still to match the positive AVAILABLE_ACTION_TEXT pattern
        if not AVAILABLE_ACTION_TEXT.match(normalized_label):
            gate_details.append(
                f"Pre-click recheck failed: availability label text '{normalized_label}' "
                f"no longer matches expected pattern ('Tap to collet' / 'Tap to collect'); refusing to click."
            )
            return ("CLAIM_STATE_UNCERTAIN", gate_details, 0)

        # 5. Recheck fire target count, visibility, and enabled state
        target_locator = page.locator(VERIFIED_DAILY_FIRE_SELECTOR)
        if await target_locator.count() != 1:
            fire_count = await target_locator.count()
            gate_details.append(
                f"Pre-click recheck failed: target fire control count is {fire_count} (expected 1); refusing to click."
            )
            return ("DAILY_FIRE_CONTROL_NOT_CONFIRMED", gate_details, 0)

        fresh_target = target_locator.first
        if not await fresh_target.is_visible():
            gate_details.append(
                "Pre-click recheck failed: target fire control is not visible; refusing to click."
            )
            return ("DAILY_FIRE_CONTROL_NOT_CONFIRMED", gate_details, 0)

        if hasattr(fresh_target, "is_enabled") and not await fresh_target.is_enabled():
            gate_details.append(
                "Pre-click recheck failed: target fire control is disabled; refusing to click."
            )
            return ("DAILY_FIRE_CONTROL_NOT_CONFIRMED", gate_details, 0)

        # 7. Dispatch exactly one click only after all checks pass using the fresh verified locator
        await fresh_target.click(timeout=10000)
        return ("CLICK_DISPATCHED", gate_details, 1)

    except Exception as exc:
        safe_err = sanitize_message(str(exc))
        gate_details.append(
            f"Pre-click recheck raised exception: {type(exc).__name__}: {safe_err}; refusing to click."
        )
        return ("CLAIM_STATE_UNCERTAIN", gate_details, 0)


async def handle_startup_failure(error_msg: str, details: list = None):
    """Backwards-compatible helper for recording startup errors and dispatching notification."""
    if details is None:
        details = []

    report = [
        "result=ERROR",
        f"target={TARGET_URL}",
        f"landed_location={TARGET_URL}",
        f"mode={BOT_MODE}",
        f"enable_daily_claim={ENABLE_DAILY_CLAIM}",
        f"selector_configured={'yes' if CLAIM_BUTTON_SELECTOR else 'no'}",
        f"points_balance_selector={POINTS_BALANCE_SELECTOR}",
        f"verified_fire_selector={VERIFIED_DAILY_FIRE_SELECTOR}",
        f"Startup initialization failed: {error_msg}",
        *details,
    ]
    try:
        (ARTIFACTS / "diagnostic.txt").write_text("\n".join(report), encoding="utf-8")
    except Exception:
        pass

    summary = (
        "Xiaomi Daily Fire Check-in: ERROR\n"
        f"Mode: {BOT_MODE} | Daily Claim Enabled: {ENABLE_DAILY_CLAIM}\n"
        "Points before: not detected\n"
        "Points after: not detected\n"
        "7th-day streak bonus: Xiaomi-managed; no separate action\n"
        f"Startup failure: {error_msg}"
    )
    print(summary)
    await send_telegram(summary)


async def main(exit_on_finish=True):
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    screenshot_path = ARTIFACTS / f"points-center-{timestamp}.png"
    result = "UNKNOWN"
    details = []
    before_points = None
    after_points = None
    page_location = TARGET_URL
    candidate_elements = []
    claim_state = "UNKNOWN"
    control = None
    target_control = None
    label = None
    client_ua = "unknown"
    client_viewport = {}
    has_touch = False
    touch_points = 0
    android_restriction_detected = False

    playwright = None
    browser = None
    context = None
    page = None

    try:
        # 1. Startup initialization & storage state loading
        state = load_storage_state()

        # 2. Browser & Context initialization
        playwright = await async_playwright().start()
        browser = await playwright.chromium.launch(headless=True)
        device = playwright.devices["Pixel 7"]
        context = await browser.new_context(
            **device,
            storage_state=state,
            locale="en-IN",
            timezone_id="Asia/Kolkata",
        )
        page = await context.new_page()

        # 3. Page navigation and interaction
        response = await page.goto(TARGET_URL, wait_until="domcontentloaded", timeout=60000)
        if response:
            details.append(f"HTTP status: {response.status}")
        try:
            await page.wait_for_load_state("networkidle", timeout=15000)
        except PlaywrightTimeoutError:
            details.append("Network-idle wait timed out; proceeding with loaded DOM.")
        await page.wait_for_timeout(2500)

        page_location = sanitize_url(page.url)
        page_text = await page.locator("body").inner_text(timeout=15000)

        # 3.1 Points balance detection from dedicated wallet DOM element
        before_points = await get_points_balance(page)
        details.append(
            f"Mi Points balance ({POINTS_BALANCE_SELECTOR}): "
            f"{'yes (' + before_points + ')' if before_points is not None else 'not detected'}"
        )

        # 3.2 Collect client environment and mobile emulation diagnostics
        client_ua = await page.evaluate("() => navigator.userAgent")
        client_viewport = await page.evaluate(
            "() => ({ width: window.innerWidth, height: window.innerHeight, dpr: window.devicePixelRatio })"
        )
        has_touch = await page.evaluate(
            "() => ('ontouchstart' in window) || (navigator.maxTouchPoints > 0)"
        )
        touch_points = await page.evaluate("() => navigator.maxTouchPoints || 0")
        android_restriction_detected = bool(ANDROID_RESTRICTION_TEXT.search(page_text))

        # 3.3 Diagnostic inspection of verified daily fire selector
        verified_loc = page.locator(VERIFIED_DAILY_FIRE_SELECTOR)
        v_count = await verified_loc.count()
        if v_count == 1:
            v_el = verified_loc.first
            v_vis = await v_el.is_visible()
            v_box = await v_el.bounding_box()
            box_desc = (
                f"{round(v_box['width'])}x{round(v_box['height'])} at x={round(v_box['x'])}, y={round(v_box['y'])}"
                if v_box else "no-box"
            )
            details.append(
                f"Verified daily fire target '{VERIFIED_DAILY_FIRE_SELECTOR}': count=1, visible={v_vis}, box=({box_desc})"
            )
        else:
            details.append(f"Verified daily fire target '{VERIFIED_DAILY_FIRE_SELECTOR}': count={v_count}")

        details.append("Emulated device: Pixel 7")
        details.append(f"Client User-Agent: {client_ua}")
        details.append(
            f"Client Viewport: {client_viewport.get('width', 'unknown')}x{client_viewport.get('height', 'unknown')} (DPR: {client_viewport.get('dpr', 'unknown')})"
        )
        details.append(f"Touchscreen enabled: {'yes' if has_touch else 'no'} (touchPoints: {touch_points})")
        details.append(f"Actual landed URL: {page_location}")
        details.append(f"Android restriction message detected: {'yes' if android_restriction_detected else 'no'}")

        # 3.4 Check for expired session / login redirect
        if "/login" in urlsplit(page.url).path.lower() or LOGIN_TEXT.search(page_text[:3000]):
            result = "LOGIN_REQUIRED"
            details.append("Xiaomi redirected to or displayed a login-required page.")

        # 3.5 Check for lingering Android visitor restriction message
        elif android_restriction_detected:
            result = "ANDROID_RESTRICTION_DETECTED"
            details.append("Xiaomi page continues to display an Android visitor restriction message.")

        # 3.6 Strict three-state Daily Fire inspection & fail-closed execution
        else:
            claim_state, target_control, state_reason = await inspect_daily_fire_state(page)
            control = target_control
            details.append(state_reason)

            gate_result, gate_details, clicks = await dispatch_claim_gate(
                page=page,
                claim_state=claim_state,
                target_control=target_control,
                bot_mode=BOT_MODE,
                enable_claim=ENABLE_DAILY_CLAIM,
                selector=CLAIM_BUTTON_SELECTOR,
            )
            details.extend(gate_details)

            if gate_result == "CLICK_DISPATCHED":
                await page.wait_for_timeout(5000)
                after_points = await get_points_balance(page)
                updated_text = await page.locator("body").inner_text(timeout=15000)

                post_state, _, post_reason = await inspect_daily_fire_state(page)

                if before_points is not None and after_points is not None and int(after_points) > int(before_points):
                    result = "DAILY_CLAIM_VERIFIED_POINTS_INCREASED"
                    details.append(f"Points balance increased from {before_points} to {after_points}.")
                elif post_state == "CLAIMED":
                    result = "DAILY_CLAIM_UI_CONFIRMED"
                    details.append(f"Xiaomi confirmed completed check-in: {post_reason}")
                elif ALREADY_CLAIMED_TEXT.search(updated_text):
                    result = "DAILY_CLAIM_UI_CONFIRMED"
                    details.append("Xiaomi displayed a daily check-in completion state after the click.")
                else:
                    result = "CLICK_NOT_VERIFIED"
                    details.append("Click was sent, but no confirmed points increase or completion state was detected.")
            else:
                result = gate_result

        # In non-claim/diagnostic mode or on failure/uncertainty, collect candidate elements to aid selector configuration
        if BOT_MODE != "claim" or result in {"DAILY_FIRE_CONTROL_NOT_CONFIRMED", "AMBIGUOUS_SELECTOR", "CLAIM_STATE_UNCERTAIN"}:
            candidate_elements = await inspect_candidate_elements(page)

        if page:
            try:
                await page.screenshot(path=str(screenshot_path), full_page=True)
            except Exception:
                pass

    except Exception as exc:
        result = "ERROR"
        safe_err = sanitize_message(str(exc))
        details.append(f"{type(exc).__name__}: {safe_err}")
        if page:
            try:
                await page.screenshot(path=str(screenshot_path), full_page=True)
            except Exception:
                pass

    finally:
        # Diagnostics exclude cookies, tokens and credentials
        report = [
            f"result={result}",
            f"target={TARGET_URL}",
            f"landed_location={page_location}",
            f"mode={BOT_MODE}",
            f"enable_daily_claim={ENABLE_DAILY_CLAIM}",
            f"selector_configured={'yes' if CLAIM_BUTTON_SELECTOR else 'no'}",
            f"points_balance_selector={POINTS_BALANCE_SELECTOR}",
            f"verified_fire_selector={VERIFIED_DAILY_FIRE_SELECTOR}",
            f"verified_fire_count={v_count if 'v_count' in locals() else 'untested'}",
            "emulated_device=Pixel 7",
            f"client_user_agent={client_ua}",
            f"client_viewport={client_viewport.get('width', 'unknown')}x{client_viewport.get('height', 'unknown')}",
            f"touchscreen_enabled={'yes' if has_touch else 'no'} (points={touch_points})",
            f"android_restriction_detected={'yes' if android_restriction_detected else 'no'}",
            f"daily_fire_control_present={'yes' if (control is not None) else 'no'}",
            f"daily_fire_state={claim_state}",
            f"before_points={before_points}",
            f"after_points={after_points}",
            "streak_bonus=handled_by_xiaomi_site_no_extra_bot_action",
            *details,
        ]
        if candidate_elements:
            report.append("\n--- Candidate Interactive Elements (Diagnostic) ---")
            report.append(json.dumps(candidate_elements, indent=2))

        try:
            (ARTIFACTS / "diagnostic.txt").write_text("\n".join(report), encoding="utf-8")
        except Exception:
            pass

        # Safe independent teardown in reverse dependency order
        if context:
            try:
                await context.close()
            except Exception as close_exc:
                safe_close_err = sanitize_message(str(close_exc))
                print(f"Safe teardown: context.close() warning: {type(close_exc).__name__}: {safe_close_err}")

        if browser:
            try:
                await browser.close()
            except Exception as close_exc:
                safe_close_err = sanitize_message(str(close_exc))
                print(f"Safe teardown: browser.close() warning: {type(close_exc).__name__}: {safe_close_err}")

        if playwright:
            try:
                await playwright.stop()
            except Exception as close_exc:
                safe_close_err = sanitize_message(str(close_exc))
                print(f"Safe teardown: playwright.stop() warning: {type(close_exc).__name__}: {safe_close_err}")

    summary = (
        f"Xiaomi Daily Fire Check-in: {result}\n"
        f"Mode: {BOT_MODE} | Daily Claim Enabled: {ENABLE_DAILY_CLAIM}\n"
        f"Points before: {before_points if before_points is not None else 'not detected'}\n"
        f"Points after: {after_points if after_points is not None else 'not detected'}\n"
        "7th-day streak bonus: Xiaomi-managed; no separate action\n"
        + "\n".join(details[:5])
    )
    print(summary)
    await send_telegram(summary)

    # Fail the workflow on errors, uncertain state, or unresolved selector issues
    exit_code = 0
    if result in {
        "ERROR",
        "LOGIN_REQUIRED",
        "DAILY_FIRE_CONTROL_NOT_CONFIRMED",
        "AMBIGUOUS_SELECTOR",
        "CLICK_NOT_VERIFIED",
        "ANDROID_RESTRICTION_DETECTED",
        "CLAIM_STATE_UNCERTAIN",
        "UNVERIFIED_SELECTOR_REJECTED",
    }:
        exit_code = 1

    if exit_on_finish and exit_code != 0:
        sys.exit(exit_code)
    return exit_code


if __name__ == "__main__":
    asyncio.run(main())
