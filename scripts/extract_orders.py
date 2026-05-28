#!/usr/bin/env python3
"""
extract_orders.py — Phase 0 of order-pattern-alerts skill.

Walks ~/Desktop/Order_Freshpoint/{Region}/{Code}/{YYYY}/{MM.YYYY}/order-*.xlsx,
normalizes each order into a JSONL record with enriched line items.

Output:
  ~/Desktop/Order_Freshpoint/_analytics/orders.jsonl
  ~/Desktop/Order_Freshpoint/_analytics/_logs/extract_log.txt
  ~/Desktop/Order_Freshpoint/_analytics/_logs/unknown_customers.txt
"""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import date, datetime
from pathlib import Path

from calendar import monthrange
from collections import defaultdict

import openpyxl

ROOT = Path.home() / "Desktop" / "Order_Freshpoint"
OUT_DIR = ROOT / "_analytics"
LOG_DIR = OUT_DIR / "_logs"
OUT_JSONL = OUT_DIR / "orders.jsonl"
LOG_FILE = LOG_DIR / "extract_log.txt"
UNKNOWN_FILE = LOG_DIR / "unknown_customers.txt"

# Region folders we walk. Everything else (Unknown, _analytics, เอกสาร, hidden) is skipped.
VALID_REGIONS = {"Asia", "Europe", "MiddleEast", "Nort USA"}

# User-decided skip codes (domestic retail / vending — not part of export portfolio).
# These will be listed in unknown_customers.txt as "DECIDED SKIP" not "pending decision".
DECIDED_SKIP = {
    "TMF": "The Mall — domestic retail",
    "BIG": "Big C — domestic retail",
    "order": "Mixed dump folder (mostly Vending + domestic retail)",
}

# Currency name normalization. Convert local names → ISO codes.
CURRENCY_NORMALIZE = {
    "BAHT": "THB",
    "BATH": "THB",  # common misspelling
    "USD": "USD", "EUR": "EUR", "GBP": "GBP", "CHF": "CHF",
    "JPY": "JPY", "SGD": "SGD", "CAD": "CAD", "THB": "THB",
    "AED": "AED", "SAR": "SAR", "KWD": "KWD", "BHD": "BHD",
    "AUD": "AUD", "NZD": "NZD", "SEK": "SEK",
}

# FX rates (1 unit of foreign currency = X THB). User-supplied fixed rates — NOT real-time.
# Purpose: enable cross-currency comparison & ranking without depending on live FX feeds.
# Source: user-provided rate table (Order_Freshpoint operating rates).
FX_TO_THB = {
    "AUD": 22.50,
    "THB": 1.00,
    "CAD": 20.00,
    "CHF": 31.00,
    "EUR": 30.00,
    "GBP": 40.00,
    "JPY": 0.20,
    "NZD": 20.00,
    "SEK": 3.50,
    "SGD": 22.00,
    "USD": 30.00,
}


def to_thb(amount: float | None, currency: str | None) -> float | None:
    """Convert amount in `currency` to THB using fixed rates. Returns None if not convertible."""
    if amount is None or currency is None:
        return None
    rate = FX_TO_THB.get(currency.upper())
    if rate is None:
        return None
    return round(amount * rate, 2)

# Customer code → display name. Source: memory/ref_ckkfood_customer_mapping.md
CUSTOMER_NAMES: dict[str, str] = {
    "AK": "AK",
    "AJ": "Al Jazira Group BSC(c)",
    "ABT": "AL BUSTANI GROUP WLL.",
    "ARC": "Aseel Regional Trading & Contracting Co.",
    "ATF": "AT FRESH INC.",
    "AW": "AW Fruit & Vegetables Import GmbH",
    "BFT": "B.F. FRUTTA - S.R.L.",
    "BOKO_OS": "BOKO Import and Export",
    "FFV": "Food Foods Co.",
    "FFV(JEDDAH)": "Food Food (JED)",
    "FRF": "Fresh Flavors",
    "CMR": "FRUITS CMR, S.A.U",
    "FDM": "FRUTAS DIEGO MARTINEZ",
    "GAIA": "Gaia Produce",
    "HL": "Hen Long",
    "WHK": "Herrmann Vermarktungsgesellschaft mbH",
    "SPF": "International Super Fruits LLC",
    "JUF": "Jhuyfruit marketing INC.",
    "KWA": "Kwality Vegetables & Fruit Ltd",
    "MGT": "Modhvadia General Trading LLC",
    "ONS": "Onsem",
    "PLD": "Places Direct Limited",
    "RBH": "ROBBEN WHOLESALE DISTRIBUTION",
    "RT": "RT",
    "TSH": "TANG ENGOR'S AG",
    "SAM": "Thai smile Asia Markt",
    "TTN": "Thai Tana Ltd",
    "TTEAST": "TT-East",
    "TTWEST": "TT-West",
    "VTN": "Vietnam Supermarked",
    "WZI": "Wang Zeng International Ltd",
    "WFJ": "WORLD FRUITS CO.,LTD",
    "YIN": "YingZing",
    "OS": "OS",  # seen in folder, treat as known
}


