import unittest
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

if __package__:
    from . import mt5_adapter as m
else:
    import mt5_adapter as m


class ReadOnlyTests(unittest.TestCase):
    def setUp(self):
        self.api = api = Mock(ACCOUNT_TRADE_MODE_DEMO=0, ACCOUNT_MARGIN_MODE_RETAIL_HEDGING=2,
                               SYMBOL_TRADE_EXECUTION_MARKET=2, SYMBOL_CALC_MODE_FOREX=0,
                               SYMBOL_CALC_MODE_FOREX_NO_LEVERAGE=5)
        api.terminal_info.return_value = NS(connected=True, trade_allowed=False)
        self.account = NS(login=123, server="demo", company="XM Global Limited", trade_mode=0,
                          margin_mode=2, currency="USD", balance=100, equity=100, margin=0,
                          margin_free=100, leverage=1000)
        api.account_info.return_value = self.account
        fields = dict.fromkeys(m.FIELDS, 1)
        fields.update(m.REFERENCE)
        fields.update(trade_exemode=2, filling_mode=2)
        self.gold = NS(name="GOLD", visible=True, custom=False, currency_base="XAU",
                       trade_calc_mode=3, **fields)
        api.symbols_get.return_value = [self.gold]
        api.symbol_info.return_value = self.gold
        api.symbol_info_tick.return_value = NS(bid=100.0, ask=100.5, time=100, time_msc=100000)
        api.positions_get.return_value = ()
        api.order_calc_profit.return_value = -1.0
        api.order_calc_margin.return_value = 2.0
        self.guard = Mock(return_value=11)
        self.adapter = m.Adapter(api, dict(login_sha256=m.fingerprint(123), server="demo",
                                           terminal="test.exe"), self.guard)

    def test_read_only(self):
        report = self.adapter.probe()
        self.assertTrue(report["timestamp_warning"])
        self.assertEqual(report["points"], 50)
        self.assertEqual(report["estimates"], {})
        self.api.order_calc_profit.assert_not_called()
        self.api.order_calc_margin.assert_not_called()
        self.assertIn("unverified_time", report["timing"]["diagnostics"])
        self.assertNotIn("login", report["account"])
        self.api.initialize.assert_called_once_with("test.exe", timeout=5000)
        allowed = {"initialize", "shutdown", "account_info", "terminal_info", "symbols_get",
                   "positions_get", "symbol_info", "symbol_info_tick", "order_calc_profit", "order_calc_margin"}
        self.assertTrue({call[0] for call in self.api.method_calls} <= allowed)

    def test_identity(self):
        for field, value in (("login", 456), ("server", "different"), ("trade_mode", 2),
                             ("trade_mode", None), ("margin_mode", 0), ("margin_mode", 99)):
            with self.subTest(field=field, value=value):
                with patch.object(self.account, field, value), self.assertRaises(m.Blocked):
                    self.adapter.probe()
        self.api.symbols_get.assert_not_called()

    def test_estimate_only_with_verified_fixture(self):
        from datetime import datetime, timezone, timedelta
        if __package__:
            from .time_manager import Evidence
        else:
            from time_manager import Evidence
        now = datetime.now(timezone.utc)
        clock = m.TimeManager("demo", Evidence("demo", 0, now-timedelta(seconds=5),
                                              now+timedelta(seconds=5), 0, "simulated"))
        ms = int(now.timestamp()*1000)
        q = clock.observe("GOLD", ms//1000, ms, now, session_open=True)
        with self.assertRaises(m.Blocked):
            self.adapter.estimate("GOLD", "BUY", .01, 100, 99)
        self.assertEqual(self.adapter.estimate("GOLD", "BUY", .01, 100, 99, quote=q)["margin"], 2)
        self.assertEqual(self.adapter.estimate("GOLD", "SELL", .01, 100, 101, quote=q)["loss"], 1)

    def test_preflight(self):
        self.guard.side_effect = m.Blocked("wrong window")
        with self.assertRaises(m.Blocked):
            self.adapter.probe()
        self.api.initialize.assert_not_called()

    @patch.object(m.time, "sleep")
    def test_retry(self, sleep):
        self.api.initialize.side_effect = [False, True]
        self.assertTrue(self.adapter.probe()["connected"])
        self.assertEqual(self.api.shutdown.call_count, 2)

    @patch.object(m.time, "sleep")
    def test_changed_terminal(self, sleep):
        self.api.initialize.return_value = False
        self.guard.side_effect = [11, 12]
        with self.assertRaises(m.Blocked):
            self.adapter.probe()
        self.assertEqual(self.api.initialize.call_count, 1)

    def test_switch(self):
        self.api.account_info.side_effect = [self.account, NS(login=555)]
        with self.assertRaises(m.Blocked):
            self.adapter.probe()
        self.api.positions_get.assert_not_called()

    def test_contract_change(self):
        self.gold.volume_min = 0.02
        report = self.adapter.probe()
        self.assertFalse(report["gold"]["lot_001"])
        self.assertEqual(report["reference_mismatches"], ["volume_min"])
        self.api.order_calc_margin.assert_not_called()

    def test_visible_aliases(self):
        names = m.mapping([self.gold])
        for alias in ("GOLD", "XAU/USD", "XAUUSD"):
            self.assertEqual(names[alias], "GOLD")
        self.gold.visible = False
        self.assertFalse(m.mapping([self.gold]))
        self.assertFalse(m.volume_ok(self.gold, 0.0105))

    @patch.object(m.subprocess,"run")
    def test_chart_title(self,run):
        cfg = self.adapter.config
        base = "123 - demo: Demo Account - Hedge - XM Global Limited"
        run.return_value.returncode = 0
        def check(title):
            run.return_value.stdout = m.json.dumps(dict(Path=cfg["terminal"],MainWindowTitle=title,Id=7))
            return m.running_demo(cfg)
        for suffix in (""," - GBPUSD,H1"," - NZDJPY,M15"):
            self.assertEqual(check(base+suffix),7)
        for title in (base+" - arbitrary",base.replace("123","456"),base.replace("Demo","Real"),
                      base.replace("demo","other"),base.replace("Hedge","Netting")):
            with self.assertRaises(m.Blocked):
                check(title+" - GBPUSD,H1")

