"""Single direction dashboard mirror. Never consumes cloud instructions."""
import asyncio
from contextlib import closing
from datetime import datetime,timezone,timedelta
import hashlib
import http.client
import json
import logging
import os
import re
import sqlite3
import time
from pathlib import Path
from . import cloud_data as src

ROOT=Path(__file__).resolve().parent/"replay-private"
LOG=logging.getLogger("friday.fx_cloud")
UTC=timezone.utc

def cloud_report(text):
    section="accounts" if re.search("account|balance|equity|ශේෂ",text) else "daily_reports"
    try:
        rows=Cloud(os.environ).call("/rest/v1/rpc/friday_fx_read",{"section":section,"page_no":0})
        if not rows:
            return "Cloud archive • No verified reports available."
        if section=="accounts":
            a=rows[0]["body"]
            stamp=src.local_time(datetime.fromisoformat(rows[0]["stamp"]))
            return (f"XM Demo • අවසන් වරට සටහන් වූ දත්ත ({stamp:%Y-%m-%d %H:%M} LK)\n"
                    f"Balance USD {a['balance']:.2f} • Equity USD {a['equity']:.2f}")
        return "XM Demo • Cloud archive (LK)\n"+"\n".join(
            f"{b['day']} • Trades {b['closed']} • Net USD {b['net_usd']:+.2f}"
            for b in (r["body"] for r in rows[:7]))
    except (OSError,ValueError,TypeError,KeyError,http.client.HTTPException):
        return "Cloud archive unavailable. No live values assumed."

class Cloud:
    def __init__(self,env):
        url=env["SUPABASE_URL"].rstrip("/")
        if not re.fullmatch(r"https://[a-z0-9]+\.supabase\.co",url):
            raise ValueError("Unexpected cloud host")
        self.host=url[8:]
        self.key=env["SUPABASE_SERVICE_ROLE_KEY"]
        self.scope=hashlib.sha256(self.host.encode()).hexdigest()[:16]

    def call(self,path,body=None,method="POST",extra=None):
        headers={"apikey":self.key,"Content-Type":"application/json",**(extra or {})}
        if self.key.startswith("eyJ"):
            headers["Authorization"]="Bearer "+self.key
        with closing(http.client.HTTPSConnection(self.host,timeout=15)) as client:
            client.request(method,path,body if isinstance(body,bytes) else src.compact(body).encode() if body is not None else None,headers)
            res=client.getresponse()
            raw=res.read()
            if res.status//100!=2:
                raise ConnectionError("Supabase status "+str(res.status))
            if method=="GET" and "/object/" in path:
                return raw
            return json.loads(raw) if raw else None

    def push(self,batch):
        if self.call("/rest/v1/rpc/friday_fx_push",{"batch":batch})!=len(batch):
            raise ValueError("Unconfirmed commit")

def queue(root,scope):
    db=sqlite3.connect(root/("cloud-"+scope+".sqlite3"),timeout=1)
    db.execute("""CREATE TABLE IF NOT EXISTS mirror(kind TEXT,id TEXT,digest TEXT,record TEXT,
               pending INTEGER,PRIMARY KEY(kind,id))""")
    db.execute("CREATE TABLE IF NOT EXISTS cursor(key TEXT PRIMARY KEY,value INTEGER)")
    return db

def stage(db,rows,force=False):
    with db:
        for r in rows:
            body=src.compact(r["body"])
            digest=hashlib.sha256(body.encode()).hexdigest()
            db.execute("""INSERT INTO mirror VALUES(?,?,?,?,1)
                ON CONFLICT(kind,id) DO UPDATE SET digest=excluded.digest,record=excluded.record,pending=1
                WHERE digest<>excluded.digest OR ?""",(r["kind"],r["id"],digest,src.compact(r),
                force or r["kind"] in ("sync_state","accounts","positions")))

