"""Sources, kinds and the open profile of one table."""
import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import duckdb
import pytest
import sample
from test_sample import check_shape

from profiler import sources
from profiler.kinds import WHY, kind_of
from profiler.profile import profile_sources, profile_table, settle_kinds
from profiler.safety import clean_profile

parametrize = pytest.mark.parametrize


def files(tmp_path):
    (tmp_path / "a b.csv").write_text('zip,n,note,"we ""ird"\n01234,1,"",ä\n99999,2,,b\n')
    (tmp_path / "events.json").write_text('[{"id": 1, "tags": ["x"]}, {"id": 2, "tags": []}]')
    with duckdb.connect(str(tmp_path / "x.duckdb")) as con:
        con.execute("CREATE SCHEMA s; CREATE TABLE s.t (a INTEGER); INSERT INTO s.t VALUES (1); COMMENT ON COLUMN s.t.a IS 'about a'; COMMENT ON TABLE s.t IS 'about t'")
        con.execute(f"COPY (SELECT 1 AS p) TO '{tmp_path}/numbers.parquet'")
    return tmp_path


def test_sources_open_and_stay_as_they_are(tmp_path):
    files(tmp_path)
    con = sources.connect()
    views = sources.open_sources(con, [tmp_path, f"{tmp_path}/x.duckdb:s.t"])
    assert set(views) == {"a b", "events", "numbers", "t"}
    rows = con.execute(f"FROM {views['a b']}").fetchall()
    assert rows == [("01234", 1, "", "ä"), ("99999", 2, None, "b")]      # leading zero, empty text and null are kept apart
    assert sources.comments(con, views["t"]) == ("about t", {"a": "about a"})
    with pytest.raises(duckdb.Error):
        con.execute("INSERT INTO source_1.s.t VALUES (2)")
    temp = Path(con.execute("SELECT current_setting('temp_directory')").fetchone()[0])
    assert temp.exists()
    del con
    assert not temp.exists()


def test_quoted_numbers_with_gaps_stay_numbers(tmp_path):
    (tmp_path / "q.csv").write_text('"a","b"\n"5","x"\n"","y"\n')
    con = sources.connect()
    view = sources.open_sources(con, [tmp_path / "q.csv"])["q"]
    assert con.execute(f"FROM {view}").fetchall() == [(5, "x"), (None, "y")]


def test_source_errors_name_the_file_and_no_value(tmp_path):
    (tmp_path / "bad.json").write_text('[{"name": "Anna Secret", "a": 1}, {"name": "Bela Secret" "a": }]')
    (tmp_path / "bad.parquet").write_text("Anna Secret")
    (tmp_path / "bad.duckdb").write_text("Anna Secret")
    for name in ("bad.json", "bad.parquet", "bad.duckdb"):
        with pytest.raises(sources.SourceError) as e:
            sources.open_sources(sources.connect(), [tmp_path / name])
        assert name in str(e.value) and "Secret" not in str(e.value) and e.value.__suppress_context__
    (tmp_path / "one").mkdir()
    (tmp_path / "x.csv").write_text("a\n1\n")
    (tmp_path / "one" / "X.csv").write_text("a\n1\n")
    with pytest.raises(sources.SourceError, match="x.csv.*X.csv"):
        sources.open_sources(sources.connect(), [tmp_path / "x.csv", tmp_path / "one"])


def test_first_row_is_no_heading(tmp_path):
    rows = "".join(f"Name{i},Bonn,{i}\n" for i in range(50))
    (tmp_path / "mail.csv").write_text("Zora,zora@people.example,Bonn\n" + "".join(f"Name{i},n{i}@people.example,Ulm\n" for i in range(9)))
    (tmp_path / "town.csv").write_text("Zora,Bonn,red\nZora,Ulm,blue\n" + rows)
    (tmp_path / "good.csv").write_text("Max Wert,town,n\n" + rows)
    (tmp_path / "twice.csv").write_text("name,town,n\n" + rows + "name,town,n\n" + rows)          # two exports in one file
    (tmp_path / "keyed.json").write_text('{"Zora Quint": {"a": 1}, "Bela Quint": {"a": 2}}')
    for name in ("mail.csv", "town.csv", "keyed.json"):
        with pytest.raises(sources.SourceError) as e:
            sources.open_sources(sources.connect(), [tmp_path / name])
        assert name in str(e.value) and "Zora" not in str(e.value)
    con = sources.connect()
    views = sources.open_sources(con, [tmp_path / "good.csv", tmp_path / "twice.csv"])
    assert [con.execute(f"SELECT count(*) FROM {v}").fetchone()[0] for v in views.values()] == [50, 101]
    views = sources.open_sources(con := sources.connect(), [tmp_path / "town.csv"], header=False)
    assert con.execute(f"SELECT count(*) FROM {views['town']}").fetchone()[0] == 52


