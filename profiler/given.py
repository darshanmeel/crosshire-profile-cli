"""Links that are given (copy --links links.json): a value of a linked column becomes the same new value everywhere, also inside other texts.

There is no list of old and new values. Every text of these columns is cut into words, ids and dates, and each piece alone decides
its new form. So 01c8-23bb is the same in a key, in a tag, in a list and in a path, and orders_load and orders share a word.
Different pieces get different new ones: ids and numbers change place with others of the same length and signs, words get a
name that no other word has.
"""
import datetime
import hashlib
import json
import math
import re
import unicodedata
from collections import defaultdict
from pathlib import Path
from urllib.parse import unquote_to_bytes

import numpy as np
from duckdb.sqltypes import VARCHAR

from profiler.kinds import by_name, words as words_of
from profiler.sources import literal, quote

WEAK = ("Whoever knows one real time has all of them, and a word or an id is the same everywhere, so a frequent name can be guessed by its share.")
ROWS = 200_000           # above this many rows, links into texts are counted in a part of them
PARTS = ("groups", "inside", "keep", "words")
SQL = set("""select from where and or not in is null as on join inner left right full outer cross lateral natural using group by order having limit offset union all intersect except distinct
case when then else end between like ilike exists any some with recursive over partition rows range unbounded preceding following current row asc desc nulls first last qualify window
insert into values update set delete merge matched truncate copy put get call execute immediate begin start transaction commit rollback create replace alter drop add column table view
materialized temporary temp transient schema database warehouse stage stream task pipe procedure function returns language if use show describe explain grant revoke to role user owner primary
foreign key references default constraint unique check cast convert try_cast coalesce nvl count sum avg min max row_number rank dense_rank lag lead date time timestamp timestamp_ntz timestamp_ltz
timestamp_tz interval year month day hour minute second current_date current_timestamp varchar char string text number numeric decimal int integer bigint smallint tinyint float double real
boolean binary variant object array map struct true false""".split())
IN_TEXTS = set("""and or not in is as on by from to with for of any all at end start begin date time timestamp year month hour minute second table schema database warehouse function column columns user
null true false""".split())          # outside a statement only these stay: MAX, GRANT and ROW are names there
CLOCK = r"([0-2]\d[0-5]\d[0-5]\d)?"
HEX, LETTERS, DIGITS = set("0123456789abcdef"), "abcdefghijklmnopqrstuvwxyz", "0123456789"
PIECE = re.compile(r"""(?P<uuid>(?<![0-9a-fA-F])[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}(?![0-9a-fA-F]))
    |(?P<date>(?<!\d)\d{4}(?P<sign>[-/._])\d\d(?P=sign)\d\d(?!\d))(?P<time>(?:(?:[T ]\d\d:\d\d(?::\d\d(?:[.,]\d+)?)?|T\d\d-?\d\d(?:-?\d\d)?)(?:Z(?!\w)|[+-]\d\d:?\d\d(?!\d))?)?)
    |(?P<parted>(?<![^\W_])(?P<year>(?i:year|y)=)(?P<y>\d{4})(?P<month>(?P<slash>[/\\&,;])\s?(?i:month|m)=)(?P<m>\d\d?)(?P<last>(?P=slash)\s?(?i:day|d)=)(?P<d>\d\d?)(?!\d))
    |(?P<dotted>(?<![^\W_])(?<!\.)\d\d?\.\d\d?\.\d{4}(?![^\W_]|\.\d))
    |(?P<day>(?<![^\W_])\d{8})(?P<clock>(?:T\d{6}|[0-2]\d[0-5]\d[0-5]\d)?Z?)(?![^\W_])
    |(?P<hash>(?<![^\W_])[0-9a-fA-F]{8,}(?:-[0-9a-fA-F]{4,12})+(?![^\W_]))
    |(?P<hour>(?<![\w:])\d\d:\d\d(?::\d\d(?:[.,]\d+)?)?(?![\w:]))
    |(?P<word>(?:[^\W_]|[\u0300-\u036f\u0900-\u0903\u093a-\u094f])+)""", re.X)
