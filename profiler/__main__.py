"""python -m profiler <command>: see --help. Exit codes: 0 done, 1 failed, 2 wrong call, 3 a check was not passed, 4 a decision is needed."""
import argparse
import contextlib
import json
import os
import re
import secrets
import sys
import tempfile
from datetime import date, datetime
from pathlib import Path

from . import __version__
from .facts import Problem, number

ABOUT = """\
Profile real tables, and make rows that behave like them.

  1  python -m profiler profile data/ -o shop.profile.json      only the profile
  2  python -m profiler make shop.profile.json -o made/         only the rows, from the profile
  3  python -m profiler run data/ -o shop/                      1 and then 2

Add --anonymize to 1 or 3 for a result without real values. Every output says at once whether it is
NOT ANONYMISED, ANONYMISED AND CHECKED, or ANONYMISED, BUT THE CHECK FOUND SOMETHING.

A source is a CSV, JSON or Parquet file, a folder of them, file.duckdb[:schema.table], or a database by the
name of a connection that this machine knows already (see: connections):
  sqlite:shop.db   postgres:shop/public   snowflake:shop/DB.SCHEMA   databricks:shop/catalog.schema
  dbt:shop.prod/schema   env:SHOP_ADDRESS/public (a variable that holds postgresql://...)
Only SELECT is sent. The rows are read once into a private temporary folder, measured there, and deleted.

For an AI agent or another program: --json gives one object on stdout, everything else goes to stderr, and
nothing is ever asked. It holds ok, exit_code, output, anonymised, may_be_shared, label, warnings or error.
--dry-run says what would be read and written, and does neither.
Exit codes: 0 done, 1 failed, 2 wrong call, 3 a check was not passed: do not pass the output on,
4 a copy keeps numbers that can belong to persons or be times: decide with --hide, --keep or --link and make it again.
"""
LATER = ("sqlserver:", "oracle:", "mysql:", "bigquery:", "redshift:")


NOT_CLEAN, UNDECIDED = 3, 4
CONTRACT = 1          # of the JSON on stdout, see the README: it grows when a field changes its meaning or goes away


class Parser(argparse.ArgumentParser):
    said = ""

    def error(self, message):
        Parser.said = message
        super().error(message)


def names(text):
    return [n.strip() for n in text.split(",") if n.strip()]


def query(text):
    """orders=SELECT ..."""
    name, mark, sql = text.partition("=")
    if not mark or not name.strip().isidentifier() or not sql.strip():
        raise argparse.ArgumentTypeError("write name=SELECT ...")
    return name.strip(), sql.strip()


def band(text):
    """age=10, postcode=2, birth_date=year"""
    name, mark, size = text.rpartition("=")
    if not mark or not name.strip() or not size.strip():
        raise argparse.ArgumentTypeError("write column=size, such as age=10, postcode=2 or birth_date=year")
    return name.strip(), size.strip().lower()


def link(text):
    """orders.buyer=customers.id, or a profile: all links between single columns that it found"""
    if "=" not in text:
        try:
            between = json.loads(Path(text).read_text(encoding="utf-8"))["between"]
            return [(tuple(x["from"]), tuple(x["to"])) for x in between if len(x["from"]) == len(x["to"]) == 2]
        except (OSError, ValueError, KeyError, TypeError):
            raise argparse.ArgumentTypeError("write table.column=table.key, or name a profile whose links to take")
    sides = [tuple(s.strip().rsplit(".", 1)) for s in text.split("=")]
    if len(sides) != 2 or any(len(s) != 2 or not all(s) for s in sides):
        raise argparse.ArgumentTypeError("write table.column=table.key")
    return [tuple(sides)]


