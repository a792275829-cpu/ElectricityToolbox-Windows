"""验收 Windows 安装包。请在专用 Windows 测试用户或虚拟机中执行。"""

import argparse
from contextlib import ExitStack
import hashlib
import json
import os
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


def accept_update_helper(old: Path, new: Path, expected: dict, target: str,
                         *, old_root: Path | None = None) -> None:
    """Use the released full-package helper and let it start the new GPUI window."""
    with ExitStack() as stack:
        directory = stack.enter_context(tempfile.TemporaryDirectory(prefix="tbu-"))
        work = Path(directory)
        if old_root is not None:
            root = work / "installation"
            clone_installation(old_root, root)
        else:
            root = stack.enter_context(installed(old))
        appdata = work / "appdata"
        appdata.mkdir()
        home = appdata / "com.electricity.toolbox"
        prepare_workspace(root, home)
        marker = home / "data/acceptance-marker.txt"
        marker.write_text("user-data-preserved", encoding="utf-8")
        cache = work / "cache"
        cache.mkdir()
        installer = cache / new.name
        shutil.copy2(new, installer)
        with installer.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        old_manifest = json.loads((root / "payload/manifest.json").read_text(encoding="utf-8"))
        service_dir = "core" if old_manifest.get("layout") == 3 else "电力工具箱"
        service = home / "app" / service_dir / "bin/toolbox-service.exe"
        helper = cache / "toolbox-update.exe"
        shutil.copy2(service, helper)
        host = root / "electricity-toolbox.exe"
        baseline = install_version(root)
        legacy = version_parts(baseline) <= version_parts("0.1.50")
        images = [host, service]
        if legacy:
            images.insert(1, root / "payload/runtime/python/python.exe")
        env = {**os.environ, "APPDATA": str(appdata)}
        children = []
        updater = None
        try:
            # Only the old process-exit handoff is simulated. The helper checks
            # these real images, installs the actual NSIS package and starts GPUI.
            for image in images:
                children.append(subprocess.Popen([image], creationflags=0x00000004))  # CREATE_SUSPENDED
            processes = [dict(pid=child.pid, path=str(image)) for child, image in zip(children, images)]
            if not legacy:
                for process, role in zip(processes, ("host", "service")):
                    process["role"] = role
            token = "release-acceptance"
            plan = cache / "plan.json"
            plan.write_text(json.dumps(dict(
                schema=1 if legacy else 3, installer=str(installer), size=installer.stat().st_size,
                sha256=digest, version=target, target_dir=str(root), app_home=str(home),
                processes=processes, token=token,
            )), encoding="utf-8")
            log = cache / "helper.log"
            status = cache / "status.json"
            with log.open("wb") as stderr:
                updater = subprocess.Popen(
                    [helper, "--windows-update-helper", plan], cwd=cache, env=env,
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=stderr,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
            deadline = time.monotonic() + 30
            while not status.is_file() and updater.poll() is None and time.monotonic() < deadline:
                time.sleep(0.1)
            require(status.is_file() and json.loads(status.read_text(encoding="utf-8"))["state"] == "ready",
                    f"旧版更新助手未就绪：{log.read_text(encoding='utf-8', errors='replace')}")
            (cache / "decision.json").write_text(json.dumps(dict(token=token, action="commit")), encoding="utf-8")
            for child in children:
                child.terminate()
                child.wait(timeout=10)
            code = updater.wait(timeout=900)
            result = json.loads(status.read_text(encoding="utf-8"))
            require(code == 0 and result.get("state") == "succeeded" and result.get("mode") == "full",
                    f"旧版更新助手未完成 {baseline} -> {target}：{result.get('error') or result['state']}")
            require(install_version(root) == target, "应用内更新后的版本不匹配")
            require_inventory(inventory(root), expected, "应用内更新")
            installed_state = json.loads((home / "state/installed.json").read_text(encoding="utf-8"))
            manifest = json.loads((root / "payload/manifest.json").read_text(encoding="utf-8"))
            require(installed_state["build"] == manifest["build"], "应用内更新未同步工作区")
            require(marker.read_text(encoding="utf-8") == "user-data-preserved", "应用内更新改变了工作区数据")
            print(f"WINDOWS_UPDATE_HELPER_ACCEPTANCE=OK {baseline} -> {target}")
        finally:
            for child in children:
                if child.poll() is None:
                    child.terminate()
                    child.wait(timeout=10)
            if updater is not None and updater.poll() is None:
                updater.terminate()
                updater.wait(timeout=10)
            # In a rollback the helper may relaunch the old host too. Restrict
            # cleanup to processes from these two disposable directories.
            subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                 "$roots = $env:TOOLBOX_ACCEPT_INSTALL, $env:TOOLBOX_ACCEPT_HOME; "
                 "Get-CimInstance Win32_Process | Where-Object { "
                 "$image = $_.ExecutablePath; $image -and "
                 "($roots | Where-Object { $image.StartsWith($_, "
                 "[StringComparison]::OrdinalIgnoreCase) }) } | "
                 "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"],
                env={**env, "TOOLBOX_ACCEPT_INSTALL": str(root) + os.sep,
                     "TOOLBOX_ACCEPT_HOME": str(home) + os.sep},
                check=True, timeout=30,
            )


