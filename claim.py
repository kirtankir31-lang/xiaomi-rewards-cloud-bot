import asyncio
import base64
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit
import urllib.error
import urllib.parse
import urllib.request

from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeoutError

# The www host serves the points page over https directly. The m.store host can
# bounce a stale session through a plain-http hop that Akamai refuses with a 403,
# so it is kept only as the second attempt.
TARGET_URL = "https://www.mi.com/in/user/points-center"
CDN_403_FALLBACK_URL = "https://m.store.mi.com/in/user/points-center"

# Akamai Bot Manager ticket cookies. Each one is bound to the exit IP, the
# User-Agent and the TLS handshake that earned it, so a ticket minted on a
# different network is refused at the edge even though the login is valid.
# Dropping them lets the warm-up navigation mint a fresh ticket for the client
# that actually makes the request. Xiaomi's own login cookies are never listed
# here, so no entry in this set can log an account out.
AKAMAI_COOKIE_NAMES = frozenset(
    {"_abck", "bm_sz", "ak_bmsc", "bm_sv", "bm_s", "bm_so", "bm_lso"}
)
# Least-guarded Xiaomi page. Loading it lets the edge issue a ticket for this
# client before the points page is requested.
AKAMAI_WARMUP_URL = "https://www.mi.com/in/"
ARTIFACTS = Path("artifacts")
ARTIFACTS.mkdir(exist_ok=True)

# Exact configuration environment variables
ENABLE_DAILY_CLAIM = os.getenv("ENABLE_DAILY_CLAIM", os.getenv("CLAIM_ENABLED", "false")).strip().lower() == "true"
CLAIM_BUTTON_SELECTOR = os.getenv("CLAIM_BUTTON_SELECTOR", "").strip()
BOT_MODE = os.getenv("BOT_MODE", "diagnostic").strip().lower()
ACCOUNT_LABEL = os.getenv("ACCOUNT_LABEL", "Xiaomi Account").strip() or "Xiaomi Account"

# The edge refuses some browser launches while serving others from the same
# address seconds later, so the client itself is what is being scored. The
# experiment is to drive a real installed Chrome instead of Playwright's bundled
# Chromium. Empty or "bundled" keeps the current build, so the switch is
# reversible from a repository variable without editing code.
BROWSER_CHANNEL_ENV = "XIAOMI_BROWSER_CHANNEL"
SUPPORTED_BROWSER_CHANNELS = frozenset({"chrome"})


def automation_runtime_authorized() -> bool:
    """Deny all Xiaomi page access unless both explicit release flags are true.

    These flags are operator controls, not proof of Xiaomi permission. Keep them
    false until written clearance for this exact access method exists.
    """
    enabled = os.getenv("XIAOMI_AUTOMATION_ENABLED", "false").strip().lower()
    terms_confirmed = os.getenv("XIAOMI_AUTOMATION_TERMS_CONFIRMED", "false").strip().lower()
    return enabled == "true" and terms_confirmed == "true"
ALLOW_SIXTH_CONSECUTIVE_CLAIM = (
    os.getenv("ALLOW_SIXTH_CONSECUTIVE_CLAIM", "false").strip().lower() == "true"
)
REQUIRE_LIVE_REWARDCENTER_STATUS_FOR_PACED_CLAIM = (
    os.getenv("REQUIRE_LIVE_REWARDCENTER_STATUS_FOR_PACED_CLAIM", "false").strip().lower() == "true"
)
FORCE_SEVENTH_DAY_CLAIM = (
    os.getenv("FORCE_SEVENTH_DAY_CLAIM", "false").strip().lower() == "true"
)


def adaptive_claims_release_authorized(
    value: str | None = None, terms_confirmed: str | None = None
) -> bool:
    """Require both owner release and explicit Xiaomi automation-terms clearance."""
    raw_release = (
        os.getenv("XIAOMI_ADAPTIVE_CLAIMS_RELEASED", "false")
        if value is None else value
    )
    raw_terms = (
        os.getenv("XIAOMI_AUTOMATION_TERMS_CONFIRMED", "false")
        if terms_confirmed is None else terms_confirmed
    )
    return (
        str(raw_release).strip().lower() == "true"
        and str(raw_terms).strip().lower() == "true"
    )

def adaptive_controller_enabled(value: str | None = None) -> bool:
    """Only the adaptive manager opts into the new release and ledger gates."""
    raw = os.getenv("XIAOMI_ADAPTIVE_CONTROLLER", "false") if value is None else value
    return str(raw).strip().lower() == "true"


MAX_MI_POINTS_WALLET_BALANCE = 5000


def adaptive_wallet_capacity_claim_gate(
    *,
    controller_enabled: bool,
    observed_balance,
    wallet_reserve_points,
    expected_credit_points=None,
    max_wallet_balance: int = MAX_MI_POINTS_WALLET_BALANCE,
) -> str:
    """Report whether the expected reward may fit; never suppress an eligible check-in.

    The wallet ceiling affects whether Xiaomi credits the points, not whether
    the user may perform the available daily check-in. A full wallet can cause
    the reward to lapse; the manager records a zero-delta completed check-in
    separately and never invents a point credit.
    """
    if not controller_enabled:
        return "LEGACY_CONTROLLER_NOT_GATED"

    def parse_nonnegative(value):
        if isinstance(value, bool) or value is None:
            return None
        try:
            parsed = int(str(value).replace(",", "").strip())
        except (TypeError, ValueError):
            return None
        return parsed if parsed >= 0 else None

    if type(max_wallet_balance) is not int or max_wallet_balance <= 0:
        return "WALLET_CAPACITY_UNAVAILABLE_HOLD"
    balance = parse_nonnegative(observed_balance)
    if balance is None:
        return "WALLET_CAPACITY_UNAVAILABLE_HOLD"

    expected = 110 if expected_credit_points is None else parse_nonnegative(expected_credit_points)
    if expected not in {10, 110}:
        return "WALLET_CAPACITY_UNAVAILABLE_HOLD"

    reserve = parse_nonnegative(wallet_reserve_points)
    # Missing/closed credit reservations are not a reason to miss the daily
    # action. Fall back to the validated expected daily award for status only.
    reserved = max(expected, reserve if reserve is not None else expected)
    if balance > max_wallet_balance or balance + reserved > max_wallet_balance:
        return "WALLET_CREDIT_MAY_LAPSE"
    return "WALLET_CAPACITY_AVAILABLE"


def adaptive_account_claim_gate(
    *,
    controller_enabled: bool,
    global_release: bool,
    annual_budget_allowed: bool,
    observed_balance,
    target_points: int = 5000,
) -> str:
    """Authorize the check-in action independently of point-credit headroom.

    Annual ledgers and the 5,000-point wallet target remain accounting/planning
    inputs. They do not turn an available daily check-in into a no-click state.
    """
    if not controller_enabled:
        return "LEGACY_CONTROLLER_NOT_GATED"
    if not global_release:
        return "ADAPTIVE_CLAIMS_RELEASE_GATE_CLOSED"
    return target_balance_claim_decision(observed_balance, target_points)


def adaptive_expected_balance_gate(
    *,
    controller_enabled: bool,
    expected_balance,
    observed_balance,
) -> str:
    """Classify the wallet delta while failing closed on decreases or missing data.

    - Exact 0 delta returns BALANCE_SNAPSHOT_MATCH.
    - Exact +10 returns EXACT_PLUS_10_LIKELY_MANUAL_CLAIM_CHECK_LIVE_BUTTON (a
      likely manual daily claim hint; live Xiaomi status and weekly pacing
      still control whether a click may proceed).
    - Other positive increases (e.g. +5, +37, +49, +227) return
      POSITIVE_BALANCE_INCREASE_CHECK_LIVE_BUTTON (possible purchase/promotional
      credits; never proof of a manual claim).
    - Negative deltas return BALANCE_SNAPSHOT_MISMATCH_REQUIRES_RECONCILIATION.
    - Missing, invalid, or negative observed/expected balances fail closed.
    """
    if not controller_enabled:
        return "LEGACY_CONTROLLER_NOT_GATED"
    if isinstance(observed_balance, bool):
        return "BALANCE_UNAVAILABLE_HOLD"
    try:
        observed = int(str(observed_balance).replace(",", "").strip())
    except (TypeError, ValueError):
        return "BALANCE_UNAVAILABLE_HOLD"
    if observed < 0:
        return "BALANCE_UNAVAILABLE_HOLD"
    if isinstance(expected_balance, bool):
        return "BALANCE_EXPECTATION_UNAVAILABLE_HOLD"
    try:
        expected = int(str(expected_balance).replace(",", "").strip())
    except (TypeError, ValueError):
        return "BALANCE_EXPECTATION_UNAVAILABLE_HOLD"
    if expected < 0:
        return "BALANCE_EXPECTATION_UNAVAILABLE_HOLD"
    delta = observed - expected
    if delta == 10:
        return "EXACT_PLUS_10_LIKELY_MANUAL_CLAIM_CHECK_LIVE_BUTTON"
    if delta == 0:
        return "BALANCE_SNAPSHOT_MATCH"
    if delta > 0:
        return "POSITIVE_BALANCE_INCREASE_CHECK_LIVE_BUTTON"
    return "BALANCE_SNAPSHOT_MISMATCH_REQUIRES_RECONCILIATION"


