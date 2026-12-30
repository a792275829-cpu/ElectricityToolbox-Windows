from pathlib import Path
import sys

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from toolbox_native_excel import read_model_frame

TARGET = "全省日前平均电价"


def drop_unavailable_model_columns(frame: pd.DataFrame) -> pd.DataFrame:
    """Remove fields unavailable when a day-ahead forecast is produced."""
    drop = [
        column
        for column in frame.columns
        if column.startswith("实际")
        or "实时" in column
        or column in {"来源文件", "来源记录数"}
    ]
    return frame.drop(columns=drop, errors="ignore")


def _normalize(frame: pd.DataFrame) -> pd.DataFrame:
    required = {"日期", "时刻", TARGET}
    missing = required.difference(frame.columns)
    if missing:
        raise ValueError(f"缺少必要字段: {sorted(missing)}")
    result = frame.copy()
    result["日期"] = pd.to_datetime(result["日期"], errors="raise")
    parsed_time = pd.to_datetime(result["时刻"].astype(str), format="mixed", errors="coerce")
    if parsed_time.isna().any():
        raise ValueError("时刻字段包含无法解析的值")
    invoke = _invoke_forecast
    native = invoke("forecast", "normalize", {"dates": result["日期"].dt.strftime("%Y-%m-%d").tolist(),
                                               "slots": parsed_time.dt.strftime("%H:%M:%S").tolist()})
    if native is not None:
        result["日期"] = pd.to_datetime(native["dates"]).astype(result["日期"].dtype)
        result["时刻"] = native["slots"]
        return result.iloc[native["order"]].reset_index(drop=True)
    result["日期"] = result["日期"].dt.normalize()
    result["时刻"] = parsed_time.dt.strftime("%H:%M")
    return result.sort_values(["日期", "时刻"]).reset_index(drop=True)


def _day_blocks(frame):
    """Prove that each 96-row block is one distinct day before compressing."""
    if not len(frame) or len(frame) % 96:
        return None
    dates = frame["日期"]
    if not pd.api.types.is_datetime64_dtype(dates.dtype) or dates.hasnans:
        return None
    matrix = dates.to_numpy().reshape(-1, 96)
    if not np.all(matrix == matrix[:, :1]):
        return None
    days = pd.DatetimeIndex(matrix[:, 0])
    if not days.is_monotonic_increasing or not days.is_unique or not days.is_normalized:
        return None
    return days.strftime("%Y-%m-%d").tolist()


def _regular_grid(source):
    """Compress only a repeated ordered grid. Mixed layouts use _normalize."""
    from toolbox_native_domain import backend_mode
    if (backend_mode() == "python" or not {"日期", "时刻", TARGET}.issubset(source)
            or len(source) < 96 or len(source) % 96):
        return None
    dates = pd.to_datetime(source["日期"], errors="raise")
    days = _day_blocks(dates.to_frame())
    if days is None or source["时刻"].isna().any():
        return None
    slots = source["时刻"].astype(str).to_numpy().reshape(-1, 96)
    if not np.all(slots == slots[:1]):
        return None
    result = _invoke_forecast("forecast", "quarter_grid", {
        "dates": days, "slots": slots[0].tolist(),
    })
    if not result or not result["supported"]:
        return None
    normalized = source.reset_index(drop=True)
    normalized["日期"] = dates.to_numpy()
    normalized["时刻"] = result["slots"] * len(days)
    return normalized


def load_model_data(path: Path | str) -> pd.DataFrame:
    source = drop_unavailable_model_columns(read_model_frame(path))
    regular = _regular_grid(source)
    if regular is not None:
        return regular
    frame = _normalize(source)
    validate_quarter_hour_grain(frame, _normalized=frame)
    return frame


def _validate_quarter_hour_grain_python(frame: pd.DataFrame, _normalized=None) -> None:
    normalized = _normalize(frame) if _normalized is None else _normalized
    if normalized.duplicated(["日期", "时刻"]).any():
        raise ValueError("日期+时刻存在重复记录")
    counts = normalized.groupby("日期", observed=True)["时刻"].nunique()
    bad = counts[counts != 96]
    if not bad.empty:
        raise ValueError(f"每天必须有96个时点，异常日期: {bad.to_dict()}")
    expected_slots = {f"{h:02d}:{m:02d}" for h in range(24) for m in (0, 15, 30, 45)}
    if set(normalized["时刻"]) != expected_slots:
        raise ValueError("时刻必须为00:00至23:45的标准15分钟时点")
    dates = pd.DatetimeIndex(normalized["日期"].unique()).sort_values()
    missing = pd.date_range(dates.min(), dates.max()).difference(dates)
    if len(missing):
        raise ValueError(f"日期不连续，缺少: {missing.strftime('%Y-%m-%d').tolist()}")


def _split_labeled_prediction_dates_python(frame: pd.DataFrame, _normalized=None) -> tuple[pd.DataFrame, pd.DataFrame]:
    normalized = _normalize(frame) if _normalized is None else _normalized
    completeness = normalized.groupby("日期", observed=True)[TARGET].apply(lambda s: s.notna().all())
    partial = normalized.groupby("日期", observed=True)[TARGET].apply(lambda s: s.notna().any() and s.isna().any())
    if partial.any():
        raise ValueError(f"目标存在部分缺失日期: {list(partial[partial].index)}")
    labeled_dates = completeness[completeness].index
    return (
        normalized[normalized["日期"].isin(labeled_dates)].copy(),
        normalized[~normalized["日期"].isin(labeled_dates)].copy(),
    )


def _native_frame_payload(frame):
    return {"dates": frame["日期"].dt.strftime("%Y-%m-%d").tolist(), "slots": frame["时刻"].tolist(),
            "target": [None if pd.isna(v) else 1.0 for v in frame[TARGET]]}


def validate_quarter_hour_grain(frame, _normalized=None):
    invoke = _invoke_forecast
    normalized = _normalize(frame) if _normalized is None else _normalized
    if invoke("forecast", "grain", _native_frame_payload(normalized)) is None:
        _validate_quarter_hour_grain_python(frame, _normalized=normalized)


def split_labeled_prediction_dates(frame, _normalized=None):
    from toolbox_native_domain import backend_mode
    invoke = _invoke_forecast
    normalized = _normalize(frame) if _normalized is None else _normalized
    if backend_mode() == "python":
        return _split_labeled_prediction_dates_python(frame, _normalized=normalized)
    days = _day_blocks(normalized)
    if days is not None:
        counts = normalized[TARGET].notna().to_numpy().reshape(-1, 96).sum(axis=1)
        result = invoke("forecast", "label_days", {"dates": days, "counts": counts.tolist()})
        if result is not None:
            mask = np.repeat(np.asarray(result["labeled"], dtype=bool), 96)
            return normalized.iloc[mask].copy(), normalized.iloc[~mask].copy()
        return _split_labeled_prediction_dates_python(frame, _normalized=normalized)
    result = invoke("forecast", "labeled", _native_frame_payload(normalized))
    if result is None:
        return _split_labeled_prediction_dates_python(frame, _normalized=normalized)
    return normalized.iloc[result["labeled"]].copy(), normalized.iloc[result["future"]].copy()


def _invoke_forecast(domain, action, payload):
    """Keep the public validation API's ValueError while retaining native detail."""
    import subprocess
    from toolbox_native_domain import invoke
    try:
        return invoke(domain, action, payload)
    except subprocess.CalledProcessError as exc:
        raise ValueError((exc.stderr or str(exc)).strip()) from exc
