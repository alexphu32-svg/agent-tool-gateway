import psycopg
from psycopg.rows import dict_row

from settings import settings


def connect_db():
    connection = psycopg.connect(
        host=settings.postgres_host,
        port=settings.postgres_port,
        dbname=settings.postgres_db,
        user=settings.postgres_user,
        password=settings.postgres_password,
        connect_timeout=settings.db_connect_timeout_seconds,
        options="-c statement_timeout=2000",
        row_factory=dict_row,
    )
    connection.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
    return connection
