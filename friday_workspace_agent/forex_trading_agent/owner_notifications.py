"""Read-only projection of confirmed demo events into Friday's private alert queue."""
import asyncio
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
import sqlite3

if __package__:
    from . import risk_reports
    from .connection_health import explanation
    from .conversation import daily, REASONS
    from .time_manager import local_time, utc
else:
    import risk_reports
    from connection_health import explanation
    from conversation import daily, REASONS
    from time_manager import local_time, utc

LOG = logging.getLogger(__name__)
# Display-only tolerance. Feed and performance timestamps use calibrated UTC,
# while Friday polls on Windows UTC. Never use this for trade eligibility.
DISPLAY_LEAD_SECONDS = 5
RECOVERY_SECONDS = 30


def readonly(path):
    return closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=.3))


def fresh(data, field, now, limit):
    age = (utc(now) - utc(datetime.fromisoformat(data[field]))).total_seconds()
    return -DISPLAY_LEAD_SECONDS <= age <= limit


def trades(path, state, emit):
    # Retain unfinished tickets even if a newer ticket closes first.
    previous = state.get("active", {})
    high = state.get("ticket_row", 0)
    active = {}
    protected = []
    if not path.exists():
        state.setdefault("ticket_row", 0)
        return
    marks = ",".join("?" for _ in previous) or "NULL"
    with readonly(path) as db:
        rows = db.execute(f"""SELECT o.rowid,l.ticket,o.symbol,l.entry,o.state,
            l.exit_reason,o.net,t.stage,t.ladder,m.method,p.side,o.risk,p.sl,p.tp
            FROM orders o LEFT JOIN lifecycle l USING(signal,ticket)
            LEFT JOIN targets t USING(signal) LEFT JOIN entry_methods m USING(signal)
            LEFT JOIN protections p USING(signal)
            WHERE (o.rowid>? OR o.rowid IN ({marks})) AND o.state IN ('pending','open','closed')
            ORDER BY o.rowid""", (high, *previous))
        for row, ticket, symbol, entry, status, reason, net, stage, ladder, method, side, risk, sl, tp in rows:
            high = max(high, row)
            index = str(row)
            if ticket is None or status == "pending":
                active[index] = -1
                continue
            key = str(ticket)
            stage = stage or 0
            if status == "open":
                active[index] = stage
                if sl == entry or stage >= 2:
                    protected.append(key)
            if "ticket_row" not in state:
                continue
            label = f"{symbol} #{ticket}"
            if previous.get(index, -1) < 0:
                direction = {0:"BUY", 1:"SELL"}.get(side, "")
                note = " • Reversal confirmed" if method == "reversal" else ""
                emit(key+"open", f"{label} {direction} opened @ {entry}{note}\nSL {sl} • TP {tp} • Risk USD {risk}")
            for i in range(max(0, previous.get(index, 0)), stage):
                if i == 1 and key in state.get("protected", []):
                    continue
                text = ("TP1 confirmed • 25% closed", "SL moved to break-even or better", "TP2 confirmed • 60% closed")[i]
                emit(f"{key}/{i}", f"{label} • {text}")
            if stage < 2 and sl == entry and key not in state.get("protected", []):
                emit(key+"/1", f"{label} • SL moved to break-even")
            if status == "closed":
                target = len(json.loads(ladder)) if ladder else 1
                result = {"tp":f"TP{target} hit", "sl":"SL hit","manual":"Manual close"}.get(reason, "Closed")
                emit(key+"exit", f"{label} • {result} • Net USD {net:+.2f}")
    state.update(ticket_row=high, active=active, protected=protected)


