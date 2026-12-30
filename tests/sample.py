"""A small shop and its profile as the command writes it, open and closed.

    con = duckdb.connect(); views = tables(con)
    open_profile(), closed_profile()

A fixture, not the product: kinds and relations are written down here, only the figures are
measured. Nothing in profiler/ may import it, and safety.clean_profile is not judged by it.
"""
import copy
import functools
import math
from datetime import date, datetime, timedelta

import duckdb

LEAST = 20
P = [0, .001, .01, .05, .1, .2, .3, .4, .5, .6, .7, .8, .9, .95, .99, .999, 1]
PERSONAL = {"person", "mail", "phone", "address", "birth_date", "iban", "bank", "health", "ip"}
NO_VALUES = PERSONAL | {"key", "id", "uuid", "code", "text", "url"}

SHOP = """
SET TimeZone = 'UTC';
CREATE MACRO r(i, salt) AS (hash(i::VARCHAR || salt) % 1000003)::DOUBLE / 1000003;
CREATE MACRO pick(list, x) AS list[1 + floor(x * len(list))::INT];

CREATE TABLE customers AS
SELECT i AS id, first || ' ' || last AS name, lower(first || '.' || last) || '@example.org' AS email,
  CASE WHEN r(i, 'ph') < .8 THEN '+49 ' || (1000000 + floor(r(i, 'p') * 8999999)::INT) END AS phone,
  CASE WHEN r(i, 'ad') < .9 THEN pick(['Lindenweg', 'Hauptstrasse', 'Am Markt'], r(i, 's')) || ' ' || (1 + i % 90) END AS street,
  CASE WHEN r(i, 'ad') < .9 THEN lpad((10000 + floor(r(i, 'z') * 89999)::INT)::VARCHAR, 5, '0') END AS zip,
  city, CASE WHEN r(i, 'w') < .02 THEN lower(country) WHEN r(i, 'w') < .03 THEN country || ' ' ELSE country END AS country,
  pick(['gold', 'silver', 'silver', 'basic', 'basic', 'basic'], r(i, 'g')) AS segment,
  DATE '1945-01-01' + (floor(r(i, 'b') * 21000))::INT AS "birth date",
  CASE WHEN r(i, 'n') < .1 THEN '' WHEN r(i, 'n') < .4 THEN 'Please call ' || first || ' after ' || (8 + i % 9) || ' about the order' END AS note,
  r(i, 'act') < .85 AS active,
  TIMESTAMPTZ '2021-01-01 00:00:00+00' + to_seconds(floor(r(i, 'c') * 90000000)::BIGINT) AS created_at
FROM (SELECT i, pick(['Anna', 'Bela', 'Carla', 'Deniz', 'Emil', 'Fatma', 'Greta', 'Hugo', 'Ines', 'Jonas'], r(i, 'f')) AS first,
        pick(['Amsel', 'Birke', 'Dachs', 'Eiche', 'Falke', 'Ginster', 'Hase', 'Igel', 'Kiefer', 'Luchs'], r(i, 'l')) || CASE WHEN i % 3 = 0 THEN 'mann' ELSE '' END AS last,
        pick(['Berlin', 'Berlin', 'Hamburg', 'Wien', 'Graz', 'Basel'], r(i, 'o')) AS city,
        CASE city WHEN 'Wien' THEN 'AT' WHEN 'Graz' THEN 'AT' WHEN 'Basel' THEN 'CH' ELSE 'DE' END AS country
      FROM range(1, 401) t(i));

CREATE TABLE products AS
SELECT 'PR-' || lpad(i::VARCHAR, 4, '0') AS sku, pick(['garden', 'kitchen', 'office'], r(i, 'c')) AS "group",
  (2 + 60 * r(i, 'p') ** 2)::DECIMAL(12,2) AS price
FROM range(1, 61) t(i);

CREATE TABLE heads AS
SELECT *, CASE WHEN status = 'open' THEN NULL ELSE ordered_at + to_seconds((3600 + floor(r(i, 's') * 500000))::BIGINT) END AS shipped_at,
  CASE WHEN r(i, 'x') < CASE WHEN ordered_at >= '2025-07-01' THEN .45 ELSE .1 END THEN 'app'
       WHEN r(i, 'y') < CASE status WHEN 'returned' THEN .2 ELSE .6 END THEN 'web' ELSE 'shop' END AS channel
FROM (SELECT i, 'ORD-' || lpad(i::VARCHAR, 6, '0') AS order_id,
        CASE WHEN r(i, 'cn') < .02 THEN NULL WHEN r(i, 'cn') < .025 THEN 90000 + i ELSE 1 + floor(400 * r(i, 'c') ** 1.6)::INT END AS customer_id,
        TIMESTAMP '2024-01-01' + to_seconds(floor(63000000 * sqrt((i - r(i, 'o')) / 800))::BIGINT) AS ordered_at,
        CASE WHEN r(i, 'st') < .7 THEN 'paid' WHEN r(i, 'st') < .9 THEN 'open' ELSE 'returned' END AS status
      FROM range(1, 801) t(i));

CREATE TABLE order_lines AS
SELECT order_id, line_no::INT AS line_no, sku, quantity, price, (quantity * price)::DECIMAL(12,2) AS line_total
FROM (SELECT order_id, line_no, 'PR-' || lpad((1 + floor(60 * r(i * 10 + line_no, 'p') ** 1.5)::INT)::VARCHAR, 4, '0') AS sku,
        1 + floor(5 * r(i * 10 + line_no, 'q') ** 2)::INT AS quantity
      FROM heads, range(1, 5) t(line_no) WHERE line_no <= 1 + floor(4 * r(i, 'k')))
JOIN products USING (sku) ORDER BY order_id, line_no;

CREATE TABLE orders AS
WITH money AS (
  SELECT *, CASE WHEN r(i, 'e') < .6 THEN 4.90 ELSE (3 + 20 * r(i, 'f') ** 4) END::DECIMAL(12,2) AS shipping,
    CASE WHEN channel = 'shop' THEN 0 ELSE goods * pick([0, .05, .1], r(i, 'd')) END::DECIMAL(12,2) AS discount
  FROM heads JOIN (SELECT order_id, sum(line_total)::DECIMAL(12,2) AS goods FROM order_lines GROUP BY 1) USING (order_id)),
done AS (
  SELECT m.*, trim(upper(c.country)) AS country, (goods + shipping - discount)::DECIMAL(12,2) AS amount,
    CASE WHEN r(i, 'v') < .06 THEN DATE '9999-12-31' ELSE ordered_at::DATE + 30 END AS "valid until"
  FROM money m LEFT JOIN customers c ON c.id = m.customer_id)
SELECT order_id, customer_id, country, ordered_at, shipped_at, "valid until", status, channel, goods, shipping, discount, amount,
  sum(amount) OVER (PARTITION BY customer_id ORDER BY ordered_at, order_id)::DECIMAL(12,2) AS customer_total
FROM done ORDER BY order_id;
INSERT INTO orders SELECT * FROM orders WHERE order_id IN ('ORD-000100', 'ORD-000200', 'ORD-000300');

CREATE TABLE returns AS
SELECT order_id, line_no, pick(['broken', 'late', 'too small'], r(order_id || line_no, 'r')) AS reason
FROM order_lines JOIN heads USING (order_id) WHERE status = 'returned' ORDER BY 1, 2;
DROP TABLE heads;
"""

