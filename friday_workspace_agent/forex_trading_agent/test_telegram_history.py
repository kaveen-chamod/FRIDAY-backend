from datetime import datetime, timezone
from types import SimpleNamespace as Obj
import unittest

if __package__:
    from .telegram_history import private_channel, collect, record
    from .history_import import events
else:
    from telegram_history import private_channel, collect, record
    from history_import import events


class ImportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.m = Obj(chat_id=-123, id=2, date=datetime.now(timezone.utc), message="fixture",
                     post=True, sender_id=None, action=None, fwd_from=None,
                     edit_date=None, reply_to_msg_id=1)

    def test_private_only(self):
        self.assertFalse(private_channel(Obj(broadcast=True, username="public")))
        self.assertFalse(private_channel(Obj(broadcast=False)))
        self.assertFalse(private_channel(Obj(broadcast=True, usernames=[Obj(active=True)])))

    def test_other_chat(self):
        self.assertIsNone(record(self.m, -456))
        self.m.post = False
        self.assertIsNone(record(self.m, -123))

    def test_edit_forward(self):
        self.m.edit_date = self.m.date
        self.m.fwd_from = Obj()
        event, = events([record(self.m, -123)])
        self.assertTrue(event.edit and event.metadata["forwarded"])
        self.assertEqual(event.parent, "1")

    async def test_collect(self):
        async def history(entity, limit):
            self.assertEqual(limit, 2)
            yield self.m
            yield Obj(**{**vars(self.m), "id": 1, "reply_to_msg_id": None})
        rows = await collect(Obj(iter_messages=history), Obj(entity=Obj(broadcast=True), id=-123), 2)
        self.assertEqual([e.mid for e in events(rows)], ["1", "2"])
        self.assertTrue(all(e.authorized and e.chat == "-123" for e in events(rows)))
