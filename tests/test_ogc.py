"""The /ogc client against a fake /ogc over real HTTP. The fake answers with the shapes hydrowf-ogc sends:
pygeoapi's execute statusInfo, job records and exception bodies, hydrowf-ogc's own {"error"} bodies, its
result links and job steps; a dismissed job is deleted, so it's then unknown (404). The error handling is
service.py's, shared with the registry client."""
import socket

import pytest
import requests
from fake_http import serving
from urllib3.exceptions import MaxRetryError, SSLError as TLSError

from hydrowf.ogc import OgcClient
from hydrowf.service import OutcomeUnknown, Refused, ServiceError, Unauthorized, Unavailable

TOKEN = "token-1"
CNG = "s3://hydrowf/job-1/cng/"
DATA = [{"id": "alice/my-run", "version": "1.0.0", "owner": "u1", "visibility": "public"},
        {"id": "hydrowf/conus", "version": "2.2.0", "owner": "tool-authors", "visibility": "public"}]


class FakeOgc:
    """/ogc in memory: one process, jobs that start accepted, results set by the test."""

    def __init__(self):
        self.jobs, self.results, self.requests = {}, {}, []
        self.paused, self.room = set(), True     # jobs paused at the quota; whether the user has room again
        self.answer = None                  # (status, body, content type): the next answer, whatever the route

    def handle(self, method, path, headers, body):
        self.requests.append({"method": method, "path": path, "headers": headers, "body": body})
        if headers.get("Authorization") != f"Bearer {TOKEN}":
            return 401, {"error": "invalid token"}
        if self.answer:
            answer, self.answer = self.answer, None
            return answer
        parts = path.split("?")[0].strip("/").split("/")[1:]          # after "ogc"
        if parts == ["processes"]:
            return 200, {"processes": [{"id": "ngiab-rerun", "version": "0.1.0"}], "links": []}
        if parts == ["processes", "ngiab-rerun"]:
            return 200, {"id": "ngiab-rerun", "inputs": {"cng": {}}, "outputs": {"cng": {}}}
        if parts == ["data"]:
            mine = "owner=me" in path
            return 200, {"data": [d for d in DATA if not mine or d["owner"] == "u1"]}
        if parts == ["data", "uploads"] and method == "POST":
            return 201, {"upload_id": "up1", "bucket": "my-bucket", "prefix": "uploads/u1/up1/",
                         "endpoint": "http://s3.test", "region": "us-east-1", "access_key_id": "AK",
                         "secret_access_key": "SK", "session_token": "ST"}
        if parts[:2] == ["data", "uploads"] and parts[3:] == ["publish"] and method == "POST":
            return 201, {**body, "kind": "data", "location": f"users/u1/data/{body['id']}/1.0.0/c1/"}
        if parts == ["data", "usage"]:
            return 200, {"runs": 3, "data": 2, "uploads": 1, "other": 0, "total": 6, "quota": 50}
        if parts[:1] == ["data"] and len(parts) > 5 and parts[4] == "files":
            if parts[1:4] != ["alice", "my-run", "1.0.0"]:
                return 404, {"error": "no such data"}
            target = "https://s3.example/my-bucket/" + "/".join(parts[5:]) + "?X-Amz-Signature=abc"
            return 302, "", "text/plain", {"Location": target, "Cache-Control": "no-store"}
        if parts[:1] == ["data"] and len(parts) == 4:
            found = [d for d in DATA if d["id"] == "/".join(parts[1:3]) and d["version"] == parts[3]]
            if not found:
                return 404, {"error": "no such data"}
            if method == "DELETE":
                return 200, {"id": found[0]["id"], "version": parts[3], "deleted": 4, "kept_for": []}
            return 200, {**found[0], "files": []}
        if parts == ["jobs"]:
            return 200, {"jobs": [{"jobID": job_id, "status": status} for job_id, status in self.jobs.items()],
                         "links": []}
        if parts == ["drafts"] and method == "POST":
            return 200, {"id": f"{body['pipeline']['id'].replace('/', ':', 1)}@draft", "inputs": {"cng": {}}}
        if parts in (["processes", "ngiab-rerun", "execution"], ["drafts", "execution"]) and method == "POST":
            job_id = f"job-{len(self.requests)}"
            self.jobs[job_id] = "accepted"
            return 201, {"jobID": job_id, "type": "process", "status": "accepted"}
        if len(parts) >= 2 and parts[0] == "jobs" and parts[1] in self.jobs:
            job_id = parts[1]
            if parts[2:] == ["results"] and job_id in self.results:
                return 200, self.results[job_id]
            if parts[2:] == ["results"]:
                return 404, {"code": "ResultNotReady", "description": "job results not ready"}
            if parts[2:] == ["outputs", "to-cng", "cng"] and method == "DELETE":
                return 200, {"job": job_id, "output": "to-cng/cng", "deleted": 3}           # /ogc's shape
            if parts[2:-1] == ["outputs", "to-cng", "cng"] and parts[-1] == "publish" and method == "POST":
                return 201, {**body, "kind": "data", "owner": "u1"}
            if parts[2:-1] == ["outputs", "to-cng", "cng"] and parts[-1] == "config" and method == "POST":
                return 201, {**{k: v for k, v in body.items() if k != "schema"}, "kind": "config", "owner": "u1"}
            if parts[2:] == ["resume"] and method == "POST":           # hydrowf-ogc's answers
                if job_id not in self.paused:
                    return 409, {"error": f"job {job_id} is Running, not paused at the storage quota"}
                if not self.room:
                    return 413, {"error": "you're using 50.2 of 50 GB (runs 41.0 GB, data 9.2 GB, uploads 0.0 GB): "
                                          "delete data to resume it", "usage": {"total": 50_200_000_000}}
                self.paused.discard(job_id)
                return 200, {"jobID": job_id, "status": "running"}
            if parts[2:3] == ["steps"] and parts[4:] == ["log"]:
                tail = int(path.split("tail=")[1].split("&")[0])
                return 200, {"jobID": job_id, "step": parts[3], "status": "running",
                             "log": "\n".join(f"line {n}" for n in range(1, 4)[-tail:]), "truncated": tail < 3}
            if parts[2:] == ["steps"]:
                return 200, {"jobID": job_id, "steps": {"sim": "successful", "rerun": "running"}}
            if method == "DELETE":
                del self.jobs[job_id]                   # hydrowf-ogc deletes the workflow, outputs included
                return 200, {"jobID": job_id, "status": "dismissed"}
            return 200, {"type": "process", "processID": "ngiab-rerun", "jobID": job_id,
                         "status": self.jobs[job_id], "message": "", "progress": 5}
        return 404, {"code": "InvalidParameterValue", "type": "InvalidParameterValue", "description": parts[-1]}


