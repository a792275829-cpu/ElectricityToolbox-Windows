"""Shared market-report input loading and validation for UI and service callers."""
from pathlib import Path
import json

from .runtime import load_module


def market_module():
    return load_module(
        "toolbox_market_manual", Path(__file__).resolve().parents[2]
        / "modules/reports/market_report/gd_power_report/manual_market.py",
    )


def normalize_manual_json(raw, report_date):
    return market_module().normalize_manual_market(json.loads(raw), report_date)
