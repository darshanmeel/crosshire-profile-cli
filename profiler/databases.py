"""Reads tables out of databases, by the name of a connection that exists on this machine.

Read only: one transaction or file that cannot write where the database has that, and nothing but SELECT is sent.
The rows are read once into the private temporary folder and measured there. The driver reads the secret; no text
of a driver is ever shown, because it may hold the address or a value. """
import importlib
import os
import re
import shutil
import sqlite3
import sys
import threading
import time
import zlib
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from .links import name_fits
from .sources import SAID, Failed, SourceError, literal, quote

ADDRESS = re.compile(r"(postgres|snowflake|databricks|sqlite|duckdb|dbt|env):(.+)", re.I | re.S)
DRIVERS = {"postgres": ("psycopg", "psycopg[binary]"), "snowflake": ("snowflake.connector", "snowflake-connector-python[pandas]"),
           "databricks": ("databricks.sql", "databricks-sql-connector[pyarrow] databricks-sdk"), "dbt": ("yaml", "pyyaml")}
MOST = 5_000_000          # rows that are read without --yes
BATCH = 50_000
PARTS = 1_048_576         # a hash is cut into this many parts for a sample
SPARE = 1 << 30           # bytes that stay free on the disk


# --- what may be sent ---

QUOTED = r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"|`[^`]*`"
TOKENS = re.compile(QUOTED + r"|--[^\n]*|/\*.*?\*/", re.S)
WRITES = re.compile(r"\b(INSERT|UPDATE|DELETE|MERGE|CREATE|DROP|ALTER|TRUNCATE|GRANT|REVOKE|EXEC|EXECUTE|CALL|COPY|INTO|ATTACH|PRAGMA|SET)\b", re.I)


def check_read_only(sql):
    """The query without comments. The first of two locks: the database itself refuses to write, where it can."""
    clean = TOKENS.sub(lambda m: " " if m[0][0] in "-/" else m[0], sql).strip().removesuffix(";").rstrip()
    words = re.sub(QUOTED, " ", clean)
    if ";" in words:
        raise SourceError("--query takes one statement.")
    if not re.match(r"(SELECT|WITH)\b", words, re.I):
        raise SourceError("--query takes only SELECT or WITH.")
    if found := WRITES.search(words):
        raise SourceError(f"--query only reads, and {found[1].upper()} does not. Put a column with this name in quotes.")
    return clean


# --- addresses and connections ---

def parse(address):
    """'postgres:shop/public.orders' -> postgres, shop, [public, orders]"""
    kind, rest = ADDRESS.fullmatch(address).groups()
    kind = kind.lower()
    if kind in ("sqlite", "duckdb"):
        path, table = (rest, "") if Path(rest).expanduser().exists() else rest.rpartition(":")[::2] if ":" in rest else (rest, "")
        return kind, path, (["main", table] if table else ["main"]) if kind == "sqlite" else [p for p in table.split(".") if p]
    name, _, where = rest.partition("/")
    parts = [p.strip('"`') for p in re.findall(r'"[^"]+"|`[^`]+`|[^.]+', where)]
    if not name or re.search(r"[\s=@]|://", name) or any(re.search(r"['\"`\\]", p) for p in [name, *parts]):          # an address with a password is not repeated
        raise SourceError(f"{kind}: write {kind}:connection/schema, or {kind}:connection/schema.table.")
    return kind, name, parts


def driver(kind):
    module, package = DRIVERS[kind]
    try:
        return importlib.import_module(module)
    except ImportError:
        raise SourceError(f"{kind} needs a package that is not installed: pip install \"{package.split()[0]}\"" + "".join(f" {p}" for p in package.split()[1:])) from None


def connect(kind, name, parts, timeout, folder=None):
    """{kind, con, parts, timeout, name}: an open connection that reads only."""
    given = None
    if kind == "dbt":
        kind, given, parts = from_dbt(name, parts)
    elif kind == "env":
        if not os.environ.get(name):
            raise SourceError(f"The environment variable {name} is empty.")
        if not re.match(r"postgres(ql)?://", os.environ[name]):
            raise SourceError(f"The environment variable {name} must hold an address that begins with postgresql://")
        kind, given = "postgres", os.environ[name]
    db = {"kind": kind, "name": name, "parts": parts, "timeout": timeout, "folder": folder}
    try:
        db["con"] = {"postgres": to_postgres, "snowflake": to_snowflake, "databricks": to_databricks, "sqlite": to_sqlite, "duckdb": lambda *x: to_duckdb(*x, folder)}[kind](name, given, timeout)
    except SourceError:
        raise
    except Exception as e:
        raise Failed(f"{kind}: the connection {name} does not open: {reason(e)}.") from None
    return db


def to_postgres(name, given, timeout):
    psycopg = driver("postgres")
    more = {"connect_timeout": 15, "application_name": "crosshire-profile"}
    con = psycopg.connect(given, **more) if isinstance(given, str) else psycopg.connect(**(given or {"service": name}), **more)
    con.read_only = True                                         # every transaction of this session; it cannot be switched back inside one
    con.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ     # all tables as they were at one moment
    con.execute("SELECT set_config('statement_timeout', %s, true), set_config('TimeZone', 'UTC', true), set_config('DateStyle', 'ISO', true), set_config('IntervalStyle', 'postgres', true)", [str(timeout * 1000)])
    return con


def to_snowflake(name, given, timeout):
    asked = dict(given or {"connection_name": name})
    return driver("snowflake").connect(**asked, login_timeout=30, arrow_number_to_decimal=True,
                                       session_parameters={"STATEMENT_TIMEOUT_IN_SECONDS": timeout, "QUERY_TAG": "crosshire-profile", "TIMEZONE": "UTC"})


