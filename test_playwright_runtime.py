"""Offline smoke test for the exact Playwright/Chromium runtime used in production.

This test launches only a local blank page. It does not connect to Xiaomi,
load account credentials, or perform any reward action.
"""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from playwright.sync_api import sync_playwright


class PlaywrightRuntimeSmokeTests(unittest.TestCase):
    def test_chromium_launch_and_storage_state_round_trip(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                # claim.py uses this exact production device profile.
                self.assertIn("Pixel 7", playwright.devices)
                pixel7 = playwright.devices["Pixel 7"]
                self.assertTrue(pixel7.get("is_mobile"))
                self.assertTrue(pixel7.get("has_touch"))
                context = browser.new_context(
                    **pixel7,
                    locale="en-IN",
                    timezone_id="Asia/Kolkata",
                )
                try:
                    page = context.new_page()
                    page.set_content(
                        "<!doctype html><html><head><title>xiaomi-runtime-smoke</title>"
                        "</head><body>local runtime ready</body></html>"
                    )
                    self.assertEqual(page.title(), "xiaomi-runtime-smoke")
                    self.assertIn("local runtime ready", page.locator("body").inner_text())

                    with tempfile.TemporaryDirectory() as temporary_directory:
                        state_path = Path(temporary_directory) / "runtime-storage-state.json"
                        context.storage_state(path=str(state_path))
                        saved_state = json.loads(state_path.read_text(encoding="utf-8"))

                        self.assertIsInstance(saved_state, dict)
                        self.assertEqual(saved_state.get("cookies"), [])
                        self.assertEqual(saved_state.get("origins"), [])

                        restored_context = browser.new_context(
                            **pixel7,
                            storage_state=saved_state,
                            locale="en-IN",
                            timezone_id="Asia/Kolkata",
                        )
                        try:
                            restored_page = restored_context.new_page()
                            restored_page.set_content(
                                "<!doctype html><html><head><title>restored</title>"
                                "</head><body>storage state accepted</body></html>"
                            )
                            self.assertEqual(restored_page.title(), "restored")
                            self.assertIn(
                                "storage state accepted",
                                restored_page.locator("body").inner_text(),
                            )
                        finally:
                            restored_context.close()
                finally:
                    context.close()
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
