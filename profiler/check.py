"""Compares real tables with made ones, and with the anonymised copy.

Runs where the real data is. The result holds figures, names of tables and columns, and places of
categories, never a real value. Spreads and pairs are measured on samples, faults, relations and
rules on all rows.
"""
import json
import math
import re
from collections import Counter
from functools import cache

import duckdb
import numpy as np

from .facts import NUMBER_TYPES, PERSONAL, facts, number, percent, quote, shares_of
from .fakes import COINED, coin, own_words
from .given import as_text
from .kinds import AMOUNTS, COUNTS, MEASURES, THINGS, TIMES, _hints, could_be_persons, looks_personal, words
from .safety import clean_profile, close_type, may_stay, two
from .sources import read_sql

SAMPLE = 50_000           # rows per table for spreads and pairs
NEAR, NEAR_FROM = 500, 20_000    # rows whose nearest real row is searched, and rows searched in
TEXTS = 200_000           # rows per table in which free text is searched for names
RULES = 150               # rules tried, strongest first
WORDS = ["very close", "close", "differs"]
NOT_KEPT = ["Patterns across three or more columns at once, unless a rule names them.",
            "The order of rows, beyond what a sequence or a running total asks for.",
            "The meaning of long texts: only their length and pattern are kept.",
            "Rare cases: anything held by only a few rows is missing in made rows on purpose."]


def check(con, real, made, profile=None):
    """real, made: {table: view}. Without an open profile the real tables are measured first."""
    profile, _ = with_keys(con, real, measured(con, real, profile))
    result = start(con, real, made, profile, "made rows")
    for t in both(result):
        sides = result["_sides"][t] = Sides(con, t, real[t], made[t], profile["tables"][t], result["_closed"]["tables"][t])
        columns_alike(sides, result)
        repeated(sides, result)
        pairs_alike(sides, result)
    relations_alike(con, real, made, profile, result)
    rules_alike(con, real, made, profile, result)
    time_alike(con, real, made, profile, result)
    result["useful"] = queries(con, profile, result) + models(result)
    result["safe"] = found_again(con, real, made, profile, result["_closed"]) + nearest(result)
    return finish(result)


def check_copy(con, real, made, profile, keep=()):
    """The anonymised copy: one row for one row, so counts, nulls and joins must be equal, not only near."""
    profile = measured(con, real, profile)
    profile, disguised = with_keys(con, real, profile)
    result = start(con, real, made, profile, "anonymised copy")
    for t in both(result):
        sides = result["_sides"][t] = Sides(con, t, real[t], made[t], profile["tables"][t], result["_closed"]["tables"][t], copy=True)
        result["lost"] += [f"{t}.{c}: {len(places)} rare value{"s" * (len(places) > 1)} became \"other\"." for c, places in sides.gone.items() if places]
        if sides.rows[0] != sides.rows[1]:
            add(result, "tables", t, [], "number of rows", *sides.rows, 1, "differs", must=True)
        columns_alike(sides, result, exact=True)
        repeated(sides, result)
        same_numbers(sides, result)
        pairs_alike(sides, result)
    relations_alike(con, real, made, profile, result, exact=True)
    same_joins(con, real, made, profile, result)
    rules_alike(con, real, made, profile, result)
    result["safe"] = found_again(con, real, made, profile, result["_closed"], disguised)
    result["undecided"] = undecided(con, real, made, profile, keep)
    result["small_groups"] = small_groups(con, made, profile, result)
    result["note"] = "One row stands for one real row. Such data usually stays personal data by law, also without names: a rare row can be recognised."
    return finish(result)


def found_again(con, real, made, profile, closed, disguised=None, words=(), without=frozenset()):
    """What is real in the made rows, or with `disguised` in a copy. A table that the source does not have cannot be compared: it fails."""
    out = [safe("table", t, [], count(con, v), 0, False, "this table is not in the source, so nothing in it was compared") for t, v in made.items() if t not in profile["tables"]]
    for t, info in profile["tables"].items():
        if t in made:
            there = {c.lower(): c for c, *_ in con.execute(f"DESCRIBE SELECT * FROM {made[t]}").fetchall()}
            known = {c.lower(): c for c in info["columns"]}
            out += [safe("column", t, [c], count(con, made[t]), 0, False, "this column is not in the source, so it was not compared") for k, c in there.items() if k not in known]
            out += [safe("column", t, [c], count(con, real[t]), 0, False, "this column of the source is missing in the copy") for k, c in known.items() if k not in there and disguised is not None and (t, c) not in without]
    out += personal_again(con, real, made, profile, disguised) + names_again(con, real, made, profile, closed)
    if disguised is None:
        out += rows_again(con, real, made, profile) + rare_again(con, real, made, profile)
    else:
        out += rare_again(con, real, made, profile, ("text", "url", "category")) + values_stay(con, real, made, profile)
    known = {(s["table"], *s["columns"]) for s in out if not s["passed"]}
    return out + [s for s in words_again(con, real, made, profile, closed, words) if (s["table"], *s["columns"]) not in known]


def leaks(con, real, made, profile, copy, words=(), without=frozenset()):
    """Only the part of the check that looks for real values, for the label of an output. words: somebody said that they belong to no company."""
    profile, disguised = with_keys(con, real, profile)
    return found_again(con, real, made, profile, clean_profile(profile, {}), disguised if copy else None, words, without)


# --- the frame ---

def undecided(con, real, made, profile, keep=()):
    """Number columns of a copy whose real values stay although they can be numbers of persons or accounts. Neither name nor
    shape can settle it, so somebody has to: [{where, values, text}]."""
    out, keep = [], {k.lower() for k in keep}
    linked = {(b["from"][0], c) for b in profile.get("between") or [] for c in b["from"][1:]}
    columns = [(t, c, x) for t, i in profile["tables"].items() for c, x in i["columns"].items()]
    keys = [(t, c, x) for t, c, x in columns if x["kind"] == "key" and (x.get("distinct") or 0) >= 20 and family(x["type"]) == "number"]
    for t in made.keys() & profile["tables"].keys():
        for c, (size, zero, _) in times_in_numbers(con, real[t], (cols := profile["tables"][t]["columns"])).items():
            if {c.lower(), f"{t}.{c}".lower()} & keep or c not in [n for n, *_ in con.execute(f"DESCRIBE SELECT * FROM {made[t]}").fetchall()]:
                continue
            v = f"TRY_CAST({read_sql(c, cols[c])} AS DOUBLE)"
            ends = [con.execute(f"SELECT min(v), max(v) FROM (SELECT {v} AS v FROM {x[t]}) WHERE isfinite(v) AND v <> 0").fetchone() for x in (real, made)]
            if ends[0] == ends[1] or dates_stay(con, real[t], made[t], f"make_timestamp(CASE WHEN {v} / {size} - {zero} BETWEEN 1 AND 60000 THEN (({v} / {size} - {zero}) * 86400000000)::BIGINT END)"):
                out.append({"where": f"{t}.{c}", "values": two(cols[c].get("distinct") or 0), "text": "different numbers stay real and look like times since 1970. One known time gives away how far all others moved"})
    for t, c, x in columns:
        how = (x.get("read_as") or {}).get("as")
        if t not in made or (t, c) in linked or x["kind"] not in ("number", "amount", "count", "category") or (x.get("distinct") or 0) < 20 or {c.lower(), f"{t}.{c}".lower()} & keep \
                or how in ("date", "timestamp") or family(x["type"]) != "number" and how != "number":
            continue
        there = {n.lower() for n, *_ in con.execute(f"DESCRIBE SELECT * FROM {made[t]}").fetchall()}
        if c.lower() not in there or f"{t}.{c}" in [x["where"] for x in out]:
            continue
        side = lambda v: f"(SELECT DISTINCT TRY_CAST({read_sql(c, x)} AS DOUBLE) AS v FROM {v} WHERE {quote(c)} IS NOT NULL)"
        n, whole, digits, same, even, low, high, stay = con.execute(f"""SELECT count(*), avg((v = trunc(v))::INT), median(length(abs(v)::HUGEINT::VARCHAR)), avg((length(abs(v)::HUGEINT::VARCHAR) = (SELECT mode(length(abs(v)::HUGEINT::VARCHAR)) FROM {side(real[t])} WHERE isfinite(v) AND abs(v) < 1e30))::INT), avg((v % 10 = 0)::INT) > .5, min(v), max(v),
            avg((v IN (SELECT v FROM {side(made[t])} WHERE v IS NOT NULL))::INT) FROM {side(real[t])} WHERE isfinite(v) AND abs(v) < 1e30""").fetchone()
        if not n or whole < .95 or stay < .5:                 # one wrong booking with cents does not make accounts to amounts
            continue
        named = _hints(c)[1] & (COUNTS | MEASURES | AMOUNTS | TIMES)
        if digits >= 6 and not even and (same >= .8 or not named and x["distinct_share"] >= .9):          # accounts are of one length, amounts of many
            out.append({"where": f"{t}.{c}", "values": two(n), "text": "different whole numbers stay real: amounts, or numbers of accounts or customers?"})
            continue
        for k, d, y in keys:
            if (k, d) == (t, c) or n > 1.2 * y["distinct"]:
                continue
            hit, first, last = con.execute(f"SELECT (SELECT avg((v IN (FROM {side_of(real[k], d)}))::INT) FROM {side(real[t])}), min(v), max(v) FROM {side_of(real[k], d)}").fetchone()
            if (hit or 0) >= .95 and high - low >= .5 * (last - first) and (not named or first >= 1000 and hit >= .99):          # quantities hit the keys 1 to 600, but no amount lies in 10001 to 10600 by chance
                out.append({"where": f"{t}.{c}", "values": two(n), "text": f"different whole numbers stay real, and all of them could be keys of {k}.{d}"})
                break
    return out


DAYS_IN = [(86_400, 0), (86_400_000, 0), (86_400_000_000, 0), (86_400_000_000_000, 0), (1440, 0), (24, 0), (1, 0), (1, 25_569)]          # seconds to nanoseconds, minutes, hours and days since 1970, days as Excel counts them


def times_in_numbers(con, view, columns):
    """{column: (numbers of one day, days before 1970, sure)} for number columns that hold times. The values decide: nearly all lie between
    1990 and 2050. Sure when the name says it too, or when they go along with a time of the same row; minutes, hours and days only with such a time."""
    reads = lambda c: (columns[c].get("read_as") or {}).get("as")
    numbers = {c: f"({read_sql(c, x)})::DOUBLE" for c, x in columns.items() if reads(c) == "number" or not reads(c) and family(x["type"]) == "number"}
    clocks = [f"epoch(({read_sql(c, x)})::TIMESTAMP) / 86400" for c, x in columns.items() if x["kind"] != "birth_date" and (reads(c) in ("date", "timestamp") or family(x["type"]) == "time")]
    day = lambda c, how: f"({numbers[c]} / {how[0]} - {how[1]})"
    asked = [(c, how, *((6944, 46_296) if set(words(c)) & TIMES and how[0] >= 86_400 else (7305, 29_220))) for c in numbers for how in DAYS_IN if how[0] >= 86_400 or clocks]
    if not asked:
        return {}
    shares = con.execute(f"SELECT {', '.join(f'avg(({day(c, how)} BETWEEN {low} AND {high})::INT) FILTER (isfinite({numbers[c]}) AND {numbers[c]} <> 0)' for c, how, low, high in asked)} FROM {view}").fetchone()
    fits = [(c, how) for (c, how, *_), share in zip(asked, shares) if (share or 0) >= .95]
    out = {c: (*how, bool(set(words(c)) & TIMES)) for c, how in fits if how[0] >= 86_400}
    beside = clocks + [day(c, how[:2]) for c, how in out.items() if how[2]]
    while beside and (left := [(c, how) for c, how in fits if not out.get(c, (0, 0, False))[2]]):
        found = con.execute("SELECT " + ", ".join(f"coalesce(avg((abs({day(c, how)} - {d}) <= 31)::INT) FILTER (isfinite({d}) AND isfinite({numbers[c]}) AND {numbers[c]} <> 0), 0), count({d} + {numbers[c]})" for c, how in left for d in beside[:12]) + f" FROM {view}").fetchone()
        near = iter(zip(found[::2], found[1::2]))
        new = {c: (*how, True) for c, how in left for share, n in [next(near) for _ in beside[:12]] if share >= .9 and n >= (3 if how[0] >= 86_400 else 20)}
        out |= new
        beside = [day(c, how[:2]) for c, how in new.items()]
    return out


def moved_numbers(con, views, profile):
    """Columns of a copy with links or without that move like the dates, though their type is a number."""
    return {(t, c) for t, i in profile["tables"].items() if t in views for c, how in times_in_numbers(con, views[t], i["columns"]).items() if how[2]}


