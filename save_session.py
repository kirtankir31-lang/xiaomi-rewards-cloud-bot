"""
Save one Xiaomi authenticated session locally.

Example:
    python save_session.py --account-id 7 --output auth_vimal.json

The account ID is used only to print the matching GitHub Actions secret/variable names.
Login and any OTP/security challenges must be completed manually.
"""
import argparse
import os
from pathlib import Path

from playwright.sync_api import sync_playwright

TARGET_URL = "https://m.store.mi.com/in/user/points-center"


def automation_runtime_authorized() -> bool:
    enabled = os.getenv("XIAOMI_AUTOMATION_ENABLED", "false").strip().lower()
    terms_confirmed = os.getenv("XIAOMI_AUTOMATION_TERMS_CONFIRMED", "false").strip().lower()
    return enabled == "true" and terms_confirmed == "true"


def parse_args():
    parser = argparse.ArgumentParser(
        description="Manually log in to Xiaomi and export one Playwright session."
    )
    parser.add_argument(
        "--output",
        default="auth.json",
        help="Local session file path (default: auth.json).",
    )
    parser.add_argument(
        "--account-id",
        type=int,
        choices=range(1, 10),
        help="Account number; prints the corresponding GitHub secret and enable switch.",
    )
    return parser.parse_args()


def main() -> int:
    if not automation_runtime_authorized():
        print(
            "AUTOMATION_PAUSED_TERMS_CLEARANCE_REQUIRED: refusing to open the Xiaomi "
            "session browser. Both XIAOMI_AUTOMATION_ENABLED and "
            "XIAOMI_AUTOMATION_TERMS_CONFIRMED must be explicitly true only after "
            "written Xiaomi clearance and a reviewed release."
        )
        return 2
    args = parse_args()
    auth_file = Path(args.output).expanduser().resolve()
    print("=" * 60)
    print("Xiaomi Session Saver")
    print("=" * 60)
    print(f"Launching Chromium browser to: {TARGET_URL}")
    print(f"Session output: {auth_file}\n")
    print("Instructions:")
    print("  1. Complete login manually in the opened browser window.")
    print("  2. Complete any required OTP, SMS, or security checks yourself.")
    print("  3. Ensure you are on Points Center and the daily fire toggle is visible.")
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
        input("Press Enter AFTER you have successfully logged in and loaded Points Center...")
        auth_file.parent.mkdir(parents=True, exist_ok=True)
        context.storage_state(path=str(auth_file))
        browser.close()

    if auth_file.exists():
        print(f"\n[OK] Storage state saved to {auth_file}")
        print("\nEncode this file to Base64 and save it as a GitHub Actions secret:")
        if args.account_id is not None:
            print(f"  Secret: MI_STORAGE_STATE_ACCOUNT{args.account_id}_B64")
            print(f"  Enable variable: ENABLE_DAILY_CLAIM_ACCOUNT{args.account_id}")
            print("  Keep the enable variable false until a diagnostic run verifies this session.")
        else:
            print("  Select the exact matching account secret; do not reuse another account's session.")
        print("  Windows PowerShell:")
        print(f'    [Convert]::ToBase64String([IO.File]::ReadAllBytes("{auth_file}"))')
        print("  Linux/macOS:")
        print(f'    base64 "{auth_file}" | tr -d \'\\n\'')
        print("\nSECURITY NOTICE: Never commit this session file or share it in chat.")
    else:
        print("\n[ERROR] Failed to save session file.")


if __name__ == "__main__":
    raise SystemExit(main())
