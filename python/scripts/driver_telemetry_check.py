"""Workspace driver-telemetry check (JEP-0013 Phase 4).

Imports every module of every workspace driver package and reads the loaded
classes, so it sees what an exporter sees: an inherited ``driver_type`` and the
metrics declared as class attributes. It needs the whole workspace installed
(``make sync``). Enforces the ``driver_type`` baseline and documented set, builds
and diffs the metric catalog, and asserts the docs contract.

Run ``make driver-telemetry-check`` from ``python/``; set ``UPDATE_CATALOG=1`` to
rewrite the catalog.
"""

from __future__ import annotations

import importlib
import json
import os
import pkgutil
from pathlib import Path

from jumpstarter.driver import Driver
from jumpstarter.metrics.definitions import MetricDefinition
from jumpstarter.metrics.driver import declared_metrics
from jumpstarter.metrics.registry import MetricsRegistry

DOCUMENTED_DRIVER_TYPES = (
    "automotive",
    "composite",
    "debug",
    "gpio",
    "phone",
    "network",
    "power",
    "serial",
    "storage",
    "testing",
    "video",
    "wireless",
)

_CATALOG_RELATIVE = Path("docs/source/_static/driver-telemetry-catalog.json")
_DOCS_RELATIVE = Path("docs/source/getting-started/guides/driver-telemetry.md")
_BASELINE_RELATIVE = Path("python/scripts/_driver_type_baseline.txt")

_DOC_REQUIRED = (
    "self.metrics.counter",
    "self.metrics.histogram",
    "with self.metrics.driver_type",
    "driver-telemetry-catalog.json",
    "_driver_type_baseline.txt",
    "HTTP server",
)


def repo_root(start: Path | None = None) -> Path:
    """Walk up from ``start`` until the repository markers are found."""
    current = (start or Path(__file__)).resolve()
    for candidate in (current, *current.parents):
        if (candidate / "python/packages").is_dir() and (candidate / "docs/source").is_dir():
            return candidate
    raise RuntimeError("could not locate the repository root")


def discover_packages(repo: Path) -> list[str]:
    """Import names of the workspace driver packages."""
    return sorted(
        path.name.replace("-", "_")
        for path in (repo / "python" / "packages").glob("jumpstarter-driver-*")
        if (path / "pyproject.toml").is_file()
    )


def _is_test_module(name: str) -> bool:
    return any(
        part in ("conftest", "tests") or part.startswith("test_") or part.endswith("_test")
        for part in name.split(".")
    )


def import_packages(packages: list[str]) -> None:
    """Import every module of ``packages`` except the tests, so that every driver class is loaded."""
    for package in packages:
        root = importlib.import_module(package)
        for module in pkgutil.walk_packages(root.__path__, f"{package}."):
            if not _is_test_module(module.name):
                # Imported here, before walk_packages does: it ignores an ImportError.
                importlib.import_module(module.name)


def class_ref(cls: type) -> str:
    return f"{cls.__module__}:{cls.__qualname__}"


def _subclasses(cls: type) -> set[type]:
    found = set()
    for subclass in cls.__subclasses__():
        found |= {subclass, *_subclasses(subclass)}
    return found


def driver_classes(packages: list[str]) -> list[type[Driver]]:
    """The loaded ``Driver`` subclasses defined in ``packages``."""
    return sorted(
        (cls for cls in _subclasses(Driver) if cls.__module__.partition(".")[0] in packages),
        key=class_ref,
    )


def read_baseline(repo: Path) -> set[str]:
    lines = (repo / _BASELINE_RELATIVE).read_text(encoding="utf-8").splitlines()
    return {line.strip() for line in lines if line.strip() and not line.startswith("#")}


