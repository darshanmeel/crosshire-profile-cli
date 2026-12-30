"""One row for one row: joins stay, no person, key or rare value comes back, dates keep their gaps."""
import datetime

import duckdb
import numpy as np
import pyarrow as pa
import pytest
import sample
from pytest import fixture

from profiler import anonymize as a

parametrize = pytest.mark.parametrize
SALT = "a salt only for these tests"
LINKS = {"found": 1.0, "orphans": 0.0, "nulls": 0.0, "rows": 100, "per_parent": None}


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


def filled(con, profile):
    """The categories with their values, as an open profile lists them."""
    for t, table in profile["tables"].items():
        n = con.execute(f"SELECT count(*) FROM {sample.q(t)}").fetchone()[0]
        for c, x in table["columns"].items():
            if x["kind"] == "category":
                x["values"] = [[v, k / n] for v, k in con.execute(f"SELECT {sample.q(c)}, count(*) FROM {sample.q(t)} WHERE {sample.q(c)} IS NOT NULL GROUP BY 1 ORDER BY 2 DESC, 1").fetchall()]
        table["rows"] = n
    return profile


def small(kinds, rows, between=(), keys=None, extra=None):
    """An open profile with just what the copy reads."""
    return {"anonymized": False, "least": 20, "between": list(between), "tables": {t: {"rows": rows, "keys": [[k] for k in (keys or {}).get(t, [])], "columns": {
        c: {"kind": k, "distinct_share": 1.0 if k in ("key", "mail", "person") else .1, "nulls": 0.0} | (extra or {}).get(c, {}) for c, k in cols.items()}} for t, cols in kinds.items()}}


@fixture(scope="module")
def pair():
    con = duckdb.connect()
    views = sample.tables(con)
    profile = sample.open_profile()
    return con, load(a.anonymize(con, views, profile, SALT, exact=True)), profile


def both(pair, sql):
    return [con.execute(sql).fetchall() for con in pair[:2]]


def test_joins_nulls_sums_and_gaps_stay(pair):
    for sql in ("SELECT count(*), count(c.id), count(customer_id), sum((created_at <= ordered_at)::INT) FROM orders LEFT JOIN customers c ON c.id = customer_id",
                "SELECT count(*), count(l.order_id) FROM returns LEFT JOIN order_lines l USING (order_id, line_no)",
                "SELECT count(*), count(p.sku) FROM order_lines LEFT JOIN products p USING (sku)",
                "SELECT count(*) - count(DISTINCT orders), count(DISTINCT order_id), sum(amount), max(epoch(shipped_at - ordered_at)) FROM orders",
                "SELECT count(DISTINCT id), count(phone), count(street), count(zip), count(*) FILTER (trim(note) = '') FROM customers",
                "SELECT isodow(ordered_at) d, count(*) FROM orders GROUP BY 1 ORDER BY 1",
                "SELECT status, channel, count(*) FROM orders GROUP BY ALL ORDER BY ALL",
                "SELECT country, count(*) FROM customers GROUP BY 1 HAVING count(*) >= 20 ORDER BY 1",
                "SELECT k, count(*) FROM (SELECT count(*) k FROM orders GROUP BY customer_id) GROUP BY 1 ORDER BY 1"):
        real, copy = both(pair, sql)
        assert real == copy, sql


def test_types_stay(pair):
    for t in pair[2]["tables"]:
        real, copy = both(pair, f"DESCRIBE {sample.q(t)}")
        assert [r[:2] for r in real] == [r[:2] for r in copy]


def test_no_value_of_a_person_or_key_comes_back(pair):
    for c in ("name", "email", "phone", "street", "note"):
        real, copy = both(pair, f"SELECT DISTINCT {c} FROM customers WHERE trim({c}) <> ''")
        assert not set(real) & set(copy), c
    names = {w for (n,) in both(pair, "SELECT DISTINCT name FROM customers")[0] for w in n.lower().split()}
    copied = {w for (n,) in both(pair, "SELECT DISTINCT name FROM customers")[1] for w in n.lower().split()}
    assert not names & copied
    # the pattern stays, the number does not
    real, copy = both(pair, "SELECT order_id FROM orders")
    assert all(x.startswith("ORD-") and len(x) == 10 for x, in copy) and len(set(real) & set(copy)) < 5


def test_name_and_mail_agree_and_look_like_mails(pair):
    copy = pair[1]
    assert copy.execute("SELECT count(*) FROM customers WHERE lower(replace(name, ' ', '.')) <> regexp_replace(split_part(email, '@', 1), '\\d', '', 'g')").fetchone()[0] == 0
    assert copy.execute("SELECT count(*) FROM customers WHERE NOT regexp_matches(email, '@example\\.(com|org|net)$')").fetchone()[0] == 0