def accept(old: Path, new: Path, patch: Path | None, repair_old: Path | None = None,
           expected_version: str | None = None, *, gpui: bool = False,
           new_root: Path | None = None, old_root: Path | None = None) -> None:
    for artifact in (old, new, patch, repair_old):
        if artifact is not None and not artifact.is_file():
            raise FileNotFoundError(artifact)
    for unpacked in (new_root, old_root):
        if unpacked is not None and not unpacked.is_dir():
            raise FileNotFoundError(unpacked)

    with ExitStack() as stack:
        fresh = new_root if new_root is not None else stack.enter_context(installed(new))
        target = install_version(fresh)
        require(expected_version is None or target == expected_version, "全新安装版本与发行版本不一致")
        expected = inventory(fresh)

        work = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="ElectricityToolboxAcceptance-")))
        if old_root is not None:
            helper_old = old_root
            upgrade = work / "upgrade"
            clone_installation(old_root, upgrade)
        else:
            upgrade = stack.enter_context(installed(old))
            helper_old = None
            if gpui:
                helper_old = work / "helper-old"
                clone_installation(upgrade, helper_old)
        baseline = install_version(upgrade)
        require(version_parts(target) > version_parts(baseline), "新包版本必须高于旧包")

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

        if repair_old is not None:
            with installed(repair_old) as repair:
                paused = install_version(repair)
                require(version_parts(baseline) < version_parts(paused) < version_parts(target),
                        "修复版本必须高于已暂停版本")
                repair_helper_old = work / "repair-helper-old" if gpui else None
                if repair_helper_old is not None:
                    clone_installation(repair, repair_helper_old)
                repair_home = work / "repair-workspace"
                prepare_workspace(repair, repair_home)
                (repair_home / marker).write_text(marker_text, encoding="utf-8")
                install_into(new, repair)
                require(install_version(repair) == target, "修复包未覆盖升级到目标版本")
                require_inventory(inventory(repair), expected, "暂停版本修复")
                prepare_workspace(repair, repair_home)
                require((repair_home / marker).read_text(encoding="utf-8") == marker_text,
                        "暂停版本修复改变了工作区数据")
                print(f"WINDOWS_REPAIR_ACCEPTANCE=OK {paused} -> {target}")
            if gpui:
                accept_update_helper(repair_old, new, expected, target, old_root=repair_helper_old)

        if gpui:
            uninstall_gpui(upgrade)
            require((home / marker).read_text(encoding="utf-8") == marker_text, "卸载改变了工作区数据")

        # stage, upgrade, and repair have already been proven SHA-256 identical to fresh.
        smoke_installation(fresh, gpui=gpui)
        if gpui:
            uninstall_gpui(fresh)
            accept_update_helper(old, new, expected, target, old_root=helper_old)
    print(f"WINDOWS_INSTALLER_ACCEPTANCE=OK {baseline} -> {target} "
          f"managed_entries={len(expected)} stale=0 patch={'verified' if patch else 'full-only'}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--old", type=Path, required=True, help="旧版完整 NSIS 包")
    parser.add_argument("--new", type=Path, required=True, help="本次完整 NSIS 包")
    parser.add_argument("--repair-old", type=Path, help="待验收的已暂停分发版本完整包")
    parser.add_argument("--new-root", type=Path, help="复用已解包的新版安装目录")
    parser.add_argument("--old-root", type=Path, help="复用已解包的旧版安装目录")
    parser.add_argument("--expected-version", help="全新安装必须匹配的发行版本")
    parser.add_argument("--gpui", action="store_true", help="使用目标安装中的 GPUI 主程序进行隔离冒烟")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--patch", type=Path, help="从旧包版本到新包版本的直达补丁")
    mode.add_argument("--full-only", action="store_true", help="仅验收重设基线的完整包")
    args = parser.parse_args()
    accept(args.old, args.new, args.patch, args.repair_old, args.expected_version, gpui=args.gpui,
           new_root=args.new_root, old_root=args.old_root)


if __name__ == "__main__":
    main()
