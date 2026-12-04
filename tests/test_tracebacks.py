"""No error keeps a token or secret in a frame it can reach: what an error reporter that shows locals (an error
tracker, a debug page, pytest --showlocals) would find, walked here without one."""
import socket
import time
from datetime import datetime

import pytest
import requests
from fake_http import serving
from test_auth import ISSUER, SECRET, Answer, FakeIssuer

from hydrowf.auth import ClientCredentials
from hydrowf.ogc import OgcClient
from hydrowf.service import Refused, ServiceError, Unauthorized

TOKEN = "eyJ-a-users-token"
ACCESS = "eyJ-a-service-accounts-token"


def reachable_locals(err):
    """Every local an error reporter could show: the error's frames, and those of any error chained to it."""
    while err is not None:
        tb = err.__traceback__
        while tb:
            yield from tb.tb_frame.f_locals.items()
            tb = tb.tb_next
        err = err.__cause__ or err.__context__


def leaks(err, *secrets):
    return [name for name, value in reachable_locals(err) if any(s in repr(value) for s in secrets)]


def closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def answering(status, delay=0.0):
    def handle(method, path, headers, body):
        time.sleep(delay)
        return status, {"description": "no"}
    return handle


@pytest.mark.parametrize("status, delay, call", [
    (401, 0, lambda c: c.jobs()),                                   # login expired
    (500, 0, lambda c: c.jobs()),                                   # unavailable
    (500, 0, lambda c: c.execute("p", {})),                         # a POST: outcome unknown
    (403, 0, lambda c: c.job("j")),                                 # refused
    (200, 1, lambda c: c.execute("p", {})),                         # sent, then timed out: outcome unknown
])
def test_no_ogc_error_keeps_the_token(status, delay, call):
    with serving(answering(status, delay)) as url:
        with pytest.raises(ServiceError) as caught:
            call(OgcClient(url, lambda: TOKEN, timeout=0.3))
    assert leaks(caught.value, TOKEN) == []


def test_an_unreachable_service_keeps_no_token():
    with pytest.raises(ServiceError) as caught:
        OgcClient(f"http://127.0.0.1:{closed_port()}", lambda: TOKEN, timeout=2).jobs()
    assert caught.value.__context__ is None
    assert leaks(caught.value, TOKEN) == []


@pytest.mark.parametrize("answer", [
    Answer(401, {"error": "invalid_client"}),                                  # the secret refused
    requests.ConnectionError("down"),                                          # the issuer unreachable
    Answer(200, {"access_token": ACCESS, "expires_in": float("nan")}),         # a token with no usable lifetime
    Answer(200, {"access_token": "", "expires_in": 60}),                       # no token
])
def test_no_issuer_error_keeps_the_secret_or_the_token(answer):
    auth = ClientCredentials(ISSUER, "hydrowf-cli", session=FakeIssuer(answer),
                             env={"HYDROWF_CLIENT_SECRET": SECRET})
    with pytest.raises(ServiceError) as caught:
        auth()
    assert leaks(caught.value, SECRET, ACCESS) == []


def test_an_unusable_token_is_not_shown():
    """A token read from a file keeps its newline: refused, and its frame doesn't keep it."""
    with serving(answering(200)) as url:
        with pytest.raises(Unauthorized) as caught:
            OgcClient(url, lambda: TOKEN + "\n").jobs()
    assert leaks(caught.value, TOKEN) == []


@pytest.mark.parametrize("inputs", [{"when": datetime.now()}, {"x": float("nan")}])
def test_a_body_that_isnt_json_is_refused_before_the_token_is_read(inputs):
    asked = []
    with serving(answering(201)) as url:
        with pytest.raises(Refused, match="can't be sent as JSON") as caught:
            OgcClient(url, lambda: asked.append(1) or TOKEN).execute("p", inputs)
    assert caught.value.status == 400 and asked == []


def test_the_token_callables_own_failure_is_its_own():
    """A portal's token refresh that times out isn't the service's failure (nor an outcome unknown)."""
    def refresh():
        raise requests.ReadTimeout("the portal's token refresh")
    with serving(answering(201)) as url:
        with pytest.raises(requests.ReadTimeout):
            OgcClient(url, refresh).execute("p", {})


def test_a_refusal_through_requests_keeps_no_secret():
    """The issuer refusal again, through requests itself: its frames build the form with the secret."""
    def handle(method, path, headers, body):
        if path.endswith("/.well-known/openid-configuration"):
            return 200, {"issuer": base[0], "token_endpoint": base[0] + "/token"}
        return 401, {"error": "invalid_client"}
    base = []
    with serving(handle) as url:
        base.append(url)
        auth = ClientCredentials(url, "hydrowf-cli", env={"HYDROWF_CLIENT_SECRET": SECRET}, timeout=5)
        with pytest.raises(Unauthorized) as caught:
            auth()
    assert leaks(caught.value, SECRET) == []
