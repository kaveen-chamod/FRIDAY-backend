"""Owner-requested planning from existing records. No polling, dispatch or network."""
from collections import defaultdict
from datetime import datetime, timedelta, time
import json
import math
import re

from memory.private_context import LK, norm

ALIASES = {
    "my day":"today", "my day tomorrow":"tomorrow", "my morning":"morning",
    "my evening":"evening", "my priorities":"priorities", "my habits":"habits",
    "my goals":"goals", "my unfinished work":"unfinished", "my promises":"promises",
    "my next step":"next", "my knowledge":"knowledge", "my lessons":"lessons",
    "අද මගේ වැඩ":"today", "හෙට මගේ වැඩ":"tomorrow", "උදේ සාරාංශය":"morning",
    "හවස සාරාංශය":"evening", "මගේ ඉලක්ක":"goals", "මගේ පුරුදු":"habits",
    "මගේ ඉතිරි වැඩ":"unfinished", "මුලින්ම මොකද කරන්න ඕනේ":"next",
    "ada mage wada":"today", "heta mage wada":"tomorrow", "mage ilakka":"goals",
    "mage ithiri wada":"unfinished", "ude summary eka":"morning", "hawasa summary eka":"evening",
}


def intent(text):
    t = re.sub(r"^friday[ ,]+","",norm(text.strip(" ?.!\n")))
    if t in ALIASES:
        return ALIASES[t], ""
    for prefix in ("my knowledge","my lessons"):
        if t.startswith(prefix+" ") and len(t)<=140:
            return ALIASES[prefix], t[len(prefix):].strip()
    return None


def stamp(raw):
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw))
        if len(str(raw))==10:
            dt = datetime.combine(dt.date(),time.max)
        return dt.astimezone(LK) if dt.tzinfo else dt.replace(tzinfo=LK)
    except (ValueError,OverflowError):
        return None


def terms(text):
    return {s for s in re.split(r"[\s,./:;_\-()\[\]]+",norm(text)) if len(s)>=3
            and s not in {"the","with","and","for","from","this","that","කරන්න","මගේ"}}


def habits(done,now):
    """Count distinct dates, not repeated clicks or the number of tasks."""
    days=defaultdict(set)
    for task in done:
        dt=stamp(task.get("completed_at"))
        if dt and dt<=now and 0<=(now.date()-dt.date()).days<30:
            period="morning" if dt.hour<12 else "afternoon" if dt.hour<18 else "evening"
            days[period].add(dt.date())
    return sorted(((k,len(v)) for k,v in days.items() if len(v)>=3),key=lambda x:-x[1])


def rank(task,now,day,focus=""):
    due=stamp(task.get("due_at"))
    bucket=0 if due and due<now else 1 if due and due.date()<=day else 2
    aligned=bool(terms(focus)&terms(task["title"]+" "+task.get("category","")))
    return (bucket,task["priority"],due or datetime.max.replace(tzinfo=LK),
            not aligned,task.get("status")!="IN_PROGRESS",task.get("created_at",""),task["task_id"])


def minute(raw):
    if raw=="24:00":
        return 1440
    dt=datetime.strptime(raw,"%H:%M")
    return dt.hour*60+dt.minute


def hm(m):
    return f"{m//60:02d}:{m%60:02d}"


def schedule(tasks,day,now,busy,start=480,end=1260):
    """Fit complete tasks into gaps. Leave a ten-minute buffer after each block."""
    if day<now.date():
        return [],list(tasks)
    if day==now.date():
        start=max(start,now.hour*60+now.minute+int(bool(now.second or now.microsecond)))
    occupied=sorted(busy)
    planned,remaining=[],[]
    for t in tasks:
        duration=max(5,int(t.get("estimated_minutes") or 30))
        cursor=start
        for left,right in occupied:
            if cursor+duration<=left:
                break
            cursor=max(cursor,right+10)
        if cursor+duration>end:
            remaining.append(t)
            continue
        finish=cursor+duration
        occupied.append((cursor,finish))
        occupied.sort()
        planned.append(dict(type="planned_task",task_id=t["task_id"],title=t["title"],
                            priority=t["priority"],due_at=t.get("due_at",""),
                            start=hm(cursor),end=hm(finish)))
    return sorted(planned,key=lambda r:r["start"]),remaining


def knowledge(rows,query,lessons):
    kinds=("correction","failure","decision") if lessons else ("project","decision","note","correction","failure","relationship")
    groups=[]
    for kind in kinds:
        relevant=[r for r in rows if r["kind"]==kind and
                  all(w in norm(r["label"]+" "+r["value"]) for w in query.split())]
        if relevant:
            groups.append(f"{kind} ({len(relevant)})\n"+"\n".join(
                f"{r['ref']} · {r['label']} — {r['value'][:140]}" for r in relevant[:4]))
    return "\n".join(groups)[:3300] or "No matching records. / ගැළපෙන සටහන් නැහැ."


