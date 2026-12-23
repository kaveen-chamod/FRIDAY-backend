"""Read-only Windows MT5 diagnostics. No login, symbol selection or execution."""
import hashlib
import json
import math
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
import re
import subprocess
import time

if __package__:
    from .xm_time import XMClock
    from .time_manager import TimeManager
else:
    from xm_time import XMClock
    from time_manager import TimeManager


class Blocked(RuntimeError):
    pass


def fingerprint(login):
    return hashlib.sha256(str(login).encode("ascii")).hexdigest()


def running_demo(config):
    # Fail before initialize (which can otherwise launch a terminal).
    script = ("Get-Process -Name terminal64 -ErrorAction Stop | "
              "Select-Object Path,MainWindowTitle,Id | ConvertTo-Json -Compress")
    proc = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                          stdin=subprocess.DEVNULL, capture_output=True, timeout=10,
                          creationflags=subprocess.CREATE_NO_WINDOW)
    if proc.returncode or not proc.stdout.strip():
        raise Blocked("no running terminal")
    row = json.loads(proc.stdout)
    if not isinstance(row, dict) or row["Path"] != config["terminal"]:
        raise Blocked("ambiguous or unexpected terminal")
    # A maximized chart appends its instrument and period to the account title.
    match = re.fullmatch(r"(\d+) - (.+): Demo Account - Hedge - XM Global Limited"
                         r"(?: - [A-Za-z0-9_.#-]{1,31},(?:M(?:1|2|3|4|5|6|10|12|15|20|30)|H(?:1|2|3|4|6|8|12)|D1|W1|MN1))?",
                         row["MainWindowTitle"].strip())
    if not match or match[2] != config["server"] or fingerprint(match[1]) != config["login_sha256"]:
        raise Blocked("terminal identity mismatch")
    return row["Id"]


def mapping(symbols):
    result = {}
    for s in symbols:
        if s.custom or not s.visible:
            continue
        pair = s.currency_base + s.currency_profit
        if s.name == pair and re.fullmatch("[A-Z]{6}", pair) and pair != "XAUUSD":
            result[pair] = s.name
        if s.name == "GOLD" and s.currency_profit == "USD":
            result.update(dict.fromkeys(("GOLD", "XAUUSD", "XAU/USD"), "GOLD"))
    return result


FIELDS = ("digits point trade_contract_size trade_tick_size trade_tick_value "
          "trade_tick_value_profit trade_tick_value_loss volume_min volume_max volume_step "
          "trade_stops_level spread_float currency_margin currency_profit trade_exemode "
          "filling_mode trade_mode").split()

REFERENCE = dict(digits=2, point=0.01, trade_contract_size=100, trade_tick_size=0.01,
                 trade_tick_value=1, volume_min=0.01, volume_max=50, volume_step=0.001,
                 trade_stops_level=0, spread_float=True, currency_margin="USD",
                 currency_profit="USD", market=True, ioc=True)


def volume_ok(info, lot):
    low, high, step, v = map(lambda x: Decimal(str(x)),
                             (info.volume_min, info.volume_max, info.volume_step, lot))
    return all(x.is_finite() for x in (low, high, step, v)) and (
        0 < low <= v <= high and step > 0 and (v-low) % step == 0)


