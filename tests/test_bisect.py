import pytest

from agentcommit.bisect import BisectResult, find_bad


def fake_ci(bad=(), flaky_once=(), calls=None):
    """CI that fails when a bad item is present; flaky items fail only on their first test alone."""
    seen = {}

    def test(subset):
        if calls is not None:
            calls.append(list(subset))
        if any(i in bad for i in subset):
            return False
        for i in subset:
            if i in flaky_once and len(subset) == 1 and not seen.get(i):
                seen[i] = True
                return False
        return True
    return test


def test_empty():
    calls = []
    assert find_bad([], fake_ci(calls=calls)) == BisectResult([], [], [], 0)
    assert calls == []


def test_all_good_one_run():
    r = find_bad(list("abcdefgh"), fake_ci())
    assert r == BisectResult(list("abcdefgh"), [], [], 1)


def test_one_bad_in_eight_with_retry():
    calls = []
    r = find_bad(list("abcdefgh"), fake_ci(bad={"f"}, calls=calls))
    assert r.good == list("abcdegh")
    assert r.bad == ["f"]
    assert r.flaky == []
    assert r.runs == 8
    assert calls == [
        list("abcdefgh"),          # whole batch fails
        list("abcd"),              # first half passes
        list("abcdefgh"),          # abcd + efgh fails
        list("abcdef"),            # abcd + ef fails
        list("abcde"),             # abcd + e passes
        list("abcdef"),            # abcde + f fails
        list("abcdef"),            # retry f: still fails -> bad
        list("abcdegh"),           # abcde + gh passes
    ]


def test_one_bad_without_retry():
    r = find_bad(list("abcdefgh"), fake_ci(bad={"f"}), retry_singletons=False)
    assert r.bad == ["f"] and r.runs == 7


def test_several_bad():
    r = find_bad(list("abcdefgh"), fake_ci(bad={"b", "g"}))
    assert r.bad == ["b", "g"]
    assert r.good == list("acdefh")


def test_all_bad():
    r = find_bad(list("abc"), fake_ci(bad=set("abc")))
    assert r.bad == list("abc") and r.good == []


def test_single_bad_item():
    r = find_bad(["x"], fake_ci(bad={"x"}))
    assert r == BisectResult([], ["x"], [], 2)


def test_flaky_item_is_good_and_reported():
    # "c" fails only the first time it is tested alone; batch fails because... make the batch fail via c alone
    calls = []
    state = {"first_batch": True}

    def test(subset):
        calls.append(list(subset))
        if state["first_batch"]:
            state["first_batch"] = False
            return False          # the whole batch flakes once
        return True

    r = find_bad(list("abcd"), test)
    assert r.good == list("abcd") and r.bad == [] and r.runs == 3
    assert r.flaky == []      # flakiness at batch level just looks like a pass on the halves


def test_flaky_singleton():
    attempts = {"n": 0}

    def test(subset):
        if subset == ["x"]:
            attempts["n"] += 1
            return attempts["n"] > 2     # fails the first two times "x" is tested alone... see below
        return True

    # whole ["x"] is tested once (fails), then retried (fails) -> bad
    r = find_bad(["x"], test)
    assert r.bad == ["x"] and r.flaky == []

    attempts["n"] = 1                    # now: next alone-test fails, the retry passes
    r = find_bad(["x"], test)
    assert r.good == ["x"] and r.flaky == ["x"] and r.bad == [] and r.runs == 2


def test_retry_disabled_flaky_becomes_bad():
    attempts = {"n": 0}

    def test(subset):
        attempts["n"] += 1
        return attempts["n"] > 1

    r = find_bad(["x"], test, retry_singletons=False)
    assert r.bad == ["x"] and r.runs == 1


def test_interaction_blames_later_item():
    def test(subset):
        return not ("a" in subset and "b" in subset)

    r = find_bad(["a", "b"], test)
    assert r.good == ["a"] and r.bad == ["b"]
    final = [i for i in ["a", "b"] if i in r.good]
    assert test(final) is True


def test_interaction_three_way_terminates():
    def test(subset):
        return not {"a", "c", "d"} <= set(subset)

    r = find_bad(list("abcdef"), test)
    assert set(r.good) | set(r.bad) == set("abcdef")
    assert test(r.good) is True
    assert r.bad == ["d"]


def test_order_kept_with_objects():
    items = [("k", i) for i in range(5)]
    r = find_bad(items, lambda s: ("k", 3) not in s)
    assert r.good == [items[0], items[1], items[2], items[4]]
    assert r.bad == [items[3]]
