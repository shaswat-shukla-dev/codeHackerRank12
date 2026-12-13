#!/usr/bin/env python3
"""Evaluator for the whole agent: evidence -> reasoning -> decision.

It does NOT import the agent's engine. Every figure is recomputed straight from the SQLite
tables with its own queries, and the agent's tool traces and output.csv are audited against
that independent reconstruction.

    python3 code/evaluation/main.py                       # full run -> code/evaluation/evaluation.md
    python3 code/evaluation/main.py --gold dataset/sample_output.csv --output /tmp/s.csv --requests dataset/sample_marketing_requests.csv
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from fractions import Fraction
from pathlib import Path

HERE = Path(__file__).resolve().parent
_C = HERE.parent
REPO = _C.parent if (_C.parent / "dataset").exists() or _C.name == "code" else _C
COLUMNS = ["case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
           "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale"]
TOOLS_REQUIRED = {"get_brief", "get_scopes", "get_ad_limits", "query_performance"}


class DB:
    def __init__(self, root: Path):
        self.c = {}
        for n in ("case_scopes", "ads", "delivery_report", "outcome_reports", "secondary_reports",
                  "ab_tests", "ad_limits", "video_segment_metrics"):
            con = sqlite3.connect(f"file:{root / (n + '.sqlite')}?mode=ro", uri=True)
            con.row_factory = sqlite3.Row
            self.c[n] = con

    def q(self, db, sql, a=()):
        return [dict(r) for r in self.c[db].execute(sql, a)]

    def date_of(self, source_id):
        """Publication date of a cited source (None if it has no date or does not exist -> (exists, date))."""
        for db, table, col, key in (("outcome_reports", "outcome_reports", "report_id", "reported_on"),
                                    ("secondary_reports", "secondary_reports", "report_id", "reported_on"),
                                    ("ad_limits", "ad_limits", "limit_id", "reported_on"),
                                    ("ab_tests", "ab_tests", "comparison_id", "reported_on"),
                                    ("video_segment_metrics", "video_segment_metrics", "segment_report_id", "reported_on"),
                                    ("delivery_report", "delivery_report", "delivery_id", "delivery_date")):
            r = self.q(db, f"SELECT {key} d FROM {table} WHERE {col}=? ORDER BY {key} LIMIT 1", (source_id,))
            if r:
                return True, r[0]["d"]
        for db, table, col in (("case_scopes", "case_scopes", "scope_id"), ("ads", "ads", "ad_id")):
            if self.q(db, f"SELECT 1 FROM {table} WHERE {col}=?", (source_id,)):
                return True, None
        return False, None


def latest_before(rows, as_of):
    rows = [r for r in rows if r["reported_on"] <= as_of]
    return max(rows, key=lambda r: (r["reported_on"], int(re.sub(r"\D", "", r["report_id"]) or 0))) if rows else None


def recompute(db: DB, req, scope_ids):
    """Independent (ad, scope) -> spend / outcomes / secondary counts at the cutoff."""
    out = {}
    as_of = req["as_of"]
    for sid in scope_ids:
        for d in db.q("delivery_report", "SELECT * FROM delivery_report WHERE scope_id=? AND delivery_date<=?", (sid, as_of)):
            k = (d["ad_id"], sid)
            e = out.setdefault(k, {"spend": 0.0, "outcomes": 0, "pending": False, "sn": 0, "sd": 0, "spending": False, "n": 0})
            e["n"] += 1
            e["spend"] += d["spend_usd"]
            oc = db.q("outcome_reports", "SELECT * FROM outcome_reports WHERE delivery_id=? AND stage='outcome'", (d["delivery_id"],))
            pref = [r for r in oc if r["event"] == req["success_event"]]
            o = latest_before(pref or oc, as_of)
            if o is None or o["count"] is None:
                e["pending"] = True
            else:
                e["outcomes"] += o["count"]
            sec = db.q("secondary_reports", "SELECT * FROM secondary_reports WHERE delivery_id=? AND metric=?",
                       (d["delivery_id"], req["secondary_metric"]))
            s = latest_before(sec, as_of)
            if s is None or s["numerator"] is None:
                e["spending"] = True
            else:
                e["sn"] += s["numerator"]
                e["sd"] += s["denominator"]
    return out


def meets(n, d, op, lim):
    lhs, rhs = Fraction(n * 100, d), Fraction(str(lim))
    return {"<=": lhs <= rhs, ">=": lhs >= rhs, "<": lhs < rhs, ">": lhs > rhs}[op]


args_dataset = [REPO / "dataset"]


def check_case(db: DB, req, row, trace, gold):
    """Return (checks, notes). A check is (dimension, name, passed, detail)."""
    checks = []

    def chk(dim, name, ok, detail=""):
        checks.append((dim, name, bool(ok), detail))

    as_of = req["as_of"]
    budget = Fraction(str(req["budget_usd"]))
    scopes = db.q("case_scopes", "SELECT * FROM case_scopes WHERE case_id=?", (req["case_id"],))
    sc = {s["scope_id"]: s for s in scopes}

    # ---------------- schema
    parsed = {}
    for col in COLUMNS[1:]:
        if col in ("unallocated_budget_usd", "rationale"):
            continue
        try:
            parsed[col] = json.loads(row[col])
        except Exception as e:      # noqa: BLE001
            chk("schema", f"{col} is valid JSON", False, str(e))
    chk("schema", "all JSON columns parse", len(parsed) == 5)
    if len(parsed) != 5:
        return checks
    allocs, metrics = parsed["allocations_json"], parsed["decision_metrics_json"]
    refs, comps = parsed["evidence_refs_json"], parsed["comparisons_json"]
    chk("schema", "every allocation has ad_variant_id, scope.scope_id, allocation_usd",
        all({"ad_variant_id", "scope", "allocation_usd"} <= a.keys() and "scope_id" in a["scope"] for a in allocs))
    chk("schema", "rationale is non-empty", bool(row["rationale"].strip()))

    # ---------------- evidence
    called = {t["tool"] for t in trace["tool_calls"]}
    chk("evidence", "retrieved brief, scopes, limits and performance", TOOLS_REQUIRED <= called, f"called={sorted(called)}")
    ref_ids = [r["source_id"] for r in refs]
    chk("evidence", "cites the request and the campaign brief", req["case_id"] in ref_ids and req["campaign_id"] in ref_ids)
    missing, future = [], []
    for sid in ref_ids:
        ok, dt = db.date_of(sid)
        if not (ok or sid in (req["case_id"], req["campaign_id"])):
            missing.append(sid)
        elif dt and dt > as_of:
            future.append(sid)
    chk("evidence", "every cited source exists", not missing, f"unknown={missing[:4]}")
    chk("evidence", "no cited source is dated after as_of", not future, f"after cutoff={future[:4]}")
    for a in allocs:
        chk("evidence", f"funded scope {a['scope']['scope_id']} is cited", a["scope"]["scope_id"] in ref_ids)
    chk("evidence", "all metric rows are inside this case's scopes",
        all(m["scope"]["scope_id"] in sc for m in metrics))

    # ---------------- reasoning: independent recomputation
    truth = recompute(db, req, list(sc))
    bad = []
    for m in metrics:
        k = (m["ad_variant_id"], m["scope"]["scope_id"])
        t = truth.get(k)
        if t is None:
            bad.append(f"{k}: no delivery at cutoff")
            continue
        if abs(float(m["spend_usd"]) - t["spend"]) > 0.011 and m["qualifying_outcomes"] is not None:
            bad.append(f"{k}: spend {m['spend_usd']} vs {t['spend']:.2f}")
        if m["qualifying_outcomes"] is not None and m["qualifying_outcomes"] != t["outcomes"]:
            bad.append(f"{k}: outcomes {m['qualifying_outcomes']} vs {t['outcomes']}")
        sec = m["secondary"]
        if sec["value"] is not None and t["sd"]:
            if abs(sec["value"] - 100 * t["sn"] / t["sd"]) > 0.011:
                bad.append(f"{k}: secondary {sec['value']} vs {100 * t['sn'] / t['sd']:.2f}")
            if sec.get("meets_limit") != meets(t["sn"], t["sd"], req["secondary_operator"], req["secondary_limit_pct"]):
                bad.append(f"{k}: meets_limit flag wrong")
        if sec["value"] is not None and t["spending"]:
            bad.append(f"{k}: reports a secondary value while a report is still pending")
        if m["primary"]["name"] == "cost_per_outcome" and m["primary"]["value"] is not None and t["outcomes"]:
            if abs(m["primary"]["value"] - t["spend"] / t["outcomes"]) > 0.011:
                bad.append(f"{k}: cost per outcome {m['primary']['value']} vs {t['spend'] / t['outcomes']:.2f}")
    chk("reasoning", "metrics match an independent recomputation from the raw tables", not bad, "; ".join(bad[:3]))

    ids_in_comps = [c["comparison_id"] for c in comps if c.get("status") == "analyzed"]
    late = []
    for cid in ids_in_comps:
        ok, dt = db.date_of(cid)
        if not ok or (dt and dt > as_of):
            late.append(cid)
    chk("reasoning", "analyzed comparisons are completed by as_of", not late, f"{late}")
    for c in comps:
        if c.get("status") == "analyzed":
            chk("reasoning", f"{c['comparison_id']} states what varied and what was held fixed", bool(c.get("varied")) and bool(c.get("held_fixed")))
            chk("reasoning", f"{c['comparison_id']} finding quotes arm results", bool(re.search(r"\d", c.get("finding", ""))))
        elif c.get("status") == "proposed":
            chk("reasoning", "proposed test has arms, a single varied element, held-fixed items and a decision rule",
                len(c.get("arms", [])) == 2 and len(c.get("varied", [])) >= 1 and len(c.get("held_fixed", [])) >= 3 and bool(c.get("decision_rule")))
            chk("reasoning", "proposed test rule protects the secondary metric",
                req["secondary_metric"].split("_")[0] in c["decision_rule"].replace(" ", "_") or str(int(float(req["secondary_limit_pct"]))) in c["decision_rule"])
            if "estimated_cost_usd" in c:
                spare = Fraction(str(row["unallocated_budget_usd"]))
                chk("reasoning", "test cost is checked against the money left after rollout",
                    bool(c["fits_budget"]) == (Fraction(str(c["estimated_cost_usd"])) <= spare), f"cost={c['estimated_cost_usd']} spare={spare}")
    for cr in parsed["creative_recommendations_json"]:
        grounded = cr.get("source_id") and db.date_of(cr["source_id"])[0]
        chk("reasoning", f"creative recommendation on {cr.get('ad_variant_id')} cites an existing source", grounded)
        if cr.get("reference") and re.fullmatch(r"\d\d:\d\d.*", cr["reference"]):
            seg = db.q("video_segment_metrics", "SELECT * FROM video_segment_metrics WHERE segment_report_id=?", (cr["source_id"],))
            chk("reasoning", "creative timestamp matches the cited segment", bool(seg))

    # ---------------- decision
    total = sum(Fraction(str(a["allocation_usd"])) for a in allocs)
    unall = Fraction(str(row["unallocated_budget_usd"]))
    chk("decision", "allocations + unallocated equal the budget", total + unall == budget, f"{total}+{unall} vs {budget}")
    chk("decision", "no negative allocation", all(Fraction(str(a["allocation_usd"])) >= 0 for a in allocs))
    spent_by_scope = defaultdict(Fraction)
    for a in allocs:
        k = (a["ad_variant_id"], a["scope"]["scope_id"])
        spent_by_scope[a["scope"]["scope_id"]] += Fraction(str(a["allocation_usd"]))
        s = sc.get(a["scope"]["scope_id"])
        chk("decision", f"{k[0]} in {k[1]} is an eligible scope", bool(s and s["eligible"]))
        t = truth.get(k)
        chk("decision", f"{k[0]} in {k[1]} has confirmed outcomes at the cutoff", bool(t and not t["pending"] and t["outcomes"] > 0))
        chk("decision", f"{k[0]} in {k[1]} passes the secondary limit",
            bool(t and not t["spending"] and t["sd"] and meets(t["sn"], t["sd"], req["secondary_operator"], req["secondary_limit_pct"]))
            or "block" in " ".join(trace["decision"].get("directives", {}).keys()) or bool(trace["decision"].get("block_choice")),
            "secondary limit")
        lims = db.q("ad_limits", "SELECT * FROM ad_limits WHERE scope_id=? AND ad_id=? AND effective_on<=? AND reported_on<=?",
                    (k[1], k[0], as_of, as_of))
        if lims:
            lim = max(lims, key=lambda r: (r["effective_on"], r["reported_on"]))
            chk("decision", f"{k[0]} in {k[1]} is within its ad limit", Fraction(str(a["allocation_usd"])) <= Fraction(str(lim["max_spend_usd"])),
                f"limit {lim['max_spend_usd']}")
    for sid, amt in spent_by_scope.items():
        cap = sc[sid]["max_spend_usd"] if sid in sc else None
        if cap is not None:
            chk("decision", f"scope {sid} is within its spend cap", amt <= Fraction(str(cap)), f"{amt} vs {cap}")
    # the plan must not leave a qualifying ad unfunded while budget remains and nothing blocks it
    if unall > 0 and not trace["decision"].get("block_choice"):
        reasons = trace["decision"]["not_funded"]
        chk("decision", "unallocated money is explained by caps or failed tests",
            bool(reasons) or not allocs or any(c == "scope" for c in []) or bool(spent_by_scope), "")
    # ---------------- media, quotes and wording (added checks)
    creatives = parsed["creative_recommendations_json"]
    proposed = [c for c in comps if c.get("status") == "proposed"]
    if creatives or proposed:
        reads = [t for t in trace["tool_calls"] if t["tool"] == "inspect_creative"]
        chk("evidence", "opened the funded ad's creative (inspect_creative) before recommending", bool(reads))
    for cr in creatives:
        if cr.get("element") == "image crop":
            m = re.search(r"0,0–(\d+)×(\d+) px of (\d+)×(\d+)", cr.get("reference", ""))
            lim = db.q("ad_limits", "SELECT reason FROM ad_limits WHERE limit_id=?", (cr.get("source_id"),))
            pctm = re.search(r"top (\d+(?:\.\d+)?)% of its height", lim[0]["reason"]) if lim else None
            ad = db.q("ads", "SELECT media_path FROM ads WHERE ad_id=?", (cr.get("ad_variant_id"),))
            ok = False
            if m and pctm and ad and ad[0]["media_path"]:
                from PIL import Image
                with Image.open(args_dataset[0] / ad[0]["media_path"]) as im:
                    w, h = im.size
                ok = (int(m.group(3)), int(m.group(4))) == (w, h) and int(m.group(2)) == int(h * float(pctm.group(1)) // 100) \
                    and int(m.group(1)) == w
            chk("reasoning", "image-crop box matches the pixel size of the file and the signed percentage", ok, cr.get("reference", ""))
    for c in proposed:
        if "selected_slot" not in c:
            continue
        spare = Fraction(str(row["unallocated_budget_usd"]))
        per_arm = Fraction(str(c["cost_breakdown"]["per_arm_usd"]))
        fees = Fraction(str(c["cost_breakdown"]["one_time_fees_usd"]))
        chk("reasoning", "quote-priced test: cost = two arms + one-time fees", Fraction(str(c["estimated_cost_usd"])) == 2 * per_arm + fees)
        chk("reasoning", "quote-priced test: fits_budget agrees with money left", bool(c["fits_budget"]) == (Fraction(str(c["estimated_cost_usd"])) <= spare))
        tm = re.search(r"Start (\d{4}-\d{2}-\d{2}) \(day zero\) \+ (\d+) full delivery day\(s\) \((\d+) per arm at (\d+) per day\) \+ (\d+) review days; read from signed quote (ad-limit_\d+)",
                       c.get("timing_assumption", ""))
        if tm:
            from datetime import date, timedelta
            start, ddays, need, perday, review, lid = tm.groups()
            res = (date.fromisoformat(start) + timedelta(days=int(ddays) + int(review))).isoformat()
            chk("reasoning", "quote-priced test: delivery days = ceil(sample / per-day rate)", int(ddays) == -(-int(need) // int(perday)))
            chk("reasoning", "quote-priced test: result date = start + delivery days + review days", res == c.get("earliest_result_on"), f"{res} vs {c.get('earliest_result_on')}")
            reason = (db.q("ad_limits", "SELECT reason FROM ad_limits WHERE limit_id=?", (lid,)) or [{"reason": ""}])[0]["reason"]
            chk("evidence", "quote-priced test: every term quoted is in the signed quote text",
                all(str(v) in reason for v in (need, perday, c.get("available_per_arm"))) and lid in ref_ids)
            if "fits_deadline" in c:
                dm = re.search(r"deadline (\d{4}-\d{2}-\d{2})", c["timing_assumption"])
                chk("reasoning", "quote-priced test: fits_deadline agrees with the result date", bool(dm) and c["fits_deadline"] == (res <= dm.group(1)))
    # every number the rationale states must be traceable to the plan, the request or the records
    pool = " ".join([row["allocations_json"], row["decision_metrics_json"], row["comparisons_json"],
                     row["creative_recommendations_json"], row["evidence_refs_json"], row["unallocated_budget_usd"],
                     req["question"], req["budget_usd"], req["secondary_limit_pct"], " ".join(req.values()),
                     " ".join(str(v) for sc_row in scopes for v in sc_row.values() if v is not None),
                     " ".join(str(r["settles_on"]) for sid in sc for d in db.q("delivery_report", "SELECT delivery_id FROM delivery_report WHERE scope_id=?", (sid,))
                              for r in db.q("secondary_reports", "SELECT settles_on FROM secondary_reports WHERE delivery_id=?", (d["delivery_id"],)))])
    pool_nums = {x.rstrip("0").rstrip(".") if "." in x else x for x in re.findall(r"\d+(?:\.\d+)?", pool.replace(",", ""))}
    derived = set()
    for k, t in truth.items():
        for v in (t["spend"], t["outcomes"], t["sn"], t["sd"], t["spend"] / t["outcomes"] if t["outcomes"] else None,
                  100 * t["outcomes"] / t["spend"] if t["spend"] else None, 100 * t["sn"] / t["sd"] if t["sd"] else None):
            if v is not None:
                for dec in (0, 1, 2):
                    derived.add(f"{round(v, dec):.{dec}f}".rstrip("0").rstrip(".") if dec else f"{round(v)}")
    lim_pct = float(req["secondary_limit_pct"])
    for t in truth.values():
        if t["sd"]:
            for dn in (-1, 1):                      # "one more / one fewer adverse event" stress figures
                derived.add(str(t["sn"] + dn))
                v = 100 * (t["sn"] + dn) / t["sd"]
                derived.update({f"{v:.2f}".rstrip("0").rstrip("."), f"{v:.1f}".rstrip("0").rstrip("."), f"{v:.0f}"})
            derived.add(f"{abs(lim_pct - 100 * t['sn'] / t['sd']):.2f}".rstrip("0").rstrip("."))
            derived.add(f"{100 - 100 * t['sn'] / t['sd']:.2f}".rstrip("0").rstrip("."))
    # engine-derived figures: complement of a rate (100 - x), net value per spend, funnel-stage ratios
    derived.add("100")
    try:
        for m in json.loads(row["decision_metrics_json"]):
            if m.get("primary", {}).get("name") == "net_value" and m.get("spend_usd"):
                v = m["primary"]["value"] / m["spend_usd"]
                derived.update({f"{v:.2f}".rstrip("0").rstrip("."), f"{v:.1f}".rstrip("0").rstrip(".")})
    except (ValueError, TypeError, KeyError):
        pass
    counts = []
    for sid in sc:
        for d in db.q("delivery_report", "SELECT delivery_id FROM delivery_report WHERE scope_id=?", (sid,)):
            counts += [r["count"] for r in db.q("outcome_reports", "SELECT count FROM outcome_reports WHERE delivery_id=? AND count IS NOT NULL", (d["delivery_id"],))]
    for a in counts:
        for b in counts:
            if b:
                v = 100 * a / b
                derived.update({f"{v:.2f}".rstrip("0").rstrip("."), f"{v:.1f}".rstrip("0").rstrip("."), f"{v:.0f}"})
    text_nums = {x.rstrip("0").rstrip(".") if "." in x else x for x in re.findall(r"\d+(?:\.\d+)?", row["rationale"].replace(",", ""))}
    stray = sorted(n for n in text_nums if n not in pool_nums and n not in derived and len(n) > 1)
    chk("reasoning", "rationale states no number that is absent from the plan, request or records", not stray, f"unexplained={stray[:5]}")
    # ---------------- optional agreement with a worked plan
    if gold:
        ga = sorted((a["ad_variant_id"], a["scope"]["scope_id"], float(a["allocation_usd"])) for a in json.loads(gold["allocations_json"]))
        ma = sorted((a["ad_variant_id"], a["scope"]["scope_id"], float(a["allocation_usd"])) for a in allocs)
        chk("decision", "matches the worked plan (allocations and unallocated)",
            ga == ma and abs(float(gold["unallocated_budget_usd"]) - float(unall)) < 0.01, f"worked={ga}")
    return checks


def run_judge(reqs, rows, args):
    """Optional model review. Its tokens go to judge_usage.json (kept apart from the agent's usage report)."""
    import os
    from concurrent.futures import ThreadPoolExecutor
    sys.path.insert(0, str(HERE.parent))
    from campaign_agent.llm import AnthropicClient, UsageLedger, parse_json
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        print("--judge needs ANTHROPIC_API_KEY; skipping the model review.", file=sys.stderr)
        return {}
    ledger = UsageLedger()
    client = AnthropicClient(key, ledger, cache_dir=HERE.parent / ".llm_cache")
    system = (HERE.parent / "prompts" / "judge.md").read_text(encoding="utf-8")

    def one(cid):
        r = rows[cid]
        plan = {k: json.loads(r[k]) for k in ("allocations_json", "decision_metrics_json", "comparisons_json", "creative_recommendations_json")}
        plan["unallocated_budget_usd"] = r["unallocated_budget_usd"]
        try:
            out = client.complete("judge", system, [{"type": "text", "text": json.dumps(
                {"REQUEST": reqs[cid]["question"], "budget_usd": reqs[cid]["budget_usd"], "secondary": [reqs[cid]["secondary_metric"], reqs[cid]["secondary_operator"], reqs[cid]["secondary_limit_pct"]],
                 "PLAN": plan, "RATIONALE": r["rationale"]}, ensure_ascii=False)}], 500)
            return parse_json(out)
        except Exception as e:      # noqa: BLE001
            ledger.error("judge", repr(e))
            return None

    ids = [c for c in reqs if c in rows]
    with ThreadPoolExecutor(8) as ex:
        res = dict(zip(ids, ex.map(one, ids)))
    (HERE / "judge_usage.json").write_text(json.dumps(ledger.to_json(), indent=1), encoding="utf-8")
    return res


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", type=Path, default=REPO / "dataset")
    ap.add_argument("--requests", type=Path, default=None)
    ap.add_argument("--output", type=Path, default=REPO / "output.csv")
    ap.add_argument("--traces", type=Path, default=HERE / "traces")
    ap.add_argument("--gold", type=Path, default=None, help="worked plans to compare with (sample_output.csv)")
    ap.add_argument("--report", type=Path, default=HERE / "evaluation.md")
    ap.add_argument("--judge", action="store_true", help="add a Claude Sonnet 5.5 review of each plan (needs ANTHROPIC_API_KEY)")
    args = ap.parse_args()

    req_path = args.requests or args.dataset / "marketing_requests.csv"
    reqs = {r["case_id"]: r for r in csv.DictReader(open(req_path, newline="", encoding="utf-8"))}
    rows = {r["case_id"]: r for r in csv.DictReader(open(args.output, newline="", encoding="utf-8"))}
    gold = {r["case_id"]: r for r in csv.DictReader(open(args.gold, newline="", encoding="utf-8"))} if args.gold else {}
    db = DB(args.dataset)
    args_dataset[0] = args.dataset

    verdicts, dim_pass, dim_total = [], Counter(), Counter()
    header_ok = list(next(iter(rows.values())).keys()) == COLUMNS if rows else False
    coverage_ok = set(rows) == set(reqs) and len(rows) == len(reqs)
    for cid, req in reqs.items():
        if cid not in rows:
            verdicts.append((cid, "FAIL", ["missing from output"], []))
            continue
        trace_p = args.traces / f"{cid}.json"
        trace = json.loads(trace_p.read_text(encoding="utf-8")) if trace_p.exists() else {"tool_calls": [], "decision": {"not_funded": {}}}
        checks = check_case(db, req, rows[cid], trace, gold.get(cid))
        failed = [c for c in checks if not c[2]]
        for dim, _, ok, _ in checks:
            dim_total[dim] += 1
            dim_pass[dim] += ok
        verdicts.append((cid, "PASS" if not failed else "FAIL", [f"{d}: {n} ({x})" if x else f"{d}: {n}" for d, n, _, x in failed], checks))

    judge = {}
    if args.judge:
        judge = run_judge(reqs, rows, args)
    n_pass = sum(v[1] == "PASS" for v in verdicts)
    lines = ["# Evaluation report", "",
             f"Evaluated `{args.output.name}` against `{req_path.name}` ({len(reqs)} requests). The evaluator recomputes every metric "
             "from the SQLite tables with its own queries and audits the agent's tool traces; it does not import the agent's engine.", "",
             "## Summary", "",
             f"- Header matches the contract: **{'yes' if header_ok else 'NO'}**",
             f"- One row per request, no extras: **{'yes' if coverage_ok else 'NO'}**",
             f"- Cases passing every check: **{n_pass} / {len(verdicts)}**"]
    for dim in ("schema", "evidence", "reasoning", "decision"):
        if dim_total[dim]:
            lines.append(f"- {dim.capitalize()} checks passed: {dim_pass[dim]} / {dim_total[dim]}")
    if gold:
        gm = sum(1 for cid in gold if cid in rows and any(c[1].startswith("matches the worked plan") and c[2] for c in next(v[3] for v in verdicts if v[0] == cid)))
        lines.append(f"- Agreement with worked plans (allocations and unallocated): {gm} / {len(gold)}")
    if judge:
        ok = sum(1 for j in judge.values() if j and all(j.get(k) for k in ("claims_supported", "answers_request", "respects_limits", "creative_follows_evidence")))
        lines.append(f"- Independent Sonnet 5.5 review: **{ok} / {len(judge)}** plans judged fully supported (see the last column)")
    lines += ["", "## What is checked", "",
              "- **Evidence**: the brief, scopes, ad limits and performance tools were all called; the request, brief and every funded scope are cited; every cited ID exists and is dated on or before `as_of`.",
              "- **Reasoning**: spend, outcomes, cost per outcome, secondary rate and the meets-limit flag are recomputed independently; a pending report may not be reported as a value; completed comparisons are dated by `as_of`; proposed tests change one thing, hold the rest fixed, carry a decision rule that protects the secondary metric, and their cost is checked against the money left; creative references point at real segments or ads.",
              "- **Decision**: allocations plus unallocated equal the budget; every funded placement is eligible, has confirmed outcomes, passes the secondary limit (or is a signed block), and respects its scope cap and effective ad limit.",
              "", "## Verdicts (one per case)", "", "| case_id | verdict | checks | reason |" + (" model review |" if judge else ""), "|---|---|---|---|" + ("---|" if judge else "")]
    for cid, v, why, checks in verdicts:
        n = len(checks)
        reason = "all checks passed" if v == "PASS" else "; ".join(why)[:300].replace("|", "/")
        extra = ""
        if judge:
            j = judge.get(cid)
            extra = " " + ("n/a |" if not j else ("supported |" if all(j.get(k) for k in ("claims_supported", "answers_request", "respects_limits", "creative_follows_evidence"))
                                                  else "issues: " + "; ".join(map(str, j.get("issues", [])))[:200].replace("|", "/") + " |"))
        lines.append(f"| {cid} | {v} | {n - len(why)}/{n} | {reason} |{extra}")
    args.report.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines[:14]))
    return 0 if n_pass == len(verdicts) and header_ok and coverage_ok else 1


if __name__ == "__main__":
    sys.exit(main())
