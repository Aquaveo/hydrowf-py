"""Read a public container image's config without pulling it: what the studio uses to add a tool from an image
(hydrowf-studio docs/design/library.md §6.3, §6.4).

read(ref) answers (the image pinned to its linux/amd64 manifest's digest, the image config's "config" object:
Labels, Entrypoint, Cmd, WorkingDir...). It speaks the OCI distribution API with an anonymous pull token, the way
Docker Hub and ghcr.io serve public images. Nothing is pulled or run; only JSON is read.

The host comes from whoever typed the reference (and the token realm and redirects that host names), so every
hop is guarded: https only; the hostname's addresses must all be global, and the connection goes to an address
that was checked (a second DNS answer can't point it elsewhere), with TLS checked against the hostname; each
answer is at most 4 MB; each GET, redirects included, is cut off 20 s after it starts (a watchdog shuts its
socket down, whatever it is waiting for); at most 5 redirects; the token is never sent to another host.
`dev_registry` ("host:port") exempts exactly one registry from https and the address check: a local registry in
development. The SDK reads no settings itself; the caller passes it.

Failures are the service errors: Refused (private or unknown image, no linux/amd64, too big, a digest that doesn't
match, a guarded address) or Unavailable (not reached, timed out, rate limited, a 5xx).
"""
import hashlib
import ipaddress
import json
import re
import http.client
import socket
import ssl
import threading
import time
from urllib.parse import urlencode, urljoin, urlsplit

import requests

from hydrowf.service import Refused, Unavailable

DOCKER_HUB = "registry-1.docker.io"
MANIFESTS = ", ".join([
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.docker.distribution.manifest.v2+json",
])
MAX_BYTES = 4 * 1024 * 1024
TIMEOUT = 20
MAX_REDIRECTS = 5
PLATFORM = {"os": "linux", "architecture": "amd64"}   # what the cluster runs
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
HOST = re.compile(r"(?:[A-Za-z0-9-]+\.)*[A-Za-z0-9-]+(?::\d{1,5})?", re.ASCII)   # shortcut: no IPv6 literal hosts
PART = r"[a-z0-9]+(?:(?:\.|_|__|-+)[a-z0-9]+)*"                                  # the OCI name grammar
REPO = re.compile(rf"{PART}(?:/{PART})*", re.ASCII)
TAG = re.compile(r"\w[\w.-]{0,127}", re.ASCII)
DOCKER_HUB_NAMES = ("docker.io", "index.docker.io", DOCKER_HUB)
CONNECT_WAIT = 10                 # the longest one address may take to connect, so the next one gets a turn


def read(ref: str, dev_registry: str | None = None) -> tuple[str, dict]:
    """(`<name>@sha256:<digest>` of ref's linux/amd64 image, its config's "config" object)."""
    name, host, repo, reference = parse(ref)
    base = f"{'http' if host == dev_registry else 'https'}://{host}/v2/{repo}"
    reader = _Reader(repo, dev_registry)
    body, manifest = _manifest(reader, base, reference, ref)
    if "manifests" in manifest:                     # an index: one manifest per platform
        entries = manifest["manifests"] if isinstance(manifest["manifests"], list) else []
        picked = [m.get("digest") for m in entries if isinstance(m, dict) and isinstance(m.get("platform"), dict)
                  and {k: m["platform"].get(k) for k in PLATFORM} == PLATFORM]
        if not picked:
            raise Refused(400, f"{ref} has no linux/amd64 image: the cluster can't run it")
        if not isinstance(picked[0], str) or not DIGEST.fullmatch(picked[0]):
            raise Refused(400, f"{ref}: the index names its linux/amd64 image by something that isn't a digest")
        body, manifest = _manifest(reader, base, picked[0], ref)
    config_ref = manifest.get("config")
    config_digest = config_ref.get("digest") if isinstance(config_ref, dict) else None
    if not isinstance(config_digest, str) or not DIGEST.fullmatch(config_digest):
        raise Refused(400, f"{ref}: the manifest names no image config")
    blob = reader.get(f"{base}/blobs/{config_digest}", {})
    if _digest(blob) != config_digest:
        raise Refused(400, f"{ref}: the registry sent an image config that isn't {config_digest}")
    config = _json(blob, "image config")
    built = {k: config.get(k) for k in PLATFORM}
    if built != PLATFORM:
        raise Refused(400, f"{ref} is built for {built['os']}/{built['architecture']}: the cluster runs linux/amd64")
    inner = config.get("config")
    return f"{name}@{_digest(body)}", inner if isinstance(inner, dict) else {}


