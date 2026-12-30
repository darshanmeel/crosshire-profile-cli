"""The whole way on the example shop: does a rule of the real tables still stand in the anonymised profile, in the made rows
and in the copy? Prints a table. What is lost stands in an open list with its reason, and nothing else may be lost."""
import contextlib
import io
import json
import os
import re
import shutil

import duckdb
import pytest
from pytest import fixture
from test_shop import TRUTH, figure, near_plan, shop

from profiler import safety
from profiler.label import stamp
from profiler.__main__ import main
from profiler.ask import ask
from profiler.facts import facts
from profiler.profile import profile_sources
from profiler.sources import connect, open_sources

FACTS, IDS = {f["id"]: f for f in TRUTH["facts"]}, [f["id"] for f in TRUTH["facts"]]
PRIVATE = "tells about single persons"
MOVED = "the dates of each person are moved by some weeks"

parametrize = pytest.mark.parametrize

# --- the open lists: a fact that is not kept, and why ---

MADE_OPEN = {
    "price_bands": "the ends of a price band are means of its 20 outermost prices, so bands come out a little narrower",
    "rare_customer": PRIVATE,
    "name_in_text": PRIVATE,
}
COPY_OPEN = {
    "rush_day": MOVED, "december_season": MOVED, "shipping_fee_rise": MOVED, "price_rise": MOVED, "open_is_recent": MOVED, "garden_summer": MOVED,
    "order_grows": "keys are new, so they no longer follow the time",
    "rare_customer": PRIVATE, "name_in_text": PRIVATE, "rare_sources": PRIVATE,
}

# --- what `ask` has to say on the anonymised profile. HIDDEN: that something was left out, and why ---

