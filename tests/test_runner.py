from contextlib import contextmanager

import pytest
from fake_http import serving
from hydrowf_core.models.entries import Config

from hydrowf.config import ConfigError, Instance
from hydrowf.runner import OgcRunner, Paused, UnsupportedRunner
from hydrowf.service import Refused, ServiceError

PIPELINE = "hydrowf/flow"


class Registry:
    """Pipeline hydrowf/flow at 1.2.0 and 1.10.0, and a tool per step; `runs_on` for the ngen tool."""

    def __init__(self, runs_on=None):
        tool = {"id": "hydrowf/ngen", "version": "1.0.0", **({"runs_on": runs_on} if runs_on is not None else {})}
        self.store = {("hydrowf/ngen", "1.0.0"): tool, ("hydrowf/fetch", "2.0.0"): {"id": "hydrowf/fetch"}}
        for version in ("1.2.0", "1.10.0"):
            self.store[(PIPELINE, version)] = {"id": PIPELINE, "version": version, "steps": [
                {"name": "fetch", "tool": {"id": "hydrowf/fetch", "version": "2.0.0"}},
                {"name": "run", "tool": {"id": "hydrowf/ngen", "version": "1.0.0"}}]}
        self.closed = False

    def entry(self, entry_id, version):
        return self.store[(entry_id, version)]

    def close(self):
        self.closed = True


class Ogc:
    """Runs `latest` for the bare pipeline id; answers job() with `statuses` in turn (the last one again and
    again; a Refused is raised), and steps() with `paused`."""

    def __init__(self, statuses=("successful",), paused=None, latest="1.2.0"):
        self.statuses, self.paused, self.latest = list(statuses), paused, latest
        self.executed, self.dismissed, self.closed, self.steps_asked = [], [], False, 0

    def describe(self, process_id):
        if process_id != "hydrowf:flow":
            raise Refused(404, f"no process {process_id}")
        return {"id": process_id, "version": self.latest}

    def execute(self, process_id, inputs, keep=()):
        self.executed.append((process_id, inputs, tuple(keep)))
        return {"jobID": "j1", "status": "accepted"}

    def job(self, job_id):
        status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        if isinstance(status, Exception):
            raise status
        return {"jobID": job_id, "status": status}

    def steps(self, job_id):
        self.steps_asked += 1
        return {"jobID": job_id, "steps": {}, **({"paused": self.paused} if self.paused else {})}

    def dismiss(self, job_id):
        self.dismissed.append(job_id)

    def close(self):
        self.closed = True


class Clock:
    def __init__(self):
        self.now, self.slept = 0.0, []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


def runner(ogc=None, registry=None, name="argo", clock=None):
    clock = clock or Clock()
    return OgcRunner(ogc or Ogc(), registry or Registry(), name, sleep=clock.sleep, clock=clock)


def test_submit_runs_the_version_ogc_runs_not_the_registry_newest():
    ogc = Ogc()                       # the registry also has 1.10.0: /ogc may not offer it (group, invalid, cache)
    assert runner(ogc).submit(PIPELINE, {"gage": "1"}, keep=["run/out"]) == "j1"
    assert ogc.executed == [("hydrowf:flow@1.2.0", {"gage": "1"}, ("run/out",))]


def test_submit_runs_the_version_asked_for():
    ogc = Ogc()
    runner(ogc).submit(PIPELINE, {}, version="1.10.0")
    assert ogc.executed[0][0] == "hydrowf:flow@1.10.0"


def test_submit_passes_a_published_config_as_its_reference():
    config = Config.model_validate({"kind": "config", "id": "me/hello", "version": "0.1.0", "title": "Hello",
                                    "type": {"id": "me/greeting", "version": "1.0.0"}, "value": {"text": "hi"}})
    ogc = Ogc()
    runner(ogc).submit(PIPELINE, {"settings": config, "other": "me/bye@0.2.0", "gage": "1"})
    assert ogc.executed[0][1] == {"settings": "me/hello@0.1.0", "other": "me/bye@0.2.0", "gage": "1"}


def test_submit_when_ogc_describes_no_version():
    with pytest.raises(ServiceError, match="without a version"):
        runner(Ogc(latest=None)).submit(PIPELINE, {})


@pytest.mark.parametrize("spoil, problem", [
    (lambda s: s[(PIPELINE, "1.2.0")]["steps"][0].pop("tool"), "without a tool id"),
    (lambda s: s[(PIPELINE, "1.2.0")]["steps"][0]["tool"].pop("version"), "without a tool id"),
    (lambda s: s[("hydrowf/ngen", "1.0.0")].update(runs_on="argo"), "runs_on that isn't a list"),
    (lambda s: s[("hydrowf/ngen", "1.0.0")].update(runs_on=None), "runs_on that isn't a list"),
    (lambda s: s[(PIPELINE, "1.2.0")].pop("steps"), "has no steps")])
