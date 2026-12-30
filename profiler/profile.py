"""Measures one table, and joins all parts to a profile.

Each column is grouped once into a small table of its different values with their number of rows;
everything about the column is counted from there. So the figures are exact, also on big tables.
"""
import math
import sys
from datetime import date, datetime, timedelta
from itertools import combinations

import duckdb
import numpy as np
import pyarrow as pa

from . import kinds, safety
from .sources import CLOCKS, DAYS, Failed, SourceError, bare, comments, doubts, how_read, literal, quote, read_sql, safe_message, sampled

P = [0, .001, .01, .05, .1, .2, .3, .4, .5, .6, .7, .8, .9, .95, .99, .999, 1]
MOST = 200                        # longest list of values
LONG = 1000                       # longer texts are cut to this for the patterns
FEW = lambda least: max(3, least // 4)       # so many persons must stand behind a figure
NESTED = ("STRUCT", "MAP", "UNION", "BLOB", "BIT", "JSON", "GEOMETRY", "INTERVAL", "VARIANT")
NUMBERS = ("TINYINT", "SMALLINT", "INTEGER", "BIGINT", "HUGEINT", "UTINYINT", "USMALLINT", "UINTEGER", "UBIGINT", "UHUGEINT", "BIGNUM", "FLOAT", "DOUBLE", "DECIMAL")
FINE_FROM, FINE_TO = "DATE '1901-01-01'", "DATE '2201-01-01'"
SPACES = "E' \\t\\n\\r\\u00a0'"
EDGE = "' ', E'\\t', E'\\n', E'\\r', E'\\u00a0'"
STARTS, ENDS = f"left(v, 1) IN ({EDGE})", f"right(v, 1) IN ({EDGE})"
TRIMMED = f"CASE WHEN {STARTS} OR {ENDS} THEN trim(v, {SPACES}) ELSE v END"       # trim() alone is slow
LANGUAGES = {"en": "the and is to for please with not my this", "de": "der die das und ist nicht bitte ich mit ein", "fr": "le la les et est pas je une pour dans",
             "nl": "het een en niet ik van voor niet met zijn", "es": "el los las y es no por una con para", "it": "il di che non per una sono con del mi"}


# --- one table ---

def profile_table(con, view, options):
    """One entry of `tables`, without `within`."""
    least, name = options.get("least") or 20, bare(view)
    rows = con.execute(f"SELECT count(*) FROM {view}").fetchone()[0]
    view = sampled(con, view, options.get("sample"))
    n = con.execute(f"SELECT count(*) FROM {view}").fetchone()[0]
    types = {c: t for c, t, *_ in con.execute(f"DESCRIBE SELECT * FROM {view}").fetchall()}
    note, notes = comments(con, quote(name))
    doubtful = doubts(con, name)
    different = con.execute(f"SELECT count(DISTINCT hash({', '.join(map(quote, types))})) FROM {view}").fetchone()[0] if n else 0
    out = {"rows": rows, "rows_read": n, "small": n < 5 * least, "duplicate_rows": n - different, "comment": note, "keys": [], "almost_keys": [],
           "columns": {}, "within": {}}
    for column, type_ in types.items():
        _count_values(con, view, column, type_)
        out["columns"][column] = _column(con, column, type_, n, different, least, name, doubtful.get(column)) | {"comment": notes.get(column)}
    con.execute("DROP TABLE IF EXISTS counted")
    out["keys"], out["almost_keys"] = _keys(con, view, out["columns"], n, different)
    if n > different and out["keys"]:
        once = con.execute(f"SELECT count(*) FROM (SELECT 1 FROM {view} GROUP BY hash({', '.join(map(quote, types))}) HAVING count(*) = 1)").fetchone()[0]
        out["keys_repeat"] = 1 - once / n
    _sequences(con, view, out)
    return out


def _base(type_):
    return type_.split("(")[0].split(" ")[0].upper() if not type_.endswith("]") else "LIST"


def _family(type_):
    base = _base(type_)
    if base in NESTED or base == "LIST":
        return "nested"
    if base in NUMBERS:
        return "number"
    if base == "DATE" or base.startswith("TIMESTAMP"):
        return "time"
    if base.startswith("TIME"):
        return "clock"
    return "flag" if base == "BOOLEAN" else "text"


def family_of(x):
    """What a column of the profile is measured as."""
    how = x.get("read_as")
    return _family(x["type"]) if not how else "number" if how["as"] == "number" else "time"


def _count_values(con, view, column, type_):
    """The table `counted`: v (value), k (rows), len (length of a text)."""
    c, family = quote(column), _family(type_)
    con.execute("DROP TABLE IF EXISTS counted")
    if family == "nested":
        length = {"LIST": "len", "MAP": "cardinality", "BLOB": "octet_length"}.get(_base(type_))
        length = f"{length}({c})" if length else f"length({c}::VARCHAR)"
        sql = f"SELECT CASE WHEN {c} IS NOT NULL THEN hash({c}) END AS v, count(*) AS k, any_value({length}) AS len FROM {view} GROUP BY 1"
    elif family == "text":
        c = f"{c}::VARCHAR"
        cut = f"CASE WHEN length({c}) > {LONG} THEN left({c}, {LONG}) || hash({c}) ELSE {c} END"
        sql = f"SELECT {cut} AS v, count(*) AS k, any_value(length({c})) AS len FROM {view} GROUP BY 1"
    else:
        x = f"{c}::TIMESTAMP" if family == "time" and _base(type_) != "DATE" else f"{c}::TIME" if family == "clock" else c
        sql = f"SELECT {x} AS v, count(*) AS k FROM {view} GROUP BY 1"
    con.execute(f"CREATE TEMP TABLE counted AS {sql}")


def _column(con, name, type_, n, different, least, table, doubt=None):
    family = _family(type_)
    text = f"{TRIMMED} = ''" if family == "text" else "false"
    distinct, nulls, empty = con.execute(f"SELECT count(v), coalesce(sum(k) FILTER (v IS NULL), 0), coalesce(sum(k) FILTER ({text}), 0) FROM counted").fetchone()
    filled = int(n - nulls)
    share = lambda k: float(k or 0) / n if n else 0.0
    facts = {"filled": filled, "distinct": distinct, "distinct_share": distinct / filled if filled else 0.0, "table": table,
             "is_key": distinct == different == filled - (n - different) and distinct > max(1, n // 2)}
    facts |= _facts(con, family, distinct, type_) if filled else {}
    kind, sure, why = kinds.kind_of(name, type_, facts)
    how, unsure = _reads_as(con, name, family, facts, distinct, filled - empty) if filled and kind not in ("mail", "iban", "ip", "bank", "uuid", "url") else (None, None)
    if how:                              # a number or date in a text: measured as what it is, when its name does not say something else
        real = {"date": "DATE", "timestamp": "TIMESTAMP", "number": "DOUBLE"}[how["as"]]
        con.execute(f"CREATE OR REPLACE TEMP TABLE as_text AS FROM counted; CREATE OR REPLACE TEMP TABLE counted AS SELECT {read_sql('v', {'read_as': how})} AS v, sum(k)::BIGINT AS k FROM as_text GROUP BY 1")
        readable = con.execute("SELECT coalesce(sum(k), 0)::BIGINT FROM counted WHERE v IS NOT NULL").fetchone()[0]
        what = "number" if real == "DOUBLE" else "time"
        new = facts | _facts(con, what, distinct, real) | ({"reads": True, "decimals": how["digits"], "grouped": bool(how.get("thousands"))} if what == "number" else {})
        found = kinds.kind_of(name, type_ if what == "number" else real, new)
        if found[0] in ("number", "amount", "count", "date", "timestamp", "birth_date"):
            (kind, sure, why), facts, how["share"] = found, new, readable / (filled - empty)
        else:
            how = None
            con.execute("CREATE OR REPLACE TEMP TABLE counted AS FROM as_text")
    out = {"type": type_, "kind": kind, "part": kinds.part_of(name, kind, facts), "sure": sure, "why": why, "comment": None,
           "nulls": share(nulls), "empty": share(empty), "distinct": distinct, "distinct_share": facts["distinct_share"], "hidden": []}
    if how:
        out["read_as"] = how
    if doubt or unsure:
        out["unsure"] = doubt or unsure
    if not filled:
        return out
    out["per_value"] = spread(con, f"(SELECT k AS x, count(*) AS k FROM {'as_text' if how else 'counted'} WHERE v IS NOT NULL GROUP BY 1)", least)
    if family == "nested":
        out["text"] = _no_text() | {"length": spread(con, _grouped("len", "len IS NOT NULL"), least)}
        return out
    measured, fits, base = (family_of(out), readable, real) if how else (family, filled, type_)
    if kind not in ("key", "uuid", "text", "date", "timestamp", "time") or (kind == "text" and distinct <= MOST):
        out |= _values(con, measured, distinct, n, nulls, empty)
    if measured == "number":
        out["numbers"] = _numbers(con, base, n, fits, distinct, least)
    if measured == "time":
        out["times"] = _times(con, base, n, fits, least)
    if measured == "clock":
        out["times"] = _clock(con, filled, least)
    if family == "text" or family == "number" and kind in ("key", "id"):
        if how:
            con.execute("CREATE OR REPLACE TEMP TABLE counted AS FROM as_text")
        if family == "number":
            con.execute("CREATE OR REPLACE TEMP TABLE counted AS SELECT v::VARCHAR AS v, k, length(v::VARCHAR) AS len FROM counted")
        out["text"] = _text(con, kind, n, least)
    return out


# --- numbers and dates that are stored as text ---

MARKS = [(",", "."), (".", ","), (",", " "), (".", " "), (",", "\u00a0"), (",", "'"), (".", "'"), (".", "\u2019")]


def _reads_as(con, name, family, facts, distinct, filled):
    """(read_as, unsure) of a column of texts, or of whole numbers such as 20240131."""
    whole = family == "number" and facts["integer"] and facts["low"] is not None and 19000101 <= facts["low"] and facts["high"] <= 99991231 and distinct > 2
    if family != "text" and not whole or not filled:
        return None, None
    con.execute(f"CREATE OR REPLACE TEMP TABLE a_part AS SELECT trim(v::VARCHAR) AS v, sum(k)::BIGINT AS k FROM counted WHERE trim(v::VARCHAR) <> '' AND hash(v) % {max(1, distinct // 3000)} = 0 GROUP BY 1")
    share = lambda conditions: [float(x or 0) for x in con.execute("SELECT " + ", ".join(f"sum(k) FILTER ({c}) / sum(k)" for c in conditions) + " FROM a_part").fetchone()] if conditions else []
    match = lambda pattern: f"regexp_full_match(v, {literal(pattern)})"
    if share([match(r"[0-9]{1,4}[-/. ][0-9A-Za-z]{1,3}[-/. ][0-9]{2,4}([ T].*)?|(19|2[01]|99)[0-9]{6}")])[0] >= .95:
        return _date_format(share, whole)
    if family != "text" or share([match("[-+]?[0-9][0-9., '\u00a0\u2019]*")])[0] < .95:
        return None, None
    before = lambda t: rf"[-+]?(0|[1-9][0-9]*|[1-9][0-9]{{0,2}}([{t}][0-9]{{3}})+)"
    fits = dict(zip(MARKS, share([match(rf"{before(t)}([{d}][0-9]+)?") for d, t in MARKS])))
    # only one mark with exactly three digits behind it can be both
    sure = dict(zip(",.", share([f"contains(v, '{d}') AND NOT {match(rf'[-+]?[1-9][0-9]{{0,2}}([{d}][0-9]{{3}})+')} OR {match(rf'[-+]?[1-9][0-9]{{0,2}}([{o}][0-9]{{3}}){{2,}}')}" for d, o in ((",", "."), (".", ","))])))
    decimal, thousands = max(MARKS, key=lambda m: (fits[m] >= .95, sure[m[0]], fits[m]))
    if fits[decimal, thousands] < .95:
        return None, None
    grouped = share([f"contains(v, {literal(thousands)})"])[0]
    if not sure[decimal]:
        if share([match(r"[-+]?[0-9]+[.,][0-9]{3}")])[0]:
            return None, "thousands or decimals"
        named = set(kinds.words(name)) & (kinds.AMOUNTS | kinds.MEASURES | kinds.COUNTS)
        if not named and not grouped:
            return None, None                             # only digits: a number when the name says so, else it may be a code
        decimal = "," if grouped and thousands == "." else "."
    behind = con.execute(f"SELECT max(d), min(d) FROM (SELECT length(regexp_extract(v, '[{decimal}]([0-9]+)$', 1)) AS d FROM a_part WHERE {match(rf'{before(thousands)}([{decimal}][0-9]+)?')})").fetchone()
    return {"as": "number", "decimal": decimal, "thousands": thousands if grouped else None, "digits": behind[0] if behind[0] == behind[1] else None}, None


def _date_format(share, whole):
    """The format that gives back exactly the text it has read."""
    same = lambda text, f: f"strftime(try_strptime({text}, {literal(f)}), {literal(f)}) = {text}"
    day = "regexp_extract(v, '^([^ T]+)', 1)" if not whole else "v"
    days = [f for f, s in zip(DAYS, share([same(day, f) for f in DAYS])) if s >= .95]
    spaced = [f for f, s in zip(DAYS, share([same("v", f) for f in DAYS if " " in f])) if s >= .95]
    if spaced or not days:
        return {"as": "date", "format": "%d %b %Y"} if spaced else None, None
    if any(f.replace("-d", "d").startswith("%d") for f in days) and any(f.replace("-m", "m").startswith("%m") for f in days):
        return None, "day or month"
    if share([f"v = {day}"])[0] >= .95:
        return {"as": "date", "format": days[0]}, None
    rest = f"substr(v, length({day}) + 1)"
    ways = [s + c for s in " T" for c in CLOCKS]
    clocks = [f for f, s in zip(ways, share([same(f"'2001-01-01' || {rest}", "%Y-%m-%d" + f) for f in ways])) if s >= .95]
    return {"as": "timestamp", "format": days[0] + clocks[0]} if clocks else None, None


def _grouped(x, where):
    return f"(SELECT {x} AS x, sum(k)::BIGINT AS k FROM counted WHERE {where} GROUP BY 1)"


def spread(con, source, least, plain=lambda v: v, quarters=False):
    """Quantiles and ends of `source` (x, k: value and its number of rows). `plain` turns a number into what is shown.

    safe_ends: the same mean, but the outermost FEW - 1 rows count only as much as the next one, so one single
    very high value does not show. Closing takes these.
    """
    parts = ", ".join(f"min(x) FILTER (c >= greatest(1, ceil({p}::DOUBLE * n)))" for p in P + [.25, .75])
    *values, q1, q3 = con.execute(f"SELECT {parts} FROM (SELECT x, sum(k) OVER (ORDER BY x ROWS UNBOUNDED PRECEDING) AS c, sum(k) OVER () AS n FROM {source})").fetchone()
    if values[-1] is None:
        return None
    outer = [con.execute(f"SELECT x, k FROM {source} WHERE x IS NOT NULL ORDER BY x {way} LIMIT {least}").fetchall() for way in ("", "DESC")]
    rows = [_first_rows(o, least) for o in outer]
    whole = isinstance(values[0], int)
    return {"quantiles": [[p, plain(v if whole else float(v))] for p, v in zip(P, values)],
            "ends": [plain(_mean(r)) for r in rows], "safe_ends": [plain(_mean(_tone(r, least))) for r in rows]} | ({"quarters": (float(q1), float(q3))} if quarters else {})


def _first_rows(pairs, least):
    out = []
    for x, k in pairs:
        out += [float(x)] * int(min(k, least - len(out)))
    return out


def _tone(values, least):
    """`values` from the outside in: the outermost ones get the value of number FEW."""
    few = min(FEW(least), len(values))
    return [values[few - 1]] * few + values[few:]


def _mean(values):
    return min(max(math.fsum(values) / len(values), min(values)), max(values))


def _number(v):
    """A number for JSON, whole when it is whole in the source."""
    return v if v is None or isinstance(v, (bool, int, str)) else float(v)


def _facts(con, family, distinct, type_):
    """What kind_of needs to know about the values."""
    if family == "number":
        fine = "WHERE v IS NOT NULL" + (" AND isfinite(v)" if _base(type_) in ("FLOAT", "DOUBLE") else "")
        x = "v::DOUBLE"
        low, high, whole, even, a, b, digits = con.execute(f"SELECT min({x}), max({x}), bool_and({x} = trunc({x})), avg(({x} % 10 = 0)::INT) > .8, min(length(TRY_CAST(abs({x}) AS HUGEINT)::VARCHAR)) FILTER (abs({x}) < 1e30), "
                                             f"max(length(TRY_CAST(abs({x}) AS HUGEINT)::VARCHAR)) FILTER (abs({x}) < 1e30), median(length(TRY_CAST(abs({x}) AS HUGEINT)::VARCHAR)) FILTER (abs({x}) < 1e30) FROM counted {fine}").fetchone()
        scale = int(type_.split(",")[1].rstrip(") ")) if type_.startswith("DECIMAL(") else None
        return {"integer": bool(whole), "low": low, "high": high, "decimals": scale, "round": even, "same_digits": a if a == b and low and low > 0 else 0, "digits": digits or 0}
    if family == "time":
        return {"years": con.execute("SELECT quantile_disc(year(v), [.05, .5, .95]) FROM counted WHERE isfinite(v) AND year(v) > 1900").fetchone()[0]}
    if family != "text":
        return {}
    some = f"(SELECT trim(v) AS v, len FROM counted WHERE trim(v) <> '' AND hash(v) % {max(1, distinct // 3000)} = 0)"
    names = lambda which: "(" + ", ".join(map(literal, sorted(which))) + ")"
    word = "string_split_regex(lower(v), '[ ,]+')"
    looks = ", ".join(f"avg(regexp_full_match(v, {literal(p)})::INT)" for p in kinds.LOOKS.values())
    *found, first, last, both, things, words, length = con.execute(f"""
        SELECT {looks}, avg((one AND w[1] IN {names(kinds.FIRST)})::INT), avg((one AND w[1] IN {names(kinds.LAST)})::INT),
          avg((len(w) BETWEEN 2 AND 4 AND (w[1] IN {names(kinds.FIRST)} OR w[2] IN {names(kinds.FIRST)}) AND NOT thing)::INT), avg(thing::INT), avg(len(w)), avg(len)
        FROM (SELECT v, len, {word} AS w, len(w) = 1 AS one, len(list_filter(w, lambda x: x IN {names(kinds.THINGS)})) > 0 AS thing FROM {some})""").fetchone()
    looks = dict(zip(kinds.LOOKS, found)) | {"first": first, "last": last, "both": both, "things": things}
    return {"looks": {k: v or 0.0 for k, v in looks.items()}, "words": words or 0, "length": length or 0}


def _values(con, family, distinct, n, nulls, empty):
    """The most frequent values, when they are few or hold half of the rows."""
    fine = "v IS NOT NULL" + (f" AND {TRIMMED} <> '' AND len <= {LONG}" if family == "text" else "")
    top = con.execute(f"SELECT v, k, isfinite(v::DOUBLE) FROM counted WHERE {fine} ORDER BY k DESC, v LIMIT {MOST}" if family == "number"
                      else f"SELECT {'v::VARCHAR' if family in ('time', 'clock') else 'v'}, k, true FROM counted WHERE {fine} ORDER BY k DESC, v LIMIT {MOST}").fetchall()
    top = [(v, k) for v, k, finite in top if finite]
    held = sum(k for _, k in top)
    if not top or distinct > MOST and held < n / 2:
        return {}
    return {"values": [[_number(v), k / n] for v, k in top], "values_hidden": (n - nulls - empty - held) / n}


def _numbers(con, type_, n, filled, distinct, least):
    floating = _base(type_) in ("FLOAT", "DOUBLE")
    if floating:
        con.execute("CREATE OR REPLACE TEMP TABLE fine AS SELECT v, k FROM counted WHERE isfinite(v)")
        source, finite = "fine", con.execute("SELECT coalesce(sum(k), 0) FROM fine").fetchone()[0]
    else:
        source, finite = "(SELECT v, k FROM counted WHERE v IS NOT NULL)", filled
    zero_part = {"zero": 0.0, "negative": 0.0, "step": None, "spikes": [], "endings": [], "outliers": {"high": 0.0, "low": 0.0}, "decimals": 0, "integer": False}
    if not finite:
        return zero_part | {"not_finite": float((filled - finite) / n), "quantiles": [], "ends": []}
    x = "v::DOUBLE"
    s = spread(con, f"(SELECT v AS x, k FROM {source})", least, quarters=True)
    low, high = (dict(s["quantiles"])[p] for p in (0, 1))
    q1, q3 = s["quarters"]
    gap = 3 * (q3 - q1)
    digits = ", ".join(f"coalesce(sum(k) FILTER (abs({x} - round({x}, {d})) <= 1e-9 * greatest(1, abs({x}))), 0)" for d in range(7))
    zero, negative, over, under, *exact = con.execute(
        f"SELECT coalesce(sum(k) FILTER (v = 0), 0), coalesce(sum(k) FILTER (v < 0), 0), coalesce(sum(k) FILTER ({x} > {q3 + gap!r}), 0), "
        f"coalesce(sum(k) FILTER ({x} < {q1 - gap!r}), 0), {digits} FROM {source}").fetchone()
    whole = _base(type_) not in ("FLOAT", "DOUBLE", "DECIMAL") or exact[0] == finite
    decimals = next((d for d, k in enumerate(exact) if k >= .999 * finite), None)
    if decimals is None:
        decimals = min(15, max(6, 6 - math.floor(math.log10(high - low)))) if high > low else 6
    size = 10 ** decimals
    steps = [m for m in (1000, 500, 250, 100, 50, 25, 20, 10, 5, 2) if m / size <= max(abs(low), abs(high))] if decimals <= 6 and exact[min(decimals, 6)] >= .999 * finite else []
    fits = con.execute("SELECT " + ", ".join(f"sum(k) FILTER (round({x} * {size}) % {m} = 0)" for m in steps) + f" FROM {source}").fetchone() if steps else []
    step = next((m / size for m, k in zip(steps, fits) if (k or 0) >= .99 * finite), 1 / size) if distinct > 1 else None
    limit = max(.01, min(.05, 5 / distinct))
    spikes = con.execute(f"SELECT v, k FROM {source} WHERE k >= {math.ceil(limit * finite)} ORDER BY k DESC, v LIMIT 20").fetchall()
    endings = []
    if 1 <= decimals <= 3 and distinct > 20:       # prices that end with .99
        endings = con.execute(f"SELECT round(abs({x}) % 1, {decimals}) AS e, sum(k) FROM {source} GROUP BY 1 HAVING sum(k) >= {math.ceil(max(.1, 5 / size) * finite)} ORDER BY 2 DESC, 1 LIMIT 5").fetchall()
    return s | {"zero": float(zero / n), "negative": float(negative / n), "step": int(step) if step and step == int(step) else step,
                "spikes": [[_number(v), k / n] for v, k in spikes], "endings": [[e, float(k / n)] for e, k in endings],
                "outliers": {"high": float(over / n), "low": float(under / n)}, "decimals": 0 if whole else decimals, "integer": whole,
                "not_finite": float((filled - finite) / n)}


def _times(con, type_, n, filled, least):
    """Dates and time stamps; stand-ins such as 1900 or 9999 are kept apart."""
    day = _base(type_) == "DATE"
    con.execute("CREATE OR REPLACE TEMP TABLE fine AS SELECT v, k FROM counted WHERE isfinite(v) AND "
                f"v >= {FINE_FROM} AND v < {FINE_TO}")
    fine, all_ = con.execute("SELECT (SELECT sum(k) FROM fine), (SELECT coalesce(sum(k), 0) FROM counted WHERE isfinite(v))").fetchone()
    # 1970-01-01 alone, long before everything else, stands for "unknown"
    zero = con.execute("SELECT min(v) FILTER (v > TIMESTAMP '1970-01-01') >= TIMESTAMP '1975-01-01' AND min(v) = TIMESTAMP '1970-01-01' FROM fine").fetchone()[0]
    if zero:
        fine -= con.execute("DELETE FROM fine WHERE v = TIMESTAMP '1970-01-01' RETURNING k").fetchone()[0]
    odd = con.execute("SELECT v::VARCHAR, k FROM counted WHERE isfinite(v) AND v NOT IN (SELECT v FROM fine) ORDER BY k DESC, v LIMIT 10").fetchall()
    out = {"quantiles": [], "ends": [], "grain": "day", "weekday": None, "hour": None, "month": None, "gaps": 0.0, "peaks": [],
           "infinite": float((filled - all_) / n), "odd": [[v.replace(" ", "T", 1) if "(BC)" not in v else v, k / n] for v, k in odd],
           "odd_share": float((all_ - (fine or 0)) / n), "has_zone": "ZONE" in type_ or type_ == "TIMESTAMPTZ"}
    if not fine:
        return out
    if day:
        out |= spread(con, "(SELECT v - DATE '1970-01-01' AS x, k FROM fine)", least, lambda d: (date(1970, 1, 1) + timedelta(days=round(d))).isoformat())
    else:
        out |= spread(con, "(SELECT epoch_us(v) AS x, k FROM fine)", least, lambda u: (datetime(1970, 1, 1) + timedelta(microseconds=round(u))).isoformat())
        exact = con.execute("SELECT " + ", ".join(f"sum(k) FILTER (epoch_us(v) % {u} = 0)" for u in (86_400_000_000, 3_600_000_000, 60_000_000, 1_000_000, 1000)) + " FROM fine").fetchone()
        out["grain"] = next((g for g, k in zip(("day", "hour", "minute", "second", "millisecond"), exact) if (k or 0) >= .999 * fine), "microsecond")
    parts = {"weekday": ("isodow", 1, 7), "month": ("month", 1, 12)} | ({} if day else {"hour": ("hour", 0, 24)})
    for part, (function, first, size) in parts.items():
        found = dict(con.execute(f"SELECT {function}(v), sum(k) FROM fine GROUP BY 1").fetchall())
        out[part] = [float(found.get(i, 0) / fine) for i in range(first, first + size)]
    con.execute("CREATE OR REPLACE TEMP TABLE days AS SELECT v::DATE AS d, sum(k)::BIGINT AS k FROM fine GROUP BY 1")
    out["gaps"] = float(con.execute("SELECT 1 - count(*) / (max(d) - min(d) + 1) FROM days").fetchone()[0])
    out["peaks"] = [[d.isoformat(), float(k / n)] for d, k in con.execute(        # days far above the four weeks around them
        "SELECT d, k FROM (SELECT d, k, median(k) OVER (ORDER BY d ROWS BETWEEN 14 PRECEDING AND 14 FOLLOWING) AS usual, count(*) OVER () AS c FROM days) "
        f"WHERE c >= 30 AND k >= 3 * usual AND k >= {least} ORDER BY k DESC, d LIMIT 20").fetchall()]
    return out


def _clock(con, filled, least):
    """Times of day without a date."""
    text = lambda s: f"{int(s) // 3600:02d}:{int(s) // 60 % 60:02d}:{int(s) % 60:02d}"
    found = dict(con.execute("SELECT least(hour(v), 23), sum(k) FROM counted WHERE v IS NOT NULL GROUP BY 1").fetchall())
    return spread(con, _grouped("epoch(v)::BIGINT", "v IS NOT NULL"), least, text) | {
        "grain": "second", "weekday": None, "month": None, "hour": [float(found.get(i, 0) / filled) for i in range(24)],
        "gaps": 0.0, "infinite": 0.0, "odd": [], "odd_share": 0.0, "has_zone": False, "peaks": []}


def _no_text():
    return {"patterns": [], "prefix": None, "length": None, "words": None, "case": {"lower": 0.0, "upper": 0.0, "title": 0.0, "mixed": 0.0},
            "spaces": {"start": 0.0, "end": 0.0}, "other_spelling": 0.0, "language": None}


def _plain_shape(texts):
    """Pattern of ASCII texts: their bytes are translated at once, many times faster than in SQL."""
    texts = texts.combine_chunks() if isinstance(texts, pa.ChunkedArray) else texts
    texts = texts.cast(pa.string())
    valid, places, letters = texts.buffers()
    letters = pa.py_buffer(SHAPES[np.frombuffer(letters, np.uint8)].tobytes()) if letters else letters
    return pa.Array.from_buffers(pa.string(), len(texts), [valid, places, letters], offset=texts.offset)


SHAPES = np.arange(256, dtype=np.uint8)
SHAPES[ord("0"):ord("9") + 1], SHAPES[ord("A"):ord("Z") + 1], SHAPES[ord("a"):ord("z") + 1] = ord("9"), ord("A"), ord("a")
SHAPES[:32] = SHAPES[127] = ord("?")


def shape(con, v="v"):
    """SQL for the pattern of a text: A upper case letter, a other letter, 9 digit, ? no ASCII."""
    if not con.execute("SELECT count(*) FROM duckdb_functions() WHERE function_name = 'plain_shape'").fetchall()[0][0]:
        con.create_function("plain_shape", _plain_shape, ["VARCHAR"], "VARCHAR", type="arrow")
    other = f"regexp_replace(regexp_replace(regexp_replace(regexp_replace({v}, '\\p{{Lu}}', 'A', 'g'), '[^\\P{{L}}A]', 'a', 'g'), '[0-9]', '9', 'g'), '[^ -~]', '?', 'g')"
    return f"CASE WHEN strlen({v}) = length({v}) THEN plain_shape({v}) ELSE {other} END"


def _text(con, kind, n, least):
    full = f"v IS NOT NULL AND {TRIMMED} <> ''"
    out = _no_text()
    out["patterns"] = [[p, float(k / n)] for p, k in con.execute(
        f"SELECT {shape(con)} AS p, sum(k) FROM counted WHERE {full} AND len <= 40 GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT 20").fetchall()]
    prefix = {"url": "^([a-z]+://)", "phone": "^(\\+[0-9]{2,3} |0|\\+)", **dict.fromkeys(("key", "id", "code"), "^([^0-9]{1,12})[0-9]")}.get(kind)
    if prefix:
        found = con.execute(f"SELECT p, sum(k), sum(count(*)) OVER (PARTITION BY p) FROM (SELECT regexp_extract(v, {literal(prefix)}, 1) AS p, k FROM counted WHERE {full}) "
                            "WHERE p <> '' GROUP BY p ORDER BY 2 DESC LIMIT 1").fetchone()
        if found and found[1] > n / 2:
            held, values = con.execute("SELECT sum(k), count(*) FROM counted WHERE starts_with(v, ?)", [found[0]]).fetchone()
            out["prefix"], out["prefix_values"] = [found[0], float(held / n)], values
    spaces = "(length(trim(v)) - length(replace(trim(v), ' ', '')) + 1)"
    con.execute(f"CREATE OR REPLACE TEMP TABLE sizes AS SELECT len, CASE WHEN len > {LONG} THEN {spaces} * len // {LONG} ELSE {spaces} END AS words, sum(k)::BIGINT AS k "
                f"FROM counted WHERE {full} GROUP BY 1, 2")
    out["length"], out["words"] = (spread(con, f"(SELECT {x} AS x, sum(k)::BIGINT AS k FROM sizes GROUP BY 1)", least) for x in ("len", "words"))
    if not out["length"]:
        return out
    s = lambda condition: f"coalesce(sum(k) FILTER ({condition}), 0)"
    parts = con.execute(f"""SELECT {s('low AND NOT up')}, {s('up AND NOT low')}, {s('NOT low AND NOT up AND title')}, {s('NOT low AND NOT up AND NOT title')}, {s('a')}, {s('b')} FROM (
        SELECT k, v = lower(v) AS low, v = upper(v) AS up, CASE WHEN v <> lower(v) AND v <> upper(v) THEN NOT regexp_matches(v, '(^|[^\\p{{L}}])\\p{{Ll}}') END AS title,
          {STARTS} AS a, {ENDS} AS b FROM counted WHERE {full} AND len <= {LONG})""").fetchone()
    low, up, title, mixed, start, end = (float(x / n) for x in parts)
    out["case"], out["spaces"] = {"lower": low, "upper": up, "title": title, "mixed": mixed}, {"start": start, "end": end}
    if start or end or 0 < low < low + up + title + mixed or title or mixed:         # else no value has two spellings
        out["other_spelling"] = float(con.execute(f"SELECT coalesce(sum(k - top), 0) FROM (SELECT sum(k) AS k, max(k) AS top FROM counted WHERE {full} "
                                                  f"GROUP BY lower({TRIMMED}) HAVING count(*) > 1)").fetchone()[0] / n)
    if kind == "text":
        hits = con.execute("SELECT " + ", ".join(f"count(*) FILTER (len(list_intersect(w, {words.split()!r})) > 0)" for words in LANGUAGES.values())
                           + f" FROM (SELECT string_split_regex(lower(v), '[^\\p{{L}}]+') AS w FROM counted WHERE {full} LIMIT 5000)").fetchone()
        most = max(hits)
        out["language"] = list(LANGUAGES)[hits.index(most)] if most else None
    return out


# --- keys and sequences ---

def _names_rows(x):
    """May this column be part of a key? A measure that never repeats is none; a small number without gaps can be a line number."""
    if x["kind"] in ("other", "text", "amount", "count", "flag") or x["nulls"] or _family(x["type"]) == "number" and not (x.get("numbers") or {}).get("integer", True) or (x.get("read_as") or {}).get("as") == "number":
        return False
    if x["kind"] == "number":
        low, high = (dict(x["numbers"]["quantiles"])[p] for p in (0, 1))
        return low in (0, 1) and kinds.dense_enough(low, high, x["distinct"])
    return _base(x["type"]) not in ("FLOAT", "DOUBLE")


def _keys(con, view, columns, n, different):
    """The smallest sets of columns that never repeat, once equal rows are taken away."""
    if n < 2:
        return [], []
    rank = {"key": 0, "uuid": 1, "id": 2, "code": 3, "mail": 4, "number": 5, "date": 8, "timestamp": 8}
    order = sorted((c for c, x in columns.items() if _names_rows(x)), key=lambda c: rank.get(columns[c]["kind"], 7))
    single = [c for c in order if columns[c]["distinct"] == different]
    named = [c for c in single if rank.get(columns[c]["kind"], 7) <= 3]
    almost = []
    for c in order:
        x = columns[c]
        if x["kind"] in ("key", "id", "code", "uuid", "mail") and .95 <= x["distinct"] / different and (x["distinct"] < different or n > different):
            once = con.execute(f"SELECT count(*) / {n} FROM (SELECT 1 FROM {view} GROUP BY {quote(c)} HAVING count(*) = 1)").fetchone()[0]
            if once < 1:
                almost.append({"columns": [c], "share": once, "rows": n})
    found = named or [c for c in single if family_of(columns[c]) != "time"][:3]
    # sets of two and three: tried first on a part that holds all rows of some values
    everything = f"hash({', '.join(map(quote, columns))})"
    sets, tried = [], 0
    nearly = [a["columns"][0] for a in almost]
    order = [c for c in order if columns[c]["distinct"] > 1 and c not in nearly and c not in single][:12]
    if found:                            # beside a key only what names something and a line number; not what chance keeps apart
        order = [c for c in order if columns[c]["kind"] in ("id", "code", "uuid", "number") and columns[c]["distinct"] <= .9 * different]
    for size in (2,) if found else (2, 3):
        for cols in _sets(order, size):
            most = math.prod(columns[c]["distinct"] for c in cols)
            if most < different or tried >= 60 or found and different ** 2 < 10 * most:
                continue
            tried += 1
            widest = max(cols, key=lambda c: columns[c]["distinct"])
            part = f"hash({quote(widest)}) % {max(1, n // 50_000)} = 0"
            test = lambda where: con.execute(f"SELECT count(DISTINCT hash({', '.join(map(quote, cols))})), count(DISTINCT {everything}) FROM {view} WHERE {where}").fetchone()
            few, few_all = test(part)
            if few < .98 * few_all:
                continue
            all_, _ = test("true") if n > 50_000 else (few, few_all)
            if all_ == different:
                sets.append(cols)
                if len(sets) == 3:
                    break
            elif all_ >= .98 * different and not almost and not found:
                once = con.execute(f"SELECT count(*) / {n} FROM (SELECT 1 FROM {view} GROUP BY {', '.join(map(quote, cols))} HAVING count(*) = 1)").fetchone()[0]
                almost.append({"columns": cols, "share": once, "rows": n})
        if sets:
            break
    return [[c] for c in found] + sets or [[c] for c in single[:1]], almost


def _sets(names, size):
    """Sets of `size` names, those of the first names first."""
    return [list(c) for c in sorted(combinations(names, size), key=lambda c: sum(names.index(x) for x in c))]


def _sequences(con, view, table):
    columns = table["columns"]
    for name, x in columns.items():
        if x["kind"] not in ("key", "id") or x["distinct"] < 2 or x["kind"] == "id" and x["distinct_share"] < .9:
            continue
        c = quote(name)
        number = f"{c}::HUGEINT" if _family(x["type"]) == "number" else f"TRY_CAST(regexp_extract({c}::VARCHAR, '([0-9]{{1,18}})[^0-9]*$', 1) AS HUGEINT)"
        rises, pairs, gaps = con.execute(f"""SELECT count(*) FILTER (i > before), count(before), 1 - count(DISTINCT i) / (max(i) - min(i) + 1)
            FROM (SELECT i, lag(i) OVER () AS before FROM (SELECT {number} AS i FROM {view}))""").fetchone()
        if pairs:
            x["sequence"] = {"grows_with_row": rises >= .99 * pairs, "gaps": min(1.0, max(0.0, float(gaps))), "restarts_per": None, "starts_at": None}
    for key in table["keys"]:            # line numbers: 1, 2, 3 for each order
        last = columns[key[-1]]
        if len(key) < 2 or _family(last["type"]) != "number" or not last.get("numbers", {}).get("integer"):
            continue
        line, per = quote(key[-1]), ", ".join(map(quote, key[:-1]))
        starts = dict(last["numbers"]["quantiles"])[0]
        fits, all_ = con.execute(f"SELECT count(*) FILTER (low = {starts} AND high = {starts} + c - 1), count(*) FROM (SELECT min({line}) AS low, max({line}) AS high, "
                                 f"count(DISTINCT {line}) AS c FROM {view} GROUP BY {per})").fetchone()
        if starts in (0, 1) and fits >= .98 * all_:
            last["sequence"] = {"grows_with_row": True, "gaps": 0.0, "restarts_per": key[:-1], "starts_at": starts}


# --- all tables together ---

def say(text):
    print(text, file=sys.stderr, flush=True)


def profile_sources(con, views, options):
    """The whole profile; with `anonymize` closed, and tried against the real tables."""
    from . import cases, links, relations
    options = {"least": 20, "sample": None, "anonymize": False, "keep": [], "hide": []} | {k: v for k, v in options.items() if v is not None}
    if options["least"] < 2:
        raise SourceError("--least must be 2 or more.")
    safety.check_names(views, [c for v in views.values() for c, *_ in con.execute(f"DESCRIBE SELECT * FROM {v}").fetchall()], options)
    tables, where, owned = {}, "The sources", {}
    try:
        for i, (t, view) in enumerate(views.items(), 1):
            where = f"Table {t}"
            say(f"measuring {t} ({i} of {len(views)})")
            tables[t] = profile_table(con, view, options)
        settle_kinds(con, views, tables, options)
        where = "The relations between the tables"
        say("looking for keys that join the tables")
        near = []
        found, lost = links.comparable(con, views, tables, links.singles(con, views, tables, options.get("same") or (), near) + links.composites(con, views, tables))
        unlinked = (other := links.other_type(con, views, tables)) + [x for x in lost if x not in other]
        linked = {(t, c) for t, cols, *_ in found for c in cols} | {tuple(x["from"]) for x in unlinked}
        near = {tuple(x["from"]): x for x in sorted(near, key=lambda x: x["share"]) if tuple(x["from"]) not in linked}          # for each column the best one
        for t, cols in [(x[0], x[1]) for x in found] + [(x["from"][0], x["from"][1:]) for x in unlinked]:          # whatever its name says, a column with the keys of another table is no amount
            x = tables[t]["columns"][cols[0]]
            if len(cols) == 1 and x["kind"] in ("number", "amount", "count", "category") and _family(x["type"]) == "number":
                _is_id(con, views[t], cols[0], x, tables[t], options, "its values are the keys of another table")
        owned = own_rows(con, views, tables, found, options)
        for t, view in views.items():
            if sampled(con, view, options["sample"]) in owned:
                where = f"Table {t}"
                count_persons(con, owned[sampled(con, view, options["sample"])], tables[t], options["least"])
        known = options | {"owners": owned, "links": found}
        for i, (t, view) in enumerate(views.items(), 1):
            where = f"Table {t}"
            say(f"looking for rules in {t} ({i} of {len(views)})")
            tables[t]["within"] = relations.within(con, sampled(con, view, options["sample"]), tables[t]["columns"], known)
        where = "The relations between the tables"
        say("looking for rules between the tables")
        between = relations.between(con, views, tables, known)
        over_time = relations.over_time(con, views, tables, known)
        more = {"cases": cases.cases(con, views, tables, between, known), "totals": cases.totals(con, views, tables, between, known)}
        profile = {"version": 1, "made_at": date.today().isoformat(), "anonymized": False, "least": options["least"], "options": options,
                   "tables": tables, "between": between, "over_time": over_time, **more, "left_out": _not_measured(tables),
                   "unlinked": unlinked, "perhaps": list(near.values()),
                   "reading": [{"table": t} | how for t, how in how_read(con).items() if t in views],
                   "checked": {"against_real_data": False, "text_values_tried": 0}}
        if options["anonymize"]:
            where = "The check against the real tables"
            say("taking real values out, and checking against the real tables")
            profile = safety.close_and_check(con, views, profile, options)
    except duckdb.Error as e:
        raise Failed(f"{where} cannot be measured ({safe_message(e)}).") from None       # the message of DuckDB may hold a value
    finally:
        for source in owned.values():
            con.execute(f"DROP {'VIEW' if source.startswith('"rows of') else 'TABLE'} IF EXISTS {source}")
    return profile


def _not_measured(tables):
    out = []
    for t, table in tables.items():
        if table["rows"] != table["rows_read"]:
            out.append(f"{t}: a sample was read, not all rows")
        out += [f"{t}: {note.split(': ')[0]}: only the strongest partner is given" for note in (table.get("within") or {}).get("left_out") or []]
        if not table["small"] and not table.get("persons") and not is_person_table(table) and any(x["kind"] in ("id", "code") and x["distinct_share"] < .9 for x in table["columns"].values()):
            out.append(f"{t}: no column says who stands behind a row, so only rows were counted")
        out += [f"{t}.{c}: {_base(x['type'])}, only nulls and lengths" for c, x in table["columns"].items() if _family(x["type"]) == "nested"]
    return out


def _is_id(con, view, c, x, table, options, why):
    x |= {"kind": "id", "why": why}
    if "text" not in x:
        _count_values(con, sampled(con, view, options.get("sample")), c, x["type"])
        con.execute("CREATE OR REPLACE TEMP TABLE counted AS SELECT v::VARCHAR AS v, k, length(v::VARCHAR) AS len FROM counted")
        x["text"] = _text(con, "id", table["rows_read"], options["least"])


def settle_kinds(con, views, tables, options):
    """What only shows when all tables are known: whose key a column is, and personal values under an innocent name."""
    holders = {}
    for t, table in tables.items():
        for c, x in table["columns"].items():
            if x["kind"] == "key":
                holders.setdefault(c.lower(), []).append((t, c))
    for places in holders.values():
        if len(places) > 1:                  # order_id is the key of orders and points there from shipments
            fits = lambda p: (p[0].lower().rstrip("s")[:4] in p[1].lower(), tables[p[0]]["keys"][:1] == [[p[1]]], tables[p[0]]["rows"])
            for t, c in sorted(places, key=fits, reverse=True)[1:]:
                tables[t]["columns"][c]["kind"] = "id"
        first, name = tables[places[0][0]]["columns"][places[0][1]], set(kinds.words(places[0][1]))
        coded = not name & kinds.PLACES and (name & (kinds.IDS | kinds.NUMBERS | kinds.CODES)        # not the key of a list of countries
                                             or any("9" in p and s > .5 for p, s in (first.get("text") or {}).get("patterns") or []))
        for t, table in tables.items():      # customer_no counted from 1 looks like a number until the table of customers is known
            for c, x in table["columns"].items():
                if x["kind"] in ("number", "code", *(["category"] if coded else [])) and c.lower() == places[0][1].lower() and family_of(x) == _family(first["type"]) and first["distinct"] >= 20:
                    _is_id(con, views[t], c, x, table, options, "name")
    listed = {(t, c): x for t, table in tables.items() for c, x in table["columns"].items() if x["kind"] in ("category", "code", "id", "text") and _family(x["type"]) == "text" and x.get("values")}
    if not listed:
        return
    con.execute("CREATE OR REPLACE TEMP TABLE listed (t VARCHAR, c VARCHAR, place INTEGER, v VARCHAR, word VARCHAR)")
    con.executemany("INSERT INTO listed VALUES (?, ?, ?, ?, ?)", [(t, c, i, str(v).strip().lower(), w) for (t, c), x in listed.items() for i, (v, _) in enumerate(x["values"]) if isinstance(v, str)
                                                                 for w in kinds.name_words(v) or [None]])
    named = {place: [set(), {}] for place in listed}            # the values that stand in a personal column, and for the others the words that do
    for t, table in tables.items():
        for c, x in table["columns"].items():
            private, coded = x["kind"] in ("person", "mail", "phone", "iban"), x["kind"] == "key" and any("9" in p for p, _ in (x.get("text") or {}).get("patterns") or [])
            if _family(x["type"]) != "text" or not (private or coded):
                continue
            values = f"(SELECT DISTINCT lower(trim({quote(c)}::VARCHAR)) AS v FROM {views[t]})"
            for other, name, places in con.execute(f"SELECT t, c, list(DISTINCT place) FROM listed WHERE v IN {values} GROUP BY 1, 2").fetchall():
                it = listed[other, name]
                if (other, name) == (t, c):
                    continue
                if len(places) >= max(3, .5 * len(it["values"])) and (private or len(places) >= .95 * len(it["values"]) and x["distinct"] >= 20 and not set(kinds.words(name)) & kinds.PLACES):
                    it |= {"kind": x["kind"], "part": x["part"], "sure": .8, "why": "same values as a personal column"} if private else {"kind": "id", "why": "same values as the key of another table"}
                else:
                    named[other, name][0] |= {i for i in places if private or not it["values"][i][0].isalpha()}
            if x["kind"] == "person":
                for other, name, place, found in con.execute(f"SELECT t, c, place, list(DISTINCT word) FROM listed WHERE word IN (SELECT unnest(string_split_regex(v, '[^\\p{{L}}]+')) FROM {values}) GROUP BY ALL").fetchall():
                    if (other, name) != (t, c) and not set(kinds.words(name)) & kinds.PLACES:
                        named[other, name][1].setdefault(place, set()).update(found)
    con.execute("DROP TABLE listed")
    for (t, c), (places, found) in named.items():
        x = listed[t, c]
        some = {i for i in found if found[i]}
        if len(some | places) >= max(2, .5 * len(x["values"])):
            x["names_somebody"] = "all"
        elif single := places | {i for i in some if found[i] >= set(kinds.name_words(x["values"][i][0]))}:
            x["names_somebody"] = sorted(single)


# --- persons behind the figures ---

OWNERS = "approx_count_distinct(owner_) + count(*) FILTER (owner_ IS NULL)"


def own_rows(con, views, tables, found, options):
    """{view: the same rows with a column owner_}, for each table where a person or parent is known. Notes in `persons` who that is."""
    ends = [{"from": [child, *cols], "to": [parent, *keys]} for child, cols, parent, keys, *_ in found]
    out = {}
    for i, (t, table) in enumerate(tables.items()):
        owner = None if table["small"] else owner_of(tables, ends, t)
        if owner:
            table["persons"] = {"by": owner[0]}
            for view in dict.fromkeys((sampled(con, views[t], options.get("sample")), views[t])):
                join = " JOIN " in owner[1](views)               # a joined table is written down, since many statements read it
                name = quote(f"{'owned' if join else 'rows of'} {i} {bare(view)}")
                con.execute(f"CREATE OR REPLACE TEMP {'TABLE' if join else 'VIEW'} {name} AS {owner[1](views | {t: view})}")
                out[view] = name
    return out


def count_persons(con, source, table, least):
    """Rows are not persons: one customer with 300 orders alone can fill a group.

    Adds to each column the number of persons behind its values, peaks, hours and the rest, and puts values
    of too few persons at the end of the list. safe_ends are made again from the extremes of different persons.
    """
    few = FEW(least)
    table["persons"]["count"] = con.execute(f"SELECT {OWNERS} FROM {source}").fetchone()[0]
    spreads = []
    for c, x in table["columns"].items():
        numbers, times, by = x.get("numbers") or {}, x.get("times") or {}, {}
        if x["kind"] in safety.NO_VALUES - {"code", "text", "id"}:
            continue
        q = read_sql(c, x)
        if x.get("values") or numbers.get("spikes"):
            behind = {_number(v) if not isinstance(v, (date, datetime)) else v.isoformat(): k for v, k in con.execute(
                f"SELECT {q}, {OWNERS} FROM {source} WHERE {q} IS NOT NULL GROUP BY 1 HAVING count(*) >= {least}").fetchall()}
            if x.get("values"):
                rows = table["rows_read"]
                x["values"].sort(key=lambda v: not (round(v[1] * rows) >= least and behind.get(v[0], 0) >= few))          # stable: the rest stays in its order
                by["values"] = [behind.get(v, 0) for v, _ in x["values"]]
                shown = [v for v, k in zip(x["values"], by["values"]) if round(v[1] * rows) >= least and k >= few]
                if 1 - x["nulls"] - x["empty"] - sum(s for _, s in shown) > 1e-9:
                    con.execute("CREATE OR REPLACE TEMP TABLE shown AS SELECT unnest(?) AS v", [[str(v) for v, _ in shown]]) if family_of(x) == "text" else None
                    known = "(SELECT v FROM shown)" if family_of(x) == "text" else f"({', '.join(literal(v) if isinstance(v, str) else repr(v) for v, _ in shown) or 'NULL'})"
                    by["rest"] = con.execute(f"SELECT {OWNERS} FROM {source} WHERE {q} IS NOT NULL AND ({q}{'::VARCHAR' if family_of(x) == 'text' else ''} NOT IN {known})"
                                             + (f" AND trim({q}::VARCHAR) <> ''" if family_of(x) == "text" else "")).fetchone()[0] if shown else table["persons"]["count"]
            by["spikes"] = [behind.get(v, 0) for v, _ in numbers.get("spikes") or []]
        if times:
            for part, function, first in (("hour", "hour", 0), ("weekday", "isodow", 1), ("month", "month", 1)):
                if times.get(part):
                    found = dict(con.execute(f"SELECT {function}({q}), {OWNERS} FROM {source} WHERE {q} IS NOT NULL GROUP BY 1").fetchall())
                    by[part] = [found.get(i + first, 0) for i in range(len(times[part]))]
            for part in ("peaks", "odd"):
                if times.get(part):
                    days = ", ".join(literal(v[:10]) for v, _ in times[part] if "BC" not in v) or "NULL"
                    # a day on which one person holds most rows is the day of this person
                    found = dict(con.execute(f"SELECT d, CASE WHEN max(k) FILTER (owner_ IS NOT NULL) > sum(k) / 2 THEN 1 ELSE sum(CASE WHEN owner_ IS NULL THEN k ELSE 1 END) END::BIGINT FROM "
                                             f"(SELECT {q}::DATE::VARCHAR AS d, owner_, count(*) AS k FROM {source} WHERE d IN ({days}) GROUP BY 1, 2) GROUP BY 1").fetchall())
                    by[part] = [found.get(v[:10], 0) for v, _ in times[part]]
        if by:
            x["persons"] = by
        spreads += [c] if (numbers or times).get("ends") and family_of(x) != "clock" else []
    for i in range(0, len(spreads), 8):
        _ends_of_persons(con, source, table, spreads[i:i + 8], least)


def _ends_of_persons(con, source, table, names, least):
    x, fine = {}, {}
    for i, c in enumerate(names):
        q, time = read_sql(c, table["columns"][c]), family_of(table["columns"][c]) == "time"
        x[i] = f"epoch({q}::TIMESTAMP)" if time else f"{q}::DOUBLE"
        fine[i] = f"{q} >= {FINE_FROM} AND {q} < {FINE_TO}" if time else f"isfinite({q}::DOUBLE)"
        if time and any(v.startswith("1970-01-01") for v, _ in table["columns"][c]["times"]["odd"]):
            fine[i] += f" AND {q}::DATE <> DATE '1970-01-01'"
    con.execute("CREATE OR REPLACE TEMP TABLE outer_ AS SELECT " + ", ".join(f"min({x[i]}) FILTER ({fine[i]}) AS a{i}, max({x[i]}) FILTER ({fine[i]}) AS b{i}" for i in x)
                + f" FROM {source} GROUP BY coalesce(owner_, hash({', '.join(map(quote, names))}))")
    for i, c in enumerate(names):
        part = table["columns"][c].get("times") or table["columns"][c]["numbers"]
        ends = []
        for column, way in ((f"a{i}", ""), (f"b{i}", "DESC")):
            values = [v for v, in con.execute(f"SELECT {column} FROM outer_ WHERE {column} IS NOT NULL ORDER BY 1 {way} LIMIT {least}").fetchall()]
            ends.append(_mean(_tone(values, least)) if values else None)
        by = table["columns"][c].setdefault("persons", {})
        by["count"] = con.execute(f"SELECT count(a{i}) FROM outer_").fetchone()[0]
        if "quarters" in part:
            q1, q3 = part["quarters"]
            by["outliers"] = dict(zip(("high", "low"), con.execute(f"SELECT count(*) FILTER (b{i} > {q3 + 3 * (q3 - q1)!r}), count(*) FILTER (a{i} < {q1 - 3 * (q3 - q1)!r}) FROM outer_").fetchone()))
        if None in ends or ends[0] > ends[1]:
            continue
        if "times" in table["columns"][c]:
            ends = [(datetime(1970, 1, 1) + timedelta(seconds=round(e))).isoformat() for e in ends]
            ends = [e[:10] for e in ends] if len(part["safe_ends"][0]) == 10 else ends
        part["safe_ends"] = [max(ends[0], part["safe_ends"][0]), min(ends[1], part["safe_ends"][1])]
    con.execute("DROP TABLE outer_")


PERSON_ID = kinds.PEOPLE_TABLES | {"patient", "account", "konto", "versicherter", "insured", "visitor", "besucher", "session", "device", "pat", "pid", "subject", "proband", "cust", "kd",
                                   "kdnr", "usr", "emp", "resident", "bewohner", "vers", "pupil", "schüler", "tenant", "mieter", "citizen", "participant", "teilnehmer", "participants"}


def owner_of(tables, between, table, depth=0):
    """The column that tells which person a row belongs to: (label, views -> SQL of the rows with owner_), or None.

    None also when each row is a person itself: then rows are persons.
    """
    columns, view = tables[table]["columns"], lambda views: views[table]
    own = lambda c: (c, lambda views: f"SELECT *, hash(lower({quote(c)}::VARCHAR)) AS owner_ FROM {view(views)}")
    if is_person_table(tables[table]):
        return None
    links = sorted((b for b in between if b["from"][0] == table and b["to"][0] != table), key=lambda b: -math.prod(columns[c]["distinct"] for c in b["from"][1:]))
    for b in links:
        if is_person_table(tables[b["to"][0]]) and len(b["from"]) == 2 and columns[b["from"][1]]["distinct"] >= 20:
            return own(b["from"][1])
    for wanted in (("mail", "phone", "iban", "person"), ("id", "code")):
        found = [c for c, x in columns.items() if x["kind"] in wanted and x["distinct"] >= 20 and (x["kind"] not in ("id", "code") or set(kinds.words(c)) & PERSON_ID)
                 and x.get("part") not in ("first", "last")]
        if found:
            return own(max(found, key=lambda c: columns[c]["distinct"]))
    for b in links if depth < 3 else []:
        parent = b["to"][0]
        above = owner_of(tables, between, parent, depth + 1) or is_person_table(tables[parent]) and (parent, None)
        if above:
            keys = ", ".join(map(quote, b["to"][1:]))
            join = " AND ".join(f"c.{quote(a)} = p.k{i}" for i, a in enumerate(b["from"][1:]))
            named = ", ".join(f"{quote(k)} AS k{i}" for i, k in enumerate(b["to"][1:]))
            source = above[1] or (lambda views, p=parent, keys=keys: f"SELECT *, hash({keys}) AS owner_ FROM {views[p]}")
            return f"{parent}.{above[0]}" if above[1] else parent, lambda views: (
                f"SELECT c.*, p.owner_ FROM {view(views)} c LEFT JOIN (SELECT {named}, any_value(owner_) AS owner_ FROM ({source(views)}) GROUP BY {keys}) p ON {join}")
    # nobody is named: what repeats best may be the badge or the card of a person
    ids = [c for c, x in columns.items() if x["kind"] in ("id", "code") and x["distinct"] >= 20 and x["distinct_share"] < .9]
    if not ids:          # a table about very few persons: 3,000 measurements of three patients, pay slips of nine employees
        ids = [c for c, x in columns.items() if x["kind"] in ("id", "code", "person", "mail", "phone", "iban") and x["distinct"] and set(kinds.words(c)) & (PERSON_ID | {"mail", "email"})]
    return own(max(ids, key=lambda c: columns[c]["distinct"])) if ids else None


def is_person_table(table):
    """One row is one person: names, mails or phones that hardly repeat."""
    return any(x["kind"] in ("mail", "phone", "iban", "person") and x["distinct_share"] > .8 and x["nulls"] < .7 for x in table["columns"].values())