KINDS = {
    "customers": {"id": "key", "name": "person", "email": "mail", "phone": "phone", "street": "address", "zip": "address",
                  "city": "category", "country": "category", "segment": "category", "birth date": "birth_date", "note": "text",
                  "active": "flag", "created_at": "timestamp"},
    "products": {"sku": "key", "group": "category", "price": "amount"},
    "orders": {"order_id": "key", "customer_id": "id", "country": "category", "ordered_at": "timestamp", "shipped_at": "timestamp",
               "valid until": "date", "status": "category", "channel": "category", "goods": "amount", "shipping": "amount",
               "discount": "amount", "amount": "amount", "customer_total": "amount"},
    "order_lines": {"order_id": "id", "line_no": "number", "sku": "id", "quantity": "count", "price": "amount", "line_total": "amount"},
    "returns": {"order_id": "id", "line_no": "number", "reason": "category"},
}
PARTS = {"name": "full", "street": "street", "zip": "zip"}
KEYS = {"customers": [["id"]], "products": [["sku"]], "orders": [["order_id"]],
        "order_lines": [["order_id", "line_no"]], "returns": [["order_id", "line_no"]]}


def tables(con):
    """Creates the shop in `con`, gives {table: quoted name}."""
    con.execute(SHOP)
    return {t: q(t) for t in KINDS}


def q(name):
    return '"' + name.replace('"', '""') + '"'


def plain(v):
    """A value as it may stand in JSON."""
    if v is None or isinstance(v, (bool, int, str)):
        return v
    if isinstance(v, (date, datetime)):
        return v.isoformat()
    return float(v)


def one(con, sql, *args):
    return [plain(v) for v in con.execute(sql, args).fetchone()]


