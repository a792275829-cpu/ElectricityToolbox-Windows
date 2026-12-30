import numpy as np
import pandas as pd
import os

from .data import TARGET
from .calendar_features import calendar_config, calendar_features

TARGET_LAG_DAYS = (1, 2, 3, 7, 14)
METADATA_COLUMNS = {"日期", "时刻", TARGET, "来源文件", "来源记录数"}
MIN_EXOGENOUS_OBSERVATIONS = 96 * 7
WEATHER_COLUMNS = ("温度", "湿度", "降雨量", "降雨", "雨", "风速", "风")
FORECAST_COLUMNS = (
    "日前统调负荷(MW)", "日前A类电源出力(MW)", "日前地方电源出力(MW)",
    "日前西电东送电力(MW)", "日前粤港联络线(MW)", "日前B类竞价空间(MW)",
    "日前发电总出力(MW)", "日前光伏出力(MW)", "日前风电出力(MW)",
    "日前水电(含抽)蓄总出力(MW)",
)


def _date_lag(values, dates, slots, days):
    """Calendar-key join: a missing date must not turn D-2 into D-1."""
    index = pd.MultiIndex.from_arrays([dates, slots])
    lookup = pd.Series(values.to_numpy(), index=index)
    keys = pd.MultiIndex.from_arrays([dates - pd.Timedelta(days=days), slots])
    return pd.Series(lookup.reindex(keys).to_numpy(), index=values.index)