def reviews(path, state, emit):
    if not path.exists():
        return
    with readonly(path) as db:
        if "seq" not in state:
            state["seq"] = db.execute("SELECT coalesce(max(seq),0) FROM inbox").fetchone()[0]
            return
        rows = db.execute("""SELECT seq,mid,kind,outcome,review,resolved FROM decisions
            JOIN inbox USING(seq) WHERE seq>? ORDER BY seq LIMIT 500""", (state["seq"],))
        pending = []
        for seq, mid, kind, outcome, review, resolved in rows:
            state["seq"] = seq
            if kind in ("high_risk","risk_conflict") or outcome == "high_risk":
                emit(f"risk/{seq}", f"HIGH RISK warning • Channel post #{mid}")
            elif kind in ("waiting","activation") and outcome in ("waiting","activation_seen"):
                label = ("WAITING ලැබුණා. සක්‍රිය කරනකම් ඉන්නවා." if kind=="waiting" else
                         "ACTIVATED ලැබුණා. Entry එක තවම තහවුරු කරලා නැහැ.")
                emit(f"post/{mid}/{kind}", f"Signal #{mid} • {label}")
            elif review and not resolved:
                pending.append(str(int(mid)))
        if pending:
            emit("review/"+pending[0], f"Owner review • {len(pending)} post(s) • Latest IDs " + ", ".join(pending[-5:]))


def clock_alert(data,state,emit):
    # Suppress short recalibrations only in chat. Never delay the execution block.
    stamp=utc(datetime.fromisoformat(data["read_utc"])).timestamp()
    cal=data.get("calibration") or {}
    blocked=bool(cal.get("block") or (data.get("reconciliation") or {}).get("block")=="unverified_clock")
    if blocked:
        state.pop("clock_good",None)
        first=state.setdefault("clock_since",stamp)
        if stamp<first:
            state["clock_since"]=first=stamp
        urgent=cal.get("block") in ("offset_changed","clock_jump") or (cal.get("probe") or {}).get("detail")=="clock_limit_exceeded"
        if not state.get("clock_alerted") and (urgent or not cal or stamp-first>=30):
            emit("clock/"+data["read_utc"],"MT5 සම්බන්ධයි. "+explanation(data)+" අලුත් trades තාවකාලිකව නවතා තියෙනවා.")
            state["clock_alerted"]=True
    elif cal and cal.get("candidate_seconds") in (0,7200,10800):
        state.pop("clock_since",None)
        if state.get("clock_alerted"):
            start,last=state.get("clock_good",[stamp,stamp])
            if not 0<=stamp-last<=15:
                start=stamp
            state["clock_good"]=[start,stamp]
            if stamp-start>=60:
                emit("clock-ok/"+data["read_utc"],"MT5 වෙලාව නැවත තහවුරු වුණා. අනෙක් trading පරීක්ෂා වෙනම සිදු වෙනවා.")
                state.pop("clock_alerted")
                state.pop("clock_good")


