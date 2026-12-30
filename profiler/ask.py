"""Short answers from a profile: ask(profile, words) -> dict, as_text(dict) -> at most 40 lines."""
import difflib
import getpass
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import tempfile
import textwrap
import threading
import time
from pathlib import Path

from .facts import DAYS, Problem, also_words, facts, faults, few_rows, is_hidden, number, once, percent, place_name, plain_facts, repeats, rest_words, say_place, shares_of, spread_words
from .label import label_of
from .sources import connect, literal, quote

LINES, WIDTH = 40, 160
ROOM = LINES - 8                                              # title, what was cut, next steps, warning
WARNING = "REAL VALUES INSIDE: this answer comes from an open profile and stays where the data is."
SQL_ROWS = 20_000                                             # made rows of the biggest table behind `rows` and `sql`
SQL_SECONDS = 30
RULE_SECONDS = 5                                              # for trying the rules on the made rows behind an answer

SORTS = ["sum", "cases", "running total", "rule", "limit", "null when", "nulls by category", "nulls together", "order", "same", "values agree", "always", "never together", "number by category", "time by category",
         "two categories", "correlation", "band", "depends", "relation", "one thing", "change", "over time", "season", "weekday", "hour", "spike", "ending", "peak day", "sequence", "key"]

HELP = """\
tables | column of one table, or of one: columns orders | column orders.amount
relations [orders] | rules [orders | orders.amount] | faults [orders] | rows orders 20 | sql "SELECT …"
Long answers come in pages: add "page 2". For programs: --json (it adds the SQL of each rule). Names with spaces or quotes go in quotes.
SHARES  Shares count all rows of the table. A rule counts only the rows it applies to, they stand beside it. 0 % is never, 100 % is always.
PLACES  A category is named by its place in the list, 0 is the most frequent value.
  'app'      in quotes: the real value. Write it in SQL as it stands.
  channel_1  without quotes: a hidden value, the one at place 1 of the column channel. Made rows hold the text channel_1.
             On the real table find it by its rank: SELECT channel FROM orders WHERE trim(channel) <> '' GROUP BY 1 ORDER BY count(*) DESC LIMIT 1 OFFSET 1
             For a column of numbers the made value is the place itself: 1.
  any other value   everything not named in the same line.
  a few others      some rows hold other values, too few to give a figure without pointing at somebody.
SPREADS "low to high" are means of the {least} lowest and highest rows, not the single lowest and highest value. "5 % 12" means: 5 % of the rows lie at 12 or below.
             "mean without the highest rows": few rows or persons stand there, and the end was cut. The real mean, and any sum, is higher.
             At the outer points of small groups the low or high end stands in for a value with too few rows behind it.
COUNTS  In an anonymised profile counts have two digits that matter, groups below {least} rows are left out: "never" can be "very rarely".
RULES   Strongest first. One sort only: rules orders limit. Sorts: {sorts}.
             Each rule stands once. "also seen in" names other columns that show the same rows or the same values.
             band = a share or median that changes with a number, depends = a column whose values are never shown matters.
             rule = a fixed value in one category, limit = a fixed value from a number on, same = one column decides another.
CHECK   A rule is a finding about these figures. Before it is used, run its SQL on the real tables."""


def ask(profile, words):
    """words: 'rules orders' or ['rules', 'orders']. Raises Problem with one plain sentence."""
    if isinstance(words, str):
        words = [words]
    words = [str(w) for w in words]
    if len(words) == 1:                                       # the whole question in one pair of quotes
        words = [words[0][:3], words[0][4:]] if words[0].lower().startswith("sql ") else split(words[0])
    page = 1
    if len(words) > 2 and words[-2].lower() == "page" and words[-1].isdigit() and words[0].lower() != "sql":
        page, words = int(words[-1]), words[:-2]
    verb, rest = (words[0].lower() if words else "tables"), words[1:]
    verbs = {"help": say_help, "tables": say_tables, "columns": say_columns, "column": say_column, "relations": say_relations,
             "rules": say_rules, "faults": say_faults, "rows": say_rows, "sql": say_sql}
    if verb not in verbs:
        raise Problem(f"Unknown question {verb!r}. Ask one of: {', '.join(verbs)}.")
    answer = {"question": shlex.join(words) or "tables", "anonymized": bool(profile.get("anonymized"))}
    return answer | paged(page, answer["question"], **verbs[verb](profile, rest))