def spread(con, source, x, where="true"):
    """Quantiles and ends of an expression."""
    source = f"(SELECT {x} AS x FROM {source} WHERE {x} IS NOT NULL AND {where})"
    values = con.execute(f"SELECT quantile_disc(x, {P}) FROM {source}").fetchone()[0]
    time = isinstance(values[0], (date, datetime))
    x = "epoch(x)" if time else "x"
    ends = one(con, f"SELECT (SELECT avg(x) FROM (SELECT {x} AS x FROM {source} ORDER BY 1 LIMIT {LEAST})), "
                    f"(SELECT avg(x) FROM (SELECT {x} AS x FROM {source} ORDER BY 1 DESC LIMIT {LEAST}))")
    if time:
        ends = [(datetime(1970, 1, 1) + timedelta(seconds=round(e))).isoformat() for e in ends]
        ends = ends if isinstance(values[0], datetime) else [e[:10] for e in ends]
    return {"quantiles": [[p, plain(v)] for p, v in zip(P, values)], "ends": ends}


def column(con, table, name, type_, n):
    kind, t, c = KINDS[table][name], q(table), q(name)
    is_text, is_time = type_ == "VARCHAR", type_.startswith(("DATE", "TIMESTAMP"))
    s = lambda condition: one(con, f"SELECT count(*) FILTER ({condition}) / {n} FROM {t}")[0]
    distinct, filled = one(con, f"SELECT count(DISTINCT {c}), count({c}) FROM {t}")
    out = {"type": type_, "kind": kind, "part": PARTS.get(name), "sure": 0.9, "why": "name and shape", "comment": None,
           "nulls": s(f"{c} IS NULL"), "empty": s(f"trim({c}) = ''") if is_text else 0.0,
           "distinct": distinct, "distinct_share": distinct / filled, "hidden": [],
           "per_value": spread(con, f"(SELECT count(*) AS k FROM {t} WHERE {c} IS NOT NULL GROUP BY {c})", "k")}
    if name == "country" and table == "customers":
        out["comment"] = "Two letters, ISO 3166"
    if distinct <= 200 and kind not in ("key", "date", "timestamp"):
        filter_ = f"trim({c}) <> ''" if is_text else f"{c} IS NOT NULL"
        rows = con.execute(f"SELECT {c}, count(*) / {n} FROM {t} WHERE {filter_} GROUP BY 1 ORDER BY 2 DESC, 1").fetchall()
        out["values"], out["values_hidden"] = [[plain(v), share] for v, share in rows], 0.0
    if type_ in ("INTEGER", "BIGINT") or type_.startswith("DECIMAL"):
        whole = not type_.startswith("DECIMAL")
        low, high = one(con, f"SELECT quantile_cont({c}, .25), quantile_cont({c}, .75) FROM {t}")
        out["numbers"] = {
            **spread(con, t, c), "zero": s(f"{c} = 0"), "negative": s(f"{c} < 0"), "step": 1 if whole else 0.01,
            "spikes": [[plain(v), k / n] for v, k in con.execute(
                f"SELECT {c}, count(*) FROM {t} WHERE {c} IS NOT NULL GROUP BY 1 HAVING count(*) >= {n} * .05 ORDER BY 2 DESC, 1").fetchall()],
            "outliers": {"high": s(f"{c} > {high + 3 * (high - low)}"), "low": s(f"{c} < {low - 3 * (high - low)}")},
            "decimals": 0 if whole else 2, "integer": whole, "not_finite": 0.0}
    if is_time:
        x = f"{c}::TIMESTAMP" if type_ != "DATE" else c
        fine = f"year({x}) BETWEEN 1901 AND 2200"
        shares = lambda part, count, first: [k / filled for k in con.execute(
            f"SELECT list(k ORDER BY i) FROM (SELECT i, count({c}) AS k FROM range({first}, {first + count}) g(i) "
            f"LEFT JOIN {t} ON {part}({x}) = i GROUP BY i)").fetchone()[0]]
        out["times"] = {
            **spread(con, t, x, fine), "grain": "day" if type_ == "DATE" else "second",
            "weekday": shares("isodow", 7, 1), "hour": shares("hour", 24, 0) if type_ != "DATE" else None, "month": shares("month", 12, 1),
            "gaps": one(con, f"SELECT 1 - count(DISTINCT {x}::DATE) / (max({x}::DATE) - min({x}::DATE) + 1) FROM {t} WHERE {fine}")[0],
            "infinite": 0.0, "odd": [[plain(v), k / n] for v, k in con.execute(
                f"SELECT {x}, count(*) FROM {t} WHERE NOT ({fine}) GROUP BY 1 ORDER BY 2 DESC").fetchall()],
            "odd_share": s(f"NOT ({fine})"), "has_zone": "ZONE" in type_}
    if is_text or kind in ("key", "id"):
        c = f"{c}::VARCHAR"
        full = f"trim({c}) <> ''"
        letters = f"regexp_matches({c}, '\\p{{L}}')"
        lower, upper = f"{letters} AND {c} = lower({c})", f"{letters} AND {c} = upper({c})"
        title = f"{letters} AND {c} <> upper({c}) AND NOT regexp_matches({c}, '(^|[^\\p{{L}}])\\p{{Ll}}')"
        shape = f"regexp_replace(regexp_replace(regexp_replace({c}, '\\p{{Lu}}', 'A', 'g'), '[^\\P{{L}}A]', 'a', 'g'), '[0-9]', '9', 'g')"
        prefix = {"order_id": "ORD-", "sku": "PR-", "phone": "+49 "}.get(name)
        other = one(con, f"SELECT coalesce(sum(k - top), 0) / {n} FROM (SELECT sum(k) AS k, max(k) AS top FROM "
                         f"(SELECT {c} AS v, count(*) AS k FROM {t} WHERE {full} GROUP BY 1) GROUP BY lower(trim(v)))")[0]
        out["text"] = {
            "patterns": [[p, k] for p, k in con.execute(
                f"SELECT {shape}, count(*) / {n} FROM {t} WHERE {full} AND length({c}) <= 40 GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT 20").fetchall()],
            "prefix": [prefix, s(f"starts_with({c}, '{prefix}')")] if prefix else None,
            "length": spread(con, t, f"length({c})", full), "words": spread(con, t, f"len(string_split(trim({c}), ' '))", full),
            "case": {"lower": s(lower), "upper": s(upper), "title": s(title), "mixed": s(f"{letters} AND NOT ({lower}) AND NOT ({upper}) AND NOT ({title})")},
            "spaces": {"start": s(f"{full} AND {c} <> ltrim({c})"), "end": s(f"{full} AND {c} <> rtrim({c})")},
            "other_spelling": other, "language": "en" if name == "note" else None}
    if kind == "key":
        out["sequence"] = {"grows_with_row": True, "gaps": 0.0, "restarts_per": None, "starts_at": None}
    if name == "line_no" and table == "order_lines":
        out["sequence"] = {"grows_with_row": True, "gaps": 0.0, "restarts_per": ["order_id"], "starts_at": 1}
    return out


