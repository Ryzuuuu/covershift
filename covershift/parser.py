"""Understand a caregiver's SMS reply to a shift offer.

Rules first because they are fast, free and predictable. An optional LLM fallback
(covershift.llm) only sees replies the rules call 'unclear', and it can never turn
a reply into a booking on its own: an LLM 'accept' is downgraded to a confirmation
question, because a wrong accept sends the wrong person to a vulnerable client.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

INTENTS = ("accept", "decline", "partial", "conditional", "question", "unclear")


@dataclass
class Reply:
    intent: str
    window: tuple[float, float] | None = None  # partial: hours of the day it can cover, e.g. (14, 16)
    condition: str | None = None  # conditional: what they need, e.g. "need a ride"


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    text = text.lower().replace("’", "'")
    text = re.sub(r"\b(i ?)?can'?t\b", "cannot", text)
    text = re.sub(r"\bwon'?t\b", "will not", text)
    return re.sub(r"\s+", " ", text).strip()


def _has(text: str, phrases) -> bool:
    return any(re.search(rf"(?<![a-z]){p}(?![a-z])", text) for p in phrases)


ACCEPT = [r"yes+", r"yep", r"yeah", r"ya", r"yup", r"sure", r"ok(ay)?", r"k", r"y", r"absolutely", r"definitely",
          r"count me in", r"sign me up", r"i'?ll take it", r"i'?ll do it", r"i can do (it|that|the shift)",
          r"i can (take|cover|work) (it|that|the shift)", r"i'?ll (take|cover|be there)", r"i got (it|this)",
          r"on my way", r"available", r"i'?m in", r"si", r"claro", r"puedo", r"con gusto", r"of course",
          r"no problem", r"works for me", r"put me down", r"i can$", r"i can go", r"for sure", r"bet"]
DECLINE = [r"no+", r"nope", r"nah", r"cannot", r"can not", r"unable", r"not available", r"unavailable", r"busy",
           r"pass", r"sorry", r"no puedo", r"lo siento", r"not this time", r"out of town", r"i'?m sick", r"will not",
           r"not today", r"not tomorrow", r"don'?t think so", r"no thanks", r"no gracias", r"next time",
           r"have plans", r"already (have|booked|working)", r"working another", r"not able", r"decline", r"skip"]
UNSURE = [r"maybe", r"not sure", r"let me (check|see|ask)", r"i'?ll (let you know|check|see)", r"possibly",
          r"might", r"depends", r"tal vez", r"quizas", r"give me (a )?(min|minute|sec|second)", r"hmm+", r"idk",
          r"get back to you", r"checking",
          # stalling: "ok wait", "ok one sec", "okay give me 5 min" are not a yes yet
          r"wait", r"hold on", r"hang on", r"(one|a|1) (sec|second|min|minute)", r"\d+ ?(min|mins|minutes)\b"]
CONDITION = [r"need (a )?ride", r"need (a )?lift", r"if (someone|you) can", r"as long as", r"only if", r"if i can",
             r"if it'?s ok", r"can i bring", r"bring my (kid|son|daughter|baby|dog)", r"need gas money",
             r"if (you|they) pay", r"overtime", r"if the (address|client)", r"need a hoyer", r"need help (with|lifting)",
             r"if you cover", r"might be late", r"(be|running) (a bit |a little )?late", r"necesito (un )?(ride|aventon|transporte)", r"si me (pagan|llevan)"]
QUESTION_WORDS = [r"where", r"what time", r"what'?s the address", r"address", r"how long", r"which client", r"who is the",
                  r"what client", r"is it", r"does (she|he|the client)", r"how many hours", r"when", r"donde", r"cual",
                  r"what does", r"is there parking", r"do they have", r"what'?s the pay", r"how much", r"pay rate"]

_TIME = r"(\d{1,2})(?::(\d{2}))?\s*(am|pm|a\.m\.|p\.m\.)?"
_RANGE = re.compile(_TIME + r"\s*(?:-|to|till|til|until|through|thru|a)\s*" + _TIME)
_UNTIL = re.compile(r"(?:until|till|til|before|up to|hasta(?: las?)?)\s+" + _TIME)
_AFTER = re.compile(r"(?:after|from|starting|desde|despues de las?)\s+" + _TIME)
_PARTIAL_CUES = [r"only", r"can do", r"could do", r"can cover", r"could cover", r"can stay", r"part of",
                 r"half", r"first", r"last", r"until", r"till", r"til", r"after", r"from", r"hasta", r"solo",
                 r"desde", r"can work", r"available"]


def _hour(h: str, m: str | None, ampm: str | None, shift: tuple[float, float]) -> float:
    value = int(h) % 12 + (int(m) / 60 if m else 0)
    if ampm and ampm.startswith("p"):
        value += 12
    elif not ampm and value < 8 and shift[0] >= 11:
        value += 12  # "3 to 6" about an afternoon shift means 3pm to 6pm
    return value


def _window(text: str, shift: tuple[float, float]) -> tuple[float, float] | None:
    if m := _RANGE.search(text):
        a = _hour(m[1], m[2], m[3] or m[6], shift)
        b = _hour(m[4], m[5], m[6], shift)
        return (a, b) if a < b else None
    if m := _UNTIL.search(text):
        return (shift[0], _hour(m[1], m[2], m[3], shift))
    if m := _AFTER.search(text):
        return (_hour(m[1], m[2], m[3], shift), shift[1])
    return None


def parse(text: str, shift: tuple[float, float] = (14.0, 18.0)) -> Reply:
    """Classify a reply. `shift` is the offered shift as (start_hour, end_hour) for reading times."""
    t = _norm(text)
    if not t or not re.search(r"[a-z0-9]", t):
        return Reply("accept") if "\U0001f44d" in text else Reply("unclear")
    if "?" in t and _has(t, QUESTION_WORDS) and not _has(t, DECLINE):
        return Reply("question")  # "ok wait what time?" deserves an answer, not a booking
    states_condition = any(re.search(p, t) for p in CONDITION)
    if _has(t, UNSURE) and not _has(t, DECLINE) and not states_condition:
        return Reply("unclear")

    window = _window(t, shift)
    if window and _has(t, _PARTIAL_CUES) and not (window[0] <= shift[0] and window[1] >= shift[1]):
        lo, hi = max(window[0], shift[0]), min(window[1], shift[1])
        if lo < hi:
            return Reply("partial", window=(lo, hi))
        return Reply("decline")  # offered time does not overlap the shift at all

    declines = _has(t, DECLINE)
    accepts = _has(t, ACCEPT)
    m = next((re.search(p, t) for p in CONDITION if re.search(p, t)), None)
    if m and (not declines or accepts):
        return Reply("conditional", condition=m.group(0))
    if declines and not (accepts and re.search(r"\b(no problem|no worries)\b", t)):
        return Reply("decline")
    if _has(t, QUESTION_WORDS) and ("?" in t or re.match(r"(what|where|how|who|which|when|is|does|do|donde)\b", t)):
        return Reply("question")
    if accepts:
        return Reply("accept")
    if "?" in t:
        return Reply("question")
    return Reply("unclear")
