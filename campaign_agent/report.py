"""Turns an analysed plan into the eight output columns."""
from __future__ import annotations

import json
import math
import re
from datetime import date, timedelta
from pathlib import Path
from statistics import median
from typing import Any, Dict, List, Optional, Tuple

from .engine import INF, Pair, Plan, clean, r2, rate_meets
from . import testquote
from .tools import Toolbox

OP_WORDS = {"<=": "at or below", ">=": "at or above", "<": "below", ">": "above"}


def usd(x: Optional[float]) -> str:
    if x is None:
        return "n/a"
    x = round(float(x) + 1e-12, 2)
    return f"${int(x):,}" if x == int(x) else f"${x:,.2f}"


def pct(x: Optional[float]) -> str:
    if x is None:
        return "n/a"
    x = round(float(x) + 1e-12, 2)
    return f"{int(x)}%" if x == int(x) else f"{x}%"


def mmss(ms: int) -> str:
    s = ms / 1000
    m, sec = divmod(s, 60)
    sec_txt = f"{int(sec):02d}" if sec == int(sec) else f"{sec:04.1f}"
    return f"{int(m):02d}:{sec_txt}"


def first_line(text: Optional[str], n: int = 200) -> str:
    lines = [l.strip() for l in (text or "").splitlines() if l.strip()]
    return lines[0][:n] if lines else ""


def event_label(name: str) -> str:
    return name.replace("_", " ")


# =========================================================== decision metrics
def metrics_json(plan: Plan, req: Dict[str, str]) -> List[Dict[str, Any]]:
    objective = req["objective"]
    out = []
    ordered = sorted(plan.pairs, key=lambda p: (p.scope_id, p.ad_id))
    funded = {(a["ad_variant_id"], a["scope"]["scope_id"]) for a in plan.allocations}
    ordered.sort(key=lambda p: (p.key not in funded,
                                (p.cpo if (objective == "cost_per_outcome" and p.cpo is not None) else
                                 -(p.outcomes or 0) if objective != "cost_per_outcome" else INF), p.ad_id))
    for p in ordered:
        if p.delivery_ids == []:
            continue
        if objective == "cost_per_outcome":
            pv = clean(r2(p.cpo)) if p.cpo is not None and p.primary_status == "confirmed" else None
            primary = {"name": "cost_per_outcome", "value": pv, "unit": "USD",
                       "status": p.primary_status if pv is not None or p.primary_status != "confirmed" else "unavailable"}
        elif objective == "net_value":
            pv = clean(r2(p.net)) if p.net is not None and p.primary_status == "confirmed" else None
            primary = {"name": "net_value", "value": pv, "unit": "USD",
                       "status": p.primary_status if pv is not None or p.primary_status != "confirmed" else "unavailable"}
        else:
            pv = p.outcomes if p.primary_status == "confirmed" else None
            primary = {"name": "max_confirmed_outcomes", "value": pv, "unit": "count",
                       "status": p.primary_status}
        if p.projected is not None:
            primary = {"name": "projected_qualifying_outcomes", "value": p.projected, "unit": "count", "status": "projected"}
            if p.net is not None and req["objective"] == "net_value":
                primary = {"name": "projected_net_value", "value": clean(r2(p.net)), "unit": "USD", "status": "projected"}
        sec = {"name": req["secondary_metric"], "value": clean(p.sec_value) if p.sec_status == "confirmed" else None,
               "unit": "percent", "status": p.sec_status, "operator": req["secondary_operator"],
               "limit": clean(float(req["secondary_limit_pct"])),
               "meets_limit": p.meets if p.sec_status == "confirmed" else None}
        entry = {"ad_variant_id": p.ad_id, "scope": {"scope_id": p.scope_id}, "spend_usd": clean(p.spend),
                 "qualifying_outcomes": p.outcomes if p.primary_status == "confirmed" else None,
                 "primary": primary, "secondary": sec}
        if p.projected is not None:
            entry["projected_outcomes"] = p.projected
            entry["projection_basis"] = f"{p.outcomes} confirmed outcomes on {usd(p.spend)} observed spend, scaled to the signed block price"
        if p.sec_num is not None and p.sec_den is not None:
            entry["secondary_counts"] = {"numerator": p.sec_num, "denominator": p.sec_den}
        if p.extra_checks:
            entry["additional_checks"] = [{k: v for k, v in c.items() if k != "report_id"} for c in p.extra_checks]
        if len(p.delivery_ids) > 1:
            entry["delivery_ids"] = p.delivery_ids
        out.append(entry)
    return out


# =========================================================== completed comparisons
def _fixed_list(text: str) -> List[str]:
    m = re.search(r"shared ([^.]+)\.", text)
    if not m:
        return [text.split(".")[0].strip()]
    items = re.split(r",\s*(?:and\s+)?|\s+and\s+", m.group(1))
    return [i.strip() for i in items if i.strip()]