def rule(con, source, applies, holds):
    """Share and rows of a rule: rows it applies to, and the part of them where it holds."""
    share, rows = one(con, f"SELECT count(*) FILTER ({holds}) / count(*), count(*) FROM {source} WHERE {applies}")
    return {"share": share, "rows": rows}


def place(columns, name):
    """SQL that turns a category into its place in the list."""
    lit = lambda v: "'" + v.replace("'", "''") + "'" if isinstance(v, str) else str(v)
    return f"CASE {q(name)} " + " ".join(f"WHEN {lit(v)} THEN {i}" for i, (v, _) in enumerate(columns[name]["values"])) + " END"


def by_category(con, table, columns, category, number):
    t, at, c, x = q(table), place(columns, category), q(category), q(number)
    strength = one(con, f"""WITH a AS (SELECT {c} AS c, rank() OVER (ORDER BY {x}) AS k FROM {t} WHERE {c} IS NOT NULL AND {x} IS NOT NULL)
        SELECT sum((m - (SELECT avg(k) FROM a)) ** 2 * n) / (SELECT var_pop(k) * count(*) FROM a) FROM (SELECT avg(k) AS m, count(*) AS n FROM a GROUP BY c)""")[0]
    groups = con.execute(f"SELECT {at}, count(*) FROM {t} WHERE {c} IS NOT NULL AND {x} IS NOT NULL GROUP BY 1 ORDER BY 1").fetchall()
    return {"category": category, "number": number, "strength": strength,
            "groups": [{"at": i, "rows": k, **spread(con, t, x, f"{at} = {i}")} for i, k in groups]}


def two_categories(con, table, columns, a, b):
    n = one(con, f"SELECT count(*) FROM {q(table)}")[0]
    cells = [[i, j, k / n, k] for i, j, k in con.execute(
        f"SELECT {place(columns, a)}, {place(columns, b)}, count(*) FROM {q(table)} WHERE {q(a)} IS NOT NULL AND {q(b)} IS NOT NULL GROUP BY 1, 2 ORDER BY 1, 2").fetchall()]
    total, rows, cols = sum(c[3] for c in cells), {}, {}
    for i, j, _, k in cells:
        rows[i], cols[j] = rows.get(i, 0) + k, cols.get(j, 0) + k
    phi = sum(k * k / (rows[i] * cols[j]) for i, j, _, k in cells) - 1
    return {"a": a, "b": b, "strength": math.sqrt(max(phi, 0) / (min(len(rows), len(cols)) - 1)), "cells": cells}


