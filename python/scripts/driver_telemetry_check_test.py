"""Tests for the workspace driver-telemetry check."""

from __future__ import annotations

import json

import driver_telemetry_check as telemetry_check
import pytest

from jumpstarter.driver import Driver
from jumpstarter.metrics import Counter

_DRIVER_MODULE = "from jumpstarter.driver import Driver\n\n\nclass {name}(Driver):\n    driver_type = 'power'\n"
_NOT_IMPORTED = "raise RuntimeError('the check imported a test module')\n"


def _driver(name: str, driver_type: str | None, base: type = Driver, package: str = "checked", **attributes):
    body = {"__module__": f"jumpstarter_driver_{package}.driver", **attributes}
    if driver_type is not None:
        body["driver_type"] = driver_type
    return type(name, (base,), body)


def _write_package(root, package: str, files: dict[str, str]) -> None:
    for relative, source in files.items():
        path = root / package / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)


def test_discover_packages_returns_import_names(tmp_path):
    for name in ("jumpstarter-driver-http-power", "jumpstarter-driver-power"):
        (tmp_path / "python" / "packages" / name).mkdir(parents=True)
        (tmp_path / "python" / "packages" / name / "pyproject.toml").write_text("[project]\n")
    (tmp_path / "python" / "packages" / "jumpstarter-driver-empty").mkdir()

    assert telemetry_check.discover_packages(tmp_path) == ["jumpstarter_driver_http_power", "jumpstarter_driver_power"]


def test_import_packages_loads_every_module_except_the_tests(tmp_path, monkeypatch):
    package = "jumpstarter_driver_walked"
    _write_package(
        tmp_path,
        package,
        {
            "__init__.py": "",
            "driver.py": _DRIVER_MODULE.format(name="Top"),
            "nested/__init__.py": "",
            "nested/extra.py": _DRIVER_MODULE.format(name="Nested"),
            "driver_test.py": _NOT_IMPORTED,
            "test_driver.py": _NOT_IMPORTED,
            "conftest.py": _NOT_IMPORTED,
            "tests/__init__.py": "",
            "tests/helpers.py": _NOT_IMPORTED,
        },
    )
    monkeypatch.syspath_prepend(tmp_path)

    telemetry_check.import_packages([package])

    assert [telemetry_check.class_ref(cls) for cls in telemetry_check.driver_classes([package])] == [
        f"{package}.driver:Top",
        f"{package}.nested.extra:Nested",
    ]


def test_import_packages_fails_on_a_module_that_cannot_be_imported(tmp_path, monkeypatch):
    package = "jumpstarter_driver_unimportable"
    _write_package(
        tmp_path,
        package,
        {"__init__.py": "", "nested/__init__.py": "import a_module_that_is_not_installed\n"},
    )
    monkeypatch.syspath_prepend(tmp_path)

    with pytest.raises(ModuleNotFoundError, match="a_module_that_is_not_installed"):
        telemetry_check.import_packages([package])


def test_driver_classes_lists_the_loaded_subclasses_of_the_packages():
    power = _driver("ListedPower", "power", package="listed")
    child = _driver("ListedChild", None, base=power, package="listed")
    _driver("Elsewhere", "power", package="unlisted")

    assert telemetry_check.driver_classes(["jumpstarter_driver_listed", "jumpstarter_driver_absent"]) == [child, power]


def test_guard_sees_an_inherited_category():
    interface = type("Interface", (), {"driver_type": "storage"})
    inherited = type("Inherited", (interface, Driver), {"__module__": "jumpstarter_driver_checked.driver"})

    assert telemetry_check.check_guard([inherited], set()) == []


def test_guard_accepts_a_class_in_the_baseline():
    legacy = _driver("Legacy", None)

    assert telemetry_check.check_guard([legacy], {"jumpstarter_driver_checked.driver:Legacy"}) == []


