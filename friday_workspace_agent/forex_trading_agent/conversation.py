"""Presentation only. Never reconstruct fills from channel announcements."""
from datetime import datetime

if __package__:
    from .time_manager import local_time, utc
else:
    from time_manager import local_time, utc


REASONS = {
    "waiting_sync": ("Telegram පණිවිඩ යාවත්කාලීන වෙනකම් ඉන්නවා.", "I'm waiting for channel sync."),
    "waiting_spread": ("Spread එක දැනට සීමාවට වැඩියි.", "The spread is above the limit."),
    "waiting_precheck": ("Order එක නැවත පරීක්ෂා කරනකම් ඉන්නවා.", "I'm waiting for the next order check."),
    "waiting_validation": ("Entry පරීක්ෂා තවම සමත් වෙලා නැහැ.", "Entry checks haven't passed yet."),
    "check_failed": ("MT5 order පරීක්ෂාව අසාර්ථක වුණා.", "The MT5 order check failed."),
    "tp1_hit": ("entry එකට කලින් මිල TP1 වෙත ගිහින්. ඒ නිසා trade එක ගත්තේ නැහැ.", "Price reached TP1 before entry, so I didn't enter."),
    "sl_hit": ("entry එකට කලින් මිල SL වෙත ගිහින්. ඒ නිසා trade එක ගත්තේ නැහැ.", "Price reached SL before entry, so I didn't enter."),
    "owner_review": ("ඔයාගේ පරීක්ෂාවට යොමු කරලා තියෙනවා.", "It needs your review."),
    "history_review": ("පරණ මිල දත්ත තහවුරු කරගන්න බැහැ.", "I couldn't verify price history."),
    "expired_history_gap": ("මිල ඉතිහාසයේ හිඩැසකට පසු SL හෝ TP1 සීමාව පසු වුණා. Trade එකක් විවෘත නොකර signal එක අවසන් කළා.", "A stop or TP1 crossing was observed after a history gap. The setup expired without entry."),
    "capacity_review": ("ඒ වෙලාවේ තිබුණු trades ගණන තහවුරු කරන්න බැහැ.", "I couldn't verify how many positions were open."),
    "waiting_quote": ("අලුත් මිලක් ලැබෙනකම් බලනවා.", "I'm waiting for a verified quote."),
    "recovering_ticks": ("ඒ වෙලාවේ ඉඳන් මිල වෙනස් වුණු හැටි පරීක්ෂා කරනවා.", "I'm checking price history since activation."),
    "profit_side": ("මිල ආපහු entry එකට එනකම් බලනවා.", "I'm waiting for price to return to entry."),
    "stop_side": ("මිල ආපහු හැරෙන බව තහවුරු වෙනකම් බලනවා.", "I'm waiting for reversal confirmation."),
    "skip_capacity": ("ඒ වෙලාවේ trades දෙකක් විවෘතව තිබුණා.", "Two agent positions were already open."),
    "high_risk": ("HIGH RISK නිසා trade එක ගත්තේ නැහැ.", "It was flagged HIGH RISK."),
    "cancelled": ("Signal එක අවලංගු කළා.", "The signal was cancelled."),
    "owner_cancelled": ("ඔයා signal එක අවලංගු කළා.", "You cancelled the signal."),
    "demo_open": ("Demo trade එක ගත්තා.", "The demo trade opened."),
    "pending_reconciliation": ("Order එකේ ප්‍රතිඵලය තහවුරු කරමින් ඉන්නවා.", "I'm checking the order result."),
    "submission_review": ("Order එකේ ප්‍රතිඵලය තහවුරු කරන්න බැහැ.", "The order outcome needs review."),
}


