"""On-demand, read-only evaluation. No imports from the broker or order worker."""
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import re
import sqlite3

if __package__:
    from .performance import stats
    from .time_manager import local_time, utc
    from .risk import canonical
else:
    from performance import stats
    from time_manager import local_time, utc
    from risk import canonical

PERIODS = ("today", "week", "month", "all")
SAFE = (None, "capacity", "daily_loss_lock")


def ratio(a, b):
    return round(a / b, 2) if b else None


def metrics(rows):
    result = stats(rows)
    n = result["closed"]
    gain, loss = result["winning_net_usd"], -result["losing_net_usd"]
    streak = longest = 0
    for row in rows:
        if row["net_usd"] < 0:
            streak += 1
        elif row["net_usd"] > 0:
            streak = 0
        longest = max(streak, longest)
    result.update(expectancy_usd=ratio(result["net_usd"], n), profit_factor=ratio(gain, loss),
                  average_win_usd=ratio(gain, result["wins"]), average_loss_usd=ratio(loss, result["losses"]),
                  longest_loss_run=longest if n else None)
    return result


def evaluate(trades, watches, now, period="month", pair=None):
    today = local_time(now).date()
    start = {"today": today, "week": today-timedelta(days=today.weekday()),
             "month": today.replace(day=1), "all": None}[period]
    pair = canonical(pair) if pair else None

    def include(stamp, symbol):
        if stamp > utc(now)+timedelta(seconds=5):
            raise ValueError("future record")
        date = local_time(stamp).date()
        return (start is None or start <= date) and date <= today and (not pair or canonical(symbol)==pair)

    rows = sorted((r for r in trades if include(r["at"],r["symbol"])),key=lambda r:(r["at"],r["ticket"]))
    strategy = [r for r in rows if r["method"] in ("direct","reversal")]
    groups = {}
    for key, source in (("method",rows),("symbol",strategy),("side",strategy),("exit",strategy)):
        buckets = defaultdict(list)
        for r in source:
            buckets[r[key]].append(r)
        groups["by_"+key] = {k:metrics(v) for k,v in sorted(buckets.items())}
    outcomes = Counter(w["status"] for w in watches if include(w["at"],w["symbol"]))
    count = sum(outcomes.values())
    entered = outcomes["open"]+outcomes["closed"]
    return dict(period=period, start=str(start) if start else None, end=str(today), pair=pair,
                activated=count, entered=entered, entry_pct=ratio(100*entered,count),
                outcomes=dict(outcomes), strategy=metrics(strategy), **groups)


def timestamp(raw):
    return utc(datetime.fromisoformat(raw))


def load(root, now, period="month", pair=None):
    cfg = json.loads((root.parent/"mt5.local.json").read_text(encoding="utf-8-sig"))
    identity = cfg["login_sha256"]
    if cfg["server"]!="XMGlobal-MT5 10" or not re.fullmatch("[0-9a-f]{64}",identity):
        raise ValueError("profile")
    report = json.loads((root/"demo-latest.json").read_text(encoding="utf8"))
    market = json.loads((root/"market.live.json").read_text(encoding="utf8"))
    for raw,limit in ((market["read_utc"],45),(report["checked_utc"],90),(report["generated_utc"],90)):
        if not -5 <= (utc(now)-timestamp(raw)).total_seconds() <= limit:
            raise ValueError("stale")
    if (not all(market[k] is True for k in ("connected","demo","hedging"))
            or market["calibration"]["block"] or market["reconciliation"]["block"] not in SAFE
            or report["pending"] or report["reconciliation_block"] not in SAFE
            or report["scope"]!="XM demo agent" or report["currency"]!="USD"
            or report["day_colombo"]!=local_time(now).date().isoformat()):
        raise ValueError("unverified")
    def reader(name):
        uri = (root/name).resolve().as_uri()+"?mode=ro"
        return closing(sqlite3.connect(uri,uri=True,timeout=.3))

    trades, watches, states = [], [], {}
    with reader("demo_orders.sqlite3") as db:
        rows = db.execute("""SELECT o.signal,o.state,o.ticket,o.symbol,o.closed,o.net,m.method,
                p.side,l.exit_reason,l.remaining FROM orders o LEFT JOIN entry_methods m USING(signal)
                LEFT JOIN protections p USING(signal) LEFT JOIN lifecycle l USING(signal,ticket)
                WHERE o.account=?""",(identity,))
        for key,state,ticket,symbol,closed,net,method,side,reason,remaining in rows:
            if state not in ("open","closed","skipped"):
                raise ValueError("unsettled")
            states[key] = state
            if state=="closed":
                if not ticket or remaining!=0 or net is None:
                    raise ValueError("incomplete")
                trades.append(dict(at=timestamp(closed),ticket=ticket,symbol=canonical(symbol),
                    method={"zone":"direct","reversal":"reversal","owner":"owner"}.get(method,"unknown"),
                    side={0:"BUY",1:"SELL"}.get(side,"unknown"),exit=reason or "unknown",net_usd=net))
    total = stats(trades)
    if (any(total[k]!=report["all_time"]["total"][k] for k in ("closed","wins","losses","net_usd"))
            or sum(s=="open" for s in states.values())!=len(report["open_positions"])):
        raise ValueError("report changing")
    with reader("demo_signals.sqlite3") as db:
        for key,raw,status,sig in db.execute("""SELECT signal,data,status,signature
                FROM watches JOIN setups USING(root)"""):
            item = json.loads(raw)
            if item["account"]!=identity:
                continue
            watches.append(dict(at=timestamp(item["activation_utc"]),symbol=json.loads(sig)[0],
                                status=states.get(key,status)))
    result = evaluate(trades,watches,now,period,pair)
    result["as_of_utc"] = report["checked_utc"]
    return result