def to_databricks(name, given, timeout):
    sql = driver("databricks")
    if not given:
        try:
            config = importlib.import_module("databricks.sdk.core").Config(profile=name)
        except ImportError:
            raise SourceError("databricks needs a package that is not installed: pip install databricks-sdk") from None
        path = os.environ.get("DATABRICKS_HTTP_PATH") or (f"/sql/1.0/warehouses/{config.warehouse_id}" if getattr(config, "warehouse_id", None) else None)
        if not path:
            raise SourceError("databricks: which SQL warehouse? Put warehouse_id into the profile, or its HTTP path into the environment variable DATABRICKS_HTTP_PATH.")
        given = {"server_hostname": re.sub(r"^https?://|/+$", "", config.host), "http_path": path, "credentials_provider": lambda: config.authenticate}
    con = sql.connect(**given, user_agent_entry="crosshire-profile")
    con.cursor().execute(f"SET STATEMENT_TIMEOUT = {int(timeout)}")
    con.cursor().execute("SET TIME ZONE 'UTC'")
    return con


def to_sqlite(name, given, timeout):
    if not Path(name).expanduser().is_file():
        raise Failed(f"{name}: no such file.")
    path = Path(name).expanduser().resolve()
    log = path.with_name(path.name + "-wal")
    still = "&immutable=1" if not log.exists() or not log.stat().st_size else ""          # nobody writes: then SQLite makes no files beside the source
    con = sqlite3.connect(path.as_uri() + "?mode=ro" + still, uri=True)
    end = [0]
    con.set_progress_handler(lambda: time.monotonic() > end[0], 100_000)
    con.create_function("timer_", 0, lambda: end.__setitem__(0, time.monotonic() + timeout))
    con.create_function("part_", -1, lambda *values: zlib.crc32("|".join(map(str, values)).encode("utf-8", "replace")) % PARTS, deterministic=True)
    con.execute("SELECT timer_()")
    con.text_factory = lambda b: b.decode("utf-8", "replace")
    return con


def to_duckdb(name, given, timeout, folder=None):
    """For --query and --limit: no other file can be read through the text of a query."""
    if not Path(name).expanduser().is_file():
        raise Failed(f"{name}: no such file.")
    return duckdb.connect(str(Path(name).expanduser()), read_only=True, config={"enable_external_access": False, "memory_limit": "1GB", "threads": 4, "temp_directory": str(folder or "")})          # else it writes rows beside the source


def reason(e):
    """Why a driver failed, in words of our own: its text may hold the address, the password or a value."""
    state, text = str(getattr(e, "sqlstate", None) or ""), str(e)
    known = {"28": "the login was refused", "3D": "there is no such database", "42501": "this user may not read it", "42P01": "there is no such table", "57014": "it took longer than --timeout", "25006": "the query tried to write",
             "42": "the query has an error", "08": "the network connection broke", "53": "the server is out of room", "22": "a value does not fit its type"}
    for start, words in sorted(known.items(), key=lambda x: -len(x[0])):
        if state.startswith(start):
            return f"{words} (code {state})"
    if "unable to open" in text or "readonly" in text:
        return "it cannot be opened. Another program may be writing to it, and then its folder has to be writable: copy the file with all that stands beside it"
    if "definition of service" in text:
        return "there is no service of this name in pg_service.conf"
    if isinstance(e, sqlite3.OperationalError) and "interrupted" in text or "INTERRUPT" in text.upper() and isinstance(e, (duckdb.Error, OSError, RuntimeError)):
        return "it took longer than --timeout"
    if "not authorized" in text or "prohibited" in text:
        return "the query tried more than to read"
    return f"{type(e).__name__}" + (f", code {state or getattr(e, 'errno', '')}" if state or getattr(e, "errno", None) else "") + ". Check the name of the connection, the network and the rights"


def from_dbt(name, parts):
    """dbt:profile or dbt:profile.target -> kind, what the driver needs, parts"""
    profile, _, target = name.partition(".")
    file, all_ = dbt_file()
    if not isinstance(all_.get(profile), dict) or not all_[profile].get("outputs"):
        raise SourceError(f"dbt: there is no profile {profile} in {file.name}.")
    target = target or str(filled(all_[profile].get("target") or "default"))
    out = all_[profile]["outputs"].get(target)
    if not out:
        raise SourceError(f"dbt: the profile {profile} has no target {target}.")
    out = {k: filled(v) for k, v in out.items()}
    take = lambda **names: {ours: out[theirs] for ours, theirs in names.items() if out.get(theirs) not in (None, "")}
    kind = out.get("type")
    if kind == "postgres":
        given = take(host="host", port="port", user="user", password="password", sslmode="sslmode") | take(password="pass") | take(dbname="database") | take(dbname="dbname")
        return kind, given, parts or [str(out.get("schema") or "public")]
    if kind == "snowflake":
        given = take(account="account", user="user", password="password", role="role", warehouse="warehouse", database="database", schema="schema", authenticator="authenticator", token="token",
                     private_key_file="private_key_path", private_key_file_pwd="private_key_passphrase")
        return kind, given, parts
    if kind == "databricks":
        if not out.get("token"):
            raise SourceError("dbt: only a databricks target with a token can be used. Else take databricks:profile/catalog.schema")
        return kind, take(server_hostname="host", http_path="http_path", access_token="token"), parts or [str(out[k]) for k in ("catalog", "schema") if out.get(k)]
    if kind == "duckdb":
        raise SourceError("dbt: give the DuckDB file itself, for example shop.duckdb")
    raise SourceError(f"dbt: a target of the type {kind} cannot be read. Known: postgres, snowflake, databricks.")


