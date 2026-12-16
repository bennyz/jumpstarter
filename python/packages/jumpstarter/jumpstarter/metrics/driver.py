"""Driver metrics, declared as class attributes on a driver.

::

    class Power(Driver):
        cycles = Counter("cycles", "Power cycles", labels=("result",))

        @export
        def cycle(self) -> None:
            ...
            self.cycles.labels(result="success").inc()

A declaration is checked when the driver class is created, so a bad name, bad
buckets or a definition that conflicts with another class fails when the driver
module is imported. The Prometheus family is created in the current registry
when a sample is first recorded: importing a driver registers nothing, and a
registry replaced in tests needs nothing re-attached.

Declare without a type annotation. A dataclass makes an annotated attribute a
field and assigns it in ``__init__``, which a declaration refuses.

The dependency arrow is ``driver -> metrics``; nothing here imports
``jumpstarter.driver``.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from typing import Any, ClassVar, Self, cast, overload

import prometheus_client
from prometheus_client import CollectorRegistry

from .definitions import (
    MetricDefinition,
    conflict_message,
    driver_metric_name,
    prometheus_name,
    reserved_suffix,
)
from .registry import exemplars_from_log_context, exporter_from_log_context, get_registry

# prometheus_client >= 0.22 accepts any UTF-8 name, so the charset is checked here.
_NAME = re.compile(r"[a-z][a-z0-9_]*")
_FRAMEWORK_LABELS = ("exporter", "driver_type")

# Every declaration made in this process, by family name. A registry reset does
# not clear it: a definition belongs to its classes, not to a registry.
_DECLARED: dict[str, MetricDefinition] = {}


def declared_metrics() -> list[MetricDefinition]:
    """Every driver metric declared by a class imported so far."""
    return sorted(_DECLARED.values(), key=lambda definition: (definition.package, definition.name))


class _Handle:
    """One declared metric on one driver, with some label values bound."""

    def __init__(self, instrument: _Instrument[Any], driver: Any, labels: dict[str, str]) -> None:
        self._instrument = instrument
        self._driver = driver
        self._labels = labels

    def labels(self, **labels: str) -> Self:
        """Return a handle with more label values bound."""
        taken = labels.keys() & (self._labels.keys() | set(_FRAMEWORK_LABELS))
        if taken:
            raise ValueError(f"{self._instrument.definition.name}: labels {sorted(taken)} are already set")
        return type(self)(self._instrument, self._driver, {**self._labels, **labels})

    def _record(self, record: Callable[[Any], None]) -> None:
        # Everything is resolved per sample, so a handle kept across a registry
        # reset or a change of exporter name still records in the right place.
        family = get_registry().driver_family(self._instrument.family_name, self._instrument.new_family)
        # Raises ValueError unless exactly the declared labels are bound.
        child = family.labels(
            exporter=exporter_from_log_context(default=self._driver.name),
            driver_type=self._driver.driver_type,
            **self._labels,
        )
        # Same isolation as Driver._record_operation_metrics: a value Prometheus
        # rejects (a negative counter increment, an oversized exemplar) is
        # logged and must not fail the driver call.
        try:
            record(child)
        except Exception:
            self._driver.logger.warning(
                "Failed to record driver metric",
                extra={"metric": self._instrument.definition.name},
                exc_info=True,
            )


class CounterHandle(_Handle):
    def inc(self, amount: float = 1.0) -> None:
        self._record(lambda child: child.inc(amount, exemplar=exemplars_from_log_context()))


class HistogramHandle(_Handle):
    def observe(self, value: float) -> None:
        self._record(lambda child: child.observe(value, exemplar=exemplars_from_log_context()))


class GaugeHandle(_Handle):
    def set(self, value: float) -> None:
        self._record(lambda child: child.set(value))

    def inc(self, amount: float = 1.0) -> None:
        self._record(lambda child: child.inc(amount))


class _Instrument[H: _Handle]:
    """A metric declared in a driver class body."""

    _type: ClassVar[str]
    _family: ClassVar[type[Any]]
    _handle: ClassVar[type[_Handle]]

    definition: MetricDefinition
    family_name: str

    def __init__(self, name: str, help: str, *, labels: Sequence[str] = ()) -> None:
        self._name = name
        self._help = help
        self._labels = tuple(labels)
        self._buckets: tuple[float, ...] | None = None

    def __set_name__(self, owner: type, attr: str) -> None:
        where = f"{owner.__module__}:{owner.__qualname__}.{attr}"
        for word in (self._name, *self._labels):
            if not _NAME.fullmatch(word):
                raise ValueError(f"{where}: invalid metric or label name {word!r}")
        if suffix := reserved_suffix(self._name):
            raise ValueError(f"{where}: {self._name!r} must not end with {suffix!r}; prometheus_client appends it")
        if set(self._labels) & set(_FRAMEWORK_LABELS):
            raise ValueError(f"{where}: the labels {_FRAMEWORK_LABELS} are added to every driver metric")
        if len(set(self._labels)) != len(self._labels):
            raise ValueError(f"{where}: duplicate label in {self._labels}")

        package = owner.__module__.partition(".")[0]
        namespace = package.removeprefix("jumpstarter_driver_")
        self.family_name = prometheus_name(namespace, self._name)
        self.definition = MetricDefinition(
            name=driver_metric_name(namespace, self._name, self._type),
            short_name=self._name,
            namespace=namespace,
            type=self._type,
            help=self._help,
            labels=self._labels,
            buckets=self._buckets,
            package=package.replace("_", "-"),
            source=where,
        )
        self.new_family(None)  # prometheus_client checks the buckets and its own reserved label names

        declared = _DECLARED.setdefault(self.family_name, self.definition)
        if declared.identity() != self.definition.identity():
            raise ValueError(
                f"{where}: {conflict_message(self.definition, declared)}; first declared at {declared.source}"
            )

    def new_family(self, registry: CollectorRegistry | None) -> Any:
        """Create the Prometheus family. ``None`` builds it without registering it."""
        options = {} if self._buckets is None else {"buckets": self._buckets}
        return self._family(
            self.family_name,
            self._help,
            (*_FRAMEWORK_LABELS, *self._labels),
            registry=registry,
            **options,
        )

    @overload
    def __get__(self, driver: None, owner: type) -> Self: ...

    @overload
    def __get__(self, driver: object, owner: type | None = None) -> H: ...

    def __get__(self, driver: object | None, owner: type | None = None) -> Self | H:
        if driver is None:
            return self
        return cast("H", self._handle(self, driver, {}))

    def __set__(self, driver: object, value: object) -> None:
        raise AttributeError(
            f"{self.definition.source} is a metric declaration and cannot be assigned; "
            "if it has a type annotation, remove it"
        )


class Counter(_Instrument[CounterHandle]):
    """A value that only goes up, exposed as ``<name>_total``. Record with ``inc()``."""

    _type, _family, _handle = "counter", prometheus_client.Counter, CounterHandle


class Histogram(_Instrument[HistogramHandle]):
    """A distribution of observed values. Record with ``observe()``."""

    _type, _family, _handle = "histogram", prometheus_client.Histogram, HistogramHandle

    def __init__(
        self,
        name: str,
        help: str,
        *,
        labels: Sequence[str] = (),
        buckets: Sequence[float] | None = None,
    ) -> None:
        super().__init__(name, help, labels=labels)
        self._buckets = None if buckets is None else tuple(float(bucket) for bucket in buckets)


class Gauge(_Instrument[GaugeHandle]):
    """A value that goes up and down. Record with ``set()`` or ``inc()``."""

    _type, _family, _handle = "gauge", prometheus_client.Gauge, GaugeHandle
