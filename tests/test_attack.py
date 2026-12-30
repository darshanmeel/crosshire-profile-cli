"""Attacks on the copy: numbers of persons under other names, broken files, and labels that said too much."""
import json
import random
import shutil

import duckdb
import pytest

from profiler.__main__ import main
from profiler.label import CHECKED, FOUND, UNDECIDED, UNPROVEN, headings

parametrize = pytest.mark.parametrize
FIRSTS, LASTS = ["Greta", "Paul", "Ines", "Katrin", "Uwe"], ["Vanstadrok", "Lindgurster", "Zinhoverok", "Faltorpbram", "Quistorpen"]


def shop(folder, key_type="BIGINT", child="kundennummer", first=30_000_000, step=113_579, child_type=None):
    """600 customers with a name, 2,000 orders that point to them; some have no customer."""
    folder.mkdir(parents=True)
    con = duckdb.connect()
    con.execute(f"CREATE TABLE customers AS SELECT ({first} + i * {step} + hash(i) % {max(step - 1, 1)})::{key_type} AS kundennummer, {FIRSTS}[1 + i % 5] || ' ' || {LASTS}[1 + (i // 5) % 5] || chr(97 + (i // 25)::INT) AS name FROM range(600) t(i)")
    con.execute(f"""CREATE TABLE orders AS SELECT i AS order_id, CASE WHEN i % 50 > 0 THEN (SELECT kundennummer FROM customers LIMIT 1 OFFSET 0) END AS k, round(5 + (hash(i, 5) % 90000) / 100, 2) AS total FROM range(2000) t(i)""")
    con.execute("CREATE TABLE c AS SELECT row_number() OVER () - 1 AS n, kundennummer FROM customers")
    con.execute(f"COPY (SELECT order_id, CASE WHEN k IS NOT NULL THEN kundennummer END::{child_type or key_type} AS {child}, total FROM orders JOIN c ON n = hash(order_id, 7) % 600) TO '{folder}/orders.parquet'")
    con.execute(f"COPY customers TO '{folder}/customers.parquet'")
    return folder


def run(capsys, *args):
    code = main([str(a) for a in args])
    out = capsys.readouterr()
    return code, out.out, out.err


def seen(folder, child):
    con = duckdb.connect()
    joined = con.execute(f"SELECT count(*) FROM '{folder}/orders.parquet' o JOIN '{folder}/customers.parquet' c ON o.{child} = c.kundennummer").fetchone()[0]
    return joined, {float(v) for v, in con.execute(f"SELECT DISTINCT {child} FROM '{folder}/orders.parquet' WHERE {child} IS NOT NULL").fetchall()}


@parametrize("child, type_, first, step", [("kundennummer", "DECIMAL(14,2)", 1_000_000_000, 14_999_999), ("kundennummer", "DECIMAL(12,2)", 1_000_000_000, 14_999_999), ("kundennummer", "DOUBLE", 30_000_000, 113_579),
                                                       ("auftraggeber", "BIGINT", 30_000_000, 113_579), ("bill_to", "BIGINT", 30_000_000, 113_579), ("amount", "BIGINT", 30_000_000, 113_579), ("value", "DECIMAL(14,2)", 1_000_000_000, 14_999_999)])
def test_numbers_of_customers_get_new_ones_whatever_the_column_is_called(tmp_path, capsys, child, type_, first, step):
    real = shop(tmp_path / "real", type_, child, first, step)
    code, out, err = run(capsys, "copy", real, "-o", tmp_path / "copy")
    assert code == 0 and CHECKED + ":" in out, out + err
    (joins, old), (kept, new) = seen(real, child), seen(tmp_path / "copy", child)
    assert joins == kept == 1960 and len(old & new) <= 2 and len(old) == len(new)
    assert run(capsys, "check", real, "--made", tmp_path / "copy", "--copy")[0] == 0


