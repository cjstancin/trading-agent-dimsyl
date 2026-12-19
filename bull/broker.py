"""Everything that touches the Alpaca account, through the official SDK.

Alpaca is the only source of truth for cash, positions and fills. v3 keeps no ledger of its own:
day state is rebuilt from today's orders on every tick, so a restart loses nothing.
"""
from __future__ import annotations

from collections import Counter
from datetime import date, datetime, time, timedelta

from alpaca.common.exceptions import APIError
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import OrderClass, OrderSide, OrderType, QueryOrderStatus, TimeInForce
from alpaca.trading.requests import (GetOrdersRequest, MarketOrderRequest, StopLossRequest,
                                     TakeProfitRequest)

from .config import ET, alpaca_keys
from .models import Signal
from .risk import DayState

PREFIX = "v3"
STOP_TYPES = {OrderType.STOP, OrderType.STOP_LIMIT, OrderType.TRAILING_STOP}


def client() -> TradingClient:
    key, secret = alpaca_keys()
    return TradingClient(key, secret, paper=True)  # never url_override: paper is hard-wired


def coid(sig: Signal) -> str:
    return f"{PREFIX}-{sig.variant}-{sig.symbol}-{sig.t:%Y%m%d}-{sig.t:%H%M}"


def parse_coid(value: str | None) -> tuple[str, str] | None:
    parts = (value or "").split("-")
    if len(parts) == 5 and parts[0] == PREFIX:
        return parts[1], parts[2]
    return None


def submit_bracket(tc: TradingClient, sig: Signal, qty: int):
    """Alpaca activates the attached exits only after full entry fill."""
    if sig.variant != "gap_early" or sig.side != "long":
        raise ValueError("Only the long gap_early control can submit a paper order")
    req = MarketOrderRequest(
        symbol=sig.symbol,
        qty=qty,
        side=OrderSide.BUY if sig.side == "long" else OrderSide.SELL,
        time_in_force=TimeInForce.DAY,
        order_class=OrderClass.BRACKET,
        take_profit=TakeProfitRequest(limit_price=sig.target),
        stop_loss=StopLossRequest(stop_price=sig.stop),
        client_order_id=coid(sig),
    )
    return tc.submit_order(req)


def confirmed_rejection(tc: TradingClient, sig: Signal, exc: Exception) -> bool:
    """Transport failures, ambiguous responses and duplicate IDs retain the reservation."""
    if not isinstance(exc, APIError) or exc.status_code not in (400, 403, 422):
        return False
    if "duplicate" in str(exc).lower() or "client_order_id" in str(exc).lower():
        return False
    try:
        tc.get_order_by_client_id(coid(sig))
    except APIError as lookup:
        return lookup.status_code == 404
    except Exception:
        return False
    return False


def todays_orders(tc: TradingClient, day: date) -> list:
    return orders_between(tc, day, day)


def orders_between(tc: TradingClient, first: date, last: date) -> list:
    """Return every order for the requested ET sessions, including saturated pages."""
    start = datetime.combine(first, time.min, ET)
    end = datetime.combine(last + timedelta(days=1), time.min, ET)
    return _order_page(tc, start, end)


def _order_page(tc: TradingClient, start: datetime, end: datetime) -> list:
    req = GetOrdersRequest(status=QueryOrderStatus.ALL, after=start, until=end, limit=500, nested=True)
    rows = tc.get_orders(req)
    if len(rows) < 500:
        return rows
    if end - start <= timedelta(seconds=1):
        raise RuntimeError("Broker order history saturated within one second")
    mid = start + (end - start) // 2
    # Overlap the split so an order exactly on an exclusive boundary isn't lost.
    left = _order_page(tc, start, mid)
    right = _order_page(tc, mid - timedelta(microseconds=1), end)
    return list({order.id: order for order in left + right}.values())


def _status(status) -> str:
    return getattr(status, "value", str(status))


def _cover(pos, orders: list) -> float | None:
    """A bracket child is conditional until its parent is completely filled."""
    side = "sell" if _status(pos.side) == "long" else "buy"
    for o in orders:
        children = list(o.legs or []) if _status(o.status) == "filled" else []
        active = ("new", "accepted", "partially_filled")
        # Alpaca keeps a triggered bracket's stop held while its target works.
        # Before the parent fills, neither leg protects partial shares.
        target_working = _status(getattr(o, "order_class", None)) == "bracket" and any(
            leg.symbol == pos.symbol and _status(leg.type) == "limit" and _status(leg.side) == side
            and _status(leg.status) in active for leg in children)
        for leg in [o] + children:
            if leg.symbol != pos.symbol or leg.type not in STOP_TYPES or _status(leg.side) != side:
                continue
            status = _status(leg.status)
            if status not in active and not (leg is not o and status == "held" and target_working):
                continue
            if (float(leg.qty or 0) - float(leg.filled_qty or 0) == abs(float(pos.qty))
                    and float(leg.stop_price or 0) > 0):
                return float(leg.stop_price)
    return None


