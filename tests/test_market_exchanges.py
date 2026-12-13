import pytest
from lifeboat_control.market.exchanges import Edge, clear_exchanges

from tests.exchange_benchmark import inventory, mean_ci, measure


@pytest.mark.parametrize("model", ["one-way", "mutual", "mixed"])
def test_benchmark_inventories_are_seeded(model):
    slots, edges = inventory(model, 16, 1, 721)
    assert (slots, edges) == inventory(model, 16, 1, 721)
    assert (slots, edges) != inventory(model, 16, 1, 722)
    links = {(edge.receiver, edge.source) for edge in edges}
    reciprocal = {edge for edge in links if edge[::-1] in links}
    if model == "mutual":
        assert reciprocal == links and links
    else:
        assert reciprocal < links


def test_mixed_benchmark_relaxing_constraints_adds_routes_without_changing_values():
    _, tight = inventory("mixed", 16, 0, 721)
    _, medium = inventory("mixed", 16, 1, 721)
    _, loose = inventory("mixed", 16, 2, 721)
    assert set(tight) < set(medium) < set(loose)


def test_benchmark_runs_bilateral_and_both_cycle_matchers_on_the_same_graph():
    slots = ("a", "b", "c", "d", "e", "f", "g")
    edges = (
        Edge("a", "b", 50),
        Edge("b", "a", 45),
        Edge("a", "c", 49),
        Edge("c", "d", 44),
        Edge("d", "a", 1),
        Edge("b", "f", 11),
        Edge("e", "f", 10),
        Edge("f", "g", 10),
        Edge("g", "b", 11),
        Edge("g", "e", 10),
    )
    assert [result.score for result in measure(slots, edges, 2)] == [(95, 2), (125, 5), (126, 6)]
    assert mean_ci([0, 0, 0]) == "0.00 [0.00, 0.00]"


def test_three_way_cycle_unlocks_exchange_without_bilateral_reciprocity():
    tenants = ("a", "b", "c")
    edges = [Edge("a", "b", 3), Edge("b", "c", 5), Edge("c", "a", 7)]
    assert clear_exchanges(tenants, edges, max_cycle=2).matched == 0
    result = clear_exchanges(tenants, edges)
    assert (result.matched, result.welfare) == (3, 15)
    assert result.exchanges[0].participants == tenants
    assert result == clear_exchanges(reversed(tenants), reversed(edges))


def test_exact_bilateral_matches_disjoint_pairs_where_greedy_does_not():
    tenants = ("a", "b", "c", "d")
    edges = [
        Edge("a", "b", 6),
        Edge("b", "a", 5),
        Edge("a", "c", 5),
        Edge("c", "a", 4),
        Edge("b", "d", 5),
        Edge("d", "b", 4),
    ]
    exact = clear_exchanges(tenants, edges, max_cycle=2)
    greedy = clear_exchanges(tenants, edges, max_cycle=2, greedy=True)
    assert (exact.matched, exact.welfare) == (4, 18)
    assert (greedy.matched, greedy.welfare) == (2, 11)
    assert clear_exchanges(tenants, edges) == exact


def test_welfare_first_can_choose_a_three_way_cycle_instead_of_four_matches():
    tenants = ("a", "b", "c", "d")
    edges = [
        Edge("a", "b", 1),
        Edge("b", "a", 1),
        Edge("c", "d", 1),
        Edge("d", "c", 1),
        Edge("b", "c", 5),
        Edge("c", "a", 5),
    ]
    assert clear_exchanges(tenants, edges, max_cycle=2).matched == 4
    exact = clear_exchanges(tenants, edges)
    assert (exact.matched, exact.welfare) == (3, 11)


def test_donor_chain_does_not_double_allocate_free_slot_or_tenant():
    tenants = ("a", "b", "c", "d")
    edges = [Edge("a", "b", 8), Edge("b", "c", 7), Edge("c", "free", 6), Edge("d", "free", 10)]
    result = clear_exchanges(tenants, edges, donors=("free",))
    assert (result.matched, result.welfare) == (3, 21)
    only = result.exchanges[0]
    assert (only.participants, only.donor) == (("a", "b", "c"), "free")
    assert clear_exchanges(tenants, edges, donors=("free",), max_chain=2).matched == 2
    assert clear_exchanges(tenants, edges, donors=("free",), max_chain=0).matched == 0


def test_four_way_only_cycle_does_not_bypass_bound():
    tenants = ("a", "b", "c", "d")
    edges = [Edge("a", "b", 1), Edge("b", "c", 1), Edge("c", "d", 1), Edge("d", "a", 1)]
    assert clear_exchanges(tenants, edges).exchanges == ()


@pytest.mark.parametrize("edge", [Edge("a", "b", -1), Edge("a", "a", 1), Edge("a", "unknown", 1)])
def test_invalid_compatibility_inputs_are_rejected(edge):
    with pytest.raises(ValueError, match="compatibility edge"):
        clear_exchanges(("a", "b"), [edge])
