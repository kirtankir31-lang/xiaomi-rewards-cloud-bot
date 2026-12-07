import os
import unittest
from unittest.mock import patch

from claim import adaptive_account_claim_gate, adaptive_claims_release_authorized, adaptive_controller_enabled, adaptive_expected_balance_gate, adaptive_wallet_capacity_claim_gate, expected_daily_fire_credit_from_validated_status, paced_claim_safety_decision, should_send_telegram_notification, target_balance_claim_decision


def status(*, streak, has_signed_today=False, http=200):
    return {
        "http": http,
        "errno": 0,
        "errmsg": "",
        "userSign": {
            "hasSignedToday": has_signed_today,
            "signContinuousDay": streak,
        },
    }


class PacedClaimSafetyTests(unittest.TestCase):


    def test_balance_delta_is_classification_only_and_never_a_claim_veto(self):
        cases = (
            (700, 710, "EXACT_PLUS_10_LIKELY_MANUAL_CLAIM_CHECK_LIVE_BUTTON"),
            (700, 705, "NON_10_BALANCE_CHANGE_CHECK_LIVE_BUTTON"),
            (700, 737, "NON_10_BALANCE_CHANGE_CHECK_LIVE_BUTTON"),
            (700, 749, "NON_10_BALANCE_CHANGE_CHECK_LIVE_BUTTON"),
            (700, 927, "NON_10_BALANCE_CHANGE_CHECK_LIVE_BUTTON"),
            (700, 700, "BALANCE_SNAPSHOT_MATCH"),
            (None, 710, "BALANCE_BASELINE_UNAVAILABLE_CHECK_LIVE_BUTTON"),
            (700, None, "BALANCE_OBSERVATION_UNAVAILABLE_CHECK_LIVE_BUTTON"),
        )
        for expected, observed, result in cases:
            with self.subTest(expected=expected, observed=observed):
                self.assertEqual(
                    adaptive_expected_balance_gate(
                        controller_enabled=True,
                        expected_balance=expected,
                        observed_balance=observed,
                    ),
                    result,
                )
        self.assertEqual(
            adaptive_expected_balance_gate(
                controller_enabled=False,
                expected_balance=None,
                observed_balance=710,
            ),
            "LEGACY_CONTROLLER_NOT_GATED",
        )

    def test_expected_reward_uses_fresh_seventh_day_status(self):
        self.assertEqual(expected_daily_fire_credit_from_validated_status({"has_signed_today": False, "streak": 6}), 110)
        self.assertEqual(expected_daily_fire_credit_from_validated_status({"has_signed_today": False, "streak": 5}), 10)
        self.assertEqual(expected_daily_fire_credit_from_validated_status({"has_signed_today": False, "streak": 0}), 10)

    def test_expected_reward_is_unknown_for_signed_or_invalid_status(self):
        self.assertIsNone(expected_daily_fire_credit_from_validated_status({"has_signed_today": True, "streak": 6}))
        self.assertIsNone(expected_daily_fire_credit_from_validated_status({"has_signed_today": False, "streak": 8}))
        self.assertIsNone(expected_daily_fire_credit_from_validated_status(None))

    def test_adaptive_claim_release_gate_requires_owner_and_terms_confirmation(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(adaptive_claims_release_authorized())
            os.environ["XIAOMI_ADAPTIVE_CLAIMS_RELEASED"] = "true"
            self.assertFalse(adaptive_claims_release_authorized())
            os.environ["XIAOMI_AUTOMATION_TERMS_CONFIRMED"] = "true"
            self.assertTrue(adaptive_claims_release_authorized())
            os.environ["XIAOMI_ADAPTIVE_CLAIMS_RELEASED"] = "false"
            self.assertFalse(adaptive_claims_release_authorized())

        self.assertFalse(adaptive_claims_release_authorized("true", "false"))
        self.assertFalse(adaptive_claims_release_authorized("false", "true"))
        self.assertTrue(adaptive_claims_release_authorized("true", "true"))
    def test_adaptive_controller_release_gate_is_independent_of_point_credit_budget(self):
        self.assertEqual(
            adaptive_account_claim_gate(
                controller_enabled=True,
                global_release=False,
                annual_budget_allowed=True,
                observed_balance=100,
            ),
            "ADAPTIVE_CLAIMS_RELEASE_GATE_CLOSED",
        )
        self.assertEqual(
            adaptive_account_claim_gate(
                controller_enabled=True,
                global_release=True,
                annual_budget_allowed=False,
                observed_balance=5000,
            ),
            "CLAIM_ACTION_ALLOWED",
        )
        self.assertEqual(
            adaptive_account_claim_gate(
                controller_enabled=True,
                global_release=True,
                annual_budget_allowed=False,
                observed_balance=None,
            ),
            "CLAIM_ACTION_ALLOWED",
        )
        self.assertEqual(
            adaptive_account_claim_gate(
                controller_enabled=True,
                global_release=True,
                annual_budget_allowed=True,
                observed_balance=100,
            ),
            "CLAIM_ACTION_ALLOWED",
        )

    def test_full_wallet_does_not_suppress_daily_claim_action(self):
        for balance in ("5000", "5,000", "5,100", "4990"):
            self.assertEqual(target_balance_claim_decision(balance, 5000), "CLAIM_ACTION_ALLOWED")
        self.assertEqual(target_balance_claim_decision(None, 5000), "BALANCE_UNAVAILABLE_HOLD")
        self.assertEqual(target_balance_claim_decision("not-a-number", 5000), "BALANCE_UNAVAILABLE_HOLD")

    def test_wallet_capacity_warning_does_not_mean_the_checkin_must_be_skipped(self):
        self.assertEqual(
            adaptive_wallet_capacity_claim_gate(
                controller_enabled=True,
                observed_balance=5000,
                wallet_reserve_points="110",
                expected_credit_points=10,
            ),
            "WALLET_CREDIT_MAY_LAPSE",
        )
        self.assertEqual(
            adaptive_wallet_capacity_claim_gate(
                controller_enabled=True,
                observed_balance=4890,
                wallet_reserve_points="110",
                expected_credit_points=10,
            ),
            "WALLET_CAPACITY_AVAILABLE",
        )
        self.assertEqual(
            adaptive_wallet_capacity_claim_gate(
                controller_enabled=True,
                observed_balance=4000,
                wallet_reserve_points=None,
                expected_credit_points=10,
            ),
            "WALLET_CAPACITY_AVAILABLE",
        )
        self.assertEqual(
            adaptive_wallet_capacity_claim_gate(
                controller_enabled=True,
                observed_balance=None,
                wallet_reserve_points="110",
                expected_credit_points=10,
            ),
            "WALLET_CAPACITY_UNKNOWN_CHECK_LIVE_BUTTON",
        )


    def test_legacy_child_does_not_inherit_adaptive_release_gate_by_default(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(adaptive_controller_enabled())
        self.assertEqual(
            adaptive_account_claim_gate(
                controller_enabled=False,
                global_release=False,
                annual_budget_allowed=False,
                observed_balance=None,
            ),
            "LEGACY_CONTROLLER_NOT_GATED",
        )

    def test_claim_script_allows_daily_checkin_at_and_above_target(self):
        self.assertEqual(target_balance_claim_decision("5000", 5000), "CLAIM_ACTION_ALLOWED")
        self.assertEqual(target_balance_claim_decision("5,100", 5000), "CLAIM_ACTION_ALLOWED")
        self.assertEqual(target_balance_claim_decision("4990", 5000), "CLAIM_ACTION_ALLOWED")
        self.assertEqual(target_balance_claim_decision(None, 5000), "BALANCE_UNAVAILABLE_HOLD")
        self.assertEqual(target_balance_claim_decision("not-a-number", 5000), "BALANCE_UNAVAILABLE_HOLD")

    def test_slow_plan_holds_before_creating_sixth_consecutive_day(self):
        self.assertEqual(
            paced_claim_safety_decision(
                status(streak=5),
                allow_sixth_consecutive_claim=False,
                require_live_status=True,
            ),
            "STREAK_SAFE_FOR_SCHEDULED_CLAIM",
        )

    def test_maximum_plan_can_continue_the_seven_day_streak(self):
        self.assertEqual(
            paced_claim_safety_decision(
                status(streak=5),
                allow_sixth_consecutive_claim=True,
                require_live_status=True,
            ),
            "STREAK_SAFE_FOR_SCHEDULED_CLAIM",
        )

    def test_paced_guard_accepts_its_own_normalized_validated_status(self):
        # This is the exact shape returned by validate_rewardcenter_api_status
        # and then passed by the runtime into paced_claim_safety_decision.
        self.assertEqual(
            paced_claim_safety_decision(
                {"has_signed_today": False, "streak": 2},
                allow_sixth_consecutive_claim=False,
                require_live_status=True,
            ),
            "STREAK_SAFE_FOR_SCHEDULED_CLAIM",
        )
        self.assertEqual(
            paced_claim_safety_decision(
                {"has_signed_today": False, "streak": 6},
                allow_sixth_consecutive_claim=False,
                require_live_status=True,
            ),
            "PROTECT_SEVENTH_DAY_BONUS",
        )
        self.assertEqual(
            paced_claim_safety_decision(
                {"has_signed_today": True, "streak": 2},
                allow_sixth_consecutive_claim=False,
                require_live_status=True,
            ),
            "XIAOMI_ALREADY_SIGNED_TODAY",
        )

    def test_malformed_normalized_status_still_fails_closed(self):
        for invalid in (
            {"has_signed_today": "false", "streak": 2},
            {"has_signed_today": False, "streak": 8},
            {"has_signed_today": False, "streak": True},
            {"has_signed_today": False, "streak": 2, "extra": "unexpected"},
        ):
            with self.subTest(invalid=invalid):
                self.assertEqual(
                    paced_claim_safety_decision(
                        invalid,
                        allow_sixth_consecutive_claim=False,
                        require_live_status=True,
                    ),
                    "ALLOW_UNKNOWN_STREAK_FOR_MAXIMUM_PLAN",
                )

    def test_day_six_requires_full_remaining_170_segment_budget(self):
        self.assertEqual(
            paced_claim_safety_decision(
                status(streak=5),
                allow_sixth_consecutive_claim=True,
                require_live_status=True,
                seventh_day_commitment_budget_allowed=False,
            ),
            "STREAK_SAFE_FOR_SCHEDULED_CLAIM",
        )
        self.assertEqual(
            paced_claim_safety_decision(
                status(streak=5),
                allow_sixth_consecutive_claim=True,
                require_live_status=True,
                seventh_day_commitment_budget_allowed=True,
            ),
            "STREAK_SAFE_FOR_SCHEDULED_CLAIM",
        )

    def test_unknown_streak_needs_seventh_day_commitment_reserve_for_maximum_plan(self):
        self.assertEqual(
            paced_claim_safety_decision(
                None,
                allow_sixth_consecutive_claim=True,
                require_live_status=False,
                seventh_day_commitment_budget_allowed=False,
            ),
            "STREAK_SAFE_FOR_SCHEDULED_CLAIM",
        )
        self.assertEqual(
            paced_claim_safety_decision(
                None,
                allow_sixth_consecutive_claim=True,
                require_live_status=False,
                seventh_day_commitment_budget_allowed=True,
            ),
            "ALLOW_UNKNOWN_STREAK_FOR_MAXIMUM_PLAN",
        )

    def test_legacy_day_six_budget_hold_is_quiet_and_does_not_spam_telegram(self):
        self.assertFalse(
            should_send_telegram_notification(
                "SEVENTH_DAY_COMMITMENT_BUDGET_UNAVAILABLE_HOLD"
            )
        )

    def test_mandatory_day_seven_does_not_need_a_new_120_point_commitment(self):
        self.assertEqual(
            paced_claim_safety_decision(
                status(streak=6),
                allow_sixth_consecutive_claim=True,
                require_live_status=True,
                seventh_day_commitment_budget_allowed=False,
            ),
            "PROTECT_SEVENTH_DAY_BONUS",
        )

    def test_seventh_day_is_always_allowed_even_on_a_slow_plan(self):
        self.assertEqual(
            paced_claim_safety_decision(
                status(streak=6),
                allow_sixth_consecutive_claim=False,
                require_live_status=True,
            ),
            "PROTECT_SEVENTH_DAY_BONUS",
        )

    def test_xiaomi_already_signed_today_never_clicks_again(self):
        self.assertEqual(
            paced_claim_safety_decision(
                status(streak=6, has_signed_today=True),
                allow_sixth_consecutive_claim=False,
                require_live_status=True,
            ),
            "XIAOMI_ALREADY_SIGNED_TODAY",
        )

    def test_stale_persisted_seventh_day_override_requires_live_confirmation(self):
        self.assertEqual(
            paced_claim_safety_decision(
                status(streak=7),
                allow_sixth_consecutive_claim=False,
                require_live_status=True,
                force_seventh_day_claim=True,
            ),
            "STALE_SEVENTH_DAY_OVERRIDE_CANCELLED",
        )
        self.assertEqual(
            paced_claim_safety_decision(
                status(streak=6),
                allow_sixth_consecutive_claim=False,
                require_live_status=True,
                force_seventh_day_claim=True,
            ),
            "PROTECT_SEVENTH_DAY_BONUS",
        )

    def test_unverified_forced_seventh_day_does_not_click(self):
        self.assertEqual(
            paced_claim_safety_decision(
                None,
                allow_sixth_consecutive_claim=False,
                require_live_status=False,
                force_seventh_day_claim=True,
            ),
            "ALLOW_UNKNOWN_STREAK_FOR_MAXIMUM_PLAN",
        )

    def test_missing_live_status_holds_slow_plan_but_allows_maximum_plan(self):
        self.assertEqual(
            paced_claim_safety_decision(
                None,
                allow_sixth_consecutive_claim=False,
                require_live_status=True,
            ),
            "ALLOW_UNKNOWN_STREAK_FOR_MAXIMUM_PLAN",
        )
        self.assertEqual(
            paced_claim_safety_decision(
                None,
                allow_sixth_consecutive_claim=True,
                require_live_status=True,
            ),
            "ALLOW_UNKNOWN_STREAK_FOR_MAXIMUM_PLAN",
        )

    def test_malformed_or_unverified_api_status_fails_closed_for_slow_plan(self):
        for invalid in (
            {},
            status(streak=8),
            status(streak=True),
            status(streak=2, http=503),
            {
                "http": 200,
                "errno": 0,
                "errmsg": "",
                "userSign": {"hasSignedToday": "false", "signContinuousDay": 2},
            },
        ):
            with self.subTest(invalid=invalid):
                self.assertEqual(
                    paced_claim_safety_decision(
                        invalid,
                        allow_sixth_consecutive_claim=False,
                        require_live_status=True,
                    ),
                    "ALLOW_UNKNOWN_STREAK_FOR_MAXIMUM_PLAN",
                )


if __name__ == "__main__":
    unittest.main()
