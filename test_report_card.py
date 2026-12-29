"""Tests for the report card: text -> values -> PNG."""

from __future__ import annotations

import io
import unittest
from datetime import date
from unittest import mock

from PIL import Image

import multi_account_manager as manager
import report_card

FLEET_REPORT = """
🔥 XIAOMI REWARDS
DAILY OPERATIONS REPORT
📅 Tuesday · 29 December 2026 · Final report

1. FLEET OVERVIEW
┌──────────────────┬────────────────┐
│ Accounts checked │ 0/9            │
│ Browser / reused │ 0/9 | 0 reused │
│ Check-ins / bot  │ 9/9 | 0 bot    │
│ Already claimed  │ 0              │
│ Healthy sessions │ 0/9            │
│ Balance change   │ — (0/9)        │
│ Run errors       │ 0              │
└──────────────────┴────────────────┘
Already-claimed checks & claims can overlap; do not add.

2. ACCOUNT PROGRESS
┌─────────────┬───────┬───────┬───────┬───┐
│ Account     │   Bal │  Prog │  Left │ Δ │
├─────────────┼───────┼───────┼───────┼───┤
│ KIRTAN A2   │ 1,280 │ 25.6% │ 3,720 │ — │
│ PANAK A1    │   960 │ 19.2% │ 4,040 │ — │
│ MAYUR A3    │   690 │ 13.8% │ 4,310 │ — │
│ DEV A4      │   890 │ 17.8% │ 4,110 │ — │
│ MAHENDRA A5 │   680 │ 13.6% │ 4,320 │ — │
│ HIRAL A6    │   530 │ 10.6% │ 4,470 │ — │
│ VIMAL A7    │   550 │ 11.0% │ 4,450 │ — │
│ VIKAS A8    │   550 │ 11.0% │ 4,450 │ — │
│ DHAVAL A9   │   550 │ 11.0% │ 4,450 │ — │
└─────────────┴───────┴───────┴───────┴───┘
A2: VERIFIED | Already signed | not confirmed | claims off
A1: VERIFIED | Already signed | not confirmed | claims off
A3: VERIFIED | Already signed | not confirmed | claims off
A4: VERIFIED | Already signed | not confirmed | claims off
A5: VERIFIED | Already signed | not confirmed | claims off
A6: VERIFIED | Already signed | not confirmed | claims off
A7: VERIFIED | Already signed | not confirmed | claims off
A8: VERIFIED | Already signed | not confirmed | claims off
A9: VERIFIED | Already signed | not confirmed | claims off
— = daily Δ unavailable, not 0.

3. FIXED MONTHLY ROTATION
┌─────────────────┬───────────────┐
│ Status          │ NOT STARTED   │
│ Current month   │ December 2026 │
│ Rotation begins │ 2027-06       │
│ First primary   │ KIRTAN (A2)   │
│ First backup    │ PANAK (A1)    │
└─────────────────┴───────────────┘
Upcoming fixed assignments
┌─────────┬─────────────┬─────────┐
│ Month   │ Account     │ Role    │
├─────────┼─────────────┼─────────┤
│ 2027-06 │ KIRTAN A2   │ PRIMARY │
│ 2027-06 │ PANAK A1    │ BACKUP  │
│ 2027-07 │ MAYUR A3    │ BACKUP  │
│ 2027-08 │ DEV A4      │ BACKUP  │
│ 2027-09 │ MAHENDRA A5 │ BACKUP  │
│ 2027-10 │ HIRAL A6    │ BACKUP  │
│ 2027-11 │ VIMAL A7    │ BACKUP  │
│ 2027-12 │ VIKAS A8    │ BACKUP  │
│ 2028-01 │ DHAVAL A9   │ BACKUP  │
└─────────┴─────────────┴─────────┘
Order: KIRTAN → PANAK → MAYUR → DEV → MAHENDRA → HIRAL → VIMAL → VIKAS → DHAVAL → repeat.
Assignments stay fixed; balances never change roles.

4. INDEPENDENT WEEKLY PACE
Cycle: 29–04 January 2027 | Next review: 2027-01-05
┌─────────────┬─────┬─────────────┬──────────┐
│ Account     │ Clm │ Pace Status │ Today    │
├─────────────┼─────┼─────────────┼──────────┤
│ KIRTAN A2   │ 1/7 │ AT_RISK     │ Verified │
│ PANAK A1    │ 1/7 │ AT_RISK     │ Verified │
│ MAYUR A3    │ 1/7 │ AT_RISK     │ Verified │
│ DEV A4      │ 1/7 │ ON_TRACK    │ Verified │
│ MAHENDRA A5 │ 1/6 │ AHEAD       │ Verified │
│ HIRAL A6    │ 1/6 │ AHEAD       │ Verified │
│ VIMAL A7    │ 1/6 │ AHEAD       │ Verified │
│ VIKAS A8    │ 1/6 │ AHEAD       │ Verified │
│ DHAVAL A9   │ 1/6 │ AHEAD       │ Verified │
└─────────────┴─────┴─────────────┴──────────┘
Actual vs planned claims separate; TARGET_REACHED never disables daily activity.

5. CLAIM RELEASE & CREDIT LEDGER
┌────────────────────────┬──────┐
│ Daily check-in release │ HOLD │
│ Global release switch  │ OFF  │
│ Credit-ledger ready    │ 0/9  │
└────────────────────────┴──────┘
Daily claim permission and annual credit-ledger forecasting are separate. Claims can be released while ledger forecasts remain uncertified.

6. ALERTS & SYSTEM HEALTH
┌──────────────────────────┬──────────────────┐
│ Session health           │ 0/9              │
│ Account errors           │ 0 alerts | 0 run │
│ Ledger / policy warnings │ 0                │
└──────────────────────────┴──────────────────┘
Only real warnings are listed. Detailed account problems and fleet-level warnings are sent separately.
✅ All nine accounts have verified today's check-in.
━━━━━━━━━━━━━━━━━━
Xiaomi Rewards · Nine-account operations · Asia/Kolkata
""".strip()


