"""Authenticated reporting snapshots. Never restores an execution ledger."""
from contextlib import closing
import hashlib
import json
import os
import zlib
from . import cloud_data as src
from .cloud_sync import queue

def seal(key,scope,records):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce=os.urandom(12)
    body=zlib.compress(src.compact({"version":1,"records":records}).encode(),6)
    return nonce+AESGCM(key).encrypt(nonce,body,scope.encode())

def unseal(key,scope,blob):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    payload=AESGCM(key).decrypt(blob[:12],blob[12:],scope.encode())
    data=json.loads(zlib.decompress(payload))
    if data["version"]!=1 or not isinstance(data["records"],list):
        raise ValueError("Invalid archive")
    return data["records"]

def local_key(root,scope):
    from .telegram_sync import protect
    path=root/("fx-"+scope+".dpapi")
    if not path.exists():
        wrapped=protect(os.urandom(32))
        with path.open("xb") as stream:
            stream.write(wrapped)
    return protect(path.read_bytes(),True)

def location(client):
    name="friday-fx-"+client.scope
    buckets=client.call("/storage/v1/bucket",method="GET")
    if not any(r["id"]==name for r in buckets):
        client.call("/storage/v1/bucket",{"id":name,"name":name,"public":False})
    b=client.call("/storage/v1/bucket/"+name,method="GET")
    if b["public"] is not False:
        raise ValueError("Private bucket required")
    return "/storage/v1/object/"+name+"/"

def upload(client,root,db,now):
    records=[json.loads(r[0]) for r in db.execute("SELECT record FROM mirror ORDER BY kind,id")]
    if not records:
        raise ValueError("Empty archive")
    key=local_key(root,client.scope)
    blob=seal(key,client.scope,records)
    path=location(client)+"day-"+str(now.weekday())+"-"+hashlib.sha256(key).hexdigest()[:12]+".bin"
    client.call(path,blob,extra={"Content-Type":"application/octet-stream","x-upsert":"true","Cache-Control":"no-store"})
    copy=client.call(path,method="GET")
    if unseal(key,client.scope,copy)!=records:
        raise ValueError("Cloud recovery verification failed")
    with db:
        db.execute("INSERT OR REPLACE INTO cursor VALUES('backup',?)",(int(now.timestamp()),))
    return dict(records=len(records),bytes=len(blob),verified=True)

def recover(client,key,day,output):
    if day not in range(7) or output.suffix!=".json":
        raise ValueError("Choose a weekday index and a new JSON file")
    path=location(client)+"day-"+str(day)+"-"+hashlib.sha256(key).hexdigest()[:12]+".bin"
    rows=unseal(key,client.scope,client.call(path,method="GET"))
    with output.open("x",encoding="utf8") as out:
        json.dump(rows,out,ensure_ascii=False)
