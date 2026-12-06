# Xiaomi India Daily Fire Check-in Bot

**STATUS — PRODUCTION SCHEDULE PAUSED (6 December 2026):** The owner reports Xiaomi has cleared the intended nine-account arrangement and this Daily Fire automation method. This is an owner-provided attestation; the repository does not store the Xiaomi correspondence. The production GitHub Actions workflow remains absent until a separate reviewed deployment is approved. Only the test workflow is active on the production branch; it does not log in to Xiaomi or perform account actions.

The source code historically targeted the single daily fire toggle on:

`https://m.store.mi.com/in/user/points-center`

The owner reports written Xiaomi clearance for the precise Playwright page-inspection / Reward Center access method and the intended nine accounts. Keep that clearance within its confirmed scope. The repository does not independently verify or retain the correspondence; see the current [India User Agreement](https://www.mi.com/in/about/agreement/) and do not extend automation to other methods or accounts.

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

## Runtime hard stop

The local manager, claim child, and local session saver all refuse to start any Xiaomi browser session unless **both** `XIAOMI_AUTOMATION_ENABLED=true` and `XIAOMI_AUTOMATION_TERMS_CONFIRMED=true` are explicitly supplied. Both default to false. This blocks diagnostic as well as claim mode, including direct execution of `claim.py`. The variables are operator release controls only; setting them is not Xiaomi permission. Do not set either to true until Xiaomi has confirmed the exact access method and account arrangement in writing, the accounting/reconciliation gates are complete, and a separately reviewed release is approved. The GitHub production workflow remains absent.

## Current production status

Cloud access is paused. The scheduled workflow was removed from `main` while the exact Playwright + Reward Center endpoint access method is checked against Xiaomi India's [User Agreement](https://www.mi.com/in/about/agreement/). The account credentials and persisted state remain in place, but they are not used by an active cloud workflow. The only GitHub Actions workflow remaining on `main` runs tests.

The previous code had two modes:
- `diagnostic`: opened a Xiaomi page and inspected its contents without clicking.
- `claim`: attempted the single Daily Fire action after checks.

Both modes use automated access to Xiaomi content. A "read-only" diagnostic is still automated page access and must stay within the owner-reported Xiaomi clearance. The production schedule remains disabled until a separately reviewed release is approved.

## Historical account roster (reference only)

The nine account labels configured in the saved manager state are KIRTAN (A2), PANAK (A1), MAYUR (A3), DEV (A4), MAHENDRA (A5), HIRAL (A6), VIMAL (A7), VIKAS (A8), and DHAVAL (A9). This is a roster reference, not an active cloud rotation.

## Reactivation requirements

Before restoring the scheduled workflow, complete the remaining release gates:

1. Keep the deployment inside the exact method/account scope the owner reports Xiaomi cleared.
2. Retain the 5,000-point calendar-year credit ledger and 5,000-point wallet accounting limits. Continue eligible daily check-in actions when the wallet or annual credit ledger is at its limit; record check-ins with no credited balance increase as **uncredited**, never as earned points. The current Xiaomi FAQ says point credits can resume after some existing balance is redeemed, while the formal terms say points over the wallet/annual limit are not credited.
3. Reconcile each account's annual credited-point baseline and expiry-dated point lots for reliable balance forecasts. Missing ledger data must not fabricate credits or stop an otherwise eligible check-in action.
4. Complete a mocked/read-only acceptance review and obtain the owner's explicit deployment approval.
5. Configure branch protection and required checks before production deployment.

Adaptive claim mode additionally requires `XIAOMI_ADAPTIVE_CLAIMS_RELEASED=true` on top of the two general runtime flags above; all three flags default to `false`. The terms flag is an owner attestation, not evidence of Xiaomi permission. Do not create or use additional IDs to work around point limits, and only use accounts whose registered holders have authorized the intended use.

---

## Historical 5,000-point planner and status codes

The source code retains the previous balance milestone, redemption-detection, Telegram alert, rotation, and login-recovery logic for audit. **These functions are not currently running in GitHub Actions** because the production workflow is paused. The last persisted account balances in `data/multi_account_state.json` are historical observations, not live Xiaomi data. No cloud balance refresh, daily claim, Telegram alert, or redemption monitor is active.

The nine-account planner aims to keep one eligible account ready at 5,000 points during days 1–14 of each month. The schedule is a conditional mathematical plan, not a guaranteed earning entitlement. The 5,000-point annual accumulation limit, wallet limit and one-year expiry govern actual point credits; daily check-in attempts continue after reaching the wallet target, but any reward Xiaomi does not credit is not counted. A partial redemption must be calculated from the actual observed remaining balance; a balance decrease alone does not prove the reason was redemption.

### Historical Telegram status codes

These are status strings retained in the source code and tests; no current cloud process emits them.

| Status Code | Historical meaning |
| :--- | :--- |
| `DAILY_CLAIM_VERIFIED_POINTS_INCREASED` | The previous bot detected a positive balance increase after a claim attempt. |
| `DAILY_CLAIM_UI_CONFIRMED` | The previous bot detected a checked-in page state. |
| `ALREADY_CLAIMED_NO_ACTION` | The previous bot detected today's claim was already complete. |
| `DIAGNOSTIC_ONLY` | The previous bot inspected a page without attempting a click. |
| `AMBIGUOUS_SELECTOR` | More than one candidate element matched; a click was refused. |
| `DAILY_FIRE_CONTROL_NOT_CONFIRMED` | No matching visible/enabled control was confirmed. |
| `LOGIN_REQUIRED` | The previous bot detected an expired or unauthenticated session. |
| `CLICK_NOT_VERIFIED` | A click was attempted but completion was not confirmed. |
| `ERROR` | Runtime exception or network failure. |

## Security & privacy

- **Cloud access pause:** only the test workflow remains on `main`; it does not log in to Xiaomi.
- **Credentials:** the existing account session secrets and persisted state were not changed by the pause. Never commit session JSON, cookies, encoded storage states, or Telegram credentials.
- **No account sharing:** use only accounts whose registered holders have authorized the intended activity.
- **No bypass:** do not automate or bypass OTP, CAPTCHA, geolocation, or anti-bot controls.
- **Reactivation:** honour the owner-reported Xiaomi clearance, complete the separate code/CI/accounting review, and require explicit deployment approval. A private repository and safe-click logic do not extend the scope of Xiaomi's clearance.
