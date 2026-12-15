from abc import ABCMeta, abstractmethod
from collections.abc import AsyncGenerator, Generator
from typing import TYPE_CHECKING, Any

from .common import PowerReading
from jumpstarter.driver import Driver, export

if TYPE_CHECKING:
    from jumpstarter.metrics.driver import DriverMetrics


class PowerInterface(metaclass=ABCMeta):
    """Interface for power drivers.

    Drivers may also export an optional ``status()`` returning the power state (for
    example "on", "off" or "unknown"). It is not abstract, so drivers that can't
    report their state don't need it; ``PowerClient.status()`` returns None for them.
    """

    driver_type = "power"

    @classmethod
    def client(cls) -> str:
        return "jumpstarter_driver_power.client.PowerClient"

    @abstractmethod
    async def on(self) -> None: ...

    @abstractmethod
    async def off(self) -> None: ...

    @abstractmethod
    async def read(self) -> AsyncGenerator[PowerReading, None]: ...


class VirtualPowerInterface(metaclass=ABCMeta):
    driver_type = "power"

    @classmethod
    def client(cls) -> str:
        return "jumpstarter_driver_power.client.VirtualPowerClient"

    @abstractmethod
    async def on(self) -> None: ...

    @abstractmethod
    async def off(self, destroy: bool = False) -> None: ...

    @abstractmethod
    async def read(self) -> AsyncGenerator[PowerReading, None]: ...




class _PowerTelemetry:
    """Shared telemetry for the reference power drivers (JEP-0013 Phase 4)."""

    if TYPE_CHECKING:
        # Provided by Driver, which every class using this mixin also inherits.
        # Declared here so the mixin type-checks on its own.
        metrics: DriverMetrics

        def emit_event(
            self,
            message: str,
            *,
            operation: str | None = None,
            result: str | None = None,
            fields: dict[str, Any] | None = None,
            severity: str | int = "info",
            event: str | None = None,
        ) -> None: ...

    def _reading_handles(self) -> dict[str, Any]:
        """Return the reading instruments.

        Declaring here makes a conflicting definition or an invalid name fail
        before any reading is recorded.
        """
        metrics = self.metrics
        volts = metrics.histogram(
            "reading_volts",
            "Voltage of the power reading",
            buckets=(0.0, 1.0, 3.3, 5.0, 12.0, 24.0),
        )
        amps = metrics.histogram(
            "reading_amps",
            "Current of the power reading",
            buckets=(0.0, 0.1, 0.5, 1.0, 2.0, 5.0, 10.0),
        )
        return {"volts": volts, "amps": amps}

    def _record_reading(self, reading: PowerReading) -> None:
        handles = self._reading_handles()
        handles["volts"].observe(reading.voltage)
        handles["amps"].observe(reading.current)


class MockPower(PowerInterface, _PowerTelemetry, Driver):
    """
    MockPower is a mock driver implementing the PowerInterface

    >>> with serve(MockPower()) as power:
    ...     power.on()
    ...     assert power.status() == "on"
    ...     power.off()
    ...     assert power.status() == "off"
    ...
    ...     assert list(power.read()) == [
    ...         PowerReading(voltage=0.0, current=0.0),
    ...         PowerReading(voltage=5.0, current=2.0),
    ...     ]
    """

    _state: str = "off"

    async def _transition(self, state: str) -> None:
        self.logger.info("power %s", state)
        self._state = state
        self.emit_event(f"power {state}", operation=state, result="success")

    @export
    async def on(self) -> None:
        await self._transition("on")

    @export
    async def off(self) -> None:
        await self._transition("off")

    @export
    async def status(self) -> str:
        return self._state

    @export
    async def read(self) -> AsyncGenerator[PowerReading, None]:
        for reading in (
            PowerReading(voltage=0.0, current=0.0),
            PowerReading(voltage=5.0, current=2.0),
        ):
            self._record_reading(reading)
            yield reading


class SyncMockPower(PowerInterface, _PowerTelemetry, Driver):
    """
    SyncMockPower is a mock driver implementing the PowerInterface

    >>> with serve(SyncMockPower()) as power:
    ...     power.on()
    ...     assert power.status() == "on"
    ...     power.off()
    ...     assert power.status() == "off"
    ...
    ...     assert list(power.read()) == [
    ...         PowerReading(voltage=0.0, current=0.0),
    ...         PowerReading(voltage=5.0, current=2.0),
    ...     ]
    """

    _state: str = "off"

    def _transition(self, state: str) -> None:
        self.logger.info("power %s", state)
        self._state = state
        self.emit_event(f"power {state}", operation=state, result="success")

    @export
    def on(self) -> None:
        self._transition("on")

    @export
    def off(self) -> None:
        self._transition("off")

    @export
    def status(self) -> str:
        return self._state

    @export
    def read(self) -> Generator[PowerReading, None]:
        for reading in (
            PowerReading(voltage=0.0, current=0.0),
            PowerReading(voltage=5.0, current=2.0),
        ):
            self._record_reading(reading)
            yield reading
