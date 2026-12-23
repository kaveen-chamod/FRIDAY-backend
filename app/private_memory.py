"""Private text commands bypass shared history, model prompts and trading routes."""
import asyncio
import re
import sqlite3
from datetime import datetime
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from memory.private_context import ALIASES,KINDS,LK,REF,Conflict,InvalidToken,norm,vault
from app import decision_matrix, delegation, autonomous_tasks, task_planner, skill_actions, personal_insights

START = re.compile(r"^(?:friday[ ,]+)?(remember(?: that)?|mathaka thiyaganna|mathaka tiyaganna|මතක තියාගන්න|මතක තබාගන්න|recall|memory|mataka da|mathakada|මතකද|correct memory|forget memory|complete memory|what did we decide(?: about)?|what did i promise|අපි ගත්ත තීරණ|මගේ පොරොන්දු)(?=$|[\s:?.])[\s:]*",re.I)
GUIDE="remember project Friday = Phase 30\nrecall project Friday\ncorrect memory M1.1 = new text\nforget memory M1.1"
UNAVAILABLE="Private memory unavailable. No action confirmed. / මතකය දැන් තහවුරු කරන්න බැහැ."


from app import adaptive, digital_workspace, research


def command(text):
    if adaptive.PREFIX.match(text.strip()):
        return True
    if research.PREFIX.match(text.strip()) or digital_workspace.PREFIX.match(text.strip()):
        return True
    if personal_insights.intent(text) or task_planner.matches(text) or delegation.parse(text):
        return True
    if autonomous_tasks.COMMAND.match(text.strip()):
        return True
    if decision_matrix.PRIVATE.match(text.strip()):
        return True
    match=START.match(text.strip())
    if not match:
        return False
    if norm(match[1])=="memory":
        return norm(text.strip()[match.end():]) in ("","help","list")
    return True


def describe(item):
    stamp=datetime.fromisoformat(item["updated"]).astimezone(LK).strftime("%Y-%m-%d %H:%M")
    return f"{item['ref']} · {item['kind']} · {stamp} LK\n{item['label']} — {item['value']}"+(" ✓" if item["done"] else "")