def parse(ref: str) -> tuple[str, str, str, str]:
    """(the name as typed, without tag or digest; registry host; repository; tag or digest)."""
    name, at, digest = ref.strip().partition("@")
    if at and not DIGEST.fullmatch(digest):
        raise Refused(400, f"{ref!r} isn't an image reference: a digest is sha256:<64 hex>")
    tag = ""
    if ":" in name.rsplit("/", 1)[-1]:
        name, tag = name.rsplit(":", 1)
    first, _, rest = name.partition("/")
    named = rest and ("." in first or ":" in first or first == "localhost")     # a first part that names a host
    host, repo = (first, rest) if named else (DOCKER_HUB, name)
    if host in DOCKER_HUB_NAMES:
        host = DOCKER_HUB
        repo = repo if "/" in repo else f"library/{repo}"
    reference = digest or tag or "latest"
    port = host.rpartition(":")[2] if ":" in host else "1"
    good_tag = digest or TAG.fullmatch(tag or "latest")
    if not (HOST.fullmatch(host) and 0 < int(port) < 65536 and REPO.fullmatch(repo) and good_tag):
        raise Refused(400, f"{ref!r} isn't an image reference")
    return name, host, repo, reference


def public(address: str) -> bool:
    """Whether an address may be reached from the portal: global, not multicast (IPv4-mapped IPv6 as its IPv4)."""
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _manifest(reader, base: str, reference: str, ref: str) -> tuple[bytes, dict]:
    """A manifest or index by tag or digest: (its bytes, its JSON); one asked for by digest must hash to it."""
    body = reader.get(f"{base}/manifests/{reference}", {"Accept": MANIFESTS})
    if DIGEST.fullmatch(reference) and _digest(body) != reference:
        raise Refused(400, f"{ref}: the registry sent a manifest that isn't {reference}")
    return body, _json(body, "manifest")


