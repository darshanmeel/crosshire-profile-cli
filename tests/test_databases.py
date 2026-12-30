"""Databases: SQLite and DuckDB for real, Snowflake and Databricks with drivers that only play them. Postgres: test_postgres.py."""
import gc
import json
import os
import re
import sqlite3
import stat
import types

import duckdb
import pytest

from profiler import databases as d, sources
from profiler.__main__ import main
from profiler.label import CHECKED

fixture, parametrize = pytest.fixture, pytest.mark.parametrize


def run(capsys, *args):
    code = main([str(a) for a in args])
    out = capsys.readouterr()
    return code, out.out, out.err


@fixture
def shop(tmp_path, monkeypatch):
    """600 customers, 6,000 orders; every 50th has no customer, every 40th one that does not exist."""
    (tmp_path / "tmp").mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path / "tmp"))
    con = sqlite3.connect(tmp_path / "shop.db")
    con.execute("CREATE TABLE customers (customer_id INTEGER PRIMARY KEY, full_name TEXT, since TEXT)")
    con.execute("CREATE TABLE orders (order_id INTEGER PRIMARY KEY, customer_id INTEGER REFERENCES customers (customer_id), amount REAL, note TEXT, any_thing)")
    first, last = ["Greta", "Paul", "Ines", "Uwe"], ["Vanstadrok", "Lindgurster", "Zinhoverok"]
    con.executemany("INSERT INTO customers VALUES (?, ?, ?)", [(i, f"{first[i % 4]} {last[i % 3]}{chr(97 + i % 26)}", f"2023-{1 + i % 12:02}-{1 + i % 28:02}") for i in range(1, 601)])
    con.executemany("INSERT INTO orders VALUES (?, ?, ?, ?, ?)", [(i, None if i % 50 == 0 else 9000 + i if i % 40 == 0 else 1 + i * 7919 % 600, round(5 + i * 31 % 997 / 10, 2), "" if i % 3 else None, 5 if i % 2 else "five") for i in range(1, 6001)])
    con.execute("CREATE VIEW big_orders AS SELECT * FROM orders WHERE amount > 50")
    con.commit()
    con.close()
    return tmp_path


def rows(path, sql):
    con = sources.connect()
    views = sources.open_sources(con, [path])
    return con.execute(sql.format(**views)).fetchall()


@parametrize("form", ["{}/shop.db", "sqlite:{}/shop.db"])
def test_sqlite_is_read_as_it_is(shop, form):
    path = form.format(shop)
    assert rows(path, "SELECT count(*), count(customer_id), sum((note = '')::INT), count(note), max(customer_id) FROM {orders}") == [(6000, 5880, 4000, 4000, 14960)]
    assert {c: t for c, t, *_ in rows(path, "DESCRIBE {orders}")} == {"order_id": "BIGINT", "customer_id": "BIGINT", "amount": "DOUBLE", "note": "VARCHAR", "any_thing": "VARCHAR"}
    assert rows(path + ":customers", "SELECT count(*) FROM {customers}") == [(600,)] and rows(path, "SELECT count(*) > 0 FROM {big_orders}") == [(True,)]


def test_a_part_keeps_what_belongs_together(shop, capsys):
    con = sources.connect()
    v = sources.open_sources(con, [f"{shop}/shop.db"], read={"limit": 1000, "tables": ["customers", "orders"]})
    one = lambda sql: con.execute(sql.format(**v)).fetchone()
    n, matched, null, lost = one("SELECT count(*), count(c.customer_id), count(*) FILTER (o.customer_id IS NULL), count(*) FILTER (o.customer_id IS NOT NULL AND c.customer_id IS NULL) FROM {orders} o LEFT JOIN {customers} c USING (customer_id)")
    assert one("SELECT count(*) FROM {customers}") == (600,) and 800 < n < 1200 and .9 < matched / n < .98 and 0 < null < 50 and 0 < lost < 60
    v = sources.open_sources(con, [f"{shop}/shop.db"], read={"limit": 100, "tables": ["customers", "orders"]}, schema="less")
    n, matched = one("SELECT count(*), count(c.customer_id) FROM {orders} o LEFT JOIN {customers} c USING (customer_id)")
    assert 60 < one("SELECT count(*) FROM {customers}")[0] < 140 and 50 < n < 170 and matched / n > .85          # orders of the drawn customers
    code, out, _ = run(capsys, "profile", f"{shop}/shop.db", "-o", shop / "p.json", "--anonymize", "--limit", "1000", "--tables", "customers,orders", "--json")
    said, p = json.loads(out), json.loads((shop / "p.json").read_text())
    assert code == 0 and "Only a random part was read" in said["label"]["text"] and [(x["table"], x["there"], x["sample"]) for x in p["reading"]] == [("customers", 600, False), ("orders", 6000, True)]


