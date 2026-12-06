"""Database and upload backups for WorkTap (`flask --app app backup-db`).

- SQLite: an online copy through SQLite's backup API, gzip-compressed.
- PostgreSQL: `pg_dump --format=custom` (restore with `pg_restore`). Needs the
  PostgreSQL client tools; the Docker image includes them. Set PG_DUMP to the
  binary's path if it isn't on PATH.
- Uploads (ID documents, licences): a .tar.gz of instance/uploads.

Old backups beyond `keep` are deleted. Backups hold personal data and
government IDs: keep them on encrypted storage and copy them off the server.
"""

import gzip
import os
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
from datetime import datetime, timezone

from sqlalchemy.engine import make_url

DB_PREFIX = "worktap-db-"
UPLOADS_PREFIX = "worktap-uploads-"


def _timestamp():
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")


def backup_sqlite(database_path, dest_dir, stamp):
    target = os.path.join(dest_dir, f"{DB_PREFIX}{stamp}.sqlite3.gz")
    fd, temp_path = tempfile.mkstemp(suffix=".sqlite3", dir=dest_dir)
    os.close(fd)
    try:
        source = sqlite3.connect(database_path)
        copy = sqlite3.connect(temp_path)
        with copy:
            source.backup(copy)  # consistent snapshot even while the app is writing
        copy.close()
        source.close()
        with open(temp_path, "rb") as raw, gzip.open(target, "wb") as compressed:
            shutil.copyfileobj(raw, compressed)
    finally:
        os.remove(temp_path)
    return target


def backup_postgres(url, dest_dir, stamp):
    target = os.path.join(dest_dir, f"{DB_PREFIX}{stamp}.dump")
    command = [
        os.environ.get("PG_DUMP", "pg_dump"), "--format=custom", "--no-owner", "--file", target,
        "--host", url.host or "localhost", "--port", str(url.port or 5432),
        "--username", url.username or "postgres", url.database,
    ]
    env = dict(os.environ)
    if url.password:
        env["PGPASSWORD"] = url.password  # not on the command line, where `ps` could show it
    try:
        subprocess.run(command, check=True, env=env, capture_output=True, text=True)
    except FileNotFoundError as error:
        raise RuntimeError("pg_dump not found: install the PostgreSQL client tools or set PG_DUMP.") from error
    except subprocess.CalledProcessError as error:
        if os.path.exists(target):
            os.remove(target)
        raise RuntimeError(f"pg_dump failed: {error.stderr.strip()}") from error
    return target


def backup_uploads(upload_dir, dest_dir, stamp):
    target = os.path.join(dest_dir, f"{UPLOADS_PREFIX}{stamp}.tar.gz")
    with tarfile.open(target, "w:gz") as archive:
        if os.path.isdir(upload_dir):
            archive.add(upload_dir, arcname="uploads")
    return target


def prune(dest_dir, prefix, keep):
    """Delete all but the newest `keep` backups with this prefix."""
    names = sorted(name for name in os.listdir(dest_dir) if name.startswith(prefix))
    removed = []
    for name in names[:-keep] if keep > 0 else []:
        os.remove(os.path.join(dest_dir, name))
        removed.append(name)
    return removed


def run_backup(database_uri, upload_dir, dest_dir, keep=14, include_uploads=True):
    """Back up the database (and uploads); returns (created paths, removed names)."""
    os.makedirs(dest_dir, exist_ok=True)
    stamp = _timestamp()
    url = make_url(database_uri)
    created = []
    if url.get_backend_name() == "sqlite":
        if not url.database or url.database == ":memory:":
            raise RuntimeError("Cannot back up an in-memory database.")
        created.append(backup_sqlite(url.database, dest_dir, stamp))
    elif url.get_backend_name() == "postgresql":
        created.append(backup_postgres(url, dest_dir, stamp))
    else:
        raise RuntimeError(f"Backups are not supported for {url.get_backend_name()}.")
    if include_uploads:
        created.append(backup_uploads(upload_dir, dest_dir, stamp))
    removed = prune(dest_dir, DB_PREFIX, keep) + prune(dest_dir, UPLOADS_PREFIX, keep)
    return created, removed
