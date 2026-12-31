from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "packaging/common")]
import prepare_payload
import prepare_workspace

TOPOLOGY = Path("modules/analysis/section_analysis/node_topology.md")


class TopologyPackagingTests(unittest.TestCase):
    def test_export_and_install_keep_topology_available_to_analysis(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            payload = base / "payload"
            source = payload / "app"
            source.mkdir(parents=True)
            prepare_payload.build_support.export_source(
                source, predicate=prepare_payload.runtime_source,
            )
            prepare_payload.validate_runtime_assets(source)
            files = {p.relative_to(source).as_posix(): prepare_workspace.digest(p)
                     for p in source.rglob("*") if p.is_file()}
            self.assertIn(TOPOLOGY.as_posix(), files)
            (payload / "manifest.json").write_text(json.dumps({
                "layout": 3, "version": "test", "build": "topology-test", "files": files,
            }))
            installed = base / "installed/app"
            prepare_workspace.install(
                payload, installed, data_root=base / "installed/data",
                state_root=base / "installed/state",
            )
            self.assertEqual((installed / TOPOLOGY).read_bytes(), (ROOT / TOPOLOGY).read_bytes())
            for asset in ("editor_theme.css", "editor_dialog.js"):
                asset_path = TOPOLOGY.parent / "tools" / asset
                self.assertEqual((installed / asset_path).read_bytes(), (ROOT / asset_path).read_bytes())
            # Resolve the same default path as the GUI, using only installed code.
            # This fixture exports source/assets, not a compiled native runtime.
            environment = {**os.environ, "TOOLBOX_DOMAIN_BACKEND": "auto", "TOOLBOX_XLSX_BACKEND": "auto"}
            environment.pop("TOOLBOX_NATIVE_BINARY", None)
            result = subprocess.run([
                sys.executable, "-B", "-c",
                "import sys; from pathlib import Path; "
                "sys.path[:0] = ['.', 'core', 'modules/analysis/section_analysis']; "
                "from toolbox.runtime import ToolPaths; "
                "from src.analyze_500kv_section_gaps import parse_topology_edges; "
                "path = ToolPaths(Path.cwd()).section_analysis_topology; "
                "edges, duplicates = parse_topology_edges(path); "
                "assert edges; print(f'{len(edges)} edges, {len(duplicates)} duplicates')",
            ], cwd=installed, env=environment, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("edges", result.stdout)

    def test_missing_or_empty_topology_blocks_payload(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary)
            for content in (None, "", " \n"):
                with self.subTest(content=content):
                    if content is not None:
                        path = source / TOPOLOGY
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_text(content, encoding="utf-8")
                    with self.assertRaisesRegex(FileNotFoundError, "node_topology"):
                        prepare_payload.validate_runtime_assets(source)


if __name__ == "__main__":
    unittest.main()
