"""One row for one row, with names, keys and dates replaced. The salt decides how.

The same value gives the same code in every linked column, so joins, orphans and duplicates stay.
Codes come from tables of random numbers that are worked out from the salt (blake2b, shake_256):
without the salt nobody can try out values, also when only few ids are possible.

What everybody knows must not undo a code: frequent names and postcodes hang on the person as well, dates that
are the same for all or stand on the first of a month move by a step of their own, and persons who
stand out by their amounts get a factor (amounts.py).

Still real rows: amounts, times of the day and combinations of categories stay, and by them a
person may be recognised. By law such a copy usually stays personal data.
"""
import datetime
import hashlib
import json
import re
import unicodedata
from functools import lru_cache

import duckdb
import numpy as np
import pyarrow as pa
import pyarrow.compute as pc

from profiler import fakes, given as links, kinds
from profiler.check import times_in_numbers
from profiler.make import DAY, PERSONAL, arrow_types, family, scale, schema, to_arrow
from profiler.safety import close_type, may_stay
from profiler.sources import quote as _q, literal as _lit, read_sql, write_sql

BATCH = 65_536
WEEKS = 12                         # dates move by 1 to 12 whole weeks, back or forth: the day of the week stays
MONTHS = 3                         # days such as the first of a month move by 1 to 3 whole months
CODED = {"key", "id", "uuid", "code"}
NUMBERS = {"number", "amount", "count"}
PEOPLE = kinds.PEOPLE_TABLES | set("patient account konto versicherter insured visitor besucher pat pid subject proband cust kd kdnr usr emp resident bewohner vers pupil schüler "
                                   "tenant mieter citizen participant teilnehmer participants owner inhaber driver fahrer".split())
DAYS = ("%Y-%m-%d", "%d.%m.%Y", "%Y%m%d", "%d/%m/%Y", "%m/%d/%Y", "%Y/%m/%d")
FORMS = [d + c for d in DAYS for c in ("", " %H:%M:%S", " %H:%M", "T%H:%M:%S")]
PART = {"year": "year({})", "month": "month({})", "quarter": "quarter({})", "week": "week({})", "day": "day({})", "day of the year": "dayofyear({})",
        "year and month": "year({0}) * 100 + month({0})"}


class AnonymizeError(Exception):
    """The message is safe to print: no value, no salt."""


class Unread(AnonymizeError):
    failed = True                                             # not a wrong call: exit code 1


def anonymize(con, views, profile, salt, hide=(), keep=(), exact=False, notes=None, given=None, without=frozenset(), done=None):
    """Yields (table, RecordBatch), the rows of every table in a new order. hide: replaced whatever the kind,
    numbers and dates become null. keep: left as it is; a date that is kept shows how far the others moved.
    exact: no factor for persons who stand out. notes: a list that takes what the user has to know. given: links from given.read_links.
    without: {(table, column)} that are read and not written. done: a dictionary that takes {table: {column: way}} of what is written."""
    salt = salt.encode() if isinstance(salt, str) else salt
    if not salt or len(salt) < 16:
        raise AnonymizeError("The salt must have at least 16 characters, best random ones.")
    if missing := [t for t in views if t not in profile["tables"]]:
        raise AnonymizeError(f"The profile has no table {', '.join(missing)}. Profile the same sources.")
    secret = hashlib.blake2b(salt, digest_size=32, person=b"crosshire-copy").digest()
    try:
        job = _job(con, views, profile, secret, hide, keep, exact, given=given)
    except duckdb.Error as e:
        raise Unread(f"The tables could not be read ({type(e).__name__}).") from None         # its own text may quote a row
    written = {t: some for t, cols in job["cols"].items() if (some := {c: x for c, x in cols.items() if (t, c) not in without})}
    if notes is not None:
        notes += _notes(job | {"cols": written})
    if done is not None:
        done |= {t: {c: x["way"] for c, x in cols.items()} for t, cols in written.items()}
    return _calm(con, ((t, batch.select(list(written[t])) if without else batch) for t in written for _, batch in _table(job, t)))


def ways(con, views, profile, hide=(), keep=()):
    """{table: {column: what happens to it}}, to show before or beside the copy."""
    job = _job(con, views, profile, b"", hide, keep, count=False)
    return {t: {c: x["way"] for c, x in cols.items()} for t, cols in job["cols"].items()}


# --- what happens to which column ---

def _job(con, views, profile, secret, hide, keep, exact=False, count=True, given=None):
    job = {"given": given, "con": con, "work": con.cursor(), "side": con.cursor(), "views": views, "secret": secret, "least": profile.get("least") or 20, "cols": {}, "tables": {}, "notes": [],
           "stay": {k: {v.strip().lower() if isinstance(v, str) else float(v) for v in some if v is not None} for k, some in may_stay(profile).items()}}
    hide, keep = {x.lower() for x in hide}, {x.lower() for x in keep} | {f"{t}.{c}".lower() for t, c in (given or {}).get("keep", ())}
    between = [b for b in profile.get("between") or [] if b["from"][0] in views and b["to"][0] in views and b["found"] > 0]
    for t, view in views.items():
        # values can stand in a type: the list of an ENUM, field names made from data. A nested column becomes empty JSON
        shape = [(name, close_type(type_)) for name, type_, *_ in con.execute(f"DESCRIBE SELECT * FROM {view}").fetchall()]
        types = arrow_types([type_ for _, type_ in shape])
        job["cols"][t] = {}
        for name, type_ in shape:
            c = profile["tables"][t]["columns"].get(name)
            if c is None:
                raise AnonymizeError(f"The profile does not know {t}.{name}. Profile the same sources.")
            fam = "other" if c["kind"] == "other" else family(type_)
            job["cols"][t][name] = {"is": c | {"type": type_}, "kind": c["kind"], "part": c.get("part"), "fam": fam, "digits": scale(type_), "type": type_,
                                    "arrow": types[type_][0], "duck": types[type_][1], "rows": profile["tables"][t]["rows"]}
    known = {x for t, cols in job["cols"].items() for c in cols for x in (c.lower(), f"{t}.{c}".lower())}
    if wrong := sorted((hide | keep) - known):            # a misspelled --hide would leave the column open
        raise AnonymizeError(f"There is no column {wrong[0]}.")
    both = written_alike(con, views, profile)
    times = {(t, c): how for t, view in views.items() for c, how in times_in_numbers(con, view, {c: x["is"] for c, x in job["cols"][t].items()}).items() if how[2]}
    _groups(job, between, _stands_in(job, between) + [(tuple(x["from"]), tuple(x["to"])) for x in both])
    _digits_only(job, both)
    calendar = {(b["to"][0], b["to"][1]) for b in between if len(b["to"]) == 2 and not any(x["kind"] in PERSONAL for x in job["cols"][b["to"][0]].values())}
    for t, cols in job["cols"].items():
        places = _places(cols)
        for name, c in cols.items():
            named = {name.lower(), f"{t}.{name}".lower()}
            c["way"] = "kept" if named & keep else ("uuid" if c["fam"] == "uuid" else "hidden") if named & hide else "place" if name in places else "number code" if c.get("digits_only") else _way(c, (t, name) in calendar)
            if given and not named & (hide | keep):
                c["way"] = _given_way(given, (t, name), c)
            listed = given and any((t, name) in some for some in [given["inside"], *given["groups"].values()])
            if (t, name) in times and not named & (hide | keep) and not listed:
                if c["way"] in ("kept", "category") or c["way"] in ("given", "number code") and c["fam"] != "text" and all(m in times for m in c["members"]) and not any((t, name) in pair for pair in job["links"]):
                    c["way"], c["unit"] = "moved as number", times[t, name][:2]
                elif c["way"] == "number as text":
                    c["way"] = "given" if given else "hidden"
            if c["way"] == "moved as text" and "read_as" not in c["is"]:
                _format(job, t, name, c)
    _persons(job, between, profile)
    if count:
        alone = _rare(job)
        _steps(job)
        if given:
            links.begin(job, int(_step(job, "given", "all times")))
        job["notes"] += [] if exact or given else _stand_out(job, profile, between, alone)
    return job


def _given_way(given, column, c):
    """With given links also a column that nobody named goes through the same function, so that a forgotten one still fits.
    Persons and free texts that nobody named are replaced as without links; durations and counts stay."""
    way = c["way"]
    if column in given["inside"] or any(column in some for some in given["groups"].values()):
        return "given"
    if way == "kept" and (c["fam"] in ("date", "stamp") or c["kind"] in ("date", "timestamp")):          # a calendar moves with the others
        return "moved" if c["fam"] in ("date", "stamp") else "moved as text"
    if way in ("category", "code", "uuid", "url", "number code") and c["kind"] not in PERSONAL:
        return "kept" if way == "category" and c["fam"] != "text" else "given"
    return way


def _way(c, parent):
    kind, fam = c["kind"], c["fam"]
    coded = c["coded"] or kind in CODED
    if fam == "other":
        return "blank"
    if kind in ("date", "timestamp", "birth_date") or fam in ("date", "stamp"):
        return "kept" if parent and kind != "birth_date" else "moved" if fam in ("date", "stamp") else "moved as text"    # a calendar holds no person, and orders must still find it
    if fam in ("bool", "time"):
        return "hidden" if kind in PERSONAL else "kept"
    if fam == "uuid" or kind == "uuid":
        return "uuid"
    if c["is"].get("read_as") and (kind in NUMBERS or kind == "health"):
        return "number as text"
    if kind == "address" and c["part"] == "zip":
        return "code"
    if fam in ("int", "dec", "float"):
        if fam != "int" and kind == "health":             # a measure such as the BMI: weight and height stand beside it
            return "kept"
        if kind == "address":
            return "house" if fam == "int" else "place"
        return "number code" if coded or kind in PERSONAL else "category" if kind in ("category", "flag") else "kept"
    if kind in PERSONAL:
        return {"person": "name", "mail": "mail", "phone": "phone", "iban": "iban", "ip": "ip", "bank": "code", "health": "hidden", "address": "address"}[kind]
    if coded:
        return "code"
    return {"text": "text", "url": "url", "number": "number as text", "amount": "number as text", "count": "number as text"}.get(kind, "category")


