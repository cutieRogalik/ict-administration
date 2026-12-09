#!/bin/bash

set -e

psql -v ON_ERROR_STOP=1 \
    --username "$POSTGRES_USER" \
    --dbname "$POSTGRES_DB" <<'SQL'

CREATE ROLE replicator WITH REPLICATION LOGIN
    PASSWORD 'replication_lab';

CREATE TABLE records (
    id BIGSERIAL PRIMARY KEY,
    content TEXT NOT NULL,
    created_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE ROLE monitor WITH LOGIN PASSWORD 'monitor_password';
GRANT pg_monitor TO monitor;

SQL

echo "host replication replicator all scram-sha-256" \
    >> "$PGDATA/pg_hba.conf"