def _varied_list(text: str) -> List[str]:
    sents = [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if s.strip()]
    ch = [s.rstrip(".") for s in sents if re.search(r"\bchang|differ|replac|swap|added|removed|instead", s, re.I)]
    return ch or [sents[-1].rstrip(".")] if sents else []


def analyze_comparisons(tb: Toolbox, plan: Plan) -> Tuple[List[Dict[str, Any]], List[str]]:
    req = tb.req
    scope_ids = {s["scope_id"] for s in tb.ds.scopes_by_case.get(tb.case_id, [])}
    dids = [d["delivery_id"] for sid in scope_ids for d in tb.ds.deliveries_by_scope.get(sid, [])]
    tests = tb.get_ab_tests(dids)
    results, sources = [], []
    pair_by_delivery = {did: p for p in plan.pairs for did in p.delivery_ids}
    perf_by_delivery = {r["delivery"]["delivery_id"]: r for r in tb.query_performance()["deliveries"]} if tests else {}
    for cid, rows in sorted(tests.items()):
        arms: Dict[str, List[Dict[str, Any]]] = {}
        for r in rows:
            arms.setdefault(r["arm_id"], []).append(r)
        arm_stats = []
        for arm_id, arows in sorted(arms.items()):
            spend, outs, nums, dens, pending, dlist, ad_ids = 0.0, 0, 0, 0, False, [], set()
            for ar in arows:
                d = tb.ds.deliveries[ar["delivery_id"]]
                rec = perf_by_delivery.get(ar["delivery_id"])
                dlist.append(ar["delivery_id"])
                ad_ids.add(d["ad_id"])
                spend += d["spend_usd"]
                if rec and rec["outcome"] and rec["outcome"]["count"] is not None:
                    outs += rec["outcome"]["count"]
                    sources.append(rec["outcome"]["report_id"])
                else:
                    pending = True
                if rec and rec["secondary"]:
                    sources.append(rec["secondary"]["report_id"])
                    if rec["secondary"]["numerator"] is None:
                        pending = True
                    else:
                        nums += rec["secondary"]["numerator"]
                        dens += rec["secondary"]["denominator"]
            cpo = spend / outs if outs else None
            rate = 100 * nums / dens if dens else None
            meets = rate_meets(nums, dens, req["secondary_operator"], req["secondary_limit_pct"]) if dens and not pending else None
            arm_stats.append({"arm_id": arm_id, "deliveries": dlist, "ads": sorted(ad_ids), "spend": spend, "outcomes": outs,
                              "cpo": cpo, "rate": rate, "meets": meets, "pending": pending,
                              "changed": arows[0]["changed_element"], "assignment": arows[0]["assignment_method"],
                              "fixed": arows[0]["held_fixed"]})
        if len(arm_stats) < 2:
            continue
        changed_text = " ".join(a["changed"] for a in arm_stats)
        varied = _varied_list(arm_stats[-1]["changed"])
        fixed = _fixed_list(arm_stats[0]["fixed"])
        lim = f"{req['secondary_operator']} {pct(float(req['secondary_limit_pct']))}"
        parts = []
        for a in arm_stats:
            seg = f"{a['arm_id']} ({', '.join(a['ads'])}; {', '.join(a['deliveries'])}): {usd(a['spend'])} spend"
            seg += f", {a['outcomes']} qualifying outcomes" + (f" at {usd(r2(a['cpo']))} each" if a["cpo"] else "")
            if a["rate"] is not None:
                seg += f", {event_label(req['secondary_metric'])} {pct(r2(a['rate']))} ({'meets' if a['meets'] else 'misses'} the {lim} limit)"
            else:
                seg += f", {event_label(req['secondary_metric'])} pending"
            parts.append(seg)
        multi = len(varied) > 1 or re.search(r"\bboth\b|\band\b.*\bchanged", changed_text, re.I) and len(varied) > 1
        iso = ("Only the stated change differs, so the result can be credited to it."
               if not multi else "More than one element changed, so credit belongs to the full ad, not a single element.")
        results.append({"status": "analyzed", "comparison_id": cid, "arms": [a["arm_id"] for a in arm_stats],
                        "varied": varied, "held_fixed": fixed,
                        "finding": " ".join(["; ".join(parts) + ".", iso])})
        sources.append(cid)
    return results, sources


# =========================================================== creatives
def _best_segment(segs: List[Dict[str, Any]]) -> Optional[Tuple[Dict[str, Any], Dict[str, Any], float, float]]:
    """(first segment, strongest later segment, first CTA/100, best CTA/100) by CTA clicks per 100 playbacks."""
    if len(segs) < 2:
        return None
    segs = sorted(segs, key=lambda s: s["segment_start_ms"])
    rate = lambda s: 100 * (s["cta_clicks"] or 0) / s["playbacks_at_start"] if s["playbacks_at_start"] else 0
    first = segs[0]
    later = max(segs[1:], key=rate)
    return first, later, rate(first), rate(later)


