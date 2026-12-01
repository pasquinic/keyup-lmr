from __future__ import annotations

import logging
import os
import queue
import threading
import time
from contextlib import contextmanager
from typing import Callable

from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, InternalError, OperationalError
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from .config import settings

log = logging.getLogger("db")


def _make_engine(url: str):
    if url.startswith("sqlite"):
        os.makedirs(settings.data_dir, exist_ok=True)
        return create_engine(url, connect_args={"check_same_thread": False})
    return create_engine(url, pool_pre_ping=True, pool_size=10, pool_recycle=300,
                         connect_args={"connect_timeout": 3})


# The local database: the whole database on a single server; this server's replica in a cluster.
engine = _make_engine(settings.database_url)
LocalSession = sessionmaker(bind=engine, expire_on_commit=False)

# Where writes go. Single server: the same database. Cluster: the current primary, which can be on
# another server and changes on failover (set_primary).
_primary = {"url": settings.database_url, "engine": engine, "maker": LocalSession, "healthy": True}
_primary_lock = threading.Lock()


def SessionLocal():
    """A session on the primary database (reads + writes). Kept under its old name."""
    return _primary["maker"]()


def set_primary(host: str | None, port: int | None = None) -> None:
    """Point writes at the primary database on `host` (None: this server's own database)."""
    url = settings.database_url
    if host and not url.startswith("sqlite"):
        u = make_url(url).set(host=host, port=port or settings.pg_port)
        url = u.render_as_string(hide_password=False)
    with _primary_lock:
        if url == _primary["url"]:
            return
        old = _primary["engine"]
        eng = engine if url == settings.database_url else _make_engine(url)
        _primary.update(url=url, engine=eng, maker=sessionmaker(bind=eng, expire_on_commit=False))
    if old is not engine:
        old.dispose()
    log.info("database writes now go to %s", make_url(url).render_as_string(hide_password=True))


def primary_engine():
    return _primary["engine"]


def set_primary_healthy(ok: bool) -> None:
    """The cluster's view of whether the primary database is reachable (see fresh_scope)."""
    _primary["healthy"] = bool(ok)


class Base(DeclarativeBase):
    pass


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@contextmanager
def session_scope():
    """Read and write on the primary database."""
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


@contextmanager
def read_scope():
    """Read from the local database: fast, and still there while the primary fails over.
    In a cluster it can lag the primary by a moment; never write through it."""
    db = LocalSession()
    try:
        yield db
    finally:
        db.rollback()
        db.close()


@contextmanager
def fresh_scope():
    """Read the latest data: from the primary while it is reachable, else from the local database
    (so a failover never stalls the server waiting on connection timeouts). Read-only use."""
    if _primary["healthy"]:
        with session_scope() as db:
            yield db
    else:
        with read_scope() as db:
            yield db


def retryable(e: Exception) -> bool:
    """A database error that a retry can fix: no connection, failover in progress, read-only (fenced)."""
    if isinstance(e, (OperationalError, InternalError)):
        return True
    return isinstance(e, DBAPIError) and bool(e.connection_invalidated)


class DbWriter:
    """Writes that must not hold up voice (call records, last-seen, site status).

    Each write is a function of a session, run in order on a background thread against the primary
    database. If the primary is unreachable (failover, network) the write is retried until it lands,
    so nothing is lost while the cluster recovers; the queue is bounded (oldest writes dropped first).
    """

    def __init__(self, maxsize: int = 100_000):
        self.q: queue.Queue = queue.Queue()
        self.maxsize = maxsize
        self.stats = {"written": 0, "retries": 0, "dropped": 0, "failed": 0}
        self.idle = threading.Event()
        self.idle.set()
        self._t = threading.Thread(target=self._run, name="db-writer", daemon=True)
        self._t.start()

    def submit(self, fn: Callable, what: str = "") -> None:
        if self.q.qsize() >= self.maxsize:
            try:
                self.q.get_nowait()
                self.stats["dropped"] += 1
            except queue.Empty:
                pass
        self.idle.clear()
        self.q.put((fn, what))

    @property
    def backlog(self) -> int:
        return self.q.qsize()

    def _run(self) -> None:
        while True:
            fn, what = self.q.get()
            delay = 0.2
            while True:
                try:
                    with session_scope() as db:
                        fn(db)
                    self.stats["written"] += 1
                    break
                except Exception as e:
                    if retryable(e):
                        self.stats["retries"] += 1
                        if delay >= 1.6:
                            log.warning("database write %s waiting for the primary: %s", what or "",
                                        str(e).splitlines()[0][:160])
                        time.sleep(delay)
                        delay = min(delay * 2, 5.0)
                        continue
                    self.stats["failed"] += 1
                    log.error("database write %s failed: %s", what or "", e)
                    break
            if self.q.empty():
                self.idle.set()

    def flush(self, timeout: float = 10.0) -> bool:
        """Wait until every queued write is done (tests, shutdown)."""
        return self.idle.wait(timeout)


