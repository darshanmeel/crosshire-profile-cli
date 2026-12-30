"""Rules with more than one condition, and totals that need three tables.

    shipping_fee is 0 when goods_total >= 75; else 0 when channel is store; else 4.9 when ordered_at < 2025-04-01; else 5.9
    shipments.weight_kg is the sum of quantity * products.weight over the lines of the same order

A table is looked at together with its parents. In a sample the biggest group of rows in which the
column has one value is taken away, then the next one from the rows that are left. All rows confirm.
"""
from datetime import datetime, timedelta

import numpy as np

from . import relations as r
from .sources import quote

ROWS = 1_000_000         # joined rows that confirm; of a bigger table a part, chosen by its values
PURE = .995              # share from which on a group has one value
SKIP = {"key", "uuid", "id", "text", "url", "other"} | r.PERSONAL


def cases(con, views, tables, between, options):
    """[{column, cases, rest, rows}]"""
    least, out = options.get("least") or 20, []
    for t, table in tables.items():
        if table["rows"] < 5 * least:
            continue
        f = star(con, views, tables, between, t, least, options.get("owners") or {})
        try:
            if f and f["m"] >= 5 * least:
                out += both_ways(f, list(targets(f, t, tables, between)))
        finally:
            con.execute("DROP TABLE IF EXISTS cases_rows")
            if f:
                con.execute(f"DROP TABLE IF EXISTS {f['sample']}")
    return out


def both_ways(f, targets):
    """discount_rate follows from channel for all rows, so channel is not explained by discount_rate again."""
    f["order"], follows, found = {}, set(), []
    for target in targets:
        entry, used, complete = search(f, target)
        found.append((target, entry, used, complete))
        if complete:
            follows |= {(tuple(x["name"]), tuple(target["column"]["name"])) for x in used}           # x decides the target
    out = []
    for target, entry, used, complete in found:
        mine = {b for a, b in follows if a == tuple(target["column"]["name"])}
        if entry and not complete and mine:
            turned = [x for x in f["columns"] if tuple(x["name"]) in mine or any(f["rests_on"](tuple(x["name"]), b) for b in mine)]
            if any(x is y for x in used for y in turned):
                entry = search(f, target, turned)[0]
        out += [entry] if entry else []
    size = lambda e: sum(len(x["when"]) for x in e["cases"])
    uses = lambda e, name: any(k["column"] == name for x in e["cases"] for k in x["when"])
    # express from delivery_days and delivery_days from express: the shorter one is the rule
    return [e for e in out if not any(o is not e and uses(e, o["column"]) and uses(o, e["column"]) and size(o) < size(e) for o in out)]


# --- a table with its parents ---

def parents_of(between, t):
    """One relation for each parent, the one that finds most rows."""
    best = {}
    for b in between:
        if b["from"][0] == t != b["to"][0] and b["found"] >= .5 and not b.get("ignore_case") and b["found"] > best.get(b["to"][0], {"found": 0})["found"]:
            best[b["to"][0]] = b
    return list(best.values())[:6]


