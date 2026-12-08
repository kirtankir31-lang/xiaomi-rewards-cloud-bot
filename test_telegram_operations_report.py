"""Regression tests for the Telegram nine-account operations dashboard."""
from __future__ import annotations

import copy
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
                "last_session_verified_at": f"{TODAY.isoformat()}T01:00:00Z",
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
                "browser_launched": True,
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
        env_vars = {
            "XIAOMI_ADAPTIVE_CLAIMS_RELEASED": "true",
            "XIAOMI_AUTOMATION_TERMS_CONFIRMED": "true",
        }
        for aid in manager.ROTATION_ACCOUNT_IDS:
            env_vars[f"MI_STORAGE_STATE_ACCOUNT{aid}_B64"] = f"mock-b64-{aid}"
            env_vars[f"ENABLE_DAILY_CLAIM_ACCOUNT{aid}"] = "true"
        with patch.dict(
            manager.os.environ,
            env_vars,
            clear=False,
        ):
            message = self.render(state, self.make_results())

        self.assertIn("🔥 XIAOMI REWARDS", message)
        self.assertIn("🔥 XIAOMI DAILY OPERATIONS REPORT", message)
        self.assertIn("Check-ins verified: 9/9", message)
        self.assertIn("Bot-confirmed claims today: 9", message)
        self.assertIn("Live browser already-claimed results: 1", message)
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

    def test_formatter_is_strictly_read_only_and_leaves_input_state_unchanged(self):
        state = {
            "accounts": {
                "2": {
                    "label": "KIRTAN",
                    "last_known_points": 4500,
                    "points_updated_utc": f"{TODAY.isoformat()}T01:00:00Z",
                }
            }
        }
        snapshot_before = copy.deepcopy(state)
        message = manager.format_manager_telegram_summary(
            [{"account_id": 2, "configured": True, "enabled": True, "result": "DIAGNOSTIC_ONLY"}],
            state,
            {},
            TODAY,
            "diagnostic",
            5000,
            {},
            0,
        )
        self.assertEqual(state, snapshot_before)
        self.assertNotIn("1", state["accounts"])
        self.assertNotIn("mi_points_ledger", state["accounts"]["2"])
        self.assertIn("Daily check-in release: DIAGNOSTIC ONLY", message)

    def test_signed_today_precedence_consistent_across_fleet_and_account_rows(self):
        # Test all 7 cases: signed_dates today, signed_dates non-empty missing today,
        # signed_dates missing, same-day streak True, stale streak True, diagnostic, legacy result fallback.
        yesterday = (TODAY - timedelta(days=1)).isoformat()
        state = {
            "accounts": {
                # A2: signed_dates includes today
                "2": {"xiaomi_signed_dates": [TODAY.isoformat()]},
                # A1: signed_dates exists (yesterday) & omits today -> NOT VERIFIED even if result says ALREADY_CLAIMED
                "1": {"xiaomi_signed_dates": [yesterday]},
                # A3: signed_dates missing + same-day streak True -> VERIFIED
                "3": {
                    "xiaomi_streak_observed_at": f"{TODAY.isoformat()}T01:00:00+05:30",
                    "xiaomi_has_signed_today": True,
                },
                # A4: signed_dates missing + stale streak True -> NOT VERIFIED under DIAGNOSTIC_ONLY
                "4": {
                    "xiaomi_streak_observed_at": f"{yesterday}T01:00:00+05:30",
                    "xiaomi_has_signed_today": True,
                },
                # A5: signed_dates missing + DIAGNOSTIC_ONLY -> NOT VERIFIED
                "5": {},
                # A6: signed_dates missing + explicit claim result -> VERIFIED fallback
                "6": {},
            }
        }
        results = [
            {"account_id": 2, "configured": True, "enabled": True, "result": "DIAGNOSTIC_ONLY"},
            {"account_id": 1, "configured": True, "enabled": True, "result": "ALREADY_CLAIMED_NO_ACTION"},
            {"account_id": 3, "configured": True, "enabled": True, "result": "DIAGNOSTIC_ONLY"},
            {"account_id": 4, "configured": True, "enabled": True, "result": "DIAGNOSTIC_ONLY"},
            {"account_id": 5, "configured": True, "enabled": True, "result": "DIAGNOSTIC_ONLY"},
            {"account_id": 6, "configured": True, "enabled": True, "result": "DAILY_CLAIM_VERIFIED_POINTS_INCREASED"},
        ]
        msg = self.render(state, results)
        # Exactly 3 verified accounts: A2, A3, A6 (never A1 or stale A4 or A5)
        self.assertIn("Check-ins verified: 3/9", msg)
        self.assertIn("KIRTAN (A2) — balance unverified\n  Daily Δ: unavailable | Check-in: VERIFIED", msg)
        self.assertIn("PANAK (A1) — balance unverified\n  Daily Δ: unavailable | Check-in: NOT CONFIRMED", msg)
        self.assertIn("MAYUR (A3) — balance unverified\n  Daily Δ: unavailable | Check-in: VERIFIED", msg)
        self.assertIn("DEV (A4) — balance unverified\n  Daily Δ: unavailable | Check-in: NOT CONFIRMED", msg)
        self.assertIn("MAHENDRA (A5) — balance unverified\n  Daily Δ: unavailable | Check-in: NOT CONFIRMED", msg)
        self.assertIn("HIRAL (A6) — balance unverified\n  Daily Δ: unavailable | Check-in: VERIFIED", msg)

    def test_duplicate_retry_results_deduplicate_counts_and_preserve_latest_outcome(self):
        # Account 2 had bot-confirmed claim on attempt 1 + ALREADY_CLAIMED on retry 2.
        # Account 1 had ALREADY_CLAIMED on attempt 1 + ERROR on retry 2 -> not counted in final already claimed.
        results = [
            {"account_id": 2, "configured": True, "enabled": True, "browser_launched": True, "result": "DAILY_CLAIM_VERIFIED_POINTS_INCREASED"},
            {"account_id": 2, "configured": True, "enabled": True, "browser_launched": True, "result": "ALREADY_CLAIMED_NO_ACTION"},
            {"account_id": 1, "configured": True, "enabled": True, "browser_launched": True, "result": "ALREADY_CLAIMED_NO_ACTION"},
            {"account_id": 1, "configured": True, "enabled": True, "browser_launched": True, "result": "ERROR_TIMEOUT"},
        ]
        msg = self.render({"accounts": {}}, results)
        self.assertIn("Accounts processed: 2/9", msg)
        self.assertIn("Fresh browser checks: 2/9", msg)
        self.assertIn("Check-ins verified: 1/9", msg)
        self.assertIn("Bot-confirmed claims today: 1", msg)
        self.assertIn("Live browser already-claimed results: 1", msg)

    def test_current_run_weekly_pace_beats_stale_last_run_summary_and_active_rotation(self):
        june_day = date(2027, 6, 3)
        state = self.make_state()
        # Stale previous-day last_run_summary with old cadence/status must be ignored
        state["last_run_summary"] = {
            "date_ist": "2027-06-02",
            "weekly_pace": {
                "2": {"target_claims_per_week": 3, "status": "BEHIND", "today_claim_scheduled": False},
            },
        }
        state["accounts"]["2"]["xiaomi_signed_dates"] = []
        state["accounts"]["2"]["weekly_pace"] = {
            "target_claims_per_week": 7,
            "status": "TARGET_REACHED",
            "planned_claim_dates": ["2027-06-03", "2027-06-04"],
            "responsibility_month": "2027-06",
            "responsibility_role": "PRIMARY",
        }
        state["latest_reasoning_cycle"]["accounts"][0]["weekly_pace_report"] = {
            "planned_claim_today": True,
            "planned_claim_reason": "WEEKLY_PACE_DAILY_CLAIM",
            "target_claims_per_week": 7,
            "pace_status": "TARGET_REACHED",
            "responsibility_month": "2027-06",
            "responsibility_role": "PRIMARY",
        }
        active_slot = manager.get_monthly_assignment(2027, 6)
        active_slot.update(
            slot_status="BACKUP_ACTIVATED",
            active_account_id=1,
            active_label="PANAK",
            active_role="BACKUP",
        )
        msg = manager.format_manager_telegram_summary(
            results=[{"account_id": 2, "configured": True, "enabled": True, "result": "DIAGNOSTIC_ONLY"}],
            state=state,
            schedule={},
            today=june_day,
            mode="claim",
            target_points=5000,
            next_month_plan=active_slot,
            failures=0,
        )
        self.assertIn("Current slot: 2027-06 | BACKUP_ACTIVATED", msg)
        self.assertIn("Active account: PANAK | role: BACKUP", msg)
        self.assertIn("KIRTAN (A2): 0/7 verified | TARGET_REACHED | planned today | slot 2027-06 PRIMARY | daily activity continues", msg)
        self.assertNotIn("0/3 verified", msg)

    def test_worst_case_nine_account_report_fits_limit_and_splitter_prevents_truncation(self):
        state = self.make_state()
        for aid in manager.ROTATION_ACCOUNT_IDS:
            acc = state["accounts"][str(aid)]
            acc["session_health"] = "degraded"
            acc["last_known_points"] = -5  # malformed negative
            acc.pop("points_history", None)
        results = [
            {
                "account_id": aid,
                "configured": True,
                "enabled": True,
                "result": "ERROR_TIMEOUT",
            }
            for aid in manager.ROTATION_ACCOUNT_IDS
        ]
        worst = self.render(state, results)
        self.assertLessEqual(len(worst), 3900)
        self.assertIn("Run errors: 0", worst)
        self.assertIn("1. FLEET OVERVIEW", worst)
        self.assertIn("6. ALERTS & SYSTEM HEALTH", worst)

        oversized = worst + "\n\n" + "\n".join(f"• Extra notice line {i} — unicode ✓ 🔥" for i in range(80))
        self.assertGreater(len(oversized), 3900)
        chunks = manager.split_telegram_message(oversized, max_chars=3900)
        self.assertGreaterEqual(len(chunks), 2)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 3900)
        self.assertEqual("\n".join(chunks), oversized)

    def test_session_health_matches_account_session_verification_status(self):
        state = {
            "accounts": {
                # A2: healthy + valid verification timestamp + configured + enabled -> VERIFIED ("healthy")
                "2": {
                    "label": "KIRTAN",
                    "session_health": "healthy",
                    "last_session_verified_at": f"{TODAY.isoformat()}T01:00:00Z",
                },
                # A1: healthy status WITHOUT last_session_verified_at -> unverified ("not confirmed")
                "1": {
                    "label": "PANAK",
                    "session_health": "healthy",
                },
                # A3: healthy + timestamp, but MISSING session configuration -> "not confirmed"
                "3": {
                    "label": "MAYUR",
                    "session_health": "healthy",
                    "last_session_verified_at": f"{TODAY.isoformat()}T01:00:00Z",
                },
                # A4: healthy + timestamp + config, but DISABLED account -> "claims disabled"
                "4": {
                    "label": "DEV",
                    "session_health": "healthy",
                    "last_session_verified_at": f"{TODAY.isoformat()}T01:00:00Z",
                },
                # A5: degraded session -> "degraded"
                "5": {
                    "label": "MAHENDRA",
                    "session_health": "degraded",
                    "last_session_verified_at": f"{TODAY.isoformat()}T01:00:00Z",
                },
                # A6: manual reauthentication required -> "login required"
                "6": {
                    "label": "HIRAL",
                    "session_health": "healthy",
                    "manual_reauth_required": True,
                    "last_session_verified_at": f"{TODAY.isoformat()}T01:00:00Z",
                },
                # A7..A9: verified healthy as well, so total Healthy sessions == 4/9 (A2, A7, A8, A9)
                "7": {
                    "label": "VIMAL",
                    "session_health": "healthy",
                    "last_session_verified_at": f"{TODAY.isoformat()}T01:00:00Z",
                },
                "8": {
                    "label": "VIKAS",
                    "session_health": "healthy",
                    "last_session_verified_at": f"{TODAY.isoformat()}T01:00:00Z",
                },
                "9": {
                    "label": "DHAVAL",
                    "session_health": "healthy",
                    "last_session_verified_at": f"{TODAY.isoformat()}T01:00:00Z",
                },
            }
        }
        mock_env = {
            "MI_STORAGE_STATE_ACCOUNT1_B64": "mock-secret-a1",
            "ENABLE_DAILY_CLAIM_ACCOUNT1": "true",
            "MI_STORAGE_STATE_ACCOUNT2_B64": "mock-secret-a2",
            "ENABLE_DAILY_CLAIM_ACCOUNT2": "true",
            # A3 missing secret intentionally
            "MI_STORAGE_STATE_ACCOUNT3_B64": "",
            "ENABLE_DAILY_CLAIM_ACCOUNT3": "true",
            # A4 disabled intentionally
            "MI_STORAGE_STATE_ACCOUNT4_B64": "mock-secret-a4",
            "ENABLE_DAILY_CLAIM_ACCOUNT4": "false",
            # A5..A9 configured and enabled
            "MI_STORAGE_STATE_ACCOUNT5_B64": "mock-secret-a5",
            "ENABLE_DAILY_CLAIM_ACCOUNT5": "true",
            "MI_STORAGE_STATE_ACCOUNT6_B64": "mock-secret-a6",
            "ENABLE_DAILY_CLAIM_ACCOUNT6": "true",
            "MI_STORAGE_STATE_ACCOUNT7_B64": "mock-secret-a7",
            "ENABLE_DAILY_CLAIM_ACCOUNT7": "true",
            "MI_STORAGE_STATE_ACCOUNT8_B64": "mock-secret-a8",
            "ENABLE_DAILY_CLAIM_ACCOUNT8": "true",
            "MI_STORAGE_STATE_ACCOUNT9_B64": "mock-secret-a9",
            "ENABLE_DAILY_CLAIM_ACCOUNT9": "true",
        }
        results = [
            {
                "account_id": aid,
                "configured": aid != 3,
                "enabled": aid not in (3, 4),
                "result": "DIAGNOSTIC_ONLY" if aid not in (3, 4) else "SKIPPED_CLAIMS_DISABLED",
            }
            for aid in manager.ROTATION_ACCOUNT_IDS
        ]
        with patch.dict(manager.os.environ, {
            **mock_env,
            "XIAOMI_ADAPTIVE_CLAIMS_RELEASED": "false",
            "XIAOMI_AUTOMATION_TERMS_CONFIRMED": "false",
        }, clear=False):
            msg = self.render(state, results)
            # Safety gate function MUST stay strict on CLAIMS_DISABLED and MISSING_SESSION_SECRET
            self.assertEqual(manager.account_session_verification_status(4, state), (False, "CLAIMS_DISABLED"))
            self.assertEqual(manager.account_session_verification_status(3, state), (False, "MISSING_SESSION_SECRET"))
            self.assertEqual(manager.account_session_verification_status(2, state), (True, "VERIFIED"))

        # Healthy sessions: A2, A4 (claims disabled yet session healthy!), A7, A8, A9 -> 5/9
        self.assertIn("Healthy sessions: 5/9", msg)
        self.assertIn("Daily check-in release: HOLD | global switch OFF", msg)
        self.assertIn("KIRTAN (A2) — balance unverified\n  Daily Δ: unavailable | Check-in: NOT CONFIRMED | Claim: Monitoring only | Session: healthy | Account claims: enabled", msg)
        self.assertIn("PANAK (A1) — balance unverified\n  Daily Δ: unavailable | Check-in: NOT CONFIRMED | Claim: Monitoring only | Session: not confirmed | Account claims: enabled", msg)
        self.assertIn("MAYUR (A3) — balance unverified\n  Daily Δ: unavailable | Check-in: NOT CONFIRMED | Claim: Claims held | Session: not confirmed | Account claims: enabled", msg)
        self.assertIn("DEV (A4) — balance unverified\n  Daily Δ: unavailable | Check-in: NOT CONFIRMED | Claim: Claims held | Session: healthy | Account claims: disabled", msg)
        self.assertIn("MAHENDRA (A5) — balance unverified\n  Daily Δ: unavailable | Check-in: NOT CONFIRMED | Claim: Monitoring only | Session: degraded | Account claims: enabled", msg)
        self.assertIn("HIRAL (A6) — balance unverified\n  Daily Δ: unavailable | Check-in: NOT CONFIRMED | Claim: Monitoring only | Session: login required | Account claims: enabled", msg)
        for leaked in ("mock-secret", "MI_STORAGE_STATE"):
            self.assertNotIn(leaked, msg)

    def test_utc_to_ist_observation_freshness_across_all_schedules_and_midnight(self):
        # Case A: 00:07 IST run (2026-12-07T18:37:00Z -> 2026-12-08 00:07 IST) -> FRESH on 2026-12-08
        # Case B: 02:17 IST run (2026-12-07T20:47:00Z -> 2026-12-08 02:17 IST) -> FRESH on 2026-12-08
        # Case C: 06:39 IST run (2026-12-08T01:09:00Z -> 2026-12-08 06:39 IST) -> FRESH on 2026-12-08
        # Case D: genuinely previous India day (2026-12-07T18:00:00Z -> 2026-12-07 23:30 IST) -> NOT fresh
        # Case E: crosses India midnight (started 18:32Z -> 23:02 IST, finished 18:38Z -> 00:08 IST) -> FRESH
        # Case F: malformed timestamp -> NOT fresh
        # Case G: missing timestamps with browser_launched=True only -> NOT fresh
        # Case H: date-only observed_on="2026-12-08" -> FRESH; prior "2026-12-07" -> NOT fresh
        results = [
            {"account_id": 2, "configured": True, "enabled": True, "browser_launched": True, "result": "ALREADY_CLAIMED_NO_ACTION", "finished_utc": "2026-12-07T18:37:00Z", "after_points": 770},
            {"account_id": 1, "configured": True, "enabled": True, "browser_launched": True, "result": "ALREADY_CLAIMED_NO_ACTION", "finished_utc": "2026-12-07T20:47:00Z", "after_points": 410},
            {"account_id": 3, "configured": True, "enabled": True, "browser_launched": True, "result": "DAILY_CLAIM_VERIFIED_POINTS_INCREASED", "finished_utc": "2026-12-08T01:09:00Z", "after_points": 290},
            {"account_id": 4, "configured": True, "enabled": True, "browser_launched": True, "result": "DIAGNOSTIC_ONLY", "finished_utc": "2026-12-07T18:00:00Z", "after_points": 380},
            {"account_id": 5, "configured": True, "enabled": True, "browser_launched": True, "result": "DIAGNOSTIC_ONLY", "started_utc": "2026-12-07T18:32:00Z", "finished_utc": "2026-12-07T18:38:00Z", "after_points": 280},
            {"account_id": 6, "configured": True, "enabled": True, "browser_launched": True, "result": "DIAGNOSTIC_ONLY", "finished_utc": "not-a-timestamp", "after_points": 130},
            {"account_id": 7, "configured": True, "enabled": True, "browser_launched": True, "result": "DAILY_CLAIM_VERIFIED_POINTS_INCREASED", "after_points": 150},
            {"account_id": 8, "configured": True, "enabled": True, "browser_launched": True, "result": "DIAGNOSTIC_ONLY", "observed_on": "2026-12-08", "after_points": 160},
            {"account_id": 9, "configured": True, "enabled": True, "browser_launched": True, "result": "DIAGNOSTIC_ONLY", "observed_on": "2026-12-08T00:05:00+05:30", "after_points": 170},
        ]
        msg = self.render({"accounts": {}}, results)
        self.assertIn("KIRTAN (A2) — 770/5,000", msg)
        self.assertIn("PANAK (A1) — 410/5,000", msg)
        self.assertIn("MAYUR (A3) — 290/5,000", msg)
        self.assertIn("DEV (A4) — balance unverified", msg)
        self.assertIn("MAHENDRA (A5) — 280/5,000", msg)
        self.assertIn("HIRAL (A6) — balance unverified", msg)
        self.assertIn("VIMAL (A7) — balance unverified", msg)
        self.assertIn("VIKAS (A8) — 160/5,000", msg)
        self.assertIn("DHAVAL (A9) — 170/5,000", msg)

    def test_distinguishes_fresh_browser_checks_from_reused_state_and_non_browser_skips(self):
        # Mixed 5 fresh browser checks + 4 saved-state reuses
        mixed = [
            {"account_id": aid, "configured": True, "enabled": True, "browser_launched": True, "result": "ALREADY_CLAIMED_NO_ACTION", "finished_utc": "2026-12-08T01:09:00Z"}
            for aid in (2, 1, 3, 4, 5)
        ] + [
            {"account_id": aid, "configured": True, "enabled": True, "browser_launched": False, "result": "ALREADY_CLAIMED_NO_ACTION", "decision_reason": "FRESH_SIGNED_TODAY_STATE_REUSED"}
            for aid in (6, 7, 8, 9)
        ]
        msg_mix = self.render({"accounts": {}}, mixed)
        self.assertIn("Accounts processed: 9/9", msg_mix)
        self.assertIn("Fresh browser checks: 5/9", msg_mix)
        self.assertIn("Same-day signed states reused: 4/9", msg_mix)
        self.assertIn("Live browser already-claimed results: 5", msg_mix)
        self.assertIn("KIRTAN (A2) — balance unverified\n  Daily Δ: unavailable | Check-in: VERIFIED | Claim: Already claimed", msg_mix)
        self.assertIn("HIRAL (A6) — balance unverified\n  Daily Δ: unavailable | Check-in: VERIFIED | Claim: Reused same-day signed state", msg_mix)

        # All 9 reused same-day state -> 0 fresh browser checks, 0 live already-claimed
        all_reused = [
            {"account_id": aid, "configured": True, "enabled": True, "browser_launched": False, "result": "ALREADY_CLAIMED_NO_ACTION", "decision_reason": "FRESH_SIGNED_TODAY_STATE_REUSED"}
            for aid in manager.ROTATION_ACCOUNT_IDS
        ]
        msg_reused = self.render({"accounts": {}}, all_reused)
        self.assertIn("Accounts processed: 9/9", msg_reused)
        self.assertIn("Fresh browser checks: 0/9", msg_reused)
        self.assertIn("Same-day signed states reused: 9/9", msg_reused)
        self.assertIn("Live browser already-claimed results: 0", msg_reused)

        # Disabled, missing-secret, pacing-wait, unknown non-browser, stale reuse, and browser+retry overlap
        edge_results = [
            # A2: browser launched attempt 1 + reused attempt 2 -> 1 processed, 1 fresh browser, 1 reused, 0 live already claimed (latest is reuse)
            {"account_id": 2, "configured": True, "enabled": True, "browser_launched": True, "result": "DIAGNOSTIC_ONLY"},
            {"account_id": 2, "configured": True, "enabled": True, "browser_launched": False, "result": "ALREADY_CLAIMED_NO_ACTION", "decision_reason": "FRESH_SIGNED_TODAY_STATE_REUSED"},
            # A1: disabled
            {"account_id": 1, "configured": True, "enabled": False, "browser_launched": False, "result": "SKIPPED_CLAIMS_DISABLED"},
            # A3: missing secret
            {"account_id": 3, "configured": False, "enabled": False, "browser_launched": False, "result": "SKIPPED_MISSING_SESSION_SECRET"},
            # A4: pacing wait
            {"account_id": 4, "configured": True, "enabled": True, "browser_launched": False, "result": "SKIPPED_PACING_WAIT"},
            # A5: unknown non-browser already-claimed without FRESH_SIGNED_TODAY_STATE_REUSED
            {"account_id": 5, "configured": True, "enabled": True, "browser_launched": False, "result": "ALREADY_CLAIMED_NO_ACTION", "decision_reason": "OTHER"},
            # A6: stale prior-day reuse record -> must not count as current-day reuse
            {"account_id": 6, "configured": True, "enabled": True, "browser_launched": False, "result": "ALREADY_CLAIMED_NO_ACTION", "decision_reason": "FRESH_SIGNED_TODAY_STATE_REUSED", "finished_utc": "2026-12-07T18:00:00Z"},
        ]
        msg_edge = self.render({"accounts": {}}, edge_results)
        self.assertIn("Accounts processed: 5/9", msg_edge)
        self.assertIn("Fresh browser checks: 1/9", msg_edge)
        self.assertIn("Same-day signed states reused: 1/9", msg_edge)
        self.assertIn("Live browser already-claimed results: 0", msg_edge)
        self.assertIn("Claim: No browser check (source unconfirmed)", msg_edge)

    def test_strict_balance_freshness_rejects_started_utc_or_unverified_provenance(self):
        results = [
            # A2: started today, NO finished_utc, NO observed_on -> unverified
            {"account_id": 2, "configured": True, "enabled": True, "browser_launched": True, "result": "DIAGNOSTIC_ONLY", "started_utc": "2026-12-08T01:09:00Z", "after_points": 770},
            # A1: started today, browser launched, after_points populated, NO observation timestamp -> unverified
            {"account_id": 1, "configured": True, "enabled": True, "browser_launched": True, "result": "DAILY_CLAIM_VERIFIED_POINTS_INCREASED", "started_utc": "2026-12-07T18:37:00Z", "after_points": 410},
            # A3: provenance says fresh_child_browser_observation WITHOUT observation date -> unverified
            {"account_id": 3, "configured": True, "enabled": True, "browser_launched": True, "result": "DIAGNOSTIC_ONLY", "balance_observation_provenance": "fresh_child_browser_observation", "after_points": 290},
            # A4: provenance + matching balance_observed_ist_date == 2026-12-08 -> VERIFIED
            {"account_id": 4, "configured": True, "enabled": True, "browser_launched": True, "result": "DIAGNOSTIC_ONLY", "balance_observation_provenance": "fresh_child_browser_observation", "balance_observed_ist_date": "2026-12-08", "after_points": 380},
            # A5: valid finished_utc (crosses UTC date -> 2026-12-08 00:07 IST) -> VERIFIED
            {"account_id": 5, "configured": True, "enabled": True, "browser_launched": True, "result": "DIAGNOSTIC_ONLY", "finished_utc": "2026-12-07T18:37:00Z", "after_points": 280},
            # A6: valid observed_on ("2026-12-08") -> VERIFIED
            {"account_id": 6, "configured": True, "enabled": True, "browser_launched": True, "result": "DIAGNOSTIC_ONLY", "observed_on": "2026-12-08", "after_points": 130},
            # A7: stale observation (yesterday IST) -> unverified
            {"account_id": 7, "configured": True, "enabled": True, "browser_launched": True, "result": "DIAGNOSTIC_ONLY", "finished_utc": "2026-12-07T18:00:00Z", "after_points": 150},
        ]
        msg = self.render({"accounts": {}}, results)
        self.assertIn("KIRTAN (A2) — balance unverified", msg)
        self.assertIn("PANAK (A1) — balance unverified", msg)
        self.assertIn("MAYUR (A3) — balance unverified", msg)
        self.assertIn("DEV (A4) — 380/5,000", msg)
        self.assertIn("MAHENDRA (A5) — 280/5,000", msg)
        self.assertIn("HIRAL (A6) — 130/5,000", msg)
        self.assertIn("VIMAL (A7) — balance unverified", msg)

    def test_session_verification_timestamp_validation(self):
        state = {
            "accounts": {
                # A2: prior-day valid ISO timestamp with +05:30 offset -> STILL healthy
                "2": {"session_health": "healthy", "last_session_verified_at": "2026-12-01T19:26:47+05:30"},
                # A1: prior valid Z ISO timestamp -> STILL healthy
                "1": {"session_health": "healthy", "last_session_verified_at": "2026-12-02T01:00:00Z"},
                # A3: malformed string -> not confirmed
                "3": {"session_health": "healthy", "last_session_verified_at": "not-a-timestamp"},
                # A4: empty/whitespace -> not confirmed
                "4": {"session_health": "healthy", "last_session_verified_at": "   "},
                # A5: date-only without time -> not confirmed
                "5": {"session_health": "healthy", "last_session_verified_at": "2026-12-08"},
                # A6: None -> not confirmed
                "6": {"session_health": "healthy", "last_session_verified_at": None},
            }
        }
        mock_env = {
            f"MI_STORAGE_STATE_ACCOUNT{aid}_B64": f"mock-secret-{aid}"
            for aid in manager.ROTATION_ACCOUNT_IDS
        }
        for aid in manager.ROTATION_ACCOUNT_IDS:
            mock_env[f"ENABLE_DAILY_CLAIM_ACCOUNT{aid}"] = "true"
        with patch.dict(manager.os.environ, mock_env, clear=False):
            msg = self.render(state, [])
            # Claim-safety helper remains unchanged
            self.assertEqual(manager.account_session_verification_status(2, state), (True, "VERIFIED"))
        self.assertIn("Healthy sessions: 2/9", msg)
        self.assertIn("KIRTAN (A2) — balance unverified\n  Daily Δ: unavailable | Check-in: NOT CONFIRMED | Claim: No result recorded | Session: healthy", msg)
        self.assertIn("PANAK (A1) — balance unverified\n  Daily Δ: unavailable | Check-in: NOT CONFIRMED | Claim: No result recorded | Session: healthy", msg)
        self.assertIn("MAYUR (A3) — balance unverified\n  Daily Δ: unavailable | Check-in: NOT CONFIRMED | Claim: No result recorded | Session: not confirmed", msg)
        self.assertIn("DEV (A4) — balance unverified\n  Daily Δ: unavailable | Check-in: NOT CONFIRMED | Claim: No result recorded | Session: not confirmed", msg)
        self.assertIn("MAHENDRA (A5) — balance unverified\n  Daily Δ: unavailable | Check-in: NOT CONFIRMED | Claim: No result recorded | Session: not confirmed", msg)
        self.assertIn("HIRAL (A6) — balance unverified\n  Daily Δ: unavailable | Check-in: NOT CONFIRMED | Claim: No result recorded | Session: not confirmed", msg)


if __name__ == "__main__":
    unittest.main()
