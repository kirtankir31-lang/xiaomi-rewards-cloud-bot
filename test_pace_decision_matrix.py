"""Generated coverage for the claim decision - thousands of cases, not one each.

A hand-written test pins one example. These pin *properties* that must hold for
every input the bot can be handed: any cadence, any balance, any streak, any
observation age, any planned-date set, any history. Every case is generated, so
coverage grows with the matrix instead of with the typing.

Two sizes:

* the default run is the working matrix (tens of thousands of cases, well under
  a second) and is what CI runs on every push;
* ``PACE_MATRIX_DEEP=1`` widens every dimension to roughly three quarters of a
  million cases, for a deliberate sweep before a change that touches the rule.

Nothing here touches the network, the clock or the state file.
"""

from __future__ import annotations

import base64
import itertools
import json
import os
import unittest
from datetime import date, timedelta
from unittest import mock

import claim_api
import claim_via_api
import paced_claim_plan as plan

TODAY = date(2026, 12, 28)
PERIOD_START = TODAY - timedelta(days=6)
PERIOD = [PERIOD_START + timedelta(days=offset) for offset in range(7)]

DEEP = os.getenv("PACE_MATRIX_DEEP") == "1"

CADENCES = (1, 2, 3, 4, 5, 6, 7)
BALANCES = (0, 1, 999, 4999, 5000, 5001, 9999) if DEEP else (0, 4999, 5000, 9999)
STREAKS = tuple(range(8)) if DEEP else (0, 1, 5, 6, 7)
AGES = (None, 0, 1, 2, 3, 30) if DEEP else (None, 0, 1, 3)
SIGNED = (True, False)
RECONCILIATION = (False, True)
PLANS = (
    ((), (0,), (0, 3, 6), (0, 1, 2, 3, 4, 5), tuple(range(7)))
    if DEEP
    else ((), (0, 1, 2, 3, 4, 5), tuple(range(7)))
)
CONFLICT = (False, True)
SIGNED_DAYS = (0, 3, 6, 7) if DEEP else (0,)
SOURCES = ("rewardcenter_api", None) if DEEP else ("rewardcenter_api",)

# Every reason the decision can return, so an unknown string cannot slip out.
KNOWN_REASONS = {
    "STREAK_RECONCILIATION_NEEDS_REVIEW_HOLD",
    "XIAOMI_ALREADY_SIGNED_TODAY",
    "PROTECT_SEVENTH_DAY_BONUS",
    "STREAK_HISTORY_CONFLICT_HOLD",
    "MAINTAIN_DAILY_FIRE_STREAK_AT_OR_ABOVE_TARGET",
    "WEEKLY_PACE_CADENCE_SATISFIED",
    "BREAK_STREAK_BEFORE_UNPLANNED_SEVENTH_DAY_BONUS",
    "SIXTH_DAY_CLAIM_COMMIT_TO_SEVENTH_DAY",
    "WEEKLY_PACE_DAILY_CLAIM",
    "FOLLOW_WEEKLY_PACE_CADENCE",
    "PLANNED_SLOW_PACE_PAUSE",
    "WAIT_FOR_WEEKLY_PACE_CADENCE",
}

# Reasons that legitimately claim on a day the week did not plan: bonus
# protection, or a week that is behind its own cadence and catching up.
OFF_PLAN_ALLOWED = {
    "PROTECT_SEVENTH_DAY_BONUS",
    "SIXTH_DAY_CLAIM_COMMIT_TO_SEVENTH_DAY",
    "WEEKLY_PACE_DAILY_CLAIM",
    "MAINTAIN_DAILY_FIRE_STREAK_AT_OR_ABOVE_TARGET",
    "FOLLOW_WEEKLY_PACE_CADENCE",
}

GUARD_REASONS = {"XIAOMI_ALREADY_SIGNED_TODAY", "STREAK_HISTORY_CONFLICT_HOLD"}


