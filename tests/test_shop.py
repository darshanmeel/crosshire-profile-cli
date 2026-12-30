"""The example shop holds every fact that examples/truth.json promises."""
import json
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import duckdb
import pytest

EXAMPLES = Path(__file__).parent.parent / "examples"
TRUTH = json.loads((EXAMPLES / "truth.json").read_text())
TABLES = ["customers", "products", "orders", "order_lines", "payments", "shipments", "support_tickets", "newsletter"]


def shop(folder, *options):
    """Makes a shop with the command and opens its tables as views."""
    subprocess.run([sys.executable, EXAMPLES / "make_shop.py", "-o", folder, *options], check=True, capture_output=True)
    form = "csv" if "csv" in options else "parquet"
    assert sorted(p.name for p in folder.iterdir()) == sorted(f"{t}.{form}" for t in TABLES)
    con = duckdb.connect()
    for table in TABLES:
        con.execute(f"CREATE VIEW {table} AS FROM '{folder}/{table}.{form}'")
    return con


def figure(con, fact):
    value = con.execute(fact["sql"]).fetchone()[0]
    return float(value) if isinstance(value, Decimal) else value


def near_plan(fact, value):
    return value == fact["planted"] if isinstance(value, str) else abs(value - fact["planted"]) <= fact["tolerance"]


@pytest.fixture(scope="module")
def con(tmp_path_factory):
    return shop(tmp_path_factory.mktemp("shop"))


@pytest.mark.parametrize("fact", TRUTH["facts"], ids=lambda f: f["id"])
def test_fact(con, fact):
    value = figure(con, fact)
    assert value == (fact["expected"] if isinstance(value, str) else pytest.approx(fact["expected"], abs=1e-9))
    assert near_plan(fact, value)


@pytest.mark.parametrize("secret", TRUTH["secrets"], ids=lambda s: s["id"])
def test_secret_is_there(con, secret):
    assert len(con.execute(secret["sql"]).fetchall()) == secret["values"] > 0


def test_truth_names_real_columns(con):
    real = {f"{t}.{c}" for t, c in con.execute("SELECT table_name, column_name FROM information_schema.columns").fetchall()}
    assert {c for fact in TRUTH["facts"] for c in fact["columns"]} <= real
    assert {f"{s['table']}.{s['column']}" for s in TRUTH["secrets"]} <= real
    ids = [x["id"] for x in TRUTH["facts"] + TRUTH["secrets"]]
    assert len(ids) == len(set(ids)) and len(TRUTH["facts"]) >= 45


def test_same_seed_same_rows(con, tmp_path):
    again = tmp_path / "again"
    shop(again)
    for table in TABLES:
        assert con.execute(f"FROM {table}").fetchall() == con.execute(f"FROM '{again}/{table}.parquet'").fetchall(), table


def test_other_seed_and_size_keep_the_facts(con, tmp_path):
    other = shop(tmp_path / "other", "--seed", "2", "--times", "2")
    assert other.execute("SELECT count(*) FROM orders").fetchone()[0] == 120_000
    assert other.execute("SELECT total FROM orders LIMIT 100").fetchall() != con.execute("SELECT total FROM orders LIMIT 100").fetchall()
    assert [f["id"] for f in TRUTH["facts"] if not near_plan(f, figure(other, f))] == []


def test_csv_holds_the_same_figures(con, tmp_path):
    csv = shop(tmp_path / "csv", "--format", "csv")
    sql = "SELECT count(*), round(sum(total)::DOUBLE, 2), max(ordered_at), count(shipped_at) FROM orders"
    assert csv.execute(sql).fetchone() == con.execute(sql).fetchone()