NAMES = set("""name user login owner author person customer client company city mail email operator rep reps requester requestor submitter initiator creator actor invoker caller grantee grantor
principal member account analyst developer engineer steward signer runner editor who""".split())
ENCODED = re.compile(r"(%(?:0[9AaDd]|2[0-9A-Fa-f]|3[A-Fa-f]|40|5[B-Fb-f]|60|7[B-Eb-e]))")               # signs in a URL: %2F. Letters such as %C3%B6 are no signs
SIGNS = re.compile(ENCODED.pattern[:-1] + r"""|\\(?:[nrtbfv"'/\\]|u00(?:0[9AaDd]|2[0-9A-Fa-f])))""")          # and a written \n
IN_PATH = re.compile(ENCODED.pattern[:-1] + r"|(?<![^\W_])[A-Za-z]:(?=\\))")                                # there the letter of the drive stays
PATH = re.compile(r"(?<![^\W_])[A-Za-z]:\\|^\\\\")
# A statement, and in it all that is no keyword by its place: comments, texts, names in quotes. Behind \' nobody can tell where a text ends, so all of the rest counts as text.
STATEMENT = re.compile(r"""(?:\s|\(|;|--[^\n]*(?:\n|$)|/\*(?:[^*]|\*(?!/))*\*/)*(?:explain\s+)?(?:select\b|with\s+(?:recursive\s+)?[^\s(]+\s*(?:\([^)]*\)\s*)?as\s*(?:(?:not\s+)?materialized\s*)?\(
    |(?:insert|merge|copy)\s+(?:into|overwrite)\b|update\s.{1,300}?\sset\s|delete\s+from\b|truncate\s+table\b|call\s+[^\s(]+\s*\(|(?:grant|revoke)\s.{1,2000}?\s(?:to|from|on)\s|set\s+\S+\s*=
    |(?:create|alter|drop|undrop|show|describe|desc|comment|use|execute)\s+(?:(?:or|replace|temp|temporary|transient|secure|external|materialized|dynamic|if|not|exists|on|terse|primary|global|local)\s+)*
     (?:table|view|schema|database|warehouse|stage|stream|task|pipe|procedure|function|role|user|session|column|object|key|index|sequence|grant|parameter|account|integration|policy|tag|catalog|immediate)(?:s|es)?\b
    |(?:begin|declare)\b(?=.*;)|(?:begin|commit|rollback)(?:\s+(?:work|transaction))?\s*$)""", re.I | re.S | re.X)
QUOTED = re.compile(r"""(?P<comment>--[^\n]*|(?<!:)//[^\n]*|/\*.*?(?:\*/|$))|(?P<value>'(?:[^'\\]|\\[^']|''|\\'.*)*(?:'|\\?$))|(?<!\w)\$(?P<mark>\w*)\$(?P<body>.*?)(?:\$(?P=mark)\$|$)|(?P<name>"(?:[^"]|"")*(?:"|$)|`[^`]*(?:`|$))""", re.S)
LETTERS_AS = re.compile(r"(?:%[89A-Fa-f][0-9A-Fa-f])+|\\+u[0-9a-fA-F]{4}")                  # M%C3%BCller and M\u00fcller
IN_JSON = re.compile(r'(?P<text>"(?:[^"\\]|\\.)*")(?P<key>\s*:)?|(?P<number>-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)')


class LinksError(Exception):
    """The message is safe to print: names of columns, no value."""


def read_links(con, views, path):
    """The file, with the names as the tables write them: {groups: {name: [(table, column)]}, inside: [...], keep: [...], words: {...}}"""
    try:
        file = json.loads(Path(path).read_text(encoding="utf-8"))
    except ValueError:
        raise LinksError(f"--links {path}: this is no JSON.") from None
    if not isinstance(file, dict) or not isinstance(file.get("groups"), dict) or set(file) - set(PARTS):
        raise LinksError(f'--links {path}: write {{"groups": {{"query_id": ["table.COLUMN", …]}}, "inside": […], "keep": […], "words": […]}}. Only groups is needed.')
    lists = [*file["groups"].values(), *(file.get(k) or [] for k in PARTS[1:])]
    if not all(isinstance(x, list) and all(isinstance(y, str) for y in x) for x in lists):
        raise LinksError(f"--links {path}: groups, inside, keep and words hold lists of texts.")
    known = {f"{t}.{c}".lower(): (t, c, type_) for t, v in views.items() for c, type_, *_ in con.execute(f"DESCRIBE SELECT * FROM {v}").fetchall()}

    def columns(names):
        if wrong := [n for n in names if n.lower() not in known]:
            raise LinksError(f"--links: there is no column {wrong[0]}. Write table.column.")
        return list(dict.fromkeys(known[n.lower()][:2] for n in names))

    out = {"groups": {g: columns(names) for g, names in file["groups"].items()}, "inside": columns(file.get("inside") or []), "keep": columns(file.get("keep") or [])}
    linked = [x for some in out["groups"].values() for x in some] + out["inside"]
    if twice := [x for x in linked if x in out["keep"]]:
        raise LinksError(f"--links: {'.'.join(twice[0])} stands in keep and in another list.")
    for t, c in linked:
        if (t, c) not in out["inside"] and re.match(r"STRUCT|MAP|UNION|JSON", known[f"{t}.{c}".lower()][2].upper()):
            raise LinksError(f"--links: {t}.{c} holds more than one value. Put it into inside.")
        if re.match(r"DATE|TIME|BOOL|BLOB|BIT|INTERVAL", type_ := known[f"{t}.{c}".lower()][2].upper()) and not type_.endswith("]"):
            raise LinksError(f"--links: {t}.{c} is {type_}. Times need no link: all of them move by the same number of weeks.")
    out["said"] = {w for text in file.get("words") or [] for w in re.findall(r"[^\W_]+", text.lower()) if not w.isdecimal()}
    out["names"] = {c.lower() for _, c, _ in known.values()}
    heads = {p.lower() for c in {c for _, c, _ in known.values()} for w in re.findall(r"[^\W_]+", c) for p in (w, *pieces(w))}
    named = _words_of_names(con, views, known.values(), out)
    parts = {p.lower() for w in named for p in (w, *pieces(w))}
    out["words"], out["in_texts"] = (out["said"] | ((some | heads) - parts) for some in (SQL, IN_TEXTS))
    out["cuts"] = {w.lower(): [len(p) for p in pieces(w)] for w in sorted(named, key=lambda w: (len(pieces(w)) > 1, w))}          # VOSTRUPLOAD alone: then vostrupLoad is not cut either
    return out


