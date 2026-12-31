"""Manual login routing uses the same state directories as the business tools."""
from __future__ import annotations

import argparse
from pathlib import Path
import sys

STATE_DIRS = {
    "online-energy": "modules/collectors/online_energy",
    "wind-forecast": "modules/collectors/wind_forecast",
    "market-table": "modules/collectors/market_table",
    "transaction-info": "modules/collectors/transaction_info",
    "power-benefit": "modules/collectors/power_benefit",
    "spot-price": "modules/collectors/spot_price",
    "daily-pdf-parser": "modules/reports/daily_pdf_parser",
    "report": "modules/reports/daily_report/scripts",
    "market-report": "modules/reports/market_report/.state",
    "guangdong-price": "modules/analysis/guangdong_price",
    "power-adjust": "modules/analysis/power_adjust",
}


def login_tool(workspace: Path, tool_id: str):
    from types import SimpleNamespace
    from shared.auth.loader import load_login_module, standalone_login
    from shared.auth.credentials import read_login_config
    state = workspace / STATE_DIRS[tool_id]
    config = read_login_config(state / "config.json", workspace / "modules/collectors/online_energy/config.json", workspace=workspace)
    auth = load_login_module(workspace, module_name="manual_login_" + tool_id.replace("-", "_"), state_dir=state)
    standalone_login(auth, SimpleNamespace(username=str(config.get("username") or ""), password=str(config.get("password") or "")),
                     app_url=auth.LOGIN_URL, log=print, label=tool_id)


if __name__ == "__main__":
    repo_root = str(Path(__file__).resolve().parents[2])
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--tool", choices=STATE_DIRS, required=True)
    args = parser.parse_args()
    login_tool(args.workspace, args.tool)
