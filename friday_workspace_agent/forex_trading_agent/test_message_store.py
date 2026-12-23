import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from types import SimpleNamespace as Obj

if __package__:
    from . import message_store as store
    from .incremental import Analyzer
    from .replay import Replay, load
    from .telegram_sync import Capture, sync
    from .test_replay import WAIT
else:
    import message_store as store
    from incremental import Analyzer
    from replay import Replay, load
    from telegram_sync import Capture, sync
    from test_replay import WAIT

BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)


def row(n, text="TP1 HIT", **extra):
    return dict(chat_id=-123, message_id=n, timestamp=(BASE+timedelta(seconds=n)).isoformat(),
                sender_id=-123, authorized=True, text=text, forwarded=False) | extra


class StorageTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "channel.sqlite3"
        self.worker = Analyzer(self.path)
        self.addCleanup(self.worker.close)

    def start(self, *rows):
        store.initialize(self.path, -123)
        store.append(self.path, -123, rows)

    def test_atomic_migration(self):
        backup = self.path.with_suffix(".json")
        backup.write_text(json.dumps([row(1),row(2)]))
        original = backup.read_bytes()
        with self.assertRaises(PermissionError):
            store.initialize(self.path, -456)
        self.assertEqual(store.initialize(self.path, -123), 2)
        self.assertEqual(store.initialize(self.path, -123), 2)
        self.assertEqual(load(backup), load(self.path))
        self.assertEqual(original, backup.read_bytes())
        with self.assertRaises(PermissionError):
            store.append(self.path, -123, [row(3),row(4,chat_id=-456)], 4)
        self.assertEqual(len(load(self.path)), 2)
        self.assertEqual(store.initialize(self.path, -123), 2)

    def test_incremental_late_and_restart(self):
        self.start(row(1,WAIT), row(3,"cancel",reply_to_message_id=1))
        self.assertEqual(self.worker.update(BASE),2)
        self.assertEqual(self.worker.update(BASE),0)
        store.append(self.path,-123,[row(4)])
        self.assertEqual(self.worker.update(BASE),1)
        store.append(self.path,-123,[row(2)])
        self.assertEqual(self.worker.update(BASE),4)
        sim = Replay(load(self.path))
        self.addCleanup(sim.close)
        expected = sim.run()
        self.assertEqual(self.worker.sim.report(),expected)
        self.worker.close()
        self.assertEqual(self.worker.update(BASE),4)
        self.assertEqual(self.worker.sim.report(),expected)

    def test_cold_retains_identity_and_protects_links(self):
        self.start(row(1), row(2,WAIT), row(3,"unclear"), row(4),
                   row(5,reply_to_message_id=4), row(6),
                   row(6,"TP2 HIT",edited_at=(BASE+timedelta(hours=1)).isoformat()))
        before = load(self.path)
        self.worker.update(BASE+timedelta(days=40))
        with store.connection(self.path) as db:
            self.assertEqual(db.execute("SELECT seq FROM cold").fetchall(), [(1,)])
        self.assertEqual(load(self.path), before)
        self.assertEqual(store.append(self.path,-123,[row(1)]),0)

    def test_colombo_cleanup_and_missed_run(self):
        self.start(row(1))
        due = BASE + timedelta(days=31,hours=18,minutes=45)
        self.worker.update(BASE)
        with store.connection(self.path) as db:
            db.execute("UPDATE control SET cleaned=?", (due.date().isoformat(),))
            self.assertEqual(store.cleanup(db,due-timedelta(seconds=1)),0)
            self.assertEqual(store.cleanup(db,due),1)
            self.assertEqual(store.cleanup(db,due),0)
            self.assertEqual(store.cleanup(db,due+timedelta(days=5)),0)
            self.assertEqual(db.execute("SELECT cleaned FROM control").fetchone()[0],
                             (due+timedelta(days=6)).date().isoformat())

    def test_bounded_preview(self):
        self.start(*(row(i,"unknown") for i in range(1,121)))
        self.worker.update(BASE)
        report = json.loads(self.worker.output.read_text())
        self.assertEqual(len(report["queue"]),100)
        self.assertEqual(report["owner_review"],120)
        with store.connection(self.path) as db:
            self.assertEqual(db.execute("SELECT count(review) FROM decisions").fetchone()[0],120)

    def test_signal_context_persisted(self):
        self.start(row(10,WAIT),row(11,"#10 ACTIVATED"),row(12,"GOLD BE"),
                   row(13,"close this trade maybe"))
        self.worker.update(BASE)
        with store.connection(self.path) as db:
            self.assertEqual(db.execute("SELECT root_seq FROM signal_context WHERE seq=3").fetchone(),(1,))
            self.assertEqual(db.execute("SELECT suggestion FROM signal_context WHERE seq=4").fetchone(),
                             ("possible_close",))
            self.assertEqual(db.execute("SELECT outcome FROM decisions WHERE seq=3").fetchone(),
                             ("instruction_linked",))

    def test_live_poll_restart(self):
        async def flow():
            async def me():
                return Obj(id=1, bot=False)
            async def dialogs():
                yield Obj(id=-123,entity=Obj(broadcast=True))
            msg = Obj(chat_id=-123,id=10,post=True,message="fixture",action=None,
                      sender_id=-123,fwd_from=None,edit_date=None,date=BASE,reply_to_msg_id=None)
            async def history(entity,limit):
                yield msg
            client = Obj(get_me=me,iter_dialogs=dialogs,iter_messages=history)
            capture = Capture(-123,self.path)
            await capture.receive(Obj(chat_id=-123,message=msg))
            self.assertEqual(await sync(client,1,-123,self.path,capture),0)
            msg.edit_date = BASE+timedelta(seconds=1)
            msg.message = "edited"
            await capture.revision(Obj(chat_id=-123,message=msg))
            self.assertEqual(await sync(client,1,-123,self.path),0)
            self.assertEqual(store.initialize(self.path,-123),10)
            self.assertEqual([e.edit for e in load(self.path)],[False,True])
        asyncio.run(flow())