def _words_of_names(con, views, columns, file):
    """Words that stand in a value of a group, or in another column of names: a user MAX or a pipeline daily_limit. They are no SQL then, in no
    text, or the name would stay real, and would not be found again inside a statement."""
    groups, found = {x for some in file["groups"].values() for x in some}, set()
    for t, c, type_ in columns:
        if (t, c) in groups or type_.upper().startswith("VARCHAR") and (t, c) not in file["inside"] + file["keep"] and _names_somebody(c):
            found |= {w for w, in con.execute(f"SELECT DISTINCT w FROM (SELECT unnest(regexp_extract_all(v, '[\\p{{L}}\\p{{N}}]+')) AS w FROM ({values(con, views[t], c, 'trim(')})) WHERE NOT regexp_full_match(w, '[0-9a-fA-F]*[0-9][0-9a-fA-F]*')").fetchall()}
    return found


def _names_somebody(column):
    w = words_of(column)
    return bool(NAMES & set(w)) or len(w) > 1 and w[-1] == "by" or by_name(column) in ("person", "mail")


# --- one text ---

def pieces(word, cuts=None):
    """ordersLoad2 -> orders, Load, 2. cuts: a group holds ordersLoad, so ORDERSLOAD is cut there too."""
    out = []
    if lengths := (cuts or {}).get(word.lower()):
        for n in lengths:
            out, word = out + [word[:n]], word[n:]
        return out
    for run in re.findall(r"\d+|\D+", word):
        cuts = [0] + [i for i in range(1, len(run)) if run[i].isupper() and (run[i - 1].islower() or run[i - 1].isupper() and run[i + 1:i + 2].islower())] + [len(run)]
        out += [run[a:b] for a, b in zip(cuts, cuts[1:])]
    return out


def is_hex(x):
    """A piece of a hash such as 23bb or 01c8fffe, not a word with a number such as step2."""
    return (len(x) >= 8 or len(x) >= 4 and x[0] in DIGITS) and set(x) <= HEX and not x.isalpha() and not x.isdecimal()


def real_day(text):
    """The date of eight digits, when it can be one. In a longer number it is chance."""
    try:
        return datetime.date(int(text[:4]), int(text[4:6]), int(text[6:8])) if "1970" <= text[:4] < "2050" else None
    except ValueError:
        return None


def rewrite(job, text):
    """The new text. What has no code yet is written down in job["asked"], and the answer counts only when nothing was."""
    if is_json(text):
        return IN_JSON.sub(lambda m: _in_json(job, m), text)
    odd = bool(PATH.search(text))                             # C:\new is a path and no new line
    if job["free"] is not job["given"].get("in_texts") or not STATEMENT.match(text):
        return _plain(job, text, odd, job["free"])
    # a keyword is one by its place: 'GRANT' in quotes or in a comment is a value, whether a column holds it or not
    out, end, given = [], 0, job["given"]
    for m in QUOTED.finditer(text):
        out.append(_plain(job, text[end:m.start()], odd, given["words"]))
        if m["body"] is not None:
            out.append(f"${m['mark']}${rewrite(job, m['body'])}" + text[m.end("body"):m.end()])
        else:
            out.append(_plain(job, m[0], odd, given["said" if m["value"] else "in_texts"]))
        end = m.end()
    return "".join(out) + _plain(job, text[end:], odd, given["words"])


