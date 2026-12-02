# Xiaomi Eight-Core + One-Backup Account Manager

## One workflow and one strict order

Eight core accounts form the monthly rotation. Account 9 is a standby failover, not a normal monthly participant. One scheduled workflow and one sequential Python manager check the core accounts in this order:

1. **KIRTAN** — Account 2
2. **PANAK** — Account 1
3. **MAYUR** — Account 3
4. **DEV** — Account 4
5. **MAHENDRA** — Account 5
6. **HIRAL** — Account 6
7. **VIMAL** — Account 7
8. **VIKAS** — Account 8
Account 9 is checked after the core accounts only as a read-only standby. It can claim only when a core monthly slot is unavailable and all three conditions are met: Xiaomi explicitly authorizes the ninth ID, `MI_STORAGE_STATE_ACCOUNT9_B64` exists, and `ENABLE_DAILY_CLAIM_ACCOUNT9=true`.

The manager completes each account subprocess before moving to the next configured account. It does not launch accounts in parallel. After a configured account run, it waits for a randomly selected 5, 10, or 15 minutes before starting the next configured account; it does not wait after the final configured account. Missing sessions, disabled claim switches, or accounts waiting for their calculated start are safely handled without blocking later accounts. Each retry starts again at KIRTAN and follows the core order.

The old separate PANAK/KIRTAN scheduled workflow is removed in the same deployment so that a single account cannot be claimed concurrently by two scheduled workflows. The unified manager is the only scheduled workflow. It runs at **00:15, 01:15, and 02:15 India time** as three ordered retry slots. It uses the same `claim.py` code, session storage, and account-specific enable switches as before.

## Account credentials and enable switches

Open **Settings > Secrets and variables > Actions** in the private repository.

| Account | Session secret used by the manager | Enable variable used by the manager |
|---|---|---|
| PANAK (1) | `MI_STORAGE_STATE_PANAK_B64` (falls back to legacy `MI_STORAGE_STATE_B64`) | `ENABLE_DAILY_CLAIM_PANAK` (falls back to `ENABLE_DAILY_CLAIM`) |
| KIRTAN (2) | `MI_STORAGE_STATE_KIRTAN_B64` (falls back to legacy `MI_STORAGE_STATE_ACCOUNT2_B64`) | `ENABLE_DAILY_CLAIM_KIRTAN` (falls back to `ENABLE_DAILY_CLAIM_ACCOUNT2`) |
| MAYUR (3) | `MI_STORAGE_STATE_ACCOUNT3_B64` | `ENABLE_DAILY_CLAIM_ACCOUNT3` |
| DEV (4) | `MI_STORAGE_STATE_ACCOUNT4_B64` | `ENABLE_DAILY_CLAIM_ACCOUNT4` |
| MAHENDRA (5) | `MI_STORAGE_STATE_ACCOUNT5_B64` | `ENABLE_DAILY_CLAIM_ACCOUNT5` |
| HIRAL (6) | `MI_STORAGE_STATE_ACCOUNT6_B64` | `ENABLE_DAILY_CLAIM_ACCOUNT6` |
| VIMAL (7) | `MI_STORAGE_STATE_ACCOUNT7_B64` | `ENABLE_DAILY_CLAIM_ACCOUNT7` |
| VIKAS (8) | `MI_STORAGE_STATE_ACCOUNT8_B64` | `ENABLE_DAILY_CLAIM_ACCOUNT8` |
| Account 9 | `MI_STORAGE_STATE_ACCOUNT9_B64` | `ENABLE_DAILY_CLAIM_ACCOUNT9` |

**New accounts fail closed:** the manager treats a new session as read-only until its matching `ENABLE_DAILY_CLAIM_ACCOUNTn` variable is explicitly `true`. The workflow preserves the existing active behavior for A1-A5; A6 HIRAL, A7 VIMAL, and A8 VIKAS default to claims disabled. Set `ENABLE_DAILY_CLAIM_ACCOUNT7=false` before adding VIMAL's session, run a diagnostic check, and only enable claims after verifying the session and intending to start daily claiming.

**Do not rename or delete PANAK/KIRTAN's existing secrets or variables.** The workflow prefers the newer names and keeps the old names as fallbacks. Existing session data is passed to `claim.py` only for the account currently being processed; other accounts' session values are stripped from that child process.

The manager also requires `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`. It uses the repository's existing `CLAIM_BUTTON_SELECTOR` value. Keep each account's enable variable unset or false until its own session has passed a diagnostic check.

### Ninth-ID permission safety

