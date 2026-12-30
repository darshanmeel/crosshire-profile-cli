"""--limit: what is drawn must keep the joins, and a part is no proof for an older output."""
import json
import sqlite3

import duckdb
import pytest

from profiler import sources
from profiler.__main__ import main

parametrize = pytest.mark.parametrize


def database(path, *statements, wal=False):
    with sqlite3.connect(path) as con:
        if wal:
            con.execute("PRAGMA journal_mode = WAL")
        for s in statements:
            con.execute(s)
    con.close()
    return path


def numbers(n):
    return f"WITH RECURSIVE t(i) AS (SELECT 0 UNION ALL SELECT i + 1 FROM t WHERE i < {n - 1})"


def drawn(source, limit, **more):
    con = sources.connect()
    v = sources.open_sources(con, [str(source)], read={"limit": limit} | more)
    return con, v, {t: con.execute(f"SELECT count(*) FROM {x}").fetchone()[0] for t, x in v.items()}


def found(con, v, child, column, parent, key):
    return con.execute(f"SELECT avg(({column} IN (SELECT {key} FROM {v[parent]}))::INT) FROM {v[child]} WHERE {column} IS NOT NULL").fetchone()[0]


@parametrize("first, step", [(1, 1), (1735000000000, 977), (-20000, 1), (7 << 40, 1 << 33)])
def test_every_sort_of_key_is_drawn(tmp_path, first, step):
    db = database(tmp_path / "a.db", "CREATE TABLE events (event_id INTEGER PRIMARY KEY, n INT)", f"INSERT INTO events {numbers(20000)} SELECT {first} + i * {step}, i % 7 FROM t")
    assert 850 <= drawn(db, 1000)[2]["events"] <= 1150


@parametrize("parent", ["TABLE", "VIEW"])
def test_joins_without_a_declared_key(tmp_path, parent):
    """INT and INTEGER are one sort, and a view is drawn the same way in both statements."""
    first = ["CREATE TABLE customers (customer_id INTEGER PRIMARY KEY, x INT)"] if parent == "TABLE" else ["CREATE TABLE base (customer_id INTEGER PRIMARY KEY, x INT)", "CREATE VIEW customers AS SELECT * FROM base"]
    db = database(tmp_path / "a.db", *first, f"INSERT INTO {'customers' if parent == 'TABLE' else 'base'} {numbers(20000)} SELECT i + 1, i % 5 FROM t",
                  "CREATE TABLE orders (order_id INTEGER PRIMARY KEY, customer_id INT)", f"INSERT INTO orders {numbers(60000)} SELECT i, CASE WHEN i % 50 > 0 THEN 1 + i * 7919 % 20000 ELSE 900000 + i END FROM t")
    con, v, rows = drawn(db, 2000, tables=["customers", "orders"])
    assert 1600 <= rows["orders"] <= 2400 and 1700 <= rows["customers"] <= 2300, rows
    assert .96 <= found(con, v, "orders", "customer_id", "customers", "customer_id") <= .995          # one in 50 is an orphan, as in the source


def test_a_fact_table_with_three_parents_and_a_tree(tmp_path):
    tables = [s for t in ("customers", "products", "shops") for s in (f"CREATE TABLE {t} (id INTEGER PRIMARY KEY, x INT)", f"INSERT INTO {t} {numbers(30000)} SELECT i, i % 9 FROM t")]
    db = database(tmp_path / "a.db", *tables, "CREATE TABLE sales (sale_id INTEGER PRIMARY KEY, c INT REFERENCES customers, p INT REFERENCES products(id), s INT REFERENCES shops(id))",
                  f"INSERT INTO sales {numbers(60000)} SELECT i, i * 31 % 30000, i * 97 % 30000, i * 193 % 30000 FROM t",
                  "CREATE TABLE staff (staff_id INTEGER PRIMARY KEY, manager_id INTEGER REFERENCES staff(staff_id))", f"INSERT INTO staff {numbers(20000)} SELECT i + 1, CASE WHEN i > 0 THEN (i + 7) / 8 END FROM t")
    con, v, rows = drawn(db, 1000)
    assert 800 <= rows["sales"] <= 1200 and all(900 <= rows[t] <= 2400 for t in ("customers", "products", "shops")), rows
    assert [found(con, v, "sales", c, t, "id") for c, t in (("c", "customers"), ("p", "products"), ("s", "shops"))] == [1, 1, 1]
    assert 900 <= rows["staff"] <= 3000 and found(con, v, "staff", "manager_id", "staff", "staff_id") == 1