def filled(value):
    """{{ env_var('NAME', 'default') }} -> its value"""
    found = re.fullmatch(r"\s*\{\{\s*env_var\(\s*['\"]([^'\"]+)['\"]\s*(?:,\s*['\"]([^'\"]*)['\"]\s*)?\)\s*(?:\|\s*\w+\s*)?\}\}\s*", value) if isinstance(value, str) else None
    if found and found[1] not in os.environ and found[2] is None:
        raise SourceError(f"dbt: the environment variable {found[1]} is empty.")
    return os.environ.get(found[1], found[2]) if found else value


def dbt_file():
    places = [os.environ.get(v) for v in ("DBT_ENGINE_PROFILES_DIR", "DBT_PROFILES_DIR")] + [".", Path.home() / ".dbt"]
    file = next((f for p in places if p and (f := Path(p) / "profiles.yml").is_file()), None)
    if not file:
        raise Failed("dbt: no profiles.yml in DBT_PROFILES_DIR, here or in the folder .dbt of the user.")
    try:
        return file, driver("dbt").safe_load(file.read_text(encoding="utf-8")) or {}
    except SourceError:
        raise
    except Exception:
        raise Failed("dbt: profiles.yml cannot be read.") from None


def names():
    """[(kind, name)] of the connections on this machine. Only names are taken out of the files, and nothing is contacted."""
    home, env = Path.home(), os.environ.get
    snow = [Path(env("SNOWFLAKE_HOME"))] if env("SNOWFLAKE_HOME") else [home / ".snowflake"] if (home / ".snowflake").is_dir() else [Path(env("XDG_CONFIG_HOME") or home / ".config") / "snowflake", home / "Library/Application Support/snowflake", home / "AppData/Local/snowflake"]
    files = [("postgres", Path(env("PGSERVICEFILE") or home / ".pg_service.conf"))] + ([("postgres", Path(env("PGSYSCONFDIR")) / "pg_service.conf")] if env("PGSYSCONFDIR") else [])
    files += [("snowflake", p / "connections.toml") for p in snow] + [("databricks", Path(env("DATABRICKS_CONFIG_FILE") or home / ".databrickscfg").expanduser())]
    out = []
    for kind, file in files:
        if file.is_file():
            with open(file, encoding="utf-8", errors="replace") as f:
                out += [(kind, m[1].strip().strip('"')) for line in f if (m := re.match(r"\s*\[([^\[\]]+)\]\s*(?:#.*)?$", line))]
    try:
        out += [("dbt", f"{p}.{t}") for p, x in dbt_file()[1].items() if isinstance(x, dict) and isinstance(x.get("outputs"), dict) for t in x["outputs"]]
    except SourceError:
        pass
    return list(dict.fromkeys(out))


# --- which tables ---

def ident(db, *parts):
    mark = "`" if db["kind"] == "databricks" else '"'
    return ".".join(mark + p.replace(mark, mark * 2) + mark for p in parts)


def fetch(db, sql):
    """All rows of a small question to the database."""
    try:
        if db["kind"] in ("snowflake", "databricks"):
            with db["con"].cursor() as cur:
                cur.execute(sql)
                return [tuple(r) for r in cur.fetchall()]
        return db["con"].execute(sql).fetchall()
    except Exception as e:
        raise Failed(f"{db['kind']}: {db['name']} does not answer: {reason(e)}.") from None


def tables(db):
    """[{schema, name, view, rows, bytes, columns: [(name, type)], key, refs: [(column, schema, table, key)]}] below the address. rows None: not known."""
    kind, parts = db["kind"], db["parts"]
    out = {"postgres": postgres_tables, "sqlite": sqlite_tables, "duckdb": duckdb_tables, "snowflake": snowflake_tables, "databricks": databricks_tables}[kind](db, *parts)
    if not out:
        raise SourceError(f"{kind}: no table found in {'.'.join(parts) or db['name']}, or no right to see it.")
    return out


def grouped(rows, columns, keys=(), refs=()):
    """rows: (schema, name, is it a view, rows, bytes). columns: (schema, table, column, type). keys: (schema, table, column). refs: (schema, table, column, schema, table, key)"""
    out = {(s, t): {"schema": s, "name": t, "view": bool(v), "rows": None if n is None else int(n), "bytes": None if b is None else int(b), "columns": [], "key": [], "refs": []} for s, t, v, n, b in rows}
    for s, t, c, type_ in columns:
        if (s, t) in out:
            out[s, t]["columns"].append((c, str(type_)))
    for s, t, c in keys:
        if (s, t) in out:
            out[s, t]["key"].append(c)
    for s, t, c, *there in refs:
        if (s, t) in out:
            out[s, t]["refs"].append((c, *there))
    return [x for x in out.values() if x["columns"]]


