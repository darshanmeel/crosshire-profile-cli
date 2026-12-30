"""The one gate: nothing gets into an anonymised profile that is not let through here.

clean_profile builds a new profile from the open one. Each field is taken over by its name and
checked for its shape; what is not known here is dropped. check_against then tries the finished
file against the real tables.

Three things make a value safe to show: enough rows, enough different persons behind it (where a
person is known, see profile.count_persons), and a column that does not speak of persons.
This is not formal differential privacy.
"""
import math
import re
from datetime import datetime, timedelta

from . import kinds
from .sources import FORMATS, literal, quote, read_sql

PERSONAL = kinds.PERSONAL
NO_VALUES = PERSONAL | {"key", "id", "uuid", "code", "text", "url", "other"}
NEVER = {"person", "mail", "phone", "iban", "bank", "health", "key", "uuid", "other"}      # --keep-values does not open these
P = [0, .001, .01, .05, .1, .2, .3, .4, .5, .6, .7, .8, .9, .95, .99, .999, 1]
GRAINS = {"day", "month", "year", "hour", "minute", "second", "millisecond", "microsecond"}
OPS = {"<=", "<", "=", ">=", ">"}
LANGUAGES = {"en", "de", "fr", "nl", "es", "it"}
DAY = re.compile(r"\d{4}-\d\d-\d\d")
TIME = re.compile(r"\d{4}-\d\d-\d\d(T\d\d:\d\d(:\d\d(\.\d+)?)?)?")
CLOCK = re.compile(r"\d\d:\d\d:\d\d")
PATTERN = re.compile(r"[Aa9 -/:-@\[-`{-~?]{1,40}")
MEASURING = (r"a sample was read, not all rows|[A-Z]+, only nulls and lengths|rank correlation of \d+ more columns: only the strongest partner is given|"
             r"no column says who stands behind a row, so only rows were counted")
DOUBT = "top values: could be persons"


class Refused(ValueError):
    """The wish cannot be met safely. The message is safe to print."""


# --- rules for one value, one figure ---

def allowed(value, count, column, least):
    """May this value stand in an anonymised profile? `column` is one entry of `columns`, with keep and hide from the options."""
    kind = column["kind"]
    if count < least or value is None or column.get("hide") or kind in NEVER or kind in NO_VALUES and not column.get("keep"):
        return False
    if isinstance(value, bool):
        return True
    if isinstance(value, str) and (len(value) > 100 or not value.isprintable()):
        return False
    whole = isinstance(value, int) or isinstance(value, float) and value == int(value)
    return not (kinds.looks_personal(value) if isinstance(value, str) else whole and 1e9 <= abs(value) < 1e19)       # phone or account number


def two(n):
    """A count with two digits that matter."""
    if not _is_number(n) or n < 0:
        return 0
    return n if n == 0 else round(n, 1 - math.floor(math.log10(n)))


def near(share):
    """A share with two digits, counted from the nearer of 0 and 1. Only never is 0, only always is 1."""
    if not _is_number(share):
        return 0
    share = min(1, max(0, share))
    if share in (0, 1):
        return share
    if share <= .5:
        return two(share)
    return min(round(1 - two(1 - share), 12), 1 - 1e-12)


