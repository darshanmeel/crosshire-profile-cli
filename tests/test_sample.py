"""check_shape(profile) checks the shape of any profile. Other tests may import it."""
import json
import math
import re

import duckdb
import pytest
import sample

KINDS = set("key id uuid code category flag number amount count date timestamp time text url other "
            "person mail phone address birth_date iban bank health ip".split())
PERSONAL = set("person mail phone address birth_date iban bank health ip".split())
NO_VALUES = PERSONAL | {"key", "id", "uuid", "code", "text", "url"}
PLACES = [0, .001, .01, .05, .1, .2, .3, .4, .5, .6, .7, .8, .9, .95, .99, .999, 1]


def check_shape(profile):
    """Fails with the place that is wrong. Parts that do not apply may be absent, null or empty."""
    json.dumps(profile, allow_nan=False)
    closed, least = profile["anonymized"], profile["least"]
    assert profile["version"] == 1 and isinstance(closed, bool) and profile["options"]["least"] == least
    assert isinstance(profile["left_out"], list) and isinstance(profile["checked"]["against_real_data"], bool)
    tables = profile["tables"]

    def need(x, where, *fields):
        missing = [f for f in fields if f not in x]
        assert not missing, f"{where}: {missing} missing"

    def share(x, where):
        assert isinstance(x, (int, float)) and -1e-9 <= x <= 1 + 1e-9, f"{where}: {x} is not a share"

    def count(x, where, group=False):
        assert isinstance(x, (int, float)) and x >= 0, f"{where}: {x} is not a count"
        if closed:
            assert x == 0 or math.isclose(x, float(f"{x:.1e}")), f"{where}: {x} is not rounded to two digits"
            assert not group or x >= least, f"{where}: group of {x} rows"

    def spread(x, where):
        need(x, where, "quantiles", "ends")
        points, values = [p for p, _ in x["quantiles"]], [v for _, v in x["quantiles"]]
        assert points == PLACES, f"{where}: points {points}"
        assert values == sorted(values), f"{where}: quantiles do not rise"
        assert len(x["ends"]) == 2 and x["ends"][0] <= x["ends"][1], f"{where}: ends"
        if closed:
            assert [values[0], values[-1]] == x["ends"], f"{where}: 0 and 1 are not the ends"

    def pairs(x, where):
        for value, part in x:
            share(part, where)
            assert not closed or round(part * n * 1.06) >= least, f"{where}: a value of fewer than {least} rows"

    for t, table in tables.items():
        need(table, t, "rows", "rows_read", "small", "duplicate_rows", "keys", "columns", "within")
        for f in ("rows", "rows_read", "duplicate_rows"):
            count(table[f], f"{t}.{f}")
        n, columns = table["rows_read"], table["columns"]
        assert closed or table["small"] == (n < 5 * least), f"{t}.small"
        assert not (closed and table["small"] and any(table["within"].values())), f"{t}: small, but has within"
        for key in table["keys"] + [k["columns"] for k in table.get("almost_keys") or []]:
            assert key and set(key) <= set(columns), f"{t}: key {key}"
        for name, c in columns.items():
            at = f"{t}.{name}"
            need(c, at, "type", "kind", "sure", "why", "nulls", "empty", "distinct", "distinct_share", "hidden")
            assert c["kind"] in KINDS, f"{at}: kind {c['kind']}"
            for f in ("sure", "nulls", "empty", "distinct_share"):
                share(c[f], f"{at}.{f}")
            count(c["distinct"], f"{at}.distinct")
            if closed and (c["kind"] in NO_VALUES or table["small"]):
                assert not any(c.get(f) for f in ("values", "numbers", "times")), f"{at}: real values of a {c['kind']}"
            assert not (c.get("values") and c.get("codes")), f"{at}: values and codes"
            assert len(c.get("values") or c.get("codes") or []) <= 200, f"{at}: too many values"
            assert closed or not c.get("codes"), f"{at}: codes in an open profile"
            pairs(c.get("values") or [], f"{at}.values")
            for s in c.get("codes") or []:
                pairs([[None, s]], f"{at}.codes")
            if c.get("values"):
                total = c["nulls"] + c["empty"] + c["values_hidden"] + sum(s for _, s in c["values"])
                assert abs(total - 1) < (.03 if closed else 1e-6), f"{at}: shares add up to {total}"
            if c.get("per_value"):
                spread(c["per_value"], f"{at}.per_value")
            if x := c.get("numbers"):
                need(x, at, "zero", "negative", "step", "spikes", "outliers", "decimals", "integer", "not_finite")
                if c["nulls"] < 1:
                    spread(x, f"{at}.numbers")
                pairs(x["spikes"], f"{at}.spikes")
                for s in (x["zero"], x["negative"], x["not_finite"], x["outliers"]["high"], x["outliers"]["low"]):
                    share(s, f"{at}.numbers")
            if x := c.get("times"):
                need(x, at, "grain", "weekday", "month", "gaps", "infinite", "odd", "odd_share", "has_zone")
                if c["nulls"] < 1:
                    spread(x, f"{at}.times")
                pairs(x["odd"], f"{at}.odd")
                for f, size in (("weekday", 7), ("hour", 24), ("month", 12)):
                    assert not x.get(f) or len(x[f]) == size, f"{at}.{f}"
                    assert sum(x.get(f) or []) < 1.05, f"{at}.{f}: more than 1"
            if x := c.get("text"):
                need(x, at, "patterns", "prefix", "length", "words", "case", "spaces", "other_spelling")
                pairs(x["patterns"], f"{at}.patterns")
                assert all(len(p) <= 40 and not re.search("[B-Zb-z0-8]", p) for p, _ in x["patterns"]), f"{at}: a pattern shows real letters"
                for f in ("length", "words"):
                    if x[f]:
                        spread(x[f], f"{at}.{f}")
                for s in (*x["case"].values(), *x["spaces"].values(), x["other_spelling"]):
                    share(s, f"{at}.text")

        def column(name, where):
            assert name in columns, f"{where}: no column {name}"

        def place(name, at, where):
            column(name, where)
            size = len(columns[name].get("values") or columns[name].get("codes") or [])
            assert at is None or 0 <= at < size, f"{where}: place {at} of {name} is not in its list"

        w = table["within"]
        fields = {"order": ("first", "op", "then", "gap_seconds"), "sums": ("column", "equals", "text", "tolerance"),
                  "running": ("column", "adds", "per", "by"), "same": ("from", "to", "map"), "nulls_together": ("columns",),
                  "null_when": ("column", "when", "at", "else"), "rules": ("column", "is", "when", "at", "text"), "groups": ("kind", "columns")}
        for part, names in fields.items():
            for x in w.get(part) or []:
                at = f"{t}.within.{part}"
                need(x, at, "share", "rows", *names)
                share(x["share"], at)
                count(x["rows"], at, group=True)
                for f in ("first", "then", "column", "adds", "from", "to", "when"):
                    if f in x:
                        column(x[f], at)
                for f in ("columns", "per", "by"):
                    for name in x.get(f, []):
                        column(name, at)
                for term in x.get("equals", []):
                    for factor in (term[1:] if term[0] == "-" else term)[::2]:
                        assert not isinstance(factor, str) or factor in columns, f"{at}: {factor}"
                if "when" in x:
                    place(x["when"], x["at"], at)
                for a, b in x.get("map") or []:
                    place(x["from"], a, at)
                    place(x["to"], b, at)
                if x.get("gap_seconds"):
                    spread(x["gap_seconds"], at)
        if x := w.get("rank_correlation"):
            size = len(x["columns"])
            assert [len(row) for row in x["matrix"]] == [size] * size, f"{t}: matrix"
            assert all(v is None or -1.001 <= v <= 1.001 for row in x["matrix"] for v in row), f"{t}: matrix"
            for name in x["columns"]:
                column(name, "rank_correlation")
        for x in w.get("categories_numbers") or []:
            column(x["number"], "categories_numbers")
            share(x["strength"], f"{t}.{x['category']}.strength")
            for g in x["groups"]:
                place(x["category"], g["at"], "categories_numbers")
                count(g["rows"], f"{t}.{x['category']}", group=True)
                spread(g, f"{t}.{x['category']}.{x['number']}")
        for x in w.get("categories_categories") or []:
            share(x["strength"], f"{t}.{x['a']}.strength")
            for a, b, s, rows in x["cells"]:
                place(x["a"], a, "categories_categories")
                place(x["b"], b, "categories_categories")
                share(s, f"{t}.{x['a']}.{x['b']}")
                count(rows, f"{t}.{x['a']}.{x['b']}", group=True)

    def listed(t, c):
        return tables[t]["columns"][c].get("values") or tables[t]["columns"][c].get("codes") or []

    def gaps(x, names, where):
        share(x["strength"], where)
        for g in x["groups"]:
            assert len(g["at"]) == len(names) and all(0 <= at < len(listed(*c)) for c, at in zip(names, g["at"])), where
            count(g["rows"], where, group=True)
            spread(g, where)

    for b in profile["between"]:
        need(b, "between", "from", "to", "found", "orphans", "nulls", "rows", "per_parent")
        (child, *cols), (parent, *keys) = b["from"], b["to"]
        where = f"{child} -> {parent}"
        assert cols and len(cols) == len(keys), where
        assert set(cols) <= set(tables[child]["columns"]) and set(keys) <= set(tables[parent]["columns"]), where
        assert abs(b["found"] + b["orphans"] + b["nulls"] - 1) < (.02 if closed else 1e-6), f"{where}: shares do not add up to 1"
        if x := b["per_parent"]:
            share(x["none"], where)
            count(x["parents"], where, group=True)
            spread(x, where)
        for x in b.get("values_agree") or []:
            assert x["from"] in tables[child]["columns"] and x["to"] in tables[parent]["columns"], where
        for x in b.get("sums") or []:
            assert x["parent"] in tables[parent]["columns"] and x["how"] in ("sum", "count"), where
            assert x["how"] == "count" or x["child"] in tables[child]["columns"], where
        if x := b.get("time_order"):
            assert x["parent"] in tables[parent]["columns"] and x["child"] in tables[child]["columns"], where
        for x in (b.get("values_agree") or []) + (b.get("sums") or []) + [b["time_order"]] * bool(b.get("time_order")):
            share(x["share"], where)
            count(x["rows"], where, group=True)
        for x in b.get("sums_when") or []:
            assert x["child"] in tables[child]["columns"] and x["parent"] in (None, *tables[parent]["columns"]), where
            assert 0 <= x["at"] < len(tables[parent]["columns"][x["when"]]["values"]), where
            count(x["rows"], where, group=True)
        orders = [(x["gap_by"], [tuple(c) for c in x["gap_by"]["categories"]]) for x in [b.get("time_order") or {}] if x.get("gap_by")]
        for x, names in orders:
            gaps(x, names, where)
    for t, table in tables.items():
        for x in (table["within"] or {}).get("order") or []:
            if x.get("gap_by"):
                gaps(x["gap_by"], [(t, c) for c in x["gap_by"]["categories"]], f"{t}.gap_by")
    for x in profile.get("cases") or []:
        where, rest = f"cases {x['column']}", x["rest"]
        need(x, where, "column", "cases", "rest", "rows")
        assert x["cases"] and all(e["when"] for e in x["cases"][:-1]) and (x["cases"][-1]["when"] or rest is None), where
        for e in x["cases"]:
            share(e["share"], where)
            count(e["rows"], where, group=True)
            for k in e["when"]:
                size = len(listed(*k["column"]))
                assert 0 <= k["at"] < size if "at" in k else k["op"] in ("<", "<=", ">", ">="), where
            assert e.get("is") is not None or "equals" in e or 0 <= e["place"] < len(listed(*x["column"])), where
        for s in (rest or {}).get("shares", []):
            share(s["share"], where)
        if by := (rest or {}).get("by"):
            for g in by["groups"]:
                count(g["rows"], where, group=True)
                spread(g, where)
    for x in profile.get("totals") or []:
        need(x, "totals", "column", "over", "by", "product", "share", "rows", "tolerance")
        assert all(c in tables[t]["columns"] for t, c in [x["column"], *x["product"], *((x["over"], k) for k in x["by"][1])]), "totals"
    for t, x in (profile["over_time"] or {}).items():
        columns = tables[t]["columns"]
        assert x["column"] in columns and x["grain"] in ("day", "month", "year"), f"over_time.{t}"
        assert not x.get("season") or len(x["season"]) == 12, f"over_time.{t}: season"
        for period, rows, *_ in x["rows"]:
            assert rows is None or not closed or rows >= least, f"over_time.{t}: {period} has {rows} rows"
        for c in x.get("changes") or []:
            need(c, f"over_time.{t}", "column", "measure", "from", "before", "after", "rows", "text")
            assert c["column"] in columns and c["measure"] in ("share", "median", "nulls"), f"over_time.{t}"
            assert c["measure"] != "share" or "at" in c, f"over_time.{t}: share of what?"