The account order contains nine Xiaomi IDs. The previously stated Xiaomi permission covered up to eight IDs, so **Account 9 must remain unactivated unless Xiaomi has explicitly authorized the ninth ID**. Even if Account 9's session and enable variable exist, the manager will skip it until the repository variable `XIAOMI_ACCOUNT9_AUTHORIZED` is set to `true`. Do not set that variable without the required authorization. Accounts 1-8 are not affected by this guard.

## Monthly readiness calendar

The eight-core base calendar is anchored as follows; later assignments can be dynamically reordered by measured balances and earning pace:

| Target month | Account | Aim date | Readiness window |
|---|---|---:|---|
| June 2027 | KIRTAN (2) | 7 June | 1-14 June |
| July 2027 | PANAK (1) | 7 July | 1-14 July |
| August 2027 | MAYUR (3) | 7 August | 1-14 August |
| September 2027 | DEV (4) | 7 September | 1-14 September |
| October 2027 | MAHENDRA (5) | 7 October | 1-14 October |
| November 2027 | HIRAL (6) | 7 November | 1-14 November |
| December 2027 | VIMAL (7) | 7 December | 1-14 December |
| January 2028 | VIKAS (8) | 7 January | 1-14 January |
| February 2028 onward | Return to KIRTAN (8-month cycle) | 7th | 1-14 each month |

After VIKAS (8), the eight-core cycle returns to KIRTAN. Each account's normal turn is approximately eight months after its prior turn. Account 9 does not get a recurring monthly slot; it can replace an unavailable core account for the affected slot only when the ninth-ID authorization gate is open. The manager keeps a separate calculated claim-start date for each assigned account so it begins earning early enough to aim for 5,000 by the 7th. A target remains active through the 14th; after that window closes, its next slot is eight months later.

The calculation uses each account's own rolling 35-day balance history only after at least 28 elapsed days between usable observations. Until then, 170 points/week (or another account's median) is a planning fallback only, never measured proof:

**Days required** = ceil((5,000 - current balance) × 7 ÷ points per week)

**Calculated start** = target date - days required

Once an account's first successful claim is recorded, its daily claims are not paused again for pacing. Reaching 5,000 does not stop claims. The manager never redeems points; it can only observe the balance reported by Xiaomi. If points are spent, the next observations and calculated pace must reflect the lower balance.

The eight-account long-run mathematical break-even is approximately **144 net points per week per account** from zero, assuming the account gets about eight months to rebuild 5,000. This is the steady-state refill requirement, not every account's first-cycle deadline. For each initial calendar slot, the manager separately calculates the required pace from that account's current balance and planned activation date through the end of its own 1-14 readiness window. It requires 28 elapsed days of the account's own balance history before labelling its rate measured. A 35-day rolling history captures multiple weekly reward cycles, including streak rewards and missed days. A fallback rate or another account's median is only a planning estimate, not proof. All eight core sessions must also be configured, enabled and healthy. The 5,000-point aim date is a forecast, not an unconditional guarantee: Xiaomi reward amounts, streak credits, annual earning/holding limits, point expiry, account eligibility, failed logins, missed attempts, and manual redemptions can change the result. Confirm that the current Xiaomi terms apply to Daily Fire points before relying on a ten-year target.


**Xiaomi points-cap caveat:** Xiaomi India's [Mi Points Terms](https://www.mi.com/in/support/terms/mi-points/) state both a maximum of 5,000 points accumulated during a calendar year and a maximum account balance of 5,000. The [Rewards Club FAQ](https://www.mi.com/in/support/guidance/xiaomi-rewards-faqs/) describes additional points being blocked at the 5,000 balance limit until existing points are redeemed. The published wording does not clearly settle whether redemption releases only balance capacity or also resets a separate annual accumulation cap, and it does not clearly establish whether Daily Fire rewards follow the same limits. Therefore the eight-account / approximately 144-points-per-week rotation is a **conditional balance-cap model**, not a guaranteed 12-month earning entitlement. Get written Xiaomi confirmation before relying on twelve 5,000-point redemption cycles per year. Do not create or activate more IDs to work around an unclear limit, and keep Account 9 locked unless Xiaomi explicitly authorizes it.

## Balance watch, redemption detection, and dynamic next-month choice

