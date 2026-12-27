# Xiaomi Nine-Account Adaptive Pacing Model

**Production status (6 December 2026):** the adaptive planner and nine-account manager are deployed on `main`; PR #23 was merged. The scheduled production workflow is active, with five daily runs at 00:07, 02:07, 04:07, 06:07 and 08:07 IST (cron `37 18,20,22,0,2 * * *` UTC). The owner reports written Xiaomi clearance for the intended nine-account Daily Fire scope; the repository does not contain or independently verify that correspondence. Passing tests and an active workflow do not guarantee a successful Xiaomi check-in or point credit.

## 1. Product objective

Maintain at least one eligible account with a verified, non-expiring balance of 5,000 Mi Points during days 1–14 of each monthly slot. The monthly calendar aims for the 7th day so there is recovery time through the 14th. No account has a permanently assigned month or fixed slot position: the scheduler dynamically evaluates all nine primary accounts for each monthly slot from current verified data.

### All nine IDs are primary accounts

All nine IDs are first-class members of the live monthly rotation: KIRTAN (A2), PANAK (A1), MAYUR (A3), DEV (A4), MAHENDRA (A5), HIRAL (A6), VIMAL (A7), VIKAS (A8), and DHAVAL (A9). There is no backup, standby, reserve, or buffer account. Every configured ID continues its own daily check-in schedule, including after its wallet reaches 5,000; reaching 5,000 never disables an account or removes it from daily claiming, and no account is parked simply because another account holds a monthly redemption turn.

### Dynamic event-driven selection and state separation

Monthly account selection is event-driven across all nine primary accounts:

1. Evaluate all nine primary accounts from their own latest verified state (wallet balance, recorded redemptions, post-redemption verified credits, account-specific observed earning rate, remaining calendar-year credit allowance, point-lot expiry projections, and ledger reconciliation status).
2. Exclude accounts that cannot be certified as ready under verified data and applicable service limits.
3. Rank remaining certified accounts by real verified readiness (verified 5,000-point balances first, then earliest certified readiness date, then higher valid balance). Any of the nine accounts may be selected first or next; no account (including KIRTAN A2) is privileged.
4. Recalculate automatically after a recorded redemption, newly verified credits, point-lot expiry changes, or annual-allowance updates.
5. If no account is genuinely certifiable for a monthly slot, report the slot as `NOT_CERTIFIABLE` with the exact blockers rather than forcing an unready account or inventing a readiness date.

The model strictly separates four distinct states and never conflates them:

1. **Operational for daily claims:** the account has a valid session and enabled claim switch so it can execute daily check-ins (including at or above 5,000 points).
2. **Verified 5,000-point balance:** Xiaomi has freshly shown at least 5,000 points (and, when reconciled, non-expiring point lots).
3. **Eligible / certified for a monthly redemption slot:** the account meets operational, ledger-reconciliation, expiry, annual-allowance, recorded-redemption, and observed-rate requirements for that monthly window.
4. **Theoretical-only forecast:** an ideal mathematical projection (such as 170 points per completed seven-day segment) shown strictly as a non-binding reference, never as a certified readiness date or policy guarantee.

### Theoretical ideal reference versus policy eligibility

At the ideal maximum pace of 170 points per complete seven-day segment, a 5,000-point gap requires `ceil(5000 × 7 ÷ 170) = 206 days`. That 170-points-per-week figure is strictly an ideal mathematical benchmark, not a guaranteed earning rate.

Xiaomi India's published Rewards Club terms state a 5,000-point per-calendar-year limit and a 5,000-point wallet cap ([current Xiaomi India terms](https://www.mi.com/in/support/terms/mi-points/)), while the owner-confirmed operational model verified on live Xiaomi accounts establishes that redeeming Mi Points reopens earning capacity within the same calendar year up to the remaining space below the 5,000-point wallet ceiling (while preserving cumulative gross calendar-year credits immutably for audit). Each real refill forecast therefore depends on the account's actual remaining allowance across verified redemption cycles, verified point lots, expiry dates, recorded redemptions/cancellations/expiries, and observed earning history.

A balance carried forward can satisfy readiness in a monthly window without earning another 5,000 points, provided the underlying point lots remain unexpired through the window. Carrying a balance forward is not a fresh monthly accumulation or a new redemption cycle.

## 2. The only supported weekly outcomes

The planner accepts exactly:

