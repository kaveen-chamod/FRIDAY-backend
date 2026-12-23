"""Read-only, source-grounded conversation tools. No broker or execution imports."""
from contextlib import closing
from datetime import datetime, timedelta
from decimal import Decimal as D, DecimalException
from threading import Lock
from types import SimpleNamespace
import json
import os
import re
import sqlite3
import time

if __package__:
    from . import conversation, group_chat, lot_settings, preview
    from .time_manager import local_time, utc
else:
    import conversation, group_chat, lot_settings, preview
    from time_manager import local_time, utc

_context={}
_lock=Lock()
TTL=600
SIGNAL=r"\bsignals?\b|සිග්නල්|සංඥා"
ACT=r"activat|ඇක්ටිවේට්|සක්‍රිය"
QUESTION=r"what|how|why|which|mok|mon|kohom|ai |pahadili|awot|awoth|unot|වුණොත්|ආවොත්|මොක|කොහොම|ඇයි|කරන්නේ"
TOOLS=group_chat.REPORT_TOOLS

def remember(key,mid,clock):
    with _lock:
        if len(_context)>=128:
            _context.pop(next(iter(_context)))
        _context[key]=(mid,clock)

def recall(key,clock):
    with _lock:
        mid,stamp=_context.get(key,(None,0))
    return mid if 0<=clock-stamp<TTL else None

def intent(t,ref=None):
    if re.search(r"wifi|mobile signal|phone signal|network signal|signal app|cse|crypto",t):
        return
    sig=bool(re.search(SIGNAL,t))
    act=bool(re.search(ACT,t))
    if re.fullmatch(r"#\d+[.?! ]*",t):
        return "levels"
    if re.search(r"\b(?:which|what) broker|broker (?:eka|name)|බ්‍රෝකර්",t):
        return "broker"
    if re.search(r"\bbroker\b|බ්‍රෝකර්",t) and re.search(QUESTION+r"|our|mage|ape",t):
        return "broker"
    if act and re.search(r"awot|awoth|unot|when|if |mokada kar|what do|what happens|pahadili|ආවොත්|වුණොත්|කරන්නේ|පැහැදිලි",t):
        return "activation_rules"
    if re.search(r"strict entry|hybrid reversal",t):
        return "activation_rules"
    if re.search(r"multi.?tp|trading rules|loss lock|trading නීති",t):
        return "rules"
    if re.search(r"\b(eye|iye|yesterday)\b|ඊයේ",t) and re.search(r"trade|profit|loss|ලාභ|පාඩු|ට්‍රේඩ්",t):
        return "yesterday"
    if re.search(r"chan+e?l|chanal|chanl|චැන|නාලිකා",t) and not re.search("latest|anthima|අන්තිම",t):
        return
    if not (sig or ref or re.search(r"#\d+|waiting|වෙයිටින්",t)):
        return
    if re.search(r"kiyak|keeyak|how many|count|කීයක්|ගණන",t) and sig:
        return "count"
    if re.search(r"timeline|time line|සිදුවීම්|history of|welawe|kawadda|කීයට",t):
        return "timeline"
    if re.search(r"loss|profit|පාඩු|ලාභ|risk|what if",t) and re.search(r"hit|unoth?|වුණොත්|potential|estimate|kochchara|how much|කොච්චර",t):
        return "estimate"
    if re.search(r"why|gatt|gatht|gathth|\bai |ඇයි|ගත්ත|reason|skip|hit (?:da|un)|hit වුණ|did .*hit",t) or t.strip(" ?.") in ("ai","ඇයි"):
        return "decision"
    if re.search(r"currency|pair|symbol|instrument|මුදල්|කරන්සි",t):
        return "instrument"
    if re.search(r"\bsl\b|stop loss|ස්ටොප්",t) and re.search(r"\btp",t):
        return "levels"
    if re.search(r"\bsl\b|stop loss",t):
        return "stop"
    if re.search(r"\btp\s*\d*|take profit|targets?",t):
        return "target"
    if re.search(r"\bentry\b|එන්ට්‍රි",t):
        return "entry"
    if act and re.search(r"unada|una da|has .*activat|is .*activat|වුණාද|වෙලාද",t):
        return "activation_status"
    if re.search(r"waiting|වෙයිටින්",t):
        return "waiting"
    if act and sig:
        return "activated"
    if sig and re.search(r"\ball\b|okkoma|සියලු|ලැයිස්තුව|list",t):
        return "signal_list"
    if sig and re.search(r"awilla|awada|hamb|latest|last|anthima|antima|show|send|danna|ewan|ආව|එවන්න|පෙන්ව|අන්තිම|අලුත්|signal eka|signal එක|details|විස්තර|#\d+",t):
        return "latest"
    if ref and re.fullmatch(r"(?:eka |ඒක )?(?:details|wisthara|විස්තර|ඒක|ewanna|show it|in english|sinhalen)[?. ]*",t):
        return "levels"

