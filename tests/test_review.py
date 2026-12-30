"""Faults that must not come back: each of these went wrong without a word, or under a clean label."""
import contextlib
import hashlib
import io
import json
import shutil

import duckdb
import numpy as np
import pytest

from profiler import fakes, kinds, sources
from profiler.__main__ import main
from profiler.label import CHECKED, FOUND, OPEN, UNPROVEN

fixture, parametrize = pytest.fixture, pytest.mark.parametrize
SHOP = {"customers": """SELECT i AS customer_id, ['Kelm', 'Odrin', 'Vasta', 'Pirlo', 'Zemke'][1 + (hash(i, 1) % 5)::INT] || (i % 90) AS login, 'w' || i || '@post.test' AS email,
                          ['north', 'south', 'west'][1 + (hash(i) % 3)::INT] AS area FROM range(400) t(i)""",
        "orders": """SELECT j AS order_id, (hash(j) % 400)::BIGINT AS customer_id, round(5 + (hash(j, 2) % 9000) / 100, 2)::DECIMAL(9, 2) AS amount,
                       DATE '2025-01-01' + (hash(j, 3) % 300)::INT AS ordered_on FROM range(1500) t(j)"""}


def tables(folder, sqls, form="parquet"):
    folder.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect()
    for t, sql in sqls.items():
        con.execute(f"COPY ({sql}) TO '{folder}/{t}.{form}'")
    return folder


def run(*args):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = main([str(a) for a in args])
    return code, out.getvalue(), err.getvalue()


def sums(folder):
    return {f.name: hashlib.md5(f.read_bytes()).hexdigest() for f in sorted(folder.iterdir()) if f.is_file()}


def label(folder):
    return (folder / "LABEL.txt").read_text().split(":")[0]


@fixture(scope="module")
def shop(tmp_path_factory):
    folder = tmp_path_factory.mktemp("review")
    tables(folder / "src", SHOP)
    assert run("profile", folder / "src", "-o", folder / "open.json")[0] == 0
    code, out, err = run("run", folder / "src", "-o", folder / "r", "--anonymize")
    assert code == 0 and out.count(CHECKED + ":") == 2 and "measuring orders (2 of 2)" in err
    assert run("copy", folder / "src", "-o", folder / "copy", "--profile", folder / "open.json")[0] == 0
    return folder


def test_nothing_is_written_over_a_source_or_a_foreign_file(shop, tmp_path):
    own = tmp_path / "own"
    shutil.copytree(shop / "src", own)
    con = duckdb.connect(str(tmp_path / "base.duckdb"))
    con.execute("CREATE TABLE customers AS SELECT 1 AS a")
    con.close()
    (tmp_path / "notes.html").write_text("<!doctype html><p>mine")
    (tmp_path / "readme").mkdir()
    (tmp_path / "readme/README.md").write_text("mine")
    before, base = sums(own), sums(tmp_path)
    for args in (["copy", own, "-o", own], ["copy", own / "orders.parquet", "-o", own], ["make", shop / "r/profile.json", "-o", own], ["profile", own, "-o", own / "customers.parquet"],
                 ["profile", own / "orders.parquet", "-o", own / "orders.parquet"], ["show", shop / "r/profile.json", "-o", own / "orders.parquet"], ["show", shop / "r/profile.json", "-o", tmp_path / "notes.html"],
                 ["check", own, "--made", shop / "r/made", "-o", own / "orders.parquet"], ["agent", shop / "r/profile.json", "-o", own], ["agent", shop / "r/profile.json", "-o", tmp_path / "readme"],
                 ["run", own, "-o", own], ["copy", f"{tmp_path}/base.duckdb", "-o", tmp_path / "base.duckdb"], ["copy", own, "-o", tmp_path / "base.duckdb"], ["make", shop / "r/profile.json", "-o", tmp_path / "base.duckdb", "--format", "duckdb"]):
        code, out, err = run(*args)
        assert code == 2 and err.startswith("Error:") and "Nothing was written" in err + "Nothing was written" * ("is not empty" in err), args
    assert sums(own) == before and sums(tmp_path) == base and (tmp_path / "readme/README.md").read_text() == "mine"
    assert run("show", shop / "r/profile.json", "-o", tmp_path / "p.html")[0] == run("show", shop / "r/profile.json", "-o", tmp_path / "p.html")[0] == 0          # its own page may be written again