def answer(text,scope,source="chat",quoted=None,store=None):
    request = personal_insights.intent(text)
    if request:
        from app.personal_assistant import PersonalAssistantService
        try:
            return personal_insights.report(request,PersonalAssistantService(),store or vault,
                sinhala=not request[0] in ("knowledge","lessons") and not re.match(r"^(?:friday[ ,]+)?my ",norm(text)))
        except (InvalidToken,OSError,sqlite3.Error,ValueError,KeyError,TypeError,OverflowError):
            return "I couldn't verify your saved plan. / සුරැකි වැඩ සැලැස්ම තහවුරු කරගන්න බැහැ."
    if autonomous_tasks.COMMAND.match(text.strip()):
        return autonomous_tasks.queue.answer(text)
    if task_planner.matches(text):
        return task_planner.GUIDE
    request = delegation.parse(text)
    if request:
        return autonomous_tasks.queue.answer(request) if request.startswith("task ") else request
    store=store or vault
    if decision_matrix.PRIVATE.match(text.strip()):
        lang=decision_matrix.language(text)
        ref=text.split("|",2)[1].strip().upper()
        if not REF.fullmatch(ref):
            return decision_matrix.invalid(lang)
        try:
            rows=store.apply(query=ref)
            if len(rows)!=1 or rows[0]["kind"] not in ("preference","decision"):
                return decision_matrix.wording(lang,"Review the current preference or decision ID.",
                    "අලුත්ම මනාප හෝ තීරණ අංකය බලන්න.","Latest preference hari decision ID eka balanna.")
            table=decision_matrix.Comparison.parse(text,stored=rows[0]["value"])
            return ref+" · "+table.report(lang)
        except (InvalidToken,sqlite3.Error,OSError,KeyError,RuntimeError):
            return UNAVAILABLE
        except ValueError:
            return decision_matrix.invalid(lang)
    m=START.match(text.strip())
    if not m:
        return None
    cmd=norm(m[1])
    arg=text.strip()[m.end():].strip().rstrip("?").strip()
    if cmd=="memory" and arg.casefold()=="help":
        return GUIDE
    if cmd=="memory" and arg.casefold()=="list":
        arg=""
    si=bool(re.search(r"[\u0d80-\u0dff]|mathaka|mataka",text,re.I))
    def tr(en,sinhala):
        return sinhala if si else en
    try:
        if cmd in ("remember","remember that","mathaka thiyaganna","mathaka tiyaganna","මතක තියාගන්න","මතක තබාගන්න"):
            label,sep,value=arg.partition("=")
            tag,_,rest=label.strip().partition(" ")
            kind=ALIASES.get(norm(tag),norm(tag))
            if kind not in KINDS:
                kind="note"
            else:
                label=rest
            if not sep:
                value=label
                label=" ".join(label.split()[:5])[:85]
            if not label.strip() or not value.strip():
                return GUIDE
            row=store.apply("add",kind=kind,label=label,value=value,source=source)
        elif cmd in ("correct memory","forget memory","complete memory"):
            ref,sep,value=arg.partition("=")
            ref=ref.strip().upper()
            if quoted and ref and ref!=quoted:
                return tr("The reply and ID disagree. No change.","Reply එකේ අංකය වෙනස්. කිසිවක් වෙනස් කළේ නැහැ.")
            action={"correct memory":"correct","forget memory":"delete","complete memory":"complete"}[cmd]
            if action=="correct" and not ref and quoted:
                ref=quoted
            if not REF.fullmatch(ref) or bool(sep)!=(action=="correct"):
                return GUIDE
            row=store.apply(action,ref=ref,value=value,source=source)
            if action=="delete":
                store.select(scope,"")
                return tr("Deleted ","ඉවත් කළා ")+ref
        else:
            if cmd.startswith("what did we decide") or cmd=="අපි ගත්ත තීරණ":
                arg="decision "+arg
            elif cmd in ("what did i promise","මගේ පොරොන්දු"):
                arg="commitment "+arg
            if norm(arg) in {"it","that","eka","ඒක","that one"} or (not arg and quoted):
                arg=quoted or store.select(scope)
                if not arg:
                    return tr("Which memory? Send its M number and version.","මොන මතකයද? M අංකය සහ version එක එවන්න.")
            rows=store.apply(query=arg)
            store.select(scope,rows[0]["ref"] if len(rows)==1 else "")
            if not rows:
                return tr("No matching saved memory.","ගැළපෙන මතකයක් නැහැ.")
            if len(rows)==1:
                return describe(rows[0])
            return tr("Choose a memory with recall M…","අදාළ අංකය recall M… ලෙස එවන්න.")+"\n"+"\n".join(
                f"{r['ref']} · {r['kind']} · {r['label']}" for r in rows[:10])
        store.select(scope,row["ref"])
        return tr("Saved privately. ","පෞද්ගලිකව මතක තියාගත්තා. ")+row["ref"]
    except Conflict as exc:
        ref=str(exc)
        store.select(scope,"")
        if REF.fullmatch(ref):
            return tr("Already saved with a different value. Review ","වෙනස් සටහනක් තියෙනවා. මුලින් බලන්න ")+f"recall {ref}"
        return tr("That version is unavailable. Review the latest entry.","ඒ version එක නැහැ. අලුත්ම සටහන බලන්න.")
    except (InvalidToken,sqlite3.Error,OSError,KeyError,RuntimeError):
        return UNAVAILABLE
    except ValueError:
        return tr("Invalid or sensitive content. Use a short non-secret note.","රහස් හෝ වැරදි දත්ත ඇතුළත් කරන්න බැහැ.")


