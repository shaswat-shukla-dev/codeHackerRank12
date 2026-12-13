# Evaluation report

Evaluated `so.csv` against `sample_marketing_requests.csv` (37 requests). The evaluator recomputes every metric from the SQLite tables with its own queries and audits the agent's tool traces; it does not import the agent's engine.

## Summary

- Header matches the contract: **yes**
- One row per request, no extras: **yes**
- Cases passing every check: **37 / 37**
- Schema checks passed: 111 / 111
- Evidence checks passed: 265 / 265
- Reasoning checks passed: 168 / 168
- Decision checks passed: 377 / 377
- Agreement with worked plans (allocations and unallocated): 37 / 37

## What is checked

- **Evidence**: the brief, scopes, ad limits and performance tools were all called; the request, brief and every funded scope are cited; every cited ID exists and is dated on or before `as_of`.
- **Reasoning**: spend, outcomes, cost per outcome, secondary rate and the meets-limit flag are recomputed independently; a pending report may not be reported as a value; completed comparisons are dated by `as_of`; proposed tests change one thing, hold the rest fixed, carry a decision rule that protects the secondary metric, and their cost is checked against the money left; creative references point at real segments or ads.
- **Decision**: allocations plus unallocated equal the budget; every funded placement is eligible, has confirmed outcomes, passes the secondary limit (or is a signed block), and respects its scope cap and effective ad limit.

## Verdicts (one per case)

| case_id | verdict | checks | reason |
|---|---|---|---|
| case_01 | PASS | 33/33 | all checks passed |
| case_02 | PASS | 25/25 | all checks passed |
| case_03 | PASS | 22/22 | all checks passed |
| case_04 | PASS | 20/20 | all checks passed |
| case_05 | PASS | 25/25 | all checks passed |
| case_06 | PASS | 26/26 | all checks passed |
| case_07 | PASS | 27/27 | all checks passed |
| case_08 | PASS | 23/23 | all checks passed |
| case_09 | PASS | 25/25 | all checks passed |
| case_10 | PASS | 27/27 | all checks passed |
| case_11 | PASS | 28/28 | all checks passed |
| case_12 | PASS | 24/24 | all checks passed |
| case_13 | PASS | 15/15 | all checks passed |
| case_14 | PASS | 25/25 | all checks passed |
| case_15 | PASS | 20/20 | all checks passed |
| case_16 | PASS | 30/30 | all checks passed |
| case_17 | PASS | 26/26 | all checks passed |
| case_18 | PASS | 27/27 | all checks passed |
| case_19 | PASS | 20/20 | all checks passed |
| case_20 | PASS | 27/27 | all checks passed |
| case_21 | PASS | 24/24 | all checks passed |
| case_22 | PASS | 25/25 | all checks passed |
| case_23 | PASS | 24/24 | all checks passed |
| case_24 | PASS | 29/29 | all checks passed |
| case_25 | PASS | 20/20 | all checks passed |
| case_26 | PASS | 29/29 | all checks passed |
| case_27 | PASS | 28/28 | all checks passed |
| case_28 | PASS | 30/30 | all checks passed |
| case_29 | PASS | 20/20 | all checks passed |
| case_30 | PASS | 28/28 | all checks passed |
| case_31 | PASS | 29/29 | all checks passed |
| case_32 | PASS | 25/25 | all checks passed |
| case_33 | PASS | 24/24 | all checks passed |
| case_34 | PASS | 19/19 | all checks passed |
| case_35 | PASS | 21/21 | all checks passed |
| case_636 | PASS | 26/26 | all checks passed |
| case_637 | PASS | 25/25 | all checks passed |
