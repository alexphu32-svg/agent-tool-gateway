from contextlib import asynccontextmanager
from time import monotonic

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from starlette.concurrency import run_in_threadpool

from request_logs import record_timing
from settings import settings


def connection_options():
    return {
        "host": settings.postgres_host,
        "port": settings.postgres_port,
        "dbname": settings.postgres_db,
        "user": settings.postgres_user,
        "password": settings.postgres_password,
        "connect_timeout": settings.db_connect_timeout_seconds,
        "options": "-c statement_timeout=2000",
        "row_factory": dict_row,
    }


def configure_connection(connection):
    connection.isolation_level = psycopg.IsolationLevel.READ_COMMITTED


def reset_connection(connection):
    # Session locks survive a transaction rollback. Clear them before the next lease.
    connection.autocommit = True
    try:
        connection.execute("SELECT pg_advisory_unlock_all()")
    finally:
        connection.autocommit = False


class ConnectionLease:
    def __init__(self, pool, connection):
        self._pool = pool
        self._connection = connection

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        try:
            if exc_type is None:
                self._connection.commit()
        finally:
            self.close()

    def __getattr__(self, name):
        if self._connection is None:
            raise psycopg.InterfaceError("The database lease has ended.")
        return getattr(self._connection, name)

    def close(self):
        if self._connection is not None:
            connection, self._connection = self._connection, None
            self._pool.putconn(connection)


_pool = None


@asynccontextmanager
async def pooled_connections():
    global _pool
    pool = ConnectionPool(
        kwargs=connection_options(), open=False,
        min_size=min(4, settings.db_pool_max_connections), max_size=settings.db_pool_max_connections,
        timeout=settings.db_acquire_timeout_seconds, max_waiting=64, num_workers=4,
        configure=configure_connection, reset=reset_connection,
    )
    try:
        await run_in_threadpool(pool.open, wait=True, timeout=10)
        _pool = pool
        yield
    finally:
        _pool = None
        await run_in_threadpool(pool.close)


def connect_db():
    started = monotonic()
    try:
        if _pool is not None:
            pool = _pool
            return ConnectionLease(pool, pool.getconn())
        connection = psycopg.connect(**connection_options())
        configure_connection(connection)
        return connection
    finally:
        record_timing("db_acquire_ms", started)