def market(path, state, emit, now):
    if not path.exists():
        return
    data = json.loads(path.read_text(encoding="utf-8"))
    age = (utc(now) - utc(datetime.fromisoformat(data["read_utc"]))).total_seconds()
    issue = None
    if age < -DISPLAY_LEAD_SECONDS:
        issue = "monitor clock ahead by more than 5s"
    elif age > 45:
        issue = "monitor snapshot older than 45s"
    elif data.get("connected") is not True:
        issue = "disconnected or feed worker stopped"
    if issue:
        state.pop("clock_good",None)
        state.pop("clock_since",None)
        state.pop("recovering", None)
        if state.get("online", True):
            state["transition"] = state.get("transition", 0) + 1
            emit(f"connection/{state['transition']}", "MT5 • " + issue)
            state["outage"] = issue
        state["online"] = False
        return
    if state.get("online") is False:
        # Require advancing healthy snapshots, not repeated reads of one file.
        stamp = utc(datetime.fromisoformat(data["read_utc"])).timestamp()
        start, last = state.get("recovering", [stamp, stamp])
        if not 0 <= stamp-last <= 15:
            start = stamp
        state["recovering"] = [start, stamp]
        if stamp-start >= RECOVERY_SECONDS:
            state["transition"] = state.get("transition", 0) + 1
            detail = ("reconnected" if state.pop("outage", "").startswith("disconnected")
                      else "monitor data fresh again")
            emit(f"connection/{state['transition']}", "MT5 • " + detail)
            state.pop("recovering")
            state["online"] = True
    else:
        state["online"] = True
    block = (data.get("reconciliation") or {}).get("block")
    a = data.get("account_summary") or {}
    day = local_time(now).date().isoformat()
    if (data.get("demo") is True and data.get("hedging") is True and not data.get("calibration",{}).get("block")
            and local_time(datetime.fromisoformat(data["read_utc"])).date().isoformat()==day
            and isinstance(a.get("balance"),(int,float)) and state.get("baseline",{}).get("day")!=day):
        state["baseline"] = dict(day=day,value=a["balance"],time=local_time(datetime.fromisoformat(data["read_utc"])).strftime("%H:%M"))
    if (state.get("locked") and state["locked"]<day and block in (None,"capacity")
            and data.get("reconciliation",{}).get("losses")==0):
        emit("reset/"+day,"ලංකාවේ මධ්‍යම රාත්‍රියෙන් පස්සේ පාඩු තුනේ සීමාව නැවත සකස් වුණා.")
        state.pop("locked")
    if block == "daily_loss_lock":
        day = local_time(now).date().isoformat()
        if day != state.get("locked"):
            emit("lock/"+day, "3 losses • New entries locked until Sri Lanka midnight")
            state["locked"] = day
    clock_alert(data,state,emit)
    state["block"] = block
    watches = {}
    stages = {}
    for watch in data.get("signal_watches", []):
        status = watch.get("status")
        if status in ("waiting_quote","profit_side","stop_side","recovering_ticks","tp1_hit","sl_hit","skip_capacity",
                      "waiting_spread","waiting_validation","waiting_sync","check_failed","expired_history_gap"):
            signal = watch["signal"]
            stages[signal] = status
            if "stages" in state and state["stages"].get(signal)!=status:
                label = signal[:8]
                if watch.get("mid") and len(watch.get("entry_zone", [])) == 2:
                    label = f"#{watch['mid']} {watch.get('side','')} • Entry " + "–".join(map(str,watch["entry_zone"]))
                emit(f"stage/{signal}/{status}",f"{watch['symbol']} • {label} • {REASONS[status][0]}")
        if status in ("owner_review","history_review","capacity_review","volume_review") and not watch.get("done"):
            signal = watch["signal"]
            watches[signal] = status
            if state.get("watches", {}).get(signal) != status:
                emit(f"watch/{signal}/{status}", f"Owner review • {watch['symbol']} • {status} • {signal[:8]}")
    state["watches"] = watches
    state["stages"] = stages


def urgent(path,state,emit,now):
    if not path.exists():
        return
    data=json.loads(path.read_text(encoding="utf-8"))
    if not fresh(data,"read_utc",now,45):
        return
    if data.get("error") in ("terminal identity mismatch","saved terminal account mismatch",
                             "unexpected account, currency or mode","ambiguous or unexpected terminal"):
        if not state.get("identity_alert"):
            emit("urgent/account/"+data["read_utc"],"XM Demo ගිණුම තහවුරු කරන්න බැහැ. MT5 account එක පරීක්ෂා කරන්න.")
        state["identity_alert"]=True
        return
    if not data.get("connected"):
        return
    state.pop("identity_alert",None)
    block=(data.get("reconciliation") or {}).get("block")
    if block and block not in ("capacity","disabled","awaiting_reconciliation","daily_loss_lock",
                               "unverified_clock","target_confirmation"):
        if not state.get("critical"):
            emit("hold/"+data["read_utc"],"XM Demo ගනුදෙනු තහවුරු කරන්න බැහැ. අලුත් entries නවතා තිබෙනවා. MT5 positions පරීක්ෂා කරන්න.")
        state["critical"]=True
    elif not block or block in ("capacity","daily_loss_lock"):
        state.pop("critical",None)
    for w in data.get("signal_watches",[]):
        if w.get("status")=="submission_review":
            key=w["signal"]
            if key not in state.get("uncertain",[]):
                emit("urgent/order/"+key,f"{w['symbol']} order එක තහවුරු කරන්න බැහැ. නැවත යැවීමට පෙර MT5 බලන්න.")
                state["uncertain"]=(state.get("uncertain",[])+[key])[-50:]
    admin = data.get("admin_instruction") or {}
    if admin.get("status") == "owner_review" and admin.get("received_utc") != state.get("admin"):
        state["admin"] = admin["received_utc"]
        emit("admin/"+state["admin"], "අලුත් admin instruction එක පැහැදිලි නැහැ. Channel එකේ උපදෙස් පරීක්ෂා කරන්න.")


