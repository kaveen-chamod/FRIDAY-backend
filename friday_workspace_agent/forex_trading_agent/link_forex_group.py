"""One-time read-only discovery. Never post, join or promote anyone."""
import asyncio
import json
import logging

if __package__:
    from . import telegram_sync as sync
else:
    import telegram_sync as sync

TITLE = "📊 FRIDAY | Forex Trading"


async def discover(client, uid, channel, bot):
    me = await client.get_me()
    if not me or me.bot or me.id != uid:
        raise PermissionError("owner")
    matches = [d async for d in client.iter_dialogs() if d.is_group and d.name == TITLE
               and d.id < 0 and d.id != channel and not getattr(d.entity, "username", None)]
    if len(matches) != 1:
        raise ValueError("Expected exactly one matching private group")
    group = matches[0]
    if not (await client.get_permissions(group.entity, me)).is_creator:
        raise PermissionError("creator")
    admins = []
    from telethon.tl.types import ChannelParticipantsAdmins
    kwargs = dict(filter=ChannelParticipantsAdmins) if group.is_channel else {}
    async for member in client.iter_participants(group.entity, **kwargs):
        if member.id == bot and member.bot:
            admins.append((await client.get_permissions(group.entity, member)).is_admin)
    if admins != [True]:
        raise PermissionError("bot admin")
    return dict(group=group.id, owner=uid, bot=bot)


async def bind(client, uid, channel):
    path = sync.HISTORY.with_name("forex-group.json")
    if path.exists():
        return
    names = ("FRIDAY_TELEGRAM_BOT_TOKEN", "FRIDAY_TELEGRAM_OWNER_ID")
    config = {}
    for line in sync.ENV.read_text(encoding="utf-8-sig").splitlines():
        key, _, value = line.partition("=")
        if key.strip() in names:
            config[key.strip()] = value.strip().strip("'\x22")
    bot = int(config[names[0]].split(":")[0])
    if uid != int(config[names[1]]):
        raise PermissionError("session owner")
    binding = await asyncio.wait_for(discover(client, uid, channel, bot), 30)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(binding), encoding="utf-8")
    temp.replace(path)
    print("Verified private group, creator and Friday bot admin. Binding saved.")


async def auto_link(client, uid, channel):
    try:
        await bind(client, uid, channel)
    except Exception as exc:
        logging.getLogger(__name__).warning("Forex group discovery paused (%s)", type(exc).__name__)
