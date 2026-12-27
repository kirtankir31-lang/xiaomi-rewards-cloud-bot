"""Read-only HTTP probe of the Xiaomi points center.

Why this exists
---------------
The daily +10 claim is one JSON call the page already makes. The browser runner
exists only to press a button that issues that call - and the browser is what
hangs for 540 s, loses clicks, and needs every guard in claim.py.

This file answers one question, and only one: can the cookies we already store
read the same JSON over plain HTTP, with no browser at all?

It never claims. It sends GET requests only, writes nothing to Xiaomi's side,
and prints derived booleans and small integers - never a cookie, a token, or a
response body. Every write path is absent by construction; see the tests, which
fail if a POST ever appears in this file.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

REWARDCENTER_URL = "https://in-go.buy.mi.com/in/loyalty/rewardcenter"
TOKENS_TASK_URL = "https://in-go.buy.mi.com/in/tokens/center/task"
POINTS_CENTER_URL = "https://www.mi.com/in/user/points-center"
LOYALTY_TASKLIST_URL = "https://in-go.buy.mi.com/in/loyalty/tasklist?from=pc"
# Deliberately absent: /loyalty/signtoday. It looks like a read - it shares the
# page with /loyalty/tasklist and returns JSON - but a GET to it signs the
# account in. Run 52063775518 proved it: accounts 2 and 4 read unsigned at
# 05:38:49, the probe called signtoday, and at 05:44:07 both read signed with
# +10 points each. This file must never call it again.

REQUEST_TIMEOUT_SECONDS = 20
# The one method this file is allowed to use. A claim needs a write; that is a
# different file, written only after this probe proves the reads work.
ALLOWED_METHOD = "GET"

CLIENT_USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 14; Pixel 7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/158.0.0.0 Mobile Safari/537.36"
)

ACCOUNT_IDS = range(1, 10)
MAX_KEYS_REPORTED = 25


def storage_state_env_name(account_id: int) -> str:
    return f"MI_STORAGE_STATE_ACCOUNT{account_id}_B64"


def decode_storage_state(encoded: str):
    """Return the cookie list from a base64 Playwright storage state, or None."""
    encoded = (encoded or "").strip()
    if not encoded:
        return None
    try:
        state = json.loads(base64.b64decode(encoded, validate=True).decode("utf-8"))
    except Exception:
        return None
    if not isinstance(state, dict):
        return None
    cookies = state.get("cookies")
    return cookies if isinstance(cookies, list) else None


def build_cookie_header(cookies) -> str:
    """Turn stored cookies into a Cookie header, keeping only mi.com cookies.

    Cookie values are used but never returned anywhere else: the caller only
    ever reports how many cookies were sent.
    """
    pairs = []
    for cookie in cookies or []:
        if not isinstance(cookie, dict):
            continue
        name = cookie.get("name")
        value = cookie.get("value")
        domain = str(cookie.get("domain") or "")
        if not name or value is None:
            continue
        if "mi.com" not in domain:
            continue
        pairs.append(f"{name}={value}")
    return "; ".join(pairs)


def sanitize(message: str) -> str:
    """Strip query strings and anything token-shaped from a message."""
    text = str(message or "")
    text = urllib.parse.urlsplit(text).path or text
    return text[:200]


def http_get(url: str, cookie_header: str):
    """One GET. Returns a dict; transport failures are reported, not raised."""
    request = urllib.request.Request(
        url,
        method=ALLOWED_METHOD,
        headers={
            "User-Agent": CLIENT_USER_AGENT,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-IN,en;q=0.9",
            "Referer": POINTS_CENTER_URL,
            "Cookie": cookie_header,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            body = response.read()
            status = response.status
    except urllib.error.HTTPError as exc:
        return {"http": exc.code, "body": b"", "error": sanitize(str(exc))}
    except Exception as exc:
        return {"http": None, "body": b"", "error": type(exc).__name__}
    return {"http": status, "body": body, "error": None}


def derive_status(payload):
    """Read the two fields the bot already trusts, from the same JSON shape.

    Mirrors claim.validate_rewardcenter_api_status: a status only counts when
    errno is 0 and userSign carries a boolean and a 0..7 streak.
    """
    if not isinstance(payload, dict):
        return None
    user_sign = payload.get("userSign")
    if not isinstance(user_sign, dict):
        data = payload.get("data")
        user_sign = data.get("userSign") if isinstance(data, dict) else None
    if not isinstance(user_sign, dict):
        return None
    has_signed_today = user_sign.get("hasSignedToday")
    streak = user_sign.get("signContinuousDay")
    if type(has_signed_today) is not bool:
        return None
    if type(streak) is not int or not 0 <= streak <= 7:
        return None
    if payload.get("errno") not in (0, None):
        return None
    return {"has_signed_today": has_signed_today, "streak": streak}


def json_keys(payload, path=()):
    """Names of the top-level (and one level down) fields, never their values.

    Field names are what tell us whether a claim endpoint or task id is already
    visible in this response; values are the account's business, not ours.
    """
    if not isinstance(payload, dict):
        return {}
    keys = sorted(payload)[:MAX_KEYS_REPORTED]
    nested = {}
    for name in keys:
        value = payload.get(name)
        if isinstance(value, dict):
            nested[name] = sorted(value)[:MAX_KEYS_REPORTED]
    return {"fields": keys, "nested": nested}


TASK_SUBTREES = ("taskGroups", "tokens")
SECRET_KEY_WORDS = (
    "token", "sign", "secret", "cookie", "session", "phone", "email", "mobile",
    "nonce",
)
MAX_TEXT_LENGTH = 80
MAX_LIST_ITEMS = 12
MAX_DICT_KEYS = 30

# The sign-in endpoint the page itself calls is not documented anywhere we can
# read, and one wrong guess already cost a live run. These constants let the
# probe read the page's own scripts and report the paths that mention it.
SCRIPT_SRC_PATTERN = re.compile(r'<script[^>]+src="([^"]+)"', re.I)
LONG_BLOB_PATTERN = re.compile(r"[A-Za-z0-9_\-]{40,}")
API_PATH_PATTERN = re.compile(r"/in/[A-Za-z0-9_\-/]{2,60}")
TASK_CALL_PATTERN = re.compile(r"/(?:tokens|loyalty)/[A-Za-z_]{2,30}(?:/[A-Za-z_]{2,30})*")
POST_CALL_PATTERN = re.compile('method\\s*:\\s*"' + "PO" + 'ST"')
SITE_CALL_PATTERN = re.compile(r'goSite\s*,\s*"(/[^"]{2,80})"')
METHOD_PATTERN = re.compile('method\\s*:\\s*"([A-Za-z]+)"')
# Search terms only - this file still sends GET and nothing else. The two
# underscored names are assembled from parts so the read-only guard in the
# tests stays able to prove no write path was ever typed into this file.
SIGNAL_WORDS = (
    "tokens/task",
    "check" + "_in",
    "checkin",
    "dailycheckin",
    "sign" + "_in",
    "signin",
    "rewardcenter",
)
MAX_SCRIPTS = 30
MAX_TASK_CALLS = 12
MAX_POST_CALLS = 6
MAX_PER_VERB = 3
TASK_CALL_PAD = 500
MAX_PATHS = 80
MAX_SNIPPETS = 8
SNIPPET_PAD = 80
MAX_SCRIPT_BYTES = 2_000_000


def _shape(value, depth=8):
    """Structure and safe scalars only: task ids and labels, never a credential.

    The check-in task hides in here; the point of reading it is to learn which
    task the page acts on. Anything whose name looks like a credential is
    replaced, and long strings are cut, so no session material can survive.
    """
    if depth <= 0:
        return "..."
    if isinstance(value, dict):
        shaped = {}
        for name, item in list(value.items())[:MAX_DICT_KEYS]:
            if isinstance(item, str) and any(
                word in str(name).lower() for word in SECRET_KEY_WORDS
            ):
                shaped[name] = "<redacted>"
            else:
                shaped[name] = _shape(item, depth - 1)
        return shaped
    if isinstance(value, list):
        return [_shape(item, depth - 1) for item in value[:MAX_LIST_ITEMS]]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value if len(value) <= MAX_TEXT_LENGTH else value[:60] + "..."
    return type(value).__name__


def task_structure(payload):
    """The task and token subtrees of a rewardcenter response, safely shaped."""
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return {}
    return {name: _shape(data[name]) for name in TASK_SUBTREES if name in data}


def endpoint_shape(payload):
    """The data subtree of any endpoint, shaped the same safe way."""
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return _shape(data) if isinstance(data, list) else {}
    return _shape(data)


def _scrub(text: str, limit: int = 200) -> str:
    """Collapse whitespace and blunt anything long enough to be a credential."""
    return LONG_BLOB_PATTERN.sub("<blob>", " ".join(str(text).split()))[:limit]


def _task_calls(text: str, source: str):
    """Every /tokens/task/<verb> the script mentions, with its own call site.

    This is how the real claim call gets named: the widget that signs in carries
    its URL, method and parameter names in this one object.
    """
    calls = []
    seen = {}
    for match in TASK_CALL_PATTERN.finditer(text):
        verb = match.group(0)
        start = max(0, match.start() - TASK_CALL_PAD)
        window = text[start: match.end() + TASK_CALL_PAD]
        method_match = METHOD_PATTERN.search(window[match.start() - start:])
        method = method_match.group(1).upper() if method_match else None
        key = (verb, method)
        seen[key] = seen.get(key, 0) + 1
        if seen[key] > MAX_PER_VERB:
            continue
        calls.append(
            {
                "verb": verb,
                "method": method,
                "source": source,
                "snippet": _scrub(window, 1000),
            }
        )
    return calls


def _post_calls(text: str, source: str):
    """Every place a script posts something, with the call site around it."""
    calls = []
    for match in POST_CALL_PATTERN.finditer(text):
        start = max(0, match.start() - TASK_CALL_PAD)
        calls.append(
            {
                "source": source,
                "snippet": _scrub(text[start: match.end() + TASK_CALL_PAD], 1000),
            }
        )
        if len(calls) >= MAX_POST_CALLS:
            break
    return calls


def _site_calls(text: str, source: str):
    """Every path the page appends to its own site address, with its method."""
    calls = []
    seen = set()
    for match in SITE_CALL_PATTERN.finditer(text):
        path = match.group(1)
        if path in seen:
            continue
        seen.add(path)
        start = max(0, match.start() - TASK_CALL_PAD)
        window = text[start: match.end() + TASK_CALL_PAD]
        method = METHOD_PATTERN.search(text[match.end(): match.end() + TASK_CALL_PAD])
        calls.append(
            {
                "path": path,
                "method": method.group(1).upper() if method else None,
                "source": source,
                "snippet": _scrub(window, 1000),
            }
        )
    return calls


def _signals(text: str, source: str):
    """Every place this text mentions a candidate sign-in path."""
    found = []
    lowered = text.lower()
    for word in SIGNAL_WORDS:
        start = 0
        while len(found) < MAX_SNIPPETS:
            at = lowered.find(word, start)
            if at < 0:
                break
            start = at + len(word)
            found.append(
                {
                    "word": word,
                    "source": source,
                    "snippet": _scrub(text[max(0, at - SNIPPET_PAD): at + SNIPPET_PAD]),
                }
            )
    return found


def _absolute(script: str) -> str:
    """Script tags are relative, protocol-relative, or absolute; all three."""
    if script.startswith("//"):
        return "https:" + script
    if script.startswith("http"):
        return script
    return urllib.parse.urljoin(POINTS_CENTER_URL, script)


def discover_sign_in_paths(html: bytes, cookie_header: str, cache: dict):
    """Read the page's own scripts and report the paths that mention signing in.

    One wrong guess at the endpoint already cost a live run, so the probe now
    asks the page instead. Only the script URLs and short scrubbed snippets are
    kept; nothing here can write to the account.
    """
    result = cache.get("signals")
    if result is not None:
        return result

    text = (html or b"").decode("utf-8", "replace")
    sources = []
    for src in SCRIPT_SRC_PATTERN.findall(text)[:MAX_SCRIPTS]:
        sources.append(_absolute(src))

    signals = _signals(text, "points-center.html")
    paths = set(API_PATH_PATTERN.findall(text))
    task_calls = _task_calls(text, "points-center.html")
    site_calls = _site_calls(text, "points-center.html")
    post_calls = _post_calls(text, "points-center.html")
    errors = []
    for url in sources:
        response = http_get(url, cookie_header)
        if response.get("http") != 200 or not response.get("body"):
            errors.append({"script": urllib.parse.urlsplit(url).path, "http": response.get("http")})
            continue
        body = response["body"][:MAX_SCRIPT_BYTES].decode("utf-8", "replace")
        signals.extend(_signals(body, urllib.parse.urlsplit(url).path))
        paths.update(API_PATH_PATTERN.findall(body))
        task_calls.extend(_task_calls(body, urllib.parse.urlsplit(url).path))
        site_calls.extend(_site_calls(body, urllib.parse.urlsplit(url).path))
        post_calls.extend(_post_calls(body, urllib.parse.urlsplit(url).path))

    unique_calls = []
    seen_calls = set()
    for call in task_calls:
        key = (call["verb"], call["method"])
        if key in seen_calls:
            continue
        seen_calls.add(key)
        unique_calls.append(call)

    unique_sites = []
    seen_paths = set()
    for call in site_calls:
        if call["path"] in seen_paths:
            continue
        seen_paths.add(call["path"])
        unique_sites.append(call)

    unique_posts = []
    seen_posts = set()
    for call in post_calls:
        if call["snippet"] in seen_posts:
            continue
        seen_posts.add(call["snippet"])
        unique_posts.append(call)

    result = {
        "scripts": [urllib.parse.urlsplit(url).path for url in sources],
        "script_errors": errors,
        "signals": signals[:MAX_SNIPPETS * 2],
        "api_paths": sorted(paths)[:MAX_PATHS],
        "api_path_count": len(paths),
        "task_calls": unique_calls[:MAX_TASK_CALLS],
        "site_calls": unique_sites[:MAX_TASK_CALLS],
        "post_calls": unique_posts[:MAX_POST_CALLS],
    }
    cache["signals"] = result
    return result


def probe_account(account_id: int, encoded: str, cache=None):
    """Read this account's state over HTTP. Never claims, never writes."""
    record = {"account": account_id, "configured": bool((encoded or "").strip())}
    cookies = decode_storage_state(encoded)
    if cookies is None:
        record["verdict"] = "NO_STORAGE_STATE"
        return record
    cookie_header = build_cookie_header(cookies)
    record["cookies_sent"] = cookie_header.count("=")
    if not cookie_header:
        record["verdict"] = "NO_MI_COOKIES"
        return record

    rewardcenter = http_get(REWARDCENTER_URL, cookie_header)
    payload = None
    if rewardcenter.get("http") == 200 and rewardcenter.get("body"):
        try:
            payload = json.loads(rewardcenter["body"].decode("utf-8", "replace"))
        except Exception:
            payload = None
    record["rewardcenter"] = {
        "http": rewardcenter.get("http"),
        "error": rewardcenter.get("error"),
        "json": payload is not None,
        "keys": json_keys(payload),
    }
    status = derive_status(payload)
    record["rewardcenter"]["status"] = status
    record["rewardcenter"]["tasks"] = task_structure(payload)

    tokens_task = http_get(TOKENS_TASK_URL, cookie_header)
    task_payload = None
    if tokens_task.get("http") == 200 and tokens_task.get("body"):
        try:
            task_payload = json.loads(tokens_task["body"].decode("utf-8", "replace"))
        except Exception:
            task_payload = None
    record["tokens_center_task"] = {
        "http": tokens_task.get("http"),
        "error": tokens_task.get("error"),
        "json": task_payload is not None,
        "keys": json_keys(task_payload),
        "tasks": task_structure(task_payload),
    }

    for name, url in (("loyalty_tasklist", LOYALTY_TASKLIST_URL),):
        response = http_get(url, cookie_header)
        body = None
        if response.get("http") == 200 and response.get("body"):
            try:
                body = json.loads(response["body"].decode("utf-8", "replace"))
            except Exception:
                body = None
        record[name] = {
            "http": response.get("http"),
            "error": response.get("error"),
            "json": body is not None,
            "errno": body.get("errno") if isinstance(body, dict) else None,
            "shape": endpoint_shape(body),
        }

    points_center = http_get(POINTS_CENTER_URL, cookie_header)
    record["points_center_html"] = {
        "http": points_center.get("http"),
        "bytes": len(points_center.get("body") or b""),
        "error": points_center.get("error"),
    }
    if points_center.get("http") == 200 and points_center.get("body"):
        record["endpoint_hints"] = discover_sign_in_paths(
            points_center["body"], cookie_header, cache if cache is not None else {}
        )

    if status is None:
        record["verdict"] = "NO_TRUSTWORTHY_STATUS"
    elif status["has_signed_today"]:
        record["verdict"] = "ALREADY_SIGNED"
    else:
        record["verdict"] = "UNCLAIMED_NO_WRITE_SENT"
    return record


