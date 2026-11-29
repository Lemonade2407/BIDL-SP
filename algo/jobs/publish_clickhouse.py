"""把 DWS Parquet 发布到 ClickHouse（HTTP JSONEachRow）。

先按 dt 删除再插入，保证同一日重跑不重复；生产规模应改为 ReplacingMergeTree + 版本列。
"""

from __future__ import annotations

import argparse
import json
import re
import urllib.parse
import urllib.request
from pathlib import Path

import pandas as pd

from algo.jobs.transforms import DWS_COLUMNS

DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def read_dws(path: Path) -> pd.DataFrame:
    frame = pd.read_parquet(path)
    missing = [column for column in DWS_COLUMNS if column not in frame.columns]
    if missing:
        raise SystemExit(f"DWS 文件缺少列：{missing}")
    return frame[list(DWS_COLUMNS)]


def payload_rows(frame: pd.DataFrame) -> list[dict]:
    rows = []
    for record in frame.to_dict(orient="records"):
        rows.append(
            {
                "dt": str(record["dt"]),
                "model_version_id": str(record["model_version_id"]),
                "class_label": str(record["class_label"]),
                "n_images": int(record["n_images"]),
                "n_positive": int(record["n_positive"]),
                "positive_rate": float(record["positive_rate"]),
                "avg_area_ratio": float(record["avg_area_ratio"]),
                "p50_area_ratio": float(record["p50_area_ratio"]),
                "p95_elapsed_ms": float(record["p95_elapsed_ms"]),
                "n_quality_flagged": int(record["n_quality_flagged"]),
            }
        )
    return rows


def post(url: str, query: str, body: str = "") -> str:
    target = f"{url}/?{urllib.parse.urlencode({'query': query, 'mutations_sync': 1})}"
    request = urllib.request.Request(target, data=body.encode("utf-8"), method="POST")
    with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 - 固定内网地址
        return response.read().decode("utf-8", errors="replace")


def main() -> int:
    parser = argparse.ArgumentParser(description="DWS → ClickHouse")
    parser.add_argument("--parquet", default="/opt/bidl/lake/dws")
    parser.add_argument("--url", default="http://clickhouse:8123")
    parser.add_argument("--table", default="bidlsp_dws.screening_daily")
    parser.add_argument("--date", default=None, help="先删除该日再写入；缺省只插入")
    args = parser.parse_args()

    if args.date and not DATE_PATTERN.match(args.date):
        raise SystemExit("--date 必须为 YYYY-MM-DD")
    if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z_][A-Za-z0-9_]*$", args.table):
        raise SystemExit("--table 必须为 db.table 形式")

    frame = read_dws(Path(args.parquet))
    if args.date:
        frame = frame[frame["dt"].astype(str) == args.date]
    rows = payload_rows(frame)
    if not rows:
        print(json.dumps({"published": 0, "date": args.date}, ensure_ascii=False))
        return 0

    if args.date:
        post(args.url, f"ALTER TABLE {args.table} DELETE WHERE dt = '{args.date}'")
    body = "\n".join(json.dumps(row, ensure_ascii=False) for row in rows)
    post(args.url, f"INSERT INTO {args.table} FORMAT JSONEachRow", body)
    print(json.dumps({"published": len(rows), "date": args.date, "table": args.table}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
