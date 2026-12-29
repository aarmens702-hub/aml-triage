"""Deterministic shape checks for ``pattern`` claims (claims-first drafts, docs/claims.md).

A pattern claim names a typology, the records it rests on and ``k``, the size of the shape. Code
measures the shape of those records' money-flow graph (one directed edge per record, sender to
receiver) and the claim passes only when the shape holds and the measured size is at least ``k``.
No model is involved.

- fan-out: one sender; k = distinct receivers (at least 3).
- fan-in: one receiver; k = distinct senders (at least 3).
- gather-scatter: a hub that every record pays into or out of; k = min(senders in, receivers
  out) (at least 2).
- scatter-gather: one source -> intermediaries -> one sink; k = intermediaries with both legs
  (at least 2).
- bipartite: senders and receivers are disjoint groups; k = the smaller group (at least 2).
- stacked-layering: layers A -> B -> C, every record one layer forward; k = the smallest layer
  (at least 2), with at least 3 layers.
- cycle: a directed cycle; k = the longest simple cycle, in accounts (at least 2).
- random: an acyclic chain of hops; k = the longest simple path, in accounts (at least 3).
- none / unsure: no shape is claimed; k = 0.

The cycle and path searches are bounded (``MAX_STEPS`` expansions); a graph too large to search
is reported as not measured, which fails the claim (fail closed).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass

MIN_FAN = 3
MIN_GROUP = 2
MIN_CYCLE = 2
MIN_CHAIN = 3
MIN_LAYERS = 3
MAX_STEPS = 20000
NO_SHAPE = frozenset({"none", "unsure"})

Edge = tuple[str, str]


@dataclass(frozen=True)
class Shape:
    holds: bool  # do the records form this typology's shape (at its minimum size)?
    k: int  # the measured size (table above)
    detail: str  # a short, code-written description for the issue text
    measured: bool = True  # False when the search hit MAX_STEPS


def _nodes(edges: set[Edge]) -> set[str]:
    return {a for e in edges for a in e}


def _fan_out(edges: set[Edge]) -> Shape:
    srcs = {s for s, _ in edges}
    if len(srcs) != 1:
        return Shape(False, 0, f"{len(srcs)} senders (fan-out needs one)")
    (src,) = srcs
    k = len({d for _, d in edges} - {src})
    return Shape(k >= MIN_FAN, k, f"one sender, {k} distinct receivers")


def _fan_in(edges: set[Edge]) -> Shape:
    dsts = {d for _, d in edges}
    if len(dsts) != 1:
        return Shape(False, 0, f"{len(dsts)} receivers (fan-in needs one)")
    (dst,) = dsts
    k = len({s for s, _ in edges} - {dst})
    return Shape(k >= MIN_FAN, k, f"one receiver, {k} distinct senders")


def _gather_scatter(edges: set[Edge]) -> Shape:
    best = Shape(False, 0, "no account that every record pays into or out of")
    for h in sorted(_nodes(edges)):
        if not all(h in e for e in edges):
            continue
        n_in = len({s for s, d in edges if d == h and s != h})
        n_out = len({d for s, d in edges if s == h and d != h})
        k = min(n_in, n_out)
        if k > best.k:
            best = Shape(k >= MIN_GROUP, k, f"hub with {n_in} senders in and {n_out} receivers out")
    return best


def _scatter_gather(edges: set[Edge]) -> Shape:
    best = Shape(False, 0, "no source -> intermediaries -> sink structure")
    nodes = sorted(_nodes(edges))
    for s in nodes:
        for t in nodes:
            if s == t:
                continue
            mids_in = {d for a, d in edges if a == s}
            mids_out = {a for a, d in edges if d == t}
            legal = ((a == s and d not in (s, t)) or (d == t and a not in (s, t)) for a, d in edges)
            if not all(legal):
                continue
            k = len(mids_in & mids_out)
            if k > best.k:
                best = Shape(k >= MIN_GROUP, k, f"one source, {k} intermediaries, one sink")
    return best


def _bipartite(edges: set[Edge]) -> Shape:
    srcs, dsts = {s for s, _ in edges}, {d for _, d in edges}
    if srcs & dsts:
        return Shape(False, 0, "an account both sends and receives (not two groups)")
    k = min(len(srcs), len(dsts))
    return Shape(k >= MIN_GROUP, k, f"{len(srcs)} senders -> {len(dsts)} receivers")


def _layers(edges: set[Edge]) -> dict[str, int] | None:
    """Longest-path layer of each account, or None when the graph has a cycle."""
    out: dict[str, set[str]] = defaultdict(set)
    indeg: dict[str, int] = {n: 0 for n in _nodes(edges)}
    for s, d in edges:
        out[s].add(d)
        indeg[d] += 1
    layer = {n: 0 for n in indeg}
    queue = sorted(n for n, k in indeg.items() if k == 0)
    seen = 0
    while queue:
        n = queue.pop()
        seen += 1
        for d in out[n]:
            layer[d] = max(layer[d], layer[n] + 1)
            indeg[d] -= 1
            if indeg[d] == 0:
                queue.append(d)
    return layer if seen == len(layer) else None


def _stacked(edges: set[Edge]) -> Shape:
    layer = _layers(edges)
    if layer is None:
        return Shape(False, 0, "the records contain a cycle (not layered)")
    if not all(layer[d] == layer[s] + 1 for s, d in edges):
        return Shape(False, 0, "a record skips a layer")
    sizes: dict[int, int] = defaultdict(int)
    for n in layer.values():
        sizes[n] += 1
    k = min(sizes.values()) if sizes else 0
    ok = len(sizes) >= MIN_LAYERS and k >= MIN_GROUP
    return Shape(ok, k, f"{len(sizes)} layers, smallest has {k} accounts")


def _search(edges: set[Edge], cycles: bool) -> tuple[int, bool]:
    """(longest simple cycle or path, in accounts; finished within MAX_STEPS?)."""
    out: dict[str, list[str]] = defaultdict(list)
    for s, d in sorted(edges):
        out[s].append(d)
    best, steps = 0, 0
    for start in sorted(_nodes(edges)):
        stack: list[tuple[str, list[str]]] = [(start, [start])]
        while stack:
            steps += 1
            if steps > MAX_STEPS:
                return best, False
            node, path = stack.pop()
            if not cycles:
                best = max(best, len(path))
            for d in out[node]:
                if d == start and cycles:
                    best = max(best, len(path))
                elif d not in path and (not cycles or d > start):
                    stack.append((d, [*path, d]))
    return best, True


def _cycle(edges: set[Edge]) -> Shape:
    k, done = _search(edges, cycles=True)
    if not done:
        return Shape(False, k, "too many accounts to search for a cycle", measured=False)
    return Shape(k >= MIN_CYCLE, k, f"longest cycle through {k} accounts" if k else "no cycle")


def _random(edges: set[Edge]) -> Shape:
    if _layers(edges) is None:
        return Shape(False, 0, "the records contain a cycle (a chain does not return)")
    k, done = _search(edges, cycles=False)
    if not done:
        return Shape(False, k, "too many accounts to search for a chain", measured=False)
    return Shape(k >= MIN_CHAIN, k, f"longest chain through {k} accounts")


DETECTORS = {
    "fan-out": _fan_out,
    "fan-in": _fan_in,
    "gather-scatter": _gather_scatter,
    "scatter-gather": _scatter_gather,
    "bipartite": _bipartite,
    "stacked-layering": _stacked,
    "cycle": _cycle,
    "random": _random,
}


def measure(typology: str, edges: Iterable[Edge]) -> Shape:
    """The shape of ``edges`` (sender, receiver per record) as ``typology`` defines it."""
    if typology in NO_SHAPE:
        return Shape(True, 0, "no shape claimed")
    e = {(str(s), str(d)) for s, d in edges if s != d}
    if not e:
        return Shape(False, 0, "no records between two different accounts")
    detector = DETECTORS.get(typology)
    if detector is None:
        return Shape(False, 0, f"unknown typology {typology!r}", measured=False)
    return detector(e)
