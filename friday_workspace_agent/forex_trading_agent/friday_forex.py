"""Phase 19. Owner-scoped local lookups shared by Friday text and voice."""
from contextlib import closing
from datetime import datetime, timezone, timedelta
from pathlib import Path
import json
import os
import re
import sqlite3
import time
from threading import Lock

if __package__:
    from . import risk_reports, forex_dialogue
    from .connection_health import explanation, reason
    from . import group_chat, owner_plans, conversation, strategy_analytics
    from .time_manager import local_time, utc
else:
    import risk_reports, forex_dialogue
    from connection_health import explanation, reason
    import group_chat, owner_plans, conversation, strategy_analytics
    from time_manager import local_time, utc

ROOT=Path(__file__).resolve().parent/"replay-private"
CONTEXT = """
Friday has an XM demo Forex agent in friday_workspace_agent/forex_trading_agent.
Forex, signals, trades and profit normally refer to this agent, not stocks.
Use forex_report for owner questions. Use its topic field for live status, channel,
signals, account, price, risk, positions, history, diagnostics, skipped, strategy,
today, week or month. Never infer numbers from memory, claim access to other
inboxes or ask for credentials. State missing or stale evidence immediately.
For an explicit owner price request use forex_report topic draft with the exact
request as question. Never confirm or execute through tools. A draft needs
a separate owner Telegram private /fx_confirm ID. No real trades or shell actions.
"""
TOPICS={"today","week","month","positions","risk","status","account","price","channel",
        "signals","history","diagnostics","skipped","strategy","cohort","watches","plans","floating"}
_recent={}
_lock=Lock()


def sinhala(text):
    t=text.casefold()
    if re.search(r"\b(in english|english walin)\b",t):
        return False
    return group_chat.language(t)!=2 or bool(re.search(r"\b(awada|awa|gaththe|gatte|natte|nethte|nadda|mokada|hambunada|kiyda)\b",t)) or bool(re.search(
        r"\b(sinhalen|sinhalin|sinhala|sinhalenma|pahadiliwa|balanna|balnna|wada|kiyanna|wisthara|kiyak|ewagen|anit|oyata|mage|ehema|neda)\b",t))


def unavailable(data,si):
    if data.get("error")=="no running terminal":
        return ("MT5 දැන් වහලා තියෙන්නේ. ඒ නිසා අලුත් ගිණුම් දත්ත බලන්න බැහැ. "
                "XM Demo එකෙන් MT5 විවෘත කරලා minimize කරලා තියන්න පුළුවන්." if si else
                "MT5 is not running. Open the XM demo terminal and leave it minimized.")
    if data.get("connected") is False:
        return ("MT5 monitor එකෙන් අලුත් දත්ත ලැබෙන්නේ නැහැ. Terminal එක වැහිලා කියලා තහවුරු කරන්න බැහැ." if si
                else "The MT5 feed is unavailable. The terminal state is unknown.")
    if (data.get("calibration") or {}).get("block") or data.get("performance_report")=="unverified_clock":
        return ("MT5 සම්බන්ධයි. "+explanation(data)+" ඒ නිසා අලුත් entries නවතා තියෙනවා. "
                "වෙලාව තහවුරු වෙනකම් ගනුදෙනු ගළපන්නත් බැහැ." if si else
                f"MT5 is connected. Timing check failed ({reason(data)}). Entries and reconciliation are paused.")
    return ("අලුත් වාර්තාවක් ලැබිලා නැති නිසා ඒක දැන් තහවුරු කරන්න බැහැ." if si
            else "Fresh verified data unavailable.")


def snapshot(root,name,now,limit):
    data=json.loads((root/name).read_text(encoding="utf8"))
    stamp=utc(datetime.fromisoformat(data["read_utc" if name=="market.live.json" else "generated_utc"]))
    if not -5 <= (utc(now)-stamp).total_seconds() <= limit:
        raise ValueError("stale")
    if name=="demo-latest.json" and data["day_colombo"]!=local_time(now).date().isoformat():
        raise ValueError("old day")
    return data