def _is_number(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def _seconds(v):
    """Times as numbers, to calculate with them."""
    return (datetime.fromisoformat(v) - datetime(1970, 1, 1)).total_seconds() if isinstance(v, str) else v


def _day(s):
    return (datetime(1970, 1, 1) + timedelta(seconds=s)).date().isoformat()


def few_of(least):
    """So many different persons must stand behind a figure."""
    return max(3, least // 4)


def enough(x, least):
    """Rows and owners of a group. Without known owners the rows decide."""
    return _is_number(x.get("rows")) and x["rows"] >= least and (x.get("owners") is None or x["owners"] >= few_of(least))


def close_spread(s, n, least, inside=None, owners=None):
    """Quantiles and ends without any single value: None when fewer than `least` rows or too few owners stand behind.

    inside: closed ends of the whole column. A group never shows more than its column does.
    """
    few = few_of(least)
    owners = owners if owners is not None or not isinstance(s, dict) else s.get("owners")
    if owners is not None and owners < 2 * few:
        return None
    if not isinstance(s, dict) or n < least or [p for p, _ in s.get("quantiles") or []] != P or len(s.get("ends") or []) != 2:
        return None
    values, ends = [v for _, v in s["quantiles"]], s.get("safe_ends") or s["ends"]
    texts = [v for v in [*values, *ends] if isinstance(v, str)]
    if texts:
        if len(texts) != 19:
            return None
        if all(CLOCK.fullmatch(v) for v in texts):
            return _close_clock(values, ends, n, least)
        if not all(TIME.fullmatch(v) for v in texts):
            return None
    elif not all(_is_number(v) for v in [*values, *ends]):
        return None
    values, (low, high) = [_seconds(v) for v in values], (_seconds(v) for v in ends)
    if owners is not None and not s.get("safe_ends"):          # so many persons must stand beyond an end
        beyond = [v for p, v in zip(P, values) if min(p, 1 - p) * owners >= few]
        low, high = beyond[0], beyond[-1]
    elif not s.get("safe_ends"):          # the single outermost row is taken out of the mean
        low = max(low, (low * least - values[0]) / (least - 1))
        high = min(high, (high * least - values[-1]) / (least - 1))
        low, high = min(low, values[8]), max(high, values[8])
    if low > high:
        return None
    if inside:
        floor, top = (_seconds(v) for v in inside)
        low, high = (min(max(v, floor), top) for v in (low, high))
    values = [low if p < .5 else high if p > .5 else (low + high) / 2 for p in P] if n < 2 * least else [
        (low if p < .5 else high) if min(p, 1 - p) * n < least or owners is not None and min(p, 1 - p) * owners < few else min(max(v, low), high) for p, v in zip(P, values)]
    if texts:
        show = _day
    else:
        show = lambda v: _rounded(v, high - low)
    shown = [show(v) for v in values]
    return {"quantiles": [[p, v] for p, v in zip(P, shown)], "ends": [shown[0], shown[-1]]}


def _without(gate, s, listed, persons, key=lambda v: v):
    """The spread without figures that stand for one person: a customer with 75 equal orders fills a quantile alone. The next one towards the middle takes its place."""
    alone = {key(v) for (v, _), k in zip(listed or [], persons or []) if k < gate["few"]}
    if not alone or [p for p, _ in s.get("quantiles") or []] != P:
        return s
    values = [v for _, v in s["quantiles"]]
    good = [i for i, v in enumerate(values) if key(v) not in alone]
    if not good:
        return s | {"quantiles": []}
    return s | {"quantiles": [[p, values[min(good, key=lambda g: (abs(g - i) if (g - i) * (8 - i) >= 0 else 99, abs(g - i)))]] for i, p in enumerate(P)]}


def _rounded(v, width):
    """Three digits of the value or of the width of the spread, whichever is finer: a skewed column keeps its small values."""
    digits = max((2 - math.floor(math.log10(abs(x))) for x in (v, width) if x), default=0)
    v = round(v, max(-300, min(300, digits)))
    return int(v) if v == int(v) and abs(v) < 1e15 else v


def _close_clock(values, ends, n, least):
    values = [ends[0] if p * n < least else ends[1] if (1 - p) * n < least else min(max(v, ends[0]), ends[1]) for p, v in zip(P, values)]
    values = [v[:5] + ":00" for v in values]
    return {"quantiles": [[p, v] for p, v in zip(P, values)], "ends": [values[0], values[-1]]}


def close_type(type_):
    """A type can hold values: ENUM('Anna', …), and names of fields made from data."""
    base = re.match(r"[A-Za-z_]+", type_)
    base = base[0].upper() if base else "OTHER"
    if base == "ENUM":
        return "VARCHAR" + "[]" * type_.endswith("]")
    if base in ("STRUCT", "MAP", "UNION"):
        return base + "[]" * type_.endswith("]")
    return type_ if re.fullmatch(r"[A-Za-z_]+[0-9]*( WITH TIME ZONE|\(\d+(,\s*\d+)?\))?(\[\d*\])*", type_) else "OTHER"


# --- the options ---

def _named(wishes, table, column):
    return any(w.lower() in (column.lower(), f"{table}.{column}".lower()) for w in wishes or [])


def check_names(tables, columns, options):
    """A misspelled --hide would leave a column open: refuse."""
    names = {t.lower() for t in tables} | {c.lower() for c in columns}
    for wish in [*(options.get("hide") or []), *(options.get("keep") or [])]:
        if wish.lower() not in names and not any(wish.lower() == f"{t}.{c}".lower() for t in tables for c in columns):
            raise Refused(f"There is no column {wish}.")


# --- closing the profile ---

def clean_profile(profile, options):
    """The anonymised profile. Needs no table."""
    if profile.get("anonymized") is not False:
        raise Refused("This profile is anonymised already.")
    least = profile["least"]
    if (options.get("least") or least) > least:
        raise Refused(f"The tables were measured with --least {least}. For {options['least']} they must be read again.")
    options = {"keep": options.get("keep") or [], "hide": options.get("hide") or []}
    tables = profile["tables"]
    check_names(tables, [c for t in tables.values() for c in t["columns"]], options)
    out = {"version": 1, "made_at": profile["made_at"] if DAY.fullmatch(str(profile.get("made_at"))) else None, "anonymized": True, "least": least,
           "options": {"least": least, "sample": profile["options"].get("sample") if _is_number(profile["options"].get("sample")) else None, "anonymize": True, **options},
           "tables": {}, "between": [], "over_time": {}, "left_out": [], "checked": {"against_real_data": False, "text_values_tried": 0}}
    gate = {"least": least, "few": few_of(least), "tables": out["tables"], "usable": {}, "alone": {}, "behind": {}, "hidden": set(), "nobody": set(), "left_out": out["left_out"], "options": options}
    if any(kinds.INSIDE.search(n) or kinds.SURE.fullmatch(n) for t, table in tables.items() for n in (t, *table["columns"])):
        raise Refused("The name of a table or column looks like a mail address, a phone or an account number. Names of columns stay in every file: is a line with names missing in the source?")
    for t, table in tables.items():
        gate["nobody"] |= {t} if not table.get("persons") else set()
        out["tables"][t] = _close_table(gate, t, table)
    for t, table in tables.items():
        if not out["tables"][t]["small"]:
            out["tables"][t]["within"] = _close_rules(gate, table.get("within") or {}, t)
    out["between"] = [x for x in (_close_relation(gate, b) for b in profile.get("between") or []) if x]
    for t, x in (profile.get("over_time") or {}).items():
        if t in tables and not out["tables"][t]["small"] and (closed := _close_time(gate, t, x)):
            out["over_time"][t] = closed
    out["cases"] = [c for c in (_close_cases(gate, x) for x in profile.get("cases") or []) if c]
    out["totals"] = [c for c in (_close_total(gate, x) for x in profile.get("totals") or []) if c]
    out["reading"] = [{"table": x["table"], "database": x["database"], "there": two(x["there"]), "read": two(x["read"]), "sample": bool(x["sample"]), "with": [t for t in x["with"] if t in tables], "query": bool(x.get("query"))} for x in profile.get("reading") or [] if x["table"] in tables]
    out["unlinked"] = [x for x in profile.get("unlinked") or [] if all(t in tables and c in tables[t]["columns"] for t, c in (x["from"], x["to"]))]          # names only
    out["perhaps"] = [{"from": x["from"], "to": x["to"], "share": float(x["share"])} for x in profile.get("perhaps") or [] if all(t in tables and c in tables[t]["columns"] for t, c in (x["from"], x["to"]))]
    known = set(out["left_out"])
    for item in profile.get("left_out") or []:          # written while measuring: only the place and a known reason
        place, _, reason = str(item).partition(": ")
        names = {t for t in tables} | {f"{t}.{c}" for t in tables for c in tables[t]["columns"]}
        if place in names:
            reason = reason if re.fullmatch(MEASURING, reason) else "a part was not measured"
            if f"{place}: {reason}" not in known:
                out["left_out"].append(f"{place}: {reason}")
    write_texts(out)
    out["shows_values_of"] = _shown(out)
    return out


def _shown(profile):
    """Columns whose real texts stand in the file: short enough for a person to read through before it is sent."""
    return [f"{t}.{c}" for t, table in profile["tables"].items() for c, x in table["columns"].items() if any(isinstance(v, str) for v, _ in x.get("values") or [])]


def _close_table(gate, t, table):
    least, n = gate["least"], table["rows_read"]
    behind = (table.get("persons") or {}).get("count")
    few_persons = behind is not None and behind < gate["few"]
    small = bool(table["small"]) or n < 5 * least or few_persons
    out = {"rows": two(table["rows"]), "rows_read": two(n), "small": small, "duplicate_rows": two(table["duplicate_rows"]), "comment": None,
           "keys": [k for k in table["keys"] if set(k) <= set(table["columns"])],
           "almost_keys": [{"columns": k["columns"], "share": near(k["share"]), "rows": two(k["rows"])} for k in table.get("almost_keys") or [] if set(k["columns"]) <= set(table["columns"])],
           "columns": {}, "within": {}}
    if _is_number(table.get("keys_repeat")):
        out["keys_repeat"] = near(table["keys_repeat"])
    if small:
        why = f"fewer than {gate['few']} persons stand behind it" if few_persons and n >= 5 * least else f"fewer than {5 * least} rows"
        gate["left_out"].append(f"{t}: {why}, so only types, kinds, shares and patterns")
    if table.get("comment"):
        if any(w.lower() == t.lower() for w in gate["options"]["keep"]):
            out["comment"] = str(table["comment"])
        else:
            gate["left_out"].append(f"{t}: comment")
    for name, column in table["columns"].items():
        out["columns"][name] = _close_column(gate, t, name, column, n, small)
    return out


def _judged(name, x, kind, n, least, keep=False):
    """The listed values as [value, share, enough rows and persons behind it], whether the whole column could name persons, and the places that name somebody."""
    named, persons, few = x.get("names_somebody"), (x.get("persons") or {}).get("values") or [], few_of(least)
    counted = [[v, s, round(s * n) >= least and (i >= len(persons) or persons[i] >= few)] for i, (v, s) in enumerate(x.get("values") or [])]
    if keep:
        return counted, False, set()
    doubt = kind not in NO_VALUES and (named == "all" or kinds.could_be_persons([v for v, _, fits in counted if fits], name))
    places = set(named) if isinstance(named, list) else set()
    if not set(kinds.words(name)) & kinds.PLACES:
        places |= kinds.single_names([v for v, *_ in counted])
    return counted, doubt, places


def may_stay(profile):
    """{(table, column): values that may be shown} by the rules of an anonymised profile. The copy keeps no other category, and check asks for no other."""
    out, least = {}, profile["least"]
    for t, table in profile["tables"].items():
        n = table.get("rows_read") or table["rows"]
        for name, x in table["columns"].items():
            column = {"kind": x["kind"], "keep": False, "hide": False}
            counted, doubt, named = _judged(name, x, x["kind"], n, least)
            out[t, name] = set() if doubt else {v for i, (v, s, fits) in enumerate(counted) if fits and i not in named and allowed(v, round(s * n), column, least)}
    return out


def _close_column(gate, t, name, x, n, small):
    least, at, notes = gate["least"], f"{t}.{name}", gate["left_out"]
    keep, hide = _named(gate["options"]["keep"], t, name), _named(gate["options"]["hide"], t, name)
    kind = x["kind"] if x["kind"] in kinds.KINDS else "other"
    column = {"kind": kind, "keep": keep, "hide": hide}
    if keep and kind in NEVER:
        notes.append(f"WARNING {at}: keep-values has no effect, a column of the kind {kind} never shows values")
    elif keep and kind in PERSONAL:
        notes.append(f"WARNING {at}: real values of the kind {kind} are shown because keep-values asks for it")
    share = lambda k: near(x.get(k) or 0)
    out = {"type": close_type(x["type"]), "kind": kind, "part": x.get("part") if x.get("part") in ("first", "last", "full", "street", "zip") else None,
           "sure": near(x.get("sure") or 0), "why": x["why"] if x.get("why") in kinds.WHY else "", "comment": None, "nulls": share("nulls"), "empty": share("empty"),
           "distinct": two(x["distinct"]), "distinct_share": share("distinct_share"), "hidden": []}
    if how := _close_reading(x.get("read_as")):
        out["read_as"] = how
    if x.get("unsure") in ("thousands or decimals", "day or month"):
        out["unsure"] = x["unsure"]
    left = []
    if kind == "text" and not small:
        left.append("free text, only patterns and lengths")
    if x.get("comment"):
        if keep and kind not in PERSONAL:
            out["comment"] = str(x["comment"])
        else:
            left.append("comment")
    filled = round(n * (1 - x["nulls"]))
    secret = small or hide or kind in NO_VALUES

    by, few = x.get("persons") or {}, gate["few"]
    if hide:
        gate["hidden"].add((t, name))
    persons = by.get("values") or []
    counted, doubt, named = _judged(name, x, kind, n, least, keep)
    usable = set()
    if counted and not small:
        cut = next((i for i, (_, _, fits) in enumerate(counted) if not fits), len(counted))
        rest = 1 - x["nulls"] - x["empty"] - sum(s for _, s, _ in counted[:cut])
        rest = rest if rest > 1e-9 else 0
        rest_few = rest > 0 and (round(rest * n) < least or by.get("rest", few) < few)
        if rest_few and cut:              # nobody shall see from the other shares how much is missing
            whole = (1 - x["nulls"] - x["empty"]) / sum(s for _, s, _ in counted[:cut])
            counted = [[v, s * whole, fits] for v, s, fits in counted]
            out["rest"] = "few"
        listed = [[v if i not in named and allowed(v, round(s * n), column, least) else None, near(s)] for i, (v, s, _) in enumerate(counted[:cut])]
        gate["alone"][t, name] = set(range(cut, len(counted)))
        usable = set(range(cut))
        if any(v is not None for v, _ in listed) and not doubt:
            out["values"] = listed
            out["values_hidden"] = 0 if rest_few else near(rest)
            if rest_few or out["values_hidden"] or any(v is None for v, _ in listed):
                left.append("values with too few rows or persons" + (", or that could name a person" if named & usable else ""))
        elif cut and (hide or doubt or kind not in NO_VALUES - {"code", "id"}):
            out["codes"] = [s for _, s in listed]
        else:
            usable = set()
        if "values" not in out:
            why = "values: hidden by option" if hide else f"values: kind {kind}" if kind in NO_VALUES else DOUBT if doubt else "values: too few rows or persons"
            left.append(why)
            out["hidden"].append(why)
    gate["usable"][t, name], gate["behind"][t, name] = usable, persons

    if not small and (closed := close_spread(x.get("per_value"), x["distinct"], least)):
        out["per_value"] = closed
    if x.get("numbers"):
        closed = None if secret else _close_numbers(gate, x, n, round(filled - n * x["numbers"]["not_finite"]))
        if closed:
            out["numbers"] = closed
        elif x["numbers"].get("quantiles"):
            left.append("numbers")
    if x.get("times"):
        odd = x["times"].get("odd_share") or 0
        closed = None if secret else _close_times(gate, x, n, round(filled - n * (odd + (x["times"].get("infinite") or 0))))
        if closed:
            out["times"] = closed
        else:
            left.append("dates and times")
            if odd:
                out["odd_share"] = near(odd)
                notes.append(f"{at}: {near(odd):.2%} of the rows hold a date that stands for unknown, such as 1900 or 9999")
    if x.get("text"):
        out["text"] = _close_text(gate, x, n, round(filled - n * x["empty"]), small, kind, hide, name)
        if out.get("rest"):
            out["text"] |= _text_of([v for v in counted[:cut] if isinstance(v[0], str)])
    if out.get("rest"):                      # one more than the list shows would say as much as a share
        out["distinct"], out["distinct_share"] = two(cut), near(cut / filled)
    if x.get("sequence"):
        s = x["sequence"]
        out["sequence"] = {"grows_with_row": bool(s.get("grows_with_row")), "gaps": near(s.get("gaps") or 0), "restarts_per": s.get("restarts_per") or None,
                           "starts_at": s["starts_at"] if s.get("starts_at") in (0, 1) else None}
    if left:
        notes.append(f"{at}: {', '.join(left)}")
    return out


def _close_reading(how):
    """read_as holds a format and signs, never a value."""
    how = how or {}
    if how.get("as") == "number" and how.get("decimal") in (",", ".") and how.get("thousands") in (None, ",", ".", " ", "'", "\u00a0", "\u2019"):
        return {"as": "number", "decimal": how["decimal"], "thousands": how["thousands"], "digits": how["digits"] if how.get("digits") in range(20) else None, "share": near(how["share"])}
    if how.get("as") in ("date", "timestamp") and how.get("format") in FORMATS:
        return {"as": how["as"], "format": how["format"], "share": near(how["share"])}
    return None


def _text_of(listed):
    """Patterns and case of the listed values alone: those of all rows would tell the share and the look of the rest."""
    patterns, case = {}, dict.fromkeys(("lower", "upper", "title", "mixed"), 0)
    for v, share, _ in listed:
        shape = "".join("A" if c.isupper() else "a" if c.isalpha() else "9" if c in "0123456789" else c if " " <= c <= "~" else "?" for c in v)
        if len(v) <= 40:
            patterns[shape] = patterns.get(shape, 0) + share
        if v.lower() != v.upper():
            case["lower" if v == v.lower() else "upper" if v == v.upper() else "mixed" if re.search(r"(^|[^A?a])a", shape) else "title"] += share
    return {"patterns": [[k, near(v)] for k, v in sorted(patterns.items(), key=lambda p: -p[1])], "case": {k: near(v) for k, v in case.items()}, "length": None, "words": None}


def _enough(gate, pairs, n, persons=None):
    """Pairs of value and share that `least` rows and enough persons hold."""
    return [[v, near(s)] for i, (v, s) in enumerate(pairs or []) if round(s * n) >= gate["least"] and (not persons or persons[i] >= gate["few"])]


def _close_numbers(gate, x, n, filled):
    s, least = x["numbers"], gate["least"]
    by = x.get("persons") or {}
    s = _without(gate, _without(gate, s, s.get("spikes"), by.get("spikes")), x.get("values"), by.get("values"))
    out = close_spread(s, filled, least, owners=by.get("count"))
    if not out:
        return None
    spikes = [p for p in _enough(gate, s["spikes"], n, by.get("spikes")) if allowed(p[0], least, {"kind": x["kind"]}, least)]
    beyond = lambda k: 0 if (by.get("outliers") or {}).get(k, gate["few"]) < gate["few"] else near(s["outliers"].get(k) or 0)
    number = lambda v: v if _is_number(v) else None
    return out | {"zero": near(s["zero"]), "negative": near(s["negative"]), "step": number(s.get("step")), "spikes": spikes,
                  "endings": [e for e in _enough(gate, s.get("endings"), n) if _is_number(e[0]) and 0 <= e[0] < 1],
                  "outliers": {k: beyond(k) for k in ("high", "low")}, "decimals": number(s.get("decimals")), "integer": bool(s.get("integer")), "not_finite": near(s["not_finite"])}


def _close_times(gate, x, n, fine):
    s, least = x["times"], gate["least"]
    by = x.get("persons") or {}
    s = _without(gate, s, s.get("peaks"), by.get("peaks"), lambda v: v[:10])
    out = close_spread(s, fine, least, owners=by.get("count"))
    if not out:
        return None
    parts = lambda k, size: [near(v) if round(v * fine) >= least and (not by.get(k) or by[k][i] >= gate["few"]) else 0 for i, v in enumerate(s[k])] if s.get(k) and len(s[k]) == size else None
    days = lambda k: [[v[:10], p] for v, p in _enough(gate, s.get(k), n, by.get(k)) if isinstance(v, str) and DAY.match(v)]
    peaks = [p for p in days("peaks") if out["ends"][0] <= p[0] <= out["ends"][1]]
    return out | {"grain": s["grain"] if s.get("grain") in GRAINS else "second", "weekday": parts("weekday", 7), "hour": parts("hour", 24), "month": parts("month", 12),
                  "gaps": near(s["gaps"]), "peaks": peaks, "infinite": near(s["infinite"]), "odd": days("odd"), "odd_share": near(s["odd_share"]), "has_zone": bool(s["has_zone"])}


def _names_somebody(prefix, known):
    """ORD- and usr_ are fine; a prefix such as Anna- is left out, and a long word in capitals that no column or thing is called."""
    if any(len(w) > 4 and w.isupper() and w.lower() not in known | kinds.THINGS | kinds.CODES | kinds.NUMBERS for w in re.findall(r"[^\W\d_]+", prefix)):
        return True
    return any(re.fullmatch(r"[^\W\d_][a-zß-ÿ]{2,}", w) and w[0].isupper() or w.lower() in kinds.FIRST | kinds.LAST for w in re.findall(r"[^\W\d_]+", prefix))


def _close_text(gate, x, n, filled, small, kind, hide, name):
    s, least = x["text"], gate["least"]
    known = {w for t, x in gate["tables"].items() for n in (t, name, *x["columns"]) for w in kinds.words(n)}
    prefix = s.get("prefix")
    # one frequent value is no prefix: enough different values must begin with it
    if prefix and (small or hide or prefix[1] <= .5 or round(prefix[1] * n) < least or s.get("prefix_values", x["distinct"] * prefix[1]) < least
                   or kind not in ("key", "id", "code", "url", "phone") or len(str(prefix[0])) > 12 or _names_somebody(prefix[0], known | {w.rstrip("s") for w in known})):
        prefix = None
    return {"patterns": [p for p in _enough(gate, s.get("patterns"), n) if PATTERN.fullmatch(p[0])], "prefix": [prefix[0], near(prefix[1])] if prefix else None,
            "length": None if small else close_spread(s.get("length"), filled, least), "words": None if small else close_spread(s.get("words"), filled, least),
            "case": {k: near(s["case"].get(k) or 0) for k in ("lower", "upper", "title", "mixed")}, "spaces": {k: near(s["spaces"].get(k) or 0) for k in ("start", "end")},
            "other_spelling": near(s.get("other_spelling") or 0), "language": s.get("language") if s.get("language") in LANGUAGES else None}


# --- rules inside a table, and of two joined tables ---

def _is_value(gate, place, x):
    """The fixed value of a rule, only when it stands in the closed column too."""
    if not place:
        return None
    if gate["tables"][place[0]]["columns"][place[1]]["kind"] in ("id", "code") and place[0] in gate["nobody"]:
        return None                          # it may be the badge of one person, and nobody has counted
    if _is_number(x.get("place")) and x["place"] in gate["usable"][place]:
        return {"is": None, "place": x["place"]}
    v, col = x.get("is"), gate["tables"][place[0]]["columns"][place[1]]
    shown = [s[0] for s in (col.get("values") or []) + ((col.get("numbers") or {}).get("spikes") or [])]
    if isinstance(v, bool) and v in shown or _is_number(v) and (v in shown or v == 0 and col.get("numbers")):
        return {"is": v}
    return None


def _limit(gate, place, op, value):
    """The number of a threshold, or None. Beyond the closed ends of its column stand only a few rows or persons:
    a limit there would tell about them."""
    column = gate["tables"][place[0]]["columns"][place[1]]
    figures, limit = column.get("numbers") or column.get("times"), _round_limit(value)
    if not figures or limit is None or op not in OPS or isinstance(limit, str) != isinstance(figures["ends"][0], str):
        return None
    low, high = (_seconds(v) for v in figures["ends"])
    if isinstance(limit, str):
        high += 86400                                      # the ends of times are written as days
    return limit if (low < _seconds(limit) or op in (">=", ">") and low == _seconds(limit)) and (_seconds(limit) < high or op in ("<=", ">=") and _seconds(limit) == high) else None


def _owned(gate, g, *places):
    """A group with its owners: never more than stand behind each of its categories. places: ((table, column), place)."""
    known = [gate["behind"][c][at] for c, at in places if at is not None and at < len(gate["behind"].get(c) or [])]
    if g.get("owners") is not None:
        known.append(g["owners"])
    return g | {"owners": min(known)} if known else g


def _gap_by(gate, x, spread, where):
    """A gap inside each category; never more than the ends of all rows."""
    if not spread or not isinstance(x, dict) or not all(where(c) for c in x["categories"]):
        return None
    groups = [{"at": g["at"], "rows": two(g["rows"]), **s} for g in (_owned(gate, g, *((where(c), at) for c, at in zip(x["categories"], g["at"]))) for g in x["groups"])
              if enough(g, gate["least"]) and all(at in gate["usable"][where(c)] for c, at in zip(x["categories"], g["at"])) and (s := close_spread(g, g["rows"], gate["least"], spread["ends"]))]
    return groups and {"categories": x["categories"], "strength": round(min(1, max(0, x["strength"])), 2), "groups": groups} | ({"rest_few": True} if len(groups) < sum(None not in g["at"] for g in x["groups"]) else {})


def _close_cases(gate, x):
    """All cases or none: the second one is only true for the rows that the first one leaves."""
    least, tables = gate["least"], gate["tables"]

    def where(c):
        return tuple(c) if isinstance(c, (list, tuple)) and len(c) == 2 and not tables.get(c[0], {"small": True})["small"] and c[1] in tables[c[0]]["columns"] else None

    def outcome(e):
        if e.get("equals"):
            if any((tuple(c)) in gate["hidden"] for c in [x["column"], *(f for term in e["equals"] for f in term if isinstance(f, (list, tuple)))]):
                return None
            fits = all(all(f == "*" or _is_number(f) and len(f"{abs(f):.15g}".replace(".", "").strip("0")) <= 4 or where(f) for f in term) for term in e["equals"])
            return {"is": None, "equals": e["equals"], "tolerance": e["tolerance"] if _is_number(e.get("tolerance")) else .01} if fits else None
        return _is_value(gate, where(x["column"]), e)

    if not where(x["column"]):
        return None
    out = []
    for e in x["cases"]:
        when = []
        for k in e["when"]:
            if not where(k["column"]):
                return None
            if "at" in k:
                if k["at"] not in gate["usable"][where(k["column"])]:
                    return None
                when.append({"column": k["column"], "at": k["at"]})
            else:
                if (limit := _limit(gate, where(k["column"]), k["op"], k["value"])) is None:
                    return None
                when.append({"column": k["column"], "op": k["op"], "value": limit})
        if not enough(e, least) or not (value := outcome(e)):
            return None
        out.append({"when": when, **value, "share": near(e["share"]), "rows": two(e["rows"])})
    rest = x.get("rest")
    rest_few = bool(rest) and not enough(rest, least)
    if rest and not rest_few:
        closed = {"rows": two(rest["rows"]), "shares": [{**v, "share": near(s["share"])} for s in rest["shares"] if s["share"] * rest["rows"] >= least and (v := outcome(s))]}
        by, column = rest.get("by"), tables[x["column"][0]]["columns"][x["column"][1]]
        if by and where(by["category"]) and column.get("numbers"):
            groups = [{"at": g["at"], "rows": two(g["rows"]), **s} for g in (_owned(gate, g, (where(by["category"]), g["at"])) for g in by["groups"])
                      if enough(g, least) and g["at"] in gate["usable"][where(by["category"])] and (s := close_spread(g, g["rows"], least, column["numbers"]["ends"]))]
            if groups:
                closed["by"] = {"category": by["category"], "number": by["number"], "strength": round(min(1, by["strength"]), 2), "groups": groups}
        rest = closed
    return {"column": x["column"], "cases": out, "rest": rest if not rest_few else None, "rows": two(x["rows"])} | ({"rest_few": True} if rest_few else {})


def _close_total(gate, x):
    p, c = x["column"][0], x["over"]
    known = lambda t, names: not gate["tables"].get(t, {"small": True})["small"] and set(names) <= set(gate["tables"][t]["columns"])
    if not enough(x, gate["least"]) or {(p, x["column"][1]), *map(tuple, x["product"])} & gate["hidden"] or not known(p, [x["column"][1], *x["by"][0]]) or not known(c, x["by"][1]) or not all(known(t, [n]) for t, n in x["product"]):
        return None
    return {"column": x["column"], "over": c, "by": x["by"], "product": x["product"], "share": near(x["share"]), "rows": two(x["rows"]),
            "tolerance": x["tolerance"] if _is_number(x.get("tolerance")) else .01, "text": ""}


def _close_rules(gate, w, table=None):
    """`within` of a table; with table None `joined` of a relation, where a column is [table, column]."""
    least, out, out_of = gate["least"], {}, set()

    def where(c):
        """(table, column) of a reference, or None when there is no such column."""
        t, name = (table, c) if table else c if isinstance(c, (list, tuple)) and len(c) == 2 else (None, None)
        return (t, name) if isinstance(name, str) and name in gate["tables"].get(t, {}).get("columns", {}) else None

    def column(c):
        return gate["tables"][where(c)[0]]["columns"][where(c)[1]]

    def shows(c):
        """Figures of this column stand in the profile."""
        return bool(where(c)) and bool(column(c).get("numbers") or column(c).get("times"))

    def ends(c):
        return (column(c).get("numbers") or column(c)["times"])["ends"]

    def usable(c, at):
        return bool(where(c)) and at in gate["usable"][where(c)]

    def base(x, *columns, tells=()):
        """Share and rows of a rule, None when it may not stand. tells: columns whose values follow from each other here."""
        if any(where(c) in gate["hidden"] for c in tells):
            out_of.update(where(c) for c in tells if where(c) in gate["hidden"])
            return None
        if not enough(x, least) or not _is_number(x.get("share")) or not all(where(c) for c in columns):
            return None
        return {"share": near(x["share"]), "rows": two(x["rows"])}

    def strength(x):
        return round(min(1, max(0, x.get("strength") or 0)), 2)

    def equals(terms):
        """Columns and plain numbers with * between them, else None."""
        for term in terms:
            factors = term[1:] if term[:1] == ["-"] else term
            if any(f != "*" for f in factors[1::2]) or not all(_is_number(f) or where(f) for f in factors[::2]):
                return None
        return terms

    def is_value(c, x):
        return _is_value(gate, where(c), x)

    def add(part, entry):
        if entry:
            out.setdefault(part, []).append(entry)

    def exceptions(x):
        """Where the exceptions of a rule stand: the same tests as for the condition of a rule."""
        e = x.get("exceptions")
        if not e or not enough(e, least) or not _is_number(e.get("share")) or round(e["share"] * e["rows"]) < least:
            return {}
        when = []
        for k in e["when"]:
            if not where(k["column"]):
                return {}
            if "at" in k:
                if not usable(k["column"], k["at"]):
                    return {}
                when.append({"column": k["column"], "at": k["at"]})
            elif not shows(k["column"]) or (limit := _limit(gate, where(k["column"]), k["op"], k["value"])) is None:
                return {}
            else:
                when.append({"column": k["column"], "op": k["op"], "value": limit})
        others = e["share"] * e["rows"] * (1 / e["of_all"] - 1) if e.get("of_all") else 0
        few = .5 <= others < least                          # so few exceptions elsewhere get no figure
        return {"exceptions": {"when": when, "share": near(e["share"]), "rows": two(e["rows"]), "of_all": None if few else near(e.get("of_all") or 0)} | ({"rest_few": True} if few else {})}

    def like(x):
        return {"like": x["like"]} if x.get("like") and where(x["like"]) else {}

    def few_left(all_, kept):
        """Groups of too few rows or persons are left out, and that is said without a figure."""
        place = lambda g: g["at"] if isinstance(g, dict) else g[0]
        return {"rest_few": True} if {place(g) for g in all_} - {place(g) for g in kept} - {None} else {}

    out |= {part: [] for part in ("order", "sums", "running", "same", "categories_numbers", "categories_categories", "nulls_together", "null_when", "rules", "groups")}
    if table is None:
        out = {}
    for part in ("order", "order_when"):
        for x in w.get(part) or []:
            b = base(x, x["first"], x["then"])
            if not b or x["op"] not in OPS or part == "order_when" and not usable(x["when"], x["at"]):
                continue
            entry = {"first": x["first"], "op": x["op"], "then": x["then"], **b}
            both = shows(x["first"]) and shows(x["then"])
            for spread in ("gap_seconds", "ratio"):
                if spread in x:
                    entry[spread] = close_spread(x[spread], x["rows"], least) if both else None
            if x.get("grain") in GRAINS:
                entry["grain"] = x["grain"]
            if by := _gap_by(gate, x.get("gap_by"), entry.get("gap_seconds"), where):
                entry["gap_by"] = by
            if part == "order_when":
                entry |= {"when": x["when"], "at": x["at"], "else": near(x.get("else") or 0)}
            add(part, entry)
    for part in ("sums", "sums_when"):
        for x in w.get(part) or []:
            b = base(x, x["column"], tells=[x["column"], *(f for term in x["equals"] for f in term if f not in ("-", "*") and not _is_number(f))])
            if b and equals(x["equals"]) and (part == "sums" or usable(x["when"], x["at"])):
                add(part, {"column": x["column"], "equals": x["equals"], "text": "", **b, "tolerance": x["tolerance"] if _is_number(x.get("tolerance")) else 0.01}
                    | ({"when": x["when"], "at": x["at"]} if part == "sums_when" else {}) | exceptions(x))
    for x in w.get("running") or []:
        if b := base(x, x["column"], x["adds"], *x["per"], *x["by"], tells=[x["column"], x["adds"]]):
            add("running", {k: x[k] for k in ("column", "adds", "per", "by")} | b | ({"starts_at_zero": bool(x["starts_at_zero"])} if "starts_at_zero" in x else {}))
    for x in w.get("same") or []:
        if b := base(x, x["from"], x["to"]):
            pairs = [[i, j if usable(x["to"], j) else None] for i, j in x["map"] if usable(x["from"], i)] if x.get("map") else None
            add("same", {"from": x["from"], "to": x["to"], **b, "map": pairs or None} | ({"both_ways": bool(x["both_ways"])} if "both_ways" in x else {}) | exceptions(x))
    x = w.get("rank_correlation")
    if x and enough(x, least) and all(where(c) for c in x["columns"]):
        out["rank_correlation"] = {"columns": x["columns"], "matrix": [[round(v, 2) if _is_number(v) else None for v in row] for row in x["matrix"]], "rows": two(x["rows"])}
        if more := [{"column": y["column"], "with": y["with"], "r": round(y["r"], 2), "rows": two(y["rows"])} for y in x.get("further") or [] if where(y["column"]) and where(y["with"]) and enough(y, least) and _is_number(y["r"])]:
            out["rank_correlation"]["further"] = more
        if blocks := [{"columns": y["columns"], **{k: round(y[k], 2) for k in ("low", "median", "high")}} for y in x.get("blocks") or [] if all(where(c) for c in y["columns"]) and all(_is_number(y[k]) for k in ("low", "median", "high"))]:
            out["rank_correlation"]["blocks"] = blocks
    for x in w.get("categories_numbers") or []:
        if shows(x["number"]) and where(x["category"]):
            groups = [{"at": g["at"], "rows": two(g["rows"]), **s} for g in (_owned(gate, g, (where(x["category"]), g["at"])) for g in x["groups"]) if enough(g, least) and usable(x["category"], g["at"]) and (s := close_spread(g, g["rows"], least, ends(x["number"])))]
            add("categories_numbers", groups and {"category": x["category"], "number": x["number"], "strength": strength(x), "groups": groups} | like(x) | few_left(x["groups"], groups))
    for x in w.get("categories_categories") or []:
        if where(x["a"]) and where(x["b"]):
            alone = [gate["alone"].get(where(c), ()) for c in (x["a"], x["b"])]          # one person's rows, not even as "others"
            cells, few = _close_cells(gate, [c for c in x["cells"] if c[0] not in alone[0] and c[1] not in alone[1]], lambda at: usable(x["a"], at), lambda at: usable(x["b"], at))
            add("categories_categories", cells and {"a": x["a"], "b": x["b"], "strength": strength(x), "cells": cells} | ({"rest_few": True} if few or any(c[0] in alone[0] or c[1] in alone[1] for c in x["cells"]) else {}))
    for x in w.get("categories_times") or []:
        if shows(x["time"]) and where(x["category"]):
            parts = lambda g, k, size: [near(v) if round(v * g["rows"]) >= least else 0 for v in g[k]] if g.get(k) and len(g[k]) == size else None
            groups = [{"at": g["at"], "rows": two(g["rows"]), "hour": parts(g, "hour", 24), "weekday": parts(g, "weekday", 7), "month": parts(g, "month", 12)}
                      for g in x["groups"] if usable(x["category"], g["at"]) and enough(_owned(gate, g, (where(x["category"]), g["at"])), least)]
            add("categories_times", groups and {"category": x["category"], "time": x["time"], "strength": strength(x), "groups": groups} | few_left(x["groups"], groups))
    for x in w.get("nulls_together") or []:
        if b := base(x, *x["columns"]):
            add("nulls_together", {"columns": x["columns"], **b})
    for x in w.get("null_when") or []:
        if (b := base(x, x["column"], x["when"])) and usable(x["when"], x["at"]):
            add("null_when", {"column": x["column"], "when": x["when"], "at": x["at"], **b, "else": near(x["else"]) if _is_number(x.get("else")) else None} | like(x))
    for x in w.get("null_shares") or []:
        if where(x["column"]) and where(x["when"]):
            shares = [[at, near(s), two(rows)] for at, s, rows, *owners in x["shares"] if enough({"rows": rows, "owners": owners[0] if owners else None}, least) and usable(x["when"], at)]
            add("null_shares", shares and {"column": x["column"], "when": x["when"], "strength": strength(x), "shares": shares} | like(x) | few_left(x["shares"], shares))
    for x in w.get("rules") or []:
        if (b := base(x, x["column"], x["when"])) and usable(x["when"], x["at"]) and (value := is_value(x["column"], x)):
            add("rules", {"column": x["column"], **value, "when": x["when"], "at": x["at"], **b, "text": ""} | exceptions(x))
    for x in w.get("limits") or []:
        b = base(x, x["column"], x["when"])
        if b and x["op"] in OPS and enough({"rows": x["rows_else"], "owners": x.get("owners_else")}, least) and shows(x["when"]) and (value := is_value(x["column"], x)) and (limit := _limit(gate, where(x["when"]), x["op"], x["value"])) is not None:
            add("limits", {"column": x["column"], **value, "when": x["when"], "op": x["op"], "value": limit, **b, "else": near(x["else"]), "rows_else": two(x["rows_else"]), "text": ""} | exceptions(x))
    for x in w.get("follows") or []:
        if b := base(x, x["column"], x["follows"]):
            add("follows", {"column": x["column"], "follows": x["follows"], **b})
    for x in w.get("durations") or []:
        if (b := base(x, x["column"], x["first"], x["then"], tells=[x["column"], x["first"], x["then"]])) and x.get("unit") in UNITS and x.get("way") in WAYS:
            add("durations", {**{k: x[k] for k in ("column", "first", "then", "unit", "way")}, **b})
    for x in w.get("groups") or []:
        if (b := base(x, *x["columns"])) and x.get("kind") in kinds.KINDS:
            add("groups", {"kind": x["kind"], "columns": x["columns"], **b})
    for x in w.get("bands") or []:
        add("bands", _close_band(gate, x, out.get("order") or [], where, shows, strength(x)))
    for x in w.get("depends") or []:                      # `on` never shows a value: it matters, and no more is said
        if where(x["column"]) and where(x["on"]) and enough(x, least):
            add("depends", {"column": x["column"], "on": x["on"], "strength": strength(x), "rows": two(x["rows"])})
    for x in w.get("always") or []:
        if (b := base(x, x["column"])) and usable(x["column"], x["place"]):
            add("always", {"column": x["column"], "place": x["place"], **b})
    for note in w.get("left_out") or []:                  # the names stand in `further`
        if n := re.match(r"rank correlation of (\d+) more columns", str(note)):
            add("left_out", f"rank correlation of {n[1]} more columns: only the strongest partner is given")
    gate["left_out"] += sorted({f"{t}.{c}: rules that would give it away" for t, c in out_of} - set(gate["left_out"]))
    return out


def _close_band(gate, x, orders, where, shows, strength):
    """All bands or none: a gap between two bands would show the one of few persons. The limits lie inside the closed ends of their number or gap."""
    least, by = gate["least"], x["by"]
    if isinstance(by, dict):
        gap = next((o["gap_seconds"] for o in orders if (o["first"], o["then"]) == (by["first"], by["then"]) and o.get("gap_seconds")), None)
        inside = lambda v: gap and _is_number(v) and gap["ends"][0] < v * 86400 < gap["ends"][1]
        by = {"first": by["first"], "then": by["then"], "unit": "day"} if gap else None
    else:
        by = by if shows(by) else None
        inside = lambda v: _limit(gate, where(by), "<", v) is not None
    if not by or not where(x["column"]) or not all(v is None or inside(v) for g in x["groups"] for v in (g["from"], g["below"])):
        return None
    groups = [_owned(gate, g) for g in x["groups"]]
    if x["measure"] == "share":
        if not (value := _is_value(gate, where(x["column"]), x)) or not all(enough(g, least) and not .5 <= g["share"] * g["rows"] < least for g in groups):
            return None
        shown = [{"share": near(g["share"])} for g in groups]
    else:
        value = {}
        if not shows(x["column"]) or not all(enough(g, 2 * least) for g in groups):
            return None
        low, high = (gate["tables"][where(x["column"])[0]]["columns"][where(x["column"])[1]].get("numbers") or {"ends": [None, None]})["ends"]
        if low is None:
            return None
        shown = [{"median": _rounded(min(max(g["median"], low), high), high - low)} for g in groups]
    return {"column": x["column"], **value, "measure": "share" if x["measure"] == "share" else "median", "by": by, "strength": strength,
            "groups": [{"from": g["from"], "below": g["below"], **v, "rows": two(g["rows"])} for g, v in zip(groups, shown)]}


def _round_limit(v):
    """A limit lies between two real values. A time stays when it is a full hour, else it could be the one of a row."""
    if _is_number(v):
        return v
    if isinstance(v, str) and TIME.fullmatch(v) and re.fullmatch(r"[^T]*(T\d\d:00(:00(\.0+)?)?)?", v):
        return v
    return None


def _grain(share):
    """Half of the last digit of a closed share: so much of it stays unknown."""
    side = min(share, 1 - share)
    return 10 ** (math.floor(math.log10(side)) - 1) / 2 if side > 0 else 0


def _close_cells(gate, cells, a_ok, b_ok):
    """(cells, whether a few rows were left out). Small cells go into [a, null]. When one small cell could be found as total minus the cells shown, a second one goes too."""
    least, rows, behind = gate["least"], {}, {}
    for a, b, share, k, *owners in cells:
        if a is not None and a_ok(a):
            owners = owners[0] if owners else None
            key = (a, b if b is not None and b_ok(b) and enough({"rows": k, "owners": owners}, least) else None)
            old = rows.setdefault(key, [0, 0, []])
            rows[key] = [old[0] + share, old[1] + k, old[2] + [(b, k)]]
            behind[key] = behind.get(key, 0) + (k if owners is None else owners)
    gone = {}              # hidden rows of each line: ("b", place) -> rows
    for (a, b), (_, k, parts) in rows.items():
        if b is None:
            for place, size in parts:
                if place is not None and b_ok(place):
                    gone[place] = gone.get(place, 0) + size
    for axis in (1, 0):
        for line in {key[axis] for key in rows if key[axis] is not None}:
            shown = sorted((k, key, share) for key, (share, k, _) in rows.items() if key[axis] == line and key[1] is not None)
            hidden = gone.get(line, 0) if axis else rows.get((line, None), [0, 0])[1]
            blur = sum(_grain(share) * k / share for k, _, share in shown if share)
            if shown and 0 < hidden < least and blur < hidden:
                k, key, share = shown[0]
                del rows[key]
                old = rows.setdefault((key[0], None), [0, 0, []])
                rows[key[0], None] = [old[0] + share, old[1] + k, old[2] + [(key[1], k)]]
                behind[key[0], None] = behind.get((key[0], None), 0) + behind[key]
    kept = [[a, b, near(share), two(k)] for (a, b), (share, k, _) in rows.items() if k >= least and behind[a, b] >= few_of(least)]
    return kept, len(kept) < len(rows)


# --- between tables, over time ---

def _close_relation(gate, x):
    least = gate["least"]
    (child, *cols), (parent, *keys) = x["from"], x["to"]
    if not all(t in gate["tables"] and set(c) <= set(gate["tables"][t]["columns"]) for t, c in ((child, cols), (parent, keys))):
        return None
    mine, theirs = gate["tables"][child], gate["tables"][parent]
    out = {"from": x["from"], "to": x["to"], "found": near(x["found"]), "orphans": near(x["orphans"]), "nulls": near(x["nulls"]), "rows": two(x["rows"]),
           "per_parent": None, "values_agree": [], "time_order": None, "sums": []}
    if "ignore_case" in x:
        out["ignore_case"] = bool(x["ignore_case"])
    per = x.get("per_parent")
    if per and (closed := close_spread(per, per["parents"], least)):
        out["per_parent"] = {"none": near(per["none"]), "parents": two(per["parents"]), **closed}
        by = [{"category": b["category"], "strength": round(b.get("strength") or 0, 2), "groups": [
            {"at": g["at"], "rows": two(g["rows"]), "none": near(g["none"]), "mean": float(f"{g['mean']:.3g}")} for g in b["groups"]
            if enough(g, least) and g["at"] in gate["usable"].get((parent, b["category"]), ())]} for b in per.get("by") or []]
        for b, whole in zip(by, per.get("by") or []):
            if len(b["groups"]) < sum(g["at"] is not None for g in whole["groups"]):
                b["rest_few"] = True
        if by := [b for b in by if b["groups"]]:
            out["per_parent"]["by"] = by
        if only := [{"filled": y["filled"], "share": near(y["share"]), "rows": two(y["rows"]), "else": near(y["else"])} for y in per.get("only_when") or [] if y["filled"] in theirs["columns"] and enough(y, least)]:
            out["per_parent"]["only_when"] = only
    if mine["small"] or theirs["small"]:
        return out
    hidden = lambda p, c: (parent, p) in gate["hidden"] or (child, c) in gate["hidden"]
    fits = lambda y, p, c: y and enough(y, least) and y[p] in theirs["columns"] and y[c] in mine["columns"]
    figures = lambda y: {"share": near(y["share"]), "rows": two(y["rows"])}
    out["values_agree"] = [{"from": y["from"], "to": y["to"], **figures(y)} for y in x.get("values_agree") or [] if fits(y, "to", "from")]
    out["sums"] = [{"parent": y["parent"], "child": y["child"], "how": y["how"], **figures(y)} for y in x.get("sums") or []
                   if y["how"] in ("sum", "count") and enough(y, least) and not hidden(y["parent"], y["child"]) and y["parent"] in theirs["columns"] and (y["child"] in mine["columns"] or y["how"] == "count" and y["child"] is None)]
    if when := [{"parent": y["parent"], "child": y["child"], "how": "sum", "when": y["when"], "at": y["at"], **figures(y)} for y in x.get("sums_when") or []
                if enough(y, least) and not hidden(y["parent"], y["child"]) and (y["parent"] is None or y["parent"] in theirs["columns"]) and y["child"] in mine["columns"] and y["at"] in gate["usable"].get((parent, y["when"]), ())]:
        out["sums_when"] = when
    y = x.get("time_order")
    if fits(y, "parent", "child"):
        out["time_order"] = {"parent": y["parent"], "child": y["child"], **figures(y)}
        if y.get("gap_seconds") and theirs["columns"][y["parent"]].get("times") and mine["columns"][y["child"]].get("times"):
            out["time_order"]["gap_seconds"] = spread = close_spread(y["gap_seconds"], y["rows"], least)
            place = lambda c: tuple(c) if c[0] in gate["tables"] and c[1] in gate["tables"][c[0]]["columns"] else None
            if by := _gap_by(gate, y.get("gap_by"), spread, place):
                out["time_order"]["gap_by"] = by
        if y.get("grain") in GRAINS:
            out["time_order"]["grain"] = y["grain"]
    if x.get("joined"):
        joined = _close_rules(gate, x["joined"])
        if joined := {k: v for k, v in joined.items() if v}:
            out["joined"] = joined
    return out


def _close_time(gate, t, x):
    least, columns = gate["least"], gate["tables"][t]["columns"]
    if not columns.get(x["column"], {}).get("times") or x["grain"] not in ("day", "month", "year"):
        return None
    period = re.compile(r"\d{4}(-\d\d(-\d\d)?)?")
    low, high = columns[x["column"]]["times"]["ends"]               # beyond them stand only a few rows or persons
    changes = []
    for c in x.get("changes") or []:
        if c["column"] not in columns or not enough(c, least) or not period.fullmatch(c["from"]) or not low[:len(c["from"])] <= c["from"] <= high[:len(c["from"])]:
            continue
        share = c["measure"] in ("share", "nulls")
        if c["measure"] == "share" and c["at"] in gate["usable"][t, c["column"]] or c["measure"] == "nulls" or c["measure"] == "median" and columns[c["column"]].get("numbers"):
            show = near if share else lambda v: float(f"{v:.3g}")
            changes.append({"column": c["column"], "measure": c["measure"]} | ({"at": c["at"]} if c["measure"] == "share" else {})
                           | {"from": c["from"], "before": show(c["before"]), "after": show(c["after"]), "rows": two(c["rows"]), "text": ""})
    season = x.get("season")
    fits = [low[:len(p)] <= p <= high[:len(p)] and enough({"rows": k, "owners": owners[0] if owners else None}, least) for p, k, *owners in x["rows"]]
    if not any(fits):
        return None
    # what is shown begins and ends with a period of enough rows: the period of one single row would be its date
    rows = x["rows"][fits.index(True):len(fits) - fits[::-1].index(True)]
    return {"column": x["column"], "grain": x["grain"], "rows": [[p, two(k) if fit else None] for (p, k, *_), fit in zip(rows, fits[fits.index(True):]) if period.fullmatch(p)],
            "growth_per_year": round(x["growth_per_year"], 2) if _is_number(x.get("growth_per_year")) else None,
            "season": [round(s, 2) for s in season] if season and len(season) == 12 else None, "changes": changes}


# --- sentences, built again from the closed fields ---

def write_texts(profile):
    for t, table in profile["tables"].items():
        _texts_of(profile, table["within"], t)
        for c in (profile["over_time"].get(t) or {}).get("changes") or []:
            what = f"share of {_word(profile, t, c['column'], c['at'])} in" if c["measure"] == "share" else f"{'share of nulls' if c['measure'] == 'nulls' else 'median'} of"
            c["text"] = f"{what} {c['column']} changes from {c['from']}"
    for b in profile["between"]:
        _texts_of(profile, b.get("joined") or {}, None)
    for x in profile.get("totals") or []:
        x["text"] = f"sum of {' * '.join('.'.join(c) for c in x['product'])} over the rows of {x['over']}"


def _word(profile, table, c, at):
    t, name = (table, c) if table else c
    column = profile["tables"][t]["columns"][name]
    value = column["values"][at][0] if column.get("values") and at < len(column["values"]) else None
    if value is not None:
        return str(value).lower() if isinstance(value, bool) else f"{value:.12g}" if isinstance(value, float) else str(value)
    return f"{name}_{at}" if column["type"] == "VARCHAR" else str(at)


def _texts_of(profile, w, table):
    label = lambda c: c if table else ".".join(c)
    word = lambda c, at: _word(profile, table, c, at)
    value = lambda x: word(x["column"], x["place"]) if x.get("place") is not None else str(x["is"]).lower() if isinstance(x["is"], bool) else f"{x['is']:.12g}"
    for part in ("sums", "sums_when"):
        for x in w.get(part) or []:
            text = ""
            for term in x["equals"]:
                minus = term[0] == "-"
                factors = (term[1:] if minus else term)[::2]
                text += (" - " if minus else " + ") + " * ".join(f"{f:.12g}" if _is_number(f) else label(f) for f in factors)
            x["text"] = text[3:] if text.startswith(" + ") else text[1:].replace("- ", "-", 1)
    for x in w.get("rules") or []:
        x["text"] = f"{label(x['column'])} is {value(x)} when {label(x['when'])} is {word(x['when'], x['at'])}"
    for x in w.get("limits") or []:
        x["text"] = f"{label(x['column'])} is {'never ' if x['share'] < .5 else ''}{value(x)} when {label(x['when'])} {x['op']} {x['value']}"


# --- the finished file against the real tables ---

UNITS, WAYS = ("second", "minute", "hour", "day"), ("round", "floor", "calendar", "exact")
NAMES = {"column", "categories", "from", "to", "first", "then", "adds", "per", "by", "category", "number", "time", "follows", "when", "a", "b", "keys", "columns", "equals", "restarts_per",
         "parent", "child", "options", "shows_values_of", "over", "product", "with", "on", "like", "filled"}                                             # these fields hold names of tables and columns
PERIOD = re.compile(r"\d{4}(-\d\d(-\d\d)?)?")
TYPES = re.compile(r"U?(TINY|SMALL|BIG|HUGE)?INT(EGER)?|BIGNUM|FLOAT|DOUBLE|DECIMAL|VARCHAR|BOOLEAN|DATE|TIME|TIMETZ|TIME_NS|TIMESTAMP(TZ)?(_S|_MS|_NS)?|UUID|BLOB|BIT|JSON|GEOMETRY|INTERVAL|VARIANT|STRUCT|MAP|UNION|OTHER|NULL")
FITS = {"kind": kinds.KINDS.__contains__, "why": ("", *kinds.WHY).__contains__, "type": lambda v: close_type(v) == v and TYPES.fullmatch(re.split(r"[ (\[]", v)[0]),
        "hidden": lambda v: v == DOUBT or v in ("values: hidden by option", "values: too few rows or persons") or v.removeprefix("values: kind ") in kinds.KINDS, "rest": "few".__eq__, "part": ("first", "last", "full", "street", "zip").__contains__,
        "unit": UNITS.__contains__, "way": WAYS.__contains__, "grain": GRAINS.__contains__, "measure": ("share", "median", "nulls").__contains__, "op": OPS.__contains__,
        "how": ("sum", "count").__contains__, "language": LANGUAGES.__contains__, "patterns": PATTERN.fullmatch, "made_at": DAY.fullmatch}           # what may stand in a field that no table is asked about
FIXED = {"kind", "unit", "way", "type", "part", "why", "grain", "measure", "op", "how", "language", "made_at", "patterns", "over_time", "ends", "quantiles", "peaks"}     # checked for their shape when closing
WORDS = set("""a after also an and are as asks because behind changes comment could date dates effect enough fewer for from has hold in is keep-values kind lengths median never no nulls of on
only or patterns persons real rows sample shares show shown shows so stand stands such than that the they this times to too top types unknown values was when where with not all read warning free text lengths
fewer kinds hidden by option numbers part measured column few first last full true false 1900 9999 it
rank correlation more strongest partner given""".split())


RULE = r"[-+*<>=]*|-?[\d.:T-]+"


def check_against(con, views, profile):
    """Places of the closed profile where a real value stands that must not: [{"path", "where"}], without the value."""
    names = {n.lower() for t, table in profile["tables"].items() for n in (t, *table["columns"], *(f"{t}.{c}" for c in table["columns"]))}
    texts, numbers, hits = [], [], _rare_ends(con, views, profile)
    for path, value in _walk(profile):
        fields = {k for k in path if isinstance(k, str)}
        last = next(k for k in reversed(path) if isinstance(k, str))
        if isinstance(value, str) and (not FITS[last](value) if last in FITS else last in NAMES and value.lower() not in names | {"*", "-"} and not ("changes" in fields and PERIOD.fullmatch(value))):
            hits.append(path)
            continue
        if path[0] == "tables" and len(path) > 5 and path[4] in ("values", "numbers", "times") and profile["tables"][path[1]]["columns"][path[3]]["kind"] in NEVER:
            hits.append(path)
        elif _home(path) and path[-1] == 0:
            (texts if isinstance(value, str) and path[5] != "odd" else numbers).append((path, value))
        elif isinstance(value, str) and not fields & (FIXED | NAMES) - ({"from", "to", "by", "columns", "per"} if path[-1] in ("text", "comment", "prefix") or "prefix" in fields else set()):
            texts.append((path, value))
        elif _is_number(value) and ("equals" in fields or path[-1] in ("value", "from", "below")) and len(f"{abs(value):.15g}".replace(".", "").strip("0")) >= 4:
            numbers.append((path, value))
    texts += [(p, v) for p, v in _walk(profile) if p[-1] in ("text", "comment") and isinstance(v, str) and (p, v) not in texts]
    hits += _rare_texts(con, views, profile, texts, names) + _rare_numbers(con, views, profile, numbers)
    return [{"path": p, "where": _place(p)} for p in {tuple(h): h for h in hits}.values()]


def _rare_ends(con, views, profile):
    """Ends, peaks and periods beyond which hardly a row stands: they would be the figures of single rows."""
    least, hits = profile["least"], []
    few = few_of(least)
    for t, table in profile["tables"].items():
        checks = []
        for c, x in table["columns"].items():
            q, at = read_sql(c, x), ("tables", t, "columns", c)
            for part in ("numbers", "times"):
                shown = [v for _, v in (x.get(part) or {}).get("quantiles") or []]
                if not shown or all(CLOCK.fullmatch(str(v)) for v in shown):
                    continue
                if x[part]["ends"] != [shown[0], shown[-1]] or not all(_is_number(v) if part == "numbers" else isinstance(v, str) and DAY.fullmatch(v) for v in shown):
                    hits.append((*at, part))
                    continue
                low, high = min(shown), max(shown)
                if part == "numbers":
                    slack = lambda v: .0051 * min(abs(v) or high - low, high - low or abs(v)) + 1e-9            # rounded to three digits
                    checks += [(f"{q}::DOUBLE <= {low + slack(low)!r}", few, (*at, part)), (f"{q}::DOUBLE >= {high - slack(high)!r}", few, (*at, part))]
                else:
                    fine = f"{q} >= DATE '1901-01-01' AND {q} < DATE '2201-01-01' AND {q}::DATE"
                    checks += [(f"{fine} <= DATE {literal(low[:10])}", few, (*at, part)), (f"{fine} >= DATE {literal(high[:10])}", few, (*at, part))]
                    checks += [(f"{q}::DATE = DATE {literal(day)}", least, (*at, part, "peaks", i, 0)) for i, (day, _) in enumerate(x[part].get("peaks") or [])]
        if checks:
            found = con.execute("SELECT " + ", ".join(f"count(*) FILTER ({sql})" for sql, *_ in checks) + f" FROM {views[t]}").fetchone()
            hits += [path for (_, wanted, path), k in zip(checks, found) if k < wanted]
        if (periods := (profile["over_time"].get(t) or {}).get("rows")) and profile["over_time"][t]["column"] in table["columns"]:
            q = read_sql(profile["over_time"][t]["column"], table["columns"][profile["over_time"][t]["column"]])
            held = dict(con.execute(f"SELECT left(({q})::DATE::VARCHAR, {len(periods[0][0])}), count(*) FROM {views[t]} GROUP BY 1").fetchall())
            hits += [("over_time", t, "rows", i, 0) for i, (period, k) in enumerate(periods) if (k is not None or i in (0, len(periods) - 1)) and held.get(period, 0) < least]
    return hits


def _walk(x, path=()):
    if isinstance(x, dict):
        for k, v in x.items():
            yield from _walk(v, (*path, k))
    elif isinstance(x, list):
        for i, v in enumerate(x):
            yield from _walk(v, (*path, i))
    elif x is not None and not isinstance(x, bool):
        yield path, x


def _home(path):
    """(table, column) for a value that is listed in its own column."""
    if path[0] == "tables" and len(path) > 5 and path[2] == "columns" and ("values" in path[4:5] or path[5] in ("spikes", "odd")):
        return path[1], path[3]
    return None


def _place(path):
    return ".".join(str(p) for p in path if not isinstance(p, int) and p not in ("tables", "columns"))


def _grams(text, names, ours=None):
    """All runs of up to eight words of a sentence, without those that only we wrote.

    ours: figures that may stand in a sentence of ours; those of a rule are checked at the rule itself."""
    words = [w.strip(".,;:()'\"") for w in text.split()]
    out = {text} if ours != RULE else set()
    for i in range(len(words)):
        for j in range(i + 1, min(len(words), i + 8) + 1):
            part = words[i:j]
            if any(w and w.lower() not in WORDS and w.lower() not in names and not (ours and re.fullmatch(ours, w)) for w in part):
                out.add(" ".join(part))
    return {g for g in out if len(g) > 1 and g.lower() not in names}


def _rare_texts(con, views, profile, places, names):
    least, wanted = profile["least"], {}
    for path, value in places:
        for g in {value} if _home(path) else _grams(value, names, RULE if path[-1] == "text" else r"\d{1,4}|\d+\.\d+%" if "left_out" in path else None):
            wanted.setdefault(g, []).append(path)
    headings = {n for t, table in profile["tables"].items() for n in (t, *table["columns"])}
    con.execute("CREATE OR REPLACE TEMP TABLE wanted AS SELECT DISTINCT unnest(?::VARCHAR[]) AS v", [[*wanted, *headings]])
    con.execute("CREATE OR REPLACE TEMP TABLE wanted_low AS SELECT DISTINCT lower(trim(v)) AS v FROM wanted")
    held, total, low, private = {}, {}, {}, set()
    for t, view in views.items():
        for c, x in profile["tables"][t]["columns"].items():
            whole = re.fullmatch(r"U?(TINY|SMALL|BIG|HUGE)?INT(EGER)?", x["type"])
            if x["type"] != "VARCHAR" and not (whole and x["kind"] in NO_VALUES):
                continue
            q = f"{quote(c)}::VARCHAR"
            for v, k in con.execute(f"SELECT {q}, count(*) FROM {view} WHERE {q} IN (SELECT v FROM wanted) GROUP BY 1").fetchall():
                held[t, c, v], total[v] = k, total.get(v, 0) + k
                if x["kind"] in PERSONAL - {"address"} | {"key", "uuid"} and (" " in v.strip() or not v.isalpha()):
                    private.add(v)
                    if v in headings and v != c:
                        raise Refused("A table or column is called like a value of a personal column. Names of columns stay in every file: rename it, or look for a missing line with names.")
            for v, k in con.execute(f"SELECT lower(trim({q})), count(*) FROM {view} WHERE lower(trim({q})) IN (SELECT v FROM wanted_low) GROUP BY 1").fetchall():
                low[v] = low.get(v, 0) + k
    hits = []
    for g, paths in wanted.items():
        for path in paths:
            home = _home(path)
            count = held.get((*home, g), 0) if home else total.get(g) or low.get(g.strip().lower())
            if g in private or (home and count < least) or (not home and count is not None and count < least):
                hits.append(path)
    return hits


def _rare_numbers(con, views, profile, places):
    """A listed number must stand in `least` rows of its column; the fixed number of a rule must not be a key or a phone."""
    hits, least = [], profile["least"]
    at_home, others = {}, {}
    for path, value in places:
        if _home(path):
            at_home.setdefault(_home(path), []).append((path, value))
        else:
            others.setdefault(value, []).append(path)
    for (t, c), found in at_home.items():
        q = read_sql(c, profile["tables"][t]["columns"][c])
        checks = ", ".join(f"count(*) FILTER ({q}::DATE = DATE {literal(v)})" if isinstance(v, str) else
                           f"count(*) FILTER (abs({q}::DOUBLE - ({v!r})) <= 1e-9 * greatest(1, abs({v!r})))" for _, v in found)
        for (path, _), k in zip(found, con.execute(f"SELECT {checks} FROM {views[t]}").fetchone()):
            if k < least:
                hits.append(path)
    if others:
        listed = ", ".join(literal(f"{v:.15g}") for v in others)
        for t, view in views.items():
            for c, x in profile["tables"][t]["columns"].items():
                if x["kind"] in PERSONAL | {"key", "id", "code"} and not x["type"].startswith(("DATE", "TIME")):
                    for v, in con.execute(f"SELECT DISTINCT {quote(c)}::VARCHAR FROM {view} WHERE {quote(c)}::VARCHAR IN ({listed})").fetchall():
                        hits += next(paths for w, paths in others.items() if f"{w:.15g}" == v)
    return hits


def take_out(profile, hits):
    """Removes these places. Entries of a list go as a whole, except in `values`, where places must not move."""
    for path in sorted((h["path"] for h in hits), key=lambda p: [str(k).zfill(6) for k in p], reverse=True):
        steps = [profile]
        try:
            for k in path[:-1]:
                steps.append(steps[-1][k])
            steps[-1][path[-1]]
        except (KeyError, IndexError):
            continue                        # went with an earlier one
        if "values" in path[4:5]:
            steps[-1][path[-1]] = None
            continue
        rule = next((i for i, k in enumerate(path) if isinstance(k, int)), None)
        if path[0] in ("cases", "totals"):
            rule = 1
        elif "within" in path or "joined" in path or "changes" in path:
            rule = next(i for i, k in enumerate(path) if isinstance(k, int) and i > max(path.index(w) for w in ("within", "joined", "changes") if w in path))
        if rule is None or "prefix" in path:
            at = path.index("prefix") if "prefix" in path else len(path) - 1
            steps[at][path[at]] = None
        else:
            del steps[rule][path[rule]]


def close_and_check(con, views, profile, options):
    """clean_profile, then the check against the real tables until nothing is found."""
    closed = clean_profile(profile, options)
    for _ in range(6):
        hits = check_against(con, views, closed)
        if not hits:
            tried = sum(c["distinct"] for t in profile["tables"].values() for c in t["columns"].values() if c["type"] == "VARCHAR")
            closed["shows_values_of"] = _shown(closed)
            closed["checked"] = {"against_real_data": True, "text_values_tried": two(tried)}
            return closed
        take_out(closed, hits)
        closed["left_out"] += sorted({f"{h['where']}: taken out, a rare real value stood there" for h in hits if h["path"][0] != "left_out"} - set(closed["left_out"]))
        write_texts(closed)
    raise Refused("The profile still holds rare real values after the last check. It was not written.")
