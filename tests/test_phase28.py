import unittest
from types import SimpleNamespace as Obj
from unittest.mock import patch,Mock
from app import live_capabilities as live


class Live(unittest.TestCase):
    def setUp(self):
        self.agent=Obj(_tool_declarations=Mock(return_value=[Obj(name="weather_report"),Obj(name="forex_report")]),
                       _runtime_state=Obj(telegram=Obj(running=True)),client=None)

    def test_skills(self):
        for q in ["What can you do?", "Friday oyata monawada karanna puluwan","ඔයාට මොනවද කරන්න පුළුවන්"]:
            self.assertEqual(live.intent(q),"skills",q)
        self.assertIsNone(live.intent("open telegram"))
        self.assertIsNone(live.intent("telegram status and send a message"))

    @patch("app.live_capabilities.owner",return_value=False)
    def test_guest(self,_):
        self.assertNotIn("services",live.inspect(self.agent))
        self.assertEqual(live.for_prompt(self.agent),"")

    @patch("app.live_capabilities.owner",return_value=True)
    def test_current(self,_):
        self.assertEqual(live.lookup(self.agent,"Telegram status")["services"],{"Telegram":"running"})
        self.agent._runtime_state.telegram.running=False
        self.assertEqual(live.lookup(self.agent,"telegram wada neda")["services"],{"Telegram":"stopped"})
        self.assertEqual(live.inspect(self.agent)["services"]["Gemini"],"unconfigured")

    def test_reloaded(self):
        self.assertIn("Forex",live.inspect(self.agent)["skills"])
        self.agent._tool_declarations.return_value=[]
        self.assertNotIn("Forex",live.inspect(self.agent)["skills"])

    def test_evidence(self):
        for result,expected in [("Tool not permitted","failed"),("Queued","pending"),("Sent","reported success"),
                                ("","unverified"),("Battery 50%","returned data")]:
            self.assertEqual(live.tool_outcome(result),expected)