def test_files_of_excel_and_two_schemas(tmp_path):
    for name, code in (("old", "cp1252"), ("wide", "utf-16")):
        (tmp_path / f"{name}.csv").write_bytes("Straße;Preis €\nÖdweg;5\n".encode(code))
    with duckdb.connect(str(tmp_path / "x.duckdb")) as con:
        con.execute("CREATE SCHEMA a; CREATE SCHEMA b; CREATE TABLE a.t AS SELECT 1 AS x; CREATE TABLE b.t AS SELECT 2 AS x; CREATE TABLE b.u AS SELECT 3 AS x; CREATE TABLE main.schemas AS SELECT 4 AS x")
    con = sources.connect()
    views = sources.open_sources(con, [tmp_path])
    for v in views.values():
        assert con.execute(f"FROM {v}").fetchall() == [("Ödweg", 5)] and "Preis €" in [c for c, *_ in con.execute(f"DESCRIBE SELECT * FROM {v}").fetchall()]
    assert set(sources.open_sources(sources.connect(), [f"{tmp_path}/x.duckdb"])) == {"a.t", "b.t", "u", "schemas"}
    assert set(sources.open_sources(sources.connect(), [f"{tmp_path}/x.duckdb:b"])) == {"t", "u"}


def test_a_killed_run_leaves_no_rows_behind(tmp_path):
    code = "import sys, time; from profiler import sources; con = sources.connect(); print('up', flush=True); time.sleep(60)"
    env = os.environ | {"TMPDIR": str(tmp_path), "PYTHONPATH": str(Path(sources.__file__).parent.parent)}
    for how in (signal.SIGTERM, signal.SIGKILL):
        run = subprocess.Popen([sys.executable, "-c", code], env=env, stdout=subprocess.PIPE)
        run.stdout.readline()
        assert len(list(tmp_path.iterdir())) == 1                 # the folder of the killed run went when this one started
        run.send_signal(how)
        run.wait()
        assert len(list(tmp_path.iterdir())) == (how == signal.SIGKILL)
    done = subprocess.run([sys.executable, "-c", "from profiler import sources; sources.connect()"], env=env)
    assert done.returncode == 0 and not list(tmp_path.iterdir())


# --- the open profile of a table ---

def measured(sql, **options):
    con = sources.connect("500MB", 2)
    con.execute(sql)
    names = [t for t, in con.execute("SELECT table_name FROM duckdb_tables() WHERE NOT temporary").fetchall()]
    return con, {t: profile_table(con, sources.quote(t), options) for t in names}


def test_same_figures_as_the_sample():
    """tests/sample.py measures the same shop with its own queries."""
    con = sources.connect("500MB", 2)
    views, wanted = sample.tables(con), sample.open_profile()["tables"]
    tables = {t: profile_table(con, view, {}) for t, view in views.items()}
    settle_kinds(con, views, tables, {"least": 20})
    for t, got in tables.items():
        table = wanted[t]
        assert [got[k] for k in ("rows", "duplicate_rows", "small")] == [table[k] for k in ("rows", "duplicate_rows", "small")]
        assert got["keys"] == table["keys"]
        for c, want in table["columns"].items():
            x, at = got["columns"][c], f"{t}.{c}"
            assert (x["kind"], x["part"], x["type"]) == (want["kind"], want["part"], want["type"]), at
            for k in ("nulls", "empty", "distinct", "distinct_share"):
                assert x[k] == pytest.approx(want[k]), at
            assert x["per_value"]["quantiles"] == want["per_value"]["quantiles"], at
            if x.get("values") and want.get("values"):
                assert sorted(map(str, dict(x["values"]))) == sorted(map(str, dict(want["values"]))) and [s for _, s in x["values"]] == pytest.approx([s for _, s in want["values"]]), at
            for part, fields in {"numbers": ("quantiles", "ends", "zero", "negative", "outliers", "decimals", "integer", "not_finite"),
                                 "times": ("quantiles", "weekday", "month", "hour", "gaps", "odd", "odd_share", "has_zone"),
                                 "text": ("case", "spaces", "other_spelling", "language")}.items():
                assert bool(x.get(part)) == bool(want.get(part)), f"{at}: {part}"
                for f in fields if want.get(part) else ():
                    a, b = x[part][f], want[part][f]
                    if f == "outliers" and x["distinct"] < 100 or f in ("decimals", "integer"):
                        continue                                         # quartiles between two values are a matter of taste
                    if f in ("weekday", "month") and b and x["times"]["odd"]:
                        continue                                         # odd dates have no part in these
                    assert json.dumps(a) == json.dumps(b) or flat(a) == pytest.approx(flat(b), abs=.01 if f == "outliers" else 1e-9), f"{at}.{part}.{f}"
            if want.get("text"):
                assert x["text"]["patterns"] == [[p, pytest.approx(s)] for p, s in want["text"]["patterns"]], at
                assert x["text"]["length"]["quantiles"] == want["text"]["length"]["quantiles"], at
    lines = profile_table(con, views["order_lines"], {})["columns"]["line_no"]["sequence"]
    assert lines["restarts_per"] == ["order_id"] and lines["starts_at"] == 1


