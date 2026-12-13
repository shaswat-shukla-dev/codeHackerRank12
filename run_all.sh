#!/usr/bin/env bash
# One command from a fresh checkout to every scored artifact, using Claude Sonnet 5.5.
#   export ANTHROPIC_API_KEY=...        # required for the model-backed run
#   bash code/run_all.sh                # from the repo root (dataset/ beside code/)
# Optional knobs for a small API budget (all via environment variables):
#   MAX_USD=2.0                         # soft spend cap; once reached, remaining calls use the deterministic value
#   LLM_TASKS=creative,test_design,rationale   # run only these model tasks (default: all six)
#   JUDGE=1                             # also run the optional model review of the evaluator (extra cost; off by default)
set -euo pipefail
cd "$(dirname "$0")/.."
: "${ANTHROPIC_API_KEY:?Set ANTHROPIC_API_KEY to run with Claude Sonnet 5.5}"
export CAMPAIGN_AGENT_MODEL="${CAMPAIGN_AGENT_MODEL:-claude-sonnet-5-5}"

python3 -m unittest discover -s code/tests                      # offline unit tests (fake transport, no key used)
python3 code/main.py --require-llm ${MAX_USD:+--max-usd "$MAX_USD"} ${LLM_TASKS:+--llm-tasks "$LLM_TASKS"}                              # -> output.csv, evaluation/traces, evaluation/run_usage.json
python3 code/evaluation/main.py ${JUDGE:+--judge}                         # -> evaluation/evaluation.md (+ model review column)
python3 code/evaluation/usage_report.py                         # -> evaluation/usage_report.md
# validation against the 37 worked plans (sample requests), reported separately in evaluation/sample_validation.md
python3 code/main.py --requests dataset/sample_marketing_requests.csv --out /tmp/sample_output.csv \
    --traces /tmp/sample_traces --usage-json /tmp/sample_usage.json --no-llm
python3 code/evaluation/main.py --requests dataset/sample_marketing_requests.csv --output /tmp/sample_output.csv \
    --traces /tmp/sample_traces --gold dataset/sample_output.csv --report code/evaluation/sample_validation.md
echo "Done. Package with: python3 scripts/package_submission.py"
