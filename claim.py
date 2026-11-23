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
VERIFIED_DAILY_FIRE_SELECTOR = ".points-center__signin .points-center__signin-btn"
POINTS_BALANCE_SELECTOR = ".points-center__coin"

# Match the single daily fire/check-in action only. Do not add selectors for streak
# bonuses: Xiaomi automatically grants the seventh-day bonus on this same toggle.
DAILY_ACTION_TEXT = re.compile(
    r"(?:tap\s*to\s*col(?:lect|let)|daily\s*(?:fire|check[\s-]*in|claim|reward)|"
    r"check[\s-]*in\s*now|collect\s*points|fire\s*(?:claim|collect|check[\s-]*in))",
    re.IGNORECASE,
)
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
    """Strips query strings from URLs in messages and redacts specified secrets."""
    cleaned = re.sub(r"(\?[^ \t\r\n\"'<>]*)", "?[REDACTED]", message)
    if secret and len(secret) > 4:
        cleaned = cleaned.replace(secret, "[REDACTED]")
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
    Extract the user's primary Mi Points balance from the dedicated wallet DOM locator (.points-center__coin).
    Avoids matching promotional task text (e.g., '1 Mi Points' on shopping cards)
    or streak progress counters (e.g., '0/7').
    """
    try:
        coin_locator = page.locator(POINTS_BALANCE_SELECTOR)
        if await coin_locator.count() == 1:
            raw_text = (await coin_locator.inner_text()).strip()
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
        return

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": message}).encode()
    request = urllib.request.Request(url, data=data, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            if response.status != 200:
                print(f"Telegram notification returned HTTP {response.status}")
    except urllib.error.HTTPError as exc:
        # Never log raw exc or exc.url because it exposes the bot token
        print(f"Telegram notification HTTP error: {exc.code} {exc.reason}")
    except Exception as exc:
        safe_err = sanitize_message(str(exc), secret=token)
        print(f"Telegram notification failed: {type(exc).__name__}: {safe_err}")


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


async def find_daily_control(page):
    """
    Return (label, candidate, error_message, status_code).
    Enforces strict uniqueness: zero or >1 matches will refuse to click.
    Requires configured selector to match verified daily fire selector exactly.
    """
    if CLAIM_BUTTON_SELECTOR and CLAIM_BUTTON_SELECTOR != VERIFIED_DAILY_FIRE_SELECTOR:
        return (
            None,
            None,
            f"Configured selector '{CLAIM_BUTTON_SELECTOR}' does not match verified daily fire selector "
            f"'{VERIFIED_DAILY_FIRE_SELECTOR}'; refusing to interact with unverified elements.",
            "UNVERIFIED_SELECTOR_REJECTED",
        )

    target_selector = CLAIM_BUTTON_SELECTOR or VERIFIED_DAILY_FIRE_SELECTOR
    selector_label = "configured selector" if CLAIM_BUTTON_SELECTOR else "verified forensic selector"

    locator = page.locator(target_selector)
    count = await locator.count()
    if count == 1:
        candidate = locator.first
        try:
            if await candidate.is_visible() and await candidate.is_enabled():
                return (f"{selector_label} ({target_selector})", candidate, None, None)
            return (
                None,
                None,
                f"Target daily-fire selector '{target_selector}' ({selector_label}) is not visible or enabled.",
                "DAILY_FIRE_CONTROL_NOT_CONFIRMED",
            )
        except Exception as exc:
            return (
                None,
                None,
                f"Error checking selector visibility: {exc}",
                "ERROR",
            )
    if count > 1:
        return (
            None,
            None,
            f"Target selector '{target_selector}' ({selector_label}) matched {count} elements; refusing to click to prevent unintended actions.",
            "AMBIGUOUS_SELECTOR",
        )

    return (
        None,
        None,
        f"Daily fire control selector '{target_selector}' matched no elements. Run diagnostic mode to inspect live DOM.",
        "DAILY_FIRE_CONTROL_NOT_CONFIRMED",
    )


async def main():
    state = load_storage_state()
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    screenshot_path = ARTIFACTS / f"points-center-{timestamp}.png"
    result = "UNKNOWN"
    details = []
    before_points = None
    after_points = None
    page_location = TARGET_URL
    candidate_elements = []
    control = None
    label = None
    client_ua = "unknown"
    client_viewport = {}
    has_touch = False
    touch_points = 0
    android_restriction_detected = False

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        device = playwright.devices["Pixel 7"]
        context = await browser.new_context(
            **device,
            storage_state=state,
            locale="en-IN",
            timezone_id="Asia/Kolkata",
        )
        page = await context.new_page()
        try:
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

            # 1. Primary points balance detection from dedicated wallet DOM element
            before_points = await get_points_balance(page)
            details.append(
                f"Mi Points balance ({POINTS_BALANCE_SELECTOR}): "
                f"{'yes (' + before_points + ')' if before_points is not None else 'not detected'}"
            )

            # 2. Collect client environment and mobile emulation diagnostics
            client_ua = await page.evaluate("() => navigator.userAgent")
            client_viewport = await page.evaluate(
                "() => ({ width: window.innerWidth, height: window.innerHeight, dpr: window.devicePixelRatio })"
            )
            has_touch = await page.evaluate(
                "() => ('ontouchstart' in window) || (navigator.maxTouchPoints > 0)"
            )
            touch_points = await page.evaluate("() => navigator.maxTouchPoints || 0")
            android_restriction_detected = bool(ANDROID_RESTRICTION_TEXT.search(page_text))

            # 3. Diagnostic inspection of verified daily fire selector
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

            # 4. Check for expired session / login redirect
            if "/login" in urlsplit(page.url).path.lower() or LOGIN_TEXT.search(page_text[:3000]):
                result = "LOGIN_REQUIRED"
                details.append("Xiaomi redirected to or displayed a login-required page.")

            # 5. Check if today's daily check-in is already complete
            elif ALREADY_CLAIMED_TEXT.search(page_text):
                result = "ALREADY_CLAIMED_NO_ACTION"
                details.append("The page indicates today's check-in is already complete; no click dispatched.")

            # 6. Check for lingering Android visitor restriction message
            elif android_restriction_detected:
                result = "ANDROID_RESTRICTION_DETECTED"
                details.append("Xiaomi page continues to display an Android visitor restriction message.")

            # 7. Locate the single daily fire toggle
            else:
                label, control, error_msg, status_code = await find_daily_control(page)
                if error_msg:
                    result = status_code or "DAILY_FIRE_CONTROL_NOT_CONFIRMED"
                    details.append(error_msg)
                    details.append("Daily fire control presence: not confirmed")
                else:
                    details.append(f"Single daily fire control identified via {label}.")
                    details.append("Daily fire control presence: confirmed")

                    # Pre-click check: see if control itself indicates completion
                    try:
                        control_text = await control.inner_text()
                        if ALREADY_CLAIMED_TEXT.search(control_text):
                            result = "ALREADY_CLAIMED_NO_ACTION"
                            details.append(f"Target control text '{control_text.strip()}' indicates check-in already complete.")
                    except Exception:
                        pass

                    if result != "ALREADY_CLAIMED_NO_ACTION":
                        if BOT_MODE != "claim":
                            result = "DIAGNOSTIC_ONLY"
                            details.append("BOT_MODE is not exactly 'claim'; no click dispatched.")
                        elif not ENABLE_DAILY_CLAIM:
                            result = "DIAGNOSTIC_ONLY"
                            details.append("ENABLE_DAILY_CLAIM is false; no click dispatched.")
                        elif not CLAIM_BUTTON_SELECTOR:
                            result = "DAILY_FIRE_CONTROL_NOT_CONFIRMED"
                            details.append("Explicit claim selector is missing; refusing to click.")
                        elif CLAIM_BUTTON_SELECTOR != VERIFIED_DAILY_FIRE_SELECTOR:
                            result = "UNVERIFIED_SELECTOR_REJECTED"
                            details.append(
                                f"Configured selector '{CLAIM_BUTTON_SELECTOR}' does not match verified selector "
                                f"'{VERIFIED_DAILY_FIRE_SELECTOR}'; refusing click to prevent unintended actions."
                            )
                        else:
                            # Dispatched click on verified single control
                            # Gated by: BOT_MODE == "claim", ENABLE_DAILY_CLAIM == True, and CLAIM_BUTTON_SELECTOR configured
                            await control.click(timeout=10000)
                            await page.wait_for_timeout(5000)

                            after_points = await get_points_balance(page)
                            updated_text = await page.locator("body").inner_text(timeout=15000)

                            if before_points is not None and after_points is not None and int(after_points) > int(before_points):
                                result = "DAILY_CLAIM_VERIFIED_POINTS_INCREASED"
                                details.append(f"Points balance increased from {before_points} to {after_points}.")
                            elif ALREADY_CLAIMED_TEXT.search(updated_text):
                                result = "DAILY_CLAIM_UI_CONFIRMED"
                                details.append("Xiaomi displayed a daily check-in completion state after the click.")
                            else:
                                result = "CLICK_NOT_VERIFIED"
                                details.append("Click was sent, but no confirmed points increase or completion state was detected.")

            # In non-claim/diagnostic mode, collect candidate elements to aid selector configuration
            if BOT_MODE != "claim" or result in {"DAILY_FIRE_CONTROL_NOT_CONFIRMED", "AMBIGUOUS_SELECTOR"}:
                candidate_elements = await inspect_candidate_elements(page)

            await page.screenshot(path=str(screenshot_path), full_page=True)

        except Exception as exc:
            result = "ERROR"
            safe_err = sanitize_message(str(exc))
            details.append(f"{type(exc).__name__}: {safe_err}")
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
                f"before_points={before_points}",
                f"after_points={after_points}",
                "streak_bonus=handled_by_xiaomi_site_no_extra_bot_action",
                *details,
            ]
            if candidate_elements:
                report.append("\n--- Candidate Interactive Elements (Diagnostic) ---")
                report.append(json.dumps(candidate_elements, indent=2))

            (ARTIFACTS / "diagnostic.txt").write_text("\n".join(report), encoding="utf-8")
            await context.close()
            await browser.close()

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

    # Fail the workflow on errors or unresolved selector ambiguities
    if result in {"ERROR", "LOGIN_REQUIRED", "DAILY_FIRE_CONTROL_NOT_CONFIRMED", "AMBIGUOUS_SELECTOR", "CLICK_NOT_VERIFIED", "ANDROID_RESTRICTION_DETECTED", "UNVERIFIED_SELECTOR_REJECTED"}:
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
