"""Load the committed Online Retail II daily demand artifact.

Stdlib only: gzip + csv. No pandas, no network, no database.

The artifact is a sparse event series with exactly three columns:
``date,stock_code,units``. Only days with positive net units are stored.
"""

from __future__ import annotations

import csv
import gzip
from dataclasses import dataclass
from datetime import date
from pathlib import Path

DEFAULT_PATH = Path(__file__).resolve().parent / "data" / "online_retail_ii_daily.csv.gz"
COLUMNS = ("date", "stock_code", "units")


@dataclass(frozen=True)
class DailyDemandRecord:
    """One day of net demand for one SKU."""

    day: date
    stock_code: str
    units: int


def load_daily_demand(path: Path | None = None) -> list[DailyDemandRecord]:
    """Read the gzip CSV and return records in file order (date, then SKU).

    ``path`` defaults to the committed artifact next to this module. Raises
    ``FileNotFoundError`` when the artifact is absent and ``ValueError`` when
    the header or a value is malformed.
    """
    source = Path(path) if path is not None else DEFAULT_PATH
    records: list[DailyDemandRecord] = []
    with gzip.open(source, "rt", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        if tuple(reader.fieldnames or ()) != COLUMNS:
            raise ValueError(f"unexpected columns: {reader.fieldnames!r} != {COLUMNS!r}")
        for line_no, row in enumerate(reader, start=2):
            try:
                day = date.fromisoformat(row["date"])
                units = int(row["units"])
            except (TypeError, ValueError) as exc:
                raise ValueError(f"malformed row at line {line_no}: {row!r}") from exc
            if units < 0:
                raise ValueError(f"negative units at line {line_no}: {units}")
            records.append(DailyDemandRecord(day=day, stock_code=row["stock_code"], units=units))
    return records


def summarise(records: list[DailyDemandRecord] | None = None) -> dict[str, object]:
    """Return the date range, SKU count, row count and total units.

    Loads the default artifact when ``records`` is omitted.
    """
    data = load_daily_demand() if records is None else records
    if not data:
        return {
            "date_min": None,
            "date_max": None,
            "days": 0,
            "sku_count": 0,
            "row_count": 0,
            "total_units": 0,
        }
    day_min = min(record.day for record in data)
    day_max = max(record.day for record in data)
    return {
        "date_min": day_min.isoformat(),
        "date_max": day_max.isoformat(),
        "days": (day_max - day_min).days + 1,
        "sku_count": len({record.stock_code for record in data}),
        "row_count": len(data),
        "total_units": sum(record.units for record in data),
    }


__all__ = ["COLUMNS", "DEFAULT_PATH", "DailyDemandRecord", "load_daily_demand", "summarise"]