def _places(cols):
    """Where somebody lives, under any name: two numbers with four or more decimals that hardly repeat and can be latitude and longitude."""
    if not any(x["kind"] in PERSONAL for x in cols.values()):
        return set()
    found = {}
    for name, c in cols.items():
        facts = c["is"].get("numbers") or {}
        ends = [abs(v) for _, v in facts.get("quantiles") or [] if v is not None]
        if c["kind"] == "number" and c["fam"] in ("dec", "float") and ends and (facts.get("decimals") or 0) >= 4 and c["is"]["distinct_share"] > .3 \
                and 1 < max(ends) <= 180 and not set(kinds.words(name)) & kinds.MEASURES:
            found[name] = max(ends)
    return set(found) if len(found) >= 2 and min(found.values()) <= 90 else set()


def _format(job, t, name, c):
    """The format of a date in a text when the profile does not name one: the one that most rows have."""
    x = f"trim({_q(name)}::VARCHAR)"
    counts = job["con"].execute(f"SELECT {', '.join(f'count(try_strptime({x}, {_lit(f)}))' for f in FORMS)} FROM (SELECT {_q(name)} FROM {job['views'][t]} WHERE {_q(name)} IS NOT NULL LIMIT 20000)").fetchone()
    if not max(counts):
        c["way"] = "hidden"
    form = FORMS[counts.index(max(counts))]
    c["is"]["read_as"] = {"as": "timestamp" if "%H" in form else "date", "format": form}


# --- columns that belong together ---

def _stands_in(job, between):
    """Personal values and keys under another name: a column whose values mostly stand in such a column of any table is coded
    like it, relation or not. Gives the links; job["known"]: single such values in other columns."""
    con, linked = job["con"].cursor(), {(b["from"][0], c) for b in between for c in b["from"][1:]}
    guests, holders = [], []
    for t, cols in job["cols"].items():
        for name, c in cols.items():
            facts = c["is"]
            low = [v for _, v in [*((facts.get("numbers") or {}).get("quantiles") or [])[:1], *([] if facts.get("numbers") else [[0, x] for x, _ in facts.get("values") or []])] if isinstance(v, (int, float))]
            if (t, name) not in linked and "read_as" not in facts and (c["fam"] == "text" and c["kind"] in ("category", "code", "id", "text", "number")
                                                                       or c["fam"] == "int" and c["kind"] in ("category", "number") and low and min(low) >= 10_000):
                guests.append((t, name))
            if (c["kind"] in CODED or c["kind"] in ("person", "mail", "phone", "iban", "bank") or c["part"] == "zip") and "read_as" not in facts \
                    and facts.get("distinct", 99) >= 20 and not (c["kind"] == "id" and (t, name) in linked):
                holders.append((t, name))
    job["known"], links = {}, []
    if not guests or not holders:
        return links
    con.execute("CREATE OR REPLACE TEMP TABLE guests_ (i INTEGER, v VARCHAR)")
    for i, (t, name) in enumerate(guests):
        con.execute(f"INSERT INTO guests_ SELECT DISTINCT {i}, lower(trim(x)) FROM (SELECT {_q(name)}::VARCHAR AS x FROM {job['views'][t]} WHERE {_q(name)} IS NOT NULL LIMIT 20000) WHERE trim(x) <> ''")
    sizes, best = dict(con.execute("SELECT i, count(*) FROM guests_ GROUP BY 1").fetchall()), {}
    for t, name in holders:
        for i, values in con.execute(f"SELECT i, list(v) FROM guests_ WHERE v IN (SELECT lower(trim({_q(name)}::VARCHAR)) FROM {job['views'][t]}) GROUP BY 1").fetchall():
            guest, holder = guests[i], job["cols"][t][name]
            c = job["cols"][guest[0]][guest[1]]
            if guest == (t, name):
                continue
            share = len(values) / sizes[i]
            if share >= .5 and sizes[i] >= 3 if c["fam"] == "text" else share >= .95 and sizes[i] >= 20:
                best[i] = max(best.get(i, (0,)), (share, holder["kind"] == "key", holder["kind"] in PERSONAL, t, name))
            elif c["kind"] == "category" and holder["part"] not in ("first", "last"):
                job["known"].setdefault(guest, set()).update(v for v in values if re.search(r"[\d@ ]", v))
    con.execute("DROP TABLE guests_")
    for i, (*_, t, name) in best.items():
        guest, holder = job["cols"][guests[i][0]][guests[i][1]], job["cols"][t][name]
        if guest["kind"] not in CODED or holder["kind"] in PERSONAL:
            guest["kind"], guest["part"] = holder["kind"], holder["part"]
        links.append((guests[i], (t, name)))
    return links


def written_alike(con, views, profile):
    """The keys of another type that can still get the same code: numbers of two types, or a number here, and there a text that is always
    the same number written plainly. 01001 is not 1001: then the join stays lost, and the command says so."""
    out = []
    for x in profile.get("unlinked") or []:
        types, sides = {}, [profile["tables"][t]["columns"][c] for t, c in (x["from"], x["to"])]
        if any(y["type"].upper() == "UUID" for y in sides):
            out += [x] if all(y["kind"] == "uuid" for y in sides) and x["from"][0] in views and x["to"][0] in views else []
            continue
        for t, c in (x["from"], x["to"]):
            type_, q = profile["tables"][t]["columns"][c]["type"].upper(), _q(c)
            plain = f"regexp_full_match({q}, '0|[1-9][0-9]{{0,17}}')" if type_ == "VARCHAR" else f"{q} = trunc({q}) AND {q} >= 0 AND {q} < 1e15" if t in views else "false"
            types[t, c] = t in views and con.execute(f"SELECT coalesce(bool_and({plain}), false) FROM {views[t]} WHERE {q} IS NOT NULL").fetchone()[0]
        if all(types.values()):
            out.append(x)
    return out


def _digits_only(job, both):
    """Text columns that are coded as the numbers they are. All texts of the group have to be such numbers, or they would no longer fit to each other."""
    cols = {(t, c): x for t, table in job["cols"].items() for c, x in table.items()}
    for x in both:
        if any(cols[tuple(y)]["fam"] == "uuid" for y in (x["from"], x["to"])):          # one way for all of them already
            continue
        texts = [m for m in cols[tuple(x["from"])]["members"] if cols[m]["fam"] == "text"]
        fine = all(job["con"].execute(f"SELECT coalesce(bool_and(regexp_full_match({_q(c)}, '0|[1-9][0-9]{{0,17}}')), true) FROM {job['views'][t]} WHERE {_q(c)} IS NOT NULL").fetchone()[0] for t, c in texts)
        if fine:
            for m in texts:
                cols[m]["digits_only"] = True
        else:
            job["notes"].append(f"{'.'.join(x['from'])} and {'.'.join(x['to'])} do not find each other in the copy: one is a text, and a column of the same name holds texts that are no plain numbers.")


def _joined(pairs):
    """Gives the function that names the group of a column."""
    top = {}

    def head(x):
        while top.setdefault(x, x) != x:
            x = top[x]
        return x

    for a, b in pairs:
        top[head(a)] = head(b)
    return head


def _groups(job, between, more):
    """Columns that must get the same code for the same value: linked ones, and keys of the same name."""
    cols = {(t, c): x for t, table in job["cols"].items() for c, x in table.items()}
    linked = [((b["from"][0], a), (b["to"][0], c)) for b in between for a, c in zip(b["from"][1:], b["to"][1:])] + more
    job["links"] = linked
    linked = linked + [((b["from"][0], x["from"]), (b["to"][0], x["to"])) for b in between for x in b.get("values_agree") or []]
    linked = [p for p in linked if p[0] in cols and p[1] in cols]
    names = {}
    for (t, c), x in cols.items():
        if x["kind"] not in NUMBERS:                      # a number stays a number, whatever has the same name elsewhere
            names.setdefault((c.lower(), "number" if x["fam"] in ("int", "dec", "float") else x["fam"]), []).append((t, c))          # 17 and 17.0 get the same code
    tight, head = _joined(linked), _joined(linked + [(some[0], other) for some in names.values() for other in some[1:]])
    groups = {}
    for x in sorted(cols):
        cols[x]["linked"] = repr(tight(x))
        groups.setdefault(head(x), []).append(x)
    for members in groups.values():
        ids = any(cols[m]["kind"] in CODED for m in members)
        many = max(cols[m]["is"].get("distinct") or 1 for m in members)
        # shapes that only few values have would point to them
        shapes = {}
        for m in members:
            for p, share in ((cols[m]["is"].get("text") or {}).get("patterns") or []):
                if share * cols[m]["rows"] * 1.05 >= job["least"]:
                    shapes[p] = shapes.get(p, 0) + share * cols[m]["rows"]
        prefix = next((cols[m]["is"]["text"]["prefix"][0] for m in members if (cols[m]["is"].get("text") or {}).get("prefix")), "")
        bits = min([{"TINYINT": 7, "UTINYINT": 7, "SMALLINT": 15, "USMALLINT": 15}.get(cols[m]["type"].upper(), 31) if cols[m]["fam"] == "int"
                    else min(31, int((int(re.search(r"\d+", cols[m]["type"])[0]) - cols[m]["digits"]) * 3.3219)) if cols[m]["fam"] == "dec" else 31 for m in members])
        wide = min([{"INTEGER": 31, "UINTEGER": 32, "SMALLINT": 15, "USMALLINT": 16, "TINYINT": 7, "UTINYINT": 8}.get(cols[m]["type"].upper(), 53) for m in members])
        room = [int(re.search(r"\d+", cols[m]["type"])[0]) - cols[m]["digits"] for m in members if cols[m]["fam"] == "dec"]
        limit = min([1 << max(bits, wide), *(10 ** min(r, 18) for r in room)])
        for m in members:
            cols[m] |= {"limit": limit, "group": repr(members[0]), "members": members, "coded": ids, "shapes": sorted(shapes, key=lambda p: (-shapes[p], p)), "prefix": prefix, "many": many,
                        "bits": bits}