def test_duckdb_reads_declared_keys_types_and_leaves_nothing_beside(tmp_path):
    with duckdb.connect(str(tmp_path / "s.duckdb")) as con:
        con.execute("CREATE TABLE a (k INTEGER PRIMARY KEY, u UUID, h HUGEINT, w INTERVAL, b BIT, j JSON); INSERT INTO a SELECT i, uuid(), i, INTERVAL 3 HOUR, '101'::BIT, '{}' FROM range(9000) t(i)")
        con.execute("CREATE TABLE z (n INTEGER, other INTEGER REFERENCES a(k)); INSERT INTO z SELECT i, i % 9000 FROM range(20000) t(i)")
    con, v, rows = drawn(tmp_path / "s.duckdb", 1000)
    assert found(con, v, "z", "other", "a", "k") == 1 and 700 <= rows["z"] <= 1300
    assert [t for _, t, *_ in con.execute(f"DESCRIBE {v['a']}").fetchall()] == ["INTEGER", "UUID", "HUGEINT", "VARCHAR", "VARCHAR", "JSON"]
    assert [f.name for f in tmp_path.iterdir()] == ["s.duckdb"]


def test_wal_and_full_text(tmp_path):
    db = database(tmp_path / "w.db", "CREATE TABLE a (k INTEGER PRIMARY KEY)", f"INSERT INTO a {numbers(50)} SELECT i FROM t", "CREATE VIRTUAL TABLE search USING fts5(body)", "INSERT INTO search VALUES ('one'), ('two')", wal=True)
    before = sorted(f.name for f in tmp_path.iterdir())
    con = sources.connect()
    v = sources.open_sources(con, [str(db)])
    assert sorted(v) == ["a", "search"] and con.execute(f"SELECT count(*) FROM {v['search']}").fetchone()[0] == 2
    del con
    assert sorted(f.name for f in tmp_path.iterdir()) == before


def test_a_part_proves_nothing_about_an_older_output(tmp_path, capsys):
    """300 real persons in an output, and a check that reads 50 or 200 rows of the source."""
    abc = lambda i: chr(97 + i % 26) + chr(97 + i // 26 % 26) + chr(97 + i // 676)
    con = sqlite3.connect(tmp_path / "p.db")
    con.execute("CREATE TABLE people (person_id INTEGER PRIMARY KEY, full_name TEXT, email TEXT)")
    con.executemany("INSERT INTO people VALUES (?, ?, ?)", [(i, f"Q{abc(i)}orb Z{abc(i)}elm", f"g{i}@post.test") for i in range(8000)])
    con.commit()

    def call(*args):
        code = main([*map(str, args), "--json"])
        return code, json.loads(capsys.readouterr().out)
    source, made = tmp_path / "p.db", tmp_path / "made"
    code, said = call("run", source, "-o", tmp_path / "r", "--anonymize", "--limit", 500)
    assert code == 0 and said["may_be_shared"] and "Only a random part" in said["label"]["text"]
    assert call("make", tmp_path / "r/profile.json", "-o", made, "--source", source, "--limit", 500)[1]["may_be_shared"]          # the sample that the profile was made from
    assert not call("make", tmp_path / "r/profile.json", "-o", tmp_path / "m2", "--source", source, "--limit", 60)[1]["may_be_shared"]
    duckdb.sql("SELECT * FROM (VALUES " + ", ".join(f"({900000 + i}, 'Q{abc(i)}orb Z{abc(i)}elm', 'g{i}@post.test')" for i in range(5000, 5300)) + ") t(person_id, full_name, email)").write_parquet(str(made / "people.parquet"))
    from profiler.label import make_label, write_beside
    write_beside(made, make_label("NOT PROVEN", "made rows"))
    for part in (["--limit", 50], ["--query", "people=SELECT * FROM people WHERE person_id < 200"]):
        code, said = call("check", made, "--source", source, *part)
        assert code == 3 and not said["may_be_shared"] and ("only a part" in said["label"]["text"] or "--limit" in part), said          # by chance a sample holds one of the 300
    assert call("check", made, "--source", source)[1]["label"]["state"].endswith("FOUND SOMETHING")


def test_an_address_with_a_password_is_not_repeated(capsys):
    for address in ("postgresql://shop:hush-77@db.example/shop", "postgres:host=127.0.0.1 password=hush-78", "postgres:u:hush-79@h/x"):
        assert main(["tables", address, "--json"]) == 2
        out = capsys.readouterr()
        assert "hush" not in out.out + out.err


def test_later_parts_with_bigger_numbers(tmp_path):
    import pyarrow as pa
    from profiler.databases import write
    write([pa.table({"n": pa.array([1], pa.int8())}), pa.table({"n": pa.array([1000], pa.int16())})], tmp_path / "a.parquet", None, pa.schema([]))
    assert duckdb.sql(f"SELECT max(n) FROM '{tmp_path}/a.parquet'").fetchall() == [(1000,)]
