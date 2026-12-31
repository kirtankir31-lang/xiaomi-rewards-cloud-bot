# Xiaomi Nine-Account Manager — Setup and Operating Rules

**Owner-reported clearance (6 December 2026):** The owner reports that Xiaomi cleared the intended nine accounts and the Daily Fire check-in automation method. This is an owner-provided operational attestation. The repository does not independently verify or store Xiaomi correspondence. Keep the automation within the reported account/method scope.

## Scheduled manager

The production workflow `.github/workflows/multi-account-manager.yml` runs the ordered nine-account manager **four times a day, at 00:07, 02:07, 04:13 and 06:17 IST** (timers `47 0`, `37 20` and `43 22` UTC; the 00:07 and 06:17 runs ride on external dispatches, and the `47 0` timer is the backstop for 06:17). Runs are serialized. The manual workflow-dispatch default is `diagnostic`; scheduled runs use `claim`. GitHub's scheduler is best-effort, so a slot can start late or be dropped, and the same check-in is never sent twice in one day. A final Telegram summary is sent on the last scheduled retry, while actionable issue alerts are deduplicated and are only sent by a `claim` run: a `diagnostic` dispatch can never claim, so a failure inside it is not evidence about an account and does not page the owner. A single failed browser step is treated as a flap rather than a fault — it still appears in the report, but it only alerts once the failure repeats on the next run, or immediately if the account's stored session is not healthy. A logged-out session, a missing secret, an Akamai block, or a wallet that does not reconcile alerts on the first sighting.

The production workflow explicitly sets `XIAOMI_AUTOMATION_ENABLED`, `XIAOMI_AUTOMATION_TERMS_CONFIRMED`, and `XIAOMI_ADAPTIVE_CLAIMS_RELEASED` to true for the owner-reported scope. Local scripts retain a default-deny posture when those controls are not supplied.

## Stable account and secret mapping

| Account | ID | Session secret |
|---|---:|---|
| KIRTAN | 2 | `MI_STORAGE_STATE_KIRTAN_B64` (fallback `MI_STORAGE_STATE_ACCOUNT2_B64`) |
| PANAK | 1 | `MI_STORAGE_STATE_PANAK_B64` (fallback `MI_STORAGE_STATE_B64`) |
| MAYUR | 3 | `MI_STORAGE_STATE_ACCOUNT3_B64` |
| DEV | 4 | `MI_STORAGE_STATE_ACCOUNT4_B64` |
| MAHENDRA | 5 | `MI_STORAGE_STATE_ACCOUNT5_B64` |
| HIRAL | 6 | `MI_STORAGE_STATE_ACCOUNT6_B64` |
| VIMAL | 7 | `MI_STORAGE_STATE_ACCOUNT7_B64` |
| VIKAS | 8 | `MI_STORAGE_STATE_ACCOUNT8_B64` |
| DHAVAL | 9 | `MI_STORAGE_STATE_ACCOUNT9_B64` |

Individual enable variables follow the numeric account IDs, with named aliases for KIRTAN and PANAK: PANAK (A1) uses `ENABLE_DAILY_CLAIM_PANAK` (fallback `ENABLE_DAILY_CLAIM`), KIRTAN (A2) uses `ENABLE_DAILY_CLAIM_KIRTAN` (fallback `ENABLE_DAILY_CLAIM_ACCOUNT2`), and accounts 3–9 use `ENABLE_DAILY_CLAIM_ACCOUNT3` through `ENABLE_DAILY_CLAIM_ACCOUNT9`. Each defaults to true when no variable is set; VIKAS (A8) also defaults to true but is now configurable through `ENABLE_DAILY_CLAIM_ACCOUNT8`. Only accounts whose registered holders have authorized their use may be configured.

Telegram configuration uses `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`. Never commit any secret or storage-state data.

## Post-5,000 rule — check-ins continue

An eligible daily check-in is not blocked just because:
- the wallet is at or above 5,000;
- the expected +10 or +110 credit may not fit below the wallet ceiling; or
- the annual-credit ledger is closed or unreconciled.

If the wallet does not increase after Xiaomi confirms the check-in, the manager records an uncredited observation, not a point-credit event. Only verified wallet increases are counted as credits. By owner-verified requirement, redeeming Mi Points reopens same-calendar-year earning capacity up to the remaining space below the 5,000-point wallet ceiling once the actual redemption transaction is recorded (`scripts/record_mi_points_redemption.py`). Cumulative gross calendar-year credits are kept intact for audit; unverified redemptions, expiry events, and cancellation restorations never create fake headroom or earned credits.

## Session and streak safeguards

- Fresh Xiaomi `hasSignedToday` and streak status are checked before an action.
- No multi-day claim-probation wait is required; historical probation counters are non-blocking telemetry. A new or replaced session still needs one successful read-only cloud diagnostic before its first automated click.
- Logged-out, manually reauthentication-required, or degraded sessions are not clicked; resolve those account-side issues manually.
- A streak-six observation protects the seventh-day reward. A planned sixth consecutive claim commits the manager to the next-day seventh-day action.
- Independent per-account reset-aware streak memory (`streak_memory.py`) records IST claim dates, API-confirmed missed-day resets / reset-boundary events, and verified seventh-day weekly bonuses without mistaking timeouts/pacing waits for missed days or substituting historical state for fresh current-day verification.
- An already-completed check-in is not repeated during retries.
- No OTP, CAPTCHA, geolocation, anti-bot, or access-control bypass is permitted.

## Annual credit and expiry ledger

The annual credit ledger counts only observed, verified Daily Fire credits. A wallet balance is not a substitute for annual credit history. The point-lot inventory must sum exactly to the current wallet balance and identify each lot's credit date and expiry. Exact Xiaomi expiry dates take precedence over FAQ-based estimates.

The reconciliation utility `scripts/reconcile_mi_points_ledger.py`, redemption recorder `scripts/record_mi_points_redemption.py`, and cancellation/expiry recorder `scripts/record_mi_points_adjustment.py` are dry runs by default. Use them only with account-history/checkout evidence checked against Xiaomi's own records; `--apply` is required to write validated updates atomically with timestamped backups and optimistic concurrency checks.

Unreconciled ledger data affects refill forecasts and annual credit calculations. It does not block otherwise eligible Daily Fire check-in actions.

## Deployment and repository

The test workflow validates the manager, planner, claim guards, persistence race handling, mocked browser safety, and points ledger. The production manager workflow uses `contents: write` to persist its account state. GitHub reports that branch protection is not configured for this private repository under the current plan; do not make the repository public as a workaround. Restrict repository access to trusted collaborators.