SAID = {
    "country_skew": r"^customers\.country: .*'DE' 62 %",
    "top_customers": r"orders\.customer_id points to .* have 1 to 49\.8: 5 % 1, 20 % 3, median 5, 80 % 9, 95 % 19",
    "price_99": r"68 % of list_price end with \.99",
    "quantity_10": r"quantity stands out at .* 10 \(5\.4 % of the rows\)",
    "rush_day": r"by ordered_at: 2025-11-28 \(1\.3 % of the rows\)",
    "december_season": r"orders has a season by ordered_at .* Jul 0\.77.* Dec 1\.64",
    "sunday_low": r"^orders\.ordered_at: .*Mon 19 %.* Sun 7\.9 %",
    "growth": r"orders by ordered_at: growth \+30 % per year",
    "evening_peak": r"ordered_at depend on channel .*'web', .* most at 20 .*'app', .* most at 20 ",
    "no_ticket_weekend": r"opened_at is never, or in fewer than 20 rows, on Saturday or Sunday",
    "no_sunday_shipping": r"\[shipments\] shipped_at is never, or in fewer than 20 rows, on Sunday",
    "app_share_before": r"from 2025-03 on, the share of 'app' in channel is 35 %, before 9\.6 %",
    "app_share_after": r"from 2025-03 on, the share of 'app' in channel is 35 %, before 9\.6 %",
    "shipping_fee_rise": r"else 4\.9 when ordered_at < 2025-04-01; else 5\.9 ",
    "price_rise": r"unit_price is products\.list_price when ordered_on < 2025-07-01; else 1\.08 \* products\.list_price ",
    "line_total": r"line_total = quantity \* unit_price - quantity \* discount \* unit_price ",
    "order_total": r"total = goods_total \+ shipping_fee \+ tax - discount ",
    "order_discount": r"\] discount = goods_total \* discount_rate ",
    "order_tax": r"tax = goods_total \* tax_rate \+ shipping_fee \* tax_rate - discount \* tax_rate ",
    "goods_total_of_lines": r"orders\.goods_total is the sum of order_lines\.line_total over its rows",
    "payments_of_order": r"payments\.amount of one orders row add up to 0 when orders\.status is 'returned'",
    "shipping_cost": r"shipping_cost = 3\.5 \+ 10 \* express \+ 0\.4 \* weight_kg ",
    "parcel_weight": r"shipments\.weight_kg is the sum of quantity \* products\.weight kg over the rows of order_lines with the same order_id",
    "order_before_shipping": r"\[orders\] ordered_at < shipped_at \(100 %",
    "ship_lead": r"from ordered_at to shipped_at: 2\.01 hours to 3 days",
    "delivered_before_shipped": r"\] shipped_at < delivered_at \(99\.6 %",
    "birth_1900": r"^customers\.birth_date: .*2\.30% of the rows hold a date that stands for unknown, such as 1900",
    "customer_before_order": r"customers\.registered_at <= orders\.ordered_at \(100 %",
    "clicks_below_opens": r"mails_clicked / mails_opened: 0 to 0\.4[89]",
    "cost_below_price": r"cost / list_price: 0\.45\d* to 0\.7[45]",
    "city_country": r"city decides country: one country for each city \(100 %",
    "subcategory_category": r"subcategory decides category: one category for each subcategory \(100 %",
    "credit_limit": r"customer_group decides credit_limit.*'private' -> 500.*'trade' -> 5000.*'vip' -> 20000",
    "tax_rate": r"country decides tax_rate.*'DE' -> 0\.19, 'AT' -> 0\.2, 'FR' -> 0\.2, 'CH' -> 0\.081, 'NL' -> 0\.21",
    "warranty": [r"category decides warranty_months.*'kitchen' -> 12, 'electronics' -> 24, 'garden' -> 12, 'toys' -> 12",
                 r"warranty_months is null when category is 'grocery'", r"warranty_months is null when category is 'books'"],
    "street_zip": r"street and zip are null together \(100 %",
    "street_null": r"^customers\.street: .*filled: 6 % null",
    "open_not_shipped": r"\[orders\] shipped_at is null when status is 'open' .*\(100 %",
    "store_not_shipped": r"\[orders\] shipped_at is null when channel is 'store' .*\(100 %",
    "vat_trade_only": [r"vat_id is null when customer_group is 'private' .*\(100 %", r"vat_id is null when customer_group is 'vip' .*\(100 %"],
    "line_no_return": [rf"line_no is null when topic is '{x}' .*\(100 %" for x in ("delivery", "invoice", "product")],
    "closed_at_state": r"closed_at is null when state is 'open', and only then \(100 %",
    "price_bands": r"list_price depends on category: .*'grocery', .*?: 1\.\d+ to 13\.8:.*'electronics', .*?: 67\.7 to ",
    "delivery_days": r"delivery_days is 1 when express is true .*'DE', [\d,]+ rows: 1 to 3:.*'AT', [\d,]+ rows: 2 to 4:.*'FR', [\d,]+ rows: 3 to 6:.*'CH', [\d,]+ rows: 4 to 7:.*'NL', [\d,]+ rows: 2 to 4:",
    "express_one_day": r"delivery_days is 1 when express is true .*\(100 %",
    "inactive_no_stock": r"stock is 0 when active is false \(100 %",
    "no_consent_no_opens": r"mails_opened is 0 when consent is false \(100 %",
    "trade_quantity": r"orders\.customer_group 'trade', [\d,]+ rows: 4 to 24: .*mean about 14\b",
    "answer_time": r"priority is 'high' when first_answer_minutes < 60; on the other side it is 'high' in 0 % .*\(100 %",
    "cash_store_only": r"\[orders\] channel is 'store' when payment_method is 'cash' \(100 %",
    "phone_payment": r"when channel is 'phone', payment_method is never .*'paypal' or 'card' or 'cash'",
    "alpenkurier": r"carrier is 'Heavyline' when weight_kg > 30; else 'Alpenkurier' when destination is 'AT'; else 'Alpenkurier' when destination is 'CH' \(100 %",
    "heavy_carrier": r"carrier is 'Heavyline' when weight_kg > 30; on the other side it is 'Heavyline' in 0 % .*\(100 %",
    "fair_leaves": r"whether unsubscribed_at is null depends on signup_place.*'checkout' 91\.7 % .*'fair' 41 %",
    "store_hours": r"ordered_at depend on channel .*'store', [\d,]+ rows: hours 9 to 17, .*?Sun 0 %",
    "open_is_recent": r"status is never 'open' when ordered_at < 2025-12-01",
    "free_shipping": r"shipping_fee is 0 when goods_total >= 75; else 0 when channel is 'store'; else 4\.9 .* else 5\.9 .*\(100 %",
    "app_discount": r"discount_rate is 0\.1 when customer_group is 'vip'; else 0\.05 when channel is 'app'; else 0 .*\(100 %",
    "quantity_discount": [r"\[order_lines\] discount is 0\.1 when quantity >= 10; on the other side it is 0\.1 in 0 % .*\(100 %", r"\[order_lines\] discount is 0 when quantity < 10; .*\(100 %"],
    "invoice_credit": r"orders\.total <= customers\.credit_limit when orders\.payment_method is 'invoice' .*\(100 %",
    "refund_30_days": r"^payments\.days_after_delivery: .*spread: 1 to 29:",
    "refund_returned": r"orders\.status is 'returned' when payments\.kind is 'refund' \(100 %",
    "instalments": r"part is 1 when orders\.total < 500; on the other side it is 1 in 80 % .*\(100 %",
    "payment_fee": [r"fee = 0\.35 \+ 0\.025 \* amount .* when method is 'paypal'", r"fee = 0\.012 \* amount .* when method is 'card'", r"fee is 0 when kind is 'refund' \(100 %",
                    *(rf"\] fee is 0 when method is '{x}' \(100 %" for x in ("invoice", "cash", "transfer"))],
    "invoice_paid_days": r"orders\.ordered_at <=? payments\.paid_at .*method 'invoice' and part 1, [\d,]+ rows: 3\.01 days to .*95 % 27\.7 days",
    "vip_priority": r"support_tickets\.priority is 'high' when customers\.customer_group is 'vip' \(100 %",
    "expensive_single": r"quantity is 1 when orders\.customer_group is 'private' and products\.list_price >= 300 \(100 %",
    "garden_summer": r"ordered_on depend on products\.category .*'garden', [\d,]+ rows:.* 3: 4\.5 %, 4: 12 %, .*8: 11 %, 9: 5\.2 %",
    "price_cost": r"list_price and cost rise together: rank correlation 0\.99",
    "answer_rating": r"first_answer_minutes and rating go in opposite directions: rank correlation -0\.8",
    "order_key": r"order_id never repeats: a key of orders ",
    "line_key": r"order_id \+ line_no never repeats: a key of order_lines ",
    "order_pattern": r"^orders\.order_id: .*AAA-99999999 100 %.*begins with: 'ORD-' in 100 %",
    "order_grows": r"sorted by order_id, ordered_at never goes back \(100 %",
    "orders_customers": r"orders\.customer_id points to customers\.customer_id: 99\.6 % found, 0\.4 % point to a row that is not there",
    "lines_orders": r"order_lines\.order_id points to orders\.order_id: 100 % found, none points to nothing",
    "lines_products": r"order_lines\.product_id points to products\.product_id: 100 % found, none points to nothing",
    "payments_orders": r"payments\.order_id points to orders\.order_id: 100 % found, none points to nothing",
    "tickets_lines": r"support_tickets\.order_id \+ line_no points to order_lines\.order_id \+ line_no: 25 % found, none points to nothing",
    "lines_per_order": r"order_lines per row of orders: .*mean about 3\.4",
    "customers_without_orders": r"11 % of the customers have no row in orders",
    "one_parcel": [r"27 % of the orders have no row in shipments; the others have always 1", r"^orders\.shipped_at: .*filled: 27 % null"],
    "shipped_at_agrees": r"shipments\.shipped_at is the shipped_at of its orders row \(100 %",
    "group_agrees": r"orders\.customer_group is the customer_group of its customers row \(100 %",
    "country_agrees": r"orders\.country is the country of its customers row \(97\.1 %",
    "newsletter_customers": r"newsletter\.email points to customers\.email: 70 % found.*compared in lower case",
    "newsletter_names": r"newsletter\.first_name is the first_name of its customers row \(100 %",
    "newsletter_duplicates": r"^newsletter: 2 % 120 rows are full copies of another row",
    "mail_upper": r"^customers\.email: .*upper case 3\.3 %",
    "city_upper": [r"^customers\.city: .*upper case 1\.9 %", r"^customers\.city: 2\.9 % same value in another spelling"],
    "city_space": r"^customers\.city: .*space at the end 0\.9 %",
    "phone_empty": r"^customers\.phone: .*filled: 9\.7 % null, 3\.7 % empty text",
    "name_empty": r"^newsletter\.first_name: .*4\.9 % empty text",
}
HIDDEN = {
    "rare_customer": ["customers.country: values with too few rows or persons", "orders.tax_rate: values with too few rows or persons"],
    "name_in_text": ["support_tickets.message: free text, only patterns and lengths"],
    "rare_sources": ["customers.source: values with too few rows or persons"],
    "staff_names": ["support_tickets.handled_by: values: kind person"],
}


