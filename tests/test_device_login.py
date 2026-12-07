"""DeviceLogin (a person's login, RFC 8628) and RefreshToken (a script's offline token), against a fake issuer."""
import pytest
import requests
from test_auth import Answer, Clock

from hydrowf.auth import DEVICE_GRANT, DeviceLogin, RefreshToken
from hydrowf.service import ServiceError, Unauthorized, Unavailable

ISSUER = "https://kc.example/realms/hydrowf"
TOKEN_URL = f"{ISSUER}/protocol/openid-connect/token"
DEVICE_URL = f"{ISSUER}/protocol/openid-connect/auth/device"
REVOKE_URL = f"{ISSUER}/protocol/openid-connect/revoke"
DEVICE_CODE = "device-code-a-polling-secret"
REFRESH = "refresh-token-of-the-login"
OFFLINE = "offline-token-from-the-environment"
START = {"device_code": DEVICE_CODE, "user_code": "ABCD-EFGH", "verification_uri": f"{ISSUER}/device",
         "verification_uri_complete": f"{ISSUER}/device?user_code=ABCD-EFGH", "expires_in": 600, "interval": 5}


def pending(code="authorization_pending"):
    return Answer(400, {"error": code})


def granted(n=1, refresh=REFRESH):
    return Answer(200, {"access_token": f"token-{n}", "expires_in": 300, "refresh_token": refresh,
                        "token_type": "Bearer"})


class DeviceIssuer:
    """A session that answers like Keycloak: discovery, the device endpoint (`start`), and the token endpoint,
    whose answers are queued per grant type (`polls` for the device code, `refreshes` for refresh tokens)."""

    def __init__(self, polls=(), refreshes=(), start=None, discovery=None, revoke=None):
        self.discovery = discovery or {"issuer": ISSUER, "token_endpoint": TOKEN_URL,
                                       "device_authorization_endpoint": DEVICE_URL, "revocation_endpoint": REVOKE_URL}
        self.revoke = revoke or Answer(200, ValueError("RFC 7009: an empty body"))
        self.start = start or Answer(200, dict(START))
        self.polls, self.refreshes = list(polls), list(refreshes)
        self.posts = []

    def get(self, url, **kwargs):
        assert url == f"{ISSUER}/.well-known/openid-configuration"
        return Answer(200, self.discovery)

    def post(self, url, data, **kwargs):
        self.posts.append((url, dict(data)))
        if url == REVOKE_URL:
            if isinstance(self.revoke, Exception):
                raise self.revoke
            return self.revoke
        if url == DEVICE_URL:
            return Answer(self.start.status_code, dict(self.start._body)) \
                if isinstance(self.start._body, dict) else self.start
        assert url == TOKEN_URL
        queue = self.polls if data["grant_type"] == DEVICE_GRANT else self.refreshes
        answer = queue.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


class Waiting:
    """`sleep` and `show` for a login: sleeping moves the clock; what is shown is kept."""

    def __init__(self, clock):
        self.clock, self.slept, self.shown = clock, [], []

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.clock.now += seconds

    def show(self, text):
        self.shown.append(text)


def login(issuer, cache=False):
    clock = Clock()
    waiting = Waiting(clock)
    auth = DeviceLogin(ISSUER, "hydrowf-py", session=issuer, clock=clock, sleep=waiting.sleep, show=waiting.show,
                       cache=cache)
    return auth, clock, waiting


def test_a_login_shows_the_url_and_code_and_waits_for_the_person():
    issuer = DeviceIssuer(polls=[pending(), pending(), granted()])
    auth, _, waiting = login(issuer)
    assert auth() == "token-1"
    assert waiting.shown == [f"To log in to {ISSUER}, open {START['verification_uri_complete']} "
                             "and check that it shows the code ABCD-EFGH"]
    assert waiting.slept == [5, 5, 5]
    assert issuer.posts[0] == (DEVICE_URL, {"client_id": "hydrowf-py"})
    assert issuer.posts[1:] == [(TOKEN_URL, {"grant_type": DEVICE_GRANT, "client_id": "hydrowf-py",
                                             "device_code": DEVICE_CODE})] * 3


