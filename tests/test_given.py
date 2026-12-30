"""copy --links: what is linked before is linked after, also inside other texts, and nothing real is left. All tables are invented."""
import contextlib
import hashlib
import io
import json
import re

import duckdb
import pytest
from pytest import fixture

from profiler import given, links
from profiler.__main__ import main
from profiler.profile import profile_sources

NAMES = ["orders_load", "orders", "ORDERS_LOAD_DAILY", "billing_load", "crmExport", "customer_0600_sync", "stock_0610_sync"]
REAL = "orders billing crm customer stock vulcan hartmann kowalczyk zephyr".split()
LINKS = {"groups": {"run": ["pipeline_runs.run_id", "steps.run_id", "queries.RUNS_IN_TAG"],
                    "query": ["queries.QUERY_ID", "reads.QUERY_ID", "steps.query_id"],
                    "session": ["queries.SESSION_ID", "sessions.session"],
                    "pipeline": ["pipeline_runs.pipeline", "steps.pipeline"],
                    "table": ["reads.TABLE_ID", "tables_now.id"], "table name": ["reads.TABLE_NAME", "tables_now.name"],
                    "user": ["queries.USER_NAME", "sessions.user_name"]},
         "inside": ["queries.QUERY_TAG", "queries.SQL_TEXT", "steps.path", "reads.OBJECTS", "pipeline_runs.started_steps"],
         "keep": ["steps.status", "steps.duration_ms", "sessions.client"],
         "words": ["adf", "factory", "https", "succeeded", "snowsql", "scheduled", "objectId", "objectName", "columns"]}


def source(folder):
    """Runs of pipelines; each run has steps, each step started one query, and the query names the run in its tag only."""
    con = duckdb.connect()
    con.execute("SET TimeZone = 'UTC'")
    pipeline = f"(['{"','".join(NAMES)}'])[1 + r % {len(NAMES)}]"
    run, query = "md5('run' || r)::UUID", "'01c' || left(md5('q' || i), 13) || '-0000-' || right(md5('q' || i), 4)"
    begin = "TIMESTAMP '2026-03-02 04:00:00' + INTERVAL (r * 7) HOUR"
    steps = f"(SELECT i, i // 3 AS r, {query} AS q, {pipeline.replace('r %', '(i // 3) %')} AS p FROM range(900) t(i))"
    for name, sql in {
        "pipeline_runs": f"SELECT {run} AS run_id, {pipeline} AS pipeline, 'scheduled__' || strftime({begin}, '%Y-%m-%dT%H:%M:%S+00:00') AS run_name, {begin} AS started, ({begin})::DATE AS loaded, "
                         f"MAP {{{pipeline}: {run}}} AS started_steps FROM range(300) t(r)",
        "steps": f"SELECT {run} AS run_id, p AS pipeline, q AS query_id, 'adf:vulcan-factory/' || p || '/step' || i % 3 AS path, CASE WHEN i % 11 = 0 THEN 'Failed' ELSE 'Succeeded' END AS status, "
                 f"{begin} + INTERVAL (i % 3 * 61) SECOND AS began, 1000 + i * 37 AS duration_ms FROM {steps}",
        "queries": f"SELECT q AS QUERY_ID, 9000000000000 + (i // 9) * 7919 AS SESSION_ID, (['HARTMANN', 'KOWALCZYK_ETL'])[1 + i // 9 % 2] AS USER_NAME, "
                   f"'ADF_vulcan_factory_' || p || '_step' || i % 3 || '_' || {run}::VARCHAR AS QUERY_TAG, to_json([{run}::VARCHAR])::VARCHAR AS RUNS_IN_TAG, "
                   f"'INSERT INTO ZEPHYR.' || upper(p) || ' SELECT * FROM STAGE_' || upper(p) || ' WHERE day = ''' || strftime({begin}, '%Y-%m-%d') || '''' AS SQL_TEXT, {begin} + INTERVAL (i % 3 * 61 + 2) SECOND AS START_TIME FROM {steps}",
        "reads": f"SELECT q AS QUERY_ID, 4711000 + i % 40 * 13 AS TABLE_ID, 'ZEPHYR.T_' || i % 40 AS TABLE_NAME, "
                 f"'[{{\"objectId\": ' || 4711000 + i % 40 * 13 || ', \"objectName\": \"ZEPHYR.T_' || i % 40 || '\", \"columns\": 3}}]' AS OBJECTS FROM {steps} WHERE i % 2 = 0",
        "sessions": "SELECT (9000000000000 + s * 7919)::VARCHAR AS session, (['hartmann', 'kowalczyk_etl'])[1 + s % 2] AS user_name, 'SnowSQL 1.2.32' AS client FROM range(100) t(s)",
        "tables_now": "SELECT (4711000 + k * 13)::DOUBLE AS id, 'ZEPHYR.T_' || k AS name FROM range(40) t(k)"}.items():
        con.execute(f"COPY ({sql}) TO '{folder}/{name}.parquet'")
    return con


