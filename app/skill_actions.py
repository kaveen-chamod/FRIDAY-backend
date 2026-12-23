"""Reviewed, bounded adapters. Only the original owner text can supply parameters."""
import json
import os
import re
import subprocess
from datetime import datetime
from pathlib import Path

from app.task_planner import PREFIX
from app.delegation import TRADE
from memory.private_context import LK, safe

TOPICS = {
    "gmail": r"\b(?:gmail|emails|inbox|email(?!\s+(?:them|it|me|to|him|her)))\b|ඊමේල්",
    "calendar": r"\bcalendar\b|කැලැන්ඩර",
    "reminders": r"\breminders?\b|මතක් කිරීම්",
    "files": r"\b(?:files|saved reports)\b|ගොනු",
    "agenda": r"\b(?:commitments|promises|porondu|pending tasks)\b|පොරොන්දු",
    "export": r"\b(?:save|export|document|report file)\b|ගොනුවකට",
}
SPECIAL = r"web search|search the web|research|development plan|dev plan|open calculator|remind me|open notepad"
GUIDE = ("No action taken. Try ‘Delegate: check Gmail, calendar and reminders’ "
         "or ‘Delegate: web search: Python tutorials’.")
DESCRIPTIONS = {
    "gmail":"Gmail · up to 4 important unread inbox subjects",
    "calendar":"Google Calendar · today in Colombo, up to 4 events",
    "reminders":"Friday · next 4 scheduled reminders",
    "files":"List up to 10 local Friday report filenames",
    "agenda":"Private commitments · first 4 pending labels",
    "export":"Save these results in a new unencrypted local .txt report",
    "search":"Send this query to web search",
    "develop":"Send this Python project description to the development planner only",
    "launch":"Launch Windows application",
    "remind":"Schedule once in Friday (Colombo time, normal reminder sync and delivery)",
}
EFFECTS = {"launch","remind","export"}


def matches(text):
    if not PREFIX.match(text.strip()):
        return False
    return bool(re.search(SPECIAL,text,re.I) or any(
        re.search(p,text,re.I) for k,p in TOPICS.items() if k!="agenda"))


def parse(text):
    body = PREFIX.sub("",text.strip()).strip(" .?!")
    if not body or len(body)>400 or re.search(
        TRADE+r"|\b(?:don't|not|never|without|except|skip|ignore|epa|delete|send|forward|"
        r"cancel|tomorrow|yesterday|remove|install|execute|monitor|screen|finance|lecture|meeting|"
        r"auth|offline|password|token|secret)\b|එපා|හැර|මකන්න|යවන්න|[\r\n;|]|://",body,re.I):
        raise ValueError()
    # Validate the date separately so the contact filter never sees a date
    # followed immediately by the hour as one possible phone number.
    if not re.match(r"remind me \d{4}-\d\d-\d\d \d\d:\d\d\s*:",body,re.I):
        body = safe(body,400)
    arg = ""
    query = re.fullmatch(r"(web search|research|search the web|development plan|dev plan)\s*:\s*(.+)",body,re.I)
    reminder = re.fullmatch(r"remind me (\d{4}-\d\d-\d\d \d\d:\d\d)\s*:\s*(.+)",body,re.I)
    if query:
        names = ["develop" if query[1].lower().startswith("dev") else "search"]
        arg = query[2]
    elif reminder:
        names = ["remind"]
        arg = reminder[1]+" "+safe(reminder[2],300)
        when(arg)
    elif re.fullmatch(r"open (notepad|calculator)",body,re.I):
        names = ["launch"]
        arg = body.lower().split()[1]
    else:
        if re.search(SPECIAL,body,re.I):
            raise ValueError()
        names = [name for name,p in TOPICS.items() if re.search(p,body,re.I)]
        if not set(names)-{"export"}:
            raise ValueError()
        if re.search(r"\b(?:edit|move|copy|reply|write|create event|schedule|open|read file|upload|download)\b",body,re.I):
            raise ValueError()
    return "skills|"+json.dumps([names,arg],ensure_ascii=False)


def when(arg):
    dt = datetime.strptime(arg[:16],"%Y-%m-%d %H:%M").replace(tzinfo=LK)
    if dt<=datetime.now(LK) or not arg[17:].strip():
        raise ValueError()
    return dt


