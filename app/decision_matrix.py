"""Deterministic comparisons of explicitly supplied ratings. No I/O or execution."""
from dataclasses import dataclass
from decimal import Decimal
import re
import unicodedata

from app.conversation import language as detect_language, wording


def language(text):
    if re.search(r"\b(?:sasandanna|hoda|hondai|hondama|karanna|wada)\b",text,re.I) and detect_language(text)!="si":
        return "sg"
    return detect_language(text)

EXAMPLE = "compare | speed=60, battery=40 | A: 9,6 | B: 7,10"
START = re.compile(r"^(?:friday[ ,]+)?(?:compare(?: karanna)?|sasandanna|සසඳන්න|සංසන්දනය කරන්න)\s*\|",re.I)
PRIVATE = re.compile(r"^(?:friday[ ,]+)?(?:compare(?: karanna)?|sasandanna|සසඳන්න|සංසන්දනය කරන්න)\s*\|\s*M\d+\.",re.I)


CHANGE_PREFIX = re.compile(r"^(?:recalculate|rescore|aye balanna|නැවත ගණනය කරන්න)\s*\|",re.I)


def name(raw):
    value=" ".join(unicodedata.normalize("NFC",raw).split())
    if not 1<=len(value)<=50 or any(not (c.isalnum() or c in " _-." or
                unicodedata.category(c).startswith("M")) for c in value):
        raise ValueError("label")
    return value


def number(raw):
    if not re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,2})?",raw.strip()):
        raise ValueError("number")
    return Decimal(raw.strip())


def score(raw):
    value=number(raw)
    if value>10:
        raise ValueError("rating")
    return value


@dataclass(frozen=True)
class Criterion:
    label: str
    weight: Decimal
    minimum: Decimal | None


@dataclass(frozen=True)
class Option:
    label: str
    ratings: tuple


def criteria(text):
    result=[]
    for field in text.split(","):
        key,raw=field.split("=")
        weight,sep,minimum=raw.partition("/")
        item=Criterion(name(key),number(weight),score(minimum) if sep else None)
        if not 0<item.weight<=100 or any(c.label.casefold()==item.label.casefold() for c in result):
            raise ValueError("weight")
        result.append(item)
    if not 1<=len(result)<=8:
        raise ValueError("criteria count")
    return tuple(result)


def option(text,n):
    key,values=text.split(":")
    ratings=tuple(None if v.strip()=="?" else score(v) for v in values.split(","))
    if len(ratings)!=n:
        raise ValueError("missing")
    return Option(name(key),ratings)


@dataclass(frozen=True)
class Comparison:
    fields: tuple
    options: tuple

    @classmethod
    def parse(cls,text,stored=None):
        parts=[p.strip() for p in text.split("|")]
        if not 4<=len(parts)<=10:
            raise ValueError("options")
        fields=criteria(stored if stored is not None else parts[1])
        options=tuple(option(p,len(fields)) for p in parts[2:])
        if len({o.label.casefold() for o in options})!=len(options):
            raise ValueError("duplicate")
        return cls(fields,options)

    def revise(self,change):
        if ":" in change:
            revised=option(change,len(self.fields))
            if all(o.label.casefold()!=revised.label.casefold() for o in self.options):
                raise ValueError("unknown option")
            return Comparison(self.fields,tuple(revised if o.label.casefold()==revised.label.casefold() else o
                                                for o in self.options))
        fields=criteria(change)
        if [c.label.casefold() for c in fields]!=[c.label.casefold() for c in self.fields]:
            raise ValueError("changed columns")
        # A weight-only change must not silently remove a hard requirement.
        fields=tuple(Criterion(new.label,new.weight,old.minimum if new.minimum is None else new.minimum)
                     for old,new in zip(self.fields,fields))
        return Comparison(fields,self.options)

    def report(self,lang):
        def tr(en,si,sg):
            return wording(lang,en,si,sg)
        total=sum(c.weight for c in self.fields)
        results=[]
        lines=[]
        missing=[]
        for o in self.options:
            pairs=list(zip(self.fields,o.ratings))
            excluded=[f"{c.label} {x} < {c.minimum}" for c,x in pairs
                      if x is not None and c.minimum is not None and x<c.minimum]
            if excluded:
                lines.append(o.label+" × "+", ".join(excluded))
                continue
            gaps=[c for c,x in pairs if x is None]
            low=sum((c.weight*x for c,x in pairs if x is not None),Decimal(0))
            high=low+sum(c.weight*10 for c in gaps)
            results.append((o,low,high))
            interval=f"{low/total:.2f}" if not gaps else f"{low/total:.2f}–{high/total:.2f}"
            lines.append(f"{o.label} {interval}/10")
            missing.extend((c.weight,o.label,c.label) for c in gaps)
        if not results:
            summary=tr("No option meets the minimums.","කිසිම විකල්පයක් අවම සීමා සපුරන්නේ නැහැ.","Minimum requirements walata ekakwat galapenne na.")
        elif missing:
            _,label,field=max(missing)
            summary=tr(f"Missing evidence. What is {label}'s {field} rating out of 10?",
                       f"තීරණයට දත්ත මදි. {label} සඳහා {field} ලකුණු 10න් කීයද?",
                       f"Data madi. {label} eke {field} lakunu 10n keeyada?")
        else:
            results.sort(key=lambda row:row[1],reverse=True)
            best,points,_=results[0]
            ties=[o.label for o,p,_ in results if p==points]
            if len(ties)>1:
                summary=tr("Tie. Which criterion matters more? ","ලකුණු සමානයි. වැඩියෙන් වැදගත් මොන කරුණද? ","Lakunu samanai. Wadiyen watinne mokakda? ")+", ".join(ties)
            elif len(results)==1:
                summary=best.label+tr(" alone meets the minimums."," විතරයි අවම සීමා සපුරන්නේ."," witharai minimum eka pass.")
            else:
                other,second,_=results[1]
                delta=[(c.weight*(a-b),c.label) for c,a,b in zip(self.fields,best.ratings,other.ratings)]
                driver=max(delta)[1]
                margin=(points-second)/total
                lead=f"{margin:.2f}" if margin>=Decimal(".01") else "<0.01"
                summary=tr(f"{best.label} leads {other.label} by {lead}. Biggest advantage: {driver}.",
                           f"{best.label} තෝරනවා. {other.label}ට වඩා ලකුණු {lead}ක් ඉදිරියෙන්. වැඩිපුරම බලපෑවේ {driver}.",
                           f"{best.label} hondai. {other.label} ta wada {lead}kin issarahin. Lokuma wasiya {driver}.")
                if min(delta)[0]<0:
                    summary+=tr(f" {other.label} wins on ",f" {other.label} වඩා හොඳයි මේ අතින්. ",f" {other.label} wada hondai ")+min(delta)[1]+"."
        return summary+"\n"+" · ".join(lines)+"\n"+tr(
            "Based only on your weights and ratings.","ඔබ දුන් ලකුණු සහ වැදගත්කම අනුව පමණයි.","Oya dunna weights saha lakunu anuwa witharai.")


def invalid(lang):
    return wording(lang,"Check labels, weights and 0–10 ratings. Use ? for unknowns.",
        "නම්, බර සහ ලකුණු 0–10 බලන්න. නොදන්නා අගයට ? යොදන්න.",
        "Names, weights saha 0–10 ratings balanna. Nodanna ewa ? danna.")+"\n"+EXAMPLE
