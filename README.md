# Xiaomi India Daily Fire Check-in Bot

**STATUS — PAUSED (6 December 2026):** The production GitHub Actions browser-automation workflow has been removed pending written Xiaomi confirmation that this exact automated access method is permitted. The account-state file and existing session secrets were left unchanged. Only the repository's test workflow remains active; it does not log in to Xiaomi or perform account actions.

The source code historically targeted the single daily fire toggle on:

`https://m.store.mi.com/in/user/points-center`

Before reintroducing cloud automation, obtain written Xiaomi confirmation addressing the current [India User Agreement](https://www.mi.com/in/about/agreement/) restrictions on scraping/extracting Site data and accessing Site content outside Xiaomi's provided interface. The current Playwright page inspection and Reward Center endpoint use have not been confirmed as permitted.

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
2. **Per-account `ENABLE_DAILY_CLAIM_...` variables**:
   - The active daily-claim and monthly rotation uses nine accounts in this order: KIRTAN (A2), PANAK (A1), MAYUR (A3), DEV (A4), MAHENDRA (A5), HIRAL (A6), VIMAL (A7), VIKAS (A8), and DHAVAL (A9). HIRAL (A6) is now part of the active rotation. A1-A9 default to claims enabled; missing session secrets are skipped safely, and an explicit matching enable variable set to `false` pauses that account. New or replaced sessions receive a read-only cloud diagnostic before their first automated click. PANAK and KIRTAN retain their legacy fallback variable names.
3. **`CLAIM_BUTTON_SELECTOR` (Repository Variable)**:
   - Unattended claim mode strictly requires this variable to be configured and to match **exactly one** visible, enabled element. If empty or matching multiple elements, the bot aborts with `DAILY_FIRE_CONTROL_NOT_CONFIRMED` or `AMBIGUOUS_SELECTOR` and refuses to click.

---

## Setup & Deployment Guide

### 1. Export Your Authenticated Session Locally

Run the included session saver on your local PC:

```bash
pip install -r requirements.txt
playwright install chromium
python save_session.py --account-id 7 --output auth_vimal.json
```

1. Log into your Xiaomi account manually in the opened browser window.
2. Complete any required OTP, SMS, or security verification yourself.
3. Ensure you have navigated to `https://m.store.mi.com/in/user/points-center` and the daily fire toggle is visible.
4. Return to the terminal and press `Enter` to generate `auth_vimal.json` for VIMAL (A7). Omit the arguments to retain the default `auth.json` output.

> [!CAUTION]
> **Never commit `auth.json`, upload it as a public artifact, or paste it into chat.** It contains sensitive session authentication cookies.

### 2. Base64 Encode `auth.json`

Encode the account-specific session file (for VIMAL, `auth_vimal.json`) to a single Base64 string:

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
| `MI_STORAGE_STATE_ACCOUNT7_B64` | VIMAL (A7) session; A7 is enabled by default once this session secret is present. Set `ENABLE_DAILY_CLAIM_ACCOUNT7=false` to pause it. |
| `TELEGRAM_BOT_TOKEN` | Your Telegram bot API token from `@BotFather`. |
| `TELEGRAM_CHAT_ID` | Your numeric Telegram chat ID. |

### 4. Run Initial Diagnostic Inspection

1. Navigate to **Actions → Xiaomi Nine-Account Active Manager**.
2. Click **Run workflow**, selecting `mode: diagnostic`.
3. Check the Telegram manager summary and artifact `xiaomi-multi-account-diagnostics-<run_id>`.
4. Verify the nine active accounts in order: KIRTAN (A2), PANAK (A1), MAYUR (A3), DEV (A4), MAHENDRA (A5), HIRAL (A6), VIMAL (A7), VIKAS (A8), and DHAVAL (A9). Open the per-account diagnostic files. Diagnostic mode never clicks.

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

1. Keep PANAK and KIRTAN's current session secrets and enable variables unchanged; the unified manager maps their preferred and legacy names automatically.
2. HIRAL (A6), VIMAL (A7), VIKAS (A8), and DHAVAL (A9) are enabled by default like A3-A5 when their matching session secrets are present. A missing session secret is skipped safely; set an account's matching enable variable to `false` to pause it.
3. Test manually with `mode: claim` only for an account that is ready and explicitly enabled.
4. The unified manager is the only scheduled workflow. It runs the nine active accounts in sequence at 00:15, 01:15, and 02:15 IST. DHAVAL (A9) uses `MI_STORAGE_STATE_ACCOUNT9_B64`; A6-A9 default to enabled, and a new or replaced session is checked read-only before its first automated claim. Keep session secrets private and inspect account diagnostics for login or claim failures.

---

## 5,000-point balance milestones and redemption tracking

The unified manager checks configured account balances daily, including read-only checks while an account is waiting for its calculated claim start or its claim switch is disabled. It never clicks in diagnostic mode.

When an observed balance first reaches 5,000 Mi Points, the manager sends a separate one-time Telegram milestone alert for that ready cycle. It continues monitoring the balance while the owner decides when to redeem. A later downward change is recorded as a possible redemption or Xiaomi adjustment, with the previous balance, latest balance, and difference. The manager then recalculates which enabled account is projected to be ready for the next month.

The current month's assigned account is held fixed and its dynamically selected schedule is persisted between daily runs. The active rotation has nine monthly slots: KIRTAN (A2), PANAK (A1), MAYUR (A3), DEV (A4), MAHENDRA (A5), HIRAL (A6), VIMAL (A7), VIKAS (A8), and DHAVAL (A9). Each active account gets approximately nine months to rebuild 5,000 points. At a constant net earning rate this requires about 128 net points per week per account from a zero balance; the planning model uses 170 points per week until an account has at least 28 elapsed days of its own balance observations for a measured 35-day rate. The manager also reports a first-cycle deadline pace using the remaining balance, planned activation date and day-14 cutoff. The nine-account target is conditional on all nine accounts sustaining the required net pace and Xiaomi's rules permitting the earnings; it is not guaranteed. A partial redemption that leaves 5,000 or more points still leaves the account ready. A drop below 5,000 closes that ready cycle. The manager cannot guarantee Xiaomi reward amounts or infer the reason for every balance adjustment.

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
| `LOGIN_REQUIRED` | Failure | 1 | Session expired; the manager quarantines the account and switches to read-only diagnostics until a fresh manually created session passes a diagnostic check. |
| `CLICK_NOT_VERIFIED` | Failure | 1 | Click sent, but no points increase or completion state detected. |
| `ERROR` | Failure | 1 | Runtime exception or network timeout. |

---

## Login recovery and account health

When Xiaomi reports `LOGIN_REQUIRED`, the manager marks that account as needing manual reauthentication, excludes it from future monthly selection, and runs only read-only diagnostics. Create a fresh session by logging in manually, update only that account's GitHub secret, and let a diagnostic run verify it. A successful diagnostic clears the quarantine. Repeated non-login failures also put an account into read-only recovery checks; no automated OTP, CAPTCHA, or anti-bot bypass is attempted.

## Security & Privacy Safeguards

- **Token Masking**: Telegram error handling automatically redacts bot tokens from exception logs.
- **URL Sanitization**: Query parameters and login tokens/tickets are stripped from all logged URLs.
- **Credential Storage**: Credentials exist only in GitHub Actions Secrets and local untracked account-specific session files such as `auth_vimal.json`.
- **Private Repository Enforcement**: Workflow and artifacts are designed solely for private repository use.
