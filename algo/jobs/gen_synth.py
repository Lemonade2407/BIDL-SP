"""生成合成事实数据，用于在真实影像之外验证分区、规模与耗时。

只生成事实行（不生成图像），字段与 export_parquet 输出完全一致。

用法：
    python -m algo.jobs.gen_synth --rows 100000 --days 14 --out /opt/bidl/lake/ods
"""

from __future__ import annotations

import argparse
import json
import random
from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.dataset as ds

from algo.jobs.transforms import CLASS_LABELS, FACT_COLUMNS, normalize_facts, validate_facts

MODELS = ("s256rgb-seed0", "s256rgb-seed1", "s256rgb-seed2")
FLAGS = ("AREA_TOO_LARGE", "EMPTY_MASK", "LOW_CONFIDENCE")


def build_rows(rows: int, days: int, start: date, seed: int) -> pd.DataFrame:
    rng = random.Random(seed)
    records = []
    for index in range(rows):
        day = start - timedelta(days=index % days)
        label = CLASS_LABELS[index % len(CLASS_LABELS)]
        # 用不同步长错开类别与模型，避免两者完全相关导致 DWS 组合缺失。
        model = MODELS[(index // len(CLASS_LABELS)) % len(MODELS)]
        area = 0.0 if label == "normal" else round(rng.uniform(0.0005, 0.12), 6)
        flagged = [flag for flag in FLAGS if rng.random() < 0.04]
        records.append(
            {
                "dt": day.isoformat(),
                "image_id": f"syn-{index:08d}",
                "study_id": f"study-{index // 3:08d}",
                "class_label": label,
                "model_version_id": model,
                "positive": area > 0,
                "lesion_area_ratio": area,
                "prob_mean": round(rng.uniform(0.35, 0.95), 4),
                "elapsed_ms": rng.randint(180, 3200),
                "quality_flags": json.dumps(flagged),
            }
        )
    return normalize_facts(pd.DataFrame(records, columns=list(FACT_COLUMNS)))


def main() -> int:
    parser = argparse.ArgumentParser(description="合成 ODS 事实数据")
    parser.add_argument("--rows", type=int, default=100_000)
    parser.add_argument("--days", type=int, default=14)
    parser.add_argument("--start", default=None, help="起始日期 YYYY-MM-DD，缺省今天")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--out", default="/opt/bidl/lake/ods")
    args = parser.parse_args()

    start = date.fromisoformat(args.start) if args.start else date.today()
    frame = build_rows(args.rows, max(1, args.days), start, args.seed)
    target = Path(args.out) / "facts"
    target.mkdir(parents=True, exist_ok=True)
    ds.write_dataset(
        pa.Table.from_pandas(frame, preserve_index=False),
        str(target),
        format="parquet",
        partitioning=ds.partitioning(
            pa.schema([("dt", pa.string()), ("class_label", pa.string())]), flavor="hive"
        ),
        existing_data_behavior="delete_matching",
    )
    gate = validate_facts(frame)
    (Path(args.out) / "_quality_gate.json").write_text(
        json.dumps(
            {**gate, "dt": start.isoformat(), "rows": len(frame), "synthetic": True},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(
        json.dumps(
            {
                "rows": len(frame),
                "days": args.days,
                "out": str(target),
                "positive_rate": round(float(frame["positive"].mean()), 4),
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