def postgres_tables(db, schema=None, table=None):
    where = f"n.nspname = {literal(schema)}" if schema else "n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg_%'"
    where += f" AND c.relname = {literal(table)}" if table else ""
    where += " AND c.relkind IN ('r', 'v', 'm', 'p', 'f') AND NOT c.relispartition AND has_table_privilege(c.oid, 'SELECT')"
    rows = fetch(db, f"SELECT n.nspname, c.relname, c.relkind NOT IN ('r', 'm'), CASE WHEN c.relkind IN ('r', 'm') AND c.reltuples >= 0 THEN c.reltuples::bigint END, pg_table_size(c.oid) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE {where} ORDER BY 1, 2")
    columns = fetch(db, f"SELECT n.nspname, c.relname, a.attname, format_type(a.atttypid, a.atttypmod) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace JOIN pg_attribute a ON a.attrelid = c.oid WHERE {where} AND a.attnum > 0 AND NOT a.attisdropped ORDER BY 1, 2, a.attnum")
    keys = fetch(db, f"SELECT n.nspname, c.relname, a.attname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace JOIN pg_constraint k ON k.conrelid = c.oid AND k.contype = 'p' JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = ANY (k.conkey) WHERE {where} ORDER BY 1, 2, array_position(k.conkey, a.attnum)")
    refs = fetch(db, f"""SELECT n.nspname, c.relname, a.attname, n2.nspname, c2.relname, b.attname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace JOIN pg_constraint k ON k.conrelid = c.oid AND k.contype = 'f' AND cardinality(k.conkey) = 1
        JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = k.conkey[1] JOIN pg_class c2 ON c2.oid = k.confrelid JOIN pg_namespace n2 ON n2.oid = c2.relnamespace JOIN pg_attribute b ON b.attrelid = c2.oid AND b.attnum = k.confkey[1] WHERE {where}""")
    return grouped(rows, columns, keys, refs)


def sqlite_tables(db, schema="main", table=None):
    rows, columns, keys, refs, texts = [], [], [], [], {}
    try:
        inner = {n for n, in fetch(db, "SELECT name FROM pragma_table_list WHERE type = 'shadow'")}          # the inside of full-text tables
    except Failed:                                               # SQLite before 3.37
        inner = set()
    for name, type_, made in fetch(db, "SELECT name, type, sql FROM sqlite_master WHERE type IN ('table', 'view') AND name NOT LIKE 'sqlite_%' ORDER BY name"):
        if table and name.lower() != table.lower() or name in inner:
            continue
        rows.append(("main", name, type_ == "view", fetch(db, f"SELECT count(*) FROM {quote(name)}")[0][0], None))
        about = fetch(db, f"SELECT name, type, pk FROM pragma_table_info({literal(name)})")
        columns += [("main", name, c, t) for c, t, _ in about]
        texts[name] = made
        keys += [("main", name, c) for c, _, k in sorted(about, key=lambda x: x[2]) if k]
        refs += [("main", name, c, "main", parent, key) for parent, c, key in fetch(db, f'SELECT "table", "from", "to" FROM pragma_foreign_key_list({literal(name)})')]
    return [x | {"text": texts[x["name"]]} for x in grouped(rows, columns, keys, refs)]


def duckdb_tables(db, schema=None, table=None):
    found = fetch(db, "SELECT table_schema, table_name, table_type FROM information_schema.tables ORDER BY 1, 2")
    if schema:                                                   # as in sources: schema, table or schema.table
        said = ".".join(filter(None, [schema, table])).lower()
        found = [x for x in found if said in (x[1].lower(), f"{x[0]}.{x[1]}".lower())] or [x for x in found if x[0].lower() == said]
    rows = [(s, t, type_ == "VIEW", fetch(db, f"SELECT count(*) FROM {ident(db, s, t)}")[0][0], None) for s, t, type_ in found]
    keys = [(s, t, c) for s, t, cs in fetch(db, "SELECT schema_name, table_name, constraint_column_names FROM duckdb_constraints() WHERE constraint_type = 'PRIMARY KEY'") for c in cs]
    refs = [(s, t, c[0], s, there, k[0]) for s, t, c, there, k in fetch(db, "SELECT schema_name, table_name, constraint_column_names, referenced_table, referenced_column_names FROM duckdb_constraints() WHERE constraint_type = 'FOREIGN KEY'") if len(c) == len(k) == 1]
    return grouped(rows, fetch(db, "SELECT table_schema, table_name, column_name, data_type FROM information_schema.columns ORDER BY 1, 2, ordinal_position"), keys, refs)


def snowflake_tables(db, *parts):
    if len(parts) < 2:                                           # the connection has a database, and perhaps a schema
        base, schema = fetch(db, "SELECT CURRENT_DATABASE(), CURRENT_SCHEMA()")[0]
        parts = (base, *parts) if parts else (base, schema)
    if not all(parts[:2]):
        raise SourceError("snowflake: which tables? Write snowflake:connection/DATABASE.SCHEMA")
    base = next((n for n in (parts[0], parts[0].upper()) if n), None)
    where = f"UPPER(table_schema) = {literal(parts[1].upper())}" + (f" AND UPPER(table_name) = {literal(parts[2].upper())}" if len(parts) > 2 else "")
    base = base if base != base.lower() else base.upper()        # a name without quotes is stored in capitals
    db["base"] = base
    rows = fetch(db, f"SELECT table_schema, table_name, table_type LIKE '%VIEW%', row_count, bytes FROM {ident(db, base)}.INFORMATION_SCHEMA.TABLES WHERE {where} ORDER BY 1, 2")
    columns = fetch(db, f"SELECT table_schema, table_name, column_name, data_type FROM {ident(db, base)}.INFORMATION_SCHEMA.COLUMNS WHERE {where} ORDER BY 1, 2, ordinal_position")
    keys = [(r[2], r[3], r[4]) for r in sorted(fetch(db, f"SHOW PRIMARY KEYS IN SCHEMA {ident(db, base, rows[0][0])}"), key=lambda r: r[5])] if rows else []       # created_on, database, schema, table, column, key_sequence
    return grouped(rows, columns, keys)


