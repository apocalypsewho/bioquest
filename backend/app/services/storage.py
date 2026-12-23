"""Where uploaded photos and audio live: the server's disk, or an S3-compatible bucket.

Selection (``BIOQUEST_STORAGE_BACKEND``):
- ``auto`` (default): a bucket when ``BIOQUEST_S3_BUCKET`` is set, otherwise the local disk.
- ``local`` / ``s3``: force one of them.

Any S3-compatible service works: Cloudflare R2, Backblaze B2, AWS S3, MinIO, Wasabi... The bucket stays
private: files are always served through ``/api/photos/{id}``, which applies the coordinate-privacy rules.

Files written to disk before switching to a bucket keep being served (local fallback) and can be copied
to the bucket with ``scripts/migrate_photos_to_s3.py``.
"""
from __future__ import annotations

import datetime as dt
import logging
import os
import re
import threading
import uuid
from abc import ABC, abstractmethod
from functools import lru_cache
from urllib.parse import urlparse

from ..config import Settings, get_settings

log = logging.getLogger("bioquest.storage")

PROBE_NAME = ".bioquest-storage-check"
RENDER_WARNING = ("Files are kept on this server's disk, which Render erases on every restart or deploy. "
                  "Set an S3-compatible bucket (BIOQUEST_S3_* variables, see README) to keep photos and audio.")


class StorageError(RuntimeError):
    """The storage backend is unreachable or misconfigured."""


class NotFound(KeyError):
    """No file under that key."""


class StorageBackend(ABC):
    @abstractmethod
    def put(self, data: bytes, content_type: str, suffix: str) -> str: ...

    @abstractmethod
    def get(self, key: str) -> bytes: ...

    @abstractmethod
    def describe(self) -> dict: ...

    @abstractmethod
    def check(self) -> dict: ...


class LocalStorage(StorageBackend):
    def __init__(self, root: str):
        self.root = root
        os.makedirs(root, exist_ok=True)

    def _path(self, key: str) -> str:
        return os.path.join(self.root, os.path.basename(key))

    def put(self, data, content_type, suffix):
        key = f"{uuid.uuid4().hex}{suffix}"
        with open(self._path(key), "wb") as f:
            f.write(data)
        return key

    def get(self, key):
        try:
            with open(self._path(key), "rb") as f:
                return f.read()
        except FileNotFoundError:
            raise NotFound(key) from None

    def exists(self, key: str) -> bool:
        return os.path.isfile(self._path(key))

    def describe(self):
        on_render = bool(os.environ.get("RENDER"))
        return {"backend": "local", "location": self.root, "persistent": not on_render,
                "warning": RENDER_WARNING if on_render else None}

    def check(self):
        try:
            probe = self._path(PROBE_NAME)
            with open(probe, "wb") as f:
                f.write(b"ok")
            with open(probe, "rb") as f:
                ok = f.read() == b"ok"
            return {"ok": ok, "detail": None if ok else "read-back mismatch"}
        except OSError as e:
            return {"ok": False, "detail": str(e)}


def infer_region(endpoint_url: str | None) -> str | None:
    """Signing region for well-known S3-compatible endpoints (the user only has to paste the endpoint)."""
    if not endpoint_url:
        return None  # AWS: boto3's own configuration (AWS_REGION...) decides
    host = urlparse(endpoint_url if "://" in endpoint_url else f"https://{endpoint_url}").hostname or ""
    if host.endswith(".r2.cloudflarestorage.com"):
        return "auto"
    for pattern in (r"^s3\.([a-z0-9-]+)\.backblazeb2\.com$", r"^s3[.-]([a-z0-9-]+)\.amazonaws\.com$",
                    r"^s3\.([a-z0-9-]+)\.wasabisys\.com$"):
        m = re.match(pattern, host)
        if m:
            return m.group(1)
    return "us-east-1"  # MinIO and most self-hosted services accept any region


def _is_aws(endpoint_url: str | None) -> bool:
    return not endpoint_url or (urlparse(endpoint_url).hostname or "").endswith(".amazonaws.com")


