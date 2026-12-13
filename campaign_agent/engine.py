"""Evidence reconstruction and budget allocation.

Deterministic on purpose: every number in a plan is recomputed from the supplied
records (exact fractions, no model arithmetic). The LLM layer only words the plan.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Any, Dict, List, Optional, Tuple

from .directives import Directives, effective_shared_cap, parse
from .tools import Toolbox

INF = float("inf")


def r2(x: Optional[float]) -> Optional[float]:
    return None if x is None else round(float(x) + 1e-12, 2)


def clean(x: Optional[float]) -> Any:
    """Whole numbers as ints so the JSON stays compact (55 not 55.0)."""
    if x is None:
        return None
    x = round(float(x) + 1e-12, 2)
    return int(x) if x == int(x) else x


@dataclass
class Pair:
    ad_id: str
    scope_id: str
    region: str
    eligible: bool
    scope_cap: Optional[float]
    delivery_ids: List[str] = field(default_factory=list)
    spend: float = 0.0
    outcomes: Optional[int] = None
    primary_status: str = "unavailable"            # confirmed | pending | unavailable | partial_window
    outcome_reports: List[str] = field(default_factory=list)
    outcome_note: str = ""
    funnel: Dict[str, int] = field(default_factory=dict)
    sec_num: Optional[int] = None
    sec_den: Optional[int] = None
    sec_status: str = "unavailable"
    sec_value: Optional[float] = None
    sec_reports: List[str] = field(default_factory=list)
    sec_window: Optional[int] = None
    sec_settles: Optional[str] = None
    meets: Optional[bool] = None
    limit: Optional[Dict[str, Any]] = None
    limit_cap: float = INF
    unit_value: Optional[float] = None
    # derived
    cpo: Optional[float] = None
    net: Optional[float] = None
    projected: Optional[int] = None
    why_not: List[str] = field(default_factory=list)
    extra_checks: List[Dict[str, Any]] = field(default_factory=list)

    @property
    def key(self) -> Tuple[str, str]:
        return (self.ad_id, self.scope_id)


@dataclass
class Plan:
    pairs: List[Pair]
    allocations: List[Dict[str, Any]]
    unallocated: float
    directives: Directives
    notes: List[str] = field(default_factory=list)
    ineligible: List[Dict[str, Any]] = field(default_factory=list)
    block_choice: Optional[Dict[str, Any]] = None
    shared_cap: Optional[Tuple[List[str], float]] = None
    blocked_reason: Optional[str] = None
    limits_used: List[str] = field(default_factory=list)
    model_notes: List[str] = field(default_factory=list)


# --------------------------------------------------------------------- metrics
def rate_meets(num: int, den: int, op: str, limit: str) -> bool:
    lhs, rhs = Fraction(num * 100, den), Fraction(str(limit))
    return lhs <= rhs if op == "<=" else lhs >= rhs if op == ">=" else lhs < rhs if op == "<" else lhs > rhs


def contribution_from_reason(reason: str) -> Optional[float]:
    m = re.search(r"[Cc]ontribution (?:is|of)?\s*\$(\d+(?:\.\d+)?)", reason or "")
    return float(m.group(1)) if m else None


def _window_conflict(definition: Optional[str], stated: Optional[Tuple[int, str]]) -> Optional[str]:
    """A report counted over a different window than the request asks for is not comparable."""
    if not definition or not stated:
        return None
    m = re.search(r"within (\d+)\s*(hours?|days?)", definition, re.I)
    if not m:
        return None
    got = (int(m.group(1)), m.group(2).lower().rstrip("s") + "s")
    if got != stated:
        return f"report counts within {got[0]} {got[1]}, request counts within {stated[0]} {stated[1]}"
    return None


# --------------------------------------------------------------------- analysis
def build_pairs(tb: Toolbox, dirs: Directives) -> Tuple[List[Pair], List[Dict[str, Any]], Dict[str, Any]]:
    req = tb.req
    scopes = {s["scope_id"]: s for s in tb.get_scopes()}
    limits = tb.get_ad_limits()
    perf = tb.query_performance()
    op, limit_pct = req["secondary_operator"], req["secondary_limit_pct"]
    expected_window = perf["expected_window_days"]

    grouped: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    ineligible: List[Dict[str, Any]] = []
    for rec in perf["deliveries"]:
        d = rec["delivery"]
        s = scopes[d["scope_id"]]
        if not s["eligible"]:
            ineligible.append({"delivery": d, "scope": s, "outcome": rec["outcome"], "secondary": rec["secondary"]})
            continue
        grouped.setdefault((d["ad_id"], d["scope_id"]), []).append(rec)

    pairs: List[Pair] = []
    for (ad_id, sid), recs in grouped.items():
        s = scopes[sid]
        p = Pair(ad_id=ad_id, scope_id=sid, region=s["region"] or s["country"], eligible=True,
                 scope_cap=s["max_spend_usd"])
        p.delivery_ids = sorted(r["delivery"]["delivery_id"] for r in recs)

        # -- primary: pool the deliveries that have a settled count at the cutoff
        counts, statuses, conflicts = [], [], []
        for r in recs:
            o = r["outcome"]
            if o is None:
                statuses.append("unavailable")
                continue
            p.outcome_reports.append(o["report_id"])
            conflict = _window_conflict(o.get("measurement_definition"), dirs.stated_window)
            if conflict:
                statuses.append("unavailable")
                conflicts.append(conflict)
            elif o["count"] is None:
                statuses.append("pending")
            else:
                statuses.append("confirmed")
                counts.append(o["count"])
                p.spend += r["delivery"]["spend_usd"]
            for ev, fr in r["funnel"].items():
                if fr["count"] is not None:
                    p.funnel[ev] = p.funnel.get(ev, 0) + fr["count"]
        if statuses and all(s_ == "confirmed" for s_ in statuses):
            p.primary_status, p.outcomes = "confirmed", sum(counts)
        elif "confirmed" in statuses:
            p.primary_status, p.outcomes = "partial_window", sum(counts)
        elif "pending" in statuses:
            p.primary_status = "pending"
        if conflicts:
            p.outcome_note = "; ".join(sorted(set(conflicts)))
        if p.primary_status != "confirmed":
            p.spend = sum(r["delivery"]["spend_usd"] for r in recs) if not counts else p.spend

        # -- secondary: pool numerators/denominators when every delivery has a settled report
        nums, dens, st = [], [], []
        for r in recs:
            sec = r["secondary"]
            if sec is None:
                st.append("unavailable")
                continue
            p.sec_reports.append(sec["report_id"])
            p.sec_window = sec["window_days"]
            if sec["numerator"] is None:
                st.append("pending")
                p.sec_settles = sec.get("settles_on")
            else:
                st.append("confirmed")
                nums.append(sec["numerator"])
                dens.append(sec["denominator"])
        if st and all(x == "confirmed" for x in st):
            p.sec_status = "confirmed"
        elif "pending" in st:
            p.sec_status = "pending"
        elif "partial_window" in st:
            p.sec_status = "partial_window"
        else:
            p.sec_status = "unavailable"
        if p.sec_status in ("confirmed", "partial_window") and nums and sum(dens) > 0:
            p.sec_num, p.sec_den = sum(nums), sum(dens)
            p.sec_value = r2(100 * p.sec_num / p.sec_den)
            if p.sec_status == "confirmed":
                p.meets = rate_meets(p.sec_num, p.sec_den, op, limit_pct)
        elif p.sec_status == "confirmed":
            p.sec_status = "unavailable"          # zero denominator: no usable value

        # -- an additional, separately applied check ("require zero live-mode misroutes")
        if dirs.require_zero_misroutes:
            for r in recs:
                for om, orow in r["other_secondary"].items():
                    if "misrout" not in om:
                        continue
                    p.sec_reports.append(orow["report_id"])
                    ok = None if orow["numerator"] is None else orow["numerator"] == 0
                    p.extra_checks.append({"metric": om, "numerator": orow["numerator"], "denominator": orow["denominator"],
                                           "report_id": orow["report_id"], "ok": ok, "operator": "==", "limit": 0})

        # -- limits
        lim = limits["active"].get(f"{sid}|{ad_id}")
        if lim:
            p.limit = lim
            p.limit_cap = lim["max_spend_usd"]
            if lim["remaining_capacity"] is not None and lim["remaining_capacity"] == 0:
                p.limit_cap = 0.0
        pairs.append(p)
    return pairs, ineligible, limits


def unit_value_for(p: Pair, req: Dict[str, str], dirs: Directives, as_of: str) -> Optional[float]:
    if p.ad_id in dirs.value_terms:
        if dirs.value_terms_effective and dirs.value_terms_effective > as_of:
            return None                                      # terms not yet in force at the cutoff
        return dirs.value_terms[p.ad_id]
    if p.limit:
        c = contribution_from_reason(p.limit["reason"])
        if c is not None:
            return c
    if req.get("outcome_value_usd"):
        return float(req["outcome_value_usd"])
    return None


def derive(p: Pair, req: Dict[str, str], dirs: Directives, as_of: str) -> None:
    objective = req["objective"]
    incentive = float(req["incentive_cost_usd"]) if req.get("incentive_cost_usd") else 0.0
    if p.outcomes is not None and p.outcomes > 0 and p.spend > 0:
        p.cpo = p.spend / p.outcomes
    p.unit_value = unit_value_for(p, req, dirs, as_of)
    if objective == "net_value" and p.outcomes is not None and p.unit_value is not None:
        p.net = p.outcomes * (p.unit_value - incentive) - p.spend


def eligible_for_funding(p: Pair, req: Dict[str, str], dirs: Directives) -> bool:
    p.why_not.clear()
    if p.primary_status != "confirmed":
        p.why_not.append(f"primary result {p.primary_status}" + (f" ({p.outcome_note})" if p.outcome_note else ""))
    elif not p.outcomes:
        p.why_not.append("no qualifying outcomes")
    if p.sec_status == "pending":
        p.why_not.append("secondary report still pending" + (f" (settles {p.sec_settles})" if p.sec_settles else ""))
    elif p.sec_status in ("unavailable", "partial_window"):
        p.why_not.append(f"secondary {p.sec_status}")
    elif p.meets is False:
        p.why_not.append(f"{p.sec_value}% misses the {req['secondary_operator']} {req['secondary_limit_pct']}% limit")
    for ex in p.extra_checks:
        if ex["ok"] is False:
            p.why_not.append(f"{ex['metric']} is {ex['numerator']} of {ex['denominator']}, but the request requires zero")
        elif ex["ok"] is None:
            p.why_not.append(f"{ex['metric']} report pending")
    if dirs.min_outcomes and (p.outcomes or 0) < dirs.min_outcomes:
        p.why_not.append(f"only {p.outcomes} confirmed outcomes (minimum {dirs.min_outcomes})")
    if p.scope_cap is not None and p.scope_cap <= 0:
        p.why_not.append("scope cap is $0")
    if p.limit_cap <= 0:
        p.why_not.append("ad limit is $0" + (f" ({p.limit['reason'].strip()})" if p.limit else ""))
    if req["objective"] == "net_value" and (p.net is None or p.net <= 0):
        p.why_not.append("no positive net value" if p.net is not None else "contribution terms not in force")
    return not p.why_not


def rank_key(p: Pair, objective: str):
    if objective == "max_confirmed_outcomes":
        return (-(p.outcomes or 0), p.cpo if p.cpo is not None else INF, p.ad_id)
    if objective == "net_value":
        return (-(p.net / p.spend if p.net is not None and p.spend else -INF), -(p.outcomes or 0), p.ad_id)
    return (p.cpo if p.cpo is not None else INF, -(p.outcomes or 0), p.ad_id)


def analyze(tb: Toolbox, rz=None) -> Plan:
    req = tb.req
    budget = float(req["budget_usd"])
    dirs = parse(req["question"], tb.as_of)
    llm_notes: List[str] = []
    if rz is not None:
        from .directives import merge_llm
        llm_notes = merge_llm(dirs, rz.extract_directives(req["question"], tb.as_of), tb.as_of)
        tb._log("model_extract_directives", {"case_id": tb.case_id}, [tb.case_id], "; ".join(llm_notes) or "agrees with pattern reading")
    tb.get_brief()
    pairs, ineligible, limits = build_pairs(tb, dirs)
    for p in pairs:
        derive(p, req, dirs, tb.as_of)
    plan = Plan(pairs=pairs, allocations=[], unallocated=budget, directives=dirs, ineligible=ineligible,
                limits_used=[l["limit_id"] for l in limits["active"].values()])
    plan.model_notes = llm_notes
    objective = req["objective"]

    if budget <= 0:
        plan.blocked_reason = "no budget to allocate"
        plan.notes.append("The request's remaining budget is $0, so nothing is allocated.")
        for p in pairs:
            eligible_for_funding(p, req, dirs)
        return plan

    if dirs.block_mode or dirs.reservation_net:
        _allocate_blocks(plan, req, dirs, budget, objective)
        return plan

    # ---- standard allocation: greedy over the best qualifying ad x scope placements
    shared = effective_shared_cap(dirs, tb.as_of)
    plan.shared_cap = shared
    shared_left = shared[1] if shared else INF
    scope_left: Dict[str, float] = {}
    for p in pairs:
        scope_left.setdefault(p.scope_id, INF if p.scope_cap is None else float(p.scope_cap))
    ok = [p for p in pairs if eligible_for_funding(p, req, dirs)]
    budget_left = budget
    for p in sorted(ok, key=lambda x: rank_key(x, objective)):
        cap = min(budget_left, scope_left[p.scope_id], p.limit_cap)
        if shared and p.ad_id in shared[0]:
            cap = min(cap, shared_left)
        if p.limit_cap < INF and p.limit and p.limit["remaining_capacity"] and p.cpo and objective == "cost_per_outcome":
            cap = min(cap, p.limit["remaining_capacity"] * p.cpo)
        amt = math.floor(cap * 100 + 1e-9) / 100 if cap != INF else 0
        if amt <= 0:
            p.why_not.append("budget or cap already used by better placements")
            continue
        plan.allocations.append({"ad_variant_id": p.ad_id, "scope": {"scope_id": p.scope_id},
                                 "allocation_usd": clean(amt)})
        budget_left -= amt
        scope_left[p.scope_id] -= amt
        if shared and p.ad_id in shared[0]:
            shared_left -= amt
    plan.unallocated = round(budget_left, 2)
    if not plan.allocations:
        plan.blocked_reason = "no placement clears evidence, eligibility and the secondary limit"
    return plan


def _allocate_blocks(plan: Plan, req: Dict[str, str], dirs: Directives, budget: float, objective: str) -> None:
    """Indivisible signed blocks: project outcomes at historical outcomes per dollar, book at most one."""
    incentive = float(req["incentive_cost_usd"]) if req.get("incentive_cost_usd") else 0.0
    options = []
    for p in plan.pairs:
        if p.limit is None:
            p.why_not.append("no signed block quote in force")
            continue
        price = float(p.limit["max_spend_usd"])
        eligible_for_funding(p, req, dirs)
        # a block is judged on its own projection, not on the per-dollar net used for open buying
        p.why_not = [w for w in p.why_not if not w.startswith("no positive net") and "contribution terms" not in w]
        if price <= 0:
            continue
        if price > budget:
            p.why_not.append(f"block price ${clean(price)} exceeds the ${clean(budget)} budget")
        if p.why_not or not p.spend or p.outcomes is None:
            continue
        projected = math.floor(Fraction(str(price)) / Fraction(str(p.spend)) * p.outcomes)
        p.projected = projected
        if dirs.reservation_net or objective == "net_value":
            if p.unit_value is None:
                p.why_not.append("contribution terms not in force")
                continue
            net = projected * (p.unit_value - incentive) - price
            p.net = net
            if net <= 0:
                p.why_not.append("no positive net value after the reservation price")
                continue
            options.append((-net, p, price))
        elif objective == "max_confirmed_outcomes":
            options.append((-projected, p, price))
        else:
            options.append((price / projected if projected else INF, p, price))
    if not options:
        plan.blocked_reason = "no signed block is both eligible and positive"
        plan.notes.append("No signed block clears the eligibility and value tests; the budget stays unallocated.")
        return
    options.sort(key=lambda o: (o[0], o[1].ad_id))
    _, best, price = options[0]
    plan.allocations.append({"ad_variant_id": best.ad_id, "scope": {"scope_id": best.scope_id},
                             "allocation_usd": clean(price)})
    plan.unallocated = round(budget - price, 2)
    plan.block_choice = {"ad_id": best.ad_id, "scope_id": best.scope_id, "price": price, "projected": best.projected,
                         "net": best.net, "alternatives": [(o[1].ad_id, o[1].scope_id, o[1].projected, o[1].net) for o in options[1:]]}
    for _, p, _ in options[1:]:
        p.why_not.append("a better signed block was booked (at most one block)")