def split(text):
    try:
        return shlex.split(text)
    except ValueError:                                        # a name with a single quote in it
        return text.split()


def paged(page, question, title, items, next=(), note=None, **more):
    """Puts items [{text, details, …}] on pages of one screen."""
    blocks = []
    for item in items:
        lines = textwrap.wrap(item["text"], WIDTH, subsequent_indent="    ", break_long_words=True) if not item.get("raw") else [cut(item["text"])]
        for d in item.get("details") or []:
            lines += textwrap.wrap(d, WIDTH, initial_indent="    ", subsequent_indent="      ", break_long_words=True)
        while len(lines) > ROOM:                              # one item longer than a screen
            blocks.append((lines[:ROOM], item))
            lines = lines[ROOM:]
        blocks.append((lines, item))
    pages, used = [[]], 0
    for lines, item in blocks:
        if used + len(lines) > ROOM:
            pages.append([])
            used = 0
        pages[-1].append((lines, item))
        used += len(lines)
    if not 1 <= page <= len(pages):
        raise Problem(f"There is no page {page}: this answer has {len(pages)}.")
    shown = pages[page - 1]
    data = [item["row"] if "row" in item else {k: v for k, v in item.items() if k != "raw"} for i, (_, item) in enumerate(shown) if i == 0 or item is not shown[i - 1][1]]
    out = {"title": title, "lines": [line for lines, _ in shown for line in lines], "data": data, "page": page, "pages": len(pages), "next": list(next)[:3], **more}
    if note:
        out["note"] = note
    if len(pages) > 1:
        out["cut"] = f"Page {page} of {len(pages)}, {len(items)} entries in all." + (f" Next: {question} page {page + 1}" if page < len(pages) else "")
    return out


def cut(line, width=WIDTH):
    return line if len(line) <= width else line[:width - 1] + "…"


def as_text(answer):
    out = ([] if answer["anonymized"] else [WARNING]) + [cut(answer["title"]), *answer["lines"]]
    out += [cut(answer["cut"])] if answer.get("cut") else []
    out += textwrap.wrap(answer.get("note") or "", WIDTH, subsequent_indent="    ", max_lines=4, placeholder=" …")
    if answer["next"]:
        out.append(cut("Ask next: " + " | ".join(answer["next"])))
    return "\n".join(out[:LINES])


# --- finding names ---

def find(name, names, what):
    """The exact name, else the only one that differs by case."""
    if name in names:
        return name
    same = [n for n in names if n.lower() == name.lower()]
    if len(same) == 1:
        return same[0]
    close = difflib.get_close_matches(name, names, 5, .4) or list(names)[:10]
    raise Problem(f"There is no {what} {name!r}. " + (f"Near it: {', '.join(close)}." if close else "The profile has none."))


def find_table(profile, words):
    if not words:
        raise Problem(f"Name a table: {', '.join(list(profile['tables'])[:20])}.")
    return find(" ".join(words), profile["tables"], "table")


