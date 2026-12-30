"""Between tables: foreign keys, what parent and child have in common. Over time: growth, season, changes of level.

A foreign key is found by its values: a sample of the different values of a column is looked up in
every key that could fit. Names only decide between keys that fit equally well, and for small
whole numbers, which fit into any numbered table.
"""
from calendar import monthrange
import re
from datetime import datetime, timedelta

import numpy as np

from . import relations as r
from .sources import literal, quote

WORDS_WITHOUT_MEANING = {"id", "no", "nr", "key", "code", "number", "num", "ref", "fk", "pk", "uuid", "sk", "dim", "fact", "tbl", "table", "the", "of"}
JOINED = 2_000_000       # rows of child and parent together that are looked at; whole parents, chosen by their key


def between(con, views, tables, options):
    least = options.get("least") or 20
    found = options["links"] if "links" in options else find_links(con, views, tables)
    owners = options.get("owners") or {}
    out = []
    for link in found:
        child = link[0]
        entry, kids = measure(con, views, link, least)
        if entry["rows"] >= min(least, tables[child]["rows"]) and entry["found"] > .2 * (1 - entry["nulls"]):
            out.append((entry, link, kids))
    out.sort(key=lambda x: (list(tables).index(x[0]["from"][0]), -x[0]["found"]))
    try:
        for i, (entry, link, kids) in enumerate(out):
            if i < 40 and entry["rows"] >= 5 * least:
                more_about(con, views, tables, entry, link, kids, least, owners)
    finally:
        for *_, kids in out:
            con.execute(f"DROP TABLE IF EXISTS {kids}")
    return [entry for entry, *_ in out]


def find_links(con, views, tables):
    """[(child, its columns, parent, its key, compared in lower case)]"""
    return comparable(con, views, tables, singles(con, views, tables) + composites(con, views, tables))[0]


def comparable(con, views, tables, found):
    """(links whose values can be compared, the others as `unlinked`): `by hand` in a text is no UUID, and a join of the two would stop."""
    good = [x for x in found if converts(con, views, tables, x[0], x[1], x[2], x[3])]
    return good, [{"from": [x[0], *x[1]], "to": [x[2], *x[3]]} for x in found if x not in good and len(x[1]) == 1]


def converts(con, views, tables, child, cols, parent, keys):
    """Can every text be read as the type of the column it is compared with?"""
    text = lambda type_: type_.upper().startswith(("VARCHAR", "ENUM"))
    for a, b in zip(cols, keys):
        one, two = tables[child]["columns"][a]["type"], tables[parent]["columns"][b]["type"]
        if text(one) != text(two):
            t, c, type_ = (child, a, two) if text(one) else (parent, b, one)
            if not con.execute(f"SELECT coalesce(bool_and(TRY_CAST({quote(c)}::VARCHAR AS {type_}) IS NOT NULL), true) FROM {views[t]} WHERE {quote(c)} IS NOT NULL").fetchone()[0]:
                return False
    return True


# --- which column points to which key ---

def sort_of(c):
    """Only values of the same sort can point to each other."""
    type_ = c["type"].upper()
    if type_ in ("VARCHAR", "UUID", "TEXT") or type_.startswith("ENUM"):
        return None if c["kind"] in ("text", "url") else "text"
    if re.match(r"U?(TINY|SMALL|BIG|HUGE)?INT(EGER)?$|DECIMAL\(\d+,\s*0\)$", type_):
        return "whole"
    if c["kind"] in r.NAMES | {"number", "amount"} and re.match(r"DECIMAL|DOUBLE|FLOAT", type_) and (c.get("numbers") or {}).get("integer", True):
        return type_                                          # customer numbers stored as DECIMAL(14,2): only with the very same type
    return None


def other_type(con, views, tables):
    """[{from, to}]: columns that hold the keys of another table under the same name, but in another type (BIGINT and DOUBLE, or
    text). They are not linked, and whoever uses the profile must know it."""
    out = []
    same = lambda q: f"coalesce(TRY_CAST({q} AS DOUBLE)::VARCHAR, trim({q}::VARCHAR))"
    for parent, table in tables.items():
        for key in (k[0] for k in table["keys"] if len(k) == 1):
            for child, other in tables.items():
                c = next((c for c in other["columns"] if c.lower() == key.lower() and (words(key) or name_fits(c, parent, key))), None) or \
                    next((c for c in other["columns"] if name_fits(c, parent, key) >= .85 and other["columns"][c]["type"] != table["columns"][key]["type"]), None)
                if child == parent or not c:
                    continue
                one, two = other["columns"][c], table["columns"][key]
                if one["type"] == two["type"] or sort_of(one) == sort_of(two) is not None:
                    continue
                share = con.execute(f"SELECT avg((v IN (SELECT {same(quote(key))} FROM {views[parent]}))::INT) FROM (SELECT DISTINCT {same(quote(c))} AS v FROM {views[child]} WHERE {quote(c)} IS NOT NULL)").fetchone()[0]
                if (share or 0) >= .5 and {"from": [parent, key], "to": [child, c]} not in out:
                    out.append({"from": [child, c], "to": [parent, key]})
    return out + _texts_and_numbers(con, views, tables, out)


