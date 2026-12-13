"""SIMULATED reservation exchange research; no signed offers, holds or settlement."""

from collections.abc import Iterable
from dataclasses import dataclass
from functools import cache

MAX_SLOTS = 18


@dataclass(frozen=True)
class Edge:
    """A participant can accept the source's reservation for this nonnegative surplus."""

    receiver: str
    source: str
    surplus: int


@dataclass(frozen=True, order=True)
class Exchange:
    participants: tuple[str, ...]
    donor: str
    welfare: int


@dataclass(frozen=True)
class Clearing:
    exchanges: tuple[Exchange, ...]

    @property
    def matched(self) -> int:
        return sum(len(exchange.participants) for exchange in self.exchanges)

    @property
    def welfare(self) -> int:
        return sum(exchange.welfare for exchange in self.exchanges)


def clear_exchanges(
    participants: Iterable[str],
    edges: Iterable[Edge],
    *,
    donors: Iterable[str] = (),
    max_cycle: int = 3,
    max_chain: int = 3,
    greedy: bool = False,
) -> Clearing:
    """Select disjoint exchanges by welfare, then matched tenants, then stable reservation IDs.

    Each participant has one reservation. Participants receive the next slot in a cycle;
    in a chain the last receives a free donor slot and the first's old slot is released.
    Input edges must already encode compatibility, outside options and willingness.
    """
    tenants, free = tuple(participants), tuple(donors)
    names = (*tenants, *free)
    if any(type(name) is not str or not name for name in names) or len(set(names)) != len(names):
        raise ValueError("participant and donor IDs must be nonempty and distinct")
    if len(names) > MAX_SLOTS or max_cycle not in (2, 3) or max_chain not in range(4):
        raise ValueError("exchange search exceeds prototype bounds")
    weights: dict[str, dict[str, int]] = {tenant: {} for tenant in tenants}
    donor_set = set(free)
    known = set(names)
    for edge in edges:
        if (
            edge.receiver not in weights
            or edge.source not in known
            or edge.receiver == edge.source
            or type(edge.surplus) is not int
            or edge.surplus < 0
            or edge.source in weights[edge.receiver]
        ):
            raise ValueError("invalid or duplicate compatibility edge")
        weights[edge.receiver][edge.source] = edge.surplus

    def walk(path: tuple[str, ...], welfare: int) -> Iterable[Exchange]:
        first = path[0]
        for source, value in weights[path[-1]].items():
            if source in donor_set:
                if len(path) <= max_chain:
                    yield Exchange(path, source, welfare + value)
            elif source == first and 2 <= len(path) <= max_cycle and first == min(path):
                yield Exchange(path, "", welfare + value)
            elif source not in path and len(path) < max(max_cycle, max_chain):
                yield from walk((*path, source), welfare + value)

    exchanges = sorted(exchange for tenant in tenants for exchange in walk((tenant,), 0))
    bits = {name: 1 << index for index, name in enumerate(sorted(names))}
    masks = [
        sum(bits[name] for name in exchange.participants) | (bits[exchange.donor] if exchange.donor else 0)
        for exchange in exchanges
    ]
    if greedy:
        used = 0
        selected = []
        for index in sorted(
            range(len(exchanges)),
            key=lambda i: (-exchanges[i].welfare, -len(exchanges[i].participants), i),
        ):
            if not used & masks[index]:
                used |= masks[index]
                selected.append(index)
        return Clearing(tuple(exchanges[i] for i in sorted(selected)))

    by_vertex: dict[int, list[int]] = {bit: [] for bit in bits.values()}
    for index, mask in enumerate(masks):
        for bit in by_vertex:
            if mask & bit:
                by_vertex[bit].append(index)

    @cache
    def solve(available: int) -> tuple[int, int, tuple[int, ...]]:
        if not available:
            return 0, 0, ()
        pivot = available & -available
        best = solve(available ^ pivot)
        for index in by_vertex[pivot]:
            mask = masks[index]
            if mask & available == mask:
                welfare, matched, chosen = solve(available ^ mask)
                exchange = exchanges[index]
                score = welfare + exchange.welfare, matched + len(exchange.participants)
                if score >= best[:2]:
                    indices = tuple(sorted((*chosen, index)))
                    if score > best[:2] or indices < best[2]:
                        best = *score, indices
        return best

    _, _, chosen = solve((1 << len(names)) - 1)
    return Clearing(tuple(exchanges[i] for i in chosen))
