"""The paper loop scans completed bars and checks pending orders every few seconds.

Every tick re-reads the account from Alpaca, so nothing is lost on restart. Exits are broker-side
bracket legs; this loop only opens trades, guards them and flattens at the end of the day.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import date, datetime, timedelta

from alpaca.trading.stream import TradingStream

from . import broker, data, journal, notify
from .config import ET, alpaca_keys, hhmm, runtime_dir, shadow_variants, universe, variants
from .features import atr14, entry_features, or_volume_avg
from .models import DayContext
from .risk import entry_block
from .strategies import LABELS, evaluate
from .trades import round_trips
from .watchlist import pick

log = logging.getLogger("bull.engine")


def active_variants(cfg: dict) -> tuple[list[dict], str]:
    """Only the pinned control can route to paper. Rankings never select orders."""
    if cfg["strategies"]["enabled"] != ["gap_early"]:
        return [], "paper control is not pinned"
    control = next(v for v in shadow_variants(cfg) if v["name"] == "gap_early")
    return [control], "Fixed paper control · weekly rankings are research only"


def read_events(day: date) -> list[dict]:
    prefix = '{"t": "' + day.isoformat()
    out = []
    try:
        with open(runtime_dir() / "events.jsonl", encoding="utf-8") as f:
            out = [json.loads(line) for line in f if line.startswith(prefix)]
    except (OSError, ValueError):
        pass
    return out


def append_event(kind: str, **fields) -> None:
    row = {"t": datetime.now(ET).isoformat(timespec="seconds"), "kind": kind, **fields}
    with open(runtime_dir() / "events.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")


class Engine:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.tc = broker.client()
        self.dc = data.client()
        self.day: date | None = None
        self.watch: list[str] = []
        self.prev_close: dict[str, float] = {}
        self.active: list[dict] = []
        self.active_why = ""
        self.last_eval: dict[str, datetime] = {}
        self.failures = 0
        self.status: dict = {}
        self.extra: dict[str, dict] = {}
        self.spy_prev: float | None = None
        self.pending_recorded = False
        self.shadow_vs = shadow_variants(cfg)
        control = next(v["params"] for v in self.shadow_vs if v["name"] == "gap_early")
        cutoff = hhmm(control["last_entry"])
        self.trial_minutes = set(range(9 * 60 + 30 + control.get("range_minutes", 5),
                                      cutoff.hour * 60 + cutoff.minute))
        self.shadows: list[dict] = []

    # ---- status the site reads -------------------------------------------------------------
    def write_status(self, state: str, message: str, **extra) -> None:
        self.status = {
            "updated": datetime.now(ET).isoformat(timespec="seconds"),
            "state": state,
            "message": message,
            "watchlist": self.watch,
            "strategies": [{"name": v["name"], "label": LABELS[v["strategy"]], "params": v.get("params", {})}
                           for v in self.active],
            "strategies_why": self.active_why,
            **extra,
        }
        tmp = runtime_dir() / "status.json.tmp"
        tmp.write_text(json.dumps(self.status, indent=2), encoding="utf-8")
        tmp.replace(runtime_dir() / "status.json")

    # ---- day setup -------------------------------------------------------------------------
    def start_day(self, today: date) -> bool:
        """Pick the watchlist once the first minute bar exists. Deterministic, so a restart re-picks the same list."""
        syms = universe()
        daily = data.daily_bars(self.dc, syms, today - timedelta(days=40), today)
        first = data.today_minute_bars(self.dc, syms, today)
        stats = {}
        for s in syms:
            prev = [b for b in daily.get(s, []) if b.t.date() < today]
            opening = first.get(s) or []
            if prev and opening:
                stats[s] = {"prev_close": prev[-1].c, "open": opening[0].o,
                            "prev_dollar_volume": prev[-1].c * prev[-1].v}
        if not stats:
            return False
        self.day = today
        self.watch = pick(stats, self.cfg["watchlist"])
        self.prev_close = {s: stats[s]["prev_close"] for s in self.watch}
        spy_prev = [b for b in daily.get("SPY", []) if b.t.date() < today]
        self.spy_prev = spy_prev[-1].c if spy_prev else None
        try:  # facts from before today for the filters and the journal; a missing one just disables a filter
            vols = data.opening_volumes_multi(self.dc, self.watch, today - timedelta(days=30), today - timedelta(days=1))
        except Exception as exc:
            log.warning("opening volumes unavailable: %s", exc)
            vols = {}
        self.extra = {s: {"atr": atr14(daily.get(s, []), today), "or_vol_avg": or_volume_avg(vols.get(s, {}), today)}
                      for s in self.watch}
        self.active, self.active_why = active_variants(self.cfg)
        self.shadows = journal.load_shadows(today)
        self.pending_recorded = False
        self.last_eval.clear()
        append_event("day_start", watchlist=self.watch, strategies=[v["name"] for v in self.active],
                     why=self.active_why)
        log.info("day %s: %d symbols, strategies %s (%s)", today, len(self.watch),
                 [v["name"] for v in self.active], self.active_why)
        return True

    @staticmethod
    def _guard(today: date, **changes) -> dict:
        """Persist only safety interlocks. Exposure and fills always come from Alpaca."""
        path = runtime_dir() / "entry-guard.json"
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(state, dict) or "day" not in state:
                raise ValueError("invalid guard state")
        except FileNotFoundError:
            state = {}
        except (OSError, ValueError):
            return {"halted": True, "invalid": True}
        if state.get("day") != today.isoformat():
            state = {"day": today.isoformat()}
        if changes:
            state.update(changes)
            temp = path.with_suffix(".tmp")
            temp.write_text(json.dumps(state), encoding="utf-8")
            temp.replace(path)
        return state

    def _reconcile(self, today, account, positions, risk):
        orders = broker.todays_orders(self.tc, today)
        state, missing = broker.day_state(orders, account, positions, risk, datetime.now(ET))
        guard = self._guard(today)
        if guard.get("halted"):
            state.halted = True
        elif state.halted:
            self._guard(today, halted=True)
            append_event("halt", day_pnl_pct=round(state.day_pnl_pct, 2))
            notify.ping(f"loss-{today}", "daily loss limit hit",
                        f"Down {state.day_pnl_pct:.2f}% today. No new trades until tomorrow.",
                        "default", every_s=86_400)
        if guard.get("intent"):
            if any(o.client_order_id == guard["intent"] for o in orders):
                self._guard(today, intent=None)
            else:
                state.pending = True
        if missing:
            _, _, actions = broker.flatten(self.tc, unprotected_only=missing, day=today)
            for action in actions:
                append_event("protect", **action)
            notify.ping(f"unprotected-{today}", "checking stop protection",
                        f"Entries blocked while reconciling {', '.join(sorted(missing))}.", "urgent")
        if guard.get("invalid"):
            notify.ping(f"guard-{today}", "paper entries blocked", "Unable to verify session safety state.")
        return state, missing

    # ---- one minute ------------------------------------------------------------------------
    def tick(self) -> float:
        """Run one cycle; return seconds to sleep."""
        clock = self.tc.get_clock()
        now = datetime.now(ET)
        today = now.date()
        if not clock.is_open:
            pending = [day for day in journal.pending_days() if day <= today]
            if pending:
                positions = self.tc.get_all_positions()
                if positions:
                    notify.ping("overnight", "paper positions still open after the close",
                                ", ".join(p.symbol for p in positions), "urgent")
                elif not broker.open_orders(self.tc):
                    for day in pending:
                        self.close_journal(day)
            self.day = None
            nxt = clock.next_open.astimezone(ET)
            self.write_status("closed", f"Market closed. Next open {nxt:%a %b %d %H:%M} ET.")
            return min(max((nxt - now).total_seconds() - 120, 30), 60 if pending else 1800)

        risk = self.cfg["risk"]
        market_close = clock.next_close.astimezone(ET)
        flatten_at = min(datetime.combine(today, hhmm(risk["flatten_at"]), ET), market_close - timedelta(minutes=10))
        if now >= flatten_at:
            return self.close_tick(now, flatten_at, market_close)

        account = self.tc.get_account()
        positions = self.tc.get_all_positions()
        state, missing = self._reconcile(today, account, positions, risk)
        if missing:
            self.write_status("protecting", "Checking stops and closing uncovered shares.",
                              **self._numbers(account, positions))
            return 3
        if self.day != today:
            if now.time() < hhmm("09:31") or not self.start_day(today):
                self.write_status("waiting", "Waiting for the first minute of trading.")
                return 2 if state.pending else 20

        if not self.pending_recorded:
            self.remember_session(today, account, flatten_at, market_close, self.shadows, self.spy_prev)
            self.pending_recorded = True

        held = {p.symbol for p in positions}
        if (self.active or self.shadow_vs) and self.watch:
            bars = data.today_minute_bars(self.dc, sorted(set(self.watch) | {"SPY"}), today)
            spy = bars.get("SPY") or []
            spy_chg = (spy[-1].c / self.spy_prev - 1) * 100 if spy and self.spy_prev else None
            for sym in self.watch:
                done = [b for b in bars.get(sym, []) if b.t + timedelta(minutes=1) <= now]
                if len(done) < 2 or now - done[-1].t > timedelta(minutes=3):
                    continue  # no fresh completed bar: never act on stale data
                if self.last_eval.get(sym) == done[-1].t:
                    continue
                ctx = DayContext(sym, self.prev_close.get(sym), done, extra=self.extra.get(sym, {}))
                k = len(done) - 1
                self.record_shadows(ctx, k, spy_chg)
                # Record the full signal universe even while a prior order is in flight.
                if state.pending:
                    continue
                self.last_eval[sym] = done[-1].t
                for v in self.active:
                    sig = evaluate(v, ctx, k)
                    if not sig:
                        continue
                    sig.features = entry_features(ctx, k, sig.stop, spy_chg)
                    block = entry_block(state, now, sig.variant, sym, risk)
                    if not block and sym in held:
                        block = "already holding this symbol"
                    if datetime.now(ET) >= sig.t + timedelta(minutes=2):
                        block = "signal expired while waiting for confirmation"
                    qty = 0 if block else state.quantity(float(account.last_equity), float(account.buying_power),
                                                        sig.ref, sig.stop, risk)
                    if not block and qty < 1:
                        block = "no room in position, buying power or stop budget"
                    if block:
                        append_event("skip", variant=sig.variant, symbol=sym, side=sig.side, reason=block)
                        continue
                    # Write before submission. A timeout or restart must not free this reservation.
                    guard = self._guard(today, intent=broker.coid(sig))
                    if guard.get("halted"):
                        state.halted = True
                        break
                    state.pending = True
                    try:
                        broker.submit_bracket(self.tc, sig, qty)
                    except Exception as exc:
                        if broker.confirmed_rejection(self.tc, sig, exc):
                            self._guard(today, intent=None)
                            append_event("rejected", variant=sig.variant, symbol=sym, side=sig.side)
                            break
                        append_event("unconfirmed", variant=sig.variant, symbol=sym, side=sig.side)
                        log.warning("order unconfirmed %s %s: %s", sig.variant, sym, type(exc).__name__)
                        notify.ping(f"order-{today}", "paper order unconfirmed",
                                    f"{sym}: new entries blocked until reconciliation.")
                        break
                    held.add(sym)
                    state.open_positions += 1
                    state.trades_today += 1
                    state.taken.add((sig.variant, sym))
                    append_event("entry", variant=sig.variant, symbol=sym, side=sig.side, qty=qty,
                                 ref=sig.ref, stop=sig.stop, target=sig.target, why=sig.why, features=sig.features)
                    log.info("ENTRY %s %s %s x%d stop %.2f target %.2f", sig.variant, sig.side, sym, qty,
                             sig.stop, sig.target)
                    break
            # Count completed scans, including mornings with no qualifying setups.
            minute = (now - timedelta(minutes=1)).replace(second=0, microsecond=0)
            minute_id = minute.hour * 60 + minute.minute
            if self.active and minute_id in self.trial_minutes and any(
                    b.t == minute for b in spy):
                session = journal.pending_day(today)
                seen = session.setdefault("trial_minutes", [])
                if minute_id not in seen:
                    seen.append(minute_id)
                    journal.save_shadows(today, self.shadows, session)

        if not self.active:
            st, msg = "idle", f"Not trading: {self.active_why}."
        elif state.halted:
            st, msg = "halted", "Daily loss limit hit — no new trades today."
        elif state.pending:
            st, msg = "waiting", "Waiting for broker confirmation and stop coverage."
        else:
            st, msg = "trading", f"Watching {len(self.watch)} stocks."
        self.write_status(st, msg, trades_today=state.trades_today, gross=round(state.gross, 2),
                          stop_risk=round(state.stop_risk, 2), **self._numbers(account, positions))
        if state.pending:
            return 2
        return max(5.0, 65 - datetime.now(ET).second)  # just after the next minute bar closes

    # ---- shadow tracking + journal -----------------------------------------------------------
    def close_tick(self, now: datetime, flatten_at: datetime, market_close: datetime) -> float:
        today = now.date()
        positions, orders, actions = broker.flatten(self.tc)
        for action in actions:
            append_event("flatten", **action)
            log.info("flatten %s %s: %s", action["action"], action["symbol"], action.get("error", action["status"]))
        account = self.tc.get_account()
        recorded = today.isoformat() in journal.journaled_days()
        if not recorded and not journal.pending_day(today):
            self.remember_session(today, account, flatten_at, market_close, journal.load_shadows(today),
                                  self.spy_prev if self.day == today else None)
        ready = now >= flatten_at + timedelta(minutes=2)
        if positions or orders:
            symbols = sorted({p.symbol for p in positions} | {o.symbol for o in orders})
            if ready:
                notify.ping(f"flatten-{today}", "paper close-out still pending", ", ".join(symbols), "urgent")
            self.write_status("flattening", f"Closing or canceling: {', '.join(symbols)}.",
                              **self._numbers(account, positions))
            return 5
        if not recorded and ready and not self.close_journal(today):
            self.write_status("done", "Flat for the day. Waiting for broker fills to reconcile.",
                              **self._numbers(account, positions))
            return 15
        self.write_status("done", "Flat for the day.", **self._numbers(account, positions))
        return 60

    def remember_session(self, day: date, account, flatten_at: datetime, market_close: datetime,
                         shadows: list[dict], spy_prev: float | None) -> None:
        session = journal.pending_day(day)
        if not session:
            session = {"trial_id": journal.trial_id(self.cfg), "trial_minutes": []}
        journal.save_shadows(day, shadows, {**session, "equity": float(account.last_equity or account.equity),
                                           "spy_prev": spy_prev, "flatten_at": flatten_at.strftime("%H:%M"),
                                           "market_close": market_close.strftime("%H:%M")})

    def record_shadows(self, ctx: DayContext, k: int, spy_chg: float | None) -> None:
        """Note what each pre-registered filter variant WOULD do. Never trades; resolved at the close."""
        seen = {(s["variant"], s["symbol"]) for s in self.shadows}
        added = False
        for v in self.shadow_vs:
            if (v["name"], ctx.symbol) in seen:
                continue
            sig = evaluate(v, ctx, k)
            if sig:
                self.shadows.append({"variant": sig.variant, "symbol": sig.symbol, "side": sig.side,
                                     "t": sig.t.isoformat(), "ref": sig.ref, "stop": sig.stop, "target": sig.target,
                                     "why": sig.why, "features": entry_features(ctx, k, sig.stop, spy_chg)})
                added = True
        if added:
            journal.save_shadows(ctx.bars[0].t.date(), self.shadows)

    def close_journal(self, today: date) -> bool:
        try:
            if today.isoformat() in journal.journaled_days():
                journal.finish_day(today)  # restart after the CSV commit but before pending cleanup
                return True
            session = journal.pending_day(today)
            vmap = {v["name"]: v["strategy"] for v in variants(self.cfg) + self.shadow_vs}
            trips = [t for t in round_trips(broker.todays_orders(self.tc, today), vmap)
                     if t["t_entry"].startswith(today.isoformat())]
            if any(t["exit"] is None for t in trips):
                log.warning("journal waiting for unpaired broker fills from %s", today)
                return False
            entries = [e for e in read_events(today) if e.get("kind") == "entry"]
            shadows = session["signals"]
            syms = sorted({t["symbol"] for t in trips} | {s["symbol"] for s in shadows} | {"SPY"})
            bars = data.today_minute_bars(self.dc, syms, today)
            bars = {sym: [b for b in rows if b.t.time() < hhmm(session["market_close"])] for sym, rows in bars.items()}
            spy = bars.get("SPY") or []
            spy_prev = session["spy_prev"]
            spy_day = (spy[-1].c / spy_prev - 1) * 100 if spy and spy_prev else None
            cfg = {**self.cfg, "risk": {**self.cfg["risk"], "flatten_at": session["flatten_at"]}}
            complete = (session.get("trial_id") == journal.trial_id(self.cfg)
                        and set(session.get("trial_minutes", [])) == self.trial_minutes)
            n = journal.close_day(today, trips, entries, shadows, bars, spy_day, session["equity"], cfg,
                                  trial=complete, cohort=journal.trial_id(self.cfg))
            journal.finish_day(today)
            journal.prune_events()
            append_event("journal", rows=n, real=len(trips), shadow=len(shadows))
            log.info("journaled %d rows for %s", n, today)
        except Exception:
            log.exception("journal close failed; will retry next tick")
            return False
        return True

    @staticmethod
    def _numbers(account, positions) -> dict:
        return {"equity": float(account.equity), "last_equity": float(account.last_equity or 0),
                "open_positions": len(positions)}

    # ---- forever ---------------------------------------------------------------------------
    def run(self) -> None:
        threading.Thread(target=self._stream_forever, daemon=True).start()
        log.info("engine up (paper)")
        while True:
            try:
                wait = self.tick()
                self.failures = 0
            except Exception as exc:
                self.failures += 1
                log.exception("tick failed (%d in a row)", self.failures)
                if self.failures == 5:
                    notify.ping("tick-failing", "engine keeps failing", f"5 failed cycles in a row: {exc}"[:400])
                wait = 30
            time.sleep(wait)

    def _stream_forever(self) -> None:
        """Fill events for the activity feed. Nice to have: if it dies, trading is unaffected."""
        key, secret = alpaca_keys()
        while True:
            try:
                stream = TradingStream(key, secret, paper=True)

                async def on_update(update):
                    order = update.order
                    event = getattr(update.event, "value", str(update.event))
                    if event == "fill" or (event in ("rejected", "canceled", "expired")
                                           and str(order.client_order_id or "").startswith(broker.PREFIX)):
                        append_event(f"order_{event}", symbol=order.symbol,
                                     side=getattr(order.side, "value", str(order.side)),
                                     qty=str(order.filled_qty), price=str(order.filled_avg_price),
                                     type=getattr(order.type, "value", str(order.type)),
                                     coid=order.client_order_id)

                stream.subscribe_trade_updates(on_update)
                stream.run()
            except Exception as exc:
                log.warning("trade stream dropped: %s", exc)
            time.sleep(30)