def star(con, views, tables, between, t, least, owners):
    columns, picks, joins = [], [], []
    table = tables[t]
    names = [n for n, c in table["columns"].items() if c["nulls"] < 1]
    if not names:
        return None
    links = parents_of(between, t)
    parts = [(t, "a", set())]
    for i, b in enumerate(links):
        parent, keys = b["to"][0], b["to"][1:]
        same = {x["to"] for x in b.get("values_agree") or [] if x["share"] >= .99}
        parts.append((parent, f"p{i}", set(keys) | same))
        listed = ", ".join(map(quote, keys))
        joins.append(f"LEFT JOIN (SELECT DISTINCT ON ({listed}) * FROM {views[parent]}) p{i} ON " + " AND ".join(f"a.{quote(c)} = p{i}.{quote(k)}" for c, k in zip(b["from"][1:], keys)))
    for side, (owner, letter, skip) in enumerate(parts):
        useful = [(n, c) for n, c in tables[owner]["columns"].items() if n not in skip and c["nulls"] < 1 and c["distinct"] > 1 and c["kind"] not in SKIP and not r.NESTED.match(c["type"].upper())]
        for n, c in useful[:200 if not side else 30]:
            sql = f"c{len(columns)}"
            picks.append(f"{r.pick(letter, n, c)} AS {sql}")
            columns.append(r.column([owner, n], sql, r.as_read(c), min(side, 1)))
    if not any(c["side"] == 0 for c in columns):
        return None
    wide = sorted(names, key=lambda n: -table["columns"][n]["distinct"])[:3]
    chance = f"hash({', '.join(map(quote, wide))})"
    part, owned = max(1, -(-table["rows"] // ROWS)), views[t] in owners
    con.execute(f"CREATE OR REPLACE TEMP TABLE cases_rows AS SELECT {', '.join(picks)}, a.chance_{', a.owner_' if owned else ''} FROM (SELECT *, {chance} AS chance_ FROM {owners.get(views[t], views[t])} WHERE {chance} % {part} = 0) a {' '.join(joins)}")
    n = con.execute("SELECT count(*) FROM cases_rows").fetchone()[0]
    if n < 5 * least:
        return None
    f = r.frame(con, "cases_rows", n, columns, least, by=f"(chance_ // {part})", owned=owned) | {"table": t}
    f["columns"] = [c for c in f["columns"] if c["place"] is None or not c["values"] or np.bincount(c["place"][c["place"] >= 0], minlength=1).max() < .995 * f["m"]]
    f["columns"] += [c for c in columns if c["side"] == 0 and not any(c is x for x in f["columns"])]          # rare values of the own table stay
    f["levels"] = {id(c): r.ranked(c["x"]) for c in f["columns"] if c["sort"] in ("number", "time")}
    return f


# --- what a rule can be about ---

def targets(f, t, tables, between):
    """A column of few values, or a number that is one of two parts of another: price or price * 1.08."""
    w = tables[t].get("within") or {}
    formulas = {(t, x["column"]): [(t, n) for term in x["equals"] for n in term if isinstance(n, str) and n not in ("*", "-")] for x in w.get("sums") or []}
    formulas |= {(b["to"][0], x["parent"]): [(b["from"][0], x["child"])] for b in between for x in b.get("sums") or [] if x["share"] >= .9}
    for b in between:
        for x in (tables[b["to"][0]].get("within") or {}).get("sums") or [] if b["from"][0] == t else []:
            formulas.setdefault((b["to"][0], x["column"]), [(b["to"][0], n) for term in x["equals"] for n in term if isinstance(n, str) and n not in ("*", "-")])
    sure = [x for x in w.get("same") or [] if x["share"] >= .9995 or x["share"] >= .98 and not x.get("exceptions")]
    given = {x["to"] for x in sure} | {x["from"] for b in between if b["from"][0] == t for x in b.get("values_agree") or [] if x["share"] >= .9}
    f["made_of"] = {name for name in formulas}

    def rests_on(name, wanted, seen=()):
        return any(n == wanted or rests_on(n, wanted, (*seen, name)) for n in formulas.get(name, ()) if n not in seen)

    f["rests_on"] = rests_on
    f["columns_for"] = lambda c: [x for x in f["columns"] if x is not c and not rests_on(tuple(x["name"]), tuple(c["name"]))
                                  and not any(s["column"] == x["name"][1] and s["when"] == c["name"][1] and x["name"][0] == t for s in w.get("null_when") or [])
                                  and not any({x["name"][1], c["name"][1]} == {s["from"], s["to"]} and x["name"][0] == t for s in sure)]
    copies = {n for b in (w.get("rank_correlation") or {}).get("blocks") or [] for n in b["columns"][1:]}        # the first speaks for its block
    own = [c for c in f["columns"] if c["side"] == 0 and (t, c["name"][1]) not in formulas and c["name"][1] not in given | copies]
    for c in own:
        if c["place"] is None or c["sort"] in ("time", "nested") or not c["marks"]:
            continue
        rows = np.bincount(c["place"][c["place"] >= 0], minlength=len(c["marks"])) / max(1, (~c["null"]).sum())
        spots = [int(i) for i in np.argsort(-rows, kind="stable")[:12] if rows[i] * f["m"] >= f["least"]]
        if not spots or rows[spots[0]] > PURE or c["sort"] == "number" and rows[spots[0]] < .03:
            continue
        turn = np.full(len(c["marks"]) + 1, len(spots))
        turn[spots] = np.arange(len(spots))
        labels = np.where(c["place"] == -1, -1, turn[c["place"]])            # -2 (not listed) is the last entry: another value
        outcomes = [({"is": None, "place": at} if not isinstance(c["marks"][at], (int, float)) else {"is": c["marks"][at]}, r.is_sql(c, at)) for at in spots]
        yield {"column": c, "labels": labels, "outcomes": outcomes}
    numbers = [c for c in f["columns"] if c["sort"] == "number" and (c["facts"].get("distinct") or 0) > 20]
    for c in own:
        if c["sort"] == "number" and (c["facts"].get("distinct") or 0) > 20:
            for x in numbers:
                if x is not c and not rests_on(tuple(x["name"]), tuple(c["name"])) and (two := two_parts(c, x)):
                    yield two | {"column": c}
                    break


def two_parts(c, x):
    """c is x times one of two fixed numbers, nearly everywhere."""
    known = np.flatnonzero(~np.isnan(c["x"]) & ~np.isnan(x["x"]) & (x["x"] != 0))
    digits = r.decimals_of(c["x"])
    if len(known) < 200 or digits is None:
        return None
    a, b, near = c["x"][known], x["x"][known], .51 * 10.0 ** -digits
    big = np.abs(b) >= np.median(np.abs(b))                       # there rounding hides least
    ratio, factors, fits = np.round(a[big] / b[big], 3), [], []
    left = np.ones(len(known), bool)
    for _ in range(2):
        rest = ratio[left[big]]
        if len(rest) < 40:
            return None
        values, count = np.unique(rest, return_counts=True)
        if count.max() < .5 * len(rest):
            return None
        exact = np.median((a[big] / b[big])[left[big] & (ratio == values[count.argmax()])])
        factor = next((v for d in range(1, 5) if (np.abs(a - b * (v := r.nice(exact, d))) <= near)[left & (np.abs(a / b - exact) < .002)].mean() > .99), None)
        if factor is None:
            return None
        fit = np.abs(a - b * factor) <= near
        factors, fits, left = [*factors, factor], [*fits, fit], left & ~fit
    if left.mean() > .02 or min(f.mean() for f in fits) < .03 or factors[0] == factors[1]:
        return None
    labels = np.full(len(c["x"]), -1)
    labels[known] = np.where(fits[0] & fits[1], -1, np.where(fits[0], 0, np.where(fits[1], 1, 2)))
    outcomes = [({"is": None, "equals": [[x["name"]] if v == 1 else [v, "*", x["name"]]], "tolerance": near}, f"(abs({c['x_sql']} - {v!r} * ({x['x_sql']})) <= {near + 1e-9})") for v in factors]
    return {"labels": labels, "outcomes": outcomes, "whole": True}


# --- the search ---

def search(f, target, without=()):
    """(entry or None, the columns in its conditions, True when it covers all rows)"""
    c, labels, outcomes = target["column"], target["labels"], target["outcomes"]
    features = [x for x in f["columns_for"](c) if not any(x is y for y in without)]
    cats = [x for x in features if x["place"] is not None and 2 <= len(x["values"]) <= 50 and (x["category"] or len(x["values"]) <= 12)]
    numbers = [x for x in features if x["sort"] in ("number", "time") and (x["facts"].get("distinct") or 0) > 2 and not x.get("copy")]
    found, rest = greedy(f, labels, labels >= 0, [], cats, numbers, len(outcomes))
    if found and (first := before_all(f, labels, found, len(outcomes), cats)):       # a 1 in one answer is red whatever the points say
        found, rest = greedy(f, labels, (labels >= 0) & ~mask_of(first[0]), [first], cats, numbers, len(outcomes))
    alone_too = sum((labels[(labels >= 0) & mask_of(k)] == label).mean() >= PURE for k, label in found)
    if not found or target.get("whole") and rest.sum() and np.bincount(labels[rest]).max() < PURE * rest.sum():
        return None, [], False
    default, found = shorter(labels, found, len(outcomes))
    deep = any(len(conditions) > 1 for conditions, _ in found)
    entry = confirmed(f, target, found, default, cats)
    used = [k["column"] for conditions, _ in found for k in conditions]
    # what single rules say already is not said again, except that they leave a better view of the rest
    says_more = entry and (deep or alone_too < len(found) or default is not None and len(found) > 1 or (entry["rest"] or {}).get("by"))
    return entry if says_more or entry and target.get("whole") else None, used, default is not None


def greedy(f, labels, rest, found, cats, numbers, size):
    every = max(int((labels >= 0).sum()), 1)
    while len(found) < 8 and rest.sum() >= max(f["least"], .005 * every):
        share = np.bincount(labels[rest], minlength=size + 1) / rest.sum()
        if share[:-1].max() >= PURE:
            break
        small = max(f["least"], .02 * rest.sum())
        hit = one_condition(f, labels, rest, share, cats, numbers) or one_condition(f, labels, rest, share, cats, numbers, small) or two_conditions(f, labels, rest, share, cats, numbers)
        if not hit:
            break
        found.append(hit[:2])
        rest = rest & ~hit[2]
    return found, rest


def before_all(f, labels, found, size, cats):
    """A category place that always has one value and explains most rows that the cases get wrong: ([condition], value), or None."""
    known = labels >= 0
    said, open_ = np.full(len(labels), -1), known.copy()
    for conditions, label in found:
        mine = open_ & mask_of(conditions)
        said[mine], open_ = label, open_ & ~mine
    wrong = known & (said >= 0) & (said != labels)
    if wrong.sum() < 5:
        return None
    best, most = None, .5 * wrong.sum()
    for x in cats:
        for at in range(len(x["marks"])):
            mine = known & (x["place"] == at)
            n, fixed = mine.sum(), (mine & wrong).sum()
            if n >= f["least"] and fixed > most and (labels[mine] == (label := int(np.bincount(labels[mine]).argmax()))).mean() >= PURE and label < size:
                best, most = ([{"column": x, "at": at}], label), fixed
    return best


def one_condition(f, labels, rest, share, cats, numbers, least=None, orders=None):
    """The biggest group of the rest with one value: (conditions, value, rows)."""
    best, size = None, 0
    least = least or max(f["least"], .02 * (labels >= 0).sum())
    worth = lambda x, n, wrong: (n - 40 * wrong) * liking(f, x)
    sure = lambda label, n: label < len(share) - 1 and n >= least and -n * np.log(max(share[label], 1e-12)) >= 14
    for x in cats:
        place = x["place"]
        good = np.flatnonzero(rest & (place >= 0))
        table = np.bincount(place[good] * len(share) + labels[good], minlength=len(x["marks"]) * len(share)).reshape(-1, len(share))
        n = table.sum(1)
        for at in np.flatnonzero((table.max(1) >= PURE * n) & (n >= least)):
            label = int(table[at].argmax())
            if worth(x, n[at], n[at] - table[at][label]) > size and sure(label, n[at]):
                best, size = ([{"column": x, "at": int(at)}], label), worth(x, n[at], n[at] - table[at][label])
    for x in numbers:
        order = orders[id(x)] if orders else order_of(f, x)
        order = order[rest[order]]
        if len(order) < 2 * least:
            continue
        values, mine = x["x"][order], labels[order]
        for above in (False, True):
            v, got = (values[::-1], mine[::-1]) if above else (values, mine)
            label = int(np.bincount(got[:max(20, int(least))]).argmax())
            bad = np.cumsum(got != label)
            ends = np.flatnonzero((bad <= (1 - PURE) * np.arange(1, len(got) + 1)) & (got == label) & np.r_[v[1:] != v[:-1], False])
            right = np.arange(1, len(got) + 1) - bad
            others = (right[-1] - right[ends]) / np.maximum(len(got) - 1 - ends, 1)
            ends = ends[others <= .9]                     # the same value on the other side: it only says that the column is filled
            if not len(ends):
                continue
            k = int(ends[np.argmax(ends + 1 - 40 * bad[ends])])
            n = worth(x, k + 1, bad[k])
            if n > size and sure(label, k + 1):
                best, size = ([{"column": x, "above": above, "inside": float(v[k]), "outside": float(v[k + 1])}], label), n
    return (*best, rest & mask_of(best[0])) if best else None


def two_conditions(f, labels, rest, share, cats, numbers):
    best, size = None, 0
    some, every = np.flatnonzero(rest), rest
    cats, numbers = strongest(f, labels, rest, share, cats, numbers)
    rest = np.zeros(len(rest), bool)                      # a part is enough to find one, `every` row left then counts
    rest[some[::max(1, len(some) // 10_000)]] = True
    part, orders = rest.sum() / len(some), {id(x): order_of(f, x)[rest[order_of(f, x)]] for x in numbers}
    least = max(5, f["least"] * part, .02 * rest.sum())
    for x in cats:
        for at in range(min(12, len(x["marks"]))):
            inside = rest & (x["place"] == at)
            n = inside.sum()
            if n < 2 * least or n <= size:
                continue
            mine = np.bincount(labels[inside], minlength=len(share)) / n
            if mine[:-1].max() >= PURE:
                continue
            hit = one_condition(f, labels, inside, np.maximum(mine, share), [y for y in cats if y is not x], numbers, least, orders)
            if hit and hit[2].sum() > size:
                size, best = hit[2].sum(), ([{"column": x, "at": at}, *hit[0]], hit[1])
    if not best:
        return None
    rows = every & mask_of(best[0])
    return (*best, rows) if (labels[rows] == best[1]).mean() >= .99 else None


def strongest(f, labels, rest, share, cats, numbers, most=10):
    """The columns the value depends on most. Pairs of all others are not worth trying: a pair that decides shows in one of its two alone."""
    here = np.where(rest, labels, -1)
    size = len(share)
    by_cat = [r.cramer(r.cross_table(np.where(rest, x["place"], -1), here, len(x["marks"]), size)) for x in cats]
    levels = np.stack([f["levels"][id(x)] for x in numbers]) if numbers else np.zeros((0, len(rest)))
    by_number = r.rank_share(levels, here, size) if numbers else []
    choose = lambda columns, worth: [columns[i] for i in sorted(np.argsort(-np.asarray(worth), kind="stable")[:most]) if worth[i] > 0]
    return choose(cats, by_cat), choose(numbers, by_number)


def liking(f, x):
    """Of two conditions that say the same: the own column, not one that is worked out, and no time that is often missing."""
    return 1 - .01 * x["side"] - .02 * (tuple(x["name"]) in f["made_of"]) - .6 * (x["sort"] == "time" and x["null"].mean() > .05)


def order_of(f, x):
    if id(x) not in f["order"]:
        order = np.argsort(x["x"], kind="stable")
        f["order"][id(x)] = order[~np.isnan(x["x"][order])]
    return f["order"][id(x)]


def mask_of(conditions):
    out = True
    for k in conditions:
        x = k["column"]
        if "at" in k:
            out = out & (x["place"] == k["at"])
        else:
            with np.errstate(invalid="ignore"):
                out = out & (x["x"] >= k["inside"] if k["above"] else x["x"] <= k["inside"])
    return out


def shorter(labels, found, size):
    """Leaves out cases that the others say too. default: the value of all rows that no case takes, or None."""
    known = labels >= 0
    masks = [mask_of(k) for k, _ in found]

    def predict(use, default):
        out = np.full(len(labels), size if default is None else default)
        for i in reversed(use):
            out[masks[i]] = found[i][1]
        return out

    def score(use, default):
        said = predict(use, default)
        return ((said == labels) & known).sum() - 200 * ((said != labels) & known & (said < size)).sum()

    use = list(range(len(found)))
    best = max([None, *range(size)], key=lambda d: (score(use, d), d is None))
    top = score(use, best)
    if best is not None:                                  # the value that most cases have can stand at the end
        for default in dict.fromkeys(sorted((label for _, label in found), key=lambda x: -sum(y == x for _, y in found))):
            fewer = [i for i in use if found[i][1] != default]
            if score(use, default) >= .999 * top and score(fewer, default) >= .999 * top:
                use, best = fewer, default
                break
    for i in list(use):
        fewer = [j for j in use if j != i]
        if score(fewer, best) >= .9995 * top:
            use = fewer
    return best, [found[i] for i in use]


# --- all rows ---

def confirmed(f, target, found, default, cats):
    """The cases with their share and rows from all rows, and what is left."""
    c, outcomes = target["column"], target["outcomes"]
    before, whens, entries = [], [], []
    base = f"{c['sql']} IS NOT NULL"
    for conditions, label in found:
        written = []
        for k in conditions:
            others = [sql for other, sql in written]
            written.append(write_condition(f, k, " AND ".join([base, *others, *(f"NOT {w}" for w in before)]), outcomes[label][1]))
        sql = "(" + " AND ".join(s for _, s in written) + ")"
        before.append(sql)
        whens.append(f"WHEN {sql} THEN {len(entries)}")
        entries.append({"when": [e for e, _ in written], **outcomes[label][0]})
    if default is not None:
        entries.append({"when": [], **outcomes[default][0]})
        whens.append(f"WHEN true THEN {len(entries) - 1}")
        found = [*found, ([], default)]
    which = f"CASE {' '.join(whens)} ELSE -1 END"
    good = f"CASE {which} {' '.join(f'WHEN {i} THEN {outcomes[label][1]}' for i, (_, label) in enumerate(found))} END"
    got = {i: (n, k) for i, n, k in f["con"].execute(f"SELECT {which} AS i, count(*), count(*) FILTER ({good}) FROM {f['source']} WHERE {base} GROUP BY 1").fetchall()}
    for i, e in enumerate(entries):
        n, k = got.get(i, (0, 0))
        if n < f["least"] or k < .98 * n:
            return None
        e |= {"share": k / n, "rows": n}
    r.name_owners(f, [(e, f"{base} AND {which} = {i}") for i, e in enumerate(entries)])
    total = sum(n for n, _ in got.values())
    return {"column": c["name"], "cases": entries, "rest": the_rest(f, target, f"{base} AND {which} = -1", got.get(-1, (0, 0))[0], found, cats) if default is None else None, "rows": total}


def write_condition(f, k, others, holds):
    """A condition as it is written down, and in SQL. The threshold is the roundest that is about as good as the best."""
    x = k["column"]
    if "at" in k:
        sql = f"coalesce({r.is_sql(x, k['at'])}, false)"
        return {"column": x["name"], "at": k["at"]}, sql
    low, high = sorted((k["inside"], k["outside"]))
    if x["sort"] == "time":
        t = datetime(1970, 1, 1) + timedelta(seconds=high)
        day = datetime(t.year, t.month, t.day)
        starts = [datetime(t.year, t.month, 1), day, day + timedelta(days=1), t.replace(minute=0, second=0, microsecond=0)]
        values = [v for v in ((s - datetime(1970, 1, 1)).total_seconds() for s in starts) if v > low - 86400] + [high]
    else:
        values = [r.nice(high, 1), r.nice(low, 1), r.nice(high, 2), r.nice(low, 2), r.roundest(low, high), high, low]
    tried = [(op, v) for v in dict.fromkeys(values) for op in ((">=", ">") if k["above"] else ("<", "<="))]
    sql = [f"coalesce(({x['x_sql']}) {op} {v!r}::DOUBLE, false)" for op, v in tried]
    counts = r.count_all(f, [w for s in sql for w in (f"{others} AND {s} AND NOT {holds}", f"{others} AND {s}")])
    wrong, rows = counts[::2], counts[1::2]
    score = [n - w - 20 * w for w, n in zip(wrong, rows)]           # as many rows as possible, hardly any wrong
    top = max(score)
    i = next(i for i, s in enumerate(score) if s >= top - .002 * abs(top) - 1)
    op, v = tried[i]
    return {"column": x["name"], "op": op, "value": r.plain(v, x) if x["sort"] == "time" else int(v) if v == int(v) else v}, sql[i]


def the_rest(f, target, where, rows, found, cats):
    """The rows that no case takes: how often each value stands there, and the category that says most about it."""
    if not rows:
        return None
    c, outcomes = target["column"], target["outcomes"]
    counts = f["con"].execute(f"SELECT {', '.join(f'count(*) FILTER ({sql})' for _, sql in outcomes)} FROM {f['source']} WHERE {where}").fetchone()
    out = {"rows": rows, "shares": [{k: v for k, v in entry.items()} | {"share": n / rows} for (entry, _), n in zip(outcomes, counts) if n]}
    r.name_owners(f, [(out, where)])
    left = ~np.logical_or.reduce([mask_of(k) for k, _ in found]) & ~c["null"]
    if c["sort"] == "number" and (c["facts"].get("distinct") or 0) > 2 and left.sum() >= 5 * f["least"]:
        use = [x for x in cats if x["category"] and len(x["values"]) <= 30]
        level = r.ranked(np.where(left, c["x"], np.nan))[None, :]
        strength, best = max(((float(r.rank_share(level, x["place"], len(x["marks"]))[0]), i) for i, x in enumerate(use)), default=(0, 0))
        if strength >= .15:
            x, inner = use[best], f"SELECT {r.place_sql(use[best])} AS spot, {c['x_sql']} AS x{', owner_' if f['owned'] else ''} FROM {f['source']} WHERE {where}"
            groups = f["con"].execute(f"SELECT spot, {r.spread_sql('x', f['least'])}{f', {r.OWNERS_WHERE.format("x IS NOT NULL")}' if f['owned'] else ''} FROM ({inner}) WHERE spot IS NOT NULL GROUP BY 1 ORDER BY 1").fetchall()
            ends = r.safe_ends(f, inner, ["spot"], ["x"])
            out["by"] = {"category": x["name"], "number": c["name"], "strength": strength,
                         "groups": [{"at": None if g[0] == -2 else g[0], "rows": g[1], **r.owner_part(f, g, -1), **r.spread_of(g[1:7], c), **r.ends_part(ends, g[:1], 0, c)} for g in groups if g[1]]}
    return out


# --- totals over the children, also those of a third table ---

def totals(con, views, tables, between, options):
    """A number that is the sum over rows of another table, where the row or a factor stands one table further."""
    least, out = options.get("least") or 20, []
    numbers = lambda t: [n for n, c in tables[t]["columns"].items() if r.NUMBER.match(r.as_read(c)["type"].upper()) and c["kind"] not in r.NAMES | r.PERSONAL and c["nulls"] < .5 and c["distinct"] > 1]
    for p, table in tables.items():
        within = table.get("within") or {}
        known = {x["column"] for x in within.get("sums") or []} | {x["parent"] for b in between if b["to"][0] == p for x in b.get("sums") or []}
        known |= {x["from"] for b in between if b["from"][0] == p for x in b.get("values_agree") or [] if x["share"] >= .9}
        wanted = [n for n in numbers(p) if n not in known and tables[p]["columns"][n]["distinct"] > 20][:20]
        if not wanted or table["rows"] < 5 * least:
            continue
        # rows of p, and rows of c that meet in one key: c points to p, or both to the same third table
        ways = [(b["to"][1:], b) for b in between if b["to"][0] == p and b["from"][0] != p]
        ways += [(a["from"][1:], b) for a in between if a["from"][0] == p and a["per_parent"] and a["per_parent"]["quantiles"][-1][1] == 1
                 for b in between if b["to"] == a["to"] and b["from"][0] != p]
        for mine, b in ways[:6]:
            for found in total_of(con, views, tables, between, p, mine, b, wanted, numbers, least):
                out.append(found)
                wanted = [n for n in wanted if n != found["column"][1]]
    return out


def total_of(con, views, tables, between, p, mine, b, wanted, numbers, least):
    c, *cols = b["from"]
    direct = b["to"][0] == p
    read = lambda t, n, letter: r.pick(letter, n, tables[t]["columns"][n])
    picks = [([c, n], read(c, n, "c")) for n in numbers(c)[:12]]
    joins = []
    for i, up in enumerate([x for x in parents_of(between, c) if x["to"][0] not in (p, b["to"][0])][:3]):
        g, keys = up["to"][0], up["to"][1:]
        joins.append(f"LEFT JOIN (SELECT DISTINCT ON ({', '.join(map(quote, keys))}) * FROM {views[g]}) g{i} ON " + " AND ".join(f"c.{quote(x)} = g{i}.{quote(k)}" for x, k in zip(up["from"][1:], keys)))
        picks += [([g, n], read(g, n, f"g{i}")) for n in numbers(g)[:8]]
    if not picks:
        return []
    key = f"hash({', '.join(f'p.{quote(k)}' for k in mine)})"
    on = " AND ".join(f"p.{quote(k)} = c.{quote(x)}" for k, x in zip(mine, cols))

    def joined(names, part):
        return (f"SELECT {key} AS g_, {', '.join([f'{read(p, n, "p")}::DOUBLE AS x{i}' for i, n in enumerate(wanted)] + [f'{picks[i][1]}::DOUBLE AS y{i}' for i in names])} "
                f"FROM (SELECT * FROM {views[p]} p WHERE {key} % {part} = 0) p JOIN {views[c]} c ON {on} {' '.join(joins)}")

    part = max(1, tables[p]["rows"] // 5_000)
    got = list(con.execute(f"SELECT * FROM ({joined(range(len(picks)), part)}) ORDER BY g_ LIMIT 200000").fetchnumpy().values())
    g = np.ma.filled(got[0], 0)
    if len(g) < 5 * least:
        return []
    start = np.flatnonzero(np.r_[True, g[1:] != g[:-1]])
    several = np.diff(np.r_[start, len(g)]) > 1
    x = [np.ma.filled(v.astype(float), np.nan)[start] for v in got[1:1 + len(wanted)]]
    y = [np.nan_to_num(np.ma.filled(v.astype(float), np.nan)) for v in got[1 + len(wanted):]]
    tries = [(i,) for i in range(len(y)) if not direct or picks[i][0][0] != c] + [(i, j) for i in range(len(y)) for j in range(i + 1, len(y))]
    hits = {}
    for use in tries:
        total = np.add.reduceat(np.prod([y[i] for i in use], 0), start)
        for k, v in enumerate(x):
            if k in hits:
                continue
            digits = r.decimals_of(v)
            near = .51 * 10.0 ** -digits if digits is not None else 1e-6 * np.nanmean(np.abs(v))
            known = ~np.isnan(v) & (v != 0)
            fits = np.abs(total - v) <= near + 1e-9 * np.abs(np.nan_to_num(v))
            if (known & several).sum() >= least and fits[known].mean() >= .95 and fits[known & several].mean() >= .95 and np.unique(v[known]).size > 5:
                hits[k] = use, near
    out = []
    for k, (use, near) in hits.items():
        part = max(1, tables[c]["rows"] // 2_000_000)
        total = " * ".join(f"y{i}" for i in use)
        n, good = con.execute(f"SELECT count(x), count(*) FILTER (abs(x - s) <= {near} + 1e-9 * abs(x)) FROM (SELECT any_value(x{k}) AS x, sum({total}) AS s FROM ({joined(use, part)}) GROUP BY g_)").fetchone()
        if n >= least and good >= .9 * n:
            names = [picks[i][0] for i in use]
            out.append({"column": [p, wanted[k]], "over": c, "by": [mine, cols], "product": names, "share": good / n, "rows": n, "tolerance": near, "text": ""})
    return out
