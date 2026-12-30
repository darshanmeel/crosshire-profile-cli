"""Rules inside one table, found from the data: order of dates, sums, one column that gives another,
correlation, categories and numbers, nulls, constants, thresholds. Between tables: links.py.

Every rule goes the same way: a sample of about 50,000 rows proposes, all rows confirm, and only
confirmed figures are written down. Column names never decide, they only break ties.

The parts work on a `frame`: one source (a table, or child rows joined to their parent), its
columns with their facts from profile_table, and the sample as numpy arrays.
"""
import itertools
import re
from datetime import datetime, timedelta

import numpy as np

from .sources import literal, quote, read_sql

P = [0, .001, .01, .05, .1, .2, .3, .4, .5, .6, .7, .8, .9, .95, .99, .999, 1]
SAMPLE = 50_000          # rows that propose
THIN = 2_000_000         # above this many rows, quantiles of big groups come from a part of the rows
PERSONAL = {"person", "mail", "phone", "address", "birth_date", "iban", "bank", "health", "ip"}
NAMES = {"key", "id", "uuid", "code", "url"}       # numbers of these kinds are names, not amounts
NUMBER = re.compile(r"U?(TINY|SMALL|BIG|HUGE)?INT(EGER)?$|DECIMAL|DOUBLE|FLOAT|REAL")
NESTED = re.compile(r"STRUCT|MAP|UNION|BLOB|BIT|GEOMETRY|VARIANT|JSON|.*\]$")
WIDE = 60                # columns in one matrix of correlations
HOLDS = .95              # share from which on something is a rule
number_of_frame = itertools.count()


def between(con, views, tables, options):
    from . import links
    return links.between(con, views, tables, options)


def over_time(con, views, tables, options):
    from . import links
    return links.over_time(con, views, tables, options)


def within(con, view, columns, options):
    least = options.get("least") or 20
    n = con.execute(f"SELECT count(*) FROM {view}").fetchone()[0]
    if n < 5 * least:
        return {}
    source, owned, temp = source_of(con, view, columns, options)
    sample = None
    try:
        f = frame(con, source, n, [column(name, quote(name), as_read(c)) for name, c in columns.items()], least, owned=owned)
        sample = f["sample"]
        return rules_of(f)
    finally:
        for table in (sample, temp):
            if table:
                con.execute(f"DROP TABLE IF EXISTS {table}")


def as_read(c):
    """The facts of a column as if a number or date in a text had its own type."""
    how = c.get("read_as")
    return c | {"type": {"number": "DOUBLE", "date": "DATE", "timestamp": "TIMESTAMP"}[how["as"]], "read_as": None} if how else c


def pick(letter, name, c):
    """A column of a joined table in SQL, read as what it is."""
    return read_sql(name, c).replace(quote(name), f"{letter}.{quote(name)}")


def source_of(con, view, columns, options):
    """(what stands behind FROM, whether it has `owner_`, a table to drop at the end). Texts that hold numbers or dates are read once."""
    source = (options.get("owners") or {}).get(view)
    read = [f"{read_sql(n, c)} AS {quote(n)}" for n, c in columns.items() if c.get("read_as")]
    if not read and (source or view)[0] != "(":
        return source or view, bool(source), None
    temp = f"relations_rows_{next(number_of_frame)}"
    con.execute(f"CREATE TEMP TABLE {temp} AS SELECT * {f'REPLACE ({", ".join(read)})' if read else ''} FROM {source or view}")
    return temp, bool(source), temp


def rules_of(f):
    """All rules of one frame. The order matters: later parts leave out what earlier ones explain."""
    sums = find_sums(f)
    same = find_same(f)
    f["given"] = {(a, b) for a, b, _ in same["pairs"]}        # (from, to): `to` follows from `from`
    out = {"sums": [s for s in sums if "when" not in s], "sums_when": [s for s in sums if "when" in s], "same": same["found"]}
    out["running"] = find_running(f)
    out |= find_orders(f)
    f["gaps"] = [(x["first"], x["then"], (x.get("gap_by") or {}).get("categories", [])) for x in out["order"] if x["gap_seconds"]][:4]
    out["durations"] = find_durations(f)
    out["rank_correlation"] = rank_correlation(f)
    out["categories_numbers"] = categories_numbers(f)
    out["categories_categories"] = categories_categories(f)
    out["categories_times"] = categories_times(f)
    out["nulls_together"] = nulls_together(f)
    out |= find_nulls(f)
    out["rules"] = find_constants(f)
    out["limits"] = find_limits(f)
    # a map of many numbers that a threshold says better
    said = {(x["when"], x["column"]) for x in out["limits"] if x["share"] > .5} if not f.get("joined") else set()
    out["same"] = [x for x in out["same"] if (x["from"], x["to"]) not in said]
    out["follows"] = find_follows(f)
    out["groups"] = find_groups(f)
    out["bands"] = find_bands(f, said)
    out["depends"] = find_hidden(f)
    out["left_out"] = f["left_out"]
    return out


# --- the frame ---

def typed(value, type_):
    return str(value).upper() if isinstance(value, bool) else f"TRY_CAST({literal(value)} AS {type_})"


def column(name, sql, facts, side=0):
    """name: how it is written down; sql: how it is called in the source; side: 0 own table or child, 1 parent."""
    type_, kind = facts["type"].upper(), facts["kind"]
    c = {"name": name, "sql": sql, "facts": facts, "side": side, "type": facts["type"], "kind": kind, "sort": "other", "x_sql": None}
    if type_ == "BOOLEAN":
        c["sort"], c["x_sql"] = "flag", f"CAST({sql} AS INTEGER)::DOUBLE"
    elif NUMBER.match(type_) and kind not in NAMES | PERSONAL:
        c["sort"], c["x_sql"] = "number", f"CAST({sql} AS DOUBLE)"
        if type_.startswith(("DOUBLE", "FLOAT", "REAL")):
            c["x_sql"] = f"CASE WHEN isfinite({sql}) THEN {sql}::DOUBLE END"
    elif type_ == "DATE" or type_.startswith("TIMESTAMP"):
        c["sort"] = "time"
        t = f"CAST({sql} AS TIMESTAMP)"
        odd = [literal(v) + "::TIMESTAMP" for v, _ in (facts.get("times") or {}).get("odd") or []]
        c["x_sql"] = f"CASE WHEN isfinite({t}){f' AND {t} NOT IN ({", ".join(odd)})' if odd else ''} THEN epoch({t}) END"
    elif NESTED.match(type_):
        c["sort"] = "nested"
    c["day"] = type_ == "DATE"
    values = facts.get("values") or []
    c["values"] = [v for v, _ in values]
    c["marks"] = c["values"] or [v for v, _ in (facts.get("numbers") or {}).get("spikes") or []]
    if len(values) < 2 or c["sort"] in ("time", "nested"):
        c["values"] = []
    named = c["sort"] != "number" or kind in ("category", "flag")
    c["category"] = named and kind not in PERSONAL and 2 <= len(c["values"]) <= 50 and sum(s for _, s in values) > .5
    return c


