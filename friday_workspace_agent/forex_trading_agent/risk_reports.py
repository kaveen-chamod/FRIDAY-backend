"""Phase 22 owner reports and deduplicated alert projections."""
from datetime import datetime
import json
import re

if __package__:
    from .time_manager import utc, local_time
else:
    from time_manager import utc, local_time

COMMANDS={"/fx_"+k:k for k in ("risk","exposure","drawdown","protection","execution","risk_report")}


def intent(t):
    if re.search(r"drawdown|peak equity|ඩ්‍රෝඩවුන්|උපරිම පහත වැටීම",t):
        return "drawdown"
    if re.search(r"slippage|execution quality|spread cost|fill price|ස්ලිපේජ්",t):
        return "execution"
    if re.search(r"protection|sl.*tp.*(?:hari|හරි|check|ok|verified|safe)|ආරක්ෂාව.*trade",t):
        return "protection"
    if re.search(r"exposure|correlated|combined risk|sl (?:unoth?|hit|වුනොත්|වුණොත්)|එකතු.*අවදාන",t):
        return "exposure"
    if re.search(r"risk report|risk summary|අවදානම් වාර්තාව",t):
        return "risk_report"
    if re.search(r"risk.reward|reward.risk|margin eka athi|margin enough|ගිණුමේ අවදානම",t):
        return "risk"
    return None


def load(root,now):
    report=json.loads((root/"risk.live.json").read_text(encoding="utf8"))
    market=json.loads((root/"market.live.json").read_text(encoding="utf8"))
    if not all(market.get(k) is True for k in ("connected","demo","hedging")):
        raise ValueError("unverified")
    for value in (report["observed"],market["read_utc"]):
        if not -5<=(utc(now)-utc(datetime.fromisoformat(value))).total_seconds()<=15:
            raise ValueError("stale")
    if market["calibration"]["block"] or local_time(datetime.fromisoformat(report["observed"])).date()!=local_time(now).date():
        report["verified_time"]=False
    return report


def fmt(v):
    return "—" if v is None else f"{v:.2f}"


def render(r,topic,si=True):
    def tr(a,b):
        return a if si else b
    full=topic=="risk_report"
    lines=["Friday • XM DEMO • USD"]
    own=[p for p in r["positions"] if p["agent"]]
    if full or topic in ("risk","exposure"):
        lines.append(tr("දැනට භාවිතයට තියෙන margin එක ","Free margin ")+fmt(r["free_margin"]))
        if not own and not r["issues"]:
            lines.append(tr("දැනට මම විවෘත කළ trades නැහැ.","No open agent positions."))
        else:
            lines.append(tr("Agent trades වල entry සිට SL දක්වා ඇස්තමේන්තුගත පාඩුව ",
                            "Agent entry-to-stop loss ")+fmt(r["agent_loss"])+f" ({fmt(r['risk_pct'])}%).")
            if r["balance_after"] is not None:
                lines.append(tr("මේ පාඩුව පමණක් අඩු කළොත් ශේෂය ","Balance less this loss only ")+fmt(r["balance_after"]))
        lines.append(tr("වෙනත් trades වල අවදානම ","Other positions risk ")+fmt(r["external_loss"])+
                     tr(" • මුළු අවදානම "," • Total risk ")+fmt(r["total_loss"]))
        for p in r["positions"][:12]:
            label="Agent" if p["agent"] else "Other"
            lines.append(f"{label} {p['symbol']} {p['side']} #{p['ticket']} • {p['lot']} lot • SL loss {fmt(p['loss'])} • TP gain {fmt(p['reward'])} • R:R "+("1:"+fmt(p["rr"]) if p["rr"] else "—"))
        if r["links"]:
            lines.append(tr("එකම දිශාවට හෝ ප්‍රතිවිරුද්ධව ඇති positions","Shared directions")+
                         " • "+", ".join(r["links"]))
        if r["verified_time"]:
            for p in r["candidates"][:5]:
                lines.append(f"{p['symbol']} {p['side']} @ {p['entry']} • "+tr("ඇස්තමේන්තුව","Estimate")+
                             f" • SL {p['loss']:.2f} ({fmt(p['risk_pct'])}%) • TP {p['reward']:.2f} • R:R 1:{p['rr']} • Margin {p['margin']:.2f} • Free ≈ {p['free_after']:.2f}")
        lines.append(tr("ගාස්තු, swap හා slippage නිසා සැබෑ අගයන් වෙනස් විය හැකියි.",
                        "Estimates exclude costs, swap and slippage."))
    if full or topic=="protection":
        if r["issues"]:
            lines.append(tr("MT5 එකෙන් පරීක්ෂා කරන්න","Check in MT5")+" • "+" / ".join(r["issues"][:6]))
        elif not own:
            lines.append(tr("SL හා TP බලන්න agent trades නැහැ.","No agent positions to verify."))
        for p in own:
            lines.append(f"{p['symbol']} #{p['ticket']} • SL {p['sl']} • TP {p['tp']} • {p['lot']} lot • {p['protection']}")
    if not r["verified_time"]:
        lines.append(tr("වෙලාව තහවුරු නැහැ. කාලය මත රඳා පවතින ගණනය කිරීම් නවතා තියෙනවා.",
                        "Clock unverified. Time-based metrics paused."))
    elif full or topic=="drawdown":
        d=r["drawdown"]
        lines.append(tr("සටහන් කළ equity මිනුම් අනුව","Sampled equity since monitoring began"))
        for key in ("day","week","month","all"):
            x=d[key]
            lines.append(f"{key} • Peak {fmt(x['peak'])} • DD {fmt(x['drop'])} ({fmt(x['drop_pct'])}%) • Max {fmt(x['max_usd'])} ({fmt(x['max_pct'])}%) • Recovery {fmt(x['recovered_pct'])}%")
        lines.append("Floating loss "+fmt(d["floating_loss"]))
    if r["verified_time"] and (full or topic=="execution"):
        e=r["execution"]
        if not e["count"]:
            lines.append(tr("අද මිනුම් සහිත fills තවම නැහැ.","No measured fills today."))
        else:
            lines.append(f"Today • {e['count']} fills • Spread ≈ {e['spread_usd']:.2f} • Slippage (+ cost / − improvement) ≈ {e['slippage_usd']:.2f}")
            for x in e["recent"]:
                lines.append(f"{x['symbol']} #{x['ticket']} • {x['requested']} → {x['fill']} • {x['roundtrip_ms']} ms • Activation → submit {x['activation_to_submit_s']} s")
                if x.get("preview"):
                    p=x["preview"]
                    lines.append(f"Entry estimate • Loss {p['loss']} • Reward {p['reward']} • R:R 1:{p['rr']} • Margin {p['margin']} • Free ≈ {p['free_after']}")
    if "—" in " ".join(lines):
        lines.append(tr("— අගය තහවුරු කළ නොහැක හෝ අදාළ නැහැ.","— unavailable or not applicable."))
    return "\n".join(lines)[:3800]


