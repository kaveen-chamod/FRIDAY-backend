"""Only the explicit, version-checked lot update can write settings."""
from datetime import datetime,timedelta,timezone
from pathlib import Path
import sqlite3
from fastapi import APIRouter,Depends,HTTPException,Request,Response
from pydantic import BaseModel,StrictStr,StrictInt
from . import dashboard_data as data, friday_forex as fx, lot_settings, strategy_analytics

ROOT=Path(__file__).resolve().parent/"replay-private"


class Lot(BaseModel):
    lot:StrictStr
    version:StrictInt
    confirmation:StrictStr=""


class Question(BaseModel):
    question:StrictStr
    session:StrictStr=""


def router(token_check,master_check,root=ROOT):
    def owner(request:Request,response:Response):
        response.headers["Cache-Control"]="private, no-store"
        master_check(request.headers.get("x-friday-master-passphrase"))

    api=APIRouter(prefix="/api/forex",dependencies=[Depends(token_check),Depends(owner)])

    def call(fn,*args):
        try:
            return fn(*args)
        except (ValueError,TypeError,KeyError,IndexError,OSError,ArithmeticError,sqlite3.Error):
            raise HTTPException(503,"Verified Forex data unavailable.") from None

    def now():
        return datetime.now(timezone.utc)

    @api.get("/status")
    def status():
        return call(data.status,root,now())

    @api.get("/signals")
    def signals():
        return call(data.signals,root,now())

    @api.get("/history")
    def history():
        return call(data.history,root)

    @api.get("/analytics")
    def analytics(period:str="month"):
        return call(strategy_analytics.load,root,now(),period)

    @api.get("/candles")
    def candles(symbol:str="GOLD",frame:str="M15"):
        if frame not in data.FRAMES:
            raise HTTPException(400,"Unknown interval.")
        return call(data.candles,root,symbol,frame,now())

    @api.post("/ask")
    def ask(payload:Question):
        text=payload.question.strip()[:400]
        topic=fx.intent(text.casefold(),None)
        if text.startswith("/"):
            return {"answer":"Dashboard questions are read-only."}
        result=call(
            lambda:fx.route(root,text,"dashboard-"+payload.session[:64],0,now=now(),read_only=True))
        return {"answer":result or "Ask about signals, profit, risk, open trades or MT5 status."}

    @api.post("/lot/{action}")
    def change(action:str,payload:Lot):
        if action not in ("preview","save"):
            raise HTTPException(404)
        account=call(data.profile,root)
        m=call(data.current,root,now())
        if m["calibration"]["block"] or m["calibration"]["candidate_seconds"] not in (0,7200,10800):
            raise HTTPException(409,"Wait for verified market time.")
        if payload.version!=call(lot_settings.current,root,account)[0]:
            raise HTTPException(409,"Settings changed. Refresh the dashboard.")
        try:
            splits=lot_settings.preview(payload.lot,m["quotes"])
            version=payload.version
            if action=="save":
                if payload.confirmation!="SET "+payload.lot:
                    raise HTTPException(400,"Exact confirmation required.")
                at=now()+timedelta(seconds=m["calibration"]["utc_correction_seconds"])
                version=lot_settings.save(root,account,payload.lot,payload.version,m["quotes"],at)
            return dict(version=version,lot=payload.lot,splits=splits)
        except ValueError as exc:
            raise HTTPException(422,str(exc)) from None
        except (OSError,sqlite3.Error):
            raise HTTPException(503,"Lot settings unavailable.") from None

    return api
