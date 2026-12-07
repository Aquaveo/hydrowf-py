"""How the SDK gets the bearer token it sends: an Auth is any callable that returns one, asked before every
request (service.ServiceClient's `token`).

- Token: a token you already have (a string), or a callable that gives one (a JupyterHub's, a portal's).
- DeviceLogin: a person's login, in a notebook or a terminal: it shows a URL and a code, the person logs in in
  any browser, on any device, and the SDK gets their token (RFC 8628). The login is kept on disk (only this
  user can read it), so the next kernel or script needn't log in again; logout() ends it.
- RefreshToken: a script's or CI's, nobody watching: a person's offline token, read from the environment.
  offline_token() gets one (a device login that asks for offline access), into a file only you can read.
- ClientCredentials: a service account's (CI, a service): its client id and a secret read from the environment.

No token or secret is ever in a message, a repr or an exception's context, and no frame an error keeps shows it.
Failures are service.py's errors: Unauthorized (log in again, or fix the credentials), Unavailable (the
issuer can't be reached; ask again later).
"""
from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import math
import os
import re
import stat
import tempfile
import threading
import time
import typing
import warnings
from collections.abc import Callable
from pathlib import Path

import requests

from .service import ServiceError, Unauthorized, Unavailable

Auth = Callable[[], str]
MARGIN = 30                      # seconds: a token this close to expiring is renewed first
ERROR_CODE = re.compile(r"[a-z_]{1,64}")    # RFC 6749's error codes: anything else isn't shown
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
POLL = 5                         # seconds between polls when the issuer names no interval (RFC 8628 3.2)
LOGIN_WINDOW = 600               # seconds a login code lasts when the issuer doesn't say
MAX_POLL = 60                    # seconds: the longest wait between polls, whatever the issuer asks
MAX_WINDOW = 1800                # seconds: the longest a login is waited for, whatever the issuer says


class Token:
    """A token as it is: a string, or a callable asked each time."""

    def __init__(self, value: str | Callable[[], str]):
        self._value = value

    def __call__(self) -> str:
        return self._value() if callable(self._value) else self._value

    def __repr__(self) -> str:
        return "Token(***)"