def _crop_rec(tb: Toolbox, plan: Plan, rz) -> Optional[Dict[str, Any]]:
    """A signed clearance that limits which part of a still image may run (read from the ad limit and the file)."""
    for p in plan.pairs:
        lim = p.limit
        m = re.search(r"top (\d+(?:\.\d+)?)% of its height", (lim or {}).get("reason", ""))
        if not m:
            continue
        facts = tb.inspect_creative(p.ad_id)["media"]
        if not facts.get("readable") or facts.get("kind") != "image":
            continue
        from .media import crop_box
        box = crop_box(facts["width"], facts["height"], float(m.group(1)))
        text = (f"If either supplied caption is funded, run only the cleared render: the top {m.group(1)}% of the storefront photo "
                f"({box['width']}×{box['height']} px kept, bottom {box['bottom_removed_px']} px removed), with the supplied caption and CTA "
                f"unchanged. Artwork showing another store address stays out.")
        detail = None
        if rz is not None:
            frames = tb.view_media(p.ad_id, crop_top_pct=float(m.group(1)))
            detail = rz.describe_media(frames, "State whether any store address or shop-name text is still visible in this cropped image, and what the shopper sees.")
        rec = {"ad_variant_id": p.ad_id, "element": "image crop",
               "reference": f"0,0–{box['width']}×{box['height']} px of {facts['width']}×{facts['height']}",
               "proposed_change": text,
               "reason": f"Signed clearance {lim['limit_id']} allows only this render; the file {facts['file']} is {facts['width']}×{facts['height']} px."
                         + (f" Cropped view: {detail}" if detail else ""),
               "source_id": lim["limit_id"]}
        return rec
    return None


