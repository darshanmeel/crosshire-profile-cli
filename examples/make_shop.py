"""Writes an example web shop: 8 tables with planted facts (examples/truth.json).

python examples/make_shop.py -o /tmp/shop [--times 1] [--seed 1] [--format parquet|csv]

Every random number is a hash of (row number, name of the draw, seed): the same seed gives
the same rows on any number of threads. All persons, mails, phones and IBANs are invented.
"""
import argparse
import tempfile
from datetime import date, timedelta
from pathlib import Path

import duckdb

START, END = date(2024, 1, 1), date(2025, 12, 31)
RUSH_DAYS = (date(2024, 11, 29), date(2025, 11, 28))

COUNTRIES = {"DE": 62, "AT": 12, "CH": 9, "FR": 10, "NL": 7}
CITIES = {
    "DE": {"Berlin": 35, "Hamburg": 22, "München": 20, "Köln": 15, "Leipzig": 8},
    "AT": {"Wien": 60, "Graz": 25, "Linz": 15},
    "CH": {"Zürich": 50, "Basel": 30, "Lausanne": 20},
    "FR": {"Paris": 55, "Lyon": 30, "Lille": 15},
    "NL": {"Utrecht": 60, "Rotterdam": 40},
}
FIRST = ("Anna Ben Clara David Emma Felix Greta Hanna Ida Jörg Karin Leon Mia Noah Olga Paul Rosa Simon Tara Uwe "
         "Vera Willi Yara Zoe Luc Marie Pieter Sanne Nils Elif Marek Ines Tom Lea Jan Ruth Omar Nora Finn Eva").split()
LAST_A = ("Berg Stein Wald Feld Bach Kirch Linden Rosen Sommer Winter Gold Silber Hof Brück Müller Schmied Acker "
          "Eichen Birken Hasel Fuchs Wolf Adler Falken Hirsch Korn Mühl Sand Moor Heide").split()
LAST_B = "mann hauser er ner bauer mayer feld stein born rath wirth sen beck huber lich ig hoff graf thal dorfer".split()
STREETS = "Musterweg Beispielgasse Testallee Probeplatz Modellstrasse Vorlagenring".split()
STAFF = ["Petra Wimmer", "Ralf Oster", "Silke Brandl", "Kemal Ayd", "Lotte Vink", "Hugo Marchal", "Birgit Sauer", "Timo Kranz"]
MESSAGES = {
    "delivery": ["The parcel has not arrived yet.", "The parcel was left in the rain and the box is wet.", "Please tell me when it will be delivered."],
    "return": ["I want to send this item back.", "It does not fit, please send me a label.", "The item is broken, I want my money back."],
    "invoice": ["The invoice shows the wrong address.", "I need a second copy of the invoice.", "Please split the invoice."],
    "product": ["Is there a manual for this product?", "Which size do you recommend?", "Can I buy a spare part?"],
    "account": ["I cannot log in any more.", "Please change my mail address.", "Please delete my account."],
}
# category: slots out of 20, sub categories, price band, weight band in kg, warranty in months
CATEGORIES = {
    "kitchen": (4, ["pans", "knives", "cups"], (8, 120), (0.3, 8), 12),
    "grocery": (5, ["coffee", "tea", "sweets"], (1, 15), (0.1, 2), None),
    "toys": (3, ["puzzles", "dolls"], (5, 80), (0.1, 3), 12),
    "electronics": (3, ["audio", "cameras", "screens"], (60, 1500), (0.2, 15), 24),
    "books": (2, ["novels", "cook books"], (6, 45), (0.2, 1.5), None),
    "garden": (3, ["tools", "furniture"], (10, 400), (0.5, 40), 12),   # the last 3 of 20 slots, used in s_lines
}


def text(value):
    return "NULL" if value is None else "'" + str(value).replace("'", "''") + "'"