def find_column(profile, words):
    """'orders.amount', 'orders amount', or 'amount' when only one table has it. A name may hold dots and spaces."""
    text, tables = " ".join(words), profile["tables"]
    if not text:
        raise Problem("Name a column, for example: column orders.amount.")
    ways = [(text[:i], text[i + 1:]) for i, sign in enumerate(text) if sign in ". "]
    for exact in (True, False):
        same = lambda a, b: a == b if exact else a.lower() == b.lower()
        hits = [(t, c) for a, b in ways for t in tables if same(t, a) for c in tables[t]["columns"] if same(c, b)]
        hits = hits or [(t, c) for t in tables for c in tables[t]["columns"] if same(c, text)]
        if len(set(hits)) == 1:
            return hits[0]
        if hits:
            raise Problem(f"{text!r} stands in several tables: {', '.join(f'{t}.{c}' for t, c in hits[:8])}. Name the table too.")
    for a, b in ways:
        if any(t.lower() == a.lower() for t in tables):
            t = find(a, tables, "table")
            find(b, tables[t]["columns"], f"column in {t} named")
    raise Problem(f"There is no column {text!r}. See: columns {next(iter(tables), 'table')}.")


# --- answers ---

def say_help(profile, words):
    text = HELP.replace("{least}", str(profile["least"])).replace("{sorts}", ", ".join(SORTS))
    return {"title": "Questions", "items": [{"text": line} for line in text.split("\n")], "next": ["tables"]}


def say_tables(profile, words):
    rules, wrong = once(profile, facts(profile)), faults(profile)
    items = []
    for t, info in profile["tables"].items():
        mine = [f for f in rules if t in f["tables"]]
        line = f"{t}: {number(info['rows'])} rows, {len(info['columns'])} columns"
        if info.get("keys"):
            line += ", key " + key_words(info)
        line += f", {len(mine)} rules, {sum(f['table'] == t for f in wrong)} faults"
        time = (profile.get("over_time") or {}).get(t)
        spread = time and (info["columns"].get(time["column"], {}).get("times") or {}).get("ends")
        if spread:
            line += f", {time['column']} from {spread[0][:10]} to {spread[1][:10]}"
        if info.get("small"):
            line += ", small: only types, kinds and shares"
        items.append({"text": line, "details": ([info["comment"]] if info.get("comment") else []) + plain_facts(profile, t), "table": t, "rows": info["rows"], "columns": len(info["columns"]), "rules": len(mine)})
    links = [f"{b['from'][0]}.{' + '.join(b['from'][1:])} -> {b['to'][0]}" for b in profile.get("between") or []]
    if links:
        items.append({"text": "Relations: " + "; ".join(links)})
    items.append({"text": f"Also here: {len(rules)} rules (sums, order of dates, what is null when, dependences, correlations, season, changes), {len(wrong)} faults, "
                          f"{len(profile.get('left_out') or [])} things left out on purpose."})
    kind = label_of(profile)["state"]
    first = next(iter(profile["tables"]), None)
    return {"title": f"Profile of {len(profile['tables'])} tables, {kind}, made {profile.get('made_at', '')}", "items": items, "next": ["rules", f"columns {shlex.quote(first)}", "help"] if first else ["help"]}


def key_words(info):
    return " + ".join(info["keys"][0]) + (" once equal rows are taken away" if repeats(info) else "")


def summary(name, c, rows=0, least=0):
    """One column in a few words. rows, least: a rest of fewer rows gets no figure."""
    if shares_of(c):
        parts = [f"{say_place(name, c, i)} {percent(s)}" for i, s in enumerate(shares_of(c)[:6])]
        more = len(shares_of(c)) - 6
        return ", ".join(parts) + (f", {more} more" if more > 0 else "") + (f", {rest}" if (rest := rest_words(c, rows, least)) else "")
    if (c.get("numbers") or {}).get("quantiles"):
        x = c["numbers"]
        return f"{number(x['ends'][0])} to {number(x['ends'][1])}, median {number(dict(map(tuple, x['quantiles']))[.5])}"
    if (c.get("times") or {}).get("quantiles"):
        x = c["times"]
        return f"{number(x['ends'][0])} to {number(x['ends'][1])}, by {x['grain']}" + (", has odd dates" if x.get("odd_share") else "")
    patterns = (c.get("text") or {}).get("patterns") or []
    return "like " + ", ".join(p for p, _ in patterns[:3]) if patterns else ""