def target_balance_claim_decision(balance, target_points: int = 5000) -> str:
    """Validate the live wallet observation without stopping check-ins at target."""
    try:
        points = int(str(balance).replace(",", "").strip())
        target = int(target_points)
    except (TypeError, ValueError):
        return "BALANCE_UNAVAILABLE_HOLD"
    if points < 0 or target <= 0:
        return "BALANCE_UNAVAILABLE_HOLD"
    return "CLAIM_ACTION_ALLOWED"


# Forensically verified DOM selectors for Xiaomi India Points Center
SIGNIN_WIDGET_SELECTOR = ".points-center__signin"
SIGNIN_STREAK_SELECTOR = ".points-center__signin-num-value"
VERIFIED_DAILY_FIRE_SELECTOR = ".points-center__signin .points-center__signin-btn"
AVAILABILITY_LABEL_SELECTOR = ".points-center__signin-hand-text"
REWARDCENTER_API_PATH = "/in/loyalty/rewardcenter"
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


STAGE_FILE = ARTIFACTS / "stage.txt"
NAV_TIMEOUT_MS = 30_000
READ_TIMEOUT_MS = 10_000
READ_TIMEOUT_SECONDS = READ_TIMEOUT_MS / 1000
# The account subprocess is killed at 540 s. Stop ourselves well before that so
# the report is always written and the browser is always closed, instead of a
# SIGKILL leaving nothing behind. 420 + 3 x 30 (bounded teardown) = 510 < 540.
SOFT_DEADLINE_SECONDS = 420
TEARDOWN_TIMEOUT_SECONDS = 30


STAGE_TRAIL_LIMIT = 60


def note_stage(stage: str) -> None:
    """Append a breadcrumb so a stopped run can still say where it stopped.

    The trail is appended, not overwritten: the last line alone hid the phase
    that actually stalled, because the deadline handler and the teardown each
    wrote one more line over it.
    """
    try:
        ARTIFACTS.mkdir(parents=True, exist_ok=True)
        trail = []
        if STAGE_FILE.exists():
            trail = STAGE_FILE.read_text(encoding="utf-8").splitlines()
        trail.append(datetime.now(timezone.utc).isoformat(timespec="seconds") + f" {stage}")
        STAGE_FILE.write_text(
            "\n".join(trail[-STAGE_TRAIL_LIMIT:]) + "\n", encoding="utf-8"
        )
    except Exception:
        pass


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


def sanitize_storage_state(encoded_state):
    """Return the storage state without Akamai ticket cookies.

    The stored session was captured once, on a different network and browser, so
    the Akamai tickets inside it no longer match the client replaying them. A
    mismatched ticket is refused at the edge, while a client with no ticket is
    treated as a new visitor and given a fresh one. Only the names in
    AKAMAI_COOKIE_NAMES are removed; every other cookie is copied through
    untouched so Xiaomi login cookies always survive.
    """
    if not isinstance(encoded_state, dict):
        return encoded_state, []
    cookies = encoded_state.get("cookies")
    if not isinstance(cookies, list):
        return encoded_state, []
    kept = []
    dropped = []
    for cookie in cookies:
        name = cookie.get("name") if isinstance(cookie, dict) else None
        if isinstance(name, str) and name in AKAMAI_COOKIE_NAMES:
            dropped.append(name)
            continue
        kept.append(cookie)
    if not dropped:
        return encoded_state, []
    sanitized = dict(encoded_state)
    sanitized["cookies"] = kept
    return sanitized, dropped


def resolve_browser_channel():
    """Return the browser channel to launch, or None for the bundled build.

    Only names this build can actually start are accepted; anything else is
    ignored, so a mistyped variable cannot fail every run.
    """
    raw = os.getenv(BROWSER_CHANNEL_ENV, "").strip().lower()
    if raw in SUPPORTED_BROWSER_CHANNELS:
        return raw
    return None


def align_device_to_browser(device, browser_version):
    """Return a device descriptor whose user agent names the browser that runs.

    Playwright's device list advertises the Chromium version Playwright itself
    ships. Replaying that number in a different browser (channel="chrome") tells
    the site the engine is newer than it really is, so the site can choose a
    build the running engine cannot execute. Only the version token is
    rewritten: platform tokens, the mobile layout and touch behaviour stay
    exactly as they were.
    """
    aligned = dict(device) if isinstance(device, dict) else {}
    user_agent = aligned.get("user_agent")
    major = str(browser_version or "").split(".")[0]
    if not isinstance(user_agent, str) or not major.isdigit():
        return aligned, None
    advertised = re.search(r"Chrome/(\d+)", user_agent)
    if advertised is None or advertised.group(1) == major:
        # The advertisement is already truthful; leave it byte-for-byte alone.
        return aligned, None
    rewritten = re.sub(
        r"Chrome/\d+(?:\.\d+)*", f"Chrome/{major}.0.0.0", user_agent, count=1
    )
    if rewritten == user_agent:
        return aligned, None
    aligned["user_agent"] = rewritten
    return aligned, f"Chrome/{major}"


async def launch_browser(playwright, details):
    """Launch the browser, driving a real installed Chrome when one is asked for.

    A refused launch is bound to the client rather than the account, so the
    client is the thing under test. A runner without the asked-for browser must
    never fail on the experiment: the launch falls back to the bundled build and
    records that, so every run states which client it actually used.

    Returns the browser and the channel that actually ran, so the caller can
    report it somewhere a machine can read.
    """
    channel = resolve_browser_channel()
    if channel:
        try:
            browser = await playwright.chromium.launch(channel=channel, headless=True)
        except Exception as exc:
            details.append(
                f"Browser channel {channel} unavailable "
                f"({type(exc).__name__}); using the bundled Chromium."
            )
        else:
            details.append(f"Browser channel: {channel} (installed browser)")
            return browser, channel
    browser = await playwright.chromium.launch(headless=True)
    details.append("Browser channel: bundled Chromium")
    return browser, "bundled"


async def warm_up_edge_ticket(page, details):
    """Load the storefront home page so the edge issues a ticket for this client.

    Best effort on purpose: a failed warm-up is recorded and ignored, because it
    must never fail a run on its own.
    """
    try:
        response = await page.goto(
            AKAMAI_WARMUP_URL, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS
        )
    except Exception as exc:
        details.append(f"Edge warm-up failed: {type(exc).__name__}")
        return None
    status = response.status if response is not None else None
    details.append(f"Edge warm-up status: {status if status is not None else 'none'}")
    try:
        # The bot-manager sensor posts its payload shortly after the page loads,
        # and the ticket is only valid once that post has been seen. Give it a
        # bounded chance; a page that stays busy must not stall the run.
        await page.wait_for_load_state("networkidle", timeout=8000)
        details.append("Edge warm-up sensor wait: idle")
    except Exception:
        details.append("Edge warm-up sensor wait: timed out")
    return status


def describe_landing_chain(response):
    """Return the URLs a navigation passed through, first hop first.

    Playwright keeps the redirect chain on the final request, so the whole path
    is still available afterwards. Query strings are stripped so sign-in
    tickets never reach the artifact.
    """
    request = getattr(response, "request", None) if response is not None else None
    hops = []
    while request is not None and len(hops) < 8:
        hops.append(getattr(request, "url", "") or "")
        request = getattr(request, "redirected_from", None)
    hops.reverse()
    return [sanitize_url(hop) for hop in hops if hop]


def record_landing_chain(response, details, label):
    """Write the navigation's redirect chain into the run diagnostics."""
    hops = describe_landing_chain(response)
    if not hops:
        return hops
    plural = "hop" if len(hops) == 1 else "hops"
    details.append(f"Landing chain ({label}, {len(hops)} {plural}): " + " -> ".join(hops))
    plain = [hop for hop in hops if hop.startswith("http://")]
    if plain:
        details.append(f"Plain-http hop present in {label}: yes")
    return hops