def test_codes_tell_nothing_about_rank_or_order(pair):
    """1..400 in, numbers of the whole type out, in no relation to the old ones. Neither does the order of the rows."""
    ids = np.array([x for x, in pair[1].execute("SELECT id FROM customers").fetchall()])
    job = {"secret": b"s" * 32}
    c = {"group": "x", "bits": 31, "limit": 1 << 31}
    old = np.arange(1, 5001)
    new = a.code_numbers(job, c, old)
    assert len(set(new)) == 5000 and abs(np.corrcoef(old, new)[0, 1]) < 0.05 and new.max() > 2 ** 30 and ids.max() > 2 ** 30
    small_ = a.code_numbers(job, c | {"bits": 7, "limit": 1 << 7}, np.arange(128))
    assert sorted(small_) == list(range(128)) and abs(np.corrcoef(np.arange(128), small_)[0, 1]) < 0.4 and (np.diff(small_) == 1).mean() < 0.1
    big = np.array([2 ** 31, 2 ** 40, 2 ** 62, -5])
    assert (a.code_numbers(job, c, big)[:3] >= 2 ** 31).all() and a.code_numbers(job, c, big)[3] < 0
    # amounts are left as they are, so they show where a row went
    real, copy = both(pair, "SELECT amount FROM orders")
    place = {}
    for i, (v,) in enumerate(copy):
        place.setdefault(v, i)
    assert abs(np.corrcoef(np.arange(len(real)), [place[v] for v, in real])[0, 1]) < 0.1


def test_codes_never_meet():
    job = {"secret": b"k" * 32}
    for pattern, n in (("99", 100), ("A9", 260), ("AA-999", 50_000), ("99999", 100_000), ("ORD-999999", 200_000)):
        from profiler.fakes import fill
        x = np.arange(n)
        texts = fill(pattern, x, x, "ORD-" if "ORD" in pattern else "").to_pylist()
        texts = list(dict.fromkeys(texts))
        new = a.code_texts(job, {"group": "g", "shapes": [], "prefix": "ORD-" if "ORD" in pattern else ""}, texts).to_pylist()
        assert len(set(new)) == len(texts) and all(len(p) == len(q) for p, q in zip(texts, new)), pattern


def test_salt_decides_and_never_shows(pair):
    con, copy, profile = pair
    views = {t: sample.q(t) for t in profile["tables"]}
    again, other = load(a.anonymize(con, views, profile, SALT, exact=True)), load(a.anonymize(con, views, profile, SALT + "!", exact=True))
    for t in views:
        rows = [c.execute(f"FROM {sample.q(t)}").fetchall() for c in (copy, again, other)]
        assert rows[0] == rows[1] and rows[0] != rows[2]
    with pytest.raises(a.AnonymizeError) as e:
        a.anonymize(con, views, profile, "tiny-secret")
    assert "tiny-secret" not in str(e.value)


def test_dates_move_by_whole_weeks_for_each_person(pair):
    real, copy = both(pair, """SELECT c.active, c.segment, o.amount, o.goods, o.ordered_at, c."birth date", c.created_at FROM orders o JOIN customers c ON c.id = o.customer_id
                               WHERE amount IN (SELECT amount FROM orders GROUP BY 1 HAVING count(*) = 1) ORDER BY o.amount""")
    moves, births = set(), []
    for r, c in zip(real, copy):
        days = {(c[4] - r[4]), (c[6] - r[6])}
        births.append(next(iter(days)).days != (c[5] - r[5]).days)
        assert len(days) == 1 and next(iter(days)).days % 7 == 0 and next(iter(days)).seconds == 0 and next(iter(days)).days != 0
        moves |= days
    assert len(moves) > 10 and np.mean(births) > .8       # a birth date is known to many: it has a step of its own
    # stand-ins stay: moved, they would show the way of this person
    assert len({n for n, in sum(both(pair, "SELECT count(*) FROM orders WHERE \"valid until\" = '9999-12-31'"), [])}) == 1


def test_rare_values_and_values_of_few_persons_go():
    con = duckdb.connect()
    con.execute("""CREATE TABLE people AS SELECT i AS id, 'Name' || i AS name, CASE WHEN i = 7 THEN 'Iceland' WHEN i % 2 = 0 THEN 'Austria' WHEN i % 9 = 1 THEN 'AUSTRIA ' ELSE 'France' END AS country FROM range(300) t(i);
                   CREATE TABLE buys AS SELECT i AS buy, CASE WHEN i % 5 = 0 THEN 7 ELSE i % 300 END AS person, CASE WHEN i % 5 = 0 THEN 'Reykjavik post' ELSE 'post' END AS way,
                          CASE WHEN i % 5 = 0 THEN .24 ELSE .2 END::DECIMAL(3,2) AS tax, DATE '2025-01-01' + (i % 100)::INT AS day FROM range(3000) t(i)""")
    between = [LINKS | {"from": ["buys", "person"], "to": ["people", "id"]}]
    p = small({"people": {"id": "key", "name": "person", "country": "category"}, "buys": {"buy": "key", "person": "id", "way": "category", "tax": "category", "day": "date"}}, 3000, between, {"people": ["id"], "buys": ["buy"]})
    copy = load(a.anonymize(con, {"people": "people", "buys": "buys"}, filled(con, p), SALT))
    assert {x for x, in copy.execute("SELECT DISTINCT country FROM people").fetchall()} == {"Austria", "AUSTRIA ", "France", "country_other"}
    assert {x for x, in copy.execute("SELECT DISTINCT way FROM buys").fetchall()} == {"post", "way_other"}       # 600 rows, but one person
    assert [float(x) for x, in copy.execute("SELECT DISTINCT tax FROM buys").fetchall()] == [.2]


