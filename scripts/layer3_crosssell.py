#!/usr/bin/env python3
"""
layer3_crosssell.py — Layer 3 of order-pattern-alerts skill.

For each customer, find SKUs that are widely adopted by their REGIONAL PEERS
but the target customer has never (or barely) bought. These are cross-sell
opportunities backed by peer evidence ("8 of 12 peers in your region buy this").

Output:
  ~/Desktop/Order_Freshpoint/_analytics/alerts/layer3_{YYYY-MM-DD}.md
  ~/Desktop/Order_Freshpoint/_analytics/alerts/layer3_{YYYY-MM-DD}.json

Usage:
  python3 layer3_crosssell.py                 # full portfolio
  python3 layer3_crosssell.py --customer FFV  # one customer drill-down
  python3 layer3_crosssell.py --json
  python3 layer3_crosssell.py --quiet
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

# Tunable parameters
MIN_PEERS = 3                  # need at least N peers in region to make recommendations
MIN_TARGET_ORDERS = 5          # don't recommend for tiny-history customers
MIN_PEER_PENETRATION = 0.5     # SKU must be in ≥50% of peer purchases to be "established"
HIGH_PENETRATION = 0.75        # SKU in ≥75% peer purchases → strong signal
UNDERWEIGHT_THRESHOLD = 0.2    # if target buys < 20% of peer-avg → "underweight" (still recommend)
TOP_N_RECS = 10                # recommendations per customer

# Reuse exclusions from Layer 2 design
EXCLUDE_SKUS = {
    "1217",   # service charge, not a product
}

# Tiers to consider as peers (exclude tiny customers with thin baselines)
PEER_TIERS = {"XL", "L", "M"}


def load_orders() -> list[dict]:
    return [json.loads(line) for line in ORDERS_JSONL.read_text(encoding="utf-8").splitlines() if line.strip()]


def load_profiles() -> dict[str, dict]:
    profs = {}
    for p in PROFILES_DIR.glob("*.json"):
        if p.name.startswith("_"):
            continue
        data = json.loads(p.read_text())
        profs[data["customer_code"]] = data
    return profs


def aggregate_value_per_customer(orders: list[dict]) -> dict[str, dict[str, dict]]:
    """Returns {customer_code: {sku: {value, value_thb, qty, name_en, name_th, unit}}}"""
    out: dict[str, dict[str, dict]] = defaultdict(lambda: defaultdict(lambda: {"value": 0.0, "value_thb": 0.0, "qty": 0.0, "name_en": "", "name_th": "", "unit": ""}))
    for o in orders:
        code = o["customer_code"]
        for line in o.get("lines", []):
            sku = line["sku"]
            entry = out[code][sku]
            entry["qty"] += line["qty"]
            if line.get("line_total"):
                entry["value"] += line["line_total"]
            if line.get("line_total_thb"):
                entry["value_thb"] += line["line_total_thb"]
            if not entry["name_en"] and line.get("name_en"):
                entry["name_en"] = line["name_en"]
            if not entry["name_th"] and line.get("name_th"):
                entry["name_th"] = line["name_th"]
            if not entry["unit"] and line.get("unit"):
                entry["unit"] = line["unit"]
    return {code: dict(skus) for code, skus in out.items()}


def find_peers(target_code: str, profiles: dict[str, dict]) -> list[dict]:
    """Same-region peers, active enough, in peer tier set."""
    target = profiles.get(target_code)
    if not target:
        return []
    target_region = target["region"]
    peers = [
        p for code, p in profiles.items()
        if code != target_code
        and p["region"] == target_region
        and p["total_orders"] >= MIN_TARGET_ORDERS
        and p.get("revenue_tier") in PEER_TIERS
    ]
    return peers


def build_recommendations(target_code: str, profiles: dict[str, dict],
                          customer_skus: dict[str, dict[str, dict]]) -> dict | None:
    target = profiles.get(target_code)
    if not target:
        return None
    if target["total_orders"] < MIN_TARGET_ORDERS:
        return None

    peers = find_peers(target_code, profiles)
    if len(peers) < MIN_PEERS:
        return {
            "customer_code": target_code,
            "customer_name": target["customer_name"],
            "region": target["region"],
            "currency": target.get("currency"),
            "tier": target.get("revenue_tier"),
            "peers": [],
            "recommendations": [],
            "skip_reason": f"only {len(peers)} peers in {target['region']} — need ≥{MIN_PEERS}",
        }

    target_skus = customer_skus.get(target_code, {})
    target_currency = target.get("currency")

    # Aggregate ACROSS ALL REGION peers (for penetration signal — currency-agnostic)
    sku_peer_count: dict[str, int] = defaultdict(int)
    sku_peer_codes: dict[str, list[str]] = defaultdict(list)
    sku_peer_value_thb: dict[str, float] = defaultdict(float)  # cross-currency avg via THB
    sku_meta: dict[str, dict] = {}

    # Aggregate SEPARATELY for same-currency peers (for $ comparison — native currency parity)
    sku_sc_count: dict[str, int] = defaultdict(int)
    sku_sc_value: dict[str, float] = defaultdict(float)
    n_same_currency_peers = sum(1 for p in peers if p.get("currency") == target_currency)

    for peer in peers:
        peer_code = peer["customer_code"]
        peer_skus = customer_skus.get(peer_code, {})
        is_same_currency = peer.get("currency") == target_currency
        for sku, data in peer_skus.items():
            if data["value"] <= 0:
                continue
            sku_peer_count[sku] += 1
            sku_peer_codes[sku].append(peer_code)
            sku_peer_value_thb[sku] += data.get("value_thb", 0)
            if is_same_currency:
                sku_sc_count[sku] += 1
                sku_sc_value[sku] += data["value"]
            if sku not in sku_meta:
                sku_meta[sku] = {
                    "name_en": data["name_en"],
                    "name_th": data["name_th"],
                    "unit": data["unit"],
                }

    n_peers = len(peers)
    recs: list[dict] = []
    for sku, peer_count in sku_peer_count.items():
        if sku in EXCLUDE_SKUS:
            continue
        penetration = peer_count / n_peers
        if penetration < MIN_PEER_PENETRATION:
            continue

        # Same-currency average (only if data exists)
        sc_count = sku_sc_count.get(sku, 0)
        if sc_count > 0:
            peer_avg_value = sku_sc_value[sku] / sc_count
        else:
            peer_avg_value = None  # can't compute meaningful $ in target's currency

        target_value = target_skus.get(sku, {}).get("value", 0)

        # Gap determination (use peer_avg_value if available; otherwise rely on never-bought signal)
        if target_value == 0:
            gap = "never_bought"
        elif peer_avg_value is not None and target_value < peer_avg_value * UNDERWEIGHT_THRESHOLD:
            gap = "underweight"
        else:
            continue  # target already buys significant amount (or no $ benchmark to compare)

        meta = sku_meta.get(sku, {})
        # Cross-currency avg in THB (always available)
        peer_avg_value_thb = sku_peer_value_thb[sku] / peer_count if peer_count > 0 else 0

        # Impact score uses THB (cross-currency comparable) for ranking
        impact = penetration * peer_avg_value_thb
        recs.append({
            "sku": sku,
            "name_en": meta.get("name_en", ""),
            "name_th": meta.get("name_th", ""),
            "unit": meta.get("unit", ""),
            "peer_count": peer_count,
            "n_peers": n_peers,
            "peer_penetration_pct": round(penetration * 100, 1),
            "peer_avg_value": round(peer_avg_value, 2) if peer_avg_value is not None else None,
            "peer_avg_value_basis_n": sc_count,  # how many same-currency peers contributed
            "peer_avg_value_thb": round(peer_avg_value_thb, 2),  # cross-currency avg
            "peer_codes": sorted(sku_peer_codes[sku]),
            "gap": gap,
            "target_existing_value": round(target_value, 2),
            "impact_score": impact,
        })

    recs.sort(key=lambda r: -r["impact_score"])

    return {
        "customer_code": target_code,
        "customer_name": target["customer_name"],
        "region": target["region"],
        "currency": target.get("currency"),
        "tier": target.get("revenue_tier"),
        "peers": [p["customer_code"] for p in peers],
        "n_peers": n_peers,
        "recommendations": recs[:TOP_N_RECS],
        "total_candidates": len(recs),
    }


def render_markdown(reports: list[dict], layer1_data: dict | None) -> str:
    today = date.today()
    l1_crit = set(c["code"] for c in (layer1_data or {}).get("critical", []))
    l1_warn = set(c["code"] for c in (layer1_data or {}).get("warning", []))

    # Group reports by region
    by_region: dict[str, list[dict]] = defaultdict(list)
    for r in reports:
        if r:
            by_region[r["region"]].append(r)

    n_with_recs = sum(1 for r in reports if r and r.get("recommendations"))
    n_skipped = sum(1 for r in reports if r and r.get("skip_reason"))

    lines = []
    lines.append(f"# 💡 Order Pattern Alert — Layer 3 (Cross-sell) — {today.isoformat()}")
    lines.append("")
    lines.append(
        f"**Coverage:** {len(reports)} customers analyzed  |  "
        f"**With recs:** {n_with_recs}  |  "
        f"**Skipped (too few peers):** {n_skipped}"
    )
    lines.append("")
    lines.append("_Peer group = same region, ≥5 orders, tier XL/L/M. "
                 "Recs = SKUs widely adopted by peers (≥50% penetration) that target "
                 "has never bought (or buys <20% of peer average)._")
    lines.append("")

    for region in sorted(by_region.keys()):
        region_reports = by_region[region]
        n_total = len(region_reports)
        n_active = sum(1 for r in region_reports if r.get("recommendations"))
        lines.append(f"## {region} ({n_active}/{n_total} customers have cross-sell opportunities)")
        lines.append("")

        # Sort within region: customers with most/highest-impact recs first;
        # surface L1-flagged accounts separately as context
        region_reports.sort(key=lambda r: -sum(rec.get("impact_score", 0) for rec in r.get("recommendations", [])))

        for r in region_reports:
            recs = r.get("recommendations", [])
            if not recs:
                if r.get("skip_reason"):
                    lines.append(f"- **{r['customer_code']}** ({r['customer_name']}) — _skipped: {r['skip_reason']}_")
                else:
                    lines.append(f"- **{r['customer_code']}** ({r['customer_name']}) — _no cross-sell gap (buys most peer staples already)_")
                continue

            l1_label = ""
            if r["customer_code"] in l1_crit:
                l1_label = "  🔴 _L1 CRITICAL — use as save-call context_"
            elif r["customer_code"] in l1_warn:
                l1_label = "  🟡 _L1 WARNING_"

            lines.append(
                f"### {r['customer_code']} — {r['customer_name']} "
                f"(Tier {r['tier']}, {r['currency'] or '?'})"
            )
            if l1_label:
                lines.append(l1_label)
            lines.append(f"_Peers ({r['n_peers']}): {', '.join(r['peers'])}_")
            lines.append("")
            for i, rec in enumerate(recs, 1):
                name = rec.get("name_th") or rec.get("name_en") or rec["sku"]
                badge = "💡" if rec["gap"] == "never_bought" else "⚠️"
                gap_text = "**never bought**" if rec["gap"] == "never_bought" else (
                    f"buys only **{rec['target_existing_value']:,.0f}** "
                    f"(< 20% of peer avg)"
                )
                # Peer evidence: penetration is always meaningful; value only if same-currency data
                peer_evidence = (
                    f"**{rec['peer_count']}/{rec['n_peers']} peers buy** "
                    f"({rec['peer_penetration_pct']:.0f}%)"
                )
                if rec["peer_avg_value"] is not None:
                    peer_evidence += (
                        f", avg {r['currency'] or '?'} "
                        f"{rec['peer_avg_value']:,.0f}/peer "
                        f"(n={rec['peer_avg_value_basis_n']} same-currency)"
                    )
                lines.append(
                    f"{i}. {badge} `{rec['sku']}` {name} — {peer_evidence}; "
                    f"you {gap_text}"
                )
            if r["total_candidates"] > TOP_N_RECS:
                lines.append(f"   _… and {r['total_candidates'] - TOP_N_RECS} more candidates (see JSON)_")
            lines.append("")

    lines.append("---")
    lines.append(f"_Generated by `order-pattern-alerts/layer3_crosssell.py` at {datetime.now().isoformat(timespec='seconds')}_")
    return "\n".join(lines)


def main():
    if not ORDERS_JSONL.exists():
        print("ERROR: orders.jsonl not found. Run extract_orders.py first.", file=sys.stderr)
        sys.exit(1)
    if not PROFILES_DIR.exists():
        print("ERROR: profiles dir not found. Run build_profile.py first.", file=sys.stderr)
        sys.exit(1)

    customer_filter = None
    for i, arg in enumerate(sys.argv):
        if arg == "--customer" and i + 1 < len(sys.argv):
            customer_filter = sys.argv[i + 1]

    orders = load_orders()
    profiles = load_profiles()
    customer_skus = aggregate_value_per_customer(orders)

    reports = []
    for code in sorted(profiles.keys()):
        if customer_filter and code != customer_filter:
            continue
        rep = build_recommendations(code, profiles, customer_skus)
        if rep:
            reports.append(rep)

    # Cross-link with Layer 1
    today_str = date.today().isoformat()
    layer1_data = None
    l1_json = ALERTS_DIR / f"layer1_{today_str}.json"
    if l1_json.exists():
        try:
            layer1_data = json.loads(l1_json.read_text())
        except Exception:
            pass

    report_md = render_markdown(reports, layer1_data)
    summary = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "today": today_str,
        "customer_filter": customer_filter,
        "customer_count": len(reports),
        "reports": reports,
    }

    ALERTS_DIR.mkdir(parents=True, exist_ok=True)
    suffix = f"_{customer_filter}" if customer_filter else ""
    md_path = ALERTS_DIR / f"layer3_{today_str}{suffix}.md"
    json_path = ALERTS_DIR / f"layer3_{today_str}{suffix}.json"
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
