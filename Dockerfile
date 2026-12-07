# Multi-stage production Dockerfile for RMS
FROM python:3.12-slim-bookworm AS base

# Prevents Python from writing pyc files to disc & buffering stdout/stderr
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

WORKDIR /app

# Install system dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    libpq-dev \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Install python requirements
COPY requirements.txt /app/
RUN pip install --no-cache-dir -r requirements.txt

# Copy project source code
COPY . /app/

# Normalize shell script line endings, collect static files, and set up non-root user
RUN sed -i 's/\r$//' /app/entrypoint.sh /app/build.sh && \
    chmod +x /app/entrypoint.sh /app/build.sh && \
    python manage.py collectstatic --no-input && \
    useradd -m -u 1000 appuser && \
    mkdir -p /app/staticfiles /app/media /app/logs /app/backups && \
    chown -R appuser:appuser /app

USER appuser

EXPOSE 8000

# Ensure migrations are always applied before Gunicorn serves traffic
ENTRYPOINT ["/app/entrypoint.sh"]
CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--workers", "3", "--threads", "2", "restaurant_management.wsgi:application"]
