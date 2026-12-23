"""Strict scopes for channel instructions and a local advisory classifier."""
import re
import json

if __package__:
    from .risk import canonical
else:
    from risk import canonical


def scope(text):
    """Extract only explicit Telegram message IDs and leading instruments."""
    ref = re.fullmatch(r"(?:signal\s*)?#([1-9]\d*)\s*:?\s+(.+)", text, re.I)
    if ref:
        text = ref[2]
    symbol = re.fullmatch(r"(GOLD|[A-Z]{3}/?[A-Z]{3})\s*:?\s+(.+)", text, re.I)
    if symbol and symbol[1].upper() not in ("PLEASE", "CANCEL", "SIGNAL"):
        return ref[1] if ref else None, canonical(symbol[1]), symbol[2]
    return ref[1] if ref else None, None, text


def matching_roots(db, pair, kind):
    states = {"manage": ("open","activation_seen"),
              "activation": ("waiting",),
              "blocked": ("waiting","open","activation_seen")}
    return [root for root, signature, state in db.execute(
        "SELECT root,signature,state FROM setups WHERE state IN ('waiting','open','activation_seen')")
        if state in states.get(kind, ()) and json.loads(signature)[0] == pair]


def informational(text):
    # Whole-message matches only. Never strip a trailing instruction.
    plain = re.sub(r"[🔥⚡️❤️✅📊💸😍💥]", "", text.casefold())
    plain = " ".join(plain.split()).strip(" !.")
    if re.fullmatch(r"(?:good morning(?: forex)? killers|sniper shots?|(?:be )?ready guys)", plain):
        return "chatter"
    if re.fullmatch(r"(?:(?:gold|[a-z]{3}/?[a-z]{3}) (?:buy|sell) entry:\s*\d+(?:\.\d+)? )?"
                    r"\+?\s*\d+\+? pips(?: done| fall| running| runing)?", plain):
        return "result"


# Character-trigram nearest-neighbour labels. Scores are similarities, not probabilities.
_EXAMPLES = {
    "possible_cancel": ("cancel this signal", "cancel entry", "avoid this entry", "do not enter"),
    "possible_close": ("close this trade", "exit fast", "close now", "close at entry"),
    "possible_stop": ("move stop loss", "move sl to entry", "break even", "be all entries"),
    "possible_risk": ("high risk", "risky trade", "use low lot size"),
    "possible_result": ("pips done", "target reached", "take profit hit"),
}


def features(text):
    phrase = " ".join(re.findall(r"[a-z]+", text[:512].lower()))
    return {phrase[i:i+3] for i in range(len(phrase)-2)}


_MODEL = {label: [features(s) for s in samples] for label, samples in _EXAMPLES.items()}


def suggest(text):
    tokens = features(text)
    if not tokens:
        return None
    ranked = sorted((max(2*len(tokens & example)/(len(tokens)+len(example))
                         for example in examples), label)
                    for label, examples in _MODEL.items())
    score, label = ranked[-1]
    if score >= .55 and score - ranked[-2][0] >= .12:
        return label
    return None