def test_without_the_complete_url_it_shows_the_plain_one():
    start = {k: v for k, v in START.items() if k != "verification_uri_complete"}
    auth, _, waiting = login(DeviceIssuer(polls=[granted()], start=Answer(200, start)))
    auth()
    assert f"open {ISSUER}/device and" in waiting.shown[0]


def test_slow_down_adds_five_seconds_to_every_later_poll():
    auth, _, waiting = login(DeviceIssuer(polls=[pending("slow_down"), pending(), granted()]))
    auth()
    assert waiting.slept == [5, 10, 10]


@pytest.mark.parametrize("code, message", [
    ("access_denied", "was denied"),
    ("expired_token", "expired before the login was finished"),
    ("invalid_grant", r"refused the device login \(invalid_grant\)"),
    ("bad\ncode", "refused the device login$"),                      # not an RFC 6749 code: not shown
])
def test_a_login_ends_on_any_answer_but_pending(code, message):
    auth, _, _ = login(DeviceIssuer(polls=[pending(), pending(code)]))
    with pytest.raises(Unauthorized, match=message):
        auth()


def test_a_login_nobody_finishes_ends_when_its_code_expires():
    start = dict(START, expires_in=12)
    issuer = DeviceIssuer(polls=[pending(), pending()], start=Answer(200, start))
    auth, _, waiting = login(issuer)
    with pytest.raises(Unauthorized, match="expired before the login was finished"):
        auth()
    assert waiting.slept == [5, 5, 2] and len(issuer.posts) == 3      # the last wait ends at 12 s: no poll


def test_an_issuer_out_for_a_moment_slows_the_login_without_ending_it():
    issuer = DeviceIssuer(polls=[requests.ConnectionError("down"), Answer(503, {}), granted()])
    auth, _, waiting = login(issuer)
    assert auth() == "token-1"
    assert waiting.slept == [5, 10, 15]


def test_an_issuer_out_until_the_code_expires_is_unavailable():
    start = dict(START, expires_in=12)
    auth, _, _ = login(DeviceIssuer(polls=[pending(), requests.ConnectionError("down")], start=Answer(200, start)))
    with pytest.raises(Unavailable, match=r"can't be reached \(ConnectionError\)"):
        auth()


def test_the_issuers_interval_and_window_are_bounded():
    start = dict(START, interval=1e9, expires_in=1e9)
    issuer = DeviceIssuer(polls=[pending()] * 30, start=Answer(200, start))
    auth, _, waiting = login(issuer)
    with pytest.raises(Unauthorized, match="expired"):
        auth()
    assert max(waiting.slept) == 60 and sum(waiting.slept) == 1800


def test_a_200_that_isnt_a_token_answer_is_the_issuers_error():
    auth, _, _ = login(DeviceIssuer(polls=[Answer(200, ValueError("not json"))]))
    with pytest.raises(ServiceError, match="answered 200") as caught:
        auth()
    assert not isinstance(caught.value, Unauthorized)


@pytest.mark.parametrize("start", [
    dict(START, verification_uri_complete="http://kc.example/device"),                     # https issuer, http URL
    dict(START, verification_uri_complete=None, verification_uri="javascript:alert(1)"),
    dict(START, user_code="ABCD\x1b[2J"),                                                  # a terminal escape
])
def test_a_url_or_code_unfit_to_show_is_refused(start):
    auth, _, waiting = login(DeviceIssuer(start=Answer(200, start)))
    with pytest.raises(ServiceError, match="won't show"):
        auth()
    assert waiting.shown == []


