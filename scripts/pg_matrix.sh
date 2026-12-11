#!/usr/bin/env bash
# Run the epimone PostgreSQL contract against throwaway pgvector containers.
#
#   scripts/pg_matrix.sh [major ...]        default: 16 17 18 19
#
# Needs podman or docker, and a Python env with the postgres extra and pytest
# (EPIMONE_PYTHON, default: python3). Containers are started with --rm and a
# random password and are stopped on exit, including on failure or interrupt.
# Exit 0 only if every selected major passes.
set -euo pipefail

runtime="${EPIMONE_CONTAINER_RUNTIME:-}"
if [ -z "$runtime" ]; then
    if command -v podman >/dev/null 2>&1; then runtime=podman
    elif command -v docker >/dev/null 2>&1; then runtime=docker
    else echo "pg_matrix: need podman or docker" >&2; exit 2; fi
fi
python="${EPIMONE_PYTHON:-python3}"
image_repo="${EPIMONE_PGVECTOR_IMAGE:-docker.io/pgvector/pgvector}"
base_port="${EPIMONE_MATRIX_BASE_PORT:-55600}"
here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

majors=("$@")
[ "${#majors[@]}" -gt 0 ] || majors=(16 17 18 19)

started=()
cleanup() {
    local name
    for name in ${started[@]+"${started[@]}"}; do
        "$runtime" stop -t 2 "$name" >/dev/null 2>&1 || true
    done
}
trap cleanup EXIT INT TERM

failed=0
port="$base_port"
for major in "${majors[@]}"; do
    port=$((port + 1))
    name="epimone-matrix-pg${major}-$$"
    password="$(head -c 18 /dev/urandom | od -An -tx1 | tr -d ' \n')"
    echo "== PostgreSQL ${major} (${image_repo}:pg${major}) on 127.0.0.1:${port}"
    "$runtime" run -d --rm --name "$name" --shm-size 256m \
        -e "POSTGRES_PASSWORD=${password}" -p "127.0.0.1:${port}:5432" \
        "${image_repo}:pg${major}" >/dev/null
    started+=("$name")
    ready=0
    for _ in $(seq 1 60); do
        if "$runtime" exec "$name" pg_isready -U postgres -h 127.0.0.1 >/dev/null 2>&1 &&
            "$runtime" exec "$name" psql -U postgres -Atc 'select 1' >/dev/null 2>&1; then
            ready=1
            break
        fi
        sleep 1
    done
    if [ "$ready" -ne 1 ]; then
        echo "pg_matrix: PostgreSQL ${major} did not become ready" >&2
        failed=1
        continue
    fi
    server="$("$runtime" exec "$name" psql -U postgres -Atc 'show server_version')"
    vector="$("$runtime" exec "$name" psql -U postgres -Atc "select default_version from pg_available_extensions where name = 'vector'")"
    echo "   server ${server}, pgvector ${vector:-none}"
    if EPIMONE_TEST_POSTGRES_DSN="postgresql://postgres:${password}@127.0.0.1:${port}/postgres" \
        "$python" -m pytest -q -p no:cacheprovider "$here/tests"; then
        echo "   PASS ${major}"
    else
        echo "   FAIL ${major}" >&2
        failed=1
    fi
done
exit "$failed"
