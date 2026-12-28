"""Tests for the one-off book repair: right day, right credit, safe to re-run."""

import json
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "scripts"))

import mi_points_ledger
import repair_books_from_reports as repair


def _report(generated_utc, records):
    return {"kind": "xiaomi_api_claim", "generated_utc": generated_utc, "confirmed": True,
            "accounts": list(records)}


def _record(account, before_wallet, after_wallet, streak=2):
    """The real payload shape: latestScore frozen, userInfo.score moving."""
    def points(latest, wallet):
        return {"latestScore": latest, "scoresTotal": 0, "userInfo.score": wallet}

    return {
        "account": account,
        "configured": True,
        "before": {"http": 200, "points": points(before_wallet, before_wallet),
                   "status": {"has_signed_today": False, "streak": streak}},
        "attempts": [{"http": 200, "errno": 0}],
        "after": {"http": 200, "points": points(before_wallet, after_wallet),
                  "status": {"has_signed_today": True, "streak": streak + 1}},
        "verdict": "CLAIMED_VERIFIED",
    }


def _state():
    """A real ledger, built by the real factory, holding the two stale rows.

    The ledger is not a plain dict literal here on purpose: ensure_account_ledger
    builds the annual structure every other write depends on, and a hand-made
    ledger would be replaced by it (which is what a first attempt at this test
    got wrong).
    """
    account = {"label": "PANAK", "last_known_points": 950}
    mi_points_ledger.ensure_account_ledger(account, date(2026, 12, 28))
    account["mi_points_ledger"]["uncredited_checkins"] = [
        {"observed_on": "2026-12-28", "event_id": "daily-fire-no-credit:2026-12-28"},
        {"observed_on": "2026-12-27", "event_id": "daily-fire-no-credit:2026-12-27"},
    ]
    return {"version": 1, "accounts": {"1": account}}


class ReportDayTests(unittest.TestCase):
    def test_the_day_comes_from_the_report_not_from_the_clock(self):
        # 18:38 UTC on the 27th is 00:08 IST on the 28th: the India day the claim counts for.
        moment = repair.report_moment(_report("2026-12-27T18:38:26+00:00", []))
        self.assertEqual(moment.date(), date(2026, 12, 28))
        self.assertEqual(moment.utcoffset().total_seconds(), 19800)

    def test_a_report_without_a_timestamp_is_refused(self):
        with self.assertRaises(ValueError):
            repair.report_moment({"accounts": []})
        with self.assertRaises(ValueError):
            repair.report_moment({"generated_utc": "2026-12-27T18:38:26"})


class RepairTests(unittest.TestCase):
    def test_the_credit_is_booked_and_the_stale_row_goes(self):
        state = _state()
        report = _report("2026-12-27T18:38:26+00:00", [_record(1, 950, 960)])
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "brief.json"
            path.write_text(json.dumps(report), encoding="utf-8")
            repair.repair(state, [(path, report)], write=False)

        ledger = state["accounts"]["1"]["mi_points_ledger"]
        self.assertEqual([e["points"] for e in ledger["events"]], [10])
        self.assertEqual([e["credited_on"] for e in ledger["events"]], ["2026-12-28"])
        self.assertEqual(
            [row["observed_on"] for row in ledger["uncredited_checkins"]],
            ["2026-12-27"],
            "only the repaired day may lose its row",
        )
        self.assertEqual(state["accounts"]["1"]["last_known_points"], 960)

    def test_the_repair_writes_the_state_the_way_the_manager_writes_it(self):
        """Otherwise eighteen entries arrive as a 39,000-line reorder."""
        state = {"b": 1, "a": {"z": 2, "y": 3}}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "brief.json"
            repair.save_like_the_manager(path, state)
            written = path.read_text(encoding="utf-8")
        self.assertEqual(written, json.dumps(state, indent=2, ensure_ascii=False) + "\n")
        self.assertTrue(written.startswith('{\n  "b"'), "two-space indent, insertion order kept")
        self.assertIn('"z": 2', written)

    def test_running_the_repair_twice_changes_nothing(self):
        state = _state()
        report = _report("2026-12-27T18:38:26+00:00", [_record(1, 950, 960)])
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "brief.json"
            path.write_text(json.dumps(report), encoding="utf-8")
            repair.repair(state, [(path, report)], write=False)
            first = json.dumps(state, sort_keys=True)
            repair.repair(state, [(path, report)], write=False)

        self.assertEqual(json.dumps(state, sort_keys=True), first)
        self.assertEqual(len(state["accounts"]["1"]["mi_points_ledger"]["events"]), 1)


if __name__ == "__main__":
    unittest.main()
