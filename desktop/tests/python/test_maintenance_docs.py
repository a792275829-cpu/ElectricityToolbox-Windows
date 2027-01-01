import importlib.util
import json
import re
import tempfile
import unittest
from pathlib import Path, PurePosixPath


TOOLBOX_TEST_TAGS = ()
ROOT = Path(__file__).resolve().parents[3]

AGENTS_MAX_BYTES = 6144
USER_GUIDE_MAX_BYTES = 16384
MAX_CHANGELOG_VERSIONS = 5

ALLOWED_ROOT_DOCS = {"README.md", "AGENTS.md", "CHANGELOG.md", "NOTICE.md"}
ALLOWED_DOCS_FILES = {
    "docs/README.md",
    "docs/windows-user-guide.md",
    "docs/project-structure.md",
    "docs/architecture.md",
    "docs/maintenance.md",
}
ALLOWED_INFRA_DOCS = {
    "desktop/assets/README.md",
    "packaging/common/release_notes.md",
}
ALLOWED_SKILL_DOCS = {
    ".agents/skills/visual-verification/SKILL.md",
    ".agents/skills/release-and-packaging/SKILL.md",
    ".agents/skills/excel-workbook-safety/SKILL.md",
    ".agents/skills/gpui-tool-integration/SKILL.md",
}
FORBIDDEN_ARCHIVE_DIRS = (
    "docs/releases",
    "docs/reviews",
    "docs/superpowers",
    "core/docs",
    "modules/analysis/section_analysis/docs",
    "说明文档",
)


