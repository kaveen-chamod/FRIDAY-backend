"""Private task queue with bounded parallel reads and exclusive reviewed actions."""
from concurrent.futures import ThreadPoolExecutor, wait
import asyncio
import json
import logging
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager

from cryptography.fernet import InvalidToken
from app.decision_matrix import Comparison
from app.service_status import snapshot
from app.delegation import agenda
from app import task_planner, skill_actions
from memory.private_context import vault

COMMAND = re.compile(r"^(?:friday[ ,]+)?/?task(?:\s+|$)", re.I)
HELP = ("task brief / task health / task pending\n"
        "task high compare | speed=2 | A: 8 | B: 7\n"
        "task list · task status ID · task cancel ID · task retry ID\n"
        "Priority: high, normal, low")
PLANS = {"agenda": ["agenda"], "overview": ["agenda", "health"],
         "brief": ["pending", "health"], "pending": ["pending"],
         "health": ["health"], "compare": ["compare"]}
PRIORITY = ["low", "normal", "high"]


def job_steps(kind,spec):
    if kind=="skills":
        return skill_actions.decode(spec)[0]
    if kind=="bundle":
        return task_planner.steps_for(spec)
    return PLANS[kind]


def capacity():
    """Measure only at dispatch. Unknown resource availability means serial."""
    try:
        import psutil
        memory = psutil.virtual_memory()
        if (psutil.cpu_count() or 1) < 2 or memory.percent >= 85 or memory.available < 1024**3:
            return 1
        return 1 if psutil.cpu_percent(interval=0.05) >= 80 else 2
    except Exception:
        return 1


def read_width(kind, data):
    """Only explicitly independent reads can share a batch."""
    if kind=="skills":
        allowed = skill_actions.PARALLEL_READS
    elif kind=="bundle":
        allowed = frozenset({"agenda","project","decision","health","capabilities"})
    else:
        allowed = frozenset({"health","agenda","pending","compare"})
    plan = job_steps(kind,data["spec"])
    remaining = plan[len(data["results"]):]
    if not remaining or remaining[0] not in allowed:
        return 0
    return 2 if len(remaining)>1 and remaining[1] in allowed else 1


