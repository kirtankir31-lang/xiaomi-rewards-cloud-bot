# Xiaomi Unified Nine-Account Manager

## One workflow and one strict order

All nine account IDs are managed by one scheduled workflow and one sequential Python manager. The run order is fixed:

1. **KIRTAN** — Account 2
2. **PANAK** — Account 1
3. **MAYUR** — Account 3
4. Account 4
5. Account 5
6. Account 6
7. Account 7
8. Account 8
9. Account 9

The manager completes each account subprocess before moving to the next configured account. It does not launch the nine accounts in parallel. Missing sessions, disabled claim switches, or accounts waiting for their calculated start are safely skipped; they do not block later accounts. Each retry starts again at KIRTAN and follows the same order.

The old separate PANAK/KIRTAN scheduled workflow is removed in the same deployment so that a single account cannot be claimed concurrently by two scheduled workflows. The unified manager is the only scheduled workflow. It runs at **00:15, 01:15, and 02:15 India time** as three ordered retry slots. It uses the same `claim.py` code, session storage, and account-specific enable switches as before.

## Account credentials and enable switches

Open **Settings > Secrets and variables > Actions** in the private repository.

| Account | Session secret used by the manager | Enable variable used by the manager |
|---|---|---|
| PANAK (1) | `MI_STORAGE_STATE_PANAK_B64` (falls back to legacy `MI_STORAGE_STATE_B64`) | `ENABLE_DAILY_CLAIM_PANAK` (falls back to `ENABLE_DAILY_CLAIM`) |
| KIRTAN (2) | `MI_STORAGE_STATE_KIRTAN_B64` (falls back to legacy `MI_STORAGE_STATE_ACCOUNT2_B64`) | `ENABLE_DAILY_CLAIM_KIRTAN` (falls back to `ENABLE_DAILY_CLAIM_ACCOUNT2`) |
| MAYUR (3) | `MI_STORAGE_STATE_ACCOUNT3_B64` | `ENABLE_DAILY_CLAIM_ACCOUNT3` |
| Account 4 | `MI_STORAGE_STATE_ACCOUNT4_B64` | `ENABLE_DAILY_CLAIM_ACCOUNT4` |
| Account 5 | `MI_STORAGE_STATE_ACCOUNT5_B64` | `ENABLE_DAILY_CLAIM_ACCOUNT5` |
| Account 6 | `MI_STORAGE_STATE_ACCOUNT6_B64` | `ENABLE_DAILY_CLAIM_ACCOUNT6` |
| Account 7 | `MI_STORAGE_STATE_ACCOUNT7_B64` | `ENABLE_DAILY_CLAIM_ACCOUNT7` |
| Account 8 | `MI_STORAGE_STATE_ACCOUNT8_B64` | `ENABLE_DAILY_CLAIM_ACCOUNT8` |
| Account 9 | `MI_STORAGE_STATE_ACCOUNT9_B64` | `ENABLE_DAILY_CLAIM_ACCOUNT9` |

**Do not rename or delete PANAK/KIRTAN's existing secrets or variables.** The workflow prefers the newer names and keeps the old names as fallbacks. Existing session data is passed to `claim.py` only for the account currently being processed; other accounts' session values are stripped from that child process.

The manager also requires `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`. It uses the repository's existing `CLAIM_BUTTON_SELECTOR` value. Keep each account's enable variable unset or false until its own session has passed a diagnostic check.

### Ninth-ID permission safety

The account order contains nine Xiaomi IDs. The previously stated Xiaomi permission covered up to eight IDs, so **Account 9 must remain unactivated unless Xiaomi has explicitly authorized the ninth ID**. Even if Account 9's session and enable variable exist, the manager will skip it until the repository variable `XIAOMI_ACCOUNT9_AUTHORIZED` is set to `true`. Do not set that variable without the required authorization. Accounts 1-8 are not affected by this guard.

## Monthly readiness calendar

The repeating nine-month target order is anchored as follows:

| Target month | Account | Aim date | Readiness window |
|---|---|---:|---|
| June 2027 | KIRTAN (2) | 7 June | 1-14 June |
| July 2027 | PANAK (1) | 7 July | 1-14 July |
| August 2027 | MAYUR (3) | 7 August | 1-14 August |
| September 2027 | Account 4 | 7 September | 1-14 September |
| October 2027 | Account 5 | 7 October | 1-14 October |
| November 2027 | Account 6 | 7 November | 1-14 November |
| December 2027 | Account 7 | 7 December | 1-14 December |
| January 2028 | Account 8 | 7 January | 1-14 January |
| February 2028 | Account 9 | 7 February | 1-14 February |
| March 2028 onward | Repeat from KIRTAN | 7th | 1-14 each month |

