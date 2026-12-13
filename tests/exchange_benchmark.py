"""SIMULATED cycle-only reservation exchange benchmark."""

import argparse
import csv
import platform
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from itertools import combinations, product
from math import ceil
from pathlib import Path
from random import Random
from statistics import mean, median, quantiles
from time import perf_counter_ns

from lifeboat_control.market.exchanges import Edge, clear_exchanges

INVENTORY_SEED = 5_713
BOOTSTRAP_SEED = 8_721
BOOTSTRAP_DRAWS = 2_000
TRIALS = 24
MODELS = ("one-way", "mutual", "mixed")
SIZES = (8, 12, 16)
REGIMES = ("tight", "medium", "loose")
RANDOM_DENSITY = (0.12, 0.40, 0.75)
MIXED_FLEXIBILITY = ((0, 0.10), (1, 0.45), (3, 0.80))
METHODS = (
    ("exact bilateral", 2, False),
    ("greedy cycles", 3, True),
    ("exact cycles", 3, False),
)


def inventory(model: str, count: int, regime: int, seed: int) -> tuple[tuple[str, ...], tuple[Edge, ...]]:
    rng = Random(seed)
    slots = tuple(f"slot-{i:02}" for i in range(count))
    if model == "one-way":
        return slots, tuple(
            Edge(receiver, source, rng.randint(1, 100))
            for receiver, source in product(slots, repeat=2)
            if receiver != source and rng.random() < RANDOM_DENSITY[regime]
        )
    if model == "mutual":
        return slots, tuple(
            edge
            for a, b in combinations(slots, 2)
            if rng.random() < RANDOM_DENSITY[regime]
            for edge in (Edge(a, b, rng.randint(1, 100)), Edge(b, a, rng.randint(1, 100)))
        )
    if model != "mixed":
        raise ValueError(f"unknown compatibility model: {model}")

    delay, roaming_probability = MIXED_FLEXIBILITY[regime]
    offers = [(rng.random() < 0.40, rng.randrange(3), rng.randrange(4)) for _ in slots]
    edges = []
    for receiver, (accelerated, home, incumbent_start) in enumerate(offers):
        needs_accelerator = accelerated and rng.random() < 0.65
        can_roam = rng.random() < roaming_probability
        preferred_start = rng.randrange(4)
        latest_start = incumbent_start + delay
        utility = [
            rng.randrange(41) + 12 * fast - 8 * abs(start - preferred_start) - 12 * (region != home)
            for fast, region, start in offers
        ]
        outside = utility[receiver]
        for source, (fast, region, start) in enumerate(offers):
            if source == receiver or (needs_accelerator and not fast) or (not can_roam and region != home):
                continue
            if start > latest_start:
                continue
            surplus = utility[source] - outside
            if surplus >= 0:
                edges.append(Edge(slots[receiver], slots[source], surplus))
    return slots, tuple(edges)


@dataclass(frozen=True)
class Outcome:
    welfare: int
    matched: int
    elapsed_ns: int

    @property
    def score(self) -> tuple[int, int]:
        return self.welfare, self.matched


def measure(slots: tuple[str, ...], edges: tuple[Edge, ...], rotation: int) -> tuple[Outcome, ...]:
    results = {}
    for step in range(len(METHODS)):
        index = (rotation + step) % len(METHODS)
        _, length, greedy = METHODS[index]
        start = perf_counter_ns()
        result = clear_exchanges(slots, edges, max_cycle=length, max_chain=0, greedy=greedy)
        elapsed = perf_counter_ns() - start
        results[index] = Outcome(result.welfare, result.matched, elapsed)
    return tuple(results[index] for index in range(len(METHODS)))


def mean_ci(values: Sequence[int]) -> str:
    rng = Random(BOOTSTRAP_SEED)
    size = len(values)
    draws = [mean(rng.choices(values, k=size)) for _ in range(BOOTSTRAP_DRAWS)]
    cutoffs = quantiles(draws, n=40, method="inclusive")
    return f"{mean(values):.2f} [{cutoffs[0]:.2f}, {cutoffs[-1]:.2f}]"


