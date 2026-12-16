"""Map writable paths for the managed desktop; keep source-mode paths unchanged."""

from __future__ import annotations

import os
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path
from zipfile import ZipFile

WORKSPACE_ROOT = Path(__file__).resolve().parent


def sync_file(path: Path) -> None:
    with path.open("r+b") as stream:
        os.fsync(stream.fileno())


def new_run_log(directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    current = directory / f"{datetime.now():%Y%m%d_%H%M%S}_{uuid.uuid4().hex[:8]}.log"
    current.touch(mode=0o600, exist_ok=False)
    candidates = []
    for path in directory.glob("*.log"):
        if path != current and not path.is_symlink():
            try:
                candidates.append((path.stat().st_mtime, path))
            except OSError:
                continue
    cutoff = time.time() - 30 * 24 * 60 * 60
    for index, (modified, path) in enumerate(sorted(candidates, reverse=True)):
        if index >= 199 or modified < cutoff:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                continue
    return current


def save_office_atomic(document, destination: Path, *, verify=None) -> None:
    """Stage and check an Office file on the same volume before publishing it."""
    destination = Path(destination)
    descriptor, name = tempfile.mkstemp(
        prefix=f".{destination.stem}.", suffix=destination.suffix, dir=destination.parent,
    )
    os.close(descriptor)
    temporary = Path(name)
    try:
        document.save(temporary)
        sync_file(temporary)
        if verify is None:
            main_part = "word/document.xml" if destination.suffix.lower() == ".docx" else "xl/workbook.xml"
            with ZipFile(temporary) as package:
                if not package.read(main_part):
                    raise ValueError("Office 文件保存后主内容回读为空。")
        else:
            verify(temporary)
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def online_energy_output_dir(output_dir: str | Path | None = None) -> Path:
    if output_dir:
        return data_path(Path(output_dir).expanduser())
    return Path.home() / "Downloads" / "上网电量"


def online_energy_filename(run_date: str) -> str:
    return f"上网电量汇总_{run_date}.xlsx"


def prediction_filename(forecast_days: int) -> str:
    return "D+1日前电价.xlsx" if forecast_days == 1 else f"D+1至D+{forecast_days}日前电价.xlsx"


def report_filename(date_text: str) -> str:
    day = datetime.strptime(date_text, "%Y-%m-%d")
    return f"每日生产经营情况汇报（{day.month}月{day.day}日）.docx"


def market_report_stem(date_text: str, *, print_edition: bool = False) -> str:
    edition = "_打印版" if print_edition else ""
    return f"{date_text}_南方分公司电力市场日报{edition}"


def wind_forecast_output_dir(
    output_dir: str | Path | None = None, *, script_dir: Path | None = None,
) -> Path:
    if not output_dir:
        return Path.home() / "Downloads" / "风力预测截图"
    path = Path(output_dir).expanduser()
    if path.is_absolute():
        return path
    root = script_dir if script_dir is not None else Path(__file__).resolve().parent / "风力预测截图"
    return data_path(root / path)


def data_path(path: str | Path) -> Path:
    path = Path(path)
    destination = os.environ.get("TOOLBOX_DATA_ROOT")
    if not destination:
        return path
    source = Path(os.environ.get("TOOLBOX_CODE_ROOT", Path(__file__).resolve().parent)).resolve()
    try:
        relative = path.resolve().relative_to(source)
    except ValueError:
        # Explicit external workbooks and paths already in data/ stay untouched.
        return path
    return Path(destination).expanduser().resolve() / relative
