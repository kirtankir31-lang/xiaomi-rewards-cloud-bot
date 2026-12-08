import copy
import json
import os
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path

import adaptive_streak_planner as planner
import fixed_rotation
import mi_points_ledger
import multi_account_manager as manager


def _make_verified_history(
    *,
    start_date: date,
    days: int,
    start_points: int,
    weekly_gain: int,
) -> tuple[list[dict], int]:
    """Build daily points_history entries with exact observed non-redemption gain."""
    history: list[dict] = []
    daily_inc = weekly_gain / 7.0
    points = start_points
    for idx in range(days + 1):
        d = start_date + timedelta(days=idx)
        points = round(start_points + daily_inc * idx)
        history.append({"date": d.isoformat(), "points": points})
    return history, points


def _seed_healthy_state(
    today: date,
    *,
    balances: dict[int, int] | None = None,
    weekly_gains: dict[int, int] | None = None,
    period_start: date | None = None,
) -> dict:
    p_start = period_start or today
    state: dict = {
        "accounts": {},
        "weekly_pace_review": {
            "cycle_version": 1,
            "cycle_days": 7,
            "timezone": "Asia/Kolkata",
            "period_start_date": p_start.isoformat(),
            "next_review_date": (p_start + timedelta(days=7)).isoformat(),
            "last_reviewed_on": None,
            "last_completed_period_id": None,
            "last_notification_period_id": None,
            "pending_notification": None,
            "period_history": [],
        },
    }
    for aid in fixed_rotation.ROTATION_ACCOUNT_IDS:
        os.environ[f"MI_STORAGE_STATE_ACCOUNT{aid}_B64"] = f"SESSION_{aid}"
        os.environ[f"ENABLE_DAILY_CLAIM_ACCOUNT{aid}"] = "true"
        bal = (balances or {}).get(aid, 2000)
        gain = (weekly_gains or {}).get(aid, 120)
        hist, end_pts = _make_verified_history(
            start_date=today - timedelta(days=30),
            days=30,
            start_points=max(0, bal - round(gain * 30 / 7)),
            weekly_gain=gain,
        )
        hist[-1]["points"] = bal
        acc = {
            "label": fixed_rotation.account_display_name(aid),
            "last_known_points": bal,
            "points_updated_utc": f"{today.isoformat()}T01:00:00Z",
            "session_health": "healthy",
            "manual_reauth_required": False,
            "last_session_verified_at": f"{today.isoformat()}T06:30:00+05:30",
            "claims_enabled": True,
            "points_history": hist,
            "xiaomi_signed_dates": [
                (p_start + timedelta(days=offset)).isoformat()
                for offset in range(7)
                if (p_start + timedelta(days=offset)) < today
            ],
            "weekly_pace": {"target_claims_per_week": 7},
        }
        mi_points_ledger.ensure_account_ledger(acc, today)
        state["accounts"][str(aid)] = acc
    return state


