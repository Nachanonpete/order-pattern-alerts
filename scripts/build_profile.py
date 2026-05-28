#!/usr/bin/env python3
"""
build_profile.py — Phase 0 of order-pattern-alerts skill.

Reads orders.jsonl produced by extract_orders.py, builds a per-customer
"fingerprint" / baseline that downstream alert layers (1-4) consume.

Output:
  ~/Desktop/Order_Freshpoint/_analytics/profiles/{CODE}.json     (per customer)
  ~/Desktop/Order_Freshpoint/_analytics/profiles/_index.json     (summary)
"""

from __future__ import annotations

import json
import statistics
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path

ROOT = Path.home() / "Desktop" / "Order_Freshpoint"
ANALYTICS = ROOT / "_analytics"
ORDERS_JSONL = ANALYTICS / "orders.jsonl"
PROFILES_DIR = ANALYTICS / "profiles"

# Codes to exclude from profiling (per business rules)
SKIP_CODES = {"VD", "NZT"}  # Vending = domestic, NZT = retired


def load_orders() -> list[dict]:
    orders = []
    with ORDERS_JSONL.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                orders.append(json.loads(line))
    return orders


def quantiles(values: list[float]) -> dict | None:
    if not values:
        return None
    s = sorted(values)
    n = len(s)
    def pct(p: float) -> float:
        if n == 1:
            return s[0]
        idx = p * (n - 1)
        lo, hi = int(idx), min(int(idx) + 1, n - 1)
        frac = idx - lo
        return s[lo] * (1 - frac) + s[hi] * frac
    return {
        "min": round(s[0], 2),
        "p25": round(pct(0.25), 2),
        "p50": round(pct(0.50), 2),
        "p75": round(pct(0.75), 2),
        "max": round(s[-1], 2),
        "mean": round(statistics.mean(s), 2),
        "stdev": round(statistics.stdev(s), 2) if n > 1 else 0.0,
    }


def month_key(year: int, month: int) -> str:
    return f"{year:04d}-{month:02d}"


def month_range(first: str, last: str) -> list[str]:
    """All month keys from first to last (inclusive). first/last as 'YYYY-MM'."""
    fy, fm = map(int, first.split("-"))
    ly, lm = map(int, last.split("-"))
    out = []
    y, m = fy, fm
    while (y, m) <= (ly, lm):
        out.append(f"{y:04d}-{m:02d}")
        m += 1
        if m > 12:
            m = 1
            y += 1
    return out


def months_between(first: str, last: str) -> int:
    fy, fm = map(int, first.split("-"))
    ly, lm = map(int, last.split("-"))
    return (ly - fy) * 12 + (lm - fm) + 1