def report_text(path,data,state,now):
    balance = None
    try:
        m = json.loads(path.with_name("market.live.json").read_text(encoding="utf-8"))
        if (fresh(m,"read_utc",now,45) and all(m.get(k) is True for k in ("demo","hedging","connected"))
                and not m["calibration"]["block"]):
            balance = m["account_summary"]["balance"]
    except (OSError,KeyError,ValueError,TypeError):
        pass
    return daily(data,state.get("baseline"),balance)


def summary(path, state, emit, now):
    local = local_time(now)
    day = local.date().isoformat()
    if local.hour != 23 or day == state.get("reported") or not path.exists():
        return
    data = json.loads(path.read_text(encoding="utf-8"))
    if data["day_colombo"] == day and fresh(data, "generated_utc", now, 90):
        if data.get("pending") or data.get("reconciliation_block") not in (None,"capacity","daily_loss_lock"):
            return
        emit("daily/"+day, report_text(path,data,state,now))
        state["reported"] = day


def poll(history, owner, store, now, *, group=None):
    if type(owner) is not int or owner <= 0:
        return
    root = history.parent
    checkpoint = root / "owner-notifications.json"
    state = json.loads(checkpoint.read_text(encoding="utf-8")) if checkpoint.exists() else {}
    before = state.copy()

    def emit(key, text):
        destination = owner if key.startswith(("admin/","hold/","urgent/")) else group
        digest = hashlib.sha256(f"forex-demo/{destination}/{key}".encode()).hexdigest()
        store.enqueue_alert(chat_id=destination, message="Friday • XM DEMO\n"+text,
                            idempotency_key="forex-"+digest)

    sources=[(urgent,root/"market.live.json",(now,)),(risk_reports.alerts,root,(now,True))]
    if type(group) is int and group<0:
        sources.append((risk_reports.alerts,root,(now,False)))
        sources.extend(((trades, root/"demo_orders.sqlite3", ()), (reviews, history, ()),
                        (market, root/"market.live.json", (now,)), (summary, root/"demo-latest.json", (now,))))
    for fn, path, args in sources:
        candidate = state.copy()
        try:
            fn(path, candidate, emit, *args)
        except Exception as exc:
            LOG.warning("Forex alert source %s paused (%s)", fn.__name__, type(exc).__name__)
        else:
            state = candidate
    if state != before:
        tmp = checkpoint.with_suffix(".tmp")
        tmp.write_text(json.dumps(state), encoding="utf-8")
        tmp.replace(checkpoint)


def requested_report(history, now):
    try:
        data = json.loads(history.with_name("demo-latest.json").read_text(encoding="utf-8"))
        day = local_time(now).date().isoformat()
        if data["day_colombo"] == day and fresh(data, "generated_utc", now, 90):
            checkpoint=history.with_name("owner-notifications.json")
            state=json.loads(checkpoint.read_text(encoding="utf-8")) if checkpoint.exists() else {}
            return "Friday • XM DEMO\n"+report_text(history,data,state,now)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return "Friday • XM DEMO • Fresh report unavailable."