def coded_by_shape(profile):
    """Number columns that a copy replaces by codes although their name does not say that they are keys or accounts."""
    linked = {(b["from"][0], c) for b in profile.get("between") or [] for c in b["from"][1:]}
    return [f"{t}.{c}" for t, i in profile["tables"].items() for c, x in i["columns"].items()
            if x["kind"] in ("key", "id", "code") and family(x["type"]) == "number" and "name" not in (x.get("why") or "") and (t, c) not in linked]


def unknown_columns(profile, names_):
    known = {x for t, i in profile["tables"].items() for c in i["columns"] for x in (c.lower(), f"{t}.{c}".lower())}
    return [n for n in names_ if n.lower() not in known]


def side_of(view, column):
    return f"(SELECT DISTINCT {quote(column)}::DOUBLE AS v FROM {view} WHERE {quote(column)} IS NOT NULL)"


def clock_columns(con, real, profile):
    """Columns with a time of the day: a copy moves whole days, so the clock stays."""
    out = []
    for t, i in profile["tables"].items():
        for c, x in i["columns"].items():
            if x["kind"] not in PERSONAL and (x["type"].upper().startswith("TIME") or (x.get("read_as") or {}).get("as") == "timestamp"):
                if con.execute(f"SELECT coalesce(bool_or(v <> TIME '00:00'), false) FROM (SELECT TRY_CAST({read_sql(c, x)} AS TIME) AS v FROM {real[t]})").fetchone()[0]:
                    out.append(f"{t}.{c}")
    return out


def measured(con, real, profile, same=()):
    if profile and not profile.get("anonymized"):
        return profile
    from .profile import profile_sources
    return profile_sources(con, real, {"least": (profile or {}).get("least", 20), "sample": None, "anonymize": False, "keep": [], "hide": [], "same": same})


def with_keys(con, real, profile):
    """Columns that hold the keys of another table count as keys, whatever the profile took them for: made rows and copies have other keys there."""
    disguised = keys_in_disguise(con, real, profile)
    if disguised:
        profile = json.loads(json.dumps(profile))
        for t, c in disguised:
            profile["tables"][t]["columns"][c]["kind"] = "id"
    return profile, disguised


def start(con, real, made, profile, what):
    result = {"what": what, "copy": what == "anonymised copy", "alike": [], "useful": [], "safe": [], "tables": {}, "not_kept": NOT_KEPT, "_sides": {}, "_changed": {}, "lost": [], "_closed": clean_profile(profile, {}),
              "samples": {"spreads and pairs": SAMPLE, "nearest rows": NEAR, "searched in": NEAR_FROM, "free text": TEXTS, "rules": RULES}}
    for t in profile["tables"]:
        a = count(con, real[t])
        b = count(con, made[t]) if t in made else None
        result["tables"][t] = {"real": a, "made": b}
        if b is None:
            add(result, "tables", t, [], "table is missing", a, None, 1, "differs", must=True)
        elif a and not b:
            add(result, "tables", t, [], "table is empty", a, 0, 1, "differs", must=True)
    for t in made:
        if t not in profile["tables"]:
            add(result, "tables", t, [], "table that the real data does not have", None, count(con, made[t]), 0, "close")
    return result


def both(result):
    return [t for t, n in result["tables"].items() if n["real"] and n["made"]]


def count(con, view):
    return con.execute(f"SELECT count(*) FROM {view}").fetchone()[0]


def add(result, group, table, columns, measure, real, made, distance, word, must=False, text=None):
    """One comparison. `must`: this alone makes the whole result `differs`."""
    result["alike"].append({"group": group, "table": table, "columns": list(columns), "measure": measure, "real": rounded(real), "made": rounded(made),
                            "distance": rounded(distance), "word": word, "must": bool(must and word == "differs"), "text": text})


def rounded(x):
    """Three digits that matter; shares near 0 and 1 stay apart from them."""
    if x is None or isinstance(x, (str, bool, int)):
        return x
    x = float(x)
    if not math.isfinite(x):
        return None
    if .9 < x < 1:
        return 1 - float(f"{1 - x:.2g}")
    return float(f"{x:.3g}")


def finish(result):
    del result["_sides"], result["_closed"], result["_changed"]
    groups = {}
    for item in result["alike"]:
        groups.setdefault(item["group"], []).append(item)
    if result["useful"]:
        groups["useful"] = result["useful"]
    summary = {}
    for name, items in groups.items():
        n = {w: sum(i["word"] == w for i in items) for w in WORDS}
        word = "differs" if n["differs"] > .15 * len(items) or any(i.get("must") for i in items) else "very close" if not n["differs"] and n["very close"] >= .8 * len(items) else "close"
        summary[name] = {"word": word, **{w.replace(" ", "_"): k for w, k in n.items()}, "of": len(items)}
    result["summary"] = summary
    result["alike_word"] = max((s["word"] for s in summary.values()), key=WORDS.index, default="very close")
    result["safe_passed"] = all(s["passed"] for s in result["safe"])
    result["passed"] = result["safe_passed"] and result["alike_word"] != "differs"
    worst = sorted((i for i in result["alike"] if i["word"] == "differs"), key=lambda i: (not i["must"], -(i["distance"] or 0)))
    result["most_different"] = [sentence(i) for i in worst[:12]]
    differ = sum(s["differs"] for s in summary.values())
    safe = "No real value or row found again" if result["safe_passed"] else "NOT SAFE: real values or rows found again"
    result["verdict"] = f"{safe}. Alike: {result['alike_word']}, {differ} of {sum(s['of'] for s in summary.values())} comparisons differ."
    return result


def sentence(i):
    names = i["table"] + ("." + " and ".join(i["columns"]) if i["columns"] else "")
    show = percent if isinstance(i["real"], float) and isinstance(i["made"], float) and 0 <= min(i["real"], i["made"]) and max(i["real"], i["made"]) <= 1 and i["measure"] not in ("rank correlation",) else show_plain
    return f"{names}: {i['text'] or i['measure']}" + (f" (real {show(i['real'])}, made {show(i['made'])})" if i["real"] is not None or i["made"] is not None else f" (distance {number(i['distance'])})")


def show_plain(x):
    return "none" if x is None else x if isinstance(x, str) else number(x)


# --- how near is near ---

MANY = 4.                      # a check makes hundreds of comparisons: at 4 times the spread of chance, less than one in 100 checks has a false one


def word(distance, near, far, noise=0.):
    """Small tables differ by chance alone, so chance widens both limits."""
    return WORDS[0] if distance <= max(near, noise) else WORDS[1] if distance <= max(far, 1.5 * noise) else WORDS[2]


def share_word(r, m, nr, nm):
    """Two shares. Near 0 and 1 the ratio decides: 0.4 % orphans and none at all are not the same."""
    if r is None or m is None:
        return WORDS[0] if r == m else WORDS[2]
    d, p = abs(r - m), (r * nr + m * nm) / max(nr + nm, 1)
    noise = 3 * math.sqrt(max(p * (1 - p), 0) * (1 / max(nr, 1) + 1 / max(nm, 1)))
    if d <= noise:
        return WORDS[0] if d <= .05 else WORDS[1]
    a, b = (r, m) if r < .5 else (1 - r, 1 - m)
    low, high = sorted((max(a, 0), max(b, 0)))
    if d > .1 or (d >= .001 and low == 0) or (d >= .002 and high > 2 * low):
        return WORDS[2]
    return WORDS[1] if d > .03 or high > 1.25 * low else WORDS[0]


def ks(a, b):
    """The biggest distance between two cumulated spreads, and what chance gives."""
    if not len(a) or not len(b):
        return (0. if len(a) == len(b) else 1.), 0.
    a, b = np.sort(a), np.sort(b)
    x = np.concatenate([a, b])
    d = np.abs(np.searchsorted(a, x, "right") / len(a) - np.searchsorted(b, x, "right") / len(b)).max()
    return float(d), 1.36 * math.sqrt(1 / len(a) + 1 / len(b))


def ks_counts(a, b):
    """The same for lists of (value, how often)."""
    get = lambda pairs: (np.array([float(v) for v, _ in pairs]), np.array([float(k) for _, k in pairs]))
    (x, n), (y, m) = get(a), get(b)
    if not len(x) or not len(y):
        return (0. if len(x) == len(y) else 1.), 0.
    points = np.unique(np.concatenate([x, y]))
    cum = lambda v, k: np.array([k[v <= p].sum() for p in points]) / k.sum() if len(points) < 5000 else np.interp(points, np.sort(v), np.cumsum(k[np.argsort(v)]) / k.sum())
    return float(np.abs(cum(x, n) - cum(y, m)).max()), 1.36 * math.sqrt(1 / n.sum() + 1 / m.sum())


def shares_apart(a, b):
    """Half the sum of the differences of two lists of counts, and what chance gives."""
    a, b = np.asarray(a, float), np.asarray(b, float)
    if not a.sum() or not b.sum():
        return (0. if a.sum() == b.sum() else 1.), 0.
    p, q = a / a.sum(), b / b.sum()
    pool = (a + b) / (a.sum() + b.sum())
    each = np.sqrt(pool * (1 - pool) * (1 / a.sum() + 1 / b.sum()))
    return float(np.abs(p - q).sum() / 2), total_noise(each) / 2


def total_noise(each):
    """What chance adds up to in 95 of 100 cases, for a sum of distances with these standard deviations: 1.96 of one, 0.8 each of very many."""
    return float(.8 * each.sum() + 1.16 * np.sqrt((each ** 2).sum()))


def by_shuffle(distance, a, b):
    """What chance gives where no formula does: the rows of both sides are thrown together and dealt out again. 19 times, so the biggest is the 95 % point.
    a, b: lists of arrays with one entry for each row."""
    both, n, rng = [np.concatenate(x) for x in zip(a, b)], len(a[0]), np.random.default_rng(1)
    deals = [rng.permutation(len(both[0])) for _ in range(19)]
    return np.max([distance([x[d[:n]] for x in both], [x[d[n:]] for x in both]) for d in deals], axis=0)


# --- one table on both sides ---

def show_type(type_):
    """A type without the values of an ENUM and the names inside a STRUCT."""
    return "ENUM" if type_.upper().startswith("ENUM") else close_type(type_)


def family(type_):
    if NUMBER_TYPES.match(type_):
        return "number"
    if type_ == "BOOLEAN":
        return "flag"
    if type_.startswith(("DATE", "TIMESTAMP")):
        return "time"
    return "text" if type_ == "VARCHAR" or type_.upper().startswith("ENUM") and not type_.endswith("]") else "other"


