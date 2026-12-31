"""Less detail in a copy: named columns only, coarser values, nobody alone in a small group."""
import duckdb
import pytest
from pytest import fixture

from profiler import narrow
from profiler.__main__ import main
from profiler.sources import SourceError


@fixture
def con():
    con = duckdb.connect()
    con.execute("""CREATE TABLE people AS SELECT i AS customer_id, 'Person ' || i AS full_name, 20 + i % 50 AS age, lpad((80000 + i % 700)::VARCHAR, 5, '0') AS postcode,
        DATE '1960-01-01' + (i * 7)::INT AS birth_date, i % 97 / 10 AS weight, TIME '10:00' AS at FROM range(1000) t(i)""")
    return con


def column(con, views, c):
    return [v for v, in con.execute(f"SELECT DISTINCT {c} FROM {views['people']} WHERE {c} IS NOT NULL ORDER BY 1").fetchall()]


def test_bands(con):
    views, done = narrow.band(con, {"people": "people"}, [("age", "10"), ("people.postcode", "3"), ("birth_date", "year"), ("weight", "5")])
    assert column(con, views, "age") == ["20 to 29", "30 to 39", "40 to 49", "50 to 59", "60 to 69"]
    assert column(con, views, "postcode") == ["800…", "801…", "802…", "803…", "804…", "805…", "806…"]
    assert column(con, views, "birth_date")[0] == "year 1960"
    assert column(con, views, "weight") == ["0 to under 5", "5 to under 10"]
    assert set(done) == {("people", c) for c in ("age", "postcode", "birth_date", "weight")}
    assert column(con, narrow.band(con, {"people": "people"}, [("birth_date", "10")])[0], "birth_date") == ["1960 to 1969", "1970 to 1979"]


def test_negative_numbers_and_short_codes_get_a_band_too(con):
    con.execute("CREATE TABLE odd AS SELECT * FROM (VALUES (-1, '80'), (-10, '80331'), (NULL, NULL), (9, ' ')) t(n, plz)")
    views, _ = narrow.band(con, {"odd": "odd"}, [("n", "10"), ("plz", "2")])
    assert con.execute(f"FROM {views['odd']}").fetchall() == [("-10 to -1", "short"), ("-10 to -1", "80…"), (None, None), ("0 to 9", None)]


@pytest.mark.parametrize("bands", [[("agee", "10")], [("age", "ten")], [("age", "0")], [("birth_date", "week")], [("at", "2")], [("age", "10"), ("people.age", "5")]])
def test_a_wrong_band_stops(con, bands):
    with pytest.raises(SourceError):
        narrow.band(con, {"people": "people"}, bands)


def test_left_out_is_all_that_is_not_named(con):
    assert narrow.left_out(con, {"people": "people"}, ["AGE", "people.customer_id"]) == {("people", c) for c in ("full_name", "postcode", "birth_date", "weight", "at")}
    with pytest.raises(SourceError):
        narrow.left_out(con, {"people": "people"}, ["age", "salary"])


def groups(con, view, columns):
    return con.execute(f"SELECT count(DISTINCT person_) FROM {view} GROUP BY {', '.join(columns)}").fetchall()


@pytest.mark.parametrize("k", [2, 5, 11])
def test_every_group_has_k_persons_and_not_only_k_rows(con, k):
    con.execute("SELECT setseed(.5)")
    con.execute("""CREATE TABLE visits AS SELECT 'p' || (i % 300) AS person_, (i % 300) % 13 AS a, CASE WHEN i % 300 < 290 THEN 'x' ELSE 'y' || (i % 300) END AS b FROM range(3000) t(i)""")
    before = con.execute("SELECT count(*) FROM visits").fetchone()[0]
    assert min(groups(con, "visits", "ab"))[0] == 1                 # ten rows, one person
    view, emptied, rows = narrow.crowd(con, "visits", "FROM visits", "visits", ["a", "b"], k)
    assert min(groups(con, view, "ab"))[0] >= k
    assert rows == before == con.execute(f"SELECT count(*) FROM {view}").fetchone()[0] and 0 < emptied < rows


