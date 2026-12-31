"""The label of every output. It comes from a check of the finished file or rows, never from the flag they were made with."""
import hashlib
import json
import re
from datetime import date
from pathlib import Path

from .check import clock_columns, coded_by_shape, leaks, moved_numbers, undecided
from .facts import number
from .given import WEAK, explained, ids_again
from .kinds import FIRST, LAST, NAME, THINGS, looks_personal, words
from .safety import _place, _walk, check_against, two
from .sources import how_read, quote, table_files

OPEN, CHECKED, FOUND, UNPROVEN = "NOT ANONYMISED", "ANONYMISED AND CHECKED", "ANONYMISED, BUT THE CHECK FOUND SOMETHING", "NOT PROVEN"
UNDECIDED = "ANONYMISED, BUT SOME COLUMNS NEED A DECISION"
UNKNOWN = "rows of unknown origin"
MONTHS = set("january february march april may june july august september october november december januar februar märz mai juni juli oktober dezember jan".split())
BLIND = {"profile": "Names of tables and columns were looked through for usual names of persons. Not seen: unusual surnames there or in a neutral column, also inside a longer value (read through the columns listed in shows_values_of), and what somebody knows already, such as a fixed fee or a rare event.",
         "made rows": "Names of tables and columns were looked through for usual names of persons. Not seen: an unusual surname there; a surname that is also a word of a value that may be shown, or that the source shows as a frequent value itself; words of fewer than 4 letters inside a text; names that the source mostly writes in lower case in a free text; a single value or row that chance would explain as well; amounts that stand out.",
         "copy": "Not seen: a surname that is also a word of a value that may be shown, or that the source shows as a frequent value itself; words of fewer than 4 letters inside a text; names that the source mostly writes in lower case in a free text; a single value that chance would explain as well; an unusual surname in the name of a table or column. Kept on purpose: amounts (of persons who stand out only with a secret factor), numbers and frequent categories. A row can be recognised by them, and by law such data usually stays personal data."}
MAIL = re.compile(r"[^@\s]+@(?!example\.(?:com|org|net)\b)[^@\s]+\.\w{2,}", re.I)
BANK = re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){3,7}(?: ?[A-Z0-9]{1,3})?\b")


def digest(profile):
    return hashlib.sha256(json.dumps({k: v for k, v in profile.items() if k != "label"}, sort_keys=True, ensure_ascii=False, default=lambda v: v.isoformat() if hasattr(v, "isoformat") else float(v)).encode()).hexdigest()


def compared_with(rows):
    """The day and the tables that an output was compared with. The numbers of rows are rounded: the label leaves with the output."""
    said = [f"{t} about {number(two(n))} rows" for t, n in list(rows.items())[:12]]
    return f" Compared on {date.today().isoformat()} with: {', '.join(said)}" + (f" and {len(rows) - 12} more tables" if len(rows) > 12 else "") + "."


def part_read(profile):
    """A sentence for the label when only a random part of the tables was read from a database."""
    parts = [x for x in (profile or {}).get("reading") or [] if x["sample"]]
    said = [f"{x['table']} about {number(two(x['read']))} of {number(two(x['there']))} rows" + (f", those that belong to the drawn rows of {' and '.join(x['with'])}" if x["with"] else "") for x in parts]
    asked = [x["table"] for x in (profile or {}).get("reading") or [] if x.get("query")]
    return (f" Only a random part was read and compared: {'; '.join(said)}." if said else "") + (f" Only the rows of a query were read and compared: {', '.join(asked)}." if asked else "")


def not_whole(con, label, profile=None):
    """An output that was made earlier is only proven against all rows, or against the same sample that its profile was made from."""
    before = {x["table"]: (x["there"], x["read"]) for x in (profile or {}).get("reading") or [] if x["sample"]}
    part = [t for t, x in how_read(con).items() if x.get("query") or x["sample"] and before.get(t) not in ((x["there"], x["read"]), (two(x["there"]), two(x["read"])))]
    if label["state"] in (CHECKED, UNDECIDED) and part:
        return make_label(UNPROVEN, label["what"], compared=f"Nothing real was found, but only a part of the real rows was read: {', '.join(part[:12])}. Check it without --limit and --query.")
    return label


