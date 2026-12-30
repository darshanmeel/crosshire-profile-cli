"""The folder for an AI agent: profile, README, schema.sql, and made rows when asked for."""
import json
import shlex
import shutil
from pathlib import Path

from .ask import key_words, summary
from .facts import Problem, facts, few_rows, number, percent, quote, repeats

README = """\
# {title}

{label}

**This folder describes real tables without their rows. Find the rules in it, and hand them back as SQL that runs on the real tables.**

You see figures, shares, patterns and rules. No real row is here. The real tables have the same names, columns and types as `schema.sql`.

| File | What it is |
|---|---|
| `profile.json` | the profile. Big: ask it questions instead of loading it |
| `schema.sql` | the tables, with kind, nulls and relations as comments |
{rows_line}
## Tables
{tables}

## Ask
Run from the folder of the package `profiler` (Python with duckdb and numpy), with the path to this `profile.json`:

```
python -m profiler ask profile.json tables                    begin here
python -m profiler ask profile.json rules {first}             every rule in one sentence, strongest first
python -m profiler ask profile.json columns {first}           one line for each column
python -m profiler ask profile.json column {column}
python -m profiler ask profile.json relations
python -m profiler ask profile.json faults
python -m profiler ask profile.json sql "SELECT count(*) FROM {first_sql}"      on made rows
python -m profiler ask profile.json help                      places, shares, spreads
```

Add `--json` for programs: each rule then comes with its SQL. A long answer has pages: add `page 2`.

Without the package: read `profile.json` with a script. `tables.<name>.columns` holds the columns, `tables.<name>.within` the rules of one table, `between` the relations, `over_time` growth, season and changes.

## Be careful
- **Shares** are 0 to 1 of all rows. A rule has its own `rows`, those it applies to. 0 is never and 1 is always.
- **Counts** have two digits that matter. Groups below {least} rows are left out, so "never" can mean "very rarely".
- **Categories are named by their place**, 0 is the most frequent value. `channel_1` stands for a hidden value: do not write it in SQL for the real tables. Find it there by its rank, or say that the value has to be filled in.
- **The lowest and highest figures** are means of {least} rows. Do not take them for exact limits.
- **"without the highest rows"** beside a mean: the end was cut, because few rows or persons stand there. Do not work out sums or revenue from it: the real figure is higher.
- **"a few others"**: other values exist, but too few rows hold them to give a figure. Do not work it out from other tables.
- **Made rows are not real.** They show what a query gives back, they prove nothing. `sql` names the rules that the made rows behind an answer break.
- A strong link is not a cause.

## Hand back a rule
One rule, one query that gives one row: the share of rows where it holds, and the number of rows it was tried on. DuckDB SQL, every name in double quotes, only SELECT.

```sql
-- {rule}
-- expected share: {share}
{sql};
```

Say for each rule how sure you are and from which figures it comes. Whoever holds the real tables runs the queries: only then is a rule true.

## What is not here
{left_out}
This is not formal differential privacy. Do not try to find persons in it.
"""


def write_agent_folder(profile, out, rows=None):
    """rows: None for no rows, else as in make: {table: n} or a number (factor)."""
    from .label import CHECKED, UNPROVEN, label_of, make_label, write_beside
    from .sources import deeper_tables, table_files
    if (label := label_of(profile))["state"] != CHECKED:
        raise Problem(f"An agent gets only a profile that is {CHECKED}. This one is {label['state']}. "
                      + ("Compare it with the real tables: python -m profiler check <profile.json> --source <tables>" if profile["anonymized"] else "Close it first: python -m profiler profile <tables> --anonymize -o closed.profile.json"))
    out = Path(out)
    others = [f for f in table_files(out) if f.name != "profile.json"] or [out / x for x in ("README.md", "schema.sql", "rows") if (out / x).exists() and not (out / "profile.json").exists()]
    if not others and (deeper := deeper_tables(out)) and deeper != out / "rows" and out / "rows" not in deeper.parents:
        others = [deeper]
    if others:
        raise Problem(f"{out} holds {others[0].name} already, which does not belong to an agent folder. Nothing was written. Take a new folder.")
    out.mkdir(parents=True, exist_ok=True)
    (out / "profile.json").write_text(json.dumps(profile, ensure_ascii=False, allow_nan=False), encoding="utf-8")
    (out / "schema.sql").write_text(schema(profile), encoding="utf-8")
    (out / "README.md").write_text(readme(profile, rows is not None), encoding="utf-8")
    if (out / "rows").exists():                               # rows of an earlier run do not fit this profile
        shutil.rmtree(out / "rows")
    if rows is not None:
        from .make import make, write
        write(make(profile, rows, 1), out / "rows", "parquet")
        write_beside(out / "rows", make_label(UNPROVEN, "made rows", compared="Made from a profile that was checked. To check the rows too: python -m profiler check <rows> --source <tables>"))
    return out


