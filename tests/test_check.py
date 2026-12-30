"""check must tell the truth: good rows pass, and every kind of bad rows is named."""
import json

import duckdb
import pytest
import sample

from profiler import sources
from profiler.check import check, check_copy, personal_again

parametrize, fixture = pytest.mark.parametrize, pytest.fixture
PROFILE = sample.open_profile()


@fixture(scope="module")
def shops():
    """The real shop, and in the schema `good` another one: same rules, other rows, other names."""
    con = sources.connect()
    real = sample.tables(con)
    con.execute("CREATE SCHEMA good; USE good")
    sql = sample.SHOP.replace("i::VARCHAR || salt", "i::VARCHAR || salt || 'other'").replace("'+49 '", "'+48 '")
    for old, new in [("'Anna', 'Bela', 'Carla'", "'Orla', 'Pavel', 'Quinn'"), ("'Deniz', 'Emil', 'Fatma', 'Greta', 'Hugo', 'Ines', 'Jonas'", "'Rosa', 'Sven', 'Tara', 'Uwe', 'Vera', 'Willi', 'Xaver'"),
                     ("'Amsel', 'Birke', 'Dachs', 'Eiche', 'Falke', 'Ginster', 'Hase', 'Igel', 'Kiefer', 'Luchs'", "'Molch', 'Natter', 'Otter', 'Pappel', 'Qualle', 'Reiher', 'Specht', 'Tanne', 'Ulme', 'Wiesel'"),
                     ("'Lindenweg', 'Hauptstrasse', 'Am Markt'", "'Eichenweg', 'Querstrassen', 'Am Teich'")]:
        assert old in sql
        sql = sql.replace(old, new)
    con.execute(sql)
    con.execute("""UPDATE products SET "group" = 'group_2' WHERE "group" = (SELECT "group" FROM main.products GROUP BY 1 HAVING count(*) < 20)""")        # a value with 14 rows never leaves the real shop
    con.execute("USE main; CREATE OR REPLACE MACRO code(x, p) AS CASE WHEN x IS NOT NULL THEN p || hash(x::VARCHAR || 'salt') END; CREATE MACRO num(x) AS CASE WHEN x IS NOT NULL THEN (hash(x || 'salt') % 1000000000)::BIGINT END")
    return con, real


def judge(shops, damage="", drop=(), checker=check):
    """Copies the good shop into the schema `made`, damages it, and checks."""
    con, real = shops
    con.execute("DROP SCHEMA IF EXISTS made CASCADE; CREATE SCHEMA made")
    for t in real:
        con.execute(f'CREATE TABLE made."{t}" AS FROM good."{t}"')
    con.execute(damage)
    made = {t: f'made."{t}"' for t in real if t not in drop}
    result = checker(con, {t: f"main.{v}" for t, v in real.items()}, made, PROFILE)
    json.dumps(result, allow_nan=False)
    return result


def differs(result, *words):
    return [i for i in result["alike"] if i["word"] == "differs" and all(w in f"{i['group']} {i['table']}.{' '.join(i['columns'])} {i['measure']} {i['text']}" for w in words)]


def failed(result):
    return {(s["what"], s["table"], *s["columns"]) for s in result["safe"] if not s["passed"]}


def test_good_rows_pass(shops):
    result = judge(shops)
    assert failed(result) == set()
    assert result["passed"] and result["alike_word"] != "differs", result["most_different"]


def test_shuffled_columns(shops):
    """Every spread is right and nothing belongs together."""
    con, _ = shops
    names = [r[0] for r in con.execute("DESCRIBE good.orders").fetchall()]
    parts = " POSITIONAL JOIN ".join(f"(SELECT {sample.q(c)} FROM good.orders ORDER BY hash(rowid || '{c}'))" for c in names)
    result = judge(shops, f"DROP TABLE made.orders; CREATE TABLE made.orders AS SELECT * FROM {parts}")
    assert result["alike_word"] == "differs" and not result["passed"]
    assert result["summary"]["columns"]["word"] != "differs"
    assert differs(result, "rules", "amount = goods") and differs(result, "pairs", "goods amount") and differs(result, "rules", "shipped_at is null")