def signal_reply(data, pair, reference, now, si):
    if not all(data.get(k) is True for k in ("connected","demo","hedging")):
        raise ValueError
    rows = []
    for w in data["signal_watches"]:
        if w["symbol"] != pair or (reference and w["signal"] != reference):
            continue
        stamp = utc(datetime.fromisoformat(w["activation_utc"]))
        if stamp <= utc(now) and (reference or local_time(stamp).date()==local_time(now).date()):
            rows.append((stamp,w))
    label = "GOLD" if pair=="XAUUSD" else pair
    if not rows:
        return ((f"{label} ගැන ඒ සක්‍රිය signal එක දැනට තිබෙන වාර්තාවෙන් තහවුරු කරන්න බැහැ." if si else
                 f"I can't verify that {label} activation from the current watch list."),None)
    stamp,w = max(rows,key=lambda r:r[0])
    when = local_time(stamp).strftime("%H:%M:%S")
    reason = REASONS.get(w["status"],("හේතුව තවම තහවුරු කරන්න බැහැ.","The reason isn't verified yet."))[not si]
    intro = (f"ලංකාවේ වෙලාවෙන් {when}ට {label} {w['side']} signal එක සක්‍රිය වුණා." if si else
             f"The {label} {w['side']} signal was activated at {when} Sri Lanka time.")
    if reference:
        intro = f"ඒ {label} {w['side']} signal එක ගැන නම්," if si else f"For that {label} {w['side']} signal,"
    return intro+" "+reason,w["signal"]


def daily(data, baseline=None, balance=None):
    if data.get("pending") or data.get("reconciliation_block") not in (None,"capacity","daily_loss_lock"):
        raise ValueError("unverified totals")
    t = data["total"]
    c = data.get("activation_cohort")
    stamp = local_time(datetime.fromisoformat(data["generated_utc"]))
    lines = [f"{stamp:%Y-%m-%d %H:%M} ලංකාවේ වෙලාවට දවසේ සාරාංශය"]
    if c is not None:
        opened = c.get("open",0)+c.get("closed",0)
        lines.append(f"අද සක්‍රිය signals {c.get('activated',0)}න් trades ගත්තේ {opened}කටයි.")
        missed = {"tp1_hit":"TP1 පසු වුණා","sl_hit":"SL පසු වුණා","skip_capacity":"trades දෙකක් තිබුණා",
                  "high_risk":"HIGH RISK","cancelled":"අවලංගු කළා","owner_cancelled":"ඔයා අවලංගු කළා"}
        details = [f"{label} {c[k]}" for k,label in missed.items() if c.get(k)]
        lines.append(f"අවස්ථාව මඟහැරුණු හෝ අවලංගු වූ ගණන {sum(c.get(k,0) for k in missed)}."
                     + (" "+", ".join(details) if details else ""))
        reviews = sum(v for k,v in c.items() if k.endswith("_review"))
        lines.append(f"පරීක්ෂා කරන්න තියෙන signals {reviews}යි. දැනට විවෘත trades {len(data['open_positions'])}යි.")
    lines.append(f"අද වැසුණු trades {t['closed']}යි. ලාභ {t['wins']}, පාඩු {t['losses']}, සමබර {t['break_even']}.")
    if t.get("win_rate_pct") is not None:
        lines.append(f"Win rate {t['win_rate_pct']:.1f}%.")
    if "gross_profit_usd" in t:
        lines.append(f"ගාස්තු හා swap පෙර ලාභය USD {t['gross_profit_usd']:.2f}, පාඩුව USD {abs(t['gross_loss_usd']):.2f}.")
    elif "winning_net_usd" in t:
        lines.append(f"ලාභ ලැබූ trades එකතුව USD {t['winning_net_usd']:+.2f}. පාඩු වූ trades එකතුව USD {t['losing_net_usd']:+.2f}.")
    if "closed_drawdown_usd" in t:
        lines.append(f"වැසුණු trades අනුව උපරිම පහත වැටීම USD {t['closed_drawdown_usd']:.2f}.")
    lines.append(f"ශුද්ධ ප්‍රතිඵලය USD {t['net_usd']:+.2f}.")
    if baseline and baseline["day"]==data["day_colombo"] and baseline["value"]>0 and balance is not None:
        growth = (balance/baseline["value"]-1)*100
        lines.append(f"මුළු ගිණුමේ ශේෂය {baseline['time']} සිට {growth:+.2f}% වෙනස් වුණා.")
    else:
        lines.append("ගිණුමේ ශේෂය වෙනස් වුණු ප්‍රතිශතය තහවුරු කරන්න බැහැ.")
    return "\n".join(lines)