def test_the_whole_way_and_nothing_stays_behind(shop, capsys):
    before = (shop / "shop.db").read_bytes()
    code, out, err = run(capsys, "run", f"sqlite:{shop}/shop.db", "-o", shop / "r", "--anonymize", "--tables", "customers,orders", "--json", "--temp", shop / "tmp")
    said = json.loads(out)
    assert code == 0 and said["label"]["state"] == CHECKED and "deleted at the end" in err and str(shop / "tmp") in err, err
    assert not [w for w in ("Vanstadrok", "Lindgurster", "Zinhoverok") if w in out + err]
    gc.collect()
    assert (shop / "shop.db").read_bytes() == before and not list((shop / "tmp").glob("profiler_*"))
    assert run(capsys, "check", shop / "r/made", "--source", f"{shop}/shop.db", "--tables", "customers,orders")[0] == 0
    assert run(capsys, "profile", f"sqlite:{shop}/shop.db", "-o", shop / "shop.db", "--anonymize")[0] == 2 and (shop / "shop.db").read_bytes() == before


@parametrize("sql, word", [("DELETE FROM orders", "only SELECT"), ("SELECT 1; SELECT 2", "one statement"), ("WITH x AS (DELETE FROM orders RETURNING *) SELECT * FROM x", "DELETE"), ("PRAGMA writable_schema=1", "only SELECT"),
                                       ("SELECT load_extension('x')", "cannot be read"), ("SELECT * FROM nothing_here", "cannot be read"), ("SELECT 1 AS a INTO x", "INTO")])
def test_a_query_only_reads(shop, capsys, sql, word):
    code, out, err = run(capsys, "profile", f"{shop}/shop.db", "--query", f"q={sql}", "-o", shop / "q.json", "--anonymize")
    assert code in (1, 2) and word in err and not (shop / "q.json").exists() and "nothing_here" not in err


def test_queries_and_words_in_quotes(shop, capsys):
    assert d.check_read_only("SELECT 'drop; it' AS \"update\" -- ; delete\n FROM x;") == "SELECT 'drop; it' AS \"update\"  \n FROM x"
    code, out, err = run(capsys, "profile", f"{shop}/shop.db", "--query", "q=SELECT customer_id, count(*) AS orders, 'delete' AS w FROM orders GROUP BY 1 -- all", "-o", shop / "q.json", "--anonymize")
    assert code == 0 and list(json.loads((shop / "q.json").read_text())["tables"]) == ["q"], err


def test_duckdb_with_a_query_reads_no_other_file(shop, capsys):
    con = duckdb.connect(f"{shop}/w.duckdb")
    con.execute("CREATE TABLE t AS SELECT i AS id, i % 7 AS g FROM range(5000) t(i)")
    con.close()
    assert run(capsys, "profile", f"{shop}/w.duckdb", "--query", "q=SELECT g, count(*) AS n, sum(id) AS s FROM t GROUP BY 1", "-o", shop / "a.json", "--anonymize")[0] == 0
    assert run(capsys, "profile", f"{shop}/w.duckdb", "--limit", "1000", "-o", shop / "b.json", "--anonymize")[0] == 0
    assert 800 < json.loads((shop / "b.json").read_text())["reading"][0]["read"] < 1200
    (shop / "secret.csv").write_text("name\nGreta Vanstadrok\n")
    code, _, err = run(capsys, "profile", f"{shop}/w.duckdb", "--query", f"q=SELECT * FROM read_csv('{shop}/secret.csv')", "-o", shop / "c.json", "--anonymize")
    assert code == 1 and "secret" not in err and not (shop / "c.json").exists()


def test_too_much_stops_before_the_first_row(shop, capsys, monkeypatch):
    monkeypatch.setattr(d, "MOST", 1000)
    code, _, err = run(capsys, "profile", f"{shop}/shop.db", "--tables", "orders", "-o", shop / "p.json", "--anonymize")
    assert code == 2 and "--limit" in err and "reading" not in err
    code, _, err = run(capsys, "profile", f"{shop}/shop.db", "--query", "q=SELECT * FROM orders", "-o", shop / "p.json", "--anonymize")
    gc.collect()
    assert code == 2 and "--yes" in err and not list((shop / "tmp").glob("profiler_*"))
    assert run(capsys, "profile", f"{shop}/shop.db", "--tables", "orders", "-o", shop / "p.json", "--anonymize", "--yes")[0] == 0
    monkeypatch.setattr("shutil.disk_usage", lambda p: types.SimpleNamespace(free=10))
    code, _, err = run(capsys, "profile", f"{shop}/shop.db", "-o", shop / "p2.json", "--anonymize", "--yes")
    assert code == 2 and "--temp" in err


