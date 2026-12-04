import importlib.util

import hydrowf


def test_version_comes_from_the_installed_distribution():
    assert isinstance(hydrowf.__version__, str) and hydrowf.__version__


def test_core_models_come_without_the_argo_extra():
    """The SDK needs core's models only: the runner is the server's, so hera (core's argo extra) stays out."""
    from hydrowf_core.models.entries import DataSource, DataType, Pipeline, Tool  # noqa: F401
    assert importlib.util.find_spec("hera") is None
