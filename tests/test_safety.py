"""Attacks on the anonymised profile: nasty invented tables, and a search for real values in the finished file."""
import copy
import json
import re

import pytest
import sample
from test_sample import check_shape

from profiler import facts, kinds, safety, sources
from profiler.profile import profile_sources

parametrize = pytest.mark.parametrize
fixture = pytest.fixture

STAFF = ["Petra Wimmer", "Ralf Oster", "Silke Brandl", "Kemal Ayd"]

NASTY = f"""
CREATE MACRO r(i, s) AS (hash(i::VARCHAR || s) % 1000003)::DOUBLE / 1000003;
CREATE TYPE mood AS ENUM ('fine', 'Enno Geheim');
CREATE TABLE people AS SELECT i AS customer_no, 40000 + i * 7 AS "PLZ", 'Vorname' || i || ' Nachname' || i AS "full name", 'p' || i || '@secret.example' AS e_mail,
  4915200000000 + i * 977 AS mobil, DATE '1950-01-01' + (i * 13)::INT AS geburtsdatum, CASE WHEN i = 7 THEN 'IS' WHEN i % 2 = 0 THEN 'DE' ELSE 'AT' END AS country,
  CASE WHEN i = 9 THEN 'sued us in 2024' WHEN i % 3 = 0 THEN 'web' ELSE 'shop' END AS source, CASE WHEN i % 5 = 0 THEN 'diabetes' ELSE 'none' END AS diagnosis,
  CASE WHEN i = 11 THEN 'Enno Geheim' ELSE 'fine' END::mood AS feeling, {{'anna_amsel': i, 'b': 2}} AS extra, ['tag' || i] AS tags,
  CASE WHEN i = 13 THEN 9876543.21 ELSE 2000 + i % 900 END AS salary, 'Lives alone, call after ' || i AS note, 'ID' || i AS "select"
FROM range(1, 2001) t(i);
CREATE TABLE sales AS SELECT i AS sale_id, CASE WHEN i <= 300 THEN 7 ELSE 1 + i % 2000 END AS customer_no,
  CASE WHEN i <= 300 THEN 0.24 WHEN i % 2 = 0 THEN 0.19 ELSE 0.20 END::DECIMAL(4,2) AS rate, CASE WHEN i <= 300 THEN 'Reykjavik' WHEN i % 3 = 0 THEN 'Berlin' ELSE 'Wien' END AS place,
  CASE WHEN i <= 300 THEN 50000 + i * 1.01 ELSE 10 + r(i, 'a') * 90 END::DECIMAL(12,2) AS amount,
  ({STAFF})[1 + i % 4] AS channel_x, CASE WHEN i % 4 = 0 THEN 'boss@firm.example' ELSE 'desk' END AS queue,
  CASE WHEN i % 5 = 0 THEN '+49 171 2345678' WHEN i % 5 = 1 THEN 'yes' ELSE 'no' END AS reachable,
  (['Vorname1 Nachname1', 'Vorname2 Nachname2', 'Vorname3 Nachname3', 'other'])[1 + i % 4] AS slot,
  'Enno-' || i AS ref, r(i, 'w') * 9 AS weight_a, r(i, 'v') * 5 AS weight_b, CASE WHEN i <= 5 THEN TIMESTAMP '1999-09-09 09:09:09' ELSE TIMESTAMP '2024-01-01' + to_seconds((r(i, 't') * 3e7)::BIGINT) END AS sold_at,
  CASE WHEN i <= 30 THEN DATE '1888-08-08' WHEN i <= 35 THEN DATE '9998-01-01' ELSE DATE '2024-05-05' + (i % 100)::INT END AS due
FROM range(1, 9001) t(i);
CREATE TABLE family AS SELECT i AS id, 'Kind' || i AS child, 'Mia' AS favourite, 77.77 AS pocket_money FROM range(1, 41) t(i);
CREATE TABLE ward AS SELECT 1 + i % 3 AS patient_id, 36.123 + i % 3 AS value_x, r(i, 'p') * 40 AS pulse, r(i, 'o') * 9 AS oxygen, r(i, 'w') * 7 AS wake, CASE i % 3 WHEN 0 THEN 'left' ELSE 'right' END AS side FROM range(3000) t(i);
COMMENT ON TABLE people IS 'Ask Enno Geheim before use';
COMMENT ON COLUMN people.source IS 'Enno Geheim filled this';
"""


