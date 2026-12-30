"""Rows from an anonymised profile: any number of them, with the behaviour of the profile.

Every value is worked out from the seed and the number of its row (draws.py). A child can
therefore ask for its parent, and a parent for its children, without a list of either: memory
does not grow with the rows. First the plan says for each column how it comes about:

    link      a key of another table                 sum       the same sum or product as in the source
    children  sum or count of the children           parent    the value its parent has
    same      follows from another column            after     a time plus the usual gap
    ratio     a part of another number               running   running total
    split     the children share a number            total     sum over the rows of a third table
    cases     over all of these: the first of several conditions that holds decides
    own       drawn: numbers by rank correlation and by category, categories by all they depend on

Whatever would go in a circle is drawn instead.
"""
import copy
import datetime
import json
import math
import re
from fractions import Fraction
from pathlib import Path

import duckdb
import numpy as np
import pyarrow as pa
import pyarrow.compute as pc

from profiler import fakes, sources
from profiler.draws import at, bell, curve, key, mix, rank_at, rank_of, share, shuffle, sizes, start, steps, uniform

BATCH = 32_768
PILOT = 8_192                     # rows on which shares and correlations are fitted before the first row is written
MANY = [0, 1, 2, 3, 4, 5, 7, 10, 15, 25]       # numbers of children that are told apart
WHOLE = 20_000                    # tables up to this size are kept, others are worked out again when asked for
DAY = 86_400_000_000              # times are microseconds, dates are days
NAMED = {"category", "flag", "code", "health", "bank"}
PERSONAL = {"person", "mail", "phone", "address", "birth_date", "iban", "bank", "health", "ip"}
GRAINS = {"day": DAY, "hour": DAY // 24, "minute": 60_000_000, "second": 1_000_000, "millisecond": 1000}


class MakeError(Exception):
    """The message is safe to print."""


def make(profile, rows=None, seed=1, clean=False):
    """Yields (table, RecordBatch), parents first. rows: {table: n}, a factor, or None for the size of the profile."""
    shop = plan(profile, rows, seed, clean)
    return (batch for t in shop["order"] for batch in _table(shop, t))


# --- types ---

def family(type_):
    t = type_.upper()
    if t.endswith("]") or t.startswith(("STRUCT", "MAP", "UNION", "BLOB", "BIT", "INTERVAL", "GEOMETRY", "BIGNUM", "VARIANT")):
        return "other"
    if t.startswith("DECIMAL"):
        return "dec"
    if t.startswith("TIMESTAMP"):
        return "stamp"
    return {"BOOLEAN": "bool", "DATE": "date", "TIME": "time", "FLOAT": "float", "DOUBLE": "float", "REAL": "float", "UUID": "uuid"}.get(
        t, "int" if t.endswith("INT") or t == "INTEGER" else "text" if t.startswith(("VARCHAR", "CHAR", "TEXT", "STRING", "ENUM")) else "other")


def scale(type_):
    found = re.match(r"DECIMAL\((\d+), ?(\d+)\)", type_.upper())
    return int(found[2]) if found else 3 if type_.upper().startswith("DECIMAL") else 0


def _digits(c):
    """Places behind the point that decimals are calculated with: whole numbers of 64 bits must hold every value and its sums,
    and DECIMAL(38,18) has more places than fit. The rest are zeros."""
    facts, how = c.get("numbers") or {}, c.get("read_as")
    most = (facts.get("decimals") or 0) if how else scale(c["type"])
    seen = [v for _, v in [*(facts.get("quantiles") or []), *(facts.get("spikes") or []), *(c.get("values") or [])]] + [*(facts.get("ends") or [])]
    seen = [abs(v) for v in seen if isinstance(v, (int, float))]
    seen += [10 ** len(p.split(".")[0]) for p, _ in ((c.get("text") or {}).get("patterns") or []) if not facts]
    fits = [math.floor(math.log10(9e18 / spare / max([1, *seen]))) for spare in (10_000, 10)]
    return max(0, min(most, fits[0] if fits[0] >= (facts.get("decimals") or 0) else fits[1]))


def arrow_types(types):
    """The types DuckDB gives for these, asked from a connection that can reach no file. What a closed profile only names
    (STRUCT, MAP without their fields) becomes JSON."""
    con = duckdb.connect(config={"enable_external_access": False})
    con.execute("SET TimeZone = 'UTC'")
    out = {}
    for t in set(types):
        plain = "VARCHAR" if t.upper().startswith("ENUM") else t
        if ";" in plain:
            raise MakeError("The profile names a type that is not one of DuckDB.")
        if re.fullmatch(r"(STRUCT|MAP|UNION|OTHER)(\[\d*\])*", plain.upper()):
            plain = "JSON"
        try:
            out[t] = con.sql(f"SELECT NULL::{plain} AS x").to_arrow_table().schema.field(0).type, plain
        except duckdb.Error:
            raise MakeError("The profile names a type that is not one of DuckDB.") from None
    return out


def not_made(profile):
    """Columns that hold only nulls and empty JSON of the usual length, because nothing is known about what is in them."""
    return [f"{t}.{c}" for t, table in profile["tables"].items() for c, x in table["columns"].items()
            if family(x["type"]) == "other" and pa.types.is_string(arrow_types([x["type"]])[x["type"]][0])]


def empty_words(profile, table=None):
    """The same as a sentence, or ''."""
    empty = [c for c in not_made(profile) if table is None or c.startswith(table + ".")]
    more = f" and {len(empty) - 12} more" if len(empty) > 12 else ""
    return f"Nothing is known about what is in these columns, so they hold only nulls and empty JSON: {', '.join(empty[:12])}{more}." if empty else ""


def number_of(value, fam, digits=0):
    """A value of the profile as this file calculates with it."""
    if isinstance(value, str) and fam in ("date", "stamp"):
        moment = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
        moment = moment.replace(tzinfo=None) if moment.tzinfo is None else moment.astimezone(datetime.timezone.utc).replace(tzinfo=None)
        since = moment - datetime.datetime(1970, 1, 1)
        return since.days if fam == "date" else since // datetime.timedelta(microseconds=1)
    if isinstance(value, str) and fam == "time":
        clock = datetime.time.fromisoformat(value)
        return ((clock.hour * 60 + clock.minute) * 60 + clock.second) * 1_000_000 + clock.microsecond
    return int(round(value * 10 ** digits)) if fam == "dec" else value


def in_numbers(spread, col):
    """A spread whose values are plain numbers; times in microseconds."""
    fam = "stamp" if col["fam"] == "date" else col["fam"]
    turn = (lambda v: float(number_of(v, fam))) if col["fam"] in ("date", "stamp", "time") else float
    values = [(p, turn(v)) for p, v in spread["quantiles"] if v is not None]
    return {"quantiles": [(p, v) for (p, _), v in zip(values, np.maximum.accumulate([v for _, v in values]))]}


# --- the plan ---

def _trim(profile):
    """Below `least` rows a closed spread shows its ends again and again. Those points say nothing and would become a spike."""
    profile, least = copy.deepcopy(profile), profile.get("least") or 20

    def walk(x, rows):
        if isinstance(x, list):
            for y in x:
                walk(y, rows)
        elif isinstance(x, dict):
            rows = x.get("parents") or x.get("rows") or rows
            if x.get("quantiles") and isinstance(rows, (int, float)):
                x["quantiles"] = [[p, v] for p, v in x["quantiles"] if v is not None and (p in (0, 1) or min(p, 1 - p) * rows * 1.05 >= least)]
            for name, y in x.items():
                if name != "quantiles":
                    walk(y, rows)

    for table in profile["tables"].values():
        for c in table["columns"].values():
            walk({k: v for k, v in c.items() if k != "per_value"}, table["rows_read"] * (1 - c["nulls"]))
            walk(c.get("per_value"), c["distinct"])
        walk(table.get("within"), None)
    walk(profile.get("between"), None)
    return profile


def plan(profile, rows, seed, clean):
    profile = _trim(profile)
    tables = profile["tables"]
    if isinstance(rows, dict) and (unknown := set(rows) - set(tables)):
        raise MakeError(f"The profile has no table {', '.join(sorted(unknown))}.")
    shop = {"seed": seed, "clean": clean, "tables": {}, "cache": {}, "needs": {}}
    types = arrow_types([c["type"] for t in tables.values() for c in t["columns"].values()])
    for t, table in tables.items():
        n = rows.get(t, table["rows"]) if isinstance(rows, dict) else round(table["rows"] * (1 if rows is None else rows))
        n = int(n if table["rows"] else 0)
        doubles = 0 if clean else round(n * min(0.9, table["duplicate_rows"] / max(1, table["rows"])))
        cols = {}
        for name, c in table["columns"].items():
            fam, how = family(c["type"]), c.get("read_as")
            if how:                                       # calculated with as what it is, written as the text it is
                fam = {"date": "date", "timestamp": "stamp"}.get(how["as"]) or ("dec" if (c.get("numbers") or {}).get("decimals") is not None else "float")
            cols[name] = c | {"fam": fam, "digits": _digits(c) if fam == "dec" else 0, "arrow": types[c["type"]][0], "duck": types[c["type"]][1],
                              "list": c.get("values") or [[None, s] for s in c.get("codes") or []]}
        shop["tables"][t] = {"name": t, "n": n - doubles, "doubles": doubles, "times": n / max(1, table["rows"]), "cols": cols, "links": [], "link_of": {},
                             "how": {}, "together": None, "within": table.get("within") or {}, "keys": table.get("keys") or _whole_row(table), "before": {},
                             "clock": None, "joins": set(), "cases": {}, "months": (profile.get("over_time") or {}).get(t), "is": table}
    _links(shop, profile.get("between") or [])
    for t in shop["tables"].values():
        _categories(t)
        _clock(t)
    _hows(shop, profile.get("cases") or [], profile.get("totals") or [])
    _beside(shop)
    _seasons(shop)
    for t in shop["order"]:
        _fit_ranks(shop, shop["tables"][t])
    return shop


def _whole_row(table):
    """No key is known and no row stands twice: then all columns together are the key, when chance alone would repeat some."""
    many = {c: x["distinct"] for c, x in table["columns"].items() if x["distinct"] > 1}
    if table["duplicate_rows"] or len(many) < 2 or max(many.values()) > 200 or table["rows"] < .02 * math.prod(many.values()) or table["rows"] > math.prod(many.values()):
        return []
    return [list(many)]


def _links(shop, between):
    tables = shop["tables"]
    taken, chosen = {t: set() for t in tables}, []
    # the relation that covers most rows wins a column; a composite key before its parts
    for b in sorted(between, key=lambda b: (-(b["found"] + b["orphans"] > 0.5) * len(b["from"]), -b["found"], b["to"][0])):
        t, *cols = b["from"]
        p, *pcols = b["to"]
        if t not in tables or p not in tables or b["found"] <= 0 or b["found"] < 0.3 * (b["found"] + b["orphans"]):
            continue
        if taken[t] & set(cols) and not (len(cols) > 1 and len(set(cols) - taken[t]) == 1) or t != p and _reaches(chosen, p, t):
            continue
        if any(tables[t]["cols"][a]["fam"] != tables[p]["cols"][c]["fam"] for a, c in zip(cols, pcols)):
            continue
        own = [k for k in tables[t]["keys"] if set(k) <= set(cols)]
        above = [{pcols[cols.index(c)] for c in k} for k in own]
        if any(len(k) < len(cols) and not any(set(key_) <= k for key_ in tables[p]["keys"]) for k in above):
            continue                                      # a key of this table stands many times over there: the relation goes the other way
        link = {"id": len(chosen), "child": t, "parent": p, "cols": cols, "pcols": pcols, "is": b, "via": None, "single": bool(own)}
        if taken[t] & set(cols):                          # (order_id, line_no) beside order_id: one of the lines of this order
            old = next(x for x in chosen if x["child"] == t and x["cols"] == [c for c in cols if c in taken[t]])
            inner = next((x for x in chosen if x["child"] == p and x["parent"] == old["parent"] and x["cols"] == [pcols[cols.index(c)] for c in old["cols"]]), None)
            if not inner:
                continue
            link["via"], link["inner"] = old, inner
        taken[t] |= set(cols)
        tables[p]["joins"] |= {c for c in pcols if tables[p]["cols"][c]["kind"] != "mail"}
        chosen.append(link)
    shop["order"], left = [], list(tables)
    while left:
        ready = [t for t in left if not any(x["child"] == t and x["parent"] in left and x["parent"] != t for x in chosen)]
        shop["order"] += ready
        left = [t for t in left if t not in ready]
    for link in sorted(chosen, key=lambda x: shop["order"].index(x["child"])):
        child, parent = tables[link["child"]], tables[link["parent"]]
        b, n = link["is"], child["n"]
        nulls = b["nulls"]
        if any(x["column"] in link["cols"] for part in ("null_when", "null_shares") for x in child["within"].get(part) or []):
            nulls = 0                                     # the rule says which rows are null; taken away later
        found = b["found"] / max(1e-9, 1 - (b["nulls"] if not nulls else 0))
        orphans = 0 if shop["clean"] else b["orphans"] / max(1e-9, 1 - (b["nulls"] if not nulls else 0))
        filled = round(n * found / max(1e-9, found + orphans + nulls)) if parent["n"] else 0
        spread = b.get("per_parent") or {}
        having = round(parent["n"] * (1 - spread.get("none", 0.0))) if spread else parent["n"]
        if link["single"]:                                # a key: no parent twice
            filled = having = min(filled, parent["n"])
        _add_link(shop, link, parent["n"], filled, having, {} if link["single"] else spread)
        link["null"] = nulls / max(1e-9, nulls + orphans)
    for t in tables.values():
        restart = [(c.get("sequence") or {}).get("restarts_per") for c in t["cols"].values()]
        for name, c in t["cols"].items():
            alone = [name] in t["keys"]
            key_part = any(name in k and len(k) > 1 and not any(x in t["link_of"] for x in k) for k in t["keys"])
            many = c["kind"] in ("id", "key", "code", "uuid", "text", "url", "address", "phone") or c["fam"] in ("text", "uuid") and c["kind"] not in ("category", "flag")
            if name in t["link_of"] or alone or c["list"] and [name] not in restart and c["kind"] != "id" or c["distinct_share"] >= 0.9999 and [name] not in restart:
                continue
            biggest = key_part and name == max(next(k for k in t["keys"] if name in k), key=lambda x: t["cols"][x]["distinct"] or 0)
            if not (many and not c["kind"] in ("person", "mail") or [name] in restart or biggest):
                continue
            grows = c["kind"] == "id" or c["distinct_share"] > 0.2
            parents = max(1, min(t["n"], round((c["distinct"] or 1) * (t["times"] if grows else 1))))
            for k in t["keys"]:                           # few steps in each of many runs: fewer runs, not fewer steps, and one for each row of a run
                if name in k and len(k) > 1:
                    beside = [_most(t["link_of"][x]) for x in k if x in t["link_of"] and len(k) == 2]
                    parents = max(parents, min(t["n"], c["distinct"] or 1, 200), *beside)
            link = {"child": t["name"], "parent": None, "cols": [name], "pcols": [name], "is": {}, "via": None, "null": 1.0}
            _add_link(shop, link, parents, t["n"], parents, c.get("per_value") or {})
        for names in restart:
            if names and not t["together"]:
                t["together"] = next((x for x in t["links"] if x["cols"] == names and not x["via"]), None)


def _add_link(shop, link, parents, filled, having, spread):
    t = shop["tables"][link["child"]]
    link |= {"parents": parents, "filled": filled, "rows": t["n"], "key": key(shop["seed"], link["child"], link["cols"], "link") >> 1,
             "sizes": sizes(spread, max(having, 1) if filled else 0, filled)}
    t["links"].append(link)
    for c in link["cols"]:
        t["link_of"].setdefault(c, link)


def _most(link):
    """The highest number of children of one parent."""
    return int(np.ceil(np.max(np.diff(link["sizes"][1]) / np.maximum(np.diff(link["sizes"][0]), 1e-9)) - 1e-9))


def _by(t, link):
    """Children for each value of a category of the parent: {category: groups with rows, share without children, mean}."""
    spread = link["is"].get("per_parent") or {}
    by = {x["category"]: x for x in spread.get("by") or []}
    for x in link["is"].get("values_agree") or []:        # filled wherever a child repeats the value
        nulls = t["cols"][x["to"]]["nulls"] if x["to"] in t["cols"] else 0
        if x["share"] >= 0.99 and nulls > 0:
            for y in t["within"].get("null_shares") or []:
                if y["column"] == x["to"] and abs(nulls - spread.get("none", 0)) < 0.02:
                    by.setdefault(y["when"], {"category": y["when"], "groups": [{"at": a, "rows": n, "none": part, "mean": None} for a, part, n, *_ in y["shares"]]})
    return by


def _beside(shop):
    """An open order has no payment and no parcel: two kinds of children are missing together as often as their categories say."""
    for t in shop["tables"].values():
        links = [x for other in shop["tables"].values() for x in other["links"]
                 if x["parent"] == t["name"] and other["name"] != t["name"] and not x["via"] and not x.get("through") and x["parents"] > 1]
        for i, link in enumerate(links):
            mine, best = _by(t, link), 0.01
            for x in _rules(t, "limits"):           # open orders are the newest, so the newest have no payment
                c, at_ = _own_side(t, x, "column"), _place_of(t, x)
                if not t["clock"] or c not in mine or at_ is None or ref(t, x["when"]) != (t["name"], t["clock"]) or not isinstance(x["value"], str) or x.get("else") is None:
                    continue
                groups = {g["at"]: g for g in mine[c]["groups"]}
                rows, early = sum(g["rows"] for g in groups.values()), x["op"] in ("<", "<=")
                late, part = (x["rows_else"], x["else"]) if early else (x["rows"], x["share"])
                if at_ not in groups or rows < 0.9 * t["is"]["rows"] or not 0 < late < rows:
                    continue
                none = sum(g["rows"] * g["none"] for g in groups.values()) / rows
                others = sum(g["rows"] * g["none"] for a, g in groups.items() if a != at_) / max(rows - groups[at_]["rows"], 1)
                late = late / (x["rows"] + x["rows_else"])
                joint = late * (part * groups[at_]["none"] + (1 - part) * others)
                if abs(joint - late * none) > best:
                    first = round(t["n"] * (1 - late))
                    best, link["beside"] = abs(joint - late * none), ({"parents": link["parents"], "filled": 1, "sizes": [[first]], "in_time": True}, joint)
            for other in links[:i]:
                theirs = _by(t, other)
                for c in mine.keys() & theirs.keys():
                    a, b = ({g["at"]: g for g in x[c]["groups"]} for x in (mine, theirs))
                    both = a.keys() & b.keys()
                    rows = sum(a[g]["rows"] for g in both)
                    if rows < 0.9 * t["is"]["rows"]:
                        continue
                    one, two, joint = (sum(a[g]["rows"] * x(g) for g in both) / rows for x in
                                       (lambda g: a[g]["none"], lambda g: b[g]["none"], lambda g: a[g]["none"] * b[g]["none"]))
                    if abs(joint - one * two) > best:
                        best, link["beside"] = abs(joint - one * two), (other, joint)


def _seasons(shop):
    """Garden products are bought in summer: which parent a row gets hangs on its month. Not where each parent has one row: it would get two."""
    for t in shop["tables"].values():
        for link in t["links"]:
            up = shop["tables"].get(link["parent"])
            if not up or link["via"] or link["single"] or link.get("through") or t["together"] is link or up is t or up["before"].get(next(iter(link["pcols"]))) \
                    or any(link is y or isinstance(y, dict) and y.get("link") is link for how in up["how"].values() for y in how[1:]) \
                    or any(x[0] in ("filled", "child") and x[1]["link"] is link for some in up["leans"].values() for x in some if isinstance(x, tuple)) \
                    or any(link is y for some in up["before"].values() for pair in some for y in pair) \
                    or "beside" in link or any((x.get("beside") or [None])[0] is link for other in shop["tables"].values() for x in other["links"]):
                continue
            some = [x for x in ((link["is"] or {}).get("joined") or {}).get("categories_times") or [] if x["strength"] >= 0.05 and x["category"][0] == up["name"] and x["time"][0] == t["name"]
                    and x["category"][1] in up["cats"] and all(g.get("month") for g in x["groups"])]
            for x in sorted(some, key=lambda x: -x["strength"])[:1]:
                seen, todo = set(), [tuple(x["time"])]
                while todo:                               # the time must be there before the parent is chosen
                    if (a := todo.pop()) not in seen:
                        seen.add(a)
                        todo += shop["needs"].get(a, ())
                if any(a[0] == up["name"] or a in {(t["name"], c) for c in link["cols"]} for a in seen):
                    continue
                part = np.ones((12, len(up["cols"][x["category"][1]]["list"]) + 1))
                overall = sum(np.array(g["month"]) * g["rows"] for g in x["groups"]) / sum(g["rows"] for g in x["groups"])
                part *= overall[:, None]
                every, listed = sum(g["rows"] for g in x["groups"]), up["cols"][x["category"][1]]["list"]
                for g in x["groups"]:
                    if g["at"] is not None and g["at"] < part.shape[1] - 1:         # and how often this category is chosen at all
                        part[:, g["at"]] = np.array(g["month"]) * g["rows"] / every / max(listed[g["at"]][1], 1e-9)
                link["season"] = x["time"][1], x["category"][1], part / np.maximum(part.max(1, keepdims=True), 1e-12)


def _in_season(shop, rows, link, parent, state):
    """Another parent for the rows whose parent does not fit to their month, as often as the profile says."""
    time, category, part = link["season"]
    t, up = rows["t"], shop["tables"][link["parent"]]
    data, null, _ = _seen(shop, rows, time)
    month = np.where(null, 0, data / 1e6).astype("datetime64[s]").astype("datetime64[M]").astype(np.int64) % 12
    todo = np.flatnonzero((state == 0) & ~null)
    for again in range(40):
        known, inverse = np.unique(parent[todo], return_inverse=True)
        at_ = places(shop, rowset(up, known), category)[inverse] if up["n"] > WHOLE else places(shop, whole(shop, up), category)[parent[todo]]
        fits = uniform(rows["ids"][todo], key(shop["seed"], t["name"], link["cols"], "season", again)) < part[month[todo], np.where(at_ < 0, -1, np.minimum(at_, part.shape[1] - 1))]
        todo = todo[~fits]
        if not len(todo):
            break
        slot = (uniform(rows["ids"][todo], key(shop["seed"], t["name"], link["cols"], "other", again)) * link["filled"]).astype(np.int64)
        parent[todo] = _rank(link, rank_at(slot, link["sizes"]), back=True)
    return parent


def _having(link):
    """How many parents have children."""
    return int(link["sizes"][0][-1]) if link["filled"] > 0 else 0


def _rank(link, x, back=False):
    """The place of a parent in the row of parents by number of children, those without at the end; or the way back."""
    n, k = link["parents"], link.get("key", 0) + 7
    if link.get("in_time"):                               # not children, but the rows after a day: rows stand in the order of time
        return np.array(x, np.int64)
    if "beside" not in link:
        return shuffle(x, n, k, back)
    other, joint = link["beside"]
    a, b = _having(other), _having(link)                  # with children there and here
    both = min(max(round(joint * n), n - a + n - b - n, 0), n - a, n - b)       # without any
    m = a - (n - b - both)                                # with children there and here
    # pieces of the other row, in order: m with both, then only there, then none at all, then only here
    pieces = ((0, m, 0), (m, a, b), (a, a + both, b + a - m), (a + both, n, m))

    def inside(v, low, high, use, back=False):
        mine = np.flatnonzero((v >= low) & (v < high))
        if len(mine):
            v[mine] = low + shuffle(v[mine] - low, high - low, k + use, back)

    v = np.array(x, np.int64) if back else np.array(_rank(other, x), np.int64)
    if not back:
        inside(v, 0, a, 10)
        inside(v, a, n, 20)
    else:
        inside(v, 0, b, 30, True)
    out = v.copy()
    for low, high, to in pieces:
        start_, end, move = (to, to + high - low, low - to) if back else (low, high, to - low)
        mine = (v >= start_) & (v < end)
        out[mine] = v[mine] + move
    if back:
        inside(out, 0, a, 10, True)
        inside(out, a, n, 20, True)
        return _rank(other, out, True)
    inside(out, 0, b, 30)
    return out


def _reaches(links, a, b):
    """Is b above a?"""
    return a == b or any(x["child"] == a and x["parent"] != a and _reaches(links, x["parent"], b) for x in links)


def _categories(t):
    mapped = {x[end] for x in t["within"].get("same") or [] if x.get("map") for end in ("from", "to")}
    counted = [name for name, c in t["cols"].items() if t["together"] and (c.get("sequence") or {}).get("restarts_per") == t["together"]["cols"]]
    t["cats"] = {name for name, c in t["cols"].items() if (c["list"] or c["kind"] == "category" and c["fam"] == "text") and name not in t["link_of"] and c["fam"] != "other"
                 and (c["kind"] in NAMED or c["fam"] in ("text", "bool") or name in mapped) and c["kind"] not in ("key", "uuid", "mail") and [name] not in t["keys"] and name not in counted}


def _clock(t):
    """Rows in the order of a time, when the key grows with it."""
    for x in t["within"].get("follows") or []:
        c = t["cols"].get(x["follows"])
        if c and x["share"] >= 0.95 and c["fam"] in ("date", "stamp") and not t["together"] and not t["clock"]:
            if [x["column"]] in t["keys"] or x["column"] == next(iter(t["cols"])):
                t["clock"], t["clock_key"] = x["follows"], x["column"]
    for x in t["within"].get("running") or []:
        if not t["clock"] and t["cols"][x["by"][0]]["fam"] in ("date", "stamp") and not t["together"]:
            t["clock"], t["clock_key"] = x["by"][0], None


def ref(t, r):
    """A column of this table, or of a parent: (table, column)."""
    return (t["name"], r) if isinstance(r, str) else tuple(r)


def _known(shop, t, r):
    table, c = ref(t, r)
    return c in (shop["tables"].get(table) or {"cols": ()})["cols"] and (table == t["name"] or any(x["parent"] == table for x in t["links"]))


def _need(shop, a, *others):
    """Notes that column a needs the others. False, and nothing noted, when that would go in a circle."""
    needs = shop["needs"]

    def reaches(x, seen):
        if x == a:
            return True
        seen.add(x)
        return any(reaches(y, seen) for y in needs.get(x, ()) if y not in seen)

    if any(reaches(x, set()) for x in others):
        return False
    needs.setdefault(a, set()).update(others)
    return True


def _rules(t, part):
    """Rules of a table, then those measured together with its parents."""
    out = list(t["within"].get(part) or [])
    for link in t["links"]:
        for x in ((link["is"] or {}).get("joined") or {}).get(part) or []:
            out.append(x | {"joined": True})
    return out


def _own_side(t, x, field):
    """The column of a rule when it belongs to this table, else None."""
    r = x[field]
    return r if isinstance(r, str) else r[1] if r[0] == t["name"] else None


def _hows(shop, cases, totals):
    tables = shop["tables"]

    def put(t, c, how, *others):
        node = (t["name"], c)
        if c not in t["how"] and c not in t["link_of"] and c != t["clock"] and _need(shop, node, *others):
            t["how"][c] = how
            return True

    for t in tables.values():
        for c, link in t["link_of"].items():
            if link["parent"]:
                _need(shop, (t["name"], c), *[(link["parent"], p) for p in link["pcols"]])
        if t["clock"]:                                    # a sorted time and a narrow gap to the parent exclude each other
            c = t["cols"][t["clock"]]
            for link in t["links"]:
                x = (link["is"] or {}).get("time_order")
                if x and x["child"] == t["clock"] and x.get("gap_seconds") and c.get("times"):
                    p, v = np.array(in_numbers(c["times"], c)["quantiles"]).T
                    if np.interp(0.5, *np.array(x["gap_seconds"]["quantiles"]).T) * 1e6 < 0.1 * (np.interp(0.9, p, v) - np.interp(0.1, p, v)):
                        t["clock"] = None
                        break
    for t in tables.values():
        for link in t["links"]:
            for x in (link["is"] or {}).get("sums") or []:
                if x["share"] >= 0.8 and link["parent"] != t["name"] and not link["via"] and not link.get("through"):
                    child = [(t["name"], x["child"])] if x["child"] else []
                    put(tables[link["parent"]], x["parent"], ("children", link, x), *child)
    for x in totals:
        t, c = tables[x["column"][0]], x["column"][1]
        down = next((l for l in tables[x["over"]]["links"] if l["cols"] == x["by"][1] and l["parent"] and not l["via"] and not l.get("through")), None)
        up = None if down and down["parent"] == t["name"] else next((l for l in t["links"] if down and l["parent"] == down["parent"] and l["cols"] == x["by"][0]), None)
        if x["share"] >= 0.8 and down and (up or down["parent"] == t["name"]) and all(_known(shop, tables[x["over"]], f) for f in x["product"]):
            put(t, c, ("total", x, up, down), *map(tuple, x["product"]))
    # a time that keeps a gap for each part cannot also decide the part: the gap says more
    gaps = [(t, x["then"], x["gap_by"]) for t in tables.values() for x in _rules(t, "order") if x.get("gap_by")]
    gaps += [(t, link["is"]["time_order"]["child"], link["is"]["time_order"]["gap_by"]) for t in tables.values() for link in t["links"] if ((link["is"] or {}).get("time_order") or {}).get("gap_by")]
    follows = {(ref(t, then), ref(t, r)) for t, then, by in gaps for r in by["categories"]}
    for x in cases:
        t, c = tables[x["column"][0]], x["column"][1]
        x = x | {"cases": [e for e in x["cases"] if not any((tuple(k["column"]), (t["name"], c)) in follows for k in e["when"])]}
        refs = [k["column"] for e in x["cases"] for k in e["when"]] + [f for e in x["cases"] for term in e.get("equals") or [] for f in term if isinstance(f, list)]
        if by := (x["rest"] or {}).get("by"):
            refs.append(by["category"])
        if c not in t["link_of"] and c != t["clock"] and t["cols"][c]["fam"] not in ("date", "stamp", "time", "other") and c not in t["how"] \
                and all(_known(shop, t, f) for f in refs) and _need(shop, (t["name"], c), *map(tuple, refs)):
            t["cases"][c] = x
    for t in tables.values():
        for link in t["links"]:                           # payments of an order: together its total, or nothing when it came back
            when = [x for x in (link["is"] or {}).get("sums_when") or [] if x["share"] >= 0.8]
            for c in dict.fromkeys(x["child"] for x in when):
                some = [x for x in when if x["child"] == c]
                whole_ = next((x["parent"] for x in some if x["parent"]), None)
                if whole_ and link["parent"] != t["name"] and not link["via"] and not link.get("through") and t["cols"][c]["fam"] in ("dec", "int", "float"):
                    put(t, c, ("split", link, some, whole_), *[(link["parent"], p) for p in (whole_, *(x["when"] for x in some))])
    for t in tables.values():
        for x in t["within"].get("running") or []:
            link = t["link_of"].get(x["per"][0]) if len(x["per"]) == 1 else None
            if link and x["share"] >= 0.8 and t["clock"] == x["by"][0]:
                put(t, x["column"], ("running", x, link), (t["name"], x["adds"]))
        sums = {}
        for x in sorted(_rules(t, "sums"), key=lambda x: -x["share"]):
            if x["share"] >= 0.8 and (c := _own_side(t, x, "column")):
                sums.setdefault(c, []).append(x)
        whole_ = set(sums)
        for x in _rules(t, "sums_when"):
            if x["share"] >= 0.8 and (c := _own_side(t, x, "column")) and c not in whole_ and all(y["when"] == x["when"] for y in sums.get(c, [])):
                sums.setdefault(c, []).append(x)
        for c, some in sums.items():
            for group in [[x] for x in some if "when" not in x] or [some]:
                parts = [f for x in group for term in x["equals"] for f in term if not isinstance(f, (int, float)) and f not in ("-", "*")]
                parts += [x["when"] for x in group if "when" in x]
                if all(_known(shop, t, f) for f in parts) and put(t, c, ("sum", group), *[ref(t, f) for f in parts]):
                    break
    for t in tables.values():                             # the day of a line is the day of its order
        for x in _rules(t, "order"):
            if x["share"] >= 0.99 and x.get("grain") == "day" and (x.get("gap_seconds") or {}).get("ends") == [0, 0]:
                first, then = ref(t, x["first"]), ref(t, x["then"])
                own, other = (first, then) if first[0] == t["name"] != then[0] else (then, first)
                if own[0] == t["name"] != other[0] and _known(shop, t, other):
                    put(t, own[1], ("after", x | {"first": other, "then": own[1], "op": "<="}, other), other)
    for limit in (0.9, 0.5):
        for t in tables.values():
            for link in t["links"]:
                for x in (link["is"] or {}).get("values_agree") or []:
                    if x["share"] >= limit and x["from"] in t["cols"]:
                        old = t["link_of"].get(x["from"])
                        inner = tables[link["parent"]]["link_of"].get(x["to"])
                        if old and inner and old is not link and old["parent"] and old["parent"] == inner["parent"] and old["pcols"] == inner["pcols"]:
                            if x["share"] > 0.95 and not old["via"] and inner is not old:        # in a table that points to itself both are one
                                old["through"] = link, inner        # the customer of a ticket is the customer of its order
                        else:
                            put(t, x["from"], ("parent", link, x), (link["parent"], x["to"]))
            for x in sorted(_rules(t, "same"), key=lambda x: (-round(x["share"], 2), -(t["cols"].get(x["from"]) or {"distinct": 0})["distinct"])):
                if x["share"] >= limit and x["from"] in t["cols"] and x["to"] in t["cols"] and (x.get("map") or x["share"] > 0.95):
                    put(t, x["to"], ("same", x), (t["name"], x["from"]))
    for t in tables.values():
        after = [(x, ref(t, x["first"])) for x in _rules(t, "order") if x.get("gap_seconds") and _own_side(t, x, "then")]
        for link in t["links"]:
            x = (link["is"] or {}).get("time_order")
            if x and link["parent"] != t["name"] and not link.get("through"):
                after.append((x | {"then": x["child"], "op": "<="}, (link["parent"], x["parent"])))
                if t["clock"] == x["child"] and x["share"] >= 0.9:
                    if _need(shop, (link["parent"], x["parent"]), (t["name"], x["child"])):
                        tables[link["parent"]]["before"].setdefault(x["parent"], []).append((link, x))
        middle = lambda x: abs(np.interp(0.5, *np.array(x["gap_seconds"]["quantiles"]).T)) if x.get("gap_seconds") else 1e18
        for x, first in sorted(after, key=lambda a: middle(a[0])):
            c = _own_side(t, x, "then")
            if c == t["clock"] and first[0] == t["name"] and x["share"] >= 0.8 and t["cols"][first[1]]["fam"] in ("date", "stamp"):
                put(t, first[1], ("after", x | {"back": True}, (t["name"], c)), (t["name"], c))        # the sorted time is there first: the other one lies before it
                continue
            if x["share"] < 0.8 or not _known(shop, t, first) or t["cols"][c]["fam"] not in ("date", "stamp"):
                continue
            span = next((y for y in t["within"].get("durations") or [] if y["share"] >= 0.9 and y["then"] == c and first == (t["name"], y["first"])), None)
            if span and put(t, c, ("after", {k: v for k, v in x.items() if k != "gap_by"} | {"span": span}, first), first, (t["name"], span["column"])):
                continue
            by = [ref(t, r) for r in (x.get("gap_by") or {}).get("categories", [])]
            if by and all(_known(shop, t, r) for r in by) and put(t, c, ("after", x, first), first, *by):
                continue
            if not put(t, c, ("after", x, first), first) and t["how"].get(c, " ")[0] == "after" and x["share"] >= 0.999 and _need(shop, (t["name"], c), first):
                t["before"].setdefault(("after", c), []).append(first)
        for x in t["within"].get("durations") or []:      # known without an order, as when a few rows go back
            if x["share"] >= 0.9 and t["cols"][x["then"]]["fam"] in ("date", "stamp"):
                put(t, x["then"], ("after", {"op": "<=", "share": x["share"], "span": x}, (t["name"], x["first"])), (t["name"], x["first"]), (t["name"], x["column"]))
        for x in sorted(_rules(t, "order"), key=lambda x: _width(x.get("ratio"))):
            if x["share"] >= 0.95 and x.get("ratio"):
                first, then = ref(t, x["first"]), ref(t, x["then"])
                if first[0] == t["name"] and first[1] not in t["cats"] and _known(shop, t, then) and (then[0] == t["name"] or _width(x["ratio"]) < 5):
                    put(t, first[1], ("ratio", x, then, False), then)
                elif first[0] != t["name"] and then[1] not in t["cats"] and _known(shop, t, first) and _width(x["ratio"]) < 5:
                    put(t, then[1], ("ratio", x, first, True), first)
        for x in _rules(t, "order_when"):           # money goes back only after the parcel was sent
            c = _own_side(t, x, "then")
            if c and x["share"] >= 0.999 and t["how"].get(c, " ")[0] == "after" and t["how"][c][1].get("grain") != "day" and _known(shop, t, x["first"]) and _known(shop, t, x["when"]) \
                    and ref(t, x["first"])[1] != c and _need(shop, (t["name"], c), ref(t, x["first"]), ref(t, x["when"])):
                t["before"].setdefault(("after", c), []).append((ref(t, x["first"]), x))
        for x in t["within"].get("durations") or []:
            how = t["how"].get(x["then"], " ")
            if x["share"] >= 0.9 and not (how[0] == "after" and how[1].get("span")) and x["column"] not in t["cases"]:
                put(t, x["column"], ("span", x), (t["name"], x["first"]), (t["name"], x["then"]))
    for t in tables.values():
        _ranks(shop, t)
    for t in tables.values():
        _own(shop, t)


def _width(ratio):
    """How much a ratio varies: 1 is not at all. Only a narrow one says more than an order."""
    low, high = np.interp([0.1, 0.9], *np.array(ratio["quantiles"], float).T) if ratio and ratio.get("quantiles") else (0, 1)
    return high / low if low > 0 else 1e9


def _ranks(shop, t):
    """Which columns are drawn with the rank correlation, and in which order."""
    t["ranks"], t["target"] = [], None
    x = t["within"].get("rank_correlation")
    if not x or not x.get("matrix"):
        return
    names = [c for c in x["columns"] if c in t["cols"] and c not in t["cats"] and c not in t["link_of"] and _spread(t["cols"][c])]
    drawn = [c for c in names if c not in t["how"] and c != t["clock"]]
    for c in drawn:                                       # the drawn ones may lean on the given ones, never the other way
        shop["needs"].setdefault((t["name"], c), set())
    given = [c for c in names if c in t["how"]]
    lean = [c for c in given if drawn and all(_need(shop, (t["name"], d), (t["name"], c)) for d in drawn)]
    lean = ([t["clock"]] if t["clock"] in names else []) + lean
    t["lean"], t["ranks"] = set(lean), lean + drawn
    where = [x["columns"].index(c) for c in t["ranks"]]
    t["target"] = np.array([[1.0 if i == j else x["matrix"][i][j] or 0.0 for j in where] for i in where], dtype=float).reshape(len(where), len(where))
    _solve(t, 2 * np.sin(np.pi / 6 * t["target"]))


def _solve(t, normal):
    """Weights that give this correlation of normal draws, after it is made positive definite."""
    k = len(normal)
    if not k:
        t["weights"] = []
        return
    values, vectors = np.linalg.eigh(np.clip((normal + normal.T) / 2, -0.999, 0.999) * (1 - np.eye(k)) + np.eye(k))
    fixed = vectors * np.maximum(values, 1e-3) @ vectors.T
    size = np.sqrt(np.diag(fixed))
    fixed = fixed / np.outer(size, size)
    t["normal"], t["weights"] = normal, []
    for j in range(k):
        b = np.linalg.solve(fixed[:j, :j], fixed[:j, j]) if j else np.zeros(0)
        b[np.abs(b) < 0.02] = 0
        rest = 1 - 2 * b @ fixed[:j, j] + b @ fixed[:j, :j] @ b if j else 1.0
        t["weights"].append((b, math.sqrt(max(rest, 1e-6))))


def _place_of(t, x):
    """The place of the value in a limit, also when it is written as a value (true, false, a number)."""
    c = _own_side(t, x, "column")
    if x.get("place") is not None or c not in t["cats"]:
        return x.get("place")
    return next((i for i, (v, _) in enumerate(t["cols"][c]["list"]) if v is not None and v == x.get("is")), None)


def _spread(c):
    return c.get("times") or c.get("numbers")


def _own(shop, t):
    """What drawn columns depend on."""
    name = t["name"]
    t["leans"] = {}

    def lean(c, what, x, *others):
        others = [ref(t, r) for r in others]
        if all(_known(shop, t, r) for r in others) and _need(shop, (name, c), *others):
            t["leans"].setdefault(c, []).append((what, x))
            return True

    def given(r):
        """There before the categories: worked out, or a time."""
        table, c = ref(t, r)
        return table != name or t["how"].get(c, ("ratio",))[0] != "ratio" or c == t["clock"] or t["cols"][c]["fam"] in ("date", "stamp")

    done = {c for c, x in t["cases"].items() if not x["rest"]}                # nothing is left to lean
    drawn = lambda c: c in t["cats"] and c not in t["how"] and c not in done
    for c, x in t["cases"].items():
        if x["rest"] and x["rest"].get("by") and c not in t["cats"]:
            t["leans"].setdefault(c, []).append(("groups", x["rest"]["by"]))
    # 1. nulls and fixed values that hang on a category: these are rules, they come before all likeness
    seen = set()
    for x in _rules(t, "null_shares") + _rules(t, "null_when"):
        c = _own_side(t, x, "column")
        if c and c != t["clock"] and (c, str(x["when"])) not in seen and _known(shop, t, x["when"]) and _need(shop, (name, c), ref(t, x["when"])):
            if "shares" not in x:                         # one place is always null, the others say `else` together
                same = [y for y in _rules(t, "null_when") if y["column"] == x["column"] and y["when"] == x["when"]]
                x = x | {"shares": [[y["at"], y["share"], y["rows"]] for y in same], "else": x.get("else")}
            seen.add((c, str(x["when"])))
            t["leans"].setdefault((c, None), []).append(("null", x))
    limits, said = [], set()
    for x in sorted(_rules(t, "limits"), key=lambda x: -x["rows"] - (x.get("rows_else") or 0)):
        side = str((x["column"], x.get("is"), x.get("place"), isinstance(x["value"], str), x["share"] <= 0.001, x.get("else") is not None and x["else"] <= 0.001))
        if side not in said:                              # the same said by a second number adds nothing but circles
            said.add(side)
            limits.append(x | {"place": _place_of(t, x)})
    # categories that follow from numbers (invoice only up to the credit limit) must not decide these numbers
    late = {str(ref(t, x["when"])) for x in _rules(t, "order_when") if x["share"] >= 0.99}

    def fixed(some, part, wait):
        for x in some:
            if (str(ref(t, x["when"])) in late) != wait:
                continue
            c = _own_side(t, x, "column")
            exact = x["share"] >= (0.99 if c and _few(t["cols"][c]) else 0.9) or part == "limits" and (x["share"] <= 0.001 or x.get("else") is not None and (x["else"] <= 0.001 or x["else"] >= 0.99))
            how = t["how"].get(c, " ") if c else " "
            if c and exact and c not in t["cases"] and c not in t["link_of"] and c not in t["cats"] and x.get("is") is not None and not isinstance(x["is"], str) \
                    and (how[0] not in ("sum", "children", "running", "parent") or how[0] == "sum" and "when" in how[1][0]):
                if _known(shop, t, x["when"]) and _need(shop, (name, c), ref(t, x["when"])):
                    t["leans"].setdefault((c, "fixed"), []).append((part, x))
                    if part == "rules" and _few(t["cols"][c]):
                        t["leans"].setdefault(c, []).append(("rule", x))

    # the fee is 0 for a refund: the kind decides the fee, so it cannot be drawn by the fee
    decides = {(str(ref(t, x["when"])), str(ref(t, x["column"]))) for x in _rules(t, "rules") if x["share"] >= 0.99 and x.get("is") is not None}
    led = lambda c, r: (str((name, c)), str(ref(t, r))) in decides and ref(t, r)[1] not in t["cats"]
    fixed(_rules(t, "rules"), "rules", False)
    fixed(limits, "limits", False)
    # 2. a number that depends on a category; the strongest one is taken
    numbers = sorted(_rules(t, "categories_numbers"), key=lambda x: -x["strength"])

    def by_category(x):
        c = _own_side(t, x, "number")
        how = t["how"].get(c, " ") if c else " "
        if c and c not in t["cases"] and (how == " " or how[0] == "ratio" or how[0] == "sum" and "when" in how[1][0]) and c not in t["cats"] and c not in t["link_of"] and c != t["clock"] \
                and x["strength"] > 0.005 and sum(w == "groups" for w, _ in t["leans"].get(c, [])) < (5 if _few(t["cols"][c]) else 1) and t["cols"][c]["fam"] not in ("date", "stamp") and _spread(t["cols"][c]):
            lean(c, "groups", x, x["category"])
    for x in numbers:
        if str(ref(t, x["category"])) not in late:
            by_category(x)
    for x in limits:                                      # a drawn number keeps to the side its category allows
        c, number = _own_side(t, x, "column"), _own_side(t, x, "when")
        if c in t["cats"] and x["place"] is not None and number and not given(number) and number not in t["cats"] and number not in t["link_of"] \
                and (x["share"] in (0, 1) or x.get("else") in (0, 1)) and not isinstance(x["value"], str) and _need(shop, (name, number), (name, c)):
            t["leans"].setdefault((number, "side"), []).append(x)
    # 3. categories: by other categories, by numbers and times that are there, by their children
    size = {c: (0 if c in t["how"] else 2 if str((name, c)) in late else 1, -len(t["cols"][c]["list"])) for c in t["cats"]}
    for x in sorted(_rules(t, "categories_categories"), key=lambda x: -x["strength"]):
        a, b = _own_side(t, x, "a"), _own_side(t, x, "b")
        if a in t["cats"] and b in t["cats"] and size[a] > size[b] or a and not b:
            x = x | {"a": x["b"], "b": x["a"], "cells": [[c[1], c[0], *c[2:]] for c in x["cells"]]}
        c = _own_side(t, x, "b")
        if c and drawn(c) and sum(w == "category" for w, _ in t["leans"].get(c, [])) < 6:
            lean(c, "category", x, x["a"])
    for other in shop["tables"].values():
        for link in other["links"]:
            if link["parent"] == name and other["name"] != name and not link["via"] and not link.get("through"):
                by = _by(t, link)
                for x in link["is"].get("values_agree") or []:        # filled wherever a child repeats the value
                    if x["share"] >= 0.99 and t["cols"][x["to"]]["nulls"] > 0:
                        t["leans"].setdefault((x["to"], None), []).append(("filled", {"link": link}))
                for c, x in by.items():
                    if drawn(c):
                        lean(c, "has", x | {"link": link})
    for x in numbers:
        c = _own_side(t, x, "category")
        if c and drawn(c) and not led(c, x["number"]) and x["strength"] > 0.002 and given(x["number"]) and sum(w == "number" for w, _ in t["leans"].get(c, [])) < 3:
            lean(c, "number", x, x["number"])
    for x in _rules(t, "categories_times"):
        c = _own_side(t, x, "category")
        if c and drawn(c) and given(x["time"]):
            for part in ("hour", "weekday"):
                if all(g.get(part) for g in x["groups"]):
                    lean(c, part, x, x["time"])
    for x in _rules(t, "order_when"):
        c = _own_side(t, x, "when")
        if c and drawn(c):
            lean(c, "holds", x, x["first"], x["then"])
            if x["share"] == 1:                           # a rule without exception goes before all likeness
                t["leans"].get(c, []).sort(key=lambda y: not (y[0] == "holds" and y[1]["share"] == 1))
    for x in limits:
        c = _own_side(t, x, "column")
        if c and drawn(c) and not led(c, x["when"]) and x["place"] is not None and given(x["when"]):
            lean(c, "side", x, x["when"])
    fixed(_rules(t, "rules"), "rules", True)
    for x in numbers:
        if str(ref(t, x["category"])) in late:
            by_category(x)
    t["null_with"] = {}
    for x in t["within"].get("nulls_together") or []:
        for c in x["columns"]:
            t["null_with"].setdefault(c, (x["columns"][0], x["share"]))


# --- rows: a set of row numbers of one table, with what is known about them so far ---

def rowset(t, ids):
    return {"t": t, "ids": ids, "memo": {}}


def whole(shop, t):
    if ("whole", t["name"]) not in shop["cache"]:
        shop["cache"]["whole", t["name"]] = rowset(t, np.arange(t["n"]))
    return shop["cache"]["whole", t["name"]]


def pilot(shop, t):
    if ("pilot", t["name"]) not in shop["cache"]:
        n = min(PILOT, t["n"])
        shop["cache"]["pilot", t["name"]] = rowset(t, ((np.arange(n) + 0.5) * t["n"] / max(n, 1)).astype(np.int64))
    return shop["cache"]["pilot", t["name"]]


def once(rows, name, work):
    if name not in rows["memo"]:
        rows["memo"][name] = work()
    return rows["memo"][name]


def chance(shop, rows, *use):
    return uniform(rows["ids"], key(shop["seed"], rows["t"]["name"], *use))


def _slots(link, t):
    """Parent, place among the children of this parent, and state (0 found, 1 orphan, 2 null) of child rows."""
    def of(ids):
        slot = ids if t["together"] is link else shuffle(ids, link["rows"], link["key"])
        state = np.where(slot < link["filled"], 0, np.where(uniform(ids, link["key"]) < link["null"], 2, 1))
        parent, place = np.full(len(ids), -1), np.zeros(len(ids), np.int64)
        found = np.flatnonzero(state == 0)
        if len(found):
            rank = rank_at(slot[found], link["sizes"])
            parent[found] = _rank(link, rank, back=True)
            place[found] = slot[found] - start(rank, link["sizes"])
        return parent, place, state
    return of


def parents(shop, rows, link):
    """Rows of the parent table, for each row its place in them (-1: none), place among its brothers, state."""
    def work():
        t, ids = rows["t"], rows["ids"]
        if link.get("through"):
            first_, inner = link["through"]
            own, place, state = _slots(link, t)(ids)
            up, inverse, *_ = parents(shop, rows, first_)
            above, inverse2, _, state2 = parents(shop, up, inner)
            some = inverse >= 0
            i = np.maximum(inverse, 0)
            if some.any():
                ids2 = np.where(inverse2 >= 0, above["ids"][np.maximum(inverse2, 0)] if len(above["ids"]) else -1, -1)
                own, state = np.where(some, ids2[i], own), np.where(some, state2[i], state)
            parent = own
        elif link["via"]:
            up, inverse, _, state = parents(shop, rows, link["via"])
            first, count = _family(link["inner"], up["ids"])
            i = np.maximum(inverse, 0)
            some = (inverse >= 0) & (count[i] > 0) if len(count) else np.zeros(len(ids), bool)
            slot = np.where(some, first[i] + (chance(shop, rows, link["cols"], "which") * count[i]).astype(np.int64), 0) if len(count) else np.zeros(len(ids), np.int64)
            parent = np.where(some, _row_of(link["inner"], slot, shop["tables"][link["parent"]]), -1)
            place, state = np.zeros(len(ids), np.int64), np.where(some, 0, 2)
        elif link["parent"] == t["name"]:                 # a table that points to itself: always to a row further up
            _, place, state = _slots(link, t)(ids)
            parent = np.where((state == 0) & (ids > 0), (ids * chance(shop, rows, link["cols"], "up")).astype(np.int64), -1)
            state = np.where((state == 0) & (parent < 0), 2, state)
        else:
            parent, place, state = _slots(link, t)(ids)
            if "season" in link:
                parent = _in_season(shop, rows, link, parent, state)
        if not link["parent"]:
            if found := _apart(shop, rows, link["cols"][0]):          # part of a key: not twice in one family
                first, brother, _ = found
                turn = uniform(first, key(shop["seed"], t["name"], link["cols"], "turn"))
                if link["parents"] <= 200:
                    parent = ((turn * link["parents"]).astype(np.int64) + brother) % link["parents"]
                else:                                     # frequent ones stay frequent: brothers stand far from each other (golden section)
                    parent = _rank(link, rank_at(((turn + brother * 0.6180339887498949) % 1 * link["filled"]).astype(np.int64), link["sizes"]), back=True)
            return None, parent, place, state
        table = shop["tables"][link["parent"]]
        if table["n"] <= WHOLE:
            return whole(shop, table), parent, place, state
        known, inverse = np.unique(parent, return_inverse=True)
        lost = len(known) > 0 and known[0] < 0
        return rowset(table, known[1:] if lost else known), inverse - int(lost), place, state
    return once(rows, ("up", link["id"] if "id" in link else link["cols"][0]), work)


def _family(link, ids):
    """First slot and number of children of parents."""
    rank = _rank(link, ids)
    last = int(link["sizes"][0][-1])
    has = (rank < last) & (link["filled"] > 0)
    rank = np.minimum(rank, max(last - 1, 0))
    first = np.where(has, start(rank, link["sizes"]), 0)
    return first, np.where(has, start(rank + 1, link["sizes"]) - first, 0)


def _row_of(link, slot, child):
    return slot if child["together"] is link else shuffle(slot, link["rows"], link["key"], back=True)


def children(shop, rows, link):
    """The children of these rows in handy pieces: (rows of the child table, for each its parent as a place in `rows`)."""
    child = shop["tables"][link["child"]]
    first, count = _family(link, rows["ids"])
    ends = np.cumsum(count)
    for a in range(0, int(ends[-1]) if len(ends) else 0, 2 * BATCH):
        k = np.arange(a, min(a + 2 * BATCH, int(ends[-1])))
        owner = np.searchsorted(ends, k, side="right")
        kids = rowset(child, _row_of(link, first[owner] + k - (ends[owner] - count[owner]), child))
        kids["memo"]["up", link["id"]] = rows, owner, k - (ends[owner] - count[owner]), np.zeros(len(k), np.int64)
        yield kids, owner


def look(shop, rows, r, what):
    """what: `value` or `places` of a column of these rows or of their parents."""
    table, c = ref(rows["t"], r)
    if table == rows["t"]["name"]:
        return what(shop, rows, c)
    link = next(x for x in rows["t"]["links"] if x["parent"] == table)
    up, inverse, *_ = parents(shop, rows, link)
    got = what(shop, up, c)
    if what is places:
        return np.where(inverse < 0, -1, got[np.maximum(inverse, 0)]) if len(got) else np.full(len(inverse), -1)
    return _pull(got, inverse)


def _pull(got, inverse):
    data, null = got
    lost = inverse < 0
    if not len(null):
        return (pa.nulls(len(lost), pa.string()) if isinstance(data, pa.Array) else np.zeros(len(lost), data.dtype)), np.ones(len(lost), bool)
    i = np.maximum(inverse, 0)
    return (data.take(pa.array(i)) if isinstance(data, pa.Array) else data[i]), null[i] | lost


# --- values ---

def value(shop, rows, c):
    """Values and nulls of a column, without its faults."""
    return once(rows, ("value", c), lambda: _value(shop, rows, c))


def places(shop, rows, c):
    """The place of each row in the list of a category; -1 for null, the length of the list or more for values not named."""
    def work():
        col = rows["t"]["cols"][c]
        if c in rows["t"]["cats"]:
            _, null = value(shop, rows, c)
            return np.where(null, -1, rows["memo"]["place", c])
        data, null = value(shop, rows, c)
        out = np.full(len(null), len(col["list"]))
        for i, (v, _) in enumerate(col["list"]):
            if v is not None:
                out[pc.equal(data, v).to_numpy(zero_copy_only=False) if isinstance(data, pa.Array) else data == number_of(v, col["fam"], col["digits"])] = i
        return np.where(null, -1, out)
    return once(rows, ("places", c), work)


def _value(shop, rows, c):
    t = rows["t"]
    how, col = t["how"].get(c) or ("own",), t["cols"][c]
    if c in t["link_of"]:
        data, null = _linked(shop, rows, c)
    elif how[0] == "own":
        data, null = _drawn(shop, rows, c)
    else:
        data, null, use = HOW[how[0]](shop, rows, c, *how[1:])
        use = use & (shop["clean"] | (chance(shop, rows, c, "holds") < how[1 if how[0] in ("same", "running") else 2].get("share", 1))) \
            if how[0] in ("same", "parent", "children", "running") else use
        if not use.all():
            other, empty = _drawn(shop, rows, c)
            data, null = _either(use, data, other), np.where(use, null, empty)
            if c in t["cats"] and how[0] in ("same", "parent"):
                given, place = rows["memo"]["given", c], rows["memo"]["place", c]
                total = np.cumsum(_base(t, c))[:-1]
                for again in range(30):                   # an exception is a different value
                    bad = np.flatnonzero(~use & (place == given) & ~null)
                    if not len(bad):
                        break
                    place[bad] = np.searchsorted(total, uniform(rows["ids"][bad], key(shop["seed"], t["name"], c, "other", again)))
                rows["memo"]["place", c] = place = np.where(use, given, place)
                data = _render(t, c, place)
        elif c in t["cats"] and how[0] in ("same", "parent"):
            rows["memo"]["place", c] = rows["memo"]["given", c]
        if c in t["cats"] and how[0] not in ("same", "parent"):
            rows["memo"]["place", c] = _match(col, data)
    if (t.get("leans") or {}).get((c, "fixed")):
        data = _fixed(shop, rows, c, data, t["leans"][c, "fixed"])
    if c in t["cases"]:
        data, null = _cased(shop, rows, c, data, null)
    null = null | _nulls(shop, rows, c, null)
    return data, null


def _either(use, a, b):
    if isinstance(a, pa.Array):
        return pc.if_else(pa.array(use), a, b)
    return np.where(use, a, b)


def _match(col, data):
    out = np.full(len(data), len(col["list"]))
    for i, (v, _) in enumerate(col["list"]):
        if v is not None:
            out[pc.equal(data, v).to_numpy(zero_copy_only=False) if isinstance(data, pa.Array) else data == number_of(v, col["fam"], col["digits"])] = i
    return out


def _whole(x):
    """Rounded to whole numbers; what is too large for 64 bits stays a float, exact to its first 15 digits."""
    x = np.round(x)
    return x if len(x) and np.abs(x).max() > 9e18 else x.astype(np.int64)


def _shift(data, by):
    """The number with more or fewer places behind the point; half away from zero, as SQL does."""
    if by == 0:
        return data
    if data.dtype == float or by > 0 and np.abs(data).max(initial=0) > 9e18 / 10 ** by:
        return _whole(data * 10.0 ** by)
    return data * 10 ** by if by > 0 else np.sign(data) * ((np.abs(data) + 10 ** -by // 2) // 10 ** -by)


def _key_text(t, c, numbers, ids, most=None):
    """The value of a key for the number of its row. most: the highest number asked for, else that of the last row."""
    col, fam = t["cols"][c], t["cols"][c]["fam"]
    text = col.get("text") or {}
    patterns = [p for p, _ in text.get("patterns") or []]
    if found := _range(col):                              # evenly over the range of the source, and on behind it
        low, room, unit = found
        many = max(1, t["link_of"][c]["parents"] if c in t["link_of"] else t["n"]) * _stretch(t, c)
        return low + np.floor(numbers * max(1.0, room / many)).astype(np.int64) * unit
    if fam in ("date", "stamp"):
        return number_of("2024-01-01", fam) + numbers * (1 if fam == "date" else 1_000_000)
    if fam in ("int", "dec", "float", "time"):
        digits = min((len(p) for p in patterns if set(p) == {"9"}), default=1)
        if fam in ("int", "dec") and digits + col["digits"] > (18 if fam == "dec" else 19):     # too long for 64 bits
            return fakes.fill("9" * digits, numbers, ids, "1")
        first = 10 ** (min(digits, 15 if fam == "float" else 19) - 1)
        out = first + numbers
        return out * 10 ** col["digits"] if fam == "dec" else out.astype(float) if fam == "float" else out
    if fam == "uuid" or col["kind"] == "uuid":
        return fakes.uuids(mix(numbers, key("a", c)), mix(numbers, key("b", c)))
    if fam == "other":
        return numbers
    if col["kind"] in ("person", "mail", "url", "ip", "iban"):
        return fakes.by_number(col["kind"], patterns[0] if patterns else None, numbers, col.get("part"), True, _people(t))
    if col["kind"] == "text" and text.get("length"):
        return _texts(col, numbers, mix(numbers, key("length", c)))
    many = t["link_of"][c]["parents"] if c in t["link_of"] else t["n"]
    return _codes(text, numbers, ids, most or many * _stretch(t, c), 4 * max(t["n"], many) * _stretch(t, c))


def _codes(text, numbers, ids, most, many=None):
    """Codes in the patterns of the column. One number, one code. most: no number is higher; it decides how long the codes are,
    so a key looks the same in every batch and in every table. many: they are the keys of so many rows. The keys of a source
    mostly count from the lowest number on; the made ones begin in the middle, so that none is the key of a real row."""
    prefix = text["prefix"][0] if text.get("prefix") else ""
    patterns = [(p, s) for p, s in text.get("patterns") or [] if p.strip()] or [("Aaaaaaaa 9999", 1.0)]
    shares = np.cumsum([s for _, s in patterns])
    which = np.searchsorted(shares / shares[-1], uniform(numbers, key("pattern")))
    parts, order = [], []
    for i, (p, _) in enumerate(patterns):
        spots = np.flatnonzero(which == i)
        if len(spots):
            fits = prefix if len(prefix) <= len(p) and all(_class(a) == b for a, b in zip(prefix, p)) else ""
            while fakes.capacity(p, fits) <= most:        # more rows than the pattern has numbers: one digit more
                at_ = p.find("9", len(fits))
                p = p[:at_] + "9" + p[at_:] if at_ >= 0 else p + "9"
            room = fakes.capacity(p, fits)
            begin = room // 2 if many and room // 2 > many else 0
            parts.append(fakes.fill(p, numbers[spots] + begin, ids[spots], fits, begin + most))
            order.append(spots)
    if not parts:
        return pa.array([], pa.string())
    back = np.argsort(np.concatenate(order), kind="stable")
    return pa.concat_arrays(parts).take(pa.array(back))


def _class(ch):
    return "9" if ch.isdigit() else "A" if ch.isupper() else "a" if ch.isalpha() else ch


def _texts(col, numbers, bits):
    line = curve(in_numbers(col["text"]["length"], {"fam": "int"}))
    lengths = np.maximum(1, np.round(at((bits >> np.uint64(12)).astype(float) / 2.0 ** 52, line))).astype(int)
    return fakes.texts(numbers, np.minimum(lengths, 1_000_000), (col.get("text") or {}).get("language"))


def _linked(shop, rows, c):
    t, link = rows["t"], rows["t"]["link_of"][c]
    up, inverse, _, state = parents(shop, rows, link)
    if link["parent"]:
        above = shop["tables"][link["parent"]]
        pc_ = link["pcols"][link["cols"].index(c)]
        data, null = _pull(value(shop, up, pc_), inverse)
        col = above["cols"][pc_]
        if not isinstance(data, pa.Array):
            data = _turn(data, col, t["cols"][c])
        elif t["cols"][c]["kind"] == "mail" and ((t["cols"][c].get("text") or {}).get("case") or {}).get("lower", 0) > 0.99 * (1 - t["cols"][c]["nulls"]):
            data = pc.utf8_lower(data)
    else:
        above, pc_ = t, c
        numbers = np.maximum(inverse, 0)
        data = _key_text(t, c, _own_number(shop, t, c, numbers), numbers)
        null = inverse < 0
    if (state == 1).any():                                # numbers behind the last parent: nobody has them
        many = link["parents"] + max(10, link["parents"], t["n"] if link.get("single") else 0)
        numbers = link["parents"] + (rows["ids"] if link.get("single") else mix(rows["ids"], key(shop["seed"], link["cols"], "orphan")) % np.uint64(max(10, link["parents"]))).astype(np.int64)
        if above["cols"][pc_]["kind"] in PERSONAL:        # not the number of any row, see _drawn
            numbers, many = (x * (len(shop["tables"]) + 1) + len(shop["tables"]) for x in (numbers, many))
        other = _key_text(above, pc_, numbers * _stretch(above, pc_), rows["ids"], many * _stretch(above, pc_))
        if not isinstance(other, pa.Array):
            other = _turn(other, above["cols"][pc_], t["cols"][c])
        data, null = _either(state == 1, other, data), null & (state != 1)
    return data, null


def _stretch(t, c):
    """Numbers left out in a growing key: every k-th is used."""
    gaps = (t["cols"][c].get("sequence") or {}).get("gaps") or 0
    return max(1, round(1 / max(1 - gaps, 1e-4))) if gaps < 1 else 1


def _people(t):
    """How many different first and last names a table has; more only where they grew with the rows."""
    many = {c.get("part"): c for c in t["cols"].values() if c["kind"] == "person" and c["distinct"]}
    return tuple(round(c["distinct"] * (t["times"] if c["distinct_share"] > 0.2 else 1)) if (c := many.get(part)) else None for part in ("first", "last"))


def _own_number(shop, t, c, ids):
    """Keys in the order of the rows, or mixed when the source does not count up."""
    grows = (t["cols"][c].get("sequence") or {}).get("grows_with_row") or t.get("clock_key") == c
    many = max(t["n"], 1) if c not in t["link_of"] else t["link_of"][c]["parents"]
    return (ids if grows else shuffle(ids, many, key(shop["seed"], t["name"], c, "mixed") >> 1)) * _stretch(t, c)


def _drawn(shop, rows, c):
    """A column that nothing else gives."""
    t, ids = rows["t"], rows["ids"]
    col, n, none = t["cols"][c], len(ids), np.zeros(len(ids), bool)
    unique = [c] in t["keys"] or col["distinct_share"] >= 0.9999 and col["kind"] not in ("number", "amount", "count", "date", "timestamp", "birth_date", "time")
    restarts = (col.get("sequence") or {}).get("restarts_per")
    if restarts and t["together"] and t["together"]["cols"] == restarts:
        *_, place, state = parents(shop, rows, t["together"])
        return _turn(place + (col["sequence"].get("starts_at") or 0), {"fam": "int", "digits": 0}, col), none
    if c in t["cats"]:
        k = _distinct(shop, rows, c)
        place = k if k is not None else _draw_places(shop, rows, c)
        rows["memo"]["place", c] = place
        return _render(t, c, place), none
    if unique and not (col["fam"] in ("date", "stamp") and c == t["clock"]):
        # a measure that never repeats, by chance: drawn, where chance rarely repeats it
        rare = _spread(col) and (col["fam"] == "float" or (_range(col) or (0, 0))[1] > 20 * t["n"])
        if not rare and col["fam"] != "other" and (col["kind"] not in PERSONAL or col["fam"] not in ("text",)):
            return _key_text(t, c, _own_number(shop, t, c, ids), ids), none
    if col["fam"] in ("text", "uuid"):
        if col["kind"] in ("person", "mail", "phone", "address", "iban", "ip", "url", "uuid"):
            numbers = ids
            if col["distinct"] and col["distinct_share"] < 0.5 and sum(x["kind"] in ("person", "mail", "phone", "address", "iban") for x in t["cols"].values()) == 1:
                many = col["distinct"] if col["distinct_share"] < 0.05 else max(1, round(col["distinct_share"] * t["n"]))
                numbers = (mix(ids, key(shop["seed"], t["name"], c, "who")) % np.uint64(many)).astype(np.int64)       # the same few people again and again
            numbers = numbers * (len(shop["tables"]) + 1) + shop["order"].index(t["name"])
            patterns = [p for p, _ in (col.get("text") or {}).get("patterns") or []]
            if col["kind"] == "address" and col.get("part") == "zip" and patterns:
                return _codes(col["text"], *_some(numbers, col["text"], c)), none
            return fakes.by_number(col["kind"], patterns[0] if patterns else None, numbers, col.get("part"), unique, _people(t)), none
        if col["kind"] == "text" and (col.get("text") or {}).get("length"):
            return _texts(col, ids, mix(ids, key(shop["seed"], t["name"], c, "length"))), none
        return _codes(col.get("text") or {}, *_some(ids, col.get("text") or {}, c)), none
    if col["fam"] == "bool":
        return chance(shop, rows, c) < 0.5, none
    if col["fam"] == "other":
        return np.zeros(n), none
    k = _distinct(shop, rows, c)
    if k is not None:
        return k, none
    return _number(shop, rows, c), none


def _some(numbers, text, c):
    """Random numbers that fit into the smallest pattern, the rows, and the highest number there can be."""
    room = max(1, min([fakes.capacity(p, "") for p, _ in text.get("patterns") or [] if p.strip()] or [10 ** 9]))
    return (mix(numbers, key("some", c)) % np.uint64(room)).astype(np.int64), numbers, room - 1


def _listed(col):
    """The values of a column when all of them are named, else None."""
    values = [v for v, _ in col["list"]]
    return values if values and None not in values and (col.get("values_hidden") or 0) < 0.01 else None


def _range(col):
    """Lowest value, how many there are and the step between two, for a column that is no float; else None."""
    if not _spread(col) or col["fam"] not in ("int", "dec", "date", "stamp"):
        return None
    low, high = (int(number_of(v, col["fam"], col["digits"])) for v in _spread(col)["ends"])
    unit = GRAINS.get((col.get("times") or {}).get("grain"), 1_000_000) if col["fam"] == "stamp" else 1
    if col["fam"] == "dec" and (used := (col.get("numbers") or {}).get("decimals")) is not None:
        unit = 10 ** max(0, col["digits"] - used)
    return low, max(1, (high - low + 1) // unit), unit


def _apart(shop, rows, c):
    """For a column that keeps rows apart in a key of several columns: (the parent of each row, a number that differs between
    its children, how many children a parent has at most), else None. One column is enough when it has as many values as a
    parent has children; else the next ones help, like the digits of a number."""
    t = rows["t"]
    k = next((k for k in t["keys"] if c in k and len(k) > 1), None)
    if not k or any((t["cols"][x].get("sequence") or {}).get("restarts_per") for x in k):
        return None
    links = [t["link_of"][x] for x in k if x in t["link_of"]]
    real = [x for x in links if x["parent"]]
    link = real[0] if real else max(links, key=lambda x: x["parents"], default=None)
    if link and (c in link["cols"] or len(real) > len(link["cols"])):
        return None
    room = {}
    for x in sorted(k, key=lambda x: -(t["cols"][x]["distinct"] or 0)):
        col = t["cols"][x]
        if x not in t["how"] and x not in (link or {"cols": ()})["cols"]:
            many = t["link_of"][x]["parents"] if x in t["link_of"] else max(len(col["list"]), col["distinct"]) if x in t["cats"] else len(_listed(col) or ()) or (_range(col) or (0, 0))[1]
            if many:
                room[x] = many
    if c not in room:
        return None
    if link:
        up, parent, place, _ = parents(shop, rows, link)
        parent = np.maximum(parent if up is None or not len(up["ids"]) else np.where(parent >= 0, up["ids"][np.maximum(parent, 0)], 0), 0)
        most = _most(link)
    else:
        every = math.prod(room.values())
        if every < t["n"] or every > 2 ** 60:
            return None
        parent, place, most = np.zeros(len(rows["ids"]), np.int64), shuffle(rows["ids"], every, key(shop["seed"], t["name"], k) >> 1), every
    for x, many in room.items():
        last = most <= many or x == list(room)[-1]
        if x == c:
            return parent, place if last else place % many, most if last else many
        if last:
            return None
        place, most = place // many, -(-most // many)


def _distinct(shop, rows, c):
    """The values of a column that keeps the rows of one parent apart; else None."""
    t, col = rows["t"], rows["t"]["cols"][c]
    if not (found := _apart(shop, rows, c)):
        return None
    parent, place, most = found
    listed = None if c in t["cats"] else _listed(col)
    if c in t["cats"] or listed:                          # drawn by weight, without putting back
        w = np.array([s for _, s in col["list"]])
        score = np.stack([-np.log(uniform(parent, key(shop["seed"], c, "turn", i))) / max(w[i], 1e-9) for i in range(len(w))], 1)
        place = np.where(place < len(w), np.argsort(score, 1)[np.arange(len(place)), np.minimum(place, len(w) - 1)], place)
        return place if c in t["cats"] else np.array([number_of(v, col["fam"], col["digits"]) for v in listed])[place % len(w)]
    if not (found := _range(col)):
        return None
    low, room, unit = found
    step = 1 if col["fam"] in ("date", "stamp") else max(1, room // most)
    first = (uniform(parent, key(shop["seed"], c, "first")) * max(1, room - most)).astype(np.int64)
    return low + ((first + place * step) % room) * unit


def _numbers(col, x):
    """Rounds as the source is rounded, in the form this file calculates with. x of a time: microseconds."""
    fam, facts = col["fam"], col.get("numbers") or {}
    if fam == "date":
        return np.floor(x / DAY + 1e-9).astype(np.int64)
    if fam in ("stamp", "time"):
        unit = GRAINS.get((col.get("times") or {}).get("grain"), 1 if fam == "stamp" else 1_000_000)
        return np.floor(x / unit + 1e-9).astype(np.int64) * unit
    step = facts.get("step")
    if step and step > 0:
        x = np.round(x / step) * step
    if fam == "float":
        return np.round(x) if facts.get("integer") else np.round(x, facts["decimals"]) if facts.get("decimals") is not None and facts["decimals"] < 12 else x
    if fam == "dec" and facts.get("decimals") is not None:
        x = np.round(x, facts["decimals"])
    return _whole(x * 10.0 ** col["digits"])


def _turn(data, a, b):
    """From the numbers of one column to those of another."""
    fa, fb = a["fam"], b["fam"]
    if fa == fb:
        return _shift(data, b["digits"] - a["digits"])
    if fb == "date" and fa == "stamp":
        return np.floor_divide(data, DAY)
    if fb == "stamp" and fa == "date":
        return data * DAY
    x = data / 10.0 ** a["digits"] if fa == "dec" else data
    if fb == "dec":
        return _shift(data, b["digits"]) if fa == "int" else _whole(x * 10.0 ** b["digits"])
    return x.astype(float) if fb == "float" else _whole(x) if fb == "int" else x


def _line(shop, t, c, group=None):
    """u -> value for a column, as a function. Built once."""
    name = ("line", t["name"], c, None if group is None else id(group))
    if name not in shop["cache"]:
        shop["cache"][name] = _build_line(t, c, group)
    return shop["cache"][name]


def _build_line(t, c, group):
    col = t["cols"][c]
    facts = _spread(col)
    if col["fam"] in ("date", "stamp") and facts:
        return _days(in_numbers(group or facts, col), facts, t["months"] if group is None and (t["months"] or {}).get("column") == c else None, group is None, max(1e-9, 1 - col["nulls"]))
    listed = [(number_of(v, col["fam"], col["digits"]) / 10 ** col["digits"], s) for v, s in col["list"] if v is not None and not isinstance(v, str)]
    if col["fam"] in ("int", "dec", "float") and listed and (col.get("values_hidden") or 0) < 0.01:
        listed.sort()
        known = np.array([v for v, _ in listed], float)
        if group is None:
            top = np.cumsum([s for _, s in listed])
            return lambda u: known[np.minimum(np.searchsorted(top / top[-1], u), len(known) - 1)]
        line = curve(in_numbers(group, col))
        middle = (known[1:] + known[:-1]) / 2
        return lambda u: known[np.searchsorted(middle, np.interp(u, *line))]
    if not facts or not (group or facts).get("quantiles"):
        low, high = (20_000 * DAY, 20_700 * DAY) if col["fam"] in ("date", "stamp") else (0, DAY - 1) if col["fam"] == "time" else (0, 100)
        if col["kind"] == "birth_date":
            low = -10_000 * DAY
            high = 13_000 * DAY
        return lambda u: low + u * (high - low)
    spikes = [(v, s) for v, s in facts.get("spikes") or [] if not isinstance(v, str)] if group is None else []
    if group is None and (facts.get("zero") or 0) > 0.02 and not any(v == 0 for v, _ in spikes):
        spikes.append((0, facts["zero"]))
    filled = max(1e-9, 1 - col["nulls"])
    line = curve(in_numbers(group or facts, col), [(v, min(1, s / filled)) for v, s in spikes])
    return lambda u: at(u, line)


def _days(spread, facts, months, calendar, filled):
    """u -> microseconds: shares of days that fit the spread, the weekdays, the months of the year and each single month."""
    low, high = spread["quantiles"][0][1], spread["quantiles"][-1][1]
    first, last = int(low // DAY), int(high // DAY)
    unit = GRAINS.get(facts.get("grain"), 1)
    if last - first < 3 or last - first > 120_000:
        line = curve(spread)
        return lambda u: np.interp(u, *line)
    days = np.arange(first, last + 1)
    known, top = steps(spread)
    whole_days = unit == DAY
    below = lambda d: np.interp(d * DAY - (1 if whole_days else 0), known, top, left=0.0)
    weight = np.maximum(np.diff(np.append(below(days), 1.0)), 1e-12)
    dates = days.astype("datetime64[D]")
    month = dates.astype("datetime64[M]").astype(int)
    weekday = (days + 3) % 7
    rakes = [(np.searchsorted(known, (days + 1) * DAY - 1), None)]
    rakes[0] = (rakes[0][0], np.bincount(rakes[0][0], weight))
    if facts.get("weekday") and last - first >= 14:
        rakes.append((weekday, np.array(facts["weekday"], float)))
    if calendar and facts.get("month") and last - first >= 365:
        rakes.append((month % 12, np.array(facts["month"], float)))
    if months and months.get("rows"):
        unit_ = {"month": "M", "day": "D", "year": "Y"}.get(months.get("grain"))
        if unit_:
            period = dates.astype(f"datetime64[{unit_}]").astype(int)
            target = np.full(period.max() + 1 - period.min(), np.nan)
            for name, k, *_ in months["rows"]:
                i = int(np.datetime64(name, unit_).astype(int)) - period.min()
                if 0 <= i < len(target) and k is not None:
                    target[i] = k
            rakes.append((period - period.min(), target))
    if calendar and facts.get("peaks"):                   # single days far above the others
        peaks = {int(np.datetime64(day[:10], "D").astype(int)): part / filled for day, part in facts["peaks"]}
        target = np.array([*peaks.values(), max(0.0, 1 - sum(peaks.values()))])
        place = {day: i for i, day in enumerate(peaks)}
        rakes.append((np.array([place.get(d, len(peaks)) for d in days.tolist()]), target))
    for _ in range(25):
        for groups, target in rakes:
            now = np.bincount(groups, weight, minlength=len(target))[:len(target)]
            good = ~np.isnan(target) & (now > 0)
            if target[good].sum() > 0:
                factor = np.ones(len(target))
                factor[good] = target[good] / now[good] * now[good].sum() / target[good].sum()
                weight = weight * factor[groups]
    total = np.append(0, np.cumsum(weight))
    total /= total[-1]
    hours = np.array(facts.get("hour") or [1] * 24, float)
    hours = np.append(0, np.cumsum(hours if hours.sum() else np.ones(24)))
    hours /= hours[-1]

    def draw(u):
        i = np.clip(np.searchsorted(total, u, side="right") - 1, 0, len(days) - 1)
        part = (u - total[i]) / np.maximum(total[i + 1] - total[i], 1e-15)
        # the grid of np.interp needs rising places: hours nobody uses are skipped
        rising = np.append(True, np.diff(hours) > 0)
        k = np.clip(np.searchsorted(hours, part, side="right") - 1, 0, 23)
        inside = (part - hours[k]) / np.maximum(hours[k + 1] - hours[k], 1e-15)
        return days[i] * float(DAY) + (0 if whole_days or rising.sum() < 2 else np.minimum((k + np.clip(inside, 0, 1)) * DAY / 24, DAY - 1))
    return draw


def _normal(shop, rows, c):
    """The normal draw behind a number. For a number that is given: the draw that would have led to it."""
    def work():
        t = rows["t"]
        if c not in t["ranks"] or c == t["clock"]:
            return bell(_even(shop, rows, c))
        if c in t["lean"]:
            data, null = value(shop, rows, c)
            col = t["cols"][c]
            x = data * DAY if col["fam"] == "date" else data / 10.0 ** col["digits"]
            z = bell(np.clip(rank_of(x, curve(in_numbers(_spread(col), col))), 0.001, 0.999))
            return np.where(null, bell(chance(shop, rows, c, "normal")), z)
        weights, rest = t["weights"][t["ranks"].index(c)]
        z = rest * bell(chance(shop, rows, c, "normal"))
        for b, other in zip(weights, t["ranks"]):
            if b:
                z = z + b * _normal(shop, rows, other)
        return z
    return once(rows, ("normal", c), work)


def _even(shop, rows, c):
    """The draw of a column in 0..1. The clock of a table rises with the row."""
    t = rows["t"]
    u = chance(shop, rows, c, "normal")
    return (rows["ids"] + u) / t["n"] if c == t["clock"] else u


def _few(col):
    """The values of a number that has only some, in the order of their size, with their shares; else None."""
    listed = [(number_of(v, col["fam"], col["digits"]) / 10 ** col["digits"], s) for v, s in col["list"] if v is not None and not isinstance(v, (str, bool))]
    if col["fam"] not in ("int", "dec", "float") or not 1 < len(listed) <= 60 or (col.get("values_hidden") or 0) >= 0.01:
        return None
    listed.sort()
    return np.array([v for v, _ in listed], float), np.array([s for _, s in listed], float)


def _by_all(shop, rows, c, few, leans, u):
    """A number of few values by all categories that say something about it, not only the strongest."""
    t, (known, shares) = rows["t"], few
    col = t["cols"][c]
    name = ("fit", t["name"], c)
    if c in t["cases"]:                                   # the shares of the rows that no case takes
        case = t["cases"][c]
        named = {number_of(s["is"], col["fam"]): s["share"] for s in case["rest"]["shares"]}
        shares = np.array([next((s for k, s in named.items() if np.isclose(k, v)), every * case["rows"] / case["rest"]["rows"]) for v, every in zip(known, shares / shares.sum())])
    if name not in shop["cache"]:
        shop["cache"][name] = _fit(shop, t, leans, shares / max(shares.sum(), 1e-9))
    weight, factors = shop["cache"][name]
    bins, out = [_bins(shop, rows, w, x)[0] for w, x in leans], np.empty(len(u))
    for a in range(0, len(u), BATCH):
        total = np.cumsum(_odds(weight, [b[a:a + BATCH] for b in bins], factors), 1)
        out[a:a + BATCH] = known[(u[a:a + BATCH, None] > total[:, :-1]).sum(1)]
    return out


def _number(shop, rows, c):
    t, col = rows["t"], rows["t"]["cols"][c]
    u = share(_normal(shop, rows, c)) if c in t["ranks"] and c not in t["lean"] else _even(shop, rows, c)
    leans = [(what, x) for what, x in (t.get("leans") or {}).get(c, []) if what in ("groups", "rule")]
    few = _few(col) if leans else None
    if few and t["n"]:
        x = _by_all(shop, rows, c, few, leans, u)
    else:
        low, high = _allowed(shop, rows, c) if (c, "side") in t["leans"] else (None, None)

        def draw(part, group=None):
            """Some of the rows; a category may leave only a part of the spread."""
            v = u[part]
            if low is not None:
                line = curve(in_numbers(group or _spread(col), col))
                ends = _below(low[part], *line), _below(high[part], *line)
                v = ends[0] + v * np.maximum(ends[1] - ends[0], 0)
            out = _line(shop, t, c, group)(v)
            if low is not None:
                out = np.clip(out, low[part], high[part])
            return out

        x = np.asarray(draw(slice(None)), float).copy()
        lean = next((x for what, x in leans if what == "groups"), None)
        at_ = look(shop, rows, lean["category"], places) if lean else None
        for g in lean["groups"] if lean else []:
            mine = np.flatnonzero(at_ == g["at"])
            if len(mine):
                x[mine] = draw(mine, g)
    endings = (col.get("numbers") or {}).get("endings") or []
    if endings and not few and (not col["list"] or (col.get("values_hidden") or 0) > 0.05):       # .99 and the like
        filled, digits = max(1 - col["nulls"], 1e-9), col["digits"] or 2
        # a spike such as 4.99 has the ending already; a spread by category knows no spikes
        spikes = [] if leans else [(round(abs(float(v)) % 1, digits), part) for v, part in col["numbers"].get("spikes") or []]
        has = [sum(part for e, part in spikes if e == round(end, digits)) for end, _ in endings]
        now, draw, so_far = np.round(np.abs(x) % 1, digits), chance(shop, rows, c, "ending"), 0.0
        ends_so = np.isin(now, [round(end, digits) for end, _ in endings])
        free = ~ends_so if spikes else np.ones(len(x), bool)
        for (end, part), had in zip(endings, has):
            part = max(part - had, 0) / max(filled - sum(has), 1e-9)
            mine = free & (draw >= so_far) & (draw < so_far + part)
            x = np.where(mine, np.sign(x + (x == 0)) * (np.floor(np.abs(x)) + end), x)
            so_far += part
        if not spikes:                                    # the ends of a spread are prices too: 13.99 must not come on top of the share
            other = np.floor(np.abs(x)) + np.floor(chance(shop, rows, c, "no ending") * (10 ** digits - 1)) / 10 ** digits
            x = np.where(ends_so & (draw >= so_far), np.sign(x + (x == 0)) * other, x)
    if c in t["before"]:                                  # before the first child: drawn again from the part that lies before it
        x = _before(shop, rows, c, x, u)
    return _numbers(col, x)


def _before(shop, rows, c, x, u):
    t, col = rows["t"], rows["t"]["cols"][c]
    first = np.full(len(x), np.inf)
    for link, rule in t["before"][c]:
        for kids, owner in children(shop, rows, link):
            data, null = value(shop, kids, rule["child"])
            when = data * float(DAY) + (DAY - 1 if col["fam"] != "date" else 0) if kids["t"]["cols"][rule["child"]]["fam"] == "date" else data.astype(float)
            np.minimum.at(first, owner[~null], when[~null])
    late = x > first
    if late.any():
        grid = np.linspace(0, 1, 4001)
        line = np.maximum.accumulate(_line(shop, t, c)(np.clip(grid, 1e-9, 1 - 1e-9)))
        top = np.interp(first[late], line, grid)
        x[late] = np.minimum(np.interp(u[late] * top, grid, line), first[late] - 1_000_000)
    return x


# --- categories: drawn by everything they depend on ---

def _bins(shop, rows, what, x):
    """For one dependence: the group each row falls into, and how many groups there are. The last one means unknown."""
    t = rows["t"]
    if what in ("category", "null", "groups", "rule"):
        by = x[{"category": "a", "groups": "category"}.get(what, "when")]
        at_ = look(shop, rows, by, places)
        table, c = ref(t, by)
        k = len(shop["tables"][table]["cols"][c]["list"]) + 1
        return np.where(at_ < 0, k, np.minimum(at_, k - 1)), k + 1
    if what == "number":
        data, null, col = _seen(shop, rows, x["number"])
        edges = _edges(x, col)
        return np.where(null, len(edges), np.minimum(np.searchsorted(edges, data), len(edges) - 1)), len(edges) + 1
    if what in ("hour", "weekday"):
        data, null, col = _seen(shop, rows, x["time"])
        size = 24 if what == "hour" else 7
        return np.where(null, size, (data // (DAY / 24)) % 24 if what == "hour" else (data // DAY + 3) % 7).astype(np.int64), size + 1
    if what == "holds":
        a, no, _ = _seen(shop, rows, x["first"])
        b, none, _ = _seen(shop, rows, x["then"])
        return np.where(no | none, 2, (a > b) if x["op"] == "<=" else (a >= b)).astype(np.int64), 3
    if what == "side":
        data, null, col = _seen(shop, rows, x["when"])
        return np.where(null, 2, ~_beyond(data, x)).astype(np.int64), 3
    _, count = _family(x["link"], rows["ids"])      # by the number of children
    return ((count == 0).astype(np.int64), 2) if what == "child" else (np.searchsorted(MANY, count, side="right") - 1, len(MANY))


def _seen(shop, rows, r):
    """A number as the profile shows it, times in microseconds."""
    table, c = ref(rows["t"], r)
    data, null = look(shop, rows, r, value)
    col = shop["tables"][table]["cols"][c]
    return (data * float(DAY) if col["fam"] == "date" else data / 10.0 ** col["digits"]), null, col


def _beyond(data, x):
    edge = x["value"] if not isinstance(x["value"], str) else number_of(x["value"], "stamp")
    return {">=": data >= edge, ">": data > edge, "<=": data <= edge, "<": data < edge}[x["op"]]


def _edges(x, col):
    return np.unique([v for g in x["groups"] for _, v in in_numbers(g, col)["quantiles"]])


def _table_of(shop, t, what, x, k, base):
    """Shares of the category inside each group, NaN where nothing is known. base: its plain shares."""
    size = len(base)
    out = np.full((k, size), np.nan)
    if what == "category":
        total = np.zeros(k)
        for a, b, part, *_ in x["cells"]:
            if a is not None and a < k - 1:
                total[a] += part
                if b is not None and b < size:
                    out[a, b] = part
        out = out / np.maximum(total, 1e-12)[:, None]
    elif what == "number":
        table, c = ref(t, x["number"])
        col = shop["tables"][table]["cols"][c]
        edges = _edges(x, col)
        mass = np.zeros((k, size))
        named = {g["at"] for g in x["groups"]}
        for g in x["groups"]:
            if g["at"] is not None and g["at"] < size:
                mass[:-1, g["at"]] = base[g["at"]] * np.diff(np.append(0, np.interp(edges, *steps(in_numbers(g, col)), left=0.0)))
        overall = _spread(col)
        if overall:
            rest = np.diff(np.append(0, np.interp(edges, *steps(in_numbers(overall, col)), left=0.0)))
            for b in range(size):
                if b not in named:
                    mass[:-1, b] = base[b] * rest
        total = mass.sum(1)
        good = total > 0
        out[good] = mass[good] / total[good, None]
    elif what in ("hour", "weekday"):
        mass = np.zeros((k, size))
        for g in x["groups"]:
            if g["at"] is not None and g["at"] < size:
                mass[:-1, g["at"]] = base[g["at"]] * np.array(g[what])
        total = mass.sum(1)
        good = total > 0
        out[good] = mass[good] / total[good, None]
        named = [g["at"] for g in x["groups"] if g["at"] is not None and g["at"] < size]
        for b in set(range(size)) - set(named):
            out[:, b] = np.nan
    elif what == "groups":                                # a number of few values: how often each stands in each group
        col = t["cols"][_own_side(t, x, "number")]
        known = _few(col)[0]
        middle, blocks = (known[1:] + known[:-1]) / 2, {}
        for g in x["groups"]:
            if g["at"] is not None and g["at"] < k - 1:
                p_, v = curve(in_numbers(g, col))
                grid = (np.arange(4000) + 0.5) / 4000
                # few values: one between two quantiles is not in this group, or it would be one of them
                drawn = v[np.abs(grid[:, None] - p_).argmin(1)] if size <= 8 else np.interp(grid, p_, v)
                out[g["at"]] = np.bincount(np.searchsorted(middle, drawn), minlength=size) / 4000
                if size > 8:                              # how much lies on each quantile, and together on the values between two of them, is known
                    on = np.isin(np.arange(size), np.searchsorted(middle, v))
                    blocks[g["at"]] = np.cumsum(on | np.append(True, on[:-1])) - 1
        have = [g for g in x["groups"] if g["at"] is not None and g["at"] < k - 1]
        part = np.array([g["rows"] for g in have], float)
        if len(have) > 1 and part.sum():                  # quantiles miss a spike between them; the shares of all rows know it
            part, some = part / part.sum(), out[[g["at"] for g in have]]
            known_mass = [np.bincount(blocks[g["at"]], some[i]) if blocks else None for i, g in enumerate(have)]
            for _ in range(20):
                now = part @ some
                some = some * np.divide(base, now, out=np.ones(size), where=now > 0)
                some /= np.maximum(some.sum(1, keepdims=True), 1e-12)
                for i, g in enumerate(have if blocks else []):
                    block = blocks[g["at"]]
                    some[i] *= (known_mass[i] / np.maximum(np.bincount(block, some[i]), 1e-12))[block]
            out[[g["at"] for g in have]] = some
    elif what == "rule" and x["at"] < k - 1:
        col = t["cols"][_own_side(t, x, "column")]
        spot = np.isclose(_few(col)[0], float(x["is"]))
        if spot.any() and x["share"] >= 0.99:
            out[x["at"]] = spot
    elif what == "holds" and x["at"] < size:
        mine, other = x["rows"], x["rows"] / max(base[x["at"]], 1e-9) * (1 - base[x["at"]])
        yes, no = mine * x["share"], mine * (1 - x["share"])
        els = x["else"] if x.get("else") is not None else x["share"]
        out[0, x["at"]] = yes / max(yes + other * els, 1e-9)
        out[1, x["at"]] = no / max(no + other * (1 - els), 1e-9)
    elif what == "side" and x["place"] < size:
        out[0, x["place"]], out[1, x["place"]] = x["share"], x.get("else") if x.get("else") is not None else np.nan
    elif what == "has":
        _, count = _family(x["link"], np.arange(min(PILOT, t["n"])))
        bins = np.searchsorted(MANY, count, side="right") - 1
        rows, means = np.bincount(bins, minlength=k).astype(float), np.bincount(bins, count, minlength=k)
        means = means / np.maximum(rows, 1)
        mass, every = np.zeros((k, size)), sum(g["rows"] for g in x["groups"])
        for g in x["groups"]:
            if g["at"] is not None and g["at"] < size:
                mass[0, g["at"]] = g["none"] * g["rows"]
                mass[1:, g["at"]] = _tilted(rows[1:], means[1:], g["mean"] / max(1 - g["none"], 1e-9) if g["mean"] is not None and g["none"] < 1 else None) * (1 - g["none"]) * g["rows"]
        good = mass.sum(1) > 0
        out[good] = mass[good] / mass.sum(1)[good, None] * min(1, every / max(t["is"]["rows"], every))
    elif what == "child":
        out[0], out[1] = [1, 0], [1 - x["none"], x["none"]]
    elif what == "null":
        for a, part, *_ in x["shares"]:
            if a is not None and a < k - 1:
                out[a] = [1 - part, part]
        if x.get("else") is not None:
            rest = [a for a in range(k - 1) if np.isnan(out[a, 0])]
            out[rest] = [1 - x["else"], x["else"]]
    return out


def _tilted(rows, means, mean):
    """Shares of the numbers of children, turned to more or less until their mean is this one."""
    if mean is None or not rows.sum():
        return rows / max(rows.sum(), 1e-9)
    low, high = -6.0, 6.0
    for _ in range(50):
        middle = (low + high) / 2
        w = rows * np.exp(np.clip(middle * (means - mean), -300, 300))
        low, high = (middle, high) if (w * means).sum() / w.sum() < mean else (low, middle)
    return w / w.sum()


def _fit(shop, t, leans, base, forced=None):
    """Weights for a category (or for null and filled) so that its shares inside every group are those of the profile."""
    rows = pilot(shop, t)
    n, size = len(rows["ids"]), len(base)
    groups, factors, targets = [], [], []
    for what, x in leans:
        bins, k = _bins(shop, rows, what, x)
        known = _table_of(shop, t, what, x, k, base)
        rest = np.isnan(known)
        left = np.maximum(0, 1 - np.where(rest, 0, known).sum(1)) / np.maximum((rest * base).sum(1), 1e-12)
        target = np.where(rest, base * np.minimum(left, 1e6)[:, None], known)
        unknown = rest.all(1)
        target[unknown] = base
        factors.append(np.where(unknown[:, None], 1.0, target / np.maximum(base, 1e-12)))
        groups.append(bins)
        targets.append(np.where(unknown[:, None], np.nan, target))
    weight = np.ones(size)
    for _ in range(12 if n else 0):
        for j in range(-1, len(leans)):
            p = _odds(base * weight, groups, factors)
            if forced is not None:
                p[forced] = [0.0, 1.0]
            if j < 0:
                weight = weight * np.where(p.sum(0) > 0, base * n / np.maximum(p.sum(0), 1e-9), 1)
                continue
            seen = np.stack([np.bincount(groups[j], p[:, b], minlength=len(factors[j])) for b in range(size)], 1)
            wish = targets[j] * np.bincount(groups[j], minlength=len(factors[j]))[:, None]
            with np.errstate(all="ignore"):
                step = np.where(np.isnan(wish) | (seen <= 0), 1, wish / np.maximum(seen, 1e-12))
            factors[j] = np.clip(factors[j] * np.clip(step, 0.1, 10), 0, 1e6)
    return base * weight, factors


def _odds(weight, groups, factors):
    p = np.broadcast_to(weight, (len(groups[0]), len(weight))) if groups else weight[None, :]
    for bins, table in zip(groups, factors):
        better = p * table[bins]
        dead = better.sum(1) <= 0                         # rules that exclude each other: the earlier one stays
        p = np.where(dead[:, None], p, better) if dead.any() else better
    return p / np.maximum(p.sum(1, keepdims=True), 1e-300)


def _base(t, c):
    """Plain shares of a category: its list, then one place for all that is not named."""
    col = t["cols"][c]
    shares = np.array([s for _, s in col["list"]], float)
    rest = col.get("values_hidden") if col.get("values") else max(0.0, 1 - col["nulls"] - col["empty"] - shares.sum())
    rest = max(0.0, (rest or 0) - _spelling(col)[2])
    base = np.append(shares, rest if rest > 0.002 or not len(shares) else 0)
    return base / base.sum() if base.sum() else np.append(np.zeros(len(shares)), 1.0)


def _draw_places(shop, rows, c):
    t = rows["t"]
    base = _base(t, c)
    leans = (t.get("leans") or {}).get(c, [])
    u = chance(shop, rows, c, "place")
    if leans and t["n"]:
        name = ("fit", t["name"], c)
        if name not in shop["cache"]:
            shop["cache"][name] = _fit(shop, t, leans, base)
        weight, factors = shop["cache"][name]
        out = np.empty(len(u), np.int64)
        bins = [_bins(shop, rows, w, x)[0] for w, x in leans]
        for a in range(0, len(u), BATCH):
            total = np.cumsum(_odds(weight, [b[a:a + BATCH] for b in bins], factors), 1)
            out[a:a + BATCH] = (u[a:a + BATCH, None] > total[:, :-1]).sum(1)
    else:
        out = np.searchsorted(np.cumsum(base)[:-1], u)
    hidden = out >= len(base) - 1
    if hidden.any():                                      # values that are not named: some more made-up ones
        more = max(1, min(1000, int((t["cols"][c]["distinct"] or 1) - len(base) + 1)))
        out[hidden] = len(base) - 1 + (mix(rows["ids"][hidden], key(shop["seed"], c, "other")) % np.uint64(more)).astype(np.int64)
    return out


def _render(t, c, place):
    """The values behind the places."""
    col = t["cols"][c]
    fam, most = col["fam"], int(place.max(initial=-1)) + 1
    listed = [v for v, _ in col["list"]]
    if fam in ("text", "uuid"):
        words = [str(v) if v is not None else f"{c}_{i}" for i, v in enumerate(listed)] + [f"{c}_{i}" for i in range(len(listed), most)]
        if col["kind"] == "person":
            made = fakes.by_number("person", None, np.arange(len(words)) + 7_000_000, col.get("part")).to_pylist()
            words = [w if i < len(listed) and listed[i] is not None else made[i] for i, w in enumerate(words)]
        return pa.array(words or [""], pa.string()).take(pa.array(np.maximum(place, 0)))
    if fam == "bool":
        shown = [v if v is not None else not any(x is True for x in listed[:i]) and i == 0 for i, v in enumerate(listed)] + [False] * max(0, most - len(listed))
        return np.array(shown or [False], bool)[np.maximum(place, 0)]
    first = number_of("2000-01-01", fam) if fam in ("date", "stamp") else 0
    unit = DAY if fam == "stamp" else 1
    values = [number_of(v, fam, col["digits"]) if v is not None else first + i * unit * 10 ** col["digits"] for i, v in enumerate(listed)]
    values += [first + i * unit * 10 ** col["digits"] for i in range(len(listed), most)]
    return np.array(values or [0], float if fam == "float" or any(abs(v) > 9e18 for v in values) else np.int64)[np.maximum(place, 0)]


# --- the ways a column can come about; each gives values, nulls and where it applies ---

def _from_children(shop, rows, c, link, x):
    col, n = rows["t"]["cols"][c], len(rows["ids"])
    total, count = np.zeros(n, np.int64), np.zeros(n, np.int64)
    if x["how"] == "count":
        count = _family(link, rows["ids"])[1]
        return _turn(count, {"fam": "int", "digits": 0}, col), np.zeros(n, bool), np.ones(n, bool)
    child = shop["tables"][link["child"]]["cols"][x["child"]]
    total, rough = total.astype(float) if child["fam"] == "float" else total, np.zeros(n)
    for kids, owner in children(shop, rows, link):
        data, null = value(shop, kids, x["child"])
        rough += np.bincount(owner[~null], data[~null], n)
        if total.dtype != float and (data.dtype == float or np.abs(rough).max(initial=0) > 9e18):
            total = total.astype(float)
        np.add.at(total, owner[~null], data[~null])
        np.add.at(count, owner[~null], 1)
    return _turn(total, child, col), np.zeros(n, bool), count > 0


def _from_parent(shop, rows, c, link, x):
    t, col = rows["t"], rows["t"]["cols"][c]
    up, inverse, *_ = parents(shop, rows, link)
    data, null = _pull(value(shop, up, x["to"]), inverse)
    above = shop["tables"][link["parent"]]
    other = above["cols"][x["to"]]
    use = inverse >= 0
    if c in t["cats"]:
        place = _pull((places(shop, up, x["to"]), np.zeros(len(up["ids"]), bool)), inverse)[0]
        here = {json.dumps(v): i for i, (v, _) in enumerate(col["list"]) if v is not None}
        turn = np.array([here.get(json.dumps(v), i if v is None else len(col["list"])) for i, (v, _) in enumerate(other["list"])] + [len(col["list"])])
        known = np.minimum(np.maximum(place, 0), len(turn) - 1)
        rows["memo"]["given", c] = np.where(use, turn[known], -1)      # an orphan has no parent: nothing of another row may count for it
    if not isinstance(data, pa.Array):
        data = _turn(data, other, col)
    return data, null, use


def _from_same(shop, rows, c, x):
    t, col = rows["t"], rows["t"]["cols"][c]
    null = value(shop, rows, x["from"])[1]
    if x.get("map") and c in t["cats"]:
        at_ = places(shop, rows, x["from"])
        turn = np.full(max(len(t["cols"][x["from"]]["list"]), 1), -1)
        for a, b in x["map"]:
            if a is not None and a < len(turn):
                turn[a] = -1 if b is None else b
        known = (at_ >= 0) & (at_ < len(turn))
        place = np.where(known, turn[np.clip(at_, 0, len(turn) - 1)], -1)
        base = np.cumsum(_base(t, c))
        other = np.searchsorted(base[:-1], uniform(at_, key(shop["seed"], t["name"], c, "map")))        # the same for the same value
        place = np.where(place < 0, other, place)
        rows["memo"]["given", c] = place
        return _render(t, c, place), np.zeros(len(at_), bool), ~null
    who = _identity(shop, rows, x["from"])
    given = rowset(t, who)
    if c in t["cats"]:
        rows["memo"]["given", c] = place = np.searchsorted(np.cumsum(_base(t, c))[:-1], uniform(who, key(shop["seed"], c, "map")))
        return _render(t, c, place), np.zeros(len(who), bool), ~null
    if col["fam"] in ("text", "uuid", "bool", "other"):
        return _drawn(shop, given, c)[0], np.zeros(len(who), bool), ~null
    return _numbers(col, _line(shop, t, c)(uniform(who, key(shop["seed"], t["name"], c, "map")))), np.zeros(len(who), bool), ~null


def _identity(shop, rows, c):
    """A number for each different value of a column."""
    t = rows["t"]
    if c in t["link_of"]:
        up, inverse, *_ = parents(shop, rows, t["link_of"][c])
        return inverse if up is None else np.where(inverse >= 0, up["ids"][np.maximum(inverse, 0)] if len(up["ids"]) else 0, 0)
    if c in t["cats"]:
        return places(shop, rows, c)
    data, null = value(shop, rows, c)
    if isinstance(data, pa.Array):
        return np.array([key(v) >> 2 for v in data.to_pylist()], np.int64)
    return data.astype(np.int64)


def _from_sum(shop, rows, c, group):
    col, n = rows["t"]["cols"][c], len(rows["ids"])
    data, null, use = np.zeros(n, np.int64 if col["fam"] != "float" else float), np.zeros(n, bool), np.zeros(n, bool)
    for x in group:
        mine = look(shop, rows, x["when"], places) == x["at"] if "when" in x else np.ones(n, bool)
        # misses of a sum for one category are what the fixed values say
        mine = mine & (shop["clean"] | ("when" in x and (c, "fixed") in rows["t"]["leans"]) | (chance(shop, rows, c, "sum") < x["share"]))
        got, no = _sum(shop, rows, x["equals"], col)
        data, null, use = np.where(mine, got, data), np.where(mine, no, null), use | mine
    return data, null, use


def _sum(shop, rows, equals, col):
    """Terms are worked out in whole numbers of the smallest unit, so decimals are exact, and rounded once at the end."""
    n = len(rows["ids"])
    terms, null, exact, digits = [], np.zeros(n, bool), col["fam"] in ("dec", "int"), col["digits"]
    for term in equals:
        sign, whole_, real, unit = 1, np.ones(n, np.int64), np.ones(n), 0
        for f in term:
            if f == "*":
                continue
            if f == "-":
                sign = -1
            elif isinstance(f, (int, float)):
                part = Fraction(str(f))
                places_ = next((k for k in range(10) if (part * 10 ** k).denominator == 1), None)
                real = real * float(f)
                if places_ is None:
                    exact = False
                else:
                    whole_, unit = whole_ * int(part * 10 ** places_), unit + places_
            else:
                table, name = ref(rows["t"], f)
                data, no = look(shop, rows, f, value)
                other = shop["tables"][table]["cols"][name]
                null = null | no
                exact = exact and other["fam"] in ("dec", "int", "bool") and data.dtype != float
                real = real * (data / 10.0 ** other["digits"])
                if exact:
                    whole_, unit = whole_ * data.astype(np.int64), unit + other["digits"]
        terms.append((sign, whole_, real, unit))
        digits = max(digits, unit)
    total = sum(sign * real for sign, _, real, _ in terms)
    if col["fam"] == "float":
        decimals = (col.get("numbers") or {}).get("decimals")
        return np.round(total, decimals) if decimals is not None and decimals < 10 else total, null
    rough = _whole(total * 10.0 ** col["digits"])
    if not exact or digits > 18:
        return rough, null
    # each row for itself: whether another row is too large for 64 bits must not change this one
    fits = np.logical_and.reduce([np.abs(real) * 10.0 ** digits < 1e18 for _, _, real, _ in terms])
    total = sum(sign * np.where(fits, whole_, 0) * 10 ** (digits - unit) for sign, whole_, _, unit in terms)
    return np.where(fits, _shift(total, col["digits"] - digits), rough), null


def _from_total(shop, rows, c, x, up, down):
    """The sum of a product over the rows of another table that belong to the same thing."""
    col, above, inverse = rows["t"]["cols"][c], rows, np.arange(len(rows["ids"]))
    if up:
        above, inverse, *_ = parents(shop, rows, up)
    total, count = np.zeros(len(above["ids"])), np.zeros(len(above["ids"]), np.int64)
    for kids, owner in _children_of(shop, above, down, inverse):
        part, no = np.ones(len(owner)), np.zeros(len(owner), bool)
        for f in x["product"]:
            data, null, _ = _seen(shop, kids, f)
            part, no = part * data, no | null
        np.add.at(total, owner[~no], part[~no])
        np.add.at(count, owner[~no], 1)
    data, lost = _pull((_numbers(col, total + 1e-9 * np.sign(total)), count == 0), inverse)
    return data, np.zeros(len(lost), bool), ~lost


def _children_of(shop, above, down, inverse):
    """Children of those parents only that somebody asks for."""
    asked = np.unique(inverse[inverse >= 0])
    if len(asked) == len(above["ids"]):
        yield from children(shop, above, down)
        return
    for kids, owner in children(shop, rowset(above["t"], above["ids"][asked]), down):
        yield kids, asked[owner]


def _split(shop, rows, c, link, some, whole_):
    """The children of one row share its number: equal parts, the last one takes what rounding leaves. Where they add up to 0, the last one takes all back."""
    col = rows["t"]["cols"][c]
    up, inverse, place, _ = parents(shop, rows, link)
    if not len(up["ids"]):
        return _drawn(shop, rows, c)[0], np.zeros(len(inverse), bool), np.zeros(len(inverse), bool)
    data, null = value(shop, up, whole_)
    many = _family(link, up["ids"])[1][inverse]
    unit = shop["tables"][link["parent"]]["cols"][whole_]
    data, none = _pull((_turn(data, unit, col), null), inverse)
    back = np.zeros(len(inverse), bool)
    for x in some:
        if not x["parent"]:
            back |= look(shop, rows, [link["parent"], x["when"]], places) == x["at"]
    last, parts = place == many - 1, np.maximum(many - back, 1)
    each = np.round(data / parts, 2 if col["fam"] == "float" else 0).astype(data.dtype)
    out = np.where(place == parts - 1, data - (parts - 1) * each, each)
    out = np.where(back & last, np.where(many > 1, -data, 0), out)
    return out, np.zeros(len(none), bool), ~none


def _cased(shop, rows, c, data, null):
    """The first case whose conditions hold decides. A value that stands only in the cases is drawn again elsewhere."""
    t, col, n = rows["t"], rows["t"]["cols"][c], len(rows["ids"])
    cat, x, todo = c in t["cats"], t["cases"][c], np.ones(n, bool)
    place = rows["memo"]["place", c].copy() if cat else None
    data, null = data if cat else data.copy(), null.copy()
    where = lambda e: _place_of(t, {"column": c, "is": e.get("is"), "place": e.get("place")})
    for i, e in enumerate(x["cases"]):
        mine = todo.copy()
        for k in e["when"]:
            if "at" in k:
                mine &= look(shop, rows, k["column"], places) == k["at"]
            else:
                seen, no, by = _seen(shop, rows, k["column"])
                mine &= _beyond(seen, k) & ~no
        todo &= ~mine
        mine &= shop["clean"] | (chance(shop, rows, c, "case", i) < e["share"])
        if cat:
            place[mine], null[mine] = where(e), False
        elif e.get("equals"):
            got, no = _sum(shop, rows, e["equals"], col)
            data[mine], null[mine] = got[mine], no[mine]
        else:
            data[mine], null[mine] = number_of(e["is"], col["fam"], col["digits"]), False
    shares = (x["rest"] or {}).get("shares") or []
    if cat:
        there = {where(s): s["share"] for s in shares}
        if there and sum(there.values()) > 0.99:
            bad = np.flatnonzero(todo & ~np.isin(place, list(there)))
            total = np.cumsum(list(there.values()))
            place[bad] = np.array(list(there))[np.searchsorted(total[:-1] / total[-1], uniform(rows["ids"][bad], key(shop["seed"], t["name"], c, "rest")))]
        rows["memo"]["place", c] = place
        return _render(t, c, place), null
    if shares and c not in t["leans"] and all(s.get("is") is not None for s in shares) and sum(s["share"] for s in shares) > 0.99:
        total = np.cumsum([s["share"] for s in shares])    # few values: outside the cases they have shares of their own, unless another column already leads them
        given = np.array([number_of(s["is"], col["fam"], col["digits"]) for s in shares], data.dtype)
        rest = np.flatnonzero(todo & ~null)
        data[rest] = given[np.searchsorted(total[:-1] / total[-1], uniform(rows["ids"][rest], key(shop["seed"], t["name"], c, "rest")))]
        return data, null
    gone = [number_of(e["is"], col["fam"], col["digits"]) for e in x["cases"] if e.get("is") is not None and not any(s.get("is") == e["is"] for s in shares)] if x["rest"] else []
    for again in range(150 if gone else 0):
        bad = np.flatnonzero(todo & np.isin(data, gone))
        if not len(bad):
            break
        data[bad] = _numbers(col, _line(shop, t, c)(uniform(rows["ids"][bad], key(shop["seed"], t["name"], c, "again", again))))
    return data, null


def _after(shop, rows, c, x, first):
    t, col = rows["t"], rows["t"]["cols"][c]
    data, null, other = _seen(shop, rows, first)
    u = chance(shop, rows, c, "gap")
    line = curve(x["gap_seconds"]) if x.get("gap_seconds") else (np.array([0.0, 1.0]), np.array([0.0, 86400.0 * 30]))
    fault = (chance(shop, rows, c, "holds") >= x["share"]) & (not shop["clean"])
    by = x.get("gap_by") if x.get("gap_by") and all(_known(shop, t, r) and ref(t, r) in shop["needs"].get((t["name"], c), ()) for r in x["gap_by"]["categories"]) else None
    spots = [look(shop, rows, r, places) for r in by["categories"]] if by else []
    groups = [(np.logical_and.reduce([s == at_ for s, at_ in zip(spots, g["at"])]), curve(g)) for g in by["groups"]] if by else []
    low, late = np.full(len(null), -np.inf), np.full(len(null), -np.inf)
    for more in t["before"].get(("after", c), []):
        when_ = more[1] if isinstance(more[1], dict) else None
        other_, no, _ = _seen(shop, rows, more[0] if when_ else more)
        if when_:                                         # only for one category, and then up to a week later
            no = no | (look(shop, rows, when_["when"], places) != when_["at"])
            other_ = other_ + chance(shop, rows, c, "later") * 7 * DAY
        low = np.maximum(low, np.where(no | fault, -np.inf, other_))
        late = late if when_ else np.maximum(late, np.where(no, -np.inf, other_))
    alone = null & (late > -np.inf)                       # the nearest time is empty: the gap begins at another one that lies before it
    data, null = np.where(alone, late, data), null & ~alone
    if span := x.get("span"):                             # delivery_days is there first, the day of the delivery follows from it
        days, lost, _ = _seen(shop, rows, span["column"])
        size = {"second": 1, "minute": 60, "hour": 3600, "day": 86400}[span["unit"]]
        begin, end = (data + np.maximum(days + part, 0) * size * 1e6 for part in {"floor": (0, 1), "round": (-0.5, 0.5)}.get(span["way"], (0, 0)))

    way = -1 if x.get("back") else 1

    def moment(u, part):
        """The time after a usual gap, or before it; part: some of the rows."""
        gap = np.interp(u, *line)
        for mine, own in groups:
            gap = np.where(mine[part], np.interp(u, *own), gap)
        gap = way * np.where(fault[part], -np.abs(np.where(gap == 0, 86400, gap)), np.maximum(gap, 1 if x["op"] == "<" else 0))
        if x.get("grain") != "day":
            return np.maximum(data[part] + gap * 1e6, low[part])
        when = (np.floor(data[part] / DAY) + np.round(gap / 86400)) * DAY          # days between a date and a time: the time of the day is drawn
        if col["fam"] == "stamp":
            hours = np.array((col.get("times") or {}).get("hour") or [1] * 24, float)
            edge = np.append(0, np.cumsum(hours if hours.sum() else 1 + hours)) / (hours.sum() or 24)
            when = when + np.minimum(np.interp(uniform(rows["ids"][part], key(shop["seed"], t["name"], c, "hour")), edge, np.arange(25) * DAY / 24), DAY - 1)
            when = np.where(fault[part], when, (np.minimum if way < 0 else np.maximum)(when, data[part]))
        return np.maximum(when, low[part])

    when = moment(u, slice(None))
    if span:
        if span["way"] == "calendar":
            begin = np.floor(data / DAY) * DAY + days * DAY
            hours = np.array((col.get("times") or {}).get("hour") or [1] * 24, float)
            edge = np.append(0, np.cumsum(hours if hours.sum() else 1 + hours)) / (hours.sum() or 24)
            exact = np.maximum(begin + np.minimum(np.interp(u, edge, np.arange(25) * DAY / 24), DAY - 1), data)
        else:                                             # one of the moments the column can hold that give exactly this number
            unit = DAY if col["fam"] == "date" else GRAINS.get((col.get("times") or {}).get("grain"), 1)
            first_ = np.ceil(begin / unit)
            many = np.ceil(end / unit) - first_
            exact = np.where(many > 0, first_ + np.floor(u * many), np.round(begin / unit)) * unit
        when = np.where(lost | fault, when, exact)
        return _numbers(col, when), np.zeros(len(null), bool), ~null
    facts = col.get("times") or {}
    never = [np.array(facts.get(part) or [1] * size, float) == 0 for part, size in (("weekday", 7), ("hour", 24))]
    if never[0].any() or never[1].any():                  # never on a Sunday, never at night: another gap, at last a later time
        for again in range(60 if not never[0].all() and not never[1].all() else 0):
            day = never[0][((when // DAY + 3) % 7).astype(int)]
            bad = np.flatnonzero(day | never[1][((when // (DAY / 24)) % 24).astype(int)])
            if not len(bad):
                break
            when[bad] = moment(uniform(rows["ids"][bad], key(shop["seed"], t["name"], c, "again", again)), bad) if again < 20 else when[bad] + way * np.where(day[bad], DAY, DAY / 24)
    if other["fam"] == "stamp" and col["fam"] == "date" and x["op"] == "<=" and way > 0:
        when = np.maximum(when, np.floor(data / DAY) * DAY) if shop["clean"] else when
    return _numbers(col, when), np.zeros(len(null), bool), ~null


def _span(shop, rows, c, x):
    """A number that is the time between two others."""
    a, no, _ = _seen(shop, rows, x["first"])
    b, none, _ = _seen(shop, rows, x["then"])
    size = {"second": 1, "minute": 60, "hour": 3600, "day": 86400}[x["unit"]]
    if x["way"] == "calendar":
        out = np.floor(b / DAY) - np.floor(a / DAY)
    else:
        out = (b - a) / 1e6 / size
        out = np.floor(out + 0.5) if x["way"] == "round" else np.floor(out) if x["way"] == "floor" else out
    return _numbers(rows["t"]["cols"][c], out), np.zeros(len(no), bool), ~(no | none)


def _ratio(shop, rows, c, x, other, up):
    """A number that never passes another. When their ratio is narrow it is the usual part of the other (up: a multiple of
    it), else the drawn one, as long as it fits below."""
    col = rows["t"]["cols"][c]
    data, null, _ = _seen(shop, rows, other)
    p, v = curve(x["ratio"])
    u = chance(shop, rows, c, "ratio")
    if (c, "side") in rows["t"]["leans"]:                 # a category says on which side of a value the number lies
        low, high = _allowed(shop, rows, c)
        with np.errstate(all="ignore"):
            edges = [np.where(data > 0, _below(edge / data, p, v), end) for edge, end in ((low, 0.0), (high, 1.0))]
        u = edges[0] + u * np.maximum(edges[1] - edges[0], 0)
    part = np.interp(u, p, v)
    unit = 10.0 ** ((col.get("numbers") or {}).get("decimals") or 0)
    if up:
        out = data / np.maximum(part, 1e-9)
    elif _width(x["ratio"]) < 5:
        out = np.clip(part * data, np.minimum(np.ceil(data * v[0] * unit - 1e-6) / unit, data * v[-1]), np.maximum(data * v[-1], data * v[0]))
        out = np.where((data * v[-1] > 0) & (part >= v[-1]), np.floor(data * v[-1] * unit + 1e-6) / unit, out)
    else:
        own = _drawn(shop, rows, c)[0] / 10.0 ** col["digits"]
        out = np.where(own > data * v[-1], np.floor(part * data * unit + 1e-6) / unit, own)
    return _numbers(col, out), np.zeros(len(null), bool), ~null


def _below(value, p, x):
    """Share of a curve below a value."""
    known, first = np.unique(x, return_index=True)
    return np.interp(value, known, p[first], left=0.0, right=1.0)


def _allowed(shop, rows, c):
    """From limits such as `kind is refund when amount < 0`: the range each row leaves to the amount."""
    t, n = rows["t"], len(rows["ids"])
    low, high = np.full(n, -np.inf), np.full(n, np.inf)
    small = 0.5 / 10 ** ((t["cols"][c].get("numbers") or {}).get("decimals") or 0)
    found = []
    for x in t["leans"][c, "side"]:
        at_, here, there = places(shop, rows, x["column"]), x["share"], x["else"] if x.get("else") is not None else x["share"]
        rows_, others = x["rows"], x.get("rows_else") or max(t["is"]["rows"] - x["rows"], 1)
        # the limit says how many experts there are from 5000 on and below; turned round: how many of the experts, and of the others, are from 5000 on
        turned = [a * rows_ / max(a * rows_ + b * others, 1e-12) for a, b in ((here, there), (1 - here, 1 - there))]
        part = np.where(at_ == x["place"], *turned)
        inside = chance(shop, rows, c, "side", str(x["column"])) < part
        below = inside if x["op"] in ("<", "<=") else ~inside
        found.append((at_ >= 0, below, (part > 0) & (part < 1), float(x["value"])))
    for loose in (False, True):                           # rules without exception first, then shares, as far as they leave room
        for known, below, open_, edge in found:
            a, b = np.where(below, low, np.maximum(low, edge)), np.where(below, np.minimum(high, edge - small), high)
            use = known & (open_ == loose) & (~open_ | (a < b))
            low, high = np.where(use, a, low), np.where(use, b, high)
    return low, high


def _running(shop, rows, c, x, link):
    """The change only; _table adds up. Whoever asks for the total of single rows gets the change of these rows."""
    data, null = value(shop, rows, x["adds"])
    t = rows["t"]
    state = parents(shop, rows, link)[3]
    return _turn(data, t["cols"][x["adds"]], t["cols"][c]), np.zeros(len(null), bool), ~null & (state != 2)


HOW = {"children": _from_children, "parent": _from_parent, "same": _from_same, "sum": _from_sum, "after": _after, "ratio": _ratio, "running": _running,
       "total": _from_total, "split": _split, "span": _span}


def _fixed(shop, rows, c, data, rules):
    """Rules: a fixed value for a category or beyond a limit, and values that never stand on one side."""
    t, col, n = rows["t"], rows["t"]["cols"][c], len(rows["ids"])
    if isinstance(data, pa.Array) or col["fam"] == "bool":
        return data
    sure, never, rest = [], [], []
    for what, x in rules:
        fixed = number_of(x["is"], col["fam"], col["digits"])
        if what == "rules":
            at_ = look(shop, rows, x["when"], places)
            side, other, turned = at_ == x["at"], (at_ != x["at"]) & (at_ >= 0), None
        else:
            seen, null, by = _seen(shop, rows, x["when"])
            side = _beyond(seen, x) & ~null
            other, turned = ~side & ~null, x.get("else")
        if x["share"] >= 0.9:
            sure.append((side, fixed, x["share"], len(sure)))
        if x["share"] <= 0.001:
            never.append((side, fixed))
        if turned is not None and turned <= 0.001:
            never.append((other, fixed))
        elif turned is not None and turned >= 0.99:
            sure.append((other, fixed, turned, len(sure)))
        elif turned is not None and x["share"] >= 0.99 and not any(f == fixed for _, f, _ in rest):
            rest.append((other, fixed, turned))
        elif what == "rules" and x["share"] >= 0.99 and isinstance(x["when"], str) and x["at"] < len(t["cols"][x["when"]]["list"]):
            never += _only_there(shop, rows, c, x, fixed, other)
    hit = np.zeros(n, bool)
    for side, fixed, *_ in sure:
        hit |= side
    out = data.copy()
    for k, (other, fixed, wish) in enumerate(rest):       # the share on the other side, beyond the rows that a rule fixes there
        name = ("rest", t["name"], c, k)
        if name not in shop["cache"]:
            if rows is not pilot(shop, t) and ("rest now", t["name"], c) not in shop["cache"]:
                shop["cache"]["rest now", t["name"], c] = True
                _value(shop, rowset(t, pilot(shop, t)["ids"]), c)
                del shop["cache"]["rest now", t["name"], c]
            else:
                there = np.logical_or.reduce([side & (f == fixed) for side, f, *_ in sure]) & other
                done = there.sum() / max(other.sum(), 1)
                shop["cache"][name] = max(0.0, (wish - done) / max(1 - done, 1e-9)) if wish - done > 0.01 else 0.0
        chosen = chance(shop, rows, c, "rest", k) < shop["cache"].get(name, wish)
        out = np.where(other & chosen & ~hit, fixed, out)
        never.append((other & ~chosen & ~hit, fixed))
    if never:
        todo = np.arange(n)
        for again in range(150):
            bad = np.logical_or.reduce([mask[todo] & (out[todo] == fixed) for mask, fixed in never])
            todo = todo[bad]
            if not len(todo):
                break
            out[todo] = _numbers(col, _line(shop, t, c)(uniform(rows["ids"][todo], key(shop["seed"], t["name"], c, "again", again))))
    for side, fixed, part, k in sure:
        out = np.where(side & (shop["clean"] | (chance(shop, rows, c, "rule", k) < part)), fixed, out)
    return out


def _only_there(shop, rows, c, x, fixed, other):
    """A fixed value that is found in a group about as often as the category that fixes it: elsewhere in the group it does not occur."""
    t, col = rows["t"], rows["t"]["cols"][c]
    part = t["cols"][x["when"]]["list"][x["at"]][1]
    lean = next((x for what, x in t["leans"].get(c, []) if what == "groups"), None)
    if not lean:
        return []
    out, at_ = [], look(shop, rows, lean["category"], places)
    grid = (np.arange(1000) + 0.5) / 1000
    for g in lean["groups"]:
        mass = (_numbers(col, _line(shop, t, c, g)(grid)) == fixed).mean()
        if 0 < mass < 1.6 * part:
            out.append((other & (at_ == g["at"]), fixed))
    return out


def _nulls(shop, rows, c, already):
    """Nulls beyond those that came with the values."""
    t, col, n = rows["t"], rows["t"]["cols"][c], len(already)
    leans = (t.get("leans") or {}).get((c, None), [])
    wish = col["nulls"] + (col["empty"] if shop["clean"] and c not in t["cats"] else 0)
    link = t["link_of"].get(c)
    if wish <= 0 or not n or link and link["parent"] and not leans:
        return np.zeros(n, bool)
    if wish >= 1:
        return np.ones(n, bool)
    name = ("nulls", t["name"], c)
    if name not in shop["cache"]:
        if ("trying", name) in shop["cache"]:
            return np.zeros(n, bool)                      # this is the pilot itself
        shop["cache"]["trying", name] = True
        test = rowset(t, pilot(shop, t)["ids"])
        test["memo"] = {k: v for k, v in pilot(shop, t)["memo"].items() if k[0] in ("up", "value", "place", "given", "places")}
        had = _value(shop, test, c)[1]
        del shop["cache"]["trying", name]
        real = [(w, x) for w, x in leans if w == "null"]
        for w, x in leans:                                # filled wherever a child repeats the value
            if w == "filled":
                _, count = _family(x["link"], np.arange(min(PILOT, t["n"])))
                real.append(("child", {"link": x["link"], "none": min(1, wish / max((count == 0).mean(), 1e-9))}))
        if real:
            shop["cache"][name] = real, _fit_nulls(shop, t, c, real, wish, had)
        else:
            shop["cache"][name] = None, max(0.0, (wish - had.mean()) / max(1 - had.mean(), 1e-9))
    leans, model = shop["cache"][name]
    leader, together = t["null_with"].get(c, (c, 1.0))
    u = chance(shop, rows, leader, "null")
    if together < 1:
        u = np.where(chance(shop, rows, c, "alone") < together, u, chance(shop, rows, c, "null alone"))
    if leans is None:
        return ~already & (u < model)
    weight, factors = model
    p = _odds(weight, [_bins(shop, rows, w, x)[0] for w, x in leans], factors)
    return ~already & (u < p[:, 1])


def _fit_nulls(shop, t, c, leans, wish, had):
    return _fit(shop, t, leans, np.array([1 - wish, wish]), had)


# --- fitting the rank correlation ---

def _fit_ranks(shop, t):
    """Categories and roundings also move correlations: three times drawn, measured and put right."""
    if len(t["ranks"]) < 2 or t["n"] < 200:
        return
    for _ in range(3):
        rows = pilot(shop, t)
        got = [value(shop, rows, c) for c in t["ranks"]]
        ranks = [np.where(null, np.nan, _ranked(data, null)) for data, null in got]
        now = np.eye(len(got))
        for i in range(len(got)):
            for j in range(i):
                both = ~np.isnan(ranks[i]) & ~np.isnan(ranks[j])
                a, b = ranks[i][both], ranks[j][both]
                now[i, j] = now[j, i] = np.corrcoef(a, b)[0, 1] if len(a) > 50 and a.std() and b.std() else t["target"][i, j]
        off = t["target"] - now
        if np.abs(off).max() < 0.02:
            break
        _solve(t, np.clip(t["normal"] + 0.9 * off, -0.999, 0.999))
        _forget(shop, t)


def _forget(shop, t):
    """Drops what was worked out with the old weights of a table: all that needs one of its drawn numbers."""
    needs, old = shop["needs"], {(t["name"], c) for c in t["ranks"] if c not in t["lean"]}
    while more := {a for a, others in needs.items() if a not in old and others & old}:
        old |= more
    for name in list(shop["cache"]):
        if name[0] in ("fit", "nulls", "rest") and name[1:3] in old:
            del shop["cache"][name]
        elif name[0] in ("whole", "pilot"):
            memo = shop["cache"][name]["memo"]
            for use, c, *_ in [k for k in memo if k[0] != "up" and (name[1], k[1]) in old]:
                memo.pop((use, c), None)
            for k in [k for k in memo if k[0] == "up"]:   # rows of parents carry their own memory
                del memo[k]


def _ranked(data, null):
    out = np.zeros(len(data))
    _, back, count = np.unique(data[~null], return_inverse=True, return_counts=True)
    ends = np.cumsum(count)
    out[~null] = (ends - (count - 1) / 2)[back]
    return out


# --- faults ---

def _spelling(col):
    """Shares of wrong case and of spaces outside that are not in the list of values already: (upper, space, together)."""
    text = col.get("text") or {}
    if not text or not col.get("other_spelling", text.get("other_spelling")):
        return 0.0, 0.0, 0.0
    listed = [(v, s) for v, s in col["list"] if isinstance(v, str)]
    case = text.get("case") or {}
    filled = sum(case.values()) or 1
    main = max(case, key=case.get) if case else "title"
    odd = {k: case.get(k, 0) - sum(s for v, s in listed if v != v.strip().title() and v == (v.upper() if k == "upper" else v.lower())) for k in ("upper", "lower")}
    upper = max(0.0, odd["upper"]) if main != "upper" and case.get("upper", 0) < 0.2 * filled else 0.0
    if main == "upper" and case.get("lower", 0) < 0.2 * filled:
        upper = -max(0.0, odd["lower"])                   # below 0: written in small letters
    space = max(0.0, (text.get("spaces") or {}).get("end", 0) - sum(s for v, s in listed if v != v.rstrip()))
    room = text["other_spelling"] - sum(s for i, (v, s) in enumerate(listed) if any(v.strip().lower() == w.strip().lower() for w, _ in listed[:i]))
    upper = math.copysign(min(abs(upper), max(room, 0)), upper)
    return upper, min(space, max(room, 0)), min(max(room, 0), abs(upper) + space)


def _final(shop, rows, c):
    """Values with their faults, as an Arrow array of the type of the source."""
    t, col = rows["t"], rows["t"]["cols"][c]
    data, null = value(shop, rows, c)
    if col["fam"] == "other":
        length = (col.get("text") or {}).get("length")
        return _json(at(chance(shop, rows, c, "length"), curve(length)) if length else np.zeros(len(null)), null) if pa.types.is_string(col["arrow"]) else to_arrow(data, null, col)
    if not shop["clean"]:
        odd = (col.get("times") or {}).get("odd") or []
        if not odd and col.get("odd_share") and col["fam"] in ("date", "stamp"):
            odd = [["1900-01-01", col["odd_share"]]]      # a closed profile keeps only the share of the stand-ins
        if odd and c != t["clock"]:
            u, so_far, data = chance(shop, rows, c, "odd"), 0.0, data.copy()
            for v, part in odd:
                part = part / max(1 - col["nulls"], 1e-9)
                data[(u >= so_far) & (u < so_far + part)] = number_of(v, col["fam"])
                so_far += part
        broken = (col.get("numbers") or {}).get("not_finite") or 0
        if broken and col["fam"] == "float":
            data = np.where(chance(shop, rows, c, "fault") < broken, np.nan, data)
    if col.get("read_as"):
        data = _written(shop, data, col)
    if not shop["clean"]:
        u = chance(shop, rows, c, "fault")
        linked = c in t["link_of"] and t["link_of"][c]["parent"] or c in t["joins"]        # a fault there would break joins
        if isinstance(data, pa.Array) and col.get("text") and not (linked and col["kind"] != "mail"):
            text = col["text"]
            upper, space, _ = _spelling(col) if c in t["cats"] else (0, (text.get("spaces") or {}).get("end", 0), 0)
            if c not in t["cats"] and col["kind"] in ("person", "mail", "address"):
                case = text.get("case") or {}
                upper = case.get("upper", 0) if case.get("upper", 0) < 0.3 else 0
            if upper:
                data = _either(u < abs(upper), pc.utf8_upper(data) if upper > 0 else pc.utf8_lower(data), data)
            if space:
                data = _either((u >= abs(upper)) & (u < abs(upper) + space), pc.binary_join_element_wise(data, " ", ""), data)
            front = 0 if c in t["cats"] else (text.get("spaces") or {}).get("start", 0)
            if front:
                data = _either(u > 1 - front, pc.binary_join_element_wise(" ", data, ""), data)
        if col["empty"] and isinstance(data, pa.Array) and not linked:
            data = _either(chance(shop, rows, c, "empty") < col["empty"] / max(1 - col["nulls"], 1e-9), pa.array([""] * len(null), pa.string()), data)
        lost = 1 - (col.get("read_as") or {}).get("share", 1)
        if lost > 0 and isinstance(data, pa.Array) and pa.types.is_string(data.type) and not linked:       # neither number nor date, as in the source
            data = _either(chance(shop, rows, c, "unreadable") < lost, pa.array(["n/a"] * len(null), pa.string()), data)
    return to_arrow(data, null, col)


def _json(lengths, null):
    """Empty JSON, filled with spaces up to the usual length."""
    return pa.array([None if no else "{}".ljust(n) for n, no in zip(np.minimum(np.round(lengths), 1_000_000).astype(int).tolist(), null.tolist())], pa.string())


def _written(shop, data, col):
    """Numbers and dates as the text, or the whole number, that the source keeps them in."""
    if "con" not in shop:
        shop["con"] = duckdb.connect(config={"enable_external_access": False, "threads": 1})
        shop["con"].execute("SET TimeZone = 'UTC'")
    kind = {"dec": pa.decimal128(38, col["digits"]), "date": pa.date32(), "stamp": pa.timestamp("us")}.get(col["fam"], pa.float64())
    shop["con"].register("made_", pa.table({"x": to_arrow(data, np.zeros(len(data), bool), {"fam": col["fam"], "digits": col["digits"], "arrow": kind})}))
    out = shop["con"].sql(f"SELECT {sources.write_sql('x', col)} AS x FROM made_").to_arrow_table()["x"].combine_chunks()
    shop["con"].unregister("made_")
    return out.cast(col["arrow"])


def to_arrow(data, null, col):
    kind, n = col["arrow"], len(null)
    if col["fam"] == "other":
        blank = [] if pa.types.is_list(kind) or pa.types.is_map(kind) else {} if pa.types.is_struct(kind) else b"\0" if pa.types.is_binary(kind) else "{}" if pa.types.is_string(kind) else None
        if pa.types.is_fixed_size_list(kind):
            blank = [None] * kind.list_size
        if pa.types.is_interval(kind):
            blank = pa.scalar((0, 1, 0), kind)
        two = pa.array([blank, None], kind)
        return two.take(pa.array(null.astype(np.int64)))
    if isinstance(data, pa.Array):
        out = pc.if_else(pa.array(null), pa.scalar(None, data.type), data)
        return out.cast(kind) if out.type != kind else out
    if pa.types.is_decimal(kind):
        most = 10 ** (kind.precision - kind.scale + col["digits"]) - 1
        if data.dtype == float:                           # beyond 18 digits: exact only to what a float holds
            from decimal import Decimal
            return pa.array([None if no else Decimal(max(-most, min(most, int(v)))).scaleb(-col["digits"]) for v, no in zip(data.tolist(), null.tolist())], kind)
        data = np.clip(data, -most, most) if most < 9e18 else data
        raw = np.stack([data, data >> 63], 1)
        out = pa.Decimal128Array.from_buffers(pa.decimal128(38, col["digits"]), n, [pa.array(~null).buffers()[1], pa.py_buffer(raw.tobytes())])
        return out.cast(kind)
    if col["fam"] == "bool":
        return pa.array(data.astype(bool), kind, mask=null)
    if col["fam"] == "date":
        return pa.array(np.clip(data, -2 ** 31 + 2, 2 ** 31 - 2).astype(np.int32), pa.int32(), mask=null).cast(kind)
    if col["fam"] in ("stamp", "time"):
        data = data.astype(np.int64)
        unit = {"s": 1_000_000, "ms": 1000}.get(kind.unit, 1)
        data = data // unit if unit > 1 else data * 1000 if kind.unit == "ns" else data
        return pa.array(data, pa.int64(), mask=null).cast(kind)
    if pa.types.is_integer(kind):
        low, high = (0, 2 ** kind.bit_width - 1) if pa.types.is_unsigned_integer(kind) else (-2 ** (kind.bit_width - 1), 2 ** (kind.bit_width - 1) - 1)
        return pa.array(np.clip(data, max(low, -2 ** 63), min(high, 2 ** 63 - 1024)).astype(np.int64), pa.int64(), mask=null).cast(kind)
    return pa.array(data.astype(float), pa.float64(), mask=null).cast(kind)


# --- out ---

def schema(cols):
    return pa.schema([pa.field(c, x["arrow"], metadata={"duckdb": x["duck"]}) for c, x in cols.items()])


def _table(shop, t):
    t = shop["tables"][t]
    shape, n = schema(t["cols"]), t["n"]
    if not n:
        yield t["name"], shape.empty_table().to_batches()[0] if shape.empty_table().to_batches() else pa.record_batch([pa.array([], f.type) for f in shape], schema=shape)
        return
    long = sum(np.interp(0.5, *np.array(c["text"]["length"]["quantiles"], float).T) for c in t["cols"].values() if (c.get("text") or {}).get("length"))
    size = int(max(64, min(BATCH, 200_000_000 / (100 * max(len(t["cols"]), 1) + 4 * long))))
    running = {c: (how[1], how[2], {}) for c, how in t["how"].items() if how[0] == "running"}
    double = key(shop["seed"], t["name"], "double") >> 1
    for ids in _in_order(t, size):
        rows = rowset(t, ids)
        for c, (x, link, totals) in running.items():
            _add_up(shop, rows, c, x, link, totals)
        done = []
        for c, col in t["cols"].items():
            try:
                done.append(_final(shop, rows, c))
            except (pa.ArrowException, OverflowError, duckdb.Error) as e:
                raise MakeError(f"{t['name']}.{c} ({col['type']}) cannot be made: {type(e).__name__}. Leave the column out of the profile, or report it.") from e
        batch = pa.record_batch(done, schema=shape)
        if t["doubles"]:
            again = shuffle(ids, n, double) < t["doubles"]
            batch = batch.take(pa.array(np.sort(np.append(np.arange(len(ids)), np.flatnonzero(again)))))
        yield t["name"], batch


def _in_order(t, size):
    link, n = t["together"], t["n"]
    if not link:
        yield from (np.arange(a, min(a + size, n)) for a in range(0, n, size))
        return
    each = max(1, int(size * link["parents"] / max(link["filled"], 1)))
    for a in range(0, link["parents"], each):             # the lines of the first order, of the second …
        first, count = _family(link, np.arange(a, min(a + each, link["parents"])))
        ends = np.cumsum(count)
        for b in range(0, int(ends[-1]), 2 * size):
            k = np.arange(b, min(b + 2 * size, int(ends[-1])))
            owner = np.searchsorted(ends, k, side="right")
            yield first[owner] + k - (ends[owner] - count[owner])
    yield from (np.arange(a, min(a + size, n)) for a in range(link["filled"], n, size))


def _add_up(shop, rows, c, x, link, totals):
    """Running totals: the only thing that is kept while a table is written, one number for each owner."""
    t = rows["t"]
    col = t["cols"][c]
    data, null = (v.copy() for v in value(shop, rows, c))
    up, inverse, *_ = parents(shop, rows, link)
    who = inverse if up is None else np.where(inverse >= 0, up["ids"][np.maximum(inverse, 0)] if len(up["ids"]) else 0, -1)
    good = np.flatnonzero((who >= 0) & ~null)
    if not totals:
        totals["at"] = np.zeros(link["parents"], data.dtype)
        if x.get("starts_at_zero") is False and _spread(col):
            totals["at"] = _numbers(col, _line(shop, t, c)(uniform(np.arange(link["parents"]), key(shop["seed"], t["name"], c, "opening")))).astype(data.dtype)
    order = good[np.argsort(who[good], kind="stable")]
    owner, change = who[order], data[order]
    if len(order):
        total = np.cumsum(change)
        begins = np.flatnonzero(np.append(True, owner[1:] != owner[:-1]))
        before = np.repeat(total[begins] - change[begins], np.diff(np.append(begins, len(owner))))
        data[order] = total - before + totals["at"][owner]
        ends = np.append(begins[1:], len(owner)) - 1
        totals["at"][owner[ends]] = data[order[ends]]
    rows["memo"]["value", c] = data, null


def write(batches, out, format="parquet"):
    """Writes the tables of make or anonymize; gives {table: rows}. duckdb: one file with all tables. All tables or none."""
    out = Path(out)
    if format not in ("parquet", "csv", "json", "duckdb"):
        raise MakeError(f"Unknown format {format}. Known: parquet, csv, json, duckdb.")
    file = out if out.suffix == ".duckdb" else out / "tables.duckdb"
    (file.parent if format == "duckdb" else out).mkdir(parents=True, exist_ok=True)
    if format == "duckdb" and file.exists():
        raise MakeError(f"{file} is there already.")
    rows, batches = {}, iter(batches)
    held, failed = next(batches, None), None
    con = duckdb.connect(str(file) if format == "duckdb" else ":memory:", config={"memory_limit": "500MB", "threads": 2})
    con.execute("SET TimeZone = 'UTC'")
    quote = lambda name: '"' + name.replace('"', '""') + '"'
    while held:
        table, first = held

        def same():
            nonlocal held, failed
            try:
                while held and held[0] == table:
                    yield held[1]
                    held = next(batches, None)
            except Exception as e:                        # DuckDB would only say that its input failed
                failed = e
                raise

        made = pa.RecordBatchReader.from_batches(first.schema, same())
        types = ", ".join(f"{quote(f.name)}::{(f.metadata or {}).get(b'duckdb', b'').decode()} AS {quote(f.name)}" if (f.metadata or {}).get(b"duckdb") else quote(f.name)
                          for f in first.schema)
        rows_ = quote(f"rows of {table}")          # never the name of the table itself
        con.register(rows_[1:-1].replace('""', '"'), made)
        try:
            rows[table] = _write_table(con, out, table, rows_, types, quote, format)
        except Exception:
            con.close()
            for path in [file] if format == "duckdb" else [p for t in [*rows, table] if (p := out / f"{t}.{format}").parent == out]:
                path.unlink(missing_ok=True)
            if failed:
                raise failed from None
            raise
        con.unregister(rows_[1:-1].replace('""', '"'))
    con.close()
    return rows


def _write_table(con, out, table, rows_, types, quote, format):
    if format == "duckdb":
        con.execute(f"CREATE TABLE {quote(table)} AS SELECT {types} FROM {rows_}").fetchall()
        return con.execute(f"SELECT count(*) FROM {quote(table)}").fetchall()[0][0]
    if re.search(r"[/\\\0]", table) or table.startswith("."):
        raise MakeError("The name of a table cannot be the name of a file.")
    target = str(out / f"{table}.{format}").replace("'", "''")
    how = {"parquet": "FORMAT parquet, COMPRESSION zstd", "csv": "FORMAT csv, HEADER", "json": "FORMAT json"}[format]
    return con.execute(f"COPY (SELECT {types} FROM {rows_}) TO '{target}' ({how})").fetchall()[0][0]
