"""Version changes must carry release notes and retain previous history."""
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

TOOLBOX_TEST_TAGS = ()

spec = importlib.util.spec_from_file_location(
    "release_version", Path(__file__).resolve().parents[3] / "packaging/tauri/version.py"
)
version = importlib.util.module_from_spec(spec)
spec.loader.exec_module(version)


class VersionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.override = patch.object(version, "ROOT", self.root)
        self.override.start()
        self.addCleanup(self.override.stop)
        tags = patch.object(version.subprocess, "check_output", return_value="")
        self.tags = tags.start()
        self.addCleanup(tags.stop)
        for name in version.JSON_FILES:
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            data = {"version": "0.1.3"}
            if "lock" in name:
                data["packages"] = {"": {"version": "0.1.3"}}
            path.write_text(json.dumps(data), encoding="utf-8")
        for directory, name in zip(version.CARGO_DIRS,
                                   ("electricity-toolbox", "toolbox-price-xlsx", "electricity-toolbox-gpui"),
                                   strict=True):
            cargo = self.root / directory
            cargo.mkdir(parents=True, exist_ok=True)
            (cargo / "Cargo.toml").write_text(f'[package]\nname = "{name}"\nversion = "0.1.3"\n',
                                             encoding="utf-8")
            (cargo / "Cargo.lock").write_text(f'[[package]]\nname = "{name}"\nversion = "0.1.3"\n'
                                              '[[package]]\nname = "dependency"\nversion = "0.1.3"\n',
                                              encoding="utf-8")
        self.history = "# 更新日志\n\n## [0.1.3] - 2026-10-13\n\n- 保留原版本说明。\n"
        (self.root / "CHANGELOG.md").write_text(self.history, encoding="utf-8")

    def test_set_syncs_versions_and_preserves_history(self):
        version.set_version("0.1.4", ["修复 Windows 安装与更新。", "验证安装包摘要。"], "2026-10-19")
        self.assertEqual(version.check("v0.1.4"), "v0.1.4")
        text = (self.root / "CHANGELOG.md").read_text(encoding="utf-8")
        self.assertIn(self.history.split("\n\n", 1)[1], text)
        notes = version.release_changes("0.1.4")
        self.assertIn("2026-10-19", notes)
        self.assertIn("验证安装包摘要", notes)
        self.assertNotIn("保留原版本说明", notes)
        self.assertIn('version = "0.1.4"', (self.root / "desktop/src-tauri/Cargo.lock").read_text(encoding="utf-8"))

    def test_set_preserves_changelog_line_endings(self):
        changelog = self.root / "CHANGELOG.md"
        for newline in (b"\n", b"\r\n"):
            with self.subTest(newline=newline):
                changelog.write_bytes(self.history.encode("utf-8").replace(b"\n", newline))
                path, content = version.update_changelog("0.1.4", ["具体变更"], "2026-10-19")
                # Reset the version files so each case exercises the full write path.
                for name in ("desktop/package.json", "desktop/src-tauri/tauri.conf.json", "desktop/package-lock.json"):
                    file = self.root / name
                    data = json.loads(file.read_text(encoding="utf-8"))
                    data["version"] = "0.1.3"
                    if "packages" in data:
                        data["packages"][""]["version"] = "0.1.3"
                    file.write_text(json.dumps(data), encoding="utf-8")
                package = self.root / "desktop/package.json"
                package.write_bytes(b'{\r\n  "version": "0.1.3"\r\n}\r\n')
                for directory in version.CARGO_DIRS:
                    for name in ("Cargo.toml", "Cargo.lock"):
                        file = self.root / directory / name
                        metadata = file.read_text(encoding="utf-8").replace('version = "0.1.4"', 'version = "0.1.3"')
                        file.write_bytes(metadata.replace("\n", "\r\n").encode("utf-8"))
                cargo = self.root / "desktop/gpui/Cargo.toml"
                version.set_version("0.1.4", ["具体变更"], "2026-10-19")
                self.assertEqual(path.read_bytes(), content.encode("utf-8").replace(b"\n", newline))
                if os.linesep == "\r\n":
                    for file in (package, cargo):
                        data = file.read_bytes()
                        self.assertIn(b"\r\n", data)
                        self.assertNotIn(b"\n", data.replace(b"\r\n", b""))

    def test_missing_notes_or_invalid_date_do_not_change_versions(self):
        for notes, date in [([], None), ([" "], None), (["变更\n## 注入标题"], None), (["具体变更"], "2026-02-30")]:
            with self.subTest(notes=notes, date=date), self.assertRaises(ValueError):
                version.set_version("0.1.4", notes, date)
            self.assertEqual(version.check(), "v0.1.3")
            self.assertEqual((self.root / "CHANGELOG.md").read_text(encoding="utf-8"), self.history)

    def test_absent_empty_and_duplicate_entries_block_release(self):
        for content in [self.history, "# 更新日志\n\n## [0.1.4] - 2026-10-19\n", "## [0.1.4] - 2026-10-19\n\n- 内容一\n\n## [0.1.4] - 2026-10-19\n\n- 内容二\n"]:
            (self.root / "CHANGELOG.md").write_text(content, encoding="utf-8")
            with self.assertRaises(ValueError):
                version.release_changes("0.1.4")

    def test_existing_version_is_not_overwritten(self):
        with self.assertRaises(ValueError):
            version.set_version("0.1.3", ["不应覆盖"], "2026-10-19")
        self.assertEqual((self.root / "CHANGELOG.md").read_text(encoding="utf-8"), self.history)

    def test_version_rollback_is_rejected_before_any_write(self):
        with self.assertRaises(ValueError):
            version.set_version('0.1.2', ['不得倒退'])
        self.assertEqual(version.check(), 'v0.1.3')
        self.assertEqual((self.root / 'CHANGELOG.md').read_text(encoding="utf-8"), self.history)

    def test_tags_block_both_reuse_and_downgrade(self):
        self.tags.return_value = "v0.1.6\nv0.2.0-alpha\nV0.1.5\n"
        for target in ("0.1.4", "0.1.5", "0.1.6"):
            with self.assertRaisesRegex(ValueError, "0.1.6"):
                version.set_version(target, ["说明"])
        self.assertEqual(version.check(), "v0.1.3")
        version.set_version("0.1.7", ["说明"])
        self.tags.return_value += "V0.1.8/test\n"
        with self.assertRaisesRegex(ValueError, "标签路径冲突"):
            version.set_version("0.1.8", ["说明"])

    def test_io_failure_restores_earlier_metadata(self):
        replace = Path.replace

        def fail_lock(stage, target):
            if target == self.root / "native/price-xlsx/Cargo.lock":
                raise PermissionError(target)
            return replace(stage, target)

        with patch.object(Path, "replace", fail_lock), self.assertRaises(PermissionError):
            version.set_version("0.1.4", ["说明"])
        self.assertEqual(version.check(), "v0.1.3")
        self.assertEqual((self.root / "CHANGELOG.md").read_text(encoding="utf-8"), self.history)

    def test_all_cargo_locks_checked_and_only_local_packages_rewritten(self):
        for directory in version.CARGO_DIRS:
            lock = self.root / directory / "Cargo.lock"
            original = lock.read_text(encoding="utf-8")
            lock.write_text(original.replace('"0.1.3"', '"0.1.2"', 1), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Cargo.lock"):
                version.check()
        version.set_version("0.1.4", ["说明"])
        self.assertEqual(version.check(), "v0.1.4")
        for directory in version.CARGO_DIRS:
            lock = self.root / directory / "Cargo.lock"
            self.assertIn('name = "dependency"\nversion = "0.1.3"', lock.read_text(encoding="utf-8"))

    def test_consume_drafts_and_keep_unreleased_at_top(self):
        path = self.root / "CHANGELOG.md"
        path.write_text(self.history + "\n## [Unreleased]\n\n### 修复\n\n- 中文草稿\n  更多细节\n",
                        encoding="utf-8")
        version.set_version("0.1.4", ["中文草稿", "附加说明"], "2026-10-19", from_unreleased=True)
        self.assertTrue(path.read_text(encoding="utf-8").startswith(
            "# 更新日志\n\n## [Unreleased]\n\n## [0.1.4]"))
        notes = version.release_changes("0.1.4")
        self.assertEqual(notes.count("- 中文草稿"), 1)
        self.assertIn("  更多细节", notes)
        self.assertIn("- 附加说明", notes)
        with self.assertRaises(ValueError):
            version.set_version("0.1.5", from_unreleased=True)

    def test_explicit_notes_keep_unreleased_draft(self):
        path = self.root / "CHANGELOG.md"
        path.write_text(self.history + "\n## [Unreleased]\n\n- 待处理\n", encoding="utf-8")
        version.set_version("0.1.4", ["已完成"], "2026-10-19")
        self.assertIn("## [Unreleased]\n\n- 待处理\n\n## [0.1.4]", path.read_text(encoding="utf-8"))

    def test_release_does_not_include_unreleased_history(self):
        (self.root / "CHANGELOG.md").write_text(
            "# 更新日志\n\n## [0.1.4] - 2026-10-19\n\n- 正式发布内容。\n\n"
            "## 未发布\n\n- 尚未发布的验证记录。\n\n" + self.history.split("\n\n", 1)[1], encoding="utf-8"
        )
        notes = version.release_changes("0.1.4")
        self.assertIn("正式发布内容", notes)
        self.assertNotIn("尚未发布", notes)
        self.assertNotIn("未发布", notes)
        self.assertNotIn("保留原版本", notes)


if __name__ == "__main__":
    unittest.main()