def _plain(job, text, odd, free):
    before, job["free"] = job["free"], free
    out = "".join(x if i % 2 else PIECE.sub(lambda m: _piece(job, m), x) for i, x in enumerate((IN_PATH if odd else SIGNS).split(decoded(text, odd))))
    job["free"] = before
    return out


def decoded(text, odd=False):
    """M%C3%BCller and M\\u00fcller as Müller. What is no letter stays as it is, and in C:\\u00fc nothing is a sign."""
    def one(m):
        if m[0][0] == "\\":
            new = m[0] if odd else chr(int(m[0][-4:], 16))
        else:
            new = unquote_to_bytes(m[0]).decode("utf-8", "replace")
        return new if all(ch.isalpha() or unicodedata.combining(ch) for ch in new) else m[0]
    return LETTERS_AS.sub(one, text)


def is_json(text):
    if text.lstrip()[:1] in ("[", "{"):
        try:
            json.loads(text)
        except (ValueError, RecursionError):
            return False
        return True
    return False


def _in_json(job, m):
    """A key stays when it is called like a column or all its words may stay. A number stays when it is short and no value of a group:
    a long one can belong to a person."""
    if m["number"]:
        whole = re.match(r"-?\d+", m[0])[0]
        return rewrite(job, whole) + m[0][len(whole):] if len(whole.lstrip("-")) >= 5 or _is_linked(job, m[0]) else m[0]
    old = json.loads(m["text"], strict=False)
    new = old if m["key"] and old.lower() in job["given"]["names"] else rewrite(job, old)
    if new == old:
        return m[0]
    return json.dumps(new, ensure_ascii=m["text"].isascii()) + (m["key"] or "")


def _is_linked(job, value):
    value = value.strip().lower()
    if value not in job["linked"]:
        job["asked"].add(("linked", value))
    return job["linked"].get(value)


def _piece(job, m):
    if m["uuid"] or m["hash"]:
        plain = m[0].replace("-", "").lower()
        cuts = [i for i, ch in enumerate(m[0]) if ch == "-"][::-1] if m["hash"] and not _is_linked(job, m[0]) else []
        if cut := next((i for i in cuts if _is_linked(job, m[0][:i])), 0):                 # 5640486d-0001: a known id and a number behind it
            return rewrite(job, m[0][:cut]) + "-" + _words(job, m[0][cut + 1:])
        if m["hash"] and (not is_hex(plain) or m[0] not in (m[0].lower(), m[0].upper())):
            return _words(job, m[0])
        signs = iter(_code(job, "hex", plain))                # with and without the lines between it is the same id
        new = "".join("-" if ch == "-" else next(signs) for ch in m[0])
        return new.upper() if m[0].isupper() else new
    if m["word"]:
        return _word(job, m["word"])
    return m["hour"] or _later(m, job["days"]) or _words(job, m[0])


def _later(m, days):
    """A piece that is a date, moved. None when it is none."""
    if m["date"]:
        new = _moved(m["date"], m["sign"], days)
        return new and new + m["time"]
    if m["day"]:
        new = real_day(m["day"]) and _moved(m["day"], "", days)
        return new and new + m["clock"]
    if m["dotted"] or m["parted"]:
        d, month, y = m["dotted"].split(".") if m["dotted"] else (m["d"], m["m"], m["y"])
        if new := "1970" <= y < "2050" and _moved(f"{y}-{month:0>2}-{d:0>2}", "-", days):
            y, new_month, new_d = new.split("-")
            month, d = (new.lstrip("0").zfill(len(old)) for new, old in ((new_month, month), (new_d, d)))
            return f"{d}.{month}.{y}" if m["dotted"] else m["year"] + y + m["month"] + month + m["last"] + d
    return None


def _words(job, text):
    return re.sub(r"[^\W_]+", lambda x: _word(job, x[0]), text)


def _moved(text, sign, days):
    try:
        day = datetime.date.fromisoformat(text.replace(sign, "-")) if sign else real_day(text)
    except ValueError:
        return None
    if day.isoformat() in ("0001-01-01", "1900-01-01", "1970-01-01", "9999-12-31"):         # stand-ins stay, as in the columns
        return text
    if not 1902 <= day.year < 2200:
        return None
    return (day + datetime.timedelta(days=days)).strftime(f"%Y{sign}%m{sign}%d")