| Planned points per seven-day segment | Daily claim pattern | Meaning |
|---:|---:|---|
| 10 | 1 claim | One ordinary daily reward |
| 20 | 2 claims | Two ordinary daily rewards |
| 30 | 3 claims | Three ordinary daily rewards |
| 40 | 4 claims | Four ordinary daily rewards |
| 50 | 5 claims | Five ordinary daily rewards |
| 60 | 6 claims | Six ordinary daily rewards; no seventh-day bonus |
| 170 | 7 consecutive claims | 7 × 10 daily points + 100 seventh-day bonus |

The set is enforced by `validate_weekly_tier`. An interpolated rate such as 55, 90, 100, or 157 is invalid. A mathematical break-even value may be fractional, but the calendar must choose an allowed discrete outcome and may round the required total upward.

## 3. Daily pattern, not just weekly arithmetic

A seven-day segment is anchored to the plan's start date, not an ISO calendar week. The default slow-tier patterns spread claims and leave breaks:

| Tier | Zero-based claim offsets in a full seven-day segment |
|---:|---|
| 10 | 6 |
| 20 | 2, 6 |
| 30 | 1, 3, 6 |
| 40 | 0, 2, 4, 6 |
| 50 | 0, 1, 3, 4, 6 |
| 60 | 0, 1, 2, 4, 5, 6 |
| 170 | 0, 1, 2, 3, 4, 5, 6 |

This is important because a nominal 60-point plan must not accidentally become six consecutive claims followed by an unplanned seventh-day bonus. Full segments end with a scheduled claim, so partial final segments are deliberately more conservative:

- A 1- or 2-day tail may use all available days; the previous full segment's final run plus at most two claims remains below six.
- A 3-day tail allows at most two claims.
- A 4-day tail allows at most three claims.
- A 5-day tail allows at most four claims.
- A 6-day tail allows at most five claims, using offsets `(0, 1, 3, 4, 5)` for that five-claim pattern so it starts with only two consecutive claims.
- A 170-point outcome is permitted only when seven consecutive claim days fit inside a full seven-day segment.

The partial-period caps account for the previous full segment's possible three-claim trailing run, not just its final single check-in. The date-pattern helper independently rejects any tier that is unsafe for a given partial-period length, so callers cannot bypass the allocator and build an unsafe tail. Every complete seven-day segment still includes at least one planned claim, so an account is not parked for multiple weeks.

## 4. Allocation algorithm and just-in-time objective

`allocate_weekly_tiers` uses dynamic programming over the number of available seven-day/partial periods. It considers only the outcomes physically reachable in each period.

The optimization order is:

1. Meet or exceed the points gap by the target date, if possible.
2. Minimize total planned points above the gap.
3. Among equal totals, put lower tiers earlier and higher tiers later, subject to streak-safe transitions.

**Cross-week streak constraint:** two 60-point segments may not be adjacent. The full-week 60 pattern ends with three claims and begins the next 60 pattern with three claims; placing those segments together would create six consecutive daily claims across the segment boundary. Xiaomi would then require a seventh-day claim and convert the supposed slow pair into an unexpected bonus event. The allocator tracks the previous tier as part of its dynamic-programming state and prohibits adjacent 60s. A 60 may be followed by another slow tier or a planned 170 tier; in the latter case, any day-seven bonus that occurs early in the 170 segment is still part of that planned 170 outcome.

This delays unnecessary acceleration and premature readiness, while preserving the deadline under the reward model. If no allocation can reach the target, the calendar returns `feasible=false` and reports the maximum reachable total and shortfall; it must not describe an impossible deadline as safe.

### Ideal 274-day refill composition (theoretical reference only)

As a pure mathematical benchmark under the ideal 170-point/week assumption, a full 5,000-point accumulation over 273–275 days uses the following discrete tier mixes:

| Available days | 10-point segments | 20 | 30 | 40 | 50 | 60 | 170 | Total |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 273 | 8 | 0 | 0 | 1 | 0 | 2 | 28 | 5,000 |
| 274 | 9 | 0 | 1 | 0 | 0 | 2 | 28 | 5,000 |
| 275 | 8 | 2 | 0 | 0 | 0 | 2 | 28 | 5,000 |

For example, the 273-day benchmark is `8×10 + 1×40 + 2×60 + 28×170 = 5,000`. Real account refill readiness is never forced onto a 9-month cycle; it is calculated dynamically from actual balance, recorded redemptions, verified post-redemption credits, observed earning rate, annual allowance, and point-lot expiry dates.

## 5. Live streak guard and claim idempotency