def channel(root,now,si=False):
    path=root/"channel.sqlite3"
    day=local_time(now).replace(hour=0,minute=0,second=0,microsecond=0)
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=.3)) as db:
        last=db.execute("SELECT max(at) FROM inbox").fetchone()[0]
        counts=dict(db.execute("""SELECT coalesce(kind,'unclassified'),count(distinct mid)
            FROM inbox LEFT JOIN decisions USING(seq)
            WHERE julianday(at) BETWEEN julianday(?) AND julianday(?) GROUP BY kind""",
            (day.isoformat(),now.isoformat())))
    try:
        pid,stamp=(root/"telegram.ready").read_text().split()
        recent=0<=time.monotonic()-float(stamp)<=45 and int(pid)==os.getpid()
    except (OSError,ValueError):
        recent=False
    latest=local_time(datetime.fromisoformat(last)).strftime("%Y-%m-%d %H:%M") if last else "—"
    if si:
        health=("අන්තිමට channel එක පරීක්ෂා කළේ තත්පර 45ක් ඇතුළත." if recent else
                "මේ මොහොතේ channel එකෙන් updates ලැබෙනවද කියලා තහවුරු කරන්න බැහැ.")
        extra=counts.get("unclassified",0)
        return ("මම Forex signals බලන්නේ එක channel එකකින්. ඒ Bronze Group - Forex Killer. "
                f"{health}\nඅද සටහන් වුණු පණිවිඩවල WAITING {counts.get('waiting',0)}ක් සහ "
                f"ACTIVATED {counts.get('activation',0)}ක් තියෙනවා. එකම signal එකට පණිවිඩ දෙකම එන්න පුළුවන්."
                + (f" තව පණිවිඩ {extra}ක් වර්ග කරලා නැහැ." if extra else "")
                + (f"\nඅන්තිම පණිවිඩය ලැබුණේ ලංකාවේ වෙලාවෙන් {latest}ට." if last else ""))
    return (f"Forex • 1 configured signal channel • Bronze Group - Forex Killer\n"
            f"Sync: {'recent' if recent else 'unverified'} • Last saved {latest} LK\n"
            f"Today in archive • WAITING {counts.get('waiting',0)} • ACTIVATED {counts.get('activation',0)}"
            f" • Unclassified {counts.get('unclassified',0)}\n"
            "Post counts only. Other Telegram chats were not checked.")


def period_report(root,now,topic):
    today=local_time(now).date()
    start=today-timedelta(days=today.weekday()) if topic=="week" else today.replace(day=1)
    first=start if topic!="history" else today
    trades=[]
    missing=[]
    for n in range((today-first).days+1):
        day=first+timedelta(days=n)
        path=root/f"demo-{day}.json"
        if day==today:
            data=snapshot(root,"demo-latest.json",now,90)
        elif path.exists():
            data=json.loads(path.read_text(encoding="utf8"))
            if data["day_colombo"]!=day.isoformat():
                raise ValueError
        else:
            missing.append(day.isoformat())
            continue
        trades.extend(data["trades"])
    head=f"XM DEMO • {first} – {today} LK • Closed {len(trades)}"
    if missing:
        head+=f"\nPartial records only • {len(missing)} days without reports"
    if topic=="history":
        return head+"\n"+"\n".join(f"{r['symbol']} {r['side']} • {r['reason']} • USD {r['net_usd']:+.2f}"
                                   for r in trades[-10:])
    return head+f"\nRecorded net USD {sum(r['net_usd'] for r in trades):+.2f}"