def say_columns(profile, words):
    t = find_table(profile, words)
    items = []
    for name, c in profile["tables"][t]["columns"].items():
        kind = c["kind"] + (f" ({c['part']})" if c.get("part") else "")
        parts = [f"{name}  {c['type']}  {kind}", "never null" if not c.get("nulls") else f"{percent(c['nulls'])} null", f"{number(c.get('distinct'))} different"]
        text = summary(name, c, profile["tables"][t]["rows"], few_rows(profile))
        items.append({"text": cut("; ".join(parts) + (f"; {text}" if text else "")), "raw": True, "column": name, "type": c["type"], "kind": c["kind"], "nulls": c.get("nulls"), "distinct": c.get("distinct")})
    info = profile["tables"][t]
    first = next(iter(info["columns"]), "")
    return {"title": f"{t}: {number(info['rows'])} rows, {len(info['columns'])} columns", "items": items, "next": [f"{verb} {shlex.quote(n)}" for verb, n in (("column", f"{t}.{first}"), ("rules", t), ("faults", t))]}


def say_column(profile, words):
    t, name = find_column(profile, words)
    info = profile["tables"][t]
    c = info["columns"][name]
    filled = info["rows"] * (1 - (c.get("nulls") or 0))
    items = []
    add = lambda label, text, **data: items.append({"text": f"{label}: {text}", **data})
    add("type", f"{c['type']}, kind {c['kind']}" + (f" ({c['part']})" if c.get("part") else "") + (f", {percent(c['sure'])} sure" if c.get("sure") else "") + (f" by {c['why']}" if c.get("why") else ""))
    if c.get("comment"):
        add("comment", c["comment"])
    add("filled", f"{percent(c.get('nulls'))} null, {percent(c.get('empty') or 0)} empty text; {number(c.get('distinct'))} different values" + (" (never repeats)" if c.get("distinct_share") == 1 else f" ({percent(c.get('distinct_share'))} of the filled rows)"))
    listed = shares_of(c)
    if listed:
        where = "values" if c.get("values") else "hidden values by place"
        text = ", ".join(f"{i}: {say_place(name, c, i)} {percent(s)}" for i, s in enumerate(listed[:30]))
        rest = (f"; {len(listed) - 30} more: add --json" if len(listed) > 30 else "") + (f"; {left.replace('others', 'all others', 1) if '%' in left else left}" if (left := rest_words(c, info["rows"], few_rows(profile))) else "")
        add(where, text + rest, values=[{"place": i, "name": place_name(name, c, i), "hidden": is_hidden(c, i), "share": s} for i, s in enumerate(listed)])
    if how := c.get("read_as"):
        add("read as", f"{how['as']} stored as text" + (f", like {how['format']}" if how.get("format") else f", '{how['decimal']}' for decimals" + (f", '{how['thousands']}' for thousands" if how.get("thousands") else "")) + f"; {percent(how['share'])} of the filled rows fit")
    if c.get("unsure"):
        add("in doubt", f"{c['unsure']}: measured as it is written")
    x = c.get("numbers")
    if x:
        add("spread", spread_words(x, rows=filled), quantiles=x["quantiles"], ends=x["ends"])
        add("quantiles", ", ".join(f"{p * 100:g} % {number(v)}" for p, v in x["quantiles"] if min(p, 1 - p) * filled >= profile["least"] or not profile.get("anonymized")))
        extra = [f"{percent(x[k])} {words}" for k, words in (("zero", "zero"), ("negative", "negative"), ("not_finite", "NaN or infinite")) if x.get(k)]
        extra += [f"{percent(v)} far {k}" for k, v in (x.get("outliers") or {}).items() if v]
        extra += [f"in steps of {number(x['step'])}"] if x.get("step") else []
        extra += ["whole numbers" if x.get("integer") else f"{x['decimals']} decimals"] if x.get("decimals") is not None else []
        add("also", ", ".join(extra))
        if x.get("spikes"):
            add("spikes", ", ".join(f"{number(v)} {percent(s)}" for v, s in x["spikes"]), spikes=x["spikes"])
        if x.get("endings"):
            add("endings", ", ".join(f"{v:.{x.get('decimals') or 2}f} {percent(s)}" for v, s in x["endings"]), endings=x["endings"])
    x = c.get("times")
    if x:
        add("spread", spread_words(x, rows=filled) + f"; to the {x['grain']}" + (", with time zone (measured in UTC)" if x.get("has_zone") else ""), quantiles=x["quantiles"], ends=x["ends"])
        if x.get("peaks"):
            add("peak days", ", ".join(f"{day[:10]} {percent(s)}" for day, s in x["peaks"]), peaks=x["peaks"])
        if x.get("weekday"):
            add("weekdays", ", ".join(f"{d[:3]} {percent(s)}" for d, s in zip(DAYS, x["weekday"])), weekday=x["weekday"])
        if x.get("hour"):
            add("hours", ", ".join(f"{h}: {percent(s)}" for h, s in enumerate(x["hour"])), hour=x["hour"])
        if x.get("month"):
            add("months", ", ".join(f"{m}: {percent(s)}" for m, s in enumerate(x["month"], 1)), month=x["month"])
        extra = [f"{percent(x['gaps'])} of the days have no row"] if x.get("gaps") else []
        extra += [f"odd dates {percent(x['odd_share'])}: " + ", ".join(f"{number(v)} {percent(s)}" for v, s in x.get("odd") or [])] if x.get("odd_share") else []
        extra += [f"infinite {percent(x['infinite'])}"] if x.get("infinite") else []
        if extra:
            add("also", ", ".join(extra))
    x = c.get("text")
    if x:
        if x.get("patterns"):
            add("patterns", ", ".join(f"{p} {percent(s)}" for p, s in x["patterns"]) + "  (A upper case, a other letter, 9 digit)", patterns=x["patterns"])
        if x.get("prefix"):
            add("begins with", f"'{x['prefix'][0]}' in {percent(x['prefix'][1])}")
        for part in ("length", "words"):
            if x.get(part):
                add(part, spread_words(x[part], rows=filled))
        extra = [f"{k} case {percent(v)}" for k, v in (x.get("case") or {}).items() if v] + [f"space at the {k} {percent(v)}" for k, v in (x.get("spaces") or {}).items() if v]
        extra += [f"other spelling of a frequent value {percent(x['other_spelling'])}"] if x.get("other_spelling") else []
        extra += [f"language {x['language']}"] if x.get("language") else []
        if extra:
            add("also", ", ".join(extra))
    if c.get("per_value") and (c.get("distinct_share") or 0) < 1:
        add("rows per different value", spread_words(c["per_value"], rows=c.get("distinct")))
    x = c.get("sequence")
    if x:
        restarts = f"; starts again for each {' + '.join(x['restarts_per'])}" if x.get("restarts_per") else ""
        add("sequence", ("grows with the rows" if x.get("grows_with_row") else "does not grow with the rows") + f", {percent(x.get('gaps') or 0)} of the numbers left out" + restarts)
    out = [str(h) for h in c.get("hidden") or []] + [o.split(":", 1)[-1].strip() for o in profile.get("left_out") or [] if o.startswith(f"{t}.{name}:")]
    if out:
        add("not shown", "; ".join(dict.fromkeys(out)))
    mine = once(profile, facts(profile, t, name))
    if mine:
        add(f"{len(mine)} rules name it", "; ".join(f["text"] for f in mine[:3]) + ("; …" if len(mine) > 3 else ""))
    return {"title": f"{t}.{name}", "items": items, "next": ([f"rules {shlex.quote(f'{t}.{name}')}"] if mine else []) + [f"columns {shlex.quote(t)}"]}


