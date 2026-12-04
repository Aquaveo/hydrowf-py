"""A client for hydrowf-registry as the user: the entries they may see (public ones and their own) and
publishing their pipelines. Answers are the registry's JSON. Errors: see service.py; an entry the registry
refuses is Refused with its problems as the reason (422), 409 for a version that exists, 403 for an id
that's someone else's."""
from .service import Refused, ServiceClient, part

KINDS = ("tool", "datatype", "data", "pipeline")


class RegistryClient(ServiceClient):
    name = "the registry"

    def entries(self, kind: str | None = None) -> list[dict]:
        """The entries the user may see, by id then version (oldest first); only `kind`'s with a kind."""
        if kind is not None and kind not in KINDS:
            raise Refused(400, f"kind is one of {', '.join(KINDS)}")
        return self._list("GET", "/entries", params={"kind": kind} if kind else None)

    def entry(self, entry_id: str, version: str) -> dict:
        return self._dict("GET", f"/entries/{part(entry_id)}/{part(version)}")

    def publish(self, entry: dict) -> dict:
        """Publish one entry version as the user: the entry as stored (its owner is the user)."""
        return self._dict("POST", "/entries", json=entry)