def test_rows_far_from_the_person_move_with_him():
    """lines -> orders -> people, orders without a person, a line without an order, ids of other widths."""
    con = duckdb.connect()
    con.execute("""CREATE TABLE people AS SELECT i::SMALLINT AS id, 'p' || i || '@web.test' AS mail, DATE '1980-01-01' + i::INT AS born FROM range(200) t(i);
                   CREATE TABLE orders AS SELECT 'A-' || lpad(i::VARCHAR, 5, '0') AS nr, CASE WHEN i % 10 > 0 THEN i % 200 END::BIGINT AS person, TIMESTAMP '2025-01-01 10:00:00' + to_days(i::INT % 90) AS at_ FROM range(1000) t(i);
                   CREATE TABLE lines AS SELECT 'A-' || lpad((i // 2)::VARCHAR, 5, '0') AS nr, i AS n, i / 7 AS price, TIMESTAMP '2025-01-02 10:00:00' + to_days((i // 2)::INT % 90) AS sent FROM range(2010) t(i)""")
    p = small({"people": {"id": "key", "mail": "mail", "born": "birth_date"}, "orders": {"nr": "key", "person": "id", "at_": "timestamp"}, "lines": {"nr": "id", "n": "number", "price": "number", "sent": "timestamp"}}, 1000,
              [LINKS | {"from": ["orders", "person"], "to": ["people", "id"], "nulls": .1}, LINKS | {"from": ["lines", "nr"], "to": ["orders", "nr"], "found": .995, "orphans": .005}], {"people": ["id"], "orders": ["nr"]})
    copy = load(a.anonymize(con, {t: t for t in p["tables"]}, p, SALT))
    assert copy.execute("SELECT count(*), count(DISTINCT sent - at_), min(sent - at_) FROM lines JOIN orders USING (nr)").fetchone() == (2000, 1, datetime.timedelta(days=1))
    assert copy.execute("SELECT count(*) FROM orders JOIN people ON id = person").fetchone()[0] == 900
    assert copy.execute("SELECT count(DISTINCT sent::DATE - (DATE '2025-01-02' + (n // 2)::INT % 90)) FROM lines").fetchone()[0] > 10


def test_what_real_tables_have():
    con = duckdb.connect()
    con.execute("""CREATE TABLE "o d'd" AS SELECT i::HUGEINT AS "k ""x", NULL::VARCHAR AS "none", CASE i WHEN 1 THEN 'NaN'::DOUBLE WHEN 2 THEN 'inf'::DOUBLE ELSE i END AS x, 'infinity'::TIMESTAMP AS at_, DATE '9999-12-31' AS d,
                       '2025-03-' || lpad((1 + i % 28)::VARCHAR, 2, '0') AS "text day", {'a': 'secret ' || i} AS s, ['secret'] AS l, ('secret' || i)::BLOB AS b, uuid() AS u, repeat('Secret text. ', 9000) AS "long", CASE WHEN i % 2 = 0 THEN 'only one'::ENUM('only one', 'never used') END AS e,
                       'Zürich' || i AS "Ort-Nr", CASE WHEN i < 3 THEN '  ' ELSE 'Jörg O''Neill-Groß' END AS who, (4915550000000 + i)::BIGINT AS phone, 20250101 + i % 28 AS "day number", 'https://x.test/' || i AS link, '10.1.1.' || i AS ip FROM range(50) t(i);
                   CREATE TABLE nothing AS FROM "o d'd" LIMIT 0""")
    kinds = {'k "x': "key", "none": "text", "x": "number", "at_": "timestamp", "d": "date", "text day": "date", "s": "other", "l": "other", "b": "other", "u": "uuid", "long": "text", "e": "category", "Ort-Nr": "code", "who": "person",
             "phone": "phone", "day number": "date", "link": "url", "ip": "ip"}
    p = small({"o d'd": kinds, "nothing": kinds}, 50, keys={"o d'd": ['k "x']})
    out = load(a.anonymize(con, {t: sample.q(t) for t in p["tables"]}, p, SALT))
    rows = out.execute('''FROM "o d'd"''').fetchall()
    assert len(rows) == 50 and out.execute("SELECT count(*) FROM nothing").fetchone()[0] == 0
    assert not any(word in str(rows).lower() for word in ("secret", "jörg", "neill", "zürich", "x.test", "10.1.1.", "49155500000", "never used"))
    assert out.execute('''SELECT count(DISTINCT "k ""x"), count("none"), count(*) FILTER (isnan(x)), count(*) FILTER (isinf(at_)), count(DISTINCT "Ort-Nr"), count(*) FILTER (trim(who) = ''), count(DISTINCT "text day") > 20,
                          count(DISTINCT phone) FROM "o d'd"''').fetchone() == (50, 0, 1, 50, 50, 3, True, 50)
    assert out.execute('''SELECT count(*) FROM "o d'd" WHERE try_cast("text day" AS DATE) IS NULL OR "text day"::DATE = try_strptime("day number"::VARCHAR, '%Y%m%d')::DATE''').fetchone()[0] < 50


