"""What the SDK's service clients share: requests with the user's bearer token, and what each failure means.

No web framework: a notebook, a script or a portal (the studio) uses them alike. The token is a callable
asked before every request; it raises Unauthorized itself when the login can't be refreshed.

Every failure is a ServiceError, and its class says what the caller should do:
- Unauthorized: the user logs in again.
- Refused: the service said no (bad input, not theirs, unknown, already exists); asking again won't change it.
- Unavailable: the request didn't get a usable answer and changed nothing; ask again later (a 429 says why
  when the service does: /ogc's limit on running jobs).
- OutcomeUnknown: a POST or DELETE may or may not have done its work (started a job, published an entry,
  dismissed a job); check first.
- ServiceError itself: an answer this client doesn't understand.
No message ever holds the token, and no frame an error keeps shows it (what a debug page or an error tracker
renders: each local's repr): no local holds it when an error is raised here, and errors are raised outside
`except`, so requests' frames, which hold the header, aren't chained to them. A token callable you pass in
mustn't show the token in its own repr. Errors this module doesn't raise (a passed-in session's own, an
interrupt) pass through as they are.

One client per thread: it keeps a requests.Session, which isn't meant to be shared across threads.
Redirects are never followed: a 3xx is an answer this client doesn't understand.
"""
import json
from typing import Callable
from urllib.parse import quote

import requests
from urllib3.exceptions import MaxRetryError, NewConnectionError, SSLError as TLSError

CHANGES = ("POST", "DELETE", "PATCH")         # requests that may have done their work when the answer is lost

TRANSIENT = (408, 429)                       # request timeout, too many requests: nothing was done


class ServiceError(Exception):
    """Something a service refused or couldn't answer; `str()` is a message a user can read."""


class Unauthorized(ServiceError):
    """401, or a token that can't be sent: the user has to log in again."""


class Refused(ServiceError):
    """The service answered no (400 bad input, 403 not allowed, 404 unknown, 409 exists or not paused, 413 storage full,
    422 invalid)."""

    def __init__(self, status: int, reason: str):
        super().__init__(reason)
        self.status = status


class Unavailable(ServiceError):
    """No usable answer, and nothing changed (not reached, 408, 429, or a 5xx on a read): ask again later."""


class OutcomeUnknown(ServiceError):
    """A POST or DELETE that may have done its work (a timeout or 5xx after it was sent): check first."""


class ServiceClient:
    name = "the service"                     # how messages name it
    params: dict = {}                        # query parameters every request carries

    def __init__(self, base_url: str, token: Callable[[], str], session: requests.Session | None = None,
                 timeout: float = 30):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.own_session = session is None             # close() leaves a caller's session alone
        self.session = session or requests.Session()
        self.timeout = timeout

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self) -> None:
        if self.own_session:
            self.session.close()

    def _request(self, method: str, path: str, headers: dict | None = None, params: dict | None = None,
                 redirect: bool = False, **kwargs) -> dict | list | str | None:
        """The answer's JSON, or None for a 204 (done, no body); with `redirect`, the http(s) address a 302 or 307
        sends the caller to (a presigned download), which is never followed here."""
        if "json" in kwargs:      # encoded before the token is read: a body that can't be has no token in its frames
            try:
                kwargs["data"] = json.dumps(kwargs.pop("json"), allow_nan=False).encode()
            except (TypeError, ValueError) as err:
                raise Refused(400, f"the request can't be sent as JSON: {err}") from None
            headers = {"Content-Type": "application/json", **(headers or {})}
        authorization = f"Bearer {usable(self.token())}"   # read before the try: the token's own errors are its own
        failed = None
        try:
            response = self.session.request(
                method, self.base_url + path, params={**self.params, **(params or {})},
                headers={"Authorization": authorization, "Accept": "application/json", **(headers or {})},
                timeout=self.timeout, allow_redirects=False, **kwargs)
        except requests.RequestException as err:      # its request holds the token: kept only by name
            failed = (type(err).__name__, never_sent(err))
        finally:
            del authorization                         # no error raised below finds it in this frame
        if failed:          # raised outside the except: no __context__, so requests' frames are let go
            name, unsent = failed
            if method in CHANGES and not unsent:
                raise OutcomeUnknown(f"{self.name} didn't answer in time: it may have done it anyway; check first")
            raise Unavailable(f"{self.name} can't be reached ({name})")
        status = response.status_code
        if status == 401:
            raise Unauthorized("your login has expired: log in again")
        if status >= 500 and method in CHANGES:
            raise OutcomeUnknown(f"{self.name} failed ({status}): it may have done it anyway; check first")
        said = reason(response, self.name, default="") if status == 429 else ""
        if said:
            raise Unavailable(f"{self.name} can't take it right now: {said}")
        if status >= 500 or status in TRANSIENT:
            raise Unavailable(f"{self.name} can't answer right now ({status})")
        if status >= 400:
            raise Refused(status, reason(response, self.name))
        if redirect and status in (302, 307):
            location = response.headers.get("Location", "")
            if location.startswith(("https://", "http://")):
                return location
            raise ServiceError(f"{self.name} answered {status} without an http(s) address to go to")
        if redirect:
            raise ServiceError(f"{self.name} answered {status} where a redirect to a download was expected")
        if status >= 300:
            raise ServiceError(f"{self.name} answered {status}, a redirect: check its URL setting")
        if status == 204:                             # done, nothing to say: a withdrawal
            return None
        try:
            body = response.json()
        except ValueError:
            raise ServiceError(f"{self.name} answered {status} with something that isn't JSON") from None
        if not isinstance(body, (dict, list)):
            raise ServiceError(f"{self.name} answered {status} with an unexpected body")
        return body

    def _dict(self, method: str, path: str, **kwargs) -> dict:
        body = self._request(method, path, **kwargs)
        if not isinstance(body, dict):
            raise ServiceError(f"{self.name} answered with a list where an object was expected")
        return body

    def _list(self, method: str, path: str, **kwargs) -> list:
        body = self._request(method, path, **kwargs)
        if not isinstance(body, list):
            raise ServiceError(f"{self.name} answered with an object where a list was expected")
        return body