def flat(x):
    if isinstance(x, dict):
        x = list(x.values())
    return [v for part in x for v in flat(part)] if isinstance(x, list) else [x]


def test_strange_tables():
    """Nothing breaks, nothing is NaN, and the shape holds."""
    con, tables = measured("""
        CREATE TABLE nothing (a INTEGER, b VARCHAR, c TIMESTAMP, d DOUBLE, e INTEGER[]);
        CREATE TABLE one AS SELECT 1 AS a, 'x' AS b, NULL::DATE AS c, 1.5 AS d;
        CREATE TABLE "od""d; --" AS SELECT i AS "sel""ect", NULL::VARCHAR AS "all null", 7 AS same, 'ü' AS "Größe;",
            CASE i % 4 WHEN 0 THEN 'NaN'::DOUBLE WHEN 1 THEN 'infinity'::DOUBLE WHEN 2 THEN -1e300 ELSE i / 7 END AS f,
            CASE i % 4 WHEN 0 THEN '1900-01-01' WHEN 1 THEN '9999-12-31' WHEN 2 THEN 'infinity' ELSE '2024-02-29' END::DATE AS d,
            CASE i % 3 WHEN 0 THEN '0044-03-15 (BC)' WHEN 1 THEN '200000-01-01' ELSE '2024-02-29 12:30:00.123456' END::TIMESTAMP AS t,
            TIMESTAMPTZ '2024-06-01 00:30:00+02' + to_days(i::INT) AS z, (i * 1.5 || '')::DECIMAL(38,10) * 1000000000000000000 AS big, 170141183460469231731687303715884105727::HUGEINT - i AS huge,
            repeat('long ', 3000) || i AS essay, i % 2 = 0 AS yes, [i, 2] AS list, {'k': i} AS s, MAP {'a': i} AS m, 'ab'::BLOB AS blob, '{"a": 1}'::JSON AS j,
            uuid() AS u, TIME '08:30:00' + to_minutes(i % 60) AS clock, INTERVAL 1 DAY AS span, '10:00:00+02'::TIMETZ AS zone_clock,
            E'a\tb\n' || i AS tabs, 'x'::ENUM('x', 'y') AS e, i::UTINYINT AS tiny
        FROM range(1, 201) t(i);
        CREATE TABLE only_nulls AS SELECT NULL::INTEGER AS a, NULL::DOUBLE[] AS b FROM range(50);
        CREATE TABLE same_rows AS SELECT 1 AS a, 'b' AS b FROM range(300);
        CREATE TABLE blobs AS SELECT ''::VARCHAR AS a, ' ' AS b, 'NaN'::FLOAT AS c, DATE '9999-12-31' AS d FROM range(300)""")
    profile = {"version": 1, "made_at": "2026-12-28", "anonymized": False, "least": 20, "options": {"least": 20, "sample": None}, "tables": tables, "between": [], "over_time": {},
               "left_out": [], "checked": {"against_real_data": False, "text_values_tried": 0}}
    for t in ("only_nulls", "nothing", "blobs"):
        for c in tables[t]["columns"].values():
            c.pop("numbers", None), c.pop("times", None)          # no finite value at all: no quantiles
    check_shape(profile)
    check_shape(clean_profile(profile, {}))
    odd = tables['od"d; --']["columns"]
    assert odd["f"]["numbers"]["not_finite"] == .5 and odd["f"]["numbers"]["quantiles"][0][1] == -1e300
    assert odd["d"]["times"]["odd_share"] == .5 and odd["d"]["times"]["infinite"] == .25 and odd["d"]["times"]["quantiles"][8][1] == "2024-02-29"
    assert odd["z"]["times"]["quantiles"][0][1].endswith("22:30:00") and odd["z"]["times"]["has_zone"]
    assert odd["essay"]["kind"] == "text" and odd["essay"]["text"]["words"]["quantiles"][8][1] == pytest.approx(3001, abs=30)
    assert odd["list"]["text"]["length"]["quantiles"][8][1] == 2 and tables["same_rows"]["duplicate_rows"] == 299
    assert odd["clock"]["times"]["quantiles"][0][1] == "08:30:00" and odd["tabs"]["text"]["patterns"][0][0] == "a?a?999"