async def chat_answer(text, scope, source, quoted=None):
    """Return quick background results in the same authenticated reply."""
    if adaptive.PREFIX.match(text.strip()):
        return await asyncio.to_thread(adaptive.command, text, vault)
    if research.PREFIX.match(text.strip()):
        return await research.reply(text)
    if digital_workspace.PREFIX.match(text.strip()):
        return await digital_workspace.reply(text)
    if personal_insights.intent(text):
        return await asyncio.to_thread(answer,text,scope,source,quoted)
    if task_planner.matches(text):
        from app.access_control import get_configured_telegram_owner_id
        try:
            owner = get_configured_telegram_owner_id()
            if source=="telegram" and (not owner or owner!=scope[1]):
                return "Private owner chat required."
            if skill_actions.matches(text):
                try:
                    return await asyncio.to_thread(autonomous_tasks.queue.stage,text,owner)
                except ValueError:
                    return skill_actions.GUIDE
            spec,priority,mode = await task_planner.plan_async(text)
            jobs = autonomous_tasks.queue
            key = await asyncio.to_thread(jobs.submit,spec,priority,owner)
            current = await asyncio.to_thread(jobs.control,"status",key)
            return f"Friday · {mode}\n{current.splitlines()[0]}\ntask status {key}"
        except TimeoutError:
            return "AI planner busy or timed out. No task started. / AI සැලැස්ම තවම ලැබුණේ නැහැ. වැඩක් පටන් ගත්තේ නැහැ."
        except (ValueError,RecursionError):
            return task_planner.GUIDE
        except (sqlite3.Error,OSError,InvalidToken):
            return UNAVAILABLE
    request = delegation.parse(text)
    if not request or autonomous_tasks.COMMAND.match(text.strip()):
        return await asyncio.to_thread(answer,text,scope,source,quoted)
    if not request.startswith("task "):
        return request
    queue = autonomous_tasks.queue
    result = await asyncio.to_thread(queue.answer, request)
    match = re.match(r"([a-f0-9]{10}) (queued|running)\b",result)
    if not match or not re.match(r"task (high|normal|low) ",request):
        return result
    key = match[1]
    for _ in range(16):
        await asyncio.sleep(.25)
        result = await asyncio.to_thread(queue.answer,"task status "+key)
        if not result.startswith((key+" queued",key+" running")):
            break
    if result.startswith(key+" done"):
        return result.partition("\n")[2] + "\n#" + key
    return result + "\ntask status " + key


async def telegram(message,identity,chat_id,text):
    from app import access_control
    if not command(text):
        return None
    uid=access_control.get_configured_telegram_owner_id()
    if (not uid or uid!=chat_id or not access_control.is_verified_telegram_owner(identity)
            or getattr(message,"forward_origin",None) or getattr(message,"via_bot",None)):
        return "Private owner chat required."
    reply=getattr(message,"reply_to_message",None)
    quoted=None
    if reply and (getattr(reply,"forward_origin",None) or
                  getattr(getattr(reply,"from_user",None),"id",None)!=message.get_bot().id):
        return "Please reply to a Friday memory or use its ID directly."
    if reply and not adaptive.PREFIX.match(text.strip()) and not research.PREFIX.match(text.strip()) and not personal_insights.intent(text) and not digital_workspace.PREFIX.match(text.strip()):
        ids=REF.findall((reply.text or "")[:3500])
        if len(ids)==1:
            quoted="M"+".".join(ids[0])
        elif ids:
            return "Select one memory by its full ID."
    return await chat_answer(text,("telegram",uid),"telegram",quoted)


class Change(BaseModel):
    action:str="list"
    kind:str="note"
    label:str=Field(default="",max_length=90)
    value:str=Field(default="",max_length=600)
    ref:str=Field(default="",max_length=32)
    query:str=Field(default="",max_length=120)


def router(token_check,master_check):
    routes=APIRouter(dependencies=[Depends(token_check)])

    @routes.post("/api/personal-memory")
    async def process(request:Request,payload:Change):
        await asyncio.to_thread(master_check,request.headers.get("x-friday-master-passphrase"))
        try:
            result=await asyncio.to_thread(vault.apply,**payload.model_dump())
        except Conflict:
            raise HTTPException(409,"Memory conflict. Refresh and check the latest value.") from None
        except (InvalidToken,sqlite3.Error,OSError,KeyError,RuntimeError):
            raise HTTPException(503,UNAVAILABLE) from None
        except ValueError:
            raise HTTPException(422,"Invalid or sensitive memory.") from None
        return JSONResponse(result,headers={"Cache-Control":"private, no-store"})
    return routes
