"""Regression tests for the Telegram nine-account operations dashboard."""
from __future__ import annotations

import copy
import io
import json
import tempfile
import unittest
from pathlib import Path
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
        self.assertIn("DAILY OPERATIONS REPORT", message)
        self.assertRegex(message, r"Check-ins / bot\s*│\s*9/9 \| 9 bot")
        self.assertRegex(message, r"Already claimed\s*│\s*1\b")
        self.assertRegex(message, r"│ KIRTAN A2\s*│\s*5,000 │\s*100\.0% │\s*0 │")
        self.assertRegex(message, r"│ PANAK A1\s*│\s*400 │\s*8\.0% │\s*4,600 │\s*\+10 │")
        self.assertIn("A4: VERIFIED | Already claimed | healthy", message)
        self.assertRegex(message, r"Status\s*│\s*NOT STARTED")
        self.assertRegex(message, r"Current month\s*│\s*December 2026")
        self.assertRegex(message, r"Rotation begins\s*│\s*2027-06")
        self.assertRegex(message, r"First primary\s*│\s*KIRTAN \(A2\)")
        self.assertRegex(message, r"First backup\s*│\s*PANAK \(A1\)")
        self.assertIn("KIRTAN → PANAK → MAYUR → DEV → MAHENDRA → HIRAL → VIMAL → VIKAS → DHAVAL → repeat.", message)
        self.assertIn("Cycle: 08–14 December 2026 | Next review: 2026-12-15", message)
        self.assertRegex(message, r"│ KIRTAN A2\s*│\s*1/7 │\s*TARGET_REACHED\s*│\s*Verified")
        self.assertIn("TARGET_REACHED never disables daily activity.", message)
        self.assertRegex(message, r"Daily check-in release\s*│\s*RELEASED")
        self.assertRegex(message, r"Global release switch\s*│\s*ON")
        self.assertRegex(message, r"Credit-ledger ready\s*│\s*0/9")
        self.assertIn("Already-claimed checks & claims can overlap; do not add.", message)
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

        self.assertRegex(message, r"Balance change\s*│\s*\+20 \(2/9\)")
        self.assertIn("Matched snapshots only; not a 9-account total.", message)
        self.assertRegex(message, r"│ MAYUR A3\s*│\s*unverif │")
        self.assertNotRegex(message, r"│ MAYUR A3\s*│\s*290 │")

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

        self.assertRegex(message, r"│ KIRTAN A2\s*│\s*unverif │")
        self.assertRegex(message, r"│ KIRTAN A2\s*│\s*\?/\? │\s*UNMEASURED\s*│")
        self.assertRegex(message, r"Daily check-in release\s*│\s*HOLD")
        self.assertRegex(message, r"Global release switch\s*│\s*OFF")
        self.assertNotRegex(message, r"│ KIRTAN A2\s*│\s*900 │")
        self.assertNotIn("0/7", message)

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
        self.assertRegex(message, r"Daily check-in release\s*│\s*DIAGNOSTIC ONLY")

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
        self.assertRegex(msg, r"Check-ins / bot\s*│\s*3/9 \| 1 bot")
        self.assertIn("A2: VERIFIED | Monitoring", msg)
        self.assertIn("A1: UNCONF | Already claimed", msg)
        self.assertIn("A3: VERIFIED | Monitoring", msg)
        self.assertIn("A4: UNCONF | Monitoring", msg)
        self.assertIn("A5: UNCONF | Monitoring", msg)
        self.assertIn("A6: VERIFIED | Bot claim verified", msg)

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
        self.assertRegex(msg, r"Accounts checked\s*│\s*2/9")
        self.assertRegex(msg, r"Browser / reused\s*│\s*2/9 \| 0 reused")
        self.assertRegex(msg, r"Check-ins / bot\s*│\s*1/9 \| 1 bot")
        self.assertRegex(msg, r"Already claimed\s*│\s*1\b")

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
        self.assertRegex(msg, r"Status\s*│\s*BACKUP_ACTIVATED")
        self.assertRegex(msg, r"Current slot\s*│\s*2027-06")
        self.assertRegex(msg, r"Active\s*│\s*PANAK \(BACKUP\)")
        self.assertRegex(msg, r"│ KIRTAN A2\s*│\s*0/7 │\s*TARGET_REACHED\s*│\s*Planned")
        self.assertIn("Upcoming fixed assignments", msg)
        self.assertRegex(msg, r"│ 2027-06 │ KIRTAN A2\s+│ PRIMARY\s+│")
        self.assertRegex(msg, r"│ 2027-06 │ PANAK A1\s+│ BACKUP\s+│")
        self.assertRegex(msg, r"│ 2027-07 │ MAYUR A3\s+│ BACKUP\s+│")
        self.assertRegex(msg, r"│ 2027-08 │ DEV A4\s+│ BACKUP\s+│")
        self.assertNotIn("0/3", msg)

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
        self.assertGreater(len(worst), 3500)
        self.assertRegex(worst, r"Run errors\s*│\s*0\b")
        self.assertIn("1. FLEET OVERVIEW", worst)
        self.assertIn("6. ALERTS & SYSTEM HEALTH", worst)

        report_parts = manager.format_manager_telegram_delivery_parts(worst, max_chars=3500)
        self.assertEqual([kind for kind, _ in report_parts], ["photo", "document"])
        preview_png, hd_png = report_parts[0][1], report_parts[1][1]
        self.assertIsInstance(preview_png, bytes)
        self.assertIsInstance(hd_png, bytes)
        self.assertTrue(preview_png.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertTrue(hd_png.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertLessEqual(len(preview_png), 10_000_000)
        self.assertLessEqual(len(hd_png), 49_000_000)
        self.assertTrue(manager._telegram_png_dimensions_valid(preview_png))
        from PIL import Image
        with Image.open(io.BytesIO(hd_png)) as hd_image:
            self.assertGreater(hd_image.height, hd_image.width)
            self.assertGreater(hd_image.height, 2000)
        self.assertEqual(
            "\n".join(manager.split_telegram_message(worst, max_chars=3500)),
            worst,
        )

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
        self.assertRegex(msg, r"Healthy sessions\s*│\s*5/9")
        self.assertRegex(msg, r"Daily check-in release\s*│\s*HOLD")
        self.assertRegex(msg, r"Global release switch\s*│\s*OFF")
        self.assertIn("A2: UNCONF | Monitoring | healthy", msg)
        self.assertNotIn("A2: UNCONF | Monitoring | healthy | claims off", msg)
        self.assertIn("A1: UNCONF | Monitoring | not confirmed", msg)
        self.assertIn("A3: UNCONF | Claims held | not confirmed", msg)
        self.assertIn("A4: UNCONF | Claims held | healthy | claims off", msg)
        self.assertIn("A5: UNCONF | Monitoring | degraded", msg)
        self.assertIn("A6: UNCONF | Monitoring | login required", msg)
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
        self.assertRegex(msg, r"│ KIRTAN A2\s*│\s*770 │")
        self.assertRegex(msg, r"│ PANAK A1\s*│\s*410 │")
        self.assertRegex(msg, r"│ MAYUR A3\s*│\s*290 │")
        self.assertRegex(msg, r"│ DEV A4\s*│\s*unverif │")
        self.assertRegex(msg, r"│ MAHENDRA A5\s*│\s*280 │")
        self.assertRegex(msg, r"│ HIRAL A6\s*│\s*unverif │")
        self.assertRegex(msg, r"│ VIMAL A7\s*│\s*unverif │")
        self.assertRegex(msg, r"│ VIKAS A8\s*│\s*160 │")
        self.assertRegex(msg, r"│ DHAVAL A9\s*│\s*170 │")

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
        self.assertRegex(msg_mix, r"Accounts checked\s*│\s*9/9")
        self.assertRegex(msg_mix, r"Browser / reused\s*│\s*5/9 \| 4 reused")
        self.assertRegex(msg_mix, r"Already claimed\s*│\s*5\b")
        self.assertIn("A2: VERIFIED | Already claimed", msg_mix)
        self.assertIn("A6: VERIFIED | Signed earlier", msg_mix)

        # All 9 reused same-day state -> 0 fresh browser checks, 0 live already-claimed
        all_reused = [
            {"account_id": aid, "configured": True, "enabled": True, "browser_launched": False, "result": "ALREADY_CLAIMED_NO_ACTION", "decision_reason": "FRESH_SIGNED_TODAY_STATE_REUSED"}
            for aid in manager.ROTATION_ACCOUNT_IDS
        ]
        msg_reused = self.render({"accounts": {}}, all_reused)
        self.assertRegex(msg_reused, r"Accounts checked\s*│\s*9/9")
        self.assertRegex(msg_reused, r"Browser / reused\s*│\s*0/9 \| 9 reused")
        self.assertRegex(msg_reused, r"Already claimed\s*│\s*0\b")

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
        self.assertRegex(msg_edge, r"Accounts checked\s*│\s*5/9")
        self.assertRegex(msg_edge, r"Browser / reused\s*│\s*1/9 \| 1 reused")
        self.assertRegex(msg_edge, r"Already claimed\s*│\s*0\b")
        self.assertIn("A5: VERIFIED | No browser", msg_edge)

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
        self.assertRegex(msg, r"│ KIRTAN A2\s*│\s*unverif │")
        self.assertRegex(msg, r"│ PANAK A1\s*│\s*unverif │")
        self.assertRegex(msg, r"│ MAYUR A3\s*│\s*unverif │")
        self.assertRegex(msg, r"│ DEV A4\s*│\s*380 │")
        self.assertRegex(msg, r"│ MAHENDRA A5\s*│\s*280 │")
        self.assertRegex(msg, r"│ HIRAL A6\s*│\s*130 │")
        self.assertRegex(msg, r"│ VIMAL A7\s*│\s*unverif │")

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
        self.assertRegex(msg, r"Healthy sessions\s*│\s*2/9")
        self.assertIn("A2: UNCONF | No result | healthy", msg)
        self.assertIn("A1: UNCONF | No result | healthy", msg)
        self.assertIn("A3: UNCONF | No result | not confirmed", msg)
        self.assertIn("A4: UNCONF | No result | not confirmed", msg)
        self.assertIn("A5: UNCONF | No result | not confirmed", msg)
        self.assertIn("A6: UNCONF | No result | not confirmed", msg)



    def test_full_six_section_report_is_one_phone_oriented_png(self):
        plain = self.render(self.make_state(), self.make_results())
        preamble, sections = manager.parse_manager_telegram_report_sections(plain)
        self.assertEqual(
            tuple(heading for heading, _ in sections),
            manager.MANAGER_REPORT_SECTION_HEADINGS,
        )
        self.assertIn("DAILY OPERATIONS REPORT", preamble)
        self.assertTrue(all(any(line.startswith("┌") for line in body) for _, body in sections))

        parts = manager.format_manager_telegram_delivery_parts(plain)
        self.assertEqual([kind for kind, _ in parts], ["photo", "document"])
        preview_png, hd_png = parts[0][1], parts[1][1]
        self.assertIsInstance(preview_png, bytes)
        self.assertIsInstance(hd_png, bytes)
        self.assertTrue(preview_png.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertTrue(hd_png.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertLessEqual(len(preview_png), 10_000_000)
        self.assertLessEqual(len(hd_png), 49_000_000)
        self.assertTrue(manager._telegram_png_dimensions_valid(preview_png))

        from PIL import Image
        with Image.open(io.BytesIO(preview_png)) as preview:
            self.assertEqual(preview.format, "PNG")
            self.assertEqual(preview.mode, "RGB")
        with Image.open(io.BytesIO(hd_png)) as image:
            self.assertEqual(image.format, "PNG")
            self.assertEqual(image.mode, "RGB")
            # Phone-shaped and large enough to read: taller than wide, at least
            # a screen wide. Exact pixels are the renderer's business.
            self.assertGreater(image.height, image.width)
            self.assertGreaterEqual(image.width, 1080)
            # Telegram documents are bounded by file size, not pixels; keep a sane cap.
        self.assertLess(image.width * image.height, 50_000_000)

        all_section_text = "\n".join(
            heading + "\n" + "\n".join(body)
            for heading, body in sections
        )
        for required in (
            "Accounts checked",
            "KIRTAN A2",
            "Upcoming fixed assignments",
            "Next review:",
            "Daily check-in release",
            "Ledger / policy warnings",
            "All nine accounts have verified today's check-in.",
        ):
            self.assertIn(required, all_section_text)

    def test_report_tables_expand_to_card_width_without_losing_cell_values(self):
        table = [
            "┌────────────┬──────┐",
            "│ Account    │ Bal  │",
            "├────────────┼──────┤",
            "│ KIRTAN A2  │  790 │",
            "│ PANAK A1   │  420 │",
            "└────────────┴──────┘",
        ]
        expanded = manager.expand_manager_report_table_lines(table, 76)
        self.assertEqual(len(expanded), len(table))
        self.assertTrue(all(len(line) == 76 for line in expanded))
        self.assertEqual(len({len(line) for line in expanded}), 1)
        self.assertIn("KIRTAN A2", expanded[3])
        self.assertIn("790", expanded[3])
        self.assertIn("PANAK A1", expanded[4])
        self.assertIn("420", expanded[4])
        self.assertTrue(expanded[0].startswith("┌"))
        self.assertTrue(expanded[-1].endswith("┘"))

    def test_full_report_renderer_rejects_missing_section_or_incomplete_table(self):
        with self.assertRaises(ValueError):
            manager.render_manager_telegram_report_png("DAILY OPERATIONS REPORT\n1. FLEET OVERVIEW")
        malformed = (
            "DAILY OPERATIONS REPORT\n"
            + "\n".join(manager.MANAGER_REPORT_SECTION_HEADINGS)
            + "\n┌────┐\n│ broken │"
        )
        with self.assertRaises(ValueError):
            manager.render_manager_telegram_report_png(malformed)

    def test_manager_report_delivery_sends_preview_and_lossless_hd_document(self):
        fake_preview = b"\x89PNG\r\n\x1a\npreview"
        fake_hd_png = b"\x89PNG\r\n\x1a\nfull-hd-report"
        calls = []
        def fake_photo(payload, **kwargs):
            calls.append(("photo", payload, kwargs))
            return True
        def fake_document(payload, **kwargs):
            calls.append(("document", payload, kwargs))
            return True
        with (
            patch.object(
                manager,
                "format_manager_telegram_delivery_parts",
                return_value=[("photo", fake_preview), ("document", fake_hd_png)],
            ),
            patch.object(manager, "send_telegram_photo", side_effect=fake_photo),
            patch.object(manager, "send_telegram_document", side_effect=fake_document),
            patch.object(manager, "send_telegram") as text_sender,
        ):
            self.assertTrue(manager.send_manager_telegram_report("unused"))
        self.assertEqual([call[0] for call in calls], ["photo", "document"])
        self.assertEqual(calls[0][1], fake_preview)
        self.assertEqual(calls[0][2]["filename"], "xiaomi-six-section-daily-report-preview.png")
        self.assertEqual(calls[1][1], fake_hd_png)
        self.assertEqual(calls[1][2]["filename"], "xiaomi-six-section-daily-report-HD-2x.png")
        text_sender.assert_not_called()

    def test_send_telegram_photo_uses_multipart_send_photo_endpoint(self):
        png_bytes = manager.render_manager_telegram_report_png(
            self.render(self.make_state(), self.make_results())
        )
        with patch.dict(
            manager.os.environ,
            {"TELEGRAM_BOT_TOKEN": "test-token", "TELEGRAM_CHAT_ID": "12345"},
            clear=False,
        ):
            with patch.object(manager.urllib.request, "urlopen") as mocked_urlopen:
                response = mocked_urlopen.return_value.__enter__.return_value
                response.status = 200
                response.read.return_value = b'{"ok": true}'
                self.assertTrue(manager.send_telegram_photo(
                    png_bytes,
                    filename="xiaomi-six-section-daily-report.png",
                    caption="Xiaomi Rewards · Six-section Daily Operations Report",
                ))
                request = mocked_urlopen.call_args.args[0]
                self.assertTrue(request.full_url.endswith("/sendPhoto"))
                self.assertIn("multipart/form-data; boundary=", request.get_header("Content-type"))
                self.assertIn(b'name="chat_id"', request.data)
                self.assertIn(b'name="photo"; filename="xiaomi-six-section-daily-report.png"', request.data)
                self.assertIn(b'name="caption"', request.data)
                self.assertIn(png_bytes, request.data)


    def test_send_telegram_document_uses_multipart_send_document_endpoint(self):
        png_bytes = manager.render_manager_telegram_report_png(
            self.render(self.make_state(), self.make_results()), scale=2
        )
        with patch.dict(
            manager.os.environ,
            {"TELEGRAM_BOT_TOKEN": "test-token", "TELEGRAM_CHAT_ID": "12345"},
            clear=False,
        ):
            with patch.object(manager.urllib.request, "urlopen") as mocked_urlopen:
                response = mocked_urlopen.return_value.__enter__.return_value
                response.status = 200
                response.read.return_value = b'{"ok": true}'
                self.assertTrue(manager.send_telegram_document(
                    png_bytes,
                    filename="xiaomi-six-section-daily-report-HD-2x.png",
                    caption="HD original · 2x resolution · lossless PNG",
                ))
                request = mocked_urlopen.call_args.args[0]
                self.assertTrue(request.full_url.endswith("/sendDocument"))
                self.assertIn("multipart/form-data; boundary=", request.get_header("Content-type"))
                self.assertIn(b'name="chat_id"', request.data)
                self.assertIn(b'name="document"; filename="xiaomi-six-section-daily-report-HD-2x.png"', request.data)
                self.assertIn(b'name="caption"', request.data)
                self.assertIn(png_bytes, request.data)

    def test_telegram_api_retries_explicit_429_retry_after(self):
        http_error = manager.urllib.error.HTTPError(
            "https://api.telegram.org/botTEST/sendMessage",
            429,
            "Too Many Requests",
            {},
            io.BytesIO(b'{"ok":false,"error_code":429,"parameters":{"retry_after":2}}'),
        )
        with patch.dict(
            manager.os.environ,
            {"TELEGRAM_BOT_TOKEN": "test-token", "TELEGRAM_CHAT_ID": "12345"},
            clear=False,
        ):
            with (
                patch.object(manager.urllib.request, "urlopen", side_effect=[
                    http_error,
                    type("Response", (), {
                        "status": 200,
                        "__enter__": lambda self: self,
                        "__exit__": lambda self, *args: False,
                        "read": lambda self: b'{"ok": true}',
                    })(),
                ]) as mocked_urlopen,
                patch.object(manager.time, "sleep") as mocked_sleep,
            ):
                self.assertTrue(manager.send_telegram("retry test"))
                self.assertEqual(mocked_urlopen.call_count, 2)
                mocked_sleep.assert_called_once_with(2)

    def test_send_telegram_uses_html_parse_mode_for_bold_reports(self):
        with patch.dict(
            manager.os.environ,
            {"TELEGRAM_BOT_TOKEN": "test-token", "TELEGRAM_CHAT_ID": "12345"},
            clear=False,
        ):
            with patch.object(manager.urllib.request, "urlopen") as mocked_urlopen:
                response = mocked_urlopen.return_value.__enter__.return_value
                response.status = 200
                response.read.return_value = b'{"ok": true}'

                self.assertTrue(manager.send_telegram("<b>report heading</b>"))
                request = mocked_urlopen.call_args.args[0]
                payload = manager.urllib.parse.parse_qs(request.data.decode("utf-8"))
                self.assertEqual(payload.get("parse_mode"), ["HTML"])

                mocked_urlopen.reset_mock()
                self.assertTrue(manager.send_telegram("plain notification"))
                plain_request = mocked_urlopen.call_args.args[0]
                plain_payload = manager.urllib.parse.parse_qs(plain_request.data.decode("utf-8"))
                self.assertNotIn("parse_mode", plain_payload)


class HttpsClaimLabellingTests(unittest.TestCase):
    """The HTTPS report is evidence: a claim it made must not read as a no-op.

    Regression for 31 Dec 2026, when three real HTTPS claims were reported to
    the owner as "verified - reused state" because the signed-today skip fired
    before the HTTPS verdict was ever consulted.
    """

    REUSED = {
        "configured": True,
        "enabled": True,
        "browser_launched": False,
        "result": "ALREADY_CLAIMED_NO_ACTION",
        "decision_reason": "FRESH_SIGNED_TODAY_STATE_REUSED",
    }

    def render(self, results: list[dict], report: dict | None) -> str:
        state = TelegramOperationsReportTests().make_state()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "api_claim_report.json"
            if report is not None:
                path.write_text(json.dumps(report), encoding="utf-8")
            with patch.object(manager, "HTTP_CLAIM_REPORT_FILE", path):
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

    def results(self) -> list[dict]:
        return [
            {"account_id": 1, **self.REUSED},
            {"account_id": 2, **self.REUSED},
            {"account_id": 3, **self.REUSED},
        ]

    def report(self, *, generated: str, verdicts: dict[int, str]) -> dict:
        return {
            "kind": "xiaomi_api_claim",
            "generated_utc": generated,
            "accounts": [
                {"account": account_id, "verdict": verdict}
                for account_id, verdict in verdicts.items()
            ],
        }

    def test_a_claim_the_https_report_made_is_named_as_one(self):
        report = self.report(
            generated="2026-12-08T01:09:00Z",
            verdicts={1: "CLAIMED_VERIFIED", 2: "SKIPPED_ALREADY_SIGNED", 3: "SKIPPED_PACE_PAUSE"},
        )
        message = self.render(self.results(), report)
        self.assertIn("A1: VERIFIED | HTTPS claim", message)
        self.assertIn("A2: VERIFIED | Already signed", message)

    def test_without_a_report_today_the_label_stays_a_plain_reuse(self):
        message = self.render(self.results(), None)
        self.assertIn("A1: VERIFIED | Signed earlier", message)
        self.assertIn("A3: VERIFIED | Signed earlier", message)

    def test_yesterdays_report_cannot_relabel_todays_run(self):
        report = self.report(
            generated="2026-12-07T18:00:00Z",
            verdicts={1: "CLAIMED_VERIFIED", 2: "CLAIMED_VERIFIED", 3: "CLAIMED_VERIFIED"},
        )
        message = self.render(self.results(), report)
        self.assertIn("A1: VERIFIED | Signed earlier", message)
        self.assertNotIn("HTTPS claim", message)

    def test_a_pace_pause_verdict_does_not_invent_a_claim(self):
        report = self.report(
            generated="2026-12-08T01:09:00Z",
            verdicts={1: "SKIPPED_PACE_PAUSE", 2: "SKIPPED_PACE_PAUSE", 3: "SKIPPED_PACE_PAUSE"},
        )
        message = self.render(self.results(), report)
        self.assertNotIn("HTTPS claim", message)
        self.assertIn("A1: VERIFIED | Signed earlier", message)

    def test_the_browser_path_is_untouched_when_the_https_claim_did_the_work(self):
        # The record still says what the run did; only the sentence changed.
        report = self.report(
            generated="2026-12-08T01:09:00Z",
            verdicts={1: "CLAIMED_VERIFIED"},
        )
        results = self.results()
        self.render(results, report)
        self.assertEqual(results[0]["result"], "ALREADY_CLAIMED_NO_ACTION")
        self.assertEqual(results[0]["decision_reason"], "FRESH_SIGNED_TODAY_STATE_REUSED")



class PlannedPauseWordingTests(unittest.TestCase):
    """Five paused accounts must not read like five faults on a phone."""

    def message(self) -> str:
        state = TelegramOperationsReportTests().make_state()
        results = [
            {"account_id": 1, "configured": True, "enabled": True,
             "browser_launched": False, "result": "SKIPPED_PACING_WAIT"},
            {"account_id": 2, "configured": True, "enabled": True,
             "browser_launched": False, "result": "ALREADY_CLAIMED_NO_ACTION",
             "decision_reason": "FRESH_SIGNED_TODAY_STATE_REUSED"},
        ]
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

    def test_a_planned_pause_says_so(self):
        message = self.message()
        self.assertIn("A1: VERIFIED | Paused by plan", message)
        self.assertNotIn("Pace wait", message)

    def test_the_card_carries_the_same_words_as_the_text(self):
        import report_card

        data = report_card.card_data_from_report(self.message())
        states = {row["slot"]: row["state"] for row in data["accounts"]}
        self.assertEqual(states["A1"], "verified · paused by plan")
        self.assertEqual(states["A2"], "verified · signed earlier")


if __name__ == "__main__":
    unittest.main()
