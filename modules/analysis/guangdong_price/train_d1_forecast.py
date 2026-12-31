import argparse
from copy import deepcopy
import json
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from sklearn.metrics import mean_absolute_error

from gd_price_forecast.data import TARGET, load_model_data, split_labeled_prediction_dates
from gd_price_forecast.evaluation import make_date_splits
from gd_price_forecast.features import build_features, incremental_base, incremental_day
from gd_price_forecast.modeling import fit_model, predict_model, run_experiments
from gd_price_forecast.reporting import write_price_workbook
from gd_price_forecast.paths import DEFAULT_MASTER_WORKBOOK as DEFAULT_INPUT, DEFAULT_OUTPUT_DIR, resolve_paths
from gd_price_forecast.experiments import MODEL_CONFIG, training_indices
from gd_price_forecast.future_inputs import (
    ForecastNotPublished,
    attach_forecast_snapshot, fetch_forecast_snapshot, validate_forecast_snapshot,
)

from shared.common.cancellation import TaskCancelled, checkpoint
from shared.native.domain import with_native_session
from shared.common.storage import prediction_filename
from shared.common.task_output import record_task_output

SCRIPT_DIR = Path(__file__).resolve().parent
MAX_FORECAST_DAYS = 15


def ensure_master_workbook(paths, input_path=None, *, run_date=None, config_path=None, update=False):
    """Return the modelling input, optionally refreshing the operational master.

    A missing default master is filled from the API before training. Explicit
    inputs must exist and stay read-only unless update is requested. Refreshes
    use that same selected file and the requested prediction date.
    """
    target = Path(input_path) if input_path is not None else Path(paths["masterWorkbook"])
    exists = target.is_file()
    if exists and not update:
        return target
    if input_path is not None and not exists and not update:
        raise FileNotFoundError(f"指定的预测输入工作簿不存在：{target}")
    import sys
    if str(SCRIPT_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPT_DIR))
    import update_gdfire_data
    target.parent.mkdir(parents=True, exist_ok=True)
    print(
        json.dumps(
            {"stage": "预测前补齐数据总表" if exists else "生成数据总表", "master": str(target), "run_date": run_date},
            ensure_ascii=False,
        ),
        flush=True,
    )
    options = {"master_workbook": target}
    if run_date is not None:
        options["run_date"] = run_date
    if config_path is not None:
        options["config_path"] = config_path
    result = update_gdfire_data.update_master_workbook(**options)
    master = Path(result["master"])
    if not master.is_file():
        raise FileNotFoundError(f"数据总表生成失败，请检查账号与网络后重试：{master}")
    print(json.dumps({"stage": "数据总表已更新" if exists else "数据总表已生成", "master": str(master)}, ensure_ascii=False), flush=True)
    return master



DEFAULT_CONFIGS = [
    {"name": "lgb_l20_m50", "kind": "lightgbm", "params": {"n_estimators": 700, "learning_rate": 0.02, "num_leaves": 20, "min_child_samples": 50, "colsample_bytree": 0.8, "reg_lambda": 3.0, "reg_alpha": 1.0}},
    {"name": "lgb_l15_m20", "kind": "lightgbm", "params": {"n_estimators": 700, "learning_rate": 0.02, "num_leaves": 15, "min_child_samples": 20, "colsample_bytree": 0.8, "reg_lambda": 3.0, "reg_alpha": 1.0}},
    {"name": "xgb_d3", "kind": "xgboost", "params": {"n_estimators": 700, "learning_rate": 0.025, "max_depth": 3, "min_child_weight": 30, "subsample": 0.9, "colsample_bytree": 0.8, "reg_lambda": 8, "reg_alpha": 1}},
    {"name": "hist_l15", "kind": "hist_gradient_boosting", "params": {"max_iter": 400, "learning_rate": 0.04, "max_leaf_nodes": 15, "min_samples_leaf": 40, "l2_regularization": 3}},
]


def available_default_configs() -> list[dict[str, Any]]:
    available = []
    for config in DEFAULT_CONFIGS:
        if config["kind"] == "lightgbm":
            try:
                import lightgbm  # noqa: F401
            except ImportError:
                continue
        if config["kind"] == "xgboost":
            try:
                import xgboost  # noqa: F401
            except ImportError:
                continue
        available.append(config)
    return available


def append_prediction_days(frame: pd.DataFrame, days: int) -> pd.DataFrame:
    if days <= 0:
        return frame
    last_date = frame["日期"].max()
    times = frame.loc[frame["日期"].eq(last_date), "时刻"].tolist()
    if len(times) != 96:
        raise ValueError("最后一个日期必须包含 96 个时点")
    additions = []
    for offset in range(1, days + 1):
        part = pd.DataFrame({"日期": last_date + pd.Timedelta(days=offset), "时刻": times})
        part[TARGET] = np.nan
        additions.append(part.reindex(columns=frame.columns))
    return pd.concat([frame, *additions], ignore_index=True)


