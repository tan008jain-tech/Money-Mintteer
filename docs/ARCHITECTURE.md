# Morning paper session

1. The module launcher validates paper credentials, the paper endpoint and SIP policy. Both read-only operations and the session use the same local session lock.
2. The session uses the Alpaca clock, account, current inventory, working orders and append-only journal. It checks account risk and existing protection before slow discovery. The journal recognizes older order identifiers solely to reconcile history.
3. The observation loader obtains the exchange calendar, current eligible assets, the prior month's frozen SIP panel and the preceding trading session's levels. The monthly cache contains market data only. A missing benchmark is reported separately from a grid without predictions.
4. The morning scanner records each decision and earlier extreme, rechecks fresh confirmations, ranks executable plans and refreshes risk capacity from the broker after submissions. It will reconstruct missed grids without issuing late entries. A restart can miss a pending setup by design.
5. The portfolio manager journals the entry before transmitting it. Only a terminal immediate-or-cancel fill with verified terms proceeds to exit allocation. Each exit group has a distinct ID and a take-profit parent with a linked stop. A partial fill with uneconomic sizing can require an immediate unwind.
6. Each supervision cycle reconciles order states, fill activities, signed inventory and group coverage. A completed first profit can qualify the remaining group for a linked stop price replacement. A saved pending change is recovered by reading the nested group and its replacement chain. An uncertain response never authorizes a second request against the same stop.
7. The session monitors existing positions after the entry window. End-of-day and emergency cleanup use broker inventory and working orders, followed by a final verification. A missing snapshot or unresolved journal requires operator review.

The historical study uses separate outputs. Neither a hypothetical exit nor a touched price updates broker inventory. The old strategy cannot be selected from configuration.
