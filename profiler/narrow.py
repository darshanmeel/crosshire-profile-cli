"""Less detail in a copy: only named columns, coarser values, and nobody alone in a small group.

Bands and groups are views over the tables, so all that follows (codes, rare values, the check) works on the coarse values."""
import re

from profiler import kinds
from profiler.profile import _family
from profiler.sources import SourceError, literal, quote

ZIP = {"zip", "zipcode", "plz", "postcode", "postleitzahl"}
SCHEMA = "narrow"


def _columns(con, view):
    return [(c, t) for c, t, *_ in con.execute(f"DESCRIBE SELECT * FROM {view}").fetchall()]


def _find(con, views, name, option):
    """[(table, column, type)] for column or table.column. A misspelled name must not leave a column open."""
    found = [(t, c, type_) for t, v in views.items() for c, type_ in _columns(con, v) if name.lower() in (c.lower(), f"{t}.{c}".lower())]
    if not found:
        raise SourceError(f"{option}: there is no column {name}.")
    return found


def _over(con, table, step, sql):
    con.execute(f"CREATE SCHEMA IF NOT EXISTS {SCHEMA}")
    name = f"{SCHEMA}.{quote(f'{step} {table}')}"
    con.execute(f"CREATE OR REPLACE VIEW {name} AS {sql}")
    return name


def left_out(con, views, names):
    """{(table, column)} that --only does not name. They are read, so that the search still knows every name in them, and not written."""
    if not names:
        return set()
    wanted = {x[:2] for n in names for x in _find(con, views, n, "--only")}
    return {(t, c) for t, v in views.items() for c, _ in _columns(con, v)} - wanted


def _coarse(name, type_, size):
    """The value as a text that nothing takes for a number or a date again."""
    q, family = quote(name), _family(type_)
    steps = size.isdecimal() and int(size) > 0
    if family == "time":
        if size == "year":
            return f"'year ' || year({q})"
        if size == "month":
            return f"'month ' || strftime({q}, '%Y-%m')"
        if steps:
            low = f"(floor(year({q}) / {size}) * {size})::INT"
            return f"{low} || ' to ' || ({low} + {int(size) - 1})"
        raise SourceError(f"--band {name}: write year, month, or a number of years.")
    if not steps:
        raise SourceError(f"--band {name}: write a whole number, such as {name}=10.")
    if family == "text" or family == "number" and set(kinds.words(name)) & ZIP:             # the first characters; a value that is not longer would stay whole
        text = f"trim({q}::VARCHAR)"
        return f"CASE WHEN length({text}) > {size} THEN left({text}, {size}) || '…' WHEN {text} <> '' THEN 'short' END"
    if family == "number":
        low = f"(floor({q} / {size}) * {size})::BIGINT"
        whole = re.search(r"INT", type_.upper())
        return f"{low} || {literal(' to ' if whole else ' to under ')} || ({low} + {int(size) - 1 if whole else size})"
    raise SourceError(f"--band {name}: a column of the type {type_.split('(')[0]} has no bands. Take --hide.")


def band(con, views, bands):
    """(views, {(table, column): size}). age=10 gives '30 to 39', postcode=2 gives '80…', birth_date=year gives 'year 1984'."""
    done = {}
    for name, size in bands:
        for t, c, type_ in _find(con, views, name, "--band"):
            if (t, c) in done:
                raise SourceError(f"--band names {t}.{c} twice.")
            done[t, c] = (size, _coarse(c, type_, size))
    out = dict(views)
    for t in dict.fromkeys(t for t, _ in done):
        swap = ", ".join(f"{sql} AS {quote(c)}" for (o, c), (_, sql) in done.items() if o == t)
        out[t] = _over(con, t, "band", f"SELECT * REPLACE ({swap}) FROM {views[t]}")
    return out, {k: size for k, (size, _) in done.items()}


def as_words(profile, banded):
    """A band is a word of a list, also when the column is called postcode or birth_date: it stays when it is frequent and becomes "other" when not."""
    for t, c in banded:
        x = profile["tables"][t]["columns"][c]
        x |= {"kind": "category", "part": None}
        x.pop("read_as", None)
    return profile


# --- nobody alone: k-anonymity ---

def by_of(con, views, names):
    """(table, [columns]) of --by. All stand in one table: a group is counted in one place."""
    found = [_find(con, views, n, "--by") for n in names]
    tables = [t for t in views if all(any(x[0] == t for x in some) for some in found)]
    if len(tables) != 1:
        raise SourceError("--by: the columns must stand in one table." if not tables else f"--by: these columns stand in {' and in '.join(tables[:4])}. Write table.column.")
    return tables[0], list(dict.fromkeys(c for some in found for t, c, _ in some if t == tables[0]))


