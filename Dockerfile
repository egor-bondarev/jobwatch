FROM python:3.12-slim-bookworm
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    HOME=/tmp \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
WORKDIR /app
COPY pyproject.toml jobwatch.py ./
# Playwright's bundled Node driver needs libatomic, which slim images lack.
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 \
    && pip install --no-cache-dir . \
    && playwright install --with-deps chromium \
    && chmod -R a+rX /ms-playwright \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir /data && chown 65534:65534 /data
COPY jobwatch.yml .
USER 65534:65534
VOLUME /data
ENTRYPOINT ["jobwatch", "scan", "--db", "/data/jobwatch.db", "--recipes", "/data/recipes"]