def databricks_tables(db, *parts):
    if len(parts) < 2:
        raise SourceError("databricks: which tables? Write databricks:profile/catalog.schema")
    db["base"] = parts[0]
    where = f"lower(table_schema) = {literal(parts[1].lower())}" + (f" AND lower(table_name) = {literal(parts[2].lower())}" if len(parts) > 2 else "")
    about = lambda what: f"{ident(db, parts[0])}.information_schema.{what}"
    found = fetch(db, f"SELECT table_schema, table_name, table_type LIKE '%VIEW%' FROM {about('tables')} WHERE {where} ORDER BY 1, 2")
    rows = []
    for s, t, view in found:                                     # there is no number of rows in the catalogue
        rows.append((s, t, view, None if view else fetch(db, f"SELECT count(*) FROM {ident(db, parts[0], s, t)}")[0][0], None))
    return grouped(rows, fetch(db, f"SELECT table_schema, table_name, column_name, full_data_type FROM {about('columns')} WHERE {where} ORDER BY 1, 2, ordinal_position"))


# --- what is read ---

def plan(db, options):
    """[{name, schema, sql, rows, there, sample, with, bytes}]: one statement for each table or query, before anything is read."""
    if options.get("queries"):
        return [{"name": n, "schema": None, "sql": check_read_only(q), "columns": None, "rows": None, "there": None, "sample": False, "with": [], "bytes": None, "query": True} for n, q in options["queries"].items()]
    found, wanted = tables(db), options.get("tables") or []
    if wanted:
        fits = lambda x, w: w.lower() in (x["name"].lower(), f"{x['schema']}.{x['name']}".lower())
        if missing := [w for w in wanted if not any(fits(x, w) for x in found)]:
            raise SourceError(f"--tables: there is no {missing[0]}. There: {', '.join(x['name'] for x in found[:20])}.")
        found = [x for x in found if any(fits(x, w) for w in wanted)]
    if options.get("limit"):
        for x in found:
            if x["rows"] is None or not x["view"] and x["rows"] <= 2 * options["limit"] and db["kind"] == "postgres":          # only an estimate, or none
                x["rows"] = fetch(db, f"SELECT count(*) FROM {place(db, x)}")[0][0]
        choose(db, found, options["limit"])
    out = []
    for x in found:
        conditions = x.get("conditions")
        there = x["rows"]
        out.append({"name": x["name"], "schema": x["schema"], "columns": x["columns"], "there": there, "rows": None if there is None else round(there * x.get("share", 1)), "sample": bool(conditions),
                    "with": x.get("with", []), "bytes": None if x["bytes"] is None else round(x["bytes"] * x.get("share", 1)), "query": False,
                    "sql": f"SELECT {', '.join(column(db, c, t) for c, t in x['columns'])} FROM {place(db, x)}" + (f" WHERE {conditions}" if conditions else "")})
    return out


def place(db, x):
    return ident(db, *([db["base"]] if db.get("base") else []), x["schema"], x["name"])


def column(db, name, type_):
    """A column as it is read: what has no plain form in a file comes as text."""
    q, t = ident(db, name), type_.upper()
    if db["kind"] == "snowflake":
        if t in ("TIMESTAMP_TZ", "TIMESTAMP_LTZ"):
            return f"CONVERT_TIMEZONE('UTC', {q})::TIMESTAMP_NTZ AS {q}"
        if t in ("VARIANT", "OBJECT", "ARRAY", "MAP", "GEOGRAPHY", "GEOMETRY", "VECTOR", "BINARY"):
            return f"TO_VARCHAR({q}) AS {q}"
    if db["kind"] == "duckdb" and t in ("INTERVAL", "BIT"):
        return f"{q}::VARCHAR AS {q}"
    if db["kind"] == "databricks" and re.match(r"STRUCT|ARRAY|MAP|VARIANT", t):
        return f"to_json({q}) AS {q}"
    return q


def choose(db, found, limit):
    """--limit: tables up to the limit stay whole. Of a bigger one a part is drawn by the hash of its key, the same at every call.
    A table that points to bigger ones follows the biggest: the rows of the drawn customers, so each keeps all orders. What the
    drawn rows need from the other tables is read there in addition, so every join holds."""
    for x in found:
        x["parents"] = parents_of(x, found)
        x["whole"] = x["rows"] <= limit * 1.1

    def base(x, above=()):
        """(condition, share) of the drawn rows, without what others need from this table."""
        if x["whole"] or id(x) in above:
            return "", 1.0
        conditions, share, x["with"] = [], 1.0, []
        first = max((p for p in x["parents"] if p[0] is not x and not p[0]["whole"] and id(p[0]) not in above), key=lambda p: p[0]["rows"], default=None)
        if first and (above_it := base(first[0], (*above, id(x))))[0]:
            p, c, k = first
            q, key = ident(db, c), ident(db, k)
            # a row without a partner stays with the same share, or the sample would have no orphans
            conditions.append(f"({q} IN (SELECT {key} FROM {place(db, p)} WHERE {above_it[0]}) OR ({q} IS NULL OR {q} NOT IN (SELECT {key} FROM {place(db, p)} WHERE {key} IS NOT NULL)) AND {hashed(db, x, x['key'], above_it[1], p['name'])})")
            share, x["with"] = above_it[1], [p["name"]]
        if x["rows"] * share > limit * 1.1:
            own = limit / (x["rows"] * share)
            conditions.append(hashed(db, x, x["key"], own))
            share *= own
        return " AND ".join(conditions), share

    def needed(p, above=()):
        """Conditions for the rows of this table that drawn rows of others point to."""
        out = []
        for x in found:
            for parent, c, k in x["parents"]:
                if parent is not p or x is p or id(x) in above:
                    continue
                own, more = base(x)[0], needed(x, (*above, id(p)))
                if x.get("with") == [p["name"]] and not more:
                    continue                                      # they were drawn by this table, so it has their partners
                where = " OR ".join(f"({w})" for w in [own, *more] if w) if own else ""
                out.append(f"{ident(db, k)} IN (SELECT {ident(db, c)} FROM {place(db, x)}" + (f" WHERE {where}" if where else "") + ")")
        return out

    lost = []
    for x in found:
        if x["whole"]:
            continue
        own, x["share"] = base(x)
        conditions = [own, *needed(x)]
        for p, c, k in x["parents"]:
            if p is x and db["kind"] in ("sqlite", "duckdb", "postgres"):          # a tree: all that stand above a drawn row
                q, key, here = ident(db, c), ident(db, k), place(db, x)
                conditions.append(f"{key} IN (WITH RECURSIVE up_ (k_) AS (SELECT {q} FROM {here} WHERE {' OR '.join(f'({w})' for w in conditions)} UNION SELECT t_.{q} FROM {here} t_ JOIN up_ ON t_.{key} = up_.k_) SELECT k_ FROM up_)")
            elif p is x:
                lost.append(f"{x['name']}.{c}")
        x["conditions"] = " OR ".join(f"({w})" for w in conditions)
    if lost:
        SAID.append(f"--limit does not keep the links inside a table: {', '.join(lost)}. Read these tables whole, or do not use such rules.")
        print("WARNING " + SAID[-1], file=sys.stderr)