def shop(sql):
    con = sources.connect("500MB", 2)
    con.execute(sql)
    return con, {t: sources.quote(t) for t, in con.execute("SELECT table_name FROM duckdb_tables() WHERE NOT temporary").fetchall()}


@fixture(scope="module")
def nasty():
    con, views = shop(NASTY)
    open_ = profile_sources(con, views, {})
    return con, views, open_, profile_sources(con, views, {"anonymize": True})


def found(con, views, closed, least=20):
    """Independent of safety: every text of the tables with fewer than `least` rows, searched as a word in the file."""
    file = " " + re.sub(r"[^\w@.+-]+", " ", json.dumps(closed, ensure_ascii=False)).lower() + " "
    names = {n.lower() for t, x in closed["tables"].items() for n in (t, *x["columns"])}
    hits = set()
    for t, view in views.items():
        for c, x in closed["tables"][t]["columns"].items():
            if x["type"] in ("VARCHAR", "BIGINT", "INTEGER") and (x["type"] == "VARCHAR" or x["kind"] in safety.NO_VALUES):
                for v, in con.execute(f"SELECT lower({sources.quote(c)}::VARCHAR) FROM {view} GROUP BY 1 HAVING count(*) < {least}").fetchall():
                    # short numbers stand in every file: shares, places, counts
                    if v and len(v) > (5 if v.isdigit() else 3) and v not in names and f" {re.sub(r'[^\w@.+-]+', ' ', v).strip()} " in file:
                        hits.add((t, c, v))
    return hits


def test_no_rare_value_and_no_person_in_the_file(nasty):
    con, views, open_, closed = nasty
    check_shape(open_)
    check_shape(closed)
    assert closed["checked"]["against_real_data"] is True
    assert found(con, views, open_) and not found(con, views, closed)
    text = json.dumps(closed, ensure_ascii=False)
    for secret in [*STAFF, "Geheim", "Enno", "boss@", "2345678", "Vorname", "Reykjavik", "sued", "9876543", "1999-09", "9998", "anna_amsel", "77.77", "Mia", "diabetes", "IS\""]:
        assert secret not in text, secret


def test_one_person_with_many_rows_stays_hidden(nasty):
    """Customer 7 holds 300 of 9,000 sales: enough rows for a value, for the highest amounts, for 0.99 of the spread."""
    closed = nasty[3]["tables"]["sales"]["columns"]
    assert [v for v, _ in closed["place"]["values"] if v] == ["Wien", "Berlin"]
    assert [v for v, _ in closed["rate"]["values"] if v] == [.19, .2] and closed["rate"]["numbers"]["ends"][1] == .2
    assert max(v for _, v in closed["amount"]["numbers"]["quantiles"]) < 1000
    assert max(v for _, v in nasty[2]["tables"]["sales"]["columns"]["amount"]["numbers"]["quantiles"]) > 50000
    assert closed["due"]["times"]["odd"] == []                                          # 1888-08-08 in 30 rows, all of customer 7
    assert nasty[3]["tables"]["ward"]["small"]                                          # 3,000 rows of three patients
    for table in nasty[3]["tables"].values():
        for x in table["within"].get("categories_numbers") or []:
            assert all(v < 60000 for g in x["groups"] for _, v in g["quantiles"] if not isinstance(v, str))


def test_highest_value_does_not_show(nasty):
    salary = nasty[3]["tables"]["people"]["columns"]["salary"]["numbers"]
    assert salary["ends"][1] < 3000


def test_kinds_look_at_values(nasty):
    kind = lambda t, c: nasty[2]["tables"][t]["columns"][c]["kind"]
    assert kind("sales", "channel_x") == "person" and kind("sales", "slot") == "person"          # names under an innocent name
    assert kind("people", "PLZ") == "address" and kind("people", "mobil") == "phone" and kind("people", "geburtsdatum") == "birth_date"
    assert kind("people", "diagnosis") == "health" and kind("people", "customer_no") == "key" and kind("sales", "customer_no") == "id"