def creative_recs(tb: Toolbox, plan: Plan, rz=None) -> Tuple[List[Dict[str, Any]], List[str], Dict[str, Any]]:
    d = plan.directives
    recs: List[Dict[str, Any]] = []
    sources: List[str] = []
    ctx: Dict[str, Any] = {}
    crop = _crop_rec(tb, plan, rz)
    if crop:
        recs.append(crop)
        sources.append(crop["source_id"])
    if not (d.wants_creative or d.wants_peer or d.wants_brief or d.wants_test):
        return recs, sources, ctx
    funded = [a["ad_variant_id"] for a in plan.allocations]
    ranked = [p for p in sorted(plan.pairs, key=lambda x: (x.cpo if x.cpo is not None else INF)) if p.delivery_ids]
    subject = funded[0] if funded else (ranked[0].ad_id if ranked else None)
    if subject is None:
        return recs, sources, ctx
    info = tb.inspect_creative(subject)
    ctx["subject"] = info
    sources.append(subject)
    seg = _best_segment(info["segments"]) if info["kind"] == "video" else None
    copy_line = first_line(info.get("copy"))
    mf = info.get("media", {})
    spec = ""
    if mf.get("readable"):
        spec = f" ({mf['kind']} file {mf.get('width')}×{mf.get('height')} px" + (f", {mf['duration_s']} s" if mf.get("duration_s") else "") + ")"
    det: List[Dict[str, Any]] = []
    if seg:
        first, best, r_first, r_best = seg
        if r_best > r_first:
            det.append({"ad_variant_id": subject, "element": "video opening",
                        "reference": f"{mmss(best['segment_start_ms'])}–{mmss(best['segment_end_ms'])}",
                        "proposed_change": f"Open with the footage from {mmss(best['segment_start_ms'])}–{mmss(best['segment_end_ms'])}, "
                                           f"which drew {r_best:.2f} CTA clicks per 100 playbacks versus {r_first:.2f} in the current "
                                           f"opening ({mmss(first['segment_start_ms'])}–{mmss(first['segment_end_ms'])}). Test it before funding the change.",
                        "reason": f"{best['cta_clicks']} CTA clicks from {best['playbacks_at_start']} playbacks at the start of that segment, "
                                  f"against {first['cta_clicks']} from {first['playbacks_at_start']} in the opening{spec}.",
                        "source_id": best["segment_report_id"]})
            ctx["segment"] = {"first": first, "best": best, "r_first": r_first, "r_best": r_best}
            sources += [first["segment_report_id"], best["segment_report_id"]]
    if not det and copy_line:
        stem = Path(info["media_path"]).stem if info["media_path"] else "no media attached"
        det.append({"ad_variant_id": subject, "element": "primary copy", "reference": copy_line,
                    "proposed_change": "Keep this line and CTA while the placement is funded; change one element only in a follow-up test.",
                    "reason": f"The ad carries the CTA “{info['cta'] or 'none'}” with media {stem}{spec}; it is the funded creative.",
                    "source_id": subject})
    peer_ad = None
    if d.wants_peer:
        peer = tb.get_peer_context()
        sources += [a["ad_id"] for a in peer["peer_ads"]]
        if peer["peer_ads"]:
            pa = peer_ad = peer["peer_ads"][0]
            line = first_line(pa["ad_copy"])
            det.append({"ad_variant_id": None, "element": "peer creative idea", "reference": line[:200],
                        "proposed_change": f"Borrow the idea from {pa['brand']}'s ad ({Path(pa['media_path']).stem if pa['media_path'] else 'text only'}) "
                                           f"as a test only; its audience, offer and measurement window differ from this client's.",
                        "reason": "Peer results are a benchmark only when goal, audience and window match.", "source_id": pa["ad_id"]})
        if peer["reference"]:
            ref = peer["reference"][0]["delivery"]
            sources.append(ref["delivery_id"])
            ctx["reference"] = peer["reference"][0]
    if d.wants_brief:
        det.append({"ad_variant_id": None, "element": "new creative brief",
                    "proposed_change": f"Brief: keep the funded ad's proposition (“{copy_line[:120]}”) and CTA “{info['cta'] or 'none'}”; "
                                       f"show the product and the next step in the first frame, then close on the same CTA.",
                    "reason": "Built from the funded ad's copy and measured results; any peer idea is a hypothesis to test.",
                    "source_id": subject})

    if rz is not None:                       # the model reads the actual media and rewrites the notes from the evidence
        at_ms = ctx["segment"]["best"]["segment_start_ms"] if "segment" in ctx else None
        images = tb.view_media(subject, at_ms=at_ms)
        peer_images = tb.view_media(peer_ad["ad_id"]) if peer_ad and peer_ad.get("media_path") else []
        detail = rz.describe_media(images, "What the viewer sees first, the product, any on-image text and where the call to action sits.")
        peer_detail = rz.describe_media(peer_images, "The detail a small business owner would notice first, and any on-image text.") if peer_images else None
        ctx["image_detail"], ctx["peer_image_detail"] = detail, peer_detail
        allowed = {r["source_id"] for r in det if r.get("source_id")} | set(sources)
        facts = json.dumps({"funded_ad": {"ad_id": subject, "copy": info.get("copy"), "cta": info["cta"], "media": mf,
                                          "what_the_media_shows": detail},
                            "segments": [{k: v[k] for k in ("segment_report_id", "segment_start_ms", "segment_end_ms",
                                                            "playbacks_at_start", "cta_clicks")} for v in info["segments"]],
                            "peer_ad": ({"ad_id": peer_ad["ad_id"], "brand": peer_ad["brand"], "copy": peer_ad["ad_copy"],
                                         "what_the_media_shows": peer_detail} if peer_ad else None),
                            "deterministic_notes": det}, ensure_ascii=False)
        written = rz.write_creative(facts, tb.req["question"], (images + peer_images)[:3])
        if written:
            seg_refs = {f"{mmss(v['segment_start_ms'])}–{mmss(v['segment_end_ms'])}" for v in info["segments"]}
            final = []
            for r in written:
                ref = r.get("reference")
                if ref and re.fullmatch(r"\d\d:\d\d.*", str(ref)) and str(ref) not in seg_refs:
                    rz.ledger.reject()                         # a timestamp the data does not contain
                    continue
                r["ad_variant_id"] = r.get("ad_variant_id") if r.get("ad_variant_id") in (subject, None) else subject
                if r.get("source_id") not in allowed:
                    r["source_id"] = subject
                final.append({k: r.get(k) for k in ("ad_variant_id", "element", "reference", "proposed_change", "reason", "source_id")
                              if r.get(k) is not None or k == "ad_variant_id"})
            if final:
                det = final
        if detail:
            ctx["image_source"] = subject
    return recs + det, sources, ctx


# =========================================================== proposed test
def _ready_date(tb: Toolbox, plan: Plan) -> Tuple[str, int]:
    lags = []
    for p in plan.pairs:
        for did in p.delivery_ids:
            dd = tb.ds.deliveries[did]["delivery_date"]
            for o in tb.ds.outcomes_by_delivery.get(did, []):
                if o["stage"] == "outcome" and o["reported_on"] <= tb.as_of and o["count"] is not None:
                    lags.append((date.fromisoformat(o["reported_on"]) - date.fromisoformat(dd)).days)
    lag = int(median(lags)) if lags else 3
    window = max([p.sec_window or 0 for p in plan.pairs] or [0])
    wait = max(lag, window)
    ready = date.fromisoformat(tb.as_of) + timedelta(days=1 + wait)      # launch next day, one delivery day, then settle
    return ready.isoformat(), wait


def _quote_slots(tb: Toolbox, rz) -> Tuple[List[Dict[str, Any]], Optional[str], str]:
    """Slots from the signed quote in force: patterns first, the model for any text the patterns cannot read."""
    for q in tb.get_test_quotes():
        if q["slots"] and all(s.get(k) is not None for s in q["slots"] for k in testquote.REQUIRED):
            slots, via = q["slots"], "patterns"
            if rz is not None:
                llm = rz.extract_quote(q["reason"], tb.as_of)
                if llm:
                    key = lambda ss: sorted((s["name"].lower(), s.get("min_per_arm"), s.get("max_per_day"), s.get("review_days")) for s in ss)
                    via = "patterns, confirmed by model" if key(llm) == key(slots) else "patterns (model reading differed; patterns kept)"
            return slots, q["limit_id"], via
        if rz is not None:
            llm = rz.extract_quote(q["reason"], tb.as_of)
            if llm and all(s.get(k) is not None for s in llm for k in testquote.REQUIRED):
                return llm, q["limit_id"], "model"
    return [], None, ""


