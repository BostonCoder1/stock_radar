"""Verify canonical source layout, model origins and dependency boundaries."""

import ast
import json
import os
import subprocess
import sys
from graphlib import TopologicalSorter
from importlib import import_module
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[3]
INGESTION_ROOT = PROJECT_ROOT / "src" / "stock_radar" / "ingestion"


def imported_modules(path: Path) -> set[str]:
    """Collect absolute imports for a source-level dependency graph."""
    imports: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.ImportFrom):
            imports.update(from_import_modules(node, path))
        elif isinstance(node, ast.Import):
            imports.update(alias.name for alias in node.names)
    return imports


def from_import_modules(node: ast.ImportFrom, path: Path) -> set[str]:
    """Resolve package-relative imports and imported submodules accurately."""
    base = node.module or ""
    if node.level:
        parents = path.relative_to(PROJECT_ROOT / "src").parent.parts
        prefix = parents[: len(parents) - node.level + 1]
        base = ".".join((*prefix, *base.split("."))).rstrip(".")
    modules: set[str] = set()
    for alias in node.names:
        candidate = f"{base}.{alias.name}"
        modules.add(candidate if is_local_module(candidate) else base)
    return modules


def is_local_module(name: str) -> bool:
    """Distinguish a source submodule from a class/function import."""
    path = (PROJECT_ROOT / "src").joinpath(*name.split("."))
    return (
        path.with_suffix(".py").is_file() or (path / "__init__.py").is_file()
    )


@pytest.fixture
def dependency_graph() -> dict[str, set[str]]:
    graph: dict[str, set[str]] = {}
    for path in INGESTION_ROOT.rglob("*.py"):
        parts = path.relative_to(PROJECT_ROOT / "src").with_suffix("").parts
        module_name = ".".join(
            parts[:-1] if parts[-1] == "__init__" else parts
        )
        graph[module_name] = imported_modules(path)
    return graph


def dependency_closure(graph: dict[str, set[str]], module: str) -> set[str]:
    """Include transitive dependencies, including pure policy validators."""
    dependencies: set[str] = set()
    pending = [module]
    while pending:
        current = pending.pop()
        if current in dependencies:
            continue
        dependencies.add(current)
        pending.extend(graph.get(current, set()) - dependencies)
    return dependencies


def test_ingestion_modules_have_no_circular_imports(
    dependency_graph: dict[str, set[str]]
) -> None:
    order = list(TopologicalSorter(dependency_graph).static_order())
    assert set(dependency_graph).issubset(order)
    assert len(order) == len(set(order))


@pytest.mark.parametrize(
    "path", sorted((INGESTION_ROOT / "contracts").glob("*.py"))
)
def test_contract_dependencies_exclude_network_and_storage(
    path: Path,
    dependency_graph: dict[str, set[str]],
) -> None:
    module = "stock_radar.ingestion.contracts"
    if path.stem != "__init__":
        module += "." + path.stem
    dependencies = dependency_closure(dependency_graph, module)
    forbidden = (
        "urllib",
        "http",
        "sqlite3",
        "requests",
        "httpx",
        "stock_radar.ingestion.transport",
        "stock_radar.ingestion.adapters",
        "stock_radar.ingestion.acquisition",
    )
    assert not any(name.startswith(forbidden) for name in dependencies)


@pytest.mark.parametrize("path", sorted(INGESTION_ROOT.rglob("*.py")))
def test_implementation_uses_only_canonical_ingestion_imports(
    path: Path,
) -> None:
    imports = imported_modules(path)
    assert all(
        module == "stock_radar.ingestion"
        or module.startswith("stock_radar.ingestion.")
        for module in imports
        if module.startswith("stock_radar.")
    )


def test_imported_workflow_is_loaded_from_src() -> None:
    module = import_module("stock_radar.ingestion.acquisition.workflow")
    assert (
        Path(module.__file__).resolve()
        == INGESTION_ROOT / "acquisition" / "workflow.py"
    )


