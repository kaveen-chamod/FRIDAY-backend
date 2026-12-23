from datetime import datetime, timezone, timedelta
from unittest.mock import AsyncMock, patch
import json
import sqlite3
import pytest
from app import followups as f
from app.telegram_alert_queue import TelegramAlertQueueWorker
from memory.persistence import PersistenceStore

NOW=datetime(2026,12,22,7,47,tzinfo=timezone.utc)
ASK="**Entry Zone:** 3594.00 - 3597.00 me trade eke tatweya kohomadda"

@pytest.fixture
def paths(tmp_path):
    return dict(path=tmp_path/"jobs.db",root=tmp_path)

def state(paths):
    with sqlite3.connect(paths["path"]) as con:
        return con.execute("SELECT mid,state FROM commitments ORDER BY mid").fetchall()

def test_promise(paths):
    answer="MT5 blocked. තහවුරු වුණාම දන්වන්නම්"
    assert "සටහන් කළා" in f.prepare(7,7,23,"status",answer,now=NOW,**paths)
    assert f.prepare(7,8,25,"status",answer,now=NOW,**paths)==answer
    assert "නැහැ" in f.prepare(7,7,26,"other","I'll notify you",now=NOW,**paths)
    assert state(paths)==[(23,"waiting")]

def test_no_trading_commands(paths):
    assert not f.target("place a trade Entry Zone 3594-3597")
    assert not f.prepare(7,7,21,"hello",now=NOW,**paths)
    assert not paths["path"].exists()

def test_timed_reminder(paths):
    store=PersistenceStore(db_path=str(paths["root"]/"out.db"))
    f.prepare(7,7,2,"notify me in 3 minutes",now=NOW,**paths)
    f.tick(7,7,store,now=NOW,**paths)
    assert not store.list_alerts()
    f.tick(7,7,store,now=NOW+timedelta(minutes=3),**paths)
    assert len(store.list_alerts())==1

@pytest.mark.anyio
async def test_restart_recovery_and_reply(paths):
    store=PersistenceStore(db_path=str(paths["root"]/"out.db"))
    for _ in range(2):
        f.prepare(7,7,4,ASK,now=NOW,**paths)
    f.tick(7,7,store,now=NOW,**paths)
    assert state(paths)==[(4,"waiting")]
    later=NOW+timedelta(minutes=88)
    with patch.object(f,"resolve",return_value="GOLD #4639"):
        f.tick(7,-10,store,now=later,**paths)
        assert not store.list_alerts()
        f.tick(7,7,store,now=later,**paths)
        f.tick(7,7,store,now=later,**paths)
    assert len(store.list_alerts())==1
    sender=AsyncMock()
    worker=TelegramAlertQueueWorker(store=store,bot_sender=sender)
    with patch("app.access_control.get_configured_telegram_owner_id",return_value=7):
        assert await worker.process_once()==1
    assert sender.call_args.args[0]==7 and sender.call_args.kwargs==dict(reply_to=4)
    assert "#4639" in sender.call_args.args[1]
    f.tick(7,7,store,now=later+timedelta(seconds=12),**paths)
    assert state(paths)==[(4,"delivered")]

def test_ambiguous_and_newer_setup(paths):
    from friday_workspace_agent.forex_trading_agent import forex_dialogue as fx
    from decimal import Decimal
    ref=f.target(ASK)
    ref["asked"]=NOW.timestamp()
    rows=[dict(mid=str(i),watch={},sent=(NOW+timedelta(seconds=i-2)).isoformat(),
               levels=[Decimal(3594),Decimal(3597)],pair="GOLD",status="tp1_hit",side="BUY") for i in range(1,4)]
    with patch.object(fx,"market",return_value={}),patch.object(fx,"load",return_value=rows):
        result=f.resolve(paths["root"],ref,NOW)
        assert "#1" in result and "#2" in result and "#3" not in result

def test_stale_and_unverified(paths):
    meta=dict(connected=True,demo=True,hedging=True,reconciliation={"block":None})
    for age,reason in [(60,None),(-6,None),(0,"clock_jump"),(0,"clock_unverified")]:
        meta.update(read_utc=(NOW-timedelta(seconds=age)).isoformat(),calibration={"block":reason})
        (paths["root"]/"market.live.json").write_text(json.dumps(meta))
        assert not f.check(paths["root"],None,NOW)

def test_scheduler_condition_and_status(paths):
    store=PersistenceStore(db_path=str(paths["root"]/"out.db"))
    with sqlite3.connect(paths["root"]/"tasks.db") as db:
        db.execute("CREATE TABLE tasks_db(task_id,status,is_completed)")
        db.execute("INSERT INTO tasks_db VALUES('task_123456789abc','pending',0)")
    f.prepare(7,7,32,"Notify me when task_123456789abc finishes",now=NOW,**paths)
    f.tick(7,7,store,now=NOW,**paths)
    assert not store.list_alerts()
    with sqlite3.connect(paths["root"]/"tasks.db") as db:
        db.execute("UPDATE tasks_db SET status='completed', is_completed=1")
    f.tick(7,7,store,now=NOW+timedelta(seconds=15),**paths)
    assert "task_123456789abc" in store.list_alerts()[0]["message"]
    assert "queued" in f.prepare(7,7,33,"followups",now=NOW,**paths)

@pytest.mark.anyio
async def test_failure_does_not_mark_delivery(paths):
    store=PersistenceStore(db_path=str(paths["root"]/"out.db"))
    f.prepare(7,7,33,ASK,now=NOW,**paths)
    later=NOW+timedelta(days=1)
    f.tick(7,7,store,now=later,**paths)
    sender=AsyncMock(side_effect=OSError("offline"))
    worker=TelegramAlertQueueWorker(store=store,bot_sender=sender)
    with patch("app.access_control.get_configured_telegram_owner_id",return_value=7):
        await worker.process_once()
    assert store.list_alerts()[0]["retry_count"]==1
    f.tick(7,7,store,now=later+timedelta(seconds=12),**paths)
    assert state(paths)==[(33,"queued")]

def test_timeout_is_not_a_success(paths):
    store=PersistenceStore(db_path=str(paths["root"]/"out.db"))
    f.prepare(7,-11,3,ASK,now=NOW,**paths)
    f.tick(7,-11,store,now=NOW+timedelta(days=1),**paths)
    alert=store.list_alerts()[0]
    assert alert["chat_id"]==-11 and "24" in alert["message"]
    assert state(paths)==[(3,"queued")]
