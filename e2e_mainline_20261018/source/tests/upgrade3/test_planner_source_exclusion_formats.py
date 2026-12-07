"""Source exclusion decisions survive the chapter-to-coordinator boundary."""
from copy import deepcopy
import unittest

from optomind_research.runtime.upgrade3.progressive_review_plan import (
    ProgressivePlanError, ProgressiveReviewPlanner, _resolve_planner_handles,
    _resolve_source_handle, _source_values,
)


class SourceExclusionFormatsTests(unittest.TestCase):
    def setUp(self):
        self.identities = {"P0001": "paper-a", "P0002": "paper-b", "P0003": "paper-c"}
        self.routes = [{"source_handle": handle, "chapter_ids": ["CH01"]}
                       for handle in self.identities]

    def consume(self, exclusion, mapped=True):
        proposal = {"chapter_proposals": [{"chapter_id": "CH01", "purpose": "Compare designs",
                                          "excluded_source_handles": exclusion}]}
        original = deepcopy(proposal)
        args = (proposal, self.routes, [{"chapter_id": "CH01"}])
        attached = ProgressiveReviewPlanner._attach_routed_sources(
            *args, self.identities) if mapped else ProgressiveReviewPlanner._attach_routed_sources(*args)
        result = _resolve_planner_handles(attached, self.identities)["chapter_proposals"][0]
        self.assertEqual(proposal, original)
        self.assertEqual(result["source_ids"], ["paper-a", "paper-c"])
        self.assertEqual(result["excluded_source_ids"], ["paper-b"])
        self.assertEqual(result["purpose"], "Compare designs")
        return result

    def test_alias_and_reason_are_consumed_without_losing_other_sources(self):
        exclusion = [{"handle": "P0002", "reason": "Outside this chapter"}]
        self.assertEqual(self.consume(exclusion)["source_exclusion_notes"], exclusion)

    def test_decorated_known_handle_preserves_both_colon_styles(self):
        for item in ["P0002: belongs elsewhere", "P0002：belongs elsewhere"]:
            with self.subTest(item=item):
                self.assertEqual(self.consume([item])["source_exclusion_notes"], [item])

    def test_legacy_three_argument_call_and_valid_mixed_aliases(self):
        self.consume(["P0002"], mapped=False)
        self.assertEqual(_source_values([{"source_handle": "P0002", "paper_id": "paper-b"}]), ["P0002"])
        self.assertEqual(_resolve_source_handle({"handle": "P0002", "paper_id": "paper-b"}, self.identities), "paper-b")
        self.assertEqual(_source_values([{"reason": "not a source reference"}]), [])

    def test_conflicting_or_unknown_identity_does_not_become_an_exclusion(self):
        for item in [{"handle": "P0002", "paper_id": "paper-a"},
                     "P9999: unknown", "10.1234/unknown: do not split a DOI"]:
            with self.subTest(item=item), self.assertRaises(ProgressivePlanError):
                self.consume([item])


if __name__ == "__main__":
    unittest.main()