def _word(job, word):
    low = word.lower()
    if low in job["free"] and not word.isdecimal():
        return word
    if word.isascii():
        if word.isdecimal():
            return _code(job, "digits", word)
        same = {low: str.lower, word.upper(): str.upper, low.capitalize(): str.capitalize}.get(word)         # the same id in every case; aZ3k and Az3k are two
        if same and is_hex(low):
            return same(_code(job, "hex", low))
        if len(re.findall(r"\d+|\D+", word)) > 4:             # aZ3kQ9x1: no word, a random key
            return same(_code(job, "shape", low)) if same else _code(job, "shape", word)
    return "".join(_code(job, "digits", p) if p.isascii() and p.isdecimal() else _name(job, p) for p in pieces(word, job["given"]["cuts"]))


def _name(job, piece):
    """The same new word in every spelling: ORDERS, Orders and orders."""
    low = piece.lower()
    if low in job["free"]:
        return piece
    new = job["names"].get(low) or _new_name(job, low)
    return new.upper() if piece.isupper() and len(piece) > 1 else new.lower() if piece.islower() else new


def _new_name(job, low):
    from profiler import fakes, kinds
    turn = 0
    while True:                                               # after three hits two names in one, or there would be room for 864,000 words only
        x = int.from_bytes(hashlib.blake2b(f"given word{'+' * turn}\0{low}".encode("utf-8", "surrogatepass"), key=job["secret"], digest_size=16).digest(), "little")
        new = fakes.coin(x % fakes.COINED) + (fakes.coin((x >> 64) % fakes.COINED).lower() if turn > 2 else "")
        if new.lower() not in job["names_taken"] and new.lower() not in kinds.FIRST and new.lower() not in job["given"]["words"] and not set(new.lower()) <= HEX:
            job["names_taken"].add(new.lower())
            job["names"][low] = new
            return new
        turn += 1


# --- ids and numbers ---

def _code(job, sort, text):
    if (sort, text) not in job["codes"]:
        job["asked"].add((sort, text))
    return job["codes"].get((sort, text), text)


def _class(sort, text):
    """What stays as it is: the length, the signs, and all that would make another sort of piece out of it."""
    if sort == "digits":
        n = len(text)                                         # a number still fits into INTEGER and BIGINT, and 7 does not become 07
        return n, text[0] == "0", n == 10 and int(text) >= 1 << 31 or n == 19 and int(text) >= 1 << 63, bool(n in (8, 14) and real_day(text) and re.fullmatch(CLOCK, text[8:]))
    if sort == "hex":
        return len(text), text.isalpha(), text.isdecimal(), text[0] in DIGITS
    return "".join("9" if ch in DIGITS else "a" if ch in LETTERS else "A" for ch in text), is_hex(text.lower()) and text in (text.lower(), text.upper())


def answer(job):
    """Gives a code to all that was asked for."""
    from profiler.anonymize import _split, scramble
    asked, job["asked"], groups = job["asked"], set(), defaultdict(list)
    if values := [v for sort, v in asked if sort == "linked"]:
        found = {v for v, in job["side"].execute("SELECT v FROM (SELECT unnest(?::VARCHAR[]) AS v) SEMI JOIN linked_ USING (v)", [values]).fetchall()}
        job["linked"] |= {v: v in found for v in values}
    for sort, text in asked:
        if sort != "linked":
            groups[sort, _class(sort, text)].append(text)
    for (sort, class_), texts in groups.items():
        signs = [DIGITS if sort == "digits" else DIGITS + "abcdef" if sort == "hex" else DIGITS if ch in DIGITS else LETTERS if ch in LETTERS else LETTERS.upper() for ch in texts[0]]
        if len(signs) > 64:                                   # no room to change places: a hash as long as the text
            for text in texts:
                job["codes"][sort, text] = _long(job, sort, class_, text, signs)
            continue
        base, now, todo = [len(s) for s in signs], list(texts), list(range(len(texts)))
        while todo:                                           # again until it is of the same class
            table = np.array([[s.index(ch) for s, ch in zip(signs, now[i])] for i in todo], np.uint64)
            limbs, sizes, spans, a = [], [], [], 0
            for size in _split(base):
                limb = np.zeros(len(todo), np.uint64)
                for j in range(a, a + size):
                    limb = limb * np.uint64(base[j]) + table[:, j]
                limbs.append(limb)
                sizes.append(int(np.prod(base[a:a + size])))
                spans.append(range(a, a + size))
                a += size
            for span, limb in zip(spans, scramble(job["secret"], f"given {sort}|{class_}", limbs, sizes)):
                for j in reversed(span):
                    table[:, j] = limb % np.uint64(base[j])
                    limb = limb // np.uint64(base[j])
            for i, row in zip(todo, table.tolist()):
                now[i] = "".join(s[k] for s, k in zip(signs, row))
            todo = [i for i in todo if _class(sort, now[i]) != class_]
        job["codes"] |= {(sort, old): new for old, new in zip(texts, now)}


