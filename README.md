# Campaign Budget Agent — "Are the campaigns working?"

An agent that reads a client's brief and campaign evidence and returns, per request, **which ads to fund, where,
and how to split the budget**, leaves unsupported money unallocated, cites its evidence, and, when asked,
proposes a priced and timed A/B test or a creative edit. Built on **Claude Sonnet 5.5** (`claude-sonnet-5-5`, Anthropic
Messages API) for reading and writing, with exact code for every number.

## 1. How to run

```bash
export ANTHROPIC_API_KEY=...            # Claude Sonnet 5.5 access
pip install -r code/requirements.txt    # Pillow (optional system tools: ffmpeg/ffprobe for video frames)
bash code/run_all.sh                    # tests → output.csv → evaluation.md → usage_report.md
python3 scripts/package_submission.py   # builds code.zip and chat_transcript.zip (repo-level helper)
```

| Command | Result |
|---|---|
| `python3 code/main.py --require-llm` | `output.csv` (500 rows), `code/evaluation/traces/*.json`, `run_usage.json`. Fails loudly if the key is missing or any model call errors. |
| `python3 code/main.py --require-llm --max-usd 2.0 --llm-tasks creative,test_design,rationale` | Budget-friendly run: only those model tasks, with a soft spend cap. Skipped calls fall back to the deterministic value and are listed in the usage report. |
| `python3 code/main.py --no-llm` | Deterministic fallback (no model calls). Used by tests and when no key exists. |
| `python3 code/evaluation/main.py [--judge]` | `evaluation/evaluation.md`: one verdict per case; `--judge` adds an independent Sonnet 5.5 review column. |
| `python3 code/evaluation/usage_report.py` | `evaluation/usage_report.md`: tokens and cost for the run that produced the CSV. |
| `python3 -m unittest discover -s code/tests` | Offline unit tests (no key needed). |

Inside `code.zip` these files sit at the archive root (same layout as the starter's `code/`); put `dataset/` beside the
extracted folder or one level above it. Model answers are cached by content hash in `.llm_cache/`, so a rerun is free and
byte-identical. `CAMPAIGN_AGENT_MODEL` selects the model (default `claude-sonnet-5-5`); `config/pricing.json` holds the prices
used for the cost report.


## 2. What the agent does

```
request ──► Toolbox (as_of-bounded, every call traced)
              get_brief · get_scopes · get_ad_limits · query_performance
              inspect_creative · view_media · get_ab_tests · get_peer_context · get_test_quotes
          ──► Claude Sonnet 5.5: read the request's own rules (cross-check)
          ──► Engine (exact code): pool deliveries → metrics → caps/limits → allocation
          ──► Report: metrics · completed comparisons · creative notes · priced test · evidence refs
          ──► Claude Sonnet 5.5: read media, write creative notes, design the test, write the rationale
          ──► output.csv row + evaluation/traces/<case>.json
```

**Division of labour.** The model *reads and writes* (free-text rules, signed quotes, images and video frames, creative ideas,
rationale). Code *computes and verifies* (money, rates, caps, dates). A model number is never trusted: each model output is
validated (JSON shape, and **every number must occur in the text it was given or be computed by the engine**), otherwise the
deterministic value is used and the rejection is counted in the usage report.

### Claude Sonnet 5.5 tasks (`campaign_agent/llm.py`, prompts in `prompts/`)

| Task | Input | Output | Validation |
|---|---|---|---|
| `directives` | request text | min outcomes, deadline, per-arm price, fees, intent flags | numbers must appear in the request; may only *fill gaps* the patterns missed, disagreements are logged and the pattern value kept |
| `quote` | signed test-quote text | slots: price, setup, sample size, supply, rate/day, review days, start | every number grounded in the quote; one invented number rejects the whole extraction |
| `image_detail` | still image or keyframes (resized JPEG) | what the viewer sees, on-image text, CTA position | text only; no numbers allowed beyond the inputs |
| `creative` | ad copy, segment CTA rates, image descriptions, peer ad | 1–3 evidence-tied recommendations | timestamps must exist in the data; source IDs must be real |
| `test_design` | funded ad, objective, secondary limit | two arms, varied element, held-fixed list, switching rule | exactly two arms, ≥3 held-fixed items, numbers grounded |
| `rationale` | request, computed facts, deterministic draft | ≤140-word explanation | numeric grounding; falls back to the draft |

### Engine (`campaign_agent/engine.py`, deterministic)
- **Cutoff discipline:** every tool filters on `as_of`; later snapshots, limits and test results are invisible.
- **Pooling:** deliveries per ad × market are pooled; the *latest settled* report at the cutoff is used; a pending count is `null`, never `0`.
- **Secondary limit:** exact rational arithmetic (`Fraction`), so a boundary value such as 10.00 % ≤ 10 % is decided correctly.
- **Constraints:** eligible scopes only, scope caps, effective-dated ad limits (superseded and future ones ignored), shared caps
  with dated revisions, minimum confirmed outcomes, indivisible signed blocks (at most one, projected at historical outcomes per dollar),
  per-ad contribution terms for net-value objectives, window mismatches, and extra checks such as zero misroutes.
- **Allocation:** greedy over qualifying placements ranked by the client's objective (cost per outcome, confirmed outcomes, or net value
  per dollar); the remainder stays unallocated with a stated reason.

