"""Acces base de donnees : SQLite (local/tests) ou PostgreSQL (production).

- Sans ``DATABASE_URL`` (ou avec ``sqlite:///...``), l'application utilise
  SQLite exactement comme avant (``sqlite3.Connection`` natif).
- Avec ``DATABASE_URL=postgresql://...`` (Neon, PostgreSQL...), ``connect()``
  renvoie un adaptateur fin qui expose la meme interface que ``sqlite3``
  (execute/executemany/executescript, rows indexables par nom ou position,
  lastrowid, rowcount, commit/rollback/close).
- Compatible PgBouncer en mode transaction : aucune session persistante, pas
  de requetes ``SET``, statements prepares desactives (``prepare_threshold``).
"""

import os
import re
import sqlite3
from datetime import date, datetime

# Version du schema PostgreSQL (a incrementer si le schema change).
PG_SCHEMA_VERSION = "5"

# Cle d'arbitrage pour l'initialisation concurrente du schema.
PG_LOCK_KEY = 823542001

# Tables dont la colonne id est auto-generee (pour RETURNING id).
_TABLES_WITH_ID = {
    "users",
    "subscriptions",
    "admin_settings",
    "admin_audit_log",
    "restaurants",
    "subscription_payments",
    "menu_items",
    "orders",
    "order_items",
    "menu_item_sizes",
    "menu_item_extras",
    "notifications",
    "notification_deliveries",
    "push_subscriptions",
    "login_attempts",
    "media_files",
}


def database_url():
    """URL de base configuree (DATABASE_URL, repli POSTGRES_URL)."""
    return (os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL") or "").strip()


def is_postgres(url=None):
    url = (url if url is not None else database_url()).strip().lower()
    return url.startswith("postgres://") or url.startswith("postgresql://")


def sqlite_path(default_path, url=None):
    """Chemin SQLite : ``sqlite:///...`` si fourni, sinon le chemin par defaut."""
    url = (url if url is not None else database_url()).strip()
    if not url:
        return default_path
    if url.startswith("sqlite:///"):
        return url[len("sqlite:///") :]
    if url.startswith("sqlite://"):
        return url[len("sqlite://") :]
    if url.startswith("file:"):
        return url
    return default_path


class Row:
    """Ligne compatible avec ``sqlite3.Row`` (acces par nom, position, dict())."""

    __slots__ = ("_columns", "_values", "_index")

    def __init__(self, columns, values):
        self._columns = tuple(columns)
        self._values = tuple(values)
        self._index = dict(zip(self._columns, self._values))

    def __getitem__(self, key):
        if isinstance(key, (int, slice)):
            return self._values[key]
        try:
            return self._index[key]
        except KeyError:
            raise IndexError(f"No item with key {key!r}") from None

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)

    def __contains__(self, key):
        return key in self._index

    def keys(self):
        return list(self._columns)

    def __repr__(self):
        return f"Row({self._index!r})"

    def __eq__(self, other):
        if isinstance(other, Row):
            return self._values == other._values
        if isinstance(other, dict):
            return self._index == other
        return NotImplemented


def _import_psycopg():
    try:
        import psycopg
    except ImportError as exc:  # pragma: no cover - depend de l'environnement
        raise RuntimeError(
            "psycopg est requis pour DATABASE_URL PostgreSQL : "
            "installez requirements.txt (psycopg[binary])."
        ) from exc
    return psycopg


def _map_error(exc):
    """Convertit une erreur psycopg en exception sqlite3 (compatible app)."""
    psycopg = _import_psycopg()
    if isinstance(exc, (psycopg.IntegrityError,)):
        return sqlite3.IntegrityError(str(exc))
    if isinstance(exc, (psycopg.OperationalError, psycopg.InterfaceError)):
        return sqlite3.OperationalError(str(exc))
    if isinstance(exc, psycopg.ProgrammingError):
        return sqlite3.ProgrammingError(str(exc))
    return sqlite3.DatabaseError(str(exc))


def _adapt_value(value):
    """Adapte les valeurs Python aux types PostgreSQL (comme SQLite)."""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, date):
        return value.isoformat()
    return value