@parametrize("form", ["csv", "json"])
def test_text_files_on_both_sides(tmp_path, form):
    src = tables(tmp_path / "src", SHOP, form)
    code, out, _ = run("run", src, "-o", tmp_path / "r", "--anonymize", "--format", form)
    assert code == 0 and out.count(CHECKED + ":") == 2
    con = sources.connect()
    real = sources.open_sources(con, [src])
    before = con.execute(f"SELECT count(*), min(login) FROM {real['customers']}").fetchone()
    made = sources.open_sources(con, [tmp_path / "r/made"], schema="made")
    assert con.execute(f"SELECT count(*), min(login) FROM {real['customers']}").fetchone() == before
    assert con.execute(f"SELECT count(*) FROM {real['customers']} SEMI JOIN {made['customers']} USING (email)").fetchone() == (0,)


def test_a_table_may_be_called_like_a_table_of_this_program(tmp_path):
    names = ["days", "counted", "sizes", "fine", "a_part", "wanted", "made_", "copy_", "rows", "check_words"]
    src = tables(tmp_path / "src", {"customers": SHOP["customers"], "orders": SHOP["orders"]} | {
        t: f"SELECT i AS {t}_no, DATE '2020-01-01' + (hash(i, 7) % 1500)::INT AS day, i % 7 = 0 AS is_holiday, 'week ' || (i // 7 % 4) AS week_label FROM range({400 + 10 * n}) t(i)" for n, t in enumerate(names)})
    code, out, err = run("run", src, "-o", tmp_path / "r", "--anonymize", "--format", "duckdb")
    assert code == 0 and out.count(CHECKED + ":") == 2, err
    profile = json.loads((tmp_path / "r/profile.json").read_text())
    assert all(list(profile["tables"][t]["columns"]) == [f"{t}_no", "day", "is_holiday", "week_label"] for t in names)
    code, out, err = run("copy", src, "-o", tmp_path / "copy")
    assert code == 0 and CHECKED + ":" in out, err
    assert duckdb.sql(f"SELECT count(*) FROM '{tmp_path}/copy/counted.parquet'").fetchall()[0] == (410,)


def test_other_tables_beside_a_database(shop, tmp_path):
    made = tmp_path / "made"
    assert run("make", shop / "r/profile.json", "-o", made, "--format", "duckdb", "--source", shop / "src")[0] == 0
    shutil.copy(shop / "src/orders.parquet", made)
    code, _, err = run("check", made, "--source", shop / "src")
    assert code == 2 and "Only one of them would be checked" in err


def test_a_column_of_one_side_only_fails(shop, tmp_path):
    made = tmp_path / "made"
    shutil.copytree(shop / "r/made", made)
    duckdb.sql(f"COPY (SELECT *, customer_id * 7 AS k2 FROM '{shop}/r/made/customers.parquet') TO '{made}/customers.parquet'")
    code, out, _ = run("check", made, "--source", shop / "src", "--profile", shop / "open.json")
    assert code == 3 and FOUND + ":" in out and "customers.k2: 400 found again (column)" in out
    less = tmp_path / "copy"
    shutil.copytree(shop / "copy", less)
    assert run("check", less, "--source", shop / "src", "--profile", shop / "open.json")[0] == 0
    duckdb.sql(f"COPY (SELECT * EXCLUDE (area) FROM '{shop}/copy/customers.parquet') TO '{less}/customers.parquet'")
    code, out, _ = run("check", less, "--source", shop / "src", "--profile", shop / "open.json")
    assert code == 3 and "customers.area: 400 found again (column)" in out


def test_coined_names_are_no_usual_ones():
    first, last = (x.to_pylist() for x in fakes.names(np.arange(400_000) * 7919))
    assert len(fakes.usual()) and not {x.lower() for x in {*first, *last}} & kinds.FIRST
    size = fakes.COINED - len(fakes.usual())
    step = lambda s: len(set((np.arange(size) * s % size).tolist()))
    assert step(8641) == step(100_003) == size                                    # all different