@fixture(scope="module")
def pair(tmp_path_factory):
    folder = tmp_path_factory.mktemp("given")
    real, copy = folder / "real", folder / "copy"
    real.mkdir()
    con = source(real)
    (folder / "links.json").write_text(json.dumps(LINKS))
    code = main(["copy", str(real), "-o", str(copy), "--links", str(folder / "links.json")])
    for side, where in (("real", real), ("made", copy)):
        con.execute(f"CREATE SCHEMA {side}")
        for f in where.glob("*.parquet"):
            con.execute(f"CREATE VIEW {side}.{f.stem} AS FROM '{f}'")
    return con, code, copy


def both(pair, sql):
    out = []
    for side in ("real", "made"):
        pair[0].execute(f"USE {side}")
        out.append(pair[0].execute(sql).fetchall())
    return out


@pytest.mark.parametrize("sql", [
    "SELECT count(*), count(DISTINCT run_id) FROM steps JOIN pipeline_runs USING (run_id, pipeline)",
    "SELECT count(*) FROM steps s JOIN queries q ON s.query_id = q.QUERY_ID JOIN reads r ON r.QUERY_ID = q.QUERY_ID",
    "SELECT count(*) FROM steps s JOIN queries q ON s.query_id = q.QUERY_ID AND contains(q.QUERY_TAG, s.run_id::VARCHAR) AND contains(q.QUERY_TAG, s.pipeline)",
    "SELECT count(*) FROM pipeline_runs r JOIN queries q ON r.run_id::VARCHAR = json_extract_string(q.RUNS_IN_TAG, '$[0]')",
    "SELECT count(*) FROM pipeline_runs WHERE started_steps[pipeline] = run_id",
    "SELECT count(*) FROM steps WHERE starts_with(path, 'adf:') AND contains(path, '-factory/' || pipeline || '/')",
    "SELECT count(*) FROM queries q JOIN sessions s ON q.SESSION_ID::VARCHAR = s.session AND lower(q.USER_NAME) = s.user_name",
    "SELECT count(*) FROM reads r JOIN tables_now t ON r.TABLE_ID = t.id AND r.TABLE_NAME = t.name AND contains(r.OBJECTS, '\"objectId\": ' || t.id::BIGINT || ',') AND contains(r.OBJECTS, '\"' || t.name || '\"')",
    "SELECT count(DISTINCT QUERY_ID), count(DISTINCT SESSION_ID), count(DISTINCT USER_NAME), count(DISTINCT QUERY_TAG), count(DISTINCT SQL_TEXT) FROM queries",
    "SELECT list(json_extract(OBJECTS, '$[0].columns')) FROM reads"])
def test_links_stay_everywhere(pair, sql):
    real, made = both(pair, sql)
    assert real == made and real[0][0], sql


def test_all_times_move_by_the_same_weeks(pair):
    gaps = """SELECT epoch(q.START_TIME - s.began), epoch(s.began - r.started), date_diff('day', r.loaded, r.started), isodow(r.started), r.started::TIME, duration_ms, count(*)
              FROM steps s JOIN queries q ON s.query_id = q.QUERY_ID JOIN pipeline_runs r USING (run_id) GROUP BY ALL ORDER BY ALL"""
    real, made = both(pair, gaps)
    assert real == made
    [(first,)], [(moved,)] = both(pair, "SELECT min(started) FROM pipeline_runs")
    assert first != moved and (moved - first).days % 7 == 0
    # the date inside a name and inside a statement moves too
    for sql in ("SELECT count(*) FROM pipeline_runs WHERE split_part(run_name, '__', 2) = strftime(started, '%Y-%m-%dT%H:%M:%S+00:00')",
                "SELECT count(*) FROM queries WHERE contains(SQL_TEXT, '''' || strftime(START_TIME, '%Y-%m-%d') || '''')"):
        real, made = both(pair, sql)
        assert real == made and real[0][0], sql


def test_names_share_their_words(pair):
    _, made = both(pair, "SELECT DISTINCT pipeline FROM pipeline_runs")
    names = {n for n, in made}
    assert len(names) == len(NAMES)
    alone = next(n for n in names if "_" not in n and n.islower())
    load = [n for n in names if n.lower().split("_")[0] == alone]
    assert sorted(n.count("_") for n in load) == [0, 1, 2]                      # orders, orders_load, ORDERS_LOAD_DAILY
    assert len({n.lower().split("_")[1] for n in load if "_" in n}) == 1
    assert sum(bool(re.search(r"\d{4}", n)) for n in names) == 2


def test_words_of_the_systems_stay(pair):
    real, made = both(pair, "SELECT status, count(*) FROM steps GROUP BY 1 ORDER BY 1")
    assert real == made
    assert both(pair, "SELECT DISTINCT client FROM sessions")[1] == [("SnowSQL 1.2.32",)]
    assert all(re.match(r"INSERT INTO \w+\.\w+ SELECT \* FROM \w+ WHERE day = '", s) for s, in both(pair, "SELECT SQL_TEXT FROM queries")[1])