def test_what_is_unsure_needs_a_decision(tmp_path, capsys):
    real = shop(tmp_path / "real", child="buyer", first=1, step=1)                    # keys 1 to 600: a count could look the same
    code, out, _ = run(capsys, "copy", real, "-o", tmp_path / "a", "--json")
    said = json.loads(out)
    assert code == 4 and said["label"]["state"] == UNDECIDED and not said["may_be_shared"] and [f["where"] for f in said["label"]["found"]] == ["orders.buyer"]
    assert run(capsys, "check", tmp_path / "a", "--source", real)[0] == 4 and run(capsys, "check", real, "--made", tmp_path / "a", "--copy")[0] == 4
    assert run(capsys, "copy", real, "-o", tmp_path / "b", "--link", "orders.buyer=customers.kundennummer")[0] == 0
    assert seen(tmp_path / "b", "buyer")[0] == 1960 and len(seen(tmp_path / "b", "buyer")[1] & seen(real, "buyer")[1]) <= 2
    assert run(capsys, "copy", real, "-o", tmp_path / "c", "--hide", "buyer")[0] == 0 and not seen(tmp_path / "c", "buyer")[1]
    assert run(capsys, "copy", real, "-o", tmp_path / "d", "--keep", "orders.buyer")[0] == 0
    assert run(capsys, "check", tmp_path / "d", "--source", real)[0] == 4 and run(capsys, "check", tmp_path / "d", "--source", real, "--keep", "orders.buyer")[0] == 0
    assert run(capsys, "copy", real, "-o", tmp_path / "e", "--link", "orders.nobody=customers.kundennummer")[0] == 2


def test_accounts_in_a_column_of_amounts_and_a_label_that_names_every_column(tmp_path, capsys):
    (tmp_path / "real").mkdir()
    many = ", ".join(f"round((hash(i, {j}) % 9973) / 100, 2) AS wert_{j}" for j in range(45))
    duckdb.connect().execute(f"COPY (SELECT i AS id, {many}, 1000000000 + (hash(i, 99) % 8999999999)::BIGINT AS amount, make_timestamp(2024, 1 + i % 12, 1 + i % 28, (i % 24)::INT, (i % 60)::INT, 1.5) AS seen_at FROM range(1500) t(i)) TO '{tmp_path}/real/z.parquet'")
    code, out, _ = run(capsys, "copy", tmp_path / "real", "-o", tmp_path / "copy")
    text = (tmp_path / "copy/LABEL.txt").read_text()
    assert code == 4 and "z.amount" in text and "times of the day stay in: z.seen_at" in text
    assert all(f"z.wert_{j}" in text for j in range(45)) and all(f"z.wert_{j}" in out for j in range(45))


def test_headings_that_are_persons(tmp_path, capsys):
    assert headings({"t": ["Paul Vanstadrok", "month"]}) and headings({"t": ["month", "uwe", "olga", "paul"]})
    assert not headings({"t": ["january", "may", "june", "april", "order_id", "Net Amount", "Customer Name"], "customers": ["first_name", "grace"]})
    (tmp_path / "real").mkdir()
    duckdb.connect().execute(f"""COPY (SELECT i AS nr, (hash(i) % 900)::INT AS "Paul Vanstadrok", (hash(i, 1) % 900)::INT AS "Ines Zinhoverok" FROM range(400) t(i)) TO '{tmp_path}/real/sales.parquet'""")
    code, out, _ = run(capsys, "run", tmp_path / "real", "-o", tmp_path / "r", "--anonymize")
    assert code == 3 and out.count(FOUND + ":") == 2 and "names of the columns 2, 3" in out


