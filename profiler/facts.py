"""Every rule of a profile as one plain sentence with figures and, where it can be tried, one query.

Used by ask, agent, pages and check, so that all four say the same.
"""
import math
import re

from .sources import quote, read_sql


class Problem(ValueError):
    """Something the caller can repair. The message is one sentence and safe to print."""


DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
PERSONAL = {"person", "mail", "phone", "address", "birth_date", "iban", "bank", "health", "ip"}
NUMBER_TYPES = re.compile(r"^(U?(TINY|SMALL|BIG|HUGE)?INT(EGER)?$|DECIMAL|DOUBLE|FLOAT|REAL)", re.I)


def literal(v):
    if isinstance(v, bool):
        return str(v).lower()
    return str(v) if isinstance(v, (int, float)) else "'" + str(v).replace("'", "''") + "'"


# --- figures in words ---

def number(x):
    """A number for reading: thousands apart, four digits that matter."""
    if x is None:
        return "-"
    if isinstance(x, bool):
        return str(x).lower()
    if isinstance(x, str):
        return x.replace("T00:00:00", "").replace("T", " ")[:16]
    if not math.isfinite(x):
        return str(float(x))                                  # nan, inf: a share of an empty group
    if x == int(x) and abs(x) < 1e15:
        return f"{int(x):,}"
    if abs(x) >= 1000:
        return f"{x:,.2f}" if abs(x) < 1e7 else f"{x:.4g}"
    return f"{x:.4g}"


def percent(x):
    """A share for reading. 0 % and 100 % only stand for never and always."""
    if x is None:
        return "-"
    p = 100 * x
    if p <= 0 or p >= 100:
        return f"{p:.0f} %"
    text = f"{p:.0f}" if 10 <= p <= 90 else f"{p:.1f}"
    digits = 1
    while float(text) in (0, 100) and digits < 7:
        digits += 1
        text = f"{p:.{digits}f}"
    return text.removesuffix(".0") + " %"


def duration(s):
    """Seconds in the unit that reads best."""
    for unit, size in (("days", 86400), ("hours", 3600), ("minutes", 60)):
        if abs(s) >= 2 * size:
            return f"{s / size:,.0f} {unit}" if abs(s) >= 100 * size else f"{s / size:.3g} {unit}"
    return f"{s:.3g} seconds"


def at(spread, p):
    return next((v for q_, v in spread["quantiles"] if abs(q_ - p) < 1e-9), None)


def mean_of(spread):
    """The mean as the quantiles give it: near, not exact."""
    points = spread["quantiles"]
    if len(points) < 2 or not isinstance(points[0][1], (int, float)):
        return None
    return sum((b - a) * (x + y) / 2 for (a, x), (b, y) in zip(points, points[1:]))


def spread_words(spread, say=number, rows=None, least=20):
    """A spread in one line. Names a constant, and a value that fills a good part of the rows.

    With `rows`, points with fewer than `least` rows behind them are left out: there an end stands in for the value.
    """
    points = (spread or {}).get("quantiles") or []
    if not points:
        return "no figures"
    if points[0][1] == points[-1][1]:
        return f"always {say(points[0][1])}"
    low, high = spread.get("ends") or (points[0][1], points[-1][1])
    if rows is not None:
        points = [p for p in points if min(p[0], 1 - p[0]) * rows >= least * .95] or [[.5, at(spread, .5)]]
    parts = [f"{name} {say(at(spread, p))}" for name, p in (("5 %", .05), ("20 %", .2), ("median", .5), ("80 %", .8), ("95 %", .95)) if any(abs(q_ - p) < 1e-9 for q_, _ in points)]
    out = f"{say(low)} to {say(high)}: " + ", ".join(parts)
    mean = mean_of(spread)
    if mean is not None:
        ends = [name for name, end, near, far in (("lowest", low, .001, .05), ("highest", high, .999, .95)) if at(spread, near) == end != at(spread, far)]
        out += f", mean about {say(mean)}" + (f" without the {' and '.join(ends)} rows" if ends else "")      # few rows or persons stood there: the end was cut
    runs = []
    start = 0
    for i in range(1, len(points) + 1):
        if i == len(points) or points[i][1] != points[start][1]:
            if points[i - 1][0] - points[start][0] >= .1:
                runs.append((points[i - 1][0] - points[start][0], points[start][1]))
            start = i
    if runs and len(runs) <= 3:
        out += "; " + ", ".join(f"at least {percent(w)} are {say(v)}" for w, v in sorted(runs, reverse=True, key=lambda r: r[0]))
    return out


def top_share(spread, none=0., part=.2):
    """Which part of all rows belongs to the first `part` of the parents, by their number of rows."""
    points = [(none + p * (1 - none), v) for p, v in spread["quantiles"]]
    area = lambda start: sum((q - max(p, start)) * ((a + (b - a) * (max(p, start) - p) / (q - p)) + b) / 2 for (p, a), (q, b) in zip(points, points[1:]) if q > max(p, start))
    return area(1 - part) / area(0) if area(0) else None


# --- places of categories ---

def shares_of(column):
    """The listed shares of a category, by place."""
    if column.get("values"):
        return [s for _, s in column["values"]]
    return column.get("codes") or []


def place_name(name, column, place):
    """The value at a place, or the name that stands for a hidden one: channel_1, for numbers the place itself."""
    values = column.get("values") or []
    if place is not None and place < len(values) and values[place][0] is not None:
        return values[place][0]
    return place if NUMBER_TYPES.match(column.get("type", "")) else f"{name}_{place}"


FEW = "a few others"                                          # rows of one or a few persons: that they are there is said, how many is not


def rest_words(column, rows, least=0):
    """The values that are not listed. Fewer than `least` rows get no figure: one person could stand there."""
    rest = column.get("values_hidden") or 0
    if column.get("rest") == "few" or .5 <= rest * rows < least * .95:
        return FEW
    return f"others {percent(rest)}" if rest * rows >= .5 else ""


def few_words(x):
    """The line under a rule whose groups of a few rows or persons were left out."""
    return [FEW + ": no figures"] if x.get("rest_few") else []


def few_rows(profile):
    return profile["least"] if profile.get("anonymized") else 0


def is_hidden(column, place):
    values = column.get("values") or []
    return not (place is not None and place < len(values) and values[place][0] is not None)


def say_place(name, column, place):
    """For reading: 'app' in quotes is a real value, channel_1 without quotes stands for a hidden one."""
    if place is None:
        return "any other value"
    if is_hidden(column, place):
        return f"{name}_{place}"
    v = place_name(name, column, place)
    return literal(v) if not isinstance(v, str) or len(v) <= 40 else literal(v[:39] + "…")


# --- facts ---

def facts(profile, table=None, column=None, sources=None, hidden=()):
    """All rules, strongest first: [{sort, tables, columns, text, details, share, rows, score, sql, tested}].

    sources: {table: what stands behind FROM}, when the views have other names than the tables.
    hidden: columns ("table.column") whose values are written as the names of hidden values.
    `tested` is true when `sql` gives one row (share, rows) that can be compared with `share`.
    """
    out = []
    source = lambda t: (sources or {}).get(t) or quote(t)

    def add(sort, names, text, share=None, rows=None, score=0., details=(), sql=None, tested=False, needs=(), says=None, like=None):
        biggest = max(profile["tables"][t]["rows"] for t, _ in names)
        if sort in ("rule", "limit", "order", "null when", "always", "never together"):       # wide rules first, then those of few rows or of two joined tables
            score -= .6 * (rows is not None and rows < .02 * biggest) + .7 * (len({t for t, _ in names}) > 1)
        out.append({"sort": sort, "tables": list(dict.fromkeys(t for t, _ in names)), "columns": [f"{t}.{c}" for t, c in names], "text": text,
                    "details": list(details), "share": share, "rows": rows, "score": round(score, 3), "sql": sql, "tested": tested and sql is not None,
                    "says": says, "like": like, "places": [(f"{t}.{c}", p) for t, c, p in needs], "hidden_values": any(is_hidden(profile["tables"][t]["columns"][c], p) for t, c, p in needs)})

    for t, info in profile["tables"].items():
        table_facts(t, info, source(t), profile, add)
        rule_facts(info.get("within") or {}, Place(profile, source(t), lambda c, t=t: (t, c), hidden), profile, add)
    for b in profile.get("between") or []:
        relation_facts(b, source, profile, add, hidden)
    for x in profile.get("cases") or []:
        case_facts(x, source, profile, add, hidden)
    for x in profile.get("totals") or []:
        total_facts(x, source, profile, add)
    for t, x in (profile.get("over_time") or {}).items():
        if t in profile["tables"]:
            time_facts(t, x, profile["tables"][t], source(t), add, hidden)
    if table:
        out = [f for f in out if table in f["tables"]]
    if column:
        out = [f for f in out if f"{table}.{column}" in f["columns"]]
    said = {(tuple(f["columns"]), f["rows"]) for f in out if f["sort"] in ("rule", "null when")}
    out = [f for f in out if f["sort"] != "always" or (tuple(f["columns"]), f["rows"]) not in said]      # the same rule from another part
    return sorted(out, key=lambda f: -f["score"])