class _Issuer:
    """What the auths that ask an OIDC issuer share: its discovery document, its JSON answers, and the access
    token, kept until MARGIN s before it expires. Several clients, on several threads, may share one: the
    first to need a token gets it, the others wait for it."""

    def __init__(self, issuer: str, client_id: str, *, session: requests.Session | None, timeout: float,
                 env: typing.Mapping[str, str], clock: Callable[[], float]):
        if not isinstance(issuer, str) or not issuer.startswith(("https://", "http://")):
            raise ValueError(f"issuer {issuer!r} is not an http(s) URL")
        self.issuer, self.client_id = issuer.rstrip("/"), client_id
        self.own_session = session is None
        self.session, self.timeout, self.env, self.clock = session or requests.Session(), timeout, env, clock
        self._discovery: dict | None = None
        self._token: str | None = None
        self._until = 0.0
        self._lock = threading.Lock()
        self.granted: frozenset[str] = frozenset()         # the scopes the last token answer granted

    def close(self) -> None:
        if self.own_session:
            self.session.close()

    def __call__(self) -> str:
        with self._lock:
            if self._token is None or self.clock() >= self._until - MARGIN:
                self._token, lifetime = self._fetch()
                self._until = self.clock() + lifetime
                self._settled()
            return self._token

    def _fetch(self) -> tuple[str, float]:
        raise NotImplementedError

    def _settled(self) -> None:
        """After a new token is stored: what can fail without losing it (no frame then holds a token)."""

    def _access(self, answer: dict) -> tuple[str, float]:
        """The access token and its lifetime from a token answer, which is emptied: no frame keeps the rest."""
        token, lifetime = answer.pop("access_token", None), answer.get("expires_in", 60)
        scope = answer.get("scope")
        self.granted = frozenset(scope.split()) if isinstance(scope, str) else frozenset()
        answer.clear()
        if not isinstance(token, str) or not token:
            raise ServiceError(f"{self.issuer} answered without an access token")
        if not usable_lifetime(lifetime):
            del token                                       # this error's frames mustn't keep it
            raise ServiceError(f"{self.issuer} answered with a token that has no usable lifetime")
        return token, float(lifetime)

    def _refresh_token(self) -> str:
        raise NotImplementedError

    def _keep(self, refresh: object) -> None:
        """The refresh token a token answer brought (None without one); kept only by those that log in."""

    def _refreshed(self) -> tuple[str, float]:
        url = self._endpoint("token_endpoint")
        answer = self._json(lambda: self.session.post(url, timeout=self.timeout, allow_redirects=False, data={
            "grant_type": "refresh_token", "client_id": self.client_id,
            "refresh_token": self._refresh_token()}), f"{self.issuer} refused the refresh token")
        self._keep(answer.pop("refresh_token", None))
        return self._access(answer)

    def _revoke(self) -> None:
        """The refresh token ended at the issuer (RFC 7009): it, and the access tokens it gives, stop working."""
        url = self._endpoint("revocation_endpoint")
        status, _ = self._answer(lambda: self.session.post(url, timeout=self.timeout, allow_redirects=False, data={
            "client_id": self.client_id, "token": self._refresh_token(), "token_type_hint": "refresh_token"}))
        if status != 200:
            raise ServiceError(f"{self.issuer} didn't end the login ({status})")

    def _endpoint(self, name: str) -> str:
        """An endpoint the issuer's discovery document names (token_endpoint, ...); discovered once."""
        if self._discovery is None:
            doc = self._json(lambda: self.session.get(f"{self.issuer}/.well-known/openid-configuration",
                                                      timeout=self.timeout, allow_redirects=False), None)
            if str(doc.get("issuer", "")).rstrip("/") != self.issuer:
                raise ServiceError(f"{self.issuer}'s discovery document names another issuer")
            self._discovery = doc
        endpoint, label = self._discovery.get(name), name.replace("_", " ")
        if not isinstance(endpoint, str) or not endpoint.startswith(("https://", "http://")):
            raise ServiceError(f"{self.issuer}'s discovery document has no {label}")
        if self.issuer.startswith("https://") and not endpoint.startswith("https://"):
            raise ServiceError(f"{self.issuer}'s {label} isn't https: the secret would go in clear")
        return endpoint

    def _answer(self, send: Callable[[], requests.Response]) -> tuple[int, object]:
        """The issuer's status and JSON body (None when not JSON). Asking for a token changes nothing, so
        any failure to answer is Unavailable."""
        failed = None
        try:
            response = send()
        except requests.RequestException as err:      # its request holds the form: raised outside, no context
            failed = type(err).__name__
        if failed:
            raise Unavailable(f"{self.issuer} can't be reached ({failed})")
        status = response.status_code
        try:
            body = response.json()
        except ValueError:
            body = None
        del response                                  # its request holds the form: no frame keeps it
        if status >= 500 or status in (408, 429):
            raise Unavailable(f"{self.issuer} can't answer right now ({status})")
        return status, body

    def _json(self, send: Callable[[], requests.Response], refused: str | None) -> dict:
        """The issuer's JSON answer. With `refused`, OAuth's refusals (400, 401, 403: {"error":
        "invalid_client", ...}) are Unauthorized, with that message and the error code."""
        status, body = self._answer(send)
        if status in (400, 401, 403) and refused:
            raise Unauthorized(refused + shown_code(body))
        if status != 200 or not isinstance(body, dict):
            raise ServiceError(f"{self.issuer} answered {status} with something this client doesn't understand")
        return body


