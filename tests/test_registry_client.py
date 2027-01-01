"""The registry client against a fake hydrowf-registry over real HTTP, answering as its FastAPI app does:
lists of entries, {"detail": <text>} refusals, and {"detail": [{"loc", "msg"}]} for an entry it won't take."""
from urllib.parse import unquote

import pytest
from fake_http import serving
from hydrowf_core.models.entries import Config, DataType, Pipeline
from pydantic import ValidationError

from hydrowf.registry import RegistryClient
from hydrowf.service import OutcomeUnknown, Refused, ServiceError, Unauthorized

TOKEN = "token-1"
TOOL = {"kind": "tool", "id": "ngiab-run", "version": "0.1.0", "visibility": "public"}
FLOW = {"kind": "pipeline", "id": "me/my-flow", "version": "0.1.0", "title": "Greet, then shout", "visibility": "owner",
        "inputs": [{"name": "name", "type": "string"}], "outputs": {"upper": {"step": "shout", "output": "upper"}},
        "steps": [{"name": "greet", "tool": {"id": "hydrowf/memo-greet", "version": "0.1.0"},
                   "inputs": {"name": {"input": "name"}}},
                  {"name": "shout", "tool": {"id": "hydrowf/memo-shout", "version": "0.1.0"},
                   "inputs": {"text": {"step": "greet", "output": "greeting"}}}]}
TEXT = {"kind": "datatype", "id": "me/text", "version": "1.0.0", "title": "A text file", "visibility": "public",
        "storage": {"driver": "stac", "format": "other", "item_from": "manifest.json"}}


class FakeRegistry:
    def __init__(self):
        self.entries, self.requests = [TOOL], []
        self.answer = None

    def handle(self, method, path, headers, body):
        self.requests.append({"method": method, "path": path, "headers": headers, "body": body})
        if headers.get("Authorization") != f"Bearer {TOKEN}":
            return 401, {"detail": "Invalid bearer token"}
        if self.answer:
            answer, self.answer = self.answer, None
            return answer
        route, _, query = path.partition("?")
        parts = [unquote(p) for p in route.strip("/").split("/")]
        if parts == ["entries"] and method == "POST":
            if any((x["id"], x["version"]) == (body["id"], body["version"]) for x in self.entries):
                return 409, {"detail": f"{body['id']}@{body['version']} exists: versions are immutable"}
            self.entries.append({**body, "owner": "me"})
            return 201, self.entries[-1]
        if parts == ["entries"]:
            kind = dict(p.split("=") for p in query.split("&") if p).get("kind")
            return 200, [x for x in self.entries if kind in (None, x["kind"])]
        if parts[0] == "entries" and len(parts) == 3 and method == "DELETE":
            found = [x for x in self.entries if (x["id"], x["version"]) == (parts[1], parts[2])]
            if not found:
                return 404, {"detail": f"no entry {parts[1]}@{parts[2]}"}
            if found[0].get("owner") != "me":
                return 403, {"detail": f"{parts[1]} isn't yours"}
            self.entries.remove(found[0])
            return 204, "", "application/json"
        if parts[0] == "entries" and len(parts) == 2 and method == "PATCH":     # labels, on every version
            found = [x for x in self.entries if x["id"] == parts[1]]
            if not found:
                return 404, {"detail": f"no entry {parts[1]}"}
            if any(found[-1].get(key) != value for key, value in body["was"].items()):
                return 409, {"detail": f"{parts[1]}'s labels changed since you read them; read them again"}
            for entry in found:
                entry.update(body["set"])
            return 200, found
        if parts[0] == "entries" and len(parts) == 3:
            found = [x for x in self.entries if (x["id"], x["version"]) == (parts[1], parts[2])]
            return (200, found[0]) if found else (404, {"detail": f"no entry {parts[1]}@{parts[2]}"})
        return 404, {"detail": "Not Found"}


@pytest.fixture
def registry():
    fake = FakeRegistry()
    with serving(fake.handle) as url:
        fake.url = url
        yield fake


@pytest.fixture
def client(registry):
    with RegistryClient(registry.url, lambda: TOKEN, timeout=5) as client:
        yield client


def test_entries_are_listed_as_the_user_sees_them_by_kind(client, registry):
    client.publish(FLOW)
    assert [x["id"] for x in client.entries()] == ["ngiab-run", "me/my-flow"]
    assert [x["id"] for x in client.entries("pipeline")] == ["me/my-flow"]
    assert registry.requests[-1]["headers"]["Authorization"] == f"Bearer {TOKEN}"
    assert "f=json" not in registry.requests[-1]["path"]                 # /ogc's parameter, not the registry's