async def upgrade_plain_http_landing(page, response, details):
    """Ask for the https copy when the navigation landed on plain http.

    Xiaomi's sign-in chain returns to http://store.mi.com/login/callback while
    the storefront itself is https-only, and the edge refuses that downgrade
    with a 403 that reads like a bot block. Playwright cannot rewrite a
    request's scheme, so the https form of the landed URL is requested instead.
    Only a denied navigation is re-requested, so a run that already succeeded
    can never be changed by this. Best effort: a failure leaves the original
    response in place.
    """
    if getattr(response, "status", None) != 403:
        return response
    landed = getattr(page, "url", "") or ""
    if not landed.startswith("http://"):
        return response
    upgraded = "https://" + landed[len("http://"):]
    details.append(
        f"Plain-http landing upgraded: {sanitize_url(landed)} -> {sanitize_url(upgraded)}"
    )
    try:
        return await page.goto(upgraded, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
    except Exception as exc:
        details.append(f"Plain-http upgrade failed: {type(exc).__name__}")
        return response


async def probe_edge_without_cookies(browser, device, details):
    """Ask the edge for the home page once with an empty cookie jar.

    When the same session is refused twice, the open question is *who* is being
    refused: this account's cookies, or the runner's address. Six other accounts
    are served from the same address in the same run, so one request carrying no
    cookies at all separates the two cases.

    A 2xx/3xx means the page is served without cookies, so the refusal travels
    with the stored cookies. A 403/429 means the address itself is refused and
    the session is not the cause. One request only, never retried; it loads a
    public page in a throwaway context and changes no state.
    """
    context = None
    status = None
    try:
        context = await browser.new_context(
            **device,
            locale="en-IN",
            timezone_id="Asia/Kolkata",
        )
        page = await context.new_page()
        response = await page.goto(
            AKAMAI_WARMUP_URL, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS
        )
        status = response.status if response is not None else None
    except Exception as exc:
        details.append(f"Cookie-less edge probe failed: {type(exc).__name__}")
        return None
    finally:
        if context is not None:
            try:
                await asyncio.wait_for(
                    context.close(), timeout=TEARDOWN_TIMEOUT_SECONDS
                )
            except Exception:
                pass

    if status is None:
        details.append("Cookie-less edge probe: no response")
        return None

    details.append(f"Cookie-less edge probe (no cookies sent): {status}")
    if 200 <= status < 400:
        details.append(
            "Cookie-less verdict: the page is served without cookies, so this "
            "account's stored cookies are what the edge refuses."
        )
    elif status in {403, 429}:
        # Refused without cookies, but neighbouring launches are served from
        # the same address, so this says nothing about the address as a whole.
        details.append(
            "Cookie-less verdict: the page is refused even with no cookies, so "
            "the stored session is not the cause; the refusal belongs to this "
            "browser launch, not to the account."
        )
    return status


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
            raw_text = (await current_locator.first.inner_text(timeout=READ_TIMEOUT_MS)).strip()
            match = re.search(r"(\d[\d,]*)", raw_text)
            if match:
                return match.group(1).replace(",", "")

        coin_locator = page.locator(POINTS_BALANCE_SELECTOR)
        if await coin_locator.count() == 1:
            raw_text = (await coin_locator.first.inner_text(timeout=READ_TIMEOUT_MS)).strip()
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


def _telegram_points_number(value):
    if value is None:
        return None
    try:
        return int(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None



def should_send_telegram_notification(result=None, startup_failure=False):
    def enabled(name):
        value = os.getenv(name)
        if value is None:
            return True
        return value.strip().lower() in {"1", "true", "yes", "on"}

    if startup_failure:
        return enabled("TELEGRAM_NOTIFY_FAILURES")

    status = str(result or "UNKNOWN")

    if status in {
        "TARGET_BALANCE_HELD_NO_CLAIM",
        "ADAPTIVE_CLAIMS_RELEASE_GATE_CLOSED",
        "ANNUAL_CREDIT_LEDGER_CLOSED",
        "SEVENTH_DAY_COMMITMENT_BUDGET_UNAVAILABLE_HOLD",
        "WALLET_CAPACITY_INSUFFICIENT_HOLD",
        "WALLET_CAPACITY_BUDGET_UNAVAILABLE_HOLD",
        "WALLET_CAPACITY_UNAVAILABLE_HOLD",
    }:
        return False

    if status == "ALREADY_CLAIMED_NO_ACTION":
        return enabled("TELEGRAM_NOTIFY_ALREADY_CLAIMED")

    failure_states = {
        "ERROR",
        "LOGIN_REQUIRED",
        "ANDROID_RESTRICTION_DETECTED",
        "DAILY_FIRE_CONTROL_NOT_CONFIRMED",
        "AMBIGUOUS_SELECTOR",
        "CLICK_NOT_VERIFIED",
        "CLAIM_STATE_UNCERTAIN",
        "UNVERIFIED_SELECTOR_REJECTED",
        "LIVE_STREAK_STATUS_UNAVAILABLE_HOLD",
    }

    if status in failure_states:
        return enabled("TELEGRAM_NOTIFY_FAILURES")

    success_states = {
        "DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
        "DAILY_CLAIM_UI_CONFIRMED",
    }

    if status in success_states:
        return enabled("TELEGRAM_NOTIFY_SUCCESS")

    if status == "DIAGNOSTIC_ONLY":
        return enabled("TELEGRAM_NOTIFY_DIAGNOSTIC")

    if BOT_MODE == "claim":
        return enabled("TELEGRAM_NOTIFY_FAILURES")

    return True

def format_telegram_notification(
    result, before_points=None, after_points=None, startup_failure=False
):
    india_timezone = timezone(timedelta(hours=5, minutes=30))
    timestamp = datetime.now(timezone.utc).astimezone(india_timezone).strftime(
        "%d %B %Y | %I:%M %p IST"
    )

    status = str(result or "UNKNOWN")
    failure_states = {
        "ERROR",
        "LOGIN_REQUIRED",
        "ANDROID_RESTRICTION_DETECTED",
        "DAILY_FIRE_CONTROL_NOT_CONFIRMED",
        "AMBIGUOUS_SELECTOR",
        "CLICK_NOT_VERIFIED",
        "CLAIM_STATE_UNCERTAIN",
        "UNVERIFIED_SELECTOR_REJECTED",
    }

    if startup_failure or status in failure_states:
        heading = "\u26A0\uFE0F ACTION REQUIRED"
    elif status in {
        "WALLET_CAPACITY_INSUFFICIENT_HOLD",
        "WALLET_CAPACITY_BUDGET_UNAVAILABLE_HOLD",
        "WALLET_CAPACITY_UNAVAILABLE_HOLD",
    }:
        heading = "\U0001F512 WALLET CAPACITY RESERVED"
    elif status == "TARGET_BALANCE_HELD_NO_CLAIM":
        heading = "\u2705 READY BALANCE HELD"
    elif status == "ALREADY_CLAIMED_NO_ACTION":
        heading = "\u2705 ALREADY COLLECTED TODAY"
    elif status == "DAILY_CLAIM_VERIFIED_POINTS_INCREASED":
        heading = "\u2705 CHECK-IN SUCCESSFUL"
    elif status == "DAILY_CLAIM_UI_CONFIRMED":
        heading = "\u2705 CHECK-IN CONFIRMED"
    elif BOT_MODE != "claim":
        heading = "\U0001F9EA DIAGNOSTIC COMPLETED"
    else:
        heading = "\u26A0\uFE0F CHECK-IN NEEDS ATTENTION"

    lines = [
        "\U0001F525 XIAOMI DAILY CHECK-IN",
        f"\U0001F464 {ACCOUNT_LABEL}",
        timestamp,
        "",
        heading,
    ]

    if startup_failure:
        lines.extend([
            "",
            "The bot could not start.",
            "Please check the GitHub Actions run for details.",
        ])
    else:
        before_number = _telegram_points_number(before_points)
        after_number = _telegram_points_number(after_points)

        if before_number is not None and after_number is not None:
            lines.append(
                f"Points balance: {before_number:,} \u2192 {after_number:,}"
            )
            earned = after_number - before_number
            if earned > 0:
                lines.append(
                    f"\U0001F381 Today's reward: +{earned:,} Mi Points"
                )
        else:
            lines.append("Points balance: not available")

        if status == "ALREADY_CLAIMED_NO_ACTION":
            lines.append("Today's check-in was already complete.")
            lines.append("No additional click was made.")
        elif status == "DAILY_CLAIM_VERIFIED_POINTS_INCREASED":
            if before_number is None or after_number is None:
                lines.append("Points increase verified by the check-in script.")
        elif status == "DAILY_CLAIM_UI_CONFIRMED":
            lines.extend([
                "Xiaomi's page confirmed the check-in.",
                "The points increase has not yet been independently confirmed.",
            ])
        elif status in {
            "WALLET_CAPACITY_INSUFFICIENT_HOLD",
            "WALLET_CAPACITY_BUDGET_UNAVAILABLE_HOLD",
            "WALLET_CAPACITY_UNAVAILABLE_HOLD",
        }:
            lines.append("No click was sent: the planned reward could exceed the 5,000-point wallet ceiling or its headroom could not be verified.")
        elif status in failure_states or heading == "\u26A0\uFE0F CHECK-IN NEEDS ATTENTION":
            readable_status = status.replace("_", " ").title()
            lines.extend([
                f"Status: {readable_status}",
                "Please check the GitHub Actions run for details.",
            ])
        elif BOT_MODE != "claim":
            lines.append("Diagnostic run completed.")

    run_server = os.getenv("GITHUB_SERVER_URL", "").rstrip("/")
    run_repo = os.getenv("GITHUB_REPOSITORY", "").strip("/")
    run_id = os.getenv("GITHUB_RUN_ID", "").strip()

    if run_server and run_repo and run_id and (
        startup_failure
        or status in failure_states
        or heading == "\u26A0\uFE0F CHECK-IN NEEDS ATTENTION"
    ):
        lines.extend([
            "",
            f"GitHub details: {run_server}/{run_repo}/actions/runs/{run_id}",
        ])

    return "\n".join(lines)



async def inspect_candidate_elements(page):
    """
    Safely inspect interactive candidate elements in diagnostic mode to assist
    in validating a unique selector. Omits any sensitive data or values.
    """
    try:
        elements_info = await evaluate_bounded(page, 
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


def validate_rewardcenter_api_status(api_status):
    """Validate raw Xiaomi data or this function's strict normalized result.

    The normalized form is deliberately exact and type-checked. This makes
    validation safe to repeat when a caller passes the already-validated
    result into the paced-claim guard.
    """
    if not isinstance(api_status, dict):
        return None

    # The capture layer validates Xiaomi's raw response once and returns this
    # normalized shape. Accept that exact shape on subsequent safety checks.
    if set(api_status) == {"has_signed_today", "streak"}:
        has_signed_today = api_status.get("has_signed_today")
        streak = api_status.get("streak")
    else:
        if api_status.get("http") != 200 or api_status.get("errno") != 0:
            return None
        if api_status.get("errmsg") not in ("", None):
            return None

        user_sign = api_status.get("userSign")
        if not isinstance(user_sign, dict):
            return None

        has_signed_today = user_sign.get("hasSignedToday")
        streak = user_sign.get("signContinuousDay")

    if type(has_signed_today) is not bool:
        return None
    if type(streak) is not int or not 0 <= streak <= 7:
        return None

    return {"has_signed_today": has_signed_today, "streak": streak}


def expected_daily_fire_credit_from_validated_status(status):
    """Return the known Daily Fire award from a fresh validated pre-click status."""
    if not isinstance(status, dict):
        return None
    has_signed_today = status.get("has_signed_today")
    streak = status.get("streak")
    if type(has_signed_today) is not bool or type(streak) is not int:
        return None
    if has_signed_today or not 0 <= streak <= 7:
        return None
    return 110 if streak == 6 else 10


def paced_claim_safety_decision(
    api_status,
    *,
    allow_sixth_consecutive_claim: bool,
    require_live_status: bool,
    force_seventh_day_claim: bool = False,
    seventh_day_commitment_budget_allowed: bool = True,
) -> str:
    """Guard a paced click against duplicate claims and accidental bonus streaks.

    The validated Xiaomi API is authoritative. A streak of six requires a
    seventh-day claim regardless of pace. A streak of five means that today's
    click would create a six-day run; that is allowed only for an intentional
    170-point full-streak segment. Unknown live streak state fails closed for
    slow plans, while an intentional 170 plan may proceed.
    """
    status = validate_rewardcenter_api_status(api_status)
    if status is None:
        if (
            allow_sixth_consecutive_claim
            and not force_seventh_day_claim
            and not seventh_day_commitment_budget_allowed
        ):
            return "SEVENTH_DAY_COMMITMENT_BUDGET_UNAVAILABLE_HOLD"
        return (
            "LIVE_STREAK_STATUS_UNAVAILABLE_HOLD"
            if force_seventh_day_claim or (
                require_live_status and not allow_sixth_consecutive_claim
            )
            else "ALLOW_UNKNOWN_STREAK_FOR_MAXIMUM_PLAN"
        )
    if status["has_signed_today"]:
        return "XIAOMI_ALREADY_SIGNED_TODAY"
    if force_seventh_day_claim:
        # A persisted override can become stale between the previous run and
        # this live check. Only click when Xiaomi still says six completed days.
        return (
            "PROTECT_SEVENTH_DAY_BONUS"
            if status["streak"] == 6
            else "STALE_SEVENTH_DAY_OVERRIDE_CANCELLED"
        )
    if status["streak"] == 6:
        return "PROTECT_SEVENTH_DAY_BONUS"
    if (
        status["streak"] == 5
        and allow_sixth_consecutive_claim
        and not seventh_day_commitment_budget_allowed
    ):
        return "SEVENTH_DAY_COMMITMENT_BUDGET_UNAVAILABLE_HOLD"
    if status["streak"] == 5 and not allow_sixth_consecutive_claim:
        return "SIXTH_CONSECUTIVE_CLAIM_HELD_FOR_SLOW_PACE"
    return "STREAK_SAFE_FOR_SCHEDULED_CLAIM"


def install_rewardcenter_api_capture(page):
    """Capture the genuine reward-center response initiated by Xiaomi's own page."""
    page._rewardcenter_api_status = None
    page._rewardcenter_api_event = asyncio.Event()
    page._rewardcenter_api_tasks = []

    async def capture(response):
        try:
            if urlsplit(response.url).path != REWARDCENTER_API_PATH:
                return
            payload = None
            try:
                payload = await response.json()
            except Exception:
                pass
            response_data = payload.get("data") if isinstance(payload, dict) else None
            user_sign = payload.get("userSign") if isinstance(payload, dict) else None
            if not isinstance(user_sign, dict) and isinstance(response_data, dict):
                user_sign = response_data.get("userSign")
            page._rewardcenter_api_status = {
                "http": response.status,
                "errno": payload.get("errno") if isinstance(payload, dict) else None,
                "errmsg": payload.get("errmsg") if isinstance(payload, dict) else None,
                "userSign": user_sign,
            }
            page._rewardcenter_api_event.set()
        except Exception:
            # No captured or malformed status can ever authorize a click.
            page._rewardcenter_api_status = None
            page._rewardcenter_api_event.set()

    def on_response(response):
        try:
            if urlsplit(response.url).path == REWARDCENTER_API_PATH:
                task = asyncio.create_task(capture(response))
                page._rewardcenter_api_tasks.append(task)
        except Exception:
            pass

    page.on("response", on_response)


CLICK_PROBE_SCRIPT = """
() => {
  window.__clickProbe = [];
  window.__clickProbeDoc = Math.random().toString(36).slice(2) + Date.now().toString(36);
  window.__clickProbeTimeOrigin = typeof performance.timeOrigin === 'number'
    ? performance.timeOrigin : null;
  const record = (event) => {
    try {
      const target = event.target || {};
      window.__clickProbe.push({
        type: String(event.type || ''),
        x: Math.round(event.clientX || 0),
        y: Math.round(event.clientY || 0),
        tag: String(target.tagName || '').slice(0, 24),
        cls: String(target.className || '').slice(0, 60),
        trusted: event.isTrusted === true,
      });
      if (window.__clickProbe.length > 10) window.__clickProbe.shift();
    } catch (err) {}
  };
  ['pointerdown', 'mousedown', 'touchstart', 'mouseup', 'click'].forEach((name) => {
    window.addEventListener(name, record, true);
    document.addEventListener(name, record, true);
  });
  return window.__clickProbeDoc;
}
"""

CLICK_API_PATH_HINTS = (
    "tokens/center",
    "ams-go.buy.mi.com",
    "rewardcenter",
    "points-center/api",
)



def install_click_diagnostics(page):
    """Record what the page itself receives, so a silent click can be explained.

    Observation only: no click is sent here and no page state is changed beyond
    adding passive listeners.
    """
    page._click_console_errors = []
    page._click_js_exceptions = []
    page._click_failed_requests = []
    page._click_api_responses = []

    def on_console(message):
        try:
            if message.type == "error" and len(page._click_console_errors) < 3:
                page._click_console_errors.append(
                    sanitize_message(message.text or "")[:160]
                )
        except Exception:
            pass

    def on_page_error(error):
        try:
            if len(page._click_js_exceptions) < 3:
                page._click_js_exceptions.append(
                    sanitize_message(str(error))[:160]
                )
        except Exception:
            pass

    def on_request_failed(request):
        try:
            if len(page._click_failed_requests) < 3:
                failure = getattr(request, "failure", None)
                failure = failure if isinstance(failure, str) else ""
                page._click_failed_requests.append(
                    f"{sanitize_url(getattr(request, 'url', ''))} ({failure[:80]})"
                )
        except Exception:
            pass

    def on_response(response):
        try:
            url = getattr(response, "url", "") or ""
            if not any(hint in url for hint in CLICK_API_PATH_HINTS):
                return
            if len(page._click_api_responses) < 4:
                page._click_api_responses.append(
                    f"{response.status} {sanitize_url(url)}"
                )
        except Exception:
            pass

    for event, handler in (
        ("console", on_console),
        ("pageerror", on_page_error),
        ("requestfailed", on_request_failed),
        ("response", on_response),
    ):
        try:
            page.on(event, handler)
        except Exception:
            pass


async def evaluate_bounded(target, expression, *args, timeout=None):
    """Evaluate in the page, but never wait longer than READ_TIMEOUT_MS.

    Playwright's page.evaluate accepts no timeout at all: when the renderer is
    busy or half-blocked the call waits forever, and the account is then killed
    by the parent with no report. Every evaluate in this file goes through here
    so the wait is always bounded.
    """
    return await asyncio.wait_for(
        target.evaluate(expression, *args),
        timeout=timeout if timeout is not None else READ_TIMEOUT_SECONDS,
    )


async def arm_click_probe(page):
    """Arm the in-page click recorder before any click can be sent."""
    try:
        token = await evaluate_bounded(page, CLICK_PROBE_SCRIPT)
        page._click_probe_armed = True
        page._click_probe_token = token if isinstance(token, str) else None
    except Exception:
        page._click_probe_armed = False
        page._click_probe_token = None


async def read_click_probe(page):
    """Return what the page recorded, and whether the document is still the same."""
    if not getattr(page, "_click_probe_armed", False):
        return None
    try:
        snapshot = await evaluate_bounded(page, 
            """() => ({
                events: window.__clickProbe || [],
                token: window.__clickProbeDoc || null,
                timeOrigin: window.__clickProbeTimeOrigin === undefined
                    ? null : window.__clickProbeTimeOrigin,
                readyState: document.readyState,
            })"""
        )
    except Exception:
        return None
    if not isinstance(snapshot, dict):
        return None
    events = snapshot.get("events")
    snapshot["events"] = events if isinstance(events, list) else []
    snapshot["same_document"] = (
        isinstance(snapshot.get("token"), str)
        and snapshot.get("token") == getattr(page, "_click_probe_token", None)
    )
    return snapshot


async def click_in_page(page, selector):
    """Click the element with the page's own DOM click, bypassing browser input.

    Used only after a dispatched click has been proven to deliver nothing to the
    page: the browser acknowledged the input, and the page received no event.
    """
    try:
        clicked = await evaluate_bounded(page, 
            """(selector) => {
                const el = document.querySelector(selector);
                if (!el) return false;
                el.click();
                return true;
            }""",
            selector,
        )
        return clicked is True
    except Exception:
        return False


def should_resend_claim(
    click_snapshot, before_points, after_points, pre_click_signed_today
):
    """Decide whether the claim must be re-sent through the page's own DOM click.

    The recorder cannot see the whole truth: it reports a quiet page on accounts
    whose claim did land, and it loses everything when the page is replaced. So
    the decision rests on the two facts that cannot lie - Xiaomi's own answer
    before the click, and the wallet after it.

    Re-sending is allowed only when Xiaomi said, moments before the click, that
    today was not signed, and the wallet has not moved since. In that state a
    second click cannot double-credit anything: the site credits one claim a
    day. A recorded input event still vetoes, because then the click provably
    arrived and the page simply has not answered yet.
    """
    if pre_click_signed_today is not False:
        return False
    if before_points is None or after_points is None:
        return False
    if str(after_points) != str(before_points):
        return False
    if isinstance(click_snapshot, dict) and click_snapshot.get("events"):
        return False
    return True


async def append_click_diagnostics(page, details):
    """Add the recorded click evidence to the diagnostic report."""
    if not hasattr(page, "_click_api_responses"):
        return

    snapshot = await read_click_probe(page)
    probe = snapshot["events"] if isinstance(snapshot, dict) else None
    if isinstance(snapshot, dict) and not snapshot.get("same_document"):
        details.append(
            "Click probe: the page was replaced after the recorder was armed, so "
            "any events recorded before the replacement were lost."
        )

    if not getattr(page, "_click_probe_armed", False):
        # An unarmed recorder must never be read as "nothing reached the page".
        details.append(
            "Click probe: unavailable (recorder did not arm on this page)."
        )
    elif isinstance(probe, list) and probe:
        types = [str(item.get("type", "")) for item in probe if isinstance(item, dict)]
        last = probe[-1] if isinstance(probe[-1], dict) else {}
        details.append(
            "Click probe: events=" + ",".join(types)
            + f"; last=<{last.get('tag')} class='{last.get('cls')}'>"
            + f" at ({last.get('x')},{last.get('y')}) trusted={last.get('trusted')}"
        )
    elif isinstance(probe, list):
        details.append(
            "Click probe: no pointer, mouse, touch or click event reached the document."
        )
    else:
        details.append("Click probe: unavailable.")

    try:
        markup = await evaluate_bounded(page, 
            "() => { const el = document.querySelector('.points-center__signin');"
            " return el ? el.outerHTML.slice(0, 320) : 'missing'; }"
        )
    except Exception:
        markup = None
    if isinstance(markup, str):
        details.append(
            "Sign-in markup: " + re.sub(r"\s+", " ", sanitize_message(markup))[:320]
        )

    console_errors = getattr(page, "_click_console_errors", [])
    details.append(
        "Console errors: "
        + ("none" if not console_errors else " | ".join(console_errors))
    )
    js_exceptions = getattr(page, "_click_js_exceptions", [])
    details.append(
        "Uncaught page errors: "
        + ("none" if not js_exceptions else " | ".join(js_exceptions))
    )
    failed = getattr(page, "_click_failed_requests", [])
    details.append(
        "Failed requests: " + ("none" if not failed else " | ".join(failed))
    )
    api_responses = getattr(page, "_click_api_responses", [])
    details.append(
        "Points API traffic: "
        + ("none" if not api_responses else " | ".join(api_responses))
    )


async def fetch_rewardcenter_api_status(page, refresh=False):
    """Return the response captured from Xiaomi's own page request.

    With refresh=True, reload Points Center so Xiaomi itself makes a fresh
    reward-center request; do not synthesize a second API request.
    """
    if not hasattr(page, "_rewardcenter_api_event"):
        return None
    try:
        if refresh:
            page._rewardcenter_api_status = None
            page._rewardcenter_api_event.clear()
            await page.reload(wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)

        try:
            await asyncio.wait_for(page._rewardcenter_api_event.wait(), timeout=15)
        except asyncio.TimeoutError:
            return None

        tasks = list(getattr(page, "_rewardcenter_api_tasks", []))
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        result = getattr(page, "_rewardcenter_api_status", None)
        return result if isinstance(result, dict) else None
    except Exception:
        return None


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
        raw_streak = await streak_el.inner_text(timeout=READ_TIMEOUT_MS)
        streak_val = re.sub(r"\s+", "", raw_streak).strip()

        # 4. Inspect interactive fire controls
        label_locator = page.locator(AVAILABILITY_LABEL_SELECTOR)
        label_count = await label_locator.count()

        fire_locator = page.locator(VERIFIED_DAILY_FIRE_SELECTOR)
        fire_count = await fire_locator.count()

        # Prefer Xiaomi's own reward-center status when the endpoint responds.
        # Invalid API data is UNKNOWN (fail-closed); only a network/fetch failure
        # falls back to the original visible-label method.
        api_status = await fetch_rewardcenter_api_status(page)
        if api_status is not None:
            verified_api = validate_rewardcenter_api_status(api_status)
            if verified_api is None:
                return (
                    "UNKNOWN",
                    None,
                    "Xiaomi reward-center API response failed strict validation; refusing to infer claim state.",
                )

            streak_match = re.fullmatch(r"([0-7])/7", streak_val)
            if not streak_match or int(streak_match.group(1)) != verified_api["streak"]:
                return (
                    "UNKNOWN",
                    None,
                    f"Visible streak '{streak_val}' does not match Xiaomi API streak {verified_api['streak']}; refusing to infer claim state.",
                )

            if verified_api["has_signed_today"] is True:
                return (
                    "CLAIMED",
                    None,
                    f"Xiaomi reward-center API confirms hasSignedToday=True (streak: '{streak_val}'); no click required.",
                )

            if fire_count != 1:
                return (
                    "UNKNOWN",
                    None,
                    f"Xiaomi API says hasSignedToday=False, but fire target count is {fire_count} (expected exactly 1).",
                )
            if label_count > 1:
                return (
                    "UNKNOWN",
                    None,
                    f"Ambiguous availability label count={label_count}; refusing to click.",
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

            # If Xiaomi renders a label, it must agree. Absence is acceptable
            # only because the successful API response is the availability proof.
            if label_count == 1:
                label_el = label_locator.first
                if not await label_el.is_visible():
                    return ("UNKNOWN", None, "Availability label exists but is not visible.")
                normalized_label = re.sub(r"\s+", " ", await label_el.inner_text(timeout=READ_TIMEOUT_MS)).strip()
                if not AVAILABLE_ACTION_TEXT.match(normalized_label):
                    return (
                        "UNKNOWN",
                        None,
                        f"Availability label '{normalized_label}' contradicts Xiaomi API availability; refusing to click.",
                    )

            return (
                "AVAILABLE",
                fire_el,
                f"Xiaomi API confirms hasSignedToday=False (HTTP 200, errno 0), streak '{streak_val}', and one visible enabled fire target.",
            )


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

            raw_label = await label_el.inner_text(timeout=READ_TIMEOUT_MS)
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


async def dispatch_claim_gate(
    page, claim_state, target_control, bot_mode=None, enable_claim=None,
    selector=None, expected_live_balance=None,
):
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
    note_stage("gate: control presence confirmed")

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

        raw_streak = await streak_el.inner_text(timeout=READ_TIMEOUT_MS)
        normalized_streak = re.sub(r"\s+", "", raw_streak).strip()
        if not VALID_STREAK_PATTERN.match(normalized_streak):
            gate_details.append(
                f"Pre-click recheck failed: streak counter text '{normalized_streak}' is invalid (expected 0/7 through 7/7); refusing to click."
            )
            return ("CLAIM_STATE_UNCERTAIN", gate_details, 0)

        note_stage("gate: streak recheck passed")
        # 2. Reconfirm status with a fresh Xiaomi API request immediately before interaction.
        fresh_api_status = await fetch_rewardcenter_api_status(page, refresh=True)
        if fresh_api_status is not None:
            fresh_api = validate_rewardcenter_api_status(fresh_api_status)
            if fresh_api is None or fresh_api["has_signed_today"] is not False:
                gate_details.append(
                    "Pre-click API recheck failed: Xiaomi response is invalid or no longer confirms hasSignedToday=False; refusing to click."
                )
                return ("CLAIM_STATE_UNCERTAIN", gate_details, 0)
            if fresh_api["streak"] != int(normalized_streak.split("/", 1)[0]):
                gate_details.append(
                    "Pre-click API recheck failed: API streak does not match the visible streak; refusing to click."
                )
                return ("CLAIM_STATE_UNCERTAIN", gate_details, 0)

            # A present label must agree; a missing label is allowed only with
            # this fresh, successful API confirmation.
            label_locator = page.locator(AVAILABILITY_LABEL_SELECTOR)
            label_count = await label_locator.count()
            if label_count > 1:
                gate_details.append("Pre-click API recheck failed: ambiguous availability labels; refusing to click.")
                return ("CLAIM_STATE_UNCERTAIN", gate_details, 0)
            if label_count == 1:
                label_el = label_locator.first
                if not await label_el.is_visible():
                    gate_details.append("Pre-click API recheck failed: availability label is not visible; refusing to click.")
                    return ("CLAIM_STATE_UNCERTAIN", gate_details, 0)
                normalized_label = re.sub(r"\s+", " ", await label_el.inner_text(timeout=READ_TIMEOUT_MS)).strip()
                if not AVAILABLE_ACTION_TEXT.match(normalized_label):
                    gate_details.append("Pre-click API recheck failed: visible label contradicts API availability; refusing to click.")
                    return ("CLAIM_STATE_UNCERTAIN", gate_details, 0)
            gate_details.append("Fresh pre-click Xiaomi API response confirms hasSignedToday=False and matching streak.")
        else:
            # Fail-safe compatibility path: without an API response, retain the
            # original strict requirement for the positive Tap-to-collect label.
            label_locator = page.locator(AVAILABILITY_LABEL_SELECTOR)
            if await label_locator.count() != 1:
                lbl_count = await label_locator.count()
                gate_details.append(
                    f"Pre-click recheck failed: availability label '{AVAILABILITY_LABEL_SELECTOR}' count is {lbl_count} (expected exactly 1); refusing to click."
                )
                return ("CLAIM_STATE_UNCERTAIN", gate_details, 0)
            label_el = label_locator.first
            if not await label_el.is_visible():
                gate_details.append("Pre-click recheck failed: availability label is not visible; refusing to click.")
                return ("CLAIM_STATE_UNCERTAIN", gate_details, 0)
            normalized_label = re.sub(r"\s+", " ", await label_el.inner_text(timeout=READ_TIMEOUT_MS)).strip()
            if not AVAILABLE_ACTION_TEXT.match(normalized_label):
                gate_details.append(
                    f"Pre-click recheck failed: availability label text '{normalized_label}' does not match the expected available pattern; refusing to click."
                )
                return ("CLAIM_STATE_UNCERTAIN", gate_details, 0)

        note_stage("gate: fresh API recheck passed")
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

        note_stage("gate: fire target recheck passed")
        # 7. Xiaomi animates this fire control continuously (btnMove). Pause only
        # this verified target's visual animation so Playwright can perform its
        # normal visibility/stability/hit-target checks. Never force the click.
        try:
            # add_style_tag carries no timeout of its own; a frame that is busy
            # would hold the gate open for as long as the browser lives.
            await asyncio.wait_for(
                page.add_style_tag(
                    content=(
                        f"{VERIFIED_DAILY_FIRE_SELECTOR} {{"
                        " animation-play-state: paused !important;"
                        " transition: none !important;"
                        " }"
                    )
                ),
                timeout=READ_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            gate_details.append(
                "Pre-click recheck failed: the page did not accept the animation "
                "pause within the read timeout; refusing to click."
            )
            note_stage("gate: animation pause timed out")
            return ("DAILY_FIRE_CONTROL_NOT_CONFIRMED", gate_details, 0)
        await page.wait_for_timeout(150)

        animation_state = await evaluate_bounded(fresh_target, 
            "element => getComputedStyle(element).animationPlayState"
        )
        if any(value.strip().lower() != "paused" for value in animation_state.split(",")):
            gate_details.append(
                f"Pre-click recheck failed: fire-button animation was not paused (state={animation_state!r}); refusing to click."
            )
            return ("DAILY_FIRE_CONTROL_NOT_CONFIRMED", gate_details, 0)

        first_box = await fresh_target.bounding_box(timeout=READ_TIMEOUT_MS)
        await page.wait_for_timeout(160)
        second_box = await fresh_target.bounding_box(timeout=READ_TIMEOUT_MS)
        if first_box is None or second_box is None or any(
            abs(first_box[key] - second_box[key]) > 0.5
            for key in ("x", "y", "width", "height")
        ):
            gate_details.append(
                "Pre-click recheck failed: fire-button geometry remained unstable after pausing its animation; refusing to click."
            )
            return ("DAILY_FIRE_CONTROL_NOT_CONFIRMED", gate_details, 0)

        # For adaptive claims, re-read the wallet after every other pre-click
        # check. If it changed since the manager's reconciled snapshot, stop.
        if expected_live_balance is not None:
            latest_balance = await get_points_balance(page)
            try:
                expected_number = int(str(expected_live_balance).replace(",", "").strip())
                latest_number = int(str(latest_balance).replace(",", "").strip())
            except (TypeError, ValueError):
                gate_details.append(
                    "Final pre-click balance recheck failed: expected or live balance was unavailable; refusing to click."
                )
                return ("BALANCE_SNAPSHOT_CHANGED_BEFORE_CLICK_HOLD", gate_details, 0)
            page._adaptive_last_balance_check = latest_number
            if latest_number != expected_number:
                gate_details.append(
                    f"Final pre-click balance recheck failed: wallet changed from "
                    f"{expected_number} to {latest_number}; refusing to click and requiring ledger reconciliation."
                )
                return ("BALANCE_SNAPSHOT_CHANGED_BEFORE_CLICK_HOLD", gate_details, 0)

        # Dispatch exactly one ordinary Playwright click. Do not use force=True.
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
    if should_send_telegram_notification(
        result="ERROR", startup_failure=True
    ):
        await send_telegram(format_telegram_notification(
            result="ERROR", startup_failure=True
        ))
    else:
        print("Startup-failure Telegram notification suppressed by retry policy.")


async def main(exit_on_finish=True):
    if not automation_runtime_authorized():
        message = (
            "AUTOMATION_PAUSED_TERMS_CLEARANCE_REQUIRED: refusing all Xiaomi browser access. "
            "Both XIAOMI_AUTOMATION_ENABLED and XIAOMI_AUTOMATION_TERMS_CONFIRMED "
            "must be explicitly true only after written Xiaomi clearance and a reviewed release."
        )
        print(message)
        try:
            (ARTIFACTS / "diagnostic.txt").write_text(
                "result=AUTOMATION_PAUSED_TERMS_CLEARANCE_REQUIRED\n" + message + "\n",
                encoding="utf-8",
            )
        except Exception:
            pass
        if exit_on_finish:
            sys.exit(2)
        return 2
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    screenshot_path = ARTIFACTS / f"points-center-{timestamp}.png"
    result = "UNKNOWN"
    details = []
    before_points = None
    after_points = None
    claim_confirmed_at = None
    xiaomi_has_signed_today = None
    xiaomi_streak_days = None
    cdn_403_blocked = False
    cdn_reference = None
    xiaomi_streak_source = "unavailable"
    xiaomi_streak_observation_stage = "unavailable"
    xiaomi_streak_observed_at = None
    paced_claim_safety_result = "NOT_APPLICABLE"
    balance_snapshot_gate = "NOT_APPLICABLE"
    expected_daily_fire_credit_points = None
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
    browser_channel_used = "unknown"
    browser_version = ""

    playwright = None
    browser = None
    context = None
    page = None

    try:
        # 1. Startup initialization & storage state loading
        state = load_storage_state()
        state, dropped_akamai_cookies = sanitize_storage_state(state)
        details.append(
            "Akamai ticket cookies dropped: "
            + (", ".join(dropped_akamai_cookies) if dropped_akamai_cookies else "none")
        )

        # 2. Browser & Context initialization
        playwright = await async_playwright().start()
        browser, browser_channel_used = await launch_browser(playwright, details)
        note_stage("browser launched")
        browser_version = str(getattr(browser, "version", "") or "")
        device, aligned_ua_major = align_device_to_browser(
            playwright.devices["Pixel 7"], browser_version
        )
        if aligned_ua_major:
            details.append(
                "Client user agent aligned to the running browser: "
                f"{aligned_ua_major} (the device list advertised another version)"
            )
        context = await browser.new_context(
            **device,
            storage_state=state,
            locale="en-IN",
            timezone_id="Asia/Kolkata",
        )
        page = await context.new_page()
        install_rewardcenter_api_capture(page)
        install_click_diagnostics(page)

        # 3. Page navigation and interaction
        await warm_up_edge_ticket(page, details)
        response = await page.goto(TARGET_URL, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
        note_stage("edge warm-up done")
        record_landing_chain(response, details, "attempt 1")
        response = await upgrade_plain_http_landing(page, response, details)
        if response is not None and response.status == 403:
            cdn_403_blocked = True
            details.append("HTTP status (attempt 1): 403")
            try:
                await asyncio.wait_for(
                    context.close(), timeout=TEARDOWN_TIMEOUT_SECONDS
                )
            except Exception:
                pass
            context = await browser.new_context(
                **device,
                storage_state=state,
                locale="en-IN",
                timezone_id="Asia/Kolkata",
            )
            page = await context.new_page()
            install_rewardcenter_api_capture(page)
            install_click_diagnostics(page)
            await warm_up_edge_ticket(page, details)
            response = await page.goto(
                CDN_403_FALLBACK_URL, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS
            )
            record_landing_chain(response, details, "attempt 2")
            response = await upgrade_plain_http_landing(page, response, details)
            details.append(
                f"HTTP status (attempt 2): {response.status if response is not None else 'none'}"
            )
            cdn_403_blocked = response is not None and response.status == 403
            if cdn_403_blocked:
                # Two refusals in a row: ask once, without cookies, so the run
                # itself says whether the session or the runner's address is
                # being refused.
                await probe_edge_without_cookies(browser, device, details)
        if response:
            details.append(f"HTTP status: {response.status}")
        try:
            await page.wait_for_load_state("networkidle", timeout=15000)
        except PlaywrightTimeoutError:
            details.append("Network-idle wait timed out; proceeding with loaded DOM.")
        await page.wait_for_timeout(2500)
        await arm_click_probe(page)
        note_stage("points page loaded")

        page_location = sanitize_url(page.url)
        page_text = await page.locator("body").inner_text(timeout=15000)
        if response is not None and response.status == 403:
            cdn_403_blocked = True
            match = re.search(
                r"Reference #\d+\.[0-9a-fA-F]+\.[0-9]+\.[0-9a-fA-F]+", page_text or ""
            )
            if match:
                cdn_reference = match.group(0)
                details.append(f"Akamai block reference: {cdn_reference}")

        # 3.1 Points balance detection from dedicated wallet DOM element
        before_points = await get_points_balance(page)
        note_stage("wallet read")
        details.append(
            f"Mi Points balance ({POINTS_BALANCE_SELECTOR}): "
            f"{'yes (' + before_points + ')' if before_points is not None else 'not detected'}"
        )

        # Capture only the genuine Xiaomi response initiated by the Points Center page.
        # A DOM counter alone is not promoted into a typed API observation.
        live_rewardcenter = validate_rewardcenter_api_status(
            await fetch_rewardcenter_api_status(page)
        )
        if live_rewardcenter is not None:
            xiaomi_has_signed_today = live_rewardcenter["has_signed_today"]
            xiaomi_streak_days = live_rewardcenter["streak"]
            xiaomi_streak_source = "rewardcenter_api"
            xiaomi_streak_observation_stage = "pre_click_api"
            xiaomi_streak_observed_at = datetime.now(
                timezone(timedelta(hours=5, minutes=30))
            ).isoformat(timespec="seconds")

        # 3.2 Collect client environment and mobile emulation diagnostics
        client_ua = await evaluate_bounded(page, "() => navigator.userAgent")
        client_viewport = await evaluate_bounded(page, 
            "() => ({ width: window.innerWidth, height: window.innerHeight, dpr: window.devicePixelRatio })"
        )
        has_touch = await evaluate_bounded(page, 
            "() => ('ontouchstart' in window) || (navigator.maxTouchPoints > 0)"
        )
        touch_points = await evaluate_bounded(page, "() => navigator.maxTouchPoints || 0")
        android_restriction_detected = bool(ANDROID_RESTRICTION_TEXT.search(page_text))

        # 3.3 Diagnostic inspection of verified daily fire selector
        verified_loc = page.locator(VERIFIED_DAILY_FIRE_SELECTOR)
        v_count = await verified_loc.count()
        if v_count == 1:
            v_el = verified_loc.first
            v_vis = await v_el.is_visible()
            v_box = await v_el.bounding_box(timeout=READ_TIMEOUT_MS)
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

            safety_decision = "STREAK_GUARD_NOT_APPLICABLE"
            if BOT_MODE == "claim" and ENABLE_DAILY_CLAIM:
                if adaptive_controller_enabled():
                    # Capture the expected reward from fresh Xiaomi status before any click.
                    expected_daily_fire_credit_points = (
                        expected_daily_fire_credit_from_validated_status(live_rewardcenter)
                    )
                    balance_snapshot_gate = adaptive_expected_balance_gate(
                        controller_enabled=True,
                        expected_balance=os.getenv(
                            "XIAOMI_ACCOUNT_EXPECTED_BALANCE_POINTS"
                        ),
                        observed_balance=before_points,
                    )
                    non_blocking_balance_states = {
                        "BALANCE_SNAPSHOT_MATCH",
                        "EXACT_PLUS_10_LIKELY_MANUAL_CLAIM_CHECK_LIVE_BUTTON",
                        "POSITIVE_BALANCE_INCREASE_CHECK_LIVE_BUTTON",
                    }
                    if balance_snapshot_gate == "EXACT_PLUS_10_LIKELY_MANUAL_CLAIM_CHECK_LIVE_BUTTON":
                        details.append(
                            "Wallet increased by +10 since saved snapshot; treating as a likely manual claim "
                            "and verifying live Xiaomi claim status. Weekly pacing still applies."
                        )
                    elif balance_snapshot_gate == "POSITIVE_BALANCE_INCREASE_CHECK_LIVE_BUTTON":
                        details.append(
                            "Wallet increased by a non-10 positive amount since saved snapshot; not proof of a "
                            "manual claim. Verifying live Xiaomi claim status and weekly pacing."
                        )
                    elif balance_snapshot_gate != "BALANCE_SNAPSHOT_MATCH":
                        details.append(
                            f"Balance gate held before click: {balance_snapshot_gate}; "
                            "negative, missing, or invalid balance data fails closed."
                        )
                    if live_rewardcenter is not None and live_rewardcenter.get("has_signed_today") is True:
                        safety_decision = "XIAOMI_ALREADY_SIGNED_TODAY"
                    elif balance_snapshot_gate not in non_blocking_balance_states:
                        safety_decision = balance_snapshot_gate
                    else:
                        target_gate = adaptive_account_claim_gate(
                            controller_enabled=True,
                            global_release=adaptive_claims_release_authorized(),
                            annual_budget_allowed=(
                                os.getenv("XIAOMI_ACCOUNT_ANNUAL_BUDGET_ALLOWED", "false")
                                .strip().lower() == "true"
                            ),
                            observed_balance=before_points,
                            target_points=int(os.getenv("TARGET_POINTS", "5000")),
                        )
                        if target_gate != "CLAIM_ACTION_ALLOWED":
                            safety_decision = target_gate
                        else:
                            pace_decision = paced_claim_safety_decision(
                                live_rewardcenter,
                                allow_sixth_consecutive_claim=ALLOW_SIXTH_CONSECUTIVE_CLAIM,
                                require_live_status=REQUIRE_LIVE_REWARDCENTER_STATUS_FOR_PACED_CLAIM,
                                force_seventh_day_claim=FORCE_SEVENTH_DAY_CLAIM,
                                seventh_day_commitment_budget_allowed=(
                                    os.getenv(
                                        "XIAOMI_ACCOUNT_SEVENTH_DAY_COMMITMENT_BUDGET_ALLOWED",
                                        "false",
                                    ).strip().lower() == "true"
                                ),
                            )
                            if pace_decision not in {
                                "STREAK_SAFE_FOR_SCHEDULED_CLAIM",
                                "ALLOW_UNKNOWN_STREAK_FOR_MAXIMUM_PLAN",
                                "PROTECT_SEVENTH_DAY_BONUS",
                            }:
                                safety_decision = pace_decision
                            else:
                                wallet_capacity_gate = adaptive_wallet_capacity_claim_gate(
                                    controller_enabled=True,
                                    observed_balance=before_points,
                                    wallet_reserve_points=os.getenv(
                                        "XIAOMI_ACCOUNT_WALLET_RESERVE_POINTS"
                                    ),
                                    expected_credit_points=expected_daily_fire_credit_points,
                                    max_wallet_balance=MAX_MI_POINTS_WALLET_BALANCE,
                                )
                                if wallet_capacity_gate in {
                                    "WALLET_CAPACITY_AVAILABLE",
                                    "WALLET_CREDIT_MAY_LAPSE",
                                }:
                                    safety_decision = pace_decision
                                    if wallet_capacity_gate == "WALLET_CREDIT_MAY_LAPSE":
                                        details.append(
                                            "Daily check-in remains allowed; the expected points may not be credited "
                                            "because wallet headroom is insufficient."
                                        )
                                else:
                                    safety_decision = wallet_capacity_gate
                else:
                    # Compatibility for workflows that have not opted into the
                    # adaptive manager: keep their pre-existing claim behavior.
                    safety_decision = "STREAK_GUARD_NOT_APPLICABLE"
                paced_claim_safety_result = safety_decision
                details.append(f"Paced-claim safety decision: {safety_decision}")

            if safety_decision == "XIAOMI_ALREADY_SIGNED_TODAY":
                gate_result, gate_details, clicks = (
                    "ALREADY_CLAIMED_NO_ACTION",
                    ["Xiaomi reward-center API already records today's check-in; no click was sent."],
                    0,
                )
            elif safety_decision in {
                "SIXTH_CONSECUTIVE_CLAIM_HELD_FOR_SLOW_PACE",
                "LIVE_STREAK_STATUS_UNAVAILABLE_HOLD",
                "STALE_SEVENTH_DAY_OVERRIDE_CANCELLED",
                "ADAPTIVE_CLAIMS_RELEASE_GATE_CLOSED",
                "ANNUAL_CREDIT_LEDGER_CLOSED",
                "SEVENTH_DAY_COMMITMENT_BUDGET_UNAVAILABLE_HOLD",
                "BALANCE_SNAPSHOT_MISMATCH_REQUIRES_RECONCILIATION",
                "BALANCE_EXPECTATION_UNAVAILABLE_HOLD",
                "BALANCE_SNAPSHOT_CHANGED_BEFORE_CLICK_HOLD",
                "TARGET_BALANCE_HELD_NO_CLAIM",
                "BALANCE_UNAVAILABLE_HOLD",
                "WALLET_CAPACITY_INSUFFICIENT_HOLD",
                "WALLET_CAPACITY_BUDGET_UNAVAILABLE_HOLD",
                "WALLET_CAPACITY_UNAVAILABLE_HOLD",
            }:
                hold_reason = (
                    "No click sent: wallet decreased unexpectedly or required balance data was unavailable."
                    if safety_decision in {
                        "BALANCE_SNAPSHOT_MISMATCH_REQUIRES_RECONCILIATION",
                        "BALANCE_EXPECTATION_UNAVAILABLE_HOLD",
                        "BALANCE_SNAPSHOT_CHANGED_BEFORE_CLICK_HOLD",
                        "BALANCE_UNAVAILABLE_HOLD",
                    }
                    else "No click sent: a slow-pace claim requires verified live streak state and must not create an unplanned seventh-day commitment."
                )
                gate_result, gate_details, clicks = (
                    safety_decision,
                    [hold_reason],
                    0,
                )
            else:
                gate_result, gate_details, clicks = await dispatch_claim_gate(
                    page=page,
                    claim_state=claim_state,
                    target_control=target_control,
                    bot_mode=BOT_MODE,
                    enable_claim=ENABLE_DAILY_CLAIM,
                    selector=CLAIM_BUTTON_SELECTOR,
                    expected_live_balance=(
                        before_points if adaptive_controller_enabled() else None
                    ),
                )
                if gate_result == "BALANCE_SNAPSHOT_CHANGED_BEFORE_CLICK_HOLD":
                    balance_snapshot_gate = gate_result
                    final_observed_balance = getattr(
                        page, "_adaptive_last_balance_check", None
                    )
                    if type(final_observed_balance) is int:
                        after_points = str(final_observed_balance)
            details.extend(gate_details)

            note_stage("pre-click checks complete")
            if gate_result == "CLICK_DISPATCHED":
                # The expected award was captured from fresh pre-click streak status above.
                # The wallet delta is a cross-check, not proof of gross credit.
                await page.wait_for_timeout(5000)
                note_stage("click dispatched")
                click_snapshot = await read_click_probe(page)
                after_points = await get_points_balance(page)
                if isinstance(click_snapshot, dict):
                    details.append(
                        "Click probe before any fallback: events={}, same_document={}, "
                        "pre_click_signed_today={}".format(
                            len(click_snapshot["events"]),
                            bool(click_snapshot.get("same_document")),
                            xiaomi_has_signed_today,
                        )
                    )
                # Re-send only when every signal says nothing happened: no event
                # reached the page, the page was not replaced, and the wallet did
                # not move. Any one of those means the click may already have
                # landed, and a second one would be a duplicate action.
                nothing_happened = should_resend_claim(
                    click_snapshot, before_points, after_points, xiaomi_has_signed_today
                )
                if nothing_happened:
                    # The browser acknowledged the dispatched click and the page
                    # received nothing at all, so nothing was actioned yet. Re-send
                    # it through the page's own DOM click, which does not depend on
                    # the browser delivering trusted input.
                    if await click_in_page(page, CLAIM_BUTTON_SELECTOR):
                        details.append(
                            "No input event reached the page after the dispatched click; "
                            "the claim was re-sent with the page's own DOM click."
                        )
                        await page.wait_for_timeout(5000)
                    else:
                        details.append(
                            "No input event reached the page, and the in-page click "
                            "found no target to click."
                        )
                await append_click_diagnostics(page, details)
                if nothing_happened:
                    # Only the re-sent click needs a fresh reading; otherwise the
                    # balance captured above is the post-click truth.
                    after_points = await get_points_balance(page)
                updated_text = await page.locator("body").inner_text(timeout=15000)

                post_state, _, post_reason = await inspect_daily_fire_state(page)

                if before_points is not None and after_points is not None and int(after_points) > int(before_points):
                    result = "DAILY_CLAIM_VERIFIED_POINTS_INCREASED"
                    claim_confirmed_at = datetime.now(
                        timezone(timedelta(hours=5, minutes=30))
                    ).isoformat(timespec="seconds")
                    details.append(f"Points balance increased from {before_points} to {after_points}.")
                elif post_state == "CLAIMED":
                    result = "DAILY_CLAIM_UI_CONFIRMED"
                    claim_confirmed_at = datetime.now(
                        timezone(timedelta(hours=5, minutes=30))
                    ).isoformat(timespec="seconds")
                    details.append(f"Xiaomi confirmed completed check-in: {post_reason}")
                elif ALREADY_CLAIMED_TEXT.search(updated_text):
                    result = "DAILY_CLAIM_UI_CONFIRMED"
                    claim_confirmed_at = datetime.now(
                        timezone(timedelta(hours=5, minutes=30))
                    ).isoformat(timespec="seconds")
                    details.append("Xiaomi displayed a daily check-in completion state after the click.")
                else:
                    result = "CLICK_NOT_VERIFIED"
                    details.append("Click was sent, but no confirmed points increase or completion state was detected.")

                # Re-read Xiaomi's own status after the click. This is an observation
                # only; if the response is absent or invalid, retain the prior value.
                post_rewardcenter = validate_rewardcenter_api_status(
                    await fetch_rewardcenter_api_status(page, refresh=True)
                )
                if post_rewardcenter is not None:
                    xiaomi_has_signed_today = post_rewardcenter["has_signed_today"]
                    xiaomi_streak_days = post_rewardcenter["streak"]
                    xiaomi_streak_source = "rewardcenter_api"
                    xiaomi_streak_observation_stage = "post_click_api"
                    xiaomi_streak_observed_at = datetime.now(
                        timezone(timedelta(hours=5, minutes=30))
                    ).isoformat(timespec="seconds")
            else:
                result = gate_result

        # In non-claim/diagnostic mode or on failure/uncertainty, collect candidate elements to aid selector configuration
        if BOT_MODE != "claim" or result in {"DAILY_FIRE_CONTROL_NOT_CONFIRMED", "AMBIGUOUS_SELECTOR", "CLAIM_STATE_UNCERTAIN"}:
            candidate_elements = await inspect_candidate_elements(page)

        note_stage(f"verdict decided: {result}")

    except asyncio.CancelledError:
        # The soft deadline expired. The report is still written by the finally
        # block below and the browser is still closed, so a stopped account
        # explains itself instead of being killed with nothing to show.
        result = "ERROR_CLAIM_DEADLINE_EXCEEDED"
        details.append(
            f"The claim deadline of {SOFT_DEADLINE_SECONDS}s was reached. The run was "
            "stopped at the point named in stage.txt and this report was written "
            "before the browser was closed."
        )
        note_stage(f"deadline reached, stopped with result {result}")
        raise

    except Exception as exc:
        result = "ERROR"
        safe_err = sanitize_message(str(exc))
        details.append(f"{type(exc).__name__}: {safe_err}")

    finally:
        if cdn_403_blocked and result in {
            "BALANCE_UNAVAILABLE_HOLD",
            "UNKNOWN",
            "ERROR",
            # A denied page has no sign-in widget, so the claim gate refuses to
            # click and reports uncertainty. The edge deny is the real cause and
            # it must be named, or the block is recorded as a selector problem.
            "CLAIM_STATE_UNCERTAIN",
        }:
            result = "CDN_ACCESS_DENIED_403"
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
            f"browser_channel={browser_channel_used}",
            f"browser_version={browser_version or 'unknown'}",
            f"touchscreen_enabled={'yes' if has_touch else 'no'} (points={touch_points})",
            f"android_restriction_detected={'yes' if android_restriction_detected else 'no'}",
            f"daily_fire_control_present={'yes' if (control is not None) else 'no'}",
            f"daily_fire_state={claim_state}",
            f"before_points={before_points}",
            f"after_points={after_points}",
            f"claim_confirmed_at={claim_confirmed_at or 'unknown'}",
            f"xiaomi_has_signed_today={str(xiaomi_has_signed_today).lower() if xiaomi_has_signed_today is not None else 'unknown'}",
            f"xiaomi_streak_days={xiaomi_streak_days if xiaomi_streak_days is not None else 'unknown'}",
            f"xiaomi_streak_source={xiaomi_streak_source}",
            f"xiaomi_streak_observation_stage={xiaomi_streak_observation_stage}",
            f"xiaomi_streak_observed_at={xiaomi_streak_observed_at or 'unknown'}",
            f"paced_claim_safety_decision={paced_claim_safety_result}",
            f"balance_snapshot_gate={balance_snapshot_gate}",
            f"expected_balance_points={os.getenv('XIAOMI_ACCOUNT_EXPECTED_BALANCE_POINTS') or 'unknown'}",
            f"expected_daily_fire_credit_points={expected_daily_fire_credit_points if expected_daily_fire_credit_points is not None else 'unknown'}",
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

        # The screenshot comes after the report: a screenshot that hangs must
        # never be able to destroy the only record of what happened.
        if page:
            try:
                await page.screenshot(path=str(screenshot_path), full_page=True)
            except Exception:
                pass

        # Safe independent teardown in reverse dependency order. Every close is
        # bounded: a wedged browser that never answers must not consume the whole
        # account budget and take the run's only evidence with it.
        note_stage("teardown")
        if context:
            try:
                await asyncio.wait_for(context.close(), timeout=TEARDOWN_TIMEOUT_SECONDS)
            except Exception as close_exc:
                safe_close_err = sanitize_message(str(close_exc))
                print(f"Safe teardown: context.close() warning: {type(close_exc).__name__}: {safe_close_err}")

        if browser:
            try:
                await asyncio.wait_for(
                    browser.close(), timeout=TEARDOWN_TIMEOUT_SECONDS
                )
            except Exception as close_exc:
                safe_close_err = sanitize_message(str(close_exc))
                print(f"Safe teardown: browser.close() warning: {type(close_exc).__name__}: {safe_close_err}")

        if playwright:
            try:
                await asyncio.wait_for(
                    playwright.stop(), timeout=TEARDOWN_TIMEOUT_SECONDS
                )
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
    if should_send_telegram_notification(result):
        await send_telegram(format_telegram_notification(
            result, before_points, after_points
        ))
    else:
        print(f"Telegram notification suppressed by retry policy: {result}")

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
    try:
        asyncio.run(asyncio.wait_for(main(), timeout=SOFT_DEADLINE_SECONDS))
    except asyncio.TimeoutError:
        print(
            "result=ERROR_CLAIM_DEADLINE_EXCEEDED "
            f"(soft deadline {SOFT_DEADLINE_SECONDS}s reached; the report was written)"
        )
        sys.exit(1)