async def verify_group(bot, history, owner):
    if __package__:
        from .link_forex_group import TITLE
    else:
        from link_forex_group import TITLE
    path = history.with_name("forex-group.json")
    if not path.exists():
        return None
    binding = json.loads(path.read_text(encoding="utf-8"))
    group = binding["group"]
    if (type(group) is not int or group >= 0 or binding["owner"] != owner
            or binding["bot"] != bot.id):
        return None
    chat = await bot.get_chat(group)
    if (chat.id != group or chat.type not in ("group","supergroup")
            or chat.username or chat.title != TITLE):
        return None
    if (await bot.get_chat_member(group, owner)).status != "creator":
        return None
    if (await bot.get_chat_member(group, bot.id)).status != "administrator":
        return None
    return group


def alert_question(message, username, text):
    import re
    if not text or text.startswith("/"):
        return None
    quoted=getattr(message,"reply_to_message",None)
    author=getattr(quoted,"from_user",None)
    body=getattr(quoted,"text","") or ""
    if (username and getattr(author,"is_bot",False)
            and (getattr(author,"username","") or "").casefold()==username.casefold()
            and body.startswith("Friday • XM DEMO") and "#" in body
            and re.search(r"missing position|opened @|SL hit|TP\d+ hit|Manual close|Closed|Spread ≈",body,re.I)):
        return body
    if re.search(r"#\d+\s+missing position|\bticket\s*#?\s*\d",text):
        return text
    if re.search(r"missing position|තහවුරු කරගන්න බැරි signal|තහවුරු කරන්න බැරි signal|verify karanna bari signal",text):
        return ""
    return None


async def reply(update, owner, group, history, username=""):
    user, chat, message = update.effective_user, update.effective_chat, update.message
    if (not user or user.id != owner or not message or message.sender_chat or not chat
            or getattr(message,"forward_origin",None) or getattr(message,"via_bot",None)):
        return
    private = chat.type == "private" and chat.id == owner
    if not private and not (chat.type in ("group","supergroup") and chat.id == group):
        return
    text = (message.text or "").strip().casefold()
    reference=alert_question(message,username,text)
    if reference is not None:
        if __package__:
            from . import forex_dialogue as dialogue
        else:
            import forex_dialogue as dialogue
        ticket=dialogue.closure_review.ticket_reference(reference)
        if not ticket:
            await message.reply_text("අදාළ warning එකට Reply කරන්න හෝ Ticket # අංකය එවන්න.")
        else:
            key=(owner,"group-"+str(group) if not private else "telegram-"+str(owner),not private)
            answer=await asyncio.to_thread(dialogue.ticket_answer,history.parent,ticket,key,datetime.now(timezone.utc))
            await message.reply_text(answer)
        return True
    if private and not text.startswith("/"):
        return
    if username and text.startswith("/fx_analytics@"):
        cmd,sep,args=text.partition(" ")
        text = cmd.removesuffix("@"+username.casefold())+sep+args
    elif username and text.startswith("/"):
        text = text.removesuffix("@"+username.casefold())
    if text in risk_reports.COMMANDS:
        result=await asyncio.to_thread(risk_reports.answer,history.parent,risk_reports.COMMANDS[text],
                                       datetime.now(timezone.utc))
        await message.reply_text(result)
    elif text and text.split()[0]=="/fx_analytics":
        if __package__:
            from . import friday_forex
        else:
            import friday_forex
        result=await asyncio.to_thread(friday_forex.analytics_request,history.parent,text,
                                       datetime.now(timezone.utc),command=True)
        await message.reply_text(result)
    elif private and text.startswith("/fx_"):
        if __package__:
            from . import owner_plans
        else:
            import owner_plans
        now=datetime.now(timezone.utc)
        if not -5 <= (now-utc(message.date)).total_seconds() <= 60:
            await message.reply_text("Expired command. Check /fx_plans.")
            return
        result=await asyncio.to_thread(owner_plans.command,history.parent,owner,text,now)
        await message.reply_text(result)
    elif text == "/forex_report" or (not private and text in ("report","forex report","රිපෝට්")):
        report = await asyncio.to_thread(requested_report, history, datetime.now(timezone.utc))
        await message.reply_text(report)
    elif not private and text:
        if __package__:
            from . import group_chat, friday_forex
        else:
            import group_chat, friday_forex
        if username:
            text = text.removeprefix("@"+username.casefold()).strip()
        if text == "/forex_help":
            await message.reply_text(group_chat.HELP)
        elif not text.startswith("/"):
            result = None
            if getattr(message,"message_id",None):
                from app import followups
                result = await asyncio.to_thread(followups.prepare,owner,group,message.message_id,
                                                 message.text,root=history.parent)
            if result is None:
                result = await asyncio.to_thread(friday_forex.route,history.parent,text,
                                                 "group-"+str(group),owner,group=True)
            if result and "/fx_confirm " in result:
                try:
                    await update.get_bot().send_message(chat_id=owner,text=result,disable_web_page_preview=True)
                except Exception:
                    await message.reply_text("Private delivery failed. Check /fx_plans privately. No order placed.")
                    return
                result="Trade එක තවම ගත්තේ නැහැ. තහවුරු කරන්න විස්තර private chat එකට එව්වා."
            await message.reply_text(result,disable_web_page_preview=True)


