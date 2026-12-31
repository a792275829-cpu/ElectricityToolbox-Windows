import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from src.classify_500kv_nodes import topology_inventory
from src.deduplicate_500kv_prices import load_topology_nodes
from src.node_city_catalog import CITY_NODES, NODE_CITY, USER_CONFIRMED_CITIES, city_pair_label, price_hierarchy

ROOT = Path(__file__).resolve().parents[1]


class RegionPriceCurvesTests(unittest.TestCase):
    def test_endpoint_city_labels_collapse_same_city_and_preserve_order(self):
        self.assertEqual(city_pair_label("广南变", "增城站"), "广州")
        self.assertEqual(city_pair_label("广南变", "铜鼓电厂"), "广州-江门")
        self.assertEqual(city_pair_label("铜鼓电厂", "广南变"), "江门-广州")
        self.assertEqual(city_pair_label("新节点", "广南变"), "未分类-广州")

    def test_reviewed_catalog_covers_every_topology_node_once(self):
        nodes, _ = topology_inventory(ROOT / "node_topology.md")
        self.assertEqual(nodes, set(NODE_CITY))
        self.assertEqual(len(nodes), sum(len(n.split("、")) for n in CITY_NODES.values()))
        self.assertEqual(len(nodes), 120)
        self.assertEqual(USER_CONFIRMED_CITIES, {
            "徐闻开关站": "湛江", "玄陆升压站": "汕尾", "铜鼓电厂": "江门", "阳西A厂": "阳江",
        })
        for name, city in USER_CONFIRMED_CITIES.items():
            self.assertEqual(NODE_CITY[name], city)

    def test_custom_topology_keeps_unknown_nodes_separate(self):
        tree = price_hierarchy(["铜鼓电厂", "新节点站"])
        self.assertEqual([len(r["cities"]) for r in tree[:4]], [9, 4, 3, 5])
        self.assertEqual(tree[-1], {"name": "未分类", "cities": [{"name": "待确认", "nodes": ["新节点站"]}]})

    def test_price_hierarchy_applies_city_overrides(self):
        names = ["从西换流站", "广南变", "新节点站"]
        baseline = price_hierarchy(names)
        self.assertEqual(price_hierarchy(names, None), baseline)
        self.assertEqual(price_hierarchy(names, {}), baseline)
        self.assertEqual(
            baseline[-1],
            {"name": "未分类", "cities": [{"name": "待确认", "nodes": ["新节点站"]}]},
        )
        tree = price_hierarchy(names, {"广南变": "深圳", "新节点站": "珠海"})
        by_city = {city["name"]: city["nodes"] for region in tree for city in region["cities"]}
        self.assertEqual(by_city["广州"], ["从西换流站"])
        self.assertEqual(by_city["深圳"], ["广南变"])
        self.assertEqual(by_city["珠海"], ["新节点站"])
        self.assertNotIn("未分类", [region["name"] for region in tree])

    def test_price_whitelist_includes_declared_node_without_adding_edges(self):
        with tempfile.TemporaryDirectory() as temp:
            topology = Path(temp) / "topology.md"
            topology.write_text("## 1. 节点分区\n### 组\n甲站、乙站、丙站\n"
                                "## 2. 接线拓扑\n### 组\n甲站-乙站\n## 3. 约定\n")
            self.assertEqual(load_topology_nodes(topology), ["丙站", "乙站", "甲站"])
            _, connected = topology_inventory(topology)
            self.assertNotIn("丙站", connected)

    @unittest.skipUnless(shutil.which("node"), "Node only needed to test embedded JS")
    def test_js_equal_node_weighting_missing_values_and_disconnected_segments(self):
        script = r"""
const assert = require('node:assert/strict');
require(process.argv[1]);
const {aggregateSeries, linePath} = globalThis.RegionPriceCurves;
const nodes = [
 {name:'A',city:'甲',region:'R',prices:[0,null,10,null]},
 {name:'B',city:'甲',region:'R',prices:[10,20,null,null]},
 {name:'C',city:'乙',region:'R',prices:[100,Infinity,NaN,null]},
];
let out = aggregateSeries(nodes,new Set(['A','B']),'city',4);
assert.deepEqual(out[0].prices,[5,20,10,null]);
assert.deepEqual(out[0].counts,[2,1,1,0]);
assert.equal(out[0].total,2);
out=aggregateSeries(nodes,new Set(['A','B','C']),'region',4);
assert.equal(out[0].prices[0],110/3); // equal nodes, not equal cities
assert.deepEqual(out[0].counts,[3,1,1,0]);
assert.deepEqual(aggregateSeries(nodes,new Set(),'nodes',4),[]);
assert.equal(linePath([1,null,3],x=>x,y=>y),'M0.00,1.00 M2.00,3.00');
assert.equal(linePath([0,-2],x=>x,y=>y),'M0.00,0.00 L1.00,-2.00');
console.log('aggregation and gaps verified');
"""
        result = subprocess.run([shutil.which("node"), "-e", script, str(ROOT / "src/region_curves.js")],
                                text=True, capture_output=True, check=True)
        self.assertIn("verified", result.stdout)

    @unittest.skipUnless(shutil.which("node"), "Node only needed to test embedded JS")
    def test_js_palette_and_daily_rankings_preserve_zero_and_missingness(self):
        script = r"""
const assert = require('node:assert/strict');
require(process.argv[1]);
const {meanPrice, seriesPalette, rankNodes, rankingScale} = globalThis.RegionPriceCurves;
const items = [
 {name:'A',prices:[0,null,10]},
 {name:'B',prices:[-2,-4,null]},
 {name:'C',prices:[null,null,null]},
 {name:'D',prices:[6,6,6]},
];
assert.equal(meanPrice([0,null,10,Infinity]),5);
assert.equal(meanPrice([null,NaN]),null);
for (const count of [0,4,9,21,120]) {
  const palette=seriesPalette(count);
  assert.equal(palette.length,count);
  assert.equal(new Set(palette).size,count);
  assert.ok(palette.every(value=>/^#[0-9a-f]{6}$/i.test(value)));
  assert.deepEqual(seriesPalette(count),palette);
}
const high = rankNodes(items,new Set(['A','B','C']));
assert.deepEqual(high.map(n=>n.name),['A','B']);
assert.deepEqual(high[0],{name:'A',mean:5,count:2,total:3});
assert.equal(rankNodes(items,new Set(['A','B']),false,1)[0].mean,-3);
assert.deepEqual(rankNodes(items,new Set(['C'])),[]);
const positive=rankingScale([10,20]);
assert.equal(positive.zero,0);
assert.equal(positive.mixed,false);
assert.deepEqual(positive.bar(20),{left:0,width:100});
assert.deepEqual(positive.bar(10),{left:0,width:50});
const negative=rankingScale([-10,-5]);
assert.deepEqual(negative.bar(-10),{left:0,width:100});
assert.equal(negative.zero,100);
const mixed=rankingScale([-10,30]);
assert.equal(mixed.mixed,true);
assert.equal(mixed.zero,25);
assert.deepEqual(mixed.bar(30),{left:25,width:75});
assert.deepEqual(rankingScale([0,0]).bar(0),{left:0,width:0});
console.log('rankings verified');
"""
        result = subprocess.run([shutil.which("node"), "-e", script, str(ROOT / "src/region_curves.js")],
                                text=True, capture_output=True, check=True)
        self.assertIn("rankings verified", result.stdout)


if __name__ == "__main__":
    unittest.main()
