"""One reserved action at a time per hedging ticket. No retry on lost replies."""
from decimal import Decimal as D
from contextlib import closing
import json
import sqlite3

if __package__:
    from .risk import canonical
    from .preview import plan
else:
    from risk import canonical
    from preview import plan


def remaining(size,stage):
    return size * (D(1),D(".75"),D(".75"),D(".15"))[stage]


def confirm(worker,db,signal,p,target,sl,now,error):
    initial,_,stage,pending=target
    size=D(initial)
    if not pending:
        if D(str(p.volume))!=remaining(size,stage) or p.sl!=sl:
            raise error("position_mismatch")
        return
    if pending!=("tp1","be","tp2")[stage]:
        raise error("invalid_target_state")
    expected=remaining(size,stage+1)
    if D(str(p.volume))!=expected or p.sl!=(p.price_open if stage==1 else sl):
        raise error("awaiting_"+pending)
    if stage==1:
        db.execute("UPDATE protections SET sl=? WHERE signal=?",(p.price_open,signal))
    else:
        a=worker.adapter
        a.health()
        deals=a.api.history_deals_get(position=p.ticket)
        a.health()
        exits=[d for d in deals or () if d.entry==a.api.DEAL_ENTRY_OUT]
        tags={"F1-"+signal[:20]:size*D(".25")}
        if stage==2:
            tags["F2-"+signal[:20]]=size*D(".60")
        if (len({d.ticket for d in exits})!=len(exits)
                or any(d.position_id!=p.ticket or d.magic!=p.magic or d.symbol!=p.symbol
                       or d.type==p.type or d.volume<=0 or d.comment not in tags for d in exits)
                or any(sum(D(str(d.volume)) for d in exits if d.comment==tag)!=amount
                       for tag,amount in tags.items())):
            raise error("partial_history_review")
    changed=db.execute("UPDATE lifecycle SET remaining=?,updated=? WHERE ticket=? AND signal=? AND entry=?",
                       (p.volume,now.isoformat(),p.ticket,signal,p.price_open)).rowcount
    if changed!=1:
        raise error("fill_changed")
    db.execute("UPDATE targets SET stage=stage+1,pending=NULL WHERE signal=?",(signal,))


def manage(worker,ready,clock,magic):
    if clock["block"]:
        return {}
    a=worker.adapter
    api=a.api
    status={}
    with closing(sqlite3.connect(worker.path,timeout=.2)) as db:
        rows=db.execute("""SELECT signal,ticket,symbol,side,sl,tp,entry,initial,ladder,stage,offset_s
            FROM targets JOIN orders USING(signal) JOIN protections USING(signal)
            JOIN lifecycle USING(signal,ticket) WHERE state='open' AND account=?
            AND pending IS NULL AND stage<3 AND NOT EXISTS(
                SELECT 1 FROM admin_actions x WHERE x.ticket=orders.ticket AND x.state_admin='pending')
            ORDER BY ticket""",(worker.identity,)).fetchall()
        for row in rows:
            signal,ticket,symbol,side,sl,tp,entry,initial,ladder,stage,offset=row
            label=str(ticket)
            status[label]="waiting_for_verified_quote"
            quote=ready.get(canonical(symbol))
            if not quote or offset!=clock.get("candidate_seconds"):
                continue
            q,bid,ask,rule=quote
            if (rule.get("broker")!=symbol or rule.get("approved") is not True
                    or not 0<bid<=ask or q.normalized is None
                    or (q.raw-q.normalized).total_seconds()!=offset):
                continue
            levels=list(map(D,json.loads(ladder)))
            price=ask if side else bid
            sign=-1 if side else 1
            goal=D(str(entry)) if stage==1 else levels[stage//2]
            action=("tp1","be","tp2")[stage]
            status[label]="waiting_"+action
            if sign*(price-goal)<0 or q.symbol!=symbol or not q.valid_at(a.utc_now()):
                continue
            info=a.read(api.symbol_info,symbol)
            if (info.name!=symbol or info.custom or not info.visible
                    or info.trade_mode!=api.SYMBOL_TRADE_MODE_FULL or not info.filling_mode & 2):
                status[label]="contract_block"
                continue
            size=D(initial)
            legs=plan(size,D(str(info.volume_min)),D(str(info.volume_step)),len(levels))
            req=dict(position=ticket,symbol=symbol,magic=magic)
            if stage==1:
                distance=max(info.trade_stops_level,info.trade_freeze_level)*D(str(info.point))
                if sign*(price-goal)<=distance or goal%D(str(info.trade_tick_size)):
                    continue
                req.update(action=api.TRADE_ACTION_SLTP,sl=entry,tp=tp)
            else:
                volume=legs[stage//2][1]
                if volume> D(str(info.volume_max)):
                    continue
                req.update(action=api.TRADE_ACTION_DEAL,volume=float(volume),price=float(price),
                           type=api.ORDER_TYPE_BUY if side else api.ORDER_TYPE_SELL,
                           type_filling=api.ORDER_FILLING_IOC,type_time=api.ORDER_TIME_GTC,
                           comment=("F1-" if stage==0 else "F2-")+signal[:20])
            def verified():
                positions=[p for p in a.read(api.positions_get) if p.ticket==ticket]
                if len(positions)!=1:
                    return False
                p=positions[0]
                tick=a.read(api.symbol_info_tick,symbol)
                account,terminal=a.health()
                now=a.utc_now()
                check,_=a.calibration.check(now)
                return (worker.permissions(account,terminal) and not check["block"]
                        and check.get("candidate_seconds")==offset and q.valid_at(now)
                        and tick.time_msc==q.milliseconds and tick.bid==float(bid) and tick.ask==float(ask)
                        and p.magic==magic and p.comment=="FRIDAY-"+signal[:20]
                        and (p.symbol,p.type,p.sl,p.tp,p.price_open)==(symbol,side,sl,tp,entry)
                        and D(str(p.volume))==remaining(size,stage))
            if not verified() or a.read(api.order_check,req).retcode!=0:
                status[label]="precheck_block"
                continue
            with db:
                changed=db.execute("""UPDATE targets SET pending=? WHERE signal=? AND stage=?
                    AND pending IS NULL AND EXISTS(SELECT 1 FROM orders WHERE signal=?
                    AND ticket=? AND state='open' AND account=?) AND NOT EXISTS(
                    SELECT 1 FROM admin_actions WHERE ticket=? AND state_admin='pending')""",
                    (action,signal,stage,signal,ticket,worker.identity,ticket)).rowcount
            if not changed:
                continue
            worker.next_poll=0
            if not verified():
                with db:
                    db.execute("UPDATE targets SET pending=NULL WHERE signal=? AND stage=? AND pending=?",
                               (signal,stage,action))
                status[label]="changed_before_send"
                continue
            status[label]="awaiting_"+action
            # A timeout, rejection or incomplete IOC stays reserved for reconciliation.
            result=api.order_send(req)
            if result is not None and result.retcode!=api.TRADE_RETCODE_DONE:
                status[label]="awaiting_"+action+"_review"
    return status