class Sides:
    """Samples of a real table and its made one as numbers. Index 0 is real, 1 is made."""

    def __init__(self, con, table, real, made, info, closed, copy=False):
        self.copy = copy
        self.con, self.table, self.views, self.info, self.closed = con, table, (real, made), info, closed
        self.types = [dict((n, t) for n, t, *_ in con.execute(f"DESCRIBE SELECT * FROM {v}").fetchall()) for v in self.views]
        self.rows = [count(con, v) for v in self.views]
        self.names = [c for c in info["columns"] if c in self.types[1]]
        self.kind = {c: info["columns"][c]["kind"] for c in self.names}
        self.written = {c for c in self.names if family(self.types[0][c]) == family(self.types[1][c]) == "text"}          # texts, also those that hold numbers and dates
        self.family = {}
        for c in self.names:
            a, b = (family(t[c]) for t in self.types)
            how = info["columns"][c].get("read_as")
            self.family[c] = "other" if a != b else a if not how else "number" if how["as"] == "number" else "time"
        self.read = {c: read_sql(c, info["columns"][c]) for c in self.names}
        self.values, self.places, self.by_place, self.gone, self.unknown = [{}, {}], {}, {}, {}, {}       # gone: places of rare values that the made side does not have
        for side, view in enumerate(self.views):
            wanted = []
            for i, c in enumerate(self.names):
                x, raw, f = self.read[c], quote(c), self.family[c]
                v = {"number": f"CASE WHEN isfinite({x}::DOUBLE) THEN {x}::DOUBLE END", "flag": f"{x}::INT::DOUBLE", "time": f"CASE WHEN isfinite({x}) AND year({x}) BETWEEN 1901 AND 2200 THEN epoch({x})::DOUBLE END"}.get(f, "NULL::DOUBLE")
                wanted += [f"{v} AS v{i}", f"hash({raw}::VARCHAR) AS h{i}", f"{raw} IS NULL AS n{i}"]
                if f == "text":
                    wanted += [f"length({raw}::VARCHAR)::DOUBLE AS l{i}", f"hash(regexp_replace(regexp_replace(regexp_replace(left({raw}::VARCHAR, 40), '\\p{{Lu}}', 'A', 'g'), '\\p{{Ll}}', 'a', 'g'), '[0-9]', '9', 'g')) AS p{i}"]
            data = con.execute(f"SELECT {', '.join(wanted)} FROM (SELECT * FROM {view} USING SAMPLE reservoir({SAMPLE} ROWS) REPEATABLE (1))").fetchnumpy() if wanted else {}
            data = {k: np.ma.filled(v.astype(float), np.nan) if k[0] in "vl" else np.ma.filled(v, 0) for k, v in data.items()}
            order = np.random.default_rng(side).permutation(len(next(iter(data.values()), ())))
            self.values[side] = {k: v[order] for k, v in data.items()}
        self.sampled = [min(n, SAMPLE) for n in self.rows]
        for c in self.names:
            self.find_places(c)

    def get(self, letter, column, side):
        return self.values[side].get(f"{letter}{self.names.index(column)}")

    def inside(self, c):
        """The range that an anonymised profile shows. Beyond it stand a few rows or persons, left out on purpose. SQL condition, or None."""
        ends = (self.closed["columns"].get(c, {}).get("numbers") or {}).get("ends")
        return f"{self.read[c]} BETWEEN {ends[0]!r} AND {ends[1]!r}" if ends and self.family[c] == "number" else None

    def find_places(self, c):
        """Numbers the values of a category from the most frequent on. Hidden values are matched by the place in their name."""
        info, f = self.info["columns"][c], self.family[c]
        if self.kind[c] in PERSONAL | {"key", "id", "uuid", "text", "url"} or f in ("other", "time") or not (shares_of(info) or info.get("distinct", 999) <= 200):
            return
        x, lists, totals = quote(c), [], []
        for view in self.views:
            found = self.con.execute(f"SELECT {x}::VARCHAR, hash({x}::VARCHAR), count(*), sum(count(*)) OVER () FROM {view} WHERE {x} IS NOT NULL AND trim({x}::VARCHAR) <> '' GROUP BY ALL ORDER BY 3 DESC, 1 LIMIT 400").fetchall()
            lists.append([r[:3] for r in found])
            totals.append(int(found[0][3]) if found else 0)
        real, made = lists
        if not real or not made or len(real) > 200 or f == "number" and self.kind[c] not in ("category", "flag") and totals[0] < 10 * len(real):          # numbers that hardly repeat are a spread
            return
        if f == "text" and totals[0] < 2 * len(real) and len(real) >= 20:            # texts that hardly repeat are numbers of something: two real tables have others too
            return
        place = {v: i for i, (v, _, _) in enumerate(real)}
        if self.copy and f == "text":                     # columns that belong together share the word of the first one: Rolle_other in Abteilung
            made = [(f"{c}_other" if v.endswith("_other") and v not in place else v, h, k) for v, h, k in made]
        code = re.compile(re.escape(c) + r"_(\d+|other)$")
        coded = sum(k for v, _, k in made if code.match(v)) > .5 * totals[1]
        find = lambda v: place.get(v, -2) if not (m := code.match(v)) else -2 if m[1] == "other" or int(m[1]) >= len(real) else int(m[1])
        self.by_place[c] = coded
        if f == "number" and not self.closed["columns"].get(c, {}).get("values") and all(v.isdigit() and int(v) < len(real) for v, *_ in made):
            by_value, as_place = ({p: k for v, _, k in made if (p := g(v)) >= 0} for g in (find, int))        # a hidden number is written as its place
            far = lambda there: sum(abs(k / totals[0] - there.get(i, 0) / totals[1]) for i, (_, _, k) in enumerate(real))
            if far(as_place) < far(by_value):
                self.by_place[c], find = True, int
        places_made = [(h, find(v)) for v, h, _ in made]
        if f == "number" and sum(k for (_, p), (*_, k) in zip(places_made, made) if p >= 0) < .3 * totals[1] and self.kind[c] not in ("category", "flag"):
            del self.by_place[c]                              # other prices of the same height are right too: a spread
            return
        there = {p for _, p in places_made}
        self.gone[c] = {i for i, (_, _, k) in enumerate(real) if i not in there and k < .02 * self.rows[0]}
        missing = {i for i in range(len(real)) if i not in there}
        if self.copy and f == "text" and sum(real[i][2] for i in missing) == sum(k for v, _, k in made if v == f"{c}_other"):
            self.gone[c] = missing                            # row for row the rare values are now "other", on purpose
            place |= {real[i][0]: -2 for i in missing}
        self.places[c] = [self.encode(c, 0, [(h, place[v] if self.copy else i) for i, (v, h, _) in enumerate(real)]), self.encode(c, 1, places_made)]
        if f == "text":
            spellings = {v.strip().lower() for v in place}
            known = sum(k for v, _, k in made if v.strip().lower() in spellings or code.match(v) and (find(v) >= 0 or v.endswith("_other")))
            # chance: values that a second real table would have too. As many rows as real values seen once, or one new value a few times
            once = sum(k == 1 for *_, k in real) / totals[0]
            few = 6.9 / math.log(1 + totals[0] / totals[1]) / totals[1]
            self.unknown[c] = 1 - known / totals[1], once + 2 * math.sqrt(once * (1 / totals[0] + 1 / totals[1])) + few

    def encode(self, c, side, pairs):
        """Places per sampled row; -1 null or empty, -2 not known on the real side."""
        keys = np.array([h for h, _ in pairs], dtype=np.uint64)
        order = np.argsort(keys)
        keys, codes = keys[order], np.array([p for _, p in pairs])[order]
        h = self.get("h", c, side).astype(np.uint64)
        at = np.minimum(np.searchsorted(keys, h), len(keys) - 1)
        return np.where(self.get("n", c, side), -1, np.where(keys[at] == h, codes[at], -2))


# --- alike: columns ---

