# The other Xiaomi claimer we studied (`mi.ts`)

Notes on the one public project that does something close to what this repo does.
Read this when you want a second opinion on how Xiaomi's points centre behaves — or
when our own endpoint stops answering and you want to see whether someone else has
already found the new one.

## What it is

| | |
|---|---|
| project | `vogler/free-games-claimer` — a bot that claims free games from several stores |
| what was added | pull request **#605**, "Add Xiaomi Mi Points Center daily claimer (mi.ts)" — 377 additions across 3 files |
| opened by | `vogler` |
| merged | 2026-12-20 17:07:56 UTC |
| file | `mi.ts`, 371 lines |
| revision read | commit `62baff8bbacd7150523db77e7f21f86002b6e772` on `dev` ("mi: throw instead of falling back to DOM scraping when task API fails", 2026-12-20 17:04:37 UTC) |
| licence | **AGPL-3.0** |

Because that licence is AGPL-3.0 and this repository has no licence of its own, the
file is **not copied in here**. `scripts/fetch_reference_mi_ts.sh` downloads it to
`/tmp` when you want to read it; nothing it fetches is ever committed.

## What it does, in order

Line numbers are that 371-line file.

1. **Detect the storefront region** (`detectRegion`, line 28): open `https://www.mi.com/`,
   take the first path segment that matches `mi.com/<xx>` from the redirected URL.
   That is how one bot serves every country.
2. **Open the points centre** (`navigateToPointsCenter`, line 43):
   `https://www.mi.com/<region>/points-center`, then wait for `.points-task` to appear.
3. **Log in if needed** (`ensureLoggedIn`, line 82): fills the account form, handles
   the email-verification prompt, waits for the redirect back to `mi.com`.
4. **Read the state as JSON** (`getCheckInStatus`, line 54) — inside the page:

   ```
   fetch(`https://ams-go.buy.mi.com/${region}/tokens/center/task`, { credentials: 'include' })
   ```

   It then reads `data.isLoggedIn`, `data.taskGroups[0].dailyCheckIn.isCheckedIn`,
   `dailyCheckIn.streakDay` / `streakDayInCycle`, `dailyCheckIn.streakCycle.cycleRewards[]`
   and `data.tokens` (the total).
5. **Claim** (`claimDailyPoints`, line 234): read first; if already checked in, stop
   and say so; otherwise click `button.points-task__info-login:not([disabled])`, or
   else `.points-task__day-icon--today`, and **also** fire:

   ```
   fetch(`https://ams-go.buy.mi.com/${region}/tokens/task/check_in`, { credentials: 'include' })
   ```

   Then wait 2.5 s and read the state again.
6. **Record** the result in `mi.json` (claimed / already_claimed / error, streak,
   earned, total) and print a summary.

## What we actually took from it

- **The state is readable as JSON.** Before this, the shape of our own bot was "watch
  the page and click"; this file showed the same status is available as plain data.
- **The country is a path segment**, and each storefront has its own host prefix
  (`ams-go.buy.mi.com/<region>/…` for global, `in-go.buy.mi.com/in/…` for India).
- **Verify by reading again.** Their claim is followed by a second status read, which
  is the same rule our `CLAIMED_VERIFIED` follows.

## What it does not tell us, and why we did not copy its approach

- **Its fetches run inside `page.evaluate`.** They carry the browser's cookies, so the
  file is *not* evidence that plain HTTP works. It is the same trap we nearly fell into.
  Our own probe (`run 52058940002`) is what proved plain HTTP reads work for us.
- **The host is wrong for India.** Calling `/tokens/task/check_in` on our host
  returned HTTP 200 with `errno 1010745100` and claimed nothing (run `52059508860`).
  A 200 is not success.
- **Their status fields are empty for our accounts.** `data.taskGroups[0].dailyCheckIn`
  came back **`null`** for all nine accounts (run `52062743438`), so their whole
  status path is unusable here.
- **Their button selectors belong to the global page.** Ours is the
  `points-center__signin` widget with a different DOM.
- **They click *and* call the API.** The click is the primary action; the fetch is a
  fallback. That is a bot that is not sure which one claims — the position we were in
  before we found `/loyalty/signtoday`.
- **`earned` defaults to 10** when the cycle lookup misses. Treat any number that file
  reports with that in mind.

## Side by side with what we have now

| | `mi.ts` (global) | this repo (India) |
|---|---|---|
| status read | `GET ams-go…/<region>/tokens/center/task` inside the browser | `GET in-go…/in/loyalty/rewardcenter` over plain HTTP |
| the claim | click, then `GET …/tokens/task/check_in` | `GET in-go…/in/loyalty/signtoday?from=pc` |
| "already done" signal | `dailyCheckIn.isCheckedIn` true | `errno 190000`, or `userSign.hasSignedToday` true |
| browser needed? | yes, for cookies and login | **no** — cookies come from the stored secret |
| verification | read again after 2.5 s | read again, verdict `CLAIMED_VERIFIED` |

## How to use it next time ours breaks

1. Fetch the current file: `bash scripts/fetch_reference_mi_ts.sh` → `/tmp/mi.ts`.
2. `grep -n "tokens/\|loyalty/\|buy.mi.com" /tmp/mi.ts` — see which paths they call now.
3. If they have a new path, ask our own probe the same question before trusting it:
   dispatch `xiaomi-api-probe.yml` and read `endpoint_hints` in
   `data/api_probe_report.json` (see `docs/SYSTEM.md` §5).
4. If they have not updated in months, that is information too: Xiaomi probably has
   not moved anything, and the break is on our side (cookies expired, account
   restricted, or a guard in `claim.py` refusing).
5. Never paste their code into this repository. AGPL-3.0 and this repo's missing
   licence make that a legal question, not a style choice.
