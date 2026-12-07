import unittest
from datetime import date, timedelta

import adaptive_streak_planner as planner


class StreakPlannerTests(unittest.TestCase):
    def make_plan(self, **overrides):
        values = {
            "today": date(2026, 12, 7),
            "balance": 4900,
            "target": 5000,
            "deadline": date(2027, 3, 17),
            "streak": 0,
            "has_signed_today": False,
            "planned_weekly_points": 60,
            "safety_buffer": 1.0,
        }
        values.update(overrides)
        return planner.plan_account_day(**values)

    def test_seventh_day_is_never_skipped_for_slow_pace(self):
        plan = self.make_plan(streak=6, planned_claim_today=False)
        self.assertTrue(plan.claim_today)
        self.assertEqual(plan.reason, "PROTECT_SEVENTH_DAY_BONUS")

    def test_already_signed_today_never_clicks_again(self):
        plan = self.make_plan(streak=6, has_signed_today=True)
        self.assertFalse(plan.claim_today)
        self.assertEqual(plan.reason, "XIAOMI_ALREADY_SIGNED_TODAY")

    def test_sixth_consecutive_claim_commits_to_seventh_day(self):
        plan = self.make_plan(streak=5, planned_claim_today=True)
        self.assertTrue(plan.claim_today)
        self.assertEqual(
            plan.reason, "SIXTH_DAY_CLAIM_COMMIT_TO_SEVENTH_DAY"
        )

    def test_planned_break_at_five_day_streak_is_allowed(self):
        plan = self.make_plan(streak=5, planned_claim_today=False)
        self.assertFalse(plan.claim_today)
        self.assertEqual(plan.reason, "PLANNED_SLOW_PACE_PAUSE")

    def test_seventh_day_bonus_math(self):
        self.assertEqual(planner.weekly_points_for_consecutive_claims(6), 60)
        self.assertEqual(planner.weekly_points_for_consecutive_claims(7), 170)

    def test_only_seven_supported_weekly_values_are_allowed(self):
        self.assertEqual(planner.WEEKLY_POINT_TIERS, (10, 20, 30, 40, 50, 60, 170))
        for valid in planner.WEEKLY_POINT_TIERS:
            self.assertEqual(planner.validate_weekly_tier(valid), valid)
        for unsupported in (0, 55, 61, 90, 100, 110, 157, 160, 171):
            with self.subTest(unsupported=unsupported):
                with self.assertRaises(ValueError):
                    planner.validate_weekly_tier(unsupported)

    def test_scalar_tier_selection_rounds_up_only_to_allowed_value(self):
        self.assertEqual(planner.choose_weekly_tier(1), 10)
        self.assertEqual(planner.choose_weekly_tier(20), 20)
        self.assertEqual(planner.choose_weekly_tier(51), 60)
        self.assertEqual(planner.choose_weekly_tier(61), 170)
        self.assertEqual(planner.choose_weekly_tier(90), 170)

    def test_target_ready_account_still_claims_when_weekly_minimum_is_scheduled(self):
        plan = self.make_plan(
            balance=5000, streak=0, planned_claim_today=True,
        )
        self.assertTrue(plan.claim_today)
        self.assertEqual(plan.reason, "FOLLOW_EXPLICIT_SLOW_PACE_CALENDAR")

    def test_slow_pace_requires_explicit_daily_calendar(self):
        plan = self.make_plan(streak=2, planned_claim_today=None)
        self.assertFalse(plan.claim_today)
        self.assertEqual(plan.reason, "SLOW_PACE_REQUIRES_EXPLICIT_DAILY_CALENDAR")

    def test_max_speed_claims_daily_unless_already_signed(self):
        plan = self.make_plan(streak=2, planned_weekly_points=170)
        self.assertTrue(plan.claim_today)
        self.assertEqual(plan.reason, "DEADLINE_REQUIRES_MAXIMUM_STREAK")

    def test_allocator_uses_only_supported_tiers_and_meets_target(self):
        allocation = planner.allocate_weekly_tiers(1000, [7] * 9)
        self.assertTrue(allocation.feasible)
        self.assertGreaterEqual(allocation.planned_points, 1000)
        self.assertEqual(allocation.planned_points, 1000)
        self.assertTrue(set(allocation.tiers).issubset(planner.WEEKLY_POINT_TIERS))

    def test_allocator_places_slow_periods_early_without_adjacent_60_tiers(self):
        allocation = planner.allocate_weekly_tiers(5000, [7] * 39)
        self.assertTrue(allocation.feasible)
        self.assertEqual(allocation.planned_points, 5000)
        self.assertTrue(set(allocation.tiers).issubset(planner.WEEKLY_POINT_TIERS))
        self.assertEqual(allocation.tiers.count(170), 28)
        self.assertGreater(allocation.tiers.index(170), allocation.tiers.index(10))
        self.assertFalse(any(
            left == right == 60
            for left, right in zip(allocation.tiers, allocation.tiers[1:])
        ))

    def test_allocator_respects_partial_final_period_capacity(self):
        # 100 points cannot be composed from one full-week tier and a
        # two-day partial period: 60 + 20 = 80, while the next reachable
        # full-week outcome is 170. The smallest feasible total is 170 + 10.
        allocation = planner.allocate_weekly_tiers(100, [7, 2])
        self.assertEqual(allocation.planned_points, 180)
        self.assertTrue(allocation.feasible)
        self.assertEqual(allocation.tiers, (170, 10))
        self.assertLessEqual(allocation.tiers[-1], 20)

    def test_full_week_slow_tier_transitions_do_not_create_six_day_streaks(self):
        for previous_tier in planner.SLOW_WEEKLY_POINT_TIERS:
            for next_tier in planner.SLOW_WEEKLY_POINT_TIERS:
                left = set(planner.claim_offsets_for_tier(previous_tier, 7))
                right = set(planner.claim_offsets_for_tier(next_tier, 7))
                combined = [
                    day in left for day in range(7)
                ] + [
                    day in right for day in range(7)
                ]
                longest = current = 0
                for claimed in combined:
                    current = current + 1 if claimed else 0
                    longest = max(longest, current)
                with self.subTest(previous=previous_tier, following=next_tier):
                    if previous_tier == next_tier == 60:
                        self.assertEqual(longest, 6)
                    else:
                        self.assertLessEqual(longest, 5)

    def test_allocator_never_places_two_60_point_periods_adjacent(self):
        for period_count in range(2, 30):
            allocation = planner.allocate_weekly_tiers(
                5000, [7] * period_count
            )
            with self.subTest(period_count=period_count):
                self.assertFalse(any(
                    left == right == 60
                    for left, right in zip(
                        allocation.tiers, allocation.tiers[1:]
                    )
                ))

    def test_claim_offset_builder_rejects_unsafe_partial_weekly_tiers(self):
        for tier, period_days in (
            (30, 3),
            (40, 4),
            (50, 5),
            (60, 6),
        ):
            with self.subTest(tier=tier, period_days=period_days):
                with self.assertRaises(ValueError):
                    planner.claim_offsets_for_tier(tier, period_days)

        self.assertEqual(planner.claim_offsets_for_tier(20, 3), (0, 2))
        self.assertEqual(planner.claim_offsets_for_tier(30, 4), (0, 2, 3))
        self.assertEqual(planner.claim_offsets_for_tier(40, 5), (0, 1, 3, 4))
        self.assertEqual(planner.claim_offsets_for_tier(50, 6), (0, 1, 3, 4, 5))

    def test_partial_final_period_never_forces_a_seventh_day_outside_deadline(self):
        # The previous full week can end with three consecutive claims.
        # Every possible final tail tier must keep the combined run <= 5.
        self.assertEqual(planner._period_tiers(1), (10,))
        self.assertEqual(planner._period_tiers(2), (10, 20))
        self.assertEqual(planner._period_tiers(3), (10, 20))
        self.assertEqual(planner._period_tiers(4), (10, 20, 30))
        self.assertEqual(planner._period_tiers(5), (10, 20, 30, 40))
        self.assertEqual(planner._period_tiers(6), (10, 20, 30, 40, 50))
        self.assertEqual(planner.claim_offsets_for_tier(40, 5), (0, 1, 3, 4))
        self.assertEqual(planner.claim_offsets_for_tier(50, 6), (0, 1, 3, 4, 5))

        for period_days in range(1, 7):
            for tier in planner._period_tiers(period_days):
                offsets = planner.claim_offsets_for_tier(tier, period_days)
                sequence = [True, True, True] + [
                    day in offsets for day in range(period_days)
                ]
                longest = current = 0
                for is_claim in sequence:
                    current = current + 1 if is_claim else 0
                    longest = max(longest, current)
                with self.subTest(period_days=period_days, tier=tier):
                    self.assertLessEqual(longest, 5)

    def test_nine_month_steady_state_uses_only_allowed_weekly_values_and_keeps_minimum(self):
        result = planner.steady_state_rotation_allocation(5000, 274)
        self.assertTrue(result["feasible"])
        self.assertEqual(result["planned_points"], 5000)
        tiers = result["weekly_tiers"]
        self.assertTrue(set(tiers).issubset(planner.WEEKLY_POINT_TIERS))
        self.assertTrue(all(tier >= 10 for tier in tiers))
        self.assertGreaterEqual(tiers.count(170), 27)
        self.assertLessEqual(tiers.count(170), 29)

    def test_tier_calendar_maps_to_explicit_claim_days(self):
        expected_counts = {10: 1, 20: 2, 30: 3, 40: 4, 50: 5, 60: 6, 170: 7}
        for tier, count in expected_counts.items():
            offsets = planner.claim_offsets_for_tier(tier, 7)
            self.assertEqual(len(offsets), count)
            self.assertEqual(len(set(offsets)), count)
            self.assertTrue(all(0 <= x <= 6 for x in offsets))
        self.assertEqual(planner.claim_offsets_for_tier(60, 7), (0, 1, 2, 4, 5, 6))
        with self.assertRaises(ValueError):
            planner.claim_offsets_for_tier(170, 6)

    def test_calendar_covers_every_week_with_at_least_one_claim(self):
        start = date(2026, 12, 7)
        end = start + timedelta(days=20)
        calendar = planner.build_weekly_calendar(
            start_date=start, deadline=end, balance=4500, target=5000,
        )
        self.assertTrue(calendar["feasible"])
        self.assertGreaterEqual(len(calendar["segments"]), 3)
        for segment in calendar["segments"]:
            self.assertGreaterEqual(len(segment["planned_claim_dates"]), 1)
            self.assertLessEqual(
                len(segment["planned_claim_dates"]), segment["period_days"]
            )
        for value in calendar["claim_dates"]:
            self.assertTrue(start.isoformat() <= value <= end.isoformat())

    def test_calendar_minimizes_overshoot_and_delays_fast_tiers(self):
        calendar = planner.build_weekly_calendar(
            start_date=date(2026, 12, 7),
            deadline=date(2027, 1, 10),
            balance=4500,
            target=5000,
        )
        tiers = [segment["tier"] for segment in calendar["segments"]]
        self.assertGreaterEqual(calendar["planned_points"], 500)
        self.assertTrue(set(tiers).issubset(planner.WEEKLY_POINT_TIERS))
        self.assertLess(tiers[0], 170)
        self.assertFalse(any(
            left == right == 60 for left, right in zip(tiers, tiers[1:])
        ))

    def test_impossible_deadline_is_flagged_and_uses_maximum_reachable_tiers(self):
        calendar = planner.build_weekly_calendar(
            start_date=date(2026, 12, 7),
            deadline=date(2026, 12, 8),
            balance=0,
            target=5000,
        )
        self.assertFalse(calendar["feasible"])
        self.assertEqual(calendar["shortfall_points"], 4980)
        self.assertEqual(calendar["planned_points"], 20)

    def test_calendar_month_anniversaries_are_feasible_across_leap_and_common_years(self):
        # Nine calendar months are not a fixed 274 days: the exact interval
        # varies with month lengths and leap years. Test every anchor month
        # over a decade using its real date arithmetic.
        for year in range(2027, 2037):
            for month in range(1, 13):
                start = date(year, month, 7)
                month_index = start.year * 12 + start.month - 1 + 9
                next_slot = date(month_index // 12, month_index % 12 + 1, 7)
                cycle_days = (next_slot - start).days
                with self.subTest(start=start, cycle_days=cycle_days):
                    result = planner.steady_state_rotation_allocation(5000, cycle_days)
                    self.assertTrue(result["feasible"])
                    self.assertGreaterEqual(result["planned_points"], 5000)
                    self.assertTrue(
                        set(result["weekly_tiers"]).issubset(
                            planner.WEEKLY_POINT_TIERS
                        )
                    )

    def test_proportional_refill_runway_shortens_after_partial_redemption(self):
        anchor = date(2027, 8, 7)
        full_cycle_days = 274  # exact 7 August 2027 -> 7 May 2028 interval
        examples = {
            0: date(2028, 5, 7),
            3200: date(2027, 11, 14),  # 1,800 points still needed
            3800: date(2027, 10, 12),  # 1,200 still needed
            2500: date(2027, 12, 22),  # 2,500 still needed
            2200: date(2028, 1, 8),    # 2,800 still needed
            5000: anchor,
        }
        for balance, expected in examples.items():
            with self.subTest(balance=balance):
                self.assertEqual(
                    planner.proportional_refill_due_date(
                        anchor, balance, 5000, full_cycle_days
                    ),
                    expected,
                )

    def test_proportional_refill_runway_rejects_invalid_inputs(self):
        with self.assertRaises(ValueError):
            planner.proportional_refill_due_date(
                date(2027, 8, 7), 1000, 0, 274
            )
        with self.assertRaises(ValueError):
            planner.proportional_refill_due_date(
                date(2027, 8, 7), 1000, 5000, 0
            )

    def test_annual_cap_limits_nine_fresh_monthly_5000_point_cycles(self):
        capacity = planner.validate_fresh_monthly_target_capacity(
            monthly_target=5000,
            fresh_targets_per_year=12,
            account_count=9,
            annual_cap_per_account=5000,
        )
        self.assertEqual(capacity["annual_required_points"], 60000)
        self.assertEqual(capacity["annual_cap_ceiling_points"], 45000)
        self.assertEqual(capacity["maximum_full_target_cycles"], 9)
        self.assertEqual(capacity["shortfall_points"], 15000)
        self.assertEqual(capacity["shortfall_cycles"], 3)
        self.assertFalse(capacity["mathematically_feasible"])

    def test_annual_cap_check_can_distinguish_carry_forward_from_fresh_cycles(self):
        # One 5,000-point balance carried forward is not twelve fresh
        # accumulations, so this helper deliberately tests only fresh cycles.
        result = planner.validate_fresh_monthly_target_capacity(
            monthly_target=5000,
            fresh_targets_per_year=9,
            account_count=9,
            annual_cap_per_account=5000,
        )
        self.assertTrue(result["mathematically_feasible"])
        self.assertEqual(result["shortfall_points"], 0)

    def test_redemption_reopened_capacity_permits_twelve_5000_cycles_across_nine_accounts(self):
        result = planner.validate_fresh_monthly_target_capacity(
            monthly_target=5000,
            fresh_targets_per_year=12,
            account_count=9,
            annual_cap_per_account=5000,
            wallet_cap_per_account=5000,
            redemption_reopens_capacity=True,
        )
        self.assertTrue(result["mathematically_feasible"])
        self.assertTrue(result["target_within_wallet_cap"])
        self.assertEqual(result["annual_required_points"], 60000)
        self.assertEqual(result["annual_cap_ceiling_points"], 9 * 8850)
        self.assertEqual(result["shortfall_points"], 0)

        above_wallet = planner.validate_fresh_monthly_target_capacity(
            monthly_target=5100,
            fresh_targets_per_year=12,
            account_count=9,
            wallet_cap_per_account=5000,
            redemption_reopens_capacity=True,
        )
        self.assertFalse(above_wallet["target_within_wallet_cap"])
        self.assertFalse(above_wallet["mathematically_feasible"])

    def test_exact_discrete_refill_compositions_for_273_274_275_days(self):
        expected = {
            273: {10: 8, 20: 0, 30: 0, 40: 1, 50: 0, 60: 2, 170: 28},
            274: {10: 9, 20: 0, 30: 1, 40: 0, 50: 0, 60: 2, 170: 28},
            275: {10: 8, 20: 2, 30: 0, 40: 0, 50: 0, 60: 2, 170: 28},
        }
        for cycle_days, counts in expected.items():
            with self.subTest(cycle_days=cycle_days):
                result = planner.steady_state_rotation_allocation(5000, cycle_days)
                tiers = result["weekly_tiers"]
                observed = {
                    tier: tiers.count(tier)
                    for tier in planner.WEEKLY_POINT_TIERS
                }
                self.assertTrue(result["feasible"])
                self.assertEqual(result["planned_points"], 5000)
                self.assertEqual(observed, counts)
                self.assertEqual(
                    sum(tier * count for tier, count in observed.items()),
                    5000,
                )

    def test_steady_state_nine_month_refill_is_feasible_with_discrete_tiers(self):
        result = planner.steady_state_rotation_allocation(5000, 274)
        self.assertTrue(result["feasible"])
        self.assertEqual(result["planned_points"], 5000)
        self.assertTrue(
            set(result["weekly_tiers"]).issubset(planner.WEEKLY_POINT_TIERS)
        )
        self.assertGreaterEqual(result["period_count"], 39)

    def test_fleet_capacity_detects_unsustainable_all_slow_plan(self):
        result = planner.validate_fleet_capacity(
            5000, [(i, 10) for i in range(9)]
        )
        self.assertFalse(result["sustainable"])

    def test_fleet_capacity_accepts_sufficient_mix(self):
        result = planner.validate_fleet_capacity(
            5000, [(i, 170) for i in range(7)] + [(8, 10), (9, 10)]
        )
        self.assertTrue(result["sustainable"])

    def test_discrete_first_to_target_distinguishes_tiers_expiry_and_annual_cap(self):
        start = date(2026, 12, 7)
        cal_fast = planner.build_weekly_calendar(
            start_date=start, deadline=date(2026, 12, 20), balance=4750, target=5000
        )
        # Fast 170-pace schedule closes 250 pts inside 2 weeks.
        fast_sim = planner.simulate_discrete_first_to_target(
            start_date=start, balance=4750, target=5000, segments=cal_fast["segments"]
        )
        self.assertTrue(fast_sim["achievable"])

        # Explicit slow first week (tier 10 -> only +10 in week 1) reaches target strictly later than all-170.
        slow_segments = [
            {
                "start_date": "2026-12-07",
                "end_date": "2026-12-13",
                "tier": 10,
                "planned_claim_dates": ["2026-12-13"],
            }
        ]
        slow_sim = planner.simulate_discrete_first_to_target(
            start_date=start, balance=4750, target=5000, segments=slow_segments
        )
        max_sim = planner.simulate_discrete_first_to_target(
            start_date=start, balance=4750, target=5000, segments=None
        )
        self.assertGreater(slow_sim["ready_date"], max_sim["ready_date"])

        # Reconciled lot expiring mid-run delays readiness and tracks expired points.
        exp_sim = planner.simulate_discrete_first_to_target(
            start_date=start,
            balance=4800,
            target=5000,
            expiring_lots=[(date(2026, 12, 10), 200), (date(2027, 12, 31), 4600)],
        )
        self.assertTrue(exp_sim["achievable"])
        self.assertEqual(exp_sim["points_expired_before_target"], 200)
        self.assertGreater(
            exp_sim["ready_date"],
            planner.simulate_discrete_first_to_target(
                start_date=start, balance=4800, target=5000
            )["ready_date"],
        )

        # Exhausted verified annual cap across horizon returns NOT achievable.
        cap_blocked = planner.simulate_discrete_first_to_target(
            start_date=date(2026, 12, 1),
            balance=4800,
            target=5000,
            annual_headroom_by_year={2026: 0, 2027: 0, 2028: 0},
        )
        self.assertFalse(cap_blocked["achievable"])
        self.assertEqual(cap_blocked["blocked_reason"], "ANNUAL_CAP_HEADROOM_INSUFFICIENT")

    def test_recurring_accumulation_requirement_boundary_above_target(self):
        expected = [
            (0, True, False, 5000),
            (3000, True, False, 2000),
            (4990, True, False, 10),
            (4999, True, False, 1),
            (5000, True, False, 0),
            (5001, False, True, 0),
            (5200, False, True, 0),
        ]
        for balance, within_threshold, above_target, required in expected:
            with self.subTest(balance=balance):
                result = planner.recurring_accumulation_requirement(balance, 5000)
                self.assertEqual(result["within_recurring_threshold"], within_threshold)
                self.assertEqual(result["above_target"], above_target)
                self.assertEqual(result["required_additional_points"], required)

    def test_shared_expiry_matches_ledger_across_month_ends_and_leap_boundaries(self):
        import mi_points_ledger as ledger

        expected_dates = [
            (date(2025, 3, 5), date(2026, 3, 31)),    # 5 March FAQ anniversary -> 31 March
            (date(2026, 1, 31), date(2027, 1, 31)),   # 31 January
            (date(2026, 2, 28), date(2027, 2, 28)),   # 28 February non-leap -> non-leap
            (date(2024, 2, 29), date(2025, 2, 28)),   # 29 February leap -> non-leap
            (date(2027, 2, 28), date(2028, 2, 29)),   # 28 February non-leap -> leap
            (date(2026, 4, 30), date(2027, 4, 30)),   # 30 April
            (date(2026, 12, 31), date(2027, 12, 31)), # 31 December
        ]
        for earned_on, exp_on in expected_dates:
            with self.subTest(earned_on=earned_on.isoformat()):
                self.assertEqual(planner.estimate_xiaomi_points_expiry(earned_on), exp_on)
                self.assertEqual(ledger._one_year_anniversary(earned_on), exp_on)

        # Verify simulator _add_points and ledger event recording share the exact same boundary behavior:
        # Credit earned on 2025-03-05 expires on 2026-03-31 (not 2026-03-05!).
        acct: dict[str, object] = {}
        ledger.record_verified_daily_fire_credit(
            acct,
            credited_on="2025-03-05",
            before_points=0,
            after_points=10,
            result_name="DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
            expected_credit_points=10,
        )
        self.assertEqual(acct["mi_points_ledger"]["events"][0]["estimated_expires_on"], "2026-03-31")

        # Simulator adds credit on 2025-03-05 -> valid on 2026-03-06 and 2026-03-30, expires ON 2026-03-31.
        acct["mi_points_ledger"]["point_lots_reconciled"] = True
        acct["mi_points_ledger"]["verified_point_lots"] = [
            {"credited_on": "2025-03-05", "estimated_expires_on": "2026-03-31", "remaining_points": 10}
        ]
        before_exp = ledger.projected_valid_point_balance(acct, as_of="2026-03-30")
        on_exp = ledger.projected_valid_point_balance(acct, as_of="2026-03-31")
        self.assertEqual(before_exp["projected_valid_points"], 10)
        self.assertEqual(on_exp["projected_valid_points"], 0)

        # Multi-expiry simulation spanning 2026-03-31 and 2026-04-30:
        multi_sim = planner.simulate_discrete_first_to_target(
            start_date=date(2026, 3, 25),
            balance=4800,
            target=5000,
            expiring_lots=[(date(2026, 3, 31), 500), (date(2026, 4, 30), 4300)],
        )
        self.assertTrue(multi_sim["achievable"])
        self.assertGreaterEqual(multi_sim["points_expired_before_target"], 500)


if __name__ == "__main__":
    unittest.main()