def lookup(root,topic,text,now):
    si=sinhala(text)
    if topic=="strategy":
        if si:
            intro=("මම ඔයාගේ XM Demo ගිණුමට trades ගන්නේ Bronze Group එකෙන් එන signals බලලා. "
                   "උදාහරණයක් විදිහට GOLD ගන්න කියලා WAITING පණිවිඩයක් ආවොත් මම ඒක සටහන් කරගෙන ඉන්නවා. "
                   "ACTIVATED කියලා එනකම් ගන්නේ නැහැ.")
            if re.search("ketiyen|කෙටියෙන්",text.casefold()):
                return intro+" මිලත් අවදානමත් පරීක්ෂා කළාට පස්සෙයි trade එක ගන්නේ."
            return (intro+"\n\nඒ වෙලාවේ මිල නියමිත පරාසයේ නම් ආරක්ෂක පරීක්ෂා කරලා trade එක ගන්නවා. "
                    "මිල ලාභය පැත්තට ගිහින් නම් ඒ පස්සේ යන්නේ නැහැ. ආපහු එනකම් ඉන්නවා. "
                    "අලාභය පැත්තට ගිහින් නම් මිල ආපහු හැරෙන බව තහවුරු වෙන්න ඕනේ. "
                    "ඒ අතරේ SL හෝ පළවෙනි ලාභ ඉලක්කය පහු වුණොත් ඒ අවස්ථාව අතහරිනවා."
                    "\n\nමම එකවර trades දෙකකට වඩා ගන්නේ නැහැ. HIGH RISK කියලා දැනුම් දුන්නොත් ඒ signal එක අතහරිනවා. "
                    "දිගටම තුනක් පාඩු වුණොත් ලංකාවේ රෑ 12 වෙනකම් අලුත් trades නවත්වනවා. "
                    "ඔයාම මිලක් දීලා trade එකක් ඉල්ලුවොත්, private chat එකෙන් තහවුරු කළාට පස්සෙයි ඒ මිල ගැන බලන්නේ.")
        return ("Friday • XM DEMO • Forex agent\nBronze Group → WAITING → ACTIVATED → verified quote/history. "
                "Zone entry or hybrid reversal on stop side. HIGH RISK blocked. Two agent positions maximum. "
                "Three losses lock entries until Colombo midnight. 0.01 lot closes at TP1. "
                "Exact multi-TP splits 25/60/15, break-even after TP1. "
                "Reports, channel sync, exposure, positions and /fx_plans available. "
                "Owner instructions require private confirmation. No real-account orders.")
    if topic=="channel":
        return channel(root,now,si)
    if topic in ("week","month","history"):
        return period_report(root,now,topic)
    if topic in ("skipped","cohort"):
        data=snapshot(root,"demo-latest.json",now,90)
        counts=data["activation_cohort"]
        if si:
            opened=counts.get("open",0)+counts.get("closed",0)
            reasons={"skip_capacity":"ඒ වෙලාවේ trades දෙකක් විවෘතව තිබුණා","high_risk":"HIGH RISK ලෙස දැනුම් දී තිබුණා",
                     "sl_hit":"SL වැදිලා තිබුණා","tp1_hit":"පළමු ඉලක්කයට ගිහින් තිබුණා",
                     "cancelled":"අවලංගු කළා","monitoring":"තවම මිල බලමින් ඉන්නවා"}
            details=" ".join(f"{v}ක් {reasons[k]}." for k,v in counts.items() if k in reasons and v)
            return (f"අද සටහන් වුණු සක්‍රිය signals {counts.get('activated',0)}න් {opened}කට trades අරගෙන තියෙනවා. "
                    + (details or ("වෙනත් හේතුවක් වාර්තාවේ සඳහන් වෙලා නැහැ." if topic=="skipped" else "")))
        summary=f"XM demo • Today's activations {counts.get('activated',0)} • Opened {counts.get('open',0)+counts.get('closed',0)}"
        return summary+"\nRecorded states • "+(", ".join(f"{k} {v}" for k,v in counts.items() if k!="activated") or "—")
    if topic in ("status","diagnostics","account","price","watches","floating"):
        data=snapshot(root,"market.live.json",now,45)
        if data["connected"] is not True:
            return unavailable(data,si)
        if data.get("demo") is not True or data.get("hedging") is not True:
            raise ValueError
        if topic=="floating":
            value=data["account_summary"]["profit"]
            if value is None or data["calibration"]["block"]:
                raise ValueError
            return (f"මුළු XM Demo ගිණුමේ දැනට විවෘත trades වල ලාභ අලාභ එකතුව USD {value:+.2f}." if si else
                    f"Floating P/L across your whole XM demo account is USD {value:+.2f}.")
        if si and topic=="status":
            if data.get("execution_enabled") is True:
                return "MT5 එක XM Demo ගිණුමට සම්බන්ධයි. අලුත් trade එකක් ගන්න කලින් ඒ signal එකට අදාළ පරීක්ෂා වෙනම කරනවා."
            if (data.get("calibration") or {}).get("block"):
                return unavailable(data,True)
            block=(data.get("reconciliation") or {}).get("block")
            why={"daily_loss_lock":"දිගටම තුනක් පාඩු වුණු නිසා රෑ 12 වෙනකම් අලුත් trades ගන්නේ නැහැ.",
                 "capacity":"දැනටමත් trades දෙකක් විවෘතයි. ඒ නිසා තව එකක් ගන්නේ නැහැ."}
            return "MT5 සම්බන්ධයි. "+why.get(block,"මේ වෙලාවේ අලුත් trades ගන්න අවසර නැහැ.")
        if si and topic=="watches":
            active=[w for w in data["signal_watches"] if not w["done"]]
            if not active:
                return "දැනට entry එකක් ගන්න බලමින් ඉන්න signal එකක් නැහැ."
            labels={"profit_side":"මිල ආපහු එනකම් බලනවා","stop_side":"මිල හැරෙන බව තහවුරු වෙනකම් බලනවා",
                    "history_review":"පරණ මිල දත්ත තහවුරු කරන්න බැහැ","waiting_quote":"අලුත් මිලක් එනකම් බලනවා"}
            return "දැනට මම බලමින් ඉන්න signals මෙන්න.\n"+"\n".join(
                f"{w['symbol']} {w['side']} — {conversation.REASONS.get(w['status'],(labels.get(w['status'],'හේතුව තහවුරු කරමින් ඉන්නවා.'),))[0]}" for w in active[:15])
        if topic=="account":
            a=data["account_summary"]
            if si:
                return (f"ඔයාගේ XM Demo ගිණුමේ ශේෂය USD {a['balance']:.2f}. "
                        f"විවෘත trades වල ලාභ අලාභත් එක්ක ගිණුමේ වටිනාකම USD {a['equity']:.2f}. "
                        f"දැනට භාවිතයට තියෙන margin එක USD {a['margin_free']:.2f}. Leverage එක 1:{int(a['leverage'])}.")
            return (f"XM demo USD • Balance {a['balance']:.2f} • Equity {a['equity']:.2f}\n"
                    f"Margin {a['margin']:.2f} • Free {a['margin_free']:.2f} • Leverage 1:{int(a['leverage'])}")
        if topic=="price":
            symbols=re.findall(owner_plans.SYMBOL,text,re.I)
            if len(symbols)!=1:
                return "Specify one Forex symbol or GOLD."
            pair=owner_plans.canonical(symbols[0])
            q=next((v for v in data["quotes"].values() if v.get("pair")==pair),None)
            if not q or not q.get("eligible") or data["calibration"]["block"]:
                raise ValueError
            at=utc(datetime.fromisoformat(q["timing"]["normalized_utc"]))
            if not -5 <= (utc(now)-at).total_seconds()<=5:
                raise ValueError
            return f"{pair} • {local_time(at):%H:%M:%S} LK • Bid {q['bid']} • Ask {q['ask']} • Spread {q['spread']}"
        if topic=="diagnostics":
            if data["calibration"]["block"]:
                return unavailable(data,si)
            r=data["reconciliation"]
            return (f"MT5 demo • execution {data['execution_enabled']} • clock block {data['calibration']['block']}"
                    f" • reconciliation {r.get('block')} • losses {r.get('losses','—')} • owner plan error {data.get('owner_plan_error','—')}")
    if topic=="signals":
        return channel(root,now,si)
    if topic in ("today","positions","risk"):
        report=snapshot(root,"demo-latest.json",now,90)
        if report.get("reconciliation_block") not in (None,"capacity","daily_loss_lock") or report.get("pending"):
            return ("MT5 ගනුදෙනු සහ මගේ වාර්තාව තවම ගළපලා ඉවර නැහැ. ඒ නිසා හරියටම කියන්න බැහැ." if si
                    else "XM demo reconciliation incomplete. No current totals verified.")
        if si and topic=="today":
            t=report["total"]
            stamp=local_time(datetime.fromisoformat(report["generated_utc"]))
            net=t["net_usd"]
            result=("අද තවම trade එකක්වත් වහලා නැහැ." if not t["closed"] else
                    f"අද වහපු trades {t['closed']}න් {t['wins']}ක් ලාභයි, {t['losses']}ක් පාඩුයි. "
                    + (f"{t['break_even']}ක් ලාභයක් හෝ පාඩුවක් නැතුව වැහුණා. " if t["break_even"] else "")
                    + (f"ශුද්ධ {'ලාභය' if net>0 else 'පාඩුව'} USD {abs(net):.2f}." if net else "සමස්ත ප්‍රතිඵලය සමබරයි."))
            if "open_positions" in report:
                count=len(report["open_positions"])
                result+=f" දැනට trades {count}ක් විවෘතයි." if count else " දැනට විවෘත trades නැහැ."
            c=report.get("activation_cohort",{})
            if c.get("activated"):
                entries=c.get("open",0)+c.get("closed",0)
                result+=(f" අද සක්‍රිය වුණු signals {c['activated']}න් {entries}කට trades ගත්තා." if entries else
                         f" අද signals {c['activated']}ක් සක්‍රිය වුණත් ඒ එකකටවත් තවම trade එකක් ගත්තේ නැහැ.")
                if c.get("tp1_hit"):
                    result+=f" ඒ අතරින් {c['tp1_hit']}ක් entry එකට කලින් TP1 වෙත ගිහින් තිබුණා."
                if c.get("owner_review"):
                    result+=f" ඔයාට පරීක්ෂා කරන්න signals {c['owner_review']}ක් තියෙනවා."
            return f"XM Demo ගිණුමේ {stamp:%H:%M} වාර්තාව අනුව {result}"
        if si and topic=="positions":
            rows=report["open_positions"]
            if not rows:
                return "දැනට මම විවෘත කරලා තියෙන trade එකක් නැහැ."
            return "\n".join(f"{r['symbol']} {r['side']} trade එක ගත්තේ {r['entry']}ට. "
                f"දැන් ඉතිරි lot ප්‍රමාණය {r['remaining']}. SL එක {r['sl']}, TP එක {r['tp']}." for r in rows)
        if si and topic=="risk":
            return f"විවෘත trades ඔක්කොම SL එකේ වැහුණොත් ඇස්තමේන්තුගත පාඩුව USD {report['exposure_usd']:.2f}. සැබෑ අගය වෙනස් වෙන්න පුළුවන්."
    if topic in group_chat.TOPICS or topic=="watches":
        return group_chat.render(root/"channel.sqlite3","signals" if topic=="watches" else topic,
                                 group_chat.language(text.casefold()),now)
    raise ValueError