def test_figures_that_name_a_rule():
    con, tables = measured("""
        CREATE TABLE t AS SELECT i AS id, (floor(random() * 900) + CASE WHEN i % 10 < 7 THEN .99 ELSE (i % 97) / 100 END)::DECIMAL(10,2) AS price, 5 * (i % 1000) AS fives,
            DATE '2024-01-01' + CASE WHEN i % 20 = 0 THEN 200 ELSE (i % 366) END::INT AS day, i % 3 = 0 AS flag, CASE WHEN i % 50 = 0 THEN 'PAID' WHEN i % 60 = 0 THEN 'paid ' ELSE 'paid' END AS status
        FROM range(1, 20001) t(i);
        CREATE TABLE lines AS SELECT 'O' || o AS "order", n AS pos, 'P' || (o * n % 50) AS item FROM range(1, 3001) t(o), range(1, 4) u(n);
        CREATE TABLE nearly AS SELECT CASE WHEN i = 5 THEN 6 ELSE i END AS nr, i % 7 AS v FROM range(1, 5001) t(i)""")
    t = tables["t"]["columns"]
    assert t["price"]["numbers"]["endings"][0] == [.99, pytest.approx(.7, abs=.02)] and t["fives"]["numbers"]["step"] == 5
    assert t["day"]["times"]["peaks"][0][0] == "2024-07-19" and len(t["day"]["times"]["peaks"]) == 1
    assert t["status"]["text"]["other_spelling"] == pytest.approx(.02 + 1 / 60 - 1 / 300, abs=.001) and t["status"]["text"]["spaces"]["end"] > 0
    assert tables["lines"]["keys"] == [["order", "pos"]] and tables["lines"]["columns"]["pos"]["sequence"]["restarts_per"] == ["order"]
    assert tables["nearly"]["keys"] == [] and tables["nearly"]["almost_keys"][0]["share"] == pytest.approx(1 - 2 / 5000)


def test_a_measure_is_no_key_and_a_key_does_not_hide_the_others():
    con, tables = measured("""
        CREATE TABLE rates AS SELECT DATE '2024-01-01' + (i // 3)::INT AS day, (['CHF', 'GBP', 'USD'])[1 + i % 3] AS currency, (0.8 + i / 10000)::DECIMAL(10,4) AS rate, 5000 + i * 977 AS bytes FROM range(2100) t(i);
        CREATE TABLE events AS SELECT row_number() OVER () AS event_id, s AS session_id, n AS seq, TIMESTAMP '2024-01-01' + to_seconds(s * 1000 + n) AS at, s % 50 AS user_id FROM range(1, 1001) t(s), range(1, 6) u(n);
        CREATE TABLE steps AS SELECT 'R' || s AS run_id, n AS step_no, TIMESTAMP '2024-01-01' + to_seconds(s * 1000 + n) AS started FROM range(1, 1001) t(s), range(1, 6) u(n);
        CREATE TABLE doubled AS SELECT i AS order_id, i % 7 AS v FROM range(2000) t(i) UNION ALL SELECT i, i % 7 FROM range(10) t(i)""")
    assert tables["rates"]["keys"] == [["currency", "day"]]
    assert tables["events"]["keys"] == [["event_id"], ["session_id", "seq"]] and tables["events"]["columns"]["seq"]["sequence"]["restarts_per"] == ["session_id"]
    assert ["run_id", "step_no"] in tables["steps"]["keys"]
    assert tables["doubled"]["keys"] == [["order_id"]] and tables["doubled"]["keys_repeat"] == pytest.approx(20 / 2010) and "keys_repeat" not in tables["events"]


