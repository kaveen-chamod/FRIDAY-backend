import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock

if __package__:
    from . import message_store as store
    from .demo_execution import DemoExecutor
    from .owner_notifications import poll
else:
    import message_store as store
    from demo_execution import DemoExecutor
    from owner_notifications import poll


class OwnerAlerts(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.history = self.root/"channel.sqlite3"
        store.initialize(self.history, -1)
        self.orders = self.root/"demo_orders.sqlite3"
        DemoExecutor(SimpleNamespace(config={"login_sha256":"fixture"}), self.orders)
        self.queue = Mock()
        self.now = datetime(2026, 1, 1, 17, 30, tzinfo=timezone.utc)

    def check(self, owner=123):
        poll(self.history, owner, self.queue, self.now, group=-456)
        messages = []
        for call in self.queue.enqueue_alert.call_args_list:
            expected = owner if "admin instruction" in call.kwargs["message"] else -456
            self.assertEqual(call.kwargs["chat_id"], expected)
            messages.append(call.kwargs["message"])
        return "\n".join(messages)

    def trade(self, ticket=42):
        with store.connection(self.orders) as db:
            db.execute("INSERT INTO orders(signal,ticket,state,symbol,risk) VALUES(?,?,'open','GOLD',2)", (str(ticket),ticket))
            db.execute("INSERT INTO lifecycle VALUES(?,?,100,0.1,NULL,NULL,'a','b')", (ticket,str(ticket)))
            db.execute("INSERT INTO entry_methods VALUES(?,'reversal','a')", (str(ticket),))
            db.execute("INSERT INTO protections VALUES(?,0,98,104,0)", (str(ticket),))

    def test_confirmed_steps_and_restart(self):
        self.check()
        self.trade()
        self.assertIn("Reversal confirmed", self.check())
        with store.connection(self.orders) as db:
            db.execute("INSERT INTO targets VALUES('42','0.1','[101,102,103,104]',0,'tp1')")
        self.assertNotIn("TP1 confirmed", self.check())
        with store.connection(self.orders) as db:
            db.execute("UPDATE targets SET stage=3,pending=NULL")
            db.execute("UPDATE lifecycle SET exit_reason='tp'")
            db.execute("UPDATE orders SET state='closed',net=3")
        self.check()
        text = self.check()
        for token in ("opened","TP1 confirmed","break-even","TP2 confirmed","TP4 hit"):
            self.assertEqual(text.count(token), 1)
        self.assertNotIn("TP3 hit", text)

    def test_single_target_admin_break_even(self):
        self.trade()
        self.check()
        with store.connection(self.orders) as db:
            db.execute("UPDATE protections SET sl=100")
        self.check()
        self.assertEqual(self.check().count("break-even"), 1)

    def test_watch_and_admin_review(self):
        (self.root/"market.live.json").write_text(json.dumps(dict(connected=True,
            read_utc=self.now.isoformat(),signal_watches=[dict(signal="abcdef123",symbol="EURJPY",
            status="history_review")],admin_instruction=dict(status="owner_review",
            received_utc=self.now.isoformat()))))
        self.check()
        text = self.check()
        self.assertEqual(text.count("EURJPY"),1)
        self.assertEqual(text.count("admin instruction"),1)

    def test_existing_open_and_lower_ticket(self):
        self.trade()
        self.assertFalse(self.check())
        self.trade(33)
        with store.connection(self.orders) as db:
            db.execute("UPDATE lifecycle SET exit_reason=CASE ticket WHEN 42 THEN 'sl' ELSE 'tp' END")
            db.execute("UPDATE orders SET state='closed',net=0")
        text = self.check()
        self.assertIn("#42 • SL hit", text)
        self.assertIn("#33 • TP1 hit", text)
        self.assertEqual(text.count("opened"), 1)

    def test_private_review_and_risk(self):
        def insert(mid, kind):
            with store.connection(self.history) as db:
                db.execute("INSERT INTO inbox(seq,mid,payload) VALUES(?,?,'SECRET')",(mid,mid))
                db.execute("INSERT INTO decisions(seq,kind,review) VALUES(?,?,'SECRET')",(mid,kind))
        insert(101,"old")
        self.check()
        insert(102,"manage")
        insert(103,"high_risk")
        for invalid in (None,0,-1,True):
            self.assertFalse(self.check(invalid))
        text = self.check()
        self.assertNotIn("SECRET",text)
        self.assertNotIn("101",text)
        self.assertIn("102",text)
        self.assertIn("HIGH RISK",text)

    def test_connection_and_lock(self):
        for online in (False,False,True,True,True,True):
            self.now += timedelta(seconds=10)
            (self.root/"market.live.json").write_text(json.dumps(dict(connected=online,
                read_utc=self.now.isoformat(),reconciliation=dict(block="daily_loss_lock"))))
            text = self.check()
        for word in ("disconnected","reconnected","locked"):
            self.assertEqual(text.count(word),1)

    def snapshot(self, offset):
        stamp = self.now + timedelta(seconds=offset)
        (self.root/"market.live.json").write_text(json.dumps(dict(
            connected=True, read_utc=stamp.isoformat())))
        return self.check()

    def test_calibrated_monitor_does_not_flap(self):
        for offset in (1.51699295,-.48,1.51,-.45,5,-5,-45):
            self.now += timedelta(seconds=5)
            self.assertFalse(self.snapshot(offset))

    def test_unstable_monitor_one_incident(self):
        for offset in (-46,0,-50,1,-51,0):
            self.now += timedelta(seconds=5)
            self.snapshot(offset)
        self.now += timedelta(seconds=31)
        self.check()
        self.assertEqual(self.queue.enqueue_alert.call_count,1)
        for _ in range(4):
            self.now += timedelta(seconds=10)
            text = self.snapshot(0)
        self.assertEqual(text.count("older than 45s"),1)
        self.assertEqual(text.count("fresh again"),1)
        self.assertNotIn("reconnected",text)

    def test_future_clock_warning(self):
        self.assertIn("clock ahead",self.snapshot(5.001))

    def test_clock_warmup_is_not_a_broker_failure(self):
        (self.root/"market.live.json").write_text(json.dumps(dict(connected=True,
            read_utc=self.now.isoformat(),reconciliation=dict(block="unverified_clock"))))
        self.check()
        result=self.check()
        self.assertEqual(result.count("MT5 සම්බන්ධයි"),1)
        self.assertNotIn("Reconciliation blocked",result)

    def test_report_fresh_colombo_only(self):
        path = self.root/"demo-latest.json"
        def publish():
            path.write_text(json.dumps(dict(day_colombo="2026-01-01",generated_utc=self.now.isoformat(),
                total=dict(closed=1,wins=0,losses=1,break_even=0,net_usd=-2))))
        self.now -= timedelta(minutes=2)
        publish()
        self.assertFalse(self.check())
        self.now += timedelta(minutes=2)
        self.assertFalse(self.check())
        publish()
        self.check()
        self.assertEqual(self.check().count("-2.00"),1)

    def test_failed_queue_retries_same_key(self):
        self.check()
        self.trade()
        self.queue.enqueue_alert.side_effect = OSError()
        with self.assertLogs(level="WARNING"):
            self.check()
        self.queue.enqueue_alert.side_effect = None
        self.check()
        a,b = self.queue.enqueue_alert.call_args_list
        self.assertEqual(a,b)
