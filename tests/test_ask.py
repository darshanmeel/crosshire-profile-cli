"""ask: what an agent reads. Short, complete, true, and no way out of the made rows."""
import json
import shlex

import duckdb
import pytest
import sample

from profiler.ask import as_text, ask
from profiler.facts import facts, faults, percent, spread_words

fixture, parametrize = pytest.fixture, pytest.mark.parametrize


def everything(profile, question):
    """All pages of an answer as one text."""
    first = ask(profile, question)
    return "\n".join([as_text(first)] + [as_text(ask(profile, f"{question} page {i}")) for i in range(2, first["pages"] + 1)])


QUESTIONS = ["help", "tables", "columns orders", "column orders.amount", "column customers.birth date", "column orders.channel",
             "relations", "relations orders", "rules", "rules orders", "rules orders.discount", "faults", "faults customers"]


@parametrize("profile", [sample.open_profile(), sample.closed_profile()], ids=["open", "closed"])
@parametrize("question", QUESTIONS)
def test_one_screen_and_json(profile, question):
    answer = ask(profile, question)
    json.dumps(answer, allow_nan=False)
    for page in range(1, answer["pages"] + 1):
        lines = as_text(ask(profile, f"{question} page {page}")).split("\n")
        assert len(lines) <= 40 and max(map(len, lines)) <= 160
    if answer["pages"] > 1:
        assert f"{question} page 2" in as_text(answer)            # says what was cut and how to get it


def test_every_part_of_the_profile_is_named():
    profile = sample.closed_profile()
    text = everything(profile, "rules")
    for part in ["amount = goods + shipping - discount", "orders.goods is the sum of order_lines.line_total", "running total of amount per customer_id",
                 "discount is 0 when channel is channel_1", "city decides country", "'Wien' -> 'AT'", "shipped_at is null when status is 'open', and only then",
                 "ordered_at <= shipped_at", "street and zip are null together", "0.9 % point to a row that is not there",
                 "orders.country is the country of its customers row", "customers.created_at <= orders.ordered_at", "sku decides price",
                 "the share of channel_2 in channel is 44 %, before 9 %", "discount depends on channel", "status is 'returned': channel is channel_1 69 %",
                 "goods and amount rise together", "line_no counts 1, 2, 3", "growth +194 % per year"]:
        assert part in text, part


def test_sql_of_a_rule_gives_the_share_of_the_profile():
    con = duckdb.connect()
    sample.tables(con)
    tried = 0
    for f in facts(sample.open_profile()):
        if f["tested"]:
            share, rows = con.execute(f["sql"]).fetchone()
            assert float(share) == pytest.approx(f["share"], abs=1e-6), f["text"]
            tried += 1
        elif f["sql"]:
            con.execute(f["sql"]).fetchall()
    assert tried >= 25


