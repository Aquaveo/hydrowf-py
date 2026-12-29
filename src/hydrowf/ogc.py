"""A client for hydrowf-ogc's /ogc (OGC API - Processes) as the user: their processes (public pipelines and
their own), their jobs, each job's steps and results. Answers are /ogc's JSON, passed on as they are.
Errors: see service.py."""
from collections.abc import Sequence

from .service import ServiceClient, ServiceError, key_path, part


class OgcClient(ServiceClient):
    name = "/ogc"
    params = {"f": "json"}

    def runner(self) -> str | None:
        """What runs this instance's jobs (argo, hpc), as its landing page says; None from an /ogc that doesn't
        say (before hydrowf-ogc reported it)."""
        runner = self._dict("GET", "").get("runner")
        return runner if isinstance(runner, str) and runner else None

    def describe(self, process_id: str) -> dict:
        return self._dict("GET", f"/processes/{part(process_id)}")

    def execute(self, process_id: str, inputs: dict, keep: Sequence[str] = ()) -> dict:
        """Start a job (asynchronously), keeping the step outputs `keep` ("<step>/<output>") past it: /ogc's
        statusInfo, {"jobID", "status", ...}. OutcomeUnknown if it may have started anyway."""
        body = {"inputs": inputs, **({"keep": list(keep)} if keep else {})}
        return self._dict("POST", f"/processes/{part(process_id)}/execution", json=body,
                          headers={"Prefer": "respond-async"})

    def describe_draft(self, pipeline: dict) -> dict:
        """The process description of a pipeline never published (a draft: hydrowf-core's pipeline, as JSON), as
        the user could run it: its inputs. Refused (422) with the problems when it can't run. Changes nothing:
        an OutcomeUnknown (a 5xx, as for any POST) is safe to ask again."""
        return self._dict("POST", "/drafts", json={"pipeline": pipeline})

    def execute_draft(self, pipeline: dict, inputs: dict, keep: Sequence[str] = ()) -> dict:
        """Start a job running a draft (asynchronously), as execute does: /ogc's statusInfo. Its job id reads back
        like any other; its pipeline is the one it ran, never one published under the same id. Its outputs are
        published through a published pipeline that runs what it ran (publish_output). OutcomeUnknown if it may
        have started anyway."""
        body = {"pipeline": pipeline, "inputs": inputs, **({"keep": list(keep)} if keep else {})}
        return self._dict("POST", "/drafts/execution", json=body, headers={"Prefer": "respond-async"})

    def publish_output(self, job_id: str, step: str, output: str, entry: dict) -> dict:
        """Publish a kept output of the user's job as a data source of theirs: the registry's stored entry. A
        draft's job adds `pipeline`: {id, version}, a published pipeline that runs what it ran (Refused 409
        without one). OutcomeUnknown if it may have been published anyway."""
        return self._dict("POST", f"/jobs/{part(job_id)}/outputs/{part(step)}/{part(output)}/publish", json=entry)

    def save_output_as_config(self, job_id: str, step: str, output: str, config: dict) -> dict:
        """Save a small file output of the user's job as a config of theirs: the registry's stored entry. `config`
        names it and its schema: {id, version, title, schema: "<id>@<version>", description?, visibility?}; the
        value is the file's, checked against the schema; a draft's job adds `pipeline`, as publish_output.
        OutcomeUnknown if it may have been saved anyway."""
        return self._dict("POST", f"/jobs/{part(job_id)}/outputs/{part(step)}/{part(output)}/config", json=config)

    def delete_output(self, job_id: str, step: str, output: str) -> dict:
        """Delete a kept output of the user's finished job, never published: /ogc's answer. A kept output outlives
        its job, so this is the way to remove one before the job is dismissed."""
        return self._dict("DELETE", f"/jobs/{part(job_id)}/outputs/{part(step)}/{part(output)}")

    def data(self, mine: bool = False) -> list[dict]:
        """The data sources the user may use (public, and their own), or only their own: /ogc's summaries."""
        return listed(self._dict("GET", "/data", params={"owner": "me"} if mine else None), "data")

    def datum(self, namespace: str, name: str, version: str) -> dict:
        """One data source as published, with its files and links when it is kept in the bucket."""
        return self._dict("GET", f"/data/{part(namespace)}/{part(name)}/{part(version)}")

    def file_location(self, namespace: str, name: str, version: str, path: str) -> str:
        """Where the user downloads one file of a data source: /ogc's redirect, a presigned address that expires.
        Asked with the user's token, so their private data's files are found too."""
        return self._request("GET", f"/data/{part(namespace)}/{part(name)}/{part(version)}/files/{key_path(path)}",
                             redirect=True)

    def data_credentials(self, namespace: str, name: str, version: str) -> dict:
        """Read-only S3 keys for a data source's location, to read it in place: access_key_id, secret_access_key,
        session_token, expiration, endpoint, region, bucket and prefixes. Secrets: never stored or logged here."""
        return self._dict("GET", f"/data/{part(namespace)}/{part(name)}/{part(version)}/credentials")

    def start_upload(self) -> dict:
        """A new upload of the user's: its id, bucket, prefix, S3 endpoint and region, and STS keys that may only
        write it for a while. They are the user's to use; never stored or logged here."""
        return self._dict("POST", "/data/uploads")

    def publish_upload(self, upload_id: str, body: dict) -> dict:
        """The user's upload published as a data source of theirs: the stored entry. OutcomeUnknown if it may have
        been published anyway (publishing again answers that it exists)."""
        return self._dict("POST", f"/data/uploads/{part(upload_id)}/publish", json=body)

    def usage(self) -> dict:
        """The user's storage by part (runs, data, uploads, other), the total and their quota, in bytes."""
        return self._dict("GET", "/data/usage")

    def delete_data(self, namespace: str, name: str, version: str) -> dict:
        """Withdraw one of the user's data sources and delete its bytes. OutcomeUnknown if it may have anyway."""
        return self._dict("DELETE", f"/data/{part(namespace)}/{part(name)}/{part(version)}")

    def jobs(self) -> list[dict]:
        return listed(self._dict("GET", "/jobs"), "jobs")

    def job(self, job_id: str) -> dict:
        """{"jobID", "processID", "status", "message", "progress", ...}. A dismissed job is gone: Refused 404."""
        return self._dict("GET", f"/jobs/{part(job_id)}")

    def steps(self, job_id: str) -> dict:
        """{"jobID", "steps": {step: pending|running|successful|failed|skipped}}, in the pipeline's order, and
        while the job is paused at the storage quota, "paused": {"since", "until"}."""
        return self._dict("GET", f"/jobs/{part(job_id)}/steps")

    def step_log(self, job_id: str, step: str, tail: int = 200) -> dict:
        """{"jobID", "step", "status", "log", "truncated"}: the last `tail` lines (at most 1000) a step's tool
        wrote, while the cluster keeps its pod; empty before it starts and once the run is cleaned up. Read again
        to follow a running step. A step not in the job is Refused 404."""
        return self._dict("GET", f"/jobs/{part(job_id)}/steps/{part(step)}/log", params={"tail": tail})

    def resume(self, job_id: str) -> dict:
        """Carry on a job paused at the storage quota, at its next step. Refused 409 when it isn't paused, 413
        (the usage in the message) while the user is still at the quota. Resuming twice changes nothing, so an
        OutcomeUnknown (/ogc's 503: storage unreadable, before anything changed) is safe to retry."""
        return self._dict("POST", f"/jobs/{part(job_id)}/resume")

    def results(self, job_id: str) -> dict:
        """Each output's link ({"href"} and/or {"s3"}, a directory's "files"). Only for a successful job."""
        return self._dict("GET", f"/jobs/{part(job_id)}/results")

    def dismiss(self, job_id: str) -> None:
        """Stop a job and delete it, outputs included."""
        self._request("DELETE", f"/jobs/{part(job_id)}")


def listed(body: dict, key: str) -> list:
    if not isinstance(body.get(key), list):
        raise ServiceError(f"/ogc's answer has no {key} list")
    return body[key]
