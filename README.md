# Bull v3

Bull watches 30 liquid stocks and opening movers on an Alpaca **paper** account. Only the long `gap_early` control can submit a bracket. Saturday rankings are research only. Bull starts flattening at 15:50 ET or ten minutes before an early close.

## Paper controls

The engine waits for broker confirmation and checks the side and number of protected shares before another entry. A partial entry with inactive exits triggers cancellation and reconciliation of the remaining position. A fully filled bracket may have a working target and a broker-held stop. See [Alpaca's explanation](https://forum.alpaca.markets/t/3697/2).

Planned exposure is capped at 1× equity. Sizing reserves 10 basis points per side, at most 1% of equity per trade and 2% across realized losses and open stop risk. Actual prices can move beyond those assumptions. A 2% daily equity loss stops entries for the rest of the session. The session halt and any unresolved submission survive restarts in `runtime/entry-guard.json`. A timeout keeps the reservation until broker confirmation or the next trading day.

## Opening gap trial

The dashboard compares two simulations with the same daily starting equity, watchlist order, portfolio limits, fee schedule and exit rules. The control accepts gaps of at least 3%. The `gap_small` challenger requires a gap below 5% as well. It never submits orders. Each day records net results at 5 and 10 basis points of modeled slippage and preserves a summary in the journal. The legacy filter table counts signals before portfolio limits.

Only prospective sessions with all five opening scans count. Complete zero-signal sessions count too. A settings change starts a separate comparison. At 60 completed paper control trades on matched days the dashboard flags a review. It never promotes a strategy. Paper fills, including partial fills, will differ from simulated minute bars.

Run the offline suites with `python -B -m unittest discover -s tests` and `node --test tests/dashboard.test.mjs` (Node 22+).

See [CLAUDE.md](CLAUDE.md) for rails, layout and deploy.
