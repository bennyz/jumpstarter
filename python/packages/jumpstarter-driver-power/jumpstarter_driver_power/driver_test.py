"""Telemetry adoption tests for the reference power drivers."""

from __future__ import annotations

import asyncio  # noqa: TID251

from .driver import MockPower, SyncMockPower
from jumpstarter.metrics import get_registry
from jumpstarter.metrics._testing import reset_registry_for_tests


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


def test_both_power_drivers_share_one_declaration():
    definition = MockPower.reading_volts.definition

    assert definition.name == "jumpstarter_driver_power_reading_volts"
    assert definition.namespace == "power"
    assert definition.type == "histogram"
    assert SyncMockPower.reading_volts is MockPower.reading_volts
