"""Pause distribution of a published Windows version while preserving its assets."""

import argparse

from release_github import GitHub, ReleaseError, credential, tag_arg

NOTICE = "> ⚠️ **已暂停分发。** 请使用最新稳定版。此版本的历史附件保留供增量更新使用。"


def yank(api, tag, *, apply=False):
    release = api.release(tag)
    if release.get("tag_name") != tag or release.get("draft") is not False:
        raise ReleaseError(f"{tag} 尚未公开")
    body = release.get("body") or ""
    if body.startswith(NOTICE) and release["prerelease"] is True:
        print(f"{tag} 已暂停分发。")
        return
    updated_body = body if body.startswith(NOTICE) else "\n\n".join(filter(None, (NOTICE, body)))
    if not apply:
        print(f"{tag} 可以暂停分发，共保留 {len(release['assets'])} 个附件。")
        return
    api.json(f"/releases/{release['id']}", "PATCH",
             {"prerelease": True, "make_latest": "false", "body": updated_body})
    current = api.release(tag)
    if (current["id"] != release["id"] or current["prerelease"] is not True
            or current["draft"] is not False or current["body"] != updated_body
            or {item["id"]: (item["name"], item.get("size"), item.get("digest")) for item in current["assets"]}
            != {item["id"]: (item["name"], item.get("size"), item.get("digest")) for item in release["assets"]}):
        raise ReleaseError("暂停分发后回读状态、说明或附件不匹配")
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
