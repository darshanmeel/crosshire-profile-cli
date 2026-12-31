"""Two pages to read: the profile, and the result of a check. One file each, no script, no request to the network."""
from datetime import datetime
from html import escape

from .ask import key_words, summary
from .facts import also_words, facts, faults, few_rows, number, once, percent, plain_facts, shares_of
from .label import CHECKED, label_of, lines

STYLE = """
:root{--bg:#fbfbf9;--card:#fff;--ink:#1f2428;--soft:#5d666e;--line:#dfe2e0;--mark:#2b6e8f;--mark2:#a9cbd9;--good:#2c7a4b;--mid:#8a6100;--bad:#b3261e;color-scheme:light dark}
@media(prefers-color-scheme:dark){:root{--bg:#15181b;--card:#1d2125;--ink:#e6e8ea;--soft:#a2abb3;--line:#343a40;--mark:#7fbcd8;--mark2:#33586a;--good:#7cc99a;--mid:#e0b65a;--bad:#ff8f86}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.5 system-ui,sans-serif}
main{max-width:1080px;margin:0 auto;padding:28px 20px 80px}h1{font-size:28px;line-height:1.2;margin:0 0 8px}h2{font-size:21px;margin:44px 0 10px}h3{font-size:17px;margin:26px 0 8px}
p{margin:6px 0;max-width:75ch}.soft{color:var(--soft)}.small{font-size:14px}a{color:var(--mark)}nav{margin:14px 0}nav a{margin-right:14px}
.banner{border:1px solid var(--line);border-left:6px solid var(--good);background:var(--card);padding:12px 16px;margin:16px 0}.banner.bad{border-left-color:var(--bad)}.banner.bad b{color:var(--bad)}
.wide{overflow-x:auto;background:var(--card);border:1px solid var(--line);border-radius:6px}table{border-collapse:collapse;width:100%;font-size:14px}
th,td{text-align:left;padding:7px 10px;border-top:1px solid var(--line);vertical-align:top;overflow-wrap:break-word}thead th.n{text-align:right}thead th{border-top:0;color:var(--soft);font-weight:600;white-space:nowrap}td.n{text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums}
details{background:var(--card);border:1px solid var(--line);border-radius:6px;margin:8px 0;padding:8px 14px}summary{cursor:pointer;font-weight:600}details .wide{border:0;margin:6px -14px 0}
ul{padding-left:20px;margin:6px 0}li{margin:5px 0;overflow-wrap:anywhere}svg{display:block;max-width:100%}svg text{fill:var(--ink);font:13px system-ui,sans-serif}svg .soft{fill:var(--soft)}
.good{color:var(--good)}.mid{color:var(--mid)}.bad{color:var(--bad)}code{font:13px ui-monospace,monospace;overflow-wrap:anywhere}
"""
E = lambda x: escape(str(x), quote=True)