def decode(spec):
    names,arg = json.loads(spec.split("|",1)[1])
    if (not isinstance(names,list) or not names or not isinstance(arg,str)
            or not all(isinstance(n,str) and n in DESCRIPTIONS for n in names)
            or len(set(names))!=len(names)):
        raise ValueError()
    if arg:
        if len(names)!=1 or names[0] not in ("launch","remind","search","develop"):
            raise ValueError()
    elif not set(names)<=TOPICS.keys() or names==["export"] or "export" in names[:-1]:
        raise ValueError()
    return names,arg


def preview(spec,key):
    names,arg = decode(spec)
    return ("\n".join(DESCRIPTIONS[n] for n in names) + (f"\n{arg}" if arg else "")
            + f"\nApprove within 5 min · task approve {key}\ntask cancel {key}")


def clean(value,n=100):
    return " ".join(str(value).split())[:n]


def report_root(store):
    root = store.root/"reports"
    if root.resolve()!=store.root.resolve()/"reports":
        raise ValueError()
    return root


PARALLEL_READS = frozenset({"gmail", "calendar", "files", "agenda", "reminders", "search"})


def run(step, spec, state, store, key, results, *, position=None):
    names,arg = decode(spec)
    index = len(results) if position is None else position
    if index != len(results) and (index != len(results)+1 or
            not set(names[len(results):index+1]) <= PARALLEL_READS):
        raise ValueError()
    if step!=names[index]:
        raise ValueError()
    if step=="gmail":
        from plugins.email_gmail import _list_recent
        items = _list_recent("in:inbox is:unread is:important",4,interactive=False)
        lines = [clean(i["subject"]) for i in items[:4]]
    elif step=="calendar":
        from plugins.calendar_google import list_events_for_date
        items = list_events_for_date(datetime.now(LK).date(),4,"Asia/Colombo",interactive=False)
        lines = [clean(f"{i['start_local']} {i.get('summary','(untitled)')}") for i in items[:4]]
    elif step=="reminders":
        items = state.scheduler.store.list_tasks()
        lines = [clean(f"{i['trigger_time']} {i['task_description']}") for i in items[:4]]
    elif step=="agenda":
        lines = [clean(i["label"]) for i in store.apply(query="pending")[:4]]
    elif step=="files":
        lines = sorted(p.name for p in report_root(store).glob("Friday-*.txt")
                       if re.fullmatch(r"Friday-[a-f0-9]{10}\.txt",p.name)
                       and p.is_file() and not p.is_symlink())[:10]
    elif step=="export":
        root = report_root(store)
        root.mkdir(mode=0o700,exist_ok=True)
        path = root/f"Friday-{key}.txt"
        content = "\n\n".join(results).encode("utf-8")
        with path.open("xb") as f:
            f.write(content)
        if path.read_bytes()!=content:
            raise OSError()
        return f"Saved · {path}"
    elif step=="remind":
        scheduler = state.scheduler.store
        ident = "task_"+key
        due = when(arg).isoformat()
        scheduler.add_task(task_description=arg[17:],trigger_time=due,task_id=ident)
        row = scheduler.get_task(ident)
        if not row or row["task_description"]!=arg[17:] or datetime.fromisoformat(row["trigger_time"])!=datetime.fromisoformat(due):
            raise RuntimeError()
        return f"Reminder · {ident} · {due}"
    elif step=="launch":
        program = {"notepad":"notepad.exe","calculator":"calc.exe"}[arg]
        if os.name!="nt":
            raise OSError()
        path = Path(os.environ["SystemRoot"])/"System32"/program
        child = subprocess.Popen([str(path)],cwd=path.parent,shell=False)
        return f"Launch requested · {arg} · PID {child.pid}"
    elif step=="search":
        from actions.web_search import _ddg_search
        rows = _ddg_search(arg,3)
        lines = [clean(r["title"])+" "+r["url"] for r in rows[:3]
                 if re.fullmatch(r"https?://[^\s]{1,450}",r["url"])]
        if not lines:
            raise RuntimeError("No verified links")
    elif step=="develop":
        from actions.dev_agent import _plan_project
        plan = _plan_project(arg,"Python")
        lines = [clean(f"{f['path']} · {f['description']}",180) for f in plan["files"][:8]]
        if not lines:
            raise ValueError()
    else:
        raise ValueError()
    return step+" · "+str(len(lines))+"\n"+"\n".join(lines)
