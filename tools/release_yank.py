"""Pause distribution of a published Windows version while preserving its assets."""

import argparse
import json

from release_ci import previous_stable
from release_github import PAUSE_NOTICE as NOTICE
from release_github import REPOSITORY, TAG, GitHub, ReleaseError, credential, tag_arg, tag_version
from release_publish import INDEX, asset_map, installer_name, read_verified
from github_update import UpdateError
from windows_delta import select_windows_route

def stable_fallback(api, tag):
    newer = (item for item in api.releases() if item["draft"] is False and item["prerelease"] is False
             and TAG.fullmatch(item["tag_name"]) and tag_version(item["tag_name"]) > tag_version(tag))
    return max(newer, key=lambda item: tag_version(item["tag_name"]), default=None) or previous_stable(api, tag)


def verify_stable(api, stable, *, public=False):
    tag = stable["tag_name"]
    name = installer_name(tag)
    assets = asset_map({"assets":[a for a in stable["assets"] if a["name"] in {INDEX, name}]})
    installer = assets[name]
    downloads = [(name, tag)]
    if INDEX in assets:
        index = json.loads(read_verified(api, assets[INDEX], metadata=True))
        try:
            select_windows_route(index, "0.0.0", tag[1:], installer["size"], REPOSITORY)
        except UpdateError:
            raise ReleaseError("备用稳定版的增量索引无效") from None
        downloads.append((INDEX, tag))
        for base in {edge["base"] for edge in index["patches"]}:
            route = select_windows_route(index, base, tag[1:], installer["size"], REPOSITORY)
            downloads.extend((edge["name"], "v" + edge["target"]) for edge in route)
    if public:
        latest = api.json("/releases/latest")
        if latest["tag_name"] != tag or latest["draft"] is not False or latest["prerelease"] is not False:
            raise ReleaseError(f"暂停后最新稳定渠道未切换到 {tag}")
        for name, owner in sorted(set(downloads)):
            url = f"https://github.com/{REPOSITORY}/releases/download/{owner}/{name}"
            with api.request(url, public=True) as result:
                if result.status != 200:
                    raise ReleaseError(f"稳定渠道下载不可用：{name}")


def yank(api, tag, *, apply=False):
    release = api.release(tag)
    if release.get("tag_name") != tag or release.get("draft") is not False:
        raise ReleaseError(f"{tag} 尚未公开")
    stable = stable_fallback(api, tag)
    verify_stable(api, stable)
    body = release.get("body") or ""
    if body.startswith(NOTICE) and release["prerelease"] is True:
        if apply:
            verify_stable(api, stable, public=True)
        print(f"{tag} 已暂停分发。")
        return
    updated_body = body if body.startswith(NOTICE) else "\n\n".join(filter(None, (NOTICE, body)))
    if not apply:
        print(f"{tag} 可以暂停分发，共保留 {len(release['assets'])} 个附件。稳定渠道：{stable['tag_name']}。")
        return
    api.json(f"/releases/{release['id']}", "PATCH",
             {"prerelease": True, "make_latest": "false", "body": updated_body})
    current = api.release(tag)
    if (current["id"] != release["id"] or current["prerelease"] is not True
            or current["draft"] is not False or current["body"] != updated_body
            or {item["id"]: (item["name"], item.get("size"), item.get("digest")) for item in current["assets"]}
            != {item["id"]: (item["name"], item.get("size"), item.get("digest")) for item in release["assets"]}):
        raise ReleaseError("暂停分发后回读状态、说明或附件不匹配")
    verify_stable(api, stable, public=True)
    print(f"{tag} 已暂停分发，共保留 {len(current['assets'])} 个附件。")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    try:
        yank(GitHub(credential()), tag_arg(args.tag), apply=args.apply)
    except ReleaseError as exc:
        parser.exit(1, f"{exc}\n")
    except (OSError, KeyError, ValueError, TypeError):
        parser.exit(1, "暂停分发校验或请求失败\n")


if __name__ == "__main__":
    main()
