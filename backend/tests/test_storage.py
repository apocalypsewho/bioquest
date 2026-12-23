"""Photo/audio storage: local disk or an S3-compatible bucket (Cloudflare R2, Backblaze B2, AWS S3, MinIO...)."""
import io
import os
import tempfile

os.environ.setdefault("BIOQUEST_DATABASE_URL", f"sqlite:///{tempfile.mkdtemp()}/test.db")
os.environ.setdefault("BIOQUEST_STORAGE_DIR", tempfile.mkdtemp())

import boto3  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from moto import mock_aws  # noqa: E402
from PIL import Image  # noqa: E402

from app.config import Settings  # noqa: E402
from app.main import app  # noqa: E402
from app.routers import field  # noqa: E402
from app.services import storage as st  # noqa: E402

BUCKET = "bioquest-fotos"


@pytest.fixture
def s3():
    with mock_aws():
        boto3.client("s3", region_name="us-east-1").create_bucket(Bucket=BUCKET)
        yield


def make_s3(**kw) -> st.S3Storage:
    args = dict(bucket=BUCKET, access_key="testing", secret_key="testing", region="us-east-1")
    args.update(kw)
    return st.S3Storage(**args)


def jpeg() -> bytes:
    b = io.BytesIO()
    Image.new("RGB", (8, 8), (30, 90, 40)).save(b, "JPEG")
    return b.getvalue()


# ------------------------------------------------------------------ choosing the backend
def test_auto_uses_s3_only_when_a_bucket_is_configured(tmp_path):
    assert isinstance(st.build_storage(Settings(storage_dir=str(tmp_path))), st.LocalStorage)
    s = st.build_storage(Settings(storage_dir=str(tmp_path), s3_bucket=BUCKET))
    assert isinstance(s, st.S3Storage) and s.bucket == BUCKET
    # explicit choices still win
    assert isinstance(st.build_storage(Settings(storage_dir=str(tmp_path), storage_backend="local", s3_bucket=BUCKET)),
                      st.LocalStorage)
    with pytest.raises(st.StorageError):
        st.build_storage(Settings(storage_dir=str(tmp_path), storage_backend="s3"))  # s3 without a bucket


@pytest.mark.parametrize("endpoint,region", [
    ("https://0123abcd.r2.cloudflarestorage.com", "auto"),
    ("https://s3.us-west-004.backblazeb2.com", "us-west-004"),
    ("https://s3.eu-central-003.backblazeb2.com/", "eu-central-003"),
    ("https://s3.sa-east-1.amazonaws.com", "sa-east-1"),
    ("http://localhost:9000", "us-east-1"),
    ("", None),
])
def test_region_is_inferred_from_the_endpoint(endpoint, region):
    assert st.infer_region(endpoint) == region


def test_explicit_region_wins():
    assert make_s3(endpoint_url="https://s3.us-west-004.backblazeb2.com", region="eu-central-003").region == \
        "eu-central-003"


def test_endpoint_without_scheme_is_accepted():
    assert make_s3(endpoint_url="s3.us-west-004.backblazeb2.com").endpoint_url == \
        "https://s3.us-west-004.backblazeb2.com"


# ------------------------------------------------------------------ S3 behaviour
def test_s3_put_get_roundtrip(s3):
    s = make_s3()
    key = s.put(b"\x89PNGdata", "image/png", ".png")
    assert key.startswith("uploads/") and key.endswith(".png")
    assert s.get(key) == b"\x89PNGdata"
    head = boto3.client("s3", region_name="us-east-1").head_object(Bucket=BUCKET, Key=key)
    assert head["ContentType"] == "image/png"


def test_missing_object_is_not_found(s3):
    with pytest.raises(st.NotFound):
        make_s3().get("uploads/nope.jpg")


def test_legacy_local_files_are_still_served(s3, tmp_path):
    """Photos saved on disk before switching to S3 keep working (and can be copied with the migration script)."""
    (tmp_path / "old.jpg").write_bytes(b"old photo")
    assert make_s3(fallback_dir=str(tmp_path)).get("old.jpg") == b"old photo"


def test_unreachable_or_wrong_bucket_raises_storage_error(s3):
    s = make_s3(bucket="does-not-exist")
    with pytest.raises(st.StorageError):
        s.put(b"x", "image/jpeg", ".jpg")
    with pytest.raises(st.StorageError):
        s.get("uploads/x.jpg")


def test_check_reports_connection(s3):
    ok = make_s3().check()
    assert ok["ok"] is True
    bad = make_s3(bucket="does-not-exist").check()
    assert bad["ok"] is False and bad["detail"]


def test_describe_never_exposes_secrets():
    d = make_s3(endpoint_url="https://0123abcd.r2.cloudflarestorage.com", secret_key="super-secret").describe()
    assert d["backend"] == "s3" and d["persistent"] is True and d["bucket"] == BUCKET
    assert "super-secret" not in repr(d) and "testing" not in repr(d)


def test_local_storage_on_render_warns_about_ephemeral_disk(tmp_path, monkeypatch):
    monkeypatch.setenv("RENDER", "true")
    d = st.LocalStorage(str(tmp_path)).describe()
    assert d["backend"] == "local" and d["persistent"] is False and "S3" in d["warning"]
    monkeypatch.delenv("RENDER")
    assert st.LocalStorage(str(tmp_path)).describe()["warning"] is None


