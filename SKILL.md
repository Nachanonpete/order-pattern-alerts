---
name: order-pattern-alerts
description: |
  วิเคราะห์ order ลูกค้า B2B ของ Fresh Connect / CKK Food เพื่อหา signal ที่ sale ควรลงมือ
  (churn risk, product drop, cross-sell opportunity, YoY change) แล้วสร้าง real-time alert
  ที่ actionable ("โทรหา X เพราะ Y").
  
  ใช้ skill นี้เมื่อ:
  - ผู้ใช้พูดถึง "alert", "signal", "ตรวจ order", "ลูกค้าหายไป", "ใครควรโทร"
  - ผู้ใช้ต้องการรู้ว่าลูกค้ารายไหนมี pattern แปลก (สั่งช้า, ลด volume, หยุดสั่งบาง SKU)
  - ต้องการ insight แบบ on-demand (ไม่ใช่ weekly summary แบบ order-insight-analyzer)
  - ต้องการเปรียบเทียบลูกค้ากับ peer ของตัวเอง (lookalike, cross-sell)
  - ต้องการ scan portfolio ทั้งหมดเพื่อหาลูกค้าที่ต้องดูแลก่อน

metadata:
  type: analyzer
  data_source: ~/Desktop/Order_Freshpoint/
  data_output: ~/Desktop/Order_Freshpoint/_analytics/
---

# Order Pattern Alerts

วิเคราะห์ order pattern ของลูกค้า B2B (importer/wholesaler ระดับโลก ~33 ราย)
เพื่อสร้าง alert ที่ตรงประเด็นให้ทีม sale ลงมือต่อได้ทันที

## Architecture (4 layers)

| Layer | ชื่อ | จุดประสงค์ | สถานะ |
|-------|------|-----------|-------|
| 0 | Foundation | สกัด order history + สร้าง customer baseline | ✅ done |
| 1 | Frequency & Recency | จับ churn risk จาก rhythm ของลูกค้าแต่ละคน | ✅ done |
| 2 | Product Movement | จับ SKU ที่หายไป/ลดลง/เพิ่มใหม่ | ✅ done |
| 3 | Cross-sell (Lookalike) | หา SKU ที่ peer ซื้อแต่คนนี้ยังไม่ซื้อ | ✅ done |
| 4 | YoY Seasonality | เปรียบเทียบช่วงเดียวกันปีก่อน + portfolio seasonality + predictive nudges | ✅ done |

## Data Files

หลัง run Phase 0 scripts จะมีไฟล์เหล่านี้:

```
~/Desktop/Order_Freshpoint/_analytics/
├── orders.jsonl                    # all orders, one per line, with enriched line items
├── profiles/
│   ├── _index.json                 # portfolio summary (use นี้ก่อนเพื่อ overview)
│   └── {CODE}.json                 # per-customer baseline (frequency, top SKUs, tier)
└── _logs/
    ├── extract_log.txt             # parsing warnings
    └── unknown_customers.txt       # codes ใน Unknown/ ที่ยังไม่ map
```

### `_index.json` (พอร์ตโฟลิโอ overview)
ทุกลูกค้า + tier + recency — เริ่มจากที่นี่เสมอ ถ้าผู้ใช้ถามแบบกว้างๆ

### `profiles/{CODE}.json` (per-customer baseline)
มี:
- `avg_orders_per_month`, `expected_interval_days` — frequency baseline (Layer 1)
- `monthly_count`, `seasonality_by_month` — monthly pattern (Layer 1, 4)
- `top_skus_by_value`, `top_skus_by_qty` — top 20 with `order_penetration_pct` (Layer 2, 3)
- `order_qty_kg_stats`, `order_value_stats` — quartile distribution
- `total_value_native` / `total_value_thb` — lifetime revenue both currencies
- `annual_run_rate_native` / `annual_run_rate_thb` — annualized rate
- `revenue_tier` (S/M/L/XL), `tier_peer_group` = `"global (THB)"` — globally ranked by THB quartiles
- `tier_thresholds_thb` — `{q25, q50, q75}` cut-points used for tiering
- `days_since_last_order` — recency (ship-based)

## Workflow

### 1. Refresh data (ทำเมื่อมี order ใหม่มา)
```bash
python3 ~/.claude/skills/order-pattern-alerts/scripts/extract_orders.py
python3 ~/.claude/skills/order-pattern-alerts/scripts/build_profile.py
```

### 2. Run Layer 1 — frequency/recency alert
```bash
python3 ~/.claude/skills/order-pattern-alerts/scripts/layer1_recency.py
# Output saved to _analytics/alerts/layer1_{YYYY-MM-DD}.md (Markdown) + .json
# Optional flags: --json (JSON to stdout), --quiet (no stdout)
```