def test_copied_rows(shops):
    """All rows real; ten real rows among good ones; real rows with a new key and no person."""
    copied = judge(shops, "DROP TABLE made.customers; CREATE TABLE made.customers AS FROM main.customers")
    assert {("whole rows", "customers"), ("personal value", "customers", "email"), ("personal value", "customers", "birth date")} <= failed(copied)
    assert not copied["passed"] and "NOT SAFE" in copied["verdict"]
    few = judge(shops, "INSERT INTO made.customers SELECT * FROM main.customers LIMIT 10")
    assert ("whole rows", "customers") in failed(few) and ("personal value", "customers", "phone") in failed(few)
    hidden = judge(shops, "INSERT INTO made.orders SELECT * REPLACE ('ORD-9' || right(order_id, 5) AS order_id, NULL AS customer_id) FROM main.orders LIMIT 100")
    assert ("rows without key and person", "orders") in failed(hidden)


def test_one_personal_value_is_enough(shops):
    result = judge(shops, "UPDATE made.customers SET email = (SELECT email FROM main.customers LIMIT 1) WHERE id = 7")
    assert ("personal value", "customers", "email") in failed(result) and not result["passed"]
    inside = judge(shops, "UPDATE made.customers SET note = 'Write to ' || (SELECT name FROM main.customers LIMIT 1) || ', today' WHERE id = 7")
    assert ("names inside text", "customers", "note") in failed(inside)


@parametrize("damage, words", [
    ("UPDATE made.orders SET ordered_at = ordered_at + INTERVAL 60 DAY", ["orders", "ordered_at"]),
    ("UPDATE made.orders SET shipped_at = shipped_at + INTERVAL 30 DAY", ["orders", "shipped_at"]),
    ("DELETE FROM made.orders WHERE customer_id > 80000", ["relations", "orphans"]),
    ("ALTER TABLE made.orders ALTER amount TYPE DOUBLE", ["type", "amount"]),
    ("ALTER TABLE made.orders ALTER ordered_at TYPE VARCHAR", ["type", "ordered_at"]),
    ("ALTER TABLE made.orders DROP discount", ["column is missing", "discount"]),
    ("DELETE FROM made.returns", ["table is empty", "returns"]),
    ("UPDATE made.customers SET phone = '+49 0' || id WHERE phone IS NULL", ["phone", "nulls"]),
    ("UPDATE made.orders SET channel = 'web'", ["channel", "shares of the values"]),
    ("UPDATE made.order_lines SET order_id = 'ORD-000001'", ["relations", "rows per row of orders"]),
    ("DELETE FROM made.orders WHERE \"valid until\" > '9000-01-01'", ["valid until", "odd dates"]),
    ("UPDATE made.orders SET channel = 'fax' WHERE rowid % 20 = 0", ["channel", "does not have"]),
], ids=lambda x: x if isinstance(x, str) else "")
def test_damage_is_named(shops, damage, words):
    assert not differs(judge(shops), *words)
    result = judge(shops, damage)
    assert differs(result, *words), [i for i in result["alike"] if words[-1] in str(i)]


@parametrize("damage, words", [
    ("INSERT INTO made.orders SELECT * FROM made.orders WHERE rowid % 5 = 0", ["orders", "full copy"]),
    ("UPDATE made.customers SET id = id - 1 WHERE rowid % 20 = 1", ["customers.id", "key stands more than once"]),
    ("UPDATE made.orders SET channel = upper(channel)", ["channel", "shares of the values"]),
    ("UPDATE made.orders SET channel = CASE channel WHEN 'web' THEN 'lorem' WHEN 'shop' THEN 'ipsum' ELSE 'dolor' END", ["channel", "does not have"]),
    ("UPDATE made.orders SET status = NULL", ["status", "nulls"]),
    ("UPDATE made.customers SET name = 'Zuliba'", ["customers.name", "different values"]),
    ("UPDATE made.customers SET email = (SELECT email FROM made.customers c WHERE c.rowid = (customers.rowid + 7) % 400)", ["customers", "describe the same person"]),
], ids=lambda x: x if isinstance(x, str) else "")
def test_a_worthless_column_fails_the_whole_check(shops, damage, words):
    result = judge(shops, damage)
    assert any(i["must"] for i in differs(result, *words)) and not result["passed"], result["most_different"]


