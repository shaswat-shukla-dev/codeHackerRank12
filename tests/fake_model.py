"""An offline stand-in for the Messages API, used ONLY by tests to exercise the model code paths.

It answers each task from the prompt text with simple deterministic logic, so tests can check
plumbing (prompts, parsing, grounding guards, cache, concurrency, usage ledger) without a key.
Its output is never used for a submitted run.
"""
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from campaign_agent import testquote                      # noqa: E402


def _text(payload):
    parts = payload["messages"][0]["content"]
    return "\n".join(b["text"] for b in parts if b["type"] == "text")


def fake_transport(payload):
    system, text = payload["system"], _text(payload)
    n_img = sum(b["type"] == "image" for b in payload["messages"][0]["content"])
    if "extract the rules" in system:
        q = text.split("REQUEST:\n", 1)[-1]
        m = re.search(r"at least (\d+) confirmed outcomes", q)
        out = {"min_outcomes": int(m.group(1)) if m else None, "result_deadline": None, "per_arm_media_usd": None,
               "one_time_fees_usd": None, "asks_for_test": bool(re.search(r"\btest\b|A/B", q)),
               "asks_for_creative_brief": "brief" in q, "uses_peer_reference": bool(re.search(r"peer|Ford Pro|Meesho|Dunkin", q))}
        body = json.dumps(out)
    elif "signed placement or test-slot quote" in system:
        as_of = text.split("\n", 1)[0].split(": ", 1)[1]
        body = json.dumps({"slots": testquote.parse_regex(text.split("QUOTE TEXT:\n", 1)[-1], as_of)})
    elif "design ONE two-arm" in system:
        facts = json.loads(text.split("FACTS:\n", 1)[-1])
        body = json.dumps({"arms": [f"Current {facts['funded_ad']}", f"{facts['funded_ad']} with one revised element"],
                           "varied": ["one creative element"],
                           "held_fixed": [facts["audience"], "offer", "CTA", "placement", "spend per arm"],
                           "decision_rule": f"Switch if the primary metric improves and {facts['secondary_metric']} stays within "
                                            f"{facts['secondary_limit_pct']}%; otherwise keep the current version."})
    elif "creative recommendations" in system:
        facts = json.loads(text.split("FACTS:\n", 1)[-1])
        recs = [dict(r, proposed_change=r["proposed_change"] + " (reviewed)") for r in facts["deterministic_notes"]][:2]
        body = json.dumps({"recommendations": recs})
    elif "inspect marketing images" in system:
        body = f"A marketing visual ({n_img} image(s)) with product and call to action."
    else:                                                  # rationale
        draft = text.split("DRAFT:\n", 1)[-1]
        body = draft[:600]
    return {"content": [{"type": "text", "text": body}], "usage": {"input_tokens": len(text) // 4 + 300 * n_img, "output_tokens": len(body) // 4}}
