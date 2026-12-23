"""XM market worker with optional demo execution. Diagnostics remain read-only."""
import json
from collections import deque
import os
import sys
import math
import threading
import time
import sqlite3
from contextlib import closing
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from pathlib import Path

if __package__:
    from .snapshot_io import replace_snapshot
    from .connection_health import Journal
    from .performance import Reporter
    from .clock_probe import Calibration
    from .time_manager import local_time
    from .mt5_adapter import Adapter, Blocked, mapping, volume_ok, FIELDS
    from .time_manager import Evidence, utc
    from .xm_time import XMClock
    from .risk import canonical
else:
    from snapshot_io import replace_snapshot
    from connection_health import Journal
    from performance import Reporter
    from clock_probe import Calibration
    from time_manager import local_time
    from mt5_adapter import Adapter, Blocked, mapping, volume_ok, FIELDS
    from time_manager import Evidence, utc
    from xm_time import XMClock
    from risk import canonical

ROOT = Path(__file__).resolve().parent
PRIVATE = ROOT / "replay-private"


def now():
    return datetime.now(timezone.utc)


def publish(path, data):
    path.parent.mkdir(exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, allow_nan=False), encoding="utf8")
    replace_snapshot(tmp,path)


def policies(server, file):
    if not file.is_file():
        return {}
    raw = json.loads(file.read_text(encoding="utf-8-sig"))
    result = {}
    for name, row in raw.items():
        windows = []
        for w in row["windows"]:
            if (w["server"] != server or w["verified"] is not True or
                    w["session_open"] is not True or not w["source"].strip()
                    or type(w["clock_error_seconds"]) not in (float,int)
                    or type(w["offset_seconds"]) is not int or w["offset_seconds"] not in (0,7200,10800)):
                raise ValueError("Invalid time evidence")
            start, end = (utc(datetime.fromisoformat(w[k])) for k in ("start","expires"))
            if not start < end:
                raise ValueError("Invalid window")
            windows.append(Evidence(server,w["offset_seconds"],start,end,w["clock_error_seconds"],w["source"]))
        result[name] = (XMClock(server,windows),row)
    return result


