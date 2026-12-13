"""The agent's retrieval tools.

Every call is appended to ``Toolbox.trace`` (tool name, arguments, the source IDs it
touched). The evaluator reads that trace to judge *how* the plan was grounded, not only
what the plan says.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from pathlib import Path

from . import media as media_io
from . import testquote
from .data import Dataset, report_order


def _latest(rows: List[Dict[str, Any]], as_of: str, date_key: str = "reported_on") -> Optional[Dict[str, Any]]:
    """Latest snapshot published on or before ``as_of`` (later snapshots do not exist yet)."""
    visible = [r for r in rows if r[date_key] <= as_of]
    if not visible:
        return None
    return max(visible, key=lambda r: (r[date_key], report_order(r.get("report_id", "0"))))


class Toolbox:
    def __init__(self, ds: Dataset, case_id: str):
        self.ds = ds
        self.case_id = case_id
        self.req = ds.requests[case_id]
        self.as_of = self.req["as_of"]
        self.trace: List[Dict[str, Any]] = []

    # ------------------------------------------------------------------ tracing
    def _log(self, tool: str, args: Dict[str, Any], sources: List[str], note: str = "") -> None:
        self.trace.append({"step": len(self.trace) + 1, "tool": tool, "args": args,
                           "sources": sorted(set(sources)), "note": note})

    # ------------------------------------------------------------------ tools
    def get_brief(self) -> Dict[str, Any]:
        """Client brief for the request's campaign plus the request's own limits."""
        brief = self.ds.briefs.get(self.req["campaign_id"], {})
        self._log("get_brief", {"campaign_id": self.req["campaign_id"]},
                  [self.case_id, self.req["campaign_id"]], brief.get("file", "missing brief"))
        return brief

    def get_scopes(self) -> List[Dict[str, Any]]:
        """Markets/audiences/placements for this case (client scopes carry eligibility and caps)."""
        scopes = self.ds.scopes_by_case.get(self.case_id, [])
        self._log("get_scopes", {"case_id": self.case_id}, [s["scope_id"] for s in scopes],
                  f"{len(scopes)} scopes, {sum(1 for s in scopes if s['eligible'])} eligible")
        return scopes

    def get_ad_limits(self) -> Dict[str, List[Dict[str, Any]]]:
        """Ad-specific limits split into currently effective and not-yet-effective/superseded."""
        scopes = self.ds.scopes_by_case.get(self.case_id, [])
        active: Dict[str, Dict[str, Any]] = {}
        other: List[Dict[str, Any]] = []
        rows: List[Dict[str, Any]] = []
        for s in scopes:
            rows.extend(self.ds.limits_by_scope.get(s["scope_id"], []))
        grouped: Dict[tuple, List[Dict[str, Any]]] = {}
        for r in rows:
            grouped.setdefault((r["scope_id"], r["ad_id"]), []).append(r)
        for key, lst in grouped.items():
            usable = [r for r in lst if r["effective_on"] <= self.as_of and r["reported_on"] <= self.as_of]
            if usable:
                best = max(usable, key=lambda r: (r["effective_on"], r["reported_on"], report_order(r["limit_id"])))
                active[f"{key[0]}|{key[1]}"] = best
            other.extend(r for r in lst if r is not (active.get(f"{key[0]}|{key[1]}")))
        self._log("get_ad_limits", {"case_id": self.case_id, "as_of": self.as_of},
                  [r["limit_id"] for r in rows], f"{len(active)} effective, {len(other)} superseded or future")
        return {"active": active, "other": other}

    def query_performance(self) -> Dict[str, Any]:
        """Per-delivery delivery, outcome and secondary-metric records visible at ``as_of``."""
        scopes = self.ds.scopes_by_case.get(self.case_id, [])
        success, metric = self.req["success_event"], self.req["secondary_metric"]
        out: List[Dict[str, Any]] = []
        sources: List[str] = []
        for s in scopes:
            for d in self.ds.deliveries_by_scope.get(s["scope_id"], []):
                if d["delivery_date"] > self.as_of:
                    continue
                oc = [r for r in self.ds.outcomes_by_delivery.get(d["delivery_id"], []) if r["stage"] == "outcome"]
                if any(r["event"] == success for r in oc):
                    oc = [r for r in oc if r["event"] == success]
                fn = [r for r in self.ds.outcomes_by_delivery.get(d["delivery_id"], []) if r["stage"] == "funnel"]
                sec = [r for r in self.ds.secondary_by_delivery.get(d["delivery_id"], []) if r["metric"] == metric]
                other_metrics = {r["metric"] for r in self.ds.secondary_by_delivery.get(d["delivery_id"], [])} - {metric}
                other = {}
                for om in other_metrics:
                    ol = _latest([r for r in self.ds.secondary_by_delivery[d["delivery_id"]] if r["metric"] == om], self.as_of)
                    if ol:
                        other[om] = ol
                o_latest = _latest(oc, self.as_of)
                s_latest = _latest(sec, self.as_of)
                funnel_latest: Dict[str, Dict[str, Any]] = {}
                for ev in {r["event"] for r in fn}:
                    fl = _latest([r for r in fn if r["event"] == ev], self.as_of)
                    if fl:
                        funnel_latest[ev] = fl
                rec = {"delivery": d, "scope_id": s["scope_id"], "outcome": o_latest, "secondary": s_latest,
                       "funnel": funnel_latest, "other_secondary": other,
                       "future_outcome": [r["report_id"] for r in oc if r["reported_on"] > self.as_of],
                       "future_secondary": [r["report_id"] for r in sec if r["reported_on"] > self.as_of]}
                out.append(rec)
                sources.append(d["delivery_id"])
                for r in (o_latest, s_latest, *other.values()):
                    if r:
                        sources.append(r["report_id"])
        self._log("query_performance", {"case_id": self.case_id, "as_of": self.as_of,
                                        "success_event": success, "secondary_metric": metric},
                  sources, f"{len(out)} deliveries visible; later snapshots withheld")
        return {"deliveries": out, "expected_window_days": self.ds.expected_window.get(metric)}

    def inspect_creative(self, ad_id: str) -> Dict[str, Any]:
        """Copy, CTA, the media file itself (opened and probed) and segment engagement visible at ``as_of``."""
        ad = self.ds.ads.get(ad_id, {})
        media = ad.get("media_path") or ""
        facts = media_io.read_facts(self.ds.media_file(ad_id)) if media else {"readable": False, "kind": "text_only"}
        kind = facts["kind"] if facts.get("readable") else ("text_only" if not media else "missing")
        segments: List[Dict[str, Any]] = []
        for s in self.ds.scopes_by_case.get(self.case_id, []):
            for d in self.ds.deliveries_by_scope.get(s["scope_id"], []):
                if d["ad_id"] == ad_id:
                    segments += [dict(v, scope_id=s["scope_id"]) for v in self.ds.video_by_delivery.get(d["delivery_id"], [])
                                 if v["reported_on"] <= self.as_of]
        self._log("inspect_creative", {"ad_id": ad_id}, [ad_id] + [v["segment_report_id"] for v in segments],
                  f"{kind}; media read={facts.get('readable')}; {len(segments)} segment rows")
        return {"ad_id": ad_id, "copy": ad.get("ad_copy"), "cta": ad.get("cta"), "media_path": media,
                "kind": kind, "media": facts, "segments": segments, "brand": ad.get("brand"), "ad_source": ad.get("ad_source")}

    def view_media(self, ad_id: str, at_ms: Optional[int] = None, crop_top_pct: Optional[float] = None) -> List[bytes]:
        """JPEG(s) a vision model can look at: the still, or the video frame at ``at_ms`` (plus the opening frame)."""
        path = self.ds.media_file(ad_id)
        frames: List[bytes] = []
        if path is not None:
            if path.suffix.lower() in media_io.VIDEO_EXT:
                for t in sorted({0, at_ms or 0}):
                    fr = media_io.keyframe(path, t)
                    if fr:
                        frames.append(fr)
            else:
                fr = media_io.image_for_model(path, crop_top_pct)
                if fr:
                    frames.append(fr)
        self._log("view_media", {"ad_id": ad_id, "at_ms": at_ms, "crop_top_pct": crop_top_pct}, [ad_id],
                  f"{len(frames)} image(s) prepared for the vision model")
        return frames

    def get_test_quotes(self) -> List[Dict[str, Any]]:
        """Signed test-slot quotes in force at ``as_of`` (the effective ad limit whose text prices a test)."""
        found = []
        for key, lim in self.get_ad_limits_cached()["active"].items():
            if re.search(r"\barm\b", lim["reason"] or "", re.I):
                found.append({"limit_id": lim["limit_id"], "scope_id": lim["scope_id"], "ad_id": lim["ad_id"],
                              "reason": lim["reason"], "slots": testquote.parse_regex(lim["reason"], self.as_of)})
        self._log("get_test_quotes", {"case_id": self.case_id, "as_of": self.as_of}, [q["limit_id"] for q in found],
                  f"{len(found)} quote text(s); {sum(len(q['slots']) for q in found)} slot(s) read")
        return found

    def get_ad_limits_cached(self) -> Dict[str, Any]:
        if not hasattr(self, "_limits"):
            self._limits = self.get_ad_limits()
        return self._limits

    def get_ab_tests(self, delivery_ids: List[str]) -> Dict[str, List[Dict[str, Any]]]:
        """Completed comparisons reported on or before ``as_of`` whose arms use these deliveries."""
        found: Dict[str, List[Dict[str, Any]]] = {}
        for did in delivery_ids:
            for r in self.ds.ab_by_delivery.get(did, []):
                if r["reported_on"] <= self.as_of:
                    found.setdefault(r["comparison_id"], [])
        for cid in list(found):
            found[cid] = [r for r in self.ds.ab_by_comparison[cid] if r["reported_on"] <= self.as_of]
        self._log("get_ab_tests", {"delivery_ids": len(delivery_ids), "as_of": self.as_of},
                  list(found), f"{len(found)} completed comparisons")
        return found

    def get_peer_context(self) -> Dict[str, Any]:
        """Peer ads for the campaign and any reference delivery the request names."""
        camp = self.req["campaign_id"]
        peers = [a for a in self.ds.ads.values() if a["campaign_id"] == camp and a["ad_source"] == "peer"]
        ref = re.search(r"(delivery_\d+) as the reference extract", self.req["question"])
        ref_rows: List[Dict[str, Any]] = []
        if ref and ref.group(1) in self.ds.deliveries:
            d = self.ds.deliveries[ref.group(1)]
            ref_rows = [{
                "delivery": d,
                "scope": self.ds.scopes.get(d["scope_id"]),
                "ad": self.ds.ads.get(d["ad_id"]),
                "outcomes": [r for r in self.ds.outcomes_by_delivery.get(d["delivery_id"], []) if r["reported_on"] <= self.as_of],
                "secondary": [r for r in self.ds.secondary_by_delivery.get(d["delivery_id"], []) if r["reported_on"] <= self.as_of],
            }]
        self._log("get_peer_context", {"campaign_id": camp, "reference": ref.group(1) if ref else None},
                  [a["ad_id"] for a in peers] + ([ref.group(1)] if ref else []),
                  f"{len(peers)} peer ads, {len(ref_rows)} reference extract")
        return {"peer_ads": peers, "reference": ref_rows}
