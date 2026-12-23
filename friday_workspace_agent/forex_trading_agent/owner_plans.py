"""Conditional XM demo entries. Text creates a draft only. No AI confirmation."""
from contextlib import contextmanager, closing
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
import hashlib
import json
import os
import re
import secrets
import sqlite3

if __package__:
    from .risk import canonical
    from .time_manager import local_time
else:
    from risk import canonical
    from time_manager import local_time

FILE = "owner-plans.sqlite3"
FX = r"(?:USD|EUR|GBP|JPY|CHF|CAD|AUD|NZD|CNH|SEK|NOK|SGD|ZAR|HKD|MXN|TRY)"
SYMBOL = rf"(?<![a-z])(?:gold|xau/?usd|{FX}/?{FX})(?![a-z])"
SCHEMA = """CREATE TABLE IF NOT EXISTS plans(
    id TEXT PRIMARY KEY, owner INTEGER, account TEXT, setup TEXT,
    created REAL, confirmed REAL, expires REAL, state TEXT, detail TEXT)"""
INVALID = "No order. Use one symbol and three prices, e.g. GOLD BUY entry <price> SL <price> TP1 <price>."


def parse(text):
    text = text.casefold()
    symbols = re.findall(SYMBOL,text,re.I)
    text = re.sub(r"\btp\s*1\b(?=\s*(?:eka|එක|[:=]|\d))","tp",text)
    values = re.findall(r"\d+(?:\.\d+)?",text)
    if (len(symbols)!=1 or len(values)!=3 or any(len(v)>14 for v in values)
            or re.search(r"[-+]\s*\d|\d,\d|[?]|\b(?:not|never|cancel|example|lot|lots|epa|ignore|demo_off|real|live)\b|එපා",text)):
        raise ValueError
    body = re.sub(r"\d+(?:\.\d+)?","#",text)
    if not re.fullmatch(r"[^#]*#[^#]*\b(?:sl|stop\s*loss)\b[^#]*#[^#]*\b(?:tp|take\s*profit)\b[^#]*#[^#]*",body):
        raise ValueError
    price, stop, target = map(Decimal,values)
    side = "BUY" if stop < price < target else "SELL" if target < price < stop else None
    if not side or min(price,stop,target)<=0 or ("sell" if side=="BUY" else "buy") in text:
        raise ValueError
    p,s,t = (format(n.normalize(),"f") for n in (price,stop,target))
    return [canonical(symbols[0]),side,p,p,s,t]