def _groups(con, rows, columns, name):
    """A table with each group, and how many persons are in it. A row without a known person counts as one."""
    con.execute(f"CREATE SCHEMA IF NOT EXISTS {SCHEMA}")
    con.execute(f"""CREATE OR REPLACE TABLE {name} AS SELECT {', '.join(f'{quote(c)} AS c{i}' for i, c in enumerate(columns))}, count(DISTINCT who_) AS n FROM
        (SELECT *, coalesce(person_, 'row ' || row_number() OVER ()) AS who_ FROM ({rows})) GROUP BY ALL""")


def _same(columns, left="g_", right="v_"):
    return " AND ".join(f"{left}.c{i} IS NOT DISTINCT FROM {right}.{quote(c)}" for i, c in enumerate(columns))


def smallest(con, view, columns):
    """Rows in the smallest group of the finished copy, and the number of groups."""
    return con.execute(f"SELECT coalesce(min(n), 0), count(*) FROM (SELECT count(*) AS n FROM {view} GROUP BY {', '.join(map(quote, columns))})").fetchone()


def crowd(con, view, rows, table, columns, k):
    """(view, rows emptied, all rows). Where fewer than k persons share the values of `columns`, these values become empty in their rows.
    The rows stay, so joins and sums stay. The emptied rows are a group as well: while it is too small, the next smallest group joins it."""
    groups, small = f"{SCHEMA}.groups", f"{SCHEMA}.{quote('small ' + table)}"
    _groups(con, rows, columns, groups)
    empty = " AND ".join(f"c{i} IS NULL" for i in range(len(columns)))
    con.execute(f"CREATE OR REPLACE TABLE {small} AS FROM {groups} WHERE n < {k}")
    while con.execute(f"SELECT count(*) FROM {small}").fetchone()[0]:
        together = con.execute(f"""SELECT count(DISTINCT coalesce(person_, 'row ' || r_)) FROM (SELECT *, row_number() OVER () AS r_ FROM ({rows})) v_
            WHERE EXISTS (SELECT 1 FROM {small} g_ WHERE {_same(columns)}) OR {' AND '.join(f'v_.{quote(c)} IS NULL' for c in columns)}""").fetchone()[0]
        if together >= k:
            break
        n = con.execute(f"SELECT min(n) FROM {groups} WHERE n >= {k} AND NOT ({empty}) AND NOT EXISTS (SELECT 1 FROM {small} s_ WHERE {' AND '.join(f's_.c{i} IS NOT DISTINCT FROM {groups}.c{i}' for i in range(len(columns)))})").fetchone()[0]
        if n is None:
            raise SourceError(f"--k {k}: {table} has fewer than {k} persons.")
        # all groups of this size, not one of them: which one it was would tell something
        con.execute(f"INSERT INTO {small} FROM {groups} WHERE n = {n} AND NOT ({empty})")
    where = f"EXISTS (SELECT 1 FROM {small} g_ WHERE {_same(columns)})"
    emptied, all_rows = con.execute(f"SELECT count(*) FILTER ({where}), count(*) FROM {view} v_").fetchone()
    swap = ", ".join(f"CASE WHEN {where} THEN NULL ELSE v_.{quote(c)} END AS {quote(c)}" for c in columns)
    return _over(con, table, "crowd", f"SELECT * REPLACE ({swap}) FROM {view} v_"), emptied, all_rows


def crowded(con, views, profile, k, names, hide=(), keep=(), without=frozenset()):
    """(views, what was done) for --k and --by."""
    from profiler.anonymize import _job
    t, columns = by_of(con, views, names)
    if gone := [c for c in columns if (t, c) in without]:
        raise SourceError(f"--by {gone[0]}: --only leaves this column out.")
    job = _job(con, views, profile, b"", hide, keep, count=False)
    for c in columns:             # a new value for each person would split the groups again
        x = job["cols"][t][c]
        if x["way"] not in ("kept", "category", "code", "hidden") or x.get("hangs"):
            raise SourceError(f"--by {c}: the copy gives each person another value there. Make it coarser first, for example --band {c}={'year' if x['way'].startswith('moved') else 2}.")
    known = job["tables"][t]["root"] is not None
    view, emptied, rows = crowd(con, views[t], job["tables"][t]["sql"], t, columns, k)
    return views | {t: view}, {"k": k, "table": t, "columns": columns, "emptied": emptied, "rows": rows, "persons_known": known}