def pick(draw, weights):
    """SQL that turns a draw in 0..1 into one of the values, by weight."""
    total, so_far, parts = sum(weights.values()), 0, []
    for value, weight in weights.items():
        so_far += weight
        parts.append(f"WHEN {draw} < {so_far / total:.6f} THEN {text(value)}")
    return f"CASE {' '.join(parts[:-1])} ELSE {text(value)} END"


def one_of(draw, values):
    return f"([{', '.join(map(text, values))}])[1 + floor({draw} * {len(values)})::INT]"


def by(column, mapping, make=text):
    return f"CASE {column} " + " ".join(f"WHEN {text(k)} THEN {make(v)}" for k, v in mapping.items()) + " END"


def day_weights():
    """Orders per day: growth, season, weekday, two rush days."""
    season = [0.9, 0.85, 0.95, 1, 1, 0.95, 0.8, 0.8, 1, 1.05, 1.5, 1.7]
    weekday = [1.3, 1.05, 1, 1, 1.05, 0.9, 0.55]
    days = [START + timedelta(n) for n in range((END - START).days + 1)]
    weights = [1.3 ** (n / 365) * season[d.month - 1] * weekday[d.weekday()] * (5 if d in RUSH_DAYS else 1) for n, d in enumerate(days)]
    total, so_far, rows = sum(weights), 0.0, []
    for d, w in zip(days, weights):
        rows.append((d, so_far / total))
        so_far += w
    return rows


