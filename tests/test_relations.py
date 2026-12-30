"""Relations: every planted rule is found with its figure, and independent columns give (nearly) none."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
from examples.make_shop import make_shop
from profiler import profile, relations, sources
from test_sample import check_shape

fixture, parametrize = pytest.fixture, pytest.mark.parametrize
OPTIONS = {"least": 20}
FACTS = {f["id"]: f for f in json.loads((Path(__file__).parent.parent / "examples/truth.json").read_text())["facts"]}


def profiled(con, views):
    tables = {}
    for t, view in views.items():
        tables[t] = profile.profile_table(con, view, OPTIONS)
        tables[t]["within"] = relations.within(con, view, tables[t]["columns"], OPTIONS)
    return {"version": 1, "anonymized": False, "least": 20, "options": OPTIONS, "tables": tables, "left_out": [],
            "between": relations.between(con, views, tables, OPTIONS), "over_time": relations.over_time(con, views, tables, OPTIONS),
            "checked": {"against_real_data": False, "text_values_tried": 0}}


def small(sql):
    """The profile of one table made by a query."""
    con = sources.connect()
    con.execute(f"CREATE TABLE t AS {sql}")
    return con, profiled(con, {"t": '"t"'})


def pick(entries, **wanted):
    found = [e for e in entries or [] if all(e.get(k) == v for k, v in wanted.items())]
    return found[0] if found else None


@fixture(scope="module")
def shop(tmp_path_factory):
    folder = tmp_path_factory.mktemp("shop")
    make_shop(folder)
    con = sources.connect()
    return profiled(con, sources.open_sources(con, [str(folder)]))


def place(shop, table, column, value):
    return [v for v, _ in shop["tables"][table]["columns"][column]["values"]].index(value)


def link(shop, child, *cols):
    return next(b for b in shop["between"] if b["from"] == [child, *cols])


def test_shape(shop):
    check_shape(shop)


def test_sums_and_products(shop):
    w = {t: x["within"] for t, x in shop["tables"].items()}
    assert {x["column"]: x["text"] for x in w["orders"]["sums"]} == {
        "discount": "goods_total * discount_rate", "total": "goods_total + shipping_fee + tax - discount",
        "tax": "goods_total * tax_rate + shipping_fee * tax_rate - discount * tax_rate"}
    line, = w["order_lines"]["sums"]
    assert line["column"] == "line_total" and {tuple(sorted(t, key=str)) for t in line["equals"]} == {
        ("*", "quantity", "unit_price"), ("*", "*", "-", "discount", "quantity", "unit_price")}
    cost, = w["shipments"]["sums"]
    assert sorted(map(str, cost["equals"])) == sorted(map(str, [[3.5], [0.4, "*", "weight_kg"], [10, "*", "express"]]))
    assert all(x["share"] == 1 for t in w.values() for x in t.get("sums", []))
    fees = {x["at"]: x["equals"] for x in w["payments"]["sums_when"]}
    assert fees == {place(shop, "payments", "method", "paypal"): [[0.35], [0.025, "*", "amount"]],
                    place(shop, "payments", "method", "card"): [[0.012, "*", "amount"]]}


def test_one_column_gives_another(shop):
    same = lambda t: {(x["from"], x["to"]) for x in shop["tables"][t]["within"]["same"] if x["share"] > .999}
    assert {("city", "country"), ("customer_group", "credit_limit")} <= same("customers")
    assert {("subcategory", "category"), ("category", "warranty_months")} <= same("products")
    assert ("country", "tax_rate") in same("orders")
    values = lambda c: [v for v, _ in shop["tables"]["orders"]["columns"][c]["values"]]
    rates = pick(shop["tables"]["orders"]["within"]["same"], **{"from": "country"})["map"]
    assert {values("country")[a]: values("tax_rate")[b] for a, b in rates} == {"DE": .19, "AT": .2, "FR": .2, "CH": .081, "NL": .21, "IS": .24}


def test_dates_and_order(shop):
    w = shop["tables"]
    sent = pick(w["orders"]["within"]["order"], first="ordered_at", then="shipped_at")
    assert sent["share"] == 1 and sent["gap_seconds"]["quantiles"][-1][1] / 3600 <= 72
    late = pick(w["shipments"]["within"]["order"], first="shipped_at", then="delivered_at")
    assert 1 - late["share"] == pytest.approx(FACTS["delivered_before_shipped"]["expected"], abs=1e-4)
    clicks = pick(w["newsletter"]["within"]["order"], first="mails_clicked", then="mails_opened")
    assert clicks["share"] == 1 and clicks["ratio"]["quantiles"][-1][1] <= .5
    cost = pick(w["products"]["within"]["order"], first="cost", then="list_price")["ratio"]["quantiles"]
    assert .44 < cost[0][1] < .46 and .74 < cost[-1][1] < .76
    assert pick(w["orders"]["within"]["follows"], column="order_id", follows="ordered_at")["share"] == 1


def test_correlation(shop):
    def r(table, a, b):
        x = shop["tables"][table]["within"]["rank_correlation"]
        return x["matrix"][x["columns"].index(a)][x["columns"].index(b)]
    assert r("products", "list_price", "cost") == pytest.approx(FACTS["price_cost"]["expected"], abs=.01)
    assert r("support_tickets", "first_answer_minutes", "rating") == pytest.approx(FACTS["answer_rating"]["expected"], abs=.03)


def test_nulls(shop):
    w = {t: x["within"] for t, x in shop["tables"].items()}
    assert pick(w["customers"]["nulls_together"], columns=["street", "zip"])["share"] == 1
    for column, value in (("status", "open"), ("status", "cancelled"), ("channel", "store")):
        assert pick(w["orders"]["null_when"], column="shipped_at", when=column, at=place(shop, "orders", column, value))["share"] == 1
    for table, column, when, value in (("customers", "vat_id", "customer_group", "trade"), ("support_tickets", "line_no", "topic", "return"),
                                       ("support_tickets", "closed_at", "state", "closed")):
        shares = pick(w[table]["null_shares"], column=column, when=when)["shares"]
        assert {at: s for at, s, _ in shares} == {at: 0 if at == place(shop, table, when, value) else 1 for at, *_ in shares}
    fair = pick(w["newsletter"]["null_shares"], column="unsubscribed_at", when="signup_place")["shares"]
    assert 1 - dict((a, s) for a, s, _ in fair)[place(shop, "newsletter", "signup_place", "fair")] == pytest.approx(FACTS["fair_leaves"]["expected"], abs=1e-4)


def test_rules_and_thresholds(shop):
    w = {t: x["within"] for t, x in shop["tables"].items()}
    texts = {x["text"] for t in w.values() for x in t.get("rules", []) + t.get("limits", []) if x["share"] == 1}
    assert {"stock is 0 when active is false", "mails_opened is 0 when consent is false", "delivery_days is 1 when express is true",
            "channel is store when payment_method is cash", "fee is 0 when kind is refund", "discount_rate is 0.1 when customer_group is vip",
            "shipping_fee is 0 when channel is store", "shipping_fee is 0 when goods_total >= 75", "discount is 0.1 when quantity >= 10",
            "carrier is Heavyline when weight_kg > 30"} <= texts
    never = {x["text"] for t in w.values() for x in t.get("limits", []) if x["share"] == 0}
    assert {"status is never open when ordered_at < 2025-12-01T00:00:00", "shipping_fee is never 4.9 when ordered_at >= 2025-04-01T00:00:00"} <= never


def test_numbers_and_hours_inside_categories(shop):
    w = {t: x["within"] for t, x in shop["tables"].items()}
    by = lambda t, c, n: {g["at"]: g for g in pick(w[t]["categories_numbers"], category=c, number=n)["groups"]}
    price = by("products", "category", "list_price")
    low, high = (price[place(shop, "products", "category", c)]["quantiles"] for c in ("electronics", "grocery"))
    assert low[0][1] - high[-1][1] == pytest.approx(FACTS["price_bands"]["expected"])
    assert by("support_tickets", "priority", "first_answer_minutes")[place(shop, "support_tickets", "priority", "high")]["quantiles"][-1][1] == 59
    hours = {g["at"]: g for g in pick(w["orders"]["categories_times"], category="channel", time="ordered_at")["groups"]}
    store = hours[place(shop, "orders", "channel", "store")]
    assert sum(store["hour"][9:18]) == pytest.approx(1) and store["weekday"][6] == 0
    web = hours[place(shop, "orders", "channel", "web")]["hour"]
    assert web.index(max(web)) == 20
    assert pick(w["customers"]["groups"], kind="person")["columns"] == ["first_name", "last_name", "email"]


def test_foreign_keys(shop):
    found = {(*b["from"], "->", *b["to"]) for b in shop["between"]}
    assert found == {("orders", "customer_id", "->", "customers", "customer_id"), ("order_lines", "order_id", "->", "orders", "order_id"),
                     ("order_lines", "product_id", "->", "products", "product_id"), ("payments", "order_id", "->", "orders", "order_id"),
                     ("shipments", "order_id", "->", "orders", "order_id"), ("support_tickets", "customer_id", "->", "customers", "customer_id"),
                     ("support_tickets", "order_id", "->", "orders", "order_id"), ("newsletter", "email", "->", "customers", "email"),
                     ("support_tickets", "order_id", "line_no", "->", "order_lines", "order_id", "line_no")}
    buyer = link(shop, "orders", "customer_id")
    assert buyer["orphans"] == pytest.approx(FACTS["orders_customers"]["expected"], abs=1e-4)
    assert buyer["per_parent"]["none"] == pytest.approx(FACTS["customers_without_orders"]["expected"], abs=1e-4)
    assert buyer["time_order"] | {"share": 1} == buyer["time_order"] and buyer["time_order"]["parent"] == "registered_at"
    agree = {x["from"]: x["share"] for x in buyer["values_agree"]}
    assert agree["customer_group"] == 1 and agree["country"] == pytest.approx(FACTS["country_agrees"]["expected"], abs=1e-3)
    reader = link(shop, "newsletter", "email")
    assert reader["ignore_case"] and reader["found"] == pytest.approx(.7) and pick(reader["values_agree"], to="first_name")["share"] == 1
    parcel = link(shop, "shipments", "order_id")
    assert parcel["per_parent"]["only_when"][0] == {"filled": "shipped_at", "share": 1, "rows": 43967, "else": 0}
    assert pick(parcel["values_agree"], to="shipped_at")["share"] == 1


def test_rules_across_two_tables(shop):
    assert pick(link(shop, "order_lines", "order_id")["sums"], parent="goods_total", child="line_total", how="sum")["share"] == 1
    lines, buyer, ticket, paid = (link(shop, t, c)["joined"] for t, c in (
        ("order_lines", "order_id"), ("orders", "customer_id"), ("support_tickets", "customer_id"), ("payments", "order_id")))
    trade = pick(lines["categories_numbers"], category=["orders", "customer_group"], number=["order_lines", "quantity"])["groups"]
    trade = next(g for g in trade if g["at"] == place(shop, "orders", "customer_group", "trade"))["quantiles"]
    assert (trade[0][1], trade[-1][1]) == (4, 24)
    credit = pick(buyer["order_when"], first=["orders", "total"], then=["customers", "credit_limit"])
    assert credit["share"] == 1 and credit["at"] == place(shop, "orders", "payment_method", "invoice")
    assert "support_tickets.priority is high when customers.customer_group is vip" in {x["text"] for x in ticket["rules"]}
    texts = {x["text"] for x in paid["rules"] + paid["limits"]}
    assert {"orders.status is returned when payments.kind is refund", "payments.part is 1 when orders.total < 500"} <= texts
    garden = pick(link(shop, "order_lines", "product_id")["joined"]["categories_times"], category=["products", "category"])["groups"]
    garden = next(g for g in garden if g["at"] == place(shop, "products", "category", "garden"))["month"]
    assert sum(garden[3:8]) > .5


def test_over_time(shop):
    orders = shop["over_time"]["orders"]
    assert orders["column"] == "ordered_at" and sum(k for _, k in orders["rows"]) == 60000
    assert orders["growth_per_year"] == pytest.approx(FACTS["growth"]["expected"] - 1, abs=.001)
    assert orders["season"][11] / orders["season"][6] == pytest.approx(1.7 / .8, abs=.25)
    app = pick(orders["changes"], column="channel", at=place(shop, "orders", "channel", "app"))
    assert app["from"] == "2025-03" and (app["before"], app["after"]) == pytest.approx((.0965, .3518), abs=1e-3)
    assert pick(orders["changes"], column="shipping_fee", at=place(shop, "orders", "shipping_fee", 5.9))["from"] == "2025-04"


def test_independent_columns_give_nearly_nothing():
    parts = [f"round(1000 * r(i, 'n{k}'), 2)::DECIMAL(10,2) AS n{k}" for k in range(15)]
    parts += [f"floor({5 + k} * r(i, 'w{k}'))::INTEGER AS w{k}" for k in range(5)]
    parts += [f"'v' || floor({2 + k} * r(i, 'c{k}'))::INTEGER AS c{k}" for k in range(8)]
    parts += [f"TIMESTAMP '2024-01-01' + to_seconds((6e7 * r(i, 't{k}'))::BIGINT) AS t{k}" for k in range(4)]
    con = sources.connect()
    con.execute("CREATE MACRO r(i, s) AS hash(i || s) / 18446744073709551616.0")
    con.execute(f"CREATE TABLE t AS SELECT i AS id, {', '.join(parts)} FROM range(20000) g(i)")
    p = profiled(con, {"t": '"t"'})
    check_shape(p)
    w = p["tables"]["t"]["within"]
    assert {k: len(v) for k, v in w.items() if v} == {}, "rules where there are none"
    assert not p["between"] and not p["over_time"]["t"]["changes"]


def test_faults_do_not_hide_rules():
    """1 % wrong rows, a null in every fourth row, prices as DOUBLE, German names, a quote in a name."""
    con, p = small("""
        SELECT i AS nr, a AS "Menge ""St"" x", b AS preis, CASE WHEN i % 100 = 7 THEN 1 ELSE round(a * b * (1 - c), 2) END AS netto, c AS "Rabatt",
               CASE WHEN i % 4 = 0 THEN NULL ELSE round(round(a * b * (1 - c), 2) * 1.19, 2) END AS brutto
        FROM (SELECT i, 1 + (hash(i) % 9)::INTEGER AS a, round(5 + hash(i || 'p') % 9000 / 100.0, 2)::DOUBLE AS b, [0, 0, .05, .1][1 + (hash(i || 'd') % 4)::INTEGER]::DOUBLE AS c FROM range(6000) g(i))""")
    check_shape(p)
    sums = {x["column"]: x for x in p["tables"]["t"]["within"]["sums"]}
    assert sums["netto"]["share"] == pytest.approx(.99, abs=.002) and "Rabatt" in sums["netto"]["text"]
    assert sums["brutto"]["equals"] == [[1.19, "*", "netto"]] and sums["brutto"]["share"] == pytest.approx(1 - 60 / 4500)


@parametrize("opening", [0, 250])
def test_running_balance(opening):
    con, p = small(f"""
        SELECT i AS id, 'A' || (i % 80) AS account, TIMESTAMP '2024-01-01' + to_minutes(i * 7) AS booked_at, amount,
               ({opening} + sum(amount) OVER (PARTITION BY i % 80 ORDER BY i))::DECIMAL(12,2) AS balance
        FROM (SELECT i, ((hash(i) % 90000)::BIGINT / 100 - 400)::DECIMAL(12,2) AS amount FROM range(8000) g(i))""")
    check_shape(p)
    found, = p["tables"]["t"]["within"]["running"]
    assert (found["column"], found["adds"], found["per"], found["by"][0]) == ("balance", "amount", ["account"], "booked_at")
    assert found["share"] == 1 and found["starts_at_zero"] == (opening == 0)


def test_time_between_two_columns():
    con, p = small("""
        SELECT i AS id, a AS started, b AS ended, floor(epoch(b - a) / 60)::INTEGER AS minutes, b::DATE - a::DATE AS nights, (hash(i || 'n') % 300)::INTEGER AS other
        FROM (SELECT i, TIMESTAMP '2024-01-01' + to_minutes(i * 11) AS a, a + to_seconds(60 + (hash(i) % 400000)::BIGINT) AS b FROM range(3000) g(i))""")
    check_shape(p)
    found = {x["column"]: (x["first"], x["then"], x["unit"], x["way"], x["share"]) for x in p["tables"]["t"]["within"]["durations"]}
    assert found == {"minutes": ("started", "ended", "minute", "floor", 1), "nights": ("started", "ended", "day", "calendar", 1)}


def test_strange_tables_do_not_break():
    con = sources.connect()
    con.execute("""
        CREATE TABLE "no rows" (a INTEGER, b VARCHAR);
        CREATE TABLE one AS SELECT 1 AS a, 'x' AS b;
        CREATE TABLE "o""dd" AS SELECT i AS "select", NULL::INTEGER AS nothing, 5 AS always, 'same' AS word, [i, i + 1] AS list, {'a': i} AS struct,
            CASE i % 7 WHEN 0 THEN 'NaN'::DOUBLE WHEN 1 THEN 'Infinity'::DOUBLE ELSE i END AS odd, repeat('ä', 3000) || i % 3 AS long,
            CASE i % 9 WHEN 0 THEN DATE '1900-01-01' WHEN 1 THEN DATE '9999-12-31' WHEN 2 THEN 'infinity'::DATE ELSE DATE '2024-01-01' + i::INTEGER END AS "day ü",
            (TIMESTAMP '2024-03-01' + to_hours(i)) AT TIME ZONE 'UTC' AS zoned, i % 2 = 0 AS flag, TIME '10:00:00' + to_seconds(i) AS clock,
            (12345678901234567890123456789::DECIMAL(38,0) + i) AS huge, uuid() AS u, '\\x00'::BLOB AS bin, ('a' || i % 3)::ENUM ('a0', 'a1', 'a2') AS level
        FROM range(400) g(i)""")
    p = profiled(con, {t: sources.quote(t) for t in ("no rows", "one", 'o"dd')})
    check_shape(p)
    assert p["tables"]["no rows"]["within"] == {} and p["between"] == []


def test_keys_that_only_look_alike_are_no_relation():
    """Small whole numbers fit into every numbered table; only a name or a wide range makes them a key."""
    con = sources.connect()
    con.execute("""
        CREATE TABLE staff AS SELECT i AS id, CASE WHEN i > 5 THEN 1 + i // 6 END AS manager_id, 'N' || i AS badge FROM range(1, 301) g(i);
        CREATE TABLE jobs AS SELECT i AS job_id, 1 + i % 300 AS staff_id, 1 + i % 7 AS priority, i % 40 AS age, 1 + i % 5 AS line_no FROM range(2000) g(i)""")
    p = profiled(con, {t: sources.quote(t) for t in ("staff", "jobs")})
    check_shape(p)
    assert {(*b["from"], *b["to"]) for b in p["between"]} == {("jobs", "staff_id", "staff", "id"), ("staff", "manager_id", "staff", "id")}


@parametrize("numbers", ["", ", n a", ", n a, n * 2 b", ", n a, n b", ", n a, n b, n c"])
def test_few_number_columns(numbers):
    """No other number left to explain one with, also when the others are copies of it."""
    con = sources.connect()
    con.execute(f"CREATE TABLE t AS SELECT 'kind ' || (i % 3) AS kind{numbers} FROM (SELECT i, (hash(i) % 100000)::INTEGER n FROM range(3000) r(i))")
    relations.within(con, '"t"', profile.profile_table(con, '"t"', OPTIONS)["columns"], OPTIONS)


# --- names of keys, trees, steps ---

def linked(sql, *tables):
    con = sources.connect()
    con.execute("SELECT setseed(.1)")
    con.execute(sql)
    p = profiled(con, {t: sources.quote(t) for t in tables})
    check_shape(p)
    return p, {(*b["from"], "->", *b["to"]) for b in p["between"]}


def test_a_shared_word_makes_no_relation():
    """Ids from 1 on fit everywhere: a line number, a count of rows and the own key of a table point nowhere."""
    p, found = linked("""
        CREATE TABLE invoice AS SELECT i AS invoice_id, DATE '2025-01-01' + (i // 10)::INT AS day, 1 + i % 5 AS invoice_lines FROM range(1, 1501) t(i);
        CREATE TABLE invoice_line AS SELECT row_number() OVER () AS line_id, invoice_id, k::INT AS line_no
            FROM (SELECT invoice_id, 1 + invoice_id % 6 AS n FROM invoice), LATERAL (SELECT unnest(range(1, n + 1)) k)""", "invoice", "invoice_line")
    assert found == {("invoice_line", "invoice_id", "->", "invoice", "invoice_id")}


def test_steps_of_a_run_are_found_in_the_right_direction():
    p, found = linked("""
        CREATE TABLE run_steps AS SELECT row_number() OVER () AS id, run_id, k::INT AS step_no, 100 * run_id + k AS cost
            FROM (SELECT i AS run_id, 1 + i % 4 AS n FROM range(1500) t(i)), LATERAL (SELECT unnest(range(1, n + 1)) k);
        CREATE TABLE step_logs AS SELECT run_id, step_no, 'line ' || j AS word FROM run_steps, range(2) t(j)""", "run_steps", "step_logs")
    assert found == {("step_logs", "run_id", "step_no", "->", "run_steps", "run_id", "step_no")}
    p, found = linked("""
        CREATE TABLE job_runs AS SELECT 900000 + i AS run_id, TIMESTAMP '2025-01-01' + to_seconds(i // 4 * 600) AS started_at FROM range(2000) t(i);
        CREATE TABLE task_runs AS SELECT run_id, 'step ' || k AS task_key, started_at + to_seconds((k - 1) * 30) AS started_at
            FROM (SELECT *, 1 + run_id % 4 AS n FROM job_runs), LATERAL (SELECT unnest(range(1, n + 1)) k)""", "job_runs", "task_runs")
    assert found == {("task_runs", "run_id", "->", "job_runs", "run_id")}


def test_a_table_that_points_to_itself_and_a_key_that_is_mostly_null():
    p, found = linked("""
        CREATE TABLE bills AS SELECT 'R-' || (10000 + i) AS "Rechnungs-Nr", CASE WHEN i > 200 AND i % 33 = 0 THEN 'R-' || (10000 + i - 100 - i % 7) END AS "Storno zu",
            TIMESTAMP '2025-01-01' + to_hours(i) AS booked, i % 7 AS level FROM range(6000) t(i)""", "bills")
    assert found == {("bills", "Storno zu", "->", "bills", "Rechnungs-Nr")}
    link_, = p["between"]
    assert link_["nulls"] == pytest.approx(.97, abs=.005) and link_["orphans"] == 0 and link_["rows"] == 175
    assert (link_["time_order"]["parent"], link_["time_order"]["child"], link_["time_order"]["share"]) == ("booked", "booked", 1)
    assert not link_.get("joined"), "[table, column] cannot say which side is meant"


# --- wide tables ---

def test_wide_tables_name_what_is_left_out_and_say_one_cause_once():
    """70 answers follow one mood, and ten other numbers one of the answers."""
    answers = ", ".join(f"least(5, greatest(1, round(mood + 2.2 * r(i, 'a{k}'))))::INTEGER AS answer_{k:02}" for k in range(70))
    con = sources.connect()
    con.execute("CREATE MACRO r(i, s) AS hash(i || s) / 18446744073709551616.0 - .5")
    con.execute(f"CREATE TABLE t AS SELECT i AS id, CASE WHEN mood > 3.4 THEN 'high' WHEN mood > 2.6 THEN 'middle' ELSE 'low' END AS light, {answers}, "
                "(1000 * r(i, 'x'))::INTEGER AS alone FROM (SELECT i, 3 + 3 * r(i, 'mood') AS mood FROM range(4000) g(i))")
    p = profiled(con, {"t": '"t"'})
    w = p["tables"]["t"]["within"]
    r = w["rank_correlation"]
    assert len(r["columns"]) == 60 and len(r["further"]) == 10 and all(x["with"] in r["columns"] and x["r"] > .2 for x in r["further"])
    assert all(x["column"] in w["left_out"][0] for x in r["further"])
    block, = r["blocks"]
    assert len(block["columns"]) == 70 and "alone" not in block["columns"]
    by_light = [x for x in w["categories_numbers"] if x["category"] == "light"]
    assert len([x for x in by_light if not x.get("like")]) == 2, "one rule for one cause"


# --- noise ---

def test_evenly_drawn_dates_have_no_season_and_no_growth():
    con = sources.connect()
    con.execute("CREATE MACRO r(i, s) AS hash(i || s) / 18446744073709551616.0")
    con.execute("CREATE TABLE few AS SELECT i AS id, DATE '2011-01-01' + (4500 * r(i, 'd'))::INTEGER AS bought FROM range(150) g(i)")
    con.execute("CREATE TABLE many AS SELECT i AS id, DATE '2023-01-01' + (911 * r(i, 'd'))::INTEGER AS booked FROM range(40000) g(i)")
    # booked up to 90 days before a visit: the first months are thin
    con.execute("CREATE TABLE ahead AS SELECT i AS id, DATE '2023-01-01' + (911 * r(i, 'd') - 90 * r(i, 'a'))::INTEGER AS booked FROM range(40000) g(i)")
    times = profiled(con, {t: f'"{t}"' for t in ("few", "many", "ahead")})["over_time"]
    assert {t: (x["growth_per_year"], x["season"]) for t, x in times.items()} == dict.fromkeys(("few", "many", "ahead"), (None, None))


def test_few_parents_with_many_rows_prove_nothing():
    """60 devices with 200 readings each: the type of the reading belongs to the device, so 60 rows speak, not 12,000."""
    con = sources.connect()
    con.execute("CREATE MACRO r(i, s) AS hash(i || s) / 18446744073709551616.0")
    con.execute("CREATE TABLE devices AS SELECT 'D' || (100 + i) AS device_id, DATE '2020-01-01' + (1200 * r(i, 'd'))::INTEGER AS bought, (1000 * r(i, 'p'))::INTEGER AS price, ['x', 'y', 'z'][1 + i % 3] AS brand FROM range(60) g(i)")
    con.execute("CREATE TABLE readings AS SELECT i AS id, 'D' || (100 + i % 60) AS device_id, ['north', 'south'][1 + (hash('g' || i % 60) % 2)::INTEGER] AS gate, CASE WHEN i % 3 = 0 THEN 'F' ELSE 'C' END AS unit FROM range(12000) g(i)")
    joined = profiled(con, {t: f'"{t}"' for t in ("devices", "readings")})["between"][0]["joined"]
    assert "gate" not in json.dumps(joined), "chance"
    assert "readings.unit is F when devices.brand is x" in {x["text"] for x in joined["rules"]}


def test_rules_leave_out_rows_that_are_no_number():
    con, p = small("""SELECT i AS id, CASE WHEN i % 10 = 0 THEN 'NaN'::DOUBLE WHEN i % 3 = 0 THEN 0 ELSE n END AS fee, ['a', 'b', 'c'][1 + i % 3] AS sort_, n * 2 AS twice
                      FROM (SELECT i, (hash(i) % 9000)::DOUBLE AS n FROM range(6000) g(i))""")
    rule = pick(p["tables"]["t"]["within"]["rules"], column="fee")
    assert rule["share"] == 1 and rule["rows"] == 1800


# --- what the exceptions have in common, bands, hidden columns ---

def test_exceptions_are_explained():
    con, p = small("""
        SELECT i AS id, amount, kind, CASE WHEN kind = 'refund' THEN 0 ELSE round(amount * .02, 2) END AS fee FROM
        (SELECT i, (100 + hash(i) % 90000)::DECIMAL(12,2) / 10 AS amount, CASE WHEN i % 40 = 0 THEN 'refund' ELSE 'payment' END AS kind FROM range(8000) g(i))""")
    rule = pick(p["tables"]["t"]["within"]["sums"], column="fee")
    why = rule["exceptions"]
    kinds = [v for v, _ in p["tables"]["t"]["columns"]["kind"]["values"]]
    assert rule["share"] == pytest.approx(.975) and why["when"] == [{"column": "kind", "at": kinds.index("refund")}] and (why["share"], why["rows"], why["of_all"]) == (1, 200, 1)


def test_one_answer_goes_before_the_points():
    from profiler import cases
    con, p = small("""
        SELECT i AS id, points, answer, CASE WHEN answer = 1 THEN 'red' WHEN points < 50 THEN 'blue' WHEN points < 75 THEN 'yellow' ELSE 'green' END AS light
        FROM (SELECT i, (hash(i) % 1000)::INTEGER / 10 AS points, 1 + (hash(i || 'a') % 40)::INTEGER // 8 AS answer FROM range(9000) g(i))""")
    found, = [x for x in cases.cases(con, {"t": '"t"'}, p["tables"], p["between"], OPTIONS) if x["column"] == ["t", "light"]]
    assert found["rest"] is None and all(x["share"] == 1 for x in found["cases"]) and len(found["cases"]) == 4
    assert found["cases"][0]["when"][0]["column"] == ["t", "answer"]


def test_shares_in_bands_of_the_days_between_two_dates():
    """Booked more than 30 days ahead: missed three times as often."""
    con, p = small("""
        SELECT i AS id, visit - ahead AS booked, visit, CASE WHEN hash(i || 's') % 1000 < CASE WHEN ahead > 30 THEN 150 ELSE 50 END THEN 'missed' ELSE 'came' END AS state
        FROM (SELECT i, DATE '2024-01-01' + (hash(i) % 700)::INTEGER AS visit, (hash(i || 'a') % 60)::INTEGER AS ahead FROM range(20000) g(i))""")
    band, = p["tables"]["t"]["within"]["bands"]
    assert band["by"] == {"first": "booked", "then": "visit", "unit": "day"} and [(g["from"], g["below"]) for g in band["groups"]] == [(None, 31), (31, None)]
    missed = [g["share"] if p["tables"]["t"]["columns"]["state"]["values"][band["place"]][0] == "missed" else 1 - g["share"] for g in band["groups"]]
    assert missed == pytest.approx([.05, .15], abs=.01)


def test_a_median_that_falls_only_from_a_point_on():
    con, p = small("""
        SELECT i AS id, wait, round(80 - greatest(0, wait - 120) / 2.0 + hash(i || 'n') % 200 / 10.0, 1) AS score FROM (SELECT i, (hash(i) % 200)::INTEGER AS wait FROM range(9000) g(i))""")
    band, = p["tables"]["t"]["within"]["bands"]
    assert (band["column"], band["by"], band["measure"]) == ("score", "wait", "median") and 110 <= band["groups"][0]["below"] <= 150
    assert band["groups"][0]["median"] - band["groups"][-1]["median"] > 15


def test_a_hidden_column_that_matters_is_named_without_its_values():
    con, p = small("""
        SELECT i AS id, ['I10', 'S72', 'C50', 'J18', 'O80', 'K35'][1 + d] AS diagnose, CASE WHEN i % 8 = 0 THEN 'intensive' ELSE ['heart', 'bones', 'cancer', 'inner', 'birth', 'belly'][1 + d] END AS ward
        FROM (SELECT i, (hash(i) % 6)::INTEGER AS d FROM range(6000) g(i))""")
    assert p["tables"]["t"]["columns"]["diagnose"]["kind"] == "health"
    found, = p["tables"]["t"]["within"]["depends"]
    assert (found["column"], found["on"]) == ("ward", "diagnose") and found["strength"] > .7 and set(found) == {"column", "on", "strength", "rows"}


# --- texts that hold numbers and dates, owners ---

def test_german_money_and_dates_in_text():
    con, p = small("""
        SELECT i AS id, strftime(d, '%d.%m.%Y') AS datum, strftime(d + 14, '%d.%m.%Y') AS "fällig", replace(format('{:.2f}', a), '.', ',') AS betrag, replace(format('{:.2f}', b), '.', ',') AS eigen,
               replace(format('{:.2f}', a - b), '.', ',') AS gezahlt FROM
        (SELECT i, DATE '2023-01-01' + (hash(i) % 800)::INTEGER AS d, (hash(i || 'a') % 900000)::INTEGER / 100 AS a, (hash(i || 'b') % 9000)::INTEGER / 100 AS b FROM range(5000) g(i))""")
    check_shape(p)
    w = p["tables"]["t"]["within"]
    assert [(x["text"], x["share"]) for x in w["sums"]] == [("gezahlt + eigen", 1)] or w["sums"][0]["share"] == 1
    order, = w["order"]
    assert (order["first"], order["then"]) == ("datum", "fällig") and order["gap_seconds"]["quantiles"][8][1] == 14 * 86400
    assert p["over_time"]["t"]["column"] == "datum" and p["over_time"]["t"]["rows"][0][0] == "2023-01"


def test_every_group_says_how_many_owners_stand_behind_it():
    """One customer holds all 300 rows of a channel: many rows, one owner."""
    from profiler import cases
    con = sources.connect()
    con.execute("""CREATE TABLE t AS SELECT i AS id, CASE WHEN i < 300 THEN 'C1' ELSE 'C' || (2 + i % 900) END AS customer, CASE WHEN i < 300 THEN 'phone' WHEN i % 3 = 0 THEN 'shop' ELSE 'web' END AS channel,
                   CASE WHEN i < 300 THEN 900 + i % 50 ELSE (hash(i) % 800)::INTEGER END AS amount, CASE WHEN i % 3 = 0 AND i >= 300 THEN NULL ELSE DATE '2024-01-01' + (i % 500)::INTEGER END AS sent FROM range(9000) g(i)""")
    columns = profile.profile_table(con, '"t"', OPTIONS)
    known = OPTIONS | {"owners": {'"t"': "(SELECT *, hash(customer) AS owner_ FROM t)"}}
    w = columns["within"] = relations.within(con, '"t"', columns["columns"], known)
    phone = [v for v, _ in columns["columns"]["channel"]["values"]].index("phone")
    group = next(g for g in pick(w["categories_numbers"], category="channel", number="amount")["groups"] if g["at"] == phone)
    assert (group["rows"], group["owners"]) == (300, 1) and "safe_ends" not in group
    other = next(g for g in pick(w["categories_numbers"], category="channel", number="amount")["groups"] if g["at"] != phone)
    assert other["owners"] == pytest.approx(300 if other["rows"] < 5000 else 600, rel=.15) and other["safe_ends"][0] >= other["quantiles"][0][1]
    groups = [x for part in ("null_when", "rules", "limits") for x in w[part]] + relations.over_time(con, {"t": '"t"'}, {"t": columns}, known)["t"]["changes"]
    assert groups and all(x["owners"] for x in groups) and all(x["owners_else"] for x in w["limits"])
    assert all(len(x) == 3 for x in relations.over_time(con, {"t": '"t"'}, {"t": columns}, known)["t"]["rows"])
    assert all(e["owners"] for x in cases.cases(con, {"t": '"t"'}, {"t": columns}, [], known) for e in x["cases"])