class ReportCardDataTests(unittest.TestCase):
    """The card must read the report, never re-derive or invent its numbers."""

    def setUp(self) -> None:
        self.data = report_card.card_data_from_report(FLEET_REPORT)

    def test_fleet_total_is_the_sum_of_the_printed_balances(self) -> None:
        printed = sum(int(account["balance"]) for account in self.data["accounts"])
        self.assertEqual(self.data["headline"]["value"], f"{printed:,}")
        self.assertEqual(len(self.data["accounts"]), 9)

    def test_one_account_row_is_read_exactly(self) -> None:
        first = self.data["accounts"][0]
        self.assertEqual(first["slot"], "A2")
        self.assertEqual(first["name"], "KIRTAN")
        self.assertEqual(first["balance"], 1280)
        self.assertAlmostEqual(first["progress"], 0.256, places=3)
        self.assertEqual(first["left"], 3720)

    def test_a_missing_delta_stays_missing(self) -> None:
        self.assertTrue(all(account["today"] is None for account in self.data["accounts"]))
        self.assertEqual(self.data["headline"]["chips"], [])

    def test_pace_rows_keep_their_status_and_tone(self) -> None:
        rows = self.data["pace"]["rows"]
        self.assertEqual(len(rows), 9)
        self.assertEqual(rows[0]["status"], "AT RISK")
        self.assertEqual(rows[0]["tone"], "warn")
        self.assertEqual(rows[3]["tone"], "info")

    def test_held_claims_are_shown_as_held(self) -> None:
        ledger = self.data["ledger"]
        self.assertEqual(ledger["release"], "HOLD")
        self.assertEqual(ledger["release_tone"], "warn")
        self.assertEqual(ledger["switch"], "OFF")
        self.assertEqual(ledger["switch_tone"], "warn")

    def test_rotation_facts_and_assignments(self) -> None:
        facts = {fact["label"]: fact["value"] for fact in self.data["rotation"]["facts"]}
        self.assertEqual(facts["Rotation begins"], "2027-06")
        self.assertEqual(len(self.data["rotation"]["assignments"]), 9)

    def test_healthy_counters_drive_the_status_pill(self) -> None:
        self.assertEqual(self.data["status_text"], "0/9 HEALTHY")
        self.assertEqual(self.data["status_tone"], "warn")

    def test_anything_that_is_not_the_report_is_rejected(self) -> None:
        for junk in ("", "   ", "hello", "1. FLEET OVERVIEW\n2. ACCOUNT PROGRESS"):
            with self.assertRaises(ValueError):
                report_card.card_data_from_report(junk)


class ReportCardRenderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.data = report_card.card_data_from_report(FLEET_REPORT)

    def test_unknown_scale_and_palette_are_refused(self) -> None:
        with self.assertRaises(ValueError):
            report_card.render_card(self.data, scale=5)
        with self.assertRaises(ValueError):
            report_card.render_card(self.data, palette="neon")

    def test_card_is_exactly_scaled(self) -> None:
        for scale, width in ((1, 1400), (2, 2800), (3, 4200)):
            with self.subTest(scale=scale):
                png = report_card.render_card(self.data, scale=scale)
                with Image.open(io.BytesIO(png)) as image:
                    self.assertEqual(image.format, "PNG")
                    self.assertEqual(image.width, width)
                    self.assertGreater(image.height, width // 2)

    def test_both_palettes_render(self) -> None:
        for palette in ("graphite", "ivory"):
            with self.subTest(palette=palette):
                png = report_card.render_card(self.data, scale=1, palette=palette)
                self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))

    def test_rendering_is_deterministic(self) -> None:
        first = report_card.render_card(self.data, scale=1)
        second = report_card.render_card(self.data, scale=1)
        self.assertEqual(first, second)


