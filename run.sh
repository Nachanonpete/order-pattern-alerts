#!/bin/bash
# Convenience wrapper: refresh data + run Layer 1 alert in one shot.
# Usage:
#   bash ~/.claude/skills/order-pattern-alerts/run.sh         # full pipeline + show report
#   bash ~/.claude/skills/order-pattern-alerts/run.sh quick   # only Layer 1 (skip re-extract)

set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/scripts"
ALERTS_DIR="$HOME/Desktop/Order_Freshpoint/_analytics/alerts"

if [ "$1" != "quick" ]; then
  echo "→ Step 1/3: Extracting orders from xlsx files..."
  python3 "$SCRIPT_DIR/extract_orders.py" | tail -3
  echo ""
  echo "→ Step 2/3: Building customer profiles..."
  python3 "$SCRIPT_DIR/build_profile.py" | tail -1
  echo ""
fi

echo "→ Step 3/6: Running Layer 1 (recency)..."
python3 "$SCRIPT_DIR/layer1_recency.py" --quiet

echo "→ Step 4/6: Running Layer 2 (product movement)..."
python3 "$SCRIPT_DIR/layer2_movement.py" --quiet

echo "→ Step 5/6: Running Layer 3 (cross-sell)..."
python3 "$SCRIPT_DIR/layer3_crosssell.py" --quiet

echo "→ Step 6/6: Running Layer 4 (YoY & seasonality)..."
python3 "$SCRIPT_DIR/layer4_yoy.py" --quiet

echo ""
echo "Latest reports:"
ls -t "$ALERTS_DIR"/*.md 2>/dev/null | head -4