def _load_doc_link_checker():
    spec = importlib.util.spec_from_file_location("check_doc_links", ROOT / "tools/check_doc_links.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class MaintenanceDocumentationTests(unittest.TestCase):
    def test_index_links_to_all_markdown(self):
        checker = _load_doc_link_checker()
        index = ROOT / "docs/README.md"
        registered = {target.resolve() for _, _, target, _ in checker.relative_links(index)}
        registered.add(index)
        missing = [name for name in checker.git_visible_markdown_files() if ROOT / name not in registered]
        self.assertFalse(missing, f"请在 docs/README.md 登记现行文档，历史稿留在 Git 或 Releases：{missing}")

    def test_all_markdown_links_and_anchors(self):
        checker = _load_doc_link_checker()
        anchor_cache = {}
        for filename in checker.git_visible_markdown_files():
            document = ROOT / PurePosixPath(filename)
            broken = list(checker.missing_links(document, anchor_cache))
            with self.subTest(document=filename):
                self.assertEqual(broken, [])

    def test_doc_link_checker_detects_missing_heading_anchor(self):
        checker = _load_doc_link_checker()
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "target.md").write_text("# 目标\n\n## 有效章节\n", encoding="utf-8")
            (base / "source.md").write_text(
                "[ok](target.md#有效章节)\n[bad](target.md#不存在的章节)\n",
                encoding="utf-8",
            )
            broken = list(checker.missing_links(base / "source.md"))
            self.assertEqual(len(broken), 1)
            self.assertEqual(broken[0][0], 2)
            self.assertIn("missing anchor", broken[0][1])

    def test_agents_md_size_budget(self):
        size = (ROOT / "AGENTS.md").stat().st_size
        self.assertLessEqual(
            size,
            AGENTS_MAX_BYTES,
            f"AGENTS.md is {size} bytes (limit {AGENTS_MAX_BYTES}); move detailed procedures to docs/maintenance.md or docs/architecture.md.",
        )

    def test_user_guide_size_budget(self):
        size = (ROOT / "docs/windows-user-guide.md").stat().st_size
        self.assertLessEqual(
            size,
            USER_GUIDE_MAX_BYTES,
            f"docs/windows-user-guide.md is {size} bytes (limit {USER_GUIDE_MAX_BYTES}); keep it a concise quick reference and move complex contracts to module READMEs.",
        )

    def test_project_structure_covers_all_catalog_tool_ids(self):
        catalog_text = (ROOT / "core/toolbox/tool_metadata.py").read_text(encoding="utf-8")
        tool_ids = re.findall(r'ToolMetadata\(\s*"([^"]+)"', catalog_text)
        self.assertEqual(len(tool_ids), 17)
        self.assertEqual(len(set(tool_ids)), 17)
        structure_text = (ROOT / "docs/project-structure.md").read_text(encoding="utf-8")
        missing = [tid for tid in tool_ids if f"`{tid}`" not in structure_text]
        self.assertEqual(
            missing,
            [],
            f"docs/project-structure.md is missing catalog tool_ids: {missing}",
        )

    def test_engineering_doc_whitelist_and_no_process_archives(self):
        md_files = _load_doc_link_checker().git_visible_markdown_files()
        root_docs = {f for f in md_files if "/" not in f}
        self.assertEqual(root_docs, ALLOWED_ROOT_DOCS)

        docs_files = {f for f in md_files if f.startswith("docs/")}
        self.assertEqual(
            docs_files,
            ALLOWED_DOCS_FILES,
            f"Unexpected files under docs/: {sorted(docs_files - ALLOWED_DOCS_FILES)}",
        )

        infra_docs = {
            f
            for f in md_files
            if f.startswith(("desktop/", "packaging/", "native/"))
        }
        self.assertEqual(
            infra_docs,
            ALLOWED_INFRA_DOCS,
            f"Unexpected engineering docs outside docs/: {sorted(infra_docs - ALLOWED_INFRA_DOCS)}",
        )

        skill_docs = {f for f in md_files if f.startswith(".agents/")}
        self.assertEqual(
            skill_docs,
            ALLOWED_SKILL_DOCS,
            f"Unexpected or missing project skills under .agents/: extra={sorted(skill_docs - ALLOWED_SKILL_DOCS)}, missing={sorted(ALLOWED_SKILL_DOCS - skill_docs)}",
        )

        for forbidden in FORBIDDEN_ARCHIVE_DIRS:
            self.assertFalse(
                (ROOT / forbidden).exists(),
                f"Forbidden historical/archive doc directory exists: {forbidden} (keep history in Git/Releases).",
            )

    def test_changelog_rolling_window(self):
        text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        versions = re.findall(r"^##\s+\[\d+\.\d+\.\d+\]", text, re.M)
        self.assertGreaterEqual(len(versions), 1, "CHANGELOG.md must keep at least the latest released version.")
        self.assertLessEqual(
            len(versions),
            MAX_CHANGELOG_VERSIONS,
            f"CHANGELOG.md has {len(versions)} released versions (limit {MAX_CHANGELOG_VERSIONS}); prune oldest entries (kept in Git history).",
        )

    def test_only_current_workflow_entry_points_and_pinned_actions(self):
        workflows = ROOT / ".github/workflows"
        self.assertEqual(
            {p.name for p in workflows.glob("*.yml")},
            {"windows-desktop.yml", "release.yml", "manage-notices.yml"},
        )
        docs = (ROOT / "docs/maintenance.md").read_text(encoding="utf-8")
        common = "./.github/actions/windows-toolchain"
        action = (ROOT / ".github/actions/windows-toolchain/action.yml").read_text(encoding="utf-8")
        for step in ("working-directory: desktop/gpui", "cargo test --locked", "--require-hashes -r packaging/windows/build-requirements.txt",
                     "packaging/windows/runtime-win-x64.lock.txt", "tools/run_tests.py full --strict"):
            self.assertIn(step, action)
        for path in workflows.glob("*.yml"):
            self.assertIn(path.name, docs)
            if path.name in {"windows-desktop.yml", "release.yml"}:
                self.assertIn(f"uses: {common}", path.read_text(encoding="utf-8"))
        for text in (action, *(p.read_text(encoding="utf-8") for p in workflows.glob("*.yml"))):
            for reference in re.findall(r"^\s*- uses: (.*)$", text, re.M):
                if reference != common:
                    self.assertRegex(reference, r"^[\w./-]+@[0-9a-f]{40} # v[0-9]+$")
        release = (workflows / "release.yml").read_text(encoding="utf-8")
        for marker in ("build-and-verify:", "environment: release", "needs: build-and-verify",
                       "id-token: write", "attestations: write", "tools/release_ci.py"):
            self.assertIn(marker, release)
        notices_wf = (workflows / "manage-notices.yml").read_text(encoding="utf-8")
        for marker in ("workflow_dispatch:", "permissions: {}", "contents: write", "tools/notices.py"):
            self.assertIn(marker, notices_wf)

    def test_runtime_lock_tracks_all_direct_pins_and_playwright_matches_node(self):
        windows = ROOT / "packaging/windows"
        pins = re.findall(r"^([\w-]+)==([^\s]+)", (windows / "requirements.txt").read_text(), re.M)
        locked = dict(re.findall(r"^([\w-]+)==([^\s]+)", (windows / "runtime-win-x64.lock.txt").read_text(), re.M))
        for name, version in pins:
            with self.subTest(dependency=name):
                self.assertEqual(locked[name.lower()], version)
        package = ROOT / "modules/upload/private_batch_upload/package.json"
        playwright = json.loads(package.read_text(encoding="utf-8"))["dependencies"]["playwright"]
        self.assertEqual(playwright, locked["playwright"])

    def test_root_python_modules_and_module_directories_payload_guardrail(self):
        import subprocess

        tracked = subprocess.check_output(
            ["git", "ls-files", "-c", "--", "*.py"],
            cwd=ROOT,
            text=True,
            encoding="utf-8",
        ).splitlines()
        bad_root_py = [name for name in tracked if "/" not in name and (ROOT / name).is_file()]
        self.assertEqual(
            bad_root_py,
            [],
            f"仓库根目录禁止散落 .py 文件，共享模块必须放在 shared/ 下：{bad_root_py}",
        )

        payload_spec = importlib.util.spec_from_file_location(
            "prepare_payload_guardrail", ROOT / "packaging/common/prepare_payload.py"
        )
        payload_mod = importlib.util.module_from_spec(payload_spec)
        assert payload_spec.loader is not None
        payload_spec.loader.exec_module(payload_mod)
        module_dirs = set(payload_mod.MODULE_DIRECTORIES)

        missing_dirs = sorted(d for d in module_dirs if not (ROOT / d).is_dir())
        self.assertEqual(
            missing_dirs,
            [],
            f"packaging/common/prepare_payload.py 的 MODULE_DIRECTORIES 包含不存在的目录：{missing_dirs}",
        )

        structure_text = (ROOT / "docs/project-structure.md").read_text(encoding="utf-8")
        referenced_top_dirs = {
            match.split("/", 1)[0]
            for match in re.findall(r"\|\s*`[a-z0-9-]+`\s*\|\s*`([^`/]+/)", structure_text)
        }
        unregistered = sorted(referenced_top_dirs - module_dirs)
        self.assertEqual(
            unregistered,
            [],
            f"docs/project-structure.md 工具映射中的业务目录未加入 MODULE_DIRECTORIES：{unregistered}",
        )