def test_a_few_emptied_rows_are_no_group_of_their_own(con):
    con.execute("CREATE TABLE t AS SELECT 'p' || i AS person_, CASE WHEN i = 0 THEN 'alone' WHEN i < 8 THEN 'small' ELSE 'big' END AS a FROM range(50) t(i)")
    view, emptied, _ = narrow.crowd(con, "t", "FROM t", "t", ["a"], 5)
    assert emptied == 8 and con.execute(f"SELECT a, count(*) FROM {view} GROUP BY 1 ORDER BY 1").fetchall() == [("big", 42), (None, 8)]


def test_fewer_persons_than_k_stops(con):
    con.execute("CREATE TABLE few AS SELECT 'p' || i AS person_, i AS a FROM range(3) t(i)")
    with pytest.raises(SourceError, match="fewer than 5"):
        narrow.crowd(con, "few", "FROM few", "few", ["a"], 5)


# --- the command ---

@fixture(scope="module")
def shop(tmp_path_factory):
    """Customers with a rare group, orders that carry the name in a neutral column."""
    folder = tmp_path_factory.mktemp("less")
    (folder / "real").mkdir()
    con = duckdb.connect()
    con.execute(f"""COPY (SELECT 10000 + i AS customer_id, 'Zyla' || chr(97 + i % 26) || chr(97 + i // 26 % 26) || ' Quorn' || chr(97 + i % 26) || chr(97 + i // 26 % 26) AS full_name, 20 + (i * 7) % 60 AS age,
        (80000 + (i * 131) % 9000)::VARCHAR AS postcode, CASE WHEN i % 100 = 0 THEN 'd' WHEN i % 2 = 0 THEN 'f' ELSE 'm' END AS gender FROM (SELECT range::INT AS i FROM range(600))) TO '{folder}/real/customers.parquet'""")
    con.execute(f"COPY (SELECT i AS order_id, 10000 + (i * 17) % 600 AS customer_id, (i * 37 % 9000) / 100 AS amount, ['DE', 'AT'][1 + i % 2] AS country FROM range(3000) t(i)) TO '{folder}/real/orders.parquet'")
    return folder


LESS = ["--only", "customer_id,age,postcode,gender,amount", "--band", "age=20", "--band", "postcode=2", "--k", "5", "--by", "age,postcode,gender"]


def test_copy_and_its_check(shop, capsys):
    real, out, page = shop / "real", shop / "copy", shop / "sign.html"
    assert main(["copy", str(real), "-o", str(out), *LESS, "--report", str(page)]) == 0
    con = duckdb.connect()
    names = lambda t: [c for c, *_ in con.execute(f"DESCRIBE FROM '{out}/{t}.parquet'").fetchall()]
    assert names("customers") == ["customer_id", "age", "postcode", "gender"] and names("orders") == ["customer_id", "amount"]
    assert con.execute(f"SELECT min(n) FROM (SELECT count(DISTINCT customer_id) AS n FROM '{out}/customers.parquet' GROUP BY age, postcode, gender)").fetchone()[0] >= 5
    assert con.execute(f"SELECT count(*) FROM '{out}/orders.parquet' JOIN '{out}/customers.parquet' USING (customer_id)").fetchone()[0] == 3000
    said, text = capsys.readouterr().out, page.read_text()
    assert "Left out: customers.full_name, orders.country, orders.order_id." in said and "At least 5 persons share" in said
    assert "made coarser (20)" in text and "Date and signature" in text and "ANONYMISED AND CHECKED" in text and "Quorn" not in text
    assert main(["check", str(out), "--copy", "--source", str(real), *LESS]) == 0
    assert main(["check", str(out), "--copy", "--source", str(real)]) == 3          # columns are missing, and nobody said so


def test_the_check_still_knows_a_name_that_is_left_out(shop, tmp_path):
    """--only takes the name away. A name that comes back in another column is found."""
    out = tmp_path / "copy"
    assert main(["copy", str(shop / "real"), "-o", str(out), *LESS]) == 0
    con = duckdb.connect()
    con.execute(f"CREATE TABLE x AS SELECT c.* REPLACE (r.full_name AS gender) FROM '{out}/customers.parquet' c POSITIONAL JOIN '{shop}/real/customers.parquet' r")
    con.execute(f"COPY x TO '{out}/customers.parquet'")
    assert main(["check", str(out), "--copy", "--source", str(shop / "real"), *LESS]) == 3