def reader(root,name):
    db=sqlite3.connect((root/(name+".sqlite3")).resolve().as_uri()+"?mode=ro",uri=True,timeout=.4)
    db.row_factory=sqlite3.Row
    return closing(db)

if __package__:
    from . import closure_review
else:
    import closure_review

def number(x):
    d=D(str(x))
    if not d.is_finite() or d<=0:
        raise ValueError
    return d

def fmt(x):
    return format(x.normalize(),"f")

def when(stamp):
    return local_time(datetime.fromisoformat(stamp)).strftime("%Y-%m-%d %H:%M:%S")

def load(root):
    # Message IDs belong to the archive, not the simulator's internal sequence.
    with reader(root,"demo_signals") as con:
        rows=con.execute("""SELECT s.root,s.signature,s.state,l.source_row,w.data,w.signal,w.done,w.status
            FROM setups s JOIN replay_log l ON l.seq=s.root LEFT JOIN watches w ON w.root=s.root
            ORDER BY s.root DESC""").fetchall()
    out=[]
    with reader(root,"channel") as con:
        for row in rows:
            msg=con.execute("SELECT mid,at FROM inbox WHERE seq=?",(row["source_row"],)).fetchone()
            if not msg:
                continue
            pair,side,*levels=json.loads(row["signature"])
            if not re.fullmatch("[A-Z]{6}|GOLD",pair) or side not in ("BUY","SELL") or len(levels)<4:
                continue
            w=json.loads(row["data"] or "{}")
            out.append(dict(root_id=row["root"],mid=str(msg["mid"]),sent=msg["at"],pair="GOLD" if pair=="XAUUSD" else pair,
                side=side,levels=list(map(number,levels)),watch=w,key=row["signal"],
                activation=w.get("activation_utc"),status=row["status"] or row["state"]))
    return out

def trade(root,s):
    if not s["key"]:
        return None
    with reader(root,"demo_orders") as con:
        return con.execute("""SELECT o.ticket,o.created,o.closed,o.net,o.state,l.entry,l.exit_reason,
             l.exit_price,p.sl,p.tp,m.method FROM orders o
             LEFT JOIN lifecycle l USING(signal,ticket) LEFT JOIN protections p USING(signal)
             LEFT JOIN entry_methods m USING(signal)
             WHERE o.signal=? AND o.account=?""",(s["key"],s["watch"]["account"])).fetchone()

def market(root,now):
    m=json.loads((root/"market.live.json").read_text(encoding="utf8"))
    if (not all(m.get(k) is True for k in ("connected","demo","hedging")) or m["calibration"]["block"]
        or m["reconciliation"]["block"] not in (None,"daily_loss_lock","capacity")
        or not -5<=(utc(now)-utc(datetime.fromisoformat(m["read_utc"]))).total_seconds()<=15):
        raise ValueError
    return m

