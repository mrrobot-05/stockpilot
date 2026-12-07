"""Prepare a compact daily-demand artifact from the UCI Online Retail II dataset.

This script downloads the public dataset, extracts it in a temporary working
directory, cleans and aggregates it, and writes one small gzip CSV into the
repository. Raw data (the zip and the xlsx) never touches the repo.

Source
------
Chen, D. (2012). Online Retail II [Dataset]. UCI Machine Learning Repository.
https://doi.org/10.24432/C5CG6D -- licensed CC BY 4.0.

Cleaning rules (documented, applied in this order)
--------------------------------------------------
1. Read both sheets (``Year 2009-2010`` and ``Year 2010-2011``) with
   ``openpyxl`` in read-only mode. The sheets overlap on 2010-12-01..2010-12-09;
   for those nine days the earlier sheet's rows are skipped so nothing is
   double counted (the later sheet is the corrected extraction).
2. Drop rows with a missing StockCode or one that is not a product code.
   A product code is five digits optionally followed by a letter suffix
   (``^\\d{5}[A-Za-z]*$``). This keeps real SKUs such as ``85123A`` and drops
   non-product rows such as ``POST``, ``DOT``, ``M``, ``BANK CHARGES`` and the
   gift-voucher codes.
3. Drop rows with a missing or non-positive UnitPrice.
4. Scope to 2009-12-01 .. 2011-12-09 inclusive.
5. Net cancellations instead of dropping them. An Invoice starting with ``C``
   is a cancellation: its quantity is treated as ``-abs(qty)`` and summed with
   sales for the same ``(date, StockCode)``. If a netted daily figure is
   negative it is clamped to 0 and counted.
6. Aggregate net units per ``(date, StockCode)`` and keep the top ``--top``
   SKUs by total net units, but only SKUs with a sale in both years
   (year 1: <= 2010-11-30, year 2: >= 2010-12-01), so the holdout is not full
   of products that did not exist during training.
7. Zero-fill: every kept SKU gets a row for every date in the range, with
   ``units = 0`` on days without sales. The series is daily, so a missing date
   means zero demand, not a gap.

The script is idempotent: it reuses a cached download when its SHA256 matches,
and always rewrites the output deterministically (sorted rows, ``mtime=0``).

Usage
-----
    python -m scripts.prepare_online_retail
    python -m scripts.prepare_online_retail --top 150 --out evals/data/online_retail_ii_daily.csv.gz
"""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import io
import re
import statistics
import sys
import tempfile
import urllib.request
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

DATASET_URL = "https://archive.ics.uci.edu/static/public/502/online+retail+ii.zip"
ZIP_SHA256 = "572e36277c2390fbfde10664750731e0a86f55e33470d91919085f0408e67bfb"
ZIP_NAME = "online_retail_ii.zip"
XLSX_NAME = "online_retail_II.xlsx"
SHEETS = ("Year 2009-2010", "Year 2010-2011")  # earlier first; later sheet wins the overlap

DATE_MIN = date(2009, 12, 1)
DATE_MAX = date(2011, 12, 9)
OVERLAP_MIN = date(2010, 12, 1)
OVERLAP_MAX = date(2010, 12, 9)
YEAR_SPLIT = date(2010, 12, 1)  # year 1: < split, year 2: >= split

STOCK_CODE_RE = re.compile(r"^\d{5}[A-Za-z]*$")
TARGET_MAX_BYTES = 2 * 1024 * 1024  # 2 MB


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _download(workdir: Path) -> Path:
    """Return the dataset zip, downloading it once into the temp workdir."""
    zip_path = workdir / ZIP_NAME
    if zip_path.exists() and _sha256(zip_path) == ZIP_SHA256:
        print(f"reusing cached download: {zip_path}")
        return zip_path
    print(f"downloading {DATASET_URL}")
    with urllib.request.urlopen(DATASET_URL, timeout=120) as response:
        payload = response.read()
    zip_path.write_bytes(payload)
    actual = _sha256(zip_path)
    if actual != ZIP_SHA256:
        raise SystemExit(f"unexpected zip SHA256: {actual} != {ZIP_SHA256}")
    return zip_path


def _extract(zip_path: Path, workdir: Path) -> Path:
    """Extract the xlsx into the temp workdir (idempotent)."""
    import zipfile

    xlsx_path = workdir / XLSX_NAME
    if xlsx_path.exists():
        return xlsx_path
    with zipfile.ZipFile(zip_path) as archive:
        archive.extract(XLSX_NAME, workdir)
    return xlsx_path


