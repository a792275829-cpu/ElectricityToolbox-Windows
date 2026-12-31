"""Comprehensive tests for 500kV browser topology editor UX & safety enhancements."""
from __future__ import annotations

from copy import deepcopy
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
import time
import unittest
from unittest.mock import patch

from openpyxl import load_workbook
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[2]
SECTION_ROOT = REPO_ROOT / 'modules/analysis/section_analysis'
for _p in (str(REPO_ROOT), str(SECTION_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from shared.section import basemap as basemap
from shared.section import prelabel as prelabel
from shared.section import topology as model
from shared.section.topology_web import BrowserEditor
from src.analyze_500kv_section_gaps import analyze_section_gaps
from src.build_500kv_map_html import build_map_html

TOOLBOX_TEST_TAGS = ()


def _make_node(
    nid: str,
    name: str,
    voltage: int | None = 500,
    *,
    curve: list | None = None,
    keys: list[str] | None = None,
    anchor: dict | None = None,
    map_anchor: dict | None = None,
    present: bool = True,
    pending: bool = False,
    manual: bool = False,
    city: str = '',
) -> dict:
    node = dict(
        id=nid,
        station=model.station_name(name),
        voltage=voltage,
        source_voltage=voltage,
        name=name,
        curve=list(curve) if curve is not None else [],
        keys=list(keys) if keys is not None else [],
        anchor=anchor,
        present=present,
        pending=pending,
        manual=manual,
        city=city,
    )
    if map_anchor is not None:
        node['map_anchor'] = map_anchor
    return node


def _base_catalog(
    nodes: list[dict],
    edges: list[dict],
    *,
    headers: list[str] | None = None,
    base_map: dict | None = None,
    schematic_generated: bool = True,
) -> dict:
    data = dict(
        version=1,
        revision=0,
        headers=headers if headers is not None else ['00:00', '00:15', '00:30'],
        nodes=nodes,
        edges=edges,
        image=dict(width=1000, height=800),
        source='测试电价.xlsx',
        summary={},
    )
    if base_map is not None:
        data['base_map'] = base_map
        data['schematic_generated'] = schematic_generated
    return data


def _make_basemap_in(tmp_dir: Path) -> dict:
    img = Image.new('RGB', (400, 300), 'white')
    buf = BytesIO()
    img.save(buf, format='PNG')
    raw = buf.getvalue()
    return basemap.store_image(raw, 'test_map.png')


class TopologyEditorEnhancementsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory(prefix='topo-enh-')
        self.tmp = Path(self._tmp.name)
        self._cat_patch = patch.object(model, 'catalog_path', return_value=self.tmp / 'catalog.json')
        self._cat_patch.start()

    def tearDown(self):
        self._cat_patch.stop()
        self._tmp.cleanup()

    # --- 1. Manual transit station validation & lifecycle ---
    def test_manual_station_validation_and_duplicate_location(self):
        cat = _base_catalog(
            [_make_node('n1', '甲站', 500, curve=[100, 110, 120], anchor={'x': 100, 'y': 100})],
            [],
        )
        # Reject invalid manual boolean in validate_catalog
        bad = deepcopy(cat)
        bad['nodes'][0]['manual'] = 'yes'
        with self.assertRaisesRegex(ValueError, '手工标记'):
            model.validate_catalog(bad)

        # Reject illegal station name
        with self.assertRaisesRegex(ValueError, '连字符|不能包含'):
            model.add_manual_station(cat, name='甲-乙站', voltage=500)

        # Duplicate station+voltage locates existing node instead of creating duplicate
        dup = model.add_manual_station(cat, name='甲站', voltage=500)
        self.assertTrue(dup['duplicate'])
        self.assertEqual(dup['node_id'], 'n1')
        self.assertEqual(len(dup['data']['nodes']), 1)

        # Valid new manual station
        created = model.add_manual_station(cat, name='中转站X', voltage=500, city='广州')
        self.assertFalse(created['duplicate'])
        new_node = next(n for n in created['data']['nodes'] if n['id'] == created['node_id'])
        self.assertTrue(new_node['manual'])
        self.assertTrue(new_node['present'])
        self.assertFalse(new_node['pending'])
        self.assertEqual(new_node['curve'], [])
        self.assertEqual(new_node['keys'], [])
        self.assertEqual(new_node['city'], '广州')

    def test_manual_station_sync_promotion_conflicts_and_post_promotion_missing(self):
        bm = _make_basemap_in(self.tmp)
        n_manual = _make_node(
            'mx', '中转X', 500, manual=True,
            anchor={'x': 200, 'y': 200}, map_anchor={'x': 120, 'y': 140}, city='佛山',
        )
        n_manual['diagram_manual'] = True
        n_unknown_v = _make_node('mu', '待定站', None, manual=True)
        n_a = _make_node('na', '甲站', 500, curve=[100, 110, 120], keys=['k_a'],
                         anchor={'x': 100, 'y': 100}, map_anchor={'x': 50, 'y': 50})
        cat = _base_catalog(
            [n_a, n_manual, n_unknown_v],
            [dict(a='na', b='mx', kind='line', group='人工编辑', reviewed=True)],
            base_map=bm,
        )

        # Sync 1: manual station unmatched -> stays present=True, not counted in missing
        imp1 = dict(
            headers=['00:00', '00:15', '00:30'],
            entries=[dict(station=model.station_name('甲站'), voltage=500, source_voltage=500,
                          curve=[101, 111, 121], curve_headers=['00:00', '00:15', '00:30'], keys=['k_a'])],
            duplicates=0, ignored=0, source='day1.xlsx',
        )
        s1 = model.synchronize(cat, imp1)
        mx1 = next(n for n in s1['nodes'] if n['id'] == 'mx')
        self.assertTrue(mx1['present'])
        self.assertTrue(mx1['manual'])
        self.assertEqual(s1['summary']['missing'], 0)

        # Sync 2: unknown-voltage manual station does NOT silently promote; multi-price does NOT silently merge
        imp2 = dict(
            headers=['00:00', '00:15', '00:30'],
            entries=[
                dict(station=model.station_name('甲站'), voltage=500, source_voltage=500,
                     curve=[101, 111, 121], curve_headers=['00:00', '00:15', '00:30'], keys=['k_a']),
                dict(station=model.station_name('待定站'), voltage=None, source_voltage=None,
                     curve=[50, 60, 70], curve_headers=['00:00', '00:15', '00:30'], keys=['k_u']),
                dict(station=model.station_name('中转X'), voltage=500, source_voltage=500,
                     curve=[200, 210, 220], curve_headers=['00:00', '00:15', '00:30'], keys=['k_x1']),
                dict(station=model.station_name('中转X'), voltage=500, source_voltage=500,
                     curve=[205, 215, 225], curve_headers=['00:00', '00:15', '00:30'], keys=['k_x2']),
            ],
            duplicates=0, ignored=0, source='day2.xlsx',
        )
        s2 = model.synchronize(s1, imp2)
        self.assertTrue(next(n for n in s2['nodes'] if n['id'] == 'mx')['manual'])
        self.assertTrue(next(n for n in s2['nodes'] if n['id'] == 'mu')['manual'])
        pending_x = [n for n in s2['nodes'] if n['station'] == model.station_name('中转X') and n['pending']]
        self.assertEqual(len(pending_x), 2)

        # Sync 3: unambiguous unique match promotes manual station, keeping id/anchors/city/edges
        imp3 = dict(
            headers=['00:00', '00:15', '00:30'],
            entries=[
                dict(station=model.station_name('甲站'), voltage=500, source_voltage=500,
                     curve=[101, 111, 121], curve_headers=['00:00', '00:15', '00:30'], keys=['k_a']),
                dict(station=model.station_name('中转X'), voltage=500, source_voltage=500,
                     curve=[300, 310, 320], curve_headers=['00:00', '00:15', '00:30'], keys=['k_x']),
            ],
            duplicates=0, ignored=0, source='day3.xlsx',
        )
        s3 = model.synchronize(s1, imp3)
        mx3 = next(n for n in s3['nodes'] if n['id'] == 'mx')
        self.assertFalse(mx3['manual'])
        self.assertTrue(mx3['present'])
        self.assertEqual(mx3['anchor'], {'x': 200, 'y': 200})
        self.assertEqual(mx3['map_anchor'], {'x': 120, 'y': 140})
        self.assertTrue(mx3['diagram_manual'])
        self.assertEqual(mx3['city'], '佛山')
        self.assertEqual(mx3['curve'], [300, 310, 320])
        self.assertEqual(len(s3['edges']), 1)

        # Sync 4: once promoted, disappearing follows normal node rules (present=False)
        s4 = model.synchronize(s3, imp1)
        mx4 = next(n for n in s4['nodes'] if n['id'] == 'mx')
        self.assertFalse(mx4['present'])
        self.assertEqual(s4['summary']['missing'], 1)

    # --- 2. Key acceptance scenario: 0 / 1 / 3 calculable edges + XLSX & HTML disclosure ---
    def test_zero_one_three_calculable_edges_and_export_disclosure(self):
        headers = ['00:00', '00:15', '00:30', '00:45', '01:00']
        na = _make_node('a', '甲站', 500, curve=[100, 200, 100, 200, 100], anchor={'x': 100, 'y': 100})
        nb = _make_node('b', '乙站', 500, curve=[200, 100, 200, 100, 200], anchor={'x': 300, 'y': 100})
        nx = _make_node('x', '中转站X', 500, manual=True, curve=[], anchor={'x': 200, 'y': 100})
        cat0 = _base_catalog(
            [na, nb, nx],
            [
                dict(a='a', b='x', kind='line', group='人工编辑', reviewed=True),
                dict(a='x', b='b', kind='line', group='人工编辑', reviewed=True),
            ],
            headers=headers,
        )

        # Case 0: only 甲—X and X—乙 -> 2 skipped, 0 calculable, blocked, never infers 甲—乙
        pf0 = model.preflight_check(cat0)
        self.assertFalse(pf0['can_apply'])
        self.assertEqual(pf0['info']['topology_edges'], 2)
        self.assertEqual(pf0['info']['calculable_edges'], 0)
        self.assertEqual(pf0['info']['skipped_edges'], 2)
        self.assertIn('zero_calculable_edges', {b['code'] for b in pf0['blockers']})
        with self.assertRaisesRegex(ValueError, '没有可计算价差'):
            model.materialize_analysis(cat0, self.tmp / 'mat0')

        # Case 1: add independent priced edge 丙—丁 -> 1 calculable, 2 skipped, allowed
        nc = _make_node('c', '丙站', 500, curve=[100, 220, 100, 220, 100], anchor={'x': 100, 'y': 300})
        nd = _make_node('d', '丁站', 500, curve=[220, 100, 220, 100, 220], anchor={'x': 300, 'y': 300})
        cat1 = deepcopy(cat0)
        cat1['nodes'].extend([nc, nd])
        cat1['edges'].append(dict(a='c', b='d', kind='line', group='人工编辑', reviewed=True))
        pf1 = model.preflight_check(cat1)
        self.assertTrue(pf1['can_apply'])
        self.assertEqual(pf1['info']['topology_edges'], 3)
        self.assertEqual(pf1['info']['calculable_edges'], 1)
        self.assertEqual(pf1['info']['skipped_edges'], 2)

        # Moving drawing coordinates only must NOT change counts
        cat1_moved = deepcopy(cat1)
        cat1_moved['nodes'][0]['anchor'] = {'x': 150, 'y': 150}
        pf1_moved = model.preflight_check(cat1_moved)
        self.assertEqual(pf1_moved['info']['calculable_edges'], 1)
        self.assertEqual(pf1_moved['info']['skipped_edges'], 2)

        # Materialize & reopen exported XLSX: X is in topology & positions, skipped in XLSX (not zero-filled)
        topo_path, price_path, pos_path = model.materialize_analysis(cat1, self.tmp / 'mat1')
        wb = load_workbook(price_path, data_only=True)
        try:
            sheet = wb['500kV节点电价']
            rows = list(sheet.iter_rows(values_only=True))
        finally:
            wb.close()
        self.assertEqual(rows[0], ('节点名称', '数据项', *headers))
        exported_names = [r[0] for r in rows[1:]]
        self.assertNotIn('中转站X', exported_names)
        self.assertEqual(set(exported_names), {'甲站', '乙站', '丙站', '丁站'})
        pos_data = json.loads(pos_path.read_text(encoding='utf-8'))
        self.assertIn('中转站X', {n['name'] for n in pos_data['nodes']})

        # Analyze & build offline HTML -> verify missing_nodes & HTML disclosure match preflight
        analysis = analyze_section_gaps(topo_path, price_path, self.tmp / 'out1', threshold=80.0, export_workbook=False)
        self.assertEqual(analysis.missing_nodes, ['中转站X'])
        self.assertEqual(analysis.unique_edges, 3)
        html_path = self.tmp / 'out1/result.html'
        build_map_html(
            topo_path, price_path, price_path, analysis.output_path, html_path,
            node_positions_path=pos_path, analysis_data=analysis.data,
            processed_stats={'rows': len(exported_names), 'sheets': 1}, threshold=80.0,
        )
        html_text = html_path.read_text(encoding='utf-8')
        self.assertIn('可计算 1 条 · 缺价未计算 2 条', html_text)
        self.assertIn('uncomputed-disclosure', html_text)

        # Case 3: X promoted with prices -> all 3 edges calculable
        cat3 = deepcopy(cat1)
        for n in cat3['nodes']:
            if n['id'] == 'x':
                n['manual'] = False
                n['curve'] = [150, 150, 150, 150, 150]
        pf3 = model.preflight_check(cat3, baseline=cat1)
        self.assertTrue(pf3['can_apply'])
        self.assertEqual(pf3['info']['calculable_edges'], 3)
        self.assertEqual(pf3['info']['skipped_edges'], 0)
        self.assertTrue(pf3['diff']['has_baseline'])
        self.assertEqual(len(pf3['diff']['added_edges']), 2)
        self.assertEqual(len(pf3['diff']['removed_edges']), 0)

    # --- 3. Connection validation rules ---
    def test_connection_validation_rules(self):
        cat = _base_catalog(
            [
                _make_node('a500', '甲站', 500, anchor={'x': 10, 'y': 10}),
                _make_node('a500_v2', '甲站', 500, anchor={'x': 10, 'y': 10}),
                _make_node('b500', '乙站', 500, anchor={'x': 20, 'y': 20}),
                _make_node('a220', '甲站', 220, anchor={'x': 10, 'y': 10}),
                _make_node('u', '未知站', None, anchor={'x': 30, 'y': 30}),
                _make_node('no_pos', '缺标站', 500, anchor=None),
            ],
            [dict(a='a500', b='b500', kind='line', group='g', reviewed=True)],
        )
        # Self loop
        self.assertEqual(model.validate_edge_connection(cat, 'a500', 'a500')['code'], 'self_loop')
        # Reverse duplicate
        dup = model.validate_edge_connection(cat, 'b500', 'a500')
        self.assertEqual(dup['code'], 'duplicate')
        self.assertFalse(dup['can_confirm'])
        # Unknown voltage
        self.assertEqual(model.validate_edge_connection(cat, 'a500', 'u')['code'], 'unknown_voltage')
        # Missing anchor
        self.assertEqual(model.validate_edge_connection(cat, 'a500', 'no_pos')['code'], 'missing_anchor')
        # Multi-price variant of same physical station
        self.assertEqual(model.validate_edge_connection(cat, 'a500', 'a500_v2')['code'], 'same_station_variant')
        # Cross-voltage same name & same coordinates STILL requires explicit physical station verification
        cv = model.validate_edge_connection(cat, 'a500', 'a220')
        self.assertEqual(cv['code'], 'cross_voltage_unverified')
        self.assertFalse(cv['can_confirm'])
        self.assertTrue(cv['needs_station_verification'])
        # Cross-voltage with explicit verification -> transformer confirmed
        cv_ok = model.validate_edge_connection(cat, 'a500', 'a220', confirmed_same_station=True)
        self.assertTrue(cv_ok['can_confirm'])
        self.assertEqual(cv_ok['kind'], 'transformer')

    # --- 4. Recovery isolation, revision conflict, and preflight-apply consistency ---
    def test_recovery_isolation_conflict_and_apply_consistency(self):
        cat = _base_catalog(
            [
                _make_node('a', '甲站', 500, curve=[100, 200, 100], anchor={'x': 10, 'y': 10}),
                _make_node('b', '乙站', 500, curve=[200, 100, 200], anchor={'x': 20, 'y': 20}),
            ],
            [dict(a='a', b='b', kind='line', group='g', reviewed=True)],
        )
        saved = model.save_catalog(cat)
        editor = BrowserEditor()
        try:
            # Preflight is read-only: applied.json must not exist
            pf = editor.action('preflight', {'data': saved})
            self.assertTrue(pf['can_apply'])
            self.assertFalse(model.applied_path().exists())

            # Auto-save recovery writes isolated file, never touches catalog.json or applied.json
            edited = deepcopy(saved)
            edited['nodes'][0]['city'] = '深圳'
            editor.action('recovery/save', {'data': edited, 'context': {'step': 'diagram', 'selected': 'a'}})
            self.assertFalse(model.applied_path().exists())
            self.assertEqual(model.load_catalog()['nodes'][0]['city'], '')

            # Recovery detection works on restart
            meta = editor.latest_recovery(saved)
            self.assertIsNotNone(meta)
            self.assertFalse(meta['revision_conflict'])
            loaded = editor.action('recovery/load', {'session_id': meta['session_id']})
            self.assertEqual(loaded['data']['nodes'][0]['city'], '深圳')
            self.assertEqual(loaded['context']['selected'], 'a')

            # Concurrent window updates catalog.json -> revision conflict detected, old window cannot overwrite
            other = deepcopy(saved)
            other['nodes'][1]['city'] = '广州'
            model.save_catalog(other)
            with self.assertRaisesRegex(ValueError, '已在其他窗口更新'):
                editor.action('save', {'data': edited})

            # Apply succeeds on current revision and writes applied.json
            current = model.load_catalog()
            res = editor.action('apply', {'data': current})
            self.assertEqual(res['calculable_edges'], 1)
            self.assertTrue(model.applied_path().exists())
        finally:
            editor.close()

    # --- 5. Prelabel limit validation, candidate grading, atomic batch confirm, async cancel ---
    def test_prelabel_limit_validation_and_grading(self):
        self.assertIsNone(prelabel.validate_prelabel_limit(None))
        self.assertEqual(prelabel.validate_prelabel_limit(30), 30)
        self.assertEqual(prelabel.validate_prelabel_limit(500), 500)
        for bad in (True, False, 0, -5, 1.5, '30', ''):
            with self.assertRaises(ValueError):
                prelabel.validate_prelabel_limit(bad)

        # Conservative grading: missing warning is NOT high-confidence; unreviewed vision is review_required
        unreviewed = dict(point={'x': 10, 'y': 10}, text='甲站', vision_status='未配置',
                          match_score=1.0, circle_score=0.95, circle_margin=0.2, circle_refined=True)
        self.assertEqual(prelabel.grade_candidate_row(unreviewed, voltage=500)[0], 'review_required')

        # Verified vision + refined circle + thresholds -> high_confidence
        reviewed = dict(unreviewed, vision_status='已复核')
        self.assertEqual(prelabel.grade_candidate_row(reviewed, voltage=500)[0], 'high_confidence')

        # Unverified symbol kind stays review_required
        solar = dict(reviewed, symbol_kind='solar-panel')
        self.assertEqual(prelabel.grade_candidate_row(solar, voltage=220)[0], 'review_required')

        # Conflict takes precedence
        conflict = dict(reviewed, ocr_conflict=True)
        self.assertEqual(prelabel.grade_candidate_row(conflict, voltage=500)[0], 'conflict')

    def test_batch_confirm_is_atomic_and_revalidates_candidates(self):
        bm = _make_basemap_in(self.tmp)
        n_good = _make_node('g1', '好站', 500)
        n_good['map_candidate'] = dict(
            point={'x': 50, 'y': 50}, text='好站', ocr_engine='ppocrv6', vision_status='已复核',
            match_score=0.99, circle_score=0.92, circle_margin=0.15, circle_refined=True,
            grade='high_confidence', rule_version=prelabel.GRADING_RULE_VERSION,
        )
        n_legacy = _make_node('g2', '旧站', 500)
        # Legacy candidate without rule_version or vision review, even if someone tampered grade
        n_legacy['map_candidate'] = dict(
            point={'x': 80, 'y': 80}, text='旧站', ocr_engine='ppocrv6', vision_status='未配置',
            grade='high_confidence',
        )
        cat = _base_catalog([n_good, n_legacy], [], base_map=bm, schematic_generated=False)

        # Requesting both -> atomic failure, n_good is NOT partially promoted
        with self.assertRaisesRegex(ValueError, '未通过高可信复核'):
            prelabel.batch_confirm_high_confidence(
                cat, group_keys=[(n_good['station'], 500), (n_legacy['station'], 500)]
            )
        self.assertIsNone(cat['nodes'][0].get('map_anchor'))

        # Requesting only verified high-confidence group -> succeeds cleanly
        res = prelabel.batch_confirm_high_confidence(cat, group_keys=[(n_good['station'], 500)])
        self.assertEqual(res['confirmed_groups'], 1)
        self.assertEqual(res['data']['nodes'][0]['map_anchor'], {'x': 50, 'y': 50})
        self.assertNotIn('map_candidate', res['data']['nodes'][0])
        self.assertIsNone(res['data']['nodes'][1].get('map_anchor'))

    def test_async_prelabel_cancellation_and_stale_merge_protection(self):
        bm = _make_basemap_in(self.tmp)
        nodes = [_make_node(f'n{i}', f'测试站{i}', 500) for i in range(6)]
        cat = _base_catalog(nodes, [], base_map=bm, schematic_generated=False)

        started = Event()
        allow_continue = Event()

        def fake_prelabel(data, *, limit=30, engine='ppocrv6', reviewer=None, include_candidates=False,
                          cancel_event=None, progress_callback=None, **kwargs):
            out = deepcopy(data)
            counts = dict(high_confidence=0, review_required=0, conflict=0, unmatched=0)
            if progress_callback:
                progress_callback(dict(phase='matching', processed=0, total=len(out['nodes']), counts=counts))
            started.set()
            allow_continue.wait(timeout=3)
            processed = 0
            for idx, n in enumerate(out['nodes'], 1):
                if cancel_event is not None and cancel_event.is_set() and idx > 2:
                    return dict(data=out, report=dict(
                        processed=processed, sampled=processed, candidates=processed,
                        counts=counts, cancelled=True, rows=[],
                    ))
                n['map_candidate'] = dict(
                    point={'x': 20 + idx * 10, 'y': 40}, text=n['name'], ocr_engine='ppocrv6',
                    vision_status='未配置', grade='review_required', rule_version=prelabel.GRADING_RULE_VERSION,
                )
                processed += 1
                counts['review_required'] += 1
            return dict(data=out, report=dict(
                processed=processed, sampled=processed, candidates=processed,
                counts=counts, cancelled=False, rows=[],
            ))

        editor = BrowserEditor()
        try:
            with patch.object(prelabel, 'prelabel', side_effect=fake_prelabel):
                start_res = editor.start_prelabel_task({'data': cat, 'limit': None})
                task_id = start_res['task_id']
                self.assertTrue(started.wait(timeout=3))
                # Cancel while running (must not deadlock)
                cancel_res = editor.cancel_prelabel_task(task_id)
                self.assertTrue(cancel_res['cancelling'])
                allow_continue.set()
                for _ in range(50):
                    st = editor.get_prelabel_status(task_id)
                    if st['status'] != 'running':
                        break
                    time.sleep(0.02)
                self.assertEqual(st['status'], 'cancelled')
                self.assertTrue(st['result_ready'])
                self.assertEqual(st['processed'], 2)

                # Merge skips manually annotated node
                current = deepcopy(cat)
                current['nodes'][0]['map_anchor'] = {'x': 99, 'y': 99}
                merged = editor.merge_prelabel_task(task_id, current)
                self.assertEqual(merged['merged'], 1)
                self.assertEqual(merged['skipped_modified'], 1)
                self.assertEqual(merged['data']['nodes'][0]['map_anchor'], {'x': 99, 'y': 99})
                self.assertIn('map_candidate', merged['data']['nodes'][1])

                # Stale merge rejected when base_map changed
                other_map = deepcopy(current)
                other_map['base_map']['id'] = '0' * 64
                with self.assertRaisesRegex(ValueError, '底图已更换'):
                    editor.merge_prelabel_task(task_id, other_map)
        finally:
            editor.close()


class BrowserAppWindowTests(unittest.TestCase):
    def test_build_app_window_command_maximizes_only_on_first_run(self):
        from shared.common.platform import build_app_window_command

        with TemporaryDirectory() as tmp:
            profile = Path(tmp) / 'topology-editor-profile'
            browser = Path('C:/Program Files/Microsoft/Edge/Application/msedge.exe')
            url = 'http://127.0.0.1:54321/#token123'

            first_cmd = build_app_window_command(browser, url, profile)
            self.assertEqual(first_cmd[0], str(browser))
            self.assertIn(f'--app={url}', first_cmd)
            self.assertIn(f'--user-data-dir={profile}', first_cmd)
            self.assertIn('--no-first-run', first_cmd)
            self.assertIn('--no-default-browser-check', first_cmd)
            self.assertIn('--disable-extensions', first_cmd)
            self.assertIn('--start-maximized', first_cmd)

            prefs = profile / 'Default' / 'Preferences'
            prefs.parent.mkdir(parents=True, exist_ok=True)
            prefs.write_text('{}', encoding='utf-8')

            second_cmd = build_app_window_command(browser, url, profile)
            self.assertNotIn('--start-maximized', second_cmd)

    def test_open_focus_relaunch_and_graceful_or_forced_close(self):
        import subprocess
        from shared.common.platform import BrowserAppWindow

        class FakeProc:
            def __init__(self, pid, *, timeout_on_wait=False):
                self.pid = pid
                self._alive = True
                self.timeout_on_wait = timeout_on_wait
                self.terminated = False

            def poll(self):
                return None if self._alive else 0

            def wait(self, timeout=None):
                if self.timeout_on_wait and self._alive:
                    raise subprocess.TimeoutExpired(cmd='browser', timeout=timeout or 1)
                self._alive = False
                return 0

            def terminate(self):
                self.terminated = True
                self._alive = False

        with TemporaryDirectory() as tmp:
            profile = Path(tmp) / 'profile'
            spawned = []
            focused = []
            closed_pids = []
            terminated_pids = []

            def fake_popen(cmd, **kwargs):
                proc = FakeProc(1000 + len(spawned) + 1, timeout_on_wait=(len(spawned) == 1))
                spawned.append((cmd, proc))
                return proc

            win = BrowserAppWindow(
                profile,
                browser_finder=lambda: Path('C:/Edge/msedge.exe'),
                popen_factory=fake_popen,
                focus_fn=lambda pid: (focused.append(pid), True)[1],
                close_windows_fn=lambda pid: (closed_pids.append(pid), 1)[1],
                terminate_fn=lambda pid, force=False, timeout=3: terminated_pids.append((pid, force)),
                is_windows=True,
            )

            # First open launches --app
            self.assertEqual(win.open_or_focus('http://127.0.0.1:8000/#a'), 'app')
            self.assertEqual(len(spawned), 1)
            self.assertTrue(profile.is_dir())

            # Second open focuses existing window without relaunching
            self.assertEqual(win.open_or_focus('http://127.0.0.1:8000/#a'), 'focused')
            self.assertEqual(len(spawned), 1)
            self.assertEqual(focused, [1001])

            # Graceful close sends WM_CLOSE and does not force-terminate
            win.close(timeout=0.1)
            self.assertEqual(closed_pids, [1001])
            self.assertEqual(terminated_pids, [])

            # Relaunch after close spawns a new process; timeout on close escalates to force terminate
            self.assertEqual(win.open_or_focus('http://127.0.0.1:8000/#b'), 'app')
            self.assertEqual(len(spawned), 2)
            win.close(timeout=0.05)
            self.assertEqual(closed_pids, [1001, 1002])
            self.assertEqual(terminated_pids, [(1002, True)])

    def test_fallback_to_default_browser_when_unavailable_or_spawn_fails(self):
        from shared.common.platform import BrowserAppWindow

        with TemporaryDirectory() as tmp:
            opened = []
            win = BrowserAppWindow(
                Path(tmp) / 'profile',
                browser_finder=lambda: None,
                fallback_open=lambda url: (opened.append(url), True)[1],
                is_windows=True,
            )
            self.assertEqual(win.open_or_focus('http://127.0.0.1:8123/#tok'), 'browser')
            self.assertEqual(opened, ['http://127.0.0.1:8123/#tok'])

            def broken_popen(_cmd, **_kwargs):
                raise OSError('missing binary')

            win_oserr = BrowserAppWindow(
                Path(tmp) / 'profile2',
                browser_finder=lambda: Path('C:/missing/chrome.exe'),
                popen_factory=broken_popen,
                fallback_open=lambda _url: False,
                is_windows=True,
            )
            with self.assertRaisesRegex(ValueError, '无法打开默认浏览器'):
                win_oserr.open_or_focus('http://127.0.0.1:8123/#tok')

    def test_desktop_ui_section_editor_uses_app_window_and_closes_together(self):
        from types import SimpleNamespace
        toolbox_pkg_parent = REPO_ROOT / 'core'
        if str(toolbox_pkg_parent) not in sys.path:
            sys.path.insert(0, str(toolbox_pkg_parent))
        from toolbox.desktop_ui import DesktopUI

        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            service = SimpleNamespace(
                paths=SimpleNamespace(
                    workspace=REPO_ROOT,
                    file_dialog_settings=tmp_path / 'file_dialog_settings.json',
                )
            )
            ui = DesktopUI(service)
            events = []
            ui.editor_window = SimpleNamespace(
                open_or_focus=lambda url: (events.append(('open', url)), 'app')[1],
                close=lambda: events.append(('window_close', None)),
            )
            try:
                self.assertTrue(ui.call('ui.section.editor', {}))
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0][0], 'open')
                self.assertEqual(events[0][1], ui.browser.url)
                self.assertFalse(ui.browser.closed)
            finally:
                ui.close()
            self.assertEqual(events[-1], ('window_close', None))
            self.assertTrue(ui.browser.closed)


if __name__ == '__main__':
    unittest.main()
