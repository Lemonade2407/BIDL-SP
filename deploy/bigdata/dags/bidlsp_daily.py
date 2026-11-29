"""BIDL-SP 每日数据作业。

链路：PG → ODS Parquet → 质量门禁 → Spark/Iceberg DWD+DWS → ClickHouse。

手动触发（补数）：Airflow UI → bidlsp_daily → Trigger DAG w/ config →
{"logical_date": "2026-11-20T02:00:00+00:00"}，或 CLI：
    airflow dags trigger bidlsp_daily --exec-date 2026-11-20T02:00:00+00:00
"""

from __future__ import annotations

from datetime import datetime, timedelta

from airflow import DAG
from airflow.operators.bash import BashOperator

JOBS = "/opt/bidl/algo/jobs"
LAKE = "/opt/bidl/lake"
SPARK_MASTER = "spark://spark-master:7077"
CATALOG_URI = "http://iceberg-rest:8181"

default_args = {
    "owner": "bidlsp",
    "retries": 1,
    "retry_delay": timedelta(minutes=5),
}

with DAG(
    dag_id="bidlsp_daily",
    description="PG→ODS Parquet→DQ→Iceberg DWD/DWS→ClickHouse",
    schedule="0 2 * * *",
    start_date=datetime(2026, 11, 1),
    catchup=False,
    max_active_runs=1,
    default_args=default_args,
    tags=["bidlsp", "lakehouse"],
) as dag:
    export = BashOperator(
        task_id="export_ods_parquet",
        bash_command=f"python {JOBS}/export_parquet.py --date {{{{ ds }}}} --out {LAKE}/ods",
    )

    gate = BashOperator(
        task_id="dq_gate",
        bash_command=(
            'python -c "import json,sys;'
            f"p=json.load(open('{LAKE}/ods/_quality_gate.json'));"
            "print(json.dumps(p, ensure_ascii=False));"
            "sys.exit(0 if p['status']=='PASS' else 2)\""
        ),
    )

    build = BashOperator(
        task_id="build_dwd_dws",
        bash_command=(
            f"spark-submit --master {SPARK_MASTER} --deploy-mode client "
            f"--conf spark.sql.catalog.lake.uri={CATALOG_URI} "
            f"--conf spark.executor.memory=2g --conf spark.executor.cores=2 "
            f"{JOBS}/spark_dws.py --dt {{{{ ds }}}} "
            f"--input file://{LAKE}/ods/facts --dws-export file://{LAKE}/dws "
            f"--catalog-uri {CATALOG_URI}"
        ),
    )

    publish = BashOperator(
        task_id="publish_clickhouse",
        bash_command=f"python {JOBS}/publish_clickhouse.py --date {{{{ ds }}}} --parquet {LAKE}/dws",
    )

    export >> gate >> build >> publish