@pytest.mark.parametrize("wrong", [["--k", "5"], ["--by", "age"], ["--k", "1", "--by", "age"], ["--only", "salary"], ["--band", "age"], ["--k", "5", "--by", "full_name"], ["--k", "5", "--by", "postcode"],
                                   ["--k", "5", "--by", "age,country"], ["--k", "5", "--by", "age", "--only", "gender"], ["--report", "{out}/sign.html"]])
def test_wrong_calls_write_no_rows(shop, tmp_path, wrong):
    out = tmp_path / "copy"
    try:
        code = main(["copy", str(shop / "real"), "-o", str(out), *[w.format(out=out) for w in wrong]])
    except SystemExit as e:                      # argparse has explained it
        code = e.code
    assert code == 2
    assert not list(tmp_path.rglob("*.parquet"))


# --- what happens without being asked ---

def test_ages_in_tens_stay_numbers(con):
    con.execute("CREATE TABLE more AS SELECT 37 AS customer_age, 1984 AS birth_year, 1984 AS geburtsjahr, 37 AS account_age_days, 37 AS page, 'x' AS age_group")
    views, done = narrow.ages(con, {"more": "more"})
    assert con.execute(f"FROM {views['more']}").fetchall() == [(30, 1980, 1980, 37, 37, "x")]
    assert set(done) == {("more", "customer_age"), ("more", "birth_year"), ("more", "geburtsjahr")}
    assert narrow.ages(con, {"people": "people"}, ["people.age"])[1] == {}


def test_the_default_and_fine(shop, capsys):
    out, con = shop / "plain", duckdb.connect()
    assert main(["copy", str(shop / "real"), "-o", str(out)]) == 0
    said = capsys.readouterr().out
    assert "Coarser: customers.age (10)." in said and "At least 5 persons share the same age, gender in customers" in said
    assert con.execute(f"SELECT count(*) FROM '{out}/customers.parquet' WHERE age % 10 <> 0").fetchone()[0] == 0
    assert con.execute(f"SELECT min(n) FROM (SELECT count(DISTINCT customer_id) AS n FROM '{out}/customers.parquet' GROUP BY age, gender)").fetchone()[0] >= 5
    page = (shop / "plain-to-sign.html").read_text()
    assert "made coarser (10)" in page and "Quorn" not in page
    assert main(["check", str(out), "--copy", "--source", str(shop / "real")]) == 0
    fine = shop / "fine"
    assert main(["copy", str(shop / "real"), "-o", str(fine), "--fine"]) == 0
    assert "Coarser" not in capsys.readouterr().out
    assert con.execute(f"SELECT count(*) FROM '{fine}/customers.parquet' WHERE age % 10 <> 0").fetchone()[0] > 0
    assert main(["check", str(fine), "--copy", "--fine", "--source", str(shop / "real")]) == 0


def test_the_default_with_a_saved_profile_and_a_column_to_keep(shop, capsys):
    assert main(["profile", str(shop / "real"), "-o", str(shop / "p.json")]) == 0
    assert main(["copy", str(shop / "real"), "-o", str(shop / "saved"), "--profile", str(shop / "p.json")]) == 0
    assert "Coarser: customers.age (10)." in capsys.readouterr().out
    assert main(["copy", str(shop / "real"), "-o", str(shop / "kept"), "--keep", "age"]) == 0
    assert "Coarser" not in capsys.readouterr().out
    assert duckdb.connect().execute(f"SELECT count(*) FROM '{shop}/kept/customers.parquet' WHERE age % 10 <> 0").fetchone()[0] > 0


def test_a_column_that_would_empty_too_much_is_named(tmp_path, capsys):
    con = duckdb.connect()
    con.execute(f"""COPY (SELECT 10000 + i AS customer_id, 'Zyla' || chr(97 + i % 26) || ' Quorn' || chr(97 + i // 26 % 26) || chr(97 + i // 676) AS full_name, 20 + (i * 7) % 50 AS age,
        CASE WHEN i % 2 = 0 THEN 'f' ELSE 'm' END AS gender, 'N' || (i * 13) % 97 AS nationality FROM (SELECT range::INT AS i FROM range(1000))) TO '{tmp_path}/customers.parquet'""")
    main(["copy", str(tmp_path / "customers.parquet"), "-o", str(tmp_path / "out")])
    said = capsys.readouterr().out
    assert "share the same age, gender in customers" in said and "would lose values: nationality in customers" in said
