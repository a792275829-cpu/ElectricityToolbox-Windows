"""Prepare the prior stable installer, collect accepted assets, and stage a GitHub draft."""

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

from release_github import TAG, GitHub, ReleaseError, credential, tag_arg, tag_version
from release_publish import INDEX, asset_map, installer_name, read_verified


def previous_stable(api, tag):
    candidates = (release for release in api.releases()
                  if release["draft"] is False and release["prerelease"] is False
                  and TAG.fullmatch(release["tag_name"])
                  and tag_version(release["tag_name"]) < tag_version(tag))
    release = max(candidates, key=lambda item: tag_version(item["tag_name"]), default=None)
    if release is None:
        raise ReleaseError("缺少可用于覆盖升级验收的上一稳定版本")
    return release


def baseline(api, tag, output):
    release = previous_stable(api, tag)
    name = installer_name(release["tag_name"])
    asset = asset_map({"assets": [item for item in release["assets"] if item["name"] == name]})[name]
    output.mkdir(parents=True, exist_ok=True)
    destination = output / name
    with destination.open("xb") as stream:
        read_verified(api, asset, destination=stream)
    print(destination.resolve())


def collect(tag, args):
    version = tag[1:]
    old_tag = "v" + args.old.name.removeprefix("ElectricityToolbox_").removesuffix("_windows_x64_setup.exe")
    if args.old.name != installer_name(tag_arg(old_tag)):
        raise ReleaseError("旧版安装包文件名无效")
    index_path = args.dist / f"updates-{version}" / INDEX
    index = json.loads(index_path.read_text(encoding="utf-8"))
    installer = args.dist / installer_name(tag)
    command = [sys.executable, "packaging/windows/accept_installer.py", "--old", args.old, "--new", installer]
    if args.full_only:
        if index["patches"]:
            raise ReleaseError("完整包基线索引须为空")
        command += ["--full-only"]
    else:
        edges = [edge for edge in index["patches"] if edge["base"] == old_tag[1:] and edge["target"] == version]
        if len(edges) != 1:
            raise ReleaseError("缺少上一稳定版到当前版的直达补丁")
        command += ["--patch", index_path.parent / edges[0]["name"]]
    subprocess.run(command, check=True)
    args.output.mkdir(parents=True, exist_ok=False)
    files = [installer, installer.with_suffix(".exe.sha256"), args.dist / f"source-{version}.json",
             *index_path.parent.iterdir()]
    for path in files:
        shutil.copy2(path, args.output / path.name)


def publish_draft(api, tag, repository, assets, notes):
    source = json.loads((assets / f"source-{tag[1:]}.json").read_text(encoding="utf-8"))
    commit = api.tag_commit(tag)
    if source["commit"] != commit or source["dirty"] is not False or source["development"] is not False:
        raise ReleaseError("产物来源与标签提交不一致")
    body = notes.read_text(encoding="utf-8")
    release = api.release(tag, missing=True)
    if release is None:
        release = api.json("/releases", "POST", {"tag_name": tag, "name": tag, "body": body,
                                                "draft": True, "prerelease": False})
    if release["draft"] is not True or release["prerelease"] is not False or release["body"] != body:
        raise ReleaseError("同标签 Release 已公开或草稿正文发生变化")
    existing = asset_map(release)
    expected = {}
    pending = []
    for path in sorted(assets.iterdir()):
        with path.open("rb") as stream:
            digest = "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()
        expected[path.name] = (path.stat().st_size, digest)
        if path.name not in existing:
            pending.append(path)
    if any(expected.get(name) != (asset["size"], asset["digest"]) for name, asset in existing.items()):
        raise ReleaseError("同标签草稿已有不同资产")
    if pending:
        subprocess.run(["gh", "release", "upload", tag, *pending, "--repo", repository], check=True)
    actual = api.release(tag)
    if (actual["id"] != release["id"] or actual["draft"] is not True
            or {name: (asset["size"], asset["digest"]) for name, asset in asset_map(actual).items()} != expected):
        raise ReleaseError("草稿上传后的状态或附件摘要不一致")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--tag", required=True)
    subparsers = parser.add_subparsers(dest="action", required=True)
    download = subparsers.add_parser("baseline")
    download.add_argument("--output", required=True, type=Path)
    stage = subparsers.add_parser("collect")
    stage.add_argument("--old", required=True, type=Path)
    stage.add_argument("--dist", required=True, type=Path)
    stage.add_argument("--output", required=True, type=Path)
    stage.add_argument("--full-only", action="store_true")
    draft = subparsers.add_parser("draft")
    draft.add_argument("--assets", required=True, type=Path)
    draft.add_argument("--notes", required=True, type=Path)
    args = parser.parse_args()
    try:
        tag = tag_arg(args.tag)
        if args.action == "collect":
            collect(tag, args)
        else:
            api = GitHub(credential(), args.repository)
            if args.action == "baseline":
                baseline(api, tag, args.output)
            else:
                publish_draft(api, tag, args.repository, args.assets, args.notes)
    except ReleaseError as exc:
        parser.exit(1, f"{exc}\n")
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        parser.exit(1, "发行准备或安装包验收失败\n")


if __name__ == "__main__":
    main()
