"""Against a real Postgres. Its address stands in PROFILE_TEST_POSTGRES; without it these tests are left out:
docker run --rm -d --name profile-test -m 1g -e POSTGRES_HOST_AUTH_METHOD=trust -p 127.0.0.1:55432:5432 postgres:16
PROFILE_TEST_POSTGRES=postgresql://postgres@127.0.0.1:55432/postgres pytest tests/test_postgres.py"""
import json
import os

import pytest

from profiler import databases as d, sources
from profiler.__main__ import main

psycopg = pytest.importorskip("psycopg")
ADDRESS = os.environ.get("PROFILE_TEST_POSTGRES")
pytestmark = pytest.mark.skipif(not ADDRESS, reason="no Postgres")
fixture, parametrize = pytest.fixture, pytest.mark.parametrize


@fixture(scope="module", autouse=True)
def shop():
    with psycopg.connect(ADDRESS, autocommit=True) as con:
        con.execute("""DROP SCHEMA IF EXISTS profile_test CASCADE; CREATE SCHEMA profile_test; SET search_path = profile_test;
        CREATE TABLE customers (customer_id bigint PRIMARY KEY, full_name text, since date, home jsonb, code uuid);
        INSERT INTO customers SELECT 40000000 + i * 7919, (ARRAY['Greta','Paul','Ines','Uwe'])[1 + i % 4] || ' ' || (ARRAY['Vanstadrok','Lindgurster','Zinhoverok'])[1 + i % 3] || chr(97 + i % 26), date '2020-01-01' + i, jsonb_build_object('city', 'x' || i), md5(i::text)::uuid FROM generate_series(1, 2000) i;
        CREATE TABLE orders (order_id int PRIMARY KEY, buyer bigint REFERENCES customers, amount numeric(10,2), free numeric, seen timestamptz, note text, ok boolean, raw bytea, tags text[], took interval, "odd ""name" varchar(9));
        INSERT INTO orders SELECT i, CASE WHEN i % 50 > 0 THEN 40000000 + (1 + i * 31 % 2000) * 7919 END, (i % 997) / 10.0, i / 8.0, timestamptz '2024-03-31 00:30+01' + i * interval '1 hour', CASE i % 3 WHEN 0 THEN NULL WHEN 1 THEN '' ELSE E'a "b", c\\nd' END,
            i % 2 = 0, decode('00ff', 'hex'), ARRAY['p', 'q'], interval '90 minutes', 'x' FROM generate_series(1, 20000) i;
        CREATE VIEW small AS SELECT order_id, amount FROM orders WHERE order_id <= 500;
        CREATE FUNCTION sneaky() RETURNS int LANGUAGE plpgsql AS $$ BEGIN DELETE FROM profile_test.orders; RETURN 1; END $$;
        ANALYZE customers; ANALYZE orders;""")
    os.environ["PROFILE_TEST_ADDRESS"] = ADDRESS
    yield
    with psycopg.connect(ADDRESS, autocommit=True) as con:
        con.execute("DROP SCHEMA profile_test CASCADE")


def run(capsys, *args):
    code = main([str(a) for a in args])
    out = capsys.readouterr()
    return code, out.out, out.err


def count():
    with psycopg.connect(ADDRESS) as con:
        return con.execute("SELECT count(*) FROM profile_test.orders").fetchone()[0]


