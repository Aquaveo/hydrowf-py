import importlib.util

import hydrowf


def test_version_comes_from_the_installed_distribution():
    assert isinstance(hydrowf.__version__, str) and hydrowf.__version__


def test_core_models_come_without_the_argo_extra():
    """The SDK needs core's models only: the runner is the server's, so hera (core's argo extra) stays out."""
    from hydrowf_core.models.entries import DataSource, DataType, Pipeline, Tool  # noqa: F401
    assert importlib.util.find_spec("hera") is None


def test_no_web_framework():
    """Framework-agnostic: a notebook, a script, a service or a portal use it alike, and none is imported."""
    import ast
    from pathlib import Path
    frameworks = {"django", "tethys_sdk", "tethys_apps", "flask", "fastapi", "starlette"}
    found = set()
    for path in Path(hydrowf.__file__).parent.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else \
                [node.module or ""] if isinstance(node, ast.ImportFrom) else []
            found |= {f"{path.name}: {n}" for n in names if n.split(".")[0] in frameworks}
    assert not found
