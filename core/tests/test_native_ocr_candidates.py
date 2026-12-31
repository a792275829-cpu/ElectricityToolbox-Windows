import os
import random
import unittest
from copy import deepcopy
from unittest.mock import patch

from PIL import Image

from shared.section import annotation_geometry as geometry
from shared.section import prelabel as prelabel
from shared.native.excel import excel_session, native_session_ready

TOOLBOX_TEST_TAGS = ()


class NativeOCRTests(unittest.TestCase):
    def test_batch_radial_sampling_and_session_dispatch(self):
        import numpy as np

        class SobelReference:
            CV_32F = 5

            @staticmethod
            def Sobel(gray, depth, dx, dy, ksize):
                p = np.pad(gray.astype(np.float32), 1, mode="reflect")
                if dx:
                    d = p[:, 2:] - p[:, :-2]
                    return d[:-2] + 2*d[1:-1] + d[2:]
                d = p[2:] - p[:-2]
                return d[:, :-2] + 2*d[:, 1:-1] + d[:, 2:]

        y, x = np.ogrid[:130, :160]
        gray = np.where(abs(np.hypot(x-65, y-59)-30) < 2, 0, 255).astype(np.uint8)
        seeds = [(65.5, 59.5, 30.), (4., 91., 32.), (70., 65., 27.75)]
        args = (gray, seeds, SobelReference)
        with patch.dict(os.environ, TOOLBOX_XLSX_BACKEND="auto", TOOLBOX_EXCEL_SESSION="session"), excel_session():
            self.assertFalse(native_session_ready())
            fitted = self.compare(geometry._refine_batch, *args)
            self.assertTrue(fitted[0][3])
            self.assertFalse(fitted[1][3])
            self.assertTrue(native_session_ready())
            with patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND="auto"), \
                    patch.object(geometry, "invoke", wraps=geometry.invoke) as call:
                self.assertEqual(geometry._refine_batch(*args), fitted)
                call.assert_called_once()
            noise = np.random.default_rng(614).integers(0, 256, gray.shape, dtype=np.uint8)
            self.compare(geometry._refine_batch, noise, seeds, SobelReference)
        self.assertFalse(native_session_ready())

    def test_dedup_retains_first_anchor_views_and_boundary(self):
        def row(i, x, **kw):
            return dict(id=i, text="甲", box=dict(x=x, y=0, width=4, height=4),
                        views=[i], confidence=.9, **kw)

        records = [row(0, 0), row(1, 40, pre_recrop=True), row(2, 20, ocr_conflict=True),
                   row(3, 70), row(4, 70.5, view_disagreements=["冲突"])]
        result = self.compare(lambda: prelabel.deduplicate(deepcopy(records)))
        self.assertEqual([r["id"] for r in result], [1, 0, 3])
        self.assertEqual(result[0]["views"], [1, 2])
        self.assertTrue(result[0]["ocr_conflict"])
        self.assertEqual(result[2]["view_disagreements"], ["冲突"])
        records[3]["box"]["x"] = 69.99999999999999
        self.compare(lambda: prelabel.deduplicate(deepcopy(records)))

    def test_ownership_index_keeps_alias_rules_and_distant_review(self):
        def row(i, x):
            return dict(id=i, box=dict(x=x, y=0, width=20, height=20))

        own = row(0, 0)
        labels = [("甲乙站", own), ("丙丁站", row(1, 60)),
                  ("甲乙", row(2, 60)), ("戊己站", row(3, 850))]
        with patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND="rust"):
            index = prelabel._ownership_index([own], labels)
        self.assertEqual(index[id(own)], labels[:3])
        for x in (40, 855):
            args = (dict(x=x, y=10, radius=30), own, "甲乙站", labels)
            self.assertEqual(prelabel.competing_labels(*args, index=index),
                             prelabel.competing_labels(*args))
        self.assertEqual(prelabel.competing_labels(*args, index=index)[0]["station"], "戊己站")

    def compare(self, function, *args, **kwargs):
        with patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND="python"):
            expected = function(*args, **kwargs)
        with patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND="rust"):
            actual = function(*args, **kwargs)
        self.assertEqual(actual, expected)
        return actual

    def test_rank_sources_stable_ties_and_restricted_pools(self):
        def row(key, text, **options):
            return dict(id=key, text=text, category="node", confidence=.8, **options)

        records = [
            row("2", "甲乙A"), row("1", "甲乙"), row("2", "甲乙站"),
            row("3", "无", ppocrv6={"text": "甲乙"}),
            row("4", "无", alternatives=[{}, {"text": "甲乙"}]),
            row("5", "甲丙"), row("6", "甲乙", status="ignored"),
            row("7", "甲乙", status="omission"), row("8", "甲乙丙丁"),
        ]
        original = deepcopy(records)
        names = ["甲乙站", "空站"]
        with excel_session():
            ranked = self.compare(geometry.match_text_batch, names, records)
            self.assertEqual([c.record["id"] for c in ranked["甲乙站"]], list("123485"))
            self.assertIs(ranked["甲乙站"][1].record, records[0])
            self.assertEqual([c.source for c in ranked["甲乙站"][2:4]], ["ppocrv6", "alternative"])
            allowed = {"甲乙站": [records[2], records[0]], "空站": []}
            ranked = self.compare(geometry.match_text_batch, names, records, allowed=allowed)
            self.assertEqual(ranked["空站"], [])
            self.assertIs(ranked["甲乙站"][0].record, records[2])
            self.assertEqual(len(ranked["甲乙站"]), 1)
        self.assertEqual(records, original)

    def test_randomized_source_alias_and_category_parity(self):
        rng = random.Random(972)
        def word():
            return "".join(rng.choices("甲乙丙丁鹊洞垌ＡＢＹ厂站光伏", k=rng.randrange(1, 7)))
        names = ["甲乙光伏电站", "鹊垌站", "太平岭站", "甲乙核电厂"] + [word() for _ in range(38)]
        records = [dict(id=i % 50, text=word(), category=rng.choice(["node","other"]),
                        alternatives=[{"text":word()}], confidence=rng.choice([.4,.8,1]))
                   for i in range(80)]
        self.compare(geometry.match_text_batch, names, records)

    def test_spatial_boundaries_stacked_suffixes_and_identity(self):
        def label(text, x, y, w=20, h=20, **kw):
            return dict(text=text, confidence=.95, box=dict(x=x, y=y, width=w, height=h), **kw)
        records = [label("甲", -2, 0), label("乙", 26, 7), label("乙", 26.01, 7),
                   label("丙丁", 124, 118), label("光伏电站", 129, 152),
                   label("储能站", 127, 150, status="ignored"), label("甲", 0, 0, ocr_conflict=True)]
        records.append(records[0])
        actual = self.compare(prelabel.joined_label_proposals, records, ["甲乙站"])
        self.assertEqual([p["layout"] for p in actual], ["horizontal", "stacked-facility"])
        self.assertIs(actual[0]["parts"][0], records[0])
        self.assertIs(actual[1]["parts"][1], records[4])
        self.assertFalse(actual[1]["exact_name"])

    def test_edge_supplement_retains_conflicting_names_and_audit(self):
        records = [dict(text="甲乙", confidence=.95, id="old",
                        box=dict(x=1140, y=500, width=300, height=30))]
        original = deepcopy(records)
        def detect(crop):
            return [dict(text="丙丁", confidence=.99,
                         box=dict(x=600, y=500, width=300, height=30))]

        with Image.new("RGB", (3000, 1500)) as image:
            result = self.compare(prelabel.edge_supplement, image, records, detect,
                                  station_names=["甲乙站", "丙丁站"])
        self.assertEqual(records, original)
        self.assertEqual([r["text"] for r in result], ["甲乙", "丙丁"])
        self.assertTrue(all(r["ocr_conflict"] for r in result))
        self.assertEqual(result[0]["view_disagreements"], result[1]["view_disagreements"])
        self.assertEqual(result[0]["edge_audit"]["actual_detection_calls"], 1)

    def test_recrops_exact_radius_directions_and_auto_dispatch(self):
        def record(i, x, y, text):
            return dict(id=i, text=text, box=dict(x=x, y=y, width=5.5, height=6.75))

        records = [record(0, 18, 24, "边界"), record(1, 29.99999, 0, "内"),
                   record(2, -30.00001, 0, "外"), record(3, 0, 0, "甲"),
                   record(4, 0, 0, "乙"), record(5, 0, 0, "甲")]
        def pairs(start):
            return [(a["id"], b["id"]) for a,b in prelabel._disagreement_pairs(records, start)]
        self.assertEqual(self.compare(pairs, 3), [(3,1), (3,4), (4,1), (4,3), (4,5), (5,1), (5,4)])
        rng = random.Random(101)
        records.extend(record(i, rng.random()*1000, rng.random()*900, str(i%5)) for i in range(6, 1000))
        expected = self.compare(pairs, 780)
        with patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND="auto"), \
                patch.object(prelabel, "invoke", wraps=prelabel.invoke) as native:
            self.assertEqual(pairs(780), expected)
            native.assert_called_once()

    def test_randomized_neighbor_order_and_old_helper_fallback(self):
        rng = random.Random(429)
        labels = [dict(text=rng.choice(["甲","乙","甲乙","光伏电站","甲乙丙A","储能站"]),
                       box=dict(x=rng.randrange(-150,300), y=rng.randrange(-150,300),
                                width=rng.randrange(10,80), height=rng.randrange(15,70)))
                  for _ in range(350)]
        pairs = self.compare(lambda: list(prelabel._joined_neighbors(labels)))
        self.assertTrue(pairs)
        rows = [dict(id=i, text="甲乙", category="node") for i in range(50)]
        with patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND="auto"), \
                patch("shared.native.domain.native_binary", return_value="stub"), \
                patch("shared.native.domain.call", side_effect=ValueError("old helper")) as call:
            with self.assertWarns(RuntimeWarning):
                ranked = geometry.match_text_batch(["甲乙"] * 41, rows, limit=2)
            call.assert_called_once()
            self.assertEqual(len(ranked["甲乙"]), 2)
            with patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND="rust"), self.assertRaises(ValueError):
                geometry.match_text_batch(["甲乙"], rows)
