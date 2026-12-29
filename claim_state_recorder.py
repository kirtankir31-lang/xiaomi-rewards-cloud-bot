"""Keep the same books the browser keeps, from what the HTTP claim observed.

The browser run is the bookkeeper today. It writes four things into
``data/multi_account_state.json``:

* the wallet snapshot (``balance_history``, ``last_known_points``,
  ``points_updated_utc``) — ``multi_account_manager.observe_balance_change``;
* the dated Daily Fire credit in the annual ledger —
  ``mi_points_ledger.record_verified_daily_fire_credit``;
* the streak memory entry for the day —
  ``streak_memory.record_verified_daily_claim``;
* the ``xiaomi_*`` status mirrors and ``xiaomi_signed_dates`` list, which the
  pace review counts claim days from.

The HTTP claim reads exactly the same Xiaomi fields — wallet, ``hasSignedToday``
and ``signContinuousDay`` — so it can keep exactly the same books. This module
performs only those writes. It makes no network calls, adds no new file and
invents no new format, and every guard inside the functions it calls still
applies: a duplicate day is refused, a credit whose wallet delta does not match
the expected award is flagged for reconciliation rather than counted, and a
check-in that moved no points is recorded as an observation, never as points.

Anything the browser does *around* those writes (Telegram milestones, refill
countdowns) is deliberately left alone: the browser still runs, and step 3 of
the migration compares its state against this one before anything is retired.
"""

from __future__ import annotations

import json
import os
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import fixed_rotation
import mi_points_ledger
import streak_memory

try:  # Python 3.9+ in CI; the fallback keeps local runs honest.
    IST = ZoneInfo("Asia/Kolkata")
except ZoneInfoNotFoundError:  # pragma: no cover - tzdata missing
    IST = timezone.utc

TARGET_POINTS = fixed_rotation.TARGET_POINTS
BALANCE_HISTORY_DAYS = 35  # multi_account_manager.py:PACE_HISTORY_DAYS
SIGNED_DATE_LIMIT = 400  # multi_account_manager.py keeps the last 400 signed dates
# The wallet is ``userInfo.score``. ``latestScore`` sits in the same payload and
# never moves when a check-in pays out - on 2026-12-29 it read 950 before and
# after a claim that took the account to 960 - so reading it first books a paid
# claim as "no net credit" and pulls the stored balance backwards.
POINT_KEYS = ("userInfo.score", "userInfo.points", "latestScore", "scoresTotal")
VERIFIED_RESULTS = mi_points_ledger.VERIFIED_CLAIM_RESULTS
SEVENTH_DAY_BONUS_SOURCE = "daily_fire_seventh_day_claim"


def wallet_points(points: Any) -> int | None:
    """The wallet balance from the numbers Xiaomi reports, in the same order as before."""
    if not isinstance(points, dict):
        return None
    for name in POINT_KEYS:
        value = points.get(name)
        if type(value) is int and value >= 0:
            return value
    return None


def points_delta(before_points: Any, after_points: Any) -> int | None:
    """Difference on the first field both reads carry, or None when they share none."""
    if not isinstance(before_points, dict) or not isinstance(after_points, dict):
        return None
    for name in POINT_KEYS:
        if name in before_points and name in after_points:
            before = before_points[name]
            after = after_points[name]
            if type(before) is int and type(after) is int:
                return after - before
            return None
    return None


def expected_credit_points(status: Any) -> int | None:
    """Today's known award from the pre-claim status, exactly as claim.py decides it.

    ``claim.py:884`` returns 110 for a streak of six (the seventh day) and 10
    otherwise, and refuses to guess when the day already reads as signed.
    """
    if not isinstance(status, dict):
        return None
    has_signed_today = status.get("has_signed_today")
    streak = status.get("streak")
    if type(has_signed_today) is not bool or type(streak) is not int:
        return None
    if has_signed_today or not 0 <= streak <= 7:
        return None
    return 110 if streak == 6 else 10


def observe_wallet(
    account_state: dict[str, Any], points: Any, observed_at: str
) -> int | None:
    """Record the wallet where the browser records it, and return the value written.

    Deliberately a plain copy of the wallet half of
    ``multi_account_manager.observe_balance_change`` (balance history trimmed to
    one row per India day, the last-known balance, the observation timestamp and
    the expiry inventory refresh). Importing that module would drag Pillow into
    the claim tool for the sake of twelve lines; a test compares both versions on
    the same state so the copy cannot quietly drift.
    """
    balance = wallet_points(points)
    if balance is None:
        return None
    observed_date = streak_memory.parse_ist_date(observed_at).isoformat()
    history = account_state.get("balance_history")
    if not isinstance(history, list):
        history = []
    history[:] = [
        item
        for item in history
        if not isinstance(item, dict) or item.get("date") != observed_date
    ]
    history.append({"date": observed_date, "points": balance})
    history.sort(key=lambda item: str(item.get("date", "")))
    account_state["balance_history"] = history[-BALANCE_HISTORY_DAYS:]
    account_state["last_known_points"] = balance
    account_state["points_updated_utc"] = _utc_stamp(observed_at)
    mi_points_ledger.refresh_estimated_point_lot_inventory(
        account_state, as_of=observed_date
    )
    return balance