def test_the_login_token_is_kept_then_refreshed_with_the_newest_refresh_token():
    issuer = DeviceIssuer(polls=[granted()], refreshes=[granted(2, "refresh-2"), granted(3, "refresh-3")])
    auth, clock, waiting = login(issuer)
    assert auth() == "token-1"
    clock.now += 269
    assert auth() == "token-1"                                        # renewed 30 s before its 300 s end
    clock.now += 1
    assert auth() == "token-2"
    clock.now += 300
    assert auth() == "token-3"
    refreshes = [data["refresh_token"] for _, data in issuer.posts if data.get("grant_type") == "refresh_token"]
    assert refreshes == [REFRESH, "refresh-2"] and len(waiting.shown) == 1


def test_a_refused_refresh_token_means_a_new_login():
    issuer = DeviceIssuer(polls=[granted(), granted(2)], refreshes=[Answer(400, {"error": "invalid_grant"})])
    auth, clock, waiting = login(issuer)
    auth()
    clock.now += 300
    assert auth() == "token-2"
    assert len(waiting.shown) == 2


def test_an_unreachable_issuer_on_refresh_is_not_a_new_login():
    issuer = DeviceIssuer(polls=[granted()], refreshes=[requests.ConnectionError("down")])
    auth, clock, waiting = login(issuer)
    auth()
    clock.now += 300
    with pytest.raises(Unavailable):
        auth()
    assert len(waiting.shown) == 1


def test_no_code_or_token_is_kept_or_shown_after_a_login():
    auth, _, waiting = login(DeviceIssuer(polls=[granted()]))
    auth()
    assert DEVICE_CODE not in repr(vars(auth)) and DEVICE_CODE not in " ".join(waiting.shown)
    assert repr(auth) == f"DeviceLogin({ISSUER!r}, 'hydrowf-py')"


@pytest.mark.parametrize("start, error, message", [
    (Answer(200, {"user_code": "X", "verification_uri": "https://kc.example/d"}), ServiceError, "without its codes"),
    (Answer(401, {"error": "unauthorized_client"}), Unauthorized,
     r"refused a device login for client hydrowf-py \(unauthorized_client\)"),
])
def test_a_login_that_cant_start(start, error, message):
    issuer = DeviceIssuer(start=start)
    auth, _, waiting = login(issuer)
    with pytest.raises(error, match=message):
        auth()
    assert waiting.shown == [] and len(issuer.posts) == 1


def test_an_issuer_without_device_logins_is_refused():
    issuer = DeviceIssuer(discovery={"issuer": ISSUER, "token_endpoint": TOKEN_URL})
    with pytest.raises(ServiceError, match="has no device authorization endpoint"):
        login(issuer)[0]()
    assert issuer.posts == []


def offline(issuer, env=None):
    return RefreshToken(ISSUER, "hydrowf-py", session=issuer, clock=Clock(),
                        env={"HYDROWF_REFRESH_TOKEN": OFFLINE} if env is None else env)


def test_a_refresh_token_from_the_environment_is_exchanged_and_never_kept():
    issuer = DeviceIssuer(refreshes=[granted(1, "a-new-refresh-token")])
    auth = offline(issuer)
    assert auth() == "token-1"
    assert issuer.posts == [(TOKEN_URL, {"grant_type": "refresh_token", "client_id": "hydrowf-py",
                                         "refresh_token": OFFLINE})]
    kept = repr({k: v for k, v in vars(auth).items() if k != "env"})
    assert OFFLINE not in kept and "a-new-refresh-token" not in kept and OFFLINE not in repr(auth)


def test_without_a_refresh_token_a_script_is_told_what_to_set():
    issuer = DeviceIssuer()
    with pytest.raises(Unauthorized, match="no refresh token: set HYDROWF_REFRESH_TOKEN"):
        offline(issuer, env={})()
    assert issuer.posts == []


def test_a_refused_refresh_token_is_unauthorized_and_starts_no_login():
    issuer = DeviceIssuer(refreshes=[Answer(400, {"error": "invalid_grant"})])
    with pytest.raises(Unauthorized, match=rf"^{ISSUER} refused the refresh token \(invalid_grant\)$"):
        offline(issuer)()
    assert [url for url, _ in issuer.posts] == [TOKEN_URL]
