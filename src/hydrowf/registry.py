"""A client for hydrowf-registry as the user: the entries they may see (public ones and their own) and
publishing their pipelines. Answers are the registry's JSON. Errors: see service.py; an entry the registry
refuses is Refused with its problems as the reason (422), 409 for a version that exists, 403 for an id
that's someone else's.

Entries are hydrowf-core's models (Tool, DataType, DataSource, ConfigSchema, Config, Pipeline): publish() checks
one before sending it (a config against its schema too), get() returns one. The registry keeps every published
version: none is deleted, since runs and pipelines name them. withdraw() takes one of the user's versions out of
listings and new references, its body kept; a data source is withdrawn with OgcClient.delete_data, its bytes too.
A version is immutable except its labels (title, description, tags): edit() changes them on every version."""
from __future__ import annotations

from hydrowf_core.models.entries import Config, ConfigSchema, Entry, config_problems
from pydantic import BaseModel, TypeAdapter, ValidationError

from .service import Refused, ServiceClient, ServiceError, part

ENTRY: TypeAdapter[Entry] = TypeAdapter(Entry)

KINDS = ("tool", "datatype", "data", "schema", "config", "pipeline")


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

    def withdraw(self, entry_id: str, version: str) -> None:
        """Withdraw one of the user's entry versions: left out of listings and new references, its body kept for the
        runs and pipelines that name it. Refused 403 for someone else's, 404 for one the registry doesn't know. A
        withdrawn version is never published again under the same number."""
        self._request("DELETE", f"/entries/{part(entry_id)}/{part(version)}")

    def edit(self, entry_id: str, set: dict, was: dict) -> list[dict]:
        """Change an entry's labels in place: `set` holds any of title, description and tags, `was` the same keys
        as the user last read them. Every version of it they see and nobody withdrew carries them afterwards;
        the answer is those versions, as stored. Nothing a run reads changes, so no new version is needed.
        Refused 409 when someone changed them since (read them again), 403 for someone else's namespace or a
        tool without tool-authors, 404 for an entry they can't see, 422 with the problems for labels core
        refuses. OutcomeUnknown when the answer was lost: read the entry before trying again."""
        return self._list("PATCH", f"/entries/{part(entry_id)}", json={"set": set, "was": was})

    def publish(self, entry: Entry | dict) -> Entry:
        """Publish one entry version as the user: the entry as stored (its owner is the user). A dict is
        checked against hydrowf-core's models first (a model too): pydantic's ValidationError, nothing sent. What
        needs other entries (a pipeline's tools, their formats) the registry checks: Refused 422 with its problems.
        A config is checked here against its schema (fetched), as the registry would: Refused 422, nothing sent.
        A ServiceError when it was stored but this hydrowf-core can't read the answer: entry() gives it."""
        model = ENTRY.validate_python(entry.model_dump() if isinstance(entry, BaseModel) else entry)
        if isinstance(model, Config):
            self._check_config(model)
        stored = self._dict("POST", "/entries", json=model.model_dump(mode="json"))
        try:
            return ENTRY.validate_python(stored)
        except ValidationError:
            unreadable = f"{model.id}@{model.version}"
        raise ServiceError(f"published {unreadable}, but this hydrowf-core can't read the registry's answer (a newer "
                           "core's?): registry.entry() gives it as stored")

    def _check_config(self, config: Config) -> None:
        """Refused 422 when `config`'s type is unknown (or not yours), isn't a schema, or its value doesn't follow it:
        core's own check. A schema this core can't read (an older or newer core's) is left to the registry."""
        where, of = f"config {config.id}@{config.version}", f"{config.type.id}@{config.type.version}"
        try:
            schema = self.get(config.type.id, config.type.version)
        except Refused as refused:
            if refused.status != 404:
                raise
            raise Refused(422, f"{where}: its type {of} is unknown (or not yours)") from refused
        except ValidationError:
            return
        if not isinstance(schema, ConfigSchema):
            raise Refused(422, f"{where}: its type {of} is a {schema.kind}, not a schema")
        if problems := config_problems(config.value, schema.json_schema):
            raise Refused(422, f"{where} doesn't follow {of}: {'; '.join(problems)}")
