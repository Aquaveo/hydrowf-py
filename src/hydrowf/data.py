"""Data helpers: put your files into hydrowf as a data source, fetch one file of a data source, or read one in place.

    from hydrowf import data

    entry = data.upload(ogc, ["flows.parquet"], {"id": "me/flows", "version": "1.0.0",
                                                "type": "hydrowf/teehr-timeseries", "title": "Flows"})
    data.download(ogc, "me/flows", "1.0.0", "flows.parquet", "here/")
    url, options = data.storage_options(ogc, "me/flows", "1.0.0")
    pandas.read_parquet(url, storage_options=options)

Listing, usage and deleting are OgcClient's own: ogc.data(mine=True), ogc.usage(), ogc.delete_data(...).

upload() needs boto3: pip install "hydrowf[s3]". It writes with the keys /ogc hands out for one upload, which
may only write that upload's prefix for a while. download() follows a presigned link, so your token never goes
to the bucket. storage_options() hands you read keys (secrets) scoped to one data source, for s3fs, pandas or
xarray.
"""
from __future__ import annotations

import os
import re
import secrets
from collections.abc import Iterable
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

import requests

from .ogc import OgcClient
from .service import Refused, ServiceError, Unavailable

CHUNK = 1 << 20
KEY_CHARS = re.compile(r"[A-Za-z0-9._/-]+")     # what /ogc takes in an uploaded key (its clean_key)
MAX_OBJECTS = 10_000                           # what one upload may hold for /ogc to publish it
SECRETS = ("access_key_id", "secret_access_key", "session_token")
TRANSIENT = {408, 429}


def upload(ogc: OgcClient, paths: Iterable[str | os.PathLike], entry: dict, *, file: str | None = None,
           client=None) -> dict:
    """Upload local `paths` (files, or folders: everything under them) and publish them as the data source
    `entry` names ({id, version, title, type, description?, visibility?, extent?}): the registry's stored entry.
    `file` publishes one uploaded file (its key) rather than the whole upload. `client` stands in for boto3's
    S3 client (tests).

    Keys /ogc won't take (only A-Z a-z 0-9 . _ / - in names; at most 10 000 files) are refused before anything
    is sent. The upload's keys last minutes: an upload that fails, or outlasts them, is left behind for /ogc to
    expire (it counts toward your usage until then). A publish that fails says which upload in its upload_id:
    fix the entry and ogc.publish_upload(err.upload_id, entry) without sending the files again (with "file" in the
    entry if you passed file=)."""
    objects = local_objects([Path(p) for p in paths])
    if not objects:
        raise ValueError("nothing to upload: no files under the paths given")
    if file is not None and file not in {key for _, key in objects}:
        raise ValueError(f"file {file!r} isn't one of the uploaded keys")
    started = ogc.start_upload()
    try:
        s3 = client or s3_client(started)
    finally:                                    # the keys live on in the client only: no frame keeps them
        for name in SECRETS:
            started.pop(name, None)
    for local, key in objects:
        s3.upload_file(str(local), started["bucket"], started["prefix"] + key)
    try:
        return ogc.publish_upload(started["upload_id"], {**entry, **({"file": file} if file is not None else {})})
    except ServiceError as err:
        err.upload_id = started["upload_id"]    # kept by /ogc: publish it again without sending the files
        raise


def local_objects(paths: list[Path]) -> list[tuple[Path, str]]:
    """Each local file to upload, with its key within the upload ("/"-separated, relative): a file by its name, a
    folder's files by their path inside it (the folder is the upload's root: a Zarr store or a Parquet folder
    keeps its layout, its manifest at the top). Dotfiles go too: Zarr's .zattrs and .zgroup are its metadata.
    Folders linked to (symlinks) aren't followed. ValueError for keys /ogc won't take."""
    objects: dict[str, Path] = {}
    for path in paths:
        if not path.exists():
            raise FileNotFoundError(f"nothing at {path}")
        found = [(path, path.name)] if path.is_file() else \
            [(f, f.relative_to(path).as_posix()) for f in sorted(path.rglob("*")) if f.is_file()]
        for local, key in found:
            if key in objects:
                raise ValueError(f"{local} and {objects[key]} would both be uploaded as {key}")
            objects[key] = local
    bad = [key for key in objects if not plain_key(key)]
    if bad:
        raise ValueError(f"/ogc takes only A-Z a-z 0-9 . _ / - in names; rename {', '.join(bad[:5])}")
    if len(objects) > MAX_OBJECTS:
        raise ValueError(f"an upload holds at most {MAX_OBJECTS} files, not {len(objects)}")
    return [(local, key) for key, local in objects.items()]


