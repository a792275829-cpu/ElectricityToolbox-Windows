import os
import unittest
from unittest.mock import patch

from tools import build_500kv_position_candidates as offline
from tools.build_500kv_position_candidates import candidate_score, name_variants

TOOLBOX_TEST_TAGS = ()


class Build500kVPositionCandidatesTest(unittest.TestCase):
    def test_offline_ranking_uses_offline_suffixes_and_top_six(self):
        records = [dict(id=str(i), text="甲乙", confidence=i / 10, category="node") for i in range(9)]
        names = ["甲乙站", "甲乙陆上集控"]
        with patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND="rust"):
            ranked = offline.geometry.match_text_batch(names, records, variants=name_variants, limit=6)
        for name in names:
            self.assertEqual(ranked[name], offline.match_text_candidates(name, records)[:6])
        self.assertEqual([c.record["id"] for c in ranked[names[0]]], list("876543"))
        self.assertLess(ranked[names[1]][0].score, .9)

    def test_station_suffix_and_diagram_bus_suffix_match(self):
        self.assertGreaterEqual(candidate_score("丹霞站", "丹霞Y", "primary", "node"), 0.9)
        self.assertGreaterEqual(candidate_score("宝安换流站", "宝安B", "primary", "node"), 0.9)

    def test_meaningful_a_b_station_variants_are_preserved(self):
        self.assertIn("鹅凰a", name_variants("鹅凰A站"))
        self.assertNotIn("鹅凰", name_variants("鹅凰A站"))
        self.assertLess(candidate_score("鹅凰A站", "鹅凰B", "primary", "node"), 0.9)

    def test_known_ocr_alias_matches(self):
        self.assertGreaterEqual(candidate_score("鹊垌站", "鹊洞", "primary", "node"), 0.9)


if __name__ == "__main__":
    unittest.main()