def rule_items(found, all_lines=False):
    """Long lists are cut after 8 lines, unless one column was asked for."""
    items = []
    for f in found:
        figures = [percent(f["share"])] if f["share"] is not None and f["sort"] not in ("relation", "spike", "ending", "peak day") else []
        figures += [f"{number(f['rows'])} rows"] if f["rows"] else []
        where = ", ".join(f["tables"])
        lines = f["details"]
        if len(lines) > 9 and not all_lines:
            lines = lines[:8] + [f"{len(f['details']) - 8} more lines: rules {shlex.quote(f['columns'][-1])}"]
        items.append({"text": f"[{where}] {f['text']}" + (f"  ({' of '.join(figures)})" if figures else ""), "details": lines + ([also_words(f)] if f.get("also") else [])} | {"also": f.get("also") or []} | {k: f[k] for k in ("sort", "tables", "columns", "share", "rows", "sql", "hidden_values")})
    return items


def table_or_column(profile, words):
    if not words or words == ["all"]:
        return None, None
    text = " ".join(words)
    if any(t.lower() == text.lower() for t in profile["tables"]):
        return find_table(profile, words), None
    if "." not in text and " " not in text and not any(c.lower() == text.lower() for i in profile["tables"].values() for c in i["columns"]):
        find_table(profile, words)
    return find_column(profile, words)


