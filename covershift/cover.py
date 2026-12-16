"""When nobody can take the whole shift, can partial offers be stitched together?"""
from __future__ import annotations


def split_cover(shift: tuple[float, float], offers: list[tuple[int, float, float]]) -> list[tuple[int, float, float]] | None:
    """Fewest caregivers whose windows cover the shift end to end, or None.

    Classic greedy interval cover: from the current covered point, take the offer
    that starts at or before it and reaches furthest. O(n log n) for the sort.
    offers are (caregiver_id, start_hour, end_hour).
    """
    start, end = shift
    ordered = sorted(offers, key=lambda o: o[1])
    plan: list[tuple[int, float, float]] = []
    covered, i = start, 0
    while covered < end:
        best = None
        while i < len(ordered) and ordered[i][1] <= covered:
            if best is None or ordered[i][2] > best[2]:
                best = ordered[i]
            i += 1
        if best is None or best[2] <= covered:
            return None
        plan.append((best[0], covered, min(best[2], end)))
        covered = best[2]
    return plan
