from __future__ import annotations

import json

import pandas as pd

from algo.jobs.gen_synth import build_rows
from algo.jobs.publish_clickhouse import payload_rows
from algo.jobs.transforms import (
    DWS_COLUMNS,
    FACT_COLUMNS,
    build_screening_daily,
    evaluate_stats,
    fact_stats,
    gate_payload,
    normalize_facts,
    validate_facts,
)


def facts(rows: list[dict]) -> pd.DataFrame:
    return normalize_facts(pd.DataFrame(rows, columns=list(FACT_COLUMNS)))


def row(**overrides) -> dict:
    base = {
        "dt": "2026-11-23",
        "image_id": "img-1",
        "study_id": "study-1",
        "class_label": "benign",
        "model_version_id": "mv-1",
        "positive": True,
        "lesion_area_ratio": 0.05,
        "prob_mean": 0.8,
        "elapsed_ms": 900,
        "quality_flags": "[]",
    }
    base.update(overrides)
    return base


def test_gate_passes_on_clean_facts():
    payload = validate_facts(
        facts([row(), row(image_id="img-2", class_label="normal", positive=False, lesion_area_ratio=0.0)])
    )
    assert payload["status"] == "PASS"
    assert {item["name"] for item in payload["checks"]} >= {"rows_present", "keys_unique", "area_in_range"}
    assert all(item["status"] == "PASS" for item in payload["checks"])


def test_gate_blocks_invalid_area_and_duplicate_keys():
    dirty = facts(
        [
            row(lesion_area_ratio=1.4),
            row(),  # 与第一行主键重复
            row(image_id="img-3", class_label="unknown"),
            row(image_id="img-4", elapsed_ms=-5),
        ]
    )
    payload = validate_facts(dirty)
    failed = {item["name"] for item in payload["checks"] if item["status"] == "FAIL"}
    assert payload["status"] == "FAIL"
    assert failed == {"area_in_range", "keys_unique", "class_label_valid", "elapsed_in_range"}


def test_gate_blocks_empty_input():
    payload = validate_facts(facts([]))
    assert payload["status"] == "FAIL"
    assert "rows_present" in {item["name"] for item in payload["checks"]}


def test_positive_rate_drift_is_warning_not_blocker():
    checks = gate_payload(
        # rows=10, positive_rate=0.9 相对基线 0.2 漂移 0.7
        evaluate_stats(
            {
                "rows": 10,
                "unknown_class": 0,
                "invalid_area": 0,
                "invalid_elapsed": 0,
                "duplicate_keys": 0,
                "positive_rate": 0.9,
            },
            previous_positive_rate=0.2,
        )
    )
    drift = next(item for item in checks["checks"] if item["name"] == "positive_rate_drift")
    assert drift["status"] == "WARN"
    assert checks["status"] == "PASS"


def test_fact_stats_reports_duplicates():
    stats = fact_stats(facts([row(), row()]))
    assert stats["rows"] == 2 and stats["duplicate_keys"] == 1


def test_build_screening_daily_matches_manual_math():
    data = facts(
        [
            row(
                image_id="a",
                positive=True,
                lesion_area_ratio=0.02,
                elapsed_ms=100,
                quality_flags='["EMPTY_MASK"]',
            ),
            row(image_id="b", positive=True, lesion_area_ratio=0.04, elapsed_ms=300),
            row(image_id="c", positive=False, lesion_area_ratio=0.0, elapsed_ms=500, class_label="normal"),
            row(image_id="d", dt="2026-11-22", positive=True, lesion_area_ratio=0.01, elapsed_ms=200),
        ]
    )
    dws = build_screening_daily(data)
    assert list(dws.columns) == list(DWS_COLUMNS)
    benign = dws[(dws["dt"] == "2026-11-23") & (dws["class_label"] == "benign")].iloc[0]
    assert benign["n_images"] == 2
    assert benign["n_positive"] == 2
    assert benign["positive_rate"] == 1.0
    assert benign["avg_area_ratio"] == 0.03
    assert benign["n_quality_flagged"] == 1
    normal = dws[(dws["dt"] == "2026-11-23") & (dws["class_label"] == "normal")].iloc[0]
    assert normal["n_positive"] == 0 and normal["positive_rate"] == 0.0


def test_clickhouse_payload_has_stable_types():
    dws = build_screening_daily(facts([row()]))
    rows = payload_rows(dws)
    assert rows and set(rows[0]) == set(DWS_COLUMNS)
    assert isinstance(rows[0]["n_images"], int) and isinstance(rows[0]["positive_rate"], float)


def test_synthetic_rows_are_partition_ready():
    frame = build_rows(30, 3, pd.Timestamp("2026-11-23").date(), seed=7)
    assert len(frame) == 30
    assert list(frame.columns) == list(FACT_COLUMNS)
    assert frame["dt"].nunique() == 3
    assert set(frame["class_label"]) <= {"benign", "malignant", "normal"}
    assert json.loads(frame["quality_flags"].iloc[0]) is not None
