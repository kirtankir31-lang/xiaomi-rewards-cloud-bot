# Xiaomi Multi-Account Manager - Accounts 3-12

## Scope and protection

This manager handles Accounts 3 through 12 only. It does not import or launch
Accounts 1 or 2, and does not modify `claim.py` or the existing Account 1-2
workflow.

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

## Scheduling and readiness plan

The manager is scheduled for 03:15 IST. It processes eligible accounts in
sequence, with a random 5-, 10-, or 15-minute pause between them.

On the first run, the manager creates a fixed account calendar: one account
per month, in account-number order. It starts the first activation month far
enough ahead to allow a reminder on days 20-26 before activation. Each
account's planned readiness month is seven calendar months after its planned
activation month, with a target window of days 1-15. For example, if Account 3
is scheduled to activate in January 2027, its planned readiness window is
August 1-15, 2027.

The seven-month plan is based on the 170-points-per-week planning assumption.
It is an estimate, not a guarantee. Actual Xiaomi credits, account eligibility,
missed claims, and delayed setup can move the actual readiness date. The
manager reports both the planned window and a balance-based projection.

Between the 20th and 26th, the manager reminds about the next missing session
whose planned activation is approaching. Add that account's session by the
date in the reminder. Keep its enable variable unset or false, run diagnostic
mode, inspect the account-specific diagnostics, and only then set the variable
to true when you are ready for its planned activation. The manager never
automatically enables claims.

The manager does not stop or disable daily claim attempts when an account
reaches 5,000 points. The 5,000-point figure is a planning target only;
Xiaomi's own reward rules determine whether additional points are credited.

The state file `data/multi_account_state.json` stores the activation calendar,
detected balances, timestamps, and reminder metadata. It must not contain
session JSON, cookies, or tokens. The workflow commits state updates to the
branch on which it runs. The Actions token needs permission to push to that
branch; branch protection may require a different persistence arrangement.

Monthly reminders are marked as sent only after Telegram confirms successful
delivery. A temporary artifact-copy error is recorded in the logs and does not
stop the manager from attempting the remaining configured accounts.
