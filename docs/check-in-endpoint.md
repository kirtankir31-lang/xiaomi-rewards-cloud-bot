# The daily check-in endpoint, and how it was found

Short version: the Xiaomi India daily check-in is one plain HTTP GET. No browser,
no clicking, no JavaScript.

```
GET https://in-go.buy.mi.com/in/loyalty/signtoday?from=pc
Cookie: <the account's mi.com cookies>
```

* `errno: 0` — the day is now signed (first call of the day).
* `errno: 190000` — that account already signed today, so nothing is awarded twice.

Both are read back from `https://in-go.buy.mi.com/in/loyalty/rewardcenter`, whose
`userSign.hasSignedToday` and `userSign.signContinuousDay` fields the bot already
trusted. Points before and after are read from `userInfo.score`.

## The proof

Two accounts read as unsigned, one request was sent, and both then read as signed
with ten more points each — nothing else touched those accounts in between.

| account | before 05:38:49 UTC | after 05:44:07 UTC |
|---|---|---|
| 2 KIRTAN | `hasSignedToday: false`, streak 1, 1250 | `true`, streak 2, **1260** |
| 4 DEV | `hasSignedToday: false`, streak 7, 860 | `true`, streak 1, **870** |

The "before" row is `data/api_probe_report.json` from run
[52063775518](https://github.com/kirtankir31-lang/xiaomi-rewards-cloud-bot/actions/runs/52063775518);
the "after" row is `data/api_claim_report.json` from run
[52064351415](https://github.com/kirtankir31-lang/xiaomi-rewards-cloud-bot/actions/runs/52064351415).

That run was meant to be a read-only probe. It called this path believing it was a
status read, and it signed two accounts. That mistake is the discovery, and it is
also why the probe no longer names the path at all: the only mention left in
`claim_api.py` is the comment at line 35 explaining why it is absent, and two
tests fail if that ever changes.

## How the path was found

Guessing had already failed once: `GET /in/tokens/task/check_in` answered HTTP 200
with `errno 1010745100` and claimed nothing. So the probe stopped guessing and read
the page's own scripts instead (`claim_api.py`, `discover_sign_in_paths`). The
points-centre bundle `PointsCenter.chunk.js` builds its calls as
`"".concat(siteConfig.goSite, path)`, and the probe now reports every such path
with the HTTP method that follows it. `/loyalty/signtoday` was in that list.

The tell was the error, not the success: all seven accounts that had already
signed answered that path with `errno 190000`, while the two that had not answered
`errno 0`. A read that changes state is a write.

## What the bot does now

* `claim_via_api.py` line 34 holds the path; `send_claim` (line 158) sends it once,
  and only for an account whose read says today is unsigned.
* It never claims an account that already reads as signed, and it never sends a
  second request in a day — an `errno 190000` is taken at its word
  (`ALREADY_SIGNED_ERRNO`, line 45).
* If the call is ever refused, it falls back once to
  `/in/tokens/task/complete?task_id=<Daily check-ins id>` — the id taken from the
  page's own `/loyalty/tasklist`. At most two requests per account.
* Every run writes `data/api_claim_report.json`, and a claim only counts as
  `CLAIMED_VERIFIED` when the reward page reads signed afterwards.
* The daily workflow now runs this over HTTP before the browser starts
  (`.github/workflows/multi-account-manager.yml` line 75), with `continue-on-error`
  and the browser step left exactly as it was. It is a faster first attempt, not a
  replacement yet.
* It honours the same per-account pause switch as the browser run
  (`ENABLE_DAILY_CLAIM_ACCOUNTn`, `claim_via_api.py` line 230), so a paused account
  is never claimed by either path.

## What still has to be shown

The claim step has not yet run against an account that is unsigned: by the time it
was wired in, all nine had already signed for the day. The seven scheduled runs
after the 18:30 UTC rollover are the proof, and the first of them is the one to
read.
