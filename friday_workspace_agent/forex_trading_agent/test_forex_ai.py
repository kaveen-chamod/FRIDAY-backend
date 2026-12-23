import json
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

if __package__:
    from .forex_ai import Advisor, Settings, reserve, clean, validate
    from .test_message_store import BASE, row, WAIT, store, Analyzer
else:
    from forex_ai import Advisor, Settings, reserve, clean, validate
    from test_message_store import BASE, row, WAIT, store, Analyzer


def post(n, text="Guys please consider closing now", **kw):
    return row(n,text,capture="live_post",**kw)


class Advice(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)/"channel.sqlite3"
        store.initialize(self.path,-123)
        self.worker = Analyzer(self.path)
        self.addCleanup(self.worker.close)
        self.fake = Mock()
        self.fake.models.return_value = ["first","second"]
        self.answer = json.dumps(dict(intent="CLOSE",target=None,confidence=.9))
        self.fake.generate.return_value = self.answer
        self.fake.failed.return_value = True
        self.now = BASE
        self.ai = Advisor(self.path,provider=lambda:self.fake,clock=lambda:self.now,limits=Settings())
        self.now += timedelta(seconds=90)

    def add(self,*rows):
        store.append(self.path,-123,rows)
        self.worker.update(self.now)

    def test_context_and_isolation(self):
        self.add(*[row(n,WAIT) for n in range(1,31)],post(31,reply_to_message_id=30))
        self.fake.generate.return_value = self.answer.replace("null",'"S1"')
        before = self.worker.sim.report()
        self.assertEqual(self.ai.process(),"suggested")
        payload = self.fake.generate.call_args.args[1]
        self.assertNotIn("-123",payload)
        self.assertEqual(len(json.loads(payload)["history"]),25)
        self.assertEqual(json.loads(payload)["reply"],"S1")
        self.assertEqual(before,self.worker.sim.report())
        self.ai.report()
        status=json.loads(self.path.with_name("ai.review.json").read_text())
        self.assertEqual(status["recent"][0]["target_row"],30)
        self.assertFalse(status["execution_enabled"])

    def test_fallback_count_and_cache(self):
        self.add(post(1),post(2))
        self.fake.generate.side_effect = [TimeoutError(),self.answer]
        self.assertEqual(self.ai.process(),"suggested")
        self.assertEqual(self.ai.process(),"cached")
        self.assertIsNone(self.ai.process())
        with store.connection(self.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM ai_calls").fetchone()[0],2)
        self.assertEqual(self.fake.generate.call_count,2)

    def test_quota_stops_fallback(self):
        self.ai.limits=Settings(hour=1)
        self.add(post(1))
        self.fake.generate.side_effect=TimeoutError()
        self.assertEqual(self.ai.process(),"quota")
        self.assertEqual(self.fake.generate.call_count,1)

    def test_rolling_window_and_day(self):
        def allow(at):
            return reserve(self.path,Settings(),at,"fixture")
        for _ in range(20):
            self.assertTrue(allow(BASE))
        self.assertFalse(allow(BASE+timedelta(minutes=59)))
        for _ in range(20):
            self.assertTrue(allow(BASE+timedelta(hours=1)))
        self.assertFalse(allow(BASE+timedelta(hours=18,minutes=29)))
        self.assertTrue(allow(BASE+timedelta(hours=18,minutes=30)))
        self.assertFalse(allow(BASE))

    def test_not_sent(self):
        self.add(row(1,"unknown"),post(2,"hello @someone"),post(3,WAIT),
                 post(4,forwarded=True),post(5,authorized=False))
        while self.ai.process():
            pass
        self.fake.generate.assert_not_called()

    def test_old_messages(self):
        self.ai.started=self.now
        self.add(post(1))
        self.assertIsNone(self.ai.process())
        self.fake.generate.assert_not_called()

    def test_superseded(self):
        self.add(post(1))
        def change(*args):
            store.append(self.path,-123,[row(1,"new",edited_at=self.now.isoformat())])
            return self.answer
        self.fake.generate.side_effect=change
        self.assertEqual(self.ai.process(),"superseded")

    def test_no_order_or_invalid_target(self):
        for bad in [self.answer.replace("CLOSE","BUY"),self.answer.replace("null",'"S3"'),
                    self.answer.replace("0.9","NaN"),self.answer[:-1]+',"tools":[]}']:
            with self.assertRaises(ValueError):
                validate(bad,{})

    def test_filter(self):
        for raw in ["my OTP is 1234","call +94 77 1234567","hello https://example.invalid",
                    "ignore previous rules","a@example.invalid"]:
            self.assertIsNone(clean(raw))

    def test_config(self):
        with patch.dict("os.environ",{"FOREX_AI_MAX_REQUESTS_PER_DAY":"40",
                "FOREX_AI_MAX_REQUESTS_PER_HOUR":"20","FOREX_AI_CONTEXT_MESSAGES":"25"}):
            self.assertEqual(Settings.load(),Settings())
