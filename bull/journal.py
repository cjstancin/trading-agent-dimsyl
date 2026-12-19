"""The trade journal: one small CSV row per trade, real or shadow, written once at the close.

Each row records what the setup looked like at entry (gap, relative volume, ATR, stop width,
minute, SPY), how far price went against and for the trade (MAE/MFE in R), and for losers a
plain label of why. Around 300 bytes a row, so years of trading stay well under a few MB.
"""
from __future__ import annotations

import csv
import hashlib
import json
import logging
from collections import defaultdict
from datetime import date, datetime

from .backtest import run_portfolio, simulate_exit
from .config import ET, hhmm, runtime_dir
from .models import Bar, Signal
from .risk import sell_fees, size_position

log = logging.getLogger("bull.journal")

FIELDS = ["date", "kind", "variant", "symbol", "side", "t_entry", "entry", "stop", "target", "qty",
          "t_exit", "exit", "reason", "pnl", "r", "gap_pct", "rvol", "atr_pct", "stop_pct", "minute",
          "spy_chg", "mae_r", "mfe_r", "loss_type", "trial_json", "features_source"]
FEATURES = ["gap_pct", "rvol", "atr_pct", "stop_pct", "minute", "spy_chg"]


def path():
    return runtime_dir() / "journal.csv"


def excursions(bars: list[Bar], t_entry: datetime, t_exit: datetime | None, entry: float, stop: float,
               side: str) -> tuple[float | None, float | None]:
    """Worst and best move while the trade was open, in R (risk per share). MAE <= 0 <= MFE."""
    risk = abs(entry - stop)
    held = [b for b in bars if t_entry <= b.t and (t_exit is None or b.t <= t_exit)]
    if not risk or not held:
        return None, None
    if side == "long":
        mae, mfe = (min(b.l for b in held) - entry) / risk, (max(b.h for b in held) - entry) / risk
    else:
        mae, mfe = (entry - max(b.h for b in held)) / risk, (entry - min(b.l for b in held)) / risk
    return round(min(mae, 0.0), 2), round(max(mfe, 0.0), 2)


def loss_type(row: dict, spy_day_chg: float | None) -> str:
    """Why a losing trade lost, in four buckets. Winners get an empty label."""
    if row["pnl"] is None or row["pnl"] > 0:
        return ""
    risk = abs(row["entry"] - row["stop"])
    if row["reason"] == "stop" and risk and row["exit"] is not None:
        slip = (row["stop"] - row["exit"]) if row["side"] == "long" else (row["exit"] - row["stop"])
        if slip > 0.25 * risk:
            return "bad fill"
    if row["mfe_r"] is not None and row["mfe_r"] >= 1.0:
        return "gave back"
    if spy_day_chg is not None and spy_day_chg <= -1.0:
        return "market down"
    return "setup failed"


def _row(day: date, kind: str, variant: str, symbol: str, side: str, t_entry, entry, stop, target, qty,
         t_exit, exit_px, reason, pnl, features: dict, bars: list[Bar], spy_day_chg) -> dict:
    risk = abs(entry - stop) * qty if qty else 0
    te = t_entry if isinstance(t_entry, datetime) else datetime.fromisoformat(t_entry)
    tx = None if t_exit is None else (t_exit if isinstance(t_exit, datetime) else datetime.fromisoformat(t_exit))
    mae, mfe = excursions(bars, te, tx, entry, stop, side)
    row = {
        "date": day.isoformat(), "kind": kind, "variant": variant, "symbol": symbol, "side": side,
        "t_entry": te.strftime("%H:%M"), "entry": round(entry, 4), "stop": round(stop, 4),
        "target": round(target, 4) if target is not None else None, "qty": qty,
        "t_exit": tx.strftime("%H:%M") if tx else None,
        "exit": round(exit_px, 4) if exit_px is not None else None, "reason": reason,
        "pnl": round(pnl, 2) if pnl is not None else None,
        "r": round(pnl / risk, 3) if pnl is not None and risk else None,
        **{f: features.get(f) for f in FEATURES}, "mae_r": mae, "mfe_r": mfe,
    }
    row["loss_type"] = loss_type(row, spy_day_chg)
    return row


def _read_rows() -> list[dict]:
    try:
        with open(path(), newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f))
    except FileNotFoundError:
        return []