def check_guard(classes: list[type[Driver]], baseline: set[str]) -> list[str]:
    uncategorised = {class_ref(cls) for cls in classes if cls.driver_type == "other"}
    errors = [
        f"{ref}: driver_type is 'other'; set a category or add the class to the baseline"
        for ref in sorted(uncategorised - baseline)
    ]
    errors += [
        f"{ref}: stale baseline entry (the class has a category or no longer exists); remove the line"
        for ref in sorted(baseline - uncategorised)
    ]
    errors += [
        f"{class_ref(cls)}: undocumented driver_type {cls.driver_type!r}; "
        f"documented set: {list(DOCUMENTED_DRIVER_TYPES)}"
        for cls in classes
        if cls.driver_type not in (*DOCUMENTED_DRIVER_TYPES, "other")
    ]
    return errors


def _definition_row(definition: MetricDefinition) -> dict:
    return {
        "name": definition.name,
        "short_name": definition.short_name,
        "namespace": definition.namespace,
        "type": definition.type,
        "help": definition.help,
        "labels": list(definition.labels),
        "buckets": list(definition.buckets) if definition.buckets is not None else None,
        "package": definition.package,
        "source": definition.source,
    }


def build_catalog() -> list[dict]:
    """The core families plus every driver metric declared by the imported packages."""
    definitions = [*MetricsRegistry().core_catalog(), *declared_metrics()]
    return sorted((_definition_row(d) for d in definitions), key=lambda row: (row["package"], row["name"]))


def check_catalog(path: Path, rows: list[dict]) -> list[str]:
    if not path.is_file():
        return [f"{path}: missing; run UPDATE_CATALOG=1 make driver-telemetry-check"]
    existing = json.loads(path.read_text(encoding="utf-8"))
    documented = list(DOCUMENTED_DRIVER_TYPES)
    stored = existing.get("driver_type_allowlist")
    errors = [] if stored == documented else [
        f"{path.name}: driver_type_allowlist is {stored!r}, want {documented!r}"
    ]
    old = {row["name"]: row for row in existing.get("metrics", [])}
    new = {row["name"]: row for row in rows}
    errors += [f"{path.name}: removed {name}" for name in sorted(set(old) - set(new))]
    errors += [f"{path.name}: added {name}" for name in sorted(set(new) - set(old))]
    errors += [
        f"{path.name}: changed {name}"
        for name in sorted(set(old) & set(new))
        if old[name] != new[name]
    ]
    return errors


def write_catalog(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "generated_by": "python/scripts/check-driver-telemetry.py",
        "driver_type_allowlist": list(DOCUMENTED_DRIVER_TYPES),
        "metrics": rows,
    }
    path.write_text(json.dumps(payload, indent=2, sort_keys=False) + "\n", encoding="utf-8")


def check_docs(repo: Path) -> list[str]:
    page = repo / _DOCS_RELATIVE
    if not page.is_file():
        return [f"{page}: missing"]
    text = page.read_text(encoding="utf-8")
    errors = [f"{page.name}: missing {needle!r}" for needle in _DOC_REQUIRED if needle not in text]
    errors += [
        f"{page.name}: missing category {category!r}"
        for category in DOCUMENTED_DRIVER_TYPES
        if category not in text
    ]
    return errors


def main(repo: Path | None = None, update: bool | None = None) -> int:
    repo = repo or repo_root()
    update = os.environ.get("UPDATE_CATALOG") == "1" if update is None else update

    packages = discover_packages(repo)
    import_packages(packages)
    classes = driver_classes(packages)
    rows = build_catalog()

    errors: list[str] = []
    if not packages:
        errors.append("no jumpstarter-driver-* packages discovered")
    errors += check_guard(classes, read_baseline(repo))
    errors += check_docs(repo)

    catalog_path = repo / _CATALOG_RELATIVE
    if update:
        write_catalog(catalog_path, rows)
        print(f"wrote {catalog_path.relative_to(repo)} ({len(rows)} rows)")
    else:
        errors += check_catalog(catalog_path, rows)

    if errors:
        print(f"driver telemetry check failed ({len(errors)} problem(s)):")
        for error in errors:
            print(f"  - {error}")
        return 1

    print(
        f"driver telemetry check passed "
        f"({len(packages)} packages, {len(classes)} driver classes, {len(rows)} catalog rows)"
    )
    return 0