def make_label(state, what, found=(), compared=""):
    places = f"{sum(f['values'] for f in found)} values in {len(found)} places. "
    text = {OPEN: "real values inside. Do not pass it on." + (f" The check found {places}{compared}" if found else ""),
            CHECKED: f"no real value found again. {compared} {BLIND.get(what, '')}".strip(),
            FOUND: f"do not pass it on. {places}{compared}".strip(),
            UNDECIDED: f"do not pass it on before. Real numbers stay in {len(found)} column{'s' * (len(found) != 1)} that can hold numbers of persons or accounts, or times. Make the copy again with --hide COLUMN, with --keep COLUMN when they are no such numbers, "
                       f"or with --link table.column=table.key when they are the keys of a table. {compared}".strip(),
            UNPROVEN: f"checked without the source. {compared}".strip()}[state]
    return {"state": state, "what": what, "text": text, "found": list(found)}


def lines(label):
    """The label in words: never a value, only where and how many."""
    most = len(label["found"]) if label["state"] == UNDECIDED else 20
    return [f"{label['state']}: {label['text']}"] + [f"  {f['where']}: {f['values']} {f['text']}" for f in label["found"][:most]] + ([f"  and {len(label['found']) - most} more places"] if len(label["found"]) > most else [])


# --- a profile ---

def label_profile(profile, con=None, views=None):
    """With con and views the finished profile is compared with the real tables."""
    if not profile["anonymized"]:
        return make_label(OPEN, "profile")
    profile = {k: v for k, v in profile.items() if k != "label"}
    heads = headings({t: list(i["columns"]) for t, i in profile["tables"].items()})
    if views is None:
        found = count_places(_place(p) for p, v in _walk(profile) if isinstance(v, str) and p[0] == "tables" and "values" in p and looks_personal(v))
        found += heads
        return make_label(FOUND if found else UNPROVEN, "profile", found, "Only looked for mails, phones, bank numbers and usual names. Compare it where the real data is: python -m profiler check <profile> --source <tables>")
    if set(views) != set(profile["tables"]):
        return make_label(UNPROVEN, "profile", compared="The source does not hold the same tables as the profile.")
    found = count_places([h["where"] for h in check_against(con, views, profile)] + [_place(p) for p in personal_values(con, views, profile)]) + heads
    return make_label(FOUND if found else CHECKED, "profile", found, "Compared with the real tables: every text in the file with all names, mails, phones, bank numbers and rare values, and every end, peak and rare number." + compared_with({t: i["rows"] for t, i in profile["tables"].items()}) + part_read(profile))


def personal_values(con, views, profile):
    """Places of the closed profile that hold a value of a personal column, also one that stands in many rows."""
    leaves = [(i, p, v) for i, (p, v) in enumerate(_walk(profile)) if isinstance(v, str) and p[-1] not in ("kind", "type", "why")]
    con.execute("CREATE OR REPLACE TEMP TABLE label_texts (i INTEGER, listed BOOLEAN, v VARCHAR)")
    con.executemany("INSERT INTO label_texts VALUES (?, ?, lower(trim(?)))", [(i, "values" in p, v) for i, p, v in leaves] or [(-1, False, "")])
    hits = set()
    for t, table in profile["tables"].items():
        for c, x in table["columns"].items():
            if x["kind"] in ("person", "mail", "phone", "iban") and x["type"].startswith("VARCHAR"):
                real = f"SELECT lower(trim({quote(c)})) AS v, count(*) AS k FROM {views[t]} WHERE trim({quote(c)}) <> '' GROUP BY 1"
                hits |= {i for i, in con.execute(f"""WITH r AS MATERIALIZED ({real}) SELECT i FROM label_texts SEMI JOIN r USING (v) WHERE listed
                    UNION SELECT i FROM label_texts l JOIN (FROM r WHERE k >= ? AND length(v) >= 6 AND regexp_matches(v, '[ @]')) r ON contains(l.v, r.v)""", [profile["least"]]).fetchall()}
    con.execute("DROP TABLE label_texts")
    return [p for i, p, _ in leaves if i in hits]


def person_in(heading):
    """umsatz_anna_weber, AnnaWeber, "Akte Anna Weber": a usual first name beside a usual surname."""
    w = words(heading)
    return looks_personal(heading) or any(a in FIRST and b in LAST or a in LAST and b in FIRST for a, b in zip(w, w[1:]))


def headings(tables):
    """Names of tables and columns that look like a person: one column for each seller. {table: [columns]} -> places, never the name."""
    out = []
    for i, (t, columns) in enumerate(tables.items(), 1):
        if person_in(t):
            out.append({"where": f"name of table {i}", "values": 1, "text": "looks like a person or a number of one. Give the table another name"})
        single = {n: found for n, c in enumerate(columns, 1) if (found := set(words(c)) & (FIRST | LAST) - MONTHS - THINGS)}
        some = sorted({n for n, c in enumerate(columns, 1) if person_in(c)} | set(single if len(set().union(*single.values())) >= 3 else []))
        if some:
            out.append({"where": f"table {i}, names of the columns {', '.join(map(str, some[:20]))}" + " and more" * (len(some) > 20), "values": len(some), "text": "look like persons or numbers of them. Turn the columns into rows (UNPIVOT), or give them other names"})
    return out