def _long(job, sort, class_, text, signs):
    turn = 0
    while True:
        secret = hashlib.blake2b(f"given long {sort}{turn}\0{text}".encode(), key=job["secret"]).digest()
        new = "".join(s[b % len(s)] for s, b in zip(signs, np.frombuffer(hashlib.shake_256(secret).digest(8 * len(signs)), np.uint64).tolist()))
        if _class(sort, new) == class_:
            return new
        turn += 1


# --- columns ---

def begin(job, days):
    """days: how far all times move."""
    job |= {"days": days, "codes": {}, "names": {}, "names_taken": set(), "asked": set(), "linked": {}}
    job["side"].execute("CREATE OR REPLACE TEMP TABLE linked_ (v VARCHAR)")
    for columns in job["given"]["groups"].values():
        for t, c in columns:
            job["side"].execute(f"INSERT INTO linked_ SELECT DISTINCT v FROM ({values(job['side'], job['views'][t], c)}) WHERE v NOT IN (SELECT v FROM linked_)")


def values(con, view, column, how="lower(trim"):
    """SELECT of the values v of a column, written so that 17, 17.0 and '17' are the same. Lists give each entry."""
    q, type_ = quote(column), con.execute(f"DESCRIBE SELECT {quote(column)} FROM {view}").fetchone()[1].upper()
    x, type_ = (f"unnest({q})", type_[:-2]) if type_.endswith("[]") else (q, type_)
    return f"SELECT {how}(v){')' * how.count('(')} AS v FROM (SELECT {as_text('x', type_)} AS v FROM (SELECT {x} AS x FROM {view})) WHERE trim(v) <> ''"


def as_text(x, type_):
    type_ = type_.upper()
    if re.match(r"DECIMAL|DOUBLE|FLOAT|REAL", type_) and not type_.endswith("]"):
        return f"CASE WHEN {x} = trunc({x}) THEN coalesce(TRY_CAST({x} AS DECIMAL(38,0))::VARCHAR, {x}::VARCHAR) ELSE {x}::VARCHAR END"
    if type_.startswith("MAP") and not type_.endswith("]"):   # its keys are values: pairs
        return f"CASE WHEN {x} IS NOT NULL THEN to_json(list_transform(map_entries({x}), lambda e: [to_json(e.key), to_json(e.value)]))::VARCHAR END"
    if type_.endswith("]") or type_.startswith(("STRUCT", "UNION", "MAP")):
        return f"CASE WHEN {x} IS NOT NULL THEN to_json({x})::VARCHAR END"
    return f"{x}::VARCHAR"


def new_texts(job, texts, inside=True):
    """The first rounds only find out what needs a code. SQL words and names of columns stay only in the columns of `inside`."""
    job["free"] = job["given"]["in_texts" if inside else "said"]
    for memory in ("codes", "linked"):
        if len(job[memory]) > 2_000_000:                      # they come out the same again
            job[memory].clear()
    while True:
        out = [rewrite(job, text) for text in texts]
        if not job["asked"]:
            return out
        answer(job)


def matches(con, views, given):
    """{(group, column, column): (different values in both, rows of the second one that find the first)}: equal before and after when nothing is lost."""
    out = {}
    for g, columns in given["groups"].items():
        con.execute("CREATE OR REPLACE TEMP TABLE match_ (i INTEGER, v VARCHAR, n BIGINT)")
        for i, (t, c) in enumerate(columns):
            if _has(con, views, t, c):
                con.execute(f"INSERT INTO match_ SELECT {i}, v, count(*) FROM ({values(con, views[t], c)}) GROUP BY v")
        found = {(i, j): (n, int(rows)) for i, j, n, rows in con.execute("SELECT a.i, b.i, count(*), sum(b.n) FROM match_ a JOIN match_ b USING (v) WHERE a.i <= b.i GROUP BY 1, 2").fetchall()}
        out |= {(g, ".".join(a), ".".join(b)): found.get((i, j), (0, 0)) for i, a in enumerate(columns) for j, b in enumerate(columns) if i <= j}
        con.execute("DROP TABLE match_")
    return out


def decoded_or_path(text):
    return decoded(text, bool(PATH.search(text)))