def test_no_real_value_is_found_in_the_whole_output(pair):
    con, code, copy = pair
    con.execute("USE made")
    everything = "\n".join(str(row) for f in copy.glob("*.parquet") for row in con.execute(f"FROM '{f}'").fetchall()).lower()
    assert not [w for w in REAL if w in everything]
    con.execute("USE real")
    ids = [str(v).lower() for sql in ("SELECT run_id FROM pipeline_runs", "SELECT QUERY_ID FROM queries", "SELECT DISTINCT SESSION_ID FROM queries", "SELECT DISTINCT TABLE_ID FROM reads") for v, in con.execute(sql).fetchall()]
    assert len(ids) > 1000 and sum(v in everything for v in ids) <= 1           # 40 numbers of tables among a million can meet
    label = (copy / "LABEL.txt").read_text()
    assert code == 0 and label.startswith("ANONYMISED AND CHECKED") and "one row for each real row" in label and "What: copy" in label


def test_a_linked_number_in_a_list_gets_its_code_at_once():
    """Nothing gave this number a code before: the list may stand in the first table."""
    con = duckdb.connect()
    con.execute("CREATE TABLE t AS SELECT 10443684 AS id")
    job = {"given": {"groups": {"table": [("t", "id")]}, "words": {"rows", "objectid"}, "in_texts": {"rows", "objectid"}, "cuts": {}, "said": set(), "names": set()}, "side": con, "views": {"t": "t"}, "secret": b"s" * 32}
    given.begin(job, 21)
    text = '[{"objectId": 10443684, "rows": 443}]'
    [new] = given.new_texts(job, [text])
    assert new != text and new.endswith('"rows": 443}]') and given.new_texts(job, ["10443684"])[0] in new


def test_an_id_that_stays_is_found(pair):
    con, _, copy = pair
    real, made = ({t: f"{side}.{t}" for t in ("queries", "steps")} for side in ("real", "made"))
    file = {"groups": {"query": [("queries", "QUERY_ID"), ("steps", "query_id")]}, "inside": [("queries", "QUERY_TAG")], "keep": [], "words": set()}
    assert not given.ids_again(con, real, made, file)
    con.execute("CREATE OR REPLACE VIEW made.leak AS SELECT * REPLACE ('see ' || (SELECT min(query_id) FROM real.steps) AS path) FROM made.steps")
    assert [x["where"] for x in given.ids_again(con, real, made | {"steps": "made.leak"}, file)] == ["steps.path"]


def test_without_the_option_the_copy_is_the_one_of_before(tmp_path, monkeypatch):
    """The checksum was taken from the version before --links, with the same secret text."""
    (tmp_path / "real").mkdir()
    con = source(tmp_path / "real")
    monkeypatch.setenv("GIVEN_TEST_SALT", "a salt only for these tests")
    main(["copy", str(tmp_path / "real"), "-o", str(tmp_path / "copy"), "--salt-from", "GIVEN_TEST_SALT"])
    con.execute("SET TimeZone = 'UTC'")
    rows = "".join(repr(con.execute(f"FROM '{f}'").fetchall()) for f in sorted((tmp_path / "copy").glob("*.parquet")))
    assert hashlib.sha256(rows.encode()).hexdigest().startswith("e277aeebb0e3952d4c5d")


def test_only_named_words_are_explained():
    con = duckdb.connect()
    con.execute("CREATE TABLE a AS SELECT unnest(['TRUNCATE_TABLE', 'run_2026-03-02T04:00', 'run_2026-03-09T04:00', 'run_2026-03-16T04:00']) AS x; CREATE TABLE b AS SELECT unnest(['TRUNCATE_TABLE', 'Vulcan load', '4711']) AS x")
    assert given.explained(con, "a", "a", "x", {"truncate", "table", "run"})
    assert not given.explained(con, "a", "a", "x", {"truncate", "table"})                              # run is not named
    assert not given.explained(con, "b", "b", "x", {"truncate", "table", "load"}) and not given.explained(con, "b", "b", "x", {"truncate", "table", "load", "vulcan"})
    con.execute("CREATE TABLE c AS SELECT 'run_' || (DATE '2026-01-01' + (i * i)::INT)::VARCHAR AS x FROM range(60) t(i)")
    assert not given.explained(con, "c", "c", "x", {"run"})                                            # no plan: the times were not moved


def test_a_lost_link_is_told():
    con = duckdb.connect()
    con.execute("CREATE TABLE a AS SELECT i AS k FROM range(5) t(i); CREATE TABLE b AS SELECT i::VARCHAR AS k FROM range(5) t(i); CREATE TABLE c AS SELECT 'x' || i AS k FROM range(5) t(i)")
    file = {"groups": {"k": [("a", "k"), ("b", "k")]}}
    assert given.matches(con, {"a": "a", "b": "b"}, file)["k", "a.k", "b.k"] == (5, 5)
    assert given.matches(con, {"a": "a", "b": "c"}, file)["k", "a.k", "b.k"] == (0, 0)


