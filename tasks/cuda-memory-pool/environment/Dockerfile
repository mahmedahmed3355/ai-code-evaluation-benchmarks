FROM python:3.12-slim

WORKDIR /app

RUN apt-get update &&     apt-get install -y --no-install-recommends bash coreutils grep sed diffutils &&     rm -rf /var/lib/apt/lists/*

RUN mkdir -p /app/configs /app/datasets /app/logs /app/build /app/artifacts /app/reports /app/scripts /app/history

COPY data/configs/ /app/configs/
COPY data/datasets/ /app/datasets/
COPY data/history/ /app/history/
COPY data/logs/ /app/logs/
COPY data/scripts/ /app/scripts/

RUN chmod +x /app/scripts/*.sh /app/scripts/*.py 2>/dev/null || true

RUN useradd --create-home --uid 10001 benchmark
# Verifier dependencies: tests run inside this image with no network access.
RUN pip install --no-cache-dir pytest==8.4.1
RUN chown -R benchmark:benchmark /app
USER benchmark
WORKDIR /app