def build_profile(code: str, orders: list[dict], all_customer_revenue: dict[str, float]) -> dict:
    orders = sorted(orders, key=lambda o: (o["year"], o["month"], o["order_id"]))
    n = len(orders)

    customer_name = orders[0]["customer_name"]
    region = orders[0]["region"]

    # Currency: most-common currency across orders (could vary if data dirty)
    cur_counts: dict[str, int] = {}
    for o in orders:
        if o.get("currency"):
            cur_counts[o["currency"]] = cur_counts.get(o["currency"], 0) + 1
    primary_currency = max(cur_counts, key=cur_counts.get) if cur_counts else None

    # Monthly aggregates
    monthly_count: dict[str, int] = defaultdict(int)
    monthly_qty: dict[str, float] = defaultdict(float)
    monthly_value: dict[str, float] = defaultdict(float)
    for o in orders:
        mk = month_key(o["year"], o["month"])
        monthly_count[mk] += 1
        monthly_qty[mk] += o["total_qty_kg"] or 0
        if o.get("total_value") is not None:
            monthly_value[mk] += o["total_value"]

    first_month = month_key(orders[0]["year"], orders[0]["month"])
    last_month = month_key(orders[-1]["year"], orders[-1]["month"])
    span_months = months_between(first_month, last_month)
    active_months = len(monthly_count)
    # Fill gap months with 0 for "true" monthly_count (incl. no-order months)
    full_monthly_count = {mk: monthly_count.get(mk, 0) for mk in month_range(first_month, last_month)}

    # Order-level stats
    order_qty = [o["total_qty_kg"] for o in orders if o.get("total_qty_kg") is not None]
    order_value = [o["total_value"] for o in orders if o.get("total_value") is not None]
    line_counts = [o["line_count"] for o in orders]

    # SKU aggregates
    sku_qty: dict[str, float] = defaultdict(float)
    sku_value: dict[str, float] = defaultdict(float)
    sku_orders: dict[str, int] = defaultdict(int)  # how many orders include this SKU
    sku_meta: dict[str, dict] = {}
    for o in orders:
        for line in o["lines"]:
            sku = line["sku"]
            sku_qty[sku] += line["qty"]
            if line.get("line_total") is not None:
                sku_value[sku] += line["line_total"]
            sku_orders[sku] += 1
            if sku not in sku_meta:
                sku_meta[sku] = {
                    "name_en": line.get("name_en", ""),
                    "name_th": line.get("name_th", ""),
                    "unit": line.get("unit", ""),
                }

    total_value_all = sum(sku_value.values()) or 1
    total_qty_all = sum(sku_qty.values()) or 1

    def top_skus(metric: dict, total: float, top_n: int = 20) -> list[dict]:
        ranked = sorted(metric.items(), key=lambda kv: -kv[1])[:top_n]
        out = []
        for sku, val in ranked:
            out.append({
                "sku": sku,
                "name_en": sku_meta[sku]["name_en"],
                "name_th": sku_meta[sku]["name_th"],
                "value": round(val, 2),
                "pct_of_total": round(val / total * 100, 2),
                "orders_with_sku": sku_orders[sku],
                "order_penetration_pct": round(sku_orders[sku] / n * 100, 1),
            })
        return out

    top_by_value = top_skus(sku_value, total_value_all) if sku_value else []
    top_by_qty = top_skus(sku_qty, total_qty_all)

    # Seasonality: orders per calendar month (Jan-Dec) summed across years
    seasonality: dict[str, int] = defaultdict(int)
    for o in orders:
        seasonality[f"{o['month']:02d}"] += 1

    # Recency: use interpolated order_date (YYYY-MM-DD) for the most-recent order.
    # Fall back to day-1 of last month if missing.
    last_record = max(orders, key=lambda o: (o.get("order_date") or f"{o['year']}-{o['month']:02d}-01"))
    last_date_str = last_record.get("order_date") or f"{last_record['year']:04d}-{last_record['month']:02d}-01"
    try:
        last_order_date = date.fromisoformat(last_date_str)
    except ValueError:
        last_order_date = date(last_record["year"], last_record["month"], 1)
    today = date.today()
    days_since_last_order = (today - last_order_date).days

    # Frequency baseline: avg orders per active month
    avg_orders_per_month = n / max(active_months, 1)
    # Expected days between orders (rough): 30 / avg_orders_per_month
    expected_interval_days = round(30 / avg_orders_per_month, 1) if avg_orders_per_month > 0 else None

    # Revenue tier: native run-rate + THB-converted run-rate.
    # Tier is assigned later by caller using THB run-rate (global, cross-currency comparable).
    total_value = sum(order_value) if order_value else 0
    months_for_rate = max(active_months, 1)
    annual_run_rate = total_value / months_for_rate * 12 if total_value else 0

    # THB version for cross-currency ranking
    order_value_thb = [o["total_value_thb"] for o in orders if o.get("total_value_thb") is not None]
    total_value_thb = sum(order_value_thb) if order_value_thb else 0
    annual_run_rate_thb = total_value_thb / months_for_rate * 12 if total_value_thb else 0

    profile = {
        "customer_code": code,
        "customer_name": customer_name,
        "region": region,
        "currency": primary_currency,

        # Activity window
        "first_order_month": first_month,
        "last_order_month": last_month,
        "last_order_date": last_date_str,
        "span_months": span_months,
        "active_months": active_months,
        "total_orders": n,
        "days_since_last_order": days_since_last_order,

        # Frequency baseline (Layer 1 will consume this)
        "avg_orders_per_month": round(avg_orders_per_month, 2),
        "expected_interval_days": expected_interval_days,
        "monthly_count": full_monthly_count,
        "seasonality_by_month": dict(sorted(seasonality.items())),

        # Order size baseline (Layer 1, 2)
        "order_qty_kg_stats": quantiles(order_qty),
        "order_value_stats": quantiles(order_value),
        "line_count_stats": quantiles([float(x) for x in line_counts]),

        # Product baseline (Layer 2, 3)
        "total_unique_skus": len(sku_qty),
        "top_skus_by_value": top_by_value,
        "top_skus_by_qty": top_by_qty,

        # Revenue tier inputs (Layer 1 threshold sensitivity)
        "total_value_native": round(total_value, 2),
        "annual_run_rate_native": round(annual_run_rate, 2),
        "total_value_thb": round(total_value_thb, 2),
        "annual_run_rate_thb": round(annual_run_rate_thb, 2),

        "generated_at": datetime.now().isoformat(timespec="seconds"),
    }
    return profile


