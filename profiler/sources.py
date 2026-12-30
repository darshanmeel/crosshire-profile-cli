"""Opens CSV, JSON, Parquet files, folders of them and DuckDB files as views. Reads only.

No error message of this part holds a value of the data: DuckDB often quotes the row that
failed, so its message is replaced by a plain one.
"""
import csv
import gzip
import itertools
import json
import os
import re
import shutil
import signal
import sys
import tempfile
import threading
import weakref
from pathlib import Path

import duckdb

from . import kinds

FORMS = {".csv": "csv", ".tsv": "csv", ".txt": "csv", ".json": "json", ".jsonl": "json", ".ndjson": "json",
         ".parquet": "parquet", ".pq": "parquet"}
DATABASE = re.compile(r"(?P<path>.+\.(?:duckdb|ddb|db))(?::(?P<table>[^/\\]+))?$", re.I)


NUMBER = itertools.count()          # each opened file gets its own copy: the made customers.csv must not replace the real one


SAID = []          # warnings of the last command, for --json


class SourceError(Exception):
    """Something is wrong with a source. The message is safe to print."""


class Failed(SourceError):
    """A file or database could not be read: not a wrong call, so the exit code is 1."""
    failed = True


def connect(memory="1GB", threads=4):
    """The only place that opens a connection. Its temp folder goes away with it, also when the program is stopped."""
    if threading.current_thread() is threading.main_thread() and signal.getsignal(signal.SIGTERM) is signal.SIG_DFL:
        signal.signal(signal.SIGTERM, _stopped)
    _sweep()
    temp = tempfile.mkdtemp(prefix=f"profiler_{os.getpid()}_")
    con = duckdb.connect(config={"memory_limit": memory, "threads": threads, "temp_directory": temp,
                                 "autoinstall_known_extensions": False})
    con.execute("SET TimeZone = 'UTC'")
    weakref.finalize(con, shutil.rmtree, temp, ignore_errors=True)
    return con


def _stopped(*_):
    """A plain kill ends the program without the usual clean-up: the folder with the rows goes first."""
    for own in Path(tempfile.gettempdir()).glob(f"profiler_{os.getpid()}_*"):
        shutil.rmtree(own, ignore_errors=True)
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    os.kill(os.getpid(), signal.SIGTERM)


def _sweep():
    """Folders of runs that were killed hold real rows: they go at the next start."""
    for old in Path(tempfile.gettempdir()).glob("profiler_*_*"):
        pid = old.name.split("_")[1]
        try:
            if pid.isdigit() and old.stat().st_uid == os.getuid() and (not _runs(int(pid)) or _started(int(pid)) > old.stat().st_ctime + 5):
                shutil.rmtree(old, ignore_errors=True)
        except (OSError, AttributeError):          # gone meanwhile, or a system without user numbers
            continue


def _started(pid):
    """When the program with this number began: after a restart the number can belong to another one. 0: not known."""
    try:
        ticks = int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19])
        boot = next(int(line.split()[1]) for line in open("/proc/stat") if line.startswith("btime"))
        return boot + ticks / os.sysconf("SC_CLK_TCK")
    except (OSError, StopIteration, ValueError, IndexError):
        return 0


