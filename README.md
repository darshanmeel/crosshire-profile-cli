# Crosshire Profile CLI

**Give an AI agent data it can work with, without showing it the real rows.** Crosshire Profile measures your tables, writes down what is in them, and makes new rows that behave like them. SQL and code written on the new rows run unchanged on the real tables: names and types are the same.

**Three things it can do**
- **Measure:** a profile of your tables, with real values or without.
- **Make rows:** any number of new rows that behave like yours.
- **Copy with links kept:** every row anonymised, and the same id or name gets the same new value in every table, also inside tags, paths and JSON. So a query still finds its session, its job and its file: [`copy --links`](#made-rows-or-a-copy). Tried on example records only, so keep such a copy in-house for now.

```
 where the real data is                     |  anywhere, once the label says ANONYMISED AND CHECKED
                                            |
 real tables --> profile --anonymize -------|--> profile.json --> make --------------> made rows
   ^    |                                   |         |
   |    +------> copy --> the copy, one     |         |
   |                      row for each row  |         |
   |                                        |         +--------> ask, show, agent --> SQL, code, rules
   |                                        |                                               |
   +---------------------- the same SQL and code run on the real tables <-------------------+
```

> **Beta.** Tested on a few datasets in finance and life sciences, not widely tested yet. [What the check can miss](#what-the-check-can-miss) and [which databases it ran on](#databases) stand below. Read a profile before you hand it out.

## Install
**As a command, with a fixed version** (Python 3.12 or newer):
```
python3 -m venv ~/crosshire-profile-cli
~/crosshire-profile-cli/bin/pip install "crosshire-profile-cli @ git+https://github.com/darshanmeel/crosshire-profile-cli.git@v0.6.0"
~/crosshire-profile-cli/bin/crosshire-profile --version
```
- **From a zip file:** on GitHub press **Code → Download ZIP**, unpack it, then `pip install ./crosshire-profile-cli-main`. The `.whl` file of a [release](https://github.com/darshanmeel/crosshire-profile-cli/releases) works the same way: `pip install <file>.whl`.
- **With the browser pages:** install [crosshire-profile](https://github.com/darshanmeel/crosshire-profile), it brings this command along.
- **For a database** name it in brackets: `crosshire-profile-cli[snowflake] @ git+…`. There are `postgres`, `snowflake`, `databricks` and `dbt`.
- **In another program:** add the line in quotes above to its `requirements.txt`, then call the command with `--json`. Do not import the code. If your versions of DuckDB or pyarrow do not fit, give the command an environment of its own.

## Try it on example data
In a clone of this repo:
```
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
bash examples/try.sh
```
`try.sh` takes about two minutes. It makes the tables of an example shop, runs everything on it with `--anonymize`, and compares one query on real and made rows. It writes only below `out/try`.

The commands below need the environment: `source .venv/bin/activate`. They use the same example shop:
```
python examples/make_shop.py -o data --times 0.5
```

## In the browser
The UI is a repo of its own, [crosshire-profile](https://github.com/darshanmeel/crosshire-profile). It installs this command and starts it: load, profile, make and check with the mouse.

## The three commands
**1. `profile`: only the profile**
```
$ python -m profiler profile data/ -o shop.profile.json
shop.profile.json: 8 tables, 198,278 rows.
NOT ANONYMISED: real values inside. Do not pass it on.
```
**2. `make`: only the rows, from the profile**
```
$ python -m profiler make shop.profile.json -o made/
made/: customers 5,000, products 1,000, newsletter 3,000, orders 30,000, order_lines 102,453, payments 30,812, shipments 22,013, support_tickets 4,000 made rows.
NOT ANONYMISED: real values inside. Do not pass it on.
```
**3. `run`: 1 and then 2 in one go. With `--anonymize` no real value is meant to be left**, and the check says whether that is so:
```
$ python -m profiler run data/ -o shop/ --anonymize
shop/profile.json: 8 tables, 196,000 rows.
ANONYMISED AND CHECKED: no real value found again. …
Real texts of these columns stand in the file, read through them: customers.city, customers.country, …
28 things were left out, they are listed in the file. This is not formal differential privacy.

shop/made: customers 5,000, products 1,000, newsletter 3,000, orders 30,000, order_lines 100,000, payments 31,000, shipments 22,000, support_tickets 4,000 made rows.
ANONYMISED AND CHECKED: no real value found again. …
```
`--anonymize` belongs to `profile` and `run`. `make` and `run` also take `--times 2`, `--rows 1000000`, `--seed 1` and `--format csv`.

**`copy`: one new row for each real row, anonymised as far as it can by itself**
```
$ python -m profiler copy data/ -o copy/ --profile shop.profile.json
copy/: one row for each real row, names and keys replaced.
```
A source is a CSV, JSON or Parquet file, a folder of them, `file.duckdb[:schema.table]`, or a [database](#databases). No command writes over a source or into a folder that holds tables already: take a new folder behind `-o`.

## Call it from an AI agent or a process
**`--json` gives one JSON object on stdout, everything else goes to stderr, and nothing is ever asked.** The command `crosshire-profile` is the same as `python -m profiler`.
```
$ crosshire-profile profile shop.db --tables customers,orders --limit 1000 -o s.json --anonymize --json 2>/dev/null
{"contract": 1, "command": "profile", "ok": true, "exit_code": 0, "anonymised": true, "checked": true,
 "may_be_shared": true, "label": {"state": "ANONYMISED AND CHECKED", …}, "output": "s.json",
 "tables": {"customers": 1000, "orders": 1000}, …}
$ crosshire-profile ask s.json "column orders.total" --json
{"contract": 1, "command": "ask", "ok": true, "title": "orders.total", "lines": ["type: DECIMAL(12,2), kind amount, …
```
| Exit code | Means | Do |
|---|---|---|
| 0 | done | read `may_be_shared` before you pass anything on |
| 1 | failed: a file or database could not be read, or does not exist | read `error` |
| 2 | wrong call | change the call as `error` says |
| 3 | a check was not passed | do not pass the output on |
| 4 | a copy keeps numbers that can belong to persons, or that can be times | decide with `--hide`, `--keep` or `--link` |

- `--dry-run` says what would be read and written, for a database with the SQL, and does neither.
- With `--json`, an output with real values must be asked for: `--real`. Else the call ends with 2.
- **Fields of every answer:** `contract`, `command`, `ok`, `exit_code`, and `error` when something went wrong.
- **Fields of an output:** `output`, `anonymised`, `checked`, `may_be_shared`, `label` with `state`, `what`, `text` and `found` (places and numbers, never a value), and `warnings`. With `--dry-run`: `would_read`, `would_write`.
- **For a copy `may_be_shared` is always false:** each row still belongs to a real person, so a person decides.
- `contract` is 1. New fields may come at any time, so ignore what you do not know. It grows only when a field goes away or changes its meaning.

## Databases
**By the name of a connection that this machine knows already. Never a password on the command line.**

| Source | Connection comes from | Ran on |
|---|---|---|
| `sqlite:shop.db`, `shop.duckdb` | the file | SQLite, DuckDB |
| `postgres:shop/public` | `pg_service.conf` | not run yet |
| `env:SHOP_ADDRESS/public` | a variable that holds `postgresql://…` | Postgres 16 in a container, example tables |
| `snowflake:shop/DB.SCHEMA` | `connections.toml` | not run yet, only against a driver that plays it |
| `databricks:shop/catalog.schema` | `.databrickscfg` and a SQL warehouse | not run yet, only against a driver that plays it |
| `dbt:shop.prod/schema` | `profiles.yml` of dbt, for the three above | not run yet |

```
$ python -m profiler connections                         # the names, nothing is contacted
$ python -m profiler tables postgres:shop/public         # tables and rows
$ python -m profiler run postgres:shop/public --tables customers,orders --limit 200000 -o shop/ --anonymize
$ python -m profiler profile postgres:shop --query "days=SELECT day, sum(amount) AS amount FROM orders GROUP BY 1" -o days.json --anonymize
```
**The rows leave the database once.** They go into a private folder of this computer, are measured there, and are deleted at the end, also after an error. So run it only where the real rows may be.
- **The folder** is in the temporary folder of the system. `--temp /path` puts it elsewhere, for example on an encrypted disk. After `kill -9` the next start with the same `--temp` (or again without it) deletes it.
- **Only SELECT is sent.** Postgres, SQLite and DuckDB are opened read only. **For Snowflake and Databricks the real protection is a role that may only read**, because they have no such session.
- **Above 5 million rows it stops** and asks for `--yes`, `--tables` or `--limit`. `--limit 200000` takes about so many random rows of each bigger table, with all rows they belong to. The label says so.
- Each database needs its package, see [Install](#install).

## Made rows or a copy?
| | `make` | `copy` |
|---|---|---|
| Comes from | the profile alone | each real row |
| Number of rows | any | the same as the real tables |
| Good for | tests, demos, load tests, code for an AI agent | errors that hang on single real cases, exact joins; with `--links` also records of platforms, so that an AI agent can search them for links; exact sums only with `--exact-amounts` |
| What is lost | rare cases, patterns the profile has no rule for | rare words, names, real dates |
| Privacy | no row stands for a real person | **weaker:** each row still belongs to a real person, and by law such data usually stays personal data |

Take `make` first. Take `copy` only when made rows do not show the problem.

**Do not use `copy` for data that leaves the place, for now.** Its search for customer numbers under other names is not proven.

What `copy` does with a row:
- **Names, mails, phones, addresses and keys get new ones.** The same key stays the same in every table, so joins hold. A column with the keys of another table is found by its values, also when it is called buyer or amount, and also when a few percent of its rows find no key. A key may be a number in one table and a text in the other, 1001 and "1001". With "01001" the join is lost, and the command names it. A column that only looks like such a key is not joined: the command names it, with the `--link` to add.
- **Links between tables: found, named or passed on.** Name one with `--link payments.payer=customers.customer_id`. Or find them once on a small part that holds whole customers, `profile small/ -o small.json`, look at them with `ask small.json relations`, and pass all of them on: `copy big/ -o copy/ --link small.json`. The command still looks for more in the big tables. A link counts when at least half of the rows find their key.
- **All dates of a person move by the same secret number of days**, so the time between them stays. Birth dates move by a step of their own.
- **Times in number columns move too,** whatever the column is called: seconds, milliseconds, microseconds or nanoseconds since 1970, when a time of the same row or the name of the column confirms it. When nothing does, the numbers stay, and the label asks for a decision.
- **The time of the day stays, to the last digit.** Who has the real log finds the persons by it. `--hide seen_at` closes a column.
- **Words stay only where the closed profile shows them too.** Rare ones become `country_other`.
- **Amounts stay, salaries too.** Persons who stand out by them get a secret factor on all their amounts, so totals change, sometimes by a lot; `--exact-amounts` leaves them. One known fee or price of such a person gives the factor away. `--hide salary` closes a column.

**It anonymises as much as it can by default.** Without any option, `copy` also does this:
| By itself | Why | Leave it out |
|---|---|---|
| Ages and years of birth in steps of ten: 37 becomes 30. They stay numbers, so a program still reads them | an exact age together with a place often finds one person | `--keep age` |
| At least 5 persons share the same age, gender, place, nationality and so on. Where fewer do, these values become empty; the rows stay, so joins and sums stay | together such columns tell who it is, also without a name | `--fine` |
| A page to read and sign, `<out>-to-sign.html` beside the copy: what was done to each column, where real values stay, what is still a risk | a person decides, not the command | |

- **It finds these columns by their names** (age, gender, city, nationality, marital status, occupation and more, also in German) in tables where a column tells the person. Read the page: a column with another name is not found.
- **A column that would empty more than a tenth of the rows is not counted,** and the command names it. Then `--hide` it, make it coarser, or name it in `--by`.
- **Not with `--links`:** records of a platform stay as they are.
- `--fine` turns the first two off, for example when a program must see exact ages. Use the same options for `check copy/ --copy --source data/`.

**Even less in the copy: four options**
```
$ python -m profiler copy data/ -o copy/ --only customer_id,age,postcode,gender,amount \
    --band age=20 --band postcode=2 --k 10 --by age,postcode,gender
```
- **`--only`:** these columns and no others. **The strongest of all: what is not in the copy cannot tell anything.** Only you know which columns are needed, so it is not done by itself. A column that somebody adds to the table later stays out. The others are read, not written: the check still knows the names in them.
- **`--band`:** coarser values as words. `age=20` gives `20 to 39`, `postcode=2` gives `80…`, `birth_date=year` gives `year 1984`, `birth_date=10` gives `1980 to 1989`.
- **`--k 10 --by age,postcode,gender`:** your own number of persons and your own columns, instead of those found by themselves. Persons are counted, not rows; when no column tells the person, rows are counted and the command says so. It looks at these columns of one table only: another column can still tell who it is.
- **`--report sign.html`:** another place for the page. Keep it with the real data, never with the copy.

**With or without `--links`?** Only tables: leave it out, `copy` finds the keys itself and the tables still join. Ids or names inside JSON, paths or messages: use it. Without it such a text becomes filler words.

**`copy --links`: relations you know already survive, and each one is counted before and after**, for records of platforms such as query history and pipeline runs. Tried with example records only, not with real ones yet. Name the relations in a file, `links.json`:
```json
{"groups": {"query id": ["queries.QUERY_ID", "steps.query_id"], "pipeline": ["runs.pipeline", "steps.pipeline"]},
 "inside": ["queries.QUERY_TAG", "steps.path"],
 "keep":   ["steps.status", "steps.duration_ms"],
 "words":  ["adf", "succeeded", "snowsql"]}
```
```
$ python -m profiler copy records/ -o copy/ --links links.json
```
`steps.query_id` is the column `query_id` of `steps.parquet`: the table is the name of the file without its ending.
- **groups:** a value gets one new value in all these columns, whatever their types, and in the texts of `inside`. Names change word by word: `orders_load` and `orders` still share a word. `ordersLoad` and `ORDERSLOAD` stay a pair, and so do an id in capitals and in small letters.
- **inside:** text columns that hold such values among other words: tags, SQL, paths, URLs, messages, JSON. `M%C3%BCller` and `M\u00fcller` count as `Müller`. A free text that no list names becomes invented words, and its links are gone; the command names these columns.
- **keep, words:** what belongs to the systems. In the columns of `inside`, names of columns stay by themselves, and SQL words stay in statements, where they are keywords. In quotes and comments they are values, so `'GRANT'` changes. Outside of statements only small words such as `from`, `date` or `table` stay. A word that is part of a name changes everywhere: with a user `MAX`, the `MAX` in a statement changes too. For this the column of the names has to be in a group or have a name such as `user_name`, `operator` or `created_by`. Every other word there becomes invented, keys of JSON too.
- **Numbers:** exact in number columns, except ids. In texts, digits get new ones; in JSON, numbers of up to four digits stay and longer ones get new digits, unless the column is in `keep`.
- **All times move by the same number of weeks,** also times in number columns, and inside such texts the dates written as `2026-10-01`, `20261001`, `01.10.2026` or `year=2026/month=10/day=01`. Other forms there, such as `03/02/2026`, `2026-03` or seconds since 1970, get other digits and no longer fit: the command names the columns. Birth dates move by a number of their own.
- **The command counts the matches before and after,** between the columns of a group and from a group into each text of `inside`, and ends with 3 when one is lost. Of more than 200,000 texts it counts a part.
- **Weaker than a copy without it:** one known real time gives all of them, and a frequent name can be guessed by its share. A word in `words` is not looked for by the check. Real values in a column of `keep`, such as a row number, are named in the label as kept on your word and are no finding; names, mails and other personal values there still are. The label says all of this.
- MAP and STRUCT columns become JSON texts. Tables and columns keep their names.
- **`--hide` empties the column only.** The same number inside a JSON text or a message stays: leave such a text out when the number is secret.
- `check copy/ --copy --source records/ --links links.json` compares values and links again, with the same exit codes.

## What the label says
Every output carries a label: on the screen, in the profile, and in `LABEL.txt` beside rows. It comes from a check of the finished output, never from the flag.

| Label | Means |
|---|---|
| **NOT ANONYMISED** | made without `--anonymize`: real values can be inside. Do not pass it on |
| **ANONYMISED AND CHECKED** | compared with the real tables, and no real value was found again beyond chance |
| **ANONYMISED, BUT THE CHECK FOUND SOMETHING** | names the columns and how many values, never a value. Do not pass it on |
| **ANONYMISED, BUT SOME COLUMNS NEED A DECISION** | a copy keeps numbers that can be amounts or numbers of persons, or times since 1970. Make it again with `--hide`, `--keep` or `--link orders.buyer=customers.id`. Exit code 4 |
| **NOT PROVEN** | not compared with the real tables, or a profile that was changed afterwards |

`make` alone does not see the real tables, so rows from an anonymised profile are NOT PROVEN until they are compared:
```
$ python -m profiler make shop/profile.json -o more/ --times 2
NOT PROVEN: checked without the source. …
$ python -m profiler check more/ --source data/ --profile shop.profile.json
ANONYMISED AND CHECKED: no real value found again. …
```
`--profile` with the open profile saves measuring the real tables again. Without it the check takes longer.

## What the check can miss
**Read the closed profile once before you hand it out** (`show`), and close a column with `--hide` when in doubt. This is not formal differential privacy, and no promise about the law. The check does not see:
- **What somebody knows already:** a fixed fee, a rare event or the day of one big order can still point to a customer.
- **An unusual surname in a neutral column** of the profile, also inside a longer value such as the name of a contract.
- **Names inside rows** that have fewer than 4 letters, that are also a word of a value that may be shown, that are frequent values themselves, or that the real tables mostly write in lower case in free text.
- **A single hit that chance explains as well.**
- **A wrong source.** The label says which tables it was compared with and about how many rows they have: look whether these are the right ones.
- **A file that is exchanged later,** until you run `check` again: `LABEL.txt` holds the checksums of the files it was written for. Keep it with them: rows without it are NOT PROVEN, because they could be a copy.
- **In a copy:** account numbers of 4 or 5 digits in a column called amount, and times of the day. The label names the columns. With `--links`, a name that is also an SQL word, stands in a statement outside of quotes and comments, and is in no column of names.

## Use the profile
**`ask`: short answers, for people and agents**
```
$ python -m profiler ask shop/profile.json "rules orders sum"
6 rules of orders of the sort sum, strongest first
[orders] discount = goods_total * discount_rate (up to 0.0051 apart)  (100 % of 30,000 rows)
[orders] total = goods_total + shipping_fee + tax - discount (up to 0.0051 apart)  (100 % of 30,000 rows)
[orders] tax = goods_total * tax_rate + shipping_fee * tax_rate - discount * tax_rate (up to 0.0051 apart)  (100 % of 30,000 rows)
[orders, order_lines] orders.goods_total is the sum of order_lines.line_total over its rows  (100 % of 30,000 rows)
…
```
**`show`: a page to read. `agent`: a folder for an AI agent, only from ANONYMISED AND CHECKED**
```
$ python -m profiler show shop/profile.json -o shop.html
shop.html: open it in a browser. ANONYMISED AND CHECKED.
$ python -m profiler agent shop/profile.json -o for-agent/
for-agent/: profile.json, README.md, schema.sql. The agent begins with README.md.
```
**`check --made`: how alike made rows and real tables are.** It ends with exit code 3 when a column, rule or join is clearly different, as here:
```
$ python -m profiler check data/ --made shop/made -o check.html
No real value or row found again. Alike: differs, 42 of 763 comparisons differ.
  differs: payments: sorted by payment_id, paid_at never goes back (real 100 %, made 50 %)
…
```
**Close an open profile later, without the tables.** It stays NOT PROVEN until `check` compares it:
```
$ python -m profiler profile shop.profile.json --anonymize -o closed.profile.json
closed.profile.json: closed from shop.profile.json, the real tables were not read again.
```

## How good it is
Measured on example data. **Trust the profile more than the made rows.**

| | Shop | Clinics |
|---|---|---|
| Rules an agent wrote from the closed profile alone that were true on the real tables | 73 of 76 | 66 of 77 |
| Planted facts that hold in made rows | 94 of 97 | 27 of 73 |
| Planted facts that hold in the copy | 87 of 97 | 62 of 73 |

The program was built with the shop in view. The clinics were new to it for the first row; the other two were measured after repairs that were tried on them.

## Good to know
- CSV files without a line of names: `--no-header`.
- `--format csv` and `json` carry no types; `parquet` and `duckdb` keep them.
- A wide table takes time: 100 columns and 5,000 rows took 77 seconds on a busy computer.

## Contact
Darshan Singh, [Crosshire](https://crosshire.ch) · darshansingh@crosshire.ch

## Licence
[MIT](LICENSE-MIT) or [Apache 2.0](LICENSE-APACHE), as you like.
