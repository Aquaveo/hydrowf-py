import threading
import time

import pytest
import requests

from hydrowf.auth import ClientCredentials, Token
from hydrowf.service import ServiceError, Unauthorized, Unavailable

ISSUER = "https://kc.example/realms/hydrowf"
SECRET = "s3cret-value"


class Answer:
    def __init__(self, status, body):
        self.status_code, self._body = status, body

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class FakeIssuer:
    """A session that answers like an OIDC issuer: discovery, then a token per POST (token-1, token-2, ...)."""

    def __init__(self, token_answer=None, discovery=None, discovery_status=200, wait=None):
        self.discovery = discovery or {"issuer": ISSUER, "token_endpoint": f"{ISSUER}/protocol/openid-connect/token"}
        self.token_answer, self.discovery_status, self.wait = token_answer, discovery_status, wait
        self.gets, self.posts = 0, []

    def get(self, url, **kwargs):
        assert url == f"{ISSUER}/.well-known/openid-configuration"
        self.gets += 1
        return Answer(self.discovery_status, self.discovery)

    def post(self, url, data, **kwargs):
        assert url == self.discovery["token_endpoint"]
        if self.wait:
            self.wait()
        self.posts.append(data)
        if isinstance(self.token_answer, Exception):
            raise self.token_answer
        return self.token_answer or Answer(200, {"access_token": f"token-{len(self.posts)}", "expires_in": 300})


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


def credentials(issuer, clock=None, env=None):
    return ClientCredentials(ISSUER + "/", "hydrowf-cli", session=issuer, clock=clock or Clock(),
                             env={"HYDROWF_CLIENT_SECRET": SECRET} if env is None else env)


def test_a_token_as_it_is():
    assert Token("abc")() == "abc"
    assert Token(lambda: "fresh")() == "fresh"
    assert repr(Token("abc")) == repr(Token(lambda: "abc")) == "Token(***)"


def test_client_credentials_ask_once_and_keep_the_token_until_near_expiry():
    issuer, clock = FakeIssuer(), Clock()
    auth = credentials(issuer, clock)
    assert auth() == "token-1"
    assert issuer.posts == [{"grant_type": "client_credentials", "client_id": "hydrowf-cli", "client_secret": SECRET}]
    clock.now += 269                                    # 300 s lifetime, renewed 30 s before it ends
    assert auth() == "token-1"
    clock.now += 1
    assert auth() == "token-2"
    assert issuer.gets == 1                             # discovery once


def test_threads_share_one_token():
    asking = threading.Barrier(8)
    issuer = FakeIssuer()
    issuer.wait = lambda: time.sleep(0.2)                  # the first fetch is slow: the others queue on the lock
    auth = credentials(issuer)
    got = []

    def ask():
        asking.wait()
        got.append(auth())
    threads = [threading.Thread(target=ask) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert got == ["token-1"] * 8
    assert len(issuer.posts) == 1


def test_the_secret_is_never_shown():
    auth = credentials(FakeIssuer(Answer(401, {"error": "invalid_client", "error_description": SECRET})))
    with pytest.raises(Unauthorized) as err:
        auth()
    assert str(err.value) == f"{ISSUER} refused client hydrowf-cli's credentials (invalid_client)"
    kept = {k: v for k, v in vars(auth).items() if k != "env"}         # env is the environment, not a copy
    assert SECRET not in repr(auth) and SECRET not in str(kept)


def test_no_secret_in_the_environment():
    issuer = FakeIssuer()
    with pytest.raises(Unauthorized, match="no client secret: set HYDROWF_CLIENT_SECRET for client hydrowf-cli"):
        credentials(issuer, env={})()
    assert issuer.posts == []


def test_an_unreachable_issuer_leaves_no_request_behind():
    auth = credentials(FakeIssuer(requests.ConnectionError("down")))
    with pytest.raises(Unavailable, match=r"can't be reached \(ConnectionError\)") as err:
        auth()
    assert err.value.__context__ is None and err.value.__cause__ is None


def test_an_error_code_out_of_rfc_6749_is_not_shown():
    auth = credentials(FakeIssuer(Answer(401, {"error": "bad\nthing " + SECRET})))
    with pytest.raises(Unauthorized) as err:
        auth()
    assert str(err.value) == f"{ISSUER} refused client hydrowf-cli's credentials"


def test_a_refused_discovery_is_not_a_credentials_refusal():
    with pytest.raises(ServiceError, match="answered 403") as err:
        credentials(FakeIssuer(discovery_status=403))()
    assert not isinstance(err.value, Unauthorized)


def test_the_issuer_must_be_a_url():
    with pytest.raises(ValueError, match="issuer 'kc.example' is not an http.s. URL"):
        ClientCredentials("kc.example", "hydrowf-cli")


@pytest.mark.parametrize("discovery, message", [
    ({"issuer": ISSUER}, "has no token endpoint"),
    ({"issuer": ISSUER, "token_endpoint": "http://kc.example/token"}, "isn't https: the secret would go in clear"),
])
def test_a_bad_token_endpoint_is_refused(discovery, message):
    issuer = FakeIssuer(discovery=discovery)
    with pytest.raises(ServiceError, match=message):
        credentials(issuer)()
    assert issuer.posts == []


@pytest.mark.parametrize("lifetime", [True, 0, -5, float("nan"), float("inf"), "300"])
def test_a_token_without_a_usable_lifetime_is_refused(lifetime):
    with pytest.raises(ServiceError, match="no usable lifetime"):
        credentials(FakeIssuer(Answer(200, {"access_token": "t", "expires_in": lifetime})))()


@pytest.mark.parametrize("answer, error", [
    (Answer(503, {}), Unavailable),
    (Answer(429, {}), Unavailable),
    (requests.ConnectionError("down"), Unavailable),
    (Answer(400, ValueError("not json")), Unauthorized),
    (Answer(403, {"error": "unauthorized_client"}), Unauthorized),
    (Answer(200, {"token_type": "Bearer"}), ServiceError),
    (Answer(302, {}), ServiceError),
])
def test_the_issuers_failures(answer, error):
    with pytest.raises(error):
        credentials(FakeIssuer(answer))()


def test_a_discovery_document_for_another_issuer_is_refused():
    issuer = FakeIssuer(discovery={"issuer": "https://evil.example", "token_endpoint": "https://evil.example/t"})
    with pytest.raises(ServiceError, match="names another issuer"):
        credentials(issuer)()
    assert issuer.posts == []


def test_close_closes_only_its_own_session():
    given = FakeIssuer()
    given.close = lambda: pytest.fail("a session it was given is the caller's")
    credentials(given).close()
    own = ClientCredentials(ISSUER, "hydrowf-cli")
    closed = []
    own.session.close = lambda: closed.append(True)
    own.close()
    assert closed == [True]