def _build_features_python(
    frame: pd.DataFrame, target: str = TARGET, *, exogenous_mode: str = "legacy",
    holidays: bool = False, supply: bool = False, weather: bool = False,
) -> tuple[pd.DataFrame, pd.Series, pd.DataFrame]:
    ordered = frame.sort_values(["日期", "时刻"]).reset_index(drop=True).copy()
    ordered["日期"] = pd.to_datetime(ordered["日期"]).dt.normalize()
    identity = ordered[["日期", "时刻"]].copy()
    y = pd.to_numeric(ordered[target], errors="coerce").rename(target)
    mode = os.environ.get("TOOLBOX_FEATURE_BACKEND", "auto")
    if mode not in {"auto", "python"}:
        raise ValueError(f"未知特征后端: {mode}")
    optimized = mode != "python"
    lag_index = pd.MultiIndex.from_arrays([ordered["日期"], ordered["时刻"]])
    lag_positions = {}
    def lag(values, days):
        if not optimized or not lag_index.is_unique:
            return _date_lag(values, ordered["日期"], ordered["时刻"], days)
        if days not in lag_positions:
            keys = pd.MultiIndex.from_arrays([ordered["日期"] - pd.Timedelta(days=days), ordered["时刻"]])
            lag_positions[days] = lag_index.get_indexer(keys)
        lookup = pd.Series(values.to_numpy())
        return pd.Series(lookup.reindex(lag_positions[days]).to_numpy(), index=values.index)

    slot = ordered["时刻"].str.slice(0, 2).astype(int) * 4 + ordered["时刻"].str.slice(3, 5).astype(int) // 15
    X = pd.DataFrame(index=ordered.index)
    X["slot"] = slot
    X["weekday"] = ordered["日期"].dt.weekday
    X["month"] = ordered["日期"].dt.month
    X["day_of_year"] = ordered["日期"].dt.dayofyear
    X["is_weekend"] = (X["weekday"] >= 5).astype("int8")
    X["slot_sin"] = np.sin(2 * np.pi * slot / 96)
    X["slot_cos"] = np.cos(2 * np.pi * slot / 96)

    for days in TARGET_LAG_DAYS:
        X[f"price_lag_{days}d"] = lag(y, days)
    X["price_lag_1d_minus_7d"] = X["price_lag_1d"] - X["price_lag_7d"]
    X["previous_day_price_ramp"] = X["price_lag_1d"].groupby(ordered["日期"], sort=False).diff()

    daily = pd.DataFrame({"日期": ordered["日期"], "target": y}).groupby("日期")["target"].agg(
        ["mean", "std", "min", "max"]
    )
    previous_dates = ordered["日期"] - pd.Timedelta(days=1)
    X["previous_day_price_mean"] = previous_dates.map(daily["mean"])
    X["previous_day_price_std"] = previous_dates.map(daily["std"])
    X["previous_day_price_range"] = previous_dates.map(daily["max"] - daily["min"])

    same_slot = pd.DataFrame({"时刻": ordered["时刻"], "target": y})
    shifted = same_slot.groupby("时刻", sort=False)["target"].shift(1)
    grouped = shifted.groupby(same_slot["时刻"], sort=False)
    for window in (3, 7, 14):
        if optimized:
            rolling = grouped.rolling(window, min_periods=2)
            for metric in ("mean", "median", "std"):
                values = getattr(rolling, metric)().reset_index(level=0, drop=True).reindex(ordered.index)
                X[f"price_same_slot_{metric}_{window}d"] = values
            continue
        X[f"price_same_slot_mean_{window}d"] = grouped.transform(
            lambda s: s.rolling(window, min_periods=2).mean()
        )
        X[f"price_same_slot_median_{window}d"] = grouped.transform(
            lambda s: s.rolling(window, min_periods=2).median()
        )
        X[f"price_same_slot_std_{window}d"] = grouped.transform(
            lambda s: s.rolling(window, min_periods=2).std()
        )

    if exogenous_mode not in {"legacy", "none", "lagged", "published"}:
        raise ValueError(f"未知外生数据方式: {exogenous_mode}")
    if holidays:
        X = pd.concat([X, calendar_features(ordered['日期'])], axis=1)
    raw = pd.DataFrame(index=ordered.index)
    columns = ordered.columns if exogenous_mode == 'legacy' else FORECAST_COLUMNS
    for column in columns:
        if column in METADATA_COLUMNS:
            continue
        if column not in ordered or exogenous_mode == 'none':
            continue
        numeric = pd.to_numeric(ordered[column], errors="coerce")
        # Explicit schemas stay stable across training/future windows; empty fields
        # are handled by the fitted imputer. Legacy retains the old threshold.
        if exogenous_mode != 'legacy' or numeric.notna().sum() >= MIN_EXOGENOUS_OBSERVATIONS:
            raw[column] = numeric
    if supply and exogenous_mode != 'none':
        load = raw.get('日前统调负荷(MW)')
        wind, solar = raw.get('日前风电出力(MW)'), raw.get('日前光伏出力(MW)')
        if load is not None and wind is not None and solar is not None:
            renew = wind + solar
            raw['风光出力合计参考MW'] = renew
            raw['风光占统调负荷参考比'] = renew / load.where(load > 0)
            raw['负荷扣风光参考MW'] = load - renew
            for name in ('日前统调负荷(MW)', '风光出力合计参考MW', '负荷扣风光参考MW'):
                raw[name + '_时点变化'] = raw[name].groupby(ordered['日期']).diff()
        if load is not None and '日前B类竞价空间(MW)' in raw:
            raw['竞价空间占统调负荷参考比'] = raw['日前B类竞价空间(MW)'] / load.where(load > 0)
            raw['竞价空间_时点变化'] = raw['日前B类竞价空间(MW)'].groupby(ordered['日期']).diff()
    extra = {}
    def store(name, values):
        if optimized and name not in X.columns:
            extra[name] = values
        else:
            X[name] = values
    for column in raw:
        days_list = (1, 7) if exogenous_mode == 'lagged' else (0,)
        for days in days_list:
            name = f'{column}__lag_{days}d' if days else column
            values = lag(raw[column], days) if days else raw[column]
            store(name, values)
            store(name + '__missing', values.isna().astype('int8'))
    if weather:
        for column in WEATHER_COLUMNS:
            if column in ordered:
                numeric = pd.to_numeric(ordered[column], errors='coerce')
                values = lag(numeric, 1)
                store(column + '__weather_lag_1d', values)
                store(column + '__weather_missing', values.isna().astype('int8'))

    if extra:
        X = pd.concat([X, pd.DataFrame(extra, index=X.index)], axis=1)
    return X.replace([np.inf, -np.inf], np.nan), y, identity


def incremental_base(frame, dates, options, prepared):
    """Prove row alignment before reusing static columns from the training pass."""
    from .data import _day_blocks
    from toolbox_native_domain import backend_mode
    if (len(dates) < 2 or prepared is None or options.get("exogenous_mode") != "lagged"
            or os.environ.get("TOOLBOX_FEATURE_BACKEND", "auto") != "auto"
            or backend_mode() == "python"):
        return None
    matrix, identity = prepared
    if (len(matrix) != len(frame) or not matrix.index.equals(identity.index)
            or not frame[["日期", "时刻"]].equals(identity)):
        return None
    days = _day_blocks(identity)
    if days is None or len(days) < len(dates) + 14:
        return None
    calendar = pd.DatetimeIndex(identity["日期"].iloc[::96])
    if (not calendar[-len(dates):].equals(pd.DatetimeIndex(dates))
            or not (calendar[1:] - calendar[:-1] == pd.Timedelta(days=1)).all()):
        return None
    slots = identity["时刻"].to_numpy().reshape(-1, 96)
    expected = [f"{i // 4:02d}:{i % 4 * 15:02d}" for i in range(96)]
    if identity["时刻"].hasnans or not np.all(slots == expected):
        return None
    return matrix, identity


