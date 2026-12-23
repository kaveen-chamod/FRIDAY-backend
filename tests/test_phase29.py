import unittest
from types import SimpleNamespace as Obj
from unittest.mock import patch,Mock
from app.conversation import Dialogue,verified_answer,failure,language
from app.agent import FridayAgent


class Natural(unittest.TestCase):
    def setUp(self):
        self.agent=Obj(_tool_declarations=lambda:[Obj(name="reminder")],client=None)
        self.dialogue=Dialogue()
        self.t=0

    def ask(self,t,s="a"):
        return self.dialogue.reply(self.agent,s,t,lambda:self.t)

    def test_languages(self):
        self.assertEqual(language("ඇයි"),"si")
        self.assertEqual(language("oyata monawada karanna puluwan"),"sg")
        self.assertEqual(language("show skills"),"en")
        self.assertIn("I can",self.ask("What can you do?"))
        self.assertIn("මට",self.ask("සිංහලෙන් කියන්න"))
        self.assertIn("Mata",self.ask("singlish"))
        self.assertIn("මට",self.ask("කෙටියෙන් කියන්න"))

    @patch("app.live_capabilities.owner",return_value=True)
    def test_refresh(self,_):
        self.agent._runtime_state=Obj(telegram=Obj(running=True))
        self.assertIn("running",self.ask("telegram status"))
        self.agent._runtime_state.telegram.running=False
        self.assertIn("stopped",self.ask("check again"))
        self.assertIn("නැවතිලා",self.ask("ඇයි ඒ"))
        self.assertIsNone(self.ask("again","other"))
        self.t=601
        self.assertIsNone(self.ask("check again"))

    def test_nonaction(self):
        self.ask("show skills")
        self.assertIsNone(self.ask("send a message"))
        self.assertIsNone(self.ask("again"))
        self.assertIsNone(self.ask("yes"))

    def test_false_claim(self):
        for evidence in ([],[("email","returned data")],[("email","failed")]):
            self.assertNotIn("I sent",verified_answer("email","I sent the message",evidence))
        self.assertIn("pending",verified_answer("send","I sent it",[("email","pending")]))
        self.assertEqual("I sent it",verified_answer("send","I sent it",[("email","reported success")]))
        self.assertIn("තහවුරු",verified_answer("ඉවරද","මම යැව්වා",[]))
        self.assertIn("kalin",failure("eka karanna","test",True))

    def test_real_route(self):
        agent=object.__new__(FridayAgent)
        agent._tool_declarations=lambda:[Obj(name="reminder")]
        agent._chat_sync_inner=Mock(side_effect=AssertionError("No provider needed"))
        self.assertIn("set reminders",agent._chat_sync("a","What can you do?"))
        self.assertIn("මට",agent._chat_sync("a","sinhalen"))
