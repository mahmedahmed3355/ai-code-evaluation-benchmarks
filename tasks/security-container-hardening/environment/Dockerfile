FROM python:3.12-slim-bookworm
WORKDIR /app
COPY . /app

# Verifier dependencies: tests run inside this image with no network access.
RUN pip install --no-cache-dir pytest==8.3.3
