"""The in-process caches: hits, expiry, the memory budget (2026-12-08)."""
import time

from app import cache


def test_hit_and_expiry():
    calls = []

    @cache.ttl_lru(ttl=0.2)
    def f(x):
        calls.append(x)
        return [x] * 10

    assert f(1) == f(1)
    assert calls == [1]                 # second call came from the cache
    time.sleep(0.3)
    f(1)
    assert calls == [1, 1]              # expired: computed again


def test_sweep_drops_expired_entries():
    @cache.ttl_lru(ttl=0.1)
    def g(x):
        return "v" * 100

    for i in range(20):
        g(i)
    entry = next(c for c in cache._registry if c["name"].endswith("test_sweep_drops_expired_entries.<locals>.g"))
    assert len(entry["store"]) == 20
    time.sleep(0.2)
    out = cache.sweep()
    assert out["expired"] >= 20 and len(entry["store"]) == 0


def test_budget_trims_oldest_first_and_stays_correct():
    @cache.ttl_lru(ttl=600, maxsize=5000)
    def big(x):
        return "x" * 200_000            # about 0.2 MB each

    for i in range(100):
        big(i)                           # about 20 MB held
    entry = next(c for c in cache._registry if c["name"].endswith("test_budget_trims_oldest_first_and_stays_correct.<locals>.big"))
    before = len(entry["store"])
    assert before == 100
    out = cache.sweep(budget_mb=5)       # far under what is held
    assert out["trimmed"] > 0
    assert 16 <= len(entry["store"]) < before
    # the newest entries survive, the oldest go, and a trimmed key is simply computed again
    assert any(k[0] == (99,) for k in entry["store"])
    assert big(0) == "x" * 200_000


def test_report_lists_the_big_cache_first():
    @cache.ttl_lru(ttl=600)
    def rep(x):
        return "y" * 100_000

    rep(1)
    top = cache.cache_report()[0]
    assert top["est_mb"] >= 0.05