def stages(times):
    """The helper tables, in order. A leading s_ keeps them apart from the tables of the shop."""
    customers, products, orders = int(10_000 * times), int(100 * times) * 20, int(60_000 * times)
    rare = customers - 1                       # the one customer who is easy to recognise
    slots = [c for c, spec in CATEGORIES.items() for _ in range(spec[0])]
    hours = [h for h, w in zip(range(24), [1, 0, 0, 0, 0, 1, 2, 4, 6, 7, 7, 6, 6, 6, 5, 6, 7, 8, 9, 11, 13, 10, 6, 3]) for _ in range(w)]
    low, high = by("category", CATEGORIES, lambda s: str(s[2][0])), by("category", CATEGORIES, lambda s: str(s[2][1] - 1))
    light, heavy = by("category", CATEGORIES, lambda s: str(s[3][0])), by("category", CATEGORIES, lambda s: str(s[3][1]))

    yield "s_products", f"""
        SELECT n, category, {by("category", CATEGORIES, lambda s: one_of("u(n, 'sub')", s[1]))} AS subcategory,
               (CASE WHEN u(n, 'nine') < 0.7 THEN floor(p) + 0.99 ELSE p END)::DECIMAL(10,2) AS list_price,
               greatest(0.05, {light} * pow({heavy}::DOUBLE / {light}, 0.7 * u(n, 'price') + 0.3 * u(n, 'weight')))::DECIMAL(8,2) AS weight
        FROM (SELECT *, {low} * pow({high}::DOUBLE / {low}, u(n, 'price')) AS p
              FROM (SELECT range AS n, {one_of("(range % 20) / 20.0", slots)} AS category FROM range({products})))"""

    yield "s_customers", f"""
        SELECT r, printf('C-%07d', 1 + (r * 7919 + 13) % {customers}) AS customer_id,
               CASE WHEN r = {rare} OR r < {customers // 50} THEN 'vip' WHEN u(r, 'group') < 0.18 THEN 'trade' ELSE 'private' END AS customer_group,
               CASE WHEN r = {rare} THEN 'IS' ELSE {pick("u(r, 'country')", COUNTRIES)} END AS country,
               CASE WHEN r = {rare} THEN 'Sigurdur' ELSE {one_of("u(r, 'first')", FIRST)} END AS first_name,
               CASE WHEN r = {rare} THEN 'Eldfjall' ELSE {one_of("u(r, 'last a')", LAST_A)} || {one_of("u(r, 'last b')", LAST_B)} END AS last_name,
               lower(strip_accents(first_name || '.' || last_name)) || r || '@example.' || {pick("u(r, 'domain')", {"com": 60, "org": 25, "net": 15})} AS email
        FROM (SELECT range AS r FROM range({customers}))"""

    # Orders are numbered by time, so the number of an order grows with its date.
    yield "s_orders", f"""
        WITH days AS (
            SELECT n, day, dayofweek(day) = 0 AS sunday, u(n, 'channel') AS c
            FROM (SELECT range AS n, (range + u(range, 'day')) / {orders} AS p FROM range({orders})) ASOF JOIN s_days ON p >= share),
        places AS (
            SELECT *, CASE WHEN day < DATE '2025-03-01' THEN {pick("c", {"app": 10, "web": 62, "phone": 8, "store": 20})}
                           ELSE {pick("c", {"app": 35, "web": 37, "phone": 8, "store": 20})} END AS wish,
                   CASE WHEN n % {max(1, int(200 * times))} = 7 THEN {rare}
                        WHEN u(n, 'orphan') < 0.004 THEN NULL
                        ELSE floor({int(customers * 0.9)} * (0.15 * u(n, 'customer') + 0.85 * pow(u(n, 'customer'), 2.5)))::BIGINT END AS r
            FROM days),
        timed AS (
            SELECT n, r, day, CASE WHEN wish = 'store' AND (sunday OR r = {rare}) THEN 'web' ELSE wish END AS channel,
                   day + to_seconds(CASE WHEN channel = 'store' THEN 9 * 3600 + floor(u(n, 'second') * 9 * 3600)::BIGINT
                        ELSE ({hours})[1 + floor(u(n, 'hour') * {len(hours)})::INT] * 3600 + floor(u(n, 'second') * 3600)::BIGINT END) AS ordered_at
            FROM places),
        numbered AS (SELECT row_number() OVER (ORDER BY ordered_at, n) AS i, * FROM timed)
        SELECT i, r, coalesce(customer_id, printf('C-%07d', 8000000 + floor(u(i, 'gone') * 900000)::INT)) AS customer_id,
               channel, ordered_at, day, coalesce(customer_group, 'private') AS customer_group,
               CASE WHEN r = {rare} OR u(i, 'abroad') >= 0.03 THEN coalesce(country, 'DE') WHEN country = 'DE' THEN 'AT' ELSE 'DE' END AS country,
               r IS NOT DISTINCT FROM {rare} AS is_rare,
               CASE WHEN is_rare THEN 4 ELSE 1 END + least(14, floor(-ln(1 - u(i, 'lines')) * 2.86))::INT AS line_count,
               DATE '{END}' - day AS age, u(i, 'status') AS s,
               CASE WHEN s < 0.05 THEN 'cancelled'
                    WHEN age > 60 AND s > 0.97 THEN 'returned'
                    WHEN channel = 'store' OR age > 30 THEN 'delivered'
                    WHEN age < 4 OR s < 0.6 THEN 'open'
                    WHEN age <= 16 THEN 'shipped' ELSE 'delivered' END AS status
        FROM numbered LEFT JOIN s_customers USING (r)"""

    yield "s_lines", f"""
        WITH picked AS (
            SELECT i, day, customer_group, is_rare, line_no, i * 100 + line_no AS k,
                   CASE WHEN month(day) BETWEEN 4 AND 8 AND u(k, 'garden') < 0.25
                        THEN 20 * floor({products // 20} * u(k, 'which'))::BIGINT + 17 + floor(3 * u(k, 'slot'))::BIGINT
                        ELSE floor({products} * pow(u(k, 'product'), 1.6))::BIGINT END AS n
            FROM (SELECT *, unnest(range(1, line_count + 1)) AS line_no FROM s_orders))
        SELECT i, line_no::INTEGER AS line_no, n, day,
               (CASE WHEN is_rare THEN 80 + floor(40 * u(k, 'quantity'))
                     WHEN customer_group = 'trade' THEN 4 + floor(21 * u(k, 'quantity'))
                     WHEN list_price > 300 THEN 1
                     ELSE {pick("u(k, 'quantity')", {1: 62, 2: 18, 3: 8, 4: 4, 5: 2, 10: 6})}::INT END)::INTEGER AS quantity,
               CASE WHEN day >= DATE '2025-07-01' THEN round(list_price * 1.08, 2) ELSE list_price END::DECIMAL(10,2) AS unit_price,
               CASE WHEN quantity >= 10 THEN 0.10 ELSE 0 END::DECIMAL(3,2) AS discount,
               round(quantity * unit_price * (1.00 - discount), 2)::DECIMAL(12,2) AS line_total, quantity * weight AS line_weight
        FROM picked JOIN s_products USING (n)"""

    yield "s_bills", f"""
        WITH sums AS (SELECT i, sum(line_total)::DECIMAL(12,2) AS goods_total, sum(line_weight)::DECIMAL(12,2) AS weight FROM s_lines GROUP BY i),
        billed AS (
            SELECT o.*, goods_total, weight,
                   CASE WHEN customer_group = 'vip' THEN 0.10 WHEN channel = 'app' THEN 0.05 ELSE 0 END::DECIMAL(3,2) AS discount_rate,
                   round(goods_total * discount_rate, 2)::DECIMAL(12,2) AS discount,
                   CASE WHEN channel = 'store' OR goods_total >= 75 THEN 0 WHEN day < DATE '2025-04-01' THEN 4.90 ELSE 5.90 END::DECIMAL(6,2) AS shipping_fee,
                   {by("country", {"DE": 0.19, "AT": 0.20, "CH": 0.081, "FR": 0.20, "NL": 0.21, "IS": 0.24}, str)}::DECIMAL(4,3) AS tax_rate,
                   round((goods_total - discount + shipping_fee) * tax_rate, 2)::DECIMAL(12,2) AS tax,
                   (goods_total - discount + shipping_fee + tax)::DECIMAL(12,2) AS total,
                   u(i, 'pay') AS p, total <= {by("customer_group", {"private": 500, "trade": 5000, "vip": 20000}, str)} AS credit_ok,
                   u(i, 'express') < 0.08 AS express,
                   ordered_at + to_seconds(7200 + floor(u(i, 'pack') * 46 * 3600)::BIGINT) AS packed_at
            FROM s_orders o JOIN sums USING (i))
        SELECT *, CASE WHEN channel = 'store' THEN CASE WHEN p < 0.45 THEN 'cash' ELSE 'card' END
                       WHEN channel = 'phone' THEN CASE WHEN credit_ok THEN 'invoice' ELSE 'transfer' END
                       WHEN p < 0.35 AND credit_ok THEN 'invoice' WHEN p < 0.7 THEN 'paypal' ELSE 'card' END AS payment_method,
               CASE WHEN channel <> 'store' AND status IN ('shipped', 'delivered', 'returned')
                    THEN packed_at + to_days(CASE WHEN dayofweek(packed_at) = 0 THEN 1 ELSE 0 END) END AS shipped_at,
               CASE WHEN express THEN 1 ELSE {by("country", {"DE": (1, 3), "AT": (2, 3), "CH": (4, 4), "FR": (3, 4), "NL": (2, 3), "IS": (8, 5)},
                                                 lambda s: f"{s[0]} + floor(u(i, 'days') * {s[1]})::INT")} END::INTEGER AS delivery_days,
               CASE WHEN channel = 'store' THEN ordered_at
                    WHEN status IN ('delivered', 'returned') THEN shipped_at::DATE + to_days(delivery_days) + to_seconds(8 * 3600 + floor(u(i, 'door') * 36000)::BIGINT)
               END AS delivered_at
        FROM billed"""

    yield "s_registered", f"""
        SELECT c.*, CASE WHEN first_order IS NULL THEN DATE '2023-01-01' + to_seconds(floor(u(r, 'registered') * 1094 * 86400)::BIGINT)
                         WHEN u(r, 'at once') < 0.4 THEN first_order - to_seconds(120 + floor(u(r, 'registered') * 3300)::BIGINT)
                         ELSE first_order - to_seconds(3600 + floor(u(r, 'registered') * 400 * 86400)::BIGINT) END AS registered_at
        FROM s_customers c LEFT JOIN (SELECT r, min(ordered_at) AS first_order FROM s_orders GROUP BY r) USING (r)"""


