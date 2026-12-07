import builtins
import os
import sys

import pytest

from hydrowf import data
import requests

from hydrowf.service import Refused, ServiceError, Unavailable

KEYS = {"access_key_id": "AKIA-UPLOAD", "secret_access_key": "SECRET-UPLOAD", "session_token": "TOKEN-UPLOAD",
        "expiration": "2026-12-07T23:00:00+00:00"}


class Ogc:
    """/ogc's data answers; keeps what was published."""
    timeout = 5

    def __init__(self):
        self.published, self.located = [], []

    def start_upload(self):
        return {"upload_id": "u1", "bucket": "my-bucket", "prefix": "uploads/me/u1/", "endpoint": "http://s3.test",
                "region": "us-east-1", **KEYS}

    def publish_upload(self, upload_id, body):
        self.published.append((upload_id, body))
        return {"id": body.get("id"), "version": body.get("version")}

    def file_location(self, namespace, name, version, path):
        self.located.append((namespace, name, version, path))
        return "http://s3.test/my-bucket/data/x?X-Amz-Signature=abc"

    def data_credentials(self, namespace, name, version):
        return {**KEYS, "endpoint": "http://s3.test", "region": "us-east-1", "bucket": "my-bucket",
                "prefixes": [f"users/me/data/{name}/{version}/"]}


class S3:
    def __init__(self):
        self.put = []

    def upload_file(self, filename, bucket, key):
        with open(filename, "rb") as f:
            self.put.append((bucket, key, f.read()))


def tree(root):
    (root / "store" / "sub").mkdir(parents=True)
    (root / "store" / ".zgroup").write_text("{}")
    (root / "store" / "sub" / "0.0").write_bytes(b"chunk")
    (root / "notes.txt").write_text("hi")
    return root


def test_a_folder_is_the_root_and_a_file_is_its_name(tmp_path):
    tree(tmp_path)
    found = data.local_objects([tmp_path / "store", tmp_path / "notes.txt"])
    assert [key for _, key in found] == [".zgroup", "sub/0.0", "notes.txt"]       # dotfiles: Zarr's metadata


@pytest.mark.parametrize("paths, error", [(["missing"], FileNotFoundError), (["notes.txt", "notes.txt"], ValueError)])
def test_local_objects_refuses(tmp_path, paths, error):
    tree(tmp_path)
    with pytest.raises(error):
        data.local_objects([tmp_path / p for p in paths])


@pytest.mark.parametrize("name", ["my flows.txt", "caf\u00e9.txt", "a{{b}}.txt"])
def test_a_name_ogc_would_refuse_is_refused_before_it_is_asked(tmp_path, name):
    (tmp_path / name).write_text("x")
    ogc = Ogc()
    ogc.start_upload = None                                     # never reached
    with pytest.raises(ValueError, match="rename"):
        data.upload(ogc, [tmp_path / name], {}, client=S3())


def test_too_many_files_are_refused_before_ogc_is_asked(tmp_path, monkeypatch):
    tree(tmp_path)
    monkeypatch.setattr(data, "MAX_OBJECTS", 1)
    with pytest.raises(ValueError, match="at most 1 files, not 2"):
        data.local_objects([tmp_path / "store"])


def test_a_failed_publish_names_the_upload_to_publish_again(tmp_path):
    def refuse(upload_id, body):
        raise Refused(422, "type: no such datatype")

    tree(tmp_path)
    ogc = Ogc()
    ogc.publish_upload = refuse
    with pytest.raises(Refused) as caught:
        data.upload(ogc, [tmp_path / "notes.txt"], {}, client=S3())
    assert caught.value.upload_id == "u1"


def test_a_client_that_cannot_be_built_leaves_no_keys_in_frames(tmp_path, monkeypatch):
    def broken(keys):
        raise ValueError("bad endpoint")

    tree(tmp_path)
    monkeypatch.setattr(data, "s3_client", broken)
    with pytest.raises(ValueError) as caught:
        data.upload(Ogc(), [tmp_path / "notes.txt"], {})
    assert all("SECRET-UPLOAD" not in repr(f.f_locals) for f in frames(caught.value))


def frames(err):
    tb, found = err.__traceback__, []
    while tb:
        found.append(tb.tb_frame)
        tb = tb.tb_next
    return found


def test_upload_puts_each_file_under_the_prefix_then_publishes(tmp_path):
    tree(tmp_path)
    ogc, s3 = Ogc(), S3()
    entry = {"id": "me/store", "version": "1.0.0", "type": "hydrowf/x", "title": "X"}
    assert data.upload(ogc, [tmp_path / "store"], entry, client=s3) == {"id": "me/store", "version": "1.0.0"}
    assert s3.put == [("my-bucket", "uploads/me/u1/.zgroup", b"{}"), ("my-bucket", "uploads/me/u1/sub/0.0", b"chunk")]
    assert ogc.published == [("u1", entry)]


def test_upload_publishes_one_file(tmp_path):
    tree(tmp_path)
    ogc = Ogc()
    data.upload(ogc, [tmp_path / "store"], {"id": "me/c"}, file="sub/0.0", client=S3())
    assert ogc.published[0][1] == {"id": "me/c", "file": "sub/0.0"}


def test_upload_refuses_before_asking_ogc(tmp_path):
    tree(tmp_path)
    ogc = Ogc()
    ogc.start_upload = None                                     # never reached
    with pytest.raises(ValueError, match="isn't one of"):
        data.upload(ogc, [tmp_path / "store"], {}, file="nope", client=S3())
    (tmp_path / "empty").mkdir()
    with pytest.raises(ValueError, match="nothing to upload"):
        data.upload(ogc, [tmp_path / "empty"], {}, client=S3())