ECHOES = {"rule", "limit", "null when", "always", "nulls by category", "number by category", "two categories", "time by category", "never together"}


def once(profile, found):
    """Each rule once. The same rule seen through another column, date or table goes into `also` of the strongest one.

    An echo is: a value that a list of cases already explains, a limit on another date, a rule that picks the same rows,
    a rule turned round, or the same two columns under the name they have in the parent table.
    """
    parent = {}
    for b in profile.get("between") or []:
        parent |= {f"{b['from'][0]}.{x['from']}": f"{b['to'][0]}.{x['to']}" for x in b.get("values_agree") or [] if x["share"] >= .95 and b["from"][0] != b["to"][0]}

    def name(c):
        for _ in range(5):
            c = parent.get(c, c)
        return c

    def is_time(c):
        t = next(t for t in profile["tables"] if c.startswith(t + ".") and c[len(t) + 1:] in profile["tables"][t]["columns"])
        return bool(profile["tables"][t]["columns"][c[len(t) + 1:]].get("times"))

    def cause(f):                                             # near copies of one column share the names of the first one
        return f["sort"], *(f.get("like") or f["columns"][:2] if len(f["columns"]) == 2 else [id(f)]), str(f["says"])

    alike = {}
    for f in found:
        alike.setdefault(cause(f), []).append(f)
    stands = {key: next((f for f in some if not f.get("like")), some[0]) for key, some in alike.items() if any(f.get("like") for f in some)}

    out, seen, explained = [], {}, {}                         # explained: values that a list of cases names
    for f in found:
        first = stands.get(cause(f), f)
        if first is not f:
            continue
        f = f | {"also": list(dict.fromkeys(c for x in alike[cause(f)] if x.get("like") for c in x["columns"][:2] if c not in f["columns"]))}
        if f["sort"] == "cases":
            for v in f["says"]:
                explained[name(f["columns"][0]), v] = f
        if f["sort"] in ECHOES and len(f["columns"]) == 2:
            target, when = map(name, f["columns"])
            keys = [("pair", f["sort"], frozenset((target, when)))] if f["says"] is None else []
            if f["says"] is not None:
                value, condition = f["says"]
                near = round(math.log(max(f["rows"] or 1, 1)) / .05)
                keys = [("rows", target, value, near + i) for i in (0, -1, 1)] if f["sort"] != "limit" else []
                keys += [("turned", frozenset(((target, value), (when, condition))))] if f["sort"] != "limit" else [("date", target, value, "of a time")] if is_time(f["columns"][1]) else []
            first = explained.get((target, f["says"][0])) if f["says"] and f["sort"] in ("rule", "limit") else None
            first = first or next((seen[k] for k in keys if k in seen), None)
            if first:
                new = [c for c in f["columns"][::-1] if c not in first["also"] + first["columns"]]
                first["also"] += new[:1]
                continue
            for k in keys[:1] + keys[3:]:
                seen[k] = f
        out.append(f)
    said = {}                                                 # word for word the same: the one that says more
    for f in out:
        key = tuple(f["tables"]), f["text"]
        if key not in said or len(f["details"]) > len(said[key]["details"]):
            said[key] = f
    return list(said.values())


def also_words(f):
    names = f.get("also") or []
    return "also seen in " + ", ".join(names[:6]) + (f" and {len(names) - 6} more" if len(names) > 6 else "") if names else ""


def share_sql(source, applies, holds):
    return f"SELECT avg(CASE WHEN {holds} THEN 1.0 ELSE 0 END) AS share, count(*) AS rows FROM {source} WHERE {applies}"


def repeats(info):
    return bool(info.get("keys_repeat") or info.get("duplicate_rows"))


def table_facts(t, info, source, profile, add):
    """What one column, or a key, shows alone."""
    columns = info["columns"]
    n = info["rows"]
    # one column or key
    for key in info.get("keys") or []:
        names = ", ".join(map(quote, key))
        add("key", [(t, c) for c in key], f"{' + '.join(key)} never repeats: a key of {t}" + (" once equal rows are taken away" if repeats(info) else "") + (f"; {percent(info['keys_repeat'])} of the rows share theirs with a copy" if info.get("keys_repeat") else ""), 1.0, n, 1.9,
            sql=f"SELECT coalesce(count(*) FILTER (WHERE k = 1) / nullif(count(*), 0), 1) AS share, coalesce(sum(k), 0) AS rows FROM (SELECT count(*) AS k FROM (SELECT DISTINCT * FROM {source}) GROUP BY {names})", tested=True)
    for key in info.get("almost_keys") or []:
        add("key", [(t, c) for c in key["columns"]], f"{' + '.join(key['columns'])} is almost a key of {t}: it stands once in {percent(key['share'])} of the rows", key["share"], key["rows"], 1.2,
            sql=f"SELECT coalesce(sum(k) FILTER (WHERE k = 1), 0) / sum(k) AS share, sum(k) AS rows FROM (SELECT count(*) AS k FROM {source} GROUP BY {', '.join(map(quote, key['columns']))})", tested=True)
    for name, c in columns.items():
        filled = n * (1 - (c.get("nulls") or 0))
        never = "never" if not profile.get("anonymized") else f"never, or in fewer than {profile['least']} rows,"
        times, numbers, seq = c.get("times") or {}, c.get("numbers") or {}, c.get("sequence") or {}
        value = read_sql(name, c)
        week, hour = times.get("weekday") or [], times.get("hour") or []
        if filled >= 21 * profile['least'] and 0 < sum(s == 0 for s in week) < 6:
            days = [i for i, s in enumerate(week) if s == 0]
            add("weekday", [(t, name)], f"{name} is {never} on {' or '.join(DAYS[i] for i in days)}", 1.0, n, 1.5,
                sql=share_sql(source, f"{value} IS NOT NULL", f"isodow({value}) NOT IN ({', '.join(str(i + 1) for i in days)})"), tested=True)
        if filled >= 72 * profile['least'] and 0 < sum(s == 0 for s in hour) < 23:
            busy = [i for i, s in enumerate(hour) if s]
            text = f"only between {busy[0]}:00 and {busy[-1]}:59" if len(busy) == busy[-1] - busy[0] + 1 else "only at the hours " + ", ".join(map(str, busy))
            add("hour", [(t, name)], f"{name} lies {text}" + (f" (other hours: fewer than {profile['least']} rows each)" if profile.get("anonymized") else ""), 1.0, n, 1.4,
                sql=share_sql(source, f"{value} IS NOT NULL", f"hour({value}) IN ({', '.join(map(str, busy))})"), tested=True)
        if (c.get("distinct") or 0) > 20:
            big = [(v, s) for v, s in numbers.get("spikes") or [] if s >= .02][:5]
            if big:
                add("spike", [(t, name)], f"{name} stands out at " + ", ".join(f"{number(v)} ({percent(s)} of the rows)" for v, s in big), big[0][1], n, .5 + big[0][1],
                    sql=f"SELECT avg(CASE WHEN {value} = {literal(big[0][0])} THEN 1.0 ELSE 0 END) AS share, count(*) AS rows FROM {source}", tested=True)
        for v, k in numbers.get("endings") or []:
            digits = numbers.get("decimals") or 2
            add("ending", [(t, name)], f"{percent(k)} of {name} end with {f'{v:.{digits}f}'[1:]}", k, n, .9 + k,
                sql=f"SELECT avg(CASE WHEN round(abs({value}) % 1, {digits}) = {v} THEN 1.0 ELSE 0 END) AS share, count(*) AS rows FROM {source}", tested=True)
        peaks = times.get("peaks") or []
        if peaks:
            day, k = peaks[0]
            more = f" and {len(peaks) - 5} more" if len(peaks) > 5 else ""
            add("peak day", [(t, name)], f"single days stand far above the weeks around them by {name}: " + ", ".join(f"{d[:10]} ({percent(s_)} of the rows)" for d, s_ in peaks[:5]) + more, k, n, 1.6,
                sql=f"SELECT avg(CASE WHEN {value}::DATE = DATE '{day[:10]}' THEN 1.0 ELSE 0 END) AS share, count(*) AS rows FROM {source}", tested=True)
        if seq.get("restarts_per"):
            add("sequence", [(t, name), *((t, p) for p in seq["restarts_per"])], f"{name} counts 1, 2, 3 … and starts again for each {' + '.join(seq['restarts_per'])}" + (f", at {number(seq['starts_at'])}" if seq.get("starts_at") is not None else ""), None, n, 1.6)
        elif seq.get("grows_with_row"):
            add("sequence", [(t, name)], f"{name} grows from row to row" + (f", {percent(seq['gaps'])} of the numbers are left out" if seq.get("gaps") else ""), None, n, .8)