def near(fact, value):
    """The tolerance of the plan. A rule without exception may have 1.5 % of them: rows are drawn. A list may name more groups: a hidden country has a rate too."""
    if isinstance(value, str) and ", " in fact["planted"]:
        return set(fact["planted"].split(", ")) <= set(value.split(", "))
    return near_plan(fact, value) or fact["planted"] == 1 and not isinstance(value, str) and value >= .985


@fixture(scope="module")
def whole(tmp_path_factory):
    """Runs every command once. The console text of all of them is kept, it may go into a ticket."""
    folder = tmp_path_factory.mktemp("whole")
    con, console = shop(folder / "shop"), io.StringIO()
    views = open_sources(work := connect(), [str(folder / "shop")])
    open_ = profile_sources(work, views, {})
    closed = safety.close_and_check(work, views, open_, {"anonymize": True})
    assert stamp(closed, work, views)["state"] == "ANONYMISED AND CHECKED"
    work.close()
    for name, p in (("open", open_), ("closed", closed)):
        (folder / f"{name}.json").write_text(json.dumps(p, ensure_ascii=False, default=str))
    os.environ["WHOLE_SALT"] = "a fixed text, so that every run gives the same copy"

    def run(*words):
        with contextlib.redirect_stdout(console), contextlib.redirect_stderr(console):
            return main([str(folder / w[1:]) if w.startswith("@") else w for w in words])

    done = {
        "show": run("show", "@closed.json", "-o", "@closed.html"),
        "make": run("make", "@closed.json", "-o", "@made", "--times", "1", "--seed", "1"),
        "copy": run("copy", "@shop", "-o", "@copy", "--profile", "@open.json", "--salt-from", "WHOLE_SALT"),
        "check made": run("check", "@shop", "--made", "@made", "--profile", "@open.json", "-o", "@check.html"),
        "check copy": run("check", "@shop", "--made", "@copy", "--copy", "--profile", "@open.json", "-o", "@check_copy.html"),
        "agent": run("agent", "@closed.json", "-o", "@agent", "--rows", "20000"),
    }
    for words in ("help", "tables", "columns orders", "column orders.total", "relations", "rules", "rules orders cases", "faults", "rows customers 20", "sql SELECT * FROM support_tickets LIMIT 20"):
        done[words] = run("ask", "@closed.json", *words.split(" ", 1 if words.startswith("sql") else -1))
    yield {"folder": folder, "real": con, "closed": closed, "console": console.getvalue(), "done": done}
    shutil.rmtree(folder)