def other_times(con, views, given):
    """Columns of inside whose texts hold times in forms that do not move, with the number of texts: 03/02/2026, 2026-03, 1772438400."""
    form = r"(^|[^0-9/])[0-9]{1,2}/[0-9]{1,2}/(19|20)[0-9]{2}([^0-9]|$)|(^|[^0-9-])20[0-4][0-9]-(0[1-9]|1[0-2])([^0-9-]|$)|(^|[^\pL\pN.])1[0-9]{9}([0-9]{3}|[0-9]{6})?([^\pL\pN]|$)"
    found = [(f"{t}.{c}", con.execute(f"SELECT count(*) FROM ({values(con, views[t], c, 'trim(')}) WHERE regexp_matches(v, {literal(form)})").fetchall()[0][0]) for t, c in given["inside"]]
    return [x for x in found if x[1]]


def _has(con, views, t, c):
    return t in views and any(n == c for n, *_ in con.execute(f"DESCRIBE SELECT * FROM {views[t]}").fetchall())


def in_texts(con, views, given):
    """{(group, column of inside): (different values of the group, rows whose text holds one)}. A second way to look, without PIECE, so that
    a wrong cut shows: words between signs, one behind the other. Values that are only short numbers or words that stay say nothing."""
    letters = lambda x: f"(CASE WHEN regexp_matches({x}, {literal(LETTERS_AS.pattern)}) THEN given_letters({x}) ELSE {x} END)"
    signs = lambda x: f"CASE WHEN regexp_matches({x}, {literal(r'(^|[^\pL\pN])[A-Za-z]:\\|^\\\\')}) THEN regexp_replace({x}, {literal(ENCODED.pattern)}, ' ', 'g') ELSE regexp_replace({x}, {literal(SIGNS.pattern)}, ' ', 'g') END"
    con.create_function("given_letters", decoded_or_path, [VARCHAR], VARCHAR) if not con.execute("SELECT 1 FROM duckdb_functions() WHERE function_name = 'given_letters'").fetchone() else None
    words = lambda x: f"""regexp_extract_all(regexp_replace(lower({signs(letters(x))}), '(:[0-9]{{2}})[.,][0-9]+', '\\1', 'g'), '[\\p{{L}}\\p{{M}}\\p{{N}}]+')"""
    con.execute("CREATE OR REPLACE TEMP TABLE stay_ AS SELECT unnest(?::VARCHAR[]) AS w", [sorted(given["words"] | given["names"])])
    con.execute("CREATE OR REPLACE TEMP TABLE sought_ (g VARCHAR, v VARCHAR, n INTEGER)")
    for g, columns in given["groups"].items():
        for t, c in columns:
            if _has(con, views, t, c):
                con.execute(f"INSERT INTO sought_ SELECT DISTINCT ?, array_to_string(w, ' '), len(w) FROM (SELECT {words('v')} AS w FROM ({values(con, views[t], c)})) WHERE len(w) BETWEEN 1 AND 12", [g])
    con.execute("""CREATE OR REPLACE TEMP TABLE sought_ AS SELECT DISTINCT * FROM sought_ WHERE v IN (SELECT v FROM (SELECT v, unnest(string_split(v, ' ')) AS w FROM sought_)
                   WHERE NOT regexp_full_match(w, '[0-9]{1,4}') AND w NOT IN (SELECT w FROM stay_))""")
    sizes, out = [n for n, in con.execute("SELECT DISTINCT n FROM sought_").fetchall()], {}
    for t, c in given["inside"]:
        out |= {(g, f"{t}.{c}"): (0, 0) for g in given["groups"]}
        if not _has(con, views, t, c) or not sizes:
            continue
        types = {n: type_ for n, type_, *_ in con.execute(f"DESCRIBE SELECT * FROM {views[t]}").fetchall()}
        clock, rows = next((n for n, type_ in types.items() if type_.startswith("TIMESTAMP")), None), con.execute(f"SELECT count(*) FROM {views[t]}").fetchone()[0]
        # whole weeks later it is the same time of the week: so the same rows are drawn on both sides
        some = f" WHERE hash(((epoch_us({quote(clock)}) % 604800000000) + 604800000000) % 604800000000) % {-(-rows // ROWS)} = 0" if clock and rows > ROWS else ""
        con.execute(f"CREATE OR REPLACE TEMP TABLE texts_ AS SELECT row_number() OVER () AS i, k, {words('x')} AS w FROM (SELECT {as_text(quote(c), types[c])} AS x, count(*) AS k FROM {views[t]}{some} GROUP BY 1) WHERE x IS NOT NULL")
        grams = " UNION ALL ".join(f"SELECT DISTINCT i, k, array_to_string(w[p:p + {n - 1}], ' ') AS v FROM (SELECT i, k, w, unnest(range(1, len(w) - {n} + 2)) AS p FROM texts_)" for n in sizes)
        for g, n, hits in con.execute(f"WITH hits AS (SELECT DISTINCT g, v, i, k FROM ({grams}) JOIN sought_ USING (v)) SELECT g, count(DISTINCT v), (SELECT sum(k) FROM (SELECT DISTINCT i, k FROM hits h WHERE h.g = hits.g)) FROM hits GROUP BY g").fetchall():
            out[g, f"{t}.{c}"] = (n, int(hits))
        con.execute("DROP TABLE texts_")
    con.execute("DROP TABLE sought_; DROP TABLE stay_")
    return out


