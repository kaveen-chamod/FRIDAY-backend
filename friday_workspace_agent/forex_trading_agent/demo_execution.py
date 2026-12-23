"""XM demo-only IOC execution. No replay of stored requests."""
import os
import sqlite3
import math
import time
from datetime import datetime, timezone, timedelta
from contextlib import closing
from decimal import Decimal
import hashlib
if __package__:
    from . import closure_review
else:
    import closure_review
import json

if __package__:
    from .preview import plan
    from . import demo_targets, demo_admin
    from .time_manager import local_time
    from .risk import canonical
else:
    from preview import plan
    import demo_targets
    import demo_admin
    from time_manager import local_time
    from risk import canonical

MAGIC = 1310526
EXECUTION_ENABLED = os.environ.get("FOREX_DEMO_EXECUTION_ENABLED","").lower()=="true"


def record_candidate(sim, seq, event, received, at, adapter=None):
    """Record paper previews or submit from the dedicated signal ledger only."""
    db = sim.db
    root = db.execute("SELECT root FROM events WHERE id=?", (sim.cursor,)).fetchone()[0]
    setup = json.loads(db.execute("SELECT signature FROM setups WHERE root=?",(root,)).fetchone()[0])
    snap = sim.market.last[setup[0]]
    original = next(k for k,v in sim.ids.items() if v==root)
    key = hashlib.sha256(f"{event.chat}/{original}".encode()).hexdigest()
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS demo_candidates(
            signal TEXT PRIMARY KEY, activation_row INTEGER, payload TEXT, status TEXT)""")
        payload = dict(signature=setup,lot=str(sim.market.lot),symbol=snap.symbol,
                       telegram_utc=event.at.isoformat(),telegram_local=local_time(event.at).isoformat(),
                       received_utc=received.isoformat(),observed_utc=at.isoformat(),
                       decision_delay_ms=round((at-event.at).total_seconds()*1000),
                       quote=snap.quote.audit())
        if not sim.market.validate_only:
            payload["exposure_usd"]=str(sim.book.portfolio.combined())
        status="disabled"
        executor=getattr(adapter,"executor",None)
        if executor is not None and sim.market.validate_only:
            try:
                status=executor.submit(key,setup,sim.market.lot,snap,sim.market.rules[setup[0]],
                                       event,received,locked=sim.book.global_hold or root in sim.book.holds)
            except Exception as exc:
                status="blocked_"+type(exc).__name__
            executor.status=status
        elif adapter is not None:
            try:
                seen = {key} if db.execute("SELECT 1 FROM demo_candidates WHERE signal=?",
                                            (key,)).fetchone() else set()
                request = prepare(adapter,key,setup,sim.market.lot,snap,sim.market.rules[setup[0]],
                                  at,locked=sim.book.daily(at)[1],active=(),seen=seen)
                payload["request_preview"] = request
            except Exception as exc:
                payload["preview_blocked"] = type(exc).__name__
        db.execute("INSERT OR IGNORE INTO demo_candidates VALUES(?,?,?,?)",
                   (key,seq,json.dumps(payload),status))


def prepare(adapter, signal, signature, lot, snap, rule, at, *, locked, active, seen,expected_lot=None):
    """Build an IOC market request for a fresh decision, never replay a saved candidate."""
    account, terminal = adapter.health()
    api = adapter.api
    if (not signal or signal in seen or locked
            or len(active)>=2 or snap.margin_mode!="hedging"
            or not snap.quote or not snap.quote.valid_at(at)
            or snap.at>at or (at-snap.at).total_seconds()>1
            or snap.check(signature,locked)!="activation_seen"):
        raise ValueError("Ineligible demo decision")
    pair,side,lo,hi,sl,*tp=signature
    size=Decimal(str(lot))
    if (canonical(snap.symbol)!=pair or side not in ("BUY","SELL")
            or size!=Decimal(expected_lot if expected_lot is not None else os.getenv("FOREX_DEMO_LOT","0.01")) or not tp or rule.get("approved") is not True
            or rule["broker"]!=snap.symbol or rule["visible"] is not True
            or snap.ask-snap.bid>Decimal(str(rule["max_spread"]))):
        raise ValueError("Unsupported demo plan")
    positions=adapter.read(api.positions_get)
    tickets={p.ticket for p in positions if p.magic==MAGIC}
    if tickets!=set(active) or len(tickets)>=2:
        raise ValueError("Reconcile demo tickets first")
    info=adapter.read(api.symbol_info,snap.symbol)
    price=snap.ask if side=="BUY" else snap.bid
    sign=1 if side=="BUY" else -1
    close_side=snap.bid if side=="BUY" else snap.ask
    tick=Decimal(str(info.trade_tick_size))
    legs=plan(size,Decimal(str(info.volume_min)),Decimal(str(info.volume_step)),len(tp))
    stop,target=Decimal(sl),Decimal(tp[legs[-1][0]-1])
    if (tick<=0 or any(Decimal(tp[n-1])%tick for n,_ in legs)
            or any(sign*(Decimal(y)-Decimal(x))<=0 for x,y in zip([price]+tp,tp))):
        raise ValueError("Invalid target ladder")
    minimum=Decimal(str(info.point))*info.trade_stops_level
    if (not info.visible or info.custom or info.name!=snap.symbol or not info.filling_mode & 2
            or info.trade_mode!=api.SYMBOL_TRADE_MODE_FULL or not 0<info.volume_min<=float(size)<=info.volume_max
            or (size-Decimal(str(info.volume_min)))%Decimal(str(info.volume_step))
            or tick<=0 or any(x%tick for x in (price,stop,target))
            or sign*(close_side-stop)<=minimum or sign*(target-price)<=minimum):
        raise ValueError("Invalid contract or protection")
    estimate=adapter.estimate(snap.symbol,side,float(size),float(price),float(stop),quote=snap.quote)
    if estimate["margin"]>account.margin_free:
        raise ValueError("Insufficient free margin")
    return dict(action=api.TRADE_ACTION_DEAL,symbol=snap.symbol,volume=float(size),
                type=api.ORDER_TYPE_BUY if side=="BUY" else api.ORDER_TYPE_SELL,
                price=float(price),sl=float(stop),tp=float(target),magic=MAGIC,
                comment="FRIDAY-"+signal[:20],type_time=api.ORDER_TIME_GTC,
                type_filling=api.ORDER_FILLING_IOC)


def dispatch(*args,**kwargs):
    raise PermissionError("Direct dispatch prohibited. Fresh demo signal required.")


class DemoExecutor:
    """Keep a durable, account-scoped reservation before crossing the MT5 boundary."""
    def __init__(self,adapter,path):
        self.adapter=adapter
        self.path=path
        self.status="waiting_for_new_signal"
        self.started=datetime.now(timezone.utc)
        self.identity=adapter.config["login_sha256"]
        self.next_poll=0
        self.report={"block":"awaiting_reconciliation"}
        with closing(sqlite3.connect(path)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS entry_methods(
                    signal TEXT PRIMARY KEY, method TEXT NOT NULL, activated_utc TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS admin_actions(
                    id TEXT PRIMARY KEY,signal TEXT,ticket INTEGER,command TEXT,sent TEXT,
                    state_admin TEXT,requested_sl REAL);
                CREATE UNIQUE INDEX IF NOT EXISTS admin_pending_ticket
                    ON admin_actions(ticket) WHERE state_admin='pending';
                CREATE TABLE IF NOT EXISTS targets(
                    signal TEXT PRIMARY KEY, initial TEXT, ladder TEXT,
                    stage INTEGER DEFAULT 0, pending TEXT);
                CREATE TABLE IF NOT EXISTS orders(
                    signal TEXT PRIMARY KEY, account TEXT, symbol TEXT, state TEXT,
                    ticket INTEGER UNIQUE, created TEXT, risk REAL, combined REAL,
                    retcode INTEGER, closed TEXT, net REAL);
                CREATE TABLE IF NOT EXISTS reporting_gross(
                    signal TEXT PRIMARY KEY, gross_usd REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS protections(
                    signal TEXT PRIMARY KEY, side INTEGER, sl REAL, tp REAL, offset_s INTEGER);
                CREATE TABLE IF NOT EXISTS lifecycle(
                    ticket INTEGER PRIMARY KEY, signal TEXT UNIQUE NOT NULL, entry REAL NOT NULL,
                    remaining REAL NOT NULL, exit_price REAL, exit_reason TEXT,
                    first_seen TEXT NOT NULL, updated TEXT NOT NULL);
            """)

    def permissions(self,a,t):
        return (EXECUTION_ENABLED and a.trade_mode==self.adapter.api.ACCOUNT_TRADE_MODE_DEMO
                and a.margin_mode==self.adapter.api.ACCOUNT_MARGIN_MODE_RETAIL_HEDGING
                and a.server==self.adapter.config["server"]=="XMGlobal-MT5 10"
                and a.company=="XM Global Limited" and a.currency=="USD"
                and hashlib.sha256(str(a.login).encode("ascii")).hexdigest()==self.identity
                and a.trade_allowed is True and a.trade_expert is True and t.connected is True
                and t.trade_allowed is True and t.tradeapi_disabled is False)

    def track_open(self,db,signal,p,now):
        entry=p.price_open
        if not math.isfinite(entry) or entry<=0 or p.type not in (0,1):
            raise RecoveryError("invalid_fill")
        protected=p.sl>=entry if p.type==0 else p.sl<=entry
        if protected and not db.execute("""SELECT 1 FROM targets WHERE signal=? AND stage>=2
                UNION ALL SELECT 1 FROM admin_actions WHERE signal=? AND state_admin='confirmed'
                AND requested_sl=?""",(signal,signal,p.sl)).fetchone():
            raise RecoveryError("unexpected_break_even")
        if not (max(entry,p.sl)<p.tp if p.type==0 else p.tp<min(entry,p.sl)):
            raise RecoveryError("invalid_protection")
        previous=db.execute("SELECT entry,remaining FROM lifecycle WHERE ticket=?",(p.ticket,)).fetchone()
        if previous and previous!=(entry,p.volume):
            raise RecoveryError("fill_changed")
        loss=0 if protected else -self.adapter.read(self.adapter.api.order_calc_profit,p.type,p.symbol,p.volume,entry,p.sl)
        if not math.isfinite(loss) or (not protected and loss<=0):
            raise RecoveryError("invalid_stop_exposure")
        stamp=now.isoformat()
        if not previous:
            db.execute("INSERT INTO lifecycle VALUES(?,?,?,?,NULL,NULL,?,?)",
                       (p.ticket,signal,entry,p.volume,stamp,stamp))
        db.execute("UPDATE orders SET risk=? WHERE signal=? AND risk IS NOT ?",(loss,signal,loss))

    def track_close(self,db,signal,ticket,entry,exits,now):
        previous=db.execute("SELECT entry FROM lifecycle WHERE ticket=?",(ticket,)).fetchone()
        if (previous and previous[0]!=entry.price or
                any(not math.isfinite(d.price) or d.price<=0 for d in [entry,*exits])):
            raise RecoveryError("invalid_deal_price")
        price=sum(d.volume*d.price for d in exits)/entry.volume
        last=max(exits,key=lambda d:(d.time_msc,d.ticket))
        api=self.adapter.api
        reason=closure_review.close_reason(api,last.reason)
        stamp=now.isoformat()
        db.execute("""INSERT INTO lifecycle VALUES(?,?,?,0,?,?,?,?)
            ON CONFLICT(ticket) DO UPDATE SET remaining=0,exit_price=excluded.exit_price,
            exit_reason=excluded.exit_reason,updated=excluded.updated""",
            (ticket,signal,entry.price,price,reason,stamp,stamp))

    def admin_instruction(self,event,received,signal,ticket,command):
        try:
            return demo_admin.accept(self,event,received,signal,ticket,command,MAGIC)
        except Exception:
            self.next_poll=0
            self.report={"block":"admin_review"}
            return "owner_review"

    def manage_targets(self,clock,ready):
        try:
            self.admin_waiting=demo_admin.armed(self,MAGIC)
            actions=demo_targets.manage(self,ready,clock,MAGIC)
            if any(v.startswith("awaiting_") for v in actions.values()):
                self.report={**self.report,"block":"target_confirmation"}
            return actions
        except Exception as exc:
            self.next_poll=0
            self.report={"block":"target_management_review"}
            return {"error":type(exc).__name__}

    def poll(self, clock):
        seconds=clock.get("candidate_seconds")
        if clock["block"] or seconds not in (0,7200,10800):
            self.next_poll=0
            self.report={"block":"unverified_clock"}
            return self.report
        if time.monotonic()<self.next_poll:
            return self.report
        self.next_poll=time.monotonic()+2
        now=self.adapter.utc_now()
        self.issues=[]
        try:
            with closing(sqlite3.connect(self.path,timeout=.2)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                try:
                    active=self.reconcile(db,now,timedelta(seconds=seconds))
                except RecoveryError as exc:
                    if not self.issues:
                        raise
                    # Persist independently verified siblings, keep all new entries blocked.
                    self.adapter.health()
                    self.report=dict(block=str(exc),issues=self.issues,checked_utc=now.isoformat())
                    return self.report
                self.adapter.health()
                losses=self.daily_losses(db,now)
                block="daily_loss_lock" if losses>=3 else "capacity" if len(active)>=2 else None
                self.report=dict(block=block,open_count=len(active),losses=losses,
                                 checked_utc=now.isoformat())
                rows=db.execute("""SELECT ticket,symbol,side,entry,remaining,sl,tp,risk
                    FROM orders JOIN lifecycle USING(signal,ticket)
                    JOIN protections USING(signal) WHERE state='open' ORDER BY ticket""")
                keys=("ticket","symbol","side","entry","remaining","sl","tp","risk_usd")
                positions=[dict(zip(keys,row)) for row in rows]
                self.report.update(positions=positions,exposure_usd=sum(p["risk_usd"] for p in positions))
                recent=db.execute("""SELECT ticket,symbol,entry,exit_price,exit_reason,closed,net
                    FROM orders JOIN lifecycle USING(signal,ticket) WHERE state='closed'
                    ORDER BY closed DESC,ticket DESC LIMIT 10""")
                fields=("ticket","symbol","entry","exit","reason","closed_utc","net_usd")
                self.report["recent_closed"]=[dict(zip(fields,row)) for row in recent]
                self.report["admin_actions"]=[dict(ticket=t,command=c,status=s) for t,c,s in db.execute(
                    "SELECT ticket,command,state_admin FROM admin_actions ORDER BY rowid DESC LIMIT 10")]
        except Exception as exc:
            reason=str(exc) if type(exc) is RecoveryError else type(exc).__name__
            self.report=dict(block=reason,checked_utc=now.isoformat())
        return self.report

    def recover_ticket(self,signal,symbol,created,positions,now,offset,size):
        a=self.adapter
        tag="FRIDAY-"+signal[:20]
        start=datetime.fromisoformat(created)
        if not timedelta(0)<=now-start<=timedelta(days=7):
            raise RecoveryError("pending_review")
        deals=a.read(a.api.history_deals_get,start+offset-timedelta(seconds=5),
                     now+offset+timedelta(seconds=2))
        matches=[d for d in deals if d.magic==MAGIC and d.comment==tag
                 and d.symbol==symbol and d.entry==a.api.DEAL_ENTRY_IN]
        live=[p.ticket for p in positions.values() if p.comment==tag]
        if (len(matches)!=1 or matches[0].volume!=float(size) or not matches[0].position_id
                or matches[0].position_id!=matches[0].order
                or (live and live!=[matches[0].position_id])):
            raise RecoveryError("pending_review")
        return matches[0]

    def reconcile(self,db,now,offset):
        a=self.adapter
        positions={p.ticket:p for p in a.read(a.api.positions_get) if p.magic==MAGIC}
        if db.execute("SELECT 1 FROM orders WHERE account IS NOT ?",(self.identity,)).fetchone():
            raise RecoveryError("account_mismatch")
        if any(p.magic==MAGIC for p in a.read(a.api.orders_get)):
            raise RecoveryError("unexpected_working_order")
        rows=db.execute("""SELECT signal,ticket,symbol,state,created,side,sl,tp,offset_s
            FROM orders LEFT JOIN protections USING(signal) WHERE state IN ('pending','open')""").fetchall()
        issues=[]
        for row in rows:
            db.execute("SAVEPOINT ticket_check")
            try:
                self.check_ticket(db,now,offset,positions,row)
            except RecoveryError as exc:
                db.execute("ROLLBACK TO ticket_check")
                issues.append(dict(ticket=row[1],reason=str(exc)))
            finally:
                db.execute("RELEASE ticket_check")
        if issues:
            self.issues=issues
            raise RecoveryError(issues[0]["reason"])
        active={r[0] for r in db.execute("SELECT ticket FROM orders WHERE state='open'")}
        if active!=set(positions):
            raise RecoveryError("unknown_agent_position")
        return active

    def check_ticket(self,db,now,offset,positions,row):
        a=self.adapter
        signal,ticket,symbol,state,created,side,sl,tp,seconds=row
        target=db.execute("SELECT initial,ladder,stage,pending FROM targets WHERE signal=?",(signal,)).fetchone()
        size=Decimal(target[0]) if target else Decimal(".01")
        if seconds is not None and seconds!=offset.total_seconds():
            raise RecoveryError("offset_review")
        if state=="pending":
            if side is None:
                raise RecoveryError("legacy_pending_review")
            entry=self.recover_ticket(signal,symbol,created,positions,now,offset,size)
            if entry.type!=side:
                raise RecoveryError("direction_mismatch")
            ticket=entry.position_id
            db.execute("UPDATE orders SET ticket=?,state='open' WHERE signal=?",(ticket,signal))
        if ticket in positions:
            p=positions[ticket]
            if side is None:
                raise RecoveryError("legacy_protection_review")
            if (p.symbol!=symbol or p.sl<=0 or p.tp<=0
                    or not math.isfinite(p.sl+p.tp)
                    or (p.type,p.tp)!=(side,tp)
                    or p.comment!="FRIDAY-"+signal[:20]):
                raise RecoveryError("position_mismatch")
            action=db.execute("SELECT id,requested_sl FROM admin_actions WHERE ticket=? AND signal=? AND state_admin='pending'",
                              (ticket,signal)).fetchone()
            if action:
                if p.sl!=action[1]:
                    raise RecoveryError("admin_confirmation")
                sl=p.sl
                db.execute("UPDATE protections SET sl=? WHERE signal=?",(sl,signal))
                db.execute("UPDATE admin_actions SET state_admin='confirmed' WHERE id=?",(action[0],))
            if target:
                demo_targets.confirm(self,db,signal,p,target,sl,now,RecoveryError)
                if (p.sl>=p.price_open if side==0 else p.sl<=p.price_open):
                    db.execute("UPDATE targets SET stage=2 WHERE signal=? AND stage=1 AND pending IS NULL",(signal,))
            elif p.volume!=.01 or p.sl!=sl:
                raise RecoveryError("position_mismatch")
            self.track_open(db,signal,p,now)
            return
        a.health()
        deals=a.api.history_deals_get(position=ticket)
        a.health()
        if not deals:
            raise RecoveryError("missing_history")
        exits=[d for d in deals if d.entry==a.api.DEAL_ENTRY_OUT]
        entries=[d for d in deals if d.entry==a.api.DEAL_ENTRY_IN]
        if (len(entries)!=1 or len(exits)+1!=len(deals)
                or any(d.position_id!=ticket or d.symbol!=symbol or d.volume<=0 for d in deals)
                or len({d.ticket for d in deals})!=len(deals)
                or entries[0].magic!=MAGIC or entries[0].volume!=float(size)
                or entries[0].comment!="FRIDAY-"+signal[:20]
                or (side is not None and entries[0].type!=side)
                or sum(Decimal(str(d.volume)) for d in exits)!=size):
            raise RecoveryError("incomplete_history")
        self.track_close(db,signal,ticket,entries[0],exits,now)
        net=round(sum(d.profit+d.commission+d.swap+d.fee for d in deals),2)
        end=datetime.fromtimestamp(max(d.time_msc for d in exits)/1000,timezone.utc)-offset
        if (not math.isfinite(net) or end>now+timedelta(milliseconds=250)
                or end<datetime.fromisoformat(created)
                or any(d.time_msc<entries[0].time_msc for d in exits)):
            raise RecoveryError("inconsistent_closure")
        db.execute("UPDATE orders SET state='closed',closed=?,net=? WHERE signal=?",
                   (end.isoformat(),net,signal))
        # Reporting only. Risk counters continue using the reconciled net amount.
        db.execute("INSERT OR REPLACE INTO reporting_gross VALUES(?,?)",
                   (signal,round(sum(d.profit for d in deals),2)))
        for key, in db.execute("SELECT id FROM admin_actions WHERE signal=? AND state_admin IN ('pending','armed')",
                               (signal,)).fetchall():
            matched=any(d.magic==MAGIC and d.comment=="FA-"+key[:20] for d in exits)
            db.execute("UPDATE admin_actions SET state_admin=? WHERE id=?",
                       ("confirmed" if matched else "position_closed",key))

    @staticmethod
    def daily_losses(db,now):
        midnight=local_time(now).replace(hour=0,minute=0,second=0,microsecond=0).astimezone(timezone.utc)
        losses=0
        for net, in db.execute("SELECT net FROM orders WHERE closed>=? ORDER BY closed,ticket",
                               (midnight.isoformat(),)):
            losses=0 if net>0 else losses+int(net<0)
            if losses>=3:
                break
        return losses

    def activation_gate(self):
        try:
            positions=self.adapter.read(self.adapter.api.positions_get)
            return "skip_capacity" if sum(p.magic==MAGIC for p in positions)>=2 else "watching"
        except ConnectionError:
            return "capacity_review"

    def recovery_gate(self,activated):
        # A slot freed during an outage cannot revive a third signal.
        try:
            with closing(sqlite3.connect(self.path.resolve().as_uri()+"?mode=ro",uri=True,timeout=.2)) as db:
                stamp=activated.isoformat()
                count=db.execute("""SELECT count(*) FROM orders WHERE account=?
                    AND state IN ('open','closed') AND julianday(created)<=julianday(?)
                    AND (closed IS NULL OR julianday(closed)>julianday(?))""",
                    (self.identity,stamp,stamp)).fetchone()[0]
                if count>=2:
                    return "skip_capacity"
        except sqlite3.Error:
            return "capacity_review"
        return self.activation_gate()

    def submit(self,key,setup,lot,snap,rule,event,received,locked,*,monitor=None):
        a=self.adapter
        api=a.api
        account,terminal=a.health()
        if not self.permissions(account,terminal):
            return "terminal_or_account_blocked"
        if self.report.get("block") and self.report["block"]!="awaiting_reconciliation":
            return "reconciliation_blocked"
        expected_lot=os.getenv("FOREX_DEMO_LOT","0.01")
        if monitor is not None and monitor[2] in ("zone","reversal") and "signal_lot" in monitor[1]:
            row=monitor[0].sim.db.execute("SELECT data FROM watches WHERE signal=? AND done=0",(key,)).fetchone()
            if not row or not json.loads(row[0]).get("signal_lot"):
                return "invalid_lot"
            expected_lot=json.loads(row[0])["signal_lot"]
        if Decimal(str(lot))!=Decimal(expected_lot):
            return "invalid_lot"
        now=a.utc_now()
        q=snap.quote
        decision=event.at
        if monitor is not None:
            stream,state,method=monitor
            if (stream.adapter is not a or state["account"]!=self.identity
                    or not q or q.milliseconds!=state["msc"] or q.normalized is None
                    or not stream.current(key,setup,event,method)
                    or not event.at<=q.normalized<=now):
                return "ineligible_signal"
            decision=q.normalized
            if method=="reversal":
                from decimal import Decimal as D
                buy=setup[1]=="BUY"
                price=snap.ask if buy else snap.bid
                if not (price<D(setup[2]) if buy else price>D(setup[3])):
                    return "ineligible_signal"
                # Only this exact confirmed executable price is admissible.
                setup=[*setup[:2],str(price),str(price),*setup[4:]]
        recovery=(monitor is not None and state.get("recovered") is True
                  and state.get("rescan") is False and state.get("source")=="channel_recovery")
        source="channel_recovery" if recovery else "live_post"
        if monitor is not None and method=="owner":
            if __package__:
                from .owner_plans import OwnerTrigger
            else:
                from owner_plans import OwnerTrigger
            if not isinstance(stream,OwnerTrigger) or event.chat!="owner" or Decimal(str(lot))!=Decimal(".01"):
                return "ineligible_signal"
            source="owner_confirmed"
        if (locked or event.edit or event.authorized is not True or not event.mid or not event.chat
                or event.metadata.get("capture")!=source
                or event.metadata.get("forwarded")
                or (monitor is None and datetime.fromisoformat(event.metadata["received_utc"])<self.started)
                or not q or not q.valid_at(now) or not event.at<=received<=q.received<=now
                or not event.at<=q.normalized<=now or (now-decision).total_seconds()>5):
            return "ineligible_signal"
        with closing(sqlite3.connect(self.path,timeout=1)) as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM orders WHERE signal=?",(key,)).fetchone():
                return "duplicate"
            active=self.reconcile(db,now,q.raw-q.normalized)
            if self.daily_losses(db,now)>=3:
                db.commit()
                raise RecoveryError("daily_loss_lock")
            request=prepare(a,key,setup,lot,snap,rule,now,locked=locked,active=active,seen=(),expected_lot=expected_lot)
            check=a.read(api.order_check,request)
            if check.retcode!=0:
                return "check_failed"
            loss=-a.read(api.order_calc_profit,request["type"],snap.symbol,request["volume"],
                        request["price"],request["sl"])
            if not math.isfinite(loss) or loss<=0:
                return "invalid_loss"
            existing=db.execute("SELECT coalesce(sum(risk),0) FROM orders WHERE state='open'").fetchone()[0]
            if request["volume"]>.01:
                db.execute("INSERT INTO targets(signal,initial,ladder) VALUES(?,?,?)",
                           (key,str(lot),json.dumps(list(map(str,setup[5:])))))
            db.execute("""INSERT INTO orders(signal,account,symbol,state,created,risk,combined)
                VALUES(?,?,?,'pending',?,?,?)""",(key,self.identity,snap.symbol,now.isoformat(),loss,existing+loss))
            db.execute("INSERT INTO protections VALUES(?,?,?,?,?)",
                       (key,request["type"],request["sl"],request["tp"],(q.raw-q.normalized).total_seconds()))
            db.execute("INSERT INTO entry_methods VALUES(?,?,?)",
                       (key,method if monitor is not None else "zone",event.at.isoformat()))
            db.commit()
            self.next_poll=0
            # A crash or indeterminate reply leaves pending. Never resend on timeout.
            positions={p.ticket for p in a.read(api.positions_get) if p.magic==MAGIC}
            tick=a.read(api.symbol_info_tick,snap.symbol)
            account,terminal=a.health()
            final=a.utc_now()
            diagnostic,_=a.calibration.check(final)
            guard=None
            if not self.permissions(account,terminal):
                guard="permissions"
            elif diagnostic["block"]:
                guard="clock_blocked"
            elif positions!=active:
                guard="positions_changed"
            elif diagnostic.get("candidate_seconds",(q.raw-q.normalized).total_seconds())!=(q.raw-q.normalized).total_seconds():
                guard="offset_changed"
            elif not q.valid_at(final):
                guard="invalid_quote"
            elif (final-decision).total_seconds()>5:
                guard="decision_expired"
            elif monitor is not None and not stream.clear_to_send(key):
                guard="signal_or_sync_changed"
            elif (final-snap.at).total_seconds()>1:
                guard="snapshot_expired"
            elif tick.time_msc!=q.milliseconds:
                guard="tick_changed"
            elif (not math.isclose(tick.bid,float(snap.bid),rel_tol=0,abs_tol=1e-9)
                  or not math.isclose(tick.ask,float(snap.ask),rel_tol=0,abs_tol=1e-9)):
                guard="price_changed"
            if guard:
                if monitor is not None and method in ("zone","reversal"):
                    state["send_guard"]=guard
                with db:
                    if monitor is None:
                        db.execute("UPDATE orders SET state='skipped' WHERE signal=?",(key,))
                    else:
                        # No send occurred. Release only our unsubmitted reservation.
                        db.execute("DELETE FROM targets WHERE signal=?",(key,))
                        db.execute("DELETE FROM entry_methods WHERE signal=?",(key,))
                        db.execute("DELETE FROM protections WHERE signal=?",(key,))
                        db.execute("DELETE FROM orders WHERE signal=? AND state='pending'",(key,))
                return "changed_before_send"
            submitted_ns=time.monotonic_ns()
            result=api.order_send(request)
            roundtrip_ns=time.monotonic_ns()-submitted_ns
            if not result:
                return "pending_reconciliation"
            a.health()
            if (result.retcode!=api.TRADE_RETCODE_DONE or result.volume!=request["volume"] or not result.order):
                return "pending_reconciliation"
            matched=[p for p in a.read(api.positions_get) if p.ticket==result.order and p.magic==MAGIC
                     and p.symbol==snap.symbol and p.type==request["type"]
                     and p.volume==request["volume"] and p.sl==request["sl"]
                     and p.tp==request["tp"] and p.comment==request["comment"]]
            if len(matched)!=1:
                return "pending_reconciliation"
            with db:
                self.track_open(db,key,matched[0],a.utc_now())
                a.health()
                db.execute("UPDATE orders SET state='open',ticket=?,retcode=? WHERE signal=?",
                           (result.order,result.retcode,key))
            # Optional telemetry only, after the original verified fill has committed.
            try:
                if hasattr(a,"entry_observations"):
                    a.entry_observations.append(dict(
                        ticket=result.order,symbol=snap.symbol,side=request["type"],lot=request["volume"],
                        requested=request["price"],fill=matched[0].price_open,bid=tick.bid,ask=tick.ask,
                        sl=request["sl"],targets=list(map(float,setup[5:])),
                        balance=getattr(account,"balance",None),free_margin=account.margin_free,
                        confirmed_utc=q.normalized.isoformat(),
                        submitted=final.isoformat(),activated=event.at.isoformat(),
                        received=event.metadata.get("received_utc"),decision=now.isoformat(),
                        broker_raw_msc=getattr(matched[0],"time_msc",None),
                        offset_ms=int((q.raw-q.normalized).total_seconds()*1000),
                        roundtrip_ms=round(roundtrip_ns/1e6,2)))
            except Exception:
                pass
            return "demo_open"


class RecoveryError(ValueError):
    """Fixed diagnostic codes safe for the local market report."""
