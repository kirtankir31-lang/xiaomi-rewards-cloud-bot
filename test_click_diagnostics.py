"""Tests for the click evidence recorder in claim.py.

These tests only cover the observation layer: installing the listeners, reading
what they saw, and the in-page click used when input provably did not arrive.
No real click is ever sent.
"""

import asyncio
import unittest
from pathlib import Path

import claim

TOKEN = "tok-abc123"


async def _never_returns(*args, **kwargs):
    await asyncio.sleep(30)


def _returns(value):
    async def inner(*args, **kwargs):
        return value

    return inner


class _FakePage:
    def __init__(
        self,
        probe=None,
        markup="",
        evaluate_raises=False,
        armed=True,
        document_present=True,
        click_result=True,
    ):
        self._probe = probe
        self._markup = markup
        self._evaluate_raises = evaluate_raises
        self._document_present = document_present
        self._click_result = click_result
        self.listeners = {}
        if armed:
            self._click_probe_armed = True
            self._click_probe_token = TOKEN

    def on(self, event, handler):
        self.listeners.setdefault(event, []).append(handler)

    async def evaluate(self, expression, *args, **kwargs):
        if self._evaluate_raises:
            raise RuntimeError("evaluation context destroyed")
        if "readyState" in expression:
            return {
                "events": self._probe if self._probe is not None else [],
                "token": TOKEN if self._document_present else None,
                "timeOrigin": 1700000000.0,
                "readyState": "complete",
            }
        if "addEventListener" in expression:
            return TOKEN
        if "el.click()" in expression:
            return self._click_result
        if "points-center__signin" in expression:
            return self._markup
        return None


def _event(name, x, y, tag="BUTTON", cls="points-center__signin-btn", trusted=True):
    return {
        "type": name,
        "x": x,
        "y": y,
        "tag": tag,
        "cls": cls,
        "trusted": trusted,
    }


class ClickDiagnosticsTests(unittest.TestCase):
    def test_install_registers_the_four_observation_channels(self):
        page = _FakePage()
        claim.install_click_diagnostics(page)
        self.assertEqual(
            sorted(page.listeners),
            ["console", "pageerror", "requestfailed", "response"],
        )

    def test_arming_records_the_document_token(self):
        page = _FakePage(armed=False)
        asyncio.run(claim.arm_click_probe(page))
        self.assertTrue(page._click_probe_armed)
        self.assertEqual(page._click_probe_token, TOKEN)

    def test_arm_failure_is_recorded_rather_than_assumed(self):
        page = _FakePage(armed=False, evaluate_raises=True)
        asyncio.run(claim.arm_click_probe(page))
        self.assertFalse(page._click_probe_armed)

    def test_empty_probe_reports_that_no_event_reached_the_page(self):
        page = _FakePage(probe=[])
        claim.install_click_diagnostics(page)
        details = []
        asyncio.run(claim.append_click_diagnostics(page, details))
        self.assertEqual(
            details[0],
            "Click probe: no pointer, mouse, touch or click event reached the document.",
        )

    def test_recorded_events_name_the_target_and_the_last_position(self):
        page = _FakePage(
            probe=[
                _event("pointerdown", 341, 453),
                _event("mousedown", 341, 453),
                _event("click", 341, 453),
            ]
        )
        claim.install_click_diagnostics(page)
        details = []
        asyncio.run(claim.append_click_diagnostics(page, details))
        self.assertIn("events=pointerdown,mousedown,click", details[0])
        self.assertIn("<BUTTON class='points-center__signin-btn'>", details[0])
        self.assertIn("at (341,453) trusted=True", details[0])

    def test_a_replaced_document_is_reported_before_the_event_count(self):
        page = _FakePage(probe=[], document_present=False)
        claim.install_click_diagnostics(page)
        details = []
        asyncio.run(claim.append_click_diagnostics(page, details))
        self.assertIn("page was replaced", details[0])
        self.assertIn("no pointer", details[1])

    def test_unarmed_recorder_is_never_reported_as_a_quiet_page(self):
        page = _FakePage(probe=[], armed=False)
        claim.install_click_diagnostics(page)
        details = []
        asyncio.run(claim.append_click_diagnostics(page, details))
        self.assertEqual(
            details[0],
            "Click probe: unavailable (recorder did not arm on this page).",
        )

    def test_broken_evaluate_still_produces_a_full_report(self):
        page = _FakePage(probe=[], evaluate_raises=True)
        claim.install_click_diagnostics(page)
        details = []
        asyncio.run(claim.append_click_diagnostics(page, details))
        self.assertEqual(details[0], "Click probe: unavailable.")
        self.assertEqual(details[1], "Console errors: none")
        self.assertEqual(details[2], "Uncaught page errors: none")
        self.assertEqual(details[3], "Failed requests: none")
        self.assertEqual(details[4], "Points API traffic: none")

    def test_page_without_the_recorder_is_left_alone(self):
        details = []
        asyncio.run(claim.append_click_diagnostics(_FakePage(), details))
        self.assertEqual(details, [])

    def test_response_listener_keeps_only_points_api_traffic(self):
        page = _FakePage()
        claim.install_click_diagnostics(page)
        handler = page.listeners["response"][0]

        class _Response:
            def __init__(self, url, status):
                self.url = url
                self.status = status

        handler(_Response("https://ams-go.buy.mi.com/in/tokens/center/task?x=1", 200))
        handler(_Response("https://static.mi.com/app.js", 404))
        self.assertEqual(
            page._click_api_responses,
            ["200 https://ams-go.buy.mi.com/in/tokens/center/task"],
        )


