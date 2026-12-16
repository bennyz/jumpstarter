"""Class-level driver metric declarations (JEP-0013 Phase 4)."""

from __future__ import annotations

import itertools
import logging
import threading
from dataclasses import dataclass
from typing import Any

import pytest
import structlog

from jumpstarter.metrics import Counter, Gauge, Histogram
from jumpstarter.metrics._testing import reset_registry_for_tests
from jumpstarter.metrics.driver import declared_metrics

CORE_FAMILIES = 5
_serial = itertools.count()


class FakeDriver:
    """What a declaration needs from a driver: a category, a name and a logger."""

    driver_type = "power"
    name = "fallback"
    logger = logging.getLogger("test.driver.metrics")


class Package:
    """A driver package for the classes of one test.

    A declaration lasts as long as the process, like the class that makes it,
    so tests that declare one name in different ways use different packages.
    """

    def __init__(self, name: str) -> None:
        self.name = name
        self.module = f"jumpstarter_driver_{name}.driver"

    def declare(self, **attributes) -> Any:
        """A driver class in this package with the given class attributes."""
        return type("Fake", (FakeDriver,), {"__module__": self.module, **attributes})

    def series(self, name: str) -> str:
        return f"jumpstarter_driver_{self.name}_{name}"


@pytest.fixture
def package() -> Package:
    return Package(f"fake{next(_serial)}")


def _sample(registry, series: str, **labels):
    for family in registry.collector_registry.collect():
        for sample in family.samples:
            if sample.name == series and all(sample.labels.get(key) == value for key, value in labels.items()):
                return sample
    return None


# -- declaration ----------------------------------------------------------


def test_counter_is_named_after_the_package_and_gets_total(fresh_registry):
    cls = Package("naming").declare(cycles=Counter("cycles", "Cycles"))

    cls().cycles.inc()

    assert cls.cycles.definition.name == "jumpstarter_driver_naming_cycles_total"
    assert cls.cycles.definition.source == "jumpstarter_driver_naming.driver:Fake.cycles"
    sample = _sample(fresh_registry, "jumpstarter_driver_naming_cycles_total")
    assert sample.labels == {"exporter": "fallback", "driver_type": "power"}
    assert sample.value == 1.0


def test_histogram_uses_declared_buckets(fresh_registry, package):
    cls = package.declare(settle=Histogram("settle_seconds", "Settle", buckets=(1, 2)))

    cls().settle.observe(1.5)

    assert cls.settle.definition.buckets == (1.0, 2.0)
    assert _sample(fresh_registry, package.series("settle_seconds_bucket"), le="2.0").value == 1.0


def test_gauge_sets_and_increments(fresh_registry, package):
    driver = package.declare(active=Gauge("active", "Active"))()

    driver.active.set(3)
    driver.active.inc()
    driver.active.inc(-2)

    assert _sample(fresh_registry, package.series("active")).value == 2.0


@pytest.mark.parametrize("name", ["", "Bad", "has space", "1st", "cycles_total", "settle_bucket"])
def test_invalid_names_fail_at_class_creation(name, package):
    with pytest.raises(ValueError, match=r"Fake\.metric"):
        package.declare(metric=Counter(name, "Help"))


@pytest.mark.parametrize("labels", [("exporter",), ("driver_type",), ("bad-label",), ("result", "result"), ("le",)])
def test_invalid_labels_fail_at_class_creation(labels, package):
    with pytest.raises(ValueError):
        package.declare(metric=Histogram("metric", "Help", labels=labels))


def test_unsorted_buckets_fail_at_class_creation(package):
    with pytest.raises(ValueError, match="sorted"):
        package.declare(metric=Histogram("metric", "Help", buckets=(2, 1)))


@pytest.mark.parametrize(
    ("second", "message"),
    [
        (Gauge("metric", "Help"), r"type was 'histogram', now 'gauge'"),
        (Histogram("metric", "Other", buckets=(1.0,)), r"help was 'Help', now 'Other'"),
        (Histogram("metric", "Help", labels=("result",), buckets=(1.0,)), r"labels was \(\), now \('result',\)"),
        (Histogram("metric", "Help", buckets=(2.0,)), r"buckets was \(1\.0,\), now \(2\.0,\)"),
    ],
)
def test_conflicting_declaration_names_the_field_and_the_first_class(second, message, package):
    package.declare(metric=Histogram("metric", "Help", buckets=(1.0,)))

    with pytest.raises(ValueError, match=message) as raised:
        package.declare(other=second)

    assert "Fake.other" in str(raised.value)
    assert f"first declared at {package.module}:Fake.metric" in str(raised.value)


def test_counter_and_gauge_cannot_share_a_name(package):
    package.declare(metric=Counter("metric", "Help"))

    with pytest.raises(ValueError, match="type was 'counter', now 'gauge'"):
        package.declare(metric=Gauge("metric", "Help"))


def test_identical_declarations_share_one_family(fresh_registry, package):
    first = package.declare(cycles=Counter("cycles", "Cycles"))()
    second = package.declare(cycles=Counter("cycles", "Cycles"))()

    first.cycles.inc()
    second.cycles.inc()

    assert _sample(fresh_registry, package.series("cycles_total")).value == 2.0


