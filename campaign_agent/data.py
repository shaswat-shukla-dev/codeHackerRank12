"""Read-only access to the supplied dataset (SQLite tables, briefs, media)."""
from __future__ import annotations

import csv
import re
import sqlite3
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional


def _num(s: str) -> int:
    m = re.search(r"(\d+)\s*$", s)
    return int(m.group(1)) if m else 0


class Dataset:
    """Loads every table into memory once (the whole corpus is ~26 MB)."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.requests: Dict[str, Dict[str, str]] = {}
        self.scopes: Dict[str, Dict[str, Any]] = {}
        self.scopes_by_case: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        self.ads: Dict[str, Dict[str, Any]] = {}
        self.deliveries: Dict[str, Dict[str, Any]] = {}
        self.deliveries_by_scope: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        self.outcomes_by_delivery: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        self.secondary_by_delivery: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        self.limits_by_scope: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        self.ab_by_comparison: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        self.ab_by_delivery: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        self.video_by_delivery: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        self.briefs: Dict[str, Dict[str, Any]] = {}
        self.expected_window: Dict[str, int] = {}
        self._load()

    # ------------------------------------------------------------------ loading
    def _rows(self, db: str, table: str) -> List[Dict[str, Any]]:
        con = sqlite3.connect(f"file:{self.root / (db + '.sqlite')}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in con.execute(f"SELECT * FROM {table}")]
        finally:
            con.close()

    def _load(self) -> None:
        for r in self._rows("case_scopes", "case_scopes"):
            self.scopes[r["scope_id"]] = r
            if r["case_id"]:
                self.scopes_by_case[r["case_id"]].append(r)
        for r in self._rows("ads", "ads"):
            self.ads[r["ad_id"]] = r
        for r in self._rows("delivery_report", "delivery_report"):
            self.deliveries[r["delivery_id"]] = r
            self.deliveries_by_scope[r["scope_id"]].append(r)
        for r in self._rows("outcome_reports", "outcome_reports"):
            self.outcomes_by_delivery[r["delivery_id"]].append(r)
        windows: Dict[str, Counter] = defaultdict(Counter)
        for r in self._rows("secondary_reports", "secondary_reports"):
            self.secondary_by_delivery[r["delivery_id"]].append(r)
            windows[r["metric"]][r["window_days"]] += 1
        # the measurement window of a metric is the one most of its reports use
        self.expected_window = {m: c.most_common(1)[0][0] for m, c in windows.items()}
        for r in self._rows("ad_limits", "ad_limits"):
            self.limits_by_scope[r["scope_id"]].append(r)
        for r in self._rows("ab_tests", "ab_tests"):
            self.ab_by_comparison[r["comparison_id"]].append(r)
            self.ab_by_delivery[r["delivery_id"]].append(r)
        for r in self._rows("video_segment_metrics", "video_segment_metrics"):
            self.video_by_delivery[r["delivery_id"]].append(r)
        self._load_requests()
        self._load_briefs()

    def _load_requests(self) -> None:
        for name in ("sample_marketing_requests.csv", "marketing_requests.csv"):
            p = self.root / name
            if p.exists():
                with open(p, newline="", encoding="utf-8") as fh:
                    for row in csv.DictReader(fh):
                        self.requests.setdefault(row["case_id"], row)

    def _load_briefs(self) -> None:
        for p in sorted((self.root / "campaign_briefs").glob("*.md")):
            text = p.read_text(encoding="utf-8")
            m = re.search(r"Campaign ID\*\*\s*`(campaign_\d+)`", text)
            if not m:
                continue
            title = text.splitlines()[0].lstrip("# ").strip()
            budget = re.search(r"Total budget\*\*\s*USD\s*([\d,\.]+)", text)
            testing = re.search(r"Testing allowance\*\*\s*Up to USD\s*([\d,\.]+)", text)
            deadline = re.search(r"Decision deadline\*\*\s*(.+)", text)
            primary = re.search(r"Primary metric\*\*\s*(.+)", text)
            outcome = re.search(r"Qualifying outcome\*\*\s*(.+)", text)
            about = re.search(r"## What the campaign is about\s+(.+?)\n\n", text, re.S)
            self.briefs[m.group(1)] = {
                "campaign_id": m.group(1),
                "file": p.name,
                "title": title,
                "about": about.group(1).strip() if about else "",
                "primary_metric": primary.group(1).strip() if primary else "",
                "qualifying_outcome": outcome.group(1).strip() if outcome else "",
                "total_budget_usd": float(budget.group(1).replace(",", "")) if budget else None,
                "testing_allowance_usd": float(testing.group(1).replace(",", "")) if testing else None,
                "decision_deadline": deadline.group(1).strip() if deadline else "",
            }

    # ------------------------------------------------------------------ helpers
    def media_file(self, ad_id: str) -> Optional[Path]:
        ad = self.ads.get(ad_id)
        if ad and ad.get("media_path"):
            p = self.root / ad["media_path"]
            return p if p.exists() else None
        return None


def report_order(report_id: str) -> int:
    return _num(report_id)