The Points Center's genuine reward-center response is the source of typed streak state. A response is accepted only when its HTTP status, Xiaomi error code, `userSign`, boolean `hasSignedToday`, and integer `signContinuousDay` pass validation.

Daily decision rules:

- If Xiaomi already reports `hasSignedToday=true`, do not click again.
- If a fresh status reports six completed consecutive days and `hasSignedToday=false`, claim the seventh day even if the slow calendar wanted a pause. This protects the 100-point bonus.
- If a slow plan's scheduled claim would create a six-day streak (live streak is five), pause instead of accidentally committing to an unplanned seventh-day bonus.
- A planned 170 segment may continue a streak of five because day six is part of the intended maximum-speed sequence; the manager persists a commitment to claim day seven.
- If a diagnostic finds a due claim, the manager re-evaluates the fresh Xiaomi status and can execute the scheduled claim in the same workflow run instead of waiting for another scheduled retry.
- A persisted seventh-day override is revalidated against a fresh live Xiaomi response before the click. A stale override is cancelled.
- For slow tiers, unavailable or malformed live streak status fails closed: do not guess from stale state and do not send an unverified click.

The browser still uses the existing strict three-state DOM gate and unique selector checks. The streak guard does not replace login, availability, or selector validation. No hidden API is synthesized; the manager listens to the reward-center request made by Xiaomi's own page.

### Reset-aware persistent streak memory (`streak_memory.py`)

Each of the nine accounts (`A1..A9`) maintains an independent persistent streak history (`streak_memory`) using `Asia/Kolkata` calendar dates and timestamps:

- Consecutive verified daily claims increment the reconstructed count (`Day 1 .. Day 7`); a confirmed seventh-day claim with verified `+100` weekly bonus evidence (`daily_fire_seventh_day_claim` with `110` points or `rewardcenter_api_day_seven` with `streak == 7`) completes that cycle so the following day rolls over cleanly to Day 1 only after its own successful claim. Arbitrary `+100` wallet changes never qualify as a weekly bonus.
- When a fresh `rewardcenter_api` check proves a streak reset after a single unrecorded calendar day, `record_confirmed_missed_day()` marks that exact missed date and resets the reconstructed streak to `0`. Across multi-day gaps or mismatched histories where exact missed dates cannot be established without guessing, `reset_boundary_events` stores the IST observation time, prior anchor, fresh Xiaomi values, evidence source, and any discrepancy without inventing missed dates.
- Timeouts, unavailable API responses, expired sessions, and intentional pacing waits never create missed-day events.
- Fresh installations and recoveries can store explicit API-derived anchors (`record_api_streak_anchor()`) without fabricating prior claim timestamps, credits, or bonuses; incomplete history returns `UNKNOWN` rather than guessing. Legacy `xiaomi_signed_dates` are imported into verified daily records only when corroborated by verified ledger/probation/API evidence and otherwise retained solely as unverified context (`legacy_unverified_dates`).
- Fresh same-day `rewardcenter_api` state stays authoritative; disagreements preserve every discrepancy and hold unrefreshed offline fallbacks (`CONFLICT` / `STREAK_HISTORY_CONFLICT_HOLD`) until resolved by verified live claim progression or explicit fresh same-day resolution (`resolve_streak_conflict_from_live_observation()`). Historical streak state never proves today's claim is still unclaimed (`CURRENT_DAY_VERIFICATION_REQUIRED`).

## 6. Session verification and immediate activation

The multi-day claim-probation wait has been retired by owner decision. Historical probation observations and bot-confirmed claim counters remain in state for audit continuity, but they do not block an account from the active rotation or force extra read-only monitoring days.

New or replaced sessions still receive one read-only cloud diagnostic before an automated click. That diagnostic must establish a healthy session and current typed Xiaomi streak state; login-required and degraded sessions remain quarantined, and manual reauthentication remains required for a logged-out account. Once those independent session safeguards pass, the account follows the normal adaptive weekly calendar immediately. The planner still decides which days are claim days, and the seventh-day streak guard is unchanged.

A manual claim during setup is recorded as already completed for that date. The bot does not click twice.

## 7. Live balance, redemptions, and event-driven recovery

The manager stores verified balances, date-stamped balance history, recorded redemption transactions, verified Xiaomi streak observations, and per-account adaptive calendars. Once the observed balance reaches or exceeds 5,000 points, the account continues its normal daily check-ins rather than stopping at the target. The wallet ceiling affects whether Xiaomi credits the expected points, not whether an otherwise eligible check-in may be attempted. Reaching 5,000 never starts a refill countdown.