# --- whose row is it ---

def _persons(job, between, profile):
    """For each table: how a row finds its person. The person is the key of a table with names, mails and the like, else the
    customer number and its like alone."""
    tables, roots, rows = job["cols"], {}, {t: x["rows"] for t, x in profile["tables"].items()}
    up = {}
    for b in sorted(between, key=lambda b: -b["found"]):
        if b["found"] >= 0.3 * (b["found"] + b["orphans"]) and b["from"][0] != b["to"][0]:
            up.setdefault(b["from"][0], []).append(b)
    for t, cols in tables.items():
        own = [c for c, x in cols.items() if x["kind"] in PERSONAL and x["is"]["distinct_share"] > 0.3 and x["is"]["nulls"] < 0.9]
        keys = [k for k in profile["tables"][t].get("keys") or [] if set(k) <= set(cols)]
        single = sorted((k for k in keys if len(k) == 1), key=lambda k: (cols[k[0]]["kind"] != "key", k))
        shared = [k for k in keys if any(cols[c]["kind"] in PERSONAL for c in k)]
        if own:
            best = max(own, key=lambda c: (cols[c]["kind"] == "mail", cols[c]["is"]["distinct_share"]))
            roots[t] = (single or shared or [[best]])[0]
        elif single and any(x["part"] in ("first", "last") for x in cols.values()):
            roots[t] = single[0]
    for t, cols in tables.items():
        by = (profile["tables"][t].get("persons") or {}).get("by")
        if by in cols and (cols[by]["kind"] in PERSONAL or set(kinds.words(by)) & PEOPLE):
            if parent := next((b["to"] for b in up.get(t, []) if b["from"][1:] == [by]), None):
                roots.setdefault(parent[0], parent[1:])
            else:
                roots[t] = [by]

    def leads(t, seen):
        return any(b["to"][0] in roots or b["to"][0] not in seen and leads(b["to"][0], seen | {t}) for b in up.get(t, []) if b["to"][0] != t)

    for t in sorted(roots, key=lambda t: sum(x["kind"] in PERSONAL for x in tables[t].values())):
        mine = roots.pop(t)
        if not leads(t, {t}):
            roots[t] = mine

    plain = lambda c, x="": f"lower(trim({x}{_q(c)}::VARCHAR))"
    # two tables with a customer number and no table of customers: the same number is the same person
    named = lambda t: tables[t][roots[t][0]]["group"] if not tables[t][roots[t][0]]["kind"] in ("key", *PERSONAL) else t
    who = lambda t, columns: _lit(named(t) + ":") + "".join(f" || '/' || {plain(c)}" for c in columns)

    def find(t, seen):
        """SELECT with person_, and the table of persons it leads to; None when there is no person."""
        view = job["views"][t]
        if t in roots:
            return f"SELECT *, {who(t, roots[t])} AS person_ FROM {view}", t
        some = []
        for b in up.get(t, []):
            p, *pcols = b["to"]
            if p in roots and sorted(pcols) == sorted(roots[p]):
                there = dict(zip(pcols, b["from"][1:]))
                some.append((False, b, f"SELECT *, {who(p, [there[c] for c in roots[p]])} AS person_ FROM {view}", p))
            elif p not in seen and (above := find(p, seen | {t})):
                on = " AND ".join(f"{plain(x, 'a_.')} = k{i}_" for i, x in enumerate(b["from"][1:]))
                keys = ", ".join(f"{plain(x)} AS k{i}_" for i, x in enumerate(pcols))
                names = ", ".join(f"k{i}_" for i in range(len(pcols)))
                lost = " || '/' || ".join(plain(x, "a_.") for x in b["from"][1:])
                some.append((True, b, f"SELECT a_.*, CASE WHEN found_ THEN p_ ELSE {_lit(p + '?')} || {lost} END AS person_ FROM {view} a_ LEFT JOIN "
                                      f"(SELECT {keys}, min(person_) AS p_, true AS found_ FROM ({above[0]}) GROUP BY {names}) b_ ON {on}", above[1]))
        # a treatment belongs to the stay it lies in, not to the doctor: the link whose dates hang together, then the one to more persons
        return min(some, key=lambda s: (s[1]["nulls"] > 0.5, not s[1].get("time_order"), -rows[s[3]], s[0], -s[1]["found"]))[2:] if some else None

    group = _joined((b["from"][0], b["to"][0]) for b in between)           # tables that belong together share the move of dates without a person
    for t, view in job["views"].items():
        sql, root = find(t, {t}) or (f"SELECT *, NULL::VARCHAR AS person_ FROM {view}", None)
        job["tables"][t] = {"sql": sql, "root": root, "together": group(t)}
    _hangs(job)


def _hangs(job):
    """Names and places hang on the person as well: a code for each single word would show the frequent surnames. Where a name
    or mail joins tables of different persons, such as the doctor of a stay, the whole name decides, so that it still joins."""
    tables, root = job["cols"], {t: x["root"] for t, x in job["tables"].items()}
    links = lambda t, c: [y for pair in job["links"] if (t, c) in pair for y in pair if y != (t, c)]
    pairs = {t: _pair(cols) for t, cols in tables.items()}
    for t, cols in tables.items():
        for name, c in cols.items():
            if c["way"] == "address" or c["part"] == "zip" and c["way"] == "code":
                c["hangs"] = "person" if root[t] and all(root[o] == root[t] for o, _ in links(t, name)) else None
            elif name in pairs[t]:
                c["hangs"] = "names"
    for r in set(root.values()) - {None}:
        often = lambda c: c["is"]["distinct_share"] > .3
        mine = [c for c, x in tables[r].items() if c in pairs[r] or x["way"] == "name" and (often(x) or x["part"] in ("first", "last") and not pairs[r]) or x["way"] == "mail" and often(x)]
        same = {tables[r][c]["linked"] for c in mine}
        family = [(t, c) for t, cols in tables.items() if root[t] == r for c, x in cols.items() if x["linked"] in same and x["way"] in ("name", "mail")]
        joins = [(o, tables[r][c]["is"]["distinct_share"] == 1) for c in mine for o, _ in links(r, c)] + [(o, True) for x in family for o, _ in links(*x)]
        for t, c in family:
            if all(root[o] == r and one for o, one in joins) or not links(t, c) and not tables[t][c].get("hangs") and tables[t][c]["part"] in ("first", "last"):
                tables[t][c]["hangs"] = "person"


def _pair(cols):
    """The columns of the first and the last name of a table that has both."""
    found = [next((c for c, x in cols.items() if x["way"] == "name" and x["part"] == part), None) for part in ("first", "last")]
    return found if all(found) else []


# --- values that tell about few persons ---

def _rare(job):
    """Which values of categories may stay: those of `least` rows and `least` persons that an anonymised profile shows too (safety.may_stay).
    Gives the persons (as hash) who are alone in a value: {(table, column): {value: person}}."""
    good, bad, alone, con = {}, {}, {}, job["work"]
    for t, cols in job["cols"].items():
        fixed = [c for c, x in cols.items() if x["way"] == "kept" and x["fam"] in ("int", "dec", "float") and x["kind"] in NUMBERS and 1 < x["is"].get("distinct", 99) <= 50]
        some = [c for c, x in cols.items() if x["way"] == "category"] + (fixed if job["tables"][t]["root"] else [])
        if not some:
            continue
        # the way to the person can be a join of joins: walk it once for each table, not for each column
        con.execute(f"""CREATE OR REPLACE TEMP TABLE rare_ AS SELECT {', '.join(f'{_q(c)} AS c{i}' for i, c in enumerate(some))},
            CASE WHEN person_ IS NOT NULL THEN hash(person_) END AS person_ FROM ({job['tables'][t]['sql']})""")
        for i, c in enumerate(some):
            x = cols[c]
            text = x["fam"] == "text"
            asked = con.execute(f"""SELECT {f'lower(trim(c{i}))' if text else f'c{i}::DOUBLE'}, count(*), approx_count_distinct(person_), count(person_), mode(c{i}{'::VARCHAR' if text else '::DOUBLE'}),
                CASE WHEN min(person_) = max(person_) AND count(person_) = count(*) THEN min(person_) END FROM rare_ WHERE c{i} IS NOT NULL GROUP BY 1""")
            hidden, all_rows = {}, 0
            while found := asked.fetchmany(10_000):
                for value, rows, persons, known, usual, one in found:
                    all_rows += rows
                    if one is not None and (text or rows >= job["least"]):
                        hidden[value] = one
                    if x["way"] == "category":
                        rare = rows < job["least"] or known * 2 >= rows and persons < job["least"] or value in job["known"].get((t, c), ()) or value not in job["stay"][t, c]
                        (bad if rare else good).setdefault(x["group"], {})[value] = usual
            if len(hidden) <= max(3, all_rows / 1000):    # a column of many rare values makes nobody special
                alone[t, c] = hidden
        con.execute("DROP TABLE rare_")
    for cols in job["cols"].values():
        for x in cols.values():
            x["allowed"] = {k: v for k, v in good.get(x["group"], {}).items() if k not in bad.get(x["group"], {})}
            if x["way"] == "category" and x["fam"] == "text" and not x["allowed"]:          # names, or nothing frequent: a code for each value
                x["way"] = "hidden"
    return {k: v for k, v in alone.items() if v}


# --- how far the dates move ---

