#!/usr/bin/env bash
# ==============================================================================
# Afaq-AI-Service — Staging Deployment Script
# ==============================================================================
# Pulls the latest branch from GitHub, builds the multi-stage Docker image with
# the commit-pinned Prisma schema args, validates environment keys without
# exposing secrets, restarts ONLY the Staging AI Service container after
# verifying PostgreSQL health, runs /health checks, and rolls back automatically
# to the previous working image and commit if deployment fails.
#
# Security & Safety Guarantees:
#   - Zero hardcoded secrets; loads runtime secrets from chmod-600 .env.ai-service
#     outside Git (never baked into Docker image layers, never printed to logs).
#   - Idempotent and concurrency-safe via flock.
#   - Isolated strictly to Staging container, network, and directory.
# ==============================================================================

set -euo pipefail
umask 077

# ------------------------------------------------------------------------------
# Configuration (overridable via environment variables or CLI flags)
# ------------------------------------------------------------------------------
REPO_URL="${REPO_URL:-https://github.com/Afaq-Project/Afaq-AI-Service.git}"
BRANCH="${BRANCH:-main}"
STAGING_DIR="${STAGING_DIR:-${HOME}/afaq-staging}"

DOCKER_NETWORK="${DOCKER_NETWORK:-afaq-staging-net}"
PG_CONTAINER="${PG_CONTAINER:-afaq-staging-postgres}"
AI_CONTAINER="${AI_CONTAINER:-afaq-staging-ai-service}"
AI_NETWORK_ALIAS="${AI_NETWORK_ALIAS:-ai-service}"
AI_IMAGE_REPO="${AI_IMAGE_REPO:-afaq-staging-ai-service}"
AI_MEM_LIMIT="${AI_MEM_LIMIT:-1024m}"
BIND_HOST="${BIND_HOST:-127.0.0.1}"
HOST_PORT="${HOST_PORT:-8000}"
HEALTH_TIMEOUT_SEC="${HEALTH_TIMEOUT_SEC:-60}"

usage() {
    cat <<EOF
Usage: $(basename "$0") [OPTIONS]

Options:
  --branch <name>         Git branch to deploy (default: ${BRANCH})
  --staging-dir <path>    Staging root directory (default: ${STAGING_DIR})
  --bind-host <ip>        Host bind IP for port publishing (default: ${BIND_HOST})
  --port <port>           Host port mapped to container 8000 (default: ${HOST_PORT})
  -h, --help              Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --branch)
            BRANCH="${2:?ERROR: --branch requires a value}"
            shift 2
            ;;
        --staging-dir)
            STAGING_DIR="${2:?ERROR: --staging-dir requires a value}"
            shift 2
            ;;
        --bind-host)
            BIND_HOST="${2:?ERROR: --bind-host requires a value}"
            shift 2
            ;;
        --port)
            HOST_PORT="${2:?ERROR: --port requires a value}"
            shift 2
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "ERROR: Unknown argument: $1" >&2
            usage >&2
            exit 1
            ;;
    esac
done

if [[ ! "${BRANCH}" =~ ^[A-Za-z0-9._/-]+$ ]]; then
    echo "ERROR: Invalid branch name: ${BRANCH}" >&2
    exit 1
fi
if [[ ! "${HOST_PORT}" =~ ^[0-9]+$ ]] || (( HOST_PORT < 1 || HOST_PORT > 65535 )); then
    echo "ERROR: Invalid port: ${HOST_PORT}" >&2
    exit 1
fi

REPO_DIR="${STAGING_DIR}/repos/Afaq-AI-Service"
LOG_DIR="${STAGING_DIR}/logs"
LOCK_FILE="${STAGING_DIR}/.deploy-ai-staging.lock"
ENV_AI="${STAGING_DIR}/.env.ai-service"

mkdir -p "${STAGING_DIR}" "${STAGING_DIR}/repos" "${LOG_DIR}"
TIMESTAMP="$(date -u +%Y%m%d-%H%M%S)"
LOG_FILE="${LOG_DIR}/deploy-ai-staging-${TIMESTAMP}.log"
touch "${LOG_FILE}"
chmod 600 "${LOG_FILE}"