### Dynamic refill calculation from recorded redemptions

A refill countdown starts only after an actual redemption transaction is recorded (`scripts/record_mi_points_redemption.py` / `mi_points_ledger.record_redemption_transaction`) and the resulting balance and point lots are reconciled. Redemptions may be partial or complete:

- Redeeming **2,500** from a 5,000-point wallet leaves **2,500** points (a 2,500-point remaining gap before post-redemption credits).
- Redeeming all **5,000** points leaves **0** points (a 5,000-point gap).
- Additional verified Daily Fire credits earned after the redemption reduce the remaining gap based on actual reconciled balance and valid unexpired point lots. Same-day credits require reliable chronological/balance ordering (`redeemed_at` vs `credited_at` timestamps, explicit `same_day_order`, or proof that the Daily Fire credit produced `balance_before`); ambiguous same-day ordering fails closed with `SAME_DAY_CREDIT_ORDER_UNVERIFIED`.
- Refill duration is projected from that account's own verified observed earning rate (never borrowed from another account or assumed to be 170/week).

Configuration eligibility and verified session readiness are separated: configuring a session secret allows running an initial read-only diagnostic, whereas automated daily claims and monthly-slot certification require `session_verified` (`session_health="healthy"` and `last_session_verified_at` present). Likewise, if an unattributed balance drop occurs without a recorded redemption, the manager flags it, leaves point lots unreconciled, and marks certified refill readiness as `NOT_CERTIFIABLE` (`REDEMPTION_NOT_RECORDED` / `POINT_LOTS_UNRECONCILED`) until the owner records the transaction and reconciles the remaining lots. If the ledger is unreconciled, annual allowance is unknown or exhausted, expiry information is insufficient, same-day credit ordering is unverified, or the observed earning rate is untrusted, the scheduler marks readiness as `NOT_CERTIFIABLE` with the exact blocker and does not manufacture a readiness date.

Future slot ranking evaluates all nine primary accounts dynamically from their real verified readiness without any fixed order or nine-month wait. After a recorded redemption, newly verified credits, expiry changes, or annual allowance updates, all nine accounts are re-evaluated and whichever eligible account is genuinely ready earliest takes the next open monthly slot. If no account is certifiable, the slot is explicitly reported as `NOT_CERTIFIABLE`.


Expected ordinary +10-point claims do not re-anchor the calendar every day. The manager preserves the original seven-day segment boundaries so a planned 20-, 30-, 40-, 50-, or 60-point week cannot silently accelerate because each successful claim moved the next planning start date forward. Replanning is triggered by a forced seventh-day bonus, an unexpected or unverified points delta, a balance decrease, reaching the 5,000-point target, a streak-safety hold, or the natural end of a segment. A day-six claim commitment is preserved through the next day's seventh-day claim; after that bonus, the plan is rebuilt from the following day.

After a balance decrease, a forced seventh-day bonus, a missed schedule, or a changed deadline, the calendar must be rebuilt from the latest known balance and live streak. The manager checks all nine accounts and can select a verified replacement when the current monthly account is not eligible or cannot meet the slot. If no replacement is eligible, the manager raises a fleet alert.

A forecast is only as reliable as its input: stale balances, missed daily runs, session expiry, reward-rule changes, and unobserved redemptions can make a previously feasible slot infeasible. GitHub Actions schedules can also be delayed or dropped. The workflow has retries and state persistence, but no unattended system can promise a Xiaomi credit will be granted.

## Annual accumulation and point-expiry ledger

The manager uses `mi_points_ledger.py` as a conservative per-account accounting guard:

