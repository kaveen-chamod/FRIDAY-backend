"""Ticket-bound XM demo instructions. Only at_entry may wait for price."""
from contextlib import closing
from datetime import datetime
from decimal import Decimal as D
import hashlib
import sqlite3

if __package__:
    from .risk import canonical
else:
    from risk import canonical


def accept(worker,event,received,signal,ticket,command,magic):
    key=hashlib.sha256(f"{event.chat}/{event.mid}".encode()).hexdigest()
    now=worker.adapter.utc_now()
    if (not event.mid or not event.parent or event.edit or event.authorized is not True
            or event.metadata.get("capture")!="live_post" or event.metadata.get("forwarded")
            or datetime.fromisoformat(event.metadata["received_utc"])<worker.started
            or not event.at<=received<=now or (now-event.at).total_seconds()>5):
        return "owner_review"
    with closing(sqlite3.connect(worker.path,timeout=.2)) as db:
        with db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM admin_actions WHERE id=?",(key,)).fetchone():
                return "duplicate"
            if not db.execute("""SELECT 1 FROM orders WHERE signal=? AND ticket=? AND account=?
                AND state='open'""",(signal,ticket,worker.identity)).fetchone():
                return "owner_review"
            state="armed" if command=="at_entry" else "review"
            if state=="armed" and (not worker.permissions(*worker.adapter.health())
                    or db.execute("SELECT 1 FROM admin_actions WHERE ticket=? AND state_admin='armed'",
                                  (ticket,)).fetchone()):
                return "owner_review"
            db.execute("INSERT INTO admin_actions VALUES(?,?,?,?,?,?,NULL)",
                       (key,signal,ticket,command,event.at.isoformat(),state))
        return attempt(worker,db,key,magic,received)


def attempt(worker,db,key,magic,received=None):
    a=worker.adapter
    api=a.api
    row=db.execute("""SELECT signal,ticket,command,sent,state_admin,symbol,side,sl,tp,
        offset_s,entry,remaining FROM admin_actions JOIN orders USING(signal,ticket)
        JOIN protections USING(signal) JOIN lifecycle USING(signal,ticket)
        WHERE id=? AND account=? AND state='open' AND state_admin IN ('armed','review')
        AND NOT EXISTS(SELECT 1 FROM targets t WHERE t.signal=orders.signal AND t.pending IS NOT NULL)
        AND NOT EXISTS(SELECT 1 FROM admin_actions x WHERE x.ticket=orders.ticket AND x.state_admin='pending')
        """,(key,worker.identity)).fetchone()
    if not row:
        return "owner_review"
    signal,ticket,cmd,sent,state,symbol,side,sl,tp,offset,entry,volume=row
    quote=a.ready.get(canonical(symbol))
    if not quote:
        return state
    q,bid,ask,rule=quote
    price=ask if side else bid
    sign=-1 if side else 1
    if (q.symbol!=symbol or not q.valid_at(a.utc_now()) or rule.get("broker")!=symbol
            or rule.get("approved") is not True or not 0<bid<=ask
            or (q.raw-q.normalized).total_seconds()!=offset
            or q.normalized<datetime.fromisoformat(sent)
            or (received is not None and q.received<received)):
        return state
    if cmd=="at_entry" and sign*(price-D(str(entry)))<0:
        return "armed"
    info=a.read(api.symbol_info,symbol)
    if (info.name!=symbol or info.custom or not info.visible
            or info.trade_mode!=api.SYMBOL_TRADE_MODE_FULL):
        return state
    req=dict(position=ticket,symbol=symbol,magic=magic)
    stop=None
    if cmd in ("close","at_entry"):
        if not info.filling_mode & 2:
            return state
        req.update(action=api.TRADE_ACTION_DEAL,volume=volume,price=float(price),
                   type=api.ORDER_TYPE_BUY if side else api.ORDER_TYPE_SELL,
                   type_filling=api.ORDER_FILLING_IOC,type_time=api.ORDER_TIME_GTC,
                   comment="FA-"+key[:20])
    elif cmd=="be" or cmd.startswith("sl "):
        level=D(str(entry)) if cmd=="be" else D(cmd[3:])
        distance=max(info.trade_stops_level,info.trade_freeze_level)*D(str(info.point))
        if (level<=0 or level%D(str(info.trade_tick_size)) or sign*(price-level)<=distance
                or sign*(level-D(str(sl)))<=0 or sign*(level-D(str(tp)))>=0):
            return "owner_review"
        stop=float(level)
        req.update(action=api.TRADE_ACTION_SLTP,sl=stop,tp=tp)
    else:
        return "owner_review"

    def verified():
        live=[p for p in a.read(api.positions_get) if p.ticket==ticket]
        if len(live)!=1:
            return False
        p=live[0]
        tick=a.read(api.symbol_info_tick,symbol)
        now=a.utc_now()
        clock,_=a.calibration.check(now)
        return (worker.permissions(*a.health()) and not clock["block"]
                and clock.get("candidate_seconds")==offset and q.valid_at(now)
                and (state=="armed" or 0<=(now-datetime.fromisoformat(sent)).total_seconds()<=5)
                and (tick.time_msc,tick.bid,tick.ask)==(q.milliseconds,float(bid),float(ask))
                and p.magic==magic and p.comment=="FRIDAY-"+signal[:20]
                and (p.symbol,p.type,p.price_open,p.volume,p.sl,p.tp)==(symbol,side,entry,volume,sl,tp))

    if not verified() or a.read(api.order_check,req).retcode!=0:
        return state
    with db:
        changed=db.execute("""UPDATE admin_actions SET state_admin='pending',requested_sl=?
            WHERE id=? AND state_admin=? AND NOT EXISTS(
            SELECT 1 FROM targets WHERE signal=? AND pending IS NOT NULL)
            AND NOT EXISTS(SELECT 1 FROM admin_actions WHERE ticket=? AND state_admin='pending')""",
            (stop,key,state,signal,ticket)).rowcount
    if not changed:
        return "owner_review"
    worker.next_poll=0
    if not verified():
        with db:
            db.execute("UPDATE admin_actions SET state_admin=? WHERE id=?",(state,key))
        return state
    worker.report={**worker.report,"block":"admin_confirmation"}
    result=api.order_send(req)
    if result is None or result.retcode!=api.TRADE_RETCODE_DONE:
        return "pending_review"
    return "pending"


def armed(worker,magic):
    with closing(sqlite3.connect(worker.path,timeout=.2)) as db:
        rows=db.execute("SELECT id,ticket FROM admin_actions WHERE state_admin='armed'").fetchall()
        return {str(ticket):attempt(worker,db,key,magic) for key,ticket in rows}