def build_account(
    *,
    cadence,
    balance,
    streak,
    observed_offset,
    signed,
    reconciliation,
    planned_offsets,
    conflict,
    signed_days=0,
    source="rewardcenter_api",
):
    """One account state, exactly the shape the manager writes."""
    observed = (
        None
        if observed_offset is None
        else (TODAY - timedelta(days=observed_offset)).isoformat()
    )
    account = {
        "label": "MATRIX",
        "last_known_points": balance,
        "weekly_pace": {
            "target_claims_per_week": cadence,
            "period_start_date": PERIOD_START.isoformat(),
            "planned_claim_dates": [PERIOD[o].isoformat() for o in planned_offsets],
            "latest_balance": balance,
        },
        "xiaomi_signed_dates": [PERIOD[o].isoformat() for o in range(min(signed_days, 7))],
        "streak_memory": {"daily_records": {}},
    }
    if observed is not None:
        account["xiaomi_streak_observed_at"] = observed
        account["xiaomi_streak_days"] = streak
        account["xiaomi_has_signed_today"] = signed
        if source:
            account["xiaomi_streak_source"] = source
    if reconciliation:
        account["streak_reconciliation_status"] = "NEEDS_REVIEW"
    if conflict:
        account["streak_memory"]["conflict_active"] = True
    return account


def matrix_dimensions():
    return (
        CADENCES,
        BALANCES,
        STREAKS,
        AGES,
        SIGNED,
        RECONCILIATION,
        PLANS,
        CONFLICT,
        SIGNED_DAYS,
        SOURCES,
    )


def matrix_cases():
    """The cartesian product the decision must survive."""
    return itertools.product(*matrix_dimensions())


def matrix_size():
    total = 1
    for dimension in matrix_dimensions():
        total *= len(dimension)
    return total


