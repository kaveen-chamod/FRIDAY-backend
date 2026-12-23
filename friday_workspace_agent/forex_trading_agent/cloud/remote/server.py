"""Standalone remote report reader. No Friday core, MT5 or service key."""
import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import time
from threading import Lock
from urllib.parse import parse_qsl,urlsplit
import psycopg
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from fastapi import FastAPI,Request,HTTPException
from fastapi.responses import FileResponse

PUBLIC=bytes.fromhex("e7bf03a2fa4602af4580703d88dda5bb59f32ed8b02a56c187fe7d34caed242d")
BASE=Path(__file__).parent
app=FastAPI(docs_url=None,redoc_url=None,openapi_url=None)
sessions={}
used={}
attempts=[]
guard=Lock()
SECTIONS=["accounts","messages","message_revisions","signals","positions","trades","trade_events","market_candles","equity_history","risk_history","daily_reports","system_health","owner_reviews","settings","sync_state"]

def verify(init,bot,owner,now,key=PUBLIC):
    fields=parse_qsl(init,keep_blank_values=True,strict_parsing=True,max_num_fields=32)
    d=dict(fields)
    if len(d)!=len(fields) or not 0<=now-int(d["auth_date"])<=300:
        raise ValueError
    signature=base64.urlsafe_b64decode(d.pop("signature")+"===")
    d.pop("hash",None)
    msg=str(int(bot))+":WebAppData\n"+"\n".join(k+"="+v for k,v in sorted(d.items()))
    Ed25519PublicKey.from_public_bytes(key).verify(signature,msg.encode())
    if int(json.loads(d["user"])["id"])!=int(owner):
        raise PermissionError
    return hashlib.sha256(signature).hexdigest()

def otp(seed,step):
    raw=hmac.digest(base64.b32decode(seed),step.to_bytes(8,"big"),"sha1")
    pos=raw[-1]&15
    return f"{(int.from_bytes(raw[pos:pos+4],'big')&0x7fffffff)%1000000:06d}"

@app.middleware("http")
async def protect(request,call_next):
    res=await call_next(request)
    res.headers["Cache-Control"]="no-store"
    res.headers["X-Content-Type-Options"]="nosniff"
    res.headers["Referrer-Policy"]="no-referrer"
    res.headers["Content-Security-Policy"]="default-src 'self'; script-src 'self' https://telegram.org; base-uri 'none'; object-src 'none'; frame-ancestors https://web.telegram.org"
    return res

@app.get("/")
def home():
    return FileResponse(BASE/"index.html")

@app.get("/client.js")
def script():
    return FileResponse(BASE/"client.js",media_type="application/javascript")

@app.get("/style.css")
def style():
    return FileResponse(BASE/"style.css",media_type="text/css")

@app.post("/session")
def login(body:dict):
    now=int(time.time())
    try:
        if len(body["init"])>8192:
            raise ValueError
        identity=verify(body["init"],os.environ["FX_BOT"],os.environ["FX_OWNER"],now)
        with guard:
            for collection in (sessions,used):
                for k in list(collection):
                    if collection[k]<=now:
                        del collection[k]
            attempts[:]=[t for t in attempts if now-t<60]
            if identity in used or len(attempts)>=5:
                raise ValueError
            attempts.append(now)
            code=str(body["code"])
            step=next(i for i in range(now//30-1,now//30+2) if hmac.compare_digest(code,otp(os.environ["FX_TOTP"],i)))
            if step in used:
                raise ValueError
            used[identity]=now+360
            used[step]=now+120
            token=secrets.token_urlsafe(32)
            sessions[token]=now+900
            return {"token":token}
    except Exception:
        raise HTTPException(403,"Access denied") from None

def read(section,page):
    uri=os.environ["FX_READER_URL"]
    if urlsplit(uri).username.split(".")[0]!="friday_fx_viewer":
        raise ValueError
    with psycopg.connect(uri,sslmode="verify-full",sslrootcert=str(BASE/"prod-ca-2021.crt"),connect_timeout=5) as db:
        db.execute("set transaction read only")
        db.execute("set local statement_timeout='5s'")
        rows=db.execute("""select body,stamp,synced from friday_fx.records where kind=%s
             order by stamp desc,id desc limit 100 offset %s""",(section,page*100)).fetchall()
        return [dict(body=b,stamp=t,synced=s) for b,t,s in rows]

@app.get("/reports/{section}")
def reports(section:str,request:Request,page:int=0):
    token=request.headers.get("authorization","")
    if not token.startswith("Bearer ") or sessions.get(token[7:],0)<=time.time():
        raise HTTPException(401)
    if section not in SECTIONS or not 0<=page<=10000:
        raise HTTPException(400)
    try:
        return read(section,page)
    except Exception:
        raise HTTPException(503,"Cloud reports unavailable") from None
