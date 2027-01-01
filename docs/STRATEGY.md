# Morning strategy v1

The panel uses 500 eligible stocks ranked by average daily dollar volume over the previous calendar month. The proxy for a stock is the sector ETF with the highest positive daily return correlation when enough overlapping data exists. Membership uses current asset eligibility, so retrospective studies can have survivorship bias.

## Predictions

Use completed SIP minutes at eight quarter-hour marks from 10 AM to 11:45 AM New York time. Market breadth is the fraction of eligible observations with a positive 15-minute move.

- **Failed extension** looks for the first sampled move greater than 2% in magnitude against SPY that day. The trade direction opposes that move. Price must have breached the preceding 15-minute range and then close back through the relevant boundary.
- **Pullback continuation** requires agreement among the stock's 15-minute move, SPY, its sector proxy and its position relative to session VWAP. The last five minutes must move against the trend. Breadth must reach 65% for longs or fall to 35% for shorts. A subsequent close must clear the last decision candle in the trend direction.

Predictions expire at the next grid. Check the first completed confirmation only. Missing bars, an earlier missed confirmation, a broken stop, an already reached target or insufficient room invalidate the plan. No afternoon entry strategy runs.

## Levels, sizing and exits

The stop uses the pullback or failed extension extreme plus clearance for spread, tick size and recent ranges. The first destination is the nearest eligible prior-session extreme, completed pivot, pre-move extreme or session VWAP in the trade direction. The next distinct level beyond clearance can become a second target. The 1.10 reward-to-risk minimum is an admission floor. It does not set the target.

Feasible reversals rank first. Within each family ranking considers existing group exposure, estimated net reward per unit of risk and signal priority. Size is bounded by available equity, buying power, position limits, total risk and transaction costs. Default per-position exposure is at most 20% of equity. A higher rank does not override that ceiling.

A marketable limit IOC may fill partially. Use the actual filled whole shares. If a second destination and the risk and cost budget permit, allocate about 30% to the first target and the rest to the second, using two disjoint OCO groups. Two shares split one and one. A single share exits at the first target. Never increase size to enable the split.

After the first target fully fills, require matching fill activity and remaining coverage. A long can raise its stop below a confirmed and still-defended three-bar low, above estimated costs and entry, below the first target and current bid. Shorts mirror the rule. No qualifying level means the original protection stays. Tightening uses a linked stop replacement. This does not guarantee a profit or a particular fill price.

The study's 30- and 60-minute outcome windows measure direction. They do not force a position to close. Only broker fills and verified cleanup establish an exit.
