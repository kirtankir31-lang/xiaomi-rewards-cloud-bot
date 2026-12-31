"""The report must say when a scheduled slot never arrived.

Written for 31 December 2026: the 06:17 cron-job.org job had not fired for the
third morning running, and nothing in the report ever mentioned it. A slot that
never fires leaves no run behind, so silence was the only evidence — and silence
is exactly what a daily report cannot show.
"""

from __future__ import annotations

import copy
import re
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import multi_account_manager as manager

IST = timezone(timedelta(hours=5, minutes=30))
WORKFLOW = (
    Path(__file__).resolve().parent
    / ".github"
    / "workflows"
    / "multi-account-manager.yml"
)


def ist(hour: int, minute: int, day: int = 31) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=IST)


class ScheduledSlotTests(unittest.TestCase):
    def test_a_github_timer_is_named_by_the_cron_that_fired(self):
        # 06:46 arrival is still the 02:07 timer: the cron string decides, not the clock.
        self.assertEqual(
            manager.scheduled_slot_for("schedule", "37 20 * * *", ist(6, 46)),
            "02:07",
        )
        self.assertEqual(
            manager.scheduled_slot_for("schedule", "43 22 * * *", ist(8, 31)),
            "04:13",
        )

    def test_an_unknown_cron_is_not_guessed(self):
        self.assertIsNone(manager.scheduled_slot_for("schedule", "0 5 * * *", ist(10, 0)))
        self.assertIsNone(manager.scheduled_slot_for("schedule", "", ist(10, 0)))

    def test_a_punctual_dispatch_is_matched_to_its_slot(self):
        self.assertEqual(manager.scheduled_slot_for("workflow_dispatch", "", ist(0, 7)), "00:07")
        self.assertEqual(manager.scheduled_slot_for("workflow_dispatch", "", ist(6, 17)), "06:17")
        # cron-job.org may fire a few seconds early
        self.assertEqual(
            manager.scheduled_slot_for("workflow_dispatch", "", ist(0, 6) + timedelta(seconds=50)),
            "00:07",
        )

    def test_a_person_pressing_the_button_is_not_a_slot(self):
        self.assertIsNone(manager.scheduled_slot_for("workflow_dispatch", "", ist(1, 18)))
        self.assertIsNone(manager.scheduled_slot_for("workflow_dispatch", "", ist(14, 22)))
        self.assertIsNone(manager.scheduled_slot_for("push", "", ist(0, 7)))
        self.assertIsNone(manager.scheduled_slot_for("pull_request", "", ist(0, 7)))


class WorkflowTimerTests(unittest.TestCase):
    """The workflow file and the watchdog must agree on which timer means what.

    Added on 2026-12-31 with the 00:47 UTC backstop for the 06:17 slot: a timer
    the report cannot name is a timer that reads as a missing slot.
    """

    @staticmethod
    def workflow_timers() -> list[str]:
        text = WORKFLOW.read_text(encoding="utf-8")
        return re.findall(r'^\s*-\s*cron:\s*"([^"]+)"', text, flags=re.MULTILINE)

    def test_the_backstop_timer_is_present_in_the_workflow(self):
        self.assertIn("47 0 * * *", self.workflow_timers())

    def test_the_backstop_names_the_slot_it_backs_up(self):
        self.assertEqual(
            manager.scheduled_slot_for("schedule", "47 0 * * *", ist(6, 17)),
            "06:17",
        )

    def test_the_backstop_is_still_0617_hours_late(self):
        # GitHub timers arrive late; the cron string decides, never the clock.
        self.assertEqual(
            manager.scheduled_slot_for("schedule", "47 0 * * *", ist(18, 0)),
            "06:17",
        )

    def test_every_workflow_timer_has_a_name_and_no_name_is_stale(self):
        timers = self.workflow_timers()
        self.assertTrue(timers, "the workflow must declare at least one timer")
        self.assertEqual(sorted(timers), sorted(manager.SLOT_CRON_NAMES))

    def test_a_late_timer_still_completes_its_slot(self):
        state: dict = {}
        for cron, clock in (
            ("47 0 * * *", ist(9, 40)),
            ("37 20 * * *", ist(2, 41)),
            ("43 22 * * *", ist(4, 20)),
        ):
            slot = manager.scheduled_slot_for("schedule", cron, clock)
            manager.record_slot_visit(state, slot, clock)
        manager.record_slot_visit(state, "00:07", ist(0, 7))
        self.assertEqual(
            manager.slot_watchdog_summary(state, ist(10, 0)), "4/4 · all arrived"
        )