def tables(folder):
    con = duckdb.connect()
    for file in folder.glob("*.parquet"):
        con.execute(f"CREATE VIEW {file.stem} AS FROM '{file}'")
    return con


def lines(profile):
    """All that `ask` can say, one line for each rule, each column and each fault."""
    from profiler.ask import rule_items
    out = [" ".join(" ".join([x["text"], *x["details"]]).split()) for x in rule_items(facts(profile), None)]
    for t, table in profile["tables"].items():
        out += [f"{t}.{c}: " + " ".join(" ".join(ask(profile, ["column", f"{t}.{c}"])["lines"]).split()) for c in table["columns"]]
    from profiler.facts import faults
    return out + [f"{x['table']}{'.' + x['column'] if x['column'] else ''}: {x['share']:.2g} {x['text']}".replace("0.02 ", "2 % ").replace("0.029 ", "2.9 % ") for x in faults(profile)]


def test_every_fact_is_kept_or_named(whole, capsys):
    said, left = lines(whole["closed"]), set(whole["closed"]["left_out"])
    made, copy = tables(whole["folder"] / "made"), tables(whole["folder"] / "copy")
    result = {}
    for i, fact in FACTS.items():
        wanted = SAID.get(i, [])
        wanted = [wanted] if isinstance(wanted, str) else wanted
        there = all(any(re.search(w, line) for line in said) for w in wanted) if wanted else set(HIDDEN[i]) <= left
        a, b = figure(made, fact), figure(copy, fact)
        result[i] = "named" if there and i in HIDDEN else "yes" if there else "NO", near(fact, a), a, near(fact, b), b
    with capsys.disabled():
        print(f"\n\n{'fact':26}{'profile':9}{'made rows':32}{'copy':32}real")
        for i, (said_, m, a, c, b) in result.items():
            print(f"{i:26}{said_:9}{('yes' if m else 'open') + ' ' + str(a)[:24]:32}{('yes' if c else 'open') + ' ' + str(b)[:24]:32}{str(FACTS[i]['expected'])[:40]}")
        count = [sum(r[0] == "yes" for r in result.values()), sum(r[0] == "named" for r in result.values()), sum(r[1] for r in result.values()), sum(r[3] for r in result.values())]
        print(f"of {len(result)} facts: {count[0]} in the anonymised profile and {count[1]} named as left out, {count[2]} in the made rows, {count[3]} in the copy\n")
        for name, some in (("made rows", MADE_OPEN), ("copy", COPY_OPEN)):
            print("\n".join(f"open, {name}: {i}: {why}" for i, why in some.items()))
    assert [i for i, r in result.items() if r[0] == "NO"] == []
    assert {i for i, r in result.items() if not r[1]} == set(MADE_OPEN)
    assert {i for i, r in result.items() if not r[3]} == set(COPY_OPEN)