def test_options(nasty):
    con, views, open_, _ = nasty
    closed = safety.clean_profile(open_, {"keep": ["people.full name", "PLZ", "source"], "hide": ["sales.amount", "place"]})
    columns = closed["tables"]["sales"]["columns"]
    assert "numbers" not in columns["amount"] and "values" not in columns["place"] and len(columns["place"]["codes"]) == 2
    assert "values" not in closed["tables"]["people"]["columns"]["full name"]
    assert sum(x.startswith("WARNING people.") for x in closed["left_out"]) == 2
    assert not any(x["number"] == "amount" for x in closed["tables"]["sales"]["within"]["categories_numbers"])
    with pytest.raises(safety.Refused):
        safety.clean_profile(open_, {"hide": ["amuont"]})
    with pytest.raises(safety.Refused):
        safety.clean_profile(open_, {"least": 50})
    # a kept comment with a name in it is found by the check against the tables
    kept = safety.close_and_check(con, views, open_, {"keep": ["people", "source"]})
    assert "Geheim" not in json.dumps(kept)


def test_few_patients_under_innocent_names():
    """40 patients with 100 rows each: every number and every place of the patient is one person."""
    con, views = shop("""CREATE TABLE visits AS SELECT i AS visit, 'P' || (i % 40) AS pat, (['Hepatitis', 'Influenza', 'Asthma'])[1 + (i % 40) % 3] AS result,
        (['Yildirim', 'Kowalczyk'])[1 + i % 2] AS zust, 'Frau ' || (['Uvi', 'Bexo'])[1 + i % 2] AS greeting, CASE WHEN i % 40 = 0 THEN 999.5 ELSE 100 + (i * 37 % 500) / 10 END AS dose,
        (i % 40) * 10007 AS insured, i % 6 AS room, (i * 7 % 90) / 10 AS a, (i * 11 % 90) / 10 AS b, CASE WHEN i % 40 = 3 THEN 'lab 7' ELSE 'lab 1' END AS lab FROM range(4000) t(i)""")
    closed = profile_sources(con, views, {"anonymize": True})
    x = closed["tables"]["visits"]["columns"]
    assert closed["shows_values_of"] == ["visits.lab"] and [v for v, _ in x["lab"]["values"]] == ["lab 1"]
    assert not x["pat"].get("codes") and not x["insured"].get("codes") and not x["insured"].get("numbers")
    assert x["dose"]["numbers"]["ends"][1] < 151 and x["room"]["values"]


def test_stand_in_dates_stay():
    con, views = shop("""CREATE TABLE contracts AS SELECT i AS contract_id, CASE WHEN i % 10 = 0 THEN DATE '9999-12-31' WHEN i < 9 THEN DATE '1812-01-05'
        ELSE DATE '2025-01-01' + (i % 300)::INT END AS valid_until, i % 7 AS a, i % 13 * 1.5 AS b, i % 11 AS c FROM range(3000) t(i)""")
    times = profile_sources(con, views, {"anonymize": True})["tables"]["contracts"]["columns"]["valid_until"]["times"]
    assert times["odd"] == [["9999-12-31", .1]] and times["odd_share"] == .1


def test_only_known_fields_pass():
    """Unknown fields at every level of the open profile, and texts where figures belong."""
    p = sample.open_profile()

    def poison(x):
        if isinstance(x, dict):
            for v in list(x.values()):
                poison(v)
            x["surprise"] = "Anna Amsel"
        elif isinstance(x, list):
            for v in x:
                poison(v)
    for t in p["tables"].values():
        t["surprise"] = "Anna Amsel"
        for c in t["columns"].values():
            poison(c)
            c["why"] = "looks like Anna Amsel"
        for part in t["within"].values():
            for x in part if isinstance(part, list) else []:
                poison(x)
                if "text" in x:
                    x["text"] = "Anna Amsel"
    poison(p["between"])
    p["surprise"] = p["made_at"] = "Anna Amsel"
    p["left_out"] = ["orders: Anna Amsel", "Anna Amsel"]
    p["options"]["surprise"] = "Anna Amsel"
    closed = safety.clean_profile(p, {})
    assert "Anna" not in json.dumps(closed) and "surprise" not in json.dumps(closed)
    check_shape(closed)


def test_sample_closes_and_keeps_its_rules():
    closed = safety.clean_profile(sample.open_profile(), {})
    check_shape(closed)
    w = closed["tables"]["orders"]["within"]
    assert w["sums"][0]["share"] == 1 and w["rules"][0]["text"] == "discount is 0 when channel is shop" and w["null_when"][0]["share"] == 1
    assert closed["between"][0]["found"] < 1 and closed["over_time"]["orders"]["changes"]
    with pytest.raises(safety.Refused):
        safety.clean_profile(closed, {})


