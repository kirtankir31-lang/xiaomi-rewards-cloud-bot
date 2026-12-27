"""Tests for keeping the browser's advertised identity truthful.

Playwright's device list carries the Chromium version Playwright ships. When a
different browser runs, replaying that version tells the site the engine is
newer than it is. These tests pin the rewrite to the version token only.
"""

import unittest

import claim

PLAYWRIGHT_PIXEL7 = {
    "user_agent": (
        "Mozilla/5.0 (Linux; Android 14; Pixel 7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/159.0.8154.6 Mobile Safari/537.36"
    ),
    "viewport": {"width": 412, "height": 839},
    "device_scale_factor": 2.625,
    "is_mobile": True,
    "has_touch": True,
}


class AlignDeviceToBrowserTests(unittest.TestCase):
    def test_same_browser_keeps_the_shipped_user_agent(self):
        device, aligned = claim.align_device_to_browser(
            PLAYWRIGHT_PIXEL7, "159.0.8154.6"
        )
        self.assertIsNone(aligned)
        self.assertEqual(device["user_agent"], PLAYWRIGHT_PIXEL7["user_agent"])

    def test_older_real_chrome_rewrites_only_the_version_token(self):
        device, aligned = claim.align_device_to_browser(
            PLAYWRIGHT_PIXEL7, "143.0.7499.4"
        )
        self.assertEqual(aligned, "Chrome/143")
        self.assertIn("Chrome/143.0.0.0 Mobile Safari/537.36", device["user_agent"])
        # Everything that decides layout and touch behaviour is untouched.
        self.assertEqual(device["viewport"], PLAYWRIGHT_PIXEL7["viewport"])
        self.assertEqual(device["device_scale_factor"], 2.625)
        self.assertIs(device["is_mobile"], True)
        self.assertIs(device["has_touch"], True)
        self.assertIn("Pixel 7", device["user_agent"])

    def test_the_shared_device_dictionary_is_never_mutated(self):
        claim.align_device_to_browser(PLAYWRIGHT_PIXEL7, "143.0.7499.4")
        self.assertEqual(PLAYWRIGHT_PIXEL7["user_agent"], PLAYWRIGHT_PIXEL7["user_agent"])
        self.assertIn("Chrome/159", PLAYWRIGHT_PIXEL7["user_agent"])

    def test_unknown_version_leaves_the_descriptor_alone(self):
        for version in ("", None, "unknown"):
            device, aligned = claim.align_device_to_browser(PLAYWRIGHT_PIXEL7, version)
            self.assertIsNone(aligned)
            self.assertEqual(device["user_agent"], PLAYWRIGHT_PIXEL7["user_agent"])

    def test_descriptor_without_a_user_agent_is_safe(self):
        device, aligned = claim.align_device_to_browser({"viewport": None}, "143.0.0.0")
        self.assertIsNone(aligned)
        self.assertEqual(device, {"viewport": None})

    def test_non_dictionary_input_does_not_raise(self):
        device, aligned = claim.align_device_to_browser(None, "143.0.0.0")
        self.assertEqual(device, {})
        self.assertIsNone(aligned)


if __name__ == "__main__":
    unittest.main()
