"""How the SDK gets the bearer token it sends: an Auth is any callable that returns one, asked before every
request (service.ServiceClient's `token`).

- Token: a token you already have (a string), or a callable that gives one (a JupyterHub's, a portal's).
- ClientCredentials: a service account's (CI, a service): its client id and a secret read from the environment.

No token or secret is ever in a message, a repr or an exception's context, and no frame an error keeps shows it.
Failures are service.py's errors: Unauthorized (log in again, or fix the credentials), Unavailable (the
issuer can't be reached; ask again later).
"""
from __future__ import annotations

import math
import os
import re
import threading
import time
import typing
from collections.abc import Callable

import requests

from .service import ServiceError, Unauthorized, Unavailable

Auth = Callable[[], str]
MARGIN = 30                      # seconds: a token this close to expiring is renewed first
ERROR_CODE = re.compile(r"[a-z_]{1,64}")    # RFC 6749's error codes: anything else isn't shown


class Token:
    """A token as it is: a string, or a callable asked each time."""

    def __init__(self, value: str | Callable[[], str]):
        self._value = value

    def __call__(self) -> str:
        return self._value() if callable(self._value) else self._value

    def __repr__(self) -> str:
        return "Token(***)"


class ClientCredentials:
    """OAuth client credentials: the access token of `client_id`'s service account, kept until MARGIN s before
    it expires. The secret is read from the environment variable `secret_env` each time a token is asked for,
    never kept here (`env` is the process environment itself; the tests pass a mapping). Several clients, on
    several threads, may share one."""

    def __init__(self, issuer: str, client_id: str, secret_env: str = "HYDROWF_CLIENT_SECRET", *,
                 session: requests.Session | None = None, timeout: float = 30,
                 env: typing.Mapping[str, str] = os.environ, clock: Callable[[], float] = time.monotonic):
        if not isinstance(issuer, str) or not issuer.startswith(("https://", "http://")):
            raise ValueError(f"issuer {issuer!r} is not an http(s) URL")
        self.issuer, self.client_id, self.secret_env = issuer.rstrip("/"), client_id, secret_env
        self.own_session = session is None
        self.session, self.timeout, self.env, self.clock = session or requests.Session(), timeout, env, clock
        self._endpoint: str | None = None
        self._token: str | None = None
        self._until = 0.0
        self._lock = threading.Lock()

    def __repr__(self) -> str:
        return f"ClientCredentials({self.issuer!r}, {self.client_id!r}, secret_env={self.secret_env!r})"

    def close(self) -> None:
        if self.own_session:
            self.session.close()

    def __call__(self) -> str:
        with self._lock:
            if self._token is None or self.clock() >= self._until - MARGIN:
                self._token, lifetime = self._fetch()
                self._until = self.clock() + lifetime
            return self._token

    def _fetch(self) -> tuple[str, float]:
        if not self.env.get(self.secret_env):              # checked, not kept: no local holds the secret
            raise Unauthorized(f"no client secret: set {self.secret_env} for client {self.client_id}")
        answer = self._token_request()
        token, lifetime = answer.pop("access_token", None), answer.get("expires_in", 60)
        del answer
        if not isinstance(token, str) or not token:
            raise ServiceError(f"{self.issuer} answered without an access token")
        if not usable_lifetime(lifetime):
            del token                                       # this error's frames mustn't keep it
            raise ServiceError(f"{self.issuer} answered with a token that has no usable lifetime")
        return token, float(lifetime)

    def _token_endpoint(self) -> str:
        if self._endpoint is None:
            doc = self._get(f"{self.issuer}/.well-known/openid-configuration")
            endpoint = doc.get("token_endpoint")
            if str(doc.get("issuer", "")).rstrip("/") != self.issuer:
                raise ServiceError(f"{self.issuer}'s discovery document names another issuer")
            if not isinstance(endpoint, str) or not endpoint.startswith(("https://", "http://")):
                raise ServiceError(f"{self.issuer}'s discovery document has no token endpoint")
            if self.issuer.startswith("https://") and not endpoint.startswith("https://"):
                raise ServiceError(f"{self.issuer}'s token endpoint isn't https: the secret would go in clear")
            self._endpoint = endpoint
        return self._endpoint

    def _get(self, url: str) -> dict:
        return self._json(lambda: self.session.get(url, timeout=self.timeout, allow_redirects=False), False)

    def _token_request(self) -> dict:
        url = self._token_endpoint()
        return self._json(lambda: self.session.post(url, timeout=self.timeout, allow_redirects=False, data={
            "grant_type": "client_credentials", "client_id": self.client_id,
            "client_secret": self.env.get(self.secret_env, "")}), True)     # read in the call: no local keeps it

    def _json(self, send: Callable[[], requests.Response], credentials: bool) -> dict:
        """The issuer's JSON answer. Asking for a token changes nothing, so any failure to answer is Unavailable."""
        failed = None
        try:
            response = send()
        except requests.RequestException as err:      # its request holds the form: raised outside, no context
            failed = type(err).__name__
        if failed:
            raise Unavailable(f"{self.issuer} can't be reached ({failed})")
        status = response.status_code
        if status >= 500 or status in (408, 429):
            raise Unavailable(f"{self.issuer} can't answer right now ({status})")
        try:
            body = response.json()
        except ValueError:
            body = None
        if status in (400, 401, 403) and credentials:     # OAuth's refusals: {"error": "invalid_client", ...}
            code = body.get("error") if isinstance(body, dict) else None
            shown = f" ({code})" if isinstance(code, str) and ERROR_CODE.fullmatch(code) else ""
            raise Unauthorized(f"{self.issuer} refused client {self.client_id}'s credentials{shown}")
        if status != 200 or not isinstance(body, dict):
            raise ServiceError(f"{self.issuer} answered {status} with something this client doesn't understand")
        return body


def usable_lifetime(lifetime) -> bool:
    """A finite positive number of seconds: NaN or Infinity would keep a token forever."""
    return not isinstance(lifetime, bool) and isinstance(lifetime, (int, float)) and math.isfinite(lifetime) \
        and lifetime > 0
