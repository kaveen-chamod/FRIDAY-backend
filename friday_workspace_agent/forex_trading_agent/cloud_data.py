"""Read projections only. No terminal, session, execution or owner command imports."""
from datetime import datetime, timezone, timedelta
import re
import os
import time
import json
import zlib

from . import dashboard_data as data, lot_settings
from .time_manager import local_time

UTC=timezone.utc

def compact(value):
    return json.dumps(value,allow_nan=False,sort_keys=True,separators=(",",":"))

def pick(obj,fields):
    return {k:obj[k] for k in fields.split() if k in obj and isinstance(obj[k],(int,float,str,bool,type(None)))}

def row(kind,key,body,stamp):
    if isinstance(stamp,str):
        stamp=datetime.fromisoformat(stamp)
    if stamp.utcoffset() is None:
        raise ValueError("Missing timezone")
    return dict(kind=kind,id=str(key),body=body,stamp=stamp.astimezone(UTC).isoformat())

def redact(text):
    if re.search(r"(?i)pass(word|phrase)|api[ _-]?(key|hash)|access.token|verification code|session.string|otp\b",str(text)):
        return "[sensitive content withheld]"
    return data.clean(re.sub(r"\S+@\S+|\+\d[\d ()-]{7,}\d","[hidden]",str(text or "")))

def archive(root,now):
    with data.db(root,"channel") as db:
        for r in db.execute("""SELECT i.seq,mid,parent,at,payload,compressed,kind,outcome,review,resolved
          FROM inbox i LEFT JOIN cold USING(seq) LEFT JOIN decisions USING(seq) ORDER BY i.seq"""):
            p=json.loads(r["payload"] or zlib.decompress(r["compressed"]))
            body=dict(mid=r["mid"],parent=r["parent"],sent=r["at"],text=redact(p.get("text")),
                      capture=p.get("capture"),edited=p.get("edited_at"),kind=r["kind"],outcome=r["outcome"])
            yield row("message_revisions" if body["edited"] or body["capture"]=="live_edit" else "messages",r["seq"],body,now)
            if r["review"]:
                yield row("owner_reviews",r["seq"],dict(mid=r["mid"],reason=data.clean(r["review"]),resolved=bool(r["resolved"])),now)
    identity=data.profile(root)
    with data.db(root,"demo_orders") as db:
        closed={key for key, in db.execute("SELECT signal FROM orders WHERE account=? AND state='closed'",(identity,))}
    with data.db(root,"demo_signals") as db:
        for r in db.execute("SELECT root,signal,data,status,done,signature FROM watches JOIN setups USING(root)"):
            state=json.loads(r["data"])
            if state["account"]!=identity:
                continue
            pair,side,*levels=json.loads(r["signature"])
            yield row("signals",r["root"],dict(symbol=pair,side=side,levels=levels,status="closed" if r["signal"] in closed else r["status"],done=bool(r["done"]),
                 **pick(state,"mid activation_utc entry_method signal_lot recovered history_error gap_ms boundary_observed send_guard")),now)
    with data.db(root,"demo_orders") as db:
        for r in db.execute("""SELECT o.signal,o.symbol,o.ticket,o.state,o.created,o.closed,o.net,o.risk,o.combined,
          l.entry,l.remaining,l.exit_price,l.exit_reason,t.initial,t.stage,p.side FROM orders o
          LEFT JOIN lifecycle l USING(signal,ticket) LEFT JOIN targets t USING(signal)
          LEFT JOIN protections p USING(signal) WHERE o.account=?""",(identity,)):
            body=dict(r)
            key=body.pop("signal")
            yield row("trades",key,body,now)
            for field in ("created","closed"):
                if body[field]:
                    yield row("trade_events",key+"-"+field,dict(event=field,symbol=r["symbol"],ticket=r["ticket"]),body[field])
    for path in root.glob("demo-????-??-??.json"):
        rep=data.read(root,path.name)
        if (rep.get("scope")=="XM demo agent" and rep.get("currency")=="USD" and not rep.get("pending")
                and rep.get("reconciliation_block") in data.strategy_analytics.SAFE):
            yield row("daily_reports",rep["day_colombo"],dict(day=rep["day_colombo"],**pick(rep["total"],
                      "closed wins losses break_even win_rate_pct net_usd closed_drawdown_usd")),rep["generated_utc"])
    version,lot=lot_settings.current(root,identity)
    yield row("settings","current",dict(version=version,lot=lot),now)
    if version:
        with data.db(root,"dashboard-lots") as db:
            for r in db.execute("SELECT id,previous,lot,effective FROM changes WHERE account=?",(identity,)):
                yield row("settings",r["id"],dict(previous=r["previous"],lot=r["lot"]),datetime.fromtimestamp(r["effective"],UTC))

