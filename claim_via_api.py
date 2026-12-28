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
import claim_state_recorder
import paced_claim_plan

# Named by the page itself (PointsCenter.chunk.js), not guessed. A GET to
# /loyalty/signtoday is what signs in - proven live on 2026-12-27: accounts 2
# and 4 read unsigned at 05:38:49, the path was called, and at 05:44:07 both
# read signed with +10 points. An account that is already signed gets errno
# 190000 from the same call, so a second call in a day cannot double-claim.
SIGNTODAY_URL = "https://in-go.buy.mi.com/in/loyalty/signtoday?from=pc"
COMPLETE_URL = "https://in-go.buy.mi.com/in/tokens/task/complete"
TASKLIST_URL = "https://in-go.buy.mi.com/in/loyalty/tasklist?from=pc"
DAILY_TASK_TYPE = 2  # "Daily check-ins" in the list the page renders
REQUEST_TIMEOUT_SECONDS = 20
FALLBACK_STATUSES = {404, 405}  # method or path not what we guessed
MAX_ATTEMPTS_PER_ACCOUNT = 2
# A 200 that carries a non-zero errno is Xiaomi saying "no" to the request, not
# to the account. The first live run stopped there because only 404/405 counted
# as "wrong method"; this makes that answer count too, once.
REJECTION_ERRNO_EXCLUDED = (0, None)
ALREADY_SIGNED_ERRNO = 190000  # the same call, when the day is already claimed


