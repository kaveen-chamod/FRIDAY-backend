"""Phase 22. Separate read-only MT5 client. Never authorize or manage orders."""
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import math
import os
from pathlib import Path
from types import SimpleNamespace
import sqlite3
import time

if __package__:
    from .snapshot_io import replace_snapshot
    from .mt5_adapter import Adapter, running_demo, volume_ok
    from .preview import plan
    from .time_manager import local_time, utc
else:
    from snapshot_io import replace_snapshot
    from mt5_adapter import Adapter, running_demo, volume_ok
    from preview import plan
    from time_manager import local_time, utc

if __package__:
    from . import closure_review
else:
    import closure_review

MAGIC=1310526
ROOT=Path(__file__).resolve().parent
PRIVATE=ROOT/"replay-private"


def reader(path):
    conn=sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=.05)
    conn.row_factory=sqlite3.Row
    return closing(conn)


def finite(x):
    if not isinstance(x,(int,float)) or not math.isfinite(x):
        raise ValueError("invalid amount")
    return x


def pct(value,base):
    return round(value/base*100,3) if base>0 and value is not None else None


def profit(a,side,name,lot,entry,exit_price):
    if min(entry,exit_price,lot)<=0:
        raise ValueError("missing price")
    return finite(a.read(a.api.order_calc_profit,side,name,lot,entry,exit_price))


def estimate(a,account,name,side,lot,entry,sl,targets):
    info=a.read(a.api.symbol_info,name)
    if info.name!=name or info.custom or not info.visible or not volume_ok(info,lot):
        raise ValueError("contract")
    legs=plan(Decimal(str(lot)),Decimal(str(info.volume_min)),Decimal(str(info.volume_step)),len(targets))
    loss=-profit(a,side,name,lot,entry,sl)
    gains=[profit(a,side,name,float(v),entry,targets[n-1]) for n,v in legs]
    if loss<=0 or min(gains)<=0:
        raise ValueError("outside signal")
    margin=finite(a.read(a.api.order_calc_margin,side,name,lot,entry))
    if margin<0:
        raise ValueError("margin")
    return dict(symbol=name,side="BUY" if side==0 else "SELL",lot=lot,entry=entry,sl=sl,
                loss=round(loss,2),reward=round(sum(gains),2),rr=round(sum(gains)/loss,3),
                risk_pct=pct(loss,account.balance),margin=round(margin,2),
                free_after=round(account.margin_free-margin,2))


def links(rows):
    shared=defaultdict(list)
    for r in rows:
        name=r["symbol"]
        sign=1 if r["side"]=="BUY" else -1
        base,quote=("XAU","USD") if name=="GOLD" else (name[:3],name[3:])
        if len(base)==len(quote)==3 and name.isalpha():
            shared[base].append((name,sign))
            shared[quote].append((name,-sign))
    result=[]
    for i,x in enumerate(rows):
        for y in rows[i+1:]:
            if x["symbol"]==y["symbol"]:
                result.append(x["symbol"]+(" same direction" if x["side"]==y["side"] else " opposite directions"))
    for code,items in shared.items():
        for sign in (1,-1):
            if len({n for n,s in items if s==sign})>1:
                result.append(code+(" long" if sign==1 else " short"))
    return sorted(set(result))


def ledger(root,account):
    with reader(root/"demo_orders.sqlite3") as db:
        return {r["ticket"]:dict(r) for r in db.execute("""SELECT o.ticket,o.signal,o.symbol,
            p.side,p.sl,p.tp,l.entry,l.remaining,t.initial,t.ladder,t.stage,t.pending,
            EXISTS(SELECT 1 FROM admin_actions a WHERE a.signal=o.signal AND state_admin='pending') admin_pending
            FROM orders o LEFT JOIN protections p USING(signal) LEFT JOIN lifecycle l USING(signal,ticket)
            LEFT JOIN targets t USING(signal) WHERE o.account=? AND o.state='open'""",(account,))}