# ------------------------------------------------------------------------------
# Logging Helpers (Never log credentials)
# ------------------------------------------------------------------------------
log() {
    local level="$1"
    shift
    local msg
    msg="[$(date -u +%Y-%m-%dT%H:%M:%SZ)] [${level}] $*"
    printf '%s\n' "${msg}" | tee -a "${LOG_FILE}"
}

log_info()  { log "INFO" "$@"; }
log_warn()  { log "WARN" "$@"; }
log_error() { log "ERROR" "$@" >&2; }

# ------------------------------------------------------------------------------
# Helper to Start Container Consistently
# ------------------------------------------------------------------------------
start_ai_container() {
    local image_ref="$1"
    docker rm -f "${AI_CONTAINER}" >>"${LOG_FILE}" 2>&1 || true
    docker run -d \
        --name "${AI_CONTAINER}" \
        --restart unless-stopped \
        --memory "${AI_MEM_LIMIT}" \
        --security-opt "no-new-privileges:true" \
        --cap-drop ALL \
        --network "${DOCKER_NETWORK}" \
        --network-alias "${AI_NETWORK_ALIAS}" \
        --env-file "${ENV_AI}" \
        -p "${BIND_HOST}:${HOST_PORT}:8000" \
        --health-cmd 'python -c "import urllib.request; urllib.request.urlopen(\"http://127.0.0.1:8000/health\", timeout=3)"' \
        --health-interval 20s \
        --health-timeout 5s \
        --health-retries 5 \
        --health-start-period 20s \
        "${image_ref}" >>"${LOG_FILE}" 2>&1
}

wait_for_ai_health() {
    local timeout_sec="$1"
    local elapsed=0
    while true; do
        local running_state
        running_state="$(docker inspect -f '{{.State.Running}}' "${AI_CONTAINER}" 2>/dev/null || echo "false")"
        if [[ "${running_state}" != "true" ]]; then
            log_error "Container '${AI_CONTAINER}' is not running (state=${running_state}). Recent container logs:"
            docker logs --tail 30 "${AI_CONTAINER}" >>"${LOG_FILE}" 2>&1 || true
            return 1
        fi

        local payload
        if payload="$(docker exec "${AI_CONTAINER}" python -c '
import json, sys, urllib.request
with urllib.request.urlopen("http://127.0.0.1:8000/health", timeout=4) as r:
    body = json.loads(r.read().decode())
    print(json.dumps(body))
    sys.exit(0 if r.status == 200 and body.get("status") == "ok" and body.get("database") == "connected" else 1)
' 2>/dev/null)"; then
            log_info "Health check passed after ${elapsed}s: ${payload}"
            return 0
        fi

        if (( elapsed >= timeout_sec )); then
            log_error "Health check timed out after ${timeout_sec}s for '${AI_CONTAINER}'."
            docker logs --tail 30 "${AI_CONTAINER}" >>"${LOG_FILE}" 2>&1 || true
            return 1
        fi
        sleep 2
        elapsed=$((elapsed + 2))
    done
}

# ------------------------------------------------------------------------------
# Automatic Rollback Trap
# ------------------------------------------------------------------------------
PREVIOUS_COMMIT=""
PREVIOUS_IMAGE_ID=""
CURRENT_COMMIT=""
CONTAINER_REPLACED=false

rollback() {
    local exit_code="$?"
    if [[ "${exit_code}" -eq 0 ]]; then
        return 0
    fi

    log_error "Deployment failed with exit code ${exit_code}. Initiating rollback..."

    if [[ "${CONTAINER_REPLACED}" == "true" && -n "${PREVIOUS_IMAGE_ID}" ]]; then
        log_warn "Rolling back '${AI_CONTAINER}' to previous image: ${PREVIOUS_IMAGE_ID}"
        if start_ai_container "${PREVIOUS_IMAGE_ID}" && wait_for_ai_health 40; then
            log_info "Rollback container started and passed /health check."
        else
            log_error "Rollback container failed to become healthy. Manual intervention required."
        fi
    elif [[ "${CONTAINER_REPLACED}" == "true" ]]; then
        log_warn "No previous image existed; stopping failed container '${AI_CONTAINER}'."
        docker stop "${AI_CONTAINER}" >>"${LOG_FILE}" 2>&1 || true
    fi

    if [[ -n "${PREVIOUS_COMMIT}" && -d "${REPO_DIR}/.git" ]]; then
        log_warn "Reverting staging repository to previous commit: ${PREVIOUS_COMMIT}"
        git -C "${REPO_DIR}" checkout --quiet "${PREVIOUS_COMMIT}" 2>/dev/null || true
    fi

    log_error "Rollback finished. See full log: ${LOG_FILE}"
    exit "${exit_code}"
}
trap rollback EXIT

