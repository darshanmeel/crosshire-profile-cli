"""Random draws that need no memory: every draw is worked out from the number of its row.

So any row of any table can be made again at any time, and the same seed gives the same rows
whatever the size of a batch.
"""
import hashlib
import math

import numpy as np

_grid = np.linspace(-8, 8, 4097)
_below = np.array([0.5 * math.erfc(-x / math.sqrt(2)) for x in _grid])


def key(*names):
    """A number for a name, such as (seed, table, column, use)."""
    return int.from_bytes(hashlib.blake2b(repr(names).encode(), digest_size=8).digest(), "little")


def mix(ids, k):
    """64 random bits for each number (splitmix64)."""
    x = ids.astype(np.uint64) * np.uint64(0x9E3779B97F4A7C15) + np.uint64(k)
    for shift, factor in ((30, 0xBF58476D1CE4E5B9), (27, 0x94D049BB133111EB), (31, 0x9E3779B97F4A7C15), (29, 1)):
        x = (x ^ (x >> np.uint64(shift))) * np.uint64(factor)
    return x


def uniform(ids, k):
    return ((mix(ids, k) >> np.uint64(12)).astype(np.float64) + 0.5) / 2.0 ** 52


def bell(p):
    """0..1 to a normal value; `share` is the way back."""
    return np.interp(p, _below, _grid)


def share(z):
    x = np.clip((z + 8) * 256, 0, 4095.999)
    i = x.astype(np.int64)
    return _below[i] + (x - i) * (_below[i + 1] - _below[i])


def shuffle(x, n, k, back=False):
    """Another order of 0..n-1 without a list of it: a Feistel network, repeated until the result is below n."""
    if n < 2:
        return x.copy()
    half = np.uint64((max(2, int(n - 1).bit_length()) + 1) // 2)
    mask = np.uint64((1 << int(half)) - 1)
    out, todo = x.astype(np.uint64), np.arange(len(x))
    while len(todo):
        v = out[todo]
        left, right = v >> half, v & mask
        for r in range(4):
            if back:
                left, right = right ^ (mix(left, k + 3 - r) & mask), left
            else:
                left, right = right, left ^ (mix(right, k + r) & mask)
        v = (left << half) | right
        out[todo] = v
        todo = todo[v >= np.uint64(n)]
    return out.astype(np.int64)


def curve(spread, spikes=()):
    """Places p and values x of a spread, for np.interp(u, p, x). A spike becomes a flat part as wide as its share."""
    points = [(p, float(v)) for p, v in spread["quantiles"]]
    for value, part in sorted(spikes, key=lambda s: -s[1]):
        value = float(value)
        low = max((p for p, x in points if x < value), default=0.0)
        high = min((p for p, x in points if x > value), default=1.0)
        flat = [p for p, x in points if x == value]
        if high - low < part:
            middle = (flat[0] + flat[-1]) / 2 if flat else (low + high) / 2
            low, high = max(0.0, min(middle - part / 2, 1 - part)), min(1.0, max(middle + part / 2, part))
        x_low, x_high = (max((x for _, x in points if x < value), default=value), min((x for _, x in points if x > value), default=value))
        lean = 0.5 if x_high == x_low else (value - x_low) / (x_high - x_low)
        start = low + (high - low - part) * lean
        if flat:
            start = min(max(start, flat[-1] - part), flat[0]) if flat[-1] - flat[0] <= part else flat[0]
        end = max(start + part, flat[-1] if flat else 0)
        points = sorted([(p, x) for p, x in points if not start < p < end and x != value] + [(start, value), (end, value)])
    p, x = np.array(points).T
    return p, np.maximum.accumulate(x)


def at(u, line):
    """Values of a curve. Far tails of positive numbers are drawn in logarithms, a straight line would be far too heavy."""
    p, x = line
    if x[0] > 0 and x[-1] > 20 * x[len(x) // 2]:
        return np.exp(np.interp(u, p, np.log(x)))
    return np.interp(u, p, x)


def rank_of(v, line):
    """The way back: which share of the rows lies below; the middle where a value fills a range."""
    p, x = line
    known, first = np.unique(x, return_index=True)
    last = np.append(first[1:], len(x)) - 1
    v = v.astype(float)
    return (np.interp(v, known, p[first]) + np.interp(v, known, p[last])) / 2


def steps(spread):
    """Share of rows up to and with a value: (values, shares), values without repeats."""
    p, x = np.array([(p, float(v)) for p, v in spread["quantiles"]]).T
    known, first = np.unique(x, return_index=True)
    top = p[np.append(first[1:], len(x)) - 1]
    top[0] = max(top[0], 0.0005)
    return known, top


def sizes(spread, parents, rows):
    """Children of parents that are sorted by the number of their children: a curve of starts, start(parents) = rows."""
    parents = min(parents, rows)
    if not parents:
        return np.array([0.0, 1.0]), np.array([0.0, 0.0])
    p = np.linspace(0, 1, 4001)
    grid = (p[1:] + p[:-1]) / 2
    each = np.maximum(1, at(grid, curve(spread))) if spread and spread.get("quantiles") else np.ones(4000)
    more = each - 1
    wanted = rows / parents - 1
    each = 1 + (more * wanted / more.mean() if more.mean() > 0 else np.full(4000, wanted))
    total = np.append(0, np.cumsum(each))
    return p * parents, total * rows / total[-1]


def start(rank, line):
    return np.floor(np.interp(rank, *line) + 1e-6).astype(np.int64)


def rank_at(slot, line):
    """The parent (by rank) in whose range a slot lies."""
    ranks, starts = line
    rank = np.minimum(np.interp(slot + 0.5, starts, ranks).astype(np.int64), int(ranks[-1]) - 1)
    while (wrong := start(rank + 1, line) <= slot).any():
        rank = rank + wrong
    while (wrong := start(rank, line) > slot).any():
        rank = rank - wrong
    return rank
