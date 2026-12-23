"""Local diagnostics only. No order or clock adjustment API."""
from contextlib import closing
from datetime import datetime, timezone
import json
import sqlite3


def reason(data):
    if data.get("connected") is False:
        return "mt5_unavailable"
    c=data.get("calibration") or {}
    block=c.get("block")
    probe=c.get("probe") or {}
    if block=="clock_unverified" and probe.get("age_s",0)>180:
        return "reference_expired"
    if block in ("clock_unsynchronized","clock_unverified") and probe.get("detail") not in (None,"verified"):
        return probe["detail"]
    return block or (data.get("reconciliation") or {}).get("block")


LABELS={
    "reference_incomplete":"UTC servers දෙකකින් ප්‍රමාණවත් පිළිතුරු ලැබුණේ නැහැ.",
    "probe_expired":"UTC පරීක්ෂාවට ගත වූ කාලය වැඩියි.",
    "reference_expired":"UTC පරීක්ෂාවේ වලංගු කාලය ඉවරයි.",
    "clock_limit_exceeded":"PC වෙලාවේ වෙනස තත්පර 5 ඉක්මවා ගියා.",
    "reference_disagreement":"UTC මිනුම් අතර වෙනස තත්පර 0.25 ඉක්මවා ගියා.",
    "insufficient_consensus":"එකම කාල වෙනස තහවුරු කරන්න symbols තුනක අලුත් මිල දත්ත තවම ලැබිලා නැහැ.",
    "offset_changed":"Broker වෙලාවේ වෙනසක් හඳුනාගත්තා.",
    "clock_jump":"PC වෙලාව හදිසියේ වෙනස් වෙලා.",
    "clock_catching_up":"තහවුරු කළ වෙලාව කලින් සටහනට වඩා පසුපසින් තියෙනවා.",
    "alignment_pending":"UTC වෙලාව සමඟ මිල දත්ත නැවත ගළපනවා.",
    "weekend":"සති අන්තයේ අලුත් entries සීමා කරලා තියෙනවා.",
}


def explanation(data):
    return LABELS.get(reason(data),"වෙලාව සහ මිල දත්ත තවම තහවුරු කරන්න බැහැ.")


class Journal:
    def __init__(self,path):
        self.path=path
        self.previous=None

    def record(self,data,previous_watches=()):
        cal=data.get("calibration") or {}
        probe=cal.get("probe") or {}
        watches=[(w["signal"],w["status"]) for w in data.get("signal_watches",previous_watches)]
        key=(reason(data),data.get("execution_enabled"),watches)
        if self.previous==key:
            return
        try:
            with closing(sqlite3.connect(self.path,timeout=.05)) as db,db:
                db.execute("""CREATE TABLE IF NOT EXISTS health_events(
                    observed_utc TEXT,reason TEXT,enabled INTEGER,offset_s INTEGER,
                    probe TEXT,watches TEXT,error TEXT)""")
                db.execute("INSERT INTO health_events VALUES(?,?,?,?,?,?,?)",
                    (datetime.now(timezone.utc).isoformat(),key[0],key[1],cal.get("candidate_seconds"),
                     json.dumps(probe),json.dumps(watches),data.get("error")))
                db.execute("DELETE FROM health_events WHERE rowid <= (SELECT max(rowid)-5000 FROM health_events)")
            self.previous=key
        except sqlite3.Error:
            data["health_log_unavailable"]=True
