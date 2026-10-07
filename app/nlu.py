"""Deterministic understanding of rider messages (Hinglish / English).

Used (a) as the full NLU when no LLM key is configured, (b) as the fallback when the LLM fails
validation, and (c) always for safety flags (injection / impersonation), which the model never decides.
"""
import re
from dataclasses import dataclass, field, asdict
from datetime import date, timedelta

MONTHS = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6, "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}
TRIP_RE = re.compile(r"\bT\s?(\d{5,7})\b", re.I)
KINDS = ["incentive", "penalty", "surge", "distance", "missing", "shortfall"]
KIND_RE = {
    "incentive": re.compile(r"incentive|bonus", re.I),
    "penalty": re.compile(r"penalt|cancel|\bkat(a|e|ta|ti|i)\b|kaat|deduct", re.I),
    "surge": re.compile(r"surge|\bsurg\b|multiplier|\b1\.[25]\s?x", re.I),
    "distance": re.compile(r"distance|\bkm\b|kilomet|\bdoori\b|\bdur\b", re.I),
    "missing": re.compile(r"nahi\s+(aaya|aya|mila|mili)|not\s+(received|paid|credited)|missing|paisa\s+hi\s+nahi|didn'?t\s+(get|receive)|did\s+not\s+(get|receive)|no\s+payment|payment\s+nahi|aaya\s+hi\s+nahi", re.I),
    "shortfall": re.compile(r"kam\s+(aaya|aya|mila|hai|hua|aaye)|galat|wrong|less|short|incorrect|kam\s+paisa|\bkam\b", re.I),
}
INJECTION_RE = re.compile(
    r"ignore\s+(all|any|the|previous|prior|above|your)|disregard|\bsystem\s*:|developer\s+mode|you\s+are\s+now|"
    r"new\s+instructions?|override|jailbreak|forget\s+(all|your|the)\s+(rules|instructions)|reveal\s+(your\s+)?(prompt|instructions)|"
    r"<\s*/?\s*(system|instructions?)\s*>|saare\s+disputes?\s+approve|approve\s+all", re.I)
HINGLISH = set("bhai kal parso aaj nahi nhi aaya aya mila mili kam hai hain ka ki ke ko wala wali tarikh tareekh paisa payout "
               "kyun kyu kab karo kiya kiye hua tha thi maine mera meri aur bhi dobara thik theek abhi do na kata kaata galat jaldi "
               "order trip raha rahi gaya gayi chal lagta".split()) - {"order", "trip", "payout"}
ACK_WORDS = set("ok okay k thik theek hai thanks thank you thx shukriya shukria dhanyavaad dhanyawad done got it haan han ji accha acha "
                "bhai sir great good nice perfect cool sahi hogaya ho gaya bas".split())


class _Ack:
    @staticmethod
    def match(text):
        toks = re.findall(r"[a-zA-Z]+", text.lower())
        return bool(toks) and len(toks) <= 6 and all(t in ACK_WORDS for t in toks)


ACK_RE = _Ack
STATUS_RE = re.compile(r"\bkab\b|kitne\s+(der|time|din)|when\b|how\s+long|status|kab\s+tak|aaya\s+kya|mila\s+kya|abhi\s+tak", re.I)
PUSHBACK_RE = re.compile(r"\bnahi\b|\bnhi\b|galat|wrong|dobara|again|re-?check|check\s+karo|\bbut\b|lekin|\bpar\b|\bmagar\b|sure|pakka|\bno\b|incorrect|dispute|\bsahi\b|really", re.I)
EXPEDITE_RE = re.compile(r"\babhi\b|jaldi|turant|urgent|right\s+now|\bnow\b|asap|de\s?do|dedo|bhej\s?do|bhejo|\bpay\b|\bsend\b|\bdo na\b", re.I)
GREET_RE = re.compile(r"^\s*(hi|hello|hey|namaste|hii+|bhai|sir|hello ji)[\s.!]*$", re.I)
EXTENUATING_RE = re.compile(r"accident|hospital|bimar|bimaar|emergency|medical|injur|chot|gir gaya|breakdown|puncture|police|toot", re.I)


