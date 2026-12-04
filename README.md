# hydrowf-py

The hydrowf Python SDK, for notebooks, scripts, CI and services: submit jobs, manage data sources, and
publish tools and pipelines, against a hydrowf OGC API instance and registry. Install it with
`pip install git+https://github.com/Aquaveo/hydrowf-py`; import it as `hydrowf`.

It uses the [hydrowf-core](https://github.com/Aquaveo/hydrowf-core) models (`Tool`, `DataType`,
`DataSource`, `Pipeline`), so a pipeline will be checked before it is sent. It needs none of core's extras:
the runner (Argo, HPC) is the server's.

Status: the HTTP clients (`hydrowf.ogc.OgcClient`, `hydrowf.registry.RegistryClient`; errors in
`hydrowf.service`); profiles (`hydrowf.config`). Coming next: login (device code, token, client
credentials), jobs, data and registry helpers.

## Which instance

`hydrowf.config.instance()` works out the OGC API URL, the registry URL and the runner, each from the
argument, then the environment (`HYDROWF_OGC_URL`, `HYDROWF_REGISTRY_URL`, `HYDROWF_RUNNER`), then a profile
in `~/.config/hydrowf/config.toml`:

```toml
[profiles.default]
ogc_url = "https://example.org/ogc"
registry_url = "https://example.org/registry"
runner = "argo"            # argo or hpc: an OGC API instance runs one, so two runners are two profiles
```

`instance("hpc")` or `HYDROWF_PROFILE=hpc` picks another profile; `HYDROWF_CONFIG` names another file.

## Develop

```sh
uv run --locked pytest -v
uv run --locked flake8 --max-line-length 120 src tests
```
