# Xiaomi Nine-Account Manager — Current Status

**Cloud automation paused (6 December 2026).** The production scheduled browser workflow was removed from `main` pending written Xiaomi confirmation that Playwright page inspection and Reward Center endpoint access are allowed under the current [Xiaomi India User Agreement](https://www.mi.com/in/about/agreement/). The account-state JSON and existing GitHub session secrets have not been changed. The only GitHub Actions workflow on `main` is the test workflow.

The source code and account mapping are retained for audit and future review. **No scheduled claims, cloud diagnostics, account balance refreshes, or Telegram monitoring are currently running.** The table below is a reference to the existing account configuration, not an instruction to create or update secrets while the pause is active.

## Account mapping (reference only)

| Account | Stable account ID | Historical session secret name | Historical enable-variable name |
|---|---:|---|---|
| KIRTAN | 2 | `MI_STORAGE_STATE_KIRTAN_B64` (legacy fallback `MI_STORAGE_STATE_ACCOUNT2_B64`) | `ENABLE_DAILY_CLAIM_KIRTAN` |
| PANAK | 1 | `MI_STORAGE_STATE_PANAK_B64` (legacy fallback `MI_STORAGE_STATE_B64`) | `ENABLE_DAILY_CLAIM_PANAK` |
| MAYUR | 3 | `MI_STORAGE_STATE_ACCOUNT3_B64` | `ENABLE_DAILY_CLAIM_ACCOUNT3` |
| DEV | 4 | `MI_STORAGE_STATE_ACCOUNT4_B64` | `ENABLE_DAILY_CLAIM_ACCOUNT4` |
| MAHENDRA | 5 | `MI_STORAGE_STATE_ACCOUNT5_B64` | `ENABLE_DAILY_CLAIM_ACCOUNT5` |
| HIRAL | 6 | `MI_STORAGE_STATE_ACCOUNT6_B64` | `ENABLE_DAILY_CLAIM_ACCOUNT6` |
| VIMAL | 7 | `MI_STORAGE_STATE_ACCOUNT7_B64` | `ENABLE_DAILY_CLAIM_ACCOUNT7` |
| VIKAS | 8 | `MI_STORAGE_STATE_ACCOUNT8_B64` | `ENABLE_DAILY_CLAIM_ACCOUNT8` |
| DHAVAL | 9 | `MI_STORAGE_STATE_ACCOUNT9_B64` | `ENABLE_DAILY_CLAIM_ACCOUNT9` |

## Why automation is paused

The current Xiaomi India User Agreement includes restrictions on scraping/extracting Site data and accessing Site content through methods other than the interface provided by Xiaomi. This repository's historical bot used Playwright to inspect page content and also queried a Reward Center endpoint. Whether that exact implementation is permitted is not established. The agreement also limits Mi Account use to the registered account holder; do not use credentials for accounts whose registered holders have not authorized the activity.

Before any automation is restored, obtain written Xiaomi confirmation addressing:

1. The precise Playwright browser interaction and Reward Center endpoint access.
2. Whether the intended nine-account arrangement is permitted and what account ownership/authorization is required.
3. Whether Daily Fire and seventh-day rewards count toward the 5,000-point calendar-year accumulation limit.

## Mi Points accounting blockers

Xiaomi's published India Mi Points terms specify a maximum of 5,000 points accumulated per calendar year, a maximum wallet balance of 5,000, and one-year validity. The public wording does not clearly establish whether Daily Fire rewards are exempt. Do not assume redemption resets the calendar-year accumulation cap.

The current persisted manager state contains nine account records, but it does **not** contain an owner-verified annual credit baseline or a reconciled expiry-dated point-lot inventory for any account. A wallet balance alone cannot reconstruct historical points credited, manual adjustments, redemption history, or point expiries. Do not invent or infer those records.

## Production pause and repository state

- The scheduled production workflow file `.github/workflows/multi-account-manager.yml` was removed from `main` in safety-pause commit `102aae5b2439f4bfd2e2185a902515ee7e872ef0`.
- The account-state file and the nine existing session secrets were not edited by that pause.
- The remaining `.github/workflows/multi-account-manager-tests.yml` workflow runs tests only; it does not log in to Xiaomi or interact with user accounts.
- Runtime hard stop: `multi_account_manager.py`, `claim.py`, and `save_session.py` all refuse to start a Xiaomi browser unless `XIAOMI_AUTOMATION_ENABLED=true` and `XIAOMI_AUTOMATION_TERMS_CONFIRMED=true` are explicitly set. Both default to `false`; the terms flag is only an owner attestation, not Xiaomi permission.
- PR #23 remains a draft development proposal. Adaptive claim mode additionally requires `XIAOMI_ADAPTIVE_CLAIMS_RELEASED=true`, also defaulting to `false`. All three controls must remain closed until Xiaomi's written clearance and the separate accounting/release gates are complete.
- `main` is currently unprotected. The repository's rulesets API is unavailable for this private repository under the current GitHub plan. Do not make the repository public to bypass that limitation.

Reactivation requires written Xiaomi approval, verified per-account annual credit baselines, verified point-lot expiries, a reviewed read-only acceptance run, branch protection, and a separate explicit owner decision. Until then, use Xiaomi's own official site/app interface directly; do not run the automated session/diagnostic scripts.