def _clean_and_aggregate(xlsx_path: Path) -> tuple[dict[tuple[date, str], int], Counter[str]]:
    """Return net daily units per (date, SKU) plus cleaning counters."""
    import openpyxl

    stats: Counter[str] = Counter()
    daily: dict[tuple[date, str], int] = defaultdict(int)

    workbook = openpyxl.load_workbook(xlsx_path, read_only=True)
    try:
        for sheet_index, sheet_name in enumerate(SHEETS):
            sheet = workbook[sheet_name]
            for row in sheet.iter_rows(min_row=2, values_only=True):
                invoice, stock, _desc, qty, stamp, price, _customer, _country = row
                if stamp is None:
                    stats["rows_missing_date"] += 1
                    continue
                day = stamp.date() if isinstance(stamp, datetime) else stamp
                stats["rows_read"] += 1

                # Overlap: keep only the later sheet for 2010-12-01..2010-12-09.
                if sheet_index == 0 and OVERLAP_MIN <= day <= OVERLAP_MAX:
                    stats["overlap_rows_skipped"] += 1
                    continue

                if stock is None or str(stock).strip() == "":
                    stats["dropped_missing_stock"] += 1
                    continue
                stock_code = str(stock).strip()
                if not STOCK_CODE_RE.match(stock_code):
                    stats["dropped_non_product_stock"] += 1
                    continue

                if price is None or float(price) <= 0:
                    stats["dropped_nonpositive_price"] += 1
                    if str(invoice).upper().startswith("C"):
                        stats["dropped_cancellation_nonpositive_price"] += 1
                    continue

                if not (DATE_MIN <= day <= DATE_MAX):
                    stats["dropped_out_of_range"] += 1
                    continue

                units = int(qty) if qty is not None else 0
                if str(invoice).upper().startswith("C"):
                    stats["cancellation_rows"] += 1
                    units = -abs(units)
                daily[(day, stock_code)] += units
    finally:
        workbook.close()

    return daily, stats


def _sku_totals(daily: dict[tuple[date, str], int]) -> dict[str, int]:
    totals: dict[str, int] = defaultdict(int)
    for (_day, sku), units in daily.items():
        totals[sku] += max(units, 0)
    return totals


def _year_totals(daily: dict[tuple[date, str], int], sku: str) -> tuple[int, int]:
    year1 = year2 = 0
    for (day, code), units in daily.items():
        if code != sku:
            continue
        value = max(units, 0)
        if day < YEAR_SPLIT:
            year1 += value
        else:
            year2 += value
    return year1, year2


def _select_skus(
    daily: dict[tuple[date, str], int], top: int
) -> tuple[list[str], list[str], list[str]]:
    """Return (selected, excluded-from-naive-top, replacements)."""
    totals = _sku_totals(daily)
    ranked = sorted(totals.items(), key=lambda item: (-item[1], item[0]))
    present_both = {
        sku for sku, _total in ranked if all(part > 0 for part in _year_totals(daily, sku))
    }

    naive_top = [sku for sku, _total in ranked[:top]]
    excluded = [sku for sku in naive_top if sku not in present_both]

    selected: list[str] = []
    replacements: list[str] = []
    for sku, _total in ranked:
        if len(selected) == top:
            break
        if sku in present_both:
            selected.append(sku)
            if sku not in naive_top:
                replacements.append(sku)
    return selected, excluded, replacements


def _write_artifact(
    daily: dict[tuple[date, str], int],
    keep: list[str],
    out_path: Path,
) -> tuple[int, int]:
    """Write the zero-filled gzip CSV; return (row_count, total_units)."""
    keep_set = set(keep)
    n_days = (DATE_MAX - DATE_MIN).days + 1
    dates = [DATE_MIN + timedelta(days=offset) for offset in range(n_days)]

    rows: list[tuple[str, str, int]] = []
    total_units = 0
    for day in dates:
        for sku in sorted(keep_set):
            units = max(daily.get((day, sku), 0), 0)
            rows.append((day.isoformat(), sku, units))
            total_units += units

    out_path.parent.mkdir(parents=True, exist_ok=True)
    buffer = io.BytesIO()
    # mtime=0 keeps the gzip bytes deterministic across runs.
    with gzip.GzipFile(fileobj=buffer, mode="wb", compresslevel=9, mtime=0) as gz:
        text = io.TextIOWrapper(gz, encoding="utf-8", newline="")
        writer = csv.writer(text, lineterminator="\n")
        writer.writerow(["date", "stock_code", "units"])
        writer.writerows(rows)
        text.flush()
    out_path.write_bytes(buffer.getvalue())
    return len(rows), total_units