@parametrize("damage", [
    "UPDATE made.customers SET city = (SELECT email FROM main.customers WHERE id = 5) WHERE rowid = 7",
    "UPDATE made.orders SET channel = (SELECT upper(name) FROM main.customers WHERE id = 5) WHERE rowid = 7",
    "UPDATE made.customers SET note = 'call ' || (SELECT replace(phone, ' ', '') FROM main.customers WHERE phone IS NOT NULL AND length(phone) > 8 LIMIT 1) WHERE rowid = 7",
])
def test_a_person_is_found_in_every_text(shops, damage):
    assert any(what == "names inside text" for what, *_ in failed(judge(shops, damage)))


def compare(real, made, checker=check):
    """Two sets of tables {name: SELECT}, measured by check itself."""
    con = sources.connect()
    con.execute("CREATE SCHEMA made")
    for schema, tables in (("main", real), ("made", made)):
        for t, sql in tables.items():
            con.execute(f"CREATE TABLE {schema}.{t} AS {sql}")
    views = [{t: f"{schema}.{t}" for t in real} for schema in ("main", "made")]
    from profiler.check import measured
    result = checker(con, *views, measured(con, views[0], None))
    json.dumps(result, allow_nan=False)
    return result


SALES = """SELECT 'S-' || lpad(({i})::VARCHAR, 6, '0') AS sale_id, TIMESTAMP '2025-01-01' + to_seconds((hash(i, {s}) % 31000000)::BIGINT) AS sold_at, ['web', 'shop', 'phone', 'fair'][1 + least(3, (-1.2 * ln(1 - hash(i, {s} + 1) % 9999 / 1e4))::INT)] AS channel,
    (exp(3 + 1.7 * sqrt(-2 * ln((1 + hash(i, {s} + 2) % 9999) / 1e4)) * cos(6.2832 * (hash(i, {s} + 3) % 9999) / 1e4)))::DECIMAL(12,2) AS amount, 1 + hash(i, {s} + 4) % 5 AS pieces, CASE WHEN i % 3 = 0 THEN 'DE' || (100000000 + hash(i, {s} + 5) % 899999999) END AS tax_no FROM range({n}) t(i)"""


@parametrize("n", [120, 400, 3000])
def test_two_halves_of_one_table_are_alike(n):
    """A few big amounts, and moments that never repeat."""
    for s in (10, 20, 30):
        result = compare({"sales": SALES.format(s=s, n=n, i="i")}, {"sales": SALES.format(s=s + 100, n=n, i="i + 500000")})
        assert result["alike_word"] != "differs", result["most_different"]


def test_few_possible_rows_meet_by_chance():
    """A price list holds each combination once, a sensor writes every hour: rows drawn new meet real ones."""
    grid = "SELECT 'colour ' || i % 8 AS colour, i // 8 % 20 AS size, ['spring', 'summer', 'autumn', 'winter', 'all'][1 + i // 160] AS season FROM range(800) t(i)"
    hours = "SELECT TIMESTAMP '2025-01-01' + to_hours(i::INT) AS at, 10 + hash(i * 1000 + {s}) % 10 AS degree FROM range({a}, {b}) t(i)"
    result = compare({"grid": grid, "hours": hours.format(s=1, a=0, b=1000)}, {"grid": grid + " ORDER BY hash(i) LIMIT 700", "hours": hours.format(s=2, a=0, b=1000)})
    assert failed(result) == set()