def assign_tiers(profiles: list[dict]) -> None:
    """Assign S/M/L/XL tier based on GLOBAL annual_run_rate_thb quartiles.
    Now that all values are converted to THB, ranking is cross-currency comparable."""
    rates = sorted(p["annual_run_rate_thb"] for p in profiles if p["annual_run_rate_thb"] > 0)
    if len(rates) < 4:
        # Fallback for tiny portfolio
        for p in profiles:
            p["revenue_tier"] = "S" if p["annual_run_rate_thb"] == 0 else "M"
            p["tier_peer_group"] = "global"
        return
    q25 = rates[len(rates) // 4]
    q50 = rates[len(rates) // 2]
    q75 = rates[3 * len(rates) // 4]
    for p in profiles:
        r = p["annual_run_rate_thb"]
        if r == 0:
            p["revenue_tier"] = "?"
        elif r >= q75:
            p["revenue_tier"] = "XL"
        elif r >= q50:
            p["revenue_tier"] = "L"
        elif r >= q25:
            p["revenue_tier"] = "M"
        else:
            p["revenue_tier"] = "S"
        p["tier_peer_group"] = "global (THB)"
        p["tier_thresholds_thb"] = {"q25": round(q25), "q50": round(q50), "q75": round(q75)}


def main():
    if not ORDERS_JSONL.exists():
        print(f"ERROR: {ORDERS_JSONL} not found. Run extract_orders.py first.")
        return

    orders = load_orders()
    by_customer: dict[str, list[dict]] = defaultdict(list)
    for o in orders:
        code = o["customer_code"]
        if code in SKIP_CODES:
            continue
        by_customer[code].append(o)

    # Quick global revenue map for tier comparison
    all_revenue: dict[str, float] = {}
    for code, cust_orders in by_customer.items():
        total = sum(o.get("total_value") or 0 for o in cust_orders)
        all_revenue[code] = total

    profiles = [build_profile(c, lst, all_revenue) for c, lst in by_customer.items()]
    assign_tiers(profiles)

    PROFILES_DIR.mkdir(parents=True, exist_ok=True)
    # Clean old profiles
    for old in PROFILES_DIR.glob("*.json"):
        old.unlink()

    for p in profiles:
        # Safe filename: replace problematic chars
        safe = p["customer_code"].replace("/", "_").replace("(", "_").replace(")", "_")
        out = PROFILES_DIR / f"{safe}.json"
        out.write_text(json.dumps(p, ensure_ascii=False, indent=2), encoding="utf-8")

    # Index summary
    index = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "customer_count": len(profiles),
        "order_count": sum(p["total_orders"] for p in profiles),
        "customers": sorted([
            {
                "code": p["customer_code"],
                "name": p["customer_name"],
                "region": p["region"],
                "currency": p["currency"],
                "tier": p.get("revenue_tier", "?"),
                "total_orders": p["total_orders"],
                "active_months": p["active_months"],
                "avg_orders_per_month": p["avg_orders_per_month"],
                "expected_interval_days": p["expected_interval_days"],
                "annual_run_rate": p["annual_run_rate_native"],
                "annual_run_rate_thb": p["annual_run_rate_thb"],
                "days_since_last_order": p["days_since_last_order"],
                "last_order_month": p["last_order_month"],
                "last_order_date": p.get("last_order_date"),
            }
            for p in profiles
        ], key=lambda x: -x["annual_run_rate_thb"]),
    }
    (PROFILES_DIR / "_index.json").write_text(
        json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    print(f"✓ Built {len(profiles)} customer profiles → {PROFILES_DIR}")
    print(f"✓ Index: {PROFILES_DIR / '_index.json'}")
    print()
    print(f"{'Code':12s} {'Region':12s} {'Tier':4s} {'Orders':>7s} {'Mo':>4s} "
          f"{'Native rate':>18s} {'THB rate':>14s}")
    for c in index["customers"]:
        print(f"{c['code']:12s} {c['region']:12s} {c['tier']:4s} {c['total_orders']:7d} "
              f"{c['active_months']:4d} "
              f"{c['annual_run_rate']:>14,.0f} {c['currency'] or '':>3s} "
              f"{c['annual_run_rate_thb']:>14,.0f}")


if __name__ == "__main__":
    main()