@pytest.fixture
def ogc():
    fake = FakeOgc()
    with serving(fake.handle) as url:
        fake.url = url + "/ogc"
        yield fake


@pytest.fixture
def client(ogc):
    with OgcClient(ogc.url, lambda: TOKEN, timeout=5) as client:
        yield client


def closed_port() -> int:
    with socket.socket() as s:                      # bound then closed: nothing listens there
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start(client) -> str:
    return client.execute("ngiab-rerun", {"cng": CNG})["jobID"]


# ---- what the studio uses

def test_it_describes_a_process(client):
    assert list(client.describe("ngiab-rerun")["inputs"]) == ["cng"]


def test_every_request_asks_for_json_with_the_token(client, ogc):
    client.describe("ngiab-rerun")
    request = ogc.requests[-1]
    assert request["path"].endswith("?f=json")
    assert request["headers"]["Accept"] == "application/json"
    assert request["headers"]["Authorization"] == f"Bearer {TOKEN}"


def test_execute_starts_an_async_job_with_the_inputs(client, ogc):
    status_info = client.execute("ngiab-rerun", {"cng": CNG})
    request = ogc.requests[-1]
    assert status_info["status"] == "accepted" and status_info["jobID"] in ogc.jobs
    assert request["headers"]["Prefer"] == "respond-async"
    assert request["headers"]["Content-Type"] == "application/json"
    assert request["body"] == {"inputs": {"cng": CNG}}


def test_execute_keeps_the_outputs_asked_for_and_sends_no_keep_otherwise(client, ogc):
    client.execute("ngiab-rerun", {"cng": CNG}, ["to-cng/cng"])
    assert ogc.requests[-1]["body"] == {"inputs": {"cng": CNG}, "keep": ["to-cng/cng"]}


