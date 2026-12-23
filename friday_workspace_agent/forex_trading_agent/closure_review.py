"""Read-only evidence for the observer. Never reconciles or writes orders."""
from decimal import Decimal, InvalidOperation
import re


def close_reason(api, reason):
    for name in ("TP", "SL", "CLIENT", "MOBILE", "WEB"):
        if reason is not None and reason == getattr(api, "DEAL_REASON_"+name, None):
            return name.lower() if name in ("TP", "SL") else "manual"
    return "other"


def confirmed_exit(adapter, ticket, expected, magic):
    try:
        adapter.health()
        api = adapter.api
        deals = api.history_deals_get(position=ticket)
        adapter.health()
        if not deals or len({d.ticket for d in deals}) != len(deals):
            return None
        entries = [d for d in deals if d.entry == api.DEAL_ENTRY_IN]
        exits = [d for d in deals if d.entry == api.DEAL_ENTRY_OUT]
        if len(entries) != 1 or not exits or len(exits)+1 != len(deals):
            return None
        first = entries[0]
        if (first.magic != magic or first.comment != "FRIDAY-"+expected["signal"][:20]
                or first.type != expected["side"] or first.type not in (0,1)
                or Decimal(str(first.volume)) != Decimal(expected["initial"] or ".01")):
            return None
        if any(d.position_id != ticket or d.symbol != expected["symbol"]
               or d.volume <= 0 or d.time_msc < first.time_msc for d in deals):
            return None
        if any(d.type != 1-first.type for d in exits):
            return None
        if sum(Decimal(str(d.volume)) for d in exits) != Decimal(str(first.volume)):
            return None
        return close_reason(api, max(exits,key=lambda d:(d.time_msc,d.ticket)).reason)
    except (AttributeError, KeyError, TypeError, ValueError, OSError, RuntimeError, InvalidOperation):
        return None


def ticket_reference(text):
    ids = set(re.findall(r"(?:#|ticket\s*:?\s*)([0-9]{1,18})\b", text, re.I))
    return next(iter(ids)) if len(ids)==1 else None


def quote_note(s, si):
    w = s["watch"]
    prices = w.get("prices")
    if not prices or len(prices)!=2 or s["status"] not in ("tp1_hit","sl_hit"):
        return ""
    buy = s["side"]=="BUY"
    lo,hi = s["levels"][:2]
    exit_side = "Bid" if buy else "Ask"
    entry_side = "Ask" if buy else "Bid"
    note = f"\nXM Bid {prices[0]} · Ask {prices[1]} · Entry {entry_side} {lo:g}–{hi:g} · SL/TP {exit_side}."
    first = w.get("first_quote")
    if first:
        price = Decimal(first[1 if buy else 0])
        stamp = w.get("first_quote_msc")
        if stamp and w.get("start") and "offset" in w:
            delta=(stamp-w["offset"]-w["start"])/1000
            note+=f" XM sample Δt {delta:+.3f}s."
        gap = max(lo-price,price-hi,Decimal(0))
        note += (f"\nමුල් XM මිල {price} · කලාපයට දුර {gap}." if si else
                 f"\nFirst XM sample {price} · distance to zone {gap}.")
    return note + (" Channel එකේ සැබෑ tick මිල තහවුරු නැහැ." if si else
                   " Provider tick price not verified.")