def test_hide_and_keep(pair):
    con, _, profile = pair
    views = {"customers": '"customers"'}
    copy = load(a.anonymize(con, views, profile, SALT, hide=["segment", "customers.birth date"], keep=["zip"]))
    assert copy.execute("SELECT count(*) FROM customers WHERE segment IN ('gold', 'silver', 'basic')").fetchone()[0] == 0
    assert copy.execute('SELECT count("birth date"), count(DISTINCT segment) FROM customers').fetchone() == (0, 3)
    assert copy.execute("SELECT list(zip ORDER BY zip) FROM customers").fetchall() == con.execute("SELECT list(zip ORDER BY zip) FROM customers").fetchall()
    assert a.ways(con, views, profile, hide=["segment"])["customers"]["segment"] == "hidden"


def test_an_error_quotes_no_row(tmp_path):
    (tmp_path / "t.csv").write_text("a\n" + "1\n" * 30_000 + "Private Person\n")
    con = duckdb.connect()
    con.execute(f"CREATE VIEW t AS SELECT a::INTEGER AS a FROM read_csv('{tmp_path}/t.csv', all_varchar = true)")
    p = small({"t": {"a": "category"}}, 30_000)
    with pytest.raises(a.AnonymizeError) as e:
        list(a.anonymize(con, {"t": "t"}, p, SALT))
    assert "Private" not in str(e.value) and e.value.__cause__ is None and SALT not in str(e.value)


def copy_of(sql, kinds, between=(), keys=None, extra=None, rows=2000, **options):
    con = duckdb.connect()
    con.execute(sql)
    p = small(kinds, rows, between, keys, extra)
    p["tables"] = {t: x | {k: v for k, v in options.pop(t, {}).items()} for t, x in p["tables"].items()}
    return con, load(a.anonymize(con, {t: sample.q(t) for t in kinds}, filled(con, p), SALT, **options))


def test_values_of_a_key_or_person_under_another_name_are_coded():
    """No relation is known, and one number is wrong. Whole numbers that only lie among the keys stay numbers."""
    con, copy = copy_of("""CREATE TABLE staff AS SELECT 'M' || (1000 + i) AS nr, 'Zork' || i || ' Quill' AS name, 20000 + i AS desk FROM range(300) t(i);
        CREATE TABLE jobs AS SELECT i AS job, CASE WHEN i % 500 = 3 THEN 'M9999' ELSE 'M' || (1000 + i % 90) END AS helper, 'Zork' || (i % 40) || ' Quill' AS seen_by, 20000 + i % 50 AS place, 1 + i % 60 AS pieces,
            CASE WHEN i % 4 = 0 THEN 'M1007' ELSE 'none' END AS remark FROM range(2000) t(i)""",
                        {"staff": {"nr": "key", "name": "person", "desk": "code"}, "jobs": {"job": "key", "helper": "category", "seen_by": "category", "place": "category", "pieces": "number", "remark": "category"}},
                        keys={"staff": ["nr"], "jobs": ["job"]}, extra={"nr": {"distinct": 300}, "name": {"distinct": 300}, "desk": {"distinct": 300}, "job": {"distinct": 2000}, "place": {"values": [[20000, .02]]}})
    assert copy.execute("SELECT count(*) FROM jobs WHERE helper LIKE 'M1%' AND substr(helper, 2)::INT < 1300 AND helper = 'M10' OR seen_by LIKE 'Zork%' OR remark = 'M1007'").fetchone()[0] == 0
    for sql in ("SELECT count(*) FROM jobs JOIN staff ON nr = helper", "SELECT count(*) FROM jobs JOIN staff ON name = seen_by", "SELECT count(*) FROM jobs JOIN staff ON desk = place", "SELECT sum(pieces) FROM jobs"):
        assert con.execute(sql).fetchone() == copy.execute(sql).fetchone(), sql


def test_names_and_mails_in_a_category_go():
    con, copy = copy_of("""CREATE TABLE t AS SELECT i AS id, (['web', 'shop', 'zara.quill@mail.test', '+49 170 5551234', 'Hannah Zarkowsky'])[1 + i % 5] AS origin,
        (['Priya Raman', 'Meltem Zork', 'Thandi Quill', 'Olu Brandy'])[1 + i % 4] AS referral FROM range(2000) t(i)""", {"t": {"id": "key", "origin": "category", "referral": "category"}}, keys={"t": ["id"]})
    assert {x for x, in copy.execute("SELECT DISTINCT origin FROM t").fetchall()} == {"web", "shop", "origin_other"}
    assert copy.execute("SELECT count(DISTINCT referral), count(*) FILTER (referral LIKE 'referral_%') FROM t").fetchone() == (4, 2000)