def _utc_stamp(observed_at: str) -> str:
    """The same shape the browser writes: UTC, whole seconds, trailing Z."""
    moment = datetime.fromisoformat(str(observed_at).strip())
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=IST)
    return (
        moment.astimezone(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def observe_signed_status(
    account_state: dict[str, Any], status: Any, observed_at: str
) -> bool:
    """Mirror the live ``hasSignedToday``/streak answer, as the browser does.

    Returns True when today was added to ``xiaomi_signed_dates``.
    """
    if not isinstance(status, dict):
        return False
    has_signed_today = status.get("has_signed_today")
    streak = status.get("streak")
    if type(has_signed_today) is not bool or type(streak) is not int:
        return False
    if not 0 <= streak <= 7:
        return False
    observed_date = streak_memory.parse_ist_date(observed_at)
    account_state["xiaomi_has_signed_today"] = has_signed_today
    account_state["xiaomi_streak_days"] = streak
    account_state["xiaomi_streak_observed_at"] = observed_at
    account_state["xiaomi_streak_source"] = "rewardcenter_api"
    account_state["xiaomi_streak_observed_date"] = observed_date.isoformat()
    if not has_signed_today:
        return False
    signed_dates = account_state.get("xiaomi_signed_dates")
    if not isinstance(signed_dates, list):
        signed_dates = []
    signed_set = {
        str(value)[:10]
        for value in signed_dates
        if _readable_date(str(value)[:10]) is not None
    }
    signed_set.add(observed_date.isoformat())
    account_state["xiaomi_signed_dates"] = sorted(signed_set)[-SIGNED_DATE_LIMIT:]
    return True


def _readable_date(value: str) -> date | None:
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def record_claim_evidence(
    account_state: dict[str, Any],
    *,
    credited_on: date,
    before_points: int,
    after_points: int,
    expected_points: int | None,
    claimed_at: str,
) -> dict[str, Any]:
    """Record one claimed day: a credit, an uncredited observation, or a flag.

    Mirrors ``multi_account_manager.py`` lines 2790-2845. The ledger itself
    refuses a duplicate day and refuses a delta that does not equal the expected
    award, so this function cannot inflate the annual total.
    """
    delta = after_points - before_points
    result_name = "DAILY_CLAIM_VERIFIED_POINTS_INCREASED"
    if delta == 0:
        mi_points_ledger.record_uncredited_daily_fire_observation(
            account_state,
            credited_on=credited_on,
            before_points=before_points,
            after_points=after_points,
            expected_credit_points=expected_points,
        )
        account_state["last_daily_fire_credit_status"] = "NO_NET_CREDIT_OBSERVED"
        return {"outcome": "no_net_credit_observed", "delta": 0}
    if expected_points is None or delta != expected_points:
        mi_points_ledger.mark_year_reconciliation_required(
            account_state,
            observed_on=credited_on,
            reason=(
                "HTTP claim was verified but the wallet delta did not match the "
                "expected Daily Fire award"
            ),
        )
        return {"outcome": "needs_reconciliation", "delta": delta}
    recorded = mi_points_ledger.record_verified_daily_fire_credit(
        account_state,
        credited_on=credited_on,
        before_points=before_points,
        after_points=after_points,
        result_name=result_name,
        expected_credit_points=expected_points,
        credited_at=claimed_at,
        observed_at=claimed_at,
    )
    if recorded.get("recorded"):
        outcome = "credited"
    else:
        outcome = str(recorded.get("reason") or "not_recorded")
    return {"outcome": outcome, "delta": delta, "points": expected_points}


def record_streak_day(
    account_state: dict[str, Any], *, claimed_at: str, source: str
) -> None:
    """Record the verified check-in in streak memory, idempotently by day."""
    streak_memory.record_verified_daily_claim(
        account_state, claimed_at=claimed_at, source=source
    )


def record_seventh_day_bonus(
    account_state: dict[str, Any],
    *,
    credited_at: str,
    credited_points: int,
    expected_points: int | None,
) -> str | None:
    """Anchor a verified seventh-day bonus, or stay quiet if evidence is short."""
    if credited_points != 110 or expected_points != 110:
        return None
    try:
        streak_memory.record_verified_weekly_bonus(
            account_state,
            credited_at=credited_at,
            bonus_points=100,
            credited_points=credited_points,
            expected_credit_points=expected_points,
            source=SEVENTH_DAY_BONUS_SOURCE,
        )
    except ValueError:
        # Never abort the run over a bonus anchor the browser can re-derive.
        return "weekly_bonus_not_recorded"
    return "weekly_bonus_recorded"


def apply_report(
    state: dict[str, Any], report: dict[str, Any], now_ist: datetime | None = None
) -> dict[str, Any]:
    """Write everything one claim report proves, and nothing it does not."""
    moment = now_ist or datetime.now(IST)
    observed_at = moment.isoformat(timespec="seconds")
    today = moment.date()
    accounts_root = state.setdefault("accounts", {})
    if not isinstance(accounts_root, dict):
        raise ValueError("state 'accounts' must be a mapping")

    written = 0
    per_account: list[dict[str, Any]] = []
    for record in report.get("accounts") or []:
        if not isinstance(record, dict):
            continue
        verdict = str(record.get("verdict") or "")
        if verdict not in {"CLAIMED_VERIFIED", "SKIPPED_ALREADY_SIGNED"}:
            continue
        try:
            account_id = int(record.get("account"))
        except (TypeError, ValueError):
            continue
        account_state = accounts_root.setdefault(
            str(account_id), {"label": fixed_rotation.account_display_name(account_id)}
        )
        if not isinstance(account_state, dict):
            account_state = {"label": fixed_rotation.account_display_name(account_id)}
            accounts_root[str(account_id)] = account_state

        before = record.get("before") or {}
        after = record.get("after") or {}
        status = after.get("status") or before.get("status")
        actions: list[str] = []

        balance = observe_wallet(
            account_state, after.get("points") or before.get("points"), observed_at
        )
        if balance is not None:
            actions.append("wallet")
        if observe_signed_status(account_state, status, observed_at):
            actions.append("signed_date")

        if verdict == "CLAIMED_VERIFIED":
            before_points = wallet_points(before.get("points"))
            after_points = wallet_points(after.get("points"))
            expected = expected_credit_points(before.get("status"))
            if before_points is None or after_points is None:
                mi_points_ledger.mark_year_reconciliation_required(
                    account_state,
                    observed_on=today,
                    reason=(
                        "HTTP claim was verified but its wallet delta was unavailable"
                    ),
                )
                actions.append("needs_reconciliation")
            else:
                evidence = record_claim_evidence(
                    account_state,
                    credited_on=today,
                    before_points=before_points,
                    after_points=after_points,
                    expected_points=expected,
                    claimed_at=observed_at,
                )
                actions.append(str(evidence["outcome"]))
                bonus = record_seventh_day_bonus(
                    account_state,
                    credited_at=observed_at,
                    credited_points=int(evidence.get("delta") or 0),
                    expected_points=expected,
                )
                if bonus:
                    actions.append(bonus)
                record_streak_day(
                    account_state, claimed_at=observed_at, source="http_sign_today"
                )
                actions.append("streak_day")

        if actions:
            written += 1
        per_account.append({"account": account_id, "verdict": verdict, "wrote": actions})

    return {"accounts": per_account, "written": written}


def load_state(path: str | os.PathLike[str]) -> dict[str, Any]:
    """Read the manager state file exactly as it is on disk."""
    with open(path, "r", encoding="utf-8") as handle:
        state = json.load(handle)
    if not isinstance(state, dict):
        raise ValueError("state file must contain a JSON object")
    return state


#: The manager writes with two-space indent, no key sorting, UTF-8 kept verbatim.
#: This writer must match it byte for byte, or every claim run reformats the whole
#: file, buries the real change in a diff, and loses key order on the way back.
STATE_INDENT = 2


def serialise_state(state: dict[str, Any]) -> str:
    """Render the state exactly as the manager's writer does."""
    return json.dumps(state, indent=STATE_INDENT, ensure_ascii=False) + "\n"


def save_state(path: str | os.PathLike[str], state: dict[str, Any]) -> None:
    """Replace the state file atomically, in the manager's own format."""
    target = Path(path)
    temporary = target.with_name(target.name + ".claim-http.tmp")
    temporary.write_text(serialise_state(state), encoding="utf-8")
    os.replace(temporary, target)


def record_state_file(
    state_path: str | os.PathLike[str],
    report: dict[str, Any],
    now_ist: datetime | None = None,
) -> dict[str, Any]:
    """Apply one report to the state file, writing only when something changed."""
    try:
        state = load_state(state_path)
    except FileNotFoundError:
        return {"error": "state_file_missing", "written": 0}
    summary = apply_report(state, report, now_ist)
    if summary["written"] == 0:
        summary["saved"] = False
        return summary
    save_state(state_path, state)
    summary["saved"] = True
    return summary