def flush(db,cloud,limit=1):
    for _ in range(limit):
        rows=db.execute("""SELECT record FROM mirror WHERE pending=1
             ORDER BY CASE WHEN kind IN ('sync_state','accounts','positions') THEN 0
             WHEN kind='market_candles' THEN 2 ELSE 1 END,rowid LIMIT 150""").fetchall()
        if not rows:
            break
        batch=[json.loads(r[0]) for r in rows]
        cloud.push(batch)
        with db:
            db.executemany("UPDATE mirror SET pending=0 WHERE kind=? AND id=? AND record=?",
                           [(r["kind"],r["id"],s[0]) for r,s in zip(batch,rows)])

def collect(db,root,now,series=True,reconcile=False):
    stage(db,src.current(root,now))
    stage(db,src.archive(root,now))
    if series:
        last=db.execute("SELECT value FROM cursor WHERE key='bars'").fetchone()
        since=0 if not last or reconcile else last[0]-3600
        stage(db,src.series(root,now,since))
        with db:
            db.execute("INSERT OR REPLACE INTO cursor VALUES('bars',?)",(int(now.timestamp()),))

def reconcile(db,cloud):
    counts=cloud.call("/rest/v1/rpc/friday_fx_inventory",{})
    with db:
        for kind,n in db.execute("SELECT kind,count(*) FROM mirror GROUP BY kind").fetchall():
            if counts.get(kind,0)<n and not db.execute("SELECT 1 FROM mirror WHERE kind=? AND pending=1",(kind,)).fetchone():
                db.execute("UPDATE mirror SET pending=1 WHERE kind=?",(kind,))

def prune(db,cloud,now):
    cloud.call("/rest/v1/rpc/friday_fx_prune",{})
    with db:
        for kind,days,frame in (("system_health",30,None),("market_candles",180,"M1"),("market_candles",730,None)):
            db.execute("""DELETE FROM mirror WHERE pending=0 AND kind=? AND json_extract(record,'$.stamp')<?
                AND (? IS NULL OR json_extract(record,'$.body.frame')=?)""",
                (kind,(now-timedelta(days=days)).isoformat(),frame,frame))

def cycle(root,cloud,state):
    now=datetime.now(UTC)
    tick=time.monotonic()
    with closing(queue(root,cloud.scope)) as db:
        full=tick>=state.get("full",0)
        bars=full or tick>=state.get("bars",0)
        collect(db,root,now,bars,full)
        if full:
            state["full"]=tick+900
        if bars:
            state["bars"]=tick+60
        if tick>=state.get("backup",0):
            state["backup"]=tick+600
            last=db.execute("SELECT value FROM cursor WHERE key='backup'").fetchone()
            if not last or now.timestamp()-last[0]>=86400:
                try:
                    from .cloud_backup import upload
                    upload(cloud,root,db,now)
                except Exception as exc:
                    LOG.warning("Forex backup pending (%s)",type(exc).__name__)
        if os.getenv("FOREX_CLOUD_MODE","backup")!="database":
            return
        if tick>=state.get("retry",0):
            try:
                flush(db,cloud,3)
                if tick>=state.get("audit",0):
                    reconcile(db,cloud)
                    state["audit"]=tick+900
                state["delay"]=5
                if tick>=state.get("prune",0):
                    prune(db,cloud,now)
                    state["prune"]=tick+86400
            except Exception:
                state["delay"]=min(300,state.get("delay",5)*2)
                state["retry"]=tick+state["delay"]
                raise

async def run(parent=None):
    if os.getenv("FOREX_CLOUD_ENABLED","").lower()!="true":
        return
    cloud=Cloud(os.environ)
    state={}
    while True:
        if parent and not parent.is_running():
            return
        try:
            await asyncio.to_thread(cycle,ROOT,cloud,state)
        except Exception as exc:
            LOG.warning("Forex mirror pending (%s)",type(exc).__name__)
        await asyncio.sleep(10 if os.getenv("FOREX_CLOUD_MODE")=="database" else 300)

if __name__=="__main__":
    # Cover an already running instance until Friday next loads the integrated task.
    import sys
    import psutil
    from dotenv import load_dotenv
    load_dotenv(ROOT.parents[2]/".env",override=True)
    target=psutil.Process(int(sys.argv[1]))
    if not {"app.main","app.main:app"}.intersection(target.cmdline()):
        raise SystemExit(2)
    asyncio.run(run(target))