# ------------------------------------------------------------------------------
# 1. Concurrency Lock & Prerequisite Checks
# ------------------------------------------------------------------------------
exec 9>"${LOCK_FILE}"
if ! flock -n 9; then
    log_error "Another Afaq-AI-Service staging deployment is already running (lock: ${LOCK_FILE})."
    exit 1
fi

log_info "Starting Afaq-AI-Service Staging deployment (branch=${BRANCH}, port=${BIND_HOST}:${HOST_PORT})"

for cmd in docker git python3 curl; do
    if ! command -v "${cmd}" >/dev/null 2>&1; then
        log_error "Required command '${cmd}' is not installed."
        exit 1
    fi
done

if ! docker info >/dev/null 2>&1; then
    log_error "Docker daemon is not reachable."
    exit 1
fi

# ------------------------------------------------------------------------------
# 2. Validate Staging Environment File & Dependencies (Zero Secret Leakage)
# ------------------------------------------------------------------------------
if [[ ! -f "${ENV_AI}" ]]; then
    log_error "Missing required environment file: ${ENV_AI} (create it outside Git with chmod 600)."
    exit 1
fi
chmod 600 "${ENV_AI}"

python3 - "${ENV_AI}" <<'PY'
import sys

env = {}
with open(sys.argv[1]) as f:
    for line in f:
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        env[k.strip()] = v.strip().strip('"').strip("'")

required = ["DATABASE_URL", "DIRECT_URL"]
missing = [k for k in required if not env.get(k)]
if missing:
    print(f"ERROR: Missing required keys in .env.ai-service: {', '.join(missing)}", file=sys.stderr)
    sys.exit(1)

if not env.get("GOOGLE_API_KEY") and not env.get("ANTHROPIC_API_KEY"):
    print("ERROR: Neither GOOGLE_API_KEY nor ANTHROPIC_API_KEY is set in .env.ai-service.", file=sys.stderr)
    sys.exit(1)
PY
log_info "Validated ${ENV_AI} structure and permissions (chmod 600, values hidden)."

if ! docker network inspect "${DOCKER_NETWORK}" >/dev/null 2>&1; then
    log_error "Required Staging Docker network '${DOCKER_NETWORK}' does not exist. Deploy Afaq-Database-service first."
    exit 1
fi

pg_health="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "${PG_CONTAINER}" 2>/dev/null || echo "missing")"
if [[ "${pg_health}" != "healthy" ]]; then
    log_error "Dependency '${PG_CONTAINER}' is not healthy (status=${pg_health}). Deploy/start database service first."
    exit 1
fi
log_info "Verified dependency '${PG_CONTAINER}' is healthy on '${DOCKER_NETWORK}'."

# Capture previous running image ID for automatic rollback
if docker ps -a --format '{{.Names}}' | grep -qx "${AI_CONTAINER}"; then
    PREVIOUS_IMAGE_ID="$(docker inspect -f '{{.Image}}' "${AI_CONTAINER}" 2>/dev/null || true)"
    log_info "Recorded previous container image ID for rollback: ${PREVIOUS_IMAGE_ID:-none}"
fi

# ------------------------------------------------------------------------------
# 3. Pull Latest Code from GitHub
# ------------------------------------------------------------------------------
log_info "Syncing repository ${REPO_URL} (branch: ${BRANCH})..."
if [[ -d "${REPO_DIR}/.git" ]]; then
    PREVIOUS_COMMIT="$(git -C "${REPO_DIR}" rev-parse HEAD)"
    git -C "${REPO_DIR}" fetch --prune origin >>"${LOG_FILE}" 2>&1
    git -C "${REPO_DIR}" checkout --force "${BRANCH}" >>"${LOG_FILE}" 2>&1
    git -C "${REPO_DIR}" reset --hard "origin/${BRANCH}" >>"${LOG_FILE}" 2>&1
