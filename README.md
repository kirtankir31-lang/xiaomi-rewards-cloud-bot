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

## Current production status

Cloud access is paused. The scheduled workflow was removed from `main` while the exact Playwright + Reward Center endpoint access method is checked against Xiaomi India's [User Agreement](https://www.mi.com/in/about/agreement/). The account credentials and persisted state remain in place, but they are not used by an active cloud workflow. The only GitHub Actions workflow remaining on `main` runs tests.

The previous code had two modes:
- `diagnostic`: opened a Xiaomi page and inspected its contents without clicking.
- `claim`: attempted the single Daily Fire action after checks.

Both modes use automated access to Xiaomi content. A "read-only" diagnostic is not proof that such automation is permitted by the User Agreement. Do not run or re-enable either mode until Xiaomi has confirmed in writing that the precise access method is allowed.

## Historical account roster (reference only)

The nine account labels configured in the saved manager state are KIRTAN (A2), PANAK (A1), MAYUR (A3), DEV (A4), MAHENDRA (A5), HIRAL (A6), VIMAL (A7), VIKAS (A8), and DHAVAL (A9). This is a roster reference, not an active cloud rotation.

## Reactivation requirements

Do not restore the scheduled workflow or switch automated access back on unless all of the following are complete:

1. Xiaomi confirms in writing that Playwright page inspection, the Reward Center endpoint access, and the intended account arrangement are permitted.
2. Xiaomi confirms Daily Fire's treatment under the 5,000-point annual accumulation limit.
3. Every account has an owner-verified calendar-year credit baseline and an expiry-dated point-lot inventory taken from Xiaomi records.
4. A read-only acceptance plan is approved and the owner deliberately authorizes a reviewed deployment.
5. Repository branch protection and required checks are configured.

The adaptive development branch additionally requires both `XIAOMI_ADAPTIVE_CLAIMS_RELEASED=true` and `XIAOMI_AUTOMATION_TERMS_CONFIRMED=true`; both default to `false`. The terms flag is an owner attestation, not evidence of Xiaomi permission. Do not create or use additional IDs to work around point limits, and only use accounts whose registered holders have authorized the intended use.

---

## 5,000-point balance milestones and redemption tracking

The source code contains milestone, balance-decrease, and Telegram alert logic, but **none of these checks currently runs in GitHub Actions** because the production workflow is paused. The last persisted account balances remain in `data/multi_account_state.json`; they are historical observations, not a live Xiaomi query. No current cloud workflow sends balance or redemption alerts.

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
