"""Keep all Windows release metadata and the tag in sync."""

import argparse
import datetime
import json
import re
import subprocess
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
VERSION = r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
JSON_FILES = ("desktop/package.json", "desktop/src-tauri/tauri.conf.json", "desktop/package-lock.json")
CARGO_DIRS = ("desktop/src-tauri", "native/price-xlsx", "desktop/gpui")
UNRELEASED = "## [Unreleased]"
BULLET = re.compile(r"^- (\S.*)$", re.M)


def release_changes(version):
    content = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    sections = re.split(r"(?=^## )", content, flags=re.M)
    matches = [section.strip() for section in sections
               if section.startswith(f"## [{version}]")]
    if len(matches) != 1:
        raise ValueError(f"CHANGELOG.md 必须包含唯一的 {version} 版本记录")
    heading, _, body = matches[0].partition("\n")
    date = heading.removeprefix(f"## [{version}] - ")
    if datetime.date.fromisoformat(date).isoformat() != date:
        raise ValueError("更新日志日期须为 YYYY-MM-DD")
    if not BULLET.search(body):
        raise ValueError(f"CHANGELOG.md 中 {version} 缺少具体更新内容")
    return matches[0]


def update_changelog(version, notes, date=None, *, from_unreleased=False):
    notes = list(dict.fromkeys(note.strip() for note in notes if note.strip()))
    if any("\n" in note or "\r" in note for note in notes):
        raise ValueError("--notes 每项须为一行")
    shanghai = datetime.timezone(datetime.timedelta(hours=8))
    date = date or datetime.datetime.now(shanghai).date().isoformat()
    if datetime.date.fromisoformat(date).isoformat() != date:
        raise ValueError("更新日志日期须为 YYYY-MM-DD")
    path = ROOT / "CHANGELOG.md"
    content = path.read_text(encoding="utf-8") if path.exists() else "# 更新日志\n\n"
    intro, *sections = re.split(r"(?=^## )", content, flags=re.M)
    if any(section.startswith(f"## [{version}]") for section in sections):
        raise ValueError(f"{version} 已有更新日志，请递增版本")
    drafts = [section for section in sections if section.splitlines()[0].rstrip() == UNRELEASED]
    if len(drafts) > 1:
        raise ValueError("CHANGELOG.md 包含重复的 Unreleased 节")
    draft = drafts[0][len(UNRELEASED):].strip() if drafts else ""
    if drafts:
        sections.remove(drafts[0])
    draft_notes = BULLET.findall(draft)
    body = []
    if from_unreleased and draft_notes:
        body.append(draft)
        draft = ""
        notes = [note for note in notes if note not in draft_notes]
    body.extend(f"- {note}" for note in notes)
    if not body:
        raise ValueError("更新版本须提供 --notes 或使用 --from-unreleased 消费已有草稿")
    release = f"## [{version}] - {date}\n\n" + "\n".join(body)
    items = [intro.rstrip(), UNRELEASED, draft, release, "".join(sections).rstrip()]
    return path, "\n\n".join(item for item in items if item) + "\n"


def metadata():
    for name in JSON_FILES:
        path = ROOT / name
        data = json.loads(path.read_text(encoding="utf-8"))
        yield path, data, None
    for directory in CARGO_DIRS:
        manifest = ROOT / directory / "Cargo.toml"
        source = manifest.read_text(encoding="utf-8")
        package = tomllib.loads(source)["package"]
        yield manifest, source, package
        lock = manifest.with_name("Cargo.lock")
        source = lock.read_text(encoding="utf-8")
        matches = [entry for entry in tomllib.loads(source)["package"]
                   if entry["name"] == package["name"] and "source" not in entry]
        if len(matches) != 1:
            raise ValueError(f"{lock.name} 缺少唯一的本地包 {package['name']}")
        yield lock, source, matches[0]


def check(tag=None):
    versions = {}
    for path, data, package in metadata():
        versions[str(path.relative_to(ROOT))] = (data if package is None else package)["version"]
        if path.name == "package-lock.json":
            versions["package-lock.json 根包"] = data["packages"][""]["version"]
    version = next(iter(versions.values()))
    mismatched = [name for name, value in versions.items() if value != version]
    if mismatched:
        raise ValueError("版本不一致，请执行 version.py set X.Y.Z：" + "、".join(mismatched))
    if not re.fullmatch(VERSION, version):
        raise ValueError("稳定版须使用 X.Y.Z")
    if tag and tag != "v" + version:
        raise ValueError(f"标签必须为 v{version}")
    return "v" + version


