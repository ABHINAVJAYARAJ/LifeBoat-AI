"""Synthetic single-buyer benchmark; run with python -m tests.market_benchmark."""

from math import ceil
from random import Random
from statistics import median
from time import perf_counter_ns

from lifeboat_control.market.policy import Route
from lifeboat_control.market.routing import best_route, candidates

from tests.test_market import BUYER, NOW, SELLER, quote, work


def greedy(plans):
    return min(
        plans,
        key=lambda p: (
            p.cash,
            p.buyer_start,
            p.current.offer.offer_id,
            p.future.offer.offer_id if p.future else p.current.offer.offer_id,
        ),
        default=None,
    )


def main():
    rng = Random(713)
    buyer, seller = work(BUYER), work(SELLER)
    print("SYNTHETIC single buyer/seller; Python enumeration and selection, excluding signatures and I/O")
    print("quotes  trials  greedy median/p95 ms  exact median/p95 ms  lower cost  median economic delta")
    for size in (8, 32, 128):
        timing = [[], []]
        delta = []
        for trial in range(20):
            routes = (Route.SPOT, Route.FLEX, Route.FUTURE, Route.RESERVE)
            quotes = [
                quote(
                    i + 100,
                    route,
                    rate=rng.randrange(8_000, 33_000) if route != Route.FUTURE else 0,
                    start=rng.randrange(60, 120) if route == Route.FUTURE else 0,
                    opportunity=rng.randrange(0, 30_000_000),
                    seller_cost=rng.randrange(0, 4_000_000),
                )
                for i in range(size)
                for route in (routes[i % len(routes)],)
            ]
            results = [None, None]
            for j in range(2) if trial % 2 == 0 else reversed(range(2)):
                start = perf_counter_ns()
                results[j] = (greedy, best_route)[j](
                    candidates(
                        quotes,
                        buyer,
                        now=NOW,
                        units=1000,
                        seller=seller,
                        compensation=15_000_000,
                        fee=3_000_000,
                    )
                )
                timing[j].append((perf_counter_ns() - start) / 1_000_000)
            delta.append(results[0].economic - results[1].economic)
        stats = "  ".join(f"{median(t):7.3f}/{sorted(t)[ceil(0.95 * len(t)) - 1]:.3f}" for t in timing)
        print(f"{size:6d}  {len(delta):6d}  {stats}  {sum(d > 0 for d in delta):10d}  {median(delta):21,.0f}")


if __name__ == "__main__":
    main()
