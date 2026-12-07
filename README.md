# Jobwatch

Jobwatch scans the career pages listed in a YAML file and sends a Telegram digest of jobs whose titles match at least one keyword. Each run includes all current matches, even if they appeared in a previous digest.

## Getting started

Run these commands from the repository root with Python 3.11 or later:

```sh
python3 -m venv .venv
.venv/bin/pip install -e .
.venv/bin/playwright install chromium
cp jobwatch.yml jobwatch.local.yml
.venv/bin/jobwatch scan --dry-run
```

The scanner looks for `jobwatch.local.yml` in the current directory and falls back to `jobwatch.yml`. Use `--config` to select a different file. The selected file supplies the entire configuration.

### Finding jobs

Set the companies and keywords in your local configuration. The example searches Linear for QA roles. Add `Engineer` to try a broader search. Keywords are case-insensitive and match at word boundaries.

For job boards hosted on Ashby (`jobs.ashbyhq.com/<company>`), Greenhouse (`boards.greenhouse.io/<company>` or `job-boards.greenhouse.io/<company>`), Lever (`jobs.lever.co/<company>`), or Workday (`<tenant>.wdN.myworkdayjobs.com/<site>`), the scanner reads the board's public API and ignores `title_selector`. If a company's careers page embeds one of these boards, use the board URL.

On other sites, the scanner checks links, headings, and buttons by default. To target a specific job title element, set the company's `title_selector` to a CSS selector. The scanner follows links to the full job list, clicks `Load more`, and follows `Next` buttons or `rel="next"` links, collecting matches at each step. For a job list embedded in an iframe, use the iframe URL. The scanner also reads job lists from the JSON responses the page loads, which adds jobs that the page keeps hidden, such as those behind tabs or collapsed sections. A JSON list counts only when its field name, or the request path for generic fields such as `data`, mentions jobs, vacancies, positions, openings, postings, or careers.

### Recipes

When the automatic scan misses jobs on a site, describe how to reveal its full list in a recipe. Save it in the `recipes` directory as the company name in lowercase, with each run of other characters replaced by `-`. For example, `Acme Corp` uses `recipes/acme-corp.yml`. Use `--recipes` to choose a different directory. A company on a supported job board ignores its recipe.

```yaml
titles: .vacancy-card h3          # the job titles; required
expect_count: '#vacancies-total'  # optional: an element with the total number of jobs
steps:                            # optional, run in order
  - click_each: '[role="tab"]'    # click every match once, such as department tabs
  - click_each: details > summary # or collapsed sections
  - click_until_gone: button:has-text("Load more")
  - scroll_to_end: .vacancy-card  # scroll until no more cards load
```

Selectors use [Playwright syntax](https://playwright.dev/docs/locators), so CSS and `:has-text()` both work. The scanner collects titles after the page loads and after every click or scroll. If `expect_count` is set and the recipe collects a different number of titles, the digest reports both numbers. A recipe that is invalid or that fails is reported as a failed check for that company.

### Writing recipes with Claude Code

If [Claude Code](https://claude.com/claude-code) is installed and signed in, it can write a recipe for you:

```sh
.venv/bin/jobwatch recipe "Acme Corp"
```

Claude Code opens the company's page in a headless browser through the [Playwright MCP server](https://github.com/microsoft/playwright-mcp), which `npx` downloads on first use (Node.js 20 or later). It gets the browser tools and no others, so it cannot run commands or edit files. The scanner then tests the proposed recipe. It saves the recipe only if the recipe collects at least one job, matches `expect_count` when set, and finds at least as many jobs as Claude Code counted. Otherwise, the scanner tells Claude Code what went wrong and asks again, up to `--attempts` times (3 by default). Each attempt may spend up to `--budget` US dollars (2 by default). If the company already has a recipe, Claude Code is asked to fix it. Review the saved file before relying on it.

### Sending results to Telegram

Set the bot token in the `TELEGRAM_BOT_TOKEN` environment variable or in `telegram.bot_token` in your local configuration. To use a different environment variable, put its name in `telegram.bot_token_env`. Set the chat ID in `TELEGRAM_CHAT_ID` or in `telegram.chat_id`.

Open a chat with the bot, press **Start**, and run the scan again without `--dry-run`. Add `--debug` to receive PNG screenshots of the job list and each matching job that has its own page. For jobs without a separate page, the digest includes the exact title and a link to the list. If a site is unavailable, the scanner continues with the remaining companies and exits with status 1.

### Tracking changes

The scanner keeps its state in `jobwatch.db`, an SQLite file in the current directory that is created on the first run. Use `--db` to choose a different file. The digest marks jobs that no earlier digest included with 🆕. If a site returns less than half the positions of its previous successful check, the digest warns that the source may need attention. The digest also reports when a site's job list cannot be confirmed: no supported job board, recipe, `title_selector`, or JSON job list found it, so the jobs come only from guessing at links and headings. This is reported once, when it starts, and the digest reports again when the site's list is confirmed or its check succeeds after failing. Adding a recipe usually confirms the list. A dry run or a failed delivery saves nothing, so its jobs stay marked as new.

To run the scan daily, add the command to cron using absolute paths to the executable and configuration file. Make sure the cron process has access to the bot token and chat ID.

## Docker

```sh
docker build -t jobwatch .
docker run --rm -i -e TELEGRAM_BOT_TOKEN -e TELEGRAM_CHAT_ID -v jobwatch-data:/data \
  jobwatch --config /dev/stdin --dry-run < jobwatch.local.yml
```

Each container runs one scan and exits. Remove `--dry-run` to send the digest. The shell reads the local configuration and passes it on stdin, so a private file can remain readable only by its owner. The container runs Python and Chromium and requires no Claude account.

The state is kept in `/data/jobwatch.db` on the `jobwatch-data` volume, so later runs know which jobs are new. Without the volume, each run starts with empty state. Recipes are read from `/data/recipes` on the same volume. To keep the configuration in the volume as well, copy it to `/data/jobwatch.yml` and pass `--config /data/jobwatch.yml` without stdin. Keep the bot token in the environment, not in that file.

To write recipes in Docker, build the `agent` image. It adds Node.js, Claude Code, and the Playwright MCP server to the scanner. Create a token with `claude setup-token` and pass it in `CLAUDE_CODE_OAUTH_TOKEN`, or pass an API key in `ANTHROPIC_API_KEY`:

```sh
docker build --target agent -t jobwatch-agent .
docker run --rm -i -e CLAUDE_CODE_OAUTH_TOKEN -v jobwatch-data:/data \
  jobwatch-agent --config /dev/stdin "Acme Corp" < jobwatch.local.yml
```

The recipe is saved in `/data/recipes`, where the scanner reads it. The default image does not include Claude Code.

Pushes to `main` test the Linux/amd64 image and publish it to GHCR with a release manifest. Publishing a release and selecting it for deployment on Acer are separate operations.

Pass scanner flags after the image name. With the project open in Claude Code, `/jobwatch` runs the same local CLI.

## Running the tests

```sh
.venv/bin/python -m unittest discover -s tests
```
