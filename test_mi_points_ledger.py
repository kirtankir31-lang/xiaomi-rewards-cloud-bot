import copy
import hashlib
import json
import tempfile
import unittest
from datetime import date
from pathlib import Path

import mi_points_ledger as ledger
from scripts.reconcile_mi_points_ledger import reconcile_state_file
from scripts.reconcile_mi_points_ledger_fleet import reconcile_fleet_state_file
from scripts.record_mi_points_redemption import (
    main as record_redemption_cli_main,
    record_redemption_in_state_file,
)
from scripts.record_mi_points_adjustment import (
    main as record_adjustment_cli_main,
    record_cancellation_in_state_file,
    record_expiry_in_state_file,
)

def sample_checkout_evidence(
    order_ref: str = "XMIN-ORDER-001",
    max_points: int = 5000,
    eligible: list[dict] | None = None,
    excluded: list[dict] | None = None,
    evidence_ref: str | None = None,
    evidence_sha256: str | None = None,
) -> dict:
    return {
        "order_reference": order_ref,
        "eligible_items": (
            eligible
            if eligible is not None
            else [{"name": "Xiaomi Home Appliance Bundle", "value": 25000}]
        ),
        "excluded_items": excluded if excluded is not None else [],
        "displayed_max_redeemable_points": max_points,
        "checkout_evidence_reference": evidence_ref or f"Private checkout receipt {order_ref}",
        "checkout_evidence_sha256": (
            evidence_sha256
            or hashlib.sha256(f"evidence:{order_ref}".encode("utf-8")).hexdigest()
        ),
    }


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


    def test_wallet_reconciliation_fails_closed_above_5000_and_rejects_unauthenticated_exceptions(self):
        exc_sha = hashlib.sha256(b"xiaomi-support-ticket-5200-carryover-proof").hexdigest()

        # 1. Without independently authenticated Xiaomi evidence, balances > 5,000 fail closed for reconciliation,
        #    lot projection, annual budget, redemptions, and Daily Fire credits, while raw observation is preserved.
        for bal in (5001, 5100, 5200):
            with self.subTest(discrepancy_balance=bal):
                account = {"last_known_points": bal}
                uncredited = ledger.record_uncredited_daily_fire_observation(
                    account,
                    credited_on="2027-01-01",
                    before_points=bal,
                    after_points=bal,
                    expected_credit_points=10,
                )
                self.assertTrue(uncredited["recorded"])
                self.assertEqual(account["last_known_points"], bal)

                with self.assertRaisesRegex(ValueError, "BALANCE_ABOVE_PUBLISHED_WALLET_LIMIT"):
                    ledger.reconcile_calendar_year(
                        account,
                        year=2027,
                        credited_points_before_tracking=1000,
                        reconciled_through="2027-01-01",
                        source="Missing exception should fail closed",
                        current_balance_points=bal,
                        verified_point_lots=[
                            {"credited_on": "2026-06-01", "expires_on": "2028-06-30", "remaining_points": bal}
                        ],
                    )
                self.assertFalse(account["mi_points_ledger"]["point_lots_reconciled"])
                self.assertEqual(account["last_known_points"], bal)

                # Even hand-edited reconciled JSON WITH self-attested exception & syntactically valid SHA-256 fails closed:
                hand_edited = {
                    "last_known_points": bal,
                    "mi_points_ledger": {
                        "schema_version": 1,
                        "tracking_started_on": "2027-01-01",
                        "events": [],
                        "uncredited_checkins": [],
                        "balance_adjustments": [],
                        "redemptions": [],
                        "cancellations": [],
                        "expirations": [],
                        "point_lots_reconciled": True,
                        "verified_point_lots": [
                            {"credited_on": "2026-06-01", "estimated_expires_on": "2028-06-30", "remaining_points": bal}
                        ],
                        "wallet_limit_exception": {
                            "allowed_max_balance": bal,
                            "verified_on": "2027-01-01",
                            "reason": "Self-attested carryover exception",
                            "source": "Xiaomi India Support ticket #5200",
                            "evidence_reference": "Offline support receipt #XIAOMI-EXC",
                            "evidence_sha256": exc_sha,
                            "reference_id": f"XIAOMI-EXC-{bal}",
                            "verified": True,
                            "authenticity_verified": True,
                            "human_review_verified": True,
                        },
                        "calendar_years": {
                            "2027": {
                                "baseline_credited_points": 1000,
                                "baseline_included_event_ids": [],
                                "baseline_verified": True,
                                "reconciled_through_date": "2027-01-01",
                                "reconciliation_required": False,
                                "reconciliation_reasons": [],
                            }
                        },
                    },
                }
                exc_eval = ledger.validate_wallet_limit_exception(hand_edited, as_of="2027-01-02")
                self.assertFalse(exc_eval["valid"])
                self.assertFalse(exc_eval["authenticity_verified"])
                self.assertEqual(exc_eval["effective_wallet_limit"], 5000)
                self.assertEqual(exc_eval["status"], "WALLET_LIMIT_EXCEPTION_UNAUTHENTICATED")

                policy = ledger.evaluate_wallet_limit_policy(hand_edited, observed_balance=bal, as_of="2027-01-02")
                self.assertFalse(policy["policy_valid"])
                self.assertEqual(policy["status"], "BALANCE_ABOVE_PUBLISHED_WALLET_LIMIT")
                self.assertIsNone(policy["spendable_verified_balance"])
                self.assertEqual(policy["observed_balance"], bal)
                self.assertEqual(policy["excess_above_published_limit"], bal - 5000)

                lot_proj = ledger.projected_valid_point_balance(hand_edited, as_of="2027-01-02")
                self.assertFalse(lot_proj["verified"])
                self.assertEqual(lot_proj["status"], "BALANCE_ABOVE_PUBLISHED_WALLET_LIMIT")
                budget = ledger.annual_claim_budget(hand_edited, today="2027-01-02", required_credit_points=10)
                self.assertFalse(budget["allowed"])
                self.assertEqual(budget["status"], "BALANCE_ABOVE_PUBLISHED_WALLET_LIMIT")
                self.assertEqual(budget["remaining_wallet_capacity"], 0)
                self.assertEqual(budget["current_balance_points"], bal)

        # Unbacked >5,000 Daily Fire credit event fails closed; above-5,000 redemption raises ValueError.
        over_df = {"last_known_points": 5000}
        res_df = ledger.record_verified_daily_fire_credit(
            over_df,
            credited_on="2027-01-02",
            before_points=5000,
            after_points=5010,
            result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
            expected_credit_points=10,
        )
        self.assertFalse(res_df["recorded"])
        self.assertEqual(res_df["reason"], "balance_above_published_wallet_limit")
        with self.assertRaisesRegex(ValueError, "5,000"):
            ledger.record_redemption_transaction(
                {"last_known_points": 5200},
                redeemed_on="2027-01-03",
                redeemed_points=200,
                balance_before=5200,
                balance_after=5000,
                source="Unbacked over-limit redemption",
                **sample_checkout_evidence("XMIN-NO-EXC"),
            )

        # 2. Recording a local exception via record_verified_wallet_limit_exception MUST fail closed
        #    even with valid SHA-256 & human strings because local SHA-256 does not authenticate Xiaomi origin.
        with self.assertRaisesRegex(ValueError, "WALLET_LIMIT_EXCEPTION_AUTHENTICATION_UNAVAILABLE"):
            ledger.record_verified_wallet_limit_exception(
                {"last_known_points": 5200},
                allowed_max_balance=5200,
                verified_on="2027-01-01",
                reason="Xiaomi support credit adjustment",
                source="Xiaomi India support ticket #5200",
                evidence_reference="Offline Xiaomi support PDF #5200",
                evidence_sha256=exc_sha,
                reference_id="XIAOMI-EXC-5200",
            )

        # Negative balance and unbacked annual accrual > 5,000 remain strictly rejected.
        with self.assertRaisesRegex(ValueError, "non-negative"):
            ledger.reconcile_calendar_year(
                {"last_known_points": -1},
                year=2027,
                credited_points_before_tracking=0,
                reconciled_through="2027-01-01",
                source="Invalid negative balance",
                current_balance_points=-1,
                verified_point_lots=[],
            )
        with self.assertRaisesRegex(ValueError, "5,000 plus verified net redeemed"):
            ledger.reconcile_calendar_year(
                {"last_known_points": 5000},
                year=2027,
                credited_points_before_tracking=5001,
                reconciled_through="2027-01-01",
                source="Excess unbacked 2027 accrual",
                current_balance_points=5000,
                verified_point_lots=[
                    {"credited_on": "2027-01-01", "expires_on": "2028-01-31", "remaining_points": 5000}
                ],
            )

    def test_opening_snapshot_bootstrap_migration_and_forward_tracking_without_fabrication(self):
        # 1. Existing legacy account without manual reconciliation bootstraps idempotently with UNKNOWN legacy fields:
        account = {
            "last_known_points": 3250,
            "points_updated_utc": "2026-04-05T03:30:00Z",
        }
        acct_ledger = ledger.ensure_account_ledger(account, "2026-04-05")
        snap = acct_ledger["opening_snapshot"]
        self.assertEqual(snap["opening_balance_points"], 3250)
        self.assertEqual(snap["opening_balance_observed_at"], "2026-04-05T03:30:00Z")
        self.assertEqual(acct_ledger["legacy_point_lots_status"], "UNKNOWN")
        self.assertEqual(acct_ledger["legacy_annual_credits_status"], "UNKNOWN")
        self.assertEqual(acct_ledger["legacy_redemption_history_status"], "UNKNOWN")
        self.assertEqual(acct_ledger["forward_tracking_status"], "ACTIVE")
        self.assertFalse(acct_ledger["point_lots_reconciled"])
        self.assertEqual(acct_ledger["forward_point_lots"], [])

        budget = ledger.annual_claim_budget(account, today="2026-04-05", required_credit_points=10)
        self.assertFalse(budget["allowed"])
        self.assertTrue(budget["provisional"])
        self.assertTrue(budget["daily_checkin_allowed"])
        self.assertEqual(budget["annual_headroom_confidence"], "PROVISIONAL_UNKNOWN_LEGACY_ANNUAL_CREDITS")
        self.assertIsNone(budget["remaining_annual_headroom"])
        self.assertEqual(budget["remaining_wallet_capacity"], 1750)
        self.assertEqual(budget["forward_tracked_year_credits"], 0)

        # 2. Forward-track Daily Fire & purchase bonus lots WITHOUT mutating opening snapshot or fabricating legacy lots:
        df_res = ledger.record_verified_daily_fire_credit(
            account,
            credited_on="2026-04-06",
            before_points=3250,
            after_points=3260,
            result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
            expected_credit_points=10,
        )
        self.assertTrue(df_res["recorded"])
        account["last_known_points"] = 3260

        adj_res = ledger.record_verified_credit_adjustment(
            account,
            observed_on="2026-04-07",
            delta_points=120,
            attribution="purchase_credit",
            source="Xiaomi order #ORD-120",
            reference_id="ORD-120",
            expires_on="2026-10-31",
        )
        self.assertTrue(adj_res["recorded"])
        account["last_known_points"] = 3380

        # Idempotent re-bootstrap after new balance must preserve the original opening snapshot:
        ledger.ensure_account_ledger(account, "2026-04-07", opening_balance=3380)
        self.assertEqual(acct_ledger["opening_snapshot"]["opening_balance_points"], 3250)
        self.assertEqual(acct_ledger["legacy_point_lots_status"], "UNKNOWN")
        self.assertEqual(acct_ledger["legacy_annual_credits_status"], "UNKNOWN")

        f_lots = acct_ledger["forward_point_lots"]
        self.assertEqual(len(f_lots), 2)
        self.assertEqual(f_lots[0]["origin"], "forward_tracked")
        self.assertEqual(f_lots[0]["remaining_points"], 10)
        self.assertTrue(f_lots[0]["expiry_date_is_estimate"])
        self.assertEqual(f_lots[1]["origin"], "forward_tracked")
        self.assertIn("Xiaomi order #ORD-120", f_lots[1]["source"])
        self.assertEqual(f_lots[1]["remaining_points"], 120)
        self.assertEqual(f_lots[1]["estimated_expires_on"], "2026-10-31")
        self.assertFalse(f_lots[1]["expiry_date_is_estimate"])

        budget_after = ledger.annual_claim_budget(account, today="2026-04-07", required_credit_points=10)
        self.assertEqual(budget_after["forward_tracked_year_credits"], 130)
        self.assertIsNone(budget_after["remaining_annual_headroom"])
        self.assertTrue(budget_after["daily_checkin_allowed"])

        # 3. Expiry event reduces forward lots without requiring historical lot reconciliation:
        ledger.record_point_expiry_event(
            account,
            expired_on="2026-10-31",
            expired_points=50,
            balance_before=3380,
            balance_after=3330,
            source="Forward lot partial expiry",
            expiry_id="EXP-FWD-50",
            expiry_evidence_basis="exact_xiaomi_record",
        )
        account["last_known_points"] = 3330
        self.assertEqual(
            sum(lot["remaining_points"] for lot in account["mi_points_ledger"]["forward_point_lots"]),
            80,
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
            **sample_checkout_evidence("XMIN-RDM-1", max_points=2500),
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
            **sample_checkout_evidence("XMIN-RDM-1", max_points=2500),
        )
        self.assertEqual(len(account["mi_points_ledger"]["redemptions"]), 1)
        # Historical cumulative calendar-year gross baseline stays intact even after redemption.
        self.assertEqual(
            account["mi_points_ledger"]["calendar_years"]["2027"]["baseline_credited_points"],
            4000,
        )
        # Reconciled partial redemption reopens capacity up to remaining wallet space.
        ledger.reconcile_calendar_year(
            account,
            year=2027,
            credited_points_before_tracking=4000,
            reconciled_through="2027-08-07",
            source="Owner verified post-redemption wallet lots",
            current_balance_points=2500,
            verified_point_lots=[{
                "credited_on": "2026-08-01",
                "remaining_points": 2500,
                "expires_on": "2041-12-31",
            }],
        )
        budget = ledger.annual_claim_budget(account, today="2027-08-07")
        self.assertTrue(budget["allowed"])
        self.assertEqual(budget["gross_calendar_year_credits"], 4000)
        self.assertEqual(budget["verified_net_redeemed_points"], 2500)
        self.assertEqual(budget["remaining_wallet_capacity"], 2500)
        self.assertEqual(budget["remaining_annual_headroom"], 2500)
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
                **sample_checkout_evidence("XMIN-BAD-1", max_points=1000),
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
            **sample_checkout_evidence("XMIN-PARTIAL-SUMMARY", max_points=2500),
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
            **sample_checkout_evidence("XMIN-MATCHED-1", max_points=1800),
        )
        self.assertFalse(ledger.has_unattributed_decrease_without_redemption(account))

    def test_record_redemption_transaction_is_atomic_on_every_validation_error(self):
        base_account = {
            "last_known_points": 5000,
            "ready_cycle_open": True,
            "spend_seen_since_ready": False,
        }
        ledger.reconcile_calendar_year(
            base_account,
            year=2027,
            credited_points_before_tracking=2000,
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
        invalid_cases = (
            {
                "name": "malformed_lots_not_a_list",
                "kwargs": {
                    "redeemed_on": "2027-08-07",
                    "redeemed_points": 2500,
                    "balance_before": 5000,
                    "balance_after": 2500,
                    "source": "voucher",
                    "verified_post_redemption_lots": {"credited_on": "2026-08-01", "remaining_points": 2500},
                },
            },
            {
                "name": "malformed_lot_bool_remaining_points",
                "kwargs": {
                    "redeemed_on": "2027-08-07",
                    "redeemed_points": 4999,
                    "balance_before": 5000,
                    "balance_after": 1,
                    "source": "voucher",
                    "verified_post_redemption_lots": [{"credited_on": "2026-08-01", "remaining_points": True}],
                },
            },
            {
                "name": "expired_post_redemption_lot",
                "kwargs": {
                    "redeemed_on": "2027-08-07",
                    "redeemed_points": 2500,
                    "balance_before": 5000,
                    "balance_after": 2500,
                    "source": "voucher",
                    "verified_post_redemption_lots": [{
                        "credited_on": "2026-08-01",
                        "expires_on": "2027-08-07",
                        "remaining_points": 2500,
                    }],
                },
            },
            {
                "name": "mismatched_post_redemption_lot_sum",
                "kwargs": {
                    "redeemed_on": "2027-08-07",
                    "redeemed_points": 2500,
                    "balance_before": 5000,
                    "balance_after": 2500,
                    "source": "voucher",
                    "verified_post_redemption_lots": [{
                        "credited_on": "2026-08-01",
                        "expires_on": "2041-12-31",
                        "remaining_points": 2400,
                    }],
                },
            },
            {
                "name": "invalid_balance_before_above_cap",
                "kwargs": {
                    "redeemed_on": "2027-08-07",
                    "redeemed_points": 1000,
                    "balance_before": 5500,
                    "balance_after": 4500,
                    "source": "voucher",
                },
            },
            {
                "name": "invalid_negative_redeemed_points",
                "kwargs": {
                    "redeemed_on": "2027-08-07",
                    "redeemed_points": -100,
                    "balance_before": 5000,
                    "balance_after": 5000,
                    "source": "voucher",
                },
            },
            {
                "name": "invalid_bool_redeemed_points",
                "kwargs": {
                    "redeemed_on": "2027-08-07",
                    "redeemed_points": True,
                    "balance_before": 5000,
                    "balance_after": 4999,
                    "source": "voucher",
                },
            },
        )
        for case in invalid_cases:
            with self.subTest(case=case["name"]):
                account = copy.deepcopy(base_account)
                snapshot = copy.deepcopy(account)
                with self.assertRaises(ValueError):
                    ledger.record_redemption_transaction(account, **case["kwargs"])
                self.assertEqual(account, snapshot)

    def test_duplicate_and_conflicting_transaction_id_preserve_atomicity(self):
        account = {"last_known_points": 5000}
        ledger.reconcile_calendar_year(
            account,
            year=2027,
            credited_points_before_tracking=1000,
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
        first = ledger.record_redemption_transaction(
            account,
            redeemed_on="2027-08-07",
            redeemed_points=2500,
            balance_before=5000,
            balance_after=2500,
            transaction_id="tx-dup-check",
            source="Xiaomi voucher",
            **sample_checkout_evidence("XMIN-DUP-1", max_points=2500),
            verified_post_redemption_lots=[{
                "credited_on": "2026-08-01",
                "remaining_points": 2500,
                "expires_on": "2041-12-31",
            }],
        )
        self.assertTrue(first["recorded"])
        after_first = copy.deepcopy(account)

        # Identical replay is idempotent and leaves state untouched.
        replay = ledger.record_redemption_transaction(
            account,
            redeemed_on="2027-08-07",
            redeemed_points=2500,
            balance_before=5000,
            balance_after=2500,
            transaction_id="tx-dup-check",
            source="Xiaomi voucher",
            **sample_checkout_evidence("XMIN-DUP-1", max_points=2500),
            verified_post_redemption_lots=[{
                "credited_on": "2026-08-01",
                "remaining_points": 2500,
                "expires_on": "2041-12-31",
            }],
        )
        self.assertFalse(replay["recorded"])
        self.assertEqual(replay["reason"], "duplicate_redemption")
        self.assertEqual(account, after_first)

        # Conflicting duplicate transaction_id raises and leaves state untouched.
        with self.assertRaisesRegex(ValueError, "Conflicting redemption transaction ID"):
            ledger.record_redemption_transaction(
                account,
                redeemed_on="2027-08-07",
                redeemed_points=1000,
                balance_before=5000,
                balance_after=4000,
                transaction_id="tx-dup-check",
                source="Different amount",
                **sample_checkout_evidence("XMIN-DUP-2", max_points=1000),
            )
        self.assertEqual(account, after_first)

    def test_same_day_daily_fire_and_redemption_ordering_rules(self):
        # 1. Pre-redemption credit proved by reaching balance_before -> 0 post-redemption credit.
        acct_pre_bal = {"last_known_points": 4990}
        ledger.record_verified_daily_fire_credit(
            acct_pre_bal,
            credited_on="2027-08-07",
            before_points=4990,
            after_points=5000,
            result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
            expected_credit_points=10,
        )
        ledger.record_redemption_transaction(
            acct_pre_bal,
            redeemed_on="2027-08-07",
            redeemed_points=2500,
            balance_before=5000,
            balance_after=2500,
            transaction_id="tx-pre-bal",
            source="Xiaomi voucher",
            **sample_checkout_evidence("XMIN-SAME-1", max_points=2500),
        )
        summary_pre_bal = ledger.latest_redemption_summary(acct_pre_bal)
        self.assertTrue(summary_pre_bal["same_day_ordering_verified"])
        self.assertEqual(summary_pre_bal["verified_credits_after_redemption"], 0)
        self.assertEqual(summary_pre_bal["expected_balance_from_redemption"], 2500)

        # 2. Ambiguous same-day credit without timestamps/order where ev_after != balance_before -> fail closed!
        acct_ambiguous = {"last_known_points": 4000}
        ledger.record_verified_daily_fire_credit(
            acct_ambiguous,
            credited_on="2027-08-07",
            before_points=4000,
            after_points=4110,
            result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
            expected_credit_points=110,
        )
        acct_ambiguous["last_known_points"] = 5000
        ledger.record_redemption_transaction(
            acct_ambiguous,
            redeemed_on="2027-08-07",
            redeemed_points=2500,
            balance_before=5000,
            balance_after=2500,
            transaction_id="tx-ambig",
            source="Xiaomi voucher",
            **sample_checkout_evidence("XMIN-SAME-2", max_points=2500),
        )
        summary_ambig = ledger.latest_redemption_summary(acct_ambiguous)
        self.assertFalse(summary_ambig["same_day_ordering_verified"])
        self.assertEqual(summary_ambig["same_day_ordering_status"], "SAME_DAY_CREDIT_ORDER_UNVERIFIED")
        self.assertIsNone(summary_ambig["verified_credits_after_redemption"])

        # 3. Same-day credit earlier than redemption proved via explicit timestamps -> NOT counted post-redemption.
        acct_ts_pre = {"last_known_points": 4000}
        ledger.record_verified_daily_fire_credit(
            acct_ts_pre,
            credited_on="2027-08-07",
            before_points=4000,
            after_points=4110,
            result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
            expected_credit_points=110,
            credited_at="2027-08-07T00:15:00+05:30",
        )
        acct_ts_pre["last_known_points"] = 5000
        ledger.record_redemption_transaction(
            acct_ts_pre,
            redeemed_on="2027-08-07",
            redeemed_points=2500,
            balance_before=5000,
            balance_after=2500,
            transaction_id="tx-ts-pre",
            source="Xiaomi voucher",
            **sample_checkout_evidence("XMIN-SAME-3", max_points=2500),
            redeemed_at="2027-08-07T14:30:00+05:30",
        )
        summary_ts_pre = ledger.latest_redemption_summary(acct_ts_pre)
        self.assertTrue(summary_ts_pre["same_day_ordering_verified"])
        self.assertEqual(summary_ts_pre["verified_credits_after_redemption"], 0)

        # 4. Same-day credit AFTER redemption proved via timestamps -> counted post-redemption.
        acct_ts_post = {"last_known_points": 5000}
        ledger.record_redemption_transaction(
            acct_ts_post,
            redeemed_on="2027-08-07",
            redeemed_points=2500,
            balance_before=5000,
            balance_after=2500,
            transaction_id="tx-ts-post",
            source="Xiaomi voucher",
            **sample_checkout_evidence("XMIN-SAME-4", max_points=2500),
            redeemed_at="2027-08-07T00:05:00+05:30",
        )
        ledger.record_verified_daily_fire_credit(
            acct_ts_post,
            credited_on="2027-08-07",
            before_points=2500,
            after_points=2610,
            result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
            expected_credit_points=110,
            credited_at="2027-08-07T01:15:00+05:30",
        )
        summary_ts_post = ledger.latest_redemption_summary(acct_ts_post)
        self.assertTrue(summary_ts_post["same_day_ordering_verified"])
        self.assertEqual(summary_ts_post["verified_credits_after_redemption"], 110)
        self.assertEqual(summary_ts_post["expected_balance_from_redemption"], 2610)

        # 5. Same-day explicit ordering flag after_daily_credit keeps pre-redemption credit excluded.
        acct_flag = {"last_known_points": 4000}
        ledger.record_verified_daily_fire_credit(
            acct_flag,
            credited_on="2027-08-07",
            before_points=4000,
            after_points=4110,
            result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
            expected_credit_points=110,
        )
        acct_flag["last_known_points"] = 5000
        ledger.record_redemption_transaction(
            acct_flag,
            redeemed_on="2027-08-07",
            redeemed_points=2500,
            balance_before=5000,
            balance_after=2500,
            transaction_id="tx-flag",
            source="Xiaomi voucher",
            **sample_checkout_evidence("XMIN-SAME-5", max_points=2500),
            same_day_order="after_daily_credit",
        )
        summary_flag = ledger.latest_redemption_summary(acct_flag)
        self.assertTrue(summary_flag["same_day_ordering_verified"])
        self.assertEqual(summary_flag["verified_credits_after_redemption"], 0)

    def test_redemption_cli_dry_run_apply_backup_and_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_path = root / "state.json"
            lots_path = root / "lots.json"
            base_state = {
                "accounts": {
                    "2": {
                        "label": "KIRTAN",
                        "last_known_points": 2500,
                        "points_updated_utc": "2027-08-07T04:00:00Z",
                    }
                }
            }
            ledger.reconcile_calendar_year(
                base_state["accounts"]["2"],
                year=2027,
                credited_points_before_tracking=3000,
                reconciled_through="2027-08-01",
                source="Owner verified",
                current_balance_points=2500,
                verified_point_lots=[{
                    "credited_on": "2027-01-01",
                    "expires_on": "2041-12-31",
                    "remaining_points": 2500,
                }],
            )
            state_path.write_text(json.dumps(base_state, indent=2) + "\n", encoding="utf-8")
            original_raw = state_path.read_text(encoding="utf-8")
            lots_payload = [{
                "credited_on": "2027-01-01",
                "expires_on": "2041-12-31",
                "remaining_points": 2500,
            }]
            lots_path.write_text(json.dumps(lots_payload), encoding="utf-8")

            # Dry run makes zero writes and zero backups.
            dry = record_redemption_in_state_file(
                state_path,
                account_id=2,
                redeemed_on="2027-08-07",
                redeemed_points=2500,
                balance_before=5000,
                balance_after=2500,
                source="Xiaomi voucher checked 2027-08-07",
                **sample_checkout_evidence("XMIN-CLI-1", max_points=2500),
                transaction_id="cli-rdm-1",
                verified_post_redemption_lots=lots_payload,
                confirm_point_lots_reconciled=True,
                as_of_date=date(2027, 8, 7),
                apply=False,
            )
            self.assertFalse(dry["_applied"])
            self.assertIsNone(dry["_backup_path"])
            self.assertEqual(dry["remaining_points_to_5000"], 2500)
            self.assertEqual(state_path.read_text(encoding="utf-8"), original_raw)
            self.assertEqual(list(root.glob("*.pre-redemption.*.bak")), [])

            # Explicit apply persists atomically with verifiable evidence file and writes one backup.
            evidence_file_apply = root / "receipt_cli_1.png"
            evidence_file_apply.write_bytes(b"xiaomi-checkout-receipt-cli-rdm-1")
            expected_apply_sha = hashlib.sha256(evidence_file_apply.read_bytes()).hexdigest()
            applied = record_redemption_in_state_file(
                state_path,
                account_id=2,
                redeemed_on="2027-08-07",
                redeemed_points=2500,
                balance_before=5000,
                balance_after=2500,
                source="Xiaomi voucher checked 2027-08-07",
                **sample_checkout_evidence(
                    "XMIN-CLI-1",
                    max_points=2500,
                    evidence_sha256=expected_apply_sha,
                ),
                checkout_evidence_file=evidence_file_apply,
                transaction_id="cli-rdm-1",
                verified_post_redemption_lots=lots_payload,
                confirm_point_lots_reconciled=True,
                as_of_date=date(2027, 8, 7),
                apply=True,
            )
            self.assertTrue(applied["_applied"])
            self.assertTrue(Path(applied["_backup_path"]).is_file())
            self.assertEqual(Path(applied["_backup_path"]).read_text(encoding="utf-8"), original_raw)
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            acc2_ledger = saved["accounts"]["2"]["mi_points_ledger"]
            self.assertEqual(len(acc2_ledger["redemptions"]), 1)
            self.assertEqual(acc2_ledger["redemptions"][0]["order_reference"], "XMIN-CLI-1")
            self.assertEqual(acc2_ledger["redemptions"][0]["checkout_evidence_sha256"], expected_apply_sha)
            self.assertTrue(acc2_ledger["point_lots_reconciled"])
            self.assertEqual(acc2_ledger["calendar_years"]["2027"]["baseline_credited_points"], 3000)

            # Stale wallet snapshot is rejected without touching the state file.
            before_err = state_path.read_text(encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "current India date"):
                record_redemption_in_state_file(
                    state_path,
                    account_id=2,
                    redeemed_on="2027-08-07",
                    redeemed_points=2500,
                    balance_before=5000,
                    balance_after=2500,
                    source="stale check",
                    **sample_checkout_evidence(
                        "XMIN-CLI-STALE",
                        max_points=2500,
                        evidence_sha256=expected_apply_sha,
                    ),
                    checkout_evidence_file=evidence_file_apply,
                    as_of_date=date(2027, 8, 8),
                    apply=True,
                )
            self.assertEqual(state_path.read_text(encoding="utf-8"), before_err)

            # CLI entrypoint works cleanly in dry-run mode on real argv with checkout files.
            from datetime import datetime, timezone
            now_ist_day = datetime.now(ledger._IST).date().isoformat()
            live_state = json.loads(state_path.read_text(encoding="utf-8"))
            live_state["accounts"]["2"]["last_known_points"] = 2000
            live_state["accounts"]["2"]["points_updated_utc"] = datetime.now(timezone.utc).isoformat()
            state_path.write_text(json.dumps(live_state, indent=2) + "\n", encoding="utf-8")
            before_cli = state_path.read_text(encoding="utf-8")
            eligible_path = root / "eligible.json"
            eligible_path.write_text(
                json.dumps([{"name": "Xiaomi Smart Accessory", "value": 2500}]),
                encoding="utf-8",
            )
            evidence_file = root / "private_checkout_receipt.png"
            evidence_file.write_bytes(b"mock-xiaomi-checkout-receipt-500-pts")
            rc = record_redemption_cli_main([
                "--state-file", str(state_path),
                "--account-id", "2",
                "--redeemed-on", now_ist_day,
                "--redeemed-points", "500",
                "--balance-before", "2500",
                "--balance-after", "2000",
                "--order-reference", "XMIN-CLI-ARGV-1",
                "--eligible-items-json", str(eligible_path),
                "--no-excluded-items",
                "--displayed-max-redeemable-points", "500",
                "--checkout-evidence-reference", "Offline receipt #ARGV-1",
                "--checkout-evidence-file", str(evidence_file),
                "--source", "cli dry-run argv check",
            ])
            self.assertEqual(rc, 0)
            self.assertEqual(state_path.read_text(encoding="utf-8"), before_cli)

    def test_pre_redemption_4990_to_5000_with_later_observation_is_never_counted_post_redemption(self):
        # Case A: manager observation timestamp is later than redemption, while no child
        # confirmation timestamp exists -> observed_at is NOT treated as transaction time.
        acct_obs = {"last_known_points": 4990}
        ledger.record_verified_daily_fire_credit(
            acct_obs,
            credited_on="2027-08-07",
            before_points=4990,
            after_points=5000,
            result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
            expected_credit_points=10,
            credited_at=None,
            observed_at="2027-08-07T14:00:00+05:30",
        )
        ledger.record_redemption_transaction(
            acct_obs,
            redeemed_on="2027-08-07",
            redeemed_points=2500,
            balance_before=5000,
            balance_after=2500,
            transaction_id="tx-pre-late-obs",
            source="Xiaomi voucher",
            **sample_checkout_evidence("XMIN-OBS-LATE", max_points=2500),
            redeemed_at="2027-08-07T12:00:00+05:30",
        )
        summary_obs = ledger.latest_redemption_summary(acct_obs)
        self.assertTrue(summary_obs["same_day_ordering_verified"])
        self.assertEqual(summary_obs["verified_credits_after_redemption"], 0)
        self.assertEqual(summary_obs["expected_balance_from_redemption"], 2500)

        # Case B: if credited_at itself is later than redeemed_at and conflicts with
        # 4990->5000 vs 5000->2500 wallet evidence, fail closed with SAME_DAY_CREDIT_ORDER_UNVERIFIED.
        acct_conflict = {"last_known_points": 4990}
        ledger.record_verified_daily_fire_credit(
            acct_conflict,
            credited_on="2027-08-07",
            before_points=4990,
            after_points=5000,
            result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
            expected_credit_points=10,
            credited_at="2027-08-07T14:00:00+05:30",
        )
        ledger.record_redemption_transaction(
            acct_conflict,
            redeemed_on="2027-08-07",
            redeemed_points=2500,
            balance_before=5000,
            balance_after=2500,
            transaction_id="tx-pre-conflict-ts",
            source="Xiaomi voucher",
            **sample_checkout_evidence("XMIN-CONFLICT-TS", max_points=2500),
            redeemed_at="2027-08-07T12:00:00+05:30",
        )
        summary_conflict = ledger.latest_redemption_summary(acct_conflict)
        self.assertFalse(summary_conflict["same_day_ordering_verified"])
        self.assertEqual(
            summary_conflict["same_day_ordering_status"],
            "SAME_DAY_CREDIT_ORDER_UNVERIFIED",
        )
        self.assertIsNone(summary_conflict["verified_credits_after_redemption"])

    def test_delayed_redemption_recording_clears_only_matching_observed_decrease(self):
        # Day D: real redemption occurs (5,000 -> 2,500). Day D+1: manager observes drop.
        base_account = {
            "last_known_points": 2500,
            "last_balance_decrease": {
                "from_points": 5000,
                "to_points": 2500,
                "decrease_points": 2500,
                "detected_at": "2027-08-08T00:15:00+05:30",
            },
        }
        ledger.record_unattributed_balance_change(
            base_account,
            observed_on="2027-08-08",
            delta_points=-2500,
            reason="Balance changed outside a verified automated Daily Fire credit window",
        )
        self.assertTrue(ledger.has_unattributed_decrease_without_redemption(base_account, today="2027-08-08"))

        # Mismatching redemption (wrong amount 2000 / wrong before 4500) must stay blocked.
        mismatched = copy.deepcopy(base_account)
        ledger.record_redemption_transaction(
            mismatched,
            redeemed_on="2027-08-07",
            redeemed_points=2000,
            balance_before=4500,
            balance_after=2500,
            transaction_id="tx-mismatch-d1",
            source="Mismatching amount",
            **sample_checkout_evidence("XMIN-D1-MIS", max_points=2000),
        )
        self.assertTrue(ledger.has_unattributed_decrease_without_redemption(mismatched, today="2027-08-08"))

        # Matching redemption recorded on D+1 clears the attribution blocker.
        matching = copy.deepcopy(base_account)
        ledger.record_redemption_transaction(
            matching,
            redeemed_on="2027-08-07",
            redeemed_points=2500,
            balance_before=5000,
            balance_after=2500,
            transaction_id="tx-match-d1",
            source="Owner verified Day D redemption recorded on Day D+1",
            **sample_checkout_evidence("XMIN-D1-MATCH", max_points=2500),
            verified_post_redemption_lots=[{
                "credited_on": "2027-01-01",
                "expires_on": "2041-12-31",
                "remaining_points": 2500,
            }],
        )
        self.assertFalse(ledger.has_unattributed_decrease_without_redemption(matching, today="2027-08-08"))

        # Unrelated additional negative adjustment must never be cleared by that single redemption.
        with_extra = copy.deepcopy(matching)
        ledger.record_unattributed_balance_change(
            with_extra,
            observed_on="2027-08-08",
            delta_points=-500,
            reason="Separate unexplained expiry or adjustment",
        )
        self.assertTrue(ledger.has_unattributed_decrease_without_redemption(with_extra, today="2027-08-08"))

    def test_redemption_cli_aborts_on_concurrent_state_file_modification(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_path = root / "state.json"
            initial = {
                "accounts": {
                    "2": {
                        "label": "KIRTAN",
                        "last_known_points": 2500,
                        "points_updated_utc": "2027-08-08T04:00:00Z",
                    }
                }
            }
            state_path.write_text(json.dumps(initial, indent=2) + "\n", encoding="utf-8")

            concurrent_payload = json.dumps({"concurrent_writer": True, "accounts": initial["accounts"]}, indent=2) + "\n"

            def simulate_concurrent_write(target: Path) -> None:
                target.write_text(concurrent_payload, encoding="utf-8")

            conc_receipt = root / "receipt_conc.png"
            conc_receipt.write_bytes(b"xiaomi-concurrent-receipt-bytes")
            conc_sha = hashlib.sha256(conc_receipt.read_bytes()).hexdigest()

            with self.assertRaisesRegex(RuntimeError, "changed concurrently"):
                record_redemption_in_state_file(
                    state_path,
                    account_id=2,
                    redeemed_on="2027-08-07",
                    redeemed_points=2500,
                    balance_before=5000,
                    balance_after=2500,
                    source="Concurrent conflict test",
                    **sample_checkout_evidence(
                        "XMIN-CONC-1",
                        max_points=2500,
                        evidence_sha256=conc_sha,
                    ),
                    checkout_evidence_file=conc_receipt,
                    as_of_date=date(2027, 8, 8),
                    apply=True,
                    _before_replace_hook=simulate_concurrent_write,
                )
            # Concurrent writer's file is preserved intact and no stray backups/temps remain.
            self.assertEqual(state_path.read_text(encoding="utf-8"), concurrent_payload)
            self.assertEqual(list(root.glob("*.pre-redemption.*.bak")), [])
            self.assertEqual(list(root.glob("*.tmp")), [])

    def test_full_redemption_reopens_full_same_year_earning_cycle_preserving_gross_audit(self):
        account = {"last_known_points": 5000}
        ledger.reconcile_calendar_year(
            account,
            year=2027,
            credited_points_before_tracking=5000,
            reconciled_through="2027-06-01",
            source="Owner verified first 5,000 earned in 2027",
            current_balance_points=5000,
            verified_point_lots=[{
                "credited_on": "2027-02-01",
                "expires_on": "2041-12-31",
                "remaining_points": 5000,
            }],
        )
        before_redeem = ledger.annual_claim_budget(account, today="2027-06-01", required_credit_points=10)
        self.assertFalse(before_redeem["allowed"])
        self.assertEqual(before_redeem["remaining_annual_headroom"], 0)
        self.assertEqual(before_redeem["remaining_wallet_capacity"], 0)

        ledger.record_redemption_transaction(
            account,
            redeemed_on="2027-06-02",
            redeemed_points=5000,
            balance_before=5000,
            balance_after=0,
            transaction_id="rdm-full-2027-1",
            source="Xiaomi voucher full redemption",
            **sample_checkout_evidence("XMIN-FULL-2027-1", max_points=5000),
            verified_post_redemption_lots=[],
        )
        reopened = ledger.annual_claim_budget(account, today="2027-06-02", required_credit_points=5000)
        self.assertTrue(reopened["allowed"], repr(reopened))
        self.assertEqual(reopened["status"], "CAP_HEADROOM_AVAILABLE")
        self.assertEqual(reopened["gross_calendar_year_credits"], 5000)
        self.assertEqual(reopened["total_accounted_for"], 5000)
        self.assertEqual(reopened["verified_net_redeemed_points"], 5000)
        self.assertEqual(reopened["remaining_wallet_capacity"], 5000)
        self.assertEqual(reopened["remaining_annual_headroom"], 5000)
        self.assertTrue(reopened["redemption_cycle_reopened"])

    def test_partial_redemption_opens_only_remaining_wallet_space(self):
        account = {"last_known_points": 5000}
        ledger.reconcile_calendar_year(
            account,
            year=2027,
            credited_points_before_tracking=5000,
            reconciled_through="2027-06-01",
            source="Owner verified first 5,000 earned in 2027",
            current_balance_points=5000,
            verified_point_lots=[{
                "credited_on": "2027-02-01",
                "expires_on": "2041-12-31",
                "remaining_points": 5000,
            }],
        )
        ledger.record_redemption_transaction(
            account,
            redeemed_on="2027-06-02",
            redeemed_points=2500,
            balance_before=5000,
            balance_after=2500,
            transaction_id="rdm-partial-2027-1",
            source="Xiaomi voucher partial redemption",
            **sample_checkout_evidence("XMIN-PART-2027-1", max_points=2500),
            verified_post_redemption_lots=[{
                "credited_on": "2027-02-01",
                "expires_on": "2041-12-31",
                "remaining_points": 2500,
            }],
        )
        ok_budget = ledger.annual_claim_budget(account, today="2027-06-03", required_credit_points=2500)
        self.assertTrue(ok_budget["allowed"])
        self.assertEqual(ok_budget["remaining_wallet_capacity"], 2500)
        self.assertEqual(ok_budget["remaining_annual_headroom"], 2500)
        self.assertEqual(ok_budget["gross_calendar_year_credits"], 5000)

        over_budget = ledger.annual_claim_budget(account, today="2027-06-03", required_credit_points=2501)
        self.assertFalse(over_budget["allowed"])
        self.assertEqual(over_budget["status"], "ANNUAL_CAP_HEADROOM_INSUFFICIENT")

    def test_multiple_redemption_and_refill_cycles_in_same_year_preserve_gross_audit(self):
        account = {"last_known_points": 5000}
        ledger.reconcile_calendar_year(
            account,
            year=2027,
            credited_points_before_tracking=5000,
            reconciled_through="2027-03-01",
            source="Cycle 1 earned 5,000",
            current_balance_points=5000,
            verified_point_lots=[{
                "credited_on": "2027-01-01",
                "expires_on": "2041-12-31",
                "remaining_points": 5000,
            }],
        )
        # Check-in lapse while wallet full fabricates 0 credits.
        lapsed = ledger.record_uncredited_daily_fire_observation(
            account,
            credited_on="2027-03-02",
            before_points=5000,
            after_points=5000,
            expected_credit_points=10,
        )
        self.assertTrue(lapsed["recorded"])
        self.assertEqual(len(account["mi_points_ledger"]["events"]), 0)

        # Redemption 1: 5000 -> 0.
        ledger.record_redemption_transaction(
            account,
            redeemed_on="2027-03-03",
            redeemed_points=5000,
            balance_before=5000,
            balance_after=0,
            transaction_id="rdm-cycle-1",
            source="Cycle 1 full redemption",
            **sample_checkout_evidence("XMIN-CYC-1", max_points=5000),
            verified_post_redemption_lots=[],
        )
        # Reconcile after Cycle 2 earns 5,000 again (gross cumulative = 10,000!).
        account["last_known_points"] = 5000
        ledger.reconcile_calendar_year(
            account,
            year=2027,
            credited_points_before_tracking=10000,
            reconciled_through="2027-09-01",
            source="Cycle 2 cumulative gross verified 10,000",
            current_balance_points=5000,
            verified_point_lots=[{
                "credited_on": "2027-04-01",
                "expires_on": "2041-12-31",
                "remaining_points": 5000,
            }],
        )
        # Unbacked baseline above 5,000 + net_redeemed is still rejected.
        with self.assertRaisesRegex(ValueError, "5,000 plus verified net redeemed"):
            ledger.reconcile_calendar_year(
                account,
                year=2027,
                credited_points_before_tracking=10001,
                reconciled_through="2027-09-02",
                source="Invalid inflated baseline",
                current_balance_points=5000,
                verified_point_lots=[{
                    "credited_on": "2027-04-01",
                    "expires_on": "2041-12-31",
                    "remaining_points": 5000,
                }],
            )

        # Redemption 2: 5000 -> 2500.
        ledger.record_redemption_transaction(
            account,
            redeemed_on="2027-09-03",
            redeemed_points=2500,
            balance_before=5000,
            balance_after=2500,
            transaction_id="rdm-cycle-2",
            source="Cycle 2 partial redemption",
            **sample_checkout_evidence("XMIN-CYC-2", max_points=2500),
            verified_post_redemption_lots=[{
                "credited_on": "2027-04-01",
                "expires_on": "2041-12-31",
                "remaining_points": 2500,
            }],
        )
        # Post-redemption Daily Fire +10 in Cycle 3.
        credit = ledger.record_verified_daily_fire_credit(
            account,
            credited_on="2027-09-05",
            before_points=2500,
            after_points=2510,
            result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
            expected_credit_points=10,
        )
        self.assertTrue(credit["recorded"])

        budget = ledger.annual_claim_budget(account, today="2027-09-06", required_credit_points=2490)
        self.assertTrue(budget["allowed"], repr(budget))
        self.assertEqual(budget["gross_calendar_year_credits"], 10010)
        self.assertEqual(budget["total_accounted_for"], 10010)
        self.assertEqual(budget["verified_net_redeemed_points"], 7500)
        self.assertEqual(budget["verified_credits_after_redemption"], 10)
        self.assertEqual(budget["current_balance_points"], 2510)
        self.assertEqual(budget["remaining_wallet_capacity"], 2490)
        self.assertEqual(budget["remaining_annual_headroom"], 2490)

    def test_expiry_and_cancellation_restoration_never_create_credits_or_headroom(self):
        # 1. Expiry alone must never reopen same-year earning headroom.
        expiry_account = {"last_known_points": 5000}
        ledger.reconcile_calendar_year(
            expiry_account,
            year=2027,
            credited_points_before_tracking=5000,
            reconciled_through="2027-06-01",
            source="Cycle 1 earned 5,000",
            current_balance_points=5000,
            verified_point_lots=[{
                "credited_on": "2027-02-01",
                "expires_on": "2041-12-31",
                "remaining_points": 5000,
            }],
        )
        ledger.record_point_expiry_event(
            expiry_account,
            expired_on="2027-06-15",
            expired_points=500,
            balance_before=5000,
            balance_after=4500,
            expiry_evidence_basis="exact_xiaomi_record",
            source="Monthly lot expiry notice",
            verified_post_expiry_lots=[{
                "credited_on": "2027-02-01",
                "expires_on": "2041-12-31",
                "remaining_points": 4500,
            }],
        )
        after_expiry = ledger.annual_claim_budget(expiry_account, today="2027-06-16", required_credit_points=10)
        self.assertFalse(after_expiry["allowed"])
        self.assertEqual(after_expiry["gross_calendar_year_credits"], 5000)
        self.assertEqual(after_expiry["verified_net_redeemed_points"], 0)
        self.assertEqual(after_expiry["verified_expired_points"], 500)
        self.assertEqual(after_expiry["remaining_wallet_capacity"], 500)
        self.assertEqual(after_expiry["remaining_annual_headroom"], 0)
        self.assertEqual(after_expiry["status"], "ANNUAL_CAP_HEADROOM_INSUFFICIENT")

        # 2. Cancellation restoration must restore balance without adding earned credits,
        #    and must shrink net redeemed headroom back down atomically.
        cancel_account = copy.deepcopy(expiry_account)
        # Use fresh 5,000 non-expired account for clean redemption + cancellation test.
        cancel_account = {"last_known_points": 5000}
        ledger.reconcile_calendar_year(
            cancel_account,
            year=2027,
            credited_points_before_tracking=5000,
            reconciled_through="2027-06-01",
            source="Cycle 1 earned 5,000",
            current_balance_points=5000,
            verified_point_lots=[{
                "credited_on": "2027-02-01",
                "expires_on": "2041-12-31",
                "remaining_points": 5000,
            }],
        )
        ledger.record_redemption_transaction(
            cancel_account,
            redeemed_on="2027-06-02",
            redeemed_points=2500,
            balance_before=5000,
            balance_after=2500,
            transaction_id="rdm-to-cancel",
            source="Xiaomi voucher order",
            **sample_checkout_evidence("XMIN-CANCEL-1", max_points=2500),
            verified_post_redemption_lots=[{
                "credited_on": "2027-02-01",
                "expires_on": "2041-12-31",
                "remaining_points": 2500,
            }],
        )
        self.assertEqual(
            ledger.annual_claim_budget(cancel_account, today="2027-06-03")["remaining_annual_headroom"],
            2500,
        )
        ledger.record_redemption_cancellation(
            cancel_account,
            cancelled_on="2027-06-04",
            original_transaction_id="rdm-to-cancel",
            restored_points=2500,
            balance_before=2500,
            balance_after=5000,
            cancellation_id="cnl-1",
            source="Xiaomi order cancelled and points restored",
            verified_post_cancellation_lots=[{
                "credited_on": "2027-02-01",
                "expires_on": "2041-12-31",
                "remaining_points": 5000,
            }],
        )
        after_cancel = ledger.annual_claim_budget(cancel_account, today="2027-06-05", required_credit_points=10)
        self.assertFalse(after_cancel["allowed"])
        self.assertEqual(after_cancel["gross_calendar_year_credits"], 5000)
        self.assertEqual(after_cancel["verified_redeemed_points"], 2500)
        self.assertEqual(after_cancel["verified_cancelled_points"], 2500)
        self.assertEqual(after_cancel["verified_net_redeemed_points"], 0)
        self.assertEqual(after_cancel["remaining_wallet_capacity"], 0)
        self.assertEqual(after_cancel["remaining_annual_headroom"], 0)
        self.assertEqual(cancel_account["mi_points_ledger"]["events"], [])

        # Cancelling more than the original redemption must fail atomically.
        before_bad = copy.deepcopy(cancel_account)
        with self.assertRaisesRegex(ValueError, "cannot exceed remaining uncancelled"):
            ledger.record_redemption_cancellation(
                cancel_account,
                cancelled_on="2027-06-06",
                original_transaction_id="rdm-to-cancel",
                restored_points=100,
                balance_before=4900,
                balance_after=5000,
                cancellation_id="cnl-over",
                source="Invalid excess cancellation",
            )
        self.assertEqual(cancel_account, before_bad)

    def test_checkout_validation_records_mixed_cart_partial_and_full_without_altering_gross_credits(self):
        # Test Xiaomi's published mixed-cart example (₹8,999 + ₹3,499 eligible, ₹5,999 excluded, max 2,500),
        # plus exact full-redemption case (₹19,000 eligible, max 3,800 redeemed -> 0) and immutable gross credits.
        account = {"last_known_points": 5000}
        ledger.reconcile_calendar_year(
            account,
            year=2027,
            credited_points_before_tracking=4890,
            reconciled_through="2027-07-01",
            source="Owner verified pre-redemption year credits",
            current_balance_points=5000,
            verified_point_lots=[{
                "credited_on": "2027-02-01",
                "expires_on": "2041-12-31",
                "remaining_points": 5000,
            }],
        )
        ledger.record_verified_daily_fire_credit(
            account,
            credited_on="2027-07-02",
            before_points=4890,
            after_points=5000,
            result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
            expected_credit_points=110,
        )

        with tempfile.TemporaryDirectory() as directory:
            receipt_partial = Path(directory) / "checkout_mixed_2500.png"
            receipt_partial.write_bytes(b"xiaomi-checkout-mixed-8999-3499-excl-5999-max-2500")
            partial_sha = hashlib.sha256(receipt_partial.read_bytes()).hexdigest()

            eligible_cart = [
                {"name": "Xiaomi Eligible Product A", "value": 8999, "quantity": 1},
                {"name": "Xiaomi Eligible Product B", "value": 3499, "quantity": 1},
            ]
            excluded_cart = [
                {
                    "name": "Xiaomi Excluded Product C",
                    "value": 5999,
                    "reason": "Product excluded from Mi Points redemption on Xiaomi India checkout",
                }
            ]
            partial = ledger.record_redemption_transaction(
                account,
                redeemed_on="2027-08-07",
                redeemed_points=2500,
                balance_before=5000,
                balance_after=2500,
                source="Xiaomi order checkout summary checked",
                order_reference="XMIN-MIXED-2500",
                eligible_items=eligible_cart,
                excluded_items=excluded_cart,
                displayed_max_redeemable_points=2500,
                checkout_evidence_reference="Offline Xiaomi checkout screenshot mixed-2500",
                checkout_evidence_sha256=partial_sha,
                transaction_id="rdm-mixed-2500",
                verified_post_redemption_lots=[{
                    "credited_on": "2027-02-01",
                    "expires_on": "2041-12-31",
                    "remaining_points": 2500,
                }],
            )
            rdm = partial["redemption"]
            self.assertEqual(rdm["order_reference"], "XMIN-MIXED-2500")
            self.assertEqual(rdm["displayed_max_redeemable_points"], 2500)
            self.assertEqual(rdm["redeemed_points"], 2500)
            self.assertEqual(rdm["eligible_total_value"], 12498)
            self.assertEqual(rdm["excluded_total_value"], 5999)
            self.assertEqual(rdm["checkout_evidence_sha256"], partial_sha)
            self.assertTrue(ledger.verify_redemption_checkout_evidence_file(rdm, receipt_partial))

            # Altering even 1 byte of the retained receipt breaks evidence verification.
            receipt_partial.write_bytes(b"xiaomi-checkout-mixed-8999-3499-excl-5999-max-2500!")
            self.assertFalse(ledger.verify_redemption_checkout_evidence_file(rdm, receipt_partial))

        # Gross earned credits stay completely untouched at 5,000.
        budget_partial = ledger.annual_claim_budget(account, today="2027-08-07", required_credit_points=10)
        self.assertTrue(budget_partial["allowed"])
        self.assertEqual(budget_partial["gross_calendar_year_credits"], 5000)
        self.assertEqual(budget_partial["baseline_credited_points"], 4890)
        self.assertEqual(budget_partial["tracked_credited_points"], 110)
        self.assertEqual(budget_partial["remaining_wallet_capacity"], 2500)
        self.assertEqual(budget_partial["remaining_annual_headroom"], 2500)

        # Exact full redemption without rounding ambiguity: 3,800 wallet redeemed in full on ₹19,000 eligible products.
        full_account = {"last_known_points": 3800}
        ledger.reconcile_calendar_year(
            full_account,
            year=2027,
            credited_points_before_tracking=3800,
            reconciled_through="2027-08-09",
            source="Owner verified 3,800 earned credits",
            current_balance_points=3800,
            verified_point_lots=[{
                "credited_on": "2027-03-01",
                "expires_on": "2041-12-31",
                "remaining_points": 3800,
            }],
        )
        full_sha = hashlib.sha256(b"xiaomi-checkout-19000-max-3800").hexdigest()
        full = ledger.record_redemption_transaction(
            full_account,
            redeemed_on="2027-08-10",
            redeemed_points=3800,
            balance_before=3800,
            balance_after=0,
            source="Exact full wallet redemption on 19,000 eligible order",
            order_reference="XMIN-FULL-3800",
            eligible_items=[{"name": "Xiaomi Television 4K", "value": 19000}],
            excluded_items=[],
            displayed_max_redeemable_points=3800,
            checkout_evidence_reference="Offline Xiaomi checkout screenshot full-3800",
            checkout_evidence_sha256=full_sha,
            transaction_id="rdm-full-3800",
            verified_post_redemption_lots=[],
        )
        self.assertEqual(full["redemption"]["eligible_total_value"], 19000)
        self.assertEqual(full["redemption"]["displayed_max_redeemable_points"], 3800)
        self.assertEqual(full["redemption"]["redeemed_points"], 3800)
        summary = ledger.latest_redemption_summary(full_account, today="2027-08-10")
        self.assertEqual(summary["order_reference"], "XMIN-FULL-3800")
        self.assertEqual(summary["checkout_evidence_sha256"], full_sha)
        budget_full = ledger.annual_claim_budget(full_account, today="2027-08-10", required_credit_points=5000)
        self.assertTrue(budget_full["allowed"])
        self.assertEqual(budget_full["gross_calendar_year_credits"], 3800)
        self.assertEqual(budget_full["verified_net_redeemed_points"], 3800)
        self.assertEqual(budget_full["remaining_wallet_capacity"], 5000)

    def test_checkout_validation_rejects_over_limit_excluded_only_missing_and_altered_evidence(self):
        base_account = {"last_known_points": 5000}
        ledger.reconcile_calendar_year(
            base_account,
            year=2027,
            credited_points_before_tracking=5000,
            reconciled_through="2027-08-01",
            source="Owner verified",
            current_balance_points=5000,
            verified_point_lots=[{
                "credited_on": "2027-01-01",
                "expires_on": "2041-12-31",
                "remaining_points": 5000,
            }],
        )
        valid_sha = hashlib.sha256(b"valid-checkout-receipt").hexdigest()

        invalid_checkout_cases = (
            (
                "over_displayed_limit",
                {
                    "redeemed_points": 2501,
                    "balance_before": 5000,
                    "balance_after": 2499,
                    "order_reference": "XMIN-OVER-1",
                    "eligible_items": [{"name": "Product A", "value": 8999}, {"name": "Product B", "value": 3499}],
                    "excluded_items": [{"name": "Excluded Product", "value": 5999, "reason": "Excluded category"}],
                    "displayed_max_redeemable_points": 2500,
                    "checkout_evidence_reference": "Offline screenshot over-1",
                    "checkout_evidence_sha256": valid_sha,
                },
                "exceeds Xiaomi checkout's displayed_max_redeemable_points",
            ),
            (
                "zero_displayed_limit",
                {
                    "redeemed_points": 100,
                    "balance_before": 5000,
                    "balance_after": 4900,
                    "order_reference": "XMIN-ZERO-1",
                    "eligible_items": [{"name": "Accessory", "value": 1499}],
                    "excluded_items": [{"name": "Excluded Tablet", "value": 24999, "reason": "Excluded"}],
                    "displayed_max_redeemable_points": 0,
                    "checkout_evidence_reference": "Offline screenshot zero-1",
                    "checkout_evidence_sha256": valid_sha,
                },
                "exceeds Xiaomi checkout's displayed_max_redeemable_points",
            ),
            (
                "excluded_products_only_no_eligible_items",
                {
                    "redeemed_points": 500,
                    "balance_before": 5000,
                    "balance_after": 4500,
                    "order_reference": "XMIN-EXCL-ONLY",
                    "eligible_items": [],
                    "excluded_items": [{"name": "Excluded Product", "value": 5999, "reason": "Excluded"}],
                    "displayed_max_redeemable_points": 500,
                    "checkout_evidence_reference": "Offline screenshot excl-only",
                    "checkout_evidence_sha256": valid_sha,
                },
                "at least one verified product line item",
            ),
            (
                "missing_order_reference",
                {
                    "redeemed_points": 2500,
                    "balance_before": 5000,
                    "balance_after": 2500,
                    "order_reference": "   ",
                    "eligible_items": [{"name": "Eligible A", "value": 8999}, {"name": "Eligible B", "value": 3499}],
                    "excluded_items": [],
                    "displayed_max_redeemable_points": 2500,
                    "checkout_evidence_reference": "Offline screenshot no-order",
                    "checkout_evidence_sha256": valid_sha,
                },
                "order_reference is required",
            ),
            (
                "missing_checkout_evidence_reference",
                {
                    "redeemed_points": 2500,
                    "balance_before": 5000,
                    "balance_after": 2500,
                    "order_reference": "XMIN-NO-REF",
                    "eligible_items": [{"name": "Eligible A", "value": 12498}],
                    "excluded_items": [],
                    "displayed_max_redeemable_points": 2500,
                    "checkout_evidence_reference": None,
                    "checkout_evidence_sha256": valid_sha,
                },
                "checkout_evidence_reference is required",
            ),
            (
                "missing_checkout_evidence_sha256",
                {
                    "redeemed_points": 2500,
                    "balance_before": 5000,
                    "balance_after": 2500,
                    "order_reference": "XMIN-NO-SHA",
                    "eligible_items": [{"name": "Eligible A", "value": 12498}],
                    "excluded_items": [],
                    "displayed_max_redeemable_points": 2500,
                    "checkout_evidence_reference": "Offline screenshot no-sha",
                    "checkout_evidence_sha256": None,
                },
                "64-character hexadecimal SHA-256",
            ),
            (
                "malformed_checkout_evidence_sha256",
                {
                    "redeemed_points": 2500,
                    "balance_before": 5000,
                    "balance_after": 2500,
                    "order_reference": "XMIN-BAD-SHA",
                    "eligible_items": [{"name": "Eligible A", "value": 12498}],
                    "excluded_items": [],
                    "displayed_max_redeemable_points": 2500,
                    "checkout_evidence_reference": "Offline screenshot bad-sha",
                    "checkout_evidence_sha256": "deadbeef",
                },
                "64-character hexadecimal SHA-256",
            ),
            (
                "inline_data_uri_blocked_in_evidence_reference",
                {
                    "redeemed_points": 2500,
                    "balance_before": 5000,
                    "balance_after": 2500,
                    "order_reference": "XMIN-DATA-URI",
                    "eligible_items": [{"name": "Eligible A", "value": 12498}],
                    "excluded_items": [],
                    "displayed_max_redeemable_points": 2500,
                    "checkout_evidence_reference": "data:image/png;base64,AAAA",
                    "checkout_evidence_sha256": valid_sha,
                },
                "base64",
            ),
            (
                "missing_excluded_items_list",
                {
                    "redeemed_points": 2500,
                    "balance_before": 5000,
                    "balance_after": 2500,
                    "order_reference": "XMIN-NO-EXCL-LIST",
                    "eligible_items": [{"name": "Eligible A", "value": 12498}],
                    "excluded_items": None,
                    "displayed_max_redeemable_points": 2500,
                    "checkout_evidence_reference": "Offline screenshot no-excl",
                    "checkout_evidence_sha256": valid_sha,
                },
                "excluded_items must be a list",
            ),
            (
                "missing_displayed_max_redeemable_points",
                {
                    "redeemed_points": 2500,
                    "balance_before": 5000,
                    "balance_after": 2500,
                    "order_reference": "XMIN-NO-MAX",
                    "eligible_items": [{"name": "Eligible A", "value": 12498}],
                    "excluded_items": [],
                    "displayed_max_redeemable_points": None,
                    "checkout_evidence_reference": "Offline screenshot no-max",
                    "checkout_evidence_sha256": valid_sha,
                },
                "displayed_max_redeemable_points must be a non-negative integer",
            ),
            (
                "invalid_bool_displayed_max",
                {
                    "redeemed_points": 1,
                    "balance_before": 5000,
                    "balance_after": 4999,
                    "order_reference": "XMIN-BOOL-MAX",
                    "eligible_items": [{"name": "Accessory", "value": 1499}],
                    "excluded_items": [],
                    "displayed_max_redeemable_points": True,
                    "checkout_evidence_reference": "Offline screenshot bool",
                    "checkout_evidence_sha256": valid_sha,
                },
                "displayed_max_redeemable_points must be a non-negative integer",
            ),
            (
                "invalid_eligible_item_non_positive_value",
                {
                    "redeemed_points": 500,
                    "balance_before": 5000,
                    "balance_after": 4500,
                    "order_reference": "XMIN-BAD-VAL",
                    "eligible_items": [{"name": "Cable", "value": 0}],
                    "excluded_items": [],
                    "displayed_max_redeemable_points": 500,
                    "checkout_evidence_reference": "Offline screenshot bad-val",
                    "checkout_evidence_sha256": valid_sha,
                },
                "positive value",
            ),
        )
        for label, extra_kwargs, expected_regex in invalid_checkout_cases:
            with self.subTest(label=label):
                acct = copy.deepcopy(base_account)
                before = copy.deepcopy(acct)
                with self.assertRaisesRegex(ValueError, expected_regex):
                    ledger.record_redemption_transaction(
                        acct,
                        redeemed_on="2027-08-07",
                        source="Xiaomi checkout check",
                        **extra_kwargs,
                    )
                self.assertEqual(acct, before)

        # Persisted tampered/altered redemption lacking valid checkout_evidence_sha256 fails closed.
        tampered_acct = copy.deepcopy(base_account)
        ledger.record_redemption_transaction(
            tampered_acct,
            redeemed_on="2027-08-07",
            redeemed_points=2500,
            balance_before=5000,
            balance_after=2500,
            source="Verified checkout",
            order_reference="XMIN-TAMPER-1",
            eligible_items=[{"name": "Eligible A", "value": 8999}, {"name": "Eligible B", "value": 3499}],
            excluded_items=[{"name": "Excluded C", "value": 5999, "reason": "Excluded"}],
            displayed_max_redeemable_points=2500,
            checkout_evidence_reference="Offline receipt tamper-check",
            checkout_evidence_sha256=valid_sha,
            verified_post_redemption_lots=[{
                "credited_on": "2027-01-01",
                "expires_on": "2041-12-31",
                "remaining_points": 2500,
            }],
        )
        tampered_acct["mi_points_ledger"]["redemptions"][0]["checkout_evidence_sha256"] = "altered-not-sha256"
        tampered_budget = ledger.annual_claim_budget(tampered_acct, today="2027-08-08")
        self.assertFalse(tampered_budget["allowed"])
        self.assertEqual(tampered_budget["status"], "REDEMPTION_LEDGER_INVALID")
        self.assertTrue(ledger.has_unattributed_decrease_without_redemption(tampered_acct, today="2027-08-08"))

        # CLI & state helper reject altered screenshot files, missing evidence, and over-limit writes cleanly.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_path = root / "state.json"
            state_data = copy.deepcopy(base_account)
            state_data["last_known_points"] = 2500
            state_data["points_updated_utc"] = "2027-08-07T04:00:00Z"
            disk_payload = {"accounts": {"2": state_data}}
            state_path.write_text(json.dumps(disk_payload, indent=2) + "\n", encoding="utf-8")
            raw_before = state_path.read_text(encoding="utf-8")

            receipt_file = root / "checkout_screenshot.png"
            receipt_file.write_bytes(b"actual-checkout-screenshot-bytes")
            wrong_sha = hashlib.sha256(b"different-altered-bytes").hexdigest()

            with self.assertRaisesRegex(ValueError, "evidence may have been altered"):
                record_redemption_in_state_file(
                    state_path,
                    account_id=2,
                    redeemed_on="2027-08-07",
                    redeemed_points=2500,
                    balance_before=5000,
                    balance_after=2500,
                    source="Altered screenshot check",
                    order_reference="XMIN-CLI-ALTERED",
                    eligible_items=[{"name": "Product A", "value": 8999}, {"name": "Product B", "value": 3499}],
                    excluded_items=[{"name": "Excluded C", "value": 5999, "reason": "Excluded"}],
                    displayed_max_redeemable_points=2500,
                    checkout_evidence_reference="Offline receipt screenshot",
                    checkout_evidence_sha256=wrong_sha,
                    checkout_evidence_file=receipt_file,
                    as_of_date=date(2027, 8, 7),
                    apply=True,
                )
            self.assertEqual(state_path.read_text(encoding="utf-8"), raw_before)
            self.assertEqual(list(root.glob("*.pre-redemption.*.bak")), [])

            with self.assertRaisesRegex(ValueError, "exceeds Xiaomi checkout's displayed_max_redeemable_points"):
                record_redemption_in_state_file(
                    state_path,
                    account_id=2,
                    redeemed_on="2027-08-07",
                    redeemed_points=2500,
                    balance_before=5000,
                    balance_after=2500,
                    source="Over limit CLI check",
                    order_reference="XMIN-CLI-OVER",
                    eligible_items=[{"name": "Product A", "value": 8999}, {"name": "Product B", "value": 3499}],
                    excluded_items=[],
                    displayed_max_redeemable_points=2000,
                    checkout_evidence_reference="Offline receipt over-limit",
                    checkout_evidence_file=receipt_file,
                    as_of_date=date(2027, 8, 7),
                    apply=True,
                )
            self.assertEqual(state_path.read_text(encoding="utf-8"), raw_before)
            self.assertEqual(list(root.glob("*.pre-redemption.*.bak")), [])

            # CLI argv fails cleanly if neither --checkout-evidence-file nor --checkout-evidence-sha256 is given.
            eligible_path = root / "eligible.json"
            eligible_path.write_text(
                json.dumps([{"name": "Product A", "value": 8999}, {"name": "Product B", "value": 3499}]),
                encoding="utf-8",
            )
            with self.assertRaises(SystemExit) as sys_err:
                record_redemption_cli_main([
                    "--state-file", str(state_path),
                    "--account-id", "2",
                    "--redeemed-on", "2027-08-07",
                    "--redeemed-points", "2500",
                    "--balance-before", "5000",
                    "--balance-after", "2500",
                    "--order-reference", "XMIN-CLI-NOSHA",
                    "--eligible-items-json", str(eligible_path),
                    "--no-excluded-items",
                    "--displayed-max-redeemable-points", "2500",
                    "--checkout-evidence-reference", "Offline receipt missing sha",
                    "--source", "Missing evidence sha256",
                ])
            self.assertNotEqual(sys_err.exception.code, 0)
            self.assertEqual(state_path.read_text(encoding="utf-8"), raw_before)

    def test_persistent_redemption_apply_requires_verifiable_evidence_file(self):
        from datetime import datetime, timezone
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_path = root / "state.json"
            eligible_path = root / "eligible.json"
            excluded_path = root / "excluded.json"
            lots_path = root / "lots.json"
            now_ist_day = datetime.now(ledger._IST).date().isoformat()

            eligible_payload = [
                {"name": "Xiaomi Eligible Product A", "value": 8999},
                {"name": "Xiaomi Eligible Product B", "value": 3499},
            ]
            excluded_payload = [
                {"name": "Xiaomi Excluded Product C", "value": 5999, "reason": "Excluded category"}
            ]
            lots_payload = [{
                "credited_on": now_ist_day,
                "expires_on": "2041-12-31",
                "remaining_points": 2500,
            }]
            eligible_path.write_text(json.dumps(eligible_payload), encoding="utf-8")
            excluded_path.write_text(json.dumps(excluded_payload), encoding="utf-8")
            lots_path.write_text(json.dumps(lots_payload), encoding="utf-8")

            base_state = {
                "accounts": {
                    "2": {
                        "label": "KIRTAN",
                        "last_known_points": 5000,
                        "points_updated_utc": datetime.now(timezone.utc).isoformat(),
                    }
                }
            }
            ledger.reconcile_calendar_year(
                base_state["accounts"]["2"],
                year=int(now_ist_day[:4]),
                credited_points_before_tracking=5000,
                reconciled_through=now_ist_day,
                source="Owner verified pre-redemption gross credits",
                current_balance_points=5000,
                verified_point_lots=[{
                    "credited_on": now_ist_day,
                    "expires_on": "2041-12-31",
                    "remaining_points": 5000,
                }],
            )
            # Simulate post-redemption diagnostic snapshot saved at 2,500.
            base_state["accounts"]["2"]["last_known_points"] = 2500
            state_path.write_text(json.dumps(base_state, indent=2) + "\n", encoding="utf-8")
            original_raw = state_path.read_text(encoding="utf-8")

            manual_sha = hashlib.sha256(b"manual-only-unverified-digest").hexdigest()

            # 1. Dry run without an evidence file still works using a manual digest and makes no writes.
            dry_rc = record_redemption_cli_main([
                "--state-file", str(state_path),
                "--account-id", "2",
                "--redeemed-on", now_ist_day,
                "--redeemed-points", "2500",
                "--balance-before", "5000",
                "--balance-after", "2500",
                "--order-reference", "XMIN-DRY-MANUAL-SHA",
                "--eligible-items-json", str(eligible_path),
                "--excluded-items-json", str(excluded_path),
                "--displayed-max-redeemable-points", "2500",
                "--checkout-evidence-reference", "Dry-run offline screenshot",
                "--checkout-evidence-sha256", manual_sha,
                "--source", "Dry-run manual digest check",
            ])
            self.assertEqual(dry_rc, 0)
            self.assertEqual(state_path.read_text(encoding="utf-8"), original_raw)

            # 2. Apply without --checkout-evidence-file is rejected (manual digest cannot substitute).
            with self.assertRaisesRegex(ValueError, "requires --checkout-evidence-file"):
                record_redemption_in_state_file(
                    state_path,
                    account_id=2,
                    redeemed_on=now_ist_day,
                    redeemed_points=2500,
                    balance_before=5000,
                    balance_after=2500,
                    source="Apply without file check",
                    order_reference="XMIN-NO-FILE-APPLY",
                    eligible_items=eligible_payload,
                    excluded_items=excluded_payload,
                    displayed_max_redeemable_points=2500,
                    checkout_evidence_reference="Offline receipt without file",
                    checkout_evidence_sha256=manual_sha,
                    checkout_evidence_file=None,
                    apply=True,
                )
            self.assertEqual(state_path.read_text(encoding="utf-8"), original_raw)
            self.assertEqual(list(root.glob("*.pre-redemption.*.bak")), [])

            with self.assertRaises(SystemExit) as no_file_cli_err:
                record_redemption_cli_main([
                    "--state-file", str(state_path),
                    "--account-id", "2",
                    "--redeemed-on", now_ist_day,
                    "--redeemed-points", "2500",
                    "--balance-before", "5000",
                    "--balance-after", "2500",
                    "--order-reference", "XMIN-NO-FILE-CLI",
                    "--eligible-items-json", str(eligible_path),
                    "--excluded-items-json", str(excluded_path),
                    "--displayed-max-redeemable-points", "2500",
                    "--checkout-evidence-reference", "Offline receipt without file",
                    "--checkout-evidence-sha256", manual_sha,
                    "--source", "Apply without file CLI",
                    "--apply",
                ])
            self.assertNotEqual(no_file_cli_err.exception.code, 0)
            self.assertEqual(state_path.read_text(encoding="utf-8"), original_raw)

            # 3. Apply with missing or unreadable file is rejected before any write.
            missing_file = root / "does_not_exist.png"
            with self.assertRaisesRegex(ValueError, "not found"):
                record_redemption_in_state_file(
                    state_path,
                    account_id=2,
                    redeemed_on=now_ist_day,
                    redeemed_points=2500,
                    balance_before=5000,
                    balance_after=2500,
                    source="Missing file check",
                    order_reference="XMIN-MISSING-FILE",
                    eligible_items=eligible_payload,
                    excluded_items=excluded_payload,
                    displayed_max_redeemable_points=2500,
                    checkout_evidence_reference="Missing screenshot",
                    checkout_evidence_file=missing_file,
                    apply=True,
                )
            self.assertEqual(state_path.read_text(encoding="utf-8"), original_raw)

            receipt_file = root / "checkout_evidence.png"
            receipt_file.write_bytes(b"real-xiaomi-checkout-receipt-8999-3499-excl-5999")
            orig_read_bytes = Path.read_bytes

            def fail_unreadable(self_path: Path) -> bytes:
                if self_path == receipt_file:
                    raise PermissionError("Permission denied")
                return orig_read_bytes(self_path)

            with patch.object(Path, "read_bytes", autospec=True, side_effect=fail_unreadable):
                with self.assertRaisesRegex(ValueError, "not readable"):
                    record_redemption_in_state_file(
                        state_path,
                        account_id=2,
                        redeemed_on=now_ist_day,
                        redeemed_points=2500,
                        balance_before=5000,
                        balance_after=2500,
                        source="Unreadable file check",
                        order_reference="XMIN-UNREADABLE",
                        eligible_items=eligible_payload,
                        excluded_items=excluded_payload,
                        displayed_max_redeemable_points=2500,
                        checkout_evidence_reference="Unreadable screenshot",
                        checkout_evidence_file=receipt_file,
                        apply=True,
                    )
            self.assertEqual(state_path.read_text(encoding="utf-8"), original_raw)

            # 4. Supplied mismatching digest against valid file is rejected before any write.
            mismatch_sha = hashlib.sha256(b"completely-different-receipt").hexdigest()
            with self.assertRaisesRegex(ValueError, "does not match"):
                record_redemption_in_state_file(
                    state_path,
                    account_id=2,
                    redeemed_on=now_ist_day,
                    redeemed_points=2500,
                    balance_before=5000,
                    balance_after=2500,
                    source="Mismatched digest check",
                    order_reference="XMIN-MISMATCH-SHA",
                    eligible_items=eligible_payload,
                    excluded_items=excluded_payload,
                    displayed_max_redeemable_points=2500,
                    checkout_evidence_reference="Offline receipt mismatch",
                    checkout_evidence_sha256=mismatch_sha,
                    checkout_evidence_file=receipt_file,
                    apply=True,
                )
            self.assertEqual(state_path.read_text(encoding="utf-8"), original_raw)
            self.assertEqual(list(root.glob("*.pre-redemption.*.bak")), [])

            # 5. Apply with a valid file calculates and persists the digest, evidence ref, order ref, backup, and gross credits.
            real_sha = hashlib.sha256(receipt_file.read_bytes()).hexdigest()
            apply_rc = record_redemption_cli_main([
                "--state-file", str(state_path),
                "--account-id", "2",
                "--redeemed-on", now_ist_day,
                "--redeemed-points", "2500",
                "--balance-before", "5000",
                "--balance-after", "2500",
                "--order-reference", "XMIN-REAL-ORDER-2500",
                "--eligible-items-json", str(eligible_path),
                "--excluded-items-json", str(excluded_path),
                "--displayed-max-redeemable-points", "2500",
                "--checkout-evidence-reference", "Offline receipt checkout_evidence.png (private)",
                "--checkout-evidence-file", str(receipt_file),
                "--point-lots-json", str(lots_path),
                "--confirm-point-lots-reconciled",
                "--source", "Verified checkout screenshot on Xiaomi India",
                "--apply",
            ])
            self.assertEqual(apply_rc, 0)
            saved_state = json.loads(state_path.read_text(encoding="utf-8"))
            acct2 = saved_state["accounts"]["2"]
            rdm_entry = acct2["mi_points_ledger"]["redemptions"][0]
            self.assertEqual(rdm_entry["order_reference"], "XMIN-REAL-ORDER-2500")
            self.assertEqual(
                rdm_entry["checkout_evidence_reference"],
                "Offline receipt checkout_evidence.png (private)",
            )
            self.assertEqual(rdm_entry["checkout_evidence_sha256"], real_sha)
            self.assertEqual(
                acct2["mi_points_ledger"]["calendar_years"][now_ist_day[:4]]["baseline_credited_points"],
                5000,
            )
            backups = list(root.glob("*.pre-redemption.*.bak"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_text(encoding="utf-8"), original_raw)
            self.assertTrue(ledger.verify_redemption_checkout_evidence_file(rdm_entry, receipt_file))

            # 6. Changing the evidence file afterwards is detected immediately and fails re-validation.
            receipt_file.write_bytes(b"real-xiaomi-checkout-receipt-8999-3499-excl-5999-MODIFIED")
            self.assertFalse(ledger.verify_redemption_checkout_evidence_file(rdm_entry, receipt_file))
            saved_before_changed = state_path.read_text(encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "does not match"):
                record_redemption_in_state_file(
                    state_path,
                    account_id=2,
                    redeemed_on=now_ist_day,
                    redeemed_points=2500,
                    balance_before=5000,
                    balance_after=2500,
                    source="Changed file re-check",
                    order_reference="XMIN-REAL-ORDER-2500",
                    eligible_items=eligible_payload,
                    excluded_items=excluded_payload,
                    displayed_max_redeemable_points=2500,
                    checkout_evidence_reference="Offline receipt checkout_evidence.png (private)",
                    checkout_evidence_sha256=real_sha,
                    checkout_evidence_file=receipt_file,
                    apply=True,
                )
            self.assertEqual(state_path.read_text(encoding="utf-8"), saved_before_changed)

    def test_adjustment_cli_cancellation_restoration_dry_run_apply_partial_and_atomicity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_path = root / "multi_account_state.json"
            from datetime import datetime
            now_ist_dt = datetime.now(ledger._IST)
            today_iso = now_ist_dt.date().isoformat()
            past_year = now_ist_dt.date().year

            acct = {"last_known_points": 5000}
            ledger.reconcile_calendar_year(
                acct,
                year=past_year,
                credited_points_before_tracking=5000,
                reconciled_through=f"{past_year}-01-01",
                source="Cycle 1 earned 5000",
                current_balance_points=5000,
                verified_point_lots=[{
                    "credited_on": f"{past_year}-01-01",
                    "expires_on": f"{past_year + 2}-12-31",
                    "remaining_points": 5000,
                }],
            )
            ledger.record_redemption_transaction(
                acct,
                redeemed_on=f"{past_year}-01-05",
                redeemed_points=2500,
                balance_before=5000,
                balance_after=2500,
                transaction_id="rdm-cancel-orig",
                source="Xiaomi mixed cart order",
                **sample_checkout_evidence("XMIN-CNL-ORIG", max_points=2500),
                verified_post_redemption_lots=[{
                    "credited_on": f"{past_year}-01-01",
                    "expires_on": f"{past_year + 2}-12-31",
                    "remaining_points": 2500,
                }],
            )
            # First partial restoration: 2500 -> 3500; wallet reflects fresh 3500 today.
            acct["last_known_points"] = 3500
            acct["points_updated_utc"] = now_ist_dt.isoformat(timespec="seconds")
            state_path.write_text(
                json.dumps({"accounts": {"2": acct}}, indent=2) + "\n",
                encoding="utf-8",
            )
            original_raw = state_path.read_text(encoding="utf-8")

            lots_3500 = root / "lots_3500.json"
            lots_3500.write_text(
                json.dumps([{
                    "credited_on": f"{past_year}-01-01",
                    "expires_on": f"{past_year + 2}-12-31",
                    "remaining_points": 3500,
                }]),
                encoding="utf-8",
            )

            # Dry run by default: succeeds without changing file or creating backup.
            dry_rc = record_adjustment_cli_main([
                "cancellation",
                "--state-file", str(state_path),
                "--account-id", "2",
                "--cancelled-on", today_iso,
                "--original-transaction-id", "rdm-cancel-orig",
                "--cancellation-id", "cnl-part-1",
                "--restored-points", "1000",
                "--balance-before", "2500",
                "--balance-after", "3500",
                "--source", "Xiaomi partial refund confirmation",
                "--point-lots-json", str(lots_3500),
                "--confirm-point-lots-reconciled",
            ])
            self.assertEqual(dry_rc, 0)
            self.assertEqual(state_path.read_text(encoding="utf-8"), original_raw)
            self.assertEqual(list(root.glob("*.pre-cancellation.*.bak")), [])

            # Validation errors must leave state and directory untouched even when apply=True.
            for bad_kwargs in (
                {"original_transaction_id": "nonexistent-rdm", "cancellation_id": "cnl-bad-1"},
                {"cancelled_on": f"{past_year}-01-02", "cancellation_id": "cnl-bad-2"},
                {"restored_points": 1200, "cancellation_id": "cnl-bad-3"},
                {"restored_points": 2600, "balance_after": 5100, "cancellation_id": "cnl-bad-4"},
                {
                    "cancellation_id": "cnl-bad-5",
                    "verified_post_cancellation_lots": [{"credited_on": f"{past_year}-01-01", "expires_on": f"{past_year + 2}-12-31", "remaining_points": 999}],
                    "confirm_point_lots_reconciled": True,
                },
            ):
                params = {
                    "account_id": 2,
                    "cancelled_on": today_iso,
                    "original_transaction_id": "rdm-cancel-orig",
                    "cancellation_id": "cnl-default",
                    "restored_points": 1000,
                    "balance_before": 2500,
                    "balance_after": 3500,
                    "source": "Invalid test",
                    "as_of_date": now_ist_dt.date(),
                    "apply": True,
                }
                params.update(bad_kwargs)
                with self.assertRaises(ValueError):
                    record_cancellation_in_state_file(state_path, **params)
                self.assertEqual(state_path.read_text(encoding="utf-8"), original_raw)
                self.assertEqual(list(root.glob("*.pre-cancellation.*.bak")), [])

            # Concurrency SHA-256 guard aborts cleanly without overwriting external modification.
            def mutate_concurrently(path: Path) -> None:
                data = json.loads(path.read_text(encoding="utf-8"))
                data["concurrent_marker"] = True
                path.write_text(json.dumps(data), encoding="utf-8")

            with self.assertRaisesRegex(RuntimeError, "changed concurrently"):
                record_cancellation_in_state_file(
                    state_path,
                    account_id=2,
                    cancelled_on=today_iso,
                    original_transaction_id="rdm-cancel-orig",
                    cancellation_id="cnl-part-1",
                    restored_points=1000,
                    balance_before=2500,
                    balance_after=3500,
                    source="Concurrency abort check",
                    verified_post_cancellation_lots=json.loads(lots_3500.read_text(encoding="utf-8")),
                    confirm_point_lots_reconciled=True,
                    as_of_date=now_ist_dt.date(),
                    apply=True,
                    _before_replace_hook=mutate_concurrently,
                )
            # Clean up marker back to original_raw and proceed with clean apply.
            state_path.write_text(original_raw, encoding="utf-8")

            apply_rc = record_adjustment_cli_main([
                "cancellation",
                "--state-file", str(state_path),
                "--account-id", "2",
                "--cancelled-on", today_iso,
                "--cancelled-at", now_ist_dt.isoformat(timespec="seconds"),
                "--original-transaction-id", "rdm-cancel-orig",
                "--cancellation-id", "cnl-part-1",
                "--restored-points", "1000",
                "--balance-before", "2500",
                "--balance-after", "3500",
                "--source", "Xiaomi partial refund confirmation",
                "--point-lots-json", str(lots_3500),
                "--confirm-point-lots-reconciled",
                "--apply",
            ])
            self.assertEqual(apply_rc, 0)
            self.assertEqual(len(list(root.glob("*.pre-cancellation.*.bak"))), 1)

            # Duplicate identical cancellation is idempotent (no new backup/write).
            dup_res = record_cancellation_in_state_file(
                state_path,
                account_id=2,
                cancelled_on=today_iso,
                cancelled_at=now_ist_dt.isoformat(timespec="seconds"),
                original_transaction_id="rdm-cancel-orig",
                cancellation_id="cnl-part-1",
                restored_points=1000,
                balance_before=2500,
                balance_after=3500,
                source="Xiaomi partial refund confirmation",
                as_of_date=now_ist_dt.date(),
                apply=True,
            )
            self.assertFalse(dup_res["recorded"])
            self.assertEqual(dup_res["reason"], "duplicate_cancellation")
            self.assertEqual(len(list(root.glob("*.pre-cancellation.*.bak"))), 1)

            # Conflicting duplicate ID fails atomically.
            with self.assertRaisesRegex(ValueError, "Conflicting cancellation ID"):
                record_cancellation_in_state_file(
                    state_path,
                    account_id=2,
                    cancelled_on=today_iso,
                    original_transaction_id="rdm-cancel-orig",
                    cancellation_id="cnl-part-1",
                    restored_points=1000,
                    balance_before=2500,
                    balance_after=3500,
                    source="Different conflicting source",
                    as_of_date=now_ist_dt.date(),
                    apply=True,
                )

            # Remaining uncancelled = 1500. Trying to restore 1600 fails cleanly.
            saved_state = json.loads(state_path.read_text(encoding="utf-8"))
            saved_state["accounts"]["2"]["last_known_points"] = 5000
            saved_state["accounts"]["2"]["points_updated_utc"] = now_ist_dt.isoformat(timespec="seconds")
            state_path.write_text(json.dumps(saved_state, indent=2) + "\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "cannot exceed remaining uncancelled"):
                record_cancellation_in_state_file(
                    state_path,
                    account_id=2,
                    cancelled_on=today_iso,
                    original_transaction_id="rdm-cancel-orig",
                    cancellation_id="cnl-over-second",
                    restored_points=1600,
                    balance_before=3400,
                    balance_after=5000,
                    source="Excess second cancellation",
                    as_of_date=now_ist_dt.date(),
                    apply=True,
                )

            # Valid second partial cancellation of 1500 (3500 -> 5000) restores remaining uncancelled exact balance & preserves 5,000 gross credits.
            ok2 = record_cancellation_in_state_file(
                state_path,
                account_id=2,
                cancelled_on=today_iso,
                original_transaction_id="rdm-cancel-orig",
                cancellation_id="cnl-part-2",
                restored_points=1500,
                balance_before=3500,
                balance_after=5000,
                source="Second Xiaomi partial refund",
                verified_post_cancellation_lots=[{
                    "credited_on": f"{past_year}-01-01",
                    "expires_on": f"{past_year + 2}-12-31",
                    "remaining_points": 5000,
                }],
                confirm_point_lots_reconciled=True,
                as_of_date=now_ist_dt.date(),
                apply=True,
            )
            self.assertTrue(ok2["recorded"])
            self.assertEqual(ok2["verified_net_redeemed_points"], 0)
            final_state = json.loads(state_path.read_text(encoding="utf-8"))
            final_acct = final_state["accounts"]["2"]
            self.assertEqual(
                final_acct["mi_points_ledger"]["calendar_years"][str(past_year)]["baseline_credited_points"],
                5000,
            )
            self.assertEqual(final_acct["mi_points_ledger"]["events"], [])

    def test_adjustment_cli_expiry_exact_evidence_and_unreconciled_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_path = root / "multi_account_state.json"
            from datetime import datetime
            now_ist_dt = datetime.now(ledger._IST)
            today_iso = now_ist_dt.date().isoformat()
            past_year = now_ist_dt.date().year

            acct = {"last_known_points": 5000}
            ledger.reconcile_calendar_year(
                acct,
                year=past_year,
                credited_points_before_tracking=5000,
                reconciled_through=f"{past_year}-01-01",
                source="Cycle 1 earned 5000",
                current_balance_points=5000,
                verified_point_lots=[{
                    "credited_on": f"{past_year}-01-01",
                    "expires_on": f"{past_year + 2}-12-31",
                    "remaining_points": 5000,
                }],
            )
            acct["last_known_points"] = 4500
            acct["points_updated_utc"] = now_ist_dt.isoformat(timespec="seconds")
            state_path.write_text(
                json.dumps({"accounts": {"2": acct}}, indent=2) + "\n",
                encoding="utf-8",
            )
            original_raw = state_path.read_text(encoding="utf-8")

            # Must NEVER infer expiry merely because an estimated expiry date has passed.
            with self.assertRaisesRegex(ValueError, "estimated expiry date elapsed"):
                record_expiry_in_state_file(
                    state_path,
                    account_id=2,
                    expired_on=today_iso,
                    expiry_id="exp-estimated-only",
                    expired_points=500,
                    balance_before=5000,
                    balance_after=4500,
                    source="Inferred passed anniversary estimate",
                    expiry_evidence_basis="estimated_date_elapsed",
                    as_of_date=now_ist_dt.date(),
                    apply=True,
                )
            self.assertEqual(state_path.read_text(encoding="utf-8"), original_raw)

            # Applying without --point-lots-json preserves event cleanly and keeps point_lots_reconciled=False.
            rc = record_adjustment_cli_main([
                "expiry",
                "--state-file", str(state_path),
                "--account-id", "2",
                "--expired-on", today_iso,
                "--expiry-id", "exp-exact-500",
                "--expired-points", "500",
                "--balance-before", "5000",
                "--balance-after", "4500",
                "--expiry-evidence-basis", "exact_xiaomi_record",
                "--source", "Xiaomi Mi Points expiry statement",
                "--apply",
            ])
            self.assertEqual(rc, 0)
            self.assertEqual(len(list(root.glob("*.pre-expiry.*.bak"))), 1)
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            saved_acct = saved["accounts"]["2"]
            self.assertFalse(saved_acct["mi_points_ledger"]["point_lots_reconciled"])
            self.assertEqual(
                ledger.annual_claim_budget(saved_acct, today=today_iso)["status"],
                "POINT_LOTS_UNRECONCILED",
            )
            self.assertFalse(
                ledger.projected_valid_point_balance(saved_acct, as_of=today_iso)["verified"]
            )
            self.assertEqual(saved_acct["mi_points_ledger"]["expirations"][0]["expiry_evidence_basis"], "exact_xiaomi_record")

            # Idempotent replay + conflicting duplicate rejection.
            replay = record_expiry_in_state_file(
                state_path,
                account_id=2,
                expired_on=today_iso,
                expiry_id="exp-exact-500",
                expired_points=500,
                balance_before=5000,
                balance_after=4500,
                source="Xiaomi Mi Points expiry statement",
                expiry_evidence_basis="exact_xiaomi_record",
                as_of_date=now_ist_dt.date(),
                apply=True,
            )
            self.assertFalse(replay["recorded"])
            self.assertEqual(replay["reason"], "duplicate_expiry")
            with self.assertRaisesRegex(ValueError, "Conflicting expiry ID"):
                record_expiry_in_state_file(
                    state_path,
                    account_id=2,
                    expired_on=today_iso,
                    expiry_id="exp-exact-500",
                    expired_points=400,
                    balance_before=4900,
                    balance_after=4500,
                    source="Tampered duplicate",
                    expiry_evidence_basis="exact_xiaomi_record",
                    as_of_date=now_ist_dt.date(),
                    apply=True,
                )

            # Second exact expiry with verified exact remaining lots totaling balance_after succeeds and never reopens capacity.
            saved_acct["last_known_points"] = 4000
            state_path.write_text(json.dumps(saved, indent=2) + "\n", encoding="utf-8")
            lots_4000 = root / "lots_4000.json"
            lots_4000.write_text(
                json.dumps([
                    {"credited_on": f"{past_year}-01-01", "expires_on": f"{past_year + 2}-12-31", "remaining_points": 3000},
                    {"credited_on": f"{past_year}-01-02", "remaining_points": 1000},
                ]),
                encoding="utf-8",
            )
            rc2 = record_adjustment_cli_main([
                "expiry",
                "--state-file", str(state_path),
                "--account-id", "2",
                "--expired-on", today_iso,
                "--expiry-id", "exp-exact-next-500",
                "--expired-points", "500",
                "--balance-before", "4500",
                "--balance-after", "4000",
                "--expiry-evidence-basis", "exact_xiaomi_record",
                "--source", "Second exact Xiaomi expiry statement",
                "--point-lots-json", str(lots_4000),
                "--confirm-point-lots-reconciled",
                "--apply",
            ])
            self.assertEqual(rc2, 0)
            after_all = json.loads(state_path.read_text(encoding="utf-8"))["accounts"]["2"]
            proj = ledger.projected_valid_point_balance(after_all, as_of=today_iso)
            self.assertTrue(proj["verified"])
            self.assertEqual(proj["exact_expiry_lot_count"], 1)
            self.assertEqual(proj["estimate_based_lot_count"], 1)
            self.assertEqual(proj["expiry_confidence"], "MIXED_EXACT_AND_ESTIMATED")
            budget = ledger.annual_claim_budget(after_all, today=today_iso)
            self.assertFalse(budget["allowed"])
            self.assertEqual(budget["gross_calendar_year_credits"], 5000)
            self.assertEqual(budget["verified_net_redeemed_points"], 0)
            self.assertEqual(budget["verified_expired_points"], 1000)
            self.assertEqual(budget["remaining_annual_headroom"], 0)

    def test_phase3_audit_combined_cycles_order_ref_uniqueness_and_immutable_gross_credits(self):
        # Combined same-year lifecycle:
        # 1. Start Cycle 1 at 5,000 gross & 5,000 balance.
        # 2. 500 points expire (5000 -> 4500): gross remains 5,000, expiry reopens 0 earning capacity.
        # 3. Partial redemption of 2,500 (4500 -> 2000): gross remains 5,000; net redeemed = 2,500.
        # 4. Partial cancellation of 500 (2000 -> 2500): gross remains 5,000; net redeemed drops to 2,000.
        # 5. Effective allowance = 5,000 + 2,000 = 7,000 -> remaining earning headroom is 2,000,
        #    even though remaining wallet space below 5,000 is 2,500 (500 expired stay closed).
        acct = {"last_known_points": 5000}
        ledger.reconcile_calendar_year(
            acct,
            year=2027,
            credited_points_before_tracking=5000,
            reconciled_through="2027-02-01",
            source="Cycle 1 earned 5,000",
            current_balance_points=5000,
            verified_point_lots=[{
                "credited_on": "2027-01-15",
                "expires_on": "2040-12-31",
                "remaining_points": 5000,
            }],
        )
        ledger.record_point_expiry_event(
            acct,
            expired_on="2027-03-01",
            expired_points=500,
            balance_before=5000,
            balance_after=4500,
            expiry_id="exp-audit-1",
            expiry_evidence_basis="exact_xiaomi_record",
            source="Exact expiry statement",
            verified_post_expiry_lots=[{
                "credited_on": "2027-01-15",
                "expires_on": "2040-12-31",
                "remaining_points": 4500,
            }],
        )
        ledger.record_redemption_transaction(
            acct,
            redeemed_on="2027-04-01",
            redeemed_points=2500,
            balance_before=4500,
            balance_after=2000,
            transaction_id="rdm-audit-1",
            source="Xiaomi mixed cart",
            **sample_checkout_evidence("XMIN-AUDIT-ORDER-1", max_points=2500),
            verified_post_redemption_lots=[{
                "credited_on": "2027-01-15",
                "expires_on": "2040-12-31",
                "remaining_points": 2000,
            }],
        )
        # Distinct transaction_id reusing the same order_reference must fail atomically.
        before_dup_order = copy.deepcopy(acct)
        with self.assertRaisesRegex(ValueError, "order_reference"):
            ledger.record_redemption_transaction(
                acct,
                redeemed_on="2027-04-02",
                redeemed_points=1000,
                balance_before=2000,
                balance_after=1000,
                transaction_id="rdm-audit-different-tx",
                source="Duplicate order reference check",
                **sample_checkout_evidence("XMIN-AUDIT-ORDER-1", max_points=2500),
            )
        self.assertEqual(acct, before_dup_order)

        ledger.record_redemption_cancellation(
            acct,
            cancelled_on="2027-04-05",
            original_transaction_id="rdm-audit-1",
            restored_points=500,
            balance_before=2000,
            balance_after=2500,
            cancellation_id="cnl-audit-500",
            source="Partial order item refund",
            verified_post_cancellation_lots=[{
                "credited_on": "2027-01-15",
                "expires_on": "2040-12-31",
                "remaining_points": 2500,
            }],
        )
        budget = ledger.annual_claim_budget(acct, today="2027-04-06", required_credit_points=10)
        self.assertTrue(budget["allowed"])
        self.assertEqual(budget["gross_calendar_year_credits"], 5000)
        self.assertEqual(budget["verified_redeemed_points"], 2500)
        self.assertEqual(budget["verified_cancelled_points"], 500)
        self.assertEqual(budget["verified_net_redeemed_points"], 2000)
        self.assertEqual(budget["verified_expired_points"], 500)
        self.assertEqual(budget["remaining_wallet_capacity"], 2500)
        self.assertEqual(budget["allowance_headroom"], 2000)
        self.assertEqual(budget["remaining_annual_headroom"], 2000)

        # Earn 2,000 points -> gross = 7,000 (immutable across wallet drops/unattributed adjustments).
        bal = 2500
        for idx in range(20):
            day_str = f"2027-05-{idx + 1:02d}"
            ledger.record_verified_daily_fire_credit(
                acct,
                credited_on=day_str,
                before_points=bal,
                after_points=bal + 10,
                result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
                expected_credit_points=10,
            )
            bal += 10
        # 200 added; reach 2000 via weekly cycles or reconcile cumulative gross = 7,000.
        ledger.record_unattributed_balance_change(
            acct, observed_on="2027-06-01", delta_points=-200, reason="Unexplained drop"
        )
        # Reconcile cannot lower baseline or invent credits; point lots without owner evidence stay blocked.
        after_drop = ledger.annual_claim_budget(acct, today="2027-06-02", required_credit_points=10)
        self.assertFalse(after_drop["allowed"])
        self.assertEqual(after_drop["status"], "POINT_LOTS_UNRECONCILED")
        self.assertTrue(ledger.has_unattributed_decrease_without_redemption(acct, today="2027-06-02"))
        # Gross tracked credits remain 5,000 baseline + 200 verified events = 5,200 intact.
        self.assertEqual(sum(ev["points"] for ev in acct["mi_points_ledger"]["events"]), 200)
        self.assertEqual(acct["mi_points_ledger"]["calendar_years"]["2027"]["baseline_credited_points"], 5000)

    def test_ledger_requires_exact_expiry_evidence_and_handles_legacy_entries_conservatively(self):
        acct = {"last_known_points": 5000}
        ledger.reconcile_calendar_year(
            acct,
            year=2027,
            credited_points_before_tracking=5000,
            reconciled_through="2027-02-01",
            source="Cycle 1 baseline",
            current_balance_points=5000,
            verified_point_lots=[{
                "credited_on": "2027-01-15",
                "expires_on": "2040-12-31",
                "remaining_points": 5000,
            }],
        )
        snapshot_before = copy.deepcopy(acct)

        # Missing/None or estimated-only expiry basis must fail before any state mutation.
        for bad_basis in (None, "", "estimated_date_elapsed", "assumed"):
            with self.assertRaises(ValueError):
                ledger.record_point_expiry_event(
                    acct,
                    expired_on="2027-03-01",
                    expired_points=500,
                    balance_before=5000,
                    balance_after=4500,
                    source="Missing or estimated expiry test",
                    expiry_evidence_basis=bad_basis,
                )
            self.assertEqual(acct, snapshot_before)

        # Legacy persisted expiry entries without expiry_evidence_basis='exact_xiaomi_record'
        # must be preserved intact, never counted as verified movements, and require owner reconciliation.
        legacy_entry = {
            "expiry_id": "exp-legacy-no-basis",
            "expired_on": "2027-03-01",
            "expired_points": 500,
            "balance_before": 5000,
            "balance_after": 4500,
            "source": "Legacy pre-evidence expiry row",
        }
        acct["mi_points_ledger"]["expirations"].append(copy.deepcopy(legacy_entry))
        acct["last_known_points"] = 4500
        acct["mi_points_ledger"]["verified_point_lots"] = [{
            "credited_on": "2027-01-15",
            "estimated_expires_on": "2040-12-31",
            "expiry_date_is_estimate": False,
            "remaining_points": 4500,
        }]
        acct["mi_points_ledger"]["point_lots_reconciled"] = True
        acct["last_balance_decrease"] = {
            "detected_at": "2027-03-01T10:00:00+05:30",
            "decrease_points": 500,
            "from_points": 5000,
            "to_points": 4500,
            "attributed_expiry_id": "exp-legacy-no-basis",
        }

        movements, err = ledger._verified_year_cycle_movements(
            acct["mi_points_ledger"], year=2027, through_date=date(2027, 3, 2)
        )
        self.assertIsNone(movements)
        self.assertEqual(err, "EXPIRATION_EVIDENCE_RECONCILIATION_REQUIRED")

        budget = ledger.annual_claim_budget(acct, today="2027-03-02", required_credit_points=10)
        self.assertFalse(budget["allowed"])
        self.assertEqual(budget["status"], "EXPIRATION_EVIDENCE_RECONCILIATION_REQUIRED")
        self.assertTrue(ledger.has_unattributed_decrease_without_redemption(acct, today="2027-03-02"))
        # Legacy record is preserved verbatim, not deleted or fabricated.
        self.assertEqual(acct["mi_points_ledger"]["expirations"], [legacy_entry])

    def test_automatic_calendar_year_rollover_jan1_credits_bonus_unattributed_and_leap_year(self):
        import json

        # 1. Tracking active before Jan 1 (with unknown 2026 history, unknown legacy lots,
        #    and even an unknown 2026 adjustment) rolls cleanly into 2027 without contaminating 2027:
        acct = {"last_known_points": 3200, "points_updated_utc": "2026-12-30T10:00:00Z"}
        ledger.ensure_account_ledger(acct, "2026-12-30")
        ledger.record_unattributed_balance_change(
            acct,
            observed_on="2026-12-31",
            delta_points=25,
            reason="Unknown Dec 31 credit in 2026",
        )
        acct["last_known_points"] = 3225
        self.assertEqual(acct["mi_points_ledger"]["legacy_annual_credits_status"], "UNKNOWN")
        self.assertEqual(acct["mi_points_ledger"]["legacy_point_lots_status"], "UNKNOWN")

        # Clean Jan 1 rollover:
        roll_2027 = ledger.ensure_account_ledger(acct, "2027-01-01")
        y2027 = roll_2027["calendar_years"]["2027"]
        self.assertTrue(y2027["baseline_verified"])
        self.assertEqual(y2027["baseline_credited_points"], 0)
        self.assertEqual(y2027["reconciled_through_date"], "2027-01-01")
        self.assertFalse(y2027["reconciliation_required"])
        # Previous-year unknown lots and 2026 baseline MUST remain unknown/unreconciled!
        self.assertFalse(roll_2027["point_lots_reconciled"])
        self.assertEqual(roll_2027["legacy_point_lots_status"], "UNKNOWN")
        self.assertFalse(roll_2027["calendar_years"]["2026"]["baseline_verified"])
        self.assertEqual(roll_2027["legacy_annual_credits_status"], "VERIFIED")

        # Verified Jan 1 Daily Fire (+10) + Jan 1 purchase/promotion bonus (+200): neither omitted nor double-counted!
        df_jan1 = ledger.record_verified_daily_fire_credit(
            acct,
            credited_on="2027-01-01",
            before_points=3225,
            after_points=3235,
            result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
            expected_credit_points=10,
        )
        self.assertTrue(df_jan1["recorded"])
        adj_jan1 = ledger.record_verified_credit_adjustment(
            acct,
            observed_on="2027-01-01",
            delta_points=200,
            attribution="purchase_credit",
            source="New Year order bonus",
            reference_id="NY-2027-200",
        )
        self.assertTrue(adj_jan1["recorded"])
        acct["last_known_points"] = 3435

        # Repeated ensure_account_ledger + JSON round-trip + repeated annual_claim_budget remain idempotent:
        for _ in range(3):
            acct = json.loads(json.dumps(acct))
            ledger.ensure_account_ledger(acct, "2027-01-01")
            b_jan1 = ledger.annual_claim_budget(acct, today="2027-01-01", required_credit_points=10)
            self.assertEqual(b_jan1["status"], "POINT_LOTS_UNRECONCILED")
            self.assertFalse(b_jan1["allowed"])
            self.assertTrue(b_jan1["daily_checkin_allowed"])
            self.assertEqual(b_jan1["legacy_annual_credits_status"], "VERIFIED")
            self.assertEqual(b_jan1["legacy_point_lots_status"], "UNKNOWN")
            self.assertEqual(b_jan1["baseline_credited_points"], 0)
            self.assertEqual(b_jan1["tracked_credited_points"], 210)
            self.assertEqual(b_jan1["gross_calendar_year_credits"], 210)
            self.assertEqual(b_jan1["allowance_headroom"], 4790)
            # Wallet remaining below 5,000 limit is 5,000 - 3,435 = 1,565 (< 4,790):
            self.assertEqual(b_jan1["remaining_annual_headroom"], 1565)

        # 2. Order invariance: if Jan 1 credits are recorded BEFORE explicit rollover check on 2027-01-01,
        #    same-day events are still counted ONCE cleanly (not omitted and not doubled):
        acct_pre_ev = {"last_known_points": 1000, "points_updated_utc": "2026-12-31T08:00:00Z"}
        ledger.ensure_account_ledger(acct_pre_ev, "2026-12-31")
        ledger.record_verified_daily_fire_credit(
            acct_pre_ev,
            credited_on="2027-01-01",
            before_points=1000,
            after_points=1110,
            result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
            expected_credit_points=110,
        )
        ledger.record_verified_credit_adjustment(
            acct_pre_ev,
            observed_on="2027-01-01",
            delta_points=90,
            attribution="promotional_credit",
            source="Jan 1 promo",
            reference_id="PROMO-JAN1-90",
        )
        acct_pre_ev["last_known_points"] = 1200
        b_pre = ledger.annual_claim_budget(acct_pre_ev, today="2027-01-02", required_credit_points=10)
        self.assertEqual(b_pre["gross_calendar_year_credits"], 200)
        self.assertEqual(b_pre["tracked_credited_points"], 200)
        self.assertEqual(b_pre["baseline_credited_points"], 0)
        self.assertEqual(b_pre["allowance_headroom"], 4800)

        # 3. Already-claimed account with unattributed positive movement keeps annual headroom UNKNOWN:
        acct_unattr = {"last_known_points": 2000, "points_updated_utc": "2026-12-31T10:00:00Z"}
        ledger.ensure_account_ledger(acct_unattr, "2026-12-31")
        ledger.record_unattributed_balance_change(
            acct_unattr,
            observed_on="2027-01-01",
            delta_points=10,
            reason="ALREADY_CLAIMED outside bot window on Jan 1",
        )
        acct_unattr["last_known_points"] = 2010
        ledger.ensure_account_ledger(acct_unattr, "2027-01-02")
        b_unattr = ledger.annual_claim_budget(acct_unattr, today="2027-01-02")
        self.assertFalse(b_unattr["allowed"])
        self.assertEqual(b_unattr["status"], "ANNUAL_CREDIT_RECONCILIATION_REQUIRED")
        self.assertIsNone(b_unattr["remaining_annual_headroom"])
        self.assertTrue(b_unattr["daily_checkin_allowed"])

        # 4. First observation AFTER Jan 1 with missing history keeps annual headroom UNKNOWN:
        acct_late = {"last_known_points": 2500, "points_updated_utc": "2027-01-05T04:00:00Z"}
        ledger.ensure_account_ledger(acct_late, "2027-01-05")
        b_late = ledger.annual_claim_budget(acct_late, today="2027-01-05")
        self.assertFalse(b_late["allowed"])
        self.assertEqual(b_late["status"], "ANNUAL_BASELINE_UNVERIFIED")
        self.assertIsNone(b_late["remaining_annual_headroom"])
        self.assertFalse(acct_late["mi_points_ledger"]["calendar_years"]["2027"]["baseline_verified"])

        # 5. Leap-year (2028) and Dec 31 -> Jan 1 year-boundary rollover + Feb 29 lot handling:
        ledger.ensure_account_ledger(acct, "2027-12-31")
        ledger.ensure_account_ledger(acct, "2028-01-01")
        self.assertTrue(acct["mi_points_ledger"]["calendar_years"]["2028"]["baseline_verified"])
        self.assertEqual(acct["mi_points_ledger"]["calendar_years"]["2028"]["baseline_credited_points"], 0)
        df_leap = ledger.record_verified_daily_fire_credit(
            acct,
            credited_on="2028-02-29",
            before_points=3435,
            after_points=3545,
            result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
            expected_credit_points=110,
        )
        self.assertTrue(df_leap["recorded"])
        self.assertEqual(df_leap["event"]["estimated_expires_on"], "2029-02-28")
        acct["last_known_points"] = 3545
        b_2028 = ledger.annual_claim_budget(acct, today="2028-03-01")
        self.assertEqual(b_2028["tracked_credited_points"], 110)
        self.assertEqual(b_2028["allowance_headroom"], 4890)
        self.assertEqual(b_2028["legacy_point_lots_status"], "UNKNOWN")
        # Roll forward again to 2029-01-01 cleanly:
        ledger.ensure_account_ledger(acct, "2029-01-01")
        b_2029 = ledger.annual_claim_budget(acct, today="2029-01-01")
        self.assertTrue(acct["mi_points_ledger"]["calendar_years"]["2029"]["baseline_verified"])
        self.assertEqual(b_2029["tracked_credited_points"], 0)
        self.assertEqual(b_2029["allowance_headroom"], 5000)

    def test_rollover_isolation_for_previous_year_invalid_records_vs_cross_year_integrity(self):
        import copy

        # 1. Valid previous-year records (2026) roll cleanly into 2027, preserving cross-year cancel math:
        acct_valid = {"last_known_points": 5000, "points_updated_utc": "2026-12-28T04:00:00Z"}
        ledger.ensure_account_ledger(acct_valid, "2026-12-20")
        ledger.record_redemption_transaction(
            acct_valid,
            redeemed_on="2026-12-28",
            redeemed_points=1000,
            balance_before=5000,
            balance_after=4000,
            source="Verified 2026 redemption",
            transaction_id="rdm-2026-valid",
            **sample_checkout_evidence("XMIN-2026-V", 1000),
        )
        acct_valid["last_known_points"] = 4000
        # Roll cleanly into 2027 and cancel 300 of that 2026 redemption on 2027-01-03:
        ledger.ensure_account_ledger(acct_valid, "2027-01-01")
        self.assertTrue(acct_valid["mi_points_ledger"]["calendar_years"]["2027"]["baseline_verified"])
        ledger.record_redemption_cancellation(
            acct_valid,
            cancelled_on="2027-01-03",
            original_transaction_id="rdm-2026-valid",
            restored_points=300,
            balance_before=4000,
            balance_after=4300,
            cancellation_id="cnl-2027-300",
            source="Cross-year partial cancel",
        )
        b_cross = ledger.annual_claim_budget(acct_valid, today="2027-01-03")
        self.assertEqual(b_cross["status"], "POINT_LOTS_UNRECONCILED")
        self.assertEqual(b_cross["legacy_annual_credits_status"], "VERIFIED")
        self.assertEqual(b_cross["gross_calendar_year_credits"], 0)
        # 2026 redemption does NOT expand 2027 annual cap (2027 gross_redeemed=0, effective_allowance=5000):
        self.assertEqual(b_cross["verified_redeemed_points"], 0)
        self.assertEqual(b_cross["remaining_annual_headroom"], 700)

        # 2. Isolated invalid/legacy previous-year (2026) redemption, 2026-only cancellation, and 2026
        #    unverified expiration must NOT unnecessarily block clean Jan 1, 2027 rollover:
        acct_isolated = {"last_known_points": 3000, "points_updated_utc": "2026-12-30T04:00:00Z"}
        ledger.ensure_account_ledger(acct_isolated, "2026-12-30")
        acct_isolated["mi_points_ledger"]["redemptions"].append({
            "transaction_id": "rdm-2026-legacy-incomplete",
            "redeemed_on": "2026-09-10",
            "redeemed_points": 500,
            "balance_before": 3500,
            "balance_after": 3000,
            "source": "Legacy pre-checkout record",
            # Missing checkout_evidence_sha256 / invalid fields
        })
        acct_isolated["mi_points_ledger"]["cancellations"].append({
            "cancellation_id": "cnl-2026-orphaned",
            "original_transaction_id": "rdm-2026-legacy-incomplete",
            "cancelled_on": "2026-09-12",
            "restored_points": -50,  # invalid 2026-only row
            "balance_before": 3000,
            "balance_after": 2950,
            "source": "Corrupt 2026-only cancel",
        })
        acct_isolated["mi_points_ledger"]["expirations"].append({
            "expiry_id": "exp-2026-legacy-no-basis",
            "expired_on": "2026-10-01",
            "expired_points": 200,
            "balance_before": 3200,
            "balance_after": 3000,
            "source": "Legacy 2026 expiry without exact_xiaomi_record",
        })
        ledger_2027 = ledger.ensure_account_ledger(acct_isolated, "2027-01-01")
        self.assertTrue(ledger_2027["calendar_years"]["2027"]["baseline_verified"])
        self.assertEqual(ledger_2027["calendar_years"]["2027"]["baseline_credited_points"], 0)
        self.assertFalse(ledger_2027["point_lots_reconciled"])
        self.assertEqual(ledger_2027["legacy_point_lots_status"], "UNKNOWN")
        b_iso = ledger.annual_claim_budget(acct_isolated, today="2027-01-01")
        self.assertEqual(b_iso["legacy_annual_credits_status"], "VERIFIED")
        self.assertEqual(b_iso["remaining_annual_headroom"], 2000)

        # 3. Cross-year integrity MUST FAIL CLOSED whenever a previous-year record affects 2027:
        # (a) Bad 2026 redemption referenced by a 2027 cancellation -> REDEMPTION_LEDGER_INVALID:
        acct_bad_cross = copy.deepcopy(acct_isolated)
        acct_bad_cross["mi_points_ledger"]["cancellations"] = [{
            "cancellation_id": "cnl-2027-bad-target",
            "original_transaction_id": "rdm-2026-legacy-incomplete",
            "cancelled_on": "2027-01-02",
            "restored_points": 100,
            "balance_before": 3000,
            "balance_after": 3100,
            "source": "2027 cancel on invalid 2026 redemption",
        }]
        acct_bad_cross["mi_points_ledger"].pop("calendar_years")
        acct_bad_cross["mi_points_ledger"]["calendar_years"] = {}
        ledger.ensure_account_ledger(acct_bad_cross, "2027-01-02")
        self.assertFalse(acct_bad_cross["mi_points_ledger"]["calendar_years"]["2027"]["baseline_verified"])
        b_bad_cross = ledger.annual_claim_budget(acct_bad_cross, today="2027-01-02")
        self.assertFalse(b_bad_cross["allowed"])
        self.assertEqual(b_bad_cross["status"], "ANNUAL_BASELINE_UNVERIFIED")
        self.assertIsNone(b_bad_cross["remaining_annual_headroom"])

        # (b) Valid 2026 redemption (1,000) + valid 2026 partial cancel (600) + 2027 excess cancel (500):
        #     total cancelled 1,100 > 1,000 MUST fail closed as CANCELLATION_LEDGER_INVALID!
        acct_excess_cross = copy.deepcopy(acct_valid)
        acct_excess_cross["mi_points_ledger"]["cancellations"][0]["restored_points"] = 600
        acct_excess_cross["mi_points_ledger"]["cancellations"][0]["cancelled_on"] = "2026-12-29"
        acct_excess_cross["mi_points_ledger"]["cancellations"][0]["balance_after"] = 4600
        acct_excess_cross["mi_points_ledger"]["cancellations"].append({
            "cancellation_id": "cnl-2027-excess-500",
            "original_transaction_id": "rdm-2026-valid",
            "cancelled_on": "2027-01-04",
            "restored_points": 500,
            "balance_before": 4600,
            "balance_after": 5100,  # exceeds limit + cumulative 1,100 > 1,000
            "source": "Excess cross-year cancel",
        })
        b_excess = ledger.annual_claim_budget(acct_excess_cross, today="2027-01-04")
        self.assertFalse(b_excess["allowed"])
        self.assertEqual(b_excess["status"], "CANCELLATION_LEDGER_INVALID")

        # (c) Unverified expiration in 2027 itself (same year) MUST STILL fail closed:
        acct_2027_exp = {"last_known_points": 3000, "points_updated_utc": "2026-12-30T04:00:00Z"}
        ledger.ensure_account_ledger(acct_2027_exp, "2026-12-30")
        ledger.ensure_account_ledger(acct_2027_exp, "2027-01-01")
        acct_2027_exp["mi_points_ledger"]["expirations"].append({
            "expiry_id": "exp-2027-no-basis",
            "expired_on": "2027-01-02",
            "expired_points": 100,
            "balance_before": 3000,
            "balance_after": 2900,
            "source": "2027 unverified expiry row",
        })
        b_exp_2027 = ledger.annual_claim_budget(acct_2027_exp, today="2027-01-03")
        self.assertFalse(b_exp_2027["allowed"])
        self.assertEqual(b_exp_2027["status"], "EXPIRATION_EVIDENCE_RECONCILIATION_REQUIRED")

if __name__ == "__main__":
    unittest.main()