def parents_of(x, found):
    """[(table, column here, its key)]: said by the database, or a column with the name of the key."""
    out, types = [], dict(x["columns"])
    for p in found:
        there = dict(p["columns"])
        said = [(c, k or (p["key"][0] if len(p["key"]) == 1 else None)) for c, s, t, k in x["refs"] if (s, t) == (p["schema"], p["name"])]
        key = p["key"][0] if len(p["key"]) == 1 else next((c for c in there if name_fits(c, p["name"], c) == 1), None)
        fits = [(c, key) for c in types if key and p is not x and sort_of_type(types[c]) == sort_of_type(there[key]) and name_fits(c, p["name"], key) >= .95 and [c] != x["key"]]
        out += [(p, c, k) for c, k in (said or fits[:1]) if k in there]
    return out


def sort_of_type(type_):
    """INT, INTEGER and BIGINT find each other."""
    t = type_.upper()
    return "number" if re.match(r"U?(TINY|SMALL|MEDIUM|BIG|HUGE)?INT|LONG|SHORT|BYTE$|SERIAL|(NUMBER|DECIMAL|NUMERIC)(\(\d+(, ?0)?\))?$", t) else "text" if re.match(r"(N?VAR)?CHAR|TEXT|STRING|CHARACTER|NCHAR|CLOB", t) else t


def hashed(db, x, columns, share, use=""):
    """A condition that holds for this share of the rows, always for the same ones. Two conditions of one table need another use, or they draw the same rows."""
    most, kind = max(1, round(share * PARTS)), db["kind"]
    if kind == "sqlite":
        if x["view"] or "WITHOUT ROWID" in " ".join((x.get("text") or "").upper().split()):
            return f"part_({', '.join([literal(use), *(quote(c) for c in columns or [c for c, _ in x['columns']][:12])])}) < {most}"
        turn, big = 1640531527 - 2 * (zlib.crc32(use.encode()) % 1_000_000 if use else 0), 4294967296          # below 64 bits for every rowid, also for milliseconds and negative ones
        return f"((((rowid % {big} + {big}) % {big}) * {turn} + ((rowid / {big}) % 65536 + 65536) % 65536 * 2654435761) % {big} / 4096) < {most}"
    text = " || '|' || ".join(f"coalesce(cast({ident(db, c)} AS {'STRING' if kind == 'databricks' else 'VARCHAR'}), '')" for c in columns or [c for c, t in x["columns"] if not re.match(r"STRUCT|ARRAY|MAP|VARIANT|OBJECT|GEO|VECTOR|BINARY|BYTEA|BLOB|XML", t.upper())][:12])
    text += f" || {literal(use)}" if use else ""
    number = {"postgres": f"(hashtextextended({text}, 1) & {PARTS - 1})", "duckdb": f"(hash({text}) % {PARTS})", "snowflake": f"BITAND(HASH({text}), {PARTS - 1})", "databricks": f"(xxhash64({text}) & {PARTS - 1})"}[kind]
    return f"{number} < {most}"


def stop_big(plans, options, free):
    """Before the first row: too many rows, or too little room."""
    rows = sum(p["rows"] or 0 for p in plans)
    if rows > MOST and not options.get("yes"):
        raise SourceError(f"About {rows:,} rows would be read. Say --yes to read them all, or --limit 200000 for a random part of each bigger table, or --tables for some of them.")
    if (need := 3 * sum(p["bytes"] or 0 for p in plans) + SPARE) > free:
        raise SourceError(f"The temporary folder has {free / 1e9:.1f} GB free, about {need / 1e9:.1f} GB are needed. Name another one with --temp, or read less with --limit.")


def say(plans, db):
    for p in plans:
        rows = "an unknown number of rows" if p["rows"] is None else f"about {p['rows']:,} rows"
        print(f"reading {p['name']} from {db['kind']}: " + ("the rows of a query" if p["query"] else rows) + (f", a random part of {p['there']:,}" + (f", those of the {' and '.join(p['with'])} that were drawn" if p["with"] else "") if p["sample"] else ""), file=sys.stderr, flush=True)


