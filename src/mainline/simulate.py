"""Simulate how batch size affects CI runs and throughput. No git involved."""

from __future__ import annotations

import random

from .bisect import find_bad
from .ci import FakeCI


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def simulate(
    changes: int,
    batch_size: int,
    bad_rate: float,
    flake_rate: float,
    seed: int,
    ci_minutes: float = 10,
) -> dict:
    """Run the batching/bisect simulation and return aggregated statistics."""
    if not isinstance(changes, int) or isinstance(changes, bool) or changes < 1:
        raise ValueError("changes must be an integer >= 1")
    if not isinstance(batch_size, int) or isinstance(batch_size, bool) or batch_size < 1:
        raise ValueError("batch size must be an integer >= 1")
    if not _is_number(bad_rate) or not 0 <= bad_rate <= 1:
        raise ValueError("bad rate must be between 0 and 1")
    if not _is_number(flake_rate) or not 0 <= flake_rate <= 1:
        raise ValueError("flake rate must be between 0 and 1")
    if not _is_number(ci_minutes) or ci_minutes <= 0:
        raise ValueError("ci minutes must be greater than 0")

    rng = random.Random(seed)
    bad = [rng.random() < bad_rate for _ in range(changes)]
    ci = FakeCI(
        fails=lambda subset: any(bad[i] for i in subset),
        flake_rate=flake_rate,
        seed=seed + 1,
    )

    def test(subset: list) -> bool:
        return ci.run("sim", "sim", changes=tuple(subset)).passed

    items = list(range(changes))
    ci_runs = merged = rejected = flaky = 0
    for start in range(0, changes, batch_size):
        result = find_bad(items[start:start + batch_size], test)
        ci_runs += result.runs
        merged += len(result.good)
        rejected += len(result.bad)
        flaky += len(result.flaky)

    total_minutes = ci_runs * ci_minutes
    changes_per_hour = merged / (total_minutes / 60) if total_minutes else 0.0
    return {
        "batch_size": batch_size,
        "ci_runs": ci_runs,
        "merged": merged,
        "rejected": rejected,
        "flaky": flaky,
        "total_minutes": total_minutes,
        "changes_per_hour": changes_per_hour,
    }
