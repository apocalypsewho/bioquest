"""Copy photos and audio saved on the server's disk to the S3-compatible bucket.

Files keep their keys, so the database does not change. Run it once after setting the BIOQUEST_S3_*
variables on a server whose disk still has the files (for example the Docker install, whose backend/data
folder keeps them). It is safe to run again: files already in the bucket are skipped.

On Render's free plan there is nothing to copy: its disk is erased on every restart, including the one
that applies the new variables.

Usage (from backend/):  python scripts/migrate_photos_to_s3.py [--dry-run]
"""
from __future__ import annotations

import argparse
import mimetypes
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.services.storage import LocalStorage, S3Storage  # noqa: E402


def migrate(keys, source: LocalStorage, target: S3Storage, content_types: dict | None = None,
            dry_run: bool = False) -> dict:
    report = {"copied": 0, "already_in_bucket": 0, "missing_locally": 0}
    for key in keys:
        if target.exists(key):
            report["already_in_bucket"] += 1
        elif not source.exists(key):
            report["missing_locally"] += 1
        else:
            if not dry_run:
                ctype = (content_types or {}).get(key) or mimetypes.guess_type(key)[0] or "application/octet-stream"
                target.put_key(key, source.get(key), ctype)
            report["copied"] += 1
    return report


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dry-run", action="store_true", help="only report what would be copied")
    args = ap.parse_args()

    from sqlalchemy import select

    from app.config import get_settings
    from app.db import SessionLocal
    from app.models import Photo
    from app.services.storage import get_storage

    target = get_storage()
    if not isinstance(target, S3Storage):
        print("No bucket configured: set BIOQUEST_S3_BUCKET (and the other BIOQUEST_S3_* variables) first.")
        return 1
    check = target.check()
    if not check["ok"]:
        print(f"The bucket is not usable: {check['detail']}")
        return 1
    with SessionLocal() as db:
        rows = db.execute(select(Photo.storage_key, Photo.content_type)).all()
    report = migrate([k for k, _ in rows], LocalStorage(get_settings().storage_dir), target,
                     content_types=dict(rows), dry_run=args.dry_run)
    verb = "Would copy" if args.dry_run else "Copied"
    print(f"{verb} {report['copied']} file(s) to '{target.bucket}'; {report['already_in_bucket']} already there; "
          f"{report['missing_locally']} not found on this disk.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