DRAFT = {"kind": "pipeline", "id": "alice/my-flow", "version": "0.0.1", "steps": []}


def test_a_draft_is_described_by_sending_its_pipeline(client, ogc):
    described = client.describe_draft(DRAFT)
    request = ogc.requests[-1]
    assert described["id"] == "alice:my-flow@draft" and list(described["inputs"]) == ["cng"]
    assert request["method"] == "POST" and request["path"].startswith("/ogc/drafts?")
    assert request["body"] == {"pipeline": DRAFT}


def test_a_draft_runs_as_an_async_job_with_its_pipeline_inputs_and_keep(client, ogc):
    status_info = client.execute_draft(DRAFT, {"cng": CNG}, ["to-cng/cng"])
    request = ogc.requests[-1]
    assert status_info["status"] == "accepted" and status_info["jobID"] in ogc.jobs
    assert request["path"].startswith("/ogc/drafts/execution?") and request["headers"]["Prefer"] == "respond-async"
    assert request["body"] == {"pipeline": DRAFT, "inputs": {"cng": CNG}, "keep": ["to-cng/cng"]}
    client.execute_draft(DRAFT, {"cng": CNG})
    assert "keep" not in ogc.requests[-1]["body"]


def test_a_draft_that_cant_run_is_refused_with_every_problem(client, ogc):
    ogc.answer = (422, {"error": "the pipeline can't run",
                        "problems": ["step run: not a registered tool", "output cng: no step to-cng"]})
    with pytest.raises(Refused) as refused:
        client.describe_draft(DRAFT)
    assert refused.value.status == 422
    assert str(refused.value).endswith("the pipeline can't run: step run: not a registered tool; "
                                       "output cng: no step to-cng")


def test_too_many_running_jobs_says_why(client, ogc):
    said = "you have 5 jobs running, the most at once: wait for one to finish, or dismiss one, to run another"
    ogc.answer = (429, {"code": "TooManyJobs", "description": said})
    with pytest.raises(Unavailable, match="wait for one to finish"):
        client.execute_draft(DRAFT, {"cng": CNG})
    ogc.answer = (429, "<html>slow down</html>", "text/html")             # nothing to say: the status
    with pytest.raises(Unavailable, match=r"can't answer right now \(429\)"):
        client.execute("ngiab-rerun", {"cng": CNG})
    ogc.answer = (503, {"description": "the registry can't be read right now"})   # only a 429 says why
    with pytest.raises(Unavailable, match=r"can't answer right now \(503\)"):
        client.jobs()


def test_a_kept_output_is_published_as_the_user(client, ogc):
    job_id = start(client)
    stored = client.publish_output(job_id, "to-cng", "cng", {"id": "alice/my-run", "version": "1.0.0"})
    request = ogc.requests[-1]
    assert stored == {"id": "alice/my-run", "version": "1.0.0", "kind": "data", "owner": "u1"}
    assert request["method"] == "POST" and request["path"].startswith(f"/ogc/jobs/{job_id}/outputs/to-cng/cng/publish")
    assert request["body"] == {"id": "alice/my-run", "version": "1.0.0"}


def test_a_file_output_is_saved_as_a_config_of_the_user(client, ogc):
    job_id = start(client)
    named = {"id": "alice/my-realization", "version": "0.1.0", "schema": "hydrowf/ngen-realization@2.0.0"}
    stored = client.save_output_as_config(job_id, "to-cng", "cng", named)
    request = ogc.requests[-1]
    assert stored["kind"] == "config" and stored["owner"] == "u1"
    assert request["method"] == "POST" and request["path"].startswith(f"/ogc/jobs/{job_id}/outputs/to-cng/cng/config")
    assert request["body"] == named


def test_a_kept_output_is_deleted_as_the_user_and_the_job_stays(client, ogc):
    job_id = start(client)
    assert client.delete_output(job_id, "to-cng", "cng")["deleted"] == 3
    request = ogc.requests[-1]
    assert request["method"] == "DELETE" and request["path"].startswith(f"/ogc/jobs/{job_id}/outputs/to-cng/cng")
    assert job_id in ogc.jobs


