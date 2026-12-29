"""Daily Δ tests: both history lists are read, the verified balance wins.

The old code picked one list and stopped, so on 30 Dec every account printed "—"
while ``balance_history`` held the true figure. These tests pin the merge rule
from both directions and across every shape the two lists can be in.
"""

from __future__ import annotations

import datetime as dt
import itertools
import re
import unittest
from typing import Any

import multi_account_manager as manager

TODAY = dt.date(2026, 12, 30)
YESTERDAY = TODAY - dt.timedelta(days=1)


def _entries(offsets_points: list[tuple[int, int]]) -> list[dict[str, Any]]:
    return [
        {"date": (TODAY - dt.timedelta(days=offset)).isoformat(), "points": points}
        for offset, points in offsets_points
    ]


#: Every shape either history list can be in, as (label, value).
SOURCE_SHAPES: dict[str, Any] = {
    "missing": "MISSING",
    "empty": [],
    "not-a-list": "oops",
    "stale": _entries([(3, 940), (2, 950)]),
    "today-only": _entries([(0, 970)]),
    "full": _entries([(1, 960), (0, 970)]),
    "yesterday-only": _entries([(1, 960)]),
}


def _day_map(value: Any) -> dict[dt.date, int]:
    """Independent reading of one list: date -> points, last entry wins."""
    if not isinstance(value, list):
        return {}
    out: dict[dt.date, int] = {}
    for item in value:
        if not isinstance(item, dict):
            continue
        try:
            day = dt.date.fromisoformat(str(item["date"]))
            points = int(item["points"])
        except (KeyError, TypeError, ValueError):
            continue
        if points >= 0:
            out[day] = points
    return out


def _expected(points_history: Any, balance_history: Any) -> tuple[int | None, int | None, int | None]:
    """The documented rule, written independently of the implementation."""
    merged = _day_map(points_history)
    merged.update(_day_map(balance_history))  # verified balance wins a tie
    current = merged.get(TODAY)
    if current is None:
        return None, None, None
    previous = merged.get(YESTERDAY)
    if previous is None:
        return None, current, None
    return previous, current, current - previous


class SnapshotMatrixTests(unittest.TestCase):
    """Every combination of the two lists, generated rather than hand-typed."""

    def test_matrix_of_both_sources(self):
        cases = 0
        for points_key, balance_key in itertools.product(SOURCE_SHAPES, repeat=2):
            with self.subTest(points=points_key, balance=balance_key):
                state = {
                    "points_history": SOURCE_SHAPES[points_key],
                    "balance_history": SOURCE_SHAPES[balance_key],
                }
                self.assertEqual(
                    manager.daily_points_snapshot(state, TODAY),
                    _expected(SOURCE_SHAPES[points_key], SOURCE_SHAPES[balance_key]),
                    f"points={points_key} balance={balance_key}",
                )
                cases += 1
        self.assertEqual(cases, len(SOURCE_SHAPES) ** 2)

    def test_matrix_never_returns_a_delta_without_a_current_balance(self):
        cases = 0
        for points_key, balance_key in itertools.product(SOURCE_SHAPES, repeat=2):
            state = {
                "points_history": SOURCE_SHAPES[points_key],
                "balance_history": SOURCE_SHAPES[balance_key],
            }
            previous, current, change = manager.daily_points_snapshot(state, TODAY)
            if current is None:
                self.assertIsNone(previous)
                self.assertIsNone(change)
            if change is not None:
                self.assertIsNotNone(previous)
                self.assertEqual(change, current - previous)
            cases += 1
        self.assertEqual(cases, len(SOURCE_SHAPES) ** 2)

    def test_matrix_is_order_independent(self):
        """Which key happens to be inserted first must not change the answer."""
        cases = 0
        for points_key, balance_key in itertools.product(SOURCE_SHAPES, repeat=2):
            forward = {
                "points_history": SOURCE_SHAPES[points_key],
                "balance_history": SOURCE_SHAPES[balance_key],
            }
            reverse = {
                "balance_history": SOURCE_SHAPES[balance_key],
                "points_history": SOURCE_SHAPES[points_key],
            }
            self.assertEqual(
                manager.daily_points_snapshot(forward, TODAY),
                manager.daily_points_snapshot(reverse, TODAY),
            )
            cases += 1
        self.assertEqual(cases, len(SOURCE_SHAPES) ** 2)


