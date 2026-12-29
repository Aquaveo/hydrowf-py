"""hydrowf.images against a fake OCI registry over real HTTP on 127.0.0.1 (let in as the dev registry), and the
guard's refusals without that exemption."""
import hashlib
import json
import socket
import ssl
import threading
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from fake_http import serving
from hydrowf import images
from hydrowf.images import parse, public, read
from hydrowf.service import Refused, Unavailable

INDEX = "application/vnd.oci.image.index.v1+json"
MANIFEST = "application/vnd.oci.image.manifest.v1+json"
PLATFORM_AMD = {"os": "linux", "architecture": "amd64"}


def digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def image(labels=None, arch="amd64"):
    """(manifest bytes, config bytes) of a one-platform image."""
    config = json.dumps({"os": "linux", "architecture": arch,
                         "config": {"Labels": labels, "Entrypoint": ["/run"], "WorkingDir": "/work"}}).encode()
    manifest = json.dumps({"mediaType": MANIFEST, "config": {"digest": digest(config)}, "layers": []}).encode()
    return manifest, config


def registry(manifests: dict, blobs: dict, extra=None):
    """A handler serving /v2/tools/clip: manifests by tag or digest (bytes, media type), blobs by digest."""
    def handle(method, path, headers, body):
        if extra:
            answer = extra(path, headers)
            if answer:
                return answer
        kind, _, ref = path.removeprefix("/v2/tools/clip/").partition("/")
        if kind == "manifests" and ref in manifests:
            data, media = manifests[ref]
            return 200, data.decode(), media
        if kind == "blobs" and ref in blobs:
            return 200, blobs[ref].decode(), "application/octet-stream"
        return 404, {"errors": [{"code": "MANIFEST_UNKNOWN"}]}
    return handle


def one_image(labels=None, arch="amd64"):
    manifest, config = image(labels, arch)
    return manifest, registry({"1.0": (manifest, MANIFEST), digest(manifest): (manifest, MANIFEST)},
                              {digest(config): config})


def test_a_tag_on_one_manifest_is_pinned_to_its_digest_and_gives_the_config():
    manifest, handle = one_image({"org.hydrowf.tool": '{"command": ["/run"]}'})
    with serving(handle) as url:
        host = urlsplit(url).netloc
        pinned, config = read(f"{host}/tools/clip:1.0", dev_registry=host)
    assert pinned == f"{host}/tools/clip@{digest(manifest)}"
    assert config == {"Labels": {"org.hydrowf.tool": '{"command": ["/run"]}'}, "Entrypoint": ["/run"],
                      "WorkingDir": "/work"}


def test_an_index_is_pinned_to_its_linux_amd64_image():
    arm, arm_config = image(arch="arm64")
    amd, amd_config = image({"a": "b"})
    index = json.dumps({"mediaType": INDEX, "manifests": [
        {"digest": digest(arm), "platform": {"os": "linux", "architecture": "arm64"}},
        {"digest": digest(amd), "platform": {"os": "linux", "architecture": "amd64"}}]}).encode()
    handle = registry({"1.0": (index, INDEX), digest(arm): (arm, MANIFEST), digest(amd): (amd, MANIFEST)},
                      {digest(arm_config): arm_config, digest(amd_config): amd_config})
    with serving(handle) as url:
        host = urlsplit(url).netloc
        pinned, config = read(f"{host}/tools/clip:1.0", dev_registry=host)
    assert pinned == f"{host}/tools/clip@{digest(amd)}"
    assert config["Labels"] == {"a": "b"}


def test_an_index_without_linux_amd64_is_refused():
    arm, _ = image(arch="arm64")
    platform = {"os": "linux", "architecture": "arm64"}
    index = json.dumps({"manifests": [{"digest": digest(arm), "platform": platform}]}).encode()
    with serving(registry({"1.0": (index, INDEX)}, {})) as url:
        host = urlsplit(url).netloc
        with pytest.raises(Refused, match="no linux/amd64"):
            read(f"{host}/tools/clip:1.0", dev_registry=host)


def test_an_image_built_for_another_platform_is_refused():
    _, handle = one_image(arch="arm64")
    with serving(handle) as url:
        host = urlsplit(url).netloc
        with pytest.raises(Refused, match="built for linux/arm64"):
            read(f"{host}/tools/clip:1.0", dev_registry=host)