class TickHistory:
    """Retain raw MT5 bid/ask changes. A raw search interval never certifies UTC."""
    def __init__(self,path):
        self.path=path
        self.previous={}
        self.prune=0
        with closing(sqlite3.connect(path)) as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS quotes(
                    symbol TEXT, msc INTEGER, bid REAL, ask REAL, received INTEGER,
                    normalized_msc INTEGER, PRIMARY KEY(symbol,msc,bid,ask)) WITHOUT ROWID;
                CREATE INDEX IF NOT EXISTS received_idx ON quotes(received);
            """)

    def collect(self,feed,snap):
        rows=[]
        for name,data in snap["quotes"].items():
            if "timing" not in data:
                self.previous.pop(name,None)
                continue
            timing=data["timing"]
            current=(timing["time_msc"],data["bid"],data["ask"])
            last=self.previous.get(name)
            if last==current:
                data["history"]="unchanged"
                continue
            self.previous[name]=current
            changes=[current]
            status="initial"
            if last and 0<current[0]-last[0]<=5000:
                try:
                    api=feed.api
                    batch=feed.read(api.copy_ticks_range,name,
                        datetime.fromtimestamp(last[0]//1000,timezone.utc),
                        datetime.fromtimestamp(current[0]//1000+1,timezone.utc),api.COPY_TICKS_ALL)
                    digits=data["spec"]["digits"]
                    points=[(int(r["time_msc"]),round(float(r["bid"]),digits),
                             round(float(r["ask"]),digits)) for r in batch
                            if last[0]<=r["time_msc"]<=current[0]]
                    if (points and points[0]==last and points[-1]==current
                            and all(0<b<=a and math.isfinite(a) for _,b,a in points)
                            and all(x[0]<y[0] for x,y in zip(points,points[1:]))):
                        changes=points[1:]
                        status="anchored"
                    else:
                        status="ambiguous"
                except (ConnectionError,ValueError,OverflowError):
                    status="missing"
            elif last:
                status="gap"
            data["history"]=status
            pair=data["pair"]
            if last and status!="anchored":
                feed.ready.pop(pair,None)
                data["eligible"]=False
            offset=None
            if pair in feed.ready:
                q=feed.ready[pair][0]
                offset=int((q.raw-q.normalized).total_seconds())*1000
                feed.intermediate[pair]=changes[:-1]
            for ms,bid,ask in changes:
                rows.append((name,ms,bid,ask,int(time.time()),ms-offset if offset is not None else None))
        if rows:
            db=sqlite3.connect(self.path)
            try:
                with db:
                    db.executemany("INSERT OR IGNORE INTO quotes VALUES(?,?,?,?,?,?)",rows)
                    if time.monotonic()>=self.prune:
                        db.execute("DELETE FROM quotes WHERE received<?",(int(time.time())-86400,))
                        self.prune=time.monotonic()+600
            finally:
                db.close()


class Feed(Adapter):
    def setup(self, policy):
        self.policy = policy
        self.clocks = {}
        self.ready = {}
        self.spreads = {}
        self.issue = None
        self.calibration = Calibration(self.config["server"])
        self.continuous = False
        self.executor = None
        self.windows = {}
        self.cache = None
        self.refresh = 0
        self.symbol_status = {}
        self.retry_symbol = {}
        self.startup = "manual"
        self.entry_observations=deque(maxlen=20)
        self.demand = set()

    def subscriptions(self, signals):
        if signals is None:
            return set()
        rows = signals.sim.db.execute("""SELECT signature FROM setups LEFT JOIN watches USING(root)
            WHERE (state='waiting' OR done=0) AND COALESCE(status,'') NOT IN
            ('owner_review','capacity_review','submission_review')""")
        pairs = {json.loads(raw)[0] for raw, in rows}
        if __package__:
            from .owner_plans import FILE
        else:
            from owner_plans import FILE
        path = signals.folder / FILE
        owner = int(os.getenv("FRIDAY_TELEGRAM_OWNER_ID") or 0)
        if owner and path.exists():
            now_s = self.utc_now().timestamp()
            with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=.1)) as db:
                plans = db.execute("""SELECT setup FROM plans WHERE owner=? AND account=?
                    AND state='armed' AND confirmed<=? AND expires>?""",
                    (owner,self.executor.identity,now_s,now_s))
                pairs.update(json.loads(raw)[0] for raw, in plans)
        return {"GOLD" if canonical(p)=="XAUUSD" else canonical(p) for p in pairs}

    def subscribe(self, data):
        api = self.api
        self.symbol_status = {}
        for name in sorted(self.demand):
            matches = [s for s in data if s.name == name]
            status = "unsupported_or_ambiguous"
            if len(matches)==1:
                s = matches[0]
                forex = (len(name)==6 and name.isascii() and name.isalpha() and name.isupper()
                         and (s.currency_base,s.currency_profit)==(name[:3],name[3:])
                         and s.trade_calc_mode in (api.SYMBOL_CALC_MODE_FOREX,
                                                   api.SYMBOL_CALC_MODE_FOREX_NO_LEVERAGE))
                # XM Global MT5 10 reports USD as both currencies for its GOLD CFD.
                xm_gold = (self.config["server"]=="XMGlobal-MT5 10" and name=="GOLD"
                           and s.currency_base=="USD" and s.currency_margin=="USD"
                           and s.description=="GOLD" and s.trade_contract_size==100
                           and s.trade_calc_mode==4)
                gold = (name=="GOLD" and s.currency_profit=="USD"
                        and (s.currency_base in ("XAU","GOLD") or xm_gold))
                if not s.custom and (forex or gold) and s.trade_mode==api.SYMBOL_TRADE_MODE_FULL:
                    if s.visible:
                        status = "visible"
                    elif time.monotonic()<self.retry_symbol.get(name,0):
                        status = "retry_pending"
                    elif self.continuous:
                        self.retry_symbol[name] = time.monotonic()+60
                        self.preflight(self.config)
                        self.health()
                        selected = api.symbol_select(name,True)
                        self.health()
                        status = "selection_failed"
                        if selected:
                            data = self.read(api.symbols_get)
                            if name in mapping(data).values():
                                status = "selected"
            self.symbol_status[name] = status
        return data

    def utc_now(self):
        return now()+timedelta(seconds=self.calibration.correction)

    def snapshot(self, *, not_before=None):
        if self.calibration.align():
            self.windows.clear()
            self.clocks.clear()
        self.ready.clear()
        self.intermediate={}
        api = self.api
        if self.cache is None or time.monotonic() >= self.refresh:
            data = self.read(api.symbols_get)
            if self.continuous and self.demand:
                data = self.subscribe(data)
            allowed = {s.name for s in data if s.name == "GOLD" or s.trade_calc_mode in
                       (api.SYMBOL_CALC_MODE_FOREX,api.SYMBOL_CALC_MODE_FOREX_NO_LEVERAGE)}
            blocked = {n for n,v in self.symbol_status.items() if v not in ("visible","selected")}
            self.cache = sorted((set(mapping(data).values()) & allowed) - blocked)
            self.refresh = time.monotonic()+30
        visible = self.cache
        quotes = {}
        for name in visible:
            try:
                quotes[name] = self.sample(name)
            except (ConnectionError,ValueError,ArithmeticError):
                quotes[name] = {"eligible":False,"error":"quote_or_contract_unavailable"}
        a,t = self.health()
        observed=self.utc_now()
        status,windows = self.calibration.check(observed)
        if self.continuous and not_before is not None and observed<not_before:
            status["block"]=status["block"] or "clock_catching_up"
            windows={}
        for name in visible:
            if name in self.policy and not self.continuous:
                continue
            used = (self.policy[name][0].evidence if name in self.policy
                    else self.windows[name][0] if name in self.windows else None)
            if not used or name not in windows or used.offset_seconds != windows[name][0].offset_seconds:
                self.ready.pop(canonical(name),None)
                quotes[name]["eligible"]=False
        self.windows = windows
        if t.trade_allowed and not self.continuous:
            self.ready.clear()
            raise Blocked("Algo Trading enabled")
        recovery=self.executor.poll(status) if self.executor else {"block":"disabled"}
        targets={}
        if self.executor and not status["block"]:
            targets=self.executor.manage_targets(status,self.ready)
            recovery=self.executor.report
        allowed = bool(self.executor and self.executor.permissions(a,t) and not status["block"]
                       and not recovery["block"] and self.ready)
        return dict(connected=True,demo=True,hedging=True,algo=t.trade_allowed,execution_enabled=allowed,
                    demo_configured=self.executor is not None,
                    symbol_management=self.symbol_status,
                    terminal_startup=self.startup,
                    reconciliation=recovery,
                    target_management=targets,
                    demo_status=self.executor.status if self.executor else "disabled",
                    read_utc=self.utc_now().isoformat(),quotes=quotes,eligible=sorted(self.ready),
                    policy_issue=self.issue,account_currency=a.currency,calibration=status,
                    account_summary={k:getattr(a,k,None) for k in
                                     ("balance","equity","margin","margin_free","leverage","profit")},
                    colombo=local_time(self.utc_now()).isoformat())

    def sample(self, name):
        info = self.read(self.api.symbol_info,name)
        if (not info.visible or info.custom or info.name != name or name not in mapping([info]).values()
                or not all(math.isfinite(x) and x>0 for x in (info.point, info.trade_contract_size,
                    info.trade_tick_size,info.volume_step,info.volume_min,info.volume_max))):
            raise ValueError("Bad contract")
        spec = {k:getattr(info,k) for k in FIELDS}
        for key in ("trade_tick_value_profit","trade_tick_value_loss","trade_tick_value"):
            if type(spec[key]) not in (float,int) or not math.isfinite(spec[key]):
                spec[key]=None
        spec["lot_001"] = volume_ok(info,0.01)
        tick = self.read(self.api.symbol_info_tick,name)
        received = self.utc_now()
        if not (0 < tick.bid <= tick.ask and math.isfinite(tick.ask)):
            raise ValueError("Bad prices")
        self.calibration.observe(name,tick,getattr(info,"time",None),received,tick.ask-tick.bid)
        if name in self.policy:
            clock,rule = self.policy[name]
        else:
            if name not in self.clocks:
                self.clocks[name] = XMClock(self.config["server"])
            clock,rule = self.clocks[name],{}
            clock.windows=()
            if name in self.windows and not self.policy and self.issue is None:
                ev,cap = self.windows[name]
                clock.windows=(ev,)
                rule=dict(approved=True,max_spread=cap,round_trip_usd=0)
        session = any(utc(w.start)<=received<utc(w.expires) for w in clock.windows)
        q = clock.observe(name,tick.time,tick.time_msc,received,session_open=True if session else None)
        unit = Decimal(1).scaleb(-info.digits)
        bid,ask = (Decimal(str(v)).quantize(unit) for v in (tick.bid,tick.ask))
        spread = ask-bid
        previous = self.spreads.get(name,(spread,spread))
        self.spreads[name] = low,high = min(previous[0],spread),max(previous[1],spread)
        valid = (q.valid_at(received) and rule.get("approved") is True and
                 info.trade_mode == self.api.SYMBOL_TRADE_MODE_FULL and spec["lot_001"]
                 and all(type(rule.get(k)) in (int,float) and math.isfinite(rule[k]) and rule[k]>=0
                         for k in ("max_spread","round_trip_usd"))
                 and rule["max_spread"]>0 and
                 all(type(v) in (int,float) and math.isfinite(v) and v>0
                     for v in (info.trade_tick_value_profit,info.trade_tick_value_loss)))
        pair = canonical(name)
        if valid:
            self.ready[pair] = (q,bid,ask,dict(broker=name,minimum=info.volume_min,
                maximum=info.volume_max,step=info.volume_step,tick_size=info.trade_tick_size,
                usd_per_tick_lot=info.trade_tick_value_profit,
                usd_per_tick_loss=info.trade_tick_value_loss,round_trip_usd=rule["round_trip_usd"],
                max_gap_s=5,max_spread=rule["max_spread"],approved=True,visible=True))
        return dict(pair=pair,bid=float(bid),ask=float(ask),spread=float(spread),
                    points=float(spread/Decimal(str(info.point))),min_spread=float(low),max_spread=float(high),
                    raw_delta_seconds=round((q.raw-received).total_seconds(),3) if q.raw else None,
                    timing=q.audit(),spec=spec,eligible=valid)

    def verified_frame(self, signals, paper):
        # The first reference probe may step UTC backwards. Never advance a
        # trading/replay clock from raw PC time, or clamp time to a future cursor.
        for consumer in (signals,paper):
            if consumer is not None:
                consumer.baseline()
        floor=signals.last_sample if signals is not None else None
        snap=self.snapshot(not_before=floor)
        at=self.utc_now()
        status=snap["calibration"]
        if not status["block"]:
            latest,_=self.calibration.check(at)
            if latest["block"] or latest["candidate_seconds"]!=status["candidate_seconds"]:
                status["block"]=latest["block"] or "offset_changed"
            elif floor is not None and at<floor:
                status["block"]="clock_catching_up"
        if status["block"]:
            self.ready.clear()
            snap.update(eligible=[],execution_enabled=False,performance_report="unverified_clock",
                        demo_signal_status="waiting_verified_clock")
            for quote in snap["quotes"].values():
                quote["eligible"]=False
            return snap,None
        return snap,at

    def stream(self, stop, paper, signals=None):
        self.continuous = True
        self.preflight(self.config)
        try:
            if not self.api.initialize(self.config["terminal"],timeout=5000):
                raise ConnectionError
            self.health()
            threading.Thread(target=self.calibration.poll,args=(stop,),daemon=True).start()
            history = TickHistory(PRIVATE/"quotes.sqlite3")
            journal = Journal(PRIVATE/"connection-health.sqlite3")
            reporter=Reporter(PRIVATE) if signals is not None else None
            last_publish = 0
            while not stop.is_set():
                demand = self.subscriptions(signals)
                if demand != self.demand:
                    self.demand = demand
                    self.symbol_status = {}
                    self.refresh = 0
                snap,frame_time = self.verified_frame(signals,paper)
                history.collect(self,snap)
                self.health()
                if signals is not None and frame_time is not None:
                    signals.update(self.ready,frame_time)
                    if not snap["calibration"]["block"]:
                        try:
                            if __package__:
                                from . import owner_plans
                            else:
                                import owner_plans
                            owner_plans.process(signals,self.utc_now(),int(os.getenv("FRIDAY_TELEGRAM_OWNER_ID") or 0))
                        except Exception as exc:
                            snap["owner_plan_error"]=type(exc).__name__
                    snap["demo_signal_status"]=signals.reason
                    snap["signal_watches"]=signals.watch_report
                    snap["admin_instruction"]=signals.admin_status
                    snap["ai_instruction_status"]=signals.ai_status
                    snap["admin_waiting"]=getattr(self.executor,"admin_waiting",{})
                    snap["reconciliation"]=self.executor.report
                    if self.executor.report.get("block"):
                        snap["execution_enabled"]=False
                    snap["demo_signal_sequence"]=signals.high
                    snap["demo_status"]=self.executor.status
                    if signals.sim.book.global_hold:
                        snap["execution_enabled"]=False
                    snap["performance_report"]=reporter.refresh(signals,self.executor,self.utc_now(),snap)
                paper_ready=(frame_time is not None and paper is not None and
                             (paper.last_sample is None or frame_time>=paper.last_sample))
                if paper_ready:
                    try:
                        paper.update(self.ready,frame_time,self.intermediate,
                                     correction=self.calibration.correction)
                    except Exception:
                        # Never resume a partially applied paper event in memory.
                        paper=None
                snap["paper_status"]=("paused_until_restart" if paper is None else
                                      "running" if paper_ready else "waiting_verified_clock")
                if time.monotonic()-last_publish>=2:
                    snap["entry_observations"]=list(self.entry_observations)
                    journal.record(snap,signals.watch_report if signals is not None else ())
                    publish(PRIVATE/"market.live.json",snap)
                    last_publish = time.monotonic()
                stop.wait(.5)
        finally:
            stop.set()
            self.api.shutdown()


def failure_site(exc):
    # Store only the last local frame. No exception text, locals or absolute paths.
    tb=exc.__traceback__
    site={}
    while tb:
        code=tb.tb_frame.f_code
        path=Path(code.co_filename)
        if path.parent==ROOT:
            site=dict(module=path.name,function=code.co_name,line=tb.tb_lineno)
        tb=tb.tb_next
    return site


def main():
    watch = sys.argv[1:] == ["--worker"]
    stop = threading.Event()
    if watch:
        def parent():
            # Do not hold an MSVCRT stdin lock during native module loading.
            import ctypes
            import msvcrt
            handle = ctypes.c_void_p(msvcrt.get_osfhandle(sys.stdin.fileno()))
            while not stop.wait(.25):
                if not ctypes.windll.kernel32.PeekNamedPipe(handle,None,0,None,None,None):
                    stop.set()
                    return
        threading.Thread(target=parent,daemon=True).start()
    try:
        import MetaTrader5 as mt5
        cfg = json.loads((ROOT/"mt5.local.json").read_text(encoding="utf-8-sig"))
        feed = Feed(mt5,cfg)
        try:
            feed.setup(policies(cfg["server"],ROOT/"live_policy.local.json"))
        except Exception:
            feed.setup({})
            feed.issue = "invalid_policy"
        if not watch:
            print(json.dumps(feed.probe(),allow_nan=False))
            return
        if os.getenv("FOREX_SYNC_PID") and os.getenv("FOREX_MT5_AUTOSTART_ENABLED","true").lower()=="true":
            from terminal_start import ensure_terminal
            feed.startup = ensure_terminal(cfg,stop)
        from live_paper import LivePaper
        from demo_signals import DemoSignals
        from demo_execution import DemoExecutor, EXECUTION_ENABLED
        signals=None
        if EXECUTION_ENABLED:
            feed.executor=DemoExecutor(feed,PRIVATE/"demo_orders.sqlite3")
            signals=DemoSignals(PRIVATE,feed)
        try:
            paper=LivePaper(PRIVATE,os.getenv("FOREX_PAPER_LOT","0.01"))
        except Exception:
            paper=None
        feed.stream(stop,paper,signals)
    except Exception as exc:
        error = str(exc) if isinstance(exc,Blocked) else type(exc).__name__
        if not watch:
            raise SystemExit(error) from None
        failure=dict(connected=False,error=error,failure_site=failure_site(exc),
                     execution_enabled=False,read_utc=now().isoformat())
        Journal(PRIVATE/"connection-health.sqlite3").record(failure)
        publish(PRIVATE/"market.live.json",failure)
        try:
            publish(PRIVATE/"last-feed-error.json",failure)
        except OSError:
            pass
        sys.exit(1)


if __name__ == "__main__":
    main()