def win_tie_loss(values: Sequence[int]) -> str:
    return "/".join(str(sum(value == direction for value in values)) for direction in (1, 0, -1))


def compare(a: int | tuple[int, int], b: int | tuple[int, int]) -> int:
    return (a > b) - (a < b)


def summarize(group: str, runs: list[tuple[Outcome, ...]]) -> None:
    bilateral, greedy, exact = zip(*runs, strict=True)
    for (method, _, _), outcomes in zip(METHODS, (bilateral, greedy, exact), strict=True):
        welfare = mean_ci([result.welfare for result in outcomes])
        matched = mean_ci([result.matched for result in outcomes])
        timings = sorted(result.elapsed_ns / 1_000_000 for result in outcomes)
        print(
            f"| {group} | {method} | {welfare} | {matched} | {median(timings):.3f} / "
            f"{timings[ceil(0.95 * len(timings)) - 1]:.3f} |"
        )


def summarize_pair(group: str, against: str, pairs: Iterable[tuple[Outcome, Outcome]]) -> str:
    paired = tuple(pairs)
    welfare = mean_ci([a.welfare - b.welfare for a, b in paired])
    matched = mean_ci([a.matched - b.matched for a, b in paired])
    objective_wtl = win_tie_loss([compare(a.score, b.score) for a, b in paired])
    volume_wtl = win_tie_loss([compare(a.matched, b.matched) for a, b in paired])
    return f"| {group} | {against} | {welfare} | {matched} | {objective_wtl} | {volume_wtl} |"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw-csv", type=Path, required=True, help="write one raw measurement row per inventory")
    args = parser.parse_args()
    print(
        f"Python {platform.python_version()}, {platform.system()} {platform.machine()}. "
        f"Inventory seed {INVENTORY_SEED}; bootstrap seed {BOOTSTRAP_SEED}, {BOOTSTRAP_DRAWS} draws. "
        f"{TRIALS} inventories per group."
    )
    print()
    print("| Group | Matcher | Mean welfare [95% CI] | Mean matched [95% CI] | p50 / p95 ms |")
    print("|---|---|---:|---:|---:|")
    rng = Random(INVENTORY_SEED)
    comparisons = []
    with args.raw_csv.open("w", newline="") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(
            [
                "model",
                "slots",
                "regime",
                "seed",
                "edges",
                "reciprocal_edges",
                *(
                    f"{name.replace(' ', '_')}_{metric}"
                    for name, _, _ in METHODS
                    for metric in ("welfare", "matched", "ns")
                ),
            ]
        )
        for model, count, regime in product(MODELS, SIZES, range(len(REGIMES))):
            group = f"{model} {count} {REGIMES[regime]}"
            runs = []
            for trial in range(TRIALS):
                seed = rng.getrandbits(32)
                slots, edges = inventory(model, count, regime, seed)
                links = {(edge.receiver, edge.source) for edge in edges}
                reciprocal_edges = sum((b, a) in links for a, b in links)
                outcomes = measure(slots, edges, trial)
                writer.writerow(
                    [
                        model,
                        count,
                        REGIMES[regime],
                        seed,
                        len(links),
                        reciprocal_edges,
                        *(metric for result in outcomes for metric in (*result.score, result.elapsed_ns)),
                    ]
                )
                runs.append(outcomes)
            summarize(group, runs)
            bilateral, greedy, exact = zip(*runs, strict=True)
            comparisons.append(summarize_pair(group, "exact bilateral", zip(exact, bilateral, strict=True)))
            comparisons.append(summarize_pair(group, "greedy cycles", zip(exact, greedy, strict=True)))
    print()
    print(
        "| Group | Exact cycles vs. | Mean Δ welfare [95% CI] | Mean Δ matched [95% CI] | "
        "Objective W/T/L | Volume W/T/L |"
    )
    print("|---|---|---:|---:|---:|---:|")
    print(*comparisons, sep="\n")


if __name__ == "__main__":
    main()