class SlotVisitTests(unittest.TestCase):
    def test_a_visit_is_recorded_once_per_slot(self):
        state: dict = {}
        manager.record_slot_visit(state, "00:07", ist(0, 7))
        manager.record_slot_visit(state, "00:07", ist(0, 9))
        visits = state[manager.SLOT_VISIT_KEY]["2026-12-31"]
        self.assertEqual(list(visits), ["00:07"])
        self.assertEqual(visits["00:07"]["at"], "2026-12-31T00:07:00+05:30")

    def test_a_manual_run_records_nothing(self):
        state: dict = {}
        manager.record_slot_visit(state, None, ist(1, 18))
        self.assertEqual(state, {})

    def test_only_five_days_are_kept(self):
        state: dict = {}
        for day in range(20, 32):
            manager.record_slot_visit(state, "00:07", ist(0, 7, day=day))
        self.assertEqual(len(state[manager.SLOT_VISIT_KEY]), manager.SLOT_VISIT_DAYS_KEPT)
        self.assertIn("2026-12-31", state[manager.SLOT_VISIT_KEY])


class WatchdogSummaryTests(unittest.TestCase):
    def summary(self, state: dict, now) -> str:
        return manager.slot_watchdog_summary(state, now)

    def test_misses_are_named_inside_one_short_value(self):
        state: dict = {}
        manager.record_slot_visit(state, "00:07", ist(0, 7))
        manager.record_slot_visit(state, "02:07", ist(6, 46))
        manager.record_slot_visit(state, "04:13", ist(8, 31))
        self.assertEqual(self.summary(state, ist(9, 0)), "3/4 · missed 06:17")

    def test_two_misses_are_both_named(self):
        state: dict = {}
        manager.record_slot_visit(state, "02:07", ist(6, 46))
        manager.record_slot_visit(state, "04:13", ist(8, 31))
        self.assertEqual(self.summary(state, ist(9, 0)), "2/4 · missed 00:07, 06:17")

    def test_a_full_house_says_so(self):
        state: dict = {}
        for slot, (hour, minute) in manager.SCHEDULED_SLOTS_IST.items():
            manager.record_slot_visit(state, slot, ist(hour, minute))
        self.assertEqual(self.summary(state, ist(9, 0)), "4/4 · all arrived")

    def test_before_the_first_slot_nothing_is_called_missing(self):
        self.assertEqual(self.summary({}, ist(0, 0)), "0/4 · none due yet")

    def test_the_grace_window_absorbs_a_few_minutes_of_lateness(self):
        self.assertEqual(self.summary({}, ist(0, 30)), "0/4 · none due yet")
        self.assertEqual(self.summary({}, ist(0, 40)), "0/4 · missed 00:07")

    def test_yesterdays_visits_do_not_count_for_today(self):
        state: dict = {}
        manager.record_slot_visit(state, "00:07", ist(0, 7, day=30))
        self.assertEqual(self.summary(state, ist(9, 0)), "0/4 · missed 00:07, 02:07, 04:13, 06:17")


class ReportIntegrationTests(unittest.TestCase):
    def render(self, state: dict, now) -> str:
        return manager.format_manager_telegram_summary(
            results=[],
            state=state,
            schedule={},
            today=now.date(),
            mode="claim",
            target_points=5000,
            next_month_plan={},
            failures=0,
            slot_summary=manager.slot_watchdog_summary(state, now),
        )

    def test_the_row_reaches_the_report(self):
        state: dict = {"accounts": {}}
        manager.record_slot_visit(state, "00:07", ist(0, 7))
        message = self.render(state, ist(9, 0))
        self.assertIn("Slots today", message)
        self.assertIn("1/4 · missed 02:07, 04:13, 06:17", message)

    def test_without_the_summary_the_report_is_unchanged(self):
        message = manager.format_manager_telegram_summary(
            results=[], state={"accounts": {}}, schedule={}, today=ist(9, 0).date(),
            mode="claim", target_points=5000, next_month_plan={}, failures=0,
        )
        self.assertNotIn("Slots today", message)

    def test_the_card_reads_the_row_and_colours_a_miss_as_a_warning(self):
        import report_card

        state: dict = {"accounts": {}}
        manager.record_slot_visit(state, "00:07", ist(0, 7))
        data = report_card.card_data_from_report(self.render(state, ist(9, 0)))
        self.assertEqual(data["ledger"]["slots"], "1/4 · missed 02:07, 04:13, 06:17")
        self.assertEqual(data["ledger"]["slots_tone"], "warn")

    def test_a_full_house_is_coloured_good(self):
        import report_card

        state: dict = {"accounts": {}}
        for slot, (hour, minute) in manager.SCHEDULED_SLOTS_IST.items():
            manager.record_slot_visit(state, slot, ist(hour, minute))
        data = report_card.card_data_from_report(self.render(state, ist(9, 0)))
        self.assertEqual(data["ledger"]["slots_tone"], "good")

    def test_the_row_survives_the_telegram_text_splitter(self):
        # The real limit is 3500; the row must not be mangled at that size.
        state: dict = {"accounts": {}}
        manager.record_slot_visit(state, "00:07", ist(0, 7))
        message = self.render(state, ist(9, 0))
        chunks = manager.split_telegram_message(message, max_chars=3500)
        self.assertEqual("".join(chunks).replace("\n", ""), message.replace("\n", ""))
        self.assertIn("missed 02:07, 04:13, 06:17", "".join(chunks))


if __name__ == "__main__":
    unittest.main()