### Media reading (`campaign_agent/media.py`)
Every creative inspection opens the real file: SHA-256, pixel size (Pillow), video duration/resolution/fps (`ffprobe`). With the
model on, stills and keyframes at the best-performing segment start are sent to Sonnet 5.5 (vision). Signed image-crop clearances
(e.g. "top 76 % of the height") are turned into an exact pixel box from the file's real size and the cropped view is described by the model.

### Priced and timed tests (`campaign_agent/testquote.py`)
Signed test quotes are read (patterns first, model for any other phrasing) into slots, then evaluated exactly: cost = two arms +
one-time fees; delivery days = ⌈sample ÷ rate per day⌉; result date = start + delivery days + review days; fit against the money left
after rollout, supply, and the request's date. With several slots the largest feasible sample is chosen; if none fits, the output says what
would change (extra budget, extra recipients, an earlier start).

### Completed comparisons
A/B results dated on or before `as_of` are summarised per arm (spend, outcomes, cost per outcome, secondary rate vs limit).
The finding states what was varied and what was held fixed, and if more than one element changed it says credit belongs to the whole ad,
not one element. Peer ads are treated as ideas, not proof.

## 3. Evaluation (`code/evaluation/`)

`evaluation/main.py` is independent of the engine: it re-queries the SQLite tables with its own SQL and audits `output.csv` and the saved traces.

| Dimension | Checks (per case) |
|---|---|
| Schema | header, 500 cases, all JSON columns parse, allocation fields |
| Evidence | required tools were called; request, brief and funded scopes cited; every cited ID exists and is **not dated after `as_of`**; creative inspected before recommending; quote terms cited are in the signed quote |
| Reasoning | spend, outcomes, cost per outcome, secondary rate and meets-limit flag **recomputed independently**; pending never shown as a value; completed comparisons dated by `as_of`; proposed tests change one thing with a protecting rule; quote arithmetic (cost, delivery days, result date, deadline) re-derived; image-crop box recomputed from the file; **every number in the rationale traceable** to the plan, request or records |
| Decision | allocations + unallocated = budget; each funded placement is eligible, confirmed, within the secondary limit, scope cap and effective ad limit |
| Model review (`--judge`) | Sonnet 5.5 audits claims vs evidence, whether the request was answered, limits, and over-crediting of creative changes |

Results of the shipped run: **500 / 500** cases pass (1,500 schema, 3,456 evidence, 2,491 reasoning, 3,671 decision checks);
**37 / 37** worked sample plans reproduced exactly (`evaluation/sample_validation.md`). Mutation tests (inflated allocation, edited metric)
are flagged as failures.

## 4. Design decisions and measured comparisons

| Question | What we compared | Outcome |
|---|---|---|
| Let the model do the arithmetic? | Code engine vs. the worked plans | Code reproduces **37/37** worked plans; model-only arithmetic was rejected because budgets/rates must be exact and auditable. |
| "Partial window" heuristic for reports | With vs. without, on the worked plans | With it 36/37 (case_27 wrong); removed → 37/37. |
| Trust model extraction of numbers? | Grounding guard on/off in unit tests | Guard rejects invented numbers (tests `test_invented_number_in_rationale_is_discarded`, `test_quote_with_invented_number_rejected`). |
| Quote-priced tests | Before: design only; now: priced, timed, slot choice | case_433 → accelerated slot, $22 of $30, result 2026-02-25 (standard slot would land 02-26, past the deadline). |
| Other models | Not run. Set `CAMPAIGN_AGENT_MODEL=<model>` and re-run `run_all.sh`; compare `evaluation.md` and `usage_report.md`. | — |

## 5. API key handling (nothing secret is shipped)
- The Anthropic API key is **never stored in code, config, prompts, traces, logs or the submission files**. `campaign_agent/llm.py` reads it only from the
  `ANTHROPIC_API_KEY` environment variable at run time, and sends it only in the request header to `api.anthropic.com`.
- `.env.example` is an empty template; real `.env` files are git-ignored (`code/.gitignore`) and are skipped by the packaging script.
- The model cache (`.llm_cache/`) holds prompts and answers only (no credentials) and is excluded from `code.zip`.
- `scripts/package_submission.py` scans every file going into `code.zip` and `chat_transcript.zip` for key-like strings (`sk-ant-...`) and aborts if one is found.
- To reproduce, set your own key in your shell (`export ANTHROPIC_API_KEY=...`); reviewers need their own key to re-run the model path. Without a key the code
  runs the deterministic fallback and says so in `usage_report.md`.

## 6. Known limitations
- Request rules are read by patterns plus a model cross-check; unusual phrasings could be missed (the model can fill gaps but cannot override a pattern value).
- Creative quality is checked for grounding (real timestamps, sources, pixel boxes), not for how good the idea is; the optional model review gives a second opinion.
- Greedy allocation is optimal for the data's per-placement caps; combinations with interacting caps beyond shared caps are not searched exhaustively.
- Prices in `config/pricing.json` come from third-party trackers; confirm against Anthropic's pricing page.

## 7. Layout
```
main.py                     entry point → output.csv
campaign_agent/             data · tools · directives · engine · testquote · media · report · llm · agent
prompts/                    one prompt per model task (+ judge)
evaluation/                 main.py (evaluator) · usage_report.py · evaluation.md · sample_validation.md · usage_report.md · traces/
tests/                      unit tests + offline fake model
config/pricing.json         token prices used for the cost report
run_all.sh · .env.example   one-command reproduction and an empty (secret-free) configuration template
```