def query(root,topic,text,now):
    try:
        return lookup(root,topic,text,now)
    except (KeyError,TypeError,ValueError,OSError,sqlite3.Error,OverflowError,IndexError):
        try:
            market=snapshot(root,"market.live.json",now,45)
            return unavailable(market,sinhala(text))
        except (KeyError,TypeError,ValueError,OSError,OverflowError):
            pass
        return unavailable({},sinhala(text))


def intent(t,previous):
    if re.search(r"clock|වෙලාව|වෙලාවේ",t) and re.search(r"mt5|forex|trading|verification|unverified|block",t):
        return "diagnostics"
    if re.search(r"\b(?:sl|stop\s*loss)\b",t) and re.search(r"\b(?:tp\d*|take\s*profit)\b",t) and re.search(r"\d",t):
        return "draft"
    if re.search(r"floating|unreali[sz]ed|විවෘත.*(?:ලාභ|පාඩු)",t) and not re.search(r"what is|kiyanne|කියන්නේ",t):
        return "floating"
    if re.search(r"(?:open|විවෘත).*(?:trades?|positions?|ට්‍රේඩ්)|(?:trades?|ට්‍රේඩ්).*විවෘත",t) and not re.search(r"risk|exposure|open a trade|what is",t):
        return "positions"
    if previous and re.search(r"ewagen|ewain|ඒවගෙන්|of those|how many were taken",t):
        return "cohort"
    if (previous or "signal" in t) and re.search(r"anit|ai gat|skip|why not|අනිත්|ගත්තේ නැත්තේ",t):
        return "skipped"
    if previous=="strategy" and re.search(r"monwada|monawada|what can|පුළුවන්",t):
        return "strategy"
    if re.search(r"forex.*(?:agent|strategy|rules|karanna|හැකියාව)|(?:what can|mokakda).*forex|trading agent|trade manage karana agent",t) and not re.search(r"status|profit|signal|connected|running",t):
        return "strategy"
    if re.search(r"forex|trading agent",t) and re.search(r"status|connected|running|wada|වැඩ",t):
        return "status"
    if re.search(r"chan+e?l|chanal|chanl|චැන|නාලිකා|bronze group|forex killer",t) and re.search(
            r"signal|forex|bronze|access|සිග්නල්|සංඥා",t):
        return "channel"
    if re.search(r"watch|monitor|pending|දැනට",t) and re.search(r"signal|සංඥා|සිග්නල්",t):
        return "watches"
    if re.search(r"\bsignals?\b|සිග්නල්|සංඥා",t) and not re.search(r"wifi|mobile|phone|network|traffic|signal app",t):
        return "signals"
    if re.search(owner_plans.SYMBOL,t,re.I) and re.search(r"price|bid|ask|spread|mila|මිල",t):
        return "price"
    if re.search(r"diagnostic|reconciliation|mt5.*(?:error|issue|awul)",t):
        return "diagnostics"
    if re.search(r"balance|equity|leverage|margin",t) and re.search(r"forex|xm|mt5|trading|demo|account|mage|my",t):
        return "account"
    if re.search(r"trade history|closed trades list|trade list",t):
        return "history"
    if re.search(r"risk|exposure|අවදානම",t) and re.search(r"forex|trade|open|ada|dan|අද|දැනට",t):
        return "risk"
    if re.search(r"trades?|forex|profit|loss|ලාභ|පාඩු|ලාබ|ට්‍රේඩ්|ගනුදෙනු",t):
        if re.search(r"this week|weekly|me sathi|මේ සති",t):
            return "week"
        if re.search(r"this month|monthly|me mase|මේ මාස",t):
            return "month"
        if re.search(r"\bada\b|today|අද",t) and not re.search(r"open|position|floating|unrealized|risk|status|mt5|balance|equity|stock|cse|crypto",t):
            return "today"
    if re.search(r"forex|mt5|trades?|open position|profit|win rate|xauusd|ලාභ|ලාබ|ට්‍රේඩ්|විවෘත ගනුදෙනු",t):
        return group_chat.classify(t)
    return None


