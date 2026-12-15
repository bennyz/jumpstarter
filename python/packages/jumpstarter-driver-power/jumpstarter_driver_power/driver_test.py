"""Telemetry adoption tests for the reference power drivers."""

from __future__ import annotations

import asyncio  # noqa: TID251
import logging

import pytest

from .driver import MockPower, SyncMockPower
from jumpstarter.metrics import DriverMetrics, get_registry
from jumpstarter.metrics._testing import reset_registry_for_tests
from jumpstarter.metrics.definitions import MetricConflictError


def _sample(series: str, **labels):
    for family in get_registry().collector_registry.collect():
        for sample in family.samples:
            if sample.name == series and all(
                sample.labels.get(key) == value for key, value in labels.items()
            ):
                return sample
    return None


def _new_power(cls=MockPower):
    return cls(labels={"jumpstarter.dev/name": "lab-01"}, children={})


def test_async_power_records_reading_metrics():
    reset_registry_for_tests()
    power = _new_power()

    async def readings() -> list:
        return [reading async for reading in power.read()]

    asyncio.run(readings())

    assert _sample(
        "jumpstarter_driver_power_reading_volts_count", exporter="lab-01", driver_type="power"
    ).value == 2.0
    assert _sample(
        "jumpstarter_driver_power_reading_amps_count", exporter="lab-01", driver_type="power"
    ).value == 2.0


def test_sync_power_records_reading_metrics():
    reset_registry_for_tests()
    power = _new_power(SyncMockPower)

    list(power.read())

    assert _sample(
        "jumpstarter_driver_power_reading_volts_count", driver_type="power"
    ) is not None




def test_reading_declaration_conflict_fails_before_recording():
    reset_registry_for_tests()
    try:
        power = _new_power()

        # Declare the same family with different help: the driver's declaration
        # must fail before it records anything, and the state must not have
        # moved.
        conflicting = DriverMetrics(
            namespace="power",
            driver_type=lambda: "power",
            logger=logging.getLogger("test-power-conflict"),
        )
        conflicting.histogram("reading_volts", "Different help", buckets=(0.0, 1.0))

        with pytest.raises(MetricConflictError):
            asyncio.run(anext(power.read()))

        assert power._state == "off"
    finally:
        # Leave no conflicting family behind for tests that share the process.
        reset_registry_for_tests()


def test_power_uses_the_declared_category():
    reset_registry_for_tests()
    power = _new_power()

    async def drain() -> None:
        async for _ in power.read():
            pass

    asyncio.run(drain())
    definitions = {d.name: d for d in get_registry().driver_catalog()}
    hist = definitions["jumpstarter_driver_power_reading_volts"]
    assert hist.namespace == "power"
    assert hist.type == "histogram"