def read(column, name, written):
    return read_sql(name, column).replace(quote(name), written) if column.get("read_as") else written


def endless(column):
    return bool((column.get("numbers") or {}).get("not_finite") or (column.get("times") or {}).get("infinite"))


class Place:
    """How the columns of one table, or of a child joined to its parent, are written in words and in SQL."""

    def __init__(self, profile, source, column, hidden=(), sql_name=None):
        self.source, self.hidden, self.profile = source, hidden, profile
        self.pair = column                                    # what stands in a rule -> (table, column)
        self.raw = sql_name or (lambda c: quote(self.pair(c)[1]))
        self.joined = sql_name is not None

    def info(self, c):
        return self.profile["tables"][self.pair(c)[0]]["columns"][self.pair(c)[1]]

    def sql(self, c):
        """The column as what it is: a number or date that is stored as text is read first."""
        return read(self.info(c), self.pair(c)[1], self.raw(c))

    def equals(self, c, place):
        value = self.value(c, place)
        return f"{self.raw(c) if value.startswith("'" + self.pair(c)[1].replace("'", "''") + "_") else self.sql(c)} = {value}"

    def filled(self, *names):
        """Rows a rule speaks about: neither null, nor NaN or infinite."""
        return " AND ".join(f"{self.sql(c)} IS NOT NULL" + f" AND isfinite({self.sql(c)})" * endless(self.info(c)) for c in names)

    def known(self, *names):
        return all(self.pair(c)[1] in self.profile["tables"].get(self.pair(c)[0], {"columns": ()})["columns"] for c in names)

    def text(self, c):
        return ".".join(self.pair(c)) if self.joined else c

    def word(self, c, place):
        return say_place(self.pair(c)[1], self.info(c), place)

    def value(self, c, place):
        """The value as SQL. For a table with hidden values it is the name that stands for it."""
        column, name = self.info(c), self.pair(c)[1]
        if ".".join(self.pair(c)) in self.hidden:
            column = {"type": column["type"]}
        return literal(place_name(name, column, place))

    def terms(self, equals):
        """[["goods"], ["-", "discount"]] -> ("goods - discount", '"goods" - "discount"')"""
        words, sql = "", ""
        for i, term in enumerate(equals):
            minus = term[0] == "-"
            parts = [t for t in term[minus:] if t != "*"]
            lead = f" {'-' if minus else '+'} " if i else "-" * minus
            words += lead + " * ".join(number(p) if isinstance(p, (int, float)) else self.text(p) for p in parts)
            sql += lead + " * ".join(literal(p) if isinstance(p, (int, float)) else self.sql(p) + "::INT" * (self.info(p).get("type") == "BOOLEAN") for p in parts)
        return words, sql

    def target(self, x):
        """What a rule says a column is: (words, condition in SQL, place or None)."""
        is_, place = x.get("is"), x.get("place")
        if isinstance(is_, dict):
            place = is_.get("place")
        if place is not None:
            return self.word(x["column"], place), self.equals(x["column"], place), place
        return literal(is_) if isinstance(is_, str) else number(is_), f"{self.sql(x['column'])} = {literal(is_)}", None


def names_in(equals):
    return [p for term in equals for p in term if not isinstance(p, (int, float)) and p not in ("*", "-")]


def unique(names):
    return [n for i, n in enumerate(names) if n not in names[:i]]


