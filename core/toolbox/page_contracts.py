"""Explicit UI-to-service contracts, independent of page names and copy."""
from dataclasses import dataclass
from types import MappingProxyType
from .tool_contracts import TOOL_CONTRACTS


def requires_qingneng(tool_id, action="run", values=None):
    values = values or {}
    if tool_id in {"wps-writer", "section-analysis", "trade-analysis"}:
        return False
    if tool_id == "daily-pdf-parser":
        return action == "login" or values.get("mode", "both") != "parse"
    if tool_id == "summary-upload":
        return action == "login" or (action != "preview" and values.get("mode", "summary") != "summary")
    if tool_id == "report":
        return action == "login" or values.get("fetch_data", True)
    if tool_id == "market-report":
        return action == "login" or not values.get("reuse_preview", False)
    if tool_id == "guangdong-price" and action == "predict":
        return False  # Existing data can be modelled without retrieving a live snapshot.
    if tool_id == "power-adjust":
        return True
    return tool_id in {"online-energy", "wind-forecast", "market-table", "transaction-info", "power-benefit",
                       "spot-price", "guangdong-price", "group-upload", "private-batch-upload"}


def is_external_submission(tool_id, action, values):
    return action == "run" and (
        tool_id in {"group-upload", "private-batch-upload", "wps-writer"}
        or tool_id == "summary-upload" and values.get("mode") != "summary"
        or tool_id == "daily-pdf-parser" and values.get("mode") != "parse"
    )


@dataclass(frozen=True)
class PageBinding:
    tool_id: str
    fields: tuple[str, ...]


PAGE_BINDINGS = MappingProxyType({
    **{tool_id: PageBinding(tool_id, contract.page_fields) for tool_id, contract in TOOL_CONTRACTS.items()},
    'online-energy': PageBinding('online-energy', ('start_date', 'end_date')),
    'wind-forecast': PageBinding('wind-forecast', ('run_date',)),
    'section-analysis': PageBinding('section-analysis', ('output_root', 'topology_path', 'threshold', 'keep_processed')),
    'trade-analysis': PageBinding('trade-analysis', ('output_dir',)),
    'transaction-info': PageBinding('transaction-info', ('workbook', 'start_date', 'end_date', 'overwrite', 'create_backup')),
    'power-benefit': PageBinding('power-benefit', ('start_date', 'end_date', 'overwrite', 'create_backup')),
    'spot-price': PageBinding('spot-price', ('start_date', 'end_date', 'overwrite', 'create_backup')),
    'daily-pdf-parser': PageBinding('daily-pdf-parser', ('pdf_path', 'output_path', 'mode')),
    'market-report': PageBinding('market-report', ('report_date', 'day_report', 'previous_report', 'd2_report', 'manual_market', 'reuse_preview')),
    'report': PageBinding('report', ('report_date', 'online_workbook', 'day_ahead_workbook', 'daily_workbook', 'template_report', 'fetch_data', 'generate_word')),
    'group-upload': PageBinding('group-upload', ('force',)),
    'private-batch-upload': PageBinding('private-batch-upload', ('unit', 'summary_type', 'power_source')),
    'summary-upload': PageBinding('summary-upload', ('input_dir', 'mode')),
})