Severity thresholds (per tier, ratio of `days_late / expected_interval`):
| Tier | 🔴 Critical | 🟡 Warning |
|------|------------|-----------|
| XL   | ≥ 1.5x     | ≥ 1.0x    |
| L    | ≥ 2.0x     | ≥ 1.5x    |
| M    | ≥ 3.0x     | ≥ 2.0x    |
| S    | ≥ 5.0x     | ≥ 3.0x    |

### 3. Run Layer 2 — product movement
```bash
python3 ~/.claude/skills/order-pattern-alerts/scripts/layer2_movement.py
# Compares SKU mix in last 3 orders vs all earlier orders, per customer.
# Cross-flags customers also alerted by Layer 1 (calls have richer talking points).
# Output: _analytics/alerts/layer2_{YYYY-MM-DD}.md + .json
# Drill-down: --customer FFV  (one customer detail)
```

Signal types (all gated by **minimum value per currency** ~USD 500 equivalent to filter noise):
| Signal | Trigger |
|--------|---------|
| 🔴 STOPPED  | SKU was in ≥50% of baseline orders AND `baseline_value ≥ min_value` → absent from recent 3 (critical if ≥70%) |
| 🟡 DROP     | qty/order dropped ≥50% AND `baseline_value ≥ min_value` (critical if ≥70%, baseline penetration ≥30%) |
| 🟢 NEW      | SKU appears in recent orders, not in any baseline order (kept lenient — informational) |
| 📈 RISING   | qty/order grew ≥50% AND `recent_value ≥ min_value` |

**Value thresholds** (recent or baseline must clear these to count):
| Currency | Min value | Currency | Min value |
|----------|-----------|----------|-----------|
| USD/EUR  | 500       | JPY      | 75,000    |
| GBP      | 400       | THB      | 17,000    |
| CHF      | 450       | SGD      | 675       |
| CAD      | 700       | AED      | 1,800     |

**Excluded SKUs** (not products): `1217` (service charge). Add more in `EXCLUDE_SKUS` in `layer2_movement.py`.

### 4. Run Layer 3 — cross-sell (lookalike)
```bash
python3 ~/.claude/skills/order-pattern-alerts/scripts/layer3_crosssell.py
# Compares target customer to regional peers; recommends SKUs widely adopted by
# peers but missing/underweight in target. Cross-flags Layer 1 critical accounts.
# Output: _analytics/alerts/layer3_{YYYY-MM-DD}.md + .json
# Drill-down: --customer FFV
```

**Peer group:** same region, ≥5 orders, tier XL/L/M.  
**Recommendation criteria:**
- SKU is bought by ≥50% of regional peers
- Target customer never bought (💡) OR bought < 20% of peer average (⚠️)

**Currency handling:**
- Penetration counted across all regional peers (currency-agnostic)
- `peer_avg_value` (native) is computed ONLY among same-currency peers (tagged `n=X same-currency`)
- `peer_avg_value_thb` is computed across ALL peers (currency-converted) — used for ranking
- If no same-currency peer buys the SKU → native value omitted, recommendation still made via penetration + THB signal

**Skipped customers:** region has < 3 peers, or target has < 5 orders.

### 5. Run Layer 4 — YoY & seasonality
```bash
python3 ~/.claude/skills/order-pattern-alerts/scripts/layer4_yoy.py
# 3 analyses combined:
#   A) Per-customer YoY (compares overlap months, e.g. Jan-May 2025 vs Jan-May 2026)
#   B) Portfolio seasonality index (which products peak in which month)
#   C) Predictive nudges (who bought what in upcoming months last year)
# Output: _analytics/alerts/layer4_{YYYY-MM-DD}.md + .json
# Drill-down: --customer FFV
```

YoY severity uses **per-shipment value YoY** (timeline-fair — removes bias from differing shipment counts):
| Direction | Critical | Warning |
|-----------|----------|---------|
| 🔻 Down   | ≤ -40%   | ≤ -20%  |
| 📈 Up     | ≥ +40%   | ≥ +20%  |

**3 YoY dimensions reported per customer:**
1. **Per-shipment value** (severity basis) — fair comparison removing shipment count bias
2. **Total value** + **THB equivalent** — context
3. **Shipment count** — explains the "why" behind total change

Example interpretation:
- *Total -50%, per-ship 0%, shipments -50%* → customer shipping half as often, same per-order (operational change, not churn)
- *Total -50%, per-ship -50%, shipments 0%* → genuine value decline per order (real concern)
- *Total +0%, per-ship +55%, shipments -37%* → consolidation: fewer but bigger orders

**Eligibility:** customer must have ≥2 calendar months overlapping between 2025 and 2026.

## Filename conventions (supported by extractor)
The extractor handles 3 filename patterns seen in real data:
| Pattern | Example |
|---------|---------|
| `order-YYYY-NNNN-ShopName.xlsx` | `order-2026-0598-Fresh Flavors.xlsx` |
| `CODE-YYYY-NNNN.xlsx` | `AK-2025-0017.xlsx` |
| `CODE-N-YYYY-NNNN.xlsx` | `MGT-N-2024-1547.xlsx` (sub-code with `-N-`) |