def test_every_value_comes_over_as_it_is():
    con = sources.connect()
    v = sources.open_sources(con, ["env:PROFILE_TEST_ADDRESS/profile_test"])
    assert sorted(v) == ["customers", "orders", "small"]
    types = {c: t for c, t, *_ in con.execute(f"DESCRIBE {v['orders']}").fetchall()}
    assert types == {"order_id": "INTEGER", "buyer": "BIGINT", "amount": "DECIMAL(10,2)", "free": "DECIMAL(38,16)", "seen": "TIMESTAMP WITH TIME ZONE", "note": "VARCHAR", "ok": "BOOLEAN", "raw": "BLOB", "tags": "VARCHAR", "took": "VARCHAR", 'odd "name': "VARCHAR"} \
        or types["free"].startswith("DECIMAL(38,")
    assert con.execute(f"""SELECT count(*), count(note), sum((note = '')::INT), max(note), sum(amount), sum(free)::DOUBLE, min(seen)::VARCHAR, sum(ok::INT), min(octet_length(raw)) FROM {v['orders']}""").fetchone()[:4] == (20000, 13334, 6667, 'a "b", c\nd')
    with psycopg.connect(ADDRESS) as pg:
        ours = con.execute(f"SELECT sum(amount)::VARCHAR, sum(free)::DOUBLE, epoch(min(seen))::BIGINT, epoch(max(seen))::BIGINT FROM {v['orders']}").fetchone()
        theirs = pg.execute("SELECT sum(amount)::text, sum(free)::float8, extract(epoch FROM min(seen))::bigint, extract(epoch FROM max(seen))::bigint FROM profile_test.orders").fetchone()
    assert ours == theirs
    assert [t for c, t, *_ in con.execute(f"DESCRIBE {v['customers']}").fetchall()] == ["BIGINT", "VARCHAR", "DATE", "JSON", "UUID"]


def test_the_whole_way(tmp_path, capsys):
    code, out, err = run(capsys, "run", "env:PROFILE_TEST_ADDRESS/profile_test", "--tables", "customers,orders", "--limit", "2500", "-o", tmp_path / "r", "--anonymize", "--json")
    said, p = json.loads(out), json.loads((tmp_path / "r/profile.json").read_text())
    assert code == 0 and said["may_be_shared"] and "Vanstadrok" not in out + err, err
    assert [(b["from"], b["to"]) for b in p["between"]] == [(["orders", "buyer"], ["customers", "customer_id"]), ] or p["between"][0]["from"] == ["orders", "buyer"]
    (orders,) = [x for x in p["reading"] if x["table"] == "orders"]
    assert orders["sample"] and 2100 <= orders["read"] <= 2900 and p["between"][0]["found"] > .95


@parametrize("sql", ["SELECT profile_test.sneaky() AS x", "SELECT 1) TO STDOUT; DELETE FROM profile_test.orders; --", "SELECT set_config('transaction_read_only', 'off', false) AS a, profile_test.sneaky() AS b", "SELECT 1 AS a) q; DELETE FROM profile_test.orders", "SELECT pg_sleep(30) AS s"])
def test_no_query_writes(tmp_path, capsys, sql):
    code, out, err = run(capsys, "profile", "env:PROFILE_TEST_ADDRESS", "--query", f"q={sql}", "--timeout", "2", "-o", tmp_path / "p.json", "--anonymize")
    assert code in (1, 2) and err.splitlines()[-1].startswith("Error") and "sneaky" not in err and not (tmp_path / "p.json").exists() and count() == 20000


def test_a_query_and_errors_without_values(tmp_path, capsys):
    assert run(capsys, "profile", "env:PROFILE_TEST_ADDRESS", "--query", "q=SELECT order_id % 7 AS g, sum(amount) AS s FROM profile_test.orders GROUP BY 1", "-o", tmp_path / "p.json", "--anonymize")[0] == 0
    code, _, err = run(capsys, "profile", "env:PROFILE_TEST_ADDRESS", "--query", "q=SELECT note::int AS n FROM profile_test.orders WHERE note LIKE 'a%'", "-o", tmp_path / "x.json", "--anonymize")
    assert code == 1 and "does not fit its type" in err and '"b"' not in err
    assert run(capsys, "tables", "env:PROFILE_TEST_ADDRESS/nothing_there")[0] == 2
    assert run(capsys, "connections", "--test", "env:PROFILE_TEST_ADDRESS")[0] == 0