def _texts_and_numbers(con, views, tables, known):
    """Keys that are numbers here and texts there, or numbers of two types, whatever the columns are called: orders.besteller '40007919' and
    customers.customer_id. Only when chance cannot hit the keys."""
    is_text = lambda c: c["type"].upper() == "VARCHAR"
    number = lambda t, n: f"(SELECT DISTINCT TRY_CAST({quote(n)} AS HUGEINT) AS v FROM {views[t]} WHERE {quote(n)} IS NOT NULL)"
    digits = {}
    for t, table in tables.items():
        texts = [n for n, c in table["columns"].items() if is_text(c) and c["distinct"] >= 20 and c["kind"] not in ("text", "url")]
        if texts:
            shares = con.execute("SELECT " + ", ".join(f"avg(regexp_full_match(trim({quote(n)}), '[0-9]{{1,18}}')::INT)" for n in texts) + f" FROM {views[t]}").fetchone()
            digits |= {(t, n): c for n, x in zip(texts, shares) if (x or 0) >= .8 for c in [table["columns"][n]]}
    out, paired = [], {tuple(x["from"]) for x in known}
    for parent, key in single_keys(tables):
        k = tables[parent]["columns"][key]
        if is_text(k) and (parent, key) not in digits or not is_text(k) and sort_of(k) == "text" or k["distinct"] < 20:
            continue
        low, high = con.execute(f"SELECT min(v), max(v) FROM {number(parent, key)}").fetchone()
        if low is None or k["distinct"] >= .02 * (high - low):
            continue
        others = [*digits, *((t, n) for t, table in tables.items() for n, c in table["columns"].items() if sort_of(c) not in (None, "text", sort_of(k)) and c["distinct"] >= 20)] if not is_text(k) else [(t, n) for t, table in tables.items() for n, c in table["columns"].items() if sort_of(c) == "whole" and c["distinct"] >= 20]
        for t, n in others:
            if (t, n) in paired or (t, n) == (parent, key):
                continue
            share, rows = con.execute(f"SELECT avg((k.v IS NOT NULL)::INT), sum(x.n) FILTER (WHERE k.v IS NOT NULL) / sum(x.n) FROM (SELECT TRY_CAST({quote(n)} AS HUGEINT) AS v, count(*) AS n FROM {views[t]} WHERE {quote(n)} IS NOT NULL GROUP BY 1) x "
                                      f"LEFT JOIN (SELECT v FROM {number(parent, key)} WHERE v IS NOT NULL) k ON k.v = x.v").fetchone()
            if enough(share or 0, rows or 0) and not any(x["from"] == [parent, key] and x["to"] == [t, n] for x in out):
                out.append({"from": [t, n], "to": [parent, key]})
                paired.add((t, n))
    return out


def words(name):
    parts = re.findall(r"[a-zäöüß]+|[A-ZÄÖÜ]+(?![a-zäöüß])|[A-ZÄÖÜ][a-zäöüß]*|\d+", name)
    plain = {re.sub(r"(ies|y)$", "y", p.lower()).removesuffix("s") for p in parts} - WORDS_WITHOUT_MEANING
    return {re.sub(r"(en|e)$", "", p) if len(p) > 4 else p for p in plain}            # kunde, kunden


def name_fits(column, table, key, same_table=False):
    """0 to 1: does the name of the column speak of this table or key? Best when it says exactly that."""
    mine, theirs, same_name = words(column), words(table), column.lower() == key.lower()
    if not mine or same_table and mine <= theirs:             # line_no does not point to line_id, parent_line may
        return 0
    if mine == theirs:
        return 1 if same_name else .95
    return .9 if same_name else .85 if mine <= theirs else .8 if mine & theirs else 0


def single_keys(tables):
    for t, table in tables.items():
        names = [k[0] for k in table["keys"] if len(k) == 1]
        names += [k["columns"][0] for k in table.get("almost_keys") or [] if len(k["columns"]) == 1 and k["share"] >= .9]
        names += [n for n, c in table["columns"].items() if c["distinct_share"] >= .97 and c["kind"] in r.NAMES | r.PERSONAL and c["nulls"] < .5]
        for name in dict.fromkeys(names):
            if sort_of(table["columns"][name]) and table["columns"][name]["distinct"] > 1:
                yield t, name


def singles(con, views, tables, said=(), near=None):
    """said: [((table, column), (parent, key))] that somebody named: they count whatever the values look like. near: a list that takes
    {from, to, share} of columns that look like the keys of a table, but not surely enough."""
    named = [(t, [c], parent, [key], False) for (t, c), (parent, key) in said]
    return named + [x for x in _singles(con, views, tables, near) if (x[0], x[1]) not in [n[:2] for n in named]]


def chance_free(key):
    """The keys lie so thin among all numbers that nothing else hits them: 600 customer numbers of eight digits, not 1 to 600."""
    ends = [v for _, v in (key.get("numbers") or {}).get("quantiles") or [] if v is not None]
    return bool(ends) and key["distinct"] >= 20 and key["distinct"] < .02 * (ends[-1] - ends[0])


def enough(share, rows):
    """Where chance cannot hit the keys, half of the different values is proof: each orphan is a value of its own, so the rows count too."""
    return share >= .98 or share >= .5 and rows >= .8


