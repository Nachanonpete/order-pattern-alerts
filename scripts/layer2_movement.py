#!/usr/bin/env python3
"""
layer2_movement.py — Layer 2 of order-pattern-alerts skill.

For each customer, compare SKU mix in the most-recent orders vs the baseline
(all earlier orders) to detect actionable product-level signals:

  🔴 STOPPED   SKU was in ≥50% of baseline orders → absent from recent 3
  🟡 DROP      qty/order dropped ≥50% vs baseline (baseline penetration ≥30%)
  🟢 NEW       SKU appears in recent orders, not in any baseline order
  📈 RISING    qty/order grew ≥30% AND has meaningful value

Output:
  ~/Desktop/Order_Freshpoint/_analytics/alerts/layer2_{YYYY-MM-DD}.md
  ~/Desktop/Order_Freshpoint/_analytics/alerts/layer2_{YYYY-MM-DD}.json

Usage:
  python3 layer2_movement.py                 # full portfolio scan
  python3 layer2_movement.py --customer KWA  # one customer drill-down
  python3 layer2_movement.py --json          # JSON to stdout
  python3 layer2_movement.py --quiet         # only write files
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

# Tunable thresholds
RECENT_N = 3                # how many recent orders form the "recent window"
MIN_ORDERS_FOR_ANALYSIS = 5 # need at least baseline+recent
STOPPED_PENETRATION_MIN = 0.5    # baseline penetration to flag STOPPED
STOPPED_PENETRATION_CRITICAL = 0.7
DROP_QTY_THRESHOLD = -0.5         # ≥ 50% drop
DROP_QTY_CRITICAL = -0.7          # ≥ 70% drop
DROP_PENETRATION_MIN = 0.3        # baseline penetration to flag DROP
RISING_QTY_THRESHOLD = 0.5        # ≥ 50% growth (tightened from 0.3)
NEW_MIN_RECENT_ORDERS = 1         # must appear in at least N recent orders
NEW_MIN_QTY = 1.0                 # to filter accidental tiny additions

# Minimum value to flag a signal — keep cross-currency parity at ~USD 500.
# STOPPED/DROP look at BASELINE value (how big the SKU was). RISING looks at RECENT value.
MIN_VALUE_BY_CURRENCY = {
    "USD": 500,    "EUR": 500,    "GBP": 400,    "CHF": 450,
    "CAD": 700,    "JPY": 75000,  "SGD": 675,    "THB": 17000,
    "AED": 1800,   "SAR": 1875,   "KWD": 150,    "BHD": 190,
}
DEFAULT_MIN_VALUE = 500   # fallback if currency unknown

# Non-product SKU codes to exclude (service fees, charges, samples, etc.)
EXCLUDE_SKUS = {
    "1217",   # ค่าใช้จ่ายเพิ่มเติม : ค่าเครื่อง — service charge, not a product
}


def min_value_for(currency: str | None) -> float:
    return MIN_VALUE_BY_CURRENCY.get(currency or "", DEFAULT_MIN_VALUE)


# ---------- helpers ----------

def load_orders() -> list[dict]:
    orders = []
    with ORDERS_JSONL.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                orders.append(json.loads(line))
    return orders


def aggregate_skus(window: list[dict]) -> tuple[dict[str, dict], int]:
    """Compute per-SKU stats over a list of orders."""
    qty: dict[str, float] = defaultdict(float)
    value: dict[str, float] = defaultdict(float)
    value_thb: dict[str, float] = defaultdict(float)
    occur: dict[str, int] = defaultdict(int)
    n = len(window)
    for o in window:
        seen = set()
        for line in o.get("lines", []):
            sku = line["sku"]
            qty[sku] += line["qty"]
            if line.get("line_total") is not None:
                value[sku] += line["line_total"]
            if line.get("line_total_thb") is not None:
                value_thb[sku] += line["line_total_thb"]
            if sku not in seen:
                occur[sku] += 1
                seen.add(sku)
    out: dict[str, dict] = {}
    for sku in qty:
        out[sku] = {
            "total_qty": qty[sku],
            "total_value": value[sku],
            "total_value_thb": value_thb[sku],
            "avg_qty_per_order": qty[sku] / n if n else 0,
            "penetration": occur[sku] / n if n else 0,
            "order_count": occur[sku],
        }
    return out, n


def build_sku_meta(all_orders_for_customer: list[dict]) -> dict[str, dict]:
    """Build {sku: {name_en, name_th, unit}} from order history line items."""
    meta: dict[str, dict] = {}
    for o in all_orders_for_customer:
        for line in o.get("lines", []):
            sku = line["sku"]
            if sku not in meta or not meta[sku].get("name_en"):
                meta[sku] = {
                    "name_en": line.get("name_en", ""),
                    "name_th": line.get("name_th", ""),
                    "unit": line.get("unit", ""),
                }
    return meta


# ---------- analysis ----------

def analyze_customer(orders: list[dict]) -> dict | None:
    """Return movement signals for one customer's orders (sorted by date asc)."""
    if len(orders) < MIN_ORDERS_FOR_ANALYSIS:
        return None
    orders_sorted = sorted(
        orders,
        key=lambda o: o.get("order_date") or f"{o['year']:04d}-{o['month']:02d}-01",
    )
    # Recent = last RECENT_N orders; Baseline = everything before
    recent_n = min(RECENT_N, max(1, len(orders_sorted) // 3))
    recent = orders_sorted[-recent_n:]
    baseline = orders_sorted[:-recent_n]
    if not baseline:
        return None

    base_stats, n_base = aggregate_skus(baseline)
    rec_stats, n_rec = aggregate_skus(recent)
    sku_meta = build_sku_meta(orders_sorted)

    currency = orders_sorted[0].get("currency")
    min_val = min_value_for(currency)

    signals: list[dict] = []
    all_skus = set(base_stats) | set(rec_stats)

    for sku in all_skus:
        if sku in EXCLUDE_SKUS:
            continue
        b = base_stats.get(sku)
        r = rec_stats.get(sku)
        name = sku_meta.get(sku, {})

        # STOPPED — was habitual AND materially valuable, now gone
        if b and not r:
            if b["penetration"] >= STOPPED_PENETRATION_MIN and b["total_value"] >= min_val:
                severity = "critical" if b["penetration"] >= STOPPED_PENETRATION_CRITICAL else "warning"
                signals.append({
                    "type": "STOPPED",
                    "severity": severity,
                    "sku": sku, "name_en": name.get("name_en", ""), "name_th": name.get("name_th", ""),
                    "baseline_penetration_pct": round(b["penetration"] * 100, 1),
                    "baseline_avg_qty": round(b["avg_qty_per_order"], 2),
                    "baseline_total_value": round(b["total_value"], 2),
                    "baseline_total_value_thb": round(b["total_value_thb"], 2),
                    "recent_orders": n_rec, "baseline_orders": n_base,
                    "impact_score": b["total_value"] * b["penetration"],
                    "impact_score_thb": b["total_value_thb"] * b["penetration"],  # cross-currency rank
                })

        # NEW — recently arrived, no history (kept lenient — informational)
        elif r and not b:
            if r["order_count"] >= NEW_MIN_RECENT_ORDERS and r["total_qty"] >= NEW_MIN_QTY:
                signals.append({
                    "type": "NEW",
                    "severity": "info",
                    "sku": sku, "name_en": name.get("name_en", ""), "name_th": name.get("name_th", ""),
                    "recent_total_qty": round(r["total_qty"], 2),
                    "recent_total_value": round(r["total_value"], 2),
                    "recent_penetration_pct": round(r["penetration"] * 100, 1),
                    "recent_orders": n_rec, "baseline_orders": n_base,
                    "impact_score": r["total_value"],
                })

        # DROP or RISING — present in both, qty changed
        elif b and r:
            b_avg = b["avg_qty_per_order"]
            r_avg = r["avg_qty_per_order"]
            if b_avg <= 0:
                continue
            change = (r_avg - b_avg) / b_avg

            # DROP — gate on baseline value (how much $ relationship is at risk)
            if (change <= DROP_QTY_THRESHOLD
                and b["penetration"] >= DROP_PENETRATION_MIN
                and b["total_value"] >= min_val):
                severity = "critical" if change <= DROP_QTY_CRITICAL else "warning"
                signals.append({
                    "type": "DROP",
                    "severity": severity,
                    "sku": sku, "name_en": name.get("name_en", ""), "name_th": name.get("name_th", ""),
                    "baseline_avg_qty": round(b_avg, 2),
                    "recent_avg_qty": round(r_avg, 2),
                    "change_pct": round(change * 100, 1),
                    "baseline_penetration_pct": round(b["penetration"] * 100, 1),
                    "baseline_total_value": round(b["total_value"], 2),
                    "baseline_total_value_thb": round(b["total_value_thb"], 2),
                    "recent_total_value": round(r["total_value"], 2),
                    "recent_total_value_thb": round(r["total_value_thb"], 2),
                    "recent_orders": n_rec, "baseline_orders": n_base,
                    "impact_score": b["total_value"] * abs(change),
                    "impact_score_thb": b["total_value_thb"] * abs(change),
                })

            # RISING — gate on recent value (real $ momentum, not tiny-base noise)
            elif change >= RISING_QTY_THRESHOLD and r["total_value"] >= min_val:
                signals.append({
                    "type": "RISING",
                    "severity": "info",
                    "sku": sku, "name_en": name.get("name_en", ""), "name_th": name.get("name_th", ""),
                    "baseline_avg_qty": round(b_avg, 2),
                    "recent_avg_qty": round(r_avg, 2),
                    "change_pct": round(change * 100, 1),
                    "recent_total_value": round(r["total_value"], 2),
                    "recent_total_value_thb": round(r["total_value_thb"], 2),
                    "recent_orders": n_rec, "baseline_orders": n_base,
                    "impact_score": r["total_value"] * change,
                    "impact_score_thb": r["total_value_thb"] * change,
                })

    signals.sort(key=lambda s: -s.get("impact_score", 0))

    return {
        "customer_code": orders_sorted[0]["customer_code"],
        "customer_name": orders_sorted[0]["customer_name"],
        "region": orders_sorted[0]["region"],
        "currency": orders_sorted[0].get("currency"),
        "baseline_orders": n_base,
        "recent_orders": n_rec,
        "baseline_window": [
            baseline[0].get("order_date", baseline[0]["year"]),
            baseline[-1].get("order_date", baseline[-1]["year"]),
        ],
        "recent_window": [
            recent[0].get("order_date", recent[0]["year"]),
            recent[-1].get("order_date", recent[-1]["year"]),
        ],
        "signals": signals,
        "counts": {
            "stopped": sum(1 for s in signals if s["type"] == "STOPPED"),
            "drop": sum(1 for s in signals if s["type"] == "DROP"),
            "new": sum(1 for s in signals if s["type"] == "NEW"),
            "rising": sum(1 for s in signals if s["type"] == "RISING"),
        },
    }


# ---------- markdown rendering ----------

def emoji_for(sig_type: str, severity: str) -> str:
    if sig_type == "STOPPED":
        return "🔴" if severity == "critical" else "🟠"
    if sig_type == "DROP":
        return "🟡" if severity == "critical" else "🟨"
    if sig_type == "NEW":
        return "🟢"
    if sig_type == "RISING":
        return "📈"
    return "•"


def render_signal(s: dict) -> str:
    name = s.get("name_th") or s.get("name_en") or s["sku"]
    emoji = emoji_for(s["type"], s["severity"])
    if s["type"] == "STOPPED":
        return (
            f"  - {emoji} **STOPPED** `{s['sku']}` {name} — เคยอยู่ใน "
            f"{s['baseline_penetration_pct']:.0f}% ของ {s['baseline_orders']} order baseline "
            f"(avg {s['baseline_avg_qty']} kg/order, value ~{s['baseline_total_value']:,.0f}) "
            f"→ **หายไปจาก {s['recent_orders']} order ล่าสุด**"
        )
    if s["type"] == "DROP":
        return (
            f"  - {emoji} **DROP {s['change_pct']:+.0f}%** `{s['sku']}` {name} — "
            f"baseline {s['baseline_avg_qty']} kg/order → recent {s['recent_avg_qty']} kg/order "
            f"(เคยอยู่ใน {s['baseline_penetration_pct']:.0f}% ของ order)"
        )
    if s["type"] == "NEW":
        return (
            f"  - {emoji} **NEW** `{s['sku']}` {name} — เพิ่งเริ่มสั่ง: "
            f"{s['recent_total_qty']} kg "
            f"(value ~{s['recent_total_value']:,.0f}) ใน {s['recent_orders']} order ล่าสุด"
        )
    if s["type"] == "RISING":
        return (
            f"  - {emoji} **RISING +{s['change_pct']:.0f}%** `{s['sku']}` {name} — "
            f"baseline {s['baseline_avg_qty']} → recent {s['recent_avg_qty']} kg/order "
            f"(recent value ~{s['recent_total_value']:,.0f})"
        )
    return ""


def build_markdown(customer_reports: list[dict], layer1_data: dict | None) -> str:
    today = date.today()
    # Layer 1 critical/warning codes for cross-linking
    l1_crit = set(c["code"] for c in (layer1_data or {}).get("critical", []))
    l1_warn = set(c["code"] for c in (layer1_data or {}).get("warning", []))

    # Filter to customers with at least one signal
    active = [r for r in customer_reports if r and r["signals"]]
    portfolio_n = len([r for r in customer_reports if r])

    # Aggregate counts
    total_signals = defaultdict(int)
    for r in active:
        for k, v in r["counts"].items():
            total_signals[k] += v

    lines = []
    lines.append(f"# 🎯 Order Pattern Alert — Layer 2 (Product Movement) — {today.isoformat()}")
    lines.append("")
    lines.append(
        f"**Coverage:** {portfolio_n}/{len(customer_reports)} customers analyzed "
        f"(need ≥{MIN_ORDERS_FOR_ANALYSIS} orders)  |  "
        f"**Customers with signals:** {len(active)}"
    )
    lines.append("")
    lines.append(
        f"**Signal totals:** "
        f"🔴 {total_signals['stopped']} STOPPED  |  "
        f"🟡 {total_signals['drop']} DROP  |  "
        f"🟢 {total_signals['new']} NEW  |  "
        f"📈 {total_signals['rising']} RISING"
    )
    lines.append("")
    lines.append("_Recent window = last 3 orders. Baseline = all earlier orders. "
                 "Higher impact_score signals shown first within each customer._")
    lines.append("")

    # Sort customers by: Layer 1 critical first, then by total impact (THB — cross-currency comparable)
    def cust_rank(r):
        l1_flag = 0 if r["customer_code"] in l1_crit else (1 if r["customer_code"] in l1_warn else 2)
        impact = -sum(s.get("impact_score_thb", s.get("impact_score", 0)) for s in r["signals"])
        return (l1_flag, impact)
    active.sort(key=cust_rank)

    # Section: customers cross-flagged by Layer 1
    flagged = [r for r in active if r["customer_code"] in l1_crit or r["customer_code"] in l1_warn]
    others = [r for r in active if r not in flagged]

    if flagged:
        lines.append(f"## 🚨 Cross-flagged by Layer 1 ({len(flagged)} — โทรพร้อมถามเรื่องนี้ด้วย)")
        lines.append("")
        for r in flagged:
            l1_label = "🔴 L1 CRITICAL" if r["customer_code"] in l1_crit else "🟡 L1 WARNING"
            _render_customer_block(lines, r, l1_label)

    if others:
        lines.append(f"## 📋 Other customers with movement ({len(others)})")
        lines.append("")
        for r in others:
            _render_customer_block(lines, r, None)

    if not active:
        lines.append("_(no actionable product-movement signals — all customers ordering similar mix)_")

    lines.append("---")
    lines.append(f"_Generated by `order-pattern-alerts/layer2_movement.py` at {datetime.now().isoformat(timespec='seconds')}_")
    return "\n".join(lines)


def _render_customer_block(lines: list[str], r: dict, l1_label: str | None) -> None:
    header = f"### {r['customer_code']} — {r['customer_name']}"
    if l1_label:
        header += f"   ({l1_label})"
    lines.append(header)
    counts = r["counts"]
    summary_parts = []
    if counts["stopped"]: summary_parts.append(f"🔴 {counts['stopped']} STOPPED")
    if counts["drop"]: summary_parts.append(f"🟡 {counts['drop']} DROP")
    if counts["new"]: summary_parts.append(f"🟢 {counts['new']} NEW")
    if counts["rising"]: summary_parts.append(f"📈 {counts['rising']} RISING")
    lines.append(
        f"_{r['region']} · {r['currency'] or '?'} · "
        f"baseline {r['baseline_orders']} orders · recent {r['recent_orders']} orders "
        f"· signals: {' '.join(summary_parts)}_"
    )
    lines.append("")
    # Show up to top 8 signals per customer (by impact)
    for s in r["signals"][:8]:
        lines.append(render_signal(s))
    if len(r["signals"]) > 8:
        lines.append(f"  - _… and {len(r['signals']) - 8} more signals (see JSON)_")
    lines.append("")


# ---------- main ----------

def main():
    if not ORDERS_JSONL.exists():
        print("ERROR: orders.jsonl not found. Run extract_orders.py first.", file=sys.stderr)
        sys.exit(1)

    # Optional: filter to one customer
    customer_filter = None
    for i, arg in enumerate(sys.argv):
        if arg == "--customer" and i + 1 < len(sys.argv):
            customer_filter = sys.argv[i + 1]

    all_orders = load_orders()
    # Group by customer
    by_customer: dict[str, list[dict]] = defaultdict(list)
    for o in all_orders:
        if o["customer_code"] in ("VD", "NZT"):
            continue
        by_customer[o["customer_code"]].append(o)

    # Run analysis
    reports = []
    for code, orders in by_customer.items():
        if customer_filter and code != customer_filter:
            continue
        rep = analyze_customer(orders)
        if rep:
            reports.append(rep)

    # Try to load Layer 1 output for cross-linking
    layer1_data = None
    today_str = date.today().isoformat()
    l1_json = ALERTS_DIR / f"layer1_{today_str}.json"
    if l1_json.exists():
        try:
            layer1_data = json.loads(l1_json.read_text())
        except Exception:
            pass

    report_md = build_markdown(reports, layer1_data)
    summary = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "today": today_str,
        "customer_count": len(reports),
        "customer_filter": customer_filter,
        "reports": reports,
    }

    ALERTS_DIR.mkdir(parents=True, exist_ok=True)
    suffix = f"_{customer_filter}" if customer_filter else ""
    md_path = ALERTS_DIR / f"layer2_{today_str}{suffix}.md"
    json_path = ALERTS_DIR / f"layer2_{today_str}{suffix}.json"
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