The manager does not stop observing an account when it is waiting for its calculated claim start or when its claim-enable variable is false. If its session secret exists and the account is authorized, it runs \`claim.py\` in read-only diagnostic mode to refresh the visible Mi Points balance. Diagnostic checks do not click the daily claim control and their per-account Telegram messages are suppressed.

When a balance first reaches **5,000 or more**, the manager records a new ready cycle and sends a separate, prominent Telegram milestone message. That message is queued in the state file and retried if Telegram does not accept it. It is sent once for that ready cycle, not on every later check. While the balance remains at or above 5,000, the daily summary reports that the account is holding its ready balance and waiting for the owner's redemption.

The manager compares each new observed balance with the previous saved balance. A downward change is recorded with the previous balance, new balance, and difference. This is a **possible redemption or Xiaomi adjustment**; the bot cannot prove the reason for a decrease. If the balance falls below 5,000, the ready cycle closes and the account is eligible to build toward a future target again. If the owner redeems only part of the balance and it remains at or above 5,000, the account remains ready and the partial decrease is still recorded.

After each balance refresh, the manager recalculates the next month's account assignment. It keeps the current month's account fixed, then ranks other healthy core accounts with both a session and an enabled claim switch by their estimated date to 5,000, using that account's 35-day net earning history only after at least 28 elapsed days of observations exist and the fallback rate otherwise. The earliest projected account is selected for the next month; the remaining accounts are rotated after it. The assignment is saved and preserved during subsequent initialisation rather than being reset to the original fixed order each morning. Accounts returning `LOGIN_REQUIRED` are excluded until a fresh session passes diagnostic mode. If the current slot's account is unavailable, the manager can promote Account 9 as a replacement only when Xiaomi authorises the ninth ID and the backup session and enable switch are configured. Otherwise, it chooses a different healthy core account if one exists and reports an incomplete rotation. A balance/reward forecast is not a guarantee.

The manager sends the full daily balance/hold summary only on the first scheduled slot. The separate 5,000 milestone and balance-decrease alerts may be sent on any retry slot. Read-only monitor runs do not produce repeated per-account diagnostic Telegram messages. The three scheduled slots still run the same one ordered manager.

## Session logout and recovery

A `LOGIN_REQUIRED` result sets `manual_reauth_required`, records the login-required time, and removes that account from the eligible monthly candidate pool. The manager continues read-only diagnostic checks; it does not repeatedly attempt claim clicks with a known-expired session. After manually signing in and replacing only that account's GitHub secret, a successful diagnostic check clears the quarantine and makes the account eligible again. Three consecutive non-login errors also put the account into read-only recovery mode until a diagnostic succeeds. The manager never automates OTP/CAPTCHA/security challenges.

## Safe setup and rollout

1. Keep PANAK and KIRTAN's current session secrets and enable variables unchanged. Do not rotate either session during the migration.
2. Run the unified manager manually in diagnostic mode first. Verify that KIRTAN appears before PANAK, followed by MAYUR, DEV, MAHENDRA, HIRAL (A6), VIMAL (A7), and VIKAS (A8), with Account 9 shown separately as the locked standby.
3. Confirm each additional account's own session using diagnostic mode. Keep its enable switch false until the session is verified.
4. Set each account's enable variable to true only when that account is authorized and its session is ready.
5. Account 9 additionally requires Xiaomi authorization and `XIAOMI_ACCOUNT9_AUTHORIZED=true`.
6. The scheduled run defaults to claim mode and processes the eight core IDs in the fixed sequence, followed by a read-only standby check for Account 9 when separately authorized. The unified manager is the only scheduled owner of daily claims. Later retry slots repeat the same ordered manager run; claim.py's already-claimed check prevents a second daily reward click.

For VIMAL, create a separate local session file without overwriting another account's session: `python save_session.py --account-id 7 --output auth_vimal.json`. Keep `ENABLE_DAILY_CLAIM_ACCOUNT7=false`, add the Base64 value from `auth_vimal.json` as secret `MI_STORAGE_STATE_ACCOUNT7_B64`, and run the manager in diagnostic mode. Enable A7 only after the diagnostic confirms the correct VIMAL account and balance.

The manager stores only balances, dates, labels, and schedule metadata in `data/multi_account_state.json`. Never commit session JSON, cookies, encoded storage states, or Telegram credentials. The state file is committed after each manager run. Queued scheduled runs check out the latest `main` tip and rebase the state commit before pushing, preventing a stale scheduled SHA from rejecting a newer state commit.

## Failure and notification behavior

Each account runs as its own subprocess. A failed account is recorded and the manager continues with the remaining accounts. Telegram receives the manager's account-by-account summary, including skipped accounts, calculated start dates, 5,000-point projections, and failures. Account-level already-claimed notifications are only enabled in the first slot; account-level failure alerts are enabled in the final slot. A successful Telegram API response confirms that Telegram accepted the message; it does not prove a device displayed it.
