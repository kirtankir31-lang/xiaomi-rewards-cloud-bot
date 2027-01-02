"""Points that appear between two verified claims must still be filed.

Written for 2 January 2027. KIRTAN's seventh-day bonus posted in two parts: the
00:07 run filed the 110 it could see, and the remaining 50 arrived before the
next claim. Every balance check in the system compares before and after a single
run, so no window ever saw those 50; they drifted into the undated bucket where
their expiry date can never be known.
"""

from __future__ import annotations

import unittest
from datetime import date

import mi_points_ledger as ledger

DAILY = "DAILY_CLAIM_VERIFIED_POINTS_INCREASED"
SOURCE = "verified_daily_fire_claim_window_balance_delta_and_live_streak"


def account() -> dict:
    return {}


def file_claim(acct: dict, *, day: str, before: int, after: int, expected: int) -> dict:
    return ledger.record_verified_daily_fire_credit(
        acct,
        credited_on=day,
        before_points=before,
        after_points=after,
        result_name=DAILY,
        expected_credit_points=expected,
        observed_at=f"{day}T00:08:00+05:30",
    )


def kirtan_on_2_january() -> dict:
    """The live sequence: 1,300 → 1,410 on 1 Jan, then 1,460 → 1,470 on 2 Jan."""
    acct = account()
    assert file_claim(acct, day="2027-01-01", before=1300, after=1410, expected=110)["recorded"]
    assert file_claim(acct, day="2027-01-02", before=1460, after=1470, expected=10)["recorded"]
    return acct


class UnfiledCreditGapTests(unittest.TestCase):
    def test_the_fifty_points_that_posted_late_are_found(self):
        gaps = ledger.unfiled_credit_gaps(kirtan_on_2_january())
        self.assertEqual(gaps, [{"observed_on": "2027-01-02", "gap": 50, "balance_after_observation": 1460}])

    def test_contiguous_claims_leave_nothing_to_file(self):
        acct = account()
        file_claim(acct, day="2027-01-01", before=1300, after=1310, expected=10)
        file_claim(acct, day="2027-01-02", before=1310, after=1320, expected=10)
        self.assertEqual(ledger.unfiled_credit_gaps(acct), [])

    def test_a_drop_is_not_a_late_credit(self):
        # A fall is a redemption or an expiry, and each has its own recorder.
        acct = account()
        file_claim(acct, day="2027-01-01", before=1300, after=1310, expected=10)
        file_claim(acct, day="2027-01-02", before=1210, after=1220, expected=10)
        self.assertEqual(ledger.unfiled_credit_gaps(acct), [])

    def test_an_existing_adjustment_covers_the_gap_once(self):
        acct = kirtan_on_2_january()
        ledger.record_unattributed_balance_change(
            acct,
            observed_on="2027-01-02",
            delta_points=50,
            reason="already filed",
            balance_after_observation=1460,
        )
        self.assertEqual(ledger.unfiled_credit_gaps(acct), [])

    def test_a_single_claim_has_no_seam(self):
        acct = account()
        file_claim(acct, day="2027-01-01", before=1300, after=1410, expected=110)
        self.assertEqual(ledger.unfiled_credit_gaps(acct), [])

    def test_an_account_without_a_ledger_is_left_alone(self):
        self.assertEqual(ledger.unfiled_credit_gaps({}), [])
        self.assertEqual(
            ledger.record_unfiled_credit_gap({})["reason"], "NO_UNFILED_CREDIT"
        )

    def test_gaps_come_back_newest_first(self):
        acct = account()
        file_claim(acct, day="2027-01-01", before=1300, after=1310, expected=10)
        file_claim(acct, day="2027-01-02", before=1320, after=1330, expected=10)  # +10 seam
        file_claim(acct, day="2027-01-03", before=1390, after=1400, expected=10)  # +60 seam
        gaps = ledger.unfiled_credit_gaps(acct)
        self.assertEqual([g["observed_on"] for g in gaps], ["2027-01-03", "2027-01-02"])


class RecordUnfiledCreditGapTests(unittest.TestCase):
    def test_the_newest_gap_is_filed_as_an_unattributed_movement(self):
        acct = kirtan_on_2_january()
        result = ledger.record_unfiled_credit_gap(acct)
        self.assertTrue(result["recorded"])
        self.assertEqual(result["gap"], 50)
        adjustment = acct[ledger.LEDGER_KEY]["balance_adjustments"][-1]
        self.assertEqual(adjustment["observed_on"], "2027-01-02")
        self.assertEqual(adjustment["delta_points"], 50)
        self.assertEqual(adjustment["attribution"], "unknown")
        self.assertIn("verified Daily Fire claims", adjustment["reason"])

    def test_filing_the_gap_arms_a_reconciliation_and_stops_the_drift(self):
        acct = kirtan_on_2_january()
        ledger.record_unfiled_credit_gap(acct)
        pending = acct[ledger.LEDGER_KEY]["pending_balance_reconciliation"]
        self.assertIsInstance(pending, dict)
        self.assertEqual(pending["status"], "pending")
        self.assertEqual(ledger.unfiled_credit_gaps(acct), [])

    def test_one_gap_per_run_so_a_backlog_cannot_flood(self):
        acct = kirtan_on_2_january()
        self.assertTrue(ledger.record_unfiled_credit_gap(acct)["recorded"])
        self.assertFalse(ledger.record_unfiled_credit_gap(acct)["recorded"])
        self.assertEqual(len(acct[ledger.LEDGER_KEY]["balance_adjustments"]), 1)

    def test_the_next_older_gap_is_offered_on_a_later_run(self):
        acct = account()
        file_claim(acct, day="2027-01-01", before=1300, after=1310, expected=10)
        file_claim(acct, day="2027-01-02", before=1320, after=1330, expected=10)  # +10
        file_claim(acct, day="2027-01-03", before=1390, after=1400, expected=10)  # +60
        first = ledger.record_unfiled_credit_gap(acct)
        second = ledger.record_unfiled_credit_gap(acct)
        self.assertEqual((first["observed_on"], first["gap"]), ("2027-01-03", 60))
        self.assertEqual((second["observed_on"], second["gap"]), ("2027-01-02", 10))
        self.assertFalse(ledger.record_unfiled_credit_gap(acct)["recorded"])

    def test_the_filed_day_is_the_day_the_points_were_first_seen(self):
        acct = kirtan_on_2_january()
        result = ledger.record_unfiled_credit_gap(acct)
        self.assertEqual(date.fromisoformat(result["observed_on"]), date(2027, 1, 2))


if __name__ == "__main__":
    unittest.main()
