"""Private owner text preferences. Inferred choices never write memory."""
import re
import threading
import time
from collections import OrderedDict

from memory.private_context import Conflict, norm, vault

PREFIX = re.compile(r"^(?:friday[ ,]+)?(?:adapt(?:\s|$)|call me \S+[.!]?$|don't call me sir[.!]?$)", re.I)
OPTIONS = {
    "length": {"short", "detailed"},
    "language": {"sinhala", "english", "singlish"},
    "tone": {"friendly", "formal", "direct", "casual"},
    "address": {"sir", "no sir", "no title"},
    "suggestions": {"on", "off"},
}
HELP = ("adapt list · adapt set length short · adapt set language sinhala · "
        "adapt set tone friendly · adapt set address no sir · adapt set suggestions off · "
        "adapt set focus <project> · adapt set name <name> · adapt correct M1.1 <value> · adapt forget M1.1")
LOCK = threading.Lock()
RECENT = OrderedDict()


def preferences(store):
    return {norm(r["label"]): r for r in store.apply(query="preference")
            if norm(r["label"]) in set(OPTIONS) | {"name", "focus"}}


def valid(label, value):
    if label == "name":
        return bool(re.fullmatch(r"[a-zA-Z\u0d80-\u0dff]{2,25}", value))
    if label == "focus":
        return 1 <= len(value) <= 65
    return norm(value) in OPTIONS.get(label, ())


def command(text, store=None):
    store = store or vault
    body = re.sub(r"^(?:friday[ ,]+)?", "", text.strip(), flags=re.I).rstrip(".!")
    if body.lower() == "don't call me sir":
        body = "adapt set address no sir"
    if body.lower().startswith("call me "):
        body = "adapt set name " + body[8:]
    if not body.lower().startswith("adapt "):
        return HELP
    op, _, rest = body[6:].strip().partition(" ")
    op = op.lower()
    try:
        rows = preferences(store)
        if op == "list":
            return "\n".join(f"{r['ref']} · {k} · {r['value'][:65]}" for k,r in rows.items()) or HELP
        key, _, value = rest.strip().partition(" ")
        value = value.strip()
        if op in {"forget", "correct"}:
            label = next((k for k,r in rows.items() if r["ref"] == key.upper()), None)
            if not label:
                raise Conflict()
            if op == "forget" and not value:
                store.apply("delete", ref=key.upper())
                return "Removed · " + label
            if op != "correct":
                return HELP
        elif op == "set":
            label = key.lower()
        else:
            return HELP
        if not valid(label, value):
            return HELP
        old = rows.get(label)
        if old:
            item = store.apply("correct", ref=old["ref"], value=value, source="adaptive")
        else:
            item = store.apply("add", kind="preference", label=label, value=value, source="adaptive")
        return f"Saved · {item['ref']} · {label} · {value}"
    except Conflict:
        return "Preference changed. Check adapt list."
    except Exception:
        return "Could not save or verify private preferences."


def pattern(key, text, now):
    short = re.search(r"\b(briefly|short answer|ketiyen|shorter)\b|කෙටියෙන්", text, re.I)
    detail = re.search(r"\b(in detail|detailed|wisthara)\b|විස්තරාත්මක", text, re.I)
    if bool(short) == bool(detail):
        return ""
    choice = "short" if short else "detailed"
    with LOCK:
        last, previous, count = RECENT.pop(key, (now, "", 0))
        count = count+1 if previous == choice and 0 <= now-last < 600 else 1
        RECENT[key] = now, choice, count
        while len(RECENT) > 128:
            RECENT.popitem(last=False)
    return choice if count == 3 else ""


def check_claim(text, answer):
    if (re.search(r"remember|preference|මතක|mathaka", text, re.I)
            and not re.search(r"quote|translate|verbatim|[\x60<]", text + " " + answer, re.I)
            and re.match(r"^(?:sir, )?(?:i(?:'ve| have)? (?:saved|stored|updated) (?:that|your preference)|මම (?:ඒක )?මතක තියාගත්තා)", answer, re.I)):
        return "I can't verify that preference was saved. Check adapt list."
    return answer


def hints(text):
    if re.search(r"හදිසි|urgent|no time|welawa na", text, re.I):
        return "\nLead with the shortest actionable answer. Keep critical warnings."
    if re.search(r"එපා වෙලා|epa wela|frustrated|fed up", text, re.I):
        return "\nAcknowledge the difficulty briefly. Give one concrete diagnostic step. Never invent prior fixes."
    if re.search(r"finally worked|වැඩ කළා|hari giya", text, re.I):
        return "\nAcknowledge reported success briefly without claiming independent verification."
    return ""


def review(key, text, answer, store=None):
    if not answer.strip() or re.search(r"[<>{}\x60]|^\s*\[", answer) or re.search(
            r"verbatim|exactly|quote|translate|write a|එලෙසම|forex|mt5|trade|xauusd", text, re.I):
        return answer
    try:
        rows = preferences(store or vault)
    except Exception:
        return answer
    prefs = {k:norm(r["value"]) for k,r in rows.items()}
    name = rows.get("name", {}).get("value", "")
    if prefs.get("address") in {"no sir","no title"} or valid("name", name):
        replacement = name + ", " if valid("name", name) and prefs.get("address") != "no title" else ""
        answer = re.sub(r"^(?:sir|සර්)[,!]\s+(?=\S)", replacement, answer, flags=re.I)
    if prefs.get("suggestions") != "off":
        choice = pattern(key, text, time.monotonic())
        if choice and prefs.get("length") != choice:
            answer += "\n\nමේ විදිහට දිගටම පිළිතුරු ඕන නම් adapt set length " + choice + " කියන්න."
    return answer
