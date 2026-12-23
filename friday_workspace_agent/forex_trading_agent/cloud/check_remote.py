"""Run with the Friday venv, never contacts Telegram or Supabase."""
import base64,json,sys,time,os
from pathlib import Path
from urllib.parse import urlencode,urlsplit
from unittest.mock import patch
from fastapi.testclient import TestClient
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.exceptions import InvalidTag,InvalidSignature
from playwright.sync_api import sync_playwright

sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from forex_trading_agent.cloud_backup import seal,unseal
from remote import server as svc

def rejected(fn,error):
    try:
        fn()
    except error:
        return
    raise AssertionError("Expected rejection")

key=os.urandom(32)
blob=seal(key,"test",[dict(signal=123)])
assert unseal(key,"test",blob)==[dict(signal=123)]
rejected(lambda:unseal(key,"test",blob[:-1]+bytes([1^blob[-1]])),InvalidTag)
rejected(lambda:unseal(key,"other",blob),InvalidTag)
signer=Ed25519PrivateKey.generate()
public=signer.public_key().public_bytes_raw()
now=int(time.time())
msg=dict(auth_date=str(now),user=json.dumps({"id":555}))
payload="123:WebAppData\n"+"\n".join(k+"="+v for k,v in sorted(msg.items()))
init=urlencode(dict(msg,signature=base64.urlsafe_b64encode(signer.sign(payload.encode())).decode()))
assert svc.verify(init,123,555,now,public)
rejected(lambda:svc.verify(init,123,556,now,public),PermissionError)
rejected(lambda:svc.verify(init,123,555,now+301,public),ValueError)
rejected(lambda:svc.verify(init,124,555,now,public),InvalidSignature)
client=TestClient(svc.app)
assert client.get("/reports/signals").status_code==401
assert client.post("/reports/signals").status_code==405
seed=base64.b32encode(os.urandom(20)).decode()
body={"init":init,"code":svc.otp(seed,now//30)}
original=svc.verify
def mockread(section,page):
    return [{"stamp":"2026-01-01T00:00:00Z","body":{"feed":False,"day":"fixture"}}]
def route(r):
    req=r.request
    u=urlsplit(req.url)
    if u.hostname!="localhost":
        return r.abort()
    resp=client.request(req.method,u.path+"?"+u.query,headers=req.headers,content=req.post_data)
    r.fulfill(status=resp.status_code,body=resp.content,content_type=resp.headers.get("content-type","text/plain"))

with patch.dict(os.environ,FX_BOT="123",FX_OWNER="555",FX_TOTP=seed),patch.object(svc,"verify",lambda *a:original(*a,public)),patch.object(svc,"read",mockread):
    assert client.post("/session",json=dict(body,code="bad")).status_code==403
    with sync_playwright() as pw:
        browser=pw.chromium.launch(channel="chrome",headless=True)
        page=browser.new_page(viewport={"width":390,"height":844})
        page.set_default_timeout(5500)
        page.route("**/*",route)
        page.add_init_script("window.Telegram={WebApp:{ready(){},initData:"+json.dumps(init)+"}}")
        page.goto("http://localhost/")
        page.locator("input").fill(body["code"])
        page.locator("form button").click()
        page.locator("#rows article").first.wait_for()
        assert client.post("/session",json=body).status_code==403
        assert page.locator("#notice").inner_text().startswith("Offline")
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        page.locator("#lock").click()
        assert not page.locator("section").is_visible()
        browser.close()
print("Backup integrity, Telegram signature, identity, OTP, replay, restricted routes and Chrome mobile fixture passed")
