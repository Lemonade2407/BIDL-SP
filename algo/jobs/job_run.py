"""作业运行记录：最小可用的血缘与运行台账，写入 ClickHouse。

每次运行写入一行：job / engine / dt / 输入表 / 输出表 / 行数 / 耗时 / 状态，
前端或 SQL 都能据此画出"表 → 作业 → 表"的关系。
"""

from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone

URL = os.environ.get("CLICKHOUSE_URL", "http://127.0.0.1:8123")
TABLE = "bidlsp_dws.job_run"
DDL = f"""
CREATE TABLE IF NOT EXISTS {TABLE}
(
    run_id        String,
    job           LowCardinality(String),
    engine        LowCardinality(String),
    status        LowCardinality(String),
    dt            String,
    started_at    DateTime64(3),
    finished_at   DateTime64(3),
    elapsed_ms    UInt32,
    input_tables  Array(String),
    output_tables Array(String),
    rows          UInt64,
    detail        String
)
ENGINE = MergeTree
ORDER BY (job, started_at)
"""


def _post(query: str, body: str = "") -> str:
    target = f"{URL}/?{urllib.parse.urlencode({'query': query})}"
    request = urllib.request.Request(target, data=body.encode("utf-8"), method="POST")
    with urllib.request.urlopen(request, timeout=15) as response:  # noqa: S310 - 内网 ClickHouse
        return response.read().decode("utf-8", errors="replace")


def ensure_table() -> None:
    try:
        _post(DDL)
    except OSError:
        pass


class JobRun:
    """with JobRun("bidlsp_daily", "spark", day, [...], [...]) as run: run.rows = 1000000"""

    def __init__(self, job: str, engine: str, dt: str, inputs: list[str], outputs: list[str]):
        self.run_id = uuid.uuid4().hex[:16]
        self.job = job
        self.engine = engine
        self.dt = dt
        self.inputs = inputs
        self.outputs = outputs
        self.rows = 0
        self.detail = ""
        self.started = datetime.now(timezone.utc)

    def __enter__(self) -> "JobRun":
        ensure_table()
        return self

    def finish(self, status: str) -> None:
        finished = datetime.now(timezone.utc)
        row = {
            "run_id": self.run_id,
            "job": self.job,
            "engine": self.engine,
            "status": status,
            "dt": self.dt,
            "started_at": self.started.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
            "finished_at": finished.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
            "elapsed_ms": int((finished - self.started).total_seconds() * 1000),
            "input_tables": self.inputs,
            "output_tables": self.outputs,
            "rows": int(self.rows),
            "detail": self.detail,
        }
        try:
            _post(f"INSERT INTO {TABLE} FORMAT JSONEachRow", json.dumps(row, ensure_ascii=False))
        except OSError as exc:  # 台账失败不阻断作业
            print(f"job_run 记录失败：{exc}")

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.finish("success" if exc_type is None else "failed")
        return False