@pytest.mark.parametrize("make", [sample.open_profile, sample.closed_profile])
def test_shape(make):
    check_shape(make())


def test_every_field_is_filled_somewhere():
    profile = sample.closed_profile()
    tables = profile["tables"].values()
    for part in ("order", "sums", "running", "same", "rank_correlation", "categories_numbers", "categories_categories",
                 "nulls_together", "null_when", "rules", "groups"):
        assert any(t["within"].get(part) for t in tables), part
    columns = [c for t in tables for c in t["columns"].values()]
    for part in ("values", "codes", "numbers", "times", "text", "sequence", "per_value", "hidden", "part"):
        assert any(c.get(part) for c in columns), part
    for part in ("values_agree", "time_order", "sums"):
        assert any(b[part] for b in profile["between"]), part
    assert any(len(b["from"]) == 3 for b in profile["between"]) and any(t["small"] for t in tables)
    assert any(c["times"]["odd"] for c in columns if c.get("times")) and any(c["times"]["has_zone"] for c in columns if c.get("times"))
    assert any(c["numbers"]["spikes"] for c in columns if c.get("numbers"))
    assert profile["over_time"]["orders"]["changes"] and profile["left_out"]


def test_closed_profile_holds_no_rare_text_of_the_tables():
    con = duckdb.connect()
    views = sample.tables(con)
    words = {w for w in strings(sample.closed_profile())}
    for t, view in views.items():
        for name, type_, *_ in con.execute(f"DESCRIBE {view}").fetchall():
            if type_ == "VARCHAR":
                rare = {v for v, in con.execute(f'SELECT "{name}" FROM {view} WHERE length("{name}") > 1 GROUP BY 1 HAVING count(*) < 20').fetchall()}
                assert not rare & words, f"{t}.{name}"