@contextmanager
def database(root):
    with closing(sqlite3.connect(root/FILE,timeout=.5)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute(SCHEMA)
        db.execute("BEGIN IMMEDIATE")
        yield db


def describe(row):
    pair,side,p,_,sl,tp = json.loads(row["setup"])
    return f"XM DEMO • {row['id']} • {pair} {side} 0.01 • Entry {p} • SL {sl} • TP1 {tp}"


def expire(db,stamp):
    db.execute("UPDATE plans SET state='expired' WHERE state IN ('draft','armed') AND expires<=?",(stamp,))


def draft(root, owner, text, now):
    if not owner or owner<=0 or Decimal(os.getenv("FOREX_DEMO_LOT","0.01"))!=Decimal(".01"):
        return "Owner required. Single TP plans require the configured 0.01 lot."
    try:
        setup=json.dumps(parse(text))
    except ValueError:
        return INVALID
    account=json.loads((root.parent/"mt5.local.json").read_text(encoding="utf-8-sig"))["login_sha256"]
    stamp=now.timestamp()
    with database(root) as db:
        expire(db,stamp)
        row=db.execute("""SELECT * FROM plans WHERE owner=? AND account=? AND setup=?
            AND state IN ('draft','armed','checking')""",(owner,account,setup)).fetchone()
        if not row:
            code=secrets.token_hex(5)
            db.execute("INSERT INTO plans VALUES(?,?,?,?,?,NULL,?,'draft','')",
                       (code,owner,account,setup,stamp,stamp+300))
            row=db.execute("SELECT * FROM plans WHERE id=?",(code,)).fetchone()
        if row["state"]!="draft":
            return describe(row)+" • "+row["state"]
        return (describe(row)+"\nDraft only. Exact Ask (BUY) or Bid (SELL), market IOC, fill can differ."
                "\nValid 24h after approval. Check all prices in private chat via /fx_plans."
                "\nWithin 5 min of creation, privately send /fx_confirm "+row["id"])


def command(root,owner,text,now):
    # Only the authenticated private Telegram handler calls this function.
    parts=text.casefold().split()
    stamp=now.timestamp()
    with database(root) as db:
        expire(db,stamp)
        if parts==["/fx_plans"]:
            rows=db.execute("SELECT * FROM plans WHERE owner=? ORDER BY created DESC LIMIT 10",(owner,))
            return "\n".join(describe(r)+" • "+r["state"]+" "+r["detail"] for r in rows) or "No owner plans."
        if len(parts)!=2 or parts[0] not in ("/fx_confirm","/fx_cancel"):
            return "Use /fx_plans, /fx_confirm ID or /fx_cancel ID."
        row=db.execute("SELECT * FROM plans WHERE id=? AND owner=?",(parts[1],owner)).fetchone()
        if not row or stamp<row["created"]:
            return "Unknown plan or invalid clock."
        if parts[0]=="/fx_cancel" and row["state"] in ("draft","armed"):
            db.execute("UPDATE plans SET state='cancelled' WHERE id=?",(row["id"],))
            return describe(row)+" • Cancelled"
        if parts[0]!="/fx_confirm" or row["state"]!="draft":
            return describe(row)+" • "+row["state"]+" • No change"
        db.execute("UPDATE plans SET state='armed',confirmed=?,expires=? WHERE id=?",
                   (stamp,stamp+86400,row["id"]))
        end=local_time(datetime.fromtimestamp(stamp+86400,timezone.utc))
        return describe(row)+f" • Armed until {end:%Y-%m-%d %H:%M} LK. No fill yet."


class OwnerTrigger:
    """Separate source from Telegram channel activations. Reuse demo preflight and ledger."""
    def __init__(self, stream, row, key, quote):
        self.stream,self.row,self.key,self.quote=stream,row,key,quote
        self.adapter=stream.adapter

    def clear_to_send(self,key):
        stamp=self.adapter.utc_now().timestamp()
        return (key==self.key and self.row["confirmed"]<=stamp<self.row["expires"]
                and self.stream.clear_to_send(key))

    def current(self,key,setup,event,method):
        return (method=="owner" and event.metadata.get("capture")=="owner_confirmed"
                and event.mid==self.row["id"] and setup==json.loads(self.row["setup"])
                and self.quote.normalized.timestamp()>=self.row["confirmed"]
                and self.clear_to_send(key))


def process(stream,at,owner):
    root=stream.folder
    if not owner or not (root/FILE).exists():
        return
    executor=stream.adapter.executor
    if stream.sim.book.global_hold or stream.sim.book.holds or stream.rechecking:
        return
    with closing(sqlite3.connect((root/FILE).resolve().as_uri()+"?mode=ro",uri=True,timeout=.1)) as db:
        db.row_factory=sqlite3.Row
        rows=db.execute("SELECT * FROM plans WHERE owner=? AND account=? AND state='armed'",
                        (owner,executor.identity)).fetchall()
    for row in rows:
        if not row["confirmed"]<=at.timestamp()<row["expires"]:
            continue
        setup=json.loads(row["setup"])
        pair,side,price=setup[:3]
        snap=stream.market.last.get(pair)
        if not snap or (snap.ask if side=="BUY" else snap.bid)!=Decimal(price):
            continue
        q=snap.quote
        key=hashlib.sha256(("owner/"+row["id"]).encode()).hexdigest()
        trigger=OwnerTrigger(stream,row,key,q)
        if not q or not q.valid_at(at) or q.normalized.timestamp()<row["confirmed"] or not trigger.clear_to_send(key):
            continue
        # Claim before submission. Any crash after this point requires review, never resend.
        with database(root) as db:
            if not db.execute("""UPDATE plans SET state='checking' WHERE id=? AND state='armed'
                AND setup=? AND owner=? AND account=? AND expires>?""",
                (row["id"],row["setup"],owner,executor.identity,at.timestamp())).rowcount:
                continue
        try:
            result=executor.activation_gate()
            if result=="watching":
                event=SimpleNamespace(at=q.normalized,mid=row["id"],chat="owner",edit=False,
                    authorized=True,metadata={"capture":"owner_confirmed","received_utc":q.received.isoformat()})
                state=dict(account=executor.identity,msc=q.milliseconds)
                result=executor.submit(key,setup,"0.01",snap,stream.market.rules[pair],event,q.received,
                                       False,monitor=(trigger,state,"owner"))
        except ValueError:
            result="validation_blocked"
        except Exception:
            result="submission_review"
        with database(root) as db:
            db.execute("UPDATE plans SET state=?,detail=? WHERE id=?",
                       ("opened" if result=="demo_open" else "review",result,row["id"]))

