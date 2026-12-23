"""Local exports. A file index identifies a record, never a Telegram message."""
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import csv
import io
import json
import re
from zoneinfo import ZoneInfo

if __package__:
    from .preview import HEADER
    from .time_manager import utc
else:
    from preview import HEADER
    from time_manager import utc


def instant(value, zone=None):
    if isinstance(value, int) or str(value).isdigit():
        return datetime.fromtimestamp(int(value), timezone.utc)
    at = datetime.fromisoformat(value)
    if at.tzinfo is None and zone:
        tz = ZoneInfo(zone)
        at = at.replace(tzinfo=tz)
        if at.utcoffset() != at.replace(fold=1).utcoffset():
            raise ValueError("Ambiguous or missing local hour: supply an explicit offset")
    return utc(at)


@dataclass(frozen=True)
class Event:
    at: datetime
    row: int
    text: str
    chat: str | None
    mid: str | None
    sender: str | None
    authorized: bool | None
    parent: str | None
    edit: bool
    metadata: dict


def plain(value):
    if isinstance(value, list):
        return "".join(v if isinstance(v, str) else v.get("text", "") for v in value)
    return value or ""


def records(path):
    p = Path(path)
    if not p.is_file():
        raise ValueError("Expected local file")
    if p.suffix.lower() == ".sqlite3":
        if __package__:
            from .message_store import read
        else:
            from message_store import read
        for _, row in read(p):
            yield row
        return
    data = p.read_text(encoding="utf-8-sig")
    ext = p.suffix.lower()
    if ext == ".csv":
        yield from csv.DictReader(io.StringIO(data))
    elif ext == ".jsonl":
        yield from (json.loads(line) for line in data.splitlines() if line.strip())
    elif ext == ".json":
        obj = json.loads(data)
        if isinstance(obj, list):
            yield from obj
        else:
            for r in obj["messages"]:
                yield {"chat_id": obj.get("id"), **r}
    elif ext == ".txt":
        headers = list(HEADER.finditer(data))
        if not headers or data[:headers[0].start()].strip():
            raise ValueError("Unsupported text header")
        for i, h in enumerate(headers):
            end = headers[i+1].start() if i+1 < len(headers) else len(data)
            stamp = h[0].split("]")[0][1:]
            yield dict(timestamp=datetime.strptime(stamp, "%m/%d/%Y %I:%M %p").isoformat(),
                       raw_date=stamp, display=h[1], text=data[h.end():end].rstrip(),
                       precision="minute", reply_hint=" in reply to " in h[1])
    else:
        raise ValueError("Expected JSON, JSONL, CSV or TXT")


def events(rows, zone=None):
    for i, r in enumerate(rows, 1):
        def field(*names):
            return next((str(r[k]) for k in names if r.get(k) not in (None, "")), None)
        stamp = field("date_unixtime", "timestamp", "date", "original_timestamp")
        edited = field("edited_unixtime", "edited_at", "edited", "edit_timestamp")
        if not stamp:
            raise ValueError(f"Missing timestamp at record {i}")
        start = instant(stamp, zone)
        auth = {"true": True, "false": False}.get(str(field("authorized", "sender_authorized")).lower())
        def make(at, body, edit):
            text = plain(body)
            meta = dict(r)
            if not edit and edited:
                for key in ("edited_at", "edited", "edited_unixtime", "edit_timestamp", "edited_text",
                            "text_entities", "mentions", "quoted_text", "links"):
                    meta.pop(key, None)
            meta.update(text=text, extracted_mentions=re.findall(r"@\w+", text),
                        extracted_links=re.findall(r"https?://\S+", text),
                        quoted_lines=[s for s in text.splitlines() if s.lstrip().startswith(">")])
            return Event(at, i, text, field("chat_id"), field("message_id", "id"),
                         field("sender_id", "from_id"), auth, field("reply_to_message_id",
                         "reply_to_id", "reply_to"), edit, meta)
        if edited:
            end = instant(edited, zone)
            if end < start:
                raise ValueError(f"Edit before creation at record {i}")
            # Standard Telegram JSON often contains only the final text.
            original = r.get("original_text") or (r.get("text") if r.get("edited_text") else None)
            if original:
                yield make(start, original, False)
            yield make(end, r.get("edited_text") or r.get("text"), True)
        elif r.get("edited_text"):
            raise ValueError(f"Missing edit timestamp at record {i}")
        else:
            yield make(start, r.get("original_text") or r.get("text"), False)


def load(path, zone=None):
    return sorted(events(records(path), zone), key=lambda e: (e.at, e.row, e.edit))