def arguments():
    p = Parser(prog="python -m profiler", description=ABOUT, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version", version=f"crosshire-profile {__version__}")
    commands = p.add_subparsers(dest="command", metavar="command", required=True)

    def command(name, help, *lines):
        c = commands.add_parser(name, help=help, description=help + ("\n\n" + "\n".join(lines) if lines else ""), formatter_class=argparse.RawDescriptionHelpFormatter)
        c.add_argument("--json", action="store_true", help="for programs: one JSON object on stdout, all else on stderr")
        return c

    def dry(c):
        c.add_argument("--dry-run", action="store_true", help="say what would be read and written, and stop")

    def reading(c):
        g = c.add_argument_group("only for databases")
        g.add_argument("--tables", type=names, default=[], metavar="T,…", help="only these tables of the schema")
        g.add_argument("--query", type=query, action="append", default=[], metavar="NAME=SELECT …", help="the rows of one SELECT as a table; may be repeated")
        g.add_argument("--limit", type=int, metavar="N", help="about N random rows of each bigger table, joins stay")
        g.add_argument("--yes", action="store_true", help="read more than 5 million rows")
        g.add_argument("--timeout", type=int, default=600, metavar="SEC", help="for each statement (600)")
        c.add_argument("--temp", metavar="DIR", help="where the private temporary folder is made, for example on an encrypted disk")

    def linking(c):
        c.add_argument("--link", type=link, action="extend", default=[], metavar="T.COL=T.KEY", help="this column holds the keys of that table; may be repeated. Or a profile: all links it found")

    def given(c):
        c.add_argument("--links", metavar="FILE", help="links.json: columns whose values must stay equal, also inside other texts, and columns and words to keep")

    def coarser(c, brief=False):
        say = lambda text: argparse.SUPPRESS if brief else text
        c.add_argument("--only", type=names, action="extend", default=[], metavar="COL,…", help=say("write these columns and no others, also none that comes later"))
        c.add_argument("--band", type=band, action="append", default=[], metavar="COL=N", help=say("coarser: age=10 gives 30 to 39, postcode=2 80…, birth_date=year"))
        c.add_argument("--k", type=int, metavar="N", help=say("at least N persons share the same values of --by, else these are emptied"))
        c.add_argument("--by", type=names, default=[], metavar="COL,…", help=say("columns of one table that could tell who it is: age,gender"))
        c.add_argument("--fine", action="store_true", help=say("leave ages exact, and empty nothing where few persons are alike"))

    def real(c):
        c.add_argument("--real", action="store_true", help="with --json: yes, the output may hold real values")

    def measuring(c):
        c.add_argument("source", nargs="+")
        c.add_argument("--anonymize", action="store_true", help="no real value leaves, except frequent categories")
        real(c)
        dry(c)
        c.add_argument("--keep-values", type=names, default=[], metavar="COL,…", help="columns whose frequent values may stand in the anonymised file: column or table.column")
        c.add_argument("--hide", type=names, default=[], metavar="COL,…", help="columns whose values may never stand there")
        linking(c)
        c.add_argument("--least", type=int, metavar="N", help="a value or group needs this many rows (20)")
        c.add_argument("--sample", type=int, metavar="N", help="read only this many rows of each table")
        c.add_argument("--no-header", action="store_true", help="the CSV files have no line with the names of the columns")
        reading(c)

    def making(c):
        size = c.add_mutually_exclusive_group()
        size.add_argument("--rows", help="rows of the biggest table, the others grow with it; or orders=5000,customers=200")
        size.add_argument("--times", type=float, help="how many times the real number of rows")
        c.add_argument("--seed", type=int, default=1, help="the same seed gives the same rows")
        c.add_argument("--format", choices=["parquet", "csv", "json", "duckdb"], default="parquet")
        c.add_argument("--clean", action="store_true", help="without duplicates, orphans, spaces at the end and other faults; a wrong spelling that is frequent stays")

    c = command("profile", "measure real tables, write profile.json", "Without --anonymize the file holds REAL VALUES and stays where the data is.",
                "An open profile is closed later without the tables: profile open.profile.json --anonymize -o closed.profile.json")
    measuring(c)
    c.add_argument("-o", "--out", required=True, help="the profile, for example shop.profile.json")

    c = command("show", "write the page of a profile")
    c.add_argument("profile")
    c.add_argument("-o", "--out", required=True, help="shop.html")

    c = command("make", "make new rows from a profile", "From an open profile the rows can hold real values. Without --source they cannot be compared with the real tables.")
    c.add_argument("profile")
    c.add_argument("-o", "--out", required=True, help="folder, or file.duckdb with --format duckdb")
    making(c)
    real(c)
    dry(c)
    c.add_argument("--source", nargs="+", default=[], help="the real tables, when they are at hand: the rows are then compared with them")
    reading(c)

    c = command("run", "profile and make in one go", "Writes profile.json and the rows in made/ into a new folder.")
    measuring(c)
    c.add_argument("-o", "--out", required=True, help="a new folder")
    making(c)

    c = command("check", "is an output anonymised? And: how alike are real and made tables?", "check <output> --source <tables>     the label of a profile, made rows or a copy, compared with the real tables",
                "check <tables> --made <rows>          how alike they are, and whether something real is in them", "", "Runs where the real data is. Only figures come out. Exit code 3: not proven, not alike, or something real was found again.")
    c.add_argument("source", nargs="+", metavar="output or tables")
    c.add_argument("--source", nargs="+", dest="real", default=[], metavar="TABLES", help="the real tables behind the output; without them nothing is proven")
    c.add_argument("--made", help="folder or file with the made rows")
    c.add_argument("--profile", help="an open profile of the real tables, saves measuring them again")
    linking(c)
    c.add_argument("--keep", type=names, default=[], metavar="COL,…", help="for a copy: these numbers are no numbers of persons, they may stay")
    c.add_argument("--copy", action="store_true", help="the made tables are an anonymised copy, one row for one row; repeat its --only, --band, --k, --by and --fine")
    given(c)
    coarser(c, brief=True)
    c.add_argument("-o", "--out", help="check.html, or check.json")
    c.add_argument("--no-header", action="store_true", help="the real CSV files have no line with the names of the columns")
    reading(c)

    c = command("copy", "one new row for each real row, with replaced names and keys",
                "A copy row by row protects less than made rows: each row still belongs to a real person, and by law such data usually stays personal data.")
    c.add_argument("source", nargs="+")
    c.add_argument("-o", "--out", required=True, help="folder for the copy")
    dry(c)
    c.add_argument("--profile", help="an open profile of the same sources, saves measuring them again")
    c.add_argument("--salt-from", metavar="VARIABLE", help="environment variable with a secret text: the same text gives the same codes next time")
    c.add_argument("--hide", type=names, default=[], metavar="COL,…")
    c.add_argument("--keep", type=names, default=[], metavar="COL,…", help="columns that stay as they are")
    linking(c)
    given(c)
    coarser(c)
    c.add_argument("--report", metavar="FILE", help="the page to read and sign (<out>-to-sign.html)")
    c.add_argument("--exact-amounts", action="store_true", help="no secret factor on the amounts of persons who stand out by them")
    c.add_argument("--format", choices=["parquet", "csv", "json", "duckdb"], default="parquet")
    c.add_argument("--no-header", action="store_true", help="the CSV files have no line with the names of the columns")
    reading(c)

    c = command("agent", "write the folder for an AI agent: profile, README, schema.sql")
    c.add_argument("profile")
    c.add_argument("-o", "--out", required=True)
    c.add_argument("--rows", help="add made rows: rows of the biggest table, or orders=5000,customers=200")

    c = command("ask", "short answers from a profile, never more than one screen", "tables | columns orders | column orders.amount | relations [orders] | rules [orders] | faults | rows orders 20 | sql \"SELECT …\" | help")
    c.add_argument("profile")
    real(c)
    c.add_argument("words", nargs="*", metavar="question")

    c = command("connections", "the names of the database connections that this machine knows", "Only names are read out of the files, and no database is contacted.")
    c.add_argument("--test", metavar="KIND:NAME", help="open this one, for example postgres:shop")

    c = command("tables", "the tables of a source with their rows and columns", "Reads names, types and numbers of rows, no row.")
    c.add_argument("source", nargs="+")
    c.add_argument("--no-header", action="store_true", help=argparse.SUPPRESS)
    reading(c)

    for name, c in commands.choices.items():                     # the options stand below, once is enough
        given = [x for x in c._actions if not x.option_strings or x.required]
        c.usage = f"python -m profiler {name} " + " ".join((f"{x.option_strings[0]} {x.dest.upper()}" if x.option_strings else str(x.metavar or x.dest) + " …" * (x.nargs in ("+", "*"))) for x in given) + " [options]"
    return p


def main(args=None):
    parser = arguments()
    args = list(sys.argv[1:] if args is None else args)
    args[:1] = ["copy"] if args[:1] == ["anonymize"] else args[:1]              # the old name
    from .sources import SAID
    SAID.clear()
    before = tempfile.tempdir
    as_json, stdout, a = "--json" in args, sys.stdout, None
    result, code = {}, 0
    with contextlib.redirect_stdout(sys.stderr) if as_json else contextlib.nullcontext():
        try:
            a, rest = parser.parse_known_args(args)
            if rest:
                if a.command == "ask" and not any(x.startswith("-") for x in rest):     # words behind --json
                    a.words += rest
                else:
                    parser.error(f"unknown: {' '.join(rest)}. See: python -m profiler {a.command} --help")
            if ".." in Path(getattr(a, "out", None) or "").parts:            # new/.. is the folder itself, also before new exists
                a.out = str(Path(a.out).resolve())
            if getattr(a, "temp", None):
                if not Path(a.temp).expanduser().is_dir():
                    raise Problem(f"--temp {a.temp}: there is no such folder.")
                tempfile.tempdir = str(Path(a.temp).expanduser().resolve())
            a.result = result                                    # what --json tells
            code = COMMANDS[a.command](a) or 0
        except SystemExit as e:                                  # argparse: --help, or a wrong call, which it has explained
            if not as_json or not e.code:
                raise
            code, result["error"] = 2, Parser.said
        except BrokenPipeError:
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
            return 0
        except KeyboardInterrupt:
            print("Stopped.", file=sys.stderr)
            code, result["error"] = 130, "Stopped."
        except Exception as e:
            print("Error: " + plain(e), file=sys.stderr)
            code, result["error"] = 2 if own(e) and not getattr(e, "failed", False) or isinstance(e, IsADirectoryError) else 1, plain(e)
        finally:
            tempfile.tempdir = before
    if SAID:
        result["warnings"] = [*SAID, *result.get("warnings", [])]
    if result.get("error") and "may_be_shared" in result:
        result |= {"checked": False, "may_be_shared": False}
    if as_json:
        print(dumps({"contract": CONTRACT, "command": a.command if a else None, "ok": code == 0, "exit_code": code} | result), file=stdout)
    return code


def own(e):
    """An error of this package, or one built on it as in the UI, with a text that is safe to show."""
    return any(c.__module__.startswith(("profiler", __package__ or "profiler")) for c in type(e).__mro__)


def tell(a, label, **more):
    """The label for --json. Only what was compared with the real tables may be shared, and a copy only when a person says so."""
    from .label import CHECKED, OPEN
    clean = label["state"] == CHECKED
    a.result.update({"anonymised": label["state"] != OPEN, "checked": clean, "may_be_shared": clean and label["what"] != "copy" and a.result.get("may_be_shared", True), "label": {k: v for k, v in label.items() if k != "digest"}} | more)


def ask_for_real(a, profile=None):
    """A program has to say that it wants real values: nobody reads the warning on its screen."""
    if a.json and not a.real and not (profile["anonymized"] if profile else a.anonymize):
        raise Problem("With --json an output with real values must be asked for: add --real, or " + ("take an anonymised profile." if profile else "--anonymize for a result without them."))


def dry_run(a, writes):
    """What a command would read and write. The names and sizes are looked up, no table is read."""
    from .sources import look
    reads = look(getattr(a, "source", None) or [], how_to_read(a))
    for x in reads:
        print(f"would read {x['table']} from {x['from']}" + (f", {number(x['bytes'])} bytes" if x.get("bytes") is not None else "") + (f"\n  {x['sql']}" if x.get("sql") else ""))
    print("would write " + ", ".join(map(str, writes)))
    a.result.update({"dry_run": True, "would_read": reads, "would_write": [str(w) for w in writes]})


def plain(e):
    """Messages of this package are safe. Any other may quote a row, so only its sort and place are named."""
    if own(e):
        return " ".join(str(e).split())
    if isinstance(e, OSError):
        return f"{e.filename or 'a file'}: {e.strerror or type(e).__name__}. Check the path and the rights."
    place, trace = "", e.__traceback__
    while trace:
        file = Path(trace.tb_frame.f_code.co_filename)
        if file.parent == Path(__file__).parent:
            place = f" in {file.name}, line {trace.tb_lineno}"
        trace = trace.tb_next
    more = " Give it more memory, or take --sample." if "Memory" in type(e).__name__ or "OutOfMemory" in type(e).__name__ else ""
    return f"Unexpected {type(e).__name__}{place}. Its text is not shown, because it may hold real values.{more or ' Try a single table to find the cause.'}"


# --- files ---

def read_profile(path):
    try:
        with open(path, encoding="utf-8") as f:
            profile = json.load(f)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise Problem(f"{path} is not a profile: it is no JSON file. Make one: python -m profiler profile <source> -o {path}") from None
    if not is_profile(profile):
        raise Problem(f"{path} is not a profile. Make one: python -m profiler profile <source> -o shop.profile.json")
    if profile["version"] != 1:
        raise Problem(f"{path} has version {profile['version']!r}, this program reads version 1. Profile the tables again.")
    from .facts import facts
    try:
        facts(profile)
    except (KeyError, TypeError, IndexError, AttributeError, ValueError):
        raise Problem(f"{path} does not hold together: a table or column that other parts name is missing. Was it changed by hand? Profile again, with --hide for what must not leave.") from None
    return profile


def is_profile(x):
    return isinstance(x, dict) and {"version", "tables", "anonymized", "least"} <= x.keys() and isinstance(x["tables"], dict)


def save(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def new_file(path, sources=()):
    """Refuses to write over a source, or over anything that this program did not write."""
    path = Path(path)
    if path.is_dir():
        raise Problem(f"{path} is a folder. Name a file.")
    if is_source(path, sources):
        raise Problem(f"{path} is a source. Nothing was written. Take another name behind -o.")
    if path.exists() and path.stat().st_size and not ours(path):
        raise Problem(f"{path} is there already and was not written by this program. Nothing was written. Take another name behind -o.")


def new_folder(path, sources=()):
    """Refuses a folder with files of tables: they could be the real ones, and no older row may stay beside new ones."""
    from .sources import deeper_tables, table_files
    path = Path(path)
    if is_source(path, sources):
        raise Problem(f"{path} is a source. Nothing was written. Take a new folder behind -o.")
    if path.exists() and not path.is_dir():
        raise Problem(f"{path} is a file that is there already. Nothing was written. Take a new folder behind -o.")
    if files := table_files(path):
        raise Problem(f"{path} holds files with tables already, such as {files[0].name}. Nothing was written. Take a new folder behind -o.")
    if deeper := path.is_dir() and deeper_tables(path):
        raise Problem(f"{path} holds a folder with tables already: {deeper.relative_to(path)}. Nothing was written. Take a new folder behind -o.")


def is_source(path, sources):
    from .sources import DATABASE
    plain = [re.sub(r"^(sqlite|duckdb):", "", str(s), flags=re.I) for s in sources]
    files = [Path(m["path"] if (m := DATABASE.match(s)) else s).expanduser() for s in plain]
    return any(path.resolve() == f.resolve() or path.exists() and f.exists() and path.samefile(f) for f in files)


def ours(path):
    """A page, a profile or a result of this program."""
    try:
        text = path.read_text(encoding="utf-8")
        if text.startswith("<!doctype html>"):
            return "Content-Security-Policy" in text[:400]
        x = json.loads(text)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return False
    return is_profile(x) or isinstance(x, dict) and {"alike", "safe", "not_kept"} <= x.keys()


def dumps(x):
    return json.dumps(x, ensure_ascii=False, allow_nan=False, default=lambda v: v.isoformat() if isinstance(v, (date, datetime)) else float(v))


def how_to_read(a):
    if a.limit is not None and a.limit < 1 or a.timeout < 1:
        raise Problem("--limit and --timeout must be 1 or more.")
    return {"tables": a.tables, "queries": dict(a.query), "limit": a.limit, "yes": a.yes, "timeout": a.timeout}


def open_all(con, args, no_header=False, schema="tables_in", read=None):
    from .sources import open_sources
    for x in args:
        if x.lower().startswith(LATER):
            raise Problem("This database cannot be read. Known: postgres, snowflake, databricks, sqlite, duckdb. For others export the tables to Parquet or CSV and give the folder.")
    return open_sources(con, args, header=False if no_header else None, schema=schema, read=read)


def rows_wanted(text, profile):
    """'orders=5000,customers=200' -> {table: n}; '1000000' -> the factor for the biggest table."""
    if text is None:
        return None
    if "=" in text:
        out = {}
        for part in text.split(","):
            t, _, n = part.rpartition("=")
            t = t.strip()
            if t not in profile["tables"]:
                raise Problem(f"There is no table {t!r} in the profile. Tables: {', '.join(list(profile['tables'])[:10])}.")
            out[t] = whole(n)
        return out
    return whole(text) / max([i["rows"] for i in profile["tables"].values()] + [1])


def whole(text):
    n = text.strip().replace("_", "")
    if not n.isdecimal():
        raise Problem(f"--rows needs whole numbers: --rows 1000000, or --rows orders=5000,customers=200. {text!r} is none.")
    return int(n)


# --- commands ---

def known_links(con, views, links):
    """--link with the names as the tables write them."""
    out = []
    for sides in links:
        found = []
        for t, c in sides:
            table = next((x for x in views if x.lower() == t.lower()), None)
            column = table and next((x for x, *_ in con.execute(f"DESCRIBE SELECT * FROM {views[table]}").fetchall() if x.lower() == c.lower()), None)
            if not column:
                raise Problem(f"--link: there is no column {t}.{c}.")
            found.append((table, column))
        (t, c), (parent, key) = found
        q = lambda x: '"' + x.replace('"', '""') + '"'
        if found[0] == found[1]:
            raise Problem(f"--link {t}.{c}: this links a column to itself.")
        share, repeats = con.execute(f"SELECT (SELECT greatest(avg(hit), sum(hit * n) / sum(n)) FROM (SELECT (v IN (SELECT {q(key)}::VARCHAR FROM {views[parent]}))::INT AS hit, n FROM (SELECT {q(c)}::VARCHAR AS v, count(*) AS n FROM {views[t]} WHERE {q(c)} IS NOT NULL GROUP BY 1))), count({q(key)}) > 1.1 * count(DISTINCT {q(key)}) FROM {views[parent]}").fetchone()
        if (share or 0) < .5 or repeats:
            raise Problem(f"--link {t}.{c}={parent}.{key}: " + ("this key repeats, so it is no key." if repeats else "less than half of the rows and of the values stand among these keys. Amounts would become codes."))
        out.append(tuple(found))
    return out


def measure(a, memory="1GB"):
    """The profile as asked for, and beside it the open one, which stays in memory."""
    from .profile import profile_sources
    from .safety import close_and_check
    from .sources import connect
    if (a.least or 20) < 2 or (a.sample is not None and a.sample < 1):
        raise Problem("--least must be 2 or more, and --sample 1 or more.")
    con = connect(memory=memory)
    views = open_all(con, a.source, a.no_header, read=how_to_read(a))
    options = {"least": a.least or 20, "sample": a.sample, "anonymize": False, "keep": a.keep_values, "hide": a.hide, "same": known_links(con, views, a.link)}
    open_ = profile_sources(con, views, options)
    return con, views, open_, close_and_check(con, views, open_, options | {"anonymize": True}) if a.anonymize else open_


def do_profile(a):
    from .label import stamp
    new_file(a.out, a.source)
    if profile := profile_file(a.source):
        return close_profile(a, profile)
    ask_for_real(a)
    if a.dry_run:
        return dry_run(a, [a.out])
    con, views, _, profile = measure(a)
    label = stamp(profile, con, views)
    save(a.out, dumps(profile))
    print(f"{a.out}: {len(views)} tables, {number(sum(t['rows'] for t in profile['tables'].values()))} rows.")
    return say_profile(a, profile, label, a.out)


def profile_file(source):
    """The profile, when the one source is a file with a profile in it."""
    path = Path(source[0])
    if len(source) != 1 or path.suffix.lower() != ".json" or not path.is_file():
        return None
    with open(path, encoding="utf-8", errors="replace") as f:
        if f.read(1) != "{":
            return None
    try:
        return read_profile(path)
    except Problem:                                          # an ordinary JSON file
        return None


def close_profile(a, profile):
    if a.link:
        raise Problem("--link belongs to the command that measures the tables, not to closing a profile.")
    from .label import stamp
    from .safety import clean_profile
    if not a.anonymize:
        raise Problem(f"{a.source[0]} is a profile already. To close it: python -m profiler profile {a.source[0]} --anonymize -o closed.profile.json")
    if profile["anonymized"]:
        raise Problem("This profile is anonymised already.")
    if a.sample:
        raise Problem("--sample needs the tables, this is a profile.")
    if a.dry_run:
        return dry_run(a, [a.out])
    if a.least and a.least < profile["least"]:
        raise Problem(f"The tables were measured with --least {profile['least']}. For {a.least} they must be read again: python -m profiler profile <source> --least {a.least} -o open.profile.json")
    closed = clean_profile(profile, {"least": a.least or profile["least"], "sample": (profile.get("options") or {}).get("sample"), "anonymize": True, "keep": a.keep_values, "hide": a.hide})
    label = stamp(closed)
    save(a.out, dumps(closed))
    print(f"{a.out}: closed from {a.source[0]}, the real tables were not read again.")
    return say_profile(a, closed, label, a.out)


def say_label(label):
    """Exit code 3 when the check found something, 4 when somebody has to decide."""
    from . import label as l
    print("\n".join(l.lines(label)))
    return {l.FOUND: NOT_CLEAN, l.UNDECIDED: UNDECIDED}.get(label["state"], 0)


def say_unlinked(a, profile, copy=False, alike=()):
    """Keys of another type are not linked, so joins are not kept. The copy gives equal numbers equal codes, but not a text and a number."""
    for x in profile.get("unlinked") or []:
        types = [profile["tables"][t]["columns"][c]["type"] for t, c in (x["from"], x["to"])]
        if x not in alike and (not copy or "VARCHAR" in types):
            a.result.setdefault("warnings", []).append(f"{'.'.join(x['from'])} ({types[0]}) holds the keys of {'.'.join(x['to'])} ({types[1]}). They have different types, so this join is {'lost in the copy' if copy else 'not in the profile, and made rows do not keep it'}. Give both the same type.")
            print("WARNING " + a.result["warnings"][-1])


def say_perhaps(a, profile):
    """Columns that look like the keys of a table and are not joined: only somebody who knows the tables can say it."""
    for x in profile.get("perhaps") or []:
        one, two = ".".join(x["from"]), ".".join(x["to"])
        a.result.setdefault("warnings", []).append(f"{one} looks like the key of {two}: {x['share']:.0%} of its rows find a value there. It is not joined, so this join is lost. If it belongs there, add --link {one}={two}")
        print("WARNING " + a.result["warnings"][-1])


def say_profile(a, profile, label, path):
    code = say_label(label)
    tell(a, label, output=str(path), profile=str(path), tables={t: x["rows"] for t, x in profile["tables"].items()})
    say_unlinked(a, profile)
    say_perhaps(a, profile)
    if profile["anonymized"]:
        for line in profile.get("left_out") or []:
            if line.startswith("WARNING"):
                print(line)
                a.result.setdefault("warnings", []).append(line.removeprefix("WARNING "))
        a.result.update({"shows_values_of": profile.get("shows_values_of") or [], "left_out": len(profile.get("left_out") or [])})
        if shown := profile.get("shows_values_of"):
            print(f"Real texts of these columns stand in the file, read through them: {', '.join(shown[:20])}" + (f" and {len(shown) - 20} more, see shows_values_of" if len(shown) > 20 else "") + ".")
        print(f"{len(profile.get('left_out') or [])} things were left out, they are listed in the file. This is not formal differential privacy.")
    print(f"Next: python -m profiler show {path} -o {Path(path).name.split('.')[0]}.html")
    return code


def do_show(a):
    from .pages import profile_page
    new_file(a.out, [a.profile])
    profile = read_profile(a.profile)
    save(a.out, profile_page(profile))
    from .label import label_of
    print(f"{a.out}: open it in a browser. {label_of(profile)['state']}.")
    tell(a, label_of(profile), output=str(a.out))


def do_make(a):
    sizes(a)
    new_folder(a.out, a.source or [])
    profile = read_profile(a.profile)
    ask_for_real(a, profile)
    if a.dry_run:
        return dry_run(a, [a.out])
    con = real = open_ = None
    if a.source and profile["anonymized"]:
        from .check import measured
        from .sources import connect
        con = connect(memory="1500MB")
        real = open_all(con, a.source, read=how_to_read(a))
        if set(real) != set(profile["tables"]):
            raise Problem("--source and the profile do not hold the same tables.")
        open_ = measured(con, real, None)
    return make_rows(a, profile, a.out, con, real, open_)


def sizes(a):
    """Wrong sizes are found before the tables are measured."""
    if a.times is not None and not 0 < a.times < float("inf"):
        raise Problem("--times must be more than 0.")
    if a.rows and not all(re.fullmatch(r"\s*(.+=)?\s*\d+\s*", x) for x in a.rows.split(",")):
        raise Problem("--rows needs whole numbers: --rows 100000, or --rows orders=5000,customers=200.")


def make_rows(a, profile, out, con=None, real=None, open_=None):
    from .label import OPEN, UNPROVEN, make_label, write_beside
    from .make import make, write
    rows = a.times if a.times is not None else rows_wanted(a.rows, profile)
    done = {}

    def counted(batches):
        for t, batch in batches:
            done[t] = done.get(t, 0) + batch.num_rows
            yield t, batch
    batches = make(profile, rows, a.seed, a.clean)
    write_beside(out, make_label(UNPROVEN if profile["anonymized"] else OPEN, "made rows", compared="The command did not finish."))
    write(counted(batches), out, a.format)
    print(f"{out}: " + ", ".join(f"{t} {number(n)}" for t, n in done.items()) + " made rows.")
    say_empty(profile)
    a.result["made"] = done
    if a.command == "make":
        say_unlinked(a, profile)
    if a.format in ("csv", "json"):
        print(f"A {a.format} file carries no types: decimals, dates and codes with a leading 0 are guessed again when it is read, and check then names other types. parquet and duckdb keep them.")
    return finish_rows(a, out, "made rows", con, real, open_, profile["anonymized"])


def finish_rows(a, out, what, con, real, open_, anonymized=True, keep=(), given=None, made=None, without=frozenset()):
    """Checks the written rows, writes the label beside them and says it."""
    from .label import OPEN, label_rows, make_label, not_whole, write_beside
    from .sources import connect
    if anonymized:
        con = con or connect()
        label = label_rows(con, made or made_views(con, out), what, real, open_, keep, given, without)
        if a.command == "make" and real:
            label = not_whole(con, label, read_profile(a.profile))
    else:
        label = make_label(OPEN, what)
    write_beside(out, label)
    tell(a, label, **{"output": str(a.out), "rows": str(out)})
    a.label = label
    return say_label(label)


def made_views(con, out):
    return open_all(con, [str(rows_in(out))], schema="made")


def rows_in(out):
    """With --format duckdb the folder holds one file. The label speaks for a whole folder, so nothing in it may stay unread."""
    from .sources import DATABASE, deeper_tables, table_files
    files = table_files(out)
    if deeper := deeper_tables(out):
        raise Problem(f"{out} holds a folder with more tables: {deeper.relative_to(out)}. They would not be checked. Move it away, or name the inner folder.")
    bases = [f for f in files if DATABASE.match(f.name)]
    if bases and len(files) > 1:
        raise Problem(f"{out} holds {bases[0].name} and other files with tables. Only one of them would be checked. Move them apart, or name one file.")
    return bases[0] if bases else out


def do_run(a):
    from .label import stamp
    out = Path(a.out)
    new_folder(out, a.source)
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise Problem(f"{out} is not empty. Take a new folder, so that no older file with real values stays in it.")
    ask_for_real(a)
    sizes(a)
    if a.dry_run:
        return dry_run(a, [out / "profile.json", out / "made"])
    con, views, open_, profile = measure(a, "1500MB")
    label = stamp(profile, con, views)
    save(out / "profile.json", dumps(profile))
    print(f"{out / 'profile.json'}: {len(views)} tables, {number(sum(t['rows'] for t in profile['tables'].values()))} rows.")
    code = say_profile(a, profile, label, out / "profile.json")
    print()
    return max(code, make_rows(a, read_profile(out / "profile.json"), out / "made", con, views, open_))


def say_empty(profile):
    from .make import empty_words
    if words := empty_words(profile):
        print(words)


def check_output(a):
    """The label of a finished output. A profile gets it written into the file, rows get it beside them."""
    from .check import measured
    from .label import CHECKED, FOUND, OPEN, UNPROVEN, beside, exchanged, is_open, label_of, label_rows, make_label, not_whole, stamp, what_is, write_beside
    from .sources import DATABASE, connect
    if len(a.source) != 1:
        raise Problem("Name one output, and the real tables behind --source. To compare tables with made rows: check <tables> --made <rows>")
    if (base := DATABASE.match(a.source[0])) and base["table"]:
        raise Problem(f"The label speaks for the whole file. Check {base['path']} without the name of a table.")
    con = connect(memory="1500MB")
    real = open_all(con, a.real, a.no_header, read=how_to_read(a)) if a.real else None
    if profile := profile_file(a.source):
        label = label_of(profile)
        if real or label["state"] != CHECKED:                # without the source a label that was earned stays
            label = stamp(profile, con, real)
            if real and (less := not_whole(con, label, profile)) is not label:
                label = profile["label"] = less | {"digest": label["digest"]}
            save(a.source[0], dumps(profile))
    else:
        out = a.source[0]
        what = "copy" if a.copy else what_is(out)
        made = made_views(con, out)
        less = a.only or a.band or a.k or a.by
        if less and (not real or what != "copy"):
            raise Problem("--only, --band and --k belong to a copy and need the real tables: check <output> --copy --source <tables>.")
        given, keep = links_file(a, con, real)
        without = frozenset()
        if less or real and what == "copy" and not given and not a.fine:
            real, open_, without, _ = with_less(a, con, real, given)
        else:
            open_ = measured(con, real, read_profile(a.profile) if a.profile else None, known_links(con, real, a.link)) if real else None
            known_columns(open_, keep)
        label = not_whole(con, label_rows(con, made, what, real, open_, keep, given, without))
        other = exchanged(out)
        if other and not real:
            label = make_label(FOUND if label["found"] else UNPROVEN, what, label["found"], "The files are not the ones that the label beside them was written for.")
        if is_open(out):
            label = make_label(OPEN, what, label["found"], "The rows were made from an open profile.")
        if real or other or label["state"] == FOUND or not beside(out).exists():
            write_beside(out, label)
    code = say_label(label)
    lost = say_links(a, con, real, made, given) if not profile and real and given else 0
    tell(a, label, output=a.source[0])
    return lost or (0 if label["state"] == CHECKED else code or NOT_CLEAN)


def known_columns(profile, names_):
    from .check import unknown_columns
    if profile and (wrong := unknown_columns(profile, names_)):
        raise Problem(f"There is no column {wrong[0]}.")


def groups_wanted(a):
    if (a.k is None) == bool(a.by):
        raise Problem("--k and --by belong together: --k 5 --by age,postcode,gender")
    if a.k is not None and a.k < 2:
        raise Problem("--k must be 2 or more.")


def with_less(a, con, views, given=None):
    """The tables as --band, --only and --k want them: (views, open profile, columns not written, what was done)."""
    from .check import measured
    from .narrow import ages, as_words, band as banded, crowded, crowded_by_itself, left_out
    groups_wanted(a)
    alone = not a.fine and not given               # what is done without being asked. With --links the records of a platform must stay as they are
    if a.profile and a.band:
        raise Problem("--band changes the values before they are measured. Leave --profile out: the tables are then measured.")
    without = left_out(con, views, a.only)
    views, bands = banded(con, views, a.band)
    exact = {}
    if alone:
        views, exact = ages(con, views, [*a.keep, *(".".join(x) for x in bands)])
    profile = read_profile(a.profile) if a.profile else None
    if profile and profile["anonymized"] and a.command == "copy":
        raise Problem("--profile must be the open profile of the same tables. Leave it out: the tables are then measured.")
    profile = as_words(measured(con, views, profile, known_links(con, views, a.link)), bands)
    kept = [*a.keep, *(".".join(x) for x in (given or {}).get("keep", ()))]
    known_columns(profile, kept)
    done = {"bands": bands | exact, "groups": []}
    if a.k:
        views, done["groups"] = crowded(con, views, profile, a.k, a.by, getattr(a, "hide", ()), kept, without)
    elif alone:
        views, done["groups"] = crowded_by_itself(con, views, profile, getattr(a, "hide", ()), kept, without)
    return views, profile, without, done


def do_check(a):
    if not a.made:
        return check_output(a)
    if a.only or a.band or a.k or a.by:
        raise Problem("--only, --band and --k belong to check <output> --copy --source <tables>.")
    if a.real:
        raise Problem("Either check <output> --source <tables>, or check <tables> --made <rows>.")
    if a.links:
        raise Problem("--links belongs to check <output> --copy --source <tables>.")
    from .check import check, check_copy
    from .pages import check_page
    from .sources import connect
    if a.out:
        new_file(a.out, [*a.source, a.made, *([a.profile] if a.profile else [])])
    con = connect(memory="1500MB")
    real = open_all(con, a.source, a.no_header, read=how_to_read(a))
    made = made_views(con, a.made)
    if not set(real) & set(made):
        raise Problem(f"No table has the same name on both sides. Real: {', '.join(list(real)[:8])}. Made: {', '.join(list(made)[:8])}.")
    profile = read_profile(a.profile) if a.profile else None
    if profile and profile["anonymized"]:
        raise Problem("--profile must be the open profile of the real tables. Leave it out: the tables are then measured again.")
    if profile and set(profile["tables"]) != set(real):
        raise Problem("The profile and the sources do not hold the same tables. Leave --profile out: the tables are then measured again.")
    if a.copy and not profile:
        from .check import measured
        profile = measured(con, real, None, known_links(con, real, a.link))
    known_columns(profile, a.keep)
    result = check_copy(con, real, made, profile, a.keep) if a.copy else check(con, real, made, profile)
    if a.out:
        save(a.out, dumps(result) if a.out.lower().endswith(".json") else check_page(result))
    a.result.update(result)
    if not a.json:
        print(result["verdict"])
        for line in [f"  found again: {s['table']}{'.' if s['columns'] else ''}{' and '.join(s['columns'])}: {s['text']}" for s in result["safe"] if not s["passed"]][:12] + [f"  differs: {x}" for x in result["most_different"]]:
            print(line)
        for x in result.get("undecided") or []:
            print(f"  decide: {x['where']}: {x['values']} {x['text']}. --hide, --keep or --link")
        if result["lost"]:
            print(f"  {len(result['lost'])} rules are lost on purpose: they need a rare value, a date that was moved, or the order of a key.")
        if a.copy and result["small_groups"]:
            print(f"  {len(result['small_groups'])} sets of columns have small groups: a rare row can be recognised without a name.")
        print(f"All figures: {a.out}" if a.out else "For all figures add: -o check.html")
    return NOT_CLEAN if not result["passed"] else UNDECIDED if result.get("undecided") else 0


def links_file(a, con, views):
    """--links, and all columns that are to be kept."""
    from .given import read_links
    if a.links and not views:
        raise Problem("--links needs the real tables: add --source <tables>.")
    given = read_links(con, views, a.links) if a.links else None
    return given, a.keep + [".".join(x) for x in given["keep"]] if given else a.keep


def say_links(a, con, real, made, given):
    """The matches between the columns of each group, before and after. Exit code 3 when one is lost."""
    from .given import in_texts, matches
    before, after = matches(con, real, given), matches(con, made, given)
    texts, texts_after = in_texts(con, real, given), in_texts(con, made, given)
    lost, lost_texts = [x for x in before if before[x] != after[x]], [x for x in texts if texts[x] != texts_after[x]]
    for g, columns in given["groups"].items():
        rows, held = sum(n for (name, a_, b), (_, n) in before.items() if name == g and a_ != b), sum(n for (name, _), (_, n) in texts.items() if name == g)
        same = not any(x[0] == g for x in lost + lost_texts)
        if same and not rows and not held:
            print(f"- links of {g}: no value is shared between its columns or with a text of inside, also not before the copy. Check the names of the columns.")
            continue
        print(f"- links of {g}: {len(columns)} columns, {number(rows)} rows find each other, {number(held)} rows of the texts hold a value, " + ("all as before." if same else "NOT as before:"))
        for x in lost_texts:
            if x[0] == g:
                print(f"    in {x[1]}: {number(texts[x][0])} values in {number(texts[x][1])} rows before, {number(texts_after[x][0])} in {number(texts_after[x][1])} after")
        for x in lost:
            if x[0] == g:
                print(f"    {x[1]} and {x[2]}: {number(before[x][0])} equal values in {number(before[x][1])} rows before, {number(after[x][0])} in {number(after[x][1])} after")
    a.result["links"] = [{"group": g, "columns": [one, two], "before": before[g, one, two], "after": after[g, one, two]} for g, one, two in before if one != two]
    a.result["links"] += [{"group": g, "inside": c, "before": texts[g, c], "after": texts_after[g, c]} for g, c in texts]
    return NOT_CLEAN if lost or lost_texts else 0


def do_copy(a):
    new_folder(a.out, a.source)
    if profile_file(a.source):
        raise Problem(f"{a.source[0]} is a profile. To close it: python -m profiler profile {a.source[0]} --anonymize -o closed.profile.json")
    from .anonymize import anonymize, written_alike
    from .label import UNPROVEN, make_label, write_beside
    from .make import write
    from .sources import connect
    salt = os.environ.get(a.salt_from) if a.salt_from else secrets.token_hex(32)
    if not salt:
        raise Problem(f"The environment variable {a.salt_from} is empty. Put a long random text into it.")
    groups_wanted(a)
    place = Path(a.out).resolve()
    a.report = a.report or str(Path(a.out).parent / f"{place.name}-to-sign.html")
    new_file(a.report, a.source)
    if Path(a.out).resolve() in Path(a.report).resolve().parents:
        raise Problem("--report names real columns and what was done to them. Write it outside of the folder that you pass on.")
    if a.profile and a.link:
        raise Problem("--link belongs to the command that measures the tables. Leave --profile out, or make the profile again with --link.")
    if a.dry_run:
        return dry_run(a, [a.out, a.report])
    con = connect(memory="1500MB")
    views = open_all(con, a.source, a.no_header, read=how_to_read(a))
    given, keep = links_file(a, con, views)
    views, profile, without, less = with_less(a, con, views, given)
    notes, ways = [], {}
    write_beside(a.out, make_label(UNPROVEN, "copy", compared="The command did not finish."))
    write(anonymize(con, views, profile, salt, a.hide, a.keep, a.exact_amounts, notes, given, without, ways), a.out, a.format)
    print(f"{a.out}: one row for each real row, names and keys replaced.")
    made = made_views(con, a.out)
    notes[:0] = say_less(con, made, without, less)
    for line in notes:
        print("- " + line)
    a.result["notes"] = notes
    say_unlinked(a, profile, copy=True, alike=written_alike(con, views, profile) if not any("do not find each other" in x for x in notes) else ())
    if not given:
        say_perhaps(a, profile)
    print("Weaker than made rows: each row still belongs to a real person, and by law such data usually stays personal data.")
    print("The codes can be made again with the same secret text: keep it with the real data." if a.salt_from else "The secret behind the codes was drawn now and is not stored: a second copy will have other codes.")
    code = finish_rows(a, a.out, "copy", con, views, profile, keep=keep, given=given, made=made, without=without)
    from .pages import copy_page
    rows = {t: con.execute(f"SELECT count(*) FROM {v}").fetchone()[0] for t, v in made.items()}
    save(a.report, copy_page(a.label, ways, less["bands"], without, less["groups"], notes, rows))
    a.result["report"] = str(a.report)
    print(f"To read and sign: {a.report}")
    return (say_links(a, con, views, made, given) if given else 0) or code


def say_less(con, made, without, less):
    """What --only, --band and --k did, and the groups counted again in the finished copy."""
    from .narrow import smallest
    out = []
    if without:
        out.append(f"Left out: {', '.join(sorted('.'.join(x) for x in without))}.")
    if less["bands"]:
        out.append(f"Coarser: {', '.join(f"{'.'.join(x)} ({size})" for x, size in less['bands'].items())}.")
    for g in less["groups"]:
        least, groups = smallest(con, made[g["table"]], g["columns"])
        if least < g["k"] and g["rows"]:
            raise Problem(f"The finished copy has a group of {least} rows by {', '.join(g['columns'])}. Do not use it.")
        what = "persons" if g["persons_known"] else "rows, because no column of the tables tells the person"
        out.append(f"At least {g['k']} {what}, share the same {', '.join(g['columns'])} in {g['table']} ({number(groups)} groups). For this the values were emptied in {number(g['emptied'])} of {number(g['rows'])} rows."
                   .replace("persons,", "persons"))
        if g["not_counted"]:
            out.append(f"Not counted in these groups, because more than a tenth of the rows would lose values: {', '.join(g['not_counted'])} in {g['table']}. Such a column can still tell who it is: --hide it, make it coarser with --band, or name it in --by.")
    return out


def do_agent(a):
    from .agent import write_agent_folder
    new_file(Path(a.out) / "profile.json", [a.profile])
    profile = read_profile(a.profile)
    write_agent_folder(profile, a.out, rows_wanted(a.rows, profile))
    print(f"{a.out}: profile.json, README.md, schema.sql" + (", rows/" if a.rows else "") + ". The agent begins with README.md.")
    from .label import label_of
    tell(a, label_of(profile), output=str(a.out))
    if a.rows:
        a.result |= {"checked": False, "may_be_shared": False, "rows": str(Path(a.out) / "rows"), "rows_state": "NOT PROVEN"}
        print("The rows were not compared with the real tables: python -m profiler check " + str(Path(a.out) / "rows") + " --source <tables>")
        say_empty(profile)


def do_ask(a):
    from .ask import as_text, ask
    profile = read_profile(a.profile)
    ask_for_real(a, profile)
    answer = ask(profile, a.words)
    a.result.update(answer)
    if not a.json:
        print(as_text(answer))


def do_connections(a):
    from . import databases
    if a.test:
        kind, _, name = a.test.partition(":")
        if kind.lower() not in ("postgres", "snowflake", "databricks", "dbt", "env") or not name:
            raise Problem("Write --test postgres:name, snowflake:name, databricks:name, dbt:profile.target or env:VARIABLE.")
        found = databases.test(kind.lower(), name)
        print(f"{a.test} opens ({found}).")
        a.result.update({"tested": a.test, "opens": True})
        return
    found = [f"{kind}:{name}" for kind, name in databases.names()]
    a.result["connections"] = found
    print("\n".join(found) if found else "No connection found in pg_service.conf, connections.toml of Snowflake, .databrickscfg or profiles.yml of dbt.")


def do_tables(a):
    from .sources import look
    found = look(a.source, how_to_read(a) | {"limit": None})
    a.result["tables"] = [{k: v for k, v in x.items() if k != "sql"} for x in found]
    for x in a.result["tables"]:
        print(f"{x['table']}  {number(x['rows']) + ' rows' if x.get('rows') is not None else 'rows not counted'}  {x['from']}")


COMMANDS = {"profile": do_profile, "show": do_show, "make": do_make, "run": do_run, "check": do_check, "copy": do_copy, "agent": do_agent, "ask": do_ask, "connections": do_connections, "tables": do_tables}


if __name__ == "__main__":
    sys.exit(main())