def test_data_is_listed_whole_or_only_the_users_and_read_one_at_a_time(client, ogc):
    assert [d["id"] for d in client.data()] == ["alice/my-run", "hydrowf/conus"]
    assert [d["id"] for d in client.data(mine=True)] == ["alice/my-run"]
    assert "owner=me" in ogc.requests[-1]["path"]
    assert client.datum("alice", "my-run", "1.0.0")["files"] == []
    assert client.usage()["total"] == 6


def test_a_files_presigned_address_is_found_as_the_user_and_never_followed(client, ogc):
    assert client.file_location("alice", "my-run", "1.0.0", "gridded/a b.tif") == \
        "https://s3.example/my-bucket/gridded/a%20b.tif?X-Amz-Signature=abc"
    request = ogc.requests[-1]
    assert request["path"].startswith("/ogc/data/alice/my-run/1.0.0/files/gridded/a%20b.tif")
    assert request["headers"]["Authorization"] == f"Bearer {TOKEN}"
    with pytest.raises(Refused) as err:
        client.file_location("alice", "gone", "1.0.0", "a.tif")
    assert err.value.status == 404


@pytest.mark.parametrize("path", ["", "a//b", "../a", "a/./b", "a/"])
def test_a_files_path_that_a_url_would_resolve_away_is_refused_unsent(client, ogc, path):
    sent = len(ogc.requests)
    with pytest.raises(Refused, match="not a file's path"):
        client.file_location("alice", "my-run", "1.0.0", path)
    assert len(ogc.requests) == sent


def test_an_answer_other_than_a_redirect_is_no_download(client, ogc):
    ogc.answer = (200, {"location": "https://elsewhere"})
    with pytest.raises(ServiceError, match="redirect to a download was expected"):
        client.file_location("alice", "my-run", "1.0.0", "a.tif")


def test_a_redirect_without_an_http_address_is_not_followed_anywhere(client, ogc):
    ogc.answer = (302, "", "text/plain", {"Location": "javascript:alert(1)"})
    with pytest.raises(ServiceError, match="without an http"):
        client.file_location("alice", "my-run", "1.0.0", "a.tif")


def test_an_upload_is_started_and_published_as_the_user(client, ogc):
    started = client.start_upload()
    assert started["prefix"] == "uploads/u1/up1/" and started["session_token"] == "ST"
    stored = client.publish_upload("up1", {"id": "alice/region", "version": "1.0.0"})
    request = ogc.requests[-1]
    assert request["path"].startswith("/ogc/data/uploads/up1/publish") and request["body"]["id"] == "alice/region"
    assert stored["location"] == "users/u1/data/alice/region/1.0.0/c1/"


def test_deleting_data_withdraws_it_and_an_unknown_one_is_refused(client, ogc):
    assert client.delete_data("alice", "my-run", "1.0.0")["deleted"] == 4
    assert ogc.requests[-1]["method"] == "DELETE"
    with pytest.raises(Refused) as err:
        client.delete_data("alice", "gone", "1.0.0")
    assert err.value.status == 404


def test_a_job_is_ogcs_record_and_jobs_list_them(client, ogc):
    job_id = start(client)
    assert client.job(job_id) == {"type": "process", "processID": "ngiab-rerun", "jobID": job_id,
                                  "status": "accepted", "message": "", "progress": 5}
    assert client.jobs() == [{"jobID": job_id, "status": "accepted"}]


def test_steps_are_each_steps_status(client):
    assert client.steps(start(client))["steps"] == {"sim": "successful", "rerun": "running"}


def test_a_steps_log_is_its_last_lines(client, ogc):
    job_id = start(client)
    assert client.step_log(job_id, "sim") == {"jobID": job_id, "step": "sim", "status": "running",
                                              "log": "line 1\nline 2\nline 3", "truncated": False}
    assert client.step_log(job_id, "a/b", tail=1)["log"] == "line 3"
    assert ogc.requests[-1]["path"].startswith(f"/ogc/jobs/{job_id}/steps/a%2Fb/log?")
    assert "tail=1" in ogc.requests[-1]["path"]


