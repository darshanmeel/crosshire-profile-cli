"""Invented names, mails, phones, texts and codes. Nothing here can reach a real person:
mails end at example.com, .org or .net, phone numbers and bank accounts cannot exist.
"""
import re
from functools import cache

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc

from profiler.draws import key, mix
from profiler.kinds import FIRST

STREETS = "Musterweg Beispielgasse Testallee Probeplatz Modellstrasse Vorlagenring Sample Example Specimen Placeholder".split()
WORDS = {
    "de": """der Text ist ein Beispiel und steht nur hier als Platz für eine Notiz die Angabe wurde kurz geprüft danach folgt ein weiterer Satz mit
wenig Inhalt alles bleibt wie es war bitte beachten Sie den Hinweis zur Liste oder fragen Sie später noch einmal nach dem Stand""".split(),
    "en": """the text is a sample and only stands here in place of a note the entry was checked and then another sentence follows with little
content all stays as it was please see the hint about the list or ask again later for the state of this item""".split()}
DOMAINS = ["example.com", "example.org", "example.net"]
SOUNDS = [list("BDFGHJKLMNPRSTVW") + ["Br", "Dr", "Kr", "Tr"], list("aeiou"), list("bdfgklmnprstvz") + ["nd", "rl", "lm", "st"],
          list("aeiou"), ["", "n", "r", "l", "s", "m", "d", "k"], ["", "a", "en", "er", "in", "o", "berg", "dal", "mar", "rup", "sen", "vik"]]
COINED = int(np.prod([len(s) for s in SOUNDS]))


def own_words():
    """The plain words that invented texts, streets and mails are built from."""
    return {w for text in (*STREETS, *DOMAINS, *(str(x) for x in WORDS.values())) for w in re.findall(r"[^\W\d_]{4,}", text.lower())}


def coin(number):
    """A made-up name such as Brelan or Tondasen, for the copy row by row: there are 864,000 of them."""
    out = ""
    for sounds in SOUNDS:
        out += sounds[number % len(sounds)]
        number //= len(sounds)
    return out


@cache
def usual():
    """The numbers of the coined words that are usual first names."""
    return np.array([i for i in range(COINED) if coin(i).lower() in FIRST])


def by_number(kind, pattern, ids, part=None, unique=False, many=(None, None)):
    """The same number always gives the same value. many: how many different first and last names there are."""
    if kind == "person":
        first, last = names(ids, *many)
        return first if part == "first" else last if part == "last" else join(first, last)
    if kind == "mail":
        return mails(*names(ids, *many), ids, unique)
    if kind == "phone":
        return phones(pattern, ids)
    if kind == "address" and part != "zip":
        return join(pick(STREETS, ids, "street"), pa.array((mix(ids, key("house")) % np.uint64(180) + np.uint64(1)).astype(np.int64)).cast(pa.string()))
    if kind == "iban":
        return ibans(pattern, ids)
    if kind == "ip":
        return ips(ids)
    if kind == "url":
        return join(pick(["https://" + d + "/item/" for d in DOMAINS], ids, "url"), pa.array(ids % 10 ** 9).cast(pa.string()), "")
    if kind == "uuid":
        return uuids(mix(ids, key("uuid a")), mix(ids, key("uuid b")))
    if kind == "text" and not pattern:
        return texts(ids, 10 + (mix(ids, key("length")) % np.uint64(70)).astype(int))
    pattern = pattern or "Aaaaaa 999"
    return fill(pattern, mix(ids, key("digits")) % np.uint64(capacity(pattern)), ids)


def pick(words, ids, use):
    return pa.array(words).take(pa.array((mix(ids, key(use)) % np.uint64(len(words))).astype(np.int64)))


def join(a, b, by=" "):
    return pc.binary_join_element_wise(a, b, by)


def names(ids, first=None, last=None):
    """First and last name. They are coined: from a list of usual names many would also stand in the source. Coined words
    that are usual first names, such as Bruno, are passed over."""
    steps = usual() - np.arange(len(usual()))
    size = COINED - len(steps)

    def some(use, many, step):
        number = (mix(ids, key(use)) % np.uint64(max(1, min(many, size)))).astype(np.int64) * step % size
        number = number + np.searchsorted(steps, number, side="right")
        parts = []
        for sounds in SOUNDS:
            parts.append(pa.array(sounds).take(pa.array(number % len(sounds))))
            number = number // len(sounds)
        return pc.binary_join_element_wise(*parts, "")

    return some("first", first or 96, 8641), some("last", last or size, 100_003)          # steps without a common factor with size: all different


def mails(first, last, ids, unique=False):
    """first.last@example.org; `unique` puts the number of the row behind the name."""
    who = pc.utf8_lower(join(first, last, "."))
    if unique:
        who = join(who, pa.array(ids).cast(pa.string()), "")
    return join(who, pick(DOMAINS, ids, "domain"), "@")


def letters(pattern, n):
    """n copies of a pattern as a table of bytes; what is not ASCII becomes x."""
    line = np.frombuffer(re.sub(r"[^\x20-\x7e]|\?", "x", pattern).encode(), np.uint8)
    return np.broadcast_to(line, (n, len(line))).copy(), line