@pytest.mark.parametrize("file, says", [
    ({"groups": {"q": ["steps.nothing"]}}, "no column steps.nothing"), ({"group": {}}, "groups"), ({"groups": {"q": ["steps.status"]}, "keep": ["steps.status"]}, "another list"),
    ({"groups": {"q": ["steps.began"]}}, "Times need no link"), ({"groups": {"q": "steps.run_id"}}, "lists")])
def test_a_wrong_file_is_refused(tmp_path, file, says):
    con = source(tmp_path)
    (tmp_path / "links.json").write_text(json.dumps(file))
    with pytest.raises(given.LinksError, match=says):
        given.read_links(con, {"steps": f"'{tmp_path}/steps.parquet'"}, tmp_path / "links.json")


def test_different_pieces_stay_different():
    """All short numbers, hashes and words: nobody takes the place of another, and equal ones are equal in every text."""
    con = duckdb.connect()
    job = {"given": {"groups": {}, "words": {"adf"}, "in_texts": {"adf"}, "cuts": {}}, "side": con, "views": {}, "secret": b"s" * 32}
    given.begin(job, 21)
    for some in ([str(i) for i in range(10_000)], [f"{i:04d}" for i in range(10_000)], [f"{i:04x}" for i in range(65_536)], [f"step{i}" for i in range(500)], [f"a{i}b{i}c{i}" for i in range(500)],
                 [f"{a}{b}" for a in ("Order", "order", "ORDER", "Bill") for b in ("Load", "Day", "s", "1")], ["7" * 70, "7" * 69 + "8"], ["20261106", "20261107", "20261399", "20261106040000", "20261106990000"]):
        new = given.new_texts(job, some)
        assert len(set(new)) == len(set(some)) and [len(x) for x in new if x.isdecimal()] == [len(x) for x in some if x.isdecimal()]
        assert given.new_texts(job, [f"adf:{x}/{x}" for x in some[:50]]) == [f"adf:{x}/{x}" for x in new[:50]]
    assert given.new_texts(job, ["2026-11-06T04:00:00+00:00", "x_2026-11-06", "20261106T040000Z", "at 04:15"])[0] == "2026-11-27T04:00:00+00:00"
    ids = ["fd9ee870-c746-44d2-9112-4d48f44e753a", "FD9EE870-C746-44D2-9112-4D48F44E753A", "fd9ee870c74644d291124d48f44e753a"]
    low, high, plain = given.new_texts(job, ids)
    assert low == high.lower() and low.replace("-", "") == plain and low != ids[0]


# --- the fault: keys of types that cannot be converted into each other ---

UUID = "md5('x' || {})::UUID"


@pytest.mark.parametrize("runs, queries, unlinked", [
    (f"SELECT {UUID.format('i')} AS run_id, i * 3 AS n FROM range(300) t(i)",
     f"SELECT i AS id, CASE WHEN i % 9 = 0 THEN 'by hand' ELSE {UUID.format('i % 300')}::VARCHAR END AS run_id, i % 7 AS k FROM range(900) t(i)", True),
    (f"SELECT {UUID.format('i // 4')} AS run_id, 'step ' || i % 4 AS step, i * 3 AS n FROM range(300) t(i)",
     f"SELECT i AS id, CASE WHEN i % 9 = 0 THEN 'by hand' ELSE {UUID.format('i % 300 // 4')}::VARCHAR END AS run_id, 'step ' || i % 4 AS step, i % 7 AS k FROM range(900) t(i)", False),
    ("SELECT 'r' || i // 4 AS run, TIMESTAMP '2026-01-01' + INTERVAL (i % 4) HOUR AS began FROM range(400) t(i)",
     "SELECT 'r' || i // 4 AS run, 'it began late, because run ' || i || ' was slow and had to wait for a long time' AS began, i AS k FROM range(400) t(i)", False)])
def test_keys_that_cannot_be_converted_stop_nothing(runs, queries, unlinked):
    con = duckdb.connect()
    con.execute(f"CREATE TABLE runs AS {runs}; CREATE TABLE queries AS {queries}")
    views = {"runs": "runs", "queries": "queries"}
    profile = profile_sources(con, views, {"anonymize": True})
    assert not profile["between"]
    assert bool(profile["unlinked"]) == unlinked


def test_texts_that_are_all_uuids_are_still_linked():
    con = duckdb.connect()
    con.execute(f"CREATE TABLE runs AS SELECT {UUID.format('i')} AS run_id, i * 3 AS n FROM range(300) t(i); CREATE TABLE queries AS SELECT i AS id, {UUID.format('i % 300')}::VARCHAR AS run_id FROM range(900) t(i)")
    profile = profile_sources(con, {"runs": "runs", "queries": "queries"}, {})
    assert [(b["from"], b["to"]) for b in profile["between"]] == [(["queries", "run_id"], ["runs", "run_id"])]
    assert links.converts(con, {"runs": "runs", "queries": "queries"}, profile["tables"], "queries", ["run_id"], "runs", ["run_id"])