def ranks(con, table, names):
    """Spearman over the rows where all columns are filled."""
    full = " AND ".join(f"{q(c)} IS NOT NULL" for c in names)
    ranked = ", ".join(f"rank() OVER (ORDER BY {q(c)}) + (count(*) OVER (PARTITION BY {q(c)}) - 1) / 2 AS {q(c)}" for c in names)
    cells = ", ".join(f"corr({q(a)}, {q(b)})" for a in names for b in names)
    *flat, rows = one(con, f"SELECT {cells}, count(*) FROM (SELECT {ranked} FROM {q(table)} WHERE {full})")
    k = len(names)
    return {"columns": names, "matrix": [flat[i * k:(i + 1) * k] for i in range(k)], "rows": rows}


def within(con, table, columns):
    empty = {"order": [], "sums": [], "running": [], "same": [], "rank_correlation": None, "categories_numbers": [],
             "categories_categories": [], "nulls_together": [], "null_when": [], "rules": [], "groups": []}
    if table == "customers":
        pairs = con.execute(f"SELECT {place(columns, 'city')}, mode({place(columns, 'country')}) FROM customers GROUP BY 1 ORDER BY 1").fetchall()
        fits = " ".join(f"WHEN {a} THEN {b}" for a, b in pairs)
        return empty | {
            "same": [{"from": "city", "to": "country", "map": [list(p) for p in pairs],
                      **rule(con, table, "city IS NOT NULL AND country IS NOT NULL", f"{place(columns, 'country')} = CASE {place(columns, 'city')} {fits} END")}],
            "nulls_together": [{"columns": ["street", "zip"], **rule(con, table, "street IS NULL OR zip IS NULL", "street IS NULL AND zip IS NULL")}],
            "groups": [{"kind": "person", "columns": ["name", "email"],
                        **rule(con, table, "name IS NOT NULL AND email IS NOT NULL", "split_part(email, '@', 1) = lower(replace(name, ' ', '.'))")}]}
    if table == "orders":
        at = lambda name, value: [v for v, _ in columns[name]["values"]].index(value)
        money = "goods IS NOT NULL AND shipping IS NOT NULL AND discount IS NOT NULL AND amount IS NOT NULL"
        running = "(SELECT DISTINCT * FROM orders)"
        running = f"(SELECT *, sum(amount) OVER (PARTITION BY customer_id ORDER BY ordered_at, order_id) AS total FROM {running})"
        return empty | {
            "order": [{"first": "ordered_at", "op": "<=", "then": "shipped_at", **rule(con, table, "shipped_at IS NOT NULL", "ordered_at <= shipped_at"),
                       "gap_seconds": spread(con, table, "epoch(shipped_at - ordered_at)")}],
            "sums": [{"column": "amount", "equals": [["goods"], ["shipping"], ["-", "discount"]], "text": "goods + shipping - discount",
                      "tolerance": 0.01, **rule(con, table, money, "abs(goods + shipping - discount - amount) < 0.01")}],
            "running": [{"column": "customer_total", "adds": "amount", "per": ["customer_id"], "by": ["ordered_at", "order_id"],
                         **rule(con, running, "customer_id IS NOT NULL", "abs(total - customer_total) < 0.01")}],
            "rank_correlation": ranks(con, table, ["ordered_at", "goods", "shipping", "discount", "amount", "customer_total"]),
            "categories_numbers": [by_category(con, table, columns, "channel", "discount"), by_category(con, table, columns, "channel", "ordered_at")],
            "categories_categories": [two_categories(con, table, columns, "status", "channel")],
            "null_when": [{"column": "shipped_at", "when": "status", "at": at("status", "open"), **rule(con, table, "status = 'open'", "shipped_at IS NULL"),
                           "else": rule(con, table, "status <> 'open'", "shipped_at IS NULL")["share"]}],
            "rules": [{"column": "discount", "is": 0, "when": "channel", "at": at("channel", "shop"),
                       **rule(con, table, "channel = 'shop'", "discount = 0"), "text": "discount is 0 when channel is shop"}]}
    if table == "order_lines":
        return empty | {
            "sums": [{"column": "line_total", "equals": [["quantity", "*", "price"]], "text": "quantity * price", "tolerance": 0.01,
                      **rule(con, table, "line_total IS NOT NULL", "abs(quantity * price - line_total) < 0.01")}],
            "same": [{"from": "sku", "to": "price", "map": None, **rule(con, "order_lines JOIN (SELECT sku AS s, price AS p FROM products) ON s = sku", "true", "price = p")}],
            "rank_correlation": ranks(con, table, ["quantity", "price", "line_total"])}
    return empty