def unprotected(tc: TradingClient, positions: list, day: date) -> list[str]:
    orders = todays_orders(tc, day)
    return [p.symbol for p in positions if _cover(p, orders) is None]


def _activating(pos, orders: list, now: datetime) -> bool:
    """Block new entries through a brief leg-status transition after a full fill."""
    for o in orders:
        if (o.symbol != pos.symbol or _status(o.status) != "filled" or not o.filled_at
                or _status(getattr(o, "order_class", None)) != "bracket"
                # Tolerate a small broker/host clock offset without unbounded waiting.
                or not timedelta(seconds=-1) <= now - o.filled_at < timedelta(seconds=6)):
            continue
        side = "sell" if _status(pos.side) == "long" else "buy"
        legs = [l for l in o.legs or [] if _status(l.side) == side and l.symbol == pos.symbol
                and float(l.qty or 0) == abs(float(pos.qty))]
        if (any(l.type in STOP_TYPES and _status(l.status) in ("held", "pending_new") for l in legs)
                and any(_status(l.type) == "limit" and _status(l.status) in
                        ("held", "pending_new", "accepted", "new") for l in legs)):
            return True
    return False


def day_state(orders: list, account, positions: list, risk: dict, now: datetime) -> tuple[DayState, set[str]]:
    """Reserve the entire remaining budget while an entry or fill is unresolved."""
    state = DayState(open_positions=len(positions))
    fills = {}
    for o in orders:
        parsed = parse_coid(o.client_order_id)
        if parsed:
            state.taken.add(parsed)
            final = _status(o.status) in ("filled", "canceled", "rejected", "expired")
            if not final or float(o.filled_qty or 0):
                state.trades_today += 1
            state.pending |= not final
        for leg in [o] + list(o.legs or []):
            if float(leg.filled_qty or 0):
                fills[leg.id] = leg
    net = Counter()
    for o in fills.values():
        net[o.symbol] += float(o.filled_qty) * (1 if _status(o.side) == "buy" else -1)
    missing = set()
    for p in positions:
        qty = abs(float(p.qty))
        net[p.symbol] -= qty if _status(p.side) == "long" else -qty
        stop = _cover(p, orders)
        if stop is None:
            state.pending = True
            if not _activating(p, orders, now):
                missing.add(p.symbol)
        else:
            state.reserve(qty, float(p.avg_entry_price), stop, risk, market_value=float(p.market_value))
    last = float(account.last_equity or 0)
    if last > 0:
        pnl = float(account.equity) - last
        state.day_pnl_pct = pnl * 100 / last
        state.realized = pnl - sum(float(p.unrealized_pl or 0) for p in positions)
        state.halted = pnl <= -last * risk["daily_loss_limit_pct"] / 100
    state.pending |= any(net.values()) or bool(missing) or last <= 0
    return state, missing


def open_orders(tc: TradingClient) -> list:
    return tc.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN, limit=500, nested=False))


def flatten(tc: TradingClient, *, unprotected_only: set[str] | None = None,
            day: date | None = None) -> tuple[list, list, list[dict]]:
    """Advance liquidation from fresh broker state without submitting duplicate closes."""
    orders = open_orders(tc)
    positions = tc.get_all_positions()
    if unprotected_only is not None:
        # The parent may have completed and activated its stop since the first snapshot.
        assert day is not None
        missing = unprotected_only.intersection(unprotected(tc, positions, day))
        positions = [p for p in positions if p.symbol in missing]
        orders = [o for o in orders if o.symbol in missing]
    held = {p.symbol: p for p in positions}
    busy = {o.symbol for o in orders}
    actions = []
    for order in orders:
        pos = held.get(order.symbol)
        closing_side = "sell" if pos and _status(pos.side) == "long" else "buy"
        if (pos and _status(order.type) == "market" and _status(order.side) == closing_side
                and not parse_coid(order.client_order_id)):
            continue  # a close already has the shares; wait even if it is only partially filled
        if _status(order.status) == "pending_cancel":
            continue
        result = {"symbol": order.symbol, "action": "cancel", "order": str(order.id)}
        try:
            tc.cancel_order_by_id(order.id)
            result["status"] = "requested"
        except Exception as exc:
            result.update(status="error", error=str(exc)[:300])
        actions.append(result)
    for pos in positions:
        if pos.symbol in busy:
            continue  # cancellation and release of reserved shares are asynchronous
        result = {"symbol": pos.symbol, "action": "close"}
        try:
            order = tc.close_position(pos.symbol)
            result.update(status=_status(order.status), order=str(order.id))
        except Exception as exc:
            result.update(status="error", error=str(exc)[:300])
        actions.append(result)
    return positions, orders, actions
