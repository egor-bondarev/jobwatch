# Instructions for AI agents

Jobwatch scans company career pages for job titles that match keywords and sends a digest to Telegram. It is a Python CLI with an optional web admin that also runs the schedule.

If the user wants to use Jobwatch, follow [Help a user set it up](#help-a-user-set-it-up). If they want to change the code, go to [Work on the code](#work-on-the-code).

## Help a user set it up

### Rules

- Never ask the user to paste the Telegram bot token, the HireHi API key, or the admin password into the chat, and never print them. The user sets them in their own terminal and runs the commands that need them there.
- If `jobwatch.local.yml` exists, do not read it whole: it may contain `telegram.bot_token`. Ask before changing it, and never overwrite it.
- Scans can call Claude Code, which costs up to $30 per scan, when `CLAUDE_CODE_OAUTH_TOKEN` or `ANTHROPIC_API_KEY` is set, even with `--dry-run`. Run scans without these variables, as below. Run `jobwatch recipe` or set the variables only after the user agrees to the cost.
- Keep the web admin on `127.0.0.1` unless the user asks for access from a trusted network. It has no HTTPS.

### Steps

1. Ask which companies to watch, which words to look for in job titles, and whether they want a one-time check or a schedule. Find each company's careers page and confirm the addresses with the user. Prefer the address of a supported job board, listed in [docs/scanning.md](docs/scanning.md#how-a-page-is-read).
2. If the repository is not on the user's computer, ask where to clone it. Then install with Python 3.11 or later, from the repository root:

   ```sh
   python3 -m venv .venv
   .venv/bin/pip install -e .
   .venv/bin/playwright install chromium
   ```

3. Create `jobwatch.local.yml`, which Git ignores. It replaces `jobwatch.yml` entirely:

   ```yaml
   companies:
     - name: Linear
       url: https://jobs.ashbyhq.com/linear
   keywords: [QA, SDET, Test Automation]
   ```

4. Check it without sending anything:

   ```sh
   env -u CLAUDE_CODE_OAUTH_TOKEN -u ANTHROPIC_API_KEY .venv/bin/jobwatch scan --dry-run
   ```

5. Show the user the jobs found, and fix any problems using the table below.
6. Connect Telegram: guide the user through [docs/deployment.md](docs/deployment.md#telegram). They create the bot, set the token, and run the first real scan in their own terminal.
7. For a schedule, guide them through the [web admin](docs/deployment.md#web-admin) or [Docker](docs/deployment.md#docker). The admin keeps its own settings and does not read `jobwatch.local.yml`: the user opens **Сайты компаний** (Company sites), then **Настройки** (Settings), and pastes the file under **Импорт из YAML** (Import from YAML).

Setup is done when the dry run exits with status 0, the user recognizes the jobs in it, and, if they wanted Telegram, the digest has arrived.

### Read the result

The digest and the web admin are in Russian. Translate them if the user does not read Russian.

| What you see | What it means |
| --- | --- |
| `Новых вакансий нет.` and status 0 | Every page was read, but no title matched, or earlier digests already had every match. On a first scan, suggest broader keywords. |
| `ошибка проверки` and status 1 | That company failed; the reason is on stderr. Retry once, then check the address. |
| Navigation links or headings listed as jobs | The scanner guessed. Set `title_selector` for the company. |
| Fewer jobs than the site shows | Write `recipes/<company>.yml` yourself after inspecting the page. The format is in [docs/scanning.md](docs/scanning.md#recipes). |

A dry run saves nothing, so it repeats the same jobs until a real scan delivers them. After that, the digest has only newer ones.

## Work on the code

- `jobwatch.py` holds the CLI, scanning, recipes, and delivery. `jobwatch_admin.py` holds the web admin and the schedule. `jobwatch_hirehi.py` holds the HireHi connector and must not import `jobwatch`, which runs as `__main__` during a scan.
- Run the tests with `.venv/bin/python -m unittest discover -s tests`. They need Chromium, but no accounts.
- Log with `event()` in `jobwatch.py`, never `print`. List a new event in [docs/deployment.md](docs/deployment.md#logs). Never log tokens, passwords, the chat ID, or the text of a `requests` exception, which holds the URL.
- Text in the digest, the admin, and log messages is in Russian. Code, comments, and documentation are in English.
- Read [DESIGN.md](DESIGN.md) before changing the admin's appearance.
- To change the database, append a script to `SCHEMA` in `jobwatch.py`. Never edit an existing one.
- When you change a command, an option, or the setup, update this file, `README.md`, and `docs/`.
- A push to `main` publishes a Docker image, so push there only when the user asks.
