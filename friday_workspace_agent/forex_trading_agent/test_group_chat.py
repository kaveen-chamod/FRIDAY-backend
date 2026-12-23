import json
import os
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

if __package__:
    from . import group_chat as chat, message_store
else:
    import group_chat as chat
    import message_store


class Questions(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.history = self.root/"channel.sqlite3"
        message_store.initialize(self.history,-123)
        self.now = datetime(2026,12,16,19,tzinfo=timezone.utc)
        self.enterContext(patch.dict(os.environ,FOREX_AI_ENABLED="true"))
        self.provider = Mock()
        self.provider.models.return_value = ["fake"]
        self.enterContext(patch.object(chat.ai,"friday_provider",return_value=self.provider))
        report = dict(generated_utc=self.now.isoformat(), day_colombo="2026-12-17",
                      total=dict(net_usd=3.25,closed=2,wins=1,losses=1,break_even=0,win_rate_pct=50),
                      exposure_usd=2.5,open_positions=[dict(symbol="GOLD",side="BUY",
                      remaining=.01,entry=100,sl=95,tp=105)])
        (self.root/"demo-latest.json").write_text(json.dumps(report))
        market = dict(read_utc=self.now.isoformat(),connected=True,demo=True,execution_enabled=True,
                      signal_watches=[dict(symbol="EURJPY",side="SELL",status="stop_side",done=False)])
        (self.root/"market.live.json").write_text(json.dumps(market))

    def ask(self,text):
        return chat.answer(self.history,text,self.now)

    def test_languages(self):
        for q, label in (("අද ලාභය කීයද?","අද"),("ada profit eka kohomada","Ada"),
                         ("How much profit today?","Today")):
            result = self.ask(q)
            self.assertIn(label,result)
            self.assertIn("+3.25",result)
        self.provider.generate.assert_not_called()

    def test_local_status(self):
        for q, expected in (("dan open trades monawada","GOLD BUY"),("අවදානම කීයද","2.50"),
                            ("MT5 connected?","ON"),("signals monawada","EURJPY SELL")):
            self.assertIn(expected,self.ask(q))
        self.provider.generate.assert_not_called()

    def test_stale_and_midnight(self):
        self.now = datetime(2026,12,17,19,tzinfo=timezone.utc)
        self.assertIn("unavailable",self.ask("profit today"))
        self.assertIn("unavailable",self.ask("positions"))
        self.assertIn("unavailable",self.ask("mt5 status"))

    def test_concept(self):
        self.provider.generate.return_value = json.dumps(dict(topic="concept",answer="Pip ekak kiyanne price unit ekak."))
        self.assertIn("Pip ekak",self.ask("pip ekak kiyanne mokakda"))
        payload = self.provider.generate.call_args.args[1]
        self.assertEqual(set(json.loads(payload)),{"question","language"})
        self.assertEqual(json.loads(payload)["language"],"Singlish")

    def test_numbers_come_from_local_report(self):
        self.provider.generate.return_value = '{"topic":"today","answer":"USD 999"}'
        result = self.ask("How much did we make?")
        self.assertNotIn("999",result)
        self.assertIn("+3.25",result)

    def test_no_action_or_secrets(self):
        for q in ("buy GOLD","cancel trade","api key abc","https://example.org","yesterday profit"):
            self.assertIn("/forex_help",self.ask(q))
        self.provider.generate.assert_not_called()

    def test_quota_and_malformed(self):
        self.provider.generate.return_value = '{"topic":"execute","answer":"ok"}'
        with patch.dict(os.environ,FOREX_AI_MAX_REQUESTS_PER_HOUR="1"):
            self.assertIn("/forex_help",self.ask("What is a pip?"))
            self.assertIn("/forex_help",self.ask("What is leverage?"))
            self.assertIn("+3.25",self.ask("today profit"))
        self.provider.generate.assert_called_once()