def test_rules_of_the_profile_hold_on_the_real_tables(whole):
    """An agent writes its SQL from these sentences: each one is run on the real rows."""
    off = []
    for f in facts(whole["closed"]):
        if f["tested"]:
            share, _ = whole["real"].execute(f["sql"]).fetchone()
            if share is None or abs(float(share) - f["share"]) > .006:
                off.append((f["text"], f["share"], share))
    assert off == []


def test_commands_pass(whole):
    # `check` ends with 1 when figures differ, which stands on its page; what counts here is that nothing real is found
    assert {k: v for k, v in whole["done"].items() if v and not k.startswith("check")} == {}
    assert "Error" not in whole["console"] and whole["console"].count("No real value or row found again") == 2


# --- secrets ---

BY_CHANCE = {"customers_zip", "customers_birth_date"}        # so few zip codes and days exist that an invented one is often somebody's: never in one row together


def secrets(con):
    for s in TRUTH["secrets"]:
        yield s, [str(v) for v, in con.execute(s["sql"]).fetchall() if v is not None and str(v) != ""]


def words_of(text):
    return re.sub(r"[^\w@.+\-]+", " ", text.lower()).replace(". ", " ")


def test_no_secret_in_any_text(whole):
    folder = whole["folder"]
    texts = {p.name: p.read_text() for p in (folder / "closed.json", folder / "closed.html", folder / "check.html", folder / "check_copy.html", *(folder / "agent").glob("*.*"))}
    assert {"closed.json", "closed.html", "profile.json", "README.md"} <= set(texts)
    texts["console"] = whole["console"]
    found = []
    for name, text in texts.items():
        words = f" {words_of(text)} "
        known, quoted = set(words.split()), set(re.findall(r"""(?:["'>]|&quot;|&#x27;|&#39;)([^"'<>&\\\n]{1,12})(?=["'<\\]|&quot;|&#x27;|&#39;)""", text))
        for s, values in secrets(whole["real"]):
            for v in {*values, *(v.rstrip("0").rstrip(".") for v in values if re.fullmatch(r"\d+\.\d+", v))}:
                w = words_of(v).strip()
                if s["id"] == "rare_tax_rate":               # 0.24 can be the share of anything: only next to the name of the column
                    hit = re.search(rf"tax_rate[^\n]{{0,80}}[^\d.]{re.escape(v)}(?!\d)", text)
                elif len(v) <= 3 or v.isdigit():             # `is` is a word, `Jan` a month and 1970 a number: only as a whole value
                    hit = v in quoted and v != "Jan"
                else:
                    hit = w.split()[0] in known and f" {w} " in words
                if hit:
                    found.append((name, s["id"], v))
    assert found == []


@parametrize("where", ["made", "copy", "agent/rows"])
def test_no_secret_in_the_rows(whole, where):
    con = tables(whole["folder"] / where)
    found = {}
    for s, values in secrets(whole["real"]):
        if s["id"] not in BY_CHANCE:
            con.execute("CREATE OR REPLACE TEMP TABLE wanted AS SELECT unnest(?::VARCHAR[]) AS v", [values])
            column = f'"{s["column"]}"::VARCHAR'
            hits = con.execute(f"SELECT count(*) FROM {s['table']} JOIN wanted ON lower({column}) = lower(v)").fetchone()[0]
            if s["column"] == "message":
                hits += con.execute(f"SELECT count(*) FROM {s['table']} JOIN wanted ON contains({column}, v)").fetchone()[0]
            if hits:
                found[s["id"]] = hits
    if where == "copy":                                      # 10,000 of 10 million numbers on both sides: about 10 meet
        assert found.pop("customers_customer_id", 0) <= 25
    if where != "copy":                                      # 60,000 made totals: moved by some cents, the 300 real ones meet one in 8 % of the tries
        assert found.pop("rare_totals", 0) <= 2
    assert found == {}                                       # the rare customer stands out: other amounts and another tax rate, also in the copy
    real = whole["folder"] / "shop" / "customers.parquet"
    assert con.execute(f"SELECT count(*) FROM customers m JOIN '{real}' r USING (zip, birth_date) WHERE year(birth_date) > 1900").fetchone()[0] == 0
