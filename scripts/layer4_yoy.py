#!/usr/bin/env python3
"""
layer4_yoy.py — Layer 4 of order-pattern-alerts skill.

Three analyses combined:

  A) Per-customer YoY change
     Compare overlap months across years (e.g., Jan-May 2025 vs Jan-May 2026).
     Flag customers with material value change + identify winning/losing SKUs.

  B) Portfolio seasonality index
     For each SKU with enough volume, compute monthly share of annual qty.
     Identifies "highly seasonal" products and sorts by upcoming peak month.

  C) Predictive nudges
     For each customer with prior-year history: which SKUs did they buy heavily
     in [upcoming months] last year? Pre-season pitch list.

Output:
  ~/Desktop/Order_Freshpoint/_analytics/alerts/layer4_{YYYY-MM-DD}.md + .json

Usage:
  python3 layer4_yoy.py                  # full report
  python3 layer4_yoy.py --customer FFV   # one customer drill-down
  python3 layer4_yoy.py --json
  python3 layer4_yoy.py --quiet
"""

from __future__ import annotations

import json
import sys
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path

ANALYTICS = Path.home() / "Desktop" / "Order_Freshpoint" / "_analytics"
ORDERS_JSONL = ANALYTICS / "orders.jsonl"
PROFILES_DIR = ANALYTICS / "profiles"
ALERTS_DIR = ANALYTICS / "alerts"

# Tunables
MIN_OVERLAP_MONTHS = 2          # need at least N matching months in both years
CUSTOMER_YOY_MATERIAL = 0.20    # |value YoY| ≥ 20% → flag as significant
CUSTOMER_YOY_CRITICAL = 0.40    # |value YoY| ≥ 40% → critical
SKU_YOY_MATERIAL = 0.30         # |SKU value YoY| ≥ 30% → flag
SEASONALITY_PEAK_THRESHOLD = 0.20  # SKU is "seasonal" if peak month ≥ 20% of annual
NUDGE_MIN_LAST_YEAR_VALUE = 500   # only nudge if customer bought ≥ this much last year (USD-equiv)

# Reuse minimum value thresholds from earlier layers (USD-500 equivalent per currency)
MIN_VALUE_BY_CURRENCY = {
    "USD": 500, "EUR": 500, "GBP": 400, "CHF": 450,
    "CAD": 700, "JPY": 75000, "SGD": 675, "THB": 17000,
    "AED": 1800, "SAR": 1875, "KWD": 150, "BHD": 190,
}
DEFAULT_MIN_VALUE = 500

EXCLUDE_SKUS = {"1217"}


def min_value_for(currency: str | None) -> float:
    return MIN_VALUE_BY_CURRENCY.get(currency or "", DEFAULT_MIN_VALUE)


# ---------- loading ----------

def load_orders() -> list[dict]:
    return [json.loads(l) for l in ORDERS_JSONL.read_text(encoding="utf-8").splitlines() if l.strip()]


def load_profiles() -> dict[str, dict]:
    out = {}
    for p in PROFILES_DIR.glob("*.json"):
        if p.name.startswith("_"):
            continue
        data = json.loads(p.read_text())
        out[data["customer_code"]] = data
    return out


# ---------- A. Per-customer YoY ----------