def analytics_request(root,text,now,*,command=False):
    t=text.casefold()
    si=command or sinhala(t)
    usage="/fx_analytics [today | week | month | all] [GOLD | EURJPY | …]"
    if command:
        parts=t.split()[1:]
        period=parts.pop(0) if parts and parts[0] in strategy_analytics.PERIODS else "month"
        if len(parts)>1 or (parts and not re.fullmatch(owner_plans.SYMBOL,parts[0],re.I)):
            return usage
        pair=parts[0] if parts else None
    else:
        periods=[p for p,rx in (
            ("today",r"\b(today|ada)\b|අද"),
            ("week",r"\b(week|weekly|sathiye|sathiya)\b|සතිය"),
            ("month",r"\b(month|monthly|mase)\b|මාස"),
            ("all",r"\ball[ -]?time\b|මුල සිට|මුළු ඉතිහාසය")) if re.search(rx,t)]
        pairs={owner_plans.canonical(s) for s in re.findall(owner_plans.SYMBOL,t,re.I)}
        if len(periods)>1 or len(pairs)>1 or re.search(r"\b(last|yesterday|previous|iye|past)\b|ඊයේ|පසුගිය|\d",t):
            return usage
        period=periods[0] if periods else "month"
        pair=next(iter(pairs),None)
    return strategy_analytics.answer(root,now,period,pair,si)


