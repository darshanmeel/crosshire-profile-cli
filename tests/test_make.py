"""Made rows behave like the profile. Figures are compared with the profile, never with the source."""
import re

import duckdb
import numpy as np
import pyarrow as pa
import pytest
import sample
from pytest import fixture

from profiler import make as m
from profiler.draws import curve, rank_at, shuffle, sizes, start


def load(batches):
    con = duckdb.connect()
    con.execute("SET TimeZone = 'UTC'")
    tables = {}
    for t, b in batches:
        tables.setdefault(t, []).append(b)
    for t, some in tables.items():
        table = pa.Table.from_batches(some)
        con.register("x_", table)
        con.execute(f"CREATE TABLE {sample.q(t)} AS FROM x_")
        con.unregister("x_")
    return con


def one(con, sql):
    return con.execute(sql).fetchone()[0]


@fixture(scope="module")
def shop():
    """The small shop, 20 times."""
    return load(m.make(sample.closed_profile(), 20, seed=3))


def column(type_, kind="number", **more):
    return {"type": type_, "kind": kind, "nulls": 0.0, "empty": 0.0, "distinct": 1000, "distinct_share": 1.0 if kind == "key" else 0.5, "hidden": []} | more


def spread(*values):
    points = [0, .001, .01, .05, .1, .2, .3, .4, .5, .6, .7, .8, .9, .95, .99, .999, 1]
    grid = np.linspace(0, 1, len(values))
    return {"quantiles": [[p, float(np.interp(p, grid, values))] for p in points], "ends": [values[0], values[-1]]}


def profile(tables, between=(), over_time=None):
    return {"version": 1, "anonymized": True, "least": 20, "between": list(between), "over_time": over_time or {}, "tables": {
        t: {"rows": n, "rows_read": n, "small": False, "duplicate_rows": 0, "keys": keys, "within": within, "columns": cols} for t, (n, keys, cols, within) in tables.items()}}


def test_an_open_profile_gives_rows_too():
    rows = load(m.make(sample.open_profile(), 2)).execute("SELECT count(*) FROM orders").fetchone()[0]
    assert rows >= 1600


def test_shuffle_and_family_sizes_lose_nothing():
    for n in (1, 2, 7, 1000, 65_537):
        x = np.arange(n)
        y = shuffle(x, n, 5)
        assert sorted(y) == list(x) and (shuffle(y, n, 5, back=True) == x).all()
    for parents, rows in ((10, 10), (10, 3), (300, 4000)):
        line = sizes(spread(1, 1, 2, 9), parents, rows)
        slots = np.arange(rows)
        rank = rank_at(slots, line)
        assert (start(rank, line) <= slots).all() and (start(rank + 1, line) > slots).all()


def test_spike_has_its_share():
    p, x = curve(spread(0, 10, 20), [[4.9, 0.3]])
    u = np.linspace(0, 1, 100_001)
    assert abs((np.interp(u, p, x) == 4.9).mean() - 0.3) < 0.001


def test_same_seed_same_rows_whatever_the_batch(monkeypatch):
    p = sample.closed_profile()
    rows = {}
    for size in (32_768, 97):
        monkeypatch.setattr(m, "BATCH", size)
        rows[size] = load(m.make(p, 2, seed=5))
    other = load(m.make(p, 2, seed=6))
    for t in p["tables"]:
        a, b, c = (x.execute(f"FROM {sample.q(t)}").fetchall() for x in (rows[32_768], rows[97], other))
        assert a == b and a != c, t