def aggregate_by_year_month(orders: list[dict]) -> dict[tuple[int, int], dict]:
    """Returns {(year, month): {value, value_thb, qty, n_orders, sku_value{}, sku_value_thb{}, sku_qty{}}}"""
    out: dict[tuple[int, int], dict] = defaultdict(
        lambda: {"value": 0.0, "value_thb": 0.0, "qty": 0.0, "n_orders": 0,
                 "sku_value": defaultdict(float), "sku_value_thb": defaultdict(float),
                 "sku_qty": defaultdict(float),
                 "sku_meta": {}}
    )
    for o in orders:
        key = (o["year"], o["month"])
        bucket = out[key]
        bucket["n_orders"] += 1
        if o.get("total_value") is not None:
            bucket["value"] += o["total_value"]
        if o.get("total_value_thb") is not None:
            bucket["value_thb"] += o["total_value_thb"]
        bucket["qty"] += o["total_qty_kg"] or 0
        for line in o.get("lines", []):
            sku = line["sku"]
            bucket["sku_qty"][sku] += line["qty"]
            if line.get("line_total") is not None:
                bucket["sku_value"][sku] += line["line_total"]
            if line.get("line_total_thb") is not None:
                bucket["sku_value_thb"][sku] += line["line_total_thb"]
            if sku not in bucket["sku_meta"]:
                bucket["sku_meta"][sku] = {
                    "name_en": line.get("name_en", ""),
                    "name_th": line.get("name_th", ""),
                }
    return out