def relation(con, child, columns, parent, keys, **more):
    a, b = f"(SELECT row_number() OVER () AS i_, * FROM {q(child)}) a", f"(SELECT DISTINCT {', '.join(map(q, keys))}, true AS hit FROM {q(parent)}) b"
    join = " AND ".join(f"a.{q(x)} = b.{q(y)}" for x, y in zip(columns, keys))
    null = " OR ".join(f"a.{q(x)} IS NULL" for x in columns)
    found, orphans, nulls, rows = one(con, f"SELECT count(hit) / count(*), count(*) FILTER (hit IS NULL AND NOT ({null})) / count(*), "
                                           f"count(*) FILTER ({null}) / count(*), count(hit) FROM {a} LEFT JOIN {b} ON {join}")
    kids = f"(SELECT count(*) AS k FROM {a} JOIN {b} ON {join} GROUP BY {', '.join('b.' + q(k) for k in keys)})"
    parents, everyone = one(con, f"SELECT (SELECT count(*) FROM {kids}), (SELECT count(*) FROM {b})")
    return {"from": [child, *columns], "to": [parent, *keys], "found": found, "orphans": orphans, "nulls": nulls, "rows": rows,
            "per_parent": {"none": 1 - parents / everyone, "parents": parents, **spread(con, kids, "k")},
            "values_agree": [], "time_order": None, "sums": []} | more


def between(con):
    pair = "orders o JOIN customers c ON c.id = o.customer_id"
    lines = "(SELECT DISTINCT * FROM orders) o JOIN (SELECT order_id, sum(line_total) AS s FROM order_lines GROUP BY 1) l USING (order_id)"
    return [
        relation(con, "orders", ["customer_id"], "customers", ["id"],
                 values_agree=[{"from": "country", "to": "country", **rule(con, pair, "true", "o.country = c.country")}],
                 time_order={"parent": "created_at", "child": "ordered_at", **rule(con, pair, "true", "c.created_at <= o.ordered_at")}),
        relation(con, "order_lines", ["order_id"], "orders", ["order_id"],
                 sums=[{"parent": "goods", "child": "line_total", "how": "sum", **rule(con, lines, "true", "abs(goods - s) < 0.01")}]),
        relation(con, "order_lines", ["sku"], "products", ["sku"]),
        relation(con, "returns", ["order_id", "line_no"], "order_lines", ["order_id", "line_no"]),
    ]


def over_time(con, columns):
    months = con.execute("SELECT strftime(ordered_at, '%Y-%m') AS m, count(*) FROM orders GROUP BY 1 ORDER BY 1").fetchall()
    first, second = (sum(k for m, k in months if m.startswith(y)) for y in ("2024", "2025"))
    slope, start = one(con, "SELECT regr_slope(n, i), regr_intercept(n, i) FROM (SELECT count(*) AS n, datediff('month', DATE '2024-01-01', ordered_at) AS i FROM orders GROUP BY 2)")
    level = [start + slope * i for i in range(len(months))]        # growth taken out before the season
    factors = [sum(months[i][1] for i in (m, m + 12)) / sum(level[i] for i in (m, m + 12)) for m in range(12)]
    season = [f / sum(factors) * 12 for f in factors]
    before, after, a, b = one(con, """SELECT avg((channel = 'app')::INT) FILTER (ordered_at < '2025-07-01'), avg((channel = 'app')::INT) FILTER (ordered_at >= '2025-07-01'),
        count(*) FILTER (ordered_at < '2025-07-01'), count(*) FILTER (ordered_at >= '2025-07-01') FROM orders""")
    at = [v for v, _ in columns["channel"]["values"]].index("app")
    return {"orders": {"column": "ordered_at", "grain": "month", "rows": [list(m) for m in months], "growth_per_year": second / first - 1,
                       "season": season,
                       "changes": [{"column": "channel", "measure": "share", "at": at, "from": "2025-07", "before": before, "after": after, "rows": min(a, b),
                                    "text": "share of app in channel changes from 2025-07"}]}}