def say_rules(profile, words):
    sort = next((s for s in SORTS if " ".join(words).lower().endswith(s) and " ".join(words) not in profile["tables"]), None)
    if sort:
        words = words[:len(words) - len(sort.split())]
    t, c = table_or_column(profile, words)
    found = [f for f in once(profile, facts(profile, t, c)) if sort in (None, f["sort"])]
    q = shlex.quote
    about = f" that name {t}.{c}" if c else f" of {t}" if t else ""
    more = [f"rules {q(n)}" for n in list(profile["tables"])[:2]] if not t else [f"columns {q(t)}", f"faults {q(t)}"] if not c else [f"rules {q(t)}"]
    weak = sum(r is not None and i < j and abs(r) < .1 for name, info in profile["tables"].items() if t in (None, name) and not c
               for i, row in enumerate(((info.get("within") or {}).get("rank_correlation") or {}).get("matrix") or []) for j, r in enumerate(row))
    note = f"{weak} pairs of columns have next to no correlation (below 0.1) and are not listed." if weak and not sort else None
    if len(found) > 25 and not sort:
        counts = [(s, sum(f["sort"] == s for f in found)) for s in SORTS]
        note = f"For one sort only: rules {q(t) + ' ' if t else ''}limit. Here: " + ", ".join(f"{s} {n}" for s, n in counts if n) + "."
    return {"title": f"{len(found)} rules{about}" + (f" of the sort {sort}" if sort else "") + ", strongest first", "items": rule_items(found, c is not None), "next": more, "note": note}


def say_relations(profile, words):
    t = find_table(profile, words) if words else None
    found = [f for f in once(profile, facts(profile, t)) if f["sort"] == "relation" or len(f["tables"]) > 1]
    found.sort(key=lambda f: f["sort"] != "relation")          # the relations first, then the rules across tables by strength
    return {"title": f"{sum(f['sort'] == 'relation' for f in found)} relations" + (f" of {t}" if t else "") + ", with the rules across tables", "items": rule_items(found), "next": [f"rules {shlex.quote(t)}" if t else "rules", "tables"]}