def strings(x):
    if isinstance(x, dict):
        for k, v in x.items():
            yield from strings(v)
    elif isinstance(x, list):
        for v in x:
            yield from strings(v)
    elif isinstance(x, str):
        yield x
        yield from x.split()


def test_same_figures_each_time_and_rules_hold():
    sample._open.cache_clear()
    first = json.dumps(sample.open_profile())
    sample._open.cache_clear()
    profile = sample.open_profile()
    assert json.dumps(profile) == first
    orders = profile["tables"]["orders"]
    for part in ("order", "sums", "running", "null_when", "rules"):
        assert orders["within"][part][0]["share"] == 1, part
    assert orders["duplicate_rows"] == 3 and profile["between"][0]["orphans"] > 0


def test_shape_check_finds_faults():
    def broken(change):
        p = sample.closed_profile()
        change(p)
        with pytest.raises(AssertionError):
            check_shape(p)
    broken(lambda p: p["tables"]["customers"]["columns"]["name"].update(values=[["Anna Amsel", .5]], values_hidden=.5))
    broken(lambda p: p["tables"]["orders"].update(rows=803))
    broken(lambda p: p["tables"]["orders"]["within"]["null_when"][0].update(at=99))
    broken(lambda p: p["tables"]["orders"]["columns"]["amount"]["numbers"]["quantiles"].__setitem__(0, [0, -5]))
    broken(lambda p: p["between"][0].update(orphans=.5))