@functools.cache
def _open():
    con = duckdb.connect(config={"threads": 1, "memory_limit": "500MB"})
    out = {}
    for t, view in tables(con).items():
        n, unique = one(con, f"SELECT count(*), (SELECT count(*) FROM (SELECT DISTINCT * FROM {view})) FROM {view}")
        columns = {name: column(con, t, name, type_, n) for name, type_, *_ in con.execute(f"DESCRIBE {view}").fetchall()}
        key = ", ".join(map(q, KEYS[t][0]))
        once = one(con, f"SELECT count(*) / {n} FROM (SELECT count(*) AS k FROM {view} GROUP BY {key}) WHERE k = 1")[0]
        out[t] = {"rows": n, "rows_read": n, "small": n < 5 * LEAST, "duplicate_rows": n - unique, "comment": "One row per order" if t == "orders" else None,
                  "keys": KEYS[t], "almost_keys": [{"columns": KEYS[t][0], "share": once, "rows": n}] if once < 1 else [],
                  "columns": columns, "within": within(con, t, columns)}
    profile = {"version": 1, "made_at": "2026-12-28", "anonymized": False, "least": LEAST, "options": {"least": LEAST, "sample": None},
               "tables": out, "between": between(con), "over_time": over_time(con, out["orders"]["columns"]), "left_out": [],
               "checked": {"against_real_data": False, "text_values_tried": 0}}
    con.close()
    return profile


def open_profile():
    return copy.deepcopy(_open())


# --- closing: only from the open profile, as the contract asks ---

def two(n):
    """Two digits that matter."""
    return n if not n else round(n, 1 - math.floor(math.log10(abs(n))))


def near(share):
    """Two digits from the nearer of 0 and 1, never rounded to them."""
    return two(share) if share <= .5 else round(1 - two(1 - share), 9)


def close_spread(s, n):
    """Ends for all quantiles with fewer than LEAST rows behind, the rest rounded to the spread."""
    low, high = s["ends"]
    if isinstance(low, str):
        s["ends"] = [low[:10], high[:10]]
        middle = low
        fix = lambda v: v[:10]
    else:
        digits = 2 - math.floor(math.log10(high - low)) if high > low else 2
        middle = (low + high) / 2
        fix = lambda v: round(v, digits)
        s["ends"] = [fix(low), fix(high)]
    end = lambda p: low if p < .5 else high if p > .5 else middle
    s["quantiles"] = [[p, fix(end(p) if min(p, 1 - p) * n < LEAST else v)] for p, v in s["quantiles"]]


def close_column(name, c, n, small, hide, left_out):
    enough = lambda pairs: [[v, near(s)] for v, s in pairs if round(s * n) >= LEAST]
    filled = round(n * (1 - c["nulls"]))
    if c.pop("comment"):
        left_out.append(f"{name}: comment")
    c["comment"] = None
    if "values" in c:
        kept = enough(c["values"])
        if c["kind"] in NO_VALUES or hide or small:
            del c["values"], c["values_hidden"]
            c["hidden"].append("values: kind, table or option does not allow them")
            left_out.append(f"{name}: values")
            if kept and not small:
                c["codes"] = [s for _, s in kept]
        else:
            c["values_hidden"] = near(max(0, 1 - c["nulls"] - c["empty"] - sum(s for v, s in c["values"][:len(kept)])))
            c["values"] = kept
    if c["kind"] in NO_VALUES or small:
        for part in ("numbers", "times"):
            if c.pop(part, None):
                c["hidden"].append(part)
                left_out.append(f"{name}: {part}")
    if c["distinct"] >= LEAST and not small:
        close_spread(c["per_value"], c["distinct"])
    else:
        c["per_value"] = None
    if "numbers" in c:
        x = c["numbers"]
        close_spread(x, filled)
        x["spikes"] = enough(x["spikes"])
        x["zero"], x["negative"] = near(x["zero"]), near(x["negative"])
        x["outliers"] = {k: near(v) for k, v in x["outliers"].items()}
    if "times" in c:
        x = c["times"]
        close_spread(x, round(filled - n * x["odd_share"]))
        for part in ("weekday", "hour", "month"):
            x[part] = x[part] and [near(s) if round(s * filled) >= LEAST else 0 for s in x[part]]
        x["odd"], x["odd_share"], x["gaps"] = enough(x["odd"]), near(x["odd_share"]), near(x["gaps"])
    if "text" in c:
        x = c["text"]
        full = round(filled - n * c["empty"])
        x["patterns"] = enough(x["patterns"])
        x["prefix"] = [x["prefix"][0], near(x["prefix"][1])] if x["prefix"] and x["prefix"][1] > .5 and not small else None
        for part in ("length", "words"):
            if small:
                x[part] = None
            else:
                close_spread(x[part], full)
        x["case"] = {k: near(v) for k, v in x["case"].items()}
        x["spaces"] = {k: near(v) for k, v in x["spaces"].items()}
        x["other_spelling"] = near(x["other_spelling"])
    for part in ("nulls", "empty", "distinct_share"):
        c[part] = near(c[part])
    c["distinct"] = two(c["distinct"])