def rule_facts(w, here, profile, add):
    """The parts of `within`, and of `joined` between two tables."""
    text, sql, word = here.text, here.sql, here.word

    def put(sort, names, *args, needs=(), like=None, **more):
        if like:
            more["like"] = tuple(".".join(here.pair(c)) for c in like)
        add(sort, [here.pair(c) for c in names], *args, needs=[(*here.pair(c), p) for c, p in needs], **more)

    filled, equals = here.filled, here.equals

    def why_not(x):
        """Where the exceptions of a rule stand."""
        e = x.get("exceptions")
        if not e or not here.known(*(k["column"] for k in e["when"])):
            return []
        where = " and ".join(f"{text(k['column'])} is {word(k['column'], k['at'])}" if "at" in k else f"{text(k['column'])} {k['op']} {number(k['value'])}" for k in e["when"])
        of_all = "nearly all exceptions" if e.get("rest_few") or e.get("of_all") is None else "all exceptions" if e["of_all"] >= 1 else f"{percent(e['of_all'])} of the exceptions"
        return [f"{of_all} stand where {where}: there the rule fails in {percent(e['share'])} of {number(e['rows'])} rows"]

    for x, when in [(x, None) for x in w.get("sums") or []] + [(x, x["when"]) for x in w.get("sums_when") or []]:
        names = unique([x["column"], *names_in(x["equals"])])
        if here.known(*names, *([when] if when else [])):
            words, formula = here.terms(x["equals"])
            tolerance = x.get("tolerance") or 0
            near = f" (up to {number(tolerance)} apart)" if tolerance else ""
            condition = f" when {text(when)} is {word(when, x['at'])}" if when else ""
            only = f" AND {equals(when, x['at'])}" if when else ""
            put("sum", names + ([when] if when else []), f"{text(x['column'])} = {words}{near}{condition}", x["share"], x["rows"], 2.9 + x["share"], why_not(x), needs=[(when, x["at"])] if when else (),
                sql=share_sql(here.source, filled(*names) + only, f"abs({sql(x['column'])} - ({formula})) <= {tolerance + 1e-9}"), tested=True)
    for x in w.get("running") or []:
        names = [x["column"], x["adds"], *x["per"], *x["by"]]
        if here.known(*names):
            window = f"({'PARTITION BY ' + ', '.join(map(sql, x['per'])) if x['per'] else ''} ORDER BY {', '.join(map(sql, x['by']))}"
            per = f" per {' + '.join(x['per'])}" if x["per"] else ""
            if x.get("starts_at_zero") is False:
                what = f"{x['column']} is the balance before plus {x['adds']}{per}, in the order of {', '.join(x['by'])}; the first row starts from an opening balance"
                query = share_sql(f"(SELECT *, lag({sql(x['column'])}) OVER {window}) + {sql(x['adds'])} AS total_ FROM (SELECT DISTINCT * FROM {here.source}))", "total_ IS NOT NULL", f"abs(total_ - {sql(x['column'])}) < 0.011")
            else:
                what = f"{x['column']} is the running total of {x['adds']}{per}, in the order of {', '.join(x['by'])}"
                query = share_sql(f"(SELECT *, sum({sql(x['adds'])}) OVER {window} ROWS UNBOUNDED PRECEDING) AS total_ FROM (SELECT DISTINCT * FROM {here.source}))", filled(x["column"], *x["per"]), f"abs(total_ - {sql(x['column'])}) < 0.011")
            put("running total", names, what, x["share"], x["rows"], 2.8 + x["share"], sql=query, tested=True)
    for x in (w.get("order") or []) + (w.get("order_when") or []):
        when = x.get("when")
        if here.known(x["first"], x["then"], *([when] if when else [])):
            a, b, op = x["first"], x["then"], x.get("op") or "<="
            details = []
            if x.get("gap_seconds"):
                details = [f"from {text(a)} to {text(b)}: {spread_words(x['gap_seconds'], duration, x['rows'])}", *gap_words(x.get("gap_by"), here.pair, profile)]
            elif x.get("ratio"):
                details = [f"{text(a)} / {text(b)}: {spread_words(x['ratio'], rows=x['rows'])}"]
            cast = "::DATE" if x.get("grain") == "day" else ""
            condition = f" when {text(when)} is {word(when, x['at'])}" + (f" (in the other rows {percent(x['else'])})" if x.get("else") is not None else "") if when else ""
            only = f" AND {equals(when, x['at'])}" if when else ""
            put("order", [a, b] + ([when] if when else []), f"{text(a)} {op} {text(b)}" + (" (by day)" if cast else "") + condition, x["share"], x["rows"], 1.8 + x["share"] + .5 * bool(when) - .9 * bool(x.get("ratio")), details, needs=[(when, x["at"])] if when else (),
                sql=share_sql(here.source, filled(a, b) + only, f"{sql(a)}{cast} {op} {sql(b)}{cast}"), tested=True)
    for x in w.get("follows") or []:
        a, b = x["column"], x["follows"]
        if here.known(a, b):
            put("order", [a, b], f"sorted by {text(a)}, {text(b)} never goes back", x["share"], x["rows"], 1.3 + x["share"],
                sql=share_sql(f"(SELECT {sql(b)} AS now_, lag({sql(b)}) OVER (ORDER BY {sql(a)}) AS before_ FROM {here.source} WHERE {filled(a, b)})", "before_ IS NOT NULL", "before_ <= now_"), tested=True)
    for x in w.get("durations") or []:
        c, a, b = x["column"], x["first"], x["then"]
        if here.known(c, a, b):
            span = f"(epoch({sql(b)}) - epoch({sql(a)})) / {({'second': 1, 'minute': 60, 'hour': 3600, 'day': 86400}[x['unit']])}"
            span = {"round": f"floor({span} + 0.5)", "floor": f"floor({span})", "exact": span, "calendar": f"date_diff('day', {sql(a)}::DATE, {sql(b)}::DATE)"}[x["way"]]
            put("sum", [c, a, b], f"{text(c)} = {text(b)} - {text(a)} in {x['unit']}s" + {"round": ", rounded", "floor": ", cut off", "calendar": ", counted by date", "exact": ""}[x["way"]], x["share"], x["rows"], 2.7 + x["share"],
                sql=share_sql(here.source, filled(c, a, b), f"abs({span} - {sql(c)}) <= {.0051 if x['way'] == 'exact' else 1e-6}"), tested=True)
    for x in w.get("same") or []:
        a, b = x["from"], x["to"]
        if here.known(a, b):
            pairs = [f"{word(a, i)} -> {word(b, j)}" for i, j in x.get("map") or []]
            both = f", and one {b} has one {a}" if x.get("both_ways") else ""
            put("same", [a, b], f"{text(a)} decides {text(b)}: one {text(b)} for each {text(a)}{both}", x["share"], x["rows"], 1.9 + x["share"], ([", ".join(pairs)] if pairs else []) + why_not(x),
                sql=f"SELECT sum(top) / sum(k) AS share, sum(k) AS rows FROM (SELECT max(k) AS top, sum(k) AS k FROM (SELECT {sql(a)} AS a_, {sql(b)} AS b_, count(*) AS k FROM {here.source} WHERE {filled(a, b)} GROUP BY 1, 2) GROUP BY a_)", tested=True)
    for x in w.get("null_when") or []:
        c, when = x["column"], x["when"]
        if here.known(c, when) and x.get("at") is not None:
            other = x.get("else")
            only = other is not None and other <= 0
            rest = ", and only then" if only else f" (in all other rows {percent(other)} are null)" if other is not None else ""
            put("null when", [c, when], f"{text(c)} is null when {text(when)} is {word(when, x['at'])}{rest}", x["share"], x["rows"], 2.2 + x["share"] - (other or 0), needs=[(when, x["at"])], like=(x["like"], when) if x.get("like") else None,
                sql=share_sql(here.source, equals(when, x["at"]), f"{here.raw(c)} IS NULL"), tested=True, says=("null", word(when, x["at"])))
    for x in w.get("null_shares") or []:
        c, when = x["column"], x["when"]
        if here.known(c, when) and x.get("shares"):
            put("nulls by category", [c, when], f"whether {text(c)} is null depends on {text(when)}", None, sum(k for _, _, k, *_ in x["shares"]), .9 + (x.get("strength") or 0),
                ["null: " + ", ".join(f"{word(when, i)} {percent(s)} of {number(k)}" for i, s, k, *_ in x["shares"]), *few_words(x)], like=(x["like"], when) if x.get("like") else None, needs=[(when, i) for i, *_ in x["shares"] if i is not None],
                sql=f"SELECT {sql(when)}, avg(CASE WHEN {here.raw(c)} IS NULL THEN 1.0 ELSE 0 END) AS nulls, count(*) AS rows FROM {here.source} GROUP BY 1 ORDER BY 3 DESC")
    for x in w.get("rules") or []:
        c, when = x["column"], x["when"]
        if here.known(c, when) and x.get("at") is not None:
            value, holds, place = here.target(x)
            put("rule", [c, when], f"{text(c)} is {value} when {text(when)} is {word(when, x['at'])}", x["share"], x["rows"], 2.2 + x["share"], why_not(x), needs=[(when, x["at"])] + ([(c, place)] if place is not None else []),
                sql=share_sql(here.source, f"{equals(when, x['at'])} AND {filled(c)}", holds), tested=True, says=(value, word(when, x["at"])))
    for x in w.get("limits") or []:
        c, when = x["column"], x["when"]
        if here.known(c, when):
            value, holds, place = here.target(x)
            side = f"{text(when)} {x['op']} {number(x['value'])}"
            much = "is never" if not x["share"] else "is almost never" if x["share"] < .1 else "is"
            said = f"{text(c)} {much} {value} when {side}"
            put("limit", [c, when], f"{said}; on the other side it is {value} in {percent(x.get('else'))} of {number(x.get('rows_else'))} rows", x["share"], x["rows"], 2.4 + abs(x["share"] - (x.get("else") or 0)), why_not(x), needs=[(c, place)] if place is not None else (),
                sql=share_sql(here.source, f"{sql(when)} {x['op']} {literal(x['value'])} AND {filled(c, when)}", holds), tested=True, says=(value, None))
    for x in w.get("nulls_together") or []:
        if here.known(*x["columns"]):
            put("nulls together", x["columns"], f"{' and '.join(map(text, x['columns']))} are null together", x["share"], x["rows"], 1.6 + x["share"],
                sql=share_sql(here.source, " OR ".join(f"{here.raw(c)} IS NULL" for c in x["columns"]), " AND ".join(f"{here.raw(c)} IS NULL" for c in x["columns"])), tested=True)
    for x in w.get("groups") or []:
        if here.known(*x["columns"]):
            put("one thing", x["columns"], f"{', '.join(map(text, x['columns']))} describe the same {x.get('kind') or 'thing'}: they agree", x["share"], x["rows"], .7 + x["share"], sql=(query := mail_holds_name(x["columns"], here)), tested=query is not None)
    for x in w.get("categories_numbers") or []:
        a, b, groups = x["category"], x["number"], x.get("groups") or []
        if here.known(a, b) and groups:
            constant = all(g["quantiles"][0][1] == g["quantiles"][-1][1] for g in groups)
            said = f"{text(b)} follows from {text(a)}: one value for each" if constant else f"{text(b)} depends on {text(a)}: it explains {percent(min(x['strength'], 1))} of the spread (by ranks)"
            put("number by category", [b, a], said, None, sum(g["rows"] for g in groups), 3.2 if constant else .4 + x["strength"], [f"{word(a, g['at'])}, {number(g['rows'])} rows: {spread_words(g, rows=g['rows'])}" for g in groups] + few_words(x), like=(x["like"], a) if x.get("like") else None,
                needs=[(a, g["at"]) for g in groups], sql=f"SELECT {sql(a)}, count(*) AS rows, median({sql(b)}) AS median, min({sql(b)}) AS low, max({sql(b)}) AS high FROM {here.source} GROUP BY 1 ORDER BY 2 DESC")
    for x in w.get("categories_times") or []:
        a, b, groups = x["category"], x["time"], x.get("groups") or []
        if here.known(a, b) and groups:
            details, in_season = [], any(max(g.get("month") or [0]) > .15 for g in groups)          # all groups or none, so that they can be compared
            for g in groups:
                parts = []
                if g.get("hour"):
                    busy = [i for i, s in enumerate(g["hour"]) if s]
                    top = max(range(24), key=lambda i: g["hour"][i])
                    parts.append(f"hours {busy[0]} to {busy[-1]}, most at {top} ({percent(g['hour'][top])})" if busy else "no hour with enough rows")
                if g.get("weekday"):
                    parts.append(", ".join(f"{d[:3]} {percent(s)}" for d, s in zip(DAYS, g["weekday"])))
                if g.get("month") and in_season:
                    parts.append("months " + ", ".join(f"{m}: {percent(s)}" for m, s in enumerate(g["month"], 1)))
                details.append(f"{word(a, g['at'])}, {number(g['rows'])} rows: " + "; ".join(parts))
            put("time by category", [b, a], f"hour, weekday or month of {text(b)} depend on {text(a)} (strength {x.get('strength') or 0:.2f} of 1)", None, sum(g["rows"] for g in groups), .8 + (x.get("strength") or 0), details + few_words(x),
                needs=[(a, g["at"]) for g in groups], sql=f"SELECT {sql(a)}, hour({sql(b)}) AS hour, isodow({sql(b)}) AS weekday, count(*) AS rows FROM {here.source} GROUP BY 1, 2, 3 ORDER BY 4 DESC" if here.info(b).get("type") != "DATE" else None)
    for x in w.get("categories_categories") or []:
        if here.known(x["a"], x["b"]) and x.get("cells"):
            two_categories(x, here, profile, put)
    ranks = w.get("rank_correlation") or {}
    names = ranks.get("columns") or []

    def together(a, b, r, rows, more="", like=None):
        size = "very strong" if abs(r) >= .9 else "strong" if abs(r) >= .6 else "clear" if abs(r) >= .3 else "weak"
        ra, rb = (f"rank() OVER (ORDER BY {sql(c)}) + (count(*) OVER (PARTITION BY {sql(c)}) - 1) / 2.0" for c in (a, b))
        put("correlation", [a, b], f"{text(a)} and {text(b)} {'rise together' if r > 0 else 'go in opposite directions'}: rank correlation {r:.2f}, {size}{more}", None, rows, abs(r), like=like,
            sql=f"SELECT corr(ra, rb) AS correlation, count(*) AS rows FROM (SELECT {ra} AS ra, {rb} AS rb FROM {here.source} WHERE {filled(a, b)})")

    first = {}                                                # the columns of a block go together for one cause: one sentence for all of them
    for x in ranks.get("blocks") or []:
        if here.known(*x["columns"]):
            first |= dict.fromkeys(x["columns"], x["columns"][0])
            put("correlation", x["columns"], f"{len(x['columns'])} columns all go together: {', '.join(map(text, x['columns'][:12]))}" + (f" and {len(x['columns']) - 12} more" if len(x["columns"]) > 12 else "")
                + f"; rank correlation of two of them mostly {x['low']:.2f} to {x['high']:.2f}, median {x['median']:.2f}", None, ranks.get("rows"), .5 + abs(x["median"]))
    for x in ranks.get("further") or []:
        if here.known(x["column"], x["with"]) and abs(x["r"]) >= .1 and first.get(x["column"], 0) != first.get(x["with"], 1):
            together(x["column"], x["with"], x["r"], x["rows"], f"; {text(x['with'])} is the strongest partner of {text(x['column'])}, its others are not listed")
    for i, a in enumerate(names):
        for j in range(i + 1, len(names)):
            b, r = names[j], ranks["matrix"][i][j]
            if r is not None and abs(r) >= .1 and here.known(a, b):
                pair = first.get(a, a), first.get(b, b)
                if pair[0] != pair[1]:
                    together(a, b, r, ranks.get("rows"), like=pair if pair != (a, b) else None)
    for x in w.get("bands") or []:
        by, c = x["by"], x["column"]
        used = [by["first"], by["then"]] if isinstance(by, dict) else [by]
        if here.known(c, *used):
            of = f"days from {text(by['first'])} to {text(by['then'])}" if isinstance(by, dict) else text(by)
            value = f"date_diff('day', {sql(by['first'])}, {sql(by['then'])})" if isinstance(by, dict) else sql(by)
            shown, holds, place = here.target(x) if x["measure"] == "share" else (None, None, None)
            side = lambda g: f"below {number(g['below'])}" if g["from"] is None else f"from {number(g['from'])} on" if g["below"] is None else f"{number(g['from'])} to below {number(g['below'])}"
            says = ", ".join(f"{percent(g['share']) if shown is not None else number(g['median'])} {side(g)}" for g in x["groups"])
            what = f"the share of {shown} in {text(c)}" if shown is not None else f"the median of {text(c)}"
            cuts = " ".join(f"WHEN {value} < {g['below']} THEN {i}" for i, g in enumerate(x["groups"]) if g["below"] is not None)
            put("band", [c, *used], f"{what} changes with {of}: {says}", None, sum(g["rows"] for g in x["groups"]), 1.6 + x["strength"], ["rows: " + ", ".join(number(g["rows"]) for g in x["groups"])], needs=[(c, place)] if place is not None else (),
                sql=f"SELECT CASE {cuts} ELSE {len(x['groups']) - 1} END AS band, {f'avg(CASE WHEN {holds} THEN 1.0 ELSE 0 END)' if shown is not None else f'median({sql(c)})'} AS figure, count(*) AS rows "
                    f"FROM {here.source} WHERE {filled(c, *used)} GROUP BY 1 ORDER BY 1")
    for x in w.get("depends") or []:
        if here.known(x["column"], x["on"]):
            put("depends", [x["column"], x["on"]], f"{text(x['column'])} depends on {text(x['on'])}, whose values are not shown (strength {x['strength']:.2f} of 1)", None, x["rows"], .6 + x["strength"])
    for x in w.get("always") or []:
        c = x["column"]
        if here.known(c):
            put("always", [c], f"{text(c)} is always {word(c, x['place'])} for the rows that point there", x["share"], x["rows"], 2.0 + x["share"], needs=[(c, x["place"])], sql=share_sql(here.source, filled(c), equals(c, x["place"])), tested=True)


