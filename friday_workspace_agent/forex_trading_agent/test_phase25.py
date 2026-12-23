"""Conversation fixtures only, no external services or order execution."""
from datetime import datetime,timezone
from pathlib import Path
import json,os,sqlite3,tempfile,unittest
from unittest.mock import patch,Mock
if __package__:
    from . import friday_forex as fx,group_chat as chat,forex_dialogue as dlg
else:
    import friday_forex as fx,group_chat as chat,forex_dialogue as dlg


class Dialogue(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)/"reports"
        self.root.mkdir()
        self.now=datetime(2026,12,18,2,22,tzinfo=timezone.utc)
        self.enterContext(patch.dict(os.environ,FOREX_AI_ENABLED="false",FOREX_DEMO_LOT="0.01"))
        self.provider=Mock()
        self.provider.models.return_value=["offline"]
        self.enterContext(patch.object(chat.ai,"friday_provider",return_value=self.provider))
        for name,sql in (("channel","CREATE TABLE inbox(seq,mid,at)"),
                         ("demo_signals","CREATE TABLE setups(root,signature,state);CREATE TABLE replay_log(seq,source_row);CREATE TABLE watches(root,data,signal,done,status)")):
            self.sql(name,sql)
        self.insert(1,4541,3705)
        (self.root.parent/"mt5.local.json").write_text(json.dumps(dict(login_sha256="test")))
        self.market()

    def market(self,block=None):
        at=self.now.isoformat()
        data=dict(read_utc=at,connected=True,demo=True,hedging=True,account_currency="USD",
                  calibration=dict(block=block,utc_correction_seconds=0),reconciliation=dict(block=None),
                  quotes=dict(GOLD=dict(eligible=True,timing=dict(normalized_utc=at),
                    spec=dict(volume_min=.01,volume_max=50,volume_step=.001,trade_tick_size=.01,
                              trade_tick_value_loss=1,trade_tick_value_profit=1))))
        (self.root/"market.live.json").write_text(json.dumps(data))

    def sql(self,name,script):
        db=sqlite3.connect(self.root/(name+".sqlite3"))
        try:
            db.executescript(script)
            db.commit()
        finally:
            db.close()

    def insert(self,i,mid,price):
        self.sql("channel",f"INSERT INTO inbox VALUES({i},{mid},'2026-12-18T02:09:10+00:00')")
        self.sql("demo_signals",f"""INSERT INTO replay_log VALUES({i},{i});
            INSERT INTO setups VALUES({i},'["XAUUSD","SELL","{price}","3712","3720","3700","3695","3600"]','waiting')""")

    def ask(self,text,who=7,group=False):
        return fx.route(self.root,text,"unit",who,now=self.now,group=group,read_only=True)

    def test_real_questions(self):
        self.assertIn("4541",self.ask("Signal ekak awilla neda"))
        for q in ("Activate mssg ekk ekka signal ekk awot mokada karanne mata pahadili karanna",
                  "Activated kiyala mssg ekk ekka signal ekk awot mokada karanne mata pahadili karanna"):
            self.assertIn("Hybrid Reversal",self.ask(q))
        self.assertIn("3705",self.ask("Mata signal eka danna"))
        self.assertIn("XM Global",self.ask("Mokadda broker eka"))
        self.assertIn("GOLD",self.ask("Waiting signal eka mona currency ekakda"))
        self.assertIn("3720",self.ask("SL eka?"))
        self.assertIn("3700",self.ask("TP1 eka?"))
        self.assertIn("WAITING",self.ask("Eka activate unada?"))
        self.provider.generate.assert_not_called()

    def test_english_and_sinhala(self):
        self.assertIn("Ask",self.ask("What happens when a signal is activated?"))
        self.assertIn("GOLD",self.ask("අන්තිම සිග්නල් එක පෙන්වන්න"))
        self.assertIn("3705",self.ask("What is its entry?"))
        self.assertIn("GOLD",self.ask("Which currency is the waiting signal?"))

    def test_scope(self):
        self.ask("Latest signal?")
        self.assertIsNone(self.ask("SL eka?",8))
        self.assertIsNone(dlg.recall((str(self.root),(7,"unit",True)),fx.time.monotonic()))
        self.assertIn("3720",self.ask("SL eka?"))
        with patch.object(fx.time,"monotonic",return_value=fx.time.monotonic()+601):
            self.assertIsNone(self.ask("SL eka?"))

    def test_context_and_ambiguity(self):
        self.ask("latest signal")
        self.insert(2,4542,3706)
        self.assertIn("3705",self.ask("Eke entry eka?"))
        self.assertIn("Which signal",self.ask("waiting signal currency?"))
        self.assertIn("3706",self.ask("signal #4542"))
        self.assertIn("3706",self.ask("entry eka?"))
        self.assertNotIn("3706",self.ask("signal #9999"))

    def test_reports_only(self):
        with patch.object(fx.owner_plans,"draft") as draft:
            self.ask("GOLD buy entry 3700 SL 3690 TP1 3710")
            draft.assert_not_called()

    def test_estimate(self):
        self.ask("latest signal")
        answer=self.ask("Eke SL hit unot mata kochchara loss weida?")
        self.assertIn("8.00–15.00",answer)
        self.assertIn("5.00–12.00",answer)
        self.market("clock_unverified")
        self.assertNotIn("15.00",self.ask("potential profit?"))

    def test_waiting_keeps_original_size(self):
        self.sql("dashboard-lots","""CREATE TABLE changes(id,account,lot,after_seq,effective,previous);
                    INSERT INTO changes VALUES(1,'test','0.10',1,0,'0.01')""")
        self.ask("Latest signal?")
        self.assertIn("0.01",self.ask("potential profit?"))

    def test_wrong_reference_does_not_leak_last_setup(self):
        self.ask("Latest signal?")
        self.assertIn("No matching",self.ask("#9999"))
        self.assertIsNone(self.ask("SL eka?"))

    def test_ambiguous_selection_and_followup(self):
        self.insert(2,4542,3706)
        self.assertIn("Which signal",self.ask("waiting signal currency?"))
        self.assertIn("3705",self.ask("#4541"))
        self.assertIn("3705",self.ask("entry eka?"))

    def test_group_context_not_shared_with_dashboard(self):
        self.assertIn("4541",self.ask("Latest signal?",group=True))
        self.assertIn("3720",self.ask("SL eka?",group=True))
        self.assertIsNone(self.ask("SL eka?"))

    def test_refuse_stale_quote_for_estimate(self):
        self.ask("Latest signal?")
        from datetime import timedelta
        self.now+=timedelta(seconds=6)
        self.assertIn("unavailable",self.ask("potential profit?"))

    def test_offline_classifier_is_bounded(self):
        self.provider.generate.return_value='{"topic":"latest","answer":"USD 99999"}'
        with patch.dict(os.environ,FOREX_AI_ENABLED="true",FOREX_CHAT_MAX_REQUESTS_PER_HOUR="1"):
            answer=self.ask("forex signal breakdown please")
            self.assertIn("4541",answer)
            self.assertNotIn("99999",answer)
            self.ask("forex signal breakdown please")
            self.provider.generate.assert_called_once()
            self.assertIn("4541",self.ask("latest signal"))
        self.assertTrue((self.root/"conversation-usage.sqlite3").exists())

    def test_reject_action_tool(self):
        self.provider.generate.return_value='{"topic":"draft","answer":"sold"}'
        with patch.dict(os.environ,FOREX_AI_ENABLED="true"),patch.object(fx.owner_plans,"draft") as draft:
            self.assertNotIn("sold",self.ask("forex signal breakdown please"))
            draft.assert_not_called()

    def test_missing_archive(self):
        (self.root/"channel.sqlite3").unlink()
        self.assertIn("unavailable",self.ask("latest signal"))
        self.assertFalse((self.root/"channel.sqlite3").exists())
