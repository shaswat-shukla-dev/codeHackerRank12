# Token usage and cost report

Run that produced the submitted `output.csv`: **deterministic mode**, **500 requests**.

## Full-run totals (everything that produced `output.csv`)

| Provider / model | Calls | of which cached replays | Input tokens | Output tokens | Est. cost (USD) |
|---|---|---|---|---|---|
| none | 0 | 0 | 0 | 0 | 0.0000 |

- Total tokens: **0**  (average **0** per request)
- Estimated total cost: **$0.0000**  (**$0.00000** per request)
- Billed in the last execution only (fresh API calls): 0 calls, 0 tokens, $0.0000. Cached replays reuse an identical earlier answer; their original tokens are counted in the totals above so the figure is the cost of producing this CSV from scratch.

## Reliability

- Model calls that errored: **0**
- Model outputs rejected by validation (ungrounded number, bad shape, unknown timestamp): **0** — each fell back to the deterministic value.

> **This run made no model calls** (no `ANTHROPIC_API_KEY` was available when it was generated), so the table above is zero.
> Re-run `python3 code/main.py --require-llm` with a key to regenerate `output.csv`, the traces, `evaluation.md` and this report with real Claude Sonnet 5.5 usage.
