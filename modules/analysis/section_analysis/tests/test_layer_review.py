import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import build_layer_review_html
from tools.layer_review_server import import_source, validate_node

TOOLBOX_TEST_TAGS = ()


class LayerReviewTests(unittest.TestCase):
    def test_offline_build_requires_unique_backup_controls_anchor(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data, image, output = (root / name for name in ('review.json', 'image.png', 'offline.html'))
            data.write_text(json.dumps({'version': 1, 'nodes': [{'id': 'node'}]}), encoding='utf-8')
            image.write_bytes(b'fixture')
            self.assertEqual(build_layer_review_html.build(data, image, output), 1)
            generated = output.read_text(encoding='utf-8')
            for snippet in ('id="export"', 'id="import"', 'data:image/png;base64,', 'window.reviewSeed=', 'function confirmEditorAction', '--focus:'):
                self.assertIn(snippet, generated)

            with self.assertRaises(FileExistsError):
                build_layer_review_html.build(data, image, output)
            self.assertEqual(output.read_text(encoding='utf-8'), generated)
            self.assertEqual(build_layer_review_html.build(data, image, output, force=True), 1)

            template = (build_layer_review_html.WEB / 'index.html').read_text(encoding='utf-8')
            for asset in ('styles.css', 'offline.js', 'app.js'):
                (root / asset).write_bytes((build_layer_review_html.WEB / asset).read_bytes())
            anchor = '<button id="fit"'
            with patch.object(build_layer_review_html, 'WEB', root):
                for replacement in ('<button id="fit-map"', anchor + ' hidden><span>' + anchor):
                    with self.subTest(replacement=replacement):
                        (root / 'index.html').write_text(template.replace(anchor, replacement), encoding='utf-8')
                        with self.assertRaisesRegex(ValueError, '导入导出入口'):
                            build_layer_review_html.build(data, image, output)
                        self.assertEqual(output.read_text(encoding='utf-8'), generated)

    def test_import_keeps_candidates_unconfirmed_and_preserves_existing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, output = root / 'mapping2.json', root / 'review.json'
            source.write_text(json.dumps([{'disp': '同名站', 'base': '同名', 'tiles': ['r01c01'], 'strong': [{'names': ['站500_KV#1', '站220_KV#1']}], 'weak': []}], ensure_ascii=False))
            data = import_source(source, output)
            node = data['nodes'][0]
            self.assertEqual((node['voltage'], node['mapping_status'], node['anchor']), ('待核验', '待核验', None))
            self.assertEqual(len(node['strong'][0]['names']), 2)
            with self.assertRaises(FileExistsError):
                import_source(source, output)
            self.assertEqual(json.loads(output.read_text()), data)

    def test_validation_requires_voltage_and_mapping_for_confirmation(self):
        patch = {'name': '站', 'voltage': '待核验', 'mapping': '', 'mapping_status': '已确认', 'anchor': None, 'position_status': '待定位', 'note': ''}
        with self.assertRaises(ValueError): validate_node(patch)
        patch.update(voltage='220kV', mapping='原始220_KV#1')
        self.assertEqual(validate_node(patch), patch)
        patch.update(anchor={'x': float('nan'), 'y': 10}, position_status='已确认')
        with self.assertRaises(ValueError): validate_node(patch)
        patch.update(anchor=None)
        with self.assertRaises(ValueError): validate_node(patch)


if __name__ == '__main__': unittest.main()