def test_submit_refuses_a_malformed_registry_answer(spoil, problem):
    registry, ogc = Registry(), Ogc()
    spoil(registry.store)
    with pytest.raises(ServiceError, match=problem):
        runner(ogc, registry).submit(PIPELINE, {})
    assert ogc.executed == []


@pytest.mark.parametrize("runs_on, name", [(["argo"], "argo"), (["hpc"], "hpc"), (None, "hpc")])
def test_submit_when_every_tool_runs_here(runs_on, name):
    ogc = Ogc()
    runner(ogc, Registry(runs_on), name).submit(PIPELINE, {})
    assert len(ogc.executed) == 1


@pytest.mark.parametrize("runs_on", [["hpc"], []])
def test_submit_refuses_a_tool_that_does_not_run_here(runs_on):
    ogc = Ogc()
    with pytest.raises(UnsupportedRunner, match="step run .* tool hydrowf/ngen@1.0.0 runs on .*not on .* argo"):
        runner(ogc, Registry(runs_on)).submit(PIPELINE, {})
    assert ogc.executed == []


def test_submit_an_unknown_pipeline():
    with pytest.raises(Refused, match="no process hydrowf:none"):
        runner().submit("hydrowf/none", {})


def test_wait_polls_to_the_end():
    clock, ogc = Clock(), Ogc(["accepted", "running", "failed"])
    assert runner(ogc, clock=clock).wait("j1", poll=3)["status"] == "failed"
    assert (clock.slept, ogc.steps_asked) == ([3, 3], 1)        # an accepted job can't be paused


def test_wait_for_a_job_cancelled_meanwhile():
    with pytest.raises(Refused, match="gone"):
        runner(Ogc(["running", Refused(404, "gone")])).wait("j1")


@pytest.mark.parametrize("poll", [0, -1])
def test_wait_refuses_a_poll_that_is_not_positive(poll):
    with pytest.raises(ValueError, match="poll"):
        runner().wait("j1", poll=poll)


def test_wait_stops_at_a_pause():
    paused = {"since": "2026-12-07T10:00:00Z", "until": "2026-12-14T10:00:00Z"}
    with pytest.raises(Paused, match="storage quota") as caught:
        runner(Ogc(["running"], paused)).wait("j1", timeout=60)
    assert (caught.value.job_id, caught.value.since, caught.value.until) == ("j1", paused["since"], paused["until"])


def test_wait_stops_while_pausing():
    with pytest.raises(Paused, match="j1 is pausing at your storage quota: free space") as caught:
        runner(Ogc(["running"], {"since": None, "until": None})).wait("j1", timeout=60)
    assert "None" not in str(caught.value)


def test_wait_times_out_without_oversleeping():
    clock = Clock()
    with pytest.raises(TimeoutError, match="still running after 25 s"):
        runner(Ogc(["running"]), clock=clock).wait("j1", poll=10, timeout=25)
    assert clock.slept == [10, 10, 5]


def test_cancel_dismisses():
    ogc = Ogc()
    runner(ogc).cancel("j1")
    assert ogc.dismissed == ["j1"]


def test_closes_both_clients():
    ogc, registry = Ogc(), Registry()
    with runner(ogc, registry):
        pass
    assert ogc.closed and registry.closed


def test_from_instance_needs_the_registry():
    with pytest.raises(ConfigError, match="registry_url"):
        OgcRunner.from_instance(Instance("https://example.org/ogc"), lambda: "t")


@contextmanager
def landing(page):
    """An /ogc whose landing page is `page`: its URL."""
    with serving(lambda method, path, headers, body: (200, page)) as url:
        yield f"{url}/ogc"


@pytest.mark.parametrize("profile", [None, "argo"])
def test_from_instance_takes_the_runner_the_ogc_api_says(profile):
    with landing({"title": "hydrowf", "links": [], "runner": "argo"}) as ogc_url:
        with OgcRunner.from_instance(Instance(ogc_url, "https://e.org/registry", profile), lambda: "t") as r:
            assert (r.runner, r.ogc.base_url, r.registry.base_url) == ("argo", ogc_url, "https://e.org/registry")


def test_from_instance_refuses_a_profile_naming_another_runner():
    with landing({"links": [], "runner": "argo"}) as ogc_url, pytest.raises(ConfigError, match="runs argo"):
        OgcRunner.from_instance(Instance(ogc_url, "https://e.org/registry", "hpc"), lambda: "t")


def test_an_older_ogc_api_needs_the_profile_runner():
    with landing({"links": []}) as ogc_url:
        with OgcRunner.from_instance(Instance(ogc_url, "https://e.org/registry", "hpc"), lambda: "t") as r:
            assert r.runner == "hpc"
        with pytest.raises(ConfigError, match="add runner to the profile"):
            OgcRunner.from_instance(Instance(ogc_url, "https://e.org/registry"), lambda: "t")