def test_real_rows_among_numbered_ones():
    """Full columns meet by chance, but not together with the birth date. Birth dates as text alone say nothing."""
    people = "SELECT 's' || (20000 + i) || '@example.org' AS mail, strftime(DATE '1990-01-01' + (hash(i, {s}) % 1500)::INT, '%d.%m.%Y') AS birth_date FROM range(3000) t(i)"
    assert failed(compare({"students": people.format(s=1)}, {"students": people.format(s=2)})) == set()
    same = failed(compare({"students": people.format(s=1)}, {"students": people.format(s=1)}))
    assert {("whole rows", "students"), ("personal value", "students", "mail")} <= same


def test_copied_rows_with_new_keys():
    made = SALES.format(s=900, n=20000, i="i + 500000")
    real = SALES.format(s=1, n=20000, i="i")
    assert failed(compare({"sales": real}, {"sales": made})) == set()
    assert ("rows without key and person", "sales") in failed(compare({"sales": real}, {"sales": f"{made} UNION ALL (SELECT * REPLACE ('S-9' || right(sale_id, 5) AS sale_id) FROM ({real}) LIMIT 60)"}))


def test_real_persons_with_other_names():
    people = "SELECT 'P' || ({i}) AS person_id, ['Ulm', 'Graz', 'Bern'][1 + (hash({i}, 1) % 3)::INT] AS city, DATE '1950-01-01' + (hash({i}, 2) % 18000)::INT AS birth_date, DATE '2020-01-01' + (hash({i}, 3) % 1500)::INT AS joined_on FROM range({n}) t(i)"
    real, made = people.format(i="i", n=4000), people.format(i="i + 70000", n=4000)
    assert failed(compare({"people": real}, {"people": made})) == set()
    leaked = f"{made} UNION ALL (SELECT * REPLACE ('Q' || person_id AS person_id) FROM ({real}) LIMIT 60)"
    assert ("rows without key and person", "people") in failed(compare({"people": real}, {"people": leaked}))


def test_an_enum_does_not_tell_its_values():
    real = "SELECT i AS id, (CASE WHEN i = 7 THEN 'Gwendolyn Zarkowsky' WHEN i % 3 = 0 THEN 'open' ELSE 'paid' END)::ENUM('open', 'paid', 'Gwendolyn Zarkowsky') AS status FROM range(500) t(i)"
    result = compare({"orders": real}, {"orders": "SELECT i + 1000 AS id, CASE WHEN i % 3 = 0 THEN 'open' ELSE 'paid' END AS status FROM range(500) t(i)"})
    assert result["passed"], result["verdict"]
    assert "Zarkowsky" not in json.dumps(result) and "ENUM" in json.dumps(result)


def test_a_copy_keeps_joins_and_amounts():
    """Rows given to other customers, changed amounts, and real keys in a column that nobody took for keys."""
    staff = "SELECT {p} || (1000 + 13 * i) AS staff_no, i % 7 AS level FROM range(300) t(i)"
    sales = "SELECT i AS sale_id, {p} || (1000 + 13 * (hash({c}) % 300)) AS seller, CASE WHEN i % 4 = 0 THEN {q} || (1000 + 13 * (hash(i, 5) % 200)) END AS helper, (1 + hash(i, 3) % 90000 / 100)::DECIMAL(12,2){f} AS amount FROM range(4000) t(i)"
    say = lambda c="i", f="", q="'N'": {"staff": staff.format(p="'N'"), "sales": sales.format(p="'N'", q=q, c=c, f=f)}
    real = {"staff": staff.format(p="'M'"), "sales": sales.format(p="'M'", q="'M'", c="i", f="")}
    renamed = lambda x: {t: sql.replace("1000 +", "5000 +") for t, sql in x.items()} | {"sales": x["sales"].replace("1000 +", "5000 +").replace("i AS sale_id", "i + 90000 AS sale_id")}
    good = compare(real, renamed(say()), check_copy)
    assert good["passed"], (good["verdict"], good["most_different"], failed(good))
    assert differs(compare(real, renamed(say(c="i, 77")), check_copy), "other rows than before")
    assert differs(compare(real, renamed(say(f=" * CASE WHEN i % 5 = 0 THEN 1.3 ELSE 1 END")), check_copy), "another number than before")
    leaked = {**renamed(say()), "sales": renamed(say())["sales"].replace("'N' || (5000 + 13 * (hash(i, 5)", "'M' || (1000 + 13 * (hash(i, 5)")}
    assert ("key", "sales", "helper") in failed(compare(real, leaked, check_copy))