def estimate(root,s,now,si):
    m=market(root,now)
    q=m["quotes"][s["pair"]]
    corrected=utc(now)+timedelta(seconds=m["calibration"]["utc_correction_seconds"])
    age=(corrected-utc(datetime.fromisoformat(q["timing"]["normalized_utc"]))).total_seconds()
    if m["account_currency"]!="USD" or not q["eligible"] or not -.25<=age<=5:
        raise ValueError
    order=trade(root,s)
    if order and order["state"]=="closed":
        return ("මේ trade එක වැහිලා. අවසාන ප්‍රතිඵලය" if si else "Closed trade, net")+f" USD {order['net']:+.2f}."
    if order:
        pos=verified_position(m,order,s)
        risk=number(pos["risk_usd"])
        tp=number(pos["tp"])
        if number(pos["remaining"])!=D(".01") or number(order["tp"])!=tp:
            return f"SL risk USD {risk:.2f} · Remaining targets require separate verification."
        reward=abs(tp-number(pos["entry"]))*D(".01")/number(q["spec"]["trade_tick_size"])*number(q["spec"]["trade_tick_value_profit"])
        return (f"මේ trade එක SL එකේ වැහුණොත් USD {risk:.2f}ක පාඩුවක්, TP එකේ වැහුණොත් USD {reward:.2f}ක ලාභයක් ඇස්තමේන්තු කරනවා. ගාස්තු සහ slippage නිසා අගයන් වෙනස් වෙන්න පුළුවන්." if si else
                f"Estimated from entry, before fees and slippage. SL loss USD {risk:.2f}, TP profit USD {reward:.2f}.")
    if s["status"] not in ("waiting","profit_side","stop_side","zone"):
        raise ValueError
    lot=s["watch"].get("signal_lot")
    if not lot and "signal_lot" in s["watch"]:
        raise ValueError("Unverified volume")
    if not lot:
        cfg=json.loads((root.parent/"mt5.local.json").read_text(encoding="utf-8-sig"))
        with reader(root,"demo_signals") as db:
            stream=SimpleNamespace(folder=root,source=root/"channel.sqlite3",sim=SimpleNamespace(db=db))
            lot=lot_settings.for_setup(stream,s["root_id"],cfg["login_sha256"])
    spec=q["spec"]
    volume=number(lot)
    low,high,stop,*targets=s["levels"]
    if volume>number(spec["volume_max"]):
        raise ValueError
    legs=preview.plan(volume,number(spec["volume_min"]),number(spec["volume_step"]),len(targets))
    tick=number(spec["trade_tick_size"])
    def bounds(values):
        lo,hi=min(values),max(values)
        return f"{lo:.2f}" if lo==hi else f"{lo:.2f}–{hi:.2f}"
    loss=bounds([abs(entry-stop)/tick*number(spec["trade_tick_value_loss"])*volume for entry in (low,high)])
    gain=bounds([sum(abs(entry-targets[n-1])*v for n,v in legs)/tick*number(spec["trade_tick_value_profit"]) for entry in (low,high)])
    if si:
        return (f"{volume} lot උදාහරණයකට, entry එක අනුව SL දී USD {loss}ක පාඩුවක් හෝ "
                f"සියලු නියමිත targets වැදුණොත් USD {gain}ක ලාභයක් ඇස්තමේන්තු කළා. ගාස්තු සහ slippage ඇතුළත් නැහැ.")
    return f"Hypothetical {volume} lots. SL loss USD {loss}. All planned targets USD {gain}. Excludes fees and slippage."

def verified_position(m,order,s):
    positions=[p for p in m["reconciliation"]["positions"] if p["ticket"]==order["ticket"] and p["symbol"]==s["pair"]]
    if order["state"]!="open" or len(positions)!=1:
        raise ValueError
    return positions[0]