def promise(row):
    tags=re.findall(r"\[([^\]]+)\]",row["value"][:100].casefold())
    priority=next((p for k,p in (("urgent",0),("හදිසි",0),("high",1),("වැදගත්",1),("low",3),("අඩු",3)) if k in tags),2)
    due=next((s[4:].strip() for s in tags if s.startswith("due ")), "")
    return dict(task_id=row["ref"],title=row["label"],priority=priority,due_at=due,
                created_at=row["created"],estimated_minutes=30,promise=True)


def report(request,service,vault,now=None,sinhala=False):
    mode,query=request
    now=(now or datetime.now(LK)).astimezone(LK)
    day=now.date()+timedelta(days=int(mode=="tomorrow"))
    rows=vault.apply()
    if mode in {"knowledge","lessons"}:
        return knowledge(rows,query,mode=="lessons")
    prefs={norm(r["label"]):norm(r["value"]) for r in rows if r["kind"]=="preference"}
    si=sinhala or prefs.get("language") in {"sinhala","සිංහල"}
    def tr(en,lk):
        return lk if si else en
    uid=service.owner_user_id
    store=service.store
    def tasks(status):
        return store.list_personal_tasks(uid,status=status,limit=200)
    done=tasks("DONE")
    pattern=habits(done,now)
    focus=prefs.get("focus","")
    periods={"morning":"උදේ","afternoon":"දවල්","evening":"හවස"}
    lines=[f"{day} · Asia/Colombo"]
    if mode in ("morning","evening") and pattern:
        period,count=pattern[0]
        lines.append(tr(f"Past 30 days · tasks finished in the {period} on {count} days",
                        f"පසුගිය දින 30 ඇතුළත දින {count}ක {periods[period]} වැඩ අවසන් කරලා තියෙනවා."))
    if mode=="habits":
        lines.append(tr("Completion patterns · last 30 days","පසුගිය දින 30 තුළ වැඩ අවසන් කළ රටාව"))
        for period,count in pattern:
            lines.append(tr(f"{period} · {count} distinct days",f"{periods[period]} · දින {count}ක්"))
        if not pattern:
            lines.append(tr("No time period repeated on three different days.","වෙනස් දින තුනකවත් එකම කාලයේ වැඩ අවසන් කළ සටහන් නැහැ."))
        for label in ("focus","work hours","length","language","tone"):
            if label in prefs:
                lines.append(f"{label} · {prefs[label][:80]}")
        return "\n".join(lines)
    pending,started=tasks("PENDING"),tasks("IN_PROGRESS")
    active=pending+started
    promises=[promise(r) for r in rows if r["kind"]=="commitment" and not r["done"]]
    work=sorted(promises if mode=="promises" else active+promises,
                key=lambda t:rank(t,now,day,focus))
    goals=store.list_personal_goals(uid,status="ACTIVE")
    far=datetime.max.replace(tzinfo=LK)
    goals.sort(key=lambda g:(not bool(terms(g["title"])&terms(focus)),stamp(g["deadline_at"]) or far))
    short=prefs.get("length") in ("short","brief","කෙටි")
    if mode=="evening":
        finished=[t["title"] for t in done if (dt:=stamp(t.get("completed_at"))) and dt.date()==day and dt<=now]
        lines.append(tr("Tasks finished today","අද අවසන් කළ වැඩ")+f" · {len(finished)}")
        lines.extend("✓ "+s[:90] for s in finished[:4])
    if mode!="goals":
        lines.append(tr("Unfinished","ඉතිරි වැඩ")+f" · {len(work)}  |  "+tr("Promises","පොරොන්දු")+f" · {len(promises)}")
        limit=12 if mode in {"unfinished","promises","priorities"} else 1 if mode=="next" or short else 3
        for t in work[:limit]:
            due=stamp(t.get("due_at"))
            suffix=""
            if due:
                suffix=" · "+due.strftime("%Y-%m-%d %H:%M")
                if due<now:
                    suffix+=tr(" overdue"," කල් ඉකුත් වෙලා")
            elif t.get("due_at"):
                suffix=tr(" · check date"," · දිනය බලන්න")
            if t.get("status")=="IN_PROGRESS":
                suffix+=tr(" · started"," · පටන් අරන්")
            ref=t["task_id"] if t.get("promise") else "P"+str(t["priority"])
            lines.append(f"{ref} · {t['title'][:80]}{suffix}")
    if mode in {"morning","evening","goals","today","tomorrow","next"}:
        lines.append(tr("Active goals","දැනට තියෙන ඉලක්ක")+f" · {len(goals)}")
        for g in goals[:10 if mode=="goals" else 1 if short else 3]:
            left=max(0,g["target_value"]-g["current_progress"])
            deadline=stamp(g["deadline_at"])
            note=""
            if deadline:
                days=(deadline.date()-now.date()).days+1
                note=" · "+deadline.strftime("%Y-%m-%d")
                if deadline<now:
                    note+=tr(" overdue"," කල් ඉකුත් වෙලා")
                elif days>0 and math.isfinite(left):
                    note+=tr(f" · {left/days:.2f}/day",f" · දිනකට {left/days:.2f}")
            lines.append(f"{g['title'][:65]} · {g['current_progress']:g}/{g['target_value']:g} {g['unit'][:25]}{note}")
    if mode == "goals" and prefs.get("suggestions") != "off":
        for goal in goals:
            if goal["target_value"] <= goal["current_progress"]:
                continue
            related = next((task for task in work if terms(task["title"]) & terms(goal["title"])), None)
            if related:
                suggestion = tr("Possible next step", "ඊළඟට කරන්න පුළුවන් වැඩක්") + " · " + related["title"][:70]
                if pattern:
                    period, count = pattern[0]
                    suggestion += tr(f" · Try {period} based on {count} completion days",
                                     f" · දින {count}ක් වැඩ අවසන් කළ {periods[period]} කාලය උත්සාහ කරන්න")
            else:
                suggestion = tr("Choose one small task for", "මේ ඉලක්කයට එක කුඩා වැඩක් තෝරන්න") + " · " + goal["title"][:65]
            lines.append(suggestion)
            break
    if mode in {"today","tomorrow","morning"}:
        lines.extend(timetable(store,uid,work,day,now,prefs,tr,short))
    if mode in {"next","morning","evening","today","tomorrow"} and (mode=="next" or prefs.get("suggestions")!="off"):
        if work:
            first=work[0]
            reason=tr("top priority","ප්‍රමුඛතාව අනුව")
            due=stamp(first.get("due_at"))
            if due and due<now:
                reason=tr("past its deadline","නියමිත කාලය ඉක්මවලා")
            elif due and due.date()<=day:
                reason=tr("due by the selected day","මේ දිනය ඇතුළත අවසන් කරන්න තියෙනවා")
            elif first.get("status")=="IN_PROGRESS":
                reason=tr("already started","දැනටමත් පටන් අරන්")
            lines.append(tr("Review first","මුලින්ම බලන්න")+f" · {first['title'][:80]} ({reason})")
            related=terms(first["title"])
            for kind in ("correction","failure","decision"):
                match=next((r for r in rows if r["kind"]==kind and related&terms(r["label"])),None)
                if match:
                    lines.append(tr("Related record","අදාළ සටහන")+f" · {kind} {match['ref']} · {match['value'][:140]}")
                    break
        elif goals:
            lines.append(tr("Choose a small next task for","ඊළඟ කුඩා වැඩක් තෝරන්න")+f" · {goals[0]['title'][:80]}")
    if any(len(group)==200 for group in (pending,started,done)):
        lines.append(tr("Up to 200 records per status.","එක් තත්ත්වයකට සටහන් 200ක් දක්වා."))
    return "\n".join(lines)[:3400]


