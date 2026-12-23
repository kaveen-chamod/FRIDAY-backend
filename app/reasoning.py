"""Advice is scoped to one conversation. No execution privileges are granted here."""
from collections import OrderedDict
from dataclasses import dataclass
import re
import threading
import time

from app import decision_matrix as matrix
from app.decision_matrix import language, wording

COMPARE = re.compile(r"\b(?:compare|versus|vs\.?|pros and cons|weigh up|which (?:one |option )?(?:is |would |should )?(?:better|best|i choose)|sasandanna|wada hoda|wada hond[a-z]*|hondama eka|hoda mokakda)\b|සසඳන්න|සංසන්දනය|වඩා හොඳ|හොඳම එක|තෝරගන්න",re.I)
PLAN = re.compile(r"\b(?:plan (?:for|to|how)|(?:implementation|project|development|migration|study|action) plan|roadmap|break (?:it|this) down|step by step|step-by-step|plan ekak|plan eka hadanna)\b|සැලැස්ම|සැලසුම|පියවරෙන් පියවර",re.I)
REVIEW = re.compile(r"\b(?:recommend(?:ation)?|should (?:i|we)|what if|trade-?offs?|root cause|analyse|analyze|think through|advice|suggestions?|is it worth|hithanne|karana eka hodaida|hodai da)\b|යෝජනා|නිර්දේශ|හේතුව මොක|කළොත් හොඳ|හිතන්නේ",re.I)
CURRENT = re.compile(r"\b(?:today|latest|current|now|recent|search|research|price|prices|sources?|ada|dan|hoyala)\b|අද|දැන්|සොයන්න|මිල|මූලාශ්‍ර",re.I)
FOLLOW = re.compile(r"(?:why|why that one|what about the other one|explain|what if .+|ai|ai e|ai ee|ඇයි|ඇයි ඒ|අනිත් එක|හේතුව|වෙනස මොකක්ද)",re.I)
CHANGE = matrix.CHANGE_PREFIX
BRIEF = """
For a request for advice, distinguish a recommendation from permission to act. Explain the
choice with concise, checkable facts and assumptions. No claims about tools or checks that
did not happen. Do not use prior suggestions as permission. Never give hidden reasoning.
"""
RULES = {
    "compare":"Use the same criteria and hard constraints for each option. Explain the main trade-off. If tied, say so.",
    "plan":"Identify the goal, then give ordered steps with dependencies, a verification step and a reversible next step.",
    "review":"Consider alternatives and what evidence would disprove the leading explanation. State what would change the recommendation.",
}


def classify(text):
    if matrix.START.match(text.strip()) or CHANGE.match(text.strip()):
        return "matrix"
    for regex,tag in ((COMPARE,"compare"),(PLAN,"plan"),(REVIEW,"review")):
        if regex.search(text):
            return tag
    return None


def guidance(tag,text):
    if tag not in RULES:
        return ""
    evidence = ("Current facts require a successful lookup. Identify the source and date if known. "
                if CURRENT.search(text) else "Use the facts provided, not invented measurements. ")
    return ("\nThis is an advice-only turn. Do not execute actions or claim to have done so. "
            +RULES[tag]+" "+evidence+
            "If an essential constraint is missing ask one specific question. Otherwise answer now. "
            "Flag contradictory or stale inputs, separate estimates from facts, and explain confidence "
            "using the quality of evidence, never arbitrary percentages. Check calculations and correct errors.")


def allowed_tools(tag,text,declarations):
    if not tag:
        return declarations
    if not CURRENT.search(text):
        return []
    return [d for d in declarations if d.name=="web_search"]


def evidence_check(tag,text,answer,evidence):
    if not tag:
        return answer
    lang=language(text)
    if any(state in {"failed","pending","unverified"} for _,state in evidence):
        return wording(lang,
            "I couldn't verify the evidence for this comparison. Please share the missing details or try again.",
            "මේ තීරණයට අදාළ දත්ත තහවුරු කරගන්න බැරි වුණා. අදාළ විස්තර එවන්න හෝ ආයෙ උත්සාහ කරන්න.",
            "Me thirane ganna data verify karaganna bari una. Wisthara ewanna nathnam aye balamu.")
    if CURRENT.search(text) and not any(n=="web_search" and s=="returned data" for n,s in evidence):
        return wording(lang,"I haven't verified current information. ",
                       "දැනට ඇති තොරතුරු වෙනම තහවුරු කළේ නැහැ. ",
                       "Danata thiyena data verify kale na. ")+answer
    return answer


@dataclass
class Turn:
    at: float
    tag: str
    table: matrix.Comparison | None = None
    lang: str = "en"


class Advisor:
    def __init__(self,clock=time.monotonic):
        self.clock=clock
        self.recent=OrderedDict()
        self.lock=threading.Lock()

    def reset(self,key):
        with self.lock:
            self.recent.pop(key,None)

    def prepare(self,key,text):
        now=self.clock()
        t=text.strip()
        lang=language(t)
        with self.lock:
            old=self.recent.pop(key,None)
        if old and not 0<=now-old.at<600:
            old=None
        follow=bool(old and FOLLOW.fullmatch(t.strip(" ?!.")))
        tag=old.tag if follow else classify(t)
        if not tag:
            return None,None
        if old and lang=="en" and CHANGE.match(t):
            lang=old.lang
        turn=Turn(now,tag,lang=lang)
        reply=None
        if tag=="matrix":
            try:
                change=CHANGE.match(t)
                if change:
                    if not old or not old.table:
                        return tag,matrix.invalid(lang)
                    turn.table=old.table.revise(t[change.end():])
                elif follow:
                    turn.table=old.table
                else:
                    turn.table=matrix.Comparison.parse(t)
                reply=turn.table.report(lang)
                if follow:
                    weights=", ".join(f"{c.label}={c.weight}"+(f"/{c.minimum}" if c.minimum is not None else "")
                                      for c in turn.table.fields)
                    if t.lower().startswith("what if"):
                        reply="recalculate | "+weights
                    else:
                        reply+="\n"+wording(lang,"Weights","බර","Weights")+" · "+weights
                        total=sum(c.weight for c in turn.table.fields)
                        for opt in turn.table.options:
                            terms=" + ".join(f"{v if v is not None else '?'}×{c.weight}"
                                             for v,c in zip(opt.ratings,turn.table.fields))
                            reply+=f"\n{opt.label} · ({terms}) / {total}"
            except ValueError:
                return tag,matrix.invalid(lang)
        elif tag=="compare" and re.fullmatch(r"(?:compare|compare these|which is better|sasandanna|සසඳන්න|සංසන්දනය කරන්න)[ ?.]*",t,re.I) and not old:
            reply=wording(lang,"Which options should I compare, and what matters most?",
                          "සසඳන්න ඕනේ මොන විකල්පද? ඔබට වැදගත්ම කරුණ මොකක්ද?",
                          "Monawada compare karanna one? Wedagathma de mokakda?")
        with self.lock:
            self.recent[key]=turn
            while len(self.recent)>128:
                self.recent.popitem(last=False)
        return tag,reply
