"""Claim the Xiaomi daily check-in over plain HTTP - the write step.

It only acts where the read says today is unsigned, and it verifies itself by
reading again afterwards. Nothing else is attempted: one claim request, at most
one method fallback, then a re-read.

Safety rules enforced in code, not by convention:
  * it refuses to run without an explicit --confirm;
  * it refuses to run without --only, so a missing argument can never sweep all
    nine accounts;
  * it never sends a claim to an account whose read says already signed;
  * it reports errno/errmsg and the two status booleans, never a cookie, a
    token, or a response body.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

import claim_api

CLAIM_URL = "https://in-go.buy.mi.com/in/tokens/task/check_in"
REQUEST_TIMEOUT_SECONDS = 20
FALLBACK_STATUSES = {404, 405}  # method or path not what we guessed
MAX_ATTEMPTS_PER_ACCOUNT = 2


def request(url: str, cookie_header: str, method: str):
    """One request. Transport failures are reported, never raised."""
    request_object = urllib.request.Request(
        url,
        method=method,
        headers={
            "User-Agent": claim_api.CLIENT_USER_AGENT,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-IN,en;q=0.9",
            "Referer": claim_api.POINTS_CENTER_URL,
            "Cookie": cookie_header,
        },
    )
    try:
        with urllib.request.urlopen(request_object, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            return {"http": response.status, "body": response.read(), "error": None}
    except urllib.error.HTTPError as exc:
        return {"http": exc.code, "body": b"", "error": claim_api.sanitize(str(exc))}
    except Exception as exc:
        return {"http": None, "body": b"", "error": type(exc).__name__}


def read_points(payload):
    """Numeric fields Xiaomi reports for the wallet, by name, nothing else."""
    data = payload.get("data") if isinstance(payload, dict) else None
    numbers = {}
    if isinstance(data, dict):
        for name in ("latestScore", "scoresTotal"):
            value = data.get(name)
            if type(value) is int:
                numbers[name] = value
        user_info = data.get("userInfo")
        if isinstance(user_info, dict):
            for name, value in user_info.items():
                if type(value) is int:
                    numbers[f"userInfo.{name}"] = value
    return numbers


def read_state(cookie_header):
    """The same read the probe uses: is today signed, and what is the wallet."""
    response = claim_api.http_get(claim_api.REWARDCENTER_URL, cookie_header)
    payload = None
    if response.get("http") == 200 and response.get("body"):
        try:
            payload = json.loads(response["body"].decode("utf-8", "replace"))
        except Exception:
            payload = None
    return {
        "http": response.get("http"),
        "status": claim_api.derive_status(payload),
        "points": read_points(payload),
    }


def send_claim(cookie_header):
    """Try GET, then POST only if the path says the method was wrong."""
    attempts = []
    for method in ("GET", "POST")[:MAX_ATTEMPTS_PER_ACCOUNT]:
        response = request(CLAIM_URL, cookie_header, method)
        payload = None
        if response.get("body"):
            try:
                payload = json.loads(response["body"].decode("utf-8", "replace"))
            except Exception:
                payload = None
        attempts.append(
            {
                "method": method,
                "http": response.get("http"),
                "error": response.get("error"),
                "errno": payload.get("errno") if isinstance(payload, dict) else None,
                "errmsg": claim_api.sanitize(payload.get("errmsg") or "")
                if isinstance(payload, dict)
                else None,
            }
        )
        if response.get("http") not in FALLBACK_STATUSES:
            break
    return attempts


def claim_account(account_id, encoded, confirm):
    record = {"account": account_id, "configured": bool((encoded or "").strip())}
    cookies = claim_api.decode_storage_state(encoded)
    if cookies is None:
        record["verdict"] = "NO_STORAGE_STATE"
        return record
    cookie_header = claim_api.build_cookie_header(cookies)
    if not cookie_header:
        record["verdict"] = "NO_MI_COOKIES"
        return record

    before = read_state(cookie_header)
    record["before"] = before
    if before["status"] is None:
        record["verdict"] = "READ_FAILED"
        return record
    if before["status"]["has_signed_today"]:
        # The one rule that cannot bend: never claim twice in a day.
        record["verdict"] = "SKIPPED_ALREADY_SIGNED"
        return record
    if not confirm:
        record["verdict"] = "WOULD_CLAIM_NOT_CONFIRMED"
        return record

    record["attempts"] = send_claim(cookie_header)
    after = read_state(cookie_header)
    record["after"] = after
    if after["status"] is None:
        record["verdict"] = "CLAIM_SENT_READ_AFTER_FAILED"
        return record
    if after["status"]["has_signed_today"]:
        record["verdict"] = "CLAIMED_VERIFIED"
        record["points_delta"] = _delta(before["points"], after["points"])
        return record
    endpoints_tried = {attempt["http"] for attempt in record["attempts"]}
    if endpoints_tried and endpoints_tried <= FALLBACK_STATUSES:
        record["verdict"] = "CLAIM_ENDPOINT_UNKNOWN"
        return record
    record["verdict"] = "CLAIM_NOT_VERIFIED"
    return record


def _delta(before_points, after_points):
    for name in ("userInfo.points", "latestScore", "scoresTotal"):
        if name in before_points and name in after_points:
            return after_points[name] - before_points[name]
    return None


def run(only, confirm, out_path=None):
    records = []
    for account_id in sorted(only):
        encoded = os.getenv(claim_api.storage_state_env_name(account_id), "")
        try:
            records.append(claim_account(account_id, encoded, confirm))
        except Exception as exc:
            records.append(
                {"account": account_id, "verdict": "CLAIM_ERROR", "error": type(exc).__name__}
            )
    report = {
        "kind": "xiaomi_api_claim",
        "generated_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "confirmed": bool(confirm),
        "accounts": records,
    }
    if out_path:
        with open(out_path, "w", encoding="utf-8") as handle:
            json.dump(report, handle, indent=1, sort_keys=True)
            handle.write("\n")
    return report


def summarise(report) -> str:
    lines = ["account  before_signed  claim_http  after_signed  verdict"]
    for record in report["accounts"]:
        before = (record.get("before") or {}).get("status") or {}
        after = (record.get("after") or {}).get("status") or {}
        attempts = record.get("attempts") or [{}]
        lines.append(
            "  {account:>1}        {b!s:<13} {http!s:<11} {a!s:<12} {verdict}".format(
                account=record.get("account"),
                b=before.get("has_signed_today", "-"),
                http=attempts[0].get("http", "-"),
                a=after.get("has_signed_today", "-"),
                verdict=record.get("verdict"),
            )
        )
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Claim the Xiaomi daily check-in over HTTP.")
    parser.add_argument("--only", required=True, help="comma separated account ids (required)")
    parser.add_argument("--confirm", action="store_true", help="actually send the claim")
    parser.add_argument("--json", dest="out_path", default=None)
    args = parser.parse_args(argv)
    only = {int(part) for part in args.only.split(",") if part.strip().isdigit()}
    if not only:
        print("Refusing to run: --only needs at least one account id.", file=sys.stderr)
        return 2
    report = run(only, args.confirm, args.out_path)
    print(summarise(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