def readme(profile, with_rows):
    from .label import label_of
    from .make import empty_words
    tables = profile["tables"]
    first = next(iter(tables), "table")
    column = next(iter(tables[first]["columns"]), "column") if tables else "column"
    example = next((f for f in facts(profile) if f["tested"] and not f["hidden_values"] and f["share"] is not None), None)
    listed = "\n".join(f"- `{t}`: {number(i['rows'])} rows, {len(i['columns'])} columns" + (f", key {key_words(i)}" if i.get("keys") else "") + (", small: only types, kinds and shares" if i.get("small") else "") for t, i in tables.items())
    left = profile.get("left_out") or []
    return README.format(
        label=f"{label_of(profile)['state']}: {label_of(profile)['text']}", title=f"Profile of {len(tables)} tables for an AI agent", tables=listed, least=profile["least"], first=shlex.quote(first), first_sql=first if first.isidentifier() else quote(first).replace('"', '\\"'), column=shlex.quote(f"{first}.{column}"),
        rows_line=f"| `rows/` | made rows, one Parquet file for each table. They come from the checked profile and were not compared with the real tables themselves{('. ' + words) if (words := empty_words(profile)) else ''} |\n" if with_rows else "",
        rule=example["text"] if example else "order_id never repeats", share=percent(example["share"]) if example else "100 %", sql=example["sql"] if example else 'SELECT 1 AS share, count(*) AS rows FROM "table"',
        left_out="".join(f"- {x}\n" for x in left[:15]) + (f"- and {len(left) - 15} more, in `left_out` of `profile.json`\n" if len(left) > 15 else "") + "\n")


def schema(profile):
    """CREATE TABLE statements. Everything beside names and types is a comment."""
    line = lambda x: " ".join(str(x).split())
    out = [f"-- Tables of the profile made {line(profile.get('made_at', ''))}. Figures are rounded, ranges are not exact limits.\n"]
    links = {}
    for b in profile.get("between") or []:
        links.setdefault((b["from"][0], b["from"][-1] if len(b["from"]) == 2 else None), []).append(b)
    for t, info in profile["tables"].items():
        out.append(f"\n-- {number(info['rows'])} rows" + (f". {line(info['comment'])}" if info.get("comment") else ""))
        for key in info.get("keys") or []:
            out.append(f"-- key: {line(' + '.join(key))}" + (" once equal rows are taken away" if repeats(info) else ""))
        for b in links.get((t, None), []):
            out.append(f"-- {line(' + '.join(b['from'][1:]))} -> {line(b['to'][0])}: {percent(b['found'])} found")
        out.append(f"CREATE TABLE {quote(t)} (")
        columns = list(info["columns"].items())
        for i, (name, c) in enumerate(columns):
            notes = [c["kind"], f"{percent(c['nulls'])} null" if c.get("nulls") else "never null", summary(name, c, info["rows"], few_rows(profile))]
            notes += [f"-> {b['to'][0]}.{b['to'][1]}, {percent(b['orphans'])} orphans" for b in links.get((t, name), [])]
            notes += [c["comment"]] if c.get("comment") else []
            out.append(f"  {quote(name)} {c['type']}{',' if i < len(columns) - 1 else ''}  -- {line('; '.join(n for n in notes if n))}")
        out.append(");")
    return "\n".join(out) + "\n"
