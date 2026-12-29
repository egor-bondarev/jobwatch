FROM python:3.12-slim-bookworm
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
# The recipe agent: Node, Claude Code and the Playwright MCP server, which drives the headless shell above.
# A layer of its own, so a version bump here leaves the browser layer cached. Scans use it only with a Claude token.
COPY --from=node:22-bookworm-slim /usr/local/bin/node /usr/local/bin/node
COPY --from=node:22-bookworm-slim /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && npm install -g --no-fund --no-audit @anthropic-ai/claude-code@2.1.337 @playwright/mcp@0.0.86 \
    && rm -rf /tmp/.npm /tmp/.cache \
    && ln -s /ms-playwright/chromium_headless_shell-*/chrome-*/chrome-headless-shell /usr/local/bin/chrome-headless-shell \
    && test -x /usr/local/bin/chrome-headless-shell
# Chromium cannot sandbox itself in the container; the scanner's Playwright also runs it without one.
ENV JOBWATCH_PLAYWRIGHT_MCP="playwright-mcp --no-sandbox" \
    JOBWATCH_MCP_BROWSER=/usr/local/bin/chrome-headless-shell \
    JOBWATCH_LOG=json
COPY jobwatch.py jobwatch_admin.py jobwatch_hirehi.py jobwatch.yml ./
RUN pip install --no-cache-dir --no-deps .
USER 65534:65534
VOLUME /data
EXPOSE 8090
# The admin serves the settings page and starts each scheduled scan as a child process.
ENTRYPOINT ["jobwatch", "serve", "--db", "/data/jobwatch.db", "--recipes", "/data/recipes", "--host", "0.0.0.0", "--port", "8090"]