After Account 9, the cycle repeats from KIRTAN every nine months. The manager keeps a separate calculated claim-start date for each account so it begins earning early enough to aim for 5,000 by the 7th. A target remains active through the 14th; after that window closes, its next slot is nine months later.

The calculation is based on each account's actual recent balance history whenever at least 14 days of usable observations exist. Until then, the configured 170 points/week is only a planning fallback:

**Days required** = ceil((5,000 - current balance) × 7 ÷ points per week)

**Calculated start** = target date - days required

Once an account's first successful claim is recorded, its daily claims are not paused again for pacing. Reaching 5,000 does not stop claims. The manager never redeems points; it can only observe the balance reported by Xiaomi. If points are spent, the next observations and calculated pace must reflect the lower balance.

The 5,000-point aim date is a forecast, not a guarantee. Xiaomi reward amounts, streak credits, account eligibility, failed logins, missed attempts, and manual redemptions can change the result. The 1st-14th window is a readiness deadline, not proof that Xiaomi will award a fixed amount.


## Balance watch, redemption detection, and dynamic next-month choice

The manager does not stop observing an account when it is waiting for its calculated claim start or when its claim-enable variable is false. If its session secret exists and the account is authorized, it runs \`claim.py\` in read-only diagnostic mode to refresh the visible Mi Points balance. Diagnostic checks do not click the daily claim control and their per-account Telegram messages are suppressed.

When a balance first reaches **5,000 or more**, the manager records a new ready cycle and sends a separate, prominent Telegram milestone message. That message is queued in the state file and retried if Telegram does not accept it. It is sent once for that ready cycle, not on every later check. While the balance remains at or above 5,000, the daily summary reports that the account is holding its ready balance and waiting for the owner's redemption.

The manager compares each new observed balance with the previous saved balance. A downward change is recorded with the previous balance, new balance, and difference. This is a **possible redemption or Xiaomi adjustment**; the bot cannot prove the reason for a decrease. If the balance falls below 5,000, the ready cycle closes and the account is eligible to build toward a future target again. If the owner redeems only part of the balance and it remains at or above 5,000, the account remains ready and the partial decrease is still recorded.

After each balance refresh, the manager recalculates the next month's account assignment. It keeps the current month's account fixed, then ranks other accounts that have both a session and an enabled claim switch by their estimated date to 5,000, using that account's 35-day net earning history when at least 14 days of observations exist and the fallback rate otherwise. The earliest projected account is selected for the next month; the remaining accounts are rotated after it. The assignment is recalculated as balances change, so a redemption can change which account is selected for the next month. The current month's already-assigned account is not displaced mid-month.

The manager sends the full daily balance/hold summary only on the first scheduled slot. The separate 5,000 milestone and balance-decrease alerts may be sent on any retry slot. Read-only monitor runs do not produce repeated per-account diagnostic Telegram messages. The three scheduled slots still run the same one ordered manager.

## Safe setup and rollout

1. Keep PANAK and KIRTAN's current session secrets and enable variables unchanged. Do not rotate either session during the migration.
2. Run the unified manager manually in diagnostic mode first. Verify that KIRTAN appears before PANAK, followed by MAYUR and Accounts 4-9.
3. Confirm each additional account's own session using diagnostic mode. Keep its enable switch false until the session is verified.
4. Set each account's enable variable to true only when that account is authorized and its session is ready.
5. Account 9 additionally requires Xiaomi authorization and `XIAOMI_ACCOUNT9_AUTHORIZED=true`.
6. The scheduled run defaults to claim mode and processes the nine IDs in the fixed sequence. The unified manager is the only scheduled owner of daily claims. Later retry slots repeat the same ordered manager run; claim.py's already-claimed check prevents a second daily reward click.

The manager stores only balances, dates, labels, and schedule metadata in `data/multi_account_state.json`. Never commit session JSON, cookies, encoded storage states, or Telegram credentials. The state file is committed after each manager run.

## Failure and notification behavior

Each account runs as its own subprocess. A failed account is recorded and the manager continues with the remaining accounts. Telegram receives the manager's account-by-account summary, including skipped accounts, calculated start dates, 5,000-point projections, and failures. Account-level already-claimed notifications are only enabled in the first slot; account-level failure alerts are enabled in the final slot. A successful Telegram API response confirms that Telegram accepted the message; it does not prove a device displayed it.