def test_known_dates_do_not_give_the_step_away():
    con, copy = copy_of("""CREATE TABLE p AS SELECT i AS id, 'p' || i || '@web.test' AS mail, DATE '1950-01-01' + ((i * 37) % 20000)::INT AS born, DATE '2024-02-01' + ((i * 7) % 600)::INT AS seen, DATE '2025-12-31' AS exported,
            DATE '2015-01-01' + to_months((i % 90)::INT) AS hired, year(DATE '2024-02-01' + ((i * 7) % 600)::INT) AS seen_year, i AS n FROM range(2000) t(i);
        CREATE TABLE pay AS SELECT i AS id, m AS month_no, (DATE '2024-01-01' + to_months(m::INT))::DATE AS paid FROM range(300) t(i), range(12) u(m)""",
                        {"p": {"id": "key", "mail": "mail", "born": "birth_date", "seen": "date", "exported": "date", "hired": "date", "seen_year": "number", "n": "number"}, "pay": {"id": "id", "month_no": "number", "paid": "date"}},
                        [LINKS | {"from": ["pay", "id"], "to": ["p", "id"]}], {"p": ["id"]}, {"seen_year": {"numbers": {"quantiles": [[0, 2024], [1, 2025]]}}})
    steps = lambda c, table="p": con.execute(f"SELECT 1").fetchall() and [d for d, in copy.execute(f"SELECT DISTINCT {c} FROM {table}").fetchall()]
    assert len(steps("exported")) == 1 and len(steps("paid", "pay")) == 12                              # the same for all: one step for the column
    assert copy.execute("SELECT count(*) FROM p WHERE day(hired) <> 1 OR year(seen) <> seen_year").fetchone()[0] == 0        # first of the month: whole months; the year follows
    real = dict((n, x) for n, *x in con.execute("SELECT n, born, seen, hired FROM p").fetchall())
    moved = [[(b - a_).days for a_, b in zip(real[n], x)] for n, *x in copy.execute("SELECT n, born, seen, hired FROM p").fetchall()]
    assert np.mean([b == s for b, s, _ in moved]) < .1 and len({s for _, s, _ in moved}) == 24 and all(h for *_, h in moved)
    ids = dict(copy.execute("SELECT id, n FROM p").fetchall())
    assert set(ids) == {i for i, in copy.execute("SELECT id FROM pay").fetchall()} | {i for i, n in ids.items() if n >= 300}


def test_frequent_names_and_postcodes_cannot_be_read_from_their_share():
    con, copy = copy_of("""CREATE TABLE m AS SELECT i AS id, CASE WHEN i % 20 = 0 THEN 'Anna' ELSE 'Z' || chr(97 + (i % 26)::INT) || chr(97 + (i % 23)::INT) END AS first, CASE WHEN i % 7 < 3 THEN 'Weber' ELSE 'Qu' || chr(97 + (i % 25)::INT) END AS last, 'p' || i || '@web.test' AS mail,
            CASE WHEN i % 10 < 7 THEN '53111' ELSE '5000' || (i % 3) END AS zip, 'Hauptweg 1' AS street, first || ' ' || last AS whole FROM range(2000) t(i);
        CREATE TABLE n AS SELECT mail, first FROM m WHERE id < 500""",
                        {"m": {"id": "key", "first": "person", "last": "person", "mail": "mail", "zip": "address", "street": "address", "whole": "person"}, "n": {"mail": "mail", "first": "person"}},
                        [LINKS | {"from": ["n", "mail"], "to": ["m", "mail"], "values_agree": [{"from": "first", "to": "first"}]}], {"m": ["id"], "n": ["mail"]},
                        {"first": {"part": "first", "distinct_share": .01}, "last": {"part": "last", "distinct_share": .01}, "zip": {"part": "zip", "distinct": 4}, "whole": {"part": "full"}})
    assert copy.execute("SELECT max(k) FROM (SELECT count(*) k FROM m GROUP BY last UNION ALL SELECT count(*) FROM m GROUP BY whole)").fetchone()[0] < 5
    top = copy.execute("SELECT count(*), max(k) FROM (SELECT count(*) k FROM m GROUP BY zip)").fetchone()
    assert top[0] == 4 and top[1] < 600 and copy.execute("SELECT count(DISTINCT street) FROM m").fetchone()[0] > 1900
    # the same person stays the same: in a row, and in two tables
    assert copy.execute("SELECT count(*) FROM m WHERE whole <> first || ' ' || last").fetchone()[0] == 0
    assert copy.execute("SELECT count(*), count(*) FILTER (m.first = n.first) FROM n JOIN m USING (mail)").fetchone() == (500, 500)


def test_a_birth_date_as_key_moves_and_still_joins():
    con, copy = copy_of("""CREATE TABLE patients AS SELECT 'Zork' || (i % 40) AS last_name, DATE '1950-01-01' + (i * 13)::INT AS birth_date, i AS n FROM range(600) t(i);
        CREATE TABLE visits AS SELECT last_name, birth_date, DATE '2025-01-01' + (i % 200)::INT AS seen FROM patients, range(4) t(i)""",
                        {"patients": {"last_name": "person", "birth_date": "birth_date", "n": "number"}, "visits": {"last_name": "person", "birth_date": "birth_date", "seen": "date"}},
                        [LINKS | {"from": ["visits", "last_name", "birth_date"], "to": ["patients", "last_name", "birth_date"]}], extra={"last_name": {"part": "last", "distinct_share": .07}},
                        patients={"keys": [["last_name", "birth_date"]]})
    assert copy.execute("SELECT count(*) FROM visits JOIN patients USING (last_name, birth_date)").fetchone()[0] == 2400
    real = dict(con.execute("SELECT n, birth_date FROM patients").fetchall())
    assert not [n for n, d in copy.execute("SELECT n, birth_date FROM patients").fetchall() if d == real[n]]


