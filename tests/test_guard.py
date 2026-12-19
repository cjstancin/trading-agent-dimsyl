import os
import tempfile
import unittest
from alpaca.common.exceptions import APIError
from datetime import datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import patch

from bull import broker, journal
from bull.config import ET, load_config
from bull.engine import Engine
from bull.models import Bar
from bull.risk import DayState, entry_block

NOW = datetime(2026, 12, 21, 9, 36, 5, tzinfo=ET)
DAY = NOW.date()


def stop(status="new", qty=5, side="sell", filled=0):
    return NS(symbol="AAA", id="stop", type="stop", side=side, status=status, qty=str(qty),
              filled_qty=str(filled), stop_price="98", client_order_id="leg", legs=None)


def parent(leg, status="filled", qty=5):
    return NS(symbol="AAA", id="p", type="market", side="buy", status=status, qty="5",
              filled_qty=str(qty), filled_avg_price="100", filled_at=NOW, submitted_at=NOW,
              client_order_id="v3-gap_early-AAA-20261221-0935", legs=[leg])


class Paper:
    def __init__(self):
        self.orders, self.positions, self.working, self.actions = [], [], [], []
        self.account = NS(equity="5000", last_equity="5000", buying_power="20000")

    def get_orders(self, req):
        return self.working if req.status.value == "open" else self.orders

    def get_all_positions(self):
        return self.positions

    def get_account(self):
        return self.account

    def get_clock(self):
        return NS(is_open=True, next_close=NOW.replace(hour=16, minute=0))

    def submit_order(self, req):
        self.actions.append(("entry", req.symbol, req.qty))
        return NS(id="submitted")

    def cancel_order_by_id(self, oid):
        self.actions.append(("cancel", oid))

    def close_position(self, symbol):
        self.actions.append(("close", symbol))
        return NS(id="closing", status="new")


class GuardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tc = Paper()
        self.cfg = load_config()
        self.pos = NS(symbol="AAA", qty="5", side="long", avg_entry_price="100",
                      market_value="505", unrealized_pl="5")
        bars = [Bar(NOW.replace(minute=30+i, second=0), 104, 104.1, 103, 104, 100) for i in range(5)]
        bars.append(Bar(NOW.replace(minute=35, second=0), 104, 105.1, 104, 105, 100))
        for p in (patch.dict(os.environ, {"BULL_RUNTIME": tmp.name}),
                  patch("bull.engine.broker.client", return_value=self.tc), patch("bull.engine.data.client"),
                  patch("bull.engine.data.today_minute_bars", return_value={"BBB": bars, "CCC": bars}),
                  patch("bull.engine.notify.ping"), patch("bull.engine.datetime", wraps=datetime)):
            self.dt = p.start()
            self.addCleanup(p.stop)
        self.dt.now.return_value = NOW

    def engine(self):
        e = Engine(self.cfg)
        e.day = DAY
        e.active = [next(v for v in self.cfg["shadow"] if v["name"] == "gap_early")]
        e.watch = ["BBB", "CCC"]
        e.prev_close = {"BBB": 100, "CCC": 100}
        return e

    def test_held_wrong_side_or_short_stop_does_not_cover_position(self):
        for leg in (stop("held"), stop("pending_new"), stop(side="buy"), stop(qty=4),
                    stop("partially_filled", filled=2)):
            with self.subTest(leg=leg):
                self.tc.orders = [parent(leg)]
                self.assertEqual(broker.unprotected(self.tc, [self.pos], DAY), ["AAA"])
        self.tc.orders = [parent(stop())]
        self.assertEqual(broker.unprotected(self.tc, [self.pos], DAY), [])

    def test_filled_bracket_with_working_target_and_broker_held_stop(self):
        # Shape of the Dec 18 four-share paper bracket. Alpaca's OCO stop stays
        # held while its sibling works (forum.alpaca.markets/t/3697/2).
        self.pos.qty = "4"
        p = parent(stop("held", 4), qty=4)
        p.qty, p.order_class = "4", "bracket"
        target = NS(id="target", symbol="AAA", type="limit", status="new", side="sell",
                    qty="4", filled_qty="0", limit_price="516.89")
        p.legs.insert(0, target)
        self.tc.orders = [p]
        self.assertEqual(broker.unprotected(self.tc, [self.pos], DAY), [])
        target.status, target.filled_qty = "partially_filled", "1"
        self.pos.qty = p.legs[1].qty = "3"
        self.assertEqual(broker.unprotected(self.tc, [self.pos], DAY), [])
        p.status = "partially_filled"
        self.assertEqual(broker.unprotected(self.tc, [self.pos], DAY), ["AAA"])

    def test_corrupt_guard_blocks_entry_but_does_not_disable_recovery(self):
        from bull.config import runtime_dir
        (runtime_dir() / "entry-guard.json").write_text("{")
        self.engine().tick()
        self.tc.positions = [self.pos]
        self.engine().tick()
        self.assertEqual(self.tc.actions, [("close", "AAA")])

    def test_definite_rejection_does_not_freeze_rest_of_session(self):
        def reject(req):
            self.tc.actions.append(("reject", req.symbol))
            raise APIError("invalid order", NS(response=NS(status_code=422)))

        def absent(coid):
            raise APIError("not found", NS(response=NS(status_code=404)))

        self.tc.submit_order = reject
        self.tc.get_order_by_client_id = absent
        engine = self.engine()
        engine.tick()
        engine.tick()
        self.assertEqual(self.tc.actions, [("reject", "BBB"), ("reject", "CCC")])

    def test_partial_parent_recovery_waits_for_release_and_retains_working_close(self):
        self.pos.qty = "2"
        self.tc.positions = [self.pos]
        p = parent(stop("held"), "partially_filled", 2)
        self.tc.orders = self.tc.working = [p]
        engine = self.engine()
        self.assertLessEqual(engine.tick(), 3)
        self.assertEqual(self.tc.actions, [("cancel", "p")])
        p.status = "pending_cancel"
        engine.tick()
        p.status = "canceled"
        self.tc.working = []
        engine.tick()
        self.tc.working = [NS(symbol="AAA", type="market", side="sell", status="new", client_order_id="close")]
        self.engine().tick()
        self.assertEqual(self.tc.actions, [("cancel", "p"), ("close", "AAA")])

    def test_pending_order_gates_entries_even_before_first_fill(self):
        self.tc.orders = [parent(stop("held"), "new", 0)]
        self.assertLessEqual(self.engine().tick(), 3)
        self.assertEqual(self.tc.actions, [])

    def test_one_submission_until_confirmed_even_on_restart(self):
        self.engine().tick()
        self.engine().tick()
        self.assertEqual([a[:2] for a in self.tc.actions], [("entry", "BBB")])

    def test_cancel_race_must_not_liquidate_newly_protected_position(self):
        self.tc.positions = [self.pos]
        self.tc.orders = [parent(stop())]
        self.tc.working = [stop()]
        broker.flatten(self.tc, unprotected_only={"AAA"}, day=DAY)
        self.assertEqual(self.tc.actions, [])

    def test_full_scan_and_restart_count_one_paper_close_and_both_books(self):
        engine = self.engine()
        bars = [Bar(NOW.replace(minute=30+i, second=0), 104, 104.1, 103, 104, 100) for i in range(5)]
        bars.append(Bar(NOW.replace(minute=35, second=0), 104, 105.1, 104, 105, 100))
        bars.extend(Bar(NOW.replace(minute=i, second=0), 105, 110, 104, 109, 100) for i in range(36, 41))
        with patch("bull.engine.data.today_minute_bars", return_value={"SPY": bars, "BBB": bars, "CCC": bars}):
            engine.tick()
            self.assertEqual(len(self.tc.actions), 1)
            qty = self.tc.actions[0][2]
            target = NS(id="exit", symbol="BBB", type="limit", side="sell", status="filled",
                        filled_qty=str(qty), filled_avg_price="109", filled_at=NOW+timedelta(seconds=30),
                        stop_price=None, limit_price="109")
            entry = parent(target, qty=qty)
            entry.symbol, entry.qty, entry.filled_avg_price = "BBB", str(qty), "105"
            entry.client_order_id = "v3-gap_early-BBB-20261221-0935"
            self.tc.orders = [entry]
            for i in range(37, 41):
                if i == 38:
                    engine = self.engine()
                    engine.shadows = journal.load_shadows(DAY)
                self.dt.now.return_value = NOW.replace(minute=i)
                engine.tick()
            self.assertTrue(self.engine().close_journal(DAY))
        summary = journal.trial_summary(self.cfg)
        self.assertEqual((summary["days"], summary["paper_trades"]), (1, 1))
        self.assertEqual(len(self.tc.actions), 1)
        control, challenger = summary["books"]
        self.assertGreater(control["net"], 0)
        self.assertEqual(control["net"], challenger["net"])
        self.assertEqual(journal.pending_days(), [])
        self.cfg["risk"]["reserve_bps"] += 1
        self.assertEqual(journal.trial_summary(self.cfg)["days"], 0)

    def test_halt_expires_next_exchange_day(self):
        self.engine()._guard(DAY-timedelta(days=1), halted=True)
        self.engine().tick()
        self.assertEqual(len(self.tc.actions), 1)

    def test_completed_parent_waits_briefly_for_children_to_activate(self):
        self.tc.positions = [self.pos]
        p = parent(stop("held"))
        p.order_class = "bracket"
        p.filled_at = NOW + timedelta(milliseconds=100)  # broker clock slightly ahead
        p.legs.append(NS(id="target", symbol="AAA", type="limit", status="pending_new", side="sell",
                         qty="5", filled_qty="0", limit_price="110"))
        self.tc.orders = [p]
        self.tc.working = p.legs
        e = self.engine()
        self.assertLessEqual(e.tick(), 3)
        self.assertEqual(self.tc.actions, [])
        self.dt.now.return_value = NOW + timedelta(seconds=12)
        e.tick()
        self.assertEqual(self.tc.actions, [("cancel","stop"), ("cancel","target")])

    def test_ambiguous_submit_cannot_spend_twice(self):
        def timeout(req):
            self.tc.actions.append(("timeout", req.symbol))
            raise TimeoutError
        self.tc.submit_order = timeout
        self.engine().tick()
        self.engine().tick()
        self.assertEqual(self.tc.actions, [("timeout", "BBB")])

    def test_daily_halt_survives_recovery_and_restart(self):
        self.tc.account.equity = "4900"
        self.engine().tick()
        self.tc.account.equity = "4999"
        e = self.engine()
        e.tick()
        self.assertEqual(self.tc.actions, [])
        self.assertEqual(e.status["state"], "halted")

    def test_existing_fill_and_realized_loss_consume_budget(self):
        self.tc.account.equity = "4920"  # $85 realized loss + $5 unrealized
        self.tc.orders = [parent(stop())]
        self.tc.positions = [self.pos]
        self.engine().tick()
        # $100 total, $85 spent, $10.05 open risk. Two shares fit, three would not.
        self.assertEqual(self.tc.actions, [("entry", "BBB", 2)])

    def test_entry_size_cannot_spend_margin_or_future_stop_budget(self):
        r = self.cfg["risk"]
        state = DayState()
        state.gross = 4800
        self.assertEqual(state.quantity(5000, 20000, 100, 99, r), 1)
        state.gross = 0
        state.stop_risk = 97.5
        self.assertEqual(state.quantity(5000, 20000, 100, 99, r), 2)
        state.halted = True
        self.assertEqual(entry_block(state, NOW, "v", "AAA", r), "daily loss limit")