def say_faults(profile, words):
    t = find_table(profile, words) if words else None
    found = faults(profile, t)
    items = [{"text": f"{f['table']}{'.' + f['column'] if f['column'] else ''}: {percent(f['share'])} {f['text']}", "details": [f"the same rows most likely also break: {'; '.join(f['also'][:3])}" + (f"; and {len(f['also']) - 3} more" if len(f["also"]) > 3 else "")] if f["also"] else [],
              **{k: f[k] for k in ("table", "column", "share", "also")}} for f in found]
    return {"title": f"{len(found)} faults and oddities" + (f" of {t}" if t else "") + ": what looks wrong, then nulls, then values far out; biggest share first", "items": items, "next": [f"rules {shlex.quote(t)}" if t else "rules"]}


# --- made rows ---

def made_tables(profile):
    """An in-memory DuckDB with made rows of all tables and no way to a file or the network."""
    biggest = max((i["rows"] for i in profile["tables"].values()), default=0)
    times = min(1, SQL_ROWS / max(biggest, 1))
    con = connect()
    files = made_files(profile, times)
    for table, file in files:
        con.execute(f"CREATE TABLE {quote(table)} AS SELECT * FROM read_parquet({literal(file)})")
    if files and not profile["anonymized"]:                   # rows with real values in them are not kept
        shutil.rmtree(files[0][1].parent, ignore_errors=True)
    for setting in ("autoload_known_extensions = false", "python_enable_replacements = false", "enable_external_access = false", "lock_configuration = true"):
        con.execute(f"SET {setting}")
    return con, times


def made_files(profile, times):
    """Making takes seconds, so the made rows of a profile are kept in the temp folder for the next question."""
    from . import make
    text = json.dumps([profile, times], sort_keys=True, default=str) + Path(make.__file__).read_text(encoding="utf-8")
    home = Path(tempfile.gettempdir()) / f"profiler-made-{getpass.getuser()}"
    home.mkdir(mode=0o700, exist_ok=True)
    if home.is_symlink() or hasattr(os, "getuid") and home.stat().st_uid != os.getuid():
        raise Problem(f"The folder {home} belongs to somebody else. Set TMPDIR to a folder of your own.")
    folder = home / hashlib.sha256(text.encode()).hexdigest()[:24]
    files = [(t, folder / f"{i}.parquet") for i, t in enumerate(profile["tables"])]
    if not folder.exists():
        for old in home.iterdir():                            # one profile at a time is enough
            shutil.rmtree(old, ignore_errors=True)
        part = Path(tempfile.mkdtemp(dir=home))
        name = {t: file.stem for t, file in files}
        make.write(((name[t], batch) for t, batch in make.make(profile, None if times == 1 else times, 1)), part)
        try:
            part.rename(folder)
        except OSError:                                       # another question was faster
            shutil.rmtree(part, ignore_errors=True)
    return [(t, f) for t, f in files if f.exists()]


def show_value(v):
    text = "null" if v is None else number(v) if isinstance(v, float) else str(v)
    return " ".join(text.split()) if len(text) < 60 else " ".join(text.split())[:59] + "…"


def grid(names, rows):
    cells = [[show_value(v) for v in names], *([show_value(v) for v in r] for r in rows)]
    wide = [max(len(r[i]) for r in cells) for i in range(len(names))]
    items = [{"text": " | ".join(v.ljust(w) for v, w in zip(r, wide)).rstrip(), "raw": True} for r in cells]
    for item, values in zip(items, [names, *rows]):
        item["row"] = [None if isinstance(v, float) and not math.isfinite(v) else v if v is None or isinstance(v, (bool, int, float, str)) else str(v) for v in values]
    return items


def query(con, sql, limit):
    timer = threading.Timer(SQL_SECONDS, con.interrupt)
    timer.start()
    try:
        cursor = con.execute(sql)
        names = [d[0] for d in cursor.description or []]
        return names, cursor.fetchmany(limit + 1) if names else []
    except Exception as e:                                    # any failure of a query is an answer, not a crash
        if "INTERRUPT" in str(e).upper():
            raise Problem(f"The query ran longer than {SQL_SECONDS} seconds and was stopped. Make it smaller.") from None
        raise Problem("The query does not run on the made rows: " + cut(" ".join(str(e).split()), 300)) from None
    finally:
        timer.cancel()