# --- reading ---

PG_TYPES = {"boolean": "BOOLEAN", "smallint": "SMALLINT", "integer": "INTEGER", "bigint": "BIGINT", "real": "FLOAT", "double precision": "DOUBLE", "date": "DATE", "timestamp without time zone": "TIMESTAMP",
            "timestamp with time zone": "TIMESTAMPTZ", "time without time zone": "TIME", "uuid": "UUID", "json": "JSON", "jsonb": "JSON", "bytea": "BLOB"}


def read(db, p, target, options):
    """One table or query into a Parquet file; gives {column: type} for what the file cannot say itself."""
    most = None if options.get("yes") else MOST
    try:
        casts = {"postgres": read_postgres, "sqlite": read_sqlite, "duckdb": read_duckdb}.get(db["kind"], read_arrow)(db, p, target, most)
    except SourceError:
        raise
    except Exception as e:
        raise Failed(f"{db['kind']}: {p['name']} cannot be read: {reason(e)}.") from None
    if most and pq.ParquetFile(target).metadata.num_rows > most:
        raise SourceError(f"{p['name']} has more than {most:,} rows. Say --yes to read them all" + ("." if p["query"] else ", or --limit 200000 for a random part."))
    return casts or {}


def room(target):
    if shutil.disk_usage(Path(target).parent).free < SPARE:
        raise SourceError("Stopped: less than 1 GB is free in the temporary folder. Name another one with --temp, or read less with --limit.")


def read_postgres(db, p, target, most):
    con, sql = db["con"], p["sql"]
    con.execute("SAVEPOINT one")
    with con.cursor(name="tried") as cur:                        # the server itself reads the text as one single SELECT, before it goes into COPY ( )
        cur.execute(sql)
        cur.fetchmany(0) if cur.description else None
        types = {d.name: pg_type(con, d) for d in cur.description}
        order = [d.name for d in cur.description]
    if len(set(n.lower() for n in order)) < len(order):
        raise SourceError(f"{p['name']}: two columns of the query have the same name. Give each its own.")
    text = f"{target}.csv"
    with con.cursor() as cur, open(text, "wb") as f:
        with cur.copy(f"COPY (SELECT * FROM (\n{sql}\n) q" + (f" LIMIT {most + 1}" if most else "") + ") TO STDOUT (FORMAT csv)") as copy:
            for i, part in enumerate(copy):
                f.write(part)
                i % 5000 or room(target)
    names = ", ".join(f"{literal(n)}: 'VARCHAR'" for n in order)
    work = duckdb.connect(config={"memory_limit": "1GB", "threads": 4, "temp_directory": str(Path(target).parent)})
    work.execute("SET TimeZone = 'UTC'")
    asked = []
    for n in order:
        q, t = quote(n), types[n]
        if t == "NUMERIC":                                       # numeric without places: as many as the values need
            digits, places = work.execute(f"SELECT max(length(regexp_replace(split_part({q}, '.', 1), '[^0-9]', '', 'g'))), max(length(split_part({q}, '.', 2))) FROM read_csv({literal(text)}, header = false, columns = {{{names}}}, allow_quoted_nulls = false, delim = ',', quote = '\"', escape = '\"')").fetchone()
            t = f"DECIMAL(38, {places or 0})" if (digits or 0) + (places or 0) <= 38 else "DOUBLE"
        asked.append(f"{q}::{t} AS {q}" if t not in ("VARCHAR", "JSON", "UUID") else q)
    work.execute(f"COPY (SELECT {', '.join(asked)} FROM read_csv({literal(text)}, header = false, columns = {{{names}}}, allow_quoted_nulls = false, delim = ',', quote = '\"', escape = '\"', max_line_size = 100000000)) TO {literal(target)} (FORMAT parquet)")
    work.close()
    os.unlink(text)
    return {n: t for n, t in types.items() if t in ("JSON", "UUID")}


def pg_type(con, d):
    name = con.execute("SELECT format_type(%s, NULL)", [d.type_code]).fetchone()[0]
    if name == "numeric":
        return f"DECIMAL({d.precision}, {d.scale})" if d.precision and d.precision <= 38 and 0 <= (d.scale or 0) <= d.precision else "NUMERIC"
    return PG_TYPES.get(name, "VARCHAR")


def read_sqlite(db, p, target, most):
    con = db["con"]
    con.execute("SELECT timer_()")
    allowed = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}
    con.set_authorizer(lambda what, a, b, *_: sqlite3.SQLITE_OK if what in allowed or (what, a, b) == (sqlite3.SQLITE_PRAGMA, "data_version", None) else sqlite3.SQLITE_DENY)          # a full-text table asks for its version
    try:
        names = [d[0] for d in con.execute(f"SELECT * FROM ({p['sql']}) LIMIT 0").description]
        sorts = con.execute("SELECT " + ", ".join(f"max(typeof({quote(n)}) = 'integer') + 2 * max(typeof({quote(n)}) = 'real') + 4 * max(typeof({quote(n)}) = 'text') + 8 * max(typeof({quote(n)}) = 'blob')" for n in names) + f" FROM ({p['sql']})").fetchone()
        types = [{0: pa.string(), 1: pa.int64(), 2: pa.float64(), 3: pa.float64(), 8: pa.binary()}.get(s or 0, pa.string()) for s in sorts]          # SQLite asks no type of a column
        cur = con.execute(p["sql"] + (f"\nLIMIT {most + 1}" if most and not p["query"] else ""))
        schema, rows_read = pa.schema(list(zip(names, types))), 0
        with pq.ParquetWriter(target, schema) as out:
            while rows := cur.fetchmany(BATCH):
                fits = lambda v, t: v if v is None or not pa.types.is_string(t) or isinstance(v, str) else v.decode("utf-8", "replace") if isinstance(v, bytes) else str(v)
                out.write_batch(pa.record_batch([pa.array([fits(v, t) for v in col], t) for col, t in zip(zip(*rows), types)], schema=schema))
                room(target)
                rows_read += len(rows)
                if most and rows_read > most:
                    break
    finally:
        con.set_authorizer(None)