def mail_holds_name(names, here):
    """The first part of the mail holds all words of the name. The rule counts for its weakest name."""
    mail = names[-1]
    if here.joined or here.info(mail).get("kind") != "mail":
        return None
    local = f"split_part(strip_accents(lower({here.sql(mail)})), '@', 1)"
    parts = []
    for c in names[:-1]:
        words = f"list_filter(string_split_regex(strip_accents(lower({here.sql(c)})), '[^\\p{{L}}]+'), lambda w: length(w) > 1)"
        parts.append(share_sql(here.source, f"{here.sql(mail)} IS NOT NULL AND len({words}) > 0", f"len(list_filter({words}, lambda w: contains({local}, w))) = len({words})"))
    return f"SELECT share, rows FROM ({' UNION ALL '.join(parts)}) ORDER BY share LIMIT 1"


def two_categories(x, here, profile, put):
    a, b, least = x["a"], x["b"], profile["least"]
    text, word = here.text, here.word
    n = sum(c[3] for c in x["cells"]) / max(sum(c[2] for c in x["cells"]), 1e-9)
    sql = f"SELECT {here.sql(a)}, {here.sql(b)}, count(*) AS rows FROM {here.source} GROUP BY 1, 2 ORDER BY 3 DESC"
    by_a, by_b, cell = {}, {}, {}
    for i, j, share, rows, *_ in x["cells"]:
        by_a.setdefault(i, []).append((share, j))
        by_b.setdefault(j, []).append((share, i))
        cell[i, j] = rows
    details = []
    for i, parts in by_a.items():
        total = sum(s for s, _ in parts)
        details.append(f"{text(a)} is {word(a, i)}: {text(b)} is " + ", ".join(f"{word(b, j)} {percent(s / total)}" for s, j in sorted(parts, key=lambda p: -p[0])))
    put("two categories", [a, b], f"{text(a)} and {text(b)} depend on each other (strength {x['strength']:.2f} of 1)", None, sum(c[3] for c in x["cells"]), .5 + x["strength"], details + few_words(x), sql=sql,
        needs=[(a, i) for i in by_a if i is not None] + [(b, j) for j in by_b if j is not None])
    # What follows from the cells: always and never. In a joined table the share of a value is that of its cells.
    size = lambda groups, i: sum(s for s, _ in groups.get(i, ()))
    for one, two, groups, other in ((a, b, by_a, by_b), (b, a, by_b, by_a)):
        listed = shares_of(here.info(one)) if not here.joined and not here.info(two).get("nulls") else []
        for i, parts in groups.items():
            if i is None:
                continue
            total = max(size(groups, i), listed[i] if i < len(listed) else 0)
            share, j = max(parts, key=lambda p: p[0])
            if j is not None and share / total >= .98 and size(other, j) < .9:
                always = min(share / total, 1)
                rows = cell[(i, j) if groups is by_a else (j, i)]
                put("always", [two, one], f"when {text(one)} is {word(one, i)}, {text(two)} is {'always' if always >= .9995 else 'nearly always'} {word(two, j)}", round(always, 4), rows, 2.1 + always, sql=sql, needs=[(one, i), (two, j)], says=(word(two, j), word(one, i)))
            elif groups is by_a:
                seen = {p for _, p in parts}
                never = [k for k in other if k is not None and k not in seen and size(other, k) * total * n >= 5 * least]
                if never:
                    chance = min(size(other, k) * total * n for k in never)
                    rare = "never" if not profile.get("anonymized") else f"never (or in fewer than {least} rows)"
                    put("never together", [one, two], f"when {text(one)} is {word(one, i)}, {text(two)} is {rare} " + " or ".join(word(two, k) for k in never)
                        + f"; chance alone would give {number(float(f'{chance:.2g}'))} rows or more", None, round(total * n), 2.0, sql=sql, needs=[(one, i)] + [(two, k) for k in never])


