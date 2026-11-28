"""
Save Xiaomi Authenticated Session
Run this script locally on your workstation to manually log in and export
your Playwright session to auth.json.

Requirements:
    pip install playwright
    playwright install chromium

Usage:
    python save_session.py
"""

from pathlib import Path
from playwright.sync_api import sync_playwright

TARGET_URL = "https://m.store.mi.com/in/user/points-center"
AUTH_FILE = Path("auth.json")


def main():
    print("=" * 60)
    print("Xiaomi Session Saver")
    print("=" * 60)
    print(f"Launching Chromium browser to: {TARGET_URL}\n")
    print("Instructions:")
    print("  1. Complete login manually in the opened browser window.")
    print("  2. Complete any required OTP, SMS, or security checks yourself.")
    print("  3. Ensure you are on the Points Center page and the daily fire toggle is visible.")
    print("  4. Return to this terminal and press Enter to save the session.\n")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        context = browser.new_context(
            viewport={"width": 1440, "height": 1100},
            locale="en-IN",
            timezone_id="Asia/Kolkata",
        )
        page = context.new_page()
        page.goto(TARGET_URL)

        input("Press Enter here AFTER you have successfully logged in and loaded Points Center...")

        context.storage_state(path=str(AUTH_FILE))
        browser.close()

    if AUTH_FILE.exists():
        print(f"\n[OK] Storage state saved to {AUTH_FILE.name}")
        print("\nNext step: Encode auth.json to Base64, then save it as the matching account secret:")
        print("  PANAK: MI_STORAGE_STATE_PANAK_B64")
        print("  KIRTAN: MI_STORAGE_STATE_KIRTAN_B64")
        print("  (Legacy fallback names remain supported during migration.)")
        print("  Windows (PowerShell):")
        print('    [Convert]::ToBase64String([IO.File]::ReadAllBytes("auth.json"))')
        print("  macOS / Linux:")
        print("    base64 -w 0 auth.json\n")
        print("SECURITY NOTICE: Never commit auth.json to git or share it publicly.")
    else:
        print("\n[ERROR] Failed to save session file.")


if __name__ == "__main__":
    main()
