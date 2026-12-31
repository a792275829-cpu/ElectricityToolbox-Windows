"""Resolve annual workbook defaults consistently for CLI, Tk and desktop tools."""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path

from shared.common.file_dialogs import FileDialogState


def validate_spot_price_workbook_station(station: str, path: Path) -> None:
    aliases = {"归湖": ("归湖", "华归"), "鮀莲": ("鮀莲",), "海风": ("海风", "海上风电")}
    conflicting = [name for name, markers in aliases.items()
                   if name != station and any(marker in path.stem for marker in markers)]
    if conflicting:
        raise ValueError(f"「{station}」工作簿文件名包含其他场站标识（{'、'.join(conflicting)}）：{path.name}")

def default_workbook_directory() -> Path:
    return Path.home() / "Desktop" / "日常工作"


def annual_workbook(
    key: str,
    *,
    today: date | None = None,
    directory: Path | None = None,
    settings: FileDialogState | None = None,
) -> Path:
    if settings is not None:
        previous = settings.last_file(key)
        if previous:
            return Path(previous)
    if directory is None:
        directory = default_workbook_directory()
    year = (today or date.today()).year
    if key == "market_workbook":
        name, variant = "现货统调市场出清、结算数据{year}", None
    elif key == "transaction_info_workbook":
        name, variant = "交易系统信息收集{year}", r"{stem}\d{{4}}"
    else:
        station = {"spot_price_guihu": "归湖", "spot_price_tuolian": "鮀莲", "spot_price_haifeng": "海风"}[key]
        name = "{year}年现货价格分析-" + station
        variant = r"{year}年现货价格分析[（(]{year}\.\d{{1,2}}\.\d{{1,2}}更新[）)]-" + station

    for candidate_year in (year, year - 1):
        stem = name.format(year=candidate_year)
        exact = directory / (stem + ".xlsx")
        if exact.is_file():
            return exact
        if variant and directory.is_dir():
            pattern = re.compile(variant.format(year=candidate_year, stem=re.escape(stem)))
            candidates = [
                path for path in directory.glob("*.xlsx")
                if pattern.fullmatch(path.stem) and path.is_file()
            ]
            if candidates:
                return max(candidates, key=lambda path: tuple(map(int, re.findall(r"\d+", path.stem))))
    return directory / (name.format(year=year) + ".xlsx")
