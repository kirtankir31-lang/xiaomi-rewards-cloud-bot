import unittest
from datetime import date, timedelta

import adaptive_pacing as pacing


class AdaptivePacingTests(unittest.TestCase):
    def account(self, balance=1000, history=None):
        return {
            "last_known_points": balance,
            "xiaomi_streak_history": list(history or []),
            "claim_reward_history": [],
        }

    def test_weekly_tiers_respect_supported_reward_bands(self):
        self.assertEqual(pacing.choose_weekly_tier(0)[0], 10)
        self.assertEqual(pacing.choose_weekly_tier(35)[0], 40)
        self.assertEqual(pacing.choose_weekly_tier(60)[0], 60)
        self.assertEqual(pacing.choose_weekly_tier(150)[0], 170)

    def test_fractional_pace_debt_alternates_60_and_170_for_100_rate(self):
        credit = 0
        tiers = []
        for _ in range(6):
            tier, credit, _ = pacing.choose_weekly_tier(100, credit)
            tiers.append(tier)
        self.assertEqual(tiers, [60, 60, 170, 60, 60, 170])
        self.assertGreaterEqual((sum(tiers) + credit) / len(tiers), 100)

    def test_slow_pace_clears_obsolete_high_speed_credit(self):
        tier, credit, _ = pacing.choose_weekly_tier(30, 100)
        self.assertEqual(tier, 30)
        self.assertEqual(credit, 0)

    def test_day_eight_replans_after_yesterdays_seventh_day_bonus(self):
        today = date(2026, 12, 8)
        account = self.account(
            balance=1110,
            history=[{
                "date": "2026-12-07",
                "has_signed_today": True,
                "streak": 7,
                "source": "api",
            }],
        )
        account["claim_reward_history"] = [{
            "date": "2026-12-07",
            "earned_points": 110,
            "streak": 7,
            "source": "streak_model",
        }]
        account["adaptive_week_plan"] = {
            "week_start": "2026-12-07",
            "deadline": "2028-06-14",
            "tier": 170,
            "planned_claim_days": 7,
            "planned_claim_dates": [
                "2026-12-07", "2026-12-08", "2026-12-09",
                "2026-12-10", "2026-12-11", "2026-12-12", "2026-12-13",
            ],
            "created_on": "2026-12-06",
            "last_reward_event_date_at_replan": "2026-12-06",
            "balance_at_last_replan": 1000,
        }
        plan = pacing.make_weekly_plan(
            account, today, date(2028, 6, 14), 5000
        )
        self.assertEqual(plan["created_on"], today.isoformat())
        self.assertIn("recalculated after seventh-day reward", plan["reason"])
        self.assertEqual(plan["tier"], 60)
        decision = pacing.daily_claim_decision(account, today, plan)
        self.assertEqual(decision["action"], "monitor")
        self.assertIn("weekly target reached", decision["reason"])

    def test_spending_while_still_above_5000_does_not_force_maximum_pace(self):
        today = date(2026, 12, 8)
        account = self.account(balance=5100, history=[
            {"date": "2026-12-07", "has_signed_today": True, "streak": 1, "source": "api"}
        ])
        account["adaptive_week_plan"] = {
            "week_start": "2026-12-07",
            "deadline": "2027-06-14",
            "tier": 10,
            "planned_claim_days": 1,
            "planned_claim_dates": ["2026-12-10"],
            "created_on": "2026-12-07",
            "balance_at_last_replan": 5300,
            "last_reward_event_date_at_replan": None,
            "reason": "target balance already held; maintenance claim",
        }
        plan = pacing.make_weekly_plan(account, today, date(2027, 6, 14), 5000)
        self.assertEqual(plan["tier"], 10)
        self.assertNotIn("emergency acceleration", plan["reason"])

    def test_exact_or_earlier_deadline_rate_uses_inclusive_days(self):
        raw, buffered, days = pacing.inclusive_required_rate(
            700, 5000, date(2026, 12, 6), date(2027, 6, 14), 1.0
        )
        self.assertEqual(days, 191)
        self.assertAlmostEqual(raw, 4300 * 7 / 191, places=1)
        self.assertEqual(raw, buffered)

    def test_balance_at_target_still_gets_minimum_ten_point_week(self):
        account = self.account(balance=5000, history=[
            {"date": "2026-12-05", "has_signed_today": True, "streak": 2, "source": "api"}
        ])
        plan = pacing.make_weekly_plan(
            account, date(2026, 12, 7), date(2027, 6, 14), 5000
        )
        self.assertEqual(plan["tier"], 10)
        self.assertEqual(len(plan["planned_claim_dates"]), 1)

    def test_unobserved_streak_defaults_to_claim(self):
        account = self.account(history=[])
        plan = {"tier": 10, "planned_claim_dates": []}
        decision = pacing.daily_claim_decision(account, date(2026, 12, 6), plan)
        self.assertEqual(decision["action"], "claim")

    def test_six_day_streak_not_yet_signed_forces_seventh_day_claim(self):
        today = date(2026, 12, 6)
        account = self.account(history=[
            {"date": today.isoformat(), "has_signed_today": False, "streak": 6, "source": "api"}
        ])
        decision = pacing.daily_claim_decision(
            account, today, {"tier": 10, "planned_claim_dates": []}
        )
        self.assertEqual(decision["action"], "claim")
        self.assertTrue(decision["bonus_protected"])
        self.assertIn("+110", decision["reason"])

    def test_yesterdays_sixth_day_claim_forces_today_bonus_claim(self):
        today = date(2026, 12, 7)
        account = self.account(history=[
            {"date": (today - timedelta(days=1)).isoformat(),
             "has_signed_today": True, "streak": 6, "source": "api"}
        ])
        decision = pacing.daily_claim_decision(
            account, today, {"tier": 10, "planned_claim_dates": []}
        )
        self.assertEqual(decision["action"], "claim")
        self.assertTrue(decision["bonus_protected"])

    def test_already_claimed_today_never_clicks_again(self):
        today = date(2026, 12, 7)
        account = self.account(history=[
            {"date": today.isoformat(), "has_signed_today": True, "streak": 7, "source": "api"}
        ])
        decision = pacing.daily_claim_decision(
            account, today, {"tier": 170, "planned_claim_dates": [today.isoformat()]}
        )
        self.assertEqual(decision["action"], "monitor")

    def test_streak_five_does_not_trigger_seventh_day_override(self):
        today = date(2026, 12, 7)
        account = self.account(history=[
            {"date": (today - timedelta(days=1)).isoformat(),
             "has_signed_today": True, "streak": 5, "source": "api"}
        ])
        decision = pacing.daily_claim_decision(
            account, today, {"tier": 10, "planned_claim_dates": []}
        )
        self.assertEqual(decision["action"], "monitor")
        self.assertFalse(decision["bonus_protected"])

    def test_claim_reward_uses_pre_click_sixth_day_to_infer_110(self):
        today = date(2026, 12, 7)
        account = self.account(history=[
            {"date": (today - timedelta(days=1)).isoformat(),
             "has_signed_today": True, "streak": 6, "source": "api"}
        ])
        earned = pacing.record_claim_reward(
            account, today, True, 7, streak_before_click=6
        )
        self.assertEqual(earned, 110)
        self.assertEqual(pacing.weekly_reward_points(account, today), 110)

    def test_actual_wallet_delta_wins_when_seventh_day_bonus_is_posted(self):
        today = date(2026, 12, 7)
        account = self.account()
        earned = pacing.record_claim_reward(
            account, today, True, 7, actual_balance_delta=110
        )
        self.assertEqual(earned, 110)

    def test_claim_reward_is_recorded_only_once_per_date(self):
        today = date(2026, 12, 7)
        account = self.account()
        self.assertEqual(
            pacing.record_claim_reward(account, today, True, 1, actual_balance_delta=10),
            10,
        )
        self.assertEqual(
            pacing.record_claim_reward(account, today, True, 1, actual_balance_delta=110),
            10,
        )
        self.assertEqual(pacing.weekly_reward_points(account, today), 10)

    def test_same_day_positive_completion_evidence_is_not_overwritten(self):
        today = date(2026, 12, 7)
        account = self.account()
        pacing.record_streak_observation(account, today, True, 6, "api")
        pacing.record_streak_observation(account, today, False, 5, "dom")
        latest = pacing.latest_streak_snapshot(account)
        self.assertTrue(latest["has_signed_today"])
        self.assertEqual(latest["streak"], 6)

    def test_weekly_pattern_has_at_least_one_claim_for_every_tier(self):
        for tier, offsets in pacing.WEEKLY_PATTERNS.items():
            self.assertGreaterEqual(len(offsets), 1)
            self.assertEqual(len(offsets), len(set(offsets)))
            self.assertTrue(all(0 <= day <= 6 for day in offsets))

    def test_planned_day_claims_and_completed_weekly_budget_monitor(self):
        today = date(2026, 12, 7)  # Monday
        account = self.account(history=[
            {"date": (today - timedelta(days=1)).isoformat(),
             "has_signed_today": False, "streak": 0, "source": "api"}
        ])
        plan = {"tier": 20, "planned_claim_dates": [today.isoformat()]}
        self.assertEqual(pacing.daily_claim_decision(account, today, plan)["action"], "claim")
        account["claim_reward_history"] = [{"date": today.isoformat(), "earned_points": 20}]
        self.assertEqual(pacing.daily_claim_decision(account, today, plan)["action"], "monitor")

    def test_rolling_calendar_reaches_2034_and_repeats_all_nine_accounts(self):
        rows = pacing.build_rolling_month_calendar(
            date(2027, 6, 1), [2, 1, 3, 4, 5, 6, 7, 8, 9], months=120
        )
        self.assertEqual(len(rows), 120)
        by_month = {row["month"]: row["account_id"] for row in rows}
        self.assertEqual(by_month["2028-01"], 8)
        self.assertEqual(by_month["2029-01"], 1)
        self.assertEqual(by_month["2034-12"], 2)
        self.assertEqual(rows[-1]["month"], "2037-05")
        self.assertEqual(rows[-1]["account_id"], 3)

    def test_weekly_plan_is_stable_across_same_week_retries(self):
        account = self.account(balance=1000, history=[
            {"date": "2026-12-06", "has_signed_today": True, "streak": 1, "source": "api"}
        ])
        first = pacing.make_weekly_plan(account, date(2026, 12, 7), date(2027, 6, 14))
        second = pacing.make_weekly_plan(account, date(2026, 12, 8), date(2027, 6, 14))
        self.assertEqual(first["tier"], second["tier"])
        self.assertEqual(first["planned_claim_dates"], second["planned_claim_dates"])

    def test_urgent_balance_drop_promotes_existing_slow_plan_to_maximum(self):
        account = self.account(balance=4900, history=[
            {"date": "2026-12-06", "has_signed_today": True, "streak": 1, "source": "api"}
        ])
        account["adaptive_week_plan"] = {
            "week_start": "2026-12-07",
            "deadline": "2027-06-14",
            "tier": 10,
            "planned_claim_days": 1,
            "planned_claim_dates": ["2026-12-10"],
        }
        account["last_known_points"] = 0
        updated = pacing.make_weekly_plan(account, date(2026, 12, 8), date(2026, 12, 20))
        self.assertEqual(updated["tier"], 170)
        self.assertIn(date(2026, 12, 8).isoformat(), updated["planned_claim_dates"])

    def test_balance_crossing_below_5000_recalculates_maintenance_plan_immediately(self):
        today = date(2026, 12, 8)
        account = self.account(balance=4990, history=[
            {"date": "2026-12-07", "has_signed_today": True, "streak": 1, "source": "api"}
        ])
        account["adaptive_week_plan"] = {
            "week_start": "2026-12-07",
            "deadline": "2026-12-20",
            "tier": 10,
            "planned_claim_days": 1,
            "planned_claim_dates": ["2026-12-10"],
            "created_on": "2026-12-07",
            "balance_at_last_replan": 5000,
            "last_reward_event_date_at_replan": None,
            "reason": "target balance already held; maintenance claim",
        }
        plan = pacing.make_weekly_plan(account, today, date(2026, 12, 20), 5000)
        self.assertEqual(plan["created_on"], today.isoformat())
        self.assertEqual(plan["tier"], 10)

    def test_slow_schedule_keeps_one_claim_as_weekly_minimum(self):
        today = date(2026, 12, 13)  # Sunday
        account = self.account(history=[
            {"date": "2026-12-12", "has_signed_today": False, "streak": 0, "source": "api"}
        ])
        decision = pacing.daily_claim_decision(
            account, today, {"tier": 10, "planned_claim_dates": ["2026-12-08"]}
        )
        self.assertEqual(decision["action"], "claim")
        self.assertIn("weekly minimum", decision["reason"])


if __name__ == "__main__":
    unittest.main()