def _steps(job):
    """Every person has a step, the same for all dates in all tables. A date whose real value others know would give it away:
    - a birth date is known to many, so it has a step of its own;
    - days on the first, the last or another fixed day of the month fit only one step: they move by whole months;
    - few days that are the same for all, such as an export or a payday, move by one step for the whole column;
    - a year or month in a column of its own is worked out again from the moved date."""
    found = {}
    for t, cols in job["cols"].items():
        for name, c in cols.items():
            if not c["way"].startswith("moved"):
                continue
            use, months = ("birth", 0) if c["kind"] == "birth_date" else ("person", 0)
            if job["tables"][t]["root"] and "unit" not in c:
                x = read_sql(name, c["is"])
                days = job["con"].execute(f"SELECT date_diff('day', DATE '1970-01-01', ({x})::DATE) AS day, count(*) AS n FROM {job['views'][t]} WHERE isfinite({x}) GROUP BY 1 ORDER BY 1").fetchnumpy()
                day, n = np.asarray(days["day"], np.int64), np.asarray(days["n"], np.int64)
                fine = ~(_still(day) | _odd(day, c))
                common, months = _pattern(day[fine], n[fine], job["least"])
                use = "column" if common and use != "birth" else use
            if job["given"] and use != "birth":
                use, months = "given", 0
            old = found.get(c["linked"], ("", 0))
            order = ("", "person", "column", "given", "birth")
            found[c["linked"]] = max(old[0], use, key=order.index), max(old[1], months)
    for t, cols in job["cols"].items():
        for name, c in cols.items():
            if c["way"].startswith("moved"):
                c["step"] = found[c["linked"]]
        _follow(job, t, cols)


def _pattern(day, n, least):
    """(the same few days for all, days of the month that stand out)"""
    if not len(day):
        return False, 0
    date = day.astype("datetime64[D]")
    month = date.astype("datetime64[M]")
    place, last = (date - month).astype(int), (date + np.timedelta64(1, "D")).astype("datetime64[M]") > month
    rows, regular = n.sum(), 0
    for some in [last, *(place == p for p in np.unique(place))]:
        if n[some].sum() >= max(5, .15 * rows) and len(np.unique(month[some])) >= 3:
            regular = 1
    weeks, weekdays = (day[-1] - day[0]) // 7 + 1, len(np.unique(day % 7))
    return bool(rows >= least * len(day) and (len(day) <= 5 or len(day) < .5 * weeks * weekdays)), regular


def _follow(job, t, cols):
    """Columns that are the year, month … of a moved date."""
    moved = [c for c, x in cols.items() if "step" in x and "unit" not in x]
    asked = []
    for name, c in cols.items():
        values = [v for _, v in (c["is"].get("numbers") or {}).get("quantiles") or []] or [v for v, _ in c["is"].get("values") or []]
        if c["fam"] == "int" and c["way"] in ("kept", "category") and values and all(isinstance(v, (int, float)) for v in values):
            low, high = min(values), max(values)
            parts = [k for k, a, b in (("year", 1900, 2100), ("year and month", 190001, 210012), ("quarter", 1, 4), ("month", 1, 12), ("week", 1, 53), ("day", 1, 31), ("day of the year", 1, 366)) if a <= low and high <= b]
            asked += [(name, d, PART[p]) for d in moved for p in parts]
        elif c["fam"] == "text" and c["way"] in ("category", "code") and any(re.fullmatch(r"9999|9999[-/.]99|99[-/.]9999", p) and s > .5 for p, s in (c["is"].get("text") or {}).get("patterns") or []):
            asked += [(name, d, "strftime({}, " + _lit(f) + ")") for d in moved for f in ("%Y", "%Y-%m", "%Y/%m", "%Y.%m", "%m-%Y", "%m/%Y", "%m.%Y")]
    for i in range(0, len(asked), 200):
        some = asked[i:i + 200]
        shares = job["con"].execute(f"SELECT {', '.join(f'coalesce(avg(({_q(name)} = {part.format(read_sql(d, cols[d]['is']))})::INT), 0)' for name, d, part in some)} FROM (SELECT * FROM {job['views'][t]} LIMIT 20000)").fetchone()
        for (name, d, part), share in zip(some, shares):
            if share > .98 and cols[name]["way"] != "follows":
                cols[name] |= {"way": "follows", "after": (list(cols).index(d), part)}


# --- persons who stand out by their amounts ---

def _stand_out(job, profile, between, alone):
    """Who is known by the size of the amounts, or alone in a category, gets one secret factor on all amounts in all tables.
    Prices are multiplied and rounded; totals are worked out again by the rules of the profile, so that lines, header and
    payments still fit to the cent. Gives what the user has to know."""
    tables, con = job["cols"], job["work"]
    money = {t: [c for c, x in cols.items() if x["kind"] == "amount" and x["way"] in ("kept", "number as text") and x["is"].get("distinct", 99) >= job["least"]]
             for t, cols in tables.items() if job["tables"][t]["root"]}
    rules = {t: _rules(profile, t, money[t]) for t in money}
    for t in money:                                       # a tariff, such as a fee by weight, tells nothing about the person
        money[t] = [c for c in money[t] if not any(not r["when"] and not _uses(r) & set(money[t]) for r in rules[t].get(c, []))]
        rules[t] = {c: some for c, some in rules[t].items() if c in money[t]}
    who = set()
    for t, columns in money.items():
        if columns:
            who |= _far_above(con, job["tables"][t]["sql"], columns, tables[t])
    if any(money.values()):
        who |= {p for found in alone.values() for p in found.values()}
    if not who:
        return []
    con.execute("CREATE OR REPLACE TEMP TABLE factors_ (who UBIGINT, f_ DOUBLE)")
    con.executemany("INSERT INTO factors_ VALUES (?, ?)", [(p, round(.35 + .45 * (_hash(job, "factor", p) % 10 ** 6) / 10 ** 6, 4)) for p in sorted(who)])
    order, sums = _order(between, money, rules)
    lost, touched, near, big = [], [], [], {t: f"big{i}_" for i, t in enumerate(order)}
    for t in order:
        # a rate that one person alone has, such as the tax of a country, names this person as well
        swap = {c: alone[t, c] for c in tables[t] if (t, c) in alone and tables[t][c]["way"] == "kept"}
        _multiply(job, t, money[t], swap, big[t])
        _again(job, t, money[t], rules[t], sums, big)
        lost += _broken(job, t, rules[t], sums, big)
        near += [f"{t}.{c}" for c in swap]
        touched += [f"{t}.{c}" for c in money[t]] if con.execute(f"SELECT count(*) FROM {big[t]}").fetchone()[0] else []
        columns = ", ".join(f"{_back(c, tables[t][c])} AS {_q(c)}" if c in money[t] or c in swap else _q(c) for c in tables[t])
        job["tables"][t]["sql"] = (f"SELECT * FROM ({job['tables'][t]['sql']}) WHERE person_ IS NULL OR hash(person_) NOT IN (SELECT who FROM factors_) "
                                   f"UNION ALL SELECT {columns}, person_ FROM {big[t]}")
    prices = sorted({".".join(c["column"]) for c in profile.get("cases") or [] if c["column"][0] in money and c["column"][1] in money[c["column"][0]] and any("equals" in x for x in c["cases"])})
    return [f"{len(who)} person{'s' * (len(who) > 1)} stand{'s' * (len(who) == 1)} out by the amounts or alone in a category: their amounts were multiplied by a secret factor, one for each person. Columns: {_list(touched)}.",
            "Whoever knows one real price, fee or total of such a person has the factor, and with it all amounts of this person."
            + (f" Prices that also stand in another table show it at once: {_list(prices)}." if prices else ""),
            *([f"A number that one of them alone had became the nearest one that others have: {_list(near)}."] if near else []),
            *([f"For these persons no longer exact: {'; '.join(lost)}."] if lost else ["For these persons all sums that the profile knows still fit."]),
            "Limits, such as free shipping from an amount on, may no longer hold for them. --exact-amounts keeps the real amounts."]


def _list(names, most=12):
    most = most or len(names)
    return ", ".join(names[:most]) + (f" and {len(names) - most} more" if len(names) > most else "")


def _far_above(con, sql, columns, cols):
    """Persons (as hash) with a large share of a total, or among the first five with a gap below them: half as much again as the next one."""
    out = set()
    values = ", ".join(f"sum(abs({x})) FILTER (isfinite({x})) AS s{i}, max(abs({x})) FILTER (isfinite({x})) AS m{i}" for i, x in enumerate(f"({read_sql(c, cols[c]['is'])})::DOUBLE" for c in columns))
    con.execute(f"CREATE OR REPLACE TEMP TABLE persons_ AS SELECT hash(person_) AS who, {values} FROM ({sql}) WHERE person_ IS NOT NULL GROUP BY 1")
    for i in range(len(columns)):
        for x in (f"s{i}", f"m{i}"):
            total, n = con.execute(f"SELECT sum({x}), count({x}) FROM persons_").fetchone()
            first = con.execute(f"SELECT who, {x} FROM persons_ WHERE {x} > 0 ORDER BY 2 DESC, 1 LIMIT 21").fetchall()
            gaps = [k for k in range(1, min(6, len(first))) if first[k - 1][1] >= 1.5 * first[k][1]]
            out |= {p for p, _ in first[:max(gaps, default=0)]}
            out |= {p for p, v in first if x[0] == "s" and v >= max(.05, 3 / n) * total}
    con.execute("DROP TABLE persons_")
    return out


def _uses(rule):
    return {x for term in rule["terms"] for x in term if isinstance(x, str) and x not in ("*", "-")}


def _rules(profile, t, money):
    """{column: rules that give it}. Two rules may not need each other: the first one counts."""
    out, within = {}, profile["tables"][t].get("within") or {}
    found = [{"column": r["column"], "terms": r["equals"], "text": r["text"], "tolerance": r["tolerance"] + 1e-6, "when": k == "sums_when"}
             for k in ("sums", "sums_when") for r in sorted(within.get(k) or [], key=lambda r: -r["share"] * r["rows"]) if r["column"] in money]
    found += [{"column": r["column"], "terms": [[r["adds"]]], "text": f"running total of {r['adds']}", "tolerance": .0051, "when": False, "running": r} for r in within.get("running") or [] if r["column"] in money]

    def leads(a, b):
        return a == b or any(leads(x, b) for r in out.get(a, []) for x in _uses(r))

    for r in found:
        if not any(leads(x, r["column"]) for x in _uses(r)):
            out.setdefault(r["column"], []).append(r)
    return out


