import os
import unittest
from datetime import date
from unittest.mock import patch

import fixed_rotation
import multi_account_manager as manager


EXPECTED_ORDER = (2, 1, 3, 4, 5, 6, 7, 8, 9)
EXPECTED_NAMES = (
    "KIRTAN",
    "PANAK",
    "MAYUR",
    "DEV",
    "MAHENDRA",
    "HIRAL",
    "VIMAL",
    "VIKAS",
    "DHAVAL",
)


class FixedMonthlyRotationTests(unittest.TestCase):
    def setUp(self):
        self.saved_env = os.environ.copy()

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.saved_env)

    def _configure_all_nine_healthy(
        self,
        state: dict,
        balances: dict[int, int] | None = None,
        *,
        observed_on: str = "2027-06-20",
    ):
        accounts = state.setdefault("accounts", {})
        for aid in fixed_rotation.ROTATION_ACCOUNT_IDS:
            os.environ[f"MI_STORAGE_STATE_ACCOUNT{aid}_B64"] = f"SESSION_{aid}"
            os.environ[f"ENABLE_DAILY_CLAIM_ACCOUNT{aid}"] = "true"
            acc = accounts.setdefault(str(aid), {})
            acc["session_health"] = "healthy"
            acc["manual_reauth_required"] = False
            acc["last_session_verified_at"] = f"{observed_on}T06:00:00+05:30"
            acc["claims_enabled"] = True
            if balances and aid in balances:
                acc["last_known_points"] = balances[aid]
                acc["points_updated_utc"] = f"{observed_on}T01:00:00Z"

    def test_exact_rotation_order_and_display_names(self):
        self.assertEqual(fixed_rotation.ROTATION_ACCOUNT_IDS, EXPECTED_ORDER)
        self.assertEqual(
            tuple(fixed_rotation.account_display_name(i) for i in EXPECTED_ORDER),
            EXPECTED_NAMES,
        )
        self.assertEqual(fixed_rotation.ROTATION_START_YEAR, 2027)
        self.assertEqual(fixed_rotation.ROTATION_START_MONTH, 6)
        self.assertEqual(fixed_rotation.TARGET_POINTS, 5000)
        self.assertEqual(fixed_rotation.TARGET_AIM_DAY, 7)
        self.assertEqual(fixed_rotation.TARGET_WINDOW_DAYS, 14)

    def test_pre_june_2027_returns_not_started(self):
        for ym in ((2025, 1), (2026, 12), (2027, 1), (2027, 5)):
            with self.subTest(ym=ym):
                slot = fixed_rotation.get_monthly_assignment(*ym)
                self.assertEqual(slot["status"], "NOT_STARTED")
                self.assertFalse(slot["rotation_started"])
                self.assertIsNone(slot["primary_account_id"])
                self.assertIsNone(slot["backup_account_id"])
                self.assertEqual(slot["aim_date"], f"{ym[0]:04d}-{ym[1]:02d}-07")
                self.assertEqual(slot["window_end"], f"{ym[0]:04d}-{ym[1]:02d}-14")

    def test_validation_rejects_invalid_year_or_month(self):
        for bad in ((2027, 0), (2027, 13), (0, 6), (2027, True), (False, 6), ("2027", 6)):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    fixed_rotation.get_monthly_assignment(*bad)  # type: ignore[arg-type]

    def test_initial_nine_month_cycle_and_hundred_plus_years_beyond(self):
        # First complete 9-month cycle: June 2027 .. Feb 2028
        expected_first_nine = [
            (2027, 6, 2, "KIRTAN", 1, "PANAK"),
            (2027, 7, 1, "PANAK", 3, "MAYUR"),
            (2027, 8, 3, "MAYUR", 4, "DEV"),
            (2027, 9, 4, "DEV", 5, "MAHENDRA"),
            (2027, 10, 5, "MAHENDRA", 6, "HIRAL"),
            (2027, 11, 6, "HIRAL", 7, "VIMAL"),
            (2027, 12, 7, "VIMAL", 8, "VIKAS"),
            (2028, 1, 8, "VIKAS", 9, "DHAVAL"),
            (2028, 2, 9, "DHAVAL", 2, "KIRTAN"),
            (2028, 3, 2, "KIRTAN", 1, "PANAK"),
        ]
        for y, m, p_id, p_name, b_id, b_name in expected_first_nine:
            slot = fixed_rotation.get_monthly_assignment(y, m)
            self.assertEqual(slot["status"], "ASSIGNED")
            self.assertTrue(slot["rotation_started"])
            self.assertEqual(slot["primary_account_id"], p_id)
            self.assertEqual(slot["primary_label"], p_name)
            self.assertEqual(slot["backup_account_id"], b_id)
            self.assertEqual(slot["backup_label"], b_name)

        # Every single month across 105 years (2027-06 through 2132-06 = 1,261 months):
        # verify zero drift across leap years (2028, 2032, ..., 2100 non-leap, 2104, 2124) and centuries.
        cur_y, cur_m = 2027, 6
        for offset in range(1261):
            slot = fixed_rotation.get_monthly_assignment(cur_y, cur_m)
            expected_primary = EXPECTED_ORDER[offset % 9]
            expected_backup = EXPECTED_ORDER[(offset + 1) % 9]
            self.assertEqual(slot["offset_from_start"], offset)
            self.assertEqual(slot["primary_account_id"], expected_primary)
            self.assertEqual(slot["backup_account_id"], expected_backup)
            self.assertEqual(slot["aim_date"], f"{cur_y:04d}-{cur_m:02d}-07")
            self.assertEqual(slot["window_end"], f"{cur_y:04d}-{cur_m:02d}-14")
            cur_m += 1
            if cur_m > 12:
                cur_y += 1
                cur_m = 1

        # Exact spot check at 100-year horizon: June 2127 (offset 1200, 1200 % 9 == 3 -> DEV / MAHENDRA)
        centennial = fixed_rotation.get_monthly_assignment(2127, 6)
        self.assertEqual(centennial["offset_from_start"], 1200)
        self.assertEqual(centennial["primary_account_id"], 4)
        self.assertEqual(centennial["primary_label"], "DEV")
        self.assertEqual(centennial["backup_account_id"], 5)
        self.assertEqual(centennial["backup_label"], "MAHENDRA")

    def test_balances_and_shortfalls_never_swap_fixed_primary_role(self):
        state: dict = {"accounts": {}}
        # Give Primary (KIRTAN A2) low balance 100 and Backup (PANAK A1) ready 5,000+
        self._configure_all_nine_healthy(state, {2: 100, 1: 5000})
        exec_info = fixed_rotation.evaluate_monthly_slot_execution(
            2027,
            6,
            state,
            date(2027, 6, 20),
            account_operational_fn=manager.account_operational_health,
        )
        self.assertEqual(exec_info["primary_account_id"], 2)
        self.assertEqual(exec_info["backup_account_id"], 1)
        self.assertEqual(exec_info["slot_status"], "PRIMARY_ACTIVE")
        self.assertEqual(exec_info["active_account_id"], 2)
        self.assertFalse(exec_info["backup_activated"])
        # Primary missed Day-14 window while < 5,000 -> remains assigned & marked overdue!
        self.assertEqual(exec_info["primary_assessment"]["target_status"], "OVERDUE_RECOVERY")
        self.assertTrue(exec_info["primary_assessment"]["overdue_past_deadline"])
        # Backup assessed independently in its own object
        self.assertEqual(exec_info["backup_assessment"]["target_status"], "TARGET_REACHED")
        self.assertEqual(exec_info["backup_assessment"]["remaining_points"], 0)

    def test_backup_activates_only_on_genuine_operational_blocker_without_pulling_third_account(self):
        state: dict = {"accounts": {}}
        self._configure_all_nine_healthy(state, {2: 5000, 1: 4200, 3: 5000})
        # Genuine operational blocker on Primary (KIRTAN A2 logged out): Backup (PANAK A1) steps in
        state["accounts"]["2"]["manual_reauth_required"] = True
        state["accounts"]["2"]["session_health"] = "login_required"
        exec_backup = fixed_rotation.evaluate_monthly_slot_execution(
            2027,
            6,
            state,
            date(2027, 6, 3),
            account_operational_fn=manager.account_operational_health,
        )
        self.assertEqual(exec_backup["slot_status"], "BACKUP_ACTIVATED")
        self.assertEqual(exec_backup["active_account_id"], 1)
        self.assertEqual(exec_backup["active_role"], "BACKUP")
        self.assertTrue(exec_backup["backup_activated"])
        self.assertIn("LOGIN_REQUIRED", exec_backup["backup_activation_reason"])
        # Future months remain fixed cleanly!
        self.assertEqual(fixed_rotation.get_monthly_assignment(2027, 7)["primary_account_id"], 1)

        # Genuine blocker on BOTH Primary (A2) and Backup (A1): slot is BLOCKED, NEVER pulls MAYUR (A3)
        state["accounts"]["1"]["session_health"] = "degraded"
        exec_blocked = fixed_rotation.evaluate_monthly_slot_execution(
            2027,
            6,
            state,
            date(2027, 6, 3),
            account_operational_fn=manager.account_operational_health,
        )
        self.assertEqual(exec_blocked["slot_status"], "BLOCKED")
        self.assertIsNone(exec_blocked["active_account_id"])
        self.assertFalse(exec_blocked["backup_activated"])
        self.assertEqual(
            exec_blocked["blocked_reason"], "PRIMARY_AND_BACKUP_OPERATIONALLY_BLOCKED"
        )

    def test_primary_and_backup_activation_reports_verified_actual_balance_and_operational_readiness(self):
        today = date(2027, 6, 3)
        state: dict = {"accounts": {}}
        self._configure_all_nine_healthy(state, {2: 5000, 1: 5000}, observed_on=today.isoformat())
        # Primary (2) healthy + verified 5000 -> PRIMARY_VERIFIED_READY
        exec_ready = fixed_rotation.evaluate_monthly_slot_execution(
            2027,
            6,
            state,
            today,
            account_operational_fn=manager.account_operational_health,
            account_verification_fn=manager.account_session_verification_status,
            account_balance_fact_fn=manager.account_balance_verification_fact,
        )
        self.assertEqual(exec_ready["slot_status"], "PRIMARY_ACTIVE")
        self.assertEqual(exec_ready["slot_execution_readiness"], "PRIMARY_VERIFIED_READY")
        self.assertTrue(exec_ready["active_has_verified_target_balance"])

        # Make Primary (2) logged out and Backup (1) stale (observed 15 days ago):
        # Backup activates operationally, while honestly flagging balance NOT freshly verified!
        state["accounts"]["2"]["manual_reauth_required"] = True
        state["accounts"]["1"]["points_updated_utc"] = "2027-05-15T01:00:00Z"
        exec_stale_backup = fixed_rotation.evaluate_monthly_slot_execution(
            2027,
            6,
            state,
            today,
            account_operational_fn=manager.account_operational_health,
            account_verification_fn=manager.account_session_verification_status,
            account_balance_fact_fn=manager.account_balance_verification_fact,
        )
        self.assertEqual(exec_stale_backup["slot_status"], "BACKUP_ACTIVATED")
        self.assertEqual(exec_stale_backup["active_account_id"], 1)
        self.assertFalse(exec_stale_backup["backup_has_verified_target_balance"])
        self.assertEqual(exec_stale_backup["slot_execution_readiness"], "BACKUP_OPERATIONAL_BELOW_TARGET")
        self.assertIsNone(exec_stale_backup["backup_assessment"]["verified_actual_balance"])

        # Refresh Backup (1) live balance observation to today -> BACKUP_VERIFIED_TARGET_READY
        state["accounts"]["1"]["points_updated_utc"] = f"{today.isoformat()}T01:00:00Z"
        exec_verified_backup = fixed_rotation.evaluate_monthly_slot_execution(
            2027,
            6,
            state,
            today,
            account_operational_fn=manager.account_operational_health,
            account_verification_fn=manager.account_session_verification_status,
            account_balance_fact_fn=manager.account_balance_verification_fact,
        )
        self.assertEqual(exec_verified_backup["slot_status"], "BACKUP_ACTIVATED")
        self.assertTrue(exec_verified_backup["backup_has_verified_target_balance"])
        self.assertEqual(exec_verified_backup["slot_execution_readiness"], "BACKUP_VERIFIED_TARGET_READY")
        self.assertEqual(exec_verified_backup["backup_assessment"]["verified_actual_balance"], 5000)

    def test_next_responsibility_month_before_during_and_after_window(self):
        # Before rotation starts: earliest upcoming responsibility from 2027-06
        panak_pre = fixed_rotation.next_responsibility_month(1, date(2026, 12, 8))
        self.assertEqual(panak_pre["responsibility_month"], "2027-06")
        self.assertEqual(panak_pre["responsibility_role"], "BACKUP")
        self.assertEqual(panak_pre["next_primary_month"], "2027-07")
        self.assertEqual(panak_pre["next_backup_month"], "2027-06")

        # Inside 2027-06 days 1..14: KIRTAN is active PRIMARY
        kirtan_in = fixed_rotation.next_responsibility_month(2, date(2027, 6, 5))
        self.assertEqual(kirtan_in["responsibility_month"], "2027-06")
        self.assertEqual(kirtan_in["responsibility_role"], "PRIMARY")
        self.assertEqual(kirtan_in["next_backup_month"], "2028-02")

        # After day 14 of 2027-06: KIRTAN next upcoming cycle is 2028-02 BACKUP / 2028-03 PRIMARY
        kirtan_post = fixed_rotation.next_responsibility_month(2, date(2027, 6, 15))
        self.assertEqual(kirtan_post["responsibility_month"], "2028-02")
        self.assertEqual(kirtan_post["responsibility_role"], "BACKUP")
        self.assertEqual(kirtan_post["next_primary_month"], "2028-03")

    def test_decision_matrix_insufficient_balance_unattributed_drop_and_overdue_recovery(self):
        # 1. Primary insufficient balance (<5000, freshly verified) stays PRIMARY_ACTIVE in recovery (no backup swap!)
        today_aim = date(2027, 6, 7)
        state: dict = {"accounts": {}}
        self._configure_all_nine_healthy(
            state, {2: 4300, 1: 5000}, observed_on=today_aim.isoformat()
        )
        res_low = fixed_rotation.evaluate_monthly_slot_execution(
            2027,
            6,
            state,
            today_aim,
            account_operational_fn=manager.account_operational_health,
            account_verification_fn=manager.account_session_verification_status,
            account_balance_fact_fn=manager.account_balance_verification_fact,
        )
        self.assertEqual(res_low["slot_status"], "PRIMARY_ACTIVE")
        self.assertEqual(res_low["active_account_id"], 2)
        self.assertEqual(
            res_low["slot_execution_readiness"],
            "PRIMARY_OPERATIONAL_BUILDING_OR_UNVERIFIED",
        )
        self.assertFalse(res_low["active_has_verified_target_balance"])

        # 2. Primary unattributed decrease blocks verified readiness without triggering backup swap while operational
        state["accounts"]["2"]["last_known_points"] = 5000
        state["accounts"]["2"]["last_balance_decrease"] = {
            "decrease_points": 200,
            "detected_at": f"{today_aim.isoformat()}T12:00:00+05:30",
        }
        res_drop = fixed_rotation.evaluate_monthly_slot_execution(
            2027,
            6,
            state,
            today_aim,
            account_operational_fn=manager.account_operational_health,
            account_verification_fn=manager.account_session_verification_status,
            account_balance_fact_fn=manager.account_balance_verification_fact,
        )
        self.assertEqual(res_drop["slot_status"], "PRIMARY_ACTIVE")
        self.assertTrue(res_drop["primary_assessment"]["unattributed_decrease"])
        self.assertIsNone(res_drop["primary_assessment"]["verified_actual_balance"])
        self.assertFalse(res_drop["primary_assessment"]["verified_target_ready"])
        self.assertFalse(res_drop["active_has_verified_target_balance"])

        # 3. Overdue recovery after Day 14 (2027-06-20) still keeps slot locked to KIRTAN/PANAK
        overdue_day = date(2027, 6, 20)
        state_overdue: dict = {"accounts": {}}
        self._configure_all_nine_healthy(
            state_overdue, {2: 4700, 1: 4950}, observed_on=overdue_day.isoformat()
        )
        state_overdue["accounts"]["2"]["manual_reauth_required"] = True
        res_overdue = fixed_rotation.evaluate_monthly_slot_execution(
            2027,
            6,
            state_overdue,
            overdue_day,
            account_operational_fn=manager.account_operational_health,
            account_verification_fn=manager.account_session_verification_status,
            account_balance_fact_fn=manager.account_balance_verification_fact,
        )
        self.assertEqual(res_overdue["slot_status"], "BACKUP_ACTIVATED")
        self.assertEqual(res_overdue["active_account_id"], 1)
        self.assertEqual(res_overdue["slot_execution_readiness"], "BACKUP_OPERATIONAL_BELOW_TARGET")


if __name__ == "__main__":
    unittest.main()
