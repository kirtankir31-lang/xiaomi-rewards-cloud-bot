# Xiaomi Multi-Account Manager - Accounts 3-12

## Scope and protection

This manager handles Accounts 3 through 12 only. **Account 3 is displayed as MAYUR** in claim notifications and manager summaries. Its numeric account ID remains 3, and its existing `MI_STORAGE_STATE_ACCOUNT3_B64` secret and `ENABLE_DAILY_CLAIM_ACCOUNT3` variable names do not change.

The manager does not import or launch PANAK or KIRTAN, and does not modify
`claim.py` or the existing PANAK/KIRTAN workflow.

Each managed account runs in its own `claim.py` subprocess. Its session is
passed through the existing `MI_STORAGE_STATE_B64` environment variable.
Session data, cookies, and Telegram credentials must never be committed to Git.

## GitHub Actions configuration

Open the repository's **Settings > Secrets and variables > Actions**.

Create these ten repository secrets, each containing that account's own
Base64-encoded Playwright storage-state JSON:

- `MI_STORAGE_STATE_ACCOUNT3_B64`
- `MI_STORAGE_STATE_ACCOUNT4_B64`
- `MI_STORAGE_STATE_ACCOUNT5_B64`
- `MI_STORAGE_STATE_ACCOUNT6_B64`
- `MI_STORAGE_STATE_ACCOUNT7_B64`
- `MI_STORAGE_STATE_ACCOUNT8_B64`
- `MI_STORAGE_STATE_ACCOUNT9_B64`
- `MI_STORAGE_STATE_ACCOUNT10_B64`
- `MI_STORAGE_STATE_ACCOUNT11_B64`
- `MI_STORAGE_STATE_ACCOUNT12_B64`

Create the matching repository variables:

- `ENABLE_DAILY_CLAIM_ACCOUNT3`
- `ENABLE_DAILY_CLAIM_ACCOUNT4`
- `ENABLE_DAILY_CLAIM_ACCOUNT5`
- `ENABLE_DAILY_CLAIM_ACCOUNT6`
- `ENABLE_DAILY_CLAIM_ACCOUNT7`
- `ENABLE_DAILY_CLAIM_ACCOUNT8`
- `ENABLE_DAILY_CLAIM_ACCOUNT9`
- `ENABLE_DAILY_CLAIM_ACCOUNT10`
- `ENABLE_DAILY_CLAIM_ACCOUNT11`
- `ENABLE_DAILY_CLAIM_ACCOUNT12`

Keep each enable variable unset or `false` initially. The existing Telegram
secrets `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` are reused. The optional
`CLAIM_BUTTON_SELECTOR` repository variable is also passed through to `claim.py`.

## Safe first test

1. Add the session secret for only one new account.
2. Leave that account's enable variable unset or `false`.
3. Run **Xiaomi Multi-Account Manager (Accounts 3-12)** manually with mode
   `diagnostic`.
4. Inspect the uploaded `xiaomi-multi-account-diagnostics-*` artifact.
5. Only after confirming the correct account and session, enable that one
   account and manually dispatch mode `claim`.
6. Add further accounts individually after reviewing their diagnostic results.

A `diagnostic` run inspects configured sessions but does not enable claims.
A scheduled run uses `claim` mode and only attempts accounts whose matching
enable variable is `true` and whose session secret is present.

## Calendar-synchronised readiness plan

The manager assigns one account to each monthly readiness slot. The goal is
5,000 points by the 7th of that month, with the required readiness window
running from day 1 through day 14. A balance reached earlier remains ready;
the manager does not spend points or reset the balance.

The manager does **not** assume that every account earns exactly 170 points
per week. The 170/week setting is only a temporary fallback for an account
until at least 14 days of successful claim-mode balance history exist. It then
calculates that account's own rolling 35-day net pace. For accounts not yet
started, it uses the median observed pace from the already measured managed
accounts. The manager recalculates each future account's start date from:

`days required = ceil((5,000 - current balance) × 7 ÷ observed points per week)`

`calculated start date = target date (month day 7) - days required`

For example, with a zero balance and a measured 250 points/week, the estimated
time is 140 days, not 206 days. For an August 7, 2027 target, the calculated
start would be March 20, 2027. At the fallback 170/week, it would be January
13, 2027. This allows later accounts to start later when actual earning speed
is faster, while preserving one target account per month.

Before its calculated start date, a configured and enabled account is held
in a **pacing wait** and no claim is attempted. After the first successful
claim, its start date is fixed and the manager does not pause daily attempts
to manipulate its pace. This protects the daily/streak sequence from
unnecessary interruptions. If the balance reaches 5,000 early, it remains
ready for its assigned month and daily claim attempts continue; reaching
5,000 never disables future attempts.

The target date is a mathematical estimate, not a guarantee. Actual Xiaomi
credits, account eligibility, streak rules, missed claims, manual balance
changes, and delayed session setup can affect the result. The manager reports
the measured pace, calculated start date, projection, and target window in
its logs and Telegram summary. The first managed account starts from the
170/week fallback until its own 14-day history is available; later accounts
can use the observed median from earlier accounts.

Monthly reminders are sent on days 20-26 for the next missing account whose
calculated start is approaching. Add its session before the calculated start,
keep its enable variable false until diagnostic mode verifies the session,
then set it true so the manager can start it on schedule. The manager never
automatically enables claims.

The state file `data/multi_account_state.json` stores the activation calendar,
detected balances, timestamps, and reminder metadata. It must not contain
session JSON, cookies, or tokens. The workflow commits state updates to the
branch on which it runs. The Actions token needs permission to push to that
branch; branch protection may require a different persistence arrangement.

Monthly reminders are marked as sent only after Telegram confirms successful
delivery. A temporary artifact-copy error is recorded in the logs and does not
stop the manager from attempting the remaining configured accounts.