# --- edge cases ---

def run_copy(folder, tables, file, *more):
    """(exit code, what the command said, connection with the schemas real and made)"""
    real, con = folder / "real", duckdb.connect()
    real.mkdir()
    for t, sql in tables.items():
        con.execute(f"COPY ({sql}) TO '{real}/{t}.parquet'")
    (folder / "links.json").write_text(json.dumps(file))
    said = io.StringIO()
    with contextlib.redirect_stdout(said):
        code = main(["copy", str(real), "-o", str(folder / "copy"), "--links", str(folder / "links.json"), *more])
    for side, where in (("real", real), ("made", folder / "copy")):
        con.execute(f"CREATE SCHEMA {side}")
        for t in tables:
            con.execute(f"CREATE VIEW {side}.{t} AS FROM '{where}/{t}.parquet'")
    return code, said.getvalue(), con


def test_sql_words_and_column_names_do_not_save_a_user(tmp_path):
    """Max and Grant are first names, and Berlin does not stay because a column is called customer_berlin."""
    user = "(['MAX', 'GRANT', 'max.kowalczyk', 'grant.hartmann', 'berlin_sync'])[1 + i % 5]"
    code, _, con = run_copy(tmp_path, {
        "q": f"SELECT i AS id, {user} AS USER_NAME, 'SELECT max(x) FROM t' || i % 7 || ' LIMIT 5 -- by ' || {user} AS SQL_TEXT, i AS customer_berlin FROM range(400) t(i)",
        "u": f"SELECT i AS nr, {user} AS login FROM range(5) t(i)"}, {"groups": {"user": ["q.USER_NAME", "u.login"]}, "inside": ["q.SQL_TEXT"], "keep": ["q.customer_berlin"]})
    names = " ".join(v for v, in con.execute("SELECT login FROM made.u").fetchall()).lower()
    texts = " ".join(v for v, in con.execute("SELECT SQL_TEXT FROM made.q").fetchall()).lower()
    assert code == 0 and not [w for w in ("max", "grant", "berlin", "kowalczyk") if re.search(rf"\b{w}\b|{w}_", names + " " + texts)]
    assert texts.startswith("select ") and " limit " in texts                   # words that are no part of a name still stay where SQL stands
    assert con.execute("SELECT bool_and(ends_with(SQL_TEXT, ' by ' || USER_NAME)) FROM made.q").fetchone()[0]


@pytest.mark.parametrize("type_", ["JSON", "VARCHAR", "MAP"])
def test_names_and_numbers_in_nested_columns_go(tmp_path, type_):
    tag = "to_json({'employee_no': 4710000 + i, 'Hartmann GmbH': i % 9, 'nr': 7, 'tries': 3})"
    tag = "MAP {'employee_no': 4710000 + i, 'Hartmann GmbH': i % 9}" if type_ == "MAP" else f"{tag}::{type_}"
    # 300 new numbers of seven digits meet one of the 300 real ones by chance in about 1 of 100 copies, and the check then says so: three such copies in a row are a fault
    for n in range(3):
        (tmp_path / str(n)).mkdir()
        code, _, con = run_copy(tmp_path / str(n), {"q": f"SELECT 'k' || i AS k, {tag} AS tag FROM range(300) t(i)", "c": "SELECT i AS nr, (['Hartmann GmbH', 'Kowalczyk AG', 'Vulcan Ltd'])[1 + i % 3] AS customer FROM range(300) t(i)"},
                                {"groups": {"k": ["q.k"]}, "inside": ["q.tag"], "keep": ["c.nr"]})
        if code == 0:
            break
    made = [json.loads(v) for v, in con.execute("SELECT tag::VARCHAR FROM made.q").fetchall()]
    whole = json.dumps(made).lower()
    assert code == 0 and "hartmann" not in whole and "employee" not in whole
    assert len({4710000 + i for i in range(300)} & {v for x in made for v in x.values()}) <= 2
    assert type_ == "MAP" or all(x["nr"] == 7 and 3 in x.values() for x in made)          # the name of a column and small numbers stay


def test_the_check_reads_nested_columns():
    """A name that stays in a JSON column is found, whatever the copy did."""
    from profiler.label import label_rows
    con = duckdb.connect()
    con.execute("""CREATE TABLE c AS SELECT i AS nr, (['Hartmann GmbH', 'Kowalczyk AG'])[1 + i % 2] AS customer, to_json({'Hartmann GmbH': i % 9}) AS tag FROM range(300) t(i);
                   CREATE TABLE d AS SELECT nr, 'Brelan ' || nr % 2 AS customer, tag FROM c""")
    profile = profile_sources(con, {"c": "c"}, {})
    file = {"groups": {}, "inside": [("c", "tag")], "keep": [("c", "nr")], "said": set(), "words": {"nr"}}
    assert "c.tag" in [f["where"] for f in label_rows(con, {"c": "d"}, "copy", {"c": "c"}, profile, ["c.nr"], file)["found"]]


