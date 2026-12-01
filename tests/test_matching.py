"""Pure-arithmetic sanity checks for the matching rules.

Kept separate from the HTTP workflow tests so the math can be reviewed on its
own.
"""

from __future__ import annotations

import math

from app import matching


def test_randomised_allocation_invariants():
    """Allocation never exceeds budget and every share is within one token."""
    import random

    rng = random.Random(20241201)
    for _ in range(200):
        weights = {pid: rng.randint(0, 10**9) for pid in range(1, rng.randint(2, 8))}
        budget = rng.randint(0, 10**7)
        alloc, retained = matching.allocate(weights, budget)
        assert sum(alloc.values()) + retained == budget
        assert all(amount >= 0 for amount in alloc.values())
        live = {pid: w for pid, w in weights.items() if w > 0}
        if live and budget:
            total = sum(live.values())
            for pid, amount in alloc.items():
                exact = budget * weights[pid] / total
                assert math.floor(exact) <= amount <= math.ceil(exact)
            assert set(alloc) == set(live)


def test_remainder_tie_order_is_ascending_project_id():
    # 1 token over two equal weights: remainder identical, lower id wins.
    alloc, retained = matching.allocate({10: 1, 2: 1}, 1)
    assert alloc == {2: 1, 10: 0}
    assert retained == 0


def test_weight_ignores_self_products():
    a = matching.donor_value(1_000_000)
    b = matching.donor_value(2_000_000)
    c = matching.donor_value(3_000_000)
    assert matching.project_weight({1: 1_000_000, 2: 2_000_000, 3: 3_000_000}) == (
        a * b + a * c + b * c
    )