def test_hard_names_and_rare_rules():
    """Column names with quotes, dots, umlauts and reserved words, and the rules that the small shop does not have."""
    con = duckdb.connect()
    con.execute('''CREATE TABLE "my.order" AS SELECT i AS "select", i % 100 AS "größe ""x""", CASE WHEN i % 100 >= 75 THEN 0 ELSE 5 END AS "fee.net",
        CASE WHEN i % 2 = 0 THEN 'a''b' ELSE 'c' END AS method, (CASE WHEN i % 2 = 0 THEN 0.5 + 0.1 * (i % 100) ELSE 0 END)::DECIMAL(12,2) AS cost, i % 2 = 0 AS express,
        TIMESTAMP '2025-01-01' + to_hours(i) AS at FROM range(1000) t(i)''')
    column = lambda type_, **more: {"type": type_, "kind": "number", "nulls": 0, "distinct": 100, **more}
    x = 'größe "x"'
    profile = {"version": 1, "anonymized": False, "least": 20, "left_out": [], "between": [], "over_time": {}, "tables": {"my.order": {
        "rows": 1000, "keys": [["select"]], "columns": {"select": column("BIGINT"), x: column("BIGINT"), "fee.net": column("INTEGER"), "cost": column("DECIMAL(12,2)"),
            "method": column("VARCHAR", values=[["a'b", .5], ["c", .5]]), "express": column("BOOLEAN"), "at": column("TIMESTAMP")},
        "within": {"limits": [{"column": "fee.net", "is": 0, "when": x, "op": ">=", "value": 75, "share": 1.0, "rows": 250, "else": 0.0, "rows_else": 750}],
                   "sums_when": [{"column": "cost", "equals": [[0.5], [0.1, "*", x]], "when": "method", "at": 0, "share": 1.0, "rows": 500, "tolerance": 0.01}],
                   "sums": [{"column": "cost", "equals": [[0.5, "*", "express"], [0.1, "*", x, "*", "express"]], "share": 1.0, "rows": 1000, "tolerance": 0.01}],
                   "follows": [{"column": "select", "follows": "at", "share": 1.0, "rows": 999}],
                   "null_shares": [{"column": "cost", "when": "method", "strength": .1, "shares": [[0, 0, 500], [1, 0, 500]]}],
                   "categories_times": [{"category": "method", "time": "at", "strength": .3, "groups": [{"at": 0, "rows": 500, "hour": [1 / 12, 0] * 12, "weekday": [1 / 7] * 7, "month": [1 / 12] * 12}]}],
                   "order_when": [{"first": x, "op": "<=", "then": "select", "when": "method", "at": 0, "share": 1.0, "rows": 500, "else": .8}]}}}}
    found = facts(profile)
    assert len(found) == 8, [f["text"] for f in found]
    for f in found:
        got = con.execute(f["sql"]).fetchone()
        assert not f["tested"] or (float(got[0]), got[1]) == (f["share"], f["rows"]), f["text"]
    text = everything(profile, "rules")
    assert f"fee.net is 0 when {x} >= 75; on the other side it is 0 in 0 % of 750 rows" in text and f"cost = 0.5 + 0.1 * {x} (up to 0.01 apart) when method is 'a''b'" in text
    assert "8 rules" in ask(profile, 'rules "my.order"')["title"]
    assert ask(profile, 'column "my.order.fee.net"')["title"] == "my.order.fee.net"


def test_errors_are_one_sentence_with_a_next_step():
    profile = sample.closed_profile()
    for question, part in [("colums orders", "Ask one of"), ("columns ordrs", "orders"), ("column orders.amont", "amount"), ("column country", "customers.country, orders.country"),
                           ("rules page 9", "this answer has"), ("sql", "SELECT"), ("columns", "Name a table")]:
        with pytest.raises(ValueError, match=part) as e:
            ask(profile, question)
        assert "\n" not in str(e.value)


def test_percent_never_rounds_to_never_or_always():
    assert [percent(s) for s in (0, 1, .5, .00004, .99996, .0312)] == ["0 %", "100 %", "50 %", "0.004 %", "99.996 %", "3.1 %"]


@fixture
def some_rows(monkeypatch, tmp_path):
    """Stands in for make, so that only the door is tested."""
    def make(profile, rows, seed, clean=False):
        yield "orders", duckdb.sql("SELECT i AS id, 'x' || i AS name FROM range(100) t(i)").to_arrow_table().to_batches()[0]
    monkeypatch.setattr("profiler.make.make", make)
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))


def test_rows_and_sql(some_rows):
    profile = sample.closed_profile()
    answer = ask(profile, "rows orders 5")
    assert answer["data"][0] == ["id", "name"] and len(answer["data"]) == 6
    assert ask(profile, ["sql", "SELECT count(*) AS n FROM orders"])["data"] == [["n"], [100]]
    long = ask(profile, "sql SELECT * FROM orders")
    assert len(as_text(long).split("\n")) <= 40 and "Only the first" in as_text(long)
    with pytest.raises(ValueError, match="does not run"):
        ask(profile, "sql SELECT nothing FROM orders")


@parametrize("sql", ["SELECT * FROM read_text('/etc/hostname')", "SELECT * FROM '/etc/hostname'", "COPY orders TO '/tmp/out.csv'", "ATTACH '/tmp/x.duckdb'",
                                 "SET enable_external_access = true", "INSTALL httpfs", "SELECT * FROM 'https://example.org/x.csv'", "SELECT * FROM profile", "SELECT * FROM glob('/*')"])