class Queue:
    def __init__(self, store, clock=time.time):
        self.store = store
        self.path = store.root / "jobs.sqlite3"
        self.clock = clock

    @contextmanager
    def transaction(self):
        with self.store.lock:
            if self.path.exists() and not (self.store.root / "context.key").exists():
                raise InvalidToken()
            cipher = self.store._cipher()
        with closing_connection(self.path) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS jobs(
                id TEXT PRIMARY KEY, kind TEXT, priority INTEGER, status TEXT,
                attempt INTEGER, due REAL, lease TEXT, payload BLOB, error TEXT)""")
            db.execute("""CREATE TABLE IF NOT EXISTS job_alerts(
                id TEXT PRIMARY KEY, recipient BLOB NOT NULL, delivery TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS alert_backoff(
                id TEXT PRIMARY KEY, retries INTEGER NOT NULL, due REAL NOT NULL)""")
            yield db, cipher

    def stage(self,text,recipient):
        spec = skill_actions.parse(text)
        key = self.submit(spec,"normal",recipient,review=True)
        return self.control("status",key)

    def submit(self, spec, priority, recipient=None, *, review=False):
        kind = spec.split("|")[0].strip().lower()
        if len(spec)>1500 or (kind=="skills")!=review:
            raise ValueError()
        if review:
            skill_actions.decode(spec)
        elif kind not in PLANS and kind!="bundle":
            raise ValueError()
        elif kind == "bundle":
            task_planner.steps_for(spec)
        elif kind == "compare":
            Comparison.parse(spec)
        elif kind in ("agenda", "overview"):
            if not re.fullmatch(r"(agenda|overview)\|(all|\d{4}-\d\d-\d\d)\|(en|si|sg)", spec):
                raise ValueError()
        elif "|" in spec:
            raise ValueError()
        with self.transaction() as (db, cipher):
            db.execute("UPDATE jobs SET status='expired' WHERE status='review' AND due<=?",(self.clock(),))
            active = db.execute("SELECT * FROM jobs WHERE status IN ('queued','running','retry','review','executing')").fetchall()
            for row in active:
                existing = json.loads(cipher.decrypt(row["payload"]))["spec"]
                if existing == spec or (kind=="bundle" and row["kind"]=="bundle"
                        and existing.rsplit("|",1)[0]==spec.rsplit("|",1)[0]
                        and set(task_planner.steps_for(existing))==set(task_planner.steps_for(spec))):
                    return row["id"]
            if len(active) >= 100:
                raise ValueError()
            key = secrets.token_hex(5)
            blob = cipher.encrypt(json.dumps(dict(spec=spec, results=[])).encode())
            db.execute("INSERT INTO jobs VALUES(?,?,?,?,0,?,NULL,?,'')",
                       (key, kind, PRIORITY.index(priority),"review" if review else "queued",
                        self.clock()+(300 if review else 0), blob))
            if kind in ("bundle","skills") and type(recipient) is int and recipient>0:
                db.execute("INSERT INTO job_alerts VALUES(?,?,'pending')",
                           (key,cipher.encrypt(str(recipient).encode())))
            return key

    def claim_alert(self, owner):
        if not self.path.exists() or type(owner) is not int or owner<=0:
            return None
        with self.transaction() as (db,cipher):
            if db.execute("SELECT 1 FROM alert_backoff WHERE due>? LIMIT 1",(self.clock(),)).fetchone():
                return None
            row = db.execute("""SELECT j.id,j.status,a.recipient FROM jobs j JOIN job_alerts a
                              ON j.id=a.id WHERE a.delivery='pending'
                              AND j.status IN ('done','failed') ORDER BY j.rowid LIMIT 1""").fetchone()
            if not row:
                return None
            if cipher.decrypt(row["recipient"])!=str(owner).encode():
                db.execute("UPDATE job_alerts SET delivery='blocked' WHERE id=?", (row["id"],))
                return None
            db.execute("UPDATE job_alerts SET delivery='claimed' WHERE id=?", (row["id"],))
            return row["id"],row["status"]

    def rate_limited(self,key,delay):
        # Only explicit rate-limit refusals are safe to retry.
        with self.transaction() as (db,_):
            row = db.execute("SELECT retries FROM alert_backoff WHERE id=?",(key,)).fetchone()
            attempts = (row[0] if row else 0)+1
            db.execute("INSERT OR REPLACE INTO alert_backoff VALUES (?,?,?)",
                       (key,attempts,self.clock()+max(1,delay)))
            db.execute("UPDATE job_alerts SET delivery=? WHERE id=? AND delivery='claimed'",
                       ("pending" if attempts<=2 else "rate_limited",key))

    def delivery(self, key, status):
        with self.transaction() as (db,_):
            db.execute("UPDATE job_alerts SET delivery=? WHERE id=? AND delivery='claimed'",(status,key))
            db.execute("DELETE FROM alert_backoff WHERE id=?",(key,))

    def control(self, action, key):
        with self.transaction() as (db, cipher):
            now = self.clock()
            db.execute("UPDATE jobs SET status='expired' WHERE id=? AND status='review' AND due<=?",(key,now))
            if action=="approve":
                db.execute("UPDATE jobs SET status='queued',due=? WHERE id=? AND status='review' AND kind='skills'",(now,key))
            if action == "cancel":
                db.execute("""UPDATE jobs SET status='cancelled',lease=NULL,error=''
                              WHERE id=? AND status IN ('queued','running','retry','review')""", (key,))
            if action == "retry":
                changed = db.execute("""UPDATE jobs SET status='queued',attempt=0,due=?,error=''
                              WHERE id=? AND status='failed' AND kind!='skills'""", (self.clock(), key))
                if changed.rowcount:
                    db.execute("UPDATE job_alerts SET delivery='pending' WHERE id=?",(key,))
            row = db.execute("SELECT * FROM jobs WHERE id=?", (key,)).fetchone()
            if not row:
                return "Unknown task ID"
            data = json.loads(cipher.decrypt(row["payload"]))
            plan = job_steps(row["kind"],data["spec"])
            if row["status"]=="review":
                return skill_actions.preview(data["spec"],key)
            result = "\n".join(data["results"]) if row["status"] == "done" else row["error"]
            alert = db.execute("SELECT delivery FROM job_alerts WHERE id=?", (key,)).fetchone()
            if alert and row["status"] in ("done","failed"):
                result += "\nTelegram · "+alert[0]
            return (f"{key} {row['status']} · {PRIORITY[row['priority']]} · "
                    f"{len(data['results'])}/{len(plan)} · {' → '.join(plan)} → verify\n"
                    + result).strip()

    def answer(self, text):
        try:
            parts = COMMAND.sub("", text.strip()).split(maxsplit=1)
            if not parts:
                return HELP
            op = parts[0].lower()
            if op == "list":
                with self.transaction() as (db, _):
                    return "\n".join(f"{r[0]} {r[1]} {r[2]} {PRIORITY[r[3]]}" for r in db.execute(
                        "SELECT id,kind,status,priority FROM jobs ORDER BY rowid DESC LIMIT 20")) or "No tasks"
            if op in ("status", "retry", "cancel","approve") and len(parts) == 2:
                return self.control(op, parts[1].strip())
            priority = op if op in PRIORITY else "normal"
            spec = parts[1] if op in PRIORITY and len(parts) == 2 else COMMAND.sub("", text.strip())
            return self.control("status", self.submit(spec, priority))
        except ValueError:
            return HELP
        except (sqlite3.Error, OSError, InvalidToken):
            return "Private task storage unavailable"

    def execute(self, step, spec, state):
        if spec.startswith("bundle|"):
            return task_planner.execute(step,spec,state,self.store)
        if step == "agenda":
            return agenda(self.store, spec)
        if step == "pending":
            rows = self.store.apply(query="pending")
            return f"Pending {len(rows)}\n" + "\n".join(
                f"{r['ref']} {r['label']}" for r in rows[:10])
        if step == "health":
            values = snapshot(state)
            if not values or not all(values.values()):
                raise ValueError()
            return "\n".join(f"{k} · {v}" for k,v in values.items())
        if step == "compare":
            return Comparison.parse(spec).report("en")
        raise ValueError()

    def dispatch(self,state,pool):
        if not self.path.exists():
            return False
        # Do not sample CPU or hold a write lock while the queue is idle.
        with closing_connection(self.path) as db:
            due = db.execute("""SELECT 1 FROM jobs WHERE status IN
                ('queued','retry','running','executing','review') AND due<=? LIMIT 1""",
                (self.clock(),)).fetchone()
        if not due:
            return False
        return self.tick(state,pool if capacity()==2 else None)

    def tick(self, state, pool=None):
        if not self.path.exists():
            return False
        with self.transaction() as (db, cipher):
            now = self.clock()
            db.execute("""UPDATE jobs SET status='failed',lease=NULL,error='Outcome uncertain. Check before resubmitting.'
                          WHERE kind='skills' AND status='executing' AND due<=?""",(now,))
            db.execute("UPDATE jobs SET status='expired' WHERE status='review' AND due<=?",(now,))
            db.execute("""UPDATE jobs SET status='failed',lease=NULL,error='Worker interrupted'
                          WHERE status='running' AND due<=? AND attempt>=3""", (now,))
            if db.execute("""SELECT 1 FROM jobs WHERE status IN ('running','executing')
                             AND due>? LIMIT 1""",(now,)).fetchone():
                return False
            candidates = db.execute("""SELECT * FROM jobs WHERE status IN ('queued','retry','running')
                                     AND due<=? ORDER BY priority DESC,rowid LIMIT 2""",(now,)).fetchall()
            if not candidates:
                return False
            claims = []
            parallel = pool is not None
            for row in candidates:
                width = 0
                if parallel:
                    try:
                        width = read_width(row["kind"],json.loads(cipher.decrypt(row["payload"])))
                    except Exception:
                        # Let the normal failure path isolate a malformed job.
                        width = 0
                if claims and not width:
                    break
                lease = secrets.token_hex(16)
                reviewed = row["kind"]=="skills"
                db.execute("UPDATE jobs SET status=?,lease=?,due=?,attempt=attempt+1 WHERE id=?",
                           ("executing" if reviewed else "running",lease, now+(180 if reviewed else 60), row["id"]))
                claims.append((row,lease,width))
                if not width:
                    break
        if len(claims)==2:
            futures = [pool.submit(self._process,state,cipher,row,lease) for row,lease,_ in claims]
            wait(futures)
            for future in futures:
                future.result()
        else:
            row,lease,width = claims[0]
            self._process(state,cipher,row,lease,pool if width==2 else None)
        return True

    def _process(self,state,cipher,row,lease,pool=None):
        reviewed = row["kind"]=="skills"
        try:
            data = json.loads(cipher.decrypt(row["payload"]))
            plan = job_steps(row["kind"],data["spec"])
            results = data["results"]

            def execute_at(index):
                if reviewed:
                    return skill_actions.run(plan[index],data["spec"],state,self.store,
                                             row["id"],results,position=index)
                return self.execute(plan[index],data["spec"],state)

            if pool is None:
                outputs = [execute_at(len(results))]
            else:
                futures = [pool.submit(execute_at,len(results)+i) for i in range(2)]
                wait(futures)
                outputs = [future.result() for future in futures]
            if any(not isinstance(out,str) or not out.strip() or len(out)>3200 for out in outputs):
                raise ValueError()
            results.extend(outputs)
            if len("\n".join(results)) > 3600:
                raise ValueError()
            status = "done" if len(results) == len(plan) else "queued"
            if status=="done" and row["kind"]=="bundle":
                task_planner.verify(plan,results)
            blob = cipher.encrypt(json.dumps(data).encode())
            with self.transaction() as (db, _):
                db.execute("""UPDATE jobs SET status=?,payload=?,attempt=0,due=?,lease=NULL,error=''
                              WHERE id=? AND lease=?""", (status, blob, self.clock(), row["id"], lease))
        except Exception as exc:
            retry = not reviewed and isinstance(exc, (OSError, sqlite3.OperationalError)) and row["attempt"] < 2
            error = type(exc).__name__
            if reviewed:
                error += " · Check outcome before creating another request. No automatic retry."
            with self.transaction() as (db, _):
                db.execute("""UPDATE jobs SET status=?,error=?,due=?,lease=NULL WHERE id=? AND lease=?""",
                           ("retry" if retry else "failed", error,
                            self.clock()+5*2**row["attempt"], row["id"], lease))
        return True


@contextmanager
def closing_connection(path):
    db = sqlite3.connect(path, timeout=3)
    try:
        with db:
            yield db
    finally:
        db.close()


queue = Queue(vault)


async def notify(state, jobs, executor=None):
    service = getattr(state,"telegram",None)
    if not getattr(service,"running",False) or not jobs.path.exists():
        return
    from app.access_control import get_configured_telegram_owner_id
    from telegram.error import RetryAfter
    bot = getattr(getattr(service,"application",None),"bot",None)
    if bot is None:
        return
    owner = get_configured_telegram_owner_id()
    loop = asyncio.get_running_loop()
    claim = await loop.run_in_executor(executor,jobs.claim_alert,owner)
    if not claim:
        return
    key,status = claim
    outcome = "unknown"
    try:
        if owner != get_configured_telegram_owner_id():
            outcome = "blocked"
            return
        title = "වැඩේ අවසන්" if status=="done" else "වැඩේ අවසන් කරන්න බැරි වුණා"
        await asyncio.wait_for(bot.send_message(chat_id=owner,
            text=f"Friday · {title}\ntask status {key}"),timeout=8)
        outcome = "sent"
    except RetryAfter as exc:
        delay = exc.retry_after
        seconds = delay.total_seconds() if hasattr(delay,"total_seconds") else float(delay)
        await loop.run_in_executor(executor,jobs.rate_limited,key,seconds)
        outcome = None
    finally:
        if outcome is not None:
            await loop.run_in_executor(executor,jobs.delivery,key,outcome)


async def alert_loop(state,wake):
    pool = ThreadPoolExecutor(max_workers=1,thread_name_prefix="private-alerts")
    try:
        while True:
            wake.clear()
            try:
                await notify(state,queue,pool)
            except Exception as exc:
                logging.getLogger(__name__).warning("Private alert unavailable (%s)",type(exc).__name__)
            try:
                await asyncio.wait_for(wake.wait(),timeout=3)
            except asyncio.TimeoutError:
                pass
    finally:
        pool.shutdown(wait=False,cancel_futures=True)


async def run(state):
    # Keep blocking work off the event loop and the default executor used by
    # other Friday services. No second batch is queued while one is active.
    coordinator = ThreadPoolExecutor(max_workers=1,thread_name_prefix="private-coordinator")
    reads = ThreadPoolExecutor(max_workers=2,thread_name_prefix="private-read")
    loop = asyncio.get_running_loop()
    wake = asyncio.Event()
    alerts = asyncio.create_task(alert_loop(state,wake),name="private-alerts")

    try:
        while True:
            try:
                worked = await loop.run_in_executor(coordinator,queue.dispatch,state,reads)
                if worked:
                    wake.set()
                    continue
            except Exception as exc:
                logging.getLogger(__name__).warning("Task worker unavailable (%s)", type(exc).__name__)
            await asyncio.sleep(3)
    finally:
        alerts.cancel()
        await asyncio.gather(alerts,return_exceptions=True)
        coordinator.shutdown(wait=False,cancel_futures=True)
        reads.shutdown(wait=False,cancel_futures=True)
