"""
postgres_client.py
Drop-in sqlite3-compatible PostgreSQL (Neon) client using pg8000.
Translates SQLite placeholders (?), PRAGMA table_info, AUTOINCREMENT,
and INSERT OR REPLACE so database.py works seamlessly on Neon PostgreSQL.
"""

import os
import re
import ssl
import urllib.parse
from typing import Any, Dict, List, Optional, Sequence, Tuple


def is_postgres_configured() -> bool:
    url = (os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL") or "").strip()
    return url.startswith("postgres://") or url.startswith("postgresql://")


def get_postgres_url() -> str:
    return (os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL") or "").strip()


class PgRow:
    """Row object supporting both dict-key access (row['col']) and tuple index (row[0])."""

    def __init__(self, columns: List[str], values: Tuple[Any, ...]):
        self._columns = list(columns)
        self._values = tuple(values)
        self._map = {col: val for col, val in zip(self._columns, self._values)}

    def __getitem__(self, key):
        if isinstance(key, int):
            return self._values[key]
        return self._map[key]

    def get(self, key: str, default=None):
        return self._map.get(key, default)

    def keys(self):
        return self._columns

    def values(self):
        return self._values

    def items(self):
        return self._map.items()

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)

    def __repr__(self):
        return f"PgRow({self._map!r})"


def _qmark_to_pct_s(sql: str) -> str:
    """Converts SQLite '?' placeholders to '%s' while ignoring '?' inside single-quoted literals."""
    out = []
    in_quote = False
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'":
            out.append(ch)
            if in_quote and i + 1 < n and sql[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            in_quote = not in_quote
        elif ch == "?" and not in_quote:
            out.append("%s")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _translate_sql(sql: str) -> Tuple[str, str]:
    """
    Translates SQLite SQL dialect to PostgreSQL.
    Returns (translated_sql, mode) where mode is 'normal', 'pragma_table_info', or 'sqlite_master'.
    """
    s = sql.strip().rstrip(";")

    # 1. PRAGMA table_info(table)
    m_pragma = re.match(r"^\s*PRAGMA\s+table_info\(\s*([A-Za-z0-9_]+)\s*\)\s*$", s, flags=re.IGNORECASE)
    if m_pragma:
        tbl = m_pragma.group(1)
        pg_sql = (
            "SELECT ordinal_position - 1 AS cid, column_name AS name, data_type AS type, "
            "CASE WHEN is_nullable = 'NO' THEN 1 ELSE 0 END AS notnull, "
            "column_default AS dflt_value, 0 AS pk "
            f"FROM information_schema.columns WHERE table_schema = 'public' AND table_name = '{tbl}' "
            "ORDER BY ordinal_position"
        )
        return pg_sql, "pragma_table_info"

    # 2. sqlite_master table check
    if "sqlite_master" in s.lower():
        m_name = re.search(r"name\s*=\s*'([^']+)'", s, flags=re.IGNORECASE)
        if m_name:
            tname = m_name.group(1)
            return f"SELECT table_name AS name FROM information_schema.tables WHERE table_schema = 'public' AND table_name = '{tname}'", "sqlite_master"
        return "SELECT table_name AS name FROM information_schema.tables WHERE table_schema = 'public'", "sqlite_master"

    # 3. CREATE TABLE translations
    if re.match(r"^\s*CREATE\s+TABLE", s, flags=re.IGNORECASE):
        s = re.sub(r"INTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT", "SERIAL PRIMARY KEY", s, flags=re.IGNORECASE)
        s = re.sub(r"\bREAL\b", "DOUBLE PRECISION", s, flags=re.IGNORECASE)

    # 4. INSERT OR IGNORE -> ON CONFLICT DO NOTHING
    if re.match(r"^\s*INSERT\s+OR\s+IGNORE\s+INTO\b", s, flags=re.IGNORECASE):
        s = re.sub(r"^\s*INSERT\s+OR\s+IGNORE\s+INTO\b", "INSERT INTO", s, flags=re.IGNORECASE)
        s = s + " ON CONFLICT DO NOTHING"

    # 5. INSERT OR REPLACE INTO customer_orders / books / users
    m_rep = re.match(r"^\s*INSERT\s+OR\s+REPLACE\s+INTO\s+([A-Za-z0-9_]+)\s*\(([^)]+)\)\s*VALUES\s*\((.+)\)\s*$", s, flags=re.IGNORECASE | re.DOTALL)
    if m_rep:
        tbl = m_rep.group(1).strip()
        cols = [c.strip() for c in m_rep.group(2).split(",")]
        conflict_map = {
            "customer_orders": "order_id",
            "books": "book_id",
            "users": "username",
            "user_profiles": "phone",
            "pending_turso_sync": "book_id",
        }
        conflict_col = conflict_map.get(tbl.lower(), cols[0])
        updates = ", ".join(f"{c} = EXCLUDED.{c}" for c in cols if c != conflict_col)
        s = f"INSERT INTO {tbl} ({', '.join(cols)}) VALUES ({m_rep.group(3)}) ON CONFLICT ({conflict_col}) DO UPDATE SET {updates}"

    # 6. Quote reserved PostgreSQL identifier `user` when used as a column name (e.g. audit_log.user)
    if "audit_log" in s.lower():
        s = re.sub(r'(?<![A-Za-z0-9_"\'.])\buser\b(?![A-Za-z0-9_"\'])', '"user"', s)

    # Convert ? -> %s
    s = _qmark_to_pct_s(s)
    return s, "normal"


class PgCursor:
    def __init__(self, raw_conn):
        self._raw_conn = raw_conn
        self._cur = raw_conn.cursor()
        self._rows: List[PgRow] = []
        self._idx: int = 0
        self.lastrowid: Optional[int] = None
        self.rowcount: int = 0
        self.description = None

    def execute(self, sql: str, params: Sequence[Any] = ()) -> "PgCursor":
        pg_sql, _ = _translate_sql(sql)

        # If inserting into a table with an `id` serial column and no RETURNING clause, append RETURNING id
        is_insert = bool(re.match(r"^\s*INSERT\s+INTO\s+(books|saved_customers|sales_transactions|audit_log|sync_queue|customer_orders|user_profiles)\b", pg_sql, flags=re.IGNORECASE))
        wants_returning = is_insert and "RETURNING" not in pg_sql.upper()
        exec_sql = f"{pg_sql} RETURNING id" if wants_returning else pg_sql

        try:
            self._cur.execute(exec_sql, tuple(params or ()))
        except Exception as e:
            if wants_returning and "column \"id\" does not exist" in str(e).lower():
                self._raw_conn.rollback()
                wants_returning = False
                self._cur.execute(pg_sql, tuple(params or ()))
            else:
                raise

        self.rowcount = getattr(self._cur, "rowcount", 0)
        self.description = getattr(self._cur, "description", None)
        self._idx = 0
        self._rows = []
        self.lastrowid = None

        if self._cur.description:
            cols = [d[0] for d in self._cur.description]
            fetched = self._cur.fetchall()
            if wants_returning:
                if fetched:
                    self.lastrowid = fetched[0][0]
            else:
                self._rows = [PgRow(cols, r) for r in fetched]
        return self

    def executemany(self, sql: str, seq_of_params: Sequence[Sequence[Any]]) -> "PgCursor":
        if not seq_of_params:
            return self
        pg_sql, _ = _translate_sql(sql)
        self._cur.executemany(pg_sql, [tuple(p) for p in seq_of_params])
        self.rowcount = getattr(self._cur, "rowcount", 0)
        return self

    def fetchone(self) -> Optional[PgRow]:
        if self._idx < len(self._rows):
            r = self._rows[self._idx]
            self._idx += 1
            return r
        return None

    def fetchall(self) -> List[PgRow]:
        if self._idx < len(self._rows):
            rem = self._rows[self._idx:]
            self._idx = len(self._rows)
            return rem
        return []

    def close(self):
        try:
            self._cur.close()
        except Exception:
            pass


class PgConnection:
    def __init__(self, raw_conn):
        self._raw_conn = raw_conn
        self.row_factory = None

    def cursor(self) -> PgCursor:
        return PgCursor(self._raw_conn)

    def execute(self, sql: str, params: Sequence[Any] = ()) -> PgCursor:
        cur = self.cursor()
        return cur.execute(sql, params)

    def executemany(self, sql: str, seq_of_params: Sequence[Sequence[Any]]) -> PgCursor:
        cur = self.cursor()
        return cur.executemany(sql, seq_of_params)

    def commit(self):
        self._raw_conn.commit()

    def rollback(self):
        self._raw_conn.rollback()

    def close(self):
        try:
            self._raw_conn.close()
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_type:
            self.rollback()
        else:
            self.commit()
        self.close()


def connect(database_url: Optional[str] = None) -> PgConnection:
    import pg8000.dbapi

    url = (database_url or get_postgres_url()).strip()
    parsed = urllib.parse.urlparse(url)
    user = urllib.parse.unquote(parsed.username or "")
    password = urllib.parse.unquote(parsed.password or "")
    host = parsed.hostname or "localhost"
    port = parsed.port or 5432
    database = parsed.path.lstrip("/") or "neondb"
    qs = urllib.parse.parse_qs(parsed.query)
    sslmode = (qs.get("sslmode", ["require"])[0] or "require").lower()

    ssl_ctx = None
    if sslmode != "disable":
        ssl_ctx = ssl.create_default_context()

    raw = pg8000.dbapi.connect(
        user=user,
        password=password,
        host=host,
        port=port,
        database=database,
        ssl_context=ssl_ctx,
        timeout=15
    )
    return PgConnection(raw)
