"""Telegram owner commitments. Only inspect records, never replay user instructions."""
import asyncio
import json
import logging
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
ROOT = BASE / "friday_workspace_agent/forex_trading_agent/replay-private"
FILE = BASE / "config/friday-followups.sqlite3"
LOG = logging.getLogger(__name__)
ZONE = re.compile(r"(?<![\d.])(\d{1,7}(?:\.\d+)?)\s*[-–—]\s*(\d{1,7}(?:\.\d+)?)(?![\d.])")
PROMISE = re.compile(r"දන්වන්නම්|දැනුම් දෙන්නම්|කියන්නම්|දෙන්නම්.*පසුව|(?:i['’]ll|i will|will)\b.{0,80}(?:notify|update you|let you know|follow up|report back)|kiyannam|danwannam",re.I)
REQUEST = re.compile(r"notify me|let me know|follow[ -]?up|දන්වන්න|දැනුම් දෙන්න|kiyanna.*(?:awama|unama)|(?:awama|unama).*kiyanna",re.I)
STATUS = re.compile(r"status|trade|signal|තත්|තත්ව|tatw|thath|kohom|කොහොම|entry zone|update|balanna",re.I)
ASK_ACTION = re.compile(r"\b(?:place|execute|cancel|modify|open a|close the|ganna|danna|karanna epa)\b|ගන්න|දාන්න|කරන්න එපා",re.I)


