# Xiaomi India Daily Fire Check-in Bot

> **Where everything is written down:** `docs/SYSTEM.md` — the accounts, every
> endpoint, what has been proven live, and how to change a URL or an error code
> when Xiaomi moves something. `docs/check-in-endpoint.md` covers the check-in
> call itself, with its proof. `docs/multi-account-setup.md` holds the account,
> secret and enable-variable tables. `docs/branch-archive.md` records branches
> that have been deleted. Start there before changing code.

**Operational scope (6 December 2026):** The owner reports Xiaomi has cleared the intended nine-account arrangement and the Daily Fire check-in automation method. This is an owner-provided attestation; this repository does not independently verify or store Xiaomi's correspondence. The production workflow in `.github/workflows/multi-account-manager.yml` runs the sequential nine-account manager **four times a day, at 00:07, 02:07, 04:13 and 06:17 IST** (00:07 and 06:17 arrive as external dispatches; the repository timers are `37 20`, `43 22` and `47 0` UTC). Manual dispatch defaults to diagnostic mode. The scheduled workflow explicitly opens the three runtime switches for this reported scope.

The bot targets only the Daily Fire check-in control on:

`https://www.mi.com/in/user/points-center` (fallback `https://m.store.mi.com/in/user/points-center`)

## How a check-in is actually sent

There are two paths, and the fast one runs first.

1. **Direct request (first).** `claim_via_api.py` reads today's state and, if the day is still unsigned, sends the single check-in request straight to Xiaomi's own endpoint — no browser. Nine accounts take about 15–20 seconds. `docs/check-in-endpoint.md` has the call and its proof.
2. **Browser (second, backstop).** `claim.py` drives the points-centre page and presses the same visible button a person would. This is slow (minutes for nine accounts) and now exists only for the case where the direct request is refused or the endpoint changes.

Both paths obey the same rule: read first, never send a second check-in for a day Xiaomi already reports as signed.

## Exact scope

- **One action:** press the same visible, enabled Daily Fire/check-in toggle once when Xiaomi reports that today's check-in is available.
- **Streak bonus:** Xiaomi controls the seventh-day bonus as part of its normal reward behaviour. No separate bonus button or task is automated.
- **Idempotency:** if Xiaomi already reports today's check-in complete, no duplicate click is sent.
- **Not automated:** monthly sharing, referral, social, invitation, weekly chest, or other reward tasks; no OTP/CAPTCHA/geolocation/anti-bot bypass; no positional or ambiguous clicks.

## Daily schedule and account order

The workflow covers four daily slots: 00:07 and 06:17 IST arrive as external dispatches, and the repository's own timers are `47 0`, `37 20` and `43 22` UTC (06:17, 02:07 and 04:13 IST). The `47 0` timer was added on 2026-12-31 as a backstop for the 06:17 dispatch. GitHub's scheduler is best-effort rather than punctual — a run can start minutes or hours late, and a slot can be skipped entirely, so the first attempt of the night may realistically land anywhere from about 00:45 to 01:10 IST. One concurrency group serializes the runs, and the state persistence step fetches and rebases before pushing manager state to `main`.

The sequential daily runner processes all nine primary accounts in the operational order below (this is only the daily script execution order, **not** a monthly slot priority or fixed rotation):

1. KIRTAN (A2)
2. PANAK (A1)
3. MAYUR (A3)
4. DEV (A4)
5. MAHENDRA (A5)
6. HIRAL (A6)
7. VIMAL (A7)
8. VIKAS (A8)
9. DHAVAL (A9)

Account enable variables remain individually configurable. VIKAS (A8) defaults to enabled as previously requested, and can now also be paused through `ENABLE_DAILY_CLAIM_ACCOUNT8` during setup or diagnostics. Missing secrets, manual reauthentication, degraded sessions, and an unsuccessful initial diagnostic can still keep an individual account in monitoring mode. The seven-day claim-probation wait is retired: it remains historical telemetry only and no longer delays an otherwise healthy, enabled account.

## Post-5,000 check-in behaviour

