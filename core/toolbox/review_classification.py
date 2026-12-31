"""Organize clearing exports in place; filenames give dates/markets, sheets give stations."""
from __future__ import annotations

import hashlib
import json
import re
import shutil
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
import xml.etree.ElementTree as ET
import zipfile
from shared.common.cancellation import checkpoint
from shared.native.domain import backend_mode
from shared.native.excel import excel_session, native_session_ready
from shared.native import workbook as native_workbook
from typing import Callable

from .file_rules import clearing_file_date
from .tasks import CancellationToken
from shared.trade.node_prices import is_node_price_file

_DEFAULT_SHEET_PATHS = native_workbook.sheet_paths
_MAX_WORKBOOK_XML_BYTES = 16 * 1024 * 1024


STATION_ALIASES = {
    "东莞": ("东莞", "谢岗"),
    "归湖": ("归湖", "华归", "潮安", "潮州"),
    "汕头": ("汕头",),
    "海门": ("海门",),
    "海风": ("海风", "海上风电", "广澳"),
    "鮀莲": ("鮀莲", "金平"),
}


def default_template_folder() -> Path:
    return Path.home() / "Desktop" / "日常工作" / "复盘" / "模板"


def _station_matches(text: str) -> set[str]:
    matches = {station for station, aliases in STATION_ALIASES.items()
               if any(alias in text for alias in aliases)}
    # The renewable company's own name also includes 汕头.
    if matches & {"海风", "鮀莲"}:
        matches.discard("汕头")
    return matches


def _fast_zip_sheetnames(path: Path) -> list[str] | None:
    """Read sheet names directly from xl/workbook.xml without parsing styles or cells."""
    try:
        with zipfile.ZipFile(path, "r") as archive:
            target = "xl/workbook.xml"
            if target not in archive.namelist():
                return None
            with archive.open(target) as member:
                raw = member.read(_MAX_WORKBOOK_XML_BYTES + 1)
            if len(raw) > _MAX_WORKBOOK_XML_BYTES:
                return None
    except (OSError, zipfile.BadZipFile, KeyError):
        return None
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return None
    names = [
        name
        for elem in root.iter()
        if (elem.tag == "sheet" or elem.tag.endswith("}sheet"))
        and (name := elem.attrib.get("name")) is not None
    ]
    return names or None


def _workbook_sheetnames(path: Path) -> list[str]:
    mode = backend_mode()
    if mode != "python":
        use_native = (
            mode == "rust"
            or native_session_ready()
            or native_workbook.sheet_paths is not _DEFAULT_SHEET_PATHS
        )
        if use_native:
            try:
                mapping = native_workbook.sheet_paths(path)
            except Exception:
                if mode == "rust":
                    raise
                mapping = None
            if isinstance(mapping, dict):
                return list(mapping.keys())
        else:
            fast_names = _fast_zip_sheetnames(path)
            if fast_names is not None:
                return fast_names
    # Page construction only needs folder helpers, not the Excel parser.
    from openpyxl import load_workbook

    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        return list(workbook.sheetnames)
    finally:
        workbook.close()


def identify_station(path: Path) -> str:
    if path.suffix.lower() != ".xlsx":
        raise ValueError("暂不支持自动识别 .xls，请先另存为 .xlsx")
    matches: set[str] = set()
    for title in _workbook_sheetnames(path):
        matches.update(_station_matches(title))
    if len(matches) != 1:
        detail = "工作表涉及多个单元：" + "、".join(sorted(matches)) if matches else "工作表名中无明确单元标识"
        raise ValueError(detail)
    return matches.pop()


def _excel_files(folder: Path, excluded: set[Path]) -> list[Path]:
    return sorted(
        (path for path in folder.iterdir()
         if path.is_file() and path.suffix.lower() in {".xlsx", ".xls"}
         and not path.name.startswith("~$") and "汇总" not in path.stem
         and path.resolve() not in excluded),
        key=lambda path: path.name,
    )