def test_a_row_does_not_depend_on_the_rows_beside_it(monkeypatch):
    """An orphan once took the group of the first parent in its batch, so an order had another total for its payment than for its refund."""
    monkeypatch.setattr(m, "WHOLE", 0)                       # as large tables do
    shop = m.plan(sample.closed_profile(), 2, 5, False)
    for t in shop["tables"].values():
        ids = np.arange(t["n"])
        together, alone = m.rowset(t, ids), [m.rowset(t, part) for part in np.array_split(ids[::-1], max(1, len(ids) // 50))]
        for c in t["cols"]:
            data, null = m.value(shop, together, c)
            got = dict(zip(ids.tolist(), zip(data.tolist() if isinstance(data, np.ndarray) else data.to_pylist(), null.tolist())))
            for part in alone:
                data, null = m.value(shop, part, c)
                for i, v, no in zip(part["ids"].tolist(), data.tolist() if isinstance(data, np.ndarray) else data.to_pylist(), null.tolist()):
                    assert no == got[i][1] and (no or v == got[i][0] or v != v), (t["name"], c, i)


def test_rows_grow_and_can_be_named():
    p = sample.closed_profile()
    con = load(m.make(p, {"orders": 1234, "customers": 77}))
    assert one(con, "SELECT count(*) FROM orders") == 1234 and one(con, "SELECT count(*) FROM customers") == 77
    assert one(con, "SELECT count(*) FROM products") == 60
    assert one(con, "SELECT count(*) FROM orders o ANTI JOIN customers c ON c.id = o.customer_id WHERE customer_id IS NOT NULL") < 40
    with pytest.raises(m.MakeError, match="nothing"):
        m.make(p, {"nothing": 1})


def test_types_are_those_of_the_source(shop, tmp_path):
    p = sample.closed_profile()
    for t, table in p["tables"].items():
        assert {c: t_ for c, t_, *_ in shop.execute(f"DESCRIBE {sample.q(t)}").fetchall()} == {c: x["type"] for c, x in table["columns"].items()}
    con = duckdb.connect()
    for form, read in (("parquet", "'{}/{}.parquet'"), ("csv", "read_csv('{}/{}.csv')"), ("json", "read_json('{}/{}.json')")):
        rows = m.write(m.make(p), tmp_path / form, form)
        for t in p["tables"]:
            source = read.format(tmp_path / form, t)
            assert one(con, f"SELECT count(*) FROM {source}") == rows[t]
            if form == "parquet":
                assert [x[1] for x in con.execute(f"DESCRIBE FROM {source}").fetchall()] == [c["type"] for c in p["tables"][t]["columns"].values()]
    m.write(m.make(p), tmp_path / "db", "duckdb")
    with duckdb.connect(str(tmp_path / "db" / "tables.duckdb"), read_only=True) as made:
        assert [x[1] for x in made.execute('DESCRIBE "customers"').fetchall()] == [c["type"] for c in p["tables"]["customers"]["columns"].values()]


def test_keys_joins_orphans(shop):
    p = sample.closed_profile()
    assert one(shop, "SELECT count(DISTINCT id) - count(*) FROM customers") == 0
    assert one(shop, "SELECT count(DISTINCT (order_id, line_no)) - count(*) FROM order_lines") == 0
    assert one(shop, "SELECT count(DISTINCT order_id) - count(*) FROM (SELECT DISTINCT * FROM orders)") == 0
    assert one(shop, "SELECT count(*) FILTER (NOT regexp_full_match(order_id, 'ORD-\\d{6}')) FROM orders") == 0
    b = p["between"][0]
    assert one(shop, "SELECT avg((c.id IS NULL)::INT) FROM orders o LEFT JOIN customers c ON c.id = o.customer_id") == pytest.approx(b["orphans"] + b["nulls"], abs=0.005)
    assert one(shop, "SELECT count(*) FROM returns ANTI JOIN order_lines USING (order_id, line_no)") == 0
    # line numbers run from 1 without a gap
    assert one(shop, "SELECT count(*) FROM (SELECT min(line_no) a, max(line_no) b, count(*) n FROM order_lines GROUP BY order_id) WHERE a <> 1 OR b <> n") == 0
    assert one(shop, "SELECT count(*) - count(DISTINCT orders) FROM orders") == pytest.approx(60, abs=10)


def test_children_per_parent(shop):
    want = dict(map(tuple, sample.closed_profile()["between"][0]["per_parent"]["quantiles"]))
    got = shop.execute("SELECT quantile_disc(k, [.5, .9, .99]) FROM (SELECT count(*) k FROM orders JOIN customers ON id = customer_id GROUP BY id)").fetchone()[0]
    assert abs(got[0] - want[.5]) <= 1 and abs(got[1] - want[.9]) <= 1.5 and got[2] >= want[.99] * 0.7


def test_rules_hold(shop):
    for rule in ("amount = goods + shipping - discount", "shipped_at IS NULL OR ordered_at <= shipped_at", "(status = 'open') = (shipped_at IS NULL)", "channel <> 'channel_1' OR discount = 0"):
        assert one(shop, f"SELECT count(*) FROM orders WHERE NOT ({rule})") == 0, rule
    assert one(shop, "SELECT count(*) FROM order_lines WHERE line_total <> quantity * price") == 0
    assert one(shop, "SELECT count(*) FROM (SELECT DISTINCT * FROM orders) JOIN (SELECT order_id, sum(line_total) s FROM order_lines GROUP BY 1) USING (order_id) WHERE goods <> s") == 0
    assert one(shop, "SELECT count(*) FROM orders JOIN customers ON id = customer_id WHERE created_at > ordered_at") == 0
    assert one(shop, "SELECT count(*) FROM customers WHERE (street IS NULL) <> (zip IS NULL)") == 0
    assert one(shop, """SELECT count(*) FROM (SELECT customer_total AS t, sum(amount) OVER (PARTITION BY customer_id ORDER BY ordered_at, order_id) AS s
                        FROM (SELECT DISTINCT * FROM orders) WHERE customer_id IS NOT NULL) WHERE t <> s""") == 0


def test_shares_pairs_and_time(shop):
    p = sample.closed_profile()["tables"]
    for t, c in (("orders", "status"), ("customers", "segment"), ("customers", "city")):
        rows = dict(shop.execute(f"SELECT {c}, count(*) / (SELECT count(*) FROM {t}) FROM {t} GROUP BY 1").fetchall())
        for value, share in p[t]["columns"][c]["values"]:
            assert rows[value] == pytest.approx(share, abs=0.02), (c, value)
    for a, b, share, _ in p["orders"]["within"]["categories_categories"][0]["cells"]:
        if a is None or b is None:
            continue
        status = p["orders"]["columns"]["status"]["values"][a][0]
        assert one(shop, f"SELECT avg((status = '{status}' AND channel = 'channel_{b}')::INT) FROM orders") == pytest.approx(share, abs=0.025)
    months = dict(shop.execute("SELECT strftime(ordered_at, '%Y-%m'), count(*) FROM orders GROUP BY 1").fetchall())
    for month, k in sample.closed_profile()["over_time"]["orders"]["rows"]:
        assert k is None or months[month] == pytest.approx(20 * k, rel=0.2), month
    app = lambda where: one(shop, f"SELECT avg((channel = 'channel_2')::INT) FROM orders WHERE {where}")
    assert app("ordered_at < '2025-05-01'") < 0.18 and app("ordered_at >= '2025-08-01'") > 0.35


def test_rank_correlation_is_kept():
    names = ["a", "b", "c"]
    want = [[1, .8, -.6], [.8, 1, -.3], [-.6, -.3, 1]]
    cols = {n: column("DOUBLE", numbers=spread(1, 5, 200)) for n in names}
    con = load(m.make(profile({"t": (20_000, [], cols, {"rank_correlation": {"columns": names, "matrix": want, "rows": 20_000}})})))
    got = con.execute("SELECT corr(x, y), corr(x, z), corr(y, z) FROM (SELECT rank() OVER (ORDER BY a) x, rank() OVER (ORDER BY b) y, rank() OVER (ORDER BY c) z FROM t)").fetchone()
    assert got == pytest.approx((.8, -.6, -.3), abs=0.03)


def test_persons_agree_and_reach_nobody(shop):
    assert one(shop, "SELECT count(*) FROM customers WHERE lower(replace(trim(name), ' ', '.')) <> regexp_replace(lower(split_part(email, '@', 1)), '\\d', '', 'g')") == 0
    assert one(shop, "SELECT count(*) FROM customers WHERE NOT regexp_matches(lower(trim(email)), '@example\\.(com|org|net)$')") == 0
    assert one(shop, "SELECT count(*) FROM customers WHERE NOT starts_with(phone, '+99 9')") == 0


def test_faults_and_clean(shop):
    p = sample.closed_profile()["tables"]["customers"]["columns"]
    assert one(shop, "SELECT avg((trim(note) = '')::INT) FROM customers WHERE note IS NOT NULL") * (1 - p["note"]["nulls"]) == pytest.approx(p["note"]["empty"], abs=0.02)
    assert one(shop, "SELECT avg((country <> trim(upper(country)))::INT) FROM customers") == pytest.approx(p["country"]["text"]["other_spelling"], abs=0.012)
    assert one(shop, "SELECT avg((\"valid until\" = '9999-12-31')::INT) FROM orders") == pytest.approx(0.06, abs=0.03)
    clean = load(m.make(sample.closed_profile(), 5, clean=True))
    assert one(clean, "SELECT count(*) - count(DISTINCT orders) FROM orders") == 0
    assert one(clean, "SELECT count(*) FROM orders ANTI JOIN customers ON id = customer_id WHERE customer_id IS NOT NULL") == 0
    assert one(clean, "SELECT count(*) FROM customers WHERE trim(note) = '' OR country <> trim(country)") == 0
    assert one(clean, "SELECT count(*) FROM orders WHERE \"valid until\" > '3000-01-01'") == 0


def test_keys_that_follow_a_time_and_limits():
    cols = {"id": column("INTEGER", "key", text={"patterns": [["9999", 1.0]]}, sequence={"grows_with_row": True, "gaps": 0}),
            "at": column("TIMESTAMP", "timestamp", times={"quantiles": [[p, f"2025-{1 + round(11 * p):02d}-15"] for p in (0, .1, .5, .9, 1)], "ends": ["2025-01-15", "2025-12-15"],
                                                          "grain": "second", "weekday": [.2, .2, .2, .2, .2, 0, 0], "hour": [0] * 8 + [.1] * 10 + [0] * 6}),
            "total": column("DECIMAL(12,2)", "amount", numbers=spread(1, 50, 300)),
            "fee": column("DECIMAL(6,2)", "amount", numbers=spread(0, 0, 4.9, 4.9), values=[[0, .5], [4.9, .5]], values_hidden=0.0),
            "size": column("VARCHAR", "category", values=[["small", .5], ["big", .5]], values_hidden=0.0, text={"case": {"lower": 1}, "other_spelling": 0})}
    within = {"follows": [{"column": "id", "follows": "at", "share": 1.0, "rows": 5000}],
              "limits": [{"column": "fee", "is": 0, "when": "total", "op": ">=", "value": 75, "share": 1.0, "rows": 2000, "else": 0.0, "rows_else": 3000}],
              "categories_numbers": [{"category": "size", "number": "total", "strength": .7, "groups": [{"at": 0, "rows": 2500, **spread(1, 25, 50)}, {"at": 1, "rows": 2500, **spread(50, 100, 300)}]}]}
    con = load(m.make(profile({"t": (5000, [["id"]], cols, within)})))
    assert one(con, 'SELECT count(*) FROM (SELECT "at" < lag("at") OVER (ORDER BY id) AS back FROM t) WHERE back') == 0
    assert one(con, 'SELECT count(*) FROM t WHERE isodow("at") > 5 OR hour("at") NOT BETWEEN 8 AND 17') == 0
    assert one(con, "SELECT count(*) FROM t WHERE (total >= 75) <> (fee = 0)") == 0
    assert one(con, "SELECT avg((size = 'big')::INT) FROM t WHERE total > 55") > 0.97


def test_what_real_tables_have(tmp_path):
    """0 rows, 1 row, only nulls, constants, NaN, wide decimals, old and far dates, nested types, odd names."""
    day = {"quantiles": [[0, "0001-01-01"], [.5, "2020-01-01"], [1, "9999-12-31"]], "ends": ["0001-01-01", "9999-12-31"], "grain": "day"}
    cols = {'a "b" select': column("DECIMAL(38,10)", numbers=spread(-1e27, 0, 1e27)), "Größe": column("HUGEINT", numbers=spread(0, 1e30)), "none": column("VARCHAR", "text", nulls=1.0),
            "one": column("INTEGER", numbers=spread(7, 7), distinct=1), "x": column("DOUBLE", numbers=spread(0, 1) | {"not_finite": .1}), "d": column("DATE", "date", times=day),
            "ts": column("TIMESTAMP WITH TIME ZONE", "timestamp"), "ns": column("TIMESTAMP_NS", "timestamp"), "s": column("STRUCT(a INTEGER, b VARCHAR[])", "other", nulls=.3), "l": column("INTEGER[]", "other"),
            "m": column("MAP(VARCHAR, INTEGER)", "other"), "b": column("BLOB", "other"), "u": column("UUID", "uuid"), "f": column("BOOLEAN", "flag"), "t": column("TIME", "time"), "i": column("INTERVAL", "other"),
            "long": column("VARCHAR", "text", text={"length": spread(5, 50, 100_000), "patterns": []}), "tiny": column("UTINYINT", numbers=spread(0, 255)), "big": column("UBIGINT", "key"),
            "e": column("ENUM('p', 'q')", "category", codes=[.5, .5])}
    for rows in (0, 1, 300):
        con = load(m.make(profile({"odd": (rows, [["big"]], cols, {})})))
        assert one(con, "SELECT count(*) FROM odd") == rows
    m.write(m.make(profile({"odd": (30, [["big"]], cols, {})})), tmp_path / "x.duckdb", "duckdb")
    with duckdb.connect(str(tmp_path / "x.duckdb"), read_only=True) as made:
        types = {c: t for c, t, *_ in made.execute("DESCRIBE odd").fetchall()}
    assert {c: t for c, t in types.items() if c != 'e'} == {c: x['type'] for c, x in cols.items() if c != 'e'}
    assert con.execute('SELECT count("none"), count(DISTINCT "one"), count(*) FILTER (isnan(x)) > 5, count(DISTINCT big), count(s) < 260 FROM odd').fetchone() == (0, 1, True, 300, True)
    assert one(con, "SELECT max(length(long)) FROM odd") > 20_000


def test_keys_of_two_columns_differ():
    cols = {"day": column("DATE", "date", distinct=100, distinct_share=.02, times={"quantiles": [[0, "2025-01-01"], [1, "2025-04-10"]], "ends": ["2025-01-01", "2025-04-10"], "grain": "day"}),
            "station": column("VARCHAR", "category", distinct=50, values=[[f"S{i}", .02] for i in range(50)], values_hidden=0.0), "v": column("DOUBLE", numbers=spread(0, 9))}
    con = load(m.make(profile({"t": (5000, [["day", "station"]], cols, {})}), 0.9))
    assert one(con, "SELECT count(*) - count(DISTINCT (day, station)) FROM t") == 0


def test_text_length_and_calm_words(shop):
    want = dict(map(tuple, sample.closed_profile()["tables"]["customers"]["columns"]["note"]["text"]["length"]["quantiles"]))
    assert one(shop, "SELECT median(length(note)) FROM customers WHERE trim(note) <> ''") == pytest.approx(want[.5], abs=2)
    assert not re.search("Anna|Berlin", one(shop, "SELECT string_agg(note) FROM customers"))


def test_no_harm_from_a_type_in_the_file():
    with pytest.raises(m.MakeError):
        m.make(profile({"t": (3, [], {"a": column("INTEGER); DROP TABLE x; --")}, {})}))


def test_what_a_closed_profile_says_only_as_a_share():
    """The same few staff names again and again, birth dates that stand for unknown, prices with .99."""
    price = column("DECIMAL(10,2)", "amount", numbers=spread(1, 50, 400) | {"decimals": 2, "endings": [[0.99, 0.7]], "spikes": [[4.99, 0.1]]},
                   values=[[4.99, 0.1]], values_hidden=0.9)
    p = profile({"tickets": (20_000, [["id"]], {
        "id": column("BIGINT", "key"), "staff": column("VARCHAR", "person", part="full", distinct=8, distinct_share=0.0004),
        "born": column("DATE", "birth_date", odd_share=0.05), "price": price}, {})})
    con = duckdb.connect()
    made = pa.Table.from_batches([b for _, b in m.make(p, 1, 3)])
    con.register("t", made)
    staff, odd, nines, spike = con.execute("""SELECT count(DISTINCT staff), avg((born = DATE '1900-01-01')::INT), avg((price % 1 = 0.99)::INT),
        avg((price = 4.99)::INT) FROM t""").fetchone()
    assert staff == 8
    assert abs(odd - 0.05) < 0.01 and abs(nines - 0.7) < 0.03 and abs(spike - 0.1) < 0.03


def test_two_kinds_of_children_are_missing_together():
    """An open order has no payment and no parcel; drawn on their own, nearly no order is without both."""
    def children(name, none):
        groups = [{"at": 0, "rows": 16_000, "none": none, "mean": 1 - none}, {"at": 1, "rows": 4_000, "none": 1, "mean": 0}]
        share = 0.8 * none + 0.2
        return {"from": [name, "order_id"], "to": ["orders", "id"], "found": round(20_000 * (1 - share)), "orphans": 0, "nulls": 0, "from_unique": True, "to_unique": True,
                "per_parent": spread(1, 1) | {"none": share, "by": [{"category": "status", "strength": 1, "groups": groups}]}, "joined": {}, "why": "name"}
    status = column("VARCHAR", "category", distinct=2, distinct_share=0.0001, values=[["paid", 0.8], ["open", 0.2]], values_hidden=0.0)
    p = profile({"orders": (20_000, [["id"]], {"id": column("BIGINT", "key"), "status": status}, {}),
                 "payments": (16_000, [], {"order_id": column("BIGINT", "id")}, {}), "parcels": (11_200, [], {"order_id": column("BIGINT", "id")}, {})},
                [children("payments", 0.0), children("parcels", 0.3)])
    made = {}
    for t, b in m.make(p, 1, 5):
        made.setdefault(t, []).append(b)
    con = duckdb.connect()
    for t, b in made.items():
        con.register(t, pa.Table.from_batches(b))
    for table, paid in (("payments", 1.0), ("parcels", 0.7)):
        got = dict(con.execute(f"SELECT status, avg((id IN (SELECT order_id FROM {table}))::INT) FROM orders GROUP BY 1").fetchall())
        assert got["open"] < 0.02 and abs(got["paid"] - paid) < 0.03
    assert abs(con.execute("SELECT avg((status = 'open')::INT) FROM orders").fetchone()[0] - 0.2) < 0.02


def moments(low, high, grain="second"):
    points = np.linspace(np.datetime64(low, "s").astype(float), np.datetime64(high, "s").astype(float), 5)
    text = [str(np.datetime64(int(x), "s"))[:10 if grain == "day" else 19] for x in points]
    return {"quantiles": [[p, t] for p, t in zip((0, .25, .5, .75, 1), text)], "ends": [text[0], text[-1]], "grain": grain}


def relation(child, parent, **more):
    return {"from": child, "to": parent, "found": 1.0, "orphans": 0.0, "nulls": 0.0, "rows": 1000} | more


def test_a_key_is_the_same_text_in_every_batch(monkeypatch):
    """The width once hung on the highest number of a batch: above a size children lost their parents."""
    monkeypatch.setattr(m, "BATCH", 97)
    monkeypatch.setattr(m, "WHOLE", 0)
    no = lambda kind: column("VARCHAR", kind, text={"patterns": patterns, "prefix": prefix})
    some = ([["A-999", 1.0]], ["C-", 1.0]), ([["AAA99", 1.0]], None), ([["A99", .5], ["A999", .5]], None)
    for (patterns, prefix), times in ((x, k) for x in some for k in (1, 6)):
        p = profile({"customers": (900, [["no"]], {"no": no("key")}, {}), "orders": (900, [], {"no": no("id") | {"distinct": 600}}, {})}, [relation(["orders", "no"], ["customers", "no"], orphans=.1, found=.9)])
        con = load(m.make(p, times))
        assert one(con, "SELECT count(*) - count(DISTINCT no) FROM customers") == 0
        assert one(con, "SELECT count(DISTINCT length(no)) FROM customers") <= len(patterns)
        assert one(con, "SELECT avg((no IN (SELECT no FROM customers))::INT) FROM orders") == pytest.approx(.9, abs=.02)


def test_a_code_with_few_values_keeps_its_pattern():
    group = column("VARCHAR", "code", distinct=8, distinct_share=.001, text={"patterns": [["A+", .6], ["AA-", .4]]})
    con = load(m.make(profile({"t": (5000, [], {"group": group}, {})})))
    assert con.execute("SELECT count(DISTINCT \"group\"), bool_and(regexp_full_match(\"group\", '[A-Z]\\+|[A-Z]{2}-')) FROM t").fetchone() == (8, True)


def test_the_own_key_of_a_table_stays_unique():
    whole = lambda kind: column("BIGINT", kind, text={"patterns": [["9999", 1.0]]})
    at = lambda: column("TIMESTAMP", "timestamp", times=moments("2025-01-01", "2025-12-31"))
    runs, tasks = {"run": whole("key"), "at": at()}, {"run": whole("id"), "step": column("BIGINT", "count", distinct=5, distinct_share=.002, sequence={"restarts_per": ["run"], "starts_at": 1}), "at": at()}
    many = {"per_parent": {"none": 0.0, "parents": 1000, **spread(1, 2, 5)}}
    con = load(m.make(profile({"runs": (1000, [["run"]], runs, {}), "tasks": (2500, [["run", "step"]], tasks, {})},
                              [relation(["runs", "run", "at"], ["tasks", "run", "at"]), relation(["tasks", "run"], ["runs", "run"], **many)])))
    assert con.execute("SELECT count(*), count(DISTINCT run) FROM runs").fetchone() == (1000, 1000)
    assert one(con, "SELECT count(*) FROM tasks JOIN runs USING (run)") == 2500
    # one address for a customer, and more addresses asked for than there are customers
    one_each = profile({"customers": (1000, [["id"]], {"id": whole("key")}, {}), "addresses": (980, [["id"]], {"id": whole("key")}, {})}, [relation(["addresses", "id"], ["customers", "id"])])
    con = load(m.make(one_each, {"customers": 100, "addresses": 5000}))
    assert con.execute("SELECT count(DISTINCT id), count(DISTINCT id) FILTER (id IN (SELECT id FROM customers)) FROM addresses").fetchone() == (5000, 100)
    land = column("VARCHAR", "code", codes=[.004] * 200, text={"patterns": [["AA", 1.0]]})
    assert one(load(m.make(profile({"countries": (250, [["land"]], {"land": land}, {})}))), "SELECT count(DISTINCT land) FROM countries") == 250


def test_wide_decimals_and_long_keys_do_not_overflow():
    wide = lambda **more: column("DECIMAL(38,18)", "amount", **more)
    cols = {"id": column("DECIMAL(38,0)", "key", text={"patterns": [["9" * 38, 1.0]]}), "no": column("UBIGINT", "key", text={"patterns": [["9" * 20, 1.0]]}),
            "used": wide(numbers=spread(1, 450, 900) | {"decimals": 6}), "price": wide(numbers=spread(.1, .5, 2) | {"decimals": 2}), "cost": wide(numbers=spread(.1, 200, 1800) | {"decimals": 8}),
            "big": wide(numbers=spread(1e10, 5e10, 9e11) | {"decimals": 18})}
    within = {"sums": [{"column": "cost", "equals": [["used", "*", "price"]], "share": 1.0, "rows": 3000, "tolerance": 1e-9}]}
    child = {"id": column("DECIMAL(38,0)", "id", text=cols["id"]["text"])}
    con = load(m.make(profile({"usage": (3000, [["id"], ["no"]], cols, within), "notes": (2000, [], child, {})}, [relation(["notes", "id"], ["usage", "id"])])))
    assert con.execute("SELECT count(DISTINCT id), count(DISTINCT no), min(length(id::VARCHAR)) FROM usage").fetchone() == (3000, 3000, 38)
    assert one(con, "SELECT count(*) FROM notes JOIN usage USING (id)") == 2000
    assert one(con, "SELECT count(*) FROM usage WHERE abs(cost::DOUBLE - used::DOUBLE * price::DOUBLE) > 1e-8 OR cost <= 0") == 0
    low, high = con.execute("SELECT min(big), max(big) FROM usage").fetchone()
    assert 1e10 <= low and high <= 9.1e11


def test_types_without_their_inner_side_are_made_as_empty_json(tmp_path):
    long = {"length": spread(8, 20, 60), "patterns": []}
    cols = {"id": column("BIGINT", "key")} | {t: column(t, "other", nulls=.3, text=long) for t in ("STRUCT", "STRUCT[]", "MAP", "UNION", "JSON", "OTHER")}
    p = profile({"t": (500, [["id"]], cols, {})})
    assert m.not_made(p) == ["t.STRUCT", "t.STRUCT[]", "t.MAP", "t.UNION", "t.JSON", "t.OTHER"]
    for form in ("parquet", "csv", "json", "duckdb"):
        m.write(m.make(p), tmp_path, form)
        con = duckdb.connect()
        if form == "duckdb":
            con.execute(f"ATTACH '{tmp_path}/tables.duckdb' AS made (READ_ONLY)")
        source = "made.t" if form == "duckdb" else f"'{tmp_path}/t.{form}'"
        assert one(con, f"SELECT count(*) FROM {source}") == 500
        for c in list(cols)[1:] if form in ("parquet", "duckdb") else []:
            nulls, lengths, valid = con.execute(f'SELECT avg(("{c}" IS NULL)::INT), median(length("{c}"::VARCHAR)), bool_and(json_valid("{c}"::VARCHAR)) FROM {source}').fetchone()
            assert abs(nulls - .3) < .07 and 14 < lengths < 28 and valid, c


def test_a_duration_is_exactly_end_minus_start():
    sizes_ = {"second": 1, "minute": 60, "day": 86400}
    for type_, grain, unit, way in (("TIMESTAMP", "second", "second", "round"), ("TIMESTAMP", "second", "minute", "round"), ("TIMESTAMP", "second", "minute", "floor"), ("TIMESTAMP", "second", "second", "exact"),
                                    ("TIMESTAMP", "millisecond", "second", "round"), ("DATE", "day", "day", "round"), ("DATE", "day", "day", "exact")):
        size, kind = sizes_[unit], "date" if type_ == "DATE" else "timestamp"
        cols = {c: column(type_, kind, times=moments("2025-01-01", "2025-12-31", grain)) for c in ("a", "b")} | {"took": column("BIGINT", "number", numbers=spread(1, 5, 30) | {"integer": True, "step": 1})}
        order = [{"first": "a", "op": "<", "then": "b", "share": 1.0, "rows": 4000, "gap_seconds": spread(size, 5 * size, 30 * size)}]
        for some in (order, []):                          # also when no order between the two is known
            within = {"order": some, "durations": [{"column": "took", "first": "a", "then": "b", "unit": unit, "way": way, "share": 1.0, "rows": 4000}]}
            con = load(m.make(profile({"t": (4000, [], cols, within)})))
            seconds = f"(epoch(b::TIMESTAMP) - epoch(a::TIMESTAMP)) / {size}"
            assert one(con, f"SELECT count(*) FROM t WHERE took <> {'floor' if way == 'floor' else 'round'}({seconds}) OR b <= a") == 0, (type_, grain, unit, way)


def test_an_order_without_exception_holds_when_the_time_between_is_empty():
    at = lambda nulls: column("TIMESTAMP", "timestamp", nulls=nulls, times=moments("2025-01-01", "2025-12-31"))
    rule = lambda a, b, gap, rows: {"first": a, "op": "<=", "then": b, "share": 1.0, "rows": rows, "gap_seconds": spread(1, gap, 9 * gap)}
    within = {"order": [rule("opened", "seen", 600, 3500), rule("seen", "solved", 3600, 2500), rule("opened", "solved", 4200, 2700)]}
    con = load(m.make(profile({"alerts": (5000, [], {"opened": at(0), "seen": at(.3), "solved": at(.4)}, within)})))
    assert con.execute("SELECT count(*) FILTER (solved < opened), count(*) FILTER (solved < seen), count(*) FILTER (seen < opened), count(solved) > 2500 FROM alerts").fetchone() == (0, 0, 0, True)


def test_an_order_holds_when_the_later_time_sorts_the_table():
    at = lambda: column("TIMESTAMP", "timestamp", times=moments("2025-01-01", "2025-12-31"))
    within = {"follows": [{"column": "id", "follows": "logged", "share": 1.0, "rows": 5000}],
              "order": [{"first": "happened", "op": "<=", "then": "logged", "share": 1.0, "rows": 5000, "gap_seconds": spread(1, 600, 5400)}]}
    con = load(m.make(profile({"events": (5000, [["id"]], {"id": column("BIGINT", "key"), "happened": at(), "logged": at()}, within)})))
    assert one(con, "SELECT count(*) FROM events WHERE happened > logged") == 0
    assert one(con, "SELECT median(epoch(logged) - epoch(happened)) FROM events") == pytest.approx(600, abs=60)


def test_a_measure_that_never_repeats_keeps_its_range():
    cols = {"rate": column("DECIMAL(18,8)", "number", distinct=2200, distinct_share=1.0, numbers=spread(.8, 1, 1.3) | {"decimals": 4}), "seen": column("TIMESTAMP", "timestamp", distinct=2200, distinct_share=1.0, times=moments("2025-01-01", "2025-12-31")),
            "hour": column("TIMESTAMP", "timestamp", distinct=2200, distinct_share=1.0, times=moments("2025-01-01", "2025-04-02", "hour"))}
    con = load(m.make(profile({"rates": (2200, [["rate"], ["seen"], ["hour"]], cols, {})})))
    assert one(con, "SELECT count(DISTINCT rate) FROM rates") == 2200 and one(con, "SELECT median(rate)::DOUBLE FROM rates") == pytest.approx(1.05, abs=.02)
    low, high, months, hours, last = con.execute("SELECT min(rate)::DOUBLE, max(rate)::DOUBLE, count(DISTINCT month(seen)), count(DISTINCT hour), max(hour)::VARCHAR FROM rates").fetchone()
    assert .8 <= low and high <= 1.3 and months == 12 and hours == 2200 and last < "2025-04-03"


def test_a_limit_is_read_in_its_own_direction():
    """From 5,000 on every claim goes to an expert. Experts also take smaller ones, unless nobody else says so."""
    def made(elsewhere):
        cols = {"amount": column("DECIMAL(12,2)", "amount", numbers=spread(0, 2000, 4000, 6000, 8000)), "track": column("VARCHAR", "category", values=[["expert", .6], ["clerk", .4]], values_hidden=0.0)}
        limit = {"column": "track", "is": None, "place": 0, "when": "amount", "op": ">=", "value": 5000, "share": 1.0, "rows": 3750, "else": elsewhere, "rows_else": 6250}
        return load(m.make(profile({"claims": (10_000, [], cols, {"limits": [limit]})})))
    con = made(.36)
    assert one(con, "SELECT count(*) FROM claims WHERE amount >= 5000 AND track <> 'expert'") == 0
    assert one(con, "SELECT min(amount) FROM claims WHERE track = 'expert'") < 200
    assert one(con, "SELECT avg((track = 'expert')::INT) FROM claims WHERE amount < 5000") == pytest.approx(.36, abs=.03)
    assert one(made(0.0), "SELECT count(*) FROM claims WHERE (amount >= 5000) <> (track = 'expert')") == 0


def test_numbers_and_dates_kept_as_text_are_written_the_same_way():
    cols = {"day": column("INTEGER", "date", distinct_share=1.0, distinct=700, read_as={"as": "date", "format": "%Y%m%d", "share": 1.0}, times=moments("2024-01-01", "2025-12-01", "day"), text={"patterns": [["99999999", 1.0]]}),
            "sent": column("VARCHAR", "date", read_as={"as": "date", "format": "%d.%m.%Y", "share": 1.0}, times=moments("2024-01-01", "2025-12-01", "day"), text={"patterns": [["99.99.9999", 1.0]]}),
            "paid": column("VARCHAR", "date", read_as={"as": "date", "format": "%d.%m.%Y", "share": 1.0}, times=moments("2024-01-01", "2025-12-01", "day"), text={"patterns": [["99.99.9999", 1.0]]}),
            "seen": column("VARCHAR", "timestamp", read_as={"as": "timestamp", "format": "%Y-%m-%dT%H:%M:%SZ", "share": .97}, times=moments("2024-01-01", "2025-12-01")),
            "net": column("VARCHAR", "amount", read_as={"as": "number", "decimal": ",", "thousands": ".", "digits": 2, "share": 1.0}, numbers=spread(10, 900, 5000) | {"decimals": 2}),
            "gross": column("VARCHAR", "amount", nulls=.1, read_as={"as": "number", "decimal": ",", "thousands": ".", "digits": 2, "share": 1.0}, numbers=spread(12, 1080, 6000) | {"decimals": 2})}
    within = {"sums": [{"column": "gross", "equals": [[1.2, "*", "net"]], "share": 1.0, "rows": 700, "tolerance": .01}],
              "order": [{"first": "sent", "op": "<=", "then": "paid", "share": 1.0, "rows": 700, "grain": "day", "gap_seconds": spread(0, 864_000, 2_592_000)}]}
    fact = {"day": cols["day"] | {"kind": "id", "distinct_share": .1}}
    con = load(m.make(profile({"days": (700, [["day"]], cols, within), "facts": (3000, [], fact, {})}, [relation(["facts", "day"], ["days", "day"])])))
    assert [t for _, t, *_ in con.execute("DESCRIBE days").fetchall()] == [c["type"] for c in cols.values()]
    assert one(con, "SELECT count(DISTINCT strptime(day::VARCHAR, '%Y%m%d')) FROM days") == 700
    assert one(con, "SELECT count(*) FROM facts JOIN days USING (day)") == 3000
    assert one(con, "SELECT count(*) FROM days WHERE strptime(sent, '%d.%m.%Y') > strptime(paid, '%d.%m.%Y')") == 0
    assert one(con, "SELECT avg((try_strptime(seen, '%Y-%m-%dT%H:%M:%SZ') IS NULL)::INT) FROM days") == pytest.approx(.03, abs=.02)
    number = lambda c: f"replace(replace({c}, '.', ''), ',', '.')::DECIMAL(12,2)"
    assert one(con, f"SELECT count(*) FROM days WHERE abs({number('gross')} - 1.2 * {number('net')}) > .0051") == 0
    assert one(con, "SELECT count(*) FROM days WHERE NOT regexp_full_match(net, '\\d{1,3}(\\.\\d{3})*,\\d\\d')") == 0


def test_keys_of_several_columns_do_not_repeat():
    """The columns of a key help each other when one alone has too few values: 5 steps with 3 lines each, 40 places on 30 days."""
    whole = lambda kind, *values, **more: column("BIGINT", kind, numbers=spread(*values) | {"integer": True, "step": 1}, **more)
    run = lambda kind: column("BIGINT", kind, text={"patterns": [["9999", 1.0]]})
    few = lambda n: {"distinct": n, "distinct_share": .001, "values": [[i + 1, 1 / n] for i in range(n)], "values_hidden": 0.0}
    logs = {"run": run("id"), "step": whole("number", 1, 5, **few(5)), "line": whole("number", 1, 3, **few(3)), "word": column("VARCHAR", "id", distinct=6, distinct_share=.001, text={"patterns": [["aaaa", 1.0]]})}
    each = {"per_parent": {"none": 0.0, "parents": 500, **spread(1, 5, 15)}}
    tasks = {"run": run("id"), "name": column("VARCHAR", "id", distinct=4, distinct_share=.002, text={"patterns": [["aaaa", 1.0]]})}
    grid = {"place": whole("number", 0, 39, distinct=40, distinct_share=.03), "day": column("DATE", "date", distinct=30, distinct_share=.025, times=moments("2025-01-01", "2025-01-30", "day"))}
    p = profile({"runs": (500, [["run"]], {"run": run("key")}, {}), "logs": (3000, [["run", "step", "line"]], logs, {}), "tasks": (1200, [["run", "name"]], tasks, {}), "grid": (1200, [["place", "day"]], grid, {})},
                [relation(["logs", "run"], ["runs", "run"], **each), relation(["tasks", "run"], ["runs", "run"], per_parent={"none": 0.0, "parents": 500, **spread(1, 2, 4)})])
    for times in (1, .4):
        con = load(m.make(p, times))
        for t, k in (("logs", "run, step, line"), ("tasks", "run, name"), *([("grid", "place, day")] if times == 1 else [])):
            assert one(con, f"SELECT count(*) - count(DISTINCT ({k})) FROM {t}") == 0, (t, times)


def test_a_failure_leaves_no_half_folder(tmp_path):
    def batches():
        yield "a", pa.record_batch({"x": [1]})
        yield "b", pa.record_batch({"x": [1]})
        raise m.MakeError("b.x cannot be made")
    for form in ("parquet", "csv", "duckdb"):
        with pytest.raises(m.MakeError, match="b.x"):
            m.write(batches(), tmp_path / form, form)
        assert not list((tmp_path / form).iterdir())


def closed_of(sql, **options):
    from profiler import sources
    from profiler.profile import profile_sources
    con = sources.connect()
    con.execute(sql)
    views = {t: f'"{t}"' for t, in con.execute("SELECT table_name FROM duckdb_tables()").fetchall()}
    return profile_sources(con, views, {"anonymize": True, **options})


def test_a_table_that_points_to_itself_and_shares_its_parent():
    """A cancelling bill has the stay of the bill it cancels."""
    p = closed_of("""CREATE TABLE stays AS SELECT i AS stay_id, i % 7 AS days FROM range(1000) t(i);
        CREATE TABLE bills AS SELECT 'B' || (10000 + i) AS bill, hash(i % 3000, 1) % 1000 AS stay_id, CASE WHEN i >= 3000 THEN 'B' || (10000 + i % 3000) END AS cancels, (hash(i) % 9000) / 100 AS amount FROM range(3300) t(i)""")
    assert ["bills", "cancels"] in [b["from"] for b in p["between"]]
    con = load(m.make(p, None, 1))
    assert one(con, "SELECT count(*) FROM bills SEMI JOIN stays USING (stay_id)") > 3200


def test_rows_that_never_repeat_are_no_copies():
    """Five columns with few values each, no key known, and no row stands twice."""
    p = closed_of("""CREATE TABLE grid AS SELECT a, b, c, d, e FROM range(8) t(a), (SELECT unnest(['red', 'blue', 'green', 'grey', 'pink']) b), (SELECT unnest(['s', 'm', 'l', 'xl']) c),
        (SELECT unnest(['spring', 'fall', 'winter']) d), (SELECT unnest([true, false]) e) WHERE hash(a, b, c, d, e) % 10 < 7""")
    con = load(m.make(p, None, 1))
    assert not p["tables"]["grid"]["keys"] and one(con, "SELECT count(*) - (SELECT count(*) FROM (SELECT DISTINCT * FROM grid)) FROM grid") == 0