def test_a_copy_with_persons_in_a_category():
    """A mail, a phone and a name that stand in many rows are no less a person."""
    origin = "['web', 'gwen.zark@example.com', '+49 170 5551234', 'Hannah Zarkowsky', 'shop', 'phone'][1 + i % 6]"
    say = lambda first, origin: {"tickets": f"SELECT {first} + i AS ticket_id, {origin} AS origin, 1 + hash(i) % 40 AS minutes FROM range(1200) t(i)"}
    assert ("names in a category", "tickets", "origin") in failed(compare(say(100, origin), say(70000, origin), check_copy))
    hidden = f"CASE WHEN i % 6 IN (1, 2, 3) THEN 'other' ELSE {origin} END"
    assert failed(compare(say(100, origin), say(70000, hidden), check_copy)) == set()


def test_the_same_values_at_another_place_are_named():
    """Nothing is known about the columns: codes given to other rows, words of a few rows, dates that never moved."""
    def say(sku, bay, day, note):
        return {"stock": f"SELECT i AS id, (1 + hash(i) % 900 / 100)::DECIMAL(6,2) AS price, {sku} AS sku, {bay} AS bay, {day} AS counted_on, {note} AS mood, i % 3 = 0 AS open FROM range(3000) t(i)"}
    real = say("'Q' || lpad((hash(i, 1) % 400 * 2311 % 100000)::VARCHAR, 5, '0') || 'x'", "CASE WHEN i % 700 = 3 THEN 'glass room' ELSE ['left', 'right'][1 + i % 2] END", "DATE '2024-01-01' + (400 * (hash(i, 4) % 1000 / 1000) ^ 2)::INTEGER", "'fine'")
    moved = {"stock": real["stock"].replace("'Q' ||", "'W' ||").replace("'glass room'", "'bay_other'").replace("DATE '2024-01-01' +", "DATE '2024-01-12' + (hash(i, 9) % 20)::INTEGER +").replace("i AS id", "i + 80000 AS id")}
    assert not [s for s in compare(real, moved, check_copy)["safe"] if s["what"] == "same values" and not s["passed"]]
    for column, old, new in [("sku", "'W' || lpad((hash(i, 1)", "'Q' || lpad((hash(i, 2)"), ("bay", "'bay_other'", "'glass room'"), ("counted_on", "DATE '2024-01-12' + (hash(i, 9) % 20)::INTEGER + (400 * (hash(i, 4)", "DATE '2024-01-01' + (400 * (hash(2999 - i, 4)")]:
        assert old in moved["stock"]
        assert ("same values", "stock", column) in failed(compare(real, {"stock": moved["stock"].replace(old, new)}, check_copy)), column


def test_missing_table_and_hidden_values(shops):
    result = judge(shops, "ALTER TABLE made.customers DROP email", drop=["returns"])
    assert not result["passed"] and any("table is missing" in x for x in result["most_different"])
    # values replaced by their places, as rows from a closed profile have them
    values = sample.open_profile()["tables"]["orders"]["columns"]["channel"]["values"]
    by_place = " ".join(f"WHEN '{v}' THEN 'channel_{i}'" for i, (v, _) in enumerate(values))
    hidden = judge(shops, f"UPDATE made.orders SET channel = CASE channel {by_place} END")
    assert hidden["passed"], hidden["most_different"]
    wrong = judge(shops, f"UPDATE made.orders SET channel = CASE channel {by_place.replace('_0', '_9').replace('_1', '_0').replace('_9', '_1')} END")
    assert differs(wrong, "rules", "discount is 0 when channel is channel_1")


