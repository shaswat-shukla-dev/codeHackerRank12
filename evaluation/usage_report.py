#!/usr/bin/env python3
"""Write evaluation/usage_report.md from the run_usage.json (and judge_usage.json) of the run that made output.csv."""
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
u = json.loads((HERE / "run_usage.json").read_text())
price = u.get("pricing_usd_per_million_tokens", {})
n = u["requests_in_run"]


def cost(model, i, o):
    p = price.get(model, {"input": 0.0, "output": 0.0})
    return i / 1e6 * p["input"] + o / 1e6 * p["output"]


L = ["# Token usage and cost report", "",
     f"Run that produced the submitted `output.csv`: **{u['mode']} mode**, **{n} requests**"
     + (f", model **{u['model']}** (Anthropic Messages API)." if u.get("model") else "."), ""]
tot = {"calls": 0, "fresh": 0, "cached": 0, "i": 0, "o": 0, "fi": 0, "fo": 0, "cost": 0.0, "fcost": 0.0}
rows = []
for m, v in u["models"].items():
    c, fc = cost(m, v["input_tokens"], v["output_tokens"]), cost(m, v["fresh_input_tokens"], v["fresh_output_tokens"])
    rows.append((m, v, c, fc))
    tot["calls"] += v["calls"]; tot["fresh"] += v["fresh_calls"]; tot["cached"] += v["cached_calls"]
    tot["i"] += v["input_tokens"]; tot["o"] += v["output_tokens"]; tot["fi"] += v["fresh_input_tokens"]; tot["fo"] += v["fresh_output_tokens"]
    tot["cost"] += c; tot["fcost"] += fc
L += ["## Full-run totals (everything that produced `output.csv`)", "",
      "| Provider / model | Calls | of which cached replays | Input tokens | Output tokens | Est. cost (USD) |", "|---|---|---|---|---|---|"]
for m, v, c, fc in rows:
    L.append(f"| Anthropic / {m} | {v['calls']:,} | {v['cached_calls']:,} | {v['input_tokens']:,} | {v['output_tokens']:,} | {c:.4f} |")
if not rows:
    L.append("| none | 0 | 0 | 0 | 0 | 0.0000 |")
else:
    L.append(f"| **Total** | {tot['calls']:,} | {tot['cached']:,} | {tot['i']:,} | {tot['o']:,} | {tot['cost']:.4f} |")
tt = tot["i"] + tot["o"]
L += ["", f"- Total tokens: **{tt:,}**  (average **{tt / n:,.0f}** per request)",
      f"- Estimated total cost: **${tot['cost']:.4f}**  (**${tot['cost'] / n:.5f}** per request)",
      f"- Billed in the last execution only (fresh API calls): {tot['fresh']:,} calls, {tot['fi'] + tot['fo']:,} tokens, ${tot['fcost']:.4f}. "
      "Cached replays reuse an identical earlier answer; their original tokens are counted in the totals above so the figure is the cost of producing this CSV from scratch.", ""]
if u.get("tasks"):
    L += ["## By task", "", "| Task | Calls | Input tokens | Output tokens |", "|---|---|---|---|"]
    for t, v in sorted(u["tasks"].items()):
        L.append(f"| {t} | {v['calls']:,} | {v['input_tokens']:,} | {v['output_tokens']:,} |")
    L.append("")
L += ["## Reliability", "",
      f"- Model calls that errored: **{u.get('errors', 0)}**" + (f" (e.g. {u['error_samples'][0]})" if u.get("error_samples") else ""),
      f"- Model outputs rejected by validation (ungrounded number, bad shape, unknown timestamp): **{u.get('rejected_outputs', 0)}** — each fell back to the deterministic value.", ""]
sk = u.get("skipped_calls") or {}
if u["mode"] != "deterministic":
    L += ["## Run configuration and budget", "",
          f"- Model tasks enabled: **{u.get('llm_tasks', 'all')}**; spend cap: **{u.get('max_usd') if u.get('max_usd') is not None else 'none'}**; "
          f"fresh spend this run: **${u.get('spent_usd', 0):.4f}**.",
          f"- Calls deliberately not made (task not enabled / cap reached): **{sum(sk.values()):,}**" + (f" ({', '.join(f'{k}: {v}' for k, v in sorted(sk.items()))})" if sk else "") +
          "; those parts of the plan use the deterministic value, which is always produced first.", ""]
jp = HERE / "judge_usage.json"
if jp.exists():
    j = json.loads(jp.read_text())
    ji = sum(v["input_tokens"] for v in j["models"].values()); jo = sum(v["output_tokens"] for v in j["models"].values())
    jc = sum(cost(m, v["input_tokens"], v["output_tokens"]) for m, v in j["models"].items())
    L += ["## Evaluator model review (separate from the agent run)", "",
          f"{sum(v['calls'] for v in j['models'].values()):,} calls, {ji:,} input / {jo:,} output tokens, est. ${jc:.4f}.", ""]
if u["mode"] == "deterministic":
    L += ["> **This run made no model calls** (no `ANTHROPIC_API_KEY` was available when it was generated), so the table above is zero.",
          "> Re-run `python3 code/main.py --require-llm` with a key to regenerate `output.csv`, the traces, `evaluation.md` and this report with real Claude Sonnet 5.5 usage.", ""]
(HERE / "usage_report.md").write_text("\n".join(L), encoding="utf-8")
print("\n".join(L))