def columns_alike(s, result, exact=False):
    t, group = s.table, "columns"
    for c in s.info["columns"]:
        a, b = s.types[0].get(c), s.types[1].get(c)
        if b is None:
            add(result, "tables", t, [c], "column is missing", show_type(a), None, 1, "differs", must=True)
        elif a != b:
            same = close_type(a) == close_type(b)                       # an ENUM as VARCHAR: the same values, the same SQL
            add(result, "tables", t, [c], "type", show_type(a), show_type(b), 0 if same else 1, "close" if same else "differs", must=True)
    for c in s.types[1]:
        if c not in s.info["columns"]:
            add(result, "tables", t, [c], "column that the real table does not have", None, show_type(s.types[1][c]), 0, "close")
    # shares of faults on all rows
    measures = {}
    for c in s.names:
        x, raw = s.read[c], quote(c)
        measures[c, "null"] = f"{raw} IS NULL"
        if c in s.written:
            raw += "::VARCHAR"
            measures |= {(c, "empty text"): f"trim({raw}) = ''", (c, "space at the start or end"): f"trim({raw}) <> '' AND {raw} <> trim({raw})", (c, "all in capitals"): f"{raw} = upper({raw}) AND {raw} <> lower({raw})"}
        if x != quote(c):
            measures[c, f"that cannot be read as a {s.info['columns'][c]['read_as']['as']}"] = f"trim({raw}::VARCHAR) <> '' AND {x} IS NULL"
        if s.family[c] == "time":
            measures[c, "odd dates"] = f"NOT isfinite({x}) OR year({x}) NOT BETWEEN 1901 AND 2200"
    figures = [s.con.execute("SELECT " + ", ".join(f"count(*) FILTER (WHERE {m})" for m in measures.values()) + f" FROM {v}").fetchone() if measures else () for v in s.views]
    for (c, name), a, b in zip(measures, *figures):
        a, b = a / s.rows[0], b / s.rows[1]
        if name == "all in capitals" and (s.by_place.get(c) or exact and (s.kind[c] in PERSONAL or s.gone.get(c))):          # country_other for IS
            continue
        if a or b or name == "null":
            w = share_word(a, b, *s.rows)
            if exact and name == "null":
                w = WORDS[0] if a == b else "differs"
            empty = (name in ("null", "empty text") or name.startswith("that cannot")) and b > .98 and a < .9
            add(result, group, t, [c], f"share {name}" if name != "null" else "share of nulls", a, b, abs(a - b), w, must=empty or exact and name == "null" and a != b)

    def compare(c, measure, d, near, far, noise, decides=True):
        """decides: nothing of the column is right when more than half of it lies elsewhere, and then the whole result fails."""
        add(result, group, t, [c], measure, None, None, d, word(d, near, far, noise), must=decides and d > max(.5, 1.5 * noise))

    for c in s.names:
        f, kind = s.family[c], s.kind[c]
        if c in s.places:
            a, b = s.places[c]
            size = max(a.max(), b.max(), 0) + 1
            counts = [np.bincount(np.where(x == -2, size, x)[x != -1], minlength=size + 1) for x in (a, b)]
            d, noise = shares_apart(*counts)
            compare(c, "shares of the values" + (" (by place, the values are hidden)" if s.by_place[c] else ""), d, .03, .1, noise)
            if c in s.unknown and s.unknown[c][0] > 1e-9:
                new, noise = s.unknown[c]
                add(result, group, t, [c], "rows with a value that the real column does not have", 0., new, new, word(new, .002, .01, noise), must=new > .5)
        elif f in ("number", "time") and kind not in ("key", "id", "uuid"):
            a, b = (x[~np.isnan(x)] for x in (s.get("v", c, 0), s.get("v", c, 1)))
            d, noise = ks(a, b)
            compare(c, "spread", d, *((.1, .25) if exact and f == "time" else (.03, .1)), noise)          # in the copy the dates of each person move by up to months
            if len(a) and len(b) and not exact:                         # a shift by a few weeks hides in the spread, not beyond its ends
                out = float(((b < a.min()) | (b > a.max())).mean())
                add(result, group, t, [c], "outside of the real range", 0., out, out, word(out, .005, .02, 5 * (1 / len(a) + 1 / len(b))))
        if f == "text" and kind not in ("category", "flag") and not (exact and kind in PERSONAL | {"key", "id", "uuid", "text"}):
            a, b = (x[~np.isnan(x)] for x in (s.get("l", c, 0), s.get("l", c, 1)))
            d, noise = ks(a, b)
            compare(c, "length of the text", d, .1, .25, noise, decides=False)
            if kind in ("key", "id", "code", "uuid", "phone", "iban", "address") and not exact:
                d, noise = tops_apart(s, c, "p")
                compare(c, "pattern of the text", d, .1, .25, noise)
        if kind not in ("key", "id") and f != "other" and not (exact and kind in PERSONAL | {"text"}):                   # different values in samples of one size
            k = min(s.sampled)
            keep = [~s.get("n", c, i).astype(bool) for i in (0, 1)]
            if s.inside(c):
                low, high = s.closed["columns"][c]["numbers"]["ends"]
                keep = [x & (s.get("v", c, i) >= low) & (s.get("v", c, i) <= high) for i, x in enumerate(keep)]
            filled = [s.get("h", c, i)[:k][keep[i][:k]] for i in (0, 1)]
            if min(map(len, filled)) >= 20:
                (a, top), (b, _) = ((len(n), n.max() / n.sum()) for n in (np.unique(x, return_counts=True)[1] for x in filled))
                ratio = max(a, b) / max(min(a, b), 1)
                noise = 3 * math.sqrt(a + b)
                w = WORDS[0] if ratio <= 1.15 or abs(a - b) <= max(2, noise / 1.5) else WORDS[1] if ratio <= 1.6 or abs(a - b) <= noise else WORDS[2]
                add(result, group, t, [c], f"different values in {number(k)} rows", a, b, 1 - 1 / ratio, w, must=ratio >= 10 or b == 1 and top < .9)
        if f == "time":
            for part, size in (("weekday", 7), ("hour", 24)):
                if part == "hour" and s.con.execute(f"SELECT typeof({s.read[c]}) FROM {s.views[0]} LIMIT 1").fetchone()[0] == "DATE":
                    continue
                x = [s.get("v", c, i) for i in (0, 1)]
                x = [v[~np.isnan(v)] for v in x]
                counts = [np.bincount(((v // 86400 + 3) % 7 if part == "weekday" else v % 86400 // 3600).astype(int), minlength=size) for v in x]
                d, noise = shares_apart(*counts)
                add(result, group, t, [c], f"shares by {part}", None, None, d, word(d, .03 + .5 * exact, .1 + .9 * exact, noise))


def repeated(s, result):
    """Rows that stand twice, and keys that stand twice: joins on them multiply rows."""
    keys = [k for k in s.info.get("keys") or [] if all(c in s.names for c in k)][:3]
    wanted = [("rows that are a full copy of another row", s.names, "k - 1")] if s.names and (keys or .8 < s.rows[0] / s.rows[1] < 1.25) else []        # without a key, bigger tables repeat more by nature
    for what, names, part in wanted + [("rows whose key stands more than once", k, "CASE WHEN k > 1 THEN k ELSE 0 END") for k in keys]:
        a, b = (float(s.con.execute(f"SELECT sum({part}) / sum(k) FROM (SELECT count(*) AS k FROM {v} GROUP BY hash({', '.join(f'{quote(c)}::VARCHAR' for c in names)}))").fetchone()[0]) for v in s.views)
        add(result, "columns", s.table, names if part != "k - 1" else [], what, a, b, abs(a - b), share_word(a, b, *s.rows), must=b - a > .01 or not a and any(s.kind[c] in ("key", "id", "uuid") for c in names) and part != "k - 1")


def kept_numbers(s):
    """Numbers that the copy keeps as they are, the ones with most different values first."""
    names = [c for c in s.names if s.family[c] == "number" and s.kind[c] in ("amount", "count", "number")]
    return sorted(names, key=lambda c: -(s.info["columns"][c].get("distinct") or 0))


def unlike(con, sources, names):
    """Share of the rows on one side that have no equal row on the other; a value that stands three times needs three."""
    by = ", ".join(names)
    a, b = (f"(SELECT {by}, count(*) AS k FROM {x} GROUP BY ALL)" for x in sources)
    on = " AND ".join(f"a.{n} IS NOT DISTINCT FROM b.{n}" for n in names)
    return float(con.execute(f"SELECT coalesce(sum(abs(coalesce(a.k, 0) - coalesce(b.k, 0))) / 2 / greatest(max((SELECT sum(k) FROM {a})), 1), 0) FROM {a} a FULL JOIN {b} b ON {on}").fetchone()[0])


def exact_word(share):
    """The copy keeps numbers, but the few persons who stand out have a factor on theirs."""
    return WORDS[0] if share < .001 else WORDS[1] if share <= .05 else WORDS[2]


def same_numbers(s, result):
    for c in kept_numbers(s):
        share = unlike(s.con, [f"(SELECT round({s.read[c]}::DOUBLE, 6) AS x FROM {v})" for v in s.views], ["x"])
        result["_changed"][s.table, c] = share
        add(result, "columns", s.table, [c], "rows with another number than before", 0., share, share, exact_word(share), must=True)


def same_joins(con, real, made, profile, result):
    """The rows that belong to one parent must still belong together: each parent with its number of rows, their sums, and a number of its own."""
    for b in profile.get("between") or []:
        (child, *keys), (parent, *targets) = b["from"], b["to"]
        if not has(result, child, keys) or not has(result, parent, targets):
            continue
        s, p = result["_sides"][child], result["_sides"][parent]
        # numbers that the copy left alone go first: one changed amount in a row changes the sum of its parent
        some = lambda x, n: sorted((c for c in kept_numbers(x) if x.read[c] == quote(c)), key=lambda c: result["_changed"][x.table, c] > 0)[:n]
        sums = [f"round(sum(c.{quote(c)}::DOUBLE), 2)" for c in some(s, 2)] + [f"round(any_value(p.{quote(c)})::DOUBLE, 2)" for c in some(p, 1)]
        on = " AND ".join(f"c.{quote(x)}::VARCHAR = p.{quote(y)}::VARCHAR" for x, y in zip(keys, targets))
        names = [f"s{i}" for i in range(len(sums) + 1)]
        sources = [f"(SELECT count(*) AS s0{''.join(f', {x} AS s{i}' for i, x in enumerate(sums, 1))} FROM {v[child]} c JOIN {v[parent]} p ON {on} GROUP BY {', '.join(f'c.{quote(k)}' for k in keys)})" for v in (real, made)]
        share, parents_ = unlike(con, sources, names), count(con, sources[0])
        explained = sum(result["_changed"][s.table, c] for c in some(s, 2)) * s.rows[0] / max(parents_, 1) + sum(result["_changed"][p.table, c] for c in some(p, 1)) * p.rows[0] / max(parents_, 1)
        share = max(0., share - explained)
        add(result, "relations", child, keys, f"rows of {parent} that have other rows than before", 0., share, share, exact_word(share), must=True)
    for x in profile.get("unlinked") or []:                   # keys of another type: 17 and 17.0 and '17' belong together
        (child, c), (parent, key) = x["from"], x["to"]
        if has(result, child, [c]) and has(result, parent, [key]):
            same = lambda q: f"coalesce(TRY_CAST({q} AS DOUBLE)::VARCHAR, trim({q}::VARCHAR))"
            a, b = (con.execute(f"SELECT coalesce(avg(({same(quote(c))} IN (SELECT {same(quote(key))} FROM {v[parent]}))::INT), 0) FROM {v[child]} WHERE {quote(c)} IS NOT NULL").fetchone()[0] for v in (real, made))
            add(result, "relations", child, [c], f"rows that find their row of {parent}, although {key} has another type there", a, b, abs(a - b), "differs" if abs(a - b) > .01 else "very close", must=True)


def tops_apart(s, c, letter):
    """Distance of the most frequent patterns."""
    keep = [s.get(letter, c, i)[~s.get("n", c, i).astype(bool)] for i in (0, 1)]
    keys, codes = np.unique(np.concatenate(keep), return_inverse=True)
    a, b = np.bincount(codes[:len(keep[0])], minlength=len(keys)), np.bincount(codes[len(keep[0]):], minlength=len(keys))
    top = np.argsort(-a)[:20]
    rest = np.ones(len(keys), bool)
    rest[top] = False
    return shares_apart([*a[top], a[rest].sum()], [*b[top], b[rest].sum()])


# --- alike: pairs of columns ---

def ranks(x):
    """Ranks from 0 to 1, equal values share one, nan stays nan."""
    out, ok = np.full(len(x), np.nan), ~np.isnan(x)
    if ok.any():
        _, inverse, n = np.unique(x[ok], return_inverse=True, return_counts=True)
        out[ok] = ((np.cumsum(n) - (n + 1) / 2) / max(len(inverse) - 1, 1))[inverse]
    return out


def features(s):
    """Numbers and categories that can depend on each other; whether a column is null counts as a category."""
    numbers = [c for c in s.names if s.family[c] in ("number", "time") and s.kind[c] not in PERSONAL | {"key", "id", "uuid"} and s.info["columns"][c].get("distinct", 9) > 5][:30]
    groups = {c: [np.where(x < 0, -1, x) for x in s.places[c]] for c in s.places if s.places[c][0].max() < 50}
    for c in s.names:
        nulls = [s.get("n", c, i).astype(int) for i in (0, 1)]
        if .01 < nulls[0].mean() < .99 or .01 < nulls[1].mean() < .99:
            groups[f"{c} is null"] = nulls
    return numbers, dict(list(groups.items())[:30])


def pairs_alike(s, result):
    t = s.table
    numbers, groups = features(s)
    k = [min(20_000, n) for n in s.sampled]
    if min(k) < 30:
        return
    rank = {c: [ranks(s.get("v", c, i)[:k[i]]) for i in (0, 1)] for c in numbers}
    for i, a in enumerate(numbers):
        for b in numbers[i + 1:]:
            r, n = zip(*(correlation(rank[a][j], rank[b][j]) for j in (0, 1)))
            if max(map(abs, r)) >= .1 and min(n) >= 30:
                d = abs(r[0] - r[1])
                add(result, "pairs", t, [a, b], "rank correlation", *r, d, word(d, .05, .15, MANY / 1.5 * math.sqrt(1 / n[0] + 1 / n[1])))
    for g, codes in groups.items():
        codes = [codes[i][:k[i]] for i in (0, 1)]
        size = max(c.max() for c in codes) + 1
        for x in numbers:
            if g in (x, f"{x} is null"):
                continue
            sides = [(codes[i], rank[x][i]) for i in (0, 1)]
            means, counts, strength = zip(*(by_group(*side, size) for side in sides))
            use = (counts[0] >= 20) & (counts[1] >= 5)
            if max(strength) >= .15 and use.any():
                def apart(one, two):
                    (m1, n1, s1), (m2, n2, s2) = by_group(*one, size), by_group(*two, size)
                    ok = (n1 >= 20) & (n2 >= 5)
                    return np.array([(n1[ok] * np.abs(m1[ok] - m2[ok])).sum() / max(n1[ok].sum(), 1), abs(s1 - s2)])
                d, far = apart(*sides)
                noise = by_shuffle(apart, *sides) if d > .03 or far > .07 else (0., 0.)
                add(result, "pairs", t, [x, g], "level of the number by category", *strength, max(d, far), max(word(d, .03, .08, noise[0]), word(far, .07, .2, noise[1]), key=WORDS.index))
    names = list(groups)
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            if a.removesuffix(" is null") == b.removesuffix(" is null"):
                continue
            size = [max(x.max() for x in groups[c]) + 1 for c in (a, b)]
            sides = [(groups[a][j][:k[j]], groups[b][j][:k[j]]) for j in (0, 1)]
            tables = [joint(*side, *size) for side in sides]
            v = [cramer(x) for x in tables]
            if max(v) >= .1 and min(x.sum() for x in tables) >= 30:
                d, noise = shares_apart(tables[0].ravel(), tables[1].ravel())
                far = abs(v[0] - v[1])
                noise_far = float(by_shuffle(lambda one, two: abs(cramer(joint(*one, *size)) - cramer(joint(*two, *size))), *sides)) if far > .07 else 0.
                add(result, "pairs", t, [a, b], "strength of the dependence", *v, max(d, far), max(word(d, .05, .15, noise), word(far, .07, .2, noise_far), key=WORDS.index))


def correlation(a, b):
    ok = ~(np.isnan(a) | np.isnan(b))
    a, b = a[ok], b[ok]
    return (float(np.corrcoef(a, b)[0, 1]) if len(a) > 2 and min(a.std(), b.std()) > 1e-6 else 0.), len(a)


def by_group(codes, rank, size):
    """Mean rank per place, rows per place, and how much the category explains (0 to 1)."""
    ok = (codes >= 0) & ~np.isnan(rank)
    n = np.bincount(codes[ok], minlength=size)
    means = np.bincount(codes[ok], rank[ok], minlength=size) / np.maximum(n, 1)
    if not ok.any() or rank[ok].var() < 1e-9:
        return means, n, 0.
    share = (n * (means - rank[ok].mean()) ** 2).sum() / n.sum() / rank[ok].var()
    return means, n, math.sqrt(max(share - (n > 0).sum() / n.sum(), 0))


def joint(a, b, na, nb):
    ok = (a >= 0) & (b >= 0)
    return np.bincount(a[ok] * nb + b[ok], minlength=na * nb).reshape(na, nb).astype(float)


def cramer(x):
    x = x[x.sum(1) > 0][:, x.sum(0) > 0]
    if min(x.shape, default=0) < 2:
        return 0.
    expected = np.outer(x.sum(1), x.sum(0)) / x.sum()
    return math.sqrt(((x - expected) ** 2 / expected).sum() / x.sum() / (min(x.shape) - 1))


# --- alike: relations, rules, time ---

def relations_alike(con, real, made, profile, result, exact=False):
    usable = both(result)
    for b in profile.get("between") or []:
        (child, *keys), (parent, *targets) = b["from"], b["to"]
        if not has(result, child, keys) or not has(result, parent, targets) or child not in usable or parent not in usable:
            continue
        same = "lower(c.{}::VARCHAR) = lower(p.{}::VARCHAR)" if b.get("ignore_case") else "c.{}::VARCHAR = p.{}::VARCHAR"
        join = " AND ".join(same.format(quote(x), quote(y)) for x, y in zip(keys, targets))
        null = " OR ".join(f"c.{quote(k)} IS NULL" for k in keys)
        figures, kids = [], []
        for views in (real, made):
            rows = f"(SELECT count(*) AS k, {', '.join(map(quote, keys))} FROM {views[child]} GROUP BY ALL) c LEFT JOIN (SELECT DISTINCT {', '.join(map(quote, targets))}, true AS hit_ FROM {views[parent]}) p ON {join}"
            figures.append([float(x or 0) for x in con.execute(f"SELECT sum(k) FILTER (WHERE hit_) / sum(k), sum(k) FILTER (WHERE hit_ IS NULL AND NOT ({null})) / sum(k), sum(k) FILTER (WHERE {null}) / sum(k) FROM {rows}").fetchone()])
            kids.append(con.execute(f"SELECT coalesce(k, 0), count(*) FROM (SELECT DISTINCT {', '.join(map(quote, targets))} FROM {views[parent]}) p LEFT JOIN "
                                    f"(SELECT count(*) AS k, {', '.join(map(quote, keys))} FROM {views[child]} GROUP BY ALL) c ON {join} GROUP BY 1 ORDER BY 1").fetchall())
        sizes = [result["tables"][child]["real"], result["tables"][child]["made"]]
        label = f"-> {parent}"
        for name, r, m in zip(("rows that find their parent", "orphans", "null keys"), *figures):
            if r or m:
                w = share_word(r, m, *sizes)
                if exact:
                    w = WORDS[0] if abs(r - m) < 1e-9 else "differs"
                add(result, "relations", child, keys, f"{name} {label}", r, m, abs(r - m), w, must=w == "differs" and (exact or name.startswith("rows") and r - m > .05))
        d, noise = ks_counts(*kids)
        add(result, "relations", child, keys, f"rows per row of {parent}", None, None, d, word(d, .05, .15, noise))


def has(result, table, columns):
    s = result["_sides"].get(table)
    return s is not None and all(c in s.names for c in columns)


def rules_alike(con, real, made, profile, result):
    """The SQL of each rule on both sides. A rule is written in the words of the anonymised profile, with places instead of values:
    the open one also knows limits that only a few rows or persons reach."""
    nameless = json.loads(json.dumps(result["_closed"]))
    for info in nameless["tables"].values():
        for c in info["columns"].values():
            if c.get("values"):
                c["codes"] = [s for _, s in c.pop("values")]
    hidden = {f"{t}.{c}" for t, s in result["_sides"].items() for c, yes in s.by_place.items() if yes}
    on_real, on_made = facts(profile, sources=real), facts(profile, sources=made, hidden=hidden)
    same = lambda f: (f["sort"], tuple(f["columns"]), tuple(f["places"]))
    words, many = {}, Counter(map(same, on_real))
    for f in facts(nameless):
        words.setdefault(same(f), []).append(f)
    gone = {(f"{t}.{c}", p) for t, s in result["_sides"].items() for c, places in s.gone.items() for p in places}
    tried = 0
    for a, b in zip(on_real, on_made):
        known = words.get(same(a), [])
        near = next((f for f in known if many[same(a)] == len(known) or not a["rows"] or abs((f["rows"] or 0) / a["rows"] - 1) < .1), None)
        many[same(a)] -= 1
        if near:
            known.remove(near)
        said = near["text"] if near else f"{a['sort']} between {' and '.join(a['columns'])}, with figures of a few rows or persons"
        names = [next((t, c[len(t) + 1:]) for t in a["tables"] if c.startswith(t + ".")) for c in a["columns"]]
        if a["sort"] == "relation" or not a["tested"] or tried >= RULES:
            continue
        if not all(has(result, t, [c]) for t, c in names):
            continue
        if any(p in gone for p in a["places"]):
            result["lost"].append(f"{', '.join(a['tables'])}: {said}. The rare value is not in the {result['what']}.")
            continue
        if not near and not result["copy"]:
            result["lost"].append(f"{', '.join(a['tables'])}: {said}. An anonymised profile does not hold it.")
            continue
        if result["copy"] and (a["sort"] in ("limit", "cases") and any(profile["tables"][t]["columns"][c].get("times") for t, c in names[1:]) or a["sort"] == "order" and len(names) == 2 and "never goes back" in a["text"] or a["sort"] == "one thing"):
            result["lost"].append(f"{', '.join(a['tables'])}: {said}. Dates are moved for each person, names and keys are replaced.")
            continue
        tried += 1
        r = con.execute(a["sql"]).fetchone()
        m = rows_of(con, b["sql"])
        m = m[0] if m else (None, 0)
        text = {"spike": "most frequent number of ", "ending": "most frequent ending of ", "peak day": "biggest single day by "}[a["sort"]] + names[0][1] if a["sort"] in ("spike", "ending", "peak day") else said
        r = (None if r[0] is None else float(r[0]), int(r[1] or 0))
        m = (None if m[0] is None else float(m[0]), int(m[1] or 0))
        if not r[1]:
            continue
        w = share_word(r[0], m[0], r[1], m[1]) if m[1] else "differs"
        changed = sum(result["_changed"].get(c, 0) for c in names)
        if w == "differs" and result["copy"] and (not near or any(result["_sides"][t].gone.get(c) or profile["tables"][t]["columns"][c]["kind"] in PERSONAL for t, c in names) or m[1] and changed and abs((r[0] or 0) - (m[0] or 0)) <= 1.5 * changed + .001):
            result["lost"].append(f"{', '.join(a['tables'])}: {said}. The copy replaces names and places, and changes values of a few persons who stand out.")
            continue
        broken = r[0] is not None and r[0] >= .995 and (m[0] is None or m[0] < .95)
        add(result, "rules", ", ".join(a["tables"]), [], a["sort"], r[0], m[0], abs((r[0] or 0) - (m[0] or 0)), w, must=broken, text=text)
    if tried >= RULES:
        result["samples"]["rules left out"] = sum(f["tested"] for f in on_real) - tried


def rows_of(con, sql):
    """No rows when the made side has another type. The message of DuckDB may hold a value, so it goes no further."""
    try:
        return con.execute(sql).fetchall()
    except duckdb.Error:
        return []


def time_alike(con, real, made, profile, result):
    for t, x in (profile.get("over_time") or {}).items():
        c = x["column"]
        if t not in result["_sides"] or c not in result["_sides"][t].names or result["_sides"][t].family[c] != "time":
            continue
        at = result["_sides"][t].read[c]
        months = [dict(con.execute(f"SELECT strftime({at}, '%Y-%m'), count(*) FROM {v[t]} WHERE isfinite({at}) GROUP BY 1").fetchall()) for v in (real, made)]
        keys = sorted(set(months[0]) | set(months[1]))
        d, noise = shares_apart([months[0].get(k, 0) for k in keys], [months[1].get(k, 0) for k in keys])
        add(result, "over time", t, [c], "rows by month", None, None, d, word(d, .05, .12, noise))
    hidden = {f"{t}.{c}" for t, s in result["_sides"].items() for c, yes in s.by_place.items() if yes}
    for a, b in zip(facts(profile, sources=real), facts(profile, sources=made, hidden=hidden)):
        t = a["tables"][0]
        names = [c[len(t) + 1:] for c in a["columns"]]
        if a["sort"] != "change" or not a["sql"] or not has(result, t, names):
            continue
        (before, after), (before_m, after_m) = ([dict((r[0], r[1]) for r in rows_of(con, f["sql"])).get(k) for k in (False, True)] for f in (a, b))
        if None in (before, after):
            continue
        real_step = float(after - before) / max(abs(float(before)), abs(float(after)), 1e-9)
        step = 0. if None in (before_m, after_m) else float(after_m - before_m) / max(abs(float(before_m)), abs(float(after_m)), 1e-9)
        add(result, "over time", t, names[:1], "change of level at one date (part of the higher level)", real_step, step, abs(real_step - step), word(abs(real_step - step), .1, .25))


# --- useful: queries and a small model ---

def queries(con, profile, result):
    out = []
    for t, s in result["_sides"].items():
        numbers = [c for c in s.names if s.kind[c] in ("amount", "count", "number") and s.family[c] == "number" and c not in s.places] or [c for c in s.names if s.kind[c] in ("amount", "count") and s.family[c] == "number"]
        groups = sorted((c for c in s.places if 2 <= s.places[c][0].max() + 1 <= 30 and s.kind[c] != "flag"), key=lambda c: s.places[c][0].max())
        times = [c for c in s.names if s.kind[c] in ("date", "timestamp") and s.family[c] == "time"]
        if groups:
            compare_groups(out, s, groups[-1], s, numbers[0] if numbers else None, "{v} t", "t", "t", f"per {groups[-1]}")
        for n in numbers[:2]:
            if s.rows[0] >= 200:
                compare_spread(out, s, n)
        if times and s.rows[0] >= 200:
            c = s.read[times[0]]
            rows = [np.array(con.execute(f"SELECT count(*) FILTER (quarter({c}) = 1), count(*) FILTER (quarter({c}) = 2), count(*) FILTER (quarter({c}) = 3), count(*) FILTER (quarter({c}) = 4) FROM {v} WHERE isfinite({c}) AND year({c}) BETWEEN 1901 AND 2200").fetchone(), float) for v in s.views]
            if min(r.sum() for r in rows):
                d, noise = shares_apart(*rows)
                put(out, t, f"share of the rows per quarter of the year by {times[0]}", f"SELECT quarter({c}), count(*) FROM {quote(t)} GROUP BY 1", *(r / r.sum() for r in rows), word(d, .035, .1, noise), d)
    for b in profile.get("between") or []:
        (child, *keys), (parent, *targets) = b["from"], b["to"]
        if not has(result, child, keys) or not has(result, parent, targets) or child == parent:
            continue
        s, p = result["_sides"][child], result["_sides"][parent]
        n = next((c for c in s.names if s.kind[c] in ("amount", "count") and s.family[c] == "number"), None)
        g = next((c for c in p.places if 2 <= p.places[c][0].max() + 1 <= 30 and p.kind[c] != "flag"), None)
        if g:
            join = " AND ".join(f"c.{quote(x)}::VARCHAR = p.{quote(y)}::VARCHAR" for x, y in zip(keys, targets))
            compare_groups(out, p, g, s, n, "{c} c JOIN {v} p ON " + join, "p", "c", f"of {child} per {parent}.{g}, joined")
    return out


def compare_spread(out, s, n):
    """Average, median and 90 % point, inside the range that an anonymised profile shows."""
    x, inside = s.read[n], s.inside(n)
    source = lambda v: f"(SELECT {x}::DOUBLE AS x FROM {v}{f' WHERE {inside}' if inside else ''}) WHERE isfinite(x)"
    sizes = [count(s.con, source(v)) for v in s.views]
    if not min(sizes):
        return
    # 3 standard deviations of the share of rows below a point, as a range of that point
    slack = lambda p: 3 * math.sqrt(p * (1 - p) * (1 / sizes[0] + 1 / sizes[1]))
    points = [q for p in (.5, .9) for q in (p, max(p - slack(p), 0), min(p + slack(p), 1))]
    rows = [s.con.execute(f"SELECT avg(x), var_pop(x), quantile_cont(x, {points}) FROM {source(v)}").fetchone() for v in s.views]
    figures = [(r[0], r[2][0], r[2][3]) for r in rows]
    scale = max(abs(figures[0][0]), abs(figures[0][2]), 1e-9)
    noise = [1.96 * error(sizes, [r[0] for r in rows], [r[1] for r in rows])] + [max(abs(r[2][i + j] - r[2][i]) for r in rows for j in (1, 2)) / 1.5 for i in (0, 3)]
    far = [(abs(a - b) / scale, e / scale) for a, b, e in zip(*figures, noise)]
    what = f"average, median and 90 % point of {n}" + (" without the few lowest and highest" if inside else "")
    put(out, s.table, what, f"SELECT avg(x), median(x), quantile_cont(x, .9) FROM {source(quote(s.table))}", *figures, max((word(d, .07, .2, e) for d, e in far), key=WORDS.index), max(d for d, _ in far))


def error(sizes, means, spreads):
    """Standard deviation of the difference of two averages, when both sides are one: from the spread of all rows together."""
    (n, m), (a, b), (v, w) = sizes, means, spreads
    middle = (n * a + m * b) / (n + m)
    pooled = (n * (v + (a - middle) ** 2) + m * (w + (b - middle) ** 2)) / (n + m)
    return math.sqrt(max(pooled, 0) * (1 / n + 1 / m))


def compare_groups(out, s, g, other, n, source, letter, value_letter, what):
    """One GROUP BY on both sides. s holds the category, other the number; groups are matched by value, or by place when the values are hidden."""
    group = f"{letter}.{quote(g)}"
    x, inside = (read_sql(n, other.info["columns"][n]).replace(quote(n), f"{value_letter}.{quote(n)}"), other.inside(n)) if n else ("NULL", None)
    only = f" FILTER ({inside.replace(quote(n), f'{value_letter}.{quote(n)}')})" if inside else ""
    sql = lambda value, v, c: f"SELECT {group}, count(*), {value} FROM {source.format(v=v, c=c)} WHERE {group} IS NOT NULL GROUP BY 1 ORDER BY 2 DESC"
    asked = sql(f"avg({x}){only}" if n else "0", quote(s.table), quote(other.table))
    question = f"share{' and average ' + n if n else ''} {what}" + (" without the few lowest and highest" if only else "")
    rows = [s.con.execute(sql(f"avg({x}::DOUBLE){only}, var_pop({x}::DOUBLE){only}, count({x}){only}", s.views[i], other.views[i])).fetchall() for i in (0, 1)]
    if not rows[0] or not rows[1]:
        put(out, s.table, question, asked, [len(rows[0])], [len(rows[1])], WORDS[2], 1.)
        return
    total = [sum(r[1] for r in x) for x in rows]
    if s.by_place[g]:
        code = re.compile(re.escape(g) + r"_(\d+)$")
        top = [v for v, in s.con.execute(f"SELECT {quote(g)}::VARCHAR FROM {s.views[0]} WHERE trim({quote(g)}::VARCHAR) <> '' GROUP BY 1 ORDER BY count(*) DESC, 1").fetchall()]
        first = {str(v): r for v, *r in rows[0]}
        there = {int(m[1]) if (m := code.match(str(v))) else int(v): r for v, *r in rows[1] if code.match(str(v)) or str(v).isdigit()}
        pairs = [(first[v], there.get(i)) for i, v in enumerate(top) if v in first]
    else:
        there = {v: r for v, *r in rows[1]}
        pairs = [(r, there.get(v)) for v, *r in rows[0]]
    pairs = [(a, b or (0, None, None, 0)) for a, b in pairs if a[0] >= 20][:5]
    if not pairs:
        return
    k = np.array([(a[0], b[0]) for a, b in pairs], float)
    shares, pool = k / total, k.sum(1) / sum(total)
    d = float(2 * np.abs(shares[:, 0] - shares[:, 1]).max())
    w = word(d, .07, .2, float(5.2 * np.sqrt(pool * (1 - pool) * (1 / total[0] + 1 / total[1])).max()))           # 2.6 standard deviations: the biggest of five
    figures = [list(shares[:, 0]), list(shares[:, 1])]
    both = [(a, b) for a, b in pairs if a[3] and b[3]]
    if n and both:
        means, weight = np.array([(a[1], b[1]) for a, b in both], float), np.array([a[0] for a, _ in both], float)
        weight, scale = weight / weight.sum(), max(float(np.abs(means[:, 0]).max()), 1e-9)
        errors = np.array([error((a[3], b[3]), (a[1], b[1]), (a[2], b[2])) for a, b in both])
        far = float((weight * np.abs(means[:, 0] - means[:, 1])).sum() / scale)
        w, d = max(w, word(far, .07, .2, total_noise(weight * errors) / scale), key=WORDS.index), max(d, far)
        figures = [figures[i] + [(p[i][1] or 0) for p in pairs] for i in (0, 1)]
    put(out, s.table, question, asked, *figures, w, d)


def put(out, table, question, sql, real, made, word_, distance):
    out.append({"table": table, "question": question, "sql": sql, "real": [rounded(x) for x in real], "made": [rounded(x) for x in made], "distance": rounded(float(distance)), "word": word_})


def grow(x, y, depth):
    """A small tree: splits by `<=` for numbers and `==` for categories, each at the best of a few points."""
    best = (1e-9, None)
    if depth and len(y) >= 40:
        total = ((y - y.mean()) ** 2).sum()
        for j, (column, is_group) in enumerate(x):
            points = np.unique(column)[:50] if is_group else np.unique(np.quantile(column, np.linspace(.05, .95, 16)))
            for p in points:
                left = column == p if is_group else column <= p
                n = left.sum()
                if 10 <= n <= len(y) - 10:
                    gain = total - ((y[left] - y[left].mean()) ** 2).sum() - ((y[~left] - y[~left].mean()) ** 2).sum()
                    if gain > best[0]:
                        best = (gain, (j, p, left))
    if best[1] is None:
        return float(y.mean())
    j, p, left = best[1]
    return j, p, grow([(c[left], g) for c, g in x], y[left], depth - 1), grow([(c[~left], g) for c, g in x], y[~left], depth - 1)


def guess(tree, x, n):
    if isinstance(tree, float):
        return np.full(n, tree)
    j, p, yes, no = tree
    column, is_group = x[j]
    left = column == p if is_group else column <= p
    return np.where(left, guess(yes, x, n), guess(no, x, n))


def models(result):
    """A small tree learned on made rows and one learned on real rows, both tried on real rows that neither has seen."""
    out = []
    for t, s in result["_sides"].items():
        numbers, groups = features(s)
        groups = {c: g for c, g in groups.items() if not c.endswith(" is null")}
        n = [min(10_000, k) for k in s.sampled]
        if min(n) < 200 or not numbers or len(numbers) + len(groups) < 3:
            continue
        columns = [[(np.nan_to_num(s.get("v", c, i)[:n[i]], nan=-1e300), False) for c in numbers] + [(g[i][:n[i]], True) for g in groups.values()] for i in (0, 1)]
        best = None
        for at, target in enumerate(numbers[:6]):
            scale = np.sort(s.get("v", target, 0)[~np.isnan(s.get("v", target, 0))])
            if len(scale) < 200:
                continue
            sets = []
            for i in (0, 1):
                y = s.get("v", target, i)[:n[i]]
                ok = ~np.isnan(y)
                place = np.searchsorted(scale, y[ok]) / len(scale)       # the place in the real spread, so that single big values do not decide
                sets.append(([(c[ok], g) for j, (c, g) in enumerate(columns[i]) if j != at], place))
            (x, y), (xm, ym) = sets
            half = len(y) // 2
            if half < 100 or len(ym) < 100:
                continue
            test, y_test = [(c[half:], g) for c, g in x], y[half:]
            score = lambda tree: 1 - ((y_test - guess(tree, test, len(y_test))) ** 2).sum() / max(((y_test - y_test.mean()) ** 2).sum(), 1e-9)
            own = float(score(grow([(c[:half], g) for c, g in x], y[:half], 3)))
            if best is None or own > best[0]:
                best = (own, float(score(grow([(c[:half], g) for c, g in xm], ym[:half], 3))), target)
        if best and best[0] >= .05:
            own, other, target = best
            gap = max(own - other, 0)
            out.append({"table": t, "question": f"a small tree guesses {target}: how much it explains on real rows (left learned on real rows, right on made rows)", "sql": None,
                        "real": [rounded(max(own, 0))], "made": [rounded(max(other, 0))], "distance": rounded(gap), "word": word(gap, .07, .2)})
    return out


# --- safe ---

def safe(what, table, columns, found, expected, passed, text):
    return {"what": what, "table": table, "columns": list(columns), "found": found, "expected": rounded(expected), "passed": bool(passed), "text": text}


def by_chance(expected):
    """The most hits that chance explains."""
    return 3 * expected + 3 * math.sqrt(expected) + .5


def at_most(measured):
    """The same when chance was measured on the data and not only worked out."""
    return 1.5 * measured + 4 * math.sqrt(measured) + .5


def room(con, view, clean):
    """How many values a column could hold: the different signs at each place of its most frequent length, multiplied."""
    rows = con.execute(f"""WITH v AS (SELECT DISTINCT {clean} AS v FROM {view} WHERE {clean} <> ''), s AS (FROM v USING SAMPLE reservoir(5000 ROWS) REPEATABLE (1)),
        long AS (SELECT v FROM s WHERE length(v) = (SELECT mode(length(v)) FROM s))
        SELECT count(DISTINCT substr(v, i::INT, 1)) FROM long, range(1, 41) t(i) WHERE i <= length(v) GROUP BY i""").fetchall()
    return math.prod(k for k, in rows) if rows else 1


def neighbours(con, sets, column, type_):
    """How many made values stand in the real column when all of them are moved by a few days or numbers: what chance gives in a full column.
    None when the values are words."""
    days = family(type_) == "time" or (column.get("read_as") or {}).get("as") in ("date", "timestamp")
    if days:                                              # a date in a text is still a text here, and csv gives it back as a date
        moved = [f"(TRY_CAST(v AS TIMESTAMP) + INTERVAL {d} DAY)" for d in (1, 7, 28, 365, 1461)]
        return max(con.execute(f"SELECT count(*) FROM (SELECT DISTINCT {m} AS v FROM {sets[1]}) SEMI JOIN (SELECT TRY_CAST(v AS TIMESTAMP) AS v FROM {sets[0]}) USING (v)").fetchone()[0] for m in moved)
    else:
        tail = r"^(.*?)([0-9]{1,15})([^0-9]*)$"                  # the last number in the text
        if con.execute(f"SELECT avg(regexp_matches(v::VARCHAR, '{tail}')::INT) FROM {sets[1]}").fetchone()[0] < .5:
            return None
        part = lambda i: f"regexp_extract(v::VARCHAR, '{tail}', {i})"
        moved = [f"{part(1)} || lpad((TRY_CAST({part(2)} AS BIGINT) + {d})::VARCHAR, length({part(2)})::INT, '0') || {part(3)}" for d in (1, 7, 10, 100, 1000)]
    return max(con.execute(f"SELECT count(*) FROM (SELECT DISTINCT {m} AS v FROM {sets[1]}) SEMI JOIN {sets[0]} USING (v)").fetchone()[0] for m in moved)


def luck(con, real, sets, clean, column, a, b, days, is_text=False):
    """(how many of the b made values stand among the a real ones by chance, the most that chance explains)"""
    full = None if is_text else neighbours(con, sets, column, column["type"] if days else "")
    expected = full if days else max(full or 0, min(a * b / room(con, real, clean), b))
    return expected, expected + max(.15 * expected, 4 * math.sqrt(expected)) + .5 if full and full >= expected else by_chance(expected)


@cache
def coined():
    return {coin(i).lower() for i in range(COINED)}


SAYS = r"[\p{L}\p{N}]"               # [] or a dash says nothing about anybody
PLAN = r"^(using cron )?([0-9*/,#?lw-]+ +){4}[0-9a-z*/,#?-]+( +[a-z_]+(/[a-z0-9_+-]+)*)?$|^@[a-z]+$|^[0-9]+ (second|minute|hour|day)s?$"       # 0 4 * * 1-5, @daily, 15 minutes: when a job runs


def as_time(name, column, type_):
    """SQL that reads a date of the output: there it can be a text that became a date in csv, or a date that became a text."""
    return read_sql(name, column) if family(type_) == family(column["type"]) else f"TRY_CAST({quote(name)}::VARCHAR AS TIMESTAMP)"


def personal_again(con, real, made, profile, disguised=None):
    """Values of persons, and in a copy also keys, that stand on both sides more often than chance puts them there."""
    out, keys = [], disguised is not None
    for t, info in profile["tables"].items():
        if not count(con, real[t]) or t not in made:
            continue
        there = {n: type_ for n, type_, *_ in con.execute(f"DESCRIBE SELECT * FROM {made[t]}").fetchall()}
        for c, column in info["columns"].items():
            kind = column["kind"]
            is_key = keys and kind in ("key", "id", "uuid")
            is_text = keys and kind == "text"
            if c not in there or not (kind in PERSONAL or is_key or is_text):
                continue
            clean = f"lower(trim({quote(c)}::VARCHAR))"
            if kind in ("phone", "iban", "bank"):               # written with other signs between, it is the same number
                clean = f"regexp_replace({clean}, '[^0-9a-z]', '', 'g')"
            days = kind == "birth_date" and (family(column["type"]) == "time" or column.get("read_as"))
            counts = f"regexp_matches({clean}, '{SAYS}')" + (f" AND NOT regexp_matches({clean}, '{PLAN}')" if is_text else "")
            sets = [f"(SELECT DISTINCT ({x})::TIMESTAMP AS v FROM {v} WHERE v IS NOT NULL)" if days else f"(SELECT DISTINCT {clean} AS v FROM {v} WHERE {counts})" for v, x in ((real[t], read_sql(c, column)), (made[t], as_time(c, column, there[c])))]
            hits, a, b = con.execute(f"SELECT (SELECT count(*) FROM {sets[1]} SEMI JOIN {sets[0]} USING (v)), (SELECT count(*) FROM {sets[0]}), (SELECT count(*) FROM {sets[1]})").fetchone()
            name = "free text" if is_text else "key" if is_key else f"{kind} value"
            text = f"{number(hits)} of {number(b)} different {name}s stand in the real column too"
            expected = passed = 0
            if hits:
                expected, most = luck(con, real[t], sets, clean, column, a, b, days, is_text)
                if kind == "person" and column.get("part") in ("first", "last") and keys:         # Sander is a real name, and can be coined
                    expected += b * sum(v in coined() for v, in con.execute(f"FROM {sets[0]}").fetchall()) / COINED
                    most = max(most, by_chance(expected))
                passed = hits <= most
                text += f", chance alone would give about {number(rounded(expected))}" if expected >= .5 else ""
                if passed and hits >= .5 * b and b >= 20 and (column.get("distinct_share") or 0) > .5 and not days:
                    if why := same_rows(con, real[t], made[t], info, there, c, clean):
                        passed, text = False, f"{text}, and {why}"
            else:
                passed = True
            if keys and (t, c) in disguised:
                text += f". The column holds the keys of {disguised[t, c]}"
            out.append(safe("key" if is_key else "personal value", t, [c], hits, expected, passed, text))
    return out


def values_stay(con, real, made, profile):
    """Every other column of a copy, whatever it holds: the same values as in the real one, at any place, are named.
    Only what an anonymised profile shows too, amounts, numbers, flags and clock times stay on purpose."""
    out, stays = [], may_stay(profile)
    calendars = {(b["to"][0], c) for b in profile["between"] for c in b["to"][1:]}
    for t, info in profile["tables"].items():
        if t not in made or not count(con, real[t]):
            continue
        there = {n: type_ for n, type_, *_ in con.execute(f"DESCRIBE SELECT * FROM {made[t]}").fetchall()}
        for c, x in info["columns"].items():
            kind, fam, how = x["kind"], family(x["type"]), (x.get("read_as") or {}).get("as")
            if c not in there or kind in PERSONAL | {"key", "id", "uuid", "text", "flag", "time"} or fam == "flag" or x["type"].startswith("TIME") and fam != "time":
                continue
            if kind in ("number", "amount", "count") and (fam == "number" or how == "number"):
                continue
            if fam == "time" or how in ("date", "timestamp"):
                if (t, c) not in calendars and (found := dates_stay(con, real[t], made[t], read_sql(c, x), as_time(c, x, there[c]))):
                    out.append(safe("same values", t, [c], *found[:2], False, found[2]))
                continue
            clean = f"lower(trim({quote(c)}::VARCHAR))"
            shown = [str(v).strip().lower() for v in stays[t, c]] + ["", "{}", "[]", "null"]
            sets = [f"(SELECT DISTINCT {clean} AS v FROM {v} WHERE {clean} IS NOT NULL AND {clean} NOT IN (SELECT unnest(?::VARCHAR[])))" for v in (real[t], made[t])]
            hits, a, b = con.execute(f"SELECT (SELECT count(*) FROM {sets[1]} SEMI JOIN {sets[0]} USING (v)), (SELECT count(*) FROM {sets[0]}), (SELECT count(*) FROM {sets[1]})", [shown] * 4).fetchone()
            if not hits:
                continue
            con.execute(f"CREATE OR REPLACE TEMP TABLE stay_real AS FROM {sets[0]}", [shown])
            con.execute(f"CREATE OR REPLACE TEMP TABLE stay_made AS FROM {sets[1]}", [shown])
            digits = con.execute("SELECT avg(regexp_matches(v, '[0-9]')::INT) FROM stay_real").fetchone()[0] >= .5
            expected, most = luck(con, real[t], ["stay_real", "stay_made"], clean, x, a, b, False) if digits else (0., .5)          # codes can meet by chance, words do not
            con.execute("DROP TABLE stay_real; DROP TABLE stay_made")
            out.append(safe("same values", t, [c], hits, expected, hits <= most, f"{number(hits)} of {number(b)} different values stand in the real column too, and an anonymised profile would not show them"
                            + (f"; chance alone would give about {number(rounded(expected))}" if expected >= .5 else "")))
    return out


def dates_stay(con, real, made, x, there=None):
    """Dates that were not moved: far more rows find their date on the other side than when all dates move by some days."""
    side = lambda view, days=0: f"(SELECT v + INTERVAL {days} DAY AS v FROM (SELECT ({there or x if view == made else x})::TIMESTAMP AS v FROM {view}) WHERE isfinite(v))"
    here = 1 - unlike(con, (side(real), side(made)), ["v"])
    usual = max(1 - unlike(con, (side(real), side(real, days)), ["v"]) for days in (1, 7, 28, 365))
    n = con.execute(f"SELECT count(*) FROM {side(made)}").fetchone()[0]
    if n and usual < .95 and here > (1 + usual) / 2 and (here - usual) * n > 4 * math.sqrt(n) + 1:
        return here * n, usual * n, f"{percent(here)} of the dates stand on the same days as in the real column, dates moved by some days would give {percent(usual)}"


def keys_in_disguise(con, real, profile):
    """Columns that hold the keys of a table although nobody took them for keys: {(table, column): where the keys stand}."""
    out = {}
    columns = [(t, c, x) for t, info in profile["tables"].items() for c, x in info["columns"].items()]
    keys = [(t, c, x) for t, c, x in columns if x["kind"] == "key" and (x.get("distinct") or 0) >= 20]
    values = lambda t, c: f"(SELECT DISTINCT {quote(c)}::VARCHAR AS v FROM {real[t]} WHERE {quote(c)} IS NOT NULL)"
    for t, c, x in columns:
        if x["kind"] not in ("category", "code", "other", "person") or (x.get("distinct") or 0) < 20 or family(x["type"]) not in ("text", "number"):
            continue
        for k, d, y in keys:
            if (k, d) == (t, c) or family(y["type"]) != family(x["type"]) or x["distinct"] > 1.2 * y["distinct"]:
                continue
            found = con.execute(f"SELECT avg((k.v IS NOT NULL)::INT) FROM {values(t, c)} x LEFT JOIN {values(k, d)} k USING (v)").fetchone()[0] or 0
            if found >= .9 and family(x["type"]) == "number":          # small numbers lie among running numbers by nature
                low, high, first, last = con.execute(f"SELECT min(x), max(x), min(k), max(k) FROM (SELECT {quote(c)}::DOUBLE AS x, NULL::DOUBLE AS k FROM {real[t]} UNION ALL SELECT NULL, {quote(d)}::DOUBLE FROM {real[k]})").fetchone()
                found *= high - low >= .5 * (last - first)
            if found >= .9:
                out[t, c] = f"{k}.{d}"
                break
    return out


def same_rows(con, real, made, info, there, key, clean):
    """Why the rows behind a key are real: they also agree in another column, far more often than chance. Nothing to compare: be careful."""
    names = [c for c, x in info["columns"].items() if c != key and c in there and x["kind"] not in ("key", "id", "uuid", "text", "other") and (x.get("distinct") or 0) > 1][:20]
    if not names:
        return "no other column can show that the rows are others"
    side = lambda v: f"(SELECT {clean} AS k, {', '.join(f'{quote(c)}::VARCHAR AS c{i}' for i, c in enumerate(names))} FROM {v} WHERE {clean} <> '')"
    equal = con.execute(f"SELECT {', '.join(f'avg((a.c{i} = b.c{i})::INT)' for i in range(len(names)))} FROM {side(real)} a JOIN {side(made)} b USING (k)").fetchone()
    chance = [con.execute(f"SELECT coalesce(sum(p * p), 1) FROM (SELECT count(*) / sum(count(*)) OVER () AS p FROM {real} WHERE {quote(c)} IS NOT NULL GROUP BY {quote(c)}::VARCHAR)").fetchone()[0] for c in names]
    return "the rows behind them are the same too" if any(p < .8 and (e or 0) > p + .5 * (1 - p) for e, p in zip(equal, chance)) else ""


def names_again(con, real, made, profile, closed):
    """Real mails, phones, full names and streets in any text of the made rows, and categories that name persons."""
    out, sources, surnames = [], [], []
    for t, info in profile["tables"].items():
        by_part = {}
        for c, x in info["columns"].items():
            if family(x["type"]) != "text":
                continue
            v = f"{quote(c)}::VARCHAR"
            if x["kind"] in ("mail", "phone", "iban", "person", "address") and x.get("part") not in ("first", "last", "zip"):
                sources.append(f"SELECT {v} AS v, '{x['kind']}' AS kind FROM {real[t]}")
            if x["kind"] == "person":
                by_part.setdefault(x.get("part"), v)
                if x.get("part") != "first":
                    surnames.append(f"SELECT unnest(string_split_regex(lower({v}), '[^\\p{{L}}]+')) AS v FROM {real[t]}")
        if by_part.get("first") and by_part.get("last"):
            sources.append(f"SELECT trim({by_part['first']}) || ' ' || trim({by_part['last']}) AS v, 'person' AS kind FROM {real[t]}")
    bare = lambda v: f"regexp_replace(lower({v}), '[^\\p{{L}}0-9@]', '', 'g')"          # signs and spaces between do not hide a name or a phone
    con.execute(f"CREATE OR REPLACE TEMP TABLE check_names AS SELECT DISTINCT {bare('v')} AS v, kind, regexp_matches(v, '^[^\\p{{L}}@]*$') AS digits, regexp_matches(v, '[0-9@]') AS sure FROM ({' UNION ALL '.join(sources) or "SELECT '' AS v, '' AS kind"}) WHERE length({bare('v')}) >= 6")
    con.execute(f"CREATE OR REPLACE TEMP TABLE check_surnames AS SELECT DISTINCT v FROM ({' UNION ALL '.join(surnames) or "SELECT '' AS v"}) WHERE length(v) >= 3")
    for t, info in profile["tables"].items():
        if t not in made:
            continue
        there = {n: type_ for n, type_, *_ in con.execute(f"DESCRIBE SELECT * FROM {made[t]}").fetchall()}
        for c, x in info["columns"].items():
            if family(there.get(c, "")) != "text" or x["kind"] in ("phone", "iban", "bank", "ip", "uuid", "birth_date"):
                continue
            # a person or street of this column by chance is the matter of personal_again
            wanted = {"person": f"kind <> '{'person' if x.get('part') not in ('first', 'last') else ''}'", "mail": "kind <> 'mail'", "address": "kind <> 'address'", "text": "true"}.get(x["kind"], "(sure OR kind = 'person')")
            wanted += " AND NOT digits" * (x["kind"] in ("key", "id", "code") or bool(x.get("read_as")))
            grams = " UNION ALL ".join(f"SELECT i, k, array_to_string(w[p:p + {n}], '') AS v FROM (SELECT i, k, w, unnest(range(1, len(w) - {n} + 1)) AS p FROM words)" + " WHERE NOT regexp_matches(v, '[^0-9]')" * (n > 3) for n in range(6))
            hits, rows = con.execute(f"""WITH texts AS (SELECT row_number() OVER () AS i, x, k FROM (SELECT {quote(c)}::VARCHAR AS x, count(*) AS k FROM {made[t]} WHERE trim({quote(c)}::VARCHAR) <> '' GROUP BY 1 LIMIT {TEXTS})),
                words AS (SELECT i, k, list_filter(list_transform(string_split_regex(lower(left(x, 5000)), '[^\\p{{L}}0-9@.+-]+'), lambda y: {bare('y')}), lambda y: y <> '') AS w FROM texts), grams AS ({grams})
                SELECT (SELECT coalesce(sum(k), 0) FROM (SELECT DISTINCT i, k FROM grams SEMI JOIN (SELECT v FROM check_names WHERE {wanted}) USING (v))), (SELECT coalesce(sum(k), 0) FROM texts)""").fetchone()
            hits, rows = int(hits), int(rows)
            if hits or x["kind"] == "text":
                out.append(safe("names inside text", t, [c], hits, 0., hits == 0, f"{number(hits)} of {number(rows)} texts hold a real full name, mail, phone or street"))
            if x["kind"] in ("category", "code", "other", "url") and not x.get("read_as"):
                v = f"lower(trim({quote(c)}::VARCHAR))"
                both = [v for v, in con.execute(f"SELECT mode(trim({quote(c)}::VARCHAR)) FROM {made[t]} WHERE {v} IN (SELECT {v} FROM {real[t]}) AND {v} <> '' GROUP BY {v} LIMIT 500").fetchall()]
                shown = {str(v).strip().lower() for v, _ in closed["tables"][t]["columns"].get(c, {}).get("values") or [] if v is not None}
                doubt = could_be_persons(both)
                bad = sum((doubt or looks_personal(v)) and v.lower() not in shown for v in both)
                if len(both) <= 200 and both:
                    named = con.execute("SELECT count(DISTINCT x) FROM (SELECT x, unnest(string_split_regex(lower(x), '[^\\p{L}]+')) AS v FROM (SELECT unnest(?::VARCHAR[]) AS x)) SEMI JOIN check_surnames USING (v)", [both]).fetchone()[0]
                    bad = max(bad, named if named >= max(2, .5 * len(both)) else 0)
                if bad:
                    out.append(safe("names in a category", t, [c], bad, 0., False, f"{number(bad)} of {number(len(both))} real values that stand here look like persons, or hold a family name of another column. Close the column with --hide"))
    con.execute("DROP TABLE check_names; DROP TABLE check_surnames")
    return out


def nested(type_):
    return family(type_) == "other" and re.match(r"JSON|STRUCT|MAP|UNION|.*\]$", type_.upper()) is not None


HASHES = "[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}|[0-9a-fA-F]*[0-9][0-9a-fA-F]*"


def words_again(con, real, made, profile, closed, words=()):
    """Single words of names, addresses, free texts and hidden values, anywhere in a text of the output.
    Words of the values that may be shown, of headings and of invented texts do not count. Coined names can be real ones by chance."""
    shown, sources = may_stay(profile), []
    bare = lambda v: f"regexp_replace({v}, '{HASHES}', ' ', 'g')" if words else v          # with given links ids stand inside texts: dead is no word in 01c8dead. given.ids_again looks for them whole
    split = lambda v: f"unnest(regexp_extract_all(nfc_normalize({bare(v)}), '\\p{{L}}[\\p{{L}}\\p{{M}}]{{3,}}'))"
    free = [str(v) for values in shown.values() for v in values] + [x["text"]["prefix"][0] for t in closed["tables"].values() for x in t["columns"].values() if (x.get("text") or {}).get("prefix")]
    free += [n for t, info in profile["tables"].items() for n in (t, *info["columns"])]
    for t, info in profile["tables"].items():
        for c, x in info["columns"].items():
            if family(x["type"]) != "text" or x.get("read_as") or x["kind"] in ("key", "id", "uuid", "phone", "iban", "bank", "ip", "url"):
                continue
            v = f"{quote(c)}::VARCHAR"
            if x["kind"] == "mail":
                v = f"split_part({v}, '@', 1)"
            rows = f"SELECT DISTINCT {v} AS x FROM {real[t]}"
            if (t, c) in shown and shown[t, c]:
                con.execute("CREATE OR REPLACE TEMP TABLE check_shown AS SELECT DISTINCT lower(trim(v)) AS v FROM unnest(?::VARCHAR[]) u(v)", [[str(y) for y in shown[t, c]]])
                rows = f"SELECT x FROM ({rows}) ANTI JOIN check_shown s ON lower(trim(x)) = s.v"
            # in sentences the small words are usual ones, unless the whole column is written small
            usual = "avg((left(w, 1) = lower(left(w, 1)))::INT) > .5 AND NOT (SELECT bool_and(x = lower(x)) FROM rows)" if x["kind"] not in PERSONAL else "false"
            sources.append(f"(WITH rows AS MATERIALIZED ({rows}) SELECT lower(w) AS w FROM (SELECT {split('x')} AS w FROM rows) GROUP BY 1 HAVING NOT ({usual}))")
    if words:                                             # keys and values of nested columns
        sources += [f"(SELECT lower({split(as_text(quote(c), x['type']))}) AS w FROM {real[t]})" for t, info in profile["tables"].items() for c, x in info["columns"].items() if nested(x["type"])]
    if not sources:
        return []
    con.execute(f"CREATE OR REPLACE TEMP TABLE check_free AS SELECT DISTINCT lower({split('v')}) AS w FROM unnest(?::VARCHAR[]) u(v)", [free])
    con.execute("INSERT INTO check_free SELECT unnest(?::VARCHAR[])", [sorted(THINGS | own_words() | set(words))])
    con.execute(f"CREATE OR REPLACE TEMP TABLE check_words AS SELECT DISTINCT w FROM ({' UNION ALL '.join(sources)}) ANTI JOIN check_free USING (w)")
    likely = [w for w, in con.execute("FROM check_words").fetchall() if w in coined()]
    out = []
    for t, info in profile["tables"].items():
        if t not in made:
            continue
        for c, type_, *_ in con.execute(f"DESCRIBE SELECT * FROM {made[t]}").fetchall():
            kind = info["columns"].get(c, {}).get("kind")
            if family(type_) != "text" and not (words and nested(type_)) or kind in ("uuid", "phone", "iban", "bank", "ip"):
                continue
            con.execute(f"CREATE OR REPLACE TEMP TABLE check_texts AS SELECT i, lower({split('x')}) AS w FROM (SELECT x, row_number() OVER () AS i FROM (SELECT DISTINCT {as_text(quote(c), type_) if words else f'{quote(c)}::VARCHAR'} AS x FROM {made[t]}))")
            found = dict(con.execute("SELECT w, list(DISTINCT i) FROM check_texts SEMI JOIN check_words USING (w) GROUP BY 1").fetchall())
            if not found:
                continue
            chance = [w for w in found if w in coined()]
            expected = len(likely) * con.execute("SELECT count(DISTINCT w) FROM check_texts").fetchone()[0] / COINED
            sure = [w for w in found if w not in chance or len(chance) > 1 + by_chance(expected)]
            texts = len({i for w in sure for i in found[w]})
            out.append(safe("words of a hidden value", t, [c], texts, expected, not sure, f"{number(texts)} different texts hold a word that stands in a name, an address, a free text or a hidden value of the real tables"))
    con.execute("DROP TABLE check_free; DROP TABLE check_words; DROP TABLE IF EXISTS check_texts; DROP TABLE IF EXISTS check_shown")
    return out


def rows_again(con, real, made, profile):
    """Copied rows, with their key or with a new one, against what chance gives."""
    out = []
    for t, info in profile["tables"].items():
        if t not in made or not count(con, real[t]) or not count(con, made[t]):
            continue
        there = {n for n, *_ in con.execute(f"DESCRIBE SELECT * FROM {made[t]}").fetchall()}
        names = [c for c in info["columns"] if c in there]
        own = [c for c in names if info["columns"][c]["kind"] in PERSONAL - {"birth_date"} | {"key", "id", "uuid"}]         # a birth date with a place and a date finds a person without any name
        plain = [c for c in names if c not in own and (info["columns"][c].get("distinct") or 0) > 1]
        rest = "hash(" + (", ".join(f"{quote(c)}::VARCHAR" for c in plain) or "0") + ")"
        whole = "hash(" + ", ".join(f"{quote(c)}::VARCHAR" for c in names) + ")"
        for name, view in (("check_real", real[t]), ("check_made", made[t])):
            con.execute(f"CREATE OR REPLACE TEMP TABLE {name} AS SELECT {whole} AS w, {rest} AS r, hash(row_number() OVER ()) % 2 = 0 AS half FROM {view}")
        n, size = count(con, "check_made"), count(con, "check_real")
        if own:
            hits = con.execute("SELECT count(*) FROM check_made SEMI JOIN check_real USING (w)").fetchone()[0]
            pairs = con.execute(f"SELECT sum(k * (k - 1.0)) / {max(size * (size - 1), 1)} FROM (SELECT count(*) AS k FROM check_real GROUP BY r)").fetchone()[0]     # two rows drawn at random are equal
            # and agree in their key and in each thing that a person has: one column of each kind, because a mail follows from a name
            different = {}
            for c in own:
                kind = "key" if info["columns"][c]["kind"] in ("key", "uuid") else info["columns"][c]["kind"]
                different[kind] = max(different.get(kind, 1), info["columns"][c].get("distinct") or 1)
            expected = n * min(size * float(pairs) / math.prod(different.values()), 1)
            limit = min(by_chance(expected), (expected + n) / 2 if expected > .1 * n else n)
            out.append(safe("whole rows", t, [], hits, expected, hits <= limit, f"{number(hits)} of {number(n)} rows are equal to a real row in every column" + (f", chance alone would give about {number(rounded(expected))}" if expected >= .5 else "")))
        if len(plain) >= 2:
            half = "(SELECT DISTINCT r FROM check_real WHERE half)"
            found, natural, m = con.execute(f"SELECT (SELECT count(*) FROM check_made SEMI JOIN {half} USING (r)), (SELECT count(*) FROM (SELECT r FROM check_real WHERE NOT half) SEMI JOIN {half} USING (r)), "
                                            "(SELECT count(*) FROM check_real WHERE NOT half)").fetchone()
            share = natural / max(m, 1)
            # A price list or a time grid never repeats a row, but has few possible ones: rows put together from single columns meet real ones there too
            mixed = " POSITIONAL JOIN ".join(f"(SELECT {quote(c)} FROM part ORDER BY hash(i, {j}))" for j, c in enumerate(plain))
            loose = con.execute(f"WITH part AS MATERIALIZED (SELECT *, row_number() OVER () AS i FROM {real[t]} USING SAMPLE reservoir(20000 ROWS) REPEATABLE (1)) "
                                f"SELECT avg((r IN {half})::INT) FROM (SELECT {rest} AS r FROM {mixed})").fetchone()[0]
            expected = n * max(share, loose, .5 / max(m, 1))
            limit = at_most(expected)
            # In a simple table equal rows are normal. Only rows that chance does not explain count.
            out.append(safe("rows without key and person", t, [], found, expected, found <= limit or share > .5, f"{number(found)} of {number(n)} rows are equal to a row of one half of the real table, chance alone would give up to {number(math.floor(min(limit, n)))}"))
        con.execute("DROP TABLE check_real; DROP TABLE check_made")
    return out


def rare_again(con, real, made, profile, wanted=("category", "code", "text", "url", "other")):
    """Text values that stand in fewer than `least` real rows. A wrong spelling of a frequent value is not rare."""
    out, least = [], profile["least"]
    for t, info in profile["tables"].items():
        if t not in made:
            continue
        there = {n: type_ for n, type_, *_ in con.execute(f"DESCRIBE SELECT * FROM {made[t]}").fetchall()}
        for c, x in info["columns"].items():
            if family(x["type"]) != "text" or family(there.get(c, "")) != "text" or x["kind"] not in wanted or x.get("read_as"):
                continue
            v = f"lower(trim({quote(c)}::VARCHAR))"
            rare = f"(SELECT {v} AS v FROM {real[t]} WHERE {v} <> '' GROUP BY 1 HAVING count(*) < {least})"
            hits, a, b = con.execute(f"SELECT (SELECT count(*) FROM (SELECT DISTINCT {v} AS v FROM {made[t]}) SEMI JOIN {rare} USING (v)), (SELECT count(*) FROM {rare}), (SELECT count(DISTINCT {v}) FROM {made[t]})").fetchone()
            if not a:
                continue
            signs = con.execute(f"SELECT avg(regexp_matches(v, '[0-9]')::INT) FROM {rare}").fetchone()[0]
            expected = a * b / room(con, real[t], v) if signs > .5 else 0.          # codes can meet by chance, words do not
            out.append(safe("rare values", t, [c], hits, expected, hits <= by_chance(expected), f"{number(hits)} of {number(a)} values that stand in fewer than {least} real rows are found again" + (f", chance alone would give about {number(rounded(expected))}" if expected >= .5 else "")))
    return out


def nearest(result):
    """Made rows must not lie nearer to a real row than other real rows do."""
    out = []
    for t, s in result["_sides"].items():
        numbers, groups = features(s)
        numbers, groups = numbers[:12], dict(list((c, g) for c, g in groups.items() if not c.endswith(" is null"))[:8])
        n = s.sampled[0]
        if len(numbers) < 2 or len(numbers) + len(groups) < 3 or n < 400 or s.sampled[1] < 100:
            continue
        scale = {c: np.sort(s.get("v", c, 0)[~np.isnan(s.get("v", c, 0))]) for c in numbers}
        k = min(NEAR, n // 4, s.sampled[1])
        parts = [(0, slice(0, k)), (1, slice(0, k)), (0, slice(k, min(k + NEAR_FROM, n)))]
        rows = []
        for side, cut in parts:
            place = [np.nan_to_num(np.searchsorted(scale[c], s.get("v", c, side)[cut]) / max(len(scale[c]), 1), nan=2.) for c in numbers]
            place = [np.where(np.isnan(s.get("v", c, side)[cut]), 2., p) for c, p in zip(numbers, place)]
            rows.append((np.array(place, dtype=np.float32), np.array([g[side][cut] for g in groups.values()], dtype=np.int32).reshape(len(groups), len(place[0]))))
        (a_n, a_g), (b_n, b_g), (all_n, all_g) = rows
        rng = np.random.default_rng(1)                          # each column dealt out for itself: in a small grid such rows lie on real ones too
        deal = {c: rng.permutation(k) for c in [*numbers, *groups]}
        loose = [np.array([x[deal[c]] for c, x in zip(names, part)]).reshape(len(part), k) for names, part in ((numbers, all_n), (groups, all_g))]

        def find(x, g):
            out = []
            for i in range(x.shape[1]):
                d = np.zeros(all_n.shape[1], np.float32)
                for value, column in zip(x[:, i], all_n):
                    d += np.minimum(np.abs(column - value), 1)
                for value, column in zip(g[:, i], all_g):
                    d += column != value
                out.append(d.min())
            return np.array(out)

        real, made, mixed = find(a_n, a_g), find(b_n, b_g), find(*loose)
        low = [float(np.quantile(d, .1)) for d in (real, made, mixed)]
        same = [float((d < 1e-4).mean()) for d in (real, made, mixed)]
        passed = not (low[1] < .4 * min(low[0], low[2]) or same[1] * k > at_most(max(k * same[0], k * same[2], .5)))
        ratio = float(np.median(made) / max(np.median(real), 1e-9))
        out.append(safe("nearest row", t, [], rounded(low[1]), low[0], passed, f"the median distance of a made row to its nearest real row is {ratio:.2f} times that between real rows; in the nearest 10 % it is {number(rounded(low[1]))} against {number(rounded(low[0]))} "
                        f"({number(k)} rows of each side, tried against {number(all_n.shape[1])} real rows)"))
    return out


def small_groups(con, made, profile, result):
    """Rows of the copy that stand out by one or two categories."""
    out, least = [], profile["least"]
    for t, s in result["_sides"].items():
        names = sorted((c for c in s.places), key=lambda c: -s.places[c][0].max())[:4]
        for columns in [[c] for c in names] + [[a, b] for i, a in enumerate(names) for b in names[i + 1:]]:
            groups, rows = con.execute(f"SELECT count(*), coalesce(sum(k), 0) FROM (SELECT count(*) AS k FROM {made[t]} WHERE {' AND '.join(f'{quote(c)} IS NOT NULL' for c in columns)} GROUP BY {', '.join(map(quote, columns))}) WHERE k < {least}").fetchone()
            if groups:
                out.append({"table": t, "columns": columns, "groups": groups, "rows": int(rows)})
    return out
