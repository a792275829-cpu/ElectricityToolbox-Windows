from __future__ import annotations
from datetime import date, datetime, timedelta
from pathlib import Path

# 单一实现放在根目录，供 toolbox 包与独立的报告 GUI 共用；此处保留名字，
# 让已有的 `from .file_rules import clearing_file_date` 调用方继续可用。
from shared.common.dates import clearing_file_date, daily_pdf_filename_stamp


def default_output_for_pdf(pdf_path: str | Path) -> Path:
    source = Path(pdf_path).expanduser()
    suffix = daily_pdf_filename_stamp(source) or source.stem
    return source.parent / f"现货运行日报报价容量区间{suffix}.xlsx"


def read_pdf_date(pdf_path, parser_dir: Path) -> str:
    path = Path(pdf_path).expanduser()
    if path.suffix.lower() != ".pdf" or not path.is_file():
        return ""
    from .runtime import load_module

    parser = load_module("gd_pdf_tool.parser", parser_dir / "gd_pdf_tool/parser.py")
    stamp = parser.extract_report_date(path)
    try:
        return datetime.strptime(stamp, "%Y%m%d").date().isoformat()
    except ValueError:
        return ""


def read_market_report_date(value) -> str:
    from .market_report_dates import report_date_from_day_report

    path = str(value or "").strip()
    if not path:
        raise ValueError("请先选择 D 日收益表，报告日期将自动识别。")
    return report_date_from_day_report(Path(path).expanduser()).isoformat()


def scan_clearing_files(downloads_dir: Path | None = None) -> dict[date, Path]:
    """一次扫描 Downloads：每个文件名日期只解析一次、只 stat 一次，按日期分桶
    并只保留各桶 mtime 最大的出清文件。

    返回值是调用时刻的目录快照，仅用于同一次点击内多处查询复用；下次点击会
    重新扫描，保证期间新建的文件能被发现。
    """
    downloads = downloads_dir or (Path.home() / "Downloads")
    latest: dict[date, tuple[Path, float]] = {}
    for path in downloads.glob("*.xlsx"):
        if path.name.startswith("~$") or "出清情况" not in path.name:
            continue
        parsed = clearing_file_date(path)
        if parsed is None:
            continue
        mtime = path.stat().st_mtime
        current = latest.get(parsed)
        if current is None or mtime > current[1]:
            latest[parsed] = (path, mtime)
    return {day: item[0] for day, item in latest.items()}


def find_clearing_files_for_dates(
    today: date,
    downloads_dir: Path | None = None,
    ) -> list[Path]:
    scan = scan_clearing_files(downloads_dir)
    matches: list[Path] = []
    for wanted in (today, today - timedelta(days=2)):
        path = scan.get(wanted)
        if path is not None:
            matches.append(path)
    return matches


def find_workbook_for_day(
    target_day: date,
    downloads_dir: Path | None = None,
    *,
    scan: dict[date, Path] | None = None,
) -> Path | None:
    # 按解析出的完整日期精确比较，避免「11.1」误选「11.10」或漏掉补零的「11.01」。
    if scan is None:
        scan = scan_clearing_files(downloads_dir)
    return scan.get(target_day)


def find_latest_energy_file_for_date(
    today: date,
    upload_dir: Path,
    ) -> Path | None:
    target_day = today - timedelta(days=2)
    candidates = [
        path
        for path in upload_dir.glob("*.xls*")
        if not path.name.startswith("~$")
        and "能销" in path.name
        and clearing_file_date(path) == target_day
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda path: path.stat().st_mtime)