class _Reader:
    """GETs from one repository, keeping its pull token."""

    def __init__(self, repo: str, dev_registry: str | None):
        self.repo = repo
        self.dev_registry = dev_registry
        self.token = None

    def get(self, url: str, headers: dict) -> bytes:
        auth = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        status, answer, body = self._fetch(url, {**headers, **auth})
        if status == 401 and not self.token and "bearer" in answer.get("www-authenticate", "").lower():
            self.token = self._pull_token(answer["www-authenticate"])
            status, answer, body = self._fetch(url, {**headers, "Authorization": f"Bearer {self.token}"})
        if status == 200:
            return body
        if status in (401, 403, 404):
            raise Refused(status, "the image is private or doesn't exist")
        if status == 429:
            raise Unavailable("the image registry is rate limiting requests: try again later")
        if status >= 500:
            raise Unavailable(f"the image registry can't answer right now ({status})")
        raise Refused(status, f"the image registry refused the request ({status})")

    def _pull_token(self, challenge: str) -> str:
        params = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
        realm = params.pop("realm", "")
        params.setdefault("scope", f"repository:{self.repo}:pull")
        status, _, body = self._fetch(f"{realm}{'&' if '?' in realm else '?'}{urlencode(params)}", {})
        if status == 429 or status >= 500:
            raise Unavailable(f"the image registry's token service can't answer right now ({status})")
        answer = _json(body, "token answer") if status == 200 else {}
        token = answer.get("token") or answer.get("access_token")
        if not isinstance(token, str) or not token:
            raise Refused(401, "the image is private or doesn't exist")
        return token

    def _fetch(self, url: str, headers: dict) -> tuple[int, dict, bytes]:
        """One guarded GET, following redirects: (status, lower-cased headers, body). A watchdog shuts its sockets
        down TIMEOUT after it starts, whatever they are doing (connecting, TLS, headers, body)."""
        deadline = time.monotonic() + TIMEOUT
        live = []
        fired = threading.Event()

        def cut() -> None:
            fired.set()                     # first: a socket added after this sees it (_connect), one before is shut
            for sock in list(live):
                _shut(sock)

        watchdog = threading.Timer(TIMEOUT, cut)
        watchdog.daemon = True
        watchdog.start()
        try:
            for _ in range(MAX_REDIRECTS + 1):
                try:
                    parts = urlsplit(url)
                except ValueError:          # a realm the registry named that isn't a URL
                    raise Refused(400, "the image registry sent an address that can't be used") from None
                conn = self._connect(parts, deadline, live, fired)
                try:
                    path = parts.path + (f"?{parts.query}" if parts.query else "")
                    conn.request("GET", path or "/", headers=headers)
                    response = conn.getresponse()
                    location = response.getheader("Location")
                    if response.status in (301, 302, 303, 307, 308) and location:
                        target = urljoin(url, location)
                        if urlsplit(target).netloc != parts.netloc:  # a CDN: the token stays with the registry
                            headers = {k: v for k, v in headers.items() if k != "Authorization"}
                        url = target
                        continue
                    body = bytearray()
                    while len(body) <= MAX_BYTES and (chunk := response.read1(65536)):
                        body += chunk
                    if time.monotonic() >= deadline:     # the watchdog's shutdown can read as a clean end
                        raise Unavailable(f"{parts.hostname} took longer than {TIMEOUT} s to answer")
                    if response.length and len(body) <= MAX_BYTES:   # the peer closed before its Content-Length
                        raise Unavailable(f"{parts.hostname} stopped before the end of its answer")
                except http.client.InvalidURL:     # a Location http.client won't send (a space, a control character)
                    raise Refused(400, f"{parts.hostname} sent an address that can't be used") from None
                except (OSError, http.client.HTTPException) as err:
                    if time.monotonic() >= deadline:
                        raise Unavailable(f"{parts.hostname} took longer than {TIMEOUT} s to answer") from None
                    raise Unavailable(f"{parts.hostname} didn't answer ({type(err).__name__})") from None
                except ValueError:          # a registry's Location or token that isn't a URL or a header value
                    raise Refused(400, f"{parts.hostname} sent an address or token that can't be used") from None
                finally:
                    conn.close()
                if len(body) > MAX_BYTES:
                    raise Refused(413, f"{parts.hostname} sent more than {MAX_BYTES // 2**20} MB")
                return response.status, {k.lower(): v for k, v in response.getheaders()}, bytes(body)
            raise Refused(400, f"more than {MAX_REDIRECTS} redirects")
        finally:
            watchdog.cancel()
            watchdog.join()                 # a cut already running finishes before its sockets are closed
            for sock in live:
                sock.close()

    def _connect(self, parts, deadline: float, live: list, fired: threading.Event) -> http.client.HTTPConnection:
        """A connection to the first of the host's checked addresses that takes it (TLS checked against the
        hostname), its socket added to `live` for the watchdog."""
        exempt = parts.netloc == self.dev_registry
        if parts.scheme != "https" and not (exempt and parts.scheme == "http"):
            raise Refused(400, f"{parts.scheme}://{parts.netloc} isn't https: refused")
        try:
            host, port = parts.hostname or "", parts.port or (443 if parts.scheme == "https" else 80)
        except ValueError:
            raise Refused(400, f"{parts.netloc} has no usable port") from None
        try:   # shortcut: no deadline of its own here, the system resolver's timeouts bound it
            found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except (socket.gaierror, UnicodeError):
            raise Unavailable(f"{host} can't be found") from None
        addresses = list(dict.fromkeys(a[4][0] for a in found))      # the resolver's order (RFC 6724), once each
        if not exempt and not all(public(a) for a in addresses):
            raise Refused(400, f"{host} is a private or reserved address: refused")
        try:
            context = ssl.create_default_context(cafile=requests.certs.where()) if parts.scheme == "https" else None
        except OSError as err:
            raise Unavailable(f"the portal can't check TLS certificates ({type(err).__name__})") from None
        for address in addresses:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            try:
                sock = socket.create_connection((address, port), timeout=min(CONNECT_WAIT, left))
            except OSError:
                continue                    # this address doesn't take connections: try the next
            try:
                live.append(sock.dup())     # the watchdog's handle: TLS detaches `sock`, a duplicate stays usable
            except OSError as err:
                sock.close()
                raise Unavailable(f"the portal can't open another connection ({type(err).__name__})") from None
            left = deadline - time.monotonic()
            if fired.is_set() or left <= 0:  # the watchdog went through `live` before this socket was in it
                sock.close()
                raise Unavailable(f"{host} took longer than {TIMEOUT} s to answer")
            sock.settimeout(left)
            conn = (http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection)(
                host, port, timeout=left)
            if context:                     # the connection is to the checked address; TLS checks the hostname
                try:
                    sock = context.wrap_socket(sock, server_hostname=host)
                except OSError as err:
                    sock.close()
                    if time.monotonic() >= deadline:
                        raise Unavailable(f"{host} took longer than {TIMEOUT} s to answer") from None
                    raise Unavailable(f"{host}'s TLS failed ({type(err).__name__})") from None
            conn.sock = sock                # http.client uses it as it is: no second lookup or connect
            return conn
        raise Unavailable(f"{host} can't be reached")


def _shut(sock: socket.socket) -> None:
    """End whatever the socket is waiting for (shutdown, unlike close, is safe from another thread)."""
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass                                # already closed


def _json(body: bytes, what: str) -> dict:
    try:
        value = json.loads(body)
    except ValueError:
        value = None
    if not isinstance(value, dict):
        raise Refused(400, f"the image registry sent a {what} that isn't a JSON object")
    return value
