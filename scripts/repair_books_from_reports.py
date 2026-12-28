"""Re-book days that were recorded as "no net credit" before the wallet fix.

The recorder used to read ``latestScore``, which Xiaomi freezes across a claim.
So every claim it proved was written into the ledger as *"check-in confirmed, no
net credit"* - the points arrived in the wallet, the books never saw them. The
fix (``claim_state_recorder.POINT_KEYS``) stops it happening again; it cannot
rewrite what is already on disk. This script does that, from evidence.

Each repair is driven by a claim report the bot itself produced on the day: the
report carries what the wallet read before the claim and after it, so nothing
here is typed in by hand or inferred. The report's own ``generated_utc`` decides
which India day it belongs to.

For each report it

* applies the report through the same ``apply_report`` the live claim uses, which
  books one dated credit per account (or an honest "no credit" if the wallet
  really did not move);
* removes the stale ``uncredited_checkins`` rows it supersedes for that day.

Safe to run twice: the ledger refuses a day it already holds, and the removal is
a no-op once the rows are gone. Dry run unless ``--write`` is given.

    python scripts/repair_books_from_reports.py \\
        --state data/multi_account_state.json \\
        --report reports/2026-12-28.json --report data/api_claim_report.json \\
        --write
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import claim_state_recorder  # noqa: E402


def report_moment(report: dict[str, Any]) -> datetime:
    """The India moment the report was generated, from its own timestamp."""
    raw = report.get("generated_utc")
    if not isinstance(raw, str):
        raise ValueError("report has no generated_utc; cannot tell which day it proves")
    moment = datetime.fromisoformat(raw)
    if moment.tzinfo is None:
        raise ValueError("report generated_utc has no timezone")
    return moment.astimezone(claim_state_recorder.IST)


def save_like_the_manager(path: Path, state: dict[str, Any]) -> None:
    """Write the state exactly the way multi_account_manager.save_state writes it.

    The manager dumps indent=2, ensure_ascii=False, in insertion order; the HTTP
    recorder dumps indent=1, sort_keys=True. Writing the repair in the recorder's
    style would reorder all 20,000 lines and bury the eighteen entries this script
    actually adds, so the repair matches the manager and the diff stays readable.
    """
    temporary = path.with_name(path.name + ".repair.tmp")
    temporary.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def drop_uncredited_rows(account_state: dict[str, Any], day: str) -> list[dict[str, Any]]:
    """Remove the "no credit" observations the repair supersedes, and return them."""
    ledger = account_state.get("mi_points_ledger")
    if not isinstance(ledger, dict):
        return []
    rows = ledger.get("uncredited_checkins")
    if not isinstance(rows, list):
        return []
    kept: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []
    for row in rows:
        if isinstance(row, dict) and row.get("observed_on") == day:
            removed.append(row)
        else:
            kept.append(row)
    ledger["uncredited_checkins"] = kept
    return removed


def repair(state: dict[str, Any], reports: list[tuple[Path, dict[str, Any]]], *, write: bool) -> int:
    repaired_days: list[str] = []
    for path, report in reports:
        moment = report_moment(report)
        day = moment.date().isoformat()
        summary = claim_state_recorder.apply_report(state, report, moment)
        credited = [a for a in summary["accounts"] if "credited" in a["wrote"]]
        no_credit = [a for a in summary["accounts"] if "no_net_credit_observed" in a["wrote"]]
        removed = 0
        for account_id, account_state in sorted(state.get("accounts", {}).items()):
            if not isinstance(account_state, dict):
                continue
            gone = drop_uncredited_rows(account_state, day)
            removed += len(gone)
            if gone:
                print(
                    f"  {account_state.get('label', account_id):<9} {day}  "
                    f"removed {len(gone)} stale no-credit row(s)"
                )
        print(
            f"{path.name}: {day}  credited {len(credited)}/{len(summary['accounts'])}"
            f"  still-no-credit {len(no_credit)}  rows removed {removed}"
        )
        if day not in repaired_days:
            repaired_days.append(day)

    ticker = sum(
        int(a.get("last_known_points") or 0)
        for a in state.get("accounts", {}).values()
        if isinstance(a, dict)
    )
    print(f"days repaired: {', '.join(repaired_days)}")
    print(f"book ticker after repair: {ticker}")
    return ticker


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", required=True, help="path to multi_account_state.json")
    parser.add_argument(
        "--report",
        action="append",
        required=True,
        help="a claim report this bot produced on the day (repeatable)",
    )
    parser.add_argument(
        "--write",
        action="store_true",
        help="save the repaired state; without it nothing on disk changes",
    )
    args = parser.parse_args(argv)

    state_path = Path(args.state)
    state = json.loads(state_path.read_text(encoding="utf-8"))
    reports: list[tuple[Path, dict[str, Any]]] = []
    for name in args.report:
        path = Path(name)
        reports.append((path, json.loads(path.read_text(encoding="utf-8"))))
    reports.sort(key=lambda item: report_moment(item[1]))

    ticker = repair(state, reports, write=args.write)
    if args.write:
        save_like_the_manager(state_path, state)
        print(f"saved {state_path} (ticker {ticker})")
    else:
        print("dry run: nothing written. Re-run with --write to save.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
