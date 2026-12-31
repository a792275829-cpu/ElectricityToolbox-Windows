"""GUI-independent validation and execution of the toolbox's existing tools."""
from __future__ import annotations

import json
import math
import os
import subprocess
from pathlib import Path
from shared.common.cancellation import CANCEL_EXIT_CODE, checkpoint, uses_checkpoints
from shared.auth.cli_login import script_command

from shared.common.dates import normalize_date_input, parse_date_input
from shared.common.task_output import STRUCTURED_TOOLS, capture_task_output
from . import commands
from .file_rules import default_output_for_pdf
from .market_manual_data import normalize_manual_json
from .runtime import load_module, node_executable, python_executable
from .service_catalog import desktop_catalog
from .tool_contracts import TOOL_CONTRACTS


def validate(paths, tool_id, action, values):
    tool = next((t for t in desktop_catalog(paths) if t["id"] == tool_id), None)
    if tool is None or action not in [a["id"] for a in tool["actions"]]:
        raise ValueError("未知工具或操作")
    if not isinstance(values, dict):
        raise ValueError("参数必须是对象")
    if tool_id == "market-table" and "run_date" in values:
        if "start_date" in values or "end_date" in values:
            raise ValueError("单日参数不能与日期范围同时使用")
        values = values.copy()
        values["start_date"] = values["end_date"] = values.pop("run_date")
    fields = {f["key"]: f for f in tool["fields"]}
    if tool_id == "private-batch-upload":
        # Old saved forms may still contain the optional readback switch.
        values = {key: value for key, value in values.items() if key != "verify"}
        fields["batch_review"] = {"default": "", "kind": "text", "label": "上传确认标识"}
        token = values.get("batch_review", "")
        if not isinstance(token, str) or (token and (len(token) != 64 or any(c not in "0123456789abcdef" for c in token))):
            raise ValueError("上传确认标识无效，请重新确认")
    if tool_id == "summary-upload":
        fields.update({key: {"default": "", "kind": "text", "label": label} for key, label in (
            ("review_fingerprint", "复盘文件核对记录"), ("output_file", "汇总输出路径"),
            ("output_review", "汇总目标核对记录"),
        )})
    if tool_id == "power-adjust" and "fetch_dates" in values:
        fields["fetch_dates"] = {"default": [], "kind": "files", "label": "补抓日期"}
    if set(values) - fields.keys():
        raise ValueError("包含未知参数")
    p = {k: values.get(k, f["default"]) for k, f in fields.items()}
    for key, f in fields.items():
        value = p[key]
        if f["kind"] == "boolean":
            if type(value) is not bool:
                raise ValueError(f"{f['label']}必须为布尔值")
        elif f["kind"] == "files":
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                raise ValueError(f"{f['label']}必须为文件列表")
        elif not isinstance(value, (str, int, float)) or isinstance(value, bool):
            raise ValueError(f"{f['label']}格式错误")
        if f["kind"] == "select" and value not in [v[0] for v in f["choices"]]:
            raise ValueError(f"{f['label']}选项无效")
        if f["kind"] == "date" and value:
            p[key] = normalize_date_input(str(value))
    if p.get("start_date") and p.get("end_date") and p["start_date"] > p["end_date"]:
        raise ValueError("结束日期不能早于开始日期")
    # Building the execution plan validates all inputs before a task is accepted.
    plan(paths, tool_id, action, p)
    return p


def required_path(p, key, *, directory=False, exists=True):
    value = str(p.get(key, "")).strip()
    if not value:
        raise ValueError(f"请选择或填写：{key}")
    path = Path(value).expanduser().resolve()
    if exists and not (path.is_dir() if directory else path.is_file()):
        raise ValueError(f"文件或目录不存在：{path}")
    return path


def selected_files(p):
    if not p.get("files"):
        raise ValueError("请至少选择一个文件")
    return [required_path({"file": v}, "file") for v in p["files"]]


def number(value, label, minimum=0):
    try:
        result = float(value)
    except (ValueError, TypeError):
        raise ValueError(f"{label}必须是数字") from None
    if not math.isfinite(result) or result < minimum:
        raise ValueError(f"{label}必须是不小于 {minimum} 的有限数值")
    return result