def test_a_published_entry_comes_back_as_stored(client):
    stored = client.publish(FLOW)
    assert isinstance(stored, Pipeline) and stored.owner == "me"


GREETING = {"kind": "schema", "id": "me/greeting", "version": "1.0.0", "title": "A greeting", "visibility": "owner",
            "json_schema": {"type": "object", "properties": {"text": {"type": "string"}},
                            "additionalProperties": False}}
HELLO = {"kind": "config", "id": "me/hello", "version": "0.1.0", "title": "Hello", "visibility": "owner",
         "type": {"id": "me/greeting", "version": "1.0.0"}, "value": {"text": "hi"}}


def test_a_schema_then_a_config_following_it_are_published_and_listed_by_kind(client):
    assert (client.publish(GREETING).kind, client.publish(HELLO).owner) == ("schema", "me")
    assert [x["id"] for x in client.entries("schema")] == ["me/greeting"]
    assert [x["id"] for x in client.entries("config")] == ["me/hello"]


@pytest.mark.parametrize("config, reason", [
    ({**HELLO, "value": {"text": 3}}, "config me/hello@0.1.0 doesn't follow me/greeting@1.0.0: text: 3 is not of type "
                                      "'string'"),
    ({**HELLO, "type": {"id": "me/my-flow", "version": "0.1.0"}}, "its type me/my-flow@0.1.0 is a pipeline, not a "
                                                                  "schema"),
    ({**HELLO, "type": {"id": "me/nothing", "version": "1.0.0"}}, "its type me/nothing@1.0.0 is unknown (or not "
                                                                  "yours)"),
    ({**HELLO, "value": {"text": 3, "extra": True}}, "the top level: Additional properties are not allowed ('extra' "
                                                     "was unexpected); text: 3 is not of type 'string'"),
    (Config.model_validate({**HELLO, "value": {"text": 3}}), "text: 3 is not of type 'string'"),
], ids=["a value it doesn't follow", "a type that isn't a schema", "an unknown schema", "several problems",
        "a model, not a dict"])
def test_a_config_is_checked_against_its_schema_before_anything_is_sent(client, registry, config, reason):
    client.publish(GREETING)
    registry.entries.append({**FLOW, "owner": "me"})
    with pytest.raises(Refused) as refused:
        client.publish(config)
    assert refused.value.status == 422 and reason in str(refused.value)
    assert [r["method"] for r in registry.requests if r["path"] == "/entries"] == ["POST"]    # the schema's only


def test_a_model_is_published_as_json_with_its_defaults(client, registry):
    client.publish(DataType.model_validate(TEXT))
    body = registry.requests[-1]["body"]
    assert (body["kind"], body["id"], body["storage"]["driver"], body["owner"]) == ("datatype", "me/text", "stac", "")
    assert body["storage"]["archive"] == "none"                        # a default, sent: the server's core takes it


@pytest.mark.filterwarnings("ignore::UserWarning")             # pydantic dumping the unvalidated model, as meant
def test_a_model_built_without_validation_is_checked_too(client, registry):
    with pytest.raises(ValidationError):
        client.publish(Pipeline.model_construct(**{**FLOW, "steps": []}))
    assert registry.requests == []


def test_a_stored_entry_this_core_cannot_read_says_it_was_published(client, registry):
    registry.answer = (201, {**TEXT, "owner": "me", "added_by_a_newer_core": True})
    with pytest.raises(ServiceError, match="published me/text@1.0.0, but .* registry.entry"):
        client.publish(TEXT)


def test_an_entry_core_refuses_is_never_sent(client, registry):
    with pytest.raises(ValidationError):
        client.publish({**FLOW, "steps": []})
    assert registry.requests == []


def test_get_returns_the_model_and_entry_the_body_as_stored(client):
    client.publish(TEXT)
    assert isinstance(client.get("me/text", "1.0.0"), DataType)
    assert client.entry("me/text", "1.0.0")["owner"] == "me"


def test_get_of_an_entry_this_core_cannot_read(client, registry):
    registry.entries.append({"kind": "tool", "id": "old/tool", "version": "0.1.0"})   # an older core's body
    with pytest.raises(ValidationError):
        client.get("old/tool", "0.1.0")
    assert client.entry("old/tool", "0.1.0")["id"] == "old/tool"


def test_publishing_a_version_again_is_refused_with_409(client):
    client.publish(FLOW)
    with pytest.raises(Refused, match="versions are immutable") as err:
        client.publish(FLOW)
    assert err.value.status == 409