def test_hide_knows_names_in_any_case_and_refuses_others():
    sql, kinds = 'CREATE TABLE t AS SELECT i AS id, i * 10 AS "Salary" FROM range(100) t(i)', {"t": {"id": "key", "Salary": "amount"}}
    for name in ("Salary", "salary", "T.SALARY"):
        assert copy_of(sql, kinds, hide=[name])[1].execute('SELECT count("Salary") FROM t').fetchone()[0] == 0
    for wish in ({"hide": ["salry"]}, {"keep": ["t"]}):
        with pytest.raises(a.AnonymizeError, match="There is no column"):
            copy_of(sql, kinds, **wish)


def test_without_a_table_of_persons_the_customer_number_is_the_person():
    notes = []
    con, copy = copy_of("""CREATE TABLE orders AS SELECT i AS id, 100000 + i % 300 AS customer_id, DATE '2025-01-01' + (i % 200)::INT AS day, i AS n FROM range(3000) t(i);
        CREATE TABLE paid AS SELECT 100000 + i % 300 AS customer_id, DATE '2025-01-02' + (i % 200)::INT AS day, i AS n FROM range(3000) t(i);
        CREATE TABLE stock AS SELECT i AS id, DATE '2025-01-01' + (i % 200)::INT AS day FROM range(3000) t(i)""",
                        {"orders": {"id": "key", "customer_id": "id", "day": "date", "n": "number"}, "paid": {"customer_id": "id", "day": "date", "n": "number"}, "stock": {"id": "key", "day": "date"}},
                        orders={"persons": {"by": "customer_id", "count": 300}}, paid={"persons": {"by": "customer_id", "count": 300}}, notes=notes)
    assert copy.execute("SELECT count(DISTINCT day - (DATE '2025-01-01' + (n % 200)::INT)) FROM orders").fetchone()[0] > 15
    assert copy.execute("SELECT count(*), count(*) FILTER (p.day - o.day = 1) FROM orders o JOIN paid p USING (n, customer_id)").fetchone() == (3000, 3000)
    assert any("No person is known in stock" in x for x in notes)


@parametrize("value", ["{'a': 'Zork Quill'::ENUM('Zork Quill', 'it''s')}", "[{'a': 1}]", "MAP{'Zork Quill': 1}", "'{\"a\": \"Zork Quill\"}'::JSON", "[1, 2]", "'ab'::BLOB", "INTERVAL 3 DAY", "'101'::BIT", "['x'::ENUM('x', 'Zork Quill')]"])
def test_nested_columns_come_out_empty_in_every_format(value, tmp_path):
    from profiler.make import write
    con = duckdb.connect()
    con.execute(f"CREATE TABLE t AS SELECT i AS id, CASE WHEN i % 2 = 0 THEN {value} END AS x FROM range(100) t(i)")
    p = small({"t": {"id": "key", "x": "other"}}, 100)
    for form in ("parquet", "csv", "json", "duckdb"):
        write(a.anonymize(con, {"t": "t"}, p, SALT), tmp_path / form, form)
        assert not [f for f in (tmp_path / form).iterdir() if b"Zork" in f.read_bytes()], form
    back = duckdb.connect(str(tmp_path / "duckdb" / "tables.duckdb"))
    assert back.execute("SELECT count(*), count(x) FROM t").fetchone() == (100, 50) and "Zork" not in str(back.execute("DESCRIBE t").fetchall())


def test_a_number_keeps_its_size_and_a_place_is_rounded():
    spread = lambda low, high: {"numbers": {"decimals": 6, "quantiles": [[0, low], [1, high]]}, "distinct_share": 1.0}
    con, copy = copy_of("""CREATE TABLE t AS SELECT i AS id, 'p' || i || '@web.test' AS mail, round(18 + (i % 200) / 10, 1) AS bmi, 50.7 + i / 1000003 AS pos_y, 7 + i / 900001 AS pos_x, 50.7 + i / 1000003 AS lat, 1 + i % 90 AS house, (i % 7) / 7 AS score,
                               lpad((i % 90)::VARCHAR, 2, '0') || ',50' AS fee FROM range(2000) t(i)""",
                        {"t": {"id": "key", "mail": "mail", "bmi": "health", "pos_y": "number", "pos_x": "number", "lat": "address", "house": "address", "score": "number", "fee": "amount"}}, keys={"t": ["id"]},
                        extra={"pos_y": spread(50.7, 50.8), "pos_x": spread(7, 7.1), "score": spread(0, .9) | {"distinct_share": .01}, "fee": {"read_as": {"as": "number", "decimal": ",", "thousands": None, "digits": 2}}}, exact=True)
    assert copy.execute("SELECT count(DISTINCT pos_y), count(DISTINCT pos_x), count(DISTINCT lat), max(lat), max(house) < 200 FROM t").fetchone() == (1, 1, 1, 51, True)
    for sql in ("SELECT sum(bmi)::INT, sum(score)::INT FROM t", "SELECT fee, count(*) FROM t GROUP BY 1 ORDER BY 1"):
        assert con.execute(sql).fetchall() == copy.execute(sql).fetchall()