def test_local_missing_file_is_not_found(tmp_path):
    with pytest.raises(st.NotFound):
        st.LocalStorage(str(tmp_path)).get("nope.jpg")


# ------------------------------------------------------------------ through the API
def test_api_photos_live_in_the_bucket_and_survive_a_restart(s3, monkeypatch):
    bucket_storage = make_s3()
    monkeypatch.setattr(field, "get_storage", lambda: bucket_storage)
    with TestClient(app) as c:
        tok = c.post("/api/auth/register", json={"username": "s3_user", "password": "secret1"}).json()["token"]
        h = {"Authorization": f"Bearer {tok}"}
        o = c.post("/api/observations", headers=h, json={"taxon_name": "Polylepis", "lat": -13.5, "lon": -71.9,
                                                         "coordinate_privacy": "public"}).json()
        up = c.post(f"/api/observations/{o['id']}/photos", headers=h,
                    files={"file": ("p.jpg", jpeg(), "image/jpeg")}).json()
        keys = [x["Key"] for x in boto3.client("s3", region_name="us-east-1")
                .list_objects_v2(Bucket=BUCKET)["Contents"]]
        assert any(k.startswith("uploads/") for k in keys)

        # a new container (Render restart) gets a fresh client and an empty disk: the photo is still there
        monkeypatch.setattr(field, "get_storage", lambda: make_s3())
        r = c.get(up["url"])
        assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
        assert "max-age" in r.headers.get("cache-control", "")

        # an object deleted from the bucket is a 404, not a server error
        boto3.client("s3", region_name="us-east-1").delete_object(Bucket=BUCKET, Key=[k for k in keys if
                                                                                      k.startswith("uploads/")][0])
        assert c.get(up["url"]).status_code == 404

        # a broken bucket configuration is reported clearly (503), uploads are refused without data loss
        monkeypatch.setattr(field, "get_storage", lambda: make_s3(bucket="does-not-exist"))
        bad = c.post(f"/api/observations/{o['id']}/photos", headers=h, files={"file": ("p.jpg", jpeg(), "image/jpeg")})
        assert bad.status_code == 503 and "storage" in bad.json()["detail"].lower()


def test_sources_report_storage_without_touching_the_network():
    with TestClient(app) as c:
        s = c.get("/api/sources").json()["storage"]
        assert s["backend"] in ("local", "s3") and "secret" not in repr(s).lower()


# ------------------------------------------------------------------ migration of existing local files
def test_migration_copies_local_files_once(s3, tmp_path):
    from scripts.migrate_photos_to_s3 import migrate

    (tmp_path / "a.jpg").write_bytes(b"A")
    (tmp_path / "b.m4a").write_bytes(b"B")
    keys = ["a.jpg", "b.m4a", "gone.jpg", "uploads/already.jpg"]
    target = make_s3()
    boto3.client("s3", region_name="us-east-1").put_object(Bucket=BUCKET, Key="uploads/already.jpg", Body=b"C")
    report = migrate(keys, st.LocalStorage(str(tmp_path)), target)
    assert report == {"copied": 2, "already_in_bucket": 1, "missing_locally": 1}
    assert target.get("a.jpg") == b"A" and target.get("b.m4a") == b"B"
    assert migrate(keys, st.LocalStorage(str(tmp_path)), target)["copied"] == 0  # idempotent


# ------------------------------------------------------------------ iNaturalist submission reads photos first
def test_inat_submit_sends_nothing_when_storage_is_down(s3, monkeypatch):
    from app.db import SessionLocal
    from app.models import ExternalAccount
    from app.services import hub

    calls = []

    async def api_jwt(token):
        return "jwt"

    async def create_observation(jwt, payload):
        calls.append("create")
        return {"id": 999}

    async def upload_photo(jwt, oid, filename, content, ctype):
        calls.append(("photo", content[:2]))

    monkeypatch.setattr(hub.inat, "api_jwt", api_jwt)
    monkeypatch.setattr(hub.inat, "create_observation", create_observation)
    monkeypatch.setattr(hub.inat, "upload_photo", upload_photo)
    bucket = make_s3()
    monkeypatch.setattr(field, "get_storage", lambda: bucket)
    with TestClient(app) as c:
        tok = c.post("/api/auth/register", json={"username": "inat_s3", "password": "secret1"}).json()["token"]
        h = {"Authorization": f"Bearer {tok}"}
        uid = c.get("/api/auth/me", headers=h).json()["id"]
        with SessionLocal() as db:
            db.add(ExternalAccount(user_id=uid, provider="inaturalist", access_token="t"))
            db.commit()
        o = c.post("/api/observations", headers=h, json={"taxon_name": "Polylepis", "lat": -13.5, "lon": -71.9}).json()
        c.post(f"/api/observations/{o['id']}/photos", headers=h, files={"file": ("p.jpg", jpeg(), "image/jpeg")})

        monkeypatch.setattr(field, "get_storage", lambda: make_s3(bucket="does-not-exist"))
        r = c.post(f"/api/observations/{o['id']}/inat-submit", headers=h, json={"consent": True})
        assert r.status_code == 503 and calls == []  # no half-published record on iNaturalist

        monkeypatch.setattr(field, "get_storage", lambda: bucket)
        r = c.post(f"/api/observations/{o['id']}/inat-submit", headers=h, json={"consent": True})
        assert r.status_code == 200 and calls == ["create", ("photo", b"\xff\xd8")]
