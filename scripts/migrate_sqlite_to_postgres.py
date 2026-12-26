r"""Migre les donnees de la base SQLite locale vers PostgreSQL.

Usage (PowerShell) :
    $env:DATABASE_URL = "postgresql://user:motdepasse@hote/base?sslmode=require"
    .\.venv\Scripts\python.exe scripts\migrate_sqlite_to_postgres.py

Options :
    --source  chemin de la base SQLite (defaut : instance/lushi_foods.db)
    --uploads dossier des images locales (defaut : instance/uploads)

Le script est idempotent : il peut etre relance sans creer de doublons
(upsert sur les cles primaires). Il cree d'abord le schema PostgreSQL si
besoin, copie les tables dans l'ordre des dependances, cale les sequences
d'identifiants, copie les images referencees dans media_files puis affiche
un recapitulatif source/cible par table.
"""

import argparse
import mimetypes
import os
import sqlite3
import sys
from datetime import datetime, timezone

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import database  # noqa: E402

# Ordre de copie compatible avec les cles etrangeres + cle primaire cible.
TABLES = [
    ("users", ["id"]),
    ("plans", ["code"]),
    ("subscriptions", ["id"]),
    ("admin_settings", ["id"]),
    ("admin_audit_log", ["id"]),
    ("site_stats_daily", ["day"]),
    ("site_stats_visitors", ["day", "visitor_hash"]),
    ("restaurants", ["id"]),
    ("subscription_payments", ["id"]),
    ("menu_items", ["id"]),
    ("orders", ["id"]),
    ("order_items", ["id"]),
    ("menu_item_sizes", ["id"]),
    ("menu_item_extras", ["id"]),
    ("notifications", ["id"]),
    ("login_attempts", ["id"]),
]
ID_TABLES = [
    "users",
    "subscriptions",
    "admin_audit_log",
    "restaurants",
    "subscription_payments",
    "menu_items",
    "orders",
    "order_items",
    "menu_item_sizes",
    "menu_item_extras",
    "notifications",
    "login_attempts",
]


def _sqlite_columns(conn, table):
    return [row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()]


def _pg_columns(db, table):
    rows = db.execute(
        """SELECT column_name FROM information_schema.columns
           WHERE table_schema = current_schema() AND table_name = ?
           ORDER BY ordinal_position""",
        (table,),
    ).fetchall()
    return [row["column_name"] for row in rows]


def _sqlite_count(conn, table):
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def _now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _copy_table(db, source, table, pk_cols):
    source_cols = _sqlite_columns(source, table)
    target_cols = _pg_columns(db, table)
    if not target_cols:
        print(f"[ATTENTION] table absente cote PostgreSQL : {table}")
        return 0
    cols = [c for c in source_cols if c in target_cols]
    ignored = [c for c in source_cols if c not in target_cols]
    if ignored:
        print(f"[INFO] {table} : colonnes source ignorees (absentes cible) : {ignored}")
    if not cols:
        return 0
    rows = source.execute(f"SELECT {', '.join(cols)} FROM {table}").fetchall()
    if not rows:
        return 0
    quoted_cols = ", ".join(cols)
    placeholders = ", ".join("?" for _ in cols)
    updatable = [c for c in cols if c not in pk_cols]
    conflict = ", ".join(pk_cols)
    if updatable:
        updates = ", ".join(f"{c} = excluded.{c}" for c in updatable)
        sql = (
            f"INSERT INTO {table} ({quoted_cols}) VALUES ({placeholders}) "
            f"ON CONFLICT ({conflict}) DO UPDATE SET {updates}"
        )
    else:
        sql = (
            f"INSERT INTO {table} ({quoted_cols}) VALUES ({placeholders}) "
            f"ON CONFLICT ({conflict}) DO NOTHING"
        )
    for row in rows:
        db.execute(sql, tuple(row))
    return len(rows)


