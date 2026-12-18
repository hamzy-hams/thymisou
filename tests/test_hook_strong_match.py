import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from memory_engine.hooks.runner import strong_match


class StrongMatchContract(unittest.TestCase):
    """strong_match must accept the list-shaped `match` payload actually emitted by Store.search."""

    def item(self, **match):
        base = {'partial': True, 'alias': False, 'phrase': False}
        base.update(match)
        return {'match': base}

    def test_list_shaped_match_from_store(self):
        self.assertTrue(strong_match(self.item(matched_terms=['graphify', 'agent'],
                                               missing_terms=['effective'], title_terms=['graphify'])))

    def test_no_title_anchor_rejected(self):
        self.assertFalse(strong_match(self.item(matched_terms=['agent'], missing_terms=['x'], title_terms=[])))

    def test_single_title_hit_on_long_prompt_rejected(self):
        missing = [f't{i}' for i in range(8)]
        self.assertFalse(strong_match(self.item(matched_terms=['file'], missing_terms=missing, title_terms=['file'])))

    def test_legacy_int_shape_still_accepted(self):
        self.assertTrue(strong_match(self.item(matched_terms=3, title_terms=2)))

    def test_full_match_kept(self):
        self.assertTrue(strong_match({'match': {'partial': False, 'title_terms': []}}))

    def test_defensive_edge_shapes(self):
        self.assertTrue(strong_match({'match': 'not-a-dict'}))
        self.assertFalse(strong_match(self.item(
            matched_terms=frozenset(['file']),
            missing_terms=None,
            unmatched_terms=frozenset(f't{i}' for i in range(8)),
            title_terms=frozenset(['file']),
        )))
        self.assertFalse(strong_match(self.item(matched_terms='invalid', missing_terms=None, title_terms='bad')))


if __name__ == '__main__':
    unittest.main()
