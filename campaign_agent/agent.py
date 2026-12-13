"""One request in, one plan row (and its tool trace) out."""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional, Tuple

from .data import Dataset
from .engine import analyze, clean
from .llm import Reasoner
from . import report
from .tools import Toolbox

COLUMNS = ["case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
           "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale"]


def dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def run_case(ds: Dataset, case_id: str, rz: Optional[Reasoner] = None) -> Tuple[Dict[str, str], Dict[str, Any]]:
    tb = Toolbox(ds, case_id)
    plan = analyze(tb, rz)                               # brief, scopes, limits, performance (+ model cross-check of the request)
    metrics = report.metrics_json(plan, tb.req)
    comps, comp_sources = report.analyze_comparisons(tb, plan)
    creatives, creative_sources, ctx = report.creative_recs(tb, plan, rz)
    proposed = report.proposed_test(tb, plan, ctx, rz)
    if ctx.get("quote_id"):
        creative_sources.append(ctx["quote_id"])
    comparisons = comps + ([proposed] if proposed else [])
    refs = report.evidence_refs(tb, plan, comp_sources, creative_sources, comps)
    text = report.rationale(tb, plan, comps, proposed, ctx)
    if rz is not None:
        facts = dumps({"allocations": plan.allocations, "unallocated": clean(plan.unallocated), "metrics": metrics[:8],
                       "proposed_test": proposed, "creative": creatives[:3],
                       "request": {k: tb.req[k] for k in ("budget_usd", "objective", "secondary_metric",
                                                          "secondary_operator", "secondary_limit_pct")}})
        text = rz.write_rationale(text, facts, tb.req["question"])

    row = {"case_id": case_id, "allocations_json": dumps(plan.allocations),
           "unallocated_budget_usd": str(clean(plan.unallocated)), "decision_metrics_json": dumps(metrics),
           "creative_recommendations_json": dumps(creatives), "comparisons_json": dumps(comparisons),
           "evidence_refs_json": dumps(refs), "rationale": text}
    trace = {"case_id": case_id, "as_of": tb.as_of, "tool_calls": tb.trace,
             "decision": {"allocations": plan.allocations, "unallocated": clean(plan.unallocated),
                          "blocked_reason": plan.blocked_reason, "block_choice": plan.block_choice,
                          "shared_cap": plan.shared_cap, "limits_in_force": plan.limits_used,
                          "model_notes": plan.model_notes, "directives": {k: v for k, v in vars(plan.directives).items() if v not in (None, [], {}, False)},
                          "not_funded": {f"{p.ad_id}|{p.scope_id}": p.why_not for p in plan.pairs if p.why_not}}}
    return row, trace