def yoy_for_customer(customer_orders: list[dict], target_year: int = 2026,
                     prior_year: int = 2025) -> dict | None:
    monthly = aggregate_by_year_month(customer_orders)
    months_target = sorted(m for (y, m) in monthly if y == target_year)
    months_prior = sorted(m for (y, m) in monthly if y == prior_year)
    overlap = sorted(set(months_target) & set(months_prior))

    if len(overlap) < MIN_OVERLAP_MONTHS:
        return None

    # Aggregate overlap months for both years
    target_value = sum(monthly[(target_year, m)]["value"] for m in overlap)
    prior_value = sum(monthly[(prior_year, m)]["value"] for m in overlap)
    target_value_thb = sum(monthly[(target_year, m)]["value_thb"] for m in overlap)
    prior_value_thb = sum(monthly[(prior_year, m)]["value_thb"] for m in overlap)
    target_qty = sum(monthly[(target_year, m)]["qty"] for m in overlap)
    prior_qty = sum(monthly[(prior_year, m)]["qty"] for m in overlap)
    target_n = sum(monthly[(target_year, m)]["n_orders"] for m in overlap)
    prior_n = sum(monthly[(prior_year, m)]["n_orders"] for m in overlap)

    # Three YoY signals (key fix: per-shipment normalizes for fair comparison)
    value_yoy = (target_value - prior_value) / prior_value if prior_value > 0 else None
    qty_yoy = (target_qty - prior_qty) / prior_qty if prior_qty > 0 else None
    shipment_yoy = (target_n - prior_n) / prior_n if prior_n > 0 else None

    target_value_per_shipment = target_value / target_n if target_n > 0 else 0
    prior_value_per_shipment = prior_value / prior_n if prior_n > 0 else 0
    value_per_shipment_yoy = (
        (target_value_per_shipment - prior_value_per_shipment) / prior_value_per_shipment
        if prior_value_per_shipment > 0 else None
    )
    target_qty_per_shipment = target_qty / target_n if target_n > 0 else 0
    prior_qty_per_shipment = prior_qty / prior_n if prior_n > 0 else 0
    qty_per_shipment_yoy = (
        (target_qty_per_shipment - prior_qty_per_shipment) / prior_qty_per_shipment
        if prior_qty_per_shipment > 0 else None
    )

    # SKU-level YoY (sum across overlap months)
    sku_target_v: dict[str, float] = defaultdict(float)
    sku_prior_v: dict[str, float] = defaultdict(float)
    sku_meta: dict[str, dict] = {}
    for m in overlap:
        for sku, v in monthly[(target_year, m)]["sku_value"].items():
            sku_target_v[sku] += v
            sku_meta[sku] = monthly[(target_year, m)]["sku_meta"].get(sku, sku_meta.get(sku, {}))
        for sku, v in monthly[(prior_year, m)]["sku_value"].items():
            sku_prior_v[sku] += v
            sku_meta[sku] = monthly[(prior_year, m)]["sku_meta"].get(sku, sku_meta.get(sku, {}))

    currency = customer_orders[0].get("currency")
    min_v = min_value_for(currency)

    sku_signals: list[dict] = []
    for sku in set(sku_target_v) | set(sku_prior_v):
        if sku in EXCLUDE_SKUS:
            continue
        tv = sku_target_v.get(sku, 0)
        pv = sku_prior_v.get(sku, 0)
        # Filter: at least one side has meaningful value
        if max(tv, pv) < min_v:
            continue
        meta = sku_meta.get(sku, {})
        if pv == 0 and tv > 0:
            sig = {"type": "NEW_YOY", "yoy_pct": None}
        elif tv == 0 and pv > 0:
            sig = {"type": "LOST_YOY", "yoy_pct": -100.0}
        else:
            change = (tv - pv) / pv
            if abs(change) < SKU_YOY_MATERIAL:
                continue
            sig = {"type": "UP_YOY" if change > 0 else "DOWN_YOY",
                   "yoy_pct": round(change * 100, 1)}
        sig.update({
            "sku": sku,
            "name_en": meta.get("name_en", ""),
            "name_th": meta.get("name_th", ""),
            "target_value": round(tv, 2),
            "prior_value": round(pv, 2),
            "impact_score": abs(tv - pv),
        })
        sku_signals.append(sig)

    sku_signals.sort(key=lambda s: -s["impact_score"])

    # Severity uses PER-SHIPMENT YoY (timeline-fair: removes shipment count bias).
    # Fall back to total YoY if per-shipment can't be computed.
    decision_yoy = value_per_shipment_yoy if value_per_shipment_yoy is not None else value_yoy
    severity = "ok"
    if decision_yoy is not None:
        if decision_yoy <= -CUSTOMER_YOY_CRITICAL:
            severity = "critical_down"
        elif decision_yoy <= -CUSTOMER_YOY_MATERIAL:
            severity = "warning_down"
        elif decision_yoy >= CUSTOMER_YOY_CRITICAL:
            severity = "critical_up"
        elif decision_yoy >= CUSTOMER_YOY_MATERIAL:
            severity = "warning_up"

    return {
        "overlap_months": overlap,
        "target_year": target_year,
        "prior_year": prior_year,
        # Total figures (biased if shipment count differs)
        "value_target": round(target_value, 2),
        "value_prior": round(prior_value, 2),
        "value_yoy_pct": round(value_yoy * 100, 1) if value_yoy is not None else None,
        "value_target_thb": round(target_value_thb, 2),
        "value_prior_thb": round(prior_value_thb, 2),
        "qty_target": round(target_qty, 2),
        "qty_prior": round(prior_qty, 2),
        "qty_yoy_pct": round(qty_yoy * 100, 1) if qty_yoy is not None else None,
        # Shipment counts
        "n_orders_target": target_n,
        "n_orders_prior": prior_n,
        "shipment_yoy_pct": round(shipment_yoy * 100, 1) if shipment_yoy is not None else None,
        # Per-shipment (fair comparison)
        "value_per_shipment_target": round(target_value_per_shipment, 2),
        "value_per_shipment_prior": round(prior_value_per_shipment, 2),
        "value_per_shipment_yoy_pct": round(value_per_shipment_yoy * 100, 1) if value_per_shipment_yoy is not None else None,
        "qty_per_shipment_target": round(target_qty_per_shipment, 2),
        "qty_per_shipment_prior": round(prior_qty_per_shipment, 2),
        "qty_per_shipment_yoy_pct": round(qty_per_shipment_yoy * 100, 1) if qty_per_shipment_yoy is not None else None,
        "severity": severity,
        "sku_signals": sku_signals[:10],
        "sku_signals_total": len(sku_signals),
    }


# ---------- B. Portfolio seasonality ----------