def test_checkout_imports_have_one_canonical_package_search_path() -> None:
    script = (
        "import json, stock_radar; "
        "from stock_radar.ingestion.acquisition.workflow import Acquirer; "
        "import inspect; "
        "print(json.dumps([stock_radar.__path__, inspect.getfile(Acquirer)]))"
    )
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=PROJECT_ROOT,
        check=True,
        capture_output=True,
        text=True,
        env=dict(os.environ, PYTHONPATH=str(PROJECT_ROOT / "src")),
    )
    search_paths, workflow_file = json.loads(completed.stdout)
    assert search_paths == [str(PROJECT_ROOT / "src/stock_radar")]
    assert Path(workflow_file) == INGESTION_ROOT / "acquisition/workflow.py"


@pytest.mark.parametrize(
    "class_name", ["MassiveAdapter", "FmpAdapter", "SecEdgarAdapter"]
)
def test_each_provider_adapter_has_exactly_one_class_definition(
    class_name: str,
) -> None:
    definitions: list[Path] = []
    for path in (PROJECT_ROOT / "src/stock_radar").rglob("*.py"):
        if any(
            isinstance(node, ast.ClassDef) and node.name == class_name
            for node in ast.walk(ast.parse(path.read_text()))
        ):
            definitions.append(path)
    assert len(definitions) == 1
    assert definitions[0].parent == INGESTION_ROOT / "adapters"


def test_package_root_contains_only_approved_source_packages() -> None:
    package_root = PROJECT_ROOT / "src/stock_radar"
    extra_sources = _unexpected_source_files(package_root)
    assert set(extra_sources) == {
        package_root / "__init__.py",
        package_root / "agents/__init__.py",
        package_root / "application.py",
        package_root / "__main__.py",
    }
    assert not (package_root / "adapters").exists()
    assert not (PROJECT_ROOT / "stock_radar").exists()


_AGENT_PACKAGES = (
    "harness",
    "tools",
    "fundamental",
    "technical",
    "sector_macro",
    "risk",
    "decision",
    "critic",
    "evaluation",
)


def _unexpected_source_files(package_root: Path) -> list[Path]:
    approved = (
        INGESTION_ROOT,
        package_root / "api",
        package_root / "pipelines",
        *(package_root / "agents" / key for key in _AGENT_PACKAGES),
    )
    return [
        path
        for path in package_root.rglob("*")
        if path.suffix in {".py", ".pyi"}
        and not any(path.is_relative_to(directory) for directory in approved)
    ]


@pytest.mark.parametrize("provider", ["massive", "fmp", "sec_edgar"])
def test_provider_modules_are_loaded_from_canonical_adapters(
    provider: str,
) -> None:
    module = import_module(
        f"stock_radar.ingestion.adapters.{provider}_adapter"
    )
    assert Path(module.__file__).resolve() == (
        INGESTION_ROOT / "adapters" / f"{provider}_adapter.py"
    )


def _allowed_package_imports(path: Path) -> tuple[str, ...]:
    allowed = ("stock_radar.ingestion.",)
    if path.is_relative_to(PROJECT_ROOT / "tests/pipelines") or path == Path(
        __file__
    ):
        allowed += ("stock_radar.pipelines.",)
    if path.is_relative_to(PROJECT_ROOT / "tests/api") or path == Path(
        __file__
    ):
        allowed += ("stock_radar.api.",)
    if path.is_relative_to(PROJECT_ROOT / "tests/agents"):
        allowed += tuple(
            "stock_radar." + "agents." + key + "." for key in _AGENT_PACKAGES
        )
    return allowed


@pytest.mark.parametrize(
    "path", sorted((PROJECT_ROOT / "tests").rglob("*.py"))
)
def test_tests_use_only_canonical_package_imports(path: Path) -> None:
    allowed = _allowed_package_imports(path)
    for module in imported_modules(path):
        if module.startswith("stock_radar."):
            assert module.startswith(allowed) or (
                path.is_relative_to(PROJECT_ROOT / "tests/agents")
                and module.removeprefix("stock_radar.")
                in {"application", "__main__"}
            )
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if (
                node.value.startswith("stock_radar.")
                and node.value != "stock_radar."
            ):
                assert (
                    node.value == "stock_radar.ingestion"
                    or node.value.startswith(allowed)
                )


def test_relative_imports_are_resolved_for_dependency_checks() -> None:
    node = ast.parse("from . import fmp_adapter").body[0]
    assert isinstance(node, ast.ImportFrom)
    path = INGESTION_ROOT / "adapters/__init__.py"
    assert from_import_modules(node, path) == {
        "stock_radar.ingestion.adapters.fmp_adapter"
    }
