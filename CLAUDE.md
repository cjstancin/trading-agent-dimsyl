# Bull v3 — autonomous intraday paper trader

Ground-up rebuild locked 2026-10-27. v2 is preserved at tag `v2-final`. Decisions canon:
`AIBrain/01_Knowledge/Projects/AI Manager - AgentSims/Bull/2026-10-27 Bull v3 rebuild — intake decisions.md`.
Read `AIBrain/02_LLMKnowledge/lessons/bull.md` before touching anything.

## Rails (never weaken)
- **Paper only.** `config.toml [account] paper = true` and `TradingClient(paper=True)` are hard-wired; `assert_paper` refuses any live base URL. Live money is CJ's explicit decision, never a code change made on his behalf.
- **Every entry is a bracket order** with a stop and target. Alpaca activates both exits only after the parent fills completely. Verify the protected side and quantity. Block entries during reconciliation and close any unprotected residual safely.
- **Alpaca is the only truth.** No ledger of our own. Day state is rebuilt from today's orders every tick, so restarts lose nothing.
- **Flat every day** at `flatten_at` (15:50 ET). Day trading only: no overnight positions.
- Keys live in `/home/cj/bull/.env` (`ALPACA_API_KEY`, `ALPACA_SECRET_KEY`, `NTFY_*`), written by CJ. Never print or commit them.
- Phone pings (ntfy) only for real trouble, deduped. Upkeep for CJ should be zero.

## Layout
| Path | What |
|---|---|
| `bull/strategies.py` | VWAP pullback, opening-range breakout, gap-and-go. Pure, no lookahead (tested). |
| `bull/backtest.py` · `bull/bakeoff.py` | Fee- and slippage-aware replay on SIP 1-min history; writes `runtime/bakeoff.json` |
| `bull/engine.py` | Paper loop, 09:31 watchlist, pinned gap_early, fast pending-order checks |
| `bull/broker.py` | Alpaca SDK (`alpaca-py`): brackets, day state, protection, flatten |
| `bull/site.py` · `web/index.html` | One-page site on 127.0.0.1:4326 → https://bull.dimsylaisolutions.com (Caddy basic auth) |
| `bull/features.py` | RVOL, ATR, gap and entry features shared by live, journal and backtests |
| `bull/journal.py` | `runtime/journal.csv`: paper fills, signal diagnostics and matched trial days after close-out reconciliation |
| `bull/experiment.py` | `python -m bull experiment --days N`: multi-year control-vs-filter replay → `runtime/experiment.json` |
| `config.toml` | Every knob: risk, costs, watchlist, variants, bake-off pass rules, pre-registered `[[shadow]]` filters |
| `deploy/` | systemd units: `bull3-engine`, `bull3-site`, `bull3-bakeoff.timer` (Saturdays) |

## Commands
```
python -m bull check      # verify keys + paper account
python -m bull bakeoff    # rank all variants (default 1000 sessions)
python -m bull engine     # live loop (systemd runs this)
python -m bull site       # the page
python -m unittest discover -s tests
```

## Which strategies trade
`[strategies] enabled = ["gap_early"]` pins the only paper order path. The weekly 1,000-session ranking has no authority to choose orders. See [README.md](README.md) for risk limits, protection checks and prospective comparison rules.

## Learning loop
- The paper control also generates simulated signals. The journal compares it with `gap_small` under equal portfolio limits. Only complete new sessions count toward the 60-trade review. Other filters remain signal diagnostics.
- Change live rules only when a filter beats the control in BOTH the multi-year experiment and the forward shadow record. One change at a time, never because of a single loss.
- `events.jsonl` is pruned to 14 days. The journal is the permanent record (~300 bytes per trade).

## Deploy
PC: commit → push → PR → merge. VPS (over the tailnet, `ssh root@100.100.66.87`):
`sudo -u cj -H bash -lc 'cd /home/cj/bull && git pull --ff-only && .venv/bin/pip install -q -r requirements.txt'` then
`systemctl restart bull3-engine bull3-site`. Logs: `/home/cj/bull/runtime/logs/`, plus `journalctl -u bull3-engine`.
