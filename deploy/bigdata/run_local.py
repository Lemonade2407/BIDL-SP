"""S1 备份线：不依赖 Spark 的单机湖仓执行（DuckDB/Pandas + Parquet）。

与 Spark 线共用同一份 ODS Parquet、DWS 口径（algo.jobs.transforms）和 ClickHouse 表，
用于 Spark 不可用时顶替计算引擎，或作为结果交叉校验。

用法（仓库根目录）：
    python deploy/bigdata/run_local.py --rows 100000 --date 2026-11-24
    python deploy/bigdata/run_local.py --date 2026-11-24 --skip-generate   # 复用已有 ODS

前置：
- 数据面目录以 bind mount 暴露到宿主：compose 中 lake-data 指向 .runtime/lake
- ClickHouse 端口 127.0.0.1:8123 已发布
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

import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

LAKE = ROOT / ".runtime" / "lake"
ODS = LAKE / "ods"
DWS = LAKE / "dws"


def step(name: str) -> None:
    print(f"\n==> {name}", flush=True)


def generate(rows: int, day: str) -> None:
    step(f"生成合成事实（{rows} 行，截至 {day}）")
    code = subprocess.run(
        [
            sys.executable,
            "-m",
            "algo.jobs.gen_synth",
            "--rows",
            str(rows),
            "--days",
            "14",
            "--start",
            day,
            "--out",
            str(ODS),
        ],
        cwd=ROOT,
    ).returncode
    if code != 0:
        raise SystemExit("合成数据失败")


def gate() -> dict:
    step("质量门禁")
    payload = json.loads((ODS / "_quality_gate.json").read_text(encoding="utf-8"))
    print(json.dumps(payload, ensure_ascii=False))
    if payload.get("status") != "PASS":
        raise SystemExit("门禁未通过，终止下游")
    return payload


def build_dws(day: str) -> int:
    step("Pandas 计算 DWS（与 Spark 作业同一口径）")
    from algo.jobs.transforms import build_screening_daily

    facts = pd.read_parquet(ODS / "facts")
    facts = facts[facts["dt"].astype(str) == day]
    if facts.empty:
        raise SystemExit(f"{day} 没有 ODS 事实数据")
    dws = build_screening_daily(facts)
    # 覆盖写：先清空目录，避免与 Spark 遗留的 part 文件同时被发布，导致同一天重复计数。
    if DWS.exists():
        shutil.rmtree(DWS)
    DWS.mkdir(parents=True, exist_ok=True)
    target = DWS / "part-000.parquet"
    dws.to_parquet(target, index=False)
    (DWS / "_SUCCESS").write_text("", encoding="utf-8")
    print(dws.to_string(index=False))
    return len(dws)


def publish(day: str) -> None:
    step("发布到 ClickHouse")
    code = subprocess.run(
        [
            sys.executable,
            "-m",
            "algo.jobs.publish_clickhouse",
            "--date",
            day,
            "--parquet",
            str(DWS),
            "--url",
            "http://127.0.0.1:8123",
        ],
        cwd=ROOT,
    ).returncode
    if code != 0:
        raise SystemExit("ClickHouse 发布失败")


def verify(day: str) -> None:
    step("ClickHouse 校验")
    query = (
        "SELECT dt, class_label, sum(n_images) AS n, round(sum(n_positive)/sum(n_images),4) AS rate "
        "FROM bidlsp_dws.screening_daily "
        f"WHERE dt = '{day}' GROUP BY dt, class_label ORDER BY class_label FORMAT TSV"
    )
    target = "http://127.0.0.1:8123/?" + urllib.parse.urlencode({"query": query})
    with urllib.request.urlopen(target, timeout=15) as response:  # noqa: S310 - 本机 ClickHouse
        print(response.read().decode("utf-8", errors="replace"))


def main() -> int:
    parser = argparse.ArgumentParser(description="S1 单机湖仓执行（无需 Spark）")
    parser.add_argument("--date", default=None, help="YYYY-MM-DD，缺省昨天")
    parser.add_argument("--rows", type=int, default=100_000)
    parser.add_argument("--skip-generate", action="store_true", help="复用已有 ODS，不重新生成")
    args = parser.parse_args()

    day = args.date or (date.today() - timedelta(days=1)).isoformat()
    from algo.jobs.job_run import JobRun

    with JobRun(
        "bidlsp_daily_local",
        "pandas",
        day,
        ["ods.facts"],
        ["dws.screening_daily", "clickhouse.bidlsp_dws.screening_daily"],
    ) as run:
        if not args.skip_generate:
            generate(args.rows, day)
        payload = gate()
        run.rows = int(payload.get("rows", 0))
        count = build_dws(day)
        run.detail = f"dws_rows={count}"
        publish(day)
        verify(day)
    print(json.dumps({"status": "ok", "engine": "pandas", "dt": day, "dws_rows": count}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
