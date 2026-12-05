# Xiaomi Nine-Account Active Rotation Manager
## One workflow and one strict order
Nine accounts form the active daily-claim and monthly rotation. HIRAL (A6) is now active between MAHENDRA and VIMAL. One scheduled workflow and one sequential Python manager check the active accounts in this order:
1. **KIRTAN** — Account 2
2. **PANAK** — Account 1
3. **MAYUR** — Account 3
4. **DEV** — Account 4
5. **MAHENDRA** — Account 5
6. **HIRAL** — Account 6
7. **VIMAL** — Account 7
8. **VIKAS** — Account 8
9. **DHAVAL** — Account 9
The manager completes each active account subprocess before moving to the next configured account. It does not launch accounts in parallel. After a configured account run, it waits for a randomly selected 5, 10, or 15 minutes before starting the next configured account; it does not wait after the final configured account. Missing sessions, disabled claim switches, or accounts waiting for their calculated start are safely handled without blocking later accounts. Each retry starts again at KIRTAN and follows the core order.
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
| DHAVAL (9) | `MI_STORAGE_STATE_ACCOUNT9_B64` | `ENABLE_DAILY_CLAIM_ACCOUNT9` |
**Account claim defaults:** A1-A9 are enabled by default when their matching session secrets are present. HIRAL uses `MI_STORAGE_STATE_ACCOUNT6_B64` and `ENABLE_DAILY_CLAIM_ACCOUNT6`; set the enable variable to `false` to pause it. An account with no matching `MI_STORAGE_STATE_ACCOUNTn_B64` secret is skipped safely. New or replaced sessions receive a read-only cloud diagnostic before their first automated click; HIRAL's first processed run is therefore diagnostic-only before any automated claim.
**Do not rename or delete PANAK/KIRTAN's existing secrets or variables.** The workflow prefers the newer names and keeps the old names as fallbacks. Existing session data is passed to `claim.py` only for the account currently being processed; other accounts' session values are stripped from that child process.
The manager also requires `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`. It uses the repository's existing `CLAIM_BUTTON_SELECTOR` value. Review each account's diagnostic result for session validity; missing or expired sessions do not produce a successful claim.
### DHAVAL (Account 9)
DHAVAL is Account 9 and the ninth active account in the monthly rotation, not a standby account. Configure its session using `MI_STORAGE_STATE_ACCOUNT9_B64`. Its claim switch defaults to enabled, matching VIMAL (A7), VIKAS (A8), and A3-A5; set `ENABLE_DAILY_CLAIM_ACCOUNT9=false` to pause it. No separate Account 9 authorization variable is used by the manager.
## Monthly readiness calendar
The nine-account active calendar is anchored as follows; later assignments can be dynamically reordered by measured balances and earning pace:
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
| February 2028 | DHAVAL (9) | 7 February | 1-14 February |
| March 2028 onward | Return to KIRTAN (9-month cycle) | 7th | 1-14 each month |
After DHAVAL (9), the nine-account cycle returns to KIRTAN. Each active account's normal turn is approximately nine months after its prior turn.
The calculation uses each account's own rolling 35-day balance history only after at least 28 elapsed days between usable observations. Until then, 170 points/week (or another account's median) is a planning fallback only, never measured proof:
**Days required** = ceil((5,000 - current balance) × 7 ÷ points per week)
**Calculated start** = target date - days required
Once an account's first successful claim is recorded, its daily claims are not paused again for pacing. Reaching 5,000 does not stop claims. The manager never redeems points; it can only observe the balance reported by Xiaomi. If points are spent, the next observations and calculated pace must reflect the lower balance.
The nine-account long-run mathematical break-even is approximately **128 net points per week per account** from zero, assuming each active account gets about nine months to rebuild 5,000.
**Xiaomi points-cap caveat:** Xiaomi India's [Mi Points Terms](https://www.mi.com/in/support/terms/mi-points/) state both a maximum of 5,000 points accumulated during a calendar year and a maximum account balance of 5,000. The [Rewards Club FAQ](https://www.mi.com/in/support/guidance/xiaomi-rewards-faqs/) describes additional points being blocked at the 5,000 balance limit until existing points are redeemed. The published wording does not clearly settle whether redemption releases only balance capacity or also resets a separate annual accumulation cap, and it does not clearly establish whether Daily Fire rewards follow the same limits. Therefore the nine-account / approximately 128-points-per-week rotation is a **conditional balance-cap model**, not a guaranteed 12-month earning entitlement. Get written Xiaomi confirmation before relying on nine separate 5,000-point account cycles. Do not create or activate more IDs to work around an unclear limit; use only accounts you are authorized to manage.
## Balance watch, redemption detection, and dynamic next-month choice
The manager does not stop observing an account when it is waiting for its calculated claim start or when its claim-enable variable is false. If its session secret exists, it runs \`claim.py\` in read-only diagnostic mode to refresh the visible Mi Points balance. Diagnostic checks do not click the daily claim control and their per-account Telegram messages are suppressed.
As a balance approaches the **5,000-point target**, the manager sends escalating Telegram warnings at **4,800** (200 points remaining), **4,900** (100 remaining), and **4,990** (final 10-point warning). Each warning is sent once per earning cycle; if a balance jumps across multiple warning levels between checks, only the highest applicable warning is sent, avoiding a burst of stale alerts. Failed Telegram deliveries remain queued and retry, with a pending warning upgraded if the balance reaches a higher tier. When a balance reaches **5,000 or more**, the existing strongest achievement alert is sent separately. A detected balance decrease while below 5,000 rearms the warning sequence for the next earning cycle. While the balance remains at or above 5,000, the daily summary reports that the account is holding its ready balance and waiting for the owner's redemption.
The manager compares each new observed balance with the previous saved balance. A downward change is recorded with the previous balance, new balance, and difference. This is a **possible redemption or Xiaomi adjustment**; the bot cannot prove the reason for a decrease. If the balance falls below 5,000, the ready cycle closes and the account is eligible to build toward a future target again. If the owner redeems only part of the balance and it remains at or above 5,000, the account remains ready and the partial decrease is still recorded.
After each balance refresh, the manager recalculates the next month's account assignment. It keeps the current month's account fixed, then ranks other healthy core accounts with both a session and an enabled claim switch by their estimated date to 5,000, using that account's 35-day net earning history only after at least 28 elapsed days of observations exist and the fallback rate otherwise. The earliest projected account is selected for the next month; the remaining accounts are rotated after it. The assignment is saved and preserved during subsequent initialisation rather than being reset to the original fixed order each morning. Accounts returning `LOGIN_REQUIRED` are excluded until a fresh session passes diagnostic mode. If the current slot's account is unavailable, the manager selects another verified account from the nine-account active rotation when it meets the readiness criteria; otherwise it reports an incomplete rotation. A balance/reward forecast is not a guarantee.
Telegram uses a concise daily operational summary on the final scheduled slot (02:15 IST), after the retry window: accounts checked, claims completed, already-completed check-ins, verified points gained, and any monitoring count. The long probation counters, earning-rate calculations, and 12-month calendar remain in the saved manager state and GitHub Actions diagnostics, not the routine Telegram message. New actionable issues (missing session secret, logged-out session, timeout, or claim/automation failure) generate one compact alert immediately on whichever scheduled run detects them. The same unresolved issue is not repeated on later retries; it is re-armed after recovery. Account subprocesses do not send individual Telegram messages; the manager owns Telegram delivery. The 4,800 / 4,900 / 4,990 near-target warnings, the 5,000+ achievement alert, and balance-decrease alerts remain separate.
## Session logout and recovery
A `LOGIN_REQUIRED` result sets `manual_reauth_required`, records the login-required time, and removes that account from the eligible monthly candidate pool. The manager continues read-only diagnostic checks; it does not repeatedly attempt claim clicks with a known-expired session. After manually signing in and replacing only that account's GitHub secret, a successful diagnostic check clears the quarantine and makes the account eligible again. Three consecutive non-login errors also put the account into read-only recovery mode until a diagnostic succeeds. The manager never automates OTP/CAPTCHA/security challenges.
## Safe setup and rollout
1. Keep PANAK and KIRTAN's current session secrets and enable variables unchanged. Do not rotate either session during the migration.
2. Run the unified manager in diagnostic mode first. Verify the nine active accounts: KIRTAN (A2), PANAK (A1), MAYUR (A3), DEV (A4), MAHENDRA (A5), HIRAL (A6), VIMAL (A7), VIKAS (A8), and DHAVAL (A9).
3. Confirm each additional account's own session using diagnostic mode. The manager also performs a read-only cloud diagnostic for any new or replaced session before its first automated click.
4. A1-A9 are enabled by default when their session secrets are present; use the matching `ENABLE_DAILY_CLAIM_ACCOUNTn=false` variable to pause an account.
5. The scheduled run defaults to claim mode and processes the nine active IDs in the same ordered manager workflow. Later retry slots repeat the same ordered manager run; claim.py's already-claimed check prevents a second daily reward click.
For HIRAL, create a separate local session file without overwriting another account's session: `python save_session.py --account-id 6 --output auth_hiral.json`. Add its Base64 content as the GitHub Actions secret `MI_STORAGE_STATE_ACCOUNT6_B64`. The first manager check for this new session is read-only; automated claims start only after that diagnostic succeeds. Set `ENABLE_DAILY_CLAIM_ACCOUNT6=false` to pause HIRAL. Never commit `auth_hiral.json` or paste its contents into chat or Telegram.
For VIKAS, create a separate local session file without overwriting another account's session: `python save_session.py --account-id 8 --output auth_vikas.json`. Add the Base64 value from `auth_vikas.json` as secret `MI_STORAGE_STATE_ACCOUNT8_B64`. A8 is enabled by default when its secret is present; the manager performs a read-only cloud diagnostic before its first automated click. Set `ENABLE_DAILY_CLAIM_ACCOUNT8=false` to pause it.
The manager stores only balances, dates, labels, and schedule metadata in `data/multi_account_state.json`. Never commit session JSON, cookies, encoded storage states, or Telegram credentials. The state file is committed after each manager run. Queued scheduled runs check out the latest `main` tip and rebase the state commit before pushing, preventing a stale scheduled SHA from rejecting a newer state commit.
## Failure and notification behavior
Each account runs as its own subprocess. A failed account is recorded and the manager continues with the remaining accounts. Telegram receives the manager's account-by-account summary, including skipped accounts, calculated start dates, 5,000-point projections, and failures. Account-level already-claimed notifications are only enabled in the first slot; account-level failure alerts are enabled in the final slot. A successful Telegram API response confirms that Telegram accepted the message; it does not prove a device displayed it.