class ClientCredentials(_Issuer):
    """OAuth client credentials: the access token of `client_id`'s service account. The secret is read from the
    environment variable `secret_env` each time a token is asked for, never kept here (`env` is the process
    environment itself; the tests pass a mapping)."""

    def __init__(self, issuer: str, client_id: str, secret_env: str = "HYDROWF_CLIENT_SECRET", *,
                 session: requests.Session | None = None, timeout: float = 30,
                 env: typing.Mapping[str, str] = os.environ, clock: Callable[[], float] = time.monotonic):
        super().__init__(issuer, client_id, session=session, timeout=timeout, env=env, clock=clock)
        self.secret_env = secret_env

    def __repr__(self) -> str:
        return f"ClientCredentials({self.issuer!r}, {self.client_id!r}, secret_env={self.secret_env!r})"

    def _fetch(self) -> tuple[str, float]:
        if not self.env.get(self.secret_env):              # checked, not kept: no local holds the secret
            raise Unauthorized(f"no client secret: set {self.secret_env} for client {self.client_id}")
        url = self._endpoint("token_endpoint")
        answer = self._json(lambda: self.session.post(url, timeout=self.timeout, allow_redirects=False, data={
            "grant_type": "client_credentials", "client_id": self.client_id,
            "client_secret": self.env.get(self.secret_env, "")}),      # read in the call: no local keeps it
            f"{self.issuer} refused client {self.client_id}'s credentials")
        return self._access(answer)


class RefreshToken(_Issuer):
    """A refresh token exchanged for access tokens, nobody watching (scripts, CI): a person's offline token,
    read from the environment variable `token_env` each time it is used, never kept here. It never starts a
    login: refused or missing is Unauthorized (get a new one)."""

    def __init__(self, issuer: str, client_id: str, token_env: str = "HYDROWF_REFRESH_TOKEN", *,
                 session: requests.Session | None = None, timeout: float = 30,
                 env: typing.Mapping[str, str] = os.environ, clock: Callable[[], float] = time.monotonic):
        super().__init__(issuer, client_id, session=session, timeout=timeout, env=env, clock=clock)
        self.token_env = token_env

    def __repr__(self) -> str:
        return f"RefreshToken({self.issuer!r}, {self.client_id!r}, token_env={self.token_env!r})"

    def _refresh_token(self) -> str:
        return self.env.get(self.token_env, "")

    def _fetch(self) -> tuple[str, float]:
        self._require()
        return self._refreshed()

    def revoke(self) -> None:
        """Ends the offline token in `token_env` at the issuer: it, and every access token it gives from now on,
        stop working. (Delete it from wherever it was kept, too: a CI secret, a file.)"""
        with self._lock:
            self._require()
            self._token, self._until = None, 0.0
            self._revoke()

    def _require(self) -> None:
        if not self._refresh_token():                       # checked, not kept
            raise Unauthorized(f"no refresh token: set {self.token_env} to an offline token for {self.client_id}")


