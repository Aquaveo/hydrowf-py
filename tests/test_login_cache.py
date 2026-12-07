"""DeviceLogin's login kept on disk between kernels, and logout."""
import json
import os
import stat
import warnings

import pytest
import requests
from test_auth import Answer
from test_device_login import ISSUER, REFRESH, REVOKE_URL, DeviceIssuer, granted, login

from hydrowf.auth import DeviceLogin, default_cache_dir
from hydrowf.service import ServiceError, Unauthorized, Unavailable

posix = pytest.mark.skipif(not hasattr(os, "getuid"), reason="file owners and modes are POSIX's")


def kept(auth):
    return json.loads(auth.cache_file.read_text())


def test_a_login_is_kept_for_the_next_kernel(tmp_path):
    first, _, waiting = login(DeviceIssuer(polls=[granted()]), cache=tmp_path)
    first()
    assert kept(first) == {"issuer": ISSUER, "client_id": "hydrowf-py", "refresh_token": REFRESH}
    issuer = DeviceIssuer(refreshes=[granted(2, "refresh-2")])
    second, _, waiting2 = login(issuer, cache=tmp_path)
    assert second() == "token-2" and waiting2.shown == []                 # no new login
    assert issuer.posts[0][1]["refresh_token"] == REFRESH
    assert kept(second)["refresh_token"] == "refresh-2"                   # the newest one, for the next


