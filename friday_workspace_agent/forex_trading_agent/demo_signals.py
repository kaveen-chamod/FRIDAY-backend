"""Live signal checkpoint, independent of paper balances, positions and results."""
import hashlib
import json
import os
import re
import time
from dataclasses import replace
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from types import SimpleNamespace
from decimal import DecimalException
if __package__:
    from . import lot_settings
    from . import reversal
    from .history_import import events
    from .live_paper import LivePaper
    from .replay import classify
    from .paper_ai import evidence, Proposal, COMMANDS
else:
    import lot_settings
    import reversal
    from history_import import events
    from live_paper import LivePaper
    from replay import classify
    from paper_ai import evidence, Proposal, COMMANDS


class DemoSignals(LivePaper):
    checkpoint_name = "demo_signals.sqlite3"

    def __init__(self, folder, adapter):
        super().__init__(folder, os.getenv("FOREX_DEMO_LOT","0.01"), adapter)
        self.market.validate_only = True
        self.sim.book.market=None
        self.sim.db.execute("""CREATE TABLE IF NOT EXISTS watches(
            root INTEGER PRIMARY KEY, signal TEXT UNIQUE, data TEXT, status TEXT, done INTEGER)""")
        # A persisted cursor proves neither history coverage nor a valid entry.
        self.rechecking={r for r, in self.sim.db.execute("SELECT root FROM watches WHERE done=0")}
        self.watch_report=[]
        self.last_save=None
        self.sim.db.execute("""CREATE TABLE IF NOT EXISTS admin_review(
            seq INTEGER PRIMARY KEY, received TEXT, command TEXT, ticket INTEGER, status TEXT)""")
        self.admin_status=None
        self.awaiting=None
        self.ai_status=None
        self.ai_enabled=os.getenv("FOREX_AI_ENABLED","false").lower()=="true"
        if self.market.positions or self.market.fills or self.market.results:
            raise ValueError("Unexpected simulated history in demo signal ledger")

    def update(self,ready,at,intermediate=None):
        super().update(ready,at,intermediate)
        self.monitor(at)
        if self.awaiting is None:
            return
        seq,event,received=self.awaiting
        if self.high!=seq or (at-event.at).total_seconds()>5:
            self.ai_status="expired_or_superseded"
            self.awaiting=None
            return
        try:
            with closing(sqlite3.connect(self.source.resolve().as_uri()+"?mode=ro",uri=True,timeout=.05)) as db:
                db.execute("BEGIN")
                row=db.execute("""SELECT i.seq,i.at,i.payload,a.result,a.digest,a.root_seq,
                    t.completed,t.reply_root,t.context_limit,i.parent,c.root_seq,r.mid
                    FROM inbox i JOIN ai_advice a USING(seq) JOIN ai_timing t USING(seq)
                    JOIN signal_context c USING(seq) JOIN decisions d USING(seq)
                    JOIN inbox r ON r.seq=c.root_seq
                    WHERE i.seq=? AND i.mid=? AND a.status IN ('suggested','cached')
                    AND d.outcome='review' AND d.resolved IS NULL AND d.kind IN ('other','review')
                    AND i.seq=(SELECT max(seq) FROM inbox)""",(seq,event.mid)).fetchone()
                if not row:
                    return
                verdict=evidence(db,row[:-1])
                if not isinstance(verdict,Proposal):
                    self.ai_status=verdict
                    self.awaiting=None
                    return
                if json.loads(row[2])["text"]!=event.text or verdict.completed>at:
                    return
            root=self.sim.ids.get(str(row[-1]))
            parent=self.sim.db.execute("SELECT root FROM events WHERE id=?",
                                       (self.sim.ids.get(event.parent),)).fetchone()
            self.awaiting=None
            if (not root or parent!=(root,) or self.sim.book.global_hold or root in self.sim.book.holds
                    or self.sim.book.state(root)!="activation_seen" or verdict.intent not in COMMANDS):
                self.ai_status="owner_review"
                return
            self.route(event,received,at,"instruction_linked",COMMANDS[verdict.intent])
            self.ai_status=self.admin_status["status"]
            self.checkpoint(at)
        except (ValueError,TypeError,KeyError,sqlite3.Error,OverflowError):
            self.awaiting=None
            self.ai_status="invalid_evidence"

    def original_chain(self,mid,first,through=None):
        """Read the original and require every later revision to be a no-op."""
        with closing(sqlite3.connect(self.source.resolve().as_uri()+"?mode=ro",uri=True,timeout=.1)) as db:
            rows=db.execute("""SELECT seq,at,payload FROM inbox WHERE mid=? AND seq>=?
                AND (? IS NULL OR seq<=?) ORDER BY seq""",(mid,first,through,through))
            origin=next(rows,None)
            if not origin or origin[0]!=first or not origin[2]:
                raise ValueError("missing original")
            original=json.loads(origin[2])
            if (str(original.get("message_id"))!=str(mid) or original.get("edited_at")
                    or original.get("authorized") is not True or original.get("forwarded")
                    or original.get("capture") not in ("live_post","channel_recovery")):
                raise ValueError("unverified original")
            def content(row):
                return {k:v for k,v in row.items() if k not in ("capture","received_utc","edited_at")}
            expected=content(original)
            last=first
            for last,_,raw in rows:
                revision=json.loads(raw) if raw else {}
                if (not revision.get("edited_at") or revision.get("authorized") is not True
                        or content(revision)!=expected):
                    raise ValueError("changed revision")
            if through is not None and last!=through:
                raise ValueError("incomplete revision chain")
            return origin[1],original

    def unchanged_revision(self,row,seq):
        if not row.get("edited_at"):
            return False
        mid=str(row.get("message_id"))
        link=self.sim.db.execute("""SELECT l.source_row,e.root FROM events e JOIN replay_log l
            ON l.seq=e.id WHERE e.id=? AND e.outcome IN ('waiting','activation_seen') AND e.root IS NOT NULL""",
            (self.sim.ids.get(mid),)).fetchone()
        if not link:
            return False
        try:
            self.original_chain(mid,link[0],seq)
        except (ValueError,TypeError,AttributeError,sqlite3.Error):
            self.sim.book.holds.add(link[1])
            return False
        return True

    def recovery_notice(self,row,at,seq):
        # Consume the backlog before monitoring. Never use recovery time as activation.
        for event in events([row]):
            kind,_=classify(event.text)
            source=event.metadata.get("capture")
            if (source in ("channel_recovery","live_post") and not event.edit
                    and event.authorized is True and not event.metadata.get("forwarded")
                    and event.at<=at and kind in ("waiting","activation")):
                outcome=self.sim.process_event(replace(event,at=at,row=seq),keep_payload=False)
                self.reason=outcome
                if outcome=="activation_seen":
                    self.inspect_instruction(event,at,at,outcome,seq,recovered=True)
            elif kind in ("blocked","high_risk","risk_conflict"):
                outcome=self.sim.process_event(replace(event,at=at,row=seq),keep_payload=False)
                self.inspect_instruction(event,at,at,outcome,seq)
            elif event.edit and event.mid in self.sim.ids:
                root=self.sim.db.execute("SELECT root FROM events WHERE id=?",
                    (self.sim.ids[event.mid],)).fetchone()
                if root:
                    self.sim.book.holds.add(root[0])

    def inspect_instruction(self,event,received,at,outcome,seq,*,recovered=False):
        """Route only fresh, directly linked channel commands."""
        kind,command=classify(event.text)
        sim=self.sim
        # Conditional target instructions are never immediate close requests.
        conditional=re.fullmatch(r"close\s+(buy|sell)\s+trade\s+at\s+tp\s*0?1[.!]?",event.text.strip(),re.I)
        if conditional:
            command="close_"+conditional[1].lower()+"_at_tp1"
            with sim.db:
                sim.db.execute("INSERT OR IGNORE INTO admin_review VALUES(?,?,?,?,?)",
                               (sim.cursor,received.isoformat(),command,None,"owner_review"))
            self.admin_status=dict(command=command,ticket=None,status="owner_review",received_utc=received.isoformat())
            return
        mid=sim.ids.get(event.mid)
        link=sim.db.execute("SELECT root FROM events WHERE id=?",(mid,)).fetchone()
        root=link[0] if link else None
        if root and outcome=="activation_seen" and not event.edit and (recovered or event.metadata.get("capture")=="live_post"):
            original=next(k for k,v in sim.ids.items() if v==root)
            key=hashlib.sha256(f"{event.chat}/{original}".encode()).hexdigest()
            state=dict(start=int(event.at.timestamp()*1000),chat=event.chat,mid=event.mid,
                       activation_utc=event.at.astimezone(timezone.utc).isoformat(),
                       received=received.isoformat(),raw_received=event.metadata["received_utc"],
                       account=self.adapter.executor.identity)
            try:
                state["signal_lot"]=lot_settings.for_setup(self,root,state["account"])
            except (OSError,ValueError,sqlite3.Error,TypeError):
                state["signal_lot"]=None
            if recovered:
                state.update(recovered=True,source=event.metadata["capture"],rescan=True)
                self.rechecking.add(root)
            status=(self.adapter.executor.recovery_gate(event.at) if recovered
                    else self.adapter.executor.activation_gate())
            with sim.db:
                sim.db.execute("INSERT OR IGNORE INTO watches VALUES(?,?,?,?,?)",
                               (root,key,json.dumps(state),status,int(status=="skip_capacity")))
        if root and outcome in ("cancelled","high_risk"):
            with sim.db:
                sim.db.execute("UPDATE watches SET done=1,status=? WHERE root=? AND done=0",(outcome,root))
        elif event.edit and root and outcome not in ("duplicate","unchanged_edit","unauthorized","untrusted_source"):
            sim.book.holds.add(root)
        if self.ai_enabled and outcome=="review" and kind in ("other","review") and event.parent and not event.edit:
            self.awaiting=(seq,event,received)
            self.ai_status="awaiting_evidence"
        if kind!="manage":
            return
        self.route(event,received,at,outcome,command)

    def route(self,event,received,at,outcome,command):
        sim=self.sim
        ticket=None
        status="owner_review"
        if (event.authorized is True and event.sender and event.chat==sim.chat
                and event.parent and not event.edit and event.at<=received<=at
                and event.metadata.get("capture")=="live_post"
                and outcome=="instruction_linked" and "all" not in event.text.lower()
                and not any(line.lstrip().startswith(">") for line in event.text.splitlines())):
            parent=sim.ids.get(event.parent)
            row=sim.db.execute("SELECT root FROM events WHERE id=?",(parent,)).fetchone()
            original=next((mid for mid,index in sim.ids.items() if row and index==row[0]),None)
            if original:
                signal=hashlib.sha256(f"{event.chat}/{original}".encode()).hexdigest()
                executor=self.adapter.executor
                uri=executor.path.resolve().as_uri()+"?mode=ro"
                try:
                    with closing(sqlite3.connect(uri,uri=True,timeout=.1)) as db:
                        match=db.execute("""SELECT ticket,created FROM orders JOIN lifecycle USING(signal,ticket)
                            WHERE account=? AND signal=? AND state='open' AND remaining>0""",
                            (executor.identity,signal)).fetchone()
                except sqlite3.Error:
                    match=None
                if match and datetime.fromisoformat(match[1])<=event.at:
                    ticket=match[0]
                    status=executor.admin_instruction(event,received,signal,ticket,command)
        with sim.db:
            sim.db.execute("INSERT OR IGNORE INTO admin_review VALUES(?,?,?,?,?)",
                           (sim.cursor,received.isoformat(),command,ticket,status))
        self.admin_status=dict(command=command,ticket=ticket,status=status,received_utc=received.isoformat())

    def restart_origin(self,root,state):
        mid=self.sim.ids.get(state["mid"])
        link=self.sim.db.execute("""SELECT l.source_row FROM events e JOIN replay_log l
            ON l.seq=e.id WHERE e.id=? AND e.root=? AND e.outcome='activation_seen'""",
            (mid,root)).fetchone()
        if not link:
            raise ValueError("missing activation link")
        sent,original=self.original_chain(state["mid"],link[0])
        event,=events([original])
        if (event.mid!=state["mid"] or event.chat!=state["chat"] or event.edit
                or event.metadata.get("received_utc")!=state["raw_received"]
                or event.authorized is not True or event.metadata.get("capture")!=state.get("source","live_post")
                or event.metadata.get("forwarded") or event.at!=datetime.fromisoformat(sent)
                or int(event.at.timestamp()*1000)!=state["start"]):
            raise ValueError("activation provenance mismatch")
        for field in ("msc","prices","mode","ticks","extreme","distance","entry_method","checked_utc","veto_next","gap_ms","history_error","gap_start_msc"):
            state.pop(field,None)
        # Preserve the original offset as a consistency check across restarts.
        state["activation_utc"]=event.at.astimezone(timezone.utc).isoformat()
        state["rescan"]=True
        self.rechecking.remove(root)

    def monitor(self,at):
        s=self.sim
        executor=self.adapter.executor
        dirty=urgent=False
        rows=s.db.execute("""SELECT root,signal,data,status,signature FROM watches
            JOIN setups USING(root) WHERE done=0 ORDER BY root""").fetchall()
        for root,key,raw,old,signature in rows:
            state=json.loads(raw)
            setup=json.loads(signature)
            snap=self.market.last.get(setup[0])
            status="waiting_quote"
            cancel=self.folder/("cancel-"+key)
            try:
                if cancel.exists():
                    status="owner_cancelled"
                elif (old=="capacity_review" or state["account"]!=executor.identity or root in s.book.holds or s.book.global_hold
                      or s.db.execute("SELECT 1 FROM events WHERE outcome='unresolved_block'").fetchone()):
                    status="capacity_review" if old=="capacity_review" else "owner_review"
                elif snap and snap.quote.received>=datetime.fromisoformat(state["received"]):
                    if root in self.rechecking:
                        self.restart_origin(root,state)
                    try:
                        points=reversal.history(self.adapter,snap,state)
                    except reversal.HistoryGap as gap:
                        state.update(gap_ms=gap.right-gap.left,gap_start_msc=gap.left)
                        status=reversal.terminal_after_gap(self.adapter,snap,state,setup)
                        if not status:
                            raise
                        points=[]
                    if status=="expired_history_gap":
                        state["history_error"]="boundary after gap"
                    else:
                        for field in ("history_error","gap_ms","gap_start_msc","veto_next"):
                            state.pop(field,None)
                        status=reversal.observe(state,setup,points)
                    if "msc" in state:
                        state["checked_utc"]=datetime.fromtimestamp(
                            (state["msc"]-state["offset"])/1000,timezone.utc).isoformat()
                    if status not in ("sl_hit","tp1_hit","expired_history_gap") and state.get("msc")!=snap.quote.milliseconds:
                        status="recovering_ticks"
                    elif state.get("rescan"):
                        state["rescan"]=False
                    if status=="stop_side" and len(state["ticks"])==4:
                        atr,opening=reversal.candle(self.adapter,snap.symbol,state["msc"])
                        if reversal.confirmed(state,setup,atr,opening):
                            status="reversal"
                    if status in ("zone","reversal"):
                        status=self.enter(key,state,setup,snap,status,at)
            except (ConnectionError,ValueError,DecimalException,OverflowError,IndexError,TypeError,KeyError,sqlite3.Error) as exc:
                safe={"tick gap","missing endpoints","lost anchor","ambiguous history","offset change",
                      "history review","ambiguous tick","M1 gap","M1 alignment","M1 prices",
                      "missing activation link","activation provenance mismatch"}
                state["history_error"]=str(exc) if str(exc) in safe else type(exc).__name__
                status="history_review"
            done=status in ("sl_hit","tp1_hit","expired_history_gap","owner_cancelled","duplicate","demo_open",
                            "pending_reconciliation","submission_review","skip_capacity")
            encoded=json.dumps(state)
            if old!=status or encoded!=raw:
                with s.db:
                    s.db.execute("UPDATE watches SET data=?,status=?,done=? WHERE root=?",
                                 (encoded,status,int(done),root))
                dirty=True
                urgent|=done
        if dirty and (urgent or not self.last_save or (at-self.last_save).total_seconds()>=5):
            self.checkpoint(at)
            self.last_save=at
        self.watch_report=[dict(signal=k,status=v,done=bool(d),symbol=json.loads(sig)[0],side=json.loads(sig)[1],
                           mid=data.get("mid"),entry_zone=json.loads(sig)[2:4],
                           recovered=bool(data.get("recovered")),
                           rescan=not d and (root in self.rechecking or bool(data.get("rescan"))),
                           **{n:data.get(n) for n in
                           ("mode","extreme","distance","entry_method","activation_utc","checked_utc","signal_lot",
                            "history_error","gap_ms","boundary_observed","send_guard")})
                           for root,k,v,d,raw,sig in s.db.execute("""SELECT root,signal,status,done,data,signature FROM watches JOIN setups USING(root)
                           WHERE done=0 OR root IN (SELECT root FROM watches ORDER BY root DESC LIMIT 10)""")
                           for data in [json.loads(raw)]]

    def clear_to_send(self,key):
        if os.getenv("FOREX_SYNC_PID"):
            try:
                pid,stamp=(self.folder/"telegram.ready").read_text().split()
                if pid!=os.environ["FOREX_SYNC_PID"] or not 0<=time.monotonic()-float(stamp)<=45:
                    return False
            except (OSError,ValueError):
                return False
        if (self.folder/("cancel-"+key)).exists():
            return False
        with closing(sqlite3.connect(self.source.resolve().as_uri()+"?mode=ro",uri=True,timeout=.05)) as db:
            return db.execute("SELECT max(seq) FROM inbox").fetchone()[0]==self.high

    def current(self,key,setup,event,method):
        row=self.sim.db.execute("""SELECT root,data,signature FROM watches JOIN setups USING(root)
              WHERE signal=? AND done=0 AND state='activation_seen'""",(key,)).fetchone()
        if not row or row[0] in self.sim.book.holds or self.sim.book.global_hold:
            return False
        saved=json.loads(row[1])
        return (row[0] not in self.rechecking
                and saved.get("source","live_post")==event.metadata.get("capture")
                and method in ("zone","reversal") and saved["mid"]==event.mid and saved["chat"]==event.chat
                and json.loads(row[2])==setup and self.clear_to_send(key))

    def enter(self,key,state,setup,snap,method,at):
        lot=state.get("signal_lot",str(self.market.lot))
        if not lot:
            return "volume_review"
        if state.get("recovered") and (state.get("rescan") or state.get("msc")!=snap.quote.milliseconds):
            return "recovering_ticks"
        if state.get("recovered") and os.getenv("FOREX_SYNC_PID"):
            # A still-fresh heartbeat from before the outage cannot establish
            # that later withdrawals or HIGH RISK posts have been imported.
            try:
                synced=(self.folder/"telegram.ready").stat().st_mtime
                if synced < datetime.fromisoformat(state["raw_received"]).timestamp() or not self.clear_to_send(key):
                    return "waiting_sync"
            except (OSError,ValueError,TypeError):
                return "waiting_sync"
        executor=self.adapter.executor
        if state.get("retry_after",0)>at.timestamp():
            return "waiting_precheck"
        rule=self.market.rules[setup[0]]
        if snap.ask-snap.bid>reversal.D(str(rule["max_spread"])):
            return "waiting_spread"
        if (self.folder/("cancel-"+key)).exists():
            return "owner_cancelled"
        event=SimpleNamespace(chat=state["chat"],mid=state["mid"],edit=False,authorized=True,
            at=datetime.fromtimestamp(state["start"]/1000,at.tzinfo),
            metadata=dict(capture=state.get("source","live_post"),received_utc=state["raw_received"]))
        state["entry_method"]=method
        state.pop("send_guard",None)
        try:
            result=executor.submit(key,setup,lot,snap,rule,event,
                       datetime.fromisoformat(state["received"]),False,monitor=(self,state,method))
        except ValueError:
            return "waiting_validation"
        except Exception:
            return "submission_review"
        executor.status=result
        if result=="check_failed":
            state["retry_after"]=at.timestamp()+30
        return result

    def report(self, at):
        # Broker state is reported by DemoExecutor.poll in market.live.json.
        pass
