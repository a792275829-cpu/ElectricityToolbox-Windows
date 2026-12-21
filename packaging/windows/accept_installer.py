"""验收 Windows 安装包。请在专用 Windows 测试用户或虚拟机中执行。"""

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

from build_updates import install_into, installed
from github_update import version_parts
from windows_delta import apply_patch, clone_installation, install_version, inventory


ROOT = Path(__file__).resolve().parents[2]


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def require_inventory(actual: dict, expected: dict, label: str) -> None:
    stale = actual.keys() - expected.keys()
    missing = expected.keys() - actual.keys()
    changed = {name for name in actual.keys() & expected.keys() if actual[name] != expected[name]}
    require(not (stale or missing or changed),
            f"{label}与全新安装不一致：残留 {len(stale)}，缺失 {len(missing)}，内容不同 {len(changed)}")


def prepare_workspace(installation: Path, home: Path) -> None:
    payload = installation / "payload"
    subprocess.run(
        [payload / "runtime/python/python.exe", "-I", "-X", "utf8", "-B",
         payload / "bootstrap/prepare_workspace.py", payload, home, "--managed"],
        cwd=home.parent, check=True, timeout=180,
    )
    state = json.loads((home / "state/installed.json").read_text(encoding="utf-8"))
    manifest = json.loads((payload / "manifest.json").read_text(encoding="utf-8"))
    require(state["build"] == manifest["build"], "隔离工作区记录的构建标识不匹配")


def smoke_installation(installation: Path, *, gpui: bool) -> None:
    command = [sys.executable, ROOT / "tools/smoke_windows_payload.py", installation / "payload"]
    if gpui:
        executable = installation / "electricity-toolbox.exe"
        require(executable.is_file(), "安装目录缺少 GPUI 主程序 electricity-toolbox.exe")
        command += ["--gpui-exe", executable]
    subprocess.run(command, check=True, timeout=600)


def uninstall_gpui(installation: Path) -> None:
    uninstaller = installation / "uninstall.exe"
    require(uninstaller.is_file(), "安装目录缺少卸载程序")
    marker = installation / "acceptance-unmanaged.txt"
    marker.write_text("keep", encoding="utf-8")
    subprocess.run([uninstaller, "/S", "/NS"], check=True, timeout=180)
    # NSIS launches a temporary copy of its uninstaller so it can remove itself.
    deadline = time.monotonic() + 180
    while uninstaller.exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    require(not any((installation / name).exists() for name in
                    ("uninstall.exe", "electricity-toolbox.exe", "payload")), "卸载后仍有受管程序文件")
    require(marker.read_text(encoding="utf-8") == "keep", "卸载影响了非受管文件")


def accept(old: Path, new: Path, patch: Path | None, repair_old: Path | None = None,
           expected_version: str | None = None, *, gpui: bool = False) -> None:
    for artifact in (old, new, patch, repair_old):
        if artifact is not None and not artifact.is_file():
            raise FileNotFoundError(artifact)

    with installed(new) as fresh, installed(old) as upgrade:
        target = install_version(fresh)
        require(expected_version is None or target == expected_version, "全新安装版本与发行版本不一致")
        baseline = install_version(upgrade)
        require(version_parts(target) > version_parts(baseline), "新包版本必须高于旧包")
        expected = inventory(fresh)

        with tempfile.TemporaryDirectory(prefix="ElectricityToolboxAcceptance-") as directory:
            work = Path(directory)
            home = work / "workspace"
            prepare_workspace(upgrade, home)
            marker = Path("data/acceptance-marker.txt")
            marker_text = "user-data-preserved"
            (home / marker).write_text(marker_text, encoding="utf-8")

            if patch is not None:
                stage = work / "restored"
                before = inventory(upgrade)
                clone_installation(upgrade, stage)
                apply_patch(stage, patch, baseline, target)
                require(install_version(stage) == target, "补丁还原后的版本不匹配")
                require_inventory(inventory(stage), expected, "补丁还原")
                require(inventory(upgrade) == before, "补丁还原改变了旧版基准")
                delta_home = work / "delta-workspace"
                shutil.copytree(home, delta_home)
                prepare_workspace(stage, delta_home)
                require((delta_home / marker).read_text(encoding="utf-8") == marker_text,
                        "补丁还原后的工作区数据发生变化")
                if gpui:
                    smoke_installation(stage, gpui=True)

            # Ensure the hook removes even a file absent from both installers.
            stale = upgrade / "payload" / "acceptance-stale-payload.tmp"
            require(not stale.exists() and not (fresh / "payload" / stale.name).exists(),
                    "验收残留标记与发行文件冲突")
            stale.write_text("remove during upgrade", encoding="utf-8")
            install_into(new, upgrade)
            require(install_version(upgrade) == target, "覆盖升级后的版本不匹配")
            require_inventory(inventory(upgrade), expected, "覆盖升级")
            prepare_workspace(upgrade, home)
            require((home / marker).read_text(encoding="utf-8") == marker_text, "覆盖升级改变了工作区数据")
            if gpui:
                smoke_installation(upgrade, gpui=True)

            if repair_old is not None:
                with installed(repair_old) as repair:
                    paused = install_version(repair)
                    require(version_parts(baseline) < version_parts(paused) < version_parts(target),
                            "修复版本必须高于已暂停版本")
                    repair_home = work / "repair-workspace"
                    prepare_workspace(repair, repair_home)
                    (repair_home / marker).write_text(marker_text, encoding="utf-8")
                    install_into(new, repair)
                    require(install_version(repair) == target, "修复包未覆盖升级到目标版本")
                    require_inventory(inventory(repair), expected, "暂停版本修复")
                    prepare_workspace(repair, repair_home)
                    require((repair_home / marker).read_text(encoding="utf-8") == marker_text,
                            "暂停版本修复改变了工作区数据")
                    if gpui:
                        smoke_installation(repair, gpui=True)
                    print(f"WINDOWS_REPAIR_ACCEPTANCE=OK {paused} -> {target}")

            if gpui:
                uninstall_gpui(upgrade)
                require((home / marker).read_text(encoding="utf-8") == marker_text, "卸载改变了工作区数据")

        smoke_installation(fresh, gpui=gpui)
        if gpui:
            uninstall_gpui(fresh)
    print(f"WINDOWS_INSTALLER_ACCEPTANCE=OK {baseline} -> {target} "
          f"managed_entries={len(expected)} stale=0 patch={'verified' if patch else 'full-only'}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--old", type=Path, required=True, help="旧版完整 NSIS 包")
    parser.add_argument("--new", type=Path, required=True, help="本次完整 NSIS 包")
    parser.add_argument("--repair-old", type=Path, help="待验收的已暂停分发版本完整包")
    parser.add_argument("--expected-version", help="全新安装必须匹配的发行版本")
    parser.add_argument("--gpui", action="store_true", help="使用目标安装中的 GPUI 主程序进行隔离冒烟")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--patch", type=Path, help="从旧包版本到新包版本的直达补丁")
    mode.add_argument("--full-only", action="store_true", help="仅验收重设基线的完整包")
    args = parser.parse_args()
    accept(args.old, args.new, args.patch, args.repair_old, args.expected_version, gpui=args.gpui)


if __name__ == "__main__":
    main()
