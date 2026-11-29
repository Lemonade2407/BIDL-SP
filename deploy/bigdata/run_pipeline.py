"""S0 作业链的本地编排（Spark 主线），等价于 Airflow DAG。

链路：ODS 生成/导出 → 质量门禁 → Spark/Iceberg DWD+DWS → ClickHouse → 运行台账。

用法（仓库根目录）：
    python deploy/bigdata/run_pipeline.py                      # 合成 10 万行 + 跑昨天
    python deploy/bigdata/run_pipeline.py --rows 1000000       # 规模验证
    python deploy/bigdata/run_pipeline.py --from-database      # 从业务库导出真实结果
    python deploy/bigdata/run_pipeline.py --skip-generate      # 复用已有 ODS，只跑计算

前置：docker compose --profile bigdata up -d 已启动
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import urllib.parse
import urllib.request
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

COMPOSE = ["docker", "compose", "--env-file", "deploy/.env", "-f", "deploy/docker-compose.yml"]
GATE_FILE = ROOT / ".runtime" / "lake" / "ods" / "_quality_gate.json"
GATE = (
    "import json,sys;"
    "p=json.load(open('/opt/bidl/lake/ods/_quality_gate.json'));"
    "print(json.dumps(p,ensure_ascii=False));"
    "sys.exit(0 if p['status']=='PASS' else 2)"
)


def compose(*args: str) -> list[str]:
    return COMPOSE + list(args)


def run(cmd: list[str]) -> None:
    print("$ " + " ".join(cmd), flush=True)
    code = subprocess.run(cmd, cwd=ROOT).returncode
    if code != 0:
        raise SystemExit(f"步骤失败（exit {code}）：{cmd[-1]}")


def execute(args, day: str) -> int:
    if args.skip_generate:
        print("跳过 ODS 生成，复用现有分区", flush=True)
    elif args.from_database:
        run(
            compose(
                "exec",
                "-T",
                "spark-master",
                "python3",
                "/opt/bidl/algo/jobs/export_parquet.py",
                "--date",
                day,
                "--out",
                "/opt/bidl/lake/ods",
            )
        )
    else:
        run(
            compose(
                "exec",
                "-T",
                "spark-master",
                "python3",
                "/opt/bidl/algo/jobs/gen_synth.py",
                "--rows",
                str(args.rows),
                "--days",
                "14",
                "--start",
                day,
                "--out",
                "/opt/bidl/lake/ods",
            )
        )

    run(compose("exec", "-T", "spark-master", "python3", "-c", GATE))

    run(
        compose(
            "exec",
            "-T",
            "spark-master",
            "/opt/spark/bin/spark-submit",
            "--master",
            "spark://spark-master:7077",
            "--deploy-mode",
            "client",
            "--conf",
            "spark.driver.host=spark-master",
            "--conf",
            "spark.driver.bindAddress=0.0.0.0",
            "--driver-memory",
            "768m",
            "--conf",
            "spark.executor.memory=2g",
            "--conf",
            "spark.executor.cores=2",
            "/opt/bidl/algo/jobs/spark_dws.py",
            "--dt",
            day,
            "--input",
            "file:///opt/bidl/lake/ods/facts",
            "--dws-export",
            "file:///opt/bidl/lake/dws",
            "--ui-dir",
            "file:///opt/bidl/lake/spark-ui",
        )
    )

    run(
        compose(
            "exec",
            "-T",
            "spark-master",
            "python3",
            "/opt/bidl/algo/jobs/publish_clickhouse.py",
            "--date",
            day,
            "--parquet",
            "/opt/bidl/lake/dws",
            "--url",
            "http://clickhouse:8123",
        )
    )

    if args.maintain:
        run(
            compose(
                "exec",
                "-T",
                "spark-master",
                "/opt/spark/bin/spark-submit",
                "--master",
                "spark://spark-master:7077",
                "--deploy-mode",
                "client",
                "--conf",
                "spark.driver.host=spark-master",
                "--driver-memory",
                "768m",
                "--conf",
                "spark.executor.memory=2g",
                "--conf",
                "spark.executor.cores=2",
                "/opt/bidl/algo/jobs/maintain_iceberg.py",
                "--warehouse",
                "file:///opt/bidl/lake/warehouse",
            )
        )

    query = (
        "SELECT dt, class_label, sum(n_images) AS n, round(sum(n_positive)/sum(n_images),4) AS rate "
        "FROM bidlsp_dws.screening_daily "
        f"WHERE dt = '{day}' GROUP BY dt, class_label ORDER BY class_label FORMAT TSV"
    )
    target = "http://127.0.0.1:8123/?" + urllib.parse.urlencode({"query": query})
    with urllib.request.urlopen(target, timeout=15) as response:  # noqa: S310 - 本机 ClickHouse
        print("---- ClickHouse 校验 ----")
        print(response.read().decode("utf-8", errors="replace"))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="S0 作业链本地编排（Spark）")
    parser.add_argument("--date", default=None, help="YYYY-MM-DD，缺省昨天")
    parser.add_argument("--rows", type=int, default=100_000, help="合成行数")
    parser.add_argument("--from-database", action="store_true", help="从业务库导出而非合成")
    parser.add_argument("--skip-generate", action="store_true", help="复用已有 ODS，只跑计算")
    parser.add_argument("--maintain", action="store_true", help="追加 Iceberg 小文件合并与快照过期")
    args = parser.parse_args()
    day = args.date or (date.today() - timedelta(days=1)).isoformat()

    from algo.jobs.job_run import JobRun

    with JobRun(
        "bidlsp_daily",
        "spark",
        day,
        ["ods.facts"],
        ["dwd.inference_fact", "dws.screening_daily", "clickhouse.bidlsp_dws.screening_daily"],
    ) as job:
        code = execute(args, day)
        if GATE_FILE.exists():
            try:
                job.rows = int(json.loads(GATE_FILE.read_text(encoding="utf-8")).get("rows", 0))
            except (ValueError, TypeError):
                job.rows = 0

    ui_src = ROOT / ".runtime" / "lake" / "spark-ui"
    if ui_src.exists():
        dst = ROOT / "docs" / "evidence" / "spark-ui"
        dst.mkdir(parents=True, exist_ok=True)
        for item in ui_src.iterdir():
            if item.is_file():
                shutil.copy2(item, dst / item.name)
        print(f"Spark UI 证据已归档：{dst.relative_to(ROOT)}", flush=True)
    print(json.dumps({"status": "ok", "dt": day}, ensure_ascii=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
