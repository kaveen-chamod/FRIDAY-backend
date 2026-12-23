import sqlite3
import unittest
from types import SimpleNamespace as NS
from pathlib import Path
from unittest.mock import patch
if __package__:
    from . import test_live as t
else:
    import test_live as t


class Dynamic(unittest.TestCase):
    def setUp(self):
        f = t.fixture.ReadOnlyTests()
        f.setUp()
        self.api = f.api
        self.feed = t.feed.Feed(f.api,f.adapter.config,f.guard)
        self.feed.setup({})
        self.feed.continuous = True
        self.feed.demand = {"NZDJPY"}
        self.api.SYMBOL_TRADE_MODE_FULL = 1
        self.api.SYMBOL_CALC_MODE_FOREX = 0
        self.pair = NS(name="NZDJPY",currency_base="NZD",currency_profit="JPY",
                       visible=False,custom=False,trade_mode=1,trade_calc_mode=0)

    def test_hidden(self):
        visible = NS(**(vars(self.pair)|dict(visible=True)))
        self.api.symbols_get.return_value = [visible]
        self.assertEqual(self.feed.subscribe([self.pair]),[visible])
        self.api.symbol_select.assert_called_once_with("NZDJPY",True)
        self.assertEqual(self.feed.symbol_status["NZDJPY"],"selected")
        self.assertFalse(self.feed.ready)

    def test_refuse(self):
        p = self.pair
        self.feed.subscribe([p,p])
        for change in [dict(custom=True),dict(visible=True),dict(currency_profit="USD"),
                       dict(trade_mode=0),dict(name="NZDJPY#")]:
            self.feed.subscribe([NS(**(vars(p)|change))])
        self.feed.continuous = False
        self.feed.subscribe([p])
        self.api.symbol_select.assert_not_called()

    def test_retry(self):
        self.api.symbol_select.return_value = False
        for _ in range(2):
            self.feed.subscribe([self.pair])
        self.api.symbol_select.assert_called_once()

    def test_xm_gold_usd_contract(self):
        self.feed.demand = {"GOLD"}
        gold = NS(name="GOLD",currency_base="USD",currency_profit="USD",currency_margin="USD",
                  visible=True,custom=False,trade_mode=1,trade_calc_mode=4,
                  trade_contract_size=100,description="GOLD")
        self.feed.subscribe([gold])
        self.assertEqual(self.feed.symbol_status["GOLD"],"unsupported_or_ambiguous")
        self.feed.config["server"] = "XMGlobal-MT5 10"
        self.feed.subscribe([gold])
        self.assertEqual(self.feed.symbol_status["GOLD"],"visible")
        for change in [dict(trade_contract_size=1),dict(currency_profit="EUR"),
                       dict(description="OTHER"),dict(trade_calc_mode=0)]:
            self.feed.subscribe([NS(**(vars(gold)|change))])
            self.assertEqual(self.feed.symbol_status["GOLD"],"unsupported_or_ambiguous")
        self.api.symbol_select.assert_not_called()

    def test_wrong_login(self):
        self.api.account_info.return_value.login = 555
        with self.assertRaises(t.feed.Blocked):
            self.feed.subscribe([self.pair])
        self.api.symbol_select.assert_not_called()

    @patch.dict("os.environ",FRIDAY_TELEGRAM_OWNER_ID="")
    def test_demand(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript("""CREATE TABLE setups(root,signature,state);
            CREATE TABLE watches(root,status,done);
            INSERT INTO setups VALUES(1,'["XAU/USD"]','waiting'),(2,'["NZDJPY"]','active'),
                (3,'["EURJPY"]','active'),(4,'["EURUSD"]','active');
            INSERT INTO watches VALUES(2,'waiting_quote',0),(3,'owner_review',0),(4,'tp1_hit',1);""")
        signals = NS(sim=NS(db=db),folder=Path("."))
        self.assertEqual(self.feed.subscriptions(signals),{"GOLD","NZDJPY"})