def missing_review_stations(source: Path) -> tuple[str, ...]:
    present: set[str] = set()
    # Preserve the existing single-station summary input.
    own_station = _station_matches(source.name)
    if len(own_station) == 1 and _excel_files(source, set()):
        present.update(own_station)
    for folder in source.iterdir():
        if folder.is_dir() and folder.name in STATION_ALIASES and _excel_files(folder, set()):
            present.add(folder.name)
    return tuple(station for station in STATION_ALIASES if station not in present)


def _digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _move_without_overwrite(source: Path, destination: Path) -> None:
    """Verify the copy before removing its source; never overwrite another file."""
    expected = _digest(source)
    created = False
    try:
        with source.open("rb") as reader, destination.open("xb") as writer:
            created = True
            shutil.copyfileobj(reader, writer)
        shutil.copystat(source, destination)
        if _digest(destination) != expected or _digest(source) != expected:
            raise OSError(f"移动校验失败，源文件可能已变化：{source.name}")
        source.unlink()
    except BaseException:
        if created:
            destination.unlink(missing_ok=True)
        raise


@dataclass(frozen=True)
class ReviewPlan:
    source: Path
    files: tuple[tuple[Path, str, Path], ...]
    folders: tuple[Path, ...]
    fingerprint: str


def plan_review_folder(
    source: Path,
    *,
    logger: Callable[[str], None],
    token: CancellationToken | None = None,
    template: Path | None = None,
    excluded: tuple[Path, ...] = (),
) -> ReviewPlan:
    check = checkpoint if token is None else token.raise_if_cancelled
    check()
    source = source.resolve()
    template = template or default_template_folder()
    if source == template.resolve():
        raise ValueError("模板目录只用于参考，请选择存放出清文件的文件夹。")
    if template.is_dir():
        stations = {path.name for path in template.iterdir() if path.is_dir() and not path.name.startswith(".")}
        if stations != set(STATION_ALIASES):
            raise ValueError("模板目录应包含且仅包含：东莞、归湖、汕头、海门、海风、鮀莲。")

    assignments: list[tuple[Path, str, str]] = []
    errors = []
    excluded_paths = {path.resolve() for path in excluded}
    candidates = _excel_files(source, excluded_paths)
    # An archive can contain loose exports or its own station folders.
    for folder in sorted(source.iterdir()):
        if not folder.is_dir() or folder.is_symlink():
            continue
        files = _excel_files(folder, excluded_paths)
        if len(_station_matches(folder.name)) == 1:
            candidates.extend(files)
        else:
            candidates.extend(
                path for path in files
                if is_node_price_file(path) or any(
                    f"{market}交易结果查询" in path.stem for market in ("日前", "实时")
                )
            )
            for station_folder in sorted(folder.iterdir()):
                if (station_folder.is_dir() and not station_folder.is_symlink()
                        and len(_station_matches(station_folder.name)) == 1):
                    candidates.extend(
                        path for path in _excel_files(station_folder, excluded_paths)
                        if any(f"{market}交易结果查询" in path.stem for market in ("日前", "实时"))
                    )
    with ExitStack() as stack:
        if candidates and backend_mode() == "rust":
            stack.enter_context(excel_session())
        for path in candidates:
            check()
            if is_node_price_file(path):
                logger(f"保留节点电价文件供电价汇总：{path.name}")
                continue
            markets = [market for market in ("日前", "实时") if market in path.stem]
            if not markets:
                logger(f"跳过非日前/实时文件：{path.name}")
                continue
            run_date = clearing_file_date(path)
            if len(markets) != 1 or run_date is None:
                errors.append(f"{path.name}：文件名需包含一个有效日期和日前或实时类型")
                continue
            try:
                station = identify_station(path)
            except Exception as exc:
                errors.append(f"{path.name}：{exc}")
                continue
            base_name = f"{markets[0]}交易结果查询({run_date.isoformat()}).xlsx"
            # Keep an existing valid trailing counter so repeated runs are stable.
            valid_name = re.fullmatch(
                re.escape(base_name[:-5]) + r"(?:\s*\(\d+\)|\s*\d+)?\.xlsx", path.name,
            )
            normalized_name = path.name if valid_name else base_name
            assignments.append((path, station, normalized_name))
            logger(f"识别：{path.name} → {station}（{run_date}，{markets[0]}）")
    if errors:
        for error in errors:
            logger(f"无法归类：{error}")
        raise ValueError("自动归类已停止，请处理以下文件后重试：\n" + "\n".join(errors))

    single_station = bool(assignments) and _station_matches(source.name) == {assignments[0][1]} and all(
        station == assignments[0][1] for _, station, _ in assignments
    )
    planned: list[tuple[Path, str, Path]] = []
    folders = ()
    if assignments:
        # Plan every destination first. Preserve all different same-name exports.
        reserved: set[Path] = set()
        for path, station, normalized_name in assignments:
            folder = source if single_station else source / station
            if folder.exists() and (not folder.is_dir() or folder.is_symlink()):
                raise ValueError(f"单元目录不可用：{folder}")
            destination = folder / normalized_name
            if destination == path:
                reserved.add(destination)
                planned.append((path, station, destination))
                continue
            index = 2
            while destination.exists() or destination in reserved:
                stem = re.sub(r"(?:\s*\(\d+\)|\s*\d+)$", "", Path(normalized_name).stem)
                destination = folder / f"{stem}({index}).xlsx"
                index += 1
            reserved.add(destination)
            planned.append((path, station, destination))
        check()
        if not single_station:
            folders = tuple(source / station for station in STATION_ALIASES)
            for folder in folders:
                if folder.exists() and (not folder.is_dir() or folder.is_symlink()):
                    raise ValueError(f"单元目录不可用：{folder}")
    stamps = []
    for path in candidates:
        info = path.stat()
        stamps.append((str(path), info.st_size, info.st_mtime_ns, _digest(path)))
    signature = json.dumps([str(source), stamps, [(str(p), s, str(d)) for p, s, d in planned]])
    return ReviewPlan(source, tuple(planned), folders, hashlib.sha256(signature.encode()).hexdigest())


