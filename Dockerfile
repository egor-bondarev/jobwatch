FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml jobwatch.py ./
RUN pip install --no-cache-dir . && playwright install --with-deps chromium
COPY jobwatch.yml .
ENTRYPOINT ["jobwatch", "scan"]
