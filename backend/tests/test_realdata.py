"""Tests for the committed Online Retail II daily demand artifact.

These skip gracefully when the artifact is absent, so CI never depends on it.
"""

import gzip
import re
from collections import Counter
from datetime import date
from pathlib import Path

import pytest

from evals.realdata import DEFAULT_PATH, load_daily_demand, summarise

ARTIFACT = DEFAULT_PATH
DATA_MD = Path(__file__).resolve().parents[1] / "evals" / "DATA.md"

DATE_MIN = date(2009, 12, 1)
DATE_MAX = date(2011, 12, 9)
DAYS = 739
SKU_COUNT = 150
ROW_COUNT = 110850

pytestmark = pytest.mark.skipif(
    not ARTIFACT.exists(), reason="online retail artifact not present"
)


def test_artifact_is_gzip() -> None:
    with ARTIFACT.open("rb") as handle:
        assert handle.read(2) == b"\x1f\x8b"


def test_artifact_has_exact_three_columns() -> None:
    with gzip.open(ARTIFACT, "rt", encoding="utf-8", newline="") as handle:
        assert handle.readline().strip() == "date,stock_code,units"


def test_records_have_iso_dates_and_non_negative_int_units() -> None:
    records = load_daily_demand()

    assert records
    for record in records:
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", record.day.isoformat())
        assert isinstance(record.units, int)
        assert record.units >= 0


def test_date_range_and_day_count() -> None:
    summary = summarise()

    assert summary["date_min"] == DATE_MIN.isoformat()
    assert summary["date_max"] == DATE_MAX.isoformat()
    assert summary["days"] == DAYS


def test_artifact_is_zero_filled_one_row_per_sku_per_day() -> None:
    per_sku = Counter(record.stock_code for record in load_daily_demand())

    assert len(per_sku) == SKU_COUNT
    assert set(per_sku.values()) == {DAYS}


def test_summary_matches_data_md() -> None:
    document = DATA_MD.read_text(encoding="utf-8")
    rows = int(re.search(r"\|\s*Rows\s*\|\s*(\d+)\s*\|", document).group(1))
    skus = int(re.search(r"\|\s*SKUs\s*\|\s*(\d+)\s*\|", document).group(1))
    summary = summarise()

    assert rows == ROW_COUNT
    assert skus == SKU_COUNT
    assert summary["row_count"] == rows
    assert summary["sku_count"] == skus


def test_loader_is_deterministic() -> None:
    assert load_daily_demand() == load_daily_demand()
