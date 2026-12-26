"""公开作品数量缓存：只算一次、过期后台更新、失败时保留旧值。"""
import threading
import time

import pytest

from poets_catalog.catalog import CountCache


def wait_for(check):
    end = time.monotonic() + 3
    while not check() and time.monotonic() < end:
        time.sleep(0.01)
    assert check()


def test_concurrent_visits_compute_once():
    calls = []

    def compute():
        calls.append(1)
        time.sleep(0.05)
        return 7

    cache, seen = CountCache(compute), []
    threads = [threading.Thread(target=lambda: seen.append(cache.get())) for _ in range(12)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert seen == [7] * 12 and len(calls) == 1


def test_expired_value_is_served_while_refreshing():
    values, go = iter([1, 2]), threading.Event()

    def compute():
        item = next(values)
        if item == 2:
            go.wait(3)
        return item

    cache = CountCache(compute, ttl=0.01)
    assert cache.get() == 1
    time.sleep(0.02)
    assert cache.get() == 1  # 后台还在重算，先给旧值
    go.set()
    wait_for(lambda: cache._value == 2)


def test_failed_refresh_keeps_old_value_and_first_failure_can_retry():
    results = [RuntimeError("down"), 5, RuntimeError("down")]

    def compute():
        item = results.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    cache = CountCache(compute, ttl=0.01)
    with pytest.raises(RuntimeError):
        cache.get()
    assert cache.get() == 5
    time.sleep(0.02)
    assert cache.get() == 5
    wait_for(lambda: not results and not cache._lock.locked())
    assert cache.get() == 5
