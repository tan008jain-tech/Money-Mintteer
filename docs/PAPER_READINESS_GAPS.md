# First paper session verification

The automated suite uses test brokers. Execution, coverage and profitability require separate evidence. No real-money launcher is enabled.

## Before entry

- Start flat with no working orders in a dedicated paper account. Keep the local history and use the same log directory. Run a single session.
- Confirm the morning version banner, broker clock, SIP availability, panel size and reference levels. Check the grid coverage and the difference between no prediction, missing data, an expired prediction and a rejected order.
- Match one grid prediction to its confirmation, actual quote, chosen stop and destination. Compare the last entry revision with the broker request, including the order side, limit, quantity and buying power. For an opening short, check the 103% ask rule. A zero-order day leaves execution unverified.

## At the broker

- Verify the terminal IOC fill, any canceled balance and the exact average price. Confirm each linked stop and target closes only its allocation. The two submissions are sequential and there is an interval of incomplete coverage. Inspect journal timestamps and the recorded protection check duration.
- If an uneconomic fill needs an immediate close, match its client ID, fills and remaining signed quantity. A cancellation request alone cannot justify another close. Check unrelated positions remain intact after successful cleanup. Verify that restart reconciles exit fills once.
- For a split, confirm distinct group IDs, disjoint quantities totaling the actual fill, and cancellation of the correct sibling. A first-target touch or incomplete fill cannot advance the runner.
- Check that a qualifying pivot after the first profit leads to a verified replacement chain on the remaining stop. Check rejected requests leave the original protection intact. If the broker reports unexpected quantities or protection, review the halt and verify positions and orders directly. Never blindly send another close.
- For a short, check tradability and borrow, buy-to-cover direction and mirrored stop constraints. Record unsupported or unobserved cases as pending.

## After the close

Verify zero broker positions, zero open orders, a completed session summary and matching fill activities. Review the dated decision log, lifecycle journal and daily market log together. Keep estimated costs distinct from actual broker fees. Do not clear an unresolved journal to bypass a restart failure. An optional observation report is hypothetical and cannot substitute for execution evidence.