def test_a_401_gets_an_anonymous_pull_token_and_asks_again_with_it():
    manifest, plain = one_image()
    asked = []

    def handle(method, path, headers, body):
        if path.startswith("/token"):
            asked.append(parse_qs(urlsplit(path).query))
            return 200, {"token": "t0k"}
        if headers.get("Authorization") != "Bearer t0k":
            challenge = (f'Bearer realm="http://{headers["Host"]}/token",service="reg",'
                         'scope="repository:tools/clip:pull"')
            return 401, "{}", "application/json", {"WWW-Authenticate": challenge}
        return plain(method, path, headers, body)

    with serving(handle) as url:
        host = urlsplit(url).netloc
        pinned, _ = read(f"{host}/tools/clip:1.0", dev_registry=host)
    assert pinned.endswith(digest(manifest))
    assert asked == [{"service": ["reg"], "scope": ["repository:tools/clip:pull"]}]   # one token, reused


def test_a_private_image_401s_even_with_a_token():
    def handle(method, path, headers, body):
        if path.startswith("/token"):
            return 200, {"token": "t0k"}
        return 401, "{}", "application/json", {"WWW-Authenticate": f'Bearer realm="http://{headers["Host"]}/token"'}

    with serving(handle) as url:
        host = urlsplit(url).netloc
        with pytest.raises(Refused, match="private or doesn't exist") as err:
            read(f"{host}/tools/clip:1.0", dev_registry=host)
    assert err.value.status == 401


def test_a_local_registry_is_refused_without_the_dev_exemption():
    _, handle = one_image()
    with serving(handle) as url:
        with pytest.raises(Refused, match="127.0.0.1 is a private or reserved address"):
            read(f"{urlsplit(url).netloc}/tools/clip:1.0")


def test_a_plain_http_token_realm_is_refused():
    def handle(method, path, headers, body):
        return 401, "{}", "application/json", {"WWW-Authenticate": 'Bearer realm="http://auth.example.com/token"'}

    with serving(handle) as url:
        host = urlsplit(url).netloc
        with pytest.raises(Refused, match="http://auth.example.com isn't https"):
            read(f"{host}/tools/clip:1.0", dev_registry=host)


def test_a_token_realm_at_a_private_address_is_refused_before_it_is_asked():
    def handle(method, path, headers, body):
        return 401, "{}", "application/json", {"WWW-Authenticate": 'Bearer realm="https://127.0.0.1:9/token"'}

    with serving(handle) as url:
        host = urlsplit(url).netloc
        with pytest.raises(Refused, match="private or reserved address"):
            read(f"{host}/tools/clip:1.0", dev_registry=host)


def test_a_redirect_to_a_private_address_is_refused():
    manifest, config = image()
    handle = registry({"1.0": (manifest, MANIFEST)}, {}, lambda path, headers: (
        307, "", "text/plain", {"Location": "https://169.254.169.254/latest/meta-data"}) if "/blobs/" in path else None)
    with serving(handle) as url:
        host = urlsplit(url).netloc
        with pytest.raises(Refused, match="169.254.169.254 is a private or reserved address"):
            read(f"{host}/tools/clip:1.0", dev_registry=host)


def test_a_redirect_to_another_host_drops_the_token(monkeypatch):
    manifest, config = image()
    seen = []
    real = images._Reader._connect
    # both netlocs reach the one fake: let each in, as the dev registry
    monkeypatch.setattr(images._Reader, "_connect", lambda self, parts, *rest: real(
        SimpleNamespace(dev_registry=parts.netloc), parts, *rest))

    def extra(path, headers):
        seen.append((headers["Host"], path, headers.get("Authorization")))
        if path.startswith("/token"):
            return 200, {"token": "t0k"}
        if headers.get("Authorization") != "Bearer t0k" and headers["Host"].startswith("127."):
            return 401, "{}", "application/json", {"WWW-Authenticate": f'Bearer realm="http://{headers["Host"]}/token"'}
        if "/blobs/" in path and headers["Host"].startswith("127."):
            return 307, "", "text/plain", {"Location": f"http://localhost:{headers['Host'].split(':')[1]}/cdn"}
        if path == "/cdn":
            return 200, config.decode(), "application/octet-stream"
        return None

    with serving(registry({"1.0": (manifest, MANIFEST)}, {}, extra)) as url:
        host = urlsplit(url).netloc
        read(f"{host}/tools/clip:1.0", dev_registry=host)
    blob, cdn = seen[-2], seen[-1]
    assert blob[0] == host and "/blobs/" in blob[1] and blob[2] == "Bearer t0k"   # asked of the registry
    assert cdn == (f"localhost:{urlsplit(url).port}", "/cdn", None)              # its redirect, without the token