def test_sql_cannot_leave(some_rows, sql):
    with pytest.raises(ValueError):
        ask(sample.closed_profile(), ["sql", sql])


def test_rows_from_an_open_profile_warn_and_are_not_kept(tmp_path, monkeypatch):
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    for question in ("rows orders", "sql SELECT 1"):
        assert as_text(ask(sample.open_profile(), question)).startswith("REAL VALUES INSIDE")
    assert not list(tmp_path.glob("profiler-made-*/*"))


def small_profile(rows, columns, within=(), anonymized=True, **more):
    """One table t, as short as a profile can be."""
    columns = {name: {"kind": "number", "nulls": 0, "distinct": 50, **x} for name, x in columns.items()}
    return {"version": 1, "anonymized": anonymized, "least": 20, "left_out": [], "tables": {"t": {"rows": rows, "keys": [], "columns": columns, "within": dict(within)}}} | more


@parametrize("question", QUESTIONS)
def test_an_open_profile_warns_in_every_answer(question):
    assert as_text(ask(sample.open_profile(), question)).startswith("REAL VALUES INSIDE")
    assert "REAL VALUES INSIDE" not in as_text(ask(sample.closed_profile(), question))


def test_a_question_in_one_pair_of_quotes_and_steps_to_paste():
    profile = sample.closed_profile()
    assert ask(profile, ["rules orders"]) == ask(profile, ["rules", "orders"]) == ask(profile, "rules orders")
    assert ask(profile, ["rules orders page 1"])["page"] == 1
    hard = small_profile(100, {"größe (m²)": {"type": "BIGINT"}})
    hard["tables"]['Tom\'s "big" list'] = hard["tables"].pop("t")
    for step in ask(hard, "tables")["next"][1:2] + ask(hard, ["columns", 'Tom\'s "big" list'])["next"]:
        assert ask(hard, shlex.split(step))["title"], step


def test_a_small_rest_gets_no_figure():
    def said(hidden, **more):
        x = {"type": "VARCHAR", "kind": "category", "values": [["DE", .6], ["AT", .4 - hidden]], "values_hidden": hidden, **more}
        return everything(small_profile(12_000, {"country": x}), "column t.country") + everything(small_profile(12_000, {"country": x}), "columns t")
    assert "a few others" in said(1 / 12_000) and "0.008" not in said(1 / 12_000)
    assert "a few others" in said(0, rest="few")
    assert "others" not in said(1.4e-17)
    assert "others 5 %" in said(.05)


def test_a_cut_end_is_said_beside_the_mean():
    cut = {"quantiles": [[0, 1], [.001, 1.1], [.05, 2], [.5, 10], [.95, 60], [.99, 90], [.999, 90], [1, 90]], "ends": [1, 90]}
    whole = {"quantiles": [[0, 1], [.001, 1.1], [.05, 2], [.5, 10], [.95, 60], [.99, 70], [.999, 85], [1, 90]], "ends": [1, 90]}
    assert "without the highest rows" in spread_words(cut) and "without" not in spread_words(whole)


def test_one_rule_once():
    """The same limit seen through two other dates, and a rule turned round, stand beside the strongest one."""
    column = lambda **x: {"type": "VARCHAR", "kind": "category", "values": [["a", .5], ["b", .5]], **x}
    time = {"type": "TIMESTAMP", "kind": "timestamp", "times": {"quantiles": [[0, "2025-01-01"], [1, "2025-12-31"]], "ends": ["2025-01-01", "2025-12-31"], "grain": "day"}}
    limit = lambda when, share: {"column": "fee", "is": 4.9, "when": when, "op": "<", "value": "2025-04-01", "share": share, "rows": 300, "else": 0, "rows_else": 700}
    rule = lambda a, b: {"column": a, "is": None, "place": 0, "when": b, "at": 0, "share": 1.0, "rows": 500}
    profile = small_profile(1000, {"fee": {"type": "DOUBLE"}, "ordered": time, "shipped": time, "paid": time, "x": column(), "y": column()},
                            {"limits": [limit("ordered", 1.0), limit("shipped", .97), limit("paid", .95)], "rules": [rule("x", "y"), rule("y", "x")]})
    assert len(facts(profile)) == 5
    answer = ask(profile, "rules t")
    assert len(answer["data"]) == 2 and "also seen in t.shipped, t.paid" in as_text(answer)
    assert len(ask(profile, "rules t.paid")["data"]) == 1        # asked for by name, it is there