- A Daily Fire credit is recorded once per local date only when Xiaomi's fresh pre-click streak status predicts exactly 10 ordinary points or 110 seventh-day points and the observed wallet delta matches that amount. A missing streak reading or any mismatched delta is not guessed; it closes the annual-credit budget until reconciliation.
- Duplicate or conflicting observations are not silently added.
- Each annual baseline stores the exact Daily Fire event IDs already included through its reconciliation date, preserving cumulative calendar-year gross credits immutably for audit. A verified check-in recorded later on that same calendar date is counted once; a check-in already included in the baseline is not counted again. Missing or malformed event snapshots fail closed and require owner reconciliation.
- Under the owner-confirmed earning model, recording an actual verified redemption (`record_redemption_transaction`) reopens same-calendar-year earning capacity up to remaining wallet space below 5,000 (`5,000 -> 0` reopens up to `5,000`; `5,000 -> 2,500` reopens up to `2,500`), enabling multiple redemption and refill cycles within one calendar year. Separate ledgers are maintained for gross verified calendar-year credits, verified redemptions, cancellation restorations (`record_redemption_cancellation`), expiry events (`record_point_expiry_event`), current wallet balance, remaining wallet capacity, and verified post-redemption credits. Unverified redemptions, expiry events, and cancellation restorations never create new earned credits or fake capacity.
- Positive balance movement outside a verified automated claim window is treated as an unattributed credit and blocks the annual-cap budget until an owner reconciles it.
- Negative balance movement is not automatically called a redemption. It marks point lots unreconciled because the manager cannot distinguish redemption, expiry, or another Xiaomi adjustment. Before an adaptive click, the child compares the live wallet with the manager's saved balance baseline and repeats the balance read immediately before interaction: negative deltas abort the click (`BALANCE_SNAPSHOT_MISMATCH_REQUIRES_RECONCILIATION`) and raise a reconciliation alert, missing or invalid balances fail closed (`BALANCE_UNAVAILABLE_HOLD` / `BALANCE_EXPECTATION_UNAVAILABLE_HOLD`), and any change between initial observation and the pre-click read aborts the click (`BALANCE_SNAPSHOT_CHANGED_BEFORE_CLICK_HOLD`). Positive increases do not block an eligible scheduled claim by themselves: an exact `+10` is treated as a hint of a likely manual claim to verify against Xiaomi's live claim status, and other positive increases (`+5`, `+37`, `+49`, `+227`, etc.) are treated as possible purchase or promotional credits that still defer to Xiaomi's live claim state and normal weekly pacing. This live-balance consistency check is separate from annual point-lot reconciliation.
- The per-calendar-year baseline must be explicitly reconciled from the account's own credit records. Owner-confirmed point-lot reconciliation is required for reliable expiry-aware refill forecasts; it is not an independent gate on an otherwise eligible daily check-in action. The forecast evaluates each monthly slot against that slot's own calendar year; an unverified future-year baseline is shown as a forecast limitation, not confused with current-year earning capacity. For expiry safety, it projects reconciled lots at both the first and fourteenth day of the window; if the wallet is below target on day one, the conservative refill calculation uses the day-fourteen balance. This may produce a false negative when points could be used earlier, but avoids promising a balance that expires before the window ends.
- The planner estimates the remaining credit requirement for an active 170-point segment: each remaining daily +10 claim plus the +100 seventh-day bonus. This estimate supports credit accounting and forecasts; lack of annual-credit headroom does not independently veto an otherwise eligible check-in action. If live streak status is unavailable, the separate streak guard still applies its configured safety rules. A verified sixth-day streak is protected with its required seventh-day claim, while a slow-plan action is held when fresh streak data is unavailable or the click would create an unplanned seventh-day commitment. A 170-point segment that crosses 31 December may make the annual-credit forecast unavailable until both calendar-year ledgers can be verified, but it is not by itself a reason to suppress an eligible Daily Fire maintenance click at or above 5,000 points.
- Before every adaptive click, the child validates the live wallet against the manager's saved balance baseline. Negative balance changes, missing or invalid baseline/live balances, and same-run balance changes immediately prior to interaction remain fail-closed. Legitimate positive increases (`+10` hint or non-`10` purchase/promotional credits) continue through live claim verification and weekly pacing without altering the weekly schedule. Separately, the wallet-capacity check reports whether the expected +10 or +110 award may fit under 5,000. If it may exceed the wallet ceiling, the gate returns `WALLET_CREDIT_MAY_LAPSE` and still permits the otherwise eligible check-in action; the manager records only a verified wallet increase as a credit. A 5,000-point wallet therefore does not stop Daily Fire maintenance, although Xiaomi may lapse subsequent points under its published cap.

The expiry date stored for a new verified credit uses the end of the month one year after credit, matching the FAQ's 5 March 2025 → 31 March 2026 example. It remains labelled as an estimate because the actual expiry shown in the Xiaomi account is authoritative. During owner reconciliation, an exact expiry date from Xiaomi can be supplied for each remaining lot. The bot does not invent historical credit lots or infer redemption order. Expired lots, mismatched lot sums, unknown positive movements, or negative balance movements close the account's annual-credit/refill forecast budget until the owner reconciles the remaining balance and lots; they do not independently suppress an otherwise eligible Daily Fire check-in.

