import os
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

app = FastAPI(title="Replica Notes")

WRITE_HOST = os.getenv("DB_WRITE_HOST", "primary")
READ_HOST = os.getenv("DB_READ_HOST", "standby")


def connect(host):
    return psycopg.connect(
        host=host,
        port=int(os.getenv("DB_PORT", "5432")),
        dbname=os.getenv("DB_NAME", "labdb"),
        user=os.getenv("DB_USER", "lab_user"),
        password=os.getenv("DB_PASSWORD", "lab_password"),
        connect_timeout=3,
        row_factory=dict_row,
    )


class Record(BaseModel):
    content: str = Field(min_length=1, max_length=300)


class Load(BaseModel):
    count: int = Field(default=500, ge=1, le=5000)


@app.get("/")
def index():
    return FileResponse(Path(__file__).with_name("index.html"))


@app.get("/config")
def config():
    return {"write_host": WRITE_HOST, "read_host": READ_HOST}


@app.post("/records")
def create_record(record: Record):
    try:
        with connect(WRITE_HOST) as conn:
            row = conn.execute(
                "INSERT INTO records (content) VALUES (%s) RETURNING id, content, created_at",
                (record.content,),
            ).fetchone()
        return {"record": row, "host": WRITE_HOST}
    except psycopg.Error as error:
        raise HTTPException(503, f"Write to {WRITE_HOST} failed: {str(error).splitlines()[0]}") from error


@app.post("/load")
def pour_in_load(load: Load):
    try:
        with connect(WRITE_HOST) as conn:
            row = conn.execute(
                """WITH inserted AS (
                       INSERT INTO records (content)
                       SELECT 'Load record ' || n FROM generate_series(1, %s) AS s(n)
                       RETURNING id
                   )
                   SELECT count(*) AS count, min(id) AS first_id, max(id) AS last_id
                   FROM inserted""",
                (load.count,),
            ).fetchone()
        return {**row, "host": WRITE_HOST}
    except psycopg.Error as error:
        raise HTTPException(503, f"Write to {WRITE_HOST} failed: {str(error).splitlines()[0]}") from error


@app.get("/records")
def read_records():
    try:
        with connect(READ_HOST) as conn:
            recovery = conn.execute("SELECT pg_is_in_recovery() AS recovery").fetchone()["recovery"]
            rows = conn.execute(
                """SELECT id, content, created_at, count(*) OVER () AS total
                   FROM records ORDER BY id DESC LIMIT 30"""
            ).fetchall()
        total = rows[0]["total"] if rows else 0
        for row in rows:
            row.pop("total")
        return {"host": READ_HOST, "in_recovery": recovery, "total": total, "records": rows}
    except psycopg.Error as error:
        raise HTTPException(503, f"Read from {READ_HOST} failed: {str(error).splitlines()[0]}") from error