def route(root,text,session,owner,*,group=False,now=None,read_only=False):
    now=now or datetime.now(timezone.utc)
    t=" ".join(text.casefold().split())
    if t.startswith(("forex cloud","cloud forex","ෆොරෙක්ස් ක්ලවුඩ්")) and not group:
        if not read_only and (not owner or str(owner)!=os.getenv("FRIDAY_TELEGRAM_OWNER_ID")):
            return "Private owner access required."
        if os.getenv("FOREX_CLOUD_MODE")!="database" or not __package__:
            return "Forex cloud reporting is not connected."
        from .cloud_sync import cloud_report
        return cloud_report(t)
    if not t or t.startswith("/") or len(t)>600:
        return None
    if not group and re.search(r"\b(cse|stocks?|crypto|bitcoin|shares?|business)\b",t):
        return None
    key=(owner,session,group)
    with _lock:
        last,stamp,symbol=_recent.get(key,(None,0,None))
    previous=last if 0<=time.monotonic()-stamp<600 else None
    topic=intent(t,previous)
    si=sinhala(t) or bool(re.search(r"\b(awot|awoth|awilla|unada|kiyala|danna|ekk|mokadda|pahadili|ewanna|kochchara|ai|eke|iye|eye)\b",t))
    if re.search(r"\bticket\s*#?\s*\d|#\d+\s+missing position",t):
        return forex_dialogue.ticket_answer(root,forex_dialogue.closure_review.ticket_reference(t),key,now,si)
    has_archive=(root/"demo_signals.sqlite3").is_file()
    if topic!="draft" or (re.search(forex_dialogue.SIGNAL,t) and not re.search(r"\b(?:buy|sell|ganna|place|open|execute)\b",t)):
        requested=forex_dialogue.intent(t,forex_dialogue.recall((str(root),key),time.monotonic()))
        if requested and (has_archive or requested in {"activation_rules","rules","broker","yesterday"}):
            return forex_dialogue.respond(root,text,key,now,si,forced=requested)
        if (has_archive and topic in (None,"signals") and not re.search(owner_plans.SYMBOL,text,re.I)
                and re.search(r"signal|forex|සිග්නල්|සංඥා",t)
                and not re.search(r"\b(?:buy|sell|cancel|close|execute|modify|order)\b",t)):
            question=group_chat.ai.clean(text)
            if question and os.getenv("FOREX_AI_ENABLED","false").lower()=="true":
                try:
                    tool,_=group_chat.ask(root/"channel.sqlite3",question,group_chat.language(t),now,reports=True)
                except Exception:
                    tool="unsupported"
                if tool in forex_dialogue.TOOLS:
                    return forex_dialogue.respond(root,text,key,now,si,forced=tool)
                if tool in group_chat.TOPICS:
                    return query(root,tool,text,now)
            return ("ඔයාට අවශ්‍ය අන්තිම signal එකද, WAITING list එකද, නැත්නම් අද ගණනද?" if si else
                    "Do you mean the latest setup, waiting signals or today's count?")
    risk_topic=risk_reports.intent(t)
    if topic!="draft" and risk_topic and (group or previous or re.search(
            r"forex|trades?|xm|gold|mt5|account|risk|slippage|drawdown|sl |tp |ගිණුමේ",t)):
        return risk_reports.answer(root,risk_topic,now,sinhala(t))
    if topic=="risk" and (root/"risk.live.json").is_file():
        return risk_reports.answer(root,"risk",now,sinhala(t))
    if topic!="draft" and re.search(
            r"(?:forex|trade|trading|strategy|gold|xm|mt5).*(?:analytics|evaluation|performance|expectancy|drawdown|profit factor)"
            r"|(?:direct|zone).*reversal|reversal.*direct|strategy.*(?:kohomada|කොහොමද)|"
            r"උපාය.*(?:ප්‍රතිඵල|ඇගයීම)|ගනුදෙනු විශ්ලේෂණය",t):
        return analytics_request(root,t,now)
    pairs={owner_plans.canonical(s) for s in re.findall(owner_plans.SYMBOL,t,re.I)}
    follow=previous=="specific" and re.search(
        r"\b(ai eka|ayi|ey|why|gatte|gaththe|check again|in english|sinhalen|dn check karanna)\b|ඇයි|ඒක|සිංහලෙන්",t)
    if topic!="draft" and ((len(pairs)==1 and re.search(r"signal|සිග්නල්|සංඥා|why.*trade|ගත්තේ නැත්තේ",t))
                           or (follow and not pairs and topic in (None,"skipped","signals"))):
        pair,ref=(next(iter(pairs)),None) if pairs else symbol
        try:
            reply,ref=conversation.signal_reply(snapshot(root,"market.live.json",now,45),pair,ref,now,sinhala(t))
        except (KeyError,ValueError,TypeError,OSError,OverflowError):
            return unavailable({},sinhala(t))
        with _lock:
            if len(_recent)>=128:
                _recent.clear()
            _recent[key]=("specific",time.monotonic(),(pair,ref)) if ref else (None,0,None)
        return reply
    if group and re.fullmatch(r"(?:my )?(?:balance|equity|margin|leverage)[? .]*",t):
        topic="account"
    if previous=="specific":
        previous=None
    if previous and not topic and re.fullmatch(
            r"(?:friday[ ,]*)?(?:(?:dn|dan|den|ayeth|aye|දැන්|ආයෙත්|දැන් ආයෙත්) )?"
            r"(?:check karanna|check krnna|balanna|balnna|බලන්න|පරීක්ෂා කරන්න|check again|check now|"
            r"try again|සිංහලෙන්(?: කියන්න| පැහැදිලි කරන්න)?|sinhalen(?: kiyanna)?|in english)[ .?!]*",t):
        topic=previous
        if topic=="price" and symbol:
            text+=" "+symbol
    if group and not topic:
        topic=group_chat.classify(t)
    if topic=="draft":
        if read_only:
            return "Dashboard questions are read-only."
        try:
            return owner_plans.draft(root,owner,text,now)
        except (OSError,sqlite3.Error,ValueError,KeyError,ArithmeticError):
            return "Draft unavailable. No order placed."
    if topic in TOPICS:
        with _lock:
            if len(_recent)>=128:
                _recent.clear()
            match=re.search(owner_plans.SYMBOL,text,re.I) if topic=="price" else None
            _recent[key]=(topic,time.monotonic(),match.group() if match else None)
        return query(root,topic,text,now)
    if group:
        return group_chat.answer(root/"channel.sqlite3",text,now)
    return None
