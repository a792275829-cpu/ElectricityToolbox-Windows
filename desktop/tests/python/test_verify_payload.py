"""Windows payload freshness gate used by packaging/windows/build.ps1."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from shutil import copy2
from unittest import mock

TOOLBOX_TEST_TAGS = ()

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "packaging/windows"))
import verify_payload

OLD = 1_000_000_000  # 2001-09-09, safely before any freshly built helper
PINNED = "3.11.15"


class PayloadVerifyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="payload-verify-")
        self.root = Path(self.temp.name)
        self.helper = self.root / "dist/windows-payload/app/core/bin/toolbox-service.exe"
        self.helper.parent.mkdir(parents=True)
        self.helper.write_bytes(b"MZhelper")
        self.manifest = self.root / "dist/windows-payload/manifest.json"
        self.source = self.root / "native/price-xlsx/src/helper.rs"
        self.source.parent.mkdir(parents=True)
        self.source.write_bytes(b"fn main() {}")
        os.utime(self.source, (OLD, OLD))
        cargo = self.root / "desktop/gpui/Cargo.toml"
        cargo.parent.mkdir(parents=True)
        cargo.write_text('[package]\nname = "electricity-toolbox-gpui"\nversion = "0.1.35"\n', encoding="utf-8")
        (self.root / ".python-version").write_text(PINNED + "\n", encoding="utf-8")
        self.runtime = self.root / "dist/windows-payload/runtime/python/python.exe"
        self.runtime.parent.mkdir(parents=True)
        self.runtime.write_bytes(b"MZruntime")
        self.business_rel = "shared/common/sample.py"
        self.business_source = self.root / self.business_rel
        self.business_source.parent.mkdir(parents=True, exist_ok=True)
        self.business_source.write_text("VALUE = 1\n", encoding="utf-8")
        self.app = self.manifest.parent / "app"
        self.packaged_source = self.app / self.business_rel
        self.packaged_source.parent.mkdir(parents=True, exist_ok=True)
        copy2(self.business_source, self.packaged_source)
        (self.root / ".gitignore").write_text("dist/\n", encoding="utf-8")
        self.git("init", "--quiet")
        self.git("add", ".")
        self.git("commit", "--quiet", "-m", "Build inputs")
        self.write_manifest("0.1.35", hashlib.sha256(self.helper.read_bytes()).hexdigest())
        patch = mock.patch.object(verify_payload, "runtime_version", return_value=PINNED)
        patch.start()
        self.addCleanup(patch.stop)

    def tearDown(self):
        self.temp.cleanup()

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Payload Test", "-c", "user.email=payload@example.invalid",
             "-c", "commit.gpgsign=false", *args], cwd=self.root, text=True,
        ).strip()

    def write_manifest(self, version, helper_hash, *, development=False):
        digest = hashlib.sha256(self.packaged_source.read_bytes()).hexdigest()
        self.manifest.write_text(json.dumps({
            "version": version, "layout": 3,
            "source": {"commit": self.git("rev-parse", "HEAD"), "development": development,
                       "dirty": bool(self.git("status", "--porcelain"))},
            "source_files": {self.business_rel: digest},
            "files": {"core/bin/toolbox-service.exe": helper_hash,
                      self.business_rel: digest},
        }), encoding="utf-8")

    def test_freshly_rebuilt_payload_passes(self):
        self.assertIn("PAYLOAD_FRESH=OK", verify_payload.verify(self.root))

    def test_payload_from_previous_version_is_rejected(self):
        self.write_manifest("0.1.34", hashlib.sha256(self.helper.read_bytes()).hexdigest())
        with self.assertRaisesRegex(RuntimeError, "版本为 0.1.34"):
            verify_payload.verify(self.root)

    def test_helper_replaced_without_rebuilding_manifest_is_rejected(self):
        self.helper.write_bytes(b"MZtampered")
        with self.assertRaisesRegex(RuntimeError, "哈希不一致"):
            verify_payload.verify(self.root)

    def test_same_version_payload_from_previous_commit_is_rejected(self):
        self.business_source.write_text("VALUE = 2\n", encoding="utf-8")
        self.git("add", self.business_rel)
        self.git("commit", "--quiet", "-m", "Update business source")
        with self.assertRaisesRegex(RuntimeError, "来源提交与当前 Git HEAD 不一致"):
            verify_payload.verify(self.root)

    def test_development_build_accepts_dirty_checkout_but_rejects_stale_source(self):
        self.business_source.write_text("VALUE = 2\n", encoding="utf-8")
        copy2(self.business_source, self.packaged_source)
        self.write_manifest("0.1.35", hashlib.sha256(self.helper.read_bytes()).hexdigest(), development=True)
        self.assertIn("PAYLOAD_FRESH=OK", verify_payload.verify(self.root, development_build=True))
        self.business_source.write_text("VALUE = 3\n", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "源码内容已变更"):
            verify_payload.verify(self.root, development_build=True)

    def test_formal_verification_rejects_development_payload(self):
        self.write_manifest("0.1.35", hashlib.sha256(self.helper.read_bytes()).hexdigest(), development=True)
        with self.assertRaisesRegex(RuntimeError, "来源构建模式"):
            verify_payload.verify(self.root)

    def test_incomplete_manifest_is_rejected_even_if_file_is_also_missing(self):
        manifest = json.loads(self.manifest.read_text(encoding="utf-8"))
        del manifest["files"][self.business_rel]
        del manifest["source_files"][self.business_rel]
        self.manifest.write_text(json.dumps(manifest), encoding="utf-8")
        self.packaged_source.unlink()
        with self.assertRaisesRegex(RuntimeError, "源码文件清单已变更.*shared/common/sample"):
            verify_payload.verify(self.root)

    def test_managed_business_file_hash_is_verified(self):
        self.packaged_source.write_text("VALUE = 2\n", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "哈希不一致.*shared/common/sample"):
            verify_payload.verify(self.root)

    def test_helper_older_than_rust_source_is_rejected(self):
        os.utime(self.helper, (OLD, OLD))
        os.utime(self.source, None)
        with self.assertRaisesRegex(RuntimeError, "早于 Rust 源码"):
            verify_payload.verify(self.root)

    def test_manifest_without_helper_is_rejected(self):
        self.manifest.write_text(json.dumps({"version": "0.1.35", "files": {}}), encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "未唯一记录"):
            verify_payload.verify(self.root)

    def test_missing_manifest_is_rejected(self):
        self.manifest.unlink()
        with self.assertRaisesRegex(RuntimeError, "manifest.json 缺失"):
            verify_payload.verify(self.root)

    def test_runtime_python_mismatch_is_rejected(self):
        with mock.patch.object(verify_payload, "runtime_version", return_value="3.12.0"):
            with self.assertRaisesRegex(RuntimeError, "而 .python-version 固定为 3.11.15"):
                verify_payload.verify(self.root)

    def test_missing_runtime_python_is_rejected(self):
        self.runtime.unlink()
        with self.assertRaisesRegex(RuntimeError, "内置 Python 运行时缺失"):
            verify_payload.verify(self.root)