else
    git clone --branch "${BRANCH}" --single-branch "${REPO_URL}" "${REPO_DIR}" >>"${LOG_FILE}" 2>&1
fi

CURRENT_COMMIT="$(git -C "${REPO_DIR}" rev-parse --short HEAD)"
log_info "Repository synced at commit ${CURRENT_COMMIT} (previous: ${PREVIOUS_COMMIT:-none})."

# ------------------------------------------------------------------------------
# 4. Build Docker Image with Matching Commit-Pinned Prisma Schema Args
# ------------------------------------------------------------------------------
BUILD_ARGS=()
PRISMA_SCRIPT="${REPO_DIR}/scripts/generate_prisma_client.sh"
if [[ -f "${PRISMA_SCRIPT}" ]]; then
    PRISMA_REF="$(grep -E '^DEFAULT_PRISMA_SCHEMA_REF=' "${PRISMA_SCRIPT}" | head -n 1 | cut -d'"' -f2 || true)"
    PRISMA_SHA="$(grep -E '^DEFAULT_PRISMA_SCHEMA_SHA256=' "${PRISMA_SCRIPT}" | head -n 1 | cut -d'"' -f2 || true)"
    if [[ -n "${PRISMA_REF}" && -n "${PRISMA_SHA}" ]]; then
        BUILD_ARGS+=(--build-arg "PRISMA_SCHEMA_REF=${PRISMA_REF}" --build-arg "PRISMA_SCHEMA_SHA256=${PRISMA_SHA}")
        log_info "Using commit-pinned Prisma schema ref from generate_prisma_client.sh (${PRISMA_REF:0:12}...)."
    fi
fi

NEW_IMAGE_TAG="${AI_IMAGE_REPO}:${CURRENT_COMMIT}"
log_info "Building Docker image: ${NEW_IMAGE_TAG} (no secrets in build context)..."
docker build \
    "${BUILD_ARGS[@]}" \
    -t "${NEW_IMAGE_TAG}" \
    -t "${AI_IMAGE_REPO}:latest" \
    "${REPO_DIR}" >>"${LOG_FILE}" 2>&1
log_info "Docker image built successfully: ${NEW_IMAGE_TAG}"

# ------------------------------------------------------------------------------
# 5. Restart Staging Container & Verify Live Health
# ------------------------------------------------------------------------------
log_info "Starting Staging container '${AI_CONTAINER}' on ${BIND_HOST}:${HOST_PORT} -> 8000..."
CONTAINER_REPLACED=true
start_ai_container "${NEW_IMAGE_TAG}"

log_info "Running post-deployment /health checks (timeout=${HEALTH_TIMEOUT_SEC}s)..."
wait_for_ai_health "${HEALTH_TIMEOUT_SEC}"

# Also verify host-published port responds cleanly
check_host="${BIND_HOST}"
if [[ "${check_host}" == "0.0.0.0" ]]; then
    check_host="127.0.0.1"
fi
host_health_code="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 5 "http://${check_host}:${HOST_PORT}/health" || echo "000")"
if [[ "${host_health_code}" != "200" ]]; then
    log_error "Host endpoint http://${check_host}:${HOST_PORT}/health returned HTTP ${host_health_code} (expected 200)."
    exit 1
fi
log_info "Host endpoint http://${check_host}:${HOST_PORT}/health returned HTTP 200."

# ------------------------------------------------------------------------------
# 6. Prune Old Staging Images (keep latest 3 tags for rollback safety)
# ------------------------------------------------------------------------------
mapfile -t old_tags < <(
    docker images "${AI_IMAGE_REPO}" --format '{{.Repository}}:{{.Tag}}' \
        | grep -v ':latest$' \
        | grep -v ":${CURRENT_COMMIT}$" \
        | tail -n +3 || true
)
if [[ "${#old_tags[@]}" -gt 0 ]]; then
    log_info "Pruning old images: ${old_tags[*]}"
    docker rmi -f "${old_tags[@]}" >>"${LOG_FILE}" 2>&1 || true
fi

log_info "Afaq-AI-Service Staging deployment SUCCEEDED (commit=${CURRENT_COMMIT}, log=${LOG_FILE})."