async def notification_loop(history):
    from app.access_control import get_configured_telegram_owner_id
    from app.telegram_alert_queue import get_alert_queue_worker
    from app import telegram_bot
    from telegram.ext import ApplicationHandlerStop, MessageHandler, filters

    owner = get_configured_telegram_owner_id()
    if not owner or owner <= 0 or str(owner) != os.getenv("FRIDAY_TELEGRAM_OWNER_ID", "").strip():
        LOG.warning("Forex alerts disabled • explicit private Telegram owner required")
        return
    app = group = None
    expires = 0

    async def handle(update, context):
        if context.application is not app or not update.effective_chat:
            return
        if group and update.effective_chat.id == group:
            try:
                await reply(update, owner, group, history, app.bot.username)
            except Exception as exc:
                LOG.warning("Forex group reply failed (%s)", type(exc).__name__)
            raise ApplicationHandlerStop
        if update.effective_chat.type == "private":
            if await reply(update, owner, group, history, app.bot.username):
                raise ApplicationHandlerStop
            if update.message and (update.message.text or "").lower().startswith("/fx_"):
                raise ApplicationHandlerStop

    handler = MessageHandler(filters.ChatType.GROUPS | (filters.User(owner) & (filters.COMMAND | filters.TEXT)), handle)
    try:
        while True:
            try:
                service = telegram_bot._ACTIVE_SERVICE
                current = service.application if service and service.running else None
                if current is not app:
                    if app:
                        app.remove_handler(handler, group=-2)
                    app, group, expires = None, None, 0
                    if current:
                        current.add_handler(handler, group=-2)
                        app = current
                clock = asyncio.get_running_loop().time()
                if app and clock >= expires:
                    group = None
                    try:
                        group = await verify_group(app.bot, history, owner)
                    except Exception as exc:
                        LOG.warning("Group verification paused (%s)",type(exc).__name__)
                    if group:
                        LOG.info("Forex group verified. Owner decisions and critical alerts stay private.")
                    expires = clock + (300 if group else 15)
                if app:
                    worker = get_alert_queue_worker()
                    await asyncio.to_thread(poll, history, owner, worker.store,
                                            datetime.now(timezone.utc), group=group)
                    if worker.is_running:
                        worker.notify()
                    if group:
                        from app import followups
                        await asyncio.to_thread(followups.tick,owner,group,worker.store,root=history.parent)
            except Exception as exc:
                LOG.warning("Forex owner alerts unavailable (%s)", type(exc).__name__)
            await asyncio.sleep(5)
    finally:
        if app:
            app.remove_handler(handler, group=-2)
