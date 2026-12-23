"""Run from JarvisAI after npm run build -- --outDir .qa23. No external traffic."""
from pathlib import Path
from urllib.parse import urlsplit
from fastapi import FastAPI, Request, HTTPException
from fastapi.testclient import TestClient
from fastapi.staticfiles import StaticFiles
from playwright.sync_api import sync_playwright
from datetime import datetime,timezone,timedelta
import secrets, tempfile, sqlite3, json, sys, faulthandler
faulthandler.dump_traceback_later(38,exit=True)

sys.path.insert(0,str(Path.cwd()))
from friday_workspace_agent.forex_trading_agent import dashboard_api as api

key=secrets.token_hex(16)
def guard(value):
    if value!=key:
        raise HTTPException(403)

def token(request:Request):
    guard(request.headers.get("authorization","").removeprefix("Bearer "))

def client(root):
    app=FastAPI()
    app.include_router(api.router(token,guard,root))
    app.mount("/",StaticFiles(directory="Front End/.qa23",html=True))
    return TestClient(app)


with tempfile.TemporaryDirectory() as tmp:
    root=Path(tmp)/"private"
    root.mkdir()
    (root.parent/"mt5.local.json").write_text(json.dumps(dict(server="XMGlobal-MT5 10",login_sha256="a"*64)))
    db=sqlite3.connect(root/"channel.sqlite3")
    db.execute("CREATE TABLE inbox(seq INTEGER)")
    db.close()
    def market(age,block=None):
        stamp=datetime.now(timezone.utc)-timedelta(seconds=age)
        m=dict(read_utc=stamp.isoformat(),connected=True,demo=True,hedging=True,
               calibration=dict(candidate_seconds=10800,block=block,utc_correction_seconds=0),
               quotes=dict(GOLD=dict(spec=dict(volume_min=.01,volume_max=50,volume_step=.001,trade_mode=4))))
        (root/"market.live.json").write_text(json.dumps(m))
    qa=client(root)
    headers={"authorization":"Bearer "+key,"x-friday-master-passphrase":key}
    url="/api/forex/lot/save"
    payload=dict(lot="0.10",version=0)
    def save():
        return qa.post(url,json=payload,headers=headers).status_code
    assert qa.post(url,json=payload).status_code==403
    assert qa.post(url,json=payload,headers={"authorization":"Bearer "+key}).status_code==403
    market(60)
    assert save()==503
    market(0,"clock")
    assert save()==409
    market(0)
    assert save()==400
    payload["confirmation"]="SET 0.10"
    assert save()==200 and save()==409
    assert api.lot_settings.current(root,"a"*64)==(1,"0.10")
    print("Temporary lot API checks passed")

live=client(api.ROOT)
seen={}
def handler(route):
    req=route.request
    u=urlsplit(req.url)
    path=u.path
    if path.startswith("/api/forex/"):
        if req.method!="GET" and path not in ("/api/forex/lot/preview","/api/forex/ask"):
            return route.abort()
        resp=live.request(req.method,path+"?"+u.query,headers=req.headers,content=req.post_data)
        seen[path]=resp.status_code
    elif path=="/" or path.startswith("/assets/"):
        import mimetypes
        base=Path("Front End/.qa23").resolve()
        file=(base/(path.strip("/") or "index.html")).resolve()
        if not file.is_relative_to(base) or not file.is_file():
            return route.abort()
        return route.fulfill(body=file.read_bytes(),content_type=mimetypes.guess_type(file)[0] or "application/octet-stream")
    else:
        return route.fulfill(json=dict(verified=True,ok=True,status="ok",configured=True))
    route.fulfill(status=resp.status_code,body=resp.content,content_type=resp.headers.get("content-type","text/plain"))

with sync_playwright() as pw:
    browser=pw.chromium.launch(channel="chrome",headless=True)
    page=browser.new_page(viewport=dict(width=1500,height=940),service_workers="block")
    page.set_default_timeout(6000)
    errors=[]
    page.on("pageerror",lambda e:errors.append(str(e)[:100]))
    page.route("**/*",handler)
    page.add_init_script("window.WebSocket=class extends EventTarget {close(){} send(){} }")
    def click(name):
        page.get_by_text(name,exact=True).first.click()
    try:
        page.goto("http://127.0.0.1:8000/",wait_until="domcontentloaded")
        print("UI loaded")
        click("Forex Trading")
        click("Master login")
        page.get_by_placeholder("Enter your FRIDAY_API_TOKEN").fill(key)
        page.get_by_placeholder("Enter passphrase to verify Master clearance").fill(key)
        click("CONNECT SECURELY")
        page.locator(".fx nav").wait_for()
        page.wait_for_timeout(1600)
        print("Overview",page.locator(".fx").inner_text()[:390])
        assert page.screenshot().startswith(b"\x89PNG")
        click("Ask Friday")
        page.get_by_label("Ask about Forex").fill("Ada trades kohomada")
        click("Ask")
        page.locator(".fx-chat strong").wait_for()
        assert seen["/api/forex/ask"]==200
        for question,expected in [("Activate mssg ekk ekka signal ekk awot mokada karanne","Hybrid Reversal"),
                                  ("Latest signal","Entry"),("SL eka?","SL")]:
            page.get_by_label("Ask about Forex").fill(question)
            click("Ask")
            page.locator(".fx-chat").get_by_text(question,exact=True).wait_for()
            assert expected in page.locator(".fx-chat strong + p").first.inner_text()
        page.locator(".fx-chat button").first.click()
        for name in page.locator(".fx nav button").all_text_contents():
            page.locator(".fx nav").get_by_text(name,exact=True).click()
            page.wait_for_timeout(450)
            assert page.locator(".fx-card").count(), name
        page.get_by_label("New lot size").fill("0.10")
        preview=page.get_by_text("Preview lot split")
        if preview.is_enabled():
            preview.click()
            page.wait_for_timeout(300)
            if page.get_by_label("Confirm volume").count():
                assert page.get_by_text("Save new default").is_disabled()
                click("Cancel")
        page.set_viewport_size(dict(width=390,height=844))
        page.wait_for_timeout(400)
        assert page.locator(".fx").evaluate("e=>e.clientWidth>0 && e.clientWidth===e.scrollWidth")
        print("Mobile width passed")
        assert not errors
        assert all(seen.get("/api/forex/"+k)==200 for k in ("status","history","signals","candles"))
    finally:
        print(seen,errors[:2])
        browser.close()
        faulthandler.cancel_dump_traceback_later()
