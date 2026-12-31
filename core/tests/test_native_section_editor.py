from copy import deepcopy
import os
import random
import unittest
from unittest.mock import patch

from PIL import Image

from shared.section import prelabel as prelabel
from shared.section import topology as topology
from shared.native.excel import excel_session

TOOLBOX_TEST_TAGS = ()


class NativeEditorTests(unittest.TestCase):
    def test_scope_preserves_priority_order_and_objects(self):
        def node(key, **attrs):
            return dict(dict(id=key, name='站' + key, voltage=500, present=True,
                             anchor={}, map_anchor={}, curve=[0, 0, None, 1]), **attrs)

        nodes = [
            node('B'), node('A'), node('C', curve=[0, None, 2, 4]),
            node('D', curve=[], manual=True), node('E', curve_headers=['错'] * 4),
            node('F', present=False), node('G', voltage=220),
            node('H', map_anchor=None), node('I', anchor=None), node('J'),
        ]
        edges = [dict(a='B', b=n['id'], kind='line', reviewed=n['id'] != 'J') for n in nodes[1:]]
        edges += [dict(a='A', b='B', kind='line', reviewed=True),
                  dict(a='D', b='E', kind='line', reviewed=True),
                  dict(a='A', b='G', kind='transformer', reviewed=True)]
        data = dict(nodes=nodes, edges=edges, headers=list('1234'), base_map=True)
        original = deepcopy(data)
        with patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND='python'):
            expected = topology._scope_classification(data)
        with patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND='rust'):
            result = topology._scope_classification(data)
        with patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND='auto'), patch.object(topology, 'invoke') as invoke:
            self.assertEqual(topology._scope_classification(data), expected)
            invoke.assert_not_called()
        self.assertEqual(result, expected)
        self.assertEqual(data, original)
        self.assertIs(result['eligible_nodes'][0], nodes[0])
        self.assertIs(result['topology_edges'][0], edges[0])
        self.assertEqual([e['edge_key'] for e in result['calculable_edges']], ['A|B'])
        self.assertEqual([e['code'] for e in result['skipped_edges']],
                         ['no_adjacent_prices', 'manual_priceless', 'invalid_curve', 'manual_priceless'])
        self.assertEqual([e['id'] for e in result['invalid_curve_nodes']], ['E'])
        self.assertEqual(len(result['out_of_scope_edges']), 6)

    def test_no_basemap_and_randomized_availability(self):
        rng = random.Random(320)
        with excel_session():
            for count in (0, 1, 2, 24, 96):
                nodes = [dict(id=str(i), name=str(i), voltage=500, present=True, anchor={},
                              curve=[rng.choice([None, None, 0, 2]) for _ in range(count)])
                         for i in range(30)]
                edges = [dict(a=str(i), b=str(j), kind='line') for i in range(30) for j in range(i)]
                data = dict(nodes=nodes, edges=edges, headers=list(range(count)))
                with patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND='python'):
                    expected = topology._scope_classification(data)
                with patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND='rust'):
                    self.assertEqual(topology._scope_classification(data), expected)

    def test_one_edit_matches_reference_for_unicode(self):
        rng = random.Random(123)
        def word():
            return ''.join(rng.choices('甲乙丙AB𠀀', k=rng.randrange(1, 9)))
        variants = {word() for _ in range(100)}
        queries = [{word(), word()} for _ in range(125)]
        with patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND='python'):
            expected = prelabel._near_matches(variants, queries)
        with patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND='rust'):
            self.assertEqual(prelabel._near_matches(variants, queries), expected)
        self.assertEqual(set(expected), {True, False})

    def test_retry_keeps_raw_ocr_and_limit(self):
        records = [dict(text=t, confidence=c, box=dict(x=5, y=5, width=10, height=10))
                   for t, c in [('甲乙丙', .99), ('甲乙丁', .98), ('甲乙丙', .8), ('甲乙丁', .5)]]
        with Image.new('RGB', (40, 40)) as image:
            def run(mode):
                with patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND=mode):
                    return prelabel.retry_difficult(image, deepcopy(records), ['甲乙丙'],
                                                    lambda view: [('甲乙丙', .99)], limit=2)
            actual = run('rust')
            self.assertEqual(actual, run('python'))
        self.assertEqual([r.get('ocr_retried', False) for r in actual], [False, True, True, False])
        self.assertEqual(actual[1]['text'], '甲乙丁')
        self.assertTrue(actual[1]['retry_agreed'])
