import asyncio

import pytest

from app.config import Settings
from app.database.resilience import (
    BulkheadRejectedError,
    CircuitOpenError,
    DatabaseResilienceController,
    DatabaseTimeoutError,
)


def _settings(**overrides) -> Settings:
    base = dict(
        app_env="testing",
        pharma_db_host="",
        thirdparty_db_host="",
        db_op_timeout_seconds=1,
        db_retry_attempts=0,
        db_retry_base_delay_ms=5,
        db_circuit_failure_threshold=2,
        db_circuit_open_seconds=1,
        db_bulkhead_max_inflight_per_source=2,
    )
    base.update(overrides)
    return Settings(**base)


@pytest.mark.asyncio
async def test_circuit_opens_then_half_open_and_closes_on_success():
    ctrl = DatabaseResilienceController(_settings())

    async def fail():
        raise ConnectionError("temporary network failure")

    with pytest.raises(ConnectionError):
        await ctrl.run(source="pharma", op_name="op", operation=fail)

    snap = await ctrl.get_source_snapshot("pharma")
    assert snap["circuit_state"] == "closed"
    assert snap["failure_count"] == 1

    with pytest.raises(ConnectionError):
        await ctrl.run(source="pharma", op_name="op", operation=fail)

    snap = await ctrl.get_source_snapshot("pharma")
    assert snap["circuit_state"] == "open"
    assert snap["failure_count"] >= 2

    async def ok():
        return "ok"

    with pytest.raises(CircuitOpenError):
        await ctrl.run(source="pharma", op_name="op", operation=ok)

    await asyncio.sleep(1.05)
    assert await ctrl.run(source="pharma", op_name="op", operation=ok) == "ok"

    snap = await ctrl.get_source_snapshot("pharma")
    assert snap["circuit_state"] == "closed"
    assert snap["failure_count"] == 0


@pytest.mark.asyncio
async def test_half_open_failure_reopens_circuit():
    ctrl = DatabaseResilienceController(
        _settings(db_circuit_failure_threshold=1, db_circuit_open_seconds=1)
    )

    async def fail():
        raise ConnectionError("still down")

    with pytest.raises(ConnectionError):
        await ctrl.run(source="pharma", op_name="op", operation=fail)

    await asyncio.sleep(1.05)
    with pytest.raises(ConnectionError):
        await ctrl.run(source="pharma", op_name="op", operation=fail)

    snap = await ctrl.get_source_snapshot("pharma")
    assert snap["circuit_state"] == "open"


@pytest.mark.asyncio
async def test_retry_for_transient_failures():
    ctrl = DatabaseResilienceController(_settings(db_retry_attempts=2))
    calls = {"n": 0}

    async def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise ConnectionError("temporary")
        return "done"

    assert await ctrl.run(source="pharma", op_name="op", operation=flaky) == "done"
    assert calls["n"] == 3


@pytest.mark.asyncio
async def test_no_retry_for_non_transient_failures():
    ctrl = DatabaseResilienceController(_settings(db_retry_attempts=3))
    calls = {"n": 0}

    async def non_transient():
        calls["n"] += 1
        raise ValueError("invalid sql input")

    with pytest.raises(ValueError):
        await ctrl.run(source="pharma", op_name="op", operation=non_transient)

    assert calls["n"] == 1


@pytest.mark.asyncio
async def test_timeout_raises_typed_error_without_retry():
    ctrl = DatabaseResilienceController(
        _settings(db_op_timeout_seconds=1, db_retry_attempts=3)
    )
    calls = {"n": 0}

    async def slow():
        calls["n"] += 1
        await asyncio.sleep(1.5)
        return "never"

    with pytest.raises(DatabaseTimeoutError):
        await ctrl.run(source="pharma", op_name="op", operation=slow)

    assert calls["n"] == 1


@pytest.mark.asyncio
async def test_bulkhead_rejects_when_inflight_limit_reached():
    ctrl = DatabaseResilienceController(
        _settings(db_bulkhead_max_inflight_per_source=1, db_retry_attempts=0)
    )
    gate = asyncio.Event()
    entered = asyncio.Event()

    async def blocking():
        entered.set()
        await gate.wait()
        return "done"

    task = asyncio.create_task(
        ctrl.run(source="pharma", op_name="op", operation=blocking)
    )
    await entered.wait()

    with pytest.raises(BulkheadRejectedError):
        await ctrl.run(source="pharma", op_name="op", operation=blocking)

    gate.set()
    assert await task == "done"
