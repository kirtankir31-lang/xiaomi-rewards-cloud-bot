import json
import tempfile
import unittest
from datetime import date
from pathlib import Path

import mi_points_ledger as ledger
from scripts.reconcile_mi_points_ledger import reconcile_state_file
from scripts.reconcile_mi_points_ledger_fleet import reconcile_fleet_state_file

def reconcile_for_test(account, year, credited, through, source):
    account.setdefault("last_known_points", 0)
    balance = int(account["last_known_points"])
    lots = (
        [{"credited_on": "2026-06-01", "remaining_points": balance}]
        if balance else []
    )
    ledger.reconcile_calendar_year(
        account,
        year=year,
        credited_points_before_tracking=credited,
        reconciled_through=through,
        source=source,
        current_balance_points=balance,
        verified_point_lots=lots,
    )


class MiPointsLedgerTests(unittest.TestCase):
    def test_new_ledger_is_fail_closed_until_baseline_and_lots_are_reconciled(self):
        account = {"last_known_points": 420}
        state = ledger.ensure_account_ledger(account, date(2026, 12, 6))
        self.assertFalse(state["calendar_years"]["2026"]["baseline_verified"])
        self.assertFalse(state["point_lots_reconciled"])
        self.assertEqual(
            ledger.annual_claim_budget(account, today=date(2026, 12, 6))["status"],
            "ANNUAL_BASELINE_UNVERIFIED",
        )

    def test_verified_daily_fire_credit_creates_idempotent_lot_with_estimated_expiry(self):
        account = {}
        result = ledger.record_verified_daily_fire_credit(
            account,
            credited_on="2026-12-06",
            before_points=100,
            after_points=110,
            result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
            expected_credit_points=10,
        )
        self.assertTrue(result["recorded"])
        event = result["event"]
        self.assertEqual(event["points"], 10)
        self.assertEqual(event["estimated_expires_on"], "2027-12-31")
        self.assertTrue(event["expiry_date_is_estimate"])

        duplicate = ledger.record_verified_daily_fire_credit(
            account,
            credited_on="2026-12-06",
            before_points=100,
            after_points=110,
            result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
            expected_credit_points=10,
        )
        self.assertFalse(duplicate["recorded"])
        self.assertEqual(len(account["mi_points_ledger"]["events"]), 1)

    def test_confirmed_checkin_with_zero_wallet_delta_is_recorded_without_inventing_credit(self):
        account = {"last_known_points": 5000}
        result = ledger.record_uncredited_daily_fire_observation(
            account,
            credited_on="2027-01-08",
            before_points=5000,
            after_points=5000,
            expected_credit_points=10,
        )
        self.assertTrue(result["recorded"])
        self.assertEqual(result["event"]["status"], "CHECK_IN_CONFIRMED_NO_NET_CREDIT")
        self.assertEqual(account["mi_points_ledger"]["events"], [])
        self.assertEqual(
            account["mi_points_ledger"]["uncredited_checkins"][0]["observed_balance_delta"],
            0,
        )
        # No phantom credit is added to the annual ledger.
        budget = ledger.annual_claim_budget(account, today="2027-01-08")
        self.assertEqual(budget["status"], "ANNUAL_BASELINE_UNVERIFIED")

    def test_seventh_day_credit_delta_is_recorded_as_110(self):
        account = {}
        result = ledger.record_verified_daily_fire_credit(
            account,
            credited_on="2027-01-07",
            before_points=800,
            after_points=910,
            result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
            expected_credit_points=110,
        )
        self.assertTrue(result["recorded"])
        self.assertEqual(result["event"]["points"], 110)

    def test_conflicting_duplicate_daily_credit_requires_reconciliation(self):
        account = {}
        ledger.record_verified_daily_fire_credit(
            account,
            credited_on="2027-01-07",
            before_points=800,
            after_points=810,
            result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
            expected_credit_points=10,
        )
        result = ledger.record_verified_daily_fire_credit(
            account,
            credited_on="2027-01-07",
            before_points=800,
            after_points=910,
            result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
            expected_credit_points=10,
        )
        self.assertEqual(result["reason"], "duplicate_or_conflicting_event")
        state = account["mi_points_ledger"]["calendar_years"]["2027"]
        self.assertTrue(state["reconciliation_required"])

    def test_invalid_or_unverified_claim_credit_is_not_counted_as_a_lot(self):
        account = {}
        result = ledger.record_verified_daily_fire_credit(
            account,
            credited_on="2027-01-07",
            before_points=800,
            after_points=820,
            result_name="CLICK_NOT_VERIFIED",
            expected_credit_points=10,
        )
        self.assertFalse(result["recorded"])
        self.assertEqual(account["mi_points_ledger"]["events"], [])
        self.assertTrue(
            account["mi_points_ledger"]["calendar_years"]["2027"]["reconciliation_required"]
        )

    def test_manual_year_baseline_and_point_lot_reconciliation_allow_budget(self):
        account = {}
        reconcile_for_test(account, 2027, 4890, "2027-01-01", "Xiaomi account transaction history checked by account holder")
        budget = ledger.annual_claim_budget(account, today="2027-01-02")
        self.assertTrue(budget["allowed"])
        self.assertEqual(budget["remaining_annual_headroom"], 110)

    def test_110_point_safety_headroom_blocks_when_only_100_remain(self):
        account = {}
        reconcile_for_test(account, 2027, 4900, "2027-01-01", "Owner verified annual credit history")
        budget = ledger.annual_claim_budget(account, today="2027-01-02")
        self.assertFalse(budget["allowed"])
        self.assertEqual(budget["status"], "ANNUAL_CAP_HEADROOM_INSUFFICIENT")
        self.assertEqual(budget["remaining_annual_headroom"], 100)

    def test_post_reconciliation_verified_claims_consume_calendar_year_cap(self):
        account = {}
        reconcile_for_test(account, 2027, 4800, "2027-01-01", "Owner verified annual credit history")
        ledger.record_verified_daily_fire_credit(
            account,
            credited_on="2027-01-02",
            before_points=0,
            after_points=110,
            result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
            expected_credit_points=110,
        )
        # The manager's normal processing order updates the saved wallet
        # balance after recording the verified credit event.
        account["last_known_points"] = 110
        budget = ledger.annual_claim_budget(account, today="2027-01-03")
        self.assertFalse(budget["allowed"])
        self.assertEqual(budget["tracked_credited_points"], 110)
        self.assertEqual(budget["total_accounted_for"], 4910)
        self.assertEqual(budget["remaining_annual_headroom"], 90)

    def test_unattributed_positive_balance_increase_closes_annual_cap_budget(self):
        account = {}
        reconcile_for_test(account, 2027, 1000, "2027-01-01", "Owner verified annual credit history")
        ledger.record_unattributed_balance_change(
            account,
            observed_on="2027-01-02",
            delta_points=50,
            reason="Balance rose outside a verified bot claim window",
        )
        budget = ledger.annual_claim_budget(account, today="2027-01-03")
        self.assertFalse(budget["allowed"])
        self.assertEqual(budget["status"], "ANNUAL_CREDIT_RECONCILIATION_REQUIRED")

    def test_unknown_claim_credit_delta_closes_annual_budget(self):
        account = {}
        reconcile_for_test(account, 2027, 1000, "2027-01-01", "Owner verified annual credit history")
        ledger.mark_year_reconciliation_required(
            account,
            observed_on="2027-01-02",
            reason="Successful daily claim had no measurable balance delta",
        )
        budget = ledger.annual_claim_budget(account, today="2027-01-03")
        self.assertFalse(budget["allowed"])
        self.assertEqual(budget["status"], "ANNUAL_CREDIT_RECONCILIATION_REQUIRED")

    def test_expired_point_lot_closes_claim_budget_until_reconciled(self):
        account = {"last_known_points": 1000}
        ledger.ensure_account_ledger(account, date(2026, 3, 30))
        ledger.reconcile_calendar_year(
            account,
            year=2026,
            credited_points_before_tracking=1000,
            reconciled_through="2026-01-01",
            source="Owner verified Xiaomi credit history",
            current_balance_points=1000,
            verified_point_lots=[
                {"credited_on": "2025-03-05", "remaining_points": 1000}
            ],
        )
        before_expiry = ledger.annual_claim_budget(
            account, today="2026-03-30"
        )
        self.assertTrue(before_expiry["allowed"])
        on_expiry = ledger.annual_claim_budget(account, today="2026-03-31")
        self.assertFalse(on_expiry["allowed"])
        self.assertEqual(
            on_expiry["status"], "POINT_LOT_EXPIRY_RECONCILIATION_REQUIRED"
        )
        self.assertEqual(on_expiry["expired_lot_points"], 1000)

    def test_point_lot_sum_must_match_saved_wallet_balance(self):
        account = {"last_known_points": 1000}
        ledger.ensure_account_ledger(account, date(2026, 3, 1))
        with self.assertRaisesRegex(ValueError, "must add up exactly"):
            ledger.reconcile_calendar_year(
                account,
                year=2026,
                credited_points_before_tracking=1000,
                reconciled_through="2026-01-01",
                source="Owner verified Xiaomi credit history",
                current_balance_points=1000,
                verified_point_lots=[
                    {"credited_on": "2025-03-05", "remaining_points": 900}
                ],
            )

    def test_owner_reconciliation_accepts_exact_xiaomi_expiry_date(self):
        account = {"last_known_points": 1000}
        ledger.ensure_account_ledger(account, date(2026, 1, 1))
        ledger.reconcile_calendar_year(
            account,
            year=2026,
            credited_points_before_tracking=1000,
            reconciled_through="2026-01-01",
            source="Xiaomi Wallet displays exact lot expiry",
            current_balance_points=1000,
            verified_point_lots=[
                {
                    "credited_on": "2025-03-05",
                    "expires_on": "2026-03-31",
                    "remaining_points": 1000,
                }
            ],
        )
        lot = account["mi_points_ledger"]["verified_point_lots"][0]
        self.assertEqual(lot["estimated_expires_on"], "2026-03-31")
        self.assertFalse(lot["expiry_date_is_estimate"])

    def test_negative_balance_adjustment_requires_point_lot_reconciliation(self):
        account = {}
        reconcile_for_test(account, 2027, 1000, "2027-01-01", "Owner verified annual credit history")
        ledger.record_unattributed_balance_change(
            account,
            observed_on="2027-01-02",
            delta_points=-100,
            reason="Cannot distinguish redemption from point expiry",
        )
        budget = ledger.annual_claim_budget(account, today="2027-01-03")
        self.assertFalse(budget["allowed"])
        self.assertEqual(budget["status"], "POINT_LOTS_UNRECONCILED")

    def test_expiry_estimate_matches_official_march_fifth_to_march_end_example(self):
        account = {}
        event = ledger.record_verified_daily_fire_credit(
            account,
            credited_on="2025-03-05",
            before_points=0,
            after_points=10,
            result_name="DAILY_CLAIM_UI_CONFIRMED",
            expected_credit_points=10,
        )["event"]
        self.assertEqual(event["estimated_expires_on"], "2026-03-31")
        self.assertTrue(event["expiry_date_is_estimate"])

    def test_leap_day_expiry_estimate_uses_safe_anniversary(self):
        account = {}
        event = ledger.record_verified_daily_fire_credit(
            account,
            credited_on="2024-02-29",
            before_points=0,
            after_points=10,
            result_name="DAILY_CLAIM_UI_CONFIRMED",
            expected_credit_points=10,
        )["event"]
        self.assertEqual(event["estimated_expires_on"], "2025-02-28")

    def test_reconcile_cli_requires_explicit_point_lot_confirmation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            path.write_text(json.dumps({"accounts": {"2": {}}}), encoding="utf-8")
            with self.assertRaises(ValueError):
                reconcile_state_file(
                    path,
                    account_id=2,
                    year=2027,
                    credited_points_through_date=100,
                    reconciled_through="2027-01-01",
                    source="Xiaomi account history",
                    current_balance_points=0,
                    verified_point_lots=[],
                    confirm_point_lots_reconciled=False,
                )

    def test_reconcile_cli_persists_owner_verified_baseline_without_changing_wallet_balance(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            path.write_text(
                json.dumps({
                    "accounts": {
                        "2": {
                            "last_known_points": 420,
                            "points_updated_utc": "2027-01-13T04:00:00Z",
                        }
                    }
                }),
                encoding="utf-8",
            )
            result = reconcile_state_file(
                path,
                account_id=2,
                year=2027,
                credited_points_through_date=180,
                reconciled_through="2027-01-12",
                source="Xiaomi account credit/expiry history checked by owner",
                current_balance_points=420,
                verified_point_lots=[
                    {"credited_on": "2026-06-01", "remaining_points": 420}
                ],
                confirm_point_lots_reconciled=True,
                as_of_date=date(2027, 1, 13),
                apply=True,
            )
            saved = json.loads(path.read_text(encoding="utf-8"))
            account = saved["accounts"]["2"]
            self.assertEqual(account["last_known_points"], 420)
            self.assertEqual(result["baseline_credited_points"], 180)
            self.assertTrue(result["baseline_verified"])
            self.assertEqual(
                account["mi_points_ledger"]["calendar_years"]["2027"]["reconciled_through_date"],
                "2027-01-12",
            )
            self.assertTrue(account["mi_points_ledger"]["point_lots_reconciled"])
            self.assertTrue(result["_applied"])
            self.assertTrue(Path(result["_backup_path"]).is_file())

    def test_reconcile_cli_rejects_stale_saved_wallet_observation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            path.write_text(
                json.dumps({
                    "accounts": {
                        "2": {
                            "last_known_points": 420,
                            "points_updated_utc": "2027-01-12T04:00:00Z",
                        }
                    }
                }),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "current India date"):
                reconcile_state_file(
                    path,
                    account_id=2,
                    year=2027,
                    credited_points_through_date=180,
                    reconciled_through="2027-01-12",
                    source="Xiaomi account credit/expiry history checked by owner",
                    current_balance_points=420,
                    verified_point_lots=[
                        {"credited_on": "2026-06-01", "remaining_points": 420}
                    ],
                    confirm_point_lots_reconciled=True,
                    as_of_date=date(2027, 1, 13),
                    apply=False,
                )

    def test_reconcile_cli_dry_run_does_not_modify_state_or_create_backup(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            original = {
                "accounts": {
                    "2": {
                        "last_known_points": 420,
                        "points_updated_utc": "2027-01-13T04:00:00Z",
                    }
                }
            }
            path.write_text(json.dumps(original), encoding="utf-8")
            result = reconcile_state_file(
                path,
                account_id=2,
                year=2027,
                credited_points_through_date=180,
                reconciled_through="2027-01-12",
                source="Xiaomi account credit/expiry history checked by owner",
                current_balance_points=420,
                verified_point_lots=[
                    {"credited_on": "2026-06-01", "remaining_points": 420}
                ],
                confirm_point_lots_reconciled=True,
                as_of_date=date(2027, 1, 13),
                apply=False,
            )
            self.assertFalse(result["_applied"])
            self.assertIsNone(result["_backup_path"])
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), original)
            self.assertFalse(path.with_name(path.name + ".pre-reconcile.bak").exists())

    def test_reconciliation_requires_a_source_and_calendar_year_date(self):
        account = {"last_known_points": 0}
        with self.assertRaises(ValueError):
            ledger.reconcile_calendar_year(
                account,
                year=2027,
                credited_points_before_tracking=100,
                reconciled_through="2027-01-01",
                source="",
                current_balance_points=0,
                verified_point_lots=[],
            )
        with self.assertRaises(ValueError):
            ledger.reconcile_calendar_year(
                account,
                year=2027,
                credited_points_before_tracking=100,
                reconciled_through="2026-12-31",
                source="Owner verified history",
                current_balance_points=0,
                verified_point_lots=[],
            )


    def test_same_run_preflight_release_depends_on_owner_release_not_credit_ledger(self):
        import multi_account_manager as manager

        account = {"last_known_points": 100}
        reconcile_for_test(
            account, 2027, 1000, "2027-01-01", "Owner verified Xiaomi annual history"
        )
        self.assertTrue(
            manager.diagnostic_preflight_release_allowed(
                account, date(2027, 1, 2), True
            )
        )
        ledger.mark_year_reconciliation_required(
            account,
            observed_on="2027-01-02",
            reason="Read-only diagnostic observed an unattributed credit",
        )
        # Unknown point credits close accounting/forecast headroom, not the
        # user's already-authorized Daily Fire check-in action.
        self.assertTrue(
            manager.diagnostic_preflight_release_allowed(
                account, date(2027, 1, 2), True
            )
        )
        self.assertFalse(
            manager.diagnostic_preflight_release_allowed(
                account, date(2027, 1, 2), False
            )
        )

    def test_unverified_account_budget_is_denied_by_manager_adapter(self):
        import multi_account_manager as manager

        account = {"last_known_points": 100}
        status = manager.account_annual_credit_budget(account, date(2027, 1, 2))
        self.assertFalse(status["allowed"])
        self.assertEqual(status["status"], "ANNUAL_BASELINE_UNVERIFIED")

    def test_manager_adapter_allows_budget_only_after_explicit_year_and_lot_reconciliation(self):
        import multi_account_manager as manager

        account = {"last_known_points": 100}
        reconcile_for_test(account, 2027, 1000, "2027-01-01", "Owner-verified Xiaomi annual credit history and point lots")
        status = manager.account_annual_credit_budget(account, date(2027, 1, 2))
        self.assertTrue(status["allowed"])
        self.assertEqual(status["remaining_annual_headroom"], 4000)


    def test_unexpected_net_delta_is_not_misclassified_as_daily_fire_credit(self):
        account = {}
        result = ledger.record_verified_daily_fire_credit(
            account,
            credited_on="2027-01-08",
            before_points=800,
            after_points=860,
            result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
            expected_credit_points=110,
        )
        self.assertFalse(result["recorded"])
        self.assertEqual(result["reason"], "wallet_delta_did_not_match_expected_daily_fire_credit")
        self.assertEqual(account["mi_points_ledger"]["events"], [])
        self.assertTrue(account["mi_points_ledger"]["calendar_years"]["2027"]["reconciliation_required"])

    def test_unknown_live_streak_reward_fails_closed(self):
        account = {}
        result = ledger.record_verified_daily_fire_credit(
            account,
            credited_on="2027-01-09",
            before_points=800,
            after_points=810,
            result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
            expected_credit_points=None,
        )
        self.assertFalse(result["recorded"])
        self.assertEqual(result["reason"], "expected_daily_fire_credit_unknown_from_live_streak")
        self.assertEqual(account["mi_points_ledger"]["events"], [])


    def test_wallet_reconciliation_rejects_balance_above_xiaomi_cap(self):
        account = {"last_known_points": 5100}
        with self.assertRaisesRegex(ValueError, "5,000-point cap"):
            ledger.reconcile_calendar_year(
                account,
                year=2027,
                credited_points_before_tracking=1000,
                reconciled_through="2027-01-01",
                source="Owner verified Xiaomi history",
                current_balance_points=5100,
                verified_point_lots=[
                    {"credited_on": "2026-06-01", "remaining_points": 5100}
                ],
            )

    def test_reconciliation_rejects_a_remaining_lot_already_expired(self):
        account = {"last_known_points": 100}
        with self.assertRaisesRegex(ValueError, "already be expired"):
            ledger.reconcile_calendar_year(
                account,
                year=2027,
                credited_points_before_tracking=1000,
                reconciled_through="2027-02-01",
                source="Owner verified Xiaomi history",
                current_balance_points=100,
                verified_point_lots=[
                    {
                        "credited_on": "2026-06-01",
                        "remaining_points": 100,
                        "expires_on": "2027-01-31",
                    }
                ],
            )

    def test_expiry_date_on_or_before_today_requires_wallet_reconciliation(self):
        account = {"last_known_points": 100}
        ledger.reconcile_calendar_year(
            account,
            year=2027,
            credited_points_before_tracking=1000,
            reconciled_through="2027-01-01",
            source="Owner verified Xiaomi history",
            current_balance_points=100,
            verified_point_lots=[
                {
                    "credited_on": "2026-06-01",
                    "remaining_points": 100,
                    "expires_on": "2027-01-02",
                }
            ],
        )
        budget = ledger.annual_claim_budget(account, today="2027-01-02")
        self.assertFalse(budget["allowed"])
        self.assertEqual(budget["status"], "POINT_LOT_EXPIRY_RECONCILIATION_REQUIRED")

    def test_reconciled_lot_balance_must_match_wallet_and_each_lot_must_be_positive(self):
        account = {"last_known_points": 100}
        reconcile_for_test(account, 2027, 1000, "2027-01-01", "Owner verified Xiaomi history")
        account["mi_points_ledger"]["verified_point_lots"][0]["remaining_points"] = -1
        budget = ledger.annual_claim_budget(account, today="2027-01-02")
        self.assertFalse(budget["allowed"])
        self.assertEqual(budget["status"], "POINT_LOTS_INVALID")


    def test_reconciliation_cannot_lower_baseline_below_tracked_credits(self):
        account = {"last_known_points": 100}
        ledger.reconcile_calendar_year(
            account,
            year=2027,
            credited_points_before_tracking=100,
            reconciled_through="2027-01-01",
            source="Owner verified Xiaomi history",
            current_balance_points=100,
            verified_point_lots=[{"credited_on": "2026-06-01", "remaining_points": 100}],
        )
        result = ledger.record_verified_daily_fire_credit(
            account,
            credited_on="2027-01-02",
            before_points=100,
            after_points=110,
            result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
            expected_credit_points=10,
        )
        self.assertTrue(result["recorded"])
        account["last_known_points"] = 110
        with self.assertRaisesRegex(ValueError, "cannot be lower"):
            ledger.reconcile_calendar_year(
                account,
                year=2027,
                credited_points_before_tracking=100,
                reconciled_through="2027-01-02",
                source="Owner attempted lower baseline",
                current_balance_points=110,
                verified_point_lots=[
                    {"credited_on": "2026-06-01", "remaining_points": 100},
                    {"credited_on": "2027-01-02", "remaining_points": 10},
                ],
            )

    def test_reconciliation_cannot_move_date_backwards(self):
        account = {"last_known_points": 100}
        reconcile_for_test(account, 2027, 1000, "2027-01-05", "Owner verified history")
        with self.assertRaisesRegex(ValueError, "move its through-date backwards"):
            ledger.reconcile_calendar_year(
                account,
                year=2027,
                credited_points_before_tracking=1000,
                reconciled_through="2027-01-04",
                source="Owner verified history",
                current_balance_points=100,
                verified_point_lots=[{"credited_on": "2026-06-01", "remaining_points": 100}],
            )

    def test_initial_reconciliation_must_include_already_recorded_events(self):
        account = {}
        result = ledger.record_verified_daily_fire_credit(
            account,
            credited_on="2027-01-02",
            before_points=100,
            after_points=110,
            result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
            expected_credit_points=10,
        )
        self.assertTrue(result["recorded"])
        account["last_known_points"] = 110
        with self.assertRaisesRegex(ValueError, "cannot be lower"):
            ledger.reconcile_calendar_year(
                account,
                year=2027,
                credited_points_before_tracking=0,
                reconciled_through="2027-01-02",
                source="Owner verified history",
                current_balance_points=110,
                verified_point_lots=[
                    {"credited_on": "2026-06-01", "remaining_points": 100},
                    {"credited_on": "2027-01-02", "remaining_points": 10},
                ],
            )

    def test_corrupt_event_list_closes_budget_instead_of_being_silently_forgotten(self):
        account = {"last_known_points": 100}
        reconcile_for_test(account, 2027, 1000, "2027-01-01", "Owner verified history")
        account["mi_points_ledger"]["events"] = "corrupt"
        ledger.ensure_account_ledger(account, "2027-01-02")
        budget = ledger.annual_claim_budget(account, today="2027-01-02")
        self.assertFalse(budget["allowed"])
        self.assertEqual(budget["status"], "ANNUAL_CREDIT_RECONCILIATION_REQUIRED")

    def test_negative_or_forged_credit_event_fails_closed(self):
        account = {"last_known_points": 100}
        reconcile_for_test(account, 2027, 1000, "2027-01-01", "Owner verified history")
        account["mi_points_ledger"]["events"].append({
            "event_id": "daily-fire:2027-01-02",
            "credited_on": "2027-01-02",
            "calendar_year": 2027,
            "points": -100,
            "observed_balance_delta": -100,
            "before_points": 100,
            "after_points": 0,
            "result": "DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
        })
        budget = ledger.annual_claim_budget(account, today="2027-01-02")
        self.assertFalse(budget["allowed"])
        self.assertEqual(budget["status"], "ANNUAL_EVENT_LEDGER_INVALID")

    def test_annual_budget_rejects_arbitrary_credit_requirement(self):
        account = {"last_known_points": 100}
        reconcile_for_test(account, 2027, 1000, "2027-01-01", "Owner verified history")
        budget = ledger.annual_claim_budget(
            account, today="2027-01-02", required_credit_points=0
        )
        self.assertFalse(budget["allowed"])
        self.assertEqual(budget["status"], "INVALID_REQUIRED_CREDIT_POINTS")

    def test_reconciliation_rejects_estimated_lot_expiring_on_reconciliation_date(self):
        account = {"last_known_points": 100}
        with self.assertRaisesRegex(ValueError, "estimated point-lot expiry"):
            ledger.reconcile_calendar_year(
                account,
                year=2027,
                credited_points_before_tracking=1000,
                reconciled_through="2027-01-31",
                source="Owner verified Xiaomi history",
                current_balance_points=100,
                verified_point_lots=[
                    {"credited_on": "2026-01-05", "remaining_points": 100}
                ],
            )

    def test_unattributed_current_day_positive_adjustment_blocks_reconciliation(self):
        account = {"last_known_points": 110}
        ledger.record_unattributed_balance_change(
            account,
            observed_on="2027-01-02",
            delta_points=10,
            reason="Unknown positive wallet movement during current day",
        )
        with self.assertRaisesRegex(ValueError, "unattributed positive balance movement"):
            ledger.reconcile_calendar_year(
                account,
                year=2027,
                credited_points_before_tracking=1000,
                reconciled_through="2027-01-01",
                source="Owner verified annual history through yesterday",
                current_balance_points=110,
                verified_point_lots=[
                    {"credited_on": "2026-12-01", "remaining_points": 100},
                    {"credited_on": "2027-01-02", "remaining_points": 10},
                ],
                point_lots_as_of="2027-01-02",
            )

    def test_previous_day_cutoff_rejects_untracked_current_day_credit_lot(self):
        account = {"last_known_points": 110}
        with self.assertRaisesRegex(ValueError, "not covered by verified Daily Fire events"):
            ledger.reconcile_calendar_year(
                account,
                year=2027,
                credited_points_before_tracking=1000,
                reconciled_through="2027-01-01",
                source="Owner verified annual history through yesterday",
                current_balance_points=110,
                verified_point_lots=[
                    {"credited_on": "2026-12-01", "remaining_points": 100},
                    {"credited_on": "2027-01-02", "remaining_points": 10},
                ],
                point_lots_as_of="2027-01-02",
            )

    def test_previous_day_annual_cutoff_can_reconcile_today_wallet_lot(self):
        account = {"last_known_points": 110}
        credited = ledger.record_verified_daily_fire_credit(
            account,
            credited_on="2027-01-02",
            before_points=100,
            after_points=110,
            result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
            expected_credit_points=10,
        )
        self.assertTrue(credited["recorded"])

        ledger.reconcile_calendar_year(
            account,
            year=2027,
            credited_points_before_tracking=1000,
            reconciled_through="2027-01-01",
            source="Owner verified annual history through yesterday and wallet today",
            current_balance_points=110,
            verified_point_lots=[
                {"credited_on": "2026-12-01", "remaining_points": 100},
                {"credited_on": "2027-01-02", "remaining_points": 10},
            ],
            point_lots_as_of="2027-01-02",
        )

        budget = ledger.annual_claim_budget(account, today="2027-01-02")
        self.assertTrue(budget["allowed"])
        self.assertEqual(budget["baseline_credited_points"], 1000)
        self.assertEqual(budget["tracked_credited_points"], 10)
        self.assertEqual(budget["total_accounted_for"], 1010)
        self.assertEqual(
            sum(
                item["remaining_points"]
                for item in account["mi_points_ledger"]["verified_point_lots"]
            ),
            110,
        )

    def test_same_day_credit_after_reconciliation_is_counted(self):
        account = {"last_known_points": 100}
        ledger.reconcile_calendar_year(
            account,
            year=2027,
            credited_points_before_tracking=1000,
            reconciled_through="2027-01-02",
            source="Owner verified Xiaomi records before today's check-in",
            current_balance_points=100,
            verified_point_lots=[
                {"credited_on": "2026-06-01", "remaining_points": 100}
            ],
        )
        result = ledger.record_verified_daily_fire_credit(
            account,
            credited_on="2027-01-02",
            before_points=100,
            after_points=110,
            result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
            expected_credit_points=10,
        )
        self.assertTrue(result["recorded"])
        account["last_known_points"] = 110
        budget = ledger.annual_claim_budget(account, today="2027-01-02")
        self.assertTrue(budget["allowed"], repr(budget))
        self.assertEqual(budget["tracked_credited_points"], 10)
        self.assertEqual(budget["total_accounted_for"], 1010)

    def test_owner_reconciliation_repairs_legacy_baseline_without_event_snapshot(self):
        account = {"last_known_points": 110}
        ledger.record_verified_daily_fire_credit(
            account,
            credited_on="2027-01-01",
            before_points=100,
            after_points=110,
            result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
            expected_credit_points=10,
        )
        year_state = account["mi_points_ledger"]["calendar_years"]["2027"]
        year_state.update({
            "baseline_credited_points": 1000,
            "baseline_verified": True,
            "baseline_verified_on": "2027-01-01",
            "baseline_source": "Legacy owner reconciliation",
            "reconciled_through_date": "2027-01-01",
            "reconciliation_required": False,
            "reconciliation_reasons": [],
        })
        # Simulate a ledger created before baseline event-ID snapshots existed.
        year_state.pop("baseline_included_event_ids", None)

        ledger.reconcile_calendar_year(
            account,
            year=2027,
            credited_points_before_tracking=1010,
            reconciled_through="2027-01-02",
            source="Owner rechecked complete Xiaomi calendar-year history",
            current_balance_points=110,
            verified_point_lots=[
                {"credited_on": "2026-06-01", "remaining_points": 110}
            ],
        )
        budget = ledger.annual_claim_budget(account, today="2027-01-02")
        self.assertTrue(budget["allowed"])
        self.assertEqual(budget["total_accounted_for"], 1010)
        self.assertEqual(budget["tracked_credited_points"], 0)

    def test_same_day_credit_already_in_baseline_is_not_double_counted(self):
        account = {"last_known_points": 110}
        result = ledger.record_verified_daily_fire_credit(
            account,
            credited_on="2027-01-02",
            before_points=100,
            after_points=110,
            result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
            expected_credit_points=10,
        )
        self.assertTrue(result["recorded"])
        ledger.reconcile_calendar_year(
            account,
            year=2027,
            credited_points_before_tracking=1010,
            reconciled_through="2027-01-02",
            source="Owner verified Xiaomi records including today's check-in",
            current_balance_points=110,
            verified_point_lots=[
                {"credited_on": "2026-06-01", "remaining_points": 110}
            ],
        )
        budget = ledger.annual_claim_budget(account, today="2027-01-02")
        self.assertTrue(budget["allowed"])
        self.assertEqual(budget["tracked_credited_points"], 0)
        self.assertEqual(budget["total_accounted_for"], 1010)


    def test_future_balance_projection_excludes_lots_expiring_before_target_date(self):
        account = {"last_known_points": 5000}
        ledger.ensure_account_ledger(account, date(2026, 12, 6))
        ledger.reconcile_calendar_year(
            account,
            year=2026,
            credited_points_before_tracking=0,
            reconciled_through="2026-12-05",
            source="Owner verified test balance and remaining expiry lots",
            current_balance_points=5000,
            verified_point_lots=[
                {
                    "credited_on": "2026-01-05",
                    "expires_on": "2027-01-31",
                    "remaining_points": 3000,
                },
                {
                    "credited_on": "2026-06-05",
                    "expires_on": "2027-06-30",
                    "remaining_points": 2000,
                },
            ],
        )
        projected = ledger.projected_valid_point_balance(
            account, as_of="2027-07-07"
        )
        self.assertTrue(projected["verified"])
        self.assertEqual(projected["projected_valid_points"], 0)
        self.assertEqual(projected["points_expired_by_date"], 5000)
        self.assertEqual(projected["expiry_confidence"], "EXACT_OWNER_RECONCILED")

    def test_future_balance_projection_counts_only_lots_valid_after_target_date(self):
        account = {"last_known_points": 5000}
        ledger.ensure_account_ledger(account, date(2026, 12, 6))
        ledger.reconcile_calendar_year(
            account,
            year=2026,
            credited_points_before_tracking=0,
            reconciled_through="2026-12-05",
            source="Owner verified test balance and remaining expiry lots",
            current_balance_points=5000,
            verified_point_lots=[
                {
                    "credited_on": "2026-06-05",
                    "expires_on": "2027-06-30",
                    "remaining_points": 1200,
                },
                {
                    "credited_on": "2026-12-05",
                    "expires_on": "2027-12-31",
                    "remaining_points": 3800,
                },
            ],
        )
        projected = ledger.projected_valid_point_balance(
            account, as_of="2027-07-07"
        )
        self.assertTrue(projected["verified"])
        self.assertEqual(projected["projected_valid_points"], 3800)
        self.assertEqual(projected["points_expired_by_date"], 1200)

    def test_future_balance_projection_fails_closed_when_point_lots_are_unreconciled(self):
        account = {"last_known_points": 5000}
        status = ledger.projected_valid_point_balance(
            account, as_of="2027-07-07"
        )
        self.assertFalse(status["verified"])
        self.assertEqual(status["status"], "POINT_LOTS_UNRECONCILED")

    def test_reconcile_cli_rejects_same_day_baseline_cutoff(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            path.write_text(
                json.dumps({"accounts": {"2": {"last_known_points": 100}}}),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "completed previous day"):
                reconcile_state_file(
                    path,
                    account_id=2,
                    year=2027,
                    credited_points_through_date=100,
                    reconciled_through="2027-01-12",
                    source="Owner verified Xiaomi account history",
                    current_balance_points=100,
                    verified_point_lots=[
                        {"credited_on": "2026-06-01", "remaining_points": 100}
                    ],
                    confirm_point_lots_reconciled=True,
                    as_of_date=date(2027, 1, 12),
                )


    def test_exact_planned_segment_requirement_can_use_170_points(self):
        account = {"last_known_points": 100}
        reconcile_for_test(account, 2027, 4830, "2027-01-01", "Owner verified history")
        budget = ledger.annual_claim_budget(
            account, today="2027-01-02", required_credit_points=170
        )
        self.assertTrue(budget["allowed"])
        self.assertEqual(budget["remaining_annual_headroom"], 170)
        self.assertEqual(budget["required_credit_points"], 170)

    def test_ten_point_claim_requirement_can_use_less_than_110_headroom(self):
        account = {"last_known_points": 100}
        reconcile_for_test(account, 2027, 4900, "2027-01-01", "Owner verified history")
        budget = ledger.annual_claim_budget(
            account, today="2027-01-02", required_credit_points=10
        )
        self.assertTrue(budget["allowed"])
        self.assertEqual(budget["remaining_annual_headroom"], 100)

    def test_170_point_segment_is_blocked_when_only_169_annual_points_remain(self):
        account = {"last_known_points": 100}
        reconcile_for_test(account, 2027, 4831, "2027-01-01", "Owner verified history")
        budget = ledger.annual_claim_budget(
            account, today="2027-01-02", required_credit_points=170
        )
        self.assertFalse(budget["allowed"])
        self.assertEqual(budget["status"], "ANNUAL_CAP_HEADROOM_INSUFFICIENT")
        self.assertEqual(budget["remaining_annual_headroom"], 169)


    def _fleet_reconciliation_fixture(self, path):
        state = {
            "accounts": {
                "1": {
                    "last_known_points": 100,
                    "points_updated_utc": "2026-12-07T04:00:00Z",
                },
                "2": {
                    "last_known_points": 200,
                    "points_updated_utc": "2026-12-07T04:00:00Z",
                },
            }
        }
        path.write_text(json.dumps(state, indent=2), encoding="utf-8")
        return [
            {
                "account_id": 1,
                "year": 2026,
                "credited_points_through_date": 100,
                "reconciled_through": "2026-12-06",
                "source": "Owner-verified Xiaomi account history for account 1",
                "current_balance_points": 100,
                "verified_point_lots": [{
                    "credited_on": "2025-06-01",
                    "remaining_points": 100,
                    "expires_on": "2027-06-30",
                    "source": "Xiaomi points/expiry history",
                }],
            },
            {
                "account_id": 2,
                "year": 2026,
                "credited_points_through_date": 200,
                "reconciled_through": "2026-12-06",
                "source": "Owner-verified Xiaomi account history for account 2",
                "current_balance_points": 200,
                "verified_point_lots": [{
                    "credited_on": "2025-08-01",
                    "remaining_points": 200,
                    "expires_on": "2027-08-31",
                    "source": "Xiaomi points/expiry history",
                }],
            },
        ]

    def test_fleet_reconciliation_dry_run_validates_all_accounts_without_writing(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            records = self._fleet_reconciliation_fixture(path)
            original = path.read_text(encoding="utf-8")
            result = reconcile_fleet_state_file(
                path,
                reconciliations=records,
                confirm_point_lots_reconciled=True,
                as_of_date=date(2026, 12, 7),
                apply=False,
            )
            self.assertFalse(result["applied"])
            self.assertEqual(result["account_count"], 2)
            self.assertTrue(all(item["point_lots_reconciled"] for item in result["accounts"]))
            self.assertEqual(path.read_text(encoding="utf-8"), original)
            self.assertEqual(list(Path(directory).glob("*.pre-fleet-reconcile.*.bak")), [])

    def test_fleet_reconciliation_apply_writes_all_accounts_with_one_backup(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            records = self._fleet_reconciliation_fixture(path)
            result = reconcile_fleet_state_file(
                path,
                reconciliations=records,
                confirm_point_lots_reconciled=True,
                as_of_date=date(2026, 12, 7),
                apply=True,
            )
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertTrue(result["applied"])
            self.assertEqual(result["account_count"], 2)
            self.assertTrue(saved["accounts"]["1"]["mi_points_ledger"]["point_lots_reconciled"])
            self.assertTrue(saved["accounts"]["2"]["mi_points_ledger"]["point_lots_reconciled"])
            self.assertTrue(Path(result["backup_path"]).is_file())
            self.assertEqual(len(list(Path(directory).glob("*.pre-fleet-reconcile.*.bak"))), 1)

    def test_fleet_reconciliation_failure_is_atomic_and_creates_no_backup(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            records = self._fleet_reconciliation_fixture(path)
            records[1]["current_balance_points"] = 201
            original = path.read_text(encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "does not match fresh saved balance"):
                reconcile_fleet_state_file(
                    path,
                    reconciliations=records,
                    confirm_point_lots_reconciled=True,
                    as_of_date=date(2026, 12, 7),
                    apply=True,
                )
            self.assertEqual(path.read_text(encoding="utf-8"), original)
            self.assertEqual(list(Path(directory).glob("*.pre-fleet-reconcile.*.bak")), [])

    def test_fleet_reconciliation_requires_explicit_owner_confirmation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            records = self._fleet_reconciliation_fixture(path)
            with self.assertRaisesRegex(ValueError, "Explicit confirmation is required"):
                reconcile_fleet_state_file(
                    path,
                    reconciliations=records,
                    confirm_point_lots_reconciled=False,
                    as_of_date=date(2026, 12, 7),
                )

    def test_record_redemption_transaction_supports_partial_full_idempotent_and_preserves_annual_cap(self):
        account = {"last_known_points": 5000}
        ledger.reconcile_calendar_year(
            account,
            year=2027,
            credited_points_before_tracking=4000,
            reconciled_through="2027-08-01",
            source="Owner verified",
            current_balance_points=5000,
            verified_point_lots=[{
                "credited_on": "2026-08-01",
                "remaining_points": 5000,
                "expires_on": "2041-12-31",
                "source": "test",
            }],
        )
        tx = ledger.record_redemption_transaction(
            account,
            redeemed_on="2027-08-07",
            redeemed_points=2500,
            balance_before=5000,
            balance_after=2500,
            transaction_id="rdm-1",
            source="Xiaomi voucher",
        )
        self.assertEqual(tx["redemption"]["redeemed_points"], 2500)
        # Idempotent repeat with identical details keeps one entry.
        ledger.record_redemption_transaction(
            account,
            redeemed_on="2027-08-07",
            redeemed_points=2500,
            balance_before=5000,
            balance_after=2500,
            transaction_id="rdm-1",
            source="Xiaomi voucher",
        )
        self.assertEqual(len(account["mi_points_ledger"]["redemptions"]), 1)
        # Redemption never resets calendar-year annual credited allowance.
        self.assertEqual(
            account["mi_points_ledger"]["calendar_years"]["2027"]["baseline_credited_points"],
            4000,
        )
        # Conflicting balance_after raises.
        with self.assertRaisesRegex(ValueError, "balance_after must equal balance_before - redeemed_points"):
            ledger.record_redemption_transaction(
                account,
                redeemed_on="2027-08-08",
                redeemed_points=1000,
                balance_before=2500,
                balance_after=1000,
                transaction_id="rdm-bad",
                source="mismatch",
            )

    def test_latest_redemption_summary_and_verified_rate_from_ledger(self):
        account = {"last_known_points": 2500}
        ledger.ensure_account_ledger(account, date(2027, 8, 7))
        ledger.record_redemption_transaction(
            account,
            redeemed_on="2027-08-07",
            redeemed_points=2500,
            balance_before=5000,
            balance_after=2500,
            transaction_id="rdm-partial",
            source="Xiaomi voucher",
        )
        ledger.record_verified_daily_fire_credit(
            account,
            credited_on="2027-08-14",
            before_points=2500,
            after_points=2610,
            result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
            expected_credit_points=110,
        )
        ledger.record_verified_daily_fire_credit(
            account,
            credited_on="2027-08-21",
            before_points=2610,
            after_points=2720,
            result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
            expected_credit_points=110,
        )
        ledger.record_verified_daily_fire_credit(
            account,
            credited_on="2027-09-11",
            before_points=2720,
            after_points=2830,
            result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
            expected_credit_points=110,
        )
        summary = ledger.latest_redemption_summary(account)
        self.assertIsNotNone(summary)
        self.assertEqual(summary["redeemed_points"], 2500)
        self.assertEqual(summary["balance_after"], 2500)
        self.assertEqual(summary["verified_credits_after_redemption"], 330)
        rate = ledger.verified_earning_rate_from_ledger(account, today=date(2027, 9, 11))
        self.assertEqual(rate, 55.0)

    def test_has_unattributed_decrease_without_redemption(self):
        account = {}
        ledger.ensure_account_ledger(account, date(2027, 8, 7))
        ledger.record_unattributed_balance_change(
            account,
            observed_on="2027-08-07",
            delta_points=-1800,
            reason="Points decreased by 1800 without recorded redemption",
        )
        self.assertTrue(ledger.has_unattributed_decrease_without_redemption(account))
        ledger.record_redemption_transaction(
            account,
            redeemed_on="2027-08-07",
            redeemed_points=1800,
            balance_before=5000,
            balance_after=3200,
            transaction_id="rdm-matched",
            source="Xiaomi voucher",
        )
        self.assertFalse(ledger.has_unattributed_decrease_without_redemption(account))

if __name__ == "__main__":
    unittest.main()