# ---------- helpers ----------

def parse_price(raw: object) -> tuple[float | None, str | None]:
    """'7.90 USD' → (7.90, 'USD'); '95.00 Baht' → (95.0, 'THB'). Returns (None, None) on failure."""
    if raw is None:
        return None, None
    s = str(raw).strip()
    if not s or s == "0":
        return None, None
    # Currency may be any letters (3=ISO, 4='Baht', etc.)
    m = re.match(r"^\s*([\d,]+(?:\.\d+)?)\s*([A-Za-z]+)?\s*$", s)
    if not m:
        return None, None
    try:
        amount = float(m.group(1).replace(",", ""))
    except ValueError:
        return None, None
    raw_cur = m.group(2).upper() if m.group(2) else None
    cur = CURRENCY_NORMALIZE.get(raw_cur, raw_cur) if raw_cur else None
    return amount, cur


def parse_order_filename(name: str) -> tuple[str | None, str | None]:
    """Parse order filename. Returns (order_id, shop_name_hint).

    Supports 3 naming conventions seen in the wild:
      A. 'order-2026-0598-Fresh Flavors.xlsx'   → ('2026-0598', 'Fresh Flavors')
      B. 'AK-2025-0017.xlsx'                    → ('2025-0017', None)
      C. 'MGT-N-2024-1547.xlsx'                 → ('2024-1547', None)
    """
    # A: order-prefix style (has shop name embedded)
    m = re.match(r"^order-(\d{4})-(\d{3,5})-(.+?)(?:\s*\(\d+\))?\.xlsx$", name)
    if m:
        return f"{m.group(1)}-{m.group(2)}", m.group(3).strip()
    # B/C: CODE[-N]-YYYY-NNNN style (no shop name; rely on folder for code)
    m = re.match(r"^[A-Z][A-Z_]*(?:-[A-Z])?-(\d{4})-(\d{3,5})(?:\s*\(\d+\))?\.xlsx$", name)
    if m:
        return f"{m.group(1)}-{m.group(2)}", None
    return None, None


def parse_month_folder(folder: str) -> tuple[int, int] | None:
    """'05.2026' → (2026, 5)"""
    m = re.match(r"^(\d{2})\.(\d{4})$", folder)
    if not m:
        return None
    return int(m.group(2)), int(m.group(1))


def load_product_master(ws) -> dict[str, dict]:
    """Read 'list' sheet → {code: {name_en, name_th, unit, price, currency}}"""
    master: dict[str, dict] = {}
    rows = ws.iter_rows(min_row=2, values_only=True)
    for row in rows:
        if not row or row[0] is None:
            continue
        code = str(row[0]).strip()
        if not code:
            continue
        name_en = (str(row[1]).strip() if row[1] is not None else "") or ""
        name_th = (str(row[2]).strip() if row[2] is not None else "") or ""
        unit = (str(row[3]).strip() if row[3] is not None else "") or ""
        price, currency = parse_price(row[4])
        master[code] = {
            "name_en": name_en,
            "name_th": name_th,
            "unit": unit,
            "price": price,
            "currency": currency,
        }
    return master


def identify_main_sheet(wb) -> str | None:
    """Find sheet with 'main' in name (case-insensitive). Fallback: first non-'list' sheet."""
    for name in wb.sheetnames:
        if "main" in name.lower():
            return name
    for name in wb.sheetnames:
        if name.lower() != "list":
            return name
    return None


def sheet_has_order_data(ws) -> bool:
    """Quick check: does this sheet have at least one row with Product Code + Volume > 0?"""
    for row in ws.iter_rows(min_row=2, max_row=min(ws.max_row, 100), values_only=True):
        if not row or row[0] in (None, "", "0"):
            continue
        try:
            qty = float(row[4]) if row[4] not in (None, "", "0") else 0.0
        except (TypeError, ValueError):
            qty = 0.0
        if qty > 0 and str(row[0]).strip():
            return True
    return False


