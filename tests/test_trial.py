import os
import tempfile
import unittest
from datetime import date, datetime, timedelta
from unittest.mock import patch

from bull import journal
from bull.backtest import Exit, run_portfolio
from bull.config import ET, load_config, runtime_dir, shadow_variants
from bull.engine import active_variants
from bull.models import Bar, DayContext, Signal
from bull.strategies import evaluate


DAY = date(2026, 12, 21)
T = datetime(2026, 12, 21, 9, 35, tzinfo=ET)


def signal(name, symbol, t=T):
    return Signal(name, symbol, "long", t, 100, 99, 102, "breakout")


def candidate(sym, minute=0, duration=5, px=102):
    sig = signal("gap_early", sym, T + timedelta(minutes=minute))
    return sig, Exit(sig.t + timedelta(minutes=1), sig.t + timedelta(minutes=duration), 100, px, "target")


class TrialTests(unittest.TestCase):
    def setUp(self):
        self.cfg = load_config()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, {"BULL_RUNTIME": tmp.name})
        env.start()
        self.addCleanup(env.stop)

    def test_weekly_winner_cannot_trade_or_displace_control(self):
        for contents in ('{"passed":["gap_big5","gap_small"]}', '{bad file', '{"ranking":["gap_small"]}'):
            (runtime_dir() / "bakeoff.json").write_text(contents)
            self.assertEqual([v["name"] for v in active_variants(self.cfg)[0]], ["gap_early"])
        self.cfg["strategies"]["enabled"] = ["gap_small"]
        self.assertEqual(active_variants(self.cfg)[0], [])

    def test_challenger_is_also_blocked_at_order_boundary(self):
        from bull.broker import submit_bracket
        with self.assertRaises(ValueError):
            submit_bracket(None, signal("gap_small", "XYZ"), 1)

    def test_model_uses_same_gross_room_as_paper_without_extra_haircut(self):
        sig, ex = candidate("A")
        sig.stop = 99.90
        trade, = run_portfolio({DAY: [(sig, ex)]}, self.cfg)
        self.assertEqual(trade.qty, 49)

    def test_missing_close_bar_cannot_turn_stale_data_into_trial_profit(self):
        bars = [Bar(T + timedelta(minutes=i), 100, 100, 100, 100, 1) for i in range(2)]
        sig = dict(variant="gap_early",symbol="XYZ",side="long",t=T.isoformat(),ref=100,
                   stop=99,target=102,why="test")
        journal.close_day(DAY, [], [], [sig], {"XYZ":bars}, None, 5000, self.cfg, trial=True)
        self.assertEqual(journal.trial_summary(self.cfg)["excluded"], 1)

    def test_challenger_changes_only_upper_gap_boundary(self):
        vs = {v["name"]:v for v in shadow_variants(self.cfg)}
        self.assertIn("gap_small", vs)
        early, small = vs["gap_early"], vs["gap_small"]
        for opening, allowed in [(102.99, False), (103, True), (104.99, True), (105, False), (115, False)]:
            bars = [Bar(T - timedelta(minutes=i), opening, opening, opening-1, opening, 100) for i in range(5,0,-1)]
            bars.append(Bar(T, opening, opening+1, opening, opening+1, 100))
            ctx = DayContext("A", 100, bars)
            c, s = evaluate(early, ctx, 5), evaluate(small, ctx, 5)
            self.assertEqual(bool(s), allowed)
            self.assertEqual(bool(c), opening >= 103)
            if s:
                self.assertEqual((c.ref,c.stop,c.target), (s.ref,s.stop,s.target))

    def test_aggregate_notional_and_simultaneous_exits(self):
        trades = run_portfolio({DAY: [candidate(x) for x in "ABC"]}, self.cfg)
        self.assertLessEqual(sum(t.entry*t.qty for t in trades), 5000)
        self.cfg["risk"]["max_positions"] = 1
        trades = run_portfolio({DAY: [candidate("A", duration=2), candidate("B",1), candidate("C",2)]}, self.cfg)
        self.assertEqual([t.symbol for t in trades], ["A","C"])

    def test_stop_budget_caps_concurrent_and_realized_losses(self):
        cands = [candidate(x) for x in "ABC"]
        for sig, _ in cands:
            sig.stop = 96
        trades = run_portfolio({DAY:cands}, self.cfg)
        self.assertLessEqual(sum(t.qty * 4 for t in trades),100)
        trades = run_portfolio({DAY:[candidate("A", duration=1, px=97),candidate("B",2)]}, self.cfg)
        self.assertEqual([t.symbol for t in trades], ["A"])

    def test_prospective_matched_books_and_no_trade_days_are_idempotent(self):
        self.cfg["risk"]["max_positions"] = 1
        bars = [Bar(T + timedelta(minutes=i),100,100,100,100,100) for i in range(3)]
        shadows = [dict(variant=v,symbol=s,side="long",t=T.isoformat(),ref=100,stop=99,target=102,why="test")
                   for v,s in [("gap_early","LARGE"),("gap_early","SMALL"),("gap_small","SMALL")]]
        data = {"LARGE":bars+[Bar(T+timedelta(minutes=3),100,101,98,99,1)],
                "SMALL":bars+[Bar(T+timedelta(minutes=3),100,103,100,102,1)]}
        def close(day, signals, active):
            journal.close_day(day, [], [], signals, data, None, 5000, self.cfg, trial=active)
        close(DAY-timedelta(days=3), [], False)
        close(DAY,shadows,True)
        close(DAY,shadows,True)
        close(DAY+timedelta(days=1), [], True)
        view = journal.trial_summary(self.cfg)
        self.assertEqual((view["days"],view["start"],view["paper_trades"]), (2,str(DAY),0))
        self.assertEqual([v["trades"] for v in view["books"]], [1,1])
        a,b = view["books"]
        self.assertLess(a["net"],0)
        self.assertGreater(b["net"],0)
        self.assertGreater(a["drawdown_pct"],0)
        self.assertLess(b["stress_net"],b["net"])
        self.assertEqual(journal.summary()["real"]["n"],0)
        self.assertEqual(journal.summary()["shadow"]["gap_early"]["n"],2)
