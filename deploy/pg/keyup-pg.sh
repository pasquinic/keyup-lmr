#!/bin/sh
# KeyUp database supervisor for clustered servers (docs/cluster.md).
#
# Runs PostgreSQL as this server's cluster role, which the KeyUp server writes to $CTL/role.env:
#   ROLE=primary|replica  PRIMARY_HOST=  PRIMARY_PORT=  ACTION=|rewind|rebuild  SEQ=n
#   PGUSER_REPL=  PGPASSWORD_REPL=
#
#   * empty data directory, primary  -> initdb (POSTGRES_USER / POSTGRES_PASSWORD / POSTGRES_DB)
#   * empty data directory, replica  -> pg_basebackup from the primary
#   * ACTION=rewind (this was the primary, another server took over) -> stop, pg_rewind onto the new
#     primary, start as its replica; if that fails, ACTION=rebuild: wipe and pg_basebackup
#
# Promotion and re-pointing a replica at a new primary are done by KeyUp over SQL (pg_promote,
# ALTER SYSTEM primary_conninfo) and need no restart.
set -u
PGDATA=${PGDATA:-/var/lib/postgresql/data/pgdata}
CTL=${KEYUP_PG_CONTROL:-/control}
PGPORT=${PGPORT:-5432}
MESH_NET=${KEYUP_MESH_NET:-10.77.0.0/16}
export PGDATA PGPORT

if [ "$(id -u)" = 0 ]; then
    mkdir -p "$PGDATA" "$CTL"
    chown -R postgres:postgres "$(dirname "$PGDATA")" 2>/dev/null || chown -R postgres "$PGDATA"
    chmod 700 "$PGDATA"
    # the postgres user may not be able to read this file where it is (e.g. under a home folder)
    self=$(mktemp /tmp/keyup-pg.XXXXXX)
    cp "$0" "$self" && chmod 755 "$self"
    if command -v su-exec >/dev/null 2>&1; then exec su-exec postgres sh "$self" "$@"; fi
    exec runuser -u postgres -- sh "$self" "$@"
fi

case "$0" in /tmp/keyup-pg.*) rm -f "$0" ;; esac   # the copy made above has been read by now

log() { echo "keyup-pg: $*" >&2; }
get() { sed -n "s/^$1=//p" "$CTL/role.env" 2>/dev/null | tail -n 1; }

wait_role() {
    while [ ! -s "$CTL/role.env" ]; do
        log "waiting for the KeyUp server to set this database's role ($CTL/role.env)"
        sleep 2
    done
}

conninfo() {
    echo "host=$(get PRIMARY_HOST) port=$(get PRIMARY_PORT) user=$(get PGUSER_REPL) password=$(get PGPASSWORD_REPL) application_name=keyup"
}

ensure_conf() {
    # replication from the other servers over the mesh, and what pg_rewind needs
    grep -q "keyup-cluster" "$PGDATA/pg_hba.conf" 2>/dev/null || cat >> "$PGDATA/pg_hba.conf" <<HBA
# keyup-cluster
host replication all 127.0.0.1/32 scram-sha-256
host replication all $MESH_NET scram-sha-256
host all all $MESH_NET scram-sha-256
HBA
}

start_pg() {
    ensure_conf
    pg_ctl -D "$PGDATA" -w -t 120 -l "$PGDATA/../postgres.log" start \
        -o "-c listen_addresses=* -c port=$PGPORT -c wal_log_hints=on -c wal_keep_size=1024 -c hot_standby=on -c max_wal_senders=16" \
        || { log "PostgreSQL did not start; see $PGDATA/../postgres.log"; tail -n 30 "$PGDATA/../postgres.log" >&2; }
}

stop_pg() { pg_ctl -D "$PGDATA" -m fast -w -t 60 stop >/dev/null 2>&1 || true; }

init_primary() {
    log "initialising a new database"
    pw=$(mktemp)
    printf '%s\n' "${POSTGRES_PASSWORD:-lmr}" > "$pw"
    initdb -D "$PGDATA" -U "${POSTGRES_USER:-lmr}" --pwfile="$pw" --auth-host=scram-sha-256 --auth-local=trust >/dev/null
    rm -f "$pw"
    echo "host all all all scram-sha-256" >> "$PGDATA/pg_hba.conf"
    start_pg
    PGPASSWORD="${POSTGRES_PASSWORD:-lmr}" psql -v ON_ERROR_STOP=1 -h 127.0.0.1 -p "$PGPORT" \
        -U "${POSTGRES_USER:-lmr}" -d postgres -c "CREATE DATABASE \"${POSTGRES_DB:-lmr}\"" >/dev/null \
        || log "could not create database ${POSTGRES_DB:-lmr}"
}

basebackup() {
    log "copying the database from the primary $(get PRIMARY_HOST):$(get PRIMARY_PORT)"
    rm -rf "$PGDATA"/* "$PGDATA"/.[!.]* 2>/dev/null
    until PGPASSWORD="$(get PGPASSWORD_REPL)" pg_basebackup -D "$PGDATA" -h "$(get PRIMARY_HOST)" \
            -p "$(get PRIMARY_PORT)" -U "$(get PGUSER_REPL)" -X stream -R -c fast >/dev/null; do
        log "base backup failed; retrying in 5 s"
        rm -rf "$PGDATA"/* 2>/dev/null
        sleep 5
    done
    chmod 700 "$PGDATA"
}

rewind() {
    log "this database was the primary; rewinding it to follow $(get PRIMARY_HOST)"
    stop_pg
    if pg_rewind -D "$PGDATA" --source-server="$(conninfo) dbname=postgres" -R >/dev/null 2>&1; then
        log "rewind done"
    else
        log "rewind failed; copying the whole database again"
        basebackup
    fi
    # never come back read-only by an old fence
    sed -i '/default_transaction_read_only/d' "$PGDATA/postgresql.auto.conf" 2>/dev/null
    start_pg
}

wait_role
if [ ! -s "$PGDATA/PG_VERSION" ]; then
    if [ "$(get ROLE)" = replica ]; then basebackup; start_pg; else init_primary; fi
else
    start_pg
fi
applied=$(get SEQ)
trap 'stop_pg; exit 0' TERM INT

while :; do
    sleep 1 &
    wait $!
    seq=$(get SEQ)
    if [ -n "$seq" ] && [ "$seq" != "$applied" ]; then
        case "$(get ACTION)" in
            rewind) rewind ;;
            rebuild) stop_pg; basebackup; start_pg ;;
        esac
        applied=$seq
    fi
    if ! pg_ctl -D "$PGDATA" status >/dev/null 2>&1; then
        log "PostgreSQL is not running; starting it"
        start_pg
    fi
done