def explain(root,s,now,si):
    w=s["watch"]
    result=trade(root,s)
    if result:
        reason={"zone":("entry zone එක ඇතුළේ මිල ලැබුණා" if si else "price reached the entry zone"),
                "reversal":("reversal එක තහවුරු වුණා" if si else "reversal confirmed")}.get(result["method"])
        if result["state"] not in ("open","closed") or result["entry"] is None:
            return ("Order එකේ අවසාන තත්ත්වය තහවුරු නැහැ." if si else "Order outcome unverified.")
        text=(f"{when(result['created'])} LK වෙලාවට {result['entry']} මිලෙන් trade එක ගත්තා." if si else
              f"Entry at {result['entry']} on {when(result['created'])} LK.")
        if reason:
            text+=" "+reason+"."
        if result["state"]=="closed":
            reason=result['exit_reason'] or 'unknown'
            return text+(f"\n{when(result['closed'])} LK වෙලාවට {result['exit_price']} මිලෙන් වැහුණා ({reason}). ශුද්ධ ප්‍රතිඵලය USD {result['net']:+.2f}." if si else
                         f"\nClosed at {result['exit_price']} on {when(result['closed'])} LK ({reason}) · USD {result['net']:+.2f}.")
        try:
            p=verified_position(market(root,now),result,s)
        except (OSError,ValueError,KeyError,TypeError):
            return text+(" දැන් open ද කියලා තහවුරු කරන්න බැහැ." if si else " Current status unverified.")
        return text+("\nදැනට open." if si else "\nCurrently open.")+f" {p['remaining']} lot · SL {p['sl']} · TP {p['tp']}"
    reason=conversation.REASONS.get(s["status"])
    note=reason[0 if si else 1] if reason else ("හේතුව තහවුරු කරලා නැහැ." if si else "Reason unverified.")
    if w.get("gap_ms"):
        note+=f" Tick gap {w['gap_ms']} ms."
    if w.get("history_error") in ("missing endpoints","lost anchor","ambiguous history","offset change"):
        note+=" "+w["history_error"]+"."
    if s["status"]=="changed_before_send":
        guard=w.get("send_guard")
        if guard in {"permissions","clock_blocked","positions_changed","offset_changed","invalid_quote",
                     "decision_expired","signal_or_sync_changed","snapshot_expired","tick_changed","price_changed"}:
            note+=f" Final check · {guard.replace('_',' ')}."
    if w.get("boundary_observed") in ("tp1_hit","sl_hit"):
        note+=" "+w["boundary_observed"]+"."
    if w.get("checked_utc"):
        note=("අවසන් සටහන " if si else "Last record ")+when(w["checked_utc"])+" LK · "+note
        note+=closure_review.quote_note(s,si)
        if s["status"] not in ("tp1_hit","sl_hit") and not w.get("boundary_observed") and (now-datetime.fromisoformat(w["checked_utc"])).total_seconds()>45:
            note+=(" මේක පරණ සටහනක්. දැන් තත්ත්වය තහවුරු නැහැ." if si else " This record is stale.")
    return note

def knowledge(topic,si):
    if topic=="broker":
        return "අපේ Forex agent එක භාවිත කරන්නේ XM Global Limited Demo ගිණුමක්. Platform එක MetaTrader 5." if si else "Friday uses XM Global Limited, an MT5 demo account."
    if topic=="rules":
        return ("XM Demo එකේ වෙනස් signals දෙකකට එකවර positions දෙකක් දක්වා ගන්න පුළුවන්. HIGH RISK නතර කරනවා. අඛණ්ඩ පාඩු තුනකට පසුව ලංකාවේ මධ්‍යම රාත්‍රිය දක්වා අලුත් entries නවත්වනවා. 0.01 lot නම් TP1 දී සම්පූර්ණයෙන් වහනවා. ගැළපෙන Multi-TP volume එකකට 25% / 60% / 15% බෙදලා TP1 පසු SL එක entry එකට ගෙනෙනවා. අවසාන කොටස TP4 තිබුණොත් ඒකෙදී, නැත්නම් TP3 දී වහනවා." if si else
                "XM Demo allows two independent agent positions. HIGH RISK is blocked. Three consecutive losses lock entries until Colombo midnight. 0.01 lots exit at TP1. Valid multi-TP sizes split exactly 25/60/15 with break-even after TP1 and final exit at TP4 if present, otherwise TP3.")
    return ("WAITING එකට trade එකක් ගන්නේ නැහැ. ACTIVATED ආවම අදාළ setup එක ගළපලා duplicate, risk, වෙලාව සහ XM මිල දත්ත පරීක්ෂා කරනවා. BUY නම් Ask, SELL නම් Bid හරියටම entry zone එකේ තිබුණොත් අනෙක් checks සමත් වූ විට entry ගන්නවා. Profit පැත්තට ගිහින් නම් ආපසු එනතුරු බලනවා. SL පැත්තේ නම් Hybrid Reversal තහවුරු වෙන්න ඕනේ. Connection එක නැති වෙලා තිබුණොත් මිල ඉතිහාසයත් බලනවා. කලින් SL හෝ TP1 වැදිලා නම් ඇතුළු වෙන්නේ නැහැ." if si else
            "WAITING stores the setup. On ACTIVATED I match the original, check duplicates, risk, clock and XM history. Strict entry uses BUY Ask or SELL Bid inside the zone. I wait on the profit side and require Hybrid Reversal confirmation on the stop side. After outages I recheck history. A prior SL or TP1 touch invalidates entry.")

