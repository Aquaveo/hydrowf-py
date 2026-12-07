"""A client for hydrowf-registry as the user: the entries they may see (public ones and their own) and
publishing their pipelines. Answers are the registry's JSON. Errors: see service.py; an entry the registry
refuses is Refused with its problems as the reason (422), 409 for a version that exists, 403 for an id
that's someone else's.

Entries are hydrowf-core's models (Tool, DataType, DataSource, Pipeline): publish() checks one before sending
it, get() returns one. The registry keeps every published version: tools, datatypes and pipelines are never
deleted (runs and pipelines name them); a data source is withdrawn with OgcClient.delete_data, its bytes too."""
from __future__ import annotations

from hydrowf_core.models.entries import Entry
from pydantic import BaseModel, TypeAdapter, ValidationError

from .service import Refused, ServiceClient, ServiceError, part

ENTRY: TypeAdapter[Entry] = TypeAdapter(Entry)

KINDS = ("tool", "datatype", "data", "pipeline")


class RegistryClient(ServiceClient):
    name = "the registry"

    def entries(self, kind: str | None = None) -> list[dict]:
        """The entries the user may see, by id then version (oldest first); only `kind`'s with a kind."""
        if kind is not None and kind not in KINDS:
            raise Refused(400, f"kind is one of {', '.join(KINDS)}")
        return self._list("GET", "/entries", params={"kind": kind} if kind else None)

    def entry(self, entry_id: str, version: str) -> dict:
        """One entry version as the registry stored it, a dict: what get() parses."""
        return self._dict("GET", f"/entries/{part(entry_id)}/{part(version)}")

    def get(self, entry_id: str, version: str) -> Entry:
        """One entry version as a hydrowf-core model. pydantic's ValidationError when this core can't read it
        (stored by an older or newer one): entry() still gives it as stored."""
        return ENTRY.validate_python(self.entry(entry_id, version))

    def publish(self, entry: Entry | dict) -> Entry:
        """Publish one entry version as the user: the entry as stored (its owner is the user). A dict is
        checked against hydrowf-core's models first (a model too): pydantic's ValidationError, nothing sent. What
        needs other entries (a pipeline's tools, their formats) the registry checks: Refused 422 with its problems.
        A ServiceError when it was stored but this hydrowf-core can't read the answer: entry() gives it."""
        model = ENTRY.validate_python(entry.model_dump() if isinstance(entry, BaseModel) else entry)
        stored = self._dict("POST", "/entries", json=model.model_dump(mode="json"))
        try:
            return ENTRY.validate_python(stored)
        except ValidationError:
            unreadable = f"{model.id}@{model.version}"
        raise ServiceError(f"published {unreadable}, but this hydrowf-core can't read the registry's answer (a newer "
                           "core's?): registry.entry() gives it as stored")