**Accounting versus action gates:** a missing annual baseline, unexplained positive credit, or unreconciled point lots makes the credit ledger and refill forecast conservative or unavailable; these conditions alone do not put an otherwise eligible Daily Fire check-in into read-only mode. An unexplained live-balance decrease, a same-run live-balance change before click, missing/invalid wallet data, closed global release switch, unavailable streak data where required for a slow plan, ambiguous control, or unhealthy session can still hold an action. Manual reconciliation must be based on Xiaomi's account records, not the bot's balance history alone.

### Owner redemption recording utility

Do not hand-edit `data/multi_account_state.json` after redeeming Mi Points. First run a read-only diagnostic so `last_known_points` and `points_updated_utc` reflect the post-redemption wallet balance on the current Asia/Kolkata date, then record the verified transaction with `scripts/record_mi_points_redemption.py` (dry-run by default; requires `--apply`, creates a timestamped backup, and writes atomically):

```powershell
python .\scripts\record_mi_points_redemption.py `
  --account-id 2 `
  --redeemed-on 2027-08-07 `
  --redeemed-points 2500 `
  --balance-before 5000 `
  --balance-after 2500 `
  --order-reference XMIN-20270807-001 `
  --eligible-items-json .\local_eligible_items.json `
  --excluded-items-json .\local_excluded_items.json `
  --displayed-max-redeemable-points 2500 `
  --checkout-evidence-reference "Private checkout screenshot/receipt 2027-08-07 (retained offline)" `
  --checkout-evidence-file ..\private_receipts\checkout_20270807.png `
  --source "Xiaomi wallet voucher/order history checked on 2027-08-07" `
  --point-lots-json .\local_post_redemption_lots.json `
  --confirm-point-lots-reconciled
# Use --no-excluded-items instead of --excluded-items-json if checkout had zero excluded items.
# You can supply --checkout-evidence-sha256 <64-hex> in dry run or alongside --checkout-evidence-file to cross-check it.
# Persistent --apply always requires --checkout-evidence-file pointing to an existing readable file; manual digests alone cannot apply writes.
# Never commit private screenshots, receipts, or personal information to Git.
# Review dry-run output, then rerun the exact command with --apply to save.
```

The recorder requires the Xiaomi order reference, non-empty eligible product line items and values, explicit excluded items (or `--no-excluded-items`), Xiaomi's displayed maximum redeemable points limit, a non-sensitive checkout evidence reference plus a 64-character SHA-256 digest (and persistent `--apply` writes require `--checkout-evidence-file` to exist and be readable so the recorder computes and optionally cross-checks the SHA-256 directly from the file), and actual redeemed points. It rejects any transaction exceeding the displayed checkout limit or lacking/failing checkout evidence verification, without inventing any rounding formula. If a redemption happens on the same calendar day as a Daily Fire credit, supply `--redeemed-at` (timezone-aware ISO datetime) or `--same-day-order after_daily_credit|before_daily_credit` so post-redemption credits are classified strictly rather than guessed.

### Owner cancellation restoration and expiry recording utility

When Xiaomi cancels a previously redeemed order and restores points, or when points actually expire in Xiaomi's Mi Points history, run a fresh read-only diagnostic first so `last_known_points` and `points_updated_utc` match the post-event wallet balance on the current Asia/Kolkata date, then use `scripts/record_mi_points_adjustment.py` (dry-run by default; requires `--apply`, creates a timestamped backup, checks SHA-256 optimistic concurrency, and writes atomically):

```powershell
# 1. Record an owner-verified redemption cancellation restoration (reduces net redeemed capacity; never creates gross credits):
python .\scripts\record_mi_points_adjustment.py cancellation `
  --account-id 2 `
  --cancelled-on 2027-08-08 `
  --original-transaction-id rdm-20270807 `
  --cancellation-id cnl-20270808 `
  --restored-points 2500 `
  --balance-before 2500 `
  --balance-after 5000 `
  --source "Xiaomi order cancellation confirmation checked on 2027-08-08" `
  --point-lots-json .\local_post_cancellation_lots.json `
  --confirm-point-lots-reconciled
# Review the dry-run summary, then rerun with --apply to save atomically.

# 2. Record an owner-verified Xiaomi point expiry event (never creates earned credits; never reopens capacity):
python .\scripts\record_mi_points_adjustment.py expiry `
  --account-id 2 `
  --expired-on 2027-08-15 `
  --expiry-id exp-20270815 `
  --expired-points 500 `
  --balance-before 5000 `
  --balance-after 4500 `
  --expiry-evidence-basis exact_xiaomi_record `
  --source "Xiaomi Mi Points expiry history checked on 2027-08-15"
# Supply --point-lots-json and --confirm-point-lots-reconciled only when remaining lots are verified.
# Without --point-lots-json, the expiry event is preserved and point lots stay unreconciled so forecasts stay fail-closed.
# Never infer expiry merely because an estimated expiry date has elapsed; rerun with --apply only after verifying the dry-run output.
```

