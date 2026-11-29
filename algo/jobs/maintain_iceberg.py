"""Iceberg 维护作业：小文件合并 + 过期快照（成本与保留策略）。

用法：
    spark-submit algo/jobs/maintain_iceberg.py --warehouse file:///opt/bidl/lake/warehouse \
        --tables dwd.inference_fact,dws.screening_daily --retain-last 1 --older-than-days 7

输出 JSON 摘要，供台账与演示引用。
"""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from algo.jobs.spark_dws import build_spark


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Iceberg 维护")
    parser.add_argument("--warehouse", default="file:///opt/bidl/lake/warehouse")
    parser.add_argument("--tables", default="dwd.inference_fact,dws.screening_daily")
    parser.add_argument("--retain-last", type=int, default=1, help="保留最近 N 个快照")
    parser.add_argument("--older-than-days", type=int, default=7, help="早于 N 天的快照过期")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    spark = build_spark(SimpleNamespace(warehouse=args.warehouse))
    cutoff = (datetime.now(timezone.utc) - timedelta(days=args.older_than_days)).strftime("%Y-%m-%d %H:%M:%S")
    summary = {}
    try:
        for name in [item.strip() for item in args.tables.split(",") if item.strip()]:
            table = f"lake.{name}"
            before = spark.sql(f"SELECT count(*) AS files FROM {table}.files").first()["files"]
            spark.sql(
                f"CALL lake.system.rewrite_data_files(table => '{name}', "
                "options => map('min-input-files', '2', 'target-file-size-bytes', '134217728'))"
            )
            after = spark.sql(f"SELECT count(*) AS files FROM {table}.files").first()["files"]
            snapshots = spark.sql(f"SELECT count(*) AS n FROM {table}.snapshots").first()["n"]
            spark.sql(
                f"CALL lake.system.expire_snapshots(table => '{name}', "
                f"older_than => TIMESTAMP '{cutoff}', retain_last => {args.retain_last})"
            )
            kept = spark.sql(f"SELECT count(*) AS n FROM {table}.snapshots").first()["n"]
            summary[name] = {
                "files_before": int(before),
                "files_after": int(after),
                "snapshots_before": int(snapshots),
                "snapshots_after": int(kept),
            }
        print(json.dumps({"status": "ok", "cutoff": cutoff, "tables": summary}, ensure_ascii=False))
        return 0
    finally:
        spark.stop()


if __name__ == "__main__":
    raise SystemExit(main())
