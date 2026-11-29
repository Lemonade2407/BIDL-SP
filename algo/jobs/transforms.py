"""数据作业的纯函数口径：质量门禁与 DWS 聚合。

不依赖 Spark，可用 pandas 离线单测；Spark 作业只负责把标量算出来后调用同一套判定。
"""

from __future__ import annotations

import json

import pandas as pd

CLASS_LABELS = ("benign", "malignant", "normal")
FACT_COLUMNS = (
    "dt",
    "image_id",
    "study_id",
    "class_label",
    "model_version_id",
    "positive",
    "lesion_area_ratio",
    "prob_mean",
    "elapsed_ms",
    "quality_flags",
)
DWS_COLUMNS = (
    "dt",
    "model_version_id",
    "class_label",
    "n_images",
    "n_positive",
    "positive_rate",
    "avg_area_ratio",
    "p50_area_ratio",
    "p95_elapsed_ms",
    "n_quality_flagged",
)
DRIFT_THRESHOLD = 0.3


def _flags_count(value) -> int:
    if value is None:
        return 0
    if isinstance(value, (list, tuple)):
        return len(value)
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return 1 if str(value).strip() else 0
    return len(parsed) if isinstance(parsed, list) else 1


def normalize_facts(frame: pd.DataFrame) -> pd.DataFrame:
    """把导出/合成数据整理成固定列与类型，保证重跑时 schema 稳定。"""
    data = frame.copy()
    for column in FACT_COLUMNS:
        if column not in data:
            data[column] = None
    data = data[list(FACT_COLUMNS)]
    data["dt"] = data["dt"].astype(str)
    data["class_label"] = data["class_label"].astype(str)
    data["image_id"] = data["image_id"].astype(str)
    data["study_id"] = data["study_id"].astype(str)
    data["model_version_id"] = data["model_version_id"].astype(str)
    data["positive"] = data["positive"].fillna(False).astype(bool)
    for column in ("lesion_area_ratio", "prob_mean"):
        data[column] = pd.to_numeric(data[column], errors="coerce").fillna(0.0).astype(float)
    data["elapsed_ms"] = pd.to_numeric(data["elapsed_ms"], errors="coerce").fillna(0).astype("int64")
    data["quality_flags"] = data["quality_flags"].map(
        lambda value: value if isinstance(value, str) else json.dumps(list(value or []), ensure_ascii=False)
    )
    return data


def fact_stats(facts: pd.DataFrame) -> dict:
    """把事实表压成门禁所需的标量，Spark 作业用等价 SQL 得到同一组键。"""
    rows = int(len(facts))
    keys = facts[["dt", "image_id", "model_version_id"]].astype(str).agg("|".join, axis=1)
    positives = int(facts["positive"].sum()) if rows else 0
    return {
        "rows": rows,
        "unknown_class": int((~facts["class_label"].isin(CLASS_LABELS)).sum()) if rows else 0,
        "invalid_area": int(((facts["lesion_area_ratio"] < 0) | (facts["lesion_area_ratio"] > 1)).sum())
        if rows
        else 0,
        "invalid_elapsed": int((facts["elapsed_ms"] < 0).sum()) if rows else 0,
        "duplicate_keys": int(rows - keys.nunique()) if rows else 0,
        "positive_rate": positives / rows if rows else 0.0,
    }


def evaluate_stats(stats: dict, previous_positive_rate: float | None = None) -> list[dict]:
    """按标量判定规则；返回 [{name, status, detail}]，status 取值 PASS/WARN/FAIL。"""

    def add(name: str, ok: bool, detail: dict) -> None:
        checks.append({"name": name, "status": "PASS" if ok else "FAIL", "detail": detail})

    checks: list[dict] = []
    rows = int(stats.get("rows", 0))
    add("rows_present", rows > 0, {"rows": rows})
    add(
        "class_label_valid",
        int(stats.get("unknown_class", 0)) == 0,
        {"invalid": stats.get("unknown_class", 0)},
    )
    add("area_in_range", int(stats.get("invalid_area", 0)) == 0, {"invalid": stats.get("invalid_area", 0)})
    add(
        "elapsed_in_range",
        int(stats.get("invalid_elapsed", 0)) == 0,
        {"invalid": stats.get("invalid_elapsed", 0)},
    )
    add(
        "keys_unique",
        int(stats.get("duplicate_keys", 0)) == 0,
        {"duplicates": stats.get("duplicate_keys", 0)},
    )

    rate = float(stats.get("positive_rate", 0.0))
    if previous_positive_rate is None:
        checks.append(
            {
                "name": "positive_rate_drift",
                "status": "PASS",
                "detail": {"baseline": None, "rate": round(rate, 4)},
            }
        )
    else:
        drift = abs(rate - float(previous_positive_rate))
        checks.append(
            {
                "name": "positive_rate_drift",
                "status": "WARN" if drift > DRIFT_THRESHOLD else "PASS",
                "detail": {
                    "baseline": round(float(previous_positive_rate), 4),
                    "rate": round(rate, 4),
                    "drift": round(drift, 4),
                    "threshold": DRIFT_THRESHOLD,
                },
            }
        )
    return checks


def gate_payload(checks: list[dict]) -> dict:
    status = "FAIL" if any(item["status"] == "FAIL" for item in checks) else "PASS"
    return {"status": status, "checks": checks}


def validate_facts(facts: pd.DataFrame, previous_positive_rate: float | None = None) -> dict:
    return gate_payload(evaluate_stats(fact_stats(facts), previous_positive_rate))


def build_screening_daily(facts: pd.DataFrame) -> pd.DataFrame:
    """DWS：按 日 × 模型版本 × 类别 聚合；分母与 /stats/screening 的口径一致（每张影像一次）。"""
    data = normalize_facts(facts)
    if data.empty:
        return pd.DataFrame(columns=list(DWS_COLUMNS))
    data["flagged"] = data["quality_flags"].map(_flags_count) > 0
    grouped = (
        data.groupby(["dt", "model_version_id", "class_label"], as_index=False)
        .agg(
            n_images=("image_id", "count"),
            n_positive=("positive", "sum"),
            avg_area_ratio=("lesion_area_ratio", "mean"),
            p50_area_ratio=("lesion_area_ratio", lambda s: float(s.quantile(0.5))),
            p95_elapsed_ms=("elapsed_ms", lambda s: float(s.quantile(0.95))),
            n_quality_flagged=("flagged", "sum"),
        )
        .reset_index(drop=True)
    )
    grouped["positive_rate"] = grouped["n_positive"] / grouped["n_images"]
    for column in ("avg_area_ratio", "p50_area_ratio", "positive_rate"):
        grouped[column] = grouped[column].round(6)
    grouped["p95_elapsed_ms"] = grouped["p95_elapsed_ms"].round(2)
    grouped["n_images"] = grouped["n_images"].astype("int64")
    grouped["n_positive"] = grouped["n_positive"].astype("int64")
    grouped["n_quality_flagged"] = grouped["n_quality_flagged"].astype("int64")
    return grouped[list(DWS_COLUMNS)]