def _order(between, money, rules):
    """(tables in the order they are worked out, sums between them). `up`: the total of the parent is the sum of its rows.
    `down`: the total has a rule of its own, so the rows are fitted to it."""
    sums, needs = [], {t: set() for t in money}

    def reaches(a, b):
        return a == b or any(reaches(x, b) for x in needs[a])

    for b in between:
        child, parent = b["from"][0], b["to"][0]
        for s in [*(b.get("sums") or []), *(b.get("sums_when") or [])]:
            x = {"child": child, "parent": parent, "keys": list(zip(b["from"][1:], b["to"][1:])), "part": s["child"], "total": s["parent"]}
            if s["how"] != "sum" or child not in money or parent not in money or s["child"] not in money[child] or s["parent"] not in money[parent] or x | {"way": "up"} in sums or x | {"way": "down"} in sums:
                continue
            if s["parent"] not in rules[parent] and not reaches(child, parent):
                needs[parent].add(child)
                sums.append(x | {"way": "up"})
                rules[parent][s["parent"]] = []           # has its rule now
            elif s["child"] not in rules[child] and not reaches(parent, child):
                needs[child].add(parent)
                sums.append(x | {"way": "down"})
    order = []
    while len(order) < len(money):
        order += [t for t in money if t not in order and needs[t] <= set(order)]
    return order, sums


def _digits(c):
    facts = c["is"].get("numbers") or {}
    found = c["digits"] if c["fam"] == "dec" else 0 if c["fam"] == "int" else (c["is"].get("read_as") or {}).get("digits") or facts.get("decimals")
    return found if found is not None and (c["fam"] in ("dec", "int") or found <= 6) else 2


def _multiply(job, t, money, swap, big):
    """The rows of these persons with the old and the new number of each column: "old amount", "new amount"."""
    cols, extra = job["cols"][t], []
    for c in [*money, *swap]:
        old = f"({read_sql(c, cols[c]['is'])})::DOUBLE"
        new = f"round({old} * f_, {_digits(cols[c])})"
        if c in swap:                                     # the nearest value that others have too
            rest = f"SELECT DISTINCT {old} AS v FROM ({job['tables'][t]['sql']}) WHERE {old} NOT IN ({', '.join(map(repr, swap[c]))})"
            new = f"CASE WHEN {old} IN ({', '.join(map(repr, swap[c]))}) THEN coalesce((SELECT arg_min(v, abs(v - {old})) FROM ({rest})), {old}) ELSE {old} END"
        extra += [f"{old} AS {_q('old ' + c)}", f"{new} AS {_q('new ' + c)}"]
    job["work"].execute(f"CREATE OR REPLACE TEMP TABLE {big} AS SELECT s_.*, f_{''.join(', ' + x for x in extra)} FROM ({job['tables'][t]['sql']}) s_ JOIN factors_ ON who = hash(person_)")


def _formula(job, t, rule, big, side):
    """The sum of the terms, from the old or the new numbers."""
    there = {r[0] for r in job["work"].execute(f"DESCRIBE {big}").fetchall()}
    of = lambda x: _q(f"{side} {x}") if f"{side} {x}" in there else f"({read_sql(x, job['cols'][t][x]['is'])})::DOUBLE" if isinstance(x, str) else repr(float(x))
    return " + ".join(f"({'-' if term[0] == '-' else ''}{' * '.join(of(x) for x in term if x not in ('*', '-'))})" for term in rule["terms"])


def _sum_of_rows(s, big):
    """For each parent row the sum of its rows, old and new."""
    keys = [f"lower(trim({_q(a)}::VARCHAR))" for a, _ in s["keys"]]
    return f"SELECT {', '.join(f'{k} AS k{i}' for i, k in enumerate(keys))}, sum({_q('old ' + s['part'])}) AS o, sum({_q('new ' + s['part'])}) AS n FROM {big[s['child']]} GROUP BY ALL"


def _match(s, parent, child):
    return " AND ".join(f"lower(trim({parent}.{_q(b)}::VARCHAR)) = {child(i, a)}" for i, (a, b) in enumerate(s["keys"]))


def _again(job, t, money, rules, sums, big):
    """Totals from their parts. Only where the rule held before: a wrong total stays a wrong one."""
    con, cols, table = job["work"], job["cols"][t], big[t]
    for s in (s for s in sums if s["way"] == "down" and s["child"] == t):
        old, new, digits, there = _q("old " + s["part"]), _q("new " + s["part"]), _digits(cols[s["part"]]), big[s["parent"]]
        keys = ", ".join(f"c_.{_q(a)}" for a, _ in s["keys"])
        # payments and refunds on their own: each side adds up to the total, the biggest row takes the cents that are over
        con.execute(f"""UPDATE {table} SET {new} = round({new} + over_, {digits}) FROM (
            SELECT c_.rowid AS row_, sign({old}) * abs(p_.{_q('new ' + s['total'])}) - sum({new}) OVER one AS over_, abs(sum({old}) OVER one) - abs(p_.{_q('old ' + s['total'])}) AS off_,
                   row_number() OVER (one ORDER BY abs({old}) DESC, c_.rowid) AS place_
            FROM {table} c_ JOIN {there} p_ ON {_match(s, 'p_', lambda i, a: f'lower(trim(c_.{_q(a)}::VARCHAR))')} WINDOW one AS (PARTITION BY {keys}, sign({old}))) x_
            WHERE row_ = {table}.rowid AND place_ = 1 AND abs(off_) <= .0051""")
    todo = [c for c in money if c in rules]
    while todo:
        ready = [c for c in todo if not any(x in todo and x != c for r in rules[c] for x in _uses(r))]
        for c in ready:
            old, new, digits = _q("old " + c), _q("new " + c), _digits(cols[c])
            for s in (s for s in sums if s["way"] == "up" and s["parent"] == t and s["total"] == c):
                con.execute(f"UPDATE {table} SET {new} = round(n, {digits}) FROM ({_sum_of_rows(s, big)}) c_ WHERE {_match(s, table, lambda i, a: f'c_.k{i}')} AND abs({old} - o) <= .0051")
            cases = ""
            for r in rules[c]:
                if how := r.get("running"):
                    span = f"OVER (PARTITION BY {', '.join(map(_q, how['per'])) or '1'} ORDER BY {', '.join(map(_q, how['by']))}, rowid ROWS UNBOUNDED PRECEDING)"
                    both = ", ".join(f"sum({_formula(job, t, r, table, side)}) {span} AS {side}" for side in ("old", "new"))
                    con.execute(f"UPDATE {table} SET {new} = round(round(({old} - r_.old) * f_, {digits}) + r_.new, {digits}) FROM (SELECT rowid AS row_, {both} FROM {table}) r_ WHERE row_ = {table}.rowid")
                else:
                    cases += f" WHEN abs({old} - ({_formula(job, t, r, table, 'old')})) <= {r['tolerance']} THEN round({_formula(job, t, r, table, 'new')}, {digits})"
            if cases:
                con.execute(f"UPDATE {table} SET {new} = CASE{cases} ELSE {new} END")
        todo = [c for c in todo if c not in ready]


def _broken(job, t, rules, sums, big):
    """Rules that held for these persons before and do not now, with the number of rows."""
    con, out, table = job["work"], [], big[t]
    count = lambda sql: con.execute(sql).fetchone()
    for c, some in rules.items():
        for r in some:
            if "running" not in r:
                held, lost = count(f"""SELECT count(*), count(*) FILTER (abs({_q('new ' + c)} - ({_formula(job, t, r, table, 'new')})) > {r['tolerance']}) FROM {table}
                    WHERE abs({_q('old ' + c)} - ({_formula(job, t, r, table, 'old')})) <= {r['tolerance']}""")
                out += [f"{t}.{c} = {r['text']} in {lost} of {held} rows"] if lost else []
    for s in sums:
        if t == (s["parent"] if s["way"] == "up" else s["child"]):
            held, lost = count(f"""SELECT count(*), count(*) FILTER (abs(abs(n) - abs({_q('new ' + s['total'])})) > .0051) FROM ({_sum_of_rows(s, big)}) c_ JOIN {big[s['parent']]} p_
                ON {_match(s, 'p_', lambda i, a: f'c_.k{i}')} WHERE abs(o - {_q('old ' + s['total'])}) <= .0051""")
            out += [f"{s['parent']}.{s['total']} = sum of {s['child']}.{s['part']} in {lost} of {held} rows"] if lost else []
    return out


def _back(name, c):
    """The new number in the type or text of its column."""
    new = f"({_q('new ' + name)} + 0)"
    if c["is"].get("read_as"):
        return f"CASE WHEN {new} IS NULL THEN {_q(name)}::VARCHAR ELSE {write_sql(new, c['is'])} END"
    return f"CASE WHEN isfinite({new}) THEN {new} ELSE {_q(name)} END::{c['duck']}"


# --- what the user has to know ---

