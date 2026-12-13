"""Run with: python3 -m unittest discover -s code/tests"""
import csv, json, sys, unittest
from pathlib import Path
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "code"))
from campaign_agent.agent import run_case
from campaign_agent.data import Dataset
from campaign_agent.engine import rate_meets
from campaign_agent.directives import parse
from campaign_agent.tools import Toolbox


class Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ds = Dataset(ROOT / "dataset")

    def test_worked_plans_reproduced(self):
        gold = {r["case_id"]: r for r in csv.DictReader(open(ROOT / "dataset/sample_output.csv"))}
        for cid, g in gold.items():
            row, _ = run_case(self.ds, cid)
            key = lambda s: sorted((a["ad_variant_id"], a["scope"]["scope_id"], float(a["allocation_usd"])) for a in json.loads(s))
            self.assertEqual(key(row["allocations_json"]), key(g["allocations_json"]), cid)
            self.assertAlmostEqual(float(row["unallocated_budget_usd"]), float(g["unallocated_budget_usd"]), 2, cid)

    def test_no_evidence_after_cutoff(self):
        tb = Toolbox(self.ds, "case_01")
        for rec in tb.query_performance()["deliveries"]:
            for k in ("outcome", "secondary"):
                if rec[k]:
                    self.assertLessEqual(rec[k]["reported_on"], tb.as_of)

    def test_rate_boundary_is_exact(self):
        self.assertTrue(rate_meets(1, 10, "<=", "10"))
        self.assertFalse(rate_meets(11, 100, "<=", "10"))

    def test_directive_parsing(self):
        d = parse("Require at least 20 confirmed outcomes. Reservations are full-budget alternatives.", "2026-01-01")
        self.assertEqual(d.min_outcomes, 20)
        self.assertTrue(d.reservation_net)


if __name__ == "__main__":
    unittest.main()
