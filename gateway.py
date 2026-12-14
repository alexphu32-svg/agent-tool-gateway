import psycopg
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from settings import settings


app = FastAPI(title="Tool Gateway")


@app.get("/health")
def health():
    try:
        with psycopg.connect(
            host=settings.postgres_host,
            port=settings.postgres_port,
            dbname=settings.postgres_db,
            user=settings.postgres_user,
            password=settings.postgres_password,
            connect_timeout=settings.db_connect_timeout_seconds,
            options="-c statement_timeout=2000",
        ) as connection:
            connection.execute("SELECT 1")
    except psycopg.Error:
        return JSONResponse(status_code=503, content={"status": "unavailable"})

    return {"status": "ok"}
