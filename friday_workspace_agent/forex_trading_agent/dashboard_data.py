"""Owner dashboard projections. Reads only local snapshots and read-only ledgers."""
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
import re
import sqlite3
import time

from . import lot_settings, risk_reports, strategy_analytics
from .forex_ai import Settings
from .time_manager import local_time, utc

FRAMES={"M1":60,"M5":300,"M15":900,"M30":1800,"H1":3600,"H4":14400,"D1":86400}


def read(root,name):
    return json.loads((root/name).read_text(encoding="utf-8-sig"))


def db(root,name):
    c=sqlite3.connect((root/(name+".sqlite3")).resolve().as_uri()+"?mode=ro",uri=True,timeout=.3)
    c.row_factory=sqlite3.Row
    return closing(c)


def profile(root):
    config=read(root.parent,"mt5.local.json")
    if config["server"]!="XMGlobal-MT5 10" or not re.fullmatch("[0-9a-f]{64}",config["login_sha256"]):
        raise ValueError("Profile unavailable")
    return config["login_sha256"]


def current(root,now):
    m=read(root,"market.live.json")
    age=(utc(now)-utc(datetime.fromisoformat(m["read_utc"]))).total_seconds()
    if not -5<=age<=15 or not all(m.get(k) is True for k in ("demo","hedging","connected")):
        raise ValueError("Fresh XM demo verification required.")
    return m


def status(root,now):
    account=profile(root)
    version,lot=lot_settings.current(root,account)
    info=dict(now=now.isoformat(),version=version,lot=lot,telegram=False,market=None,risk=None,report=None)
    try:
        pid,stamp=(root/"telegram.ready").read_text().split()
        info["telegram"]=int(pid)==os.getpid() and 0<=time.monotonic()-float(stamp)<=45
    except (OSError,ValueError):
        pass
    try:
        m=current(root,now)
    except (ValueError,KeyError,TypeError,OSError):
        return info
    info["market"]=dict(checked=m["read_utc"],algo=m.get("algo"),enabled=m.get("execution_enabled"),
        clock=m["calibration"],block=m["reconciliation"]["block"],
        losses=m.get("reconciliation",{}).get("losses"),account=m["account_summary"],
        quotes={k:{field:v.get(field) for field in ("bid","ask","spread","eligible","pair")}
                for k,v in m.get("quotes",{}).items()})
    try:
        if not m["calibration"]["block"] and m["reconciliation"]["block"] in strategy_analytics.SAFE:
            from .demo_execution import DemoExecutor
            with db(root,"demo_orders") as con:
                info["market"]["losses"]=DemoExecutor.daily_losses(con,now+timedelta(seconds=m["calibration"]["utc_correction_seconds"]))
    except (OSError,ValueError,TypeError,KeyError,sqlite3.Error):
        pass
    try:
        info["risk"]=risk_reports.load(root,now)
    except (OSError,ValueError,KeyError,TypeError):
        pass
    try:
        r=read(root,"demo-latest.json")
        if (not m["calibration"]["block"] and m["reconciliation"]["block"] in strategy_analytics.SAFE
            and r["scope"]=="XM demo agent" and r["currency"]=="USD"
            and r["day_colombo"]==local_time(now).date().isoformat()
            and not r["pending"] and r["reconciliation_block"] in strategy_analytics.SAFE
            and -5<=(now-utc(datetime.fromisoformat(r["generated_utc"]))).total_seconds()<=90):
            info["report"]={k:r[k] for k in ("total","activation_cohort","open_positions")}
    except (OSError,ValueError,KeyError,TypeError):
        pass
    return info


def clean(text):
    text=re.sub(r"(?i)(?:https?://|www\.|t\.me/)\S+|@\w+|\+?\d{8,}|[a-zA-Z0-9_-]{26,}","[hidden]",str(text or ""))
    return text[:1500]


