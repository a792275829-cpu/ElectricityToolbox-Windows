"""GitHub REST transport for release maintenance. Keep credentials on the API origin."""

import http.client
import json
import os
import re
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urljoin, urlsplit

ROOT = Path(__file__).resolve().parents[1]
API = "api.github.com"
REPOSITORY = "a792275829-cpu/ElectricityToolbox-Windows"
PAUSE_NOTICE = "> ⚠️ **已暂停分发。** 请使用最新稳定版。此版本的历史附件保留供增量更新使用。"
TAG = re.compile(r"v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")
SHA = re.compile(r"[a-f0-9]{40}")
ASSET_HOSTS = {"github.com", "release-assets.githubusercontent.com",
               "objects.githubusercontent.com", "github-releases.githubusercontent.com"}


class ReleaseError(ValueError):
    pass


def tag_arg(tag):
    if not TAG.fullmatch(tag):
        raise ReleaseError("标签须为 vX.Y.Z")
    return tag


def tag_version(tag):
    return tuple(map(int, tag_arg(tag)[1:].split(".")))


def credential():
    token = os.getenv("GH_TOKEN") or os.getenv("GITHUB_TOKEN")
    if not token:
        try:
            result = subprocess.run(
                ["git", "credential", "fill"], cwd=ROOT, text=True, capture_output=True, timeout=20,
                input=f"protocol=https\nhost=github.com\npath={REPOSITORY}.git\n\n",
                env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "Never"},
            )
        except (OSError, subprocess.SubprocessError):
            raise ReleaseError("无法获取 GitHub 凭据") from None
        if result.returncode == 0:
            token = next((line.partition("=")[2] for line in result.stdout.splitlines()
                          if line.startswith("password=")), None)
    if not token or not re.fullmatch(r"[A-Za-z0-9_.-]+", token.strip()):
        raise ReleaseError("请配置 GH_TOKEN、GITHUB_TOKEN 或 Git 凭据")
    return token.strip()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        return None


class GitHub:
    def __init__(self, token, repository=REPOSITORY, opener=None):
        if not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", repository):
            raise ReleaseError("GitHub 仓库格式无效")
        self.repo = f"/repos/{repository}"
        self.token = token
        self.open = opener or urllib.request.build_opener(NoRedirect()).open

    def request(self, path, method="GET", data=None, *, asset=False, public=False, missing=False):
        url = path if public else f"https://{API}{path}"
        payload = json.dumps(data).encode("utf-8") if data is not None else None
        for _ in range(8):
            target = urlsplit(url)
            allowed = ASSET_HOSTS if public else {API} | (ASSET_HOSTS if asset else set())
            if target.scheme != "https" or target.netloc not in allowed:
                raise ReleaseError("GitHub 请求或跳转目标无效")
            headers = {"User-Agent": "ElectricityToolbox-release",
                       "Accept": "application/octet-stream" if asset else "application/vnd.github+json"}
            if target.netloc == API and not public:
                headers["Authorization"] = f"Bearer {self.token}"
                headers["X-GitHub-Api-Version"] = "2022-11-28"
                if payload is not None:
                    headers["Content-Type"] = "application/json"
            try:
                return self.open(urllib.request.Request(url, data=payload, headers=headers, method=method),
                                 timeout=90)
            except urllib.error.HTTPError as exc:
                with exc:
                    code = exc.code
                    location = exc.headers.get("Location")
                if code == 404 and missing:
                    return None
                if (location and code in {301, 302, 303, 307, 308}
                        and (method == "GET" or code in {307, 308})):
                    url = urljoin(url, location)
                    continue
                raise ReleaseError(f"GitHub API 返回 HTTP {code}") from None
            except (OSError, ValueError, http.client.HTTPException):
                raise ReleaseError("GitHub 连接失败") from None
        raise ReleaseError("GitHub 请求重定向过多")

    def json(self, suffix, method="GET", data=None, *, missing=False):
        response = self.request(self.repo + suffix, method, data, missing=missing)
        if response is None:
            return None
        with response:
            return json.load(response)

    def release(self, tag, *, missing=False):
        # The tag lookup can omit drafts. The authenticated list includes them.
        release = self.json(f"/releases/tags/{tag}", missing=True)
        if release is not None:
            return release
        for release in self.releases():
            if release["tag_name"] == tag:
                return release
        if not missing:
            raise ReleaseError(f"找不到 {tag} Release")
        return None

    def releases(self):
        for page in range(1, 101):
            releases = self.json(f"/releases?per_page=100&page={page}")
            yield from releases
            if len(releases) < 100:
                return
        raise ReleaseError("GitHub Release 列表超过分页上限")

    def tag_commit(self, tag):
        ref = self.json(f"/git/ref/tags/{tag_arg(tag)}")["object"]
        if ref["type"] != "tag" or not SHA.fullmatch(ref["sha"]):
            raise ReleaseError("正式发行要求附注标签（git tag -a）")
        annotation = self.json(f"/git/tags/{ref['sha']}")
        target = annotation["object"]
        if (annotation["tag"] != tag or not annotation["message"].strip()
                or target["type"] != "commit" or not SHA.fullmatch(target["sha"])):
            raise ReleaseError("附注标签名称、消息或提交不匹配")
        return target["sha"]

    def version_tags(self):
        for page in range(1, 101):
            tags = self.json(f"/tags?per_page=100&page={page}")
            yield from (item["name"] for item in tags if TAG.fullmatch(item["name"]))
            if len(tags) < 100:
                return
        raise ReleaseError("GitHub 标签列表超过分页上限")

    def asset(self, asset_id):
        if type(asset_id) is not int or asset_id <= 0:
            raise ReleaseError("GitHub 附件 ID 无效")
        return self.request(f"{self.repo}/releases/assets/{asset_id}", asset=True)
