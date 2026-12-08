"""Regression tests for the Telegram nine-account operations dashboard."""
from __future__ import annotations

import unittest
from datetime import date, timedelta
from unittest.mock import patch

import multi_account_manager as manager


TODAY = date(2026, 12, 8)
BALANCES = {
    2: 770,
    1: 400,
    3: 290,
    4: 380,
    5: 280,
    6: 130,
    7: 150,
    8: 150,
    9: 150,
}


class TelegramOperationsReportTests(unittest.TestCase):
    def make_state(self, *, partial_balances: bool = False) -> dict:
        accounts = {}
        for account_id in manager.ROTATION_ACCOUNT_IDS:
            balance = BALANCES[account_id]
            account = {
                "label": manager.account_display_name(account_id),
                "session_health": "healthy",
                "xiaomi_signed_dates": [TODAY.isoformat()],
                "claim_probation": {"automated_claim_days": [TODAY.isoformat()]},
            }
            if not partial_balances or account_id in (2, 1):
                if account_id == 2:
                    balance = 5000
                account["last_known_points"] = balance
                account["points_history"] = [
                    {
                        "date": (TODAY - timedelta(days=1)).isoformat(),
                        "points": max(0, balance - 10),
                    },
                    {"date": TODAY.isoformat(), "points": balance},
                ]
            accounts[str(account_id)] = account

        assignment = manager.get_monthly_assignment(2026, 12)
        assignment.update(
            slot_status="NOT_STARTED",
            next_scheduled_assignment=manager.get_monthly_assignment(2027, 6),
        )
        weekly = {}
        for account_id in manager.ROTATION_ACCOUNT_IDS:
            weekly[str(account_id)] = {
                "target_claims_per_week": 4,
                "status": "UNMEASURED",
                "today_claim_scheduled": True,
                "responsibility_month": "2027-06",
            }
        weekly["2"]["status"] = "TARGET_REACHED"
        weekly["2"]["target_claims_per_week"] = 7
        weekly["2"]["today_claim_scheduled"] = False

        return {
            "accounts": accounts,
            "current_monthly_slot": assignment,
            "weekly_pace_review": {
                "period_start_date": TODAY.isoformat(),
                "next_review_date": "2026-12-15",
            },
            "last_run_summary": {"weekly_pace": weekly},
            "latest_reasoning_cycle": {
                "accounts": [
                    {
                        "account_id": account_id,
                        "calculation": {
                            "target_claims_per_week": weekly[str(account_id)][
                                "target_claims_per_week"
                            ],
                            "pace_status": weekly[str(account_id)]["status"],
                            "calendar_context": {
                                "responsibility_month": "2027-06",
                                "responsibility_role": (
                                    "PRIMARY" if account_id == 2 else "BACKUP"
                                ),
                            },
                        },
                    }
                    for account_id in manager.ROTATION_ACCOUNT_IDS
                ]
            },
        }

    def make_results(self, *, diagnostic: bool = False) -> list[dict]:
        results = []
        for account_id in manager.ROTATION_ACCOUNT_IDS:
            result = "DIAGNOSTIC_ONLY" if diagnostic else (
                "ALREADY_CLAIMED_NO_ACTION"
                if account_id == 4
                else "DAILY_CLAIM_VERIFIED_POINTS_INCREASED"
            )
            results.append({
                "account_id": account_id,
                "configured": True,
                "enabled": True,
                "result": result,
                "exit_code": 0,
            })
        return results

    def render(self, state: dict, results: list[dict]) -> str:
        return manager.format_manager_telegram_summary(
            results=results,
            state=state,
            schedule={},
            today=TODAY,
            mode="claim",
            target_points=5000,
            next_month_plan=state.get("current_monthly_slot", {}),
            failures=0,
        )

    def test_full_dashboard_shows_rotation_progress_weekly_pace_and_release(self):
        state = self.make_state()
        with patch.dict(
            manager.os.environ,
            {
                "XIAOMI_ADAPTIVE_CLAIMS_RELEASED": "true",
                "XIAOMI_AUTOMATION_TERMS_CONFIRMED": "true",
            },
            clear=False,
        ):
            message = self.render(state, self.make_results())

        self.assertIn("🔥 XIAOMI REWARDS", message)
        self.assertIn("🔥 XIAOMI DAILY OPERATIONS REPORT", message)
        self.assertIn("Check-ins verified: 9/9", message)
        self.assertIn("Bot-confirmed claims today: 9", message)
        self.assertIn("Final verification: 1 already claimed", message)
        self.assertIn("KIRTAN (A2) — 5,000/5,000 (100.0%) | remaining 0", message)
        self.assertIn("PANAK (A1) — 400/5,000 (8.0%) | remaining 4,600", message)
        self.assertIn("Daily Δ: +10", message)
        self.assertIn("Claim: Already claimed", message)
        self.assertIn("Session: healthy", message)
        self.assertIn("Current month: 2026-12 | rotation NOT STARTED", message)
        self.assertIn("First assignment: 2027-06 | Primary KIRTAN (A2) | Backup PANAK (A1)", message)
        self.assertIn("KIRTAN A2 → PANAK A1 → MAYUR A3 → DEV A4", message)
        self.assertIn("Cycle: 08 Dec–14 Dec 2026 | next review: 2026-12-15", message)
        self.assertIn("KIRTAN (A2): 1/7 verified | TARGET_REACHED", message)
        self.assertIn("TARGET_REACHED never disables daily activity.", message)
        self.assertIn("Daily check-in release: RELEASED | global switch ON", message)
        self.assertIn("Credit-ledger forecast readiness: 0/9", message)
        self.assertIn("Claim and already-claimed counters can overlap across retries", message)
        self.assertNotIn("DAILY_CLAIM_VERIFIED_POINTS_INCREASED", message)
        self.assertNotIn("ALREADY_CLAIMED_NO_ACTION", message)

    def test_partial_balance_history_reports_only_comparable_accounts(self):
        state = self.make_state(partial_balances=True)
        accounts = state["accounts"]
        for account_id in (2, 1):
            if account_id == 2:
                current = 5000
            else:
                current = 400
            accounts[str(account_id)]["points_history"] = [
                {"date": (TODAY - timedelta(days=1)).isoformat(), "points": current - 10},
                {"date": TODAY.isoformat(), "points": current},
            ]

        message = self.render(state, self.make_results(diagnostic=True))

        self.assertIn("Daily balance movement: +20 Mi Points (2/9 balances compared)", message)
        self.assertIn("Matched snapshots only; this is not a nine-account total.", message)
        self.assertIn("MAYUR (A3) — balance unverified", message)
        self.assertNotIn("MAYUR (A3) — 290/5,000", message)

    def test_missing_history_does_not_manufacture_balances_or_pace_counts(self):
        state = {
            "accounts": {
                str(account_id): {
                    "label": manager.account_display_name(account_id),
                    "last_known_points": 900,
                    "session_health": "healthy",
                }
                for account_id in manager.ROTATION_ACCOUNT_IDS
            }
        }
        results = [
            {
                "account_id": account_id,
                "configured": False,
                "enabled": False,
                "result": "SKIPPED_MISSING_SESSION_SECRET",
            }
            for account_id in manager.ROTATION_ACCOUNT_IDS
        ]
        with patch.dict(
            manager.os.environ,
            {
                "XIAOMI_ADAPTIVE_CLAIMS_RELEASED": "false",
                "XIAOMI_AUTOMATION_TERMS_CONFIRMED": "false",
            },
            clear=False,
        ):
            message = manager.format_manager_telegram_summary(
                results, state, {}, TODAY, "claim", 5000, {}, 9
            )

        self.assertIn("KIRTAN (A2) — balance unverified", message)
        self.assertIn("KIRTAN (A2): ?/? verified | UNMEASURED", message)
        self.assertIn("Daily check-in release: HOLD | global switch OFF", message)
        self.assertNotIn("KIRTAN (A2) — 900/5,000", message)
        self.assertNotIn("0/7 verified", message)


if __name__ == "__main__":
    unittest.main()