def _normalize_params(params):
    if params is None:
        return None
    if isinstance(params, dict):
        return {key: _adapt_value(value) for key, value in params.items()}
    params = tuple(_adapt_value(value) for value in params)
    return params if params else None


def _split_statements(script):
    """Decoupe un script SQL en instructions (respecte chaines et commentaires)."""
    statements = []
    current = []
    i = 0
    n = len(script)
    in_single = False
    in_line_comment = False
    in_block_comment = False
    while i < n:
        ch = script[i]
        nxt = script[i + 1] if i + 1 < n else ""
        if in_line_comment:
            if ch == "\n":
                in_line_comment = False
                current.append(ch)
            i += 1
            continue
        if in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                i += 2
            else:
                i += 1
            continue
        if in_single:
            current.append(ch)
            if ch == "'":
                if nxt == "'":
                    current.append(nxt)
                    i += 2
                    continue
                in_single = False
            i += 1
            continue
        if ch == "'":
            in_single = True
            current.append(ch)
            i += 1
            continue
        if ch == "-" and nxt == "-":
            in_line_comment = True
            i += 2
            continue
        if ch == "/" and nxt == "*":
            in_block_comment = True
            i += 2
            continue
        if ch == ";":
            stmt = "".join(current).strip()
            if stmt:
                statements.append(stmt)
            current = []
            i += 1
            continue
        current.append(ch)
        i += 1
    stmt = "".join(current).strip()
    if stmt:
        statements.append(stmt)
    return statements