def test_an_answer_over_the_size_cap_is_refused():
    manifest, _ = image()
    big = b"x" * (images.MAX_BYTES + 1)
    handle = registry({"1.0": (manifest, MANIFEST)}, {}, lambda path, headers: (
        200, big.decode(), "application/octet-stream") if "/blobs/" in path else None)
    with serving(handle) as url:
        host = urlsplit(url).netloc
        with pytest.raises(Refused, match="more than 4 MB") as err:
            read(f"{host}/tools/clip:1.0", dev_registry=host)
    assert err.value.status == 413


def test_a_manifest_that_isnt_the_digest_asked_for_is_refused():
    manifest, _ = image()
    other = "sha256:" + "0" * 64
    with serving(registry({other: (manifest, MANIFEST)}, {})) as url:
        host = urlsplit(url).netloc
        with pytest.raises(Refused, match="isn't sha256:0000"):
            read(f"{host}/tools/clip@{other}", dev_registry=host)


def test_an_unknown_image_is_refused():
    with serving(registry({}, {})) as url:
        host = urlsplit(url).netloc
        with pytest.raises(Refused, match="private or doesn't exist") as err:
            read(f"{host}/tools/clip:9.9", dev_registry=host)
    assert err.value.status == 404


@pytest.mark.parametrize("ref, parsed", [
    ("ubuntu", ("ubuntu", "registry-1.docker.io", "library/ubuntu", "latest")),
    ("awiciroh/ciroh-ngen-image:latest", ("awiciroh/ciroh-ngen-image", "registry-1.docker.io",
                                          "awiciroh/ciroh-ngen-image", "latest")),
    ("ghcr.io/alice/clip-basin:1.0.0", ("ghcr.io/alice/clip-basin", "ghcr.io", "alice/clip-basin", "1.0.0")),
    ("localhost:5001/ngen-owp-only:0.1.1", ("localhost:5001/ngen-owp-only", "localhost:5001", "ngen-owp-only",
                                            "0.1.1")),
    ("localhost/x@sha256:" + "a" * 64, ("localhost/x", "localhost", "x", "sha256:" + "a" * 64)),
    ("docker.io/ubuntu:24.04", ("docker.io/ubuntu", "registry-1.docker.io", "library/ubuntu", "24.04")),
    ("index.docker.io/a__b/c--d", ("index.docker.io/a__b/c--d", "registry-1.docker.io", "a__b/c--d", "latest")),
])
def test_a_reference_splits_into_host_repository_and_tag_or_digest(ref, parsed):
    assert parse(ref) == parsed


@pytest.mark.parametrize("ref", ["", "ghcr.io/Alice/x", "x:../../y", "a b", "x@1.0", "x@sha384:" + "a" * 96,
                                 "foo.com:abc/x", "foo.com:99999/x", "a.b?/x", "x:tag\u00e9"])
def test_what_isnt_an_image_reference_is_refused(ref):
    with pytest.raises(Refused, match="isn't an image reference"):
        parse(ref)


@pytest.mark.parametrize("address, allowed", [
    ("8.8.8.8", True), ("2606:4700:4700::1111", True),
    ("127.0.0.1", False), ("10.1.2.3", False), ("172.18.0.2", False), ("192.168.1.1", False),
    ("169.254.169.254", False), ("100.64.0.1", False), ("0.0.0.0", False), ("224.0.0.1", False),
    ("::1", False), ("fd00::1", False), ("fe80::1%eth0", False), ("::ffff:127.0.0.1", False),
])
def test_only_global_addresses_may_be_reached(address, allowed):
    assert public(address) is allowed