def _sync_media(db, source, uploads_dir):
    keys = []
    for table in ("menu_items", "menu_item_extras"):
        try:
            rows = source.execute(
                f"SELECT image_filename FROM {table} WHERE image_filename IS NOT NULL AND image_filename <> ''"
            ).fetchall()
        except sqlite3.Error:
            rows = []
        for row in rows:
            key = row[0]
            if key and key not in keys:
                keys.append(key)
    copied = 0
    missing = []
    now = _now_iso()
    for key in keys:
        path = os.path.join(uploads_dir, os.path.basename(key))
        if not os.path.isfile(path):
            missing.append(key)
            continue
        with open(path, "rb") as fh:
            data = fh.read()
        content_type = mimetypes.guess_type(key)[0] or "application/octet-stream"
        db.execute(
            """INSERT INTO media_files
                   (storage_key, content_type, size_bytes, content, created_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT (storage_key) DO UPDATE SET
                   content_type = excluded.content_type,
                   size_bytes = excluded.size_bytes,
                   content = excluded.content""",
            (key, content_type, len(data), data, now),
        )
        copied += 1
    if missing:
        print(f"[ATTENTION] {len(missing)} image(s) referencee(s) mais absente(s) de {uploads_dir}")
    return len(keys), copied


def _sync_sequences(db):
    for table in ID_TABLES:
        db.execute(
            f"""SELECT setval(
                    pg_get_serial_sequence('{table}', 'id'),
                    COALESCE(MAX(id), 1),
                    MAX(id) IS NOT NULL
                ) FROM {table}"""
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source", default=os.path.join(BASE_DIR, "instance", "lushi_foods.db")
    )
    parser.add_argument(
        "--uploads", default=os.path.join(BASE_DIR, "instance", "uploads")
    )
    args = parser.parse_args()

    if not database.is_postgres():
        print(
            "DATABASE_URL PostgreSQL manquant : definissez-le avant de lancer la migration."
        )
        return 1
    if not os.path.isfile(args.source):
        print(f"Base SQLite source introuvable : {args.source}")
        return 1

    # Importe l'application pour creer/mettre a niveau le schema PostgreSQL
    # (init_db utilise DATABASE_URL). Aucune ecriture n'est faite dans SQLite.
    import app as lushi  # noqa: E402

    with lushi.app.app_context():
        lushi.init_db()

    source = sqlite3.connect(args.source)
    source.row_factory = sqlite3.Row
    db = database.connect_postgres()
    try:
        copied = {}
        for table, pk_cols in TABLES:
            try:
                source_count = _sqlite_count(source, table)
            except sqlite3.Error:
                source_count = 0
            if source_count:
                copied[table] = _copy_table(db, source, table, pk_cols)
            else:
                copied[table] = 0

        keys, media_copied = _sync_media(db, source, args.uploads)
        db.commit()
        _sync_sequences(db)
        db.commit()

        print("\nRecapitulatif migration SQLite -> PostgreSQL")
        print(f"{'table':<24} {'source':>8} {'copiees':>8} {'cible':>8}")
        all_ok = True
        for table, _pk in TABLES:
            source_count = _sqlite_count(source, table)
            target_count = db.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
            flag = "OK" if target_count >= source_count else "DIFF"
            if target_count < source_count:
                all_ok = False
            print(f"{table:<24} {source_count:>8} {copied.get(table, 0):>8} {target_count:>8}  {flag}")
        target_media = db.execute("SELECT COUNT(*) AS n FROM media_files").fetchone()["n"]
        print(f"{'media_files':<24} {keys:>8} {media_copied:>8} {target_media:>8}")
        print(f"\nImages referencees : {keys}, copiees : {media_copied}")
        print("Migration terminee." if all_ok else "Migration terminee avec des ecarts (voir DIFF).")
        return 0 if all_ok else 2
    except Exception as exc:
        db.rollback()
        print(f"Echec migration : {exc}")
        return 1
    finally:
        try:
            db.close()
        except Exception:
            pass
        source.close()


if __name__ == "__main__":
    raise SystemExit(main())
