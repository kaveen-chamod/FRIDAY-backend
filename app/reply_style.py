"""Private presentation state. Never store raw messages, emotions or permissions."""
from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import re
from threading import Lock
import time

from app.conversation import LANG, SHORT, WHY, language, wording


def normalize(text):
    return " ".join(text.casefold().strip(" \n\t?!.,").split())


RESTATE = SHORT | WHY | set(LANG) | {
    "explain that", "say it differently", "i don't understand", "i don't get it",
    "in simple terms", "more detail", "explain step by step", "make it shorter",
    "මට තේරුණේ නැහැ", "මට තේරෙන්නේ නෑ", "ලේසියෙන් කියන්න", "විස්තර කරන්න",
    "තව විස්තර", "තව ටිකක් පැහැදිලි කරන්න", "mata terune na", "mata therune na",
    "tikak pahadili karanna", "tawa wisthara", "saralawa kiyanna",
}
THANKS = {"thanks", "thank you", "thanks friday", "ස්තුතියි", "ස්තූතියි", "බොහොම ස්තුතියි",
          "bohoma sthuthi", "sthuthi", "stuthi", "thanks machan"}
NEXT = {"what next", "what should i do next", "ඊළඟට මොකද", "ඊළඟට මොකද කරන්නේ",
        "ilagata mokada", "dan mokada karanne", "next step"}
LANGUAGE = {
    "si": r"සිංහලෙන්|සිංහලින්|\b(?:sinhalen|sinhalin|in sinhala)\b",
    "sg": r"සිංග්ලිෂ් වලින්|\b(?:in singlish|singlish walin|singlish eken)\b",
    "en": r"ඉංග්‍රීසියෙන්|\b(?:in english|english walin|english eken)\b",
}
TONE = [
    (r"frustrat|annoyed|fed up|again and again|එපා වෙලා|කේන්තියි|තරහයි|epa wela|tharaha",
     "Acknowledge the specific friction once. Give a different practical step. Avoid excuses."),
    (r"\b(?:worried|anxious|nervous|scared|bayai|bayayi)\b|බයයි|කලබල|හිතට බර",
     "Be calm. Separate known facts from uncertainty. Avoid false reassurance."),
    (r"confus|don't understand|don't get it|තේරෙ|තේරු|therune na|terune na|pahadili karanna",
     "Use simpler words and one concrete example. Do not repeat the same explanation."),
    (r"great news|i did it|finally worked|හරි ගියා|සතුටුයි|hari giya",
     "Recognize the specific success briefly, without exaggeration."),
]


def detect(text):
    t = normalize(text)
    if t in LANG:
        return LANG[t]
    for code,pattern in LANGUAGE.items():
        if re.search(pattern,t):
            return code
    if not re.search(r"[\u0d80-\u0dff]",t) and re.search(
            r"\b(?:mama|mata|mn|oya|meke|mekata|puluwanda|karamu|pahadili|terune|therune|"
            r"ilagata|mokakda|wisthara|kiyanne|bayai|sthuthi|stuthi|machan|denna)\b",t):
        return "sg"
    return language(text)


@dataclass(frozen=True)
class Turn:
    lang: str
    follow: bool
    guidance: str
    local: str | None = None


class ReplyGuide:
    def __init__(self,clock=time.monotonic):
        self.clock = clock
        self.recent = OrderedDict()
        self.lock = Lock()

    def forget(self,key):
        with self.lock:
            self.recent.pop(key,None)

    def prepare(self,key,text,has_history):
        t = normalize(text)
        now = self.clock()
        with self.lock:
            old = self.recent.get(key)
        if not old or not 0 <= now-old[0] < 600:
            old = None
        follow = t in RESTATE or t in NEXT
        lang = detect(text)
        if old and t in {"why","shorter","more detail","what next","thanks","next step"}:
            lang = old[1]
        brief = t in SHORT or bool(re.search(
            r"\b(?:briefly|short answer|one sentence|quick answer|ketiyen|ikmanata|urgent)\b|කෙටියෙන්|හදිසි",t))
        detail = bool(re.search(r"step by step|in detail|detailed|wisthara|පියවර|විස්තර",t))
        local = None
        if t in THANKS:
            choices = wording(lang,("You're welcome.", "Glad to help."),
                               ("ඕන වෙලාවක!", "උදව් කරන්න ලැබුණු එක සතුටක්."),
                               ("Ona welawaka!", "Sathutui udaw karanna labunu ekata."))
            local = choices[1] if old and old[2]==choices[0] else choices[0]
        elif follow and not (old and has_history):
            local = wording(lang,"Which topic do you mean?", "ඔයා අහන්නේ මොන කාරණය ගැනද?",
                            "Oya ahanne mona de gana da?")
        hints = [
            "Keep Friday's respectful personality. Never invent familiarity or feelings.",
            "Do not repeat an honorific or greeting each turn. Respect address preferences.",
            "If essential information is missing, ask one focused question. Otherwise answer directly.",
            "Offer at most one relevant next step when helpful. Never imply it was scheduled or executed.",
        ]
        explicit = t in LANG or any(re.search(p,t) for p in LANGUAGE.values())
        target = {"en":"natural English","si":"everyday spoken Sinhala","sg":"conversational Singlish in Latin letters"}[lang]
        hints.append(("Requested language: " if explicit else "Default if no saved language preference: ")+target+".")
        if brief:
            hints.append("Give one or two sentences. Preserve safety caveats, exact amounts and uncertainty.")
        elif detail:
            hints.append("Explain in numbered steps with an example and a way to check the result.")
        else:
            hints.append("Match depth to the question. Start with the answer and omit filler.")
        if follow:
            hints.append("Use the last relevant exchange only. Do not repeat actions or claim fresh checks.")
            hints.append("Suggest one feasible next step." if t in NEXT else
                         "Rephrase the prior answer from another angle, preserving the facts.")
        for pattern,hint in TONE:
            if re.search(pattern,t):
                hints.append(hint+" Do not label the user's emotional state.")
                break
        if old and old[3]==self.digest(t):
            hints.append("Repeated question. Address what may have been missed, with a new explanation.")
        return Turn(lang,follow,"\n"+"\n".join(hints),local)

    @staticmethod
    def digest(text):
        return hashlib.sha256(text.encode()).digest()

    def remember(self,key,text,turn):
        with self.lock:
            self.recent[key] = (self.clock(),turn.lang,turn.local,self.digest(normalize(text)))
            self.recent.move_to_end(key)
            while len(self.recent)>128:
                self.recent.popitem(last=False)


def clean_reply(text,answer):
    """Remove only adjacent repeated social filler, never repeated data or code."""
    if chr(96) in answer or "<" in answer or re.search(r"verbatim|exactly|quote|එලෙසම",text,re.I):
        return answer
    return re.sub(r"^((?:Sir|Certainly|Of course|හරි|Hari)[,!.]\s+)(?:\1)+",r"\1",answer,flags=re.I)
