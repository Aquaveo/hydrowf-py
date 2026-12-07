# hydrowf-py

The hydrowf Python SDK, for notebooks, scripts, CI and services: submit jobs, manage data sources, and
publish tools and pipelines, against a hydrowf OGC API instance and registry. Install it with
`pip install git+https://github.com/Aquaveo/hydrowf-py`; import it as `hydrowf`.

It uses the [hydrowf-core](https://github.com/Aquaveo/hydrowf-core) models (`Tool`, `DataType`,
`DataSource`, `Pipeline`), so a pipeline will be checked before it is sent. It needs none of core's extras:
the runner (Argo, HPC) is the server's.

Status: the HTTP clients (`hydrowf.ogc.OgcClient`, `hydrowf.registry.RegistryClient`; errors in
`hydrowf.service`); profiles (`hydrowf.config`); login: a person's device login, a refresh token, client
credentials or a token you have (`hydrowf.auth`); running pipelines (`hydrowf.runner`). Coming next: data
and registry helpers.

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
from hydrowf.auth import DeviceLogin
from hydrowf.config import instance
from hydrowf.ogc import OgcClient

site = instance()
auth = DeviceLogin(site.issuer, site.client_id)
with OgcClient(site.ogc_url, auth) as ogc:
    print(ogc.jobs())    # first time: "To log in to ..., open <URL> and check that it shows the code ABCD-EFGH"
```

- `DeviceLogin`: a person, in a notebook or a terminal. Open the URL in any browser, on any device (your
  phone will do), and log in there: the SDK never sees your password. The login then renews itself until
  Keycloak ends its session (by default 30 minutes unused or 10 hours), and the next request asks again.
  It is kept in `~/.cache/hydrowf/logins/` (`$XDG_CACHE_HOME`), in a file only you can read, so a new kernel
  or script on this machine doesn't ask again; `cache=False` keeps it in memory only. `auth.logout()` ends
  it at Keycloak and deletes the file.
- `RefreshToken(site.issuer, site.client_id)`: a script or CI, nobody watching. It exchanges the offline token
  in `HYDROWF_REFRESH_TOKEN`; refused or missing, it raises `Unauthorized` and never waits for a login.
  Get one once, with a device login that asks for offline access:

  ```python
  from hydrowf.auth import offline_token
  offline_token(site.issuer, site.client_id, "~/.config/hydrowf/offline-token")   # readable by you only
  ```

  Then give the script the file's content as `HYDROWF_REFRESH_TOKEN` (a CI secret, or
  `export HYDROWF_REFRESH_TOKEN="$(cat ~/.config/hydrowf/offline-token)"`). It is never printed. Keep it like a
  password: whoever has it acts as you. It ends unused for 30 days or 90 days after its login, and
  `RefreshToken(...).revoke()` or Keycloak's account console (Applications) ends it sooner.
- `ClientCredentials(site.issuer, site.client_id)`: a service account, its secret in `HYDROWF_CLIENT_SECRET`.
- `Token("eyJ...")` or `Token(get_token)`: a token you already have.

## Run a pipeline

```python
from hydrowf.auth import DeviceLogin
from hydrowf.config import instance
from hydrowf.runner import OgcRunner

site = instance()
with OgcRunner.from_instance(site, DeviceLogin(site.issuer, site.client_id)) as runner:
    job = runner.submit("hydrowf/ngiab-simulation", {"gage": "01646500"}, keep=["run/output"])
    final = runner.wait(job)                 # {"status": "successful" | "failed", ...}
    if final["status"] == "successful":
        print(runner.results(job))
```

- `submit` runs the version `/ogc` runs for the pipeline unless you pass `version=`, and runs exactly the
  version it checked. It needs the profile's `registry_url`: before anything starts, it reads each step's tool there
  and raises `UnsupportedRunner` (naming the step) if a tool's `runs_on` doesn't list this instance's
  runner. Run that pipeline through a profile whose instance runs it.
- `wait` asks every `poll` seconds (10). It raises `Paused` when the job stops at your storage quota:
  free space, then `runner.resume(job)` and wait again. With `timeout=` it raises `TimeoutError`; the job
  carries on. A job cancelled meanwhile raises `Refused` (404).
- `status`, `steps`, `results` read the job; `cancel` stops it **and deletes it, outputs included**.
- `hydrowf.runner.Runner` is the protocol: code written against it doesn't care which runner it gets.

## Develop

```sh
uv run --locked pytest -v
uv run --locked flake8 --max-line-length 120 src tests
```
