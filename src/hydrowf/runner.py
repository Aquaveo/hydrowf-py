"""Running pipelines: a Runner submits a pipeline, follows its job and gets its results, whatever runs the steps.

    from hydrowf.config import instance
    from hydrowf.runner import OgcRunner

    with OgcRunner.from_instance(instance(), auth) as runner:
        job = runner.submit("hydrowf/ngiab-simulation", {"gage": "01646500"})
        runner.wait(job)                     # the final status; Paused if it stops at your storage quota
        runner.results(job)

OgcRunner talks to one OGC API instance, which runs one runner (argo, hpc): its landing page says which. Before a
job is submitted, every step's tool must run on that runner (the tool's `runs_on`), checked here against the
registry, so a pipeline sent to the wrong instance is refused at once with the step that can't run there.
"""
from __future__ import annotations

import time
import typing
from collections.abc import Callable, Sequence

from hydrowf_core.models.entries import Config, Tool, ogc_id

from .config import ConfigError, Instance
from .ogc import OgcClient
from .registry import RegistryClient
from .service import ServiceError

FINISHED = ("successful", "failed", "dismissed")            # OGC API - Processes' final job statuses (/ogc: 404)
TOOL_RUNS_ON: tuple[str, ...] = tuple(Tool.model_fields["runs_on"].default)   # a tool that doesn't say: anywhere


class UnsupportedRunner(ValueError):
    """A step's tool doesn't run on this instance's runner: run the pipeline on an instance that runs it."""


class Paused(ServiceError):
    """The job is paused at the owner's storage quota: free space (or have the quota raised), then resume it."""

    def __init__(self, job_id: str, since: str | None, until: str | None):
        self.job_id, self.since, self.until = job_id, since, until
        state = f"is paused at your storage quota since {since}" if since else "is pausing at your storage quota"
        super().__init__(f"job {job_id} {state}: free space, then resume it"
                         + (f" (it is stopped if still paused at {until})" if until else ""))


class Runner(typing.Protocol):
    """What runs pipelines, as a notebook or script sees it. Jobs are named by their id."""

    runner: str

    def submit(self, pipeline: str, inputs: dict, *, version: str | None = None, keep: Sequence[str] = ()) -> str: ...
    def status(self, job_id: str) -> dict: ...
    def steps(self, job_id: str) -> dict: ...
    def wait(self, job_id: str, *, poll: float = 10, timeout: float | None = None) -> dict: ...
    def resume(self, job_id: str) -> dict: ...
    def cancel(self, job_id: str) -> None: ...
    def results(self, job_id: str) -> dict: ...