def test_tables_with_names_of_the_database():
    con, tables = measured("; ".join(f"CREATE TABLE main.{t} AS SELECT i AS a FROM range(5) t(i)" for t in ("tables", "schemas", "databases", "variables")))
    assert all(list(t["columns"]) == ["a"] for t in tables.values()) and len(tables) == 4


def test_sample_reads_a_part_and_says_so():
    con, tables = measured("CREATE TABLE t AS SELECT i AS id, 'v' || (i % 5) AS v FROM range(50000) t(i)", sample=4000)
    assert tables["t"]["rows"] == 50000 and tables["t"]["rows_read"] == 4000 and tables["t"]["columns"]["v"]["values"][0][1] == pytest.approx(.2, abs=.04)
    assert tables["t"]["columns"]["id"]["sequence"]["grows_with_row"]


def text_columns(**columns):
    con, tables = measured("CREATE TABLE t AS SELECT " + ", ".join(f'{sql} AS "{name}"' for name, sql in columns.items()) + " FROM range(1, 1001) t(i)")
    return con, tables["t"]["columns"]


def test_numbers_and_dates_in_texts_are_measured_as_what_they_are():
    money = "translate(format('{:,.2f}', (i * 377 % 90000) / 7), ',.', '.,')"
    day = "(DATE '2023-01-01' + (i % 700)::INT)"
    at = "(TIMESTAMP '2023-10-01 00:39:41' + to_seconds(i * 40001))"
    con, x = text_columns(
        betrag=money, plain="replace((i / 8)::DECIMAL(10,3)::VARCHAR, '.', ',')", swiss="replace(format('{:,.2f}', i * 13.7), ',', '''')", short="(i * 1.5)::VARCHAR", big="format('{:,}', i * 1234567)",
        menge="(i * 7 % 300)::VARCHAR", gaps=f"CASE i % 40 WHEN 0 THEN 'k. A.' WHEN 1 THEN '' WHEN 2 THEN NULL ELSE {money} END", german=f"strftime({day}, '%d.%m.%Y')", loose=f"strftime({day}, '%-d.%-m.%Y')",
        american=f"strftime({day}, '%m/%d/%Y')", iso=f"strftime({at}, '%Y-%m-%dT%H:%M:%SZ')", minute=f"strftime({at}, '%d.%m.%Y %H:%M')", twelve=f"strftime({at}, '%m/%d/%Y %-I:%M %p')",
        date_key=f"strftime({day}, '%Y%m%d')::INTEGER", geburtsdatum=f"strftime({day}, '%d.%m.%Y')")
    formats = {c: (x[c]["read_as"].get("format") or (x[c]["read_as"]["decimal"], x[c]["read_as"]["thousands"], x[c]["read_as"]["digits"])) for c in x}
    assert formats == {"betrag": (",", ".", 2), "plain": (",", None, 3), "swiss": (".", "'", 2), "short": (".", None, 1), "big": (".", ",", 0), "menge": (".", None, 0), "gaps": (",", ".", 2),
                       "german": "%d.%m.%Y", "loose": "%-d.%-m.%Y", "american": "%m/%d/%Y", "iso": "%Y-%m-%dT%H:%M:%SZ", "minute": "%d.%m.%Y %H:%M", "twelve": "%m/%d/%Y %-I:%M %p",
                       "date_key": "%Y%m%d", "geburtsdatum": "%d.%m.%Y"}
    assert {x[c]["kind"] for c in ("german", "loose", "american", "date_key")} == {"date"} and x["iso"]["kind"] == "timestamp" and x["geburtsdatum"]["kind"] == "birth_date"
    assert x["betrag"]["kind"] == "amount" and x["menge"]["kind"] == "count" and x["menge"]["numbers"]["integer"] and x["betrag"]["type"] == "VARCHAR"
    assert x["betrag"]["numbers"]["quantiles"][0][1] == 5.0 and x["german"]["times"]["quantiles"][0][1] == "2023-01-01" and x["iso"]["times"]["grain"] == "second"
    assert x["gaps"]["read_as"]["share"] == pytest.approx(38 / 39 - 1 / 39 / 25, abs=.01) and x["gaps"]["empty"] == .025 and x["gaps"]["numbers"]["quantiles"][-1][1] > 12000
    for c in x:                                       # and back: the text of the source, letter by letter
        read = sources.read_sql(c, x[c])
        assert con.execute(f"SELECT count(*) FROM t WHERE {sources.write_sql(read, x[c])} <> {sources.quote(c)}").fetchone()[0] == 0, c
        assert con.execute(f"SELECT count({read}) / count(*) FROM t").fetchone()[0] > .92, c