def proposed_test(tb: Toolbox, plan: Plan, ctx: Dict[str, Any], rz=None) -> Optional[Dict[str, Any]]:
    d, req = plan.directives, tb.req
    if not d.wants_test or "subject" not in ctx:
        return None
    if d.conditional_test_ad:
        settled_zero = any(p.ad_id == d.conditional_test_ad and p.primary_status == "confirmed" and p.outcomes == 0
                           for p in plan.pairs)
        if not settled_zero:
            return None
    info = ctx["subject"]
    ad = info["ad_id"]
    scope_id = next((a["scope"]["scope_id"] for a in plan.allocations if a["ad_variant_id"] == ad), None)
    scope = tb.ds.scopes.get(scope_id) if scope_id else None
    place = f"{scope['region']} audience" if scope else "same audience"
    if d.draft_question:
        arms = [f"Current {ad}", f"{ad} edited to answer: {d.draft_question.rstrip('?')}"]
        varied = [d.draft_question.rstrip("?")]
    elif "segment" in ctx:
        b = ctx["segment"]["best"]
        arms = ["Current opening", f"Footage from {mmss(b['segment_start_ms'])}–{mmss(b['segment_end_ms'])} first"]
        varied = ["opening shot"]
    else:
        arms = [f"Current {ad} copy", f"{ad} with one revised line"]
        varied = ["single copy line"]
    op_words = OP_WORDS.get(req["secondary_operator"], req["secondary_operator"])
    primary_phr = {"cost_per_outcome": "cost per qualifying outcome falls",
                   "max_confirmed_outcomes": "confirmed outcomes rise at equal spend",
                   "net_value": "net value per dollar rises"}[req["objective"]]
    held = [place, "copy outside the varied element", "CTA", "offer", "placement", "delivery dates", "spend per arm"]
    rule = (f"Switch if {primary_phr} and {event_label(req['secondary_metric'])} stays {op_words} "
            f"{pct(float(req['secondary_limit_pct']))} after both arms settle; otherwise keep the current version.")
    if rz is not None:                       # the model designs the test; code validates and keeps the numbers honest
        facts = json.dumps({"funded_ad": ad, "ad_copy": info.get("copy"), "cta": info["cta"], "audience": place,
                            "objective": req["objective"], "secondary_metric": req["secondary_metric"],
                            "secondary_operator": req["secondary_operator"], "secondary_limit_pct": req["secondary_limit_pct"],
                            "best_segment": (f"{mmss(ctx['segment']['best']['segment_start_ms'])}–{mmss(ctx['segment']['best']['segment_end_ms'])}"
                                             if "segment" in ctx else None),
                            "what_the_media_shows": ctx.get("image_detail")}, ensure_ascii=False)
        des = rz.design_test(facts, req["question"])
        if des:
            arms, varied, held, rule = des["arms"], des["varied"], des["held_fixed"], des["decision_rule"]
    t = {"status": "proposed", "comparison_id": None, "arms": arms, "varied": varied, "held_fixed": held, "decision_rule": rule}

    slots, quote_id, via = _quote_slots(tb, rz)
    if slots:
        ev = testquote.evaluate(slots, plan.unallocated, d.stated_deadline)
        ch = ev["chosen"]
        t["selected_slot"] = ch["slot"]
        t["estimated_cost_usd"] = clean(ch["cost_usd"])
        t["available_for_test_usd"] = clean(plan.unallocated)
        t["fits_budget"] = bool(ch["budget_ok"])
        if ch["budget_ok"] is False:
            t["shortfall_usd"] = clean(ch["cost_usd"] - plan.unallocated)
        elif ch["budget_ok"]:
            t["remaining_after_test_usd"] = clean(plan.unallocated - ch["cost_usd"])
        s0 = next(s for s in slots if s["name"] == ch["slot"])
        per_arm = s0.get("media_usd_per_arm") if s0.get("media_usd_per_arm") is not None else (s0["total_usd"] - 0) / 2
        t["cost_breakdown"] = {"per_arm_usd": clean(per_arm), "arms": 2, "one_time_fees_usd": clean(s0.get("setup_usd") or 0)}
        t["sample_size_per_arm"] = ch["min_per_arm"]
        t["available_per_arm"] = ch["available_per_arm"]
        if "result_date" in ch:
            t["earliest_result_on"] = ch["result_date"]
            if d.stated_deadline:
                t["fits_deadline"] = bool(ch["deadline_ok"])
            t["timing_assumption"] = (f"Start {ch['start_date']} (day zero) + {ch['delivery_days']} full delivery day(s) "
                                      f"({ch['min_per_arm']} per arm at {ch['max_per_day']} per day) + {ch['review_days']} review days; "
                                      f"read from signed quote {quote_id} ({via})" + (f"; deadline {d.stated_deadline}." if d.stated_deadline else "."))
        if len(ev["slots_considered"]) > 1:
            t["slots_considered"] = [{k: r[k] for k in ("slot", "cost_usd", "min_per_arm", "available_per_arm", "result_date", "feasible") if k in r}
                                     for r in ev["slots_considered"]]
        t["feasible"] = ev["feasible"]
        if not ev["feasible"]:
            t["what_would_change"] = ev.get("what_would_change", "")
        ctx["quote_id"] = quote_id
    elif d.per_arm_min_usd is not None or d.one_time_fees:
        per_arm = d.per_arm_min_usd or 0.0
        fees = sum(f for _, f in d.one_time_fees)
        cost = 2 * per_arm + fees
        t["estimated_cost_usd"] = clean(cost)
        t["available_for_test_usd"] = clean(plan.unallocated)
        t["fits_budget"] = cost <= plan.unallocated + 1e-9
        if not t["fits_budget"]:
            t["shortfall_usd"] = clean(cost - plan.unallocated)
        else:
            t["remaining_after_test_usd"] = clean(plan.unallocated - cost)
        t["cost_breakdown"] = {"per_arm_usd": clean(per_arm), "arms": 2, "one_time_fees_usd": clean(fees)}
        if d.stated_deadline:
            ready, wait = _ready_date(tb, plan)
            t["earliest_result_on"] = ready
            t["fits_deadline"] = ready <= d.stated_deadline
            t["timing_assumption"] = f"Launch next day, one delivery day, then {wait} days for reports to settle; deadline {d.stated_deadline}."
    elif d.stated_deadline:
        ready, wait = _ready_date(tb, plan)
        t["earliest_result_on"] = ready
        t["fits_deadline"] = ready <= d.stated_deadline
        t["timing_assumption"] = f"Launch next day, one delivery day, then {wait} days for reports to settle; deadline {d.stated_deadline}."
    return t


