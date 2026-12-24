"""Prepare the prior stable installer, collect accepted assets, and stage a GitHub draft."""

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

from release_github import PAUSE_NOTICE, ROOT, TAG, GitHub, ReleaseError, credential, tag_arg, tag_version
from release_publish import (INDEX, PROOF, asset_map, check_candidate, draft_assets, installer_name,
                             proof_contents, read_verified, verify_proof)


def previous_stable(api, tag, *, excluded=None):
    candidates = (release for release in api.releases()
                  if release["draft"] is False and release["prerelease"] is False
                  and TAG.fullmatch(release["tag_name"]) and release["tag_name"] != excluded
                  and tag_version(release["tag_name"]) < tag_version(tag))
    release = max(candidates, key=lambda item: tag_version(item["tag_name"]), default=None)
    if release is None:
        raise ReleaseError("缺少可用于覆盖升级验收的上一稳定版本")
    return release


def download_installer(api, release, output):
    name = installer_name(release["tag_name"])
    asset = asset_map({"assets": [item for item in release["assets"] if item["name"] == name]})[name]
    output.mkdir(parents=True, exist_ok=True)
    destination = output / name
    with destination.open("xb") as stream:
        read_verified(api, asset, destination=stream)
    print(destination.resolve())


def repair_baseline(api, tag, output, *, simulated=None):
    stable = previous_stable(api, tag)
    if simulated is not None:
        if stable["tag_name"] != simulated:
            raise ReleaseError("演练的暂停版本须为源码版本之前最新的稳定版")
        download_installer(api, stable, output)
        return
    lower, upper = tag_version(stable["tag_name"]), tag_version(tag)
    paused = [item for item in api.releases() if item["draft"] is False and item["prerelease"] is True
              and (item.get("body") or "").startswith(PAUSE_NOTICE)
              and TAG.fullmatch(item["tag_name"]) and lower < tag_version(item["tag_name"]) < upper]
    if paused:
        download_installer(api, max(paused, key=lambda item: tag_version(item["tag_name"])), output)


def collect(tag, args):
    version = tag[1:]
    old_tag = "v" + args.old.name.removeprefix("ElectricityToolbox_").removesuffix("_windows_x64_setup.exe")
    if args.old.name != installer_name(tag_arg(old_tag)):
        raise ReleaseError("旧版安装包文件名无效")
    index_path = args.dist / f"updates-{version}" / INDEX
    index = json.loads(index_path.read_text(encoding="utf-8"))
    installer = args.dist / installer_name(tag)
    command = [sys.executable, "packaging/windows/accept_installer.py", "--old", args.old,
               "--new", installer, "--expected-version", version, "--gpui"]
    if getattr(args, "new_root", None) is not None:
        command += ["--new-root", args.new_root]
    if getattr(args, "old_root", None) is not None:
        command += ["--old-root", args.old_root]
    if args.full_only:
        if index["patches"]:
            raise ReleaseError("完整包基线索引须为空")
        command += ["--full-only"]
    else:
        edges = [edge for edge in index["patches"] if edge["base"] == old_tag[1:] and edge["target"] == version]
        if len(edges) != 1:
            raise ReleaseError("缺少上一稳定版到当前版的直达补丁")
        command += ["--patch", index_path.parent / edges[0]["name"]]
    if args.repair_old is not None:
        command += ["--repair-old", args.repair_old]
    subprocess.run(command, check=True)
    args.output.mkdir(parents=True, exist_ok=False)
    files = [installer, installer.with_suffix(".exe.sha256"), args.dist / f"source-{version}.json",
             *index_path.parent.iterdir()]
    for path in files:
        shutil.copy2(path, args.output / path.name)


def local_assets(assets):
    items = []
    for path in sorted(assets.iterdir()):
        with path.open("rb") as stream:
            digest = "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()
        items.append(dict(name=path.name, id=len(items) + 1, digest=digest,
                          size=path.stat().st_size, state="uploaded"))
    return items


def checked_out_commit():
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()