def relation_facts(b, source, profile, add, hidden):
    (child, *keys), (parent, *targets) = b["from"], b["to"]
    a, p = source(child), source(parent)
    names = [(child, k) for k in keys] + [(parent, k) for k in targets]
    same = "lower(c.{}::VARCHAR) = lower(p.{}::VARCHAR)" if b.get("ignore_case") else "c.{} = p.{}"
    join = " AND ".join(same.format(quote(x), quote(y)) for x, y in zip(keys, targets))
    parents = f"(SELECT DISTINCT {', '.join(map(quote, targets))}, true AS hit_ FROM {p}) p"
    own = lambda t, c, letter: read(profile["tables"][t]["columns"][c], c, f"{letter}{quote(c)}")
    fault = f"{percent(b['orphans'])} point to a row that is not there" if b.get("orphans") else "none points to nothing"
    details = []
    per = b.get("per_parent")
    if per:
        some = f"{percent(per['none'])} of the {parent} have no row in {child}; the others have" if per.get("none") else f"each row of {parent} has rows in {child}:"
        details.append(f"rows of {child} per row of {parent}: {some} {spread_words(per, rows=per['parents'])}")
        for x in per.get("by") or []:
            c = profile["tables"][parent]["columns"].get(x["category"])
            if c and x.get("strength", 1) >= .05:
                groups = sorted(x["groups"], key=lambda g: -g["rows"])
                details.append(f"by {parent}.{x['category']}: " + ", ".join(f"{say_place(x['category'], c, g['at'])} {number(g['mean'])} on average" + (f" ({percent(g['none'])} have none)" if g["none"] else "") for g in groups[:12])
                               + (f", {len(groups) - 12} more" if len(groups) > 12 else "") + (f", {FEW}" if x.get("rest_few") else ""))
        for x in per.get("only_when") or []:
            details.append(f"{percent(x['share'])} of the {parent} rows where {x['filled']} is filled have some, {percent(x['else'])} of those where it is null")
    add("relation", names, f"{child}.{' + '.join(keys)} points to {parent}.{' + '.join(targets)}: {percent(b['found'])} found, {fault}, {percent(b.get('nulls') or 0)} null" + (" (compared in lower case)" if b.get("ignore_case") else ""), b["found"], profile["tables"][child]["rows"], 2.7, details,
        sql=f"SELECT count(hit_) / nullif(count(*), 0) AS share, count(*) AS rows FROM {a} c LEFT JOIN {parents} ON {join}", tested=True)
    one = f"(SELECT * FROM {p} QUALIFY row_number() OVER (PARTITION BY {', '.join(map(quote, targets))}) = 1) p"
    for x in b.get("values_agree") or []:
        add("values agree", [(child, x["from"]), (parent, x["to"])], f"{child}.{x['from']} is the {x['to']} of its {parent} row", x["share"], x["rows"], 1.9 + x["share"],
            sql=share_sql(f"{a} c JOIN {one} ON {join}", f"trim(c.{quote(x['from'])}::VARCHAR) <> '' AND trim(p.{quote(x['to'])}::VARCHAR) <> ''", f"c.{quote(x['from'])} = p.{quote(x['to'])}"), tested=True)
    x = b.get("time_order")
    if x:
        cast = "::DATE" if x.get("grain") == "day" else ""
        gap = [f"time between: {spread_words(x['gap_seconds'], duration, x['rows'])}"] if x.get("gap_seconds") else []
        gap += gap_words(x.get("gap_by"), tuple, profile)
        add("order", [(parent, x["parent"]), (child, x["child"])], f"{parent}.{x['parent']} <= {child}.{x['child']}" + (" (by day)" if cast else ""), x["share"], x["rows"], 1.7 + x["share"], gap,
            sql=share_sql(f"{a} c JOIN {one} ON {join}", f"{own(child, x['child'], 'c.')} IS NOT NULL AND {own(parent, x['parent'], 'p.')} IS NOT NULL", f"{own(parent, x['parent'], 'p.')}{cast} <= {own(child, x['child'], 'c.')}{cast}"), tested=True)
    for x in b.get("sums_when") or []:
        c = profile["tables"][parent]["columns"][x["when"]]
        what = f"{parent}.{x['parent']} is the sum of {child}.{x['child']} over its rows" if x["parent"] else f"the {child}.{x['child']} of one {parent} row add up to 0"
        v = literal(place_name(x["when"], {"type": c["type"]} if f"{parent}.{x['when']}" in hidden else c, x["at"]))
        kids = f"(SELECT {', '.join(map(quote, keys))}, sum({own(child, x['child'], '')}) AS s_ FROM {a} GROUP BY ALL) c"
        add("sum", [(child, x["child"]), *([(parent, x["parent"])] if x["parent"] else []), (parent, x["when"]), *names], f"{what} when {parent}.{x['when']} is {say_place(x['when'], c, x['at'])}", x["share"], x["rows"], 2.8 + x["share"],
            needs=[(parent, x["when"], x["at"])], sql=share_sql(f"{one} JOIN {kids} ON {join}", f"p.{quote(x['when'])} = {v}", f"abs({own(parent, x['parent'], 'p.') if x['parent'] else '0'} - s_) < 0.011"), tested=True)
    for x in b.get("sums") or []:
        count = x.get("how") == "count" or not x.get("child")
        what = f"the number of its {child} rows" if count else f"the sum of {child}.{x['child']} over its rows"
        value = "count(*)" if count else f"sum({own(child, x['child'], '')})"
        kids = f"(SELECT {', '.join(map(quote, keys))}, {value} AS s_ FROM {a} GROUP BY ALL) c"
        add("sum", [(parent, x["parent"]), *([] if count else [(child, x["child"])]), *names], f"{parent}.{x['parent']} is {what}", x["share"], x["rows"], 2.9 + x["share"],
            sql=share_sql(f"{one} JOIN {kids} ON {join}", f"{own(parent, x['parent'], 'p.')} IS NOT NULL", f"abs({own(parent, x['parent'], 'p.')} - s_) < 0.011"), tested=True)
    if b.get("joined"):
        side = lambda c: f"{'c' if c[0] == child else 'p'}.{quote(c[1])}"
        rule_facts(b["joined"], Place(profile, f"{a} c JOIN {one} ON {join}", tuple, hidden, side), profile, add)


