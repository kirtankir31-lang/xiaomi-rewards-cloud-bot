# Human-Style Practical Reasoning Model

Every planning and execution cycle follows the ten-stage operational pipeline implemented in [practical_reasoning.py](../practical_reasoning.py) and coordinated by [multi_account_manager.py](../multi_account_manager.py):

```
OBSERVE -> UNDERSTAND -> VALIDATE -> CALCULATE -> COMPARE -> DECIDE -> CHECK_SAFETY -> ACT -> VERIFY -> REPLAN
```

## Decision Rules & Guarantees

1. **Observe & Validate Facts**: Separate verified observations (healthy session, fresh live balance, `hasSignedToday` API status, reconciled lots, annual headroom) from missing or unverified fields before computing plans.
2. **Calculate Consequences Before Acting**: For every account, evaluate verified wallet balance, remaining net gap, measured 35-day rate, active discrete weekly tier (`10/20/30/40/50/60/170`), Day-6/Day-7 streak commitments, expiry inside days 1–14, wallet headroom below 5,000, calendar/year boundaries, and whether a monthly window is achievable.
3. **Impossible Deadlines**: When verified discrete capacity cannot close the gap inside a window (`window_feasible=False`), `adaptive_streak_planner.calculate_best_achievable_alternative()` reports the exact shortfall honestly and calculates the maximum earnable points by `window_end`, earliest achievable date, and first viable monthly window.
4. **Compare Practical Alternatives Across All Nine Accounts**:
   - At the **weekly level**, `adaptive_streak_planner.compare_weekly_pacing_alternatives()` compares preferred Day-7 aim, Day-14 window recovery, and best post-window achievable fallback.
   - At the **fleet level**, `practical_reasoning.choose_best_monthly_fleet_plan()` solves an exact 9-account bitmask dynamic program over all 12 monthly slots (`(-filled, -contiguous, expiry_loss, verified_and_earliest_dates, account_id)`), evaluating every valid candidate combination without beam truncation or fixed rankings and explaining why the winning schedule beats alternatives.
5. **Apply Common-Sense & Pre-Action 9-Point Safety Checklist**:
   - Positive balance movements (`+10` likely manual claim hint, or `+37` / promo increase) verify live Xiaomi claim status and weekly pacing rather than bypassing schedule controls or blindly failing.
   - Unexpected negative decreases, missing baselines/live balances, unverified states, unscheduled wait days, and Day-5 slow holds fail closed.
   - `evaluate_pre_action_safety()` verifies all 9 mandatory preconditions (session/authorization, live claim status policy, weekly tier permit, streak/7th-day guard, monthly/annual checks, reliable wallet state, anti-duplicate guard, plus child selector and pre-click wallet stability checks) before any claim click is permitted.
6. **Verify Outcome, Record Audit Trail & Replan**: Post-action checks verify Xiaomi's actual API/DOM outcome and wallet change, record only supported events, trigger replanning when required, and write `artifacts/manager/reasoning_audit.json`, `artifacts/manager/reasoning_report.md`, and concise summary highlights (`PLAN & ALTERNATIVES`).
