"""Owner-only, local, explicitly saved memories. No tool calls or provider access."""
from __future__ import annotations
import json
import os
import re
import sqlite3
import threading
import time
import unicodedata
from contextlib import closing
from datetime import datetime, timezone, timedelta
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

KINDS = ("preference","decision","relationship","commitment","project","failure","correction","note")
ALIASES = {
    "preferences":"preference", "කැමැත්ත":"preference", "kamaththa":"preference",
    "decisions":"decision","තීරණය":"decision","තීරණ":"decision","tiranaya":"decision",
    "relationships":"relationship","සම්බන්ධතාව":"relationship",
    "commitments":"commitment","promise":"commitment","පොරොන්දුව":"commitment",
    "projects":"project","ව්‍යාපෘතිය":"project","failures":"failure","දෝෂය":"failure",
    "corrections":"correction","නිවැරදි කිරීම":"correction","සටහන":"note"
}
LK = timezone(timedelta(hours=5,minutes=30))
REF = re.compile(r"(?<!\w)M(\d{1,15})\.(\d{1,12})\b",re.I)
SECRET = re.compile(r"password|passphrase|private key|api[ _-]?(key|hash|token)|bearer\s|otp\b|මුරපද|://[^ ]+:[^ ]+@|[a-zA-Z0-9_-]{32,}",re.I)


class Conflict(ValueError):
    pass


def norm(text):
    return " ".join(unicodedata.normalize("NFC",text).casefold().split())


def safe(text,limit):
    from memory.memory_manager import redact_sensitive_content
    text=" ".join(text.split())
    if not text or len(text)>limit:
        raise ValueError("length")
    if SECRET.search(text) or redact_sensitive_content(text)!=text:
        raise ValueError("private")
    return text


class Vault:
    def __init__(self,root,clock=time.monotonic):
        self.root=Path(root)
        self.lock=threading.RLock()
        self.focus={}
        self.clock=clock

    def _cipher(self):
        path=self.root/"context.key"
        if not path.exists():
            if (self.root/"context.db").exists():
                raise InvalidToken()
            self.root.mkdir(mode=0o700,parents=True,exist_ok=True)
            try:
                with os.fdopen(os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),"wb") as f:
                    f.write(Fernet.generate_key())
            except FileExistsError:
                pass
        return Fernet(path.read_bytes().strip())

    def _rows(self,db,cipher):
        rows=[]
        for ident,version,blob in db.execute("SELECT id,rev,blob FROM notes ORDER BY id DESC"):
            item=json.loads(cipher.decrypt(blob))
            if item["ref"]!=f"M{ident}.{version}":
                raise InvalidToken()
            rows.append(item)
        return sorted(rows,key=lambda r:r["updated"],reverse=True)

    def apply(self,action="list",*,kind="note",label="",value="",ref="",query="",source="dashboard"):
        if action not in ("list","add","correct","delete","complete") or kind not in KINDS:
            raise ValueError("invalid action")
        if action=="add":
            label=safe(label,90)
        if action in ("add","correct"):
            value=safe(value,600)
        if action in ("correct","complete","delete") and not REF.fullmatch(ref):
            raise Conflict("need exact reference")
        with self.lock:
            if not (self.root/"context.db").exists() and action=="list":
                return []
            cipher=self._cipher()
            with closing(sqlite3.connect(self.root/"context.db",timeout=3)) as db,db:
                db.execute("BEGIN IMMEDIATE" if action!="list" else "BEGIN")
                db.execute("CREATE TABLE IF NOT EXISTS notes(id INTEGER PRIMARY KEY AUTOINCREMENT,rev INTEGER NOT NULL,blob BLOB NOT NULL)")
                rows=self._rows(db,cipher)
                if action=="list":
                    return find(rows,query)
                now=datetime.now(timezone.utc).isoformat()
                if action=="add":
                    for r in rows:
                        if (r["kind"],norm(r["label"]))==(kind,norm(label)):
                            if norm(r["value"])==norm(value):
                                return r
                            raise Conflict(r["ref"])
                    ident=db.execute("INSERT INTO notes(rev,blob) VALUES (1,?)",(b"",)).lastrowid
                    rev=1
                    item=dict(kind=kind,label=label,value=value,created=now,done=False)
                else:
                    item=next((r for r in rows if r["ref"]==ref.upper()),None)
                    if item is None:
                        raise Conflict("stale")
                    ident,rev=map(int,REF.fullmatch(ref).groups())
                    if action=="delete":
                        db.execute("DELETE FROM notes WHERE id=?",(ident,))
                        return {"deleted":True}
                    if action=="complete":
                        if item["kind"]!="commitment":
                            raise ValueError("commitment required")
                        item["done"]=True
                    else:
                        item["value"]=value
                    rev+=1
                item.update(ref=f"M{ident}.{rev}",updated=now,source=source)
                encrypted=cipher.encrypt(json.dumps(item,ensure_ascii=False).encode())
                db.execute("UPDATE notes SET rev=?,blob=? WHERE id=?",(rev,encrypted,ident))
                return item

    def select(self,scope,ref=None):
        with self.lock:
            now=self.clock()
            self.focus={k:v for k,v in self.focus.items() if 0<=now-v[0]<600}
            if ref is not None:
                if len(self.focus)>=128:
                    self.focus.pop(next(iter(self.focus)))
                self.focus[scope]=(now,ref)
            return self.focus.get(scope,(0,None))[1]


