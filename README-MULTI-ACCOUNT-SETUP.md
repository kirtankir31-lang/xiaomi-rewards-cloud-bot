# Xiaomi Nine-Account Manager — Current Status

**Owner-reported policy clearance (6 December 2026).** The owner confirms Xiaomi has cleared the intended nine-account arrangement and the automated check-in method. This is an owner-provided operational attestation; no Xiaomi correspondence or permission artifact is stored in this repository. Production scheduling remains paused pending a deliberate reviewed release. The account-state JSON and session secrets have not been changed.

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

## Owner-provided clearance and scope

The owner reports that Xiaomi has confirmed clearance for the nine intended accounts and the check-in method. The three runtime controls remain fail-closed until an explicit reviewed deployment; the owner attestation is not stored as a Xiaomi-issued document in this repository. Only the intended account holders' authorized accounts may be configured.

The public Xiaomi India User Agreement still contains general restrictions on scraping and access outside Xiaomi's interface. The project relies on the owner's separate confirmation for the precise method and account arrangement; any action outside that confirmed scope must remain disabled.

## Mi Points accounting blockers

Xiaomi's published India Mi Points terms state a 5,000-point calendar-year accumulation limit and a 5,000-point wallet ceiling. The FAQ says additional points can be credited after some existing points are redeemed. These are credit limits, not check-in-action stop conditions: the manager continues eligible Daily Fire actions after the wallet reaches 5,000. A check-in with no net wallet increase is recorded as uncredited and never added to point totals. Annual and expiry ledgers continue to count only credits actually observed in Xiaomi's wallet/history.

The current persisted manager state contains nine account records, but it does **not** contain an owner-verified annual credit baseline or a reconciled expiry-dated point-lot inventory for any account. A wallet balance alone cannot reconstruct historical points credited, manual adjustments, redemption history, or point expiries. Do not invent or infer those records.

## Production pause and repository state

- The scheduled production workflow file `.github/workflows/multi-account-manager.yml` was removed from `main` in safety-pause commit `102aae5b2439f4bfd2e2185a902515ee7e872ef0`.
- The account-state file and the nine existing session secrets were not edited by that pause.
- The remaining `.github/workflows/multi-account-manager-tests.yml` workflow runs tests only; it does not log in to Xiaomi or interact with user accounts.
- Runtime hard stop: `multi_account_manager.py`, `claim.py`, and `save_session.py` all refuse to start a Xiaomi browser unless `XIAOMI_AUTOMATION_ENABLED=true` and `XIAOMI_AUTOMATION_TERMS_CONFIRMED=true` are explicitly set. Both default to `false`; the terms flag is only an owner attestation, not Xiaomi permission.
- PR #23 remains a draft development proposal. Adaptive claim mode additionally requires `XIAOMI_ADAPTIVE_CLAIMS_RELEASED=true`, also defaulting to `false`. All three controls must remain closed until Xiaomi's written clearance and the separate accounting/release gates are complete.
- `main` is currently unprotected. The repository's rulesets API is unavailable for this private repository under the current GitHub plan. Do not make the repository public to bypass that limitation.

Reactivation still requires a reviewed read-only acceptance run, owner-verified annual credit baselines and point-lot expiries for accurate forecasts, branch protection, and a separate explicit deployment decision. The check-in action itself is no longer blocked merely because the annual-credit ledger is closed or the wallet is at 5,000; point-credit accounting remains conservative.
