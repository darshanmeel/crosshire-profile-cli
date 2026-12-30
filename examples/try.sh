#!/bin/bash
# Shows everything on an example web shop, in about two minutes. Writes only below out/try.
# bash examples/try.sh
set -e
cd "$(dirname "$0")/.."
[ -x .venv/bin/python ] || { echo "First: python3 -m venv .venv && .venv/bin/pip install -r requirements.txt"; exit 1; }
out=out/try
python=.venv/bin/python
step() { printf '\n=== %s\n' "$*"; }
profiler() { $python -m profiler "$@"; }
rm -rf "$out"

step "1. The real tables: an example shop with planted rules, faults and one customer who is easy to recognise"
$python examples/make_shop.py -o $out/real --times 0.5

step "2. Profile it and make as many rows, in one go. The label says whether anything real is left"
profiler run $out/real -o $out/shop --anonymize
profiler show $out/shop/profile.json -o $out/shop.html

step "3. Five questions to the profile. No table is read"
for question in "tables" "column orders.country" "rules orders sum" "rules shipments.delivery_days" "faults"; do
    printf '\n> ask %s\n' "$question"
    profiler ask $out/shop/profile.json "$question" | head -n 14
done

step "4. The same query on the real and on the made rows"
$python - $out <<'P'
import sys
import duckdb
query = """SELECT country, count(*) AS orders, round(avg(total)::DOUBLE, 2) AS mean_total, round(avg((status = 'cancelled')::INT) * 100, 1) AS cancelled_percent
           FROM '{}/orders.parquet' WHERE country IN ('DE', 'AT', 'CH', 'FR', 'NL') GROUP BY ALL ORDER BY orders DESC"""
print(" ".join(query.split()).format("<folder>"))
sides = [{row[0]: row[1:] for row in duckdb.connect().execute(query.format(f"{sys.argv[1]}/{side}")).fetchall()} for side in ("real", "shop/made")]
print(f"\n{'':8}{'orders':>18}{'mean total':>24}{'cancelled %':>18}\n{'country':8}" + f"{'real':>9}{'made':>9}{'real':>14}{'made':>10}{'real':>10}{'made':>8}")
for country, real in sides[0].items():
    made = sides[1].get(country, ("-",) * 3)
    print(f"{country:8}{real[0]:>9}{made[0]:>9}{real[1]:>14}{made[1]:>10}{real[2]:>10}{made[2]:>8}")
P

step "5. How alike they are"
profiler check $out/real --made $out/shop/made -o $out/check.html | head -n 1 || true

step "Open"
echo "$out/shop.html     the page of the profile, the one to read before it is handed out"
echo "$out/check.html    how alike the made rows are, and whether anything real is in them"
echo "Then ask on your own: .venv/bin/python -m profiler ask $out/shop/profile.json help"