def _translate_insert(sql, params):
    """Traduit les specificites SQLite d'un ordre SQL vers PostgreSQL."""
    text = sql.strip()
    while text.endswith(";"):
        text = text[:-1].rstrip()

    # INSERT OR IGNORE -> INSERT ... ON CONFLICT DO NOTHING
    insert_or_ignore = bool(
        re.match(r"(?is)^\s*INSERT\s+OR\s+IGNORE\s+INTO\b", text)
    )
    if insert_or_ignore:
        text = re.sub(
            r"(?is)^(\s*)INSERT\s+OR\s+IGNORE\s+INTO\b",
            r"\1INSERT INTO",
            text,
            count=1,
        )

    # ORDER BY name COLLATE NOCASE (SQLite) -> LOWER(name)
    text = re.sub(
        r"(?i)([A-Za-z_][\w.]*)\s+COLLATE\s+NOCASE\b", r"LOWER(\1)", text
    )

    # date('now') -> texte AAAA-MM-JJ (comme SQLite)
    text = re.sub(
        r"(?i)\bdate\(\s*'now'\s*\)", "to_char(CURRENT_DATE, 'YYYY-MM-DD')", text
    )

    returning_added = False
    if re.match(r"(?is)^\s*INSERT\s+INTO\b", text):
        match = re.match(r"(?is)^\s*INSERT\s+INTO\s+([A-Za-z_][\w]*)\b", text)
        table = match.group(1).lower() if match else ""
        if insert_or_ignore and not re.search(r"(?is)\bON\s+CONFLICT\b", text):
            text += " ON CONFLICT DO NOTHING"
        if table in _TABLES_WITH_ID and not re.search(r"(?is)\bRETURNING\b", text):
            text += " RETURNING id"
            returning_added = True

    # Placeholders ? -> %s et echappement des % litteraux si parametres.
    has_params = params is not None
    out = []
    i = 0
    n = len(text)
    in_single = False
    while i < n:
        ch = text[i]
        if ch == "'":
            out.append(ch)
            if in_single and i + 1 < n and text[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            in_single = not in_single
            i += 1
            continue
        if not in_single and ch == "?":
            out.append("%s")
        elif ch == "%" and has_params:
            out.append("%%")
        else:
            out.append(ch)
        i += 1
    return "".join(out), returning_added


class _EmptyCursor:
    """Curseur factice (PRAGMA sans effet ou requete sans resultat)."""

    def __init__(self, rows=None, rowcount=0, lastrowid=None):
        self._rows = list(rows or [])
        self._index = 0
        self.rowcount = rowcount
        self.lastrowid = lastrowid
        self.description = None

    def fetchone(self):
        if self._index >= len(self._rows):
            return None
        row = self._rows[self._index]
        self._index += 1
        return row

    def fetchall(self):
        rows = self._rows[self._index :]
        self._index = len(self._rows)
        return list(rows)

    def fetchmany(self, size=1):
        rows = self._rows[self._index : self._index + size]
        self._index += len(rows)
        return list(rows)

    def __iter__(self):
        return self

    def __next__(self):
        row = self.fetchone()
        if row is None:
            raise StopIteration
        return row

    def close(self):
        pass


class PostgresCursor:
    """Curseur psycopg expose comme un curseur sqlite3."""

    def __init__(self, raw, lastrowid=None, prefetched_rows=None, rowcount=None, columns=None):
        self._raw = raw
        self._lastrowid = lastrowid
        self._rows = list(prefetched_rows or [])
        self._index = 0
        self._rowcount = rowcount
        self._columns = list(columns or [])
        self._closed = False

    @property
    def lastrowid(self):
        return self._lastrowid

    @property
    def rowcount(self):
        if self._rowcount is not None:
            return self._rowcount
        return getattr(self._raw, "rowcount", -1)

    @property
    def description(self):
        return getattr(self._raw, "description", None)

    def _convert(self, raw_row):
        return Row(self._columns, raw_row) if raw_row is not None else None

    def fetchone(self):
        if self._index < len(self._rows):
            row = self._rows[self._index]
            self._index += 1
            return row
        if self._rows:
            return None
        raw_row = self._raw.fetchone()
        return self._convert(raw_row)

    def fetchall(self):
        if self._rows:
            rows = self._rows[self._index :]
            self._index = len(self._rows)
            return list(rows)
        return [self._convert(r) for r in self._raw.fetchall()]

    def fetchmany(self, size=1):
        if self._rows:
            rows = self._rows[self._index : self._index + size]
            self._index += len(rows)
            return rows
        return [self._convert(r) for r in self._raw.fetchmany(size)]

    def __iter__(self):
        return self

    def __next__(self):
        row = self.fetchone()
        if row is None:
            raise StopIteration
        return row

    def close(self):
        if not self._closed:
            self._closed = True
            self._raw.close()


def _pragma_statement(sql):
    match = re.match(r"(?is)^\s*PRAGMA\s+([A-Za-z_]\w*)\s*(?:=\s*(\S+))?\s*;?\s*$", sql)
    if not match:
        return None
    name = match.group(1).lower()
    value = match.group(2)
    return name, value


class PostgresConnection:
    """Adaptateur psycopg3 avec l'API sqlite3 utilisee par l'application."""

    def __init__(self, raw, url=None):
        self._raw = raw
        self._url = url

    def execute(self, sql, params=None):
        params = _normalize_params(params)
        pragma = _pragma_statement(sql)
        if pragma is not None:
            name, value = pragma
            if name == "foreign_keys":
                # PostgreSQL applique toujours les cles etrangeres.
                return _EmptyCursor()
            if name == "table_info":
                # Syntaxe PRAGMA table_info(table) sans parentheses.
                match = re.match(
                    r"(?is)^\s*PRAGMA\s+table_info\s*\(\s*([A-Za-z_]\w*)\s*\)\s*;?\s*$",
                    sql,
                )
                if match:
                    return self._table_info(match.group(1))
            if name == "table_info":
                return _EmptyCursor()
            if name in ("journal_mode", "busy_timeout"):
                return _EmptyCursor()

        # Syntaxe PRAGMA table_info(table) (avec parentheses).
        match = re.match(
            r"(?is)^\s*PRAGMA\s+table_info\s*\(\s*([A-Za-z_]\w*)\s*\)\s*;?\s*$", sql
        )
        if match:
            return self._table_info(match.group(1))

        # Introspection sqlite_master utilisee par les anciennes migrations.
        lower = sql.lower()
        if "sqlite_master" in lower and "type = 'table'" in lower:
            if "select 1" in lower:
                table = params[0] if params else ""
                return self.execute(
                    """SELECT 1 FROM information_schema.tables
                       WHERE table_schema = current_schema()
                         AND table_type = 'BASE TABLE'
                         AND table_name = ?""",
                    (table,),
                )
            # SELECT sql ... : pas de DDL SQLite equivalent, retourne NULL.
            return _EmptyCursor(rows=[Row(("sql",), (None,))], rowcount=1)

        try:
            text, returning_added = _translate_insert(sql, params)
            raw_cursor = self._raw.cursor()
            if params is None:
                raw_cursor.execute(text)
            else:
                raw_cursor.execute(text, params)
            columns = []
            if raw_cursor.description:
                columns = [col.name for col in raw_cursor.description]
            lastrowid = None
            if returning_added:
                row = raw_cursor.fetchone()
                lastrowid = row[0] if row is not None else None
                return PostgresCursor(
                    raw_cursor,
                    lastrowid=lastrowid,
                    prefetched_rows=[],
                    rowcount=1 if row is not None else 0,
                    columns=columns,
                )
            return PostgresCursor(raw_cursor, columns=columns)
        except Exception as exc:
            mapped = _map_error(exc)
            if mapped is exc:
                raise
            raise mapped from exc

    def _table_info(self, table):
        try:
            cursor = self.execute(
                """SELECT column_name AS name, data_type AS type,
                          0 AS "notnull", column_default AS dflt_value, 0 AS pk
                   FROM information_schema.columns
                   WHERE table_schema = current_schema() AND table_name = ?
                   ORDER BY ordinal_position""",
                (table,),
            )
            return cursor
        except Exception as exc:
            mapped = _map_error(exc)
            if mapped is exc:
                raise
            raise mapped from exc

    def executemany(self, sql, seq_of_params):
        results = []
        for params in seq_of_params:
            results.append(self.execute(sql, params))
        return results[-1] if results else _EmptyCursor()

    def executescript(self, script):
        for statement in _split_statements(script):
            self.execute(statement)
        return self

    def cursor(self):
        return PostgresCursor(self._raw.cursor())

    def commit(self):
        self._raw.commit()

    def rollback(self):
        self._raw.rollback()

    def close(self):
        self._raw.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.commit()
        else:
            self.rollback()
        return False


def connect_postgres(url=None):
    """Ouvre une connexion PostgreSQL compatible PgBouncer (mode transaction)."""
    url = url or database_url()
    psycopg = _import_psycopg()
    try:
        timeout = int(os.environ.get("DATABASE_CONNECT_TIMEOUT", "10") or 10)
    except ValueError:
        timeout = 10
    raw = psycopg.connect(
        url,
        prepare_threshold=None,
        connect_timeout=timeout,
        application_name="lushi-foods",
    )
    return PostgresConnection(raw, url=url)


def postgres_schema(schema_sql):
    """Convertit le schema SQLite en schema PostgreSQL + tables techniques."""
    pg_sql = re.sub(
        r"(?i)\bINTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT\b",
        "INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY",
        schema_sql,
    )
    extra = """
CREATE TABLE IF NOT EXISTS media_files (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    storage_key  TEXT NOT NULL UNIQUE,
    content_type TEXT,
    size_bytes   INTEGER NOT NULL DEFAULT 0,
    content      BYTEA NOT NULL,
    created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS schema_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Index de la logique applicative (memes garanties que la version SQLite).
-- Les noms des index uniques contiennent les noms de colonnes : les messages
-- d'erreur PostgreSQL permettent ainsi de retrouver la cause du doublon.
CREATE UNIQUE INDEX IF NOT EXISTS idx_orders_delivery_token
    ON orders(delivery_token);
CREATE UNIQUE INDEX IF NOT EXISTS idx_orders_invoice_token
    ON orders(invoice_token);
CREATE INDEX IF NOT EXISTS idx_sub_payments_owner
    ON subscription_payments(owner_id, status);
CREATE INDEX IF NOT EXISTS idx_sub_payments_status
    ON subscription_payments(status, paid_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_sub_payments_provider_reference
    ON subscription_payments(provider_reference)
    WHERE provider_reference IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_sub_payments_owner_id_airtel_pending
    ON subscription_payments(owner_id)
    WHERE status = 'pending' AND airtel_mode IS NOT NULL;
"""
    pg_sql += "\n" + extra
    return re.sub(
        r"(?i)\bINTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT\b",
        "INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY",
        pg_sql,
    )