def ids_again(con, real, made, given):
    """Ids and long numbers of the linked columns, whole, anywhere in the texts and linked columns of the output: [{where, values, text}]."""
    piece = "regexp_extract_all(regexp_replace(lower(v), '(:[0-9]{2})[.,][0-9]+', '\\1', 'g'), '[0-9a-z]*[0-9][0-9a-z]*')"          # without parts of a second
    linked = {x for some in given["groups"].values() for x in some} | set(given["inside"])
    con.execute("CREATE OR REPLACE TEMP TABLE ids_ (v VARCHAR)")
    for t, c in sorted(linked):
        con.execute(f"INSERT INTO ids_ SELECT DISTINCT v FROM (SELECT unnest({piece}) AS v FROM ({values(con, real[t], c)})) WHERE length(v) >= (CASE WHEN regexp_full_match(v, '[0-9]+') THEN 5 ELSE 8 END) AND NOT regexp_full_match(v, '(19[7-9]|20[0-4])[0-9]{{5}}')")
    con.execute("CREATE OR REPLACE TEMP TABLE ids_ AS SELECT DISTINCT v FROM ids_ WHERE v NOT IN (SELECT unnest(?::VARCHAR[]))", [sorted(given["words"])])
    out = []
    for t, view in made.items():
        for c, type_, *_ in con.execute(f"DESCRIBE SELECT * FROM {view}").fetchall():
            if (t, c) in given["keep"] or t not in real or (t, c) not in linked and not re.match("VARCHAR|UUID|JSON|MAP|STRUCT", type_):
                continue
            hits, chance = con.execute(f"""WITH here AS (SELECT DISTINCT unnest({piece}) AS v FROM ({values(con, view, c)})), numbers AS (SELECT length(v) AS n, count(*) AS k FROM here WHERE v NOT SIMILAR TO '.*[a-z].*' GROUP BY 1)
                SELECT (SELECT count(*) FROM here SEMI JOIN ids_ USING (v)), (SELECT coalesce(sum(k * a / (9 * 10.0 ** (n - 1))), 0) FROM numbers JOIN (SELECT length(v) AS n, count(*) AS a FROM ids_ WHERE v NOT SIMILAR TO '.*[a-z].*' GROUP BY 1) USING (n))""").fetchone()
            if hits > 3 * chance + 3 * math.sqrt(chance) + .5:       # numbers of eight digits can meet
                out.append({"where": f"{t}.{c}", "values": hits, "text": "found again (id or number of a linked column)"})
    con.execute("DROP TABLE ids_")
    return out


def explained(con, real, made, column, words):
    """Do real values stand here only because they are words that the file names, such as TRUNCATE_TABLE, with or without a time? Names and
    ids are never explained. scheduled__2026-03-02T04:00:00 meets another one when a weekly plan moves: then as many must meet when the real ones move by some weeks."""
    side = lambda v: {x for x, in con.execute(f"SELECT DISTINCT trim({quote(column)}::VARCHAR) FROM {v} WHERE trim({quote(column)}::VARCHAR) <> ''").fetchall()}
    old, new = side(real), side(made)
    rest = lambda x: PIECE.sub(lambda m: "" if _later(m, 0) else m[0], x)
    if any(w not in words and not re.fullmatch(r"\d\d?", w) for x in old & new for w in re.findall(r"[^\W_]+", rest(x).lower())):
        return False
    timed = lambda some: {x for x in some if rest(x) != x}
    if not (hits := len(timed(old & new))):
        return True
    later = lambda days: {PIECE.sub(lambda m: _later(m, days) or m[0], x) for x in timed(old)}
    usual = max(len(old & later(days)) for days in (-28, -14, -7, 7, 14, 28))
    return hits <= 1.5 * usual + 4 * math.sqrt(usual) + .5