def test_dates_in_texts_move_and_keep_their_format():
    date = lambda how, form: {"read_as": {"as": how, "format": form}}
    con, copy = copy_of("""CREATE TABLE t AS SELECT i AS id, 'p' || i || '@web.test' AS mail, DATE '2024-01-01' + (i % 365)::INT AS day, strftime(day, '%d.%m.%y') AS short, strftime(day + INTERVAL 9 HOUR, '%d.%m.%Y %H:%M') AS clock,
            CASE WHEN i = 5 THEN 'Zork Quill' WHEN i = 6 THEN '' ELSE strftime(day, '%d.%m.%Y') END AS plain, strftime(day, '%Y%m%d')::INT AS num FROM range(2000) t(i)""",
                        {"t": {"id": "key", "mail": "mail", "day": "date", "short": "date", "clock": "timestamp", "plain": "date", "num": "date"}}, keys={"t": ["id"]},
                        extra={"short": date("date", "%d.%m.%y"), "clock": date("timestamp", "%d.%m.%Y %H:%M"), "num": date("date", "%Y%m%d")})
    assert copy.execute("SELECT count(*) FROM t WHERE short <> strftime(day, '%d.%m.%y') OR clock <> strftime(day, '%d.%m.%Y 09:00') OR num <> strftime(day, '%Y%m%d')::INT").fetchone()[0] == 0
    assert copy.execute("SELECT count(*) FILTER (plain = 'date_other'), count(*) FILTER (plain = ''), count(*) FILTER (try_strptime(plain, '%d.%m.%Y') = day) FROM t").fetchone() == (1, 1, 1998)


@fixture(scope="module")
def shop():
    """Customer 7 buys far more than the others, customer 8 has a country of its own. Lines, header, payments, fees; one header is wrong."""
    sql = """CREATE TABLE people AS SELECT i AS id, 'p' || i || '@web.test' AS mail, CASE WHEN i = 8 THEN 'Iceland' WHEN i % 3 = 0 THEN 'France' ELSE 'Austria' END AS country FROM range(200) t(i);
        CREATE TABLE lines AS SELECT i AS line, i // 3 AS nr, 1 + i % 4 AS pieces, ((1 + hash(i) % 9000) / 100 * CASE WHEN (i // 3) % 200 = 7 THEN 40 ELSE 1 END)::DECIMAL(12,2) AS price, (pieces * price)::DECIMAL(12,2) AS line_total FROM range(6000) t(i);
        CREATE TABLE orders AS SELECT nr, nr % 200 AS person, sum(line_total) + CASE WHEN nr = 207 THEN 5 ELSE 0 END AS goods, 4.9::DECIMAL(6,2) AS shipping, CASE WHEN nr % 200 = 8 THEN .24 ELSE .2 END::DECIMAL(3,2) AS rate,
            round(goods * rate, 2)::DECIMAL(12,2) AS tax, (goods + shipping + tax)::DECIMAL(12,2) AS total, nr % 5 = 0 AS back FROM lines GROUP BY nr;
        CREATE TABLE payments AS SELECT row_number() OVER (ORDER BY nr, part, sign) AS id, nr, (sign * CASE part WHEN 1 THEN round(total / 3, 2) ELSE total - round(total / 3, 2) END)::DECIMAL(12,2) AS amount,
            round(.35 + .025 * abs(amount), 2)::DECIMAL(10,2) AS fee FROM orders, (VALUES (1), (2)) p(part), (VALUES (1), (-1)) s(sign) WHERE sign = 1 OR back"""
    con = duckdb.connect()
    con.execute(sql)
    con.execute("CREATE TABLE bills AS SELECT nr, translate(format('{:,.2f}', total::DOUBLE), ',.', '.,') AS billed FROM orders")
    kinds = {"people": {"id": "key", "mail": "mail", "country": "category"}, "lines": {"line": "key", "nr": "id", "pieces": "count", "price": "amount", "line_total": "amount"},
             "orders": {"nr": "key", "person": "id", "goods": "amount", "shipping": "amount", "rate": "number", "tax": "amount", "total": "amount", "back": "flag"}, "payments": {"id": "key", "nr": "id", "amount": "amount", "fee": "amount"},
             "bills": {"nr": "id", "billed": "amount"}}
    link = lambda x, a_, y, b, **more: LINKS | {"from": [x, a_], "to": [y, b]} | more
    between = [link("orders", "person", "people", "id"), link("lines", "nr", "orders", "nr", sums=[{"parent": "goods", "child": "line_total", "how": "sum", "share": 1.0, "rows": 2000}]),
               link("payments", "nr", "orders", "nr", sums_when=[{"parent": "total", "child": "amount", "how": "sum", "when": "back", "at": 1, "share": 1.0, "rows": 1600}]), link("bills", "nr", "orders", "nr")]
    p = small(kinds, 2000, between, {"people": ["id"], "orders": ["nr"]}, {"shipping": {"distinct": 1}, "rate": {"distinct": 2}, "billed": {"read_as": {"as": "number", "decimal": ",", "thousands": ".", "digits": 2}}})
    p["least"] = 10
    filled(con, p)
    rule = lambda column, *terms: {"column": column, "equals": [*terms], "text": "the formula", "share": 1.0, "rows": 2000, "tolerance": .0051}
    p["tables"]["lines"]["within"] = {"sums": [rule("line_total", ["pieces", "*", "price"])]}
    p["tables"]["orders"]["within"] = {"sums": [rule("tax", ["goods", "*", "rate"]), rule("total", ["goods"], ["shipping"], ["tax"])]}
    p["tables"]["payments"]["within"] = {"sums_when": [rule("fee", [.35], [.025, "*", "amount"]) | {"when": "x", "at": 0}, rule("fee", [.35], ["-", .025, "*", "amount"]) | {"when": "x", "at": 1}]}
    notes, views = [], {t: t for t in kinds}
    return con, load(a.anonymize(con, views, p, SALT, notes=notes)), load(a.anonymize(con, views, p, SALT, exact=True)), notes