def timetable(store,uid,work,day,now,prefs,tr,short):
    start,end=480,1260
    hours=prefs.get("work hours","")
    if re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d-(?:(?:[01]\d|2[0-3]):[0-5]\d|24:00)",hours):
        a,b=map(minute,hours.split("-"))
        if a<b:
            start,end=a,b
    saved=store.get_daily_plan(uid,day.isoformat())
    busy=[]
    fixed=set()
    output=[tr("Suggested times · no live calendar check","යෝජිත වේලාවන් · Calendar එක දැන් පරීක්ෂා කළේ නැහැ")]
    if saved:
        for event in json.loads(saved["schedule_json"]):
            if event["type"]=="calendar_event" or saved["status"]=="APPROVED":
                left,right=minute(event["start"]),minute(event["end"])
                if right<=left:
                    raise ValueError()
                busy.append((left,right))
                if event.get("task_id"):
                    fixed.add(event["task_id"])
        output.append(tr("Reserved saved blocks","කලින් වෙන් කළ කාල කොටස්")+f" · {len(busy)}")
    planned,remaining=schedule([t for t in work if t["task_id"] not in fixed],day,now,busy,start,end)
    for item in planned[:3 if short else 8]:
        due=stamp(item["due_at"])
        late=due and datetime.combine(day,time.min,LK)+timedelta(minutes=minute(item["end"]))>due
        output.append(f"{item['start']}–{item['end']} · {item['title'][:70]}"+(tr(" (late)"," (ප්‍රමාදයි)") if late else ""))
    if remaining:
        output.append(tr("No available slot","කාලය මදි")+f" · {len(remaining)} · "+", ".join(t["title"][:40] for t in remaining[:3]))
    return output