def test_an_entry_the_registry_wont_take_carries_each_problem(client, registry):
    registry.answer = (422, {"detail": [{"loc": ["body", "steps", 0, "tool"], "msg": "no tool ngiab-nope@0.1.0",
                                         "type": "registry"},
                                        {"loc": ["body"], "msg": "steps form a cycle", "type": "registry"}]})
    with pytest.raises(Refused) as err:
        client.publish(FLOW)
    assert err.value.status == 422
    assert str(err.value) == "steps.0.tool: no tool ngiab-nope@0.1.0; steps form a cycle"


def test_an_unknown_kind_is_refused_unsent(client, registry):
    with pytest.raises(Refused, match="kind is one of"):
        client.entries("tools")
    assert registry.requests == []


def test_an_unknown_entry_is_404(client):
    with pytest.raises(Refused, match="no entry nope@1.0.0") as err:
        client.entry("nope", "1.0.0")
    assert err.value.status == 404


def test_a_bad_token_is_unauthorized(registry):
    with pytest.raises(Unauthorized):
        RegistryClient(registry.url, lambda: "stale", timeout=5).entries()


def test_a_publish_failing_after_it_was_sent_has_an_unknown_outcome(client, registry):
    registry.answer = (500, {"detail": "Internal Server Error"})
    with pytest.raises(OutcomeUnknown):
        client.publish(FLOW)


def test_an_object_where_a_list_belongs_is_an_error(client, registry):
    registry.answer = (200, {"entries": []})
    with pytest.raises(ServiceError, match="where a list was expected"):
        client.entries()


def test_datatypes_are_listed_by_kind_too(client, registry):
    """Parameters name datatypes: the editor reads them to tell which data sources fit a parameter."""
    registry.entries.append({"kind": "datatype", "id": "hydrowf/ngen-run", "version": "1.0.0", "visibility": "public",
                             "storage": {"driver": "stac", "archive": "tgz"}})
    assert [x["id"] for x in client.entries("datatype")] == ["hydrowf/ngen-run"]


def test_a_config_whose_schema_this_core_cant_read_is_left_to_the_registry(client, registry):
    registry.entries.append({**GREETING, "owner": "me", "json_schema": {"type": "object", "patternProperties": {}}})
    assert client.publish(HELLO).id == "me/hello"                       # sent: the registry checks it with its core


def test_a_withdrawn_version_leaves_the_listing(client, registry):
    client.publish(FLOW)
    assert client.withdraw("me/my-flow", "0.1.0") is None
    assert registry.requests[-1]["method"] == "DELETE"
    assert registry.requests[-1]["path"] == "/entries/me%2Fmy-flow/0.1.0"
    assert [x["id"] for x in client.entries()] == ["ngiab-run"]


def test_an_edit_sends_the_labels_and_what_was_read_and_returns_every_version(client, registry):
    client.publish(FLOW)
    client.publish({**FLOW, "version": "0.2.0"})
    versions = client.edit("me/my-flow", {"title": "Greet"}, {"title": "Greet, then shout"})
    assert [(x["version"], x["title"]) for x in versions] == [("0.1.0", "Greet"), ("0.2.0", "Greet")]
    sent = registry.requests[-1]
    assert (sent["method"], sent["path"]) == ("PATCH", "/entries/me%2Fmy-flow")
    assert sent["body"] == {"set": {"title": "Greet"}, "was": {"title": "Greet, then shout"}}


def test_an_edit_after_someone_elses_is_refused_with_409(client):
    client.publish(FLOW)
    client.edit("me/my-flow", {"title": "Greet"}, {"title": "Greet, then shout"})
    with pytest.raises(Refused, match="read them again") as err:
        client.edit("me/my-flow", {"title": "Shout"}, {"title": "Greet, then shout"})
    assert err.value.status == 409


def test_an_edit_whose_answer_is_lost_has_an_unknown_outcome(client, registry):
    registry.answer = (500, {"detail": "Internal Server Error"})
    with pytest.raises(OutcomeUnknown):
        client.edit("me/my-flow", {"title": "Greet"}, {"title": "Greet, then shout"})


def test_withdrawing_someone_elses_or_an_unknown_version_is_refused(client):
    with pytest.raises(Refused, match="isn't yours") as err:
        client.withdraw("ngiab-run", "0.1.0")
    assert err.value.status == 403
    with pytest.raises(Refused, match="no entry me/nope@1.0.0") as err:
        client.withdraw("me/nope", "1.0.0")
    assert err.value.status == 404