def journaled_days() -> set[str]:
    return {r["date"] for r in _read_rows()}


def _write_rows(rows: list[dict]) -> None:
    tmp = path().with_suffix(".csv.tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)
    tmp.replace(path())


def _real_rows(day: date, trips: list[dict], entry_events: list[dict], bars: dict[str, list[Bar]],
               spy_day_chg: float | None, shadow_features: dict | None = None) -> list[dict]:
    if any(t["exit"] is None for t in trips):
        raise ValueError(f"{day}: broker still has unpaired entry fills")
    feats = {(e.get("variant"), e.get("symbol")): e.get("features") or {} for e in entry_events}
    rows = []
    for t in trips:
        key = (t["variant"], t["symbol"])
        features = feats.get(key) or {}
        source = "entry event" if features else ""
        if not features and key in (shadow_features or {}):
            features = shadow_features[key]
            source = "matching shadow signal"
        row = _row(day, "real", t["variant"], t["symbol"], t["side"], t["t_entry"], t["entry"],
                   t["stop"] or t["entry"], t["target"], t["qty"], t["t_exit"], t["exit"],
                   t["reason"], t["pnl"], features, bars.get(t["symbol"], []), spy_day_chg)
        rows.append({**row, "features_source": source})
    return rows


TRIAL_BOOKS = ("gap_early", "gap_small")


def trial_id(cfg: dict) -> str:
    """Keep future changes to costs, selection or sizing out of this cohort."""
    policy = [cfg[k] for k in ("risk", "costs", "watchlist", "trial", "strategies")]
    policy.append(next(v for v in cfg["shadow"] if v["name"] == "gap_early"))
    return hashlib.sha256(json.dumps(policy, sort_keys=True).encode()).hexdigest()[:16]


def _trial_day(day, signals, equity, cfg, complete, cohort):
    """Start both books with the same daily capital and use observed signal order for ties."""
    result = {"equity": equity, "complete": complete}
    portfolio = {**cfg, "account": {**cfg["account"], "start_equity": equity}}
    for name in TRIAL_BOOKS:
        book = {}
        for label, bps in (("net", cfg["costs"]["slippage_bps"]), ("stress_net", cfg["trial"]["stress_bps"])):
            candidates = []
            for sig, rows, k in signals:
                if sig.variant != name:
                    continue
                ex = simulate_exit(rows, k, sig, bps, cfg["risk"]["flatten_at"])
                if ex:
                    if ex.reason == "close" and ex.t_exit.time() < hhmm(cfg["risk"]["flatten_at"]):
                        result["complete"] = False
                    candidates.append((sig, ex))
            trades = run_portfolio({day: candidates}, portfolio)
            book[label] = round(sum(t.pnl for t in trades), 2)
            if label == "net":
                book["fills"] = [[t.symbol, t.qty, t.pnl] for t in trades]
        result[name] = book
    return {"date": day.isoformat(), "kind": "trial_day", "variant": cohort,
            "trial_json": json.dumps(result, separators=(",", ":"))}


def trial_summary(cfg: dict) -> dict:
    rows = _read_rows()
    cohort = trial_id(cfg)
    observations = {r["date"]: json.loads(r["trial_json"]) for r in rows
                    if r["kind"] == "trial_day" and r["variant"] == cohort}
    dates = sorted(d for d, record in observations.items() if record["complete"])
    paper = sum(r["kind"] == "real" and r["variant"] == "gap_early" and r["date"] in dates
                and bool(r.get("t_exit")) for r in rows)
    books = []
    for name in TRIAL_BOOKS:
        days = [observations[d][name] for d in dates]
        peak = equity = observations[dates[0]]["equity"] if dates else 0
        drawdown = 0
        for rec in days:
            equity += rec["net"]
            peak = max(peak, equity)
            drawdown = max(drawdown, (peak - equity) / peak * 100)
        books.append({"name": name, "trades": sum(len(d["fills"]) for d in days),
                      "net": round(sum(d["net"] for d in days), 2),
                      "stress_net": round(sum(d["stress_net"] for d in days), 2),
                      "drawdown_pct": round(drawdown, 2)})
    return {"days": len(dates), "start": dates[0] if dates else None, "excluded": len(observations)-len(dates),
            "paper_trades": paper, "review_trades": cfg["trial"]["review_trades"], "books": books,
            "stress_bps": cfg["trial"]["stress_bps"], "slippage_bps": cfg["costs"]["slippage_bps"],
            "max_gap": cfg["trial"]["max_gap_exclusive"]}


def close_day(day: date, trips: list[dict], entry_events: list[dict], shadows: list[dict],
              bars: dict[str, list[Bar]], spy_day_chg: float | None, equity: float, cfg: dict,
              *, trial: bool | None = None, cohort: str | None = None) -> int:
    """Commit a whole session once all of its broker round trips are closed."""
    existing = _read_rows()
    if any(r["date"] == day.isoformat() for r in existing):
        return 0
    rows = _real_rows(day, trips, entry_events, bars, spy_day_chg)
    signals = []
    complete = bool(trial) and equity > 0
    for s in shadows:
        sym_bars = bars.get(s["symbol"], [])
        t_sig = datetime.fromisoformat(s["t"])
        k = next((i for i, b in enumerate(sym_bars) if b.t == t_sig), None)
        if k is None:
            if s["variant"] in TRIAL_BOOKS:
                complete = False
            continue
        sig = Signal(s["variant"], s["symbol"], s["side"], t_sig, s["ref"], s["stop"], s["target"], s["why"])
        if sig.variant in TRIAL_BOOKS:
            signals.append((sig, sym_bars, k))
            if k + 1 >= len(sym_bars):
                complete = False
        if sig.variant == "gap_small":
            continue  # only report this challenger as a budgeted portfolio
        ex = simulate_exit(sym_bars, k, sig, cfg["costs"]["slippage_bps"], cfg["risk"]["flatten_at"])
        if ex is None:
            continue
        qty = size_position(equity, equity, sig.ref, sig.stop, cfg["risk"])
        if qty < 1:
            continue
        sgn = 1 if sig.side == "long" else -1
        pnl = sgn * (ex.exit - ex.entry) * qty - sell_fees(ex.exit if sgn > 0 else ex.entry, qty, cfg["costs"])
        rows.append(_row(day, "shadow", s["variant"], s["symbol"], s["side"], ex.t_entry, ex.entry, sig.stop,
                         sig.target, qty, ex.t_exit, ex.exit, ex.reason, pnl, s.get("features") or {},
                         sym_bars, spy_day_chg))
    if trial is not None:
        rows.append(_trial_day(day, signals, equity, cfg, complete, cohort or trial_id(cfg)))
    if not rows:  # still mark the day so we don't redo it; a row with only a date is cheap
        rows.append({"date": day.isoformat(), "kind": "none"})
    _write_rows(existing + rows)
    return sum(1 for r in rows if r.get("kind") in ("real", "shadow"))


def reconcile_day(day: date, trips: list[dict], entry_events: list[dict],
                  bars: dict[str, list[Bar]], spy_day_chg: float | None) -> list[dict]:
    """Fill holes in a legacy session from the broker, preserving existing real and shadow rows.

    Run with the engine stopped so the journal has a single writer.
    """
    existing = _read_rows()
    day_rows = [r for r in existing if r["date"] == day.isoformat()]
    shadow_features = {(r["variant"], r["symbol"]): {key: r[key] for key in FEATURES}
                       for r in day_rows if r["kind"] == "shadow"}
    def key(row):
        return row["variant"], row["symbol"], row["side"], row["t_entry"]

    known = {key(r) for r in day_rows if r["kind"] == "real"}
    missing = [r for r in _real_rows(day, trips, entry_events, bars, spy_day_chg, shadow_features)
               if key(r) not in known]
    if missing:
        existing = [r for r in existing if not (r["date"] == day.isoformat() and r["kind"] == "none")]
        _write_rows(sorted(existing + missing, key=lambda r: (r["date"], r.get("t_entry") or "")))
    return missing


def _bucket(v, edges):
    if v in (None, ""):
        return "n/a"
    v = float(v)
    for lo, hi, label in edges:
        if lo <= v < hi:
            return label
    return "n/a"


MINUTE = [(0, 10, "9:30–9:40"), (10, 20, "9:40–9:50"), (20, 60, "9:50–10:30"), (60, 999, "later")]
GAP = [(-99, 5, "<5%"), (5, 8, "5–8%"), (8, 999, "8%+")]
RVOL = [(0, 1, "<1x"), (1, 2, "1–2x"), (2, 999, "2x+")]


def summary() -> dict:
    """Small aggregates for the site: shadow scoreboard, loss reasons and what wins/loses."""
    try:
        with open(path(), newline="", encoding="utf-8") as f:
            rows = [r for r in csv.DictReader(f) if r.get("kind") in ("real", "shadow") and r.get("r") not in ("", None)]
    except OSError:
        rows = []
    for r in rows:
        r["r"] = float(r["r"])
        r["pnl"] = float(r["pnl"])

    def agg(rs, *, paper=False):
        n = len(rs)
        amount = "gross" if paper else "net"
        return {"n": n, "win_rate": round(sum(x["pnl"] > 0 for x in rs) / n * 100, 1) if n else None,
                "avg_r": round(sum(x["r"] for x in rs) / n, 3) if n else None,
                "total_r": round(sum(x["r"] for x in rs), 2), amount: round(sum(x["pnl"] for x in rs), 2)}

    by_var = defaultdict(list)
    for r in rows:
        if r["kind"] == "shadow":
            by_var[r["variant"]].append(r)
    real = [r for r in rows if r["kind"] == "real"]
    basis = real if len(real) >= 10 else [r for r in rows if r["kind"] == "shadow" and r["variant"] == "gap_control"]
    buckets = {}
    for name, key, edges in (("entry time", "minute", MINUTE), ("gap", "gap_pct", GAP), ("rel. volume", "rvol", RVOL)):
        g = defaultdict(list)
        for r in basis:
            g[_bucket(r.get(key), edges)].append(r)
        buckets[name] = {label: agg(g[label], paper=basis is real) for _, _, label in edges if g[label]}
    losses = defaultdict(int)
    for r in real:
        if r.get("loss_type"):
            losses[r["loss_type"]] += 1
    days = journaled_days()
    return {
        "days": len(days),
        "real": agg(real, paper=True),
        "shadow": {v: agg(rs) for v, rs in sorted(by_var.items())},
        "loss_types": dict(losses),
        "buckets": buckets,
        "buckets_from": "real trades" if basis is real else "control shadow trades",
        "recent": [{k: r.get(k) for k in ("date", "kind", "variant", "symbol", "t_entry", "reason", "r", "mae_r",
                                         "mfe_r", "gap_pct", "rvol", "minute", "loss_type")}
                   for r in rows if r["kind"] == "real"][-25:],
    }


def _pending_path(day: date):
    return runtime_dir() / "journal-pending" / f"{day.isoformat()}.json"


def pending_days() -> list[date]:
    return [date.fromisoformat(p.stem) for p in sorted((runtime_dir() / "journal-pending").glob("????-??-??.json"))]


def pending_day(day: date) -> dict:
    try:
        return json.loads(_pending_path(day).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def finish_day(day: date) -> None:
    _pending_path(day).unlink(missing_ok=True)


def save_shadows(day: date, shadows: list[dict], context: dict | None = None) -> None:
    p = _pending_path(day)
    p.parent.mkdir(exist_ok=True)
    tmp = p.with_suffix(".tmp")
    session = pending_day(day) if context is None else context
    tmp.write_text(json.dumps({**session, "signals": shadows}), encoding="utf-8")
    tmp.replace(p)


def load_shadows(day: date) -> list[dict]:
    pending = pending_day(day)
    if pending:
        return pending["signals"]
    try:
        blob = json.loads((runtime_dir() / "shadow-today.json").read_text(encoding="utf-8"))
        return blob["signals"] if blob.get("day") == day.isoformat() else []
    except (OSError, ValueError, KeyError):
        return []


def prune_events(keep_days: int = 14) -> None:
    """events.jsonl is a running activity feed; the journal is the record. Keep it short."""
    p = runtime_dir() / "events.jsonl"
    if not p.exists():
        return
    cutoff = datetime.now(ET).date().toordinal() - keep_days
    keep = []
    with open(p, encoding="utf-8") as f:
        for line in f:
            try:
                if date.fromisoformat(json.loads(line)["t"][:10]).toordinal() >= cutoff:
                    keep.append(line)
            except (ValueError, KeyError):
                continue
    tmp = p.with_suffix(".tmp")
    tmp.write_text("".join(keep), encoding="utf-8")
    tmp.replace(p)