def test_a_broken_line_is_no_small_table(tmp_path, capsys):
    head, rows = "id,name,betrag\n", [f"{i},Anna Peldam{i},{i}\n" for i in range(300)]
    broken = {"many": rows[:149] + ["149,Hedwig Q,12,zu,viel\n"] + rows[150:], "few": rows[:149] + ["149,Hedwig Q\n"] + rows[150:],
              "quote": [f'{i},"Anna Peldam{i}",{i}\n' for i in range(100)] + ['100,"Hedwig Q,12\n'] + [f'{i},Anna,{i}\n' for i in range(101, 200)] + ['200,"Bert",3\n']}
    for name, lines in broken.items():
        (tmp_path / f"{name}.csv").write_text(head + "".join(lines))
        code, _, err = run(capsys, "profile", tmp_path / f"{name}.csv", "-o", tmp_path / "p.json", "--anonymize")
        assert code == 1 and "Hedwig" not in err and "Error" in err and not (tmp_path / "p.json").exists(), name
    (tmp_path / "fine.csv").write_text(head + "".join(f'{i},"Anna\nsecond, line\nthird",{i}\n' for i in range(300)))
    assert run(capsys, "profile", tmp_path / "fine.csv", "-o", tmp_path / "p.json", "--anonymize")[0] == 0
    assert json.loads((tmp_path / "p.json").read_text())["tables"]["fine"]["rows"] == 300


def test_no_way_around_to_the_source_and_no_label_for_other_files(tmp_path, capsys):
    real = shop(tmp_path / "real")
    before = (real / "customers.parquet").read_bytes()
    for command in (["copy", real / "customers.parquet", "-o", real / "new/.."], ["copy", real, "-o", tmp_path / "x/../real"], ["copy", real, "-o", tmp_path]):
        code, _, err = run(capsys, *command)
        assert code == 2 and "Nothing was written" in err
    assert (real / "customers.parquet").read_bytes() == before and not (real / "new").exists()
    assert run(capsys, "copy", real, "-o", tmp_path / "copy")[0] == 0
    (tmp_path / "copy/orders.parquet").write_bytes((real / "orders.parquet").read_bytes())
    code, out, _ = run(capsys, "check", tmp_path / "copy")
    assert code == 3 and UNPROVEN in out and "not the ones" in out and CHECKED not in (tmp_path / "copy/LABEL.txt").read_text()
    (tmp_path / "copy/inner").mkdir()
    (tmp_path / "copy/inner/orders.parquet").write_bytes(before)
    code, _, err = run(capsys, "check", tmp_path / "copy", "--source", real)
    assert code == 2 and "more tables" in err


def test_the_same_number_gets_the_same_code_in_every_batch():
    import numpy as np
    from profiler.anonymize import code_numbers
    job, c = {"secret": b"x" * 32}, {"bits": 31, "limit": 10 ** 12, "group": "g"}
    rng = random.Random(1)
    some = np.array([rng.randrange(10 ** k) for k in range(1, 19) for _ in range(300)] + [10 ** 12 - 1, 2 ** 31, 2 ** 31 - 1])
    all_ = code_numbers(job, c, some)
    assert len(set(all_.tolist())) == len(set(some.tolist())) and max(all_[some < 10 ** 12]) < 10 ** 12
    assert [int(code_numbers(job, c, some[i:i + 1])[0]) for i in range(0, len(some), 97)] == all_[::97].tolist()


def test_a_key_as_number_and_as_text(tmp_path, capsys):
    """1001 and '1001' stay one customer, each in its own type; '01001' does not, and the command says so."""
    con = duckdb.connect()
    for name, form in (("plain", "k::VARCHAR"), ("zeros", "lpad(k::VARCHAR, 9, '0')")):
        (tmp_path / name).mkdir()
        con.execute(f"CREATE OR REPLACE TABLE c AS SELECT i, (30000000 + i * 113579)::BIGINT AS k FROM range(600) t(i)")
        con.execute(f"COPY (SELECT k AS customer_id, 'Greta Vanstadrok' || chr((97 + i // 25)::INT) || chr((97 + i % 25)::INT) AS full_name FROM c) TO '{tmp_path}/{name}/customers.parquet'")
        con.execute(f"COPY (SELECT j AS order_id, CASE WHEN j % 50 > 0 THEN {form} END AS customer_id FROM range(2000) o(j) JOIN c ON c.i = hash(j, 3) % 600) TO '{tmp_path}/{name}/orders.parquet'")
        code, out, _ = run(capsys, "copy", tmp_path / name, "-o", tmp_path / f"{name} copy")
        joined = con.execute(f"SELECT count(*) FROM '{tmp_path}/{name} copy/orders.parquet' o JOIN '{tmp_path}/{name} copy/customers.parquet' c ON o.customer_id = c.customer_id::VARCHAR").fetchone()[0]
        again = con.execute(f"SELECT count(*) FROM '{tmp_path}/{name} copy/orders.parquet' SEMI JOIN '{tmp_path}/{name}/orders.parquet' USING (customer_id)").fetchone()[0]
        assert code == 0 and again <= 5 and (joined == 1960 and "WARNING" not in out if name == "plain" else joined < 10 and "lost in the copy" in out), out
    assert run(capsys, "check", tmp_path / "plain", "--made", tmp_path / "plain copy", "--copy")[0] == 0