class PaceDecisionMatrixTests(unittest.TestCase):
    def test_every_generated_case_keeps_the_contract(self):
        """Shape, reason vocabulary, cadence bounds and determinism, every case."""
        checked = 0
        for case in matrix_cases():
            (
                cadence,
                balance,
                streak,
                age,
                signed,
                reconciliation,
                planned,
                conflict,
                signed_days,
                source,
            ) = case
            with self.subTest(case=case):
                checked += 1
                account = build_account(
                    cadence=cadence,
                    balance=balance,
                    streak=streak,
                    observed_offset=age,
                    signed=signed,
                    reconciliation=reconciliation,
                    planned_offsets=planned,
                    conflict=conflict,
                    signed_days=signed_days,
                    source=source,
                )
                allow, reason, claims_per_week = plan.adaptive_daily_claim_decision(
                    account, TODAY
                )
                self.assertIsInstance(allow, bool)
                self.assertIn(reason, KNOWN_REASONS, reason)
                self.assertTrue(
                    claims_per_week is None or 1 <= claims_per_week <= 7,
                    f"cadence out of bounds: {claims_per_week}",
                )
                # A guard reason never reports a cadence, because there is no day.
                if reason in GUARD_REASONS or reason.startswith(
                    "STREAK_RECONCILIATION"
                ):
                    self.assertFalse(allow)
                    self.assertIsNone(claims_per_week)
                # Pure: the same state must always decide the same thing.
                self.assertEqual(
                    plan.adaptive_daily_claim_decision(account, TODAY),
                    (allow, reason, claims_per_week),
                )
                # And the decision must never depend on the key order of the state.
                reordered = dict(reversed(list(account.items())))
                self.assertEqual(
                    plan.adaptive_daily_claim_decision(reordered, TODAY),
                    (allow, reason, claims_per_week),
                )
        self.assertEqual(checked, matrix_size())

    def test_a_review_hold_outranks_every_other_rule(self):
        """NEEDS_REVIEW must stop the claim whatever else the state says."""
        checked = 0
        for cadence, balance, signed, planned in itertools.product(
            (1, 4, 7), (0, 5000, 9999), (True, False), ((), (0, 1, 2, 3, 4, 5, 6))
        ):
            with self.subTest(cadence=cadence, balance=balance, signed=signed):
                checked += 1
                account = build_account(
                    cadence=cadence,
                    balance=balance,
                    streak=6,
                    observed_offset=0,
                    signed=signed,
                    reconciliation=True,
                    planned_offsets=planned,
                    conflict=False,
                )
                allow, reason, cadence_out = plan.adaptive_daily_claim_decision(
                    account, TODAY
                )
                self.assertFalse(allow)
                self.assertEqual(reason, "STREAK_RECONCILIATION_NEEDS_REVIEW_HOLD")
                self.assertIsNone(cadence_out)
        self.assertEqual(checked, 36)

    def test_an_account_that_signed_today_is_never_claimed(self):
        """The duplicate guard, across cadences, balances, streaks and plans."""
        checked = 0
        for cadence, balance, streak, planned in itertools.product(
            (1, 2, 3, 4, 5, 6, 7),
            (0, 800, 5000),
            (0, 1, 5, 6),
            ((), (0, 1, 2, 3, 4, 5, 6)),
        ):
            with self.subTest(cadence=cadence, balance=balance, streak=streak):
                checked += 1
                account = build_account(
                    cadence=cadence,
                    balance=balance,
                    streak=streak,
                    observed_offset=0,
                    signed=True,
                    reconciliation=False,
                    planned_offsets=planned,
                    conflict=False,
                )
                allow, reason, _ = plan.adaptive_daily_claim_decision(account, TODAY)
                self.assertFalse(allow)
                self.assertEqual(reason, "XIAOMI_ALREADY_SIGNED_TODAY")
        self.assertEqual(checked, 7 * 3 * 4 * 2)

    def test_cadence_seven_always_has_room_to_claim(self):
        """A seven-a-week week never pauses: only a guard can stop it."""
        checked = 0
        for balance, streak, age, signed in itertools.product(
            (0, 1, 2500, 5000, 5001, 9999),
            (0, 1, 2, 5, 6, 7),
            (None, 0, 1, 4),
            (True, False),
        ):
            with self.subTest(balance=balance, streak=streak, age=age, signed=signed):
                checked += 1
                account = build_account(
                    cadence=7,
                    balance=balance,
                    streak=streak,
                    observed_offset=age,
                    signed=signed,
                    reconciliation=False,
                    planned_offsets=tuple(range(7)),
                    conflict=False,
                )
                allow, reason, claims_per_week = plan.adaptive_daily_claim_decision(
                    account, TODAY
                )
                if reason in GUARD_REASONS:
                    self.assertFalse(allow, reason)
                    self.assertIsNone(claims_per_week)
                else:
                    self.assertEqual(claims_per_week, 7)
                    self.assertTrue(allow, f"a 7/week week paused for {reason}")
        self.assertEqual(checked, 6 * 6 * 4 * 2)

    def test_a_lower_cadence_never_allows_more_than_a_higher_one(self):
        """Monotonicity: if six claims allow today, so must seven."""
        checked = 0
        for balance, streak, age, signed, planned in itertools.product(
            (0, 3000, 5000),
            (0, 5, 6),
            (None, 0, 1),
            (True, False),
            ((), (0, 1, 2, 3, 4, 5), tuple(range(7))),
        ):
            with self.subTest(streak=streak, signed=signed, planned=len(planned)):
                checked += 1
                results = {}
                for cadence in range(1, 8):
                    account = build_account(
                        cadence=cadence,
                        balance=balance,
                        streak=streak,
                        observed_offset=age,
                        signed=signed,
                        reconciliation=False,
                        planned_offsets=planned,
                        conflict=False,
                    )
                    results[cadence] = plan.adaptive_daily_claim_decision(
                        account, TODAY
                    )[0]
                for lower, higher in zip(range(1, 7), range(2, 8)):
                    if results[lower]:
                        self.assertTrue(
                            results[higher],
                            f"cadence {lower} allowed but {higher} refused",
                        )
        self.assertEqual(checked, 3 * 3 * 3 * 2 * 3)

    def test_a_claim_outside_the_plan_is_always_explained(self):
        """Off-plan claims are only bonus protection or a week catching up."""
        checked = 0
        for cadence, streak, signed, planned in itertools.product(
            (2, 3, 4, 5, 6), (0, 1, 4, 5, 6), (True, False), ((), (0, 1, 2))
        ):
            with self.subTest(cadence=cadence, streak=streak, signed=signed):
                checked += 1
                account = build_account(
                    cadence=cadence,
                    balance=900,
                    streak=streak,
                    observed_offset=0,
                    signed=signed,
                    reconciliation=False,
                    planned_offsets=planned,
                    conflict=False,
                )
                allow, reason, _ = plan.adaptive_daily_claim_decision(account, TODAY)
                today_planned = (
                    TODAY.isoformat() in account["weekly_pace"]["planned_claim_dates"]
                )
                if allow and not today_planned:
                    self.assertIn(reason, OFF_PLAN_ALLOWED)
                    if reason in {
                        "PROTECT_SEVENTH_DAY_BONUS",
                        "SIXTH_DAY_CLAIM_COMMIT_TO_SEVENTH_DAY",
                    }:
                        # Bonus protection only fires as a streak is about to pay.
                        self.assertIn(streak, (5, 6))
        self.assertEqual(checked, 5 * 5 * 2 * 2)

    def test_a_full_week_never_spends_more_days_than_the_week_allows(self):
        """Simulate seven days at each cadence and count the claims actually allowed."""
        for cadence in range(1, 8):
            with self.subTest(cadence=cadence):
                account = build_account(
                    cadence=cadence,
                    balance=900,
                    streak=0,
                    observed_offset=None,
                    signed=False,
                    reconciliation=False,
                    planned_offsets=tuple(range(7)),
                    conflict=False,
                )
                claims = 0
                for offset in range(7):
                    day = PERIOD_START + timedelta(days=offset)
                    allow, _reason, _ = plan.adaptive_daily_claim_decision(account, day)
                    if not allow:
                        continue
                    claims += 1
                    account["xiaomi_signed_dates"] = [
                        d
                        for d in account.get("xiaomi_signed_dates", [])
                        if d < day.isoformat()
                    ] + [day.isoformat()]
                    account["xiaomi_streak_observed_at"] = day.isoformat()
                    account["xiaomi_streak_days"] = min(
                        7, account.get("xiaomi_streak_days", 0) + 1
                    )
                    account["xiaomi_has_signed_today"] = True
                self.assertGreaterEqual(
                    claims, cadence, f"cadence {cadence} under-claimed"
                )
                self.assertLessEqual(
                    claims, 7, f"cadence {cadence} claimed more days than exist"
                )