def _report(
    daily: dict[tuple[date, str], int],
    keep: list[str],
    stats: Counter[str],
    rows: int,
    total_units: int,
    out_path: Path,
) -> None:
    clamped = sum(1 for units in daily.values() if units < 0)

    kept = {(day, sku): max(units, 0) for (day, sku), units in daily.items() if sku in keep}
    sku_totals: dict[str, int] = defaultdict(int)
    year1_totals: dict[str, int] = defaultdict(int)
    year2_totals: dict[str, int] = defaultdict(int)
    months: dict[str, set[tuple[int, int]]] = defaultdict(set)
    nonzero_days: dict[str, set[date]] = defaultdict(set)
    for (day, sku), units in kept.items():
        if units <= 0:
            continue
        sku_totals[sku] += units
        if day < YEAR_SPLIT:
            year1_totals[sku] += units
        else:
            year2_totals[sku] += units
        # 24 months of the proposed split: train 2009-12..2010-11 and holdout
        # 2010-12..2011-11. The 2011-12 tail is excluded from the month count.
        if day <= date(2011, 11, 30):
            months[sku].add((day.year, day.month))
        nonzero_days[sku].add(day)

    n_days = (DATE_MAX - DATE_MIN).days + 1
    total_year1 = sum(year1_totals.values())
    total_year2 = sum(year2_totals.values())

    zero_fractions = [1.0 - len(nonzero_days[sku]) / n_days for sku in keep]
    median_zero = statistics.median(zero_fractions)

    per_sku_year_values = [year1_totals[sku] for sku in keep] + [
        year2_totals[sku] for sku in keep
    ]
    per_sku_two_year = [sku_totals[sku] for sku in keep]

    top_sorted = sorted(sku_totals.items(), key=lambda item: (-item[1], item[0]))
    top5 = top_sorted[:5]
    top3_share = sum(units for _sku, units in top_sorted[:3]) / total_units if total_units else 0

    day_totals: dict[date, int] = defaultdict(int)
    for (day, _sku), units in kept.items():
        day_totals[day] += units
    busiest = sorted(day_totals.items(), key=lambda item: (-item[1], item[0]))[:10]

    coverage_20 = sum(1 for sku in keep if len(months[sku]) >= 20)

    print("\n=== Online Retail II daily demand artifact (both years) ===")
    print(f"zip sha256          : {ZIP_SHA256}")
    print(f"rows read           : {stats['rows_read']}")
    print(f"overlap rows skipped: {stats['overlap_rows_skipped']}")
    print(f"dropped missing sku : {stats['dropped_missing_stock']}")
    print(f"dropped non-product : {stats['dropped_non_product_stock']}")
    print(f"dropped price <= 0  : {stats['dropped_nonpositive_price']}")
    print(f"  of which cancels  : {stats['dropped_cancellation_nonpositive_price']}")
    print(f"dropped out of range: {stats['dropped_out_of_range']}")
    print(f"cancellation rows   : {stats['cancellation_rows']}")
    print(f"negative cells clamp: {clamped}")
    print(f"date min / max      : {DATE_MIN} / {DATE_MAX}")
    print(f"days in range       : {n_days}")
    print(f"SKUs kept           : {len(keep)}")
    print(f"rows written        : {rows}")
    print(f"total units         : {total_units}")
    print(f"  year 1 units      : {total_year1}")
    print(f"  year 2 units      : {total_year2}")
    print(f"compressed bytes    : {out_path.stat().st_size}")
    print(f"SKUs with sales in >=20 of 24 months: {coverage_20} / {len(keep)}")
    print(
        "annual totals min/median/max (per SKU-year): "
        f"{min(per_sku_year_values)} / {statistics.median(per_sku_year_values)} / "
        f"{max(per_sku_year_values)}"
    )
    print(
        "two-year totals min/median/max (per SKU): "
        f"{min(per_sku_two_year)} / {statistics.median(per_sku_two_year)} / "
        f"{max(per_sku_two_year)}"
    )
    print(f"top-3 SKU share of units: {top3_share:.3f}")
    print("top 5 SKUs by units :")
    for sku, units in top5:
        print(f"  {sku:<10} {units}")
    print("10 busiest days     :")
    for day, units in busiest:
        print(f"  {day} {units}")
    print(f"median zero-demand fraction per SKU: {median_zero:.3f}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--out",
        type=Path,
        default=Path("evals/data/online_retail_ii_daily.csv.gz"),
        help="output artifact path (default: evals/data/online_retail_ii_daily.csv.gz)",
    )
    parser.add_argument("--top", type=int, default=150, help="number of SKUs to keep")
    args = parser.parse_args(argv)

    workdir = Path(tempfile.gettempdir()) / "online_retail_ii"
    workdir.mkdir(parents=True, exist_ok=True)

    zip_path = _download(workdir)
    xlsx_path = _extract(zip_path, workdir)
    daily, stats = _clean_and_aggregate(xlsx_path)

    keep, excluded, replacements = _select_skus(daily, args.top)
    rows, total_units = _write_artifact(daily, keep, args.out)

    size = args.out.stat().st_size
    if size > TARGET_MAX_BYTES and args.top > 100:
        print(f"artifact is {size} bytes (> 2 MB); retrying with top 100 SKUs")
        keep, excluded, replacements = _select_skus(daily, 100)
        rows, total_units = _write_artifact(daily, keep, args.out)

    _report(daily, keep, stats, rows, total_units, args.out)
    print(f"excluded from naive top {args.top} by both-years rule: {excluded}")
    print(f"replacements: {replacements}")
    print(f"\nwrote {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