def write_tables(folder, **tables):
    folder.mkdir()
    for name, sql in tables.items():
        duckdb.sql(sql).write_parquet(str(folder / f"{name}.parquet"))
    return folder


NAMES = "'Greta Vanstadrok' || chr((97 + i // 25)::INT) || chr((97 + i % 25)::INT)"


def test_rows_without_their_label_are_of_unknown_origin(tmp_path, capsys):
    """A copy without its LABEL.txt looks like made rows. Nobody may call it shareable then, also not at the second check."""
    src = write_tables(tmp_path / "src", customers=f"SELECT 40000000 + i * 7919 AS customer_id, {NAMES} AS full_name FROM range(600) t(i)")
    assert run(capsys, "copy", src, "-o", tmp_path / "copy")[0] == 0
    (tmp_path / "copy/LABEL.txt").unlink()
    (tmp_path / "moved").mkdir()
    shutil.copy(tmp_path / "copy/customers.parquet", tmp_path / "moved")
    for out in (tmp_path / "copy", tmp_path / "copy", tmp_path / "moved/customers.parquet"):
        code, said, _ = run(capsys, "check", out, "--source", src, "--json")
        said = json.loads(said)
        assert code == 3 and not said["may_be_shared"] and said["label"]["state"] == "NOT PROVEN" and "how these rows were made" in said["label"]["text"]
    assert run(capsys, "run", src, "-o", tmp_path / "r", "--anonymize")[0] == 0
    assert json.loads(run(capsys, "check", tmp_path / "r/made", "--source", src, "--json")[1])["may_be_shared"]
    assert json.loads(run(capsys, "check", tmp_path / "r/made/customers.parquet", "--source", src / "customers.parquet", "--json")[1])["may_be_shared"]


def test_accounts_in_amount_with_one_wrong_value(tmp_path, capsys):
    cents = write_tables(tmp_path / "cents", buchung="SELECT i AS id, CASE WHEN i = 7 THEN 12.5 ELSE 3000000000 + hash(i) % 6000000000 END::DOUBLE AS amount FROM range(2000) t(i)")
    dense = write_tables(tmp_path / "dense", customers=f"SELECT 10001 + i AS customer_id, {NAMES} AS full_name FROM range(600) t(i)", orders="SELECT i AS order_id, (10001 + hash(i) % 600)::BIGINT AS amount FROM range(2000) t(i)")
    for src, where in ((cents, "buchung.amount"), (dense, "orders.amount")):
        code, out, _ = run(capsys, "copy", src, "-o", tmp_path / f"{src.name} copy", "--json")
        assert code == 4 and [x["where"] for x in json.loads(out)["label"]["found"]] == [where]