def test_result_holds_no_real_value(shops):
    con, real = shops
    from profiler.pages import check_page
    result = judge(shops, "DROP TABLE made.customers; CREATE TABLE made.customers AS FROM main.customers")
    text = json.dumps(result, ensure_ascii=False) + check_page(result)
    for c in ("name", "email", "phone", "street", "note", "city", "segment"):
        for v, in con.execute(f"SELECT DISTINCT {c} FROM main.customers WHERE length({c}) > 3").fetchall():
            assert v not in text, c


def test_the_copy(shops):
    """One row for one row: codes instead of keys and names, dates moved, joins as before."""
    replace = """
        DROP TABLE made.customers; CREATE TABLE made.customers AS SELECT * REPLACE (num(id) AS id, code(name, 'P') AS name, code(email, 'm') || '@example.org' AS email, code(phone, '+99 ') AS phone,
            code(street, 'S') AS street, code(zip, 'Z') AS zip, "birth date" + 11 AS "birth date", CASE WHEN note = '' THEN '' WHEN note IS NOT NULL THEN 'text' END AS note) FROM main.customers;
        DROP TABLE made.orders; CREATE TABLE made.orders AS SELECT * REPLACE (code(order_id, 'O') AS order_id, num(customer_id) AS customer_id) FROM main.orders;
        DROP TABLE made.order_lines; CREATE TABLE made.order_lines AS SELECT * REPLACE (code(order_id, 'O') AS order_id, code(sku, 'A') AS sku) FROM main.order_lines;
        DROP TABLE made.products; CREATE TABLE made.products AS SELECT * REPLACE (code(sku, 'A') AS sku, CASE WHEN count(*) OVER (PARTITION BY "group") < 20 THEN 'group_other' ELSE "group" END AS "group") FROM main.products;
        DROP TABLE made.returns; CREATE TABLE made.returns AS SELECT * REPLACE (code(order_id, 'O') AS order_id) FROM main.returns;
        UPDATE made.customers SET created_at = created_at + INTERVAL 11 DAY;
        UPDATE made.orders SET ordered_at = ordered_at + INTERVAL 11 DAY, shipped_at = shipped_at + INTERVAL 11 DAY, "valid until" = "valid until" + INTERVAL 11 DAY;"""
    good = judge(shops, replace, checker=check_copy)
    assert good["safe_passed"], failed(good)
    assert good["passed"], good["most_different"]
    assert good["small_groups"]
    for damage, words in [("DELETE FROM made.orders WHERE rowid = 5", ["number of rows"]), ("UPDATE made.orders SET customer_id = 5 WHERE rowid < 3", ["orphans"]), ("UPDATE made.customers SET phone = NULL WHERE rowid < 2", ["phone", "nulls"])]:
        assert differs(judge(shops, replace + damage, checker=check_copy), *words), words
    kept = judge(shops, replace + "UPDATE made.customers SET id = (SELECT id FROM main.customers m WHERE m.created_at + INTERVAL 11 DAY = customers.created_at)", checker=check_copy)
    assert ("key", "customers", "id") in failed(kept)
    text = judge(shops, replace + "UPDATE made.customers SET note = (SELECT note FROM main.customers m WHERE m.created_at + INTERVAL 11 DAY = customers.created_at)", checker=check_copy)
    assert any("note" in f for f in failed(text))