def gap_words(by, pair, profile):
    """The time between two moments, one line for each category."""
    if not by:
        return []
    names = [pair(c) for c in by["categories"]]
    column = lambda t, c: profile["tables"][t]["columns"][c]
    return ["it depends on " + " and ".join(c for _, c in names)] + [
        " and ".join(f"{c} {say_place(c, column(t, c), at)}" for (t, c), at in zip(names, g["at"])) + f", {number(g['rows'])} rows: {spread_words(g, duration, g['rows'])}" for g in by["groups"]] + few_words(by)


def case_facts(x, source, profile, add, hidden):
    """One sentence with else: the first case that fits decides."""
    t, name = x["column"]
    used = [tuple(k["column"]) for e in x["cases"] for k in e["when"]] + [tuple(f) for e in x["cases"] for term in e.get("equals") or [] for f in term if isinstance(f, (list, tuple))]
    by = (x.get("rest") or {}).get("by")
    others = [p for p in dict.fromkeys(p for p, _ in used) if p != t]
    links = {p: max((b for b in profile["between"] if b["from"][0] == t and b["to"][0] == p), key=lambda b: b["found"], default=None) for p in others}
    if None in links.values():
        return
    letter = {t: "c"} | {p: f"p{i}" for i, p in enumerate(others)}
    sql_name = lambda c: f"{letter[c[0]]}.{quote(c[1])}"
    here = Place(profile, None, tuple, hidden, sql_name)
    say = lambda c: c[1] if c[0] == t else ".".join(c)
    joined = f"{source(t)} c"
    for p, b in links.items():
        keys = ", ".join(map(quote, b["to"][1:]))
        joined += f" LEFT JOIN (SELECT * FROM {source(p)} QUALIFY row_number() OVER (PARTITION BY {keys}) = 1) {letter[p]} ON " + " AND ".join(f"c.{quote(k)} = {letter[p]}.{quote(q)}" for k, q in zip(b["from"][1:], b["to"][1:]))

    def outcome(e):
        if e.get("equals"):
            _, sql = here.terms(e["equals"])
            words = " + ".join(" * ".join(number(f) if isinstance(f, (int, float)) else say(f) for f in term if f != "*") for term in e["equals"])
            return words, f"abs({here.sql(tuple(x['column']))} - ({sql})) <= {(e.get('tolerance') or 0) + 1e-9}"
        return here.target({**e, "column": tuple(x["column"])})[:2]

    words, whens, needs = [], [], []
    for i, e in enumerate(x["cases"]):
        parts, sql = [], []
        for k in e["when"]:
            c = tuple(k["column"])
            if "at" in k:
                parts.append(f"{say(c)} is {here.word(c, k['at'])}")
                sql.append(here.equals(c, k["at"]))
                needs.append((*c, k["at"]))
            else:
                parts.append(f"{say(c)} {k['op']} {number(k['value'])}")
                sql.append(f"{here.sql(c)} {k['op']} {literal(k['value'])}")
        value, holds = outcome(e)
        if e.get("place") is not None:
            needs.append((t, name, e["place"]))
        words.append(f"{'else ' if i else ''}{value}" + (f" when {' and '.join(parts)}" if parts else ""))
        whens.append(f"WHEN {' AND '.join(sql) or 'true'} THEN {holds}")
    rows = sum(e["rows"] for e in x["cases"])
    share = sum(e["share"] * e["rows"] for e in x["cases"]) / rows
    rows = min(rows, x["rows"])                             # rounded one by one
    rest = x.get("rest")
    details = ["the first case that fits decides; rows: " + ", ".join(number(e["rows"]) for e in x["cases"])] if len(x["cases"]) > 1 else []
    if rest:
        details.append(f"in the other {number(rest['rows'])} rows it is " + ", ".join(f"{outcome(s)[0]} in {percent(s['share'])}" for s in rest["shares"][:12]))
    if x.get("rest_few"):
        details.append(FEW + " hold something else")
    if by:
        c = tuple(by["category"])
        details += [f"other rows, {say(c)} {here.word(c, g['at'])}, {number(g['rows'])} rows: {spread_words(g, rows=g['rows'])}" for g in by["groups"]]
    add("cases", [(t, name), *dict.fromkeys(used), *([tuple(by["category"])] if by and tuple(by["category"]) not in used else [])], f"{name} is " + "; ".join(words), 1 if min(e["share"] for e in x["cases"]) == 1 else share, rows,
        3.6 + (rest is None) * .2 - .6 * (rest is not None and rows < .5 * x["rows"]), details, needs=needs, says=[outcome(e)[0] for e in x["cases"]],
        sql=f"SELECT avg(CASE WHEN ok THEN 1.0 ELSE 0 END) AS share, count(*) AS rows FROM (SELECT CASE {' '.join(whens)} END AS ok FROM {joined} WHERE {sql_name(x['column'])} IS NOT NULL) WHERE ok IS NOT NULL", tested=True)


def total_facts(x, source, profile, add):
    (t, name), over, (mine, theirs) = x["column"], x["over"], x["by"]
    letter, joins = {over: "c"}, ""
    for i, p in enumerate(dict.fromkeys(p for p, _ in x["product"] if p != over)):
        b = max((b for b in profile["between"] if b["from"][0] == over and b["to"][0] == p), key=lambda b: b["found"], default=None)
        if not b:
            return
        letter[p] = f"g{i}"
        joins += f" LEFT JOIN {source(p)} g{i} ON " + " AND ".join(f"c.{quote(k)} = g{i}.{quote(q)}" for k, q in zip(b["from"][1:], b["to"][1:]))
    own = lambda t, c, letter: read(profile["tables"][t]["columns"][c], c, f"{letter}.{quote(c)}")
    product = " * ".join(own(p, c, letter[p]) for p, c in x["product"])
    said = " * ".join(c if p == over else f"{p}.{c}" for p, c in x["product"])
    keys = ", ".join(f"c.{quote(k)}" for k in theirs)
    on = " AND ".join(f"p.{quote(a)} = s.{quote(b)}" for a, b in zip(mine, theirs))
    add("sum", [(t, name), *map(tuple, x["product"]), *((t, k) for k in mine), *((over, k) for k in theirs)],
        f"{t}.{name} is the sum of {said} over the rows of {over} with the same {' + '.join(mine)}", x["share"], x["rows"], 2.9 + x["share"],
        sql=share_sql(f"{source(t)} p JOIN (SELECT {keys}, sum({product}) AS s_ FROM {source(over)} c{joins} GROUP BY ALL) s ON {on}", f"{own(t, name, 'p')} IS NOT NULL",
                      f"abs({own(t, name, 'p')} - s_) <= {(x.get('tolerance') or 0) + 1e-9}"), tested=True)