def _notes(job):
    ways, out = {}, []
    for t, cols in job["cols"].items():
        for name, c in cols.items():
            way = "numbers" if c["way"] in ("kept", "number as text") and (c["kind"] in NUMBERS or c["kind"] == "health") else c["way"]
            way = "words" if way == "category" and c["fam"] == "text" and c["allowed"] else way
            way = "one step" if c.get("step", [""])[0] == "column" else way
            way = "months" if way.startswith("moved") and c["step"][1] else way
            way = "open names" if way == "name" and c["part"] in ("first", "last") and c.get("hangs") == "names" and not job["tables"][t]["root"] or c["part"] == "zip" and way == "code" and not c.get("hangs") else way
            ways.setdefault(way, []).append(f"{t}.{name}")
    if "words" in ways:
        out.append(f"Real words stay in these columns, read through them: {_list(ways['words'], None)}.")
    if "numbers" in ways:
        out.append(f"Real numbers stay in: {_list(ways['numbers'], None)}.")
    shape = [f"{t}.{n}" for t, cols in job["cols"].items() for n, c in cols.items() if c["way"] == "number code" and "name" not in (c["is"].get("why") or "") and len(c.get("members") or []) < 2]
    if shape:
        out.append(f"Replaced by codes because of their shape, not of their name: {_list(shape, None)}. --keep leaves a column that is a price or a measure.")
    lonely = [t for t, x in job["tables"].items() if not x["root"] and any("step" in c for c in job["cols"][t].values())]
    if any("step" in c for cols in job["cols"].values() for c in cols.values()) and not job["given"]:
        out.append("The dates of a person move together: whoever knows one real date of a person, or the day a price changed, has the others. Birth dates move on their own.")
    if lonely and not job["given"]:
        out.append(f"No person is known in {_list(lonely)}: all their dates move by the same number of days.")
    if "one step" in ways:
        out.append(f"The same few days for all, so they move by one step for the whole column: {_list(ways['one step'])}.")
    if "months" in ways:
        out.append(f"Fixed days of the month, so they move by whole months: {_list(ways['months'])}.")
    if "open names" in ways:
        out.append(f"Frequent names and postcodes can be guessed by their share, because no person is known beside them: {_list(ways['open names'])}.")
    if numbers := [f"{t}.{n}" for t, cols in job["cols"].items() for n, c in cols.items() if c["way"] == "moved as number"]:
        out.append(f"Times in numbers, so they move like the dates: {_list(numbers, None)}.")
    if job["given"]:
        out.append(f"Given links: all times of all tables move by the same number of weeks, birth dates on their own. {links.WEAK}")
        if single := [f"{t}.{n}" for t, cols in job["cols"].items() for n, c in cols.items() if c["way"] == "given" and c["fam"] in ("int", "dec", "float")
                      and not any((t, n) in some for some in job["given"]["groups"].values()) and (t, n) not in job["given"]["inside"]]:
            out.append(f"Taken for ids though no group names them: {_list(single, None)}. Put a duration, a count or a price into keep.")
        if lost := [f"{t}.{n}" for t, cols in job["cols"].items() for n, c in cols.items() if c["way"] == "text"]:
            out.append(f"Free texts that no list names became invented words, and links in them are gone: {_list(lost, None)}. Put them into inside to keep the links.")
        if other := links.other_times(job["side"], job["views"], job["given"]):
            out.append(f"Texts of inside hold what looks like times in forms that do not move, such as 03/02/2026, 2026-03 or seconds since 1970. Their digits became other ones, so they fit no time any more: {', '.join(f'{c} ({n:,} texts)' for c, n in other)}.")
        if blank := [f"{t}.{n}" for t, cols in job["cols"].items() for n, c in cols.items() if c["way"] == "blank"]:
            out.append(f"Lists and other nested columns that no group names are empty: {_list(blank, None)}.")
    return out + job["notes"]


# --- the secret functions ---

def _hash(job, use, value):
    """64 secret bits for a text."""
    return int.from_bytes(hashlib.blake2b(f"{use}\0{value}".encode("utf-8", "surrogatepass"), key=job["secret"], digest_size=8).digest(), "little")


@lru_cache(maxsize=96)
def _numbers(secret, use, n):
    return np.frombuffer(hashlib.shake_256(secret + use.encode()).digest(n * 8), np.uint64)


def scramble(secret, use, limbs, sizes):
    """Another order of all numbers that `limbs` can hold (each below its size, at most 65,536): different ones stay
    different. Every round adds to one limb a random number that hangs on all the others."""
    if len(sizes) == 1:
        return [np.argsort(_numbers(secret, use + f"/{sizes[0]}", sizes[0]), kind="stable").astype(np.uint64)[limbs[0]]]
    limbs = list(limbs)
    begin = np.uint64(int.from_bytes(hashlib.blake2b(repr((use, sizes)).encode(), key=secret, digest_size=8).digest(), "little"))
    for r in range(6):
        for j, size in enumerate(sizes):
            h = np.full(len(limbs[0]), begin ^ np.uint64(r * 64 + j))
            for k in range(len(sizes)):
                if k != j:
                    table = _numbers(secret, use.split("|")[0] + f"/{r % 3}/{k % 8}", 65536)
                    h = table[((h >> np.uint64(16)) ^ h ^ limbs[k]) & np.uint64(0xFFFF)] + h
            limbs[j] = (limbs[j] + (h >> np.uint64(20)) % np.uint64(size)) % np.uint64(size)
    return limbs


