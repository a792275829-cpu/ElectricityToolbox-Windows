#!/usr/bin/env python3
"""统一测试入口：按档位逐模块运行仓库里的 unittest 用例。

所有 Python 测试目录统一在 GROUP_DIRECTORIES 注册，逐模块启动子进程并设置超时。
默认 fast 过滤工具箱和业务目录中含 GUI／联网提示的模块；显式 --group 不作过滤。
full 包含全部 Python 组和可选 Node 组；缺少 Node 时明确报告跳过。

用法（在仓库任意目录执行）：

    .venv\\Scripts\\python.exe tools/run_tests.py                   # fast 档（默认）
    .venv\\Scripts\\python.exe tools/run_tests.py full              # 全量，含 GUI、联网与 500kV
    .venv\\Scripts\\python.exe tools/run_tests.py --list            # 只打印分档结果
    .venv\\Scripts\\python.exe tools/run_tests.py --group desktop
    .venv\\Scripts\\python.exe tools/run_tests.py --module test_date_inputs --module test_verify_payload

CI 用法：先设置 `TOOLBOX_XLSX_BACKEND=rust` 之类的后端变量，再用 `--module`
组合出需要 Rust 后端的模块；环境变量会原样传给子进程。

子进程的 TEMP/TMP/TMPDIR 一律指向本轮专用的临时目录。缺少这些变量时
`tempfile.gettempdir()` 会退回当前目录，测试就会在仓库里留下 `安装`、
`升级` 这类空目录（历史上已经出现过）。
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOLBOX = ROOT / "core"
SECTION = ROOT / "modules/analysis/section_analysis"
DESKTOP_TESTS = ROOT / "desktop/tests/python"
TOOLBOX_TESTS = TOOLBOX / "tests"
SECTION_TESTS = SECTION / "tests"

# 需要窗口或外网的用例不在 fast 档跑：无窗口、无网络时它们不是报错而是等待。
GUI_HINTS = re.compile(r"\btkinter\b|\bTk\(\)|\bttk\.")
NETWORK_HINTS = re.compile(r"\brequests\b|urlopen|\bplaywright\b|\bsocket\.|\bhttp\.client\b")

DEFAULT_TIMEOUT = 300
GROUP_DIRECTORIES = {
    "toolbox": (TOOLBOX, TOOLBOX_TESTS),
    "section": (SECTION, SECTION_TESTS),
    "desktop": (ROOT, DESKTOP_TESTS),
    "market-report": (ROOT / "modules/reports/market_report", ROOT / "modules/reports/market_report/tests"),
    "report": (ROOT / "modules/reports/daily_report/scripts", ROOT / "modules/reports/daily_report/tests"),
    "trade": (ROOT / "modules/analysis/trade_analysis", ROOT / "modules/analysis/trade_analysis/tests"),
    "summary": (ROOT / "modules/upload/energy_summary", ROOT / "modules/upload/energy_summary/tests"),
    "wind": (ROOT / "modules/collectors/wind_forecast", ROOT / "modules/collectors/wind_forecast/tests"),
}
NODE_TESTS = ROOT / "modules/upload/private_batch_upload/tests"


@dataclass
class Case:
    name: str
    kind: str            # GROUP_DIRECTORIES 中的组或 node
    module: str          # 模块文件名（Python 不含 .py，Node 保留 .mjs）
    tags: set[str] = field(default_factory=set)
    platforms: tuple[str, ...] = ()
    explicit_tags: bool = True
    path: Path | None = None


@dataclass
class Outcome:
    case: Case
    status: str          # OK | FAIL | TIMEOUT | SKIP | N/A (declared platform)
    seconds: float
    detail: str = ""
    tests: int | None = None
    skips: list[dict[str, str]] = field(default_factory=list)


def declared_platforms(path: Path) -> tuple[str, ...]:
    for statement in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(statement, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == "TOOLBOX_TEST_PLATFORMS"
                for target in statement.targets):
            values = ast.literal_eval(statement.value)
            if not isinstance(values, (tuple, list)) or any(
                    value not in {"win32", "linux"} for value in values):
                raise ValueError(f"{path.name}: TOOLBOX_TEST_PLATFORMS 必须是平台名称元组")
            return tuple(values)
    return ()


def has_explicit_tags(path: Path) -> bool:
    text = path.read_text(encoding="utf-8", errors="ignore")
    for statement in ast.parse(text).body:
        if isinstance(statement, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == "TOOLBOX_TEST_TAGS"
                for target in statement.targets):
            return True
    return False


def classify(path: Path, *, legacy_desktop: bool = False) -> set[str]:
    text = path.read_text(encoding="utf-8", errors="ignore")
    for statement in ast.parse(text).body:
        if isinstance(statement, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == "TOOLBOX_TEST_TAGS"
                for target in statement.targets):
            tags = ast.literal_eval(statement.value)
            if not isinstance(tags, (tuple, list, set)) or any(
                    tag not in {"gui", "network"} for tag in tags):
                raise ValueError(f"{path.name}: TOOLBOX_TEST_TAGS 只允许 gui、network，或空元组")
            return set(tags)
    if legacy_desktop:
        return set()
    tags = set()
    if GUI_HINTS.search(text):
        tags.add("gui")
    if NETWORK_HINTS.search(text):
        tags.add("network")
    return tags


def group_cases(group: str) -> list[Case]:
    if group == "node":
        paths = sorted(NODE_TESTS.glob("*.test.mjs"))
        paths += sorted(TOOLBOX_TESTS.glob("test_*.mjs"))
        return [Case(f"node:{path.name}", "node", path.name, path=path) for path in paths]
    _, directory = GROUP_DIRECTORIES[group]
    cases: list[Case] = []
    for path in sorted(directory.glob("test_*.py")):
        cases.append(Case(
            f"{group}:{path.stem}", group, path.stem,
            classify(path, legacy_desktop=group == "desktop"),
            declared_platforms(path),
            has_explicit_tags(path),
            path,
        ))
    return cases


def all_cases() -> list[Case]:
    return [case for group in [*GROUP_DIRECTORIES, "node"] for case in group_cases(group)]


def find_modules(modules: list[str]) -> list[Case]:
    index: dict[str, list[Case]] = {}
    for case in all_cases():
        for key in (case.name, case.module):
            index.setdefault(key, []).append(case)
    found: list[Case] = []
    for wanted in modules:
        key = wanted if ":" in wanted or wanted.endswith(".mjs") else Path(wanted).stem
        matches = index.get(key, [])
        if not matches:
            raise SystemExit(f"找不到测试模块：{wanted}")
        for case in matches:
            if case not in found:
                found.append(case)
    return found


def select(tier: str, groups: list[str], modules: list[str]) -> list[Case]:
    if modules:
        return find_modules(modules)
    cases = [case for group in dict.fromkeys(groups) for case in group_cases(group)]
    if tier == "fast":
        cases = [case for case in cases if case.kind not in {"section", "node"}
                 and not (case.tags & {"gui", "network"})]
    return cases


def node_executable() -> str | None:
    portable = ROOT / "runtime/node/node.exe"
    return str(portable) if portable.is_file() else shutil.which("node")


def command_for(case: Case) -> tuple[list[str], Path]:
    if case.kind == "node":
        node = node_executable()
        if node is None:
            raise FileNotFoundError("Node.js 不可用；初始化上传工具后可运行 --group node")
        path = NODE_TESTS / case.module
        if not path.is_file():
            path = TOOLBOX_TESTS / case.module
        return [node, "--test", str(path)], ROOT
    cwd, directory = GROUP_DIRECTORIES[case.kind]
    worker = str(ROOT / "tools/unittest_worker.py")
    if case.kind == "toolbox":
        return [sys.executable, worker, "-v", f"tests.{case.module}"], cwd
    return [sys.executable, worker, "discover", "-s", str(directory),
            "-p", f"{case.module}.py", "-v"], cwd


def environment_for(case: Case, scratch: Path) -> dict[str, str]:
    env = os.environ.copy()
    # Tests must not read or update the checkout's real configs or login state.
    data = scratch / "data"
    data.mkdir(exist_ok=True)
    env["TOOLBOX_CODE_ROOT"] = str(ROOT)
    env["TOOLBOX_DATA_ROOT"] = str(data)
    paths = [str(ROOT), str(TOOLBOX)]
    if case.kind == "toolbox":
        paths.append(str(TOOLBOX_TESTS))
    current = env.get("PYTHONPATH")
    if current:
        paths.append(current)
    env["PYTHONPATH"] = os.pathsep.join(paths)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["TOOLBOX_TEST_RESULT"] = str(scratch / "unittest-result.json")
    # tempfile 在没有这些变量时会退回当前目录，测试会把空目录留在仓库里。
    for name in ("TEMP", "TMP", "TMPDIR"):
        env[name] = str(scratch)
    return env


def tail(text: str, limit: int = 25) -> str:
    lines = [line for line in text.rstrip().splitlines() if line.strip()]
    return "\n".join(lines[-limit:])


def run_case(case: Case, scratch: Path, timeout: int) -> Outcome:
    started = time.monotonic()
    if case.platforms and sys.platform not in case.platforms:
        return Outcome(case, "N/A", 0, f"声明的平台为 {','.join(case.platforms)}，当前 {sys.platform} 不适用。")
    try:
        command, cwd = command_for(case)
    except FileNotFoundError as exc:
        return Outcome(case, "SKIP", 0, str(exc))
    try:
        result = subprocess.run(
            command, cwd=str(cwd), env=environment_for(case, scratch),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return Outcome(case, "TIMEOUT", time.monotonic() - started,
                       f"超过 {timeout}s 未结束（GUI 或联网用例请加 --group/--module 单独跑）")
    elapsed = time.monotonic() - started
    (scratch / "stdout.log").write_text(result.stdout, encoding="utf-8")
    (scratch / "stderr.log").write_text(result.stderr, encoding="utf-8")
    if case.kind == "node":
        return Outcome(case, "OK" if result.returncode == 0 else "FAIL", elapsed,
                       tail(result.stderr or result.stdout) if result.returncode else "")
    try:
        data = json.loads((scratch / "unittest-result.json").read_text(encoding="utf-8"))
        tests, skips = data["tests"], data["skipped"]
        if type(tests) is not int or tests < 0 or not isinstance(skips, list):
            raise ValueError("invalid result")
        if any(not isinstance(item, dict) or not isinstance(item.get("reason"), str) or
               not isinstance(item.get("test"), str) for item in skips):
            raise ValueError("invalid skipped tests")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return Outcome(case, "FAIL", elapsed, f"没有有效的 unittest 执行结果：{exc}\n{tail(result.stderr or result.stdout)}")
    detail = f"用例 {tests}，执行 {max(0, tests - len(skips))}，跳过 {len(skips)}。"
    if skips:
        detail += "\n" + "\n".join(f"{item['test']}：{item['reason']}" for item in skips)
    if result.returncode or data.get("errors") or data.get("failures"):
        return Outcome(case, "FAIL", elapsed, detail + "\n" + tail(result.stderr or result.stdout), tests, skips)
    if tests == 0 and not skips:
        return Outcome(case, "FAIL", elapsed, "没有发现任何测试用例。", tests, skips)
    return Outcome(case, "SKIP" if tests <= len(skips) else "OK", elapsed, detail, tests, skips)


def print_list(cases: list[Case]) -> None:
    for case in cases:
        tags = ",".join(sorted(case.tags)) or "fast"
        print(f"{case.name:<58} {tags}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="按档位运行电力工具箱的 unittest 用例")
    parser.add_argument("tier", nargs="?", default="fast", choices=["fast", "full"])
    parser.add_argument("--group", action="append", default=[],
                        choices=[*GROUP_DIRECTORIES, "node"],
                        help="只跑某个完整分组，可重复，不受 fast 过滤")
    parser.add_argument("--module", action="append", default=[],
                        help="指定模块文件名（可重复），忽略档位与分组")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT,
                        help=f"单模块超时秒数，默认 {DEFAULT_TIMEOUT}")
    parser.add_argument("--list", action="store_true", help="只打印本轮会跑哪些模块")
    parser.add_argument("--check-tags", action="store_true",
                        help="校验所选 Python 测试模块均已显式声明 TOOLBOX_TEST_TAGS")
    parser.add_argument("--compact", action="store_true",
                        help="紧凑输出：隐藏通过模块详情，失败日志落盘到 --log-dir")
    parser.add_argument("--log-dir", type=Path,
                        help="保存失败/超时模块完整 stdout/stderr 日志的目录（--compact 默认 .toolbox/logs/tests）")
    parser.add_argument("--keep-temp", action="store_true", help="保留本轮临时目录便于排查")
    parser.add_argument("--strict", action="store_true", help="模块依赖缺失导致的跳过视为失败；发行验证必用")
    parser.add_argument("--report", type=Path, help="保存逐模块执行计数与跳过原因 JSON")
    args = parser.parse_args(argv)

    if args.timeout <= 0:
        parser.error("--timeout 必须大于 0")
    groups = args.group or (list(GROUP_DIRECTORIES) if args.tier == "fast"
                            else [*GROUP_DIRECTORIES, "node"])
    cases = select("full" if args.group else args.tier, groups, args.module)
    if (args.group and "node" in args.group or args.module and any(
            case.kind == "node" for case in cases)) and node_executable() is None:
        parser.error("Node.js 不可用，无法执行显式指定的 node 分组")
    if not cases:
        print("没有匹配的用例，未执行验证。")
        return 1
    if args.check_tags:
        missing = [
            str(case.path.relative_to(ROOT)) if case.path else case.name
            for case in cases
            if case.kind != "node" and not case.explicit_tags
        ]
        if missing:
            print("以下测试模块缺少顶层 TOOLBOX_TEST_TAGS 声明（请显式声明 () 或 ('gui', 'network')）：")
            for item in missing:
                print(f"  - {item}")
            return 1
        print(f"TOOLBOX_TEST_TAGS 校验通过（{sum(c.kind != 'node' for c in cases)} 个模块）。")
        return 0
    if args.list:
        print_list(cases)
        return 0

    log_dir = args.log_dir or (ROOT / ".toolbox" / "logs" / "tests" if args.compact else None)
    if log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)

    scratch_root = Path(tempfile.mkdtemp(prefix="toolbox-tests-"))
    print(f"档位={args.tier} 分组={','.join(groups)} 用例={len(cases)} 临时目录={scratch_root}", flush=True)
    outcomes: list[Outcome] = []
    started = time.monotonic()
    try:
        for index, case in enumerate(cases, start=1):
            scratch = scratch_root / f"case-{index:03d}"
            scratch.mkdir()
            outcome = run_case(case, scratch, args.timeout)
            outcomes.append(outcome)
            saved_log: Path | None = None
            if log_dir is not None and outcome.status in {"FAIL", "TIMEOUT"}:
                safe_name = re.sub(r"[^\w.-]+", "_", case.name)
                saved_log = log_dir / f"{safe_name}.log"
                stdout_txt = (scratch / "stdout.log").read_text(encoding="utf-8", errors="replace") if (scratch / "stdout.log").is_file() else ""
                stderr_txt = (scratch / "stderr.log").read_text(encoding="utf-8", errors="replace") if (scratch / "stderr.log").is_file() else ""
                saved_log.write_text(f"=== STDOUT ===\n{stdout_txt}\n=== STDERR ===\n{stderr_txt}", encoding="utf-8")
            if not args.compact or outcome.status != "OK":
                print(f"[{outcome.status:<7}] {case.name:<56} {outcome.seconds:6.1f}s", flush=True)
                if outcome.detail and (not args.compact or outcome.status in {"FAIL", "TIMEOUT"}):
                    for line in outcome.detail.splitlines():
                        print(f"          {line}")
                if saved_log is not None:
                    print(f"          完整日志：{saved_log}")
            if not args.keep_temp:
                shutil.rmtree(scratch, ignore_errors=True)
    finally:
        if args.keep_temp:
            print(f"临时目录保留在 {scratch_root}")
        else:
            shutil.rmtree(scratch_root, ignore_errors=True)

    elapsed = time.monotonic() - started
    failed = [outcome for outcome in outcomes if outcome.status in {"FAIL", "TIMEOUT"}]
    passed = sum(outcome.status == "OK" for outcome in outcomes)
    skipped = sum(outcome.status == "SKIP" for outcome in outcomes)
    not_applicable = sum(outcome.status == "N/A" for outcome in outcomes)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps([{
            "module": outcome.case.name, "status": outcome.status, "seconds": outcome.seconds,
            "tests": outcome.tests, "skipped_tests": outcome.skips, "detail": outcome.detail,
        } for outcome in outcomes], ensure_ascii=False, indent=2), encoding="utf-8")
    print("-" * 72)
    print(f"通过 {passed} / {len(outcomes)}，跳过 {skipped}，平台不适用 {not_applicable}，用时 {elapsed:.1f}s")
    if failed or (args.strict and skipped):
        print("失败或超时的模块：")
        for outcome in failed:
            print(f"  - {outcome.case.name}（{outcome.status}）")
        if args.strict and skipped:
            print(f"严格模式拒绝 {skipped} 个跳过的模块。")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