def ticket_answer(root,ticket,key,now,si=True):
    unavailable = ("මේ ticket එකට එකම signal එකක් තහවුරු කරන්න බැහැ. Ticket අංකය බලන්න."
                   if si else "No unique verified signal for this ticket.")
    remember((str(root),key),None,time.monotonic())
    if not ticket:
        return unavailable
    try:
        with reader(root,"demo_orders") as db:
            matches=db.execute("SELECT signal,account FROM orders WHERE ticket=?", (int(ticket),)).fetchall()
        if len(matches)!=1:
            return unavailable
        signal,account=matches[0]
        found=[s for s in load(root) if s["key"]==signal and s["watch"].get("account")==account]
        if len(found)!=1:
            return unavailable
        s=found[0]
        result=trade(root,s)
        if not result or str(result["ticket"])!=str(ticket):
            return unavailable
        details=explain(root,s,now,si)
        remember((str(root),key),s["mid"],time.monotonic())
        return (f"Ticket #{ticket} · {s['pair']} {s['side']}\n"
                f"Setup #{s['mid']} · ACTIVATED #{s['watch']['mid']}\n"+details)
    except (OSError,sqlite3.Error,KeyError,TypeError,ValueError,ArithmeticError,OverflowError):
        return unavailable


def respond(root,text,key,now,si,clock=None,forced=None):
    clock=time.monotonic() if clock is None else clock
    key=(str(root),key)
    previous=recall(key,clock)
    t=" ".join(text.casefold().split())
    topic=forced or intent(t,previous)
    if topic not in TOOLS:
        return None
    if topic in ("broker","rules","activation_rules"):
        return knowledge(topic,si)
    tr=lambda a,b:a if si else b
    unavailable=tr("මේකට තහවුරු කළ දත්ත මට දැන් ලැබෙන්නේ නැහැ.","Verified data unavailable.")
    try:
        today=local_time(now).date()
        if topic=="yesterday":
            day=(today-timedelta(days=1)).isoformat()
            rep=json.loads((root/("demo-"+day+".json")).read_text(encoding="utf8"))
            if (rep["day_colombo"]!=day or rep["scope"]!="XM demo agent" or rep["currency"]!="USD" or rep.get("pending")
                    or rep.get("reconciliation_block") not in (None,"capacity","daily_loss_lock")):
                return unavailable
            v=rep["total"]
            return (f"{day} ලංකාවේ දිනයට තිබෙන XM Demo වාර්තාව අනුව trades {v['closed']}ක් වැහිලා. ලාභ {v['wins']}යි, පාඩු {v['losses']}යි. ශුද්ධ ප්‍රතිඵලය USD {v['net_usd']:+.2f}." if si else
                    f"{day} LK archive · XM Demo · {v['closed']} trades · {v['wins']} wins · {v['losses']} losses · USD {v['net_usd']:+.2f}")
        rows=load(root)
        if topic=="count":
            count=sum(local_time(datetime.fromisoformat(s["sent"])).date()==today for s in rows)
            acts=sum(bool(s["activation"]) and local_time(datetime.fromisoformat(s["activation"])).date()==today for s in rows)
            return tr(f"අද ලංකාවේ වෙලාවෙන් අලුත් setups {count}ක් සහ ACTIVATED වූ setups {acts}ක් සටහන් වෙලා. Edits නැවත ගණන් කළේ නැහැ.",
                      f"Today's local ledger has {count} new setups and {acts} activations. Edits are not counted twice.")
        explicit=re.search(r"#(\d+)",t)
        pair=re.search(r"\b(gold|xau/?usd|(?:usd|eur|gbp|jpy|cad|nzd|aud|chf)[a-z]{3})\b",t)
        if explicit:
            rows=[s for s in rows if explicit[1] in (s["mid"],str(s["watch"].get("mid")))]
        if pair:
            symbol=pair[1].upper().replace("/","")
            rows=[s for s in rows if s["pair"]==("GOLD" if symbol=="XAUUSD" else symbol)]
        waiting=topic=="waiting" or re.search(r"waiting|වෙයිටින්",t)
        if waiting:
            rows=[s for s in rows if s["status"]=="waiting" and not s["activation"]]
        elif topic=="activated":
            rows=sorted((s for s in rows if s["activation"]),key=lambda s:s["activation"],reverse=True)
        if re.search(r"\b(?:ada|today)\b|අද",t):
            rows=[s for s in rows if local_time(datetime.fromisoformat(s["activation"] or s["sent"])).date()==today]
        def title(s):
            return f"#{s['mid']} {s['pair']} {s['side']}"
        latest=bool(re.search(r"latest|last|anthima|antima|අන්තිම|අලුත්|awilla|awada|ආව",t))
        if previous and not (explicit or pair or waiting or latest or topic in ("activated","signal_list")):
            rows=[s for s in rows if s["mid"]==previous]
        if not rows:
            remember(key,None,clock)
            return tr("ගැළපෙන setup එකක් මගේ සටහන්වල නැහැ.","No matching setup in the local ledger.")
        if topic=="signal_list" or (len(rows)>1 and not latest and not explicit and (waiting or topic not in ("latest","activated"))):
            if topic=="signal_list" and len(rows)==1:
                remember(key,rows[0]["mid"],clock)
                return title(rows[0])+" · "+when(rows[0]["sent"])
            remember(key,None,clock)
            prompt=tr("සටහන් වුණු signals අතරින් අලුත්ම ඒවා","Most recent archived signals") if topic=="signal_list" else tr("මෙයින් මොන signal එකද? # අංකය කියන්න.","Which signal? Use its #ID.")
            return prompt+"\n"+"\n".join(title(s)+" · "+when(s["sent"]) for s in rows[:8])
        s=rows[0]
        remember(key,s["mid"],clock)
        head=title(s)+" · "
        low,high,sl,*targets=map(fmt,s["levels"])
        levels=f"Entry {low}–{high} · SL {sl}\n"+" · ".join(f"TP{i} {tp}" for i,tp in enumerate(targets,1))
        if topic=="instrument":
            return head+tr("XAUUSD කියන්නෙත් XM එකේ GOLD මයි." if s["pair"]=="GOLD" else "මේක තමයි currency pair එක.",
                           "XAUUSD maps to GOLD on XM." if s["pair"]=="GOLD" else "That's the currency pair.")
        if topic=="entry":
            side="Ask" if s["side"]=="BUY" else "Bid"
            return head+(f"Entry එක {low}ත් {high}ත් අතර. බලන්නේ {side} මිල." if si else f"Entry {low}–{high} ({side})")
        if topic=="stop":
            return head+tr("Signal එකේ SL එක ","Signal SL ")+sl+"."
        if topic=="target":
            n=re.search(r"\btp\s*(\d+)",t)
            if n:
                index=int(n[1])
                return head+(f"TP{index} {targets[index-1]}" if 1<=index<=len(targets) else tr("ඒ target එක දීලා නැහැ.","No such target."))
            return head+levels.split("\n")[1]
        if topic=="estimate":
            return head+estimate(root,s,now,si)
        first=when(s["sent"])+" LK"
        if s["activation"]:
            status=f"ACTIVATED #{s['watch']['mid']} · {when(s['activation'])} LK"
        elif s["status"]=="waiting":
            status=tr("WAITING. මේකට ACTIVATED පණිවිඩයක් සටහන් වෙලා නැහැ.","WAITING. No linked activation recorded.")
        else:
            status=s["status"]
        if topic in ("timeline","decision"):
            if not s["activation"]:
                return head+first+" · "+status
            return head+first+"\n"+status+"\n"+explain(root,s,now,si)
        if topic=="activation_status":
            return head+status
        if si:
            return f"{first} වෙලාවට {s['pair']} {s['side']} setup එකක් ලැබුණා (#{s['mid']}).\n"+status+"\n"+levels
        return "From the archive, "+head+first+"\n"+status+"\n"+levels
    except (ValueError,TypeError,KeyError,IndexError,OSError,sqlite3.Error,DecimalException,OverflowError):
        return unavailable