def aggregate_lines_from_sheet(ws, master: dict, accumulator: dict[str, dict],
                               currencies: set[str]) -> None:
    """Read order lines from a sheet, accumulate into `accumulator` keyed by SKU."""
    for row in ws.iter_rows(min_row=2, values_only=True):
        if not row or row[0] is None:
            continue
        sku = str(row[0]).strip()
        if not sku or sku == "0":
            continue
        try:
            qty = float(row[4]) if row[4] not in (None, "", "0") else 0.0
        except (TypeError, ValueError):
            qty = 0.0
        if qty <= 0:
            continue

        m = master.get(sku, {})
        price = m.get("price")
        currency = m.get("currency")
        if currency:
            currencies.add(currency)
        line_total = round(price * qty, 2) if price is not None else None

        line_total_thb = to_thb(line_total, currency)

        if sku in accumulator:
            existing = accumulator[sku]
            existing["qty"] = round(existing["qty"] + qty, 4)
            if existing.get("line_total") is not None and line_total is not None:
                existing["line_total"] = round(existing["line_total"] + line_total, 2)
            elif line_total is not None:
                existing["line_total"] = line_total
            if existing.get("line_total_thb") is not None and line_total_thb is not None:
                existing["line_total_thb"] = round(existing["line_total_thb"] + line_total_thb, 2)
            elif line_total_thb is not None:
                existing["line_total_thb"] = line_total_thb
        else:
            accumulator[sku] = {
                "sku": sku,
                "name_en": m.get("name_en", ""),
                "name_th": m.get("name_th", ""),
                "unit": m.get("unit", ""),
                "qty": qty,
                "unit_price": price,
                "currency": currency,
                "line_total": line_total,
                "line_total_thb": line_total_thb,
            }


def extract_one(xlsx_path: Path, region: str, code: str, year: int, month: int,
                log: list[str]) -> dict | None:
    """Parse a single order xlsx. Returns the order record dict, or None on failure.

    Handles 4 data patterns found in the wild:
      A)            Main sheet has all data (FFV-style)
      B/C)          Main sheet empty, branch sheets carry per-box / per-customer data
      MULTI-BRANCH) Both Main AND branch sheets have data (TTN, MGT, WZI — branch = store)
    All non-'list' sheets with order data are aggregated; duplicate SKUs are summed.
    """
    order_id, shop_from_filename = parse_order_filename(xlsx_path.name)
    if not order_id:
        log.append(f"SKIP bad filename: {xlsx_path}")
        return None

    try:
        wb = openpyxl.load_workbook(xlsx_path, data_only=True, read_only=True)
    except Exception as e:
        log.append(f"ERROR open {xlsx_path}: {e}")
        return None

    if "list" not in wb.sheetnames:
        log.append(f"SKIP no 'list' sheet: {xlsx_path}")
        wb.close()
        return None

    master = load_product_master(wb["list"])
    main_sheet_name = identify_main_sheet(wb)
    # Customer name priority: canonical mapping > filename > sheet-derived > code
    customer_name = (
        CUSTOMER_NAMES.get(code)
        or shop_from_filename
        or (main_sheet_name[:-5] if main_sheet_name and main_sheet_name.lower().endswith("-main") else None)
        or code
    )

    accumulator: dict[str, dict] = {}
    currencies_seen: set[str] = set()
    main_had_data = False
    branch_with_data = 0

    # Universal multi-sheet aggregation: iterate ALL sheets (except "list").
    # This correctly handles:
    #   Pattern A  — Main sheet has data, branches are empty/absent
    #   Pattern B/C — Main is empty template, branches carry all data
    #   MULTI-BRANCH — Both Main and branch sheets have data (e.g. TTN, MGT, WZI)
    for sn in wb.sheetnames:
        if sn.lower() == "list":
            continue
        ws = wb[sn]
        if sheet_has_order_data(ws):
            aggregate_lines_from_sheet(ws, master, accumulator, currencies_seen)
            if sn == main_sheet_name:
                main_had_data = True
            else:
                branch_with_data += 1

    if branch_with_data > 0 and main_had_data:
        used_pattern = "MULTI-BRANCH"
    elif branch_with_data > 0:
        used_pattern = "B/C"
    else:
        used_pattern = "A"

    lines = list(accumulator.values())
    wb.close()

    if not lines:
        log.append(f"SKIP empty order (no lines): {xlsx_path}")
        return None

    # Order date placeholder — replaced post-hoc by assign_interpolated_dates().
    order_date = f"{year:04d}-{month:02d}-01"
    total_qty = round(sum(l["qty"] for l in lines), 4)
    # Partial-sum: include whatever lines have prices. Track completeness ratio.
    priced_lines = [l for l in lines if l.get("line_total") is not None]
    total_value = round(sum(l["line_total"] for l in priced_lines), 2) if priced_lines else None
    value_completeness = round(len(priced_lines) / len(lines), 2) if lines else 0
    primary_currency = next(iter(currencies_seen), None) if currencies_seen else None
    total_value_thb = to_thb(total_value, primary_currency)

    return {
        "order_id": order_id,
        "order_date": order_date,
        "year": year,
        "month": month,
        "customer_code": code,
        "customer_name": customer_name,
        "region": region,
        "currency": primary_currency,
        "line_count": len(lines),
        "total_qty_kg": total_qty,
        "total_value": total_value,
        "total_value_thb": total_value_thb,
        "value_completeness": value_completeness,
        "extract_pattern": used_pattern,
        "branch_sheet_count": branch_with_data,
        "lines": lines,
        "source_file": str(xlsx_path.relative_to(ROOT)),
    }