def test_german_measures_are_not_asked_about(tmp_path, capsys):
    grown = lambda k, most: f"(exp(ln({most}) * (.35 + .65 * (hash(i, {k}) % 100000) / 100000)))::BIGINT AS"
    src = write_tables(tmp_path / "src", werte=f"SELECT i AS id, {grown(1, 9e8)} umsatz, {grown(2, 4e6)} einwohner, {grown(3, 9e7)} dauer_ms, {grown(4, 9e7)} gehalt_cent, {grown(5, 4e6)} km_stand, {grown(6, 9e6)} punkte, {grown(7, 9e6)} flaeche, "
                       "(100000 + hash(i, 8) % 800000)::BIGINT AS kaufpreis, (hash(i, 9) % 90000000000)::BIGINT AS bytes, (400000000 + hash(i, 10) % 500000000)::BIGINT AS merkmal FROM range(3000) t(i)")
    code, out, _ = run(capsys, "copy", src, "-o", tmp_path / "copy", "--json")
    said = json.loads(out)
    assert {x["where"] for x in said["label"]["found"]} <= {"werte.kaufpreis", "werte.bytes"}
    assert "Replaced by codes because of their shape, not of their name: werte.merkmal." in said["label"]["text"] and any("werte.merkmal" in x for x in said["notes"])


@parametrize("heads, fails", [(["umsatz_anna_weber"], True), (["AnnaWeber"], True), (["umsatz_anna", "umsatz_peter", "umsatz_julia"], True),
                              (["qty_white", "qty_black", "qty_brown", "max_temp", "max_wind", "max_load", "april_sales", "may_sales"], False)])
def test_names_inside_headings(tmp_path, capsys, heads, fails):
    src = write_tables(tmp_path / "src", umsatz="SELECT i AS monat, " + ", ".join(f"(hash(i, {k}) % 90000) / 100.0 AS {h}" for k, h in enumerate(heads)) + " FROM range(600) t(i)")
    code, out, _ = run(capsys, "profile", src, "-o", tmp_path / "p.json", "--anonymize", "--json")
    assert (code, json.loads(out)["may_be_shared"]) == ((3, False) if fails else (0, True))


def test_a_name_in_the_name_of_a_table(tmp_path, capsys):
    src = write_tables(tmp_path / "src", Akte_Anna_Weber="SELECT i AS id, i % 7 AS art FROM range(600) t(i)")
    assert run(capsys, "copy", src, "-o", tmp_path / "copy")[0] == 3


def test_a_text_key_under_another_name(tmp_path, capsys):
    src = write_tables(tmp_path / "src", customers=f"SELECT 40000000 + i * 7919 AS customer_id, {NAMES} AS full_name FROM range(600) t(i)",
                       orders="SELECT i AS order_id, (40000000 + hash(i) % 600 * 7919)::VARCHAR AS besteller, i % 90 / 4 AS total FROM range(2000) t(i)")
    code, out, _ = run(capsys, "copy", src, "-o", tmp_path / "copy")
    joined = duckdb.sql(f"SELECT count(*) FROM '{tmp_path}/copy/orders.parquet' o JOIN '{tmp_path}/copy/customers.parquet' c ON o.besteller = c.customer_id::VARCHAR").fetchall()[0][0]
    assert code == 0 and joined == 2000, out
    con = duckdb.connect()
    (tmp_path / "broken").mkdir()
    con.execute(f"COPY (SELECT * REPLACE ((besteller::BIGINT + 1)::VARCHAR AS besteller) FROM '{tmp_path}/copy/orders.parquet') TO '{tmp_path}/broken/orders.parquet'")
    shutil.copy(tmp_path / "copy/customers.parquet", tmp_path / "broken")
    assert run(capsys, "check", src, "--made", tmp_path / "broken", "--copy")[0] == 3


def test_wrong_links_and_names_are_refused(tmp_path, capsys):
    src = write_tables(tmp_path / "src", customers=f"SELECT 40000000 + i * 7919 AS customer_id, {NAMES} AS full_name FROM range(600) t(i)", orders="SELECT i AS order_id, 100000 + i * 13 AS amount FROM range(2000) t(i)")
    for link in ("orders.amount=customers.customer_id", "customers.customer_id=customers.customer_id"):
        assert run(capsys, "copy", src, "-o", tmp_path / "copy", "--link", link)[0] == 2
    assert run(capsys, "copy", src, "-o", tmp_path / "copy", "--keep", "amount")[0] == 0
    assert run(capsys, "check", tmp_path / "copy", "--source", src, "--keep", "amuont")[0] == 2