def test_tables_begin_with_plain_facts():
    text = everything(sample.closed_profile(), "tables")
    for part in ("biggest groups: ", "status 'paid' ", "at the busiest 20 % of", "by ordered_at: "):
        assert part in text, part


def test_sql_of_rules_reads_texts_and_leaves_out_what_is_no_number():
    con = duckdb.connect()
    con.execute("""CREATE TABLE t AS SELECT CASE WHEN i % 4 = 0 THEN 'NaN'::DOUBLE ELSE 5 END AS temp, i % 2 = 0 AS yes,
        replace((i / 10)::DECIMAL(12,1)::VARCHAR, '.', ',') AS net, replace((i / 5)::DECIMAL(12,1)::VARCHAR, '.', ',') AS gross, strftime(DATE '2025-01-01' + i::INT, '%d.%m.%Y') AS day,
        strftime(DATE '2025-01-03' + i::INT, '%d.%m.%Y') AS due FROM range(1000) t(i)""")
    text = lambda **how: {"type": "VARCHAR", "read_as": {"share": 1.0, **how}}
    euro, day = text(**{"as": "number", "decimal": ",", "thousands": None}), text(**{"as": "date", "format": "%d.%m.%Y"})
    profile = small_profile(1000, {"temp": {"type": "DOUBLE", "numbers": {"not_finite": .25}}, "yes": {"type": "BOOLEAN", "kind": "flag", "values": [[True, .5], [False, .5]]}, "net": euro, "gross": euro, "day": day, "due": day},
                            {"rules": [{"column": "temp", "is": 5, "when": "yes", "at": 0, "share": 1.0, "rows": 250}],
                             "sums": [{"column": "gross", "equals": [[2, "*", "net"]], "share": 1.0, "rows": 1000, "tolerance": .01}],
                             "limits": [{"column": "yes", "is": True, "when": "net", "op": ">=", "value": 50, "share": .5, "rows": 500, "else": .5, "rows_else": 500}],
                             "order": [{"first": "day", "op": "<=", "then": "due", "share": 1.0, "rows": 1000, "grain": "day"}]})
    found = [f for f in facts(profile) if f["tested"]]
    assert len(found) == 4
    for f in found:
        assert con.execute(f["sql"]).fetchone() == (f["share"], f["rows"]), f["text"]


def test_one_cause_is_one_fault():
    profile = small_profile(1000, {c: {"type": "DOUBLE"} for c in "abcd"} | {"low": {"type": "DOUBLE", "nulls": .3, "numbers": {"outliers": {"high": .4}}}},
                            {"sums": [{"column": "a", "equals": [["b"], ["c"]], "share": .95, "rows": 1000}, {"column": "a", "equals": [["d"]], "share": .951, "rows": 1000}]})
    found = faults(profile)
    assert [f["column"] for f in found] == ["a", "low", "low"] and len(found[0]["also"]) == 1 and found[-1]["text"].startswith("far above")


def test_sql_names_the_rules_that_made_rows_break(monkeypatch, tmp_path):
    def make(profile, rows, seed, clean=False):
        yield "t", duckdb.sql("SELECT i AS a, i + (i % 2) AS b, i AS c FROM range(100) t(i)").to_arrow_table().to_batches()[0]
    monkeypatch.setattr("profiler.make.make", make)
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    profile = small_profile(100, {c: {"type": "BIGINT"} for c in "abc"}, {"sums": [{"column": x, "equals": [["a"]], "share": 1.0, "rows": 100} for x in "bc"]})
    answer = ask(profile, ["sql", "SELECT sum(a), sum(b) FROM t"])
    assert [r["text"] for r in answer["broken_rules"]] == ["b = a"] and "b = a (100 %, here 50 %)" in " ".join(as_text(answer).split())
    assert not ask(profile, ["sql", "SELECT sum(c) FROM t WHERE a > 3"])["broken_rules"]