def resolving(monkeypatch, *addresses):
    """socket.getaddrinfo answering `addresses`, in that order, for every name."""
    monkeypatch.setattr(images.socket, "getaddrinfo", lambda host, port, **kw: [
        (images.socket.AF_INET6 if ":" in a else images.socket.AF_INET, images.socket.SOCK_STREAM, 6, "", (a, port))
        for a in addresses])


def test_a_name_with_any_private_address_is_refused_before_connecting(monkeypatch):
    resolving(monkeypatch, "93.184.215.14", "10.0.0.5")
    monkeypatch.setattr(images.socket, "create_connection", lambda *a, **kw: pytest.fail("connected"))
    with pytest.raises(Refused, match="registry.example.com is a private or reserved address"):
        read("registry.example.com/tools/clip:1.0")


def test_each_checked_address_is_tried_in_the_resolvers_order(monkeypatch):
    resolving(monkeypatch, "2606:4700::1", "93.184.215.14")
    tried = []

    def refuse(address, timeout):
        tried.append(address)
        raise ConnectionRefusedError

    monkeypatch.setattr(images.socket, "create_connection", refuse)
    with pytest.raises(Unavailable, match="registry.example.com can't be reached"):
        read("registry.example.com/tools/clip:1.0")
    assert tried == [("2606:4700::1", 443), ("93.184.215.14", 443)]


def test_tls_is_checked_against_the_name_on_the_connection_to_the_checked_address(monkeypatch):
    resolving(monkeypatch, "93.184.215.14")
    a, b = socket.socketpair()
    monkeypatch.setattr(images.socket, "create_connection", lambda address, timeout: a)
    wrapped = []

    def wrap(self, sock, server_hostname):
        wrapped.append((sock is a, server_hostname, self.check_hostname, self.verify_mode))
        raise ssl.SSLCertVerificationError("not this test's job")

    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", wrap)
    with pytest.raises(Unavailable, match=r"didn.t answer \(SSLCertVerificationError\)"):
        read("registry.example.com/tools/clip:1.0")
    b.close()
    assert wrapped == [(True, "registry.example.com", True, ssl.CERT_REQUIRED)]


def test_more_than_five_redirects_are_refused():
    def handle(method, path, headers, body):
        return 302, "", "text/plain", {"Location": f"/hop{int(path.rpartition('hop')[2] or 0) + 1}"
                                       if "hop" in path else "/hop1"}

    with serving(handle) as url:
        host = urlsplit(url).netloc
        with pytest.raises(Refused, match="more than 5 redirects"):
            read(f"{host}/tools/clip:1.0", dev_registry=host)


def test_an_index_that_isnt_the_digest_asked_for_is_refused_before_its_images_are_read():
    amd, _ = image()
    index = json.dumps({"manifests": [{"digest": digest(amd), "platform": PLATFORM_AMD}]}).encode()
    other = "sha256:" + "1" * 64
    with serving(registry({other: (index, INDEX)}, {})) as url:
        host = urlsplit(url).netloc
        with pytest.raises(Refused, match="isn't sha256:1111"):
            read(f"{host}/tools/clip@{other}", dev_registry=host)


def test_a_config_that_isnt_its_digest_is_refused():
    manifest, config = image()
    handle = registry({"1.0": (manifest, MANIFEST)}, {digest(config): config + b" "})
    with serving(handle) as url:
        host = urlsplit(url).netloc
        with pytest.raises(Refused, match="image config that isn't"):
            read(f"{host}/tools/clip:1.0", dev_registry=host)


@pytest.mark.parametrize("status", [429, 500, 503])
def test_a_busy_or_failing_registry_is_unavailable(status):
    with serving(lambda *a: (status, {})) as url:
        host = urlsplit(url).netloc
        with pytest.raises(Unavailable):
            read(f"{host}/tools/clip:1.0", dev_registry=host)


def test_a_name_that_doesnt_resolve_is_unavailable(monkeypatch):
    def fail(*a, **kw):
        raise images.socket.gaierror("no such name")

    monkeypatch.setattr(images.socket, "getaddrinfo", fail)
    with pytest.raises(Unavailable, match="can't be found"):
        read("registry.example.com/tools/clip:1.0")