# =========================================================== derived figures
def derived_sentences(plan: Plan, req: Dict[str, str]) -> List[str]:
    d, out = plan.directives, []
    funded_keys = [(a["ad_variant_id"], a["scope"]["scope_id"], a["allocation_usd"]) for a in plan.allocations]
    fp = [p for p in plan.pairs if (p.ad_id, p.scope_id) in {(a, s) for a, s, _ in funded_keys}]
    lim = float(req["secondary_limit_pct"])
    op = req["secondary_operator"]
    if "per_100" in d.asks:
        out.append("Qualifying outcomes per $100 of observed spend: " + "; ".join(
            f"{p.ad_id} in {p.region} {100 * p.outcomes / p.spend:.2f}" for p in fp if p.spend and p.outcomes is not None) + ".")
    if "cushion" in d.asks or "gap_pp" in d.asks:
        cs = []
        for p in fp:
            if p.sec_value is not None:
                cs.append(f"{p.ad_id} in {p.region}: {abs(lim - p.sec_value):.2f} points {'under' if op == '<=' else 'over'} the {pct(lim)} limit")
        if cs:
            out.append("Cushion: " + "; ".join(cs) + ".")
        lead = max((p for p in plan.pairs if p.outcomes is not None), key=lambda p: p.outcomes, default=None)
        if "gap_pp" in d.asks and lead and lead.sec_value is not None and lead.meets is False:
            out.append(f"The volume leader {lead.ad_id} in {lead.region} is {abs(lim - lead.sec_value):.2f} percentage points "
                       f"{'above' if op == '<=' else 'below'} the limit ({pct(lead.sec_value)} vs {pct(lim)}).")
    if "stress_plus_one" in d.asks:
        ss = []
        for p in fp:
            if p.sec_num is not None and p.sec_den:
                n1 = p.sec_num + 1 if op == "<=" else p.sec_num - 1
                rate = 100 * n1 / p.sec_den
                ss.append(f"{p.ad_id} in {p.region}: {p.sec_num}→{n1} of {p.sec_den} = {rate:.2f}% "
                          f"({'still meets' if rate_meets(n1, p.sec_den, op, req['secondary_limit_pct']) else 'misses'} {pct(lim)})")
            if req["objective"] == "net_value" and p.unit_value is not None:
                ss.append(f"{p.ad_id}: reversing one credited order removes {usd(p.unit_value)} of contribution")
        if ss:
            out.append("One more adverse event in the same reviewed cohort: " + "; ".join(ss) + ".")
    if "tolerable" in d.asks:
        lead = max((p for p in plan.pairs if p.outcomes is not None and p.sec_den), key=lambda p: p.outcomes, default=None)
        if lead and op == "<=":
            k = math.floor(Fraction_(lim) * lead.sec_den / 100)
            out.append(f"{lead.ad_id} in {lead.region}: at most {k} of {lead.sec_den} reviewed cohort members could be late and still meet {pct(lim)} (observed {lead.sec_num}).")
    if "funnel_share" in d.asks:
        fs = []
        for p in fp:
            ev = next((e for e in p.funnel if re.search(r"started|placed", e)), None)
            if ev and p.funnel[ev] and p.outcomes is not None:
                fs.append(f"{p.ad_id} in {p.region}: {p.outcomes} of {p.funnel[ev]} {event_label(ev)} = {100 * p.outcomes / p.funnel[ev]:.2f}%")
        if fs:
            out.append("Share reaching the qualifying result: " + "; ".join(fs) + ".")
    if "attendance" in d.asks:
        at = [f"{p.ad_id} in {p.region}: {100 - p.sec_value:.2f}% attended" for p in fp if p.sec_value is not None]
        if at:
            out.append("Attendance = 100% minus the reviewed no-show rate: " + "; ".join(at) + ".")
    if "net_per_dollar" in d.asks:
        npd = [f"{p.ad_id} in {p.region}: {usd(r2(p.net / p.spend))}" for p in fp if p.net is not None and p.spend]
        if npd:
            out.append("Net contribution per dollar of observed spend: " + "; ".join(npd) + ".")
    return out