**Daily check-in actions continue when the wallet reaches or exceeds 5,000 points, and they are not stopped solely because the annual credit ledger is closed or unreconciled.** The wallet ceiling and annual credit ledger affect whether Xiaomi credits points, not whether an otherwise eligible daily check-in action may be attempted.

- When the wallet cannot accept the expected +10 or +110 reward, the manager records that the reward may lapse but still permits the eligible check-in action.
- If Xiaomi confirms the check-in and the wallet has no net increase, the event is recorded as an **uncredited check-in observation**. It is never added to credited-point totals or expiry lots.
- Only a verified expected wallet delta is recorded as a credited Daily Fire event.
- **Same-calendar-year re-earning after verified redemptions (owner-confirmed rule):** cumulative calendar-year gross credits remain preserved immutably for audit, while an owner-recorded verified redemption reopens same-year earning capacity up to the remaining space below the 5,000-point wallet ceiling (`5,000 -> 0` opens up to `5,000`; `5,000 -> 2,500` opens up to `2,500`). Multiple redemption/refill cycles are supported within the same calendar year. Unverified redemptions, expired points, and cancellation restorations never create fake headroom or new earned credits.

Missing annual baselines and point-lot reconciliation can make future refill forecasts unavailable or conservative. They do **not** independently suppress an otherwise eligible Daily Fire check-in action.

## Runtime controls and safeguards

The production workflow explicitly sets:

- `XIAOMI_AUTOMATION_ENABLED=true`
- `XIAOMI_AUTOMATION_TERMS_CONFIRMED=true`
- `XIAOMI_ADAPTIVE_CLAIMS_RELEASED=true`

Local scripts default these controls to false when run outside the production workflow. The terms-confirmation switch represents the owner's attestation; it is not itself proof of permission and must not be used to extend the automation beyond the owner's reported scope.

The manager refreshes Xiaomi's live check-in/streak state before a click, compares the live wallet with the manager's same-day snapshot, enforces the streak planner, and refuses ambiguous or unverifiable interactions. Session recovery remains manual. Never commit session JSON, cookies, encoded storage states, or Telegram credentials.

## 5,000-point readiness planner

The planner dynamically evaluates all nine primary accounts to identify an eligible account with a verified, non-expiring 5,000-point wallet during days 1–14 of each monthly slot. No account has a fixed month or privileged position. Configuring a secret alone does not certify a session until a read-only diagnostic verifies session health (`SESSION_NOT_VERIFIED_BY_DIAGNOSTIC`). Refill countdowns start only after an owner-recorded redemption transaction (`scripts/record_mi_points_redemption.py` / `record_redemption_transaction`) and reconciled point lots, while owner-verified cancellation restorations and exact expiry events are recorded via `scripts/record_mi_points_adjustment.py` (`record_redemption_cancellation` / `record_point_expiry_event`). Reconciliations and refills use account-specific verified earning history, remaining allowance across verified redemption cycles, and point-lot expiry projections; per-account reset-aware streak history (`streak_memory.py`) independently tracks IST claim/reset timelines while keeping fresh Xiaomi API checks authoritative and never inferring current-day availability from history alone. When a ledger is unreconciled, annual allowance is unknown or exhausted, expiry data is insufficient, same-day credit ordering is ambiguous, or the observed earning rate is untrusted, the slot is marked `NOT_CERTIFIABLE` rather than inventing a readiness date; the ideal 170-points/week figure is only a theoretical reference. Exact point lots must add up to the current wallet balance; estimates are marked separately from exact expiry dates.

## Telegram status and operations

The daily Telegram summary separates:
- whether the global check-in release switch is open;
- how many annual-credit/expiry ledgers are ready for reliable forecasts;
- confirmed check-ins, balance changes, session health, and accounts needing attention.

An unreconciled annual ledger must not be reported as though it disables daily check-in actions.

GitHub branch protection is not currently configured for this private repository under the available plan. The production workflow needs write access to persist manager state; protect the repository through an eligible plan before broadening contributor access or changing the deployment model.
