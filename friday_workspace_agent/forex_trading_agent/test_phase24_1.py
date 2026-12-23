"""Simulate the MT5 Python binding that drops fractional datetime endpoints."""
from datetime import datetime, timezone, timedelta
from decimal import Decimal as D
from types import SimpleNamespace as Obj
from unittest import TestCase
if __package__:
    from . import reversal as rev
else:
    import reversal as rev


class TickBoundaries(TestCase):
    def setup_history(self,offset,ms,bid="3674.18",ask="3674.67"):
        start=1797568751000
        end=start+offset*1000+ms
        utc=datetime.fromtimestamp((start+ms)/1000,timezone.utc)
        q=Obj(milliseconds=end,raw=utc+timedelta(seconds=offset),normalized=utc)
        def tick(t,b,a):
            return dict(time_msc=t,bid=b,ask=a)
        self.rows=[tick(end-ms-120,"3673.80","3674.31"),tick(end,bid,ask),
                   tick(end+1,"3667","3667.50")]
        def fetch(symbol,lower,upper,flags):
            return [r for r in self.rows if int(lower.timestamp())*1000<=r["time_msc"]<=int(upper.timestamp())*1000]
        self.adapter=Obj(api=Obj(copy_ticks_range=fetch,COPY_TICKS_ALL=0),read=lambda fn,*args:fn(*args))
        self.snap=Obj(symbol="GOLD",quote=q,bid=D(bid),ask=D(ask))
        self.state={"start":start}
        self.setup=["XAUUSD","SELL","3674","3678","3686","3668"]

    def history(self):
        return rev.history(self.adapter,self.snap,self.state)

    def test_truncated_api_and_no_future_tick(self):
        for offset in (0,7200,10800):
            for ms in (0,1,148,488,839,999):
                with self.subTest(offset=offset,ms=ms):
                    self.setup_history(offset,ms)
                    points=self.history()
                    self.assertEqual(len(points),1)
                    self.assertEqual(rev.observe(self.state,self.setup,points),"zone")
                    self.assertEqual(self.state["msc"],self.snap.quote.milliseconds)
                    self.assertEqual(self.history(),[])

    def test_sell_bid_strict(self):
        self.setup_history(7200,148,"3673.99","3674.50")
        self.assertEqual(rev.observe(self.state,self.setup,self.history()),"profit_side")

    def test_buy_ask_strict(self):
        self.setup_history(7200,839,"3677.99","3678.01")
        self.setup[1:]=["BUY","3674","3678","3670","3686"]
        self.assertEqual(rev.observe(self.state,self.setup,self.history()),"profit_side")

    def test_missing_real_endpoint_still_rejected(self):
        self.setup_history(7200,839)
        self.rows.pop(1)
        with self.assertRaisesRegex(ValueError,"missing endpoints"):
            self.history()

    def test_offset_change_blocks_both_paths(self):
        self.setup_history(10800,839)
        self.state["offset"]=7200000
        with self.assertRaisesRegex(ValueError,"offset change"):
            self.history()
        with self.assertRaisesRegex(ValueError,"offset change"):
            rev.terminal_after_gap(self.adapter,self.snap,self.state,self.setup)

    def test_gap_never_moves_trade_cursor(self):
        self.setup_history(7200,839)
        anchor=self.snap.quote.milliseconds-5481
        self.rows[0]["time_msc"]=anchor
        self.state.update(msc=anchor,prices=["3673.80","3674.31"],start=anchor-7200000)
        with self.assertRaises(rev.HistoryGap):
            self.history()
        self.assertIsNone(rev.terminal_after_gap(self.adapter,self.snap,self.state,self.setup))
        self.assertEqual(self.state["msc"],anchor)
        self.assertNotIn("mode",self.state)