class OgcRunner:
    """A Runner on one OGC API instance (hydrowf-ogc), whose runner is `runner`. The registry is where the
    pipelines' tools are read from for the runs_on check."""

    def __init__(self, ogc: OgcClient, registry: RegistryClient, runner: str, *,
                 sleep: Callable[[float], object] = time.sleep, clock: Callable[[], float] = time.monotonic):
        self.ogc, self.registry, self.runner, self.sleep, self.clock = ogc, registry, runner, sleep, clock

    @classmethod
    def from_instance(cls, site: Instance, auth: Callable[[], str]) -> OgcRunner:
        """The runner of a profile (hydrowf.config.instance()), its requests sent with `auth`'s token. Its runner
        is the one the OGC API says it runs; a profile's `runner` is only needed for an /ogc that doesn't say, and
        a profile naming another one is refused (ConfigError): the instance runs the jobs, not the profile."""
        if not site.registry_url:
            raise ConfigError("a runner needs the profile's registry_url: the pipelines' tools are read there")
        ogc = OgcClient(site.ogc_url, auth)
        try:
            served = ogc.runner()
            if site.runner and served and site.runner != served:
                raise ConfigError(f"the profile's runner is {site.runner}, but {site.ogc_url} runs {served}: "
                                  "drop runner from the profile, or use the profile of an instance that runs it")
            runner = served or site.runner
            if not runner:
                raise ConfigError(f"{site.ogc_url} doesn't say which runner runs its jobs (an older hydrowf-ogc): "
                                  "add runner to the profile")
        except BaseException:
            ogc.close()
            raise
        return cls(ogc, RegistryClient(site.registry_url, auth), runner)

    def __enter__(self) -> OgcRunner:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        self.ogc.close()
        self.registry.close()

    def submit(self, pipeline: str, inputs: dict, *, version: str | None = None, keep: Sequence[str] = ()) -> str:
        """Start `pipeline` (an entry id, "<namespace>/<name>"; the version /ogc runs for it unless `version`)
        with `inputs`, keeping the step outputs `keep` ("<step>/<output>") past the job. Its tools are checked
        first (UnsupportedRunner), and the version checked is the version run. A config input is its reference
        ("<id>@<version>") or a published Config (registry.publish's answer). The job's id."""
        inputs = {name: f"{v.id}@{v.version}" if isinstance(v, Config) else v for name, v in inputs.items()}
        version = version or self.latest(pipeline)
        self.check(pipeline, version)
        answer = self.ogc.execute(f"{ogc_id(pipeline)}@{version}", inputs, keep)
        job_id = answer.get("jobID")
        if not isinstance(job_id, str) or not job_id:
            raise ServiceError("/ogc started a job without naming it (no jobID)")
        return job_id

    def latest(self, pipeline: str) -> str:
        """The version /ogc runs for `pipeline` without one: asked of /ogc, since it offers fewer than the registry
        shows (public or yours, valid here, cached). Refused 404 when /ogc has none."""
        version = self.ogc.describe(ogc_id(pipeline)).get("version")
        if not isinstance(version, str) or not version:
            raise ServiceError(f"/ogc describes {pipeline} without a version")
        return version

    def check(self, pipeline: str, version: str) -> None:
        """UnsupportedRunner when a step's tool doesn't run on this runner (its runs_on)."""
        steps = self.registry.entry(pipeline, version).get("steps")
        if not isinstance(steps, list):
            raise ServiceError(f"the registry's {pipeline}@{version} has no steps")
        for step in steps:
            ref = step.get("tool") if isinstance(step, dict) else None
            if not isinstance(ref, dict) or not all(isinstance(ref.get(k), str) and ref[k] for k in ("id", "version")):
                raise ServiceError(f"the registry's {pipeline}@{version} has a step without a tool id and version")
            tool = self.registry.entry(ref["id"], ref["version"])
            runs_on = tool.get("runs_on", TOOL_RUNS_ON)
            if not isinstance(runs_on, (list, tuple)):
                raise ServiceError(f"the registry's {ref['id']}@{ref['version']} has a runs_on that isn't a list")
            if self.runner not in runs_on:
                raise UnsupportedRunner(
                    f"step {step.get('name')} of {pipeline}@{version}: tool {ref.get('id')}@{ref.get('version')} "
                    f"runs on {', '.join(map(str, runs_on)) or 'nothing'}, not on this instance's {self.runner}")

    def status(self, job_id: str) -> dict:
        """/ogc's statusInfo: {"jobID", "status" (accepted, running, successful, failed), ...}; a cancelled job: 404."""
        return self.ogc.job(job_id)

    def steps(self, job_id: str) -> dict:
        """Each step's status, and "paused": {"since", "until"} while paused at the storage quota."""
        return self.ogc.steps(job_id)

    def wait(self, job_id: str, *, poll: float = 10, timeout: float | None = None) -> dict:
        """The job's final statusInfo (successful or failed: look at "status"), asked every `poll` seconds.
        Paused when it stops at the storage quota (it waits for you there: free space, then resume); TimeoutError
        after `timeout` seconds without an end (the job carries on); Refused 404 if it was cancelled meanwhile."""
        if poll <= 0:
            raise ValueError("poll must be a positive number of seconds")
        deadline = None if timeout is None else self.clock() + timeout
        while True:
            info = self.status(job_id)
            if info.get("status") in FINISHED:
                return info
            running = info.get("status") == "running"                # a paused job is running
            paused = self.steps(job_id).get("paused") if running else None
            if isinstance(paused, dict):
                raise Paused(job_id, paused.get("since"), paused.get("until"))
            if deadline is not None and self.clock() >= deadline:
                raise TimeoutError(f"job {job_id} is still {info.get('status')} after {timeout} s")
            self.sleep(poll if deadline is None else max(0.0, min(poll, deadline - self.clock())))

    def resume(self, job_id: str) -> dict:
        """Carry on a job paused at the storage quota (Refused 413 while still at it, 409 if not paused)."""
        return self.ogc.resume(job_id)

    def cancel(self, job_id: str) -> None:
        """Stop the job and delete it, its outputs too (kept ones that were never published included)."""
        self.ogc.dismiss(job_id)

    def results(self, job_id: str) -> dict:
        """Each output's link ({"href"} and/or {"s3"}). Only for a successful job."""
        return self.ogc.results(job_id)