class PaceGateNetworkTests(unittest.TestCase):
    """The gate itself: every plan shape, at most one request, never on a pause."""

    def _account(self, cadence, planned_offsets, balance=900):
        # Yesterday: streak 1, unsigned today. Nothing forces a seventh day.
        return build_account(
            cadence=cadence,
            balance=balance,
            streak=1,
            observed_offset=1,
            signed=False,
            reconciliation=False,
            planned_offsets=planned_offsets,
            conflict=False,
        )

    def test_the_gate_sends_exactly_when_the_decision_allows(self):
        unsigned_state = json.dumps(
            {
                "errno": 0,
                "data": {
                    "latestScore": 800,
                    "userInfo": {"score": 800},
                    "userSign": {"hasSignedToday": False, "signContinuousDay": 1},
                },
            }
        ).encode()
        encoded = base64.b64encode(
            json.dumps(
                {
                    "cookies": [
                        {
                            "name": "cUserId",
                            "value": "c-value",
                            "domain": ".mi.com",
                            "path": "/",
                        }
                    ]
                }
            ).encode("utf-8")
        ).decode("ascii")
        checked = 0
        for cadence, planned, balance in itertools.product(
            (2, 3, 4, 5, 6, 7),
            ((), (0, 1, 2), (0, 1, 2, 3, 4, 5), tuple(range(7))),
            (0, 900, 5000),
        ):
            with self.subTest(cadence=cadence, planned=len(planned), balance=balance):
                checked += 1
                account = self._account(cadence, planned, balance=balance)
                expected = plan.adaptive_daily_claim_decision(account, TODAY)[0]
                with mock.patch.object(
                    claim_api,
                    "http_get",
                    lambda url, cookie: {
                        "http": 200,
                        "body": unsigned_state,
                        "error": None,
                    },
                ):
                    with mock.patch.object(claim_via_api, "request") as request_call:
                        record = claim_via_api.claim_account(
                            2,
                            encoded,
                            confirm=True,
                            account_state=account,
                            today=TODAY,
                        )
                self.assertEqual(request_call.called, expected, record.get("verdict"))
                if not expected:
                    self.assertEqual(record["verdict"], "SKIPPED_PACE_PAUSE")
                else:
                    self.assertEqual(request_call.call_count, 1)
        self.assertEqual(checked, 6 * 4 * 3)


if __name__ == "__main__":
    unittest.main()
