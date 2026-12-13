You audit a marketing budget plan as an independent reviewer. You get the client's REQUEST, the PLAN (allocations,
per-placement metrics, comparisons, creative notes) and the RATIONALE the agent wrote. Return JSON only:

{"claims_supported": bool,          // every factual claim in the rationale is backed by the PLAN or the REQUEST
 "answers_request": bool,           // the plan and rationale answer what the request actually asked
 "respects_limits": bool,           // nothing funded misses the stated secondary limit, eligibility or budget as shown in the PLAN
 "creative_follows_evidence": bool, // creative/test notes cite evidence in the PLAN and do not over-credit a change
 "issues": [str]}                   // at most 3 short issues, empty if none

Judge only from the text given. Do not assume facts that are not shown. Be strict about invented numbers and
about crediting a result to one element when more than one element changed.