def connect(path):
    db = sqlite3.connect(path, timeout=1)
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE IF NOT EXISTS commitments(
        owner INTEGER, chat INTEGER, mid INTEGER, kind TEXT, ref TEXT,
        created REAL, due REAL, state TEXT DEFAULT 'waiting', alert TEXT,
        PRIMARY KEY(owner,chat,mid))""")
    db.execute("CREATE INDEX IF NOT EXISTS due_jobs ON commitments(owner,chat,state,due)")
    return db


def target(text):
    zone = ZONE.search(text)
    mid = re.search(r"#(\d{1,10})\b", text)
    if not STATUS.search(text) or ASK_ACTION.search(text) or not (zone or mid):
        return None
    if mid and not zone and not re.search(r"signal|gold|forex|xau|trade|සිග්නල්",text,re.I):
        return None
    if mid and len(mid[1])>=8 and not zone:
        return None  # ticket references belong to the ticket lookup
    pair = re.search(r"\b(GOLD|XAU/?USD|(?:USD|EUR|GBP|AUD|NZD|CAD|JPY|CHF)/?[A-Z]{3})\b",text.upper())
    symbol = pair[1].replace("/","") if pair else None
    return dict(mid=mid[1] if mid else None, zone=zone.groups() if zone else None,
                symbol="GOLD" if symbol=="XAUUSD" else symbol)


def task_result(path, task):
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=.4)) as db:
        record=db.execute("SELECT status,is_completed FROM tasks_db WHERE task_id=?",(task,)).fetchone()
    if not record:
        return None
    if record[0] in ("failed","cancelled","canceled"):
        return f"{task} · {record[0]}"
    if record[0]=="completed" and record[1]:
        return f"{task} · Scheduler එකේ කාර්යය අවසන් ලෙස සටහන් වී තිබෙනවා."
    return None


def resolve(root, ref, now):
    from friday_workspace_agent.forex_trading_agent import forex_dialogue as fx
    market = fx.market(root, now)
    if market.get("demo_signal_status")=="waiting_verified_clock":
        return None
    if not ref:
        return "XM Demo සම්බන්ධතාව, clock සහ reconciliation නැවත තහවුරු කළා."
    matches = []
    for row in fx.load(root):
        if ref["mid"] and ref["mid"] not in (row["mid"],str(row["watch"].get("mid"))):
            continue
        if ref["symbol"] and ref["symbol"] != row["pair"]:
            continue
        if ref["zone"] and list(map(Decimal,ref["zone"])) != row["levels"][:2]:
            continue
        if not ref["mid"] and datetime.fromisoformat(row["sent"]) > datetime.fromtimestamp(ref["asked"],timezone.utc):
            continue
        matches.append(row)
    if not matches:
        return None
    if len(matches)>1:
        return "එකම entry එකට signals කිහිපයක් තියෙනවා. Signal අංකය කියන්න. " + ", ".join("#"+s["mid"] for s in matches[:6])
    row=matches[0]
    if row["status"] in ("history_review","recovering_ticks","waiting_sync","activation_seen","waiting_validation"):
        return None
    low, high=map(fx.fmt,row["levels"][:2])
    activation=row["watch"].get("mid")
    head=f"#{row['mid']} {row['pair']} {row['side']} · Entry {low}–{high}"
    if activation:
        head+=f" · ACTIVATED #{activation}"
    if row["status"]=="expired_history_gap" and not fx.trade(root,row):
        watch=row["watch"]
        boundary={"tp1_hit":"TP1","sl_hit":"SL"}.get(watch.get("boundary_observed"))
        if boundary:
            gap=watch.get("gap_ms")
            detail=f" (තත්පර {gap/1000:g})" if isinstance(gap,(float,int)) else ""
            return head+f"\nමිල දත්තවල හිඩැසකට{detail} පසුව {boundary} සීමාව පසු කර තිබුණා. Trade එක විවෘත කළේ නැහැ."
    return head+"\n"+fx.explain(root,row,now,True)


def check(root,ref,now):
    try:
        return resolve(root,ref,now)
    except (OSError,sqlite3.Error,ValueError,TypeError,KeyError,ArithmeticError):
        return None


def prepare(owner, chat, mid, text, answer=None, *, path=FILE, root=ROOT, now=None):
    """Before AI: exact signal requests. After AI: replace unsupported promises."""
    now=now or datetime.now(timezone.utc)
    if not owner or not mid or (chat!=owner and chat>=0):
        return answer
    if chat==owner and text.strip().casefold() in ("my followups","my follow-ups","followup status","follow-ups","followups"):
        if not path.exists():
            return "Follow-up සටහන් නැහැ."
        with closing(connect(path)) as db:
            rows=db.execute("SELECT mid,kind,state FROM commitments WHERE owner=? AND chat=? ORDER BY created DESC LIMIT 10",
                            (owner,chat)).fetchall()
        return "Follow-ups\n"+"\n".join(f"Message #{mid} · {kind} · {state}" for mid,kind,state in rows)
    ref=target(text)
    promised=bool(answer and PROMISE.search(answer))
    requested=bool(REQUEST.search(text))
    delay=re.search(r"(?:in\s+|after\s+|තව\s+)(\d{1,4})\s*(min(?:ute)?s?|hours?|විනාඩි|පැය)\b",text,re.I)
    kind="market"
    due=now.timestamp()
    task=re.search(r"\btask_[0-9a-f]{12}\b",text,re.I)
    if task and chat==owner and (requested or promised):
        ref=task[0].lower()
        kind="task"
        try:
            result=task_result(path.parent/"tasks.db",ref)
            if result:
                return result
        except sqlite3.Error:
            return "Scheduler දත්ත ලබාගන්න බැහැ. Follow-up එක සටහන් කළේ නැහැ."
    elif ref:
        ref["asked"]=due
        immediate=check(root,ref,now)
        if immediate:
            return immediate
    elif (requested or promised) and not ASK_ACTION.search(text) and re.search(r"\b(?:mt5|xm|forex|reconciliation)\b",text+" "+(answer or ""),re.I):
        if check(root,None,now):
            return "XM Demo සම්බන්ධතාව තහවුරුයි. අදාළ signal එක බලන්න # අංකය හෝ Entry Zone එක එවන්න." if promised else answer
    elif (requested or promised) and delay and chat==owner:
        kind="reminder"
        due+=int(delay[1])*(3600 if delay[2].lower().startswith(("hour","පැය")) else 60)
    elif promised:
        return "පසුව ස්වයංක්‍රීයව බලන්න පුළුවන් නිශ්චිත කොන්දේසියක් හඳුනාගන්න බැරි වුණා. Follow-up එකක් සටහන් කළේ නැහැ."
    else:
        return answer
    try:
        with closing(connect(path)) as db, db:
            db.execute("""INSERT OR IGNORE INTO commitments(owner,chat,mid,kind,ref,created,due)
                          VALUES (?,?,?,?,?,?,?)""",(owner,chat,mid,kind,json.dumps(ref),now.timestamp(),due))
    except (OSError,sqlite3.Error):
        return "Follow-up එක සුරකින්න බැරි වුණා. ස්වයංක්‍රීය පිළිතුරක් සටහන් වී නැහැ."
    if kind=="task":
        return f"{ref} අවසන් වූ විට මේ පණිවිඩයට පිළිතුරු දෙන්න සටහන් කළා."
    if kind=="reminder":
        return "ඉල්ලූ වෙලාවට මේ පණිවිඩය ගැන මතක් කරන්න සටහන් කළා. වෙනත් කාර්යයක් ආරම්භ කළේ නැහැ."
    return "දැනට තත්ත්වය තහවුරු කරන්න බැහැ. නැවත පරීක්ෂා කරලා මේ පණිවිඩයටම පිළිතුරු දෙන්න සටහන් කළා."


def tick(owner,chat,store,*,path=FILE,root=ROOT,now=None):
    if not path.exists() or not owner or not chat:
        return
    now=now or datetime.now(timezone.utc)
    ts=now.timestamp()
    with closing(connect(path)) as db:
        jobs=db.execute("""SELECT * FROM commitments WHERE owner=? AND chat=?
            AND state IN ('waiting','queued') AND due<=? ORDER BY due LIMIT 20""",(owner,chat,ts)).fetchall()
        for job in jobs:
            mid=job["mid"]
            key=(owner,chat,mid)
            if job["state"]=="queued":
                alert=store.get_alert(job["alert"])
                state={"DELIVERED":"delivered","FAILED":"failed"}.get((alert or {}).get("status"),"queued")
                if state=="failed":
                    LOG.warning("Telegram follow-up exhausted delivery retries")
                with db:
                    db.execute("UPDATE commitments SET state=?,due=? WHERE owner=? AND chat=? AND mid=?",
                               (state,ts+10,*key))
                continue
            ref=json.loads(job["ref"])
            if job["kind"]=="reminder":
                body="ඔබ ඉල්ලූ මතක් කිරීම. මුල් පණිවිඩය බලන්න."
            else:
                if job["kind"]=="task":
                    try:
                        body=task_result(path.parent/"tasks.db",ref)
                    except sqlite3.Error:
                        body=None
                else:
                    body=check(root,ref,now)
                if not body and ts-job["created"]>=86400:
                    body="පැය 24ක් ඇතුළත මේ ඉල්ලීම තහවුරු කරන්න බැරි වුණා. කරුණාකර නැවත පරීක්ෂා කරන්න."
            if not body:
                with db:
                    db.execute("UPDATE commitments SET due=? WHERE owner=? AND chat=? AND mid=?",(ts+10,*key))
                continue
            asked=datetime.fromtimestamp(job["created"],timezone(timedelta(hours=5,minutes=30)))
            alert=store.enqueue_alert(chat_id=chat,message=f"ඔබ {asked:%m/%d %H:%M} LK ඇසූ දේ ගැන\n{body}",
                                      idempotency_key=f"followup/{owner}/{chat}/{mid}")
            with db:
                db.execute("UPDATE commitments SET state='queued',alert=?,due=? WHERE owner=? AND chat=? AND mid=?",
                           (alert["id"],ts+5,*key))


async def run(owner,worker):
    while True:
        try:
            await asyncio.to_thread(tick,owner,owner,worker.store)
        except Exception as exc:
            LOG.warning("Follow-up check deferred (%s)",type(exc).__name__)
        await asyncio.sleep(5)