def read_duckdb(db, p, target, most):
    timer = threading.Timer(db["timeout"], db["con"].interrupt)
    timer.start()
    try:
        write(db["con"].sql(p["sql"] + (f"\nLIMIT {most + 1}" if most and not p["query"] else "")).to_arrow_reader(BATCH), target, most)
    finally:
        timer.cancel()
    return {c: t for c, t in p["columns"] or [] if t in ("UUID", "JSON", "HUGEINT")}


def read_arrow(db, p, target, most):
    """Snowflake and Databricks hand over Arrow tables."""
    with db["con"].cursor() as cur:
        cur.execute(f"SELECT * FROM (\n{p['sql']}\n) q" + (f" LIMIT {most + 1}" if most else ""))
        if db["kind"] == "snowflake":
            parts = (b if isinstance(b, pa.Table) else pa.Table.from_batches([b]) for b in cur.fetch_arrow_batches())
            nothing = pa.schema([(d[0], pa.string()) for d in cur.description])
        else:
            first = cur.fetchmany_arrow(BATCH)
            nothing = first.schema
            parts = follow(first, lambda: cur.fetchmany_arrow(BATCH))
        write(parts, target, most, nothing)


def follow(part, more):
    while part.num_rows:
        yield part
        part = more()


def widest(schema):
    """A driver may send small numbers as int8 and later ones as int16: the first part must not decide."""
    wide = lambda t: pa.int64() if pa.types.is_signed_integer(t) else t
    return pa.schema([f.with_type(wide(f.type)) for f in schema])


def write(parts, target, most, nothing=None):
    out, n = None, 0
    try:
        for part in parts:
            part = pa.Table.from_batches([part]) if isinstance(part, pa.RecordBatch) else part
            part = part.cast(out.schema if out else widest(part.schema) if nothing is not None else part.schema)
            out = out or pq.ParquetWriter(target, part.schema)
            out.write_table(part)
            n += part.num_rows
            room(target)
            if most and n > most:
                break
        if not out:
            out = pq.ParquetWriter(target, parts.schema if nothing is None else nothing)
    finally:
        if out:
            out.close()


def close(db):
    try:
        db["con"].rollback() if hasattr(db["con"], "rollback") and db["kind"] == "postgres" else None
        db["con"].close()
    except Exception:
        pass


def is_sqlite(path):
    try:
        with open(path, "rb") as f:
            return f.read(16) == b"SQLite format 3\0"
    except OSError:
        return False


def address_of(arg, options):
    """The address when a source is read by this module: also a SQLite file under any name, and a DuckDB file when only a part of it is asked for."""
    from .sources import DATABASE
    if ADDRESS.fullmatch(arg):
        return arg
    match = DATABASE.match(arg)
    path, table = (match["path"], match["table"]) if match else (arg, None)
    if is_sqlite(Path(path).expanduser()):
        return f"sqlite:{path}" + (f":{table}" if table else "")
    if match and any(options.get(k) for k in ("tables", "queries", "limit")):
        return f"duckdb:{path}" + (f":{table}" if table else "")
    return None


def open_plans(addresses, options, folder=None):
    """[(db, plans)] for all addresses. The databases are asked for names, types and numbers of rows, no row is read."""
    if options.get("queries") and len(addresses) != 1:
        raise SourceError("--query needs exactly one database as the source.")
    out = []
    try:
        for a in addresses:
            db = connect(*parse(a), options.get("timeout") or 600, folder)
            out.append((db, []))
            out[-1][1].extend(plan(db, options))
    except BaseException:
        for db, _ in out:
            close(db)
        raise
    return out


def read_all(addresses, options, folder):
    """Reads every table into a Parquet file in the folder: [(name, schema, where, file, types, how it was read)]"""
    opened, out = open_plans(addresses, options, folder), []
    try:
        plans = [p for _, some in opened for p in some]
        stop_big(plans, options, shutil.disk_usage(folder).free)
        print(f"The rows are read once into the private folder {folder}, measured there, and deleted at the end.", file=sys.stderr, flush=True)
        for db, some in opened:
            say(some, db)
            for p in some:
                target = Path(folder) / f"read_{len(out)}.parquet"
                types = read(db, p, target, options)
                rows = pq.ParquetFile(target).metadata.num_rows
                how = {"database": db["kind"], "there": p["there"] if p["sample"] else rows, "read": rows, "sample": p["sample"], "with": p["with"], "query": p["query"]}
                if p["sample"] and not rows:
                    raise SourceError(f"{p['name']}: --limit drew no row of {p['there']:,}. Take a higher limit, or read the table whole with --yes.")
                out.append((p["name"], p["schema"], f"{db['kind']}:{db['name']}", target, types, how))
    finally:
        for db, _ in opened:
            close(db)
    return out


def test(kind, name, timeout=30):
    """Does the connection open, and does it read only?"""
    db = connect(kind, name, [], timeout)
    try:
        fetch(db, "SELECT 1")
    finally:
        close(db)
    return db["kind"]