def test_persons_who_stand_out_get_a_factor_and_every_sum_still_fits(shop):
    con, copy, exact, notes = shop
    for sql in ("SELECT count(*) FROM lines WHERE abs(line_total - pieces * price) > .0051", "SELECT count(*) FROM orders WHERE total <> goods + shipping + tax OR abs(tax - goods * rate) > .0051",
                "SELECT count(*) FROM orders JOIN (SELECT nr, sum(line_total) AS s FROM lines GROUP BY 1) USING (nr) WHERE goods <> s",
                "SELECT count(*) FROM orders JOIN (SELECT nr, sum(amount) FILTER (amount > 0) AS s, sum(amount) AS all_ FROM payments GROUP BY 1) USING (nr) WHERE s <> total OR back AND all_ <> 0",
                "SELECT count(*) FROM payments WHERE abs(fee - .35 - .025 * abs(amount)) > .0051", "SELECT count(*) FROM bills WHERE billed NOT SIMILAR TO '[0-9]{1,3}([.][0-9]{3})*,[0-9]{2}'"):
        real, new, kept = (c.execute(sql).fetchone()[0] for c in (con, copy, exact))
        assert real == new == kept, sql                    # the one wrong header stays wrong
    big = [c.execute("SELECT person, sum(goods) FROM orders GROUP BY 1 ORDER BY 2 DESC LIMIT 1").fetchone()[1] for c in (con, copy, exact)]
    assert .34 * float(big[0]) < float(big[1]) < .81 * float(big[0]) and big[0] == big[2]
    assert copy.execute("SELECT count(DISTINCT rate) FROM orders").fetchone()[0] == 1          # a rate of one person alone names him
    changed = [set(c.execute("SELECT price, line_total FROM lines").fetchall()) for c in (con, copy)]
    assert 40 < len(changed[0] - changed[1]) <= 60                                          # two of 200 persons, 30 lines each
    said = " ".join(notes)
    assert "2 persons stand out" in said and "lines.price" in said and "orders.shipping" not in said.split("Columns:")[1].split(".  ")[0].split("Whoever")[0] and "has the factor" in said and "people.country" in said


def test_a_running_total_still_runs_after_the_factor():
    sql = """CREATE TABLE book AS SELECT i AS id, i % 50 AS account, i // 50 AS n, ((hash(i) % 20000)::BIGINT / 100 - 80 + CASE WHEN i % 50 = 3 THEN 9000 ELSE 0 END)::DECIMAL(12,2) AS amount FROM range(2000) t(i);
        CREATE TABLE moves AS SELECT *, 70.55 + sum(amount) OVER (PARTITION BY account ORDER BY n) AS balance FROM book; DROP TABLE book"""
    con, copy = copy_of(sql, {"moves": {"id": "key", "account": "id", "n": "number", "amount": "amount", "balance": "amount"}}, keys={"moves": ["id"]},
                        moves={"persons": {"by": "account", "count": 50}, "within": {"running": [{"column": "balance", "adds": "amount", "per": ["account"], "by": ["n"]}]}})
    wrong = "SELECT count(*) FROM (SELECT balance - amount - lag(balance) OVER (PARTITION BY account ORDER BY n) AS off_ FROM moves) WHERE off_ <> 0"
    assert con.execute(wrong).fetchone() == copy.execute(wrong).fetchone() == (0,)
    big = [float(c.execute("SELECT max(balance) FROM moves").fetchone()[0]) for c in (con, copy)]
    assert .34 * big[0] < big[1] < .81 * big[0]


def test_seconds_since_1970_move_with_the_dates():
    con, copy = copy_of("""CREATE TABLE t AS SELECT i AS id, 'p' || i || '@web.test' AS mail, TIMESTAMP '2024-01-01' + to_hours(i::INT) AS seen, epoch_ms(seen) AS seen_ts, epoch(seen) AS created_at, 1700000000 + i AS size FROM range(2000) t(i)""",
                        {"t": {"id": "key", "mail": "mail", "seen": "timestamp", "seen_ts": "number", "created_at": "number", "size": "number"}}, keys={"t": ["id"]},
                        extra={c: {"numbers": {"quantiles": [[0, 1.704e9 * f], [1, 1.712e9 * f]]}} for c, f in (("seen_ts", 1000), ("created_at", 1), ("size", 1))})
    assert copy.execute("SELECT count(*) FILTER (seen_ts <> epoch_ms(seen) OR created_at <> epoch(seen)) FROM t").fetchone()[0] == 0
    assert con.execute("SELECT sum(size) FROM t").fetchone() == copy.execute("SELECT sum(size) FROM t").fetchone()