def test_check_of_one_file_and_of_proven_outputs(shop, tmp_path):
    one = tmp_path / "one"
    one.mkdir()
    shutil.copy(shop / "r/made/orders.parquet", one)
    assert run("check", one / "orders.parquet", "--source", shop / "src/orders.parquet")[0] == 3          # nothing says how these rows were made
    (one / "orders.parquet.LABEL.txt").unlink()
    shutil.copy(shop / "r/made/LABEL.txt", one)
    code, out, err = run("check", one / "orders.parquet", "--source", shop / "src/orders.parquet")
    assert code == 0 and CHECKED + ":" in out and (one / "orders.parquet.LABEL.txt").is_file(), err
    assert run("make", shop / "open.json", "-o", tmp_path / "open")[0] == 0
    code, out, _ = run("check", tmp_path / "open/orders.parquet", "--source", shop / "src/orders.parquet")          # one file out of an open folder
    assert code == 3 and OPEN + ":" in out
    proven = tmp_path / "r"
    shutil.copytree(shop / "r", proven)
    assert run("check", proven / "profile.json")[0] == 0 and run("check", proven / "made")[0] == 3
    assert label(proven / "made") == CHECKED and run("agent", proven / "profile.json", "-o", tmp_path / "ag", "--rows", "200")[0] == 0
    assert label(tmp_path / "ag/rows") == UNPROVEN and "were not compared with the real tables" in (tmp_path / "ag/README.md").read_text()
    assert run("agent", proven / "profile.json", "-o", tmp_path / "ag")[0] == 0              # its own folder may be written again
    assert "with: customers about 400 rows, orders about 1,500 rows" in (proven / "made/LABEL.txt").read_text()


def test_names_of_files_are_no_patterns(tmp_path):
    for form in ("csv", "parquet", "json"):
        folder = tmp_path / form
        tables(folder, {"orders1": "SELECT i AS a, i + 1 AS b FROM range(50) t(i)", "plain": "SELECT i AS a, i + 1 AS b FROM range(7) t(i)"}, form)
        (folder / f"plain.{form}").rename(folder / f"orders[1].{form}")
        con = sources.connect()
        assert {t: con.execute(f"SELECT count(*) FROM {v}").fetchone()[0] for t, v in sources.open_sources(con, [folder]).items()} == {"orders1": 50, "orders[1]": 7}


def test_phones_and_accounts_as_numbers(tmp_path):
    """Neutral names, different lengths, few values, and a text column of numbers with some phones in it."""
    src = tables(tmp_path / "src", {"desk": """SELECT i AS desk_no, (CASE WHEN i % 3 = 0 THEN 15100000000 ELSE 1720000000 END + hash(i, 1) % 9999999)::BIGINT AS reach,
        (4000000000 + hash(i % 120, 2) % 999999999)::DECIMAL(38, 0) AS slot, (1600000000 + hash(i, 5) % 99999999)::DOUBLE AS other,
        CASE WHEN i % 50 = 0 THEN '0171' || (1000000 + hash(i, 3) % 8999999) WHEN i % 50 = 1 THEN '+49 160 ' || (1000000 + hash(i, 3) % 8999999) ELSE ((hash(i, 4) % 900) / 10)::VARCHAR END AS level,
        (1000000 + hash(i, 6) % 90000000)::BIGINT AS budget_amount FROM range(1500) t(i)"""})
    code, out, err = run("copy", src, "-o", tmp_path / "copy")
    assert code == 4 and "desk.budget_amount: " in out and "desk.reach: " not in out and "not of their name: desk.reach, desk.slot, desk.other." in out, err          # named as an amount, but whole and long: somebody decides
    a, b = f"'{tmp_path}/src/desk.parquet'", f"'{tmp_path}/copy/desk.parquet'"
    for c in ("reach", "slot", "other"):
        assert duckdb.sql(f"SELECT count(*) FROM (SELECT DISTINCT {c} FROM {a}) SEMI JOIN {b} USING ({c})").fetchall()[0][0] <= 1, c
    assert duckdb.sql(f"SELECT count(*) FROM (FROM {a} WHERE level LIKE '0171%' OR level LIKE '+49%') SEMI JOIN {b} USING (level)").fetchall()[0] == (0,)
    assert "Real numbers stay in: " in (said := (tmp_path / "copy/LABEL.txt").read_text()) and "Real numbers stay in: desk.budget_amount" in said.replace("desk.level, ", "")


