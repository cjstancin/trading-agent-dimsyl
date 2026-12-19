import os
import tempfile
import unittest
from datetime import date, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import patch

from bull import broker
from bull.config import ET, load_config
from bull.site import State

NOW = datetime(2026, 12, 19, 11, tzinfo=ET)  # Saturday
START = date(2026, 10, 27)


class HistoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, {"BULL_RUNTIME": tmp.name})
        env.start()
        self.addCleanup(env.stop)
        self.days = [START + timedelta(days=i) for i in range(53)
                     if (START + timedelta(days=i)).weekday() < 5 and i != 30]
        self.missing = set()
        self.now = NOW
        self.spy = [NS(t=NOW.replace(month=10,day=26),c=100,o=101),
                    NS(t=NOW.replace(month=11,day=25),c=90,o=91),
                    NS(t=NOW.replace(day=18),c=95,o=94)]

    def get_portfolio_history(self, req):
        if req.timeframe != "1D":
            return NS(timestamp=[],equity=[])
        ds = [d for d in self.days if req.start.date() <= d and d not in self.missing]
        if req.end is None:
            ds = ds[:22]
        return NS(timestamp=[datetime.combine(d,datetime.min.time(),ET).timestamp() for d in ds],
                  equity=[5010 if d==START else 4972 if d.day==16 and d.month==12 else 5111.15 for d in ds])

    def build(self):
        tc = NS(get_account=lambda: NS(equity=5111.15,last_equity=5135.47,cash=5111.15),
                get_all_positions=lambda: [], get_orders=lambda req: [],
                get_portfolio_history=self.get_portfolio_history,
                get_calendar=lambda req: [NS(date=d,open=datetime.combine(d,NOW.time().replace(hour=9, minute=30)))
                                          for d in self.days])
        with patch("bull.site.broker.client",return_value=tc), patch("bull.site.data.client"), \
                patch("bull.site.data.snapshots",return_value={}), patch("bull.site.data.daily_bars",return_value={"SPY":self.spy}), \
                patch("bull.site.datetime",wraps=datetime) as dt:
            dt.now.return_value = self.now
            return State(load_config()).build()

    def test_explicit_full_history_no_weekend_mark_or_stale_spy(self):
        view = self.build()
        self.assertEqual(len(view["curve"]),38)
        self.assertEqual(view["curve"][-1]["d"],"2026-12-18")
        self.assertEqual(view["account"]["spy_since_start_pct"],-5)
        self.assertEqual(view["account"]["start_equity"],5000)
        self.assertEqual(view["account"]["day_pnl"],0)
        self.assertEqual(view["totals"]["gross"],0)
        self.assertEqual(view["trial"]["days"],0)

    def test_missing_day_is_reported_and_no_stale_benchmark(self):
        self.missing.add(date(2026,12,16))
        self.spy.pop()
        view = self.build()
        self.assertEqual(view["missing_history"],["2026-12-16"])
        self.assertIsNone(view["account"]["spy_since_start_pct"])
        self.assertIsNone(view["curve"][-2]["net"])

    def test_today_mark_only_after_open(self):
        self.now = NOW.replace(day=18,hour=8)
        self.assertEqual(self.build()["curve"][-1]["d"],"2026-12-17")
        self.now = NOW.replace(day=18)
        self.missing.add(self.now.date())
        self.assertEqual(self.build()["curve"][-1]["equity"],5111.15)

    def test_order_saturation_preserves_older_sessions_and_prior_day_boundaries(self):
        # Simulate an order cap across many trading days, including the DST transition.
        orders = [NS(id=(d,i), submitted_at=datetime.combine(d, NOW.time(), ET)) for d in self.days for i in range(15)]
        tc = NS(get_orders=lambda req: [o for o in orders if req.after < o.submitted_at < req.until][-500:])
        self.assertEqual(broker.orders_between(tc, START, NOW.date()), orders)

    def test_order_pagination_handles_single_busy_day_and_boundary(self):
        day = NOW.date()
        stamps = [NOW.replace(hour=10, minute=0) + timedelta(seconds=i*20) for i in range(600)]
        orders = [NS(id=i, submitted_at=t) for i,t in enumerate(stamps)]
        tc = NS(get_orders=lambda req: [o for o in orders if req.after < o.submitted_at < req.until][-500:])
        self.assertEqual(broker.todays_orders(tc, day), orders)