def incremental_day(frame, prepared, start):
    from .data import _invoke_forecast
    matrix, identity = prepared
    history = pd.to_numeric(frame[TARGET].iloc[start - 14 * 96:start], errors="coerce")
    values = history.to_numpy(dtype=float, na_value=np.nan)
    if np.isinf(values).any():
        return None
    payload = values.tolist() if np.isfinite(values).all() else np.where(np.isnan(values), None, values).tolist()
    changes = _invoke_forecast("forecast", "price_step", {"history": payload})
    if changes is None:
        return None
    part = matrix.iloc[start:start + 96].copy()
    expected = [key for key in matrix if key.startswith(("price_", "previous_day_price_"))]
    if set(changes) != set(expected) or any(len(v) != 96 for v in changes.values()):
        raise ValueError("Rust 递推特征列或时点数量不匹配")
    for name, column in changes.items():
        part[name] = np.asarray(column, dtype=float)
    return part, identity.iloc[start:start + 96]


def build_features(frame, target=TARGET, *, exogenous_mode="legacy", holidays=False, supply=False, weather=False):
    from .data import _invoke_forecast as invoke
    mode = os.environ.get("TOOLBOX_FEATURE_BACKEND", "auto")
    if mode not in {"auto", "python"}:
        raise ValueError(f"未知特征后端: {mode}")
    from toolbox_native_domain import backend_mode
    if mode == "python" or backend_mode() == "python":
        return _build_features_python(frame, target, exogenous_mode=exogenous_mode,
                                      holidays=holidays, supply=supply, weather=weather)
    ordered = frame.sort_values(["日期", "时刻"]).reset_index(drop=True).copy()
    ordered["日期"] = pd.to_datetime(ordered["日期"]).dt.normalize()
    y = pd.to_numeric(ordered[target], errors="coerce").rename(target)
    # Numeric columns use a temporary little-endian matrix, never Python scalar lists.
    # Only date/slot identifiers and column descriptors cross JSON.
    import tempfile
    from pathlib import Path
    columns = ordered.columns if exogenous_mode == "legacy" else FORECAST_COLUMNS
    use_calendar = holidays and not ordered.empty
    with tempfile.TemporaryDirectory(prefix="toolbox-forecast-") as temporary:
        source, output = Path(temporary) / "input.f64", Path(temporary) / "output.f64"
        with source.open("wb") as stream:
            def store(series):
                values = series.to_numpy(dtype="<f8", na_value=np.nan)
                offset = stream.tell()
                np.ascontiguousarray(values, dtype="<f8").tofile(stream)
                return {"offset": offset, "length": len(values)}
            target_values = store(y)
            raw = [{"name": c, "values": store(pd.to_numeric(ordered[c], errors="coerce"))}
                   for c in columns if c in ordered and c not in METADATA_COLUMNS]
            weather_values = [{"name": c, "values": store(pd.to_numeric(ordered[c], errors="coerce"))}
                              for c in WEATHER_COLUMNS if weather and c in ordered]
        payload = {"dates": ordered["日期"].dt.strftime("%Y-%m-%d").tolist(),
                   "slots": ordered["时刻"].tolist(), "target": target_values, "raw": raw,
                   "exogenous_mode": exogenous_mode, "supply": supply,
                   "weather": weather_values,
                   "binary": {"input_path": str(source), "output_path": str(output),
                              "dtype": "<f8", "rows": len(ordered), "bytes": source.stat().st_size}}
        if use_calendar:
            payload["calendar_config"] = calendar_config()
        result = invoke("forecast", "features_calendar" if use_calendar else "features", payload)
        if result is None:
            return _build_features_python(frame, target, exogenous_mode=exogenous_mode,
                                          holidays=holidays, supply=supply, weather=weather)
        names = result.get("columns")
        expected_bytes = len(ordered) * len(names or []) * 8
        if (not isinstance(names, list) or len(names) != len(set(names))
                or result.get("dtype") != "<f8" or result.get("order") != "column-major"
                or result.get("rows") != len(ordered) or result.get("bytes") != expected_bytes
                or not output.is_file() or output.stat().st_size != expected_bytes):
            raise ValueError("Rust 特征矩阵格式或长度不匹配")
        matrix = np.fromfile(output, dtype="<f8").reshape((len(names), len(ordered))).T
        X = pd.DataFrame(matrix, columns=names)
    for c in ("slot", "weekday", "month", "day_of_year"):
        X[c] = X[c].astype("int64" if c == "slot" else "int32")
    for c in X:
        if c == "is_weekend" or c.endswith(("__missing", "__weather_missing")):
            X[c] = X[c].astype("int8")
    if use_calendar:
        for c in X.loc[:, "calendar_known":"days_after_holiday"]:
            if c != "is_workday" or not X[c].isna().any():
                X[c] = X[c].astype("int64")
    return X, y, ordered[["日期", "时刻"]].copy()
