"""Prices an A/B test from a signed quote and checks it against the money left and the deadline.

The quote is free text inside ``ad_limits.reason``. ``parse_regex`` reads the templates seen in the
data; ``Reasoner.extract_quote`` (Sonnet 5.5) reads any other phrasing. Both feed the same exact,
deterministic feasibility check, so dates and dollars never depend on model arithmetic.
"""
from __future__ import annotations

import math
import re
from datetime import date, timedelta
from typing import Any, Dict, List, Optional

MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
          "november", "december"]
WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7}
REQUIRED = ("min_per_arm", "max_per_day", "review_days", "start_date")


def _n(s: str) -> int:
    return WORDS.get(s.lower()) or int(s)


def _date(text: str, as_of: str) -> Optional[str]:
    m = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", text)
    if m:
        return m.group(1)
    m = re.search(r"\b(" + "|".join(MONTHS) + r")\s+(\d{1,2})\b", text, re.I)
    if m:
        y = int(as_of[:4])
        d = date(y, MONTHS.index(m.group(1).lower()) + 1, int(m.group(2)))
        if d.isoformat() < as_of:
            d = d.replace(year=y + 1)
        return d.isoformat()
    return None


def _slot(text: str, name: str, shared: str, as_of: str) -> Dict[str, Any]:
    """Read one slot from its own sentence(s); fall back to the shared text for timing terms."""
    both = text + " " + shared
    s: Dict[str, Any] = {"name": name}
    m = re.search(r"\$(\d+(?:\.\d+)?)\s*(?:for each arm|per arm|for every arm)", text, re.I)
    s["media_usd_per_arm"] = float(m.group(1)) if m else None
    m = re.search(r"costs \$(\d+(?:\.\d+)?) total", text, re.I)
    s["total_usd"] = float(m.group(1)) if m else None
    m = re.search(r"setup[^.$]*\$(\d+(?:\.\d+)?)\s*once|\$(\d+(?:\.\d+)?) one-time", both, re.I)
    s["setup_usd"] = float(next(g for g in m.groups() if g)) if m else (0.0 if re.search(r"no setup charge", both, re.I) else None)
    m = re.search(r"(?:must book|needs?|takes?)\s+(\d+)\b", text, re.I)
    s["min_per_arm"] = int(m.group(1)) if m else None
    m = re.search(r"(\d+)\s+(?:available|approved unique \w+)", text, re.I)
    s["available_per_arm"] = int(m.group(1)) if m else None
    m = re.search(r"(?:(?:assign|deliver)s?\s+(\d+)|(\d+)\s+assigned)\s+per arm\s+(?:per|each)\s+day", text, re.I) or \
        re.search(r"(?:can deliver|delivers)\s+(\d+)\s+per arm", text, re.I)
    s["max_per_day"] = int(next(g for g in m.groups() if g)) if m else None
    m = re.search(r"(\w+)\s+(?:more\s+)?days after delivery", both, re.I)
    try:
        s["review_days"] = _n(m.group(1)) if m else None
    except (ValueError, KeyError):
        s["review_days"] = None
    m = re.search(r"(?:test slot is|begins|start(?:s)?)\s+((?:\d{4}-\d{2}-\d{2})|(?:" + "|".join(MONTHS) + r")\s+\d{1,2})", both, re.I)
    s["start_date"] = _date(m.group(1), as_of) if m else None
    return s


def parse_regex(reason: str, as_of: str) -> List[Dict[str, Any]]:
    """Slots found in a quote's text ([] when the text is not a test quote or is provisional/unusable)."""
    if not re.search(r"\barm\b", reason, re.I) or re.search(r"^Provisional|too late to use", reason.strip(), re.I):
        return []
    if re.search(r"(?:full block price|not a per-arm test fee)", reason, re.I):
        return []
    sents = re.split(r"(?<=[.!?])\s+", reason)
    std = [x for x in sents if re.match(r"(Standard|Accelerated)\b", x.strip())]
    if len(std) >= 2:
        shared = " ".join(x for x in sents if x not in std)
        return [_slot(x, re.match(r"\w+", x.strip()).group(0).lower(), shared, as_of) for x in std]
    return [_slot(reason, "test slot", "", as_of)]


def cost_of(s: Dict[str, Any]) -> Optional[float]:
    setup = s.get("setup_usd") or 0.0
    if s.get("total_usd") is not None:
        return float(s["total_usd"]) + setup
    if s.get("media_usd_per_arm") is not None:
        return 2 * float(s["media_usd_per_arm"]) + setup
    return None


def evaluate(slots: List[Dict[str, Any]], spare: float, deadline: Optional[str]) -> Dict[str, Any]:
    """Exact feasibility of each slot, and the choice among them (largest feasible sample)."""
    rows = []
    for s in slots:
        cost = cost_of(s)
        need, perday, review = s.get("min_per_arm"), s.get("max_per_day"), s.get("review_days")
        start = s.get("start_date")
        row = {"slot": s["name"], "cost_usd": cost, "min_per_arm": need, "available_per_arm": s.get("available_per_arm"),
               "max_per_day": perday, "start_date": start, "review_days": review}
        if need and perday and review is not None and start:
            delivery_days = math.ceil(need / perday)
            row["delivery_days"] = delivery_days
            row["result_date"] = (date.fromisoformat(start) + timedelta(days=delivery_days + review)).isoformat()
        row["supply_ok"] = None if s.get("available_per_arm") is None or not need else s["available_per_arm"] >= need
        row["budget_ok"] = None if cost is None else cost <= spare + 1e-9
        row["deadline_ok"] = None if not deadline or "result_date" not in row else row["result_date"] <= deadline
        row["feasible"] = all(row[k] is not False for k in ("supply_ok", "budget_ok", "deadline_ok")) and cost is not None
        rows.append(row)
    ok = [r for r in rows if r["feasible"]]
    chosen = max(ok, key=lambda r: (r["min_per_arm"] or 0, -(r["cost_usd"] or 0))) if ok else \
        (min(rows, key=lambda r: (sum(r[k] is False for k in ("supply_ok", "budget_ok", "deadline_ok")), r["cost_usd"] or 0)) if rows else None)
    out = {"slots_considered": rows, "chosen": chosen, "feasible": bool(ok)}
    if chosen and not ok:
        fixes = []
        if chosen.get("budget_ok") is False:
            fixes.append(f"about ${chosen['cost_usd'] - spare:,.2f} more budget after rollout")
        if chosen.get("supply_ok") is False:
            fixes.append(f"{chosen['min_per_arm'] - chosen['available_per_arm']} more approved recipients per arm")
        if chosen.get("deadline_ok") is False and deadline:
            late = (date.fromisoformat(chosen["result_date"]) - date.fromisoformat(deadline)).days
            fixes.append(f"a start {late} day{'s' if late != 1 else ''} earlier or a result deadline of {chosen['result_date']}")
        out["what_would_change"] = "; ".join(fixes)
    return out
