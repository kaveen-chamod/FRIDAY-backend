from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as Obj
from unittest import TestCase
from unittest.mock import Mock,patch
from google.genai import types

from app import reasoning as r, private_memory as pm
from app.decision_matrix import Comparison, EXAMPLE
from app.agent import FridayAgent
from memory.private_context import Vault


class Matrix(TestCase):
    def setUp(self):
        self.t=0
        self.advisor=r.Advisor(lambda:self.t)

    def ask(self,text,key="a"):
        return self.advisor.prepare(key,text)[1]

    def test_ranking(self):
        answer=self.ask(EXAMPLE)
        for part in ["B leads A","8.20","7.80","battery","speed"]:
            self.assertIn(part,answer)
        self.assertIn("9×60",self.ask("why"))
        self.assertIn("A leads B",self.ask("recalculate | speed=90, battery=10"))
        self.assertIn("B leads A",self.ask("rescore | B: 10,10"))

    def test_missing(self):
        answer=self.ask(EXAMPLE.replace("9,6","9,?"))
        self.assertIn("5.40–9.40",answer)
        self.assertIn("Missing",answer)
        self.assertNotIn("leads",answer)
        self.assertIn("A leads B",self.ask("rescore | A: 9,9"))

    def test_hard_requirement(self):
        answer=self.ask(EXAMPLE.replace("speed=60","speed=60/8"))
        self.assertIn("A alone",answer)
        self.assertIn("B ×",answer)
        self.assertIn("No option",self.ask(EXAMPLE.replace("speed=60","speed=60/10")))

    def test_keep_minima(self):
        self.ask(EXAMPLE.replace("speed=60","speed=60/8"))
        self.assertIn("speed=60/8",self.ask("what if battery matters more"))
        self.assertIn("A alone",self.ask("recalculate | speed=10, battery=90"))
        self.assertIn("B leads A",self.ask("recalculate | speed=10/0, battery=90"))

    def test_tie(self):
        self.assertIn("Tie",self.ask("compare | speed=2 | A: 8 | B: 8"))

    def test_invalid(self):
        for change in ("-1","NaN","1e10","0","100.1"):
            with self.assertRaises(ValueError):
                Comparison.parse(EXAMPLE.replace("60",change))
        for pair in (("9,6","11,6"),("A:","B:"),("battery","Speed"),("9,6","9")):
            with self.assertRaises(ValueError):
                Comparison.parse(EXAMPLE.replace(*pair))

    def test_scope(self):
        self.ask(EXAMPLE)
        self.assertIsNone(self.ask("why","b"))
        self.t=601
        self.assertIsNone(self.ask("why"))
        self.ask(EXAMPLE)
        self.ask("another topic")
        self.assertIsNone(self.ask("why"))

    def test_languages(self):
        self.assertIn("තෝරනවා",self.ask(EXAMPLE.replace("compare","සසඳන්න")))
        self.assertIn("hondai",self.ask(EXAMPLE.replace("compare","sasandanna")))
        self.assertIn("options",self.ask("compare","new"))

    def test_memory(self):
        with TemporaryDirectory() as root:
            store=Vault(Path(root))
            saved=store.apply("add",kind="preference",label="laptop",value="speed=60,battery=40")
            q="compare | M1.1 | A: 9,6 | B: 7,10"
            self.assertTrue(pm.command(q))
            self.assertFalse(pm.command(EXAMPLE))
            self.assertIn("B leads A",pm.answer(q,"a",store=store))
            store.apply("correct",ref=saved["ref"],value="send a message")
            self.assertNotIn("leads",pm.answer(q,"a",store=store))
            self.assertNotIn("send a message",pm.answer(q.replace("1.1","1.2"),"a",store=store))

    def test_no_external(self):
        agent=object.__new__(FridayAgent)
        agent._chat_sync_inner=Mock(side_effect=AssertionError("unexpected model request"))
        self.assertIn("B leads A",agent._chat_sync("x",EXAMPLE))
        self.assertIn("8.20",agent._chat_sync("x","why"))


class Advice(TestCase):
    def test_intents(self):
        for text,tag in [("Should I create a tool?","review"),("give me an implementation plan","plan"),
                         ("සැලැස්ම හදන්න","plan"),("meka gana mokada hithanne","review"),
                         ("compare X vs Y","compare"),("send a message",None),("hi",None)]:
            self.assertEqual(r.classify(text),tag,text)

    def test_evidence(self):
        self.assertNotIn("winner",r.evidence_check("compare","compare x","winner",[("web_search","failed")]))
        self.assertIn("haven't verified",r.evidence_check("compare","latest","a",[]))
        self.assertEqual(r.evidence_check(None,"latest","a",[]),"a")

    def test_allowlist(self):
        items=[Obj(name="web_search"),Obj(name="send_message"),Obj(name="forex_report")]
        self.assertEqual(r.allowed_tools("review","should I send it?",items),[])
        self.assertEqual(r.allowed_tools("compare","compare today's prices",items),items[:1])
        self.assertEqual(r.allowed_tools(None,"send it",items),items)

    def test_turn_not_replayed(self):
        agent=object.__new__(FridayAgent)
        agent._chat_sync=Mock(side_effect=TypeError("after action"))
        with self.assertRaises(TypeError):
            agent._chat_sync_compat("x","test")
        agent._chat_sync.assert_called_once()

    def test_model_cannot_execute_advice(self):
        agent=object.__new__(FridayAgent)
        agent.bridge=Mock()
        agent._history={}
        agent._system_instruction=lambda:"test"
        agent._tool_declarations=lambda:[types.FunctionDeclaration(name="send_message",description="Test")]
        agent.model="fake"
        agent.client=Mock()
        agent._dispatch=Mock()
        agent.record_chat_turn=Mock()
        call=types.Part(function_call={"name":"send_message","args":{}})
        response=Obj(text="",candidates=[Obj(content=types.Content(role="model",parts=[call]))])
        agent.client.models.generate_content.side_effect=[response,Obj(text="I sent it",candidates=[])]
        with patch("app.text_provider.get_active_provider",return_value="gemini"):
            result=agent._chat_sync("a","Should I send this?")
        agent._dispatch.assert_not_called()
        self.assertNotIn("I sent it",result)
        config=agent.client.models.generate_content.call_args.kwargs["config"]
        self.assertIn("advice-only",config.system_instruction)
        self.assertFalse(config.tools)