class WeeklyPaceControllerTests(unittest.TestCase):
    def setUp(self):
        self.saved_env = os.environ.copy()

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.saved_env)

    def test_no_obsolete_hardcoded_tier_or_fleet_optimizer_symbols(self):
        for symbol in (
            "DAILY_POINTS",
            "SEVENTH_DAY_BONUS",
            "MAX_WEEKLY_POINTS",
            "WEEKLY_POINT_TIERS",
            "SLOW_WEEKLY_POINT_TIERS",
            "allocate_weekly_tiers",
            "validate_fleet_capacity",
            "validate_fresh_monthly_target_capacity",
            "steady_state_rotation_allocation",
            "compare_weekly_pacing_alternatives",
        ):
            self.assertFalse(hasattr(planner, symbol), f"Obsolete symbol {symbol} still exported")

    def test_live_claim_safety_gates_preserved_without_invented_points(self):
        day = date(2027, 6, 3)
        # Already signed today never clicks again
        signed = planner.plan_account_day(
            today=day, streak=6, has_signed_today=True, target_claims_per_week=7
        )
        self.assertFalse(signed.claim_today)
        self.assertEqual(signed.reason, "XIAOMI_ALREADY_SIGNED_TODAY")

        # 6-day streak forces 7th-day claim even at reduced weekly cadence
        seventh = planner.plan_account_day(
            today=day,
            streak=6,
            has_signed_today=False,
            target_claims_per_week=3,
            planned_claim_today=False,
        )
        self.assertTrue(seventh.claim_today)
        self.assertEqual(seventh.reason, "PROTECT_SEVENTH_DAY_BONUS")

        # Reduced weekly cadence (<7) holds before unintended 6th-day commitment
        break_day5 = planner.plan_account_day(
            today=day,
            streak=5,
            has_signed_today=False,
            target_claims_per_week=5,
            planned_claim_today=True,
        )
        self.assertFalse(break_day5.claim_today)
        self.assertEqual(break_day5.reason, "BREAK_STREAK_BEFORE_UNPLANNED_SEVENTH_DAY_BONUS")

        # Full daily cadence (7) commits cleanly at streak=5 and continues at >=5000
        commit_day5 = planner.plan_account_day(
            today=day, streak=5, has_signed_today=False, target_claims_per_week=7
        )
        self.assertTrue(commit_day5.claim_today)
        self.assertEqual(commit_day5.reason, "SIXTH_DAY_CLAIM_COMMIT_TO_SEVENTH_DAY")

        above_target = planner.plan_account_day(
            today=day,
            streak=2,
            has_signed_today=False,
            target_claims_per_week=7,
            balance=5000,
            target=5000,
        )
        self.assertTrue(above_target.claim_today)
        self.assertEqual(above_target.reason, "MAINTAIN_DAILY_FIRE_STREAK_AT_OR_ABOVE_TARGET")

    def test_required_weekly_rate_inclusive_and_overdue_safe(self):
        # Day 1..7 inclusive = 7 days; remaining 70 -> 70.0/wk
        rate, days = planner.required_weekly_rate(70, date(2027, 6, 1), date(2027, 6, 7))
        self.assertEqual(days, 7)
        self.assertEqual(rate, 70.0)

        # Past horizon while remaining > 0 -> safe (None, 0), never divides by <= 0
        rate_over, days_over = planner.required_weekly_rate(
            200, date(2027, 6, 20), date(2027, 6, 14)
        )
        self.assertIsNone(rate_over)
        self.assertEqual(days_over, 0)

        # Zero remaining -> 0.0
        rate_done, _ = planner.required_weekly_rate(0, date(2027, 6, 20), date(2027, 6, 14))
        self.assertEqual(rate_done, 0.0)

    def test_earned_credits_separated_from_redemptions_expiries_and_adjustments(self):
        today = date(2026, 12, 8)
        p_start = date(2026, 12, 1)
        obs_end = date(2026, 12, 7)
        acc = {
            "last_known_points": 500,
            "points_updated_utc": f"{today.isoformat()}T01:00:00Z",
            mi_points_ledger.LEDGER_KEY: {
                "schema_version": 1,
                "events": [
                    {
                        "event_id": "daily-fire:2026-12-01",
                        "credited_on": "2026-12-01",
                        "credited_at": "2026-12-01T00:15:00+05:30",
                        "calendar_year": 2026,
                        "points": 10,
                        "before_points": 4990,
                        "after_points": 5000,
                        "observed_balance_delta": 10,
                        "result": "DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
                    },
                    {
                        "event_id": "daily-fire:2026-12-07",
                        "credited_on": "2026-12-07",
                        "credited_at": "2026-12-07T00:15:00+05:30",
                        "calendar_year": 2026,
                        "points": 110,
                        "before_points": 390,
                        "after_points": 500,
                        "observed_balance_delta": 110,
                        "result": "DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
                    },
                ],
                "redemptions": [
                    {"redemption_id": "red-1", "redeemed_on": "2026-12-02", "redeemed_points": 4500}
                ],
                "expiries": [
                    {"expiry_id": "exp-1", "expired_on": "2026-12-03", "expired_points": 110}
                ],
                "adjustments": [
                    {"adjustment_id": "adj-1", "adjusted_on": "2026-12-04", "points": 200}
                ],
            },
        }
        earned = planner.verified_earned_points_in_window(acc, p_start, obs_end)
        self.assertEqual(earned, 120)

    def test_all_nine_accounts_computed_independently_and_equal_balances_allowed(self):
        day8 = date(2026, 12, 8)
        p_start = date(2026, 12, 1)
        # All 9 accounts start with identical 4,000 balances
        equal_bals = {aid: 4000 for aid in fixed_rotation.ROTATION_ACCOUNT_IDS}
        state_a = _seed_healthy_state(day8, balances=equal_bals, period_start=p_start)
        # Copy initial state BEFORE running controller on state_a
        state_b = copy.deepcopy(state_a)
        res_a = planner.run_weekly_pace_controller(
            state_a,
            day8,
            target_points=5000,
            account_operational_fn=manager.account_operational_health,
            account_balance_date_fn=manager.points_balance_observed_on,
            account_rate_fn=manager.estimate_account_weekly_rate,
            unattributed_drop_fn=lambda a, d: mi_points_ledger.has_unattributed_decrease_without_redemption(a, today=d),
        )
        self.assertTrue(res_a["review_executed"])
        by_id_a = {item["account_id"]: item for item in res_a["assessments"]}
        self.assertEqual(len(by_id_a), 9)

        # Mutate only KIRTAN (A2) dramatically -> NO other account's pace or recommendation changes
        state_b["accounts"]["2"]["last_known_points"] = 100
        state_b["accounts"]["2"]["points_history"][-1]["points"] = 100
        res_b = planner.run_weekly_pace_controller(
            state_b,
            day8,
            target_points=5000,
            account_operational_fn=manager.account_operational_health,
            account_balance_date_fn=manager.points_balance_observed_on,
            account_rate_fn=manager.estimate_account_weekly_rate,
            unattributed_drop_fn=lambda a, d: mi_points_ledger.has_unattributed_decrease_without_redemption(a, today=d),
        )
        by_id_b = {item["account_id"]: item for item in res_b["assessments"]}
        for aid in fixed_rotation.ROTATION_ACCOUNT_IDS:
            if aid == 2:
                continue
            self.assertEqual(by_id_a[aid]["status"], by_id_b[aid]["status"])
            self.assertEqual(
                by_id_a[aid]["observed_weekly_rate_points"],
                by_id_b[aid]["observed_weekly_rate_points"],
            )
            self.assertEqual(
                by_id_a[aid]["required_weekly_rate_to_aim"],
                by_id_b[aid]["required_weekly_rate_to_aim"],
            )
            self.assertEqual(
                by_id_a[aid]["applied_claims_per_week"],
                by_id_b[aid]["applied_claims_per_week"],
            )

    def test_all_eight_statuses_and_conservative_step_adjustment(self):
        today = date(2027, 6, 1)
        p_start = date(2027, 5, 25)
        state = _seed_healthy_state(
            today,
            balances={
                2: 5000,  # KIRTAN (slot 2027-06) -> TARGET_REACHED (5000 >= 5000)
                1: 4920,  # PANAK  (slot 2027-06 backup, next 2027-07) -> remaining 80, req ~18.7 -> AHEAD
                3: 4800,  # MAYUR  -> BEHIND or ON_TRACK tested below
                4: 4100,  # DEV    -> needs careful rate check
                5: 1000,  # MAHENDRA -> AT_RISK (high remaining vs low rate)
                6: 3000,  # HIRAL  -> UNMEASURED (<28d history)
                7: 3000,  # VIMAL  -> STALE_DATA (no recent observation timestamp)
                8: 3000,  # VIKAS  -> BLOCKED (logged out)
                9: 4500,  # DHAVAL -> normal
            },
            weekly_gains={
                2: 120,
                1: 120,
                3: 45,   # MAYUR slot 2027-07-07 (30d): rem 200 -> req aim 46.7, req dl 37.8 -> BEHIND!
                4: 50,   # DEV   slot 2027-08-07 (61d): rem 900 -> req aim 103.3 -> AT_RISK
                5: 60,   # MAHENDRA slot 2027-09-07 (92d): rem 4000 -> req aim 304.3 -> AT_RISK
                9: 15,   # DHAVAL slot 2028-01-07 (214d): rem 500 -> req aim 16.4, obs~15 -> tune ON_TRACK via exact rate
            },
            period_start=p_start,
        )
        # Tune exact scenarios for ON_TRACK, BEHIND, UNMEASURED, STALE_DATA, BLOCKED:
        state["accounts"]["6"]["points_history"] = [{"date": today.isoformat(), "points": 3000}]  # <28d -> UNMEASURED
        state["accounts"]["7"]["points_updated_utc"] = None  # STALE_DATA
        state["accounts"]["8"]["manual_reauth_required"] = True  # BLOCKED
        # Set MAYUR (3, slot 2027-07-07 = 37d -> dl 2027-07-14 = 44d): rem 200 -> req_aim=37.8, req_dl=31.8
        # Give MAYUR exact rate ~35.0 -> BEHIND (between 31.8 and 37.8)
        hist_m, _ = _make_verified_history(
            start_date=today - timedelta(days=30), days=30, start_points=4650, weekly_gain=35
        )
        hist_m[-1]["points"] = 4800
        state["accounts"]["3"]["points_history"] = hist_m
        state["accounts"]["3"]["weekly_pace"]["target_claims_per_week"] = 5

        # Set DEV (4, slot 2027-08-07 = 68d -> dl 2027-08-14 = 75d): rem 900 -> req_aim=92.6, dl=84.0
        # Set exact obs_rate in [92.6, 106.5) -> 98.0 -> ON_TRACK!
        hist_d, _ = _make_verified_history(
            start_date=today - timedelta(days=30), days=30, start_points=3680, weekly_gain=98
        )
        hist_d[-1]["points"] = 4100
        state["accounts"]["4"]["points_history"] = hist_d
        state["accounts"]["4"]["weekly_pace"]["target_claims_per_week"] = 6

        res = planner.run_weekly_pace_controller(
            state,
            today,
            target_points=5000,
            account_operational_fn=manager.account_operational_health,
            account_balance_date_fn=manager.points_balance_observed_on,
            account_rate_fn=manager.estimate_account_weekly_rate,
            unattributed_drop_fn=lambda a, d: mi_points_ledger.has_unattributed_decrease_without_redemption(a, today=d),
        )
        by_id = {item["account_id"]: item for item in res["assessments"]}
        self.assertEqual(by_id[2]["status"], "TARGET_REACHED")
        self.assertEqual(by_id[1]["status"], "AHEAD")
        self.assertEqual(by_id[3]["status"], "BEHIND")
        self.assertEqual(by_id[4]["status"], "ON_TRACK")
        self.assertEqual(by_id[5]["status"], "AT_RISK")
        self.assertEqual(by_id[6]["status"], "UNMEASURED")
        self.assertEqual(by_id[7]["status"], "STALE_DATA")
        self.assertEqual(by_id[8]["status"], "BLOCKED")

        # Conservative +/-1 checks (TARGET_REACHED keeps daily 7 activity!):
        self.assertEqual(by_id[2]["applied_claims_per_week"], 7)  # TARGET_REACHED preserves 7
        self.assertEqual(by_id[1]["applied_claims_per_week"], 6)  # AHEAD 7 -> 6 (-1) with >=28d history
        self.assertEqual(by_id[3]["applied_claims_per_week"], 6)  # 5 -> 6 (+1)
        self.assertEqual(by_id[4]["applied_claims_per_week"], 6)  # ON_TRACK hold 6 -> 6
        self.assertEqual(by_id[5]["applied_claims_per_week"], 7)  # AT_RISK at 7 -> 7 (MAX)
        self.assertTrue(by_id[5]["at_maximum_cadence"])
        self.assertIn("cannot accelerate cadence further", by_id[5]["adjustment_rule"])
        self.assertIn("7d/wk (MAX)", res["report_text"])
        self.assertEqual(by_id[6]["applied_claims_per_week"], 7)  # UNMEASURED hold 7 -> 7
        self.assertEqual(by_id[7]["applied_claims_per_week"], 7)  # STALE_DATA hold 7 -> 7
        self.assertEqual(by_id[8]["applied_claims_per_week"], 7)  # BLOCKED hold 7 -> 7

        # Verify reaching 5000 from cadence=6 restores toward daily activity (+1 -> 7)
        restore_cadence, restore_delta, _, restore_max = planner._conservative_cadence_step(
            6, "TARGET_REACHED"
        )
        self.assertEqual(restore_cadence, 7)
        self.assertEqual(restore_delta, 1)
        self.assertFalse(restore_max)

    def test_eighth_day_review_month_leap_boundary_idempotency_and_outage_catchup(self):
        # Month + leap year boundary: 2028-02-26 + 7d = 2028-03-04 (leap day 2028-02-29 included)
        p_start = date(2028, 2, 26)
        state = _seed_healthy_state(date(2028, 3, 4), period_start=p_start)

        # Days 1..7 must NEVER trigger review
        for offset in range(7):
            day = p_start + timedelta(days=offset)
            state["accounts"]["2"]["points_updated_utc"] = f"{day.isoformat()}T01:00:00Z"
            r = planner.run_weekly_pace_controller(
                state,
                day,
                target_points=5000,
                account_operational_fn=manager.account_operational_health,
                account_balance_date_fn=manager.points_balance_observed_on,
                account_rate_fn=manager.estimate_account_weekly_rate,
                unattributed_drop_fn=lambda a, d: False,
            )
            self.assertFalse(r["review_executed"])
            self.assertEqual(state["weekly_pace_review"]["period_start_date"], "2028-02-26")

        # Day 8 (2028-03-04) triggers ONCE; retry runs 2 and 3 on 2028-03-04 MUST NOT duplicate
        day8 = date(2028, 3, 4)
        state["accounts"]["2"]["points_updated_utc"] = f"{day8.isoformat()}T01:00:00Z"
        run1 = planner.run_weekly_pace_controller(
            state,
            day8,
            target_points=5000,
            account_operational_fn=manager.account_operational_health,
            account_balance_date_fn=manager.points_balance_observed_on,
            account_rate_fn=manager.estimate_account_weekly_rate,
            unattributed_drop_fn=lambda a, d: False,
        )
        self.assertTrue(run1["review_executed"])
        self.assertEqual(run1["period_id"], "2028-02-26..2028-03-03")
        self.assertEqual(state["weekly_pace_review"]["period_start_date"], "2028-03-04")
        self.assertEqual(state["weekly_pace_review"]["next_review_date"], "2028-03-11")
        self.assertIn("NINE-ACCOUNT WEEKLY PACE REVIEW", run1["report_text"])
        for aid in fixed_rotation.ROTATION_ACCOUNT_IDS:
            self.assertIn(fixed_rotation.account_display_name(aid), run1["report_text"])

        # Notification fails on Run 1 -> still queued for retry; succeeds on Run 2 -> cleared cleanly; Run 3 does not resend
        sent_messages: list[str] = []
        self.assertFalse(
            planner.deliver_weekly_pace_review_notification(
                state, lambda msg: False, "2028-03-04T00:15:00+05:30"
            )
        )
        run2 = planner.run_weekly_pace_controller(
            state,
            day8,
            target_points=5000,
            account_operational_fn=manager.account_operational_health,
            account_balance_date_fn=manager.points_balance_observed_on,
            account_rate_fn=manager.estimate_account_weekly_rate,
            unattributed_drop_fn=lambda a, d: False,
        )
        self.assertFalse(run2["review_executed"])
        self.assertTrue(
            planner.deliver_weekly_pace_review_notification(
                state, lambda msg: (sent_messages.append(msg) or True), "2028-03-04T01:15:00+05:30"
            )
        )
        self.assertEqual(len(sent_messages), 1)
        self.assertFalse(
            planner.deliver_weekly_pace_review_notification(
                state, lambda msg: (sent_messages.append(msg) or True), "2028-03-04T02:15:00+05:30"
            )
        )
        self.assertEqual(len(sent_messages), 1)

        # Outage catch-up test: next_review was 2028-03-11, outage skips Mar 11-12, resumes Mar 13 (day 10)
        day_resume = date(2028, 3, 13)
        for aid in fixed_rotation.ROTATION_ACCOUNT_IDS:
            state["accounts"][str(aid)]["points_updated_utc"] = f"{day_resume.isoformat()}T01:00:00Z"
        catchup = planner.run_weekly_pace_controller(
            state,
            day_resume,
            target_points=5000,
            account_operational_fn=manager.account_operational_health,
            account_balance_date_fn=manager.points_balance_observed_on,
            account_rate_fn=manager.estimate_account_weekly_rate,
            unattributed_drop_fn=lambda a, d: False,
        )
        self.assertTrue(catchup["review_executed"])
        self.assertTrue(catchup["missed_review_catchup"])
        self.assertEqual(catchup["period_id"], "2028-03-04..2028-03-12")
        self.assertEqual(len(state["weekly_pace_review"]["period_history"]), 2)
        self.assertEqual(state["weekly_pace_review"]["period_start_date"], "2028-03-13")
        self.assertEqual(state["weekly_pace_review"]["next_review_date"], "2028-03-20")

    def test_real_state_migration_preserves_all_nine_accounts_history_and_is_idempotent(self):
        state_path = Path(__file__).resolve().parent / "data" / "multi_account_state.json"
        if not state_path.is_file():
            self.skipTest("data/multi_account_state.json not present")
        raw_state = json.loads(state_path.read_text(encoding="utf-8"))
        original_snapshot = copy.deepcopy(raw_state)

        day = date(2026, 12, 8)
        migrated_once = manager.migrate_manager_state(raw_state, day)
        first_copy = copy.deepcopy(migrated_once)
        migrated_twice = manager.migrate_manager_state(migrated_once, day)
        migrated_thrice = manager.migrate_manager_state(migrated_twice, day)
        self.assertEqual(migrated_twice, first_copy)
        self.assertEqual(migrated_thrice, first_copy)

        self.assertIn("monthly_rotation_config", migrated_twice)
        self.assertEqual(
            migrated_twice["monthly_rotation_config"]["order_account_ids"],
            [2, 1, 3, 4, 5, 6, 7, 8, 9],
        )
        self.assertIn("weekly_pace_review", migrated_twice)
        self.assertNotIn("fleet_plan_comparison", migrated_twice)
        self.assertNotIn("next_month_candidate", migrated_twice)

        for aid in fixed_rotation.ROTATION_ACCOUNT_IDS:
            orig_acc = original_snapshot["accounts"][str(aid)]
            new_acc = migrated_twice["accounts"][str(aid)]
            self.assertEqual(new_acc["label"], orig_acc["label"])
            self.assertEqual(new_acc.get("last_known_points"), orig_acc.get("last_known_points"))
            self.assertEqual(new_acc.get("points_history"), orig_acc.get("points_history"))
            self.assertEqual(new_acc.get("streak_memory"), orig_acc.get("streak_memory"))
            self.assertEqual(new_acc.get("mi_points_ledger"), orig_acc.get("mi_points_ledger"))
            self.assertNotIn("adaptive_pacing", new_acc)
            self.assertIn("weekly_pace", new_acc)

    def test_migration_preserves_unfinished_streak_commitment_and_override_history(self):
        today = date(2026, 12, 8)
        self.assertEqual(planner.INITIAL_CLAIMS_PER_WEEK, 7)
        raw_state = {
            "accounts": {
                "2": {
                    "label": "KIRTAN",
                    "last_known_points": 770,
                    "points_updated_utc": f"{(today - timedelta(days=1)).isoformat()}T20:00:00Z",
                    "xiaomi_streak_days": 6,
                    "xiaomi_has_signed_today": True,
                    "xiaomi_streak_observed_at": f"{(today - timedelta(days=1)).isoformat()}T00:15:00+05:30",
                    "xiaomi_seventh_day_commitment_date": today.isoformat(),
                    "balance_history": [{"date": "2026-12-07", "points": 770}],
                    "points_history": [{"date": "2026-12-07", "points": 770}],
                    "adaptive_pacing": {"forced_seventh_day_overrides": 3},
                }
            }
        }
        migrated = manager.migrate_manager_state(raw_state, today)
        acc2 = migrated["accounts"]["2"]
        self.assertEqual(acc2["xiaomi_seventh_day_commitment_date"], today.isoformat())
        self.assertEqual(acc2["xiaomi_streak_days"], 6)
        self.assertEqual(acc2["balance_history"], [{"date": "2026-12-07", "points": 770}])
        self.assertEqual(acc2["weekly_pace"]["forced_seventh_day_overrides"], 3)
        self.assertEqual(acc2["weekly_pace"]["target_claims_per_week"], 7)
        self.assertEqual(
            manager.adaptive_daily_claim_decision(acc2, today),
            (True, "PROTECT_SEVENTH_DAY_BONUS", 7),
        )

    def test_cadence_offset_distributions_and_unmeasured_never_reduces_below_seven(self):
        expected_offsets = {
            1: (3,),
            2: (1, 5),
            3: (0, 3, 6),
            4: (0, 2, 4, 6),
            5: (0, 1, 3, 4, 6),
            6: (0, 1, 2, 4, 5, 6),
            7: (0, 1, 2, 3, 4, 5, 6),
        }
        p_start = date(2027, 6, 1)
        for cadence, offsets in expected_offsets.items():
            dates = planner.scheduled_claim_dates_for_period(p_start, cadence)
            self.assertEqual(len(dates), cadence)
            self.assertEqual(
                dates, [(p_start + timedelta(days=o)).isoformat() for o in offsets]
            )

        # Less than 28 days of history -> UNMEASURED (never treated as AHEAD / never reduced)
        day8 = date(2027, 6, 8)
        state = _seed_healthy_state(day8, balances={1: 4950}, period_start=date(2027, 6, 1))
        state["accounts"]["1"]["points_history"] = [
            {"date": (day8 - timedelta(days=10)).isoformat(), "points": 4650},
            {"date": day8.isoformat(), "points": 4950},
        ]
        res = planner.run_weekly_pace_controller(
            state,
            day8,
            target_points=5000,
            account_operational_fn=manager.account_operational_health,
            account_balance_date_fn=manager.points_balance_observed_on,
            account_rate_fn=manager.estimate_account_weekly_rate,
            unattributed_drop_fn=lambda a, d: False,
        )
        by_id = {item["account_id"]: item for item in res["assessments"]}
        self.assertEqual(by_id[1]["status"], "UNMEASURED")
        self.assertEqual(by_id[1]["applied_claims_per_week"], 7)


if __name__ == "__main__":
    unittest.main()