def test_tables_and_a_dry_run(shop, capsys):
    code, out, _ = run(capsys, "tables", f"{shop}/shop.db", "--json")
    assert code == 0 and {x["table"]: x["rows"] for x in json.loads(out)["tables"]}.items() >= {"customers": 600, "orders": 6000}.items()
    code, out, _ = run(capsys, "profile", f"{shop}/shop.db", "--tables", "orders", "-o", shop / "p.json", "--anonymize", "--dry-run", "--json")
    assert code == 0 and json.loads(out)["would_read"][0]["sql"].startswith("SELECT") and not (shop / "p.json").exists()
    code, _, err = run(capsys, "profile", f"{shop}/shop.db", "--tables", "nobody", "-o", shop / "p.json", "--anonymize")
    assert code == 2 and "there is no nobody" in err


def test_names_of_connections_and_never_a_secret(tmp_path, capsys, monkeypatch):
    for v in ("PGSERVICEFILE", "PGSYSCONFDIR", "SNOWFLAKE_HOME", "XDG_CONFIG_HOME", "DATABRICKS_CONFIG_FILE", "DBT_PROFILES_DIR", "DBT_ENGINE_PROFILES_DIR"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".snowflake").mkdir()
    (tmp_path / ".dbt").mkdir()
    (tmp_path / ".pg_service.conf").write_text("[shop]\nhost=db.example\npassword=hush-1\n")
    (tmp_path / ".snowflake/connections.toml").write_text('[corn]\naccount = "a"\npassword = "hush-2"\n["two words"]\nuser = "[no]"\n')
    (tmp_path / ".databrickscfg").write_text("[DEFAULT]\nhost = https://x.example\ntoken = hush-3\n")
    (tmp_path / ".dbt/profiles.yml").write_text("corn:\n  target: dev\n  outputs:\n    dev: {type: postgres, host: 127.0.0.1, port: 1, user: u, password: hush-4, dbname: x, schema: s}\n    lake: {type: spark}\n")
    code, out, err = run(capsys, "connections", "--json")
    assert code == 0 and json.loads(out)["connections"] == ["postgres:shop", "snowflake:corn", "snowflake:two words", "databricks:DEFAULT", "dbt:corn.dev", "dbt:corn.lake"]
    for args in (["connections", "--test", "dbt:corn.dev"], ["tables", "dbt:corn.lake"], ["connections", "--test", "postgres:nobody"], ["tables", "env:NOT_THERE/public"], ["tables", "postgres:/x"]):
        code, more, wrong = run(capsys, *args)
        assert code in (1, 2) and wrong.startswith("Error"), args
        out, err = out + more, err + wrong
    assert "hush" not in out + err


# --- drivers that only play Snowflake and Databricks: they show that our side calls them as their pages say, no more ---

class Played:
    """Answers from DuckDB what the driver would answer."""

    def __init__(self, log, kind):
        self.log, self.kind, self.con = log, kind, duckdb.connect()
        self.con.execute("ATTACH ':memory:' AS \"CORN\"; CREATE SCHEMA CORN.SALES; USE CORN.SALES")
        self.con.execute("CREATE TABLE ITEMS AS SELECT i AS ITEM_ID, (i % 90 + .5)::DECIMAL(9,2) AS PRICE, CASE WHEN i % 5 > 0 THEN 'kind ' || i % 4 END AS SORT, TIMESTAMP '2024-01-01' + INTERVAL (i) HOUR AS SEEN FROM range(3000) t(i)")

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def close(self):
        self.log.append("closed")

    def execute(self, sql):
        self.log.append(sql)
        if re.match(r"SET ", sql):
            return self
        if "nobody" in sql:
            raise RuntimeError("login token hush-9 for corn.example refused")
        if sql.startswith("SHOW PRIMARY KEYS"):
            self.rows = [(None, "CORN", "SALES", "ITEMS", "ITEM_ID", 1, None, "pk")]
            return self
        if "CURRENT_DATABASE()" in sql:
            self.rows = [("CORN", "SALES")]
            return self
        if ".INFORMATION_SCHEMA.TABLES" in sql.upper():
            self.rows = [("SALES", "ITEMS", False, 3000, 90000)][:1] if self.kind == "snowflake" else [("SALES", "ITEMS", False)]
            return self
        if ".INFORMATION_SCHEMA.COLUMNS" in sql.upper():
            self.rows = [("SALES", "ITEMS", c, t) for c, t in (("ITEM_ID", "NUMBER"), ("PRICE", "NUMBER"), ("SORT", "TEXT"), ("SEEN", "TIMESTAMP_NTZ"))]
            return self
        sql = re.sub(r"BITAND\(HASH\((.*?)\), (\d+)\)", r"(hash(\1) % \2)", sql).replace("xxhash64(", "hash(").replace("`", '"').replace("AS STRING", "AS VARCHAR")
        self.result = self.con.sql(sql)
        self.description = [(c,) for c in self.result.columns]
        self.table = self.result.to_arrow_table()
        self.rows = None
        return self

    def fetchall(self):
        return self.rows if self.rows is not None else [tuple(r.values()) for r in self.table.to_pylist()]

    def fetch_arrow_batches(self):
        return iter([self.table.slice(0, 1000), self.table.slice(1000)])

    def fetchmany_arrow(self, n):
        out, self.table = self.table.slice(0, n), self.table.slice(n)
        return out


