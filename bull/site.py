"""The one-page site: a tiny read-only HTTP server. Numbers come straight from Alpaca.

State is polled (cached CACHE_S seconds, shared by every viewer); prices also stream live over
/api/live (server-sent events, see live.py) so the tape, scanner, positions and chart move tick by tick.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from collections import deque
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from alpaca.trading.requests import GetCalendarRequest, GetPortfolioHistoryRequest

from . import broker, data, journal
from .live import LiveFeed
from .fed import FedWatcher
from .news import NewsWatcher
from .config import ET, ROOT, runtime_dir, shadow_variants, universe, variants
from .trades import round_trips, summarize

log = logging.getLogger("bull.site")
CACHE_S = 4
BAR_CACHE_S = 8


class State:
    def __init__(self, cfg: dict, feed: LiveFeed | None = None):
        self.cfg = cfg
        self.feed = feed
        self.tc = broker.client()
        self.dc = data.client()
        self.news: NewsWatcher | None = None
        self.fed: FedWatcher | None = None
        self.lock = threading.Lock()
        self.cached: tuple[float, dict] | None = None
        self.spy: tuple[float, list] | None = None
        self.history: tuple[date, float, list, dict, list] | None = None
        self.bar_cache: dict[tuple[str, int], tuple[float, dict]] = {}

    def get(self) -> dict:
        with self.lock:
            if self.cached and time.time() - self.cached[0] < CACHE_S:
                return self.cached[1]
            payload = self.build()
            self.cached = (time.time(), payload)
            return payload

    def _read_json(self, name: str):
        try:
            return json.loads((runtime_dir() / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def _events(self, n: int = 40) -> list[dict]:
        try:
            with open(runtime_dir() / "events.jsonl", encoding="utf-8") as f:
                return [json.loads(line) for line in deque(f, maxlen=n)][::-1]
        except (OSError, ValueError):
            return []

    def _spy_daily(self, start: date) -> list:
        if not self.spy or time.time() - self.spy[0] > 1800:
            bars = data.daily_bars(self.dc, ["SPY"], start - timedelta(days=7),
                                   datetime.now(ET).date() + timedelta(days=1))
            self.spy = (time.time(), bars.get("SPY", []))
        return self.spy[1]

    def _history(self, start: date, now: datetime):
        """Refresh closed sessions together. Only today's orders need frequent polling."""
        today = now.date()
        if not self.history or self.history[0] != today or time.time() - self.history[1] > 300:
            calendar = self.tc.get_calendar(GetCalendarRequest(start=start, end=today))
            # A start without an end silently truncates Alpaca's response to one month.
            hist = self.tc.get_portfolio_history(GetPortfolioHistoryRequest(
                start=datetime.combine(start, datetime.min.time(), ET), end=now, timeframe="1D"))
            marks = {datetime.fromtimestamp(ts, ET).date(): float(e)
                     for ts, e in zip(hist.timestamp or [], hist.equity or []) if e is not None}
            prior = broker.orders_between(self.tc, start, today - timedelta(days=1)) if start < today else []
            self.history = today, time.time(), calendar, marks, prior
        _, _, calendar, marks, prior = self.history
        sessions = sorted(c.date for c in calendar if c.date < today or
                          (c.date == today and c.open.time() <= now.time()))
        return sessions, dict(marks), prior + broker.todays_orders(self.tc, today)

    def bars(self, symbol: str, minutes: int = 5) -> dict:
        key = (symbol.upper(), minutes)
        hit = self.bar_cache.get(key)
        if hit and time.time() - hit[0] < BAR_CACHE_S:
            return hit[1]
        payload = data.session_bars(self.dc, key[0], minutes)
        self.bar_cache[key] = (time.time(), payload)
        return payload

    def build(self) -> dict:
        acct_cfg = self.cfg["account"]
        start = date.fromisoformat(acct_cfg["start_date"])
        account = self.tc.get_account()
        positions = self.tc.get_all_positions()
        equity = float(account.equity)
        last_equity = float(account.last_equity or equity)

        now = datetime.now(ET)
        today = now.date()
        sessions, marks, orders = self._history(start, now)
        active_today = today in sessions
        if active_today:
            marks[today] = equity
        else:
            last_equity = equity
        base_eq = float(acct_cfg["start_equity"])
        spy = self._spy_daily(start)
        spy_before = [b for b in spy if b.t.date() < start]
        spy_base = spy_before[-1].c if spy_before else None
        spy_by_day = {b.t.date(): b.c for b in spy}
        curve, missing = [], []
        previous = base_eq
        for d in sessions:
            mark = marks.get(d)
            if mark is None:
                missing.append(d.isoformat())
            else:
                price = spy_by_day.get(d)
                curve.append({"d": d.isoformat(), "equity": mark,
                              "net": round(mark - previous, 2) if previous is not None else None,
                              "pct": (mark / previous - 1) * 100 if previous else None,
                              "bull_pct": round((mark / base_eq - 1) * 100, 2),
                              "spy_pct": round((price / spy_base - 1) * 100, 2) if price and spy_base else None})
            previous = mark

        today_curve = []
        if active_today:
            intraday = self.tc.get_portfolio_history(GetPortfolioHistoryRequest(
                period="1D", timeframe="5Min", intraday_reporting="market_hours"))
            today_curve = [{"t": datetime.fromtimestamp(ts, ET).strftime("%H:%M"), "equity": e}
                           for ts, e in zip(intraday.timestamp or [], intraday.equity or [])
                           if e and datetime.fromtimestamp(ts, ET).date() == today]

        vmap = {v["name"]: v["strategy"] for v in variants(self.cfg) + shadow_variants(self.cfg)}
        trips = round_trips(orders, vmap)
        today_trips = [t for t in trips if t["t_entry"].startswith(today.isoformat())]

        status = self._read_json("status.json") or {}
        stale = True
        if status.get("updated"):
            age = (datetime.now(ET) - datetime.fromisoformat(status["updated"])).total_seconds()
            stale = age > 600
        bake = self._read_json("bakeoff.json")
        bake_view = None
        if bake:
            bake_view = {
                "period": bake["period"], "days": bake["days"], "spy_return_pct": bake["spy_return_pct"],
                "generated_at": bake["generated_at"], "passed": bake["passed"],
                "rules": bake.get("rules"),
                "results": [{"name": n, **{k: bake["results"][n].get(k) for k in (
                    "strategy", "trades", "win_rate", "net_pnl", "return_pct", "profit_factor",
                    "max_drawdown_pct", "passed", "t_stat", "positive_years", "counted_years")}}
                            for n in bake["ranking"]],
            }

        tape = ["SPY", "QQQ", "IWM", "DIA"]
        watch = set(status.get("watchlist") or [])
        held = {p.symbol for p in positions}
        if self.feed:
            self.feed.set_priority(tape + sorted(held), status.get("watchlist") or [])
        try:  # one request covers the tape and the whole universe scanner
            quotes = data.snapshots(self.dc, sorted(set(tape) | set(universe()) | watch | held))
        except Exception as exc:  # quotes are decoration; never fail the page over them
            log.warning("snapshots failed: %s", exc)
            quotes = {}
        scanner = [{"symbol": s, **q, "watch": s in watch, "held": s in held}
                   for s, q in quotes.items() if s not in tape or s in universe()]

        exp = self._read_json("experiment.json")
        exp_view = None
        if exp:
            exp_view = {"period": exp["period"], "days": exp["days"], "spy_return_pct": exp["spy_return_pct"],
                        "results": {n: {k: m.get(k) for k in ("trades", "win_rate", "net_pnl", "return_pct",
                                                               "profit_factor", "mean_r", "se_r", "max_drawdown_pct",
                                                               "vs_control")}
                                    for n, m in exp["results"].items()}}
        try:
            journal_view = journal.summary()
            trial = journal.trial_summary(self.cfg)
        except Exception as exc:
            log.warning("journal summary failed: %s", exc)
            journal_view = None
            trial = None

        return {
            "now": datetime.now(ET).isoformat(timespec="seconds"),
            "experiment": exp_view,
            "journal": journal_view,
            "trial": trial,
            "missing_history": missing,
            "shadow_order": [v["name"] for v in self.cfg.get("shadow", [])],
            "tape": [{"symbol": s, **quotes[s]} for s in tape if s in quotes],
            "watchlist": [{"symbol": s, **quotes.get(s, {})} for s in status.get("watchlist") or []],
            "scanner": scanner,
            "catalysts": self.news.view if self.news else None,
            "fed": self.fed.view if self.fed else None,
            "engine": {**status, "stale": stale},
            "account": {
                "equity": equity, "cash": float(account.cash), "start_equity": base_eq,
                "day_pnl": round(equity - last_equity, 2),
                "day_pct": round((equity / last_equity - 1) * 100, 2) if last_equity else 0,
                "since_start_pct": round((equity / base_eq - 1) * 100, 2),
                "spy_since_start_pct": curve[-1]["spy_pct"] if curve and previous is not None else None,
                "start_date": acct_cfg["start_date"],
            },
            "curve": curve,
            "today_curve": today_curve,
            "positions": [{
                "symbol": p.symbol, "side": "long" if float(p.qty) > 0 else "short", "qty": abs(float(p.qty)),
                "entry": float(p.avg_entry_price), "price": float(p.current_price or 0),
                "pnl": float(p.unrealized_pl or 0),
            } for p in positions],
            "today_trades": today_trips,
            "trades": trips,
            "totals": summarize(trips),
            "today_totals": summarize(today_trips),
            "bakeoff": bake_view,
            "events": self._events(),
        }