def plain_key(key: str) -> bool:
    return bool(KEY_CHARS.fullmatch(key)) and all(part not in ("", ".", "..") for part in key.split("/"))


def s3_client(keys: dict):
    """boto3's S3 client with /ogc's upload keys (an endpoint and region; path-style addressing off AWS)."""
    try:
        import boto3
        from botocore.config import Config
    except ImportError:
        raise ImportError('uploading needs boto3: pip install "hydrowf[s3]"') from None
    endpoint = keys.get("endpoint")
    on_aws = not endpoint or (urlsplit(endpoint).hostname or "").endswith(".amazonaws.com")
    return boto3.client("s3", endpoint_url=endpoint, region_name=keys.get("region"),
                        aws_access_key_id=keys["access_key_id"], aws_secret_access_key=keys["secret_access_key"],
                        aws_session_token=keys["session_token"],
                        config=Config(s3={"addressing_style": "virtual" if on_aws else "path"}))


def download(ogc: OgcClient, entry_id: str, version: str, path: str, dest: str | os.PathLike) -> Path:
    """Download file `path` of a data source you may use to `dest`: a file, or a folder to put it in (an existing
    one, or one ending in "/", made if missing). Where it went. Written whole or not at all. Unavailable when
    the bucket can't be reached or answer, Refused when it refuses (an expired link: ask again)."""
    namespace, name = split(entry_id)
    url = ogc.file_location(namespace, name, version, path)           # presigned: whoever has it may read
    folder = str(dest).endswith(("/", os.sep))
    dest = Path(dest)
    if folder:
        dest.mkdir(parents=True, exist_ok=True)
    if dest.is_dir():
        dest = dest / PurePosixPath(path).name
    partial = dest.parent / f".{dest.name}.{secrets.token_hex(8)}.part"
    what, failed, answer = f"{entry_id}@{version} {path}", None, None
    try:
        with open(partial, "xb") as out:        # not mkstemp: its 0600 would outlive the replace
            try:
                answer = requests.get(url, stream=True, timeout=ogc.timeout)      # no token: the link is the key
                with answer:
                    if answer.status_code != 200:
                        failed = answer.status_code
                    else:
                        for chunk in answer.iter_content(CHUNK):
                            out.write(chunk)
            except requests.RequestException as err:   # its message holds the link: kept only by name
                failed = type(err).__name__
            finally:
                del url, answer                 # answer.url is the link too
        if failed is None:
            os.replace(partial, dest)
    finally:
        partial.unlink(missing_ok=True)         # gone already once replaced
    if isinstance(failed, str):                 # raised outside the except: requests' frames are let go
        raise Unavailable(f"the bucket can't be reached for {what} ({failed})")
    if failed is not None and (failed >= 500 or failed in TRANSIENT):
        raise Unavailable(f"the bucket can't answer right now ({failed}) for {what}")
    if failed is not None:
        raise Refused(failed, f"the bucket refused {what}: the link may have expired, ask again")
    return dest


def storage_options(ogc: OgcClient, entry_id: str, version: str) -> tuple[str, dict]:
    """Where a data source you may use is kept (s3://bucket/key) and read-only keys for it, as s3fs (and so pandas
    and xarray) take them: storage_options=. The keys last minutes (/ogc's "expiration"): ask again then."""
    namespace, name = split(entry_id)
    keys = ogc.data_credentials(namespace, name, version)
    prefixes = keys.get("prefixes")
    if not (isinstance(prefixes, list) and len(prefixes) == 1 and isinstance(prefixes[0], str)):
        raise ServiceError(f"/ogc's read keys for {entry_id}@{version} don't name one location")
    options = {"key": keys["access_key_id"], "secret": keys["secret_access_key"], "token": keys["session_token"],
               "client_kwargs": {"endpoint_url": keys.get("endpoint"), "region_name": keys.get("region")}}
    return f"s3://{keys['bucket']}/{prefixes[0]}", options


def split(entry_id: str) -> tuple[str, str]:
    namespace, _, name = entry_id.partition("/")
    if not namespace or not name:
        raise ValueError(f"an entry id is <namespace>/<name>, not {entry_id!r}")
    return namespace, name