def current(root,now):
    s=data.status(root,now)
    if not s["telegram"] and os.name=="nt":
        try:
            import psutil
            pid,stamp=(root/"telegram.ready").read_text().split()
            s["telegram"]=0<=time.monotonic()-float(stamp)<=45 and bool({"app.main","app.main:app"}.intersection(psutil.Process(int(pid)).cmdline()))
        except Exception:
            s["telegram"]=False
    m=s["market"]
    risk=s["risk"]
    health=dict(feed=bool(m),telegram=s["telegram"],clock="unavailable",entries=False)
    if m:
        health.update(clock=m["clock"]["block"] or "verified",entries=m["enabled"],reconciliation=m["block"] or "verified",checked=m["checked"])
        yield row("accounts","current",pick(m["account"],"balance equity margin margin_free profit leverage"),m["checked"])
    if risk:
        fields="ticket symbol side agent lot entry sl tp loss reward rr protection"
        yield row("positions","current",dict(items=[pick(v,fields) for v in risk["positions"]]),risk["observed"])
        if risk["verified_time"]:
            yield row("risk_history",int(now.timestamp())//60,pick(risk,"agent_loss total_loss external_loss balance_after risk_pct"),risk["observed"])
    health["positions_verified"]=bool(risk)
    yield row("sync_state","current",health,now)
    yield row("system_health",int(now.timestamp())//30,health,now)

def series(root,now,since):
    with data.db(root,"risk-history") as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='equity_samples'").fetchone():
            for r in db.execute("SELECT minute,balance,equity FROM equity_samples WHERE account=? AND minute>=?",
                                (data.profile(root),since)):
                yield row("equity_history",r["minute"],dict(balance=r["balance"],equity=r["equity"]),datetime.fromtimestamp(r["minute"],UTC))
    with data.db(root,"connection-health") as db:
        for r in db.execute("SELECT observed_utc,reason,enabled FROM health_events WHERE observed_utc>=?",
                            (max(now-timedelta(days=30),datetime.fromtimestamp(since,UTC)).isoformat(),)):
            yield row("system_health",r["observed_utc"],dict(reason=data.clean(r["reason"]),entries=bool(r["enabled"])),r["observed_utc"])
    start=max(0,int(since)//3600*3600)
    end=int(now.timestamp())//60*60
    bars={}
    with data.db(root,"quotes") as db:
        for symbol,ms,bid in db.execute("""SELECT symbol,normalized_msc,bid FROM quotes
            WHERE normalized_msc>=? AND normalized_msc<? AND msc>=? ORDER BY normalized_msc""",(start*1000,end*1000,start*1000)):
            for frame,width in (("M1",60),("M15",900),("H1",3600)):
                t=ms//1000//width*width
                if t+width>end:
                    continue
                b=bars.setdefault((symbol,frame,t),[bid,bid,bid,bid])
                b[1]=max(b[1],bid)
                b[2]=min(b[2],bid)
                b[3]=bid
    for (symbol,frame,t),values in bars.items():
        yield row("market_candles",f"{symbol}-{frame}-{t}",dict(symbol=symbol,frame=frame,ohlc=values),datetime.fromtimestamp(t,UTC))