@posix
def test_only_this_user_can_read_it(tmp_path):
    auth, _, _ = login(DeviceIssuer(polls=[granted()]), cache=tmp_path / "logins")
    auth()
    assert stat.S_IMODE(auth.cache_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(auth.cache_file.parent.stat().st_mode) == 0o700
    assert [p.name for p in auth.cache_file.parent.iterdir()] == [auth.cache_file.name]   # no temp file left


def spoil_mode(path):
    path.chmod(0o644)


def spoil_link(path):
    real = path.with_name("elsewhere.json")
    path.rename(real)
    path.symlink_to(real)


def spoil_fifo(path):
    path.unlink()
    os.mkfifo(path)                                       # opened blocking, it would hang the kernel


def spoil_dir(path):
    path.unlink()
    path.mkdir()


def spoil_json(path):
    path.write_text("{not json")


def spoil_issuer(path):
    path.write_text(json.dumps({"issuer": "https://evil.example", "client_id": "hydrowf-py", "refresh_token": "x"}))


@posix
@pytest.mark.parametrize("spoil, warns", [(spoil_mode, True), (spoil_link, True), (spoil_fifo, True),
                                          (spoil_dir, True), (spoil_json, False), (spoil_issuer, False)])
def test_a_file_it_mightnt_trust_means_a_new_login(tmp_path, spoil, warns):
    first, _, _ = login(DeviceIssuer(polls=[granted()]), cache=tmp_path)
    first()
    spoil(first.cache_file)
    issuer = DeviceIssuer(polls=[granted(2)])
    second, _, waiting = login(issuer, cache=tmp_path)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        assert second() == "token-2"
    said = [str(w.message) for w in caught]                # a directory there also can't be replaced: 2nd warning
    assert said[:1] == ([f"hydrowf: ignored {second.cache_file}: it isn't a file only you can read"] if warns else [])
    assert len(said) == (2 if spoil is spoil_dir else 1 if warns else 0)
    assert len(waiting.shown) == 1
    assert not any(data.get("grant_type") == "refresh_token" for _, data in issuer.posts)


def test_a_refused_kept_login_is_deleted_then_replaced(tmp_path):
    first, _, _ = login(DeviceIssuer(polls=[granted()]), cache=tmp_path)
    first()
    second, _, waiting = login(DeviceIssuer(refreshes=[Answer(400, {"error": "invalid_grant"})],
                                            polls=[granted(2, "refresh-new")]), cache=tmp_path)
    assert second() == "token-2" and len(waiting.shown) == 1
    assert kept(second)["refresh_token"] == "refresh-new"


def test_a_refused_kept_login_is_deleted_even_if_the_new_one_fails(tmp_path):
    first, _, _ = login(DeviceIssuer(polls=[granted()]), cache=tmp_path)
    first()
    second, _, _ = login(DeviceIssuer(refreshes=[Answer(400, {"error": "invalid_grant"})],
                                      polls=[Answer(400, {"error": "access_denied"})]), cache=tmp_path)
    with pytest.raises(Unauthorized, match="denied"):
        second()
    assert not second.cache_file.exists()


@posix
def test_a_folder_it_cant_write_warns_and_the_login_still_works(tmp_path):
    locked = tmp_path / "locked"
    locked.mkdir(mode=0o500)
    auth, _, _ = login(DeviceIssuer(polls=[granted()]), cache=locked / "logins")
    with pytest.warns(UserWarning, match="the login isn't kept"):
        assert auth() == "token-1"


def test_without_a_cache_nothing_is_written(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    auth, _, _ = login(DeviceIssuer(polls=[granted()]), cache=False)
    auth()
    assert auth.cache_file is None and list(tmp_path.iterdir()) == []


def test_logout_revokes_and_forgets(tmp_path):
    issuer = DeviceIssuer(polls=[granted(), granted(2)])
    auth, _, waiting = login(issuer, cache=tmp_path)
    auth()
    auth.logout()
    assert (REVOKE_URL, {"client_id": "hydrowf-py", "token": REFRESH, "token_type_hint": "refresh_token"}) \
        in issuer.posts
    assert not auth.cache_file.exists()
    assert auth() == "token-2" and len(waiting.shown) == 2                 # the next request logs in again


def test_logout_in_a_new_kernel_revokes_the_kept_login(tmp_path):
    login(DeviceIssuer(polls=[granted()]), cache=tmp_path)[0]()
    issuer = DeviceIssuer()
    auth, _, _ = login(issuer, cache=tmp_path)
    auth.logout()
    assert [url for url, _ in issuer.posts] == [REVOKE_URL] and not auth.cache_file.exists()


@pytest.mark.parametrize("revoke, error", [(requests.ConnectionError("down"), Unavailable),
                                           (Answer(400, {"error": "unsupported_token_type"}), ServiceError)])
def test_logout_forgets_even_when_the_issuer_doesnt_revoke(tmp_path, revoke, error):
    auth, _, waiting = login(DeviceIssuer(polls=[granted()], revoke=revoke), cache=tmp_path)
    auth()
    with pytest.raises(error):
        auth.logout()
    assert not auth.cache_file.exists()
    auth.session = DeviceIssuer(polls=[granted(2)])
    assert auth() == "token-2" and len(waiting.shown) == 2           # nothing left: a new login


def test_logout_without_a_login_asks_nothing(tmp_path):
    issuer = DeviceIssuer()
    login(issuer, cache=tmp_path)[0].logout()
    assert issuer.posts == []


def test_logins_of_other_issuers_or_clients_are_other_files(tmp_path):
    a = login(DeviceIssuer(), cache=tmp_path)[0]
    b = DeviceLogin(ISSUER, "another-client", cache=tmp_path)
    c = DeviceLogin("https://kc.example/realms/other", "hydrowf-py", cache=tmp_path)
    assert len({a.cache_file, b.cache_file, c.cache_file}) == 3


def test_the_default_folder_follows_xdg(tmp_path):
    assert default_cache_dir({"XDG_CACHE_HOME": str(tmp_path)}) == tmp_path / "hydrowf" / "logins"
    home = default_cache_dir({}).parent.parent
    assert default_cache_dir({"XDG_CACHE_HOME": "relative/dir"}).parent.parent == home   # not absolute: ignored


def test_a_login_refused_in_one_kernel_doesnt_delete_another_kernels_newer_one(tmp_path):
    a, clock_a, _ = login(DeviceIssuer(polls=[granted(1, "refresh-a")]), cache=tmp_path)
    a()                                                   # kernel A keeps refresh-a
    b, _, waiting_b = login(DeviceIssuer(polls=[granted(2, "refresh-b")]), cache=tmp_path)
    b.cache_file.unlink()                                 # kernel B logs in on its own and keeps refresh-b
    b()
    issuer = DeviceIssuer(refreshes=[Answer(400, {"error": "invalid_grant"}), granted(3, "refresh-c")])
    a.session = issuer
    clock_a.now += 300
    assert a() == "token-3"                               # refresh-a refused: A takes B's newer login
    assert [d["refresh_token"] for _, d in issuer.posts] == ["refresh-a", "refresh-b"]
    assert kept(a)["refresh_token"] == "refresh-c" and len(waiting_b.shown) == 1


def test_logout_also_ends_a_newer_login_another_kernel_kept(tmp_path):
    a, _, _ = login(DeviceIssuer(polls=[granted(1, "refresh-a")]), cache=tmp_path)
    a()
    b, _, _ = login(DeviceIssuer(polls=[granted(2, "refresh-b")]), cache=tmp_path)
    b.cache_file.unlink()
    b()
    issuer = DeviceIssuer()
    a.session = issuer
    a.logout()
    assert [d["token"] for url, d in issuer.posts if url == REVOKE_URL] == ["refresh-a", "refresh-b"]
    assert not a.cache_file.exists()


@posix
def test_a_folder_open_to_others_is_closed_and_one_not_ours_isnt_used(tmp_path):
    open_folder = tmp_path / "open"
    open_folder.mkdir(mode=0o755)
    open_folder.chmod(0o755)
    auth, _, _ = login(DeviceIssuer(polls=[granted()]), cache=open_folder)
    auth()
    assert stat.S_IMODE(open_folder.stat().st_mode) == 0o700 and auth.cache_file.exists()


@posix
def test_a_folder_that_isnt_ours_isnt_used(tmp_path):
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    (tmp_path / "linked").symlink_to(real)
    auth, _, _ = login(DeviceIssuer(polls=[granted()]), cache=tmp_path / "linked")
    with pytest.warns(UserWarning, match="not your folder"):
        assert auth() == "token-1"
    assert list(real.iterdir()) == []