def request(url: str, cookie_header: str, method: str, body: bytes = None):
    """One request. Transport failures are reported, never raised."""
    headers = {
        "User-Agent": claim_api.CLIENT_USER_AGENT,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-IN,en;q=0.9",
        "Referer": claim_api.POINTS_CENTER_URL,
        "Cookie": cookie_header,
    }
    if body is not None:
        headers["Content-Type"] = "application/json"
    request_object = urllib.request.Request(
        url,
        method=method,
        data=body,
        headers=headers,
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


def find_daily_task_id(cookie_header):
    """The id of the daily check-in row, straight from the page's own list."""
    response = claim_api.http_get(TASKLIST_URL, cookie_header)
    if response.get("http") != 200 or not response.get("body"):
        return None
    try:
        payload = json.loads(response["body"].decode("utf-8", "replace"))
    except Exception:
        return None
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return None
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = str(row.get("name") or "").lower()
        if row.get("type") == DAILY_TASK_TYPE or name.startswith("daily check"):
            task_id = row.get("id")
            if type(task_id) is int and task_id > 0:
                return task_id
    return None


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


def attempt_claim(cookie_header, method, url, body=None):
    """One claim request, reported as small scalars only."""
    response = request(url, cookie_header, method, body)
    payload = None
    if response.get("body"):
        try:
            payload = json.loads(response["body"].decode("utf-8", "replace"))
        except Exception:
            payload = None
    return {
        "method": method,
        "path": urllib.parse.urlsplit(url).path,
        "http": response.get("http"),
        "error": response.get("error"),
        "errno": payload.get("errno") if isinstance(payload, dict) else None,
        "errmsg": claim_api.sanitize(payload.get("errmsg") or "")
        if isinstance(payload, dict)
        else None,
    }


def wants_other_method(attempt):
    """True when this answer means "wrong request", never "wrong account"."""
    if attempt.get("http") in FALLBACK_STATUSES:
        return True
    return attempt.get("http") == 200 and attempt.get("errno") not in REJECTION_ERRNO_EXCLUDED


def send_claim(cookie_header):
    """Sign in, then fall back to the task call only if that was refused."""
    attempts = [attempt_claim(cookie_header, "GET", SIGNTODAY_URL)]
    if MAX_ATTEMPTS_PER_ACCOUNT > 1 and wants_other_method(attempts[0]):
        task_id = find_daily_task_id(cookie_header)
        url = COMPLETE_URL if task_id is None else f"{COMPLETE_URL}?task_id={task_id}"
        attempts.append(attempt_claim(cookie_header, "GET", url))
    return attempts


def claim_account(account_id, encoded, confirm, account_state=None, today=None):
    """Read, check the week's plan, claim, then read again.

    The plan check is the same rule the browser child applies, so a week that
    asks for six claims gets six and a planned pause is not silently spent.
    """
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
    if account_state is not None:
        claim_today, pace_reason, cadence = paced_claim_plan.adaptive_daily_claim_decision(
            account_state, today or datetime.now(claim_state_recorder.IST).date()
        )
        record["pace"] = {
            "claims_per_week": cadence,
            "reason": pace_reason,
            "claim_today": bool(claim_today),
        }
        if not claim_today:
            # Nothing is sent: the week's plan says today is not a claim day.
            record["verdict"] = "SKIPPED_PACE_PAUSE"
            return record
    if not confirm:
        record["verdict"] = "WOULD_CLAIM_NOT_CONFIRMED"
        return record

    record["attempts"] = send_claim(cookie_header)
    if any(
        attempt.get("errno") == ALREADY_SIGNED_ERRNO for attempt in record["attempts"]
    ):
        # The day was already claimed between our read and our call.
        record["verdict"] = "SKIPPED_ALREADY_SIGNED"
        return record
    after = read_state(cookie_header)
    record["after"] = after
    if after["status"] is None:
        record["verdict"] = "CLAIM_SENT_READ_AFTER_FAILED"
        return record
    if after["status"]["has_signed_today"]:
        record["verdict"] = "CLAIMED_VERIFIED"
        record["points_delta"] = _delta(before["points"], after["points"])
        return record
    endpoints_tried = {attempt.get("http") for attempt in record["attempts"]}
    if endpoints_tried and endpoints_tried <= FALLBACK_STATUSES:
        record["verdict"] = "CLAIM_ENDPOINT_UNKNOWN"
        return record
    answered_no = all(
        attempt.get("http") == 200 and attempt.get("errno") not in REJECTION_ERRNO_EXCLUDED
        for attempt in record["attempts"]
    )
    if answered_no:
        record["verdict"] = "CLAIM_PATH_REJECTED"
        return record
    record["verdict"] = "CLAIM_NOT_VERIFIED"
    return record


def _delta(before_points, after_points):
    return claim_state_recorder.points_delta(before_points, after_points)


def account_enabled(account_id) -> bool:
    """The same per-account switch the browser run honours, spelled the same way."""
    value = os.getenv(f"ENABLE_DAILY_CLAIM_ACCOUNT{account_id}", "true")
    return str(value).strip().lower() != "false"


def run(only, confirm, out_path=None, state_path=None, now_ist=None):
    records = []
    moment = now_ist or datetime.now(claim_state_recorder.IST)
    today = moment.date()
    accounts_state = {}
    if state_path:
        try:
            accounts_state = claim_state_recorder.load_state(state_path).get("accounts") or {}
        except (OSError, ValueError):
            accounts_state = {}
    for account_id in sorted(only):
        if not account_enabled(account_id):
            records.append({"account": account_id, "verdict": "SKIPPED_DISABLED"})
            continue
        encoded = os.getenv(claim_api.storage_state_env_name(account_id), "")
        try:
            account_state = accounts_state.get(str(account_id))
            records.append(
                claim_account(
                    account_id,
                    encoded,
                    confirm,
                    account_state=account_state if isinstance(account_state, dict) else None,
                    today=today,
                )
            )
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
    if state_path:
        # The books are only touched by a run that was allowed to claim; a dry
        # run has nothing to record and must not edit the manager state.
        if confirm:
            report["state_update"] = claim_state_recorder.record_state_file(
                state_path, report, now_ist
            )
        else:
            report["state_update"] = {"saved": False, "reason": "not_confirmed"}
    if out_path:
        with open(out_path, "w", encoding="utf-8") as handle:
            json.dump(report, handle, indent=1, sort_keys=True)
            handle.write("\n")
    return report


def summarise(report) -> str:
    lines = ["account  before_signed  claim_http  after_signed  verdict (pace)"]
    for record in report["accounts"]:
        before = (record.get("before") or {}).get("status") or {}
        after = (record.get("after") or {}).get("status") or {}
        attempts = record.get("attempts") or [{}]
        lines.append(
            "  {account:>1}        {b!s:<13} {http!s:<11} {a!s:<12} {verdict}{pace}".format(
                account=record.get("account"),
                b=before.get("has_signed_today", "-"),
                http=attempts[0].get("http", "-"),
                a=after.get("has_signed_today", "-"),
                verdict=record.get("verdict"),
                pace=(
                    f" [{record['pace']['reason']}]"
                    if isinstance(record.get("pace"), dict)
                    else ""
                ),
            )
        )
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Claim the Xiaomi daily check-in over HTTP.")
    parser.add_argument("--only", required=True, help="comma separated account ids (required)")
    parser.add_argument("--confirm", action="store_true", help="actually send the claim")
    parser.add_argument("--json", dest="out_path", default=None)
    parser.add_argument(
        "--record-state",
        dest="state_path",
        default=None,
        help="write what was proven into this manager state file (needs --confirm)",
    )
    args = parser.parse_args(argv)
    only = {int(part) for part in args.only.split(",") if part.strip().isdigit()}
    if not only:
        print("Refusing to run: --only needs at least one account id.", file=sys.stderr)
        return 2
    report = run(only, args.confirm, args.out_path, args.state_path)
    print(summarise(report))
    update = report.get("state_update")
    if isinstance(update, dict):
        print(
            "state: accounts={wrote} saved={saved}{error}".format(
                wrote=update.get("written", 0),
                saved=update.get("saved", False),
                error=f" error={update['error']}" if update.get("error") else "",
            )
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