def test_a_registry_sending_its_headers_a_byte_at_a_time_is_cut_off_at_the_deadline(monkeypatch):
    server = socket.create_server(("127.0.0.1", 0))
    stop = threading.Event()

    def drip():
        conn, _ = server.accept()
        conn.recv(65536)
        for byte in b"HTTP/1.1 200 OK\r\nX-Slow: " + b"x" * 1000:
            if stop.wait(0.05):
                break
            try:
                conn.send(bytes([byte]))
            except OSError:
                break                           # the client cut the connection
        conn.close()

    threading.Thread(target=drip, daemon=True).start()
    monkeypatch.setattr(images, "TIMEOUT", 0.5)
    host = f"127.0.0.1:{server.getsockname()[1]}"
    started = time.monotonic()
    try:
        with pytest.raises(Unavailable, match="took longer than 0.5 s"):
            read(f"{host}/tools/clip:1.0", dev_registry=host)
    finally:
        stop.set()
        server.close()
    assert time.monotonic() - started < 2


def test_a_location_that_isnt_a_url_is_refused():
    handle = registry({}, {}, lambda path, headers: (302, "", "text/plain", {"Location": "https://[x/"}))
    with serving(handle) as url:
        host = urlsplit(url).netloc
        with pytest.raises(Refused, match="can't be used"):
            read(f"{host}/tools/clip:1.0", dev_registry=host)


def test_a_realm_that_isnt_a_url_is_refused():
    def handle(method, path, headers, body):
        return 401, "{}", "application/json", {"WWW-Authenticate": 'Bearer realm="https://[x"'}

    with serving(handle) as url:
        host = urlsplit(url).netloc
        with pytest.raises(Refused):
            read(f"{host}/tools/clip:1.0", dev_registry=host)


def test_a_token_that_cant_be_a_header_value_is_refused():
    def handle(method, path, headers, body):
        if path.startswith("/token"):
            return 200, {"token": "t0k\r\nX-Injected: 1"}
        return 401, "{}", "application/json", {"WWW-Authenticate": f'Bearer realm="http://{headers["Host"]}/token"'}

    with serving(handle) as url:
        host = urlsplit(url).netloc
        with pytest.raises(Refused, match="can't be used"):
            read(f"{host}/tools/clip:1.0", dev_registry=host)


def test_a_failing_token_service_is_unavailable_not_private():
    def handle(method, path, headers, body):
        if path.startswith("/token"):
            return 503, {}
        return 401, "{}", "application/json", {"WWW-Authenticate": f'Bearer realm="http://{headers["Host"]}/token"'}

    with serving(handle) as url:
        host = urlsplit(url).netloc
        with pytest.raises(Unavailable, match="token service"):
            read(f"{host}/tools/clip:1.0", dev_registry=host)


def test_an_answer_cut_short_of_its_content_length_is_unavailable():
    server = socket.create_server(("127.0.0.1", 0))

    def short():
        conn, _ = server.accept()
        conn.recv(65536)
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n{\"a\"")
        conn.close()

    threading.Thread(target=short, daemon=True).start()
    host = f"127.0.0.1:{server.getsockname()[1]}"
    try:
        with pytest.raises(Unavailable, match="stopped before the end"):
            read(f"{host}/tools/clip:1.0", dev_registry=host)
    finally:
        server.close()


def test_a_location_http_client_wont_send_is_refused():
    handle = registry({}, {}, lambda path, headers: (302, "", "text/plain", {"Location": "/a b"})
                      if "manifests" in path else None)
    with serving(handle) as url:
        host = urlsplit(url).netloc
        with pytest.raises(Refused, match="can't be used"):
            read(f"{host}/tools/clip:1.0", dev_registry=host)


def test_a_connection_made_after_the_watchdog_fired_is_not_used(monkeypatch):
    resolving(monkeypatch, "93.184.215.14")
    a, b = socket.socketpair()

    def late(address, timeout):
        time.sleep(0.4)                     # the watchdog (0.2 s) has gone through its sockets by now
        return a

    monkeypatch.setattr(images, "TIMEOUT", 0.2)
    monkeypatch.setattr(images.socket, "create_connection", late)
    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", lambda *a, **kw: pytest.fail("used after the deadline"))
    with pytest.raises(Unavailable, match="took longer than 0.2 s"):
        read("registry.example.com/tools/clip:1.0")
    b.close()
