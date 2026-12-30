"""Who may import whom in src/gmap. The rules and the reasons are in src/README.md.

A failure here means the code is in the wrong place: move it, do not widen the table.
"""

import ast
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).parent.parent / "src"

MODEL = "gmap.domain.model"
EXCEPTIONS = "gmap.domain.exceptions"
PORTS = "gmap.domain.ports"
COMMAND_HANDLERS = "gmap.domain.command_handlers"
ADAPTERS = "gmap.adapters"
ENTRYPOINTS = "gmap.entrypoints"

# Each layer, and the layers its files may import.
MAY_IMPORT = {
    MODEL: [MODEL],
    EXCEPTIONS: [MODEL, EXCEPTIONS],
    PORTS: [MODEL, EXCEPTIONS, PORTS],
    COMMAND_HANDLERS: [MODEL, EXCEPTIONS, PORTS, COMMAND_HANDLERS],
    ADAPTERS: [MODEL, EXCEPTIONS, PORTS, ADAPTERS],
    ENTRYPOINTS: [MODEL, EXCEPTIONS, PORTS, COMMAND_HANDLERS, ADAPTERS, ENTRYPOINTS],
}
MAY_USE_OTHER_PACKAGES = [ADAPTERS, ENTRYPOINTS]


def layer_of(name: str) -> str | None:
    for layer in MAY_IMPORT:
        if name == layer or name.startswith(layer + "."):
            return layer
    return None


def imported_names(source: str) -> list[str]:
    """Every import in the file, those inside functions too, as full dotted names."""
    names: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.append(alias.name)
        if isinstance(node, ast.ImportFrom):
            dots = "." * node.level
            module = node.module or ""
            for alias in node.names:
                names.append(f"{dots}{module}.{alias.name}")
    return names


def problems(layer: str, source: str) -> list[str]:
    found: list[str] = []
    for name in imported_names(source):
        package = name.split(".")[0]
        if name.startswith("."):
            found.append(f"{name}: write the full path, not a relative import")
        elif package == "gmap":
            if layer_of(name) not in MAY_IMPORT[layer]:
                found.append(f"{name}: {layer} may not import it")
        elif package not in sys.stdlib_module_names and layer not in MAY_USE_OTHER_PACKAGES:
            found.append(f"{name}: {layer} may use only the standard library")
    return found


def module_name(path: Path) -> str:
    return ".".join(path.relative_to(SRC).with_suffix("").parts)


CODE_FILES = [path for path in sorted(SRC.rglob("*.py")) if path.name != "__init__.py"]


@pytest.mark.parametrize("path", CODE_FILES, ids=module_name)
def test_a_file_imports_only_what_its_layer_may(path):
    layer = layer_of(module_name(path))
    assert layer is not None, "this folder is not one of the layers in src/README.md"
    assert problems(layer, path.read_text(encoding="utf-8")) == []


def test_package_files_stay_empty():
    for path in SRC.rglob("__init__.py"):
        assert path.read_text(encoding="utf-8").strip() == "", module_name(path)


@pytest.mark.parametrize(
    ("layer", "source"),
    [
        (MODEL, "import boto3"),
        (MODEL, "from gmap.domain.ports.agent_ports import Model"),
        (PORTS, "from openai import OpenAI"),
        (COMMAND_HANDLERS, "from gmap.adapters.deepseek import DeepSeekModel"),
        (COMMAND_HANDLERS, "from gmap import adapters"),
        (COMMAND_HANDLERS, "def f():\n    import boto3"),  # hidden inside a function
        (ADAPTERS, "from gmap.domain.command_handlers.loop import run_agent"),
        (ADAPTERS, "from gmap.entrypoints.api.http import reply"),
        (ADAPTERS, "from .secrets import SecretVault"),
    ],
)
def test_the_check_notices_a_forbidden_import(layer, source):
    assert len(problems(layer, source)) == 1


@pytest.mark.parametrize(
    ("layer", "source"),
    [
        (MODEL, "import json"),
        (COMMAND_HANDLERS, "from gmap.domain.ports.agent_ports import Model"),
        (ADAPTERS, "from openai import OpenAI"),
        (ENTRYPOINTS, "from gmap.adapters.deepseek import DeepSeekModel"),
    ],
)
def test_the_check_lets_an_allowed_import_through(layer, source):
    assert problems(layer, source) == []