def portfolio(a,account,positions,expected):
    rows=[]
    issues=[]
    seen=set()
    for p in positions:
        exp=expected.get(p.ticket)
        agent=bool(exp or p.magic==MAGIC)
        seen.add(p.ticket)
        flags=[]
        if agent:
            if not exp or p.magic!=MAGIC:
                flags.append("ticket/magic")
            else:
                if p.symbol!=exp["symbol"] or p.type!=exp["side"] or p.price_open!=exp["entry"]:
                    flags.append("identity")
                if not exp.get("pending") and not exp.get("admin_pending"):
                    for field,actual in (("sl",p.sl),("tp",p.tp),("remaining",p.volume)):
                        if actual!=exp[field]:
                            flags.append(field)
                    if exp.get("initial"):
                        stage=exp["stage"]
                        expected_volume=Decimal(exp["initial"])*Decimal(("1",".75",".75",".15")[stage])
                        if expected_volume!=Decimal(str(p.volume)):
                            flags.append("partial volume")
                        if stage>=2 and (p.sl-p.price_open)*(1 if p.type==0 else -1)<0:
                            flags.append("break-even")
            if p.sl<=0 or p.tp<=0:
                flags.append("missing SL/TP")
            if flags:
                issues.append(f"{p.symbol} #{p.ticket} "+", ".join(flags))
        loss=reward=None
        try:
            if p.sl>0:
                loss=round(max(0,-profit(a,p.type,p.symbol,p.volume,p.price_open,p.sl)),2)
            if p.tp>0:
                if exp and exp.get("initial"):
                    info=a.read(a.api.symbol_info,p.symbol)
                    levels=list(map(float,json.loads(exp["ladder"])))
                    legs=plan(Decimal(exp["initial"]),Decimal(str(info.volume_min)),Decimal(str(info.volume_step)),len(levels))
                    start=(0,1,1,2)[exp["stage"]]
                    reward=round(sum(profit(a,p.type,p.symbol,float(v),p.price_open,levels[n-1])
                                     for n,v in legs[start:]),2)
                else:
                    reward=round(profit(a,p.type,p.symbol,p.volume,p.price_open,p.tp),2)
        except (ValueError,ConnectionError,ArithmeticError):
            pass
        pending=bool(exp and (exp.get("pending") or exp.get("admin_pending")))
        rows.append(dict(ticket=p.ticket,symbol=p.symbol,agent=agent,side="BUY" if p.type==0 else "SELL",
                         lot=p.volume,entry=p.price_open,sl=p.sl,tp=p.tp,loss=loss,reward=reward,
                         risk_pct=pct(loss,account.balance),rr=round(reward/loss,2) if loss and reward is not None else None,
                         protection="review" if flags else "pending" if pending else "matched" if agent else "external"))
    for ticket in expected.keys()-seen:
        reason=closure_review.confirmed_exit(a,ticket,expected[ticket],MAGIC)
        if reason not in ("tp","sl","manual"):
            issues.append(f"#{ticket} missing position")
    def total(group):
        return None if any(r["loss"] is None for r in group) else round(sum(r["loss"] for r in group),2)
    own=[r for r in rows if r["agent"]]
    external=[r for r in rows if not r["agent"]]
    loss=None if issues else total(own)
    return dict(positions=rows,issues=issues,links=links(own),agent_loss=loss,
                external_loss=total(external),total_loss=None if issues else total(rows),
                risk_pct=pct(loss,account.balance),balance_after=round(account.balance-loss,2) if loss is not None else None)