def tables(times):
    """The tables of the shop: name, SELECT, order of the rows."""
    customers, orders = int(10_000 * times), int(60_000 * times)
    rare = customers - 1
    tickets, readers = int(8_000 * times), int(5_880 * times)
    end = f"TIMESTAMP '{END} 23:59:59'"

    yield "customers", f"""
        SELECT customer_id, first_name, last_name,
               CASE WHEN u(r, 'shout') < 0.03 AND r <> {rare} THEN upper(email) ELSE email END AS email,
               CASE WHEN u(r, 'phone') < 0.10 THEN NULL WHEN u(r, 'phone') < 0.14 THEN ''
                    ELSE {by("country", {"DE": "+49", "AT": "+43", "CH": "+41", "FR": "+33", "NL": "+31", "IS": "+354"})} || printf(' 555 %07d', floor(u(r, 'number') * 1e7)::INT) END AS phone,
               CASE WHEN u(r, 'address') < 0.06 THEN NULL ELSE {one_of("u(r, 'street')", STREETS)} || ' ' || (1 + floor(u(r, 'house') * 140))::INT END AS street,
               CASE WHEN u(r, 'address') < 0.06 THEN NULL WHEN country = 'NL' THEN printf('%04d XX', 1000 + floor(u(r, 'zip') * 9000)::INT)
                    WHEN country IN ('AT', 'CH') THEN printf('%04d', 1000 + floor(u(r, 'zip') * 9000)::INT) ELSE printf('%05d', 1000 + floor(u(r, 'zip') * 99000)::INT) END AS zip,
               CASE WHEN r = {rare} THEN city WHEN u(r, 'spelling') < 0.02 THEN upper(city) WHEN u(r, 'spelling') < 0.03 THEN city || ' ' ELSE city END AS city,
               country,
               CASE country WHEN 'CH' THEN CASE WHEN trim(lower(city)) = 'lausanne' THEN 'fr' ELSE 'de' END WHEN 'FR' THEN 'fr' WHEN 'NL' THEN 'nl' WHEN 'IS' THEN 'en' ELSE 'de' END AS language,
               CASE WHEN u(r, 'no birthday') < 0.025 THEN DATE '1900-01-01' ELSE DATE '1940-01-01' + floor(u(r, 'born') * 23900)::INT END AS birth_date,
               CASE WHEN customer_group <> 'private' OR u(r, 'bank') < 0.2 THEN country || '00' || printf('%09d', floor(u(r, 'iban a') * 1e9)::INT) || printf('%09d', floor(u(r, 'iban b') * 1e9)::INT) END AS iban,
               customer_group,
               CASE WHEN customer_group = 'trade' THEN country || printf('%09d', floor(u(r, 'vat') * 1e9)::INT) END AS vat_id,
               {by("customer_group", {"private": 500, "trade": 5000, "vip": 20000}, str)}::DECIMAL(10,2) AS credit_limit,
               CASE WHEN r BETWEEN 3000 AND 3006 THEN 'ambassador Jonas Falkenrath' WHEN r BETWEEN 3010 AND 3013 THEN 'lawsuit 2024'
                    WHEN r BETWEEN 3020 AND 3030 THEN 'staff family' ELSE {pick("u(r, 'source')", {"search": 48, "friend": 24, "advert": 20, "fair": 8})} END AS source,
               registered_at
        FROM (SELECT *, CASE WHEN r = {rare} THEN 'Reykjavik' ELSE {by("country", CITIES, lambda c: pick("u(r, 'city')", c))} END AS city FROM s_registered)""", "customer_id"

    yield "products", f"""
        SELECT printf('P-%06d', n + 1) AS product_id, upper(left(category, 2)) || '-' || printf('%05d', n + 1) || '-' || {one_of("u(n, 'letter')", "ABCD")} AS sku,
               {one_of("u(n, 'adjective')", ["Classic", "Modern", "Small", "Large", "Green", "Blue", "Light", "Solid"])} || ' ' || subcategory || ' ' || (100 + n % 900) AS name,
               category, subcategory, list_price, (list_price * (0.45 + 0.3 * u(n, 'cost')))::DECIMAL(10,2) AS cost, weight AS "weight kg",
               {by("category", CATEGORIES, lambda s: "NULL" if s[4] is None else str(s[4]))}::INTEGER AS warranty_months,
               u(n, 'active') >= 0.12 AS active,
               CASE WHEN active THEN floor(-ln(1 - u(n, 'stock')) * 80) ELSE 0 END::INTEGER AS stock,
               DATE '2019-01-01' + floor(u(n, 'launch') * 1800)::INT AS launched_on
        FROM s_products""", "product_id"

    yield "orders", """
        SELECT printf('ORD-%08d', i) AS order_id, customer_id, customer_group, ordered_at, status, channel, country, payment_method,
               goods_total, discount_rate, discount, shipping_fee, tax_rate, tax, total, shipped_at
        FROM s_bills""", "order_id"

    yield "order_lines", """
        SELECT printf('ORD-%08d', i) AS order_id, line_no, printf('P-%06d', n + 1) AS product_id, day AS ordered_on, quantity, unit_price, discount, line_total
        FROM s_lines""", "order_id, line_no"

    yield "payments", f"""
        WITH paid AS (
            SELECT *, total >= 500 AND payment_method <> 'cash' AND status <> 'returned' AND u(i, 'parts') < 0.3 AS in_parts,
                   ordered_at + to_seconds(CASE payment_method WHEN 'cash' THEN 0 WHEN 'invoice' THEN 3 * 86400 + floor(u(i, 'late') * 26 * 86400)::BIGINT
                        WHEN 'transfer' THEN 86400 + floor(u(i, 'late') * 4 * 86400)::BIGINT ELSE 5 + floor(u(i, 'late') * 600)::BIGINT END) AS first_paid
            FROM s_bills WHERE status NOT IN ('open', 'cancelled')),
        booked AS (
            SELECT i, 'payment' AS kind, 1 AS part, payment_method, CASE WHEN in_parts THEN round(total / 2, 2) ELSE total END::DECIMAL(12,2) AS amount, first_paid AS paid_at, NULL::INTEGER AS days_after_delivery FROM paid
            UNION ALL
            SELECT i, 'payment', 2, payment_method, total - round(total / 2, 2)::DECIMAL(12,2), first_paid + INTERVAL 30 DAY, NULL FROM paid WHERE in_parts
            UNION ALL
            SELECT i, 'refund', 1, payment_method, -total, greatest(first_paid, delivered_at + to_days(1 + floor(u(i, 'refund') * 29)::INT)) AS back_at, back_at::DATE - delivered_at::DATE FROM paid WHERE status = 'returned')
        SELECT 500000 + row_number() OVER (ORDER BY paid_at, i, kind, part) AS payment_id, printf('ORD-%08d', i) AS order_id, kind, part::INTEGER AS part,
               payment_method AS method, amount::DECIMAL(12,2) AS amount,
               CASE WHEN kind = 'refund' THEN 0 WHEN payment_method = 'paypal' THEN round(amount * 0.025, 2) + 0.35 WHEN payment_method = 'card' THEN round(amount * 0.012, 2) ELSE 0 END::DECIMAL(10,2) AS fee,
               paid_at, days_after_delivery::INTEGER AS days_after_delivery
        FROM booked WHERE paid_at <= {end}""", "payment_id"

    # 0.5 % of the parcels carry a delivery date before the shipping date: a planted fault.
    yield "shipments", """
        SELECT printf('SH%09d', i * 7 + 1000) AS shipment_id, printf('ORD-%08d', i) AS order_id, country AS destination,
               CASE WHEN weight > 30 THEN 'Heavyline' WHEN country IN ('AT', 'CH') THEN 'Alpenkurier'
                    WHEN u(i, 'carrier') < 0.7 THEN 'Nordpost' ELSE 'Swiftbox' END AS carrier,
               express, weight AS weight_kg, round(3.50 + 0.40 * weight + CASE WHEN express THEN 10 ELSE 0 END, 2)::DECIMAL(10,2) AS shipping_cost, shipped_at,
               CASE WHEN status <> 'shipped' THEN CASE WHEN u(i, 'wrong date') < 0.005 THEN shipped_at - INTERVAL 1 DAY ELSE delivered_at END END AS delivered_at,
               CASE WHEN status <> 'shipped' THEN delivery_days END AS delivery_days
        FROM s_bills WHERE shipped_at IS NOT NULL""", "order_id"

    yield "support_tickets", f"""
        WITH asked AS (
            SELECT t, 1 + floor(u(t, 'order') * {int(orders * 0.96)})::BIGINT AS i, {pick("u(t, 'topic')", {"delivery": 35, "return": 25, "invoice": 15, "product": 15, "account": 10})} AS topic
            FROM (SELECT range AS t FROM range({tickets}))),
        opened AS (
            SELECT a.*, o.r, o.customer_id, o.customer_group, o.line_count, o.ordered_at::DATE + 1 + floor(u(t, 'wait') * 12)::INT AS d,
                   d + CASE dayofweek(d) WHEN 0 THEN 1 WHEN 6 THEN 2 ELSE 0 END + to_seconds(8 * 3600 + floor(u(t, 'time') * 9 * 3600)::BIGINT) AS opened_at,
                   CASE WHEN customer_group = 'vip' OR (topic = 'delivery' AND u(t, 'urgent') < 0.15) THEN 'high' WHEN u(t, 'urgent') < 0.7 THEN 'normal' ELSE 'low' END AS priority,
                   CASE priority WHEN 'high' THEN 5 + floor(u(t, 'answer') * 55) WHEN 'normal' THEN 60 + floor(u(t, 'answer') * 420) ELSE 240 + floor(u(t, 'answer') * 2640) END::INTEGER AS minutes
            FROM asked a JOIN s_orders o USING (i)),
        states AS (SELECT *, CASE WHEN opened_at > TIMESTAMP '2025-12-15' OR u(t, 'stuck') < 0.03 THEN 'open' ELSE 'closed' END AS state FROM opened)
        SELECT row_number() OVER (ORDER BY opened_at, t)::INTEGER AS ticket_id, states.customer_id,
               CASE WHEN topic <> 'account' THEN printf('ORD-%08d', i) END AS order_id,
               CASE WHEN topic = 'return' THEN 1 + floor(u(t, 'line') * line_count)::INTEGER END AS line_no,
               topic, priority, state, opened_at, minutes AS first_answer_minutes,
               CASE WHEN state = 'closed' THEN opened_at + to_minutes(minutes + 10 + floor(u(t, 'solve') * 4000)::INT) END AS closed_at,
               CASE WHEN state = 'closed' AND u(t, 'rated') < 0.6 THEN greatest(1, least(5, round(5.4 - 0.9 * ln(1 + minutes / 30.0) + 1.6 * (u(t, 'mood') - 0.5)))) END::INTEGER AS rating,
               {one_of("u(t, 'staff')", STAFF)} AS handled_by,
               CASE WHEN u(t, 'silent') < 0.02 THEN NULL ELSE {by("topic", MESSAGES, lambda m: one_of("u(t, 'text')", m))}
                    || CASE WHEN u(t, 'signed') < 0.05 AND c.last_name IS NOT NULL THEN ' My name is ' || first_name || ' ' || last_name || ', please call me back.' ELSE '' END END AS message
        FROM states LEFT JOIN s_customers c USING (r)""", "ticket_id"

    yield "newsletter", f"""
        WITH people AS (
            SELECT range AS j, (range * 6151 + 3) % {customers} AS pick, range < {int(readers * 0.7)} AS known FROM range({readers})),
        named AS (
            SELECT j, known, CASE WHEN known THEN c.first_name ELSE {one_of("u(j, 'n first')", FIRST)} END AS first,
                   CASE WHEN known THEN lower(c.email) ELSE lower(strip_accents(first || '.' || {one_of("u(j, 'n last')", LAST_A)})) || '.n' || j || '@example.net' END AS email,
                   CASE WHEN known THEN registered_at + to_seconds(floor(u(j, 'later') * greatest(0, epoch({end} - registered_at)))::BIGINT)
                        ELSE DATE '2023-01-01' + to_seconds(floor(u(j, 'later') * 1094 * 86400)::BIGINT) END AS subscribed_at
            FROM people p JOIN s_registered c ON c.r = p.pick),
        full_rows AS (
            SELECT j, email, CASE WHEN u(j, 'no name') < 0.05 THEN '' ELSE first END AS first_name, subscribed_at,
                   {pick("u(j, 'n source')", {"checkout": 60, "footer": 25, "fair": 15})} AS signup_place,
                   u(j, 'consent') >= 0.1 AS consent,
                   CASE WHEN u(j, 'leave') < CASE WHEN signup_place = 'fair' THEN 0.6 ELSE 0.08 END
                        THEN subscribed_at + to_seconds(floor(u(j, 'left') * greatest(0, epoch({end} - subscribed_at)))::BIGINT) END AS unsubscribed_at,
                   CASE WHEN consent THEN floor(-ln(1 - u(j, 'opens')) * 20) ELSE 0 END::INTEGER AS mails_opened,
                   floor(mails_opened * 0.5 * u(j, 'clicks'))::INTEGER AS mails_clicked
            FROM named)
        SELECT * FROM full_rows UNION ALL SELECT * FROM full_rows WHERE j % 49 = 5""", "j"


