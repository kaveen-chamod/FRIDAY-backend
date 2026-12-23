"""Owner-only, explicitly requested jobs in Documents/Friday Workspace."""
import asyncio
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from difflib import SequenceMatcher
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import threading
import time

from app import workspace_documents as docs
from core import path_guard
from memory.private_context import vault

PREFIX=re.compile(r"^(?:friday[ ,]+)?workspace(?:\s+|$)",re.I)
HELP=("Documents/Friday Workspace\nworkspace init · list · find QUERY · summary FILE · compare A | B\n"
      "workspace project [FOLDER] · duplicates · organize · report A | B\n"
      "workspace history · approve ID · cancel ID · undo ID")
CATEGORIES={".pdf":"PDF",".docx":"Word",".xlsx":"Sheets",".csv":"Sheets",".txt":"Text",".md":"Text"}
MANIFESTS={"package.json","pyproject.toml","requirements.txt","Cargo.toml","go.mod","pom.xml"}
SOURCE={".py",".js",".ts",".jsx",".tsx",".rs",".go",".java",".css",".html"}
SKIP={"node_modules","dist","build","__pycache__","venv","config","secrets","credentials","replay-private","undone"}
MAX_FILE=5*1024**2
_LOCK=threading.BoundedSemaphore(1)
_POOL=ThreadPoolExecutor(max_workers=1,thread_name_prefix="workspace")


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def permitted(name):
    return (name and not name.startswith((".","~")) and name.casefold() not in SKIP
            and not name.endswith((" ",".")) and not re.search(
                r'[\x00-\x1f<>:"/\\|?*]|password|credential|api[_ -]?key|secret|private[_ -]?key|token|^con(?:\.|$)|^(?:nul|prn|aux|com\d|lpt\d)(?:\.|$)',name,re.I))


def linked(path):
    info=path.lstat()
    return (stat.S_ISLNK(info.st_mode) or bool(getattr(info,"st_file_attributes",0)&0x400)
            or stat.S_ISREG(info.st_mode) and info.st_nlink!=1)