def _runs(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def quote(name):
    return '"' + name.replace('"', '""') + '"'


def literal(text):
    return "'" + str(text).replace("'", "''") + "'"


def bare(view):
    """The name of the table in a view such as main."days"."""
    return re.sub(r'^\w+\.(?=")', "", view)[1:-1].replace('""', '"')


def as_path(path):
    """The path for DuckDB, which reads [, * and ? as a pattern: orders[1].csv would give the rows of orders1.csv."""
    return literal(re.sub(r"[\[*?]", lambda m: f"[{m[0]}]", str(path)))


def table_files(folder):
    """The files of a folder that hold tables."""
    folder = Path(folder)
    return sorted(f for f in folder.iterdir() if f.is_file() and not f.name.endswith("LABEL.txt") and (_form(f) or DATABASE.match(f.name))) if folder.is_dir() else []


def deeper_tables(folder):
    """The first folder below this one that holds tables too: nobody would read or check them."""
    return next((Path(d) for d, *_ in os.walk(folder) if Path(d) != Path(folder) and table_files(d)), None)


# --- numbers and dates that are stored as text ---

DAYS = [f"{a}{m}{b}{m}{c}" for m in "-/." for a, b, c in (("%Y", "%m", "%d"), ("%d", "%m", "%Y"), ("%m", "%d", "%Y"), ("%-d", "%-m", "%Y"), ("%-m", "%-d", "%Y"),
                                                          ("%d", "%m", "%y"), ("%m", "%d", "%y"), ("%-d", "%-m", "%y"), ("%-m", "%-d", "%y"))
        if m != "." or b not in ("%d", "%-d")] + ["%Y%m%d", "%d-%b-%Y", "%d %b %Y"]
CLOCKS = [f"{t}{z}" for t in ("%H:%M:%S", "%H:%M", "%H:%M:%S.%g", "%H:%M:%S.%f", "%I:%M:%S %p", "%-I:%M:%S %p", "%I:%M %p", "%-I:%M %p") for z in ("", "Z", " UTC", "%z", ":00")]
FORMATS = set(DAYS) | {f"{d}{s}{c}" for d in DAYS for s in " T" for c in CLOCKS}


def read_sql(name, column=None):
    """SQL that reads a column as what it is; NULL where a text does not fit. `column`: its entry in the profile."""
    how, q = (column or {}).get("read_as"), quote(name)
    if not how:
        return q
    if how["as"] == "number":
        text = f"trim({q}::VARCHAR)"
        if how.get("thousands"):
            text = f"replace({text}, {literal(how['thousands'])}, '')"
        return f"TRY_CAST({text if how['decimal'] == '.' else f"replace({text}, {literal(how['decimal'])}, '.')"} AS DOUBLE)"
    return f"try_strptime(trim({q}::VARCHAR), {literal(how['format'])})::{'DATE' if how['as'] == 'date' else 'TIMESTAMP'}"


def write_sql(expression, column=None):
    """The way back: SQL that writes a number or date as the text, or the whole number, that the column holds."""
    how = (column or {}).get("read_as")
    if not how:
        return expression
    whole = re.match(r"U?(TINY|SMALL|BIG|HUGE)?INT", column["type"])
    if how["as"] != "number":
        text = f"strftime(({expression})::{'DATE' if how['as'] == 'date' else 'TIMESTAMP'}, {literal(how['format'])})"
        return f"{text}::{column['type']}" if whole else text
    digits, marks = how.get("digits"), (how.get("thousands") or ".") + how["decimal"]
    text = f"format('{{:{',' if how.get('thousands') else ''}.{6 if digits is None else digits}f}}', ({expression})::DOUBLE)"
    if digits is None:          # as many places as the number needs
        text = f"rtrim(rtrim({text}, '0'), '.')"
    return text if marks in ("..", ",.") else f"translate({text}, ',.', {literal(marks)})"


def safe_message(error):
    """A DuckDB error without its text, which may quote a row."""
    line = re.search(r"\bLine: (\d+)", str(error))
    return type(error).__name__ + (f" in line {line[1]}" if line else "")


def open_sources(con, args, header=None, schema="tables_in", read=None):
    """{table: view} for all sources; the view is quoted and ready for FROM. header=False: CSV files have no line with names.
    The views have a schema of their own: a source called days is not mixed up with the temporary table days of this
    program. The schema main would not do, because main.days gives the temporary table too.
    read: tables, queries, limit, yes, timeout, for databases."""
    con.execute(f"CREATE SCHEMA IF NOT EXISTS {schema}; USE {schema}")
    try:
        return _open(con, args, header, schema, read or {})
    finally:
        con.execute("USE main")


def no_secrets(args):
    """A whole address in the place of a name can hold a password: it is not repeated in an error."""
    if any(re.search(r"://|\bpassword\s*=|\bpwd\s*=", str(a), re.I) for a in args):
        raise SourceError("An address does not belong on the command line, it can hold a password. Put it into an environment variable, and write env:NAME/schema.")


def _open(con, args, header, schema_, read):
    views, origin = {}, {}
    from . import databases
    no_secrets(args)
    there = {str(a): databases.address_of(str(a), read) for a in args}
    if any(read.get(k) for k in ("tables", "queries", "limit")) and not all(there.values()):
        raise SourceError("--tables, --query and --limit are for databases. For files name the files, and use --sample.")
    found = _from_databases(con, [a for a in there.values() if a], read) + [x for arg, address in there.items() if not address for x in _find(con, arg, header)]
    names = [t.lower() for t, *_ in found]
    for table, where, open_one, *schema in found:
        if schema and names.count(table.lower()) > 1:                      # the same name in two schemas of a database
            table = f"{schema[0]}.{table}"
        same = next((t for t in views if t.lower() == table.lower()), None)      # DuckDB ignores case in names
        if same:
            raise SourceError(f"Two sources have the name {table}: {origin[same]} and {where}. Rename one of them, or profile them one after the other.")
        try:
            open_one(table)
        except duckdb.Error as e:
            raise Failed(f"{where} cannot be read ({safe_message(e)}).") from None
        views[table], origin[table] = f"{schema_}.{quote(table)}", where
    if not views:
        raise SourceError("No source given.")
    return views


def _from_databases(con, addresses, read):
    from . import databases
    if not addresses:
        return []
    temp = Path(con.execute("SELECT current_setting('temp_directory')").fetchone()[0])
    temp.mkdir(exist_ok=True)
    con.execute("CREATE TEMP TABLE IF NOT EXISTS how_read (t VARCHAR, how VARCHAR)")
    out = []
    for name, schema, where, file, types, how in databases.read_all(addresses, read, temp):
        def open_one(table, file=file, types=types, how=how):
            own = temp / f"source_{next(NUMBER)}.parquet"          # two calls must not share a file
            os.replace(file, own)
            as_type = ", ".join(f"{quote(c)}::{t} AS {quote(c)}" for c, t in types.items())
            con.execute(f"CREATE VIEW {quote(table)} AS SELECT *{f' REPLACE ({as_type})' if types else ''} FROM read_parquet({literal(own)})")
            con.execute("INSERT INTO how_read VALUES (?, ?)", [table, json.dumps(how)])
        out.append((name, where, open_one, *([schema] if schema else [])))
    return out


def how_read(con):
    """{table: {database, there, read, sample, with}} of the tables that came from a database."""
    known = con.execute("SELECT 1 FROM duckdb_tables() WHERE temporary AND table_name = 'how_read'").fetchone()
    return {t: json.loads(how) for t, how in con.execute("SELECT t, how FROM how_read").fetchall()} if known else {}


def look(args, read=None):
    """What the sources are, without reading a row: [{table, from, bytes}], for databases also the rows and the statement."""
    from . import databases
    con, out, read = connect(), [], read or {}
    no_secrets(args)
    there = {str(a): databases.address_of(str(a), read) for a in args}
    if addresses := [a for a in there.values() if a]:
        opened = databases.open_plans(addresses, read)
        for db, plans in opened:
            out += [{"table": p["name"], "from": f"{db['kind']}:{db['name']}" + (f"/{p['schema']}" if p["schema"] else ""), "bytes": p["bytes"], "rows": p["rows"], "sql": p["sql"]} for p in plans]
            databases.close(db)
    for arg in [a for a, address in there.items() if not address]:
        for table, where, *_ in _find(con, str(arg), None):
            file = Path(where) if Path(where).is_file() else None
            out.append({"table": table, "from": where, "bytes": file.stat().st_size if file else None, "rows": None})
    return out


def _find(con, arg, header):
    """The tables behind one argument: name, where it is, function that makes the view."""
    path = Path(arg).expanduser()
    if path.is_dir():
        files = sorted(f for f in path.iterdir() if f.is_file() and _form(f) and not f.name.endswith("LABEL.txt"))
        if not files:
            raise Failed(f"{arg}: no CSV, JSON or Parquet file in this folder.")
        return [_file(con, f, header) for f in files]
    if match := DATABASE.match(arg):
        return _database(con, Path(match["path"]).expanduser(), match["table"])
    if not path.is_file():
        raise Failed(f"{arg}: no such file or folder.")
    if not _form(path):
        raise Failed(f"{arg}: not a CSV, JSON, Parquet or DuckDB file.")
    return [_file(con, path, header)]


def _form(path):
    ends = [s.lower() for s in path.suffixes]
    ends = ends[:-1] if ends and ends[-1] in (".gz", ".zst") else ends
    return FORMS.get(ends[-1]) if ends else None


def _file(con, path, header):
    form = _form(path)
    name = re.sub(r"\.[^.]+(\.gz|\.zst)?$", "", path.name, flags=re.I)
    if form == "parquet":
        return name, str(path), lambda t: con.execute(f"CREATE VIEW {quote(t)} AS FROM read_parquet({as_path(path)})")
    return name, str(path), lambda t: _copy(con, t, path, form, header)


def _copy(con, table, path, form, header):
    """CSV and JSON are read once into a temporary Parquet file: later passes are fast, bad rows show up here."""
    temp = Path(con.execute("SELECT current_setting('temp_directory')").fetchone()[0])
    temp.mkdir(exist_ok=True)
    target, name = temp / f"source_{next(NUMBER)}.parquet", path.name
    if form == "csv":
        path = _as_utf8(path, temp)
        # an empty text in quotes is not a null, but numbers in quotes may be empty: then the plain way
        plain = f"read_csv({as_path(path)}, sample_size = -1" + (", header = false" if header is False else "")
        reads = [plain + ", allow_quoted_nulls = false)", plain + ")"]
        types = [con.execute(f"DESCRIBE FROM {r}").fetchall() for r in reads]
        read = reads[0] if types[0] == types[1] else reads[1]
    else:
        read = f"read_json_auto({as_path(path)}, sample_size = -1)"
        types = [con.execute(f"DESCRIBE FROM {read}").fetchall()]
    con.execute(f"COPY (FROM {read}) TO {literal(target)} (FORMAT parquet)")
    con.execute(f"CREATE VIEW {quote(table)} AS FROM read_parquet({literal(target)})")
    if form == "csv":
        _whole_file(con, table, path, name, [c for c, *_ in types[0]], header)
        if header is None and _no_heading(con, table, [c for c, *_ in types[0]]):
            raise SourceError(f"{name}: the first line looks like a row of data, not like the names of the columns. Write a line with names above it, or use --no-header.")
        _doubtful(con, table, path, types[0])
    elif len(types[0]) > 1 and all(t.startswith("STRUCT") for _, t, *_ in types[0]) and con.execute(f"SELECT count(*) FROM {quote(table)}").fetchone()[0] == 1:
        raise Failed(f"{name}: one object that holds a record under each of its {len(types[0])} names. The names would become columns and leave with every file. Write it as a list of records.")


def _whole_file(con, table, path, name, names, header=None):
    """One broken line can turn the whole file into one column, or into one row. That must not pass as a small table."""
    help_ = "Repair the file, or export it again as Parquet."
    if len(names) == 1:
        marks = {m: names[0].count(m) for m in ",;\t|"}
        mark = max(marks, key=marks.get)
        if marks[mark]:
            lines = f"(SELECT row_number() OVER () AS i, len(string_split(line, {literal(mark)})) - 1 AS n FROM read_csv({as_path(path)}, columns = {{'line': 'VARCHAR'}}, delim = '\x01', quote = '', escape = '', header = false, auto_detect = false, max_line_size = 100000000))"
            try:
                odd = con.execute(f"SELECT min(i), count(*) FROM {lines} WHERE n <> {marks[mark]}").fetchone()
            except duckdb.Error:
                odd = (None, 0)
            raise Failed(f"{name}: the lines do not have the same number of fields" + (f", first in line {odd[0]} ({odd[1]} such lines)" if odd[0] else "") + f". The heading has {marks[mark] + 1} fields. {help_}")
    try:
        mark, skipped, escape = con.execute(f"SELECT Delimiter, SkipRows, Escape FROM sniff_csv({as_path(path)}, sample_size = -1)").fetchone()
    except duckdb.Error:
        return
    rows = con.execute(f"SELECT count(*) FROM {quote(table)}").fetchone()[0]
    if skipped > 20 or skipped > rows:
        raise Failed(f"{name}: {skipped} lines at the start would be left out, because later lines have another number of fields. {help_}")
    if skipped and header is None and all(re.fullmatch(r"column\d+", n) for n in names):          # without its name a column of persons looks neutral
        raise Failed(f"{name}: the line with the names of the columns has another number of fields than the lines below it. A value may hold the separator without quotes. {help_}")
    if skipped:
        SAID.append(f"{name}: the first {skipped} lines were left out, they do not look like the table.")
        print("WARNING " + SAID[-1], file=sys.stderr)
    # or the reader takes quotes for letters: the names would then stand in them, and look like no names
    around = [f"count(*) FILTER (regexp_full_match({quote(n)}::VARCHAR, '\\s*\".*\"\\s*'))" for n in names]
    if max(con.execute(f"SELECT {', '.join(around)} FROM {quote(table)}").fetchone()) >= 2:
        raise Failed(f"{name}: a quote is not closed, or stands in the middle of a field. {help_}")
    # a quote that is never closed takes the next lines into one field
    inner = " + ".join(f"len(regexp_extract_all({quote(n)}::VARCHAR, {literal('\n(?:[^\n' + re.escape(mark) + ']*' + re.escape(mark) + '){' + str(len(names) - 1) + '}')}))" for n in names) if len(names) > 1 and len(mark) == 1 else ""
    if inner and (lost := con.execute(f"SELECT coalesce(max(coalesce({inner.replace(' + ', ', 0) + coalesce(')}, 0)), 0) FROM {quote(table)}").fetchone()[0]) >= 2 and (_like_rows(con, table, names, mark) or not _quotes_close(path, mark, escape, rows + skipped)):
        raise Failed(f"{name}: a quote is not closed, so one field holds {lost} whole lines. {help_}")


def _like_rows(con, table, names, mark):
    """Do the lines inside a field begin like the rows of this table, with a number or a day where it has one?"""
    type_ = con.execute(f"SELECT typeof({quote(names[0])}) FROM {quote(table)} WHERE {quote(names[0])} IS NOT NULL LIMIT 1").fetchone()
    if not type_ or type_[0] == "VARCHAR":
        return False
    begins = " + ".join(f"coalesce(len(list_filter(regexp_extract_all({quote(n)}::VARCHAR, {literal('\n([^\n' + re.escape(mark) + ']+)' + re.escape(mark) + '[^\n]')}, 1), lambda x: TRY_CAST(x AS {type_[0]}) IS NOT NULL)), 0)" for n in names)
    return con.execute(f"SELECT max({begins}) FROM {quote(table)}").fetchone()[0] >= 2


def _quotes_close(path, mark, escape, rows):
    """A comment over several lines is fine when each quote closes right before a separator. Read a second time, and strictly."""
    csv.field_size_limit(100_000_000)
    try:
        with (gzip.open if path.suffix.lower() == ".gz" else open)(path, "rt", encoding="utf-8", newline="") as f:
            return rows <= sum(1 for line in csv.reader(f, delimiter=mark, strict=True, escapechar="\\" if escape == "\\" else None) if line)
    except (csv.Error, OSError, UnicodeDecodeError):
        return False


def _as_utf8(path, temp):
    """The file itself, or a copy in UTF-8 of what Excel saves as "CSV" or "Unicode text"."""
    if path.suffix.lower() in (".gz", ".zst"):
        return path
    with open(path, "rb") as f:
        code = "utf-16" if f.read(2) in (b"\xff\xfe", b"\xfe\xff") else "utf-8"
    if code == "utf-8":
        try:
            with open(path, encoding="utf-8") as f:
                while f.read(1 << 22):
                    pass
            return path
        except UnicodeDecodeError:
            code = "cp1252"
    copy = temp / f"utf8_{abs(hash(str(path)))}.csv"
    with open(path, encoding=code, errors="replace", newline="") as f, open(copy, "w", encoding="utf-8", newline="") as out:
        shutil.copyfileobj(f, out, 1 << 22)
    return copy


def _no_heading(con, table, names):
    """The names of a CSV file are its first row: they look like values, or they stand again as values below themselves."""
    if any(kinds.INSIDE.search(n) or kinds.SURE.fullmatch(n) for n in names):          # a mail, a phone number
        return True
    same = [f"trim({quote(n)}::VARCHAR) = {literal(n)}" for n in names]
    again, repeated = con.execute(f"SELECT [{', '.join(f'coalesce(bool_or({x}), false)' for x in same)}], coalesce(bool_or({' AND '.join(f'coalesce({x}, false)' for x in same)}), false) FROM {quote(table)}").fetchone()
    values = sum(kinds.looks_personal(n) or bool(re.fullmatch(r"-?\d+[.,]\d+|\d{4}-\d\d-\d\d.*|\d\d?\.\d\d?\.\d{4}", n)) for n in names)
    return not repeated and sum(again) + values >= 2             # repeated: the line of names stands in the file twice


# 1.250: 1.25 or 1250? 03/04/2024: April or March? Only a column where every text can be read both ways is in doubt.
BOTH_WAYS = {"thousands or decimals": (r"[-+]?[0-9]+", r"[-+]?[1-9][0-9]{0,2}[.,][0-9]{3}"),
             "day or month": (r"", r"(0?[1-9]|1[0-2])[-/](0?[1-9]|1[0-2])[-/][0-9]{2,4}([ T].*)?")}


def _doubtful(con, table, path, types):
    """Remembers the columns of a CSV file that DuckDB read as numbers or dates although their texts allow another reading."""
    con.execute("CREATE TEMP TABLE IF NOT EXISTS doubtful_columns (t VARCHAR, c VARCHAR, what VARCHAR)")
    doubts = {i: what for i, (_, type_, *_) in enumerate(types) for what in BOTH_WAYS
              if type_ == "DOUBLE" and what[0] == "t" or type_ in ("DATE", "TIMESTAMP") and what[0] == "d"}
    texts = f"read_csv({as_path(path)}, sample_size = -1, all_varchar = true)" + f" AS f({', '.join(f'c{i}' for i in range(len(types)))})"
    for part in (f"(FROM {texts} LIMIT 10000)", texts):          # nearly always the first rows settle it
        if doubts:
            fits = lambda i, p: f"count(*) FILTER (regexp_full_match(trim(c{i}), {literal(p)}))"
            found = con.execute("SELECT " + ", ".join(f"{fits(i, BOTH_WAYS[w][0])}, {fits(i, BOTH_WAYS[w][1])}, count(*) FILTER (trim(c{i}) <> '')" for i, w in doubts.items()) + f" FROM {part}").fetchone()
            doubts = {i: w for (i, w), plain, both, all_ in zip(doubts.items(), found[::3], found[1::3], found[2::3]) if both and plain + both >= all_ - 1}      # 1: the heading
    con.executemany("INSERT INTO doubtful_columns VALUES (?, ?, ?)", [(table, types[i][0], w) for i, w in doubts.items()]) if doubts else None


def doubts(con, table):
    """{column: "thousands or decimals" or "day or month"} of a table that came from a CSV file."""
    known = con.execute("SELECT 1 FROM duckdb_tables() WHERE temporary AND table_name = 'doubtful_columns'").fetchone()
    return dict(con.execute("SELECT c, what FROM doubtful_columns WHERE t = ?", [table]).fetchall()) if known else {}


def _database(con, path, wanted):
    if not path.is_file():
        raise Failed(f"{path}: no such file.")
    attached = [a for a, in con.execute("SELECT database_name FROM duckdb_databases() WHERE path = ?", [str(path.resolve())]).fetchall()]
    alias = attached[0] if attached else f"source_{len(con.execute('FROM duckdb_databases()').fetchall())}"
    if not attached:
        try:
            con.execute(f"ATTACH {literal(path.resolve())} AS {quote(alias)} (READ_ONLY)")
        except duckdb.Error as e:
            raise Failed(f"{path} cannot be opened ({safe_message(e)}). Is it a DuckDB file, and does no other program write to it?") from None
    found = con.execute("SELECT table_schema, table_name FROM information_schema.tables WHERE table_catalog = ? ORDER BY 1, 2", [alias]).fetchall()
    if wanted:
        found = [(s, t) for s, t in found if wanted.lower() in (t.lower(), f"{s}.{t}".lower())] or [(s, t) for s, t in found if s.lower() == wanted.lower()]
    if not found:
        raise Failed(f"{path}: no table{f' or schema {wanted}' if wanted else ''}.")
    return [(t, f"{path}:{s}.{t}", lambda name, s=s, t=t: _attached(con, name, alias, s, t), s) for s, t in found]


def _attached(con, name, alias, schema, table):
    con.execute(f"CREATE VIEW {quote(name)} AS FROM {quote(alias)}.{quote(schema)}.{quote(table)}")
    where = [alias, schema, table]
    note = con.execute("""SELECT comment FROM duckdb_tables() WHERE (database_name, schema_name, table_name) = (?, ?, ?)
        UNION ALL SELECT comment FROM duckdb_views() WHERE (database_name, schema_name, view_name) = (?, ?, ?)""", where * 2).fetchone()
    if note and note[0]:
        con.execute(f"COMMENT ON VIEW {quote(name)} IS {literal(note[0])}")
    for column, note in con.execute("SELECT column_name, comment FROM duckdb_columns() WHERE (database_name, schema_name, table_name) = (?, ?, ?) "
                                    "AND comment IS NOT NULL", where).fetchall():
        con.execute(f"COMMENT ON COLUMN {quote(name)}.{quote(column)} IS {literal(note)}")


def comments(con, view):
    """Comment of a table and of its columns, as the source has them."""
    name = bare(view)
    note = con.execute("SELECT comment FROM duckdb_views() WHERE view_name = ? UNION ALL SELECT comment FROM duckdb_tables() WHERE table_name = ?",
                       [name, name]).fetchone()
    return (note and note[0]) or None, dict(con.execute(
        "SELECT column_name, comment FROM duckdb_columns() WHERE table_name = ? AND comment IS NOT NULL", [name]).fetchall())


def sampled(con, view, rows):
    """A fixed random part of a table, made once for a connection; the view itself when it is not bigger."""
    if not rows or con.execute(f"SELECT count(*) FROM {view}").fetchone()[0] <= rows:
        return view
    part = quote(f"sample of {bare(view)}")
    # in the order of the file, because line numbers and growing keys need it
    con.execute(f"CREATE TEMP TABLE IF NOT EXISTS {part} AS SELECT * EXCLUDE (row_) FROM (SELECT * FROM (SELECT *, row_number() OVER () AS row_ FROM {view}) "
                f"USING SAMPLE reservoir({int(rows)} ROWS) REPEATABLE (1)) ORDER BY row_")
    return part