# ---------- date interpolation ----------

def order_num_int(order_id: str) -> int | None:
    """'2026-0792' → 792. Used for ordering within a month bucket."""
    try:
        return int(order_id.split("-")[1])
    except (IndexError, ValueError):
        return None


def assign_interpolated_dates(records: list[dict], log: list[str]) -> None:
    """Assign realistic day-of-month based on order number sequence GLOBALLY within
    each (year, month) bucket. All customers' orders in the same month are sorted
    by order number; their day-of-month is interpolated linearly across that month.

    Also flags suspicious folder placement: if a customer's order number falls way
    outside the typical range for its folder month, log a hygiene warning.
    """
    # Bucket by (year, folder_month)
    buckets: dict[tuple[int, int], list[dict]] = defaultdict(list)
    for r in records:
        buckets[(r["year"], r["month"])].append(r)

    # Also compute global per-month-of-year stats to spot mis-filed orders
    # (e.g. AJ order 0792 placed in 06.2026 but other 06.2026 orders are 0900+)
    for (year, month), group in buckets.items():
        nums = [order_num_int(r["order_id"]) for r in group]
        nums = [n for n in nums if n is not None]
        if not nums:
            continue
        if len(group) == 1:
            r = group[0]
            day = 15  # mid-month default
            r["order_date"] = f"{year:04d}-{month:02d}-{day:02d}"
            r["date_inferred"] = "single-in-month"
            continue

        mn, mx = min(nums), max(nums)
        days_in_month = monthrange(year, month)[1]
        # If this bucket is the CURRENT calendar month, cap the day range at today
        # (the highest order number can't have a date after today).
        today = date.today()
        if year == today.year and month == today.month:
            max_day = today.day
        else:
            max_day = days_in_month

        for r in group:
            n = order_num_int(r["order_id"])
            if n is None or mx == mn:
                day = min(15, max_day)
            else:
                frac = (n - mn) / (mx - mn)
                day = max(1, min(max_day, round(frac * (max_day - 1)) + 1))
            r["order_date"] = f"{year:04d}-{month:02d}-{day:02d}"
            r["date_inferred"] = "interpolated"

    # Business semantics (confirmed with user):
    #   - order_id    = global PLACE-order sequence (when customer entered the order)
    #   - folder month = SHIP month (when goods physically ship; lag 1-3 mo from place)
    # Implication: within a folder month it's NORMAL to see a mix of low+high order#s
    # (low = placed earlier, finally shipping; high = placed recently, shipping fast).
    # Therefore we do NOT flag "low order# in later folder month" as hygiene issue.
    #
    # We DO still flag orders filed in a FUTURE folder month — these are either
    # intentional advance orders (legit) or genuine misfiles. User reviews.
    today = date.today()
    for r in records:
        folder_dt = date(r["year"], r["month"], 1)
        if folder_dt > date(today.year, today.month, 1):
            log.append(
                f"ADVANCE: {r['customer_code']} order {r['order_id']} filed in "
                f"{r['year']}-{r['month']:02d} (ship month is in the future — "
                f"legit advance order or misfile? user reviews)"
            )


