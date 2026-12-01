"""Deterministic matching-weight arithmetic and proportional settlement.

All money is an integer number of tokens. No float arithmetic is used anywhere:
donor value is math.isqrt(total * 10**6) and allocations are computed with
integer floor division plus a remainder-ordered top-up.
"""

from __future__ import annotations

import math

SCALE = 10**6


def donor_value(donor_total: int) -> int:
    """floor(sqrt(donor_total * 10^6)) for a positive integer total."""
    if donor_total <= 0:
        raise ValueError("donor total must be positive")
    return math.isqrt(donor_total * SCALE)


def project_weight(donor_totals: dict[int, int]) -> int:
    """Sum of pairwise products of donor values for one project.

    donor_totals maps a donor identity to that donor's aggregated amount for
    the project. The contribution of each donor is floor(sqrt(total * 10^6)),
    and the weight is sum over unordered donor pairs of their product.
    """
    values = [donor_value(total) for total in donor_totals.values()]
    return sum(
        values[i] * values[j]
        for i in range(len(values))
        for j in range(i + 1, len(values))
    )


def allocate(weights: dict[int, int], budget: int) -> tuple[dict[int, int], int]:
    """Split ``budget`` across projects by weight.

    Returns (allocations, retained). Projects with zero weight receive nothing
    (zero-weight projects are not eligible for a top-up). If the total weight
    is zero, nothing is allocated and the whole budget is retained.

    Floor division first; then the unallocated remainder is distributed one
    token at a time, largest remainder first, ties by ascending project id.
    """
    if budget < 0:
        raise ValueError("budget must be non-negative")

    live = {pid: w for pid, w in weights.items() if w > 0}
    if not live or budget == 0:
        return {}, budget

    total_weight = sum(live.values())
    floors = {pid: budget * w // total_weight for pid, w in live.items()}
    remainders = {pid: budget * w % total_weight for pid, w in live.items()}

    leftover = budget - sum(floors.values())
    order = sorted(live, key=lambda pid: (-remainders[pid], pid))
    for pid in order[:leftover]:
        floors[pid] += 1

    return floors, budget - sum(floors.values())