def test_planted_values_are_found_and_taken_out(nasty):
    """check_against must find what a broken clean_profile would let through."""
    con, views, open_, closed = nasty
    places = {
        ("tables", "people", "columns", "source", "values", 0, 0): "sued us in 2024",
        ("tables", "sales", "columns", "amount", "numbers", "spikes"): [[50001.01, .1]],
        ("tables", "sales", "columns", "ref", "text", "prefix"): ["Enno-77", 1.0],
        ("tables", "sales", "columns", "place", "comment"): "asked Vorname33 Nachname33 about it",
        ("tables", "people", "columns", "customer_no", "values"): [[1, .5]],
        ("left_out", 0): "people: the row of p5@secret.example",
    }
    for path, value in places.items():
        broken = copy.deepcopy(closed)
        x = broken
        for k in path[:-1]:
            x = x[k]
        x[path[-1]] = value
        hits = safety.check_against(con, views, broken)
        assert hits, path
        assert "Vorname" not in json.dumps(hits) and "secret" not in json.dumps(hits)
        safety.take_out(broken, hits)
        assert not safety.check_against(con, views, broken), path


def test_small_cell_cannot_be_subtracted():
    """400 rows: 3 of a second value would be total minus the cell shown. Large counts hide it by their rounding."""
    gate = {"least": 20}
    every = lambda at: True
    small = safety._close_cells(gate, [[0, 0, .3925, 157], [0, 1, .0075, 3], [1, 0, .3, 120], [1, 1, .3, 120]], every, every)[0]
    assert [0, 0] not in [c[:2] for c in small] and [0, None] in [c[:2] for c in small]
    big = safety._close_cells(gate, [[0, 0, .40000, 400_000], [0, 1, .000003, 3], [1, 0, .3, 300_000], [1, 1, .299997, 299_997]], every, every)[0]
    assert [0, 0] in [c[:2] for c in big]


