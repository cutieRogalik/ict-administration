#!/bin/bash

set -e

mkdir -p "$PGDATA"
chown postgres:postgres "$PGDATA"
chmod 700 "$PGDATA"

printf 'primary:5432:*:replicator:%s\n' \
    "$REPLICATION_PASSWORD" > /tmp/replication.pgpass

chown postgres:postgres /tmp/replication.pgpass
chmod 600 /tmp/replication.pgpass

if [ ! -f "$PGDATA/PG_VERSION" ]; then
    echo "Creating base backup from primary..."

    gosu postgres pg_basebackup \
        -d "host=primary port=5432 user=replicator passfile=/tmp/replication.pgpass" \
        -D "$PGDATA" \
        -X stream \
        -R

    echo "Base backup completed"
fi

exec docker-entrypoint.sh postgres \
    -c hot_standby=on \
    -c listen_addresses='*'