def answer(root,topic,now,si=True):
    try:
        return render(load(root,now),topic,si)
    except (KeyError,ValueError,OSError,TypeError,OverflowError):
        return ("XM Demo අවදානම දැන් තහවුරු කරන්න බැහැ. අලුත් වාර්තාවක් අවශ්‍යයි." if si else
                "Fresh verified XM demo risk data unavailable.")


def alerts(root,state,emit,now,private):
    if not (root/"risk.live.json").exists():
        return
    try:
        r=load(root,now)
    except (KeyError,ValueError,OSError,TypeError):
        return
    if private:
        current=sorted(r["issues"])
        if current and current==state.get("risk_previous") and current!=state.get("risk_sent") and state.get("risk_stamp")!=r["observed"]:
            emit("urgent/protection/"+r["observed"],"SL, TP හෝ position විස්තර තහවුරු කරන්න බැහැ. MT5 පරීක්ෂා කරන්න. "+" / ".join(current[:5]))
            state["risk_sent"]=current
        if not current:
            state.pop("risk_sent",None)
        state["risk_previous"]=current
        state["risk_stamp"]=r["observed"]
        return
    if not r["verified_time"] or r["issues"]:
        return
    for p in r["candidates"]:
        if p["ref"] not in state.get("risk_signals",[]):
            emit("estimate/"+p["ref"],f"{p['symbol']} {p['side']} • ඇස්තමේන්තුවක් පමණයි • SL risk USD {p['loss']:.2f} • TP USD {p['reward']:.2f} • R:R 1:{p['rr']} • Margin USD {p['margin']:.2f}")
            state["risk_signals"]=(state.get("risk_signals",[])+[p["ref"]])[-100:]
    tickets=sorted(p["ticket"] for p in r["positions"] if p["agent"])
    if tickets!=state.get("risk_tickets") and tickets and not r["issues"]:
        text=render(r,"exposure").split("\n",1)[1]
        emit("portfolio/"+r["observed"],text)
    if not r["issues"]:
        state["risk_tickets"]=tickets
    e=r["execution"]
    for x in reversed(e["recent"]):
        if x["ticket"] not in state.get("measured",[]):
            emit("quality/"+str(x["ticket"]),f"{x['symbol']} #{x['ticket']} • Spread ≈ USD {x['spread_usd']:.2f} • Slippage ≈ USD {x['slippage_usd']:+.2f} • {x['roundtrip_ms']} ms")
            state["measured"]=(state.get("measured",[])+[x["ticket"]])[-50:]
    local=local_time(now)
    day=local.date().isoformat()
    if local.hour==23 and state.get("risk_day")!=day:
        emit("daily-risk/"+day,render(r,"risk_report").split("\n",1)[1])
        state["risk_day"]=day