### Owner reconciliation utility

The state file is not reconciled by changing a boolean. Use the helper only after Xiaomi's credit/expiry records have been reviewed for that account:

```powershell
$AccountId = [int](Read-Host "Account ID (1-9)")
$Year = [int](Read-Host "Calendar year being reconciled")
$ReconciledThrough = Read-Host "Completed previous day (YYYY-MM-DD)"
$CreditedPoints = [int](Read-Host "Total points credited in that calendar year through the date")
$CurrentBalance = [int](Read-Host "Fresh Xiaomi wallet balance, matching saved manager state")
$PointLotsPath = Read-Host "Path to the local point-lots JSON file"
$Source = Read-Host "Xiaomi records reviewed (brief description)"
$ReconcileArgs = @(
    ".\scripts\reconcile_mi_points_ledger.py",
    "--account-id", "$AccountId",
    "--year", "$Year",
    "--credited-points-through-date", "$CreditedPoints",
    "--reconciled-through", "$ReconciledThrough",
    "--current-balance", "$CurrentBalance",
    "--point-lots-json", "$PointLotsPath",
    "--source", "$Source",
    "--confirm-point-lots-reconciled"
)
# First run is a dry run; it validates the values but does not modify manager state.
python @ReconcileArgs
if ($LASTEXITCODE -ne 0) { throw "Dry-run validation failed; manager state was not changed." }
$ApplyNow = Read-Host "Type APPLY only after checking the dry-run output"
if ($ApplyNow -ceq "APPLY") {
    python @ReconcileArgs --apply
    if ($LASTEXITCODE -ne 0) { throw "Apply failed; inspect the backup and error before retrying." }
} else {
    Write-Host "No state changes made."
}
```

The following point-lots JSON is **illustrative only**. Replace the dates, exact expiry dates, and amounts with the current account's actual Xiaomi records; the remaining amounts must sum exactly to that account's fresh wallet balance. The exact `expires_on` is optional; when supplied it is treated as the date shown by Xiaomi, otherwise the FAQ-based month-end estimate is used:

```json
[
  {"credited_on": "2026-06-01", "expires_on": "2027-06-30", "remaining_points": 300},
  {"credited_on": "2026-11-29", "remaining_points": 120}
]
```

The lot amounts must sum exactly to the fresh wallet balance and the `--current-balance` value must match the manager's saved observation. There are deliberately two dates: the annual-credit baseline is cut off at a completed previous day (not today), while the point-lot inventory is reconciled against the fresh wallet observation today. A current-day remaining lot is accepted only when it is covered by a verified Daily Fire event already recorded in the manager ledger; unknown current-day purchase/manual credits or unattributed positive balance movements are rejected until they can be included in a completed-day baseline. This prevents a same-day credit from being hidden outside the annual cap. `--credited-points-through-date` is the total points credited in the selected calendar year through the annual reconciliation date, including points subsequently spent or expired; it is **not** the wallet balance. Do not guess these values. If Xiaomi does not provide the necessary records, leave the ledger unreconciled and keep expiry-aware refill forecasts conservative or unavailable; an unreconciled ledger alone does not disable otherwise eligible Daily Fire check-ins. Keep the local point-lots JSON out of Git; it is a reconciliation input, not a repository artifact. The reconciliation command also requires the manager's saved wallet observation timestamp to resolve to the current `Asia/Kolkata` date; run a fresh read-only diagnostic first when it is stale. The CLI is **dry-run by default** and does not change state unless `--apply` is supplied after reviewing the validation output. An applied reconciliation writes a timestamped pre-reconciliation backup beside the state file; those backups and temporary files are ignored by Git.

## 8. Xiaomi India published caps and owner-reported clearance

The official Xiaomi India Rewards Club terms currently state that:

- Mi Points have a one-year validity period.
- A participant may accumulate a maximum of 5,000 Mi Points during a calendar year.
- The balance in an account cannot exceed 5,000 Mi Points; subsequent receivable points above the limit lapse.