def count_places(places):
    counts = {}
    for p in places:
        counts[p] = counts.get(p, 0) + 1
    return [{"where": p, "values": n, "text": "real or personal"} for p, n in counts.items()]


def stamp(profile, con=None, views=None):
    """Puts the label into the profile, with the digest of what was checked: a file changed by hand loses it."""
    profile.pop("label", None)
    profile["label"] = label_profile(profile, con, views) | {"digest": digest(profile)}
    return profile["label"]


def label_of(profile):
    """The label that a profile carries, if it still belongs to this content."""
    label = profile.get("label")
    if not profile["anonymized"]:
        return make_label(OPEN, "profile")
    if not label or label.get("digest") != digest(profile):
        return make_label(UNPROVEN, "profile", compared="It was never compared with the source, or it was changed afterwards.")
    return label


# --- rows ---

def label_rows(con, made, what, real=None, profile=None, keep=(), given=None, without=frozenset()):
    """made, real: {table: view}. profile: the open one of the real tables. keep: number columns that somebody decided to leave.
    given: the links of given.read_links that the copy was made with."""
    heads = headings({t: [c for c, *_ in con.execute(f"DESCRIBE SELECT * FROM {v}").fetchall()] for t, v in made.items()})
    if real is None:
        found = suspicious(con, made) + heads
        return make_label(FOUND if found else UNPROVEN, what, found, "Only looked for mails, phones, bank numbers and usual names. Compare it where the real data is: add --source <tables>")
    again = [s for s in leaks(con, real, made, profile, what == "copy", (given or {}).get("words", ()), without) if not s["passed"]]
    fine = [s for s in again if given and len(s["columns"]) == 1 and s["table"] in real and s["what"] in ("key", "same values", "rare values") and explained(con, real[s["table"]], made[s["table"]], s["columns"][0], given["words" if (s["table"], s["columns"][0]) in given["inside"] else "said"])]
    # what the file keeps is no finding, unless it looks like a person: names, mails and words of hidden values still count
    kept = [s for s in again if given and s["what"] in ("key", "same values", "rare values") and len(s["columns"]) == 1 and (s["table"], s["columns"][0]) in given["keep"]]
    found = [{"where": s["table"] + "." * bool(s["columns"]) + " and ".join(s["columns"]), "values": s["found"], "text": f"found again ({s['what']})"} for s in again if s not in fine + kept] + heads
    found += ids_again(con, real, made, given) if given else []
    open_ = undecided(con, real, made, profile, keep) if what == "copy" else []
    if without:                                               # what follows names columns of the copy
        profile = profile | {"tables": {t: i | {"columns": {c: x for c, x in i["columns"].items() if (t, c) not in without}} for t, i in profile["tables"].items()}}
    times = {f"{t}.{c}" for t, c in moved_numbers(con, real, profile)} if what == "copy" else set()
    numbers = [f"{t}.{c}" for t, i in profile["tables"].items() for c, x in i["columns"].items() if x["kind"] in ("number", "amount", "count")] if what == "copy" else []
    asked, kept_names = {x["where"] for x in open_}, {k.lower() for k in keep}
    numbers = [c for c in numbers if c not in times or c in asked]
    stay = f" Real numbers stay in: {', '.join(numbers)}." if numbers else ""
    if gives := sorted(c for c in times if {c.lower(), c.split(".", 1)[1].lower()} & kept_names):
        stay += f" Kept, and times since 1970: {', '.join(gives)}. One of them gives away how far all other times moved."
    if clocks := clock_columns(con, real, profile) if what == "copy" else []:
        stay += f" Real times of the day stay in: {', '.join(clocks)}. Who has the real log finds the persons by them, --hide closes a column."
    if coded := [c for c in coded_by_shape(profile) if c not in times] if what == "copy" else []:
        stay += f" Replaced by codes because of their shape, not of their name: {', '.join(coded)}. --keep leaves a column that is a price or a measure."
    if without:
        stay += f" Left out on purpose: {len(without)} columns."
    if given:
        stay += (f" Made with given links: one row for each real row, all times moved by one number of weeks, birth dates by another, numbers in number columns exact, without a factor. {WEAK} Not looked for: SQL words in the code of statements, and names of columns, that are no part of a name"
                 f" and {len(given['said'])} words that the file calls words of the systems. Kept as they are: {', '.join('.'.join(x) for x in given['keep']) or 'no columns'}."
                 + (f" Kept on your word, with real values that the check would name: {', '.join(s['table'] + '.' + s['columns'][0] + ' (' + str(s['found']) + ')' for s in kept)}." if kept else "")
                 + (f" Real values made only of such words, or of a time that a weekly plan repeats, stay in: {', '.join(sorted({s['table'] + '.' + s['columns'][0] for s in fine}))}." if fine else ""))
    if what == UNKNOWN and not found:
        return make_label(UNPROVEN, what, compared="Nothing real was found, but no label says how these rows were made, or it belongs to other files. In a copy each row belongs to a real person, and it can look the same. "
                          "Make the rows again, or keep LABEL.txt with its files." + compared_with({t: con.execute(f"SELECT count(*) FROM {v}").fetchone()[0] for t, v in real.items()}))
    label = make_label(FOUND if found else UNDECIDED if open_ else CHECKED, what, found + open_, "Compared with the real tables: names, mails, phones, bank numbers, birth dates, free text and rare values one by one, and their single words in every text"
                      + (", keys, and every other column for values that stayed." if what == "copy" else ", and whole rows.") + " Hits that chance explains do not count." + compared_with({t: con.execute(f"SELECT count(*) FROM {v}").fetchone()[0] for t, v in real.items()}) + part_read(profile) + stay)
    if given:                                                 # nobody gets a factor there
        label["text"] = label["text"].replace("amounts (of persons who stand out only with a secret factor)", "amounts")
        if kept:
            label["text"] = label["text"].replace("no real value found again.", "no real value found again, except in columns kept on your word.")
    return label