def Fraction_(x: float):
    from fractions import Fraction
    return Fraction(str(x))


# =========================================================== rationale
def rationale(tb: Toolbox, plan: Plan, comps: List[Dict[str, Any]], proposed: Optional[Dict[str, Any]], ctx: Dict[str, Any]) -> str:
    req, d = tb.req, plan.directives
    lim = f"{req['secondary_operator']} {pct(float(req['secondary_limit_pct']))}"
    objective = {"cost_per_outcome": "lowest cost per qualifying outcome", "max_confirmed_outcomes": "most confirmed outcomes",
                 "net_value": "highest net contribution per dollar"}[req["objective"]]
    parts: List[str] = []
    by_key = {p.key: p for p in plan.pairs}
    if plan.allocations:
        bits = []
        for a in plan.allocations:
            p = by_key[(a["ad_variant_id"], a["scope"]["scope_id"])]
            if p.projected is not None:
                stat = f"projected {p.projected} outcomes"
            elif req["objective"] == "net_value" and p.net is not None:
                stat = f"{usd(r2(p.net))} net on {usd(p.spend)}"
            elif req["objective"] == "max_confirmed_outcomes":
                stat = f"{p.outcomes} outcomes"
            else:
                stat = f"{usd(r2(p.cpo))} per outcome"
            sec = f"{event_label(req['secondary_metric'])} {pct(p.sec_value)}"
            bits.append(f"{p.ad_id} in {p.region} {usd(a['allocation_usd'])} ({stat}; {sec})")
        parts.append(f"Fund {'; '.join(bits)} for the {objective}, all within the {lim} limit.")
    else:
        parts.append("Nothing is funded: " + (plan.blocked_reason or "nothing qualifies") + (f"; the {usd(float(req['budget_usd']))} budget stays unallocated." if float(req["budget_usd"]) > 0 else "."))
    # why each non-funded placement was left out (best evidence first)
    funded_keys = {(a["ad_variant_id"], a["scope_id"]) if False else (a["ad_variant_id"], a["scope"]["scope_id"]) for a in plan.allocations}
    skipped = [p for p in plan.pairs if p.key not in funded_keys and p.why_not]
    skipped.sort(key=lambda p: (p.cpo if p.cpo is not None else INF))
    notes = []
    deadline = req["decision_deadline"]
    for p in skipped[:3]:
        why = "; ".join(p.why_not[:2])
        late = ""
        if p.sec_status == "pending" and p.sec_settles and p.sec_settles > deadline:
            late = f", after the {deadline} deadline"
        elif p.sec_status == "pending" and p.sec_settles:
            late = f", before the {deadline} deadline"
        cheap = f" ({usd(r2(p.cpo))} per outcome)" if p.cpo is not None and req["objective"] == "cost_per_outcome" else ""
        notes.append(f"{p.ad_id} in {p.region}{cheap} is not funded: {why}{late}")
    if notes:
        parts.append("; ".join(notes) + ".")
    if plan.ineligible:
        regs = sorted({f"{i['scope']['region']} ({i['scope']['scope_id']}, {i['scope']['age_band'] or i['scope']['language']})"
                       for i in plan.ineligible})
        parts.append(f"Deliveries in ineligible audiences are excluded: {', '.join(regs[:3])}.")
    if plan.unallocated > 0 and plan.allocations:
        parts.append(f"{usd(plan.unallocated)} stays unallocated because the remaining eligible placements are at their caps or fail the evidence tests.")
    if plan.shared_cap:
        parts.append(f"A shared cap of {usd(plan.shared_cap[1])} (latest in force) covers {' and '.join(plan.shared_cap[0])} together.")
    parts += derived_sentences(plan, req)
    if comps:
        a = comps[0]
        parts.append(f"The completed comparison {a['comparison_id']} was used as read-only evidence: {a['finding']}")
    if proposed:
        s = f"Proposed test: {proposed['arms'][0]} vs {proposed['arms'][1]}, varying {', '.join(proposed['varied'])}."
        if proposed.get("selected_slot") and len(proposed.get("slots_considered", [])) > 1:
            s += f" Chosen slot: {proposed['selected_slot']} (largest sample that fits the budget, supply and deadline)."
        if "fits_budget" in proposed:
            s += (f" Two arms cost {usd(proposed['estimated_cost_usd'])} against {usd(proposed['available_for_test_usd'])} left after rollout, "
                  f"so {'it fits' if proposed['fits_budget'] else 'it does not fit'}.")
        if "fits_deadline" in proposed:
            s += (f" Earliest result {proposed['earliest_result_on']} "
                  f"({'meets' if proposed['fits_deadline'] else 'misses'} the {plan.directives.stated_deadline} deadline in the request).")
        if proposed.get("what_would_change"):
            s += f" To make a trial possible: {proposed['what_would_change']}."
        parts.append(s)
    for n in plan.model_notes:
        if "disagree" in n:
            parts.append(f"Note: {n}.")
    if "reference" in ctx:
        ref = ctx["reference"]
        parts.append(f"The peer reference {ref['delivery']['delivery_id']} is a benchmark only if its goal, audience and measurement window match; "
                     "here they are not shown to match, so it informs ideas, not the allocation.")
    return " ".join(parts)