## Value completeness
Some orders have lines missing prices (SKU not in product master). The extractor now uses
**partial-sum**: `total_value` = sum of priced lines, plus a `value_completeness` ratio (0-1)
indicating how many lines had prices. This avoids the false "0 value" issue from earlier.

## One-command pipeline (run.sh)
```bash
bash ~/.claude/skills/order-pattern-alerts/run.sh         # full refresh + all 4 layers
bash ~/.claude/skills/order-pattern-alerts/run.sh quick   # skip re-extract, only re-run layers
```
Runs: extract → profile → Layer 1 → Layer 2 → Layer 3 → Layer 4 in sequence.  
Outputs land in `_analytics/alerts/layer{1,2,3,4}_{YYYY-MM-DD}.md` + `.json`.

## Answering user questions (quick playbook)
- **"ลูกค้ารายไหนต้องโทรวันนี้?"** → run Layer 1, อ่าน `🔴 CRITICAL` section
- **"เดือนหน้าควร push อะไร?"** → run Layer 4, อ่าน Predictive Nudges section
- **"วิเคราะห์ลูกค้า X"** → `--customer X` flag on Layer 2/3/4 scripts
- **"ใครซื้อสินค้า Y บ้าง?"** → grep `orders.jsonl` for SKU code
- **"ใครตก YoY บ้าง?"** → run Layer 4, look at 🔻 DOWN section
- **"เทียบ X กับ peer"** → run Layer 3 `--customer X`

## Business Semantics (สำคัญ — อย่าตีความผิด!)

ในไฟล์ JSONL / profile:

| Field | ความหมายจริง |
|-------|-------------|
| `order_id` (e.g., `2026-0042`) | **เลข place-order ของระบบ** — global sequential ทุกลูกค้า assigned ตอนลูกค้า order |
| `order_date` (e.g., `2026-02-03`) | **วันที่ ship โดยประมาณ** — derived จาก (folder month) + interpolation ตาม order# ภายในเดือน |
| `year`, `month` | **เดือนที่ ship** (folder month) ไม่ใช่เดือนที่ลูกค้า order |
| `days_since_last_order` | นับจาก ship date ล่าสุด ไม่ใช่ place date |

**Lag ปกติของ business นี้:** place → ship = 1-3 เดือน  
ดังนั้น **"customer engages with us"** (place activity) อาจ recent กว่า ship date ที่เห็น

## Business Rules

- **Skip codes:** `VD` (Vending domestic), `NZT` (retired), `TMF`, `BIG` (domestic retail), 
  `Unknown/order/` (mixed dump folder) — exclude จาก profile
- **Currency:** ทุก order มี both `total_value` (native) และ `total_value_thb` (converted).  
  **Tier classification ใช้ THB run-rate เป็นมาตรฐาน global** (cross-currency comparable).
- **FX rates** (1 unit foreign = X THB, fixed by user, NOT real-time):
  USD=30, EUR=30, GBP=40, CHF=31, CAD=20, JPY=0.20, SGD=22, AUD=22.50, NZD=20, SEK=3.50, THB=1
- **Future-dated folders** (เดือนข้างหน้า): log เป็น `ADVANCE` — เป็น advance order ที่ลูกค้า 
  place ไว้ก่อนแล้วของจะ ship ในอนาคต
- **Timeline comparison (Layer 4):** ทุก YoY normalize ตาม **# shipments** เพื่อแยกระหว่าง
  "ลูกค้าซื้อน้อยลง" vs "shipment น้อยลง" (timeline fairness)

## Known Issues (Phase 0)

- (no blocker issues remaining)
- "Days since last order" คิดจาก ship date, ไม่ใช่ place date — Layer 1 ต้องคำนึงถึง lag เวลาแปล signal
- AJ มี 06.2026 folder (1 advance order #0792) — legit ตาม pattern เดียวกับ WFJ
- WFJ มี 4 advance orders ใน 06.2026 และ 5 ใน 07.2026

## Skill Status

- **Phase 0 (Foundation):** ✅ done — 1,660 orders, 33 customer profiles, 3 filename patterns supported
- **Phase 1 (Layer 1 — Frequency/Recency):** ✅ done — Markdown + JSON alert reports, severity by tier
- **Phase 2 (Layer 2 — Product Movement):** ✅ done — STOPPED/DROP/NEW/RISING signals, cross-linked with L1
- **Phase 3 (Layer 3 — Cross-sell):** ✅ done — peer-based SKU recommendations, currency-aware
- **Phase 4 (Layer 4 — YoY & Seasonality):** ✅ done — per-customer YoY, portfolio seasonality, predictive nudges
- **All 4 layers complete.** Skill is production-ready.