class Workspace:
    def __init__(self,root,store,clock=time.time):
        self.root=Path(root).absolute()
        self.store=store
        self.clock=clock

    def path(self,rel="",internal=False):
        raw=rel.replace("\\","/")
        parts=raw.split("/") if raw else []
        if not all(permitted(p) or internal and p=="Undone" for p in parts):
            raise ValueError()
        p=self.root
        if p.resolve()!=p or os.path.lexists(p) and linked(p):
            raise PermissionError()
        for part in parts:
            p=p/part
            if os.path.lexists(p) and linked(p):
                raise PermissionError()
        if p.resolve()!=p:
            raise PermissionError()
        path_guard.check(p,write=True)
        return p

    def read(self,rel,internal=False):
        p=self.path(rel,internal)
        if not p.is_file() or p.stat().st_size>MAX_FILE:
            raise ValueError()
        with p.open("rb") as f:
            raw=f.read(MAX_FILE+1)
        if len(raw)>MAX_FILE:
            raise ValueError()
        return raw

    def files(self,folder="",top=False):
        start=self.path(folder)
        if not start.is_dir():
            raise FileNotFoundError()
        stack=[(start,0)]
        found=[]
        scanned=0
        while stack:
            directory,depth=stack.pop()
            with os.scandir(directory) as entries:
                for e in entries:
                    scanned+=1
                    if scanned>1500:
                        self.limited=True
                        return sorted(found)
                    if not permitted(e.name):
                        continue
                    p=Path(e.path)
                    if linked(p):
                        continue
                    if e.is_dir(follow_symlinks=False):
                        if not top and depth<5:
                            stack.append((p,depth+1))
                        elif not top:
                            self.limited=True
                    elif e.is_file(follow_symlinks=False) and (
                            p.suffix.lower() in docs.DOCS|SOURCE or p.name in MANIFESTS):
                        found.append(p.relative_to(self.root).as_posix())
        return sorted(found)

    def inspect(self,op,arg):
        files=self.files(arg if op=="project" else "")
        if op=="project":
            roots=[f for f in files if Path(f).name in MANIFESTS]
            entry=[f for f in files if Path(f).stem.casefold() in {"main","index","app","server","readme","manage","__main__"}]
            types=Counter(Path(f).suffix.lower() for f in files)
            frameworks=set()
            for f in roots[:10]:
                if Path(f).name!="package.json":
                    continue
                try:
                    package=json.loads(self.read(f))
                    deps=set(package.get("dependencies",{})) | set(package.get("devDependencies",{}))
                    frameworks.update(deps & {"express","react","vue","next","vite","svelte","typescript","@angular/core"})
                except Exception:
                    self.limited=True
            return (f"Project · {len(files)} recognized files\n"+
                    ", ".join(f"{k} {v}" for k,v in types.most_common(10))+
                    "\nManifests · "+(", ".join(roots[:10]) or "—")+
                    "\nRecognized package dependencies · "+(", ".join(sorted(frameworks)) or "—")+
                    "\nPossible entry points and guides · "+(", ".join(entry[:12]) or "—")+
                    "\nTest files · "+str(sum(bool(re.search(r"(^|/)(test_|tests?/)|\.test\.",f)) for f in files)))
        if op=="list":
            return f"{len(files)} files\n"+"\n".join(files[:40])
        groups=defaultdict(list)
        scores=[]
        words=arg.casefold().split()
        if op=="find" and not words:
            return HELP
        budget=24*1024**2
        parsed=0
        sizes=Counter(self.path(f).stat().st_size for f in files) if op=="duplicates" else {}
        for name in files:
            p=Path(name)
            low=name.casefold()
            if op=="find":
                points=10*int(arg.casefold() in low)+sum(3 for w in words if w in low)
                if not points and len(words)==1 and SequenceMatcher(None,words[0],p.stem.casefold()).ratio()>=.75:
                    points=2
                if points:
                    scores.append((points,name))
                    continue
                if p.suffix.lower() not in docs.DOCS:
                    continue
                if parsed>=20:
                    self.limited=True
                    continue
            size=self.path(name).stat().st_size
            if op=="duplicates" and sizes[size]<2:
                continue
            if size>MAX_FILE or size>budget:
                self.limited=True
                continue
            budget-=size
            try:
                raw=self.read(name)
                if op=="duplicates":
                    groups[digest(raw)].append(name)
                else:
                    parsed+=1
                    content=docs.preview(p.suffix.lower(),raw).casefold()
                    if all(w in content for w in words):
                        scores.append((1,name))
            except Exception:
                self.limited=True
        if op=="duplicates":
            dup=[v for v in groups.values() if len(v)>1]
            return f"Identical groups · {len(dup)}\n"+"\n".join(" = ".join(v) for v in dup[:15])
        return f"Matches · {len(scores)}\n"+"\n".join(n for _,n in sorted(scores,key=lambda x:(-x[0],x[1]))[:20])

    def documents(self,arg):
        paths=[x.strip() for x in arg.split("|")]
        if not 1<=len(paths)<=4 or len(set(p.casefold() for p in paths))!=len(paths):
            raise ValueError()
        records=[]
        for name in paths:
            ext=Path(name).suffix.lower()
            if ext not in docs.DOCS:
                raise ValueError()
            raw=self.read(name)
            records.append((name,docs.preview(ext,raw),digest(raw)))
        return records

    def save(self,job):
        with self.store.lock:
            file=self.store.root/"workspace.sqlite3"
            if file.exists() and not (self.store.root/"context.key").is_file():
                raise ValueError()
            cipher=self.store._cipher()
            with closing(sqlite3.connect(file,timeout=2)) as db,db:
                db.execute("CREATE TABLE IF NOT EXISTS actions(id TEXT PRIMARY KEY, blob BLOB)")
                db.execute("INSERT OR REPLACE INTO actions VALUES(?,?)",
                           (job["id"],cipher.encrypt(json.dumps(job).encode())))

    def lookup(self,key=""):
        file=self.store.root/"workspace.sqlite3"
        if not file.is_file() or not (self.store.root/"context.key").is_file():
            return []
        with self.store.lock,closing(sqlite3.connect(file,timeout=2)) as db:
            cipher=self.store._cipher()
            sql="SELECT id,blob FROM actions "+("WHERE id=?" if key else "ORDER BY rowid DESC LIMIT 15")
            result=[]
            for ident,blob in db.execute(sql,(key,) if key else ()):
                row=json.loads(cipher.decrypt(blob))
                if ident!=row["id"] or row["root"]!=str(self.root):
                    raise ValueError()
                result.append(row)
            return result

    def preview(self,op,arg):
        key=secrets.token_hex(6)
        job=dict(id=key,root=str(self.root),op=op,status="review",expires=self.clock()+300,moves=[])
        if op=="organize":
            for name in self.files(top=True):
                ext=Path(name).suffix.lower()
                if ext not in CATEGORIES or name in MANIFESTS or Path(name).stem.lower() in ("readme","license","changelog"):
                    continue
                if len(job["moves"])>=12:
                    self.limited=True
                    break
                dest=CATEGORIES[ext]+"/"+name
                if os.path.lexists(self.path(dest)):
                    raise FileExistsError()
                job["moves"].append([name,dest,digest(self.read(name))])
            if not job["moves"]:
                return "No loose documents to organize."
            lines=[f"{a} → {b}" for a,b,_ in job["moves"]]
        else:
            records=self.documents(arg)
            job["inputs"]=[[name,h] for name,_,h in records]
            job["target"]=f"Reports/Friday-{key}.docx"
            lines=[" + ".join(n for n,_,_ in records)+" → "+job["target"]]
        text="\n".join(lines)
        if len(text)>1500:
            raise ValueError()
        self.save(job)
        return f"Preview · {op}\n{text}\n5 min · workspace approve {key}\nworkspace cancel {key}"

    def move(self,src,dest,h):
        a,b=self.path(src,True),self.path(dest,True)
        if digest(self.read(src,True))!=h or os.path.lexists(b):
            raise FileExistsError()
        b.parent.mkdir(exist_ok=True)
        self.path(dest,True)
        if os.name=="nt":
            a.rename(b)  # Windows refuses an existing destination.
        else:
            os.link(a,b,follow_symlinks=False)
            a.unlink()

    def change(self,op,key):
        if not re.fullmatch("[0-9a-f]{12}",key):
            raise ValueError()
        rows=self.lookup(key)
        if not rows:
            return "Unknown workspace ID."
        job=rows[0]
        if job["status"]=="review" and self.clock()>=job["expires"]:
            job["status"]="expired"
            self.save(job)
        if op=="cancel" and job["status"]=="review":
            job["status"]="cancelled"
            self.save(job)
        if op=="approve" and job["status"]=="review":
            if job["op"]=="report":
                records=self.documents(" | ".join(n for n,_ in job["inputs"]))
                if [[n,h] for n,_,h in records]!=job["inputs"]:
                    raise ValueError()
                raw=docs.report([(n,t) for n,t,_ in records])
                target=self.path(job["target"])
                if len(raw)>MAX_FILE or os.path.lexists(target):
                    raise FileExistsError()
                target.parent.mkdir(exist_ok=True)
                job["moves"]=[["Undone/"+target.name,job["target"],digest(raw)]]
            else:
                for src,dest,h in job["moves"]:
                    if os.path.lexists(self.path(dest)) or digest(self.read(src))!=h:
                        raise FileExistsError()
            job["status"]="partial"
            self.save(job)
            if job["op"]=="report":
                with self.path(job["target"]).open("xb") as f:
                    f.write(raw)
                if self.read(job["target"])!=raw:
                    raise OSError()
            else:
                for move in job["moves"]:
                    self.move(*move)
            job["status"]="done"
            self.save(job)
        elif op=="undo" and job["status"] in ("done","partial"):
            reverse=[]
            for src,dest,h in reversed(job["moves"]):
                if os.path.lexists(self.path(src,True)):
                    if os.path.lexists(self.path(dest)) or digest(self.read(src,True))!=h:
                        raise FileExistsError()
                    continue
                if digest(self.read(dest))!=h:
                    raise ValueError()
                reverse.append((dest,src,h))
            job["status"]="partial"
            self.save(job)
            for move in reverse:
                self.move(*move)
            job["status"]="undone"
            self.save(job)
        return f"{key} · {job['status']} · {job.get('target','organize')}"

    def answer(self,text):
        self.limited=False
        try:
            body=PREFIX.sub("",text.strip(),count=1)
            op,_,arg=body.partition(" ")
            op=op.lower()
            arg=arg.strip()
            if not op or op=="help":
                return HELP
            if op=="init" and not arg:
                self.path().mkdir(mode=0o700,exist_ok=True)
                return "Workspace ready · Documents/Friday Workspace"
            if len(body)>900 or not self.path().is_dir():
                return "Use a folder named Friday Workspace inside Documents."
            if op in ("list","duplicates","organize","history") and arg:
                return HELP
            if op in ("find","project","list","duplicates"):
                result=self.inspect(op,arg)
            elif op in ("summary","compare"):
                records=self.documents(arg)
                if (op=="summary")!=(len(records)==1):
                    return HELP
                result="Preview only · "+(docs.summary(records[0][1]) if op=="summary" else
                        docs.compare([(n,t) for n,t,_ in records]))
            elif op in ("organize","report"):
                result=self.preview(op,arg)
            elif op in ("approve","cancel","undo"):
                result=self.change(op,arg)
            elif op=="history":
                result="\n".join(f"{r['id']} · {r['op']} · {r['status']}" for r in self.lookup()) or "No operations."
            else:
                return HELP
            return result[:1750]+("\nPartial results · scan limit or unreadable file." if self.limited or len(result)>1750 else "")
        except docs.EmptyDocument:
            return "No readable text in the preview. Scanned pages need OCR."
        except FileExistsError:
            return "Workspace blocked. A file changed or a destination exists. Check workspace history."
        except Exception:
            return "Workspace blocked. Check path, file format, size and changes. Use workspace history before retrying."


async def reply(text):
    if not _LOCK.acquire(blocking=False):
        return "Workspace busy. Please try again shortly."
    try:
        workspace=Workspace(Path.home()/"Documents"/"Friday Workspace",vault)
        future=_POOL.submit(workspace.answer,text)
    except BaseException:
        _LOCK.release()
        raise
    future.add_done_callback(lambda _: _LOCK.release())
    return await asyncio.wrap_future(future)
