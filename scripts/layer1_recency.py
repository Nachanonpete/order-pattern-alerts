#!/usr/bin/env python3
"""
layer1_recency.py — Layer 1 of order-pattern-alerts skill.

Scans all customer profiles and flags those whose actual ship cadence has
diverged from their baseline. Outputs Markdown alert report sorted by severity
weighted by business impact (tier × revenue).

Usage:
  python3 layer1_recency.py           # print Markdown report to stdout
  python3 layer1_recency.py --json    # print JSON summary instead
  python3 layer1_recency.py --quiet   # only save files, no stdout

Severity logic (from user-approved Phase 1 design):
  late_ratio = days_since_last_order / expected_interval_days
  Per tier, ratio at which severity escalates:
    XL: critical 1.5x, warning 1.0x
    L:  critical 2.0x, warning 1.5x
    M:  critical 3.0x, warning 2.0x
    S:  critical 5.0x, warning 3.0x
"""

from __future__ import annotations

import json
import sys
from datetime import date, datetime
from pathlib import Path

ANALYTICS = Path.home() / "Desktop" / "Order_Freshpoint" / "_analytics"
PROFILES_DIR = ANALYTICS / "profiles"
ALERTS_DIR = ANALYTICS / "alerts"

# Severity thresholds per tier
THRESHOLDS = {
    "XL": {"critical": 1.5, "warning": 1.0},
    "L":  {"critical": 2.0, "warning": 1.5},
    "M":  {"critical": 3.0, "warning": 2.0},
    "S":  {"critical": 5.0, "warning": 3.0},
    "?":  {"critical": 4.0, "warning": 2.5},
}


def classify(profile: dict) -> tuple[str, float]:
    """Returns (severity, late_ratio). severity in {critical, warning, ok, future, unknown}"""
    days = profile.get("days_since_last_order")
    expected = profile.get("expected_interval_days")
    tier = profile.get("revenue_tier", "?")

    if days is None or expected is None or expected == 0:
        return ("unknown", 0.0)
    if days < 0:
        return ("future", 0.0)

    ratio = days / expected
    thresholds = THRESHOLDS.get(tier, THRESHOLDS["?"])

    if ratio >= thresholds["critical"]:
        return ("critical", ratio)
    if ratio >= thresholds["warning"]:
        return ("warning", ratio)
    return ("ok", ratio)


def suggest_action(severity: str, tier: str) -> str:
    if severity == "critical":
        if tier in ("XL", "L"):
            return "📞 โทรเร่งด่วน + propose meeting/visit (high-value account)"
        return "📞 โทรเช็คสถานะ — อาจเปลี่ยน supplier หรือ business shrink"
    if severity == "warning":
        return "💬 ส่ง touchpoint ภายในสัปดาห์ (email/IG/LINE)"
    return ""


def fmt_money(amount: float, currency: str | None) -> str:
    cur = currency or "?"
    return f"{cur} {amount:,.0f}"


def importance_key(entry: dict) -> float:
    """Sort key within severity bucket: higher impact first (negative for sort asc).
    Uses THB run-rate so customers in different currencies are comparable."""
    p = entry["prof"]
    thb_rate = p.get("annual_run_rate_thb") or p.get("annual_run_rate_native") or 0
    return -(entry["ratio"] * (thb_rate / 1000 + 1))


def collect_alerts() -> dict[str, list[dict]]:
    """Load all profiles and bucket them by severity."""
    idx_path = PROFILES_DIR / "_index.json"
    if not idx_path.exists():
        return {"error": [{"message": "profile index not found — run build_profile.py first"}]}

    idx = json.loads(idx_path.read_text())
    buckets: dict[str, list[dict]] = {
        "critical": [], "warning": [], "ok": [], "future": [], "unknown": []
    }
    for c in idx["customers"]:
        safe = c["code"].replace("/", "_").replace("(", "_").replace(")", "_")
        prof_path = PROFILES_DIR / f"{safe}.json"
        if not prof_path.exists():
            continue
        prof = json.loads(prof_path.read_text())
        sev, ratio = classify(prof)
        buckets[sev].append({"prof": prof, "ratio": ratio, "severity": sev})

    for sev in ("critical", "warning"):
        buckets[sev].sort(key=importance_key)
    return buckets