def build_seasonality_index(orders: list[dict], min_volume_kg: float = 500.0) -> list[dict]:
    """For each SKU, compute month-of-year qty shares (across all customers, all years).
    Returns list sorted by upcoming peak month (relative to today)."""
    sku_monthly: dict[str, dict[int, float]] = defaultdict(lambda: defaultdict(float))
    sku_meta: dict[str, dict] = {}
    sku_customers: dict[str, set] = defaultdict(set)
    for o in orders:
        for line in o.get("lines", []):
            sku = line["sku"]
            if sku in EXCLUDE_SKUS:
                continue
            sku_monthly[sku][o["month"]] += line["qty"]
            sku_customers[sku].add(o["customer_code"])
            if sku not in sku_meta:
                sku_meta[sku] = {
                    "name_en": line.get("name_en", ""),
                    "name_th": line.get("name_th", ""),
                    "unit": line.get("unit", ""),
                }

    today = date.today()
    seasonality = []
    for sku, monthly in sku_monthly.items():
        total = sum(monthly.values())
        if total < min_volume_kg:
            continue
        if len(sku_customers[sku]) < 2:
            continue  # too few customers — not a portfolio seasonal pattern
        monthly_share = {m: monthly[m] / total for m in range(1, 13) if monthly[m] > 0}
        peak_month = max(monthly_share, key=monthly_share.get)
        peak_share = monthly_share[peak_month]
        # Top 3 months as share of total
        top3 = sorted(monthly.values(), reverse=True)[:3]
        top3_share = sum(top3) / total
        # Months from today to peak (rolling)
        months_until_peak = (peak_month - today.month) % 12

        seasonality.append({
            "sku": sku,
            "name_en": sku_meta[sku]["name_en"],
            "name_th": sku_meta[sku]["name_th"],
            "unit": sku_meta[sku]["unit"],
            "total_qty_kg": round(total, 1),
            "n_customers": len(sku_customers[sku]),
            "peak_month": peak_month,
            "peak_share_pct": round(peak_share * 100, 1),
            "top3_share_pct": round(top3_share * 100, 1),
            "monthly_share": {m: round(v * 100, 1) for m, v in monthly_share.items()},
            "months_until_peak": months_until_peak,
            "is_seasonal": peak_share >= SEASONALITY_PEAK_THRESHOLD,
        })

    seasonality.sort(key=lambda s: (s["months_until_peak"], -s["total_qty_kg"]))
    return seasonality


# ---------- C. Predictive nudges ----------

def predictive_nudges(orders: list[dict], months_ahead: int = 3,
                      target_year: int = 2026, prior_year: int = 2025) -> dict[str, list[dict]]:
    """For each upcoming month, find customers who bought heavily in that month
    last year — pre-season pitch list."""
    today = date.today()
    upcoming = []
    y, m = today.year, today.month
    for _ in range(months_ahead):
        m += 1
        if m > 12:
            m = 1
            y += 1
        upcoming.append((y, m))

    by_customer_month: dict[str, dict[int, dict[str, float]]] = defaultdict(lambda: defaultdict(lambda: defaultdict(float)))
    sku_meta: dict[str, dict] = {}
    customer_currency: dict[str, str] = {}
    customer_name: dict[str, str] = {}
    for o in orders:
        if o["year"] != prior_year:
            continue
        code = o["customer_code"]
        m = o["month"]
        customer_currency.setdefault(code, o.get("currency"))
        customer_name.setdefault(code, o["customer_name"])
        for line in o.get("lines", []):
            if line.get("line_total") is None:
                continue
            sku = line["sku"]
            if sku in EXCLUDE_SKUS:
                continue
            by_customer_month[code][m][sku] += line["line_total"]
            if sku not in sku_meta:
                sku_meta[sku] = {"name_en": line.get("name_en", ""), "name_th": line.get("name_th", "")}

    # For each upcoming month, list customers + their last-year top SKUs in that month
    nudges: dict[str, list[dict]] = {}
    for (y, m) in upcoming:
        key = f"{y:04d}-{m:02d}"
        month_nudges = []
        for code, months_data in by_customer_month.items():
            if m not in months_data:
                continue
            sku_values = months_data[m]
            currency = customer_currency.get(code)
            min_v = min_value_for(currency)
            top_skus = sorted(sku_values.items(), key=lambda x: -x[1])
            top_skus = [(s, v) for s, v in top_skus if v >= min_v][:5]
            if not top_skus:
                continue
            month_nudges.append({
                "customer_code": code,
                "customer_name": customer_name.get(code, code),
                "currency": currency,
                "total_value_last_year": round(sum(v for _, v in top_skus), 2),
                "top_skus": [
                    {
                        "sku": s,
                        "name_en": sku_meta.get(s, {}).get("name_en", ""),
                        "name_th": sku_meta.get(s, {}).get("name_th", ""),
                        "value": round(v, 2),
                    }
                    for s, v in top_skus
                ],
            })
        month_nudges.sort(key=lambda x: -x["total_value_last_year"])
        nudges[key] = month_nudges
    return nudges


