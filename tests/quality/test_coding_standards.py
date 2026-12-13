"""Enforce the project's function size and annotation requirements."""

import ast
import re
from pathlib import Path

import pytest


PROJECT_ROOT = Path(__file__).resolve().parents[2]
PYTHON_FILES = sorted(
    path
    for directory in ("src/stock_radar", "tests")
    for path in (PROJECT_ROOT / directory).rglob("*")
    if path.suffix in {".py", ".pyi"}
)


def executable_body_lines(function: ast.FunctionDef, source: str) -> int:
    """Count physical body lines, excluding docstrings, comments and blanks."""
    statements = function.body
    if ast.get_docstring(function) is not None:
        statements = statements[1:]
    if not statements:
        return 0
    body_lines = source.splitlines()[
        statements[0].lineno - 1 : function.end_lineno
    ]
    return sum(
        bool(line.strip()) and not line.lstrip().startswith("#")
        for line in body_lines
    )


@pytest.mark.parametrize("path", PYTHON_FILES)
def test_functions_meet_size_and_annotation_requirements(path: Path) -> None:
    source = path.read_text()
    for function in ast.walk(ast.parse(source)):
        if not isinstance(function, ast.FunctionDef):
            continue
        context = f"{path.name}:{function.lineno} {function.name}"
        assert executable_body_lines(function, source) <= 20, context
        assert function.returns is not None, context
        arguments = function.args
        parameters = (
            arguments.posonlyargs + arguments.args + arguments.kwonlyargs
        )
        parameters += [
            arg for arg in (arguments.vararg, arguments.kwarg) if arg
        ]
        assert all(
            parameter.annotation is not None
            or parameter.arg in {"self", "cls"}
            for parameter in parameters
        ), context


@pytest.mark.parametrize("path", PYTHON_FILES)
def test_python_module_names_use_snake_case(path: Path) -> None:
    assert re.fullmatch(r"[a-z_][a-z0-9_]*", path.stem), path.name


@pytest.mark.parametrize("path", PYTHON_FILES)
def test_class_and_function_names_follow_project_conventions(
    path: Path,
) -> None:
    for definition in ast.walk(ast.parse(path.read_text())):
        if isinstance(definition, ast.ClassDef):
            assert re.fullmatch(r"_?[A-Z][A-Za-z0-9]*", definition.name)
        elif isinstance(definition, (ast.FunctionDef, ast.AsyncFunctionDef)):
            assert re.fullmatch(r"[a-z_][a-z0-9_]*", definition.name)


@pytest.mark.parametrize("path", PYTHON_FILES)
def test_variable_names_follow_project_conventions(path: Path) -> None:
    nodes = list(ast.walk(ast.parse(path.read_text())))
    assigned_names = {
        node.id
        for node in nodes
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)
    }
    parameters = {node.arg for node in nodes if isinstance(node, ast.arg)}
    type_names = {"JsonValue", "EnumValue"}
    for name in (assigned_names | parameters) - type_names:
        assert re.fullmatch(r"[a-z_][a-z0-9_]*|[A-Z_][A-Z0-9_]*", name), name