def test_a_paused_job_resumes_once_there_is_room(client, ogc):
    job_id = start(client)
    ogc.paused.add(job_id)
    ogc.room = False
    with pytest.raises(Refused) as err:
        client.resume(job_id)
    assert err.value.status == 413 and "delete data to resume it" in str(err.value)
    ogc.room = True
    assert client.resume(job_id) == {"jobID": job_id, "status": "running"}
    with pytest.raises(Refused) as err:                  # resumed: not paused any more
        client.resume(job_id)
    assert err.value.status == 409
    assert (ogc.requests[-1]["method"], ogc.requests[-1]["path"]) == ("POST", f"/ogc/jobs/{job_id}/resume?f=json")


def test_a_dismissed_job_is_gone(client, ogc):
    job_id = start(client)
    client.dismiss(job_id)
    with pytest.raises(Refused) as err:
        client.job(job_id)
    assert err.value.status == 404


@pytest.mark.parametrize("link", [
    {"href": CNG},                                                          # no presigner
    {"href": "https://s3.example/x.tgz?sig=1", "type": "application/gzip", "s3": CNG},   # presigned file
    {"s3": CNG, "type": "inode/directory", "truncated": False, "files": []},            # presigned directory
])
def test_results_are_ogcs_links_as_they_are(client, ogc, link):
    job_id = start(client)
    ogc.results[job_id] = {"cng": link}
    assert client.results(job_id) == {"cng": link}


def test_results_before_success_are_refused(client):
    job_id = start(client)
    with pytest.raises(Refused, match="not ready"):
        client.results(job_id)


@pytest.mark.parametrize("job_id", ["", ".", ".."])
def test_an_id_that_would_name_another_route_is_refused_unsent(client, ogc, job_id):
    with pytest.raises(Refused):
        client.job(job_id)
    assert ogc.requests == []


def test_a_callers_session_is_left_open():
    session = requests.Session()
    OgcClient("http://ogc.example/ogc", lambda: TOKEN, session=session).close()
    assert session.adapters                           # Session.close() clears them


def test_ids_are_escaped_in_the_path(client, ogc):
    with pytest.raises(Refused):
        client.job("../processes")
    assert ogc.requests[-1]["path"].startswith("/ogc/jobs/..%2Fprocesses?")


# ---- tokens

def test_the_token_is_asked_for_on_every_request(ogc):
    tokens = iter(["stale", TOKEN])                  # a refreshed token is used without a new client
    client = OgcClient(ogc.url, lambda: next(tokens), timeout=5)
    with pytest.raises(Unauthorized, match="log in again") as err:
        client.jobs()
    assert "stale" not in str(err.value)
    assert client.jobs() == []


@pytest.mark.parametrize("token", ["", "secret-tok\n", " secret-tok", "secret tok", "secret\x00tok", "secret\u2019tok",
                                   b"secret-tok"])
def test_an_unusable_token_is_unauthorized_and_never_shown(ogc, token):
    with pytest.raises(Unauthorized) as err:
        OgcClient(ogc.url, lambda: token, timeout=5).jobs()
    assert "secret" not in str(err.value) and err.value.__cause__ is None
    assert ogc.requests == []                         # refused before anything was sent


# ---- answers that aren't a yes

@pytest.mark.parametrize("status, body, text", [
    (400, {"code": "InvalidParameterValue", "description": "input baseline: 'nope' is not one of ['none']"},
     "input baseline: 'nope'"),
    (403, {"code": "Forbidden", "description": "input cng: not found"}, "input cng: not found"),   # ForbiddenInput
    (413, {"error": "the body is over 1048576 bytes"}, "the body is over"),                        # hydrowf-ogc's own
])
def test_a_refusal_carries_ogcs_reason(client, ogc, status, body, text):
    ogc.answer = (status, body)
    with pytest.raises(Refused, match=text) as err:
        client.execute("ngiab-rerun", {"cng": CNG})
    assert err.value.status == status


def test_an_unknown_job_is_refused_with_404(client):
    with pytest.raises(Refused) as err:
        client.job("no-such-job")
    assert err.value.status == 404


def test_a_refusal_without_a_reason_says_the_status(client, ogc):
    ogc.answer = (404, "<html>Not Found</html>", "text/html")
    with pytest.raises(Refused, match="/ogc answered 404"):
        client.jobs()