# ---------- markdown rendering ----------

def render_markdown(yoy_reports: list[dict], seasonality: list[dict],
                    nudges: dict[str, list[dict]], layer1_data: dict | None) -> str:
    today = date.today()
    l1_crit = set(c["code"] for c in (layer1_data or {}).get("critical", []))
    l1_warn = set(c["code"] for c in (layer1_data or {}).get("warning", []))

    lines = []
    lines.append(f"# 📅 Order Pattern Alert — Layer 4 (YoY & Seasonality) — {today.isoformat()}")
    lines.append("")
    lines.append(
        f"**YoY Coverage:** {len(yoy_reports)} customers eligible "
        f"(≥{MIN_OVERLAP_MONTHS} overlap months between {2026} and {2025})  |  "
        f"**Seasonality index:** {len(seasonality)} SKUs  |  "
        f"**Predictive nudges:** next {len(nudges)} months"
    )
    lines.append("")

    # ----- A: YoY -----
    yoy_reports = [r for r in yoy_reports if r and r.get("yoy")]
    crit_down = [r for r in yoy_reports if r["yoy"]["severity"] == "critical_down"]
    warn_down = [r for r in yoy_reports if r["yoy"]["severity"] == "warning_down"]
    crit_up = [r for r in yoy_reports if r["yoy"]["severity"] == "critical_up"]
    warn_up = [r for r in yoy_reports if r["yoy"]["severity"] == "warning_up"]
    flat = [r for r in yoy_reports if r["yoy"]["severity"] == "ok"]

    def per_ship_yoy(r):
        return r["yoy"].get("value_per_shipment_yoy_pct") or 0

    # Down trends first
    if crit_down or warn_down:
        lines.append(f"## 🔻 Customers DOWN YoY ({len(crit_down)} critical, {len(warn_down)} warning)")
        lines.append("")
        lines.append("_Severity uses **per-shipment** YoY (timeline-fair). Total YoY shown for context._")
        lines.append("")
        for r in sorted(crit_down + warn_down, key=per_ship_yoy):
            _render_yoy_customer(lines, r, l1_crit, l1_warn)
        lines.append("")

    if crit_up:
        lines.append(f"## 📈 Customers UP YoY (critical growth — investigate share-of-wallet) ({len(crit_up)})")
        lines.append("")
        for r in sorted(crit_up, key=lambda x: -per_ship_yoy(x)):
            _render_yoy_customer(lines, r, l1_crit, l1_warn)
        lines.append("")

    if warn_up:
        codes = ", ".join(
            f"{r['customer_code']} ({per_ship_yoy(r):+.0f}%/ship)" for r in warn_up
        )
        lines.append(f"## 🟢 Healthy growth ({len(warn_up)})")
        lines.append(f"_{codes}_")
        lines.append("")

    if flat:
        codes = ", ".join(
            f"{r['customer_code']} ({per_ship_yoy(r):+.0f}%/ship)" for r in flat
        )
        lines.append(f"## ✅ Flat YoY ({len(flat)} — within ±{int(CUSTOMER_YOY_MATERIAL*100)}% per-shipment)")
        lines.append(f"_{codes}_")
        lines.append("")

    # ----- B: Seasonality (upcoming peaks) -----
    upcoming_seasonal = [s for s in seasonality if s["is_seasonal"] and s["months_until_peak"] <= 3]
    if upcoming_seasonal:
        lines.append(f"## 🗓️ Upcoming seasonal peaks (next 3 months) — what to push when")
        lines.append("")
        lines.append(f"_Seasonality = SKU's peak month accounts for ≥{int(SEASONALITY_PEAK_THRESHOLD*100)}% of annual qty. "
                     f"Today = {today.isoformat()}_")
        lines.append("")
        lines.append("| Peak month | SKU | Name | Peak share | Top-3 share | # customers | Total qty (kg) |")
        lines.append("|------------|-----|------|-----------:|------------:|------------:|---------------:|")
        for s in upcoming_seasonal[:20]:
            month_name = ["", "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"][s["peak_month"]]
            name = s["name_th"] or s["name_en"] or s["sku"]
            lines.append(
                f"| **{month_name}** | `{s['sku']}` | {name} | {s['peak_share_pct']:.0f}% | "
                f"{s['top3_share_pct']:.0f}% | {s['n_customers']} | {s['total_qty_kg']:,.0f} |"
            )
        lines.append("")

    # ----- C: Predictive nudges -----
    for month_key, customer_list in nudges.items():
        if not customer_list:
            continue
        y, m = month_key.split("-")
        month_name = ["", "January", "February", "March", "April", "May", "June",
                      "July", "August", "September", "October", "November", "December"][int(m)]
        lines.append(f"## 🎯 Predictive nudge — {month_name} {y} (top 10 by last-year same-month value)")
        lines.append("")
        for n in customer_list[:10]:
            l1_label = ""
            if n["customer_code"] in l1_crit:
                l1_label = " 🔴"
            elif n["customer_code"] in l1_warn:
                l1_label = " 🟡"
            cur = n["currency"] or "?"
            top_skus_str = " · ".join(
                f"`{s['sku']}` {(s['name_th'] or s['name_en'] or s['sku'])[:25]} ({cur} {s['value']:,.0f})"
                for s in n["top_skus"][:3]
            )
            lines.append(
                f"- **{n['customer_code']}**{l1_label} ({n['customer_name'][:35]}) — "
                f"last year {month_name} bought {cur} {n['total_value_last_year']:,.0f}: "
                f"{top_skus_str}"
            )
        lines.append("")

    lines.append("---")
    lines.append(f"_Generated by `order-pattern-alerts/layer4_yoy.py` at {datetime.now().isoformat(timespec='seconds')}_")
    return "\n".join(lines)


