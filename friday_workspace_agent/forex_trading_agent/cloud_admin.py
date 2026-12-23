"""One-time local administration. Run from JarvisAI. Never print secrets."""
from contextlib import closing
from datetime import datetime,timezone
import argparse
import base64
import os
from pathlib import Path
import secrets
from urllib.parse import urlsplit
from dotenv import dotenv_values
from .cloud_sync import Cloud,ROOT,collect,flush,queue
from .cloud_backup import local_key,recover,upload

ENV=ROOT.parents[2]/".env"
SQL=ROOT.parent/"cloud"/"migration.sql"

def migrate(env,client):
    import psycopg
    from psycopg import sql
    url=urlsplit(env["SUPABASE_DB_URL"])
    ref=client.host.split(".")[0]
    if url.scheme not in ("postgres","postgresql") or not url.password or url.query not in ("","sslmode=require","sslmode=verify-full") or url.fragment:
        raise ValueError("Use a plain connection URI without query options")
    if not ((url.hostname=="db."+ref+".supabase.co" and url.username=="postgres") or
            ((url.hostname or "").endswith(".pooler.supabase.com") and url.username=="postgres."+ref)):
        raise ValueError("Wrong project")
    ca=SQL.parent/"remote"/"prod-ca-2021.crt"
    with psycopg.connect(env["SUPABASE_DB_URL"],sslmode="verify-full",sslrootcert=str(ca),connect_timeout=12,autocommit=True) as db:
        print("Database bytes",db.execute("select pg_database_size(current_database())").fetchone()[0])
        if db.execute("select to_regnamespace('friday_fx') is null").fetchone()[0]:
            db.execute(SQL.read_text(encoding="utf8"),prepare=False)
        if db.execute("select count(*) from pg_tables where schemaname='friday_fx' and rowsecurity").fetchone()[0]!=17:
            raise RuntimeError("RLS check")
        for role in ("anon","authenticated"):
            if db.execute("select has_function_privilege(%s::name,'public.friday_fx_push(jsonb)','execute')",(role,)).fetchone()[0]:
                raise RuntimeError("Unsafe grants")
        path=ROOT/"remote.env"
        if not path.exists():
            if db.execute("select rolcanlogin from pg_roles where rolname='friday_fx_viewer'").fetchone()!=(False,):
                raise RuntimeError("Existing reader")
            password=secrets.token_urlsafe(36)
            user=url.username.replace("postgres","friday_fx_viewer",1)
            uri=url._replace(netloc=user+":"+password+"@"+url.netloc.rsplit("@",1)[1]).geturl()
            bot=int(env["FRIDAY_TELEGRAM_BOT_TOKEN"].split(":")[0])
            owner=int(env["FRIDAY_TELEGRAM_OWNER_ID"])
            seed=base64.b32encode(os.urandom(20)).decode()
            with path.open("x",encoding="utf8") as out:
                out.write(f"FX_READER_URL={uri}\nFX_BOT={bot}\nFX_OWNER={owner}\nFX_TOTP={seed}\n")
            db.execute(sql.SQL("ALTER ROLE friday_fx_viewer LOGIN PASSWORD {}").format(sql.Literal(password)))
        print("RLS and grants checked")

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("action",choices=["migrate","sync","backup","recover","export-key","qr"])
    parser.add_argument("--day",type=int)
    parser.add_argument("--output",type=Path)
    args=parser.parse_args()
    env=dotenv_values(ENV)
    client=Cloud(env)
    if args.action=="migrate":
        return migrate(env,client)
    if args.action=="qr":
        import qrcode
        seed=dotenv_values(ROOT/"remote.env")["FX_TOTP"]
        qrcode.make("otpauth://totp/Friday:Forex?issuer=Friday&secret="+seed).show()
        return
    if args.action=="export-key":
        from getpass import getpass
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        import hashlib
        password=getpass("Recovery passphrase (16+ characters): ")
        if len(password)<16 or password!=getpass("Repeat: "):
            raise ValueError("Passphrases")
        salt=os.urandom(16)
        nonce=os.urandom(12)
        key=hashlib.pbkdf2_hmac("sha256",password.encode(),salt,600000)
        with args.output.open("xb") as out:
            out.write(salt+nonce+AESGCM(key).encrypt(nonce,local_key(ROOT,client.scope),client.scope.encode()))
        return
    if args.action=="recover":
        if os.getenv("FX_KEY_FILE"):
            from getpass import getpass
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
            import hashlib
            blob=Path(os.environ["FX_KEY_FILE"]).read_bytes()
            wrap=hashlib.pbkdf2_hmac("sha256",getpass("Recovery passphrase: ").encode(),blob[:16],600000)
            key=AESGCM(wrap).decrypt(blob[16:28],blob[28:],client.scope.encode())
        else:
            key=local_key(ROOT,client.scope)
        return recover(client,key,args.day,args.output)
    now=datetime.now(timezone.utc)
    with closing(queue(ROOT,client.scope)) as db:
        collect(db,ROOT,now,True,True)
        if args.action=="sync":
            flush(db,client,10000)
            print("Pending",db.execute("SELECT count(*) FROM mirror WHERE pending=1").fetchone()[0])
        else:
            print(upload(client,ROOT,db,now))

if __name__=="__main__":
    try:
        main()
    except Exception as exc:
        print("Operation stopped",type(exc).__name__,getattr(exc,"sqlstate",None))
        raise SystemExit(1) from None