def test_upload_keeps_no_keys_in_its_frame(tmp_path):
    tree(tmp_path)

    class Failing(S3):
        def upload_file(self, *args):
            raise OSError("bucket gone")

    with pytest.raises(OSError) as caught:
        data.upload(Ogc(), [tmp_path / "notes.txt"], {}, client=Failing())
    [upload] = [f for f in frames(caught.value) if f.f_code.co_name == "upload"]
    assert "SECRET-UPLOAD" not in repr(upload.f_locals)


def test_upload_without_boto3_names_the_extra(tmp_path, monkeypatch):
    real = builtins.__import__

    def no_boto3(name, *args, **kwargs):
        if name.startswith(("boto3", "botocore")):
            raise ImportError(name)
        return real(name, *args, **kwargs)

    monkeypatch.delitem(sys.modules, "boto3", raising=False)
    monkeypatch.setattr(builtins, "__import__", no_boto3)
    with pytest.raises(ImportError, match=r'pip install "hydrowf\[s3\]"'):
        data.s3_client(KEYS)


@pytest.mark.parametrize("endpoint, style", [("http://172.18.0.2:30900", "path"), (None, "virtual"),
                                             ("https://s3.us-east-1.amazonaws.com", "virtual")])
def test_s3_client_addressing(endpoint, style):
    pytest.importorskip("boto3")
    client = data.s3_client({**KEYS, "endpoint": endpoint, "region": "us-east-1"})
    assert client.meta.config.s3["addressing_style"] == style


class Answer:
    def __init__(self, status, chunks=()):
        self.status_code, self.chunks = status, chunks

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def iter_content(self, size):
        yield from self.chunks


def test_download_into_a_folder_without_the_token(tmp_path, monkeypatch):
    asked = []
    monkeypatch.setattr(data.requests, "get", lambda url, **kw: asked.append((url, kw)) or Answer(200, [b"ab", b"c"]))
    ogc = Ogc()
    assert data.download(ogc, "me/flows", "1.0.0", "sub/f.parquet", tmp_path) == tmp_path / "f.parquet"
    assert (tmp_path / "f.parquet").read_bytes() == b"abc"
    assert ogc.located == [("me", "flows", "1.0.0", "sub/f.parquet")]
    assert "headers" not in asked[0][1]                          # a presigned link: no Authorization
    assert list(tmp_path.iterdir()) == [tmp_path / "f.parquet"]


@pytest.mark.parametrize("status, error", [(403, Refused), (404, Refused), (503, Unavailable), (429, Unavailable)])
def test_a_failed_download_leaves_nothing(tmp_path, monkeypatch, status, error):
    monkeypatch.setattr(data.requests, "get", lambda url, **kw: Answer(status))
    with pytest.raises(error) as caught:
        data.download(Ogc(), "me/flows", "1.0.0", "f.parquet", tmp_path / "f.parquet")
    assert list(tmp_path.iterdir()) == []
    assert all("answer" not in f.f_locals for f in frames(caught.value))       # its url is the link


def test_an_unreachable_bucket_never_shows_the_link(tmp_path, monkeypatch):
    def unreachable(url, **kw):
        raise requests.ConnectionError(f"Max retries exceeded with url: {url}")

    monkeypatch.setattr(data.requests, "get", unreachable)
    with pytest.raises(Unavailable, match="ConnectionError") as caught:
        data.download(Ogc(), "me/flows", "1.0.0", "f.parquet", tmp_path)
    assert "X-Amz-Signature" not in str(caught.value) and caught.value.__context__ is None
    assert all("X-Amz-Signature" not in repr(f.f_locals) for f in frames(caught.value))
    assert list(tmp_path.iterdir()) == []


def test_a_write_that_fails_leaves_no_partial_beside_an_older_file(tmp_path, monkeypatch):
    class Broken(Answer):
        def iter_content(self, size):
            yield b"a"
            raise OSError("disk full")

    (tmp_path / "f.parquet").write_bytes(b"old")
    monkeypatch.setattr(data.requests, "get", lambda url, **kw: Broken(200))
    with pytest.raises(OSError):
        data.download(Ogc(), "me/flows", "1.0.0", "f.parquet", tmp_path)
    assert list(tmp_path.iterdir()) == [tmp_path / "f.parquet"] and (tmp_path / "f.parquet").read_bytes() == b"old"


def test_download_into_a_new_folder_with_the_users_umask(tmp_path, monkeypatch):
    monkeypatch.setattr(data.requests, "get", lambda url, **kw: Answer(200, [b"x"]))
    got = data.download(Ogc(), "me/flows", "1.0.0", "f.parquet", f"{tmp_path}/new/")
    assert got == tmp_path / "new" / "f.parquet"
    umask = os.umask(0)
    os.umask(umask)
    assert got.stat().st_mode & 0o777 == 0o666 & ~umask


def test_storage_options_for_s3fs():
    url, options = data.storage_options(Ogc(), "me/flows", "1.0.0")
    assert url == "s3://my-bucket/users/me/data/flows/1.0.0/"
    assert options == {"key": "AKIA-UPLOAD", "secret": "SECRET-UPLOAD", "token": "TOKEN-UPLOAD",
                       "client_kwargs": {"endpoint_url": "http://s3.test", "region_name": "us-east-1"}}


def test_storage_options_needs_one_location():
    ogc = Ogc()
    ogc.data_credentials = lambda *a: {**KEYS, "bucket": "b", "prefixes": ["a/", "b/"]}
    with pytest.raises(ServiceError, match="one location"):
        data.storage_options(ogc, "me/flows", "1.0.0")


def test_an_entry_id_has_a_namespace():
    with pytest.raises(ValueError, match="namespace"):
        data.storage_options(Ogc(), "flows", "1.0.0")