def usable(token: str) -> str:
    """The token, if it can go in a header: whitespace or control characters make requests fail with the
    whole header in its message, and a non-ASCII one fails to encode (latin-1) outside requests' errors."""
    if not isinstance(token, str) or not token or not token.isascii() or not token.isprintable() \
            or any(c.isspace() for c in token):
        del token                                     # the error's frames mustn't show it
        raise Unauthorized("your login token can't be used: log in again")
    return token


def never_sent(err: requests.RequestException) -> bool:
    """Whether the request failed before reaching the service (no connection made), so it changed nothing."""
    if isinstance(err, requests.ConnectTimeout):
        return True
    cause = err.args[0] if err.args else None
    if isinstance(err, requests.exceptions.SSLError):     # the handshake failed: urllib3 wraps it at connect time;
        return isinstance(cause, MaxRetryError) and isinstance(cause.reason, TLSError)   # a read's is raw
    return isinstance(err, requests.ConnectionError) and isinstance(getattr(cause, "reason", None), NewConnectionError)


def key_path(value: str) -> str:
    """A key below an entry's location, escaped part by part ("/" kept): refused when a part is empty, "." or "..",
    which a URL would resolve away."""
    if not isinstance(value, str) or any(p in ("", ".", "..") for p in value.split("/")):
        raise Refused(400, f"{value!r} is not a file's path")
    return "/".join(quote(p, safe="") for p in value.split("/"))


def part(value: str) -> str:
    """A path part, escaped: ids come from the caller (a browser, through the studio). `@` stays (process ids
    are <id>@<version>).
    "", "." and ".." are refused: escaping keeps them, and the URL would then name another route."""
    if not isinstance(value, str) or value in ("", ".", ".."):
        raise Refused(400, f"{value!r} is not an id")
    return quote(value, safe="@")


def reason(response: requests.Response, name: str, default: str | None = None) -> str:
    """The reason in an error body: pygeoapi's {"description"}, hydrowf-ogc's {"error"} (and its "problems",
    a list of texts: a draft that can't run), or FastAPI's {"detail"} (a text, or a list of {"loc", "msg"}
    problems, as the registry sends an entry's). Without one, `default` ("<name> answered <status>")."""
    fallback = f"{name} answered {response.status_code}" if default is None else default
    try:
        body = response.json()
        if isinstance(body, dict) and isinstance(body.get("detail"), list):
            return "; ".join(problem_text(p) for p in body["detail"]) or fallback
        said = str(body.get("description") or body.get("detail") or body["error"])
        problems = body.get("problems")
        if isinstance(problems, list) and problems:
            said += ": " + "; ".join(str(p) for p in problems)
        return said
    except (ValueError, KeyError, TypeError, AttributeError):
        return fallback


def problem_text(problem) -> str:
    if not isinstance(problem, dict):
        return str(problem)
    where = ".".join(str(part) for part in problem.get("loc") or [] if part != "body")
    return f"{where}: {problem.get('msg')}" if where else str(problem.get("msg"))