def slice_training_window(frame: pd.DataFrame, months: int) -> pd.DataFrame:
    if months <= 0:
        raise ValueError("训练窗口月数必须大于 0")
    latest_date = frame["日期"].max()
    cutoff = latest_date - pd.DateOffset(months=months)
    return frame.loc[frame["日期"].ge(cutoff)].copy().reset_index(drop=True)


def _recursive_prediction(
    frame: pd.DataFrame,
    model,
    blend_weight: float,
    prediction_dates: list[pd.Timestamp] | None = None,
    feature_options: dict[str, Any] | None = None,
    prepared_features: tuple[pd.DataFrame, pd.DataFrame] | None = None,
    later_model: tuple[Any, float, dict[str, Any]] | None = None,
    later_features: tuple[pd.DataFrame, pd.DataFrame] | None = None,
) -> pd.DataFrame:
    working = frame.copy()
    dates = prediction_dates or sorted(
        working.loc[working[TARGET].isna(), "日期"].unique()
    )
    options = feature_options or {}
    # The production feature schema is explicit. Legacy column selection still
    # depends on counts over the entire input and keeps its original path.
    bounded = options.get("exogenous_mode", "legacy") != "legacy"
    historical_dates = pd.DatetimeIndex(working["日期"].unique()).sort_values()
    base = incremental_base(working, dates, later_model[2] if later_model else options,
                            later_features if later_model else prepared_features)
    outputs = []
    for index, day in enumerate(dates):
        checkpoint()
        day_model, day_weight, day_options = later_model if index and later_model is not None else (model, blend_weight, options)
        step = None
        if index and base is not None:
            step = incremental_day(working, base, len(working) - (len(dates) - index) * 96)
            if step is None:
                base = None
        if step is not None:
            X, identity = step
        elif index == 0 and prepared_features is not None:
            X, identity = prepared_features
        else:
            window = working
            if bounded and index:
                start = pd.Timestamp(day) - pd.Timedelta(days=45)
                # Same-slot rolling features use observations, so retain the
                # oldest required date even when the input calendar has gaps.
                position = historical_dates.searchsorted(day)
                if position:
                    start = min(start, historical_dates[max(0, position - 14)])
                window = working.loc[working["日期"].between(start, day)]
            X, _, identity = build_features(window, **day_options)
        rows = identity["日期"].eq(day)
        model_prediction = predict_model(day_model, X.loc[rows])
        baseline = X.loc[rows, "price_lag_1d"].to_numpy(dtype=float)
        blended = np.where(np.isfinite(baseline), day_weight * model_prediction + (1 - day_weight) * baseline, model_prediction)
        working.loc[working["日期"].eq(day), TARGET] = blended
        part = identity.loc[rows].copy()
        part["模型预测"] = model_prediction
        part["D-1基线"] = baseline
        part["预测日前电价"] = blended
        part["预测方式"] = np.where(np.isfinite(baseline), "模型与D-1集成", "模型递推")
        outputs.append(part)
    return pd.concat(outputs, ignore_index=True) if outputs else pd.DataFrame(columns=["日期", "时刻", "预测日前电价"])


