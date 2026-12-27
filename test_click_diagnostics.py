"""Tests for the click evidence recorder in claim.py.

These tests only cover the observation layer: installing the listeners and
rendering what they saw into the diagnostic report. No click is ever sent.
"""

import asyncio
import unittest

import claim


class _FakePage:
    def __init__(self, probe=None, markup="", evaluate_raises=False, armed=True):
        self._probe = probe
        self._markup = markup
        self._evaluate_raises = evaluate_raises
        self.listeners = {}
        if armed:
            self._click_probe_armed = True

    def on(self, event, handler):
        self.listeners.setdefault(event, []).append(handler)

    async def evaluate(self, expression, *args, **kwargs):
        if self._evaluate_raises:
            raise RuntimeError("evaluation context destroyed")
        if "__clickProbe" in expression:
            return self._probe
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

    def test_missing_probe_is_reported_rather_than_assumed(self):
        page = _FakePage(probe=None)
        claim.install_click_diagnostics(page)
        details = []
        asyncio.run(claim.append_click_diagnostics(page, details))
        self.assertEqual(details[0], "Click probe: unavailable.")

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

    def test_unarmed_recorder_is_never_reported_as_a_quiet_page(self):
        page = _FakePage(probe=[], armed=False)
        claim.install_click_diagnostics(page)
        details = []
        asyncio.run(claim.append_click_diagnostics(page, details))
        self.assertEqual(
            details[0],
            "Click probe: unavailable (recorder did not arm on this page).",
        )

    def test_arming_marks_the_page_only_when_the_script_runs(self):
        armed_page = _FakePage(armed=False)
        asyncio.run(claim.arm_click_probe(armed_page))
        self.assertTrue(armed_page._click_probe_armed)

        broken_page = _FakePage(armed=False, evaluate_raises=True)
        asyncio.run(claim.arm_click_probe(broken_page))
        self.assertFalse(broken_page._click_probe_armed)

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


if __name__ == "__main__":
    unittest.main()