def to_text(table):
    n, width = table.shape
    return pa.StringArray.from_buffers(n, pa.py_buffer(np.arange(n + 1, dtype=np.int32) * width), pa.py_buffer(np.ascontiguousarray(table).tobytes()))


def fill(pattern, numbers, ids, prefix="", most=None):
    """The number stands in the digits of the pattern, zeros in front; letters are drawn. Too few digits for `most`, the
    highest number there can be: the letters carry the rest, then the text grows. So different numbers always give different
    texts, and the same number the same text whatever stands beside it."""
    table, line = letters(pattern, len(numbers))
    keep = len(prefix) if prefix and len(prefix) <= len(line) else 0
    line = line.copy()
    if keep:
        table[:, :keep] = np.frombuffer(prefix.encode(), np.uint8)[:keep]
        line[:keep] = 0
    rest = numbers.astype(np.uint64)
    free = most is not None and most < 10 ** int((line == ord("9")).sum())
    for i in np.flatnonzero(line == ord("9"))[::-1]:
        table[:, i] = 48 + rest % np.uint64(10)
        rest = rest // np.uint64(10)
    for i in [i for i in range(len(line))[::-1] if line[i] in b"Aa"]:
        shift = mix(ids, key("letter", int(i))) % np.uint64(26) if free else np.uint64(0)
        table[:, i] = line[i] + (rest + shift) % np.uint64(26)
        rest = rest // np.uint64(26)
    out = to_text(table)
    if rest.any():
        out = join(out, pc.if_else(pa.array(rest > 0), pa.array(rest).cast(pa.string()), ""), "")
    return out


def capacity(pattern, prefix=""):
    rest = pattern[len(prefix):]
    return min(10 ** rest.count("9") * 26 ** (rest.count("A") + rest.count("a")), 2 ** 62)


def phones(pattern, ids):
    """Written like the pattern, but the digits begin with 999 (+99 9…: a country code nobody has) or 000. The ranges
    kept free for films hold only 1,000 numbers each, too few for a table."""
    pattern = pattern if pattern and "9" in pattern else "+99 999 9999999"
    table = letters(pattern, len(ids))[0]
    places = np.flatnonzero(table[0] == ord("9")) if len(ids) else []
    rest = mix(ids, key("phone"))
    for n, i in enumerate(places):
        if n < 3 and len(places) > 5:
            table[:, i] = ord("9" if "+" in pattern else "0")
        else:
            table[:, i] = 48 + rest % np.uint64(10)
            rest = rest // np.uint64(10)
    return to_text(table)


def ibans(pattern, ids):
    """Two letters, the check digits 00 (never valid), then digits."""
    pattern = pattern if pattern and re.match("AA99", pattern) else "AA" + "9" * 20
    pattern = "AA99" + re.sub("[Aa]", "9", pattern[4:])
    out = fill(pattern, mix(ids, key("iban")) % np.uint64(capacity(pattern)), ids)
    return join(pa.scalar("DE00"), pc.utf8_slice_codeunits(out, 4), "")


def ips(ids):
    """Addresses from the three ranges kept for documents."""
    return join(pick(["192.0.2.", "198.51.100.", "203.0.113."], ids, "net"), pa.array((mix(ids, key("host")) % np.uint64(256)).astype(np.int64)).cast(pa.string()), "")


def uuids(a, b):
    raw = np.stack([a, b], 1).astype(">u8").view(np.uint8).reshape(-1, 16).copy()
    raw[:, 6], raw[:, 8] = raw[:, 6] & 15 | 64, raw[:, 8] & 63 | 128
    digits = np.frombuffer(b"0123456789abcdef", np.uint8)
    table = np.full((len(a), 36), ord("-"), np.uint8)
    spots = [i for i in range(36) if i not in (8, 13, 18, 23)]
    table[:, spots] = digits[np.stack([raw >> 4, raw & 15], 2).reshape(-1, 32)]
    return to_text(table)


def _pool(language):
    """Sentences of plain words; every text is cut out of them."""
    words, out = WORDS.get(language) or WORDS["en"], []
    for n in range(400):
        ids = np.arange(n * 1000, n * 1000 + 60)
        order = np.array(words)[(mix(ids, key(language)) % np.uint64(len(words))).astype(int)].tolist()
        ends = set(range(7 + n % 5, 60, 9))
        out.append(" ".join(w.capitalize() + "." if i in ends and i + 1 in ends else w.capitalize() if i == 0 or i - 1 in ends else w + "." if i in ends else w
                            for i, w in enumerate(order)))
    return out


_pools = {}


def texts(ids, lengths, language=None):
    """Texts of plain neutral words with exactly these lengths."""
    pool = _pools.get(language) or _pools.setdefault(language, _pool(language))
    which, second = (mix(ids, key("text")) % np.uint64(400)).tolist(), (mix(ids, key("more")) % np.uint64(400)).tolist()
    out = []
    for i, j, n in zip(which, second, np.asarray(lengths).tolist()):
        t = pool[i][:n - 1] if n <= len(pool[i]) else ((pool[i] + " " + pool[j] + " ") * (n // 200 + 1))[:n - 1]
        t = t.rstrip(" .")
        out.append(t + "." * (n - len(t) if n - len(t) < 4 else 1) if n else "")
    return pa.array(out, pa.string())
