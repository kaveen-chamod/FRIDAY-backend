"""Local intent mapping. Never interpret commitment contents as instructions."""
import re
from datetime import datetime
from memory.private_context import LK
from app.decision_matrix import Comparison, language

PROMISE = r"\b(?:commitments?|promises?|pending tasks|things i promised|porondu|itiri wada|ithiri wada)\b|පොරොන්දු|ඉතිරි වැඩ|කරන්න තියෙන වැඩ"
HEALTH = r"\b(?:system health|service status|system status|system eka|services tika|system check)\b|පද්ධතියේ තත්ත්ව|සිස්ටම් එක|සේවා තත්ත්ව"
ASK = r"\b(?:check|give|show|prepare|summari[sz]e|list|rank|sort|prioriti[sz]e|organize|review|report|balanna|balala|denna|hadanna|kiyanna|pennanna|karanna)\b|බලන්න|කියන්න|දෙන්න|පෙන්නන්න|හදන්න|සකසන්න|පෙන්වන්න"
STOP = r"\b(?:don't|don’t|do not|not|never|epa|nathuwa|delete|remove|send|email|restart|tomorrow|yesterday|heta|iye|schedule|every|complete|mark|stop|disable|enable)\b|එපා|නැතුව|හෙට|ඊයේ|යවන්න|මකන්න|නවත්වන්න"
TRADE = r"\b(?:forex|trade|trading|signal|xm|mt5|gold|xauusd|buy|sell|sl|tp)\b|ට්‍රේඩ්"
ACTIONS = {"cancel":"cancel","stop":"cancel","අවලංගු":"cancel","retry":"retry",
           "ආයෙ":"retry","නැවත":"retry","status":"status","progress":"status",
           "result":"status","ප්‍රතිඵල":"status","තත්ත්වය":"status"}


def parse(raw):
    text = " ".join(raw.strip(" .?!").lower().split())
    text = re.sub(r"^(?:hey )?friday[ ,]+", "", text)
    if len(text)>1500 or re.search(TRADE, text) or re.match(r"remember|recall|memory|forget|correct memory|මතක|mathaka|compare\s*\||what did i promise|/?task\b", text):
        return None
    lang = language(text)
    if lang == "en" and re.search(r"\b(?:mage|porondu|balanna|denna|kiyanna|karanna)\b", text):
        lang = "sg"
    def say(en, si, sg):
        return {"si":si, "sg":sg}.get(lang,en)

    if re.fullmatch(r"(?:please )?(?:show|list) (?:me )?(?:my )?(?:background )?tasks|mage tasks (?:tika )?(?:pennanna|denna)|මගේ (?:tasks|වැඩ) ලැයිස්තුව", text):
        return "task list"
    if re.search(r"\b(?:task|job)\b",text) and not text.startswith("task "):
        actions = {v for k,v in ACTIONS.items() if re.search(r"(?<!\w)"+k+r"(?!\w)",text)}
        if actions:
            ids = re.findall(r"(?<!\w)#?([a-f0-9]{10})(?!\w)",text)
            direct = re.fullmatch(
                r"(?:please )?(?:cancel|stop|retry) (?:my |the )?(?:task|job) #?[a-f0-9]{10}"
                r"|(?:mage |මගේ )?(?:task|job) #?[a-f0-9]{10} (?:eka |එක )?"
                r"(?:cancel karanna|retry karanna|අවලංගු කරන්න|නැවත කරන්න|ආයෙ කරන්න)", text)
            if len(ids)!=1 or len(actions)!=1 or (actions!={"status"} and not direct):
                return say("Give one action and one task ID. No change made.",
                           "එක වැඩක ID එකත් කරන්න ඕන දේත් කියන්න. කිසිවක් වෙනස් කළේ නැහැ.",
                           "Eka task ID ekak saha karanna one de kiyanna. Wenas kale na.")
            return f"task {actions.pop()} {ids[0]}"
    pending = re.search(PROMISE,text)
    health = re.search(HEALTH,text)
    brief = re.search(r"\b(?:daily brief|morning brief|daily briefing)\b|දවසේ සාරාංශ",text)
    compare = re.match(r"(?:please |can you )?(?:compare|sasandanna|සසඳන්න)\s+(.+)",text)
    if not (compare or ((pending or health or brief) and re.search(ASK,text))):
        return None
    high = re.search(r"\b(?:urgent|urgently|asap|high priority|ikmanata)\b|හදිසි|ඉක්මනට",text)
    low = re.search(r"\b(?:low priority|no rush|wela thiyenakota)\b|වෙලාව තියෙනකොට",text)
    if re.search(STOP,text) or (high and low) or re.search(r"\b(?:due|deadline)\b",text):
        return say("No task started. Please ask for one immediate read-only report.",
                   "වැඩක් පටන් ගත්තේ නැහැ. දැන් බලන්න ඕන වාර්තාව විතරක් කියන්න.",
                   "Task eka patan gatte na. Dan balanna one report eka kiyanna.")
    priority = "high" if high else "low" if low else "normal"
    if compare:
        if not re.search(r"\b(?:scores?|ratings?|out of 10)\b|ලකුණු",text):
            return None
        pairs = re.fullmatch(r"([\w -]+?)\s+(\d+(?:\.\d+)?)\s+(?:and|vs|saha|සහ)\s+([\w -]+?)\s+(\d+(?:\.\d+)?)\s+(?:by score|out of 10|ලකුණු)",compare[1])
        if not pairs:
            return "Please give both scores / ලකුණු දෙන්න. Example — compare A 8 and B 7 out of 10"
        a,x,b,y = pairs.groups()
        spec = f"compare | score=1 | {a}: {x} | {b}: {y}"
        try:
            Comparison.parse(spec)
        except ValueError:
            return "Use different names and scores from 0 to 10. / නම් දෙකක් සහ 0–10 ලකුණු දෙන්න."
    elif pending or brief:
        day = datetime.now(LK).date().isoformat() if re.search(r"\b(?:today|ada)\b|අද",text) else "all"
        kind = "overview" if health or brief else "agenda"
        spec = f"{kind}|{day}|{lang}"
    else:
        spec = "health"
    return f"task {priority} {spec}"


def agenda(store, spec):
    _, day, lang = spec.split("|")
    rows = store.apply(query="pending")
    if day != "all":
        rows = [r for r in rows if datetime.fromisoformat(r["created"]).astimezone(LK).date().isoformat()==day]
    def rank(r):
        marker = re.match(r"^\[(urgent|high|low|හදිසි|වැදගත්|අඩු)\]", r["value"],re.I)
        if not marker:
            return 2
        return {"urgent":0,"හදිසි":0,"high":1,"වැදගත්":1,"low":3,"අඩු":3}[marker[1].lower()]
    rows.sort(key=lambda r:(rank(r),r["created"]))
    title, labels = {
        "si":("තවම ඉටු කරලා නැති පොරොන්දු",["හදිසි","වැදගත්","සාමාන්‍ය","අඩු"]),
        "sg":("Ithiri porondu",["Hadisi","Wedagath","Samanya","Adu"]),
        "en":("Pending commitments",["Urgent","High","Normal","Low"])
    }[lang]
    heading = f"{title} · {len(rows)}" + (f" · {day} LK" if day!="all" else "")
    return "\n".join([heading]+[f"{i}. {r['label']} · {labels[rank(r)]} · {r['ref']}"
                              for i,r in enumerate(rows[:10],1)])