def test_hard_tables():
    """Empty, one row, all null, NaN, infinite and far dates, nested types, long numbers, hard names: no crash, and equal is equal."""
    from profiler.ask import as_text, ask
    from profiler.pages import check_page, profile_page
    from profiler.profile import profile_table
    con = sources.connect()
    con.execute('''CREATE TABLE "od""d.t" AS SELECT i AS id, NULL::INTEGER AS nothing, 7 AS same, CASE i % 9 WHEN 0 THEN 'NaN'::DOUBLE WHEN 1 THEN 'inf'::DOUBLE ELSE i / 7 END AS "wert ä",
        CASE i % 5 WHEN 0 THEN TIMESTAMPTZ '1900-01-01 00:00+00' WHEN 1 THEN 'infinity'::TIMESTAMPTZ ELSE TIMESTAMPTZ '2025-01-01 00:00+02' + to_hours(i) END AS "select",
        [i, 2] AS list, {'a': i} AS struct, (i * 1234567890123456789::HUGEINT)::DECIMAL(38,2) AS big, repeat('x', 3000 + i) AS long, i % 2 = 0 AS yes, TIME '10:00' + to_minutes(i % 60) AS clock, uuid() AS u, 'a'::BLOB AS b
        FROM range(300) t(i)''')
    con.execute('CREATE TABLE empty AS FROM "od""d.t" LIMIT 0; CREATE TABLE one AS FROM "od""d.t" LIMIT 1')
    views = {'od"d.t': '"od""d.t"', "empty": '"empty"', "one": '"one"'}
    options = {"least": 20, "sample": None}
    profile = {"version": 1, "anonymized": False, "least": 20, "options": options, "left_out": [], "between": [], "over_time": {}, "tables": {t: profile_table(con, v, options) for t, v in views.items()}}
    for t in views:
        for c in profile["tables"][t]["columns"]:
            as_text(ask(profile, ["column", f"{t}.{c}"]))
        as_text(ask(profile, ["columns", t])), as_text(ask(profile, ["rules", t]))
    profile_page(profile)
    result = check(con, views, views, profile)
    json.dumps(result, allow_nan=False)
    check_page(result)
    assert result["alike_word"] == "very close" and not result["safe_passed"]


def test_plans_and_empty_lists_are_nobodys():
    """When a job runs and an empty list may stand on both sides of a copy, a sentence may not."""
    con = duckdb.connect()
    con.execute("""CREATE TABLE a AS SELECT CASE i % 4 WHEN 0 THEN i % 60 || ' 4 * * 1-5' WHEN 1 THEN 'USING CRON ' || i % 60 || ' 4 * * * Europe/Helsinki' WHEN 2 THEN '@daily' ELSE i || ' minutes' END AS plan,
        CASE i % 2 WHEN 0 THEN '[]' ELSE '-' END AS tags, 'Ask Anna about box ' || md5(i::VARCHAR) AS note FROM range(200) t(i)""")
    con.execute("CREATE TABLE b AS FROM a")
    text = {"kind": "text", "type": "VARCHAR"}
    found = personal_again(con, {"jobs": "a"}, {"jobs": "b"}, {"tables": {"jobs": {"columns": {"plan": text, "tags": text, "note": text}}}}, {})
    assert {f["columns"][0]: f["found"] for f in found} == {"plan": 0, "tags": 0, "note": 200}
    assert [f["columns"][0] for f in found if not f["passed"]] == ["note"]


@parametrize("form", ["csv", "json"])
def test_a_date_in_a_text_that_csv_gives_back_as_a_date(tmp_path, form):
    from profiler.__main__ import main
    duckdb.sql("SELECT i AS customer_id, 'w' || i || '@post.test' AS email, (DATE '1950-01-01' + (hash(i) % 15000)::INT)::VARCHAR AS birth_date, (DATE '2025-01-01' + (hash(i, 2) % 300)::INT)::VARCHAR AS joined FROM range(900) t(i)").write_parquet(str(tmp_path / "people.parquet"))
    assert main(["run", str(tmp_path / "people.parquet"), "-o", str(tmp_path / "out"), "--anonymize", "--format", form]) == 0
    assert (tmp_path / "out/made/LABEL.txt").read_text().startswith("ANONYMISED AND CHECKED")
