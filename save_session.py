"""
Save one Xiaomi authenticated session locally.

Example:
    python save_session.py --account-id 7 --output auth_vimal.json

The account ID is used only to print the matching GitHub Actions secret/variable names.
Login and any OTP/security challenges must be completed manually.
"""
import argparse
import os
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

TARGET_URL = "https://m.store.mi.com/in/user/points-center"

# Keep this operator-facing map aligned with the production workflow's secret
# and variable aliases. PANAK and KIRTAN support named secrets plus legacy
# fallbacks; accounts 3-9 use their numeric names.
ACCOUNT_GITHUB_SETTINGS = {
    1: {
        "name": "PANAK",
        "secrets": ("MI_STORAGE_STATE_PANAK_B64", "MI_STORAGE_STATE_B64"),
        "variables": ("ENABLE_DAILY_CLAIM_PANAK", "ENABLE_DAILY_CLAIM"),
    },
    2: {
        "name": "KIRTAN",
        "secrets": ("MI_STORAGE_STATE_KIRTAN_B64", "MI_STORAGE_STATE_ACCOUNT2_B64"),
        "variables": ("ENABLE_DAILY_CLAIM_KIRTAN", "ENABLE_DAILY_CLAIM_ACCOUNT2"),
    },
    3: {
        "name": "MAYUR",
        "secrets": ("MI_STORAGE_STATE_ACCOUNT3_B64",),
        "variables": ("ENABLE_DAILY_CLAIM_ACCOUNT3",),
    },
    4: {
        "name": "DEV",
        "secrets": ("MI_STORAGE_STATE_ACCOUNT4_B64",),
        "variables": ("ENABLE_DAILY_CLAIM_ACCOUNT4",),
    },
    5: {
        "name": "MAHENDRA",
        "secrets": ("MI_STORAGE_STATE_ACCOUNT5_B64",),
        "variables": ("ENABLE_DAILY_CLAIM_ACCOUNT5",),
    },
    6: {
        "name": "HIRAL",
        "secrets": ("MI_STORAGE_STATE_ACCOUNT6_B64",),
        "variables": ("ENABLE_DAILY_CLAIM_ACCOUNT6",),
    },
    7: {
        "name": "VIMAL",
        "secrets": ("MI_STORAGE_STATE_ACCOUNT7_B64",),
        "variables": ("ENABLE_DAILY_CLAIM_ACCOUNT7",),
    },
    8: {
        "name": "VIKAS",
        "secrets": ("MI_STORAGE_STATE_ACCOUNT8_B64",),
        "variables": ("ENABLE_DAILY_CLAIM_ACCOUNT8",),
    },
    9: {
        "name": "DHAVAL",
        "secrets": ("MI_STORAGE_STATE_ACCOUNT9_B64",),
        "variables": ("ENABLE_DAILY_CLAIM_ACCOUNT9",),
    },
}


def account_github_settings(account_id: int) -> dict[str, object]:
    """Return the exact secret/variable names wired for one manager account."""
    if type(account_id) is not int or account_id not in ACCOUNT_GITHUB_SETTINGS:
        raise ValueError("account_id must be an integer from 1 through 9")
    settings = ACCOUNT_GITHUB_SETTINGS[account_id]
    return {
        "name": settings["name"],
        "secrets": tuple(settings["secrets"]),
        "variables": tuple(settings["variables"]),
    }


def automation_runtime_authorized() -> bool:
    enabled = os.getenv("XIAOMI_AUTOMATION_ENABLED", "false").strip().lower()
    terms_confirmed = os.getenv("XIAOMI_AUTOMATION_TERMS_CONFIRMED", "false").strip().lower()
    return enabled == "true" and terms_confirmed == "true"


def parse_args(argv=None):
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
    return parser.parse_args(argv)


def main(argv=None) -> int:
    # Parse first so standard CLI requests such as --help work without opening
    # a browser or requiring the runtime automation release switches. Calls
    # from tests/library code default to no CLI arguments; the executable
    # entrypoint passes sys.argv explicitly.
    args = parse_args([] if argv is None else argv)
    if not automation_runtime_authorized():
        print(
            "AUTOMATION_PAUSED_TERMS_CLEARANCE_REQUIRED: refusing to open the Xiaomi "
            "session browser. Both XIAOMI_AUTOMATION_ENABLED and "
            "XIAOMI_AUTOMATION_TERMS_CONFIRMED must be explicitly true only after "
            "written Xiaomi clearance and a reviewed release."
        )
        return 2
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
            settings = account_github_settings(args.account_id)
            print(f"  Account: {settings['name']} (A{args.account_id})")
            secret_names = settings["secrets"]
            print(f"  Secret (primary): {secret_names[0]}")
            if len(secret_names) > 1:
                print(f"  Secret (fallback): {secret_names[1]}")
            variable_names = settings["variables"]
            print(f"  Enable variable (primary): {variable_names[0]}")
            if len(variable_names) > 1:
                print(f"  Enable variable (fallback): {variable_names[1]}")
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
    raise SystemExit(main(sys.argv[1:]))