class S3Storage(StorageBackend):
    def __init__(self, bucket: str, endpoint_url: str | None = None, region: str | None = None,
                 access_key: str | None = None, secret_key: str | None = None, prefix: str = "uploads/",
                 fallback_dir: str | None = None):
        if not bucket:
            raise StorageError("BIOQUEST_S3_BUCKET is empty")
        endpoint_url = (endpoint_url or "").strip().rstrip("/") or None
        if endpoint_url and "://" not in endpoint_url:
            endpoint_url = f"https://{endpoint_url}"
        self.bucket = bucket.strip()
        self.endpoint_url = endpoint_url
        self.region = region or infer_region(endpoint_url)
        self.prefix = prefix
        self._access_key = access_key or None
        self._secret_key = secret_key or None
        self._fallback = LocalStorage(fallback_dir) if fallback_dir and os.path.isdir(fallback_dir) else None
        self._client = None
        self._lock = threading.Lock()

    # -- client -----------------------------------------------------------------------------------------------
    @property
    def client(self):
        if self._client is None:
            with self._lock:
                if self._client is None:
                    self._client = self._make_client()
        return self._client

    def _make_client(self):
        try:
            import boto3
            from botocore.config import Config
        except ImportError as e:  # pragma: no cover - boto3 is in requirements.txt
            raise StorageError("boto3 is not installed (pip install boto3)") from e
        cfg: dict = {"retries": {"max_attempts": 3, "mode": "standard"}, "connect_timeout": 5, "read_timeout": 60}
        if not _is_aws(self.endpoint_url):
            # Most S3-compatible services want path-style URLs and reject the newer default checksum headers.
            cfg.update(s3={"addressing_style": "path"}, request_checksum_calculation="when_required",
                       response_checksum_validation="when_required")
        return boto3.client("s3", endpoint_url=self.endpoint_url, region_name=self.region,
                            aws_access_key_id=self._access_key, aws_secret_access_key=self._secret_key,
                            config=Config(**cfg))

    @staticmethod
    def _error(e: Exception) -> dict:
        resp = getattr(e, "response", None)  # botocore ClientError
        return resp.get("Error", {}) if isinstance(resp, dict) else {}

    def _fail(self, action: str, e: Exception) -> StorageError:
        err = self._error(e)
        msg = f"{err.get('Code')}: {err.get('Message', '')}".rstrip(": ") if err else f"{type(e).__name__}: {e}"
        return StorageError(f"{action} failed on bucket '{self.bucket}' ({msg})")

    @classmethod
    def _is_missing(cls, e: Exception) -> bool:
        return str(cls._error(e).get("Code", "")) in ("NoSuchKey", "404", "NotFound")

    # -- operations -------------------------------------------------------------------------------------------
    def put(self, data, content_type, suffix):
        key = f"{self.prefix}{uuid.uuid4().hex}{suffix}"
        self.put_key(key, data, content_type)
        return key

    def put_key(self, key: str, data: bytes, content_type: str) -> None:
        try:
            self.client.put_object(Bucket=self.bucket, Key=key, Body=data, ContentType=content_type)
        except StorageError:
            raise
        except Exception as e:  # noqa: BLE001 - botocore raises ClientError, EndpointConnectionError, ...
            raise self._fail("Upload", e) from e

    def get(self, key):
        try:
            return self.client.get_object(Bucket=self.bucket, Key=key)["Body"].read()
        except StorageError:
            raise
        except Exception as e:  # noqa: BLE001
            if not self._is_missing(e):
                raise self._fail("Download", e) from e
        if self._fallback and self._fallback.exists(key):
            return self._fallback.get(key)  # written to disk before the switch to a bucket
        raise NotFound(key)

    def exists(self, key: str) -> bool:
        try:
            self.client.head_object(Bucket=self.bucket, Key=key)
            return True
        except StorageError:
            raise
        except Exception as e:  # noqa: BLE001
            if self._is_missing(e):
                return False
            raise self._fail("Lookup", e) from e

    def describe(self):
        where = urlparse(self.endpoint_url).hostname if self.endpoint_url else "AWS S3"
        return {"backend": "s3", "location": f"{self.bucket} @ {where}", "bucket": self.bucket,
                "endpoint": where, "persistent": True, "warning": None}

    def check(self):
        """Write and read back a tiny object: proves the bucket, the keys and their permissions all work."""
        key = f"{self.prefix}{PROBE_NAME}"
        try:
            self.put_key(key, b"ok", "text/plain")
            ok = self.get(key) == b"ok"
            return {"ok": ok, "detail": None if ok else "read-back mismatch"}
        except (StorageError, NotFound) as e:
            return {"ok": False, "detail": str(e)}


def build_storage(s: Settings) -> StorageBackend:
    backend = (s.storage_backend or "auto").strip().lower()
    if backend == "s3" or (backend == "auto" and s.s3_bucket.strip()):
        if not s.s3_bucket.strip():
            raise StorageError("BIOQUEST_STORAGE_BACKEND=s3 needs BIOQUEST_S3_BUCKET")
        return S3Storage(s.s3_bucket, s.s3_endpoint_url, s.s3_region or None, s.s3_access_key_id or None,
                         s.s3_secret_access_key or None, fallback_dir=s.storage_dir)
    return LocalStorage(s.storage_dir)


@lru_cache
def get_storage() -> StorageBackend:
    return build_storage(get_settings())


# ------------------------------------------------------------------ status shown to admins
_STATUS: dict = {"checked_at": None, "ok": None, "detail": "check pending"}


def storage_status() -> dict:
    """Configuration plus the result of the last connection check (never touches the network)."""
    try:
        return {**get_storage().describe(), **_STATUS}
    except StorageError as e:
        return {"backend": "misconfigured", "location": None, "persistent": False, "warning": str(e),
                "checked_at": None, "ok": False, "detail": str(e)}


def public_status() -> dict:
    """What anyone may see: whether uploads are kept, without bucket names, hosts or error details."""
    st = storage_status()
    return {"backend": st["backend"], "persistent": st["persistent"], "ok": st["ok"], "warning": st["warning"]}


def run_check() -> dict:
    try:
        res = get_storage().check()
    except StorageError as e:
        res = {"ok": False, "detail": str(e)}
    _STATUS.update(res, checked_at=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"))
    desc = storage_status()
    if res["ok"]:
        log.info("Photo storage OK: %s (%s)", desc.get("backend"), desc.get("location"))
    else:
        log.error("Photo storage NOT working: %s (%s): %s", desc.get("backend"), desc.get("location"),
                  res.get("detail"))
    if desc.get("warning"):
        log.warning(desc["warning"])
    return res


def check_in_background() -> None:
    threading.Thread(target=run_check, name="storage-check", daemon=True).start()
