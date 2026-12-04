# hydrowf-py

The hydrowf Python SDK, for notebooks, scripts, CI and services: submit jobs, manage data sources, and
publish tools and pipelines, against a hydrowf OGC API instance and registry. Install it with
`pip install git+https://github.com/Aquaveo/hydrowf-py`; import it as `hydrowf`.

It uses the [hydrowf-core](https://github.com/Aquaveo/hydrowf-core) models (`Tool`, `DataType`,
`DataSource`, `Pipeline`), so a pipeline will be checked before it is sent. It needs none of core's extras:
the runner (Argo, HPC) is the server's.

Status: the HTTP clients (`hydrowf.ogc.OgcClient`, `hydrowf.registry.RegistryClient`; errors in
`hydrowf.service`). Coming next: profiles (which OGC API instance and runner), login
(device code, token, client credentials), jobs, data and registry helpers.

## Develop

```sh
uv run --locked pytest -v
uv run --locked flake8 --max-line-length 120 src tests
```