writer = DbWriter()


def upgrade_schema(log=None) -> list[str]:
    """Bring an existing database up to the current models.

    ``create_all`` creates missing tables but never changes existing ones, so a database made by an
    older KeyUp lacks newer columns. Add each missing column, with its default so existing rows stay
    valid. Columns are only ever added; nothing is dropped or altered.
    """
    from sqlalchemy import inspect, text

    insp = inspect(engine)
    added: list[str] = []
    prep = engine.dialect.identifier_preparer
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            if not insp.has_table(table.name):
                continue
            have = {c["name"] for c in insp.get_columns(table.name)}
            for col in table.columns:
                if col.name in have:
                    continue
                ddl = f"ALTER TABLE {prep.quote(table.name)} ADD COLUMN {prep.quote(col.name)} " \
                      f"{col.type.compile(dialect=engine.dialect)}"
                default = col.default.arg if col.default is not None and col.default.is_scalar else None
                if callable(default):
                    default = None
                if default is not None:
                    if isinstance(default, bool):
                        lit = ("TRUE" if default else "FALSE") if engine.dialect.name != "sqlite" else str(int(default))
                    elif isinstance(default, (int, float)):
                        lit = str(default)
                    else:
                        lit = "'" + str(default).replace("'", "''") + "'"
                    ddl += f" DEFAULT {lit}"
                    if not col.nullable:
                        ddl += " NOT NULL"
                conn.execute(text(ddl))
                added.append(f"{table.name}.{col.name}")
    if added and log:
        log.warning("upgraded database schema: added %s", ", ".join(added))
    return added


def relax_orphan_columns(log=None) -> list[str]:
    """Columns left behind by an older KeyUp build (no longer in the models) must not block inserts.

    PostgreSQL: drop NOT NULL from such columns. SQLite cannot alter columns; databases there are
    lab/test databases and are left alone.
    """
    from sqlalchemy import inspect, text

    if engine.dialect.name != "postgresql":
        return []
    insp = inspect(engine)
    relaxed: list[str] = []
    prep = engine.dialect.identifier_preparer
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            if not insp.has_table(table.name):
                continue
            known = {c.name for c in table.columns}
            for col in insp.get_columns(table.name):
                if col["name"] not in known and not col.get("nullable", True):
                    conn.execute(text(f"ALTER TABLE {prep.quote(table.name)} ALTER COLUMN {prep.quote(col['name'])} DROP NOT NULL"))
                    relaxed.append(f"{table.name}.{col['name']}")
    if relaxed and log:
        log.warning("relaxed columns left by an older build: %s", ", ".join(relaxed))
    return relaxed


def import_legacy_tables(log=None) -> list[str]:
    """Carry data from the DVM-era tables into the native ones, once (only into empty tables)."""
    from sqlalchemy import inspect, text

    insp = inspect(engine)
    moved: list[str] = []
    pairs = [
        ("iden_table", "band_plan", "id, name, base_mhz, spacing_khz, offset_mhz, bandwidth_khz",
         "id, name, base_mhz, spacing_khz, offset_mhz, bandwidth_khz"),
        ("patches", "talkgroup_patches", "name, tg_a, tg_b, enabled", "name, tg_a, tg_b, enabled"),
    ]
    with engine.begin() as conn:
        for old, new, cols_old, cols_new in pairs:
            if not (insp.has_table(old) and insp.has_table(new)):
                continue
            if conn.execute(text(f"SELECT COUNT(*) FROM {new}")).scalar():
                continue
            rows = conn.execute(text(f"SELECT {cols_old} FROM {old}")).fetchall()
            if not rows:
                continue
            if new == "talkgroup_patches":   # only patches whose talkgroups still exist
                tgs = {r[0] for r in conn.execute(text("SELECT id FROM talkgroups")).fetchall()}
                rows = [r for r in rows if r[1] in tgs and r[2] in tgs]
            ph = ", ".join(f":p{i}" for i in range(len(cols_new.split(","))))
            for r in rows:
                conn.execute(text(f"INSERT INTO {new} ({cols_new}) VALUES ({ph})"), {f"p{i}": v for i, v in enumerate(r)})
            moved.append(f"{old} -> {new}: {len(rows)}")
    if moved and log:
        log.warning("imported legacy data: %s", "; ".join(moved))
    return moved