def plan(paths, tool_id, action, p):
    """Return existing CLI invocations, or validate an existing Python workflow."""
    py = python_executable()
    if action == "login" and tool_id != "wps-writer":
        if tool_id in {"summary-upload", "private-batch-upload"}:
            # 两个上传工具共用 Node 上传器，登录命令不是 Python 脚本的 --login。
            return [(commands.login(paths, tool_id), paths.private_uploader_dir)]
        # 与 mac 版一致：除六个自带 --login 的脚本外，其余工具统一走
        # toolbox_login_tools 的独立登录态，服务表单因而都能提供「登录」。
        if tool_id not in {"online-energy", "wind-forecast", "market-table", "group-upload", "spot-price", "transaction-info"}:
            return [(commands.login(paths, tool_id), paths.workspace)]
        script = {"online-energy": paths.online_energy, "wind-forecast": paths.wind_forecast,
                  "market-table": paths.market_table_update, "group-upload": paths.group_upload,
                  "spot-price": paths.spot_price_update, "transaction-info": paths.transaction_info_update}[tool_id]
        return [([py, str(script), "--login", *(["--headed"] if tool_id in {"market-table", "spot-price", "transaction-info"} else [])], script.parent)]
    day = lambda k: parse_date_input(str(p.get(k, "")))
    optional_start = day("start_date") if p.get("start_date") else None
    if tool_id == "online-energy":
        return [(commands.dated_range_script(paths.online_energy,
                day("start_date").isoformat(), day("end_date").isoformat()),
                paths.online_energy_dir)]
    if tool_id == "power-adjust":
        start, end = day("start_date"), day("end_date")
        if "fetch_dates" in p:
            dates = sorted({parse_date_input(value).isoformat() for value in p["fetch_dates"]})
            if not dates:
                raise ValueError("补抓日期必须是非空日期列表")
            if dates[0] < start.isoformat() or dates[-1] > end.isoformat():
                raise ValueError("补抓日期必须在开始和结束日期之间")
            p["fetch_dates"] = dates
        selected = [label for key, label in (("guihu", "归湖"), ("tuolian", "鮀莲"), ("haifeng", "海风"))
                    if p.get(f"{key}_selected")]
        if not selected:
            raise ValueError("请至少选择一个抓取场站")
        return []
    if tool_id == "wind-forecast":
        return [(commands.dated_script(paths.wind_forecast, normalize_date_input(str(p["run_date"]))),
                paths.wind_forecast_dir)]
    if tool_id == "section-analysis":
        files = selected_files(p)
        topology = required_path(p, "topology_path")
        output = required_path(p, "output_root", exists=False)
        threshold = number(p["threshold"], "价差阈值")
        from shared.trade.batch import plan_batch_outputs
        plan_batch_outputs(files, output, suffix="_500kV分析.html")
        return [(commands.section_analysis(paths, files, output, topology, threshold,
                                           keep_processed=p.get("keep_processed", False)), paths.section_analysis_dir)]
    if tool_id == "trade-analysis":
        sources = selected_files(p)
        output = required_path(p, "output_dir", exists=False)
        from shared.trade.batch import plan_batch_outputs
        plan_batch_outputs(sources, output)
    elif tool_id == "market-table":
        return [(commands.market_table(paths, day("start_date"), required_path(p, "workbook"),
                end_date=day("end_date"), overwrite=p["overwrite"], create_backup=p["create_backup"],
                dry_run=action == "preview"),
                paths.market_table_update_dir)]
    elif tool_id == "transaction-info":
        return [(commands.transaction_info(paths, required_path(p, "workbook"), day("end_date"),
                start_date=optional_start, create_backup=p["create_backup"],
                overwrite=p["overwrite"]), paths.transaction_info_update_dir)]
    elif tool_id == "power-benefit":
        stations = {"guihu": "归湖", "tuolian": "鮀莲", "haifeng": "海风"}
        selected = {label: required_path(p, key + "_workbook")
                    for key, label in stations.items() if p[key + "_selected"]}
        if not selected:
            raise ValueError("请至少选择一个工作簿")
        for label, path in selected.items():
            matches = {station for station in stations.values() if station in path.stem}
            if path.suffix.lower() != ".xlsx" or matches != {label}:
                raise ValueError(f"「{label}」请选择文件名仅标明该场站的 .xlsx 工作簿：{path.name}")
        if "海风" in selected and optional_start is None:
            raise ValueError("海风覆盖更新必须填写开始日期")
        return [(commands.power_benefit(paths, list(selected.values()), day("end_date"), start_date=optional_start,
                create_backup=p["create_backup"], overwrite=p["overwrite"], dry_run=action == "preview"),
                paths.power_benefit_update_dir)]
    elif tool_id == "spot-price":
        from shared.excel.workbook_defaults import validate_spot_price_workbook_station
        selected = [(k, v) for k, v in [("guihu", "归湖"), ("tuolian", "鮀莲"), ("haifeng", "海风")] if p[k + "_selected"]]
        workbooks = {label: required_path(p, key + "_workbook") for key, label in selected}
        if len(set(workbooks.values())) != len(workbooks):
            raise ValueError("已选场站不能选择同一个工作簿")
        for label, path in workbooks.items():
            validate_spot_price_workbook_station(label, path)
        return [(commands.spot_price(paths, day("start_date"), day("end_date"), workbooks,
                overwrite=p["overwrite"], create_backup=p["create_backup"], selected=tuple(workbooks)), paths.spot_price_update_dir)]
    elif tool_id == "daily-pdf-parser":
        source = required_path(p, "pdf_path")
        if source.suffix.lower() != ".pdf":
            raise ValueError("请选择有效的 PDF 文件")
        output = required_path(p, "output_path", exists=False) if p["output_path"] else default_output_for_pdf(source)
        if source == output:
            raise ValueError("输出不能覆盖输入")
        output = output.with_suffix(".xlsx")
        if p["mode"] == "upload" and not output.is_file():
            raise ValueError("仅上传需要已生成的报价容量 Excel")
        p["output_path"] = str(output)
        return [(commands.daily_pdf(paths, source, output, p["mode"]), paths.daily_pdf_parser_dir)]
    elif tool_id == "market-report":
        sources = [required_path(p, key) for key in ("day_report", "previous_report", "d2_report")]
        # GPUI 提交已识别的日期；没有日期的调用按 D 日收益表识别。
        if str(p.get("report_date", "")).strip():
            report_day = day("report_date")
        else:
            from .market_report_dates import report_date_from_day_report
            report_day = report_date_from_day_report(sources[0])
        p["report_date"] = report_day.isoformat()
        command = [py, str(paths.market_report_runner), report_day.isoformat(),
                   "--day-report", str(sources[0]), "--previous-report", str(sources[1]), "--d2-report", str(sources[2])]
        if str(p.get("manual_market", "")).strip():
            data = normalize_manual_json(p["manual_market"], report_day)
            command.extend(("--manual-market", json.dumps(data, ensure_ascii=False)))
        if p.get("reuse_preview"):
            command.append("--reuse-preview")
        return [(command, paths.market_report_dir)]
    elif tool_id == "report":
        command_list = []
        report_day = day("report_date").isoformat()
        if p["fetch_data"]:
            command_list.append(([py, str(paths.report_scripts_dir / "fetch_daily_data.py"), report_day], paths.report_scripts_dir))
        if p["generate_word"]:
            sources = [required_path(p, k) for k in ("online_workbook", "day_ahead_workbook", "daily_workbook")]
            template = required_path(p, "template_report") if p["template_report"] else None
            command_list.append((commands.word_report(paths, report_day, *sources, template), paths.report_scripts_dir))
        if not command_list:
            raise ValueError("请至少选择一个任务")
        return command_list
    elif tool_id == "guangdong-price":
        normalize_date_input(str(p["run_date"]))
        master = required_path(p, "master_workbook", exists=False) if p["master_workbook"] else paths.guangdong_price_master_workbook
        p["master_workbook"] = str(master)
        if master.suffix.lower() != ".xlsx":
            raise ValueError("数据总表必须是 .xlsx 文件")
        if action == "predict":
            # 首次安装不再内置总表：缺失时由预测流程按账号配置自动生成/补齐。
            TOOL_CONTRACTS[tool_id].normalize(action, p)
            output = required_path(p, "prediction_output_dir", exists=False) if p["prediction_output_dir"] else paths.guangdong_prediction_output_dir
            return [(commands.prediction(paths, master, output, p["forecast_days"], p["training_months"], p["run_date"],
                                         historical_only=p.get("historical_only", False)), paths.guangdong_price_dir)]
    elif tool_id == "summary-upload":
        source = required_path(p, "input_dir", directory=True)
        output = Path(p.get("output_file") or source / f"{source.name}_汇总.xlsx").expanduser().resolve()
        if output.suffix.lower() != ".xlsx":
            raise ValueError("汇总输出必须是 .xlsx 文件")
        if p["mode"] == "both" and source in output.parents and output.parent != source:
            raise ValueError("汇总文件请保存在复盘目录根目录或目录之外")
        p["output_file"] = str(output)
        if action != "preview" and p["mode"] != "summary":
            if not p.get("review_fingerprint"):
                raise ValueError("请先预览上传文件并核对目标。")
            node_executable()
    elif tool_id == "private-batch-upload":
        files = [Path(v.strip()).expanduser().absolute() for v in p["files"]]
        return [(commands.private_batch(paths, p["unit"], files,
                summary_type=p.get("summary_type", "none"), batch_review=p.get("batch_review", ""),
                power_source=p.get("power_source", "不适用")),
                paths.private_uploader_dir)]
    elif tool_id == "group-upload":
        selected_files(p)
    elif tool_id == "wps-writer":
        if p.get("config"):
            config = json.loads(str(p["config"]))
            if not isinstance(config, dict):
                raise ValueError("WPS 配置必须是对象")
        if action in {"run", "preview"}:
            indexes = [int(v.strip()) - 1 for v in str(p["selected_indexes"]).split(",")]
            if not indexes or min(indexes) < 0 or len(indexes) != len(set(indexes)):
                raise ValueError("配置序号必须是不重复的正整数")
            if not isinstance(json.loads(p.get("operation") or "{}"), dict):
                raise ValueError("WPS 操作参数必须是对象")
    return []