def find(rows,query):
    q=norm(query)
    today=datetime.now(LK).date()
    for term,days in (("yesterday",1),("ඊයේ",1),("iye",1),("today",0),("අද",0),("ada",0)):
        if q==term or q.startswith(term+" "):
            rows=[r for r in rows if datetime.fromisoformat(r["updated"]).astimezone(LK).date()==today-timedelta(days=days)]
            q=q[len(term):].strip()
            break
    if REF.fullmatch(q):
        return [r for r in rows if r["ref"]==q.upper()]
    if q=="pending":
        return [r for r in rows if r["kind"]=="commitment" and not r["done"]]
    words=q.split()
    if words:
        k=ALIASES.get(words[0],words[0])
        if k in KINDS:
            rows=[r for r in rows if r["kind"]==k]
            words=words[1:]
    return [r for r in rows if all(w in norm(r["label"]+" "+r["value"]) for w in words)]


def default_root():
    # Separate checkouts on the same PC must not share the owner's vault.
    from hashlib import sha256
    namespace=sha256(os.path.normcase(str(Path(__file__).resolve().parents[1])).encode()).hexdigest()[:16]
    return Path.home()/".friday"/"owner-memory"/namespace


vault=Vault(default_root())


def response_style(store=None):
    """Only fixed, recognized presentation choices. Never pass note text to a model."""
    choices={
        "language":{"sinhala":"Sinhala","සිංහල":"Sinhala","singlish":"Singlish","english":"English"},
        "length":{"short":"concise","brief":"concise","detailed":"detailed","කෙටි":"concise","විස්තරාත්මක":"detailed"},
        "tone":{"friendly":"friendly","formal":"formal","casual":"casual","direct":"direct","සුහද":"friendly"},
        "address":{"sir":"occasional Sir","no title":"omit titles","no sir":"omit titles"},
        "suggestions":{"off":"omit optional suggestions","on":"one useful suggestion when relevant"},
    }
    try:
        rows=(store or vault).apply(query="preference")
        selected=[]
        for row in rows:
            value=choices.get(norm(row["label"]),{}).get(norm(row["value"]))
            if value:
                selected.append(value)
        if selected:
            return "\nDefault reply style when the user does not specify one: "+", ".join(selected)+"."
    except (InvalidToken,sqlite3.Error,OSError,KeyError,ValueError,TypeError):
        pass
    return ""
