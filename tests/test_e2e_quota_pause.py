"""The storage quota pause, end to end through the SDK, against a live instance (hydrowf-deploy's local kind setup).

Skipped unless HYDROWF_E2E=1. It needs:
  - the instance: HYDROWF_OGC_URL, HYDROWF_REGISTRY_URL and HYDROWF_ISSUER (or a profile);
  - two service accounts: HYDROWF_E2E_SECRET_A, the client secret of HYDROWF_E2E_CLIENT_A (hydrowf-cli), which
    publishes the test tools and pipeline in the hydrowf namespace; HYDROWF_E2E_SECRET_B, of HYDROWF_E2E_CLIENT_B
    (hydrowf-cli-2), the user who fills their quota;
  - /ogc's quota just above B's usage (4 KB to 64 MB above: the test uploads the difference) and short pause
    settings, say `quota: {gb: 0.2, pause_days: 0.003, check_seconds: 5}`: a paused job is stopped after 4 minutes.
It takes about 10 minutes. Each run uses new data ids; it deletes the data it made, not the jobs.
"""
import base64
import json
import os
import time
import uuid

import pytest

from hydrowf import data
from hydrowf.auth import ClientCredentials
from hydrowf.config import instance
from hydrowf.ogc import OgcClient
from hydrowf.registry import RegistryClient
from hydrowf.runner import OgcRunner, Paused
from hydrowf.service import Refused

pytestmark = pytest.mark.skipif(os.environ.get("HYDROWF_E2E") != "1", reason="a live instance: set HYDROWF_E2E=1")

BUSYBOX = "busybox@sha256:73aaf090f3d85aa34ee199857f03fa3a95c8ede2ffd4cc2cdb5b94e566b11662"   # 1.36.1
TEXT = {"id": "hydrowf/memo-text", "version": "1.0.0"}
NUMBER = {"type": "string", "pattern": "[0-9]{1,3}"}
OUT = {"name": "out", "type": "file", "data": TEXT["id"], "path": "out.bin"}
PIPELINE = "hydrowf/pause-demo"
# first writes N KB (over the quota, by more than earlier jobs' outputs /ogc has yet to delete), second runs
# while /ogc notices, third must wait for the resume
ENTRIES = [
    {"kind": "datatype", **TEXT, "title": "Memo test: a text file", "visibility": "public",
     "storage": {"driver": "stac", "format": "other"}},
    {"kind": "tool", "id": "hydrowf/pause-first", "version": "0.1.0", "title": "Pause test: write N KB, wait",
     "visibility": "public", "image": BUSYBOX, "command": ["sh", "-c"],
     "args": ['head -c $(($1 * 1024)) /dev/zero > "$3/out.bin"; sleep "$2"', "first", "{kb}", "{secs}", "{workdir}"],
     "inputs": [{"name": "kb", **NUMBER}, {"name": "secs", **NUMBER}], "outputs": [OUT],
     "cpu": 0.1, "ram_mb": 64, "runs_on": ["argo"]},
    {"kind": "tool", "id": "hydrowf/pause-next", "version": "0.1.0", "title": "Pause test: wait, copy",
     "visibility": "public", "image": BUSYBOX, "command": ["sh", "-c"],
     "args": ['sleep "$2"; head -c 16 "$1" > "$3/out.bin"', "next", "{after}", "{secs}", "{workdir}"],
     "inputs": [{"name": "after", "type": "file", "data": TEXT["id"]}, {"name": "secs", **NUMBER}],
     "outputs": [OUT], "cpu": 0.1, "ram_mb": 64, "runs_on": ["argo"]},
    {"kind": "pipeline", "id": PIPELINE, "version": "0.1.0", "title": "Pause test: three steps",
     "visibility": "public", "inputs": [{"name": "kb", "type": "string"}],
     "steps": [{"name": "first", "tool": {"id": "hydrowf/pause-first", "version": "0.1.0"},
                "inputs": {"kb": {"input": "kb"}, "secs": {"value": "5"}}},
               {"name": "second", "tool": {"id": "hydrowf/pause-next", "version": "0.1.0"},
                "inputs": {"after": {"step": "first", "output": "out"}, "secs": {"value": "90"}}},
               {"name": "third", "tool": {"id": "hydrowf/pause-next", "version": "0.1.0"},
                "inputs": {"after": {"step": "second", "output": "out"}, "secs": {"value": "1"}}}],
     "outputs": {"out": {"step": "third", "output": "out"}}},
]
CLIENTS = {"A": "hydrowf-cli", "B": "hydrowf-cli-2"}


