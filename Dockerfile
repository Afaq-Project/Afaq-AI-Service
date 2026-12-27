# Stage 1: Builder
FROM python:3.12-slim AS builder

# Install build dependencies (Node.js & npm required by Prisma CLI)
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    ca-certificates \
    curl \
    nodejs \
    npm \
    openssl \
    && rm -rf /var/lib/apt/lists/*

# Install uv from official binary image
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

# Configure uv for containerized builds
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

WORKDIR /app

# Copy dependency definition files
COPY pyproject.toml uv.lock ./

# Install dependencies without installing root project
RUN uv sync --frozen --no-dev --no-install-project

# Fetch commit-pinned Python Prisma schema from Afaq-Prisma-Clients, verify SHA-256, and generate the client
# Pinned to tag py-v1.0.0
ARG PRISMA_SCHEMA_REF=48340fe8a8db64c70c6d5c3e960c4478890e3a8d
ARG PRISMA_SCHEMA_SHA256=4540a35470653ea32b0d9134263019ed0f29ac25e89e11ea10275a48a234325a
ENV PRISMA_BINARY_CACHE_DIR=/app/prisma-engines
COPY scripts/generate_prisma_client.sh /tmp/generate_prisma_client.sh
RUN PRISMA_SCHEMA_REF="${PRISMA_SCHEMA_REF}" \
    PRISMA_SCHEMA_SHA256="${PRISMA_SCHEMA_SHA256}" \
    bash /tmp/generate_prisma_client.sh \
    && rm -f /tmp/generate_prisma_client.sh

# Stage 2: Runtime
FROM python:3.12-slim

# Set environment variables for Python, virtual environment, and Playwright browsers
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/app/.venv/bin:$PATH" \
    MALLOC_ARENA_MAX=2 \
    WEB_CONCURRENCY=1 \
    PRISMA_BINARY_CACHE_DIR=/app/prisma-engines \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    HOME=/home/appuser

# Install runtime dependencies (OpenSSL is required by Prisma query engine)
RUN apt-get update && apt-get install -y --no-install-recommends \
    openssl \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Create a non-root user and writable home directory for security & Chromium profiles
RUN addgroup --system appgroup \
    && adduser --system --home /home/appuser --ingroup appgroup appuser \
    && mkdir -p /home/appuser /ms-playwright \
    && chown -R appuser:appgroup /home/appuser

WORKDIR /app

# Copy the virtual environment and Prisma engines from the builder stage
COPY --from=builder --chown=appuser:appgroup /app/.venv /app/.venv
COPY --from=builder --chown=appuser:appgroup /app/prisma-engines /app/prisma-engines

# Install Playwright Chromium browser and OS dependencies into shared PLAYWRIGHT_BROWSERS_PATH
RUN playwright install --with-deps chromium \
    && chmod -R a+rX /ms-playwright \
    && rm -rf /var/lib/apt/lists/*

# Copy the application code and necessary directories
COPY --chown=appuser:appgroup src/ src/
COPY --chown=appuser:appgroup scripts/ scripts/

# Switch to the non-root user
USER appuser

# Expose the API port
EXPOSE 8000

# Start the application using Uvicorn
CMD ["uvicorn", "src.main:app", "--host", "0.0.0.0", "--port", "8000"]
