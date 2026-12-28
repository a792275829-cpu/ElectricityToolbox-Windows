"""Freeze portable form metadata for include_str! without reading any user files."""
import json
import sys
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parents[1]), str(HERE.parents[1] / "电力工具箱")]
from toolbox import service_catalog


def render():
    today = date(2000, 1, 1)
    home = Path("@home")
    with patch.object(service_catalog, "date") as clock, patch.object(Path, "home", return_value=home), \
            patch.object(service_catalog, "annual_workbook", side_effect=lambda key, **_: "@annual:" + key):
        clock.today.return_value = today
        forms = service_catalog.desktop_catalog(SimpleNamespace(section_analysis_topology="@topology"))
    dates = {(today + timedelta(days=days)).isoformat(): marker
             for days, marker in [(-1, "@yesterday"), (0, "@today"), (1, "@tomorrow")]}
    for tool in forms:
        for field in tool["fields"]:
            default = field["default"]
            if field["kind"] == "date" and default:
                field["default"] = dates[default]
            elif tool["id"] == "summary-upload" and field["key"] == "input_dir":
                field["default"] = "@review"
            elif isinstance(default, str) and default.startswith("@home"):
                field["default"] = Path(default).as_posix()
    return json.dumps(forms, ensure_ascii=False, indent=2) + "\n"


if __name__ == "__main__":
    (HERE / "src/service_catalog.json").write_text(render(), encoding="utf-8", newline="\n")