def suspect(text):
    """A mail, a bank number with right check digits, or a usual first name in a full name. What this program invents is none of these."""
    bank = BANK.search(text)
    digits = re.sub(r"\s", "", bank[0]) if bank else ""
    return bool(MAIL.search(text) or digits and digits[2:4] not in ("00", "01", "99") and int("".join(str(int(x, 36)) for x in digits[4:] + digits[:4])) % 97 == 1 or NAME.fullmatch(text.strip()) and looks_personal(text))


def suspicious(con, made):
    """Texts that look like a real person, column by column."""
    out = []
    for t, view in made.items():
        for c, type_, *_ in con.execute(f"DESCRIBE SELECT * FROM {view}").fetchall():
            if type_ != "VARCHAR":
                continue
            values = con.execute(f"SELECT DISTINCT {quote(c)} FROM {view} WHERE length({quote(c)}) BETWEEN 5 AND 200 LIMIT 200000").fetchall()
            n = sum(suspect(v) for v, in values)
            if n:
                out.append({"where": f"{t}.{c}", "values": n, "text": "look like a real person"})
    return out


def beside(out):
    """Where the label of rows stands: in their folder, or beside a single file."""
    out = Path(out)
    return out.with_name(out.name + ".LABEL.txt") if out.is_file() or out.suffix == ".duckdb" else out / "LABEL.txt"


def write_beside(out, label):
    file = beside(out)
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text("\n".join([*lines(label), "", f"What: {label['what']}", *sums(out)]) + "\n", encoding="utf-8")


def sums(out):
    """A checksum for each file, so that an exchanged file does not keep the label of the old one."""
    files = [Path(out)] if Path(out).is_file() else table_files(out)
    out = []
    for f in files:
        with open(f, "rb") as x:
            out.append(f"sha256 {hashlib.file_digest(x, 'sha256').hexdigest()} {f.name}")
    return out


def exchanged(out):
    """Are the files others than when the label was written?"""
    file = beside(out)
    said = [x for x in file.read_text(encoding="utf-8").splitlines() if x.startswith("sha256 ")] if file.is_file() else []
    return bool(said) and said != sums(out)


def label_texts(out):
    """The label beside an output, and for a single file also the one of its folder."""
    files = {beside(out)} | ({Path(out).parent / "LABEL.txt"} if Path(out).is_file() else set())
    return [f.read_text(encoding="utf-8") for f in files if f.is_file()]


def is_open(out):
    """Rows from an open profile stay NOT ANONYMISED, whatever a later check finds."""
    return any(text.startswith(OPEN + ":") for text in label_texts(out))


def what_is(out):
    """'copy' or 'made rows', as the label beside them says. Made rows only when it was written for these very files."""
    texts = [text.splitlines() for text in label_texts(out)]
    if any("What: copy" in lines for lines in texts):
        return "copy"
    mine = sums(out)
    return "made rows" if mine and any("What: made rows" in lines and set(mine) <= set(lines) for lines in texts) else UNKNOWN
