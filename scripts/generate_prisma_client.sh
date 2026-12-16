#!/usr/bin/env bash
# Generate the Python Prisma client from Afaq-Prisma-Clients (or a local schema path).

set -euo pipefail

PRISMA_SCHEMA_REF="${PRISMA_SCHEMA_REF:-py-v1.0.0}"
SCHEMA_URL="https://raw.githubusercontent.com/Afaq-Project/Afaq-Prisma-Clients/${PRISMA_SCHEMA_REF}/prisma/schema.python.prisma"
TMP_SCHEMA=""

cleanup() {
    if [[ -n "${TMP_SCHEMA}" && -f "${TMP_SCHEMA}" ]]; then
        rm -f "${TMP_SCHEMA}"
    fi
}
trap cleanup EXIT

if [[ -n "${PRISMA_SCHEMA_PATH:-}" ]]; then
    if [[ ! -f "${PRISMA_SCHEMA_PATH}" ]]; then
        echo "ERROR: PRISMA_SCHEMA_PATH does not exist: ${PRISMA_SCHEMA_PATH}" >&2
        exit 1
    fi
    SCHEMA_FILE="${PRISMA_SCHEMA_PATH}"
else
    TMP_SCHEMA="$(mktemp /tmp/schema.python.XXXXXX.prisma)"
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL "${SCHEMA_URL}" -o "${TMP_SCHEMA}"
    else
        uv run python -c "import sys, urllib.request; urllib.request.urlretrieve(sys.argv[1], sys.argv[2])" \
            "${SCHEMA_URL}" "${TMP_SCHEMA}"
    fi
    SCHEMA_FILE="${TMP_SCHEMA}"
fi

uv run prisma generate --schema "${SCHEMA_FILE}"