def test_csv_with_long_texts_and_with_a_lost_heading(tmp_path, capsys):
    """Text over several lines is fine. A heading that does not fit its lines is not: the columns would lose their names."""
    import csv
    with open(tmp_path / "payload.csv", "w", newline="") as f:
        csv.writer(f).writerows([["id", "payload"], *([i, json.dumps({"a": i, "b": [1, 2, 3], "c": "x"}, indent=1)] for i in range(300))])
    (tmp_path / "mini.csv").write_text('id,comment\n1,"Hello, you\nthis is good, really\nbye, bye"\n2,ok\n3,fine\n')
    for name in ("payload", "mini"):
        assert run(capsys, "profile", tmp_path / f"{name}.csv", "-o", tmp_path / f"{name}.json", "--anonymize")[0] == 0
    lines = [f"{i},Greta {i},{i % 9}\n" for i in range(200)]
    lines[50], lines[90] = '50,"Greta 50,5\n', '90,Paul 90",4\n'                    # the quote closes 40 lines later, and before a comma
    (tmp_path / "late.csv").write_text("id,name,level\n" + "".join(lines))
    assert run(capsys, "profile", tmp_path / "late.csv", "-o", tmp_path / "l.json", "--anonymize")[0] == 1
    (tmp_path / "staff.csv").write_text("id,name,points\n" + "".join(f"{i},{('Lindgurster', 'Osterbrunk')[i % 2]}, Greta,{i % 90}\n" for i in range(400)))
    assert run(capsys, "profile", tmp_path / "staff.csv", "-o", tmp_path / "s.json", "--anonymize")[0] == 1


@parametrize("child_type, share, warned", [("BIGINT", .02, False), ("BIGINT", .1, False), ("VARCHAR", .05, False), ("DOUBLE", .02, False), ("BIGINT", .35, True)])
def test_orphans_do_not_end_a_join(tmp_path, capsys, child_type, share, warned):
    """Each orphan is a value of its own, so a few rows are many of the different values."""
    src = write_tables(tmp_path / "src", people=f"SELECT 10000000 + i * 7919 AS person_id, {NAMES} AS full_name FROM range(800) t(i)",
                       orders=f"SELECT i AS order_id, (CASE WHEN hash(i, 3) % 100 < {share * 100} THEN 10000001 + i * 1571 ELSE 10000000 + hash(i) % 800 * 7919 END)::{child_type} AS buyer FROM range(4000) t(i)")
    code, out, err = run(capsys, "copy", src, "-o", tmp_path / "copy")
    joined = lambda folder: duckdb.sql(f"SELECT count(*) FROM '{folder}/orders.parquet' o JOIN '{folder}/people.parquet' p ON o.buyer::BIGINT = p.person_id").fetchall()[0][0]
    assert code == 0, out + err
    if warned:
        assert "WARNING orders.buyer looks like the key of people.person_id" in out and "--link orders.buyer=people.person_id" in out
        code, out, _ = run(capsys, "copy", src, "-o", tmp_path / "linked", "--link", "orders.buyer=people.person_id")
        assert code == 0 and "WARNING" not in out and joined(tmp_path / "linked") == joined(src)
    else:
        assert "WARNING" not in out and joined(tmp_path / "copy") == joined(src) > 3000


def test_links_of_a_small_profile_count_for_the_big_tables(tmp_path, capsys):
    real = shop(tmp_path / "real", child="buyer", first=1, step=1)
    assert run(capsys, "profile", real, "-o", tmp_path / "small.json", "--link", "orders.buyer=customers.kundennummer")[0] == 0
    assert run(capsys, "copy", real, "-o", tmp_path / "copy", "--link", tmp_path / "small.json")[0] == 0
    assert seen(tmp_path / "copy", "buyer")[0] == 1960
    (tmp_path / "other.json").write_text("{}")
    with pytest.raises(SystemExit):
        run(capsys, "copy", real, "-o", tmp_path / "no", "--link", tmp_path / "other.json")
    capsys.readouterr()
