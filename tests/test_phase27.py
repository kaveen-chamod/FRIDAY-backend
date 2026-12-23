import asyncio
from types import SimpleNamespace as Obj
from unittest import TestCase, IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, patch
from app.runtime_support import run_step, worker_state
from app.text_provider import TextTurn, schema
from google.genai import types


class Reliability(IsolatedAsyncioTestCase):
    async def test_isolation(self):
        from app.scheduler import SchedulerService
        worker=SchedulerService(task_store=MagicMock())
        worker._due_reminders=AsyncMock(side_effect=[OSError(),[]])
        worker.check_due_scheduled_calls=AsyncMock()
        worker.check_due_automated_tasks=AsyncMock()
        task=asyncio.current_task()
        await worker.check_due_tasks()
        self.assertEqual(worker_state(worker,task),"degraded")
        worker.check_due_automated_tasks.assert_awaited_once()
        worker.check_due_scheduled_calls.assert_awaited_once()
        await worker.check_due_tasks()
        self.assertEqual(worker_state(worker,task),"running")

    async def test_recovery(self):
        from app.runtime_support import supervise
        worker=Obj(_running=True)
        attempts=[]
        async def loop():
            attempts.append(1)
            if len(attempts)==1:
                raise OSError()
            worker._running=False
        with patch("app.runtime_support.asyncio.sleep",new_callable=AsyncMock) as delay:
            await supervise(worker,loop)
            delay.assert_awaited_once_with(2)
        self.assertEqual(len(attempts),2)

    async def test_cancel(self):
        with self.assertRaises(asyncio.CancelledError):
            await run_step(Obj(),"test",AsyncMock(side_effect=asyncio.CancelledError()))


class Provider(TestCase):
    def test_no_key(self):
        from app.agent import FridayAgent
        with patch("app.agent._api_key",return_value=""),patch("app.agent.genai.Client") as init:
            agent=FridayAgent(MagicMock())
            self.assertIsNone(agent.client)
            init.assert_not_called()
            with patch("app.text_provider.get_active_provider",return_value="gemini"):
                self.assertIn("not configured",agent._chat_sync_inner("a","hello"))

    def test_schema(self):
        self.assertEqual(schema({"type":"OBJECT","properties":{"a":{"type":"STRING"}}})["properties"]["a"]["type"],"string")

    def test_providers(self):
        for provider,kind in [("openai","OpenAI"),("anthropic","Anthropic")]:
            module=MagicMock()
            client=getattr(module,kind).return_value.__enter__.return_value
            tool=types.FunctionDeclaration(name="weather",description="current weather",parameters={"type":"OBJECT"})
            with patch.dict("sys.modules",{provider:module}),patch("app.text_provider.get_provider_api_key",return_value="fake"),patch("app.text_provider._model",return_value="mock"):
                turn=TextTurn(provider,[tool],"test",[types.Content(role="user",parts=[types.Part(text="weather")])])
                call=Obj(type="function_call" if provider=="openai" else "tool_use",name="weather",
                         input={},arguments="{}",id="id1",call_id="id1")
                create=client.responses.create if provider=="openai" else client.messages.create
                create.side_effect=[Obj(output=[call],content=[call],output_text=""),
                                    Obj(output=[],output_text="done",content=[Obj(type="text",text="done")])]
                answer=turn.generate([])
                self.assertEqual(answer.candidates[0].content.parts[0].function_call.name,"weather")
                result=types.Part(function_response=types.FunctionResponse(name="weather",response={"result":"rain"}))
                self.assertEqual(turn.generate([types.Content(role="user",parts=[result])]).text,"done")
                self.assertIn("rain",str(turn.messages))

    def test_unlisted(self):
        from app.text_provider import unpack
        with self.assertRaises(ValueError):
            unpack("not_registered",{},set())
