"""Check Windows payload provenance, managed files, and bundled runtime."""
from __future__ import annotations

import argparse
import importlib.util
import json
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HELPER = "core/bin/toolbox-service.exe"
sys.path.insert(0, str(ROOT / "tools"))
from release_source import inspect_source

spec = importlib.util.spec_from_file_location(
    "desktop_payload_sources", ROOT / "packaging/common/prepare_payload.py"
)
common = importlib.util.module_from_spec(spec)
spec.loader.exec_module(common)
build_support = common.build_support


def runtime_version(python: Path) -> str:
    result = subprocess.run(
        [str(python), "-c", 'import sys;print(".".join(map(str,sys.version_info[:3])))'],
        capture_output=True, text=True, check=True,
    )
    return result.stdout.strip()


def verify(root: Path = ROOT, *, development_build: bool = False, payload_dir: Path | None = None) -> str:
    payload = payload_dir or root / "dist/windows-payload"
    manifest_path = payload / "manifest.json"
    version = tomllib.loads((root / "desktop/gpui/Cargo.toml").read_text(encoding="utf-8"))["package"]["version"]
    if not manifest_path.is_file():
        raise RuntimeError("payload/manifest.json 缺失；请先运行 build.ps1（prepare_payload.py）重新生成 payload")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("version") != version:
        raise RuntimeError(
            f"payload 版本为 {manifest.get('version')}，应用版本为 {version}；"
            "请重新运行 build.ps1 重编译 toolbox-service.exe"
        )
    files = manifest.get("files")
    if not isinstance(files, dict) or HELPER not in files or sum(
        name.endswith("/bin/toolbox-service.exe") for name in files
    ) != 1:
        raise RuntimeError("payload 清单未唯一记录内置 toolbox-service.exe")
    app = payload / "app"
    helper = app / HELPER
    if not helper.is_file():
        raise RuntimeError("内置 toolbox-service.exe 缺失；请重新运行 build.ps1")

    current = inspect_source(root, development=development_build)
    provenance = manifest.get("source")
    if not isinstance(provenance, dict) or provenance.get("commit") != current["commit"]:
        raise RuntimeError("payload 来源提交与当前 Git HEAD 不一致；请重新运行 build.ps1")
    if provenance.get("development") is not development_build or (
        not development_build and provenance.get("dirty") is not False
    ):
        raise RuntimeError("payload 来源构建模式与当前构建不一致；请重新运行 build.ps1")

    source_files = manifest.get("source_files")
    if not isinstance(source_files, dict):
        raise RuntimeError("payload 缺少源码文件清单；请重新运行 build.ps1")
    expected_sources = {
        path.as_posix(): path for path in build_support.source_paths(
            root, predicate=common.runtime_source, tracked_only=not development_build
        )
    }
    for name in sorted(expected_sources.keys() | source_files.keys()):
        if name not in expected_sources or name not in source_files:
            raise RuntimeError(f"payload 源码文件清单已变更：{name}；请重新运行 build.ps1")
        if name not in files:
            raise RuntimeError(f"payload 受管清单缺少源码文件：{name}")
        if build_support.sha256(root / expected_sources[name]) != source_files[name]:
            raise RuntimeError(f"payload 源码内容已变更：{name}；请重新运行 build.ps1")

    assembled = {
        path.relative_to(app).as_posix(): path for path in app.rglob("*") if path.is_file()
    }
    for name in sorted(assembled.keys() | files.keys()):
        if name not in assembled or name not in files:
            raise RuntimeError(f"payload 文件与受管清单不一致：{name}；请重新运行 build.ps1")
        if build_support.sha256(assembled[name]) != files[name]:
            raise RuntimeError(f"payload 文件与受管清单哈希不一致：{name}；请重新运行 build.ps1")
    rust_inputs = list((root / "native/price-xlsx/src").rglob("*.rs")) + [
        p for p in (root / "native/price-xlsx/Cargo.toml", root / "native/price-xlsx/Cargo.lock") if p.is_file()
    ]
    sources = sorted(rust_inputs, key=lambda path: path.stat().st_mtime)
    if sources:
        newest = sources[-1]
        if helper.stat().st_mtime < newest.stat().st_mtime:
            raise RuntimeError(
                f"内置 toolbox-service.exe 早于 Rust 源码 {newest.relative_to(root).as_posix()}；"
                "请重新运行 build.ps1 重编译"
            )
        price_xlsx_bin = app / "modules/analysis/section_analysis/bin/toolbox-price-xlsx.exe"
        if price_xlsx_bin.is_file() and price_xlsx_bin.stat().st_mtime < newest.stat().st_mtime:
            raise RuntimeError(
                f"内置 toolbox-price-xlsx.exe 早于 Rust 源码 {newest.relative_to(root).as_posix()}；"
                "请重新运行 build.ps1 重编译"
            )
    pinned = (root / ".python-version").read_text(encoding="utf-8").strip()
    runtime = payload / "runtime/python/python.exe"
    if not runtime.is_file():
        raise RuntimeError("内置 Python 运行时缺失；请重新运行 build.ps1（prepare_payload.py）")
    if pinned:
        actual = runtime_version(runtime)
        if actual != pinned:
            raise RuntimeError(
                f"内置运行时为 Python {actual}，而 .python-version 固定为 {pinned}；"
                "请用该版本的 CPython 重新运行 build.ps1"
            )
    return f"PAYLOAD_FRESH=OK (version {version}, {len(files)} managed files, runtime Python {pinned or 'unpinned'})"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--development-build", action="store_true")
    parser.add_argument("--payload-dir", type=Path)
    args = parser.parse_args()
    try:
        print(verify(development_build=args.development_build, payload_dir=args.payload_dir))
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"PAYLOAD_FRESH=FAILED: {exc}", file=sys.stderr)
        raise SystemExit(1)