def render(data, si=True):
    def tr(a,b):
        return a if si else b

    def fmt(v):
        return "—" if v is None else f"{v:.2f}"

    start = data["start"] or tr("මුල සිට","First record")
    lines = [f"XM Demo • {data['pair'] or 'Forex'} • {start} – {data['end']} LK"]
    n, taken = data["activated"],data["entered"]
    lines.append(tr(f"සක්‍රිය signals {n}න් trades ගත්තේ {taken}කටයි.",
                    f"Entered {taken} of {n} signals activated in this period.") if n else
                 tr("මේ කාලයේ සක්‍රිය signals සටහන් වෙලා නැහැ.","No activations recorded for this period."))
    if n:
        lines[-1]+=f" ({data['entry_pct']:g}%)"
    labels = {"owner_review":"ඔයාගේ පරීක්ෂාවට","tp1_hit":"entry පෙර TP1","sl_hit":"entry පෙර SL",
              "skip_capacity":"trades දෙකක් තිබුණා","high_risk":"HIGH RISK","waiting_quote":"මිල බලාපොරොත්තුවෙන්"}
    details = [f"{labels.get(k,k) if si else k} {v}" for k,v in sorted(data["outcomes"].items())
               if k not in ("open","closed")]
    if details:
        lines.append(" • ".join(details))
    t = data["strategy"]
    if not t["closed"]:
        lines.append(tr("මේ කාලයේ වැසුණු direct හෝ reversal trades නැහැ. ඒ නිසා strategy එකේ ප්‍රතිඵල තවම මනින්න බැහැ.",
                        "No direct or reversal trades closed in this period. Strategy results are unavailable."))
    else:
        lines.extend([tr("මේ කාලයේ වැසුණු strategy trades","Strategy trades closed in this period"),
            f"{t['closed']} • W {t['wins']} / L {t['losses']} / BE {t['break_even']} • Win {t['win_rate_pct']:g}%",
            f"Net USD {t['net_usd']:+.2f} • "+tr("trade එකකට සාමාන්‍යය","mean per trade")+f" USD {t['expectancy_usd']:+.2f}",
            f"Profit factor {fmt(t['profit_factor'])} • Max closed drawdown USD {t['closed_drawdown_usd']:.2f}",
            f"Avg win / loss USD {fmt(t['average_win_usd'])} / {fmt(t['average_loss_usd'])} • "+tr("දිගටම පාඩු","Longest loss run")+f" {t['longest_loss_run']}"])
        for key in ("method","symbol","side","exit"):
            for name,r in data["by_"+key].items():
                if key=="method" and name not in ("direct","reversal"):
                    continue
                line=f"{name} · {r['closed']} trades · USD {r['net_usd']:+.2f} · Win {r['win_rate_pct']:g}%"
                if key=="method":
                    line+=f" · Avg USD {r['expectancy_usd']:+.2f} · DD USD {r['closed_drawdown_usd']:.2f}"
                lines.append(line)
        if {"direct","reversal"} <= data["by_method"].keys():
            diff=data["by_method"]["reversal"]["expectancy_usd"]-data["by_method"]["direct"]["expectancy_usd"]
            lines.append(tr("Trade එකක සාමාන්‍ය ශුද්ධ වෙනස","Difference in mean net per trade")+
                         f" (reversal − direct) USD {diff:+.2f}")
        else:
            lines.append(tr("ක්‍රම දෙකම සසඳන්න තවම දත්ත නැහැ.","Both methods need closed trades for comparison."))
        lines.append(tr("මේවා වාර්තා වූ ප්‍රතිඵල විතරයි. අනාගත ලාභය හෝ වඩා හොඳ entry ක්‍රමය තහවුරු වෙන්නේ නැහැ.",
                        "These observed results do not establish which entry method will perform better."))
    for name in ("owner","unknown"):
        r = data["by_method"].get(name)
        if r:
            lines.append(tr("වෙනම ගණන් කළා","Excluded from strategy")+f" • {name} {r['closed']} • USD {r['net_usd']:+.2f}")
    text="\n".join(lines)
    if len(text)>3800:
        return text[:3700].rsplit("\n",1)[0]+"\n"+tr("ඉතිරිය බලන්න symbol එකක් තෝරන්න.","Filter by symbol for remaining results.")
    return text


def answer(root,now,period,pair=None,si=True):
    try:
        return render(load(root,now,period,pair),si)
    except (OSError,ValueError,KeyError,TypeError,OverflowError,IndexError,sqlite3.Error,ArithmeticError):
        return ("දැනට ගනුදෙනු සහ වාර්තාව තහවුරු කරගන්න බැහැ. ටිකකින් නැවත බලමු." if si else
                "Verified demo analytics unavailable. Please check again shortly.")