class SnapshotRuleTests(unittest.TestCase):
    def test_the_live_30_december_shape_now_reports_ten_points(self):
        """points_history stopped a day early; balance_history knows today."""
        state = {
            "points_history": _entries([(3, 840), (4, 830), (5, 820)]),
            "balance_history": _entries([(2, 950), (1, 960), (0, 970)]),
        }
        self.assertEqual(manager.daily_points_snapshot(state, TODAY), (960, 970, 10))

    def test_points_history_alone_still_works(self):
        state = {"points_history": _entries([(1, 960), (0, 970)]), "balance_history": []}
        self.assertEqual(manager.daily_points_snapshot(state, TODAY), (960, 970, 10))

    def test_balance_history_wins_when_the_two_disagree(self):
        state = {
            "points_history": _entries([(1, 900), (0, 905)]),
            "balance_history": _entries([(1, 960), (0, 970)]),
        }
        self.assertEqual(manager.daily_points_snapshot(state, TODAY), (960, 970, 10))

    def test_a_negative_change_is_reported_as_negative(self):
        state = {"balance_history": _entries([(1, 990), (0, 970)])}
        self.assertEqual(manager.daily_points_snapshot(state, TODAY), (990, 970, -20))

    def test_a_flat_day_reports_zero_rather_than_unavailable(self):
        state = {"balance_history": _entries([(1, 970), (0, 970)])}
        self.assertEqual(manager.daily_points_snapshot(state, TODAY), (970, 970, 0))

    def test_yesterday_missing_reports_today_and_no_change(self):
        state = {"balance_history": _entries([(0, 970)])}
        self.assertEqual(manager.daily_points_snapshot(state, TODAY), (None, 970, None))

    def test_today_missing_reports_nothing(self):
        """A stale reading must never be passed off as today's."""
        state = {"balance_history": _entries([(1, 960), (2, 950)])}
        self.assertEqual(manager.daily_points_snapshot(state, TODAY), (None, None, None))

    def test_duplicate_entries_on_one_day_take_the_last_reading(self):
        state = {
            "balance_history": _entries([(0, 900), (1, 960), (0, 970)]),
        }
        self.assertEqual(manager.daily_points_snapshot(state, TODAY), (960, 970, 10))

    def test_a_later_string_value_is_still_accepted(self):
        state = {"balance_history": [{"date": YESTERDAY.isoformat(), "points": "960"},
                                     {"date": TODAY.isoformat(), "points": "970"}]}
        self.assertEqual(manager.daily_points_snapshot(state, TODAY), (960, 970, 10))

    def test_junk_entries_are_skipped_not_fatal(self):
        state = {
            "balance_history": [
                "nonsense",
                {"date": None, "points": 5},
                {"date": TODAY.isoformat()},
                {"points": 970},
                {"date": TODAY.isoformat(), "points": -1},
                {"date": YESTERDAY.isoformat(), "points": 960},
                {"date": TODAY.isoformat(), "points": 970},
            ]
        }
        self.assertEqual(manager.daily_points_snapshot(state, TODAY), (960, 970, 10))

    def test_missing_lists_report_nothing(self):
        self.assertEqual(manager.daily_points_snapshot({}, TODAY), (None, None, None))

    def test_an_empty_state_does_not_raise(self):
        self.assertEqual(
            manager.daily_points_snapshot({"points_history": None, "balance_history": None}, TODAY),
            (None, None, None),
        )


def _fleet_state(
    *, yesterday_from_balance: bool = True, points_history: Any = None
) -> dict[str, Any]:
    """Nine accounts, each with its own balance and a verified +10 today."""
    accounts: dict[str, Any] = {}
    for account_id, balance in BALANCES.items():
        accounts[str(account_id)] = {
            "label": manager.account_display_name(account_id),
            "session_health": "healthy",
            "last_known_points": balance,
            # points_history is deliberately stale: it knows 960 for everyone and
            # never sees today, which is exactly the live 30 Dec shape.
            "points_history": _entries([(4, 960)]) if points_history is None else points_history,
            "balance_history": (
                _entries([(1, balance - 10), (0, balance)]) if yesterday_from_balance else []
            ),
        }
    return {"accounts": accounts}


def _results() -> list[dict[str, Any]]:
    return [
        {
            "account_id": account_id,
            "configured": True,
            "enabled": True,
            "result": "DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
            "exit_code": 0,
        }
        for account_id in manager.ROTATION_ACCOUNT_IDS
    ]


BALANCES = {1: 970, 2: 1290, 3: 700, 4: 900, 5: 690, 6: 540, 7: 560, 8: 560, 9: 560}
DELTAS = {1: 10, 2: 10, 3: 10, 4: 10, 5: 10, 6: 10, 7: 10, 8: 10, 9: 10}


class SummaryDeltaTests(unittest.TestCase):
    """The Telegram text must carry the same numbers the ledger already holds."""

    def _message(self, state: dict[str, Any]) -> str:
        return manager.format_manager_telegram_summary(
            _results(), state, {}, TODAY, "claim", 5000, {}, 0
        )

    def test_fleet_balance_change_is_the_sum_of_the_accounts(self):
        state = _fleet_state()
        message = self._message(state)
        self.assertRegex(message, r"Balance change\s*│\s*\+90 \(9/9\)")

    def test_every_account_row_shows_its_own_delta(self):
        state = _fleet_state()
        message = self._message(state)
        for account_id, balance in BALANCES.items():
            name = manager.account_display_name(account_id).upper()
            pattern = (
                rf"{re.escape(name)} A{account_id}\s*│\s*{balance:,}\s*│"
                rf"\s*[\d.]+%\s*│\s*[\d,]+\s*│\s*\+{DELTAS[account_id]}"
            )
            self.assertRegex(message, pattern, f"row for {name} lost its Δ")

    def test_the_report_card_reads_the_same_deltas(self):
        import report_card

        state = _fleet_state()
        data = report_card.card_data_from_report(self._message(state))
        per_account = {account["slot"]: account["today"] for account in data["accounts"]}
        self.assertEqual(set(per_account), {f"A{i}" for i in manager.ROTATION_ACCOUNT_IDS})
        self.assertTrue(all(value == 10 for value in per_account.values()), per_account)
        self.assertEqual(data["headline"]["value"], "6,770")

    def test_a_missing_history_still_reports_honestly(self):
        state = _fleet_state(yesterday_from_balance=False)
        message = self._message(state)
        self.assertRegex(message, r"Balance change\s*│\s*— \(0/9\)")
        self.assertIn("— = daily Δ unavailable, not 0.", message)


if __name__ == "__main__":
    unittest.main()