def serve(cfg: dict, host: str = "127.0.0.1", port: int = 4326) -> None:
    feed = LiveFeed()
    feed.start()
    state = State(cfg, feed)
    state.news = NewsWatcher(cfg, data.client(), feed)
    state.news.start()
    state.fed = FedWatcher(feed)
    state.fed.start()
    page = (ROOT / "web" / "index.html").read_bytes()

    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            url = urlparse(self.path)
            if url.path == "/api/bars":
                q = parse_qs(url.query)
                symbol = (q.get("symbol") or [""])[0]
                tf = (q.get("tf") or ["5"])[0]
                if not symbol.isalnum() or len(symbol) > 6 or tf not in ("1", "5"):
                    return self._send(400, b'{"error":"bad request"}', "application/json")
                feed.note_chart(symbol.upper())
                try:
                    return self._send(200, json.dumps(state.bars(symbol, int(tf))).encode(), "application/json")
                except Exception as exc:
                    log.warning("bars %s failed: %s", symbol, exc)
                    return self._send(503, json.dumps({"error": str(exc)[:200]}).encode(), "application/json")
            if self.path in ("/", "/index.html"):
                self._send(200, page, "text/html; charset=utf-8")
            elif self.path == "/api/state":
                try:
                    self._send(200, json.dumps(state.get()).encode(), "application/json")
                except Exception as exc:
                    log.exception("state build failed")
                    self._send(503, json.dumps({"error": str(exc)[:300]}).encode(), "application/json")
            elif self.path == "/api/live":
                self._live()
            elif self.path == "/health":
                self._send(200, b'{"ok":true}', "application/json")
            else:
                self._send(404, b"not found", "text/plain")

        def _live(self) -> None:
            """Server-sent events: changed prices as they trade, at most 4 pushes a second."""
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            since = 0
            try:
                while True:
                    since, quotes = feed.wait(since, 15)  # empty after 15s = heartbeat
                    msg = {"q": quotes, "on": feed.on(), "syms": sorted(feed.subscribed)}
                    self.wfile.write(b"data: " + json.dumps(msg).encode() + b"\n\n")
                    self.wfile.flush()
                    time.sleep(0.25)
            except OSError:  # viewer closed the page
                return

        def log_message(self, *args):
            pass

    log.info("site on http://%s:%d", host, port)
    ThreadingHTTPServer((host, port), Handler).serve_forever()