def _parts(count, most=65536):
    """Bits, or digits, in even parts."""
    k = -(-count // most)
    return [count // k + (i < count % k) for i in range(k)]


def code_numbers(job, c, data):
    """Whole numbers: every number below 2^bits gives another one below it, so the size of an id tells nothing either.
    Bigger ones stay below the limit of the column, and the ones above that among themselves: always the same code for the same number."""
    v = data.astype(np.int64)
    negative = v < 0
    x = np.where(negative, ~v, v).astype(np.uint64)

    def turn(x, bits):
        widths = _parts(bits, 16)
        limbs, rest = [], x
        for w in widths:
            limbs.append(rest & np.uint64((1 << w) - 1))
            rest = rest >> np.uint64(w)
        out = np.zeros(len(x), np.uint64)
        for w, limb in zip(widths[::-1], scramble(job["secret"], c["group"] + "|number", limbs, [1 << w for w in widths])[::-1]):
            out = out << np.uint64(w) | limb
        return out

    small, limit = 1 << c["bits"], c["limit"]
    out = np.zeros(len(x), np.uint64)
    for low, high in ((0, small), (small, limit), (max(small, limit), 1 << 63)):
        todo = np.flatnonzero((x >= np.uint64(low)) & (x < np.uint64(high)))
        now = x[todo]
        while len(todo):                                      # again until it lies between the same two borders
            now = turn(now, (high - 1).bit_length())
            done = (now >= np.uint64(low)) & (now < np.uint64(high))
            out[todo[done]] = now[done]
            todo, now = todo[~done], now[~done]
    out = out.astype(np.int64)
    return np.where(negative, ~out, out)


def code_texts(job, c, values):
    """Codes in the same pattern: digits stay digits, letters stay letters, other signs stay. A pattern that only few
    values have is replaced by the usual one with six more digits."""
    out = np.empty(len(values), object)
    if not len(values):
        return pa.array([], pa.string())
    kinds = np.zeros(256, np.uint8)
    kinds[48:58], kinds[65:91], kinds[97:123] = 1, 2, 3
    usual = c["shapes"]
    raw = [v.encode() if v.isascii() and "\0" not in v and len(v) <= 40 else None for v in values]
    lengths = np.array([len(r) if r else 0 for r in raw])
    for length in np.unique(lengths):
        spots = np.flatnonzero(lengths == length)
        if not length:
            continue
        table = np.frombuffer(b"".join(raw[i] for i in spots), np.uint8).reshape(len(spots), length).copy()
        keep = len(c["prefix"]) if 0 < len(c["prefix"]) < length else 0
        fixed = (table[:, :keep] == np.frombuffer(c["prefix"].encode()[:keep], np.uint8)).all(1) if keep and c["prefix"].isascii() else np.zeros(len(spots), bool)
        shape = kinds[table]
        signs = np.where(shape == 0, table, shape)
        signs = np.concatenate([fixed[:, None].astype(np.uint8), signs], 1)
        known, which = np.unique(signs, axis=0, return_inverse=True)
        for i, sign in enumerate(known):
            rows = np.flatnonzero(which.ravel() == i)
            text = "".join({1: "9", 2: "A", 3: "a"}.get(int(b), chr(b)) for b in sign[1:])
            if usual and text not in usual:
                continue
            start = keep if sign[0] else 0
            places = [p for p in range(start, length) if sign[p + 1] in (1, 2, 3)]
            if not places:
                if usual:
                    out[spots[rows]] = [raw[spots[r]].decode() for r in rows]
                continue
            base = [10 if sign[p + 1] == 1 else 26 for p in places]
            first = [{1: 48, 2: 65, 3: 97}[int(sign[p + 1])] for p in places]
            parts, a = [], 0
            for size in _split(base):
                parts.append(range(a, a + size))
                a += size
            limbs, sizes = [], []
            for part in parts:
                limb = np.zeros(len(rows), np.uint64)
                for j in part:
                    limb = limb * np.uint64(base[j]) + (table[rows, places[j]] - np.uint8(first[j])).astype(np.uint64)
                limbs.append(limb)
                sizes.append(int(np.prod([base[j] for j in part])))
            new = table[rows]
            for part, limb in zip(parts, scramble(job["secret"], f"{c['group']}|{start}{text}", limbs, sizes)):
                for j in reversed(part):
                    new[:, places[j]] = first[j] + limb % np.uint64(base[j])
                    limb = limb // np.uint64(base[j])
            out[spots[rows]] = fakes.to_text(new).to_pylist()
    odd = [i for i in range(len(values)) if out[i] is None]
    if odd:                                               # rare patterns, long texts, letters that are not ASCII
        pattern = (usual[0] if usual else "Aaaaaa") + "999999"
        bits = np.array([_hash(job, c["group"] + "|odd", values[i]) for i in odd], np.uint64)
        prefix = c["prefix"] if c["prefix"].isascii() and len(c["prefix"]) < len(pattern) - 6 else ""
        out[odd] = fakes.fill(pattern, bits % np.uint64(fakes.capacity(pattern, prefix)), (bits >> np.uint64(2)).astype(np.int64), prefix).to_pylist()
    return pa.array(out, pa.string())


def _split(base):
    """How many places go into each limb: together at most 65,536, all of a similar size."""
    parts, size = [0], 1
    whole = np.sum(np.log2(base))
    aim = whole / -(-whole // 13) if whole > 16 else 16   # room for one more place in each limb
    for b in base:
        if size * b > 65536 or np.log2(size) >= aim:
            parts.append(0)
            size = 1
        parts[-1] += 1
        size *= b
    return parts


# --- texts ---

# Vowel signs of Hindi and accents that stand as characters of their own belong to the word: alone at their place they would tell the name.
MARKS = "[" + re.escape("".join(ch for ch in map(chr, range(0x300, 0x10000)) if unicodedata.category(ch) in ("Mn", "Mc", "Me", "Cf"))) + "]"
WORD = rf"[^\W\d_](?:[^\W\d_]|{MARKS})*"


@lru_cache(maxsize=65_536)
def _tokens(text):
    """The words of a name: `Jörg` in a name and `jorg` in a mail are the same."""
    plain = "".join(ch for ch in unicodedata.normalize("NFKD", text.casefold()) if not unicodedata.combining(ch))
    return re.findall(WORD, plain)


def _word(job, token, whole):
    """A made-up name for a name, in the same case. It hangs on the whole name: a code for each single word would show the
    frequent surnames. So Anna Weber stays the same in two columns, in her mail and in every table, but not every Weber."""
    text, turn = "".join(_tokens(token)) + "|" + whole, 0
    while (new := fakes.coin(_hash(job, "name" + "+" * turn, text) % fakes.COINED)).lower() in kinds.FIRST:          # a coined Rosa would look like a real one
        turn += 1
    return new.upper() if token.isupper() and len(token) > 1 else new.lower() if token.islower() else new


def _names(job, value, names="", person=""):
    whole = set(_tokens(value))
    if person:
        whole = ["\0" + person]
    elif whole <= set(_tokens(names)):
        whole = set(_tokens(names))
    whole = " ".join([*sorted(whole), *re.findall(r"\d+", value)])
    digits = iter(str(_hash(job, "digits", whole)).zfill(20) * (len(value) // 20 + 1))         # user17 and user18 are two
    return re.sub(rf"{WORD}|{MARKS}|\d", lambda m: next(digits) if m[0].isdecimal() else _word(job, m[0], whole) if m[0][0].isalpha() else "", unicodedata.normalize("NFC", value))


def _mail(job, value, names="", person=""):
    core = value.strip()
    who = re.findall(WORD, unicodedata.normalize("NFC", core.split("@")[0]))[:3]
    whole = "\0" + person if person else " ".join(sorted({t for w in who for t in _tokens(w)}))
    new = ".".join([_word(job, w, whole).lower() for w in who] or ["mail"]) + str(_hash(job, "mail", core.casefold()) % 10 ** 8) + "@" + fakes.DOMAINS[_hash(job, "domain", core.casefold().split("@")[-1]) % 3]
    return _spaces(value, new.upper() if core.isupper() else new)


def _spaces(old, new):
    return old[:len(old) - len(old.lstrip())] + new + old[len(old.rstrip()):]


def _phone(job, value, c):
    digits = re.sub(r"\D", "", value)
    shape = "".join("9" if ch.isdigit() else ch for ch in value)
    if c["shapes"] and shape not in c["shapes"] or not re.fullmatch(r"[9+()/ .-]*", shape):
        shape = next((s for s in c["shapes"] if "9" in s), "+99 999 9999999")
    n = shape.count("9")
    new = str(_hash(job, "phone", digits or value)).zfill(20)[-max(n - 3, 0):] if n > 5 else str(_hash(job, "phone", digits or value)).zfill(20)[-n:]
    new = iter(((("999" if "+" in shape else "000") + new) if n > 5 else new).rjust(n, "0"))
    return "".join(next(new) if ch == "9" else ch for ch in shape)


def _address(job, value, names, person):
    words = person + "|" + re.sub(r"[\W\d_]+", " ", value).strip().casefold()
    coin = lambda use: fakes.coin(_hash(job, use, words) % fakes.COINED)
    new = coin("street") + "weg " + str(1 + _hash(job, "house", person + value.strip().casefold()) % 999)
    return new if not re.search(r"\d{4,}", value) else new + f", {_hash(job, 'town', person + value) % 100000:05d} " + coin("town")


def _any_zip(job, c, value, person):
    """One of as many postcodes as there are, whichever it was: a frequent one would be known by its share."""
    number = _hash(job, c["group"] + "|zip", person + "|" + value.strip().casefold()) % max(c["many"], 1)
    digits = iter(str(number).zfill(40)[-sum(ch.isdigit() for ch in value.strip()) or 40:])
    return re.sub(r"\d", lambda m: next(digits), value.strip())


def _category(value, c):
    core = value.strip().lower()
    usual = c["allowed"].get(core)
    if usual is None:
        return f"{c['members'][0][1]}_other"               # the same word in linked columns: the parcel goes to the country of the order
    word = usual.strip()
    # faults stay: other case, spaces outside; anything more unusual becomes the usual spelling
    word = next((w for w in (word, word.upper(), word.lower(), word.title()) if w == value.strip()), word)
    return " " * min(1, len(value) - len(value.lstrip())) + word + " " * min(1, len(value) - len(value.rstrip()))


def _texts(job, c, name, values):
    """New values for the different values of a text column. Those that hang on the person come as value, names and person."""
    way = c["way"]
    if c.get("hangs"):
        values = [v.split("\x1f") for v in values]
        if way != "code":
            return pa.array([{"name": _names, "mail": _mail, "address": _address}[way](job, *v) for v in values], pa.string())
        values = [_any_zip(job, c, v[0], v[2]) if v[2] else v[0] for v in values]
    if way == "code":
        return code_texts(job, c, values)
    if way == "text":
        # the exact length of a text can point to it, so it is rounded
        lengths = np.array([len(v) for v in values])
        step = np.maximum(5, 10 ** np.floor(np.log10(np.maximum(lengths, 1))).astype(int) // 2)
        ids = np.array([_hash(job, "text", v) >> 2 for v in values], np.int64)
        return fakes.texts(ids, np.minimum(np.maximum(5, np.round(lengths / step).astype(int) * step), 1_000_000), (c["is"].get("text") or {}).get("language"))
    if way == "uuid":
        bits = [np.array([_hash(job, c["group"] + use, v.lower().strip("{}").replace("-", "")) for v in values], np.uint64) for use in "ab"]
        return fakes.uuids(*bits)
    if way == "iban":
        ids = np.array([_hash(job, "iban", re.sub(r"\s", "", v).upper()) >> 2 for v in values], np.int64)
        return fakes.ibans(None, ids)
    do = {"name": lambda v: _names(job, v), "mail": lambda v: _mail(job, v), "phone": lambda v: _phone(job, v, c), "address": lambda v: _address(job, v, "", ""),
          "ip": lambda v: "10.%d.%d.%d" % tuple(_hash(job, "ip", v).to_bytes(8, "little")[:3]), "url": lambda v: f"https://example.com/{_hash(job, 'url', v) % 16 ** 12:012x}",
          "house": lambda v: str(1 + _hash(job, "house number", v) % 199), "category": lambda v: _category(v, c), "hidden": lambda v: f"{c['members'][0][1]}_{_hash(job, c['group'], v) % 16 ** 8:08x}",
          "number as text": lambda v: v if not re.fullmatch(r"\s*(?:0[\d\s/()-]{6,}|\+[\d\s/()-]{9,})", v) and re.fullmatch(r"\s*[-+]?[\d.,'\u2019\u00a0 ]*\d\s*%?\s*", v) else f"{name}_other"}[way]
    return pa.array([do(v) for v in values], pa.string())


# --- rows ---

def _calm(con, rows):
    """Less memory for DuckDB while the copy is made: 5 million rows stay below 1 GB, and are not slower."""
    before = con.execute("SELECT current_setting('memory_limit'), current_setting('threads')").fetchone()
    size, unit = before[0].split()
    if float(size) * {"KiB": 2 ** -20, "MiB": 2 ** -10, "GiB": 1, "TiB": 1024}.get(unit, 0) > 450 / 1074:
        con.execute("SET memory_limit = '450MB'")
        con.execute(f"SET threads = {min(2, before[1])}")
    try:
        yield from rows
    finally:
        con.execute(f"SET memory_limit = '{before[0]}'")
        con.execute(f"SET threads = {before[1]}")


def _table(job, t):
    cols = job["cols"][t]
    pair = ", ".join(f"{_q(c)}::VARCHAR" for c in _pair(cols))
    names = f"concat_ws(' ', {pair})" if pair else "''"
    types = {n: type_ for n, type_, *_ in job["con"].execute(f"DESCRIBE SELECT * FROM {job['views'][t]}").fetchall()} if job["given"] else {}
    asked, params = [f"{names} AS names_"], [_hash(job, "order", t) >> 1]
    for i, (name, c) in enumerate(cols.items()):
        x = _q(name)
        if c["way"] == "given" or job["given"] and c["fam"] == "other" and c["way"] == "kept":
            x = links.as_text(x, types[name])
        elif c["fam"] == "other" and c["way"] != "kept":
            x = f"{x} IS NULL"
        elif c["way"] == "number code":
            x = f"coalesce(try_cast({x} AS BIGINT), (hash({x}) >> 1)::BIGINT) + CASE WHEN {x} IS NULL THEN NULL ELSE 0 END"
        elif c["fam"] in ("text", "uuid") or c["way"] in ("code", "house"):
            x = f"{x}::VARCHAR"
        asked.append(f"{x} AS c{i}")
        if c["way"] == "moved as text":
            asked.append(f"{read_sql(name, c['is'])} AS read{i}")
    # in two steps: the join to the person and the sort together would need twice the memory
    joined = f"SELECT {', '.join(asked)}, person_, row_number() OVER () AS row_ FROM ({job['tables'][t]['sql']})"
    con, shape = job["work"], schema(cols)
    try:
        con.execute(f"CREATE OR REPLACE TEMP TABLE copy_ AS {joined}")
        # a new order that hangs on the salt: the old one could lead back
        reader = con.sql("SELECT * EXCLUDE (row_) FROM copy_ ORDER BY hash(row_, ?::UBIGINT), row_", params=params)
        reader = reader.to_arrow_reader(BATCH)
        empty = True
        for batch in reader:
            empty = empty and not batch.num_rows
            if batch.num_rows:
                yield t, _batch(job, t, batch, shape)
        if empty:
            yield t, pa.record_batch([pa.array([], f.type) if not pa.types.is_dictionary(f.type) else pa.array([], pa.string()) for f in shape], schema=shape)
        con.execute("DROP TABLE copy_")
    except (duckdb.Error, pa.ArrowException) as e:
        raise Unread(f"Table {t} could not be read ({type(e).__name__}).") from None     # its own text may quote a row


def _batch(job, t, batch, shape):
    cols, out, moves = job["cols"][t], [], {}
    who = {k: pc.fill_null(batch.column(k), "") for k in ("names_", "person_")}
    moved = {}
    for i, c in enumerate(cols.values()):
        if "step" in c:
            if c["step"] not in moves or c["step"][0] == "column":
                moves[c["step"]] = _moves(job, t, batch.column("person_"), c)
            if "unit" not in c:
                moved[i] = _move(batch.column(f"read{i}" if c["way"] == "moved as text" else f"c{i}"), c, moves[c["step"]])
    written = _write(job, cols, batch, moved)
    for i, (name, c) in enumerate(cols.items()):
        old, way = batch.column(f"c{i}"), c["way"]
        if way == "given" or job["given"] and c["fam"] == "other" and way == "kept":
            new = _given(job, c, old, way == "kept", (t, name) in job["given"]["inside"])
        elif way == "kept":
            new = old
        elif way == "blank":
            null = old.to_numpy(zero_copy_only=False).astype(bool)
            new = pa.array([None if no else "{}" for no in null], pa.string()) if pa.types.is_string(c["arrow"]) else to_arrow(np.zeros(len(null)), null, {"arrow": c["arrow"], "fam": "other"})
        elif i in written:
            new = written[i]
        elif way == "moved":
            new = moved[i]
        elif way == "moved as number":
            new = _move_number(old, c, moves[c["step"]], f"{t}.{name}")
        elif way == "number code":
            data = old.fill_null(0).to_numpy(zero_copy_only=False)
            new = pa.array(code_numbers(job, c, data), pa.int64(), mask=old.is_null().to_numpy(zero_copy_only=False))
            new = new.cast(pa.decimal128(38, 0)) if pa.types.is_decimal(c["arrow"]) else new
        elif way == "place":                              # a degree is about 100 km
            new = pc.round(old.cast(pa.float64()))
        elif c["fam"] not in ("text", "uuid") and way not in ("code", "house"):
            new = pa.nulls(len(old), c["arrow"]) if way == "hidden" else _nearest(old, c)
        else:
            if c.get("hangs"):                            # the value, the names and the person together decide
                person = who["person_"] if c["hangs"] == "person" else pa.array([""] * len(old))
                old = pc.binary_join_element_wise(old, who["names_"], person, "\x1f")
            code = old.dictionary_encode()
            words = code.dictionary.to_pylist()
            # nothing and spaces stay what they are
            full = [j for j, w in enumerate(words) if w.split("\x1f")[0].strip()] if c.get("hangs") else [j for j, w in enumerate(words) if w.strip()]
            made = _texts(job, c, name, [words[j] for j in full]).to_pylist()
            words = [w.split("\x1f")[0] for w in words] if c.get("hangs") else words
            for j, w in zip(full, made):
                words[j] = w
            new = pa.array(words or [""], pa.string()).take(code.indices)
            if c["fam"] not in ("text", "uuid"):
                new = new.cast(pa.float64())
        try:
            out.append(new.cast(c["arrow"]) if new.type != c["arrow"] else new)
        except pa.ArrowException:
            raise AnonymizeError(f"Column {t}.{name} ({c['is']['type']}) has no room for the new values. Store it as DOUBLE or BIGINT, or hide it: --hide {t}.{name}") from None
    return pa.record_batch(out, schema=shape)


def _given(job, c, old, kept, inside):
    """The texts of a column with given links, back in its type. A list or MAP came as JSON; what has no type of its own stays JSON."""
    code = old.dictionary_encode()
    words = code.dictionary.to_pylist()
    words = words if kept else links.new_texts(job, words, inside)
    if c["fam"] == "other":
        data = [json.loads(w) for w in words]
        if c["is"]["type"] == "MAP":
            data = [dict(some) for some in data]
        if pa.types.is_string(c["arrow"]):
            words = [json.dumps(x, ensure_ascii=False) for x in data] if c["is"]["type"] == "MAP" else words
        else:
            if pa.types.is_string(c["arrow"].value_type):                 # JSON[] and STRUCT[] have texts as entries
                data = [some and [x if x is None or isinstance(x, str) else json.dumps(x, ensure_ascii=False) for x in some] for some in data]
            return pa.array(data, c["arrow"]).take(code.indices)
    return pa.array(words, pa.string()).take(code.indices)


def _write(job, cols, batch, moved):
    """Moved dates back into the texts and whole numbers they came from, and the years and months that follow them."""
    asked, data = {}, {f"d{i}": x for i, x in moved.items()}
    for i, c in enumerate(cols.values()):
        if c["way"] == "moved as text":
            other, x = "'date_other'" if c["fam"] == "text" else "NULL", write_sql(f"d{i}", c["is"])
            asked[i] = f"CASE WHEN trim(c{i}::VARCHAR) = '' THEN c{i}::VARCHAR WHEN c{i} IS NULL THEN NULL WHEN d{i} IS NULL THEN {other} ELSE ({x})::VARCHAR END::{c['duck']}"
        elif c["way"] == "follows":
            day, part = c["after"]
            asked[i] = f"CASE WHEN c{i} IS NOT NULL THEN {part.format(f'd{day}')} END::{c['duck']}"
    if not asked:
        return {}
    job["side"].register("batch_", pa.table(data | {f"c{i}": batch.column(f"c{i}") for i in asked}))
    out = job["side"].sql(f"SELECT {', '.join(f'{x} AS x{i}' for i, x in asked.items())} FROM batch_").to_arrow_table()
    job["side"].unregister("batch_")
    return {i: out[f"x{i}"].combine_chunks() for i in asked}


def _step(job, use, who, months=0):
    x = _hash(job, f"{use} months" if months else use, who)
    return (1 + x % (MONTHS if months else WEEKS)) * (1 if months else 7) * (1 if x >> 40 & 1 else -1)


def _moves(job, t, persons, c):
    """Days, or months, for each row: the same for all rows of a person, in all tables."""
    use, months = c["step"]
    step = lambda who: _step(job, use, who, months)
    if use == "given":
        return np.full(len(persons), job["days"], np.int64)
    if use == "column":
        return np.full(len(persons), step(c["linked"]), np.int64)
    code = persons.dictionary_encode()
    table = np.array([step(w) for w in code.dictionary.to_pylist()] + [step("tables " + job["tables"][t]["together"])], np.int64)
    return table[code.indices.fill_null(len(table) - 1).to_numpy(zero_copy_only=False)]


def _later(day, months):
    """The same day some months later; the last day of a month stays the last one."""
    date = day.astype("datetime64[D]")
    month = date.astype("datetime64[M]")
    size = lambda m: ((m + np.timedelta64(1, "M")).astype("datetime64[D]") - m.astype("datetime64[D]")).astype(int)
    place, new = (date - month).astype(int), month + months.astype("timedelta64[M]")
    place = np.where(place == size(month) - 1, size(new) - 1, np.minimum(place, size(new) - 1))
    return (new.astype("datetime64[D]") + place.astype("timedelta64[D]")).astype(np.int64)


def _still(day):
    """Stand-ins such as 1900-01-01, 1970-01-01 or 9999-12-31 stay: moved, they would show how far the person moved."""
    return (day < -24_800) | (day > 84_006) | (day == 0)


def _move(old, c, move):
    null = old.is_null().to_numpy(zero_copy_only=False)
    if pa.types.is_date32(old.type):
        unit, x = 1, old.cast(pa.int32()).fill_null(0).to_numpy(zero_copy_only=False).astype(np.int64)
    else:
        unit, x = {"s": DAY // 1_000_000, "ms": DAY // 1000, "us": DAY, "ns": DAY * 1000}[old.type.unit], old.cast(pa.int64()).fill_null(0).to_numpy(zero_copy_only=False)
    day = x // unit
    stay = _still(day) & (day != 0) | (x == 0)
    if c["step"][0] != "given":                           # with given links all times keep their distance, also the unusual ones
        stay |= _odd(day, c)
    if c["step"][1]:
        safe = np.where(stay, 0, day)
        move = _later(safe, move) - safe
    new = np.where(stay, x, x + np.where(stay, 0, move) * unit)
    return pa.array(new.astype(np.int32) if unit == 1 else new, pa.int32() if unit == 1 else pa.int64(), mask=null).cast(old.type)


def _move_number(old, c, move, name):
    """A time in a number: beside the moved dates it would show every step."""
    size, zero = c["unit"]
    day = np.floor(np.nan_to_num(old.cast(pa.float64(), safe=False).to_numpy(zero_copy_only=False), posinf=0) / size) - zero
    more, type_ = pa.array(np.where(_still(day), 0, move) * size, pa.int64()), old.type
    try:
        if pa.types.is_decimal(type_):                        # the sum of two decimals needs one more digit than the longer one
            room = pa.decimal128(min(37, 19 + type_.scale), type_.scale)
            return pc.add(old.cast(room), more.cast(pa.decimal128(19, 0)).cast(room)).cast(type_)
        return pc.add_checked(old if pa.types.is_floating(type_) else old.cast(pa.int64()), more.cast(type_) if pa.types.is_floating(type_) else more).cast(type_)
    except pa.ArrowException:
        raise AnonymizeError(f"Column {name} holds times in numbers and has no room for the moved ones. Store it as DOUBLE or BIGINT, or hide it: --hide {name}") from None


def _odd(day, c):
    known = [(datetime.date.fromisoformat(str(v)[:10]) - datetime.date(1970, 1, 1)).days for v, _ in (c["is"].get("times") or {}).get("odd") or [] if str(v)[:4].isdigit()]
    return np.isin(day, known)


def _nearest(old, c):
    """A rare number of a category becomes the nearest frequent one."""
    good = np.array(sorted(v for v in c["allowed"].values()), float)
    data = old.cast(pa.float64()).to_numpy(zero_copy_only=False)
    if not len(good):
        return pa.nulls(len(old), old.type)
    spot = np.clip(np.searchsorted(good, data), 1, max(len(good) - 1, 1)) if len(good) > 1 else np.zeros(len(data), int)
    near = good[spot] if len(good) == 1 else np.where(data - good[spot - 1] <= good[spot] - data, good[spot - 1], good[spot])
    rare = ~np.isin(data, good) & ~np.isnan(data)
    if not rare.any():
        return old
    fine = pa.array(np.where(rare, near, 0), pa.float64()).cast(old.type, safe=False)
    return pc.if_else(pa.array(rare), fine, old)