def frame(con, source, n, columns, least, by=None, extra="", owned=False):
    """by: SQL that chooses the sample. The same rows are chosen each time, in the same order."""
    f = {"con": con, "source": source, "n": n, "columns": columns, "least": least, "given": set(), "explained": {}, "owned": owned,
         "scale": lambda *columns: 1, "together": {}, "block": {}, "spread": set(), "gaps": [], "told": [], "left_out": []}
    rows = max(5_000, min(SAMPLE, 3_000_000 // max(1, len(columns))))
    if by is None:
        wide = sorted((c for c in columns if c["sort"] != "nested"), key=lambda c: -(c["facts"].get("distinct") or 0))[:3]
        by = f"hash({', '.join(c['sql'] for c in wide)})" if wide else "random() * 1e9"
    f["by"] = by
    part = n // rows if n > 1.5 * rows else 1
    f["sample"] = f"relations_sample_{next(number_of_frame)}"
    names = ", ".join(dict.fromkeys(c["sql"] for c in columns))
    con.execute(f"CREATE OR REPLACE TEMP TABLE {f['sample']} AS SELECT {names} FROM {source} WHERE {by} % {part} = 0 {extra}" + ("" if "random" in by else f" ORDER BY {by}"))
    got = con.execute(f"SELECT count(*) FROM {f['sample']}").fetchone()[0]
    if part > 1 and not rows / 3 < got < rows * 3:          # few different values: chance chooses
        con.execute(f"CREATE OR REPLACE TEMP TABLE {f['sample']} AS SELECT {names} FROM {source} WHERE random() < {1 / part}")
    load(f)
    return f


def load(f):
    """The sample as arrays: hash (0 = null), number, place in the list (-1 null, -2 not listed)."""
    con = f["con"]
    for start in range(0, len(f["columns"]), 50):
        part = f["columns"][start:start + 50]
        wanted = [f"CASE WHEN {c['sql']} IS NOT NULL THEN {hash_sql(c['sql'])} ELSE 0 END" for c in part]
        wanted += [c["x_sql"] or "NULL::DOUBLE" for c in part]
        got = con.execute(f"SELECT {', '.join(f'{w} AS c{i}' for i, w in enumerate(wanted))} FROM {f['sample']}").fetchnumpy()
        for i, c in enumerate(part):
            c["hash"] = np.ma.filled(got[f"c{i}"], 0)
            c["x"] = np.ma.filled(got[f"c{i + len(part)}"].astype(float), np.nan) if c["x_sql"] else None
            c["null"] = c["hash"] == 0
            c["place"] = places_of(con, c) if c["marks"] else None
            if c["sort"] == "number" and c["marks"]:
                c["place"][np.isnan(c["x"])] = -1            # NaN is no value beside the others
    f["m"] = len(f["columns"][0]["hash"]) if f["columns"] else 0


def hash_sql(x):
    return f"((hash({x}) >> 2) * 2 + 1)::BIGINT"             # odd, so never 0: hash(0) is 0


def places_of(con, c):
    wanted = con.execute(f"SELECT unnest([{', '.join(hash_sql(typed(v, c['type'])) for v in c['marks'])}])").fetchnumpy()
    marks = np.ma.filled(next(iter(wanted.values())), -1)
    order = np.argsort(marks)
    at = np.minimum(np.searchsorted(marks[order], c["hash"]), len(marks) - 1)
    hit = marks[order][at] == c["hash"]
    return np.where(c["null"], -1, np.where(hit, order[at], -2))


def sorted_by(f, *sorts):
    return [c for c in f["columns"] if c["sort"] in sorts]


def crosses(f, *columns):
    """In a joined frame a rule must need both tables; what needs one of them stands in `within`."""
    return not f.get("joined") or len({c["side"] for c in columns}) > 1


def label(c):
    return c["name"] if isinstance(c["name"], str) else ".".join(c["name"])


def say(c, place):
    v = c["marks"][place]
    return str(v).lower() if isinstance(v, bool) else f"{v:.12g}" if isinstance(v, float) else str(v)


def place_sql(c):
    """The place of a category in SQL: null when the value is null, -2 when it is not in the list."""
    whens = " ".join(f"WHEN {c['sql']} = {typed(v, c['type'])} THEN {i}" for i, v in enumerate(c["marks"]))
    return f"CASE WHEN {c['sql']} IS NULL THEN NULL {whens} ELSE -2 END"


def filled_sql(c):
    """Neither null nor NaN or infinite."""
    return f"({c['x_sql'] if c['sort'] == 'number' else c['sql']}) IS NOT NULL"


def is_sql(c, place):
    return f"({c['sql']} = {typed(c['marks'][place], c['type'])})"


def count_all(f, conditions, what="count(*) FILTER (WHERE {0})"):
    """Rows of the whole source for each condition, many in one pass."""
    out = []
    for start in range(0, len(conditions), 80):
        part = conditions[start:start + 80]
        out += f["con"].execute(f"SELECT {', '.join(what.format(c) for c in part)} FROM {f['source']}").fetchone()
    return out


OWNERS = "approx_count_distinct(owner_) + count(*) FILTER (owner_ IS NULL)"       # exact below about ten
OWNERS_WHERE = "approx_count_distinct(owner_) FILTER (WHERE {0}) + count(*) FILTER (WHERE ({0}) AND owner_ IS NULL)"


def name_owners(f, todo, field="owners"):
    """todo: [(entry, condition)]. Adds how many different owners stand behind the rows of each entry."""
    if f["owned"] and todo:
        for (entry, _), k in zip(todo, count_all(f, [c for _, c in todo], OWNERS_WHERE)):
            entry[field] = k


def owner_part(f, row, i):
    return {"owners": row[i]} if f["owned"] else {}


def safe_ends(f, inner, keys, numbers):
    """{group: [ends of each number]}: the few-th lowest and highest owner, each counted with the own lowest or highest value.

    inner: SQL of rows with the columns `keys`, `numbers` and owner_.
    """
    if not f["owned"]:
        return {}
    few = max(3, f["least"] // 4)
    by = "".join(f"{k}, " for k in keys)
    low = ", ".join(f"min({x}) AS low{i}, max({x}) AS high{i}" for i, x in enumerate(numbers))
    rows = f["con"].execute(f"SELECT {by}{', '.join(f'min(low{i}, {few})[{few}], max(high{i}, {few})[{few}]' for i in range(len(numbers)))} FROM "
                            f"(SELECT {by}{low} FROM ({inner}) GROUP BY {by}coalesce(owner_, hash(random()))) {'GROUP BY ALL' if keys else ''}").fetchall()
    return {r[:len(keys)]: [r[len(keys) + 2 * i:len(keys) + 2 * i + 2] for i in range(len(numbers))] for r in rows}


def ends_part(ends, group, i, c=None):
    """`safe_ends` of one group, when enough owners stand behind it."""
    found = ends.get(group)
    return {"safe_ends": [plain(v, c) for v in found[i]]} if found and None not in found[i] else {}


def confirm(f, proposals, least_share=HOLDS):
    """proposals: [(entry, applies, holds)]. Adds share and rows from all rows and keeps what holds."""
    counts = count_all(f, [c for _, applies, holds in proposals for c in (applies, f"({applies}) AND ({holds})")])
    out, kept = [], []
    for i, (entry, applies, fits) in enumerate(proposals):
        rows, good = counts[2 * i], counts[2 * i + 1]
        if rows >= f["least"] and good / rows >= least_share:
            out.append(entry | {"share": good / rows, "rows": rows})
            kept.append((applies, fits))
    name_owners(f, [(entry, applies) for entry, (applies, _) in zip(out, kept)])
    for entry, (applies, fits) in [x for x in zip(out, kept) if .9 <= x[0]["share"] <= .9998][:20]:
        if found := exceptions(f, applies, fits, entry):
            entry["exceptions"] = found
    return out


# --- what the exceptions of a rule have in common ---

def exceptions(f, applies, fits, entry):
    """A rule holds in 97 % of the rows: one or two conditions that pick the other 3 %, or None."""
    got = f["con"].execute(f"SELECT coalesce({applies}, false) AS a, coalesce({fits}, false) AS b FROM {f['sample']}").fetchnumpy()
    use, wrong = np.ma.filled(got["a"], False).astype(bool), ~np.ma.filled(got["b"], False).astype(bool)
    bad, good = np.flatnonzero(use & wrong), np.flatnonzero(use & ~wrong)
    if len(bad) < 10 or not len(good):
        return None
    rng = np.random.default_rng(6)
    rows = np.sort(np.r_[rng.permutation(bad)[:3000], rng.permutation(good)[:6000]])
    named = (entry.get("column"), entry.get("to"), entry.get("then"))
    features = [c for c in f["columns"] if c["name"] not in named and c["sort"] != "nested" and (c["category"] or c["x"] is not None and not c.get("copy"))][:120]
    chosen, found = [], None
    for _ in range(2):
        hit = best_condition(features, rows, wrong[rows])
        if not hit:
            break
        condition, sql, mine = hit
        chosen.append((condition, sql))
        rows = rows[mine]
        where = " AND ".join(s for _, s in chosen)
        inside, broken, all_broken = count_all(f, [f"{applies} AND {where}", f"{applies} AND {where} AND NOT coalesce({fits}, false)", f"{applies} AND NOT coalesce({fits}, false)"])
        if inside < f["least"] or broken < .5 * all_broken:
            break
        if broken >= .9 * inside:
            found = {"when": [c for c, _ in chosen], "share": broken / inside, "rows": inside, "of_all": broken / all_broken}
            name_owners(f, [(found, f"{applies} AND {where}")])
            break
    return found


def best_condition(features, rows, wrong):
    """The place of a category, or the side of a number, that parts wrong rows from right ones best: (condition, sql, rows of it)."""
    best, size = None, 15
    for c in features:
        if c["category"]:
            place = c["place"][rows]
            known, k = place != -1, len(c["marks"])
            n = np.bincount(place[place >= 0], minlength=k)
            g = np.bincount(place[place >= 0], wrong[place >= 0], minlength=k)
            total = np.stack([np.r_[g, wrong[known].sum()], np.r_[n, known.sum()]])
            gain = np.array([split_gain(np.array([[a], [total[0, -1]]]), np.array([[b], [total[1, -1]]]))[0, 0] if b and a * total[1, -1] > b * total[0, -1] else 0 for a, b in total[:, :-1].T])
            at = int(gain.argmax())
            if gain[at] > size:
                best, size = ({"column": c["name"], "at": at}, f"coalesce({is_sql(c, at)}, false)", place == at), gain[at]
        elif c["sort"] in ("number", "time"):
            x = c["x"][rows]
            order = np.argsort(x, kind="stable")
            order = order[~np.isnan(x[order])]
            if len(order) < 20:
                continue
            v, g = x[order], np.cumsum(wrong[order], dtype=float)
            gain = split_gain(g[:, None], np.arange(1., len(v) + 1)[:, None], np.r_[v[1:] > v[:-1], False])[:, 0]
            cut = int(gain.argmax())
            if gain[cut] > size:
                above = g[cut] / (cut + 1) < g[-1] / len(v)
                value = round_cut(c, v[cut], v[cut + 1])
                op = ">=" if above else "<"
                best = ({"column": c["name"], "op": op, "value": shown_cut(c, value)}, f"coalesce(({c['x_sql']}) {op} {value!r}::DOUBLE, false)", x >= value if above else x < value)
                size = gain[cut]
    return best


def round_cut(c, low, high):
    """A round limit between two neighbours: low < limit <= high."""
    if c["sort"] != "time":
        return float(roundest(low, high))
    day = np.floor(high / 86400) * 86400
    return float(day if day > low else high)


def shown_cut(c, value):
    return plain(value, c) if c["sort"] == "time" else int(value) if value == int(value) else value


def plain(x, c=None, day=False):
    """A figure as it stands in JSON: ISO text for times, whole numbers without a point."""
    if x is None:
        return None
    if c and c["sort"] == "time":
        t = datetime(1970, 1, 1) + timedelta(seconds=round(x, 6))
        return t.date().isoformat() if c["day"] or day else t.isoformat()
    whole = c and "INT" in c["type"].upper()
    return int(x) if whole and x == int(x) else x


def spread_sql(x, least, thin=""):
    return (f"count({x}), quantile_disc({x}, {P}) {thin}, min({x}), max({x}), "
            f"list_avg(min({x}, {least})), list_avg(max({x}, {least}))")


def spread_of(row, c=None):
    """The six figures of spread_sql as quantiles and ends."""
    rows, middle, low, high, first, last = row
    if not rows:
        return None
    values = [low, *(middle or [low] * len(P))[1:-1], high]
    ends = [plain(first, c), plain(last, c)]
    return {"quantiles": [[p, plain(v, c)] for p, v in zip(P, values)], "ends": ends}


def thinned(f, keep="false"):
    """Quantiles of millions of rows need all of them in memory: a part of the rows is enough, small groups stay whole."""
    return f"FILTER (WHERE {f['by']} % {f['n'] // 1_000_000} = 0 OR {keep})" if f["n"] > THIN else ""


def spreads(f, items):
    """items: [(sql of a number, column or None)] -> [{quantiles, ends}]"""
    out = []
    for start in range(0, len(items), 6):
        part = items[start:start + 6]
        row = f["con"].execute(f"SELECT {', '.join(spread_sql(x, f['least'], thinned(f)) for x, _ in part)} FROM {f['source']}").fetchone()
        ends = safe_ends(f, f"SELECT {', '.join(f'{x} AS x{i}' for i, (x, _) in enumerate(part))}, owner_ FROM {f['source']}", [], [f"x{i}" for i in range(len(part))])
        for i, (_, c) in enumerate(part):
            spread = spread_of(row[6 * i:6 * i + 6], c)
            out.append(spread and spread | ends_part(ends, (), i, c))
    name_owners(f, [(spread, f"({x}) IS NOT NULL") for spread, (x, _) in zip(out, items) if spread])
    return out


# --- sums, products, fixed numbers ---

def decimals_of(x):
    """Digits behind the point that all values share, None for measured numbers."""
    x = x[~np.isnan(x)][:5000]
    for d in range(7):
        scaled = x * 10 ** d
        if np.all(np.abs(scaled - np.rint(scaled)) <= 1e-9 * np.maximum(1, np.abs(scaled)) + 1e-7):
            return d
    return None


def find_sums(f):
    """y = a + b - c, y = a * b * (1 - c), y = 3.5 + 0.4 * a + 10 * flag, y = (a - b) * c; also inside one category."""
    numbers = [c for c in sorted_by(f, "number") if np.nanmin(c["x"], initial=np.inf) < np.nanmax(c["x"], initial=-np.inf)]
    numbers = sorted(numbers, key=lambda c: c["null"].mean())[:200]
    if len(numbers) < 2:
        return []
    f["rng"] = np.random.default_rng(1)
    for c in numbers:
        c["decimals"] = decimals_of(c["x"])
        size = np.nanstd(c["x"])
        rounding = .51 * 10.0 ** -c["decimals"] if c["decimals"] is not None else 1e-6 * np.nanmean(np.abs(c["x"]))
        c["tolerance"] = rounding if rounding <= .05 * size else 1e-6
    ideas = copies(f, numbers) + linear(f, numbers) + products(f, numbers)
    accepted = accept(f, ideas, numbers)
    if f.get("joined"):
        return write_sums(f, accepted)
    left = [c for c in numbers if id(c) not in f["explained"]]
    accepted += accept(f, fitted(f, numbers, left), numbers)
    left = [c for c in numbers if id(c) not in f["explained"]]
    accepted += fitted_inside(f, numbers, left)
    return write_sums(f, accepted)


def value_of(terms, size):
    """terms: [(factor, [columns])] -> the sum of the products, NaN where a column is null."""
    out = np.zeros(size)
    for factor, columns in terms:
        part = np.full(size, float(factor))
        for c in columns:
            part = part * c["x"]
        out += part
    return out


def holds(f, y, terms, where=None):
    """The share in the sample, or 0 when a part of the formula is not needed for it."""
    pick = np.ones(f["m"], bool) if where is None else where
    value = value_of(terms, f["m"])
    known = pick & ~np.isnan(value) & ~np.isnan(y["x"])
    good = np.abs(value - y["x"]) <= y["tolerance"] + 1e-9 * np.abs(y["x"])
    rows = known.sum()
    if rows < f["least"]:
        return 0
    share = good[known].mean()
    if share < HOLDS - .01:
        return share
    needed = [known & (y["x"] != 0)]
    for _, cs in terms:
        for c in cs:
            alone = len(cs) == 1 or any(cs2 and c not in cs2 for _, cs2 in terms)      # without it the rest stands: 0 adds nothing
            needed.append(known & (c["x"] != (0 if alone else 1)))
    for rows_needed in needed:
        if rows_needed.sum() < min(f["least"], 10) or good[rows_needed].mean() < .9:
            return 0
    return share


def reading_order(term):
    """Fixed numbers first, what is taken away last."""
    factor, columns = term
    return factor < 0, len(columns) > 0, -abs(factor)


def copies(f, numbers):
    """Two columns with the same numbers. One stands for both from here on."""
    out, seen = [], []
    for c in numbers:
        for other in seen:
            first = np.flatnonzero(~c["null"][:500] & ~other["null"][:500])
            if len(first) > 50 and (c["x"][first] != other["x"][first]).mean() > .1:
                continue
            both = ~c["null"] & ~other["null"]
            if both.sum() >= f["least"] and (c["x"][both] == other["x"][both]).mean() > .99 and c["null"].mean() - other["null"].mean() < .5:
                out.append((c, [(1, [other])]))
                c["copy"] = True
                break
        else:
            c["copy"] = False
            seen.append(c)
    return out


def linear(f, numbers):
    """Sums of up to four columns with plus and minus.

    One random weight for each of 12 rows turns a column into one whole number h; h of a sum is the
    sum of the h, so a true sum is found by matching numbers, without trying it on rows.
    """
    columns = [c for c in numbers if not c["copy"] and c["decimals"] is not None][:120]
    k = len(columns)
    if k < 3:
        return []
    rng, scale = f["rng"], 10 ** max(c["decimals"] for c in columns)
    whole = np.zeros((k, f["m"]), np.int64)
    filled = np.zeros((k, f["m"]), bool)
    for i, c in enumerate(columns):
        filled[i] = ~np.isnan(c["x"]) & (np.abs(c["x"]) < 1e12)
        whole[i][filled[i]] = np.rint(c["x"][filled[i]] * scale).astype(np.int64)
    rich = np.argsort(-(filled & (whole != 0)).sum(0), kind="stable")[:max(12, f["m"] // 3)]
    found = {}
    for turn in range(24):
        rows = rng.choice(rich if turn % 2 else f["m"], 12, replace=f["m"] < 12)
        good = np.flatnonzero(filled[:, rows].all(1) & (np.ptp(whole[:, rows], 1) > 0))
        if len(good) < 3:
            continue
        weights = rng.integers(1, 2 ** 62, 12, dtype=np.uint64) | np.uint64(1)
        h = (whole[good][:, rows].astype(np.uint64) * weights).sum(1, dtype=np.uint64)
        for plus, minus in matches(h):
            key = tuple(sorted(good[list(plus)])), tuple(sorted(good[list(minus)]))
            key = min(key, key[::-1])
            found[key] = found.get(key, 0) + 1
    out = []
    for (plus, minus), _ in sorted(found.items(), key=lambda x: (len(x[0][0]) + len(x[0][1]), -x[1]))[:400]:
        out.append(turned([(1, columns[i]) for i in plus] + [(-1, columns[i]) for i in minus]))
    return out


def matches(h):
    """Sets of places with sum(h[plus]) = sum(h[minus]), three to five columns in all."""
    k = len(h)
    a, b = np.triu_indices(k, 1)
    pair, pairs = h[a] + h[b], np.stack([a, b], 1)
    less = np.concatenate([h[a] - h[b], h[b] - h[a]])
    less_at = np.concatenate([pairs, pairs[:, ::-1]])
    yield from joined_by(pair, pairs, h, np.arange(k)[:, None])
    yield from joined_by(pair, pairs, pair, pairs)
    for plus, (c, d) in joined_by(pair, pairs, less, less_at):
        yield (*plus, d), (c,)
    if k <= 80:
        c, at = np.meshgrid(np.arange(k), np.arange(len(a)), indexing="ij")
        keep = c > pairs[at, 1]
        three, threes = (h[c] + pair[at])[keep], np.concatenate([pairs[at[keep]], c[keep][:, None]], 1)
        yield from joined_by(three, threes, pair, pairs)
        for plus, (c, d) in joined_by(three, threes, less, less_at):
            yield (*plus, d), (c,)


def joined_by(left, left_at, right, right_at, limit=2000):
    order = np.argsort(right, kind="stable")
    start = np.searchsorted(right[order], left, "left")
    end = np.searchsorted(right[order], left, "right")
    count = 0
    for i in np.flatnonzero(end > start):
        for j in range(start[i], end[i]):
            l, r = tuple(left_at[i].tolist()), tuple(right_at[order[j]].tolist())
            if not set(l) & set(r):
                yield l, r
                count += 1
        if count > limit:
            return


def turned(parts):
    """An identity solved for one column: few minus signs, then the biggest column, then the last one."""
    total = lambda i: (sum(s == parts[i][0] for j, (s, _) in enumerate(parts) if j != i), -np.nanmean(np.abs(parts[i][1]["x"])))
    i = min(range(len(parts)), key=total)
    sign, y = parts[i]
    return y, sorted(((-s * sign, [c]) for j, (s, c) in enumerate(parts) if j != i), key=reading_order)


def rates_of(columns, most=8):
    """Columns that can be a rate or a percentage: few values, small."""
    return [c for c in columns if (c["facts"].get("distinct") or 0) <= 100 and np.nanmin(c["x"]) >= 0 and np.nanmax(c["x"]) <= 100][:most]


def products(f, numbers):
    """y = a * b, also with (1 - c) or (1 + c), and percentages."""
    columns = [c for c in numbers if not c["copy"]][:200]
    k, rng = len(columns), f["rng"]
    x = np.stack([c["x"] for c in columns])
    lead = [([(1, [c])], x[i]) for i, c in enumerate(columns)]
    if k <= 60:
        for rate in rates_of(columns):
            unit = 1 if np.nanmax(rate["x"]) <= 1 else .01
            for sign in (-1, 1):
                lead += [([(1, [c]), (sign * unit, [c, rate])], x[i] * (1 + sign * unit * rate["x"])) for i, c in enumerate(columns) if c is not rate]
    leads = np.stack([values for _, values in lead])
    fullness = (np.nan_to_num(x) != 0).sum(0)
    out = []
    for yi, y in enumerate(columns):
        rows = np.flatnonzero(~np.isnan(y["x"]) & (y["x"] != 0))
        if len(rows) < f["least"]:
            continue
        rich = rows[np.argsort(-fullness[rows], kind="stable")][:max(8, len(rows) // 3)]
        seen = set()
        for turn in range(4):
            r = rng.choice(rich if turn % 2 else rows, 8)
            near = y["tolerance"] + 1e-9 * np.abs(y["x"][r])
            alive = [(i, None, 1) for i in range(k, len(lead)) if np.all(np.abs(leads[i, r] - y["x"][r]) <= near)]
            for unit in (1, .01, 1 / 60):                     # a percentage; minutes times a price per hour
                first = np.abs(unit * leads[:, r[0], None] * x[None, :, r[0]] - y["x"][r[0]]) <= near[0]
                a, b = np.nonzero(first)
                for j in range(1, 8):
                    ok = np.abs(unit * leads[a, r[j]] * x[b, r[j]] - y["x"][r[j]]) <= near[j]
                    a, b = a[ok], b[ok]
                alive += [(i, j, unit) for i, j in zip(a.tolist(), b.tolist())]
            for i, j, unit in alive[:50]:
                terms = [(factor * unit, cs + ([columns[j]] if j is not None else [])) for factor, cs in lead[i][0]]
                used = [c for _, cs in terms for c in cs]
                key = tuple(sorted((factor, *sorted(id(c) for c in cs)) for factor, cs in terms))
                if y in used or key in seen or any(cs[0] is cs[-1] and len(cs) > 1 for _, cs in terms):
                    continue
                seen.add(key)
                out.append((y, terms))
    return out


def nice(value, digits=4):
    return float(f"{value:.{digits}g}")


def fit(y, x, tolerance, most):
    """Few columns and fixed numbers that give y nearly everywhere: [(factor, place or None)], or None.

    Takes the column that explains most of the rest, one after the other; rows that do not fit are left out.
    """
    rows, k = x.shape
    if not k:
        return None
    chosen, not_round = [], []
    keep = np.ones(rows, bool)
    rest = start = y - y.mean()
    filled = np.nan_to_num(x)
    centred = filled - filled.mean(0)
    norm = np.sqrt((centred ** 2).sum(0)) + 1e-300
    for _ in range(most + 3):
        strength = np.abs(rest @ centred) / norm
        strength[chosen + not_round] = -1
        best = int(np.argmax(strength))
        if strength[best] <= 0 or len(chosen) == most:
            return None
        chosen.append(best)
        known = ~np.isnan(x[:, chosen]).any(1)
        if known.sum() < rows * .5 or known.sum() < 20:
            return None
        a = np.column_stack([np.ones(rows), filled[:, chosen]])
        keep = known.copy()
        for turn in range(6):
            solved = np.linalg.lstsq(a[keep], y[keep], rcond=None)[0]
            off = np.abs(a @ solved - y)
            if turn == 1 and np.median(off[known]) > 20 * np.median(tolerance):     # far off: another column is needed first
                break
            keep = known & (off <= np.maximum(tolerance, 2 * np.median(off[known])))
        rest = np.where(known, y - a @ solved, 0)
        if (off[known] <= tolerance[known] * 1.5).mean() >= HOLDS - .02:
            for i in sorted(chosen, key=lambda i: abs(solved[1 + chosen.index(i)]) * np.std(filled[keep, i])):      # what is not needed goes
                fewer = [j for j in chosen if j != i]
                a_fewer = np.column_stack([np.ones(rows), filled[:, fewer]])
                try_ = np.linalg.lstsq(a_fewer[keep], y[keep], rcond=None)[0]
                if fewer and (np.abs(a_fewer @ try_ - y)[known] <= tolerance[known] * 1.5).mean() >= HOLDS - .02:
                    chosen, a, solved = fewer, a_fewer, try_
            for digits in range(1, 6):
                rounded = [nice(v, digits) for v in solved]
                rounded[0] = 0 if abs(solved[0]) <= np.median(tolerance) * 3 else rounded[0]
                if (np.abs(a @ rounded - y)[known] <= tolerance[known]).mean() >= HOLDS:
                    return [(v, i) for v, i in zip(rounded, [None, *chosen]) if v]
            not_round += chosen                               # tax = 0.15966 * gross: true, but nobody's rule; look for 0.19 * net
            chosen, rest = [], start
            continue
        rest = rest - rest[known].mean() * known
    return None


def fitted(f, numbers, targets):
    """Sums with fixed numbers, also as a whole times one more column (a rate)."""
    columns = [c for c in numbers + sorted_by(f, "flag") if not c.get("copy")]
    x = np.stack([c["x"] for c in columns], 1)
    out = []
    for y in targets:
        if y["copy"]:
            continue
        rows = np.flatnonzero(~np.isnan(y["x"]))
        rows = f["rng"].choice(rows, 1500, replace=False) if len(rows) > 1500 else rows
        if len(rows) < 50:
            continue
        for rate in [None] + ([c for c in rates_of(columns, 6) if c is not y and c["sort"] == "number"] if len(columns) <= 60 else []):
            use = [i for i, c in enumerate(columns) if c is not y and c is not rate]
            r = rows if rate is None else rows[~np.isnan(rate["x"][rows]) & (rate["x"][rows] != 0)]
            if len(r) < 50:
                continue
            by = 1 if rate is None else rate["x"][r]
            result = fit(y["x"][r] / by, x[np.ix_(r, use)], np.broadcast_to((y["tolerance"] + 1e-9 * np.abs(y["x"][r])) / by, len(r)), 4)
            if result and any(i is not None for _, i in result):
                extra = [] if rate is None else [rate]
                out.append((y, sorted(((v, ([columns[use[i]]] if i is not None else []) + extra) for v, i in result), key=reading_order)))
    return out


def fitted_inside(f, numbers, targets):
    """A sum that holds inside one category only, such as a fee for one way of paying."""
    out = []
    columns = [c for c in numbers if not c.get("copy")][:60]
    x = np.stack([c["x"] for c in columns], 1)
    for y in targets[:40]:
        if y["copy"]:
            continue
        for when in [c for c in f["columns"] if c["category"] and len(c["values"]) <= 12 and c is not y][:12]:
            hits = []
            for at in range(len(when["values"])):
                where = when["place"] == at
                use = [i for i, c in enumerate(columns) if c is not y and c is not when]
                for start in (0, 400, 800):                   # exceptions can spoil one part of the rows
                    r = np.flatnonzero(where & ~np.isnan(y["x"]))[start:start + 400]
                    if len(r) < 50 or np.std(y["x"][r]) < 1e-9 or np.unique(y["x"][r]).size < 10:
                        break
                    result = fit(y["x"][r], x[np.ix_(r, use)], y["tolerance"] + 1e-9 * np.abs(y["x"][r]), 2)
                    if result and any(i is not None for _, i in result):
                        terms = sorted(((v, [columns[use[i]]] if i is not None else []) for v, i in result), key=reading_order)
                        used = {id(c) for _, cs in terms for c in cs}
                        if used | {id(y)} in f["told"] or any(related(f, y, c) for _, cs in terms for c in cs):     # the same rule solved for another column
                            break
                        if holds(f, y, terms, where) >= HOLDS and crosses(f, y, when, *[c for _, cs in terms for c in cs]):
                            hits.append((y, terms, when, at))
                            break
            if hits:
                out += hits
                f["told"] += [{id(y), *(id(c) for _, cs in terms for c in cs)} for _, terms, *_ in hits]
                break
    return out


def accept(f, ideas, numbers):
    """Keeps the formulas that hold, each fact once: none that follows from the ones before, no circles."""
    place = {id(c): i for i, c in enumerate(numbers + sorted_by(f, "flag"))}
    known, out = f.setdefault("vectors", []), []
    for y, terms in sorted(ideas, key=lambda idea: sum(len(cs) or 1 for _, cs in idea[1])):
        used = [c for _, cs in terms for c in cs]
        if not crosses(f, y, *used) or id(y) in f["explained"]:
            continue
        flat = all(len(cs) <= 1 for _, cs in terms)
        if flat:
            vector = np.zeros(len(place) + 1)
            vector[place[id(y)]] = -1
            for factor, cs in terms:
                vector[place[id(cs[0])] if cs else -1] += factor
            if known and np.linalg.matrix_rank(np.stack([*known, vector]), tol=1e-7) == len(known):
                continue
        if any(leads_to(f["explained"], id(c), id(y)) for c in used) or holds(f, y, terms) < HOLDS:
            continue
        if flat:
            known.append(vector)
        f["explained"][id(y)] = [id(c) for c in used]
        out.append((y, terms))
    return out


def leads_to(explained, start, end):
    """Is `end` used, over any number of steps, to work out `start`?"""
    return start == end or any(leads_to(explained, used, end) for used in explained.get(start, []))


def formula(terms):
    """[[…], …] as it stands in the profile, the same as text, and as SQL."""
    equals, words, sql = [], "", ""
    for i, (factor, cs) in enumerate(terms):
        fixed = [] if abs(factor) == 1 and cs else [nice(abs(factor), 12)]
        fixed = [int(v) if v == int(v) else v for v in fixed]
        parts = fixed + [c["name"] for c in cs]
        equals.append(["-"] * (factor < 0) + [x for part in parts for x in (part, "*")][:-1])
        sign = " - " if factor < 0 else " + "
        lead = sign if i else sign.strip() * (factor < 0)
        words += lead + " * ".join([str(v) for v in fixed] + [label(c) for c in cs])
        sql += (sign if i or factor < 0 else "") + " * ".join([f"{v}::DOUBLE" for v in fixed] + [f"({c['x_sql']})" for c in cs])
    return equals, words, sql


def write_sums(f, accepted):
    proposals = []
    for y, terms, *inside in accepted:
        equals, words, sql = formula(terms)
        entry = {"column": y["name"], "equals": equals, "text": words, "tolerance": nice(y["tolerance"], 2)}
        applies = f"({sql}) IS NOT NULL AND ({y['x_sql']}) IS NOT NULL"
        if inside:
            when, at = inside
            entry |= {"when": when["name"], "at": at}
            applies += f" AND {is_sql(when, at)}"
        size = f"abs({y['x_sql']})"
        proposals.append((entry, applies, f"abs(({sql}) - ({y['x_sql']})) <= {y['tolerance']} + 1e-9 * {size}"))
    return confirm(f, proposals)[:60]


# --- one column gives another ---

def whole_groups(f, c):
    """Rows of a part of the values of one column, so that its groups are complete."""
    values = max(1, c["facts"].get("distinct") or 1)
    if f["n"] <= f["m"] or f["m"] / values >= 5:
        return f
    g = {k: f[k] for k in ("con", "source", "n", "least", "given", "explained")} | {"columns": [dict(x) for x in f["columns"]]}
    g["sample"] = f["sample"] + "_groups"
    part = max(1, f["n"] // 40_000)
    if values / part < 200:
        part = max(1, values // 200)
    names = ", ".join(dict.fromkeys(x["sql"] for x in f["columns"]))
    f["con"].execute(f"CREATE OR REPLACE TEMP TABLE {g['sample']} AS SELECT {names} FROM {f['source']} "
                     f"WHERE {c['sql']} IS NOT NULL AND hash({c['sql']}) % {part} = 0 LIMIT 200000")
    load(g)
    f["con"].execute(f"DROP TABLE {g['sample']}")
    return g


def find_same(f):
    """`to` follows from `from`: city gives country, product gives name."""
    givers = []
    for c in f["columns"]:
        d, filled = c["facts"].get("distinct") or 0, f["n"] * (1 - c["facts"]["nulls"])
        numeric = c["sort"] == "number" and d > 200
        if c["sort"] != "nested" and c["kind"] != "text" and 2 <= d <= .9 * filled and not numeric and not (c["sort"] == "time" and not c["day"]):
            givers.append(c)
    takers = [c for c in f["columns"] if c["sort"] != "nested" and (c["facts"].get("distinct") or 0) > 1]
    if f.get("joined"):
        return {"pairs": set(), "found": []}
    big = sorted((c for c in givers if f["m"] / c["facts"]["distinct"] < 5), key=lambda c: (c["kind"] not in NAMES | PERSONAL, c["facts"]["distinct"]))
    own_groups = {c["name"] for c in big[:6]} if f["n"] > f["m"] else set()
    pairs = {}
    for c in givers[:200]:
        g = whole_groups(f, c) if c["name"] in own_groups else f
        me = next(x for x in g["columns"] if x["name"] == c["name"])
        rows = np.flatnonzero(~me["null"])
        order = rows[np.argsort(me["hash"][rows], kind="stable")][:20_000 if len(takers) > 60 else None]
        next_same = me["hash"][order][1:] == me["hash"][order][:-1]
        a, b = order[:-1][next_same], order[1:][next_same]
        if len(a) == 0:
            continue
        others = [x for x in g["columns"] if x["sort"] != "nested"]
        table = np.stack([x["hash"] for x in others])
        differs = np.zeros(len(a), bool)                      # rows that repeat as a whole prove nothing
        for row in table:
            differs |= row[a] != row[b]
        a, b = a[differs], b[differs]
        if len(a) < f["least"]:
            continue
        for x, row in zip(others, table):
            if x["name"] == c["name"] or (x["facts"].get("distinct") or 0) < 2 or (x["facts"]["distinct"] > 1.2 * c["facts"]["distinct"]):
                continue
            both = (row[a] != 0) & (row[b] != 0)
            if both.sum() < f["least"]:
                continue
            agree = (row[a] == row[b])[both].mean()
            counts = np.unique(row[rows][row[rows] != 0], return_counts=True)[1]
            chance = ((counts / counts.sum()) ** 2).sum()
            if agree > .88 and (agree - chance) / (1 - chance + 1e-12) > .8:
                pairs[c["name"], x["name"]] = agree
    by_name = {c["name"]: c for c in f["columns"]}
    size = {c["name"]: c["facts"].get("distinct") or 0 for c in f["columns"]}
    # numbers that follow by a formula from other columns are named there
    found = {(a, b) for a, b in pairs if not (id(by_name[b]) in f["explained"] and by_name[b]["sort"] == "number" and size[b] > 200)}
    both_ways = {(a, b) for a, b in found if (b, a) in found}
    first = {}                                                # of columns that give each other one speaks for all
    for a in sorted(size, key=lambda n: (list(size).index(n))):
        first[a] = next((b for b in first if (a, b) in both_ways and first[b] == b), a)
    kept = []
    for a, b in sorted(found, key=str):
        if first[a] == b or (first[a] == a and first[b] == b):
            a, b = (b, a) if first[a] == b else (a, b)
            between_them = any((a, g) in found and (g, b) in found and (g, a) not in found and (b, g) not in found and first[g] == g
                               and pairs[g, b] >= pairs[a, b] - .02 for g in size if g not in (a, b))
            if not between_them and (a, b) not in kept:
                kept.append((a, b))
    kept.sort(key=lambda p: (-(size[p[0]] <= 200), -pairs[p]))
    out = [x for x in confirm_same(f, [(by_name[a], by_name[b], (a, b) in both_ways) for a, b in kept[:60]]) if x["share"] >= HOLDS]
    sure = {(x["from"], x["to"]) for x in out} | {(x["to"], x["from"]) for x in out if x["both_ways"]}
    sure |= {p for p in found if pairs[p] > .97}
    return {"pairs": {(a, b, 1) for a, b in sure}, "found": out}


def confirm_same(f, pairs):
    con, out = f["con"], []
    small = [(a, b, w) for a, b, w in pairs if a["values"] and (b["values"] or (b["facts"].get("distinct") or 0) <= 200)]
    for start in range(0, len(small), 15):
        part = small[start:start + 15]
        names = list(dict.fromkeys(c["sql"] for a, b, _ in part for c in (a, b)))
        for (a, b, ways), cells in zip(part, grouped(f, names, [(a["sql"], b["sql"]) for a, b, _ in part])):
            best, total, places = {}, 0, [{key_of(v): i for i, v in enumerate(c["values"])} for c in (a, b)]
            for x, y, k in cells:
                if x is not None and y is not None:
                    total += k
                    if k > best.get(x, (0,))[0]:
                        best[x] = (k, y)
            if total >= f["least"]:
                known = [(places[0].get(key_of(x)), places[1].get(key_of(y))) for x, (_, y) in best.items()]
                x = {"from": a["name"], "to": b["name"], "share": sum(k for k, _ in best.values()) / total, "rows": total,
                     "map": sorted([list(p) for p in known if p[0] is not None], key=lambda p: p[0]) if b["values"] else None, "both_ways": ways}
                out.append(x)
                if HOLDS <= x["share"] <= .9998 and len(best) <= 200:
                    fits = f"{b['sql']} = CASE {' '.join(f'WHEN {a["sql"]} = {typed(v, a["type"])} THEN {typed(w, b["type"])}' for v, (_, w) in best.items())} END"
                    if why := exceptions(f, f"{a['sql']} IS NOT NULL AND {b['sql']} IS NOT NULL", fits, x):
                        x["exceptions"] = why
    rest = [p for p in pairs if p not in small]
    for a in dict.fromkeys(p[0]["name"] for p in rest):
        takers = [(b, ways) for x, b, ways in rest if x["name"] == a]
        giver = next(x for x, *_ in rest if x["name"] == a)["sql"]
        inner = ", ".join(f"count({b['sql']}) AS n{i}, min({b['sql']}) IS NOT DISTINCT FROM max({b['sql']}) AS one{i}" for i, (b, _) in enumerate(takers))
        outer = ", ".join(f"sum(n{i}), sum(n{i}) FILTER (WHERE one{i})" for i in range(len(takers)))
        row = con.execute(f"SELECT {outer} FROM (SELECT {inner} FROM {f['source']} WHERE {giver} IS NOT NULL GROUP BY {giver})").fetchone()
        for i, (b, ways) in enumerate(takers):
            total, good = int(row[2 * i] or 0), int(row[2 * i + 1] or 0)
            if good < total:
                good = int(con.execute(f"SELECT sum(top) FROM (SELECT max(k) AS top FROM (SELECT {giver} AS a, count(*) AS k FROM {f['source']} "
                                       f"WHERE {giver} IS NOT NULL AND {b['sql']} IS NOT NULL GROUP BY {giver}, {b['sql']}) GROUP BY a)").fetchone()[0])
            if total >= f["least"]:
                out.append({"from": a, "to": b["name"], "share": good / total, "rows": total, "map": None, "both_ways": ways})
    return out


def key_of(v):
    """A value from SQL and the same value from the profile as one key."""
    if isinstance(v, (bool, str)):
        return v
    if hasattr(v, "isoformat"):
        return v.isoformat()
    return float(v) if isinstance(v, (int, float)) or hasattr(v, "as_tuple") else str(v)


def grouped(f, names, sets, owners=False):
    """Counts for several GROUP BY in one pass: a list of [(a, b, rows)] in the order of `sets`; owners: also the owners of the rows."""
    ids = [sum(1 << (len(names) - 1 - i) for i, n in enumerate(names) if n not in s) for s in sets]
    picks = ", ".join(f"x{i}" for i in range(len(names)))
    inner = ", ".join(f"{n} AS x{i}" for i, n in enumerate(names))
    unique = sorted({tuple(sorted(names.index(x) for x in s)) for s in sets})
    owners = owners and f["owned"]
    rows = f["con"].execute(f"SELECT grouping_id({picks}), {picks}, count(*){f', {OWNERS}' if owners else ''} FROM (SELECT {inner}{', owner_' if owners else ''} FROM {f['source']}) "
                            f"GROUP BY GROUPING SETS ({', '.join('(' + ', '.join(f'x{i}' for i in u) + ')' for u in unique)}) ORDER BY ALL").fetchall()
    by_id = {}
    for r in rows:
        by_id.setdefault(r[0], []).append(r)
    return [[(*(r[1 + names.index(x)] for x in s), *r[1 + len(names):]) for r in by_id.get(i, [])] for i, s in zip(ids, sets)]


# --- running totals ---

def find_running(f):
    """balance = sum of amount per account, in the order of time."""
    numbers = [c for c in sorted_by(f, "number") if c.get("decimals") is not None and not c.get("copy") and (c["facts"].get("distinct") or 0) > 10][:40]
    order = sorted(sorted_by(f, "time"), key=lambda c: c["null"].mean())[:2]
    order += [c for c in f["columns"] if c["kind"] == "key" and c["sort"] == "other"][:1]
    if len(numbers) < 2 or not order or f.get("joined"):
        return []
    pers = [c for c in f["columns"] if c["sort"] in ("other", "flag") and c["kind"] not in ("key", "text") and 1 < (c["facts"].get("distinct") or 0) < .7 * f["n"]]
    pers = sorted(pers, key=lambda c: (c["kind"] not in ("id", "code"), -c["facts"]["distinct"]))[:4]
    key = next((c for c in f["columns"] if c["kind"] == "key"), None)
    proposals = {}
    if all(id(c) in f["explained"] for c in numbers):
        return []
    for per in [None, *pers]:
        source = running_source(f, per, order, key, numbers)
        for by in order:
            steps = [by] + ([key] if key and key is not by else [])
            rows = running_rows(f, source, per, steps, numbers)
            if rows is None:
                continue
            x, first = rows
            step = x[1:] - x[:-1]
            inside = ~first[1:]
            for j, total in enumerate(numbers):
                if id(total) in f["explained"]:
                    continue
                ok = np.abs(step[:, j, None] - x[1:]) <= total["tolerance"] + 1e-9 * np.abs(x[1:, j, None])
                known = inside[:, None] & ~np.isnan(step[:, j, None] - x[1:])
                rows_known = known.sum(0)
                share = (ok & known).sum(0) / np.maximum(rows_known, 1)
                share[j] = 0
                for i in np.flatnonzero((share >= HOLDS - .02) & (rows_known >= f["least"])):
                    if ((x[1:, i] != 0) & known[:, i]).sum() > .2 * rows_known[i] and total["name"] not in proposals:
                        proposals[total["name"]] = (total, numbers[i], per, steps)
    f["con"].execute("DROP TABLE IF EXISTS relations_running")
    return [r for p in proposals.values() if (r := confirm_running(f, *p))]


def running_source(f, per, order, key, numbers):
    """All rows of some accounts, or the whole table when nothing divides it."""
    if per is None or f["n"] < 100_000:
        return f["source"]
    part = min(f["n"] // 30_000, max(1, per["facts"]["distinct"] // 50))
    names = ", ".join(dict.fromkeys(c["sql"] for c in [per, *order, *numbers] + [key] * bool(key)))
    f["con"].execute(f"CREATE OR REPLACE TEMP TABLE relations_running AS SELECT {names} FROM {f['source']} WHERE {per['sql']} IS NOT NULL AND hash({per['sql']}) % {part} = 0 LIMIT 100000")
    return "relations_running"


def running_rows(f, source, per, steps, numbers):
    """Whole groups in their order: numbers, and whether a row is the first of its group."""
    by = ", ".join(([per["sql"]] if per else []) + [c["sql"] for c in steps])
    # rows that repeat as a whole would count twice; in a big table without groups that is left to the last check
    once = "" if per is None and f["n"] > THIN else f"DISTINCT ON ({by})"
    got = list(f["con"].execute(f"SELECT {once} {f'hash({per["sql"]})' if per else 1} AS g, {', '.join(c['x_sql'] for c in numbers)} FROM {source} "
                                f"WHERE {(per or steps[0])['sql']} IS NOT NULL ORDER BY {by} LIMIT 6000").fetchnumpy().values())
    g = np.ma.filled(got[0], 0)
    if len(g) < 3:
        return None
    return np.stack([np.ma.filled(x.astype(float), np.nan) for x in got[1:]], 1), np.r_[True, g[1:] != g[:-1]]


def confirm_running(f, total, adds, per, steps):
    by = ", ".join(c["sql"] for c in steps)
    window = (f"PARTITION BY {per['sql']} " if per else "") + f"ORDER BY {by}"
    used = ", ".join(dict.fromkeys(c["sql"] for c in [total, adds, *steps] + [per] * bool(per)))
    rows, good, firsts, good_firsts = f["con"].execute(f"""
        SELECT count(*), count(*) FILTER (WHERE abs(t - before - a) <= {total['tolerance']}), count(*) FILTER (WHERE n = 1),
               count(*) FILTER (WHERE n = 1 AND abs(t - a) <= {total['tolerance']})
        FROM (SELECT {total['x_sql']} AS t, {adds['x_sql']} AS a, row_number() OVER w AS n, coalesce(lag({total['x_sql']}) OVER w, 0) AS before
              FROM (SELECT DISTINCT {used} FROM {f['source']}{f" WHERE {per['sql']} IS NOT NULL" if per else ""}) WINDOW w AS ({window}))
        WHERE t IS NOT NULL AND a IS NOT NULL""").fetchone()
    from_zero = firsts > 0 and good_firsts >= HOLDS * firsts
    if not from_zero:
        rows, good = rows - firsts, good - good_firsts
    if rows < f["least"] or good < HOLDS * rows:
        return None
    f["explained"][id(total)] = [id(adds)]
    return {"column": total["name"], "adds": adds["name"], "per": [per["name"]] if per else [], "by": [c["name"] for c in steps],
            "share": good / rows, "rows": rows, "starts_at_zero": from_zero}


# --- order of dates and of numbers ---

def find_orders(f):
    times = sorted_by(f, "time")[:40]
    numbers = [c for c in sorted_by(f, "number") if not c.get("copy") and (c["facts"].get("distinct") or 0) > 2][:40]
    few = {id(c) for c in numbers if c["facts"]["distinct"] <= 10}
    level = {id(c): ranked(c["x"]) for c in numbers}
    alike = lambda a, b, known, least=.3: np.std(level[id(a)][known]) > 0 < np.std(level[id(b)][known]) and np.corrcoef(level[id(a)][known], level[id(b)][known])[0, 1] > least
    rng = np.random.default_rng(2)
    proposals, inside = [], []
    for group in (times, numbers):
        for a in group:
            for b in group:
                if a is b or not crosses(f, a, b) or group is numbers and related(f, a, b):
                    continue
                x, y = (np.floor(c["x"] / 86400) if a["day"] or b["day"] else c["x"] for c in (a, b))
                known = np.flatnonzero(~np.isnan(x) & ~np.isnan(y))
                if len(known) < f["least"]:
                    continue
                x, y = x[known], y[known]
                share = (x <= y).mean()
                by_chance = (x <= rng.permutation(y)).mean()          # ranges that do not touch say nothing
                if (x == y).all() and a["name"] > b["name"]:
                    continue
                if share >= (HOLDS if group is times else .99) and 1 - share <= .1 * (1 - by_chance) and by_chance <= .98:
                    if group is times or not {id(a), id(b)} & few and alike(a, b, known):
                        proposals.append((a, b, "<" if (x < y).mean() >= share else "<=", spread_width(x, y)))
                elif share < .98 and (group is times or alike(a, b, known, .15)):
                    inside += order_inside(f, a, b, known, x <= y, share)
    out = {"order": confirm_orders(f, short(proposals)), "order_when": []}
    best = {}
    for a, b, when, at, other in sorted(inside, key=lambda i: i[-1]):
        best.setdefault((b["name"] if isinstance(b["name"], str) else tuple(b["name"]), id(when), at), (a, b, when, at))
    todo = list(best.values())[:12]
    both = [f"({a['x_sql']}) IS NOT NULL AND ({b['x_sql']}) IS NOT NULL" for a, b, *_ in todo]
    fits = [f"({a['x_sql']}) <= ({b['x_sql']})" for a, b, *_ in todo]
    found = confirm(f, [({"first": a["name"], "op": "<=", "then": b["name"], "when": when["name"], "at": at, "i": i}, f"{both[i]} AND {is_sql(when, at)}", fits[i])
                        for i, (a, b, when, at) in enumerate(todo)], .99)
    others = count_all(f, [c for x in found for c in (f"{both[x['i']]} AND NOT coalesce({is_sql(*todo[x['i']][2:])}, false)",
                                                      f"{both[x['i']]} AND {fits[x['i']]} AND NOT coalesce({is_sql(*todo[x['i']][2:])}, false)")])
    for i, x in enumerate(found):
        x["else"] = others[2 * i + 1] / others[2 * i] if others[2 * i] else None
        del x["i"]
    out["order_when"] = found
    return out


def related(f, a, b):
    """Two numbers of the same formula: the formula says more than their order."""
    def reach(c):
        return {c, *(x for used in f["explained"].get(c, []) for x in reach(used))}
    return bool(reach(id(a)) & reach(id(b))) or any({id(a), id(b)} <= {y, *used} for y, used in f["explained"].items())


def spread_width(x, y):
    """How tightly the first follows the second: the tightest order says most."""
    gap = np.abs(y - x)
    return float(np.median(gap) / (np.std(y) + 1e-300))


def short(proposals):
    """Without a <= c when a <= b <= c is named, and at most 20 of each sort."""
    names = {(id(a), id(b)) for a, b, *_ in proposals}
    many = len(proposals) > 6
    kept = [p for p in proposals if not (many and any((id(p[0]), m) in names and (m, id(p[1])) in names for m in {x for pair in names for x in pair}))]
    times = [p for p in kept if p[0]["sort"] == "time"]
    return sorted(times, key=lambda p: p[3])[:20] + sorted((p for p in kept if p[0]["sort"] == "number"), key=lambda p: p[3])[:4 if any(p[0]["side"] != p[1]["side"] for p in kept) else 8]


def confirm_orders(f, pairs):
    proposals, gaps = [], []
    for i, (a, b, op, _) in enumerate(pairs):
        x, y = a["x_sql"], b["x_sql"]
        day = a["day"] or b["day"]
        if day:
            x, y = f"floor(({x}) / 86400) * 86400", f"floor(({y}) / 86400) * 86400"
        time = a["sort"] == "time"
        gaps.append(f"(({y}) - ({x}))" if time else f"CASE WHEN ({y}) > 0 THEN ({x}) / ({y}) END")
        entry = {"first": a["name"], "op": op, "then": b["name"], "gap_seconds": None, "grain": ("day" if day else "second") if time else None, "i": i}
        proposals.append((entry, f"({x}) IS NOT NULL AND ({y}) IS NOT NULL", f"({x}) {op} ({y})"))
    found = confirm(f, proposals)
    for x, spread in zip(found, spreads(f, [(gaps[x["i"]], None) for x in found])):
        x["gap_seconds" if x["grain"] else "ratio"] = spread
        if x["grain"] and (by := gap_by(f, *pairs[x["i"]][:2], gaps[x["i"]])):
            x["gap_by"] = by
        del x["i"]
        if not x["grain"]:
            del x["grain"]
    return found


def gap_by(f, a, b, gap_sql):
    """The time between two moments inside one category, or two together: an invoice is paid after days, a card at once."""
    size = 86400 if a["day"] or b["day"] else 1
    gap = ranked(np.floor(b["x"] / size) - np.floor(a["x"] / size))[None, :]
    known = ~np.isnan(gap[0])
    cats = [c for c in f["columns"] if c["place"] is not None and c["sort"] in ("other", "flag", "number") and c["kind"] not in NAMES | PERSONAL
            and 2 <= len(c["marks"]) <= 12 and (c["category"] or len(c["values"]) >= 2)][:20]
    chosen, strength, place = [], 0, np.zeros(f["m"], int)
    for _ in range(2):
        tries = []
        for c in cats:
            both = np.where((place < 0) | (c["place"] < 0), -1, place * 12 + c["place"])
            tries.append((float(rank_share(np.where(known, gap, np.nan), both, 144)[0]), len(tries), c, both))
        best = max(tries, default=(0,))
        if best[0] < strength + (.05 if chosen else .1):
            break
        strength, _, c, place = best
        chosen.append(c)
        cats = [x for x in cats if x is not c]
    if not chosen:
        return None
    spots = [place_sql(c) for c in chosen]
    inner = f"SELECT {', '.join(f'{s} AS s{i}' for i, s in enumerate(spots))}, {gap_sql} AS gap{', owner_' if f['owned'] else ''} FROM {f['source']}"
    names = [f"s{i}" for i in range(len(spots))]
    rows = f["con"].execute(f"SELECT {', '.join(names)}, {spread_sql('gap', f['least'])}{f', {OWNERS}' if f['owned'] else ''} FROM ({inner}) WHERE {' AND '.join(f'{n} >= 0' for n in names)} AND gap IS NOT NULL "
                            f"GROUP BY ALL ORDER BY ALL").fetchall()
    k = len(spots)
    ends = safe_ends(f, inner, names, ["gap"])
    return {"categories": [c["name"] for c in chosen], "strength": strength, "groups": [{"at": list(x[:k]), "rows": x[k], **owner_part(f, x, -1), **spread_of(x[k:k + 6]), **ends_part(ends, x[:k], 0)} for x in rows if x[k] >= f["least"]]}


def find_durations(f):
    """seconds = ended - started, days = delivered - shipped: a number that is the time between two others."""
    times = sorted_by(f, "time")[:12]
    numbers = [c for c in sorted_by(f, "number") if not c.get("copy") and id(c) not in f["explained"] and (c["facts"].get("distinct") or 0) > 2][:60]
    units = {"second": 1, "minute": 60, "hour": 3600, "day": 86400}
    rng, proposals = np.random.default_rng(5), []
    for a, b in itertools.permutations(times if numbers else [], 2):
        for c in numbers:
            known = np.flatnonzero(~np.isnan(a["x"]) & ~np.isnan(b["x"]) & ~np.isnan(c["x"]))[:5000]
            if len(known) < f["least"]:
                continue
            x, y, n = a["x"][known], b["x"][known], c["x"][known]
            whole = np.all(n == np.floor(n))
            for (unit, size), way in itertools.product(units.items(), ("round", "floor", "calendar") if whole else ("exact",)):
                if way == "calendar" and unit != "day":
                    continue
                span = {"round": np.floor((y - x) / size + .5), "floor": np.floor((y - x) / size), "calendar": np.floor(y / 86400) - np.floor(x / 86400), "exact": (y - x) / size}[way]
                fits = np.abs(span - n) <= (.0051 if way == "exact" else 1e-6)
                if fits.mean() >= HOLDS and (np.abs(rng.permutation(span) - n) <= 1e-6).mean() < .8 and np.mean(n < 0) < .5:
                    proposals.append((-fits.mean(), a, b, c, unit, size, way))
    best = {}
    for p in sorted(proposals, key=lambda p: p[0]):
        best.setdefault(id(p[3]), p)
    todo = []
    for _, a, b, c, unit, size, way in best.values():
        x, y = a["x_sql"], b["x_sql"]
        span = {"round": f"floor((({y}) - ({x})) / {size} + 0.5)", "floor": f"floor((({y}) - ({x})) / {size})",
                "calendar": f"floor(({y}) / 86400) - floor(({x}) / 86400)", "exact": f"(({y}) - ({x})) / {size}"}[way]
        entry = {"column": c["name"], "first": a["name"], "then": b["name"], "unit": unit, "way": way, "text": f"{unit}s from {label(a)} to {label(b)}"}
        todo.append((entry, f"({x}) IS NOT NULL AND ({y}) IS NOT NULL AND ({c['x_sql']}) IS NOT NULL", f"abs({span} - ({c['x_sql']})) <= {.0051 if way == 'exact' else 1e-6}"))
    return confirm(f, todo)


def order_inside(f, a, b, known, fits, overall):
    """a <= b that holds only inside one category."""
    out = []
    if overall > .97:
        return out
    known, fits = known[:10_000], fits[:10_000]
    for when in [c for c in f["columns"] if c["category"] and len(c["values"]) <= 20][:20]:
        place = when["place"][known]
        listed = place >= 0
        rows = np.bincount(place[listed], minlength=len(when["values"]))
        good = np.bincount(place[listed], fits[listed], minlength=len(when["values"]))
        for at in np.flatnonzero((rows >= max(f["least"], .02 * len(known))) & (good >= .995 * rows)):
            other = (good.sum() - good[at]) / max(1, rows.sum() - rows[at])
            x, y = (c["x"][known][place == at] for c in (a, b))
            if other <= .95 and rows.sum() - rows[at] >= f["least"] and (x <= np.random.default_rng(3).permutation(y)).mean() <= .97:
                out.append((a, b, when, int(at), other))
    return out


# --- what depends on what ---

def ranked(x):
    """Ranks from -.5 to .5, equal values share one; null stays NaN."""
    out = np.full(len(x), np.nan)
    known = np.flatnonzero(~np.isnan(x))
    _, at, counts = np.unique(x[known], return_inverse=True, return_counts=True)
    out[known] = ((np.cumsum(counts) - (counts + 1) / 2 + 1)[at] - .5) / max(1, len(known)) - .5
    return out


def rank_correlation(f):
    columns = [c for c in sorted_by(f, "number", "time") if (c["facts"].get("distinct") or 0) > 1][:1000]
    if len(columns) < 2 or f.get("joined"):
        return None
    r = np.stack([ranked(c["x"]) for c in columns])
    known = (~np.isnan(r)).astype(float)
    z = np.nan_to_num(r)
    rows = known @ known.T                                    # pairs of columns, each over the rows where both are filled
    a, aa, ab = z @ known.T, (z * z) @ known.T, z @ z.T
    with np.errstate(all="ignore"):
        m = (ab / rows - a * a.T / rows ** 2) / np.sqrt(np.maximum(aa / rows - (a / rows) ** 2, 0) * np.maximum(aa.T / rows - (a.T / rows) ** 2, 0))
    m[(rows < f["least"]) | ~np.isfinite(m)] = np.nan
    noise = 4 / np.sqrt(np.maximum(rows, 1))
    strong = np.abs(np.nan_to_num(m)) >= np.maximum(.05, noise)
    np.fill_diagonal(strong, False)
    every, size = np.flatnonzero(strong.any(1)), np.where(strong, np.abs(np.nan_to_num(m)), 0)
    if len(every) < 2:
        return None
    blocks = alike_blocks(np.nan_to_num(m), every)
    f["block"] = {id(columns[i]): (k, i == b[0]) for k, b in enumerate(blocks) for i in b}
    keep = every if len(every) <= WIDE else np.sort(every[np.argsort(-size.max(1)[every], kind="stable")][:WIDE])
    further = []
    for i in np.setdiff1d(every, keep):                       # a big matrix would drown the file: the strongest partner is enough
        j = keep[int(size[i][keep].argmax())]
        if strong[i, j]:
            further.append({"column": columns[i]["name"], "with": columns[j]["name"], "r": float(m[i, j]), "rows": int(rows[i, j])})
    if len(every) > len(keep):
        names = [columns[i]["name"] for i in np.setdiff1d(every, keep)]
        f["left_out"].append(f"rank correlation of {len(names)} more columns: only the strongest partner is given: {', '.join(names)}")
    matrix = [[1.0 if i == j else None if np.isnan(m[i, j]) else float(np.clip(m[i, j], -1, 1)) for j in keep] for i in keep]
    return {"columns": [columns[i]["name"] for i in keep], "matrix": matrix, "rows": int(rows[np.ix_(keep, keep)].max()),
            "further": further, "blocks": [block_entry(columns, m, b) for b in blocks]}


def alike_blocks(m, every):
    """Groups of at least five columns that all go together: one cause, such as the answers of one sheet. The one closest to all others stands first."""
    left, blocks = sorted(every, key=lambda i: -np.abs(m[i][every]).sum()), []
    while len(left) >= 5:
        block = [left[0]]
        for i in left[1:]:
            if m[i][block].min() >= .2:
                block.append(i)
        left = [i for i in left if i not in block]
        if len(block) >= 5:
            blocks.append(block)
    return blocks


def block_entry(columns, m, block):
    r = m[np.ix_(block, block)][np.triu_indices(len(block), 1)]
    low, middle, high = np.quantile(r, [.05, .5, .95])
    return {"columns": [columns[i]["name"] for i in block], "low": float(low), "median": float(middle), "high": float(high)}


def categories(f, most=100):
    return [c for c in f["columns"] if c["category"]][:most]


def follows(f, a, b):
    """b is already known to follow from a."""
    return (a["name"], b["name"]) in f["given"] if isinstance(a["name"], str) else False


def categories_numbers(f):
    """The spread of a number inside each category, where the category changes it."""
    numbers = [c for c in sorted_by(f, "number", "time") if (c["facts"].get("distinct") or 0) > 1][:200]
    f["spread"] = set()
    if not numbers:
        return []
    r = np.stack([ranked(c["x"]) for c in numbers])
    hits = []
    for cat in categories(f):
        scale = np.array([f["scale"](cat, c) for c in numbers])
        for k, strength in enumerate(rank_share(r, cat["place"], len(cat["values"]), scale)):
            c = numbers[k]
            if strength >= .03 and c is not cat and crosses(f, cat, c) and not follows(f, cat, c) and not follows(f, c, cat):
                hits.append((strength, cat, c))
    hits.sort(key=lambda h: -h[0])
    kept, per_number = [], {}
    for strength, cat, c in hits:
        mine = per_number.setdefault(id(c), [])
        # city says no more about a number than country when city gives country; a computed number needs one category only
        if any(follows(f, cat, other) and strength < s + .03 or follows(f, other, cat) and strength < s - .01 for other, s in mine):
            continue
        if len(mine) < (1 if id(c) in f["explained"] else 3):
            mine.append((cat, strength))
            kept.append((strength, cat, c))
    # many columns of one block follow the same category: the strongest speak for the others
    seen, copies = {}, {}
    for _, cat, c in kept:
        block = f["block"].get(id(c))
        if block:
            mine = seen.setdefault((id(cat), block[0]), [])
            if len(mine) >= 2:
                copies[label(cat), label(c)] = mine[0]
            mine.append(c["name"])
    kept = sorted(kept, key=lambda k: (label(k[1]), label(k[2])) in copies)[:40]
    f["spread"] = {(id(cat), id(c)) for _, cat, c in kept}
    out = []
    for cat in {id(k[1]): k[1] for k in kept}.values():
        mine = [(s, c) for s, x, c in kept if x is cat]
        for start in range(0, len(mine), 4):
            out += category_spreads(f, cat, mine[start:start + 4])
    for x in out if copies else []:
        if (x["category"], x["number"]) in copies:
            x["like"] = copies[x["category"], x["number"]]
    return sorted(out, key=lambda x: -x["strength"])


def rank_share(r, place, size, scale=1):
    """Share of the rank variance that the category explains, for every row of r. What chance gives is taken off.

    scale: how many independent rows one row counts for, below 1 when rows repeat a parent.
    """
    known = ~np.isnan(r) & (place != -1)
    z, group = np.where(known, r, 0), np.where(place < 0, size, place)
    if len(r) == 1:                                           # one row and many groups: counting beats the matrix by far
        n, s = (np.bincount(group, w, size + 1)[None, :] for w in (known[0].astype(float), z[0]))
    else:
        member = (group == np.arange(size + 1)[:, None]).astype(float).T        # rows x groups
        n, s = known @ member, z @ member
    total, mean = n.sum(1), s.sum(1) / np.maximum(n.sum(1), 1)
    all_ = (z ** 2).sum(1) - total * mean ** 2
    with np.errstate(all="ignore"):
        inside = np.where(n > 0, s ** 2 / np.maximum(n, 1), 0).sum(1) - total * mean ** 2
        total, groups = total * scale, (n > 0).sum(1)
        share = 1 - (1 - inside / all_) * (total - 1) / np.maximum(total - groups, 1e-9)
        doubt = np.where(total > groups + 1, 4 * np.sqrt(2.0 * groups) / total, 2)
    return np.where((all_ > 1e-12) & (share > doubt), np.nan_to_num(share), 0)


def category_spreads(f, cat, hits):
    small = [i for i, (_, s) in enumerate(cat["facts"]["values"]) if s * f["n"] < 200_000]
    keep = f"spot IN ({', '.join(map(str, [-2, *small]))})"
    # `spot` is not known inside FILTER, so the place is worked out once in a sub query
    inner = ", ".join(f"{c['x_sql']} AS x{i}" for i, (_, c) in enumerate(hits))
    thin = thinned(f, keep).replace(f["by"], "chance")
    by = f", {f['by']} AS chance" if thin else ""
    who = ", owner_" if f["owned"] else ""
    count = "".join(f", {OWNERS_WHERE.format(f'x{i} IS NOT NULL')}" for i in range(len(hits))) if who else ""
    named = f"SELECT {place_sql(cat)} AS spot, {inner}{by}{who} FROM {f['source']}"
    rows = f["con"].execute(f"SELECT spot, {', '.join(spread_sql(f'x{i}', f['least'], thin) for i in range(len(hits)))}{count} "
                            f"FROM ({named}) WHERE spot IS NOT NULL GROUP BY spot ORDER BY spot").fetchall()
    ends = safe_ends(f, named, ["spot"], [f"x{i}" for i in range(len(hits))])
    out = []
    for i, (strength, c) in enumerate(hits):
        groups = [{"at": None if r[0] == -2 else r[0], "rows": r[1 + 6 * i], **owner_part(f, r, 1 + 6 * len(hits) + i), **spread_of(r[1 + 6 * i:7 + 6 * i], c), **ends_part(ends, r[:1], i, c)} for r in rows if r[1 + 6 * i]]
        out.append({"category": cat["name"], "number": c["name"], "strength": float(strength), "groups": groups})
    return out


def cross_table(a, b, size_a, size_b):
    """Counts of places a and b, one more line for values that are not listed."""
    known = (a != -1) & (b != -1)
    a, b = np.where(a < 0, size_a, a)[known], np.where(b < 0, size_b, b)[known]
    return np.bincount(a * (size_b + 1) + b, minlength=(size_a + 1) * (size_b + 1)).reshape(size_a + 1, size_b + 1)


def cramer(t):
    """Cramér's V, what chance gives taken off."""
    n = t.sum()
    t = t[t.sum(1) > 0][:, t.sum(0) > 0]
    if min(t.shape) < 2:
        return 0
    expected = t.sum(1)[:, None] * t.sum(0) / n
    phi = ((t - expected) ** 2 / expected).sum() / n
    free = (t.shape[0] - 1) * (t.shape[1] - 1)
    if phi * n < free + 5 * np.sqrt(2 * free):
        return 0
    a, b = (s - (s - 1) ** 2 / max(1, n - 1) for s in t.shape)
    return float(np.sqrt(max(0, phi - free / max(1, n - 1)) / max(1e-9, min(a, b) - 1)))


def categories_categories(f):
    """Joint shares of two categories that depend on each other."""
    cats = [c for c in categories(f) if c["sort"] != "number"]
    hits = []
    for i, a in enumerate(cats):
        for b in cats[i + 1:]:
            if crosses(f, a, b) and not follows(f, a, b) and not follows(f, b, a):
                v = cramer(cross_table(a["place"], b["place"], len(a["values"]), len(b["values"])) * f["scale"](a, b))
                if v >= .08:
                    hits.append((min(v, 1.0), a, b))
    hits = sorted(hits, key=lambda h: -h[0])[:30]
    out = []
    for start in range(0, len(hits), 15):
        part = hits[start:start + 15]
        names = list(dict.fromkeys(place_sql(c) for _, a, b in part for c in (a, b)))
        for (v, a, b), cells in zip(part, grouped(f, names, [(place_sql(a), place_sql(b)) for _, a, b in part], True)):
            cells = [[None if x == -2 else x, None if y == -2 else y, k / f["n"], k, *who] for x, y, k, *who in cells if x is not None and y is not None]
            out.append({"a": a["name"], "b": b["name"], "strength": v, "cells": sorted(cells, key=lambda c: (c[0] is None, c[0] or 0, c[1] is None, c[1] or 0))})
    return out


def categories_times(f):
    """Hour, weekday and month of a time inside each category, where they differ."""
    hits = []
    for t in sorted_by(f, "time")[:6]:
        known = ~np.isnan(t["x"])
        if known.sum() < 5 * f["least"]:
            continue
        seconds = np.where(known, t["x"], 0)
        days = np.floor(seconds / 86400).astype(int)
        date = days.astype("datetime64[D]")
        month = date.astype("datetime64[M]").astype(int) % 12
        year = date.astype("datetime64[Y]").astype(int)
        parts = {"hour": np.floor(seconds % 86400 / 3600).astype(int), "weekday": (days + 3) % 7, "month": month}
        for cat in categories(f):
            if not crosses(f, cat, t) or len(cat["values"]) > 30:
                continue
            size = len(cat["values"])
            place = np.where(known, cat["place"], -1)
            v = {k: cramer(cross_table(place, p, size, {"hour": 24, "weekday": 7, "month": 12}[k]) * f["scale"](cat, t)) for k, p in parts.items() if k != "hour" or not t["day"]}
            if not same_each_year(place, month, year, size):
                v["month"] = 0
            if max(v.values()) >= .08:
                hits.append((max(v.values()), cat, t))
    kept, seen = [], []
    for strength, cat, t in sorted(hits, key=lambda h: -h[0]):
        if sum(x is t for x in seen) < 2 and len(kept) < 8:
            seen.append(t)
            kept.append((strength, cat, t))
    out = []
    for strength, cat, t in kept:
        x = t["x_sql"]
        rows = f["con"].execute(f"SELECT spot, hour(t), isodow(t) - 1, month(t) - 1, count(*) FROM (SELECT {place_sql(cat)} AS spot, to_timestamp({x})::TIMESTAMP AS t FROM {f['source']}) "
                                "WHERE spot IS NOT NULL AND t IS NOT NULL GROUP BY ALL").fetchall()
        who = dict(f["con"].execute(f"SELECT {place_sql(cat)} AS spot, {OWNERS} FROM {f['source']} WHERE {x} IS NOT NULL GROUP BY 1").fetchall()) if f["owned"] else {}
        groups = {}
        for at, *where, k in rows:
            g = groups.setdefault(at, {"rows": 0, "hour": [0] * 24, "weekday": [0] * 7, "month": [0] * 12})
            g["rows"] += k
            for name, i in zip(("hour", "weekday", "month"), where):
                g[name][i] += k
        done = [{"at": None if at == -2 else at, "rows": g["rows"], **({"owners": who[at]} if who else {}), **{k: None if k == "hour" and t["day"] else [v / g["rows"] for v in g[k]] for k in ("hour", "weekday", "month")}}
                for at, g in sorted(groups.items(), key=lambda g: (g[0] < 0, g[0]))]
        out.append({"category": cat["name"], "time": t["name"], "strength": strength, "groups": done})
    return out


def same_each_year(place, month, year, size):
    """A season comes back; a change in one year does not count as one."""
    years, counts = np.unique(year[place != -1], return_counts=True)
    years = years[np.argsort(-counts)][:2]
    if len(years) < 2:
        return False
    off = []
    for y in years:
        t = cross_table(np.where(year == y, place, -1), month, size, 12).astype(float)
        if (t[:, :12].sum(0) == 0).any():
            return False
        off.append((t[:, :12] / t[:, :12].sum(0) - t.sum(1, keepdims=True) / t.sum()).ravel())
    return min(map(np.std, off)) > 0 and np.corrcoef(*off)[0, 1] > .5


# --- nulls ---

def find_nulls(f):
    """null_shares: how often a column is null inside each category. null_when: the categories where it (nearly) always is."""
    hits = []
    for c in f["columns"]:
        share = c["null"].mean()
        if not 0 < share < 1 or min(share, 1 - share) * f["m"] < f["least"]:
            continue
        mine = []
        for cat in categories(f):
            if cat is c or not crosses(f, c, cat):
                continue
            t = cross_table(cat["place"], c["null"].astype(int), len(cat["values"]), 1) * f["scale"](cat, c)
            v = cramer(t)
            if v >= .15 and (cat["null"] & ~c["null"]).sum() + (~cat["null"]).sum() > .5 * f["m"]:
                mine.append((v, c, cat))
        mine.sort(key=lambda h: -h[0])
        hits += [h for i, h in enumerate(mine) if not any(follows(f, h[2], o[2]) and h[0] < o[0] + .03 for o in mine[:i])][:3]
    hits = sorted(hits, key=lambda h: -h[0])[:40]
    shares, whens = [], []
    for start in range(0, len(hits), 15):
        part = hits[start:start + 15]
        pairs = [(place_sql(cat), f"({c['sql']} IS NULL)") for _, c, cat in part]
        names = list(dict.fromkeys(x for p in pairs for x in p))
        for (v, c, cat), cells in zip(part, grouped(f, names, pairs)):
            rows, null = {}, {}
            who = dict(f["con"].execute(f"SELECT {place_sql(cat)}, {OWNERS} FROM {f['source']} GROUP BY 1").fetchall()) if f["owned"] else {}
            for at, is_null, k in cells:
                if at is not None:
                    rows[at], null[at] = rows.get(at, 0) + k, null.get(at, 0) + k * is_null
            all_rows = sum(k for *_, k in cells)
            all_null = sum(k for _, is_null, k in cells if is_null)
            like = {"like": f["together"][c["name"]]} if not f.get("joined") and c["name"] in f["together"] else {}
            shares.append({"column": c["name"], "when": cat["name"], "strength": min(v, 1.0), **like,
                           "shares": [[None if a == -2 else a, null[a] / rows[a], rows[a], *([who[a]] if who else [])] for a in sorted(rows, key=lambda a: (a < 0, a))]})
            for a in sorted(rows):
                other = (all_null - null[a]) / max(1, all_rows - rows[a])
                if a >= 0 and rows[a] >= f["least"] and null[a] >= HOLDS * rows[a] and other < .9:
                    whens.append({"column": c["name"], "when": cat["name"], "at": a, "share": null[a] / rows[a], "rows": rows[a], "else": other, **like})
    whens = whens[:60]
    places = {c["name"] if isinstance(c["name"], str) else tuple(c["name"]): c for c in f["columns"]}
    name_owners(f, [(x, is_sql(places[x["when"] if isinstance(x["when"], str) else tuple(x["when"])], x["at"])) for x in whens])
    return {"null_shares": shares, "null_when": whens}


def nulls_together(f):
    columns = [c for c in f["columns"] if f["least"] / 2 <= c["null"].sum() < f["m"]][:200]
    if len(columns) < 2 or f.get("joined"):
        return []
    null = np.stack([c["null"] for c in columns]).astype(float)
    both = null @ null.T
    alone = null.sum(1)
    alike = both / (alone[:, None] + alone - both) >= HOLDS
    groups, seen = [], set()
    for i in range(len(columns)):
        if i not in seen:
            group = [j for j in np.flatnonzero(alike[i]) if j not in seen]
            seen |= set(group)
            if len(group) > 1:
                groups.append([columns[j] for j in group])
                f["together"] |= {columns[j]["name"]: columns[group[0]]["name"] for j in group[1:]}
    return confirm(f, [({"columns": [c["name"] for c in g]}, " OR ".join(f"{c['sql']} IS NULL" for c in g), " AND ".join(f"{c['sql']} IS NULL" for c in g))
                       for g in groups])


# --- constants and thresholds ---

def targets_of(f):
    """What a rule can be about: a value of a category, or a number that many rows share."""
    for c in f["columns"]:
        if c["sort"] in ("time", "nested") or c["place"] is None or c["sort"] == "number" and c.get("copy"):
            continue
        rows = np.bincount(c["place"][c["place"] >= 0], minlength=len(c["marks"])) / max(1, (~c["null"]).sum())
        for at in np.argsort(-rows, kind="stable")[:6 if c["category"] else 4 if len(c["marks"]) <= 12 else 2]:
            if .005 <= rows[at] <= .995:
                yield c, int(at)


def aim(c, at):
    v = c["marks"][at]
    fixed = isinstance(v, (int, float))
    return {"column": c["name"], "is": v if fixed else None} | ({} if fixed else {"place": at})


def find_constants(f):
    """discount is 0 when channel is shop."""
    aims = {}
    for c, at in targets_of(f):
        aims.setdefault(id(c), (c, []))[1].append(at)
    hits = []
    for cat in categories(f):
        size = len(cat["values"])
        for c, spots in aims.values():
            if c is cat or not crosses(f, c, cat) or follows(f, cat, c):
                continue
            t = cross_table(cat["place"], c["place"], size, len(c["marks"])) * f["scale"](cat, c)
            rows, mine = t.sum(1), []
            for at in spots:
                good = t[:, at]
                for i in np.flatnonzero((rows[:size] >= max(f["least"] / 2, 10)) & (good[:size] >= HOLDS * rows[:size])):
                    share = good[i] / rows[i]
                    other = (good.sum() - good[i]) / max(1, rows.sum() - rows[i])
                    if other <= .9 and 1 - other >= 4 * (1 - share) and rows[i] * (1 - other) >= 10:
                        mine.append(((share - other) * np.sqrt(rows[i]), c, at, cat, int(i)))
            hits += sorted(mine, key=lambda h: -h[0])[:5]            # more of them: the joint shares say it better
    hits.sort(key=lambda h: -h[0])
    kept, per_column = [], {}
    for h in hits:
        if per_column.get(id(h[1]), 0) < 8:
            per_column[id(h[1])] = per_column.get(id(h[1]), 0) + 1
            kept.append(h)
    proposals = []
    for _, c, at, cat, i in kept[:60]:
        entry = aim(c, at) | {"when": cat["name"], "at": i, "text": f"{label(c)} is {say(c, at)} when {label(cat)} is {say(cat, i)}"}
        proposals.append((entry, f"{is_sql(cat, i)} AND {filled_sql(c)}", is_sql(c, at)))
    return confirm(f, proposals)


def find_limits(f):
    """shipping_fee is 0 when goods_total >= 75: a rule from a number or a time on."""
    turn = {}
    aims = [(turn.setdefault(id(c), itertools.count()), c, at) for c, at in targets_of(f)]
    aims = [(c, at) for _, _, c, at in sorted((next(n), i, c, at) for i, (n, c, at) in enumerate(aims))][:200]       # the most frequent value of each column first
    if not aims:
        return []
    hit = np.stack([c["place"] == at for c, at in aims], 1)
    known = np.stack([~c["null"] for c, _ in aims], 1)
    named = {c["name"] for c in categories(f)} if not f.get("joined") else set()
    hits = []
    for x in [c for c in sorted_by(f, "number", "time") if (c["facts"].get("distinct") or 0) > 2 and not c.get("copy")][:120]:
        if any(a == x["name"] and b in named for a, b in f["given"]):       # a rate that stands for its country
            continue
        order = np.argsort(x["x"], kind="stable")
        order = order[~np.isnan(x["x"][order])][::max(1, len(order) // 25_000)]
        if len(order) < 100:
            continue
        values = x["x"][order]
        step = max(1, len(order) // 10_000)
        block = np.arange(0, len(order), step) * 100 // len(order)
        edges = np.flatnonzero(np.r_[True, block[1:] != block[:-1]]) * step
        starts = np.flatnonzero(np.r_[True, block[1:] != block[:-1]])
        good, rows = (np.cumsum([part.sum(0, dtype=np.int32) for part in np.split(m[order[::step]], starts[1:])], 0) for m in (hit, known))
        gain = split_gain(good, rows) * [f["scale"](c, x) for c, _ in aims]
        for z in np.flatnonzero(gain.max(0) > 15):
            c, at = aims[z]
            if c is x or not crosses(f, c, x) or leads_to(f["explained"], id(c), id(x)) or leads_to(f["explained"], id(x), id(c)):
                continue
            near = int(np.argmax(gain[:, z]))
            start, end = edges[max(0, near - 1)], (edges.tolist() + [len(order)] * 3)[near + 2]
            g, r = np.cumsum(hit[order, z], dtype=float), np.cumsum(known[order, z], dtype=float)
            cut = start + int(np.argmax(split_gain(g[:, None], r[:, None], np.r_[values[1:] > values[:-1], False])[start:end, 0]))
            if cut + 1 >= len(order) or values[cut] == values[cut + 1] or r[cut] == 0 or r[-1] == r[cut]:
                continue
            low, high = g[cut] / r[cut], (g[-1] - g[cut]) / (r[-1] - r[cut])
            for above, pure, other in ((True, high, low), (False, low, high)):
                rows_pure = r[-1] - r[cut] if above else r[cut]
                always, never = pure >= .99 and other <= .9, pure <= .0005 and other >= .04
                # "never" about a number follows from the correlation, about a category from its spreads
                never = never and (x["sort"] == "time" or c["sort"] != "number" and (id(c), id(x)) not in f["spread"])
                if not (always or never) or rows_pure < f["least"] or rows_pure * abs(pure - other) < 25:
                    continue
                size = max(40, len(order) // 20)                 # a slow change is no threshold: the other side must differ at once
                beside = slice(max(0, cut + 1 - size), cut + 1) if above else slice(cut + 1, cut + 1 + size)
                k = known[order, z][beside].sum()
                if k and abs(hit[order, z][beside].sum() / k - pure) >= .5 * abs(other - pure):
                    hits.append((float(gain[near, z]), c, at, x, above, values[cut], values[cut + 1]))
                    break
    # total < 500 and goods_total < 417 part the rows nearly alike: people set round limits
    hits.sort(key=lambda h: -h[0] * (1.1 if h[3]["sort"] == "number" and abs(nice(h[6], 1) - h[6]) <= .001 * abs(h[6]) else 1))
    kept, per_column = [], {}
    for h in hits:
        mine = per_column.setdefault((id(h[1]), h[2] if len(h[1]["marks"]) != 2 or h[1]["sort"] == "number" else 0), [])      # of two values one says it all
        if h[3] not in mine and len(mine) < 2 and not any(related(f, x, h[3]) for x in mine) and len(kept) < 30:
            mine.append(h[3])
            kept.append(h)
    return confirm_limits(f, kept)


def split_gain(good, rows, allowed=None):
    """How much better two shares, below and above a cut, tell the rows than one share does."""
    good, rows = good.astype(float), rows.astype(float)

    def doubt(g, n):
        with np.errstate(all="ignore"):
            p = g / n
            return np.nan_to_num(-(g * np.log(p)), nan=0) + np.nan_to_num(-((n - g) * np.log1p(-p)), nan=0)
    gain = doubt(good[-1:], rows[-1:]) - doubt(good, rows) - doubt(good[-1:] - good, rows[-1:] - rows)
    return gain if allowed is None else np.where(allowed[:, None], gain, -1)


def roundest(low, high):
    """The roundest number t with low < t <= high."""
    size = 10.0 ** np.ceil(np.log10(max(abs(low), abs(high), 1e-9)))
    while size > 1e-9:
        for part in (1, .5, .25, .2):
            t = np.floor(high / (size * part) + 1e-9) * size * part
            if t > low + 1e-12 * abs(low):
                return nice(t, 12)
        size /= 10
    return float(high)


def cuts_near(hit):
    """Up to three ways to write a threshold that hold in the sample, the roundest first."""
    _, c, at, x, above, low, high = hit
    if x["sort"] == "time":
        t = datetime(1970, 1, 1) + timedelta(seconds=float(high))
        starts = [datetime(t.year, t.month, 1), datetime(t.year, t.month, t.day), t.replace(minute=0, second=0, microsecond=0)]
        values = [(v - datetime(1970, 1, 1)).total_seconds() for v in starts] + [float(high)]
    else:
        values = [nice(high, 1), nice(low, 1), nice(high, 2), nice(low, 2), nice(high, 3), nice(low, 3), roundest(low, high), float(high), float(low)]
    known = ~np.isnan(x["x"]) & ~c["null"]
    v, is_it = x["x"][known], c["place"][known] == at
    tried = []
    for value in dict.fromkeys(values):
        for op, side in ((">=", v >= value), (">", v > value)) if above else (("<", v < value), ("<=", v <= value)):
            if 0 < side.sum() < len(side):
                tried.append((op, value, is_it[side].mean(), is_it[~side].mean()))
    if not tried:
        return []
    return [(op, value) for op, value, *_ in clean_cuts(tried)][:3]


def clean_cuts(tried):
    """tried: [(op, value, share on this side, share on the other)] -> those about as clean as the best."""
    best = max(abs(share - other) for *_, share, other in tried)
    pure = max(max(share, 1 - share) for *_, share, _ in tried)
    return [t for t in tried if max(t[2], 1 - t[2]) >= pure - .0001 and abs(t[2] - t[3]) >= .985 * best]


def confirm_limits(f, hits):
    todo = [(h, cuts_near(h)) for h in hits]
    conditions = []
    for (_, c, at, x, *_), cuts in todo:
        for op, value in cuts:
            base, side = f"({x['x_sql']}) IS NOT NULL AND {filled_sql(c)}", f"({x['x_sql']}) {op} {value!r}::DOUBLE"
            conditions += [f"{base} AND {side} AND {w}" for w in ("true", is_sql(c, at))] + [f"{base} AND NOT ({side}) AND {w}" for w in ("true", is_sql(c, at))]
    counts = iter(count_all(f, conditions))
    out, sides = [], []
    for (_, c, at, x, *_), cuts in todo:
        tried = []
        for op, value in cuts:
            rows, good, others, good_others = (next(counts) for _ in range(4))
            if min(rows, others) >= f["least"]:
                tried.append((op, value, good / rows, good_others / others, rows, others))
        if not tried:
            continue
        op, value, share, other, rows, others = next(t for t in tried if t[:4] in clean_cuts([t[:4] for t in tried]))
        if .0005 < share < .99:
            continue
        shown = plain(value, x) if x["sort"] == "time" else int(value) if value == int(value) else value
        out.append(aim(c, at) | {"when": x["name"], "op": op, "value": shown, "share": share, "rows": rows, "else": other, "rows_else": others,
                                 "text": f"{label(c)} is {'never ' if share < .5 else ''}{say(c, at)} when {label(x)} {op} {shown}"})
        base, side = f"({x['x_sql']}) IS NOT NULL AND {filled_sql(c)}", f"({x['x_sql']}) {op} {value!r}::DOUBLE"
        sides.append((f"{base} AND {side}", f"{base} AND NOT ({side})"))
    for field, i in (("owners", 0), ("owners_else", 1)):
        name_owners(f, [(entry, both[i]) for entry, both in zip(out, sides)], field)
    return sorted(out, key=lambda x: x["share"] < .5)


# --- shares and medians in bands of a number, hidden columns that matter ---

def find_bands(f, said):
    """Who books more than 30 days ahead misses three times as often: the share of a value, or the median of a number, inside bands of another number.

    Only what no other rule says: a threshold is a limit, an even rise is a correlation.
    """
    speaks = lambda c: f["block"].get(id(c), (0, True))[1]      # one column for its whole block
    numbers = [c for c in sorted_by(f, "number") if (c["facts"].get("distinct") or 0) > 10 and not c.get("copy") and speaks(c)][:40]
    by = [{"name": c["name"], "x": c["x"], "x_sql": c["x_sql"], "column": c, "known": ()} for c in numbers]
    times = {c["name"]: c for c in sorted_by(f, "time")}
    for first, then, known in f["gaps"]:
        a, b = times[first], times[then]
        by.append({"name": {"first": first, "then": then, "unit": "day"}, "x": np.floor(b["x"] / 86400) - np.floor(a["x"] / 86400),
                   "x_sql": f"(floor(({b['x_sql']}) / 86400) - floor(({a['x_sql']}) / 86400))", "column": None, "known": known})
    shares = [(c, at) for c, at in targets_of(f) if c["category"] and len(c["values"]) <= 12 and .01 <= (c["place"] == at).sum() / max(1, (~c["null"]).sum()) <= .9][:60]
    hits = []
    for x in by:
        order = np.argsort(x["x"], kind="stable")
        order = order[~np.isnan(x["x"][order])]
        if len(order) < 10 * f["least"]:
            continue
        v = x["x"][order]
        for c, at in shares:
            if x["column"] is c or c["name"] in x["known"] or x["column"] and ((x["name"], c["name"]) in said or (id(c), id(x["column"])) in f["spread"] or follows(f, x["column"], c)):
                continue
            use = ~c["null"][order]
            hit = (c["place"][order] == at)[use].astype(float)
            cuts = cut_bands(v[use], hit, lambda g, n, last: split_gain(np.r_[g, last[0]][:, None], np.r_[n, last[1]][:, None])[:-1, 0], 15, f["least"])
            if cuts:
                parts = np.searchsorted(cuts, v[use], "right")
                n = np.bincount(parts, minlength=len(cuts) + 1)
                level = np.bincount(parts, hit, minlength=len(cuts) + 1) / np.maximum(n, 1)
                p = hit.mean()
                strength = float((n * (level - p) ** 2).sum() / len(hit) / (p * (1 - p)))
                if level.max() - level.min() >= .05 and level.max() >= 1.5 * level.min() and strength >= .01:
                    hits.append((strength, c, at, x, cuts))
        for c in numbers:
            if x["column"] is c or x["column"] and (related(f, c, x["column"]) or any({id(c), id(x["column"])} <= s for s in f["told"])):
                continue
            use = ~np.isnan(c["x"][order])
            if use.sum() < 10 * f["least"]:
                continue
            y = ranked(c["x"][order][use])
            cuts = cut_bands(v[use], y, lambda g, n, last: g ** 2 / n + (last[0] - g) ** 2 / np.maximum(last[1] - n, 1) - last[0] ** 2 / last[1], 2, f["least"])      # ranks have a variance of 1/12
            if cuts:
                parts = np.searchsorted(cuts, v[use], "right")
                n = np.bincount(parts, minlength=len(cuts) + 1)
                level = np.bincount(parts, y, minlength=len(cuts) + 1) / np.maximum(n, 1)
                strength = float((n * (level - y.mean()) ** 2).sum() / len(y) * 12)
                even = np.corrcoef(ranked(v[use]), y)[0, 1] ** 2
                if strength >= .1 and strength - even >= .05:
                    hits.append((strength, c, None, x, cuts))
    hits.sort(key=lambda h: -h[0])
    out, seen, per_column = [], set(), {}
    for strength, c, at, x, cuts in hits:
        pair = frozenset((id(c), id(x["column"] or x)))
        if pair in seen or per_column.get(id(c), 0) >= 2 or len(out) >= 12:      # said once for two columns
            continue
        seen.add(pair)
        per_column[id(c)] = per_column.get(id(c), 0) + 1
        spot = f"CASE {' '.join(f'WHEN x < {cut!r}::DOUBLE THEN {i}' for i, cut in enumerate(cuts))} ELSE {len(cuts)} END"
        value = f"avg({is_sql(c, at)}::INTEGER)" if at is not None else f"median({c['x_sql']})"
        rows = f["con"].execute(f"SELECT {spot} AS i, {value}, count(*){f', {OWNERS}' if f['owned'] else ''} FROM (SELECT *, {x['x_sql']} AS x FROM {f['source']}) "
                                f"WHERE x IS NOT NULL AND {filled_sql(c)} GROUP BY 1 ORDER BY 1").fetchall()
        edges = [None, *(shown_cut({"sort": "number"}, cut) for cut in cuts), None]
        groups = [{"from": edges[r[0]], "below": edges[r[0] + 1], "share" if at is not None else "median": r[1], "rows": r[2], **owner_part(f, r, -1)} for r in rows if r[2] >= f["least"]]
        if len(groups) > 1:
            out.append((aim(c, at) if at is not None else {"column": c["name"]}) | {"measure": "share" if at is not None else "median", "by": x["name"], "strength": strength, "groups": groups})
    return out


def cut_bands(v, y, gain_of, enough, least, most=4):
    """Round limits that part y, sorted by v, into up to five bands of different level."""
    cuts, open_ = [], [(0, len(v))]
    small = max(least, len(v) // 50)
    while open_ and len(cuts) < most:
        best = None
        for start, end in open_:
            if end - start < 2 * small:
                continue
            at = np.unique(np.linspace(start + small, end - small, 60).astype(int))
            at = np.unique(np.searchsorted(v, v[at], "left"))       # a limit lies between two values
            at = at[(at >= start + small) & (at <= end - small)]
            if not len(at):
                continue
            total = np.r_[0, np.cumsum(y[start:end])]
            gain = gain_of(total[at - start], (at - start).astype(float), (total[-1], float(end - start)))
            i = int(np.argmax(gain))
            if gain[i] >= enough and (best is None or gain[i] > best[0]):
                near = at[gain >= .97 * gain[i]]              # of limits that are about as good the roundest
                best = float(gain[i]), start, end, float(roundest(v[max(near.min() - 1, 0)], v[near.max()]))
        if not best:
            break
        _, start, end, cut = best
        middle = int(np.searchsorted(v, cut, "left"))
        if middle in (start, end):
            break
        cuts.append(cut)
        open_ = [x for x in open_ if x != (start, end)] + [(start, middle), (middle, end)]
    return sorted(cuts)


def find_hidden(f):
    """Which columns depend on one whose values are never shown, such as a diagnosis. Only that they do."""
    out = []
    for h in [c for c in f["columns"] if c["kind"] in ("health", "code") and 2 <= (c["facts"].get("distinct") or 0) <= 100 and not c["category"]][:20]:
        _, place = np.unique(h["hash"], return_inverse=True)
        place = np.where(h["null"], -1, place)
        size = int(place.max()) + 1
        mine = [(cramer(cross_table(place, c["place"], size, len(c["values"]))), c) for c in categories(f) if not follows(f, h, c) and not follows(f, c, h)]
        for c in [c for c in sorted_by(f, "number") if (c["facts"].get("distinct") or 0) > 2 and not c["category"]][:60]:
            if not follows(f, h, c) and not follows(f, c, h):
                mine.append((float(rank_share(ranked(c["x"])[None, :], place, size)[0]), c))
        mine = sorted((m for m in mine if m[0] >= .3), key=lambda m: -m[0])[:5]
        out += [{"column": c["name"], "on": h["name"], "strength": min(1.0, v), "rows": int((~h["null"] & ~c["null"]).sum())} for v, c in mine]
    return out


# --- order of keys, things ---

def find_follows(f):
    """A key that grows with a time."""
    if f.get("joined"):
        return []
    keys = [c for c in f["columns"] if c["kind"] == "key"][:3]
    times = [c for c in sorted_by(f, "time") if c["null"].mean() < .5][:8]
    out = []
    for key in keys if times else []:
        got = f["con"].execute(f"SELECT {', '.join(t['x_sql'] for t in times)} FROM {f['sample']} WHERE {key['sql']} IS NOT NULL ORDER BY {key['sql']}").fetchnumpy()
        shares = []
        for x in got.values():
            x = np.ma.filled(x.astype(float), np.nan)
            x = x[~np.isnan(x)]
            shares.append((x[1:] >= x[:-1]).mean() if len(x) > f["least"] and np.ptp(x) > 0 else 0)
        best = int(np.argmax(shares))
        if shares[best] >= .9:
            t = times[best]
            rows, good = f["con"].execute(f"SELECT count(*), count(*) FILTER (WHERE t >= before) FROM (SELECT t, lag(t) OVER (ORDER BY k) AS before FROM "
                                          f"(SELECT {key['sql']} AS k, {t['x_sql']} AS t FROM {f['source']}) WHERE k IS NOT NULL AND t IS NOT NULL) WHERE before IS NOT NULL").fetchone()
            if rows >= f["least"] and good >= .8 * rows:
                out.append({"column": key["name"], "follows": t["name"], "share": good / rows, "rows": rows})
    return out


def find_groups(f):
    """Columns that tell about one person: the mail holds the name."""
    mails = [c for c in f["columns"] if c["kind"] == "mail"][:3]
    names = [c for c in f["columns"] if c["kind"] == "person"][:6]
    if f.get("joined") or not mails or not names:
        return []
    plain_text = lambda c: f"strip_accents(lower({c['sql']}))"
    proposals = []
    for mail in mails:
        local = f"split_part({plain_text(mail)}, '@', 1)"
        for name in names:
            words = f"list_filter(string_split_regex({plain_text(name)}, '[^\\p{{L}}]+'), lambda w: length(w) > 1)"
            holds_name = f"len(list_filter({words}, lambda w: contains({local}, w))) = len({words})"
            proposals.append(({"mail": mail["name"], "name": name["name"]}, f"{mail['sql']} IS NOT NULL AND len({words}) > 0", holds_name))
    good = confirm(f, proposals, .5)
    out = []
    for mail in mails:
        mine = [x for x in good if x["mail"] == mail["name"]]
        if mine:
            worst = min(mine, key=lambda x: x["share"])
            out.append({"kind": "person", "columns": [x["name"] for x in mine] + [mail["name"]], "share": worst["share"], "rows": worst["rows"]})
    return out