@pytest.mark.parametrize("text", ["'https://adf.example/x?run=%2Fsubscriptions%2F' || id || '%2Fpipeline%2F' || p", r"'started:\n' || p || '\n' || id", "'task/' || left(id, 8) || '-0001-' || p", r"'C:\new\' || p || '\' || id"])
def test_an_id_is_found_whatever_touches_it(tmp_path, text):
    rows = "(SELECT i, md5('x' || i)::UUID::VARCHAR AS id, 'n_' || (['orders', 'freight', 'billing'])[1 + i % 3] AS p FROM range(300) t(i))"
    code, said, con = run_copy(tmp_path, {"r": f"SELECT id, left(id, 8) AS short, p FROM {rows}", "e": f"SELECT i % 50 AS nr, id AS run, {text} AS message FROM {rows}"},
                               {"groups": {"run": ["r.id", "e.run"], "pipeline": ["r.p"], **({"short": ["r.short"]} if "left" in text else {})}, "inside": ["e.message"], "keep": ["e.nr"]})
    found = f"SELECT count(*) FROM {{0}}.e JOIN {{0}}.r r ON e.run = r.id AND contains(e.message, r.p) AND contains(e.message, {'r.short' if 'left' in text else 'r.id'})"
    assert con.execute(found.format("real")).fetchone() == con.execute(found.format("made")).fetchone() == (300,)
    assert code == 0 and "all as before" in said and "NOT as before" not in said


def test_links_into_texts_are_counted(tmp_path, monkeypatch):
    """A fault of the cutting shows in the first run: here it cuts nothing out of the texts."""
    tables = {"r": "SELECT md5('x' || i)::UUID AS id, i % 50 AS nr FROM range(300) t(i)", "e": "SELECT 'see ' || md5('x' || i)::UUID AS message, i % 50 AS nr, TIMESTAMP '2026-01-01' + INTERVAL (i) MINUTE AS at FROM range(300) t(i)"}
    file = {"groups": {"run": ["r.id"]}, "inside": ["e.message"], "keep": ["r.nr", "e.nr"], "words": ["see"]}
    code, said, con = run_copy(tmp_path, tables, file)
    assert code == 0 and "300 rows" in said
    real, made = ({t: f"{side}.{t}" for t in tables} for side in ("real", "made"))
    read = given.read_links(con, real, tmp_path / "links.json")
    assert given.in_texts(con, real, read) == given.in_texts(con, made, read) == {("run", "e.message"): (300, 300)}
    monkeypatch.setattr(given, "ROWS", 100)
    some = given.in_texts(con, real, read)
    assert some == given.in_texts(con, made, read) and 20 < some["run", "e.message"][1] < 200                # the same rows on both sides
    con.execute("CREATE OR REPLACE VIEW made.e AS SELECT * REPLACE ('see ' || uuid() AS message) FROM real.e")
    assert given.in_texts(con, made, read) == {("run", "e.message"): (0, 0)}


def test_a_group_that_shares_nothing_is_said(tmp_path):
    _, said, _ = run_copy(tmp_path, {"a": "SELECT 'x' || i AS p FROM range(50) t(i)", "b": "SELECT 'y' || i AS p FROM range(50) t(i)"}, {"groups": {"wrong": ["a.p", "b.p"]}})
    assert "no value is shared" in said and "all as before" not in said


def test_check_compares_the_links_again(tmp_path):
    tables = {t: f"SELECT 'load_' || md5('x' || i) AS p, i % 50 AS nr FROM range(300) t(i)" for t in "ab"}
    code, _, con = run_copy(tmp_path, tables, {"groups": {"p": ["a.p", "b.p"]}, "keep": ["a.nr", "b.nr"]})
    again = ["check", str(tmp_path / "copy"), "--copy", "--source", str(tmp_path / "real"), "--links", str(tmp_path / "links.json")]
    assert code == 0 and main(again) == 0
    con.execute(f"COPY (SELECT 'other_' || md5('z' || i) AS p, i % 50 AS nr FROM range(300) t(i)) TO '{tmp_path}/copy/b.parquet'")
    assert main(again) == 3


def test_a_name_in_capitals_finds_the_one_in_camel_case(tmp_path):
    name = "(['ordersLoad', 'billingLoad', 'stock'])[1 + i % 3]"
    code, said, con = run_copy(tmp_path, {"a": f"SELECT {name} AS p, i % 50 AS nr FROM range(300) t(i)", "b": f"SELECT upper({name}) AS p, i AS seconds FROM range(3) t(i)"}, {"groups": {"p": ["a.p", "b.p"]}, "keep": ["a.nr", "b.seconds"]})
    assert "all as before" in said and con.execute("SELECT count(*) FROM made.a JOIN made.b ON lower(a.p) = lower(b.p)").fetchone() == (300,)


