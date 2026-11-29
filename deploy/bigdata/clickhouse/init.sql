-- DWS 指标表：每日 × 模型版本 × 类别
-- 演示规模下用 MergeTree + 先删后插保证幂等；生产建议 ReplacingMergeTree(inserted_at)。
CREATE DATABASE IF NOT EXISTS bidlsp_dws;

CREATE TABLE IF NOT EXISTS bidlsp_dws.screening_daily
(
    dt                Date,
    model_version_id  String,
    class_label       LowCardinality(String),
    n_images          UInt32,
    n_positive        UInt32,
    positive_rate     Float64,
    avg_area_ratio    Float64,
    p50_area_ratio    Float64,
    p95_elapsed_ms    Float64,
    n_quality_flagged UInt32,
    inserted_at       DateTime DEFAULT now()
)
ENGINE = MergeTree
PARTITION BY toYYYYMM(dt)
ORDER BY (dt, model_version_id, class_label);

-- 作业运行台账：血缘与成本的最小实现（job → 输入表 → 输出表）
CREATE TABLE IF NOT EXISTS bidlsp_dws.job_run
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
ORDER BY (job, started_at);

-- 演示用只读账号可后续追加；默认沿用 default 用户并仅绑定 127.0.0.1。