def time_facts(t, x, info, source, add, hidden):
    c = x["column"]
    if c not in info["columns"]:
        return
    at_ = read_sql(c, info["columns"][c])
    sql = f"SELECT date_trunc('{x.get('grain') or 'month'}', {at_}) AS period, count(*) AS rows FROM {source} GROUP BY 1 ORDER BY 1"
    months = [(m, k) for m, k, *_ in x.get("rows") or [] if k is not None]
    growth = x.get("growth_per_year")
    if months:
        low, high = min(months, key=lambda m: m[1]), max(months, key=lambda m: m[1])
        size = f"growth {growth * 100:+.0f} % per year; " if growth is not None else ""
        add("over time", [(t, c)], f"{t} by {c}: {size}fewest rows in {low[0]} ({number(low[1])}), most in {high[0]} ({number(high[1])})", None, info["rows"], 1.0 + min(abs(growth or 0), 1), sql=sql)
    season = x.get("season")
    if season and max(season) - min(season) > max(.2, 5 * math.sqrt(12 / max(info["rows"], 1))):          # twelve months of few rows always differ
        names = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
        add("season", [(t, c)], f"{t} has a season by {c} (1 = an average month, growth taken out)", None, info["rows"], .9 + min(max(season) - 1, 1), [", ".join(f"{m} {s:.2f}" for m, s in zip(names, season))], sql=sql)
    for change in x.get("changes") or []:
        name = change["column"]
        if name not in info["columns"]:
            continue
        measure, place = change["measure"], change.get("at")
        show = percent if measure in ("share", "nulls") else number
        column = info["columns"][name]
        what = {"share": f"the share of {say_place(name, column, place)} in {name}", "median": f"the median of {name}", "nulls": f"the share of nulls in {name}"}.get(measure, f"{measure} of {name}")
        value = {"median": f"median({read_sql(name, column)})", "nulls": f"avg(({quote(name)} IS NULL)::INT)"}.get(measure)
        if measure == "share" and place is not None:
            v = place_name(name, {"type": column["type"]} if f"{t}.{name}" in hidden else column, place)
            value = f"avg((coalesce({quote(name) if is_hidden(column, place) or f'{t}.{name}' in hidden else read_sql(name, column)} = {literal(v)}, false))::INT)"
        start = change["from"] + "-01" * (2 - change["from"].count("-"))
        add("change", [(t, name), (t, c)], f"from {change['from']} on, {what} is {show(change['after'])}, before {show(change['before'])}", None, change["rows"], 2.4, needs=[(t, name, place)] if measure == "share" else [],
            sql=value and f"SELECT {at_} >= TIMESTAMP '{start}' AS after, {value} AS figure, count(*) AS rows FROM {source} WHERE {at_} IS NOT NULL GROUP BY 1 ORDER BY 1")


def faults(profile, table=None):
    """What is wrong in the tables: [{table, column, text, share, also}], real faults first, then nulls, then values that are only far out."""
    out = []

    def add(t, c, share, text, last=0):
        if share:
            out.append({"table": t, "column": c, "share": share, "text": text, "also": [], "last": last})

    for t, info in profile["tables"].items():
        n = info["rows_read"] if info.get("rows_read") else info["rows"]
        if info.get("duplicate_rows"):
            add(t, None, info["duplicate_rows"] / max(n, 1), f"{number(info['duplicate_rows'])} rows are full copies of another row")
        for key in info.get("almost_keys") or []:
            add(t, " + ".join(key["columns"]), 1 - key["share"], "looks like a key, but these rows share theirs with another row")
        for name, c in info["columns"].items():
            text, times, numbers = c.get("text") or {}, c.get("times") or {}, c.get("numbers") or {}
            add(t, name, c.get("nulls"), "null", 1)
            add(t, name, c.get("empty"), "empty text, or only spaces")
            spaces = text.get("spaces") or {}
            add(t, name, spaces.get("start"), "space at the start")
            add(t, name, spaces.get("end"), "space at the end")
            add(t, name, text.get("other_spelling"), "same value in another spelling (capitals or spaces): compare with lower(trim(…))")
            odd = [number(v) for v, _ in times.get("odd") or [] if v]
            add(t, name, times.get("odd_share"), "odd dates that stand for unknown or never" + (": " + ", ".join(odd) if odd else ""))
            add(t, name, times.get("infinite"), "infinite dates")
            add(t, name, numbers.get("not_finite"), "NaN or infinite")
            if c.get("unsure"):
                add(t, name, 1 - (c.get("nulls") or 0), f"can be read in two ways, {c['unsure']}: " + ("measured as it is written" if numbers.get("quantiles") or times.get("quantiles") else "stored as text and not measured, so there are no figures"))
            if how := c.get("read_as"):
                add(t, name, 1 - (c.get("nulls") or 0), f"stored as {c['type']}, but it is a {how['as']}" + (f" like {how['format']}" if how.get("format") else f" with '{how['decimal']}' for decimals"), 1)
                add(t, name, 1 - how["share"] if how["share"] < 1 else 0, f"of the filled rows cannot be read as a {how['as']}")
            outliers = numbers.get("outliers") or {}
            add(t, name, outliers.get("high"), "far above the usual values", 2)
            add(t, name, outliers.get("low"), "far below the usual values", 2)
    for b in profile.get("between") or []:
        add(b["from"][0], " + ".join(b["from"][1:]), b.get("orphans"), f"points to a row of {b['to'][0]} that is not there")
    broken = []
    for f in once(profile, facts(profile)):
        if f["sort"] in ("sum", "order", "same", "values agree", "running total", "rule") and f["share"] is not None and (.98 if f["sort"] == "rule" else .9) <= f["share"] < 1:
            cause = next((x for x, columns in broken if set(f["columns"]) & columns and x["table"] == f["tables"][0] and abs(x["share"] / (1 - f["share"]) - 1) < .06), None)
            if cause:                                         # as many wrong rows and a column in common: most likely the same rows
                cause["also"].append(f["text"])
                continue
            add(f["tables"][0], f["columns"][0].split(".", 1)[1] if len(f["tables"]) == 1 else None, 1 - f["share"], f"breaks the rule: {f['text']}")
            broken.append((out[-1], set(f["columns"])))
    if table:
        out = [f for f in out if f["table"] == table]
    return sorted(out, key=lambda f: (f["last"], -f["share"]))


def plain_facts(profile, t):
    """What everybody asks first: biggest groups, busy days and hours, growth, who holds most rows, endings."""
    info, out = profile["tables"][t], []
    few = few_rows(profile)
    groups = []
    for name, c in info["columns"].items():
        shares = shares_of(c)
        if c["kind"] in ("category", "flag") and 1 < len(shares) <= 60 and shares[0] >= .05:
            rest = rest_words(c, info["rows"], few)
            groups.append(f"{name} " + ", ".join(f"{say_place(name, c, i)} {percent(s)}" for i, s in enumerate(shares[:3])) + (f" and {len(shares) - 3} more" if len(shares) > 3 else f", {rest}" if rest else ""))
    if groups:
        out.append("biggest groups: " + "; ".join(groups[:4]))
    over = (profile.get("over_time") or {}).get(t) or {}
    times = (info["columns"].get(over.get("column")) or {}).get("times") or {}
    busy = []
    if max(times.get("weekday") or [0]) > 1.15 / 7:            # more than an even share
        i = max(range(7), key=lambda i: times["weekday"][i])
        busy.append(f"most on {DAYS[i]} ({percent(times['weekday'][i])})")
    if max(times.get("hour") or [0]) > 1.15 / 24 and times.get("grain") not in ("day", "month", "year"):
        i = max(range(24), key=lambda i: times["hour"][i])
        busy.append(f"most at {i}:00 to {i}:59 ({percent(times['hour'][i])})")
    if abs(over.get("growth_per_year") or 0) >= .03:
        busy.append(f"growth {over['growth_per_year'] * 100:+.0f} % per year")
    if busy:
        out.append(f"by {over['column']}: " + ", ".join(busy))
    held = []
    for b in profile.get("between") or []:
        per = b.get("per_parent")
        if b["from"][0] == t and per and per.get("parents", 0) >= 5 * profile["least"] and (share := top_share(per, per.get("none") or 0)) and .25 < share < .99:
            held.append(f"{percent(share)} at the busiest 20 % of {b['to'][0]}")
    if held:
        out.append("of the rows about " + ", ".join(held))
    ends = [f"{percent(k)} of {name} end with {v:.{c['numbers'].get('decimals') or 2}f}"[:200] for name, c in info["columns"].items() for v, k in ((c.get("numbers") or {}).get("endings") or [])[:1] if v]
    return out + ([", ".join(ends[:3])] if ends else [])
