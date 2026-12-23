import json
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as Obj
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock

if __package__:
    from . import link_forex_group as link, owner_notifications as alerts
else:
    import link_forex_group as link
    import owner_notifications as alerts


class GroupTest(IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.history = Path(tmp.name)/"channel.sqlite3"
        self.chat = Obj(type="supergroup", title=link.TITLE, id=-45, username=None)
        self.bot = Obj(id=22, get_chat=AsyncMock(return_value=self.chat),
                       get_chat_member=AsyncMock(side_effect=lambda g,u: Obj(
                           status="creator" if u==11 else "administrator")))
        self.history.with_name("forex-group.json").write_text(json.dumps(
            dict(group=-45, owner=11, bot=22)))
        self.message = Obj(text="/forex_report@FridayBot", sender_chat=None, reply_text=AsyncMock())
        self.update = Obj(message=self.message, effective_chat=self.chat, effective_user=Obj(id=11))

    async def test_verified_group_only(self):
        self.assertEqual(await alerts.verify_group(self.bot,self.history,11), -45)
        self.assertIsNone(await alerts.verify_group(self.bot,self.history,33))
        self.chat.username = "public"
        self.assertIsNone(await alerts.verify_group(self.bot,self.history,11))
        self.chat.username = None
        self.bot.get_chat_member.side_effect = lambda g,u: Obj(status="member")
        self.assertIsNone(await alerts.verify_group(self.bot,self.history,11))

    async def test_group_and_private(self):
        for kind, uid in (("group",-45),("private",11)):
            self.chat.type, self.chat.id = kind, uid
            await alerts.reply(self.update,11,-45,self.history,"FridayBot")
        self.assertEqual(self.message.reply_text.await_count,2)

    async def test_chat_scope(self):
        from unittest.mock import patch
        if __package__:
            from . import friday_forex
        else:
            import friday_forex
        self.message.text="@FridayBot ada profit eka kohomada?"
        with patch.object(friday_forex,"route",return_value="fixture") as answer:
            await alerts.reply(self.update,11,-45,self.history,"FridayBot")
            self.update.effective_user.id=22
            await alerts.reply(self.update,11,-45,self.history,"FridayBot")
            self.update.effective_user.id=11
            self.message.forward_origin=Obj()
            await alerts.reply(self.update,11,-45,self.history,"FridayBot")
            self.message.forward_origin=None
            self.chat.id=-46
            await alerts.reply(self.update,11,-45,self.history,"FridayBot")
            self.chat.type,self.chat.id="private",11
            await alerts.reply(self.update,11,-45,self.history,"FridayBot")
            answer.assert_called_once_with(self.history.parent,"ada profit eka kohomada?","group--45",11,group=True)
            self.message.reply_text.assert_awaited_once()

    async def test_unauthorized(self):
        for who, where in ((12,-45),(11,-46),(11,11)):
            self.update.effective_user.id = who
            self.chat.id = where
            await alerts.reply(self.update,11,-45,self.history,"FridayBot")
        self.message.reply_text.assert_not_awaited()

    async def test_no_fallback(self):
        queue=Mock()
        for group in (None,0,11):
            alerts.poll(self.history,11,queue,datetime.now(timezone.utc),group=group)
        self.assertFalse(self.history.with_name("owner-notifications.json").exists())
        queue.enqueue_alert.assert_not_called()

    async def test_discovery(self):
        dialogs = [Obj(id=-45,is_group=True,is_channel=False,name=link.TITLE,entity=self.chat)]
        async def groups():
            for d in dialogs:
                yield d
        async def members(*args, **kwargs):
            yield Obj(id=22,bot=True)
        client = Obj(get_me=AsyncMock(return_value=Obj(id=11,bot=False)),iter_dialogs=groups,
                     iter_participants=members,get_permissions=AsyncMock(
                         return_value=Obj(is_admin=True,is_creator=True)))
        self.assertEqual((await link.discover(client,11,-99,22))["group"],-45)
        with self.assertRaises(ValueError):
            await link.discover(client,11,-45,22)
        dialogs.append(dialogs[0])
        with self.assertRaises(ValueError):
            await link.discover(client,11,-99,22)