def apply_review_plan(plan: ReviewPlan, *, logger: Callable[[str], None], token=None) -> Path:
    check = checkpoint if token is None else token.raise_if_cancelled
    source = plan.source
    for folder in plan.folders:
        folder.mkdir(exist_ok=True)
    moved: list[tuple[Path, Path]] = []
    try:
        for path, _, destination in plan.files:
            check()
            if path != destination:
                _move_without_overwrite(path, destination)
                moved.append((path, destination))
                logger(f"整理：{path.name} → {destination.parent.name}/{destination.name}")
        check()
    except BaseException:
        for original, destination in reversed(moved):
            try:
                _move_without_overwrite(destination, original)
            except OSError as exc:
                logger(f"归类回退未完成，文件保留在 {destination}：{exc}")
        raise
    if moved:
        logger(f"归类及命名整理完成：{len(moved)} 个文件")
    missing = missing_review_stations(source)
    if missing:
        logger("提示：缺少单元数据：" + "、".join(missing) + "；继续处理已有数据。")
    return source


def prepare_review_folder(
    source: Path, *, logger: Callable[[str], None], token=None, template=None, excluded=(),
) -> Path:
    plan = plan_review_folder(source, logger=logger, token=token, template=template, excluded=excluded)
    return apply_review_plan(plan, logger=logger, token=token)


@contextmanager
def review_upload_manifest(plan: ReviewPlan):
    with TemporaryDirectory(prefix="toolbox-clearing-") as directory:
        manifest = Path(directory) / "files.json"
        files = [[station, str(destination.relative_to(plan.source))]
                 for _, station, destination in plan.files]
        manifest.write_text(json.dumps(files, ensure_ascii=False), encoding="utf-8")
        yield manifest
