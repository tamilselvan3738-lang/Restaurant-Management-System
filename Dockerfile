# Multi-stage production Dockerfile for RMS
FROM python:3.12-slim-bookworm AS builder

# Prevents Python from writing .pyc files & buffers stdout/stderr cleanly
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /build

# Install build dependencies for compiling wheels if needed
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    libpq-dev \
    zlib1g-dev \
    libjpeg62-turbo-dev \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /build/
RUN pip wheel --no-cache-dir --wheel-dir /wheels -r /build/requirements.txt


FROM python:3.12-slim-bookworm AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8000

WORKDIR /app

# Install runtime shared libraries and curl for container health checks
RUN apt-get update && apt-get install -y --no-install-recommends \
    libpq5 \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Install pre-built Python wheels from builder stage (offline & reproducible)
COPY --from=builder /wheels /wheels
COPY requirements.txt /app/
RUN pip install --no-cache-dir --no-index --find-links=/wheels -r /app/requirements.txt && \
    rm -rf /wheels

# Copy project source code (filtered by .dockerignore)
COPY . /app/

# Normalize shell script line endings, collect static assets, and configure non-root user
RUN sed -i 's/\r$//' /app/entrypoint.sh /app/build.sh && \
    chmod +x /app/entrypoint.sh /app/build.sh && \
    python manage.py collectstatic --noinput && \
    useradd -m -u 1000 appuser && \
    mkdir -p /app/staticfiles /app/media /app/logs /app/backups && \
    chown -R appuser:appuser /app

USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=25s --retries=3 \
    CMD curl -fsS -H "X-Forwarded-Proto: https" "http://127.0.0.1:${PORT:-8000}/login/" >/dev/null || exit 1

# Ensure migrations & bootstrap run before Daphne ASGI serves HTTP + WebSocket traffic
ENTRYPOINT ["/app/entrypoint.sh"]
CMD ["sh", "-c", "exec daphne -b 0.0.0.0 -p ${PORT:-8000} restaurant_management.asgi:application"]