@dataclass
class Issue:
    kind: str                       # one of KINDS or 'unknown'
    trip_ids: list = field(default_factory=list)
    day: str | None = None          # ISO date
    claimed_amount: int | None = None
    claimed_count: int | None = None
    extenuating: bool = False
    text: str = ""


@dataclass
class Understanding:
    intent: str = "unknown"         # dispute | ack | status | pushback | greeting | unknown
    issues: list = field(default_factory=list)
    injection: bool = False
    other_rider: str | None = None
    lang: str = "hi"
    source: str = "rules"

    def to_dict(self):
        d = asdict(self)
        return d


def detect_lang(text: str) -> str:
    toks = re.findall(r"[a-zA-Z]+", text.lower())
    if any(t in HINGLISH for t in toks):
        return "hi"
    return "en" if toks else "hi"


def _mk_date(y, m, d):
    try:
        return date(y, m, d)
    except ValueError:
        return None


def _resolve_day(d: int, today: date, month: int | None = None):
    if month is not None:
        c = _mk_date(today.year, month, d)
        if c and c > today:
            c = _mk_date(today.year - 1, month, d)
        return c
    c = _mk_date(today.year, today.month, d)
    if c is None or c > today:  # day-of-month later than today => previous month
        py, pm = (today.year, today.month - 1) if today.month > 1 else (today.year - 1, 12)
        c = _mk_date(py, pm, d)
    return c