class Adapter:
    def __init__(self, api, config, preflight=running_demo):
        self.api, self.config, self.preflight = api, config, preflight
        self.clock = XMClock(config["server"])

    def health(self):
        api = self.api
        terminal = api.terminal_info()
        if not terminal or not terminal.connected:
            raise ConnectionError
        a = api.account_info()
        if not a:
            raise ConnectionError
        if (fingerprint(a.login) != self.config["login_sha256"] or a.server != self.config["server"]
                or a.company != "XM Global Limited" or a.trade_mode != api.ACCOUNT_TRADE_MODE_DEMO
                or a.margin_mode != api.ACCOUNT_MARGIN_MODE_RETAIL_HEDGING or a.currency != "USD"):
            raise Blocked("unexpected account, currency or mode")
        return a, terminal

    def read(self, fn, *args):
        self.health()
        value = fn(*args)
        if value is None:
            raise ConnectionError
        return value

    def utc_now(self):
        return datetime.now(timezone.utc)

    def estimate(self, symbol, side, volume, entry, stop, *, quote=None):
        if not quote or quote.symbol != symbol or not quote.valid_at(self.utc_now()):
            raise Blocked("unverified quote time")
        api = self.api
        if side not in ("BUY", "SELL") or not all(math.isfinite(x) and x > 0 for x in (volume, entry, stop)):
            raise Blocked("invalid calculation inputs")
        action = api.ORDER_TYPE_BUY if side == "BUY" else api.ORDER_TYPE_SELL
        profit = self.read(api.order_calc_profit, action, symbol, volume, entry, stop)
        margin = self.read(api.order_calc_margin, action, symbol, volume, entry)
        self.health()
        if not math.isfinite(profit) or not math.isfinite(margin) or profit >= 0 or margin < 0:
            raise Blocked("invalid calculation result")
        return dict(entry=entry, stop=stop, lots=volume, loss=-profit, margin=margin)

    def contract(self, alias, names):
        name = names.get(alias.upper().replace("/", ""))
        if not name:
            raise Blocked("symbol unavailable in Market Watch")
        info = self.read(self.api.symbol_info, name)
        if not info.visible or info.name != name or info.custom or info.point <= 0:
            raise Blocked("unexpected contract")
        spec = {key: getattr(info, key) for key in FIELDS}
        spec["market"] = info.trade_exemode == self.api.SYMBOL_TRADE_EXECUTION_MARKET
        spec["ioc"] = bool(info.filling_mode & 2)
        spec["lot_001"] = volume_ok(info, 0.01)
        return info, spec

    def snapshot(self):
        api = self.api
        data = self.read(api.symbols_get)
        names = mapping(data)
        info, spec = self.contract("XAUUSD", names)
        changes = [key for key, value in REFERENCE.items() if spec[key] != value]
        positions = self.read(api.positions_get)
        fx = sorted(s.name for s in data if not s.custom and s.trade_calc_mode in
                    (api.SYMBOL_CALC_MODE_FOREX, api.SYMBOL_CALC_MODE_FOREX_NO_LEVERAGE))
        tick = self.read(api.symbol_info_tick, "GOLD")
        if not (0 < tick.bid <= tick.ask and math.isfinite(tick.ask) and tick.time_msc > 0):
            raise Blocked("invalid tick")
        quote = self.clock.observe("GOLD", tick.time, tick.time_msc, datetime.now(timezone.utc))
        delta = Decimal(str(tick.ask)) - Decimal(str(tick.bid))
        estimates = {}
        if spec["lot_001"] and not changes and quote.valid_at(quote.received):
            for side, price, direction in (("BUY", tick.ask, -1), ("SELL", tick.bid, 1)):
                stop = round(price + direction * 100 * info.trade_tick_size, info.digits)
                estimates[side] = self.estimate("GOLD", side, 0.01, price, stop, quote=quote)
        a, terminal = self.health()
        now = datetime.now(timezone.utc)
        skew = (quote.raw - quote.received).total_seconds() if quote.raw else None
        return dict(connected=terminal.connected, algo=terminal.trade_allowed, demo=True, hedging=True,
                    account={k: getattr(a, k) for k in
                             ("balance", "equity", "margin", "margin_free", "leverage", "currency")},
                    symbols=len(data), forex=fx, visible_mapping=names, gold=spec,
                    positions=[dict(symbol=p.symbol, volume=p.volume) for p in positions],
                    bid=tick.bid, ask=tick.ask, spread=float(delta), points=float(delta / Decimal(str(info.point))),
                    timing=quote.audit(), read_utc=now.isoformat(), execution_enabled=False,
                    tick_minus_clock_sec=skew, timestamp_warning=bool(quote.flags),
                    reference_mismatches=changes, forex_count=len(fx),
                    estimates=estimates)

    def probe(self):
        pid = self.preflight(self.config)
        for attempt in range(2):
            if attempt:
                time.sleep(0.5)
                if self.preflight(self.config) != pid:
                    raise Blocked("terminal changed")
            try:
                if not self.api.initialize(self.config["terminal"], timeout=5000):
                    raise ConnectionError
                return self.snapshot()
            except ConnectionError:
                if attempt:
                    raise Blocked("MT5 connection or data unavailable") from None
            finally:
                self.api.shutdown()


if __name__ == "__main__":
    try:
        import MetaTrader5 as mt5
        settings = json.loads(Path(__file__).with_name("mt5.local.json").read_text(encoding="utf-8-sig"))
        print(json.dumps(Adapter(mt5, settings).probe(), allow_nan=False))
    except Blocked as exc:
        raise SystemExit(str(exc)) from None
    except Exception as exc:
        raise SystemExit("MT5 probe stopped: " + type(exc).__name__) from None