def drawdown(db,account,now,balance,equity):
    finite(balance)
    finite(equity)
    db.execute("""CREATE TABLE IF NOT EXISTS equity_samples(account TEXT,minute INTEGER,
        balance REAL,equity REAL,PRIMARY KEY(account,minute))""")
    minute=int(now.timestamp()//60)*60
    db.execute("INSERT OR IGNORE INTO equity_samples VALUES(?,?,?,?)",(account,minute,balance,equity))
    db.execute("DELETE FROM equity_samples WHERE account=? AND minute<?",(account,minute-366*86400))
    db.execute("""CREATE TABLE IF NOT EXISTS peaks(account TEXT,period TEXT,start TEXT,peak REAL,
        worst REAL,worst_pct REAL,trough REAL,PRIMARY KEY(account,period))""")
    day=local_time(now).date()
    result={}
    for period,start in (("day",str(day)),("week",str(day-timedelta(days=day.weekday()))),
                         ("month",str(day.replace(day=1))),("all","first observation")):
        row=db.execute("SELECT start,peak,worst,worst_pct,trough FROM peaks WHERE account=? AND period=?",
                       (account,period)).fetchone()
        peak,worst,worst_pct,trough=row[1:] if row and row[0]==start else (equity,0,0,equity)
        recovered=100.0 if equity>=peak and peak>trough else None
        if equity>=peak:
            peak=trough=equity
        trough=min(trough,equity)
        drop=peak-equity
        worst=max(worst,drop)
        worst_pct=max(worst_pct,pct(drop,peak) or 0)
        result[period]=dict(peak=peak,drop=round(drop,2),drop_pct=pct(drop,peak),max_usd=round(worst,2),
                            max_pct=worst_pct,recovered_pct=recovered or pct(equity-trough,peak-trough))
        db.execute("INSERT OR REPLACE INTO peaks VALUES(?,?,?,?,?,?,?)",
                   (account,period,start,peak,worst,worst_pct,trough))
    result["floating_loss"]=round(max(0,balance-equity),2)
    return result



def candidates(a,account,root,market,at):
    result=[]
    eligible={w["signal"] for w in market.get("signal_watches",[]) if not w["done"]
              and w["status"] not in ("owner_review","history_review","capacity_review")}
    if not eligible or market["calibration"]["block"]:
        return result
    with reader(root/"demo_signals.sqlite3") as db:
        setups=db.execute("SELECT signal,signature,data FROM watches JOIN setups USING(root) WHERE done=0").fetchall()
    for key,raw,state in setups:
        if key not in eligible or json.loads(state)["account"]!=a.config["login_sha256"]:
            continue
        pair,direction,low,high,sl,*targets=json.loads(raw)
        name="GOLD" if pair=="XAUUSD" else pair
        q=market["quotes"].get(name)
        if not q or not q["eligible"]:
            continue
        stamp=utc(datetime.fromisoformat(q["timing"]["normalized_utc"]))
        if not -.25<=(at-stamp).total_seconds()<=5:
            continue
        side=0 if direction=="BUY" else 1
        try:
            volume=json.loads(state).get("signal_lot",os.getenv("FOREX_DEMO_LOT","0.01"))
            if not volume:
                continue
            row=estimate(a,account,name,side,float(volume),
                         q["ask" if side==0 else "bid"],float(sl),list(map(float,targets)))
            result.append(dict(row,ref=key[:10]))
        except (ValueError,ConnectionError,ArithmeticError):
            continue
    return result


def quality(a,obs):
    x=obs
    side=x["side"]
    sign=1 if side==0 else -1
    spread=x["ask"]-x["bid"]
    diff=(x["fill"]-x["requested"])*sign
    amount=lambda start,end: profit(a,side,x["symbol"],x["lot"],start,end)
    spread_cost=abs(amount(x["ask"],x["bid"]))
    slip_cost=amount(x["requested"],x["fill"]) if diff else 0
    sent=utc(datetime.fromisoformat(x["submitted"]))
    activated=utc(datetime.fromisoformat(x["activated"]))
    received=utc(datetime.fromisoformat(x["received"])) if x.get("received") else None
    fill=None
    if x["broker_raw_msc"]:
        fill=datetime.fromtimestamp((x["broker_raw_msc"]-x["offset_ms"])/1000,timezone.utc).isoformat()
    preview=None
    if x.get("balance"):
        try:
            account=SimpleNamespace(balance=x["balance"],margin_free=x["free_margin"])
            preview=estimate(a,account,x["symbol"],side,x["lot"],x["requested"],x["sl"],x["targets"])
        except (ValueError,ConnectionError,ArithmeticError):
            pass
    return dict(x,preview=preview,spread=round(spread,8),slippage=round(diff,8),spread_usd=round(spread_cost,2),
                slippage_usd=round(slip_cost,2),fill_utc=fill,
                activation_to_submit_s=round((sent-activated).total_seconds(),3),
                receive_to_submit_s=round((sent-received).total_seconds(),3) if received else None)


def execution_history(a,db,market,identity,root,now):
    db.execute("""CREATE TABLE IF NOT EXISTS fills(account TEXT,ticket INTEGER,day TEXT,data TEXT,
               PRIMARY KEY(account,ticket))""")
    for x in market.get("entry_observations",[]):
        if db.execute("SELECT 1 FROM fills WHERE account=? AND ticket=?",(identity,x["ticket"])).fetchone():
            continue
        with reader(root/"demo_orders.sqlite3") as orders:
            match=orders.execute("""SELECT symbol,entry FROM orders JOIN lifecycle USING(signal,ticket)
                WHERE account=? AND ticket=? AND state IN ('open','closed')""",(identity,x["ticket"])).fetchone()
        if not match or tuple(match)!=(x["symbol"],x["fill"]):
            continue
        try:
            data=quality(a,x)
            day=local_time(datetime.fromisoformat(x["submitted"])).date().isoformat()
            db.execute("INSERT OR IGNORE INTO fills VALUES(?,?,?,?)",
                       (identity,x["ticket"],day,json.dumps(data,allow_nan=False)))
        except (ValueError,ConnectionError,ArithmeticError):
            continue
    today=local_time(now).date().isoformat()
    rows=[json.loads(raw) for raw, in db.execute(
        "SELECT data FROM fills WHERE account=? AND day=? ORDER BY rowid DESC",(identity,today))]
    return dict(count=len(rows),spread_usd=round(sum(r["spread_usd"] for r in rows),2),
                slippage_usd=round(sum(r["slippage_usd"] for r in rows),2),recent=rows[:5])


def sample(a,root,market,now):
    stamp=utc(datetime.fromisoformat(market["read_utc"]))
    if not all(market.get(k) is True for k in ("demo","hedging","connected")) or not -5<=(now-stamp).total_seconds()<=15:
        raise ValueError("unverified feed")
    ident=a.config["login_sha256"]
    account,_=a.health()
    positions=a.read(a.api.positions_get)
    expected=ledger(root,ident)
    report=portfolio(a,account,positions,expected)
    stable=not market["calibration"]["block"]
    at=now+timedelta(seconds=market["calibration"]["utc_correction_seconds"]) if stable else now
    report.update(observed=now.isoformat(),verified_time=stable,
                  balance=account.balance,equity=account.equity,free_margin=account.margin_free,
                  candidates=candidates(a,account,root,market,at) if stable else [])
    a.health()
    if stable:
        with closing(sqlite3.connect(root/"risk-history.sqlite3",timeout=.2)) as db,db:
            report["drawdown"]=drawdown(db,ident,at,account.balance,account.equity)
            report["execution"]=execution_history(a,db,market,ident,root,at)
    a.health()
    return report


def main():
    import ctypes
    import msvcrt
    import sys
    import MetaTrader5 as mt5
    if sys.argv[1:]!=["--worker"] or not os.getenv("FOREX_SYNC_PID"):
        return
    handle=ctypes.c_void_p(msvcrt.get_osfhandle(sys.stdin.fileno()))
    cfg=json.loads((ROOT/"mt5.local.json").read_text(encoding="utf-8-sig"))
    if cfg["server"]!="XMGlobal-MT5 10":
        return
    adapter=Adapter(mt5,cfg)
    attached=False
    path=PRIVATE/"risk.live.json"
    try:
        while ctypes.windll.kernel32.PeekNamedPipe(handle,None,0,None,None,None):
            try:
                market=json.loads((PRIVATE/"market.live.json").read_text(encoding="utf8"))
                if not attached:
                    stamp=utc(datetime.fromisoformat(market["read_utc"]))
                    if not market.get("demo") or not -5<=(datetime.now(timezone.utc)-stamp).total_seconds()<=15:
                        raise ValueError("no fresh demo feed")
                    running_demo(cfg)
                    attached=mt5.initialize(cfg["terminal"],timeout=5000)
                    if not attached:
                        raise ConnectionError
                data=sample(adapter,PRIVATE,market,datetime.now(timezone.utc))
                payload=json.dumps(data,allow_nan=False)
            except Exception as exc:
                payload=json.dumps(dict(error=type(exc).__name__))
                if attached:
                    mt5.shutdown()
                    attached=False
            tmp=path.with_suffix(".tmp")
            tmp.write_text(payload,encoding="utf8")
            replace_snapshot(tmp,path)
            time.sleep(5)
    finally:
        if attached:
            mt5.shutdown()


if __name__=="__main__":
    main()
