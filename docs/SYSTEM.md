# The whole system, in one place

Written 2026-12-27. If Xiaomi changes something, read this first — it says what
each piece is for, what has already been proven live, and exactly where to cut
when a URL or an error number stops matching.

Two companion files: `docs/check-in-endpoint.md` (the endpoint and its proof) and
`docs/ADAPTIVE_PACING_MODEL.md` / `docs/PRACTICAL_REASONING_MODEL.md` (the points
planning).

---

## 1. What the bot is for

Nine Xiaomi India accounts earn Mi Points. One check-in earns +10 points a day,
and the seventh consecutive day in a streak earns a bonus (the ledger caps a
single day's fire credit at **110**). Points expire and there is an annual
accumulation cap of **5,000** per account (`mi_points_ledger.py:28`,
`fixed_rotation.py:36`).

The bot exists to do that check-in every day for all nine accounts, from GitHub
Actions, with no laptop involved, and to post a Telegram summary.

## 2. The nine accounts

The ids are fixed, and so is the order. They appear in the state file as
`accounts["1"] … ["9"]` with a `label` (`data/multi_account_state.json`).

| id | label | storage-state secret |
|---|---|---|
| 1 | PANAK | `MI_STORAGE_STATE_PANAK_B64` (falls back to `MI_STORAGE_STATE_B64`) |
| 2 | KIRTAN | `MI_STORAGE_STATE_KIRTAN_B64` (falls back to `MI_STORAGE_STATE_ACCOUNT2_B64`) |
| 3 | MAYUR | `MI_STORAGE_STATE_ACCOUNT3_B64` |
| 4 | DEV | `MI_STORAGE_STATE_ACCOUNT4_B64` |
| 5 | MAHENDRA | `MI_STORAGE_STATE_ACCOUNT5_B64` |
| 6 | HIRAL | `MI_STORAGE_STATE_ACCOUNT6_B64` |
| 7 | VIMAL | `MI_STORAGE_STATE_ACCOUNT7_B64` |
| 8 | VIKAS | `MI_STORAGE_STATE_ACCOUNT8_B64` |
| 9 | DHAVAL | `MI_STORAGE_STATE_ACCOUNT9_B64` |

Each secret is a base64 Playwright storage-state JSON. Only cookies whose domain
contains `mi.com` are ever sent (`claim_api.build_cookie_header`); the probe
reports how many were sent and nothing about their values.

Per-account pause switches are repository **variables**, read by both paths:
`ENABLE_DAILY_CLAIM_PANAK`, `ENABLE_DAILY_CLAIM_KIRTAN`,
`ENABLE_DAILY_CLAIM_ACCOUNT3` … `ACCOUNT9`, with `ENABLE_DAILY_CLAIM` as the
broad fallback. A paused account is skipped by the browser run *and* by the HTTP
claim (`claim_via_api.py:230`, verdict `SKIPPED_DISABLED`).

## 3. The two ways to claim

### 3a. Over HTTP — the simple way (proven 2026-12-27)

```
GET https://in-go.buy.mi.com/in/loyalty/signtoday?from=pc
Cookie: <that account's mi.com cookies>
```

| answer | meaning |
|---|---|
| `errno: 0` | the day is signed now; +10 points |
| `errno: 190000` | that account already signed today — nothing is awarded again |

`claim_via_api.py` is the whole write step: read state → **check the week's plan**
→ one GET → read state again → verdict. At most two requests per account ever;
the second is only a fallback (`GET /in/tokens/task/complete?task_id=<Daily
check-ins id>`, id taken from `/loyalty/tasklist`) and only when the first was
refused.

**The plan gate.** The HTTPS claim now reduces and increases with the week
exactly like the browser. Before sending anything it asks
`paced_claim_plan.adaptive_daily_claim_decision` — the *same* function the
browser child uses, moved into its own module on 2026-12-28 so the two paths
cannot drift. A week set to six claims pauses on the seventh day with
`SKIPPED_PACE_PAUSE`, and nothing is sent; a seven-claim week claims every day.
Until this change the HTTPS path ignored the plan completely and claimed every
enabled account every day, so the report could say 6/7 while seven were spent.

### 3c. What the HTTP step writes down

A claim is only half the job — the day has to be remembered, or the week's pace
review has nothing to read. `claim_state_recorder.py` does that, from the same
numbers the claim already read:

* the wallet row for the day (`balance_history`, `last_known_points`,
  `points_updated_utc`) — the same shape `multi_account_manager.observe_balance_change`
  writes, and a test compares the two so they cannot drift;
* the dated credit in the annual ledger, through
  `mi_points_ledger.record_verified_daily_fire_credit`, which refuses a duplicate
  day and refuses a credit whose wallet delta is not the expected 10 or 110;
* a check-in that moved no points is recorded as an uncredited observation, never
  as points;
* the `xiaomi_*` mirrors and `xiaomi_signed_dates`, which the pace review counts
  claim days from;
* the streak memory entry, and the seventh-day bonus anchor when 110 was credited.

It runs only when the run was allowed to claim: `--record-state <file>` plus
`--confirm`. A dry run records nothing at all. The browser still runs afterwards
and remains the referee until step 3 of the migration.

Why it matters: on 2026-12-27 the HTTP step claimed accounts 2 and 4 (+10 each,
1250→1260 and 860→870) and the browser, arriving later, recorded
`ALREADY_CLAIMED_NO_ACTION` and wrote **no ledger entry at all**. Those twenty
points (two accounts, ten each) exist in the wallet and are invisible to the
annual ledger.
The recorder writes the entry the browser cannot, because the browser only ever
records its own clicks.

### 3b. Over the browser — the original way

`claim.py` (≈2,300 lines) drives Chrome with Playwright: watch the page, find the
sign-in button, click it, wait, re-read the API to confirm. It has the guards that
make a wrong click harmless (deadlines, snapshots, adaptive release flags). It is
slow, it hangs, and it is the reason this project exists in its current shape —
but until the HTTP path has a clean run against unsigned accounts, it stays as the
backstop.

## 4. Every endpoint we know about

Discovered, not guessed, by reading the page's own JavaScript
(`PointsCenter.chunk.js`). All of them take the account's cookies.

| endpoint | method | what it is |
|---|---|---|
| `in-go.buy.mi.com/in/loyalty/rewardcenter` | GET | the state read: `userSign.hasSignedToday`, `userSign.signContinuousDay`, `userInfo.score` |
| `in-go.buy.mi.com/in/loyalty/signtoday?from=pc` | **GET** | **the check-in** |
| `in-go.buy.mi.com/in/loyalty/tasklist?from=pc` | GET | the task list the page renders (ids, names, `btnStatus`) |
| `in-go.buy.mi.com/in/loyalty/scorelist` | GET | points history |
| `in-go.buy.mi.com/in/loyalty/getmipoints` | GET | points read |
| `in-go.buy.mi.com/in/loyalty/recommendscoupon` | GET | coupons |
| `in-go.buy.mi.com/in/loyalty/exchangereward` | GET | rewards on offer |
| `in-go.buy.mi.com/in/tokens/center/task` | GET | Mi **Tokens** tasks (`isLoggedIn`, `taskGroups`, `tokens`) |
| `in-go.buy.mi.com/in/tokens/task/complete` | GET | complete a task: params `task_id`, `task_nonce` |
| `in-go.buy.mi.com/in/tokens/reward/list` | GET | token rewards |
| `in-go.buy.mi.com/in/tokens/reward/version/list` | GET | token reward versions |
| `www.mi.com/in/user/points-center` | GET | the HTML page that hosts the widget |

Error numbers seen so far:

| errno | where | meaning |
|---|---|---|
| `0` | everywhere | success |
| `1010745100` | `in-go…/in/tokens/task/check_in` | this path is **not** the check-in (a wrong guess; the path answers 200 and does nothing) |
| `190000` | `in-go…/in/loyalty/signtoday` | already signed today |

## 5. How the endpoint was found (repeat this if Xiaomi moves it)

1. `claim_api.py` fetches `www.mi.com/in/user/points-center`, takes every
   `<script src=…>`, and fetches up to **30** of them once per sweep
   (`MAX_SCRIPTS`).
2. It reports three things about them in `data/api_probe_report.json` under
   `endpoint_hints`:
   - `task_calls` — every `/(tokens|loyalty)/…` path, with the HTTP method that
     follows it in the source, and a scrubbed ±500-character snippet;
   - `site_calls` — every path the page appends to `siteConfig.goSite` (the bundle
     builds its URLs as `"".concat(n.goSite,"/loyalty/…")`), with its method;
   - `post_calls` — up to six call sites that post anything.
3. The **error** told us which path was the write: all seven accounts that had
   already signed answered `/loyalty/signtoday` with `190000`, and the two that had
   not answered `0`. A read that changes state is a write.

Everything is scrubbed on the way into the report: any run of 40+ word characters
becomes `<blob>`, snippets are whitespace-collapsed and cut, and any field whose
name looks like a credential (`token`, `sign`, `secret`, `cookie`, `session`,
`phone`, `email`, `mobile`, `nonce`) has its string value replaced with
`<redacted>`.

## 6. The rule that cannot bend

**Never claim an account whose read says today is signed.** Both paths enforce it,
and a claim only counts when a later read agrees:

- `claim_via_api.py` reads first and returns `SKIPPED_ALREADY_SIGNED` without
  sending anything (`claim_via_api.py` `claim_account`);
- verdict `CLAIMED_VERIFIED` is only given when `hasSignedToday` is true on the
  re-read, with the points delta recorded;
- an `errno 190000` mid-run is taken at its word (`ALREADY_SIGNED_ERRNO`, line 45).

Proven live 2026-12-27 05:54 UTC: nine accounts, nine reads, **zero** claim
requests, nine `SKIPPED_ALREADY_SIGNED` (`data/api_claim_report.json`).

The other two rules are in the CLI itself: `--only` is **required** (so a missing
argument can never sweep all nine), and nothing is sent without `--confirm`.

## 7. What runs when

`.github/workflows/multi-account-manager.yml` — the daily run. **Three** timers plus
two external dispatches:

| trigger | cron (UTC) | IST | job |
|---|---|---|---|
| external dispatch | `37 18` | 00:07 | the claim |
| repository timer | `47 0` | 06:17 | backstop for the 06:17 dispatch (added 2026-12-31) |
| repository timer | `37 20` | 02:07 | first retry; may send the day's report |
| repository timer | `43 22` | 04:13 | second retry |
| external dispatch | `47 0` | 06:17 | daily report (`notify=auto`) |

The claim lands a few minutes after the reward day rolls over at 18:30 UTC
(00:00 IST). **The repository's own timer cannot be trusted to do the claiming:**
on 2026-12-27 it fired three of five slots, one of them 93 minutes late and
another 103 minutes late, and two slots never ran at all. An external trigger
dispatches the three important moments instead, on time to the second. The timers
kept here are a safety net: if the external service stops, the day still gets a
claim and a report. The `47 0` backstop for 06:17 was added on 2026-12-31 after
that cron-job.org job failed three mornings running; it is silent whenever 00:07
already claimed and reported, because the once-per-day mark is saved by whichever
run gets there first.

The daily Telegram report is delivered **once per India day**. Whichever run gets
there first sends and saves `last_daily_summary_ist_date`, and every later run of
that day is silent. In practice the 00:07 dispatch reports; if it is late or
fails, the 02:07 or 04:13 timer picks it up, and the 06:17 dispatch is the last
chance. A failed send never writes the mark, so the other slot tries
again. Any dispatch that passes **no** `notify` input sends nothing at all — that
is what stops a background trigger from mailing an hourly report. A person who
wants the report immediately uses `notify=always`, which ignores the mark.

The report image is drawn by `report_card.py` from the **finished report text**,
so the picture can never disagree with the message: if a number is wrong in the
text it is wrong in the picture too, and nothing is recomputed twice. The card
uses tabular monospaced figures, hairline rules and one colour per meaning. Two
palettes exist, `ivory` (light, the default) and `graphite` (dark), chosen by
`MANAGER_REPORT_CARD_PALETTE`. The layout is `portrait` by default — 1080 x 2340,
9:19.5, the shape of a phone screen, so Telegram fills the screen instead of
letterboxing a wide card; `MANAGER_REPORT_CARD_LAYOUT=landscape` restores the wider
one. The 2x PNG is sent as the lossless document next to the photo preview. If the text is not the six-section report the legacy
renderer draws it instead and the report still arrives — a card failure can
never silence the daily report.

Steps, in order (line numbers in that file):

1. check out, set up Python, install dependencies (line 64);
**Dispatch slots never start a browser.** The two cron-job.org slots arrive as
`mode: claim` dispatches, so the manager runs with `MANAGER_HTTP_ONLY` set: it
reads each account's already-verified answer out of `data/api_claim_report.json`
instead of launching `claim.py`. The ledger credit, streak bookkeeping and the
report still run — only the browser is skipped. A verdict that is not verified
(read failure, unconfirmed claim, missing cookies, stale report) sends that one
account back to the browser, so a bad report can never lose a claim. The GitHub
timers are `schedule` events and keep the full browser run.

2. **Claim over HTTP before the browser starts** (line 75) — `claim_via_api.py`
   for ids `1..9`, `--confirm`, report written to `data/api_claim_report.json`.
   `continue-on-error: true`, and it only runs on a schedule or when a manual
   dispatch asks for `mode: claim`;
3. **Upload the HTTP claim report** (line 99) as an artifact, `if: always()`;
4. **Run all nine accounts in configured order** (line 108) — `multi_account_manager.py`,
   which runs `claim.py` per account in a fresh process;
5. upload manager diagnostics and state; a second job persists the state file.

Manual workflows, both `workflow_dispatch` only, both with **no** schedule:

- `xiaomi-api-probe.yml` — read-only sweep, writes `data/api_probe_report.json`.
  It does not claim and never will (see §9).
- `xiaomi-api-claim.yml` — takes `accounts` (default `2,4`), claims over HTTP,
  writes `data/api_claim_report.json`. This is the tool for proving a change on
  one account.

`multi-account-manager-tests.yml` runs on every push and pull request: it compiles
`claim.py`, `claim_api.py`, `claim_via_api.py`, `multi_account_manager.py`, and
runs the probe, claim, manager and safety suites. A red run there is a real
regression, not flakiness.

## 8. File map

| file | role |
|---|---|
| `claim.py` | the browser claim. Page watching, clicking, guards, Telegram messages |
| `multi_account_manager.py` | runs the nine accounts in order, one subprocess each; pacing, planning, state |
| `claim_api.py` | **read-only** HTTP probe. Never claims; a test fails if a write path appears in it |
| `claim_via_api.py` | the HTTP claim step: read, one request, re-read, verdict |
| `claim_state_recorder.py` | writes what the HTTP claim proved into the manager state: wallet, ledger, streak, signed dates |
| `adaptive_streak_planner.py` | the weekly pace controller: the 8th-day review, the cadence step, the pace report |
| `paced_claim_plan.py` | today's claim decision from the week's plan — **one** function used by both the browser and the HTTP claim |
| `mi_points_ledger.py` | the points book: 5,000 annual cap, 110 max daily fire credit, verified results only |
| `practical_reasoning.py` | the weekly/monthly reasoning summary the bot sends |
| `fixed_rotation.py` | monthly rotation of which accounts are highlighted; `TARGET_POINTS = 5000` |
| `streak_memory.py` | remembers streak state between runs |
| `save_session.py` | turns a browser login into a storage-state secret |
| `scripts/persist_manager_state.sh` | commits a state/report file back to `main` (refresh, rebase, push ×3, never force) |
| `data/multi_account_state.json` | the live state: accounts, calendar, rotation, reminders |
| `data/api_probe_report.json` | last read-only sweep (committed, so it survives the run) |
| `data/api_claim_report.json` | last HTTP claim attempt (committed) |

## 9. Traps that have already bitten

These are not opinions; each one cost a run.

- **A "read" signed two accounts.** `/loyalty/signtoday` looks exactly like a
  status read. It is the write. `claim_api.py:35` records this, and two tests in
  `test_claim_api_spike.py` fail if the probe ever names that path outside a
  comment or sends a request to it. Do not add it back to the probe.
- **Guessing the endpoint wasted a live run.** `/in/tokens/task/check_in` answers
  `200` with `errno 1010745100`; HTTP 200 is not success. Read the page's scripts
  instead of guessing.
- **A 200 with an errno is a refusal.** The claim step treats
  `errno ≠ 0` the same as a 404 and retries the other form once
  (`wants_other_method`), then stops.
- **`purear/Xiaomi-Community-AutoTask` is not evidence.** It is a 2023 fork for a
  different program (`vip.miui.com`).
- **`vogler/free-games-claimer` `mi.ts` is a style hint only.** Its fetches run
  inside `page.evaluate`, so it does not prove plain HTTP works. It does show the
  global host `ams-go.buy.mi.com`; India reads answer on `in-go.buy.mi.com`.
  Full notes, with line numbers and a side-by-side table:
  `docs/reference/xiaomi-mi-ts.md` (the file is AGPL-3.0 and is never copied here;
  `scripts/fetch_reference_mi_ts.sh` fetches it to `/tmp` when you want to read it).
- **A YAML `run: |` block with an indented multi-line `python -c` program fails as
  `IndentationError`.** Keep guard scripts on one line.
- **Action SHAs must be copied exactly from a passing workflow.** `setup-python`
  once broke a run because one hex digit was wrong.
- **`yaml.safe_load` turns `on:` into the boolean `True`.** Access `d[True]` when
  checking triggers.
- **Scheduled workflows are best effort.** GitHub delays and drops them, and turns
  them off after 60 days without activity. A missing run is not always a bug in
  this repo.
- **Do not `git add -A`.** The repository root holds loose owner notes that are
  deliberately untracked.

## 10. Changing it when Xiaomi changes

The symptom will be one of: the claim runs fine but nothing is signed; or the read
stops returning `userSign`; or `signtoday` starts answering a new errno.

1. **Look before touching.** Dispatch `xiaomi-api-probe.yml` (read-only) and read
   `data/api_probe_report.json`: `rewardcenter.status` (is the read still
   trustworthy?), `endpoint_hints.task_calls` / `site_calls` / `post_calls` (what
   does the page call now?), `loyalty_tasklist` (does the Daily check-ins row still
   exist, and what id?).
2. **If the path list is empty or stale**, the page has renamed its bundle.
   `MAX_SCRIPTS` (30) may need raising, and `API_PATH_PATTERN` /
   `TASK_CALL_PATTERN` may need widening to a new prefix.
3. **Change one constant.** `SIGNTODAY_URL` (`claim_via_api.py:34`), and
   `ALREADY_SIGNED_ERRNO` (line 45) if the "already signed" number changes.
   Nothing else should need to move.
4. **Prove it on one account.** Dispatch `xiaomi-api-claim.yml` with
   `accounts=<one id that is unsigned today>`; read the committed
   `data/api_claim_report.json`. `CLAIMED_VERIFIED` with a `points_delta` of 10 is
   the only acceptable result. A verdict of `CLAIM_PATH_REJECTED` means the path
   answered no — go back to step 1, do not guess a new URL.
5. **Update the tests, then the docs.** `test_claim_via_api.py` (16 tests) and
   `test_claim_api_spike.py` (29) describe the contract; `docs/check-in-endpoint.md`
   states it in words. A change that is not in both is not finished.
6. **Only then** consider removing the browser from the daily run.

## 11. Where the evidence is

| what | where |
|---|---|
| reads work over plain HTTP, 9/9 | run `52058940002` → `data/api_probe_report.json` |
| the page's own call list | run `52063775518` → `endpoint_hints` (and §5 above) |
| the write proven: +10 on 2 and 4 | before: `52063775518` at 05:38:49 UTC; after: `52064351415` at 05:44:07 UTC |
| nine accounts, zero double-claims | run `52065270501` → `data/api_claim_report.json` |

Runs live at
`https://github.com/kirtankir31-lang/xiaomi-rewards-cloud-bot/actions/runs/<id>`.
Artifacts expire after 7 days; the `data/*.json` files in this repo do not.

## 12. Still open

- The HTTP claim has not yet met an **unsigned** account as the claim step (the
  discovery run is what signed 2 and 4). The 18:37 UTC run is the first chance.
- The browser is still wired into the daily path. Remove it only after a clean
  HTTP run on all nine. The HTTP step now honours the week's plan, so removing
  the browser no longer loses the 6/7-claim pacing or the planned pause.
- `ANNUAL_BASELINE_UNVERIFIED` — the annual credit baseline is not yet confirmed
  against Xiaomi's own yearly number.
- The probation bookkeeping has filed failed days as successes; the ledger is the
  authority, not the manager's summary.
- The 2026-12-28 credits are missing from the ledger: the recorder read the
  frozen `latestScore` (840 -> 840) while the wallet field `userInfo.score` rose
  to 950, so nine real credits were filed as "no net credit". The proof is in
  the run's claim report (`userInfo.score` 840 -> 950, 1260 -> 1270, ...).
  Fix the field order in `claim_state_recorder.POINT_KEYS`, then repair the day.
- Diagnostics can report a recovered browser as a failure (false positive).
- The cookie jar is rebuilt from the stored secret each run; there is no refresh.
- The schedule in this repo is **three** timers (`47 0`, `37 20`, `43 22` =
  06:17, 02:07 and 04:13 IST). The 00:07 run is an external dispatch with no
  timer behind it, so it is the one slot a workflow edit cannot protect.
- The external trigger is not visible from this repository: it dispatches with
  the owner's token and `mode=claim`. If it stops, the 02:07 and 04:13 timers
  carry the claim.
- A scheduled run reports because the workflow tests `github.event_name ==
  'schedule'`, not because it names a cron string. Pinning `'37 2 * * *'` there
  meant any schedule change silently switched every timer's report off.