def test_declaring_registers_nothing(fresh_registry, package):
    package.declare(cycles=Counter("cycles", "Cycles"))()

    assert len(list(fresh_registry.collector_registry.collect())) == CORE_FAMILIES


def test_declared_metrics_lists_every_declaration(package):
    package.declare(cycles=Counter("cycles", "Cycles"), active=Gauge("active", "Active"))

    assert [definition.name for definition in declared_metrics() if definition.namespace == package.name] == [
        package.series("active"),
        package.series("cycles_total"),
    ]


def test_an_annotated_declaration_fails_when_the_driver_is_created():
    @dataclass(kw_only=True)
    class Annotated(FakeDriver):
        annotated: Counter = Counter("annotated", "Annotated")  # noqa: RUF009 - the mistake under test

    with pytest.raises(AttributeError, match=r"Annotated\.annotated is a metric declaration"):
        Annotated()


# -- recording ------------------------------------------------------------


def test_a_handle_has_only_the_verbs_of_its_type(package):
    driver = package.declare(cycles=Counter("cycles", "Cycles"), settle=Histogram("settle", "Settle"))()

    with pytest.raises(AttributeError):
        driver.cycles.observe(1)
    with pytest.raises(AttributeError):
        driver.settle.inc()


def test_declared_labels_are_bound_by_name(fresh_registry, package):
    driver = package.declare(cycles=Counter("cycles", "Cycles", labels=("result", "mode")))()

    driver.cycles.labels(result="success").labels(mode="fast").inc()

    assert _sample(fresh_registry, package.series("cycles_total"), result="success", mode="fast") is not None


def test_wrong_label_names_raise_at_the_call(fresh_registry, package):
    driver = package.declare(cycles=Counter("cycles", "Cycles", labels=("result",)))()

    with pytest.raises(ValueError, match="Incorrect label names"):
        driver.cycles.inc()
    with pytest.raises(ValueError, match="Incorrect label names"):
        driver.cycles.labels(outcome="success").inc()


@pytest.mark.parametrize("label", ["exporter", "driver_type", "result"])
def test_a_label_cannot_be_set_twice(label, package):
    handle = package.declare(cycles=Counter("cycles", "Cycles", labels=("result",)))().cycles.labels(result="success")

    with pytest.raises(ValueError, match="already set"):
        handle.labels(**{label: "other"})


def test_driver_type_comes_from_the_class_of_the_instance(fresh_registry, package):
    cls = package.declare(cycles=Counter("cycles", "Cycles"))
    storage = type("Storage", (cls,), {"driver_type": "storage"})

    cls().cycles.inc()
    storage().cycles.inc()

    assert _sample(fresh_registry, package.series("cycles_total"), driver_type="power") is not None
    assert _sample(fresh_registry, package.series("cycles_total"), driver_type="storage") is not None


def test_exporter_is_resolved_when_the_sample_is_recorded(fresh_registry, package):
    handle = package.declare(cycles=Counter("cycles", "Cycles"))().cycles

    handle.inc()
    with structlog.contextvars.bound_contextvars(exporter="lab-01"):
        handle.inc()

    assert _sample(fresh_registry, package.series("cycles_total"), exporter="fallback") is not None
    assert _sample(fresh_registry, package.series("cycles_total"), exporter="lab-01") is not None


def test_a_held_handle_records_into_the_current_registry(fresh_registry, package):
    handle = package.declare(cycles=Counter("cycles", "Cycles"))().cycles
    handle.inc()

    replacement = reset_registry_for_tests()
    handle.inc()

    assert _sample(replacement, package.series("cycles_total")).value == 1.0


def test_a_rejected_value_is_logged_and_does_not_raise(fresh_registry, caplog, package):
    driver = package.declare(cycles=Counter("cycles", "Cycles"))()

    with caplog.at_level(logging.WARNING, logger="test.driver.metrics"):
        driver.cycles.inc(-1)

    assert [record.message for record in caplog.records] == ["Failed to record driver metric"]
    assert caplog.records[0].metric == package.series("cycles_total")


def test_counter_and_histogram_carry_the_lease_exemplar(fresh_registry, package):
    driver = package.declare(cycles=Counter("cycles", "Cycles"), settle=Histogram("settle", "Settle", buckets=(1.0,)))()

    with structlog.contextvars.bound_contextvars(client="alice", lease_id="lease-1"):
        driver.cycles.inc()
        driver.settle.observe(0.5)

    expected = {"client": "alice", "lease_id": "lease-1"}
    assert _sample(fresh_registry, package.series("cycles_total")).exemplar.labels == expected
    assert _sample(fresh_registry, package.series("settle_bucket"), le="1.0").exemplar.labels == expected


def test_concurrent_first_samples_create_one_family(fresh_registry, package):
    driver = package.declare(cycles=Counter("cycles", "Cycles"))()
    barrier = threading.Barrier(8)
    failures: list[BaseException] = []

    def record() -> None:
        barrier.wait()
        try:
            driver.cycles.inc()
        except Exception as exc:  # noqa: BLE001 - recorded for the assertion
            failures.append(exc)

    threads = [threading.Thread(target=record) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert failures == []
    assert _sample(fresh_registry, package.series("cycles_total")).value == 8.0