def page(title, body):
    return (f'<!doctype html>\n<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f"<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; style-src 'unsafe-inline'\"><title>{E(title)}</title><style>{STYLE}</style></head><body><main>{body}</main></body></html>\n")


def grid(head, rows):
    """rows hold ready HTML; a cell of the form ('n', text) stands right."""
    cell = lambda c: f'<td class="n">{c[1]}</td>' if isinstance(c, tuple) else f"<td>{c}</td>"
    right = [isinstance(c, tuple) for c in rows[0]] if rows else [False] * len(head)
    return f'<div class="wide"><table><thead><tr>{"".join(f"<th{' class=n' * r}>{E(h)}</th>" for h, r in zip(head, right))}</tr></thead><tbody>' + "".join(f"<tr>{''.join(map(cell, r))}</tr>" for r in rows) + "</tbody></table></div>"


# --- small drawings ---

def bars(values, label, width=150, height=26):
    top = max(values, default=0) or 1
    step = width / max(len(values), 1)
    return (f'<svg width="{width}" height="{height}" viewBox="0 0 {width} {height}" role="img" aria-label="{E(label)}">'
            + "".join(f'<rect x="{i * step:.1f}" y="{height - max(v / top * height, .8 if v else 0):.1f}" width="{max(step - 1, .8):.1f}" height="{max(v / top * height, .8 if v else 0):.1f}" fill="var(--mark)"/>' for i, v in enumerate(values)) + "</svg>")


def as_number(v):
    return v if isinstance(v, (int, float)) else datetime.fromisoformat(v).timestamp() if len(v) > 8 else 0.


def spread_drawing(spread, label):
    """The share of rows in 24 equal steps between the 1 % and the 99 % point."""
    points = [(p, as_number(v)) for p, v in spread["quantiles"] if .01 <= p <= .99]
    low, high = points[0][1], points[-1][1]
    if high <= low:
        return ""

    def below(x):
        share = points[0][0]
        for (p, a), (q, b) in zip(points, points[1:]):
            if x >= b:
                share = q
            elif x > a:
                share = p + (q - p) * (x - a) / (b - a)
                break
        return share
    edges = [below(low + (high - low) * i / 24) for i in range(25)]
    edges[0] = 0
    return bars([max(b - a, 0) for a, b in zip(edges, edges[1:])], f"Spread of {label}")


def shares_drawing(shares, label):
    x, out = 0., ""
    for i, s in enumerate(shares[:8]):
        out += f'<rect x="{x * 150:.1f}" y="5" width="{max(s * 150 - 1, .5):.1f}" height="16" fill="var(--mark)" opacity="{max(1 - i * .12, .2):.2f}"/>'
        x += s
    return f'<svg width="150" height="26" viewBox="0 0 150 26" role="img" aria-label="Shares of {E(label)}"><rect x="0" y="5" width="150" height="16" fill="var(--line)"/>{out}</svg>'


def drawing(name, c):
    if shares_of(c):
        return shares_drawing(shares_of(c), name)
    for part in ("numbers", "times"):
        if (c.get(part) or {}).get("quantiles"):
            return spread_drawing(c[part], name)
    return ""


def relations_drawing(profile):
    """Parents on the left, children to the right of all their parents."""
    links = [(b["from"][0], b["to"][0], " + ".join(b["from"][1:]), b) for b in profile.get("between") or []]
    linked = [t for t in profile["tables"] if any(t in x[:2] for x in links)]
    if not links or len(linked) > 40:
        return ""
    level = dict.fromkeys(linked, 0)
    for _ in linked:                                          # a circle of relations ends after as many rounds as there are tables
        for child, parent, *_ in links:
            if child != parent and level[child] <= level[parent] < len(linked) - 1:
                level[child] = level[parent] + 1
    for t in linked:                                          # a parent stands beside its nearest child, so that lines pass few boxes
        kids = [level[c] for c, p, *_ in links if p == t and level[c] > level[t]]
        if kids and not any(c == t and p != t for c, p, *_ in links):
            level[t] = min(kids) - 1
    order = {l: i for i, l in enumerate(sorted(set(level.values())))}
    columns = [[t for t in linked if order[level[t]] == i] for i in range(len(order))]
    wide, gap = 180, 90
    width, height = len(columns) * (wide + gap) - gap + 4, max(map(len, columns)) * 78 + 10
    place = {t: (i * (wide + gap) + 2, (height - len(col) * 78) / 2 + j * 78 + 12) for i, col in enumerate(columns) for j, t in enumerate(col)}
    out = ""
    for child, parent, key, b in links:
        (x1, y1), (x2, y2) = place[parent], place[child]
        said = f"{child}.{key} points to {parent}, {percent(b['found'])} found, {percent(b['orphans'])} orphans"
        if child == parent:
            path = f"M{x1 + wide - 40},{y1} c0,-16 30,-16 30,0"
        else:
            a, z = (x1 + wide, x2) if x2 > x1 else (x1, x2 + wide)
            path = f"M{a},{y1 + 24} C{(a + z) / 2:.0f},{y1 + 24} {(a + z) / 2:.0f},{y2 + 24} {z},{y2 + 24}"
        out += f'<path d="{path}" fill="none" stroke="var(--mark)" stroke-width="1.5"{" stroke-dasharray=\"5 4\"" if b["orphans"] else ""}><title>{E(said)}</title></path>'
    for t, (x, y) in place.items():
        name = t if len(t) <= 21 else t[:20] + "…"
        out += f'<rect x="{x}" y="{y}" width="{wide}" height="48" rx="5" fill="var(--card)" stroke="var(--line)"/><text x="{x + 10}" y="{y + 20}" font-weight="600">{E(name)}</text><text class="soft" x="{x + 10}" y="{y + 38}">{number(profile["tables"][t]["rows"])} rows</text>'
    return (f'<div class="wide" style="padding:10px"><svg width="{width}" height="{height}" viewBox="0 0 {width} {height}" style="max-width:none" role="img" aria-label="Relations between the tables">{out}</svg></div>'
            '<p class="soft small">Parents on the left, tables that point to them on the right. A dashed line has orphans: rows whose parent is missing.</p>')


# --- the profile ---

def rule_list(found, limit=None):
    out = ""
    for f in found[:limit]:
        figures = ([percent(f["share"])] if f["share"] is not None and f["sort"] != "relation" else []) + ([f"{number(f['rows'])} rows"] if f["rows"] else [])
        more = "".join(f'<div class="soft small">{E(d)}</div>' for d in f["details"][:12] + ([also_words(f)] if f.get("also") else []))
        out += f"<li>{E(f['text'])} <span class=\"soft\">({E(' of '.join(figures))})</span>{more}</li>" if figures else f"<li>{E(f['text'])}{more}</li>"
    return f"<ul>{out}</ul>"


def profile_page(profile):
    tables, closed = profile["tables"], profile.get("anonymized")
    found, wrong = once(profile, facts(profile)), faults(profile)
    ids = {t: f"t{i}" for i, t in enumerate(tables)}
    names = ", ".join(list(tables)[:4]) + (" …" if len(tables) > 4 else "")
    if closed:
        label = label_of(profile)
        banner = (f'<div class="banner{" bad" * (label["state"] != CHECKED)}"><b>{E(label["state"])}</b>: {E(" ".join([label["text"], *lines(label)[1:]]))} No row, and only values that stand in at least {profile["least"]} rows. '
                  + (f"Real texts of these columns stand here, read through them for names before you hand it out: {E(', '.join(shown))}. " if (shown := profile.get("shows_values_of")) else "") +
                  "This is not formal differential privacy: a rare combination can still say something about a small group.</div>")
    else:
        banner = '<div class="banner bad"><b>NOT ANONYMISED: REAL VALUES INSIDE.</b> This page and its file stay where the data is. For a version to hand out: <code>python -m profiler profile &lt;tables&gt; --anonymize -o closed.profile.json</code></div>'
    body = f"<h1>Profile of {len(tables)} tables</h1><p class='soft'>{E(names)} · measured on {E(profile.get('made_at', 'an unknown day'))}"
    sample = (profile.get("options") or {}).get("sample")
    body += (f" · from a sample of {number(sample)} rows per table" if sample else "") + f"</p>{banner}"
    body += '<nav><a href="#rules">Rules</a><a href="#relations">Relations</a><a href="#tables">Tables</a><a href="#faults">Faults</a><a href="#left">Left out</a></nav>'
    body += "<h2>In short</h2>" + grid(["Table", "Rows", "Columns", "Key", "Rules", "Faults"], [[f'<a href="#{ids[t]}">{E(t)}</a>', ("n", number(i["rows"])), ("n", len(i["columns"])), E(key_words(i) if i.get("keys") else "none found"),
                                       ("n", sum(t in f["tables"] for f in found)), ("n", sum(f["table"] == t for f in wrong))] for t, i in tables.items()])
    body += '<h2 id="rules">The strongest rules</h2>' + (rule_list([f for f in found if f["sort"] not in ("relation", "key")], 15) if found else "<p>None found.</p>")
    body += f'<p class="soft small">All {len(found)} rules stand with their tables below.</p>' if len(found) > 15 else ""
    links = [f for f in found if f["sort"] == "relation"]
    body += '<h2 id="relations">Relations</h2>' + (relations_drawing(profile) + rule_list(links) if links else "<p>None found.</p>")
    body += '<h2 id="tables">Tables</h2>'
    for t, info in tables.items():
        body += f'<h3 id="{ids[t]}">{E(t)}</h3><p class="soft">{number(info["rows"])} rows' + (f", {number(info['duplicate_rows'])} of them full copies" if info.get("duplicate_rows") else "") + (". Small table: only types, kinds, shares and patterns" if info.get("small") else "") + "</p>"
        body += f"<p>{E(info['comment'])}</p>" if info.get("comment") else ""
        body += "".join(f'<p class="small">{E(x)}</p>' for x in plain_facts(profile, t))
        months = [(m, k) for m, k, *_ in ((profile.get("over_time") or {}).get(t) or {}).get("rows") or []]
        if len(months) > 2:
            body += bars([k or 0 for _, k in months], f"Rows of {t} from {months[0][0]} to {months[-1][0]}", 480, 44) + f'<p class="soft small">Rows by {E(profile["over_time"][t]["column"])}, {E(months[0][0])} to {E(months[-1][0])}</p>'
        rows = []
        for name, c in info["columns"].items():
            hidden = f'<div class="soft small">{E("not shown: " + "; ".join(map(str, c["hidden"])))}</div>' if c.get("hidden") else ""
            note = f'<div class="small">{E(c["comment"])}</div>' if c.get("comment") else ""
            rows.append([f"<b>{E(name)}</b>{note}", f"{E(c['type'])}<div class='soft small'>{E(c['kind'])}</div>", ("n", percent(c.get("nulls"))), ("n", number(c.get("distinct"))), drawing(name, c), E(summary(name, c, info["rows"], few_rows(profile))) + hidden])
        body += grid(["Column", "Type, kind", "Null", "Different", "Spread", "In words"], rows)
        mine = [f for f in found if t in f["tables"]]
        if mine:
            body += f"<details><summary>{len(mine)} rules of {E(t)}</summary>{rule_list(mine)}</details>"
    body += '<h2 id="faults">Faults and oddities</h2>' + (grid(["Where", "Share", "What"], [[E(f["table"] + ("." + f["column"] if f["column"] else "")), ("n", percent(f["share"])), E(f["text"])] for f in wrong]) if wrong else "<p>None found.</p>")
    left = profile.get("left_out") or []
    body += '<h2 id="left">Left out</h2>' + (f"<details><summary>{len(left)} things are not in this profile, on purpose</summary><ul>{''.join(f'<li>{E(x)}</li>' for x in left)}</ul></details>" if left else "<p>Nothing.</p>")
    return page(f"Profile: {names}", body)


# --- the check ---

TONE = {"very close": "good", "close": "mid", "differs": "bad"}


def said(word):
    return f'<span class="{TONE[word]}">{word}</span>'


def figure(x, share):
    return "" if x is None else E(x) if isinstance(x, str) else percent(x) if share else number(x)


WAYS = {"kept": ("unchanged", True), "category": ("frequent words stay, rare ones become \"other\"", True), "number as text": ("unchanged number", True), "place": ("rounded to about 100 km", True),
        "hidden": ("emptied, or a code for each value", False), "code": ("a code for each value", False), "number code": ("another number for each value", False), "uuid": ("another id for each value", False),
        "moved": ("moved by a secret number of days, the time of the day stays", False), "moved as text": ("moved by a secret number of days", False), "moved as number": ("moved by a secret time", False),
        "follows": ("worked out again from the moved date", False), "name": ("an invented name", False), "mail": ("an invented mail", False), "phone": ("an invented phone", False), "iban": ("an invented bank number", False),
        "ip": ("an invented address", False), "address": ("an invented address", False), "house": ("another house number", False), "text": ("filler words of the same length", False), "url": ("an invented address", False),
        "blank": ("emptied", False), "given": ("replaced by the links file", False)}


def copy_page(label, ways, bands, without, groups, notes, rows):
    """One page for the person who lets a copy go: each column, what the check found, what stays a risk, and a place to sign."""
    ok = label["state"] == CHECKED
    first, *more = lines(label)
    body = f"<h1>Anonymised copy: what was done</h1><div class=\"banner{'' if ok else ' bad'}\"><b>{E(first)}</b></div>"
    body += "<ul>" + "".join(f"<li>{E(x)}</li>" for x in more) + "</ul>" if more else ""
    body += f'<p class="soft">Made on {datetime.now():%Y-%m-%d %H:%M}. No value stands here, only names of columns and figures.</p>'
    body += "<h2>Each column</h2><p><b>Look at the lines with real values:</b> are these columns fine for the reader of the copy?</p>"
    for t, cols in ways.items():
        found = []
        for c, way in cols.items():
            what, stays = WAYS.get(way, (way, True))
            if (t, c) in bands:
                what, stays = f"made coarser ({bands[t, c]}), then: {what}", way in ("kept", "category")
            found.append((not stays, [E(c), E(what), '<span class="mid">yes</span>' if stays else "no"]))
        body += f"<h3>{E(t)}, {number(rows.get(t, 0))} rows</h3>" + grid(["Column", "What was done", "Real values stay"], [x for _, x in sorted(found, key=lambda x: x[0])])
    if without:
        body += f"<h2>Left out</h2><p>{E(', '.join(sorted('.'.join(x) for x in without)))}</p>"
    if notes:
        body += "<h2>What to know</h2><ul>" + "".join(f"<li>{E(x)}</li>" for x in notes) + "</ul>"
    risks = ["Each row still belongs to a real person. By law such data usually stays personal data.", "Who knows a fact already, such as a fee or the day of one event, can still find a person by it."]
    risks += [f"The groups were counted by {', '.join(g['columns'])} in {g['table']} only. Another column, or the rows of another table, can still tell persons apart." for g in groups]
    if not groups:
        risks.append("Small groups were not looked at: somebody can stand out by age, place and gender together. --k 5 --by age,postcode,gender takes care of it.")
    body += "<h2>What stays a risk</h2><ul>" + "".join(f"<li>{E(x)}</li>" for x in risks) + "</ul>"
    body += "<h2>Decision</h2>" + grid(["Who gets it, and what for", "Until when", "Name", "Date and signature"], [["<br><br><br>"] * 4])
    return page("Anonymised copy: what was done", body)


def check_page(result):
    ok = result["passed"]
    body = f"<h1>Check of the {E(result['what'])}</h1><div class=\"banner{'' if ok else ' bad'}\"><b>{'Passed' if ok else 'Not passed'}.</b> {E(result['verdict'])}</div>"
    body += "<p>Only figures and names of columns stand here. Categories are named by their place: channel_0 is the most frequent value of channel.</p>"
    if result.get("note"):
        body += f"<p><b>{E(result['note'])}</b></p>"
    names = {"tables": "Tables, columns and types", "columns": "Each column", "pairs": "Pairs of columns", "relations": "Relations", "rules": "Rules", "over time": "Over time", "useful": "Queries and small models"}
    body += "<h2>In short</h2>" + grid(["What", "Result", "Very close", "Close", "Differs"], [[E(names.get(g, g)), said(s["word"]), ("n", s["very_close"]), ("n", s["close"]), ("n", s["differs"])] for g, s in result["summary"].items()])
    body += "<h3>Rows</h3>" + grid(["Table", "Real", "Compared"], [[E(t), ("n", number(n["real"])), ("n", number(n["made"]) if n["made"] is not None else "missing")] for t, n in result["tables"].items()])
    if result["most_different"]:
        body += "<h2>What differs most</h2><ul>" + "".join(f"<li>{E(x)}</li>" for x in result["most_different"]) + "</ul>"
    body += "<h2>Safe</h2><p>Are real rows or personal values found again, more often than chance explains?</p>"
    rows = sorted(result["safe"], key=lambda s: s["passed"])
    body += grid(["Result", "Where", "What", "Found"], [['<span class="good">passed</span>' if s["passed"] else '<span class="bad">FOUND AGAIN</span>', E(".".join([s["table"], *s["columns"]])), E(s["what"]), E(s["text"])] for s in rows]) if rows else "<p>Nothing personal to try.</p>"
    if "small_groups" in result:
        body += "<h3>Small groups in the copy</h3><p>These rows stand out by one or two columns and can be recognised without a name.</p>"
        body += grid(["Table", "Columns", "Groups", "Rows"], [[E(g["table"]), E(" and ".join(g["columns"])), ("n", number(g["groups"])), ("n", number(g["rows"]))] for g in result["small_groups"]]) if result["small_groups"] else "<p>None found in the columns tried.</p>"
    if result["useful"]:
        body += "<h2>Useful</h2><p>The same query on both sides.</p>"
        show = lambda xs: E(" · ".join("none" if x is None else number(x) for x in xs))
        body += grid(["Result", "Table", "Question", "Real", "Compared"], [[said(u["word"]), E(u["table"]), E(u["question"]) + (f"<details><summary class='small'>SQL</summary><code>{E(u['sql'])}</code></details>" if u["sql"] else ""), show(u["real"]), show(u["made"])] for u in result["useful"]])
    body += "<h2>Alike</h2>"
    for g in names:
        items = sorted((i for i in result["alike"] if i["group"] == g), key=lambda i: -["very close", "close", "differs"].index(i["word"]))
        if items:
            share = lambda i: isinstance(i["real"], float) and isinstance(i["made"], float) and 0 <= min(i["real"], i["made"]) and max(i["real"], i["made"]) <= 1 and i["group"] != "pairs"
            body += f"<details><summary>{E(names[g])}: {len(items)} comparisons</summary>" + grid(["Result", "Where", "What", "Real", "Compared", "Distance"], [
                [said(i["word"]), E(i["table"] + ("." + " and ".join(i["columns"]) if i["columns"] else "")), E(i["text"] or i["measure"]), ("n", figure(i["real"], share(i))), ("n", figure(i["made"], share(i))), ("n", figure(i["distance"], False))] for i in items]) + "</details>"
    if result.get("lost"):
        body += f"<h2>Lost on purpose</h2><details><summary>{len(result['lost'])} rules that the {E(result['what'])} cannot keep</summary><ul>" + "".join(f"<li>{E(x)}</li>" for x in result["lost"]) + "</ul></details>"
    body += "<h2>What is not kept, and not tested</h2><ul>" + "".join(f"<li>{E(x)}</li>" for x in result["not_kept"]) + "</ul>"
    s = result["samples"]
    body += f'<p class="soft small">Spreads and pairs: up to {number(s["spreads and pairs"])} rows of each table. Nearest rows: {number(s["nearest rows"])} rows, searched in {number(s["searched in"])} real rows, so a changed copy of a real row can stay unseen in a bigger table. Names in free text: the first {number(s["free text"])} texts. Faults, relations, rules and equal rows: all rows.</p>'
    if s.get("rules left out"):
        body += f'<p class="soft small">{number(s["rules left out"])} weaker rules were not tried.</p>'
    return page(f"Check of the {result['what']}", body)