def test_a_kept_row_number_is_no_finding_but_a_kept_mail_is(tmp_path):
    """A script has to tell what was wanted from what was found."""
    for mail, wanted in (("", 0), (", 'person' || i || '@vulcan.test' AS mail", 3)):
        (folder := tmp_path / str(wanted)).mkdir()
        tables = {"a": f"SELECT i AS nr, 'load_' || md5('x' || i) AS id{mail} FROM range(300) t(i)", "b": "SELECT 'load_' || md5('x' || i) AS id FROM range(300) t(i)"}
        code, said, _ = run_copy(folder, tables, {"groups": {"id": ["a.id", "b.id"]}, "keep": ["a.nr"] + ["a.mail"] * bool(mail)})
        assert code == wanted and "Kept on your word, with real values that the check would name: a.nr (300)" in said
        assert "a.nr: 300 found again" not in said and ("a.mail: 300 found again" in said) == bool(mail)
        assert mail or "no real value found again, except in columns kept on your word" in said


@pytest.mark.parametrize("column", ["created_by", "assignee", "operator", "rep", "x"])
def test_a_name_in_a_statement_is_no_keyword(tmp_path, column):
    """In quotes and in a comment also when no column says that these are names."""
    user = "(['MAX', 'GRANT', 'Call', 'Merge'])[1 + i % 4]"
    text = f"'SELECT max(day) FROM t WHERE clerk = ''' || {user} || ''' AND b = ''it''''s ' || {user} || ''' /* for ' || {user} || ' */'"
    code, _, con = run_copy(tmp_path, {"r": f"SELECT 'r' || (7000 + i) AS id, {user} AS {column} FROM range(400) t(i)", "q": f"SELECT 'r' || (7000 + i) AS run, {text} AS body, 'done by ' || {user} AS message FROM range(400) t(i)"},
                            {"groups": {"run": ["r.id", "q.run"]}, "inside": ["q.body", "q.message"]})
    texts = [" ".join(row) for row in con.execute("SELECT body, message FROM made.q").fetchall()]
    assert code == 0 and not [w for x in texts for w in re.findall(r"[^\W_]+", x.replace("max(", "").lower()) if w in ("max", "grant", "call", "merge")]
    assert column == "x" or all("max(" not in x for x in texts)          # a name somewhere: then the word goes everywhere
    assert all(x.startswith("SELECT ") and " FROM " in x and " WHERE " in x for x in texts)


@pytest.mark.parametrize("text, stays, goes", [
    (r"SELECT 1 WHERE a = 'O\'Neil' AND b = 'GRANT' AND c = 'CALL'", "SELECT WHERE", "GRANT CALL"), ("-- by GRANT\nwith x as (select 1) select max(1)", "with select max", "GRANT"),
    ('GRANT ROLE a TO USER "CALL"', "GRANT ROLE TO USER", "CALL"), ("CREATE PROCEDURE p() AS $$ select 'GRANT' $$", "CREATE PROCEDURE AS select", "GRANT"), ("Update failed, ask Grant", "", "Update Grant"),
    ('{"user": "CALL", "sql": "SELECT max(1) FROM t WHERE u = \'GRANT\'"}', "SELECT max FROM WHERE user", "CALL GRANT")])
def test_the_place_decides_about_a_keyword(text, stays, goes):
    con = duckdb.connect()
    job = {"given": {"groups": {}, "words": given.SQL, "in_texts": given.IN_TEXTS, "said": set(), "names": set(), "cuts": {}}, "side": con, "views": {}, "secret": b"s" * 32}
    given.begin(job, 21)
    [new] = given.new_texts(job, [text])
    words = re.findall(r"[^\W_]+", new)
    assert set(stays.split()) <= set(words) and not set(goes.lower().split()) & {w.lower() for w in words if w not in stays.split()}, new


@pytest.mark.parametrize("type_, size", [("DOUBLE", 1), ("DECIMAL(13,3)", 1), ("BIGINT", 1000), ("BIGINT", 1_000_000), ("INTEGER", 1), ("DOUBLE", 1 / 60), ("DOUBLE", 1 / 86400)])
def test_a_time_in_a_number_moves_whatever_it_is_called(tmp_path, type_, size):
    time = "TIMESTAMP '2026-03-02 08:00:00' + INTERVAL (i * 1861) SECOND"
    code, said, con = run_copy(tmp_path, {"a": f"SELECT 'r' || (7000 + i) AS run, {time} AS started, CASE WHEN i % 9 > 0 THEN (epoch({time}) * {size} + {.125 if size == 1 and type_ != 'INTEGER' else 0})::{type_} END AS val FROM range(400) t(i)"}, {"groups": {"run": ["a.run"]}})
    gap = f"SELECT min(val / {size} - epoch(started)), max(val / {size} - epoch(started)), count(val), min(val) FROM {{}}.a"
    real, made = (con.execute(gap.format(side)).fetchone() for side in ("real", "made"))
    assert code == 0 and [float(x) for x in real[:3]] == pytest.approx([float(x) for x in made[:3]]) and real[3] != made[3], said
    assert "move like the dates: a.val" in said and "Real numbers stay in" not in said


