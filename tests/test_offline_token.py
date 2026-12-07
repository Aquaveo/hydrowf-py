"""offline_token (a person gets an offline token for scripts and CI) and RefreshToken.revoke."""
import os
import stat

import pytest
from test_auth import Answer, Clock
from test_device_login import DEVICE_URL, ISSUER, OFFLINE, REFRESH, REVOKE_URL, DeviceIssuer

from hydrowf.auth import RefreshToken, offline_token
from hydrowf.service import ServiceError, Unauthorized

posix = pytest.mark.skipif(not hasattr(os, "getuid"), reason="file modes are POSIX's")


def offline(n=1, refresh=REFRESH, scope="offline_access profile email"):
    return Answer(200, {"access_token": f"token-{n}", "expires_in": 300, "refresh_token": refresh,
                        "scope": scope})


def get(issuer, path, shown=None):
    return offline_token(ISSUER, "hydrowf-py", path, session=issuer, sleep=lambda s: None,
                         show=(shown.append if shown is not None else lambda text: None))


def test_the_offline_token_goes_to_a_file_and_is_never_shown(tmp_path):
    issuer, shown = DeviceIssuer(polls=[offline()]), []
    path = get(issuer, tmp_path / "offline-token", shown)
    assert path.read_text() == REFRESH + "\n"
    assert issuer.posts[0] == (DEVICE_URL, {"client_id": "hydrowf-py", "scope": "offline_access"})
    assert len(shown) == 1 and REFRESH not in shown[0]


@posix
def test_only_this_user_can_read_it_and_the_folder_named_is_left_as_it_is(tmp_path):
    folder = tmp_path / "home"
    folder.mkdir(mode=0o755)
    folder.chmod(0o755)
    path = get(DeviceIssuer(polls=[offline()]), folder / "offline-token")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(folder.stat().st_mode) == 0o755             # the caller's folder, like their home
    assert [p.name for p in folder.iterdir()] == ["offline-token"]


def test_a_path_with_a_tilde_is_the_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert get(DeviceIssuer(polls=[offline()]), "~/offline-token") == tmp_path / "offline-token"


def test_without_offline_access_granted_nothing_is_written_and_the_login_is_ended(tmp_path):
    path, issuer = tmp_path / "offline-token", DeviceIssuer(polls=[offline(scope="profile email")])
    with pytest.raises(Unauthorized, match="granted client hydrowf-py no offline access"):
        get(issuer, path)
    assert not path.exists()
    assert issuer.posts[-1] == (REVOKE_URL, {"client_id": "hydrowf-py", "token": REFRESH,
                                             "token_type_hint": "refresh_token"})


def test_offline_access_without_a_refresh_token_writes_nothing(tmp_path):
    path = tmp_path / "offline-token"
    answer = Answer(200, {"access_token": "t", "expires_in": 300, "scope": "offline_access"})
    with pytest.raises(ServiceError, match="sent no refresh token"):
        get(DeviceIssuer(polls=[answer]), path)
    assert not path.exists()


@pytest.mark.skipif(not hasattr(os, "getuid") or os.getuid() == 0, reason="needs POSIX modes, not root")
def test_a_file_it_cant_write_is_an_os_error_naming_it(tmp_path):
    locked = tmp_path / "locked"
    locked.mkdir(mode=0o500)
    with pytest.raises(OSError, match="the offline token couldn't be written to .*locked/offline-token"):
        get(DeviceIssuer(polls=[offline()]), locked / "offline-token")


def script(issuer, env=None):
    return RefreshToken(ISSUER, "hydrowf-py", session=issuer, clock=Clock(),
                        env={"HYDROWF_REFRESH_TOKEN": OFFLINE} if env is None else env)


def test_a_script_revokes_its_offline_token(tmp_path):
    issuer = DeviceIssuer(refreshes=[offline(1, "rotated")])
    auth = script(issuer)
    assert auth() == "token-1"
    auth.revoke()
    assert issuer.posts[-1] == (REVOKE_URL, {"client_id": "hydrowf-py", "token": OFFLINE,
                                             "token_type_hint": "refresh_token"})
    issuer.refreshes.append(Answer(400, {"error": "invalid_grant"}))
    with pytest.raises(Unauthorized, match="refused the refresh token"):
        auth()                                                       # its access token was dropped too


def test_revoking_without_a_token_asks_nothing():
    issuer = DeviceIssuer()
    with pytest.raises(Unauthorized, match="no refresh token"):
        script(issuer, env={}).revoke()
    assert issuer.posts == []


def test_a_revocation_the_issuer_refuses_is_an_error():
    with pytest.raises(ServiceError, match="didn't end the login"):
        script(DeviceIssuer(revoke=Answer(400, {"error": "unsupported_token_type"}))).revoke()


def test_the_granted_scopes_are_recorded():
    auth = script(DeviceIssuer(refreshes=[offline()]))
    auth()
    assert auth.granted == {"offline_access", "profile", "email"}
