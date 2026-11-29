"""Spark 作业：ODS Parquet → 质量门禁 → Iceberg DWD/DWS。

用法（client 模式，driver 在 Airflow 容器，executor 在 spark-worker）：
    spark-submit --master spark://spark-master:7077 \
        algo/jobs/spark_dws.py --dt 2026-11-23 \
        --input file:///opt/bidl/lake/ods/facts \
        --dws-export file:///opt/bidl/lake/dws

- 门禁 FAIL 时退出码 2，不写任何表。
- 幂等：overwritePartitions()，只覆盖本次命中的 dt 分区。
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

FACT_SCHEMA = """
dt string,
image_id string,
study_id string,
class_label string,
model_version_id string,
positive boolean,
lesion_area_ratio double,
prob_mean double,
elapsed_ms bigint,
quality_flags string
"""

DWS_SCHEMA = """
dt string,
model_version_id string,
class_label string,
n_images bigint,
n_positive bigint,
positive_rate double,
avg_area_ratio double,
p50_area_ratio double,
p95_elapsed_ms double,
n_quality_flagged bigint
"""


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Spark DWD/DWS → Iceberg")
    parser.add_argument("--input", required=True, help="ODS facts 目录（file:// 或 s3a://）")
    parser.add_argument("--dt", default=None, help="只处理某一天；缺省处理目录内全部")
    parser.add_argument(
        "--catalog-uri", default=None, help="REST catalog 地址（当前使用 hadoop catalog，保留参数以便切换）"
    )
    parser.add_argument("--warehouse", default="file:///opt/bidl/lake/warehouse")
    parser.add_argument("--s3-endpoint", default=None, help="切回 S3 时使用")
    parser.add_argument("--dws-export", default=None, help="可选：把 DWS 结果另存为 Parquet")
    parser.add_argument(
        "--ui-dir", default=None, help="可选：把 Spark UI 的 application/stage JSON 落盘作为证据"
    )
    parser.add_argument("--previous-positive-rate", type=float, default=None)
    return parser.parse_args(argv)


def build_spark(args):
    from pyspark.sql import SparkSession

    return (
        SparkSession.builder.appName("bidlsp_dws")
        .config("spark.sql.extensions", "org.apache.iceberg.spark.extensions.IcebergSparkSessionExtensions")
        .config("spark.sql.catalog.lake", "org.apache.iceberg.spark.SparkCatalog")
        .config("spark.sql.catalog.lake.type", "hadoop")
        .config("spark.sql.catalog.lake.warehouse", args.warehouse)
        .config("spark.sql.catalog.lake.io-impl", "org.apache.iceberg.hadoop.HadoopFileIO")
        .config("spark.sql.defaultCatalog", "lake")
        .config("spark.sql.shuffle.partitions", "8")
        .getOrCreate()
    )


def read_facts(spark, path, day):
    """从 facts 根目录读，分区列 dt 由 hive 目录推断；直接读 dt=xxx 子目录会丢分区列。"""
    from pyspark.sql import functions as F

    frame = spark.read.schema(FACT_SCHEMA).parquet(path)
    return frame.filter(F.col("dt") == day) if day else frame


def collect_stats(facts) -> dict:
    from pyspark.sql import functions as F

    row = (
        facts.agg(
            F.count(F.lit(1)).alias("rows"),
            F.sum(F.when(~F.col("class_label").isin("benign", "malignant", "normal"), 1).otherwise(0)).alias(
                "unknown_class"
            ),
            F.sum(
                F.when((F.col("lesion_area_ratio") < 0) | (F.col("lesion_area_ratio") > 1), 1).otherwise(0)
            ).alias("invalid_area"),
            F.sum(F.when(F.col("elapsed_ms") < 0, 1).otherwise(0)).alias("invalid_elapsed"),
            F.sum(F.when(F.col("positive"), 1).otherwise(0)).alias("positives"),
        )
        .first()
        .asDict()
    )
    rows = int(row["rows"] or 0)
    # 多列 COUNT(DISTINCT) 在 Spark SQL 中语义不可靠，改用 distinct().count() 明确表达主键。
    distinct_keys = facts.select("dt", "image_id", "model_version_id").distinct().count() if rows else 0
    return {
        "rows": rows,
        "unknown_class": int(row["unknown_class"] or 0),
        "invalid_area": int(row["invalid_area"] or 0),
        "invalid_elapsed": int(row["invalid_elapsed"] or 0),
        "duplicate_keys": rows - int(distinct_keys),
        "positive_rate": (int(row["positives"] or 0) / rows) if rows else 0.0,
    }


def build_dws(facts):
    from pyspark.sql import functions as F

    flagged = F.size(F.from_json("quality_flags", "array<string>")) > 0
    return (
        facts.groupBy("dt", "model_version_id", "class_label")
        .agg(
            F.count(F.lit(1)).alias("n_images"),
            F.sum(F.when(F.col("positive"), 1).otherwise(0)).alias("n_positive"),
            F.avg("lesion_area_ratio").alias("avg_area_ratio"),
            F.expr("percentile_approx(lesion_area_ratio, 0.5)").alias("p50_area_ratio"),
            F.expr("percentile_approx(elapsed_ms, 0.95)").alias("p95_elapsed_ms"),
            F.sum(F.when(flagged, 1).otherwise(0)).alias("n_quality_flagged"),
        )
        .withColumn("positive_rate", F.col("n_positive") / F.col("n_images"))
        .select(
            "dt",
            "model_version_id",
            "class_label",
            "n_images",
            "n_positive",
            F.round("positive_rate", 6).alias("positive_rate"),
            F.round("avg_area_ratio", 6).alias("avg_area_ratio"),
            F.round("p50_area_ratio", 6).alias("p50_area_ratio"),
            F.round("p95_elapsed_ms", 2).alias("p95_elapsed_ms"),
            "n_quality_flagged",
        )
    )


def capture_ui(ui_dir: str) -> dict:
    """把 driver 的 Spark UI REST 数据落盘，作为"分布式执行"的可核查证据。"""
    base = Path(ui_dir.replace("file://", ""))
    base.mkdir(parents=True, exist_ok=True)

    def get(path: str):
        with urllib.request.urlopen(f"http://localhost:4040{path}", timeout=5) as response:  # noqa: S310
            return json.loads(response.read().decode("utf-8"))

    written = {}
    apps = get("/api/v1/applications")
    if apps:
        app_id = apps[0]["id"]
        for name, path in (
            ("application", f"/api/v1/applications/{app_id}"),
            ("stages", f"/api/v1/applications/{app_id}/stages"),
            ("executors", f"/api/v1/applications/{app_id}/executors"),
        ):
            data = get(path)
            (base / f"{name}.json").write_text(
                json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            written[name] = len(data) if isinstance(data, list) else 1
    (base / "captured_at.txt").write_text(datetime.now(timezone.utc).isoformat(), encoding="utf-8")
    print(json.dumps({"stage": "ui_capture", **written}, ensure_ascii=False))
    return written


def main(argv=None) -> int:
    from algo.jobs.transforms import evaluate_stats, gate_payload

    args = parse_args(argv)
    spark = build_spark(args)
    try:
        facts = read_facts(spark, args.input, args.dt).cache()
        stats = collect_stats(facts)
        gate = gate_payload(evaluate_stats(stats, args.previous_positive_rate))
        print(json.dumps({"stage": "gate", **gate}, ensure_ascii=False))
        if gate["status"] == "FAIL":
            print("质量门禁未通过，终止作业", file=sys.stderr)
            return 2

        spark.sql("CREATE NAMESPACE IF NOT EXISTS lake.dwd")
        spark.sql("CREATE NAMESPACE IF NOT EXISTS lake.dws")
        spark.sql(
            f"CREATE TABLE IF NOT EXISTS lake.dwd.inference_fact ({FACT_SCHEMA}) USING iceberg PARTITIONED BY (dt, class_label)"
        )
        spark.sql(
            f"CREATE TABLE IF NOT EXISTS lake.dws.screening_daily ({DWS_SCHEMA}) USING iceberg PARTITIONED BY (dt)"
        )

        facts.writeTo("lake.dwd.inference_fact").overwritePartitions()
        dws = build_dws(facts).cache()
        dws.writeTo("lake.dws.screening_daily").overwritePartitions()
        rows = dws.count()
        print(json.dumps({"stage": "write", "dwd_rows": stats["rows"], "dws_rows": rows}, ensure_ascii=False))

        if args.dws_export:
            dws.write.mode("overwrite").parquet(args.dws_export)
        if args.ui_dir:
            capture_ui(args.ui_dir)
        return 0
    finally:
        spark.stop()


if __name__ == "__main__":
    raise SystemExit(main())