def test_numbers_that_may_be_times_need_a_decision(tmp_path):
    """No time stands beside them, so nothing tells whether they are times."""
    tables = {"a": "SELECT 'r' || (7000 + i) AS run, (1772438400 + i * 1861 + .25)::DOUBLE AS val FROM range(400) t(i)"}
    code, said, con = run_copy(tmp_path, tables, {"groups": {"run": ["a.run"]}})
    assert code == 4 and "a.val" in said and "look like times since 1970" in said and "AND CHECKED" not in said
    (tmp_path / "kept").mkdir()
    code, said, _ = run_copy(tmp_path / "kept", tables, {"groups": {"run": ["a.run"]}, "keep": ["a.val"]})
    assert code == 0


def test_the_check_finds_times_that_did_not_move(tmp_path):
    time = "TIMESTAMP '2026-03-02 08:00:00' + INTERVAL (i * 1861) SECOND"
    code, _, con = run_copy(tmp_path, {"a": f"SELECT i + 5 AS nr, {time} AS started, epoch({time}) + .5 AS val FROM range(400) t(i)"}, {"groups": {}, "keep": ["a.nr"]})
    again = ["check", str(tmp_path / "copy"), "--copy", "--source", str(tmp_path / "real"), "--links", str(tmp_path / "links.json")]
    assert code == 0 and main(again) == 0
    con.execute(f"COPY (SELECT m.nr, m.started, r.val FROM (FROM '{tmp_path}/copy/a.parquet') m JOIN real.a r USING (nr)) TO '{tmp_path}/copy/b.parquet'")
    (tmp_path / "copy/b.parquet").rename(tmp_path / "copy/a.parquet")
    assert main(again) == 4


@pytest.mark.parametrize("one, two", [("'h' || i || 'e6v' || i % 7 || 'w2'", "upper(x)"), ("'Abba' || (i + 3000) || 'c'", "lower(x)"), ("'VOSTRUPLOAD_' || (5000 + i)", "replace(x, 'VOSTRUPLOAD', 'vostrupLoad')"),
                                      ("'Müllen_' || (5000 + i)", "replace(x, 'ü', '%C3%BC')"), ("'Müllen_' || (5000 + i)", r"'{\"job\": \"' || replace(x, 'ü', '\u00fc') || '\"}'"), ("'Müllen_' || (5000 + i)", r"'job ' || replace(x, 'ü', '\u00fc')")])
def test_the_same_id_in_another_spelling_stays_the_same(tmp_path, one, two):
    code, said, _ = run_copy(tmp_path, {"a": f"SELECT {one} AS x, i % 50 AS nr FROM range(300) t(i)", "b": f"SELECT {two} AS message, i % 50 AS nr FROM (SELECT i, {one} AS x FROM range(300) t(i))"},
                             {"groups": {"x": ["a.x"]}, "inside": ["b.message"], "keep": ["a.nr", "b.nr"]})
    assert code == 0 and "300 rows of the texts hold a value, all as before" in said, said


def test_dates_in_other_forms_move_or_are_named(tmp_path):
    day = "(DATE '2026-03-02' + (i % 90)::INT)"
    code, said, con = run_copy(tmp_path, {"a": f"SELECT {day} AS day, 'x/year=' || strftime({day}, '%Y/month=%m/day=%d') || '/f' AS path, 'at ' || strftime({day}, '%d.%m.%Y') AS note, strftime({day}, '%m/%d/%Y') || ' x' AS us FROM range(300) t(i)"},
                               {"groups": {}, "inside": ["a.path", "a.note", "a.us"]})
    assert con.execute("SELECT count(*) FROM made.a WHERE contains(path, strftime(day, 'year=%Y/month=%m/day=%d')) AND contains(note, strftime(day, '%d.%m.%Y'))").fetchone() == (300,)
    assert "do not move" in said and "a.us (300 texts)" in said and "a.note" not in said.split("do not move")[1].split("\n")[0]


def test_a_uuid_beside_its_text_in_capitals(tmp_path):
    tables = {"a": "SELECT md5('x' || i)::UUID AS u, i % 50 AS nr FROM range(300) t(i)", "b": "SELECT upper((md5('x' || i % 300)::UUID)::VARCHAR) AS u, i % 40 AS k FROM range(900) t(i)"}
    code, said, con = run_copy(tmp_path, tables, {"groups": {"u": ["a.u", "b.u"]}, "keep": ["a.nr", "b.k"]})
    assert code == 0 and "900 rows find each other" in said and "all as before" in said
    assert main(["copy", str(tmp_path / "real"), "-o", str(tmp_path / "plain")]) == 0
    assert con.execute(f"SELECT count(*) FROM '{tmp_path}/plain/a.parquet' a JOIN '{tmp_path}/plain/b.parquet' b ON a.u::VARCHAR = lower(b.u)").fetchone() == (900,)