def login(site, who):
    return ClientCredentials(site.issuer, os.environ.get(f"HYDROWF_E2E_CLIENT_{who}", CLIENTS[who]),
                             f"HYDROWF_E2E_SECRET_{who}")


def username(auth) -> str:
    """The token's preferred_username: the user's own namespace."""
    claims = auth().split(".")[1]
    return json.loads(base64.urlsafe_b64decode(claims + "=" * (-len(claims) % 4)))["preferred_username"]


@pytest.fixture(scope="module")
def site():
    site = instance()
    with RegistryClient(site.registry_url, login(site, "A")) as registry:
        for entry in ENTRIES:
            try:
                registry.publish(entry)
            except Refused as err:
                if err.status != 409:                      # 409: published by an earlier run, kept forever
                    raise
    return site


@pytest.fixture
def b(site, tmp_path):
    """User B's runner, /ogc client and namespace; deletes the data ids the test made."""
    auth = login(site, "B")
    made = []
    with OgcRunner.from_instance(site, auth) as runner, OgcClient(site.ogc_url, auth) as ogc:
        yield runner, ogc, username(auth), made
        for entry_id in made:
            try:
                ogc.delete_data(*entry_id.split("/"), "1.0.0")
            except Refused as err:
                if err.status != 404:                      # the test deleted it already
                    raise


def fill(ogc, ns, made, tmp_path) -> str:
    """Upload and publish a filler that leaves B 512 bytes under the quota: its data id."""
    usage = ogc.usage()
    room = usage["quota"] - usage["total"]
    assert 4096 < room < 64 * 2**20, f"B uses {usage['total']} of {usage['quota']} bytes: set /ogc's quota 1 MB above"
    path = tmp_path / "filler.bin"
    path.write_bytes(b"\0" * (room - 512))
    entry_id = f"{ns}/pause-filler-{uuid.uuid4().hex[:8]}"
    data.upload(ogc, [path], {"id": entry_id, "version": "1.0.0", "title": "pause test filler", "type": TEXT,
                              "visibility": "owner"})
    made.append(entry_id)
    return entry_id


def paused(runner, job) -> Paused:
    """Wait until the job is paused (since set), not only pausing."""
    while True:
        with pytest.raises(Paused) as caught:
            runner.wait(job, poll=3, timeout=600)
        if caught.value.since:
            return caught.value
        time.sleep(3)


def kept_output(ogc, ns, made, job, tmp_path) -> bytes:
    """Publish the job's kept second/out as B's data, download it: its bytes."""
    entry_id = f"{ns}/pause-out-{uuid.uuid4().hex[:8]}"
    ogc.publish_output(job, "second", "out", {"id": entry_id, "version": "1.0.0", "title": "pause test output",
                                              "visibility": "owner"})
    made.append(entry_id)
    deadline = time.monotonic() + 90
    while True:
        try:
            return data.download(ogc, entry_id, "1.0.0", "out.bin", tmp_path / "out.bin").read_bytes()
        except Refused as err:              # /ogc reads the registry up to a minute old: a new entry waits
            if err.status != 404 or time.monotonic() > deadline:
                raise
        time.sleep(5)


def test_a_job_over_the_quota_pauses_and_resumes_once_space_is_freed(b, tmp_path):
    runner, ogc, ns, made = b
    filler = fill(ogc, ns, made, tmp_path)
    job = runner.submit(PIPELINE, {"kb": "64"}, keep=["second/out"])
    paused(runner, job)
    time.sleep(20)
    assert runner.steps(job)["steps"].get("third") in (None, "pending"), "third started while paused"
    with pytest.raises(Refused) as full:
        runner.resume(job)
    assert full.value.status == 413
    ogc.delete_data(*filler.split("/"), "1.0.0")
    runner.resume(job)
    assert runner.wait(job, poll=3, timeout=600)["status"] == "successful"
    assert kept_output(ogc, ns, made, job, tmp_path) == b"\0" * 16


def test_a_job_left_paused_is_stopped_and_keeps_its_kept_outputs(b, tmp_path):
    runner, ogc, ns, made = b
    filler = fill(ogc, ns, made, tmp_path)
    job = runner.submit(PIPELINE, {"kb": "64"}, keep=["second/out"])
    until = paused(runner, job).until
    deadline = time.monotonic() + 900
    while (info := runner.status(job))["status"] not in ("successful", "failed"):
        assert time.monotonic() < deadline, f"still {info['status']}, paused until {until}"
        time.sleep(5)
    assert info["status"] == "failed" and info["message"].startswith("stopped: paused"), info
    ogc.delete_data(*filler.split("/"), "1.0.0")           # under the quota again, to publish what was kept
    assert kept_output(ogc, ns, made, job, tmp_path) == b"\0" * 16