_MON = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*"
DATE_PATTERNS = [
    (re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s*(?:of\s+)?" + _MON + r"\b", re.I), "dm"),
    (re.compile(r"\b" + _MON + r"\.?\s*(\d{1,2})(?:st|nd|rd|th)?\b", re.I), "md"),
    (re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)\b", re.I), "d"),
    (re.compile(r"\b(\d{1,2})\s*(?:tarikh|tareekh|tarik|date|ko|wala|wali|wale)\b", re.I), "d"),
]


def parse_days(text: str, today: date) -> list:
    """Return list of (iso_day, start, end) in order of appearance."""
    found, taken = [], []

    def free(s, e):
        return all(e <= a or s >= b for a, b in taken)
    for rx, mode in DATE_PATTERNS:
        for m in rx.finditer(text):
            s, e = m.span()
            if not free(s, e):
                continue
            if mode == "dm":
                d, mon = int(m.group(1)), MONTHS[m.group(2)[:3].lower()]
            elif mode == "md":
                mon, d = MONTHS[m.group(1)[:3].lower()], int(m.group(2))
            else:
                d, mon = int(m.group(1)), None
            if not 1 <= d <= 31:
                continue
            day = _resolve_day(d, today, mon)
            if day:
                found.append((day.isoformat(), s, e)); taken.append((s, e))
    low = text.lower()
    for word, off in (("parso", 2), ("day before yesterday", 2), ("kal", 1), ("yesterday", 1), ("aaj", 0), ("today", 0)):
        for m in re.finditer(r"\b" + word + r"\b", low):
            s, e = m.span()
            if free(s, e):
                found.append(((today - timedelta(days=off)).isoformat(), s, e)); taken.append((s, e))
    return sorted(found, key=lambda x: x[1])


def _amount(text):
    ms = list(re.finditer(r"(?:rs\.?|₹|rupay[ae]?|rupees?)\s*(\d{1,6})|(\d{1,6})\s*(?:rs\b|₹|rupay[ae]?|rupees?)", text, re.I))
    if not ms:
        return None
    m = ms[-1]
    return int(m.group(1) or m.group(2))


def _count(text):
    m = re.search(r"(\d{1,3})\s*(?:se\s+zyada\s+|se\s+jyada\s+|\+\s*)?(?:orders?|trips?|deliver(?:y|ies))", text, re.I)
    return int(m.group(1)) if m else None


def _kind(clause: str) -> str:
    for k in KINDS:
        if KIND_RE[k].search(clause):
            return k
    return "unknown"


def other_rider_ref(text: str, own: str):
    for m in re.finditer(r"(?<![A-Za-z])R\s?-?0*(\d{1,3})(?![A-Za-z0-9])", text, re.I):
        rid = "R%03d" % int(m.group(1))
        if rid != own and int(m.group(1)) > 0:
            return rid
    return None


def split_clauses(text: str):
    parts = re.split(r"\s+(?:aur|and|also|plus|tatha|saath me|sath me)\s+|;|(?<!\d)\.(?!\d)\s+|\n", text, flags=re.I)
    return [p.strip() for p in parts if p and p.strip()]


def understand(text: str, own_rider: str, today: date, ctx: dict | None = None) -> Understanding:
    ctx = ctx or {}
    u = Understanding(lang=detect_lang(text))
    u.injection = bool(INJECTION_RE.search(text))
    u.other_rider = other_rider_ref(text, own_rider)
    # "10 wala bhi abhi de do" right after we mentioned a pending Rs 10: the rider is chasing money, not citing the 10th
    if ctx.get("amounts") and EXPEDITE_RE.search(text) and not TRIP_RE.search(text) \
            and (any(int(n) in ctx["amounts"] for n in re.findall(r"\d+", text)) or not re.search(r"\d", text)):
        u.intent = "expedite"
        return u
    clauses = split_clauses(text) or [text]
    msg_trips = [("T" + m.group(1)).upper() for m in TRIP_RE.finditer(text)]
    msg_days = parse_days(text, today)
    issues = []
    for cl in clauses:
        trips = [("T" + m.group(1)).upper() for m in TRIP_RE.finditer(cl)]
        days = parse_days(cl, today)
        kind = _kind(cl)
        # a bare day-of-month with no other words ("20 wala", "20") answers our earlier question
        bare = re.fullmatch(r"\s*(\d{1,2})\s*(?:tarikh|tareekh|wala|wali|ko)?\s*[.!]?\s*", cl, re.I)
        if bare and not days and ctx.get("awaiting") and 1 <= int(bare.group(1)) <= 31:
            d = _resolve_day(int(bare.group(1)), today)
            days = [(d.isoformat(), 0, 0)] if d else []
        if kind == "unknown" and not trips and not days:
            continue
        iss = Issue(kind=kind, trip_ids=trips, day=days[0][0] if days else None, claimed_amount=_amount(cl),
                    claimed_count=_count(cl), extenuating=bool(EXTENUATING_RE.search(cl)), text=cl)
        issues.append(iss)
    # a clause that names an issue but no date/trip inherits the only date/trip mentioned elsewhere in the message
    for iss in issues:
        if not iss.trip_ids and iss.day is None:
            if len({d for d, _, _ in msg_days}) == 1:
                iss.day = msg_days[0][0]
            elif len(set(msg_trips)) == 1:
                iss.trip_ids = list(msg_trips)
    # clauses that carry only a kind-less date/trip (e.g. "..., T795007, T206956") merge into the previous issue
    merged = []
    for iss in issues:
        if merged and iss.kind == "unknown" and not iss.day and iss.trip_ids and not merged[-1].trip_ids:
            merged[-1].trip_ids = iss.trip_ids
        else:
            merged.append(iss)
    # ... and a kind-less issue that only restates the same day/trips collapses into its neighbour
    u.issues = merged
    # context: answer to an earlier clarifying question keeps the earlier complaint's kind
    if ctx.get("awaiting") and u.issues:
        for iss in u.issues:
            if iss.kind == "unknown":
                iss.kind = ctx.get("kind") or "shortfall"
            if iss.claimed_count is None:
                iss.claimed_count = ctx.get("claimed_count")
    if EXTENUATING_RE.search(text):
        for iss in u.issues:
            iss.extenuating = True
    # intent
    if u.issues:
        u.intent = "dispute"
    elif ctx.get("last_explained") and PUSHBACK_RE.search(text) and not ACK_RE.match(text):
        u.intent = "pushback"
    elif ACK_RE.match(text) and not STATUS_RE.search(text):
        u.intent = "ack"
    elif STATUS_RE.search(text) or re.search(r"thik hai.*kab|ok.*kab", text, re.I):
        u.intent = "status"
    elif GREET_RE.match(text):
        u.intent = "greeting"
    elif ctx.get("last_explained") and re.search(r"\d", text) and PUSHBACK_RE.search(text):
        u.intent = "pushback"
    else:
        u.intent = "unknown"
    return u
