"""Versioned demo signal volumes. Owner plans and the environment stay independent."""
from contextlib import closing
from datetime import datetime,timezone
from decimal import Decimal
import os
import re
import sqlite3
if __package__:
    from .preview import plan
else:
    from preview import plan

FILE="dashboard-lots.sqlite3"


def default():
    return os.getenv("FOREX_DEMO_LOT","0.01")


def parse(raw):
    if not isinstance(raw,str) or not re.fullmatch(r"(?:0|[1-9][0-9]{0,5})(?:\.[0-9]{1,8})?",raw):
        raise ValueError("Enter a positive decimal lot size.")
    value=Decimal(raw)
    if value<Decimal(".01"):
        raise ValueError("Minimum strategy volume is 0.01.")
    return value


def preview(raw,quotes):
    value=parse(raw)
    result={}
    for name,q in quotes.items():
        try:
            spec=q["spec"]
            if spec["trade_mode"]!=4 or value>Decimal(str(spec["volume_max"])):
                raise ValueError
            legs=plan(value,Decimal(str(spec["volume_min"])),Decimal(str(spec["volume_step"])),3)
            result[name]=[format(v,"f") for _,v in legs]
        except (KeyError,TypeError,ValueError,ArithmeticError):
            result[name]=None
    if not any(result.values()):
        raise ValueError("No visible contract supports this volume and exact TP split.")
    return result


def current(root,account):
    path=root/FILE
    if path.exists():
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=.3)) as db:
            row=db.execute("SELECT id,lot FROM changes WHERE account=? ORDER BY id DESC LIMIT 1",(account,)).fetchone()
            if row:
                return row
    return 0,default()


def save(root,account,raw,version,quotes,at):
    preview(raw,quotes)
    with closing(sqlite3.connect(root/FILE,timeout=1)) as db,db:
        db.execute("""CREATE TABLE IF NOT EXISTS changes(id INTEGER PRIMARY KEY,account TEXT,
                       lot TEXT,after_seq INTEGER,effective REAL,previous TEXT)""")
        db.execute("BEGIN IMMEDIATE")
        row=db.execute("SELECT id,lot FROM changes WHERE account=? ORDER BY id DESC LIMIT 1",(account,)).fetchone()
        rev,old=row or (0,default())
        if version!=rev:
            raise ValueError("Settings changed. Refresh before saving.")
        with closing(sqlite3.connect((root/"channel.sqlite3").resolve().as_uri()+"?mode=ro",uri=True,timeout=.3)) as src:
            seq=src.execute("SELECT coalesce(max(seq),0) FROM inbox").fetchone()[0]
        return db.execute("INSERT INTO changes(account,lot,after_seq,effective,previous) VALUES(?,?,?,?,?)",
                          (account,raw,seq,at.timestamp(),old)).lastrowid


def for_setup(stream,root,account):
    path=stream.folder/FILE
    if not path.exists():
        return default()
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=.2)) as db:
        first=db.execute("SELECT previous FROM changes WHERE account=? ORDER BY id LIMIT 1",(account,)).fetchone()
        if not first:
            return default()
        seq=stream.sim.db.execute("SELECT source_row FROM replay_log WHERE seq=?",(root,)).fetchone()
        if not seq:
            raise ValueError("Cannot verify original setup")
        with closing(sqlite3.connect(stream.source.resolve().as_uri()+"?mode=ro",uri=True,timeout=.2)) as src:
            original=src.execute("SELECT at FROM inbox WHERE seq=?",seq).fetchone()
        if not original:
            raise ValueError("Missing original setup")
        at=datetime.fromisoformat(original[0])
        if at.utcoffset() is None:
            raise ValueError("Missing UTC offset")
        row=db.execute("""SELECT lot FROM changes WHERE account=? AND after_seq<? AND effective<?
                        ORDER BY id DESC LIMIT 1""",(account,seq[0],at.timestamp())).fetchone()
        return (row or first)[0]