# =========================================================== evidence
def evidence_refs(tb: Toolbox, plan: Plan, comps_sources: List[str], creative_sources: List[str],
                  comps: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    req = tb.req
    refs: List[Dict[str, Any]] = []
    seen = set()

    def add(src: str, detail: str):
        if src not in seen:
            seen.add(src)
            refs.append({"source_id": src, "detail": detail})

    add(tb.case_id, f"{usd(float(req['budget_usd']))} budget, {req['objective'].replace('_', ' ')}, secondary limit "
                    f"{req['secondary_operator']} {pct(float(req['secondary_limit_pct']))}, evidence cutoff {req['as_of']}")
    brief = tb.ds.briefs.get(req["campaign_id"])
    if brief:
        add(req["campaign_id"], f"Brief: {brief['primary_metric']}")
    funded_scopes = {a["scope"]["scope_id"] for a in plan.allocations}
    for p in plan.pairs:
        if not p.delivery_ids:
            continue
        s = tb.ds.scopes.get(p.scope_id)
        cap = f", spend cap {usd(p.scope_cap)}" if p.scope_cap is not None else ", no scope cap published"
        add(p.scope_id, f"Eligible placement in {p.region}{cap}")
        for rid in p.outcome_reports:
            add(rid, f"{p.region} qualifying outcome report for {p.ad_id}: {p.outcomes if p.primary_status == 'confirmed' else p.primary_status}")
        for rid in p.sec_reports:
            if p.sec_num is not None and rid in p.sec_reports:
                add(rid, f"{event_label(req['secondary_metric']).capitalize()} was {p.sec_num} of {p.sec_den} for {p.ad_id} in {p.region}"
                         if p.sec_status == "confirmed" else f"Secondary report for {p.ad_id} in {p.region} is {p.sec_status}")
            else:
                add(rid, f"Secondary report for {p.ad_id} in {p.region} is {p.sec_status}")
        if p.limit:
            add(p.limit["limit_id"], f"{p.ad_id} in {p.region}: {usd(p.limit['max_spend_usd'])} limit effective {p.limit['effective_on']}")
        for did in p.delivery_ids:
            dd = tb.ds.deliveries[did]
            add(did, f"{p.ad_id} ran in {p.region} on {dd['delivery_date']}: {usd(dd['spend_usd'])} spend, {dd['impressions']:,} impressions, {dd['clicks']:,} clicks")
    for i in plan.ineligible[:3]:
        add(i["scope"]["scope_id"], f"Ineligible placement in {i['scope']['region']}; its deliveries are excluded")
    for src in comps_sources + creative_sources:
        if src.startswith("ab-test"):
            add(src, "Completed comparison used for the arm results")
        elif src.startswith("video-segment"):
            add(src, "Segment playback and CTA engagement used for the opening-scene idea")
        elif src.startswith("ad_"):
            ad = tb.ds.ads.get(src)
            add(src, f"{ad['brand']} {ad['ad_source']} creative: “{first_line(ad['ad_copy'], 110)}”" if ad else "creative")
        elif src.startswith("delivery_"):
            add(src, "Reference extract named in the request")
        elif src.startswith("ad-limit_") and src not in seen:
            lim = next((p.limit for p in plan.pairs if p.limit and p.limit["limit_id"] == src), None)
            add(src, "Signed clearance in force at the cutoff" + (f": {lim['reason'][:140]}" if lim else ""))
    return refs