@pytest.mark.parametrize("status", [408, 429, 500, 502, 503, 504])
def test_a_read_without_a_usable_answer_is_unavailable(client, ogc, status):
    ogc.answer = (status, {"error": "internal error"})
    with pytest.raises(Unavailable):
        client.job("job-1")


@pytest.mark.parametrize("status", [500, 502, 504])
def test_an_execute_failing_after_it_was_sent_has_an_unknown_outcome(client, ogc, status):
    ogc.answer = (status, {"error": "internal error"})
    with pytest.raises(OutcomeUnknown, match="may have done it anyway"):
        client.execute("ngiab-rerun", {"cng": CNG})


@pytest.mark.parametrize("status", [408, 429])
def test_an_execute_turned_away_unread_is_unavailable(client, ogc, status):
    ogc.answer = (status, {"error": "slow down"})
    with pytest.raises(Unavailable):
        client.execute("ngiab-rerun", {"cng": CNG})


def test_an_execute_that_timed_out_waiting_for_an_answer_has_an_unknown_outcome():
    class SlowOgc(requests.Session):                  # sent, then no answer in time
        def request(self, *args, **kwargs):
            raise requests.ReadTimeout("read timed out")

    with pytest.raises(OutcomeUnknown):
        OgcClient("http://ogc.example/ogc", lambda: TOKEN, session=SlowOgc()).execute("ngiab-rerun", {})


def failing(error):
    class Failing(requests.Session):
        def request(self, *args, **kwargs):
            raise error
    return OgcClient("http://ogc.example/ogc", lambda: TOKEN, session=Failing())


def test_an_execute_whose_connection_dropped_after_sending_has_an_unknown_outcome():
    with pytest.raises(OutcomeUnknown):
        failing(requests.ConnectionError("connection reset by peer")).execute("ngiab-rerun", {})


def test_a_read_that_timed_out_is_unavailable():
    with pytest.raises(Unavailable):
        failing(requests.ReadTimeout("read timed out")).job("job-1")


def test_an_unreachable_ogc_is_unavailable_even_for_execute():
    client = OgcClient(f"http://127.0.0.1:{closed_port()}/ogc", lambda: TOKEN, timeout=2)
    with pytest.raises(Unavailable, match="can't be reached"):
        client.jobs()
    with pytest.raises(Unavailable, match="can't be reached"):     # never sent: nothing started
        client.execute("ngiab-rerun", {"cng": CNG})


@pytest.mark.parametrize("answer", [(200, "<html>log in</html>", "text/html"),    # e.g. a proxy's login page
                                    (200, ["not", "a", "dict"]),
                                    (200, "3")])
def test_an_answer_that_isnt_ogcs_is_an_error(client, ogc, answer):
    ogc.answer = answer
    with pytest.raises(ServiceError):
        client.execute("ngiab-rerun", {"cng": CNG})


def test_a_list_without_its_key_is_an_error(client, ogc):
    ogc.answer = (200, {"links": []})
    with pytest.raises(ServiceError, match="no jobs list"):
        client.jobs()


@pytest.mark.parametrize("status", [500, 502])
def test_a_dismiss_failing_after_it_was_sent_has_an_unknown_outcome(client, ogc, status):
    ogc.answer = (status, {"error": "internal error"})
    with pytest.raises(OutcomeUnknown):
        client.dismiss("job-1")


def test_a_redirect_is_not_followed(client, ogc):
    ogc.answer = (302, "", "text/plain", {"Location": ogc.url + "/jobs"})      # followed, it'd be a 200 list
    with pytest.raises(ServiceError, match="a redirect"):
        client.execute("ngiab-rerun", {"cng": CNG})
    assert len(ogc.requests) == 1


def test_a_failed_tls_handshake_sent_nothing():
    handshake = MaxRetryError(None, "/ogc", reason=TLSError("handshake failure"))
    with pytest.raises(Unavailable):
        failing(requests.exceptions.SSLError(handshake)).execute("ngiab-rerun", {})


def test_a_tls_failure_while_reading_the_answer_has_an_unknown_outcome():
    with pytest.raises(OutcomeUnknown):
        failing(requests.exceptions.SSLError(TLSError("bad record mac"))).execute("ngiab-rerun", {})