def prepare_batch_review(paths, values):
    """Run the same local-only inspection as the uploader. Never launch a browser here."""
    values["batch_review"] = ""
    (command, cwd), = plan(paths, "private-batch-upload", "run", values)
    try:
        result = subprocess.run([*command, "--review-only"], cwd=cwd, capture_output=True,
                                encoding="utf-8", timeout=60, check=True)
        review = json.loads(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        raise ValueError("无法核对上传文件，请检查文件类型、大小、Node 环境和本地上传进度。") from None
    values["batch_review"] = review["token"]
    lines = [f"向「{values['unit']}」提交 {review['count']} 个有效文件中的待上传项？"]
    known = len(review["previous"]) - len(review.get("expired", []))
    if known:
        lines.append(f"已有 {known} 个文件的记录。先回读，跳过已成功或结果不明的提交。")
    for key, label in (("expired", "历史指纹已过期，请先在网站确认这些文件未成功导入，再继续提交"),
                       ("changed", "内容已变更，确认后允许上传新版"), ("invalid", "无效或重复，将跳过")):
        indexes = review.get(key, [])
        if indexes:
            shown = "、".join(map(str, indexes[:20]))
            lines.append(f"{label}（文件序号 {shown}" + (f" 等共 {len(indexes)} 个" if len(indexes) > 20 else "") + "）")
    return "\n".join(lines)


def execute(paths, tool_id, action, p):
    """Run in an owned worker process; its children share its process group."""
    command_list = plan(paths, tool_id, action, p)
    def run_commands(env=None):
        for command, cwd in command_list:
            checkpoint()
            if uses_checkpoints(tool_id, action):
                command = script_command(command)
            run_command(command, cwd, env=env)

    if (action in {"run", "preview"} and tool_id in STRUCTURED_TOOLS) or (
        tool_id == "guangdong-price" and action == "predict"
    ):
        with capture_task_output(os.environ) as (env, read_result):
            run_commands(env)
            result = read_result()
        message = "任务已完成，请核对日志及输出文件"
        if tool_id == "wind-forecast" and not result.outputs and result.warnings:
            message = f"无数据：{result.warnings[0]}"
        return dict(message=message, **result.as_result())
    if tool_id == "private-batch-upload" and action == "run":
        try:
            run_commands()
        except subprocess.CalledProcessError as exc:
            # CalledProcessError includes the full command line and every local filename.
            if exc.returncode == 2:
                raise ValueError("部分文件无效或导入失败，请按日志中的序号修正后重新选择。") from None
            if exc.returncode == 3:
                raise ValueError("上传确认已失效，请重新选择并确认。") from None
            if exc.returncode == 4:
                raise ConnectionError("上传或回读连接异常，请检查登录及网络后重新核验。") from None
            if exc.returncode == 5:
                from .tasks.errors import ErrorCategory, RemoteTaskError
                message = "部分提交待核验，请检查平台状态，勿重复上传。"
                raise RemoteTaskError(message, details=dict(code=ErrorCategory.VERIFICATION_PENDING.value,
                                                            stage="verification", message=message)) from None
            raise RuntimeError("批量上传已暂停，请核对日志。重新选择原文件后将先核验。") from None
        return dict(message="批量上传已核验完成", outputs=[])
    run_commands()
    if command_list:
        if action == "login":
            return dict(message="登录已完成", outputs=[])
        outputs = []
        if tool_id == "daily-pdf-parser":
            if not Path(p["output_path"]).is_file():
                raise RuntimeError("进程已结束，但未找到输出 Excel")
            outputs = [p["output_path"]]
        if tool_id == "section-analysis":
            outputs = [str(Path(p["output_root"]) / f"{Path(v).stem}_500kV分析.html") for v in p["files"]]
            if p.get("keep_processed"):
                outputs.extend(str(Path(p["output_root"]) / f"{Path(v).stem}_500kV去重.xlsx") for v in p["files"])
            if not all(Path(v).is_file() for v in outputs):
                raise RuntimeError("分析进程已结束，但部分分析网页未生成，请核对日志")
        if tool_id == "transaction-info" and action == "run":
            outputs.append(str(Path(p["workbook"]).expanduser()))
        return dict(message="任务已完成，请核对日志及输出文件", outputs=outputs)
    log = lambda text: print(str(text), flush=True)
    if tool_id == "trade-analysis":
        module = load_module("toolbox_trade_analysis", paths.trade_analysis)
        from shared.trade.batch import run_toolbox_batch
        output_dir = Path(p["output_dir"]).expanduser()
        return run_toolbox_batch(selected_files(p), output_dir, module.generate_report, log).as_result()
    if tool_id == "group-upload":
        from .upload_service import run_group_upload_with_staging
        module = load_module("toolbox_group_upload", paths.group_upload)
        module.LOG_SINK = log
        run_group_upload_with_staging(module, selected_files(p), force=p["force"], on_log=log)
    elif tool_id == "guangdong-price":
        module = load_module("toolbox_guangdong_data_update", paths.guangdong_data_update)
        result = module.update_master_workbook(run_date=p["run_date"], master_workbook=Path(p["master_workbook"]))
        return dict(outputs=[str(v) for v in result.values()], values={k: str(v) for k, v in result.items()})
    elif tool_id == "summary-upload":
        from .review_classification import (apply_review_plan, missing_review_stations, plan_review_folder,
                                             review_upload_manifest)
        from shared.excel.workbook_commit import workbook_fingerprint
        from hashlib import sha256
        source = required_path(p, "input_dir", directory=True)
        output = Path(p["output_file"]).expanduser()
        review = plan_review_folder(source, logger=log, excluded=(output,))
        current_output = "existing" if output.exists() else "new"
        output_stamp = workbook_fingerprint(output) if p["mode"] != "upload" and output.is_file() else None
        fingerprint = sha256(json.dumps(
            [review.fingerprint, p["mode"], str(output), current_output, output_stamp],
        ).encode()).hexdigest()
        if action == "preview":
            groups = {}
            for file, station, destination in review.files:
                group = groups.setdefault(station, dict(unit=station, files=[]))
                original = file.relative_to(review.source)
                target = destination.relative_to(review.source)
                group["files"].append(str(original) if original == target else f"{original} → {target}")
            return dict(
                files=[[station, file.name] for file, station, _ in review.files],
                upload_preview=dict(source=p["input_dir"], mode=p["mode"], groups=list(groups.values())),
                review_fingerprint=fingerprint,
                output_file=str(output),
                output_review=current_output,
            )
        if p["mode"] != "upload" and p.get("output_review") and p["output_review"] != current_output:
            raise ValueError("汇总目标已变化，请重新核对。")
        if p.get("review_fingerprint") and p["review_fingerprint"] != fingerprint:
            raise ValueError("复盘文件或汇总目标已变化，请重新预览并确认。")
        if p["mode"] != "summary" and not review.files:
            raise ValueError("没有可上传文件，已停止。")
        prepared = apply_review_plan(review, logger=log)
        missing = missing_review_stations(prepared)
        outputs = []
        if p["mode"] != "upload":
            checkpoint()
            module = load_module("toolbox_summary", paths.summary)
            result = module.run_summary(input_dir=prepared, output_path=output, logger=log)
            outputs.append(str(result))
        if p["mode"] != "summary":
            checkpoint()
            with review_upload_manifest(review) as manifest:
                run_command([node_executable(), str(paths.private_uploader), "--execute",
                             "--source", str(prepared), "--review-manifest", str(manifest)],
                            paths.private_uploader_dir)
        return dict(outputs=outputs, missing=list(missing))
    elif tool_id == "wps-writer":
        return execute_wps(action, p, log, paths=paths)
    elif tool_id == "power-adjust" and action == "fetch":
        module = load_module("toolbox_power_adjust_fetch", paths.power_adjust_fetch)
        selected = [label for key, label in (("guihu", "归湖"), ("tuolian", "鮀莲"), ("haifeng", "海风"))
                    if p.get(f"{key}_selected")]
        return module.run_fetch(
            paths.workspace,
            str(p["start_date"]),
            str(p["end_date"]),
            stations=selected,
            fetch_dates=p.get("fetch_dates"),
            log=log,
        )
    return dict(message="任务已完成")


def run_command(command, cwd, *, env=None):
    try:
        subprocess.run(command, cwd=cwd, env=env, check=True)
    except subprocess.CalledProcessError as exc:
        if exc.returncode == CANCEL_EXIT_CODE:
            checkpoint()
        raise


def execute_wps(action, p, log, *, paths=None):
    from modules.upload.wps_writer import wps_operations as module
    from shared.wps.config import normalize_runtime_config
    from . import wps_recovery

    operation = json.loads(p.get("operation") or "{}")
    if action == "inspect":
        method = operation.get("method")
        if method not in {"read_online_document_info", "read_online_ranges"}:
            raise ValueError("不支持的在线文档读取操作")
        arguments = operation.get("arguments", {})
        allowed = {"browser_mode", "cdp_url"} | ({"requests"} if method == "read_online_ranges" else {"url"})
        if not isinstance(arguments, dict) or set(arguments) - allowed:
            raise ValueError("在线文档读取参数无效")
        return getattr(module, method)(**arguments, log=log)
    config = normalize_runtime_config(json.loads(p["config"]) if p.get("config") else module.load_config())
    mode, cdp = config["browser_mode"], config["cdp_url"]
    if action == "status":
        status = module.check_wps_login_status(mode, cdp, log)
        return dict(message=status.message, state=status.state)
    if action == "login":
        if mode == "cdp":
            status = module.check_wps_login_status(mode, cdp, log)
            return dict(message=status.message, state=status.state, started=False)
        status = module.login_wps(
            log=log,
            initial_url=operation.get("initial_url") or "https://www.kdocs.cn/latest",
            timeout_seconds=float(operation.get("timeout_seconds") or 300),
        )
        return dict(message=status.message, state=status.state, started=True)
    mappings = []
    indexes = [int(v.strip()) - 1 for v in p["selected_indexes"].split(",")]
    targets = wps_recovery.targets_for(config, indexes)
    for index in indexes:
        row = config["configs"][index]
        for region in row["regions"]:
            mappings.append(module.MappingRow(**region, kdocs_url=row["kdocs_url"], local_file=row["local_file"],
                            source_type=row["source_type"], source_url=row["source_url"]))
    if action == "preview":
        prepared = module.prepare_mappings(mappings, browser_mode=mode, cdp_url=cdp, log=log)
        if not prepared:
            raise ValueError("所选配置没有写入区域")
        return dict(message=f"共 {len(prepared)} 个写入区域，涉及 {len({v.kdocs_url for v in prepared})} 份目标表格。", regions=[dict(index=v.index, sheet=v.target_sheet, range=v.target_range, values=v.values) for v in prepared])
    overwrite = operation.get("overwrite", config["overwrite"])
    if type(overwrite) is not bool:
        raise ValueError("WPS 写入方式无效。")
    with wps_recovery.write_lock(paths):
        batch = wps_recovery.plan_write(paths, targets, operation)
        prepared = module.prepare_mappings(mappings, browser_mode=mode, cdp_url=cdp, log=log)
        if not prepared or {item.kdocs_url for item in prepared} != targets.keys():
            raise ValueError("每份目标表格都必须有可写入的区域。")
        if "revision" not in batch:
            wps_recovery.save_pending(paths, batch)
        warnings = module.run_prepared_writes(
            prepared, log, browser_mode=mode, cdp_url=cdp, overwrite=overwrite,
            on_target_state=lambda url, state: wps_recovery.checkpoint(paths, batch, targets[url], state),
        )
        if paths is not None and all(target["state"] == "verified" for target in batch["targets"]):
            wps_recovery.finish_pending(paths, batch["revision"])
    return dict(message=f"{len(prepared)} 个区域已保存，回读核对一致", warnings=warnings)
