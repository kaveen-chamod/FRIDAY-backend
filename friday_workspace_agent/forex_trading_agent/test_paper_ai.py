"""Synthetic end-to-end tests with an injected model and private temporary database."""
import json
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

if __package__:
    from .test_message_store import row, store, Analyzer, WAIT
    from .test_replay import BASE, stamp, tick, MANIFEST
    from .forex_ai import Advisor
    from .paper_service import PaperMonitor, tick_digest
else:
    from test_message_store import row, store, Analyzer, WAIT
    from test_replay import BASE, stamp, tick, MANIFEST
    from forex_ai import Advisor
    from paper_service import PaperMonitor, tick_digest


class PaperAdvice(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)/"channel.sqlite3"
        store.initialize(self.path,-123)
        self.worker = Analyzer(self.path)
        self.addCleanup(self.worker.close)
        self.paper = PaperMonitor(self.path)
        self.model = Mock()
        self.model.models.return_value = ["fixture"]
        self.now = BASE
        self.ai = Advisor(self.path,provider=lambda:self.model,clock=lambda:self.now)

    def prepare(self, text="Guys close this trade immediately", intent="CLOSE",
                confidence=.95, reply=1, ready=3, two=False, waiting=False, target="S1"):
        data = [row(1,WAIT,timestamp=stamp(0))]
        if two:
            data.append(row(11,WAIT,timestamp=stamp(0)))
            data.append(row(12,"ACTIVATED",timestamp=stamp(1),reply_to_message_id=11))
        data.append(row(2,"ACTIVATED",timestamp=stamp(5 if waiting else 1),reply_to_message_id=1))
        data.append(row(3,text,timestamp=stamp(2),reply_to_message_id=reply,
                        capture="live_post",received_utc=stamp(2.1)))
        store.append(self.path,-123,data)
        self.worker.update(BASE)
        self.model.generate.return_value=json.dumps(dict(intent=intent,target=target,confidence=confidence))
        self.now = BASE+timedelta(seconds=ready)

    def evaluate(self, ticks=None, trusted=True):
        if ticks is None:
            ticks=[tick(0),tick(3,102),tick(4,103),tick(6,105)]
        prices,manifest = self.paper.inputs
        if not prices.exists():
            prices.write_text("\n".join(json.dumps(t.row) for t in ticks))
            manifest.write_text(json.dumps(dict(MANIFEST,ticks_sha256=tick_digest(ticks),verified_utc=trusted)))
        self.paper.update(self.worker.high)
        return json.loads(self.paper.output.read_text())

    def test_baseline_and_delayed_close(self):
        self.prepare()
        self.assertEqual(self.evaluate()["ai_paper"]["applied"],0)
        self.assertEqual(self.ai.process(),"suggested")
        report=self.evaluate()
        self.assertEqual(report["results"][0]["reason"],"tp1")
        advice=report["ai_paper"]
        self.assertEqual(advice["applied"],1)
        self.assertEqual(advice["audit"][0]["utc"],stamp(4))
        self.assertEqual(advice["comparison"]["results"][0]["reason"],"close")
        self.assertFalse(report["execution_enabled"])
        self.assertEqual(self.worker.sim.report()["owner_review"],1)

    def test_two_positions(self):
        self.prepare(two=True)
        self.ai.process()
        report=self.evaluate()
        self.assertEqual(report["simulated_trades"],2)
        self.assertEqual(report["ai_paper"]["applied"],1)
        self.assertEqual(report["ai_paper"]["audit"][0]["target_row"],1)

    def test_wrong_position(self):
        self.prepare(two=True,target="S2")
        self.ai.process()
        self.assertEqual(self.evaluate()["ai_paper"]["checks"]["unverified_link"],1)

    def test_low_score(self):
        self.prepare(confidence=.89)
        self.ai.process()
        self.assertEqual(self.evaluate()["ai_paper"]["checks"],{"low_confidence":1})

    def test_conditional(self):
        self.prepare("small accounts close this trade now")
        self.ai.process()
        self.assertEqual(self.evaluate()["ai_paper"]["checks"],{"uncorroborated":1})

    def test_no_reply(self):
        self.prepare(reply=None)
        self.ai.process()
        self.assertEqual(self.evaluate()["ai_paper"]["applied"],0)

    def test_no_ticks(self):
        self.prepare()
        self.ai.process()
        self.paper.update(self.worker.high)
        report=json.loads(self.paper.output.read_text())
        self.assertEqual(report["status"],"waiting_for_verified_ticks")
        self.assertEqual(report["ai_paper"]["applied"],0)

    def test_unverified(self):
        self.prepare()
        self.ai.process()
        self.assertEqual(self.evaluate(trusted=False)["status"],"unverified_market")

    def test_expired(self):
        self.prepare(ready=33)
        self.ai.process()
        self.assertEqual(self.evaluate()["ai_paper"]["checks"],{"late_or_inconsistent":1})

    def test_be(self):
        self.prepare("SL eka entry ekata daganna","BREAK_EVEN")
        self.ai.process()
        r=self.evaluate([tick(0),tick(4,103),tick(5,101)])
        self.assertEqual(r["ai_paper"]["comparison"]["break_even"],1)

    def test_cancel_waiting(self):
        self.prepare("me trade eka ganna epa","CANCEL",waiting=True)
        self.ai.process()
        r=self.evaluate([tick(0),tick(4,100),tick(6,105)])
        self.assertEqual(r["simulated_trades"],1)
        self.assertEqual(r["ai_paper"]["comparison"]["simulated_trades"],0)

    def test_tp_priority(self):
        self.prepare()
        self.ai.process()
        r=self.evaluate([tick(0),tick(4,105)])
        self.assertEqual(r["ai_paper"]["applied"],0)

    def test_late_reply_does_not_backdate(self):
        self.prepare(ready=7)
        self.ai.process()
        self.assertEqual(self.evaluate()["ai_paper"]["checks"]["pending"],1)

    def test_high_risk_waiting(self):
        self.prepare("this trade is very risky","HIGH_RISK",waiting=True)
        self.ai.process()
        report=self.evaluate([tick(0),tick(4,100),tick(6,105)])
        self.assertEqual(report["ai_paper"]["checks"]["high_risk"],1)
        self.assertEqual(report["ai_paper"]["comparison"]["simulated_trades"],0)

    def test_advisory_only(self):
        self.prepare("change sl now please","CHANGE_SL")
        self.ai.process()
        self.assertEqual(self.evaluate()["ai_paper"]["checks"],{"advisory_only":1})

    def test_wide_spread(self):
        self.prepare()
        self.ai.process()
        wide = tick(4,102)
        wide.row["ask"]=104
        report=self.evaluate([tick(0),wide])
        self.assertEqual(report["ai_paper"]["checks"]["invalid_quote"],1)

    def test_close_at_entry(self):
        self.prepare("entry ekedi close karanna","CLOSE_AT_ENTRY")
        self.ai.process()
        report=self.evaluate([tick(0),tick(4,100),tick(5,101)])
        self.assertEqual(report["ai_paper"]["checks"]["exit_at_entry_requested"],1)

    def test_edited_instruction(self):
        self.prepare()
        self.ai.process()
        store.append(self.path,-123,[row(3,"hold",timestamp=stamp(2),edited_at=stamp(3))])
        self.worker.update(self.now)
        self.assertEqual(self.evaluate()["ai_paper"]["applied"],0)

    def test_changed_context(self):
        self.prepare()
        self.ai.process()
        with store.connection(self.path) as db:
            db.execute("UPDATE ai_advice SET digest='invalid'")
        self.assertEqual(self.evaluate()["ai_paper"]["checks"],{"context_changed":1})