def test_guard_rejects_an_uncategorised_class_next_to_a_baselined_one():
    classes = [_driver("Legacy", None), _driver("Newcomer", None)]

    errors = telemetry_check.check_guard(classes, {"jumpstarter_driver_checked.driver:Legacy"})

    assert errors == [
        (
            "jumpstarter_driver_checked.driver:Newcomer: driver_type is 'other'; "
            "set a category or add the class to the baseline"
        )
    ]


@pytest.mark.parametrize("entry", ["jumpstarter_driver_checked.driver:Power", "jumpstarter_driver_checked.driver:Gone"])
def test_guard_rejects_a_stale_baseline_entry(entry):
    errors = telemetry_check.check_guard([_driver("Power", "power")], {entry})

    assert errors == [f"{entry}: stale baseline entry (the class has a category or no longer exists); remove the line"]


def test_guard_rejects_an_undocumented_type():
    errors = telemetry_check.check_guard([_driver("Rocket", "rocket")], set())

    assert len(errors) == 1
    assert errors[0].startswith("jumpstarter_driver_checked.driver:Rocket: undocumented driver_type 'rocket'")


def test_catalog_lists_core_families_and_declared_driver_metrics():
    _driver("CatalogPower", "power", checked_cycles=Counter("checked_cycles", "Cycles", labels=("result",)))

    rows = {row["name"]: row for row in telemetry_check.build_catalog()}

    assert "jumpstarter_operations_total" in rows
    assert rows["jumpstarter_driver_checked_checked_cycles_total"] == {
        "name": "jumpstarter_driver_checked_checked_cycles_total",
        "short_name": "checked_cycles",
        "namespace": "checked",
        "type": "counter",
        "help": "Cycles",
        "labels": ["result"],
        "buckets": None,
        "package": "jumpstarter-driver-checked",
        "source": "jumpstarter_driver_checked.driver:CatalogPower.checked_cycles",
    }


def test_catalog_reports_added_removed_and_changed(tmp_path):
    catalog = tmp_path / "catalog.json"
    catalog.write_text(
        json.dumps({"metrics": [{"name": "old", "help": "h"}, {"name": "same", "help": "h"}]})
    )
    rows = [{"name": "same", "help": "changed"}, {"name": "new", "help": "h"}]

    errors = telemetry_check.check_catalog(catalog, rows)

    assert "catalog.json: removed old" in errors
    assert "catalog.json: added new" in errors
    assert "catalog.json: changed same" in errors


def test_catalog_rejects_stale_allowlist(tmp_path):
    catalog = tmp_path / "catalog.json"
    catalog.write_text(json.dumps({"driver_type_allowlist": ["made-up"], "metrics": []}))

    errors = telemetry_check.check_catalog(catalog, [])

    assert len(errors) == 1
    assert "driver_type_allowlist" in errors[0]


def test_catalog_accepts_matching_allowlist(tmp_path):
    catalog = tmp_path / "catalog.json"
    catalog.write_text(
        json.dumps(
            {
                "driver_type_allowlist": list(telemetry_check.DOCUMENTED_DRIVER_TYPES),
                "metrics": [],
            }
        )
    )

    assert telemetry_check.check_catalog(catalog, []) == []


def test_write_catalog_is_sorted_and_complete(tmp_path):
    catalog = tmp_path / "catalog.json"
    rows = [
        {"name": "jumpstarter_operations_total", "package": "jumpstarter"},
        {"name": "jumpstarter_driver_power_cycles_total", "package": "jumpstarter-driver-power"},
    ]
    telemetry_check.write_catalog(catalog, rows)

    payload = json.loads(catalog.read_text())
    assert payload["metrics"] == rows
    assert payload["driver_type_allowlist"] == list(telemetry_check.DOCUMENTED_DRIVER_TYPES)


def test_docs_contract_requires_page_and_categories(tmp_path):
    errors = telemetry_check.check_docs(tmp_path)
    assert any("missing" in error for error in errors)

    page = tmp_path / telemetry_check._DOCS_RELATIVE
    page.parent.mkdir(parents=True)
    page.write_text(" ".join((*telemetry_check._DOC_REQUIRED, *telemetry_check.DOCUMENTED_DRIVER_TYPES)))
    assert telemetry_check.check_docs(tmp_path) == []