def test_marks_of_a_name_do_not_stay(tmp_path):
    """Hindi vowel signs and accents that are characters of their own, in two columns of persons."""
    import unicodedata
    first = "राकेश सुनीता मोहिनी दीपिका अर्जुन कीर्ति विष्णु गौरी".split()
    last = [unicodedata.normalize("NFD", x) for x in "Žigová Krüßel Çelikö Ångrén Ñandú Lěvý".split()]
    con = duckdb.connect()
    con.execute("CREATE TABLE people (person_id BIGINT, full_name VARCHAR, last_name VARCHAR, email VARCHAR)")
    con.executemany("INSERT INTO people VALUES (?, ?, ?, ?)", [(i, f"{first[i % 8]} {first[i // 8 % 8]}", last[i % 6], f"{first[i % 8]}{i}@post.test") for i in range(600)])
    (tmp_path / "src").mkdir()
    con.execute(f"COPY people TO '{tmp_path}/src/people.parquet'")
    code, out, err = run("copy", tmp_path / "src", "-o", tmp_path / "copy")
    assert code == 0, err
    rows = duckdb.sql(f"SELECT full_name, last_name, email FROM '{tmp_path}/copy/people.parquet'").fetchall()
    assert len(rows) == 600 and not [v for row in rows for v in row if any(unicodedata.category(ch)[0] == "M" for ch in v)]
    assert len({r[0] for r in rows}) == 64 and all(len(r[0].split()) == 2 for r in rows)              # different names stay different


def test_keys_of_another_type(tmp_path):
    keys = "SELECT i + 500 AS customer_id, 'w' || i || '@post.test' AS email FROM range(300) t(i)"
    child = "SELECT j AS order_id, CASE WHEN j % 50 > 0 THEN 500 + hash(j) % 300 END::{} AS customer_id FROM range(2000) t(j)"
    joined = lambda folder: duckdb.sql(f"SELECT count(*) FROM '{folder}/orders.parquet' o JOIN '{folder}/customers.parquet' c ON o.customer_id::VARCHAR::DOUBLE = c.customer_id").fetchall()[0][0]
    double = tables(tmp_path / "double", {"customers": keys, "orders": child.format("DOUBLE")})
    code, out, err = run("profile", double, "-o", tmp_path / "p.json", "--anonymize")
    assert code == 0 and "WARNING orders.customer_id (DOUBLE) holds the keys of customers.customer_id (BIGINT)" in out, err
    assert "WARNING orders.customer_id" in run("make", tmp_path / "p.json", "-o", tmp_path / "made")[1]
    code, out, err = run("copy", double, "-o", tmp_path / "copy")
    assert code == 0 and "WARNING" not in out and joined(tmp_path / "copy") == joined(double) == 1960, err          # 17 and 17.0 get the same code
    assert "differs, although" not in run("check", double, "--made", tmp_path / "copy", "--copy")[1]
    zeros = "SELECT j AS order_id, CASE WHEN j % 50 > 0 THEN '0' || (500 + hash(j) % 300) END AS customer_id FROM range(2000) t(j)"          # 0517 is not 517: nobody can know that they mean the same
    text = tables(tmp_path / "text", {"customers": keys, "orders": zeros})
    code, out, err = run("copy", text, "-o", tmp_path / "copy2")
    assert code == 0 and "lost in the copy" in out, err
    code, out, _ = run("check", text, "--made", tmp_path / "copy2", "--copy")
    assert code == 3 and "rows that find their row of customers" in out


def test_a_column_without_room_is_named(tmp_path):
    src = tables(tmp_path / "src", {"one": "SELECT (hash(i) % 300)::FLOAT AS customer_id, i AS line FROM range(900) t(i)"})
    code, _, err = run("copy", src, "-o", tmp_path / "copy")
    assert code == 2 and "Column one.customer_id (FLOAT)" in err


@parametrize("value, hidden", [("anna.weber(at)firma.test", True), ("anna.weber [at] firma.test", True), ("anna.weber at firma.test", True), ("Zimmer 12 - Fr Quistorp", True), ("Hr. Quistorp", True),
                               ("open at night", False), ("Fr 12:00", False), ("look at version 2.10", False)])
def test_persons_inside_a_value(value, hidden):
    assert kinds.looks_personal(value) is hidden