def test_texts_that_are_no_numbers_stay_texts_and_doubt_is_named():
    _, x = text_columns(amount="(['12.500', '1.250', '980'])[1 + i % 3]", booked="(['03/04/2024', '05/06/2024'])[1 + i % 2]", version="(['1.1', '1.10', '2.0'])[1 + i % 3]", area="'0' || i", room="(100 + i % 30)::VARCHAR",
                        invoice_no="(i * 1.5)::VARCHAR", number_="i * 1000003")
    assert not any("read_as" in c for c in x.values())
    assert {c: y["unsure"] for c, y in x.items() if "unsure" in y} == {"amount": "thousands or decimals", "booked": "day or month"}


def test_doubt_in_a_csv_file(tmp_path):
    rows = "".join(f"{a};{b};{c};{d}\n" for a, b, c, d in zip(["1.250", "12.500", "980"] * 40, ["1.250", "0.500", "2.125"] * 40, ["03/04/2024", "05/06/2024", "01/02/2024"] * 40, ["1.234,56", "7,10", "980,00"] * 40))
    (tmp_path / "u.csv").write_text("Umsatz;Gewicht;Tag;Betrag\n" + rows)
    con = sources.connect()
    x = profile_table(con, sources.open_sources(con, [tmp_path / "u.csv"])["u"], {})["columns"]
    assert {c: y["unsure"] for c, y in x.items() if "unsure" in y} == {"Umsatz": "thousands or decimals", "Tag": "day or month"}
    assert x["Betrag"]["numbers"]["quantiles"][-1][1] == 1234.56


def test_error_of_the_database_holds_no_value(tmp_path):
    con = sources.connect()
    con.execute("CREATE TABLE names AS SELECT 'Anna Secret' AS a; CREATE VIEW broken AS SELECT a::INTEGER AS b FROM names")
    with pytest.raises(sources.SourceError) as e:
        profile_sources(con, {"broken": '"broken"'}, {})
    assert "broken" in str(e.value) and "Secret" not in str(e.value) and e.value.__suppress_context__


@parametrize("name, type, facts, kind", [
    ("customerNo", "INTEGER", {"integer": True, "low": 10000, "high": 99999, "distinct": 900, "distinct_share": .5}, "id"),
    ("Kundennummer", "VARCHAR", {"distinct": 900, "distinct_share": .5, "looks": {"coded": 1}}, "code"),
    ("E-Mail", "VARCHAR", {"distinct": 9, "distinct_share": .1}, "mail"),
    ("x7", "VARCHAR", {"distinct": 9, "distinct_share": .1, "looks": {"mail": .4}}, "mail"),
    ("Geburtsdatum", "DATE", {"distinct": 9}, "birth_date"),
    ("d", "DATE", {"distinct": 900, "years": (1941, 1970, 2003)}, "birth_date"),
    ("ordered", "DATE", {"distinct": 900, "years": (2020, 2022, 2024)}, "date"),
    ("bearbeitet von", "VARCHAR", {"distinct": 9, "distinct_share": .001}, "person"),
    ("Kürzel", "VARCHAR", {"distinct": 3, "distinct_share": .001}, "person"),
    ("employee_id", "INTEGER", {"integer": True, "low": 1, "high": 9, "distinct": 9, "distinct_share": .01}, "id"),
    ("payment_method", "VARCHAR", {"distinct": 4, "distinct_share": .001, "looks": {"name": 1, "things": 1}}, "category"),
    ("is_new", "INTEGER", {"integer": True, "low": 0, "high": 1, "distinct": 2, "distinct_share": .001}, "flag"),
    ("Menge", "INTEGER", {"integer": True, "low": 0, "high": 90, "distinct": 60, "distinct_share": .01}, "count"),
    ("Betrag", "DOUBLE", {"integer": False, "low": 0, "high": 90, "distinct": 60, "distinct_share": .6}, "amount"),
    ("city", "VARCHAR", {"distinct": 60, "distinct_share": .001, "looks": {"first": .5}}, "category"),
])
def test_kinds(name, type, facts, kind):
    found, sure, why = kind_of(name, type, facts)
    assert found == kind and 0 < sure <= 1 and why in WHY