def _render_yoy_customer(lines: list[str], r: dict, l1_crit: set, l1_warn: set) -> None:
    y = r["yoy"]
    l1_tag = ""
    if r["customer_code"] in l1_crit: l1_tag = " 🔴 L1 CRITICAL"
    elif r["customer_code"] in l1_warn: l1_tag = " 🟡 L1 WARNING"
    cur = r.get("currency") or "?"
    months_range = f"{min(y['overlap_months']):02d}-{max(y['overlap_months']):02d}"
    lines.append(
        f"### {r['customer_code']} — {r['customer_name']}{l1_tag}"
    )
    def fmt_pct(v):
        return f"{v:+.0f}%" if v is not None else "n/a"

    # Per-shipment is the FAIR comparison (timeline-normalized).
    # Total + shipment count shown as context to explain WHY value changed.
    lines.append(
        f"_Window: months {months_range} · "
        f"shipments {y['n_orders_prior']} → {y['n_orders_target']} ({fmt_pct(y['shipment_yoy_pct'])})_"
    )
    lines.append(
        f"_**Per-shipment** value: {cur} {y['value_per_shipment_prior']:,.0f} → "
        f"{y['value_per_shipment_target']:,.0f} (**{fmt_pct(y['value_per_shipment_yoy_pct'])}**) · "
        f"qty: {y['qty_per_shipment_prior']:,.0f} → {y['qty_per_shipment_target']:,.0f} kg "
        f"({fmt_pct(y['qty_per_shipment_yoy_pct'])})_"
    )
    lines.append(
        f"_Total value: {cur} {y['value_prior']:,.0f} → {y['value_target']:,.0f} ({fmt_pct(y['value_yoy_pct'])}) · "
        f"THB {y['value_prior_thb']:,.0f} → {y['value_target_thb']:,.0f}_"
    )
    lines.append("")
    if y["sku_signals"]:
        lines.append("Top SKU changes:")
        for s in y["sku_signals"][:5]:
            name = s["name_th"] or s["name_en"] or s["sku"]
            if s["type"] == "NEW_YOY":
                lines.append(f"  - 🟢 NEW  `{s['sku']}` {name} — {cur} 0 → {s['target_value']:,.0f}")
            elif s["type"] == "LOST_YOY":
                lines.append(f"  - 🔴 LOST `{s['sku']}` {name} — {cur} {s['prior_value']:,.0f} → 0")
            else:
                arrow = "📈" if s["type"] == "UP_YOY" else "📉"
                lines.append(f"  - {arrow} {s['yoy_pct']:+.0f}% `{s['sku']}` {name} — "
                             f"{cur} {s['prior_value']:,.0f} → {s['target_value']:,.0f}")
        if y["sku_signals_total"] > 5:
            lines.append(f"  - _… and {y['sku_signals_total'] - 5} more SKU signals (see JSON)_")
    lines.append("")