class DeviceLogin(_Issuer):
    """A person's login (RFC 8628), for notebooks and terminals: the first time a token is asked for, it shows
    (`show`, print by default) a URL and a code; the person opens the URL in any browser, on any device, logs
    in and checks the code, and it waits (`sleep`) until they have. Its refresh token then renews the access
    token, in memory; once the issuer refuses it (the login's session ended), the next token is a new login.
    For a script nobody watches, use RefreshToken: this one waits for a person. Other threads asking it for a
    token wait for the login too, so `show` must not ask it for one.

    `cache`: the refresh token is kept in a file only this user can read, in default_cache_dir() (True), in
    another directory (a path), or nowhere (False). A file this user mightn't trust (a link, not a regular
    file, another owner's, readable by others) is ignored with a warning, and so, silently, is one that
    isn't JSON or names another issuer or client: the person logs in again. Several kernels may share one:
    a login refused in one doesn't delete a newer one another kept. (On Windows the file is protected only
    by the profile folder's permissions: owners and modes aren't checked there.)"""

    def __init__(self, issuer: str, client_id: str, *, scope: str | None = None,
                 cache: bool | str | os.PathLike = True,
                 show: Callable[[str], object] = print, sleep: Callable[[float], object] = time.sleep,
                 session: requests.Session | None = None, timeout: float = 30,
                 clock: Callable[[], float] = time.monotonic):
        super().__init__(issuer, client_id, session=session, timeout=timeout, env={}, clock=clock)
        self.scope, self.show, self.sleep = scope, show, sleep
        self._refresh: str | None = None
        self._unsaved = False                               # a new refresh token, not yet on disk
        self._device_code: str | None = None               # only while a login is waited for
        folder = default_cache_dir() if cache is True else Path(cache) if cache else None
        name = hashlib.sha256(f"{self.issuer}\n{client_id}".encode()).hexdigest()[:32]
        self.cache_file: Path | None = folder / f"{name}.json" if folder else None

    def __repr__(self) -> str:
        return f"DeviceLogin({self.issuer!r}, {self.client_id!r})"

    def _refresh_token(self) -> str:
        return self._refresh or ""

    def _keep(self, refresh: object) -> None:
        if isinstance(refresh, str) and refresh and refresh != self._refresh:
            self._refresh, self._unsaved = refresh, True    # saved once the token is stored (_settled)

    def _settled(self) -> None:
        if self._unsaved:
            self._unsaved = False
            self._save()

    def _fetch(self) -> tuple[str, float]:
        if not self._refresh:
            self._refresh = self._cached()
        refused = set()                                     # fingerprints: no frame holds a refused token
        while self._refresh and fingerprint(self._refresh) not in refused:
            refused.add(fingerprint(self._refresh))
            try:
                return self._refreshed()
            except Unauthorized:                            # its session ended; another kernel may have
                self._refresh = None                        # kept a newer login since
                self._refresh = self._cached()
        if self._refresh:                                   # the file still holds a refused one
            self._refresh = None
            self._forget()
        return self._login()                                # outside the except: no refusal as its context

    def logout(self) -> None:
        """Ends this login: revoked at the issuer (RFC 7009), then forgotten here and on disk. It is forgotten
        even when the issuer can't be reached; the error then says so, and the session lives on there until
        it ends by itself (and so does a newer login another kernel kept, which is then not revoked either)."""
        with self._lock:
            try:
                revoked = fingerprint(self._refresh) if self._refresh else None
                if revoked:
                    self._revoke()
                self._refresh = self._cached()              # another kernel's newer login, if any
                if self._refresh and fingerprint(self._refresh) != revoked:
                    self._revoke()
            finally:
                self._refresh, self._token, self._until, self._unsaved = None, None, 0.0, False
                self._forget()

    def _cached(self) -> str | None:
        """The refresh token kept on disk; None without one, or when the file mightn't be this user's alone."""
        if self.cache_file is None:
            return None
        untrusted = f"hydrowf: ignored {self.cache_file}: it isn't a file only you can read"
        fd = link = None
        try:                                                # NONBLOCK: a FIFO planted there can't hang us
            fd = os.open(self.cache_file, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        except OSError as err:
            link = err.errno in (errno.ELOOP, errno.EMLINK)  # a link (O_NOFOLLOW; EMLINK: FreeBSD); else none yet
        if fd is None:
            if link:
                warnings.warn(untrusted)                    # outside the except: nothing chained
            return None
        info = os.fstat(fd)                                 # before fdopen: a directory there would raise
        # shortcut: on Windows (no getuid) owner and mode aren't checked; the profile folder's ACLs protect it
        mine = not hasattr(os, "getuid") or (info.st_uid == os.getuid() and not info.st_mode & 0o077)
        if not stat.S_ISREG(info.st_mode) or not mine:
            os.close(fd)
            warnings.warn(untrusted)
            return None
        with os.fdopen(fd, encoding="utf-8") as f:
            try:
                kept = json.load(f)
            except ValueError:
                return None
        if not isinstance(kept, dict) or (kept.get("issuer"), kept.get("client_id")) != (self.issuer, self.client_id):
            return None
        refresh = kept.get("refresh_token")
        return refresh if isinstance(refresh, str) and refresh else None

    def _save(self) -> None:
        """The refresh token on disk, replaced whole (a crash leaves the old file or the new, never half)."""
        if self.cache_file is None:
            return
        failed = None
        try:
            write_private(self.cache_file, json.dumps({"issuer": self.issuer, "client_id": self.client_id,
                                                       "refresh_token": self._refresh}), own_folder=True)
        except OSError as err:                              # write_private's frame holds the token: warned outside
            failed = err.strerror or str(err)
        if failed:
            warnings.warn(f"hydrowf: the login isn't kept in {self.cache_file.parent} ({failed}): "
                          "the next kernel logs in again")

    def _forget(self) -> None:
        if self.cache_file is None:
            return
        failed = None
        try:
            self.cache_file.unlink(missing_ok=True)
        except OSError as err:
            failed = type(err).__name__
        if failed:
            warnings.warn(f"hydrowf: couldn't delete {self.cache_file} ({failed})")

    def _login(self) -> tuple[str, float]:
        url = self._endpoint("device_authorization_endpoint")
        start = self._json(lambda: self.session.post(url, timeout=self.timeout, allow_redirects=False, data={
            "client_id": self.client_id, **({"scope": self.scope} if self.scope else {})}),
            f"{self.issuer} refused a device login for client {self.client_id}")
        self._device_code = start.pop("device_code", None)
        try:
            user_code, uri, full = start.get("user_code"), start.get("verification_uri"), \
                start.get("verification_uri_complete")
            if not all(isinstance(v, str) and v for v in (self._device_code, user_code, uri)):
                raise ServiceError(f"{self.issuer} answered the device login without its codes")
            shown = full if isinstance(full, str) and full else uri
            if not self._showable(shown, user_code):
                raise ServiceError(f"{self.issuer} answered the device login with a URL or code it won't show")
            self.show(f"To log in to {self.issuer}, open {shown} and check that it shows the code {user_code}")
            interval, window = start.get("interval", POLL), start.get("expires_in", LOGIN_WINDOW)
            answer = self._poll(min(max(interval, 1), MAX_POLL) if usable_lifetime(interval) else POLL,
                                self.clock() + (min(window, MAX_WINDOW) if usable_lifetime(window) else LOGIN_WINDOW))
        finally:
            self._device_code = None
        self._keep(answer.pop("refresh_token", None))
        return self._access(answer)

    def _showable(self, url: str, user_code: str) -> bool:
        """A URL and code fit to show a person: printable (no terminal escapes), the URL http(s), and https
        when the issuer is."""
        scheme = ("https://",) if self.issuer.startswith("https://") else ("https://", "http://")
        return url.startswith(scheme) and all(v.isprintable() and " " not in v and len(v) <= 2048
                                              for v in (url, user_code))

    def _poll(self, interval: float, deadline: float) -> dict:
        """The token answer once the person has logged in; Unauthorized if they refused or never did,
        Unavailable if the issuer stayed unreachable until the code expired."""
        url = self._endpoint("token_endpoint")
        unreachable = None
        while True:
            self.sleep(min(interval, max(0.0, deadline - self.clock())))
            if self.clock() >= deadline:
                if unreachable:
                    raise Unavailable(unreachable)
                raise Unauthorized(f"the login code for {self.issuer} expired before the login was finished")
            try:
                status, body = self._answer(lambda: self.session.post(url, timeout=self.timeout,
                                                                      allow_redirects=False,
                                                                      data={"grant_type": DEVICE_GRANT,
                                                                            "client_id": self.client_id,
                                                                            "device_code": self._device_code}))
            except Unavailable as err:                      # RFC 8628 3.5: back off, keep waiting for the person
                unreachable, interval = str(err), min(interval + 5, MAX_POLL)
                continue
            unreachable = None
            if status == 200:
                if isinstance(body, dict):
                    return body
                raise ServiceError(f"{self.issuer} answered 200 with something this client doesn't understand")
            code = body.get("error") if isinstance(body, dict) else None
            if code == "authorization_pending":
                continue
            if code == "slow_down":                         # RFC 8628 3.5: 5 s more, for this and every later poll
                interval = min(interval + 5, MAX_POLL)
                continue
            if code == "access_denied":
                raise Unauthorized(f"the login to {self.issuer} was denied")
            if code == "expired_token":
                raise Unauthorized(f"the login code for {self.issuer} expired before the login was finished")
            raise Unauthorized(f"{self.issuer} refused the device login{shown_code(body)}")   # never waits forever


def offline_token(issuer: str, client_id: str, path: str | os.PathLike, *,
                  show: Callable[[str], object] = print, sleep: Callable[[float], object] = time.sleep,
                  session: requests.Session | None = None, timeout: float = 30) -> Path:
    """A person's offline token, for a script or CI that nobody watches (RefreshToken): a device login that asks
    for offline access, whose token is written to `path` (created readable by this user only, replaced whole)
    and never shown. Returns the path. Keep it like a password: whoever has it acts as you until it is revoked
    (RefreshToken(...).revoke(), or Keycloak's account console) or ends (unused 30 days, or 90 days after this
    login, in hydrowf's realms). Unauthorized when the issuer grants no offline access (the ordinary login it
    gave instead is ended); ServiceError when it grants it but sends no token. Nothing is written then."""
    path = Path(path).expanduser()
    login = DeviceLogin(issuer, client_id, scope="offline_access", cache=False, show=show, sleep=sleep,
                        session=session, timeout=timeout)
    failed = None
    try:
        login()
        if "offline_access" not in login.granted:
            if login._refresh_token():
                with contextlib.suppress(ServiceError):     # the ordinary login it got instead: ended
                    login._revoke()
            raise Unauthorized(f"{login.issuer} granted client {client_id} no offline access: the client must offer "
                               "the offline_access scope, and the person allow it")
        if not login._refresh_token():
            raise ServiceError(f"{login.issuer} granted offline access but sent no refresh token")
        try:
            write_private(path, login._refresh_token() + "\n")
        except OSError as err:                              # write_private's frame holds the token: raised outside
            failed = err.strerror or str(err)
    finally:
        login._refresh = login._token = None                # nothing an error's frames reach keeps them
        login.close()
    if failed:
        raise OSError(f"the offline token couldn't be written to {path}: {failed}")
    return path


def write_private(path: Path, text: str, *, own_folder: bool = False) -> None:
    """`text` in `path`, readable by this user only: written to a temp file created 0600 beside it (never
    through a link), then swapped in whole. `own_folder`: the folder must be this user's, and is closed to
    others (0700) if it isn't (hydrowf's own folders; never a folder the caller named, like their home).
    OSError when it can't be written."""
    folder = path.parent
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if own_folder:
        info = os.lstat(folder)
        if not stat.S_ISDIR(info.st_mode) or (hasattr(os, "getuid") and info.st_uid != os.getuid()):
            raise PermissionError("not your folder")
        if hasattr(os, "getuid") and info.st_mode & 0o077:
            os.chmod(folder, 0o700)                         # ours but open to others: closed
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=f".{path.name}-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)


def fingerprint(token: str) -> str:
    """A token's sha256, to compare tokens without keeping them."""
    return hashlib.sha256(token.encode()).hexdigest()


def default_cache_dir(env: typing.Mapping[str, str] = os.environ) -> Path:
    """Where DeviceLogin keeps logins: $XDG_CACHE_HOME/hydrowf/logins, or ~/.cache/hydrowf/logins (an
    XDG_CACHE_HOME that isn't an absolute path is ignored, as the XDG spec says)."""
    base = env.get("XDG_CACHE_HOME", "")
    return (Path(base) if os.path.isabs(base) else Path.home() / ".cache") / "hydrowf" / "logins"


def shown_code(body: object) -> str:
    """An OAuth error answer's code, to show: " (invalid_client)"; nothing when it isn't one of RFC 6749's."""
    code = body.get("error") if isinstance(body, dict) else None
    return f" ({code})" if isinstance(code, str) and ERROR_CODE.fullmatch(code) else ""


def usable_lifetime(lifetime) -> bool:
    """A finite positive number of seconds: NaN or Infinity would keep a token forever."""
    return not isinstance(lifetime, bool) and isinstance(lifetime, (int, float)) and math.isfinite(lifetime) \
        and lifetime > 0