def _singles(con, views, tables, near=None):
    columns = [(t, n, c) for t, table in tables.items() for n, c in table["columns"].items() if sort_of(c) and c["distinct"] > 1]
    keys = list(single_keys(tables))
    if not keys:
        return []
    con.execute("CREATE OR REPLACE TEMP TABLE links_values (src INTEGER, v VARCHAR)")
    try:
        for i, (t, n, c) in enumerate(columns):
            part = max(1, int(c["distinct"] // 2000))
            con.execute(f"INSERT INTO links_values SELECT {i}, v FROM (SELECT DISTINCT {quote(n)}::VARCHAR AS v FROM {views[t]} WHERE {quote(n)} IS NOT NULL) "
                        f"WHERE trim(v) <> '' AND hash(v) % {part} = 0 LIMIT 4000")
        fits = {}
        for parent, key in keys:
            k = tables[parent]["columns"][key]
            use = [i for i, (t, n, c) in enumerate(columns) if sort_of(c) == sort_of(k) and (t, n) != (parent, key)]
            if not use:
                continue
            source = f"(SELECT DISTINCT {quote(key)}::VARCHAR AS v FROM {views[parent]} WHERE {quote(key)} IS NOT NULL)"
            rows = con.execute(f"SELECT src, count(*), count(a.v), count(b.v) FROM links_values x LEFT JOIN {source} a ON a.v = x.v "
                               f"LEFT JOIN (SELECT DISTINCT lower(v) AS v FROM {source}) b ON b.v = lower(x.v) WHERE src IN ({', '.join(map(str, use))}) GROUP BY src").fetchall()
            for i, n, exact, lower in rows:
                t, name, c = columns[i]
                fit = name_fits(name, parent, key, t == parent)
                if sort_of(c) != "text" and name.lower() != key.lower() and ([name] in tables[t]["keys"] and words(name) <= words(t)
                                                                              or t != parent and name.lower() in map(str.lower, tables[parent]["columns"])):
                    continue                          # invoice_id of invoice names its own row, run_id of run_steps is not its key
                share, most = believable(c, k, fit, n, exact / n, lower / n, t == parent), max(exact, lower) / n
                if not share and t != parent and n >= 20 and most >= .2 and [name] not in tables[t]["keys"]:
                    thin = sort_of(c) != "text" and chance_free(k) and spread_out(k)
                    if thin or c["kind"] in ("id", "code") and (sort_of(c) == "text" or reaches(c, k) and c["distinct"] >= .5 * k["distinct"]):
                        rows_in = con.execute(f"SELECT avg((lower({quote(name)}::VARCHAR) IN (SELECT lower(v) FROM {source}))::INT) FROM {views[t]} WHERE {quote(name)} IS NOT NULL").fetchone()[0] or 0
                        share = most if thin and enough(most, rows_in) else 0
                        if not share and near is not None and max(most, rows_in) >= .5:
                            near.append({"from": [t, name], "to": [parent, key], "share": round(rows_in, 2)})
                if share:
                    fits.setdefault((t, name), []).append((share, fit, -list(tables).index(parent), parent, key, lower > exact * 1.01 + 1))
    finally:
        con.execute("DROP TABLE IF EXISTS links_values")
    best = {}
    for child, options in fits.items():
        best[child] = max(options, key=lambda o: (round(o[0], 1) if o[0] < .97 else 1, o[1], round(o[0], 2), tables[o[3]]["rows"], o[2]))
    out = []
    for (t, name), (share, fit, _, parent, key, lower) in best.items():
        back = next((o for o in fits.get((parent, key), []) if o[3:5] == (t, name)), None)
        mine = (round(share, 2), fit, tables[parent]["rows"], -list(tables).index(parent))
        if back and (round(back[0], 2), back[1], tables[t]["rows"], -list(tables).index(t)) > mine:
            continue                                  # two keys with the same values: the fuller table is the parent
        out.append((t, [name], parent, [key], lower))
    return out


def spread_out(key):
    """Thin also without the ends: the keys 1 to 1000 and a single one at a million are not."""
    middle = [v for p, v in (key.get("numbers") or {}).get("quantiles") or [] if v is not None and .05 <= p <= .95]
    return len(middle) > 1 and key["distinct"] < .02 * (middle[-1] - middle[0])


def believable(child, parent, name, n, exact, lower, same_table):
    """The share found, or 0 when chance could explain it."""
    share = max(exact, lower) if lower > exact * 1.01 else exact
    if sort_of(child) != "text":
        if not same_table and n >= 20 and share >= .98 and chance_free(parent):
            return share                                      # whatever the column is called: buyer, bill_to, amount
        if child["kind"] not in r.NAMES | {"category", "number", "other", "date"} or child["kind"] != "id" and not reaches(child, parent):
            return 0
        wide = child["distinct"] >= .5 * parent["distinct"] and child["distinct"] >= 20
        wide = wide or same_table and child["distinct"] >= 20 and child["nulls"] > 0        # a tree: the first ones have no parent
        if name >= .7:
            return share if share >= .5 else 0
        return share if share >= .98 and child["kind"] == "id" and wide else 0
    if n >= 50 and parent["distinct"] >= 50:
        return share if share >= .3 else 0
    if child["distinct"] < 3 and name == 0:
        return 0
    return share if share >= (.7 if name else .95) else 0


def reaches(child, parent):
    """A count of rows (3, 5, 7) fits into the first keys of any numbered table; a real key goes on to the later ones."""
    high = (child.get("numbers") or {}).get("quantiles")
    keys = (parent.get("numbers") or {}).get("quantiles")
    return not high or not keys or high[-1][1] >= keys[len(keys) // 2][1]


def composites(con, views, tables):
    out = []
    for parent, table in tables.items():
        for keys in [k for k in table["keys"] if 2 <= len(k) <= 4][:3]:
            for child, other in tables.items():
                if child == parent:
                    continue
                names = {n.lower(): n for n in other["columns"]}
                cols = [names.get(k.lower()) or next((n for n in other["columns"] if words(n) and words(n) == words(k)), None) for k in keys]
                if any(set(k) < set(cols) for k in other["keys"]):          # each row of job_runs is one run already: its start time adds nothing
                    continue
                if None in cols or any(sort_of(other["columns"][a]) != sort_of(table["columns"][b]) and other["columns"][a]["type"] != table["columns"][b]["type"]
                                       for a, b in zip(cols, keys)) or not converts(con, views, tables, child, cols, parent, keys):
                    continue
                filled = " AND ".join(f"{quote(a)} IS NOT NULL" for a in cols)
                n, hit = con.execute(f"SELECT count(*), count(hit) FROM (SELECT DISTINCT {', '.join(map(quote, cols))} FROM {views[child]} WHERE {filled} LIMIT 20000) a LEFT JOIN "
                                     f"(SELECT DISTINCT {', '.join(map(quote, keys))}, true AS hit FROM {views[parent]}) b ON {same_keys(cols, keys)}").fetchone()
                back = any(sorted(map(str.lower, k)) == sorted(map(str.lower, cols)) for k in other["keys"])
                if n and hit >= .5 * n and not (back and (other["rows"], list(tables).index(child)) > (table["rows"], list(tables).index(parent))):
                    out.append((child, cols, parent, keys, False))
    return out


def same_keys(cols, keys, ignore_case=False, a="a", b="b"):
    side = (lambda t, c: f"lower({t}.{quote(c)}::VARCHAR)") if ignore_case else (lambda t, c: f"{t}.{quote(c)}")
    return " AND ".join(f"{side(a, x)} = {side(b, y)}" for x, y in zip(cols, keys))


def measure(con, views, link, least):
    child, cols, parent, keys, ignore_case = link
    side = (lambda c: f"lower({quote(c)}::VARCHAR)") if ignore_case else quote          # a UUID beside its text in capitals
    kids = f"links_kids_{next(r.number_of_frame)}"
    names = [f"k{i}" for i in range(len(cols))]
    con.execute(f"CREATE TEMP TABLE {kids} AS SELECT {', '.join(f'{side(c)} AS {k}' for c, k in zip(cols, names))}, count(*) AS n FROM {views[child]} GROUP BY ALL")
    parents = f"(SELECT DISTINCT {', '.join(f'{side(c)} AS {k}' for c, k in zip(keys, names))}, true AS hit FROM {views[parent]} WHERE {' AND '.join(f'{quote(c)} IS NOT NULL' for c in keys)})"
    null = " OR ".join(f"a.{k} IS NULL" for k in names)
    join = " AND ".join(f"a.{k} = b.{k}" for k in names)
    rows, found, nulls, *spread, everyone = con.execute(
        f"SELECT sum(n), coalesce(sum(n) FILTER (WHERE hit), 0), coalesce(sum(n) FILTER (WHERE {null}), 0), {r.spread_sql('CASE WHEN hit THEN n END', least)}, "
        f"(SELECT count(*) FROM {parents}) FROM {kids} a LEFT JOIN {parents} b ON {join}").fetchone()
    rows, found, nulls = int(rows or 0), int(found), int(nulls)
    per_parent = {"none": (everyone - spread[0]) / everyone, "parents": spread[0], **r.spread_of(spread)} if spread[0] else None
    return {"from": [child, *cols], "to": [parent, *keys], "found": found / rows if rows else 0, "orphans": (rows - found - nulls) / rows if rows else 0,
            "nulls": nulls / rows if rows else 0, "rows": found, "ignore_case": ignore_case, "per_parent": per_parent,
            "values_agree": [], "time_order": None, "sums": []}, kids


# --- what both have in common ---

def more_about(con, views, tables, entry, link, kids, least, owners):
    child, cols, parent, keys, ignore_case = link
    above = parent if parent != child else f"parent {parent}"     # a table that points to itself: both sides need a name
    columns, picks = [], []
    for side, table, skip, letter in ((0, child, cols, "a"), (1, parent, keys, "b")):
        useful = [(n, c) for n, c in tables[table]["columns"].items() if n not in skip and c["nulls"] < 1 and c["distinct"] > 1
                  and c["kind"] not in ("key", "uuid", "text", "url") and not r.NESTED.match(c["type"].upper())]
        for i, (n, c) in enumerate(useful[:60]):
            columns.append(r.column([above if side else table, n], f"{letter}{i}", r.as_read(c), side))
            picks.append(f"{r.pick(letter, n, c)} AS {letter}{i}")
    picks += [f"a.{quote(c)} AS k{i}" for i, c in enumerate(cols)] + ["a.owner_"] * (views[child] in owners)
    names = ", ".join(map(quote, keys))
    source = (f"(SELECT {', '.join(picks)} FROM {owners.get(views[child], views[child])} a JOIN (SELECT DISTINCT ON ({names}) * FROM {views[parent]} WHERE {quote(keys[0])} IS NOT NULL) b "
              f"ON {same_keys(cols, keys, ignore_case)})")
    if entry["per_parent"]:
        entry["per_parent"]["by"], entry["per_parent"]["only_when"] = children_by(con, owners.get(views[parent], views[parent]), tables[parent], keys, kids, ignore_case, least, views[parent] in owners)
    if len({c["side"] for c in columns}) < 2:
        return
    key_hash = f"hash({', '.join(f'k{i}' for i in range(len(cols)))})"
    part = max(1, entry["rows"] // JOINED)
    both = f"links_joined_{next(r.number_of_frame)}"
    con.execute(f"CREATE TEMP TABLE {both} AS SELECT * FROM {source} WHERE {key_hash} % {part} = 0")
    by = f"hash({', '.join([f'k{i}' for i in range(len(cols))] + [c['sql'] for c in columns if not c['side'] and c['sort'] != 'nested'][:4])})"
    try:
        f = r.frame(con, both, con.execute(f"SELECT count(*) FROM {both}").fetchone()[0], columns, least, by=by, owned=views[child] in owners)
        f["joined"] = True
        f["scale"] = repeats(f, len(cols), (entry["per_parent"] or {}).get("parents") or 1)
        always = one_value(f)
        # formulas of each table are known: they are not looked for again
        by_name = {tuple(c["name"]): id(c) for c in columns}
        for t, facts in ((child, tables[child]), (above, tables[parent])):
            for x in (facts.get("within") or {}).get("sums") or []:
                used = [by_name.get((t, n)) for term in x["equals"] for n in term if isinstance(n, str)]
                if (t, x["column"]) in by_name:
                    f["explained"][by_name[t, x["column"]]] = [u for u in used if u]
        entry["values_agree"], same = agreements(f)
        entry["sums"] = parent_sums(f, key_hash)
        if when := parent_sums_when(f, key_hash, entry["sums"]):
            entry["sums_when"] = when
        # what follows in the parent from a column that the child repeats says nothing new; numbers stay for "a <= b"
        given = [(x["from"], x["to"]) for x in (tables[parent].get("within") or {}).get("same") or []]
        repeated = {name for _, name in same}
        repeated |= {b for a, b in given if a in repeated} | {a for a, b in given if b in repeated}
        f["columns"] = [c for c in f["columns"] if c["name"] not in same and c["kind"] not in r.NAMES | r.PERSONAL
                        and (not c["side"] or c["name"][1] not in repeated or c["sort"] == "number")]
        f["repeated"] = {id(c) for c in f["columns"] if c["side"] and c["name"][1] in repeated}
        kinds = {c["side"] for c in f["columns"]}
        enough = len(kinds) == 2 and f["m"] >= 5 * least
        joined = {} if not enough else joined_rules(f) if child != parent else r.find_orders(f)
        times = [x for x in joined.get("order", []) if x["gap_seconds"] and x["first"][0] == above and x["then"][0] == child]
        if times:
            best = max(times, key=lambda x: (x["share"], x["rows"], -abs(x["gap_seconds"]["quantiles"][8][1])))
            joined["order"].remove(best)
            entry["time_order"] = {"parent": best["first"][1], "child": best["then"][1]} | {k: best[k] for k in ("share", "rows", "gap_seconds", "grain", "gap_by") if k in best}
        if child != parent:                           # [table, column] cannot say which side of one table is meant
            entry["joined"] = {k: v for k, v in (joined | {"always": always}).items() if v}
    finally:
        con.execute(f"DROP TABLE IF EXISTS {both}")


def one_value(f):
    """Who assists is always a nurse, though there are doctors too. As a condition of other rules such a category says nothing."""
    out = []
    for c in f["columns"]:
        if c["category"] and c["side"]:
            rows = np.bincount(c["place"][c["place"] >= 0], minlength=len(c["values"]))
            at = int(rows.argmax())
            if rows[at] >= .995 * f["m"]:
                c["category"] = False
                if c["facts"]["values"][at][1] <= .9:
                    out.append(({"column": c["name"], "place": at}, "true", f"coalesce({r.is_sql(c, at)}, false)"))
    return r.confirm(f, out)


def repeats(f, k, parents):
    """How many independent rows one row counts for: 150 devices stay 150 also when each has 6,000 readings of the same unit."""
    own = [c for c in f["columns"] if not c["side"] and c["sort"] != "nested"]
    if not own or parents >= .5 * f["n"]:
        return lambda *columns: 1
    keys = ", ".join(f"k{i}" for i in range(k))
    row = f["con"].execute(f"SELECT {', '.join(f'sum(n) FILTER (one{i}) / sum(n)' for i in range(len(own)))} FROM (SELECT count(*) AS n, "
                           f"{', '.join(f'min(hash({c["sql"]})) = max(hash({c["sql"]})) AS one{i}' for i, c in enumerate(own))} FROM {f['source']} GROUP BY {keys})").fetchone()
    fixed = {id(c) for c, share in zip(own, row) if (share or 0) >= .8}
    return lambda *columns: parents / f["n"] if all(c["side"] or id(c) in fixed for c in columns) else 1


def joined_rules(f):
    sums = r.find_sums(f) if len(r.sorted_by(f, "number")) <= 60 else []
    out = {"sums": [s for s in sums if "when" not in s]}
    out |= r.find_orders(f)
    f["columns"] = [c for c in f["columns"] if id(c) not in f["repeated"]]
    out["categories_numbers"] = r.categories_numbers(f)
    out["categories_categories"] = r.categories_categories(f)
    out["categories_times"] = r.categories_times(f)
    out |= r.find_nulls(f)
    out["rules"] = r.find_constants(f)
    out["limits"] = r.find_limits(f)
    return {k: v[:10] for k, v in out.items()}


def agreements(f):
    """Columns that hold the same value in child and parent. Gives also the parent columns that say nothing new."""
    empty = f["con"].execute(f"SELECT {r.hash_sql(literal(''))}").fetchone()[0]
    rng = np.random.default_rng(4)
    hits = []
    for a in [c for c in f["columns"] if not c["side"]]:
        options = []
        for b in [c for c in f["columns"] if c["side"]]:
            if a["sort"] != b["sort"] or a["sort"] == "other" and sort_of(a["facts"]) != sort_of(b["facts"]):
                continue
            by_number = a["x"] is not None
            x, y = (a["x"], b["x"]) if by_number else (a["hash"], b["hash"])
            known = ~np.isnan(x) & ~np.isnan(y) if by_number else (x != 0) & (y != 0) & (x != empty) & (y != empty)
            if known.sum() < f["least"]:
                continue
            x, y = x[known], y[known]
            share, chance = (x == y).mean(), (x == rng.permutation(y)).mean()
            if share >= .8 and share - chance >= .7 * (1 - chance) and chance < .98:
                options.append((round(share, 2), a["name"][1] == b["name"][1], share, a, b))
        if options:
            hits.append(max(options, key=lambda o: o[:3])[3:])
    full = lambda c: f"{c['sql']} IS NOT NULL" + (f" AND {c['sql']}::VARCHAR <> ''" if c["sort"] == "other" else "")
    side = lambda c: f"({c['x_sql']})" if c["x_sql"] else c["sql"]
    found = r.confirm(f, [({"from": a["name"][1], "to": b["name"][1]}, f"{full(a)} AND {full(b)}", f"{side(a)} = {side(b)}") for a, b in hits], .75)
    same = [b["name"] for a, b in hits if any(x["from"] == a["name"][1] and x["share"] >= .95 for x in found)]
    return found, same


def parent_sums(f, key_hash):
    """A number of the parent that is the sum or the count of its children."""
    children = [c for c in r.sorted_by(f, "number") if not c["side"]][:30]
    parents = [c for c in r.sorted_by(f, "number") if c["side"]][:30]
    if not parents:
        return []
    part = max(1, f["n"] // 40_000)
    got = list(f["con"].execute(f"SELECT {key_hash} AS g, {', '.join(c['x_sql'] for c in parents + children)} FROM {f['source']} WHERE {key_hash} % {part} = 0 "
                                "ORDER BY g LIMIT 200000").fetchnumpy().values())
    g = np.ma.filled(got[0], 0)
    if len(g) == 0:
        return []
    start = np.flatnonzero(np.r_[True, g[1:] != g[:-1]])
    count = np.diff(np.r_[start, len(g)])
    numbers = [np.ma.filled(x.astype(float), np.nan) for x in got[1:]]
    totals = [("count", None, count)] + [("sum", c, np.add.reduceat(np.nan_to_num(x), start)) for c, x in zip(children, numbers[len(parents):])]
    several = count > 1
    hits = []
    for p, x in zip(parents, numbers):
        x = x[start]
        known = ~np.isnan(x)
        digits = r.decimals_of(x)
        near = (.51 * 10.0 ** -digits if digits is not None else 1e-6 * np.nanmean(np.abs(x))) if known.any() else 0
        best = None
        for how, c, total in totals:
            good = np.abs(total - x) <= near + 1e-9 * np.abs(np.nan_to_num(x))
            proof = known & several & (x != 0)
            if proof.sum() >= f["least"] and good[known].mean() >= .9 and good[proof].mean() >= .8 and np.unique(x[proof]).size > 1:
                if best is None or good[known].mean() > best[0]:
                    best = (good[known].mean(), p, how, c, near)
        if best:
            hits.append(best[1:])
    if not hits:
        return []
    f["explained"] |= {id(p): [id(c)] for p, how, c, _ in hits if c}
    keys = ", ".join(sorted(set(re.findall(r"k\d+", key_hash))))
    inner = ", ".join(f"any_value({p['x_sql']}) AS p{i}, {f'coalesce(sum({c["x_sql"]}), 0)' if c else 'count(*)'} AS s{i}" for i, (p, _, c, _) in enumerate(hits))
    outer = ", ".join(f"count(p{i}), count(*) FILTER (WHERE abs(p{i} - s{i}) <= {near} + 1e-9 * abs(p{i}))" for i, (*_, near) in enumerate(hits))
    row = f["con"].execute(f"SELECT {outer} FROM (SELECT {inner} FROM {f['source']} GROUP BY {keys})").fetchone()
    return [{"parent": p["name"][1], "child": c["name"][1] if c else None, "how": how, "share": row[2 * i + 1] / row[2 * i], "rows": row[2 * i]}
            for i, (p, how, c, _) in enumerate(hits) if row[2 * i] >= f["least"] and row[2 * i + 1] >= .9 * row[2 * i]]


def parent_sums_when(f, key_hash, known):
    """Payments add up to the total, those of a returned order to 0: a sum that holds for some places of a category of the parent."""
    done = {x["child"] for x in known}
    children = [c for c in r.sorted_by(f, "number") if not c["side"] and c["name"][1] not in done and (c["facts"].get("distinct") or 0) > 20][:12]
    parents = [c for c in r.sorted_by(f, "number") if c["side"] and (c["facts"].get("distinct") or 0) > 20][:20]
    cats = [c for c in f["columns"] if c["side"] and c["category"] and len(c["values"]) <= 20][:12]
    if not children or not cats:
        return []
    part = max(1, f["n"] // 40_000)
    picks = [c["x_sql"] for c in parents + children] + [r.place_sql(c) for c in cats]
    got = list(f["con"].execute(f"SELECT {key_hash} AS g, {', '.join(f'{p} AS p{i}' for i, p in enumerate(picks))} FROM {f['source']} WHERE {key_hash} % {part} = 0 "
                                "ORDER BY g LIMIT 200000").fetchnumpy().values())
    g = np.ma.filled(got[0], 0)
    if not len(g):
        return []
    start = np.flatnonzero(np.r_[True, g[1:] != g[:-1]])
    several = np.diff(np.r_[start, len(g)]) > 1
    numbers = [np.ma.filled(x.astype(float), np.nan) for x in got[1:]]
    above, places = [x[start] for x in numbers[:len(parents)]], [np.nan_to_num(x[start], nan=-1).astype(int) for x in numbers[len(parents) + len(children):]]
    hits = []
    for c, x in zip(children, numbers[len(parents):]):
        total, any_ = np.add.reduceat(np.nan_to_num(x), start), np.maximum.reduceat(np.abs(np.nan_to_num(x)), start) > 0
        digits = r.decimals_of(x)
        if digits is None:
            continue
        near = .51 * 10.0 ** -digits
        wanted = [(None, np.zeros(len(start)))] + list(zip(parents, above))
        best = {}
        for i, cat in enumerate(cats):
            for at in range(len(cat["values"])):
                mine = (places[i] == at) & any_
                if (mine & several).sum() < max(5, f["least"] / part):
                    continue
                for p, v in wanted:
                    fits = np.abs(total - v) <= near
                    share, other = fits[mine].mean(), fits[any_ & (places[i] >= 0)].mean()
                    if share >= .99 and fits[mine & several].mean() >= .99 and other <= .985 and np.unique(x[np.isin(np.repeat(np.arange(len(start)), np.diff(np.r_[start, len(g)])), np.flatnonzero(mine))]).size > 5:
                        best.setdefault(i, []).append((p, c, cat, at, near))
                        break
        if best:
            hits += max(best.values(), key=lambda b: sum((places[cats.index(b[0][2])] == at).sum() for *_, at, _ in b))
    keys = ", ".join(sorted(set(re.findall(r"k\d+", key_hash))))
    out = []
    for p, c, cat, at, near in hits[:12]:
        want = f"any_value({p['x_sql']})" if p else "0"
        n, good, *who = f["con"].execute(f"SELECT count(*), count(*) FILTER (abs(s - p) <= {near}){f', {r.OWNERS}' if f['owned'] else ''} "
                                         f"FROM (SELECT sum({c['x_sql']}) AS s, {want} AS p{', any_value(owner_) AS owner_' if f['owned'] else ''} FROM {f['source']} "
                                   f"WHERE {r.is_sql(cat, at)} GROUP BY {keys})").fetchone()
        if n >= f["least"] and good >= .98 * n:
            out.append({"parent": p["name"][1] if p else None, "child": c["name"][1], "how": "sum", "when": cat["name"][1], "at": at, "share": good / n, "rows": n, **({"owners": who[0]} if who else {})})
    return out


def children_by(con, view, table, keys, kids, ignore_case, least, owned=False):
    """Children per category of the parent, and columns that are filled only where children exist."""
    cats = [c for n, facts in table["columns"].items() if n not in keys and (c := r.column(n, r.read_sql(n, facts), r.as_read(facts)))["category"]][:20]
    empties = [n for n, c in table["columns"].items() if .01 < c["nulls"] < .99 and n not in keys][:20]
    if not cats and not empties:
        return [], []
    side = (lambda c: f"lower(p.{quote(c)}::VARCHAR)") if ignore_case else (lambda c: f"p.{quote(c)}")
    join = " AND ".join(f"{side(c)} = k.k{i}" for i, c in enumerate(keys))
    names = [f"c{i}" for i in range(len(cats))] + [f"e{i}" for i in range(len(empties))]
    picks = ", ".join([f"{r.place_sql(c)} AS c{i}" for i, c in enumerate(cats)] + [f"({quote(n)} IS NOT NULL)::INTEGER AS e{i}" for i, n in enumerate(empties)])
    rows = con.execute(f"SELECT grouping_id({', '.join(names)}), {', '.join(names)}, count(*), count(*) FILTER (WHERE n = 0), sum(n), sum(n * n), {r.OWNERS if owned else 'NULL'} FROM "
                       f"(SELECT {picks}, coalesce(k.n, 0)::DOUBLE AS n{', owner_' if owned else ''} FROM {view} p LEFT JOIN {kids} k ON {join}) "
                       f"GROUP BY GROUPING SETS ({', '.join(f'({n})' for n in names)})").fetchall()
    by, only = [], []
    for i, name in enumerate(names):
        mine = [(x[1 + i], *x[-5:]) for x in rows if x[0] == (1 << len(names)) - 1 - (1 << (len(names) - 1 - i)) and x[1 + i] is not None]
        if len(mine) < 2:
            continue
        if i < len(cats):
            total, sums, squares = (sum(x[j] for x in mine) for j in (1, 3, 4))
            spread = squares - sums ** 2 / total
            strength = (sum(x[3] ** 2 / x[1] for x in mine) - sums ** 2 / total) / spread if spread > 0 else 0
            if strength >= .02 and strength * total > 10 * len(mine):
                groups = [{"at": None if x[0] == -2 else x[0], "rows": x[1], "none": x[2] / x[1], "mean": x[3] / x[1], **({"owners": x[5]} if owned else {})} for x in sorted(mine, key=lambda x: (x[0] < 0, x[0]))]
                by.append({"category": cats[i]["name"], "strength": strength, "groups": groups})
        else:
            has = {x[0]: (1 - x[2] / x[1], x[1]) for x in mine}
            if has[1][0] - has[0][0] >= .8 and min(has[0][1], has[1][1]) >= least:
                only.append({"filled": empties[i - len(cats)], "share": has[1][0], "rows": has[1][1], "else": has[0][0]})
    return sorted(by, key=lambda x: -x["strength"])[:2], sorted(only, key=lambda x: x["else"] - x["share"])[:2]


# --- over time ---

def over_time(con, views, tables, options):
    out, least = {}, options.get("least") or 20
    for t, table in tables.items():
        if table["rows"] < 5 * least or not main_time(table):
            continue
        source, owned, temp = r.source_of(con, views[t], table["columns"], options)
        try:
            if found := table_over_time(con, source, table, least, owned):
                out[t] = found
        finally:
            if temp:
                con.execute(f"DROP TABLE {temp}")
    return out


def main_time(table):
    """The time a row belongs to: always filled, and the one the keys follow."""
    followed = [x["follows"] for x in (table.get("within") or {}).get("follows") or []]
    first = [x["first"] for x in (table.get("within") or {}).get("order") or []]
    times = [(n, c) for n, c in table["columns"].items() if r.as_read(c)["type"].startswith(("DATE", "TIMESTAMP")) and c["kind"] != "birth_date"
             and c["nulls"] < .5 and c["distinct"] >= 5]
    return min(times, key=lambda x: (x[0] not in followed, round(x[1]["nulls"], 2), x[0] not in first))[0] if times else None


def table_over_time(con, view, table, least, owned):
    name = main_time(table)
    n = table.get("rows_read") or table["rows"]
    time = r.column(name, quote(name), r.as_read(table["columns"][name]))
    t = f"to_timestamp({time['x_sql']})::TIMESTAMP"
    low, high = con.execute(f"SELECT min({t}), max({t}) FROM {view}").fetchone()
    if low is None or (high - low).days < 5:
        return None
    grain, form = ("day", "%Y-%m-%d") if (high - low).days < 92 else ("month", "%Y-%m") if (high - low).days < 366 * 30 else ("year", "%Y")
    rows = con.execute(f"SELECT strftime({t}, '{form}') AS p, count(*){f', {r.OWNERS}' if owned else ''} FROM {view} WHERE {time['x_sql']} IS NOT NULL GROUP BY p ORDER BY p").fetchall()
    out = {"column": name, "grain": grain, "rows": [list(x) for x in rows], "growth_per_year": None, "season": None, "changes": []}
    if grain == "month":
        out["growth_per_year"], out["season"] = growth_and_season([x[:2] for x in rows], low, high)
    if len(rows) >= 6:
        out["changes"] = changes(con, view, table, n, time, t, form, [x[0] for x in rows], least, owned)
    return out


def growth_and_season(rows, low, high):
    """Growth from whole months one year apart; season: mean of each month, growth taken out. None where chance gives as much."""
    index = lambda p: int(p[:4]) * 12 + int(p[5:]) - 1
    by_month = {index(p): k for p, k in rows}
    first, last = min(by_month), max(by_month)
    if low.day > 3:
        first += 1
    if (high + timedelta(days=3)).month == high.month:
        last -= 1
    n = whole_months({m: by_month.get(m, 0) for m in range(first, last + 1)})
    first = min(n, default=0)
    ups = {m: n[m] / n[m - 12] for m in n if n.get(m - 12)}
    for m in sorted(ups)[:-4:-1]:                            # orders of December that are not sent yet: the last months fall behind
        usual = np.median(list(ups.values()))
        if abs(ups[m] - usual) < usual * max(.25, 4 / np.sqrt(max(n[m], 1))):
            break
        del n[m]
    later = [m for m in n if m - 12 in n]
    before = sum(n[m - 12] for m in later)
    if len(later) < 6 or not before:
        return None, None
    after = sum(n[m] for m in later)
    growth = after / before
    if not after:
        return None, None
    # what the months of one year apart differ by beside growth is noise too, also in big tables
    ups = np.array([n[m] - growth * n[m - 12] for m in later])
    doubt = np.sqrt(max((ups ** 2).sum(), after + growth ** 2 * before)) / before
    grows = growth - 1 if abs(growth - 1) > 2.5 * doubt else None
    growth = growth if grows is not None else 1
    if len(n) < 24:
        return grows, None
    level = {m: k / growth ** ((m - first) / 12) for m, k in n.items()}
    season = [np.mean([k for m, k in level.items() if m % 12 == i]) for i in range(12)]
    if not returns({m: k * 30.44 / monthrange(m // 12, m % 12 + 1)[1] for m, k in level.items()}):       # a short February is no season
        return grows, None
    return grows, [float(s / np.mean(season)) for s in season]


def whole_months(n):
    """Without the thin months at both ends: bookings start months before the first stay, the last file is not complete."""
    months = sorted(n)
    for order in (months, months[::-1]):
        for i, m in enumerate(order[:6]):
            next_ = [n[x] for x in order[i + 1:i + 4] if x in n]
            if len(next_) < 3 or n[m] >= .6 * np.mean(next_) or np.mean(next_) - n[m] < 4 * np.sqrt(np.mean(next_)):
                break
            del n[m]
    return n


def returns(level):
    """Do the months differ by more than chance, and more than the same month differs from year to year?"""
    season = [np.mean([k for m, k in level.items() if m % 12 == i]) for i in range(12)]
    mean = np.mean(list(level.values()))
    if mean <= 0:
        return False
    between = sum((season[m % 12] - mean) ** 2 for m in level)
    inside = sum((k - season[m % 12]) ** 2 for m, k in level.items())
    chance = between / mean                                # 11 on average when rows fall evenly
    return chance > 35 and between / 11 > 3 * inside / max(1, len(level) - 12)


def best_step(y, weight):
    """The place where a series changes its level, or None: one jump that explains most of the ups and downs."""
    known = np.isfinite(y) & (weight > 0)
    if known.sum() < 6:
        return None
    y, w, at = y[known], weight[known], np.flatnonzero(known)
    cw, cy, cyy = np.cumsum(w), np.cumsum(w * y), np.cumsum(w * y * y)
    total = cyy[-1] - cy[-1] ** 2 / cw[-1]
    if total <= 1e-12:
        return None
    left = np.arange(3, len(y) - 2)                       # at least three periods on each side
    inside = cyy[-1] - cy[left - 1] ** 2 / cw[left - 1] - (cy[-1] - cy[left - 1]) ** 2 / (cw[-1] - cw[left - 1])
    i = int(left[np.argmin(inside)])
    before, after = cy[i - 1] / cw[i - 1], (cy[-1] - cy[i - 1]) / (cw[-1] - cw[i - 1])
    clear = 1 - inside.min() / total
    if clear < .7 or abs(y[i] - y[i - 1]) < .6 * abs(after - before) or np.sign(y[i] - y[i - 1]) != np.sign(after - before):
        return None
    return at[i], before, after, clear


def changes(con, view, table, n, time, t, form, periods, least, owned):
    columns = [r.column(name, quote(name), r.as_read(c)) for name, c in table["columns"].items() if c["kind"] not in r.NAMES | r.PERSONAL and c["distinct"] > 0]
    columns = [time] + [c for c in columns if c["name"] != time["name"] and c["sort"] != "nested"]
    f = r.frame(con, view, n, columns, least)
    con.execute(f"DROP TABLE IF EXISTS {f['sample']}")
    place = {p: i for i, p in enumerate(periods)}
    known = np.flatnonzero(~np.isnan(time["x"]))
    days = np.unique(np.floor(time["x"][known] / 86400))
    names = [(datetime(1970, 1, 1) + timedelta(days=int(d))).strftime(form) for d in days]
    at = np.array([place.get(x, 0) for x in names])[np.searchsorted(days, np.floor(time["x"][known] / 86400))]
    size = len(periods)
    rows = np.bincount(at, minlength=size).astype(float)
    hits = []

    def share(c, flag, use, measure, spot=None):
        k = np.bincount(at[use], minlength=size).astype(float)
        with np.errstate(all="ignore"):
            y = np.bincount(at[use], flag[use], minlength=size) / k
        step = best_step(y, np.where(k >= 5, k, 0))
        if step:
            i, before, after, clear = step
            p, a, b = flag[use].mean(), k[:i].sum(), k[i:].sum()
            if abs(after - before) >= max(.03, .25 * max(before, after)) and abs(after - before) > 6 * np.sqrt(p * (1 - p) * (1 / a + 1 / b)):
                hits.append((clear * abs(after - before), c, measure, spot, periods[i]))

    for c in columns[1:]:
        null = c["null"][known]
        if .01 < null.mean() < .99:
            share(c, null.astype(float), np.ones(len(known), bool), "nulls")
        if c["values"] and len(c["values"]) <= 200 and (c["category"] or c["sort"] == "number"):
            for spot in [i for i in range(min(12, len(c["values"]))) if c["category"] or c["facts"]["values"][i][1] >= .05]:
                share(c, (c["place"][known] == spot).astype(float), ~null, "share", spot)
        if c["sort"] == "number" and c["facts"]["distinct"] > 20:
            x = c["x"][known]
            y = np.array([np.nanmedian(v) if len(v := x[at == i][~np.isnan(x[at == i])]) >= 10 else np.nan for i in range(size)])
            step = best_step(y, np.where(np.isnan(y), 0, rows))
            if step and abs(step[2] - step[1]) >= .1 * max(abs(step[1]), abs(step[2])):
                hits.append((step[3] * .5, c, "median", None, periods[step[0]]))
    hits.sort(key=lambda h: -h[0])
    kept = []
    for h in hits:
        if sum(k[1] is h[1] for k in kept) < 2 and len(kept) < 12:
            kept.append(h)
    out = []
    for _, c, measure, spot, start in kept:
        side = f"strftime({t}, '{form}') >= {literal(start)}"
        value = {"nulls": f"avg(({c['sql']} IS NULL)::INTEGER)", "share": f"avg({r.is_sql(c, spot) if spot is not None else 'NULL'}::INTEGER)",
                 "median": f"median({c['x_sql']})"}[measure]
        got = {late: found for late, *found in con.execute(f"SELECT {side}, count(*), {value}{f', {r.OWNERS}' if owned else ''} FROM {view} WHERE {time['x_sql']} IS NOT NULL GROUP BY 1").fetchall()}
        what = {"nulls": f"share of null in {c['name']}", "share": f"share of {r.say(c, spot) if spot is not None else ''} in {c['name']}", "median": f"median of {c['name']}"}[measure]
        if len(got) == 2 and min(got[0][0], got[1][0]) >= least:
            entry = {"column": c["name"], "measure": measure, "from": start, "before": got[0][1], "after": got[1][1], "rows": min(got[0][0], got[1][0]), **({"owners": min(got[0][2], got[1][2])} if owned else {}),
                     "text": f"{what} changes from {start}"}
            out.append(entry | ({"at": spot} if measure == "share" else {}))
    return out