def build_markdown(buckets: dict[str, list[dict]]) -> str:
    today = date.today()
    total = sum(len(v) for v in buckets.values())

    lines = []
    lines.append(f"# 🚨 Order Pattern Alert — {today.isoformat()}")
    lines.append("")
    lines.append(
        f"**Portfolio:** {total} customers  |  "
        f"🔴 {len(buckets['critical'])} critical  |  "
        f"🟡 {len(buckets['warning'])} warning  |  "
        f"✅ {len(buckets['ok'])} healthy  |  "
        f"📅 {len(buckets['future'])} advance order  |  "
        f"❓ {len(buckets['unknown'])} unknown"
    )
    lines.append("")
    lines.append("_Recency basis: **ship date** (folder month + interpolated day). "
                 "Note: customer's actual place-order activity is typically 1-3 months earlier._")
    lines.append("")

    # ---------- CRITICAL ----------
    if buckets["critical"]:
        lines.append(f"## 🔴 CRITICAL — โทรวันนี้ ({len(buckets['critical'])})")
        lines.append("")
        for i, e in enumerate(buckets["critical"], 1):
            p = e["prof"]
            tier = p.get("revenue_tier", "?")
            rev = fmt_money(p["annual_run_rate_native"], p["currency"])
            thb = p.get("annual_run_rate_thb", 0)
            last_date = p.get("last_order_date") or p["last_order_month"]
            lines.append(f"### {i}. {p['customer_code']} — {p['customer_name']}")
            lines.append(
                f"- **Tier {tier}** | {p['region']} | run-rate **{rev}**/yr "
                f"(≈ THB {thb:,.0f}) "
                f"| {p['total_orders']} orders over {p['active_months']} active months"
            )
            lines.append(
                f"- **Last ship:** `{last_date}` = **{p['days_since_last_order']} วันก่อน** "
                f"(rhythm ปกติทุก {p['expected_interval_days']} วัน → late **{e['ratio']:.1f}x**)"
            )
            top3 = p.get("top_skus_by_value", [])[:3]
            if top3:
                names = []
                for s in top3:
                    name = s.get("name_th") or s.get("name_en") or s["sku"]
                    names.append(f"`{s['sku']}` {name} ({s['pct_of_total']:.0f}%)")
                lines.append(f"- **Top 3 SKUs:** {' · '.join(names)}")
            lines.append(f"- **Action:** {suggest_action(e['severity'], tier)}")
            lines.append("")

    # ---------- WARNING ----------
    if buckets["warning"]:
        lines.append(f"## 🟡 WARNING — touchpoint ภายในสัปดาห์ ({len(buckets['warning'])})")
        lines.append("")
        for e in buckets["warning"]:
            p = e["prof"]
            tier = p.get("revenue_tier", "?")
            rev = fmt_money(p["annual_run_rate_native"], p["currency"])
            thb = p.get("annual_run_rate_thb", 0)
            last_date = p.get("last_order_date") or p["last_order_month"]
            lines.append(
                f"- **{p['customer_code']}** ({p['customer_name']}) — "
                f"Tier {tier}, {p['region']}, {rev}/yr (≈ THB {thb:,.0f}) — "
                f"last ship `{last_date}` ({p['days_since_last_order']}d, "
                f"late {e['ratio']:.1f}x)"
            )
        lines.append("")

    # ---------- FUTURE (advance orders) ----------
    if buckets["future"]:
        codes = ", ".join(
            f"{e['prof']['customer_code']} ({-e['prof']['days_since_last_order']}d ahead)"
            for e in buckets["future"]
        )
        lines.append(f"## 📅 Advance orders — no alert ({len(buckets['future'])})")
        lines.append(f"_{codes}_")
        lines.append("")

    # ---------- OK ----------
    if buckets["ok"]:
        codes = ", ".join(e["prof"]["customer_code"] for e in buckets["ok"])
        lines.append(f"## ✅ Healthy — ordering on rhythm ({len(buckets['ok'])})")
        lines.append(f"_{codes}_")
        lines.append("")

    # ---------- UNKNOWN ----------
    if buckets["unknown"]:
        codes = ", ".join(e["prof"]["customer_code"] for e in buckets["unknown"])
        lines.append(f"## ❓ Unknown — too little history to baseline ({len(buckets['unknown'])})")
        lines.append(f"_{codes}_")
        lines.append("")

    lines.append("---")
    lines.append(f"_Generated by `order-pattern-alerts/layer1_recency.py` at {datetime.now().isoformat(timespec='seconds')}_")
    return "\n".join(lines)


def build_summary_json(buckets: dict[str, list[dict]]) -> dict:
    def entry_dict(e: dict) -> dict:
        p = e["prof"]
        return {
            "code": p["customer_code"],
            "name": p["customer_name"],
            "tier": p.get("revenue_tier"),
            "region": p["region"],
            "currency": p["currency"],
            "last_order_date": p.get("last_order_date"),
            "days_since_last_order": p["days_since_last_order"],
            "expected_interval_days": p["expected_interval_days"],
            "late_ratio": round(e["ratio"], 2),
            "annual_run_rate": p["annual_run_rate_native"],
            "annual_run_rate_thb": p.get("annual_run_rate_thb"),
            "action": suggest_action(e["severity"], p.get("revenue_tier", "?")),
        }

    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "today": date.today().isoformat(),
        "counts": {sev: len(buckets[sev]) for sev in buckets},
        "critical": [entry_dict(e) for e in buckets["critical"]],
        "warning":  [entry_dict(e) for e in buckets["warning"]],
        "future":   [{"code": e["prof"]["customer_code"], "days_ahead": -e["prof"]["days_since_last_order"]} for e in buckets["future"]],
        "ok":       [e["prof"]["customer_code"] for e in buckets["ok"]],
        "unknown":  [e["prof"]["customer_code"] for e in buckets["unknown"]],
    }


def main():
    ALERTS_DIR.mkdir(parents=True, exist_ok=True)
    buckets = collect_alerts()
    if "error" in buckets:
        print(buckets["error"][0]["message"], file=sys.stderr)
        sys.exit(1)

    report = build_markdown(buckets)
    summary = build_summary_json(buckets)

    today_str = date.today().isoformat()
    md_path = ALERTS_DIR / f"layer1_{today_str}.md"
    json_path = ALERTS_DIR / f"layer1_{today_str}.json"
    md_path.write_text(report, encoding="utf-8")
    json_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    if "--quiet" in sys.argv:
        pass
    elif "--json" in sys.argv:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(report)

    print(f"\n→ Saved:\n  {md_path}\n  {json_path}", file=sys.stderr)


if __name__ == "__main__":
    main()
