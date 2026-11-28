# Xiaomi India Daily Fire Check-in Bot

A private Playwright + GitHub Actions automation targeting **only** the single daily fire toggle on:

`https://m.store.mi.com/in/user/points-center`

## Exact Scope

- **Single Daily Reward Action**: The bot's only action is to press the exact same daily fire/check-in toggle once when Xiaomi shows it as available.
- **Streak Bonus Behavior**: Per verified account behavior, Xiaomi automatically credits the daily reward and the 7th-day streak bonus upon pressing this same daily fire toggle. No special 7th-day branch or button exists or is automated.
- **Strictly Prohibited**:
  - No monthly sharing, referral, social, or invitation tasks.
  - No separate weekly chest action.
  - No hidden/private APIs or signature reverse engineering.
  - No bypass of login, OTP, CAPTCHA, geolocation, or anti-bot protections.
- **Idempotency**: If today's check-in is already complete (`ALREADY_CLAIMED_NO_ACTION`), the bot does nothing.
- **Safety First**: No positional clicks, no blind clicking of first buttons, and zero unattended clicking on ambiguous or unverified elements.

---

## Safety Switches & Execution Modes

The workflow operates under two layers of safety switches:

1. **`BOT_MODE` (`diagnostic` vs `claim`)**:
   - `diagnostic` (Default): Loads the authenticated page, checks for login status, inspects the DOM, records candidate interactive elements, captures a diagnostic screenshot, and writes `artifacts/diagnostic.txt`. **Never clicks.**
   - `claim`: Attempts to click the single validated daily fire toggle.
2. **`ENABLE_DAILY_CLAIM_PANAK` (Repository Variable)**:
   - PANAK's scheduled job will refuse to click unless this variable is explicitly set to `true`. The legacy `ENABLE_DAILY_CLAIM` variable remains a fallback while you migrate.
3. **`CLAIM_BUTTON_SELECTOR` (Repository Variable)**:
   - Unattended claim mode strictly requires this variable to be configured and to match **exactly one** visible, enabled element. If empty or matching multiple elements, the bot aborts with `DAILY_FIRE_CONTROL_NOT_CONFIRMED` or `AMBIGUOUS_SELECTOR` and refuses to click.

---

## Setup & Deployment Guide

### 1. Export Your Authenticated Session Locally

Run the included session saver on your local PC:

```bash
pip install -r requirements.txt
playwright install chromium
python save_session.py
```

1. Log into your Xiaomi account manually in the opened browser window.
2. Complete any required OTP, SMS, or security verification yourself.
3. Ensure you have navigated to `https://m.store.mi.com/in/user/points-center` and the daily fire toggle is visible.
4. Return to the terminal and press `Enter` to generate `auth.json`.

> [!CAUTION]
> **Never commit `auth.json`, upload it as a public artifact, or paste it into chat.** It contains sensitive session authentication cookies.

### 2. Base64 Encode `auth.json`

Encode `auth.json` to a single Base64 string:

- **Windows PowerShell**:
  ```powershell
  [Convert]::ToBase64String([IO.File]::ReadAllBytes("auth.json"))
  ```
- **Linux / macOS**:
  ```bash
  base64 -w 0 auth.json
  ```
  *(or `base64 auth.json | tr -d '\n'` if `-w` is unsupported)*

### 3. Configure GitHub Secrets

In your private GitHub repository, navigate to **Settings → Secrets and variables → Actions → Secrets**:

| Secret Name | Description |
| :--- | :--- |
| `MI_STORAGE_STATE_PANAK_B64` | PANAK's single-line Base64 string from `auth.json` (preferred). |
| `MI_STORAGE_STATE_B64` | Legacy fallback for PANAK while migrating existing configuration. |
| `TELEGRAM_BOT_TOKEN` | Your Telegram bot API token from `@BotFather`. |
| `TELEGRAM_CHAT_ID` | Your numeric Telegram chat ID. |

### 4. Run Initial Diagnostic Inspection

1. Navigate to **Actions → Xiaomi India Daily Fire Check-in (PANAK + KIRTAN)**.
2. Click **Run workflow**, selecting `mode: diagnostic`.
3. Check the PANAK Telegram notification, workflow summary, and artifact `xiaomi-panak-diagnostics-<run_id>`. KIRTAN's separate artifact is named `xiaomi-kirtan-diagnostics-<run_id>`. 
4. Open `diagnostic.txt` inside the artifact. In diagnostic mode, it safely dumps candidate interactive elements (tags, classes, IDs, text, and relative positions) found near the check-in area.

### 5. Configure the Exact Unique Selector

From your diagnostic run or your local browser DevTools:
1. Identify the exact unique selector for the daily fire toggle (e.g. `#fire-checkin-btn` or a specific data attribute).
2. Verify uniqueness in DevTools console:
   ```javascript
   document.querySelectorAll('YOUR_SELECTOR').length === 1
   ```
3. In GitHub, go to **Settings → Secrets and variables → Actions → Variables**:
   - Create Variable: `CLAIM_BUTTON_SELECTOR`
   - Value: `YOUR_SELECTOR`
4. Re-run in `diagnostic` mode to confirm the log outputs:
   `Single daily fire control identified via configured selector.`

### 6. Enable Automatic Daily Claiming

1. In GitHub Variables, set `ENABLE_DAILY_CLAIM_PANAK` to `true` (or keep the legacy `ENABLE_DAILY_CLAIM` fallback until migrated).
2. Test manually by running the workflow with `mode: claim`.
3. Verify that Telegram reports either `DAILY_CLAIM_VERIFIED_POINTS_INCREASED` or `DAILY_CLAIM_UI_CONFIRMED`.
4. Scheduled workflow runs use `claim` mode, but each account can claim only when its corresponding enable variable is `true`; the PANAK and KIRTAN jobs retain their separate session and enable settings.

---

## Telegram Status Codes

| Status Code | Outcome | Exit Code | Description |
| :--- | :--- | :---: | :--- |
| `DAILY_CLAIM_VERIFIED_POINTS_INCREASED` | Success | 0 | Fire toggle clicked; points balance demonstrably increased. |
| `DAILY_CLAIM_UI_CONFIRMED` | Success | 0 | Fire toggle clicked; page updated to checked-in state. |
| `ALREADY_CLAIMED_NO_ACTION` | No Action | 0 | Today's claim was already complete; no click dispatched. |
| `DIAGNOSTIC_ONLY` | Diagnostic | 0 | Control inspected in diagnostic mode; no click attempted. |
| `AMBIGUOUS_SELECTOR` | Failure | 1 | Selector matched > 1 elements; click refused for safety. |
| `DAILY_FIRE_CONTROL_NOT_CONFIRMED` | Failure | 1 | No matching visible/enabled control found. |
| `LOGIN_REQUIRED` | Failure | 1 | Session expired; re-run `save_session.py` to refresh. |
| `CLICK_NOT_VERIFIED` | Failure | 1 | Click sent, but no points increase or completion state detected. |
| `ERROR` | Failure | 1 | Runtime exception or network timeout. |

---

## Security & Privacy Safeguards

- **Token Masking**: Telegram error handling automatically redacts bot tokens from exception logs.
- **URL Sanitization**: Query parameters and login tokens/tickets are stripped from all logged URLs.
- **Credential Storage**: Credentials exist only in GitHub Actions Secrets and local untracked `auth.json`.
- **Private Repository Enforcement**: Workflow and artifacts are designed solely for private repository use.
