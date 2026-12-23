"""Single-channel inbox. The recovery watermark never advances on push events."""
from contextlib import contextmanager
from datetime import datetime, timedelta
import hashlib
import json
import sqlite3
import zlib

if __package__:
    from .time_manager import local_time, utc
else:
    from time_manager import local_time, utc


@contextmanager
def connection(path):
    path.parent.mkdir(exist_ok=True)
    db = sqlite3.connect(path, timeout=5)
    try:
        with db:
            yield db
    finally:
        db.close()


def insert(db, chat, rows):
    count = 0
    for r in rows:
        if r["chat_id"] != chat:
            raise PermissionError("Wrong channel")
        fields = [r.get(k) for k in ("message_id", "timestamp", "edited_at", "text",
                                     "reply_to_message_id", "forwarded", "sender_id")]
        key = hashlib.sha256(json.dumps(fields).encode()).digest()
        at = utc(datetime.fromisoformat(r.get("edited_at") or r["timestamp"]))
        count += db.execute("""INSERT INTO inbox(digest,mid,parent,at,payload)
            VALUES(?,?,?,?,?) ON CONFLICT(digest) DO NOTHING""",
            (key, r["message_id"], r.get("reply_to_message_id"), at.isoformat(),
             json.dumps(r, ensure_ascii=False))).rowcount
    return count


def initialize(path, chat):
    with connection(path) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript("""
        CREATE TABLE IF NOT EXISTS control(id INTEGER PRIMARY KEY CHECK(id=1),
            chat INTEGER, high INTEGER, cleaned TEXT);
        CREATE TABLE IF NOT EXISTS inbox(seq INTEGER PRIMARY KEY, digest BLOB UNIQUE,
            mid INTEGER NOT NULL, parent INTEGER, at TEXT, payload TEXT);
        CREATE INDEX IF NOT EXISTS by_mid ON inbox(mid);
        CREATE INDEX IF NOT EXISTS by_parent ON inbox(parent);
        CREATE TABLE IF NOT EXISTS cold(seq INTEGER PRIMARY KEY, compressed BLOB NOT NULL);
        CREATE TABLE IF NOT EXISTS decisions(seq INTEGER PRIMARY KEY, kind TEXT,
            outcome TEXT, review TEXT, terminal INTEGER, resolved TEXT);
        CREATE TABLE IF NOT EXISTS signal_context(seq INTEGER PRIMARY KEY,
            root_seq INTEGER, suggestion TEXT);
        CREATE TABLE IF NOT EXISTS ai_calls(stamp REAL,day TEXT,model TEXT);
        CREATE INDEX IF NOT EXISTS ai_stamp ON ai_calls(stamp);
        CREATE INDEX IF NOT EXISTS ai_day ON ai_calls(day);
        CREATE TABLE IF NOT EXISTS ai_advice(seq INTEGER PRIMARY KEY,digest TEXT,
            status TEXT,result TEXT,root_seq INTEGER);
        CREATE INDEX IF NOT EXISTS ai_cache ON ai_advice(digest);
        CREATE TABLE IF NOT EXISTS ai_timing(seq INTEGER PRIMARY KEY, completed TEXT NOT NULL,
            reply_root INTEGER, context_limit INTEGER NOT NULL);
        CREATE INDEX IF NOT EXISTS inbox_time ON inbox(at);
        """)
        db.execute("BEGIN IMMEDIATE")
        state = db.execute("SELECT chat,high FROM control").fetchone()
        if state:
            if state[0] != chat:
                raise PermissionError("Wrong channel")
            return state[1]
        legacy = path.with_suffix(".json")
        rows = json.loads(legacy.read_text(encoding="utf-8")) if legacy.exists() else []
        high = max((r["message_id"] for r in rows if not r.get("capture")), default=0)
        insert(db, chat, rows)
        db.execute("INSERT INTO control VALUES(1,?,?,NULL)", (chat, high))
        return high


def append(path, chat, rows, high=None):
    with connection(path) as db:
        if db.execute("SELECT chat FROM control").fetchone() != (chat,):
            raise PermissionError("Wrong channel")
        count = insert(db, chat, rows)
        if high is not None:
            db.execute("UPDATE control SET high=max(high,?)", (high,))
        return count


def read(path, after=0):
    db = sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True)
    try:
        for seq, body, packed in db.execute("""SELECT seq,payload,compressed FROM inbox
                LEFT JOIN cold USING(seq) WHERE seq>? ORDER BY seq""", (after,)):
            yield seq, json.loads(body if body is not None else zlib.decompress(packed))
    finally:
        db.close()


def cleanup(db, now):
    local = local_time(now)
    due = local.replace(hour=0, minute=15, second=0, microsecond=0)
    if local < due:
        due -= timedelta(days=1)
    day = due.date().isoformat()
    last = db.execute("SELECT cleaned FROM control").fetchone()[0]
    if last and last >= day:
        return 0
    # Only independent, fully classified posts. Never discard a revision chain,
    # unresolved review, pending action, or a message referenced by another.
    count = 0
    for seq, at, body, kind, outcome, resolved in db.execute("""
        SELECT i.seq,i.at,i.payload,d.kind,d.outcome,d.resolved
        FROM inbox i JOIN decisions d USING(seq)
        WHERE i.payload IS NOT NULL AND i.parent IS NULL AND d.terminal=1
        AND d.kind IN ('result','waiting','other')
        AND (d.review IS NULL OR d.resolved IS NOT NULL)
        AND NOT EXISTS(SELECT 1 FROM inbox x WHERE x.parent=i.mid)
        AND NOT EXISTS(SELECT 1 FROM inbox x WHERE x.mid=i.mid AND x.seq<>i.seq)
    """).fetchall():
        if kind == "result" and outcome == "announcement":
            days = 30
        elif kind == "other" and resolved:
            days = 7
        elif kind == "waiting" and outcome == "waiting":
            days = 30
        else:
            continue
        if utc(now) < datetime.fromisoformat(at) + timedelta(days=days):
            continue
        if resolved and utc(now) < datetime.fromisoformat(resolved) + timedelta(days=14):
            continue
        db.execute("INSERT INTO cold VALUES(?,?)", (seq, zlib.compress(body.encode(), 9)))
        db.execute("UPDATE inbox SET payload=NULL WHERE seq=?", (seq,))
        count += 1
    db.execute("UPDATE control SET cleaned=?", (day,))
    return count
