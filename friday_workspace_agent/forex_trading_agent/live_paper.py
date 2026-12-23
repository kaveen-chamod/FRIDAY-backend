"""Sampled-price virtual book. No access to MT5, Telegram or external AI."""
from dataclasses import replace
from contextlib import closing
from decimal import Decimal as D
from datetime import datetime, timedelta
import json
import sqlite3

if __package__:
    from .history_import import events
    from .message_store import read
    from .replay import Replay
    from .risk import Snapshot, canonical
    from .time_manager import local_time
else:
    from history_import import events
    from message_store import read
    from replay import Replay
    from risk import Snapshot, canonical
    from time_manager import local_time


class LivePaper:
    checkpoint_name = "virtual.sqlite3"

    def __init__(self, folder, lot="0.01", adapter=None):
        self.adapter = adapter
        self.folder = folder
        folder.mkdir(exist_ok=True)
        self.source = folder/"channel.sqlite3"
        self.path = folder/self.checkpoint_name
        self.sim = Replay([],mode="full",lot=lot)
        self.market = self.sim.market
        self.high = None
        self.last_sample = None
        self.last_report = None
        self.reason = "starting"
        if self.path.exists():
            self.restore()
        else:
            self.sim.db.execute("CREATE TABLE runtime(state TEXT)")

    def restore(self):
        s,m = self.sim,self.market
        db = sqlite3.connect(self.path.resolve().as_uri()+"?mode=ro",uri=True)
        try:
            db.backup(s.db)
        finally:
            db.close()
        saved = json.loads(s.db.execute("SELECT state FROM runtime").fetchone()[0])
        self.high = saved["high"]
        s.ids,s.chat,s.cursor = saved["ids"],saved["chat"],saved["cursor"]
        s.book.holds = set(saved["holds"])
        s.book.global_hold = saved["global_hold"]
        m.balance = D(saved["balance"])
        m.peak = D(saved["peak"])
        m.drawdown = D(saved["drawdown"])
        m.results,m.fills = saved["results"],saved["fills"]
        for key,p in saved["positions"].items():
            for k in ("size","value","fees","remaining","entry","net"):
                p[k] = D(p[k])
            p["tp"] = list(map(D,p["tp"]))
            p["loss_value"] = D(p.get("loss_value",p["value"]))
            m.positions[int(key)] = p
        # Missing observations during downtime could have hit any protective level.
        m.uncertain.update(m.positions)
        self.last_sample = datetime.fromisoformat(saved["at"])

    def checkpoint(self, at):
        s,m = self.sim,self.market
        state = dict(high=self.high,ids=s.ids,chat=s.chat,cursor=s.cursor,
                     holds=list(s.book.holds),global_hold=s.book.global_hold,
                     balance=m.balance,peak=m.peak,drawdown=m.drawdown,
                     results=m.results,fills=m.fills,positions=m.positions,at=at.isoformat())
        with s.db:
            s.db.execute("DELETE FROM runtime")
            s.db.execute("INSERT INTO runtime VALUES(?)",(json.dumps(state,default=str),))
        tmp = self.path.with_suffix(".tmp")
        db = sqlite3.connect(tmp)
        try:
            s.db.backup(db)
        finally:
            db.close()
        tmp.replace(self.path)

    def baseline(self):
        """Remember the initial archive boundary without advancing simulated UTC."""
        if self.high is None and self.source.exists():
            with closing(sqlite3.connect(self.source.resolve().as_uri()+"?mode=ro",uri=True)) as db:
                self.high=db.execute("SELECT coalesce(max(seq),0) FROM inbox").fetchone()[0]

    def update(self, ready, at, intermediate=None, *, correction=0):
        s,m = self.sim,self.market
        if self.last_sample and at < self.last_sample:
            raise ValueError("Clock went backwards")
        if self.last_sample and (at-self.last_sample).total_seconds()>5:
            m.uncertain.update(m.positions)
        self.last_sample = at
        s.clock.advance(at)
        m.last.clear()
        previous = (len(m.fills),len(m.uncertain),self.high)
        for pair,(q,bid,ask,rule) in ready.items():
            if (not q.valid_at(at) or q.normalized>at or q.symbol!=rule["broker"]
                    or canonical(q.symbol)!=pair or not 0<bid<=ask or not ask.is_finite()
                    or rule["visible"] is not True or rule["approved"] is not True):
                continue
            name = q.symbol
            m.rules[pair] = rule
            m.last[pair] = Snapshot(at,name,bid,ask,frozenset([name]),{pair:name},
                                    (),True,"hedging",quote=q)
            for _,b,a in (intermediate or {}).get(pair,()):
                m.mark(pair,D(str(b)),D(str(a)))
            m.mark(pair,bid,ask)
        for root,p in m.positions.items():
            if p["pair"] not in m.last:
                m.uncertain.add(root)
        self.reason = "unverified_or_unavailable" if not m.last else "sampling"
        if self.source.exists():
            if self.high is None:
                self.baseline()
            else:
                for seq,row in read(self.source,self.high):
                    if m.validate_only and self.unchanged_revision(row,seq):
                        self.high=seq
                        self.reason="unchanged_edit"
                        continue
                    if m.validate_only and row.get("capture") not in ("live_post","live_edit"):
                        self.recovery_notice(row,at,seq)
                    if row.get("capture") in ("live_post","live_edit"):
                        if self.adapter:
                            correction = self.adapter.calibration.correction
                        received = datetime.fromisoformat(row["received_utc"])+timedelta(seconds=correction)
                        if received>at:
                            break
                        for e in events([row]):
                            elapsed = (at-e.at).total_seconds()
                            if 0 <= elapsed <= 5:
                                # A quote used here must have been received after this post.
                                valid = {k:v for k,v in m.last.items()
                                         if e.at<=received<=v.quote.received and v.quote.normalized>=e.at}
                                old = m.last
                                m.last = valid
                                outcome=s.process_event(replace(e,at=at,row=seq),keep_payload=False)
                                self.reason=outcome
                                if m.validate_only:
                                    self.inspect_instruction(e,received,at,outcome,seq)
                                if outcome=="open" and not m.validate_only:
                                    if __package__:
                                        from .demo_execution import record_candidate
                                    else:
                                        from demo_execution import record_candidate
                                    record_candidate(s,seq,e,received,at,
                                                     self.adapter if m.validate_only else None)
                                m.last = old
                            elif m.validate_only and elapsed>5:
                                self.recovery_notice(row,at,seq)
                            else:
                                m.uncertain.update(m.positions)
                                s.book.global_hold = True
                                self.reason = "late_message_review"
                    self.high = seq
        if previous != (len(m.fills),len(m.uncertain),self.high):
            self.checkpoint(at)
        if (not self.last_report or (at-self.last_report).total_seconds()>=15
                or previous != (len(m.fills),len(m.uncertain),self.high)):
            self.report(at)
            self.last_report=at

    def report(self, at):
        s,m = self.sim,self.market
        day = local_time(at).date().isoformat()
        daily = [f for f in m.fills if local_time(datetime.fromisoformat(f["utc"])).date().isoformat()==day]
        closed = [r for r in m.results if local_time(datetime.fromisoformat(r["utc"])).date().isoformat()==day]
        losses,locked = s.book.daily(at)
        positions = []
        floating = D(0)
        for root,p in m.positions.items():
            pos = s.book.portfolio.load(root,root)
            snap = m.last.get(p["pair"])
            if snap and root not in m.uncertain:
                price = snap.bid if p["sign"]==1 else snap.ask
                floating += m.gross(p,price,p["remaining"])
            positions.append(dict(ticket=root,pair=p["pair"],entry=pos.entry,stop=pos.stop,
                                  remaining=p["remaining"],legs=pos.legs,targets=p["tp"],
                                  uncertain=root in m.uncertain))
        data = dict(mode="sampled_virtual_only",execution_enabled=False,verified_performance=False,
                    at_utc=at.isoformat(),status=self.reason,day_colombo=day,starting_usd="100",
                    balance_usd=m.balance,equity_usd=None if m.uncertain else m.balance+floating,
                    realized_today_usd=sum((D(f["net"]) for f in daily),D(0)),closed_today=len(closed),
                    wins_today=sum(r["result"]=="win" for r in closed),
                    losses_today=sum(r["result"]=="loss" for r in closed),
                    consecutive_losses=losses,daily_lock=locked,review_hold=s.book.global_hold,
                    positions=positions,exposure_usd=s.book.portfolio.combined(),archive_sequence=self.high,
                    recent_fills=m.fills[-20:])
        tmp=self.folder/"virtual.daily.tmp"
        tmp.write_text(json.dumps(data,default=str,indent=2),encoding="utf8")
        tmp.replace(self.folder/("virtual-"+day+".json"))