def signals(root,now):
    items=[]
    limits=Settings.load()
    with db(root,"channel") as con:
        usage=con.execute("""SELECT count(*) FILTER(WHERE stamp>=?),count(*) FILTER(WHERE day=?)
                           FROM ai_calls""",(now.timestamp()-3600,local_time(now).date().isoformat())).fetchone()
        for row in con.execute("""SELECT i.seq,mid,at,parent,payload,kind,outcome,review,resolved,a.status ai,a.result suggestion
                FROM inbox i LEFT JOIN decisions USING(seq) LEFT JOIN ai_advice a USING(seq)
                ORDER BY i.seq DESC LIMIT 1000"""):
            item=dict(row)
            payload=json.loads(item.pop("payload") or "{}")
            conditional=re.fullmatch(r"close\s+(buy|sell)\s+trade\s+at\s+tp\s*0?1[.!]?",(payload.get("text") or "").strip(),re.I)
            if conditional and item["review"]:
                item["review"]="Conditional "+conditional[1].upper()+" exit at TP1 · verify ticket"
            item.update(text=clean(payload.get("text")),capture=payload.get("capture"),received=payload.get("received_utc"),
                        edited=payload.get("edited_at"),suggestion=clean(item["suggestion"]),review=clean(item["review"]))
            items.append(item)
    watches=[]
    identity=profile(root)
    with db(root,"demo_orders") as con:
        closed={key for key, in con.execute("SELECT signal FROM orders WHERE account=? AND state='closed'",(identity,))}
    with db(root,"demo_signals") as con:
        for row in con.execute("""SELECT signal,data,status,signature,done FROM watches JOIN setups USING(root)
                ORDER BY root DESC LIMIT 150"""):
            w=json.loads(row["data"])
            if w["account"]!=identity:
                continue
            setup=json.loads(row["signature"])
            watches.append(dict(mid=str(w["mid"]),symbol="GOLD" if setup[0]=="XAUUSD" else setup[0],
                side=setup[1],levels=list(map(float,setup[2:])),status="closed" if row["signal"] in closed else row["status"],done=bool(row["done"]),
                detail=w.get("boundary_observed") or w.get("history_error") or w.get("send_guard"),
                gap_ms=w.get("gap_ms"),
                lot=w.get("signal_lot",lot_settings.default()),activation=w.get("activation_utc"),
                checked=w.get("checked_utc"),method=w.get("entry_method"),recovered=w.get("recovered",False)))
    return dict(posts=items,watches=watches,usage=[*usage,limits.hour,limits.day,limits.context],
                ai=os.getenv("FOREX_AI_ENABLED","false").lower()=="true")


def history(root):
    identity=profile(root)
    with db(root,"demo_orders") as con:
        rows=[dict(r) for r in con.execute("""SELECT o.ticket,o.symbol,o.created,o.closed,o.net,o.state,
             p.side,l.entry,l.exit_price,l.exit_reason,m.method,g.gross_usd
             FROM orders o LEFT JOIN lifecycle l USING(signal,ticket) LEFT JOIN protections p USING(signal)
             LEFT JOIN entry_methods m USING(signal) LEFT JOIN reporting_gross g USING(signal)
             WHERE o.account=? AND o.state IN ('closed','open') ORDER BY o.created DESC""",(identity,))]
    with db(root,"connection-health") as con:
        events=[dict(r) for r in con.execute("SELECT observed_utc,reason,enabled,error FROM health_events ORDER BY rowid DESC LIMIT 60")]
    equity=[]
    if (root/"risk-history.sqlite3").is_file():
        with db(root,"risk-history") as con:
            if con.execute("SELECT 1 FROM sqlite_master WHERE name='equity_samples'").fetchone():
                equity=[list(r) for r in con.execute("SELECT minute,balance,equity FROM equity_samples WHERE account=? ORDER BY minute DESC LIMIT 1440",(identity,))][::-1]
    return dict(trades=rows,events=events,equity=equity)


def candles(root,symbol,frame,now):
    seconds=FRAMES[frame]
    if not re.fullmatch(r"[A-Z]{4,6}",symbol):
        raise ValueError
    end=now.timestamp()+5
    start=end-min(86400,seconds*180)
    # Use only the normalized ticks recorded at capture. Never retrofit a current offset.
    with db(root,"quotes") as con:
        rows=con.execute("""SELECT normalized_msc,bid FROM quotes WHERE symbol=? AND msc BETWEEN ? AND ?
            AND normalized_msc BETWEEN ? AND ? ORDER BY msc""",
            (symbol,int(start*1000),int((end+10800)*1000),int(start*1000),int(end*1000)))
        bars={}
        for ms,bid in rows:
            t=ms//(seconds*1000)*seconds
            b=bars.setdefault(t,[t,bid,bid,bid,bid])
            b[2]=max(b[2],bid)
            b[3]=min(b[3],bid)
            b[4]=bid
    return [bars[k] for k in sorted(bars)][-180:]