def seal(tag, assets, notes):
    commit = checked_out_commit()
    body = notes.read_text(encoding="utf-8")
    local = local_assets(assets)

    class LocalBuild:
        @contextmanager
        def asset(self, ident):
            with (assets / local[ident - 1]["name"]).open("rb") as stream:
                stream.status = 200
                yield stream

    release = dict(tag_name=tag, draft=True, prerelease=False, assets=local)
    checked = draft_assets(LocalBuild(), release, tag, commit, proof_required=False)
    (assets / PROOF).write_text(json.dumps(proof_contents(tag, commit, body, checked),
                                          sort_keys=True) + "\n", encoding="utf-8")


def digests(items):
    return {name: (asset["size"], asset["digest"]) for name, asset in items.items()}


def publish_draft(api, tag, repository, assets, notes):
    source = json.loads((assets / f"source-{tag[1:]}.json").read_text(encoding="utf-8"))
    commit = check_candidate(api, tag)
    if source["commit"] != commit or source["dirty"] is not False or source["development"] is not False:
        raise ReleaseError("产物来源与标签提交不一致")
    body = notes.read_text(encoding="utf-8")
    local = asset_map({"assets": local_assets(assets)})
    content = json.loads((assets / PROOF).read_text(encoding="utf-8"))
    if content != proof_contents(tag, commit, body, local):
        raise ReleaseError("下载的构建产物与证明清单不一致")
    release = api.release(tag, missing=True)
    if release is None:
        release = api.json("/releases", "POST", {"tag_name": tag, "name": tag, "body": body,
                                                "draft": True, "prerelease": False})
    if release["draft"] is not True or release["prerelease"] is not False or release["body"] != body:
        raise ReleaseError("同标签 Release 已公开或草稿正文发生变化")
    existing = asset_map(release)
    expected = digests(local)
    pending = [assets / name for name in local if name not in existing]
    if any(expected.get(name) != identity for name, identity in digests(existing).items()):
        raise ReleaseError("同标签草稿已有不同资产")
    if pending:
        subprocess.run(["gh", "release", "upload", tag, *pending, "--repo", repository], check=True)
    actual = api.release(tag)
    if (actual["id"] != release["id"] or actual["draft"] is not True
            or actual["body"] != body or digests(asset_map(actual)) != expected):
        raise ReleaseError("草稿上传后的状态或附件摘要不一致")
    verify_proof(api, asset_map(actual), body, tag, commit)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--tag", required=True)
    subparsers = parser.add_subparsers(dest="action", required=True)
    download = subparsers.add_parser("baseline")
    download.add_argument("--output", required=True, type=Path)
    repair = subparsers.add_parser("repair-baseline")
    repair.add_argument("--output", required=True, type=Path)
    for command in (download, repair):
        command.add_argument("--simulate-paused", type=tag_arg)
    stage = subparsers.add_parser("collect")
    stage.add_argument("--old", required=True, type=Path)
    stage.add_argument("--dist", required=True, type=Path)
    stage.add_argument("--output", required=True, type=Path)
    stage.add_argument("--full-only", action="store_true")
    stage.add_argument("--repair-old", type=Path)
    stage.add_argument("--new-root", type=Path)
    stage.add_argument("--old-root", type=Path)
    subparsers.add_parser("candidate")
    verify = subparsers.add_parser("seal")
    verify.add_argument("--assets", required=True, type=Path)
    verify.add_argument("--notes", required=True, type=Path)
    draft = subparsers.add_parser("draft")
    draft.add_argument("--assets", required=True, type=Path)
    draft.add_argument("--notes", required=True, type=Path)
    args = parser.parse_args()
    try:
        tag = tag_arg(args.tag)
        if args.action == "collect":
            collect(tag, args)
        elif args.action == "seal":
            seal(tag, args.assets, args.notes)
        else:
            api = GitHub(credential(), args.repository)
            if args.action == "baseline":
                download_installer(api, previous_stable(api, tag, excluded=args.simulate_paused), args.output)
            elif args.action == "repair-baseline":
                repair_baseline(api, tag, args.output, simulated=args.simulate_paused)
            elif args.action == "candidate":
                if check_candidate(api, tag) != checked_out_commit():
                    raise ReleaseError("当前检出提交与远端附注标签不一致")
            else:
                publish_draft(api, tag, args.repository, args.assets, args.notes)
    except ReleaseError as exc:
        parser.exit(1, f"{exc}\n")
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        parser.exit(1, "发行准备或安装包验收失败\n")


if __name__ == "__main__":
    main()
