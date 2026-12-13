"""Structured directives read from a request's free text.

Requests embed rules the CSV columns do not carry: a minimum number of confirmed outcomes,
per-ad contribution terms, shared caps, indivisible blocks, and test prices. This module
turns those sentences into a small typed object. When ``ANTHROPIC_API_KEY`` is set the LLM
layer (see ``llm.py``) can cross-check the result, but the parser alone is sufficient and
is what the committed run uses.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

_MONEY = r"\$\s?(\d+(?:,\d{3})*(?:\.\d+)?)"


def _f(s: str) -> float:
    return float(s.replace(",", ""))


@dataclass
class Directives:
    min_outcomes: Optional[int] = None
    value_terms: Dict[str, float] = field(default_factory=dict)       # ad_id -> $ per qualifying unit
    value_terms_effective: Optional[str] = None
    shared_caps: List[Tuple[List[str], float, str]] = field(default_factory=list)  # (ads, cap, effective_on)
    shared_cap_ads: List[str] = field(default_factory=list)
    block_mode: bool = False
    reservation_net: bool = False
    per_arm_min_usd: Optional[float] = None
    one_time_fees: List[Tuple[str, float]] = field(default_factory=list)
    wants_test: bool = False
    wants_creative: bool = False
    wants_brief: bool = False
    wants_peer: bool = False
    conditional_test_ad: Optional[str] = None
    draft_question: Optional[str] = None
    reference_delivery: Optional[str] = None
    stated_window: Optional[Tuple[int, str]] = None                  # (n, "hours"|"days")
    review_date_mentioned: bool = False
    require_zero_misroutes: bool = False
    stated_deadline: Optional[str] = None
    asks: List[str] = field(default_factory=list)


def parse(question: str, as_of: str) -> Directives:
    q = question
    d = Directives()

    m = re.search(r"at least (\d+) confirmed outcomes", q, re.I)
    if m:
        d.min_outcomes = int(m.group(1))

    # per-ad contribution terms: "$22 per qualifying unit for ad_09 and $25 for ad_11"
    m = re.search(r"terms[^.]*?effective on (\d{4}-\d{2}-\d{2})[^.]*?are ([^.]*?(?:ad_\d+)[^.]*)\.", q, re.I)
    if m:
        d.value_terms_effective = m.group(1)
        for amt, ad in re.findall(_MONEY + r"(?: per qualifying \w+)? for (ad_\d+)", m.group(2)):
            d.value_terms[ad] = _f(amt)

    # shared cap across ads, with dated revisions: use the latest one already in force
    m = re.search(r"shared cap covers (ad_\d+) and (ad_\d+) together", q, re.I)
    if m:
        ads = [m.group(1), m.group(2)]
        d.shared_cap_ads = ads
        for eff, amt in re.findall(r"shared cap published and effective on (\d{4}-\d{2}-\d{2}) (?:was|is) " + _MONEY, q, re.I):
            d.shared_caps.append((ads, _f(amt), eff))

    d.require_zero_misroutes = bool(re.search(r"require zero [a-z\- ]*misroutes?", q, re.I))
    d.block_mode = bool(re.search(r"no partial blocks|indivisible", q, re.I))
    d.reservation_net = bool(re.search(r"reservations are full-budget alternatives", q, re.I))

    m = re.search(_MONEY + r" of media (?:for|per) (?:each |both )?arm", q, re.I) or \
        re.search(r"at least " + _MONEY + r" of media per arm", q, re.I) or \
        re.search(_MONEY + r" per arm", q, re.I)
    if m:
        d.per_arm_min_usd = _f(m.group(1))
    for label, amt in re.findall(r"(one-time [a-z ]+?|setup|production|creative production|design) fee of " + _MONEY, q, re.I):
        d.one_time_fees.append((label.strip(), _f(amt)))
    for amt, label in re.findall(_MONEY + r" (one-time [a-z ]+|setup fee|production fee)", q, re.I):
        d.one_time_fees.append((label.strip(), _f(amt)))

    d.wants_test = bool(re.search(r"\b(a/b|test|experiment|comparison|compare)\b", q, re.I))
    d.wants_creative = bool(re.search(r"timestamp|image detail|line of copy|creative|brief|edit|opening|headline", q, re.I))
    d.wants_brief = bool(re.search(r"\bbrief\b|new (still-image |video )?(ad|creative)", q, re.I))
    d.wants_peer = bool(re.search(r"peer|competitor|benchmark|Ford Pro|Meesho|Dunkin|Gong cha|reference extract", q, re.I))

    m = re.search(r"follow-up creative test for (ad_\d+) only if the current cohort has a settled count of zero", q, re.I)
    if m:
        d.conditional_test_ad = m.group(1)
    m = re.search(r"draft creative question is [‘'\"](.+?)[’'\"]\s", q + " ")
    if m:
        d.draft_question = m.group(1)
    m = re.search(r"(delivery_\d+) as the reference extract", q)
    if m:
        d.reference_delivery = m.group(1)
    m = re.search(r"within (\d+|seven|three|two|forty-eight)\s*(hours?|days?)", q, re.I)
    if m:
        words = {"seven": 7, "three": 3, "two": 2, "forty-eight": 48}
        n = int(m.group(1)) if m.group(1).isdigit() else words[m.group(1).lower()]
        d.stated_window = (n, m.group(2).lower().rstrip("s") + "s")
    d.review_date_mentioned = bool(re.search(r"review date|before the (?:next )?(?:review|flight|deadline)|by (?:the )?(?:review|deadline)", q, re.I))

    months = ["january","february","march","april","may","june","july","august","september","october","november","december"]
    m = re.search(r"\b(" + "|".join(months) + r")\s+(\d{1,2})\b", q, re.I)
    if m:
        year = int(as_of[:4])
        mm = months.index(m.group(1).lower()) + 1
        cand = f"{year:04d}-{mm:02d}-{int(m.group(2)):02d}"
        if cand < as_of:
            cand = f"{year + 1:04d}-{mm:02d}-{int(m.group(2)):02d}"
        d.stated_deadline = cand
    ask_patterns = {
        "per_100": r"per \$100",
        "cushion": r"cushion|percentage-point|percentage point",
        "stress_plus_one": r"one (?:additional|more|extra)|second (?:substitution|failure)|if one (?:of the )?(?:currently )?(?:credited|verified)[^.]*(?:reversed|failed)|one credited order were reversed|counting one additional",
        "tolerable": r"largest number of [a-z ]+ (?:orders|failures|returns)[^.]*tolerate",
        "funnel_share": r"share of [^.]*(?:starts|installs|sessions)[^.]*reached",
        "attendance": r"attendance rate",
        "net_per_dollar": r"net contribution per dollar",
        "gap_pp": r"percentage-point gap",
    }
    for key, pat in ask_patterns.items():
        if re.search(pat, q, re.I):
            d.asks.append(key)
    return d


def effective_shared_cap(d: Directives, as_of: str) -> Optional[Tuple[List[str], float]]:
    """Latest shared cap whose effective date is on or before ``as_of``."""
    live = [c for c in d.shared_caps if c[2] <= as_of]
    if not live:
        return None
    ads, cap, _ = max(live, key=lambda c: c[2])
    return ads, cap


def merge_llm(d: Directives, out: Optional[Dict], as_of: str) -> List[str]:
    """Cross-check the regex reading of the request against the model's. Returns human-readable notes.

    The model may only *fill gaps* (a value the patterns missed that is grounded in the request text);
    where both read a value and disagree, the regex value stands and the disagreement is recorded.
    """
    notes: List[str] = []
    if not out:
        return notes

    def fill(attr: str, val, label: str):
        cur = getattr(d, attr)
        if val is None:
            return
        if cur is None:
            setattr(d, attr, val)
            notes.append(f"model filled {label}={val} (patterns had no value)")
        elif cur != val:
            notes.append(f"model/pattern disagree on {label}: model={val}, pattern={cur}; pattern kept")

    fill("min_outcomes", out.get("min_outcomes"), "min_outcomes")
    fill("per_arm_min_usd", out.get("per_arm_media_usd"), "per_arm_media_usd")
    dl = out.get("result_deadline")
    if isinstance(dl, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", dl):
        fill("stated_deadline", dl, "result_deadline")
    fees = out.get("one_time_fees_usd")
    if fees and not d.one_time_fees:
        d.one_time_fees.append(("fees", float(fees)))
        notes.append(f"model filled one_time_fees={fees}")
    for key, attr in (("asks_for_test", "wants_test"), ("asks_for_creative_brief", "wants_brief"), ("uses_peer_reference", "wants_peer")):
        if out.get(key) is True and not getattr(d, attr):
            setattr(d, attr, True)
            notes.append(f"model set {attr}=True")
    return notes