class InPageClickTests(unittest.TestCase):
    def test_in_page_click_reports_success(self):
        self.assertTrue(
            asyncio.run(claim.click_in_page(_FakePage(), claim.CLAIM_BUTTON_SELECTOR))
        )

    def test_missing_element_is_reported_as_not_clicked(self):
        page = _FakePage(click_result=False)
        self.assertFalse(
            asyncio.run(claim.click_in_page(page, claim.CLAIM_BUTTON_SELECTOR))
        )

    def test_evaluation_failure_is_not_reported_as_a_click(self):
        page = _FakePage(evaluate_raises=True)
        self.assertFalse(
            asyncio.run(claim.click_in_page(page, claim.CLAIM_BUTTON_SELECTOR))
        )

    def test_resend_is_allowed_when_xiaomi_says_unsigned_and_the_wallet_is_still(self):
        quiet = {"events": [], "same_document": True}
        self.assertTrue(claim.should_resend_claim(quiet, 830, 830, False))

    def test_a_moved_balance_vetoes_the_resend(self):
        # This is the account-01 shape: the recorder saw no event, yet the claim
        # landed. Clicking again would have been a duplicate action.
        quiet = {"events": [], "same_document": True}
        self.assertFalse(claim.should_resend_claim(quiet, 830, 840, False))

    def test_a_replaced_document_does_not_veto_on_its_own(self):
        # Account-04 shape: the page swapped under the recorder, so its event
        # list proves nothing. Xiaomi said unsigned and the wallet stayed at 860,
        # which is the one pair of facts that can be trusted.
        replaced = {"events": [], "same_document": False}
        self.assertTrue(claim.should_resend_claim(replaced, 860, 860, False))

    def test_a_recorded_event_vetoes_the_resend(self):
        heard = {"events": [{"type": "click"}], "same_document": True}
        self.assertFalse(claim.should_resend_claim(heard, 830, 830, False))

    def test_an_unreadable_balance_vetoes_the_resend(self):
        quiet = {"events": [], "same_document": True}
        self.assertFalse(claim.should_resend_claim(quiet, 830, None, False))
        self.assertFalse(claim.should_resend_claim(quiet, None, 830, False))

    def test_a_missing_probe_report_is_not_a_veto(self):
        self.assertTrue(claim.should_resend_claim(None, 830, 830, False))

    def test_a_stale_or_missing_xiaomi_answer_vetoes_the_resend(self):
        quiet = {"events": [], "same_document": True}
        self.assertFalse(claim.should_resend_claim(quiet, 830, 830, True))
        self.assertFalse(claim.should_resend_claim(quiet, 830, 830, None))

    def test_a_wedged_renderer_is_cut_off_instead_of_waiting_forever(self):
        # page.evaluate has no timeout in Playwright, so a busy renderer would
        # otherwise hold the account until the parent killed it silently.
        page = _FakePage()
        page.evaluate = _never_returns
        with self.assertRaises(asyncio.TimeoutError):
            asyncio.run(
                claim.evaluate_bounded(page, "() => 1", timeout=0.05)
            )

    def test_a_healthy_renderer_returns_its_value(self):
        page = _FakePage()
        page.evaluate = _returns("ok")
        self.assertEqual(
            asyncio.run(claim.evaluate_bounded(page, "() => 1", timeout=0.5)), "ok"
        )

    def test_no_evaluate_in_claim_py_bypasses_the_bound(self):
        source = (Path(claim.__file__).resolve()).read_text(encoding="utf-8")
        lines = source.splitlines()
        for number, line in enumerate(lines, start=1):
            if ".evaluate(" not in line:
                continue
            if "def evaluate_bounded" in line:
                continue
            if "target.evaluate(expression, *args)" in line:
                continue
            window = "\n".join(lines[max(0, number - 4):number + 2])
            self.assertIn(
                "evaluate_bounded(",
                window,
                f"unbounded evaluate near claim.py:{number}",
            )


if __name__ == "__main__":
    unittest.main()
