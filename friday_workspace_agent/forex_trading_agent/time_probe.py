"""Read-only multi-symbol timing evidence. No symbol selection or price calculations."""
import json
from pathlib import Path
import time
from datetime import datetime, timezone

if __package__:
    from .mt5_adapter import Adapter, Blocked
else:
    from mt5_adapter import Adapter, Blocked


class TimingProbe(Adapter):
    def snapshot(self):
        rows = []
        start = time.monotonic()
        for _ in range(4):
            if rows:
                time.sleep(3)
            for symbol in ("GOLD", "EURUSD", "USDJPY", "EURJPY"):
                info = self.read(self.api.symbol_info, symbol)
                tick = self.api.symbol_info_tick(symbol) if info.visible else None
                now = datetime.now(timezone.utc)
                row = dict(symbol=symbol, visible=info.visible, terminal_sec=info.time,
                           read_utc=now.isoformat(), elapsed=round(time.monotonic()-start, 3))
                if tick:
                    quote = self.clock.observe(symbol, tick.time, tick.time_msc, now)
                    row.update(quote.audit())
                    row.update(sec=tick.time, msc=tick.time_msc,
                               raw_delta=round(tick.time_msc/1000-now.timestamp(), 3))
                else:
                    row["diagnostics"] = ["unavailable_tick"]
                rows.append(row)
        a, t = self.health()
        return dict(connected=t.connected, algo=t.trade_allowed, samples=rows)


if __name__ == "__main__":
    try:
        import MetaTrader5 as mt5
        cfg = json.loads(Path(__file__).with_name("mt5.local.json").read_text(encoding="utf-8-sig"))
        print(json.dumps(TimingProbe(mt5, cfg).probe()))
    except Blocked as exc:
        raise SystemExit(str(exc)) from None
    except Exception as exc:
        raise SystemExit(type(exc).__name__) from None
