"""Private research commands. No scheduler, model, or execution tools."""
import asyncio
import json
import re
import secrets
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime, timezone

from app.research_sources import collect, verdict
from memory.private_context import safe, vault

PREFIX = re.compile(r"^(?:friday[ ,]+)?research(?:\s+|$)", re.I)
HELP = "research <topic> | verify <claim> | library [words] | show / sources / refresh / approve / cancel / delete <ID>"
POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="research")
BUSY = threading.Lock()


def stamp(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def report(item, refs=False):
    lines = [f"{item['id']} · {item['query']}", "Snapshot " + stamp(item["at"])]
    if not refs:
        lines.append(verdict(item))
    for n, s in enumerate(item["sources"], 1):
        evidence = ["page retrieved", "byline" if s["author"] else "no byline",
                    s["date"] or "undated"]
        lines.append(f"[{n}] {s['host']} · " + ", ".join(evidence))
        if not refs:
            lines.append("“" + s["text"] + "”")
        lines.append(s["url"])
    return "\n".join(lines + ["Publisher excerpts · metadata does not establish accuracy."])


class Library:
    def __init__(self, store=vault, clock=time.time, gather=collect):
        self.store, self.clock, self.gather = store, clock, gather

    @contextmanager
    def transaction(self):
        path = self.store.root / "research.db"
        with self.store.lock:
            if path.exists() and not (path.parent / "context.key").is_file():
                raise ValueError()
            cipher = self.store._cipher()
            with closing(sqlite3.connect(path, timeout=2)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("CREATE TABLE IF NOT EXISTS reports(id TEXT PRIMARY KEY, data BLOB)")
                rows = {}
                for key, blob in db.execute("SELECT id,data FROM reports ORDER BY rowid DESC"):
                    item = json.loads(cipher.decrypt(blob))
                    if item["id"] != key:
                        raise ValueError()
                    rows[key] = item
                yield db, cipher, rows

    @staticmethod
    def save(db, cipher, item):
        blob = cipher.encrypt(json.dumps(item).encode())
        db.execute("INSERT OR REPLACE INTO reports VALUES (?,?)", (item["id"], blob))

    def answer(self, text):
        if not PREFIX.match(text.strip()):
            return HELP
        body = " ".join(PREFIX.sub("", text.strip()).split())
        op, _, arg = body.partition(" ")
        op = op.lower()
        if not body or op == "help":
            return HELP
        with self.transaction() as (db, cipher, rows):
            now = self.clock()
            for key, row in list(rows.items()):
                if row["state"] != "saved" and not 0 <= now-row["at"] < 300:
                    db.execute("DELETE FROM reports WHERE id=?", (key,))
                    del rows[key]
            saved = [r for r in rows.values() if r["state"] == "saved"]
            if op == "library":
                return "\n".join(f"{r['id']} · {stamp(r['at'])} · {r['query']}"
                                 for r in [s for s in saved if arg.casefold() in s["query"].casefold()][:12]) or "No saved matches."
            item = rows.get(arg.upper())
            if op in {"approve","cancel","show","sources","delete","refresh"}:
                state = "pending" if op in {"approve","cancel"} else "saved"
                if not item or item["state"] != state:
                    return "Unknown, expired or already used ID."
                if op in {"cancel","delete"}:
                    db.execute("DELETE FROM reports WHERE id=?", (item["id"],))
                    return "Removed."
                if op in {"show","sources"}:
                    return report(item, op == "sources")
            if op == "approve":
                item["state"] = "running"
                self.save(db, cipher, item)
            else:
                verify = item["verify"] if op == "refresh" else op == "verify"
                query = item["query"] if op == "refresh" else arg if op in {"ask","verify"} else body
                try:
                    if re.search(r"@|://|\\|(?:\d[\s-]*){8}|[A-Za-z0-9_-]{32,}", query):
                        raise ValueError()
                    query = safe(query, 160)
                except ValueError:
                    return "Use a short public topic without personal details or secrets."
                for r in saved:
                    if (op != "refresh" and r["query"].casefold() == query.casefold()
                            and r["verify"] == verify and 0 <= now-r["at"] < 86400
                            and not re.search(r"\b(today|latest|now|current|live|ada|dan|අද|දැන්)\b", query, re.I)):
                        return "Saved copy · research refresh " + r["id"] + "\n" + report(r)
                if len(rows) >= 200:
                    return "Library full. Use research delete ID or wait for previews to expire."
                key = secrets.token_hex(5).upper()
                self.save(db, cipher, dict(id=key, query=query, verify=verify, at=now, state="pending"))
                return (f"{key} · External search and public page requests for “{query}”\n"
                        f"Within 5 minutes · research approve {key} / research cancel {key}")
        try:
            sources = self.gather(item["query"])
        except Exception:
            sources = []
        if not sources:
            return "No usable publisher evidence. Search unavailable or pages unreadable. No report saved."
        with self.transaction() as (db, cipher, rows):
            if rows.get(item["id"]) != item:
                return "Search expired."
            item.update(state="saved", sources=sources, at=self.clock())
            self.save(db, cipher, item)
        return report(item)


async def reply(text):
    if not BUSY.acquire(False):
        return "Research busy. Try again shortly."
    try:
        future = POOL.submit(Library().answer, text)
    except BaseException:
        BUSY.release()
        raise
    future.add_done_callback(lambda _: BUSY.release())
    try:
        return await asyncio.wrap_future(future)
    except Exception:
        return "Private research library unavailable."
