"""SIMULATED prototype benchmark: python -m tests.exchange_benchmark."""

from itertools import product
from math import ceil
from random import Random
from statistics import median
from time import perf_counter_ns

from lifeboat_control.market.exchanges import Edge, clear_exchanges

TRIALS = 24
METHODS = ((2, True), (2, False), (3, False))


def main() -> None:
    rng = Random(5_713)
    print("SIMULATED cycle-only clearing: one slot per tenant; no donors, integration latency, or real prices")
    print("Method order: greedy bilateral / exact bilateral / exact 2–3 cycles")
    print("N density trials | matched totals | welfare totals | extra trades (+/− trials) | median/p95 ms")
    for count, density in product((8, 12, 16), (0.12, 0.40, 0.75)):
        participants = tuple(f"slot-{i:02}" for i in range(count))
        matched = [0] * len(METHODS)
        welfare = [0] * len(METHODS)
        timings = [[] for _ in METHODS]
        volume_deltas = []
        for trial in range(TRIALS):
            edges = tuple(
                Edge(receiver, source, rng.randint(1, 100))
                for receiver, source in product(participants, repeat=2)
                if receiver != source and rng.random() < density
            )
            volume = [0] * len(METHODS)
            for step in range(len(METHODS)):
                index = (trial + step) % len(METHODS)
                length, greedy = METHODS[index]
                start = perf_counter_ns()
                result = clear_exchanges(participants, edges, max_cycle=length, greedy=greedy)
                timings[index].append((perf_counter_ns() - start) / 1_000_000)
                volume[index] = result.matched
                matched[index] += result.matched
                welfare[index] += result.welfare
            volume_deltas.append(volume[2] - volume[1])
        increases = sum(delta > 0 for delta in volume_deltas)
        decreases = sum(delta < 0 for delta in volume_deltas)
        gained = sum(delta for delta in volume_deltas if delta > 0)
        lost = sum(delta for delta in volume_deltas if delta < 0)
        timing = " / ".join(f"{median(t):.3f}/{sorted(t)[ceil(0.95 * len(t)) - 1]:.3f}" for t in timings)
        print(
            f"{count:2} {density:.2f} {TRIALS:2} | {matched} | {welfare} | "
            f"{gained:+}/{lost:+} ({increases}/{decreases}) | {timing}"
        )


if __name__ == "__main__":
    main()
