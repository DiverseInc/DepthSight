# Dockerfile

# Use official Python image as a base
FROM python:3.12-slim

# Install system dependencies
RUN apt-get update && \
    apt-get install -y build-essential libgomp1 && \
    rm -rf /var/lib/apt/lists/*

# Set working directory inside the container
WORKDIR /app

# 1. Copy ONLY the dependency files
COPY requirements.txt requirements.lock ./

# 2. Install dependencies. This step will be cached.
#
# THE PINNED LOCK, NOT THE FLOATING FILE (measured 2026-12-03):
# requirements.txt leaves most of its dependencies UNPINNED -- "pandas",
# "SQLAlchemy", "alembic", "numpy", "cryptography>=46.0.7" and 80-odd more
# -- so EVERY image build resolved the NEWEST version of each of them.
# On 2026-12-02 that float pulled cryptography 51.0.0 into the image. Its
# Fernet validates keys against a STRICT url-safe base64 alphabet, while the
# production API_ENCRYPTION_KEY is the SAME 32 bytes written in the
# STANDARD alphabet, so api/security.py raised ValueError, the
# api/bot/celery/websocket containers crash-looped, and every /api/v1/*
# route answered 502 for 10 h 11 min while the site root kept answering
# 200. A dependency changed under the running service with no commit here.
#
# requirements.lock is that same resolution, HASHED. It was compiled with
#   uv pip compile requirements.txt --python-version 3.12
#       --python-platform linux --generate-hashes --output-file requirements.lock
# and CI installs it with --require-hashes on every run, so the code that is
# TESTED is the code that SHIPS. The image installs that file with the
# hashes enforced, so a dependency can no longer change under the running
# service without a commit in this repository.
#
# requirements.txt is still copied: it is the input the lock was compiled
# from, and it is what a maintainer reads to change a dependency.
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir --require-hashes -r requirements.lock && \
    playwright install-deps && \
    playwright install

COPY . .


# Make startup script executable
RUN chmod +x ./docker-startup.sh

# Set the script as the entry point
ENTRYPOINT ["./docker-startup.sh"]
CMD ["gunicorn", "api.depthsight_api:app", "--workers", "5", "--worker-class", "uvicorn.workers.UvicornWorker", "--bind", "0.0.0.0:8000"]