def close_places(w, columns):
    """Places that were cut from a list become null, small groups go."""
    size = lambda name: len(columns[name].get("values") or columns[name].get("codes") or [])
    cut = lambda name, at: at if at is not None and at < size(name) else None
    word = lambda name, at: columns[name]["values"][at][0] if columns[name].get("values") else f"{name}_{at}"
    for x in w["categories_numbers"]:
        x["groups"] = [g for g in x["groups"] if g["rows"] >= LEAST and cut(x["category"], g["at"]) is not None]
        for g in x["groups"]:
            close_spread(g, g["rows"])
            g["rows"] = two(g["rows"])
        x["strength"] = round(x["strength"], 2)
    for x in w["categories_categories"]:
        merged = {}
        for a, b, share, rows in x["cells"]:
            old = merged.setdefault((cut(x["a"], a), cut(x["b"], b)) if rows >= LEAST else (cut(x["a"], a), None), [0, 0])
            old[0], old[1] = old[0] + share, old[1] + rows
        x["cells"] = [[a, b, near(share), two(rows)] for (a, b), (share, rows) in merged.items() if rows >= LEAST]
        x["strength"] = round(x["strength"], 2)
    for x in w["same"]:
        if x["map"]:
            x["map"] = [[a, cut(x["to"], b)] for a, b in x["map"] if cut(x["from"], a) is not None]
    for part in ("null_when", "rules"):
        w[part] = [x for x in w[part] if cut(x["when"], x["at"]) is not None]
    for x in w["rules"]:
        x["text"] = f"{x['column']} is {x['is']} when {x['when']} is {word(x['when'], x['at'])}"
    for part in ("order", "sums", "running", "same", "nulls_together", "null_when", "rules", "groups"):
        w[part] = [x for x in w[part] if x["rows"] >= LEAST]
        for x in w[part]:
            if part == "order":
                close_spread(x["gap_seconds"], x["rows"])
            if "else" in x:
                x["else"] = near(x["else"])
            x["share"], x["rows"] = near(x["share"]), two(x["rows"])
    if w["rank_correlation"]:
        x = w["rank_correlation"]
        x["matrix"], x["rows"] = [[None if v is None else round(v, 2) for v in row] for row in x["matrix"]], two(x["rows"])


def closed_profile(hide=("orders.channel",)):
    """The same profile closed; one column is hidden by option, so that it shows codes."""
    p = open_profile()
    left_out = p["left_out"]
    for t, table in p["tables"].items():
        n, small = table["rows"], table["small"]
        if table["comment"]:
            table["comment"] = None
            left_out.append(f"{t}: comment")
        for name, c in table["columns"].items():
            close_column(f"{t}.{name}", c, n, small, f"{t}.{name}" in hide, left_out)
        if small:
            left_out.append(f"{t}: fewer than {5 * LEAST} rows, only types, kinds, shares and patterns")
            table["within"] = {}
        else:
            close_places(table["within"], table["columns"])
        for k in table["almost_keys"]:
            k["share"], k["rows"] = near(k["share"]), two(k["rows"])
        for k in ("rows", "rows_read", "duplicate_rows"):
            table[k] = two(table[k])
    for b in p["between"]:
        close = b["per_parent"]
        if close["parents"] >= LEAST:
            close_spread(close, close["parents"])
            close["none"], close["parents"] = near(close["none"]), two(close["parents"])
        else:
            b["per_parent"] = None
        for x in b["values_agree"] + b["sums"] + [b["time_order"]]:
            if x:
                x["share"], x["rows"] = near(x["share"]), two(x["rows"])
        for k in ("found", "orphans", "nulls"):
            b[k] = near(b[k])
        b["rows"] = two(b["rows"])
    for t, x in p["over_time"].items():
        x["rows"] = [[m, two(k) if k >= LEAST else None] for m, k in x["rows"]]
        x["growth_per_year"], x["season"] = round(x["growth_per_year"], 2), [round(s, 2) for s in x["season"]]
        for c in x["changes"]:
            values = p["tables"][t]["columns"][c["column"]].get("values")
            c["text"] = f"share of {values[c['at']][0] if values else c['column'] + '_' + str(c['at'])} in {c['column']} changes from {c['from']}"
            c["before"], c["after"], c["rows"] = near(c["before"]), near(c["after"]), two(c["rows"])
    p["anonymized"] = True
    p["checked"] = {"against_real_data": True, "text_values_tried": sum(
        c["distinct"] for t in open_profile()["tables"].values() for c in t["columns"].values() if c["type"] == "VARCHAR")}
    return p
