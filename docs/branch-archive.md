# Branch archive

**What this page is:** a permanent record of the branches that were deleted from
GitHub so the repository could be read without a wall of dead branches. Nothing
here is code or instructions — it is only names and commit IDs, kept so that a
branch can be rebuilt if it is ever wanted again.

**When:** 28 December 2026, by the nine-account bot maintainers.

**Rule used for deleting:** a branch was deleted only if a pull request from it had
already been **merged into `main`**. Merged means the owner read it, accepted it,
and the code is in `main` today. So deleting the branch removed a *label*, not any
work. Six branches belong to pull requests that were **closed without merging**, and
two never had a pull request at all — those were **not** deleted, because their code
is not in `main` and deleting them would throw that work away.

**How to restore one:** the commit must still exist in some clone of the
repository. From such a clone, push the commit back under its old name:

```
git push origin <commit>:refs/heads/<branch-name>
```

The commit IDs below were the branch tips at the moment of deletion.

## Deleted (46) — pull request already merged

| last commit | branch | commit | pull request |
|---|---|---|---|
| 2026-11-28 | `add-hiral-account6` | `e827a47` | #14 merged |
| 2026-11-28 | `add-mahendra-account5` | `9fb7c9e` | #13 merged |
| 2026-11-28 | `balance-aware-monthly-controller` | `1cc9575` | #7 merged |
| 2026-11-28 | `calendar-synced-5000-readiness` | `670d1ee` | #2 merged |
| 2026-11-28 | `clean-telegram-manager-summary` | `790da4f` | #10 merged |
| 2026-11-28 | `clean-telegram-summary` | `e8cf8e1` | #9 merged |
| 2026-11-28 | `eight-core-one-backup-reliability` | `98b6438` | #8 merged |
| 2026-11-28 | `fix-real-account-delays-and-claim-ci` | `e75f9d7` | #11 merged |
| 2026-11-28 | `rename-account1-to-panak` | `16eb104` | #4 merged |
| 2026-11-28 | `rename-account2-to-kirtan` | `89a3c96` | #3 merged |
| 2026-11-28 | `rename-account3-to-mayur` | `fea9fc9` | #5 merged |
| 2026-11-28 | `rename-account4-dev` | `3b7495c` | #12 merged |
| 2026-11-28 | `unified-nine-account-manager` | `462029a` | #6 merged |
| 2026-11-29 | `seven-day-claim-probation` | `2b7054f` | #15 merged |
| 2026-12-02 | `config/vikas-account8` | `676a31f` | #20 merged |
| 2026-12-02 | `fix/first-cycle-excludes-claimed-today` | `503b766` | #18 merged |
| 2026-12-02 | `fix/vimal-calendar-math-state-sync` | `a721789` | #16 merged |
| 2026-12-02 | `test/git-state-persistence-race` | `d851d0f` | #19 merged |
| 2026-12-03 | `config/dhaval-account9-nine-core` | `04295bb` | #21 merged |
| 2026-12-06 | `activate-nine-without-claim-probation` | `1a1e1aa` | #33 merged |
| 2026-12-06 | `adaptive-streak-planner` | `98049b1` | #23 merged |
| 2026-12-06 | `audit/add-playwright-runtime-smoke-2026-12-06` | `05a807d` | #28 merged |
| 2026-12-06 | `audit/fix-paused-diagnostic-newlines-2026-12-06` | `32a5ce0` | #29 merged |
| 2026-12-06 | `audit/fix-session-saver-help-final-2026-12-06` | `c7ce367` | #27 merged |
| 2026-12-06 | `audit/fix-session-secret-map-2026-12-06` | `1dabe24` | #25 merged |
| 2026-12-06 | `audit/sync-adaptive-pacing-docs-2026-12-06` | `f07deb9` | #24 merged |
| 2026-12-06 | `fix/fleet-telegram-alert-dedup` | `3193186` | #32 merged |
| 2026-12-06 | `maintenance/migrate-runners-ubuntu-24-04-2026-12-06` | `e05eb84` | #30 merged |
| 2026-12-06 | `multi-account-manager` | `da28e87` | #1 merged |
| 2026-12-06 | `test/pixel7-playwright-profile-smoke-2026-12-06` | `ef16006` | #31 merged |
| 2026-12-07 | `feat/atomic-fleet-ledger-reconciliation` | `b7a0c2a` | #36 merged |
| 2026-12-07 | `feat/human-practical-reasoning` | `e3b748b` | #40 merged |
| 2026-12-07 | `fix/all-nine-primary-rotation-model` | `14c340a` | #37 merged |
| 2026-12-07 | `fix/daily-fire-button-is-authoritative` | `abfaeca` | #39 merged |
| 2026-12-07 | `fix/monthly-slot-blocker-diagnostics` | `5af0d1d` | #35 merged |
| 2026-12-07 | `fix/normalized-rewardcenter-status` | `3b9e617` | #34 merged |
| 2026-12-08 | `feat/fixed-monthly-rotation-weekly-pace` | `53b2612` | #42 merged |
| 2026-12-08 | `feat/telegram-operations-report` | `08074b6` | #43 merged |
| 2026-12-09 | `feat/automatic-expiry-lot-reconstruction` | `ee0651c` | #47 merged |
| 2026-12-09 | `feat/seven-day-verified-pace-controller` | `6d50584` | #45 merged |
| 2026-12-09 | `feat/telegram-report-hybrid-layout` | `e2c04a9` | #44 merged |
| 2026-12-09 | `feat/three-day-balance-reconciliation` | `1498bab` | #46 merged |
| 2026-12-09 | `fix/seventh-day-bonus-fixtures-issue-49` | `ce3b6ac` | #50 merged |
| 2026-12-19 | `fix/block-preflight-when-streak-review-pending` | `8c18cd8` | #52 merged |
| 2026-12-19 | `fix/manual-day7-streak-reconciliation` | `33ed479` | #51 merged |
| 2026-12-24 | `fix/cdn-403-retry` | `20782c8` | #53 merged |

## Kept on purpose (8)

### Closed without merging (6) — code is not in `main`

| last commit | branch | commit | pull request |
|---|---|---|---|
| 2026-12-02 | `fix/manager-state-vimal-a7-dec2026` | `a1d19c3` | #17 closed |
| 2026-12-06 | `adaptive-streak-pacing` | `6ea23e4` | #22 closed |
| 2026-12-06 | `audit/fix-session-saver-help-2026-12-06` | `c7ce367` | #26 closed |
| 2026-12-07 | `feat/telegram-strategic-pause-summary` | `435ba34` | #38 closed |
| 2026-12-08 | `feat/dynamic-first-to-5000-forecast` | `653ae66` | #41 closed |
| 2026-12-09 | `fix/keep-known-point-lots-updated` | `5944ba3` | #48 closed |

### Never had a pull request (2)

| last commit | branch | commit | status |
|---|---|---|---|
| 2026-11-28 | `clean-telegram-notifications` | `0f69a42` | no pull request was ever opened from it |
| 2026-12-07 | `fix/button-driven-daily-claims` | `8abbe1d` | no pull request was ever opened from it |

## Also kept

- `main` — the live branch.
- `arena/0a075ca6-xiaomi-rewards-cloud-bot` — the working branch this archive page was
  written on.