@with_native_session
def run_pipeline(
    input_path: Path | str,
    output_dir: Path | str,
    holdout_days: int = 14,
    validation_days: int = 7,
    n_splits: int = 3,
    configs: list[dict[str, Any]] | None = None,
    blend_weight: float | None = None,
    forecast_days: int = 1,
    training_months: int | None = None,
    as_of: str | None = None,
    use_future_inputs: bool = True,
    future_snapshot: pd.DataFrame | None = None,
    snapshot_receipt: dict[str, Any] | None = None,
    config_path: Path | None = None,
) -> dict[str, Any]:
    if not 1 <= forecast_days <= MAX_FORECAST_DAYS:
        raise ValueError(f"预测天数必须在 1 至 {MAX_FORECAST_DAYS} 之间")
    input_path, output_dir = Path(input_path).expanduser().resolve(), Path(output_dir).expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    source = load_model_data(input_path)
    if as_of is not None:
        source = source.loc[source['日期'].le(pd.Timestamp(as_of).normalize())].copy()
    labeled_source, _ = split_labeled_prediction_dates(source, _normalized=source)
    if labeled_source.empty:
        raise ValueError('没有完整96点日前电价标签')
    if as_of is not None and labeled_source['日期'].max() != pd.Timestamp(as_of).normalize():
        raise ValueError(f'数据过期或标签未完整发布：要求截至{as_of}，最新完整日前电价为{labeled_source["日期"].max().date()}')
    data_end = labeled_source['日期'].max()
    source = source.loc[source['日期'].le(data_end)].copy().reset_index(drop=True)
    target_day = data_end + pd.Timedelta(days=1)
    frame = append_prediction_days(source, forecast_days)
    prediction_dates = [
        target_day + pd.Timedelta(days=offset) for offset in range(forecast_days)
    ]
    fallback_reason = '未提供经过发布时间核验的完整预测日供需'
    snapshot_error_type = None
    verified_snapshot = None
    if use_future_inputs:
        live_snapshot = (future_snapshot is None and snapshot_receipt is None
                         and data_end.date() == datetime.now(ZoneInfo('Asia/Shanghai')).date())
        try:
            if live_snapshot:
                capture = datetime.now(ZoneInfo('Asia/Shanghai')).strftime('%Y%m%dT%H%M%S%f')
                future_snapshot, snapshot_receipt = fetch_forecast_snapshot(
                    str(target_day.date()), output_dir / '预测日快照' / capture, config_path=config_path,
                )
            verified_snapshot = validate_forecast_snapshot(future_snapshot, snapshot_receipt, str(target_day.date()))
        except ForecastNotPublished as exc:
            snapshot_error_type = type(exc).__name__
            fallback_reason = str(exc)
        except TaskCancelled:
            raise
        except (OSError, ValueError, RuntimeError) as exc:
            if not live_snapshot:
                raise
            snapshot_error_type = type(exc).__name__
            fallback_reason = f'实时供需快照抓取或核验失败（{snapshot_error_type}）'
    else:
        fallback_reason = '已禁用预测日供需抓取'
    published = verified_snapshot is not None
    if published:
        frame = attach_forecast_snapshot(frame, verified_snapshot, target_day)
        feature_options = dict(exogenous_mode='published', holidays=True, supply=True)
        default_months, default_weight = 12, 1.0
    else:
        feature_options = dict(exogenous_mode='lagged')
        default_months, default_weight = 3, .25
    months = default_months if training_months in (None, 0) else training_months
    weight = default_weight if blend_weight is None else blend_weight
    if months <= 0:
        raise ValueError('训练窗口月数必须大于0，或用0自动选择')
    if not 0 <= weight <= 1:
        raise ValueError('模型集成权重必须在0至1之间')
    horizon = '' if forecast_days == 1 else f'_D+1至D+{forecast_days}'
    strategy = (
        f'当日供需_{months}月' if published
        else f'历史供需_{months}月_{weight:.0%}模型{1-weight:.0%}D-1'
    ) + horizon
    print(f'采用方案：{strategy}；训练窗口={months}个月；模型权重={weight:.0%}；预测天数={forecast_days}', flush=True)
    if not published:
        print(f'[降级告警] {fallback_reason}', flush=True)
    if published and forecast_days > 1:
        print('D+1 使用已发布供需，D+2 起改用历史供需模型递推', flush=True)
    X_all, y_all, identity_all = build_features(frame, **feature_options)
    labeled = y_all.notna()
    X = X_all.loc[labeled].reset_index(drop=True)
    y = y_all.loc[labeled].reset_index(drop=True)
    identity = identity_all.loc[labeled].reset_index(drop=True)
    folds, holdout = make_date_splits(identity, holdout_days, validation_days, n_splits)
    if configs:
        windowed_folds = []
        for _, valid in folds:
            before = identity.iloc[valid]['日期'].min()
            windowed_folds.append((training_indices(identity, y, before, months), valid))
        experiments = run_experiments(X, y, windowed_folds, configs)
        best_config = experiments.iloc[0]['config']
    else:
        best_config = deepcopy(MODEL_CONFIG)

    holdout_start = identity.iloc[holdout]['日期'].min()
    train = training_indices(identity, y, holdout_start, months)
    checkpoint()
    holdout_model = fit_model(X.iloc[train], y.iloc[train], best_config)
    model_pred = predict_model(holdout_model, X.iloc[holdout])
    baseline = X.iloc[holdout]["price_lag_1d"].to_numpy(dtype=float)
    blended = np.where(np.isfinite(baseline), weight * model_pred + (1 - weight) * baseline, model_pred)
    holdout_y = y.iloc[holdout].to_numpy()
    mae = float(mean_absolute_error(holdout_y, blended))

    final_train = training_indices(identity, y, target_day, months)
    checkpoint()
    final_model = fit_model(X.iloc[final_train], y.iloc[final_train], best_config)
    later_model = None
    later_features = None
    if published and forecast_days > 1:
        later_options = dict(exogenous_mode='lagged')
        later_months = 3 if training_months in (None, 0) else months
        later_weight = .25 if blend_weight is None else weight
        # Include the forecast tail to retain D+1's verified supply for D+2.
        # training_indices still excludes all dates on or after target_day.
        later_X, later_y, later_identity = build_features(frame, **later_options)
        later_features = later_X, later_identity
        later_train = training_indices(later_identity, later_y, target_day, later_months)
        checkpoint()
        later_model = (fit_model(later_X.iloc[later_train], later_y.iloc[later_train], best_config),
                       later_weight, later_options)
    future = _recursive_prediction(
        frame, final_model, weight, prediction_dates=prediction_dates, feature_options=feature_options,
        prepared_features=(X_all, identity_all), later_model=later_model, later_features=later_features,
    )
    expected_points = 96 * forecast_days
    if len(future) != expected_points or not np.isfinite(future['预测日前电价']).all():
        raise ValueError(f'预测结果必须包含{expected_points}个有限电价值')
    if future['日期'].nunique() != forecast_days:
        raise ValueError(f'预测结果必须覆盖{forecast_days}个连续预测日')
    summary = {
        "mae": mae,
        'strategy': strategy,
        'training_months': months,
        'model_weight': weight,
        'model_config': best_config,
        'as_of': str(data_end.date()),
        'target_date': str(target_day.date()),
        'forecast_days': forecast_days,
        'target_dates': [str(day.date()) for day in prediction_dates],
        'forecast_modes': {
            str(day.date()): 'published' if index == 0 and published else 'lagged'
            for index, day in enumerate(prediction_dates)
        },
        'holdout_start': str(holdout_start.date()),
        'holdout_end': str(identity.iloc[holdout]['日期'].max().date()),
        'holdout_points': len(holdout),
        'historical_availability_verified': False,
        'mae_scope': '当日供需条件回测，历史发布时间未归档' if published else '历史信息回测，历史供需可能含修订',
        'snapshot_cutoff': snapshot_receipt['cutoff'] if published else None,
        'snapshot_publications': snapshot_receipt['publications'] if published else [],
        'fallback_reason': None if published else fallback_reason,
        'fallback_warning': None if published else f'[降级告警] {fallback_reason}',
        'snapshot_error_type': snapshot_error_type,
    }
    name = prediction_filename(forecast_days)
    operational_path = output_dir / name
    checkpoint()
    write_price_workbook(operational_path, future)
    metrics_path = output_dir / "MAE.json"
    metrics_path.write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    record_task_output(outputs=(operational_path, metrics_path))
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="广东日前电价预测（D+1 至 D+15）")
    parser.add_argument("--config", type=Path, help="模块配置文件")
    parser.add_argument("--input", type=Path)
    parser.add_argument("--update-master", action="store_true", help="预测前按运行日补齐并截断当前总表")
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--forecast-days", type=int, choices=range(1, MAX_FORECAST_DAYS + 1), default=1,
                        help="预测天数：1 输出 D+1，15 输出 D+1 至 D+15")
    parser.add_argument("--training-months", type=int, default=0, help='0自动选择：当日供需12个月，历史回退3个月；手动指定最少1个月，最多24个月')
    parser.add_argument('--as-of', help='预测基准日D，默认上海时区当天；从 D+1 起按预测天数递推')
    parser.add_argument('--compare-algorithms', action='store_true', help='执行开发期选型、独立留出期及区间实验')
    parser.add_argument('--fetch-future-inputs', action='store_true', help='实验时抓取并核验D+1供需曲线发布时间')
    parser.add_argument('--historical-only', action='store_true', help='只使用历史信息，禁用预测日供需抓取')
    args = parser.parse_args()
    paths = resolve_paths(config_path=args.config)
    as_of = args.as_of or datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat()
    if args.update_master and args.compare_algorithms:
        parser.error('--update-master 不适用于历史算法实验；请先单独准备历史输入表')
    master_workbook = ensure_master_workbook(
        paths, args.input, run_date=as_of, config_path=args.config, update=args.update_master,
    )
    if args.compare_algorithms:
        from gd_price_forecast.experiments import run_comparison
        output=args.output_dir or paths['predictionOutputDir'] / '算法实验'
        snapshot=None
        if args.fetch_future_inputs:
            if as_of != datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat():
                raise ValueError('实时快照只适用于当天基准日；历史回测必须使用历史归档快照')
            target = str((pd.Timestamp(as_of) + pd.Timedelta(days=1)).date())
            snapshot, receipt = fetch_forecast_snapshot(target, output / '预测日快照', config_path=args.config)
            snapshot = validate_forecast_snapshot(snapshot, receipt, target)
        print(json.dumps(run_comparison(master_workbook,
                                       output,as_of=as_of,future_snapshot=snapshot), ensure_ascii=False, indent=2))
        return
    print(
        json.dumps(
            run_pipeline(
                master_workbook,
                args.output_dir or paths["predictionOutputDir"],
                forecast_days=args.forecast_days,
                training_months=args.training_months,
                as_of=as_of,
                use_future_inputs=not args.historical_only,
                config_path=args.config,
            ),
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