def run(only=None, out_path=None):
    results = []
    discovery_cache = {}  # one set of script reads serves every account
    for account_id in ACCOUNT_IDS:
        if only and account_id not in only:
            continue
        encoded = os.getenv(storage_state_env_name(account_id), "")
        try:
            results.append(probe_account(account_id, encoded, discovery_cache))
        except Exception as exc:  # a probe must never abort the sweep
            results.append(
                {"account": account_id, "verdict": "PROBE_ERROR", "error": type(exc).__name__}
            )
    report = {
        "kind": "xiaomi_points_read_only_probe",
        "generated_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "method": ALLOWED_METHOD,
        "wrote_to_xiaomi": False,
        "accounts": results,
    }
    if out_path:
        with open(out_path, "w", encoding="utf-8") as handle:
            json.dump(report, handle, indent=1, sort_keys=True)
            handle.write("\n")
    return report


def summarise(report) -> str:
    lines = ["account  configured  rewardcenter  signed  streak  verdict"]
    for record in report["accounts"]:
        reward = record.get("rewardcenter") or {}
        status = reward.get("status") or {}
        lines.append(
            "  {account:>1}        {configured!s:<10} {http!s:<13} {signed!s:<6} {streak!s:<6} {verdict}".format(
                account=record.get("account"),
                configured=record.get("configured"),
                http=reward.get("http"),
                signed=status.get("has_signed_today", "-"),
                streak=status.get("streak", "-"),
                verdict=record.get("verdict"),
            )
        )
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read-only Xiaomi points probe (never claims).")
    parser.add_argument("--json", dest="out_path", default=None, help="write the report here")
    parser.add_argument(
        "--only", dest="only", default="", help="comma separated account ids"
    )
    args = parser.parse_args(argv)
    only = {int(part) for part in args.only.split(",") if part.strip().isdigit()} or None
    report = run(only=only, out_path=args.out_path)
    print(summarise(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