# ---------- main walk ----------

def walk_orders():
    log: list[str] = []
    unknown_codes: dict[str, list[str]] = {}
    records: list[dict] = []

    for region_dir in sorted(ROOT.iterdir()):
        if not region_dir.is_dir():
            continue
        region = region_dir.name
        if region not in VALID_REGIONS:
            if region == "Unknown":
                # Log unknown codes for user review (any xlsx that looks like an order file)
                for code_dir in region_dir.iterdir():
                    if code_dir.is_dir():
                        files = [f for f in code_dir.rglob("*.xlsx")
                                 if not f.name.startswith("~$")
                                 and parse_order_filename(f.name)[0]]
                        unknown_codes[code_dir.name] = [str(f.relative_to(ROOT)) for f in files]
            continue

        for code_dir in sorted(region_dir.iterdir()):
            if not code_dir.is_dir():
                continue
            code = code_dir.name
            if code not in CUSTOMER_NAMES:
                log.append(f"NOTE: code '{code}' in region '{region}' not in mapping (still processing)")

            for year_dir in sorted(code_dir.iterdir()):
                if not year_dir.is_dir() or not re.match(r"^\d{4}$", year_dir.name):
                    continue
                year = int(year_dir.name)

                for month_dir in sorted(year_dir.iterdir()):
                    if not month_dir.is_dir():
                        continue
                    parsed = parse_month_folder(month_dir.name)
                    if not parsed:
                        continue
                    _, month = parsed

                    for xlsx in sorted(month_dir.glob("*.xlsx")):
                        if xlsx.name.startswith("~$"):
                            continue
                        # Filter out non-order xlsx (e.g., random spreadsheets in the folder)
                        order_id, _ = parse_order_filename(xlsx.name)
                        if not order_id:
                            log.append(f"SKIP unrecognized filename: {xlsx.relative_to(ROOT)}")
                            continue
                        rec = extract_one(xlsx, region, code, year, month, log)
                        if rec:
                            records.append(rec)

    # Replace day-1 placeholder with per-month interpolated dates.
    assign_interpolated_dates(records, log)

    # Write outputs
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)

    with OUT_JSONL.open("w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")

    with LOG_FILE.open("w", encoding="utf-8") as f:
        f.write(f"# extract_orders.py log — {datetime.now().isoformat(timespec='seconds')}\n")
        f.write(f"# Processed {len(records)} orders\n\n")
        f.write("\n".join(log) if log else "(no warnings)\n")

    with UNKNOWN_FILE.open("w", encoding="utf-8") as f:
        f.write(f"# Unknown customer codes — {datetime.now().isoformat(timespec='seconds')}\n\n")
        decided = [(c, fls) for c, fls in unknown_codes.items() if c in DECIDED_SKIP]
        pending = [(c, fls) for c, fls in unknown_codes.items() if c not in DECIDED_SKIP and fls]
        empty_dirs = [c for c, fls in unknown_codes.items() if c not in DECIDED_SKIP and not fls]

        f.write("## DECIDED SKIP (user confirmed — leave as-is)\n")
        if decided:
            for code, files in sorted(decided):
                f.write(f"- {code} ({DECIDED_SKIP[code]}): {len(files)} file(s)\n")
        else:
            f.write("(none)\n")
        f.write("\n## PENDING DECISION (need user input)\n")
        if pending:
            for code, files in sorted(pending):
                f.write(f"\n### {code} — {len(files)} file(s)\n")
                for fn in files[:5]:
                    f.write(f"  - {fn}\n")
                if len(files) > 5:
                    f.write(f"  ... and {len(files) - 5} more\n")
        else:
            f.write("(none)\n")
        if empty_dirs:
            f.write(f"\n## Empty placeholder folders (no files): {', '.join(sorted(empty_dirs))}\n")

    # Summary
    by_customer: dict[str, int] = {}
    for r in records:
        by_customer[r["customer_code"]] = by_customer.get(r["customer_code"], 0) + 1

    print(f"✓ Extracted {len(records)} orders → {OUT_JSONL}")
    print(f"✓ Customers: {len(by_customer)}")
    print(f"✓ Log: {LOG_FILE}")
    print(f"✓ Unknown report: {UNKNOWN_FILE}")
    print()
    print("Orders per customer:")
    for code, n in sorted(by_customer.items(), key=lambda x: -x[1]):
        print(f"  {code:8s} {n:4d}")


if __name__ == "__main__":
    walk_orders()