def table_answer(title, names, rows, limit, note, next):
    items = grid(names, rows[:limit])
    if max(len(i["text"]) for i in items) > WIDTH:
        heads, at = items[0]["text"].split(" | "), 0
        for fits, head in enumerate(heads):
            at += len(head) + 3
            if at > WIDTH + 2:
                note = f"Not on the screen: {', '.join(names[fits:])}. Select fewer columns, or add --json. " + note
                break
    out = {"title": title, "items": items, "note": note, "next": next}
    if len(rows) > limit:
        out["note"] = f"Only the first {limit} rows are shown: add LIMIT, or count and group. " + note
    return out


def say_rows(profile, words):
    from .make import empty_words
    count = 10
    if len(words) > 1 and words[-1].isdigit():
        count, words = int(words[-1]), words[:-1]
    t = find_table(profile, words)
    limit = min(max(count, 1), ROOM - 1)
    con, _ = made_tables(profile)
    with con:
        names, rows = query(con, f"SELECT * FROM {quote(t)} LIMIT {limit}", limit)
    more = f" At most {limit} fit on one screen; files with more: python -m profiler make." if count > limit else ""
    return table_answer(f"{len(rows)} made rows of {t}", names, rows, limit, " ".join(filter(None, [("Invented rows, no real one." if profile["anonymized"] else "Made rows with real values in them.") + more, empty_words(profile, t)])), [f"columns {shlex.quote(t)}", "sql " + shlex.quote(f"SELECT … FROM {t if t.isidentifier() else quote(t)}")])


def say_sql(profile, words):
    sql = " ".join(words).strip().rstrip(";")
    if not sql:
        raise Problem('Write the query after sql, for example: sql "SELECT count(*) FROM orders".')
    con, times = made_tables(profile)
    with con:
        names, rows = query(con, sql, ROOM - 1)
        if not names:
            raise Problem("This statement gives no rows. Ask with a SELECT.")
        broken = broken_rules(con, profile, sql)
    size = "as many made rows as the real tables have" if times == 1 else f"made rows, {percent(times)} of the real number"
    note = "The answer is about made rows: near the real figures, not equal to them."
    if broken:
        note += f" The made rows used here break {len(broken)} of the profile's rules, so do not count on these: " + "; ".join(f"{text} ({percent(real)}, here {percent(made)})" for text, real, made in broken[:3]) + ("; …" if len(broken) > 3 else "")
    out = table_answer(f"{min(len(rows), ROOM - 1)} rows from {size}", names, rows, ROOM - 1, note, ["rules"])
    return out | {"broken_rules": [{"text": text, "profile": real, "made_rows": made} for text, real, made in broken]}


def broken_rules(con, profile, sql):
    """Rules of the profile about the tables and columns of this query that the made rows do not hold."""
    text, out, end = sql.lower(), [], time.monotonic() + RULE_SECONDS
    named = lambda name: re.search(rf"(?<!\w){re.escape(name.lower())}(?!\w)", text)
    for f in facts(profile):
        if not f["tested"] or f["share"] is None or not all(map(named, f["tables"])):
            continue
        if "*" not in re.sub(r"count\(\s*\*\s*\)", "", text) and not all(named(next(c[len(t) + 1:] for t in f["tables"] if c.startswith(t + "."))) for c in f["columns"][:2]):
            continue
        if time.monotonic() > end:
            break
        try:
            share, rows = con.execute(f["sql"]).fetchone()
        except Exception:                                     # a rule that cannot be tried says nothing about the answer
            continue
        if rows and share is not None and rows >= 20 and abs(share - f["share"]) > .05 + 3 * (f["share"] * (1 - f["share"]) / rows) ** .5:
            out.append((f["text"], f["share"], float(share)))
    return out
