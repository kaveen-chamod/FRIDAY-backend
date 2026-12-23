"""Read a pasted Telegram export and preview volumes without sending orders."""
import argparse
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
import re


def allocate(lot, minimum, step, targets):
    """Use TP1 for 0.01, otherwise require exact 25/60/15 lots."""
    values = (lot, minimum, step)
    if not all(v.is_finite() and v > 0 for v in values) or targets < 1:
        raise ValueError("Expected positive finite volumes and at least one target")
    units, floor = (Fraction(v) / Fraction(step) for v in (lot, minimum))
    if units.denominator != 1 or floor.denominator != 1 or units < floor:
        raise ValueError("Unsupported volume or minimum for this step")
    if lot == Decimal("0.01"):
        return (lot,)
    if lot < Decimal("0.01") or targets < 3:
        raise ValueError("Multi-TP requires a larger lot and TP1 through TP3")
    legs = tuple(units * weight / 100 for weight in (25, 60, 15))
    if any(n.denominator != 1 or n < floor for n in legs):
        raise ValueError("Exact 25/60/15 split unavailable. No rounding or fallback.")
    result = tuple(step * int(n) for n in legs)
    if sum(map(Fraction, result)) != Fraction(lot):
        raise ValueError("Volume precision exceeded")
    return result


def plan(lot, minimum, step, targets):
    volumes = allocate(lot, minimum, step, targets)
    if len(volumes) == 1:
        return ((1, lot),)
    if targets not in (3, 4):
        raise ValueError("Unsupported target count")
    return tuple(zip((1, 2, targets), volumes))


@dataclass(frozen=True)
class Setup:
    symbol: str
    side: str
    zone: tuple[Decimal, Decimal]
    stop: Decimal
    targets: tuple[Decimal, ...]


HEADER = re.compile(r"(?m)^\[\d+/\d+/\d+ \d+:\d+ [AP]M\] ([^\n:]+):[ \t]*")
SOURCE = "🥉Bronze Group - Forex Killer"
NUMBER = r"(\d+(?:\.\d+)?)"


def messages(text):
    headers = list(HEADER.finditer(text))
    for i, header in enumerate(headers):
        end = headers[i + 1].start() if i + 1 < len(headers) else len(text)
        yield header[1], text[header.end():end].strip()


def parse(source, body):
    """Classify exported text only. A display name cannot authenticate a sender."""
    if source not in (SOURCE, f"{SOURCE} in reply to {SOURCE}"):
        return "other_source", None
    text = "\n".join(line for line in body.upper().splitlines()
                     if not line.lstrip().startswith(">"))
    if re.search(r"HIGH[\s-]*RISK", text):
        return "high_risk", None
    if re.search(r"\b(?:CANCEL\w*|CANCLE|DON['’]?T ENTER|AVOID ENTRY)\b|එපා", text):
        return "blocked", None
    if source != SOURCE or "IN REPLY TO" in text:
        return "reply_review", None
    if re.search(r"\b(?:TP\s*\d+|STOP LOSS|SL)\s+HIT\b|SIGNAL CLOSED", text):
        return "result", None
    if not re.match(r"^[📣\s]*(?:GOLD|[A-Z]{3}/?[A-Z]{3})\s+(?:BUY|SELL)\b", text):
        return "other", None
    lines = [re.sub(r"^[^\w]+", "", line).strip() for line in text.splitlines()]
    lines = [line for line in lines if line and line != "MANAGE RISK CAREFULLY."]
    title = re.fullmatch(r"(GOLD|[A-Z]{3}/?[A-Z]{3})\s+(BUY|SELL)\s+LIMIT\s+(SETUP|ACTIVATED)", lines[0])
    if not title or len(lines) < 5:
        return "review", None
    symbol, side, state = title.groups()
    symbol = symbol.replace("/", "")
    status = "WAITING FOR ENTRY" if state == "SETUP" else "ACTIVATED"
    if not re.fullmatch(r"STATUS:\s*✅?\s*" + status, lines[-1]):
        return "review", None
    zone = re.fullmatch(r"ENTRY ZONE:\s*" + NUMBER + r"\s*[-–]\s*" + NUMBER, lines[1])
    stop = re.fullmatch(r"SL:\s*" + NUMBER, lines[2])
    if not zone or not stop:
        return "review", None
    lo, hi = map(Decimal, zone.groups())
    sl = Decimal(stop[1])
    prices = []
    for i, line in enumerate(lines[3:-1], 1):
        target = re.fullmatch(rf"TP\s*{i}:\s*" + NUMBER, line)
        if not target:
            return "review", None
        prices.append(Decimal(target[1]))
    ladder = [sl, lo, hi, *prices] if side == "BUY" else [sl, hi, lo, *prices]
    if (lo > hi or min(ladder) <= 0 or
            any((a >= b if side == "BUY" else a <= b) for a, b in zip(ladder, ladder[1:]))):
        return "price_review", None
    setup = Setup("XAUUSD" if symbol == "GOLD" else symbol, side, (lo, hi), sl, tuple(prices))
    return ("waiting" if state == "SETUP" else "activation"), setup


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("export", type=Path)
    parser.add_argument("--lot", type=Decimal, default=Decimal("0.01"))
    parser.add_argument("--minimum", type=Decimal, required=True)
    parser.add_argument("--step", type=Decimal, required=True)
    args = parser.parse_args()
    try:
        allocate(args.lot, args.minimum, args.step, 3)
    except ValueError as exc:
        parser.error(str(exc))
    counts = Counter()
    print("OFFLINE ONLY | hypothetical splits | no orders")
    for index, event in enumerate(messages(args.export.read_text(encoding="utf-8-sig")), 1):
        kind, setup = parse(*event)
        if setup and kind == "activation" and args.lot > Decimal("0.01") and len(setup.targets) not in (3, 4):
            kind = "target_review"
        counts[kind] += 1
        if setup and kind == "activation":
            legs = plan(args.lot, args.minimum, args.step, len(setup.targets))
            print(index, setup.symbol, setup.side, *(f"TP{i}={v}" for i, v in legs))
    if not counts:
        parser.error("No supported message headers found")
    print(counts.total(), "messages", dict(counts))


if __name__ == "__main__":
    main()