class ReportCardPortraitTests(unittest.TestCase):
    """The card that goes to a phone must be phone-shaped and fully readable."""

    def setUp(self) -> None:
        self.data = report_card.card_data_from_report(FLEET_REPORT)

    def test_portrait_is_phone_shaped_at_every_scale(self) -> None:
        for scale, size in ((1, (1080, 2340)), (2, (2160, 4680)), (4, (4320, 9360))):
            with self.subTest(scale=scale):
                png = report_card.render_card(self.data, scale=scale, layout="portrait")
                with Image.open(io.BytesIO(png)) as image:
                    self.assertEqual(image.size, size)
                    self.assertGreater(image.height / image.width, 1.9)

    def test_the_card_records_the_reports_verdict(self) -> None:
        self.assertEqual(
            self.data.get("verdict"),
            "All nine accounts have verified today's check-in.",
        )

    def test_the_card_records_policy_warnings(self) -> None:
        self.assertIn("warnings", self.data["alerts"])

    def test_a_missing_delta_is_drawn_differently_from_a_real_one(self) -> None:
        """If TODAY drew the same pixels for +10 and —, the column would be a lie."""
        with_delta = report_card.render_card(self.data, scale=1, layout="portrait")
        quiet = report_card.card_data_from_report(FLEET_REPORT)
        for account in quiet["accounts"]:
            account["today"] = 10
        with_ten = report_card.render_card(quiet, scale=1, layout="portrait")
        self.assertNotEqual(with_delta, with_ten)

    def test_the_https_claim_label_names_the_path_that_ran(self) -> None:
        label = manager.format_manager_telegram_summary(
            [
                {
                    "account_id": account_id,
                    "configured": True,
                    "enabled": True,
                    "decision_reason": "HTTP_CLAIM_VERIFIED",
                    "result": "DAILY_CLAIM_VERIFIED_POINTS_INCREASED",
                    "browser_launched": False,
                    "exit_code": 0,
                }
                for account_id in manager.ROTATION_ACCOUNT_IDS
            ],
            {"accounts": {str(i): {"last_known_points": 100} for i in manager.ROTATION_ACCOUNT_IDS}},
            {},
            date(2026, 12, 29),
            "claim",
            5000,
            {},
            0,
        )
        self.assertIn("HTTPS claim", label)

    def test_unknown_layout_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            report_card.render_card(self.data, layout="square")

    def test_landscape_is_still_available(self) -> None:
        png = report_card.render_card(self.data, scale=1, layout="landscape")
        with Image.open(io.BytesIO(png)) as image:
            self.assertEqual(image.width, 1400)

    def test_delivery_sends_the_portrait_card(self) -> None:
        parts = manager.format_manager_telegram_delivery_parts(FLEET_REPORT)
        with Image.open(io.BytesIO(parts[1][1])) as image:
            self.assertEqual(image.size, (4320, 9360))
        # the photo Telegram accepts is capped, and must stay inside its limits
        with Image.open(io.BytesIO(parts[0][1])) as preview:
            self.assertLessEqual(preview.width + preview.height, 10_000)
            self.assertGreater(preview.width, 2_500)


class ReportCardDeliveryTests(unittest.TestCase):
    def test_delivery_sends_the_card_and_keeps_the_hd_copy(self) -> None:
        parts = manager.format_manager_telegram_delivery_parts(FLEET_REPORT)
        self.assertEqual([kind for kind, _ in parts], ["photo", "document"])
        for kind, png in parts:
            with self.subTest(kind=kind):
                self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
                self.assertLessEqual(len(png), 10_000_000)
        with Image.open(io.BytesIO(parts[1][1])) as image:
            self.assertEqual(image.size, (4320, 9360))
            self.assertGreater(image.height, image.width)
        self.assertLessEqual(len(parts[1][1]), 49_000_000)

    def test_delivery_falls_back_to_the_legacy_image(self) -> None:
        with mock.patch.object(
            report_card, "card_data_from_report", side_effect=ValueError("unexpected report")
        ):
            parts = manager.format_manager_telegram_delivery_parts(FLEET_REPORT)
        self.assertEqual([kind for kind, _ in parts], ["photo", "document"])
        with Image.open(io.BytesIO(parts[1][1])) as image:
            self.assertEqual(image.width, 3200)
            self.assertGreater(image.height, 2000)


if __name__ == "__main__":
    unittest.main()
