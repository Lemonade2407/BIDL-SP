"""把业务库的推理结果导出为 ODS Parquet（dt / class_label 分区）。

用法：
    python -m algo.jobs.export_parquet --out /opt/bidl/lake/ods [--date 2026-11-23] [--limit 1000]

- 不传 --date 时导出全量，便于首次演示；调度时传 {{ ds }}。
- 覆盖写：同一 dt 重跑只替换该分区，不产生重复文件。
- 结果同时写 `_quality_gate.json`，由 DAG 的 dq_gate 节点判定是否放行。
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.dataset as ds

from algo.jobs.transforms import FACT_COLUMNS, normalize_facts, validate_facts

QUERY = """
SELECT
    CAST(t.finished_at AS DATE) AS day,
    t.image_id,
    i.study_id,
    i.class_label,
    t.model_version_id,
    r.lesion_area_ratio,
    r.prob_mean,
    r.elapsed_ms,
    r.quality_flags
FROM inference_result r
JOIN inference_task t ON t.id = r.task_id
JOIN image i ON i.id = t.image_id
WHERE t.status = 'succeeded' AND t.finished_at IS NOT NULL
{extra}
ORDER BY t.finished_at
"""


def load_facts(database_url: str, day: str | None, limit: int | None) -> pd.DataFrame:
    from sqlalchemy import create_engine

    extra = ""
    params: dict = {}
    if day:
        extra += "  AND CAST(t.finished_at AS DATE) = :day\n"
        params["day"] = day
    if limit:
        extra += "  LIMIT :limit\n"
        params["limit"] = int(limit)
    engine = create_engine(database_url)
    with engine.connect() as connection:
        frame = pd.read_sql(QUERY.format(extra=extra), connection, params=params or None)
    if frame.empty:
        return normalize_facts(pd.DataFrame(columns=list(FACT_COLUMNS)))
    frame["dt"] = frame["day"].astype(str)
    frame["positive"] = pd.to_numeric(frame["lesion_area_ratio"], errors="coerce").fillna(0) > 0
    frame["quality_flags"] = frame["quality_flags"].map(
        lambda value: (
            json.dumps(value, ensure_ascii=False) if isinstance(value, (list, dict)) else (value or "[]")
        )
    )
    return normalize_facts(frame)


def write_ods(facts: pd.DataFrame, out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    table = pa.Table.from_pandas(facts, preserve_index=False)
    partitioning = ds.partitioning(
        pa.schema([("dt", pa.string()), ("class_label", pa.string())]), flavor="hive"
    )
    ds.write_dataset(
        table,
        str(out_dir / "facts"),
        format="parquet",
        partitioning=partitioning,
        existing_data_behavior="delete_matching",
    )


def previous_rate(out_dir: Path, day: str | None) -> float | None:
    """读取昨日门禁结果作为漂移基线；首跑返回 None。"""
    if not day:
        return None
    path = out_dir / "_quality_gate.json"
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return float(payload.get("positive_rate"))
    except (ValueError, TypeError):
        return None


def main() -> int:
    parser = argparse.ArgumentParser(description="PG → ODS Parquet")
    parser.add_argument("--out", default=os.environ.get("ODS_DIR", "/opt/bidl/lake/ods"))
    parser.add_argument("--date", default=None, help="YYYY-MM-DD；缺省导出全量")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument(
        "--database-url",
        default=os.environ.get("BIDL_DATABASE_URL") or os.environ.get("DATABASE_URL"),
    )
    args = parser.parse_args()
    if not args.database_url:
        parser.error("需要 --database-url 或 BIDL_DATABASE_URL/DATABASE_URL")

    day = args.date or None
    out_dir = Path(args.out)
    facts = load_facts(args.database_url, day, args.limit)
    gate = validate_facts(facts, previous_rate(out_dir, day))
    write_ods(facts, out_dir)

    payload = {**gate, "dt": day, "rows": int(len(facts)), "positive_rate": _rate(facts)}
    (out_dir / "_quality_gate.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(payload, ensure_ascii=False))
    return 0


def _rate(facts: pd.DataFrame) -> float:
    if facts.empty:
        return 0.0
    return round(float(facts["positive"].sum()) / len(facts), 6)


if __name__ == "__main__":
    raise SystemExit(main())
