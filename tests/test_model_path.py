"""Offline tests of the Claude Sonnet 5.5 code paths using tests/fake_model.py (never used for submitted output)."""
import json, sys, tempfile, unittest
from pathlib import Path
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "code")); sys.path.insert(0, str(Path(__file__).parent))
from campaign_agent import testquote
from campaign_agent.agent import run_case
from campaign_agent.data import Dataset
from campaign_agent.llm import AnthropicClient, Reasoner, UsageLedger, grounded, parse_json
from fake_model import fake_transport


def make(transport=fake_transport, strict=True):
    ledger = UsageLedger()
    cache = Path(tempfile.mkdtemp())
    return Reasoner(AnthropicClient("test", ledger, cache_dir=cache, transport=transport), ROOT / "code" / "prompts", strict=strict), ledger, cache


class ModelPath(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ds = Dataset(ROOT / "dataset")

    def test_grounding_guard(self):
        self.assertTrue(grounded("spend $55 and 12 outcomes", "55 and 12"))
        self.assertFalse(grounded("spend $56", "55"))

    def test_invented_number_in_rationale_is_discarded(self):
        rz, _, _ = make(lambda p: {"content": [{"type": "text", "text": "Fund everything for $999999."}], "usage": {"input_tokens": 1, "output_tokens": 1}})
        self.assertEqual(rz.write_rationale("Fund ad_01 $55.", "55", "q"), "Fund ad_01 $55.")
        self.assertEqual(rz.ledger.rejected, 1)

    def test_quote_with_invented_number_rejected(self):
        bad = {"content": [{"type": "text", "text": json.dumps({"slots": [{"name": "x", "min_per_arm": 777}]})}], "usage": {"input_tokens": 1, "output_tokens": 1}}
        rz, _, _ = make(lambda p: bad)
        self.assertIsNone(rz.extract_quote("Needs 16 per arm.", "2026-01-01"))

    def test_quote_priced_test_case_433(self):
        rz, ledger, _ = make()
        row, _ = run_case(self.ds, "case_433", rz)
        t = [c for c in json.loads(row["comparisons_json"]) if c["status"] == "proposed"][0]
        self.assertEqual((t["selected_slot"], t["estimated_cost_usd"], t["earliest_result_on"], t["fits_deadline"]),
                         ("accelerated", 22, "2026-02-25", True))
        self.assertEqual(ledger.errors, [])

    def test_cache_replay_is_free_and_identical(self):
        rz, ledger, cache = make()
        a, _ = run_case(self.ds, "case_52", rz)
        rz2, l2, _ = make(lambda p: 1 / 0)
        rz2.client.cache_dir = cache
        b, _ = run_case(self.ds, "case_52", rz2)
        self.assertEqual(a, b)
        self.assertEqual(sum(m.fresh_calls for m in l2.per_model.values()), 0)

    def test_model_error_falls_back_but_is_counted(self):
        rz, ledger, _ = make(lambda p: (_ for _ in ()).throw(RuntimeError("boom")), strict=False)
        row, _ = run_case(self.ds, "case_01", rz)
        self.assertTrue(json.loads(row["allocations_json"]))
        self.assertGreater(len(ledger.errors), 0)

    def test_task_filter_and_spend_cap(self):
        from campaign_agent.llm import Skipped
        ledger = UsageLedger()
        pricing = {"claude-sonnet-5-5": {"input": 2.0, "output": 10.0}}
        big = lambda p: {"content": [{"type": "text", "text": "ok"}], "usage": {"input_tokens": 1_000_000, "output_tokens": 0}}   # $2 per call
        c = AnthropicClient("test", ledger, cache_dir=Path(tempfile.mkdtemp()), transport=big, tasks={"rationale"}, max_usd=2.0, pricing=pricing)
        with self.assertRaises(Skipped):
            c.complete("creative", "s", [{"type": "text", "text": "a"}])          # task not selected: no call, no spend
        self.assertEqual(ledger.fresh_cost_usd(pricing), 0.0)
        c.complete("rationale", "s", [{"type": "text", "text": "a"}])               # allowed, costs $2 -> cap reached
        with self.assertRaises(Skipped):
            c.complete("rationale", "s", [{"type": "text", "text": "b"}])          # cap reached: skipped
        self.assertEqual(c.complete("rationale", "s", [{"type": "text", "text": "a"}]), "ok")   # cached replay is still free
        self.assertEqual(sum(ledger.skipped.values()), 2)
        self.assertEqual(ledger.errors, [])                                         # skipping is not an error

    def test_crop_box_from_pixels(self):
        row, _ = run_case(self.ds, "case_52", None)
        crop = [c for c in json.loads(row["creative_recommendations_json"]) if c["element"] == "image crop"][0]
        self.assertEqual(crop["reference"], "0,0–480×456 px of 480×600")

    def test_testquote_templates(self):
        s = testquote.parse_regex("Start February 22 and allow two more days after delivery. Standard costs $28 total, needs 24 assigned users per arm, "
                                  "has 30 available per arm in total, and delivers 12 per arm per day. Accelerated costs $22 total, needs 16 per arm, "
                                  "can deliver 16 per arm per day, and has 17 approved unique users per arm in total.", "2026-02-22")
        ev = testquote.evaluate(s, 30, "2026-02-25")
        self.assertEqual(ev["chosen"]["slot"], "accelerated")


if __name__ == "__main__":
    unittest.main()