def cargo_version(path, source, package, version):
    heading = r"^\[package\][ \t]*$" if path.suffix == ".toml" else r"^\[\[package\]\][ \t]*$"
    sections = re.split(r"(?=^\[)", source, flags=re.M)
    for index, section in enumerate(sections):
        if not re.match(heading, section, re.M):
            continue
        parsed = tomllib.loads(section)["package"]
        entry = parsed if isinstance(parsed, dict) else parsed[0]
        if entry["name"] == package["name"] and "source" not in entry:
            sections[index], count = re.subn(r'^(version\s*=\s*)"[^"]+"', rf'\g<1>"{version}"',
                                             section, count=1, flags=re.M)
            if count:
                return "".join(sections)
    raise ValueError(f"无法更新 {path.relative_to(ROOT)} 的本地包版本")


def set_version(version, notes=(), date=None, *, from_unreleased=False):
    if not re.fullmatch(VERSION, version):
        raise ValueError("版本号须为 X.Y.Z")
    current = json.loads((ROOT / JSON_FILES[0]).read_text(encoding="utf-8"))["version"]
    tags = subprocess.check_output(["git", "tag", "-l"], cwd=ROOT, encoding="utf-8").splitlines()
    if any(tag.casefold().startswith(f"v{version}/") for tag in tags):
        raise ValueError(f"v{version} 与已有标签路径冲突")
    stable = [current, *(tag[1:] for tag in tags if re.fullmatch("v" + VERSION, tag, re.I))]
    highest = max(stable, key=lambda value: tuple(map(int, value.split("."))))
    if tuple(map(int, version.split("."))) <= tuple(map(int, highest.split("."))):
        raise ValueError(f"新版本必须大于当前版本及已有标签（最高 {highest}），不得复用或倒退")

    changes = [update_changelog(version, notes, date, from_unreleased=from_unreleased)]
    for path, data, package in metadata():
        if package is None:
            data["version"] = version
            if path.name == "package-lock.json":
                data["packages"][""]["version"] = version
            updated = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        else:
            updated = cargo_version(path, data, package, version)
        changes.append((path, updated))
    write_metadata(changes)


def write_metadata(changes):
    # Stage all writes first so an I/O error cannot leave a truncated lockfile.
    with tempfile.TemporaryDirectory(prefix=".toolbox-version-", dir=ROOT) as directory:
        pending = []
        for index, (path, content) in enumerate(changes):
            stage = Path(directory) / f"{index}.new"
            backup = None
            newline = "\n"
            if path.exists():
                original = path.read_bytes()
                newline = "\r\n" if b"\r\n" in original else "\n"
                backup = stage.with_suffix(".old")
                backup.write_bytes(original)
            stage.write_text(content, encoding="utf-8", newline=newline)
            pending.append((path, stage, backup))
        applied = []
        try:
            for path, stage, backup in pending:
                stage.replace(path)
                applied.append((path, backup))
        except OSError:
            for path, backup in reversed(applied):
                if backup is None:
                    path.unlink()
                else:
                    backup.replace(path)
            raise


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["check", "set"])
    parser.add_argument("version", nargs="?")
    parser.add_argument("--tag")
    parser.add_argument("--notes", action="append", default=[])
    parser.add_argument("--from-unreleased", action="store_true")
    parser.add_argument("--date", help="更新日志日期 YYYY-MM-DD，默认上海日期")
    parser.add_argument("--require-notes", action="store_true")
    parser.add_argument("--release-notes", type=Path, help="导出当前版本更新内容及安装说明")
    parser.add_argument("--github-output", type=Path)
    args = parser.parse_args()
    try:
        if args.action == "set":
            if args.tag and args.tag != f"v{args.version}":
                raise ValueError(f"标签必须为 v{args.version}")
            set_version(args.version or "", args.notes, args.date, from_unreleased=args.from_unreleased)
        elif args.from_unreleased or args.notes or args.date or args.version:
            parser.error("版本号、--notes、--date 和 --from-unreleased 仅用于 set")
        tag = check(args.tag)
        if args.require_notes or args.release_notes:
            changes = release_changes(tag[1:])
            if args.release_notes:
                install = (ROOT / "packaging/tauri/release_notes.md").read_text(encoding="utf-8").strip()
                args.release_notes.write_text(changes + "\n\n" + install + "\n", encoding="utf-8")
        if args.github_output:
            with args.github_output.open("a", encoding="utf-8") as stream:
                stream.write(f"tag={tag}\n")
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"{exc}\n")
    print(tag)


if __name__ == "__main__":
    main()