Official reference: https://www.mi.com/in/support/terms/mi-points/ (checked 6 December 2026). The Xiaomi India FAQ also describes a 5,000-point earning limit: https://www.mi.com/in/support/guidance/xiaomi-rewards-faqs/.

Under Xiaomi India's published wording, points have a one-year validity period and wallets are capped at 5,000 points (receivable points above 5,000 may lapse). The owner has personally confirmed that redeeming Mi Points reopens earning eligibility within the same calendar year, so the earning budget models each cycle around verified redemptions and remaining wallet capacity up to 5,000 rather than permanently blocking once gross historical annual credits reach 5,000.

Twelve fresh 5,000-point targets in one year require 60,000 points. With nine independently eligible primary accounts where verified redemptions reopen up to 5,000 wallet capacity per cycle, sustainable pace (~170 points/week ceiling ≈ 8,850 points/year/account, ~79,650 points/year fleet-wide) supports multiple verified cycles per calendar year provided each account's redemptions, lot expiries, and session health remain individually verified. Always note that **nine-month** refill arithmetic is an illustrative pace benchmark only, never a forced schedule or a cap override.

If a balance is carried forward unredeemed, lots still expire and the manager tracks per-lot expiry dates separately (`expirations` and `verified_point_lots`). Expiry and cancellation restorations never add to gross earned credits or reopen capacity above actual verified net redemptions.

**Policy and permission context:** the published Xiaomi India Rewards Club terms state a 5,000-point maximum wallet balance ceiling and one-year validity; points receivable above the wallet ceiling may lapse. The public [Xiaomi India User Agreement](https://www.mi.com/in/about/agreement/) also contains general restrictions on scraping/extracting Site data and accessing Site content outside Xiaomi's provided interface. The owner reports that Xiaomi has provided written clearance for the intended nine-account Daily Fire scope and automation method (6 December 2026) and has personally verified that redeeming points reopens earning capacity within the same calendar year; that correspondence is not stored in this repository and cannot be independently verified from code. Retain the original response privately and ensure it covers the exact accounts, action, interface method, and post-5,000 check-in behavior being used. The repository's runtime switches record the owner's authorization attestation. Each account must remain independently eligible and operated by its registered holder.

**Production controls on `main`:** the scheduled `.github/workflows/multi-account-manager.yml` workflow is active and runs the nine-account manager five times a day, at 00:07, 02:07, 04:07, 06:07 and 08:07 IST. The workflow explicitly sets `XIAOMI_AUTOMATION_ENABLED=true`, `XIAOMI_AUTOMATION_TERMS_CONFIRMED=true`, and `XIAOMI_ADAPTIVE_CLAIMS_RELEASED=true` for the owner-reported scope. Local browser entrypoints default these controls to false unless explicitly supplied. Manual workflow dispatch defaults to `diagnostic`; a manual claim run requires selecting `claim`. The manager continues eligible Daily Fire check-ins at or above 5,000; annual-credit and wallet-capacity forecasts do not independently block that action. Missing or invalid sessions, ambiguous page controls, duplicate-completion state, balance-snapshot mismatch, closed global release, or required streak-safety holds remain action blockers. The production workflow persists manager state to `main`; CI tests validate mocked and deterministic logic, not live Xiaomi authorization, session validity, or guaranteed point credit.

## 9. Test and rollout gates

CI currently checks:

- Existing manager and account-isolation regression tests.
- Discrete tier validation and exact DP allocations.
- Partial-period streak safety.
- Dynamic nine-account monthly slot selection without fixed order or KIRTAN privilege.
- Partial and full redemption accounting, post-redemption credit tracking, and non-certifiable blockers for missing redemptions, unreconciled ledgers, untrusted rates, expired lots, and exhausted annual allowance.
- Fresh/stale live-streak decisions, sixth-day commitments, seventh-day override cancellation, and no duplicate click.
- Historical probation telemetry versus immediate activation, with initial-session diagnostic and login-quarantine safeguards retained.
- Policy-cap arithmetic and early fleet alerts.
- State persistence race tests and claim fail-closed safety tests.

The adaptive planner and manager are deployed on `main`, and the scheduled production workflow is active. Passing CI proves the tested program logic, not that a live Xiaomi session is valid, that a scheduled run completed, that Xiaomi will credit a reward, or that a monthly earning plan will remain available under Xiaomi's changing program rules.
