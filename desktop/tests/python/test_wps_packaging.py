from __future__ import annotations

import importlib.util
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT), str(ROOT / 'core'), str(ROOT / 'packaging/common')]
import prepare_payload
import prepare_workspace
from toolbox.runtime import load_module
from shared.auth import credentials as toolbox_credentials

SEED = Path('modules/upload/wps_writer/wps_excel_to_kdocs_config.defaults.json')
UPLOAD_SEED = Path('modules/upload/private_batch_upload/upload.config.defaults.json')
RUNTIME_CONFIG = Path('modules/upload/wps_writer/wps_excel_to_kdocs_config.json')
TOOLBOX_TEST_TAGS = ()


class WpsPackagedConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.payload = self.root / 'payload'
        self.app = self.payload / 'app'
        (self.app / SEED.parent).mkdir(parents=True)
        shutil.copy2(ROOT / SEED, self.app / SEED)
        (self.app / UPLOAD_SEED.parent).mkdir(parents=True)
        shutil.copy2(ROOT / UPLOAD_SEED, self.app / UPLOAD_SEED)
        self.seed = json.loads((ROOT / SEED).read_text(encoding='utf-8'))

    def manifest(self, build):
        return {
            'layout': 2, 'build': build,
            'files': {p.as_posix(): prepare_workspace.digest(self.app / p) for p in (SEED, UPLOAD_SEED)},
            'defaults': [p.relative_to(self.payload / 'defaults').as_posix()
                         for p in (self.payload / 'defaults').rglob('*') if p.is_file()],
        }

    def install(self, build):
        (self.payload / 'manifest.json').write_text(json.dumps(self.manifest(build)))
        prepare_workspace.install(
            self.payload, self.root / 'user/app', data_root=self.root / 'user/data',
            state_root=self.root / 'user/state', backup_root=self.root / 'user/backups',
        )

    def test_default_resource_is_exportable_but_local_settings_and_login_are_not(self):
        self.assertTrue(prepare_payload.runtime_source(SEED))
        self.assertFalse(prepare_payload.runtime_source(RUNTIME_CONFIG))
        for name in ('wps-browser-profile/Default/Cookies', 'wps-chrome.pid', 'wps-chrome-state.json'):
            self.assertFalse(prepare_payload.runtime_source(Path('modules/upload/wps_writer') / name))
        self.assertEqual(len(self.seed['configs']), 3)
        self.assertEqual(sum(len(item['regions']) for item in self.seed['configs']), 39)
        self.assertTrue(self.seed['overwrite'])
        self.assertTrue(prepare_payload.runtime_source(Path('modules/upload/wps_writer/wps_operations.py')))
        self.assertEqual(self.seed['recent_urls'], [])
        self.assertEqual(set(self.seed), {'overwrite', 'recent_urls', 'browser_mode', 'cdp_url', 'configs'})
        for config in self.seed['configs']:
            for location in ('source_url', 'kdocs_url', 'local_file'):
                self.assertEqual(config[location], '')
            self.assertEqual(set(config), {
                'name', 'source_type', 'source_url', 'kdocs_url', 'local_file', 'regions',
            })
            for region in config['regions']:
                self.assertEqual(set(region), {
                    'source_sheet', 'source_start', 'source_end',
                    'target_sheet', 'target_start', 'target_end',
                })

    def test_fresh_install_receives_all_regions_and_updates_preserve_user_config(self):
        prepare_payload.prepare_defaults(self.app, self.payload / 'defaults')
        self.assertEqual(json.loads((self.payload / 'defaults' / RUNTIME_CONFIG).read_text(encoding='utf-8')), self.seed)
        self.install('first')
        runtime = self.root / 'user/data' / RUNTIME_CONFIG
        self.assertEqual(json.loads(runtime.read_text(encoding='utf-8')), self.seed)
        self.assertFalse((self.root / 'user/app' / RUNTIME_CONFIG).exists())
        custom = {'configs': [], 'custom': '保留用户设置'}
        runtime.write_text(json.dumps(custom))
        self.install('updated')
        self.assertEqual(json.loads(runtime.read_text()), custom)
        self.assertFalse(any((self.root / 'user').rglob('wps-browser-profile')))

    def test_source_mode_uses_defaults_without_writing_over_user_settings(self):
        module = load_module('wps_defaults_packaging_test', ROOT / 'modules/upload/wps_writer/wps_operations.py')
        runtime = self.root / 'local/wps_excel_to_kdocs_config.json'
        with mock.patch.object(module, 'CONFIG_PATH', runtime):
            self.assertEqual(module.load_config(), self.seed)
            self.assertFalse(runtime.exists())
            runtime.parent.mkdir(parents=True, exist_ok=True)
            runtime.write_text('{"configs":[]}')
            self.assertEqual(module.load_config(), {'configs': []})
            runtime.write_text('invalid json')
            with self.assertRaises(module.WpsConfigError):
                module.load_config()
            self.assertEqual(runtime.read_text(), 'invalid json')

    def test_corrupt_configuration_cannot_be_read_or_overwritten(self):
        from modules.upload.wps_writer import wps_operations as module

        runtime = self.root / 'settings.json'
        with mock.patch.object(module, 'CONFIG_PATH', runtime):
            for payload in (b'{"configs":', b'[]', b'\xff', b'{"configs":[null]}',
                            b'{"configs":[{"regions":null}]}', b'{"mappings":null}'):
                with self.subTest(payload=payload):
                    runtime.write_bytes(payload)
                    with self.assertRaisesRegex(module.WpsConfigError, '损坏|编码无效'):
                        module.load_config()
                    with self.assertRaises(module.WpsConfigError):
                        module.save_config(self.seed)
                    self.assertEqual(runtime.read_bytes(), payload)

    def test_unreadable_configuration_does_not_fall_back_to_defaults(self):
        from modules.upload.wps_writer import wps_operations as module

        runtime = self.root / 'settings.json'
        runtime.mkdir(parents=True, exist_ok=True)
        with mock.patch.object(module, 'CONFIG_PATH', runtime):
            with self.assertRaisesRegex(module.WpsConfigError, '无法读取'):
                module.load_config()
            with self.assertRaisesRegex(module.WpsConfigError, '无法读取'):
                module.save_config(self.seed)
        self.assertTrue(runtime.is_dir())

    def test_atomic_replace_failure_preserves_config_and_cleans_up(self):
        from modules.upload.wps_writer import wps_operations as module

        runtime = self.root / 'settings.json'
        original = b'{"configs":[]}'
        runtime.write_bytes(original)
        with mock.patch.object(module, 'CONFIG_PATH', runtime):
            with mock.patch.object(toolbox_credentials.Path, 'replace', side_effect=PermissionError('locked')):
                with self.assertRaisesRegex(module.WpsConfigError, '无法保存'):
                    module.save_config(self.seed)
            self.assertEqual(runtime.read_bytes(), original)
            self.assertEqual(list(self.root.glob('.config-*.tmp')), [])
            module.save_config(self.seed)
            self.assertEqual(module.load_config(), self.seed)

    def test_missing_default_resource_fails_packaging(self):
        (self.app / SEED).unlink()
        with self.assertRaises(FileNotFoundError):
            prepare_payload.prepare_defaults(self.app, self.payload / 'defaults')


if __name__ == '__main__':
    unittest.main()
