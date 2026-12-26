"""Stockage des images (plats et ingredients).

Deux backends, selectionnes par ``STORAGE_BACKEND`` ou automatiquement :

- ``local`` : fichiers sur disque dans ``UPLOAD_FOLDER`` (SQLite/local, tests).
- ``database`` : contenu stocke dans la table ``media_files`` PostgreSQL
  (obligatoire sur Vercel ou le disque est ephemere et en lecture seule).
  La base ne contient alors que des cles/uuid, jamais de chemin absolu.
"""

import mimetypes
import os


def backend():
    explicit = os.environ.get("STORAGE_BACKEND", "").strip().lower()
    if explicit in ("local", "disk", "filesystem"):
        return "local"
    if explicit in ("database", "db", "postgres", "postgresql"):
        return "database"
    import database

    return "database" if database.is_postgres() else "local"


def is_database():
    return backend() == "database"


def _db():
    # Import tardif pour eviter un import circulaire au chargement de app.py.
    from app import get_db

    return get_db()


def _now_iso():
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _guess_content_type(key, file_storage=None):
    if file_storage is not None:
        mimetype = getattr(file_storage, "mimetype", None)
        if mimetype:
            return mimetype
    guessed = mimetypes.guess_type(key or "")[0]
    return guessed or "application/octet-stream"


def save(file_storage, key, upload_folder, content_type=None):
    """Enregistre un fichier sous la cle ``key`` (uuid + extension)."""
    if backend() == "local":
        os.makedirs(upload_folder, exist_ok=True)
        file_storage.save(os.path.join(upload_folder, key))
        return key
    data = file_storage.read()
    if isinstance(data, str):
        data = data.encode("utf-8")
    content_type = content_type or _guess_content_type(key, file_storage)
    db = _db()
    db.execute(
        """INSERT INTO media_files
               (storage_key, content_type, size_bytes, content, created_at)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT (storage_key) DO UPDATE SET
               content_type = excluded.content_type,
               size_bytes = excluded.size_bytes,
               content = excluded.content""",
        (key, content_type, len(data), data, _now_iso()),
    )
    return key


def exists(key, upload_folder):
    if not key:
        return False
    if backend() == "local":
        return os.path.isfile(os.path.join(upload_folder, key))
    row = _db().execute(
        "SELECT 1 FROM media_files WHERE storage_key = ?", (key,)
    ).fetchone()
    return row is not None


def read(key, upload_folder):
    """Retourne le contenu binaire ou ``None`` si absent."""
    if not key:
        return None
    if backend() == "local":
        path = os.path.join(upload_folder, key)
        if not os.path.isfile(path):
            return None
        with open(path, "rb") as fh:
            return fh.read()
    row = _db().execute(
        "SELECT content FROM media_files WHERE storage_key = ?", (key,)
    ).fetchone()
    if row is None:
        return None
    return bytes(row["content"])


def delete(key, upload_folder):
    if not key:
        return
    if backend() == "local":
        try:
            path = os.path.join(upload_folder, key)
            if os.path.exists(path):
                os.remove(path)
        except OSError:
            pass
        return
    _db().execute("DELETE FROM media_files WHERE storage_key = ?", (key,))


def content_type(key):
    if backend() == "local":
        return mimetypes.guess_type(key or "")[0] or "application/octet-stream"
    row = _db().execute(
        "SELECT content_type FROM media_files WHERE storage_key = ?", (key,)
    ).fetchone()
    if row is not None and row["content_type"]:
        return row["content_type"]
    return mimetypes.guess_type(key or "")[0] or "application/octet-stream"
