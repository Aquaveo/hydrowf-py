# hydrowf-py

The hydrowf Python SDK, for notebooks, scripts, CI and services: submit jobs, manage data sources, and
publish tools and pipelines, against a hydrowf OGC API instance and registry. Install it with
`pip install git+https://github.com/Aquaveo/hydrowf-py`; import it as `hydrowf`.

It uses the [hydrowf-core](https://github.com/Aquaveo/hydrowf-core) models (`Tool`, `DataType`,
`DataSource`, `Pipeline`), so a pipeline will be checked before it is sent. It needs none of core's extras:
the runner (Argo, HPC) is the server's.

Status: the HTTP clients (`hydrowf.ogc.OgcClient`, `hydrowf.registry.RegistryClient`; errors in
`hydrowf.service`); profiles (`hydrowf.config`); login: a person's device login, a refresh token, client
credentials or a token you have (`hydrowf.auth`); running pipelines (`hydrowf.runner`); data sources
(`hydrowf.data`); tools, datatypes and pipelines as hydrowf-core models (`hydrowf.registry`).

[examples/quickstart.ipynb](examples/quickstart.ipynb) walks through it in a notebook: log in, find a pipeline,
run it, then publish, upload and read your data.

## Which instance

`hydrowf.config.instance()` works out the OGC API URL, the registry URL and the runner, each from the
argument, then the environment (`HYDROWF_OGC_URL`, `HYDROWF_REGISTRY_URL`, `HYDROWF_RUNNER`), then a profile
in `~/.config/hydrowf/config.toml`:

```toml
[profiles.default]
ogc_url = "https://example.org/ogc"
registry_url = "https://example.org/registry"
# runner = "argo"          # only for an older hydrowf-ogc: an instance says which runner it runs (one each)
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
- A pipeline you haven't published runs as a draft: `ogc.describe_draft(pipeline)` gives its inputs, and
  `ogc.execute_draft(pipeline, inputs, keep=[...])` starts it (`pipeline` is the pipeline's JSON, as you
  would publish it). Its kept outputs publish once a pipeline that runs the same thing is published:
  `ogc.publish_output(job, step, output, {..., "pipeline": {"id": ..., "version": ...}})`.
- `/ogc` runs at most 5 of your jobs at once (its `running_jobs`): one more is `Unavailable`, saying so.

## Your data

```python
from hydrowf import data
from hydrowf.ogc import OgcClient

with OgcClient(site.ogc_url, login) as ogc:
    entry = data.upload(ogc, ["flows/"], {"id": "me/flows", "version": "1.0.0",
                                          "type": "hydrowf/teehr-timeseries", "title": "Flows"})
    data.download(ogc, "me/flows", "1.0.0", "part-0.parquet", "here/")
    url, options = data.storage_options(ogc, "me/flows", "1.0.0")
    frame = pandas.read_parquet(url, storage_options=options)     # read in place, with s3fs
    ogc.data(mine=True), ogc.usage()                              # yours, and your storage against the quota
    ogc.delete_data("me", "flows", "1.0.0")                       # withdrawn, and its bytes deleted
```

- **`upload`** needs boto3: `pip install "hydrowf[s3] @ git+https://github.com/Aquaveo/hydrowf-py"`. It
  writes with keys `/ogc` gives for this one upload, which can only write the upload, then publishes it as
  your data source.
  - A folder is the upload's root, so its files keep their layout: a Zarr store or a Parquet folder works
    as is. Dotfiles go too (Zarr's `.zattrs`).
  - A file is uploaded under its name.
  - `file=` publishes one uploaded file instead of the whole upload.
  - Names may hold only `A-Z a-z 0-9 . _ / -`, and an upload holds at most 10 000 files. Both are checked
    before anything is sent. Symlinked folders aren't followed.
  - If the publish is refused (say, a typo in `type`), the error's `upload_id` lets you publish again
    without sending the files: `ogc.publish_upload(err.upload_id, entry)`.
  - The upload's keys last minutes. An upload that fails or outlasts them is left for `/ogc` to expire, and
    counts toward your usage until then.
- A data source you just published can take up to a minute to be found (`Refused` 404): `/ogc` reads
  the registry up to a minute old.
- **`download`** follows a presigned link, so your token never goes to the bucket. The file is written
  whole or not at all. A `dest` ending in `/` is a folder, made if missing.
- **`storage_options`** gives read-only keys for one data source. They are secrets and they last minutes:
  ask again when they expire.

## Publish to the registry

```python
from hydrowf.registry import RegistryClient
from hydrowf_core.models.entries import Pipeline

with RegistryClient(site.registry_url, login) as registry:
    stored = registry.publish(Pipeline.model_validate(body))   # or a dict: checked the same way first
    pipeline = registry.get("me/my-flow", "0.1.0")             # a hydrowf-core model
    raw = registry.entry("me/my-flow", "0.1.0")                # the body as stored
    versions = registry.edit("me/my-flow", {"title": "Greet"}, {"title": raw["title"]})   # every version's
```

- `publish` checks the entry against hydrowf-core's models before sending it. A typo raises pydantic's
  `ValidationError`, and nothing is sent. Checks that need other entries (does the pipeline's tool
  exist, do the formats match) are the registry's: it answers `Refused` (422) with its problems.
  A `ServiceError` saying the entry was published means this hydrowf-core can't read the registry's
  answer; `entry()` returns it as stored.
- `get` raises `ValidationError` for an entry this hydrowf-core can't read (stored by an older or
  newer one); `entry` still returns it as stored.
- Published versions are kept forever: tools, datatypes and pipelines can't be deleted, because runs and
  other pipelines name them. Publish a new version instead. A data source is withdrawn with
  `ogc.delete_data(...)` (see above), which deletes its bytes too.
- Labels are the exception: `edit` changes the title, description or tags of every version you see, in
  place, since nothing a run reads changes. The second argument is what you last read; `Refused` (409)
  means someone changed them since.

## Develop

```sh
uv run --locked pytest -v
uv run --locked flake8 --max-line-length 120 src tests
```

`tests/test_e2e_quota_pause.py` runs the storage quota pause end to end against a live instance (hydrowf-deploy's
local kind setup): upload, run, pause, resume, publish and download, as two service accounts. It is skipped
unless `HYDROWF_E2E=1`; its docstring lists the variables and the `/ogc` quota it needs. It takes about 10
minutes.