@parametrize("n", [1, 3, 1999, 2000, 123456])
def test_shares_never_round_to_never_or_always(n):
    for k in (0, 1, n // 2, n - 1, n):
        s = safety.near(k / n)
        assert (s == 0) == (k == 0) and (s == 1) == (k == n)


def test_no_limit_tells_about_one_person():
    """One customer has 300 orders and is the only one above 5000 and with the rate 0.24. All of them are slow, as many others are."""
    con, views = shop("""CREATE TABLE orders AS SELECT i AS order_id, CASE WHEN i <= 300 THEN 7 ELSE 1 + i % 2000 END AS customer_id,
        CASE WHEN i <= 300 THEN 5000 + i * 7 ELSE 10 + hash(i) % 900 END AS amount, CASE WHEN i <= 300 THEN 0.24 WHEN hash(i, 1) % 2 = 0 THEN 0.19 ELSE 0.20 END AS rate,
        CASE WHEN i <= 300 OR hash(i, 2) % 5 = 0 THEN 'slow' ELSE 'fast' END AS speed FROM range(1, 9001) t(i);
        CREATE TABLE customers AS SELECT i AS customer_id, 'P' || i AS first_name, 'Q' || i || 'son' AS last_name FROM range(1, 2001) t(i)""")
    open_, closed = (profile_sources(con, views, {"anonymize": a}) for a in (False, True))
    rules = lambda p: [k["value"] for x in p["tables"].values() for k in x["within"].get("limits") or []] + [k["value"] for c in p["cases"] for e in c["cases"] for k in e["when"] if "value" in k]
    assert any(v > 910 or .2 < v < 1 for v in rules(open_))
    assert not any(v > 910 or .2 < v < 1 for v in rules(closed)), rules(closed)


def test_single_values_that_must_not_show():
    column = {"kind": "category"}
    for v in ["Petra Wimmer", "Wimmer, Petra", "a.b@example.de", "write to a.b@example.de now", "+49 171 2345678", "0171/2345678", "DE89 3704 0044 0532 0130 00", "192.168.10.12", 4915212345678, "x" * 101]:
        assert not safety.allowed(v, 5000, column, 20), v
    for v in ["Credit Card", "New York", "paid", "2024-01-01", "A-12", 75, 4.9, True, "München", "too small"]:
        assert safety.allowed(v, 20, column, 20) and not safety.allowed(v, 19, column, 20), v
    assert kinds.could_be_persons(["Uwix Abcd", "Oleg Tarn", "Bixa Morn"]) and not kinds.could_be_persons(["Credit Card", "Bank Transfer", "Gift Card"])


def test_names_of_staff_under_harmless_columns():
    """Known from a personal column of the same sources, or only by their look. Things stay."""
    con, views = shop("""CREATE TABLE staff AS SELECT i AS staff_id, (['Vogt', 'Brandl', 'Kurzbein', 'Osterloh'])[1 + i % 4] || CASE WHEN i > 3 THEN 'er' || i ELSE '' END AS nachname FROM range(300) t(i);
        CREATE TABLE jobs AS SELECT i AS job_id, (['Team Vogt', 'Team Brandl', 'Team Kurzbein'])[1 + i % 3] AS label, (['web', 'shop', 'Zaraa Quint', 'Vogt', 'fair'])[1 + i % 5] AS origin,
          (['Okafor', 'Raman', 'Nkosi'])[1 + i % 3] AS desk, (['p.raman', 't.nkosi'])[1 + i % 2] AS who, (['priya raman', 'thandi nkosi', 'uwa adey'])[1 + i % 3] AS x1, (['Raman, P.', 'web'])[1 + i % 2] AS x2,
          (['Praxis Dr. Uvi Bexo', 'Tischlerei Bexo e.K.', 'Contoso GmbH'])[1 + i % 3] AS vendor, 'NKOSI-' || (i % 700) AS file_no, 'ORDER-' || (i % 700) AS order_no,
          (['Operation', 'Visite', 'Labor'])[1 + i % 3] AS service, (['Sales', 'Support', 'Marketing'])[1 + i % 3] AS team, (['credit card', 'bank transfer', 'in progress'])[1 + i % 3] AS paid_by, 'M' || (1000 + i % 30) AS made_with
        FROM range(3000) t(i);
        CREATE TABLE machines AS SELECT 'M' || (1000 + i) AS nr FROM range(200) t(i)""")
    open_ = profile_sources(con, views, {})
    for closed in (safety.clean_profile(open_, {}), safety.close_and_check(con, views, open_, {})):          # also without the tables
        text = json.dumps(closed["tables"], ensure_ascii=False)
        for name in ("Vogt", "Brandl", "Zaraa", "Okafor", "raman", "Raman", "Bexo", "NKOSI"):
            assert name not in text, name
        x = closed["tables"]["jobs"]["columns"]
        shown = {c: [v for v, _ in x[c].get("values") or [] if v] for c in x}
        assert shown["origin"] == ["fair", "shop", "web"] and len(shown["service"]) == len(shown["team"]) == len(shown["paid_by"]) == 3
        assert x["order_no"]["text"]["prefix"][0] == "ORDER-" and x["made_with"]["kind"] == "id"
    assert "Vogt" in json.dumps(safety.clean_profile(open_, {"keep": ["label"]}))


def test_figures_of_few_persons_stay_out():
    """Customer 7 has 300 of 9,000 orders: a country, a tax rate and a day of his own. Nobody shall see that something is missing, nor when."""
    con, views = shop("""CREATE TABLE customers AS SELECT i AS customer_id, 'Q' || i || 'son' AS last_name, CASE WHEN i = 7 THEN 'IS' WHEN i % 3 = 0 THEN 'AT' ELSE 'DE' END AS country FROM range(1, 10001) t(i);
        CREATE TABLE orders AS SELECT i AS order_id, CASE WHEN i <= 300 THEN 7 ELSE 8 + hash(i) % 9000 END AS customer_id, CASE WHEN i <= 300 THEN 'IS' WHEN i % 3 = 0 THEN 'AT' ELSE 'DE' END AS country,
          CASE WHEN i <= 300 THEN 0.24 WHEN i % 3 = 0 THEN 0.2 ELSE 0.19 END AS rate, CASE WHEN i <= 300 THEN 'IS' WHEN i % 5 = 0 THEN 'pickup' ELSE 'parcel' END AS way,
          CASE WHEN i <= 60 THEN TIMESTAMP '2025-09-14 03:00:00' WHEN i <= 260 THEN TIMESTAMP '2024-06-03 12:00:00' ELSE TIMESTAMP '2024-01-01 08:00:00' + to_hours((hash(i, 1) % 360 * 24 + hash(i, 2) % 10)::INT) END AS at
        FROM range(1, 9001) t(i)""")
    closed = profile_sources(con, views, {"anonymize": True})
    for t, c in (("customers", "country"), ("orders", "country"), ("orders", "rate"), ("orders", "way")):
        x = closed["tables"][t]["columns"][c]
        assert x["rest"] == "few" and x["values_hidden"] == 0 and len(x["values"]) == 2 and sum(s for _, s in x["values"]) == pytest.approx(1, abs=.01), (t, c)
        assert x["distinct"] == 2, (t, c)
    way = closed["tables"]["orders"]["columns"]["way"]["text"]                          # IS beside pickup and parcel would show in patterns and case
    assert way["patterns"] == [["aaaaaa", 1]] and way["case"]["upper"] == 0
    times = closed["tables"]["orders"]["columns"]["at"]["times"]
    assert times["peaks"] == [] and times["hour"][3] == 0 and times["month"][8] < .12 and times["ends"][1] < "2025"
    assert closed["over_time"]["orders"]["rows"][-1][0] == "2024-12"


def test_a_key_that_nobody_calls_a_person():
    """90 badges, one of them alone uses the lift. Nine employees with 36 pay slips each."""
    con, views = shop("""CREATE TABLE entries AS SELECT i AS nr, 'B-' || (1000 + CASE WHEN i < 40 THEN 17 ELSE hash(i) % 90 END) AS badge, CASE WHEN i < 40 THEN 'lift' WHEN i % 2 = 0 THEN 'front' ELSE 'side' END AS door FROM range(5000) t(i);
        CREATE TABLE payroll AS SELECT i % 9 AS employee_id, DATE '2022-01-01' + to_months((i // 9)::INT) AS paid_on, ([2411.5, 2893.1, 3127.8, 3355.2, 3710.9, 4288.4, 4905.6, 5512.3, 9120.7])[1 + i % 9] AS salary FROM range(324) t(i);
        CREATE TABLE log AS SELECT i AS nr, 'A' || (i % 5) AS code_x, i % 7 AS n FROM range(500) t(i)""")
    closed = profile_sources(con, views, {"anonymize": True})
    assert [v for v, _ in closed["tables"]["entries"]["columns"]["door"]["values"]] == ["front", "side"] and "lift" not in json.dumps(closed)
    salary = closed["tables"]["payroll"]["columns"]["salary"]
    assert "numbers" not in salary and "values" not in salary and "2411" not in json.dumps(closed)


def test_spread_of_a_group_counts_its_owners():
    s = {"quantiles": [[p, 100 + 100 * p] for p in safety.P], "ends": [101, 199], "safe_ends": [110, 190]}
    assert safety.close_spread(s, 120, 20, owners=5) is None and safety.close_spread(s, 5000, 20, owners=None)
    twelve = dict(safety.close_spread(s, 1200, 20, owners=12)["quantiles"])
    assert twelve[.3] == 110 and twelve[.5] == 150 and twelve[.7] == 190
    del s["safe_ends"]
    assert safety.close_spread(s, 1200, 20, owners=12)["ends"] == [150, 150]                     # nothing measured by person: only the middle is sure
    cells = [[0, 0, .5, 500, 60], [0, 1, .2, 200, 3], [0, 2, .1, 100, 1], [1, 0, .2, 200, 50]]
    assert [c[:2] for c in safety._close_cells({"least": 20}, cells, lambda at: True, lambda at: True)[0]] == [[0, 0], [1, 0]]


def test_salaries_of_a_small_department():
    """Five people of Legal with 24 pay slips each: their quantiles would be their salaries."""
    con, views = shop("""CREATE TABLE payroll AS SELECT i % 300 AS employee_id, CASE WHEN i % 300 < 5 THEN 'legal' WHEN i % 300 < 100 THEN 'sales' ELSE 'other' END AS department,
        CASE WHEN i % 300 < 5 THEN 4000 + 311 * (i % 300) ELSE 2000 + 10 * (i % 300) END AS salary, i // 300 AS month_no FROM range(7200) t(i)""")
    closed = profile_sources(con, views, {"anonymize": True})["tables"]["payroll"]
    assert len(closed["columns"]["department"]["values"]) == 3
    assert [g["at"] for x in closed["within"]["categories_numbers"] if (x["category"], x["number"]) == ("department", "salary") for g in x["groups"]] == [0, 1]


def test_no_quantile_of_one_person():
    """Customer 7 has 75 of 1,500 rows with the same total: 0.95 of the spread would be this figure."""
    con, views = shop("""CREATE TABLE sales AS SELECT i AS nr, CASE WHEN i < 75 THEN 7 ELSE 8 + i % 700 END AS customer_id, CASE WHEN i < 75 THEN 6283.68 WHEN i < 90 THEN 9000 + i ELSE (hash(i) % 90000) / 100 END::DOUBLE AS total FROM range(1500) t(i)""")
    values = [v for _, v in profile_sources(con, views, {"anonymize": True})["tables"]["sales"]["columns"]["total"]["numbers"]["quantiles"]]
    assert 6280 not in values and values == sorted(values) and values[13] < 900


def test_a_hidden_column_is_not_told_by_a_rule():
    con, views = shop("CREATE TABLE parcels AS SELECT i AS id, i % 97 / 10 AS weight, 731 + 2.5 * (i % 97 / 10) AS secret_fee, i % 5 AS x FROM range(3000) t(i)")
    open_ = profile_sources(con, views, {})
    assert open_["tables"]["parcels"]["within"]["sums"]
    closed = safety.clean_profile(open_, {"hide": ["secret_fee"]})
    assert "731" not in json.dumps(closed) and "parcels.secret_fee: rules that would give it away" in closed["left_out"]


def test_no_person_as_a_column_name():
    con, views = shop("""CREATE TABLE a AS SELECT i AS id, 'p' || i || '@firm.example' AS mail FROM range(300) t(i); CREATE TABLE b AS SELECT i AS "p7@firm.example" FROM range(300) t(i)""")
    with pytest.raises(safety.Refused) as e:
        profile_sources(con, views, {"anonymize": True})
    assert "p7" not in str(e.value)
    con, views = shop("""CREATE TABLE a AS SELECT i AS id, 'Uwix Quint' || chr((97 + i % 26)::INT) || chr((97 + i // 26)::INT) AS name FROM range(300) t(i); CREATE TABLE b AS SELECT i AS "Uwix Quintba" FROM range(300) t(i)""")
    with pytest.raises(safety.Refused):
        profile_sources(con, views, {"anonymize": True})


def test_second_check_sees_ends_and_periods(nasty):
    con, views, _, closed = nasty
    times = [[p, "1998-08-08" if p == 0 else v] for p, v in closed["tables"]["sales"]["columns"]["sold_at"]["times"]["quantiles"]]
    places = {
        ("tables", "people", "columns", "salary", "numbers"): lambda x: x | {"quantiles": [[p, 9876543 if p == 1 else v] for p, v in x["quantiles"]], "ends": [x["ends"][0], 9876543]},
        ("tables", "people", "columns", "salary", "numbers", "ends"): lambda x: [x[0], 9876543],
        ("tables", "sales", "columns", "sold_at", "times"): lambda x: x | {"quantiles": times, "ends": ["1998-08-08", x["ends"][1]]},
        ("tables", "sales", "columns", "sold_at", "times", "peaks"): lambda x: [["1998-08-08", .01]],
        ("over_time", "sales", "rows"): lambda x: [["1998-08", None], *x],
        ("tables", "sales", "columns", "place", "why"): lambda x: "Reykjavik",
        ("tables", "sales", "columns", "place", "type"): lambda x: "Reykjavik",
        ("tables", "sales", "keys"): lambda x: [["Reykjavik"]],
    }
    for path, change in places.items():
        broken = copy.deepcopy(closed)
        x = broken
        for k in path[:-1]:
            x = x[k]
        x[path[-1]] = change(x.get(path[-1]))
        assert safety.check_against(con, views, broken), path


def test_our_own_note_about_a_small_table_stays():
    con, views = shop("CREATE TABLE orders AS SELECT i AS order_id, i % 3 AS n FROM range(1, 501) t(i); CREATE TABLE depots AS SELECT i AS depot_no FROM range(40) t(i)")
    assert any("fewer than 100 rows" in x for x in profile_sources(con, views, {"anonymize": True})["left_out"])


def test_the_wider_rules_close_and_are_said():
    """Exceptions, bands, hidden columns that matter, blocks and near copies stay as figures of many rows and persons."""
    con, views = shop("""
        CREATE MACRO r(i, s) AS (hash(i || s) % 1000003)::DOUBLE / 1000003;
        CREATE TABLE stays AS SELECT i AS id, visit - ahead AS booked, visit, CASE WHEN r(i, 's') < CASE WHEN ahead > 30 THEN .15 ELSE .05 END THEN 'missed' ELSE 'came' END AS state,
          ['I10', 'S72', 'C50', 'J18'][1 + d] AS diagnose, CASE WHEN i % 8 = 0 THEN 'intensive' ELSE ['heart', 'bones', 'skin', 'inner'][1 + d] END AS ward,
          amount, kind, CASE WHEN kind = 'refund' THEN 0 ELSE round(amount * .02, 2) END AS fee
          FROM (SELECT i, DATE '2024-01-01' + (700 * r(i, 'v'))::INTEGER AS visit, (60 * r(i, 'a'))::INTEGER AS ahead, (4 * r(i, 'd'))::INTEGER % 4 AS d, (1000 + 90000 * r(i, 'm'))::INTEGER / 100 AS amount,
                CASE WHEN i % 40 = 0 THEN 'refund' ELSE 'payment' END AS kind FROM range(20000) g(i));
        CREATE TABLE sheet AS SELECT i AS id, """ + ", ".join(f"round(40 * r(i, 'mood') + 20 * r(i, 'q{k}') + CASE WHEN i % 3 = 0 THEN 30 ELSE 0 END, 1) AS q{k}" for k in range(66)) + """,
          ['calm', 'loud'][1 + (i % 3 = 0)::INTEGER] AS light FROM range(3000) g(i)""")
    closed = profile_sources(con, views, {"anonymize": True})
    check_shape(closed)
    w = closed["tables"]["stays"]["within"]
    band = next(x for x in w["bands"] if x["column"] == "state")
    assert band["by"] == {"first": "booked", "then": "visit", "unit": "day"} and band["groups"][0]["share"] != band["groups"][1]["share"]
    assert [x["exceptions"]["share"] for x in w["sums"] if x["column"] == "fee"] == [1]
    assert {"column": "ward", "on": "diagnose"}.items() <= next(x for x in w["depends"] if x["column"] == "ward").items()
    ranks = closed["tables"]["sheet"]["within"]["rank_correlation"]
    assert len(ranks["blocks"][0]["columns"]) == 66 and ranks["further"] and "I10" not in json.dumps(closed)
    said = facts.once(closed, facts.facts(closed))
    text = "\n".join(f["text"] + "\n" + "\n".join(f["details"]) for f in said)
    assert "the share of" in text and "days from booked to visit" in text and "all exceptions stand where kind is 'refund'" in text and "ward depends on diagnose, whose values are not shown" in text
    assert sum(f["sort"] == "correlation" and f["tables"] == ["sheet"] for f in said) == 1, "one block, one sentence"
    assert "sheet: rank correlation of 6 more columns: only the strongest partner is given" in closed["left_out"]
    for f in said:
        if f["sql"]:
            con.execute(f["sql"]).fetchone()


def test_few_persons_get_no_band_and_no_exception():
    gate = {"least": 20, "few": 5, "tables": {"t": {"columns": {c: {"kind": "number", "type": "DOUBLE", "numbers": {"ends": [0, 100]}} for c in "xy"}}}, "usable": {("t", "x"): set(), ("t", "y"): set()},
            "alone": {}, "behind": {}, "hidden": set(), "nobody": set(), "left_out": [], "options": {}}
    sizes = [{"from": None, "below": 40, "median": 9, "rows": 900, "owners": 90}, {"from": 40, "below": None, "median": 70, "rows": 300, "owners": 1}]
    band = {"column": "y", "measure": "median", "by": "x", "strength": .5, "groups": sizes}
    why = {"when": [{"column": "x", "op": ">=", "value": 40}], "share": 1.0, "rows": 300, "of_all": .99, "owners": 1}
    rule = {"column": "y", "equals": [[2, "*", "x"]], "share": .95, "rows": 1200, "tolerance": .01, "exceptions": why}
    closed = safety._close_rules(gate, {"bands": [band], "sums": [rule]}, "t")
    assert "bands" not in closed and "exceptions" not in closed["sums"][0]
    sizes[1]["owners"], why["owners"] = 60, 60
    closed = safety._close_rules(gate, {"bands": [band], "sums": [rule]}, "t")
    assert len(closed["bands"][0]["groups"]) == 2 and closed["sums"][0]["exceptions"]["of_all"] is None and closed["sums"][0]["exceptions"]["rest_few"]


def test_one_or_two_full_names_alone_in_a_column_are_no_words():
    assert kinds.could_be_persons(["Priya Raman", "Olu Brandy"]) and kinds.could_be_persons(["Meltem Zork"], "source")
    for words, name in ((["web", "Priya Raman"], ""), (["New York", "Los Angeles"], "city"), (["web", "shop"], ""), (["Berlin", "Hamburg"], "")):
        assert not kinds.could_be_persons(words, name), words