# ---------- main ----------

def main():
    if not ORDERS_JSONL.exists():
        print("ERROR: orders.jsonl not found.", file=sys.stderr)
        sys.exit(1)

    customer_filter = None
    for i, arg in enumerate(sys.argv):
        if arg == "--customer" and i + 1 < len(sys.argv):
            customer_filter = sys.argv[i + 1]

    orders = load_orders()
    profiles = load_profiles()

    # Group orders by customer
    by_customer: dict[str, list[dict]] = defaultdict(list)
    for o in orders:
        if o["customer_code"] in ("VD", "NZT"):
            continue
        by_customer[o["customer_code"]].append(o)

    yoy_reports = []
    for code in sorted(by_customer.keys()):
        if customer_filter and code != customer_filter:
            continue
        prof = profiles.get(code)
        if not prof:
            continue
        yoy = yoy_for_customer(by_customer[code])
        yoy_reports.append({
            "customer_code": code,
            "customer_name": prof["customer_name"],
            "region": prof["region"],
            "currency": prof.get("currency"),
            "tier": prof.get("revenue_tier"),
            "yoy": yoy,
        })

    seasonality = [] if customer_filter else build_seasonality_index(orders)
    nudges = {} if customer_filter else predictive_nudges(orders)

    today_str = date.today().isoformat()
    layer1_data = None
    l1_json = ALERTS_DIR / f"layer1_{today_str}.json"
    if l1_json.exists():
        try:
            layer1_data = json.loads(l1_json.read_text())
        except Exception:
            pass

    report_md = render_markdown(yoy_reports, seasonality, nudges, layer1_data)
    summary = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "today": today_str,
        "customer_filter": customer_filter,
        "yoy_reports": yoy_reports,
        "seasonality": seasonality,
        "nudges": nudges,
    }

    ALERTS_DIR.mkdir(parents=True, exist_ok=True)
    suffix = f"_{customer_filter}" if customer_filter else ""
    md_path = ALERTS_DIR / f"layer4_{today_str}{suffix}.md"
    json_path = ALERTS_DIR / f"layer4_{today_str}{suffix}.json"
    md_path.write_text(report_md, encoding="utf-8")
    json_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    if "--quiet" in sys.argv:
        pass
    elif "--json" in sys.argv:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(report_md)

    print(f"\n→ Saved:\n  {md_path}\n  {json_path}", file=sys.stderr)


if __name__ == "__main__":
    main()
