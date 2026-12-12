"""Verify a Windows release draft, then publish it only with --apply."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlencode

from release_github import REPOSITORY, ROOT, TAG, GitHub, ReleaseError, credential, tag_arg, tag_version

sys.path.insert(0, str(ROOT / "desktop/python"))
from github_update import UpdateError, trusted_url
from windows_delta import INDEX_NAME as INDEX, patch_name, select_windows_route

DIGEST = re.compile(r"sha256:([a-f0-9]{64})")
MAX_METADATA = 2 * 1024**2
PROOF = "release-manifest.json"


def installer_name(tag):
    return f"ElectricityToolbox_{tag[1:]}_windows_x64_setup.exe"


def check_candidate(api, tag):
    commit = api.tag_commit(tag)
    version = tag_version(tag)
    if any(tag_version(other) > version for other in api.version_tags()):
        raise ReleaseError("发行版本必须递增，远端已有更高版本标签")
    for release in api.releases():
        other = release["tag_name"]
        if (release["draft"] is False and TAG.fullmatch(other) and tag_version(other) >= version):
            raise ReleaseError("远端已公开同版本或更高版本")
    comparison = api.json(f"/compare/{commit}...main")
    if comparison["status"] not in {"ahead", "identical"} or comparison["behind_by"] != 0:
        raise ReleaseError("标签提交不属于远端 main")
    query = urlencode({"head_sha": commit, "branch": "main", "event": "push", "per_page": 100})
    runs = api.json(f"/actions/workflows/windows-desktop.yml/runs?{query}")["workflow_runs"]
    latest = max((run for run in runs if run["head_sha"] == commit and run["head_branch"] == "main"
                  and run["event"] == "push"), key=lambda run: run["id"], default=None)
    if latest is None or latest["status"] != "completed" or latest["conclusion"] != "success":
        raise ReleaseError("标签提交的 main Windows CI 未通过")
    return commit


def wait_for_success(api, tag, commit, wait, timeout=7200):
    deadline = time.monotonic() + timeout
    # Filter tag refs locally; the REST branch filter is documented for branches.
    query = urlencode({"head_sha": commit, "per_page": 100})
    while True:
        runs = api.json(f"/actions/workflows/release.yml/runs?{query}", missing=True)
        applicable = [run for run in (runs or {}).get("workflow_runs", [])
                      if run["head_sha"] == commit and run["head_branch"] == tag
                      and run["event"] in {"push", "workflow_dispatch"}]
        if applicable:
            latest = max(applicable, key=lambda run: (run["id"], run["run_attempt"]))
            if latest["status"] == "completed":
                if latest["conclusion"] != "success":
                    raise ReleaseError(f"{tag} 的 release.yml 未通过（{latest['conclusion']}）")
                jobs = api.json(f"/actions/runs/{latest['id']}/attempts/{latest['run_attempt']}/jobs")["jobs"]
                if {job["name"] for job in jobs if job["conclusion"] == "success"} >= {
                    "build-and-verify", "publish-draft"
                }:
                    return latest["id"], latest["run_attempt"]
                raise ReleaseError("发行工作流缺少成功完成的构建验收或草稿任务")
        if not wait or time.monotonic() >= deadline:
            raise ReleaseError(f"{tag} 尚无成功完成的 release.yml")
        time.sleep(min(20, max(0, deadline - time.monotonic())))


def asset_map(release):
    assets = {}
    for asset in release["assets"]:
        name = asset["name"]
        if (not re.fullmatch(r"[A-Za-z0-9_.-]+", name) or name in {".", ".."} or name in assets
                or asset["state"] != "uploaded" or type(asset["size"]) is not int
                or not 0 < asset["size"] <= 2 * 1024**3
                or not DIGEST.fullmatch(asset.get("digest") or "")):
            raise ReleaseError("GitHub 附件名称、状态、大小或摘要无效")
        assets[name] = {key: asset[key] for key in
                        ("id", "state", "size", "digest", "name")}
    return assets


def read_verified(api, asset, *, metadata=False, destination=None):
    size = asset["size"]
    if metadata and size > MAX_METADATA:
        raise ReleaseError(f"附件过大：{asset['name']}")
    remaining = size
    digest = hashlib.sha256()
    chunks = []
    with api.asset(asset["id"]) as response:
        if response.status != 200:
            raise ReleaseError(f"附件下载失败：{asset['name']}")
        while block := response.read(min(1024**2, remaining + 1)):
            remaining -= len(block)
            if remaining < 0:
                break
            digest.update(block)
            if destination is not None:
                destination.write(block)
            if metadata:
                chunks.append(block)
    if remaining or "sha256:" + digest.hexdigest() != asset["digest"]:
        raise ReleaseError(f"附件大小或摘要不一致：{asset['name']}")
    return b"".join(chunks)


def checked_pair(api, assets, name):
    sidecar = read_verified(api, assets[name + ".sha256"], metadata=True)
    expected = f"{assets[name]['digest'][7:]}  {name}".encode("ascii")
    if sidecar.rstrip(b"\r\n") != expected:
        raise ReleaseError(f"SHA-256 文件与附件不一致：{name}")
    return read_verified(api, assets[name], metadata=name == INDEX)


def draft_assets(api, release, tag, commit, *, proof_required=True):
    if release.get("tag_name") != tag or release.get("draft") is not True or release.get("prerelease") is not False:
        raise ReleaseError(f"{tag} 必须是尚未公开的稳定 Draft Release")
    assets = asset_map(release)
    if proof_required:
        if PROOF not in assets:
            raise ReleaseError("缺少构建证明清单")
        verify_proof(api, assets, release.get("body"), tag, commit)
    version = tag[1:]
    source_name = f"source-{version}.json"
    installer = installer_name(tag)
    required = {source_name, installer, installer + ".sha256", INDEX, INDEX + ".sha256"}
    try:
        source = json.loads(read_verified(api, assets[source_name], metadata=True))
        if (source["commit"] != commit or source["development"] is not False or source["dirty"] is not False
                or source["signing"] not in {"signed", "unsigned"} or type(source["full_only"]) is not bool):
            raise ReleaseError("构建来源与标签提交或正式构建要求不一致")
        index = json.loads(checked_pair(api, assets, INDEX))
        try:
            select_windows_route(index, "0.0.0", version, assets[installer]["size"], REPOSITORY)
        except UpdateError:
            raise ReleaseError("增量索引版本、格式、平台或路径无效") from None
        patches = {}
        edges = set()
        for edge in index["patches"]:
            base, target = edge["base"], edge["target"]
            tag_arg("v" + base)
            tag_arg("v" + target)
            if (base, target) in edges:
                raise ReleaseError("增量索引包含无效或重复路径")
            edges.add((base, target))
            if target != version:
                continue  # Previous Releases own the historical patch assets.
            name = patch_name(base, target)
            patches[name] = edge
            required.update({name, name + ".sha256"})
        if source["full_only"]:
            if edges:
                raise ReleaseError("完整包重设基线时增量索引须为空")
        elif not patches:
            raise ReleaseError("缺少本版本的 Windows x64 增量补丁")
        if set(assets) != required | ({PROOF} if proof_required else set()):
            raise ReleaseError("Draft Release 附件缺失或存在未列入索引的文件")
        checked_pair(api, assets, installer)
        for name, edge in patches.items():
            asset = assets[name]
            if edge["name"] != name or edge["size"] != asset["size"] or edge["digest"] != asset["digest"]:
                raise ReleaseError(f"增量索引摘要或大小与附件不一致：{name}")
            checked_pair(api, assets, name)
    except (KeyError, TypeError, json.JSONDecodeError, UnicodeError):
        raise ReleaseError("Draft Release 附件、构建来源或增量索引不完整") from None
    return assets


def proof_contents(tag, commit, body, assets):
    if not isinstance(body, str) or not body.strip():
        raise ReleaseError("发行正文为空")
    return dict(schema=1, tag=tag, commit=commit,
                body_sha256=hashlib.sha256(body.encode("utf-8")).hexdigest(),
                assets={name: {key: asset[key] for key in ("size", "digest")}
                        for name, asset in assets.items() if name != PROOF})


def verify_proof(api, assets, body, tag, commit):
    content = read_verified(api, assets[PROOF], metadata=True)
    repository = api.repo.removeprefix("/repos/")
    with tempfile.TemporaryDirectory(prefix="toolbox-release-proof-") as directory:
        path = Path(directory) / PROOF
        path.write_bytes(content)
        try:
            subprocess.run([
                "gh", "attestation", "verify", path, "--repo", repository,
                "--signer-workflow", f"{repository}/.github/workflows/release.yml",
                "--signer-digest", commit, "--source-ref", f"refs/tags/{tag}",
                "--source-digest", commit, "--deny-self-hosted-runners",
            ], env={**os.environ, "GH_TOKEN": api.token}, check=True, timeout=180,
                stdout=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            raise ReleaseError("GitHub 构建证明校验失败，请确认 gh CLI 可用") from None
    try:
        actual = json.loads(content)
    except ValueError:
        raise ReleaseError("构建证明清单格式无效") from None
    if actual != proof_contents(tag, commit, body, assets):
        raise ReleaseError("发行正文、附件摘要或版本来源与构建证明不一致")


def publish(api, tag, *, wait=False, apply=False):
    commit = check_candidate(api, tag)
    run = wait_for_success(api, tag, commit, wait)
    draft = api.release(tag)
    assets = draft_assets(api, draft, tag, commit)
    if not apply:
        print(f"{tag} 草稿通过校验，共 {len(assets)} 个附件。")
        return

    # Recheck after the potentially long downloads.
    current = api.release(tag)
    if (current["id"] != draft["id"] or current["draft"] is not True or current["prerelease"] is not False
            or current["body"] != draft["body"] or asset_map(current) != assets
            or check_candidate(api, tag) != commit or wait_for_success(api, tag, commit, False) != run):
        raise ReleaseError("校验期间草稿、附件或标签已变化")
    api.json(f"/releases/{draft['id']}", "PATCH", {"draft": False})
    published = api.release(tag)
    if (published["id"] != draft["id"] or published["draft"] is not False
            or published["prerelease"] is not False or published["body"] != draft["body"]
            or asset_map(published) != assets):
        raise ReleaseError("Release 已请求公开，回读状态或附件发生变化")
    print(f"{tag} 已公开，正在复核公开下载链路。", flush=True)
    for asset in published["assets"]:
        url = asset["browser_download_url"]
        if not trusted_url(url, REPOSITORY, f"download/{tag}/{asset['name']}"):
            raise ReleaseError(f"公开下载地址无效：{asset['name']}")
        with api.request(url, public=True) as response:
            if response.status != 200:
                raise ReleaseError(f"公开下载返回非 HTTP 200：{asset['name']}")
    print(f"{tag} 公开下载验证通过，共 {len(assets)} 个附件。")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--wait", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    try:
        publish(GitHub(credential()), tag_arg(args.tag), wait=args.wait, apply=args.apply)
    except ReleaseError as exc:
        parser.exit(1, f"{exc}\n")
    except (OSError, KeyError, ValueError, TypeError):
        parser.exit(1, "发布校验或请求失败\n")


if __name__ == "__main__":
    main()
