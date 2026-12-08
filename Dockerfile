FROM python:3.12-slim-bookworm AS scanner
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    HOME=/tmp \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
WORKDIR /app
COPY pyproject.toml ./
# Dependencies and the browser come before the code: a code-only release then reuses this large layer.
# Playwright's bundled Node driver needs libatomic, which slim images lack. Scans run headless,
# so only the headless shell is installed, not the full Chromium.
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 \
    && python -c 'import tomllib; print("\n".join(tomllib.load(open("pyproject.toml", "rb"))["project"]["dependencies"]))' \
       > /tmp/requirements.txt \
    && pip install --no-cache-dir -r /tmp/requirements.txt \
    && playwright install --with-deps --only-shell chromium \
    && chmod -R a+rX /ms-playwright \
    && rm -rf /var/lib/apt/lists/* /tmp/requirements.txt \
    && mkdir /data && chown 65534:65534 /data
COPY jobwatch.py jobwatch_admin.py jobwatch.yml ./
RUN pip install --no-cache-dir --no-deps .
USER 65534:65534
VOLUME /data
EXPOSE 8090
# The admin serves the settings page and starts each scheduled scan as a child process.
ENTRYPOINT ["jobwatch", "serve", "--db", "/data/jobwatch.db", "--recipes", "/data/recipes", "--host", "0.0.0.0", "--port", "8090"]

# Image for `jobwatch recipe`: adds Node, Claude Code and the Playwright MCP server. Build it with --target agent.
FROM scanner AS agent
USER root
COPY --from=node:22-bookworm-slim /usr/local/bin/node /usr/local/bin/node
COPY --from=node:22-bookworm-slim /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
# The scanner has only the headless shell; the MCP server drives the full Chromium installed here.
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && npm install -g --no-fund --no-audit @anthropic-ai/claude-code@2.1.337 @playwright/mcp@0.0.86 \
    && rm -rf /tmp/.npm /tmp/.cache \
    && playwright install chromium && chmod -R a+rX /ms-playwright
# Chromium cannot sandbox itself in the container; the scanner's Playwright also runs it without one.
ENV JOBWATCH_PLAYWRIGHT_MCP="playwright-mcp --no-sandbox"
USER 65534:65534
ENTRYPOINT ["jobwatch", "recipe", "--recipes", "/data/recipes"]

# The default image is the admin and scanner, which needs no Claude account.
FROM scanner
