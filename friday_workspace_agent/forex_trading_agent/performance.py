"""Read-only ledger projections for the pinned demo account. No broker calls."""
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime
from decimal import Decimal
import json
import sqlite3
import time

if __package__:
    from .time_manager import local_time, utc
else:
    from time_manager import local_time, utc


def day(stamp):
    return local_time(datetime.fromisoformat(stamp)).date().isoformat()


def stats(trades):
    # Ordered by broker close, then ticket. Drawdown starts at zero cumulative net.
    net=peak=drawdown=profits=losses=Decimal(0)
    wins=lost=0
    for trade in trades:
        value=Decimal(str(trade["net_usd"]))
        if not value.is_finite():
            raise ValueError("Invalid broker result")
        wins+=value>0
        lost+=value<0
        profits+=max(0,value)
        losses+=min(0,value)
        net+=value
        peak=max(peak,net)
        drawdown=max(drawdown,peak-net)
    return dict(closed=len(trades),wins=wins,losses=lost,break_even=len(trades)-wins-lost,
                win_rate_pct=round(100*wins/len(trades),2) if trades else None,
                winning_net_usd=float(profits),losing_net_usd=float(losses),
                net_usd=float(net),closed_drawdown_usd=float(drawdown))


def breakdown(trades):
    methods={"direct":[],"reversal":[],"owner":[],"unknown":[]}
    symbols=defaultdict(list)
    for trade in trades:
        methods[trade["method"]].append(trade)
        symbols[trade["symbol"]].append(trade)
    total=stats(trades)
    if all(t.get("gross_usd") is not None for t in trades):
        amounts=[t["gross_usd"] for t in trades]
        total.update(gross_profit_usd=round(sum(max(x,0) for x in amounts),2),
                     gross_loss_usd=round(sum(min(x,0) for x in amounts),2))
    return dict(total=total,by_method={k:stats(v) for k,v in methods.items()},
                by_symbol={k:stats(v) for k,v in symbols.items()})


def build(signals,executor,at):
    today=local_time(at).date().isoformat()
    closed=defaultdict(list)
    activations=defaultdict(Counter)
    opened=[]
    orders={}
    with closing(sqlite3.connect(executor.path.resolve().as_uri()+"?mode=ro",uri=True,timeout=.1)) as db:
        db.execute("BEGIN")
        gross = {}
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reporting_gross'").fetchone():
            gross=dict(db.execute("SELECT signal,gross_usd FROM reporting_gross"))
        rows=db.execute("""SELECT signal,symbol,state,closed,net,method,entry,exit_price,
            exit_reason,remaining,risk,sl,tp,side FROM orders LEFT JOIN entry_methods USING(signal)
            LEFT JOIN lifecycle USING(signal,ticket) LEFT JOIN protections USING(signal)
            WHERE account=? ORDER BY closed,ticket""",(executor.identity,))
        for key,symbol,state,stamp,net,method,entry,exit_price,reason,volume,risk,sl,tp,side in rows:
            orders[key]=state
            item=dict(symbol=symbol,method={"zone":"direct","reversal":"reversal","owner":"owner"}.get(method,"unknown"),
                      side={0:"BUY",1:"SELL"}.get(side),entry=entry)
            if state=="closed":
                item.update(closed_utc=stamp,net_usd=net,gross_usd=gross.get(key),exit_price=exit_price,reason=reason)
                closed[day(stamp)].append(item)
            elif state=="open":
                opened.append(dict(item,remaining=volume,sl=sl,tp=tp,risk_usd=risk))
    for key,raw,status,done in signals.sim.db.execute("SELECT signal,data,status,done FROM watches"):
        data=json.loads(raw)
        stamp=data.get("activation_utc")
        if not stamp:
            stamp=datetime.fromtimestamp(data["start"]/1000,utc(at).tzinfo).isoformat()
        counts=activations[day(stamp)]
        counts["activated"]+=1
        counts[orders.get(key,status)]+=1
        if not done and key not in orders:
            counts["monitoring"]+=1
    days=sorted(set(closed)|set(activations)|{today})
    reports={}
    for date in days:
        reports[date]=dict(scope="XM demo agent",currency="USD",day_colombo=date,
            **breakdown(closed[date]),trades=closed[date],activation_cohort=dict(activations[date]))
    latest=dict(reports[today],all_time=breakdown([t for date in days for t in closed[date]]),
                open_positions=opened,pending=sum(v=="pending" for v in orders.values()),
                reconciliation_block=executor.report.get("block"),
                checked_utc=executor.report.get("checked_utc"),
                exposure_usd=executor.report.get("exposure_usd"))
    return reports,latest


class Reporter:
    def __init__(self,folder):
        self.folder=folder
        self.previous={}
        self.next=0
        self.status="waiting"

    def save(self,name,data,at):
        path=self.folder/name
        temp=path.with_suffix(".tmp")
        temp.write_text(json.dumps(dict(data,generated_utc=utc(at).isoformat()),
                                   indent=2,allow_nan=False),encoding="utf8")
        temp.replace(path)

    def refresh(self,signals,executor,at,snapshot):
        if snapshot["calibration"]["block"]:
            self.next=0
            return "unverified_clock"
        if time.monotonic()<self.next:
            return self.status
        self.next=time.monotonic()+15
        try:
            reports,latest=build(signals,executor,at)
            for date,data in reports.items():
                if self.previous.get(date)!=data or date==latest["day_colombo"]:
                    self.save("demo-"+date+".json",data,at)
            self.save("demo-latest.json",latest,at)
            self.previous=reports
            self.status="updated"
        except Exception as exc:
            self.status="report_error_"+type(exc).__name__
        return self.status