@fixture
def played(monkeypatch):
    log, asked = [], []

    def connector(kind):
        def connect(**kw):
            asked.append(kw)
            return Played(log, kind)
        return types.SimpleNamespace(connect=connect)
    config = types.SimpleNamespace(Config=lambda profile: types.SimpleNamespace(host="https://x.example/", warehouse_id="w1", authenticate=lambda: {}))
    real = d.importlib.import_module
    monkeypatch.setattr(d.importlib, "import_module", lambda m: {"snowflake.connector": connector("snowflake"), "databricks.sql": connector("databricks"), "databricks.sdk.core": config}.get(m) or real(m))
    return log, asked


@parametrize("source", ["snowflake:shop/corn.sales", "snowflake:shop/CORN.SALES.ITEMS", "snowflake:shop", "databricks:shop/CORN.SALES"])
def test_snowflake_and_databricks_as_played(tmp_path, capsys, played, source):
    log, asked = played
    code, out, err = run(capsys, "profile", source, "-o", tmp_path / "p.json", "--anonymize", "--limit", "1000")
    assert code == 0, err
    p = json.loads((tmp_path / "p.json").read_text())
    x = p["tables"]["ITEMS"]
    assert 800 < p["reading"][0]["read"] < 1200 and x["columns"]["PRICE"]["type"] == "DECIMAL(9,2)" and x["columns"]["SEEN"]["type"].startswith("TIMESTAMP") and x["columns"]["SORT"]["nulls"] > .1
    assert log[-1] == "closed" and all(re.match(r"(SELECT|SHOW|SET|closed)", s) for s in log)
    if source.startswith("snow"):
        assert asked[0]["connection_name"] == "shop" and asked[0]["arrow_number_to_decimal"] is True and asked[0]["session_parameters"]["STATEMENT_TIMEOUT_IN_SECONDS"] == 600
    else:
        assert asked[0]["server_hostname"] == "x.example" and asked[0]["http_path"].endswith("/w1") and "SET STATEMENT_TIMEOUT = 600" in log


def test_the_text_of_a_driver_is_never_shown(tmp_path, capsys, played):
    code, _, err = run(capsys, "profile", "snowflake:shop", "--query", "q=SELECT * FROM nobody", "-o", tmp_path / "p.json", "--anonymize")
    assert code == 1 and "RuntimeError" in err and "hush" not in err and "corn.example" not in err


def test_left_over_folders_go_and_ours_is_private(tmp_path, monkeypatch):
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    old, reused = tmp_path / "profiler_999999999_x", tmp_path / f"profiler_{os.getpid()}_y"
    old.mkdir()
    reused.mkdir()
    monkeypatch.setattr(sources, "_started", lambda pid: os.stat(reused).st_ctime + 100)          # the number went to a later program
    con = sources.connect()
    assert not old.exists() and not reused.exists()
    (own,) = tmp_path.glob("profiler_*")
    assert stat.S_IMODE(own.stat().st_mode) == 0o700
    con.close()


def test_a_table_without_rowid_and_a_slow_query(tmp_path):
    import sqlite3
    import time
    with sqlite3.connect(tmp_path / "s.db") as con:
        con.execute("CREATE TABLE norow (k TEXT PRIMARY KEY, v INTEGER) WITHOUT ROWID")
        con.executemany("INSERT INTO norow VALUES (?, ?)", [(f"k{i}", i) for i in range(6000)])
    drawn = []
    for _ in range(2):
        con = sources.connect()
        v = sources.open_sources(con, [f"sqlite:{tmp_path}/s.db"], read={"limit": 500})
        drawn.append(con.execute(f"SELECT list(k ORDER BY k) FROM {v['norow']}").fetchone()[0])
    assert 380 <= len(drawn[0]) <= 620 and drawn[0] == drawn[1]
    duckdb.connect(str(tmp_path / "big.duckdb")).close()
    began = time.monotonic()
    with pytest.raises(sources.SourceError, match="longer than --timeout"):
        sources.open_sources(sources.connect(), [f"duckdb:{tmp_path}/big.duckdb"], read={"queries": {"x": "SELECT count(*) AS n FROM range(60000000000) a(i) WHERE hash(i) = 5"}, "timeout": 2})
    assert time.monotonic() - began < 20
