#!/usr/bin/env bash
# Generate the Python Prisma client from a commit-pinned Afaq-Prisma-Clients schema
# (verified by SHA-256 digest) or an explicit local schema path.

set -euo pipefail

# Pinned to tag py-v1.2.0 in Afaq-Project/Afaq-Prisma-Clients
DEFAULT_PRISMA_SCHEMA_REF="80276458d54e94e341f807254c7cfafd7c7d41c2"
DEFAULT_PRISMA_SCHEMA_SHA256="598e91f2b5a5c6a622ea1d4da86b7744aa63162dc1e4c11ff14255c627f815a2"

PRISMA_SCHEMA_REF="${PRISMA_SCHEMA_REF:-${DEFAULT_PRISMA_SCHEMA_REF}}"
PRISMA_SCHEMA_SHA256="${PRISMA_SCHEMA_SHA256:-${DEFAULT_PRISMA_SCHEMA_SHA256}}"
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
    if [[ ! "${PRISMA_SCHEMA_REF}" =~ ^[0-9a-f]{40}$ ]]; then
        echo "ERROR: PRISMA_SCHEMA_REF must be a 40-character lowercase hex commit SHA, got: ${PRISMA_SCHEMA_REF}" >&2
        exit 1
    fi
    if [[ ! "${PRISMA_SCHEMA_SHA256}" =~ ^[0-9a-f]{64}$ ]]; then
        echo "ERROR: PRISMA_SCHEMA_SHA256 must be a 64-character lowercase hex SHA-256 digest" >&2
        exit 1
    fi

    SCHEMA_URL="https://raw.githubusercontent.com/Afaq-Project/Afaq-Prisma-Clients/${PRISMA_SCHEMA_REF}/prisma/schema.python.prisma"
    TMP_SCHEMA="$(mktemp /tmp/schema.python.XXXXXX.prisma)"

    if command -v curl >/dev/null 2>&1; then
        curl -fsSL --retry 5 --retry-delay 2 --retry-all-errors "${SCHEMA_URL}" -o "${TMP_SCHEMA}"
    else
        uv run python -c "import sys, urllib.request; urllib.request.urlretrieve(sys.argv[1], sys.argv[2])" \
            "${SCHEMA_URL}" "${TMP_SCHEMA}"
    fi

    if ! printf '%s  %s\n' "${PRISMA_SCHEMA_SHA256}" "${TMP_SCHEMA}" | sha256sum -c - >/dev/null; then
        echo "ERROR: SHA-256 verification failed for ${SCHEMA_URL}" >&2
        exit 1
    fi

    SCHEMA_FILE="${TMP_SCHEMA}"
fi

uv run prisma generate --schema "${SCHEMA_FILE}"
