"""Find the bad items in a batch using as few CI runs as practical."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class BisectResult:
    """Items that passed, items that failed, flaky items, and the run count."""

    good: list
    bad: list
    flaky: list
    runs: int


def find_bad(items: list, test, *, retry_singletons: bool = True) -> BisectResult:
    """Bisect ``items`` to find which ones fail CI.

    ``test`` is called with a prefix plus a candidate subset and returns True
    when CI passes. Items are kept in their original order.

    When two items only fail together, the algorithm blames the later one: the
    earlier item is reported as good, and testing the resulting good set alone
    still passes.
    """
    flaky: list = []
    runs = 0

    def solve(prefix: list, part: list) -> tuple[list, list]:
        nonlocal runs
        if not part:
            return [], []
        runs += 1
        if test(prefix + part):
            return part, []
        if len(part) == 1:
            if retry_singletons:
                runs += 1
                if test(prefix + part):
                    flaky.append(part[0])
                    return part, []
            return [], part
        mid = (len(part) + 1) // 2
        good1, bad1 = solve(prefix, part[:mid])
        good2, bad2 = solve(prefix + good1, part[mid:])
        return good1 + good2, bad1 + bad2

    good, bad = solve([], list(items))
    return BisectResult(good, bad, flaky, runs)
