# hydrowf-py

The hydrowf Python SDK, for notebooks, scripts, CI and services: submit jobs, manage data sources, and
publish tools and pipelines, against a hydrowf OGC API instance and registry. Install it with
`pip install git+https://github.com/Aquaveo/hydrowf-py`; import it as `hydrowf`.

It uses the [hydrowf-core](https://github.com/Aquaveo/hydrowf-core) models (`Tool`, `DataType`,
`DataSource`, `Pipeline`), so a pipeline will be checked before it is sent. It needs none of core's extras:
the runner (Argo, HPC) is the server's.

Status: the HTTP clients (`hydrowf.ogc.OgcClient`, `hydrowf.registry.RegistryClient`; errors in
`hydrowf.service`); profiles (`hydrowf.config`); a token or client credentials (`hydrowf.auth`). Coming
next: device login, jobs, data and registry helpers.

## Which instance

`hydrowf.config.instance()` works out the OGC API URL, the registry URL and the runner, each from the
argument, then the environment (`HYDROWF_OGC_URL`, `HYDROWF_REGISTRY_URL`, `HYDROWF_RUNNER`), then a profile
in `~/.config/hydrowf/config.toml`:

```toml
[profiles.default]
ogc_url = "https://example.org/ogc"
registry_url = "https://example.org/registry"
runner = "argo"            # argo or hpc: an OGC API instance runs one, so two runners are two profiles
issuer = "https://example.org/realms/hydrowf"     # where its users log in
client_id = "hydrowf-py"
```

`instance("hpc")` or `HYDROWF_PROFILE=hpc` picks another profile; `HYDROWF_CONFIG` names another file.

## Login

An auth is any callable that returns a bearer token; the clients ask it before every request.

```python
from hydrowf.auth import ClientCredentials, Token
from hydrowf.config import instance
from hydrowf.ogc import OgcClient

site = instance()
auth = ClientCredentials(site.issuer, site.client_id)    # the secret from HYDROWF_CLIENT_SECRET
# or Token("eyJ...") / Token(get_token): a token you already have
with OgcClient(site.ogc_url, auth) as ogc:
    print(ogc.jobs())
```

## Develop

```sh
uv run --locked pytest -v
uv run --locked flake8 --max-line-length 120 src tests
```
