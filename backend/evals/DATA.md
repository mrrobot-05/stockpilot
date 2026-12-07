# Online Retail II daily demand data

`evals/data/online_retail_ii_daily.csv.gz` is a compact, SKU-level daily
demand series derived from the public UCI **Online Retail II** dataset. It
exists so the reorder forecast can be backtested on real demand instead of
only synthetic scenarios.

## Provenance

- **Dataset:** Online Retail II [Dataset], UCI Machine Learning Repository.
- **Author:** Chen, D. (2012).
- **DOI:** https://doi.org/10.24432/C5CG6D
- **Page:** https://archive.ics.uci.edu/dataset/502/online+retail+ii
- **Download:** https://archive.ics.uci.edu/static/public/502/online+retail+ii.zip
- **Licence:** CC BY 4.0 (https://creativecommons.org/licenses/by/4.0/).
  This derived artifact is redistributed under the same CC BY 4.0 terms with
  attribution to the original author above.
- **Zip SHA256:** `572e36277c2390fbfde10664750731e0a86f55e33470d91919085f0408e67bfb`
- **Artifact SHA256:** `e7483f003eda9384de7b61a6d01a82a4cc6e31ab48deca911b40176a997a6ee4`

The source is a UK online gift-ware retailer's transactional ledger for
2009-2011. Both sheets (`Year 2009-2010`, `Year 2010-2011`) are used.

## Important: what is real and what is simulated

**Demand is real; supplier terms are simulated.** The daily unit series is
derived from real invoices. The source contains no supplier, lead-time, MOQ or
pack-size information, so any lead time, minimum order quantity or pack size
used alongside this data is invented for the evaluation and must not be read as
factual.

## Cleaning rules

Applied in this order by `scripts/prepare_online_retail.py`:

1. Read **both** sheets with `openpyxl` in read-only mode.
2. **Overlap rule:** the sheets overlap on 2010-12-01..2010-12-09 (nine days).
   Rows from the earlier sheet (`Year 2009-2010`) for those dates are skipped,
   so nothing is double counted; the later sheet is the corrected extraction.
   **22,523 rows** from the earlier sheet were skipped for the overlap.
3. Drop rows with a missing StockCode or a non-product code. A product code is
   five digits optionally followed by a letter suffix (`^\d{5}[A-Za-z]*$`).
   This keeps real SKUs such as `85123A` and drops non-product rows such as
   `POST`, `DOT`, `M`, `BANK CHARGES` and gift-voucher codes.
4. Drop rows with a missing or non-positive UnitPrice.
5. Scope to 2009-12-01 .. 2011-12-09 inclusive.
6. **Net cancellations instead of dropping them.** An Invoice starting with
   `C` is a cancellation: its quantity is treated as `-abs(qty)` and summed
   with sales for the same `(date, StockCode)`. A netted daily figure that goes
   negative is clamped to 0 and counted.
7. Aggregate net units per `(date, StockCode)` and keep the top 150 SKUs by
   total net units, **requiring a sale in both years** (year 1:
   <= 2010-11-30, year 2: >= 2010-12-01) so the holdout is not full of
   products that did not exist during training. Six SKUs from the naive top
   150 were excluded (`23084`, `37410`, `23203`, `23199`, `21085`, `21091`)
   and replaced by the next eligible SKUs (`71477`, `20718`, `22083`, `22578`,
   `16161P`, `82580`).
8. **Zero-fill:** every kept SKU gets a row for every one of the 739 days, with
   `units = 0` on days without sales. A missing date would mean a gap; in a
   daily series it means zero demand.

## Summary

| Field | Value |
| --- | --- |
| Rows | 110850 |
| SKUs | 150 |
| Total units | 3771644 |
| Date min | 2009-12-01 |
| Date max | 2011-12-09 |
| Days in range | 739 |
| Compressed size | 385866 bytes |
| Columns | `date,stock_code,units` |

`date` is ISO `YYYY-MM-DD`, `units` is a non-negative integer. There are
exactly 739 rows per SKU (150 x 739 = 110,850).

### Per-year totals (kept SKUs)

| Year window | Days | Units |
| --- | --- | --- |
| Year 1: 2009-12-01 .. 2010-11-30 | 365 | 2027626 |
| Year 2: 2010-12-01 .. 2011-12-09 | 374 | 1744018 |

## Coverage and concentration

- **131 of 150** SKUs have sales in at least 20 of the 24 months of the
  proposed split (12 train + 12 holdout months).
- Annual totals per SKU-year, min / median / max: **17 / 9941.5 / 57967**.
- Two-year totals per SKU, min / median / max: **13229 / 18965.0 / 105347**.
- The top three SKUs are only **7.8%** of total units, so the corpus is not
  dominated by a few products.
- Median fraction of the 739 days with zero demand per SKU: **0.401**.

## Proposed train / holdout split

Verified from the real dates (not asserted by hand):

- **Train:** 2009-12-01 .. 2010-11-30 -- **365 days**
- **Holdout:** 2010-12-01 .. 2011-11-30 -- **365 days**
- **Discarded tail:** 2011-12-01 .. 2011-12-09 -- **9 days**

365 + 365 + 9 = 739 days, the full range. The tail is dropped to keep a clean
12-month / 12-month split; it could instead be folded into the holdout.

## Regenerating

Requires the `data` extra (`openpyxl`), installed into the backend venv:

```powershell
cd backend
.\.venv\Scripts\python.exe -m pip install -e ".[data]"
.\.venv\Scripts\python.exe -m scripts.prepare_online_retail
```

The script downloads to the system temp directory, verifies the zip SHA256,
and never writes raw data into the repo. It is safe to run twice: the cached
download is reused and the output is rewritten deterministically.