def make_shop(out, times=1, seed=1, format="parquet"):
    """Writes the tables into the folder `out` and returns {table: rows}."""
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    how = "FORMAT parquet, COMPRESSION zstd" if format == "parquet" else "FORMAT csv, HEADER"
    rows = {}
    with tempfile.TemporaryDirectory(dir=out) as temp:
        with duckdb.connect(f"{temp}/shop.duckdb", config={"memory_limit": "1GB", "threads": 4, "temp_directory": f"{temp}/spill"}) as con:
            con.execute(f"CREATE MACRO u(k, draw) AS hash(k::BIGINT || draw || '{int(seed)}') / 18446744073709551616.0")
            con.execute("CREATE TABLE s_days (day DATE, share DOUBLE)")
            con.executemany("INSERT INTO s_days VALUES (?, ?)", day_weights())
            for name, sql in stages(times):
                con.execute(f"CREATE TABLE {name} AS {sql}")
            for name, sql, order in tables(times):
                columns = "* EXCLUDE (j)" if order == "j" else "*"
                target = text(out / f"{name}.{format}")
                rows[name] = con.execute(f"COPY (SELECT {columns} FROM ({sql}) ORDER BY {order}) TO {target} ({how})").fetchone()[0]
    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Writes an example web shop with planted facts.")
    parser.add_argument("-o", "--out", required=True, help="folder for the tables")
    parser.add_argument("--times", type=float, default=1, help="how many times the normal size (order_lines: 200,000 rows)")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--format", choices=["parquet", "csv"], default="parquet")
    args = parser.parse_args()
    if args.times < 0.5:
        parser.error("--times must be 0.5 or more: below it some planted facts have too few rows")
    for table, n in make_shop(args.out, args.times, args.seed, args.format).items():
        print(f"{n:>10,}  {table}")
