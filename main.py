#!/usr/bin/env python3
"""Generate campaign plans for every request and write output.csv.

    python3 code/main.py                    # deterministic run -> ./output.csv
    python3 code/main.py --require-llm      # Claude Sonnet 5.5 for every model task (needs ANTHROPIC_API_KEY in the environment)
    python3 code/main.py --llm-tasks creative,test_design,rationale --max-usd 2.0   # cheaper run with a spend cap
    python3 code/main.py --requests dataset/sample_marketing_requests.csv --out /tmp/sample_out.csv
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import csv
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from campaign_agent.agent import COLUMNS, run_case          # noqa: E402
from campaign_agent.data import Dataset                      # noqa: E402
from campaign_agent.llm import UsageLedger, build_reasoner, load_pricing   # noqa: E402


def main() -> int:
    repo = HERE.parent if (HERE.parent / "dataset").exists() or HERE.name == "code" else HERE
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dataset", type=Path, default=repo / "dataset")
    ap.add_argument("--requests", type=Path, default=None, help="default: <dataset>/marketing_requests.csv")
    ap.add_argument("--out", type=Path, default=repo / "output.csv")
    ap.add_argument("--traces", type=Path, default=HERE / "evaluation" / "traces")
    ap.add_argument("--usage-json", type=Path, default=HERE / "evaluation" / "run_usage.json")
    ap.add_argument("--no-llm", action="store_true", help="skip Claude Sonnet 5.5 (deterministic fallback only; for tests)")
    ap.add_argument("--require-llm", action="store_true", help="fail if the model is unavailable or any call errors")
    ap.add_argument("--llm-tasks", default="all", help="comma list of model tasks to run: directives,quote,test_design,creative,image_detail,"
                    "rationale (default: all). The others use the deterministic value.")
    ap.add_argument("--max-usd", type=float, default=None, help="soft spend cap for fresh model calls; once reached the remaining "
                    "calls are skipped (cached answers stay free) and the deterministic value is used. May overshoot by a few in-flight calls.")
    ap.add_argument("--workers", type=int, default=8, help="cases processed in parallel (model calls are I/O bound)")
    ap.add_argument("--cache", type=Path, default=HERE / ".llm_cache", help="content-addressed cache of model answers")
    args = ap.parse_args()

    ds = Dataset(args.dataset)
    req_path = args.requests or (args.dataset / "marketing_requests.csv")
    with open(req_path, newline="", encoding="utf-8") as fh:
        case_ids = [r["case_id"] for r in csv.DictReader(fh)]

    ledger = UsageLedger()
    pricing = load_pricing(HERE / "config" / "pricing.json")
    valid = {"directives", "quote", "test_design", "creative", "image_detail", "rationale"}
    tasks = None if args.llm_tasks == "all" else {t.strip() for t in args.llm_tasks.split(",") if t.strip()}
    if tasks is not None and not tasks <= valid:
        print(f"error: unknown --llm-tasks {sorted(tasks - valid)}; choose from {sorted(valid)}", file=sys.stderr)
        return 2
    rz = None if args.no_llm else build_reasoner(HERE / "prompts", ledger, args.cache, strict=False,
                                                 tasks=tasks, max_usd=args.max_usd, pricing=pricing)
    if rz is None and not args.no_llm:
        msg = "ANTHROPIC_API_KEY is not set: running the deterministic fallback (no model calls)."
        if args.require_llm:
            print("error: " + msg, file=sys.stderr)
            return 2
        print("warning: " + msg, file=sys.stderr)

    args.traces.mkdir(parents=True, exist_ok=True)
    for old in args.traces.glob("*.json"):
        old.unlink()

    def work(cid):
        return run_case(ds, cid, rz)

    done = 0
    rows = []
    with ThreadPoolExecutor(max_workers=max(1, args.workers if rz else 1)) as ex:
        for cid, (row, trace) in zip(case_ids, ex.map(work, case_ids)):
            rows.append(row)
            (args.traces / f"{cid}.json").write_text(json.dumps(trace, ensure_ascii=False, indent=1), encoding="utf-8")
            done += 1
            if done % 50 == 0:
                print(f"  {done}/{len(case_ids)} plans", file=sys.stderr)

    with open(args.out, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=COLUMNS, lineterminator="\n")
        w.writeheader()
        w.writerows(rows)

    ledger.requests_in_run = len(case_ids)
    usage = ledger.to_json()
    usage["mode"] = "llm" if rz else "deterministic"
    usage["model"] = rz.client.model if rz else None
    usage["pricing_usd_per_million_tokens"] = pricing
    usage["llm_tasks"] = sorted(tasks) if tasks is not None else "all"
    usage["max_usd"] = args.max_usd
    usage["spent_usd"] = round(ledger.fresh_cost_usd(pricing), 4)
    args.usage_json.write_text(json.dumps(usage, indent=1), encoding="utf-8")
    print(f"wrote {len(rows)} plans to {args.out} ({usage['mode']} mode)")
    if rz:
        u = ledger.to_json()
        print(f"model calls={sum(m['calls'] for m in u['models'].values())} (fresh {sum(m['fresh_calls'] for m in u['models'].values())}), "
              f"rejected outputs={u['rejected_outputs']}, errors={u['errors']}, spent=${usage['spent_usd']}, skipped={u['skipped_calls']}")
        if ledger.errors and args.require_llm:
            print("error: model calls failed:\n  " + "\n  ".join(ledger.errors[:5]), file=sys.stderr)
            return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
