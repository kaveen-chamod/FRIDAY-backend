"""Phase 16. Prices in broker units. Tick cursors use raw broker milliseconds."""
from datetime import datetime, timezone
from decimal import Decimal as D


def candle(adapter,symbol,msc):
    api=adapter.api
    bars=adapter.read(api.copy_rates_from_pos,symbol,api.TIMEFRAME_M1,0,16)
    if len(bars)!=16 or int(bars[-1]["time"])!=msc//60000*60:
        raise ValueError("M1 alignment")
    ranges=[]
    previous=None
    for bar in bars:
        t=int(bar["time"])
        o,h,l,c=(D(str(bar[k])) for k in ("open","high","low","close"))
        if not (0<l<=min(o,c)<=max(o,c)<=h and h.is_finite()):
            raise ValueError("M1 prices")
        if previous is not None:
            if t-prior!=60:
                raise ValueError("M1 gap")
            ranges.append(max(h-l,abs(h-previous),abs(l-previous)))
        previous,prior=c,t
    return sum(ranges[:-1])/14,o


class HistoryGap(ValueError):
    def __init__(self,left,right):
        super().__init__("tick gap")
        self.left,self.right=left,right


def _range(adapter,symbol,start,through):
    # The Windows binding can truncate both datetime arguments to seconds.
    # Overfetch the last second, then enforce the exact inclusive ms boundary.
    api=adapter.api
    batch=adapter.read(api.copy_ticks_range,symbol,
                       datetime.fromtimestamp(start//1000,timezone.utc),
                       datetime.fromtimestamp(through//1000+1,timezone.utc),api.COPY_TICKS_ALL)
    return [(int(r["time_msc"]),D(str(r["bid"])),D(str(r["ask"]))) for r in batch
            if start<=r["time_msc"]<=through]


def terminal_after_gap(adapter,snap,state,setup):
    """One-way veto only. Never advance the entry cursor across unknown ticks."""
    q=snap.quote
    offset=int((q.raw-q.normalized).total_seconds()*1000)
    if offset!=state["offset"] or offset not in (0,7200000,10800000):
        raise ValueError("offset change")
    first=max(state["start"]+offset,state.get("msc",0))
    begin=max(first,state.get("veto_next",first))
    through=min(q.milliseconds,begin+300000)
    if through<begin:
        return None
    rows=_range(adapter,snap.symbol,begin,through)
    if (not rows or through-rows[-1][0]>5000
            or (through==q.milliseconds and rows[-1]!=(through,snap.bid,snap.ask))
            or any(not (b.is_finite() and a.is_finite() and 0<b<=a) for _,b,a in rows)
            or any(x[0]>=y[0] for x,y in zip(rows,rows[1:]))):
        return None
    # A witnessed boundary invalidates the setup even if we cannot determine
    # which boundary came first. No fills or profit are inferred from it.
    probe={}
    result=observe(probe,setup,rows)
    if result in ("sl_hit","tp1_hit"):
        state["boundary_observed"]=result
        state["boundary_msc"]=probe["msc"]
        return "expired_history_gap"
    state["veto_next"]=through+1
    return None


def history(adapter,snap,state):
    q=snap.quote
    end=q.milliseconds
    offset=int((q.raw-q.normalized).total_seconds()*1000)
    if offset not in (0,7200000,10800000) or state.setdefault("offset",offset)!=offset:
        raise ValueError("offset change")
    start=state.get("msc",state["start"]+offset)
    current=(end,snap.bid,snap.ask)
    if end<start:
        raise ValueError("history review")
    if end==start:
        if "msc" in state:
            if [str(snap.bid),str(snap.ask)]!=state["prices"]:
                raise ValueError("ambiguous tick")
            return []
        return [current]
    through=min(end,start+300000)
    rows=_range(adapter,snap.symbol,start-5000,through)
    if (not rows or rows[0][0]>start or through-rows[-1][0]>5000
            or (through==end and rows[-1]!=current)):
        raise ValueError("missing endpoints")
    if "msc" in state:
        anchor=(start,*map(D,state["prices"]))
        if anchor not in rows:
            raise ValueError("lost anchor")
        rows=rows[rows.index(anchor):]
    if (any(not (0<b<=a and a.is_finite()) for _,b,a in rows)
            or any(y[0]<=x[0] for x,y in zip(rows,rows[1:]))):
        raise ValueError("ambiguous history")
    for x,y in zip(rows,rows[1:]):
        if y[0]-x[0]>5000:
            raise HistoryGap(x[0],y[0])
    return [r for r in rows if r[0]>start or ("msc" not in state and r[0]==start)]


def observe(state,setup,points):
    _,side,low,high,stop,tp,*_=setup
    sign=1 if side=="BUY" else -1
    for ms,bid,ask in points:
        price,exit_price=(ask,bid) if sign==1 else (bid,ask)
        state.update(msc=ms,prices=[str(bid),str(ask)])
        if "first_quote" not in state and ms>=state.get("start",0)+state.get("offset",0):
            state.update(first_quote=state["prices"],first_quote_msc=ms)
        if sign*(exit_price-D(stop))<=0:
            return "sl_hit"
        if sign*(exit_price-D(tp))>=0:
            return "tp1_hit"
        if D(low)<=price<=D(high):
            state.update(mode="zone",ticks=[])
        elif (price>D(high) if sign==1 else price<D(low)):
            state.update(mode="profit_side",ticks=[])
        else:
            if state.get("mode")!="stop_side" or sign*(price-D(state["extreme"]))<0:
                state.update(mode="stop_side",extreme=str(price),ticks=[])
            ticks=[x for x in state["ticks"] if ms-x[0]<=5000]
            ticks.append([ms,str(price)])
            state["ticks"]=ticks[-4:]
    return state.get("mode","waiting")


def confirmed(state,setup,atr,opening):
    ticks=state["ticks"]
    sign=1 if setup[1]=="BUY" else -1
    bid,ask=map(D,state["prices"])
    threshold=max(atr*D(".20"),2*(ask-bid))
    state["distance"]=str(threshold)
    return (atr>0 and len(ticks)==4 and sign*(bid-opening)>0
            and all(sign*(D(y[1])-D(x[1]))>0 for x,y in zip(ticks,ticks[1:]))
            and sign*(D(ticks[-1][1])-D(state["extreme"]))>=threshold)
