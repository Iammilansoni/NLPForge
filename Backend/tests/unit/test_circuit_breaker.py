"""Unit tests for the Redis-backed circuit breaker."""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List

import pytest

from app.core.circuit_breaker import BreakerState, CircuitBreaker, CircuitOpenError


class _FakeRedis:
    def __init__(self) -> None:
        self.store: Dict[str, Any] = {}

    def register_script(self, _src: str):
        def _run(keys: List[str] = (), args: List[Any] = ()):
            open_key, tripped_key, probe_key = keys
            if open_key in self.store:
                return [0, "open", 5]
            if tripped_key in self.store:
                if probe_key not in self.store:
                    self.store[probe_key] = "1"
                    return [1, "half_open", 0]
                return [0, "open", 1]
            return [1, "closed", 0]

        return _run

    def expire_open_window(self, name: str) -> None:
        self.store.pop(f"cb:{name}:open", None)

    def pipeline(self):
        outer = self

        class _P:
            def __init__(self) -> None:
                self.ops: List[Any] = []

            def incr(self, k: str):
                outer.store[k] = int(outer.store.get(k, 0)) + 1
                self.ops.append(outer.store[k])
                return self

            def expire(self, *_a, **_k):
                self.ops.append(True)
                return self

            def execute(self):
                return self.ops

        return _P()

    def set(self, k: str, v: Any, ex: int | None = None):
        self.store[k] = v
        return True

    def get(self, k: str):
        return self.store.get(k)

    def delete(self, *keys: str):
        for k in keys:
            self.store.pop(k, None)
        return len(keys)

    def ttl(self, _k: str):
        return 5


@pytest.mark.asyncio
async def test_breaker_opens_after_threshold_and_blocks_calls():
    breaker = CircuitBreaker(
        "test_dep", failure_threshold=3, recovery_timeout=30, redis_client=_FakeRedis()
    )
    calls = {"n": 0}

    async def boom():
        calls["n"] += 1
        raise RuntimeError("dependency down")

    for _ in range(3):
        with pytest.raises(RuntimeError):
            await breaker.call(boom)
    assert calls["n"] == 3

    with pytest.raises(CircuitOpenError):
        await breaker.call(boom)
    assert calls["n"] == 3


@pytest.mark.asyncio
async def test_breaker_half_open_admits_single_probe_and_recovers():
    fake = _FakeRedis()
    breaker = CircuitBreaker(
        "test_probe", failure_threshold=1, recovery_timeout=30, redis_client=fake
    )

    async def boom():
        raise RuntimeError("down")

    with pytest.raises(RuntimeError):
        await breaker.call(boom)
    fake.expire_open_window("test_probe")

    async def slow_probe():
        await asyncio.sleep(0.03)
        return "recovered"

    async def second():
        return "blocked"

    task = asyncio.create_task(breaker.call(slow_probe))
    await asyncio.sleep(0.01)
    with pytest.raises(CircuitOpenError):
        await breaker.call(second)
    assert await task == "recovered"
    assert (await breaker.stats()).state is BreakerState.CLOSED


@pytest.mark.asyncio
async def test_breaker_success_resets_failure_count():
    breaker = CircuitBreaker(
        "test_reset", failure_threshold=3, redis_client=_FakeRedis()
    )

    async def boom():
        raise RuntimeError("nope")

    async def fine():
        return "ok"

    for _ in range(2):
        with pytest.raises(RuntimeError):
            await breaker.call(boom)
    assert await breaker.call(fine) == "ok"

    for _ in range(2):
        with pytest.raises(RuntimeError):
            await breaker.call(boom)
    assert (await breaker.stats()).state is BreakerState.CLOSED


@pytest.mark.asyncio
async def test_breaker_fails_open_when_redis_unavailable():
    breaker = CircuitBreaker("no_redis", redis_client=None)
    breaker._client = lambda: None  # type: ignore[method-assign]

    async def fine():
        return 42

    assert await breaker.call(fine) == 42
